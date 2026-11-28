import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Callable
import numpy as np
import pandas as pd
import requests
import urllib3
from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from kis_api import KISClient, round_to_us_tick, register_ticker_exchange, get_kis_excd
from dart_analyzer import OpenDartClient
from market_intel_debate import (
    NewsTrendCatalystAgent,
    infer_stock_sector,
    is_sector_in_leading_sectors,
    CURATED_1X_ETF_MAP,
    is_leveraged_etf,
    classify_krx_etf,
)

EST = ZoneInfo("America/New_York")
MIN_MARKET_CAP_DEFAULT = 2_000_000_000  # 미국주식 기본 최소 시가총액 $2B (20억 달러 이상 중대형·나스닥 우량주)
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Connection": "keep-alive",
}

_FAST_SESSION = requests.Session()
_FAST_SESSION.verify = False
_FAST_SESSION.headers.update(HTTP_HEADERS)
_ADAPTER = HTTPAdapter(pool_connections=96, pool_maxsize=96, max_retries=1)
_FAST_SESSION.mount("https://", _ADAPTER)
_FAST_SESSION.mount("http://", _ADAPTER)

_TICKER_NAME_CACHE: dict[str, tuple[str, str, str]] = {}  # ticker -> (name, market, reuters_code)
_UNIVERSE_CACHE: dict[str, tuple[float, list[dict]]] = {}
_OHLCV_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
_MINUTE_OHLCV_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
_NAVER_INT_CACHE: dict[str, tuple[float, dict]] = {}
_STOCK_RESULT_CACHE: dict[str, tuple[float, dict]] = {}
_KIS_ENRICH_CACHE: dict[str, tuple[float, dict]] = {}


def _parse_number(val: str | int | float | None, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.\-+]", "", str(val))
    if not cleaned or cleaned in ("-", "+", "."):
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def _normalize_min_cap_usd(min_market_cap: int | float) -> float:
    """
    기존 KRW 기준 시가총액 값(예: 100,000,000,000 = 1,000억 원)이 전달될 경우
    미국주식 시가총액($2B = 2,000,000,000 달러) 기준으로 자동 정규화합니다.
    """
    val = float(min_market_cap or MIN_MARKET_CAP_DEFAULT)
    if val >= 50_000_000_000:
        return 2_000_000_000.0
    if val <= 0:
        return 1_000_000_000.0
    return val


def get_latest_business_day() -> str:
    """
    미국 증시(NASDAQ/NYSE) 최근 영업일(YYYYMMDD)을 반환합니다.
    """
    try:
        url = "https://api.stock.naver.com/chart/foreign/item/NVDA.O?periodType=dayCandle&stockExchangeType=NASDAQ"
        resp = _FAST_SESSION.get(url, headers=HTTP_HEADERS, timeout=4)
        if resp.status_code == 200:
            data = resp.json()
            price_infos = data.get("priceInfos") if isinstance(data, dict) else data
            if isinstance(price_infos, list) and price_infos:
                last_dt = str(price_infos[-1].get("localDate") or price_infos[-1].get("localDateTime") or "")[:8]
                if len(last_dt) == 8 and last_dt.isdigit():
                    return last_dt
    except Exception:
        pass

    now_est = datetime.now(EST)
    for offset in range(0, 7):
        candidate = now_est - timedelta(days=offset)
        if candidate.weekday() < 5:
            return candidate.strftime("%Y%m%d")
    return now_est.strftime("%Y%m%d")


def fetch_all_stocks_above_market_cap(
    market_option: str = "ALL",
    min_market_cap: int = MIN_MARKET_CAP_DEFAULT,
    force_refresh: bool = False,
) -> list[dict]:
    """
    네이버 해외증시 실시간 시가총액 API(/stock/exchange/NASDAQ/marketValue 및 NYSE)를 통해
    미국 나스닥(NASDAQ) 중심 + 뉴욕거래소(NYSE) 주요 대형주 및 24종 비레버리지 1X 미국 ETF를
    멀티스레드 + Keep-Alive 세션으로 초고속 수집합니다.
    """
    min_cap_usd = _normalize_min_cap_usd(min_market_cap)
    cache_key = f"{market_option}_{int(min_cap_usd)}"
    now_ts = time.time()
    if not force_refresh and cache_key in _UNIVERSE_CACHE:
        saved_ts, cached_list = _UNIVERSE_CACHE[cache_key]
        if now_ts - saved_ts < 25 and cached_list:
            return cached_list

    # 나스닥(NASDAQ)을 주력으로 6페이지(상위 600종목), 뉴욕(NYSE) 상위 3페이지(300종목) 수집
    if market_option == "NASDAQ" or "KOSDAQ" in market_option:
        tasks = [("NASDAQ", p) for p in range(1, 8)]
    elif market_option == "NYSE" or "KOSPI" in market_option:
        tasks = [("NYSE", p) for p in range(1, 6)]
    else:
        tasks = [("NASDAQ", p) for p in range(1, 5)] + [("NYSE", p) for p in range(1, 3)]

    def _fetch_page(mkt_page: tuple[str, int]) -> list[dict]:
        mkt, page = mkt_page
        url = f"https://api.stock.naver.com/stock/exchange/{mkt}/marketValue?page={page}&pageSize=100"
        page_items: list[dict] = []
        try:
            resp = _FAST_SESSION.get(url, timeout=4)
            if resp.status_code != 200:
                return page_items
            stocks = resp.json().get("stocks", [])
            for st_item in stocks:
                ticker = str(st_item.get("symbolCode") or st_item.get("itemCode") or "").strip().upper()
                reuters_code = str(st_item.get("reutersCode") or ticker).strip()
                name = str(st_item.get("stockName") or st_item.get("stockNameEng") or ticker).strip()
                if not ticker:
                    continue
                # 워런트/유닛/우선주 제외
                if any(ticker.endswith(sfx) for sfx in ("W", "U", "R")) and len(ticker) >= 5:
                    continue
                if is_leveraged_etf(ticker) or is_leveraged_etf(name):
                    continue

                exch_info = st_item.get("stockExchangeType") or {}
                exch_name = str(exch_info.get("name") or mkt).upper() if isinstance(exch_info, dict) else mkt
                register_ticker_exchange(ticker, exch_name)
                _TICKER_NAME_CACHE[ticker] = (name, exch_name, reuters_code)

                # Naver 해외주식 marketValue 단위는 백만 달러($M) 또는 억 달러 등 -> 숫자로 파싱
                raw_mv = _parse_number(st_item.get("marketValue"), 0.0)
                # Naver overseas marketValue는 보통 백만 달러($M) 단위 또는 억 원/달러 문자열
                # 예: NVDA marketValue가 "3,450,000"(백만 달러 = $3.45T) 또는 억 달러 형태일 수 있음
                if raw_mv > 0:
                    if raw_mv < 50_000:
                        # 억 달러 또는 십억 달러 단위인 경우 보정
                        mkt_cap_usd = raw_mv * 100_000_000.0
                    else:
                        mkt_cap_usd = raw_mv * 1_000_000.0
                else:
                    mkt_cap_usd = 5_000_000_000.0

                if mkt_cap_usd < min_cap_usd and ticker not in CURATED_1X_ETF_MAP:
                    continue

                close_p = round_to_us_tick(_parse_number(st_item.get("closePrice"), 0.0))
                tr_vol = int(_parse_number(st_item.get("accumulatedTradingVolume"), 0))
                tr_val = _parse_number(st_item.get("accumulatedTradingValue"), close_p * tr_vol)
                fluct_rate = float(_parse_number(st_item.get("fluctuationsRatio"), 0.0))
                cmp_code = str((st_item.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_code in ("4", "5") and fluct_rate > 0:
                    fluct_rate = -fluct_rate

                if close_p > 0:
                    page_items.append({
                        "ticker": ticker,
                        "reuters_code": reuters_code,
                        "name": name,
                        "market": exch_name,
                        "close": close_p,
                        "market_cap": int(mkt_cap_usd),
                        "market_cap_b": round(mkt_cap_usd / 1e9, 2),
                        "trading_value": int(tr_val),
                        "volume": tr_vol,
                        "change_rate": round(fluct_rate, 2),
                    })
        except Exception:
            pass
        return page_items

    collected: list[dict] = []
    seen: set[str] = set()
    with ThreadPoolExecutor(max_workers=12) as ex:
        for res_list in ex.map(_fetch_page, tasks):
            for item in res_list:
                tk = item["ticker"]
                if tk not in seen:
                    seen.add(tk)
                    collected.append(item)

    # [핵심 추가] 미국 시황별 1X 인버스 ETF(PSQ, SH, DOG, RWM, UUP) 및 주도섹터·지수 1X ETF(QQQ, QQQM, SPY, SOXX, SMH, XLK, CIBR, BOTZ, IBB, ITA, URA, XLE 등)를
    # 매 1분 전수 분석 유니버스에 100% 누락 없이 편입 보장
    missing_etfs = [
        (tk, meta)
        for tk, meta in CURATED_1X_ETF_MAP.items()
        if tk not in seen
    ]
    if missing_etfs:
        def _fetch_curated_us_etf(tk_meta: tuple[str, dict]) -> dict | None:
            tk, meta = tk_meta
            nm = meta["name"]
            mkt = meta.get("market", "NASDAQ")
            excd = meta.get("excd", "AMS")
            register_ticker_exchange(tk, excd)
            for r_code in (f"{tk}.O", tk, f"{tk}.K", f"{tk}.P", f"{tk}.A", f"{tk}.N"):
                try:
                    url = f"https://api.stock.naver.com/stock/{r_code}/basic"
                    resp = _FAST_SESSION.get(url, timeout=2.5)
                    if resp.status_code == 200:
                        d = resp.json()
                        close_p = round_to_us_tick(_parse_number(d.get("closePrice"), 0.0))
                        if close_p > 0:
                            chg_r = _parse_number(d.get("fluctuationsRatio"), 0.0)
                            cmp_c = str((d.get("compareToPreviousPrice") or {}).get("code", "3"))
                            if cmp_c in ("4", "5") and chg_r > 0:
                                chg_r = -chg_r
                            _TICKER_NAME_CACHE[tk] = (nm, mkt, r_code)
                            return {
                                "ticker": tk,
                                "reuters_code": r_code,
                                "name": nm,
                                "market": mkt,
                                "close": close_p,
                                "market_cap": 20_000_000_000,
                                "market_cap_b": 20.0,
                                "trading_value": int(close_p * 5_000_000),
                                "volume": 5_000_000,
                                "change_rate": round(chg_r, 2),
                                "is_etf": True,
                                "is_inverse_etf": (meta.get("etf_type") == "INVERSE_1X"),
                                "is_sector_etf": (meta.get("etf_type") in ("SECTOR_1X", "INDEX_1X")),
                            }
                except Exception:
                    continue
            return None

        with ThreadPoolExecutor(max_workers=12) as etf_ex:
            for etf_item in etf_ex.map(_fetch_curated_us_etf, missing_etfs):
                if etf_item is not None and etf_item["ticker"] not in seen:
                    seen.add(etf_item["ticker"])
                    collected.append(etf_item)

    if collected:
        _UNIVERSE_CACHE[cache_key] = (now_ts, collected)
    return collected


def load_universe(
    market_option: str = "ALL",
    min_market_cap: int = MIN_MARKET_CAP_DEFAULT,
    snapshots: dict[str, dict] | None = None,
) -> list[tuple[str, str, str]]:
    items = fetch_all_stocks_above_market_cap(market_option=market_option, min_market_cap=min_market_cap)
    return [(x["ticker"], x["name"], x["market"]) for x in items]


def resolve_stock_query(query: str, bday: str | None = None) -> tuple[str, str, str] | None:
    """
    미국주식 티커(예: 'NVDA', 'AAPL', 'TSLA', 'QQQ', 'PSQ') 또는 종목명(예: '엔비디아', '테슬라', '애플')을
    (ticker, name, market)으로 변환합니다.
    """
    q = query.strip()
    if not q:
        return None

    if not _TICKER_NAME_CACHE:
        fetch_all_stocks_above_market_cap(market_option="ALL", min_market_cap=1_000_000_000)

    q_upper = q.upper()
    if q_upper in _TICKER_NAME_CACHE:
        nm, mkt, _ = _TICKER_NAME_CACHE[q_upper]
        return q_upper, nm, mkt

    for tk, (nm, mkt, _) in _TICKER_NAME_CACHE.items():
        if nm.upper() == q_upper:
            return tk, nm, mkt

    partial = []
    for tk, (nm, mkt, _) in _TICKER_NAME_CACHE.items():
        if q_upper in nm.upper() or q_upper in tk.upper():
            partial.append((len(nm), tk, nm, mkt))
    if partial:
        partial.sort(key=lambda x: x[0])
        _, tk, nm, mkt = partial[0]
        return tk, nm, mkt

    # 직접 네이버 해외주식 basic API 조회 폴백
    for r_code, mkt_lbl in ((f"{q_upper}.O", "NASDAQ"), (q_upper, "NYSE"), (f"{q_upper}.N", "NYSE"), (f"{q_upper}.A", "AMEX")):
        try:
            resp = _FAST_SESSION.get(f"https://api.stock.naver.com/stock/{r_code}/basic", timeout=3)
            if resp.status_code == 200:
                d = resp.json()
                sym = str(d.get("symbolCode") or q_upper).strip().upper()
                nm = str(d.get("stockName") or sym).strip()
                if sym and _parse_number(d.get("closePrice"), 0.0) > 0:
                    _TICKER_NAME_CACHE[sym] = (nm, mkt_lbl, r_code)
                    register_ticker_exchange(sym, mkt_lbl)
                    return sym, nm, mkt_lbl
        except Exception:
            continue

    return None


def compute_rsi(series: pd.Series | np.ndarray, period: int = 14) -> float:
    arr = series.to_numpy(dtype=np.float64) if isinstance(series, pd.Series) else np.asarray(series, dtype=np.float64)
    if len(arr) < period + 1:
        return 50.0
    deltas = np.diff(arr[-(period + 1) :])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(gains.mean())
    avg_loss = float(losses.mean())
    if avg_loss == 0.0:
        return 70.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return float(round(100.0 - (100.0 / (1.0 + rs)), 2))


def evaluate_master_signals(df: pd.DataFrame, rs_rating: float | None = None) -> dict:
    """
    세계 4대 스윙 대가 알고리즘 시그널 정량 평가 (미국 나스닥·뉴욕증시 달러 소수점 가격 완벽 지원):
      1. 마크 미너비니 SEPA Trend Template (8대 조건)
      2. 마크 미너비니 VCP (변동성 수축 + 거래량 소화)
      3. 윌리엄 오닐 RS Rating (3개월/6개월 가중 상대강도)
      4. 길 모랄레스 Pocket Pivot (10일 내 최대 음봉 거래량을 돌파하는 양봉 매집)
      5. 쿨라마기 ADR% (20일 평균 일중 변동폭)
    """
    c_arr = df["close"].to_numpy(dtype=np.float64)
    o_arr = df["open"].to_numpy(dtype=np.float64)
    h_arr = df["high"].to_numpy(dtype=np.float64)
    l_arr = df["low"].to_numpy(dtype=np.float64)
    v_arr = df["volume"].to_numpy(dtype=np.float64)
    n = len(c_arr)

    close_p = float(c_arr[-1])
    ma5 = float(c_arr[-5:].mean()) if n >= 5 else close_p
    ma10 = float(c_arr[-10:].mean()) if n >= 10 else close_p
    ma20 = float(c_arr[-20:].mean()) if n >= 20 else close_p
    ma50 = float(c_arr[-50:].mean()) if n >= 50 else ma20
    ma150 = float(c_arr[-150:].mean()) if n >= 150 else ma50
    ma200 = float(c_arr[-200:].mean()) if n >= 200 else ma150

    w52_high = float(h_arr.max())
    w52_low = float(l_arr.min())

    if rs_rating is None:
        ret_20 = (close_p / max(0.01, float(c_arr[-20])) - 1.0) * 100.0 if n >= 20 else 0.0
        ret_60 = (close_p / max(0.01, float(c_arr[-60])) - 1.0) * 100.0 if n >= 60 else ret_20
        ret_120 = (close_p / max(0.01, float(c_arr[-120])) - 1.0) * 100.0 if n >= 120 else ret_60
        weighted_mom = ret_20 * 0.45 + ret_60 * 0.35 + ret_120 * 0.20
        rs_rating = float(np.clip(round(58.0 + weighted_mom * 1.15, 1), 5.0, 99.0))

    ma200_prev20 = float(c_arr[-220:-20].mean()) if n >= 220 else ma200 * 0.99
    ma200_trending_up = ma200 >= ma200_prev20

    tt_checks = {
        "주가 > 150일·200일선": close_p > ma150 and close_p > ma200,
        "150일선 > 200일선 정배열": ma150 >= ma200,
        "200일선 상승 추세(Stage 2)": ma200_trending_up,
        "50일선 > 150일·200일선": ma50 >= ma150 and ma50 >= ma200,
        "주가 > 50일선(중기 추세 상단)": close_p >= ma50 * 0.98,
        "52주 신저가 대비 +25% 이상 상승": close_p >= w52_low * 1.25 if w52_low > 0 else False,
        "52주 신고가 근접 (-25% 이내)": close_p >= w52_high * 0.75 if w52_high > 0 else False,
        "상대강도(RS Rating) 상위권(≥70)": rs_rating >= 70.0,
    }
    tt_passed_count = sum(1 for v in tt_checks.values() if v)

    if n >= 40:
        h_w1, l_w1 = h_arr[-40:-20].max(), l_arr[-40:-20].min()
        h_w2, l_w2 = h_arr[-20:-8].max(), l_arr[-20:-8].min()
        h_w3, l_w3 = h_arr[-8:].max(), l_arr[-8:].min()
        range_w1 = (h_w1 - l_w1) / max(0.01, h_w1) * 100.0
        range_w2 = (h_w2 - l_w2) / max(0.01, h_w2) * 100.0
        range_w3 = (h_w3 - l_w3) / max(0.01, h_w3) * 100.0
        vcp_contracting = (range_w3 < range_w2) or (range_w3 < range_w1 * 0.70 and range_w3 <= 14.0)
        contraction_ratio = round(float(range_w3 / max(0.1, range_w1)), 2)
    else:
        range_w3 = 10.0
        vcp_contracting = False
        contraction_ratio = 1.0

    vol_ma50 = float(v_arr[-50:].mean()) if n >= 20 else float(v_arr.mean())
    vol_recent5 = float(v_arr[-5:].mean())
    vol_ratio_50 = round((vol_recent5 / max(1.0, vol_ma50)) * 100.0, 1)
    vcp_detected = bool(vcp_contracting and tt_passed_count >= 5)

    pocket_pivot = False
    if n >= 15:
        for lookback in range(1, 5):
            idx = n - lookback
            is_up_day = c_arr[idx] > c_arr[idx - 1] and c_arr[idx] >= o_arr[idx]
            if not is_up_day:
                continue
            p10_c = c_arr[idx - 10 : idx]
            p10_prev = c_arr[idx - 11 : idx - 1]
            p10_v = v_arr[idx - 10 : idx]
            down_vols = p10_v[p10_c < p10_prev]
            max_down_vol = float(down_vols.max()) if len(down_vols) > 0 else 0.0
            if max_down_vol > 0 and v_arr[idx] > max_down_vol:
                pocket_pivot = True
                break

    r20_h = h_arr[-20:]
    r20_l = np.maximum(0.01, l_arr[-20:])
    adr_pct = round(float(((r20_h / r20_l - 1.0) * 100.0).mean()), 2)
    pivot_price = round_to_us_tick(float(h_arr[-10:].max()))

    above_ma20 = bool(close_p >= ma20)
    ma20_fresh_cross = False
    if n >= 24 and above_ma20:
        for back in (2, 3, 4):
            c_prev = c_arr[-back]
            m20_prev = c_arr[-(back + 19) : -(back - 1)].mean()
            if c_prev <= m20_prev:
                ma20_fresh_cross = True
                break

    donchian_upper_20 = round_to_us_tick(float(h_arr[-21:-1].max()) if n >= 21 else float(h_arr.max()))
    donchian_lower_20 = round_to_us_tick(float(l_arr[-21:-1].min()) if n >= 21 else float(l_arr.min()))
    donchian_channel_breakout = bool(
        close_p >= donchian_upper_20 or (float(h_arr[-1]) >= donchian_upper_20 and close_p >= ma20)
    )
    donchian_20ma_passed = bool(above_ma20 and (ma20_fresh_cross or ma5 >= ma20 or donchian_channel_breakout))

    return {
        "tt_passed_count": tt_passed_count,
        "tt_checks": tt_checks,
        "vcp_detected": vcp_detected,
        "vcp_tightness_pct": round(float(range_w3), 1),
        "contraction_ratio": contraction_ratio,
        "vol_ratio_50": vol_ratio_50,
        "pocket_pivot": pocket_pivot,
        "rs_rating": round(rs_rating, 1),
        "adr_pct": adr_pct,
        "pivot_price": pivot_price,
        "w52_high": round_to_us_tick(w52_high),
        "w52_low": round_to_us_tick(w52_low),
        "above_ma20": above_ma20,
        "ma20_fresh_cross": ma20_fresh_cross,
        "donchian_upper_20": donchian_upper_20,
        "donchian_lower_20": donchian_lower_20,
        "donchian_channel_breakout": donchian_channel_breakout,
        "donchian_20ma_passed": donchian_20ma_passed,
    }


def evaluate_stealth_accumulation(
    df: pd.DataFrame,
    inst_net_5d: int = 0,
    frgn_net_5d: int = 0,
    inst_buy_days: int = 0,
    frgn_buy_days: int = 0,
) -> dict:
    """
    [폭등 전 월가 기관 매집(Stealth Accumulation) & 스마트머니 선취매 6대 정량 판별 엔진]
    """
    if len(df) < 30:
        return {
            "accum_score_20": 8.0,
            "accum_grade": "보통",
            "obv_divergence": False,
            "cmf_20": 0.0,
            "up_down_vol_ratio": 1.0,
            "acc_candle_dryup": False,
            "ma_convergence_pct": 10.0,
            "pre_breakout_zone": False,
            "accum_signals": [],
        }

    c_all = df["close"].to_numpy(dtype=np.float64)
    o_all = df["open"].to_numpy(dtype=np.float64)
    h_all = df["high"].to_numpy(dtype=np.float64)
    l_all = df["low"].to_numpy(dtype=np.float64)
    v_all = df["volume"].to_numpy(dtype=np.float64)

    close_s = c_all[-40:]
    open_s = o_all[-40:]
    high_s = h_all[-40:]
    low_s = l_all[-40:]
    vol_s = v_all[-40:]
    n = len(close_s)

    price_diff = np.empty(n, dtype=np.float64)
    price_diff[0] = 0.0
    price_diff[1:] = np.diff(close_s)
    direction = np.where(price_diff > 0, 1.0, np.where(price_diff < 0, -1.0, 0.0))
    obv = np.cumsum(vol_s * direction)
    obv_ma5_last = float(obv[-5:].mean())
    obv_ma20_last = float(obv[-20:].mean())

    price_chg_15d = ((close_s[-1] / max(0.01, close_s[-15])) - 1.0) * 100.0 if n >= 15 else 0.0
    price_chg_5d = ((close_s[-1] / max(0.01, close_s[-6])) - 1.0) * 100.0 if n >= 6 else 0.0
    obv_rising = bool(obv_ma5_last > obv_ma20_last and obv[-1] >= obv[-15:].max() * 0.95)
    obv_divergence = bool(obv_rising and -4.0 <= price_chg_15d <= 11.0)

    hl_range = high_s[-20:] - low_s[-20:]
    mf_mult = np.where(hl_range > 0, ((close_s[-20:] - low_s[-20:]) - (high_s[-20:] - close_s[-20:])) / np.where(hl_range > 0, hl_range, 1.0), 0.0)
    vol_sum_20 = float(vol_s[-20:].sum())
    cmf_20 = round(float((mf_mult * vol_s[-20:]).sum() / vol_sum_20), 3) if vol_sum_20 > 0 else 0.0

    r20_c = close_s[-20:]
    r20_prev_c = close_s[-21:-1] if n >= 21 else open_s[-20:]
    r20_v = vol_s[-20:]
    up_mask = r20_c >= r20_prev_c
    up_vols = r20_v[up_mask]
    down_vols = r20_v[~up_mask]
    avg_up_vol = float(up_vols.mean()) if len(up_vols) > 0 else 1.0
    avg_down_vol = float(down_vols.mean()) if len(down_vols) > 0 else max(1.0, avg_up_vol * 0.8)
    up_down_vol_ratio = round(avg_up_vol / max(1.0, avg_down_vol), 2)

    vol_ma20_val = float(vol_s[-20:].mean())
    w_c = close_s[-25:-2]
    w_o = open_s[-25:-2]
    w_v = vol_s[-25:-2]
    has_accum_spike = bool(np.any((w_c >= w_o) & (w_v >= vol_ma20_val * 2.0))) if len(w_c) > 0 and vol_ma20_val > 0 else False

    recent_3d_vol_ratio = (float(vol_s[-3:].mean()) / max(1.0, vol_ma20_val)) * 100.0
    c_last = float(close_s[-1])
    ma5_l = float(c_all[-5:].mean())
    ma20_l = float(c_all[-20:].mean())
    ma60_l = float(c_all[-60:].mean()) if len(c_all) >= 60 else ma20_l
    acc_candle_dryup = bool(has_accum_spike and recent_3d_vol_ratio <= 95.0 and c_last >= ma20_l * 0.97)

    max_ma = max(ma5_l, ma20_l, ma60_l)
    min_ma = min(ma5_l, ma20_l, ma60_l)
    ma_convergence_pct = round(((max_ma - min_ma) / max(0.01, min_ma)) * 100.0, 2)

    disparity_20 = (c_last / max(0.01, ma20_l)) * 100.0
    pre_breakout_zone = bool(-3.5 <= price_chg_5d <= 8.5 and 97.5 <= disparity_20 <= 106.5)

    score = 0.0
    signals = []

    if obv_divergence:
        score += 5.5
        signals.append("[월가 기관매집 OBV] 주가 횡보 속 OBV 매집선 고점 돌파 (강세 다이버전스 포착)")
    elif obv_rising:
        score += 3.5

    if cmf_20 >= 0.12:
        score += 4.5
        signals.append(f"[차이킨 자금흐름] CMF +{cmf_20:.2f} 강한 월가 스마트머니 유입")
    elif cmf_20 >= 0.04:
        score += 2.8

    if up_down_vol_ratio >= 1.50:
        score += 4.5
        signals.append(f"[기관 거래량 비대칭] 양봉 거래량이 음봉 거래량의 {up_down_vol_ratio}배 (기관 매집 우위)")
    elif up_down_vol_ratio >= 1.18:
        score += 2.5

    if acc_candle_dryup:
        score += 3.5
        signals.append(f"[매집봉+거래량고갈] 대량거래 매집봉 출현 후 거래량 수축({recent_3d_vol_ratio:.0f}%) 완료")
    elif has_accum_spike:
        score += 2.0

    if pre_breakout_zone and (cmf_20 > 0 or up_down_vol_ratio >= 1.15):
        score += 3.0
        signals.append(f"[폭등 전 발사대 선취매] 최근 5일 주가({price_chg_5d:+.1f}%) 응축 속 스마트머니 유입 중")
    elif ma_convergence_pct <= 6.0 and c_last >= ma20_l:
        score += 2.0
        signals.append(f"[이평선 밀집 응축] 5·20·60일선 밀집도 {ma_convergence_pct:.1f}% (에너지 응축 완료)")

    if price_chg_5d > 18.0 or disparity_20 > 114.0:
        score = max(2.0, score - 5.0)

    accum_score_20 = min(20.0, round(score, 1))
    if accum_score_20 >= 15.0:
        accum_grade = "🔥 월가 기관매집 완료 임박 (폭등 전 선취매 최적)"
    elif accum_score_20 >= 11.0:
        accum_grade = "✅ 기관 매집 진행 중 (양호)"
    elif accum_score_20 >= 7.0:
        accum_grade = "👀 수급 관찰 구간"
    else:
        accum_grade = "⚪ 매집 징후 약함"

    return {
        "accum_score_20": accum_score_20,
        "accum_grade": accum_grade,
        "obv_divergence": obv_divergence,
        "cmf_20": cmf_20,
        "up_down_vol_ratio": up_down_vol_ratio,
        "acc_candle_dryup": acc_candle_dryup,
        "ma_convergence_pct": ma_convergence_pct,
        "pre_breakout_zone": pre_breakout_zone,
        "accum_signals": signals,
    }


class StealthAccumulationSubAgent:
    @staticmethod
    def evaluate(
        df: pd.DataFrame,
        inst_net_5d: int = 0,
        frgn_net_5d: int = 0,
        inst_buy_days: int = 0,
        frgn_buy_days: int = 0,
    ) -> dict:
        return evaluate_stealth_accumulation(
            df=df,
            inst_net_5d=inst_net_5d,
            frgn_net_5d=frgn_net_5d,
            inst_buy_days=inst_buy_days,
            frgn_buy_days=frgn_buy_days,
        )


class BottomVolumeSpikeSubAgent:
    """
    [Sub-Agent 4-2] 🌋 52주 바닥권 대량거래 세력 기준봉(2.5~15배) 포착 & 기상승 고점 과열 감점 서브 에이전트
    """

    @staticmethod
    def evaluate_bottom_spike(df: pd.DataFrame) -> dict:
        if len(df) < 35:
            return {
                "bottom_bonus": 0.0,
                "bottom_breakout_detected": False,
                "is_bottom_zone": False,
                "is_overextended_high": False,
                "pos_in_52w_pct": 50.0,
                "drawdown_from_high_pct": 15.0,
                "bottom_vol_spike_ratio": 1.0,
                "bottom_pattern_label": "보통",
                "bottom_reasons": [],
            }

        c_arr = df["close"].to_numpy(dtype=np.float64)
        o_arr = df["open"].to_numpy(dtype=np.float64)
        h_arr = df["high"].to_numpy(dtype=np.float64)
        l_arr = df["low"].to_numpy(dtype=np.float64)
        v_arr = df["volume"].to_numpy(dtype=np.float64)
        n = len(c_arr)

        close_p = float(c_arr[-1])
        ma20 = float(c_arr[-20:].mean())
        w52_high = float(h_arr.max())
        w52_low = float(l_arr.min())

        pos_in_52w_pct = round(((close_p - w52_low) / max(0.01, w52_high - w52_low)) * 100.0, 1)
        drawdown_from_high_pct = round(((w52_high - close_p) / max(0.01, w52_high)) * 100.0, 1)
        ret_5d = ((close_p / max(0.01, float(c_arr[-6]))) - 1.0) * 100.0 if n >= 6 else 0.0
        ret_20d = ((close_p / max(0.01, float(c_arr[-20]))) - 1.0) * 100.0 if n >= 20 else 0.0
        ret_60d = ((close_p / max(0.01, float(c_arr[-60]))) - 1.0) * 100.0 if n >= 60 else ret_20d
        disparity_20_val = (close_p / max(0.01, ma20)) * 100.0

        is_bottom_zone = bool(
            (pos_in_52w_pct <= 52.0 or drawdown_from_high_pct >= 20.0)
            and ret_20d <= 14.0
            and ret_5d <= 8.5
            and disparity_20_val <= 105.5
        )
        is_overextended_high = bool(
            pos_in_52w_pct >= 82.0
            or ret_5d >= 12.0
            or ret_20d >= 20.0
            or ret_60d >= 35.0
            or disparity_20_val >= 108.5
        )

        base_vol = float(np.median(v_arr[-35:-5])) if n >= 35 else float(v_arr.mean())
        base_vol = max(1.0, base_vol)

        max_recent3_spike = 1.0
        max_recent15_spike = 1.0
        spike_low_price = 0.0

        lookback_limit = min(15, n - 2)
        for lb in range(1, lookback_limit + 1):
            idx = n - lb
            day_c = c_arr[idx]
            day_o = o_arr[idx]
            prev_c = c_arr[idx - 1]
            day_chg_pct = ((day_c / max(0.01, prev_c)) - 1.0) * 100.0
            if day_c >= day_o and day_chg_pct >= 1.5:
                v_ratio = float(v_arr[idx]) / base_vol
                if lb <= 3 and v_ratio > max_recent3_spike:
                    max_recent3_spike = v_ratio
                if v_ratio > max_recent15_spike:
                    max_recent15_spike = v_ratio
                    spike_low_price = float(l_arr[idx])

        bottom_vol_spike_ratio = round(max(max_recent3_spike, max_recent15_spike), 1)
        bonus = 0.0
        bottom_breakout_detected = False
        pattern_label = "일반 구간"
        reasons: list[str] = []

        if is_bottom_zone:
            if max_recent3_spike >= 2.5 and close_p >= ma20 * 0.98:
                bottom_breakout_detected = True
                bonus = min(14.0, round(10.0 + (max_recent3_spike - 2.5) * 0.8, 1))
                pattern_label = f"🌋 바닥권 대량거래 직격 돌파 ({max_recent3_spike:.1f}배 폭발)"
                reasons.append(
                    f"[🌋바닥권 대량거래 폭발 AI] 52주 바닥권(위치 {pos_in_52w_pct:.0f}% · 고점대비 -{drawdown_from_high_pct:.0f}%)에서 "
                    f"거래량이 평소 대비 {max_recent3_spike:.1f}배 대폭발하며 20일선을 돌파한 특급 초입 시그널 (+{bonus:.1f}점 가점)"
                )
            elif max_recent15_spike >= 2.0 and close_p >= max(spike_low_price, ma20 * 0.96):
                bottom_breakout_detected = True
                bonus = min(12.0, round(8.0 + (max_recent15_spike - 2.0) * 0.7, 1))
                pattern_label = f"🌋 바닥권 세력 기준봉({max_recent15_spike:.1f}배) 후 눌림목 맥점"
                reasons.append(
                    f"[🌋바닥권 기관기준봉 AI] 바닥권(52주 위치 {pos_in_52w_pct:.0f}%)에서 거래량 {max_recent15_spike:.1f}배 기준봉 출현 후 "
                    f"지지선 위에서 눌림목을 완성한 발사 직전 타점 (+{bonus:.1f}점 가점)"
                )
            elif max_recent15_spike >= 1.5 and close_p >= ma20 * 0.98:
                bottom_breakout_detected = True
                bonus = 6.5
                pattern_label = f"🌱 바닥권 거래량 유입({max_recent15_spike:.1f}배) & 20일선 안착"
                reasons.append(
                    f"[🌱바닥권 수급유입 AI] 바닥권(52주 위치 {pos_in_52w_pct:.0f}%)에서 거래량({max_recent15_spike:.1f}배)이 실리며 20일선 위로 안착 (+{bonus:.1f}점 가점)"
                )
            elif pos_in_52w_pct <= 38.0 and close_p >= ma20:
                bonus = 4.0
                pattern_label = "🌱 진성 바닥권 20일선 회복 초입"
                reasons.append(f"[🌱바닥권 가격매력] 52주 저점 부근(위치 {pos_in_52w_pct:.0f}%)에서 20일선 상향 안착 (+{bonus:.1f}점 가점)")
        elif is_overextended_high:
            penalty = 10.0
            if ret_5d >= 15.0 or ret_20d >= 24.0 or pos_in_52w_pct >= 90.0 or disparity_20_val >= 111.0:
                penalty = 16.0
            bonus = -penalty
            pattern_label = f"🚫 기상승 고점과열 차단 (52주위치 {pos_in_52w_pct:.0f}% · 5일 {ret_5d:+.1f}% · 20일 {ret_20d:+.1f}%)"
            reasons.append(
                f"[🚫고점추격매수 원천차단] 이미 많이 오른 고점/과열 구간(52주 위치 {pos_in_52w_pct:.0f}% · 5일 {ret_5d:+.1f}% · 이격도 {disparity_20_val:.1f}%)으로 매수 배제 ({bonus:.1f}점)"
            )

        return {
            "bottom_bonus": bonus,
            "bottom_breakout_detected": bottom_breakout_detected,
            "is_bottom_zone": is_bottom_zone,
            "is_overextended_high": is_overextended_high,
            "pos_in_52w_pct": pos_in_52w_pct,
            "drawdown_from_high_pct": drawdown_from_high_pct,
            "bottom_vol_spike_ratio": bottom_vol_spike_ratio,
            "bottom_pattern_label": pattern_label,
            "bottom_reasons": reasons,
        }


class DonchianMinerviniMasterSubAgent:
    @staticmethod
    def evaluate(df: pd.DataFrame, rs_rating: int | None = None) -> dict:
        return evaluate_master_signals(df, rs_rating=rs_rating)


class BottomVolumeBreakoutAgent:
    def __init__(self):
        self.stealth_accum_sub_agent = StealthAccumulationSubAgent()
        self.bottom_spike_sub_agent = BottomVolumeSpikeSubAgent()
        self.master_signal_sub_agent = DonchianMinerviniMasterSubAgent()

    @staticmethod
    def evaluate(df: pd.DataFrame) -> dict:
        return BottomVolumeSpikeSubAgent.evaluate_bottom_spike(df)


class MinuteVwapBreakoutSubAgent:
    """
    [Sub-Agent 5-1] 🇫🇷 듀퐁 스탠다드(Dupont Standard) 박스권 지지·저항 · 중간선(Medium Line) & 1분/5분봉 VWAP 돌파 서브 에이전트 (미국 달러 호가 완벽 대응)
    """

    @staticmethod
    def evaluate_vwap_and_ma(df_min: pd.DataFrame) -> dict:
        mc = df_min["close"].to_numpy(dtype=np.float64)
        mo = df_min["open"].to_numpy(dtype=np.float64)
        mh = df_min["high"].to_numpy(dtype=np.float64)
        ml = df_min["low"].to_numpy(dtype=np.float64)
        mv = df_min["volume"].to_numpy(dtype=np.float64)

        cur_mc = float(mc[-1])
        typ_price = (mh + ml + mc) / 3.0
        total_mv = float(mv.sum())
        vwap_price = float((typ_price * mv).sum() / total_mv) if total_mv > 0 else float(mc.mean())
        above_vwap = cur_mc >= vwap_price * 0.999

        min_ma5 = float(mc[-5:].mean()) if len(mc) >= 5 else cur_mc
        min_ma20 = float(mc[-20:].mean()) if len(mc) >= 20 else float(mc.mean())
        min_ma60 = float(mc[-60:].mean()) if len(mc) >= 60 else min_ma20
        min_ma_aligned = cur_mc >= min_ma5 and min_ma5 >= min_ma20 * 0.998

        if len(mh) >= 18:
            box_high = float(mh[-25:-2].max()) if len(mh) >= 25 else float(mh[-18:-2].max())
            box_low = float(ml[-25:-2].min()) if len(ml) >= 25 else float(ml[-18:-2].min())
        elif len(mh) >= 6:
            box_high = float(mh[:-1].max())
            box_low = float(ml[:-1].min())
        else:
            box_high = float(mh.max())
            box_low = float(ml.min())

        box_range = max(0.01, box_high - box_low)
        dupont_medium_line = (box_high + box_low) / 2.0
        box_width_pct = round((box_range / max(0.01, box_low)) * 100.0, 2)

        above_medium_line = cur_mc >= dupont_medium_line
        prev_below_medium = float(mc[-3:-1].min()) <= dupont_medium_line * 1.003 if len(mc) >= 3 else True
        medium_line_rebound = bool(above_medium_line and prev_below_medium and cur_mc >= float(mo[-1]))

        prev_15m_high = float(mh[-18:-3].max()) if len(mh) >= 18 else float(mh[:-1].max())
        broke_15m_high = float(mh[-3:].max()) >= prev_15m_high * 0.999
        true_box_breakout = bool(cur_mc >= box_high * 0.998 and cur_mc >= float(mo[-1]))
        recent_spike_high = float(mh[-3:].max()) if len(mh) >= 3 else float(mh[-1])
        box_fakeout_trap = bool(
            recent_spike_high >= box_high * 1.001
            and cur_mc < box_high * 0.999
            and (cur_mc < float(mo[-1]) or (recent_spike_high - cur_mc) > (cur_mc - float(ml[-1])) * 1.2)
        )

        return {
            "cur_mc": round_to_us_tick(cur_mc),
            "vwap_price": round_to_us_tick(vwap_price),
            "above_vwap": above_vwap,
            "min_ma5": round_to_us_tick(min_ma5),
            "min_ma20": round_to_us_tick(min_ma20),
            "min_ma60": round_to_us_tick(min_ma60),
            "min_ma_aligned": min_ma_aligned,
            "broke_15m_high": broke_15m_high,
            "dupont_box_high": round_to_us_tick(box_high),
            "dupont_box_low": round_to_us_tick(box_low),
            "dupont_medium_line": round_to_us_tick(dupont_medium_line),
            "dupont_box_width_pct": box_width_pct,
            "above_medium_line": above_medium_line,
            "medium_line_rebound": medium_line_rebound,
            "true_box_breakout": true_box_breakout,
            "box_fakeout_trap": box_fakeout_trap,
        }


class IntradayVolumeSurgeSubAgent:
    @staticmethod
    def evaluate_intraday_surge(df_min: pd.DataFrame) -> dict:
        mc = df_min["close"].to_numpy(dtype=np.float64)
        mo = df_min["open"].to_numpy(dtype=np.float64)
        mh = df_min["high"].to_numpy(dtype=np.float64)
        ml = df_min["low"].to_numpy(dtype=np.float64)
        mv = df_min["volume"].to_numpy(dtype=np.float64)

        cur_mc = float(mc[-1])
        m5_high = float(mh[-5:].max()) if len(mh) >= 5 else float(mh.max())
        m5_low = float(ml[-5:].min()) if len(ml) >= 5 else float(ml.min())
        m5_range = max(0.01, m5_high - m5_low)
        candle_close_pos_pct = round(((cur_mc - m5_low) / m5_range) * 100.0, 1)

        base_min_vol = max(1.0, float(mv[-25:-5].mean())) if len(mv) >= 25 else max(1.0, float(mv.mean()))
        recent_bull_vols = [
            float(mv[idx]) for idx in range(max(0, len(mc) - 5), len(mc))
            if mc[idx] >= mo[idx]
        ]
        max_recent_min_vol = max(recent_bull_vols) if recent_bull_vols else float(mv[-1])
        min_vol_surge_ratio = round(max_recent_min_vol / base_min_vol, 2)
        bull_min_cnt = sum(1 for idx in range(max(0, len(mc) - 5), len(mc)) if mc[idx] >= mo[idx])

        look_n = min(6, len(mc))
        buy_pressure_sum = 0.0
        sell_pressure_sum = 0.0
        for idx in range(len(mc) - look_n, len(mc)):
            c_i, o_i, h_i, l_i, v_i = float(mc[idx]), float(mo[idx]), float(mh[idx]), float(ml[idx]), max(1.0, float(mv[idx]))
            rng_i = max(0.01, h_i - l_i)
            bp_unit = ((c_i - l_i) / rng_i) * (1.25 if c_i >= o_i else 0.75)
            sp_unit = ((h_i - c_i) / rng_i) * (1.25 if c_i < o_i else 0.75)
            buy_pressure_sum += bp_unit * v_i
            sell_pressure_sum += sp_unit * v_i

        tot_pressure = max(1.0, buy_pressure_sum + sell_pressure_sum)
        dupont_buy_pressure_pct = round((buy_pressure_sum / tot_pressure) * 100.0, 1)
        hidden_selling_divergence = bool(cur_mc >= float(mo[-1]) and dupont_buy_pressure_pct < 48.0)

        bullish_engulfing = False
        if len(mc) >= 3:
            for k in range(len(mc) - 2, len(mc)):
                prev_o, prev_c = float(mo[k - 1]), float(mc[k - 1])
                cur_o, cur_c = float(mo[k]), float(mc[k])
                if prev_c <= prev_o and cur_c > cur_o and cur_c >= prev_o and cur_o <= prev_c:
                    bullish_engulfing = True
                    break

        return {
            "candle_close_pos_pct": candle_close_pos_pct,
            "min_vol_surge_ratio": min_vol_surge_ratio,
            "bull_min_cnt": bull_min_cnt,
            "dupont_buy_pressure_pct": dupont_buy_pressure_pct,
            "hidden_selling_divergence": hidden_selling_divergence,
            "bullish_engulfing": bullish_engulfing,
        }


class WickAndOverheatGuardSubAgent:
    @staticmethod
    def check_entry_candle_safety(
        price: float,
        intraday_high: float,
        intraday_open: float,
        chg_rate: float,
        max_upper_wick_pct: float = -2.8,
        require_bullish: bool = True,
        stage_num: int = 3,
        intraday_low: float = 0.0,
        dupont_buy_pressure_pct: float | None = None,
        dupont_fakeout: bool = False,
        disparity_20: float = 100.0,
        pos_in_52w_pct: float = 40.0,
        is_overextended_high: bool = False,
    ) -> dict:
        if dupont_fakeout:
            return {
                "passed": False,
                "safe": False,
                "skip_status": "SKIPPED_DUPONT_FAKEOUT",
                "reason": "[🇫🇷듀퐁 스탠다드 · 가짜돌파(Fakeout) 차단] 박스권 저항선 돌파 시도 후 매도 압력 출회로 밀리는 가짜 돌파가 감지되어 진입을 차단합니다.",
            }
        if dupont_buy_pressure_pct is not None and dupont_buy_pressure_pct < 46.0:
            return {
                "passed": False,
                "safe": False,
                "skip_status": "SKIPPED_DUPONT_SELL_PRESSURE",
                "reason": f"[🇫🇷듀퐁 스탠다드 · 내부 매도압력 우위 차단] 내부 순매수 압력({dupont_buy_pressure_pct:.1f}%)보다 저항선 매도 압력이 더 커서 추격매수를 차단합니다.",
            }
        max_day_surge = 5.5 if stage_num <= 2 else 7.5
        if chg_rate >= max_day_surge:
            return {
                "passed": False,
                "safe": False,
                "skip_status": "SKIPPED_OVERHEAT",
                "reason": f"[🚫고점 추격매수 원천차단] 당일 등락률 +{chg_rate:.1f}%로 이미 많이 오른 과열 구간(상한 +{max_day_surge:.1f}%)이므로 매수를 차단합니다.",
            }
        if is_overextended_high or disparity_20 >= 108.5 or pos_in_52w_pct >= 82.0:
            return {
                "passed": False,
                "safe": False,
                "skip_status": "SKIPPED_HIGH_ZONE",
                "reason": f"[🚫기상승 고점권 매수차단] 이미 많이 오른 구간(20일선 이격도 {disparity_20:.1f}% · 52주 고저위치 {pos_in_52w_pct:.0f}%)이므로 추격매수를 차단합니다.",
            }
        if intraday_high > 0:
            upper_wick_drop_pct = ((price - intraday_high) / intraday_high) * 100.0
            if upper_wick_drop_pct <= max_upper_wick_pct:
                return {
                    "passed": False,
                    "safe": False,
                    "skip_status": "SKIPPED_WICK",
                    "reason": f"[🇫🇷듀퐁 스탠다드 · 저항선 윗꼬리 Fakeout 방어] 당일 고가(${intraday_high:,.2f}) 대비 {upper_wick_drop_pct:.1f}% 밀림 감지 -> 패스합니다.",
                }
            if intraday_low > 0 and (intraday_high - intraday_low) > 0:
                intraday_medium = (intraday_high + intraday_low) / 2.0
                if price < intraday_medium and upper_wick_drop_pct <= -1.8:
                    return {
                        "passed": False,
                        "safe": False,
                        "skip_status": "SKIPPED_BELOW_DUPONT_MEDIUM",
                        "reason": f"[🇫🇷듀퐁 스탠다드 · 중간선(${intraday_medium:,.2f}) 하회 매도압력 방어] 현재가(${price:,.2f})가 당일 박스 중간선 아래로 밀려 진입을 보류합니다.",
                    }
        if require_bullish and intraday_open > 0 and price < intraday_open:
            return {
                "passed": False,
                "safe": False,
                "skip_status": "SKIPPED_BEAR_CANDLE",
                "reason": f"[🎯Sub-Agent 5-3 · 당일 음봉 진입방어] 현재가(${price:,.2f})가 시초가(${intraday_open:,.2f}) 하회 중 -> 음봉 물림 방지를 위해 패스합니다.",
            }
        return {"passed": True, "safe": True, "skip_status": "OK", "reason": ""}


class UltraScalpingMomentumAgent:
    def __init__(self):
        self.vwap_sub_agent = MinuteVwapBreakoutSubAgent()
        self.vol_surge_sub_agent = IntradayVolumeSurgeSubAgent()
        self.wick_guard_sub_agent = WickAndOverheatGuardSubAgent()

    @staticmethod
    def evaluate(
        df: pd.DataFrame,
        df_min: pd.DataFrame | None = None,
        adr_pct: float = 3.0,
        trading_value: int = 0,
    ) -> dict:
        if len(df) < 15:
            return {
                "scalp_bonus": 0.0,
                "scalping_signal_detected": False,
                "dupont_standard_passed": False,
                "dupont_buy_pressure_pct": 50.0,
                "dupont_medium_line": 0.0,
                "dupont_box_high": 0.0,
                "dupont_box_low": 0.0,
                "dupont_fakeout_detected": False,
                "candle_close_pos_pct": 50.0,
                "vol_surge_5d_ratio": 1.0,
                "intraday_chg_pct": 0.0,
                "scalp_pattern_label": "일반",
                "scalp_reasons": [],
            }

        c_arr = df["close"].to_numpy(dtype=np.float64)
        o_arr = df["open"].to_numpy(dtype=np.float64)
        h_arr = df["high"].to_numpy(dtype=np.float64)
        l_arr = df["low"].to_numpy(dtype=np.float64)
        v_arr = df["volume"].to_numpy(dtype=np.float64)

        close_p = float(c_arr[-1])
        open_p = float(o_arr[-1]) or close_p
        high_p = max(float(h_arr[-1]), close_p)
        low_p = min(float(l_arr[-1]), close_p) if float(l_arr[-1]) > 0 else close_p
        prev_c = float(c_arr[-2]) if len(c_arr) >= 2 else close_p
        intraday_chg_pct = round(((close_p / max(0.01, prev_c)) - 1.0) * 100.0, 2)

        if df_min is not None and not df_min.empty and len(df_min) >= 10:
            vwap_res = MinuteVwapBreakoutSubAgent.evaluate_vwap_and_ma(df_min)
            surge_res = IntradayVolumeSurgeSubAgent.evaluate_intraday_surge(df_min)

            cur_mc = vwap_res["cur_mc"]
            vwap_price = vwap_res["vwap_price"]
            above_vwap = vwap_res["above_vwap"]
            min_ma20 = vwap_res["min_ma20"]
            min_ma_aligned = vwap_res["min_ma_aligned"]
            broke_15m_high = vwap_res["broke_15m_high"]
            box_high = vwap_res["dupont_box_high"]
            box_low = vwap_res["dupont_box_low"]
            medium_line = vwap_res["dupont_medium_line"]
            above_medium = vwap_res["above_medium_line"]
            medium_rebound = vwap_res["medium_line_rebound"]
            true_box_breakout = vwap_res["true_box_breakout"]
            box_fakeout = vwap_res["box_fakeout_trap"]

            candle_close_pos_pct = surge_res["candle_close_pos_pct"]
            min_vol_surge_ratio = surge_res["min_vol_surge_ratio"]
            bull_min_cnt = surge_res["bull_min_cnt"]
            buy_pressure_pct = surge_res["dupont_buy_pressure_pct"]
            hidden_selling = surge_res["hidden_selling_divergence"]
            bullish_engulfing = surge_res["bullish_engulfing"]

            scalp_bonus = 0.0
            scalping_signal_detected = False
            dupont_standard_passed = False
            pattern_label = "분봉 중립"
            reasons: list[str] = []

            if box_fakeout or hidden_selling:
                scalp_bonus = -8.0 if box_fakeout else -5.5
                pattern_label = f"⚠️ [듀퐁 Fakeout차단] 박스저항(${box_high:,.2f}) 가짜돌파·매도압력 우위(매수압력 {buy_pressure_pct:.0f}%)"
                reasons.append(
                    f"[🇫🇷듀퐁 스탠다드 Fakeout 경고] 저항선(${box_high:,.2f}) 돌파 실패 후 내부 매도압력 우세(매수압력 {buy_pressure_pct:.0f}%) 감지 ({scalp_bonus:.1f}점)"
                )
            elif (
                above_vwap
                and above_medium
                and (true_box_breakout or broke_15m_high)
                and buy_pressure_pct >= 62.0
                and min_vol_surge_ratio >= 1.5
                and -1.0 <= intraday_chg_pct <= 13.5
            ):
                scalping_signal_detected = True
                dupont_standard_passed = True
                engulf_add = 1.2 if bullish_engulfing else 0.0
                scalp_bonus = min(
                    14.0,
                    round(9.5 + min(3.0, (min_vol_surge_ratio - 1.4) * 0.8) + ((buy_pressure_pct - 60.0) * 0.08) + engulf_add, 1),
                )
                engulf_tag = "·상승장악형" if bullish_engulfing else ""
                pattern_label = (
                    f"🇫🇷⚡ [듀퐁스탠다드 1순위·진성돌파] 박스저항(${box_high:,.2f})·중간선(${medium_line:,.2f}) 돌파 "
                    f"(매수압력 {buy_pressure_pct:.0f}%·거래량 {min_vol_surge_ratio:.1f}배{engulf_tag})"
                )
                reasons.append(
                    f"[🇫🇷듀퐁 스탠다드 최우선 타점] 박스권(${box_low:,.2f}~${box_high:,.2f}, 중간선 ${medium_line:,.2f}) 진성 돌파! "
                    f"내부 순매수 압력 {buy_pressure_pct:.0f}% & 분봉 거래량 {min_vol_surge_ratio:.1f}배 폭발{engulf_tag} (+{scalp_bonus:.1f}점)"
                )
            elif (
                above_vwap
                and (medium_rebound or (above_medium and min_ma_aligned))
                and buy_pressure_pct >= 57.0
                and (min_vol_surge_ratio >= 1.20 or bullish_engulfing or bull_min_cnt >= 3)
                and -1.5 <= intraday_chg_pct <= 12.5
            ):
                scalping_signal_detected = True
                dupont_standard_passed = True
                scalp_bonus = min(11.5, round(7.8 + (min_vol_surge_ratio - 1.0) * 1.1 + (1.0 if bullish_engulfing else 0.0), 1))
                pattern_label = (
                    f"🇫🇷⚡ [듀퐁스탠다드·중간선돌파] 박스지지(${box_low:,.2f}) 반등 ➔ 중간선(${medium_line:,.2f}) 안착 "
                    f"(매수압력 {buy_pressure_pct:.0f}%)"
                )
                reasons.append(
                    f"[🇫🇷듀퐁 스탠다드 중간선 맥점] 박스권 지지선(${box_low:,.2f}) 반등 후 중간선(${medium_line:,.2f}) 및 VWAP(${vwap_price:,.2f}) 돌파! (+{scalp_bonus:.1f}점)"
                )
            elif above_vwap and cur_mc >= min_ma20 and buy_pressure_pct >= 53.0:
                scalp_bonus = 4.0
                pattern_label = f"⚡ [듀퐁 순항] 중간선(${medium_line:,.2f})·VWAP 상단 매수압력({buy_pressure_pct:.0f}%) 우위"
            elif not above_vwap and cur_mc < medium_line and buy_pressure_pct <= 44.0:
                scalp_bonus = -6.0
                pattern_label = f"⚠️ [듀퐁 이탈] 중간선(${medium_line:,.2f})·VWAP 하향 이탈 & 매도압력 우세"

            return {
                "scalp_bonus": scalp_bonus,
                "scalping_signal_detected": scalping_signal_detected,
                "dupont_standard_passed": dupont_standard_passed,
                "dupont_buy_pressure_pct": buy_pressure_pct,
                "dupont_medium_line": round_to_us_tick(medium_line),
                "dupont_box_high": round_to_us_tick(box_high),
                "dupont_box_low": round_to_us_tick(box_low),
                "dupont_fakeout_detected": bool(box_fakeout or hidden_selling),
                "candle_close_pos_pct": candle_close_pos_pct,
                "vol_surge_5d_ratio": min_vol_surge_ratio,
                "intraday_chg_pct": intraday_chg_pct,
                "scalp_pattern_label": pattern_label,
                "scalp_reasons": reasons,
            }

        # 일봉 기반 듀퐁 스탠다드 박스권·중간선·매수압력 평가
        box_lookback = min(10, len(h_arr) - 1)
        box_high_d = float(h_arr[-box_lookback - 1:-1].max()) if box_lookback >= 2 else float(h_arr[-1])
        box_low_d = float(l_arr[-box_lookback - 1:-1].min()) if box_lookback >= 2 else float(l_arr[-1])
        medium_line_d = (box_high_d + box_low_d) / 2.0

        prev_h = float(h_arr[-2]) if len(h_arr) >= 2 else close_p
        prev_o = float(o_arr[-2]) if len(o_arr) >= 2 else prev_c
        ma5 = float(c_arr[-5:].mean())
        candle_range = max(0.01, high_p - low_p)
        candle_close_pos_pct = round(((close_p - low_p) / candle_range) * 100.0, 1)
        upper_wick_pct = round(((high_p - close_p) / max(0.01, high_p)) * 100.0, 2)

        avg_vol_5d = max(1.0, float(v_arr[-6:-1].mean())) if len(v_arr) >= 6 else max(1.0, float(v_arr.mean()))
        vol_surge_5d_ratio = round(float(v_arr[-1]) / avg_vol_5d, 2)

        is_bull_candle = close_p >= open_p
        above_ma5 = close_p >= ma5
        above_medium_d = close_p >= medium_line_d
        broke_prev_high = close_p >= prev_h * 0.998
        true_box_brk_d = close_p >= box_high_d * 0.995 and is_bull_candle
        bullish_engulf_d = bool(prev_c <= prev_o and is_bull_candle and close_p >= prev_o and open_p <= prev_c)

        bp_d, sp_d = 0.0, 0.0
        for idx in range(max(0, len(c_arr) - 3), len(c_arr)):
            ci, oi, hi, li, vi = float(c_arr[idx]), float(o_arr[idx]), float(h_arr[idx]), float(l_arr[idx]), max(1.0, float(v_arr[idx]))
            rg = max(0.01, hi - li)
            bp_d += ((ci - li) / rg) * (1.25 if ci >= oi else 0.75) * vi
            sp_d += ((hi - ci) / rg) * (1.25 if ci < oi else 0.75) * vi
        buy_pressure_d_pct = round((bp_d / max(1.0, bp_d + sp_d)) * 100.0, 1)

        fakeout_d = bool(
            (high_p >= box_high_d * 1.002 and close_p < box_high_d * 0.985 and upper_wick_pct >= 2.8)
            or (is_bull_candle and upper_wick_pct >= 3.5 and candle_close_pos_pct < 45.0)
        )

        scalp_bonus = 0.0
        scalping_signal_detected = False
        dupont_standard_passed = False
        pattern_label = "분봉 일반"
        reasons = []

        if fakeout_d:
            scalp_bonus = -7.0
            pattern_label = f"⚠️ [듀퐁 Fakeout차단] 저항선(${box_high_d:,.2f}) 가짜돌파·윗꼬리({upper_wick_pct:.1f}%) 매물출회"
            reasons.append(f"[🇫🇷듀퐁 스탠다드 Fakeout 차단] 저항선 돌파 시도 후 윗꼬리({upper_wick_pct:.1f}%) 매물 출회 ({scalp_bonus:.1f}점)")
        elif is_bull_candle and above_medium_d and above_ma5 and 0.4 <= intraday_chg_pct <= 12.5:
            if (true_box_brk_d or broke_prev_high or bullish_engulf_d) and candle_close_pos_pct >= 65.0 and buy_pressure_d_pct >= 58.0 and vol_surge_5d_ratio >= 1.15:
                scalping_signal_detected = True
                dupont_standard_passed = True
                eng_b = 1.0 if bullish_engulf_d else 0.0
                scalp_bonus = min(13.0, round(8.5 + min(3.0, (vol_surge_5d_ratio - 1.1) * 1.0) + eng_b, 1))
                eng_str = "·상승장악형" if bullish_engulf_d else ""
                pattern_label = (
                    f"🇫🇷⚡ [듀퐁스탠다드 1순위] 박스중간선(${medium_line_d:,.2f})·저항 돌파 "
                    f"(매수압력 {buy_pressure_d_pct:.0f}%·거래량 {vol_surge_5d_ratio:.1f}배{eng_str})"
                )
                reasons.append(
                    f"[🇫🇷듀퐁 스탠다드 최우선 타점] 박스권 중간선(${medium_line_d:,.2f})·저항선(${box_high_d:,.2f}) 진성 돌파! "
                    f"순매수 압력 {buy_pressure_d_pct:.0f}% & 거래량 {vol_surge_5d_ratio:.1f}배{eng_str} (+{scalp_bonus:.1f}점)"
                )
            elif candle_close_pos_pct >= 60.0 and buy_pressure_d_pct >= 54.0 and vol_surge_5d_ratio >= 0.95:
                scalping_signal_detected = True
                dupont_standard_passed = True
                scalp_bonus = min(9.0, round(5.8 + max(0.0, vol_surge_5d_ratio - 0.95) * 1.1, 1))
                pattern_label = f"🇫🇷⚡ [듀퐁스탠다드·중간선지지] 중간선(${medium_line_d:,.2f}) 안착 순매수(압력 {buy_pressure_d_pct:.0f}%)"
                reasons.append(f"[🇫🇷듀퐁 스탠다드 중간선 지지] 듀퐁 박스 중간선(${medium_line_d:,.2f}) 상단 안착 & 순매수 압력 {buy_pressure_d_pct:.0f}% (+{scalp_bonus:.1f}점)")
        elif not is_bull_candle and (upper_wick_pct >= 3.5 or intraday_chg_pct <= -2.0 or buy_pressure_d_pct <= 42.0):
            scalp_bonus = -5.5
            pattern_label = f"⚠️ [듀퐁 매도압력회피] 윗꼬리({upper_wick_pct:.1f}%)·매도압력 우위(매수압력 {buy_pressure_d_pct:.0f}%)"

        return {
            "scalp_bonus": scalp_bonus,
            "scalping_signal_detected": scalping_signal_detected,
            "dupont_standard_passed": dupont_standard_passed,
            "dupont_buy_pressure_pct": buy_pressure_d_pct,
            "dupont_medium_line": round_to_us_tick(medium_line_d),
            "dupont_box_high": round_to_us_tick(box_high_d),
            "dupont_box_low": round_to_us_tick(box_low_d),
            "dupont_fakeout_detected": fakeout_d,
            "candle_close_pos_pct": candle_close_pos_pct,
            "vol_surge_5d_ratio": vol_surge_5d_ratio,
            "intraday_chg_pct": intraday_chg_pct,
            "scalp_pattern_label": pattern_label,
            "scalp_reasons": reasons,
        }


class UniverseCollectorSubAgent:
    @staticmethod
    def collect_universe(
        market_option: str = "ALL",
        min_market_cap: int = MIN_MARKET_CAP_DEFAULT,
        force_refresh: bool = True,
    ) -> list[dict]:
        return fetch_all_stocks_above_market_cap(
            market_option=market_option,
            min_market_cap=min_market_cap,
            force_refresh=force_refresh,
        )


class Top50VolumeLiquiditySubAgent:
    @staticmethod
    def tag_and_prioritize_top50_volume(items: list[dict]) -> list[dict]:
        by_volume = sorted(items, key=lambda x: int(x.get("volume", 0)), reverse=True)
        for v_rank, item in enumerate(by_volume, start=1):
            item["volume_rank"] = v_rank
            item["is_top50_volume"] = v_rank <= 50

        def _priority_key(item: dict) -> float:
            if item.get("is_top50_volume"):
                return 1e18 + float(51 - int(item.get("volume_rank", 50))) * 1e15
            tr_v = item.get("trading_value", 0)
            chg = item.get("change_rate", 0.0)
            zone_boost = 4.0 if -3.5 <= chg <= 6.5 else (2.0 if 6.5 < chg <= 12.0 else 0.4)
            return float(tr_v) * zone_boost

        items.sort(key=_priority_key, reverse=True)
        return items

    @staticmethod
    def compute_top50_bonus(volume_rank: int, is_top50_volume: bool, intraday_chg_pct: float) -> tuple[float, str]:
        if is_top50_volume and intraday_chg_pct > -3.5:
            b = 5.0 if volume_rank <= 10 else (4.0 if volume_rank <= 30 else 3.0)
            return b, f"[🔥미국증시 거래량 Top 50 우선반영] 나스닥·뉴욕 거래량 {volume_rank}위 폭발적 유동성 주도주 (+{b:.1f}점 우선 가점)"
        return 0.0, ""


class InstitutionalSupplySubAgent:
    """
    [Sub-Agent 3-3] 🏦 월스트리트 기관·스마트머니 블록 수급 및 공매도·밸류에이션 평가 서브 에이전트
    """

    @staticmethod
    def evaluate_supply_score(inst_net_5d: int, frgn_net_5d: int, inst_buy_days: int, frgn_buy_days: int) -> tuple[float, list[str]]:
        supply_score = 0.0
        reasons: list[str] = []
        if inst_net_5d > 0 and frgn_net_5d > 0:
            supply_score += 13.5
            reasons.append(f"[CAN SLIM 월가 기관후원] 기관·외인 스마트머니 5일 동반 순매수 유입")
        elif inst_net_5d > 0 or frgn_net_5d > 0:
            supply_score += 9.5
            reasons.append(f"[월가 기관 수급 유입] 최근 5일 스마트머니 순매수 우위 유지")

        continuity_bonus = min(6.5, (inst_buy_days + frgn_buy_days) * 1.1)
        supply_score = min(20.0, round(supply_score + continuity_bonus, 1))
        return supply_score, reasons


class SwingAnalyzer:
    """
    [미국 나스닥(NASDAQ)·뉴욕증시(NYSE) 시가총액 $2B+ 전 종목 & 24종 1X 미국 ETF 멀티스레드 스윙 & 분봉 스캘핑 통합 분석 엔진] (100점 만점)
    """

    def __init__(self, kis_client: KISClient | None = None, dart_client: OpenDartClient | None = None):
        self.kis = kis_client or KISClient()
        self.dart = dart_client or OpenDartClient()
        self.bottom_agent = BottomVolumeBreakoutAgent()
        self.news_trend_agent = NewsTrendCatalystAgent()
        self.scalp_agent = UltraScalpingMomentumAgent()
        self.universe_sub_agent = UniverseCollectorSubAgent()
        self.top50_vol_sub_agent = Top50VolumeLiquiditySubAgent()
        self.supply_sub_agent = InstitutionalSupplySubAgent()
        self.bday = get_latest_business_day()

    def _get_reuters_and_exch(self, ticker: str, market_label: str = "NASDAQ", bulk_snapshot: dict | None = None) -> tuple[str, str]:
        tk = str(ticker).strip().upper()
        if bulk_snapshot and bulk_snapshot.get("reuters_code"):
            return str(bulk_snapshot["reuters_code"]), str(bulk_snapshot.get("market", market_label)).upper()
        if tk in _TICKER_NAME_CACHE:
            _, mkt, r_code = _TICKER_NAME_CACHE[tk]
            return r_code, mkt
        excd = get_kis_excd(tk, "NAS")
        if excd == "NYS":
            return tk, "NYSE"
        if excd == "AMS":
            return tk, "AMEX"
        return f"{tk}.O", "NASDAQ"

    def _get_ohlcv_dataframe(self, ticker: str, reuters_code: str = "", market_label: str = "NASDAQ") -> pd.DataFrame:
        """
        네이버 해외주식 일봉 JSON API(/chart/foreign/item/{reutersCode}?periodType=dayCandle)를 1순위로 사용하여
        미국주식 일봉을 Keep-Alive + 메모리 캐시로 초고속 조회합니다. (실패 시 KIS 해외주식 일봉 API HHDFS76240000 폴백)
        """
        tk = str(ticker).strip().upper()
        now_ts = time.time()
        cached_entry = _OHLCV_CACHE.get(tk)
        if cached_entry and (now_ts - cached_entry[0] < 1800):
            return cached_entry[1]

        r_code, exch_type = self._get_reuters_and_exch(tk, market_label)
        if reuters_code:
            r_code = reuters_code

        df = pd.DataFrame()
        candidates = [r_code]
        for alt in (f"{tk}.O", tk, f"{tk}.N", f"{tk}.K", f"{tk}.P", f"{tk}.A"):
            if alt not in candidates:
                candidates.append(alt)

        for cand_code in candidates:
            try:
                url = f"https://api.stock.naver.com/chart/foreign/item/{cand_code}?periodType=dayCandle"
                resp = _FAST_SESSION.get(url, timeout=3.0)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                price_infos = data.get("priceInfos") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                if price_infos and len(price_infos) >= 20:
                    dates, opens, highs, lows, closes, vols = [], [], [], [], [], []
                    for row in price_infos[-230:]:
                        dt_s = str(row.get("localDate") or row.get("localDateTime") or "")[:8]
                        c_val = round_to_us_tick(_parse_number(row.get("closePrice") or row.get("currentPrice"), 0.0))
                        if not dt_s or c_val <= 0:
                            continue
                        o_val = round_to_us_tick(_parse_number(row.get("openPrice"), c_val)) or c_val
                        h_val = round_to_us_tick(_parse_number(row.get("highPrice"), c_val)) or c_val
                        l_val = round_to_us_tick(_parse_number(row.get("lowPrice"), c_val)) or c_val
                        v_val = int(_parse_number(row.get("accumulatedTradingVolume"), 0))
                        dates.append(dt_s)
                        opens.append(o_val)
                        highs.append(h_val)
                        lows.append(l_val)
                        closes.append(c_val)
                        vols.append(v_val)
                    if closes:
                        df = pd.DataFrame({
                            "date": dates,
                            "open": opens,
                            "high": highs,
                            "low": lows,
                            "close": closes,
                            "volume": vols,
                        })
                        break
            except Exception:
                continue

        if df.empty and self.kis.is_configured:
            try:
                rows = self.kis.get_daily_ohlcv(tk, "", self.bday)
                if rows:
                    df = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
            except Exception:
                pass

        if not df.empty:
            _OHLCV_CACHE[tk] = (now_ts, df)
        return df

    def _get_minute_ohlcv_dataframe(self, ticker: str, reuters_code: str = "", market_label: str = "NASDAQ") -> pd.DataFrame:
        """
        미국주식 당일 실시간 분봉(Minute OHLCV) 데이터를 초고속 조회합니다 (45초 메모리 캐시).
        - 1순위: 네이버 해외주식 분봉 JSON API (/chart/foreign/item/{reutersCode}/minute)
        - 2순위: 한국투자증권 해외주식 분봉조회 REST API (HHDFS76950200)
        """
        tk = str(ticker).strip().upper()
        now_ts = time.time()
        cached_min = _MINUTE_OHLCV_CACHE.get(tk)
        if cached_min and (now_ts - cached_min[0] < 45):
            return cached_min[1]

        r_code, _ = self._get_reuters_and_exch(tk, market_label)
        if reuters_code:
            r_code = reuters_code

        df_min = pd.DataFrame()
        for url in (
            f"https://api.stock.naver.com/chart/foreign/item/{r_code}/minute",
            f"https://api.stock.naver.com/chart/foreign/item/{r_code}?periodType=minute",
        ):
            try:
                resp = _FAST_SESSION.get(url, timeout=2.5)
                if resp.status_code == 200:
                    data = resp.json()
                    items = data.get("priceInfos") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                    if isinstance(items, list) and len(items) >= 10:
                        use_rows = []
                        for it in items[-120:]:
                            dt_str = str(it.get("localDateTime") or it.get("localDate") or "")
                            c_val = round_to_us_tick(_parse_number(it.get("currentPrice") or it.get("closePrice"), 0.0))
                            if c_val <= 0:
                                continue
                            o_val = round_to_us_tick(_parse_number(it.get("openPrice"), c_val)) or c_val
                            h_val = round_to_us_tick(_parse_number(it.get("highPrice"), c_val)) or c_val
                            l_val = round_to_us_tick(_parse_number(it.get("lowPrice"), c_val)) or c_val
                            v_val = int(_parse_number(it.get("accumulatedTradingVolume") or it.get("tradingVolume"), 1000))
                            use_rows.append({
                                "datetime": dt_str,
                                "open": o_val,
                                "high": h_val,
                                "low": l_val,
                                "close": c_val,
                                "volume": max(1, v_val),
                            })
                        if len(use_rows) >= 10:
                            df_min = pd.DataFrame(use_rows)
                            break
            except Exception:
                continue

        if df_min.empty and self.kis.is_configured:
            try:
                rows = self.kis.get_intraday_minute_ohlcv(tk)
                if rows:
                    df_min = pd.DataFrame(rows).sort_values("datetime").reset_index(drop=True)
            except Exception:
                pass

        if not df_min.empty:
            _MINUTE_OHLCV_CACHE[tk] = (now_ts, df_min)
        return df_min

    def _fetch_naver_integration(self, ticker: str, close_price: float, reuters_code: str = "") -> dict:
        """
        네이버 해외주식 basic API에서 PER, PBR, EPS, BPS, ROE/ROIC 추정치, 시가총액($B)을 초고속 조회합니다.
        """
        tk = str(ticker).strip().upper()
        now_ts = time.time()
        cached_nv = _NAVER_INT_CACHE.get(tk)
        if cached_nv and (now_ts - cached_nv[0] < 600):
            return cached_nv[1]

        result = {
            "per": 22.0,
            "pbr": 3.5,
            "eps": 0.0,
            "bps": 0.0,
            "cns_eps": 0.0,
            "roe": 15.0,
            "roic": 12.0,
            "foreign_rate": 0.0,
            "market_cap_eok": 50,  # 미국주식에서는 $100M(억 달러) 단위로 활용
            "inst_net_5d": 0,
            "frgn_net_5d": 0,
            "inst_buy_days": 0,
            "frgn_buy_days": 0,
        }
        r_code = reuters_code or self._get_reuters_and_exch(tk)[0]
        for cand in (r_code, f"{tk}.O", tk, f"{tk}.N"):
            if not cand:
                continue
            try:
                url = f"https://api.stock.naver.com/stock/{cand}/basic"
                resp = _FAST_SESSION.get(url, timeout=3.0)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, dict) or not data.get("stockName"):
                    continue
                for info in data.get("stockItemTotalInfos", []) or []:
                    code = str(info.get("code", "")).lower()
                    val = info.get("value", "")
                    if code == "per":
                        result["per"] = _parse_number(val, 22.0)
                    elif code == "pbr":
                        result["pbr"] = _parse_number(val, 3.5)
                    elif code == "eps":
                        result["eps"] = _parse_number(val, 0.0)
                    elif code == "bps":
                        result["bps"] = _parse_number(val, 0.0)
                    elif code == "roe":
                        result["roe"] = _parse_number(val, 15.0)

                if result["eps"] != 0 and result["bps"] > 0:
                    result["roe"] = round((result["eps"] / result["bps"]) * 100.0, 2)
                elif result["per"] > 0 and result["pbr"] > 0:
                    result["roe"] = round((result["pbr"] / result["per"]) * 100.0, 2)
                result["roic"] = round(result["roe"] * 0.82, 2)
                _NAVER_INT_CACHE[tk] = (now_ts, result)
                break
            except Exception:
                continue
        return result

    def analyze_single_stock(
        self,
        ticker: str,
        name: str,
        market_label: str = "NASDAQ",
        bulk_snapshot: dict | None = None,
        use_kis_live: bool = False,
        fetch_naver_detail: bool = True,
    ) -> dict | None:
        tk = str(ticker).strip().upper()
        now_ts = time.time()
        if bulk_snapshot is None and not use_kis_live and fetch_naver_detail:
            cached_res = _STOCK_RESULT_CACHE.get(tk)
            if cached_res and (now_ts - cached_res[0] < 15):
                return dict(cached_res[1])

        r_code = str((bulk_snapshot or {}).get("reuters_code") or "")
        df = self._get_ohlcv_dataframe(tk, reuters_code=r_code, market_label=market_label)
        if df.empty or len(df) < 30:
            return None

        snap_close = round_to_us_tick(float((bulk_snapshot or {}).get("close", 0.0) or 0.0))
        snap_vol = int((bulk_snapshot or {}).get("volume", 0) or 0)
        if snap_close > 0:
            df = df.copy()
            last_idx = df.index[-1]
            df.at[last_idx, "close"] = snap_close
            if snap_close > float(df.at[last_idx, "high"]):
                df.at[last_idx, "high"] = snap_close
            if float(df.at[last_idx, "low"]) == 0 or snap_close < float(df.at[last_idx, "low"]):
                df.at[last_idx, "low"] = snap_close
            if snap_vol > int(df.at[last_idx, "volume"]):
                df.at[last_idx, "volume"] = snap_vol

        c_arr = df["close"].to_numpy(dtype=np.float64)
        v_arr = df["volume"].to_numpy(dtype=np.float64)
        o_arr = df["open"].to_numpy(dtype=np.float64)
        close_price = round_to_us_tick(float(c_arr[-1]))
        if close_price <= 0:
            return None

        ma5 = round_to_us_tick(float(c_arr[-5:].mean()))
        ma20 = round_to_us_tick(float(c_arr[-20:].mean()))
        ma60 = round_to_us_tick(float(c_arr[-60:].mean())) if len(c_arr) >= 60 else ma20
        ma120 = round_to_us_tick(float(c_arr[-120:].mean())) if len(c_arr) >= 120 else ma60
        ma200 = round_to_us_tick(float(c_arr[-200:].mean())) if len(c_arr) >= 200 else ma120
        rsi14 = compute_rsi(c_arr, 14)

        disparity_20 = round((close_price / ma20) * 100.0, 2) if ma20 > 0 else 100.0
        ma20_prev5 = float(c_arr[-25:-5].mean()) if len(c_arr) >= 25 else ma20
        ma20_slope = round(((ma20 - ma20_prev5) / ma20_prev5) * 100.0, 2) if ma20_prev5 > 0 else 0.0

        if fetch_naver_detail:
            nv_info = self._fetch_naver_integration(tk, close_price, reuters_code=r_code)
        else:
            nv_info = {
                "per": 22.0,
                "pbr": 3.5,
                "eps": 0.0,
                "bps": 0.0,
                "cns_eps": 0.0,
                "roe": 15.0,
                "roic": 12.0,
                "foreign_rate": 0.0,
                "market_cap_eok": 50,
            }

        per = nv_info["per"]
        pbr = nv_info["pbr"]
        roe = nv_info.get("roe", 15.0)
        roic = nv_info.get("roic", 12.0)
        foreign_rate = nv_info["foreign_rate"]
        raw_mcap_usd = float((bulk_snapshot or {}).get("market_cap", 5_000_000_000) or 5_000_000_000)
        market_cap_eok = max(10, int(raw_mcap_usd // 100_000_000))  # $100M(억 달러) 단위

        # 미국 증시 월스트리트 기관 블록 거래량 프록시 산출 (최근 5영업일 양봉 달러 거래대금 vs 음봉 달러 거래대금)
        r5_c = c_arr[-5:]
        r5_o = o_arr[-5:]
        r5_prev = c_arr[-6:-1] if len(c_arr) >= 6 else r5_o
        r5_v = v_arr[-5:]
        bull_days_5 = int(np.sum((r5_c >= r5_o) | (r5_c > r5_prev)))
        up_dollar_vol = float(np.sum(r5_v[r5_c >= r5_prev] * r5_c[r5_c >= r5_prev]))
        dn_dollar_vol = float(np.sum(r5_v[r5_c < r5_prev] * r5_c[r5_c < r5_prev]))
        net_inst_usd_m = int(round((up_dollar_vol - dn_dollar_vol) / 1e6))
        inst_net_5d = net_inst_usd_m * 100_000_000
        frgn_net_5d = int(inst_net_5d * 0.6) if inst_net_5d > 0 else 0
        inst_buy_days = bull_days_5
        frgn_buy_days = max(0, bull_days_5 - 1)

        credit_rate = 1.8
        short_ratio = 2.0
        short_change_rate = -3.0
        loan_change_rate = -2.5
        loan_balance_qty = 0

        dart_info = {
            "dart_connected": False,
            "corp_code": tk,
            "ceo_nm": "",
            "bsns_year": "",
            "reprt_name": "",
            "roe": None,
            "roic": None,
            "op_margin": None,
            "debt_ratio": None,
            "rev_growth_yoy": None,
            "op_growth_yoy": None,
            "revenue_eok": 0.0,
            "op_income_eok": 0.0,
            "net_income_eok": 0.0,
            "positive_events": [],
            "negative_events": [],
            "latest_headlines": [],
            "disclosure_bonus": 0.0,
        }
        if self.dart.is_configured and (use_kis_live or tk in self.dart._mem_cache):
            try:
                dart_info = self.dart.analyze_company_multifaceted(tk, reuters_code=r_code)
                if dart_info.get("roe") is not None:
                    roe = float(dart_info["roe"])
                if dart_info.get("roic") is not None:
                    roic = float(dart_info["roic"])
            except Exception:
                pass

        if use_kis_live and self.kis.is_configured:
            cached_kis = _KIS_ENRICH_CACHE.get(tk)
            if cached_kis and (now_ts - cached_kis[0] < 300):
                kd = cached_kis[1]
                close_price = kd.get("close_price", close_price)
                per = kd.get("per", per) or per
                pbr = kd.get("pbr", pbr) or pbr
            else:
                try:
                    kis_price = self.kis.get_current_price(tk)
                    if kis_price.get("current_price", 0) > 0:
                        close_price = round_to_us_tick(float(kis_price["current_price"]))
                    if kis_price.get("per", 0) > 0:
                        per = float(kis_price["per"])
                    if kis_price.get("pbr", 0) > 0:
                        pbr = float(kis_price["pbr"])
                    _KIS_ENRICH_CACHE[tk] = (now_ts, {
                        "close_price": close_price,
                        "per": per,
                        "pbr": pbr,
                    })
                except Exception:
                    pass

        master_sig = self.bottom_agent.master_signal_sub_agent.evaluate(df, rs_rating=(bulk_snapshot or {}).get("rs_rating"))
        tt_passed = master_sig["tt_passed_count"]

        bottom_sig = self.bottom_agent.bottom_spike_sub_agent.evaluate_bottom_spike(df)
        bottom_bonus = float(bottom_sig["bottom_bonus"])

        fetch_live_news_flag = bool(use_kis_live or (bulk_snapshot or {}).get("fetch_live_news", False))
        news_sig = self.news_trend_agent.evaluate_stock_catalyst_bonus(
            ticker=tk,
            name=name,
            hot_trend_info=(bulk_snapshot or {}).get("hot_trend_info"),
            fetch_live_news=fetch_live_news_flag,
        )
        news_trend_bonus = float(news_sig["total_catalyst_bonus"])

        df_min = self._get_minute_ohlcv_dataframe(tk, reuters_code=r_code, market_label=market_label) if (fetch_naver_detail or use_kis_live) else None
        scalp_sig = self.scalp_agent.evaluate(
            df=df,
            df_min=df_min,
            adr_pct=master_sig["adr_pct"],
            trading_value=int((bulk_snapshot or {}).get("trading_value", 0)),
        )
        scalp_bonus = float(scalp_sig["scalp_bonus"])

        accum_sig = self.bottom_agent.stealth_accum_sub_agent.evaluate(
            df=df,
            inst_net_5d=inst_net_5d,
            frgn_net_5d=frgn_net_5d,
            inst_buy_days=inst_buy_days,
            frgn_buy_days=frgn_buy_days,
        )
        accum_score = accum_sig["accum_score_20"]

        reasons = list(scalp_sig["scalp_reasons"]) + list(bottom_sig["bottom_reasons"])
        if news_trend_bonus >= 1.5 or news_trend_bonus <= -2.0:
            reasons.append(f"[{news_sig['summary']}]")
        reasons.extend(accum_sig["accum_signals"])

        # [1] 리처드 돈치안 20일선 돌파 & 미너비니 Trend Template 점수 (20점 만점)
        ma_score = (tt_passed / 8.0) * 9.5
        if master_sig["donchian_channel_breakout"]:
            ma_score += 4.5
            reasons.append(f"[🐢 돈치안 20일 채널 돌파] 20일 신고가(${master_sig['donchian_upper_20']:,.2f}) 돌파 추세 분출")
        elif master_sig["ma20_fresh_cross"]:
            ma_score += 4.0
            reasons.append(f"[🐢 돈치안 20일선 돌파] 주가가 20일 이동평균선(${ma20:,.2f}) 상향 돌파 안착")
        elif master_sig["above_ma20"]:
            ma_score += 2.5
            if tt_passed >= 7:
                reasons.append(f"[미너비니 SEPA] Stage 2 상승추세 템플릿 {tt_passed}/8개 충족 & 20일선 상단 유지")
        else:
            reasons.append(f"[20일선 하단 매집구간] 아직 20일선(${ma20:,.2f}) 미돌파 상태이나 기관매집 상위권")

        if 98.0 <= disparity_20 <= 106.0:
            ma_score += 4.0
            reasons.append(f"[폭등 전 맥점] 20일선 밀착 눌림목·발사대 구간 (이격도 {disparity_20:.1f}%)")
        elif 95.5 <= disparity_20 < 98.0 or 106.0 < disparity_20 <= 110.0:
            ma_score += 2.5

        if ma20_slope > 0.2 and 40.0 <= rsi14 <= 68.0:
            ma_score += 2.0
        elif ma20_slope > 0:
            ma_score += 1.0
        ma_score = min(20.0, round(ma_score, 1))

        # [2] 대가 시그널 (12점 만점)
        master_score = 0.0
        if master_sig["rs_rating"] >= 80:
            master_score += 4.5
            reasons.append(f"[윌리엄 오닐 RS] 나스닥 상대강도 상위 {max(1, 100 - int(master_sig['rs_rating']))}% 주도주 (RS {master_sig['rs_rating']})")
        elif master_sig["rs_rating"] >= 70:
            master_score += 3.0

        if master_sig["vcp_detected"]:
            master_score += 4.0
            reasons.append(f"[미너비니 VCP] 변동성 수축 패턴 완성 (최근 변동폭 {master_sig['vcp_tightness_pct']}%)")
        elif master_sig["vcp_tightness_pct"] <= 11.0:
            master_score += 2.5

        if master_sig["pocket_pivot"]:
            master_score += 3.5
            reasons.append("[길 모랄레스 Pocket Pivot] 10일 내 최대 음봉 거래량을 압도하는 월가 기관성 양봉 매집 포착")
        master_score = min(12.0, round(master_score, 1))

        # [3] 월가 기관·스마트머니 수급 점수 (20점 만점)
        supply_score, supply_reasons = self.supply_sub_agent.evaluate_supply_score(
            inst_net_5d=inst_net_5d,
            frgn_net_5d=frgn_net_5d,
            inst_buy_days=inst_buy_days,
            frgn_buy_days=frgn_buy_days,
        )
        reasons.extend(supply_reasons)

        # [4] ROE · ROIC & PER · PBR 펀더멘털 점수 (10점 만점)
        val_score = 0.0
        if 0 < per <= 18.0:
            val_score += 2.8
        elif 18.0 < per <= 35.0:
            val_score += 2.3
        elif 35.0 < per <= 65.0:
            val_score += 1.6
        else:
            val_score += 1.0

        if 0 < pbr <= 3.0:
            val_score += 2.2
        elif 3.0 < pbr <= 8.0:
            val_score += 1.8
        else:
            val_score += 1.2

        if roe >= 20.0:
            val_score += 2.5
        elif roe >= 12.0:
            val_score += 2.0
        elif roe >= 5.0:
            val_score += 1.3
        elif roe > 0:
            val_score += 0.7

        if roic >= 15.0:
            val_score += 2.5
        elif roic >= 9.0:
            val_score += 2.0
        elif roic > 0:
            val_score += 1.2

        if dart_info.get("dart_connected"):
            val_score += float(dart_info.get("disclosure_bonus", 0.0))
            for pos_ev in dart_info.get("positive_events", [])[:1]:
                reasons.append(f"[월가 어닝/공시] {pos_ev}")

        val_score = float(np.clip(round(val_score, 1), 1.0, 10.0))
        short_score = 6.0
        loan_score = 5.5
        credit_score = 4.5

        etf_meta = classify_krx_etf(tk, name)
        if etf_meta.get("is_leveraged_etf") or not etf_meta.get("allowed", True):
            return None

        is_etf = bool(etf_meta.get("is_etf", False))
        is_inverse_etf = bool(etf_meta.get("is_inverse_etf", False))
        is_sector_etf = bool(etf_meta.get("is_sector_etf", False))
        etf_regime_bonus = 0.0
        above_ma20_override = False

        if is_etf:
            val_score = max(val_score, 8.8)
            intraday_chg = float(scalp_sig["intraday_chg_pct"])
            if intraday_chg >= 0.0:
                supply_score = max(supply_score, 14.0)

            macro_snap = dict((bulk_snapshot or {}).get("macro_snap") or self.news_trend_agent.macro_analyzer.get_global_and_domestic_market_regime())
            if (bulk_snapshot or {}).get("intraday_analysis_completed_today") is not None:
                macro_snap["intraday_analysis_completed_today"] = bool(bulk_snapshot["intraday_analysis_completed_today"])
            last_open_p = round_to_us_tick(float(df["open"].iloc[-1])) if not df.empty else close_price
            is_prio_sec = bool(news_sig.get("is_global_priority_sector") or news_sig.get("is_hot_sector"))

            etf_eval = self.news_trend_agent.etf_strategy_sub_agent.evaluate_etf_regime_score(
                ticker=tk,
                name=name,
                macro_snap=macro_snap,
                intraday_chg=intraday_chg,
                close_price=close_price,
                last_open_p=last_open_p,
                is_prio_sec=is_prio_sec,
            )
            etf_regime_bonus = float(etf_eval.get("etf_regime_bonus", 0.0))
            above_ma20_override = bool(etf_eval.get("above_ma20_override", False))
            ma_floor = float(etf_eval.get("ma_score_floor", 0.0))
            if ma_floor > 0:
                ma_score = max(ma_score, ma_floor)
                if is_inverse_etf and etf_regime_bonus > 0:
                    accum_score = max(accum_score, 14.5)
            if etf_eval.get("reason"):
                reasons.insert(0, etf_eval["reason"])

        base_score = (
            accum_score + ma_score + master_score + supply_score + val_score + short_score + loan_score + credit_score
        )

        volume_rank = int((bulk_snapshot or {}).get("volume_rank", 999))
        is_top50_volume = bool((bulk_snapshot or {}).get("is_top50_volume", False) or (1 <= volume_rank <= 50))
        top50_vol_bonus, top50_reason = self.top50_vol_sub_agent.compute_top50_bonus(
            volume_rank=volume_rank,
            is_top50_volume=is_top50_volume,
            intraday_chg_pct=float(scalp_sig["intraday_chg_pct"]),
        )
        if top50_reason:
            reasons.insert(0, top50_reason)

        total_score = float(
            np.clip(
                round(base_score + bottom_bonus + news_trend_bonus + scalp_bonus + top50_vol_bonus + etf_regime_bonus, 1),
                5.0,
                99.5,
            )
        )

        stock_sector = etf_meta["sector"] if is_etf else news_sig["sector"]
        non_leading_defensive_set = {
            "전통유틸리티·통신·필수소비재",
            "리츠·부동산·전통제조",
            "전통보험·지역은행·기타",
            "기타일반·비주도산업",
        }
        snap_macro = (bulk_snapshot or {}).get("macro_snap") or {}
        snap_hot = (bulk_snapshot or {}).get("hot_trend_info") or {}
        today_leading_secs = list(
            snap_macro.get("today_leading_sectors")
            or snap_macro.get("global_priority_sectors")
            or snap_hot.get("hot_sectors")
            or []
        )
        is_today_leading_sector = bool(
            (stock_sector not in non_leading_defensive_set)
            and (
                news_sig.get("is_hot_sector")
                or news_sig.get("is_global_priority_sector")
                or is_sector_in_leading_sectors(stock_sector, today_leading_secs)
            )
        )
        open_price_val = round_to_us_tick(float(df["open"].iloc[-1])) if not df.empty else close_price
        intraday_chg_val = float((bulk_snapshot or {}).get("change_rate", scalp_sig["intraday_chg_pct"]))
        is_rising_intraday = bool(
            intraday_chg_val >= 0.25
            and close_price >= open_price_val * 0.998
            and not scalp_sig.get("dupont_fakeout_detected", False)
            and float(scalp_sig.get("dupont_buy_pressure_pct", 50.0)) >= 50.0
        )

        if scalp_sig.get("dupont_fakeout_detected", False):
            total_score = round(min(72.0, max(5.0, total_score - 18.0)), 1)
            is_today_leading_sector = False
        elif not is_etf and (intraday_chg_val <= 0.0 or close_price < open_price_val * 0.995):
            total_score = round(min(74.5, max(5.0, total_score - 15.0)), 1)
            is_today_leading_sector = False
            reasons.insert(
                0,
                f"[📉당일 약세·보합({intraday_chg_val:+.2f}%) Top 3 제외] 당일 양봉 상승추세(+0.25%↑) 미달로 Top 3 주도주에서 제외",
            )
        elif not is_etf and (stock_sector in non_leading_defensive_set or not is_today_leading_sector):
            total_score = round(min(77.5, max(5.0, total_score - 12.0)), 1)
            is_today_leading_sector = False
            reasons.insert(
                0,
                f"[🛡️비주도섹터({stock_sector}) 후순위] 당일 미국 강세 주도섹터 최우선 원칙에 따라 Top 3 제외",
            )
        elif not is_etf and is_today_leading_sector and is_rising_intraday:
            lead_boost = 7.0 if intraday_chg_val >= 1.2 else 5.5
            total_score = float(np.clip(round(total_score + lead_boost, 1), 80.0, 99.5))
            reasons.insert(
                0,
                f"[🔥미국 강세섹터 최우선 주도주] [{stock_sector}] 당일 강세 섹터 & 양봉 상승추세({intraday_chg_val:+.2f}%) 최우선 선정 (+{lead_boost:.1f}점)",
            )

        support_price = round_to_us_tick(close_price * 0.98)
        risk_pct = 2.0
        target_price_1 = round_to_us_tick(close_price * 1.03)
        target_price_2 = round_to_us_tick(close_price * 1.10)
        reward_risk_ratio = round(((target_price_2 - close_price) / max(0.01, close_price - support_price)), 1)

        if not reasons:
            reasons.append("월가 기관 수급 및 이동평균선 균형 상태 유지")

        res_dict = {
            "ticker": tk,
            "reuters_code": r_code,
            "name": name,
            "market": market_label,
            "sector": stock_sector,
            "is_etf": is_etf,
            "is_inverse_etf": is_inverse_etf,
            "is_sector_etf": is_sector_etf,
            "etf_regime_bonus": round(etf_regime_bonus, 1),
            "is_hot_sector": bool((stock_sector not in non_leading_defensive_set and news_sig["is_hot_sector"]) or is_inverse_etf),
            "is_global_priority_sector": bool(stock_sector not in non_leading_defensive_set and news_sig.get("is_global_priority_sector", False)),
            "is_today_leading_sector": is_today_leading_sector,
            "is_rising_intraday": is_rising_intraday,
            "global_coupling_bonus": news_sig.get("global_coupling_bonus", 0.0),
            "global_coupling_reason": news_sig.get("global_coupling_reason", ""),
            "close": close_price,
            "open": open_price_val,
            "high": round_to_us_tick(float(df["high"].iloc[-1])) if not df.empty else close_price,
            "low": round_to_us_tick(float(df["low"].iloc[-1])) if not df.empty else close_price,
            "change_rate": intraday_chg_val,
            "market_cap_eok": market_cap_eok,
            "volume_rank": volume_rank,
            "is_top50_volume": is_top50_volume,
            "top50_vol_bonus": top50_vol_bonus,
            "total_score": total_score,
            "base_score": round(base_score, 1),
            "scalp_bonus": scalp_bonus,
            "scalping_signal_detected": scalp_sig["scalping_signal_detected"],
            "dupont_standard_passed": bool(scalp_sig.get("dupont_standard_passed", False)),
            "dupont_buy_pressure_pct": float(scalp_sig.get("dupont_buy_pressure_pct", 50.0)),
            "dupont_medium_line": round_to_us_tick(float(scalp_sig.get("dupont_medium_line", close_price))),
            "dupont_box_high": round_to_us_tick(float(scalp_sig.get("dupont_box_high", close_price))),
            "dupont_box_low": round_to_us_tick(float(scalp_sig.get("dupont_box_low", close_price))),
            "dupont_fakeout_detected": bool(scalp_sig.get("dupont_fakeout_detected", False)),
            "candle_close_pos_pct": scalp_sig["candle_close_pos_pct"],
            "vol_surge_5d_ratio": scalp_sig["vol_surge_5d_ratio"],
            "intraday_chg_pct": scalp_sig["intraday_chg_pct"],
            "scalp_pattern_label": scalp_sig["scalp_pattern_label"],
            "bottom_bonus": bottom_bonus,
            "bottom_breakout_detected": bottom_sig["bottom_breakout_detected"],
            "is_bottom_zone": bottom_sig["is_bottom_zone"],
            "is_overextended_high": bottom_sig["is_overextended_high"],
            "pos_in_52w_pct": bottom_sig["pos_in_52w_pct"],
            "drawdown_from_high_pct": bottom_sig["drawdown_from_high_pct"],
            "bottom_vol_spike_ratio": bottom_sig["bottom_vol_spike_ratio"],
            "bottom_pattern_label": bottom_sig["bottom_pattern_label"],
            "news_trend_bonus": news_trend_bonus,
            "sector_trend_bonus": news_sig["sector_trend_bonus"],
            "news_catalyst_bonus": news_sig["news_catalyst_bonus"],
            "news_trend_summary": news_sig["summary"],
            "top_headline": news_sig["top_headline"],
            "accum_score": accum_score,
            "accum_grade": accum_sig["accum_grade"],
            "obv_divergence": accum_sig["obv_divergence"],
            "cmf_20": accum_sig["cmf_20"],
            "up_down_vol_ratio": accum_sig["up_down_vol_ratio"],
            "acc_candle_dryup": accum_sig["acc_candle_dryup"],
            "ma_convergence_pct": accum_sig["ma_convergence_pct"],
            "pre_breakout_zone": accum_sig["pre_breakout_zone"],
            "ma_score": ma_score,
            "master_score": master_score,
            "supply_score": supply_score,
            "val_score": val_score,
            "short_score": short_score,
            "loan_score": loan_score,
            "credit_score": credit_score,
            "ma5": ma5,
            "ma20": ma20,
            "ma60": ma60,
            "ma120": ma120,
            "ma200": ma200,
            "disparity_20": disparity_20,
            "ma20_slope": ma20_slope,
            "rsi14": rsi14,
            "per": round(per, 2),
            "pbr": round(pbr, 2),
            "roe": round(roe, 2),
            "roic": round(roic, 2),
            "dart_connected": dart_info.get("dart_connected", False),
            "dart_bsns_year": dart_info.get("bsns_year", ""),
            "dart_reprt_name": dart_info.get("reprt_name", ""),
            "dart_ceo_nm": dart_info.get("ceo_nm", ""),
            "op_margin": dart_info.get("op_margin"),
            "debt_ratio": dart_info.get("debt_ratio"),
            "rev_growth_yoy": dart_info.get("rev_growth_yoy"),
            "op_growth_yoy": dart_info.get("op_growth_yoy"),
            "revenue_eok": dart_info.get("revenue_eok", 0.0),
            "op_income_eok": dart_info.get("op_income_eok", 0.0),
            "net_income_eok": dart_info.get("net_income_eok", 0.0),
            "dart_positive_events": dart_info.get("positive_events", []),
            "dart_negative_events": dart_info.get("negative_events", []),
            "dart_latest_headlines": dart_info.get("latest_headlines", []),
            "inst_net_5d_eok": round(inst_net_5d / 1e8, 1),
            "frgn_net_5d_eok": round(frgn_net_5d / 1e8, 1),
            "inst_buy_days": inst_buy_days,
            "frgn_buy_days": frgn_buy_days,
            "short_ratio": short_ratio,
            "short_change_rate": short_change_rate,
            "loan_balance_qty": loan_balance_qty,
            "loan_change_rate": loan_change_rate,
            "credit_rate": round(credit_rate, 2),
            "foreign_rate": round(foreign_rate, 2),
            "tt_passed_count": tt_passed,
            "tt_checks": master_sig["tt_checks"],
            "vcp_detected": master_sig["vcp_detected"],
            "vcp_tightness_pct": master_sig["vcp_tightness_pct"],
            "pocket_pivot": master_sig["pocket_pivot"],
            "rs_rating": master_sig["rs_rating"],
            "adr_pct": master_sig["adr_pct"],
            "pivot_price": master_sig["pivot_price"],
            "above_ma20": bool(master_sig["above_ma20"] or above_ma20_override),
            "ma20_fresh_cross": master_sig["ma20_fresh_cross"],
            "donchian_upper_20": master_sig["donchian_upper_20"],
            "donchian_lower_20": master_sig["donchian_lower_20"],
            "donchian_channel_breakout": master_sig["donchian_channel_breakout"],
            "donchian_20ma_passed": bool(master_sig["donchian_20ma_passed"] or above_ma20_override),
            "support_price": support_price,
            "risk_pct": risk_pct,
            "target_price_1": target_price_1,
            "target_price_2": target_price_2,
            "reward_risk_ratio": reward_risk_ratio,
            "reasons": reasons,
            "ohlcv_df": df.tail(110),
        }
        if fetch_naver_detail:
            _STOCK_RESULT_CACHE[tk] = (now_ts, res_dict)
        return res_dict

    def scan_universe(
        self,
        market_option: str = "ALL",
        pre_filter_limit: int = 0,
        max_price_per_share: float = 0.0,
        min_market_cap: int = MIN_MARKET_CAP_DEFAULT,
        progress_callback: Callable[[float, str], None] | None = None,
    ) -> list[dict]:
        """
        [6대 본부 AI & 18대 서브 AI 계층형 파이프라인 미국주식(NASDAQ/NYSE) 전수 분석 엔진]
        """
        if progress_callback:
            progress_callback(0.05, "[Sub-Agent 3-1] 미국 나스닥(NASDAQ)·뉴욕증시(NYSE) 시총 상위 종목 & 24종 1X ETF 실시간 수집 중...")

        all_items = self.universe_sub_agent.collect_universe(
            market_option=market_option,
            min_market_cap=min_market_cap,
            force_refresh=True,
        )
        total_universe_cnt = len(all_items)

        macro_snap = self.news_trend_agent.macro_analyzer.get_global_and_domestic_market_regime()
        hot_trend_info = self.news_trend_agent.analyze_market_hot_trends(all_items)

        filtered_items = [
            dict(x) for x in all_items
            if (max_price_per_share <= 0 or 0 < float(x["close"]) <= max_price_per_share)
        ]

        filtered_items = self.top50_vol_sub_agent.tag_and_prioritize_top50_volume(filtered_items)

        if pre_filter_limit is None or int(pre_filter_limit) <= 0 or int(pre_filter_limit) >= len(filtered_items):
            finalists = filtered_items
        else:
            finalists = filtered_items[: int(pre_filter_limit)]
        total_fin = len(finalists)

        if progress_callback:
            progress_callback(
                0.15,
                f"[Agent 3 & 4] 미국 나스닥·뉴욕증시 종목({total_fin:,}/{total_universe_cnt:,}개) 64스레드 초고속 병렬 분석 중...",
            )

        stage1_results: list[dict] = []
        completed_cnt = 0

        def _stage1_worker(item_dict: dict) -> dict | None:
            tk = item_dict["ticker"]
            has_cached_nv = tk in _NAVER_INT_CACHE
            snap = dict(item_dict)
            snap["hot_trend_info"] = hot_trend_info
            snap["macro_snap"] = macro_snap
            return self.analyze_single_stock(
                ticker=tk,
                name=item_dict["name"],
                market_label=item_dict["market"],
                bulk_snapshot=snap,
                use_kis_live=False,
                fetch_naver_detail=has_cached_nv,
            )

        with ThreadPoolExecutor(max_workers=64) as executor:
            future_to_item = {executor.submit(_stage1_worker, it): it for it in finalists}
            for future in as_completed(future_to_item):
                completed_cnt += 1
                if progress_callback and (completed_cnt % 50 == 0 or completed_cnt == total_fin):
                    ratio = 0.15 + 0.45 * (completed_cnt / max(1, total_fin))
                    it = future_to_item[future]
                    progress_callback(
                        ratio,
                        f"[1단계 미국주식 스캔: {completed_cnt:,}/{total_fin:,}] 나스닥·뉴욕증시 전 종목 분석 중... ({it['ticker']} · {it['name']})",
                    )
                try:
                    res = future.result()
                    if res is not None:
                        stage1_results.append(res)
                except Exception:
                    continue

        stage1_results.sort(
            key=lambda x: (
                1 if x.get("is_top50_volume") else 0,
                x["accum_score"]
                + x["ma_score"]
                + x["master_score"]
                + x.get("bottom_bonus", 0.0)
                + x.get("news_trend_bonus", 0.0)
                + x.get("scalp_bonus", 0.0)
                + x.get("top50_vol_bonus", 0.0)
                + x.get("etf_regime_bonus", 0.0),
                x["total_score"],
            ),
            reverse=True,
        )
        now_check = time.time()
        stage2_pool_map: dict[str, dict] = {}
        for r in stage1_results[:90]:
            stage2_pool_map[r["ticker"]] = r
        for r in stage1_results:
            if r.get("is_top50_volume") or r.get("is_etf") or (r.get("is_today_leading_sector") and r.get("is_rising_intraday")):
                stage2_pool_map[r["ticker"]] = r

        top_stage2_targets = [
            r for r in stage2_pool_map.values()
            if r["ticker"] not in _NAVER_INT_CACHE
            or r["ticker"] not in _MINUTE_OHLCV_CACHE
            or (now_check - _MINUTE_OHLCV_CACHE[r["ticker"]][0] >= 45)
        ]
        if top_stage2_targets:
            if progress_callback:
                progress_callback(0.65, f"[Agent 5 분봉스캘핑 & 펀더멘털] 유망 미국주식 {len(top_stage2_targets)}종목 분봉/밸류 초고속 조회 중...")

            def _stage2_worker(item_res: dict) -> dict | None:
                return self.analyze_single_stock(
                    ticker=item_res["ticker"],
                    name=item_res["name"],
                    market_label=item_res["market"],
                    bulk_snapshot={
                        "close": item_res["close"],
                        "reuters_code": item_res.get("reuters_code", ""),
                        "market_cap": item_res["market_cap_eok"] * 100_000_000,
                        "rs_rating": item_res["rs_rating"],
                        "volume_rank": item_res.get("volume_rank", 999),
                        "is_top50_volume": item_res.get("is_top50_volume", False),
                        "hot_trend_info": hot_trend_info,
                        "macro_snap": macro_snap,
                    },
                    use_kis_live=False,
                    fetch_naver_detail=True,
                )

            with ThreadPoolExecutor(max_workers=40) as executor:
                future_to_target = {executor.submit(_stage2_worker, r): r for r in top_stage2_targets}
                done_s2 = 0
                total_s2 = len(top_stage2_targets)
                for future in as_completed(future_to_target):
                    done_s2 += 1
                    if progress_callback and (done_s2 % 25 == 0 or done_s2 == total_s2):
                        ratio = 0.65 + 0.20 * (done_s2 / max(1, total_s2))
                        progress_callback(ratio, f"[2단계 미국주식 분봉·밸류 결합: {done_s2}/{total_s2}] 1분봉 VWAP 및 ROE 계산 중...")
                    orig_r = future_to_target[future]
                    try:
                        updated_r = future.result()
                        if updated_r is not None:
                            orig_r.update(updated_r)
                    except Exception:
                        continue

        def _dupont_rank_key(x: dict) -> tuple:
            is_lead_rising = bool(
                x.get("is_today_leading_sector")
                and x.get("is_rising_intraday")
                and not x.get("dupont_fakeout_detected")
            )
            return (
                1 if is_lead_rising else 0,
                0 if x.get("dupont_fakeout_detected") else 1,
                1 if (float(x.get("change_rate", 0.0)) >= 0.25 and float(x.get("close", 0)) >= float(x.get("open", 0)) * 0.998) else 0,
                1 if (x.get("dupont_standard_passed") and x["total_score"] >= 82.0) else 0,
                x["total_score"],
                float(x.get("dupont_buy_pressure_pct", 50.0)),
            )

        results = stage1_results
        results.sort(key=_dupont_rank_key, reverse=True)

        top15_news_targets = results[:15]
        if top15_news_targets:
            if progress_callback:
                progress_callback(0.88, "[Sub-Agent 2-3 월가 호재뉴스 AI] 상위 15개 미국주식 어닝·가이던스·계약 속보 병렬 분석 중...")

            def _news_enrich_worker(item_res: dict) -> dict | None:
                return self.analyze_single_stock(
                    ticker=item_res["ticker"],
                    name=item_res["name"],
                    market_label=item_res["market"],
                    bulk_snapshot={
                        "close": item_res["close"],
                        "reuters_code": item_res.get("reuters_code", ""),
                        "market_cap": item_res["market_cap_eok"] * 100_000_000,
                        "rs_rating": item_res["rs_rating"],
                        "volume_rank": item_res.get("volume_rank", 999),
                        "is_top50_volume": item_res.get("is_top50_volume", False),
                        "hot_trend_info": hot_trend_info,
                        "macro_snap": macro_snap,
                        "fetch_live_news": True,
                    },
                    use_kis_live=False,
                    fetch_naver_detail=True,
                )

            with ThreadPoolExecutor(max_workers=15) as news_ex:
                future_to_news = {news_ex.submit(_news_enrich_worker, r): r for r in top15_news_targets}
                for future in as_completed(future_to_news):
                    orig_r = future_to_news[future]
                    try:
                        updated_r = future.result()
                        if updated_r is not None:
                            orig_r.update(updated_r)
                    except Exception:
                        continue
            results.sort(key=_dupont_rank_key, reverse=True)

        if (self.kis.is_configured or self.dart.is_configured) and results:
            if progress_callback:
                progress_callback(0.95, "[3단계 최종 검증] 최상위 S등급 미국주식 한투 해외주식 API & SEC/월가 공시 5스레드 병렬 결합 중...")
            top5 = results[:5]

            def _stage3_top5_worker(top_item: dict) -> dict | None:
                if self.dart.is_configured and not top_item.get("is_etf"):
                    try:
                        self.dart.analyze_company_multifaceted(top_item["ticker"], reuters_code=top_item.get("reuters_code", ""))
                    except Exception:
                        pass
                return self.analyze_single_stock(
                    ticker=top_item["ticker"],
                    name=top_item["name"],
                    market_label=top_item["market"],
                    bulk_snapshot={
                        "close": top_item["close"],
                        "reuters_code": top_item.get("reuters_code", ""),
                        "market_cap": top_item["market_cap_eok"] * 100_000_000,
                        "rs_rating": top_item["rs_rating"],
                        "volume_rank": top_item.get("volume_rank", 999),
                        "is_top50_volume": top_item.get("is_top50_volume", False),
                        "hot_trend_info": hot_trend_info,
                        "macro_snap": macro_snap,
                        "fetch_live_news": True,
                    },
                    use_kis_live=True,
                )

            with ThreadPoolExecutor(max_workers=5) as s3_ex:
                f_map = {s3_ex.submit(_stage3_top5_worker, item): item for item in top5}
                for fut in as_completed(f_map):
                    orig_top = f_map[fut]
                    try:
                        refreshed = fut.result()
                        if refreshed is not None:
                            orig_top.update(refreshed)
                    except Exception:
                        pass
            results.sort(key=_dupont_rank_key, reverse=True)

        if progress_callback:
            cnt_80 = sum(1 for r in results if r["total_score"] >= 80.0)
            progress_callback(
                1.0,
                f"미국주식 분석 완료! 나스닥·뉴욕 총 {total_universe_cnt}종목 중 {total_fin}개 정밀 분석 (80점+ S등급: {cnt_80}종목 발굴)",
            )
        return results

    def analyze_by_query(self, query: str, cached_snapshots: dict | None = None) -> dict | None:
        resolved = resolve_stock_query(query, bday=self.bday)
        if not resolved:
            return None
        ticker, name, mkt = resolved
        return self.analyze_single_stock(
            ticker=ticker,
            name=name,
            market_label=mkt,
            bulk_snapshot=(cached_snapshots or {}).get(ticker, {}),
            use_kis_live=True,
        )

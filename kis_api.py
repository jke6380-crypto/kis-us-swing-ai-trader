import os
import json
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
import urllib3
from dotenv import load_dotenv
from auth import get_access_token, ENV_FILE

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
KST = timezone(timedelta(hours=9))
EST = ZoneInfo("America/New_York")

# 주요 미국주식/ETF 거래소 코드 매핑 캐시 (KIS 시세용: NAS/NYS/AMS, 주문용: NASD/NYSE/AMEX)
_EXCD_CACHE: dict[str, str] = {
    # 대표 지수 및 1X 인버스/섹터 ETF (대부분 NYSE Arca -> AMS 또는 NASDAQ -> NAS)
    "QQQ": "NAS", "QQQM": "NAS", "SOXX": "NAS", "SMH": "NAS", "IBB": "NAS", "CIBR": "NAS",
    "BOTZ": "NAS", "ROBO": "AMS", "AIQ": "NAS", "ICLN": "NAS", "TLT": "NAS", "IEF": "NAS",
    "SPY": "AMS", "DIA": "AMS", "IWM": "AMS", "PSQ": "AMS", "SH": "AMS", "DOG": "AMS",
    "RWM": "AMS", "SARK": "AMS", "UUP": "AMS", "GLD": "AMS", "XLK": "AMS", "XLE": "AMS",
    "XLF": "AMS", "XLV": "AMS", "XLI": "AMS", "XLY": "AMS", "XLP": "AMS", "XLU": "AMS",
    "XLB": "AMS", "XLRE": "AMS", "XLC": "AMS", "ITA": "AMS", "PPA": "AMS", "XBI": "AMS",
    "ARKK": "AMS", "URA": "AMS", "NLR": "AMS", "LIT": "AMS", "IGV": "AMS", "HACK": "AMS",
    # NYSE 대표 빅테크/우량주
    "BRK.B": "NYS", "LLY": "NYS", "JPM": "NYS", "V": "NYS", "UNH": "NYS", "XOM": "NYS",
    "MA": "NYS", "PG": "NYS", "JNJ": "NYS", "HD": "NYS", "MRK": "NYS", "ABBV": "NYS",
    "CVX": "NYS", "CRM": "NYS", "BAC": "NYS", "KO": "NYS", "WMT": "NYS", "TMO": "NYS",
    "ORCL": "NYS", "ACN": "NYS", "MCD": "NYS", "ABT": "NYS", "WFC": "NYS", "DIS": "NYS",
    "PM": "NYS", "CAT": "NYS", "VZ": "NYS", "IBM": "NYS", "GE": "NYS", "NOW": "NYS",
    "UBER": "NYS", "GS": "NYS", "MS": "NYS", "RTX": "NYS", "NEE": "NYS", "LOW": "NYS",
    "SPGI": "NYS", "LMT": "NYS", "SYK": "NYS", "BLK": "NYS", "TJX": "NYS", "AXP": "NYS",
    "ELV": "NYS", "PFE": "NYS", "C": "NYS", "COP": "NYS", "BA": "NYS", "DE": "NYS",
    "NOC": "NYS", "GD": "NYS", "BMY": "NYS", "SCHW": "NYS", "MMC": "NYS", "PLD": "NYS",
    "CB": "NYS", "ETN": "NYS", "SLB": "NYS", "SO": "NYS", "DUK": "NYS", "ZTS": "NYS",
    "ICE": "NYS", "SHW": "NYS", "WM": "NYS", "CL": "NYS", "TGT": "NYS", "USB": "NYS",
    "PNC": "NYS", "NEM": "NYS", "FCX": "NYS", "OXY": "NYS", "EOG": "NYS", "MPC": "NYS",
    "PSX": "NYS", "VLO": "NYS", "HAL": "NYS", "FDX": "NYS", "UPS": "NYS", "UNP": "NYS",
    "DELL": "NYS", "ANET": "NYS", "SNOW": "NYS", "SHOP": "NYS", "SPOT": "NYS", "NET": "NYS",
    "U": "NYS", "TWLO": "NYS", "RBLX": "NYS", "IONQ": "NYS", "QBTS": "NYS", "VST": "NYS",
    "CEG": "NAS", "NRG": "NYS", "GEV": "NYS", "OKLO": "NYS", "SMR": "NYS", "CCJ": "NYS",
}

_USD_KRW_CACHE: tuple[float, float] = (0.0, 1380.0)


def get_cached_usdkrw_rate() -> float:
    """
    실시간 원/달러(USD/KRW) 환율을 조회하여 반환합니다 (5분 캐시, 기본값 1380.0원).
    미국주식 달러($) 가격과 원화(KRW) 환산 금액을 동시 지원하기 위해 사용합니다.
    """
    global _USD_KRW_CACHE
    now_ts = time.time()
    if now_ts - _USD_KRW_CACHE[0] < 300 and _USD_KRW_CACHE[1] > 900:
        return _USD_KRW_CACHE[1]
    try:
        url = "https://m.stock.naver.com/front-api/marketIndex/productDetail?category=exchange&reutersCode=FX_USDKRW"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=3, verify=False)
        if resp.status_code == 200:
            res = (resp.json() or {}).get("result") or {}
            raw_p = str(res.get("calcPrice") or res.get("closePrice") or "1380").replace(",", "")
            rate = float(raw_p)
            if 900.0 <= rate <= 2500.0:
                _USD_KRW_CACHE = (now_ts, rate)
                return rate
    except Exception:
        pass
    return _USD_KRW_CACHE[1]


def register_ticker_exchange(ticker: str, market_or_excd: str) -> None:
    """
    스캐너가 수집한 미국주식 종목의 거래소(NASDAQ/NYSE/AMEX 또는 NAS/NYS/AMS)를 등록합니다.
    """
    tk = str(ticker or "").strip().upper()
    m = str(market_or_excd or "").strip().upper()
    if not tk:
        return
    if "NAS" in m:
        _EXCD_CACHE[tk] = "NAS"
    elif "NYS" in m or "NYQ" in m:
        _EXCD_CACHE[tk] = "NYS"
    elif "AMS" in m or "AMEX" in m or "ARCA" in m or "PCX" in m:
        _EXCD_CACHE[tk] = "AMS"


def get_kis_excd(ticker: str, default: str = "NAS") -> str:
    """
    KIS 시세 API용 3자리 거래소 코드(NAS, NYS, AMS)를 반환합니다.
    """
    tk = str(ticker or "").strip().upper()
    return _EXCD_CACHE.get(tk, default)


def get_kis_ovrs_excg_cd(ticker: str, excd: str | None = None) -> str:
    """
    KIS 주문/잔고 API용 4자리 해외거래소 코드(NASD, NYSE, AMEX)를 반환합니다.
    """
    code3 = (excd or get_kis_excd(ticker, "NAS")).upper()
    if code3 in ("NYS", "NYSE"):
        return "NYSE"
    if code3 in ("AMS", "AMEX"):
        return "AMEX"
    return "NASD"


def round_to_krx_tick(price: float) -> float:
    """
    [미국주식 호가단위(US Tick Size) 변환 함수 - 기존 함수명 호환 유지]
    미국 증시(NASDAQ/NYSE/AMEX) SEC Reg NMS 호가단위 규정에 맞춰:
      - $1.00 이상: 소수점 둘째 자리($0.01 단위) 반올림
      - $1.00 미만: 소수점 넷째 자리($0.0001 단위) 반올림
    """
    try:
        p = float(price)
    except (ValueError, TypeError):
        return 0.0
    if p <= 0:
        return 0.0
    if p >= 1.0:
        return round(p, 2)
    return round(p, 4)


round_to_us_tick = round_to_krx_tick


class KISClient:
    """
    한국투자증권(KIS) 해외주식(미국 나스닥·NYSE·AMEX) REST API 클라이언트
    (현재가/상세펀더멘털/일봉/분봉/체결기준현재잔고/외화매수가능금액/해외주문/미체결취소/체결내역/기간손익)
    """

    def __init__(self):
        self.reload_config()

    def reload_config(self):
        load_dotenv(ENV_FILE, override=True)
        self.base_url = os.getenv("KIS_BASE_URL", "").strip()
        self.app_key = os.getenv("KIS_APP_KEY", "").strip()
        self.app_secret = os.getenv("KIS_APP_SECRET", "").strip()
        self.cano = os.getenv("KIS_CANO", "").strip()
        self.acnt_prdt_cd = os.getenv("KIS_ACNT_PRDT_CD", "").strip()
        if not self.app_key or self.app_key == "YOUR_APP_KEY":
            try:
                import streamlit as st
                if "KIS_APP_KEY" in st.secrets:
                    self.app_key = str(st.secrets["KIS_APP_KEY"]).strip()
                if "KIS_APP_SECRET" in st.secrets:
                    self.app_secret = str(st.secrets["KIS_APP_SECRET"]).strip()
                if "KIS_BASE_URL" in st.secrets:
                    self.base_url = str(st.secrets["KIS_BASE_URL"]).strip()
                if "KIS_CANO" in st.secrets:
                    self.cano = str(st.secrets["KIS_CANO"]).strip()
                if "KIS_ACNT_PRDT_CD" in st.secrets:
                    self.acnt_prdt_cd = str(st.secrets["KIS_ACNT_PRDT_CD"]).strip()
            except Exception:
                pass
        self.base_url = self.base_url or "https://openapivts.koreainvestment.com:29443"
        self.acnt_prdt_cd = self.acnt_prdt_cd or "01"
        self.is_paper = "openapivts" in self.base_url

    @property
    def is_configured(self) -> bool:
        self.reload_config()
        return (
            bool(self.app_key)
            and self.app_key != "YOUR_APP_KEY"
            and "여기에_" not in self.app_key
            and bool(self.app_secret)
            and self.app_secret != "YOUR_APP_SECRET"
            and "여기에_" not in self.app_secret
        )

    def _get_headers(self, tr_id: str, extra_headers: dict | None = None) -> dict:
        token = get_access_token()
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _http_get(self, url: str, headers: dict, params: dict, timeout: int = 10) -> requests.Response:
        try:
            return requests.get(url, headers=headers, params=params, timeout=timeout)
        except requests.exceptions.SSLError:
            return requests.get(url, headers=headers, params=params, timeout=timeout, verify=False)

    def _http_post(self, url: str, headers: dict, data: str, timeout: int = 10) -> requests.Response:
        try:
            return requests.post(url, headers=headers, data=data, timeout=timeout)
        except requests.exceptions.SSLError:
            return requests.post(url, headers=headers, data=data, timeout=timeout, verify=False)

    def _resolve_excd_by_trial(self, ticker: str) -> list[str]:
        preferred = get_kis_excd(ticker, "NAS")
        order = [preferred]
        for cand in ("NAS", "NYS", "AMS"):
            if cand not in order:
                order.append(cand)
        return order

    def get_current_price(self, ticker: str, excd: str | None = None) -> dict:
        """
        미국주식(나스닥·NYSE·AMEX) 현재가 상세 시세 및 PER, PBR, EPS, BPS, 52주 최고/최저 등을 조회합니다.
        1순위: 해외주식 현재가상세 (HHDFS76200200 - 실전 지원)
        2순위: 해외주식 현재체결가 (HHDFS00000300 - 실전/모의 공통)
        """
        tk = str(ticker).strip().upper()

        def _to_float(val, default=0.0):
            try:
                return float(str(val).replace(",", "")) if val not in (None, "", "-") else default
            except (ValueError, TypeError):
                return default

        def _to_int(val, default=0):
            try:
                return int(float(str(val).replace(",", ""))) if val not in (None, "", "-") else default
            except (ValueError, TypeError):
                return default

        excd_candidates = [excd.upper()] if excd else self._resolve_excd_by_trial(tk)

        # 1) 실전계좌인 경우 현재가상세(HHDFS76200200) 우선 조회 (PER, PBR, EPS, 52주고저, 시가총액 포함)
        if not self.is_paper:
            url_detail = f"{self.base_url}/uapi/overseas-price/v1/quotations/price-detail"
            for ex_code in excd_candidates:
                try:
                    headers = self._get_headers(tr_id="HHDFS76200200")
                    params = {"AUTH": "", "EXCD": ex_code, "SYMB": tk}
                    resp = self._http_get(url_detail, headers=headers, params=params, timeout=7)
                    if resp.status_code == 200:
                        data = resp.json()
                        out = data.get("output") or {}
                        cur_p = _to_float(out.get("last"))
                        if data.get("rt_cd") == "0" and cur_p > 0:
                            register_ticker_exchange(tk, ex_code)
                            base_p = _to_float(out.get("base"), cur_p)
                            chg = round(cur_p - base_p, 4)
                            chg_rt = round(((cur_p - base_p) / base_p) * 100.0, 2) if base_p > 0 else 0.0
                            return {
                                "ticker": tk,
                                "excd": ex_code,
                                "current_price": round_to_us_tick(cur_p),
                                "change": chg,
                                "change_rate": _to_float(out.get("rate"), chg_rt),
                                "volume": _to_int(out.get("tvol")),
                                "open_price": round_to_us_tick(_to_float(out.get("open"), cur_p)),
                                "high_price": round_to_us_tick(_to_float(out.get("high"), cur_p)),
                                "low_price": round_to_us_tick(_to_float(out.get("low"), cur_p)),
                                "per": _to_float(out.get("perx")),
                                "pbr": _to_float(out.get("pbrx")),
                                "eps": _to_float(out.get("epsx")),
                                "bps": _to_float(out.get("bpsx")),
                                "market_cap_usd": _to_float(out.get("tomv")),
                                "credit_rate": 0.0,
                                "foreign_exhaustion_rate": 0.0,
                                "w52_high": round_to_us_tick(_to_float(out.get("h52p"), cur_p)),
                                "w52_low": round_to_us_tick(_to_float(out.get("l52p"), cur_p)),
                            }
                except Exception:
                    continue

        # 2) 해외주식 현재체결가(HHDFS00000300) 조회 (모의/실전 공통)
        url_price = f"{self.base_url}/uapi/overseas-price/v1/quotations/price"
        last_err_msg = ""
        for ex_code in excd_candidates:
            try:
                headers = self._get_headers(tr_id="HHDFS00000300")
                params = {"AUTH": "", "EXCD": ex_code, "SYMB": tk}
                resp = self._http_get(url_price, headers=headers, params=params, timeout=7)
                resp.raise_for_status()
                data = resp.json()
                out = data.get("output") or {}
                cur_p = _to_float(out.get("last"))
                if data.get("rt_cd") == "0" and cur_p > 0:
                    register_ticker_exchange(tk, ex_code)
                    return {
                        "ticker": tk,
                        "excd": ex_code,
                        "current_price": round_to_us_tick(cur_p),
                        "change": _to_float(out.get("diff")),
                        "change_rate": _to_float(out.get("rate")),
                        "volume": _to_int(out.get("tvol")),
                        "open_price": round_to_us_tick(_to_float(out.get("open"), cur_p)),
                        "high_price": round_to_us_tick(_to_float(out.get("high"), cur_p)),
                        "low_price": round_to_us_tick(_to_float(out.get("low"), cur_p)),
                        "per": 0.0,
                        "pbr": 0.0,
                        "eps": 0.0,
                        "bps": 0.0,
                        "credit_rate": 0.0,
                        "foreign_exhaustion_rate": 0.0,
                        "w52_high": round_to_us_tick(cur_p),
                        "w52_low": round_to_us_tick(cur_p),
                    }
                last_err_msg = f"[{data.get('msg_cd')}] {data.get('msg1')}"
            except Exception as e:
                last_err_msg = str(e)

        raise RuntimeError(f"미국주식 현재가 조회 실패 ({tk}): {last_err_msg}")

    def get_daily_ohlcv(self, ticker: str, start_date: str = "", end_date: str = "", excd: str | None = None) -> list[dict]:
        """
        해외주식 기간별시세(일봉 OHLCV, 최대 100건)를 조회합니다.
        TR_ID: HHDFS76240000 (/uapi/overseas-price/v1/quotations/dailyprice)
        """
        tk = str(ticker).strip().upper()
        url = f"{self.base_url}/uapi/overseas-price/v1/quotations/dailyprice"
        excd_candidates = [excd.upper()] if excd else self._resolve_excd_by_trial(tk)
        bymd = end_date.replace("-", "").strip() if end_date else ""

        for ex_code in excd_candidates:
            try:
                headers = self._get_headers(tr_id="HHDFS76240000")
                params = {
                    "AUTH": "",
                    "EXCD": ex_code,
                    "SYMB": tk,
                    "GUBN": "0",
                    "BYMD": bymd,
                    "MODP": "1",
                }
                response = self._http_get(url, headers=headers, params=params, timeout=8)
                response.raise_for_status()
                data = response.json()
                if data.get("rt_cd") != "0":
                    continue
                items = data.get("output2") or []
                rows = []
                for item in items:
                    dt_str = str(item.get("xymd", "")).strip()
                    if not dt_str:
                        continue
                    c_val = round_to_us_tick(float(item.get("clos", 0) or 0))
                    if c_val <= 0:
                        continue
                    rows.append({
                        "date": dt_str,
                        "open": round_to_us_tick(float(item.get("open", c_val) or c_val)),
                        "high": round_to_us_tick(float(item.get("high", c_val) or c_val)),
                        "low": round_to_us_tick(float(item.get("low", c_val) or c_val)),
                        "close": c_val,
                        "volume": int(float(item.get("tvol", 0) or 0)),
                    })
                if rows:
                    register_ticker_exchange(tk, ex_code)
                    return rows
            except Exception:
                continue
        return []

    def get_intraday_minute_ohlcv(self, ticker: str, input_hour: str = "", excd: str | None = None) -> list[dict]:
        """
        해외주식 분봉조회 (1분봉 최근 120건 반환)
        TR_ID: HHDFS76950200 (/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice)
        """
        tk = str(ticker).strip().upper()
        url = f"{self.base_url}/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
        excd_candidates = [excd.upper()] if excd else self._resolve_excd_by_trial(tk)

        for ex_code in excd_candidates:
            try:
                headers = self._get_headers(tr_id="HHDFS76950200")
                params = {
                    "AUTH": "",
                    "EXCD": ex_code,
                    "SYMB": tk,
                    "NMIN": "1",
                    "PINC": "1",
                    "NEXT": "",
                    "NREC": "120",
                    "FILL": "",
                    "KEYB": "",
                }
                response = self._http_get(url, headers=headers, params=params, timeout=6)
                response.raise_for_status()
                data = response.json()
                if data.get("rt_cd") != "0":
                    continue
                rows = []
                for item in data.get("output2", []):
                    dt_str = f"{item.get('xymd', '')}{item.get('xhms', '')}"
                    if not dt_str:
                        continue
                    c_val = round_to_us_tick(float(item.get("last", item.get("clos", 0)) or 0))
                    if c_val <= 0:
                        continue
                    rows.append({
                        "datetime": dt_str,
                        "open": round_to_us_tick(float(item.get("open", c_val) or c_val)),
                        "high": round_to_us_tick(float(item.get("high", c_val) or c_val)),
                        "low": round_to_us_tick(float(item.get("low", c_val) or c_val)),
                        "close": c_val,
                        "volume": int(float(item.get("evol", item.get("tvol", 0)) or 0)),
                    })
                if rows:
                    register_ticker_exchange(tk, ex_code)
                    return rows
            except Exception:
                continue
        return []

    def get_investor_trend(self, ticker: str) -> list[dict]:
        return []

    def get_daily_short_sale(self, ticker: str, start_date: str, end_date: str) -> list[dict]:
        return []

    def get_daily_credit_balance(self, ticker: str, settle_date: str) -> list[dict]:
        return []

    def get_daily_loan_trans(self, ticker: str, start_date: str, end_date: str) -> list[dict]:
        return []

    def get_balance(self) -> dict:
        """
        한국투자증권 해외주식(미국 나스닥·NYSE·AMEX) 잔고 및 체결기준현재잔고(외화예수금/원화환산/보유종목)를 통합 조회합니다.
        1) 해외주식 잔고조회: TTTS3012R (모의: VTTS3012R) -> NASD, NYSE, AMEX 보유종목 수집
        2) 해외주식 체결기준현재잔고: CTRP6504R (모의: VTRP6504R) -> 외화(USD) 예수금, 총자산, 정산평가액 조회
        3) 외화예수금이 0이고 한투 통합증거금(원화예수금)만 있는 경우 원화예수금을 환율로 환산하여 반영
        """
        self.reload_config()
        if not self.cano:
            raise ValueError("계좌번호(KIS_CANO)가 설정되지 않았습니다.")

        fx_rate = get_cached_usdkrw_rate()
        holdings: list[dict] = []
        seen_tickers: set[str] = set()
        holdings_eval_usd = 0.0
        pchs_sum_usd = 0.0
        tot_pfls_usd = 0.0

        # 1) 해외주식 잔고조회 (TTTS3012R / VTTS3012R)
        url_bal = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-balance"
        tr_id_bal = "VTTS3012R" if self.is_paper else "TTTS3012R"
        for excg_cd in ("NASD", "NYSE", "AMEX"):
            try:
                headers = self._get_headers(tr_id=tr_id_bal)
                params = {
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "OVRS_EXCG_CD": excg_cd,
                    "TR_CRCY_CD": "USD",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                }
                resp = self._http_get(url_bal, headers=headers, params=params, timeout=8)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if data.get("rt_cd") != "0":
                    continue
                for item in data.get("output1", []) or []:
                    tk = str(item.get("ovrs_pdno") or item.get("pdno") or "").strip().upper()
                    qty = int(float(item.get("ovrs_cblc_qty", item.get("cblc_qty", 0)) or 0))
                    if not tk or qty <= 0 or tk in seen_tickers:
                        continue
                    seen_tickers.add(tk)
                    item_excg = str(item.get("ovrs_excg_cd") or excg_cd).strip().upper()
                    register_ticker_exchange(tk, item_excg)

                    avg_p = round_to_us_tick(float(item.get("pchs_avg_pric", 0) or 0))
                    cur_p = round_to_us_tick(float(item.get("now_pric2", item.get("ovrs_now_pric1", avg_p)) or avg_p))
                    ev_amt = round(float(item.get("ovrs_stck_evlu_amt", item.get("frcr_evlu_amt2", cur_p * qty)) or (cur_p * qty)), 2)
                    pchs_amt = round(float(item.get("frcr_pchs_amt1", avg_p * qty) or (avg_p * qty)), 2)
                    pfls_amt = round(float(item.get("frcr_evlu_pfls_amt", ev_amt - pchs_amt) or (ev_amt - pchs_amt)), 2)
                    pfls_rt = round(float(item.get("evlu_pfls_rt", ((cur_p - avg_p) / avg_p * 100.0) if avg_p > 0 else 0.0) or 0.0), 2)
                    ord_psbl_q = int(float(item.get("ord_psbl_qty", qty) or qty))

                    holdings_eval_usd += ev_amt
                    pchs_sum_usd += pchs_amt
                    tot_pfls_usd += pfls_amt
                    holdings.append({
                        "ticker": tk,
                        "name": str(item.get("ovrs_item_name") or item.get("prdt_name") or tk).strip(),
                        "excg_cd": item_excg,
                        "qty": qty,
                        "ord_psbl_qty": ord_psbl_q,
                        "avg_price": avg_p,
                        "current_price": cur_p,
                        "eval_amount": round(ev_amt, 2),
                        "profit_loss": round(pfls_amt, 2),
                        "profit_rate": pfls_rt,
                    })
            except Exception:
                continue

        # 2) 해외주식 체결기준현재잔고 (CTRP6504R / VTRP6504R) - 외화예수금(USD) 및 보유종목 보강
        url_pres = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-present-balance"
        tr_id_pres = "VTRP6504R" if self.is_paper else "CTRP6504R"
        usd_deposit = 0.0
        usd_orderable = 0.0
        ctrp_total_asset_usd = 0.0
        ctrp_stock_eval_usd = round(holdings_eval_usd, 2)
        ctrp_stock_pchs_usd = round(pchs_sum_usd, 2)
        ctrp_stock_pnl_usd = round(tot_pfls_usd, 2)

        try:
            headers_p = self._get_headers(tr_id=tr_id_pres)
            params_p = {
                "CANO": self.cano,
                "ACNT_PRDT_CD": self.acnt_prdt_cd,
                "WCRC_FRCR_DVSN_CD": "02",  # 02: 외화 기준
                "NATN_CD": "840",           # 840: 미국
                "TR_MKET_CD": "00",         # 00: 전체
                "INQR_DVSN_CD": "00",
            }
            resp_p = self._http_get(url_pres, headers=headers_p, params=params_p, timeout=8)
            if resp_p.status_code == 200:
                data_p = resp_p.json()
                if data_p.get("rt_cd") == "0":
                    # output1에서 누락된 보유종목이 있으면 보강
                    for item in data_p.get("output1", []) or []:
                        tk = str(item.get("pdno") or item.get("ovrs_pdno") or "").strip().upper()
                        qty = int(float(item.get("cblc_qty13", item.get("ovrs_cblc_qty", 0)) or 0))
                        if not tk or qty <= 0 or tk in seen_tickers:
                            continue
                        seen_tickers.add(tk)
                        avg_p = round_to_us_tick(float(item.get("pchs_avg_pric", item.get("avg_unpr3", 0)) or 0))
                        cur_p = round_to_us_tick(float(item.get("ovrs_now_pric1", item.get("now_pric2", avg_p)) or avg_p))
                        ev_amt = round(float(item.get("frcr_evlu_amt2", cur_p * qty) or (cur_p * qty)), 2)
                        pchs_amt = round(float(item.get("frcr_pchs_amt", avg_p * qty) or (avg_p * qty)), 2)
                        pfls_amt = round(float(item.get("evlu_pfls_amt2", ev_amt - pchs_amt) or (ev_amt - pchs_amt)), 2)
                        pfls_rt = round(float(item.get("evlu_pfls_rt1", ((cur_p - avg_p) / avg_p * 100.0) if avg_p > 0 else 0.0) or 0.0), 2)
                        holdings_eval_usd += ev_amt
                        pchs_sum_usd += pchs_amt
                        tot_pfls_usd += pfls_amt
                        holdings.append({
                            "ticker": tk,
                            "name": str(item.get("prdt_name") or tk).strip(),
                            "excg_cd": get_kis_ovrs_excg_cd(tk),
                            "qty": qty,
                            "ord_psbl_qty": int(float(item.get("ord_psbl_qty1", qty) or qty)),
                            "avg_price": avg_p,
                            "current_price": cur_p,
                            "eval_amount": ev_amt,
                            "profit_loss": pfls_amt,
                            "profit_rate": pfls_rt,
                        })

                    # output2: 통화별(USD) 외화예수금 리스트 또는 요약
                    out2 = data_p.get("output2") or []
                    if isinstance(out2, dict):
                        out2 = [out2]
                    for row2 in out2:
                        crcy = str(row2.get("crcy_cd", "USD") or "USD").upper()
                        if crcy != "USD":
                            continue
                        dncl = float(row2.get("frcr_dncl_amt_2", row2.get("frcr_dncl_amt1", row2.get("dncl_amt", 0))) or 0)
                        drwg = float(row2.get("frcr_drwg_psbl_amt_1", row2.get("ord_psbl_frcr_amt", dncl)) or dncl)
                        evlu_s = float(row2.get("frcr_evlu_amt2", row2.get("evlu_amt_smtl", 0)) or 0)
                        if dncl > 0:
                            usd_deposit = round(dncl / fx_rate, 2) if dncl > 50000 else round(dncl, 2)
                        if drwg > 0:
                            usd_orderable = round(drwg / fx_rate, 2) if drwg > 50000 else round(drwg, 2)
                        if evlu_s > 0:
                            ctrp_stock_eval_usd = round(evlu_s / fx_rate, 2) if evlu_s > 50000 else round(evlu_s, 2)

                    # output3: 계좌 전체 합계 요약
                    out3 = data_p.get("output3") or {}
                    if isinstance(out3, list):
                        out3 = out3[0] if out3 else {}
                    if isinstance(out3, dict) and out3:
                        t_dncl = float(out3.get("frcr_dncl_amt_2", out3.get("tot_dncl_amt", 0)) or 0)
                        t_asst = float(out3.get("tot_asst_amt", out3.get("nass_tot_amt", 0)) or 0)
                        t_evlu = float(out3.get("evlu_amt_smtl", out3.get("frcr_evlu_amt_smtl", 0)) or 0)
                        if usd_deposit <= 0 and t_dncl > 0:
                            # 원화로 내려온 경우(예: 10,000 이상이고 WCRC 구분이 원화인 경우) 환율 고려
                            usd_deposit = round(t_dncl / fx_rate, 2) if t_dncl > 50000 else round(t_dncl, 2)
                        if t_evlu > 0 and ctrp_stock_eval_usd <= 0:
                            ctrp_stock_eval_usd = round(t_evlu / fx_rate, 2) if t_evlu > 50000 else round(t_evlu, 2)
                        if t_asst > 0:
                            ctrp_total_asset_usd = round(t_asst / fx_rate, 2) if t_asst > 50000 else round(t_asst, 2)
        except Exception:
            pass

        # 3) 해외주식 매수가능금액조회(TTTS3007R)를 통해 실제 USD 주문가능금액(통합증거금 포함) 확인
        psbl_usd = 0.0
        try:
            psbl_info = self.get_no_margin_orderable_info(ticker="AAPL", price=200.0)
            psbl_usd = float(psbl_info.get("safe_no_margin_cash", 0.0) or 0.0)
        except Exception:
            psbl_usd = 0.0

        if usd_deposit <= 0 and psbl_usd > 0:
            usd_deposit = round(psbl_usd, 2)
        if usd_orderable <= 0:
            usd_orderable = round(psbl_usd if psbl_usd > 0 else usd_deposit, 2)

        # 4) 만약 외화예수금도 0이고 통합증거금(국내 원화예수금)만 있는 계좌라면 국내 예수금 조회 후 USD로 환산
        krw_integrated_deposit = 0
        if usd_deposit <= 0 and usd_orderable <= 0 and holdings_eval_usd <= 0:
            try:
                url_kr = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-balance"
                tr_kr = "VTTC8434R" if self.is_paper else "TTTC8434R"
                params_kr = {
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "AFHR_FLPR_YN": "N",
                    "OFL_YN": "",
                    "INQR_DVSN": "02",
                    "UNPR_DVSN": "01",
                    "FUND_STTL_ICLD_YN": "N",
                    "FNCG_AMT_AUTO_RDPT_YN": "N",
                    "PRCS_DVSN": "01",
                    "CTX_AREA_FK100": "",
                    "CTX_AREA_NK100": "",
                }
                resp_kr = self._http_get(url_kr, headers=self._get_headers(tr_id=tr_kr), params=params_kr, timeout=6)
                if resp_kr.status_code == 200 and resp_kr.json().get("rt_cd") == "0":
                    out2_kr = (resp_kr.json().get("output2") or [{}])[0]
                    d2_kr = int(out2_kr.get("prvs_rcdl_excc_amt") or out2_kr.get("dnca_tot_amt") or 0)
                    if d2_kr > 0:
                        krw_integrated_deposit = d2_kr
                        usd_deposit = round(d2_kr / fx_rate, 2)
                        usd_orderable = usd_deposit
            except Exception:
                pass

        holdings_eval_usd = round(holdings_eval_usd, 2)
        pchs_sum_usd = round(pchs_sum_usd, 2)
        tot_pfls_usd = round(tot_pfls_usd, 2)
        tot_pfls_rt = round((tot_pfls_usd / pchs_sum_usd) * 100.0, 2) if pchs_sum_usd > 0 else 0.0

        actual_deposit_usd = round(max(0.0, usd_deposit), 2)
        safe_orderable_usd = round(max(0.0, min(actual_deposit_usd, usd_orderable) if actual_deposit_usd > 0 and usd_orderable > 0 else max(actual_deposit_usd, usd_orderable)), 2)
        settled_net_usd = round(ctrp_total_asset_usd if ctrp_total_asset_usd > 0 else (actual_deposit_usd + holdings_eval_usd), 2)
        has_margin_debt = bool(usd_deposit < 0 or (settled_net_usd > 0 and holdings_eval_usd > settled_net_usd * 1.02))
        if has_margin_debt:
            safe_orderable_usd = 0.0

        return {
            "currency": "USD",
            "fx_rate": round(fx_rate, 2),
            "krw_integrated_deposit": krw_integrated_deposit,
            "deposit": actual_deposit_usd,
            "orderable_cash": safe_orderable_usd,
            "has_margin_debt": has_margin_debt,
            "d0_deposit": actual_deposit_usd,
            "d2_deposit": safe_orderable_usd,
            "holdings_eval_amount": holdings_eval_usd,
            "ctrp_stock_eval_amount": round(ctrp_stock_eval_usd if ctrp_stock_eval_usd > 0 else holdings_eval_usd, 2),
            "ctrp_stock_purchase_amount": round(ctrp_stock_pchs_usd if ctrp_stock_pchs_usd > 0 else pchs_sum_usd, 2),
            "ctrp_stock_profit_loss": round(ctrp_stock_pnl_usd if ctrp_stock_pnl_usd != 0 else tot_pfls_usd, 2),
            "total_purchase_amount": pchs_sum_usd,
            "total_eval_amount": settled_net_usd,
            "settled_net_asset": settled_net_usd,
            "total_profit_loss": tot_pfls_usd,
            "total_profit_rate": tot_pfls_rt,
            "asset_change_amount": tot_pfls_usd,
            "asset_change_rate": tot_pfls_rt,
            "holdings": holdings,
        }

    def get_no_margin_orderable_info(self, ticker: str, price: float = 0.0, order_type: str = "00") -> dict:
        """
        한국투자증권 해외주식 매수가능금액조회 API(TTTS3007R / VTTS3007R)를 호출하여
        미수 없는 외화(USD) 주문가능금액(ord_psbl_frcr_amt / ovrs_ord_psbl_amt) 및 최대주문가능수량(max_ord_psbl_qty)을 조회합니다.
        """
        self.reload_config()
        if not self.cano:
            return {"ord_psbl_cash": 0.0, "nrcvb_buy_amt": 0.0, "nrcvb_buy_qty": 0, "safe_no_margin_cash": 0.0}

        tk = str(ticker or "AAPL").strip().upper()
        excg_cd = get_kis_ovrs_excg_cd(tk)
        unit_p = round_to_us_tick(price) if price and price > 0 else 100.0

        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-psamount"
        tr_id = "VTTS3007R" if self.is_paper else "TTTS3007R"
        headers = self._get_headers(tr_id=tr_id)
        params = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "OVRS_EXCG_CD": excg_cd,
            "OVRS_ORD_UNPR": str(unit_p),
            "ITEM_CD": tk,
        }
        try:
            resp = self._http_get(url, headers=headers, params=params, timeout=7)
            resp.raise_for_status()
            data = resp.json()
            if data.get("rt_cd") != "0":
                return {"ord_psbl_cash": 0.0, "nrcvb_buy_amt": 0.0, "nrcvb_buy_qty": 0, "safe_no_margin_cash": 0.0}
            out = data.get("output") or {}
            ord_frcr = float(out.get("ord_psbl_frcr_amt", 0) or 0)
            ovrs_psbl = float(out.get("ovrs_ord_psbl_amt", ord_frcr) or ord_frcr)
            sll_ruse = float(out.get("sll_ruse_psbl_amt", 0) or 0)
            max_qty = int(float(out.get("max_ord_psbl_qty", 0) or 0))

            safe_usd = round(max(ord_frcr, ovrs_psbl, sll_ruse), 2)
            if max_qty <= 0 and safe_usd > 0 and unit_p > 0:
                max_qty = int(safe_usd // unit_p)
            return {
                "ord_psbl_cash": round(max(0.0, ord_frcr), 2),
                "nrcvb_buy_amt": round(max(0.0, safe_usd), 2),
                "nrcvb_buy_qty": max(0, max_qty),
                "safe_no_margin_cash": round(max(0.0, safe_usd), 2),
            }
        except Exception:
            return {"ord_psbl_cash": 0.0, "nrcvb_buy_amt": 0.0, "nrcvb_buy_qty": 0, "safe_no_margin_cash": 0.0}

    def get_period_executions(self, start_date: str, end_date: str) -> list[dict]:
        """
        지정된 기간(start_date ~ end_date, YYYYMMDD 형식)의 해외주식(미국) 주문체결내역(TTTS3035R / VTTS3035R)을 조회합니다.
        """
        self.reload_config()
        if not self.cano:
            return []
        s_dt = start_date.replace("-", "").strip()
        e_dt = end_date.replace("-", "").strip()
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-ccnl"
        tr_id = "VTTS3035R" if self.is_paper else "TTTS3035R"
        try:
            all_raw_rows: list[dict] = []
            ctx_fk = ""
            ctx_nk = ""
            for _page in range(5):
                headers = self._get_headers(tr_id=tr_id)
                if _page > 0:
                    headers["tr_cont"] = "N"
                params = {
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "PDNO": "%",
                    "ORD_STRT_DT": s_dt,
                    "ORD_END_DT": e_dt,
                    "SLL_BUY_DVSN": "00",
                    "CCLD_NCCS_DVSN": "01",
                    "OVRS_EXCG_CD": "%",
                    "SORT_SQN": "DS",
                    "ORD_DT": "",
                    "ORD_GNO_BRNO": "",
                    "ODNO": "",
                    "CTX_AREA_NK200": ctx_nk,
                    "CTX_AREA_FK200": ctx_fk,
                }
                resp = self._http_get(url, headers=headers, params=params, timeout=8)
                resp.raise_for_status()
                data = resp.json()
                if data.get("rt_cd") != "0":
                    break
                page_rows = data.get("output", data.get("output1", [])) or []
                all_raw_rows.extend(page_rows)
                tr_cont_resp = resp.headers.get("tr_cont", "")
                ctx_fk = str(data.get("ctx_area_fk200", "") or "").strip()
                ctx_nk = str(data.get("ctx_area_nk200", "") or "").strip()
                if tr_cont_resp not in ("M", "F") or not ctx_nk or len(page_rows) < 50:
                    break

            rows_sorted = sorted(all_raw_rows, key=lambda x: (x.get("ord_dt", ""), x.get("ord_tmd", ""), x.get("odno", "")))
            avg_buy_cost_map: dict[str, float] = {}
            pos_qty_map: dict[str, int] = {}
            out_list: list[dict] = []
            seen_odno: set[str] = set()
            for r in rows_sorted:
                c_qty = int(float(r.get("ft_ccld_qty", r.get("tot_ccld_qty", 0)) or 0))
                if c_qty <= 0:
                    continue
                odno = str(r.get("odno", "-")).strip()
                ord_dt = str(r.get("ord_dt", "")).strip()
                dedup_k = f"{ord_dt}_{odno}"
                if odno not in ("-", "") and dedup_k in seen_odno:
                    continue
                seen_odno.add(dedup_k)

                tk = str(r.get("pdno", r.get("ovrs_pdno", ""))).strip().upper()
                nm = str(r.get("prdt_name", tk)).strip()
                side = "BUY" if str(r.get("sll_buy_dvsn_cd", "")) == "02" else "SELL"
                avg_p = round_to_us_tick(float(r.get("ft_ccld_unpr3", r.get("avg_prvs", 0)) or 0))
                tot_amt = round(float(r.get("ft_ccld_amt3", r.get("tot_ccld_amt", c_qty * avg_p)) or (c_qty * avg_p)), 2)
                ord_tmd = str(r.get("ord_tmd", "000000")).strip()

                fmt_dt = f"{ord_dt[:4]}-{ord_dt[4:6]}-{ord_dt[6:8]}" if len(ord_dt) == 8 else ord_dt
                fmt_tm = f"{ord_tmd[:2]}:{ord_tmd[2:4]}:{ord_tmd[4:6]}" if len(ord_tmd) == 6 else ord_tmd

                realized_pnl_amt = 0.0
                realized_pnl_pct = 0.0
                buy_ref_price = 0.0
                if side == "BUY":
                    prev_q = pos_qty_map.get(tk, 0)
                    prev_avg = avg_buy_cost_map.get(tk, 0.0)
                    if prev_q > 0 and prev_avg > 0:
                        avg_buy_cost_map[tk] = ((prev_q * prev_avg) + (c_qty * avg_p)) / (prev_q + c_qty)
                        pos_qty_map[tk] = prev_q + c_qty
                    else:
                        avg_buy_cost_map[tk] = float(avg_p)
                        pos_qty_map[tk] = c_qty
                else:
                    ref_p = avg_buy_cost_map.get(tk, 0.0)
                    if ref_p > 0 and avg_p > 0:
                        buy_ref_price = round_to_us_tick(ref_p)
                        # 미국주식 매도 수수료+SEC Fee(약 0.08%) 반영 실현손익($)
                        net_sell_amt = round(tot_amt * 0.9992, 2)
                        cost_amt = round(c_qty * ref_p, 2)
                        realized_pnl_amt = round(net_sell_amt - cost_amt, 2)
                        realized_pnl_pct = round(((avg_p * 0.9992 - ref_p) / ref_p) * 100.0, 2)
                    pos_qty_map[tk] = max(0, pos_qty_map.get(tk, 0) - c_qty)

                out_list.append({
                    "date": fmt_dt,
                    "raw_date": ord_dt,
                    "time": fmt_tm,
                    "timestamp": f"{fmt_dt} {fmt_tm}",
                    "side": side,
                    "action": "KIS_REAL_BUY" if side == "BUY" else "KIS_REAL_SELL",
                    "ticker": tk,
                    "name": nm,
                    "qty": c_qty,
                    "price": avg_p,
                    "amount": tot_amt,
                    "buy_ref_price": buy_ref_price,
                    "realized_pnl_amt": realized_pnl_amt,
                    "realized_pnl_pct": realized_pnl_pct,
                    "order_no": odno,
                    "source": "KIS_OVRS_CCNL",
                })
            return list(reversed(out_list))
        except Exception:
            return []

    def get_period_daily_realized_pnl(self, start_date: str, end_date: str) -> dict:
        """
        지정된 기간(start_date ~ end_date, YYYYMMDD 형식)의 해외주식 기간손익(TTTS3039R)을 조회합니다.
        """
        self.reload_config()
        empty_res = {"daily_rows": [], "summary": {}}
        if not self.cano or self.is_paper:
            return empty_res
        s_dt = start_date.replace("-", "").strip()
        e_dt = end_date.replace("-", "").strip()
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-period-profit"
        headers = self._get_headers(tr_id="TTTS3039R")
        params = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "OVRS_EXCG_CD": "",
            "NATN_CD": "840",
            "CRCY_CD": "USD",
            "PDNO": "",
            "INQR_STRT_DT": s_dt,
            "INQR_END_DT": e_dt,
            "WCRC_FRCR_DVSN_CD": "02",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        try:
            resp = self._http_get(url, headers=headers, params=params, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            if data.get("rt_cd") != "0":
                return empty_res
            by_day: dict[str, dict] = {}
            for r in data.get("output1", []) or []:
                dt_raw = str(r.get("trad_day", r.get("sttl_dt", ""))).strip()
                if not dt_raw:
                    continue
                fmt_dt = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                buy_amt = round(float(r.get("frcr_pchs_amt1", r.get("pchs_amt", 0)) or 0), 2)
                sll_amt = round(float(r.get("frcr_sll_amt_smtl1", r.get("sll_amt", 0)) or 0), 2)
                rlzt_pfls = round(float(r.get("ovrs_rlzt_pfls_amt", r.get("rlzt_pfls", 0)) or 0), 2)
                fee = round(float(r.get("stck_sll_fee", r.get("fee", 0)) or 0), 2)
                day_rec = by_day.setdefault(fmt_dt, {
                    "date": fmt_dt,
                    "buy_amount": 0.0,
                    "sell_amount": 0.0,
                    "realized_pnl_amt": 0.0,
                    "fee_and_tax": 0.0,
                    "source": "KIS_TTTS3039R",
                })
                day_rec["buy_amount"] = round(day_rec["buy_amount"] + buy_amt, 2)
                day_rec["sell_amount"] = round(day_rec["sell_amount"] + sll_amt, 2)
                day_rec["realized_pnl_amt"] = round(day_rec["realized_pnl_amt"] + rlzt_pfls, 2)
                day_rec["fee_and_tax"] = round(day_rec["fee_and_tax"] + fee, 2)

            daily_rows = []
            for fmt_dt in sorted(by_day.keys()):
                rec = by_day[fmt_dt]
                s_amt = rec["sell_amount"]
                p_amt = rec["realized_pnl_amt"]
                cost_base = max(1.0, s_amt - p_amt)
                rec["realized_return_pct"] = round((p_amt / cost_base) * 100.0, 2) if s_amt > 0 else 0.0
                daily_rows.append(rec)

            out2 = data.get("output2", {})
            if isinstance(out2, list):
                out2 = out2[0] if out2 else {}
            return {"daily_rows": daily_rows, "summary": out2 or {}}
        except Exception:
            return empty_res

    def get_today_executions(self) -> dict:
        """
        당일(미국 동부 EST 및 한국 KST 기준 최근 24시간) 해외주식 주문체결 내역(TTTS3035R / VTTS3035R)을 조회하여:
          1) 계좌 전체 마지막 체결 후 경과시간(last_order_elapsed_sec)
          2) 종목별 마지막 매수 체결 후 경과시간(last_buy_by_ticker)
          3) 종목별 당일 매도 횟수 및 마지막 매도 시각(last_sell_by_ticker, today_sell_count_by_ticker)
          4) 종목별 당일 손절 여부(stop_loss_sold_tickers)
        을 반환합니다.
        """
        self.reload_config()
        empty_res = {
            "orders": [],
            "last_order_elapsed_sec": 999999.0,
            "last_buy_by_ticker": {},
            "last_sell_by_ticker": {},
            "today_sell_count_by_ticker": {},
            "stop_loss_sold_tickers": set(),
        }
        if not self.cano:
            return empty_res

        now_kst = datetime.now(KST)
        start_str = (now_kst - timedelta(days=1)).strftime("%Y%m%d")
        today_str = now_kst.strftime("%Y%m%d")
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-ccnl"
        tr_id = "VTTS3035R" if self.is_paper else "TTTS3035R"
        headers = self._get_headers(tr_id=tr_id)
        params = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "PDNO": "%",
            "ORD_STRT_DT": start_str,
            "ORD_END_DT": today_str,
            "SLL_BUY_DVSN": "00",
            "CCLD_NCCS_DVSN": "01",
            "OVRS_EXCG_CD": "%",
            "SORT_SQN": "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": "",
        }
        try:
            resp = self._http_get(url, headers=headers, params=params, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            if data.get("rt_cd") != "0":
                return empty_res

            rows = data.get("output", data.get("output1", [])) or []
            rows_sorted = sorted(rows, key=lambda x: (x.get("ord_dt", ""), x.get("ord_tmd", ""), x.get("odno", "")))

            orders = []
            last_buy_by_ticker: dict[str, dict] = {}
            last_sell_by_ticker: dict[str, dict] = {}
            today_sell_count_by_ticker: dict[str, int] = {}
            stop_loss_sold_tickers: set[str] = set()
            min_elapsed = 999999.0

            for r in rows_sorted:
                c_qty = int(float(r.get("ft_ccld_qty", r.get("tot_ccld_qty", 0)) or 0))
                if c_qty <= 0:
                    continue
                tk = str(r.get("pdno", r.get("ovrs_pdno", ""))).strip().upper()
                nm = str(r.get("prdt_name", tk)).strip()
                side = "BUY" if str(r.get("sll_buy_dvsn_cd", "")) == "02" else "SELL"
                avg_p = float(r.get("ft_ccld_unpr3", r.get("avg_prvs", 0)) or 0)
                ord_dt_s = str(r.get("ord_dt", today_str)).strip()
                tmd = str(r.get("ord_tmd", "")).strip()

                elapsed = 999999.0
                if len(ord_dt_s) == 8 and len(tmd) == 6 and ord_dt_s.isdigit() and tmd.isdigit():
                    try:
                        ord_dt_obj = datetime(
                            int(ord_dt_s[:4]),
                            int(ord_dt_s[4:6]),
                            int(ord_dt_s[6:8]),
                            int(tmd[:2]),
                            int(tmd[2:4]),
                            int(tmd[4:6]),
                            tzinfo=KST,
                        )
                        elapsed = max(0.0, (now_kst - ord_dt_obj).total_seconds())
                        if elapsed < min_elapsed:
                            min_elapsed = elapsed
                    except Exception:
                        pass

                # 최근 16시간(당일 미국 정규장 세션) 이내 체결만 당일 거래로 집계
                if elapsed > 16 * 3600:
                    continue

                rec = {
                    "ticker": tk,
                    "name": nm,
                    "side": side,
                    "qty": c_qty,
                    "avg_price": avg_p,
                    "ord_tmd": tmd,
                    "elapsed_sec": elapsed,
                }
                orders.append(rec)

                if side == "BUY":
                    last_buy_by_ticker[tk] = rec
                else:
                    today_sell_count_by_ticker[tk] = today_sell_count_by_ticker.get(tk, 0) + 1
                    prev_buy = last_buy_by_ticker.get(tk)
                    if prev_buy and prev_buy["avg_price"] > 0:
                        pnl_pct = (avg_p - prev_buy["avg_price"]) / prev_buy["avg_price"] * 100.0
                        rec["realized_pnl_pct"] = pnl_pct
                        if pnl_pct <= -1.0:
                            stop_loss_sold_tickers.add(tk)
                    last_sell_by_ticker[tk] = rec

            return {
                "orders": orders,
                "last_order_elapsed_sec": min_elapsed,
                "last_buy_by_ticker": last_buy_by_ticker,
                "last_sell_by_ticker": last_sell_by_ticker,
                "today_sell_count_by_ticker": today_sell_count_by_ticker,
                "stop_loss_sold_tickers": stop_loss_sold_tickers,
            }
        except Exception:
            return empty_res

    def get_open_orders(self) -> list[dict]:
        """
        해외주식(미국) 미체결 주문 목록(TTTS3018R)을 조회합니다.
        """
        self.reload_config()
        if not self.cano or self.is_paper:
            return []
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-nccs"
        out = []
        for excg_cd in ("NASD", "NYSE", "AMEX"):
            try:
                headers = self._get_headers(tr_id="TTTS3018R")
                params = {
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "OVRS_EXCG_CD": excg_cd,
                    "SORT_SQN": "DS",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                }
                resp = self._http_get(url, headers=headers, params=params, timeout=8)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if data.get("rt_cd") != "0":
                    continue
                for row in data.get("output", []) or []:
                    nccs_qty = int(float(row.get("nccs_qty", row.get("psbl_qty", 0)) or 0))
                    if nccs_qty > 0:
                        out.append({
                            "ticker": str(row.get("pdno", "")).strip().upper(),
                            "name": str(row.get("prdt_name", "")).strip(),
                            "odno": str(row.get("odno", "")).strip(),
                            "ord_gno_brno": str(row.get("ord_gno_brno", "")).strip(),
                            "ovrs_excg_cd": str(row.get("ovrs_excg_cd", excg_cd)).strip(),
                            "psbl_qty": nccs_qty,
                            "sll_buy_dvsn_cd": str(row.get("sll_buy_dvsn_cd", "")),
                        })
            except Exception:
                continue
        return out

    def cancel_open_orders_for_ticker(self, ticker: str) -> int:
        """
        특정 미국주식 종목에 걸려있는 미체결 주문을 전량 취소(TTTT1004U / VTTT1004U)하여 즉시 매도/익절/손절이 가능하도록 잠금을 해제합니다.
        """
        tk = str(ticker).strip().upper()
        open_orders = self.get_open_orders()
        canceled_cnt = 0
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/order-rvsecncl"
        tr_id = "VTTT1004U" if self.is_paper else "TTTT1004U"
        for od in open_orders:
            if od.get("ticker") != tk:
                continue
            try:
                headers = self._get_headers(tr_id=tr_id)
                body = {
                    "CANO": self.cano,
                    "ACNT_PRDT_CD": self.acnt_prdt_cd,
                    "OVRS_EXCG_CD": od.get("ovrs_excg_cd") or get_kis_ovrs_excg_cd(tk),
                    "PDNO": tk,
                    "ORGN_ODNO": od.get("odno", ""),
                    "RVSE_CNCL_DVSN_CD": "02",  # 02: 취소
                    "ORD_QTY": str(od.get("psbl_qty", 0)),
                    "OVRS_ORD_UNPR": "0",
                    "ORD_SVR_DVSN_CD": "0",
                }
                resp = self._http_post(url, headers=headers, data=json.dumps(body), timeout=10)
                if resp.status_code == 200 and resp.json().get("rt_cd") == "0":
                    canceled_cnt += 1
            except Exception:
                pass
        if canceled_cnt > 0:
            time.sleep(0.45)
        return canceled_cnt

    def place_order(
        self,
        ticker: str,
        qty: int,
        side: str = "BUY",
        price: float = 0.0,
        order_type: str = "00",
        excd: str | None = None,
    ) -> dict:
        """
        한국투자증권 미국주식(나스닥·NYSE·AMEX) 매수/매도 주문을 전송합니다.
        - 미국 매수 TR_ID: TTTT1002U (모의: VTTT1002U)
        - 미국 매도 TR_ID: TTTT1006U (모의: VTTT1001U)
        - 주의: 한투 해외주식 API는 시장가('01') 미지원으로 지정가('00')를 사용하며,
          order_type='01'(시장가 즉시체결 요청) 또는 price<=0 인 경우 현재가 기준 공격적 지정가(매수 +0.3%, 매도 -0.3%)로 자동 변환하여 즉시 체결을 보장합니다!
        """
        self.reload_config()
        if not self.cano:
            raise ValueError("계좌번호(KIS_CANO)가 설정되지 않았습니다.")

        tk = str(ticker).strip().upper()
        side_upper = side.upper()
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/order"

        # 현재가 확인 및 공격적 지정가 산출 (한투 미국주식 주문은 ORD_DVSN="00" 지정가 필수)
        exec_price = float(price or 0.0)
        if exec_price <= 0 or order_type == "01":
            try:
                p_info = self.get_current_price(tk, excd=excd)
                live_p = float(p_info.get("current_price", 0.0) or 0.0)
                if live_p > 0:
                    if order_type == "01":
                        # 즉시 체결용 공격적 지정가 (매수 시 +0.25%, 매도 시 -0.25%)
                        exec_price = round_to_us_tick(live_p * (1.0025 if side_upper == "BUY" else 0.9975))
                    else:
                        exec_price = round_to_us_tick(live_p)
            except Exception:
                pass
        exec_price = round_to_us_tick(exec_price)
        if exec_price <= 0:
            raise RuntimeError(f"미국주식 주문단가 산출 실패 ({tk}): 유효한 현재가/지정가가 없습니다.")

        # [👑 0순위 대원칙 에이전트(SupremePrincipleAgent) 최종 API 관문 강제 통제]
        try:
            from supreme_principle_agent import SupremePrincipleAgent
            supreme_guard = SupremePrincipleAgent(kis_client=self)
            sup_verdict = supreme_guard.validate_and_override_order(
                side=side_upper,
                ticker=tk,
                qty=qty,
                price=exec_price,
                order_type="00",
            )
            if not sup_verdict.get("allowed", False):
                raise RuntimeError(sup_verdict.get("veto_reason", "[👑대원칙 에이전트 VETO] 대원칙 위배로 주문을 기각합니다."))
            qty = int(sup_verdict.get("approved_qty", qty))
        except RuntimeError:
            raise
        except Exception:
            pass

        if side_upper == "BUY":
            try:
                bal_chk = self.get_balance()
                d2_chk = float(bal_chk.get("d2_deposit", 0.0))
                ord_cash_chk = float(bal_chk.get("orderable_cash", 0.0))
                has_margin = bool(bal_chk.get("has_margin_debt", False))
                held_tickers = {str(h.get("ticker", "")).strip().upper() for h in bal_chk.get("holdings", []) if int(h.get("qty", 0)) > 0}
                if tk in held_tickers:
                    raise RuntimeError(f"[단일종목 중복·과다매수 차단] {tk} 종목은 이미 계좌에 보유 중이므로 추가 중복 매수를 원천 차단합니다.")
                if has_margin or d2_chk <= 0 or ord_cash_chk <= 0:
                    raise RuntimeError(
                        f"[미수(Margin) 원천 차단] 현재 가용 외화예수금(${d2_chk:,.2f}) / 주문가능현금(${ord_cash_chk:,.2f}) 부족으로 미수 발생을 막기 위해 매수를 차단합니다."
                    )
                psbl_info = self.get_no_margin_orderable_info(ticker=tk, price=exec_price, order_type="00")
                nrcvb_qty = int(psbl_info.get("nrcvb_buy_qty", 0))
                nrcvb_amt = float(psbl_info.get("nrcvb_buy_amt", 0.0))
                if nrcvb_amt > 0 and exec_price > 0 and nrcvb_amt < exec_price:
                    raise RuntimeError(
                        f"[미수(Margin) 원천 차단] 미수없는 최대매수가능금액(${nrcvb_amt:,.2f})이 1주 가격(${exec_price:,.2f})보다 부족하여 매수를 차단합니다."
                    )
                if nrcvb_qty > 0 and qty > nrcvb_qty:
                    qty = nrcvb_qty
                if qty < 1:
                    raise RuntimeError("[미수(Margin) 원천 차단] 미수없는 매수가능수량이 0주이므로 주문을 차단합니다.")
            except RuntimeError:
                raise
            except Exception:
                pass
            tr_id = "VTTT1002U" if self.is_paper else "TTTT1002U"
        elif side_upper == "SELL":
            tr_id = "VTTT1001U" if self.is_paper else "TTTT1006U"
        else:
            raise ValueError("side 파라미터는 'BUY' 또는 'SELL'이어야 합니다.")

        ovrs_excg_cd = get_kis_ovrs_excg_cd(tk, excd=excd)
        headers = self._get_headers(tr_id=tr_id)
        body = {
            "CANO": self.cano,
            "ACNT_PRDT_CD": self.acnt_prdt_cd,
            "OVRS_EXCG_CD": ovrs_excg_cd,
            "PDNO": tk,
            "ORD_QTY": str(int(qty)),
            "OVRS_ORD_UNPR": f"{exec_price:.2f}" if exec_price >= 1.0 else f"{exec_price:.4f}",
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",
        }

        response = self._http_post(url, headers=headers, data=json.dumps(body), timeout=10)
        response.raise_for_status()
        data = response.json()

        if data.get("rt_cd") != "0" and side_upper == "SELL":
            canceled = self.cancel_open_orders_for_ticker(tk)
            if canceled > 0:
                response = self._http_post(url, headers=headers, data=json.dumps(body), timeout=10)
                response.raise_for_status()
                data = response.json()

        if data.get("rt_cd") != "0":
            raise RuntimeError(f"미국주식 주문 실패 [{data.get('msg_cd')}]: {data.get('msg1')}")

        output = data.get("output", {})
        return {
            "order_no": output.get("ODNO"),
            "order_time": output.get("KRX_FWDG_ORD_ORGNO"),
            "message": data.get("msg1"),
            "executed_qty": qty,
            "executed_price": exec_price,
        }

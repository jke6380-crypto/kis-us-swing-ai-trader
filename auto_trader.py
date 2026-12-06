import os
import re
import sys
import json
import time
import threading
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from auth import get_token_info
from kis_api import KISClient, round_to_krx_tick
from swing_analyzer import SwingAnalyzer, WickAndOverheatGuardSubAgent
from market_intel_debate import (
    GlobalMacroAndSectorAnalyzer,
    BullBearDebateCommittee,
    is_leveraged_etf,
    classify_krx_etf,
    infer_stock_sector,
    is_sector_in_leading_sectors,
)
from supreme_principle_agent import SupremePrincipleAgent, load_supreme_principles, save_supreme_principles

KST = timezone(timedelta(hours=9))
EST = ZoneInfo("America/New_York")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AGENT_STATE_FILE = os.path.join(BASE_DIR, "agent_state.json")
TRADE_LOG_FILE = os.path.join(BASE_DIR, "trade_logs.json")
DAILY_LEDGER_FILE = os.path.join(BASE_DIR, "daily_performance_ledger.json")
CANDIDATE_CACHE_FILE = os.path.join(BASE_DIR, "top_candidates_cache.json")

def compute_dynamic_position_sizing(total_capital: float, initial_principal: float = 1000.0) -> dict:
    """
    [👑 제2대원칙 반영] 미국주식 투자 예수금(USD 달러 기준 정산순자산) 규모에 따른 1/N 균등 비율 분할 매수 로직:
      - $1,500 이하 (<= $1,500): 3종목 균등 분할 매수 (종목당 1/3 = 33.3% 균등 비율 -> 단일종목 몰빵/미수 원천 차단)
      - $3,500 이하 ($1,501 ~ $3,500): 4종목 균등 분할 매수 (종목당 1/4 = 25.0% 균등 비율)
      - $10,000 이하 ($3,501 ~ $10,000): 6종목 균등 분할 매수 (종목당 1/6 = 16.7% 균등 비율)
      - $10,000 초과 (> $10,000): 6종목 균등 분할 매수 (종목당 1/6 = 16.7% 균등 비율)
    """
    raw_cap = float(total_capital or 1000.0)
    if raw_cap > 50_000:
        raw_cap = round(raw_cap / 1380.0, 2)
    cap = max(100.0, raw_cap)

    raw_base = float(initial_principal or 1000.0)
    if raw_base > 50_000:
        raw_base = round(raw_base / 1380.0, 2)
    base_principal = max(100.0, raw_base)

    safe_cap = min(cap, round(base_principal * 1.15, 2)) if cap <= base_principal * 1.35 else cap
    if safe_cap <= 1_500.0:
        max_pos = 3
        tier_label = "$1,500 이하 (3종목 33.3% 균등분할 · 몰빵차단)"
    elif safe_cap <= 3_500.0:
        max_pos = 4
        tier_label = "$3,500 이하 (4종목 25.0% 균등분할 · 몰빵차단)"
    elif safe_cap <= 10_000.0:
        max_pos = 6
        tier_label = "$10,000 이하 (6종목 16.7% 균등분할 · 몰빵차단)"
    else:
        max_pos = 6
        tier_label = "$10,000 초과 (6종목 16.7% 균등분할 · 몰빵차단)"

    equal_weight_pct = round(100.0 / max_pos, 2)
    slot_budget = round(max(30.0, (safe_cap * 0.95) / max_pos), 2)
    return {
        "total_capital": round(safe_cap, 2),
        "max_positions": max_pos,
        "equal_weight_pct": equal_weight_pct,
        "slot_budget": slot_budget,
        "tier_label": tier_label,
    }


DEFAULT_AGENT_CONFIG = {
    "enabled": True,                  # 자동매매 안전 스위치 (기본 ON으로 설정하여 미국장 스케줄러 실행 시 바로 동작)
    "dry_run": False,                 # True면 주문 API 호출 없이 모의 기록만 수행
    "adaptive_regime_mode": True,     # 🌐 미국 시황 5단계(초강세·강세·중립·약세·급락) 연동 매수·매도 기준 자동변경 활성화
    "allow_loss_stop_sell": True,     # 🛡️ 제3대원칙(일일 손절 최대 5회 제한) 내에서 듀퐁 손절 찬반토론 & 장마감 당일청산 허용!
    "initial_principal": 1000.0,      # 💵 기초 시작 원금 ($1,000 USD 기준)
    "total_budget": 1000.0,           # 기본 운용 예수금 (실계좌 총자산 연동, 초기 시작원금 $1,000 기준)
    "max_positions": 3,               # 최대 보유 종목 수 (예수금 구간별 3 / 4 / 6종목 자동 분할)
    "max_price_per_share": 320.0,     # 1주당 최대 매수가 상한 ($ USD, 종목당 슬롯 예산에 맞춰 자동 조정)
    "min_market_cap": 2_000_000_000,  # 최소 시가총액 기준 ($2B = 20억 달러 이상 미국 우량주)
    "min_swing_score": 80.0,          # 최소 진입 스윙 종합점수 (시황 5단계에 따라 80~85점 자동 조절)
    "stop_loss_pct": -1.5,            # ⚡ 시황 5단계 연동 듀퐁 선제 손절 기준 (1단계 -0.9% ~ 5단계 -2.4% 자동 조절, 중립 기본 -1.5%)
    "max_allowed_loss_floor_pct": -2.0, # 🛡️ 시황 5단계 연동 패닉셀 매도금지 하한선 (1단계 -1.5% ~ 5단계 -3.0%, 중립 기본 -2.0%)
    "breakeven_trigger_pct": 1.1,     # 🔒 시황 5단계 연동 본전+수수료 이익잠금 발동 기준 (1단계 +0.6% ~ 5단계 +1.8%, 중립 기본 +1.1%)
    "take_profit_1_pct": 2.2,         # ⚡ 시황 5단계 연동 1차/일반상승 익절 기준 (1단계 +1.3% ~ 5단계 +3.8%, 중립 기본 +2.2%)
    "take_profit_2_pct": 5.0,         # 🎯 시황 5단계 연동 2차 거래소 지정가 그물망 익절 기준 (1단계 +2.8% ~ 5단계 +9.5%, 중립 기본 +5.0%)
    "full_uptrend_min_tp_pct": 4.2,   # 🚀 시황 5단계 연동 완전상승추세 전환 최소 익절 기준 (1단계 +2.4% ~ 5단계 +8.0%, 중립 기본 +4.2%)
    "trailing_stop_pct": -0.9,        # 고점 대비 트레일링 스탑 폭 (1단계 -0.5% ~ 5단계 -1.5% 자동 조절, 중립 기본 -0.9%)
    "rotation_loss_limit_pct": 2.0,   # 🔄 시황 5단계 연동 교체매도 최소 수익 확보 기준 (1단계 +1.2% ~ 5단계 +3.5%, 중립 기본 +2.0%)
    "check_interval_sec": 15,         # 장중 통합 감시 주기 (15초)
    "sell_guard_interval_sec": 5,     # 🛡️ 매도·리스크 전담 에이전트 초고속 감시 주기 (5초)
    "scanner_interval_sec": 60,       # 🔭 검색·발굴 전담 에이전트 백그라운드 스캔 주기 (매 1분 = 60초)
    "schedule_start_time": "22:00",   # 매일 밤 미국 프리마켓 자동 시작 시각 (KST)
    "schedule_end_time": "06:05",     # 미국 정규장 마감 후 자동 종료 시각 (KST)
    "positions_meta": {},             # 종목별 진입 메타데이터
    "last_run_at": None,
    "last_status_msg": "7대 본부 × 21대 서브 AI 에이전트(미국 NASDAQ·NYSE 1분전종목검색·듀퐁스캘핑·바닥대량거래·글로벌시황·시황5단계매도·3/4/6분할교체매수) 가동 대기 중",
    "multi_agent_status": {
        "scanner_agent": {"status": "READY", "last_scan_at": "-", "count_80plus": 0, "top1": "-", "msg": "매 1분 NASDAQ+NYSE 시총 $2B+ 전 종목 & 24종 미국 1X ETF 100% 탐색 준비 완료"},
        "scalping_agent": {"status": "READY", "last_scan_at": "-", "detected_count": 0, "top_pick": "-", "msg": "분봉(1분/5분봉) VWAP·중간선·15분고점 돌파 & 분봉거래량 폭발 타점 포착 대기"},
        "sell_agent": {"status": "READY", "last_check_at": "-", "monitored_count": 0, "msg": "미국 시황 5단계 연동 듀퐁손절(-1.5%/-2%이하금지) / 전량익절(+3.0%~+10.0%) 초고속 감시 대기"},
        "buy_agent": {"status": "READY", "last_action_at": "-", "open_slots": 3, "msg": "USD 예수금 연동($1,500↓3종목·$3,500↓4종목·$10,000↓6종목) 분할 & 시황 5단계 매 1분 교체매매 대기"},
    },
}


def load_agent_state() -> dict:
    if not os.path.exists(AGENT_STATE_FILE):
        save_agent_state(DEFAULT_AGENT_CONFIG)
        return dict(DEFAULT_AGENT_CONFIG)
    try:
        with open(AGENT_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_AGENT_CONFIG)
        merged.update(data)
        merged["dry_run"] = False
        merged["adaptive_regime_mode"] = bool(merged.get("adaptive_regime_mode", True))
        merged["allow_loss_stop_sell"] = not bool(merged.get("stop_loss_locked_today", False))
        merged["scanner_interval_sec"] = 60
        init_p = float(merged.get("initial_principal", 1000.0) or 1000.0)
        if init_p > 50_000:
            init_p = round(init_p / 1380.0, 2)
            merged["initial_principal"] = init_p
        tot_b = float(merged.get("total_budget", init_p) or init_p)
        if tot_b > 50_000:
            tot_b = round(tot_b / 1380.0, 2)
            merged["total_budget"] = tot_b
        sizing = compute_dynamic_position_sizing(tot_b, initial_principal=init_p)
        merged["max_positions"] = sizing["max_positions"]
        merged["max_price_per_share"] = sizing["slot_budget"]
        if float(merged.get("min_swing_score", 80.0)) < 80.0:
            merged["min_swing_score"] = 80.0
        return merged
    except Exception:
        return dict(DEFAULT_AGENT_CONFIG)


def _json_safe_default(obj):
    if hasattr(obj, "to_dict") and hasattr(obj, "columns"):
        return None
    if isinstance(obj, set):
        return list(obj)
    if hasattr(obj, "item"):
        try:
            return obj.item()
        except Exception:
            pass
    return str(obj)


def save_agent_state(state: dict) -> None:
    pos_meta = state.get("positions_meta")
    if isinstance(pos_meta, dict):
        for _tk, _m in pos_meta.items():
            if isinstance(_m, dict) and isinstance(_m.get("cached_live_eval"), dict):
                _m["cached_live_eval"].pop("ohlcv_df", None)
                _m["cached_live_eval"].pop("df_min", None)
    with open(AGENT_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, default=_json_safe_default)


def _extract_pnl_from_log_entry(entry: dict) -> tuple[float, float]:
    """
    SELL 계열 로그 엔트리에서 실현수익률(%)과 실현손익금($ USD)을 정밀 추출합니다.
    """
    action = str(entry.get("action", "")).upper()
    if "SELL" not in action:
        return 0.0, 0.0
    if entry.get("realized_pnl_pct") not in (None, "") and entry.get("realized_pnl_amt") not in (None, ""):
        try:
            return float(entry["realized_pnl_pct"]), round(float(entry["realized_pnl_amt"]), 2)
        except Exception:
            pass

    reason = str(entry.get("reason", ""))
    amt = float(entry.get("amount", 0.0) or (int(entry.get("qty", 0)) * float(entry.get("price", 0.0))))
    pnl_pct = 0.0
    m = re.search(r"수익률\s*([+-]?\d+(?:\.\d+)?)\s*%", reason)
    if not m:
        m = re.search(r"\(([+-]\d+(?:\.\d+)?)\s*%\)", reason)
    if m:
        try:
            pnl_pct = float(m.group(1))
        except Exception:
            pnl_pct = 0.0

    pnl_amt = 0.0
    if amt > 0 and pnl_pct != 0.0:
        # 매도금액 = 매수원금 * (1 + pnl_pct/100) -> 실현손익 = 매도금액 - 매수원금 (미국주식 수수료 약 0.10% 차감 반영)
        principal = amt / max(0.1, (1.0 + pnl_pct / 100.0))
        pnl_amt = round((amt * 0.999) - principal, 2)
    return round(pnl_pct, 2), pnl_amt


def load_trade_logs(limit: int = 100) -> list[dict]:
    if not os.path.exists(TRADE_LOG_FILE):
        return []
    try:
        with open(TRADE_LOG_FILE, "r", encoding="utf-8") as f:
            logs = json.load(f)
        if not isinstance(logs, list):
            return []
        return logs if limit <= 0 else logs[:limit]
    except Exception:
        return []


def append_trade_log(
    action: str,
    ticker: str,
    name: str,
    qty: int,
    price: float,
    reason: str,
    order_no: str = "-",
    status: str = "SUCCESS",
    realized_pnl_pct: float | None = None,
    realized_pnl_amt: float | None = None,
) -> None:
    logs = load_trade_logs(limit=2000)
    now_kst = datetime.now(KST)
    price_f = round(float(price or 0.0), 2)
    amt = round(float(qty) * price_f, 2)
    entry = {
        "timestamp": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
        "date": now_kst.strftime("%Y-%m-%d"),
        "time": now_kst.strftime("%H:%M:%S"),
        "action": action,
        "ticker": ticker,
        "name": name,
        "qty": qty,
        "price": price_f,
        "amount": amt,
        "reason": reason,
        "order_no": order_no,
        "status": status,
    }
    if realized_pnl_pct is not None and realized_pnl_amt is not None:
        entry["realized_pnl_pct"] = round(float(realized_pnl_pct), 2)
        entry["realized_pnl_amt"] = round(float(realized_pnl_amt), 2)
    else:
        ext_pct, ext_amt = _extract_pnl_from_log_entry(entry)
        entry["realized_pnl_pct"] = ext_pct
        entry["realized_pnl_amt"] = ext_amt

    logs.insert(0, entry)
    with open(TRADE_LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(logs[:2000], f, ensure_ascii=False, indent=2)


def is_krx_market_open() -> tuple[bool, str]:
    """
    현재 미국 정규장(NASDAQ / NYSE / AMEX: 09:30 ~ 16:00 EST) 및 프리마켓(04:00 ~ 09:30 EST) 운영 시간을 확인합니다.
    (호환성을 위해 함수명 is_krx_market_open 유지)
    """
    now_est = datetime.now(EST)
    now_kst = datetime.now(KST)
    if now_est.weekday() >= 5:
        return False, f"미국 증시 주말 휴장일 (미 동부 {now_est.strftime('%Y-%m-%d %H:%M')} EST)"
    hm = now_est.hour * 100 + now_est.minute
    if 800 <= hm < 930:
        return False, f"미국 프리마켓 준비 시간 (EST {now_est.strftime('%H:%M')} / KST {now_kst.strftime('%H:%M')} · 토큰 갱신 및 종목 사전 스캔 완료)"
    if 930 <= hm <= 1558:
        return True, f"🇺🇸 미국 정규장 및 당일청산 가동 중 (EST {now_est.strftime('%H:%M')} / KST {now_kst.strftime('%H:%M')} · 09:30~15:58 EST)"
    if 1558 < hm <= 1605:
        return False, f"미국 정규장 마감 정리 구간 (EST {now_est.strftime('%H:%M')} · 15:58~16:05 EST)"
    if 400 <= hm < 800:
        return False, f"미국 얼리 프리마켓 시간 (EST {now_est.strftime('%H:%M')} / KST {now_kst.strftime('%H:%M')})"
    return False, f"미국 증시 장외 시간 (EST {now_est.strftime('%H:%M')} / KST {now_kst.strftime('%H:%M')})"


def check_etf_intraday_eligibility(
    state: dict | None = None,
    macro_info: dict | None = None,
) -> dict:
    """
    [미국 1X ETF 장시작 직후 매수순위 제외 & 최소 1회 당일 장분석·종목시황 분석 완료 검증 가드]
    """
    st = state if isinstance(state, dict) else load_agent_state()
    now_est = datetime.now(EST)
    today_iso = now_est.strftime("%Y-%m-%d")
    hm = now_est.hour * 100 + now_est.minute
    is_weekday = now_est.weekday() < 5
    is_reg_open_window = bool(is_weekday and 935 <= hm <= 1555)

    scan_date = str(st.get("last_intraday_scan_date", ""))
    scan_cnt = int(st.get("intraday_scan_count_today", 0)) if scan_date == today_iso else 0
    macro_date = str(st.get("last_intraday_macro_date", ""))
    macro_cnt = int(st.get("intraday_macro_count_today", 0)) if macro_date == today_iso else 0

    intraday_analysis_completed = bool(is_reg_open_window and scan_cnt >= 1 and macro_cnt >= 1)

    m_info = macro_info or {}
    m_stage = int((m_info.get("regime_params") or {}).get("stage", m_info.get("stage", 3)))
    allow_inv_flag = bool(m_info.get("allow_inverse_etf_entry", False))
    live_kospi_c = float(m_info.get("live_kospi_change_pct", m_info.get("kospi_change_pct", 0.0)))
    live_kosdaq_c = float(m_info.get("live_kosdaq_change_pct", m_info.get("kosdaq_change_pct", 0.0)))

    # [👑 제4대원칙: 오직 초약세장(1단계 급락장 또는 S&P500 -1.8%↓ / NASDAQ -2.2%↓)일 경우에만 1X 인버스 ETF(PSQ, SH 등) 매수 허용]
    inverse_etf_allowed = bool(
        intraday_analysis_completed
        and hm >= 942
        and allow_inv_flag
        and (
            m_stage == 1
            or live_kospi_c <= -1.80
            or live_kosdaq_c <= -2.20
            or (live_kospi_c <= -1.50 and live_kosdaq_c <= -1.80)
        )
    )
    sector_etf_allowed = bool(
        intraday_analysis_completed
        and (m_stage >= 2 or not inverse_etf_allowed)
    )

    if not is_weekday or hm < 930 or hm > 1555:
        reason = (
            "🛡️ [미국 정규장 시작 전 ETF 매수순위 제외] 미국 1X ETF(인버스·섹터 전체)는 장시작 직후 매수 순위에서 제외됩니다. "
            "(미국 정규장 개장 후 최소 1회 당일 장분석·종목시황 분석 완료 시 시황에 따라 관여)"
        )
    elif not intraday_analysis_completed:
        reason = (
            f"⏳ [미국장 초반 1차 장·종목분석 진행 중 ({scan_cnt}/1회)] 최소 1회 당일 실시간 장분석과 종목시황 분석이 완료되기 전까지 "
            "모든 ETF(인버스 포함)는 매수 순위에서 제외되며 개별 우량 주도주(NASDAQ·NYSE)만 우선 선정됩니다."
        )
    elif inverse_etf_allowed:
        reason = (
            f"🟢 [당일 장·종목분석 {scan_cnt}회 완료 · 초약세장(1단계 급락장) 확정] 당일 실시간 초약세장(S&P500 {live_kospi_c:+.2f}% · NASDAQ {live_kosdaq_c:+.2f}% · {m_stage}단계) 확인으로 "
            "제4대원칙에 따라 1X 인버스 ETF(PSQ·SH 등)의 매수가 허용되었습니다."
        )
    else:
        reason = (
            f"🛡️ [당일 장·종목분석 {scan_cnt}회 완료 · 어중간한 장 인버스 매수 금지] 현재 미국장 상황({m_stage}단계 · NASDAQ {live_kosdaq_c:+.2f}%)은 초약세장(1단계 급락장)이 아니므로 "
            "제4대원칙에 따라 인버스 ETF 매수를 100% 금지하고 당일 상승 주도섹터 미국 대장주만 매수합니다."
        )

    return {
        "today_iso": today_iso,
        "intraday_scan_count_today": scan_cnt,
        "intraday_macro_count_today": macro_cnt,
        "intraday_analysis_completed_today": intraday_analysis_completed,
        "etf_allowed_in_buy_ranking": intraday_analysis_completed,
        "inverse_etf_allowed_in_buy_ranking": inverse_etf_allowed,
        "sector_etf_allowed_in_buy_ranking": sector_etf_allowed,
        "reason": reason,
    }


TOP3_LEADING_SECTOR_SCHEMA_VERSION = "v16.0_us_top3_leading_sector_enforced"
_APP_LOADED_SCHEMA_VER = TOP3_LEADING_SECTOR_SCHEMA_VERSION


def filter_candidates_by_etf_intraday_policy(
    candidates: list[dict],
    state: dict | None = None,
    macro_info: dict | None = None,
    exclude_ineligible_etfs: bool = True,
) -> list[dict]:
    """
    후보 종목 리스트에서 미국 1X ETF(인버스·섹터 ETF)의 가점을 실시간 보정하고,
    1) 미국 정규장 개장 후 최소 1회 장분석·종목시황 분석 완료 전에는 모든 ETF를 매수 순위에서 제외하며,
    2) 분석 완료 후에도 당일 시황이 초약세장이 아니면 인버스 ETF(PSQ, SH 등)를 매수 순위에서 100% 제외합니다.
    """
    if not candidates:
        return []
    elig = check_etf_intraday_eligibility(state=state, macro_info=macro_info)
    etf_ok = elig["etf_allowed_in_buy_ranking"]
    inv_ok = elig["inverse_etf_allowed_in_buy_ranking"]
    sec_ok = elig["sector_etf_allowed_in_buy_ranking"]

    m_info = macro_info or {}
    st_dict = state or {}
    st_macro = (st_dict.get("macro_regime") or {}) if isinstance(st_dict, dict) else {}
    today_leading_secs = list(
        m_info.get("today_leading_sectors")
        or m_info.get("global_priority_sectors")
        or st_dict.get("today_leading_sectors")
        or st_macro.get("today_leading_sectors")
        or st_macro.get("global_priority_sectors")
        or []
    )
    non_leading_defensive_set = {
        "전통유틸리티·통신·필수소비재",
        "리츠·부동산·전통제조",
        "전통보험·지역은행·기타",
        "기타일반·비주도산업",
    }

    filtered: list[dict] = []
    for raw_c in candidates:
        c = dict(raw_c)
        tk = str(c.get("ticker", ""))
        nm = str(c.get("name", ""))
        etf_meta = classify_krx_etf(tk, nm)
        is_etf = bool(c.get("is_etf") or etf_meta.get("is_etf"))
        is_inv = bool(c.get("is_inverse_etf") or etf_meta.get("is_inverse_etf"))
        is_sec = bool(c.get("is_sector_etf") or etf_meta.get("is_sector_etf"))

        if c.get("is_leveraged_etf") or etf_meta.get("is_leveraged_etf") or is_leveraged_etf(nm, tk):
            continue

        if is_etf:
            c["is_etf"] = True
            c["is_inverse_etf"] = is_inv
            c["is_sector_etf"] = is_sec
            c["sector"] = etf_meta.get("sector") or c.get("sector", "지수대표·시장주도(X1)")
            old_etf_bonus = float(c.get("etf_regime_bonus", 0.0))
            raw_total = float(c.get("total_score", 0.0))
            base_without_etf = float(c.get("base_score", 0.0))
            if base_without_etf <= 0:
                base_without_etf = max(55.0, raw_total - max(0.0, old_etf_bonus))
            else:
                base_without_etf = (
                    base_without_etf
                    + float(c.get("bottom_bonus", 0.0))
                    + float(c.get("news_trend_bonus", 0.0))
                    + float(c.get("scalp_bonus", 0.0))
                    + float(c.get("top50_vol_bonus", 0.0))
                )
                if is_inv and old_etf_bonus > 0:
                    base_without_etf = min(base_without_etf, 76.0)

            if not etf_ok:
                if exclude_ineligible_etfs:
                    continue
                new_bonus = -25.0 if is_inv else -12.0
                c["etf_regime_bonus"] = new_bonus
                c["above_ma20"] = False
                c["donchian_20ma_passed"] = False
                c["total_score"] = round(max(5.0, min(72.0, base_without_etf + new_bonus)), 1)
                c["etf_deferred_until_intraday_analysis"] = True
                reasons = [r for r in (c.get("reasons") or []) if "최우선 선정" not in str(r) and "우선 선정" not in str(r)]
                reasons.insert(0, "[⏳장시작 직후 ETF 매수순위 제외] 최소 1회 당일 장분석·종목시황 분석 완료 후 시황에 따라 매수 관여")
                c["reasons"] = reasons
            elif is_inv and not inv_ok:
                if exclude_ineligible_etfs:
                    continue
                c["etf_regime_bonus"] = -25.0
                c["above_ma20"] = False
                c["donchian_20ma_passed"] = False
                c["total_score"] = round(max(5.0, min(68.0, base_without_etf - 25.0)), 1)
                reasons = [r for r in (c.get("reasons") or []) if "인버스 ETF 최우선" not in str(r)]
                reasons.insert(0, "[🛡️당일 시황 인버스 제외] 오늘 장분석 결과 초약세장이 아니므로 인버스 ETF 매수 순위 제외")
                c["reasons"] = reasons
            elif is_sec and not sec_ok:
                if exclude_ineligible_etfs:
                    continue
                c["etf_regime_bonus"] = -12.0
                c["total_score"] = round(max(5.0, min(74.0, base_without_etf - 12.0)), 1)
        else:
            inferred_sec = infer_stock_sector(nm, tk)
            orig_sec = str(c.get("sector") or "")
            if inferred_sec in non_leading_defensive_set or not orig_sec or orig_sec == "기타일반·비주도산업":
                c_sec = inferred_sec
            else:
                c_sec = inferred_sec if inferred_sec != "기타일반·비주도산업" else orig_sec
            c["sector"] = c_sec

            if c_sec in non_leading_defensive_set:
                c["is_hot_sector"] = False
                c["is_global_priority_sector"] = False

            c_chg = float(c.get("change_rate", c.get("intraday_chg_pct", 0.0)))
            c_close = float(c.get("close", 0.0))
            c_open = float(c.get("open", c_close))
            c_fakeout = bool(c.get("dupont_fakeout_detected", False))
            c_buy_p = float(c.get("dupont_buy_pressure_pct", 50.0))

            is_today_lead = bool(
                (c_sec not in non_leading_defensive_set)
                and (
                    is_sector_in_leading_sectors(c_sec, today_leading_secs)
                    or bool(c.get("is_hot_sector"))
                    or bool(c.get("is_global_priority_sector"))
                    or not today_leading_secs
                )
            )
            is_rising_now = bool(
                c_chg >= 0.30
                and c_close >= c_open
                and not c_fakeout
                and c_buy_p >= 50.0
            )
            c["is_today_leading_sector"] = is_today_lead
            c["is_rising_intraday"] = is_rising_now

            cur_score = float(c.get("total_score", 0.0))
            reasons = list(c.get("reasons") or [])

            if c_fakeout:
                c["total_score"] = round(min(72.0, cur_score), 1)
                c["is_today_leading_sector"] = False
            elif c_chg <= 0.0 or c_close < c_open:
                c["total_score"] = round(min(74.5, cur_score), 1)
                c["is_today_leading_sector"] = False
                if not any("당일 약세·보합" in str(r) for r in reasons):
                    reasons.insert(
                        0,
                        f"[📉당일 약세·보합({c_chg:+.2f}%) Top 3 제외] 당일 양봉 상승추세(+0.30%↑) 미달로 Top 3 주도주에서 제외",
                    )
                c["reasons"] = reasons
            elif c_sec in non_leading_defensive_set or not is_today_lead:
                c["total_score"] = round(min(77.5, cur_score), 1)
                c["is_today_leading_sector"] = False
                if not any("비주도섹터" in str(r) for r in reasons):
                    reasons.insert(
                        0,
                        f"[🛡️비주도섹터({c_sec}) 후순위] 당일 강세 주도섹터 최우선 원칙에 따라 Top 3 주도주 제외",
                    )
                c["reasons"] = reasons
            elif is_today_lead and is_rising_now:
                if not any("당일 강세섹터 최우선 주도주" in str(r) for r in reasons):
                    lead_boost = 7.0 if c_chg >= 1.5 else 5.5
                    c["total_score"] = round(min(99.5, max(80.0, cur_score + lead_boost)), 1)
                    reasons.insert(
                        0,
                        f"[🔥당일 강세섹터 최우선 주도주] [{c_sec}] 당일 강세 섹터 & 양봉 상승추세({c_chg:+.2f}%) 최우선 선정 (+{lead_boost:.1f}점)",
                    )
                    c["reasons"] = reasons

        filtered.append(c)

    filtered.sort(
        key=lambda x: (
            1 if (x.get("is_today_leading_sector") and x.get("is_rising_intraday") and not x.get("dupont_fakeout_detected")) else 0,
            0 if x.get("dupont_fakeout_detected") else 1,
            1 if (float(x.get("change_rate", x.get("intraday_chg_pct", 0.0))) >= 0.30 and float(x.get("close", 0.0)) >= float(x.get("open", 0.0))) else 0,
            float(x.get("total_score", 0.0)),
            float(x.get("dupont_buy_pressure_pct", 50.0)),
        ),
        reverse=True,
    )
    return filtered


def select_donchian_priority_candidates(
    candidates: list[dict],
    min_score: float = 80.0,
    max_price: float = 0.0,
    excluded_tickers: set[str] | None = None,
    state: dict | None = None,
    macro_info: dict | None = None,
) -> list[dict]:
    """
    리처드 돈치안(Richard Donchian) 추세추종 돌파 우선 선발 + 최고점(1위) 예외 매수 규칙 (미국주식 USD 기준)
    """
    excluded = excluded_tickers or set()
    elig_info = check_etf_intraday_eligibility(state=state, macro_info=macro_info)
    policy_candidates = filter_candidates_by_etf_intraday_policy(
        candidates=candidates,
        state=state,
        macro_info=macro_info,
        exclude_ineligible_etfs=True,
    )
    m_info = macro_info or {}
    st_dict = state or {}
    today_leading_secs = list(
        m_info.get("today_leading_sectors")
        or m_info.get("global_priority_sectors")
        or st_dict.get("today_leading_sectors")
        or []
    )
    is_bear_mkt = bool(
        elig_info.get("inverse_etf_allowed_in_buy_ranking", False)
        and (
            m_info.get("is_extreme_bear_market", False)
            or int((m_info.get("regime_params") or {}).get("stage", m_info.get("stage", 3))) == 1
            or float(m_info.get("live_kospi_change_pct", m_info.get("kospi_change_pct", 0.0))) <= -1.80
            or float(m_info.get("live_kosdaq_change_pct", m_info.get("kosdaq_change_pct", 0.0))) <= -2.20
        )
    )
    non_leading_defensive_set = {
        "전통유틸리티·통신·필수소비재",
        "리츠·부동산·전통제조",
        "전통보험·지역은행·기타",
        "기타일반·비주도산업",
    }

    eligible = []
    leading_sector_eligible = []
    for c in policy_candidates:
        tk = c.get("ticker", "")
        if tk in excluded:
            continue
        nm = str(c.get("name", ""))
        if c.get("is_leveraged_etf") or is_leveraged_etf(nm, tk):
            continue
        if c.get("dupont_fakeout_detected"):
            continue
        c_sec = str(c.get("sector") or infer_stock_sector(nm, tk))
        c["sector"] = c_sec
        is_inv = bool(c.get("is_inverse_etf") or ("인버스" in nm) or (c_sec == "인버스·하락장헤지(X1)"))
        c_chg = float(c.get("change_rate", c.get("intraday_chg_pct", 0.0)))
        c_disp = float(c.get("disparity_20", 100.0))
        c_pos52 = float(c.get("pos_in_52w_pct", 40.0))
        c_close = float(c.get("close", 0.0))
        c_open = float(c.get("open", c_close))
        c_buy_p = float(c.get("dupont_buy_pressure_pct", 60.0))
        c_above_ma20 = bool(
            c.get("above_ma20", False)
            or c.get("donchian_20ma_passed", False)
            or c_disp >= 100.0
        )
        is_rising_uptrend_stock = bool(
            0.30 <= c_chg <= 12.5
            and c_close >= c_open
            and c_above_ma20
            and c_buy_p >= 52.0
            and not c.get("is_overextended_high")
            and c_disp < 108.5
            and c_pos52 < 82.0
        )

        if not c.get("is_etf") and not is_rising_uptrend_stock:
            continue

        score = float(c.get("total_score", 0.0))
        if score < min_score:
            continue
        price = float(c.get("close", 0.0))
        if price <= 0:
            continue
        if max_price > 0 and price > max_price:
            continue

        if is_bear_mkt:
            if not is_inv and not (is_sector_in_leading_sectors(c_sec, today_leading_secs[:2]) and is_rising_uptrend_stock and c_chg >= 2.0):
                continue
            leading_sector_eligible.append(c)
        else:
            if is_inv:
                continue
            if c_sec in non_leading_defensive_set and c_sec not in today_leading_secs:
                continue
            if not is_rising_uptrend_stock and not (c.get("is_etf") and c_chg >= 0.25 and c_close >= c_open):
                continue
            if not today_leading_secs or is_sector_in_leading_sectors(c_sec, today_leading_secs) or bool(c.get("is_global_priority_sector")):
                c["is_global_priority_sector"] = True
                leading_sector_eligible.append(c)

        eligible.append(c)

    if leading_sector_eligible:
        eligible = leading_sector_eligible

    if not eligible:
        return []

    eligible.sort(
        key=lambda x: (
            1 if x.get("dupont_standard_passed") else 0,
            float(x.get("total_score", 0.0)),
            float(x.get("dupont_buy_pressure_pct", 50.0)),
        ),
        reverse=True,
    )
    top1_ticker = eligible[0]["ticker"]

    donchian_priority_list = []
    top1_exception_list = []

    for idx, item in enumerate(eligible):
        item_copy = dict(item)
        price_val = float(item_copy.get("close", 0.0))
        high_val = float(item_copy.get("high", price_val)) or price_val
        low_val = float(item_copy.get("low", price_val)) or round(price_val * 0.98, 2)
        candle_pos = float(item_copy.get("candle_close_pos_pct", 70.0))
        vol_ratio = float(item_copy.get("vol_surge_5d_ratio", 1.0))
        intraday_chg = float(item_copy.get("intraday_chg_pct", item_copy.get("change_rate", 0.0)))

        if "dupont_buy_pressure_pct" not in item_copy:
            item_copy["dupont_buy_pressure_pct"] = round(
                min(99.0, max(10.0, candle_pos * 0.7 + (15.0 if intraday_chg > 0 else 0.0) + min(15.0, (vol_ratio - 1.0) * 6.0))),
                1,
            )
        if "dupont_medium_line" not in item_copy or float(item_copy.get("dupont_medium_line", 0.0)) <= 0:
            item_copy["dupont_medium_line"] = round((high_val + low_val) / 2.0, 2)
        if "dupont_standard_passed" not in item_copy:
            item_copy["dupont_standard_passed"] = bool(
                item_copy.get("scalping_signal_detected", False)
                and float(item_copy["dupont_buy_pressure_pct"]) >= 64.0
                and candle_pos >= 70.0
                and 0.3 <= intraday_chg <= 16.5
            )

        is_dupont_passed = bool(item_copy.get("dupont_standard_passed", False))
        dupont_bp = float(item_copy.get("dupont_buy_pressure_pct", 50.0))
        dupont_mid = float(item_copy.get("dupont_medium_line", price_val))

        passed_20ma = bool(
            item_copy.get("above_ma20", False)
            or item_copy.get("donchian_20ma_passed", False)
            or item_copy.get("donchian_channel_breakout", False)
            or float(item_copy.get("disparity_20", 0.0)) >= 100.0
        )
        is_bottom_breakout = bool(item_copy.get("bottom_breakout_detected", False))
        is_scalp_signal = bool(item_copy.get("scalping_signal_detected", False))
        is_top50_vol = bool(item_copy.get("is_top50_volume", False) or int(item_copy.get("volume_rank", 999)) <= 50)
        is_global_prio = bool(item_copy.get("is_global_priority_sector", False))
        is_inv_etf = bool(item_copy.get("is_inverse_etf", False))
        is_sec_etf = bool(item_copy.get("is_sector_etf", False))
        etf_bonus = float(item_copy.get("etf_regime_bonus", 0.0))
        vol_rank = int(item_copy.get("volume_rank", 999))
        has_hot_catalyst = float(item_copy.get("news_trend_bonus", 0.0)) >= 3.0
        is_top1 = (idx == 0 or item_copy.get("ticker") == top1_ticker)
        vol_tag = f"🔥거래량{vol_rank}위(Top50)·" if is_top50_vol else ""
        global_tag = f"🌍글로벌최선호[{item_copy.get('sector', '')}]·" if is_global_prio else ""

        if is_inv_etf and etf_bonus >= 10.0:
            item_copy["donchian_entry_rule"] = (
                f"🛡️[하락·약세장 X1 인버스 ETF 최우선매수] {item_copy.get('name')} (비레버리지 1X · 시황가점 +{etf_bonus:.1f}점)"
            )
            donchian_priority_list.append(item_copy)
        elif is_dupont_passed:
            item_copy["donchian_entry_rule"] = (
                f"🇫🇷⚡[듀퐁스탠다드 최우선 1순위] {global_tag}{vol_tag}박스권·중간선(${dupont_mid:,.2f}) 진성돌파 & "
                f"내부매수압력 {dupont_bp:.0f}% (+{item_copy.get('scalp_bonus', 0):.0f}점)"
            )
            donchian_priority_list.append(item_copy)
        elif is_sec_etf and etf_bonus >= 5.0:
            item_copy["donchian_entry_rule"] = (
                f"📈[상승장 주도섹터·지수 X1 ETF 우선매수] [{item_copy.get('sector')}] {item_copy.get('name')} (+{etf_bonus:.1f}점)"
            )
            donchian_priority_list.append(item_copy)
        elif is_scalp_signal and is_bottom_breakout:
            item_copy["donchian_entry_rule"] = f"{global_tag}{vol_tag}⚡초단타 스캘핑(+{item_copy.get('scalp_bonus', 0):.0f}점) + 🌋바닥 대량거래 폭발 최우선매수"
            donchian_priority_list.append(item_copy)
        elif is_scalp_signal and passed_20ma:
            item_copy["donchian_entry_rule"] = f"{global_tag}{vol_tag}⚡초단타 스캘핑 돌파(+{item_copy.get('scalp_bonus', 0):.0f}점) & 20일선 상단 최우선매수"
            donchian_priority_list.append(item_copy)
        elif is_bottom_breakout and passed_20ma:
            tag_extra = " + 🔥호재·트렌드" if has_hot_catalyst else ""
            item_copy["donchian_entry_rule"] = f"{global_tag}{vol_tag}🌋 바닥권 대량거래 폭발(+{item_copy.get('bottom_bonus', 0):.0f}점){tag_extra} & 20일선 돌파 최우선매수"
            donchian_priority_list.append(item_copy)
        elif is_top50_vol and (passed_20ma or is_scalp_signal or is_bottom_breakout):
            item_copy["donchian_entry_rule"] = f"{global_tag}🔥거래량 상위 {vol_rank}위(Top 50) 유동성 주도 & 추세 돌파 최우선매수"
            donchian_priority_list.append(item_copy)
        elif is_bottom_breakout:
            item_copy["donchian_entry_rule"] = f"{global_tag}{vol_tag}🌋 바닥권 대량거래 폭발(+{item_copy.get('bottom_bonus', 0):.0f}점) 세력 기준봉 초입 선취매"
            donchian_priority_list.append(item_copy)
        elif is_scalp_signal:
            item_copy["donchian_entry_rule"] = f"{global_tag}{vol_tag}⚡ 초단타 스캘핑 수급폭발(+{item_copy.get('scalp_bonus', 0):.0f}점) 단타 진입"
            donchian_priority_list.append(item_copy)
        elif is_top50_vol:
            item_copy["donchian_entry_rule"] = f"{global_tag}🔥거래량 상위 {vol_rank}위(Top 50 우선반영) 유동성 집중 종목"
            donchian_priority_list.append(item_copy)
        elif passed_20ma:
            if item_copy.get("donchian_channel_breakout"):
                item_copy["donchian_entry_rule"] = f"{global_tag}🐢 돈치안 20일 채널 신고가 & 20일선 돌파 우선매수"
            elif item_copy.get("ma20_fresh_cross"):
                item_copy["donchian_entry_rule"] = f"{global_tag}🐢 돈치안 20일선 골든크로스 돌파 우선매수"
            else:
                item_copy["donchian_entry_rule"] = f"{global_tag}🐢 돈치안 20일선 상향 돌파 유지 우선매수"
            donchian_priority_list.append(item_copy)
        elif is_top1:
            # 매수 시점에 스윙투자 점수가 제일 높은 1위 주식은 20일선을 통과하지 않았더라도 매수 허용!
            item_copy["donchian_entry_rule"] = f"{global_tag}🏆 스윙점수 전체 1위 예외매수 (20일선 돌파 전 선취매)"
            top1_exception_list.append(item_copy)

    # 당일 1회 이상 장분석·종목분석 완료 후 실제 하락장(inverse_etf_allowed_in_buy_ranking=True)일 때만 X1 인버스 ETF 최우선 배치,
    # 그 외 모든 스캘핑·주도주 장세에서는 [🇫🇷 듀퐁 스탠다드(Dupont Standard)] 진성 돌파 종목을 최우선 1순위로 배치!
    combined = top1_exception_list + donchian_priority_list
    inv_boost_ok = bool(elig_info.get("inverse_etf_allowed_in_buy_ranking", False))
    combined.sort(
        key=lambda x: (
            1 if (inv_boost_ok and x.get("is_inverse_etf") and float(x.get("etf_regime_bonus", 0.0)) >= 12.0) else 0,
            1 if (x.get("dupont_standard_passed") and float(x.get("total_score", 0.0)) >= min_score) else 0,
            float(x.get("total_score", 0.0)),
            float(x.get("dupont_buy_pressure_pct", 50.0)),
            1 if (x.get("is_global_priority_sector") or (x.get("is_sector_etf") and float(x.get("etf_regime_bonus", 0.0)) >= 6.0)) else 0,
            1 if x.get("is_top50_volume") else 0,
            -int(x.get("volume_rank", 999)),
        ),
        reverse=True,
    )
    return combined


_STATE_LOCK = threading.Lock()


def load_candidate_cache(max_age_sec: int = 360) -> list[dict]:
    """
    검색·발굴 전담 에이전트(AlphaScannerAgent)가 백그라운드에서 상시 갱신해 둔
    실시간 후보 종목 캐시(top_candidates_cache.json)를 0.01초 만에 로드합니다.
    로드 시 현재 장 상태(장시작 후 1회 분석 완료 여부 및 당일 시황)에 맞춰 과거 캐시의 ETF 가점을 실시간 보정합니다.
    """
    if not os.path.exists(CANDIDATE_CACHE_FILE):
        return []
    try:
        with open(CANDIDATE_CACHE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        updated_ts = float(payload.get("timestamp", 0.0))
        if time.time() - updated_ts <= max_age_sec:
            raw_cands = payload.get("candidates", [])
            return filter_candidates_by_etf_intraday_policy(
                candidates=raw_cands,
                state=load_agent_state(),
                macro_info=None,
                exclude_ineligible_etfs=False,
            )
    except Exception:
        pass
    return []


def save_candidate_cache(candidates: list[dict]) -> None:
    try:
        serializable_list = [
            {k: v for k, v in item.items() if k != "ohlcv_df"}
            for item in candidates
        ]
        payload = {
            "timestamp": time.time(),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "candidates": serializable_list,
        }
        with open(CANDIDATE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception:
        pass


class AlphaScannerAgent:
    """
    [본부 에이전트 3 (파이프라인 3순위)] 🔭 1분 전종목 · X1 ETF · 유동성 발굴 본부 AI (Alpha Scanner Agent)
    - 산하 3대 서브 에이전트(Sub-Agents):
      · Sub-Agent 3-1 (`UniverseCollectorSubAgent`): 코스피·코스닥 시총 1,000억+ 전 종목 & 28종 비레버리지 X1 ETF 실시간 수집
      · Sub-Agent 3-2 (`Top50VolumeLiquiditySubAgent`): 시장 전체 거래량 상위 50위(Top 50 Volume) 유동성 주도주 우선 랭킹 및 가점
      · Sub-Agent 3-3 (`InstitutionalSupplySubAgent`): 기관·외인 5일 쌍끌이 수급 및 공매도·대차·신용·ROE/ROIC/DART 정밀 평가
    """

    def __init__(self, analyzer: SwingAnalyzer):
        self.analyzer = analyzer
        self.universe_sub_agent = analyzer.universe_sub_agent
        self.top50_vol_sub_agent = analyzer.top50_vol_sub_agent
        self.supply_sub_agent = analyzer.supply_sub_agent
        self._lock = threading.Lock()
        self.latest_candidates: list[dict] = []
        self.last_scan_ts: float = 0.0

    def scan_and_update_pool(
        self,
        max_price_per_share: float = 320.0,
        min_market_cap: int = 2_000_000_000,
    ) -> list[dict]:
        # 매 1분마다 NASDAQ + NYSE 시가총액 $2B(20억 달러) 이상 모든 종목 및 24종 미국 1X ETF 전수 분석하여 캐시 풀 갱신
        all_candidates = self.analyzer.scan_universe(
            market_option="ALL",
            pre_filter_limit=0,
            max_price_per_share=0,
            min_market_cap=min_market_cap,
        )
        if all_candidates:
            all_candidates = filter_candidates_by_etf_intraday_policy(
                candidates=all_candidates,
                state=load_agent_state(),
                macro_info=self.analyzer.news_trend_agent.macro_analyzer.get_global_and_domestic_market_regime(),
                exclude_ineligible_etfs=False,
            )
            with self._lock:
                self.latest_candidates = all_candidates
                self.last_scan_ts = time.time()
            save_candidate_cache(all_candidates)
        else:
            all_candidates = load_candidate_cache(max_age_sec=86400)

        total_all_cnt = len(all_candidates)
        candidates = [
            c for c in all_candidates
            if (max_price_per_share <= 0 or 0 < float(c.get("close", 0.0)) <= max_price_per_share)
        ]

        cnt_80 = sum(1 for c in candidates if float(c.get("total_score", 0)) >= 80.0)
        cnt_top50_vol = sum(1 for c in candidates if c.get("is_top50_volume") and float(c.get("total_score", 0)) >= 80.0)
        cnt_scalp = sum(1 for c in candidates if c.get("scalping_signal_detected"))
        cnt_dupont = sum(1 for c in candidates if c.get("dupont_standard_passed"))
        cnt_fakeout = sum(1 for c in candidates if c.get("dupont_fakeout_detected"))
        cnt_bottom = sum(1 for c in candidates if c.get("bottom_breakout_detected"))
        cnt_hot_news = sum(1 for c in candidates if float(c.get("news_trend_bonus", 0.0)) >= 3.0)
        cnt_etf = sum(1 for c in candidates if c.get("is_etf"))
        cnt_inv_etf = sum(1 for c in candidates if c.get("is_inverse_etf") and float(c.get("etf_regime_bonus", 0.0)) >= 10.0)
        cnt_sec_etf = sum(1 for c in candidates if c.get("is_sector_etf") and float(c.get("etf_regime_bonus", 0.0)) >= 5.0)
        cnt_accum = sum(1 for c in candidates if float(c.get("accum_score", 0.0)) >= 14.0)
        cnt_donchian = sum(1 for c in candidates if c.get("donchian_channel_breakout") or c.get("above_ma20"))
        cnt_supply = sum(1 for c in candidates if float(c.get("supply_score", 0.0)) >= 13.5)

        scalp_top = next(
            (
                f"{c['name']}(🇫🇷듀퐁+{c.get('scalp_bonus', 0):.0f}점·매수압력{c.get('dupont_buy_pressure_pct', 75):.0f}%)"
                for c in candidates
                if c.get("dupont_standard_passed")
            ),
            next((f"{c['name']}(+{c.get('scalp_bonus', 0):.0f}점)" for c in candidates if c.get("scalping_signal_detected")), "탐색중"),
        )
        bottom_top = next((f"{c['name']}(+{c.get('bottom_bonus', 0):.0f}점)" for c in candidates if c.get("bottom_breakout_detected")), "탐색중")
        news_top = next((f"{c['name']}(+{c.get('news_trend_bonus', 0):.1f}점·{c.get('sector', '')})" for c in candidates if float(c.get("news_trend_bonus", 0.0)) >= 3.0), "탐색중")
        now_kst = datetime.now(KST)
        now_est = datetime.now(EST)
        now_str = now_kst.strftime("%H:%M:%S")
        today_iso = now_est.strftime("%Y-%m-%d")
        hm_est = now_est.hour * 100 + now_est.minute
        is_intraday_reg = bool(now_est.weekday() < 5 and 930 <= hm_est <= 1600)

        with _STATE_LOCK:
            st = load_agent_state()
            if is_intraday_reg and all_candidates:
                prev_s_dt = str(st.get("last_intraday_scan_date", ""))
                st["last_intraday_scan_date"] = today_iso
                st["intraday_scan_count_today"] = (int(st.get("intraday_scan_count_today", 0)) + 1) if prev_s_dt == today_iso else 1
                st["last_intraday_scan_at"] = now_str

                prev_m_dt = str(st.get("last_intraday_macro_date", ""))
                st["last_intraday_macro_date"] = today_iso
                st["intraday_macro_count_today"] = (int(st.get("intraday_macro_count_today", 0)) + 1) if prev_m_dt == today_iso else 1
            elif st.get("last_intraday_scan_date") != today_iso:
                st["intraday_scan_count_today"] = 0
                st["intraday_macro_count_today"] = 0

            buy_eligible_cands = filter_candidates_by_etf_intraday_policy(
                candidates=candidates,
                state=st,
                macro_info=self.analyzer.news_trend_agent.macro_analyzer.get_global_and_domestic_market_regime(),
                exclude_ineligible_etfs=True,
            )
            top1_str = f"{buy_eligible_cands[0]['name']}({buy_eligible_cands[0]['total_score']}점)" if buy_eligible_cands else (
                f"{candidates[0]['name']}({candidates[0]['total_score']}점)" if candidates else "없음"
            )
            ma = st.setdefault("multi_agent_status", {})
            ma["pipeline_order"] = [
                "1. 🛡️ 무손실 이익잠금·리스크 방어 본부 AI (SellRiskGuardianAgent)",
                "2. 🌍 미국 글로벌 시황·주도섹터·1X ETF 본부 AI (NewsTrendCatalystAgent)",
                "3. 🔭 1분 NASDAQ·NYSE 전종목·Top50 유동성 발굴 본부 AI (AlphaScannerAgent)",
                "4. 🌋 바닥 대량거래·세력매집·추세 본부 AI (BottomVolumeBreakoutAgent)",
                "5. ⚡ 🇫🇷듀퐁 스탠다드 1분/5분봉 스캘핑 본부 AI (UltraScalpingMomentumAgent)",
                "6. 🔄 스캘핑 교체매수 및 무손실 매도 본부 AI (SmartBuyRotationAgent)",
                "7. 📊 계좌수익률·일별 수익실현율·매매로그 감사 본부 AI (AccountPerformanceAuditAgent)",
            ]
            ma["news_trend_agent"] = {
                "pipeline_rank": 2,
                "status": "ACTIVE",
                "last_scan_at": now_str,
                "catalyst_count": cnt_hot_news,
                "top_pick": news_top,
                "msg": f"[2순위 실행] 미국 시황·주도섹터 {cnt_hot_news}종목 & 1X ETF(인버스 {cnt_inv_etf}·섹터 {cnt_sec_etf}개) 선제 가점 ({news_top})",
                "sub_agents": {
                    "Sub-Agent 2-1 (NASDAQ·SOX·프리마켓)": "미국 나스닥·S&P500·필라델피아반도체·Mag7 프리마켓 ➔ 당일 미국장 5단계 시황 & 최선호 섹터 예측 완료",
                    "Sub-Agent 2-2 (미국 1X 인버스·섹터 ETF)": f"레버리지(2X/3X) 차단 · 1X 인버스({cnt_inv_etf}개) & 주도섹터 1X ETF({cnt_sec_etf}개) 시황가점 부여",
                    "Sub-Agent 2-3 (실시간 어닝·AI카탈리스트)": f"어닝서프라이즈·가이던스상향·AI신기술 호재 {cnt_hot_news}종목 포착 ({news_top})",
                },
            }
            ma["scanner_agent"] = {
                "pipeline_rank": 3,
                "status": "ACTIVE",
                "last_scan_at": now_str,
                "total_universe_analyzed": total_all_cnt,
                "count_80plus": cnt_80,
                "top1": top1_str,
                "msg": (
                    f"[3순위 실행 · NASDAQ·NYSE 시총 $2B+({total_all_cnt:,}개) 100% 전수분석] "
                    f"80점+ {cnt_80}종목 장전 (거래량Top50 내 80점+: {cnt_top50_vol}개 · 1위 {top1_str})"
                ),
                "sub_agents": {
                    "Sub-Agent 3-1 (NASDAQ·NYSE·1X ETF 수집)": f"NASDAQ·NYSE 시총 $2B+ 우량주 & 비레버리지 1X ETF({cnt_etf}종) 총 {total_all_cnt:,}개 수집",
                    "Sub-Agent 3-2 (거래량 Top50 유동성)": f"미국장 거래대금·거래량 Top 50 최우선 편입 (Top50 내 80점+ 주도주 {cnt_top50_vol}종목)",
                    "Sub-Agent 3-3 (기관·스마트머니·SEC)": f"월가 기관·스마트머니 매집 우수 {cnt_supply}종목 & EPS·PER·어닝 모멘텀 정밀 채점",
                },
            }
            ma["bottom_breakout_agent"] = {
                "pipeline_rank": 4,
                "status": "ACTIVE",
                "last_scan_at": now_str,
                "detected_count": cnt_bottom,
                "top_pick": bottom_top,
                "msg": f"[4순위 실행] 바닥권 대량거래 폭발(기관 기준봉) {cnt_bottom}종목 · 스마트머니 매집 우수 {cnt_accum}종목 포착 ({bottom_top})",
                "sub_agents": {
                    "Sub-Agent 4-1 (스마트머니 OBV·CMF)": f"폭등 전 매집(OBV 다이버전스·CMF·매집봉 Dry-Up) 우수 {cnt_accum}종목 선별",
                    "Sub-Agent 4-2 (바닥 기준봉·고점차단)": f"52주 바닥권 거래량 폭발 {cnt_bottom}종목 가점(+14점) & 기상승 고점과열 감점(-8점)",
                    "Sub-Agent 4-3 (돈치안·미너비니 VCP)": f"돈치안 20일 돌파 & 미너비니 SEPA/VCP 추세 통과 {cnt_donchian}종목 검증",
                },
            }
            ma["scalping_agent"] = {
                "pipeline_rank": 5,
                "status": "ACTIVE",
                "last_scan_at": now_str,
                "detected_count": cnt_scalp,
                "dupont_count": cnt_dupont,
                "fakeout_blocked_count": cnt_fakeout,
                "top_pick": scalp_top,
                "msg": (
                    f"[5순위 실행 · 🇫🇷듀퐁스탠다드 최우선] 박스권·중간선 돌파 & 내부매수압력 스캘핑 {cnt_scalp}종목 "
                    f"(🇫🇷듀퐁 진성돌파 {cnt_dupont}개 · 가짜돌파 차단 {cnt_fakeout}개 · 1위 {scalp_top})"
                ),
                "sub_agents": {
                    "Sub-Agent 5-1 (🇫🇷듀퐁 박스권·중간선·VWAP)": "박스권 지지·저항 및 정중앙 '중간선(Medium Line)' 돌파 · 가짜돌파(Fakeout) 판독 & 1분봉 VWAP 안착 감시",
                    "Sub-Agent 5-2 (🇫🇷듀퐁 내부 매수압력·장악형)": f"캔들 겉모습 착시 배제 · 내부 실제 매수압력(62%+) & 상승장악형 거래량 폭발 {cnt_scalp}종목 포착 ({scalp_top})",
                    "Sub-Agent 5-3 (🇫🇷듀퐁 가짜돌파·윗꼬리 차단)": f"박스권 저항선 가짜돌파(Fakeout {cnt_fakeout}종목) · 윗꼬리 매도세 · 음봉 추격매수 사전 차단",
                },
            }
            save_agent_state(st)
        return candidates

    def get_ready_candidates(
        self,
        max_price_per_share: float,
        min_market_cap: int,
        force_fresh: bool = False,
        max_cache_age_sec: int = 55,
    ) -> list[dict]:
        if not force_fresh:
            with self._lock:
                if self.latest_candidates and (time.time() - self.last_scan_ts <= max_cache_age_sec):
                    pool = self.latest_candidates
                else:
                    pool = load_candidate_cache(max_age_sec=max_cache_age_sec)
            if pool:
                return [
                    c for c in pool
                    if (max_price_per_share <= 0 or 0 < float(c.get("close", 0.0)) <= max_price_per_share)
                ]
        return self.scan_and_update_pool(
            max_price_per_share=max_price_per_share,
            min_market_cap=min_market_cap,
        )


class HardStopAndEodSubAgent:
    """
    [Sub-Agent 1-1] 🇫🇷🛡️ 듀퐁 스탠다드(Dupont Standard) 손절 기준 & 찬반토론 심의 · 14:30~15:20 스캘핑 비오버나이트 당일수익청산 서브 에이전트
    - 상위 에이전트: SellRiskGuardianAgent (1순위 매도·리스크 방어 본부 AI)
    - 핵심 원칙:
      1) [단순 호가 흔들기 기계적 손절 금지 & 🇫🇷듀퐁 스탠다드 손절 기준 적용]:
         · 단순 일시적 마이너스 구간에서는 기계적 손절을 하지 않고 보호하되,
         · 셀리아 듀퐁(Celia Dupont) 스탠다드 3대 손절 기준:
           ① 분봉 박스권 하단 지지선(dupont_box_low) 하향 이탈
           ② 캔들 내부 매도압력(Selling Pressure >= 56% / 매수압력 <= 44%) 지배적 역전
           ③ 박스 저항선 가짜돌파(Fakeout) 후 정중앙 중간선(dupont_medium_line) 붕괴 또는 시황별 손절선 이탈
           이 포착되면 즉시 **[🔴손절 찬성 AGENT vs 🟢손절 반대(홀딩) AGENT]의 객관적 3라운드 찬반 토론**에 회부하여 손절 여부를 최종 결정합니다!
      2) [스캘핑 비오버나이트 원칙]:
         · 장 후반(14:30~15:20) 수익·본전권(+0.25% 이상, ETF +0.06% 이상) 종목은 오버나이트하지 않고 전량 당일 수익실현 청산!
    """

    @staticmethod
    def check_hard_stop_or_eod(
        pnl_pct: float,
        cur_p: float,
        support_p: float,
        dynamic_stop_price: float,
        stop_loss_pct: float,
        overnight_min_profit_pct: float,
        tp1_done: bool,
        now_hm: int,
        dry_run: bool,
        regime_short: str,
        min_no_loss_profit_pct: float = 0.25,
        allow_loss_stop_sell: bool = True,
        dupont_info: dict | None = None,
        tp1_pct: float = 2.2,
        full_uptrend_min_tp_pct: float = 4.2,
        max_allowed_loss_floor_pct: float = -2.0,
    ) -> dict | None:
        # [👑 제5대원칙 시황 5단계별 동적 익절·손절 수호:
        #  1) 장세별 매도금지 하한선(1단계 -1.5% ~ 5단계 -3.0%) 이하로는 패닉셀 헐값 매도를 절대 하지 않는다!
        #  2) 상승추세에 있는 주식은 상승추세가 꺾일 때까지 끝까지 보유한다!
        #  3) 완전 상승추세 전환 주식은 장세별 목표(+2.4% ~ +8.0% 이상), 일반 상승추세는 1차 목표(+1.3% ~ +3.8% 이상)에서 수익실현한다!]
        loss_floor_pct = float(max_allowed_loss_floor_pct)
        if pnl_pct <= loss_floor_pct:
            return None

        dp = dupont_info or {}
        is_full_uptrend = bool(dp.get("is_full_uptrend_converted", False))
        is_uptrend_broken = bool(dp.get("is_uptrend_broken", False))
        min_req_tp_pct = float(full_uptrend_min_tp_pct) if is_full_uptrend else float(tp1_pct)

        # 상승추세가 아직 꺾이지 않은(not is_uptrend_broken) 수익권 종목은 장 후반(15:00~15:58 EST)이라도 팔지 않고 추세가 꺾일 때까지 끝까지 보유!
        if pnl_pct >= 0.0 and not is_uptrend_broken:
            return None

        # [원칙 1] 🌇 상승추세가 꺾인(is_uptrend_broken=True) 종목의 장세별 최소 기준 이상 이익실현 & 장마감 약보합 정리 (EST 15:00~15:40)
        if 1500 <= now_hm < 1540 and not dry_run and is_uptrend_broken and pnl_pct >= min_req_tp_pct:
            return {
                "action_tag": "SELL_EOD_CLEAR",
                "trigger_type": f"상승추세꺾임+{min_req_tp_pct:.1f}%이상익절",
                "requires_stop_loss_debate": False,
                "reason": (
                    f"[🛡️Sub-Agent 1-1 · 🌇{regime_short} 상승추세 꺾임 확인 +{min_req_tp_pct:.1f}% 이상 익절] "
                    f"미국장 후반(EST {now_hm // 100:02d}:{now_hm % 100:02d}) 상승추세 둔화/꺾임이 감지되어 장세별 목표 익절 기준(+{min_req_tp_pct:.1f}%↑)을 돌파한 수익권({pnl_pct:+.2f}%)에서 이익실현합니다."
                ),
            }

        # 1-B) EST 15:40 ~ 15:58 미국 정규장 마감 직전:
        if 1540 <= now_hm <= 1558 and not dry_run and is_uptrend_broken:
            if pnl_pct >= min_req_tp_pct:
                return {
                    "action_tag": "SELL_EOD_CLEAR",
                    "trigger_type": "추세꺾임장마감수익청산",
                    "requires_stop_loss_debate": False,
                    "is_eod_same_day_clearance": True,
                    "reason": (
                        f"[🛡️Sub-Agent 1-1 · 🌇{regime_short} 장마감 추세꺾임 확인 +{min_req_tp_pct:.1f}%↑ 수익청산] "
                        f"미국장 마감 직전(EST {now_hm // 100:02d}:{now_hm % 100:02d}) 상승추세가 꺾인 종목을 장세별 목표 수익권({pnl_pct:+.2f}% >= +{min_req_tp_pct:.1f}%)에서 이익실현합니다."
                    ),
                }
            if loss_floor_pct < pnl_pct < 0.0 and allow_loss_stop_sell:
                return {
                    "action_tag": "SELL_EOD_SAME_DAY_PRINCIPLE",
                    "trigger_type": f"장마감추세이탈청산({loss_floor_pct:.1f}%초과구간)",
                    "requires_stop_loss_debate": False,
                    "is_eod_same_day_clearance": True,
                    "reason": (
                        f"[🛡️Sub-Agent 1-1 · 🌇15:40~15:58 EST 추세이탈 약보합 당일청산 ({loss_floor_pct:.1f}% 초과 구간)] "
                        f"미국장 마감 직전(EST {now_hm // 100:02d}:{now_hm % 100:02d}) 상승추세가 꺾이고 "
                        f"장세별 매도금지선({loss_floor_pct:.1f}%)을 침범하지 않은 약보합({pnl_pct:+.2f}% > {loss_floor_pct:.1f}%) 포지션을 당일 청산·현금화합니다."
                    ),
                }

        # [원칙 2] 🇫🇷 장중 매도금지 하한선 도달 전 선제 듀퐁 스탠다드(Dupont Standard) 손절 기준 점검 (loss_floor_pct < pnl_pct < 0.0%)
        dp = dupont_info or {}
        dupont_box_low = float(dp.get("dupont_box_low", 0) or 0)
        dupont_medium = float(dp.get("dupont_medium_line", 0) or 0)
        dupont_buy_p = float(dp.get("dupont_buy_pressure_pct", 50.0))
        dupont_sell_p = round(100.0 - dupont_buy_p, 1)
        dupont_fakeout = bool(dp.get("dupont_fakeout_detected", False))

        broke_dupont_box_low = bool(dupont_box_low > 0 and cur_p < dupont_box_low * 0.998)
        dominant_selling_pressure = bool(dupont_sell_p >= 56.0)
        fakeout_medium_breakdown = bool(dupont_fakeout and dupont_medium > 0 and cur_p < dupont_medium * 0.998)
        effective_stop_pct = max(loss_floor_pct + 0.15, float(stop_loss_pct))
        hit_regime_stop_line = bool(pnl_pct <= effective_stop_pct or (cur_p <= support_p and support_p <= dynamic_stop_price))

        if allow_loss_stop_sell and loss_floor_pct < pnl_pct < 0.0 and (
            broke_dupont_box_low
            or (hit_regime_stop_line and dominant_selling_pressure)
            or fakeout_medium_breakdown
            or pnl_pct <= effective_stop_pct
        ):
            dupont_reasons = []
            if broke_dupont_box_low:
                dupont_reasons.append(f"박스하단지지선(${dupont_box_low:,.2f}) 이탈")
            if dominant_selling_pressure:
                dupont_reasons.append(f"내부매도압력({dupont_sell_p:.0f}%) 우위")
            if fakeout_medium_breakdown:
                dupont_reasons.append(f"가짜돌파(Fakeout)+중간선(${dupont_medium:,.2f}) 붕괴")
            if hit_regime_stop_line or pnl_pct <= effective_stop_pct:
                dupont_reasons.append(f"시황별손절선({effective_stop_pct:.1f}% / ${support_p:,.2f}) 이탈")

            dupont_summary = " · ".join(dupont_reasons)
            return {
                "action_tag": "SELL_DUPONT_STOP_LOSS",
                "trigger_type": f"듀퐁손절기준({dupont_summary})",
                "requires_stop_loss_debate": True,
                "reason": (
                    f"[🇫🇷Sub-Agent 1-1 · {regime_short} 하한선({loss_floor_pct:.1f}%) 도달 전 듀퐁 선제 손절 포착] "
                    f"수익률 {pnl_pct:+.2f}% (> {loss_floor_pct:.1f}%, {dupont_summary}) -> 🔴손절찬성 AI vs 🟢손절반대(홀딩) AI 3라운드 객관적 찬반토론 심의"
                ),
            }
        return None


class ProfitLockRatchetSubAgent:
    """
    [Sub-Agent 1-2] 🔒 시황 5단계별 동적 본전잠금(+0.6%~+1.8%) · 1차익절(+1.3%~+3.8%) · 완전상승 2차익절(+2.4%~+8.0%↑) · 고점 래칫 트레일링 서브 에이전트
    """

    @staticmethod
    def update_stepped_support(
        meta: dict,
        avg_p: float,
        highest_p: float,
        peak_pnl_pct: float,
        dynamic_stop_price: float,
        breakeven_trigger_pct: float,
        tp1_pct: float,
        trail_pct: float,
        is_full_uptrend: bool = False,
        full_uptrend_min_tp_pct: float = 4.2,
    ) -> float:
        stepped_support = float(dynamic_stop_price)
        be_trig = max(0.4, float(breakeven_trigger_pct))
        tp1_val = max(0.8, float(tp1_pct))
        full_tp_val = max(tp1_val + 0.5, float(full_uptrend_min_tp_pct))

        # 1) 장세별 본전잠금 발동 기준(1단계 +0.6% ~ 5단계 +1.8%) 도달 시 수수료+최소순익(+0.30% ~ +0.80%) 바닥 지지선 즉시 잠금
        if peak_pnl_pct >= be_trig or meta.get("breakeven_locked"):
            meta["breakeven_locked"] = True
            be_lock_pct = round(max(0.25, min(be_trig * 0.50, 1.0)), 2)
            breakeven_floor = round(avg_p * (1.0 + be_lock_pct / 100.0), 2)
            stepped_support = max(stepped_support, breakeven_floor)

        # 2) 장세별 1차 목표익절(1단계 +1.3% ~ 5단계 +3.8%) 돌파 시 1차 이익잠금선(tp1의 80% 수준) 설정 및 고점 트레일링 가동
        if peak_pnl_pct >= tp1_val or meta.get("tp1_done") or meta.get("tp1_locked"):
            meta["tp1_locked"] = True
            meta["breakeven_locked"] = True
            tp1_lock_pct = round(max(0.5, tp1_val * 0.78), 2)
            tp1_floor = round(avg_p * (1.0 + tp1_lock_pct / 100.0), 2)
            ratchet_tp1 = max(tp1_floor, round(highest_p * (1.0 + trail_pct / 100.0), 2))
            stepped_support = max(stepped_support, ratchet_tp1)

        # 3) 완전 상승추세 전환 종목이 장세별 완전상승 목표(1단계 +2.4% ~ 5단계 +8.0%) 도달 시 고수익 래칫 잠금
        if is_full_uptrend and (peak_pnl_pct >= full_tp_val or meta.get("tp_full_locked")):
            meta["tp_full_locked"] = True
            meta["breakeven_locked"] = True
            full_lock_pct = round(max(tp1_val, full_tp_val * 0.85), 2)
            profit_full_floor = round(avg_p * (1.0 + full_lock_pct / 100.0), 2)
            ratchet_floor = max(profit_full_floor, round(highest_p * (1.0 + trail_pct / 100.0), 2))
            stepped_support = max(stepped_support, ratchet_floor)

        prev_support = float(meta.get("support_price", dynamic_stop_price))
        support_p = round(max(dynamic_stop_price, prev_support, stepped_support), 2)
        meta["support_price"] = support_p
        return support_p


class LimitNetOrderSubAgent:
    """
    [Sub-Agent 1-3] 🕸️ 미국 거래소(NASDAQ/NYSE) 2차 목표가(+tp2%) 0초 지정가 자동익절 그물망 서브 에이전트
    """

    def __init__(self, kis_client: KISClient):
        self.kis = kis_client

    def ensure_limit_tp_net(self, ticker: str, name: str, qty: int, avg_p: float, cur_p: float, tp2_pct: float, log_entry: bool = False) -> None:
        if self.kis.is_paper or qty <= 0 or avg_p <= 0:
            return
        tp_limit_price = round_to_krx_tick(avg_p * (1.0 + tp2_pct / 100.0))
        if tp_limit_price > cur_p:
            try:
                tp_res = self.kis.place_order(
                    ticker=ticker,
                    qty=qty,
                    side="SELL",
                    price=tp_limit_price,
                    order_type="00",
                )
                if log_entry:
                    append_trade_log(
                        "INFO",
                        ticker,
                        name,
                        qty,
                        tp_limit_price,
                        f"[🛡️Sub-Agent 1-3 · +{tp2_pct:.1f}% 지정가 그물망 설치] 장중 고점 슈팅 시 0초 즉시 체결되도록 ${tp_limit_price:,.2f}에 지정가 매도 주문을 거래소에 선등록했습니다.",
                        tp_res.get("order_no", "-"),
                    )
            except Exception:
                pass


class SellRiskGuardianAgent:
    """
    [본부 에이전트 1 (파이프라인 1순위 · 최우선 0.1초 실행)] 🛡️🇫🇷 듀퐁 손절 찬반토론 & 무손실 이익잠금 본부 AI (Sell & Risk Guardian Agent)
    - 산하 3대 서브 에이전트(Sub-Agents):
      · Sub-Agent 1-1 (`HardStopAndEodSubAgent`): 🇫🇷듀퐁 스탠다드 손절 기준(박스하단 지지선 이탈·내부 매도압력 우위·가짜돌파 후 중간선 붕괴) 포착 시
        [🔴손절찬성 AI vs 🟢손절반대(홀딩) AI] 객관적 3라운드 찬반토론으로 손절 결정 & 14:30~15:20 수익권 비오버나이트 당일청산
      · Sub-Agent 1-2 (`ProfitLockRatchetSubAgent`): 본전잠금(+0.35%) · 1차 50% 확정익절 · 고점 래칫 트레일링 이익잠금
      · Sub-Agent 1-3 (`LimitNetOrderSubAgent`): KRX 거래소 2차 목표가(+2.0%~+8.0%) 0초 지정가 자동익절 그물망 유지
    """

    def __init__(
        self,
        kis_client: KISClient,
        debate_committee: BullBearDebateCommittee,
        analyzer: SwingAnalyzer | None = None,
    ):
        self.kis = kis_client
        self.debate_committee = debate_committee
        self.analyzer = analyzer
        self.hard_stop_sub_agent = HardStopAndEodSubAgent()
        self.profit_lock_sub_agent = ProfitLockRatchetSubAgent()
        self.limit_net_sub_agent = LimitNetOrderSubAgent(kis_client=kis_client)

    def evaluate_and_execute_sells(
        self,
        holdings: list[dict],
        state: dict,
        macro_info: dict,
        deposit: int,
        shared_exec_info: dict | None = None,
    ) -> dict:
        dry_run = bool(state.get("dry_run", False))
        rp = macro_info.get("regime_params") or {}
        stage_num = int(rp.get("stage", macro_info.get("stage", 3)))
        regime_short = str(rp.get("regime_short", f"{stage_num}단계 시황"))
        if state.get("adaptive_regime_mode", True) and rp:
            max_loss_floor_pct = float(rp.get("max_allowed_loss_floor_pct", -2.0))
            stop_loss_pct = max(max_loss_floor_pct + 0.15, float(rp.get("stop_loss_pct", -1.5)))
            breakeven_trigger_pct = max(0.5, float(rp.get("breakeven_trigger_pct", 1.1)))
            tp1_pct = max(1.0, float(rp.get("take_profit_1_pct", 2.2)))
            tp2_pct = max(2.2, float(rp.get("take_profit_2_pct", 5.0)))
            full_uptrend_min_tp_pct = max(tp1_pct + 0.5, float(rp.get("full_uptrend_min_tp_pct", 4.2)))
            trail_pct = float(rp.get("trailing_stop_pct", -0.9))
            overnight_min_profit_pct = max(0.8, float(rp.get("overnight_min_profit_pct", 1.5)))
            state["stop_loss_pct"] = stop_loss_pct
            state["max_allowed_loss_floor_pct"] = max_loss_floor_pct
            state["breakeven_trigger_pct"] = breakeven_trigger_pct
            state["take_profit_1_pct"] = tp1_pct
            state["take_profit_2_pct"] = tp2_pct
            state["full_uptrend_min_tp_pct"] = full_uptrend_min_tp_pct
            state["trailing_stop_pct"] = trail_pct
            state["rotation_loss_limit_pct"] = float(rp.get("rotation_loss_limit_pct", 2.0))
            state["min_swing_score"] = float(rp.get("min_swing_score", 81.0))
        else:
            max_loss_floor_pct = float(state.get("max_allowed_loss_floor_pct", -2.0))
            stop_loss_pct = max(max_loss_floor_pct + 0.15, float(state.get("stop_loss_pct", -1.5)))
            breakeven_trigger_pct = float(state.get("breakeven_trigger_pct", 1.1))
            tp1_pct = max(1.0, float(state.get("take_profit_1_pct", 2.2)))
            tp2_pct = max(2.2, float(state.get("take_profit_2_pct", 5.0)))
            full_uptrend_min_tp_pct = max(tp1_pct + 0.5, float(state.get("full_uptrend_min_tp_pct", 4.2)))
            trail_pct = float(state.get("trailing_stop_pct", -0.9))
            overnight_min_profit_pct = 1.5

        positions_meta = state.setdefault("positions_meta", {})
        debate_logs = state.setdefault("debate_logs", [])
        now_dt = datetime.now(KST)
        now_est = datetime.now(EST)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        now_hm = now_est.hour * 100 + now_est.minute

        # 공유 컨텍스트(shared_exec_info)가 있으면 재사용하여 KIS API 중복 호출을 원천 제거!
        if shared_exec_info is not None:
            exec_info_sell = shared_exec_info
        elif not dry_run and self.kis.is_configured and self.kis.cano and holdings:
            exec_info_sell = self.kis.get_today_executions()
        else:
            exec_info_sell = {"last_buy_by_ticker": {}, "last_sell_by_ticker": {}}

        sell_last_buy_map = exec_info_sell.get("last_buy_by_ticker", {})
        sell_last_sell_map = exec_info_sell.get("last_sell_by_ticker", {})

        actions_taken: list[str] = []
        just_sold_tickers: set[str] = set()
        need_fresh_rotation_scan = False
        rotation_trigger_type = ""
        locked_cnt = 0
        tp1_done_cnt = 0

        for h in holdings:
            tk = h["ticker"]
            name = h["name"]
            qty = int(h["qty"])
            if qty <= 0:
                continue
            avg_p = round(float(h["avg_price"]), 2)
            cur_p = round(float(h["current_price"]), 2)
            pnl_pct = float(h["profit_rate"])

            dynamic_stop_price = round(avg_p * (1.0 + stop_loss_pct / 100.0), 2)
            meta = positions_meta.setdefault(tk, {
                "name": name,
                "entry_price": avg_p,
                "highest_price": max(cur_p, avg_p),
                "support_price": dynamic_stop_price,
                "breakeven_locked": False,
                "tp1_done": False,
                "sim_qty": qty,
                "entry_ts": time.time(),
            })
            if abs(float(meta.get("entry_price", avg_p)) - avg_p) > max(0.05, avg_p * 0.01):
                meta["entry_price"] = avg_p
                meta["highest_price"] = max(cur_p, avg_p)
                meta["support_price"] = dynamic_stop_price
                meta["breakeven_locked"] = False
                meta["tp1_done"] = False

            b_rec = sell_last_buy_map.get(tk)
            s_rec = sell_last_sell_map.get(tk)
            if b_rec and s_rec and float(s_rec.get("elapsed_sec", 999999.0)) < float(b_rec.get("elapsed_sec", 0.0)):
                meta["tp1_done"] = True
                meta["breakeven_locked"] = True

            meta["last_price"] = cur_p
            if cur_p > float(meta.get("highest_price", cur_p)):
                meta["highest_price"] = cur_p

            highest_p = float(meta["highest_price"])
            peak_pnl_pct = ((highest_p - avg_p) / avg_p) * 100.0 if avg_p > 0 else pnl_pct
            drop_from_high_pct = ((cur_p - highest_p) / highest_p) * 100.0 if highest_p > 0 else 0.0

            live_dupont_eval: dict = meta.get("cached_live_eval") or {}
            if self.analyzer is not None and (time.time() - float(meta.get("cached_live_eval_ts", 0.0)) >= 20.0 or not live_dupont_eval):
                try:
                    raw_live_eval = self.analyzer.analyze_by_query(tk) or {}
                    live_dupont_eval = {
                        k: v for k, v in raw_live_eval.items()
                        if k not in ("ohlcv_df", "df_min") and not hasattr(v, "columns")
                    }
                    meta["cached_live_eval"] = live_dupont_eval
                    meta["cached_live_eval_ts"] = time.time()
                except Exception:
                    live_dupont_eval = meta.get("cached_live_eval") or {}

            is_full_uptrend_converted = bool(
                meta.get("full_uptrend_converted", False)
                or peak_pnl_pct >= max(2.0, tp1_pct * 1.15)
                or live_dupont_eval.get("donchian_channel_breakout", False)
                or live_dupont_eval.get("dupont_standard_passed", False)
                or live_dupont_eval.get("bottom_breakout_detected", False)
                or (
                    bool(live_dupont_eval.get("above_ma20", True))
                    and float(live_dupont_eval.get("disparity_20", 102.0) or 102.0) >= 101.5
                    and float(live_dupont_eval.get("dupont_buy_pressure_pct", 58.0) or 58.0) >= 55.0
                )
            )
            if is_full_uptrend_converted:
                meta["full_uptrend_converted"] = True

            min_req_tp_pct = full_uptrend_min_tp_pct if is_full_uptrend_converted else tp1_pct
            eff_tp2_pct = max(full_uptrend_min_tp_pct, tp2_pct) if is_full_uptrend_converted else tp2_pct

            support_p = self.profit_lock_sub_agent.update_stepped_support(
                meta=meta,
                avg_p=avg_p,
                highest_p=highest_p,
                peak_pnl_pct=peak_pnl_pct,
                dynamic_stop_price=dynamic_stop_price,
                breakeven_trigger_pct=breakeven_trigger_pct,
                tp1_pct=tp1_pct,
                trail_pct=trail_pct,
                is_full_uptrend=is_full_uptrend_converted,
                full_uptrend_min_tp_pct=full_uptrend_min_tp_pct,
            )
            if meta.get("breakeven_locked"):
                locked_cnt += 1
            if meta.get("tp1_done"):
                tp1_done_cnt += 1

            dp_box_low = float(live_dupont_eval.get("dupont_box_low", 0) or 0)
            dp_med_line = float(live_dupont_eval.get("dupont_medium_line", 0) or 0)
            dp_buy_press = float(live_dupont_eval.get("dupont_buy_pressure_pct", 55.0) or 55.0)
            dp_above_ma20 = bool(live_dupont_eval.get("above_ma20", True))

            hit_trailing_after_target = bool(
                peak_pnl_pct >= tp1_pct
                and (drop_from_high_pct <= trail_pct or cur_p <= support_p)
            )
            broke_chart_uptrend = bool(
                (dp_box_low > 0 and cur_p < dp_box_low * 0.998)
                or (dp_med_line > 0 and cur_p < dp_med_line * 0.992 and dp_buy_press < 46.0)
                or (not dp_above_ma20 and dp_buy_press < 45.0)
            )
            is_uptrend_broken = bool(hit_trailing_after_target or broke_chart_uptrend)
            meta["is_uptrend_broken"] = is_uptrend_broken
            live_dupont_eval["is_full_uptrend_converted"] = is_full_uptrend_converted
            live_dupont_eval["is_uptrend_broken"] = is_uptrend_broken

            meta["target_1"] = round_to_krx_tick(avg_p * (1.0 + tp1_pct / 100.0))
            meta["target_2"] = round_to_krx_tick(avg_p * (1.0 + eff_tp2_pct / 100.0))

            sell_reason = None
            sell_qty = 0
            action_tag = "SELL"
            requires_stop_loss_debate = False
            is_partial_tp1_sell = False
            min_no_loss_profit_pct = 0.06 if bool(classify_krx_etf(tk, name).get("is_etf")) else 0.15
            stop_locked_today = bool(state.get("stop_loss_locked_today", False))
            allow_loss_stop_sell = bool(state.get("allow_loss_stop_sell", True)) and not stop_locked_today

            hard_or_eod = self.hard_stop_sub_agent.check_hard_stop_or_eod(
                pnl_pct=pnl_pct,
                cur_p=cur_p,
                support_p=support_p,
                dynamic_stop_price=dynamic_stop_price,
                stop_loss_pct=stop_loss_pct,
                overnight_min_profit_pct=overnight_min_profit_pct,
                tp1_done=bool(meta.get("tp1_done")),
                now_hm=now_hm,
                dry_run=dry_run,
                regime_short=regime_short,
                min_no_loss_profit_pct=min_no_loss_profit_pct,
                allow_loss_stop_sell=allow_loss_stop_sell,
                dupont_info=live_dupont_eval,
                tp1_pct=tp1_pct,
                full_uptrend_min_tp_pct=full_uptrend_min_tp_pct,
                max_allowed_loss_floor_pct=max_loss_floor_pct,
            )
            if hard_or_eod is not None:
                sell_qty = qty
                action_tag = hard_or_eod["action_tag"]
                rotation_trigger_type = hard_or_eod["trigger_type"]
                sell_reason = hard_or_eod["reason"]
                requires_stop_loss_debate = bool(hard_or_eod.get("requires_stop_loss_debate", False))
            elif is_full_uptrend_converted and pnl_pct >= full_uptrend_min_tp_pct:
                if is_uptrend_broken or pnl_pct >= eff_tp2_pct:
                    sell_qty = qty
                    action_tag = "SELL_FULL_UPTREND_TARGET_HIT"
                    rotation_trigger_type = f"완전상승추세+{full_uptrend_min_tp_pct:.1f}%이상익절"
                    sell_reason = (
                        f"[🛡️Sub-Agent 1-2 · 👑{regime_short} 완전 상승추세 전환 종목 +{pnl_pct:.2f}% (>= +{full_uptrend_min_tp_pct:.1f}%) 수익실현!] "
                        f"장세별 완전상승 목표(+{full_uptrend_min_tp_pct:.1f}%~+{eff_tp2_pct:.1f}%) 돌파 후 고점(${highest_p:,.2f}, +{peak_pnl_pct:.2f}%) 트레일링 지지선(${support_p:,.2f}) 도달로 +{pnl_pct:.2f}% 수익을 확정합니다."
                    )
                elif not meta.get("tp_full_hold_logged"):
                    meta["tp_full_hold_logged"] = True
                    append_trade_log(
                        "INFO",
                        tk,
                        name,
                        qty,
                        cur_p,
                        f"[👑{regime_short} · 완전 상승추세 +{pnl_pct:.2f}% 돌파 -> 추세 꺾일 때까지 홀딩!] 장세별 이익잠금선(${support_p:,.2f})을 설정하고 2차 목표(+{eff_tp2_pct:.1f}%)까지 추세를 끝까지 추종합니다!",
                    )
            elif stage_num <= 3 and not meta.get("tp1_done") and qty >= 2 and pnl_pct >= tp1_pct and dp_buy_press < 58.0:
                # 1~3단계(초약세·약세·중립 순환매장)에서는 1차 목표가(tp1_pct) 도달 후 매수압력이 둔화될 때 50% 분할익절로 수익을 선제 확보!
                sell_qty = max(1, qty // 2)
                is_partial_tp1_sell = True
                meta["tp1_done"] = True
                action_tag = "SELL_TP1_PARTIAL_50PCT"
                rotation_trigger_type = f"1차목표+{tp1_pct:.1f}%분할익절"
                sell_reason = (
                    f"[🛡️Sub-Agent 1-2 · {regime_short} 1차 목표(+{tp1_pct:.1f}%) 도달 50% 분할익절] "
                    f"변동성 장세에서 +{pnl_pct:.2f}% 수익 도달 후 매수압력 둔화({dp_buy_press:.0f}%)가 감지되어 보유 {qty}주 중 {sell_qty}주(50%) 수익을 선제 확정하고 잔여 물량은 트레일링(${support_p:,.2f}) 추종합니다."
                )
            elif pnl_pct >= tp1_pct and is_uptrend_broken:
                sell_qty = qty
                action_tag = "SELL_TRAIL_ROTATE"
                rotation_trigger_type = f"상승추세꺾임+{tp1_pct:.1f}%이상익절"
                sell_reason = (
                    f"[🛡️Sub-Agent 1-2 · {regime_short} 상승추세 꺾임 확인 +{pnl_pct:.2f}% (>= +{tp1_pct:.1f}%) 수익확정] "
                    f"고점(${highest_p:,.2f}, +{peak_pnl_pct:.2f}%) 대비 {drop_from_high_pct:.2f}% 조정 / 이익잠금 지지선(${support_p:,.2f}) 이탈로 상승추세가 꺾여 +{pnl_pct:.2f}% 이익실현합니다."
                )
            elif meta.get("breakeven_locked") and peak_pnl_pct >= breakeven_trigger_pct and pnl_pct >= min_no_loss_profit_pct and cur_p <= support_p and is_uptrend_broken:
                sell_qty = qty
                action_tag = "SELL_BREAKEVEN_PROTECT"
                rotation_trigger_type = f"본전잠금+{breakeven_trigger_pct:.1f}%보호익절"
                sell_reason = (
                    f"[🛡️Sub-Agent 1-2 · {regime_short} 본전잠금(+{breakeven_trigger_pct:.1f}% 도달 후 지지선 ${support_p:,.2f} 이탈) 무손실 수익보호] "
                    f"고점(+{peak_pnl_pct:.2f}%) 달성 후 조정이 발생하여 손실 전환 전 무손실 수익권({pnl_pct:+.2f}%)에서 안전하게 이익잠금 청산합니다."
                )

            if sell_qty > 0 and sell_reason:
                debate_stock_payload = {
                    "ticker": tk,
                    "name": name,
                    "close": cur_p,
                    "total_score": float(live_dupont_eval.get("total_score", 78.0)),
                    "stop_loss_limit_pct": stop_loss_pct,
                    "max_allowed_loss_floor_pct": max_loss_floor_pct,
                    "dupont_box_low": live_dupont_eval.get("dupont_box_low", 0),
                    "dupont_box_high": live_dupont_eval.get("dupont_box_high", 0),
                    "dupont_medium_line": live_dupont_eval.get("dupont_medium_line", 0),
                    "dupont_buy_pressure_pct": live_dupont_eval.get("dupont_buy_pressure_pct", 50.0),
                    "dupont_fakeout_detected": live_dupont_eval.get("dupont_fakeout_detected", False),
                    "above_vwap": live_dupont_eval.get("above_vwap", False),
                    "above_ma20": live_dupont_eval.get("above_ma20", True),
                    "accum_score": live_dupont_eval.get("accum_score", 12.0),
                    "bottom_breakout_detected": live_dupont_eval.get("bottom_breakout_detected", False),
                    "is_overextended_high": live_dupont_eval.get("is_overextended_high", False),
                    "inst_net_5d_eok": live_dupont_eval.get("inst_net_5d_eok", 0.0),
                    "frgn_net_5d_eok": live_dupont_eval.get("frgn_net_5d_eok", 0.0),
                }
                sell_debate = self.debate_committee.conduct_debate(
                    action_type="STOP_LOSS" if requires_stop_loss_debate else "SELL",
                    stock_data=debate_stock_payload,
                    macro_info=macro_info,
                    rounds=3,
                    current_pnl_pct=pnl_pct,
                    sell_trigger_reason=rotation_trigger_type or "리스크관리",
                )
                debate_logs.insert(0, {
                    "timestamp": now_str,
                    **sell_debate,
                })
                meta["last_stop_debate_verdict"] = sell_debate.get("verdict_summary", "")
                meta["last_stop_debate_approved"] = bool(sell_debate.get("approved", True))
                meta["last_stop_debate_scores"] = f"찬성(매도){sell_debate['bear_total_score']}점 vs 반대(홀딩){sell_debate['bull_total_score']}점"

                sup_agent_sell = SupremePrincipleAgent(kis_client=self.kis)
                sup_sl_verdict = sup_agent_sell.validate_and_override_order(
                    side="SELL",
                    ticker=tk,
                    qty=sell_qty,
                    price=cur_p,
                    order_type="01",
                    bal_snapshot=state.get("last_kis_balance_snapshot"),
                    context={
                        "is_stop_loss": bool(requires_stop_loss_debate or pnl_pct < 0.0),
                        "pnl_pct": pnl_pct,
                        "is_eod_same_day_clearance": bool(action_tag in ("SELL_EOD_SAME_DAY_PRINCIPLE", "SELL_EOD_CLEAR", "SELL_BREAKEVEN_PROTECT") or (1540 <= now_hm <= 1558)),
                        "is_uptrend": bool(pnl_pct >= 0.0),
                        "is_full_uptrend_converted": is_full_uptrend_converted,
                        "is_uptrend_broken": is_uptrend_broken,
                        "is_partial_tp1_sell": is_partial_tp1_sell,
                        "min_uptrend_tp_pct": tp1_pct if action_tag != "SELL_BREAKEVEN_PROTECT" else min_no_loss_profit_pct,
                        "min_full_uptrend_tp_pct": full_uptrend_min_tp_pct if action_tag != "SELL_BREAKEVEN_PROTECT" else min_no_loss_profit_pct,
                        "max_allowed_loss_floor_pct": max_loss_floor_pct,
                    },
                )
                if not sup_sl_verdict.get("allowed", False):
                    now_deb_ts = time.time()
                    if now_deb_ts - float(meta.get("last_stop_debate_log_ts", 0.0)) >= 180.0:
                        meta["last_stop_debate_log_ts"] = now_deb_ts
                        append_trade_log(
                            "INFO",
                            tk,
                            name,
                            0,
                            cur_p,
                            sup_sl_verdict.get("veto_reason", "[👑대원칙 제3·5조 VETO] 대원칙 위배로 매도를 차단합니다."),
                            status="VETO_BY_SUPREME_PRINCIPLE",
                        )
                    continue

                is_eod_same_day_force = (action_tag == "SELL_EOD_SAME_DAY_PRINCIPLE")
                if not is_eod_same_day_force and (
                    (requires_stop_loss_debate and not sell_debate.get("approved", False))
                    or (not requires_stop_loss_debate and pnl_pct < min_no_loss_profit_pct)
                ):
                    now_deb_ts = time.time()
                    if now_deb_ts - float(meta.get("last_stop_debate_log_ts", 0.0)) >= 180.0:
                        meta["last_stop_debate_log_ts"] = now_deb_ts
                        append_trade_log(
                            "INFO",
                            tk,
                            name,
                            0,
                            cur_p,
                            f"{sell_reason} ➔ {sell_debate['verdict_summary']}",
                            status="SKIP_STOP_LOSS_BY_DEBATE",
                        )
                    continue

                sell_reason = (
                    f"{sell_reason} | [{sell_debate['verdict_summary']}]"
                    if requires_stop_loss_debate
                    else f"{sell_reason} | [AI 3라운드 토론: 매도/교체 {sell_debate['bear_total_score']}점 > 홀딩 {sell_debate['bull_total_score']}점]"
                )

                if dry_run:
                    meta["sim_qty"] = max(0, qty - sell_qty)
                    h["qty"] = meta["sim_qty"]
                    deposit = round(float(deposit) + float(sell_qty) * cur_p * 0.999, 2)
                    if meta["sim_qty"] == 0:
                        positions_meta.pop(tk, None)
                        just_sold_tickers.add(tk)
                        need_fresh_rotation_scan = True
                    if requires_stop_loss_debate or pnl_pct < 0.0:
                        SupremePrincipleAgent(kis_client=self.kis).veto_enforcer.record_stop_loss_execution(
                            ticker=tk, name=name, pnl_pct=pnl_pct, reason=sell_reason
                        )
                    append_trade_log(action_tag, tk, name, sell_qty, cur_p, f"[모의시뮬] {sell_reason}", "SIM-ORDER")
                    actions_taken.append(f"{name} {sell_qty}주 매도(시뮬)")
                else:
                    try:
                        self.kis.cancel_open_orders_for_ticker(tk)
                        breakeven_floor_p = round_to_krx_tick(avg_p * (1.0 + min_no_loss_profit_pct / 100.0))
                        if not requires_stop_loss_debate and avg_p > 0:
                            sell_limit_p = max(round_to_krx_tick(cur_p), breakeven_floor_p)
                            res = self.kis.place_order(ticker=tk, qty=sell_qty, side="SELL", price=sell_limit_p, order_type="00")
                        else:
                            res = self.kis.place_order(ticker=tk, qty=sell_qty, side="SELL", price=cur_p, order_type="01")
                        if requires_stop_loss_debate or pnl_pct < 0.0:
                            st_tr = SupremePrincipleAgent(kis_client=self.kis).veto_enforcer.record_stop_loss_execution(
                                ticker=tk, name=name, pnl_pct=pnl_pct, reason=sell_reason
                            )
                            state["today_stop_loss_count"] = int(st_tr.get("stop_loss_count", 0))
                            state["stop_loss_locked_today"] = int(st_tr.get("stop_loss_count", 0)) >= 5
                        append_trade_log(action_tag, tk, name, sell_qty, cur_p, sell_reason, res.get("order_no", "-"))
                        actions_taken.append(f"{name} {sell_qty}주 매도 완료")
                        rem_qty = max(0, qty - sell_qty)
                        h["qty"] = rem_qty
                        try:
                            time.sleep(0.3)
                            refreshed_b = self.kis.get_balance()
                            d2_b = float(refreshed_b.get("d2_deposit", 0.0))
                            ord_b = float(refreshed_b.get("orderable_cash", 0.0))
                            deposit = ord_b if (d2_b > 0 and not refreshed_b.get("has_margin_debt")) else 0.0
                        except Exception:
                            deposit = max(0.0, float(deposit))
                        if rem_qty == 0:
                            positions_meta.pop(tk, None)
                            just_sold_tickers.add(tk)
                            need_fresh_rotation_scan = True
                        elif not self.kis.is_paper and avg_p > 0 and not (1500 <= now_hm <= 1558):
                            self.limit_net_sub_agent.ensure_limit_tp_net(tk, name, rem_qty, avg_p, cur_p, eff_tp2_pct, log_entry=False)
                    except Exception as e:
                        append_trade_log("ERROR", tk, name, sell_qty, cur_p, f"매도 주문 실패: {e}", status="ERROR")
            elif not dry_run and not self.kis.is_paper and qty > 0 and avg_p > 0 and not (1500 <= now_hm <= 1558):
                ord_psbl = int(h.get("ord_psbl_qty", qty))
                if ord_psbl >= qty:
                    self.limit_net_sub_agent.ensure_limit_tp_net(tk, name, qty, avg_p, cur_p, eff_tp2_pct, log_entry=True)

        monitored_cnt = sum(1 for h in holdings if int(h.get("qty", 0)) > 0)
        ma = state.setdefault("multi_agent_status", {})
        ma["sell_agent"] = {
            "pipeline_rank": 1,
            "status": "TRIGGERED" if actions_taken else "GUARDING",
            "last_check_at": datetime.now(KST).strftime("%H:%M:%S"),
            "monitored_count": monitored_cnt,
            "msg": (
                f"[1순위 실행 · {regime_short}] 매도·리스크 방어 집행 완료 ({', '.join(actions_taken)}) -> 6순위 교체매수·매도 AI 연동"
                if actions_taken
                else f"[1순위 실행 · {regime_short}] 보유 {monitored_cnt}종목 감시 (선제손절 {stop_loss_pct:+.1f}% · {max_loss_floor_pct:.1f}%↓매도금지 / 본전잠금 +{breakeven_trigger_pct:.1f}% / 1차 +{tp1_pct:.1f}% · 완전상승 +{full_uptrend_min_tp_pct:.1f}%~+{tp2_pct:.1f}%)"
            ),
            "sub_agents": {
                "Sub-Agent 1-1 (🛡️장세별선제손절·투매금지·당일청산)": f"시황선제손절({stop_loss_pct:+.1f}%) · {max_loss_floor_pct:.1f}%↓ 헐값매도금지 보호 · EST 15:40+ 당일청산",
                "Sub-Agent 1-2 (본전잠금·1차/2차익절·래칫)": f"본전잠금(+{breakeven_trigger_pct:.1f}%, {locked_cnt}종목) · 1차익절(+{tp1_pct:.1f}%) · 완전상승(+{full_uptrend_min_tp_pct:.1f}%↑) · 트레일링({trail_pct:.1f}%)",
                "Sub-Agent 1-3 (NASDAQ/NYSE 지정가 그물망)": f"보유 {monitored_cnt}종목 +{tp2_pct:.1f}% 2차 목표가 미국 거래소 지정가 매도 선등록 유지",
            },
        }

        return {
            "deposit": deposit,
            "actions_taken": actions_taken,
            "just_sold_tickers": just_sold_tickers,
            "need_fresh_rotation_scan": need_fresh_rotation_scan,
            "rotation_trigger_type": rotation_trigger_type,
        }


class DynamicSizingSlotSubAgent:
    """
    [Sub-Agent 6-1] 💼 USD 예수금 구간별 3/4/6종목 동적 분할 & 미수·단일종목 과다매수 원천차단 서브 에이전트 (Dynamic Sizing & Slot Budget Sub-Agent)
    - Parent: SmartBuyRotationAgent (6순위 본부 에이전트)
    - 총 자산 구간별 최적 분할(≤$1,500 3종목 / ≤$3,500 4종목 / >$3,500 6종목) 및 종목당 최대 매수 한도를 산출합니다.
    """

    @staticmethod
    def evaluate_sizing(
        deposit: float,
        holdings: list[dict],
        fallback_budget: float = 1000.0,
        initial_principal: float = 1000.0,
        settled_net_asset: float = 0.0,
    ) -> dict:
        holdings_eval = sum(
            float(h.get("eval_amount", 0.0)) or (int(h.get("qty", 0)) * float(h.get("current_price", 0.0)))
            for h in holdings
            if int(h.get("qty", 0)) > 0
        )
        if settled_net_asset >= 100.0:
            effective_capital = settled_net_asset
        else:
            live_total_capital = max(0.0, float(deposit)) + holdings_eval
            effective_capital = live_total_capital if live_total_capital >= 100.0 else float(fallback_budget)
        return compute_dynamic_position_sizing(effective_capital, initial_principal=initial_principal)

    @staticmethod
    def compute_order_qty(
        deposit: float,
        open_slots: int,
        slot_budget: float,
        price: float,
        dry_run: bool = False,
        existing_holding_amt: float = 0.0,
        no_margin_max_amt: float | None = None,
        no_margin_max_qty: int | None = None,
    ) -> tuple[int, float]:
        # [👑 제2대원칙 강제: 항상 1/N 균등한 비율로 투자하며 단일종목 중복매수·몰빵 절대 금지]
        if price <= 0 or existing_holding_amt > 0:
            return 0, 0.0
        equal_slot_budget = max(0.0, float(slot_budget))
        if not dry_run:
            if deposit <= 0:
                return 0, 0.0
            buy_budget = min(equal_slot_budget, round(float(deposit) * 0.96, 2))
            if no_margin_max_amt is not None and no_margin_max_amt >= 0:
                buy_budget = min(buy_budget, round(float(no_margin_max_amt) * 0.97, 2))
        else:
            buy_budget = equal_slot_budget
        qty = int(buy_budget // price)
        if not dry_run and no_margin_max_qty is not None and no_margin_max_qty >= 0:
            qty = min(qty, int(no_margin_max_qty))
        return max(0, qty), max(0.0, round(buy_budget, 2))


class AntiChurnRotationSubAgent:
    """
    [Sub-Agent 6-2] 🔄 무손실(No-Loss) 스캘핑 매도 · 비오버나이트 당일청산 · 1분 최고점 교체매매 서브 에이전트
    """

    @staticmethod
    def get_no_loss_min_profit_pct(ticker: str, name: str = "") -> float:
        return 0.06 if bool(classify_krx_etf(str(ticker).strip(), str(name)).get("is_etf")) else 0.15

    @staticmethod
    def build_cooldown_excluded_tickers(
        just_sold_tickers: set[str],
        stop_loss_sold_set: set[str],
        today_sell_cnt_map: dict,
        last_sell_map: dict,
        cooldown_sec: float = 1800.0,
    ) -> set[str]:
        excluded: set[str] = set(just_sold_tickers) | set(stop_loss_sold_set)
        for s_tk_prev, s_cnt in today_sell_cnt_map.items():
            if int(s_cnt) >= 2:
                excluded.add(s_tk_prev)
        for s_tk_prev, s_rec in last_sell_map.items():
            if float(s_rec.get("elapsed_sec", 999999.0)) < cooldown_sec:
                excluded.add(s_tk_prev)
        return excluded

    @classmethod
    def select_no_loss_scalp_or_eod_sells(
        cls,
        holdings: list[dict],
        just_sold_tickers: set[str],
        positions_meta: dict,
        last_buy_map: dict,
        tp1_pct: float,
        now_hm: int,
        now_ts: float,
        dry_run: bool = False,
        full_uptrend_min_tp_pct: float = 4.2,
        max_allowed_loss_floor_pct: float = -2.0,
    ) -> list[dict]:
        """
        스캘핑 비오버나이트(No-Overnight) 및 시황 5단계별 목표 수익 도달 후 추세 꺾임 매도 대상을 선별합니다.
        """
        sell_targets: list[dict] = []
        for h in holdings:
            h_tk = str(h.get("ticker", "")).strip()
            h_nm = str(h.get("name", h_tk))
            h_qty = int(h.get("qty", 0))
            if h_qty <= 0 or h_tk in just_sold_tickers:
                continue
            h_pnl = float(h.get("profit_rate", 0.0))
            h_cur_p = float(h.get("current_price", 0.0))
            h_avg_p = float(h.get("avg_price", h_cur_p))
            min_no_loss_pct = cls.get_no_loss_min_profit_pct(h_tk)
            breakeven_price = round_to_krx_tick(h_avg_p * (1.0 + min_no_loss_pct / 100.0))

            if h_pnl <= float(max_allowed_loss_floor_pct) or h_pnl < min_no_loss_pct or h_cur_p < breakeven_price:
                continue

            h_meta = positions_meta.get(h_tk, {})
            is_full_uptrend = bool(h_meta.get("full_uptrend_converted", False))
            is_uptrend_broken = bool(h_meta.get("is_uptrend_broken", False))
            min_uptrend_tp = float(full_uptrend_min_tp_pct) if is_full_uptrend else max(0.8, float(tp1_pct))

            if not is_uptrend_broken or h_pnl < min_uptrend_tp:
                continue

            sell_targets.append({
                "holding": h,
                "action_tag": "SELL_NO_LOSS_RECOVERY",
                "trigger_type": f"상승추세꺾임+{min_uptrend_tp:.1f}%이상이익실현",
                "reason": (
                    f"[🔄Sub-Agent 6-2 · 🚀시황별 상승추세 꺾임 확인 +{min_uptrend_tp:.1f}% 이상 수익실현] "
                    f"보유 종목 {h_nm}이 현재 시황 목표 수익률({h_pnl:+.2f}% >= +{min_uptrend_tp:.1f}%) 돌파 후 추세 둔화가 감지되어 이익실현 매도합니다."
                ),
            })
        return sell_targets

    @classmethod
    def select_swap_target(
        cls,
        holdings: list[dict],
        just_sold_tickers: set[str],
        positions_meta: dict,
        last_buy_map: dict,
        cand_score_map: dict,
        analyzer: SwingAnalyzer,
        top1_sc: float,
        winner_protect_pct: float,
        min_hold_min: float,
        rot_loss_limit: float,
        min_score_gap: float,
        now_ts: float,
        tp1_pct: float = 2.2,
        full_uptrend_min_tp_pct: float = 4.2,
    ) -> dict | None:
        eligible_swap_holdings = []
        for h in holdings:
            h_tk = h["ticker"]
            h_qty = int(h.get("qty", 0))
            if h_qty <= 0 or h_tk in just_sold_tickers:
                continue
            h_pnl = float(h.get("profit_rate", 0.0))
            h_cur_p = float(h.get("current_price", 0.0))
            h_avg_p = float(h.get("avg_price", h_cur_p))
            h_meta = positions_meta.get(h_tk, {})

            is_full_uptrend = bool(h_meta.get("full_uptrend_converted", False))
            is_uptrend_broken = bool(h_meta.get("is_uptrend_broken", False))
            if not is_uptrend_broken:
                continue
            min_swap_profit_pct = float(full_uptrend_min_tp_pct) if is_full_uptrend else max(0.8, float(rot_loss_limit), float(tp1_pct))
            min_swap_price = round_to_krx_tick(h_avg_p * (1.0 + min_swap_profit_pct / 100.0))
            if h_pnl < min_swap_profit_pct or h_cur_p < min_swap_price:
                continue

            buy_rec = last_buy_map.get(h_tk)
            if buy_rec:
                held_min = float(buy_rec.get("elapsed_sec", 0.0)) / 60.0
            elif h_meta.get("entry_ts"):
                held_min = (now_ts - float(h_meta.get("entry_ts", now_ts))) / 60.0
            else:
                held_min = 999.0

            if held_min < max(15.0, float(min_hold_min)):
                continue

            if h_tk in cand_score_map:
                h_cur_score = cand_score_map[h_tk]
            else:
                live_h = analyzer.analyze_by_query(h_tk)
                h_cur_score = float(live_h.get("total_score", 80.0)) if live_h else 80.0
                cand_score_map[h_tk] = h_cur_score

            if h_pnl >= min_swap_profit_pct and (top1_sc - h_cur_score) >= max(4.0, float(min_score_gap)):
                eligible_swap_holdings.append(h)

        if not eligible_swap_holdings:
            return None
        return min(
            eligible_swap_holdings,
            key=lambda x: (cand_score_map.get(x["ticker"], 80.0), float(x.get("profit_rate", 0.0))),
        )


NoLossScalpSellAndRotationSubAgent = AntiChurnRotationSubAgent


class BullBearDebateSubAgent:
    """
    [Sub-Agent 6-3] ⚖️ 교체매수 및 매도 직전 Bull vs Bear 3라운드 심층 토론 최종 승인 서브 에이전트
    """

    def __init__(self, macro_analyzer: GlobalMacroAndSectorAnalyzer, debate_committee: BullBearDebateCommittee):
        self.macro_analyzer = macro_analyzer
        self.debate_committee = debate_committee

    def verify_buy_candidate(self, tk: str, name: str, cand: dict, macro_info: dict) -> tuple[dict, dict]:
        sector_info = self.macro_analyzer.analyze_stock_and_sector_intelligence(tk, name)
        buy_debate = self.debate_committee.conduct_debate(
            action_type="BUY",
            stock_data=cand,
            macro_info=macro_info,
            sector_info=sector_info,
            rounds=3,
        )
        return sector_info, buy_debate


class SmartBuyRotationAgent:
    """
    [6순위 본부 에이전트] 🔄 스캘핑 교체매수 및 무손실 매도 집행 본부 AI (Smart Buy & No-Loss Sell Rotation Agent)
    """

    def __init__(
        self,
        kis_client: KISClient,
        analyzer: SwingAnalyzer,
        scanner_agent: AlphaScannerAgent,
        macro_analyzer: GlobalMacroAndSectorAnalyzer,
        debate_committee: BullBearDebateCommittee,
    ):
        self.kis = kis_client
        self.analyzer = analyzer
        self.scanner_agent = scanner_agent
        self.macro_analyzer = macro_analyzer
        self.debate_committee = debate_committee
        self.sizing_sub_agent = DynamicSizingSlotSubAgent()
        self.rotation_sub_agent = AntiChurnRotationSubAgent()
        self.debate_sub_agent = BullBearDebateSubAgent(
            macro_analyzer=macro_analyzer,
            debate_committee=debate_committee,
        )
        self.candle_guard_sub_agent = WickAndOverheatGuardSubAgent()

    def evaluate_holdings_sell_and_overnight_status(
        self,
        holdings: list[dict],
        state: dict,
        macro_info: dict | None = None,
    ) -> list[dict]:
        """
        현재 보유 중인 종목들의 [무손실 손익분기 단가], [시황 5단계별 동적 1차/2차 목표익절가], [손절금지 보호 상태]를 산출하여 반환합니다.
        """
        positions_meta = state.get("positions_meta", {}) if isinstance(state, dict) else {}
        rp = (macro_info or {}).get("regime_params") or {}
        tp1_pct = float(rp.get("take_profit_1_pct", state.get("take_profit_1_pct", 2.2)))
        tp2_pct = float(rp.get("take_profit_2_pct", state.get("take_profit_2_pct", 5.0)))
        full_tp_pct = float(rp.get("full_uptrend_min_tp_pct", state.get("full_uptrend_min_tp_pct", 4.2)))
        stop_pct = float(rp.get("stop_loss_pct", state.get("stop_loss_pct", -1.5)))
        loss_floor_pct = float(rp.get("max_allowed_loss_floor_pct", state.get("max_allowed_loss_floor_pct", -2.0)))

        rows: list[dict] = []
        for h in holdings:
            qty = int(h.get("qty", 0))
            if qty <= 0:
                continue
            tk = str(h.get("ticker", "")).strip()
            name = str(h.get("name", tk))
            avg_p = round(float(h.get("avg_price", 0.0)), 2)
            cur_p = round(float(h.get("current_price", 0.0)), 2)
            pnl_pct = float(h.get("profit_rate", round(((cur_p - avg_p) / avg_p * 100.0), 2) if avg_p > 0 else 0.0))
            min_no_loss_pct = self.rotation_sub_agent.get_no_loss_min_profit_pct(tk, name)
            breakeven_p = round_to_krx_tick(avg_p * (1.0 + min_no_loss_pct / 100.0)) if avg_p > 0 else cur_p
            is_etf_item = bool(classify_krx_etf(tk, name).get("is_etf"))
            est_net_pnl_amt = round((cur_p * (1.0 - (0.0005 if is_etf_item else 0.001)) - avg_p) * qty, 2)
            is_net_profitable = bool(pnl_pct >= min_no_loss_pct and cur_p >= breakeven_p and est_net_pnl_amt >= 0)
            meta = positions_meta.get(tk, {})

            is_full_uptrend = bool(meta.get("full_uptrend_converted", False))
            is_uptrend_broken = bool(meta.get("is_uptrend_broken", False))
            req_tp_pct = full_tp_pct if is_full_uptrend else tp1_pct
            tp1_p = round_to_krx_tick(avg_p * (1.0 + tp1_pct / 100.0)) if avg_p > 0 else cur_p
            tp2_p = round_to_krx_tick(avg_p * (1.0 + max(full_tp_pct, tp2_pct) / 100.0)) if avg_p > 0 else cur_p

            if is_net_profitable:
                if is_full_uptrend:
                    if pnl_pct >= full_tp_pct:
                        status_label = (
                            f"🚀 완전 상승추세 +{pnl_pct:.2f}% (>= +{full_tp_pct:.1f}%) 달성 · "
                            + ("추세꺾임 수익실현" if is_uptrend_broken else f"2차(+{tp2_pct:.1f}%)까지 추세 홀딩 중!")
                        )
                    else:
                        status_label = f"🟢 완전 상승추세 진행 중 (장세별 목표 +{full_tp_pct:.1f}%~+{tp2_pct:.1f}% & 추세 홀딩 · 현재 {pnl_pct:+.2f}%)"
                elif pnl_pct >= tp1_pct:
                    status_label = (
                        f"🚀 1차 목표 +{pnl_pct:.2f}% (>= +{tp1_pct:.1f}%) 달성 · "
                        + ("추세꺾임 익절" if is_uptrend_broken else f"2차(+{tp2_pct:.1f}%) 트레일링 홀딩 중!")
                    )
                else:
                    status_label = f"🟢 상승추세 홀딩 중 (1차 +{tp1_pct:.1f}% / 2차 +{tp2_pct:.1f}% 목표 · 현재 {pnl_pct:+.2f}%)"
            else:
                need_up_pct = round(max(0.0, ((breakeven_p - cur_p) / max(0.01, cur_p)) * 100.0), 2)
                if pnl_pct <= loss_floor_pct:
                    status_label = f"🛡️ 제5대원칙 {loss_floor_pct:.1f}%↓ 헐값투매 금지 보호 중 (본전 ${breakeven_p:,.2f}까지 +{need_up_pct:.2f}%)"
                else:
                    status_label = f"🛡️ 선제손절({stop_pct:+.1f}%)·추세 감시 (본전 ${breakeven_p:,.2f}까지 +{need_up_pct:.2f}%)"

            rows.append({
                "ticker": tk,
                "name": name,
                "qty": qty,
                "avg_price": avg_p,
                "current_price": cur_p,
                "profit_rate": round(pnl_pct, 2),
                "est_net_pnl_amt": est_net_pnl_amt,
                "no_loss_breakeven_price": breakeven_p,
                "tp1_price": tp1_p,
                "tp2_price": tp2_p,
                "is_net_profitable": is_net_profitable,
                "scalp_sell_status": status_label,
            })
        return rows

    def execute_buys_and_rotations(
        self,
        holdings: list[dict],
        state: dict,
        macro_info: dict,
        deposit: float,
        just_sold_tickers: set[str],
        need_fresh_rotation_scan: bool,
        rotation_trigger_type: str,
        cached_candidates: list[dict] | None = None,
        shared_exec_info: dict | None = None,
    ) -> dict:
        dry_run = bool(state.get("dry_run", False))
        init_principal = float(state.get("initial_principal", 1000.0) or 1000.0)
        bal_snap = state.get("last_kis_balance_snapshot") or {}
        settled_net = float(bal_snap.get("settled_net_asset", 0.0) or 0.0)
        sizing = self.sizing_sub_agent.evaluate_sizing(
            deposit=deposit,
            holdings=holdings,
            fallback_budget=float(state.get("total_budget", init_principal)),
            initial_principal=init_principal,
            settled_net_asset=settled_net,
        )
        total_budget = sizing["total_capital"]
        max_positions = sizing["max_positions"]
        slot_budget = sizing["slot_budget"]
        tier_label = sizing["tier_label"]
        state["total_budget"] = total_budget
        state["max_positions"] = max_positions
        state["max_price_per_share"] = slot_budget

        rp = macro_info.get("regime_params") or {}
        stage_num = int(rp.get("stage", macro_info.get("stage", 3)))
        regime_short = str(rp.get("regime_short", f"{stage_num}단계 시황"))
        if state.get("adaptive_regime_mode", True) and rp:
            stop_loss_pct = float(rp.get("stop_loss_pct", -1.5))
            max_loss_floor_pct = float(rp.get("max_allowed_loss_floor_pct", -2.0))
            tp1_pct = float(rp.get("take_profit_1_pct", 2.2))
            tp2_pct = float(rp.get("take_profit_2_pct", 5.0))
            full_uptrend_min_tp_pct = float(rp.get("full_uptrend_min_tp_pct", 4.2))
            rot_loss_limit = max(0.25, float(rp.get("rotation_loss_limit_pct", 2.0)))
            winner_protect_pct = float(rp.get("winner_protect_profit_pct", 2.0))
            min_hold_min = float(rp.get("min_hold_minutes_for_rotation", 25.0))
            min_score_gap = float(rp.get("min_rotation_score_gap", 4.5))
            allow_1min_rotation = bool(rp.get("allow_1min_rotation", True))
            max_upper_wick_pct = float(rp.get("max_upper_wick_pct", -2.0))
            require_bullish = bool(rp.get("require_intraday_bullish", True))
            min_score = float(rp.get("min_swing_score", 81.0))
            effective_min_score = min_score
        else:
            stop_loss_pct = float(state.get("stop_loss_pct", -1.5))
            max_loss_floor_pct = float(state.get("max_allowed_loss_floor_pct", -2.0))
            tp1_pct = float(state.get("take_profit_1_pct", 2.2))
            tp2_pct = float(state.get("take_profit_2_pct", 5.0))
            full_uptrend_min_tp_pct = float(state.get("full_uptrend_min_tp_pct", 4.2))
            rot_loss_limit = 2.0
            winner_protect_pct = 2.0
            min_hold_min = 25.0
            min_score_gap = 4.5
            allow_1min_rotation = True
            max_upper_wick_pct = -2.0
            require_bullish = True
            min_score = max(80.0, float(state.get("min_swing_score", 81.0)))
            effective_min_score = max(min_score, min_score + float(macro_info.get("recommended_min_score_adj", 0.0)))

        kospi_chg = float(macro_info.get("kospi_change_pct", 0.0))
        kosdaq_chg = float(macro_info.get("kosdaq_change_pct", 0.0))
        if kospi_chg <= -1.5 or kosdaq_chg <= -1.5:
            allow_1min_rotation = False
            require_bullish = True
            effective_min_score = max(effective_min_score, 85.0)
            max_upper_wick_pct = max(max_upper_wick_pct, -2.0)

        positions_meta = state.setdefault("positions_meta", {})
        debate_logs = state.setdefault("debate_logs", [])
        now_dt = datetime.now(KST)
        now_est = datetime.now(EST)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        now_hm = now_est.hour * 100 + now_est.minute
        now_ts = time.time()

        active_tickers = {h["ticker"] for h in holdings if int(h.get("qty", 0)) > 0}
        open_slots = max(0, max_positions - len(active_tickers))
        actions_taken: list[str] = []

        sub_agents_info = [
            {
                "id": "Sub-Agent 6-1",
                "name": "DynamicSizingSlotSubAgent",
                "role": f"USD 예수금 동적 분할({tier_label} · 최대 {max_positions}슬롯 · 1슬롯 한도 ${slot_budget:,.2f}) & EST 15:00+ 오버나이트 진입차단",
                "status": "ACTIVE",
            },
            {
                "id": "Sub-Agent 6-2",
                "name": "NoLossScalpSellAndRotationSubAgent",
                "role": f"{max_loss_floor_pct:.1f}%↓ 투매금지 보호 · 시황별 무손실(+{tp1_pct:.1f}%/+{full_uptrend_min_tp_pct:.1f}%↑) 추세꺾임 수익청산 · +{min_score_gap:.1f}점 격차 교체매도",
                "status": "ACTIVE" if allow_1min_rotation else "NO_LOSS_SELL_ONLY",
            },
            {
                "id": "Sub-Agent 6-3",
                "name": "BullBearDebateSubAgent",
                "role": "교체매수 및 스캘핑 매도 직전 거시·섹터·차트 Bull vs Bear 3라운드 심층 토론 승인",
                "status": "ACTIVE",
            },
        ]

        if shared_exec_info is not None:
            exec_info = shared_exec_info
        else:
            exec_info = self.kis.get_today_executions() if (not dry_run and self.kis.is_configured and self.kis.cano) else {
                "last_order_elapsed_sec": 999999.0,
                "last_buy_by_ticker": {},
                "last_sell_by_ticker": {},
                "today_sell_count_by_ticker": {},
                "stop_loss_sold_tickers": set(),
            }
        last_order_elapsed = float(exec_info.get("last_order_elapsed_sec", 999999.0))
        last_buy_map = exec_info.get("last_buy_by_ticker", {})
        last_sell_map = exec_info.get("last_sell_by_ticker", {})
        today_sell_cnt_map = exec_info.get("today_sell_count_by_ticker", {})
        stop_loss_sold_set = set(exec_info.get("stop_loss_sold_tickers", set()))

        scalp_no_loss_sells = self.rotation_sub_agent.select_no_loss_scalp_or_eod_sells(
            holdings=holdings,
            just_sold_tickers=just_sold_tickers,
            positions_meta=positions_meta,
            last_buy_map=last_buy_map,
            tp1_pct=tp1_pct,
            now_hm=now_hm,
            now_ts=now_ts,
            dry_run=dry_run,
            full_uptrend_min_tp_pct=full_uptrend_min_tp_pct,
            max_allowed_loss_floor_pct=max_loss_floor_pct,
        )
        for s_item in scalp_no_loss_sells:
            h_target = s_item["holding"]
            s_tk = str(h_target["ticker"])
            s_nm = str(h_target["name"])
            s_qty = int(h_target["qty"])
            s_cur_p = round(float(h_target["current_price"]), 2)
            s_pnl = float(h_target.get("profit_rate", 0.0))
            s_tag = str(s_item["action_tag"])
            s_reason = str(s_item["reason"])

            if dry_run:
                meta_s = positions_meta.get(s_tk, {})
                meta_s["sim_qty"] = 0
                h_target["qty"] = 0
                positions_meta.pop(s_tk, None)
                deposit = round(float(deposit) + s_qty * s_cur_p * 0.999, 2)
                active_tickers.discard(s_tk)
                just_sold_tickers.add(s_tk)
                open_slots = max(0, max_positions - len(active_tickers))
                need_fresh_rotation_scan = True
                rotation_trigger_type = str(s_item["trigger_type"])
                append_trade_log(s_tag, s_tk, s_nm, s_qty, s_cur_p, f"[모의시뮬] {s_reason}", "SIM-SCALP-SELL")
                actions_taken.append(f"{s_nm}({s_pnl:+.2f}%) {s_qty}주 무손실 스캘핑매도(시뮬)")
            else:
                try:
                    self.kis.cancel_open_orders_for_ticker(s_tk)
                    s_avg_p = float(h_target.get("avg_price", s_cur_p))
                    s_min_no_loss = self.rotation_sub_agent.get_no_loss_min_profit_pct(s_tk, s_nm)
                    s_breakeven_p = round_to_krx_tick(s_avg_p * (1.0 + s_min_no_loss / 100.0))
                    s_limit_p = max(round_to_krx_tick(s_cur_p), s_breakeven_p)
                    s_res = self.kis.place_order(ticker=s_tk, qty=s_qty, side="SELL", price=s_limit_p, order_type="00")
                    h_target["qty"] = 0
                    positions_meta.pop(s_tk, None)
                    active_tickers.discard(s_tk)
                    just_sold_tickers.add(s_tk)
                    open_slots = max(0, max_positions - len(active_tickers))
                    need_fresh_rotation_scan = True
                    rotation_trigger_type = str(s_item["trigger_type"])
                    try:
                        time.sleep(0.35)
                        refreshed_bal = self.kis.get_balance()
                        d2_v = float(refreshed_bal.get("d2_deposit", 0.0))
                        ord_v = float(refreshed_bal.get("orderable_cash", 0.0))
                        deposit = ord_v if (d2_v > 0 and not refreshed_bal.get("has_margin_debt")) else 0.0
                    except Exception:
                        deposit = max(0.0, float(deposit))
                    append_trade_log(s_tag, s_tk, s_nm, s_qty, s_limit_p, s_reason, s_res.get("order_no", "-"))
                    actions_taken.append(f"{s_nm}({s_pnl:+.2f}%) {s_qty}주 무손실 지정가(${s_limit_p:,.2f}) 매도 완료")
                except Exception as e:
                    append_trade_log("ERROR", s_tk, s_nm, s_qty, s_cur_p, f"무손실 스캘핑 매도 실패: {e}", status="ERROR")

        # [핵심 방어 2] 미국 정규장 마감 1시간 전(EST 15:00 ~ 16:05)에는 신규 매수 및 교체매수를 중단하여 오버나이트 리스크를 방지!
        if 1500 <= now_hm <= 1605 and not dry_run:
            ma = state.setdefault("multi_agent_status", {})
            ma["buy_agent"] = {
                "pipeline_rank": 6,
                "status": "EXECUTED" if actions_taken else "NO_OVERNIGHT_GUARD",
                "last_action_at": now_dt.strftime("%H:%M:%S"),
                "open_slots": open_slots,
                "sub_agents": sub_agents_info,
                "msg": (
                    f"[EST 15:00+ 당일청산 완료] {', '.join(actions_taken)} (신규매수 보류)"
                    if actions_taken
                    else f"[EST 15:00+ 미국장 마감 전 오버나이트 방지 모드] 신규 매수·교체 진입을 차단하고 보유 {len(active_tickers)}종목의 추세 및 당일수익청산을 감시합니다."
                ),
            }
            return {"deposit": deposit, "actions_taken": actions_taken, "active_tickers": active_tickers}

        if not dry_run and not need_fresh_rotation_scan and last_order_elapsed < 48.0:
            ma = state.setdefault("multi_agent_status", {})
            ma["buy_agent"] = {
                "pipeline_rank": 6,
                "status": "COOLDOWN_GUARD",
                "last_action_at": now_dt.strftime("%H:%M:%S"),
                "open_slots": open_slots,
                "sub_agents": sub_agents_info,
                "msg": f"[멀티워커 충돌·핑퐁 방어] 최근 주문 체결 후 {int(last_order_elapsed)}초 경과 -> 중복 매매 방지를 위해 대기 중",
            }
            return {"deposit": deposit, "actions_taken": actions_taken, "active_tickers": active_tickers}

        cooldown_excluded_tickers = self.rotation_sub_agent.build_cooldown_excluded_tickers(
            just_sold_tickers=just_sold_tickers,
            stop_loss_sold_set=stop_loss_sold_set,
            today_sell_cnt_map=today_sell_cnt_map,
            last_sell_map=last_sell_map,
            cooldown_sec=1800.0,
        )

        min_mkt_cap = int(state.get("min_market_cap", 2_000_000_000))
        max_share_price = float(slot_budget)

        need_1min_check = (now_ts - float(state.get("last_1min_rotation_check_ts", 0.0))) >= 55.0
        if open_slots <= 0 and not need_1min_check and cached_candidates is None:
            ma = state.setdefault("multi_agent_status", {})
            ma["buy_agent"] = {
                "pipeline_rank": 6,
                "status": "FULL",
                "last_action_at": now_dt.strftime("%H:%M:%S"),
                "open_slots": 0,
                "sub_agents": sub_agents_info,
                "msg": f"[{tier_label}] {len(active_tickers)}/{max_positions}종목 가동 중 (손절금지 보호 & 무손실 교체·익절 감시)",
            }
            return {"deposit": deposit, "actions_taken": actions_taken, "active_tickers": active_tickers}

        if cached_candidates:
            candidates = [
                c for c in cached_candidates
                if 0 < float(c.get("close", 0.0)) <= max_share_price
            ]
        else:
            candidates = self.scanner_agent.get_ready_candidates(
                max_price_per_share=max_share_price,
                min_market_cap=min_mkt_cap,
                force_fresh=False,
                max_cache_age_sec=55,
            )

        state["last_1min_rotation_check_ts"] = now_ts
        etf_elig = check_etf_intraday_eligibility(state=state, macro_info=macro_info)
        etf_allowed_now = bool(etf_elig.get("etf_allowed_in_buy_ranking", False))
        allow_inverse_etf_entry = bool(etf_elig.get("inverse_etf_allowed_in_buy_ranking", False))
        inverse_guard_reason = str(etf_elig.get("reason") or macro_info.get("inverse_guard_reason", ""))

        effective_candidates_for_buy = filter_candidates_by_etf_intraday_policy(
            candidates=candidates,
            state=state,
            macro_info=macro_info,
            exclude_ineligible_etfs=True,
        )
        cand_score_map = {c["ticker"]: float(c.get("total_score", 0.0)) for c in effective_candidates_for_buy}

        all_market_ranked = select_donchian_priority_candidates(
            candidates=effective_candidates_for_buy,
            min_score=effective_min_score,
            max_price=slot_budget,
            excluded_tickers=cooldown_excluded_tickers,
            state=state,
            macro_info=macro_info,
        )
        market_top1 = all_market_ranked[0] if all_market_ranked else None

        in_rotation_time_window = (942 <= now_hm < 1500) or dry_run
        allow_rotation_effective = allow_1min_rotation or bool(
            market_top1 and market_top1.get("is_inverse_etf") and allow_inverse_etf_entry and (now_hm >= 942 or dry_run)
        )
        if (
            allow_rotation_effective
            and in_rotation_time_window
            and market_top1 is not None
            and market_top1["ticker"] not in active_tickers
            and market_top1["ticker"] not in cooldown_excluded_tickers
            and len(active_tickers) > 0
            and open_slots <= 0
        ):
            top1_tk = market_top1["ticker"]
            top1_nm = market_top1["name"]
            top1_sc = float(market_top1["total_score"])

            best_hold_to_sell = self.rotation_sub_agent.select_swap_target(
                holdings=holdings,
                just_sold_tickers=just_sold_tickers,
                positions_meta=positions_meta,
                last_buy_map=last_buy_map,
                cand_score_map=cand_score_map,
                analyzer=self.analyzer,
                top1_sc=top1_sc,
                winner_protect_pct=winner_protect_pct,
                min_hold_min=min_hold_min,
                rot_loss_limit=rot_loss_limit,
                min_score_gap=min_score_gap,
                now_ts=now_ts,
                tp1_pct=tp1_pct,
                full_uptrend_min_tp_pct=full_uptrend_min_tp_pct,
            )

            if best_hold_to_sell is not None:
                s_tk = best_hold_to_sell["ticker"]
                s_nm = best_hold_to_sell["name"]
                s_qty = int(best_hold_to_sell["qty"])
                s_cur_p = round(float(best_hold_to_sell["current_price"]), 2)
                s_pnl = float(best_hold_to_sell["profit_rate"])
                s_score = cand_score_map.get(s_tk, 80.0)

                swap_reason = (
                    f"[🔄Sub-Agent 6-2 · 무손실(+{s_pnl:+.2f}%) 1분 최고점 정밀교체] 1위 {top1_nm}({top1_sc:.1f}점) 포착! "
                    f"최소보유({min_hold_min:.0f}분+) 경과 후 수수료 포함 순수익 상태인 정체 종목 {s_nm}(수익률 {s_pnl:+.2f}% · {s_score:.1f}점, 점수격차 +{top1_sc - s_score:.1f}점) "
                    f"{s_qty}주를 손해 없이 익절 매도하고 1위 주도주로 교체합니다."
                )
                if dry_run:
                    meta_s = positions_meta.get(s_tk, {})
                    meta_s["sim_qty"] = 0
                    best_hold_to_sell["qty"] = 0
                    positions_meta.pop(s_tk, None)
                    deposit = round(float(deposit) + s_qty * s_cur_p * 0.999, 2)
                    active_tickers.discard(s_tk)
                    just_sold_tickers.add(s_tk)
                    cooldown_excluded_tickers.add(s_tk)
                    open_slots = max(0, max_positions - len(active_tickers))
                    need_fresh_rotation_scan = True
                    rotation_trigger_type = "무손실1분교체"
                    append_trade_log("SELL_1MIN_TOP1_SWAP", s_tk, s_nm, s_qty, s_cur_p, f"[모의시뮬] {swap_reason}", "SIM-SWAP")
                    actions_taken.append(f"{s_nm}({s_pnl:+.2f}%) {s_qty}주 무손실 교체매도(시뮬)")
                else:
                    try:
                        self.kis.cancel_open_orders_for_ticker(s_tk)
                        s_avg_p = float(best_hold_to_sell.get("avg_price", s_cur_p))
                        s_min_no_loss = self.rotation_sub_agent.get_no_loss_min_profit_pct(s_tk, s_nm)
                        s_breakeven_p = round_to_krx_tick(s_avg_p * (1.0 + s_min_no_loss / 100.0))
                        s_limit_p = max(round_to_krx_tick(s_cur_p), s_breakeven_p)
                        s_res = self.kis.place_order(ticker=s_tk, qty=s_qty, side="SELL", price=s_limit_p, order_type="00")
                        best_hold_to_sell["qty"] = 0
                        positions_meta.pop(s_tk, None)
                        active_tickers.discard(s_tk)
                        just_sold_tickers.add(s_tk)
                        cooldown_excluded_tickers.add(s_tk)
                        open_slots = max(0, max_positions - len(active_tickers))
                        need_fresh_rotation_scan = True
                        rotation_trigger_type = "무손실1분교체"
                        try:
                            time.sleep(0.35)
                            refreshed_bal = self.kis.get_balance()
                            d2_v = float(refreshed_bal.get("d2_deposit", 0.0))
                            ord_v = float(refreshed_bal.get("orderable_cash", 0.0))
                            deposit = ord_v if (d2_v > 0 and not refreshed_bal.get("has_margin_debt")) else 0.0
                        except Exception:
                            deposit = max(0.0, float(deposit))
                        append_trade_log("SELL_1MIN_TOP1_SWAP", s_tk, s_nm, s_qty, s_limit_p, swap_reason, s_res.get("order_no", "-"))
                        actions_taken.append(f"{s_nm}({s_pnl:+.2f}%) {s_qty}주 무손실 지정가(${s_limit_p:,.2f}) 교체매도(->1위 {top1_nm})")
                    except Exception as e:
                        append_trade_log("ERROR", s_tk, s_nm, s_qty, s_cur_p, f"1분 최고점 교체매도 실패: {e}", status="ERROR")

        if open_slots <= 0:
            ma = state.setdefault("multi_agent_status", {})
            ma["buy_agent"] = {
                "pipeline_rank": 6,
                "status": "FULL",
                "last_action_at": now_dt.strftime("%H:%M:%S"),
                "open_slots": 0,
                "sub_agents": sub_agents_info,
                "msg": f"포트폴리오 {len(active_tickers)}/{max_positions}종목 가동 중 (손절금지 보호 · 무손실 익절/교체 감시 · 1위 {market_top1['name'] if market_top1 else '-'})",
            }
            return {"deposit": deposit, "actions_taken": actions_taken, "active_tickers": active_tickers}

        # [핵심 방어 3] 미국 정규장 개장 직후 5분(EST 09:30~09:34) 시초가 변동성 구간에서는 초강세(86점+) 양봉 종목만 제한 진입
        if 930 <= now_hm < 935 and not dry_run:
            effective_min_score = max(effective_min_score, 86.0)
            require_bullish = True

        prioritized_candidates = select_donchian_priority_candidates(
            candidates=effective_candidates_for_buy,
            min_score=effective_min_score,
            max_price=slot_budget,
            excluded_tickers=active_tickers | cooldown_excluded_tickers,
            state=state,
            macro_info=macro_info,
        )
        overall_top1_ticker = prioritized_candidates[0]["ticker"] if prioritized_candidates else ""

        for cand in prioritized_candidates:
            if open_slots <= 0:
                break
            tk = cand["ticker"]
            name = cand["name"]
            if tk in active_tickers or tk in cooldown_excluded_tickers:
                continue

            is_overall_top1 = (tk == overall_top1_ticker)

            live_eval = self.analyzer.analyze_by_query(tk)
            if live_eval is not None:
                cand = live_eval

            price = round(float(cand["close"]), 2)
            score = float(cand["total_score"])

            if cand.get("is_etf") and not etf_allowed_now:
                append_trade_log(
                    "INFO",
                    tk,
                    name,
                    0,
                    price,
                    f"[🛡️장초반/미분석 구간 ETF 매수순위 제외] {inverse_guard_reason or '최소 1회 당일 장분석·종목시황 분석 완료 전까지 ETF 매수 제외'}",
                    status="SKIP_ETF_UNTIL_INTRADAY_ANALYSIS",
                )
                continue

            if cand.get("is_inverse_etf") and (not allow_inverse_etf_entry or (not dry_run and now_hm < 942)):
                append_trade_log(
                    "INFO",
                    tk,
                    name,
                    0,
                    price,
                    f"[🛡️장초반/비하락장 인버스 매수 제외] {inverse_guard_reason or '당일 장분석 결과 하락장이 아니므로 인버스 진입 차단'}",
                    status="SKIP_INVERSE_MORNING_GUARD",
                )
                continue

            if score < effective_min_score or price > slot_budget:
                continue

            intraday_high = float(cand.get("high", price))
            intraday_low = float(cand.get("low", price))
            intraday_open = float(cand.get("open", price))
            chg_rate = float(cand.get("change_rate", 0.0))

            candle_safety = self.candle_guard_sub_agent.check_entry_candle_safety(
                price=price,
                intraday_high=intraday_high,
                intraday_open=intraday_open,
                chg_rate=chg_rate,
                max_upper_wick_pct=max_upper_wick_pct,
                require_bullish=require_bullish,
                stage_num=stage_num,
                intraday_low=intraday_low,
                dupont_buy_pressure_pct=cand.get("dupont_buy_pressure_pct"),
                dupont_fakeout=bool(cand.get("dupont_fakeout_detected", False)),
                disparity_20=float(cand.get("disparity_20", 100.0)),
                pos_in_52w_pct=float(cand.get("pos_in_52w_pct", 40.0)),
                is_overextended_high=bool(cand.get("is_overextended_high", False)),
            )
            if not candle_safety["safe"]:
                append_trade_log(
                    "INFO",
                    tk,
                    name,
                    0,
                    price,
                    candle_safety["reason"],
                    status=candle_safety["skip_status"],
                )
                continue

            live_passed_20ma = bool(
                cand.get("above_ma20", False)
                or cand.get("donchian_20ma_passed", False)
                or cand.get("donchian_channel_breakout", False)
                or float(cand.get("disparity_20", 0.0)) >= 100.0
            )
            is_bottom_breakout = bool(cand.get("bottom_breakout_detected", False))
            is_scalp_signal = bool(cand.get("scalping_signal_detected", False))
            is_dupont_passed = bool(cand.get("dupont_standard_passed", False))
            if not live_passed_20ma and not is_bottom_breakout and not is_scalp_signal and not is_dupont_passed and not is_overall_top1:
                continue

            if cand.get("is_inverse_etf"):
                donchian_tag = f"🛡️하락장1X인버스ETF최우선(+{cand.get('etf_regime_bonus', 0):.0f}점)"
            elif is_dupont_passed:
                donchian_tag = (
                    f"🇫🇷⚡듀퐁스탠다드최우선1순위(중간선${float(cand.get('dupont_medium_line', price)):,.2f}돌파·"
                    f"매수압력{float(cand.get('dupont_buy_pressure_pct', 75.0)):.0f}%·+{cand.get('scalp_bonus', 0):.0f}점)"
                )
            elif cand.get("is_sector_etf") and float(cand.get("etf_regime_bonus", 0.0)) >= 5.0:
                donchian_tag = f"📈상승장주도섹터1XETF(+{cand.get('etf_regime_bonus', 0):.0f}점)"
            elif is_scalp_signal and is_bottom_breakout:
                donchian_tag = f"⚡초단타스캘핑(+{cand.get('scalp_bonus', 0):.0f}점)+🌋바닥대량거래(+{cand.get('bottom_bonus', 0):.0f}점)"
            elif is_scalp_signal:
                donchian_tag = f"⚡초단타 스캘핑 돌파(+{cand.get('scalp_bonus', 0):.0f}점)"
            elif is_bottom_breakout:
                donchian_tag = f"🌋바닥권 대량거래 폭발(+{cand.get('bottom_bonus', 0):.0f}점)"
            elif live_passed_20ma:
                if cand.get("donchian_channel_breakout"):
                    donchian_tag = "🐢돈치안 20일채널 신고가 돌파"
                elif cand.get("ma20_fresh_cross"):
                    donchian_tag = "🐢돈치안 20일선 골든크로스"
                else:
                    donchian_tag = "🐢돈치안 20일선 상향돌파"
            else:
                donchian_tag = "🏆스윙점수 전체 1위 예외매수"

            if cand.get("is_global_priority_sector"):
                donchian_tag += f"·🌍글로벌최선호[{cand.get('sector', '')}]"
            elif float(cand.get("news_trend_bonus", 0.0)) >= 3.0:
                donchian_tag += f"·🔥호재트렌드(+{cand.get('news_trend_bonus', 0):.1f}점)"

            sector_info, buy_debate = self.debate_sub_agent.verify_buy_candidate(
                tk=tk,
                name=name,
                cand=cand,
                macro_info=macro_info,
            )
            debate_logs.insert(0, {
                "timestamp": now_str,
                **buy_debate,
            })

            if not buy_debate["approved"]:
                append_trade_log(
                    "INFO",
                    tk,
                    name,
                    0,
                    price,
                    f"[Sub-Agent 6-3 · AI 3라운드 토론 기각] {buy_debate['verdict_summary']} (섹터: {sector_info.get('sector')})",
                    status="REJECTED_BY_DEBATE",
                )
                continue

            debate_tag = f"🗣️3차토론승인({buy_debate['bull_total_score']}:{buy_debate['bear_total_score']})"

            no_margin_amt = None
            no_margin_qty = None
            if not dry_run and self.kis.is_configured and self.kis.cano:
                psbl_info = self.kis.get_no_margin_orderable_info(ticker=tk, price=price, order_type="00")
                no_margin_amt = float(psbl_info.get("safe_no_margin_cash", psbl_info.get("nrcvb_buy_amt", 0.0)))
                no_margin_qty = int(psbl_info.get("nrcvb_buy_qty", 0))
                if no_margin_amt > 0:
                    deposit = min(float(deposit), no_margin_amt)
                if no_margin_qty <= 0 or (no_margin_amt > 0 and no_margin_amt < price):
                    append_trade_log(
                        "INFO",
                        tk,
                        name,
                        0,
                        price,
                        f"[🚫미수(Margin) 원천 차단] 미수없는 현금 매수가능수량({no_margin_qty}주) / 매수가능금액(${no_margin_amt:,.2f}) 부족으로 미수 주문을 원천 차단합니다.",
                        status="SKIP_NO_MARGIN_GUARD",
                    )
                    break

            if not dry_run and deposit < price:
                append_trade_log(
                    "INFO",
                    tk,
                    name,
                    0,
                    price,
                    f"[🎯매수전담AI 대기] 1순위({name} {score}점) 포착되었으나 미수 제외 실제 가용 예수금(${deposit:,.2f})이 1주 가격(${price:,.2f})보다 부족합니다.",
                    status="WAITING_DEPOSIT",
                )
                break

            existing_h_amt = sum(
                float(h.get("eval_amount", 0.0)) or (int(h.get("qty", 0)) * float(h.get("current_price", 0.0)))
                for h in holdings
                if str(h.get("ticker", "")).strip() == tk and int(h.get("qty", 0)) > 0
            )

            buy_qty, buy_budget = self.sizing_sub_agent.compute_order_qty(
                deposit=deposit,
                open_slots=open_slots,
                slot_budget=slot_budget,
                price=price,
                dry_run=dry_run,
                existing_holding_amt=existing_h_amt,
                no_margin_max_amt=no_margin_amt,
                no_margin_max_qty=no_margin_qty,
            )
            if buy_qty < 1:
                continue

            if not dry_run:
                sup_agent = SupremePrincipleAgent(kis_client=self.kis)
                cand_etf_meta = classify_krx_etf(tk, name)
                cand_sector = str(cand.get("sector") or infer_stock_sector(name, tk))
                is_bear_mkt = bool(
                    macro_info.get("is_extreme_bear_market")
                    or int(stage_num) == 1
                    or kospi_chg <= -1.80
                    or kosdaq_chg <= -2.20
                )
                today_lead_secs = list(
                    macro_info.get("today_leading_sectors")
                    or state.get("today_leading_sectors")
                    or []
                )
                sup_chk = sup_agent.validate_and_override_order(
                    side="BUY",
                    ticker=tk,
                    qty=buy_qty,
                    price=price,
                    order_type="00",
                    bal_snapshot=state.get("last_kis_balance_snapshot"),
                    context={
                        "holdings": holdings,
                        "settled_net_asset": total_budget,
                        "initial_principal": init_principal,
                        "stock_name": name,
                        "sector": cand_sector,
                        "is_inverse_etf": bool(cand.get("is_inverse_etf") or cand_etf_meta.get("is_inverse")),
                        "is_bear_market": is_bear_mkt,
                        "is_extreme_bear_market": is_bear_mkt,
                        "today_leading_sectors": today_lead_secs,
                        "intraday_chg_pct": float(cand.get("change_rate", cand.get("intraday_chg_pct", 0.0)) or 0.0),
                        "is_bullish_candle": bool(price >= intraday_open),
                        "above_ma20": bool(live_passed_20ma),
                        "dupont_buy_pressure_pct": float(cand.get("dupont_buy_pressure_pct", 60.0) or 60.0),
                    },
                )
                if not sup_chk.get("allowed", False):
                    append_trade_log(
                        "INFO",
                        tk,
                        name,
                        0,
                        price,
                        sup_chk.get("veto_reason", "[👑0순위 대원칙 에이전트 VETO] 대원칙 위배로 매수 기각"),
                        status="VETO_BY_SUPREME_PRINCIPLE",
                    )
                    continue
                buy_qty = int(sup_chk.get("approved_qty", buy_qty))
                if buy_qty < 1:
                    continue

            reason_summary = " / ".join(cand.get("reasons", [])[:2])
            if need_fresh_rotation_scan:
                entry_prefix = f"[🎯매수전담AI · 🔄{rotation_trigger_type or '매도'} 직후 1위 교체매수 · {donchian_tag} · {debate_tag}]"
            else:
                entry_prefix = f"[🎯매수전담AI · {donchian_tag} · {debate_tag}]"
            entry_reason = f"{entry_prefix} 종합 {score}점 (섹터:{sector_info.get('sector')} · RS {cand.get('rs_rating')}) | {reason_summary}"

            if dry_run:
                positions_meta[tk] = {
                    "name": name,
                    "entry_price": price,
                    "last_price": price,
                    "highest_price": price,
                    "support_price": round_to_krx_tick(price * (1.0 + stop_loss_pct / 100.0)),
                    "target_1": round_to_krx_tick(price * (1.0 + tp1_pct / 100.0)),
                    "target_2": round_to_krx_tick(price * (1.0 + tp2_pct / 100.0)),
                    "breakeven_locked": False,
                    "tp1_done": False,
                    "sim_qty": buy_qty,
                    "entry_ts": time.time(),
                }
                deposit = round(float(deposit) - buy_qty * price, 2)
                open_slots -= 1
                active_tickers.add(tk)
                append_trade_log("BUY", tk, name, buy_qty, price, f"[모의시뮬 · {regime_short}] {entry_reason}", "SIM-BUY")
                actions_taken.append(f"{name}({tk}) {buy_qty}주 신규 매수(시뮬)")
            else:
                try:
                    res = self.kis.place_order(ticker=tk, qty=buy_qty, side="BUY", price=price, order_type="00")
                    positions_meta[tk] = {
                        "name": name,
                        "entry_price": price,
                        "last_price": price,
                        "highest_price": price,
                        "support_price": round_to_krx_tick(price * (1.0 + stop_loss_pct / 100.0)),
                        "target_1": round_to_krx_tick(price * (1.0 + tp1_pct / 100.0)),
                        "target_2": round_to_krx_tick(price * (1.0 + tp2_pct / 100.0)),
                        "breakeven_locked": False,
                        "tp1_done": False,
                        "sim_qty": buy_qty,
                        "entry_ts": time.time(),
                    }
                    deposit = round(max(0.0, float(deposit) - buy_qty * price * 1.001), 2)
                    open_slots -= 1
                    active_tickers.add(tk)
                    append_trade_log("BUY", tk, name, buy_qty, price, f"[{regime_short}] {entry_reason}", res.get("order_no", "-"))
                    actions_taken.append(f"{name}({tk}) {buy_qty}주 지정가(${price:,.2f}) 매수 완료")
                except Exception as e:
                    append_trade_log("ERROR", tk, name, buy_qty, price, f"매수 주문 실패: {e}", status="ERROR")

                if tk in active_tickers and not self.kis.is_paper:
                    try:
                        tp_limit_price = round_to_krx_tick(price * (1.0 + tp2_pct / 100.0))
                        tp_res = self.kis.place_order(
                            ticker=tk,
                            qty=buy_qty,
                            side="SELL",
                            price=tp_limit_price,
                            order_type="00",
                        )
                        append_trade_log(
                            "INFO",
                            tk,
                            name,
                            buy_qty,
                            tp_limit_price,
                            f"[🎯 {regime_short} 맞춤 +{tp2_pct:.1f}% 지정가 자동익절 그물망 설치] 매수 직후 ${tp_limit_price:,.2f}(+{tp2_pct:.1f}%)에 지정가 익절 주문을 미국 거래소에 선등록 완료!",
                            tp_res.get("order_no", "-"),
                        )
                    except Exception:
                        pass

        ma = state.setdefault("multi_agent_status", {})
        ma["buy_agent"] = {
            "pipeline_rank": 6,
            "status": "EXECUTED" if actions_taken else "STANDBY",
            "last_action_at": now_dt.strftime("%H:%M:%S"),
            "open_slots": open_slots,
            "max_positions": max_positions,
            "tier_label": tier_label,
            "sub_agents": sub_agents_info,
            "msg": (
                f"[{regime_short} · {tier_label}] 교체매수 및 무손실 매도 집행 완료: {', '.join(actions_taken)}"
                if actions_taken
                else f"[{regime_short} · 커트 {effective_min_score:.0f}점+ / 손절금지 보호 · 무손실(+0.25%↑) 당일청산·교체 감시] {tier_label} 보유 {len(active_tickers)}/{max_positions}종목"
            ),
        }
        return {"deposit": deposit, "actions_taken": actions_taken, "active_tickers": active_tickers}


SmartBuyAndSellRotationAgent = SmartBuyRotationAgent


# =====================================================================
# [7순위 본부 에이전트 & 산하 3대 서브 에이전트]
# 📊 AccountPerformanceAuditAgent: 계좌수익률 · 일별 수익실현율 · 기간별 매매거래 로그 정산·감사 본부 AI
# =====================================================================
ACTION_KR_LABELS = {
    "BUY": "🟢 신규매수",
    "BUY_ROTATION": "🟢 교체매수",
    "KIS_REAL_BUY": "🟢 실계좌매수",
    "SELL_TAKE_PROFIT": "🔴 2차전량익절",
    "SELL_TP1_HALF": "🟠 1차50%익절",
    "SELL_TP2_LIMIT_NET": "🎯 지정가자동익절",
    "SELL_BREAKEVEN_STOP": "🛡️ 본전잠금청산",
    "SELL_TRAILING_STOP": "📉 고점래칫익절",
    "SELL_STOP_LOSS": "⚡ 칼손절매도",
    "SELL_DUPONT_STOP_LOSS": "🇫🇷⚡ 듀퐁손절(찬반가결)",
    "SELL_STOP_ROTATE": "⚡ 손절교체매도",
    "SELL_EOD_CLEAR": "🌇 당일수익청산",
    "SELL_SCALP_NO_OVERNIGHT": "🌇 스캘핑당일청산",
    "SELL_NO_LOSS_RECOVERY": "🛡️ 무손실본전·수익탈출",
    "SELL_1MIN_TOP1_SWAP": "🔄 무손실1분교체매도",
    "SELL_DEBATE_EXIT": "⚖️ 3차토론매도",
    "KIS_REAL_SELL": "🔵 실계좌매도",
    "LIMIT_TP2_NET_SET": "🕸️ 익절그물망설치",
    "INFO": "ℹ️ 시스템/가드",
    "ERROR": "⚠️ 오류/경고",
}


class LiveAccountReturnSubAgent:
    """
    [Sub-Agent 7-1] 💰 실시간 계좌수익률 · 평가손익 · 실현손익 · 총자산(예수금+종목평가합산) 통합 산출 서브 에이전트
    - 상위 에이전트: AccountPerformanceAuditAgent (7순위 계좌수익·일별실현·로그 감사 본부 AI)
    - KIS 실계좌(또는 시뮬레이션 원장)의 현재 보유종목 매입원금·평가금액·미실현 평가손익률과
      기초 시작원금(50만원) 대비 당일/누적 확정 실현손익을 결합하여 '현재 계좌 총수익률(%)' 및
      '예수금 + 종목별 평가금액 합산 총자산 명세 테이블'을 정밀 산출합니다.
    """

    def evaluate_live_account_return(
        self,
        kis: KISClient,
        state: dict,
        bal_override: dict | None = None,
        daily_pnl_summary: dict | None = None,
    ) -> dict:
        dry_run = bool(state.get("dry_run", False))
        raw_init = float(state.get("initial_principal", 1000.0) or 1000.0)
        if raw_init > 50_000:
            raw_init = round(raw_init / 1380.0, 2)
        initial_principal = max(100.0, raw_init)

        raw_fb = float(state.get("total_budget", initial_principal) or initial_principal)
        if raw_fb > 50_000:
            raw_fb = round(raw_fb / 1380.0, 2)
        fallback_budget = max(100.0, raw_fb)

        deposit = fallback_budget
        d0_deposit = fallback_budget
        d2_deposit = fallback_budget
        total_equity = fallback_budget
        holdings_eval_amt = 0.0
        holdings_purchase_amt = 0.0
        unrealized_pnl_amt = 0.0
        holdings_list: list[dict] = []
        real_balance_loaded = False

        effective_bal: dict | None = None
        snap_bal = state.get("last_kis_balance_snapshot") if isinstance(state.get("last_kis_balance_snapshot"), dict) else {}
        if not snap_bal and os.path.exists(AGENT_STATE_FILE):
            try:
                with open(AGENT_STATE_FILE, "r", encoding="utf-8") as _sf:
                    _disk_st = json.load(_sf)
                if isinstance(_disk_st.get("last_kis_balance_snapshot"), dict):
                    snap_bal = _disk_st["last_kis_balance_snapshot"]
            except Exception:
                pass
        if bal_override and bal_override.get("configured") and (bal_override.get("total_eval") is not None or bal_override.get("holdings") is not None) and not dry_run:
            effective_bal = dict(bal_override)
        elif kis and kis.is_configured and kis.cano and not dry_run:
            try:
                raw_b = kis.get_balance()
                now_snap_dt = datetime.now(KST)
                effective_bal = {
                    "configured": True,
                    "snapshot_date": now_snap_dt.strftime("%Y-%m-%d"),
                    "updated_at": now_snap_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "deposit": round(float(raw_b.get("deposit", 0.0)), 2),
                    "orderable_cash": round(float(raw_b.get("orderable_cash", 0.0)), 2),
                    "has_margin_debt": bool(raw_b.get("has_margin_debt", False)),
                    "d0_deposit": round(float(raw_b.get("d0_deposit", raw_b.get("deposit", 0.0))), 2),
                    "d2_deposit": round(float(raw_b.get("d2_deposit", 0.0)), 2),
                    "holdings_eval_amount": round(float(raw_b.get("holdings_eval_amount", 0.0)), 2),
                    "ctrp_stock_eval_amount": round(float(raw_b.get("ctrp_stock_eval_amount", 0.0)), 2),
                    "ctrp_stock_purchase_amount": round(float(raw_b.get("ctrp_stock_purchase_amount", 0.0)), 2),
                    "ctrp_stock_profit_loss": round(float(raw_b.get("ctrp_stock_profit_loss", 0.0)), 2),
                    "total_purchase_amount": round(float(raw_b.get("total_purchase_amount", 0.0)), 2),
                    "total_eval": round(float(raw_b.get("total_eval_amount", fallback_budget)), 2),
                    "settled_net_asset": round(float(raw_b.get("settled_net_asset", 0.0)), 2),
                    "total_profit_loss": round(float(raw_b.get("total_profit_loss", 0.0)), 2),
                    "total_profit_rate": float(raw_b.get("total_profit_rate", 0.0)),
                    "fx_rate": float(raw_b.get("fx_rate", 1380.0)),
                    "holdings": raw_b.get("holdings", []),
                }
                state["last_kis_balance_snapshot"] = effective_bal
                try:
                    save_agent_state(state)
                except Exception:
                    pass
            except Exception:
                effective_bal = None

        if not effective_bal and snap_bal and not dry_run:
            if snap_bal.get("total_eval") is not None or snap_bal.get("holdings") is not None:
                effective_bal = dict(snap_bal)

        ctrp_stock_eval_amt = 0.0
        settled_net_asset = 0.0
        orderable_cash = 0.0

        if effective_bal and not dry_run:
            real_balance_loaded = True
            raw_holds = effective_bal.get("holdings") or []
            for h in raw_holds:
                q = int(h.get("qty", 0))
                if q <= 0:
                    continue
                avg_p = round(float(h.get("avg_price", 0.0)), 2)
                cur_p = round(float(h.get("current_price", 0.0)), 2)
                p_amt = round(avg_p * q, 2)
                e_amt = round(float(h.get("eval_amount", 0.0)) or (cur_p * q), 2)
                pnl_a = round(float(h.get("profit_loss", e_amt - p_amt)), 2)
                pnl_r = float(h.get("profit_rate", round(((cur_p - avg_p) / avg_p * 100.0), 2) if avg_p > 0 else 0.0))
                holdings_purchase_amt = round(holdings_purchase_amt + p_amt, 2)
                holdings_eval_amt = round(holdings_eval_amt + e_amt, 2)
                unrealized_pnl_amt = round(unrealized_pnl_amt + pnl_a, 2)
                holdings_list.append({
                    "ticker": h.get("ticker", ""),
                    "name": h.get("name", ""),
                    "qty": q,
                    "avg_price": avg_p,
                    "current_price": cur_p,
                    "purchase_amt": p_amt,
                    "eval_amt": e_amt,
                    "unrealized_pnl_amt": pnl_a,
                    "unrealized_return_pct": round(pnl_r, 2),
                })

            d0_val = effective_bal.get("d0_deposit")
            dep_val = effective_bal.get("deposit")
            d0_deposit = round(float(d0_val) if (d0_val is not None and float(d0_val) > 0) else float(dep_val or 0.0), 2)
            deposit = d0_deposit
            orderable_cash = round(float(effective_bal.get("orderable_cash") or 0.0), 2)
            d2_val = effective_bal.get("d2_deposit")
            d2_deposit = round(float(d2_val) if d2_val is not None else d0_deposit, 2)

            raw_tot_eval = round(float(effective_bal.get("total_eval") or 0.0), 2)
            ctrp_stock_eval_amt = round(float(effective_bal.get("ctrp_stock_eval_amount") or 0.0), 2)
            settled_net_asset = round(float(effective_bal.get("settled_net_asset") or raw_tot_eval), 2)
            if ctrp_stock_eval_amt > 0 and d0_deposit > 0:
                total_equity = round(ctrp_stock_eval_amt + d0_deposit, 2)
            elif raw_tot_eval > 0:
                total_equity = raw_tot_eval
                if ctrp_stock_eval_amt <= 0 and total_equity > d0_deposit:
                    ctrp_stock_eval_amt = round(total_equity - d0_deposit, 2)
            else:
                total_equity = round(d0_deposit + holdings_eval_amt, 2)
                ctrp_stock_eval_amt = holdings_eval_amt
        else:
            positions_meta = state.get("positions_meta", {})
            for tk, meta in positions_meta.items():
                q = int(meta.get("sim_qty", 0))
                if q <= 0:
                    continue
                avg_p = round(float(meta.get("entry_price", 0.0)), 2)
                cur_p = round(float(meta.get("last_price", avg_p)), 2)
                p_amt = round(avg_p * q, 2)
                e_amt = round(cur_p * q, 2)
                pnl_a = round(e_amt - p_amt, 2)
                pnl_r = round(((cur_p - avg_p) / avg_p) * 100.0, 2) if avg_p > 0 else 0.0
                holdings_purchase_amt = round(holdings_purchase_amt + p_amt, 2)
                holdings_eval_amt = round(holdings_eval_amt + e_amt, 2)
                unrealized_pnl_amt = round(unrealized_pnl_amt + pnl_a, 2)
                holdings_list.append({
                    "ticker": tk,
                    "name": meta.get("name", tk),
                    "qty": q,
                    "avg_price": avg_p,
                    "current_price": cur_p,
                    "purchase_amt": p_amt,
                    "eval_amt": e_amt,
                    "unrealized_pnl_amt": pnl_a,
                    "unrealized_return_pct": pnl_r,
                })
            deposit = round(max(0.0, fallback_budget - holdings_purchase_amt), 2)
            d0_deposit = deposit
            d2_deposit = deposit
            ctrp_stock_eval_amt = holdings_eval_amt
            total_equity = round(deposit + holdings_eval_amt, 2)

        unrealized_return_pct = (
            round((unrealized_pnl_amt / holdings_purchase_amt) * 100.0, 2)
            if holdings_purchase_amt > 0
            else 0.0
        )

        dp_sum = daily_pnl_summary or {}
        today_realized_pnl_amt = round(float(dp_sum.get("today_realized_pnl_amt", 0.0)), 2)
        today_realized_return_pct = float(dp_sum.get("today_realized_return_pct", 0.0))
        cum_realized_pnl_amt = round(float(dp_sum.get("cum_realized_pnl_amt", 0.0)), 2)
        period_win_rate_pct = float(dp_sum.get("win_rate_pct", 0.0))

        estimated_principal = initial_principal
        if real_balance_loaded and total_equity > 0:
            total_account_pnl_amt = round(total_equity - initial_principal, 2)
            settled_realized_pnl_amt = round(total_account_pnl_amt - unrealized_pnl_amt, 2)
        else:
            total_account_pnl_amt = round(cum_realized_pnl_amt + unrealized_pnl_amt, 2)
            settled_realized_pnl_amt = cum_realized_pnl_amt

        total_account_return_pct = round((total_account_pnl_amt / max(1.0, estimated_principal)) * 100.0, 2)
        settled_realized_return_pct = round((settled_realized_pnl_amt / max(1.0, estimated_principal)) * 100.0, 2)
        cum_realized_account_return_pct = round((cum_realized_pnl_amt / max(1.0, estimated_principal)) * 100.0, 2)
        current_open_account_return_pct = round((unrealized_pnl_amt / max(1.0, estimated_principal)) * 100.0, 2)

        for h in holdings_list:
            h["weight_pct"] = round((h["eval_amt"] / max(0.01, total_equity)) * 100.0, 1)

        asset_summary_rows: list[dict] = []
        total_qty_sum = 0
        for idx, h in enumerate(holdings_list, start=1):
            total_qty_sum += int(h["qty"])
            asset_summary_rows.append({
                "구분": f"📈 보유종목 #{idx}",
                "항목 / 종목명(코드)": f"{h['name']} ({h['ticker']})",
                "보유수량": f"{h['qty']:,}주",
                "매입단가": f"${h['avg_price']:,.2f}",
                "현재가": f"${h['current_price']:,.2f}",
                "매입원금(기준금액)": f"${h['purchase_amt']:,.2f}",
                "평가·합산금액(USD)": f"${h['eval_amt']:,.2f}",
                "손익금액(USD)": f"${h['unrealized_pnl_amt']:+,.2f}",
                "수익률(%)": f"{h['unrealized_return_pct']:+.2f}%",
                "총자산비중": f"{h['weight_pct']:.1f}%",
            })

        asset_summary_rows.append({
            "구분": "📊 [소계 1] 종목별 평가합계",
            "항목 / 종목명(코드)": f"보유 미국주식 {len(holdings_list)}종목 체결기준 평가금액 합산",
            "보유수량": f"총 {total_qty_sum:,}주",
            "매입단가": "-",
            "현재가": "-",
            "매입원금(기준금액)": f"${holdings_purchase_amt:,.2f}",
            "평가·합산금액(USD)": f"${holdings_eval_amt:,.2f}",
            "손익금액(USD)": f"${unrealized_pnl_amt:+,.2f}",
            "수익률(%)": f"{unrealized_return_pct:+.2f}%",
            "총자산비중": f"{round((holdings_eval_amt / max(0.01, total_equity)) * 100.0, 1):.1f}%",
        })

        stock_for_total = round(total_equity - d0_deposit, 2)
        settlement_diff = round(stock_for_total - holdings_eval_amt, 2)
        if abs(settlement_diff) >= 0.05:
            asset_summary_rows.append({
                "구분": "⚖️ [소계 2] 한투 해외주식 정산액",
                "항목 / 종목명(코드)": f"한투 해외주식 체결기준잔고(CTRP6504R) 주식평가액 (정산조정 ${settlement_diff:+,.2f} 반영)",
                "보유수량": f"{len(holdings_list)}종목 정산",
                "매입단가": "-",
                "현재가": "-",
                "매입원금(기준금액)": f"${float((effective_bal or {}).get('ctrp_stock_purchase_amount') or holdings_purchase_amt):,.2f}",
                "평가·합산금액(USD)": f"${stock_for_total:,.2f}",
                "손익금액(USD)": f"${settled_realized_pnl_amt:+,.2f} (정산반영)",
                "수익률(%)": f"{settled_realized_return_pct:+.2f}% (원금비)",
                "총자산비중": f"{round((stock_for_total / max(0.01, total_equity)) * 100.0, 1):.1f}%",
            })

        asset_summary_rows.append({
            "구분": "💵 [예수금] 한국투자증권 USD 예수금",
            "항목 / 종목명(코드)": f"한국투자증권 해외주식 외화/통합증거금 예수금 (실예수금 ${d0_deposit:,.2f})",
            "보유수량": "USD 예수금",
            "매입단가": "-",
            "현재가": "-",
            "매입원금(기준금액)": f"예수금 ${d0_deposit:,.2f}",
            "평가·합산금액(USD)": f"+${d0_deposit:,.2f}",
            "손익금액(USD)": "현금보유",
            "수익률(%)": "0.00%",
            "총자산비중": f"{round((d0_deposit / max(0.01, total_equity)) * 100.0, 1):.1f}%",
        })

        asset_summary_rows.append({
            "구분": "🏛️ [총계] 현재 계좌 총자산금액",
            "항목 / 종목명(코드)": f"USD 예수금(${d0_deposit:,.2f}) + 미국주식 평가(${stock_for_total:,.2f}) = 총자산 ${total_equity:,.2f}",
            "보유수량": f"{len(holdings_list)}종목 + 예수금",
            "매입단가": "시작원금",
            "현재가": f"${estimated_principal:,.2f}",
            "매입원금(기준금액)": f"시작원금 ${estimated_principal:,.2f}",
            "평가·합산금액(USD)": f"${total_equity:,.2f}",
            "손익금액(USD)": f"${total_account_pnl_amt:+,.2f}",
            "수익률(%)": f"{total_account_return_pct:+.2f}%",
            "총자산비중": "100.0%",
        })

        return {
            "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "real_balance_loaded": real_balance_loaded,
            "total_equity": total_equity,
            "settled_net_asset": settled_net_asset,
            "estimated_principal": estimated_principal,
            "initial_principal": initial_principal,
            "deposit": d0_deposit,
            "orderable_cash": orderable_cash,
            "d0_deposit": d0_deposit,
            "d2_deposit": d2_deposit,
            "effective_deposit_for_total": d0_deposit,
            "ctrp_stock_eval_amt": stock_for_total,
            "holdings_count": len(holdings_list),
            "holdings_purchase_amt": holdings_purchase_amt,
            "holdings_eval_amt": holdings_eval_amt,
            "unrealized_pnl_amt": unrealized_pnl_amt,
            "unrealized_return_pct": unrealized_return_pct,
            "current_open_account_return_pct": current_open_account_return_pct,
            "today_realized_pnl_amt": today_realized_pnl_amt,
            "today_realized_return_pct": today_realized_return_pct,
            "settled_realized_pnl_amt": settled_realized_pnl_amt,
            "settled_realized_return_pct": settled_realized_return_pct,
            "cum_realized_pnl_amt": cum_realized_pnl_amt,
            "cum_realized_account_return_pct": cum_realized_account_return_pct,
            "total_account_pnl_amt": total_account_pnl_amt,
            "total_account_return_pct": total_account_return_pct,
            "period_win_rate_pct": period_win_rate_pct,
            "holdings_breakdown": holdings_list,
            "asset_summary_rows": asset_summary_rows,
        }


class DailyRealizedPnlSubAgent:
    """
    [Sub-Agent 7-2] 📅 일별 수익실현율 · 일별 실현손익 · 승률 원장 서브 에이전트
    - 상위 에이전트: AccountPerformanceAuditAgent (7순위 계좌수익·일별실현·로그 감사 본부 AI)
    - 지정된 기간(start_date ~ end_date) 동안의 일자별 매수금액·매도금액·확정 실현손익(원)·일별 수익실현율(%)·승률(%)을
      KIS 실계좌 기간손익 API(TTTC8708R) + 체결원장(TTTC8001R) + 로컬 영구원장(trade_logs.json / daily_performance_ledger.json)에서
      통합 산출합니다.
    """

    def _load_saved_daily_ledger(self) -> dict[str, dict]:
        if not os.path.exists(DAILY_LEDGER_FILE):
            return {}
        try:
            with open(DAILY_LEDGER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_daily_ledger(self, ledger_map: dict[str, dict]) -> None:
        try:
            with open(DAILY_LEDGER_FILE, "w", encoding="utf-8") as f:
                json.dump(ledger_map, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def query_daily_realized_pnl(
        self,
        kis: KISClient,
        start_date: str,
        end_date: str,
        all_logs: list[dict] | None = None,
        base_capital: float = 1000.0,
        fetch_kis_live: bool = True,
        current_total_equity: float | None = None,
    ) -> dict:
        s_dt = start_date.replace("-", "").strip()
        e_dt = end_date.replace("-", "").strip()
        fmt_s = f"{s_dt[:4]}-{s_dt[4:6]}-{s_dt[6:8]}" if len(s_dt) == 8 else start_date
        fmt_e = f"{e_dt[:4]}-{e_dt[4:6]}-{e_dt[6:8]}" if len(e_dt) == 8 else end_date
        today_fmt = datetime.now(KST).strftime("%Y-%m-%d")

        logs = all_logs if all_logs is not None else load_trade_logs(limit=0)
        saved_ledger = self._load_saved_daily_ledger()
        by_date: dict[str, dict] = {}

        def _ensure_day(d_str: str) -> dict:
            if d_str not in by_date:
                by_date[d_str] = {
                    "date": d_str,
                    "buy_count": 0,
                    "buy_amount": 0.0,
                    "sell_count": 0,
                    "win_count": 0,
                    "loss_count": 0,
                    "sell_amount": 0.0,
                    "sell_principal": 0.0,
                    "realized_pnl_amt": 0.0,
                    "fee_and_tax": 0.0,
                    "realized_return_pct": 0.0,
                    "account_return_impact_pct": 0.0,
                    "win_rate_pct": 0.0,
                    "source": "LOCAL_LOG",
                    "seen_order_keys": set(),
                }
            return by_date[d_str]

        buy_price_tracker: dict[str, float] = {}
        for lg in reversed(logs):
            status = str(lg.get("status", "SUCCESS")).upper()
            if status.startswith("SKIP") or status == "ERROR":
                continue
            action = str(lg.get("action", "")).upper()
            if action in ("INFO", "ERROR", "LIMIT_TP2_NET_SET"):
                continue
            ts = str(lg.get("timestamp", ""))
            d_str = str(lg.get("date") or (ts[:10] if len(ts) >= 10 else ""))
            if not d_str or len(d_str) != 10:
                continue

            tk = str(lg.get("ticker", "")).strip()
            qty = int(lg.get("qty", 0) or 0)
            price = round(float(lg.get("price", 0.0) or 0.0), 2)
            amt = round(float(lg.get("amount", 0.0) or (qty * price)), 2)
            if qty <= 0 or price <= 0:
                continue

            odno = str(lg.get("order_no", "-")).strip()
            dedup_key = f"{odno}_{action}_{tk}_{qty}" if odno not in ("-", "", "SIM") else f"{ts}_{action}_{tk}_{qty}"

            if action.startswith("BUY") or "BUY" in action:
                buy_price_tracker[tk] = float(price)
                if fmt_s <= d_str <= fmt_e:
                    day_rec = _ensure_day(d_str)
                    if dedup_key not in day_rec["seen_order_keys"]:
                        day_rec["seen_order_keys"].add(dedup_key)
                        day_rec["buy_count"] += 1
                        day_rec["buy_amount"] = round(float(day_rec["buy_amount"]) + amt, 2)
            elif action.startswith("SELL") or "SELL" in action:
                pnl_pct, pnl_amt = _extract_pnl_from_log_entry(lg)
                if pnl_pct == 0.0 and pnl_amt == 0.0 and tk in buy_price_tracker and buy_price_tracker[tk] > 0:
                    ref_p = buy_price_tracker[tk]
                    pnl_pct = round(((price * 0.999 - ref_p) / ref_p) * 100.0, 2)
                    pnl_amt = round(amt * 0.999 - (qty * ref_p), 2)

                if fmt_s <= d_str <= fmt_e:
                    day_rec = _ensure_day(d_str)
                    if dedup_key not in day_rec["seen_order_keys"]:
                        day_rec["seen_order_keys"].add(dedup_key)
                        day_rec["sell_count"] += 1
                        day_rec["sell_amount"] = round(float(day_rec["sell_amount"]) + amt, 2)
                        day_rec["realized_pnl_amt"] = round(float(day_rec["realized_pnl_amt"]) + pnl_amt, 2)
                        principal_est = max(0.01, round(amt - pnl_amt, 2))
                        day_rec["sell_principal"] = round(float(day_rec["sell_principal"]) + principal_est, 2)
                        if pnl_amt > 0 or pnl_pct > 0:
                            day_rec["win_count"] += 1
                        elif pnl_amt < 0 or pnl_pct < 0:
                            day_rec["loss_count"] += 1

        for d_str, s_item in saved_ledger.items():
            if not (fmt_s <= d_str <= fmt_e):
                continue
            if d_str not in by_date:
                by_date[d_str] = dict(s_item)
                by_date[d_str]["seen_order_keys"] = set()
            elif s_item.get("source") in ("KIS_TTTC8708R", "KIS_TTTS3039R"):
                day_rec = by_date[d_str]
                day_rec["buy_amount"] = round(float(s_item.get("buy_amount", day_rec["buy_amount"])), 2)
                day_rec["sell_amount"] = round(float(s_item.get("sell_amount", day_rec["sell_amount"])), 2)
                day_rec["realized_pnl_amt"] = round(float(s_item.get("realized_pnl_amt", day_rec["realized_pnl_amt"])), 2)
                day_rec["raw_turnover_pnl_amt"] = round(float(s_item.get("raw_turnover_pnl_amt", day_rec["realized_pnl_amt"])), 2)
                day_rec["fee_and_tax"] = round(float(s_item.get("fee_and_tax", day_rec.get("fee_and_tax", 0.0))), 2)
                day_rec["sell_principal"] = max(0.01, round(float(day_rec["sell_amount"]) - float(day_rec["realized_pnl_amt"]), 2)) if float(day_rec["sell_amount"]) > 0 else 0.0
                day_rec["source"] = s_item.get("source", "KIS_TTTS3039R")
                if day_rec["buy_count"] == 0 and s_item.get("buy_count", 0) > 0:
                    day_rec["buy_count"] = int(s_item["buy_count"])
                if day_rec["sell_count"] == 0 and s_item.get("sell_count", 0) > 0:
                    day_rec["sell_count"] = int(s_item["sell_count"])
                    day_rec["win_count"] = int(s_item.get("win_count", 0))
                    day_rec["loss_count"] = int(s_item.get("loss_count", 0))

        if fetch_kis_live and kis and kis.is_configured and kis.cano and not kis.is_paper:
            try:
                kis_period = kis.get_period_daily_realized_pnl(s_dt, e_dt)
                for kr in kis_period.get("daily_rows", []):
                    d_str = kr.get("date", "")
                    if not (fmt_s <= d_str <= fmt_e):
                        continue
                    day_rec = _ensure_day(d_str)
                    if float(kr.get("sell_amount", 0)) > 0 or float(kr.get("buy_amount", 0)) > 0 or float(kr.get("realized_pnl_amt", 0)) != 0:
                        day_rec["buy_amount"] = round(float(kr["buy_amount"]), 2)
                        day_rec["sell_amount"] = round(float(kr["sell_amount"]), 2)
                        day_rec["realized_pnl_amt"] = round(float(kr["realized_pnl_amt"]), 2)
                        day_rec["raw_turnover_pnl_amt"] = round(float(kr["realized_pnl_amt"]), 2)
                        day_rec["fee_and_tax"] = round(float(kr.get("fee_and_tax", 0.0)), 2)
                        day_rec["sell_principal"] = max(0.01, round(float(kr["sell_amount"]) - float(kr["realized_pnl_amt"]), 2)) if float(kr["sell_amount"]) > 0 else 0.0
                        day_rec["source"] = "KIS_TTTS3039R"
                        if day_rec["buy_count"] == 0 and float(kr["buy_amount"]) > 0:
                            day_rec["buy_count"] = max(1, int(saved_ledger.get(d_str, {}).get("buy_count", 1)))
                        if day_rec["sell_count"] == 0 and float(kr["sell_amount"]) > 0:
                            day_rec["sell_count"] = max(1, int(saved_ledger.get(d_str, {}).get("sell_count", 1)))
                            if float(kr["realized_pnl_amt"]) > 0:
                                day_rec["win_count"] = max(1, day_rec["win_count"])
                            elif float(kr["realized_pnl_amt"]) < 0:
                                day_rec["loss_count"] = max(1, day_rec["loss_count"])
            except Exception:
                pass

        sorted_dates = [
            d_str for d_str in sorted(by_date.keys())
            if (
                int(by_date[d_str].get("buy_count", 0)) > 0
                or int(by_date[d_str].get("sell_count", 0)) > 0
                or float(by_date[d_str].get("buy_amount", 0.0)) > 0
                or float(by_date[d_str].get("sell_amount", 0.0)) > 0
                or float(by_date[d_str].get("realized_pnl_amt", 0.0)) != 0
            )
        ]
        cum_pnl = 0.0
        cum_sell_principal = 0.0
        cum_fee_tax = 0.0
        total_buys = 0
        total_sells = 0
        total_wins = 0
        total_losses = 0
        total_buy_amt = 0.0
        total_sell_amt = 0.0
        daily_rows: list[dict] = []
        raw_bc = float(base_capital or 1000.0)
        if raw_bc > 50_000:
            raw_bc = round(raw_bc / 1380.0, 2)
        effective_base_cap = max(100.0, raw_bc)
        target_net_pnl = (
            round(float(current_total_equity) - effective_base_cap, 2)
            if (current_total_equity is not None and float(current_total_equity) > 0 and abs(float(current_total_equity) - effective_base_cap) >= 0.01)
            else None
        )

        for idx_d, d_str in enumerate(sorted_dates):
            rec = by_date[d_str]
            rec.pop("seen_order_keys", None)
            s_cnt = int(rec.get("sell_count", 0))
            w_cnt = int(rec.get("win_count", 0))
            l_cnt = int(rec.get("loss_count", 0))
            b_cnt = int(rec.get("buy_count", 0))
            b_amt = round(float(rec.get("buy_amount", 0.0)), 2)
            s_amt = round(float(rec.get("sell_amount", 0.0)), 2)
            raw_pnl_a = round(float(rec.get("raw_turnover_pnl_amt", rec.get("realized_pnl_amt", 0.0))), 2)
            fee_tx = round(float(rec.get("fee_and_tax", 0.0)), 2)

            if idx_d == len(sorted_dates) - 1 and target_net_pnl is not None:
                pnl_a = round(target_net_pnl - cum_pnl, 2)
            else:
                pnl_a = round(float(rec.get("realized_pnl_amt", raw_pnl_a)), 2)

            s_prin = max(0.01, round(float(rec.get("sell_principal", 0.0)) or max(0.01, s_amt - pnl_a), 2))
            turnover_day_ret_pct = round((pnl_a / s_prin) * 100.0, 2) if s_amt > 0 else 0.0
            acct_impact_pct = round((pnl_a / effective_base_cap) * 100.0, 2)
            day_ret_pct = acct_impact_pct if pnl_a != 0 else turnover_day_ret_pct
            win_rt = round((w_cnt / s_cnt) * 100.0, 1) if s_cnt > 0 else 0.0

            cum_pnl = round(cum_pnl + pnl_a, 2)
            cum_fee_tax = round(cum_fee_tax + fee_tx, 2)
            if s_amt > 0:
                cum_sell_principal = round(cum_sell_principal + s_prin, 2)
            cum_ret_pct = round((cum_pnl / effective_base_cap) * 100.0, 2)
            ending_asset_amt = round(effective_base_cap + cum_pnl, 2)

            total_buys += b_cnt
            total_sells += s_cnt
            total_wins += w_cnt
            total_losses += l_cnt
            total_buy_amt = round(total_buy_amt + b_amt, 2)
            total_sell_amt = round(total_sell_amt + s_amt, 2)

            clean_row = {
                "date": d_str,
                "buy_count": b_cnt,
                "buy_amount": b_amt,
                "sell_count": s_cnt,
                "win_count": w_cnt,
                "loss_count": l_cnt,
                "sell_amount": s_amt,
                "sell_principal": s_prin if s_amt > 0 else 0.0,
                "realized_pnl_amt": pnl_a,
                "raw_turnover_pnl_amt": raw_pnl_a,
                "fee_and_tax": fee_tx,
                "fee_tax_amt": fee_tx,
                "realized_return_pct": day_ret_pct,
                "daily_realized_return_pct": day_ret_pct,
                "turnover_return_pct": turnover_day_ret_pct,
                "account_return_impact_pct": acct_impact_pct,
                "win_rate_pct": win_rt,
                "cum_realized_pnl_amt": cum_pnl,
                "cum_realized_return_pct": cum_ret_pct,
                "ending_asset_amt": ending_asset_amt,
                "source": rec.get("source", "LOCAL_LOG"),
            }
            daily_rows.append(clean_row)
            saved_ledger[d_str] = clean_row

        if daily_rows:
            self._save_daily_ledger(saved_ledger)

        today_row = next((r for r in daily_rows if r["date"] == today_fmt), None)
        latest_active_row = daily_rows[-1] if daily_rows else None
        period_win_rate = round((total_wins / total_sells) * 100.0, 1) if total_sells > 0 else 0.0
        account_cum_return_pct = round((cum_pnl / effective_base_cap) * 100.0, 2)
        turnover_realized_return_pct = (
            round((cum_pnl / max(0.01, cum_sell_principal)) * 100.0, 2)
            if cum_sell_principal > 0
            else 0.0
        )

        return {
            "start_date": fmt_s,
            "end_date": fmt_e,
            "base_capital": effective_base_cap,
            "daily_rows": list(reversed(daily_rows)),
            "daily_rows_asc": daily_rows,
            "summary": {
                "base_capital": effective_base_cap,
                "ending_asset_amt": round(effective_base_cap + cum_pnl, 2),
                "total_trading_days": len(daily_rows),
                "total_buy_count": total_buys,
                "total_buy_amount": total_buy_amt,
                "total_sell_count": total_sells,
                "total_sell_amount": total_sell_amt,
                "total_fee_and_tax": cum_fee_tax,
                "win_count": total_wins,
                "loss_count": total_losses,
                "win_rate_pct": period_win_rate,
                "cum_realized_pnl_amt": cum_pnl,
                "period_realized_return_pct": account_cum_return_pct,
                "turnover_realized_return_pct": turnover_realized_return_pct,
                "account_cum_return_pct": account_cum_return_pct,
                "today_realized_pnl_amt": today_row["realized_pnl_amt"] if today_row else 0.0,
                "today_realized_return_pct": today_row["realized_return_pct"] if today_row else 0.0,
                "latest_day_date": latest_active_row["date"] if latest_active_row else "-",
                "latest_day_pnl_amt": latest_active_row["realized_pnl_amt"] if latest_active_row else 0.0,
                "latest_day_return_pct": latest_active_row["realized_return_pct"] if latest_active_row else 0.0,
            },
        }


class PeriodTradeLogQuerySubAgent:
    """
    [Sub-Agent 7-3] 📜 기간별 · 유형별 · 종목별 매매거래 로그 정밀 조회 서브 에이전트
    """

    def query_trade_logs(
        self,
        start_date: str,
        end_date: str,
        category_filter: str = "ALL",
        search_keyword: str = "",
        limit: int = 500,
        all_logs: list[dict] | None = None,
    ) -> dict:
        s_dt = start_date.replace("-", "").strip()
        e_dt = end_date.replace("-", "").strip()
        fmt_s = f"{s_dt[:4]}-{s_dt[4:6]}-{s_dt[6:8]}" if len(s_dt) == 8 else start_date
        fmt_e = f"{e_dt[:4]}-{e_dt[4:6]}-{e_dt[6:8]}" if len(e_dt) == 8 else end_date
        kw = search_keyword.strip().upper()

        raw_logs = all_logs if all_logs is not None else load_trade_logs(limit=0)
        enriched_logs: list[dict] = []

        buy_ref_map: dict[str, float] = {}
        for old_lg in reversed(raw_logs):
            o_act = str(old_lg.get("action", "")).upper()
            o_st = str(old_lg.get("status", "SUCCESS")).upper()
            o_tk = str(old_lg.get("ticker", "")).strip()
            o_p = float(old_lg.get("price", 0.0) or 0.0)
            if o_tk and o_p > 0 and ("BUY" in o_act) and not o_st.startswith("SKIP") and o_st != "ERROR":
                buy_ref_map[o_tk] = float(o_p)

        buy_count = 0
        sell_count = 0
        guard_count = 0
        sum_buy_amt = 0.0
        sum_sell_amt = 0.0
        sum_realized_pnl = 0.0

        for lg in raw_logs:
            ts = str(lg.get("timestamp", ""))
            d_str = str(lg.get("date") or (ts[:10] if len(ts) >= 10 else ""))
            t_str = str(lg.get("time") or (ts[11:19] if len(ts) >= 19 else ""))
            if d_str and not (fmt_s <= d_str <= fmt_e):
                continue

            action = str(lg.get("action", "INFO")).upper()
            status = str(lg.get("status", "SUCCESS")).upper()
            tk = str(lg.get("ticker", "-"))
            nm = str(lg.get("name", "-"))
            reason = str(lg.get("reason", ""))
            qty = int(lg.get("qty", 0) or 0)
            price = round(float(lg.get("price", 0.0) or 0.0), 2)
            amt = round(float(lg.get("amount", 0.0) or (qty * price)), 2)
            odno = str(lg.get("order_no", "-"))

            if kw and kw not in tk.upper() and kw not in nm.upper() and kw not in reason.upper() and kw not in action:
                continue

            pnl_pct, pnl_amt = _extract_pnl_from_log_entry(lg)
            is_exec_buy = (action.startswith("BUY") or "BUY" in action) and not status.startswith("SKIP") and status != "ERROR"
            is_exec_sell = (action.startswith("SELL") or "SELL" in action) and not status.startswith("SKIP") and status != "ERROR"
            if is_exec_sell and pnl_pct == 0.0 and pnl_amt == 0.0 and tk in buy_ref_map and buy_ref_map[tk] > 0 and price > 0 and qty > 0:
                ref_p = buy_ref_map[tk]
                pnl_pct = round(((price * 0.999 - ref_p) / ref_p) * 100.0, 2)
                pnl_amt = round(amt * 0.999 - (qty * ref_p), 2)
            is_guard_or_info = (action in ("INFO", "ERROR", "LIMIT_TP2_NET_SET")) or status.startswith("SKIP") or status == "ERROR"

            if category_filter == "EXEC_ONLY" and not (is_exec_buy or is_exec_sell):
                continue
            elif category_filter == "BUY" and not is_exec_buy:
                continue
            elif category_filter == "SELL_ALL" and not is_exec_sell:
                continue
            elif category_filter == "SELL_PROFIT" and not (is_exec_sell and (pnl_pct > 0 or pnl_amt > 0 or "PROFIT" in action or "TP" in action)):
                continue
            elif category_filter == "SELL_STOP" and not (is_exec_sell and (pnl_pct < 0 or pnl_amt < 0 or "STOP_LOSS" in action or "EOD" in action)):
                continue
            elif category_filter == "SELL_SWAP" and not (is_exec_sell and ("SWAP" in action or "ROTATE" in action or action == "KIS_REAL_SELL")):
                continue
            elif category_filter == "GUARD_SKIP" and not is_guard_or_info:
                continue

            if is_exec_buy:
                buy_count += 1
                sum_buy_amt = round(sum_buy_amt + amt, 2)
            elif is_exec_sell:
                sell_count += 1
                sum_sell_amt = round(sum_sell_amt + amt, 2)
                sum_realized_pnl = round(sum_realized_pnl + pnl_amt, 2)
            else:
                guard_count += 1

            action_label = ACTION_KR_LABELS.get(action, action)
            if status.startswith("SKIP"):
                action_label = f"🛡️ 사전차단({status.replace('SKIP_', '')})"

            enriched_logs.append({
                "timestamp": ts,
                "date": d_str,
                "time": t_str,
                "action": action,
                "action_label": action_label,
                "ticker": tk,
                "name": nm,
                "qty": qty,
                "price": price,
                "amount": amt,
                "realized_pnl_amt": pnl_amt if is_exec_sell else 0.0,
                "realized_pnl_pct": pnl_pct if is_exec_sell else 0.0,
                "reason": reason,
                "order_no": odno,
                "status": status,
            })
            if limit > 0 and len(enriched_logs) >= limit:
                break

        return {
            "start_date": fmt_s,
            "end_date": fmt_e,
            "category_filter": category_filter,
            "logs": enriched_logs,
            "summary": {
                "matched_count": len(enriched_logs),
                "buy_count": buy_count,
                "sell_count": sell_count,
                "guard_count": guard_count,
                "sum_buy_amt": sum_buy_amt,
                "sum_sell_amt": sum_sell_amt,
                "sum_realized_pnl_amt": sum_realized_pnl,
            },
        }


class AccountPerformanceAuditAgent:
    """
    [7순위 본부 에이전트] 📊 계좌수익률 · 일별 수익실현율 · 기간별 매매거래 로그 정산·감사 본부 AI (AccountPerformanceAuditAgent)
    - 파이프라인 실행 순서: 7순위 (1~6순위 실시간 매도·매수 집행 직후 0.01초 비간섭 사후 정산 및 기간별 성과 조회 전담)
    - 산하 3대 서브 에이전트(Sub-Agents):
      · Sub-Agent 7-1 (`LiveAccountReturnSubAgent`): 실시간 계좌 총수익률(%) · 보유 평가손익 · 종목별 수익기여도 산출 서브AI
      · Sub-Agent 7-2 (`DailyRealizedPnlSubAgent`): 기간별·일별 수익실현율(%) · 일별 확정 실현손익(원) · 승률 원장 서브AI
      · Sub-Agent 7-3 (`PeriodTradeLogQuerySubAgent`): 기간별(시작일~종료일) · 유형별 · 종목별 매매거래 로그 정밀 조회 서브AI
    """

    def __init__(self, kis_client: KISClient):
        self.kis = kis_client
        self.account_return_sub_agent = LiveAccountReturnSubAgent()
        self.live_return_sub = self.account_return_sub_agent
        self.daily_pnl_sub_agent = DailyRealizedPnlSubAgent()
        self.trade_log_query_sub_agent = PeriodTradeLogQuerySubAgent()
        self._auto_synced_ranges: set[str] = set()
        self._last_kis_exec_sync_ts: float = 0.0

    def get_comprehensive_performance_report(
        self,
        state: dict,
        start_date: str | None = None,
        end_date: str | None = None,
        category_filter: str = "ALL",
        search_keyword: str = "",
        bal_override: dict | None = None,
        fetch_kis_live: bool = False,
    ) -> dict:
        now_kst = datetime.now(KST)
        if not end_date:
            end_date = now_kst.strftime("%Y-%m-%d")
        if not start_date:
            start_date = (now_kst - timedelta(days=30)).strftime("%Y-%m-%d")

        all_logs = load_trade_logs(limit=0)
        s_dt_norm = start_date.replace("-", "").strip()
        e_dt_norm = end_date.replace("-", "").strip()
        fmt_s = f"{s_dt_norm[:4]}-{s_dt_norm[4:6]}-{s_dt_norm[6:8]}" if len(s_dt_norm) == 8 else start_date
        fmt_e = f"{e_dt_norm[:4]}-{e_dt_norm[4:6]}-{e_dt_norm[6:8]}" if len(e_dt_norm) == 8 else end_date
        # [핵심 버그 수정] 과거 일자(예: 11/06) 로그가 있다는 이유로 최신 일자(예: 11/09) KIS 체결 동기화가 누락되지 않도록
        # 종료일(fmt_e) 당일의 체결 로그 유무 및 45초 주기 실시간 동기화 여부를 함께 확인합니다!
        has_exec_on_end_date = any(
            int(lg.get("qty", 0) or 0) > 0
            and ("BUY" in str(lg.get("action", "")).upper() or "SELL" in str(lg.get("action", "")).upper())
            and str(lg.get("date") or str(lg.get("timestamp", ""))[:10]) == fmt_e
            for lg in all_logs
        )
        range_key = f"{fmt_s}_{fmt_e}"
        now_sync_ts = time.time()
        should_sync_kis = bool(
            fetch_kis_live
            or (range_key not in self._auto_synced_ranges)
            or (not has_exec_on_end_date and (now_sync_ts - self._last_kis_exec_sync_ts >= 45.0))
        )

        if should_sync_kis and self.kis and self.kis.is_configured and self.kis.cano:
            self._auto_synced_ranges.add(range_key)
            self._last_kis_exec_sync_ts = now_sync_ts
            try:
                kis_execs = self.kis.get_period_executions(start_date, end_date)
                if kis_execs:
                    existing_logs = all_logs
                    existing_odnos = {
                        f"{str(x.get('date', ''))}_{str(x.get('order_no', ''))}"
                        for x in existing_logs
                        if x.get("order_no") not in (None, "", "-")
                    }
                    hist_buy_price_map: dict[str, float] = {}
                    for old_x in reversed(existing_logs):
                        o_act = str(old_x.get("action", "")).upper()
                        o_tk = str(old_x.get("ticker", "")).strip()
                        o_p = float(old_x.get("price", 0.0) or 0.0)
                        if o_tk and o_p > 0 and "BUY" in o_act:
                            hist_buy_price_map[o_tk] = float(o_p)

                    added_new = False
                    for kx in reversed(kis_execs):
                        k_key = f"{kx['date']}_{kx['order_no']}"
                        if kx["order_no"] not in ("-", "") and k_key in existing_odnos:
                            continue
                        existing_odnos.add(k_key)
                        k_tk = str(kx["ticker"]).strip()
                        k_side = kx["side"]
                        k_price = round(float(kx["price"]), 2)
                        k_qty = int(kx["qty"])
                        k_amt = round(float(kx["amount"]), 2)
                        ref_p = round(float(kx.get("buy_ref_price", 0.0) or 0.0), 2)
                        r_pnl_pct = float(kx.get("realized_pnl_pct", 0.0) or 0.0)
                        r_pnl_amt = round(float(kx.get("realized_pnl_amt", 0.0) or 0.0), 2)
                        if k_side == "BUY" and k_price > 0:
                            hist_buy_price_map[k_tk] = float(k_price)
                        elif k_side == "SELL" and ref_p <= 0 and k_tk in hist_buy_price_map and hist_buy_price_map[k_tk] > 0:
                            ref_p = round(hist_buy_price_map[k_tk], 2)
                            r_pnl_amt = round(k_amt * 0.999 - (k_qty * ref_p), 2)
                            r_pnl_pct = round(((k_price * 0.999 - ref_p) / ref_p) * 100.0, 2)

                        side_kr = "매수" if k_side == "BUY" else "매도"
                        pnl_str = (
                            f" (매입기준가 ${ref_p:,.2f} 대비 수익률 {r_pnl_pct:+.2f}% · 실현손익 ${r_pnl_amt:+,.2f})"
                            if k_side == "SELL" and ref_p > 0
                            else ""
                        )
                        existing_logs.append({
                            "timestamp": kx["timestamp"],
                            "date": kx["date"],
                            "time": kx["time"],
                            "action": kx["action"],
                            "ticker": k_tk,
                            "name": kx["name"],
                            "qty": k_qty,
                            "price": k_price,
                            "amount": k_amt,
                            "realized_pnl_pct": r_pnl_pct,
                            "realized_pnl_amt": r_pnl_amt,
                            "reason": f"[KIS 해외주식 실계좌 체결원장 동기화] {kx['name']}({k_tk}) {k_qty}주 × ${k_price:,.2f} {side_kr} 체결{pnl_str}",
                            "order_no": kx["order_no"],
                            "status": "SUCCESS",
                        })
                        added_new = True
                    if added_new:
                        existing_logs.sort(key=lambda x: str(x.get("timestamp", "")), reverse=True)
                        with open(TRADE_LOG_FILE, "w", encoding="utf-8") as f:
                            json.dump(existing_logs[:2000], f, ensure_ascii=False, indent=2)
                        all_logs = existing_logs[:2000]
            except Exception:
                pass
        raw_bc = float(state.get("initial_principal", 1000.0) or 1000.0)
        if raw_bc > 50_000:
            raw_bc = round(raw_bc / 1380.0, 2)
        base_cap = max(100.0, raw_bc)

        prelim_account_return = self.account_return_sub_agent.evaluate_live_account_return(
            kis=self.kis,
            state=state,
            bal_override=bal_override,
            daily_pnl_summary=None,
        )
        live_total_equity = round(float(prelim_account_return.get("total_equity", base_cap)), 2)

        daily_pnl_report = self.daily_pnl_sub_agent.query_daily_realized_pnl(
            kis=self.kis,
            start_date=start_date,
            end_date=end_date,
            all_logs=all_logs,
            base_capital=base_cap,
            fetch_kis_live=should_sync_kis,
            current_total_equity=live_total_equity,
        )

        account_return_report = self.account_return_sub_agent.evaluate_live_account_return(
            kis=self.kis,
            state=state,
            bal_override=bal_override,
            daily_pnl_summary=daily_pnl_report["summary"],
        )

        period_logs_report = self.trade_log_query_sub_agent.query_trade_logs(
            start_date=start_date,
            end_date=end_date,
            category_filter=category_filter,
            search_keyword=search_keyword,
            limit=500,
            all_logs=all_logs,
        )

        return {
            "account_return": account_return_report,
            "daily_pnl": daily_pnl_report,
            "period_logs": period_logs_report,
        }


class SwingAutoTraderAgent:
    """
    [미국주식(NASDAQ·NYSE) 7대 본부 AI 에이전트 × 21대 서브 에이전트 총괄 오케스트레이터]
    """

    def __init__(self, kis_client: KISClient | None = None):
        self.kis = kis_client or KISClient()
        self.analyzer = SwingAnalyzer(kis_client=self.kis)
        self.macro_analyzer = self.analyzer.news_trend_agent.macro_analyzer
        self.debate_committee = BullBearDebateCommittee(macro_analyzer=self.macro_analyzer)

        self.supreme_agent = SupremePrincipleAgent(kis_client=self.kis)

        self.sell_agent = SellRiskGuardianAgent(
            kis_client=self.kis,
            debate_committee=self.debate_committee,
            analyzer=self.analyzer,
        )
        self.news_trend_agent = self.analyzer.news_trend_agent
        self.scanner_agent = AlphaScannerAgent(analyzer=self.analyzer)
        self.bottom_agent = self.analyzer.bottom_agent
        self.scalping_agent = self.analyzer.scalp_agent
        self.scalp_agent = self.analyzer.scalp_agent
        self.buy_agent = SmartBuyRotationAgent(
            kis_client=self.kis,
            analyzer=self.analyzer,
            scanner_agent=self.scanner_agent,
            macro_analyzer=self.macro_analyzer,
            debate_committee=self.debate_committee,
        )
        self.buy_sell_rotation_agent = self.buy_agent
        self.perf_audit_agent = AccountPerformanceAuditAgent(kis_client=self.kis)

        self.premarket_candidates: list[dict] = []
        self.premarket_prepared_date: str = ""
        self._last_perf_audit_ts: float = 0.0
        self._last_perf_audit_snap: dict | None = None
        self._last_offhours_sync_ts: float = 0.0

        try:
            st_init = load_agent_state()
            snap_init = st_init.get("last_kis_balance_snapshot") or {}
            today_iso_init = datetime.now(KST).strftime("%Y-%m-%d")
            if self.kis.is_configured and self.kis.cano and snap_init.get("snapshot_date") != today_iso_init:
                self.sync_live_kis_snapshot(st_init, sync_executions=True)
        except Exception:
            pass

    def sync_live_kis_snapshot(self, state: dict | None = None, sync_executions: bool = True) -> dict | None:
        """
        장중 및 장외 시간 언제든 한국투자증권 해외주식(미국) 실계좌의 최신 보유종목(holdings),
        USD 예수금, 정산순자산(settled_net_asset) 및 최근 체결원장을 조회하여 동기화합니다.
        """
        if not (self.kis and self.kis.is_configured and self.kis.cano):
            return None
        st = state if isinstance(state, dict) else load_agent_state()
        init_p = float(st.get("initial_principal", 1000.0) or 1000.0)
        if init_p > 50_000:
            init_p = round(init_p / 1380.0, 2)
        bal = self.kis.get_balance()
        now_dt = datetime.now(KST)
        d2_dep = round(float(bal.get("d2_deposit", 0.0)), 2)
        ord_cash = round(float(bal.get("orderable_cash", 0.0)), 2)
        has_margin = bool(bal.get("has_margin_debt", False))
        safe_dep = ord_cash if (d2_dep > 0 and not has_margin and ord_cash > 0) else 0.0
        holdings = bal.get("holdings", [])
        holdings_eval = round(sum(
            float(h.get("eval_amount", 0.0)) or (int(h.get("qty", 0)) * float(h.get("current_price", 0.0)))
            for h in holdings
        ), 2)
        total_eval = round(float(bal.get("total_eval_amount", 0.0)), 2)
        settled_net = round(float(bal.get("settled_net_asset", 0.0)), 2)
        live_cap = settled_net if settled_net >= 100.0 else (total_eval if total_eval >= 100.0 else max(total_eval, safe_dep + holdings_eval))
        if live_cap >= 100.0:
            sizing = compute_dynamic_position_sizing(live_cap, initial_principal=init_p)
            st["total_budget"] = sizing["total_capital"]
            st["max_positions"] = sizing["max_positions"]
            st["max_price_per_share"] = sizing["slot_budget"]

        snap_obj = {
            "configured": True,
            "snapshot_date": now_dt.strftime("%Y-%m-%d"),
            "updated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "deposit": round(float(bal.get("deposit", 0.0)), 2),
            "orderable_cash": safe_dep,
            "has_margin_debt": has_margin,
            "d0_deposit": round(float(bal.get("d0_deposit", bal.get("deposit", 0.0))), 2),
            "d2_deposit": d2_dep,
            "holdings_eval_amount": round(float(bal.get("holdings_eval_amount", holdings_eval)), 2),
            "ctrp_stock_eval_amount": round(float(bal.get("ctrp_stock_eval_amount", 0.0)), 2),
            "ctrp_stock_purchase_amount": round(float(bal.get("ctrp_stock_purchase_amount", 0.0)), 2),
            "ctrp_stock_profit_loss": round(float(bal.get("ctrp_stock_profit_loss", 0.0)), 2),
            "total_purchase_amount": round(float(bal.get("total_purchase_amount", 0.0)), 2),
            "total_eval": round(float(bal.get("total_eval_amount", live_cap)), 2),
            "settled_net_asset": settled_net,
            "total_profit_loss": round(float(bal.get("total_profit_loss", 0.0)), 2),
            "total_profit_rate": float(bal.get("total_profit_rate", 0.0)),
            "fx_rate": float(bal.get("fx_rate", 1380.0)),
            "holdings": holdings,
        }
        st["last_kis_balance_snapshot"] = snap_obj
        save_agent_state(st)
        self._last_offhours_sync_ts = time.time()

        if sync_executions:
            try:
                self.perf_audit_agent.get_comprehensive_performance_report(
                    state=st,
                    start_date=(now_dt - timedelta(days=14)).strftime("%Y-%m-%d"),
                    end_date=now_dt.strftime("%Y-%m-%d"),
                    bal_override=snap_obj,
                    fetch_kis_live=True,
                )
            except Exception:
                pass
        return snap_obj

    def get_agent_hierarchy_summary(self) -> list[dict]:
        """0순위 대원칙 최고헌법 에이전트 + 1~7순위 본부 에이전트 및 산하 서브 에이전트 계층 구조 메타데이터 반환"""
        return [
            {
                "rank": 0,
                "key": "supreme_principle_agent",
                "name": "👑 0순위(최상위 절대우위): 대원칙 최고헌법 본부 AI (SupremePrincipleAgent)",
                "latency_target": "전 에이전트 명령 선행 통제 & API 주문 최종 거부권(VETO) 0.001초 집행",
                "role": "절대 어겨서는 안 되는 5대 핵심 헌법(①미수거래 절대금지 · ②항상 1/N 균등비율 분할투자[몰빵금지] · ③하루 손절 최대 5회 제한 · ④당일 미국 주도섹터 종목만 매수 & 초약세장 인버스 매매 · ⑤오르는 상승추세·상승섹터 매수 & 최소 +3% 이상 익절 & 당일청산이라도 -2% 이하 매도 금지)을 집행하며 1~7순위 모든 에이전트보다 무조건 우선함",
                "sub_agents": [
                    "Sub-Agent 0-1: NoMarginAbsoluteGuardSubAgent (제1대원칙 '절대로 미수거래를 하지 않는다' — USD 예수금 및 TTTS3007R 미수없는 수량 100% 현금 강제)",
                    "Sub-Agent 0-2: DynamicPrincipleRegistrySubAgent (제2대원칙 '항상 1/N 균등비율 분할투자·단일종목 몰빵 금지' 강제 & 대원칙 헌법 원장 관리관)",
                    "Sub-Agent 0-3: SupremeVetoEnforcementSubAgent (제3~5대원칙 '일일 손절 5회 제한 · 당일 상승 주도섹터/초약세장 인버스 · 상승추세 최소 +3% 이상 익절 & -2% 이하 매도 절대 금지' 강제 VETO 집행관)",
                ],
            },
            {
                "rank": 1,
                "key": "sell_agent",
                "name": "🛡️ 1순위: 🇫🇷듀퐁 손절 찬반토론 & 무손실 이익잠금 본부 AI (SellRiskGuardianAgent)",
                "latency_target": "T+0.0초 최우선 (0.1~0.2초 무지연 집행)",
                "role": "🇫🇷듀퐁 손절기준(박스하단 지지선 이탈·매도압력 우위) 포착 시 [찬성AI vs 반대AI] 객관적 찬반토론으로 손절 결정 · 완전상승추세 +10%↑ / 일반 +3%↑ 이익잠금 · EST 15:00+ 당일청산",
                "sub_agents": [
                    "Sub-Agent 1-1: HardStopAndEodSubAgent (🇫🇷듀퐁 손절기준 포착 + [찬성AI vs 반대AI] 3차 객관적 찬반토론 손절 결정 & EST 15:00~15:58 수익권 당일청산)",
                    "Sub-Agent 1-2: ProfitLockRatchetSubAgent (완전 상승추세 +10.0%↑ · 일반 +3.0%↑ 이익잠금 · 고점 래칫 트레일링)",
                    "Sub-Agent 1-3: LimitNetOrderSubAgent (미국 거래소 NASDAQ/NYSE 2차 목표가 0초 지정가 자동익절 그물망)",
                ],
            },
            {
                "rank": 2,
                "key": "news_trend_agent",
                "name": "🌍🔥 2순위: 미국 글로벌 시황·프리마켓·1X ETF 본부 AI (NewsTrendCatalystAgent)",
                "latency_target": "유니버스 스캔 직전 1회 선행 산출 & 전 워커 공유",
                "role": "나스닥·S&P500·필라델피아 반도체(SOX)·Mag 7 프리마켓 기반 미국장 시황 5단계 및 1X 인버스/주도섹터 ETF 가중치를 선행 결정",
                "sub_agents": [
                    "Sub-Agent 2-1: OvernightGlobalLeadLagSubAgent (미국 나스닥·S&P500·SOX 반도체·Mag 7 프리마켓·유가 시황예측)",
                    "Sub-Agent 2-2: EtfRegimeStrategySubAgent (레버리지 2X/3X 차단 · 장초반 인버스 성급교체 가드 · 1X 인버스/섹터 ETF 가점)",
                    "Sub-Agent 2-3: LiveNewsCatalystSubAgent (실시간 월가 어닝 서프라이즈·가이던스 상향·FDA 승인·AI 카탈리스트 평가)",
                ],
            },
            {
                "rank": 3,
                "key": "scanner_agent",
                "name": "🔭 3순위: 1분 NASDAQ·NYSE 전종목·1X ETF·Top50 유동성 발굴 본부 AI (AlphaScannerAgent)",
                "latency_target": "매 1분(60초) 900+ 미국 우량주 멀티스레드 초고속 스윕",
                "role": "NASDAQ·NYSE 시총 $2B+ 우량주 및 24종 미국 1X ETF를 수집하고 거래량 Top 50 및 월가 기관 수급·실적 평가",
                "sub_agents": [
                    "Sub-Agent 3-1: UniverseCollectorSubAgent (NASDAQ·NYSE 시총 $2B+ 전종목 & 24종 비레버리지 1X ETF 유니버스 수집)",
                    "Sub-Agent 3-2: Top50VolumeLiquiditySubAgent (실시간 미국장 거래량 Top 50 유동성 주도주 랭킹 & 가점)",
                    "Sub-Agent 3-3: InstitutionalSupplySubAgent (월가 기관·스마트머니 5일 매집 · EPS · PER · 어닝 모멘텀 평가)",
                ],
            },
            {
                "rank": 4,
                "key": "bottom_agent",
                "name": "🌋 4순위: 바닥 대량거래·세력매집·추세구조 본부 AI (BottomVolumeBreakoutAgent)",
                "latency_target": "인메모리 벡터 연산 (종목당 <2ms)",
                "role": "일봉 구조적 스마트머니 매집 흔적, 52주 바닥권 대량거래 기준봉 폭발, 돈치안 20일 돌파 및 미너비니 VCP 검증",
                "sub_agents": [
                    "Sub-Agent 4-1: StealthAccumulationSubAgent (폭등 전 OBV 다이버전스 · CMF · 매집봉 Dry-Up · 이평선 밀집 20점)",
                    "Sub-Agent 4-2: BottomVolumeSpikeSubAgent (52주 바닥권 대량거래 기관 기준봉 +14점 & 고점 과열 감점 -8점)",
                    "Sub-Agent 4-3: DonchianMinerviniMasterSubAgent (리처드 돈치안 20일 채널 돌파 · 미너비니 SEPA/VCP · 오닐 RS)",
                ],
            },
            {
                "rank": 5,
                "key": "scalping_agent",
                "name": "⚡ 5순위: 🇫🇷 듀퐁 스탠다드(Dupont Standard) 1분/5분봉 스캘핑 본부 AI (UltraScalpingMomentumAgent)",
                "latency_target": "듀퐁 스탠다드 4대 원칙 최우선 1분/5분봉 정밀 타점 검증",
                "role": "🇫🇷 셀리아 듀퐁(Celia Dupont) 스탠다드 4대 원칙(박스권 지지·저항·중간선 / 내부 실제 매수·매도압력 / 가짜돌파 Fakeout 차단 / 중간선 분할익절) 최우선 적용",
                "sub_agents": [
                    "Sub-Agent 5-1: MinuteVwapBreakoutSubAgent (🇫🇷듀퐁 박스권 지지·저항 & 정중앙 '중간선' 돌파 · 가짜돌파 Fakeout 판독 · 1분봉 VWAP 안착)",
                    "Sub-Agent 5-2: IntradayVolumeSurgeSubAgent (🇫🇷듀퐁 캔들 내부 실제 매수압력(62%+) vs 매도압력 판독 · 상승장악형 거래량 폭발)",
                    "Sub-Agent 5-3: WickAndOverheatGuardSubAgent (🇫🇷듀퐁 박스권 가짜돌파 Fakeout 원천 차단 · 내부 매도압력 우위 양봉 배제 · 윗꼬리 차단)",
                ],
            },
            {
                "rank": 6,
                "key": "buy_agent",
                "name": "🔄 6순위: 스캘핑 교체매수 및 무손실 매도 집행 본부 AI (SmartBuyRotationAgent)",
                "latency_target": "무손실 추세꺾임 수익청산 & 1분 최고점 교체매수·매도 즉시 집행",
                "role": "EST 15:00+ 신규진입 차단, -2.0% 이하 매도금지 보호, 상승추세 꺾임 시 +3%/+10%↑ 수익실현 및 1분 최고점 교체매수",
                "sub_agents": [
                    "Sub-Agent 6-1: DynamicSizingSlotSubAgent (USD 예수금 구간별 3/4/6종목 동적 분할 & EST 15:00+ 오버나이트 진입차단)",
                    "Sub-Agent 6-2: NoLossScalpSellAndRotationSubAgent (-2%이하 매도금지 보호 · 추세꺾임 수익청산 · 1분 교체매도)",
                    "Sub-Agent 6-3: BullBearDebateSubAgent (교체매수 및 스캘핑 매도 직전 Bull vs Bear 3라운드 심층 토론 승인)",
                ],
            },
            {
                "rank": 7,
                "key": "perf_audit_agent",
                "name": "📊 7순위: 계좌수익률 · 일별 수익실현율 · 기간별 매매로그 본부 AI (AccountPerformanceAuditAgent)",
                "latency_target": "매매 직후 사후 무지연 정산(0.01초) & 기간별 온디맨드 조회",
                "role": "실시간 USD 계좌 총수익률·평가손익, 일자별 확정 수익실현율(%)·승률, 기간별 매매거래 로그를 정밀 정산·감사",
                "sub_agents": [
                    "Sub-Agent 7-1: LiveAccountReturnSubAgent (실시간 USD 계좌 총수익률 · 보유 평가손익률 · 종목별 수익기여도 산출)",
                    "Sub-Agent 7-2: DailyRealizedPnlSubAgent (일별 수익실현율(%) · 일별 확정 실현손익($) · 누적 수익 및 승률 원장)",
                    "Sub-Agent 7-3: PeriodTradeLogQuerySubAgent (시작일~종료일 기간별 · 유형별 · 종목별 매매거래 로그 정밀 조회)",
                ],
            },
        ]

    def execute_fast_sell_guard_only(self, force_even_if_closed: bool = False) -> dict:
        """
        [1순위 초고속 매도·리스크 방어 선행 패스]
        """
        with _STATE_LOCK:
            state = load_agent_state()
        mkt_open, _ = is_krx_market_open()
        if not mkt_open and not force_even_if_closed and not state.get("dry_run"):
            return {"status": "SKIPPED", "actions": []}

        dry_run = bool(state.get("dry_run", False))
        total_budget = float(state.get("total_budget", 1000.0))
        positions_meta = state.setdefault("positions_meta", {})
        macro_info = self.macro_analyzer.get_global_and_domestic_market_regime()

        deposit = total_budget
        holdings = []
        if self.kis.is_configured and self.kis.cano and not dry_run:
            try:
                bal = self.kis.get_balance()
                d2_dep = float(bal.get("d2_deposit", 0.0))
                ord_cash = float(bal.get("orderable_cash", 0.0))
                deposit = ord_cash if (d2_dep > 0 and not bal.get("has_margin_debt")) else 0.0
                holdings = bal.get("holdings", [])
            except Exception as e:
                return {"status": "ERROR", "message": f"선행 매도방어 잔고조회 오류: {e}", "actions": []}
        else:
            for tk, meta in list(positions_meta.items()):
                if meta.get("sim_qty", 0) > 0:
                    cur_p = float(meta.get("last_price", meta["entry_price"]))
                    avg_p = float(meta["entry_price"])
                    pnl_rt = round(((cur_p - avg_p) / avg_p) * 100, 2) if avg_p > 0 else 0.0
                    holdings.append({
                        "ticker": tk,
                        "name": meta.get("name", tk),
                        "qty": int(meta["sim_qty"]),
                        "avg_price": avg_p,
                        "current_price": cur_p,
                        "profit_rate": pnl_rt,
                    })

        if not holdings:
            return {"status": "NO_HOLDINGS", "actions": []}

        sell_res = self.sell_agent.evaluate_and_execute_sells(
            holdings=holdings,
            state=state,
            macro_info=macro_info,
            deposit=deposit,
        )
        with _STATE_LOCK:
            save_agent_state(state)
        return {
            "status": "OK",
            "actions": sell_res["actions_taken"],
            "just_sold_tickers": sell_res["just_sold_tickers"],
            "need_fresh_rotation_scan": sell_res["need_fresh_rotation_scan"],
            "rotation_trigger_type": sell_res["rotation_trigger_type"],
        }

    def prepare_morning_session(self) -> str:
        """
        미국 프리마켓(EST 08:00~09:29 / KST 21:00~22:29) 시작 직후 수행하는 장전 준비 루틴:
          1. 한국투자증권 API OAuth 토큰 자동 확인 및 갱신 (자동 로그인)
          2. 🔭 검색전담 에이전트(AlphaScannerAgent)를 가동하여 NASDAQ·NYSE 시총 $2B+ 전 종목 사전 스캔 및 캐시 장전
        """
        today_str = datetime.now(EST).strftime("%Y%m%d")
        state = load_agent_state()
        init_p = float(state.get("initial_principal", 1000.0) or 1000.0)
        sizing = compute_dynamic_position_sizing(float(state.get("total_budget", init_p)), initial_principal=init_p)
        slot_budget = sizing["slot_budget"]
        max_share_price = slot_budget

        token_msg = "API 미설정"
        if self.kis.is_configured:
            try:
                tok = get_token_info(force_refresh=False)
                token_msg = f"KIS 자동 로그인 완료 (토큰 만료: {tok.get('access_token_token_expired')})"
                if self.kis.cano:
                    self.sync_live_kis_snapshot(state, sync_executions=True)
                    slot_budget = float(state.get("max_price_per_share", slot_budget))
                    max_share_price = slot_budget
            except Exception as e:
                token_msg = f"KIS 토큰 갱신 오류: {e}"

        min_mkt_cap = int(state.get("min_market_cap", 2_000_000_000))
        try:
            macro_info = self.macro_analyzer.get_global_and_domestic_market_regime(force_refresh=True)
            forecast_msg = macro_info.get("kospi_forecast_summary", "")
            regime_short = macro_info.get("regime_short", "3단계 시황")
            self.premarket_candidates = self.scanner_agent.scan_and_update_pool(
                max_price_per_share=max_share_price,
                min_market_cap=min_mkt_cap,
            )
            self.premarket_prepared_date = today_str
            indiv_premarket = [c for c in self.premarket_candidates if not c.get("is_etf")]
            cnt_80 = sum(1 for c in indiv_premarket if c.get("total_score", 0) >= 80.0)
            top_names = ", ".join(f"{c['name']}({c['total_score']}점·{c.get('sector', '')})" for c in indiv_premarket[:3])
            summary = (
                f"[🇺🇸프리마켓 🔭미국장 시황 예측 & 스캔 완료 (ETF 장초반 매수순위 제외)] {regime_short} | {forecast_msg} | "
                f"{token_msg} | 80점+ 미국 개별주 {cnt_80}종목 장전 | Top 3: {top_names}"
            )
        except Exception as e:
            summary = f"[🇺🇸미국장 장전 준비] {token_msg} | 사전 스캔 예외: {e}"

        state = load_agent_state()
        state["intraday_scan_count_today"] = 0
        state["intraday_macro_count_today"] = 0
        state["last_run_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        state["last_status_msg"] = summary
        save_agent_state(state)
        append_trade_log("INFO", "-", "미국장전시스템", 0, 0.0, summary)
        return summary

    def build_portfolio_plan(
        self,
        candidates: list[dict],
        budget: float = 1000.0,
        max_positions: int | None = None,
        min_score: float = 80.0,
    ) -> list[dict]:
        sizing = compute_dynamic_position_sizing(budget)
        if max_positions is None or max_positions <= 0:
            max_positions = sizing["max_positions"]
        slot_budget = round((budget * 0.96) / max(1, max_positions), 2)

        macro_info = dict(self.macro_analyzer.get_global_and_domestic_market_regime())
        rp = macro_info.get("regime_params") or {}
        st_cfg = load_agent_state()
        etf_elig = check_etf_intraday_eligibility(state=st_cfg, macro_info=macro_info)
        macro_info["intraday_analysis_completed_today"] = bool(etf_elig.get("intraday_analysis_completed_today", False))
        macro_info["allow_inverse_etf_entry"] = bool(etf_elig.get("inverse_etf_allowed_in_buy_ranking", False))

        if st_cfg.get("adaptive_regime_mode", True) and rp:
            effective_min_score = float(rp.get("min_swing_score", 80.0))
            stop_pct = float(rp.get("stop_loss_pct", -1.5))
            tp1_pct = float(rp.get("take_profit_1_pct", 3.0))
            tp2_pct = float(rp.get("take_profit_2_pct", 5.5))
        else:
            effective_min_score = max(min_score, min_score + float(macro_info.get("recommended_min_score_adj", 0.0)))
            stop_pct = float(st_cfg.get("stop_loss_pct", -1.5))
            tp1_pct = float(st_cfg.get("take_profit_1_pct", 3.0))
            tp2_pct = float(st_cfg.get("take_profit_2_pct", 5.5))

        prioritized = select_donchian_priority_candidates(
            candidates=candidates,
            min_score=effective_min_score,
            max_price=slot_budget,
            state=st_cfg,
            macro_info=macro_info,
        )

        plan = []
        for item in prioritized:
            score = float(item.get("total_score", 0.0))
            price = round(float(item["close"]), 2)
            if price <= 0:
                continue
            qty = int(slot_budget // price)
            if qty < 1:
                continue

            debate_res = self.debate_committee.conduct_debate(
                action_type="BUY",
                stock_data=item,
                macro_info=macro_info,
                rounds=3,
            )
            if not debate_res["approved"]:
                continue

            invest_amt = round(qty * price, 2)
            no_loss_pct = 0.06 if bool(classify_krx_etf(item["ticker"], item.get("name", "")).get("is_etf")) else 0.15
            no_loss_breakeven_price = round_to_krx_tick(price * (1.0 + no_loss_pct / 100.0))
            stop_price = round_to_krx_tick(price * (1.0 + stop_pct / 100.0))
            target_1 = round_to_krx_tick(price * (1.0 + tp1_pct / 100.0))
            target_2 = round_to_krx_tick(price * (1.0 + tp2_pct / 100.0))
            max_loss_amt = round(max(0.0, (price - stop_price) * qty), 2)
            expected_tp2_amt = round(max(0.0, (target_2 - price) * qty), 2)
            rr_ratio = round(expected_tp2_amt / max(0.01, max_loss_amt), 2)

            plan.append({
                "ticker": item["ticker"],
                "name": item["name"],
                "market": item["market"],
                "sector": debate_res.get("sector", "핵심 산업"),
                "score": score,
                "price": price,
                "qty": qty,
                "invest_amt": invest_amt,
                "weight_pct": round((invest_amt / max(0.01, budget)) * 100, 1),
                "no_loss_breakeven_price": no_loss_breakeven_price,
                "stop_price": stop_price,
                "target_1": target_1,
                "target_2": target_2,
                "max_loss_amt": max_loss_amt,
                "expected_profit_amt": expected_tp2_amt,
                "reward_risk": rr_ratio,
                "donchian_rule": item.get("donchian_entry_rule", "🐢 돈치안 20일선 돌파 우선매수"),
                "above_ma20": item.get("above_ma20", True),
                "donchian_channel_breakout": item.get("donchian_channel_breakout", False),
                "debate_verdict": debate_res["verdict_summary"],
                "bull_score": debate_res["bull_total_score"],
                "bear_score": debate_res["bear_total_score"],
                "debate_rounds": debate_res["rounds"],
                "reasons": item["reasons"],
            })
            if len(plan) >= max_positions:
                break
        return plan

    def execute_cycle(self, force_even_if_closed: bool = False, cached_candidates: list[dict] | None = None) -> dict:
        with _STATE_LOCK:
            state = load_agent_state()
        now = datetime.now(KST)
        now_est = datetime.now(EST)
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        today_str = now_est.strftime("%Y%m%d")
        state["last_run_at"] = now_str

        hm_est = now_est.hour * 100 + now_est.minute
        if 800 <= hm_est < 930 and self.premarket_prepared_date != today_str and not force_even_if_closed:
            prep_msg = self.prepare_morning_session()
            return {"status": "PREPARED", "message": prep_msg}

        mkt_open, mkt_msg = is_krx_market_open()
        if not mkt_open and not force_even_if_closed and not state.get("dry_run"):
            snap_cur = state.get("last_kis_balance_snapshot") or {}
            today_iso_str = now.strftime("%Y-%m-%d")
            if self.kis.is_configured and self.kis.cano and (
                snap_cur.get("snapshot_date") != today_iso_str
                or (time.time() - self._last_offhours_sync_ts >= 60.0)
            ):
                try:
                    self.sync_live_kis_snapshot(state, sync_executions=True)
                except Exception:
                    pass
            state["last_status_msg"] = f"대기 중 ({mkt_msg})"
            with _STATE_LOCK:
                save_agent_state(state)
            return {"status": "SKIPPED", "message": state["last_status_msg"]}

        dry_run = bool(state.get("dry_run", False))
        init_principal = float(state.get("initial_principal", 1000.0) or 1000.0)
        if init_principal > 50_000:
            init_principal = round(init_principal / 1380.0, 2)
        total_budget = float(state.get("total_budget", init_principal) or init_principal)
        if total_budget > 50_000:
            total_budget = round(total_budget / 1380.0, 2)
        positions_meta = state.setdefault("positions_meta", {})

        macro_info = self.macro_analyzer.get_global_and_domestic_market_regime()
        state["last_macro_regime"] = macro_info.get("regime", "")
        state["last_macro_score"] = macro_info.get("macro_score", 50.0)

        deposit = total_budget
        holdings = []
        if self.kis.is_configured and self.kis.cano and not dry_run:
            try:
                bal = self.kis.get_balance()
                d2_dep = round(float(bal.get("d2_deposit", 0.0)), 2)
                ord_cash = round(float(bal.get("orderable_cash", 0.0)), 2)
                has_margin = bool(bal.get("has_margin_debt", False))
                deposit = ord_cash if (d2_dep > 0 and not has_margin and ord_cash > 0) else 0.0
                total_eval = round(float(bal.get("total_eval_amount", 0.0)), 2)
                settled_net = round(float(bal.get("settled_net_asset", 0.0)), 2)
                holdings = bal.get("holdings", [])
                holdings_eval = round(sum(
                    float(h.get("eval_amount", 0.0)) or (int(h.get("qty", 0)) * float(h.get("current_price", 0.0)))
                    for h in holdings
                ), 2)
                live_capital = settled_net if settled_net >= 100.0 else (total_eval if total_eval >= 100.0 else max(total_eval, deposit + holdings_eval))
                if live_capital >= 100.0:
                    total_budget = live_capital
                    state["total_budget"] = live_capital
                state["last_kis_balance_snapshot"] = {
                    "configured": True,
                    "snapshot_date": now.strftime("%Y-%m-%d"),
                    "updated_at": now_str,
                    "deposit": round(float(bal.get("deposit", 0.0)), 2),
                    "orderable_cash": deposit,
                    "has_margin_debt": has_margin,
                    "d0_deposit": round(float(bal.get("d0_deposit", bal.get("deposit", 0.0))), 2),
                    "d2_deposit": d2_dep,
                    "holdings_eval_amount": round(float(bal.get("holdings_eval_amount", holdings_eval)), 2),
                    "ctrp_stock_eval_amount": round(float(bal.get("ctrp_stock_eval_amount", 0.0)), 2),
                    "ctrp_stock_purchase_amount": round(float(bal.get("ctrp_stock_purchase_amount", 0.0)), 2),
                    "ctrp_stock_profit_loss": round(float(bal.get("ctrp_stock_profit_loss", 0.0)), 2),
                    "total_purchase_amount": round(float(bal.get("total_purchase_amount", 0.0)), 2),
                    "total_eval": round(float(bal.get("total_eval_amount", live_capital)), 2),
                    "settled_net_asset": settled_net,
                    "total_profit_loss": round(float(bal.get("total_profit_loss", 0.0)), 2),
                    "total_profit_rate": float(bal.get("total_profit_rate", 0.0)),
                    "fx_rate": float(bal.get("fx_rate", 1380.0)),
                    "holdings": holdings,
                }
            except Exception as e:
                msg = f"잔고 조회 오류: {e}"
                state["last_status_msg"] = msg
                with _STATE_LOCK:
                    save_agent_state(state)
                return {"status": "ERROR", "message": msg}
            shared_exec_info = self.kis.get_today_executions()
        else:
            for tk, meta in list(positions_meta.items()):
                if meta.get("sim_qty", 0) > 0:
                    cur_p = float(meta.get("last_price", meta["entry_price"]))
                    if self.kis.is_configured:
                        try:
                            cur_p = float(self.kis.get_current_price(tk)["current_price"])
                        except Exception:
                            pass
                    avg_p = float(meta["entry_price"])
                    pnl_rt = round(((cur_p - avg_p) / avg_p) * 100, 2) if avg_p > 0 else 0.0
                    holdings.append({
                        "ticker": tk,
                        "name": meta.get("name", tk),
                        "qty": int(meta["sim_qty"]),
                        "avg_price": avg_p,
                        "current_price": cur_p,
                        "profit_rate": pnl_rt,
                    })
            spent = round(sum(float(h["qty"] * h["avg_price"]) for h in holdings), 2)
            deposit = round(max(0.0, total_budget - spent), 2)
            shared_exec_info = {
                "last_order_elapsed_sec": 999999.0,
                "last_buy_by_ticker": {},
                "last_sell_by_ticker": {},
                "today_sell_count_by_ticker": {},
                "stop_loss_sold_tickers": set(),
            }

        sizing = compute_dynamic_position_sizing(total_budget, initial_principal=init_principal)
        max_positions = sizing["max_positions"]
        state["max_positions"] = max_positions
        state["max_price_per_share"] = sizing["slot_budget"]

        sup_mandate = self.supreme_agent.enforce_pre_cycle_mandates(
            state=state,
            bal_snapshot=state.get("last_kis_balance_snapshot"),
            macro_info=macro_info,
        )
        if sup_mandate.get("margin_buy_locked") and not dry_run:
            deposit = 0.0
        elif not dry_run and sup_mandate.get("safe_orderable_cash") is not None:
            deposit = min(float(deposit), float(sup_mandate["safe_orderable_cash"]))

        sell_res = self.sell_agent.evaluate_and_execute_sells(
            holdings=holdings,
            state=state,
            macro_info=macro_info,
            deposit=deposit,
            shared_exec_info=shared_exec_info,
        )
        deposit = sell_res["deposit"]
        actions_taken = list(sell_res["actions_taken"])

        if sell_res["just_sold_tickers"] and not dry_run and self.kis.is_configured and self.kis.cano:
            shared_exec_info = self.kis.get_today_executions()

        buy_res = self.buy_agent.execute_buys_and_rotations(
            holdings=holdings,
            state=state,
            macro_info=macro_info,
            deposit=deposit,
            just_sold_tickers=sell_res["just_sold_tickers"],
            need_fresh_rotation_scan=sell_res["need_fresh_rotation_scan"],
            rotation_trigger_type=sell_res["rotation_trigger_type"],
            cached_candidates=cached_candidates,
            shared_exec_info=shared_exec_info,
        )
        actions_taken.extend(buy_res["actions_taken"])
        active_tickers = buy_res["active_tickers"]

        try:
            now_audit_ts = time.time()
            if actions_taken or self._last_perf_audit_snap is None or (now_audit_ts - self._last_perf_audit_ts >= 25.0):
                live_snap_override = state.get("last_kis_balance_snapshot") if isinstance(state.get("last_kis_balance_snapshot"), dict) else {
                    "configured": bool(self.kis.is_configured and self.kis.cano),
                    "deposit": deposit,
                    "total_eval": total_budget,
                    "holdings": [h for h in holdings if int(h.get("qty", 0)) > 0],
                }
                perf_snap = self.perf_audit_agent.get_comprehensive_performance_report(
                    state=state,
                    bal_override=live_snap_override,
                    fetch_kis_live=bool(actions_taken),
                )
                self._last_perf_audit_snap = perf_snap
                self._last_perf_audit_ts = now_audit_ts
            else:
                perf_snap = self._last_perf_audit_snap
            ar_s = perf_snap.get("account_return", {})
            dp_s = (perf_snap.get("daily_pnl") or {}).get("summary", {})
            ma_st = state.setdefault("multi_agent_status", {})
            ma_st["perf_audit_agent"] = {
                "pipeline_rank": 7,
                "status": "ACTIVE",
                "last_audit_at": datetime.now(KST).strftime("%H:%M:%S"),
                "total_account_return_pct": ar_s.get("total_account_return_pct", 0.0),
                "unrealized_return_pct": ar_s.get("unrealized_return_pct", 0.0),
                "today_realized_return_pct": dp_s.get("today_realized_return_pct", 0.0),
                "today_realized_pnl_amt": dp_s.get("today_realized_pnl_amt", 0.0),
                "cum_realized_pnl_amt": dp_s.get("cum_realized_pnl_amt", 0.0),
                "win_rate_pct": dp_s.get("win_rate_pct", 0.0),
                "msg": (
                    f"[7순위 정산] 총계좌수익률 {ar_s.get('total_account_return_pct', 0.0):+.2f}% "
                    f"(보유평가 {ar_s.get('unrealized_return_pct', 0.0):+.2f}% · 당일실현 {dp_s.get('today_realized_return_pct', 0.0):+.2f}% / "
                    f"${float(dp_s.get('today_realized_pnl_amt', 0.0)):+,.2f} · 승률 {dp_s.get('win_rate_pct', 0.0):.1f}%)"
                ),
            }
        except Exception:
            pass

        state["debate_logs"] = state.get("debate_logs", [])[:30]
        if actions_taken:
            state["last_status_msg"] = f"🇺🇸 7대 본부 AI × 21대 서브AI 실행 완료 ({now_str}): " + ", ".join(actions_taken)
        else:
            state["last_status_msg"] = (
                f"🇺🇸 7대 본부 AI × 21대 서브AI 감시 완료 ({now_str}): 보유 {len(active_tickers)}/{max_positions}종목 · "
                f"시황({macro_info.get('regime_code', 'NEUTRAL')})"
            )
        with _STATE_LOCK:
            save_agent_state(state)

        return {
            "status": "OK",
            "message": state["last_status_msg"],
            "actions": actions_taken,
        }


def ensure_background_daemon_running() -> bool:
    """
    로컬 Windows PC 환경에서 HTML(웹 브라우저)이 꺼져 있어도 미국주식 백그라운드 자동매매 데몬(auto_trader.py)이
    항상 살아있도록 확인하고, 실행 중이 아니면 pythonw.exe로 창 없이 즉시 기동합니다. (Lock Port: 58502)
    """
    if sys.platform != "win32":
        return False
    import socket
    import subprocess

    try:
        with socket.create_connection(("127.0.0.1", 58502), timeout=0.5):
            return True  # 이미 미국주식 백그라운드 데몬이 정상 작동 중
    except OSError:
        pass

    pyw = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Programs",
        "Python",
        "Python312",
        "pythonw.exe",
    )
    if not os.path.exists(pyw):
        pyw = sys.executable

    log_path = os.path.join(BASE_DIR, "scheduler_run.log")
    try:
        CREATE_NO_WINDOW = 0x08000000
        with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
            subprocess.Popen(
                [pyw, os.path.join(BASE_DIR, "auto_trader.py"), "--daemon"],
                cwd=BASE_DIR,
                stdout=lf,
                stderr=lf,
                creationflags=CREATE_NO_WINDOW,
            )
        return True
    except Exception:
        return False


if __name__ == "__main__":
    import socket

    if sys.stdout is None or sys.stderr is None:
        _daemon_log = open(os.path.join(BASE_DIR, "scheduler_run.log"), "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = _daemon_log
        if sys.stderr is None:
            sys.stderr = _daemon_log
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    # 단일 인스턴스 잠금 (미국주식 에이전트 전용 포트 58502 - 한국주식 58501과 완전 분리!)
    _lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _lock_socket.bind(("127.0.0.1", 58502))
        _lock_socket.listen(1)
    except OSError:
        print("[INFO] KIS US Swing Auto-Trader 백그라운드 데몬이 이미 실행 중입니다. (Port 58502 중복 실행 방지)")
        sys.exit(0)

    is_scheduled_mode = "--scheduled" in sys.argv or "--daemon" in sys.argv
    print("================================================================================")
    print(" [KIS US Stock (NASDAQ/NYSE) 7-Parent Agent × 21-Sub-Agent AI] Daemon Started (58502)")
    print("  - [1순위] 🛡️ SellRiskGuardianAgent      (3 Sub-Agents: 무손실보호·당일청산 / 4단래칫익절 / 미국지정가그물망)")
    print("  - [2순위] 🌍🔥 NewsTrendCatalystAgent   (3 Sub-Agents: 나스닥·SOX시황예측 / 1X인버스·섹터ETF / 월가어닝호재)")
    print("  - [3순위] 🔭 AlphaScannerAgent          (3 Sub-Agents: 시총$2B+·1XETF수집 / 거래량Top50 / 기관·스마트머니수급)")
    print("  - [4순위] 🌋 BottomVolumeBreakoutAgent  (3 Sub-Agents: 스텔스세력매집 / 52주바닥대량거래 / 돈치안·미너비니VCP)")
    print("  - [5순위] ⚡ UltraScalpingMomentumAgent (3 Sub-Agents: 🇫🇷듀퐁박스권·중간선 / 내부매수압력 / 가짜돌파차단)")
    print("  - [6순위] 🔄 SmartBuyRotationAgent      (3 Sub-Agents: USD 3/4/6동적분할 / 무손실스캘핑매도·교체 / 3차심층토론)")
    print("  - [7순위] 📊 AccountPerformanceAuditAgent (3 Sub-Agents: USD총계좌수익률 / 일별수익실현원장 / 매매로그감사)")
    print("================================================================================")

    agent = SwingAutoTraderAgent()
    last_prep_date = None

    def _async_scanner_worker():
        while True:
            try:
                now_est = datetime.now(EST)
                hm_est = now_est.hour * 100 + now_est.minute
                cfg_t = load_agent_state()
                # 미국 프리마켓(04:00 EST) ~ 정규장 마감(16:05 EST) 또는 초기 캐시가 비어 있을 때 1분 주기 스캔
                if (now_est.weekday() < 5 and 400 <= hm_est <= 1605) or not agent.scanner_agent.latest_candidates:
                    t_s = time.perf_counter()
                    init_p_t = float(cfg_t.get("initial_principal", 1000.0) or 1000.0)
                    sizing_t = compute_dynamic_position_sizing(float(cfg_t.get("total_budget", init_p_t)), initial_principal=init_p_t)
                    slot_b = sizing_t["slot_budget"]
                    max_p = slot_b
                    min_cap = int(cfg_t.get("min_market_cap", 2_000_000_000))
                    cands = agent.scanner_agent.scan_and_update_pool(
                        max_price_per_share=max_p,
                        min_market_cap=min_cap,
                    )
                    el = time.perf_counter() - t_s
                    total_all = len(agent.scanner_agent.latest_candidates)
                    print(
                        f"[{datetime.now(KST).strftime('%H:%M:%S')} KST / {now_est.strftime('%H:%M:%S')} EST] "
                        f"[🔭1분 미국전종목 분석AI] NASDAQ+NYSE 시총 $2B+ 모든 종목({total_all:,}개) 분석 완료 "
                        f"(슬롯예산 ${slot_b:,.2f} 부합: {len(cands):,}개, 소요: {el:.1f}초)",
                        flush=True,
                    )
                    wait_sec = max(5.0, float(cfg_t.get("scanner_interval_sec", 60)) - el)
                    time.sleep(wait_sec)
                else:
                    time.sleep(30)
            except Exception as e:
                print(f"[🔭미국주식 검색전담AI 예외] {e}", flush=True)
                time.sleep(30)

    scanner_thread = threading.Thread(target=_async_scanner_worker, daemon=True, name="USAlphaScannerAgentThread")
    scanner_thread.start()

    try:
        init_msg = agent.prepare_morning_session()
        last_prep_date = datetime.now(EST).strftime("%Y-%m-%d")
        print(f"[{datetime.now(KST).strftime('%H:%M:%S')}] {init_msg}", flush=True)
    except Exception as e:
        print(f"[{datetime.now(KST).strftime('%H:%M:%S')}] 초기 준비 예외(무시 후 계속): {e}", flush=True)

    while True:
        now_kst = datetime.now(KST)
        now_est = datetime.now(EST)
        hm_est = now_est.hour * 100 + now_est.minute
        today_est_str = now_est.strftime("%Y-%m-%d")

        if now_est.weekday() < 5 and 800 <= hm_est < 930 and last_prep_date != today_est_str:
            try:
                prep_msg = agent.prepare_morning_session()
                last_prep_date = today_est_str
                print(f"[{now_kst.strftime('%H:%M:%S')}] {prep_msg}", flush=True)
            except Exception as e:
                print(f"[{now_kst.strftime('%H:%M:%S')}] 미국장 장전 준비 오류: {e}", flush=True)

        st_cfg = load_agent_state()
        if st_cfg.get("enabled"):
            if now_est.weekday() < 5 and 930 <= hm_est <= 1600:
                try:
                    result = agent.execute_cycle()
                    if result.get("actions"):
                        print(f"[{now_kst.strftime('%H:%M:%S')}] ⚡ Action: {result['message']}", flush=True)
                except Exception as e:
                    print(f"[{now_kst.strftime('%H:%M:%S')}] Cycle Error: {e}", flush=True)
                time.sleep(max(5, int(st_cfg.get("sell_guard_interval_sec", 10))))
                continue
        else:
            print(f"[{now_kst.strftime('%H:%M:%S')}] Safety Switch OFF (Standby)", flush=True)

        time.sleep(max(15, int(st_cfg.get("check_interval_sec", 30))))

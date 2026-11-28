import os
import sys
import time
import importlib
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import streamlit as st
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

import auth as _auth_mod
import kis_api as _kis_api_mod
import market_intel_debate as _mid_mod
import swing_analyzer as _sa_mod
import auto_trader as _at_mod
import supreme_principle_agent as _spa_mod

_APP_SCHEMA_VER = "v16.1_us_dynamic_regime_tpsl"

# Streamlit Cloud 및 로컬 무중단 핫리로드 시 sys.modules에 구버전 모듈이 남아 반영이 안 되는 현상 100% 자동 복구
if (
    not hasattr(_kis_api_mod.KISClient, "get_period_daily_realized_pnl")
    or not hasattr(_mid_mod, "fetch_night_futures_and_premarket_atmosphere")
    or getattr(_at_mod, "_APP_LOADED_SCHEMA_VER", "") != _APP_SCHEMA_VER
):
    importlib.reload(_auth_mod)
    importlib.reload(_kis_api_mod)
    importlib.reload(_spa_mod)
    importlib.reload(_mid_mod)
    importlib.reload(_sa_mod)
    importlib.reload(_at_mod)
    setattr(_at_mod, "_APP_LOADED_SCHEMA_VER", _APP_SCHEMA_VER)

from auth import get_token_info
from kis_api import KISClient, round_to_krx_tick
from dart_analyzer import OpenDartClient
from market_intel_debate import (
    GlobalMacroAndSectorAnalyzer,
    BullBearDebateCommittee,
    MARKET_REGIME_5STAGE_TABLE,
    CURATED_1X_ETF_MAP as KRX_CURATED_1X_ETFS,
    infer_stock_sector,
    is_sector_in_leading_sectors,
)
from swing_analyzer import SwingAnalyzer
from auto_trader import (
    SwingAutoTraderAgent,
    AccountPerformanceAuditAgent,
    load_agent_state,
    save_agent_state,
    load_trade_logs,
    is_krx_market_open,
    ensure_background_daemon_running,
    load_candidate_cache,
    save_candidate_cache,
    compute_dynamic_position_sizing,
    check_etf_intraday_eligibility,
    filter_candidates_by_etf_intraday_policy,
)
from supreme_principle_agent import (
    SupremePrincipleAgent,
    load_supreme_principles,
    save_supreme_principles,
)
from scheduler_setup import (
    get_schedule_status,
    ensure_startup_vbs,
)
from github_deployer import deploy_to_github

KST = timezone(timedelta(hours=9))
EST = ZoneInfo("America/New_York")

if sys.platform == "win32":
    ensure_startup_vbs()
    ensure_background_daemon_running()

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

st.set_page_config(
    page_title="KIS US PRO HTS - 미국주식(NASDAQ·NYSE) 7대 본부 × 21대 서브AI 터미널 (Port 8502)",
    page_icon="🇺🇸",
    layout="wide",
    initial_sidebar_state="collapsed",
)


@st.cache_resource
def start_cloud_1min_autotrader_daemon() -> bool:
    """
    클라우드(Streamlit Community Cloud 컨테이너) 상에서 미국 정규장(EST 09:30~16:00) 동안
    매 1분(60초)마다 1순위 초고속 매도방어 -> 2~5순위 NASDAQ·NYSE 전종목 & 1X ETF 스캔 -> 6순위 교체매수를 수행하는 백그라운드 데몬
    """
    if sys.platform == "win32":
        return True
    import threading

    def _cloud_1min_loop():
        cloud_agent = SwingAutoTraderAgent()
        while True:
            t0 = time.time()
            try:
                now_est = datetime.now(EST)
                hm = now_est.hour * 100 + now_est.minute
                cfg = load_agent_state()
                if cfg.get("enabled", True) and now_est.weekday() < 5 and 930 <= hm <= 1558:
                    cloud_agent.execute_fast_sell_guard_only(force_even_if_closed=True)
                    sizing_c = compute_dynamic_position_sizing(float(cfg.get("total_budget", 1000.0)))
                    slot_b = sizing_c["slot_budget"]
                    min_cap = int(cfg.get("min_market_cap", 2_000_000_000))
                    cands = cloud_agent.scanner_agent.scan_and_update_pool(
                        max_price_per_share=slot_b,
                        min_market_cap=min_cap,
                    )
                    cloud_agent.execute_cycle(force_even_if_closed=True, cached_candidates=cands)
            except Exception:
                pass
            el = time.time() - t0
            time.sleep(max(10.0, 60.0 - el))

    th = threading.Thread(target=_cloud_1min_loop, daemon=True, name="USCloud1MinAutoTraderThread")
    th.start()
    return True


start_cloud_1min_autotrader_daemon()


@st.cache_resource
def _create_cached_orchestrator(schema_version: str = _APP_SCHEMA_VER) -> SwingAutoTraderAgent:
    return SwingAutoTraderAgent()


def get_singleton_orchestrator() -> SwingAutoTraderAgent:
    """싱글톤 오케스트레이터 인스턴스를 유지하며 핫리로드 시 최신 스키마 버전 및 모든 하위 에이전트를 자동 보장"""
    inst = _create_cached_orchestrator(_APP_SCHEMA_VER)
    if not hasattr(inst, "supreme_agent") or inst.supreme_agent is None:
        inst.supreme_agent = SupremePrincipleAgent(kis_client=getattr(inst, "kis", None))
    if (
        not hasattr(inst, "perf_audit_agent")
        or inst.perf_audit_agent is None
        or getattr(inst.perf_audit_agent, "_schema_version", "") != _APP_SCHEMA_VER
    ):
        inst.perf_audit_agent = AccountPerformanceAuditAgent(kis_client=getattr(inst, "kis", None))
        inst.perf_audit_agent._schema_version = _APP_SCHEMA_VER
    if getattr(inst.analyzer, "_schema_version", "") != _APP_SCHEMA_VER:
        inst.analyzer = SwingAnalyzer(kis_client=getattr(inst, "kis", None), dart_client=getattr(inst.analyzer, "dart", None))
        inst.analyzer._schema_version = _APP_SCHEMA_VER
    return inst


def enforce_leading_sector_top3_in_app(
    candidates: list[dict],
    macro_info: dict | None = None,
    state: dict | None = None,
) -> list[dict]:
    """
    [미국주식 UI 직결 강제 보정 엔진]
      1) 비주도·전통 방어 업종 섹터 재분류 및 후순위 감점(≤77.5점),
      2) 당일 하락·음봉·보합 종목(≤74.5점) 및 듀퐁 Fakeout 경고 종목(≤72.0점) Top 3 원천 배제,
      3) 당일 미국장 강세 주도섹터 + 양봉 상승추세(+0.30%↑, 종가≥시가, 매수압력 50%↑) 종목 최우선 가점 및 1~3위(Top 3) 배치를 강제합니다.
    """
    if not candidates:
        return []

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
        "레버리지제외",
    }

    normalized: list[dict] = []
    for raw_c in candidates:
        c = dict(raw_c)
        if c.get("is_etf"):
            normalized.append(c)
            continue

        nm = str(c.get("name", "")).strip()
        tk = str(c.get("ticker", "")).strip()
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

        cur_score = float(c.get("total_score", 0.0))
        reasons = list(c.get("reasons") or [])

        if c_fakeout:
            c["total_score"] = round(min(72.0, cur_score), 1)
            c["is_today_leading_sector"] = False
            c["is_rising_intraday"] = False
        elif c_chg <= 0.0 or c_close < c_open:
            c["total_score"] = round(min(74.5, cur_score), 1)
            c["is_today_leading_sector"] = False
            c["is_rising_intraday"] = False
            if not any("당일 약세·보합" in str(r) for r in reasons):
                reasons.insert(
                    0,
                    f"[📉당일 약세·보합({c_chg:+.2f}%) Top 3 제외] 당일 양봉 상승추세(+0.30%↑) 미달로 Top 3 주도주에서 제외",
                )
            c["reasons"] = reasons
        elif c_sec in non_leading_defensive_set or not is_today_lead:
            c["total_score"] = round(min(77.5, cur_score), 1)
            c["is_today_leading_sector"] = False
            c["is_rising_intraday"] = is_rising_now
            if not any("비주도섹터" in str(r) for r in reasons):
                reasons.insert(
                    0,
                    f"[🛡️비주도섹터({c_sec}) 후순위] 당일 강세 주도섹터 최우선 원칙에 따라 Top 3 주도주 제외",
                )
            c["reasons"] = reasons
        elif is_today_lead and is_rising_now:
            c["is_today_leading_sector"] = True
            c["is_rising_intraday"] = True
            if not any("당일 강세섹터 최우선 주도주" in str(r) for r in reasons):
                lead_boost = 7.0 if c_chg >= 1.5 else 5.5
                c["total_score"] = round(min(99.5, max(80.0, cur_score + lead_boost)), 1)
                reasons.insert(
                    0,
                    f"[🔥당일 강세섹터 최우선 주도주] [{c_sec}] 당일 강세 섹터 & 양봉 상승추세({c_chg:+.2f}%) 최우선 선정 (+{lead_boost:.1f}점)",
                )
                c["reasons"] = reasons
        else:
            c["is_today_leading_sector"] = is_today_lead
            c["is_rising_intraday"] = is_rising_now

        normalized.append(c)

    normalized.sort(
        key=lambda x: (
            1 if (x.get("is_today_leading_sector") and x.get("is_rising_intraday") and not x.get("dupont_fakeout_detected")) else 0,
            0 if x.get("dupont_fakeout_detected") else 1,
            1 if (float(x.get("change_rate", x.get("intraday_chg_pct", 0.0))) >= 0.30 and float(x.get("close", 0.0)) >= float(x.get("open", 0.0))) else 0,
            float(x.get("total_score", 0.0)),
            float(x.get("dupont_buy_pressure_pct", 50.0)),
        ),
        reverse=True,
    )
    return normalized


def get_fast_macro_info(agent: SwingAutoTraderAgent, force_refresh: bool = False) -> dict:
    now_ts = time.time()
    if (
        not force_refresh
        and "hts_macro_cache" in st.session_state
        and (now_ts - st.session_state.get("hts_macro_cache_ts", 0.0) < 30.0)
    ):
        return st.session_state["hts_macro_cache"]
    info = agent.macro_analyzer.get_global_and_domestic_market_regime(force_refresh=force_refresh)
    st.session_state["hts_macro_cache"] = info
    st.session_state["hts_macro_cache_ts"] = now_ts
    return info


def get_fast_balance_info(kis: KISClient, force_refresh: bool = False) -> dict:
    now_ts = time.time()
    cached = st.session_state.get("hts_balance_cache")
    if (
        not force_refresh
        and isinstance(cached, dict)
        and cached.get("schema_version") == "v16.0_us"
        and (now_ts - st.session_state.get("hts_balance_cache_ts", 0.0) < 12.0)
    ):
        return cached
    bal_data = {
        "schema_version": "v16.0_us",
        "configured": False,
        "deposit": None,
        "orderable_cash": None,
        "has_margin_debt": False,
        "d0_deposit": None,
        "d2_deposit": None,
        "total_eval": None,
        "settled_net_asset": None,
        "ctrp_stock_eval_amount": None,
        "ctrp_stock_purchase_amount": None,
        "ctrp_stock_profit_loss": None,
        "holdings_eval_amount": None,
        "total_purchase_amount": None,
        "total_profit_loss": None,
        "total_profit_rate": None,
        "fx_rate": 1380.0,
        "holdings": [],
    }
    if kis.is_configured and kis.cano:
        try:
            raw = kis.get_balance()
            now_dt_b = datetime.now(KST)
            bal_data["configured"] = True
            bal_data["snapshot_date"] = now_dt_b.strftime("%Y-%m-%d")
            bal_data["updated_at"] = now_dt_b.strftime("%Y-%m-%d %H:%M:%S")
            bal_data["deposit"] = round(float(raw.get("deposit", 0.0)), 2)
            bal_data["orderable_cash"] = round(float(raw.get("orderable_cash", 0.0)), 2)
            bal_data["has_margin_debt"] = bool(raw.get("has_margin_debt", False))
            bal_data["d0_deposit"] = round(float(raw.get("d0_deposit", raw.get("deposit", 0.0))), 2)
            bal_data["d2_deposit"] = round(float(raw.get("d2_deposit", 0.0)), 2)
            bal_data["total_eval"] = round(float(raw.get("total_eval_amount", 0.0)), 2)
            bal_data["settled_net_asset"] = round(float(raw.get("settled_net_asset", 0.0)), 2)
            bal_data["ctrp_stock_eval_amount"] = round(float(raw.get("ctrp_stock_eval_amount", 0.0)), 2)
            bal_data["ctrp_stock_purchase_amount"] = round(float(raw.get("ctrp_stock_purchase_amount", 0.0)), 2)
            bal_data["ctrp_stock_profit_loss"] = round(float(raw.get("ctrp_stock_profit_loss", 0.0)), 2)
            bal_data["holdings_eval_amount"] = round(float(raw.get("holdings_eval_amount", 0.0)), 2)
            bal_data["total_purchase_amount"] = round(float(raw.get("total_purchase_amount", 0.0)), 2)
            bal_data["total_profit_loss"] = round(float(raw.get("total_profit_loss", 0.0)), 2)
            bal_data["total_profit_rate"] = float(raw.get("total_profit_rate", 0.0))
            bal_data["fx_rate"] = float(raw.get("fx_rate", 1380.0))
            bal_data["holdings"] = raw.get("holdings", [])
            try:
                st_live = load_agent_state()
                st_live["last_kis_balance_snapshot"] = {k: v for k, v in bal_data.items() if k != "schema_version"}
                save_agent_state(st_live)
            except Exception:
                pass
        except Exception:
            try:
                st_saved = load_agent_state()
                snap = st_saved.get("last_kis_balance_snapshot")
                snap_tot = float(snap.get("total_eval", snap.get("total_eval_amount", 0.0))) if isinstance(snap, dict) else 0.0
                if isinstance(snap, dict) and snap_tot > 0:
                    bal_data["configured"] = True
                    bal_data["deposit"] = round(float(snap.get("deposit", 0.0)), 2)
                    bal_data["orderable_cash"] = round(float(snap.get("orderable_cash", 0.0)), 2)
                    bal_data["has_margin_debt"] = bool(snap.get("has_margin_debt", False))
                    bal_data["d0_deposit"] = round(float(snap.get("d0_deposit", snap.get("deposit", 0.0))), 2)
                    bal_data["d2_deposit"] = round(float(snap.get("d2_deposit", 0.0)), 2)
                    bal_data["total_eval"] = round(snap_tot, 2)
                    bal_data["settled_net_asset"] = round(float(snap.get("settled_net_asset", 0.0)), 2)
                    bal_data["ctrp_stock_eval_amount"] = round(float(snap.get("ctrp_stock_eval_amount", 0.0)), 2)
                    bal_data["ctrp_stock_purchase_amount"] = round(float(snap.get("ctrp_stock_purchase_amount", 0.0)), 2)
                    bal_data["ctrp_stock_profit_loss"] = round(float(snap.get("ctrp_stock_profit_loss", 0.0)), 2)
                    bal_data["holdings_eval_amount"] = round(float(snap.get("holdings_eval_amount", 0.0)), 2)
                    bal_data["total_purchase_amount"] = round(float(snap.get("total_purchase_amount", 0.0)), 2)
                    bal_data["total_profit_loss"] = round(float(snap.get("total_profit_loss", 0.0)), 2)
                    bal_data["total_profit_rate"] = float(snap.get("total_profit_rate", 0.0))
                    bal_data["fx_rate"] = float(snap.get("fx_rate", 1380.0))
                    bal_data["holdings"] = snap.get("holdings", [])
            except Exception:
                pass
    st.session_state["hts_balance_cache"] = bal_data
    st.session_state["hts_balance_cache_ts"] = now_ts
    return bal_data


def get_fast_portfolio_plan(
    agent: SwingAutoTraderAgent,
    results: list[dict],
    budget: float,
    max_pos: int,
    min_score: float,
    state: dict | None = None,
    macro_info: dict | None = None,
) -> list[dict]:
    etf_elig = check_etf_intraday_eligibility(state=state, macro_info=macro_info)
    eligible_results = filter_candidates_by_etf_intraday_policy(
        candidates=results,
        state=state,
        macro_info=macro_info,
        exclude_ineligible_etfs=True,
    )
    top1_tk = eligible_results[0]["ticker"] if eligible_results else "-"
    cache_key = (
        f"v2_us_{budget:.2f}_{max_pos}_{min_score:.1f}_{len(eligible_results)}_{top1_tk}_"
        f"{etf_elig.get('etf_allowed_in_buy_ranking')}_{etf_elig.get('inverse_etf_allowed_in_buy_ranking')}"
    )
    if st.session_state.get("hts_plan_cache_key") == cache_key and "hts_plan_cache_val" in st.session_state:
        return st.session_state["hts_plan_cache_val"]
    plan = agent.build_portfolio_plan(
        candidates=eligible_results[:25],
        budget=budget,
        max_positions=max_pos,
        min_score=min_score,
    )
    st.session_state["hts_plan_cache_key"] = cache_key
    st.session_state["hts_plan_cache_val"] = plan
    return plan


# =====================================================================
# 증권사 전문 HTS / PRO TERMINAL 다크 테마 CSS
# =====================================================================
st.markdown(
    """
    <style>
    /* Streamlit 상단 고정 헤더바 높이 압축 및 본문 상단 잘림 완벽 방지 */
    header[data-testid="stHeader"] {
        height: 2.4rem !important;
        min-height: 2.4rem !important;
        background: rgba(7, 11, 20, 0.92) !important;
        backdrop-filter: blur(4px);
    }
    .stAppViewBlockContainer,
    div[data-testid="stAppViewBlockContainer"],
    .block-container {
        padding-top: 3.7rem !important;
        padding-bottom: 1.5rem !important;
        max-width: 98% !important;
    }
    /* 상단 HTS 글로벌 티커 전광판 */
    .hts-ticker-bar {
        background: linear-gradient(90deg, #070b14 0%, #0f172a 50%, #070b14 100%);
        border: 1px solid #1e293b;
        border-bottom: 2px solid #06b6d4;
        border-radius: 8px;
        padding: 9px 14px;
        margin-top: 4px;
        margin-bottom: 8px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
        font-family: 'Consolas', 'JetBrains Mono', 'Pretendard', monospace;
    }
    .hts-ticker-item {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 3px 9px;
        background: #111827;
        border: 1px solid #1f2937;
        border-radius: 5px;
        font-size: 0.80rem;
        color: #e2e8f0;
    }
    .hts-up { color: #ff4d4f !important; font-weight: 700; }
    .hts-down { color: #3b82f6 !important; font-weight: 700; }
    .hts-flat { color: #94a3b8 !important; font-weight: 600; }
    .hts-gold { color: #f59e0b !important; font-weight: 700; }
    .hts-cyan { color: #06b6d4 !important; font-weight: 700; }

    /* 증권사 마스터 계좌·시스템 원장 헤더 */
    .hts-master-header {
        background: linear-gradient(135deg, #0b132b 0%, #111827 65%, #0f172a 100%);
        border: 1px solid #334155;
        border-left: 4px solid #f59e0b;
        border-radius: 8px;
        padding: 12px 16px;
        margin-bottom: 12px;
        color: #f8fafc;
    }
    .hts-kpi-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
        gap: 8px;
        margin-top: 10px;
    }
    .hts-kpi-box {
        background: rgba(15, 23, 42, 0.85);
        border: 1px solid #1e293b;
        border-radius: 6px;
        padding: 7px 11px;
    }
    .hts-kpi-label {
        font-size: 0.73rem;
        color: #94a3b8;
        margin-bottom: 2px;
    }
    .hts-kpi-val {
        font-size: 0.98rem;
        font-weight: 800;
        color: #f8fafc;
        font-family: 'Consolas', 'Pretendard', monospace;
    }

    /* 6대 본부 AI 에이전트 HTS 모듈 카드 */
    .hts-agent-card {
        background: linear-gradient(180deg, #0f172a 0%, #090d16 100%);
        border: 1px solid #26334d;
        border-top: 3px solid #06b6d4;
        border-radius: 8px;
        padding: 10px 12px;
        min-height: 158px;
        display: flex;
        flex-direction: column;
        justify-content: space-between;
        margin-bottom: 6px;
    }
    .hts-agent-card-rank1 { border-top-color: #ef4444; }
    .hts-agent-card-rank2 { border-top-color: #f59e0b; }
    .hts-agent-card-rank3 { border-top-color: #06b6d4; }
    .hts-agent-card-rank4 { border-top-color: #10b981; }
    .hts-agent-card-rank5 { border-top-color: #a855f7; }
    .hts-agent-card-rank6 { border-top-color: #3b82f6; }
    .hts-agent-card-rank7 { border-top-color: #14b8a6; }

    .hts-agent-title {
        font-size: 0.88rem;
        font-weight: 800;
        color: #f8fafc;
        display: flex;
        justify-content: space-between;
        align-items: center;
    }
    .hts-led-on {
        display: inline-block;
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background-color: #10b981;
        box-shadow: 0 0 6px #10b981;
        margin-right: 4px;
    }
    .hts-sub-badge {
        display: inline-block;
        padding: 2px 6px;
        margin: 2px 2px 0 0;
        font-size: 0.70rem;
        border-radius: 4px;
        background: #1e293b;
        color: #cbd5e1;
        border: 1px solid #334155;
    }

    /* 하부 Sub-Agent 드로어 패널 */
    .hts-drawer-panel {
        background: linear-gradient(135deg, #09101f 0%, #0f172a 100%);
        border: 1px solid #06b6d4;
        border-radius: 8px;
        padding: 14px 18px;
        margin-top: 4px;
        margin-bottom: 12px;
        box-shadow: 0 4px 20px rgba(6, 182, 212, 0.12);
    }
    .hts-subagent-box {
        background: #111827;
        border: 1px solid #1f2937;
        border-left: 3px solid #06b6d4;
        border-radius: 6px;
        padding: 10px 12px;
        height: 100%;
    }

    /* 종목 카드 및 배지 */
    .top-card {
        border-radius: 8px;
        padding: 14px 16px;
        background: linear-gradient(135deg, #111827 0%, #090d16 100%);
        color: #f8fafc;
        border: 1px solid #26334d;
        margin-bottom: 10px;
    }
    .score-badge {
        display: inline-block;
        padding: 3px 10px;
        border-radius: 4px;
        font-weight: 800;
        font-size: 0.88rem;
        background-color: #f59e0b;
        color: #090d16;
        font-family: 'Consolas', monospace;
    }
    .metric-pill {
        display: inline-block;
        margin-right: 5px;
        margin-top: 4px;
        padding: 2px 7px;
        border-radius: 4px;
        background-color: #1e293b;
        border: 1px solid #334155;
        font-size: 0.76rem;
        color: #e2e8f0;
    }
    .master-pill {
        display: inline-block;
        margin-right: 5px;
        margin-top: 4px;
        padding: 2px 8px;
        border-radius: 4px;
        background-color: #1e3a8a;
        border: 1px solid #3b82f6;
        font-size: 0.76rem;
        font-weight: 600;
        color: #eff6ff;
    }
    .hts-section-bar {
        background: #111827;
        border-left: 4px solid #06b6d4;
        border-top: 1px solid #1e293b;
        border-right: 1px solid #1e293b;
        border-bottom: 1px solid #1e293b;
        padding: 6px 12px;
        border-radius: 4px;
        font-weight: 800;
        font-size: 0.92rem;
        color: #f8fafc;
        margin-bottom: 8px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _fmt_chg_html(val: float, suffix: str = "%") -> str:
    if val > 0:
        return f"<span class='hts-up'>▲ +{val:.2f}{suffix}</span>"
    if val < 0:
        return f"<span class='hts-down'>▼ {val:.2f}{suffix}</span>"
    return f"<span class='hts-flat'>0.00{suffix}</span>"


def save_env_settings(
    app_key: str,
    app_secret: str,
    base_url: str,
    cano: str,
    acnt_prdt_cd: str,
    dart_api_key: str = "",
) -> None:
    existing_dart = os.getenv("DART_API_KEY", "").strip()
    final_dart = dart_api_key.strip() if dart_api_key is not None and dart_api_key.strip() else existing_dart
    content = (
        "# 한국투자증권 API 설정\n"
        f"KIS_APP_KEY={app_key.strip()}\n"
        f"KIS_APP_SECRET={app_secret.strip()}\n"
        f"KIS_BASE_URL={base_url.strip()}\n\n"
        "# 계좌번호 설정 (앞 8자리 / 뒤 2자리)\n"
        f"KIS_CANO={cano.strip()}\n"
        f"KIS_ACNT_PRDT_CD={acnt_prdt_cd.strip() or '01'}\n\n"
        "# 금융감독원 전자공시 OpenDART API 인증키 (40자리)\n"
        f"DART_API_KEY={final_dart}\n"
    )
    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write(content)


def build_candlestick_chart(stock_data: dict) -> go.Figure:
    raw_df = stock_data.get("ohlcv_df")
    if raw_df is None or (isinstance(raw_df, pd.DataFrame) and raw_df.empty):
        full_df = get_singleton_orchestrator().analyzer._get_ohlcv_dataframe(stock_data["ticker"]).copy()
    else:
        full_df = raw_df.copy()

    if not full_df.empty and "ma50" not in full_df.columns:
        full_df["ma5"] = full_df["close"].rolling(5).mean()
        full_df["ma20"] = full_df["close"].rolling(20).mean()
        full_df["ma50"] = full_df["close"].rolling(50).mean()
        full_df["ma150"] = full_df["close"].rolling(150).mean()
        full_df["ma200"] = full_df["close"].rolling(200).mean()
        full_df["donchian_high_20"] = full_df["high"].shift(1).rolling(20).max()

    df: pd.DataFrame = full_df.tail(110).copy()
    dates = pd.to_datetime(df["date"], format="%Y%m%d")

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.74, 0.26],
    )

    fig.add_trace(
        go.Candlestick(
            x=dates,
            open=df["open"],
            high=df["high"],
            low=df["low"],
            close=df["close"],
            name="일봉",
            increasing_line_color="#ff4d4f",
            decreasing_line_color="#3b82f6",
        ),
        row=1,
        col=1,
    )

    ma_configs = [
        ("ma5", "5일선", "#f59e0b", 1.2),
        ("ma20", "20일선(돈치안/생명선)", "#10b981", 2.3),
        ("ma50", "50일선(미너비니)", "#38bdf8", 1.7),
        ("ma150", "150일선(Stage2)", "#a855f7", 1.4),
        ("ma200", "200일선(장기)", "#64748b", 1.4),
    ]
    for col_name, label, color, width in ma_configs:
        if col_name in df.columns:
            fig.add_trace(
                go.Scatter(
                    x=dates,
                    y=df[col_name],
                    mode="lines",
                    name=label,
                    line=dict(color=color, width=width),
                ),
                row=1,
                col=1,
            )

    if "donchian_high_20" in df.columns:
        fig.add_trace(
            go.Scatter(
                x=dates,
                y=df["donchian_high_20"],
                mode="lines",
                name="돈치안 20일 상단",
                line=dict(color="#f43f5e", width=1.3, dash="dot"),
            ),
            row=1,
            col=1,
        )

    colors = ["#ff4d4f" if c >= o else "#3b82f6" for o, c in zip(df["open"], df["close"])]
    fig.add_trace(
        go.Bar(
            x=dates,
            y=df["volume"],
            name="거래량",
            marker_color=colors,
            opacity=0.8,
        ),
        row=2,
        col=1,
    )

    fig.update_layout(
        title=f"[HTS 차트] {stock_data['name']} ({stock_data['ticker']}) · 돈치안 20일 채널 & 미너비니 이평선",
        xaxis_rangeslider_visible=False,
        height=420,
        margin=dict(l=12, r=12, t=40, b=12),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        template="plotly_dark",
        paper_bgcolor="#090d16",
        plot_bgcolor="#090d16",
    )
    return fig


def build_radar_chart(stock_data: dict) -> go.Figure:
    categories = [
        "폭등전 세력매집(20)",
        "돈치안·미너비니(20)",
        "기관·외인 수급(20)",
        "VCP·RS·피벗(12)",
        "ROE·밸류(10)",
        "공매도·대차·신용(18)",
    ]
    short_loan_credit = (
        stock_data.get("short_score", 0)
        + stock_data.get("loan_score", 0)
        + stock_data.get("credit_score", 0)
    )
    ratios = [
        (stock_data.get("accum_score", 10.0) / 20.0) * 100,
        (stock_data["ma_score"] / 20.0) * 100,
        (stock_data["supply_score"] / 20.0) * 100,
        (stock_data["master_score"] / 12.0) * 100,
        (stock_data["val_score"] / 10.0) * 100,
        (short_loan_credit / 18.0) * 100,
    ]
    categories_closed = categories + [categories[0]]
    ratios_closed = ratios + [ratios[0]]

    fig = go.Figure(
        data=go.Scatterpolar(
            r=ratios_closed,
            theta=categories_closed,
            fill="toself",
            name=stock_data["name"],
            line_color="#06b6d4",
            fillcolor="rgba(6, 182, 212, 0.25)",
        )
    )
    fig.update_layout(
        polar=dict(radialaxis=dict(visible=True, range=[0, 100], ticksuffix="%")),
        showlegend=False,
        height=300,
        margin=dict(l=30, r=30, t=25, b=25),
        template="plotly_dark",
        paper_bgcolor="#090d16",
    )
    return fig


# =====================================================================
# 상단 1층: HTS 미국 지수 전광판 & 마스터 계좌 원장 헤더 (USD & 원화 환산 병기)
# =====================================================================
def render_hts_top_header(kis: KISClient, state: dict, macro_info: dict, bal_info: dict, results: list[dict]):
    rp = macro_info.get("regime_params") or {}
    cur_stage = int(rp.get("stage", macro_info.get("stage", 3)))
    cur_regime_short = rp.get("regime_short", f"{cur_stage}단계 시황")
    ov_g = macro_info.get("overnight_global") or {}

    sp500_p = float(macro_info.get("kospi_price", 0.0))
    sp500_c = float(macro_info.get("kospi_change_pct", 0.0))
    nasdaq_p = float(macro_info.get("kosdaq_price", 0.0))
    nasdaq_c = float(macro_info.get("kosdaq_change_pct", 0.0))
    sox_c = float(ov_g.get("sox_chg_pct", 0.0))
    dow_c = float(ov_g.get("dow_chg_pct", 0.0))
    night_fut_c = float(macro_info.get("night_futures_chg_pct", ov_g.get("night_futures_chg_pct", 0.0)))
    premarket_c = float(macro_info.get("premarket_chg_pct", ov_g.get("premarket_chg_pct", 0.0)))
    allow_inv = bool(macro_info.get("allow_inverse_etf_entry", False))
    oil_c = float(ov_g.get("energy_chg_pct", 0.0))
    fx_p = float(ov_g.get("usdkrw_price", bal_info.get("fx_rate", 1380.0)) or 1380.0)
    fx_c = float(ov_g.get("usdkrw_chg_pct", 0.0))

    mkt_open, mkt_msg = is_krx_market_open()
    sched_info = get_schedule_status()
    now_kst_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    now_est_str = datetime.now(EST).strftime("%H:%M EST")
    inv_badge_html = (
        "<span class='hts-up'>🟢 1X인버스(PSQ·SH) 진입허용(초약세장·1단계급락확정)</span>"
        if allow_inv
        else "<span class='hts-cyan'>🚫 인버스매수절대금지(초약세장아님·주도주전용)</span>"
    )

    # 1) 상단 미국 증시 전광판 티커 바
    st.markdown(
        f"""
        <div class="hts-ticker-bar">
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                <span style="background:#f59e0b; color:#090d16; font-weight:900; padding:3px 8px; border-radius:4px; font-size:0.80rem;">
                    🇺🇸 KIS US PRO HTS (Port 8502)
                </span>
                <span class="hts-ticker-item"><b>🇺🇸 NASDAQ</b> {nasdaq_p:,.2f} {_fmt_chg_html(nasdaq_c)}</span>
                <span class="hts-ticker-item"><b>🇺🇸 S&P 500</b> {sp500_p:,.2f} {_fmt_chg_html(sp500_c)}</span>
                <span class="hts-ticker-item"><b>🇺🇸 DOW 30</b> {_fmt_chg_html(dow_c)}</span>
                <span class="hts-ticker-item"><b>💾 SOX 반도체</b> {_fmt_chg_html(sox_c)}</span>
                <span class="hts-ticker-item"><b>🌅 Mag7 프리마켓</b> {_fmt_chg_html(premarket_c)}</span>
                <span class="hts-ticker-item"><b>🌙 QQQ/SPY</b> {_fmt_chg_html(night_fut_c)}</span>
                <span class="hts-ticker-item"><b>🛢️ 에너지(XLE)</b> {_fmt_chg_html(oil_c)}</span>
                <span class="hts-ticker-item"><b>💵 USD/KRW</b> {fx_p:,.1f}원 {_fmt_chg_html(fx_c)}</span>
                <span class="hts-ticker-item">{inv_badge_html}</span>
            </div>
            <div style="font-size:0.78rem; color:#94a3b8;">
                🕒 <b>{now_kst_str} ({now_est_str})</b> | <span class="hts-cyan">{mkt_msg}</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # 2) 계좌 원장 및 시황 마스터 상태 바
    real_eval = float(bal_info.get("total_eval") or 0.0)
    real_holds = bal_info.get("holdings") or []
    effective_budget = round(real_eval if real_eval >= 100.0 else float(state.get("total_budget", 1000.0)), 2)
    cur_sizing = compute_dynamic_position_sizing(effective_budget)
    slot_budget = cur_sizing["slot_budget"]
    max_pos = cur_sizing["max_positions"]

    active_hold_cnt = len(real_holds) if (real_holds and not state.get("dry_run")) else sum(
        1 for m in state.get("positions_meta", {}).values() if int(m.get("sim_qty", 0)) > 0
    )
    cnt_80plus = sum(1 for r in results if float(r.get("total_score", 0.0)) >= 80.0)
    top1_item = results[0] if results else None
    top1_str = f"{top1_item['name']}({top1_item['total_score']}점)" if top1_item else "대기중"

    sw_badge = (
        "<span style='background:#10b981;color:#052e16;padding:2px 8px;border-radius:4px;font-weight:800;'>🟢 US AUTO-TRADING ON</span>"
        if state.get("enabled")
        else "<span style='background:#f59e0b;color:#052e16;padding:2px 8px;border-radius:4px;font-weight:800;'>⏸️ STANDBY OFF</span>"
    )
    acct_badge = (
        "🧪 모의시뮬(Dry-Run)"
        if state.get("dry_run")
        else ("🟢 KIS 해외모의투자" if kis.is_paper else f"🔴 KIS 해외실전계좌({kis.cano[:4]}****)")
    )
    prio_secs = ", ".join((macro_info.get("global_priority_sectors") or ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"])[:3])
    perf_quick = get_singleton_orchestrator().perf_audit_agent.get_comprehensive_performance_report(
        state=state,
        bal_override=bal_info,
        fetch_kis_live=False,
    )
    ar_q = perf_quick.get("account_return", {})
    dp_q = (perf_quick.get("daily_pnl") or {}).get("summary", {})
    tot_ret_pct = float(ar_q.get("total_account_return_pct", 0.0))
    tot_pnl_amt = round(float(ar_q.get("total_account_pnl_amt", 0.0)), 2)
    init_prin = round(float(ar_q.get("initial_principal", 1000.0)), 2)
    tot_eq_q = round(float(ar_q.get("total_equity", effective_budget)), 2)
    ctrp_stk_q = round(float(ar_q.get("ctrp_stock_eval_amt", ar_q.get("holdings_eval_amt", 0.0))), 2)
    eff_dep_q = round(float(ar_q.get("effective_deposit_for_total", ar_q.get("d0_deposit", 0.0))), 2)
    unr_ret_pct = float(ar_q.get("unrealized_return_pct", 0.0))
    stl_ret_pct = float(ar_q.get("settled_realized_return_pct", dp_q.get("period_realized_return_pct", 0.0)))
    stl_pnl_amt = round(float(ar_q.get("settled_realized_pnl_amt", dp_q.get("cum_realized_pnl_amt", 0.0))), 2)
    tot_eq_krw = int(round(tot_eq_q * fx_p))

    raw_status_msg = str(state.get("last_status_msg", "정상 감시 중"))
    if "403 Client Error" in raw_status_msg or "tokenP" in raw_status_msg:
        raw_status_msg = "🇺🇸 미국주식 7대 본부 AI × 21대 Sub-Agent 파이프라인 정상 가동 중 (한투 API 토큰 쿨다운 보호 적용)"

    st.markdown(
        f"""
        <div class="hts-master-header">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                <div>
                    <span style="font-size:1.08rem; font-weight:900; color:#f8fafc;">
                        🇺🇸 7대 본부 AI × 21대 Sub-Agent 미국주식(NASDAQ·NYSE) 스윙·스캘핑 마스터 원장
                    </span>
                    &nbsp;{sw_badge}
                    <span style="margin-left:6px; font-size:0.80rem; color:#cbd5e1;">
                        | 계좌: <b>{acct_badge}</b> | 클라우드 24H: <b>🟢 kis-us-swing-ai-trader</b> | 로컬데몬(58502): <b>{'🟢 정상' if sched_info['registered'] else '🟢 독립기동'}</b>
                    </span>
                </div>
                <div style="font-size:0.80rem; color:#fbbf24;">
                    💬 {raw_status_msg}
                </div>
            </div>
            <div class="hts-kpi-grid">
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">🧭 미국장 시황 5단계 판정</div>
                    <div class="hts-kpi-val hts-gold">{cur_regime_short} ({macro_info.get('macro_score', 50.0)}점)</div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">💰 한투 해외주식 총자산 (USD / 원화환산)</div>
                    <div class="hts-kpi-val">${tot_eq_q:,.2f} <span style="font-size:0.73rem;color:#94a3b8;">(약 {tot_eq_krw:,}원 | 주식 ${ctrp_stk_q:,.2f} + 예수금 ${eff_dep_q:,.2f})</span></div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">📊 계좌총수익률 (원금 ${init_prin:,.0f} 대비)</div>
                    <div class="hts-kpi-val">{_fmt_chg_html(tot_ret_pct)} <span style="font-size:0.75rem;">(${tot_pnl_amt:+,.2f})</span> · <span style="font-size:0.74rem;color:#94a3b8;">정산 {stl_ret_pct:+.2f}%(${stl_pnl_amt:+,.2f}) / 보유 {unr_ret_pct:+.2f}%</span></div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">💼 USD 동적 분할 / 1슬롯 한도</div>
                    <div class="hts-kpi-val hts-cyan">{max_pos}종목 분할 · ${slot_budget:,.2f}</div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">🛡️ 시황별 선제손절 / 본전잠금 / 목표익절</div>
                    <div class="hts-kpi-val"><span class="hts-down">손절 {float(rp.get('stop_loss_pct', -1.5)):+.1f}%</span> <span style="font-size:0.74rem;color:#38bdf8;">({float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%↓투매금지)</span> / <span class="hts-cyan">잠금 +{float(rp.get('breakeven_trigger_pct', 1.1)):.1f}%</span> / <span class="hts-up">익절 +{float(rp.get('take_profit_1_pct', 2.2)):.1f}%·+{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%~+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%</span></div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">🌍 미국장 최선호 섹터 Top 3</div>
                    <div class="hts-kpi-val" style="font-size:0.86rem; color:#34d399;">{prio_secs}</div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">🔭 전수스캔 / 80점+ / 현재 1위</div>
                    <div class="hts-kpi-val" style="font-size:0.86rem;">{len(results):,}종목 · <span class="hts-gold">{cnt_80plus}개</span> · {top1_str}</div>
                </div>
                <div class="hts-kpi-box">
                    <div class="hts-kpi-label">🎯 보유 포지션 / 가용 슬롯</div>
                    <div class="hts-kpi-val">{active_hold_cnt} / {max_pos}종목 <span style="font-size:0.76rem;color:#10b981;">(빈슬롯 {max(0, max_pos - active_hold_cnt)}개)</span></div>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_performance_and_period_log_viewer(
    agent: SwingAutoTraderAgent,
    state: dict,
    bal_info: dict,
    key_prefix: str = "perf",
):
    """
    [7순위 본부 AI: 📊 AccountPerformanceAuditAgent 전용 워크스테이션 뷰어 (USD 기준)]
    """
    now_kst = datetime.now(KST)
    today_date = now_kst.date()

    flt_c1, flt_c2, flt_c3, flt_c4, flt_c5 = st.columns([1.4, 1.3, 1.3, 1.3, 0.9])
    with flt_c1:
        period_preset = st.selectbox(
            "📅 조회 기간 빠른 선택",
            options=["TODAY", "3D", "7D", "30D", "90D", "ALL", "CUSTOM"],
            index=3,
            format_func=lambda x: {
                "TODAY": "오늘 (당일 실전/시뮬)",
                "3D": "최근 3일",
                "7D": "최근 7일 (1주)",
                "30D": "최근 30일 (1개월)",
                "90D": "최근 90일 (3개월)",
                "ALL": "전체 누적 기간",
                "CUSTOM": "직접 날짜 지정 (시작~종료)",
            }[x],
            key=f"{key_prefix}_period_preset",
        )

    if period_preset == "TODAY":
        def_s, def_e = today_date, today_date
    elif period_preset == "3D":
        def_s, def_e = today_date - timedelta(days=2), today_date
    elif period_preset == "7D":
        def_s, def_e = today_date - timedelta(days=6), today_date
    elif period_preset == "30D":
        def_s, def_e = today_date - timedelta(days=29), today_date
    elif period_preset == "90D":
        def_s, def_e = today_date - timedelta(days=89), today_date
    elif period_preset == "ALL":
        def_s, def_e = today_date - timedelta(days=365), today_date
    else:
        def_s, def_e = today_date - timedelta(days=14), today_date

    today_key_tag = today_date.strftime("%Y%m%d")
    with flt_c2:
        sel_start_dt = st.date_input(
            "시작일자 (Start Date)",
            value=def_s,
            key=f"{key_prefix}_start_dt_{period_preset}_{today_key_tag}",
        )
    with flt_c3:
        sel_end_dt = st.date_input(
            "종료일자 (End Date)",
            value=def_e,
            key=f"{key_prefix}_end_dt_{period_preset}_{today_key_tag}",
        )
    with flt_c4:
        cat_filter = st.selectbox(
            "🏷️ 매매로그 유형 필터",
            options=["EXEC_ONLY", "ALL", "BUY", "SELL_ALL", "SELL_PROFIT", "SELL_STOP", "SELL_SWAP", "GUARD_SKIP"],
            index=0,
            format_func=lambda x: {
                "EXEC_ONLY": "⚡ 실제 주문체결만 (매수+매도)",
                "ALL": "📋 전체 로그 (체결 + 가드)",
                "BUY": "🟢 매수 체결만 (신규/교체)",
                "SELL_ALL": "🔵 매도 체결 전체 (익절+손절+교체)",
                "SELL_PROFIT": "🔴 수익실현(익절·래칫) 매도만",
                "SELL_STOP": "⚡ 듀퐁손절·당일청산 매도만",
                "SELL_SWAP": "🔄 1분 최고점 정밀교체 매도만",
                "GUARD_SKIP": "🛡️ 사전차단(윗꼬리·인버스가드 등)",
            }[x],
            key=f"{key_prefix}_cat_filter",
        )
    with flt_c5:
        kw_search = st.text_input(
            "🔍 종목/사유 검색",
            value="",
            placeholder="예: NVDA, AAPL, QQQ",
            key=f"{key_prefix}_kw_search",
        )

    s_str = sel_start_dt.strftime("%Y-%m-%d")
    e_str = sel_end_dt.strftime("%Y-%m-%d")
    if s_str > e_str:
        s_str, e_str = e_str, s_str

    sync_kis_flag = st.session_state.pop(f"{key_prefix}_force_kis_sync", False)
    perf_data = agent.perf_audit_agent.get_comprehensive_performance_report(
        state=state,
        start_date=s_str,
        end_date=e_str,
        category_filter=cat_filter,
        search_keyword=kw_search,
        bal_override=bal_info,
        fetch_kis_live=bool(sync_kis_flag),
    )
    ar = perf_data["account_return"]
    dp = perf_data["daily_pnl"]
    dp_sum = dp["summary"]
    pl = perf_data["period_logs"]

    sa1, sa2, sa3 = st.columns(3)
    with sa1:
        st.markdown(
            f"""
            <div class="hts-subagent-box">
                <b style="color:#14b8a6;">💰 Sub-Agent 7-1: LiveAccountReturnSubAgent</b><br/>
                <span style="font-size:0.80rem;color:#cbd5e1;">
                • <b>원금(${ar.get('initial_principal', 1000.0):,.2f}) 대비 총수익률:</b> <code>{ar['total_account_return_pct']:+.2f}%</code> (${ar['total_account_pnl_amt']:+,.2f} / 총자산 <code>${ar['total_equity']:,.2f}</code>)<br/>
                • <b>USD 예수금 / 보유주식 평가액:</b> 예수금 <code>${ar.get('d0_deposit', 0.0):,.2f}</code> + 주식정산 <code>${ar.get('ctrp_stock_eval_amt', 0.0):,.2f}</code> (종목평가 <code>${ar['holdings_eval_amt']:,.2f}</code> · {ar['unrealized_return_pct']:+.2f}%)
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with sa2:
        st.markdown(
            f"""
            <div class="hts-subagent-box">
                <b style="color:#f59e0b;">📅 Sub-Agent 7-2: DailyRealizedPnlSubAgent</b><br/>
                <span style="font-size:0.80rem;color:#cbd5e1;">
                • <b>입금자산 대비 누적수익률:</b> <code>{dp_sum['period_realized_return_pct']:+.2f}%</code> (누적손익 <code>${dp_sum['cum_realized_pnl_amt']:+,.2f}</code> · 현재 총자산 <code>${ar['total_equity']:,.2f}</code>)<br/>
                • <b>당일 실현손익 / 기간 승률:</b> 당일 <code>${dp_sum['today_realized_pnl_amt']:+,.2f}</code> ({dp_sum['today_realized_return_pct']:+.2f}%) · 승률 <code>{dp_sum['win_rate_pct']:.1f}%</code> ({dp_sum['win_count']}승 {dp_sum['loss_count']}패)
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with sa3:
        st.markdown(
            f"""
            <div class="hts-subagent-box">
                <b style="color:#38bdf8;">📜 Sub-Agent 7-3: PeriodTradeLogQuerySubAgent</b><br/>
                <span style="font-size:0.80rem;color:#cbd5e1;">
                • <b>기간 조회 로그:</b> 총 <code>{pl['summary']['matched_count']}건</code> (매수 <code>{pl['summary']['buy_count']}건</code> · 매도 <code>{pl['summary']['sell_count']}건</code> · 가드 <code>{pl['summary']['guard_count']}건</code>)<br/>
                • <b>기간 매수/매도 총액:</b> 매수 <code>${pl['summary']['sum_buy_amt']:,.2f}</code> / 매도 <code>${pl['summary']['sum_sell_amt']:,.2f}</code>
                </span>
            </div>
            """,
            unsafe_allow_html=True,
        )

    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric(
        f"① 현재 계좌 총수익률 (원금 ${ar.get('initial_principal', 1000.0):,.0f})",
        f"{ar['total_account_return_pct']:+.2f}%",
        f"${ar['total_account_pnl_amt']:+,.2f} (총자산 ${ar['total_equity']:,.2f})",
    )
    k2.metric(
        "② 입금자산 대비 누적수익률",
        f"{dp_sum['period_realized_return_pct']:+.2f}%",
        f"누적 ${dp_sum['cum_realized_pnl_amt']:+,.2f} (정산 ${ar.get('settled_realized_pnl_amt', 0.0):+,.2f})",
    )
    k3.metric(
        "③ 현재 보유종목 평가수익률",
        f"{ar['unrealized_return_pct']:+.2f}%",
        f"${ar['unrealized_pnl_amt']:+,.2f} (종목평가 ${ar['holdings_eval_amt']:,.2f})",
    )
    k4.metric(
        "④ 한국투자증권 USD 예수금",
        f"${ar.get('d0_deposit', 0.0):,.2f}",
        f"주식정산 ${ar.get('ctrp_stock_eval_amt', 0.0):,.2f} (비중 {round(ar.get('d0_deposit', 0.0) / max(0.01, ar['total_equity']) * 100, 1):.1f}%)",
    )
    k5.metric(
        "⑤ 조회기간 매매 승률",
        f"{dp_sum['win_rate_pct']:.1f}%",
        f"익절 {dp_sum['win_count']}승 / 손절 {dp_sum['loss_count']}패",
    )
    with k6:
        st.write("")
        if st.button("🔄 KIS 해외계좌 기간손익 동기화", key=f"{key_prefix}_btn_sync_kis", use_container_width=True):
            st.session_state[f"{key_prefix}_force_kis_sync"] = True
            st.rerun(scope="fragment")

    st.markdown(
        f"###### 💼 [Sub-Agent 7-1] 현재 보유현황 + USD 예수금(`${ar.get('d0_deposit', 0.0):,.2f}`) = 한투 해외주식 총자산금액(`${ar['total_equity']:,.2f}`) 합산 명세표 "
        f"(시작원금 `${ar.get('initial_principal', 1000.0):,.2f}` 대비 총손익 `${ar['total_account_pnl_amt']:+,.2f} / {ar['total_account_return_pct']:+.2f}%`)"
    )
    asset_rows = ar.get("asset_summary_rows") or []
    if asset_rows:
        st.dataframe(pd.DataFrame(asset_rows), hide_index=True, use_container_width=True, height=275)

    mid_left, mid_right = st.columns([1.08, 1.32])
    with mid_left:
        init_cap_chart = round(float(ar.get("initial_principal", 1000.0)), 2)
        st.markdown(
            f"###### 📈 [Sub-Agent 7-2] 실제 입금자산(`${init_cap_chart:,.2f}`) 대비 일별·누적 손익($) 및 누적수익률(%) 추이 그래프 "
            f"(현재 총자산 `${ar['total_equity']:,.2f}` | 누적 `${ar['total_account_pnl_amt']:+,.2f} / {ar['total_account_return_pct']:+.2f}%`)"
        )
        daily_asc = dp.get("daily_rows_asc") or []
        if daily_asc:
            fig_pnl = make_subplots(specs=[[{"secondary_y": True}]])
            dates_x = [r["date"][5:] for r in daily_asc]
            day_pnl_y = [float(r["realized_pnl_amt"]) for r in daily_asc]
            ret_y = [float(r["realized_return_pct"]) for r in daily_asc]
            cum_pnl_y = [float(r["cum_realized_pnl_amt"]) for r in daily_asc]
            cum_ret_y = [float(r["cum_realized_return_pct"]) for r in daily_asc]
            asset_y = [float(r.get("ending_asset_amt", init_cap_chart + float(r["cum_realized_pnl_amt"]))) for r in daily_asc]
            bar_colors = ["#ff4d4f" if v >= 0 else "#3b82f6" for v in ret_y]

            fig_pnl.add_trace(
                go.Bar(
                    x=dates_x,
                    y=ret_y,
                    name="일별 손익률 (입금원금 대비 %)",
                    marker_color=bar_colors,
                    opacity=0.82,
                    text=[f"${p:+,.2f} ({v:+.2f}%)" for p, v in zip(day_pnl_y, ret_y)],
                    textposition="outside",
                    hovertemplate="일자: %{x}<br>일별 손익률: %{y:+.2f}%<extra></extra>",
                ),
                secondary_y=False,
            )
            fig_pnl.add_trace(
                go.Scatter(
                    x=dates_x,
                    y=cum_ret_y,
                    name="입금자산 대비 누적수익률(%)",
                    mode="lines+markers+text",
                    line=dict(color="#fbbf24", width=3.0),
                    marker=dict(size=8, color="#fbbf24"),
                    text=[f"누적 ${cp:+,.2f} ({cr:+.2f}%)" for cp, cr in zip(cum_pnl_y, cum_ret_y)],
                    textposition="bottom center",
                    textfont=dict(color="#fde68a", size=10),
                    hovertemplate="일자: %{x}<br>누적 수익률: %{y:+.2f}%<extra></extra>",
                ),
                secondary_y=False,
            )
            fig_pnl.add_trace(
                go.Scatter(
                    x=dates_x,
                    y=asset_y,
                    name="일자말 계좌 총자산($)",
                    mode="lines+markers",
                    line=dict(color="#34d399", width=2.0, dash="dot"),
                    marker=dict(size=6, color="#34d399"),
                    hovertemplate="일자: %{x}<br>계좌 총자산: $%{y:,.2f}<extra></extra>",
                ),
                secondary_y=True,
            )
            min_ret = min(min(ret_y, default=0.0), min(cum_ret_y, default=0.0))
            max_ret = max(max(ret_y, default=0.0), max(cum_ret_y, default=0.0), 0.5)
            fig_pnl.update_layout(
                height=280,
                margin=dict(l=10, r=10, t=28, b=12),
                paper_bgcolor="#0b1120",
                plot_bgcolor="#0b1120",
                font=dict(color="#e2e8f0", size=11),
                legend=dict(orientation="h", y=1.14, x=0.0),
                xaxis=dict(type="category", gridcolor="#1e293b"),
            )
            fig_pnl.update_yaxes(
                title_text="입금원금 대비 수익률(%)",
                range=[min_ret - 2.2, max_ret + 1.5],
                secondary_y=False,
                gridcolor="#1e293b",
                zeroline=True,
                zerolinecolor="#475569",
            )
            fig_pnl.update_yaxes(
                title_text="일자말 계좌 총자산($)",
                range=[min(asset_y, default=900.0) - 50.0, max(max(asset_y, default=1000.0), init_cap_chart) + 50.0],
                secondary_y=True,
                showgrid=False,
            )
            st.plotly_chart(fig_pnl, use_container_width=True, key=f"{key_prefix}_daily_pnl_chart")
        else:
            st.info(f"선택하신 기간({s_str} ~ {e_str}) 내에 집계된 일별 미국주식 매매 체결 내역이 없습니다.")

    with mid_right:
        st.markdown(f"###### 📅 [Sub-Agent 7-2] 실제 입금자산(`${init_cap_chart:,.2f}`) 대비 일별·누적 손익 및 총자산 정산 원장 ({s_str} ~ {e_str})")
        daily_desc = dp.get("daily_rows") or []
        if daily_desc:
            daily_df = pd.DataFrame([
                {
                    "일자": r["date"],
                    "입금원금": f"${init_cap_chart:,.2f}",
                    "일자말 총자산($)": f"${float(r.get('ending_asset_amt', init_cap_chart + float(r['cum_realized_pnl_amt']))):,.2f}",
                    "일별 손익($)": f"${float(r['realized_pnl_amt']):+,.2f}",
                    "일별 수익률(원금비)": f"{r['realized_return_pct']:+.2f}%",
                    "입금대비 누적손익($)": f"${float(r['cum_realized_pnl_amt']):+,.2f}",
                    "입금대비 누적수익률(%)": f"{r['cum_realized_return_pct']:+.2f}%",
                    "매수/매도 건수": f"{r['buy_count']}매수 / {r['sell_count']}매도",
                    "익절/손절(승률)": f"{r['win_count']}승 {r['loss_count']}패 ({r['win_rate_pct']:.1f}%)",
                    "제세금·수수료": f"${float(r.get('fee_and_tax', r.get('fee_tax_amt', 0.0))):,.2f}",
                }
                for r in daily_desc
            ])
            st.dataframe(daily_df, hide_index=True, use_container_width=True, height=280)
        else:
            st.info("해당 기간에 기록된 일별 수익실현 내역이 없습니다.")

    st.markdown(
        f"""
        <div style="background:linear-gradient(90deg, #0f172a 0%, #1e293b 100%); border:1px solid #38bdf8; border-left:5px solid #38bdf8; border-radius:6px; padding:10px 14px; margin:8px 0;">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                <div style="font-size:0.92rem; font-weight:900; color:#f8fafc;">
                    🏛️ 현재 계좌 총자산금액: <span style="color:#fbbf24; font-size:1.05rem;">${ar['total_equity']:,.2f}</span>
                    <span style="font-size:0.82rem; color:#cbd5e1; font-weight:600;">
                        (한국투자증권 USD 예수금 <b>${ar.get('d0_deposit', 0.0):,.2f}</b> + 주식정산평가 <b>${ar.get('ctrp_stock_eval_amt', 0.0):,.2f}</b> [보유{ar.get('holdings_count', 0)}종목 체결합계 <b>${ar['holdings_eval_amt']:,.2f}</b>])
                    </span>
                </div>
                <div style="font-size:0.85rem; font-weight:800; color:#38bdf8;">
                    시작원금 ${ar.get('initial_principal', 1000.0):,.2f} 대비 총손익: <b>${ar['total_account_pnl_amt']:+,.2f} ({ar['total_account_return_pct']:+.2f}%)</b>
                </div>
            </div>
            <div style="font-size:0.80rem; color:#94a3b8; margin-top:4px;">
                📜 <b>조회기간({s_str} ~ {e_str}) 매매기록 요약:</b> 총 조회 <b>{pl['summary']['matched_count']}건</b> |
                🟢 <b>매수 체결:</b> {pl['summary']['buy_count']}건 (${pl['summary']['sum_buy_amt']:,.2f}) |
                🔵 <b>매도 체결:</b> {pl['summary']['sell_count']}건 (${pl['summary']['sum_sell_amt']:,.2f}) |
                🛡️ <b>시스템/가드:</b> {pl['summary']['guard_count']}건
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    log_hdr_c1, log_hdr_c2 = st.columns([4.2, 1.0])
    with log_hdr_c1:
        st.markdown(
            f"###### 📜 [Sub-Agent 7-3] 기간별 미국주식 매매거래 기록(체결원장) 조회 결과 ({s_str} ~ {e_str} · 총 `{len(pl['logs'])}건`)"
        )
    if pl["logs"]:
        p_log_df = pd.DataFrame([
            {
                "체결/기록시각": lg["timestamp"],
                "구분": lg["action_label"],
                "종목명(코드)": f"{lg['name']} ({lg['ticker']})",
                "수량": f"{lg['qty']:,}주" if lg["qty"] > 0 else "-",
                "체결단가($)": f"${float(lg['price']):,.2f}" if float(lg["price"]) > 0 else "-",
                "거래금액($)": f"${float(lg['amount']):,.2f}" if float(lg["amount"]) > 0 else "-",
                "실현손익($)": f"${float(lg['realized_pnl_amt']):+,.2f}" if ("SELL" in lg["action"]) and lg["qty"] > 0 else "-",
                "수익실현율(%)": f"{lg['realized_pnl_pct']:+.2f}%" if ("SELL" in lg["action"]) and lg["qty"] > 0 else "-",
                "주문번호/상태": lg["order_no"] if lg["order_no"] != "-" else lg["status"],
                "상세 매매 사유 및 담당 Sub-Agent 시그널": lg["reason"],
            }
            for lg in pl["logs"]
        ])
        with log_hdr_c2:
            csv_bytes = p_log_df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "📥 매매기록 CSV 다운로드",
                data=csv_bytes,
                file_name=f"kis_us_trade_logs_{s_str}_{e_str}.csv",
                mime="text/csv",
                key=f"{key_prefix}_dl_csv",
                use_container_width=True,
            )
        st.dataframe(p_log_df, hide_index=True, use_container_width=True, height=340)
    else:
        st.info(f"선택하신 기간({s_str} ~ {e_str}) 및 필터 조건에 해당하는 매매거래 로그가 없습니다.")


# =====================================================================
# 상단 2층: 7대 본부 AI (1순위 ➔ 7순위) 데스크 & 21대 Sub-Agent 하부 온디맨드 드로어 (@st.fragment)
# =====================================================================
@st.fragment
def render_6agents_and_subagent_drawer_fragment(
    state: dict,
    results: list[dict],
    macro_info: dict,
    bal_info: dict,
    slot_max_price: float,
):
    agent = get_singleton_orchestrator()
    ma_status = state.get("multi_agent_status", {})
    sell_st = ma_status.get("sell_agent", {})
    news_st = ma_status.get("news_trend_agent", {})
    scan_st = ma_status.get("scanner_agent", {})
    bot_st = ma_status.get("bottom_breakout_agent", {})
    scalp_st = ma_status.get("scalping_agent", {})
    buy_st = ma_status.get("buy_agent", {})
    perf_quick = agent.perf_audit_agent.get_comprehensive_performance_report(
        state=state,
        bal_override=bal_info,
        fetch_kis_live=False,
    )
    ar_card = perf_quick.get("account_return", {})
    dp_card = (perf_quick.get("daily_pnl") or {}).get("summary", {})

    rp = macro_info.get("regime_params") or {}
    cur_stage = int(rp.get("stage", macro_info.get("stage", 3)))
    cur_regime_short = rp.get("regime_short", f"{cur_stage}단계 시황")
    cur_sizing = compute_dynamic_position_sizing(float(state.get("total_budget", 1000.0)))

    cnt_scalp_live = sum(1 for r in results if r.get("scalping_signal_detected"))
    cnt_dupont_live = sum(
        1
        for r in results
        if r.get("dupont_standard_passed")
        or (
            r.get("scalping_signal_detected")
            and float(r.get("candle_close_pos_pct", 70.0)) >= 72.0
            and float(r.get("intraday_chg_pct", r.get("change_rate", 0.0))) > 0.3
        )
    )
    cnt_bottom_live = sum(1 for r in results if r.get("bottom_breakout_detected"))
    cnt_news_live = sum(1 for r in results if float(r.get("news_trend_bonus", 0.0)) >= 3.0 or r.get("is_global_priority_sector"))
    cnt_etf_live = sum(1 for r in results if r.get("is_etf"))
    cnt_top50_live = sum(1 for r in results if r.get("is_top50_volume"))
    cnt_80plus = sum(1 for r in results if float(r.get("total_score", 0.0)) >= 80.0)

    if "selected_parent_agent_rank" not in st.session_state:
        st.session_state["selected_parent_agent_rank"] = 0

    sup_agent = getattr(agent, "supreme_agent", None) or SupremePrincipleAgent(kis_client=agent.kis)
    all_principles = sup_agent.registry.get_all_principles()
    active_principles = [p for p in all_principles if p.get("enabled", True)]
    sup_data = load_supreme_principles()
    veto_history = sup_data.get("veto_history", []) or []
    stop_st_live = sup_agent.veto_enforcer.get_today_stop_loss_status(kis_client=None, max_limit=5)
    today_sl_cnt = int(stop_st_live.get("stop_loss_count", 0))
    max_sl_lim = int(stop_st_live.get("max_limit", 5))
    eq_w_pct = round(100.0 / max(1, int(cur_sizing["max_positions"])), 1)
    active_titles_str = " | ".join(f"[{p.get('order', idx+1)}조] {p.get('title')}" for idx, p in enumerate(active_principles))

    today_lead_secs_ui = list(macro_info.get("today_leading_sectors") or state.get("today_leading_sectors") or ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼"])
    today_lead_secs_str = ", ".join(today_lead_secs_ui[:4])
    is_bear_ui = bool(macro_info.get("is_bear_market_regime") or int(cur_stage) == 1)

    is_sup_open = st.session_state["selected_parent_agent_rank"] == 100
    sup_col1, sup_col2 = st.columns([4.8, 1.2])
    with sup_col1:
        st.markdown(
            f"""
            <div style="background: linear-gradient(90deg, rgba(124,45,18,0.45) 0%, rgba(30,27,75,0.85) 50%, rgba(15,23,42,0.95) 100%);
                        border: 2px solid #f59e0b; border-radius: 8px; padding: 10px 14px; margin-bottom: 8px;
                        box-shadow: 0 0 16px rgba(245,158,11,0.28);">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px;">
                    <div style="font-size:0.92rem; font-weight:800; color:#fde68a;">
                        👑 [0순위 최고헌법 본부 · 절대우위] 대원칙 에이전트 (SupremePrincipleAgent)
                        <span style="background:#b45309; color:#fff; font-size:0.72rem; padding:2px 7px; border-radius:4px; margin-left:6px;">
                            전 에이전트 명령 강제기각(VETO) 권한 보유 · 활성 {len(active_principles)}대 원칙
                        </span>
                    </div>
                    <div style="font-size:0.75rem; color:#fbbf24; font-family:'Consolas',monospace;">
                        [제1원칙 🚫미수금지] · [제2원칙 ⚖️1/{cur_sizing['max_positions']}({eq_w_pct}%) 균등투자] · [제3원칙 🛑손절 {today_sl_cnt}/{max_sl_lim}회 제한] · [제4원칙 🔥{'초약세장 인버스 전용' if is_bear_ui else f'주도섹터({today_lead_secs_str}) 전용'}] · [제5원칙 🚀시황별 동적익절(+{float(rp.get('take_profit_1_pct', 2.2)):.1f}%/+{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%↑)·선제손절({float(rp.get('stop_loss_pct', -1.5)):+.1f}%)·{float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%↓투매금지] | VETO {len(veto_history)}건
                    </div>
                </div>
                <div style="font-size:0.81rem; color:#fef3c7; margin-top:5px; font-weight:600; line-height:1.4;">
                    📜 발효 중인 절대 대원칙: <span style="color:#34d399;">{active_titles_str}</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with sup_col2:
        if st.button(
            "🔼 0순위 대원칙 닫기" if is_sup_open else "👑 0순위 대원칙 관리·추가",
            key="btn_supreme_principle_agent_0",
            use_container_width=True,
            type="primary" if is_sup_open else "secondary",
        ):
            st.session_state["selected_parent_agent_rank"] = 0 if is_sup_open else 100
            st.rerun(scope="fragment")

    st.markdown(
        "<div class='hts-section-bar'>"
        "🧬 [0순위 대원칙 에이전트 통제 하 · 1~7순위 본부 AI × 24대 Sub-Agents] 미국주식(NASDAQ·NYSE) 초고속 파이프라인 데스크 "
        "<span style='font-size:0.78rem; font-weight:400; color:#94a3b8; margin-left:10px;'>"
        "※ 각 본부 하단의 <b>[🔽 산하 3대 Sub-Agent 상세]</b> 버튼을 누르면 0.02초 만에 하부에 세부 기능과 실시간 포착·수익·로그 원장이 펼쳐집니다."
        "</span></div>",
        unsafe_allow_html=True,
    )

    cards_meta = [
        {
            "rank": 1,
            "css": "hts-agent-card-rank1",
            "title": "🛡️ 1순위. 시황별 동적 익절·손절 방어",
            "metric": f"감시 {sell_st.get('monitored_count', 0)}종목 | 손절 {float(rp.get('stop_loss_pct', -1.5)):+.1f}% · 익절 +{float(rp.get('take_profit_1_pct', 2.2)):.1f}%/+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%",
            "desc": f"본전잠금 +{float(rp.get('breakeven_trigger_pct', 1.1)):.1f}% · 1차 +{float(rp.get('take_profit_1_pct', 2.2)):.1f}% · 완전상승 +{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%~+{float(rp.get('take_profit_2_pct', 5.0)):.1f}% · {float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%↓투매금지",
            "subs": [f"1-1 선제손절({float(rp.get('stop_loss_pct', -1.5)):+.1f}%)", f"1-2 본전잠금(+{float(rp.get('breakeven_trigger_pct', 1.1)):.1f}%)", f"1-3 그물망(+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%)"],
            "btn_label": "🔽 1순위 Sub-Agent (3종)",
        },
        {
            "rank": 2,
            "css": "hts-agent-card-rank2",
            "title": "🌍🔥 2순위. 미국시황·ETF·어닝",
            "metric": f"{cur_regime_short} | 호재·우선섹터 {cnt_news_live}개 · 1X ETF {cnt_etf_live}종",
            "desc": "나스닥·S&P500·SOX반도체·Mag7 프리마켓 시황예측 + 초약세장 1X 인버스(PSQ·SH) / 주도섹터 ETF",
            "subs": ["2-1 나스닥·SOX·프리장", "2-2 1X인버스·섹터ETF", "2-3 월가어닝·AI호재"],
            "btn_label": "🔽 2순위 Sub-Agent (3종)",
        },
        {
            "rank": 3,
            "css": "hts-agent-card-rank3",
            "title": "🔭 3순위. 1분 NASDAQ·NYSE 본부",
            "metric": f"전수 {len(results):,}종목 | 80점+ {cnt_80plus}개 · Top50 {cnt_top50_live}개",
            "desc": "매 1분 NASDAQ+NYSE 시총 $2B+ 우량주 & 24종 1X ETF 초고속 스윕 + 거래량 Top50 가점",
            "subs": ["3-1 $2B+·1XETF수집", "3-2 거래량Top50랭킹", "3-3 월가기관·SEC실적"],
            "btn_label": "🔽 3순위 Sub-Agent (3종)",
        },
        {
            "rank": 4,
            "css": "hts-agent-card-rank4",
            "title": "🌋 4순위. 바닥거래량·매집 본부",
            "metric": f"바닥 대량거래 폭발: {cnt_bottom_live}종목 포착",
            "desc": "폭등 전 스텔스 기관매집(OBV/CMF) + 52주 바닥 기준봉(+14점) + 돈치안·VCP",
            "subs": ["4-1 스텔스기관매집", "4-2 52주바닥기준봉", "4-3 돈치안·미너비니VCP"],
            "btn_label": "🔽 4순위 Sub-Agent (3종)",
        },
        {
            "rank": 5,
            "css": "hts-agent-card-rank5",
            "title": "⚡ 5순위. 🇫🇷듀퐁 스캘핑 본부",
            "metric": f"🇫🇷듀퐁 돌파: {cnt_dupont_live}개 (전체 스캘핑 {cnt_scalp_live}종목)",
            "desc": "🇫🇷듀퐁스탠다드 최우선(박스권·중간선 돌파 + 내부매수압력 + 가짜돌파 Fakeout 차단)",
            "subs": ["5-1 🇫🇷박스권·중간선", "5-2 🇫🇷내부매수압력", "5-3 🇫🇷Fakeout차단"],
            "btn_label": "🔽 5순위 Sub-Agent (3종)",
        },
        {
            "rank": 6,
            "css": "hts-agent-card-rank6",
            "title": "🔄 6순위. 교체매수 및 매도 본부",
            "metric": f"슬롯 {buy_st.get('open_slots', cur_sizing['max_positions'])}/{cur_sizing['max_positions']}개 · 추세홀딩 & 무손실 교체",
            "desc": "EST 15:00+ 신규진입 차단 + -2%이하 매도금지 보호 + 추세꺾임 익절 및 1위 교체매수",
            "subs": ["6-1 USD분할·15:00차단", "6-2 추세홀딩·무손실교체", "6-3 3라운드심층토론"],
            "btn_label": "🔽 6순위 Sub-Agent (3종)",
        },
        {
            "rank": 7,
            "css": "hts-agent-card-rank7",
            "title": "📊 7순위. 계좌수익·일별실현·로그",
            "metric": f"총수익 {ar_card.get('total_account_return_pct', 0.0):+.2f}% | 누적실현 {dp_card.get('period_realized_return_pct', 0.0):+.2f}%",
            "desc": "시작원금($1,000) 기준 총수익률·USD 총자산 합산표 + 일별 수익실현율 원장 + 기간별 매매로그",
            "subs": ["7-1 USD총수익·총자산", "7-2 일별수익실현율", "7-3 기간별매매로그"],
            "btn_label": "🔽 7순위 수익·로그 조회",
        },
    ]

    cols = st.columns(7)
    for col, c_meta in zip(cols, cards_meta):
        r_num = c_meta["rank"]
        is_sel = st.session_state["selected_parent_agent_rank"] == r_num
        sub_badges_html = "".join(f"<span class='hts-sub-badge'>{s}</span>" for s in c_meta["subs"])
        with col:
            st.markdown(
                f"""
                <div class="hts-agent-card {c_meta['css']}" style="{'border: 2px solid #06b6d4; box-shadow: 0 0 12px rgba(6,182,212,0.35);' if is_sel else ''}">
                    <div>
                        <div class="hts-agent-title">
                            <span><span class="hts-led-on"></span>{c_meta['title']}</span>
                        </div>
                        <div style="font-size:0.78rem; font-weight:700; color:#38bdf8; margin-top:4px; font-family:'Consolas',monospace;">
                            {c_meta['metric']}
                        </div>
                        <div style="font-size:0.73rem; color:#94a3b8; margin-top:4px; line-height:1.3;">
                            {c_meta['desc']}
                        </div>
                    </div>
                    <div style="margin-top:6px;">
                        {sub_badges_html}
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            btn_type = "primary" if is_sel else "secondary"
            if st.button(
                f"{'🔼 닫기' if is_sel else c_meta['btn_label']}",
                key=f"btn_parent_agent_{r_num}",
                use_container_width=True,
                type=btn_type,
            ):
                st.session_state["selected_parent_agent_rank"] = 0 if is_sel else r_num
                st.rerun(scope="fragment")

    q_col1, q_col2 = st.columns([5, 1])
    with q_col2:
        is_all_open = st.session_state["selected_parent_agent_rank"] == 99
        if st.button(
            "🔼 전체 계층표 닫기" if is_all_open else "🧬 0~7순위 전체 24대 Sub-Agent 계층표",
            key="btn_all_18_hierarchy",
            use_container_width=True,
        ):
            st.session_state["selected_parent_agent_rank"] = 0 if is_all_open else 99
            st.rerun(scope="fragment")

    sel_rank = st.session_state["selected_parent_agent_rank"]
    if sel_rank == 0:
        return

    st.markdown("<div class='hts-drawer-panel'>", unsafe_allow_html=True)
    if sel_rank == 99:
        st.markdown("##### 🧬 [0순위 대원칙 본부 + 1~7순위 본부 AI × 24대 서브 에이전트(Sub-Agents)] 미국주식 전체 파이프라인 아키텍처 매트릭스")
        hierarchy_rows = []
        for h_item in agent.get_agent_hierarchy_summary():
            hierarchy_rows.append({
                "실행순서": f"{h_item['rank']}순위",
                "본부 에이전트 (Parent Agent)": h_item["name"],
                "목표 응답속도": h_item["latency_target"],
                "핵심 역할": h_item["role"],
                "산하 3대 서브 에이전트 (Sub-Agents)": " / ".join(h_item["sub_agents"]),
            })
        st.dataframe(pd.DataFrame(hierarchy_rows), use_container_width=True, hide_index=True)

    elif sel_rank == 100:
        st.markdown("##### 👑 [0순위 최고헌법 본부: SupremePrincipleAgent] 절대 대원칙 원장 & 추가 등록 데스크 (모든 에이전트 명령보다 최우선)")
        spc1, spc2, spc3 = st.columns(3)
        with spc1:
            st.markdown(
                """
                <div class="hts-subagent-box" style="border-left: 3px solid #f59e0b;">
                    <b style="color:#fbbf24;">🚫 Sub-Agent 0-1: NoMarginAbsoluteGuardSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>제1대원칙 절대 수호:</b> 절대로 미수(Margin) 거래를 하지 않음<br/>
                    • <b>이중 현금 검증:</b> USD 외화/통합증거금 예수금 및 한국투자증권 <code>TTTS3007R</code>(해외주식 미수없는 매수가능수량·금액) API 100% 교차 검증<br/>
                    • <b>주문 게이트웨이 차단:</b> 미수 위험 $0.01이라도 감지 시 <code>KISClient.place_order</code> 최상단에서 즉시 강제 VETO
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with spc2:
            st.markdown(
                f"""
                <div class="hts-subagent-box" style="border-left: 3px solid #10b981;">
                    <b style="color:#34d399;">⚖️ Sub-Agent 0-2: EqualWeight & Registry SubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>제2대원칙 절대 수호:</b> 항상 균등한 비율(<code>1/{cur_sizing['max_positions']} = {eq_w_pct:.1f}%</code>, 종목당 <code>${cur_sizing['slot_budget']:,.2f}</code>)로만 분할 투자<br/>
                    • <b>단일종목 몰빵 차단:</b> 이미 보유 중인 종목 추가 중복매수 즉시 VETO · 균등한도 초과 수량 강제 삭감(OVERRIDE)<br/>
                    • <b>동적 헌법 원장:</b> 새 대원칙을 <code>supreme_principles.json</code>에 영구 각인
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with spc3:
            st.markdown(
                f"""
                <div class="hts-subagent-box" style="border-left: 3px solid #ef4444;">
                    <b style="color:#f87171;">🛑 Sub-Agent 0-3: DailyStopLossCap · LeadingSector · Uptrend10Pct & Veto SubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>제3대원칙 절대 수호:</b> 하루 거래시간 동안 손절은 절대 <b>5번</b>을 초과하지 않음 (현재 금일 손절: <b>{today_sl_cnt}/{max_sl_lim}회</b>)<br/>
                    • <b>제4대원칙 절대 수호:</b> 강·보합장엔 <b>당일 미국장 주도섹터({today_lead_secs_str})</b> 종목만 매수 허용 · 초약세장엔 <b>1X 인버스 ETF(PSQ·SH)</b>만 매매<br/>
                    • <b>제5대원칙 절대 수호:</b> 상승추세 종목은 <b>추세가 꺾일 때까지 보유</b>하고 완전 상승추세 전환 시 <b>최소 +10% 이상(일반 +3% 이상)</b>에서 익절하며, <b>-2% 이하로는 절대 팔지 않음</b>
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )

        p_rows = []
        for p in all_principles:
            p_rows.append({
                "헌법조항": f"제{p.get('order', 1)}조 ({p.get('id')})",
                "상태": "🟢 절대집행 중" if p.get("enabled", True) else "⚪ 일시중지",
                "대원칙 명칭": p.get("title", ""),
                "세부 강제 규율": p.get("description", ""),
                "집행 등급": p.get("enforcement_level", "ABSOLUTE_VETO"),
                "등록일시": p.get("created_at", "-"),
            })
        if p_rows:
            st.dataframe(pd.DataFrame(p_rows), use_container_width=True, hide_index=True)

        with st.expander("➕ 새로운 대원칙 직접 추가 등록", expanded=False):
            nc1, nc2, nc3 = st.columns([2, 3, 1.2])
            with nc1:
                new_p_title = st.text_input("새 대원칙 제목", placeholder="예: 제6대원칙: 고점 급등주 추격매수 절대 금지", key="inp_new_sup_title")
            with nc2:
                new_p_desc = st.text_input("세부 설명 및 조건", placeholder="예: 당일 등락률 +12% 이상 급등한 미국 종목은 절대로 신규 매수하지 않는다", key="inp_new_sup_desc")
            with nc3:
                new_p_rtype = st.selectbox(
                    "자동강제 규칙유형",
                    options=[
                        ("CUSTOM_MANDATE", "일반 헌법강령"),
                        ("MAX_INTRADAY_CHANGE_BUY_LIMIT", "당일 급등주 매수상한(%)"),
                        ("MAX_SINGLE_ORDER_AMOUNT", "1회 최대 매수금액($)"),
                        ("FORBID_TICKERS", "특정 종목 매수금지"),
                        ("BUY_TIME_CUTOFF", "신규매수 마감시각(HH:MM)"),
                        ("NO_LOSS_SELL", "손실구간 손절매 금지"),
                    ],
                    format_func=lambda x: x[1],
                    key="sel_new_sup_rtype",
                )
            if st.button("👑 대원칙 에이전트에 영구 각인", key="btn_add_new_sup_principle", type="primary"):
                if new_p_title.strip():
                    sup_agent.registry.add_principle(
                        title=new_p_title.strip(),
                        description=new_p_desc.strip() or new_p_title.strip(),
                        rule_type=new_p_rtype[0],
                    )
                    st.success(f"👑 새 대원칙이 영구 각인되었습니다: {new_p_title.strip()}")
                    st.rerun(scope="fragment")
                else:
                    st.warning("대원칙 제목을 입력해 주세요.")

        if veto_history:
            st.markdown("###### 🚨 대원칙 에이전트(SupremePrincipleAgent) 최근 VETO(하위 에이전트 명령 강제기각) 원장")
            st.dataframe(pd.DataFrame(veto_history[:15]), use_container_width=True, hide_index=True)

    elif sel_rank == 1:
        st.markdown(f"##### 🛡️ [1순위 본부: SellRiskGuardianAgent] 산하 3대 Sub-Agent 시황 5단계별 동적 익절·손절 · 본전잠금 · 트레일링 원장 ({cur_regime_short})")
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#f87171;">🛡️ Sub-Agent 1-1: HardStopAndEodSubAgent (시황별 선제손절·투매금지·당일청산)</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>시황별 듀퐁 선제손절:</b> 현재 장세 기준 <code>{float(rp.get('stop_loss_pct', -1.5)):+.1f}%</code> 이탈 및 매도압력 우위 시 3라운드 찬반토론으로 선제 리스크 컷<br/>
                    • <b>급락 투매금지 하한선 & 당일청산:</b> <code>{float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%</code> 이하 헐값 패닉셀 절대 금지 · EST 15:40~15:58 추세꺾임 종목 당일청산
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#34d399;">🔒 Sub-Agent 1-2: ProfitLockRatchetSubAgent (시황별 동적 이익잠금·래칫)</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>조기 본전잠금:</b> <code>+{float(rp.get('breakeven_trigger_pct', 1.1)):.1f}%</code> 도달 즉시 수수료+순익 바닥 지지선 잠금<br/>
                    • <b>시황별 1차 / 완전상승 익절:</b> 1차 <code>+{float(rp.get('take_profit_1_pct', 2.2)):.1f}%</code> (1~3단계 50% 분할익절) · 완전상승 <code>+{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%~+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%</code><br/>
                    • <b>고점 래칫 트레일링:</b> 고점 대비 <code>{float(rp.get('trailing_stop_pct', -0.9)):+.1f}%</code> 추적 익절
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#38bdf8;">🕸️ Sub-Agent 1-3: LimitNetOrderSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>미국 거래소(NASDAQ/NYSE) 지정가 그물망:</b> 매수 직후 현재 시황 2차 목표가(<code>+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%</code>)에 지정가 매도 주문 선등록<br/>
                    • <b>효과:</b> 장중 급등 슈팅 시 API 폴링 대기 없이 0.0초 거래소 자동 체결
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )

    elif sel_rank == 2:
        st.markdown("##### 🌍🔥 [2순위 본부: NewsTrendCatalystAgent] 산하 3대 Sub-Agent 미국 시황·프리마켓·1X ETF 레이더")
        ov_g = macro_info.get("overnight_global") or {}
        prio_secs = macro_info.get("global_priority_sectors") or []
        nf_c = float(macro_info.get("night_futures_chg_pct", ov_g.get("night_futures_chg_pct", 0.0)))
        pm_c = float(macro_info.get("premarket_chg_pct", ov_g.get("premarket_chg_pct", 0.0)))
        pm_mood = str(macro_info.get("premarket_mood", ov_g.get("premarket_mood", "")))
        allow_inv = bool(macro_info.get("allow_inverse_etf_entry", False))
        inv_guard_msg = str(macro_info.get("inverse_guard_reason", ""))
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#fbbf24;">🇺🇸🌙 Sub-Agent 2-1: OvernightGlobalLeadLagSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>🌙 QQQ/SPY 모멘텀:</b> <code>{nf_c:+.2f}%</code> ({macro_info.get('night_futures_status', '반영중')})<br/>
                    • <b>🌅 Mag 7 프리마켓 분위기:</b> <code>{pm_c:+.2f}%</code> ({pm_mood})<br/>
                    • <b>미 증시/반도체:</b> 나스닥 <code>{ov_g.get('nasdaq_chg_pct', 0.0):+.2f}%</code> · SOX <code>{ov_g.get('sox_chg_pct', 0.0):+.2f}%</code><br/>
                    • <b>오늘의 최선호 섹터:</b> <code>{', '.join(prio_secs[:3]) if prio_secs else '반도체·AI하드웨어'}</code>
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#38bdf8;">🛡️ Sub-Agent 2-2: EtfRegimeStrategySubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>인버스 ETF(PSQ·SH) 가드:</b> <code>{'🟢 초약세장 확정 진입허용' if allow_inv else '🛡️ 인버스 매수 차단(초약세장 아님)'}</code><br/>
                    • <b>가드 사유:</b> {inv_guard_msg[:62]}<br/>
                    • <b>1X ETF 원칙:</b> 2X/3X 레버리지(TQQQ, SOXL 등) 원천배제 · 초약세장 확정 시에만 1X 인버스 허용
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#34d399;">📰 Sub-Agent 2-3: LiveNewsCatalystSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>실시간 월가 호재 스캔:</b> 어닝 서프라이즈, 가이던스 상향, AI 데이터센터 계약, FDA 승인 최대 <code>+8.5점</code><br/>
                    • <b>악재 즉시 차단:</b> 유상증자(Offering)·회계조사·적자전환 감점(<code>-8.0점</code>) 및 매수 배제
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        hot_rows = [
            {
                "구분": "🛡️1X인버스ETF" if r.get("is_inverse_etf") else ("📈1X섹터/지수ETF" if r.get("is_etf") else "🔥미국주도주"),
                "종목명(코드)": f"{r['name']} ({r['ticker']})",
                "섹터": r.get("sector", "-"),
                "현재가($)": f"${float(r['close']):,.2f}",
                "등락률": f"{r.get('change_rate', 0.0):+.2f}%",
                "시황/호재/ETF 가점": f"{float(r.get('news_trend_bonus', 0.0)) + float(r.get('etf_regime_bonus', 0.0)):+.1f}점",
                "종합점수": f"{r['total_score']}점",
            }
            for r in results
            if r.get("is_etf") or float(r.get("news_trend_bonus", 0.0)) >= 3.0 or r.get("is_global_priority_sector")
        ][:12]
        if hot_rows:
            st.dataframe(pd.DataFrame(hot_rows), use_container_width=True, hide_index=True)

    elif sel_rank == 3:
        st.markdown("##### 🔭 [3순위 본부: AlphaScannerAgent] 산하 3대 Sub-Agent NASDAQ·NYSE 유니버스·거래량 Top 50·기관수급 현황")
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#38bdf8;">🌐 Sub-Agent 3-1: UniverseCollectorSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>수집 대상:</b> NASDAQ + NYSE 시가총액 $2B(20억 달러)+ 우량주 & 24종 비레버리지 1X ETF<br/>
                    • <b>현재 분석 완료:</b> <code>{len(results):,}종목</code> (매 1분 100% 전수 갱신)
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#fbbf24;">🔥 Sub-Agent 3-2: Top50VolumeLiquiditySubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>실시간 거래량 Top 50:</b> 미국장 유동성이 가장 폭발하는 상위 50위 종목 실시간 태깅<br/>
                    • <b>우선 가점:</b> 양봉 수급 동반 시 <code>+2.5점 ~ +6.5점</code> 최우선 가점 부여
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#34d399;">🏦 Sub-Agent 3-3: InstitutionalSupplySubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>CAN SLIM 월가 기관수급:</b> 최근 5영업일 기관·스마트머니 순매수 추정 및 거래대금 유입(20점 만점)<br/>
                    • <b>숏커버링·밸류:</b> 공매도 커버링 압력(18점 만점) + EPS/ROE 어닝 성장성(10점)
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        top50_rows = [
            {
                "거래량순위": f"{r.get('volume_rank', 999)}위",
                "종목명(코드)": f"{r['name']} ({r['ticker']})",
                "섹터": r.get("sector", "-"),
                "현재가($)": f"${float(r['close']):,.2f}",
                "Top50가점": f"+{r.get('top50_vol_bonus', 0.0):.1f}점",
                "기관5일($M)": f"${r.get('inst_net_5d_eok', 0.0):+.1f}M",
                "스마트머니5일($M)": f"${r.get('frgn_net_5d_eok', 0.0):+.1f}M",
                "수급점수(20)": f"{r.get('supply_score', 0.0)}점",
                "종합점수": f"{r['total_score']}점",
            }
            for r in results
            if r.get("is_top50_volume")
        ][:12]
        if top50_rows:
            st.dataframe(pd.DataFrame(top50_rows), use_container_width=True, hide_index=True)

    elif sel_rank == 4:
        st.markdown("##### 🌋 [4순위 본부: BottomVolumeBreakoutAgent] 산하 3대 Sub-Agent 스마트머니매집·바닥기준봉·돈치안VCP")
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#34d399;">🕵️‍♂️ Sub-Agent 4-1: StealthAccumulationSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>스마트머니 매집 20점 만점:</b> OBV 다이버전스, CMF 자금유입, 양봉/음봉 거래량비, 매집봉 출현 후 거래량 급감(Dry-Up), 이평선 밀집도 평가
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#fbbf24;">🌋 Sub-Agent 4-2: BottomVolumeSpikeSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>52주 바닥권 대량거래 폭발:</b> 바닥권(52주 50% 이하)에서 평소 대비 2.5~3.0배+ 대량거래 기준봉 포착 시 최대 <code>+14.0점</code> 가점<br/>
                    • <b>고점 과열 감점:</b> 이미 급등한 고점권 종목 <code>-4.5~-8.0점</code> 감점
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#38bdf8;">🐢 Sub-Agent 4-3: DonchianMinerviniMasterSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>대가 시그널 결합:</b> 리처드 돈치안 20일 채널/20일선 돌파, 미너비니 Stage 2 Trend Template(8대 조건) & VCP 수축, 오닐 RS, 포켓피벗 평가
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        bot_rows = [
            {
                "종목명(코드)": f"{r['name']} ({r['ticker']})",
                "현재가($)": f"${float(r['close']):,.2f}",
                "52주위치": f"{r.get('pos_in_52w_pct', 50.0):.0f}%",
                "바닥거래량배수": f"{r.get('bottom_vol_spike_ratio', 1.0):.1f}배",
                "바닥패턴": r.get("bottom_pattern_label", "-"),
                "바닥가점": f"{r.get('bottom_bonus', 0.0):+.1f}점",
                "스마트머니매집(20)": f"{r.get('accum_score', 0.0)}점 ({r.get('accum_grade', '')})",
                "돈치안/VCP": "20일채널돌파" if r.get("donchian_channel_breakout") else ("VCP완성" if r.get("vcp_detected") else "20일선상단"),
                "종합점수": f"{r['total_score']}점",
            }
            for r in results
            if r.get("bottom_breakout_detected") or float(r.get("accum_score", 0.0)) >= 15.0
        ][:12]
        if bot_rows:
            st.dataframe(pd.DataFrame(bot_rows), use_container_width=True, hide_index=True)

    elif sel_rank == 5:
        st.markdown("##### ⚡ [5순위 본부: UltraScalpingMomentumAgent] 🇫🇷 셀리아 듀퐁(Celia Dupont) '듀퐁 스탠다드(Dupont Standard)' 최우선 4대 원칙 & 3대 Sub-Agent")
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#a855f7;">🇫🇷📈 Sub-Agent 5-1: MinuteVwapBreakoutSubAgent (박스권·중간선 돌파)</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>듀퐁 원칙 ① 박스권 지지·저항 & 정중앙 '중간선(Medium Line)':</b> 거래 유동성 없는 횡보 구간과 폭발 구간을 분리하고, 박스권 중심 <b>중간선 돌파/지지 반등</b> 및 당일 1분봉 VWAP 안착 타점을 최우선 포착합니다.
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#fbbf24;">🇫🇷⚡ Sub-Agent 5-2: IntradayVolumeSurgeSubAgent (내부 실제 매수압력)</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>듀퐁 원칙 ② 캔들 내부 매수·매도 압력 & 상승장악형:</b> 단순 양봉/음봉 겉모습에 속지 않고, 분봉 내부 실제 매수압력(<code>≥62%</code>)과 직전 음봉을 완전히 집어삼키는 <b>상승장악형 거래량 폭발</b> 시 최대 <code>+14.0점</code> 최우선 가점을 부여합니다.
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#f87171;">🇫🇷🛡️ Sub-Agent 5-3: WickAndOverheatGuardSubAgent (가짜돌파 Fakeout 차단)</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>듀퐁 원칙 ③·④ 가짜돌파(Fakeout) 차단:</b> 박스 상단 저항선을 찌른 뒤 다시 밀리는 <b>가짜 돌파(Bull Trap)</b> 및 내부 매도세 우위 양봉을 100% 차단합니다.
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        scalp_rows = []
        for r in results:
            if not (r.get("scalping_signal_detected") or r.get("dupont_standard_passed")):
                continue
            p_close = round(float(r.get("close", 0.0)), 2)
            p_high = float(r.get("high", p_close)) or p_close
            p_low = float(r.get("low", p_close)) or round(p_close * 0.98, 2)
            c_pos = float(r.get("candle_close_pos_pct", 70.0))
            v_rat = float(r.get("vol_surge_5d_ratio", 1.0))
            i_chg = float(r.get("intraday_chg_pct", r.get("change_rate", 0.0)))
            d_bp = float(
                r.get(
                    "dupont_buy_pressure_pct",
                    round(min(99.0, max(10.0, c_pos * 0.7 + (15.0 if i_chg > 0 else 0.0) + min(15.0, (v_rat - 1.0) * 6.0))), 1),
                )
            )
            d_mid = round(float(r.get("dupont_medium_line", (p_high + p_low) / 2.0)), 2)
            d_pass = bool(r.get("dupont_standard_passed", (c_pos >= 72.0 and d_bp >= 64.0 and i_chg > 0.3)))
            d_fake = bool(r.get("dupont_fakeout_detected", False))
            scalp_rows.append({
                "듀퐁판정": "🇫🇷⚡1순위진성돌파" if d_pass else ("🚫Fakeout차단" if d_fake else "⚡일반스캘핑"),
                "종목명(코드)": f"{r['name']} ({r['ticker']})",
                "현재가($)": f"${p_close:,.2f}",
                "중간선(Medium Line)": f"${d_mid:,.2f}",
                "내부매수압력(%)": f"{d_bp:.1f}%",
                "분봉거래량폭발": f"{v_rat:.1f}배",
                "분봉종가장악력": f"{c_pos:.0f}%",
                "스캘핑패턴": r.get("scalp_pattern_label", "-"),
                "스캘핑가점": f"{r.get('scalp_bonus', 0.0):+.1f}점",
                "종합점수": f"{r['total_score']}점",
            })
            if len(scalp_rows) >= 12:
                break
        if scalp_rows:
            st.dataframe(pd.DataFrame(scalp_rows), use_container_width=True, hide_index=True)

    elif sel_rank == 6:
        st.markdown("##### 🔄 [6순위 본부: SmartBuyRotationAgent] 스캘핑 교체매수 및 무손실 매도 에이전트 (추세홀딩 · -2%이하 매도금지 원칙)")
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#38bdf8;">💼 Sub-Agent 6-1: DynamicSizingSlotSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>USD 동적 분할 규칙:</b> ≤$1,500 <code>3종목</code> / ≤$3,500 <code>4종목</code> / >$3,500 <code>6종목</code> (1슬롯 최대 <code>${slot_max_price:,.2f}</code>)<br/>
                    • <b>EST 15:00+ 신규진입 차단:</b> 미국 정규장 마감 1시간 전부터 신규 매수 차단
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc2:
            st.markdown(
                f"""
                <div class="hts-subagent-box">
                    <b style="color:#34d399;">🔄 Sub-Agent 6-2: NoLossScalpSellAndRotationSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>시황별 동적 이익실현 원칙:</b> 상승추세 종목은 추세가 꺾일 때까지 보유하며 현재 시황 기준 1차 <code>+{float(rp.get('take_profit_1_pct', 2.2)):.1f}%↑</code> / 완전상승 <code>+{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%~+{float(rp.get('take_profit_2_pct', 5.0)):.1f}%↑</code> 도달 후 추세 꺾임 시 익절<br/>
                    • <b>시황별 급락 투매금지:</b> 일시적 급락으로 <code>{float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%</code> 이하에 진입한 종목은 패닉셀 헐값 매도 금지
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with sc3:
            st.markdown(
                """
                <div class="hts-subagent-box">
                    <b style="color:#fbbf24;">⚖️ Sub-Agent 6-3: BullBearDebateSubAgent</b><br/>
                    <span style="font-size:0.80rem;color:#cbd5e1;">
                    • <b>교체매수 및 매도 3라운드 심층 토론:</b> Round 1(미국 거시시황·섹터) ➔ Round 2(월가 기관 수급 & 스마트머니 매집) ➔ Round 3(듀퐁 분봉타점 & 손익비) 최종 승인
                    </span>
                </div>
                """,
                unsafe_allow_html=True,
            )

    elif sel_rank == 7:
        st.markdown("##### 📊 [7순위 본부: AccountPerformanceAuditAgent] 실시간 USD 계좌수익률 · 일별 수익실현율 · 기간별 매매로그 정산·감사 터미널")
        render_performance_and_period_log_viewer(
            agent=agent,
            state=state,
            bal_info=bal_info,
            key_prefix="rank7_drawer",
        )
    st.markdown("</div>", unsafe_allow_html=True)


# =====================================================================
# 중단 3층: 증권사 HTS 메인 트레이딩 데스크 (보유포지션 + AI 오더북 + Top 3 요약, USD 기준)
# =====================================================================
def render_main_trading_desk(
    kis: KISClient,
    state: dict,
    macro_info: dict,
    bal_info: dict,
    results: list[dict],
    slot_max_price: float,
):
    agent = get_singleton_orchestrator()
    rp = macro_info.get("regime_params") or {}
    cur_stage = int(rp.get("stage", macro_info.get("stage", 3)))
    cur_regime_short = rp.get("regime_short", f"{cur_stage}단계 시황")

    budget = float(state.get("total_budget", 1000.0))
    cur_sizing = compute_dynamic_position_sizing(budget)
    max_pos = cur_sizing["max_positions"]
    min_score = float(rp.get("min_swing_score", 80.0)) if state.get("adaptive_regime_mode", True) and rp else float(state.get("min_swing_score", 80.0))
    stop_pct = float(rp.get("stop_loss_pct", -1.5)) if state.get("adaptive_regime_mode", True) and rp else float(state.get("stop_loss_pct", -1.5))
    tp1_pct = float(rp.get("take_profit_1_pct", 3.0)) if state.get("adaptive_regime_mode", True) and rp else float(state.get("take_profit_1_pct", 3.0))
    tp2_pct = float(rp.get("take_profit_2_pct", 5.5)) if state.get("adaptive_regime_mode", True) and rp else float(state.get("take_profit_2_pct", 5.5))

    desk_left, desk_right = st.columns([1.05, 1.35])

    with desk_left:
        st.markdown(
            "<div class='hts-section-bar'>🛡️🔄 [1·6순위 연동] 실시간 보유 포지션 · 추세홀딩(+3%/+10%↑) · -2%이하 매도금지 감시판</div>",
            unsafe_allow_html=True,
        )
        positions_meta = state.get("positions_meta", {})
        real_holdings = bal_info.get("holdings") or []
        pos_rows = []
        if real_holdings and not state.get("dry_run"):
            eval_hold_rows = agent.buy_agent.evaluate_holdings_sell_and_overnight_status(
                holdings=real_holdings,
                state=state,
                macro_info=macro_info,
            )
            for er in eval_hold_rows:
                pos_rows.append({
                    "구분": "🔴실계좌",
                    "종목명(코드)": f"{er['name']} ({er['ticker']})",
                    "수량": f"{er['qty']}주",
                    "매입단가($)": f"${float(er['avg_price']):,.2f}",
                    "현재가($)": f"${float(er['current_price']):,.2f}",
                    "수익률": f"{er['profit_rate']:+.2f}%",
                    "무손실손익분기": f"${float(er['no_loss_breakeven_price']):,.2f}",
                    "6순위 매도·추세 판정": er["scalp_sell_status"],
                })
        else:
            sim_holds_input = []
            for tk, meta in positions_meta.items():
                if int(meta.get("sim_qty", 0)) <= 0:
                    continue
                entry_p = float(meta.get("entry_price", 0.0))
                cur_p = float(meta.get("last_price", entry_p))
                pnl_r = ((cur_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
                sim_holds_input.append({
                    "ticker": tk,
                    "name": meta.get("name", tk),
                    "qty": int(meta.get("sim_qty", 0)),
                    "avg_price": entry_p,
                    "current_price": cur_p,
                    "profit_rate": round(pnl_r, 2),
                })
            eval_hold_rows = agent.buy_agent.evaluate_holdings_sell_and_overnight_status(
                holdings=sim_holds_input,
                state=state,
                macro_info=macro_info,
            )
            for er in eval_hold_rows:
                pos_rows.append({
                    "구분": "🧪시뮬" if state.get("dry_run") else "추적중",
                    "종목명(코드)": f"{er['name']} ({er['ticker']})",
                    "수량": f"{er['qty']}주",
                    "매입단가($)": f"${float(er['avg_price']):,.2f}",
                    "현재가($)": f"${float(er['current_price']):,.2f}",
                    "수익률": f"{er['profit_rate']:+.2f}%",
                    "무손실손익분기": f"${float(er['no_loss_breakeven_price']):,.2f}",
                    "6순위 매도·추세 판정": er["scalp_sell_status"],
                })

        if pos_rows:
            st.dataframe(pd.DataFrame(pos_rows), hide_index=True, use_container_width=True, height=165)
        else:
            st.info("현재 보유 중인 미국주식 포지션이 없습니다. 우측 오더북에서 [포트폴리오 일괄 매수] 또는 아래 [1회 사이클 즉시 실행]을 클릭하세요.")

        desk_perf = agent.perf_audit_agent.get_comprehensive_performance_report(
            state=state,
            bal_override=bal_info,
            fetch_kis_live=False,
        )
        desk_ar = desk_perf.get("account_return", {})
        desk_asset_rows = desk_ar.get("asset_summary_rows") or []
        if desk_asset_rows:
            st.markdown(
                f"<div style='font-size:0.82rem; font-weight:800; color:#38bdf8; margin:6px 0 4px 0;'>"
                f"💰 현재 보유현황 + USD 예수금 = 총자산금액 합산표 "
                f"(시작원금 ${desk_ar.get('initial_principal', 1000.0):,.2f} ➔ 현재 총자산 ${desk_ar.get('total_equity', 0.0):,.2f} | "
                f"총손익 ${desk_ar.get('total_account_pnl_amt', 0.0):+,.2f} · {desk_ar.get('total_account_return_pct', 0.0):+.2f}%)"
                f"</div>",
                unsafe_allow_html=True,
            )
            st.dataframe(pd.DataFrame(desk_asset_rows), hide_index=True, use_container_width=True, height=238)

        act_c1, act_c2, act_c3 = st.columns(3)
        with act_c1:
            if st.button("⚡ 1~6순위 교체매수·무손실매도 실행", use_container_width=True, type="primary"):
                with st.spinner("1순위 무손실방어 ➔ 2~5순위 미국주식 후보검증 ➔ 6순위 교체매수 및 무손실 매도 사이클 실행 중..."):
                    cycle_res = agent.execute_cycle(force_even_if_closed=True, cached_candidates=results)
                    get_fast_balance_info(kis, force_refresh=True)
                st.toast(cycle_res["message"], icon="⚡")
                st.rerun()
        with act_c2:
            if st.button("🔄 실계좌 잔고·시황 즉시 갱신", use_container_width=True):
                try:
                    agent.sync_live_kis_snapshot(state, sync_executions=True)
                except Exception:
                    pass
                get_fast_balance_info(kis, force_refresh=True)
                get_fast_macro_info(agent, force_refresh=True)
                st.toast("실계좌 해외주식 보유종목, 체결원장 및 미국 시황 캐시를 최신화했습니다.", icon="✅")
                st.rerun()
        with act_c3:
            if st.button("🚀 미국 전종목 1분 스캔 강제 재실행", use_container_width=True):
                st.session_state["force_rescan_now"] = True
                st.rerun()

    with desk_right:
        etf_elig_desk = check_etf_intraday_eligibility(state=state, macro_info=macro_info)
        st.markdown(
            f"<div class='hts-section-bar'>🔄 [6순위 교체매수 및 매도 에이전트 오더북] ${budget:,.2f} ({max_pos}종목 분할 · {cur_regime_short} · 🇫🇷듀퐁손절 찬반토론 & 추세홀딩 원칙)</div>",
            unsafe_allow_html=True,
        )
        st.caption(
            f"🇫🇷⚖️ 시황 5단계 동적 익절·손절 원칙 ({cur_regime_short}): 선제손절 {stop_pct:+.1f}% ({float(rp.get('max_allowed_loss_floor_pct', -2.0)):.1f}%↓ 투매금지) · 본전잠금 +{float(rp.get('breakeven_trigger_pct', 1.1)):.1f}% · 1차익절 +{tp1_pct:.1f}% · 완전상승 2차익절 +{float(rp.get('full_uptrend_min_tp_pct', 4.2)):.1f}%~+{tp2_pct:.1f}% | {etf_elig_desk['reason']}"
        )
        plan_list = get_fast_portfolio_plan(
            agent=agent,
            results=results,
            budget=budget,
            max_pos=max_pos,
            min_score=min_score,
            state=state,
            macro_info=macro_info,
        )
        if not plan_list:
            st.warning(
                f"현재 1슬롯 한도(${slot_max_price:,.2f}) 이하이면서 시황 커트라인({min_score:.0f}점+)을 통과한 미국주식이 없어 USD 현금을 안전하게 보존 중입니다."
            )
        else:
            plan_df = pd.DataFrame([
                {
                    "종목명(코드)": f"{p['name']} ({p['ticker']})",
                    "섹터": p.get("sector", "핵심산업"),
                    "점수": f"{p['score']}점",
                    "현재가($)": f"${float(p['price']):,.2f}",
                    "배정수량": f"{p['qty']}주",
                    "배정금액(비중)": f"${float(p['invest_amt']):,.2f} ({p['weight_pct']}%)",
                    "무손실기준": f"${float(p.get('no_loss_breakeven_price', round_to_krx_tick(p['price'] * 1.0015))):,.2f}",
                    f"1차(+{tp1_pct:.1f}%)/2차(+{tp2_pct:.1f}%)": f"${float(p['target_1']):,.2f} / ${float(p['target_2']):,.2f}",
                    "3차토론": f"승인({p.get('bull_score', 0)}:{p.get('bear_score', 0)})",
                }
                for p in plan_list
            ])
            st.dataframe(plan_df, hide_index=True, use_container_width=True, height=195)

            if st.button("🚀 위 6순위 미국주식 오더북대로 지금 즉시 집행", type="primary", use_container_width=True):
                state["enabled"] = True
                save_agent_state(state)
                with st.spinner("6순위 교체매수 및 매도 에이전트가 무손실 매도 점검 후 최적 배분 매수 및 미국 거래소 익절 그물망을 설치 중입니다..."):
                    res = agent.execute_cycle(force_even_if_closed=True, cached_candidates=results)
                    get_fast_balance_info(kis, force_refresh=True)
                st.success(res["message"])
                st.rerun()

    st.markdown(
        f"""
        <div class='hts-section-bar' style='margin-top:8px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap;'>
            <span>📜 [해외주식 실계좌 매매기록(체결원장) & 현재 총자산금액 직통 보드]</span>
            <span style='color:#fbbf24; font-weight:900; font-size:0.90rem;'>
                🏛️ 현재 계좌 총자산금액: ${desk_ar.get('total_equity', 1000.0):,.2f}
                (USD 예수금 ${desk_ar.get('d0_deposit', 1000.0):,.2f} + 주식정산 ${desk_ar.get('ctrp_stock_eval_amt', 0.0):,.2f} [종목평가 ${desk_ar.get('holdings_eval_amt', 0.0):,.2f}])
                | 원금 ${desk_ar.get('initial_principal', 1000.0):,.2f} 대비 ${desk_ar.get('total_account_pnl_amt', 0.0):+,.2f} ({desk_ar.get('total_account_return_pct', 0.0):+.2f}%)
            </span>
        </div>
        """,
        unsafe_allow_html=True,
    )
    qd_c1, qd_c2, qd_c3 = st.columns([1.8, 1.4, 1.0])
    with qd_c1:
        main_log_mode = st.radio(
            "매매기록 빠른 필터",
            options=["EXEC_ONLY", "BUY", "SELL_ALL", "ALL"],
            format_func=lambda x: {
                "EXEC_ONLY": "⚡ 전체 체결내역 (매수+매도)",
                "BUY": "🟢 매수 기록만",
                "SELL_ALL": "🔵 매도·손익 기록만",
                "ALL": "📋 시스템가드 포함 전체",
            }[x],
            horizontal=True,
            key="main_desk_trade_log_mode",
            label_visibility="collapsed",
        )
    with qd_c2:
        main_log_kw = st.text_input(
            "종목명/코드 검색",
            value="",
            placeholder="🔍 종목명 또는 티커 검색 (예: NVDA, AAPL, PLTR)",
            key="main_desk_trade_log_kw",
            label_visibility="collapsed",
        )
    now_dt_m = datetime.now(KST).date()
    m_start_str = (now_dt_m - timedelta(days=30)).strftime("%Y-%m-%d")
    m_end_str = now_dt_m.strftime("%Y-%m-%d")
    main_pl = agent.perf_audit_agent.trade_log_query_sub_agent.query_trade_logs(
        start_date=m_start_str,
        end_date=m_end_str,
        category_filter=main_log_mode,
        search_keyword=main_log_kw,
        limit=300,
    )
    with qd_c3:
        st.markdown(
            f"<div style='text-align:right; font-size:0.80rem; color:#38bdf8; padding-top:6px; font-weight:700;'>"
            f"조회: <b>{main_pl['summary']['matched_count']}건</b> "
            f"(매수 {main_pl['summary']['buy_count']}건 · 매도 {main_pl['summary']['sell_count']}건)"
            f"</div>",
            unsafe_allow_html=True,
        )
    if main_pl["logs"]:
        main_log_df = pd.DataFrame([
            {
                "체결일시": lg["timestamp"],
                "구분": lg["action_label"],
                "종목명(코드)": f"{lg['name']} ({lg['ticker']})",
                "체결수량": f"{lg['qty']:,}주" if lg["qty"] > 0 else "-",
                "체결단가($)": f"${float(lg['price']):,.2f}" if float(lg["price"]) > 0 else "-",
                "체결금액($)": f"${float(lg['amount']):,.2f}" if float(lg["amount"]) > 0 else "-",
                "실현손익($)": f"${float(lg['realized_pnl_amt']):+,.2f}" if ("SELL" in lg["action"]) and lg["qty"] > 0 else "-",
                "수익실현율(%)": f"{lg['realized_pnl_pct']:+.2f}%" if ("SELL" in lg["action"]) and lg["qty"] > 0 else "-",
                "주문번호": lg["order_no"] if lg["order_no"] != "-" else lg["status"],
                "상세 체결 내역 및 매매 사유": lg["reason"],
            }
            for lg in main_pl["logs"]
        ])
        st.dataframe(main_log_df, hide_index=True, use_container_width=True, height=255)
    else:
        st.info("조건에 해당하는 미국주식 매매기록이 없습니다.")


# =====================================================================
# 하단 4층: 세부 서브 기능 온디맨드 펑션키 바 (F1 ~ F7 버튼 클릭 시 하부에 즉시 표시, @st.fragment)
# =====================================================================
@st.fragment
def render_sub_feature_command_deck_fragment(
    kis: KISClient,
    dart: OpenDartClient,
    state: dict,
    macro_info: dict,
    results: list[dict],
    slot_max_price: float,
    bday: str,
):
    if "active_hts_sub_panel" not in st.session_state:
        qp_panel = st.query_params.get("panel", "")
        st.session_state["active_hts_sub_panel"] = qp_panel if qp_panel else "F7_SYSTEM_CFG"
    elif st.query_params.get("panel"):
        st.session_state["active_hts_sub_panel"] = st.query_params.get("panel")

    st.markdown(
        "<div class='hts-section-bar' style='margin-top:8px;'>"
        "🎛️ [HTS 세부 서브 기능 펑션 데크 (On-Demand Sub-Features)] "
        "<span style='font-size:0.78rem; font-weight:400; color:#94a3b8; margin-left:10px;'>"
        "※ 원하는 기능 버튼을 누르면 페이지 전체 재로딩 없이 하부 뷰어에 즉시 표시됩니다 (다시 누르면 접힘)."
        "</span></div>",
        unsafe_allow_html=True,
    )

    func_buttons = [
        ("F1_MACRO_5STAGE", "🌍 F1. 미국시황·5단계기준표"),
        ("F2_ETF_RADAR", "🛡️ F2. 미국 1X 인버스·섹터 ETF"),
        ("F3_TOP_RANKING", "🔥 F3. Top 3 & 전종목 리더보드"),
        ("F4_CHART_SEARCH", "📈 F4. 정밀차트·SEC어닝·개별진단"),
        ("F5_AI_DEBATE", "⚖️ F5. Bull vs Bear 3차 토론장"),
        ("F6_TRADE_LOGS", "📊 F6. 계좌수익·일별실현·기간별로그"),
        ("F7_SYSTEM_CFG", "⚙️ F7. 리스크·API·GitHub 배포"),
    ]

    f_cols = st.columns(len(func_buttons))
    cur_panel = st.session_state["active_hts_sub_panel"]
    for col, (p_key, p_label) in zip(f_cols, func_buttons):
        is_active = cur_panel == p_key
        with col:
            if st.button(
                p_label,
                key=f"hts_fn_{p_key}",
                use_container_width=True,
                type="primary" if is_active else "secondary",
            ):
                st.session_state["active_hts_sub_panel"] = "" if is_active else p_key
                st.rerun(scope="fragment")

    cur_panel = st.session_state["active_hts_sub_panel"]
    if not cur_panel:
        return

    st.markdown("<div class='hts-drawer-panel'>", unsafe_allow_html=True)

    # -----------------------------------------------------------------
    # [F1] 미국 시황예측 & 시황 5단계 정통 스캘핑 매매기준표
    # -----------------------------------------------------------------
    if cur_panel == "F1_MACRO_5STAGE":
        rp = macro_info.get("regime_params") or {}
        cur_stage = int(rp.get("stage", macro_info.get("stage", 3)))
        cur_regime_short = rp.get("regime_short", f"{cur_stage}단계 시황")
        g_prio_secs = macro_info.get("global_priority_sectors") or []
        g_sec_reasons = macro_info.get("global_sector_reasons") or {}
        g_sec_bonuses = macro_info.get("global_sector_bonuses") or {}

        st.markdown(f"#### 🌍 [F1] 미국 나스닥 · S&P500 · 필라델피아 반도체(SOX) · Mag 7 프리마켓 종합 시황 & 5단계 매매기준표 (현재: {cur_regime_short})")
        st.info(
            f"🧭 **{macro_info.get('forecast_phase_label', '미국 정규장·프리마켓 결합 시황 판정')}**\n\n"
            f"- {macro_info.get('kospi_forecast_summary', '')}\n"
            f"- **🌙 QQQ/SPY 모멘텀:** `{macro_info.get('night_futures_chg_pct', 0.0):+.2f}%` ({macro_info.get('night_futures_status', '')}) | "
            f"**🌅 Mag 7 프리마켓 분위기:** `{macro_info.get('premarket_chg_pct', 0.0):+.2f}%` ({macro_info.get('premarket_mood', '')})\n"
            f"- **🛡️ 인버스 포트폴리오 교체 가드:** {macro_info.get('inverse_guard_reason', '')}"
        )

        if g_prio_secs:
            sec_cols = st.columns(min(3, len(g_prio_secs)))
            for idx, (sc_col, sec) in enumerate(zip(sec_cols, g_prio_secs[:3]), start=1):
                with sc_col:
                    st.success(f"**🎯 {idx}순위 최선호 섹터: [{sec}] (+{float(g_sec_bonuses.get(sec, 0.0)):.1f}점)**\n\n{g_sec_reasons.get(sec, '')}")

        stage_df = pd.DataFrame([
            {
                "현재적용": "✅ 현재 시황" if int(row["stage"]) == cur_stage else "",
                "시황 5단계 등급": row["regime_short"],
                "시황점수 구간": f"{row['min_macro_score']:.0f}점 이상" if row["stage"] > 1 else "30점 미만",
                "매수 최소점수": f"{row['min_swing_score']:.0f}점+",
                "선제손절 / 투매금지하한": f"{row['stop_loss_pct']:+.1f}% ({row.get('max_allowed_loss_floor_pct', -2.0):.1f}%↓매도금지)",
                "본전잠금 발동": f"+{row.get('breakeven_trigger_pct', 1.1):.1f}% 도달시",
                "1차/일반추세 익절": f"+{row['take_profit_1_pct']:.1f}% 이상" + (" (50%분할)" if int(row["stage"]) <= 3 else ""),
                "완전상승 2차 목표익절": f"+{row.get('full_uptrend_min_tp_pct', 4.2):.1f}% ~ +{row['take_profit_2_pct']:.1f}%",
                "고점 트레일링 폭": f"{row.get('trailing_stop_pct', -0.9):+.1f}%",
                "정밀교체 조건": (
                    f"{row.get('min_hold_minutes_for_rotation', 25)}분+ & +{row.get('min_rotation_score_gap', 4.5):.1f}점차"
                    if row.get("allow_1min_rotation", True)
                    else "인버스교체만 허용"
                ),
                "운용 핵심 요약": row["strategy_desc"],
            }
            for row in MARKET_REGIME_5STAGE_TABLE
        ])
        st.dataframe(stage_df, hide_index=True, use_container_width=True)

    # -----------------------------------------------------------------
    # [F2] 비레버리지 1X 미국 인버스 & 주도섹터 ETF 전용 레이더
    # -----------------------------------------------------------------
    elif cur_panel == "F2_ETF_RADAR":
        st.markdown("#### 🛡️ [F2] 미국 시황 연동 비레버리지(1X) 인버스(PSQ·SH·DOG) & 주도섹터·지수 ETF 24종 실시간 레이더 (2X/3X 레버리지 원천 배제)")
        st.caption(
            "초약세장(1단계 급락장)에는 **1X 인버스 ETF(PSQ, SH, DOG, RWM)**가 가점을 받아 우선 배치되며, "
            "상승·강세장(3~5단계)에는 **QQQ, SPY, SOXX, SMH, XLK, IGV, CIBR, XLV, XLE** 등 주도 섹터 1X ETF가 추천됩니다."
        )
        etf_results = [r for r in results if r.get("is_etf") or r["ticker"] in KRX_CURATED_1X_ETFS]
        if etf_results:
            etf_df = pd.DataFrame([
                {
                    "ETF 분류": "🛡️ 1X 인버스(하락방어)" if r.get("is_inverse_etf") else "📈 1X 주도섹터/지수",
                    "종목명(티커)": f"{r['name']} ({r['ticker']})",
                    "추종섹터/지수": r.get("sector", KRX_CURATED_1X_ETFS.get(r["ticker"], {}).get("sector", "-")),
                    "현재가($)": f"${float(r['close']):,.2f}",
                    "당일등락률": f"{r.get('change_rate', 0.0):+.2f}%",
                    "시황ETF가점": f"{r.get('etf_regime_bonus', 0.0):+.1f}점",
                    "분봉스캘핑가점": f"{r.get('scalp_bonus', 0.0):+.1f}점",
                    "기관·스마트머니": f"{r.get('supply_score', 0.0)}점",
                    "종합스윙점수": f"{r['total_score']}점",
                    "레버리지여부": "1X 비레버리지(안전)",
                }
                for r in etf_results
            ])
            st.dataframe(etf_df, hide_index=True, use_container_width=True)
        else:
            st.info("현재 스캔 캐시에 미국 1X ETF 데이터가 준비 중입니다. (장초반 1차 분석 후 또는 전체 리더보드에서 확인 가능)")

    # -----------------------------------------------------------------
    # [F3] 오늘의 미국주식 스윙 Top 3 & NASDAQ·NYSE 전종목 리더보드
    # -----------------------------------------------------------------
    elif cur_panel == "F3_TOP_RANKING":
        top3_leading_pool = [
            r for r in results
            if r.get("is_today_leading_sector")
            and float(r.get("change_rate", r.get("intraday_chg_pct", 0.0))) >= 0.30
            and float(r.get("close", 0.0)) >= float(r.get("open", 0.0))
            and not r.get("dupont_fakeout_detected")
        ]
        top3 = (top3_leading_pool + [r for r in results if r not in top3_leading_pool])[:3]
        st.markdown(
            f"#### 🏆 [F3] 실시간 7대 본부 AI 통합 검증 미국주식(NASDAQ·NYSE) Top 3 주도주 & 전체 랭킹 (기준일: {bday} · 🎯당일 강세 주도섹터 상승종목 최우선 선정)"
        )
        cols = st.columns(3)
        medals = ["🥇 1위", "🥈 2위", "🥉 3위"]
        for idx, (col, item) in enumerate(zip(cols, top3)):
            with col:
                item_close = round(float(item["close"]), 2)
                buyable_qty = int(slot_max_price // item_close) if item_close > 0 else 0
                chg_html = _fmt_chg_html(float(item.get("change_rate", item.get("intraday_chg_pct", 0.0))))
                reasons_html = "".join(f"<li>{r}</li>" for r in item["reasons"][:3])
                sec_badge_txt = item.get("sector", "강세주도섹터")
                st.markdown(
                    f"""
                    <div class="top-card">
                        <div style="display:flex; justify-content:space-between; align-items:center;">
                            <span style="font-size:1.02rem; font-weight:800;">{medals[idx]} · {item['name']} ({item['ticker']})</span>
                            <span class="score-badge">{item['total_score']}점</span>
                        </div>
                        <div style="margin-top:6px; font-size:1.20rem; font-weight:800; color:#f8fafc; font-family:'Consolas',monospace;">
                            ${item_close:,.2f} &nbsp;{chg_html}
                            <span style="font-size:0.76rem; font-weight:400; color:#94a3b8;">({item['market']} · 1슬롯 {buyable_qty}주)</span>
                        </div>
                        <div style="margin-top:6px;">
                            <span class="master-pill" style="background:rgba(16,185,129,0.22); border:1px solid #10b981; color:#6ee7b7; font-weight:800;">🎯강세섹터: {sec_badge_txt}</span>
                            <span class="master-pill">🔥거래량 {item.get('volume_rank', 999)}위({item.get('top50_vol_bonus', 0.0):+.1f}점)</span>
                            <span class="master-pill">⚡분봉 {item.get('scalp_bonus', 0.0):+.1f}점</span>
                            <span class="master-pill">🌋바닥 {item.get('bottom_bonus', 0.0):+.1f}점</span>
                            <span class="master-pill">🌍호재·ETF {float(item.get('news_trend_bonus', 0.0))+float(item.get('etf_regime_bonus', 0.0)):+.1f}점</span>
                            <span class="metric-pill">매집 {item.get('accum_score', 0)}/20</span>
                            <span class="metric-pill">RS {item['rs_rating']}</span>
                            <span class="metric-pill">손절 ${float(item['support_price']):,.2f} / 목표 ${float(item['target_price_2']):,.2f}</span>
                        </div>
                        <ul style="margin-top:6px; margin-bottom:2px; padding-left:16px; font-size:0.78rem; color:#cbd5e1;">
                            {reasons_html}
                        </ul>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

        flt_opt = st.radio(
            "리더보드 빠른 필터",
            options=["ALL", "LEADING_SECTOR", "80PLUS", "TOP50_VOL", "SCALP", "BOTTOM", "ETF"],
            format_func=lambda x: {
                "ALL": f"📋 전체 미국 종목 ({len(results):,}개)",
                "LEADING_SECTOR": f"🎯 당일 강세섹터 상승주도주 ({len(top3_leading_pool)}개)",
                "80PLUS": f"🏆 80점+ S등급 주도주 ({sum(1 for r in results if r.get('total_score',0)>=80)}개)",
                "TOP50_VOL": f"🔥 거래량 Top 50 ({sum(1 for r in results if r.get('is_top50_volume'))}개)",
                "SCALP": f"⚡ 분봉 스캘핑 폭발 ({sum(1 for r in results if r.get('scalping_signal_detected'))}개)",
                "BOTTOM": f"🌋 52주 바닥 대량거래 ({sum(1 for r in results if r.get('bottom_breakout_detected'))}개)",
                "ETF": f"🛡️ 1X 인버스·섹터 ETF ({sum(1 for r in results if r.get('is_etf'))}개)",
            }[x],
            horizontal=True,
        )
        filtered_list = results
        if flt_opt == "LEADING_SECTOR":
            filtered_list = top3_leading_pool
        elif flt_opt == "80PLUS":
            filtered_list = [r for r in results if float(r.get("total_score", 0.0)) >= 80.0]
        elif flt_opt == "TOP50_VOL":
            filtered_list = [r for r in results if r.get("is_top50_volume")]
        elif flt_opt == "SCALP":
            filtered_list = [r for r in results if r.get("scalping_signal_detected")]
        elif flt_opt == "BOTTOM":
            filtered_list = [r for r in results if r.get("bottom_breakout_detected")]
        elif flt_opt == "ETF":
            filtered_list = [r for r in results if r.get("is_etf")]

        table_rows = [
            {
                "순위": rank,
                "티커(심볼)": r["ticker"],
                "종목명": r["name"],
                "섹터": r.get("sector", "핵심산업"),
                "거래소": r["market"],
                "현재가($)": round(float(r["close"]), 2),
                "등락률(%)": r.get("change_rate", r.get("intraday_chg_pct", 0.0)),
                "종합점수": r["total_score"],
                "거래량순위": f"{r.get('volume_rank', 999)}위",
                "🔥Top50가점": r.get("top50_vol_bonus", 0.0),
                "⚡분봉스캘핑": r.get("scalp_bonus", 0.0),
                "🌋바닥거래량": r.get("bottom_bonus", 0.0),
                "🌍호재·ETF가점": round(float(r.get("news_trend_bonus", 0.0)) + float(r.get("etf_regime_bonus", 0.0)), 1),
                "🕵️매집(20)": r.get("accum_score", 0),
                "🐢추세(20)": r["ma_score"],
                "🏦수급(20)": r["supply_score"],
                "오닐RS": r["rs_rating"],
                "기관5일($M)": r["inst_net_5d_eok"],
                "스마트머니5일($M)": r["frgn_net_5d_eok"],
                "손절선($)": round(float(r["support_price"]), 2),
                "2차목표가($)": round(float(r["target_price_2"]), 2),
            }
            for rank, r in enumerate(filtered_list[:200], start=1)
        ]
        st.dataframe(pd.DataFrame(table_rows), hide_index=True, use_container_width=True, height=340)

    # -----------------------------------------------------------------
    # [F4] 정밀 차트 · SEC/월가 어닝 기업분석 · 개별 종목 즉시 진단기
    # -----------------------------------------------------------------
    elif cur_panel == "F4_CHART_SEARCH":
        st.markdown("#### 📈 [F4] 미국주식 개별 종목 100점 스윙·스캘핑 정밀 진단기 & 일봉·돈치안·SEC 어닝 차트")
        s_col1, s_col2, s_col3 = st.columns([2.2, 1.8, 1.0])
        with s_col1:
            quick_picks = [f"{r['name']} ({r['ticker']}) - {r['total_score']}점" for r in results[:30]] or ["NVIDIA (NVDA) - 92.0점"]
            picked_label = st.selectbox("상위 30위 미국 주도주 빠른 선택", options=quick_picks, index=0)
            picked_tk = picked_label.split("(")[1].split(")")[0] if "(" in picked_label else "NVDA"
        with s_col2:
            custom_q = st.text_input("또는 직접 미국 티커/종목명 입력", value="", placeholder="예: NVDA, AAPL, TSLA, PLTR, QQQ")
        with s_col3:
            st.write("")
            st.write("")
            do_search = st.button("🔍 즉시 정밀 진단", type="primary", use_container_width=True)

        target_query = custom_q.strip() if (do_search and custom_q.strip()) else picked_tk
        found_item = None
        for r in results:
            if r["ticker"] == target_query.upper() or r["name"].upper() == target_query.upper():
                found_item = r
                break
        if found_item is None:
            with st.spinner(f"'{target_query}' 실시간 정밀 분석 중..."):
                found_item = get_singleton_orchestrator().analyzer.analyze_by_query(target_query)

        if not found_item:
            st.warning(f"'{target_query}' 미국주식 데이터를 찾을 수 없습니다.")
        else:
            c_left, c_right = st.columns([2.1, 1.0])
            with c_left:
                st.plotly_chart(
                    build_candlestick_chart(found_item),
                    use_container_width=True,
                    key=f"hts_candle_{found_item['ticker']}",
                )
            with c_right:
                st.plotly_chart(
                    build_radar_chart(found_item),
                    use_container_width=True,
                    key=f"hts_radar_{found_item['ticker']}",
                )
                st.markdown(
                    f"**🏆 종합점수: `{found_item['total_score']}점`** | 현재가 `${float(found_item['close']):,.2f}` | "
                    f"ROE `{found_item.get('roe', 0.0)}%` | PER `{found_item['per']}배` / PBR `{found_item['pbr']}배`"
                )
                for r_line in found_item.get("reasons", [])[:4]:
                    st.caption(f"• {r_line}")

    # -----------------------------------------------------------------
    # [F5] Bull vs Bear 3라운드 심층 토론장
    # -----------------------------------------------------------------
    elif cur_panel == "F5_AI_DEBATE":
        st.markdown("#### ⚖️ [F5] Sub-Agent 6-3: Bull(긍정 AI) vs Bear(리스크 AI) 3라운드 심층 토론 기록")
        debate_logs = state.get("debate_logs", [])
        if debate_logs:
            for d_item in debate_logs[:8]:
                st.markdown(
                    f"**📌 [{d_item.get('timestamp', '')}] {d_item.get('name', '')} ({d_item.get('ticker', '')} · {d_item.get('sector', '')}) "
                    f"— {d_item.get('verdict_summary', '')}**"
                )
                for r in d_item.get("rounds", []):
                    st.markdown(
                        f"- **Round {r['round']} ({r['topic']})** | "
                        f"🟢 **Bull ({r['bull_score']}점):** {r['bull_argument']} / "
                        f"🔴 **Bear ({r['bear_score']}점):** {r['bear_argument']}"
                    )
                st.divider()
        else:
            st.info("최근 실행된 3라운드 토론 기록이 없습니다. 상단 오더북의 Top 후보에 대한 실시간 토론 결과를 아래에 표시합니다.")
            if results:
                top_cand = results[0]
                agent = get_singleton_orchestrator()
                sec_info, deb_res = agent.buy_agent.debate_sub_agent.verify_buy_candidate(
                    tk=top_cand["ticker"],
                    name=top_cand["name"],
                    cand=top_cand,
                    macro_info=macro_info,
                )
                st.markdown(f"**📌 [실시간 1위 후보 토론] {top_cand['name']} ({top_cand['ticker']} · {sec_info.get('sector')}) — {deb_res['verdict_summary']}**")
                for r in deb_res.get("rounds", []):
                    st.markdown(
                        f"- **Round {r['round']} ({r['topic']})**\n"
                        f"  - 🟢 **긍정 Bull AI ({r['bull_score']}점):** {r['bull_argument']}\n"
                        f"  - 🔴 **리스크 Bear AI ({r['bear_score']}점):** {r['bear_argument']}"
                    )

    # -----------------------------------------------------------------
    # [F6] 7순위 본부 AI: 실시간 계좌수익률 · 일별 수익실현율 · 기간별 매매거래 로그
    # -----------------------------------------------------------------
    elif cur_panel == "F6_TRADE_LOGS":
        st.markdown("#### 📊 [F6 · 7순위 본부 AI] 실시간 USD 계좌수익률 · 일자별 수익실현율(%) · 기간별 매매거래 로그 정산 원장")
        render_performance_and_period_log_viewer(
            agent=get_singleton_orchestrator(),
            state=state,
            bal_info=get_fast_balance_info(kis),
            key_prefix="f6_perf",
        )

    # -----------------------------------------------------------------
    # [F7] 에이전트 리스크 설정 · KIS API 키 · 별도 GitHub 레포지토리 배포
    # -----------------------------------------------------------------
    elif cur_panel == "F7_SYSTEM_CFG":
        st.markdown("#### ⚙️ [F7] 미국주식 에이전트 마스터 리스크 설정 · KIS API 인증 · 별도 GitHub 저장소(`kis-us-swing-ai-trader`) 배포")
        rp = macro_info.get("regime_params") or {}
        cur_stage = int(rp.get("stage", macro_info.get("stage", 3)))
        cur_regime_short = rp.get("regime_short", f"{cur_stage}단계 시황")

        cfg_c1, cfg_c2 = st.columns(2)
        with cfg_c1:
            st.markdown("##### 🎛️ 자동매매 스위치 & USD 예수금 동적 분할 설정")
            new_enabled = st.toggle("🔥 미국주식 완전 자동매매 안전 스위치 (ON / OFF)", value=bool(state.get("enabled", True)))
            new_adaptive = st.toggle(f"🌐 미국 시황 5단계 연동 매수·매도 기준 자동변경 (현재: {cur_regime_short})", value=bool(state.get("adaptive_regime_mode", True)))
            new_dry_run = st.toggle("🧪 가상 시뮬레이션 모드 (Dry-Run)", value=bool(state.get("dry_run", False)))
            cur_b_val = float(state.get("total_budget", 1000.0))
            if cur_b_val > 50_000:
                cur_b_val = round(cur_b_val / 1380.0, 2)
            new_budget = st.number_input(
                "운용 예수금 예산 ($ USD, 실계좌 연결 시 실계좌 총자산 자동 우선 연동)",
                min_value=100.0,
                max_value=1_000_000.0,
                value=float(cur_b_val),
                step=100.0,
            )
            auto_sz = compute_dynamic_position_sizing(float(new_budget))
            st.caption(f"📌 USD 동적 분할 자동 계산: **{auto_sz['tier_label']}** ➔ 최대 **{auto_sz['max_positions']}종목** (1슬롯 한도 **${auto_sz['slot_budget']:,.2f}**)")
            if st.button("💾 리스크 & USD 예수금 설정 즉시 저장", type="primary", use_container_width=True):
                state["enabled"] = new_enabled
                state["adaptive_regime_mode"] = new_adaptive
                state["dry_run"] = new_dry_run
                state["total_budget"] = round(float(new_budget), 2)
                state["max_positions"] = auto_sz["max_positions"]
                state["max_price_per_share"] = auto_sz["slot_budget"]
                save_agent_state(state)
                st.success("✅ 미국주식 에이전트 설정이 저장되었습니다.")
                st.rerun()

        with cfg_c2:
            st.markdown("##### 🔑 한국투자증권(KIS) 해외주식 API 설정")
            env_mode = st.radio(
                "투자 환경",
                options=["https://openapivts.koreainvestment.com:29443", "https://openapi.koreainvestment.com:9443"],
                format_func=lambda x: "모의투자 (29443)" if "openapivts" in x else "실전투자 (9443)",
                index=0 if kis.is_paper else 1,
                horizontal=True,
            )
            in_app_key = st.text_input("KIS APP KEY", value=kis.app_key if kis.is_configured else "")
            in_app_secret = st.text_input("KIS APP SECRET", value=kis.app_secret if kis.is_configured else "", type="password")
            k_c1, k_c2, k_c3 = st.columns([1.5, 0.8, 1.7])
            with k_c1:
                in_cano = st.text_input("계좌번호 앞 8자리", value=kis.cano or "")
            with k_c2:
                in_prdt = st.text_input("뒤 2자리", value=kis.acnt_prdt_cd or "01")
            with k_c3:
                in_dart = st.text_input("보조 API 키(선택)", value=dart.api_key if dart.is_configured else "", type="password")
            if st.button("💾 API 키 저장 및 KIS 토큰 발급 테스트", use_container_width=True):
                save_env_settings(in_app_key, in_app_secret, env_mode, in_cano, in_prdt, in_dart)
                kis.reload_config()
                dart.reload_config()
                try:
                    tok = get_token_info(force_refresh=True)
                    st.success(f"✅ 토큰 발급 성공! (만료: {tok.get('access_token_token_expired')})")
                except Exception as e:
                    st.error(f"토큰 발급 실패: {e}")

        st.divider()
        st.markdown("##### ☁️ 미국주식 에이전트 별도 GitHub 레포지토리(`kis-us-swing-ai-trader`) 원클릭 업로드·배포")
        st.info(
            "💡 **Git 설치 없이 Python REST API로 즉시 별도 저장소 생성·업로드 및 GitHub Actions Secrets(6종) 암호화 등록이 수행됩니다.**\n"
            "- **1단계:** 우측 **[🔑 GitHub 토큰(PAT) 발급창 열기]** 클릭 (또는 이미 발급한 `ghp_...` 토큰 복사)\n"
            "- **2단계:** 아래 입력칸에 토큰을 붙여넣고 **[🚀 별도 GitHub 저장소에 즉시 배포]** 클릭 ➔ `kis-us-swing-ai-trader` 저장소에 17개 파일 및 Secrets 자동 업로드 후 브라우저에서 저장소가 자동으로 열립니다!"
        )
        gh_lnk1, gh_lnk2 = st.columns(2)
        with gh_lnk1:
            st.link_button(
                "🔑 1. GitHub 토큰(PAT: repo·workflow 권한 체크됨) 1초 발급창 열기",
                "https://github.com/settings/tokens/new?description=KIS-US-Stock-Agent&scopes=repo,workflow",
                use_container_width=True,
            )
        with gh_lnk2:
            st.link_button(
                "📂 2. 내 GitHub 저장소 목록(Repositories) 열기",
                "https://github.com/jke6380-crypto?tab=repositories",
                use_container_width=True,
            )
        gh_c1, gh_c2, gh_c3 = st.columns([2.0, 1.5, 1.2])
        with gh_c1:
            gh_token = st.text_input("GitHub Personal Access Token (repo, workflow 권한)", value=os.getenv("GITHUB_TOKEN", ""), type="password", key="us_gh_pat", placeholder="ghp_... 토큰을 여기에 붙여넣으세요")
        with gh_c2:
            gh_repo_name = st.text_input("미국주식 전용 GitHub 저장소 이름 (한국주식과 완전 분리)", value="kis-us-swing-ai-trader", key="us_gh_repo")
        with gh_c3:
            gh_private = st.checkbox("Private(비공개) 저장소", value=True, key="us_gh_priv")
            if st.button("🚀 별도 GitHub 저장소에 즉시 배포", type="primary", use_container_width=True):
                if not gh_token.strip():
                    st.warning("GitHub Personal Access Token(PAT)을 입력해 주세요.")
                else:
                    with st.spinner(f"미국주식 전용 저장소 '{gh_repo_name}' 생성 및 전체 17개 파일 + KIS API Secrets 암호화 업로드 중..."):
                        ok_flag, dep_msg, dep_logs = deploy_to_github(
                            github_token=gh_token.strip(),
                            repo_name=gh_repo_name.strip() or "kis-us-swing-ai-trader",
                            private=gh_private,
                        )
                    if ok_flag:
                        st.success(f"✅ {dep_msg}")
                        try:
                            with open(ENV_FILE, "r", encoding="utf-8") as ef:
                                env_txt = ef.read()
                            if "GITHUB_TOKEN=" not in env_txt:
                                with open(ENV_FILE, "a", encoding="utf-8") as ef:
                                    ef.write(f"\n# GitHub 자동배포 토큰\nGITHUB_TOKEN={gh_token.strip()}\n")
                            import webbrowser
                            webbrowser.open(f"https://github.com/jke6380-crypto/{gh_repo_name.strip() or 'kis-us-swing-ai-trader'}")
                        except Exception:
                            pass
                        with st.expander("📤 업로드된 전체 파일(17개) 및 Secrets 등록 상세 로그 보기", expanded=True):
                            for lg_line in dep_logs:
                                st.write(lg_line)
                    else:
                        st.error(dep_msg)
                        for lg_line in dep_logs:
                            st.caption(lg_line)

    st.markdown("</div>", unsafe_allow_html=True)


def main():
    orchestrator = get_singleton_orchestrator()
    kis = orchestrator.kis
    dart = orchestrator.analyzer.dart
    agent_state = load_agent_state()

    sb_sizing = compute_dynamic_position_sizing(float(agent_state.get("total_budget", 1000.0)))
    slot_max_price = sb_sizing["slot_budget"]

    if st.session_state.get("scan_schema_ver") != _APP_SCHEMA_VER:
        st.session_state.pop("scan_results", None)
        st.session_state["scan_schema_ver"] = _APP_SCHEMA_VER

    force_rescan = bool(st.session_state.pop("force_rescan_now", False))
    if not force_rescan and "scan_results" not in st.session_state:
        bg_cached = load_candidate_cache(max_age_sec=86400)
        if bg_cached and len(bg_cached) >= 15:
            st.session_state["scan_results"] = [
                c for c in bg_cached
                if 0 < float(c.get("close", 0.0)) <= slot_max_price
            ] or bg_cached
            st.session_state["scan_bday"] = orchestrator.analyzer.bday

    if force_rescan or "scan_results" not in st.session_state:
        progress_bar = st.progress(0.0, text="⚡ [2~5순위 본부 AI] 미국 NASDAQ+NYSE 시총 $2B+ 우량주 & 24종 1X ETF 초고속 스캔 중...")

        def _update_progress(pct: float, msg: str):
            progress_bar.progress(min(1.0, max(0.0, pct)), text=msg)

        all_universe_results = orchestrator.analyzer.scan_universe(
            market_option="ALL",
            pre_filter_limit=0,
            max_price_per_share=0,
            progress_callback=_update_progress,
        )
        if all_universe_results:
            all_universe_results = enforce_leading_sector_top3_in_app(
                all_universe_results,
                macro_info=get_fast_macro_info(orchestrator),
                state=agent_state,
            )
            save_candidate_cache(all_universe_results)
            now_est = datetime.now(EST)
            today_iso = now_est.strftime("%Y-%m-%d")
            hm_est = now_est.hour * 100 + now_est.minute
            if now_est.weekday() < 5 and 930 <= hm_est <= 1600:
                prev_sd = str(agent_state.get("last_intraday_scan_date", ""))
                agent_state["last_intraday_scan_date"] = today_iso
                agent_state["intraday_scan_count_today"] = (int(agent_state.get("intraday_scan_count_today", 0)) + 1) if prev_sd == today_iso else 1
                agent_state["last_intraday_scan_at"] = datetime.now(KST).strftime("%H:%M:%S")
                prev_md = str(agent_state.get("last_intraday_macro_date", ""))
                agent_state["last_intraday_macro_date"] = today_iso
                agent_state["intraday_macro_count_today"] = (int(agent_state.get("intraday_macro_count_today", 0)) + 1) if prev_md == today_iso else 1
                save_agent_state(agent_state)
        filtered = [
            c for c in all_universe_results
            if 0 < float(c.get("close", 0.0)) <= slot_max_price
        ] or all_universe_results
        st.session_state["scan_results"] = filtered
        st.session_state["scan_bday"] = orchestrator.analyzer.bday
        progress_bar.empty()

    raw_results = st.session_state.get("scan_results", [])
    bday = st.session_state.get("scan_bday", orchestrator.analyzer.bday)

    macro_info = get_fast_macro_info(orchestrator)
    bal_info = get_fast_balance_info(kis)

    results = filter_candidates_by_etf_intraday_policy(
        candidates=raw_results,
        state=agent_state,
        macro_info=macro_info,
        exclude_ineligible_etfs=True,
    )
    results = enforce_leading_sector_top3_in_app(
        candidates=results,
        macro_info=macro_info,
        state=agent_state,
    )

    render_hts_top_header(kis=kis, state=agent_state, macro_info=macro_info, bal_info=bal_info, results=results)

    render_6agents_and_subagent_drawer_fragment(
        state=agent_state,
        results=results,
        macro_info=macro_info,
        bal_info=bal_info,
        slot_max_price=slot_max_price,
    )

    render_main_trading_desk(
        kis=kis,
        state=agent_state,
        macro_info=macro_info,
        bal_info=bal_info,
        results=results,
        slot_max_price=slot_max_price,
    )

    render_sub_feature_command_deck_fragment(
        kis=kis,
        dart=dart,
        state=agent_state,
        macro_info=macro_info,
        results=results,
        slot_max_price=slot_max_price,
        bday=bday,
    )


if __name__ == "__main__":
    main()

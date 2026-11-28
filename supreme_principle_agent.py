import os
import re
import json
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SUPREME_PRINCIPLES_FILE = os.path.join(BASE_DIR, "supreme_principles.json")
TRADE_LOG_FILE = os.path.join(BASE_DIR, "trade_logs.json")
AGENT_STATE_FILE = os.path.join(BASE_DIR, "agent_state.json")


CORE_PRINCIPLES_LIST = [
    {
        "id": "PRINCIPLE_01",
        "order": 1,
        "code": "NO_MARGIN_TRADING",
        "title": "제1대원칙: 절대로 미수거래를 하지 않는다",
        "description": (
            "모든 매수 주문은 미수금이 0원(has_margin_debt=False)이고 한투 D+2/D+0 예수금 및 "
            "TTTC8908R(미수없는 매수가능수량·금액)의 100% 순수 현금 범위 내에서만 집행한다."
        ),
        "rule_text": (
            "절대로 미수(Margin) 거래를 하지 않는다. 모든 매수 주문은 반드시 미수금이 0원(has_margin_debt=False)이고, "
            "한국투자증권 D+2 정산예수금(d2_deposit), D+0 예수금(d0_deposit), 그리고 매수가능조회 API(TTTC8908R)의 "
            "'미수없는 현금 매수가능금액(nrcvb_buy_amt)' 및 '미수없는 매수가능수량(nrcvb_buy_qty)'의 100% 현금 범위 내에서만 집행한다. "
            "미수 발생 가능성이 단 1원이라도 감지되면 다른 모든 에이전트의 매수 승인 명령을 즉시 기각(VETO)한다."
        ),
        "enabled": True,
        "immutable": True,
        "enforcement_level": "ABSOLUTE_VETO",
        "enforced_by": "Sub-Agent 0-1: NoMarginAbsoluteGuardSubAgent",
        "created_at": "2026-11-10 23:21:00",
    },
    {
        "id": "PRINCIPLE_02",
        "order": 2,
        "code": "EQUAL_WEIGHT_DIVERSIFICATION",
        "title": "제2대원칙: 항상 균등한 비율(1/N)로 분할 투자하며 단일 종목 몰빵을 절대 금지한다",
        "description": (
            "예수금 구간별 분할투자 원칙(100만↓ 3종목[33.3%], 200만↓ 4종목[25.0%], 500만↓·초과 6종목[16.7%])에 따라 "
            "항상 1/N 균등 비율로만 투자한다. 이미 보유 중인 종목의 중복 추가매수(몰빵)를 즉시 기각(VETO)하고, "
            "1슬롯 균등 예산을 초과하는 주문 수량은 강제 축소(OVERRIDE)한다."
        ),
        "rule_text": (
            "과거 단일 종목에 몰빵하여 큰 손실이 발생했던 오류를 원천 차단하기 위해, 금액 구간별 분할투자 원칙"
            "(100만원 이하 3종목 각 33.3% 균등 / 200만원 이하 4종목 각 25.0% 균등 / 500만원 이하 및 초과 6종목 각 16.7% 균등)에 따라 "
            "항상 모든 종목에 균등한 비율(1/N)로 투자한다. 이미 보유 중인 종목에 대한 추가 중복매수(몰빵)는 즉시 거부(VETO)하며, "
            "어떤 종목도 1슬롯 균등 배정 금액을 초과하여 매수할 수 없다."
        ),
        "enabled": True,
        "immutable": True,
        "enforcement_level": "ABSOLUTE_VETO_AND_OVERRIDE",
        "enforced_by": "Sub-Agent 0-2: EqualWeightAllocationGuardSubAgent",
        "created_at": "2026-11-10 23:45:00",
    },
    {
        "id": "PRINCIPLE_03",
        "order": 3,
        "code": "MAX_DAILY_STOP_LOSS_LIMIT_5",
        "title": "제3대원칙: 하루 거래시간 동안 손절은 절대 5번을 초과하지 않는다 (일일 손절 최대 5회 제한)",
        "description": (
            "손절 금액이 눈덩이처럼 불어나는 것을 방지하기 위해 하루 거래시간 동안 손절(손실 매도)은 최대 5번으로 제한한다. "
            "당일 손절이 5번에 도달하면 그날 추가 손절 매도 명령은 전 에이전트 불문 100% 강제 기각(VETO)한다 (단, 수익권 익절 매도는 정상 허용)."
        ),
        "rule_text": (
            "손절 금액이 눈덩이처럼 불어나는 것을 방지하기 위해 하루 거래시간 동안 손절(손실 상태에서의 매도)은 절대 5번을 초과하지 않는다(최대 5회 제한). "
            "당일 손절 횟수가 5회에 도달한 순간부터 장 마감 시까지 하위 에이전트(1순위 리스크방어, 6순위 교체매도, 듀퐁 찬반토론 등)의 "
            "모든 추가 손절 명령을 100% 강제 기각(VETO)하고 본전 회복 시까지 보호한다. (단, 수수료·세금 포함 +0.25% 이상 순수익 익절 매도는 언제든 허용한다.)"
        ),
        "max_daily_stop_loss_count": 5,
        "enabled": True,
        "immutable": True,
        "enforcement_level": "ABSOLUTE_VETO",
        "enforced_by": "Sub-Agent 0-3: DailyStopLossCapAndVetoSubAgent",
        "created_at": "2026-11-10 23:45:00",
    },
    {
        "id": "PRINCIPLE_04",
        "order": 4,
        "code": "LEADING_SECTOR_AND_BEAR_INVERSE_ONLY",
        "title": "제4대원칙: 모든 매매 및 Top 3 주도주 선정은 해당일 강세 주도섹터의 상승 종목을 최우선으로 하며, 오직 초약세장(1단계 급락·투매장)일 경우에만 인버스(X1)를 매수한다",
        "description": (
            "[F3] Top 3 주도주 선정 및 모든 신규·교체 매수는 해당일 실시간 강세 주도섹터(예: 휴머노이드·로봇, 인터넷보안·사이버보안·양자, 반도체, 에너지·방산 등 당일 수급 집중 강세 섹터)의 양봉 상승추세 종목을 최우선으로 선정·매수하며, 비주도 섹터·하락/보합·Fakeout 종목은 Top 3 및 매수에서 즉시 배제(VETO)한다. "
            "인버스(X1) ETF는 오직 초약세장(1단계 급락·투매장, 코스피 -1.8%↓ 또는 코스닥 -2.2%↓ 폭락장)일 경우에만 매수하며, 어중간한 장(2단계 단순 조정·약세장, 3단계 보합·혼조장 등)에서는 절대로 인버스를 매수하지 않는다."
        ),
        "rule_text": (
            "1) [매매 및 Top 3 주도주 강세섹터 최우선 원칙] [F3] Top 3 주도주 선정과 모든 매매는 해당일 실시간 강세 주도섹터(예: 휴머노이드·로봇·피지컬AI, 인터넷보안·사이버보안·양자·AI SW, 반도체·AI하드웨어 등 "
            "당일 실시간 상승 테마 및 거래대금 상위 강세섹터)의 양봉 상승추세 종목만을 최우선으로 선정·매수한다. 당일 강세섹터에 속하지 않는 비주도·소외 업종(건설·지질, 도시가스·통신, 일반화학, 일반손보 등)이나 당일 하락·보합·Fakeout 종목은 Top 3 주도주 선정 및 매수 명령에서 100% 배제·기각(VETO)한다. "
            "2) [초약세장 한정 인버스 원칙] 비레버리지(X1) 인버스 ETF는 오직 '초약세장'(시황 1단계 급락·투매장[Macro < 30점] 또는 실시간 코스피 -1.80% 이하 / 코스닥 -2.20% 이하 폭락장)일 경우에만 매수한다. "
            "어중간한 장세(2단계 단순 약세·조정장, 3단계 보합·혼조장, 지수 소폭 하락장 등)에서는 인버스 ETF 매수를 100% 절대 기각(VETO)하고 당일 상승 주도섹터 대장주만 선별 매수한다."
        ),
        "enabled": True,
        "immutable": True,
        "enforcement_level": "ABSOLUTE_VETO",
        "enforced_by": "Sub-Agent 0-3: LeadingSectorAndBearInverseVetoSubAgent",
        "created_at": "2026-11-11 19:05:00",
    },
    {
        "id": "PRINCIPLE_05",
        "order": 5,
        "code": "UPTREND_3PCT_PROFIT_AND_NO_SELL_BELOW_MINUS_2PCT",
        "title": "제5대원칙: 시황 5단계에 맞춰 익절(1차 +1.3%~+3.8% / 완전상승 +2.4%~+8.0%↑)·본전잠금(+0.6%~+1.8%)·선제손절(-0.9%~-2.4%)을 합리적으로 차등 적용하며, 추세 유지 종목은 끝까지 보유하고 장세별 급락 투매 하한선(-1.5%~-3.0% 이하)에서는 절대 헐값 매도하지 않는다",
        "description": (
            "① 애초에 급락 손실에 빠지지 않도록 당일 상승 주도섹터의 오르는 상승추세 종목만 매수한다. "
            "② 상승추세가 살아있는 주식은 추세가 꺾일 때까지 보유하되, 장 상황에 맞춰 목표 익절·손절 비율을 합리적으로 동적 조정한다: "
            "5단계 초강세장(1차 +3.8% / 완전상승 +8.0%~+9.5% / 본전잠금 +1.8% / 선제손절 -2.4% / 하한 -3.0%), "
            "4단계 강세장(1차 +3.0% / 완전상승 +6.0%~+7.0% / 본전잠금 +1.5% / 선제손절 -2.0% / 하한 -2.5%), "
            "3단계 중립·순환매장(1차 +2.2% / 완전상승 +4.2%~+5.0% / 본전잠금 +1.1% / 선제손절 -1.5% / 하한 -2.0%), "
            "2단계 약세·조정장(1차 +1.6% / 완전상승 +3.0%~+3.5% / 본전잠금 +0.8% / 선제손절 -1.2% / 하한 -1.7%), "
            "1단계 초약세·인버스장(1차 +1.3% / 완전상승 +2.4%~+2.8% / 본전잠금 +0.6% / 칼손절 -0.9% / 하한 -1.5%). "
            "③ 장세별 매도금지 하한선(-1.5% ~ -3.0% 이하) 구간에서는 패닉셀(헐값 투매)을 절대 금지한다."
        ),
        "rule_text": (
            "1) [매수 원칙] 당일 상승 주도섹터 내에서 현재 오르고 있는 상승추세 종목(양봉 +0.35%~+12.0%, 이평선/VWAP 상단, 매수압력 50%↑)만 매수한다. "
            "2) [장세 5단계 맞춤형 동적 익절 원칙] 상승추세 종목은 추세가 꺾일 때까지 보유하며, 시황 5단계별로 합리적인 익절 기준"
            "(1차 일반추세 익절: 1단계 +1.3% / 2단계 +1.6% / 3단계 +2.2% / 4단계 +3.0% / 5단계 +3.8%, "
            "2차 완전상승추세 익절: 1단계 +2.4% / 2단계 +3.0% / 3단계 +4.2% / 4단계 +6.0% / 5단계 +8.0% 이상)에 도달한 뒤 추세가 둔화될 때 수익을 확정한다. "
            "3) [장세 5단계 맞춤형 선제손절 및 투매금지 하한선 원칙] 시황별 본전잠금(+0.6%~+1.8%) 및 듀퐁 선제손절(-0.9%~-2.4%)로 리스크를 관리하되, "
            "장세별 매도금지 하한선(1단계 -1.5% / 2단계 -1.7% / 3단계 -2.0% / 4단계 -2.5% / 5단계 -3.0% 이하)에서는 패닉셀 헐값 매도를 100% 기각(VETO)한다."
        ),
        "min_uptrend_take_profit_pct": 2.2,
        "min_full_uptrend_take_profit_pct": 4.2,
        "hold_until_uptrend_broken": True,
        "max_allowed_sell_loss_pct": -2.0,
        "enabled": True,
        "immutable": True,
        "enforcement_level": "ABSOLUTE_VETO",
        "enforced_by": "Sub-Agent 0-3: SupremeVetoEnforcementSubAgent",
        "created_at": "2026-11-11 19:38:00",
    },
]


DEFAULT_SUPREME_CONFIG = {
    "agent_name": "SupremePrincipleAgent (0순위 최고헌법 대원칙 에이전트)",
    "authority_level": "RANK_0_SUPREME_ABSOLUTE",
    "description": (
        "한국투자증권 AI 트레이딩 시스템의 절대 어겨서는 안 되는 최상위 헌법(대원칙)을 정의하고 집행하는 0순위 에이전트입니다. "
        "본 에이전트의 명령과 거부권(VETO)은 1~7순위 모든 에이전트 및 하위 주문 모듈의 명령보다 무조건 우선합니다."
    ),
    "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
    "principles": list(CORE_PRINCIPLES_LIST),
    "daily_stop_loss_tracker": {
        "date": datetime.now(KST).strftime("%Y-%m-%d"),
        "stop_loss_count": 0,
        "max_limit": 5,
        "records": [],
    },
    "veto_count": 0,
    "last_veto_msg": "제1·2·3·4대원칙(미수절대금지 · 1/N 균등투자[몰빵금지] · 일일손절 5회제한 · 당일 주도섹터 전용매수 & 약세장 인버스 매매) 감시 가동 중",
    "veto_history": [],
}


def compute_equal_weight_tier_sizing(total_capital: float, initial_principal: float = 1_000.0) -> dict:
    """
    [제2대원칙 표준 함수 - 미국주식 달러($) 및 원화 환산 완벽 호환] 금액 구간별 1/N 균등 분할투자 기준 산출:
      - $1,500 이하 (또는 200만원 이하): 3종목 균등 분할 (종목당 1/3 = 33.33% 균등 배정)
      - $3,500 이하 (또는 500만원 이하): 4종목 균등 분할 (종목당 1/4 = 25.00% 균등 배정)
      - $10,000 이하 및 초과: 6종목 균등 분할 (종목당 1/6 = 16.67% 균등 배정)
    """
    raw_cap = float(total_capital or initial_principal or 1_000.0)
    raw_init = float(initial_principal or 1_000.0)
    if raw_cap > 50_000:
        raw_cap = round(raw_cap / 1380.0, 2)
    if raw_init > 50_000:
        raw_init = round(raw_init / 1380.0, 2)

    cap = max(100.0, raw_cap)
    base_principal = max(100.0, raw_init)
    safe_cap = min(cap, round(base_principal * 1.15, 2)) if cap <= base_principal * 1.35 else cap

    if safe_cap <= 1_500.0:
        max_pos = 3
        tier_label = "$1,500 이하 (3종목 33.3% 균등분할)"
    elif safe_cap <= 3_500.0:
        max_pos = 4
        tier_label = "$3,500 이하 (4종목 25.0% 균등분할)"
    elif safe_cap <= 10_000.0:
        max_pos = 6
        tier_label = "$10,000 이하 (6종목 16.7% 균등분할)"
    else:
        max_pos = 6
        tier_label = "$10,000 초과 (6종목 16.7% 균등분할)"

    equal_weight_pct = round(100.0 / max_pos, 2)
    equal_slot_budget = round(max(30.0, (safe_cap * 0.95) / max_pos), 2)
    return {
        "total_capital": round(safe_cap, 2),
        "max_positions": max_pos,
        "equal_weight_pct": equal_weight_pct,
        "slot_budget": equal_slot_budget,
        "tier_label": tier_label,
    }


def load_supreme_principles() -> dict:
    if not os.path.exists(SUPREME_PRINCIPLES_FILE):
        save_supreme_principles(DEFAULT_SUPREME_CONFIG)
        return dict(DEFAULT_SUPREME_CONFIG)
    try:
        with open(SUPREME_PRINCIPLES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return dict(DEFAULT_SUPREME_CONFIG)

        existing_principles = data.get("principles") if isinstance(data.get("principles"), list) else []
        by_code = {p.get("code"): p for p in existing_principles if isinstance(p, dict) and p.get("code")}

        merged_principles: list[dict] = []
        core_codes = set()
        for core_p in CORE_PRINCIPLES_LIST:
            c_code = core_p["code"]
            core_codes.add(c_code)
            if c_code in by_code:
                updated_p = dict(core_p)
                updated_p.update(by_code[c_code])
                updated_p["title"] = core_p["title"]
                updated_p["description"] = core_p["description"]
                updated_p["rule_text"] = core_p["rule_text"]
                updated_p["enabled"] = True
                updated_p["immutable"] = True
                merged_principles.append(updated_p)
            else:
                merged_principles.append(dict(core_p))

        for p in existing_principles:
            if isinstance(p, dict) and p.get("code") not in core_codes:
                merged_principles.append(p)

        for idx, p in enumerate(merged_principles, start=1):
            p["order"] = idx
            p["id"] = f"PRINCIPLE_{idx:02d}"
            if not p.get("description"):
                p["description"] = p.get("rule_text", p.get("title", ""))

        data["principles"] = merged_principles

        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        tracker = data.get("daily_stop_loss_tracker")
        if not isinstance(tracker, dict) or tracker.get("date") != today_str:
            data["daily_stop_loss_tracker"] = {
                "date": today_str,
                "stop_loss_count": 0,
                "max_limit": 5,
                "records": [],
            }
        return data
    except Exception:
        return dict(DEFAULT_SUPREME_CONFIG)


def save_supreme_principles(data: dict) -> None:
    try:
        data["updated_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        with open(SUPREME_PRINCIPLES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class NoMarginAbsoluteGuardSubAgent:
    """
    [Sub-Agent 0-1] 🚫 제1대원칙(절대로 미수거래를 하지 않는다) 절대 집행 서브 에이전트
    - 상위 본부: SupremePrincipleAgent (0순위 최고헌법 대원칙 본부 AI)
    - 역할:
      1) 계좌 잔고의 D+2 예수금(d2_deposit), D+0 예수금(d0_deposit), 주문가능현금(orderable_cash), 미수 여부(has_margin_debt)를 1차 검증
      2) 한국투자증권 매수가능조회 API(TTTC8908R)의 '미수없는 매수가능수량(nrcvb_buy_qty)' 및 '미수없는 매수가능금액(nrcvb_buy_amt)'을 2차 검증
      3) 시장가 주문(01) 시 한투 서버가 상한가(+30%) 기준으로 증거금을 잡으며 미수가 발생하는 현상까지 차단하기 위해,
         100% 순수 현금 범위 내로 수량을 강제 축소하거나 미수 위험 시 즉시 거부권(VETO)을 발동합니다.
    """

    @staticmethod
    def verify_no_margin_for_buy(
        kis_client,
        ticker: str,
        qty: int,
        price: int = 0,
        order_type: str = "01",
        bal_snapshot: dict | None = None,
    ) -> dict:
        tk = str(ticker).strip()
        req_qty = int(qty or 0)
        if req_qty <= 0:
            return {
                "allowed": False,
                "approved_qty": 0,
                "safe_cash": 0,
                "veto_reason": "[👑대원칙 제1조 VETO] 주문 수량이 0주 이하이므로 매수를 차단합니다.",
            }

        bal = bal_snapshot if isinstance(bal_snapshot, dict) and bal_snapshot.get("d2_deposit") is not None else None
        if bal is None and kis_client and kis_client.is_configured and kis_client.cano:
            try:
                bal = kis_client.get_balance()
            except Exception:
                bal = None

        if bal is not None:
            d2_dep = float(bal.get("d2_deposit", 0.0) or 0.0)
            d0_dep = float(bal.get("d0_deposit", bal.get("deposit", 0.0)) or 0.0)
            ord_cash = float(bal.get("orderable_cash", 0.0) or 0.0)
            has_margin = bool(bal.get("has_margin_debt", False))

            if has_margin or d2_dep <= 0 or d0_dep < 0 or ord_cash <= 0:
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "safe_cash": 0,
                    "veto_reason": (
                        f"[👑대원칙 제1조(미수거래 절대 금지) VETO] 계좌에 미수금/미정산 차입이 존재하거나 외화 예수금이 부족합니다 "
                        f"(정산예수금: ${d2_dep:,.2f} / 외화예수금: ${d0_dep:,.2f} / 주문가능현금: ${ord_cash:,.2f}). "
                        f"미수 발생 가능성을 100% 차단하기 위해 매수 명령을 기각합니다."
                    ),
                }
            pure_cash = min(d2_dep, ord_cash)
            if d0_dep > 0:
                pure_cash = min(pure_cash, d0_dep) if pure_cash > 0 else d0_dep
        else:
            pure_cash = 0.0

        ref_price = float(price or 0.0)
        if ref_price <= 0 and kis_client and kis_client.is_configured:
            try:
                p_info = kis_client.get_current_price(tk)
                ref_price = float(p_info.get("current_price", 0.0) or 0.0)
            except Exception:
                ref_price = 0.0

        # 한투 TTTS3007R (해외주식 미수없는 매수가능조회) API 검증
        nrcvb_qty = req_qty
        nrcvb_amt = float(pure_cash)
        if kis_client and kis_client.is_configured and kis_client.cano:
            psbl = kis_client.get_no_margin_orderable_info(ticker=tk, price=ref_price, order_type=order_type)
            api_qty = int(psbl.get("nrcvb_buy_qty", 0) or 0)
            api_amt = float(psbl.get("nrcvb_buy_amt", 0.0) or 0.0)
            api_cash = float(psbl.get("ord_psbl_cash", 0.0) or 0.0)
            if api_qty <= 0 and api_amt <= 0 and api_cash <= 0 and pure_cash <= 0:
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "safe_cash": 0,
                    "veto_reason": (
                        f"[👑대원칙 제1조(미수거래 절대 금지) VETO] 한국투자증권 해외주식 매수가능조회(TTTS3007R) 결과 "
                        f"'{tk}' 종목의 미수없는 외화 매수가능수량이 0주(매수가능금액 ${api_amt:,.2f})입니다. 매수 명령을 즉시 기각합니다."
                    ),
                }
            if api_qty > 0:
                nrcvb_qty = api_qty
            if api_amt > 0:
                nrcvb_amt = min(nrcvb_amt, api_amt) if nrcvb_amt > 0 else api_amt
            if api_cash > 0:
                nrcvb_amt = min(nrcvb_amt, api_cash) if nrcvb_amt > 0 else api_cash

        effective_cash = min(float(pure_cash), nrcvb_amt) if (pure_cash > 0 and nrcvb_amt > 0) else max(float(pure_cash), nrcvb_amt)
        cash_buffer_ratio = 0.98 if order_type == "01" else 0.995
        safe_usable_cash = round(effective_cash * cash_buffer_ratio, 2)

        if ref_price > 0 and safe_usable_cash < ref_price:
            return {
                "allowed": False,
                "approved_qty": 0,
                "safe_cash": safe_usable_cash,
                "veto_reason": (
                    f"[👑대원칙 제1조(미수거래 절대 금지) VETO] 미수 제외 순수 가용 외화현금(${safe_usable_cash:,.2f})이 "
                    f"1주 가격(${ref_price:,.2f})보다 부족하여 미수 거래 방지를 위해 매수를 기각합니다."
                ),
            }

        max_cash_qty = int(safe_usable_cash // ref_price) if ref_price > 0 else nrcvb_qty
        final_qty = min(req_qty, nrcvb_qty, max_cash_qty)
        if final_qty < 1:
            return {
                "allowed": False,
                "approved_qty": 0,
                "safe_cash": safe_usable_cash,
                "veto_reason": (
                    "[👑대원칙 제1조(미수거래 절대 금지) VETO] 100% 현금 기준 매수가능수량이 0주이므로 주문을 차단합니다."
                ),
            }

        return {
            "allowed": True,
            "approved_qty": final_qty,
            "safe_cash": safe_usable_cash,
            "capped_by_principle": final_qty < req_qty,
            "veto_reason": (
                f"[👑대원칙 제1조 수량조정] 미수 방지를 위해 요청 수량({req_qty}주)을 100% 현금 한도({final_qty}주)로 강제 축소했습니다."
                if final_qty < req_qty
                else "제1대원칙(미수거래 절대 금지) 100% 현금 검증 통과"
            ),
        }


class DynamicPrincipleRegistrySubAgent:
    """
    [Sub-Agent 0-2] ⚖️ 제2대원칙(1/N 균등비율 분할투자 · 단일종목 몰빵 금지) 집행 & 대원칙 동적 헌법 원장 서브 에이전트
    - 상위 본부: SupremePrincipleAgent (0순위 최고헌법 대원칙 본부 AI)
    - 핵심 역할:
      1) [제2대원칙 강제 집행]: 금액 구간별 분할투자 원칙(100만↓ 3종목 각 33.3% / 200만↓ 4종목 각 25.0% / 500만↓·초과 6종목 각 16.7%)에 따라
         항상 균등한 비율(1/N)로만 투자하도록 강제합니다.
         · 이미 보유 중인 종목에 대한 추가 중복매수(몰빵·물타기·불타기) 주문 시 즉시 VETO!
         · 1슬롯 균등 배정 예산(equal_slot_budget)을 초과하는 수량은 즉시 1/N 균등 수량으로 강제 축소(OVERRIDE)!
      2) [대원칙 헌법 동적 레지스트리]: 사용자가 추가로 입력하는 대원칙을 supreme_principles.json에 영구 각인합니다.
    """

    @staticmethod
    def verify_equal_weight_for_buy(
        kis_client,
        ticker: str,
        qty: int,
        price: int = 0,
        bal_snapshot: dict | None = None,
        context: dict | None = None,
    ) -> dict:
        tk = str(ticker).strip()
        req_qty = int(qty or 0)
        if req_qty <= 0:
            return {
                "allowed": False,
                "approved_qty": 0,
                "equal_slot_budget": 0,
                "veto_reason": "[👑대원칙 제2조 VETO] 주문 수량이 0주 이하입니다.",
            }

        ctx = context or {}
        bal = bal_snapshot if isinstance(bal_snapshot, dict) and bal_snapshot.get("holdings") is not None else None
        if bal is None and kis_client and kis_client.is_configured and kis_client.cano:
            try:
                bal = kis_client.get_balance()
            except Exception:
                bal = None

        init_principal = float(ctx.get("initial_principal", 0.0) or 0.0)
        settled_net = float(ctx.get("settled_net_asset", 0.0) or 0.0)
        if bal is not None and settled_net <= 0:
            settled_net = float(bal.get("settled_net_asset", 0.0) or bal.get("total_eval_amount", 0.0) or bal.get("total_eval", 0.0) or 0.0)

        if init_principal <= 0:
            try:
                if os.path.exists(AGENT_STATE_FILE):
                    with open(AGENT_STATE_FILE, "r", encoding="utf-8") as f:
                        st_data = json.load(f)
                    init_principal = float(st_data.get("initial_principal", 1_000.0) or 1_000.0)
                    if settled_net <= 0:
                        settled_net = float(st_data.get("total_budget", init_principal) or init_principal)
            except Exception:
                init_principal = 1_000.0

        if init_principal <= 0:
            init_principal = 1_000.0
        if settled_net < 100.0:
            settled_net = init_principal

        tier_info = compute_equal_weight_tier_sizing(total_capital=settled_net, initial_principal=init_principal)
        max_positions = int(tier_info["max_positions"])
        equal_slot_budget = float(tier_info["slot_budget"])
        equal_weight_pct = float(tier_info["equal_weight_pct"])

        holdings = (bal.get("holdings") if isinstance(bal, dict) else None) or ctx.get("holdings") or []
        active_holdings = [h for h in holdings if int(h.get("qty", 0) or 0) > 0]

        for h in active_holdings:
            if str(h.get("ticker", "")).strip().upper() == tk.upper():
                held_q = int(h.get("qty", 0) or 0)
                held_amt = float(h.get("eval_amount", 0.0) or (held_q * float(h.get("current_price", 0.0) or 0.0)))
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "equal_slot_budget": equal_slot_budget,
                    "veto_reason": (
                        f"[👑대원칙 제2조(1/{max_positions} 균등비율 투자 · 몰빵 절대금지) VETO] "
                        f"'{tk}' 종목은 이미 {held_q}주(${held_amt:,.2f}) 보유 중입니다. "
                        f"특정 종목 중복 매수(몰빵)를 막기 위해 추가 매수 명령을 즉시 기각합니다."
                    ),
                }

        if len(active_holdings) >= max_positions:
            return {
                "allowed": False,
                "approved_qty": 0,
                "equal_slot_budget": equal_slot_budget,
                "veto_reason": (
                    f"[👑대원칙 제2조(1/{max_positions} 균등비율 투자) VETO] "
                    f"현재 보유 종목 수({len(active_holdings)}종목)가 균등 분할 한도({max_positions}종목)에 도달하여 신규 매수를 기각합니다."
                ),
            }

        ref_price = float(price or 0.0)
        if ref_price <= 0 and kis_client and kis_client.is_configured:
            try:
                p_info = kis_client.get_current_price(tk)
                ref_price = float(p_info.get("current_price", 0.0) or 0.0)
            except Exception:
                ref_price = 0.0

        if ref_price > 0:
            if ref_price > equal_slot_budget:
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "equal_slot_budget": equal_slot_budget,
                    "veto_reason": (
                        f"[👑대원칙 제2조(1/{max_positions} 균등비율[{equal_weight_pct:.1f}%] 투자) VETO] "
                        f"1주 가격(${ref_price:,.2f})이 종목당 균등 배정 한도(${equal_slot_budget:,.2f}, 1/{max_positions})를 초과하여 "
                        f"단일종목 편중(몰빵) 방지를 위해 매수를 기각합니다."
                    ),
                }

            max_equal_qty = int(equal_slot_budget // ref_price)
            if max_equal_qty < 1:
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "equal_slot_budget": equal_slot_budget,
                    "veto_reason": (
                        f"[👑대원칙 제2조(1/{max_positions} 균등비율 투자) VETO] "
                        f"균등 슬롯 예산(${equal_slot_budget:,.2f}) 내 매수가능수량이 0주이므로 매수를 기각합니다."
                    ),
                }
            final_qty = min(req_qty, max_equal_qty)
        else:
            final_qty = req_qty

        return {
            "allowed": True,
            "approved_qty": final_qty,
            "equal_slot_budget": equal_slot_budget,
            "max_positions": max_positions,
            "equal_weight_pct": equal_weight_pct,
            "capped_by_principle": final_qty < req_qty,
            "veto_reason": (
                f"[👑대원칙 제2조(1/{max_positions} 균등비율[{equal_weight_pct:.1f}%] 투자) 수량조정] "
                f"단일종목 몰빵 방지를 위해 요청 수량({req_qty}주)을 1슬롯 균등 한도(${equal_slot_budget:,.2f} -> {final_qty}주)로 강제 축소했습니다."
                if final_qty < req_qty
                else f"제2대원칙(1/{max_positions} 균등비율[{equal_weight_pct:.1f}%] 분할투자 · 한도 ${equal_slot_budget:,.2f}) 검증 통과"
            ),
        }

    def get_all_principles(self) -> list[dict]:
        cfg = load_supreme_principles()
        return cfg.get("principles", [])

    def add_principle(
        self,
        title: str,
        rule_text: str = "",
        description: str = "",
        code: str = "",
        rule_type: str = "",
        immutable: bool = False,
    ) -> dict:
        cfg = load_supreme_principles()
        principles = cfg.setdefault("principles", [])
        next_order = len(principles) + 1
        p_id = f"PRINCIPLE_{next_order:02d}"
        raw_code = code.strip() or rule_type.strip()
        p_code = raw_code.upper() if raw_code else f"CUSTOM_RULE_{next_order:02d}"
        clean_title = title.strip()
        if not clean_title.startswith("제"):
            clean_title = f"제{next_order}대원칙: {clean_title}"

        body_text = (rule_text or description or clean_title).strip()
        new_item = {
            "id": p_id,
            "order": next_order,
            "code": p_code,
            "title": clean_title,
            "description": (description or body_text).strip(),
            "rule_text": body_text,
            "enabled": True,
            "immutable": bool(immutable),
            "enforcement_level": "ABSOLUTE_VETO",
            "enforced_by": "Sub-Agent 0-3: SupremeVetoEnforcementSubAgent",
            "created_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
        }
        principles.append(new_item)
        save_supreme_principles(cfg)
        return new_item

    def toggle_principle(self, principle_id: str, enabled: bool) -> bool:
        cfg = load_supreme_principles()
        core_codes = {c["code"] for c in CORE_PRINCIPLES_LIST}
        for p in cfg.get("principles", []):
            if p.get("id") == principle_id:
                if p.get("immutable") or p.get("code") in core_codes:
                    p["enabled"] = True
                else:
                    p["enabled"] = bool(enabled)
                save_supreme_principles(cfg)
                return True
        return False

    def delete_principle(self, principle_id: str) -> bool:
        cfg = load_supreme_principles()
        core_codes = {c["code"] for c in CORE_PRINCIPLES_LIST}
        principles = cfg.get("principles", [])
        new_list = []
        removed = False
        for p in principles:
            if p.get("id") == principle_id and not p.get("immutable") and p.get("code") not in core_codes:
                removed = True
                continue
            new_list.append(p)
        if removed:
            for idx, p in enumerate(new_list, start=1):
                p["order"] = idx
                p["id"] = f"PRINCIPLE_{idx:02d}"
            cfg["principles"] = new_list
            save_supreme_principles(cfg)
        return removed


class SupremeVetoEnforcementSubAgent:
    """
    [Sub-Agent 0-3] ⚡ 제3대원칙(일일 손절 최대 5회 제한) 절대 집행 및 전 에이전트 거부권(VETO) 집행 서브 에이전트
    - 상위 본부: SupremePrincipleAgent (0순위 최고헌법 대원칙 본부 AI)
    - 핵심 역할:
      1) [제3대원칙 강제 집행]: 하루 거래시간 동안 손절(손실 매도) 횟수를 실시간 3중 집계(KIS 당일체결 + 매매로그 + 헌법원장)하여,
         당일 손절이 5번에 도달하면 그날 남은 거래시간 동안 모든 에이전트의 추가 손절 명령을 100% 강제 기각(VETO)합니다.
         (단, 수수료·세금 포함 순수익 익절 매도는 언제든 정상 허용합니다.)
      2) [추가 대원칙 검열 및 VETO 감사 원장 기록]: 1~7순위 에이전트의 모든 주문 결정을 최종 검열하고 위반 시 즉시 기각합니다.
    """

    def record_veto(self, principle_title: str, ticker: str, side: str, reason: str) -> None:
        cfg = load_supreme_principles()
        cfg["veto_count"] = int(cfg.get("veto_count", 0)) + 1
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        cfg["last_veto_msg"] = f"[{now_str}] {principle_title} 발동 ➔ {ticker}({side}) 차단: {reason}"
        history = cfg.setdefault("veto_history", [])
        history.insert(0, {
            "timestamp": now_str,
            "principle": principle_title,
            "ticker": ticker,
            "side": side,
            "reason": reason,
        })
        cfg["veto_history"] = history[:100]
        save_supreme_principles(cfg)

    @staticmethod
    def get_today_stop_loss_status(kis_client=None, max_limit: int = 5) -> dict:
        """
        금일(YYYY-MM-DD) 발생한 손절(손실 매도) 횟수를
        1) supreme_principles.json의 daily_stop_loss_tracker
        2) trade_logs.json의 당일 손절/손실 매도 체결 기록
        3) KIS 실시간 당일 체결내역(get_today_executions) 중 손실 매도 기록
        3곳에서 교차 집계하여 가장 정확한 금일 누적 손절 횟수를 반환합니다.
        """
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        cfg = load_supreme_principles()
        tracker = cfg.get("daily_stop_loss_tracker") or {}
        if tracker.get("date") != today_str:
            tracker = {"date": today_str, "stop_loss_count": 0, "max_limit": max_limit, "records": []}
            cfg["daily_stop_loss_tracker"] = tracker
            save_supreme_principles(cfg)

        tracker_cnt = int(tracker.get("stop_loss_count", 0) or 0)

        # trade_logs.json에서 금일 실제 집행된 손절/손실 매도 건수 확인
        log_stop_cnt = 0
        try:
            if os.path.exists(TRADE_LOG_FILE):
                with open(TRADE_LOG_FILE, "r", encoding="utf-8") as f:
                    logs = json.load(f)
                if isinstance(logs, list):
                    for item in logs:
                        ts = str(item.get("timestamp", ""))
                        if not ts.startswith(today_str):
                            continue
                        act = str(item.get("action", "")).upper()
                        st_code = str(item.get("status", "")).upper()
                        reason = str(item.get("reason", ""))
                        if "SELL" not in act or st_code in ("ERROR", "REJECTED") or st_code.startswith("SKIP"):
                            continue
                        is_stop_tag = ("STOP" in act) or ("손절" in act) or ("손절" in reason and "익절" not in act)
                        pnl_m = re.search(r"수익률\s*([+-]?\d+(?:\.\d+)?)\s*%", reason)
                        if not pnl_m:
                            pnl_m = re.search(r"\(([+-]\d+(?:\.\d+)?)\s*%\)", reason)
                        pnl_val = float(pnl_m.group(1)) if pnl_m else 0.0
                        if is_stop_tag or pnl_val < 0.0:
                            log_stop_cnt += 1
        except Exception:
            pass

        # KIS 당일 체결 내역에서 손실 매도 건수 확인 (선택적)
        kis_stop_cnt = 0
        if kis_client and getattr(kis_client, "is_configured", False) and getattr(kis_client, "cano", ""):
            try:
                exec_info = kis_client.get_today_executions()
                for od in exec_info.get("orders", []):
                    if od.get("side") == "SELL" and float(od.get("realized_pnl_pct", 0.0)) < -0.05:
                        kis_stop_cnt += 1
            except Exception:
                pass

        effective_cnt = max(tracker_cnt, log_stop_cnt, kis_stop_cnt)
        if effective_cnt != tracker_cnt:
            tracker["stop_loss_count"] = effective_cnt
            tracker["max_limit"] = max_limit
            cfg["daily_stop_loss_tracker"] = tracker
            save_supreme_principles(cfg)

        return {
            "date": today_str,
            "stop_loss_count": effective_cnt,
            "max_limit": max_limit,
            "remaining_stop_loss_allowance": max(0, max_limit - effective_cnt),
            "stop_loss_locked_today": effective_cnt >= max_limit,
            "records": tracker.get("records", []),
        }

    @classmethod
    def record_stop_loss_execution(cls, ticker: str, name: str = "", pnl_pct: float = 0.0, reason: str = "") -> dict:
        """
        실제 손절 매도가 집행되었을 때 금일 손절 카운터를 1 증가시키고 기록합니다.
        """
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        cfg = load_supreme_principles()
        tracker = cfg.get("daily_stop_loss_tracker") or {}
        if tracker.get("date") != today_str:
            tracker = {"date": today_str, "stop_loss_count": 0, "max_limit": 5, "records": []}
        tracker["stop_loss_count"] = int(tracker.get("stop_loss_count", 0) or 0) + 1
        recs = tracker.setdefault("records", [])
        recs.insert(0, {
            "timestamp": now_str,
            "ticker": str(ticker).strip(),
            "name": name or str(ticker).strip(),
            "pnl_pct": round(float(pnl_pct), 2),
            "reason": reason,
        })
        tracker["records"] = recs[:50]
        cfg["daily_stop_loss_tracker"] = tracker
        save_supreme_principles(cfg)
        return tracker

    @classmethod
    def verify_daily_stop_loss_limit_for_sell(
        cls,
        kis_client,
        ticker: str,
        price: int = 0,
        order_type: str = "01",
        bal_snapshot: dict | None = None,
        context: dict | None = None,
        max_limit: int = 5,
    ) -> dict:
        """
        [제3대원칙 검문] 매도(SELL) 주문이 손절(손실 매도)인지 판별하고,
        금일 손절 횟수가 이미 5회(max_limit) 이상이면 즉시 거부권(VETO)을 행사합니다.
        (단, 수익권 익절 매도나 +tp2% 지정가 익절 그물망 주문은 언제든 허용합니다!)
        """
        tk = str(ticker).strip()
        ctx = context or {}

        # 1) 이 매도 주문이 '손절(손실 매도)'인지 '익절(수익/본전 매도)'인지 판별
        is_loss_sell = False
        est_pnl_pct = ctx.get("pnl_pct")

        if bool(ctx.get("is_stop_loss", False)):
            is_loss_sell = True
        elif est_pnl_pct is not None:
            is_loss_sell = float(est_pnl_pct) < 0.0
        else:
            # bal_snapshot 또는 KIS 잔고에서 해당 종목의 평균매입단가 조회
            bal = bal_snapshot if isinstance(bal_snapshot, dict) and bal_snapshot.get("holdings") is not None else None
            if bal is None and kis_client and getattr(kis_client, "is_configured", False) and getattr(kis_client, "cano", ""):
                try:
                    bal = kis_client.get_balance()
                except Exception:
                    bal = None
            holdings = (bal.get("holdings") if isinstance(bal, dict) else None) or []
            for h in holdings:
                if str(h.get("ticker", "")).strip() == tk and int(h.get("qty", 0) or 0) > 0:
                    avg_p = float(h.get("avg_price", 0) or 0)
                    cur_p = int(h.get("current_price", 0) or 0)
                    h_pnl = float(h.get("profit_rate", 0.0) or 0.0)
                    # 지정가("00") 매도이면서 주문단가(price)가 평균매입단가보다 높으면 익절/본전 지정가 주문이므로 손절이 아님!
                    if order_type == "00" and price > 0 and avg_p > 0:
                        if price < avg_p:
                            is_loss_sell = True
                            est_pnl_pct = round(((price - avg_p) / avg_p) * 100.0, 2)
                        else:
                            is_loss_sell = False
                    else:
                        if h_pnl < 0.0 or (avg_p > 0 and 0 < cur_p < avg_p):
                            is_loss_sell = True
                            est_pnl_pct = h_pnl
                    break

        if not is_loss_sell:
            return {
                "allowed": True,
                "is_loss_sell": False,
                "veto_reason": "수익/본전권 익절 매도 주문 (제3대원칙 손절 제한 대상 아님 — 정상 승인)",
            }

        # 2) 손절(손실 매도)인 경우 금일 누적 손절 횟수 확인
        st_info = cls.get_today_stop_loss_status(kis_client=kis_client, max_limit=max_limit)
        cur_cnt = int(st_info["stop_loss_count"])
        if cur_cnt >= max_limit:
            return {
                "allowed": False,
                "is_loss_sell": True,
                "stop_loss_count": cur_cnt,
                "max_limit": max_limit,
                "veto_reason": (
                    f"[👑대원칙 제3조(일일 손절 최대 {max_limit}회 제한) VETO] "
                    f"금일 누적 손절 횟수가 이미 {cur_cnt}/{max_limit}회에 도달했습니다! "
                    f"손절 금액이 눈덩이처럼 불어나는 것을 방지하기 위해 '{tk}' 종목의 추가 손절 매도(현재 {float(est_pnl_pct or 0.0):+.2f}%)를 "
                    f"즉시 기각(VETO)하고 반등 시까지 홀딩 보호합니다."
                ),
            }

        return {
            "allowed": True,
            "is_loss_sell": True,
            "stop_loss_count": cur_cnt,
            "max_limit": max_limit,
            "veto_reason": f"제3대원칙(일일 손절 {cur_cnt + 1}/{max_limit}회 이내) 검증 통과",
        }

    @classmethod
    def verify_leading_sector_or_inverse_for_buy(
        cls,
        ticker: str,
        context: dict | None = None,
    ) -> dict:
        """
        [👑 제4대원칙 검문] 모든 매매는 해당일 주도섹터의 종목만을 매수하며, 오직 초약세장(1단계 급락·투매장)일 경우에만 인버스(X1)를 매수한다!
        - 어중간한 장(2단계 단순 약세·조정장, 3단계 보합·혼조장 등)에서는 절대로 인버스 ETF를 매수할 수 없습니다(100% VETO).
        - 오직 초약세장(is_extreme_bear_market=True 또는 1단계 급락·투매장, 코스피 -1.8%↓ / 코스닥 -2.2%↓)일 때만 X1 인버스 ETF를 매수합니다.
        - 초약세장이 아닐 때 당일 주도섹터(today_leading_sectors)에 속하지 않는 비주도 종목이나 인버스를 매수하려 하면 즉시 거부권(VETO)을 발동합니다!
        """
        ctx = context or {}
        if not ctx:
            return {
                "allowed": True,
                "veto_reason": "제4대원칙(당일 주도섹터 전용 매수 · 초약세장 한정 인버스 매수) 하위 컨텍스트 패스",
            }

        tk = str(ticker).strip()
        stock_name = str(ctx.get("stock_name", "") or "").strip()
        stock_sector = str(ctx.get("sector", "") or "").strip()
        is_inv_etf = bool(ctx.get("is_inverse_etf", False) or ("인버스" in stock_name) or (stock_sector == "인버스·하락장헤지(X1)"))
        is_extreme_bear_mkt = bool(ctx.get("is_extreme_bear_market", ctx.get("is_bear_market", False)))
        today_leading_secs = list(ctx.get("today_leading_sectors") or [])

        try:
            from market_intel_debate import infer_stock_sector, is_sector_in_leading_sectors, classify_krx_etf
            if stock_name and not stock_sector:
                etf_m = classify_krx_etf(tk, stock_name)
                stock_sector = str(etf_m.get("sector") or infer_stock_sector(stock_name))
                is_inv_etf = is_inv_etf or bool(etf_m.get("is_inverse_etf", False))
        except Exception:
            is_sector_in_leading_sectors = lambda s, l: (s in set(l))

        # 1) 초약세장(1단계 급락·투매장, 코스피 -1.8%↓ / 코스닥 -2.2%↓)일 경우에만 X1 인버스 ETF 매수 허용!
        if is_extreme_bear_mkt:
            if is_inv_etf:
                return {
                    "allowed": True,
                    "veto_reason": "제4대원칙(초약세장[1단계 급락장] X1 인버스 ETF 매수 원칙) 검증 통과",
                }
            intraday_chg = float(ctx.get("intraday_chg_pct", 0.0) or 0.0)
            is_top1_theme_leader = bool(
                today_leading_secs
                and is_sector_in_leading_sectors(stock_sector, today_leading_secs[:2])
                and intraday_chg >= 2.5
            )
            if not is_top1_theme_leader:
                return {
                    "allowed": False,
                    "veto_reason": (
                        f"[👑대원칙 제4조(초약세장 인버스 매매 원칙) VETO] "
                        f"현재 시황은 초약세장(1단계 급락·투매장)이므로 제4대원칙에 따라 X1 인버스 ETF만 매수해야 합니다. "
                        f"일반 종목 '{stock_name or tk}({stock_sector})' 매수 명령을 즉시 기각(VETO)합니다."
                    ),
                }

        # 2) 초약세장이 아닌 모든 장세(2단계 어중간한 약세·조정장, 3단계 보합·혼조장, 4~5단계 상승장)에서는 인버스 매수 100% 절대 금지!
        if not is_extreme_bear_mkt and is_inv_etf:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제4조(어중간한 장 인버스 매수 절대 금지) VETO] "
                    f"인버스 ETF('{stock_name or tk}')는 오직 초약세장(1단계 급락·투매장, 코스피 -1.8%↓ / 코스닥 -2.2%↓)에서만 매수할 수 있습니다! "
                    f"어중간한 약세·보합·상승장에서는 인버스 매수를 100% 기각(VETO)하고 당일 상승 주도섹터({', '.join(today_leading_secs[:3])})만 매수합니다."
                ),
            }

        # 비주도·방어 업종 원천 기각(VETO)!
        non_leading_blocked = {
            "건설·건자재·시멘트", "통신·방송·유틸리티", "보험·일반손보·기타금융", "기타일반·비주도산업",
            "전통유틸리티·통신·필수소비재", "리츠·부동산·전통제조", "전통보험·지역은행·기타",
        }
        if stock_sector in non_leading_blocked and stock_sector not in today_leading_secs:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제4조(당일 주도섹터 종목만 매수) VETO] "
                    f"'{stock_name or tk}'의 소속 업종([{stock_sector}])은 금일 주도섹터({', '.join(today_leading_secs[:3]) or '휴머노이드·로봇, 인터넷보안 등'})가 아닌 "
                    f"비주도/방어 업종이므로 매수 명령을 100% 기각(VETO)합니다!"
                ),
            }

        if today_leading_secs and stock_sector:
            if not is_sector_in_leading_sectors(stock_sector, today_leading_secs):
                return {
                    "allowed": False,
                    "veto_reason": (
                        f"[👑대원칙 제4조(당일 주도섹터 종목만 매수) VETO] "
                        f"'{stock_name or tk}'([{stock_sector}]) 종목은 금일 실시간 주도섹터([{', '.join(today_leading_secs[:3])}])에 속하지 않으므로 "
                        f"매수 명령을 즉시 기각(VETO)합니다!"
                    ),
                }

        # 3) [제5대원칙 매수 검문] 애초에 장막판에 -2%가 되지 않게끔 오르는 '상승추세 + 상승섹터' 종목만 매수!
        #    (하락·음봉 종목이나 꼭지 과열 종목 매수 원천 차단)
        if "intraday_chg_pct" in ctx and not is_inv_etf:
            chg_val = float(ctx.get("intraday_chg_pct") or 0.0)
            is_bull_c = bool(ctx.get("is_bullish_candle", True))
            above_ma = bool(ctx.get("above_ma20", True))
            buy_press = float(ctx.get("dupont_buy_pressure_pct", 60.0) or 60.0)
            if chg_val < 0.35 or not is_bull_c or not above_ma or buy_press < 50.0:
                return {
                    "allowed": False,
                    "veto_reason": (
                        f"[👑대원칙 제5조(오르는 상승추세·상승섹터 종목만 매수) VETO] "
                        f"'{stock_name or tk}' 종목은 당일 등락률({chg_val:+.2f}%)/양봉·이평선 추세/매수압력({buy_press:.0f}%)이 "
                        f"뚜렷한 상승추세 기준(+0.4% 이상 양봉 & 이평선 상단 & 매수압력 50%↑)에 미달하여 장막판 -2% 손실 예방을 위해 매수를 기각(VETO)합니다!"
                    ),
                }
            if chg_val > 12.5:
                return {
                    "allowed": False,
                    "veto_reason": (
                        f"[👑대원칙 제5조(고점 과열 추격매수 차단) VETO] "
                        f"'{stock_name or tk}' 종목은 당일 이미 +{chg_val:.2f}% 급등하여 장막판 차익매물로 인한 -2% 이상 급락 위험이 크므로 매수를 기각(VETO)합니다!"
                    ),
                }

        return {
            "allowed": True,
            "veto_reason": f"제4·5대원칙(당일 상승 주도섹터 [{stock_sector}] & 상승추세 종목 검증 통과)",
        }

    @classmethod
    def verify_uptrend_profit_and_loss_floor_for_sell(
        cls,
        kis_client,
        ticker: str,
        price: int = 0,
        order_type: str = "01",
        bal_snapshot: dict | None = None,
        context: dict | None = None,
        min_uptrend_tp_pct: float = 2.2,
        min_full_uptrend_tp_pct: float = 4.2,
        max_allowed_loss_pct: float = -2.0,
    ) -> dict:
        """
        [👑 제5대원칙 매도 검문 - 시황 5단계별 동적 익절·손절 비율 연동]
        1) 상승추세에 있는 주식은 상승추세가 꺾일 때까지 팔지 않고 끝까지 가지고 간다 (상승추세 유지 중 성급한 매도·교체·장마감 강제청산 VETO).
        2) 상승추세로 완전히 전환된 주식(is_full_uptrend_converted=True)은 장세별 완전상승 익절 기준(1단계 +2.4% ~ 5단계 +8.0%) 이상에서만 수익실현한다.
        3) 일반 상승추세 종목도 추세가 꺾일 때 장세별 1차 익절 기준(1단계 +1.3% ~ 5단계 +3.8%) 이상 이익실현 시에만 매도하도록 강제한다.
        4) 당일 오버나이트 금지(장마감 당일청산)나 손절이라도 수익률이 장세별 매도금지 하한선(1단계 -1.5% ~ 5단계 -3.0% 이하)인 종목은 헐값 패닉셀을 100% VETO!
        """
        tk = str(ticker).strip()
        ctx = context or {}
        est_pnl_pct = ctx.get("pnl_pct")
        avg_p = 0.0
        cur_p = 0.0

        eff_uptrend_tp = float(ctx.get("min_uptrend_tp_pct", min_uptrend_tp_pct) or min_uptrend_tp_pct)
        eff_full_uptrend_tp = float(ctx.get("min_full_uptrend_tp_pct", min_full_uptrend_tp_pct) or min_full_uptrend_tp_pct)
        eff_max_loss_floor = float(ctx.get("max_allowed_loss_floor_pct", max_allowed_loss_pct) or max_allowed_loss_pct)

        bal = bal_snapshot if isinstance(bal_snapshot, dict) and bal_snapshot.get("holdings") is not None else None
        if est_pnl_pct is None and bal is None and kis_client and getattr(kis_client, "is_configured", False) and getattr(kis_client, "cano", ""):
            try:
                bal = kis_client.get_balance()
            except Exception:
                bal = None
        holdings = (bal.get("holdings") if isinstance(bal, dict) else None) or []
        for h in holdings:
            if str(h.get("ticker", "")).strip() == tk and int(h.get("qty", 0) or 0) > 0:
                avg_p = float(h.get("avg_price", 0) or 0)
                cur_p = float(h.get("current_price", 0) or 0)
                if est_pnl_pct is None:
                    if order_type == "00" and price > 0 and avg_p > 0:
                        est_pnl_pct = round(((price - avg_p) / avg_p) * 100.0, 2)
                    else:
                        est_pnl_pct = float(h.get("profit_rate", 0.0) or 0.0)
                break

        if est_pnl_pct is None:
            return {"allowed": True, "veto_reason": "수익률 정보 없음 패스"}

        pnl_val = float(est_pnl_pct)
        is_full_uptrend = bool(ctx.get("is_full_uptrend_converted", False))
        is_uptrend_broken = bool(ctx.get("is_uptrend_broken", False))
        is_uptrend_hold = bool(ctx.get("is_uptrend", True))
        is_partial_tp1 = bool(ctx.get("is_partial_tp1_sell", False))
        req_tp_pct = eff_uptrend_tp if is_partial_tp1 else (eff_full_uptrend_tp if is_full_uptrend else eff_uptrend_tp)

        # 거래소 선등록 지정가("00") 그물망 주문은 목표가가 장세별 기준 이상이고 현재가보다 위에 걸어두는 그물망인 경우 정상 승인
        if order_type == "00" and price > 0 and avg_p > 0 and price > max(cur_p, avg_p):
            limit_pnl = ((price - avg_p) / avg_p) * 100.0
            if limit_pnl >= eff_uptrend_tp - 0.05:
                return {"allowed": True, "veto_reason": f"+{limit_pnl:.2f}% 지정가 익절 그물망 정상 승인"}

        # [핵심 수호 1] 당일 오버나이트 금지(장마감 청산)나 손절이라도 장세별 매도금지 하한선(eff_max_loss_floor) 이하로는 절대 팔지 않는다!
        if pnl_val <= eff_max_loss_floor:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제5조(장세별 하한선 {eff_max_loss_floor:.1f}% 이하 헐값투매 절대 금지) VETO] "
                    f"현재 수익률 {pnl_val:+.2f}% (<= {eff_max_loss_floor:.1f}%) 상태인 '{tk}' 종목의 패닉셀 매도(손절/당일청산) 명령을 100% 강제 기각(VETO)합니다!"
                ),
            }

        # 1차 50% 분할익절(is_partial_tp1=True)이면서 1차 목표 수익률(eff_uptrend_tp) 이상에 도달한 경우는 추세 중이라도 분할 수익확정 허용
        if is_partial_tp1 and pnl_val >= eff_uptrend_tp:
            return {
                "allowed": True,
                "veto_reason": f"제5대원칙(장세별 1차 목표 +{eff_uptrend_tp:.1f}% 도달 50% 분할익절) 검증 통과",
            }

        # [핵심 수호 2] 상승추세로 완전히 전환된 주식(is_full_uptrend=True)은 장세별 완전상승 익절 기준(eff_full_uptrend_tp) 이상에서만 수익실현!
        if is_full_uptrend and pnl_val >= 0.0 and pnl_val < eff_full_uptrend_tp and not is_uptrend_broken:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제5조(완전 상승추세 전환 주식 장세별 최소 +{eff_full_uptrend_tp:.1f}% 이상 수익실현 원칙) VETO] "
                    f"'{tk}' 종목은 상승추세로 완전히 전환된 주식이므로 현재 장세 기준 최소 +{eff_full_uptrend_tp:.1f}% 이상에서만 수익실현합니다! "
                    f"현재 수익률({pnl_val:+.2f}%)에서 성급한 조기 매도를 기각(VETO)하고 상승추세가 꺾일 때까지 끝까지 보유합니다!"
                ),
            }

        # [핵심 수호 3] 상승추세에 있는 주식은 상승추세가 꺾일 때까지 가지고 간다! (추세가 안 꺾였는데 성급히 전량 파는 행위 VETO)
        if is_uptrend_hold and pnl_val >= 0.0 and not is_uptrend_broken and "is_uptrend_broken" in ctx:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제5조(상승추세 주식은 추세가 꺾일 때까지 보유 원칙) VETO] "
                    f"'{tk}' 종목(현재 {pnl_val:+.2f}%)은 현재 상승추세가 꺾이지 않고 견조하게 유지 중이므로 "
                    f"매도 명령을 기각(VETO)하고 상승추세가 꺾일 때까지 끝까지 가지고 갑니다!"
                ),
            }

        # [핵심 수호 4] 일반 상승추세 종목도 장세별 최소 1차 익절 기준(eff_uptrend_tp) 이상 이익실현 시에만 매도!
        is_eod_clearance = bool(ctx.get("is_eod_same_day_clearance", False))
        if not is_eod_clearance and is_uptrend_hold and 0.0 <= pnl_val < eff_uptrend_tp:
            return {
                "allowed": False,
                "veto_reason": (
                    f"[👑대원칙 제5조(상승추세 종목 장세별 최소 +{eff_uptrend_tp:.1f}% 이상 이익실현 원칙) VETO] "
                    f"상승추세 보유 종목 '{tk}'의 현재 수익률({pnl_val:+.2f}%)이 현재 장세 최소 익절 기준(+{eff_uptrend_tp:.1f}%) 미만이므로 "
                    f"성급한 조기 익절/교체매도 명령을 기각(VETO)하고 추세가 꺾일 때까지 홀딩합니다!"
                ),
            }

        return {
            "allowed": True,
            "veto_reason": f"제5대원칙(장세별 동적 익절 +{eff_uptrend_tp:.1f}%/+{eff_full_uptrend_tp:.1f}%↑ · {eff_max_loss_floor:.1f}% 이하 매도금지) 검증 통과",
        }

    def evaluate_custom_principles(
        self,
        principles: list[dict],
        side: str,
        ticker: str,
        qty: int,
        price: int,
        context: dict | None = None,
    ) -> dict:
        """
        사용자가 제1~5대원칙 외에 추가로 입력한 커스텀 대원칙 등의 조건을 실시간 검사합니다.
        """
        ctx = context or {}
        side_u = side.upper()
        core_codes = {
            "NO_MARGIN_TRADING",
            "EQUAL_WEIGHT_DIVERSIFICATION",
            "MAX_DAILY_STOP_LOSS_LIMIT_5",
            "LEADING_SECTOR_AND_BEAR_INVERSE_ONLY",
            "UPTREND_3PCT_PROFIT_AND_NO_SELL_BELOW_MINUS_2PCT",
        }
        for p in principles:
            if not p.get("enabled", True) or p.get("code") in core_codes:
                continue
            rule_txt = f"{p.get('title', '')} {p.get('rule_text', '')} {p.get('description', '')}"
            # 1) 무조건 손절 금지 관련 커스텀 대원칙이 추가된 경우
            if side_u == "SELL" and ("손절" in rule_txt or "손해" in rule_txt) and ("절대 금지" in rule_txt or "무조건 금지" in rule_txt):
                pnl_pct = ctx.get("pnl_pct")
                if pnl_pct is not None and float(pnl_pct) < 0.25:
                    return {
                        "allowed": False,
                        "principle_title": p.get("title", "대원칙"),
                        "veto_reason": f"[👑{p.get('title')} VETO] 현재 수익률({float(pnl_pct):+.2f}%)이 손실/수수료 미달 구간이므로 매도를 기각합니다.",
                    }
            # 2) 특정 시각 이후 매수 금지 대원칙이 등록된 경우
            if side_u == "BUY" and "매수" in rule_txt and ("금지" in rule_txt or "않는다" in rule_txt):
                m_hr = re.search(r"(\d{1,2})\s*시\s*(?:(\d{1,2})\s*분)?\s*이후", rule_txt)
                if m_hr:
                    limit_hm = int(m_hr.group(1)) * 100 + int(m_hr.group(2) or 0)
                    now_hm = datetime.now(KST).hour * 100 + datetime.now(KST).minute
                    if now_hm >= limit_hm:
                        return {
                            "allowed": False,
                            "principle_title": p.get("title", "대원칙"),
                            "veto_reason": f"[👑{p.get('title')} VETO] 지정된 제한 시각({limit_hm // 100:02d}:{limit_hm % 100:02d}) 이후 신규 매수를 기각합니다.",
                        }
        return {"allowed": True, "principle_title": "", "veto_reason": ""}


class SupremePrincipleAgent:
    """
    [0순위 최고헌법 본부 AI] 👑 대원칙 에이전트 (SupremePrincipleAgent)
    - 파이프라인 실행 서열: **0순위 (최상위 절대 권위 — 1~7순위 모든 본부 AI보다 우선!)**
    - 현재 발효 중인 4대 핵심 헌법:
      · 제1대원칙 (`NO_MARGIN_TRADING`): 절대로 미수거래를 하지 않는다 (100% 순수 현금 범위 내 매수 강제)
      · 제2대원칙 (`EQUAL_WEIGHT_DIVERSIFICATION`): 항상 균등한 비율(1/N)로 분할 투자하며 단일 종목 몰빵을 절대 금지한다
      · 제3대원칙 (`MAX_DAILY_STOP_LOSS_LIMIT_5`): 하루 거래시간 동안 손절은 절대 5번을 초과하지 않는다 (일일 손절 최대 5회 제한)
      · 제4대원칙 (`LEADING_SECTOR_AND_BEAR_INVERSE_ONLY`): 모든 매매는 해당일 주도섹터의 종목만을 매수하며, 약세장일 경우에는 인버스(X1)를 매매한다
    - 산하 3대 서브 에이전트:
      · Sub-Agent 0-1 (`NoMarginAbsoluteGuardSubAgent`): 제1대원칙 '절대로 미수거래를 하지 않는다' API·계좌 이중 강제 집행관
      · Sub-Agent 0-2 (`DynamicPrincipleRegistrySubAgent`): 제2대원칙 '1/N 균등비율 분할투자·몰빵금지' 집행 & 대원칙 헌법 관리관
      · Sub-Agent 0-3 (`SupremeVetoEnforcementSubAgent`): 제3대원칙 '일일 손절 5회 제한' & 제4대원칙 '당일 주도섹터 전용 매수·약세장 인버스 매매' 거부권(VETO) 집행관
    """

    def __init__(self, kis_client=None):
        self.kis = kis_client
        self.no_margin_guard = NoMarginAbsoluteGuardSubAgent()
        self.registry = DynamicPrincipleRegistrySubAgent()
        self.veto_enforcer = SupremeVetoEnforcementSubAgent()
        load_supreme_principles()

    def get_principles(self) -> list[dict]:
        return self.registry.get_all_principles()

    def add_new_principle(self, title: str, rule_text: str, code: str = "", immutable: bool = False) -> dict:
        return self.registry.add_principle(title=title, rule_text=rule_text, code=code, immutable=immutable)

    def get_status_summary(self, bal_snapshot: dict | None = None, leading_sectors: list[str] | None = None) -> dict:
        cfg = load_supreme_principles()
        principles = cfg.get("principles", [])
        active_p = [p for p in principles if p.get("enabled", True)]
        stop_st = self.veto_enforcer.get_today_stop_loss_status(kis_client=self.kis, max_limit=5)
        settled_net = float((bal_snapshot or {}).get("settled_net_asset", 0.0) or 1_000.0)
        eq_tier = compute_equal_weight_tier_sizing(settled_net, initial_principal=1_000.0)
        lead_str = ", ".join((leading_sectors or [])[:3]) or "미국 실시간 주도섹터(반도체·AI하드웨어, 빅테크·클라우드, 사이버보안·양자 등) 자동감지"
        return {
            "pipeline_rank": 0,
            "authority": "ABSOLUTE_SUPREME (전 에이전트 명령 최우선 통제)",
            "status": "ENFORCING",
            "active_principles_count": len(active_p),
            "principles": principles,
            "today_stop_loss_count": stop_st["stop_loss_count"],
            "max_daily_stop_loss_limit": stop_st["max_limit"],
            "stop_loss_locked_today": stop_st["stop_loss_locked_today"],
            "today_leading_sectors": leading_sectors or [],
            "equal_weight_tier": eq_tier,
            "veto_count": int(cfg.get("veto_count", 0)),
            "last_veto_msg": cfg.get("last_veto_msg", ""),
            "veto_history": cfg.get("veto_history", [])[:20],
            "sub_agents": {
                "Sub-Agent 0-1 (🚫제1대원칙 미수절대금지)": "외화예수금(CTRP6504R) 및 TTTS3007R(해외 매수가능수량) 검증으로 미수거래 100% 원천 차단",
                "Sub-Agent 0-2 (⚖️제2대원칙 1/N균등투자·몰빵금지)": (
                    f"{eq_tier['tier_label']} · 종목당 {eq_tier['equal_weight_pct']:.1f}%(${eq_tier['slot_budget']:,.2f}) 균등배분 강제 & 중복매수(몰빵) 즉시 VETO"
                ),
                "Sub-Agent 0-3 (🛑제3원칙 손절5회제한 & 🎯제4원칙 주도섹터·인버스 VETO)": (
                    f"금일 손절 {stop_st['stop_loss_count']}/{stop_st['max_limit']}회 "
                    f"({'🚨5회 도달 -> 추가 손절 VETO!' if stop_st['stop_loss_locked_today'] else '여유 ' + str(stop_st['remaining_stop_loss_allowance']) + '회'}) "
                    f"| 🎯당일 주도섹터 전용매수: [{lead_str}] (비주도섹터 VETO) | 누적 거부권: {int(cfg.get('veto_count', 0))}건"
                ),
            },
        }

    def enforce_pre_cycle_mandates(
        self,
        state: dict,
        bal_snapshot: dict | None = None,
        macro_info: dict | None = None,
    ) -> dict:
        """
        매 사이클 시작 시 1~7순위 에이전트가 작동하기 전에 0순위 대원칙 에이전트가 먼저
        제1대원칙(미수금지), 제2대원칙(1/N 균등비율 분할투자), 제3대원칙(일일 손절 5회 제한),
        제4대원칙(당일 주도섹터 전용 매수 · 약세장 인버스 매매)을 강제 통제합니다.
        """
        principles = self.get_principles()
        no_margin_active = any(p.get("code") == "NO_MARGIN_TRADING" and p.get("enabled", True) for p in principles)
        equal_weight_active = any(p.get("code") == "EQUAL_WEIGHT_DIVERSIFICATION" and p.get("enabled", True) for p in principles)
        stop_limit_active = any(p.get("code") == "MAX_DAILY_STOP_LOSS_LIMIT_5" and p.get("enabled", True) for p in principles)
        leading_sector_active = any(p.get("code") == "LEADING_SECTOR_AND_BEAR_INVERSE_ONLY" and p.get("enabled", True) for p in principles)

        margin_locked = False
        safe_orderable_cash = 0.0
        init_principal = float(state.get("initial_principal", 1_000.0) or 1_000.0)
        settled_net = float(state.get("total_budget", init_principal) or init_principal)

        if bal_snapshot and isinstance(bal_snapshot, dict):
            d2_dep = float(bal_snapshot.get("d2_deposit", 0.0) or 0.0)
            d0_dep = float(bal_snapshot.get("d0_deposit", bal_snapshot.get("deposit", 0.0)) or 0.0)
            ord_cash = float(bal_snapshot.get("orderable_cash", 0.0) or 0.0)
            has_margin = bool(bal_snapshot.get("has_margin_debt", False))
            if float(bal_snapshot.get("settled_net_asset", 0.0) or 0.0) >= 50.0:
                settled_net = float(bal_snapshot.get("settled_net_asset", 0.0))
            if no_margin_active and (has_margin or d2_dep <= 0 or d0_dep < 0 or ord_cash <= 0):
                margin_locked = True
                safe_orderable_cash = 0.0
                bal_snapshot["orderable_cash"] = 0.0
            else:
                safe_orderable_cash = min(d2_dep, ord_cash)
                if d0_dep > 0:
                    safe_orderable_cash = min(safe_orderable_cash, d0_dep)
                bal_snapshot["orderable_cash"] = round(safe_orderable_cash, 2)

        # [제2대원칙 강제] 금액 구간별 1/N 균등 분할투자 슬롯 수 및 1슬롯 균등 한도를 state에 최우선 강제 주입
        eq_sizing = compute_equal_weight_tier_sizing(settled_net, initial_principal=init_principal)
        if equal_weight_active:
            state["total_budget"] = eq_sizing["total_capital"]
            state["max_positions"] = eq_sizing["max_positions"]
            state["max_price_per_share"] = eq_sizing["slot_budget"]
            state["equal_weight_pct"] = eq_sizing["equal_weight_pct"]
            state["equal_slot_budget"] = eq_sizing["slot_budget"]

        # [제3대원칙 강제] 금일 손절 횟수 집계 및 5회 도달 시 손절 차단 스위치 강제 발동
        stop_st = self.veto_enforcer.get_today_stop_loss_status(kis_client=self.kis, max_limit=5)
        state["today_stop_loss_count"] = stop_st["stop_loss_count"]
        state["max_daily_stop_loss_limit"] = stop_st["max_limit"]
        state["stop_loss_locked_today"] = bool(stop_limit_active and stop_st["stop_loss_locked_today"])

        # [제4대원칙 강제] 당일 실시간 주도섹터 및 초약세장(1단계 급락장) 한정 인버스 매매 기준을 state에 동기화
        m_info = macro_info or {}
        today_leading = list(m_info.get("today_leading_sectors") or m_info.get("global_priority_sectors") or state.get("today_leading_sectors") or [])
        is_bear_mkt = bool(m_info.get("is_extreme_bear_market", m_info.get("is_bear_market_regime", False)))
        if today_leading:
            state["today_leading_sectors"] = today_leading
        state["is_bear_market_regime"] = is_bear_mkt
        state["is_extreme_bear_market"] = is_bear_mkt

        ma = state.setdefault("multi_agent_status", {})
        summary = self.get_status_summary(bal_snapshot=bal_snapshot, leading_sectors=today_leading)
        lead_tag = "초약세장(1단계급락) ➔ X1 인버스만 매수" if is_bear_mkt else f"어중간한장 인버스금지 · 당일주도[{', '.join(today_leading[:2]) or '실시간감지'}]"
        ma["supreme_principle_agent"] = {
            "pipeline_rank": 0,
            "status": "SUPREME_ACTIVE",
            "last_check_at": datetime.now(KST).strftime("%H:%M:%S"),
            "active_principle_count": summary["active_principles_count"],
            "active_principles": [p.get("title", "") for p in principles if p.get("enabled", True)],
            "today_stop_loss_count": stop_st["stop_loss_count"],
            "max_daily_stop_loss_limit": stop_st["max_limit"],
            "stop_loss_locked_today": stop_st["stop_loss_locked_today"],
            "today_leading_sectors": today_leading,
            "is_bear_market_regime": is_bear_mkt,
            "equal_slot_budget": eq_sizing["slot_budget"],
            "max_positions": eq_sizing["max_positions"],
            "veto_count": summary["veto_count"],
            "margin_buy_locked": margin_locked,
            "sub_agents": summary["sub_agents"],
            "msg": (
                f"[👑0순위 대원칙 AI · 절대우위] "
                f"①미수금지(순수외화현금 ${safe_orderable_cash:,.2f}) · "
                f"②1/{eq_sizing['max_positions']} 균등투자({eq_sizing['equal_weight_pct']:.1f}%=${eq_sizing['slot_budget']:,.2f}) · "
                f"③일일손절제한({stop_st['stop_loss_count']}/{stop_st['max_limit']}회"
                + (" 🚨VETO잠금" if stop_st["stop_loss_locked_today"] else "")
                + f") · ④미국주도섹터전용({lead_tag})"
            ),
        }
        return {
            "no_margin_active": no_margin_active,
            "equal_weight_active": equal_weight_active,
            "stop_limit_active": stop_limit_active,
            "leading_sector_active": leading_sector_active,
            "today_leading_sectors": today_leading,
            "is_bear_market_regime": is_bear_mkt,
            "margin_buy_locked": margin_locked,
            "safe_orderable_cash": safe_orderable_cash,
            "equal_slot_budget": eq_sizing["slot_budget"],
            "max_positions": eq_sizing["max_positions"],
            "today_stop_loss_count": stop_st["stop_loss_count"],
            "stop_loss_locked_today": stop_st["stop_loss_locked_today"],
            "principles_count": summary["active_principles_count"],
        }

    def validate_and_override_order(
        self,
        side: str,
        ticker: str,
        qty: int,
        price: int = 0,
        order_type: str = "01",
        bal_snapshot: dict | None = None,
        context: dict | None = None,
    ) -> dict:
        """
        모든 에이전트(1~6순위) 및 KISClient.place_order()가 주문을 전송하기 직전에 반드시 통과해야 하는
        0순위 대원칙 에이전트의 최종 검문소입니다.
        """
        principles = self.get_principles()
        side_u = side.upper()
        tk = str(ticker).strip()

        if side_u == "BUY":
            # 1) [제1대원칙 검문] 절대로 미수거래를 하지 않는다 (100% 현금 범위 검증)
            res_m = self.no_margin_guard.verify_no_margin_for_buy(
                kis_client=self.kis,
                ticker=tk,
                qty=qty,
                price=price,
                order_type=order_type,
                bal_snapshot=bal_snapshot,
            )
            if not res_m["allowed"]:
                self.veto_enforcer.record_veto(
                    principle_title="제1대원칙: 절대로 미수거래를 하지 않는다",
                    ticker=tk,
                    side=side_u,
                    reason=res_m["veto_reason"],
                )
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "veto_reason": res_m["veto_reason"],
                }
            qty = int(res_m["approved_qty"])

            # 2) [제2대원칙 검문] 항상 균등한 비율(1/N)로 분할 투자하며 단일 종목 몰빵을 절대 금지한다
            res_eq = self.registry.verify_equal_weight_for_buy(
                kis_client=self.kis,
                ticker=tk,
                qty=qty,
                price=price,
                bal_snapshot=bal_snapshot,
                context=context,
            )
            if not res_eq["allowed"]:
                self.veto_enforcer.record_veto(
                    principle_title="제2대원칙: 항상 균등한 비율(1/N)로 분할 투자하며 단일 종목 몰빵을 절대 금지한다",
                    ticker=tk,
                    side=side_u,
                    reason=res_eq["veto_reason"],
                )
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "veto_reason": res_eq["veto_reason"],
                }
            qty = int(res_eq["approved_qty"])

            # 3) [제4대원칙 검문] 모든 매매는 해당일 주도섹터의 종목만을 매수하며, 약세장일 경우에는 인버스(X1)를 매매한다
            res_lead = self.veto_enforcer.verify_leading_sector_or_inverse_for_buy(
                ticker=tk,
                context=context,
            )
            if not res_lead["allowed"]:
                self.veto_enforcer.record_veto(
                    principle_title="제4대원칙: 모든 매매는 해당일 주도섹터의 종목만을 매수하며, 약세장일 경우에는 인버스(X1)를 매매한다",
                    ticker=tk,
                    side=side_u,
                    reason=res_lead["veto_reason"],
                )
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "veto_reason": res_lead["veto_reason"],
                }

        elif side_u == "SELL":
            # 3-A) [제5대원칙 매도 검문] 시황 5단계별 동적 익절(+1.3%~+3.8% / 완전상승 +2.4%~+8.0%↑) & 장세별 하한선(-1.5%~-3.0% 이하) 매도 절대 금지!
            ctx_sell = context or {}
            res_up_fl = self.veto_enforcer.verify_uptrend_profit_and_loss_floor_for_sell(
                kis_client=self.kis,
                ticker=tk,
                price=price,
                order_type=order_type,
                bal_snapshot=bal_snapshot,
                context=ctx_sell,
                min_uptrend_tp_pct=float(ctx_sell.get("min_uptrend_tp_pct", 2.2)),
                min_full_uptrend_tp_pct=float(ctx_sell.get("min_full_uptrend_tp_pct", 4.2)),
                max_allowed_loss_pct=float(ctx_sell.get("max_allowed_loss_floor_pct", -2.0)),
            )
            if not res_up_fl["allowed"]:
                self.veto_enforcer.record_veto(
                    principle_title="제5대원칙: 시황 5단계별 동적 익절 및 급락 투매 하한선 매도 절대 금지",
                    ticker=tk,
                    side=side_u,
                    reason=res_up_fl["veto_reason"],
                )
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "veto_reason": res_up_fl["veto_reason"],
                }

            # 3-B) [제3대원칙 검문] 하루 거래시간 동안 손절은 절대 5번을 초과하지 않는다 (일일 손절 최대 5회 제한)
            res_sl = self.veto_enforcer.verify_daily_stop_loss_limit_for_sell(
                kis_client=self.kis,
                ticker=tk,
                price=price,
                order_type=order_type,
                bal_snapshot=bal_snapshot,
                context=context,
                max_limit=5,
            )
            if not res_sl["allowed"]:
                self.veto_enforcer.record_veto(
                    principle_title="제3대원칙: 하루 거래시간 동안 손절은 절대 5번을 초과하지 않는다",
                    ticker=tk,
                    side=side_u,
                    reason=res_sl["veto_reason"],
                )
                return {
                    "allowed": False,
                    "approved_qty": 0,
                    "veto_reason": res_sl["veto_reason"],
                }

        # 4) 추가로 등록된 커스텀 대원칙(제5대원칙 등) 검증
        res_c = self.veto_enforcer.evaluate_custom_principles(
            principles=principles,
            side=side_u,
            ticker=tk,
            qty=qty,
            price=price,
            context=context,
        )
        if not res_c["allowed"]:
            self.veto_enforcer.record_veto(
                principle_title=res_c.get("principle_title", "대원칙"),
                ticker=tk,
                side=side_u,
                reason=res_c["veto_reason"],
            )
            return {
                "allowed": False,
                "approved_qty": 0,
                "veto_reason": res_c["veto_reason"],
            }

        return {
            "allowed": True,
            "approved_qty": qty,
            "veto_reason": "",
        }

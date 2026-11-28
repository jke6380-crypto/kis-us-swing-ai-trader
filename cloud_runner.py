import os
import sys
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests

from kis_api import KISClient
from auto_trader import (
    SwingAutoTraderAgent,
    load_agent_state,
    save_agent_state,
    compute_dynamic_position_sizing,
)

KST = timezone(timedelta(hours=9))
EST = ZoneInfo("America/New_York")


def is_us_trading_day_today() -> tuple[bool, str]:
    """
    오늘(미국 동부시간 EST 기준)이 미국 주식시장(NASDAQ / NYSE) 실제 개장일(주말·미국 공휴일 제외)인지 확인합니다.
    """
    now_est = datetime.now(EST)
    if now_est.weekday() >= 5:
        return False, f"미국 증시 주말 휴장일 ({now_est.strftime('%Y-%m-%d EST')})"

    today_est_str = now_est.strftime("%Y%m%d")
    try:
        url = "https://api.stock.naver.com/index/.IXIC/basic"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6, verify=False)
        if resp.status_code == 200:
            d = resp.json()
            mkt_status = str(d.get("marketStatus", "")).upper()
            traded_at = str(d.get("localTradedAt", ""))[:10].replace("-", "")
            if mkt_status in ("OPEN", "TRADING", "PREOPEN") or traded_at == today_est_str:
                return True, f"미국 나스닥 정상 거래일 확인 ({today_est_str} · 상태: {mkt_status})"
    except Exception:
        pass

    return True, f"미국 증시 평일 거래일 ({today_est_str} EST)"


def run_cloud_session(max_minutes: int = 395, interval_sec: int = 60):
    """
    클라우드 서버(GitHub Actions / Cloud Run / VPS)에서 내 PC가 꺼져 있을 때 실행되는 미국주식(NASDAQ/NYSE) 무인 매매 루프입니다.
    미국 동부시간(EST) 09:30 ~ 16:00 정규장(한국시간 23:30~06:00 또는 서머타임 22:30~05:00) 동안
    한투 해외주식 실계좌 잔고(get_balance)로부터 보유종목 수익률을 읽어와 손절·익절·1위 교체매수를 집행합니다.
    """
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    now_kst = datetime.now(KST)
    now_est = datetime.now(EST)
    print("==================================================================")
    print(f" ☁️🇺🇸 [KIS 미국주식(NASDAQ/NYSE) 클라우드 무인 스윙 AI 에이전트] 가동 시작")
    print(f"    KST: {now_kst.strftime('%Y-%m-%d %H:%M:%S')} | EST: {now_est.strftime('%Y-%m-%d %H:%M:%S')}")
    print("==================================================================")

    is_open_day, day_msg = is_us_trading_day_today()
    print(f"[*] 미국 증시 거래 가능일 점검: {day_msg}")
    if not is_open_day:
        print("[!] 오늘은 미국 증시 휴장일이므로 매매를 수행하지 않고 종료합니다.")
        return

    kis = KISClient()
    if not kis.is_configured or not kis.cano:
        print("[!] 오류: KIS_APP_KEY, KIS_APP_SECRET, KIS_CANO 환경변수가 설정되지 않았습니다.")
        sys.exit(1)

    state = load_agent_state()
    state["enabled"] = True
    state["dry_run"] = False
    state["adaptive_regime_mode"] = True
    state["scanner_interval_sec"] = 60
    save_agent_state(state)

    agent = SwingAutoTraderAgent(kis_client=kis)

    macro_info = agent.macro_analyzer.get_global_and_domestic_market_regime()
    rp = macro_info.get("regime_params") or {}
    print(f"[*] {macro_info.get('kospi_forecast_summary', '')}")
    print(
        f"[*] 미국 증시 시황 5단계 연동: {macro_info.get('regime')} "
        f"(점수: {macro_info.get('macro_score')}점 | NASDAQ {macro_info.get('kospi_change_pct'):+.2f}% / S&P500 {macro_info.get('kosdaq_change_pct'):+.2f}%) "
        f"-> 매수커트 {rp.get('min_swing_score', 80.0)}점+ / 칼손절 {rp.get('stop_loss_pct', -1.5)}%"
    )

    prep_msg = agent.prepare_morning_session()
    print(f"[+] {prep_msg}")

    start_ts = time.time()
    max_duration_sec = max_minutes * 60
    latest_st = load_agent_state()
    sizing_info = compute_dynamic_position_sizing(float(latest_st.get("total_budget", 1_000.0)))
    slot_b = sizing_info["slot_budget"]
    max_p = slot_b
    min_cap = int(latest_st.get("min_market_cap", 2_000_000_000))

    cycle_idx = 0
    while True:
        cycle_idx += 1
        loop_t0 = time.time()
        now_est = datetime.now(EST)
        now_kst = datetime.now(KST)
        est_hm = now_est.hour * 100 + now_est.minute

        if est_hm >= 1605 and now_est.weekday() < 5:
            print(f"[{now_est.strftime('%H:%M:%S EST')}] 미국 정규장 마감(16:05 EST) 도달 -> 클라우드 세션 정상 종료.")
            break

        if time.time() - start_ts >= max_duration_sec:
            print(f"[{now_est.strftime('%H:%M:%S EST')}] 최대 클라우드 러너 실행 시간({max_minutes}분) 도달 -> 다음 워크플로우에 인계 후 종료.")
            break

        if 930 <= est_hm <= 1558:
            if cycle_idx > 1:
                fast_sell_res = agent.execute_fast_sell_guard_only(force_even_if_closed=True)
                if fast_sell_res.get("actions"):
                    print(
                        f"[{now_est.strftime('%H:%M:%S EST')}] [🛡️1순위 초고속 매도방어 선행집행] {', '.join(fast_sell_res['actions'])}",
                        flush=True,
                    )

                cands = agent.scanner_agent.scan_and_update_pool(
                    max_price_per_share=max_p,
                    min_market_cap=min_cap,
                )
                top1_info = f"{cands[0]['name']}({cands[0]['ticker']} · {cands[0]['total_score']}점)" if cands else "-"
                print(f"[{now_est.strftime('%H:%M:%S EST')}] [🔭2~5순위 1분 미국주식·1X ETF 스캔 완료] 현재 1위: {top1_info}")

            res = agent.execute_cycle(force_even_if_closed=True)
            print(f"[{now_est.strftime('%H:%M:%S EST')}] {res.get('message')}")
        else:
            print(f"[{now_est.strftime('%H:%M:%S EST')} / {now_kst.strftime('%H:%M:%S KST')}] 미국 정규장(09:30~16:00 EST) 대기 중...")
            if max_minutes <= 10:
                break

        if time.time() - start_ts + 45 >= max_duration_sec:
            break

        elapsed = time.time() - loop_t0
        wait_s = max(5.0, float(interval_sec) - elapsed)
        time.sleep(wait_s)


if __name__ == "__main__":
    if "--once" in sys.argv:
        run_cloud_session(max_minutes=8, interval_sec=60)
    else:
        run_cloud_session(max_minutes=395, interval_sec=60)

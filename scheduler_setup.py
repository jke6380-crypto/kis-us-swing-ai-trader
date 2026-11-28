import os
import sys
import subprocess
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TASK_NAME = "KIS_US_Swing_AI_AutoTrader"
PYTHONW_EXE = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Programs",
    "Python",
    "Python312",
    "pythonw.exe",
)
PYTHON_EXE = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Programs",
    "Python",
    "Python312",
    "python.exe",
)
RUNNER_BAT = os.path.join(BASE_DIR, "run_scheduled_agent.bat")


def ensure_runner_script() -> str:
    """
    Windows 작업 스케줄러가 미국 정규장 개장 전(매일 저녁 22:00 KST) 호출할 배치 스크립트를 생성합니다.
    (원래 국내주식 증권거래 에이전트 폴더와 100% 독립 분리)
    """
    py_path = PYTHON_EXE if os.path.exists(PYTHON_EXE) else sys.executable
    content = (
        "@echo off\n"
        f'cd /d "{BASE_DIR}"\n'
        f'"{py_path}" "{os.path.join(BASE_DIR, "auto_trader.py")}" --scheduled >> "{os.path.join(BASE_DIR, "scheduler_run.log")}" 2>&1\n'
    )
    with open(RUNNER_BAT, "w", encoding="mbcs", errors="replace") as f:
        f.write(content)
    return RUNNER_BAT


def ensure_startup_vbs() -> str:
    """
    Windows 시작프로그램(Startup) 폴더에 미국주식 전용 무소음 백그라운드 실행 스크립트(KIS_US_Swing_AI_AutoTrader.vbs)를 등록하여
    기존 국내주식 에이전트(포트 8501)와 전혀 충돌하지 않고 별도 로컬호스트 포트(8502) 및 데몬으로 즉시 작동하도록 보장합니다.
    """
    startup_dir = os.path.join(
        os.environ.get("APPDATA", ""),
        "Microsoft",
        "Windows",
        "Start Menu",
        "Programs",
        "Startup",
    )
    py_exe = PYTHON_EXE if os.path.exists(PYTHON_EXE) else sys.executable
    pyw = PYTHONW_EXE if os.path.exists(PYTHONW_EXE) else py_exe
    script_path = os.path.join(BASE_DIR, "auto_trader.py")
    app_path = os.path.join(BASE_DIR, "app.py")
    vbs_path = os.path.join(startup_dir, "KIS_US_Swing_AI_AutoTrader.vbs")
    vbs_content = (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        f'WshShell.CurrentDirectory = "{BASE_DIR}"\n'
        f'WshShell.Run """{pyw}"" ""{script_path}"" --daemon", 0, False\n'
        f'WshShell.Run """{py_exe}"" -m streamlit run ""{app_path}"" --server.port 8502 --server.address 0.0.0.0 --server.headless true", 0, False\n'
    )
    try:
        os.makedirs(startup_dir, exist_ok=True)
        with open(vbs_path, "w", encoding="mbcs", errors="replace") as f:
            f.write(vbs_content)
    except Exception:
        pass
    return vbs_path


def register_daily_schedule(start_time: str = "22:00") -> tuple[bool, str]:
    """
    Windows 작업 스케줄러(schtasks)에 평일(MON~FRI) 매일 저녁 22:00 KST(미국장 개장 전 프리마켓) 자동 실행 작업을 등록합니다.
    """
    runner_path = ensure_runner_script()
    vbs_path = ensure_startup_vbs()
    cmd = [
        "schtasks",
        "/Create",
        "/TN",
        TASK_NAME,
        "/TR",
        f'"{runner_path}"',
        "/SC",
        "WEEKLY",
        "/D",
        "MON,TUE,WED,THU,FRI",
        "/ST",
        start_time,
        "/F",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="mbcs", errors="replace")
        if res.returncode == 0:
            ps_wake_cmd = (
                f"$s = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable; "
                f"Set-ScheduledTask -TaskName '{TASK_NAME}' -Settings $s"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps_wake_cmd], capture_output=True)
            return True, f"미국주식 전용 Windows 작업 스케줄러({TASK_NAME}) 등록 완료! (매주 월~금 {start_time} KST 자동 시작)"
        return False, f"스케줄러 등록 실패: {res.stderr or res.stdout}"
    except Exception as e:
        return False, f"스케줄러 명령 실행 오류: {e}"


def unregister_daily_schedule() -> tuple[bool, str]:
    cmd = ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="mbcs", errors="replace")
        if res.returncode == 0:
            return True, "미국주식 전용 Windows 작업 스케줄러에서 자동 실행 작업이 해제되었습니다."
        return False, f"작업 해제 실패(또는 미등록 상태): {res.stderr or res.stdout}"
    except Exception as e:
        return False, f"오류: {e}"


def get_schedule_status() -> dict:
    startup_vbs = os.path.join(
        os.environ.get("APPDATA", ""),
        "Microsoft",
        "Windows",
        "Start Menu",
        "Programs",
        "Startup",
        "KIS_US_Swing_AI_AutoTrader.vbs",
    )
    has_startup = os.path.exists(startup_vbs)
    cmd = ["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="mbcs", errors="replace")
        if res.returncode != 0:
            if has_startup:
                return {"registered": True, "detail": "미국주식 Windows 시작프로그램(포트 8502 & 백그라운드 데몬) 등록됨"}
            return {"registered": False, "detail": "미등록"}
        lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
        info_text = " | ".join(lines[:4]) if lines else "등록됨"
        if has_startup:
            info_text += " + 시작프로그램(8502) 등록됨"
        return {"registered": True, "detail": info_text}
    except Exception as e:
        if has_startup:
            return {"registered": True, "detail": "미국주식 Windows 시작프로그램 등록됨"}
        return {"registered": False, "detail": str(e)}


if __name__ == "__main__":
    ok, msg = register_daily_schedule("22:00")
    print(msg)
    status = get_schedule_status()
    print("현재 미국주식 스케줄러 상태:", status)

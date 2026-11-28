import os
import json
import time
import threading
from datetime import datetime, timedelta, timezone
import requests
import urllib3
from dotenv import load_dotenv

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

KST = timezone(timedelta(hours=9))

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
TOKEN_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token_cache.json")

_TOKEN_LOCK = threading.Lock()
_MEM_TOKEN_CACHE: dict = {}
_LAST_403_TS: float = 0.0

load_dotenv(ENV_FILE, override=True)


def _get_config() -> tuple[str, str, str]:
    load_dotenv(ENV_FILE, override=True)
    app_key = os.getenv("KIS_APP_KEY", "").strip()
    app_secret = os.getenv("KIS_APP_SECRET", "").strip()
    base_url = os.getenv("KIS_BASE_URL", "").strip()
    if not app_key or app_key == "YOUR_APP_KEY":
        try:
            import streamlit as st
            if "KIS_APP_KEY" in st.secrets:
                app_key = str(st.secrets["KIS_APP_KEY"]).strip()
            if "KIS_APP_SECRET" in st.secrets:
                app_secret = str(st.secrets["KIS_APP_SECRET"]).strip()
            if "KIS_BASE_URL" in st.secrets:
                base_url = str(st.secrets["KIS_BASE_URL"]).strip()
        except Exception:
            pass
    app_key = app_key or "YOUR_APP_KEY"
    app_secret = app_secret or "YOUR_APP_SECRET"
    base_url = base_url or "https://openapivts.koreainvestment.com:29443"
    return app_key, app_secret, base_url


def _issue_new_token() -> dict:
    """
    한국투자증권 API 서버에 새로운 접근 토큰(Access Token) 발급을 요청합니다.
    일시적 네트워크/SSL/빈 응답 오류 발생 시 최대 3회 자동 재시도합니다.
    """
    app_key, app_secret, base_url = _get_config()
    url = f"{base_url}/oauth2/tokenP"
    headers = {"content-type": "application/json; charset=utf-8"}
    body = {
        "grant_type": "client_credentials",
        "appkey": app_key,
        "appsecret": app_secret,
    }

    last_err = None
    for attempt in range(3):
        try:
            try:
                response = requests.post(url, headers=headers, data=json.dumps(body), timeout=10)
            except requests.exceptions.SSLError:
                response = requests.post(url, headers=headers, data=json.dumps(body), timeout=10, verify=False)
            response.raise_for_status()
            if not response.text or not response.text.strip():
                raise ValueError("KIS 토큰 서버 빈 응답 수신")
            data = response.json()
            if isinstance(data, dict) and data.get("access_token"):
                return data
            raise ValueError(f"유효하지 않은 토큰 응답: {str(data)[:120]}")
        except Exception as e:
            last_err = e
            if isinstance(e, requests.exceptions.HTTPError) and e.response is not None and e.response.status_code == 403:
                raise
            time.sleep(0.8 * (attempt + 1))
    raise last_err


def _load_cached_token(allow_recently_expired_fallback: bool = False) -> dict | None:
    """
    메모리 및 로컬 캐시 파일에서 유효한 토큰이 있는지 확인하여 반환합니다.
    만료 5분 전이거나 파일이 없으면 None을 반환합니다.
    """
    global _MEM_TOKEN_CACHE
    app_key, _, base_url = _get_config()
    now_kst_naive = datetime.now(KST).replace(tzinfo=None)
    margin = timedelta(seconds=0) if allow_recently_expired_fallback else timedelta(minutes=5)

    if _MEM_TOKEN_CACHE:
        if _MEM_TOKEN_CACHE.get("base_url") == base_url and _MEM_TOKEN_CACHE.get("app_key_prefix") == app_key[:6]:
            exp_str = _MEM_TOKEN_CACHE.get("access_token_token_expired")
            if exp_str:
                try:
                    if now_kst_naive + margin < datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S"):
                        return dict(_MEM_TOKEN_CACHE)
                except Exception:
                    pass

    if not os.path.exists(TOKEN_CACHE_FILE):
        return None

    try:
        with open(TOKEN_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if data.get("base_url") != base_url or data.get("app_key_prefix") != app_key[:6]:
            return None

        expired_str = data.get("access_token_token_expired")
        if not expired_str:
            return None

        expired_dt = datetime.strptime(expired_str, "%Y-%m-%d %H:%M:%S")
        if now_kst_naive + margin < expired_dt:
            _MEM_TOKEN_CACHE = dict(data)
            return data
    except Exception:
        return None

    return None


def _save_token_cache(token_data: dict) -> None:
    """
    발급받은 토큰 정보를 메모리 및 로컬 파일에 저장합니다.
    """
    global _MEM_TOKEN_CACHE
    app_key, _, base_url = _get_config()
    cache_payload = {
        "access_token": token_data.get("access_token"),
        "token_type": token_data.get("token_type"),
        "expires_in": token_data.get("expires_in"),
        "access_token_token_expired": token_data.get("access_token_token_expired"),
        "base_url": base_url,
        "app_key_prefix": app_key[:6],
        "saved_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _MEM_TOKEN_CACHE = dict(cache_payload)
    try:
        with open(TOKEN_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache_payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_access_token(force_refresh: bool = False) -> str:
    """
    유효한 Access Token 문자열을 반환합니다. (멀티스레드 동시 호출로 인한 1분당 1회 403 에러 방지 락 적용)
    """
    global _LAST_403_TS
    with _TOKEN_LOCK:
        if not force_refresh:
            cached = _load_cached_token()
            if cached and cached.get("access_token"):
                return cached["access_token"]

        if time.time() - _LAST_403_TS < 62.0:
            cached_any = _load_cached_token(allow_recently_expired_fallback=True)
            if cached_any and cached_any.get("access_token"):
                return cached_any["access_token"]
            raise RuntimeError("한투 API 토큰 발급 1분 쿨다운 대기 중 (잠시 후 자동 재시도)")

        try:
            token_data = _issue_new_token()
            _save_token_cache(token_data)
            return token_data["access_token"]
        except Exception as e:
            if isinstance(e, requests.exceptions.HTTPError) and e.response is not None and e.response.status_code == 403:
                _LAST_403_TS = time.time()
            fallback_tok = _load_cached_token(allow_recently_expired_fallback=True)
            if fallback_tok and fallback_tok.get("access_token"):
                return fallback_tok["access_token"]
            raise


def get_token_info(force_refresh: bool = False) -> dict:
    """
    토큰 상세 정보(만료일시 포함) 전체 딕셔너리를 반환합니다.
    """
    global _LAST_403_TS
    with _TOKEN_LOCK:
        if not force_refresh:
            cached = _load_cached_token()
            if cached:
                cached["from_cache"] = True
                return cached

        try:
            token_data = _issue_new_token()
            _save_token_cache(token_data)
            token_data["from_cache"] = False
            return token_data
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 403:
                _LAST_403_TS = time.time()
            raise


if __name__ == "__main__":
    app_key, app_secret, base_url = _get_config()
    print(f"[*] 접속 도메인: {base_url}")
    if app_key == "YOUR_APP_KEY" or app_secret == "YOUR_APP_SECRET" or "여기에_" in app_key:
        print("[!] 주의: KIS_APP_KEY 또는 KIS_APP_SECRET이 설정되지 않았습니다. (.env 파일을 확인해주세요)")

    try:
        info = get_token_info()
        source = "로컬 캐시 재사용" if info.get("from_cache") else "신규 발급"
        print(f"\n[+] 토큰 준비 완료! ({source})")
        print(f" - 토큰 타입: {info.get('token_type')}")
        print(f" - 만료 일시: {info.get('access_token_token_expired')}")
        print(f" - Access Token (앞 30자): {info.get('access_token', '')[:30]}...")
    except requests.exceptions.HTTPError as e:
        print(f"\n[-] HTTP 오류 발생: {e}")
        if e.response is not None:
            print(f" - 응답 내용: {e.response.text}")
    except Exception as e:
        print(f"\n[-] 토큰 발급 실패: {e}")

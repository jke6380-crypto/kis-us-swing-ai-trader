import os
import base64
import requests
from dotenv import load_dotenv
try:
    from nacl import encoding, public
    HAS_NACL = True
except ImportError:
    HAS_NACL = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")

DEPLOY_FILES = [
    "requirements.txt",
    ".gitignore",
    ".env.example",
    "auth.py",
    "kis_api.py",
    "dart_analyzer.py",
    "market_intel_debate.py",
    "swing_analyzer.py",
    "supreme_principle_agent.py",
    "supreme_principles.json",
    "agent_state.json",
    "top_candidates_cache.json",
    "auto_trader.py",
    "cloud_runner.py",
    "scheduler_setup.py",
    "github_deployer.py",
    "app.py",
    "run_app.bat",
    ".github/workflows/daily_swing_trader.yml",
]


def _encrypt_github_secret(public_key_b64: str, secret_value: str) -> str:
    pub_key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(pub_key)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def deploy_to_github(
    github_token: str,
    repo_name: str = "kis-us-swing-ai-trader",
    private: bool = True,
) -> tuple[bool, str, list[str]]:
    """
    Git 설치 없이 Python REST API만으로 미국주식(NASDAQ/NYSE) 전용 독립 저장소(기본명: kis-us-swing-ai-trader)를
    기존 한국주식 저장소와 완전히 별도로 생성·업로드하고 GitHub Actions Secrets를 암호화 등록합니다.
    """
    logs: list[str] = []
    token = github_token.strip()
    if not token:
        return False, "GitHub Personal Access Token(PAT)을 입력해주세요.", logs

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    user_resp = requests.get("https://api.github.com/user", headers=headers, timeout=10)
    if user_resp.status_code != 200:
        return (
            False,
            f"GitHub 인증 실패 (상태코드 {user_resp.status_code}): 토큰 권한(repo, workflow)을 확인해주세요.",
            logs,
        )
    username = user_resp.json().get("login")
    logs.append(f"✅ GitHub 계정 인증 완료: {username}")

    repo_url = f"https://api.github.com/repos/{username}/{repo_name}"
    repo_check = requests.get(repo_url, headers=headers, timeout=10)
    if repo_check.status_code == 404:
        create_resp = requests.post(
            "https://api.github.com/user/repos",
            headers=headers,
            json={
                "name": repo_name,
                "private": private,
                "auto_init": True,
                "description": "KIS US Stock (NASDAQ/NYSE) 24/365 Cloud Swing & Dupont Scalping AI Auto-Trader",
            },
            timeout=15,
        )
        if create_resp.status_code not in (200, 201):
            return False, f"미국주식 전용 저장소 생성 실패: {create_resp.text}", logs
        logs.append(f"✅ 미국주식 전용 비공개 저장소 신규 생성 완료: https://github.com/{username}/{repo_name}")
    else:
        logs.append(f"✅ 미국주식 전용 저장소 연결 완료: https://github.com/{username}/{repo_name}")

    uploaded_cnt = 0
    for rel_path in DEPLOY_FILES:
        abs_path = os.path.join(BASE_DIR, rel_path.replace("/", os.sep))
        if not os.path.exists(abs_path):
            continue
        with open(abs_path, "rb") as f:
            raw_bytes = f.read()
        content_b64 = base64.b64encode(raw_bytes).decode("utf-8")

        file_api_url = f"https://api.github.com/repos/{username}/{repo_name}/contents/{rel_path}"
        existing = requests.get(file_api_url, headers=headers, timeout=10)
        payload = {
            "message": f"Auto-deploy {rel_path} via KIS US Stock Swing AI Agent",
            "content": content_b64,
        }
        if existing.status_code == 200:
            sha = existing.json().get("sha")
            if sha:
                payload["sha"] = sha

        put_resp = requests.put(file_api_url, headers=headers, json=payload, timeout=15)
        if put_resp.status_code in (200, 201):
            uploaded_cnt += 1
            logs.append(f"  📤 업로드 성공: {rel_path}")
        else:
            logs.append(f"  ⚠️ 업로드 실패 ({rel_path}): {put_resp.status_code} {put_resp.text[:120]}")

    load_dotenv(ENV_FILE, override=True)
    secrets_to_set = {
        "KIS_APP_KEY": os.getenv("KIS_APP_KEY", "").strip(),
        "KIS_APP_SECRET": os.getenv("KIS_APP_SECRET", "").strip(),
        "KIS_BASE_URL": os.getenv("KIS_BASE_URL", "https://openapivts.koreainvestment.com:29443").strip(),
        "KIS_CANO": os.getenv("KIS_CANO", "").strip(),
        "KIS_ACNT_PRDT_CD": os.getenv("KIS_ACNT_PRDT_CD", "01").strip(),
        "DART_API_KEY": os.getenv("DART_API_KEY", "").strip(),
    }

    pub_key_url = f"https://api.github.com/repos/{username}/{repo_name}/actions/secrets/public-key"
    pk_resp = requests.get(pub_key_url, headers=headers, timeout=10)
    if pk_resp.status_code == 200 and HAS_NACL:
        pk_data = pk_resp.json()
        key_id = pk_data.get("key_id")
        pub_key_str = pk_data.get("key")
        secret_cnt = 0
        for s_name, s_val in secrets_to_set.items():
            if not s_val:
                continue
            encrypted_val = _encrypt_github_secret(pub_key_str, s_val)
            s_url = f"https://api.github.com/repos/{username}/{repo_name}/actions/secrets/{s_name}"
            s_resp = requests.put(
                s_url,
                headers=headers,
                json={"encrypted_value": encrypted_val, "key_id": key_id},
                timeout=10,
            )
            if s_resp.status_code in (201, 204):
                secret_cnt += 1
        logs.append(f"🔐 GitHub Actions Secrets 암호화 자동 등록 완료 ({secret_cnt}개 키: KIS_APP_KEY 등)")
    else:
        logs.append(f"⚠️ Secrets 공개키 조회 실패 ({pk_resp.status_code}): 토큰에 repo/workflow 권한이 있는지 확인해주세요.")

    summary = (
        f"🎉 미국주식 에이전트 GitHub 클라우드 별도 저장소 업로드 및 Secrets 세팅 완료! "
        f"(https://github.com/{username}/{repo_name} · 파일 {uploaded_cnt}개 업로드됨)"
    )
    return True, summary, logs

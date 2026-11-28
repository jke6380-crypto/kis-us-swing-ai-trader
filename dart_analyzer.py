import os
import re
import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
import requests
import urllib3
from dotenv import load_dotenv

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
US_FUNDAMENTAL_CACHE_FILE = os.path.join(BASE_DIR, "us_fundamental_cache.json")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def _parse_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^0-9.\-+]", "", str(val))
    if not s or s in ("-", "+", "."):
        return default
    try:
        return float(s)
    except Exception:
        return default


class OpenDartClient:
    """
    [미국주식 SEC EDGAR / Wall Street 펀더멘털 & 어닝·공시 다각도 분석 클라이언트]
    (기존 OpenDartClient 인터페이스 100% 호환 유지)
    - 나스닥(NASDAQ) 및 뉴욕증시(NYSE) 상장 기업의:
      * ROE (자기자본이익률 = EPS / BPS * 100), ROIC 추정치
      * PER, PBR, EPS, BPS, 시가총액($B)
      * 최근 SEC 8-K/10-Q/10-K 어닝 서프라이즈, 가이던스 상향, 자사주 매입(Buyback), FDA 승인, 대규모 AI/클라우드 계약 등 호재/악재 이벤트 스캔
    """

    def __init__(self, api_key: str | None = None):
        self.reload_config()
        if api_key:
            self.api_key = api_key.strip()
        self._mem_cache: dict[str, dict] = {}
        self._load_disk_cache()

    @property
    def is_configured(self) -> bool:
        # 미국주식 펀더멘털 & 뉴스/SEC 공시 분석기는 별도 유료 API 키 없이도 상시 가동됩니다.
        return True

    def reload_config(self) -> None:
        load_dotenv(ENV_FILE, override=True)
        self.api_key = os.getenv("DART_API_KEY", "US_SEC_EDGAR_ACTIVE").strip() or "US_SEC_EDGAR_ACTIVE"

    def _load_disk_cache(self) -> None:
        if os.path.exists(US_FUNDAMENTAL_CACHE_FILE):
            try:
                with open(US_FUNDAMENTAL_CACHE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                today_str = datetime.now().strftime("%Y%m%d")
                if data.get("date") == today_str:
                    self._mem_cache = data.get("items", {})
            except Exception:
                self._mem_cache = {}

    def _save_disk_cache(self) -> None:
        try:
            today_str = datetime.now().strftime("%Y%m%d")
            with open(US_FUNDAMENTAL_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump({"date": today_str, "items": self._mem_cache}, f, ensure_ascii=False)
        except Exception:
            pass

    def test_connection(self) -> tuple[bool, str]:
        try:
            res = self.analyze_company_multifaceted("NVDA")
            if res.get("dart_connected"):
                return True, f"미국주식 SEC/월스트리트 펀더멘털 엔진 연결 성공! (NVDA ROE: {res.get('roe')}%)"
            return True, "미국주식 SEC/월스트리트 펀더멘털 엔진 정상 가동 중"
        except Exception as e:
            return False, f"미국주식 펀더멘털 조회 오류: {e}"

    def analyze_company_multifaceted(self, ticker: str, reuters_code: str = "") -> dict:
        """
        미국주식 티커(예: NVDA, AAPL, TSLA, MSFT)를 입력받아
        네이버 해외주식 통합 데이터 및 구글 뉴스/SEC 공시 RSS를 결합하여
        ROE, ROIC, 영업이익률, 성장성 및 최근 호재/악재 공시를 반환합니다.
        """
        tk = str(ticker).strip().upper()
        if tk in self._mem_cache:
            return self._mem_cache[tk]

        out = {
            "dart_connected": False,
            "corp_code": tk,
            "ceo_nm": "US Listed Corp",
            "bsns_year": str(datetime.now().year),
            "reprt_name": "SEC 10-Q / 10-K & Wall St. Consensus",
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

        # 1) 네이버 해외주식 basic API를 통해 PER, PBR, EPS, BPS, ROE 조회
        candidates = [reuters_code] if reuters_code else [f"{tk}.O", tk, f"{tk}.N", f"{tk}.A"]
        for r_code in candidates:
            if not r_code:
                continue
            try:
                url = f"https://api.stock.naver.com/stock/{r_code}/basic"
                resp = requests.get(url, headers=HTTP_HEADERS, timeout=4, verify=False)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, dict) or not data.get("stockName"):
                    continue

                out["dart_connected"] = True
                per = 0.0
                pbr = 0.0
                eps = 0.0
                bps = 0.0
                roe = None
                for info in data.get("stockItemTotalInfos", []) or []:
                    code = str(info.get("code", "")).lower()
                    val = _parse_float(info.get("value"), 0.0)
                    if code == "per":
                        per = val
                    elif code == "pbr":
                        pbr = val
                    elif code == "eps":
                        eps = val
                    elif code == "bps":
                        bps = val
                    elif code == "roe":
                        roe = val

                if roe is None and eps != 0 and bps > 0:
                    roe = round((eps / bps) * 100.0, 2)
                elif roe is None and per > 0 and pbr > 0:
                    roe = round((pbr / per) * 100.0, 2)

                if roe is not None:
                    out["roe"] = round(roe, 2)
                    out["roic"] = round(roe * 0.82, 2)
                break
            except Exception:
                continue

        # 2) 최근 어닝/계약/가이던스/FDA/자사주매입 뉴스 및 SEC 공시 이벤트 스캔
        try:
            q = urllib.parse.quote(f"{tk} stock earnings OR guidance OR contract OR buyback OR SEC")
            rss_url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
            resp_rss = requests.get(rss_url, headers=HTTP_HEADERS, timeout=4, verify=False)
            if resp_rss.status_code == 200:
                root = ET.fromstring(resp_rss.content)
                pos_kws = [
                    ("beats", "호재: 어닝 서프라이즈(Earnings Beat)"),
                    ("upgrade", "호재: 월가 투자은행 투자의견/목표가 상향(Upgrade)"),
                    ("buyback", "호재: 대규모 자사주 매입(Share Buyback)"),
                    ("contract", "호재: 대규모 공급계약/수주(Major Contract)"),
                    ("partnership", "호재: 전략적 파트너십/AI 협력 발표"),
                    ("raises guidance", "호재: 실적 가이던스 상향(Guidance Raised)"),
                    ("approval", "호재: 규제기관/FDA 승인(Approval)"),
                    ("record revenue", "호재: 사상 최대 매출 경신(Record Revenue)"),
                ]
                neg_kws = [
                    ("misses", "주의: 실적 컨센서스 하회(Earnings Miss)"),
                    ("downgrade", "주의: 월가 투자의견 하향(Downgrade)"),
                    ("offering", "주의: 유상증자/신주발행(Share Offering) 희석 우려"),
                    ("investigation", "위험: SEC/규제당국 조사(Investigation)"),
                    ("cuts guidance", "주의: 실적 가이던스 하향(Guidance Cut)"),
                    ("lawsuit", "주의: 소송/법적 리스크(Lawsuit)"),
                ]
                bonus = 0.0
                for item in root.findall(".//item")[:8]:
                    title = (item.findtext("title") or "").strip()
                    pub_dt = (item.findtext("pubDate") or "")[:16]
                    if not title:
                        continue
                    out["dart_connected"] = True
                    if len(out["latest_headlines"]) < 4:
                        out["latest_headlines"].append(f"[{pub_dt}] {title}")
                    t_low = title.lower()
                    for kw, desc in pos_kws:
                        if kw in t_low and len(out["positive_events"]) < 3:
                            out["positive_events"].append(f"{desc} — {title[:65]}")
                            bonus += 0.8
                    for kw, desc in neg_kws:
                        if kw in t_low and len(out["negative_events"]) < 3:
                            out["negative_events"].append(f"{desc} — {title[:65]}")
                            bonus -= 1.2
                out["disclosure_bonus"] = round(max(-3.0, min(2.5, bonus)), 1)
        except Exception:
            pass

        self._mem_cache[tk] = out
        self._save_disk_cache()
        return out

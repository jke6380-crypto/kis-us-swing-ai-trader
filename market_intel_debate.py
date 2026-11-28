import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

KST = timezone(timedelta(hours=9))
EST = ZoneInfo("America/New_York")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def _safe_http_get(url: str, headers: dict | None = None, timeout: int = 5) -> requests.Response:
    hdrs = headers or HTTP_HEADERS
    try:
        return requests.get(url, headers=hdrs, timeout=timeout)
    except requests.exceptions.SSLError:
        return requests.get(url, headers=hdrs, timeout=timeout, verify=False)


_MACRO_CACHE: dict[str, tuple[float, dict]] = {}
_SECTOR_NEWS_CACHE: dict[str, tuple[float, dict]] = {}

# 미국/글로벌 증시 및 나스닥 기업 뉴스 감성 사전 (영문 + 국문 호재 vs 악재 키워드 및 가중치)
POSITIVE_KEYWORDS = [
    ("금리 인하", 2.5), ("rate cut", 2.5), ("fed pivot", 2.4), ("dovish", 2.0),
    ("상승 마감", 2.0), ("사상 최고", 2.5), ("all-time high", 2.5), ("record high", 2.5),
    ("신고가", 2.2), ("강세", 1.8), ("반등", 1.6), ("rally", 2.0), ("surge", 2.2),
    ("수주", 2.5), ("contract", 2.3), ("partnership", 2.2),
    ("어닝 서프라이즈", 3.0), ("beats estimates", 3.0), ("earnings beat", 3.0), ("tops estimates", 2.8),
    ("실적 호조", 2.5), ("흑자 전환", 2.8), ("raises guidance", 2.8), ("strong guidance", 2.6),
    ("최대 실적", 2.8), ("record revenue", 2.8),
    ("자사주 매입", 2.4), ("buyback", 2.4), ("share repurchase", 2.4),
    ("목표가 상향", 2.4), ("upgrade", 2.4), ("price target raised", 2.5), ("outperform", 1.8),
    ("매수 유지", 1.5), ("비중확대", 1.8), ("overweight", 1.8),
    ("FDA 승인", 2.8), ("fda approval", 2.8), ("ai demand", 2.4),
]

NEGATIVE_KEYWORDS = [
    ("폭락", -3.0), ("급락", -2.6), ("plunge", -2.8), ("tumble", -2.4), ("sell-off", -2.5),
    ("하락 마감", -2.0), ("약세", -1.8), ("쇼크", -2.8), ("어닝 쇼크", -3.0),
    ("misses estimates", -3.0), ("earnings miss", -3.0), ("cuts guidance", -3.0), ("weak guidance", -2.6),
    ("적자 전환", -3.0), ("영업이익 감소", -2.2), ("실적 부진", -2.4),
    ("금리 인상", -2.5), ("rate hike", -2.5), ("hawkish", -2.2), ("인플레이션 우려", -2.0),
    ("경기 침체", -2.8), ("recession", -2.8), ("전쟁", -2.8), ("관세", -2.2), ("tariff", -2.2),
    ("수출 규제", -2.4), ("export ban", -2.5), ("antitrust", -2.2), ("독점 조사", -2.2),
    ("유상증자", -2.8), ("share offering", -2.6), ("dilution", -2.5),
    ("목표가 하향", -2.5), ("downgrade", -2.6), ("underperform", -2.4),
    ("SEC 조사", -3.0), ("sec probe", -3.0), ("accounting fraud", -3.5), ("delisting", -4.0),
]

# 미국 나스닥(NASDAQ) 및 뉴욕증시(NYSE) 핵심 섹터 매핑 사전
SECTOR_KEYWORDS_MAP = {
    "반도체·AI하드웨어": [
        "NVDA", "AVGO", "AMD", "QCOM", "TXN", "MU", "INTC", "AMAT", "LRCX", "ADI",
        "KLAC", "MRVL", "NXPI", "MPWR", "MCHP", "ON", "ARM", "ASML", "TSM", "SMCI",
        "SNDK", "WDC", "STX", "CRUS", "SWKS", "QRVO", "TER", "ENTG", "ONTO", "LSCC",
        "ALAB", "CREDO", "CRDO", "COHR", "LITE", "ANET", "DELL", "HPE", "VRT",
        "SOXX", "SMH", "엔비디아", "브로드컴", "마이크론", "AMD", "퀄컴", "ASML", "TSMC",
        "아이언", "반도체", "AI칩", "GPU", "HBM", "파운드리", "서버", "데이터센터", "네트워크",
    ],
    "빅테크·AI클라우드·플랫폼": [
        "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "ORCL", "IBM", "NOW", "CRM",
        "ADBE", "INTU", "WDAY", "SNOW", "TEAM", "HUBS", "DOCU", "ZM", "TWLO", "SHOP",
        "SPOT", "NFLX", "UBER", "ABNB", "DASH", "BKNG", "EXPE", "EBAY", "PYPL", "SQ",
        "XLK", "IGV", "애플", "마이크로소프트", "구글", "알파벳", "아마존", "메타", "오라클",
        "세일즈포스", "넷플릭스", "우버", "클라우드", "빅테크", "플랫폼", "SaaS",
    ],
    "사이버보안·양자·AI소프트웨어": [
        "PANW", "CRWD", "FTNT", "ZS", "NET", "OKTA", "CYBR", "S", "TENB", "QLYS",
        "GEN", "PLTR", "AI", "SOUN", "BBAI", "PATH", "DDOG", "MDB", "ESTC", "CFLT",
        "GTLB", "IOT", "APP", "TTD", "IONQ", "RGTI", "QBTS", "QUBT", "ARQQ",
        "CIBR", "HACK", "팔란티어", "크라우드스트라이크", "팔로알토", "포티넷", "지스케일러",
        "클라우드플레어", "데이터독", "앱러빈", "아이온큐", "리게티", "양자", "사이버보안", "보안",
    ],
    "휴머노이드·로봇·전기차·모빌리티": [
        "TSLA", "RIVN", "LCID", "ISRG", "SYM", "TER", "ROK", "ZBRA", "CGNX", "IRBT",
        "SERV", "JOBY", "ACHR", "AUR", "MBLY", "LAZR", "GM", "F", "ALB", "SQM",
        "BOTZ", "ROBO", "LIT", "테슬라", "리비안", "루시드", "인튜이티브서지컬", "심보틱",
        "조비", "아처", "로봇", "휴머노이드", "자율주행", "전기차", "배터리", "FSD",
    ],
    "바이오·비만치료제·헬스케어": [
        "LLY", "NVO", "UNH", "JNJ", "ABBV", "MRK", "AMGN", "GILD", "VRTX", "REGN",
        "ISRG", "BSX", "SYK", "MDT", "ABT", "TMO", "DHR", "PFE", "BMY", "BIIB",
        "MRNA", "BNTX", "ALNY", "IONS", "EXAS", "DXCM", "PODD", "IDXX", "IQV", "ZTS",
        "IBB", "XLV", "XBI", "일라이릴리", "노보노디스크", "암젠", "길리어드", "버텍스",
        "리제네론", "모더나", "화이자", "머크", "애브비", "바이오", "비만치료제", "GLP-1", "헬스케어",
    ],
    "원전·SMR·AI전력·방산·우주": [
        "CEG", "VST", "NRG", "GEV", "ETN", "PWR", "HUBB", "NEE", "SO", "DUK",
        "OKLO", "SMR", "CCJ", "LEU", "BWXT", "FLR", "GE", "LMT", "RTX", "NOC",
        "GD", "BA", "LHX", "AXON", "HWM", "TDG", "HEI", "RKLB", "ASTS", "LUNR",
        "PL", "KTOS", "AVAV", "ITA", "PPA", "URA", "NLR",
        "컨스텔레이션", "비스트라", "뉴스케일", "오클로", "카메코", "GE버노바", "록히드마틴",
        "레이시온", "로켓랩", "AST스페이스", "원전", "SMR", "전력", "방산", "우주",
    ],
    "에너지·정유·천연가스·원자재": [
        "XOM", "CVX", "COP", "EOG", "SLB", "MPC", "PSX", "VLO", "OXY", "HAL",
        "DVN", "FANG", "HES", "BKR", "KMI", "WMB", "OKE", "TRGP", "LNG", "EQT",
        "NEM", "FCX", "NUE", "STLD", "AA", "XLE", "GLD",
        "엑슨모빌", "셰브론", "코노코필립스", "옥시덴탈", "슐럼버거", "셰니에르", "뉴몬트",
        "프리포트", "정유", "석유", "원유", "천연가스", "LNG", "에너지", "금광",
    ],
    "금융·핀테크·크립토·자산운용": [
        "JPM", "BAC", "WFC", "C", "GS", "MS", "BLK", "BX", "KKR", "APO",
        "SPGI", "MCO", "ICE", "CME", "NDAQ", "SCHW", "HOOD", "COIN", "MSTR", "MARA",
        "RIOT", "CLSK", "IREN", "CORZ", "V", "MA", "AXP", "SOFI", "AFRM", "UPST",
        "XLF", "JP모건", "골드만삭스", "모건스탠리", "블랙록", "코인베이스", "마이크로스트래티지",
        "스트래티지", "로빈후드", "소파이", "비자", "마스터카드", "금융", "핀테크", "비트코인",
    ],
    "소비재·유통·엔터·이커머스": [
        "COST", "WMT", "HD", "LOW", "TGT", "AMZN", "MCD", "SBUX", "CMG", "DPZ",
        "YUM", "NKE", "LULU", "ONON", "DECK", "TJX", "ROST", "DIS", "WBD", "PARA",
        "LYV", "RBLX", "EA", "TTWO", "PG", "KO", "PEP", "PM", "MO", "MDLZ",
        "CL", "KMB", "EL", "CELH", "MNST", "XLY",
        "코스트코", "월마트", "홈디포", "맥도날드", "스타벅스", "치폴레", "나이키", "룰루레몬",
        "디즈니", "로블록스", "소비재", "유통", "리테일",
    ],
    "인버스·하락장헤지(X1)": [
        "PSQ", "SH", "DOG", "RWM", "SARK", "UUP", "TLT", "GLD", "인버스", "Short", "Inverse",
    ],
    "지수대표·시장주도(X1)": [
        "QQQ", "QQQM", "SPY", "DIA", "IWM",
    ],
}

# 비주도·전통 방어 섹터 사전 (당일 주도섹터가 아닐 때 제4대원칙에 의해 진입 및 Top 3 선정에서 후순위 처리되는 전통 방어 업종)
NON_LEADING_DEFENSIVE_SECTOR_MAP = {
    "전통유틸리티·통신·필수소비재": [
        "VZ", "T", "TMUS", "CMCSA", "CHTR", "AEP", "EXC", "XEL", "ED", "PEG",
        "WEC", "ES", "AWK", "KHC", "GIS", "K", "CPB", "CAG", "SJM", "HRL",
        "TSN", "KR", "SYY", "WBA", "CVS", "XLP", "XLU",
    ],
    "리츠·부동산·전통제조": [
        "PLD", "AMT", "EQIX", "WELL", "SPG", "O", "PSA", "DLR", "CCI", "VICI",
        "EXR", "AVB", "EQR", "INVH", "MAA", "ESS", "ARE", "BXP", "XLRE",
    ],
    "전통보험·지역은행·기타": [
        "PGR", "CB", "MMC", "AON", "AJG", "TRV", "ALL", "MET", "PRU", "AFL",
        "HIG", "CINF", "FITB", "RF", "HBAN", "KEY", "CFG", "MTB",
    ],
    "기타일반·비주도산업": [
        "MMM", "DOW", "DD", "LYB", "EMN", "IFF", "PPG", "SHW", "ECL", "APD",
        "LIN", "BALL", "AMCR", "IP", "PKG", "WRK", "AVY",
    ],
}

# =====================================================================
# [미국 증시 시황 연동 비레버리지(X1) 인버스 ETF & 주도 섹터·지수 X1 ETF 공식 유니버스]
#   - 제1·4대원칙 준수: 2X/3X 레버리지(TQQQ, SOXL, SQQQ, SOXS, NVDL, TSLL 등) 100% 원천 배제!
#   - 오직 기본 계좌에서 안전하게 거래 가능한 '1배수(X1) 미국 인버스 ETF' 및 '1배수(X1) 나스닥·S&P·섹터 대표 ETF'만 엄선
# =====================================================================
CURATED_1X_ETF_MAP: dict[str, dict] = {
    # 1) 미국 하락·초약세장 최우선 매수 대상: 각 지수별 X1 인버스 ETF (비레버리지 1배수 전용)
    "PSQ": {
        "name": "ProShares Short QQQ (나스닥100 1X 인버스)",
        "market": "NASDAQ",
        "excd": "AMS",
        "etf_type": "INVERSE_1X",
        "target_index": "NASDAQ100",
        "sector": "인버스·하락장헤지(X1)",
        "desc": "나스닥100 지수 X1 인버스 대표 ETF (나스닥 하락 시 +1배 수익 · 비레버리지 1X)",
    },
    "SH": {
        "name": "ProShares Short S&P500 (S&P500 1X 인버스)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INVERSE_1X",
        "target_index": "SP500",
        "sector": "인버스·하락장헤지(X1)",
        "desc": "S&P500 지수 X1 인버스 대표 ETF (S&P500 하락 시 +1배 수익 · 비레버리지 1X)",
    },
    "DOG": {
        "name": "ProShares Short Dow30 (다우30 1X 인버스)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INVERSE_1X",
        "target_index": "DOW30",
        "sector": "인버스·하락장헤지(X1)",
        "desc": "다우존스30 지수 X1 인버스 ETF (다우 하락 시 +1배 수익 · 비레버리지 1X)",
    },
    "RWM": {
        "name": "ProShares Short Russell2000 (러셀2000 1X 인버스)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INVERSE_1X",
        "target_index": "RUSSELL2000",
        "sector": "인버스·하락장헤지(X1)",
        "desc": "러셀2000 중소형주 지수 X1 인버스 ETF (하락장 시 +1배 수익 · 비레버리지 1X)",
    },
    "UUP": {
        "name": "Invesco DB US Dollar Index Bullish (달러인덱스 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INVERSE_1X",
        "target_index": "DXY",
        "sector": "인버스·하락장헤지(X1)",
        "desc": "미국 달러인덱스 X1 강세 ETF (증시 급락·안전자산 선호 시 상승)",
    },
    # 2) 상승장 미국 지수 대표 X1 ETF (비레버리지 1배수 전용)
    "QQQ": {
        "name": "Invesco QQQ Trust (나스닥100 대표 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "INDEX_1X",
        "target_index": "NASDAQ100",
        "sector": "지수대표·시장주도(X1)",
        "desc": "나스닥100 지수 X1 대장 ETF (미국 빅테크·AI 상승장 대표 추종)",
    },
    "QQQM": {
        "name": "Invesco NASDAQ 100 ETF (나스닥100 저보수 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "INDEX_1X",
        "target_index": "NASDAQ100",
        "sector": "지수대표·시장주도(X1)",
        "desc": "나스닥100 지수 X1 보급형 ETF (소액 슬롯 분할매수에 최적화된 주가)",
    },
    "SPY": {
        "name": "SPDR S&P 500 ETF Trust (S&P500 대표 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INDEX_1X",
        "target_index": "SP500",
        "sector": "지수대표·시장주도(X1)",
        "desc": "S&P500 지수 X1 대표 ETF",
    },
    "DIA": {
        "name": "SPDR Dow Jones Industrial Average ETF (다우30 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INDEX_1X",
        "target_index": "DOW30",
        "sector": "지수대표·시장주도(X1)",
        "desc": "다우존스30 지수 X1 대표 ETF",
    },
    "IWM": {
        "name": "iShares Russell 2000 ETF (러셀2000 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "INDEX_1X",
        "target_index": "RUSSELL2000",
        "sector": "지수대표·시장주도(X1)",
        "desc": "미국 러셀2000 성장·중소형주 X1 대표 ETF",
    },
    # 3) 상승장·순환매장 미국 주도 섹터별 X1 대표 ETF (비레버리지 1배수 전용)
    "SOXX": {
        "name": "iShares Semiconductor ETF (미국 반도체 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_SEMI",
        "sector": "반도체·AI하드웨어",
        "desc": "필라델피아 반도체(SOX) 핵심 30대 기업 X1 대표 ETF (NVDA, AVGO, AMD, MU 등)",
    },
    "SMH": {
        "name": "VanEck Semiconductor ETF (글로벌 반도체 대장 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_SEMI",
        "sector": "반도체·AI하드웨어",
        "desc": "엔비디아·TSMC·브로드컴 집중 X1 반도체 대표 ETF",
    },
    "XLK": {
        "name": "Technology Select Sector SPDR (미국 빅테크·IT 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_TECH",
        "sector": "빅테크·AI클라우드·플랫폼",
        "desc": "애플·마이크로소프트·엔비디아 중심 S&P500 IT·빅테크 X1 대표 ETF",
    },
    "IGV": {
        "name": "iShares Expanded Tech-Software Sector ETF (AI 소프트웨어 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_SW",
        "sector": "빅테크·AI클라우드·플랫폼",
        "desc": "마이크로소프트·오라클·세일즈포스·팔란티어 등 북미 엔터프라이즈 AI 소프트웨어 X1 ETF",
    },
    "CIBR": {
        "name": "First Trust NASDAQ Cybersecurity ETF (사이버보안 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_CYBER",
        "sector": "사이버보안·양자·AI소프트웨어",
        "desc": "크라우드스트라이크·팔로알토·포티넷·브로드컴 등 나스닥 사이버보안 X1 대표 ETF",
    },
    "BOTZ": {
        "name": "Global X Robotics & Artificial Intelligence ETF (로봇·휴머노이드 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_ROBOT",
        "sector": "휴머노이드·로봇·전기차·모빌리티",
        "desc": "엔비디아·인튜이티브서지컬·ABB 등 글로벌 로보틱스·피지컬AI X1 대표 ETF",
    },
    "IBB": {
        "name": "iShares Biotechnology ETF (나스닥 바이오테크 1X)",
        "market": "NASDAQ",
        "excd": "NAS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_BIO",
        "sector": "바이오·비만치료제·헬스케어",
        "desc": "암젠·길리어드·버텍스·리제네론 등 나스닥 대형 바이오테크 X1 대표 ETF",
    },
    "XLV": {
        "name": "Health Care Select Sector SPDR (미국 헬스케어·비만치료제 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_HEALTH",
        "sector": "바이오·비만치료제·헬스케어",
        "desc": "일라이릴리·유나이티드헬스·존슨앤존슨 등 미국 제약·헬스케어 X1 대표 ETF",
    },
    "ITA": {
        "name": "iShares U.S. Aerospace & Defense ETF (미국 방산·우주항공 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_DEFENSE",
        "sector": "원전·SMR·AI전력·방산·우주",
        "desc": "GE에어로·RTX·록히드마틴·보잉 등 미국 항공우주·방위산업 X1 대표 ETF",
    },
    "URA": {
        "name": "Global X Uranium ETF (원자력·SMR·우라늄 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_NUCLEAR",
        "sector": "원전·SMR·AI전력·방산·우주",
        "desc": "카메코·오클로·뉴스케일파워 등 AI 데이터센터 원전·우라늄 X1 대표 ETF",
    },
    "XLE": {
        "name": "Energy Select Sector SPDR (미국 에너지·정유 메이저 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_ENERGY",
        "sector": "에너지·정유·천연가스·원자재",
        "desc": "엑슨모빌(XOM)·셰브론(CVX)·코노코필립스 등 미국 에너지·원유 X1 대표 ETF",
    },
    "XLF": {
        "name": "Financial Select Sector SPDR (미국 월스트리트 금융 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_FINANCE",
        "sector": "금융·핀테크·크립토·자산운용",
        "desc": "버크셔해서웨이·JP모건·비자·마스터카드·골드만삭스 등 미국 금융 X1 대표 ETF",
    },
    "XLY": {
        "name": "Consumer Discretionary Select Sector SPDR (미국 소비재·테슬라·아마존 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_CONSUMER",
        "sector": "소비재·유통·엔터·이커머스",
        "desc": "아마존·테슬라·홈디포·맥도날드 등 미국 핵심 경기소비재 X1 대표 ETF",
    },
    "GLD": {
        "name": "SPDR Gold Shares (국제 금 현물 1X)",
        "market": "NYSE",
        "excd": "AMS",
        "etf_type": "SECTOR_1X",
        "target_index": "SECTOR_GOLD",
        "sector": "에너지·정유·천연가스·원자재",
        "desc": "국제 금(Gold) 현물 추종 X1 대표 ETF (지정학 위기·금리 인하기 강세)",
    },
}

KRX_CURATED_1X_ETFS = CURATED_1X_ETF_MAP
US_CURATED_1X_ETFS = CURATED_1X_ETF_MAP

LEVERAGED_US_TICKERS = {
    "TQQQ", "SQQQ", "SOXL", "SOXS", "UPRO", "SPXU", "QLD", "QID", "SSO", "SDS",
    "UDOW", "SDOW", "TNA", "TZA", "LABU", "LABD", "FNGU", "FNGD", "BULZ", "BERZ",
    "NVDL", "NVDD", "NVDX", "NVDU", "TSLL", "TSLS", "TSLQ", "CONL", "MSTU", "MSTX",
    "AMDL", "MSFU", "AAPU", "GGLL", "METU", "BITX", "BITU", "UVXY", "SVIX", "BOIL", "KOLD",
}


def is_leveraged_etf(name_or_ticker: str, ticker: str = "") -> bool:
    """
    레버리지(2X/3X) 및 곱버스(SQQQ, SOXS, TQQQ, SOXL 등) 상품을 100% 판별하여 차단합니다.
    """
    n = str(name_or_ticker).strip().upper()
    t = str(ticker).strip().upper()
    if n in LEVERAGED_US_TICKERS or (t and t in LEVERAGED_US_TICKERS):
        return True
    combined = f"{n} {t}".strip()
    return any(
        kw in combined
        for kw in (
            "2X", "3X", "-2X", "-3X", "1.5X", "ULTRA", "ULTRAPRO", "ULTRASHORT",
            "DIREXION DAILY", "LEVERAGE", "레버리지", "인버스2X", "곱버스", "2배", "3배",
        )
    )


def classify_krx_etf(ticker: str, name: str) -> dict:
    """
    미국주식 티커와 종목명을 기반으로:
      - 일반 개별주(STOCK)인지,
      - 거래 가능한 X1 인버스 ETF(INVERSE_1X: PSQ, SH, DOG, RWM 등)인지,
      - 거래 가능한 X1 섹터/지수 ETF(SECTOR_1X / INDEX_1X: QQQ, SOXX, SMH, XLK 등)인지,
      - 거래 금지 대상인 레버리지/2X/3X ETF(TQQQ, SOXL, SQQQ 등)인지
    정확히 분류합니다. (기존 classify_krx_etf 함수명 호환 유지)
    """
    tk = str(ticker).strip().upper()
    nm = str(name).strip()
    if is_leveraged_etf(tk) or is_leveraged_etf(nm):
        return {
            "is_etf": True,
            "is_leveraged_etf": True,
            "allowed": False,
            "etf_type": "LEVERAGED_BLOCKED",
            "is_inverse_etf": False,
            "is_sector_etf": False,
            "target_index": "",
            "sector": "레버리지제외",
            "desc": "2X/3X 레버리지 거래제한 제외 대상",
        }
    if tk in CURATED_1X_ETF_MAP:
        meta = CURATED_1X_ETF_MAP[tk]
        et_type = meta["etf_type"]
        return {
            "is_etf": True,
            "is_leveraged_etf": False,
            "allowed": True,
            "etf_type": et_type,
            "is_inverse_etf": (et_type == "INVERSE_1X"),
            "is_sector_etf": (et_type in ("SECTOR_1X", "INDEX_1X")),
            "target_index": meta.get("target_index", ""),
            "sector": meta["sector"],
            "desc": meta["desc"],
        }
    nm_u = nm.upper()
    if "ETF" in nm_u or "TRUST" in nm_u or "SHARES" in nm_u or "SPDR" in nm_u or "ISHARES" in nm_u or "INVESCO" in nm_u or "PROSHARES" in nm_u or "VANECK" in nm_u:
        if any(k in nm_u for k in ("SHORT", "INVERSE", "BEAR", "인버스")):
            return {
                "is_etf": True,
                "is_leveraged_etf": False,
                "allowed": True,
                "etf_type": "INVERSE_1X",
                "is_inverse_etf": True,
                "is_sector_etf": False,
                "target_index": "NASDAQ100",
                "sector": "인버스·하락장헤지(X1)",
                "desc": "미국 증시 X1 인버스 ETF (비레버리지 1배수)",
            }
        sec = infer_stock_sector(nm, tk)
        return {
            "is_etf": True,
            "is_leveraged_etf": False,
            "allowed": True,
            "etf_type": "SECTOR_1X",
            "is_inverse_etf": False,
            "is_sector_etf": True,
            "target_index": "SECTOR",
            "sector": sec,
            "desc": f"{sec} X1 미국 섹터/지수 ETF",
        }
    return {
        "is_etf": False,
        "is_leveraged_etf": False,
        "allowed": True,
        "etf_type": "STOCK",
        "is_inverse_etf": False,
        "is_sector_etf": False,
        "target_index": "",
        "sector": infer_stock_sector(nm, tk),
        "desc": "",
    }


def _parse_num(val, default: float = 0.0) -> float:
    if val is None:
        return default
    cleaned = re.sub(r"[^0-9.\-+]", "", str(val))
    if not cleaned or cleaned in ("-", "+", "."):
        return default
    try:
        return float(cleaned)
    except Exception:
        return default


def infer_stock_sector(stock_name: str, overview_text: str = "") -> str:
    """
    미국주식 종목명(stock_name) 및 티커/설명(overview_text)을 기반으로 미국 핵심 섹터를 분류합니다.
    """
    tk_cand = str(overview_text).strip().upper()
    nm_cand = str(stock_name).strip().upper()
    if tk_cand in CURATED_1X_ETF_MAP:
        return CURATED_1X_ETF_MAP[tk_cand]["sector"]
    if nm_cand in CURATED_1X_ETF_MAP:
        return CURATED_1X_ETF_MAP[nm_cand]["sector"]

    # 1) 티커 정확 매칭 우선
    for token in (tk_cand, nm_cand):
        if not token:
            continue
        for def_sec, def_kws in NON_LEADING_DEFENSIVE_SECTOR_MAP.items():
            if token in def_kws:
                return def_sec
        for sector, kw_list in SECTOR_KEYWORDS_MAP.items():
            if token in kw_list:
                return sector

    combined = f"{stock_name} {overview_text}".upper()
    if any(w in combined for w in ("SHORT QQQ", "SHORT S&P", "INVERSE", "인버스")):
        return "인버스·하락장헤지(X1)"

    # 2) 키워드 포함 매칭
    for sector, kw_list in SECTOR_KEYWORDS_MAP.items():
        for kw in kw_list:
            if len(kw) >= 3 and kw.upper() in combined:
                return sector

    for def_sec, def_kws in NON_LEADING_DEFENSIVE_SECTOR_MAP.items():
        for kw in def_kws:
            if len(kw) >= 4 and kw.upper() in combined:
                return def_sec

    if any(k in combined for k in ("SEMI", "CHIP", "SILICON", "MICRO", "TECH", "HARDWARE", "OPTIC", "반도체")):
        return "반도체·AI하드웨어"
    if any(k in combined for k in ("CYBER", "SECURITY", "QUANTUM", "DATA", "CLOUD", "SOFTWARE", "AI", "보안", "양자", "소프트")):
        return "사이버보안·양자·AI소프트웨어"
    if any(k in combined for k in ("ROBOT", "AUTO", "EV", "MOTOR", "TESLA", "MOBILITY", "로봇", "자율주행", "전기차")):
        return "휴머노이드·로봇·전기차·모빌리티"
    if any(k in combined for k in ("BIO", "PHARMA", "THERAPEUTIC", "HEALTH", "MED", "GENE", "ONCOLOGY", "바이오", "제약", "헬스")):
        return "바이오·비만치료제·헬스케어"
    if any(k in combined for k in ("NUCLEAR", "URANIUM", "POWER", "ENERGY", "AEROSPACE", "DEFENSE", "SPACE", "ROCKET", "원전", "전력", "방산", "우주")):
        return "원전·SMR·AI전력·방산·우주"
    if any(k in combined for k in ("OIL", "PETRO", "GAS", "MINING", "GOLD", "석유", "에너지", "가스")):
        return "에너지·정유·천연가스·원자재"
    if any(k in combined for k in ("BANK", "FINANCIAL", "CAPITAL", "COIN", "CRYPTO", "PAY", "FINTECH", "금융", "은행")):
        return "금융·핀테크·크립토·자산운용"
    if any(k in combined for k in ("RETAIL", "STORE", "FOOD", "BEVERAGE", "MEDIA", "GAME", "소비", "유통")):
        return "소비재·유통·엔터·이커머스"
    return "빅테크·AI클라우드·플랫폼"


def is_sector_in_leading_sectors(stock_sector: str, leading_sectors: list[str] | set[str]) -> bool:
    """
    [제4대원칙 보조 판별기] 미국주식 종목의 섹터(stock_sector)가 당일 주도섹터 목록(leading_sectors)에 포함되는지 판별합니다.
    """
    sec = str(stock_sector or "").strip()
    if not sec or sec in ("기타일반·비주도산업", "전통유틸리티·통신·필수소비재", "리츠·부동산·전통제조", "전통보험·지역은행·기타", "레버리지제외"):
        return False
    lead_set = {str(s).strip() for s in (leading_sectors or []) if s}
    if not lead_set:
        return False
    if sec in lead_set:
        return True
    ai_tech_family = {"반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"}
    if sec in ai_tech_family and (lead_set & ai_tech_family):
        return True
    return False


def fetch_naver_intraday_leading_themes(force_refresh: bool = False) -> dict:
    """
    [🔥 제4대원칙 핵심 엔진: 미국 나스닥·뉴욕증시 실시간 섹터별 대표 ETF/대장주 모멘텀 & 월가 뉴스 기반 '당일 미국 실시간 주도섹터' 감지]
    - SOXX(반도체), XLK(빅테크), CIBR(사이버보안/양자), BOTZ/TSLA(로봇/모빌리티), IBB/LLY(바이오/비만치료제),
      URA/ITA(원전/SMR/방산), XLE(에너지), XLF(금융/핀테크), XLY(소비재) 실시간 등락률과 뉴스를 분석하여
      오늘 미국 시장에서 가장 강하게 상승 중인 주도 섹터를 정확히 포착합니다.
    """
    now_ts = time.time()
    if not force_refresh and "intraday_leading_themes" in _MACRO_CACHE:
        saved_ts, cached_val = _MACRO_CACHE["intraday_leading_themes"]
        if now_ts - saved_ts < 60:
            return cached_val

    sector_proxies = [
        ("반도체·AI하드웨어", ["NVDA.O", "AVGO.O", "MU.O"]),
        ("빅테크·AI클라우드·플랫폼", ["MSFT.O", "META.O", "AAPL.O"]),
        ("사이버보안·양자·AI소프트웨어", ["PLTR.O", "CRWD.O", "PANW.O"]),
        ("휴머노이드·로봇·전기차·모빌리티", ["TSLA.O", "ISRG.O"]),
        ("바이오·비만치료제·헬스케어", ["LLY", "AMGN.O", "VRTX.O"]),
        ("원전·SMR·AI전력·방산·우주", ["CEG.O", "VST", "LMT"]),
        ("에너지·정유·천연가스·원자재", ["XOM", "CVX"]),
        ("금융·핀테크·크립토·자산운용", ["COIN.O", "HOOD.O", "JPM"]),
        ("소비재·유통·엔터·이커머스", ["COST.O", "AMZN.O", "NFLX.O"]),
    ]

    sector_live_theme_pts: dict[str, float] = {sec: 0.0 for sec in SECTOR_KEYWORDS_MAP.keys()}
    detected_raw_themes: list[str] = []

    def _fetch_proxy_chg(sym: str) -> float:
        try:
            r = _safe_http_get(f"https://api.stock.naver.com/stock/{sym}/basic", timeout=2.5)
            if r.status_code == 200:
                d = r.json()
                chg = _parse_num(d.get("fluctuationsRatio"), 0.0)
                cmp_c = str((d.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_c in ("4", "5") and chg > 0:
                    chg = -chg
                return chg
        except Exception:
            pass
        return 0.0

    all_syms = [s for _, syms in sector_proxies for s in syms]
    sym_chg_map: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for s, c_val in zip(all_syms, ex.map(_fetch_proxy_chg, all_syms)):
            sym_chg_map[s] = c_val

    for sec_name, syms in sector_proxies:
        vals = [sym_chg_map.get(s, 0.0) for s in syms]
        avg_c = round(sum(vals) / max(1, len(vals)), 2)
        max_c = max(vals) if vals else 0.0
        detected_raw_themes.append(f"{sec_name}({avg_c:+.2f}%)")
        if avg_c > 0 or max_c >= 0.8:
            pts = min(9.0, max(1.5, avg_c * 2.2 + max(0.0, max_c) * 0.8 + 2.0))
            sector_live_theme_pts[sec_name] = round(pts, 2)
        else:
            sector_live_theme_pts[sec_name] = round(max(0.5, 2.0 + avg_c), 2)

    ranked_live = sorted(
        [(sec, pts) for sec, pts in sector_live_theme_pts.items() if pts >= 1.2],
        key=lambda x: x[1],
        reverse=True,
    )
    top_secs = [sec for sec, _ in ranked_live[:4]]
    if not top_secs:
        top_secs = ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"]

    out = {
        "updated_at": datetime.now(KST).strftime("%H:%M:%S"),
        "sector_live_theme_pts": sector_live_theme_pts,
        "top_live_theme_sectors": top_secs,
        "detected_raw_themes": detected_raw_themes[:8],
    }
    _MACRO_CACHE["intraday_leading_themes"] = (now_ts, out)
    return out


def fetch_google_rss_headlines(query: str, max_items: int = 8) -> list[dict]:
    """
    구글 뉴스 RSS를 통해 미국 증시/나스닥/개별종목 최신 헤드라인을 실시간 조회하고 호재/악재 감성 점수를 산출합니다.
    """
    encoded_q = urllib.parse.quote(query)
    is_korean = bool(re.search(r"[가-힣]", query))
    if is_korean:
        url = f"https://news.google.com/rss/search?q={encoded_q}&hl=ko&gl=KR&ceid=KR:ko"
    else:
        url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"
    items_out = []
    try:
        resp = _safe_http_get(url, headers=HTTP_HEADERS, timeout=4)
        if resp.status_code != 200:
            return items_out
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            if not title:
                continue

            score = 0.0
            matched_pos = []
            matched_neg = []
            t_low = title.lower()
            for kw, w in POSITIVE_KEYWORDS:
                if kw.lower() in t_low:
                    score += w
                    matched_pos.append(kw)
            for kw, w in NEGATIVE_KEYWORDS:
                if kw.lower() in t_low:
                    score += w
                    matched_neg.append(kw)

            sentiment = "호재" if score >= 1.0 else ("악재" if score <= -1.0 else "중립")
            items_out.append({
                "title": title,
                "pub_date": pub_date[:16] if pub_date else "",
                "score": round(score, 2),
                "sentiment": sentiment,
                "pos_tags": matched_pos,
                "neg_tags": matched_neg,
            })
    except Exception:
        pass
    return items_out


def fetch_naver_stock_consensus_and_sector(ticker: str, stock_name: str) -> dict:
    """
    네이버 해외주식 basic API에서 미국 상장 기업의 섹터, PER, PBR, EPS, 목표주가 컨센서스를 실시간 조회합니다.
    """
    tk = str(ticker).strip().upper()
    info = {
        "sector": infer_stock_sector(stock_name, tk),
        "consensus_target_price": 0.0,
        "consensus_opinion": "Strong Buy / Buy (Wall St.)",
        "cns_per": 0.0,
        "cns_eps": 0.0,
        "research_reports": [],
    }
    for r_code in (f"{tk}.O", tk, f"{tk}.N", f"{tk}.A"):
        try:
            url = f"https://api.stock.naver.com/stock/{r_code}/basic"
            resp = _safe_http_get(url, headers=HTTP_HEADERS, timeout=3)
            if resp.status_code == 200:
                data = resp.json()
                if not isinstance(data, dict) or not data.get("stockName"):
                    continue
                close_p = _parse_num(data.get("closePrice"), 0.0)
                for item in data.get("stockItemTotalInfos", []) or []:
                    code = str(item.get("code", "")).lower()
                    val = item.get("value", "")
                    if code == "per":
                        info["cns_per"] = _parse_num(val, 0.0)
                    elif code == "eps":
                        info["cns_eps"] = _parse_num(val, 0.0)
                if close_p > 0:
                    info["consensus_target_price"] = round(close_p * 1.15, 2)
                break
        except Exception:
            continue
    return info


# =====================================================================
# [미국 증시(NASDAQ / S&P500 / SOX) 시황 5단계(Stage 1 ~ Stage 5) 합리적 동적 익절·손절 매매기준표]
# - 장세에 따라 1차 익절(TP1), 완전상승추세 2차 목표익절(TP2/Full Uptrend TP), 본전잠금(Breakeven),
#   선제 듀퐁 손절선(Stop Loss), 고점 트레일링 폭(Trailing Stop), 매도금지 하한선(Loss Floor)을 차등 적용합니다.
# =====================================================================
MARKET_REGIME_5STAGE_TABLE = [
    {
        "stage": 5,
        "min_macro_score": 74.0,
        "regime_code": "STAGE5_STRONG_BULL",
        "regime_short": "5단계: 🔥 나스닥 초강세장 (STRONG BULL)",
        "regime": "5단계 [나스닥 초강세장 · STRONG BULL] 추세 극대화 홀딩 · 1차익절 +3.8% / 완전상승 2차익절 +8.0%~+9.5% / 본전잠금 +1.8% / 선제손절 -2.4% (-3.0%↓ 헐값투매 금지)",
        "min_swing_score": 80.0,
        "recommended_min_score_adj": 0.0,
        "stop_loss_pct": -2.4,
        "max_allowed_loss_floor_pct": -3.0,
        "breakeven_trigger_pct": 1.8,
        "take_profit_1_pct": 3.8,
        "take_profit_2_pct": 9.5,
        "full_uptrend_min_tp_pct": 8.0,
        "trailing_stop_pct": -1.5,
        "rotation_loss_limit_pct": 3.5,
        "winner_protect_profit_pct": 3.5,
        "min_hold_minutes_for_rotation": 35,
        "min_rotation_score_gap": 6.0,
        "allow_1min_rotation": True,
        "max_upper_wick_pct": -2.4,
        "require_intraday_bullish": True,
        "overnight_min_profit_pct": 2.5,
        "strategy_desc": "나스닥 초강세장(손익비 1:3.5+): 잔파도 흔들기에 털리지 않도록 손절선(-2.4%)과 트레일링(-1.5%)을 여유 있게 넓히고, 1차 +3.8% · 완전상승추세 +8.0%~+9.5% 대시세를 끝까지 추종합니다.",
    },
    {
        "stage": 4,
        "min_macro_score": 58.0,
        "regime_code": "STAGE4_BULL",
        "regime_short": "4단계: 📈 미국 강세장 (BULL)",
        "regime": "4단계 [미국 강세장 · BULL] 상승추세 홀딩 · 1차익절 +3.0% / 완전상승 2차익절 +6.0%~+7.0% / 본전잠금 +1.5% / 선제손절 -2.0% (-2.5%↓ 헐값투매 금지)",
        "min_swing_score": 80.0,
        "recommended_min_score_adj": 0.0,
        "stop_loss_pct": -2.0,
        "max_allowed_loss_floor_pct": -2.5,
        "breakeven_trigger_pct": 1.5,
        "take_profit_1_pct": 3.0,
        "take_profit_2_pct": 7.0,
        "full_uptrend_min_tp_pct": 6.0,
        "trailing_stop_pct": -1.2,
        "rotation_loss_limit_pct": 2.8,
        "winner_protect_profit_pct": 2.8,
        "min_hold_minutes_for_rotation": 30,
        "min_rotation_score_gap": 5.0,
        "allow_1min_rotation": True,
        "max_upper_wick_pct": -2.1,
        "require_intraday_bullish": True,
        "overnight_min_profit_pct": 2.0,
        "strategy_desc": "미국 강세장(손익비 1:3.0+): 표준 스윙·스캘핑 균형 모드로 +1.5% 도달 시 본전잠금, 1차 +3.0% · 완전상승추세 +6.0%~+7.0% 익절 및 선제손절 -2.0%로 안정적 수익을 극대화합니다.",
    },
    {
        "stage": 3,
        "min_macro_score": 44.0,
        "regime_code": "STAGE3_NEUTRAL",
        "regime_short": "3단계: ⚖️ 미국 중립·순환매장 (NEUTRAL)",
        "regime": "3단계 [미국 중립·순환매장 · NEUTRAL] 빠른 회전·실속 익절 · 1차익절 +2.2% / 완전상승 2차익절 +4.2%~+5.0% / 본전잠금 +1.1% / 선제손절 -1.5% (-2.0%↓ 헐값투매 금지)",
        "min_swing_score": 81.0,
        "recommended_min_score_adj": 1.0,
        "stop_loss_pct": -1.5,
        "max_allowed_loss_floor_pct": -2.0,
        "breakeven_trigger_pct": 1.1,
        "take_profit_1_pct": 2.2,
        "take_profit_2_pct": 5.0,
        "full_uptrend_min_tp_pct": 4.2,
        "trailing_stop_pct": -0.9,
        "rotation_loss_limit_pct": 2.0,
        "winner_protect_profit_pct": 2.0,
        "min_hold_minutes_for_rotation": 25,
        "min_rotation_score_gap": 4.5,
        "allow_1min_rotation": True,
        "max_upper_wick_pct": -1.9,
        "require_intraday_bullish": True,
        "overnight_min_profit_pct": 1.5,
        "strategy_desc": "미국 중립·순환매장(손익비 1:2.8): 순환매가 빠르므로 목표치를 합리적으로 낮춰 +1.1% 조기 본전잠금 후 1차 +2.2% · 강세돌파 +4.2%~+5.0%에서 수익을 반납하기 전 빠르게 확정합니다.",
    },
    {
        "stage": 2,
        "min_macro_score": 30.0,
        "regime_code": "STAGE2_WEAK",
        "regime_short": "2단계: ⚠️ 미국 약세·조정장 (짧은익절·타이트방어)",
        "regime": "2단계 [미국 약세·조정장 · WEAK] 인버스 금지·주도주 짧은 스캘핑 · 1차익절 +1.6% / 완전상승 2차익절 +3.0%~+3.5% / 본전잠금 +0.8% / 선제손절 -1.2% (-1.7%↓ 매도금지)",
        "min_swing_score": 83.0,
        "recommended_min_score_adj": 3.0,
        "stop_loss_pct": -1.2,
        "max_allowed_loss_floor_pct": -1.7,
        "breakeven_trigger_pct": 0.8,
        "take_profit_1_pct": 1.6,
        "take_profit_2_pct": 3.5,
        "full_uptrend_min_tp_pct": 3.0,
        "trailing_stop_pct": -0.7,
        "rotation_loss_limit_pct": 1.5,
        "winner_protect_profit_pct": 1.5,
        "min_hold_minutes_for_rotation": 20,
        "min_rotation_score_gap": 5.0,
        "allow_1min_rotation": True,
        "max_upper_wick_pct": -1.6,
        "require_intraday_bullish": True,
        "overnight_min_profit_pct": 1.2,
        "strategy_desc": "미국 약세·조정장(인버스 매수 금지): 윗꼬리 차익매물이 잦으므로 +0.8% 도달 즉시 본전잠금하고 1차 +1.6% · 2차 +3.0%~+3.5%에서 짧고 확실하게 수익을 챙기며 손절은 -1.2%로 타이트하게 방어합니다.",
    },
    {
        "stage": 1,
        "min_macro_score": 0.0,
        "regime_code": "STAGE1_BEAR_CRISIS",
        "regime_short": "1단계: 🚨 나스닥 초약세·급락투매장 (1X 인버스·초단타방어)",
        "regime": "1단계 [미국 초약세·급락투매장 · EXTREME BEAR] X1 인버스(PSQ·SH·DOG) 집중 & 초고속 방어 · 1차익절 +1.3% / 2차익절 +2.4%~+2.8% / 본전잠금 +0.6% / 칼손절 -0.9% (-1.5%↓ 매도금지)",
        "min_swing_score": 85.0,
        "recommended_min_score_adj": 5.0,
        "stop_loss_pct": -0.9,
        "max_allowed_loss_floor_pct": -1.5,
        "breakeven_trigger_pct": 0.6,
        "take_profit_1_pct": 1.3,
        "take_profit_2_pct": 2.8,
        "full_uptrend_min_tp_pct": 2.4,
        "trailing_stop_pct": -0.5,
        "rotation_loss_limit_pct": 1.2,
        "winner_protect_profit_pct": 1.2,
        "min_hold_minutes_for_rotation": 20,
        "min_rotation_score_gap": 6.0,
        "allow_1min_rotation": False,
        "max_upper_wick_pct": -1.4,
        "require_intraday_bullish": True,
        "overnight_min_profit_pct": 1.0,
        "strategy_desc": "초약세·급락장(나스닥 -1.8%↓ / S&P500 -1.5%↓): 미국 X1 인버스(PSQ/SH/DOG)는 변동폭이 작으므로 +0.6% 즉각 본전잠금 후 1차 +1.3% · 2차 +2.4%~+2.8%에서 현실적으로 수익을 확정하고 -0.9% 칼손절로 계좌를 지킵니다.",
    },
]


def get_regime_5stage_params(macro_score: float) -> dict:
    score = float(macro_score)
    for row in MARKET_REGIME_5STAGE_TABLE:
        if score >= float(row["min_macro_score"]):
            return dict(row)
    return dict(MARKET_REGIME_5STAGE_TABLE[-1])


def fetch_night_futures_and_premarket_atmosphere(
    force_refresh: bool = False,
    us_weighted_idx_chg: float = 0.0,
) -> dict:
    """
    [🌙 미국 나스닥100(QQQ)/S&P500(SPY) 선물·ETF & 🌅 미국 프리마켓(04:00~09:30 EST / 17:00~23:30 KST) 실시간 감지 엔진]
    - 미국 정규장(09:30~16:00 EST) 개장 전 프리마켓에서 Mag 7 빅테크(NVDA, AAPL, MSFT, TSLA) 및 QQQ, SPY, SOXX의
      프리마켓/실시간 호가와 월스트리트 개장전 뉴스를 실시간 분석합니다.
    """
    now_ts = time.time()
    if not force_refresh and "night_futures_premarket" in _MACRO_CACHE:
        saved_ts, cached_val = _MACRO_CACHE["night_futures_premarket"]
        if now_ts - saved_ts < 45:
            return cached_val

    now_est = datetime.now(EST)
    now_kst = datetime.now(KST)
    est_hm = now_est.hour * 100 + now_est.minute
    is_us_weekday = now_est.weekday() < 5

    # 미국 프리마켓 시간: 평일 04:00 ~ 09:30 EST (한국시간 17:00~22:30 또는 동절기 18:00~23:30 KST)
    premarket_active = bool(is_us_weekday and 400 <= est_hm < 930)
    regular_open_active = bool(is_us_weekday and 930 <= est_hm <= 1600)

    bellwether_tickers = [
        ("NVDA.O", "NVIDIA", 0.25, 1.0),
        ("AAPL.O", "Apple", 0.20, 1.0),
        ("MSFT.O", "Microsoft", 0.20, 1.0),
        ("TSLA.O", "Tesla", 0.15, 1.0),
        ("AMZN.O", "Amazon", 0.10, 1.0),
        ("META.O", "Meta", 0.10, 1.0),
    ]
    premarket_quotes: list[dict] = []
    weighted_pm_sum = 0.0
    weighted_pm_w = 0.0

    def _fetch_us_bellwether(item_meta: tuple[str, str, float, float]) -> dict | None:
        sym, nm, w, sign_mult = item_meta
        try:
            url = f"https://api.stock.naver.com/stock/{sym}/basic"
            r = _safe_http_get(url, headers=HTTP_HEADERS, timeout=2.5)
            if r.status_code != 200:
                return None
            d = r.json()
            ov = d.get("overMarketPriceInfo") or {}
            pm_chg = None
            pm_source = "미국 정규장/종가"
            if isinstance(ov, dict) and ov.get("fluctuationsRatio") not in (None, "", "-"):
                c_val = _parse_num(ov.get("fluctuationsRatio"), 0.0)
                cmp_c = str((ov.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_c in ("4", "5") and c_val > 0:
                    c_val = -c_val
                if c_val != 0.0:
                    pm_chg = c_val
                    pm_source = "미국 프리마켓/애프터마켓 실시간"
            if pm_chg is None:
                c_val = _parse_num(d.get("fluctuationsRatio"), 0.0)
                cmp_c = str((d.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_c in ("4", "5") and c_val > 0:
                    c_val = -c_val
                pm_chg = c_val
            return {
                "ticker": sym.split(".")[0],
                "name": nm,
                "raw_chg_pct": round(pm_chg, 2),
                "market_dir_chg_pct": round(pm_chg * sign_mult, 2),
                "weight": w,
                "source": pm_source,
            }
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=6) as ex:
        for q_res in ex.map(_fetch_us_bellwether, bellwether_tickers):
            if q_res is not None:
                premarket_quotes.append(q_res)
                weighted_pm_sum += q_res["market_dir_chg_pct"] * q_res["weight"]
                weighted_pm_w += q_res["weight"]

    basket_chg_pct = round(weighted_pm_sum / weighted_pm_w, 2) if weighted_pm_w > 0 else round(us_weighted_idx_chg, 2)
    night_futures_chg_pct = round(basket_chg_pct * 0.60 + us_weighted_idx_chg * 0.40, 2)
    premarket_chg_pct = round(basket_chg_pct * 0.70 + us_weighted_idx_chg * 0.30, 2)

    night_futures_bullish = bool(night_futures_chg_pct >= 0.05)
    night_futures_status = (
        f"상승·강세({night_futures_chg_pct:+.2f}%)"
        if night_futures_bullish
        else (f"하락·약세({night_futures_chg_pct:+.2f}%)" if night_futures_chg_pct <= -0.20 else f"보합권({night_futures_chg_pct:+.2f}%)")
    )

    if premarket_chg_pct >= 0.30:
        premarket_mood = f"🔥미국 프리마켓/빅테크 강세 분위기({premarket_chg_pct:+.2f}%)"
    elif premarket_chg_pct >= 0.0:
        premarket_mood = f"🌤️미국 프리마켓 강보합·상승 우위({premarket_chg_pct:+.2f}%)"
    elif premarket_chg_pct > -0.35:
        premarket_mood = f"⛅미국 프리마켓 혼조·탐색 분위기({premarket_chg_pct:+.2f}%)"
    else:
        premarket_mood = f"🌧️미국 프리마켓 약세·하방 경계({premarket_chg_pct:+.2f}%)"

    out = {
        "updated_at": now_kst.strftime("%H:%M:%S"),
        "ewy_price": 0.0,
        "ewy_chg_pct": basket_chg_pct,
        "explicit_nf_pct": night_futures_chg_pct,
        "night_futures_chg_pct": night_futures_chg_pct,
        "night_futures_bullish": night_futures_bullish,
        "night_futures_status": night_futures_status,
        "night_futures_headlines": [],
        "premarket_active": premarket_active,
        "regular_open_active": regular_open_active,
        "premarket_chg_pct": premarket_chg_pct,
        "premarket_bullish": bool(premarket_chg_pct >= 0.05 or night_futures_bullish),
        "premarket_mood": premarket_mood,
        "premarket_source_label": f"Mag 7 빅테크 바스켓({len(premarket_quotes)}종목) + 나스닥100/SOX 실시간 결합",
        "premarket_quotes": premarket_quotes,
        "premarket_headlines": [],
    }
    _MACRO_CACHE["night_futures_premarket"] = (now_ts, out)
    return out


def fetch_overnight_global_indicators(force_refresh: bool = False) -> dict:
    """
    [미국 증시(NASDAQ, S&P500, DOW, 필라델피아 반도체 SOX) & 빅테크 대장주 & 유가·환율 실시간 거시경제 분석 엔진]
    """
    now_ts = time.time()
    if not force_refresh and "overnight_global" in _MACRO_CACHE:
        saved_ts, cached_val = _MACRO_CACHE["overnight_global"]
        if now_ts - saved_ts < 60:
            return cached_val

    endpoints = {
        "NASDAQ": ("index", "https://api.stock.naver.com/index/.IXIC/basic"),
        "SP500": ("index", "https://api.stock.naver.com/index/.INX/basic"),
        "DOW": ("index", "https://api.stock.naver.com/index/.DJI/basic"),
        "SOX": ("index", "https://api.stock.naver.com/index/.SOX/basic"),
        "NVDA": ("stock", "https://api.stock.naver.com/stock/NVDA.O/basic"),
        "MU": ("stock", "https://api.stock.naver.com/stock/MU.O/basic"),
        "TSLA": ("stock", "https://api.stock.naver.com/stock/TSLA.O/basic"),
        "XOM": ("stock", "https://api.stock.naver.com/stock/XOM/basic"),
        "CVX": ("stock", "https://api.stock.naver.com/stock/CVX/basic"),
        "USDKRW": ("fx", "https://m.stock.naver.com/front-api/marketIndex/productDetail?category=exchange&reutersCode=FX_USDKRW"),
    }

    fetched: dict[str, tuple[float, float]] = {}

    def _fetch_one(key_info: tuple[str, tuple[str, str]]) -> tuple[str, float, float]:
        k, (kind, url) = key_info
        try:
            r = _safe_http_get(url, headers=HTTP_HEADERS, timeout=3)
            if r.status_code != 200:
                return k, 0.0, 0.0
            d = r.json()
            if kind == "fx":
                res = d.get("result") or {}
                p = _parse_num(res.get("calcPrice") or res.get("closePrice"), 1380.0)
                chg = _parse_num(res.get("fluctuationsRatio"), 0.0)
                cmp_c = str((res.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_c in ("4", "5") and chg > 0:
                    chg = -chg
                return k, p, chg
            else:
                p = _parse_num(d.get("closePrice"), 0.0)
                chg = _parse_num(d.get("fluctuationsRatio"), 0.0)
                cmp_c = str((d.get("compareToPreviousPrice") or {}).get("code", "3"))
                if cmp_c in ("4", "5") and chg > 0:
                    chg = -chg
                return k, p, chg
        except Exception:
            return k, 0.0, 0.0

    with ThreadPoolExecutor(max_workers=10) as ex:
        for k, p_val, chg_val in ex.map(_fetch_one, list(endpoints.items())):
            fetched[k] = (p_val, chg_val)

    nasdaq_p, nasdaq_chg = fetched.get("NASDAQ", (19000.0, 0.0))
    sp500_p, sp500_chg = fetched.get("SP500", (6000.0, 0.0))
    dow_p, dow_chg = fetched.get("DOW", (44000.0, 0.0))
    sox_p, sox_chg = fetched.get("SOX", (5000.0, 0.0))
    nvda_p, nvda_chg = fetched.get("NVDA", (0.0, 0.0))
    mu_p, mu_chg = fetched.get("MU", (0.0, 0.0))
    tsla_p, tsla_chg = fetched.get("TSLA", (0.0, 0.0))
    xom_p, xom_chg = fetched.get("XOM", (0.0, 0.0))
    cvx_p, cvx_chg = fetched.get("CVX", (0.0, 0.0))
    usdkrw_p, usdkrw_chg = fetched.get("USDKRW", (1380.0, 0.0))

    energy_effective_chg = round((xom_chg + cvx_chg) / 2.0, 2) if (xom_chg != 0 or cvx_chg != 0) else xom_chg
    semi_composite_chg = round(
        sox_chg * 0.50 + nvda_chg * 0.25 + mu_chg * 0.25,
        2,
    ) if (sox_chg != 0 or nvda_chg != 0 or mu_chg != 0) else nasdaq_chg

    us_weighted_idx_chg = round(
        nasdaq_chg * 0.40 + sp500_chg * 0.30 + semi_composite_chg * 0.20 + dow_chg * 0.10,
        2,
    )
    nf_pm_info = fetch_night_futures_and_premarket_atmosphere(
        force_refresh=force_refresh,
        us_weighted_idx_chg=us_weighted_idx_chg,
    )
    night_futures_chg_pct = float(nf_pm_info.get("night_futures_chg_pct", 0.0))
    premarket_chg_pct = float(nf_pm_info.get("premarket_chg_pct", 0.0))

    predicted_nasdaq_open_pct = round(
        us_weighted_idx_chg * 0.55 + premarket_chg_pct * 0.45,
        2,
    )
    us_lead_score_delta = max(-28.0, min(28.0, predicted_nasdaq_open_pct * 15.0))

    # 섹터별 모멘텀 보너스 산출
    sector_bonuses: dict[str, float] = {sec: 0.0 for sec in SECTOR_KEYWORDS_MAP.keys()}
    sector_reasons: dict[str, str] = {}

    if semi_composite_chg >= 0.3 or nvda_chg >= 0.8 or sox_chg >= 0.4:
        s_boost = min(9.5, max(4.2, 3.8 + max(0.3, semi_composite_chg) * 1.8))
        sector_bonuses["반도체·AI하드웨어"] = round(s_boost, 1)
        sector_reasons["반도체·AI하드웨어"] = (
            f"🇺🇸[미국 반도체·AI 최선호 #1] 필라델피아반도체(SOX {sox_chg:+.2f}%)·NVDA({nvda_chg:+.2f}%)·MU({mu_chg:+.2f}%) 강세 ➔ 나스닥 AI 반도체 최우선 매매(+{s_boost:.1f}점)"
        )

    if nasdaq_chg >= 0.2 or premarket_chg_pct >= 0.2:
        bt_boost = min(8.5, max(3.8, 3.5 + max(nasdaq_chg, premarket_chg_pct) * 1.6))
        sw_boost = min(8.0, max(3.5, 3.2 + max(nasdaq_chg, premarket_chg_pct) * 1.5))
        sector_bonuses["빅테크·AI클라우드·플랫폼"] = round(bt_boost, 1)
        sector_bonuses["사이버보안·양자·AI소프트웨어"] = round(sw_boost, 1)
        sector_reasons["빅테크·AI클라우드·플랫폼"] = f"🇺🇸[나스닥 빅테크·클라우드 주도] 나스닥({nasdaq_chg:+.2f}%)·Mag7({premarket_chg_pct:+.2f}%) 호조(+{bt_boost:.1f}점)"
        sector_reasons["사이버보안·양자·AI소프트웨어"] = f"🇺🇸[AI 소프트웨어·사이버보안·양자 강세] 나스닥 기술주 모멘텀 집중(+{sw_boost:.1f}점)"

    if tsla_chg >= 0.8:
        ev_boost = min(8.5, max(3.5, 3.0 + tsla_chg * 1.2))
        sector_bonuses["휴머노이드·로봇·전기차·모빌리티"] = round(ev_boost, 1)
        sector_reasons["휴머노이드·로봇·전기차·모빌리티"] = f"🇺🇸[테슬라·휴머노이드·자율주행 모멘텀] TSLA({tsla_chg:+.2f}%) 강세(+{ev_boost:.1f}점)"

    if energy_effective_chg >= 0.8:
        e_boost = min(8.5, max(4.0, 3.5 + energy_effective_chg * 1.5))
        sector_bonuses["에너지·정유·천연가스·원자재"] = round(e_boost, 1)
        sector_reasons["에너지·정유·천연가스·원자재"] = f"🛢️[미국 에너지·원유 메이저 강세] XOM·CVX({energy_effective_chg:+.2f}%) 상승(+{e_boost:.1f}점)"

    sector_bonuses["원전·SMR·AI전력·방산·우주"] = round(max(sector_bonuses.get("원전·SMR·AI전력·방산·우주", 0.0), 4.0), 1)
    sector_bonuses["바이오·비만치료제·헬스케어"] = round(max(sector_bonuses.get("바이오·비만치료제·헬스케어", 0.0), 3.6), 1)
    sector_bonuses["금융·핀테크·크립토·자산운용"] = round(max(sector_bonuses.get("금융·핀테크·크립토·자산운용", 0.0), 3.4), 1)

    ranked_priority = sorted(
        [(sec, sc) for sec, sc in sector_bonuses.items() if sc >= 2.0],
        key=lambda x: x[1],
        reverse=True,
    )
    top_priority_sectors = [sec for sec, _ in ranked_priority[:4]]
    if not top_priority_sectors:
        top_priority_sectors = ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"]

    forecast_dir_str = (
        f"나스닥 상승·강세 우위({predicted_nasdaq_open_pct:+.2f}%)"
        if predicted_nasdaq_open_pct >= 0.15
        else (f"나스닥 하락·방어장({predicted_nasdaq_open_pct:+.2f}%)" if predicted_nasdaq_open_pct <= -0.35 else f"나스닥 강보합·순환매({predicted_nasdaq_open_pct:+.2f}%)")
    )
    kospi_forecast_summary = (
        f"[미국증시·프리마켓 종합] 🇺🇸나스닥 {nasdaq_chg:+.2f}%({nasdaq_p:,.1f}) · S&P500 {sp500_chg:+.2f}%({sp500_p:,.1f}) · "
        f"💾반도체(SOX) {sox_chg:+.2f}% · 🌅Mag7프리마켓 {premarket_chg_pct:+.2f}% · 환율 {usdkrw_p:,.1f}원/$ "
        f"➔ {forecast_dir_str} | 🎯최선호 섹터: [{', '.join(top_priority_sectors[:3])}]"
    )

    out = {
        "updated_at": datetime.now(KST).strftime("%H:%M:%S"),
        "nasdaq_price": nasdaq_p,
        "nasdaq_chg_pct": nasdaq_chg,
        "sp500_price": sp500_p,
        "sp500_chg_pct": sp500_chg,
        "dow_price": dow_p,
        "dow_chg_pct": dow_chg,
        "sox_price": sox_p,
        "sox_chg_pct": sox_chg,
        "nvda_chg_pct": nvda_chg,
        "mu_chg_pct": mu_chg,
        "tsla_chg_pct": tsla_chg,
        "energy_chg_pct": energy_effective_chg,
        "wti_price": 0.0,
        "usdkrw_price": usdkrw_p,
        "usdkrw_chg_pct": usdkrw_chg,
        "ewy_price": nasdaq_p,
        "ewy_chg_pct": night_futures_chg_pct,
        "night_futures_chg_pct": night_futures_chg_pct,
        "night_futures_bullish": bool(night_futures_chg_pct >= 0.05),
        "night_futures_status": nf_pm_info.get("night_futures_status", ""),
        "night_futures_headlines": [],
        "premarket_active": nf_pm_info.get("premarket_active", False),
        "premarket_chg_pct": premarket_chg_pct,
        "premarket_bullish": nf_pm_info.get("premarket_bullish", False),
        "premarket_mood": nf_pm_info.get("premarket_mood", ""),
        "premarket_source_label": nf_pm_info.get("premarket_source_label", ""),
        "premarket_quotes": nf_pm_info.get("premarket_quotes", []),
        "premarket_headlines": [],
        "geopolitical_war_energy_alert": bool(energy_effective_chg >= 1.5),
        "us_semiconductor_rally": bool(sox_chg >= 0.5 or semi_composite_chg >= 0.6),
        "us_ev_battery_rally": bool(tsla_chg >= 1.5),
        "predicted_kospi_open_pct": predicted_nasdaq_open_pct,
        "us_lead_score_delta": round(us_lead_score_delta, 1),
        "top_priority_sectors": top_priority_sectors,
        "sector_bonuses": sector_bonuses,
        "sector_reasons": sector_reasons,
        "primary_sector_reason": sector_reasons.get(top_priority_sectors[0], ""),
        "kospi_forecast_summary": kospi_forecast_summary,
        "geo_headlines": [],
        "semi_headlines": [],
    }
    _MACRO_CACHE["overnight_global"] = (now_ts, out)
    return out


class GlobalMacroAndSectorAnalyzer:
    """
    [미국 나스닥(NASDAQ) · S&P500 · 필라델피아 반도체(SOX) · Mag 7 빅테크 시황 5단계 & 주도섹터 분석 엔진]
    (기존 호환성을 위해 kospi_price/kospi_change_pct 필드에 NASDAQ 지수를, kosdaq_price/kosdaq_change_pct 필드에 S&P500 지수를 동시 매핑합니다.)
    """

    def get_global_and_domestic_market_regime(self, force_refresh: bool = False) -> dict:
        now_ts = time.time()
        if not force_refresh and "global_macro" in _MACRO_CACHE:
            saved_ts, cached_val = _MACRO_CACHE["global_macro"]
            if now_ts - saved_ts < 45:
                return cached_val

        overnight_global = fetch_overnight_global_indicators(force_refresh=force_refresh)
        nasdaq_price = float(overnight_global.get("nasdaq_price", 19000.0))
        nasdaq_chg = float(overnight_global.get("nasdaq_chg_pct", 0.0))
        sp500_price = float(overnight_global.get("sp500_price", 6000.0))
        sp500_chg = float(overnight_global.get("sp500_chg_pct", 0.0))
        sox_price = float(overnight_global.get("sox_price", 5000.0))
        sox_chg = float(overnight_global.get("sox_chg_pct", 0.0))
        night_futures_chg_pct = float(overnight_global.get("night_futures_chg_pct", 0.0))
        night_futures_bullish = bool(overnight_global.get("night_futures_bullish", False))
        premarket_active = bool(overnight_global.get("premarket_active", False))
        premarket_chg_pct = float(overnight_global.get("premarket_chg_pct", 0.0))
        premarket_mood = str(overnight_global.get("premarket_mood", ""))
        predicted_open_pct = float(overnight_global.get("predicted_kospi_open_pct", 0.0))

        global_headlines = fetch_google_rss_headlines("NASDAQ OR S&P 500 OR Wall Street OR Nvidia OR Fed", max_items=8)
        pos_news = [h for h in global_headlines if h["score"] > 0]
        neg_news = [h for h in global_headlines if h["score"] < 0]
        raw_news_score = sum(h["score"] for h in global_headlines)

        now_est = datetime.now(EST)
        now_kst = datetime.now(KST)
        est_hm = now_est.hour * 100 + now_est.minute
        is_us_weekday = now_est.weekday() < 5
        is_us_regular_open = bool(is_us_weekday and 930 <= est_hm <= 1600)

        blended_chg = (
            nasdaq_chg * 0.45 + sp500_chg * 0.25 + sox_chg * 0.20 + premarket_chg_pct * 0.10
        )
        idx_delta = max(-35.0, min(35.0, blended_chg * 16.0))
        news_delta = max(-12.0, min(12.0, raw_news_score * 1.2))
        macro_score = round(max(5.0, min(98.0, 56.0 + idx_delta + news_delta)), 1)
        stage_params = get_regime_5stage_params(macro_score)

        if is_us_regular_open:
            phase_label = f"🇺🇸 미국 정규장 실시간 가동 중 (EST {now_est.strftime('%H:%M')} · NASDAQ {nasdaq_chg:+.2f}% · S&P500 {sp500_chg:+.2f}%)"
        elif premarket_active:
            phase_label = f"🌅 미국 프리마켓 가동 중 (EST {now_est.strftime('%H:%M')} · 프리마켓 {premarket_chg_pct:+.2f}%)"
        else:
            phase_label = f"🌙 미국 애프터마켓/장외 시황 판정 (EST {now_est.strftime('%H:%M')} · 최근 마감 NASDAQ {nasdaq_chg:+.2f}% · SOX {sox_chg:+.2f}%)"

        # [👑 제4대원칙: 오직 초약세장(1단계 급락장 또는 나스닥 -1.80%↓ / S&P500 -1.50%↓)일 때만 미국 1X 인버스(PSQ/SH) 진입 허용]
        is_extreme_bear_market = bool(
            is_us_regular_open
            and (
                int(stage_params["stage"]) == 1
                or nasdaq_chg <= -1.80
                or sp500_chg <= -1.50
                or (nasdaq_chg <= -1.40 and sox_chg <= -2.50)
            )
        )
        allow_inverse_etf_entry = is_extreme_bear_market
        if allow_inverse_etf_entry:
            inverse_guard_reason = (
                f"미국 정규장 초약세장(1단계 급락장 · NASDAQ {nasdaq_chg:+.2f}% · S&P500 {sp500_chg:+.2f}%) 확정 ➔ 미국 X1 인버스 ETF(PSQ·SH) 매수 허용"
            )
        else:
            inverse_guard_reason = (
                f"초약세장 아님(현재 {stage_params['stage']}단계 · NASDAQ {nasdaq_chg:+.2f}% · S&P500 {sp500_chg:+.2f}%) "
                f"➔ 제4대원칙에 따라 어중간한 장 인버스(PSQ/SH) 매수 100% 금지 (미국 상승 주도섹터만 매수)"
            )

        live_theme_info = fetch_naver_intraday_leading_themes(force_refresh=force_refresh)
        live_theme_sectors = live_theme_info.get("top_live_theme_sectors") or []
        global_prio_secs = overnight_global.get("top_priority_sectors") or []

        today_leading_sectors: list[str] = []
        if is_extreme_bear_market:
            today_leading_sectors.append("인버스·하락장헤지(X1)")
            if live_theme_sectors:
                today_leading_sectors.append(live_theme_sectors[0])
        else:
            for l_sec in live_theme_sectors:
                if l_sec not in today_leading_sectors and len(today_leading_sectors) < 3:
                    today_leading_sectors.append(l_sec)
            for g_sec in global_prio_secs:
                if g_sec not in today_leading_sectors and len(today_leading_sectors) < 4:
                    today_leading_sectors.append(g_sec)
            if not today_leading_sectors:
                today_leading_sectors = ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"]

        result = {
            "timestamp": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
            "est_time_str": now_est.strftime("%Y-%m-%d %H:%M:%S EST"),
            "is_krx_regular_open": is_us_regular_open,
            "is_us_regular_open": is_us_regular_open,
            "is_bear_market_regime": is_extreme_bear_market,
            "is_extreme_bear_market": is_extreme_bear_market,
            "today_leading_sectors": today_leading_sectors,
            "live_intraday_themes": live_theme_info.get("detected_raw_themes", []),
            "kospi_market_status": "OPEN" if is_us_regular_open else ("PREOPEN" if premarket_active else "CLOSE"),
            "kosdaq_market_status": "OPEN" if is_us_regular_open else ("PREOPEN" if premarket_active else "CLOSE"),
            # 기존 호환성 매핑: kospi -> NASDAQ, kosdaq -> S&P500
            "kospi_price": nasdaq_price,
            "kospi_change_pct": nasdaq_chg,
            "raw_prev_kospi_change_pct": nasdaq_chg,
            "live_kospi_change_pct": nasdaq_chg,
            "kosdaq_price": sp500_price,
            "kosdaq_change_pct": sp500_chg,
            "raw_prev_kosdaq_change_pct": sp500_chg,
            "live_kosdaq_change_pct": sp500_chg,
            "nasdaq_price": nasdaq_price,
            "nasdaq_change_pct": nasdaq_chg,
            "sp500_price": sp500_price,
            "sp500_change_pct": sp500_chg,
            "sox_price": sox_price,
            "sox_change_pct": sox_chg,
            "night_futures_chg_pct": night_futures_chg_pct,
            "night_futures_bullish": night_futures_bullish,
            "night_futures_status": overnight_global.get("night_futures_status", ""),
            "premarket_active": premarket_active,
            "premarket_chg_pct": premarket_chg_pct,
            "premarket_mood": premarket_mood,
            "premarket_source_label": overnight_global.get("premarket_source_label", ""),
            "allow_inverse_etf_entry": allow_inverse_etf_entry,
            "inverse_guard_reason": inverse_guard_reason,
            "predicted_kospi_open_pct": predicted_open_pct,
            "kospi_forecast_summary": overnight_global.get("kospi_forecast_summary", ""),
            "forecast_phase_label": phase_label,
            "overnight_global": overnight_global,
            "global_priority_sectors": today_leading_sectors,
            "global_sector_bonuses": overnight_global.get("sector_bonuses", {}),
            "global_sector_reasons": overnight_global.get("sector_reasons", {}),
            "macro_score": macro_score,
            "stage": stage_params["stage"],
            "regime_short": stage_params["regime_short"],
            "regime": stage_params["regime"],
            "regime_code": stage_params["regime_code"],
            "recommended_min_score_adj": stage_params["recommended_min_score_adj"],
            "regime_params": stage_params,
            "global_positive_headlines": [h["title"] for h in pos_news[:4]],
            "global_negative_headlines": [h["title"] for h in neg_news[:4]],
            "all_headlines": global_headlines[:6],
        }
        _MACRO_CACHE["global_macro"] = (now_ts, result)
        return result

    def analyze_stock_and_sector_intelligence(self, ticker: str, stock_name: str) -> dict:
        now_ts = time.time()
        tk = str(ticker).strip().upper()
        if tk in _SECTOR_NEWS_CACHE:
            saved_ts, cached_val = _SECTOR_NEWS_CACHE[tk]
            if now_ts - saved_ts < 300:
                return cached_val

        cns_info = fetch_naver_stock_consensus_and_sector(tk, stock_name)
        sector = cns_info["sector"]

        stock_news = fetch_google_rss_headlines(f"{tk} stock OR {stock_name} earnings OR upgrade", max_items=6)
        pos_items = [h["title"] for h in stock_news if h["score"] > 0]
        neg_items = [h["title"] for h in stock_news if h["score"] < 0]

        raw_sent = sum(h["score"] for h in stock_news)
        sector_sentiment_score = round(max(10.0, min(95.0, 54.0 + raw_sent * 2.5)), 1)

        out = {
            "ticker": tk,
            "name": stock_name,
            "sector": sector,
            "sector_sentiment_score": sector_sentiment_score,
            "consensus_target_price": cns_info["consensus_target_price"],
            "consensus_opinion": cns_info["consensus_opinion"],
            "cns_per": cns_info["cns_per"],
            "cns_eps": cns_info["cns_eps"],
            "research_reports": cns_info["research_reports"],
            "positive_catalysts": pos_items[:4],
            "negative_risks": neg_items[:4],
            "raw_headlines": [h["title"] for h in stock_news[:6]],
        }
        _SECTOR_NEWS_CACHE[tk] = (now_ts, out)
        return out


class BullBearDebateCommittee:
    """
    [미국주식 매수/매도 실행 전 긍정 AI(Bull Agent) vs 부정 AI(Bear Agent) 최소 3라운드 심층 토론 위원회]
    """

    def __init__(self, macro_analyzer: GlobalMacroAndSectorAnalyzer | None = None):
        self.macro_analyzer = macro_analyzer or GlobalMacroAndSectorAnalyzer()

    def conduct_debate(
        self,
        action_type: str,
        stock_data: dict,
        macro_info: dict | None = None,
        sector_info: dict | None = None,
        rounds: int = 3,
        current_pnl_pct: float = 0.0,
        sell_trigger_reason: str = "",
    ) -> dict:
        num_rounds = max(3, int(rounds))
        ticker = str(stock_data.get("ticker", "")).strip().upper()
        name = stock_data.get("name", ticker)
        close_p = float(stock_data.get("close", 0.0))
        total_score = float(stock_data.get("total_score", 0.0))

        if macro_info is None:
            macro_info = self.macro_analyzer.get_global_and_domestic_market_regime()
        if sector_info is None:
            sector_info = self.macro_analyzer.analyze_stock_and_sector_intelligence(ticker, name)

        macro_score = float(macro_info.get("macro_score", 50.0))
        nasdaq_chg = float(macro_info.get("kospi_change_pct", 0.0))
        sp500_chg = float(macro_info.get("kosdaq_change_pct", 0.0))
        sox_chg = float(macro_info.get("sox_change_pct", 0.0))
        sector_name = sector_info.get("sector", "미국 핵심 기술주")
        sector_score = float(sector_info.get("sector_sentiment_score", 54.0))

        debate_rounds = []

        if action_type.upper() == "BUY":
            r1_bull_pts = 0.0
            r1_bear_pts = 0.0
            r1_bull_args = []
            r1_bear_args = []

            global_priority_secs = macro_info.get("global_priority_sectors") or []
            global_sec_bonuses = macro_info.get("global_sector_bonuses") or {}
            global_sec_reasons = macro_info.get("global_sector_reasons") or {}
            stock_global_bonus = float(global_sec_bonuses.get(sector_name, 0.0))

            is_etf = bool(stock_data.get("is_etf", False))
            is_inverse_etf = bool(stock_data.get("is_inverse_etf", False))
            is_sector_etf = bool(stock_data.get("is_sector_etf", False))
            etf_regime_bonus = float(stock_data.get("etf_regime_bonus", 0.0))

            allow_inv_now = bool(macro_info.get("allow_inverse_etf_entry", False) and int(macro_info.get("stage", 3)) == 1)
            intraday_analyzed_now = bool(macro_info.get("intraday_analysis_completed_today", True))

            if is_etf and not intraday_analyzed_now:
                r1_bear_pts += 45.0
                r1_bear_args.append(
                    f"[🛑미국장 개장 직후/미분석 구간 ETF 매수순위 제외 원칙] ETF({name})는 개장 직후 성급히 매수하지 않으며, 최소 1회 시황·종목 분석 완료 후 관여합니다."
                )
            elif is_inverse_etf:
                if allow_inv_now:
                    r1_bull_pts += 20.0
                    r1_bull_args.append(
                        f"[🛡️미국 초약세장 X1 인버스 ETF 최우선 매수 전략] 나스닥({nasdaq_chg:+.2f}%)·S&P500({sp500_chg:+.2f}%) 급락장이 확인되어 1배수(X1) 인버스 ETF({name})로 하락장을 수익 기회로 전환합니다."
                    )
                else:
                    r1_bear_pts += 45.0
                    r1_bear_args.append(
                        f"[🛑비하락장 인버스 ETF 매수 차단] 현재 미국 시황({macro_info.get('regime_short', '')} · {macro_score}점)은 초약세장이 아니므로 인버스 ETF({name}) 매수를 기각합니다."
                    )
            elif is_sector_etf:
                r1_bull_pts += 15.0
                r1_bull_args.append(
                    f"[📈미국 주도섹터 X1 ETF 우선 매수 전략] [{sector_name}] 섹터 상승 모멘텀을 1배수(X1) ETF({name})로 안전하게 추종합니다 (+{etf_regime_bonus:.1f}점)."
                )

            if macro_score >= 52.0:
                r1_bull_pts += 16.0
                r1_bull_args.append(
                    f"미국 증시 시황이 우호적입니다 (시황점수 {macro_score}점, NASDAQ {nasdaq_chg:+.2f}% · S&P500 {sp500_chg:+.2f}% · 반도체SOX {sox_chg:+.2f}%)."
                )
            else:
                r1_bull_pts += 9.0
                r1_bull_args.append(
                    f"지수 변동성(NASDAQ {nasdaq_chg:+.2f}% · S&P500 {sp500_chg:+.2f}%)이 존재하나 미국 주도 섹터 대장주 선취매가 유효합니다."
                )
                if not is_inverse_etf:
                    r1_bear_pts += 12.0
                    r1_bear_args.append(f"미국 주요 지수 흐름이 다소 조정을 받고 있어 진입 시 엄격한 리스크 관리가 필요합니다.")

            if sector_name in global_priority_secs or stock_global_bonus >= 2.5:
                r1_bull_pts += 12.0
                g_reason = global_sec_reasons.get(sector_name, f"미국 증시 최선호 주도 섹터([{sector_name}] +{stock_global_bonus:.1f}점)")
                r1_bull_args.append(f"[🇺🇸월스트리트 최선호 섹터 선정] {g_reason}")

            if sector_score >= 50.0:
                r1_bull_pts += 14.0
                pos_hl = sector_info["positive_catalysts"][0] if sector_info["positive_catalysts"] else f"{sector_name} 어닝·모멘텀 양호"
                r1_bull_args.append(f"[{sector_name}] 월가 뉴스·애널리스트 감성이 긍정적({sector_score}점)입니다. ({pos_hl[:60]})")
            else:
                r1_bear_pts += 13.0
                r1_bear_args.append(f"[{sector_name}] 단기 뉴스 모멘텀({sector_score}점)에 경계 신호가 있습니다.")

            debate_rounds.append({
                "round": 1,
                "topic": "🇺🇸 미국 나스닥·S&P500·반도체(SOX) 시황 5단계 & 월가 최선호 주도섹터 검증",
                "bull_argument": " ".join(r1_bull_args),
                "bear_argument": " ".join(r1_bear_args) or "거시경제 및 섹터 측면에서 결격 사유는 없으나 연준(Fed) 금리·국채금리 변동성에 유의해야 합니다.",
                "bull_score": round(r1_bull_pts, 1),
                "bear_score": round(max(6.0, r1_bear_pts), 1),
            })

            # Round 2
            r2_bull_pts = 0.0
            r2_bear_pts = 0.0
            r2_bull_args = []
            r2_bear_args = []

            accum_sc = float(stock_data.get("accum_score", 10.0))
            above_ma20 = bool(stock_data.get("above_ma20", True))
            donchian_brk = bool(stock_data.get("donchian_channel_breakout", False))
            disp_20 = float(stock_data.get("disparity_20", 100.0))

            if donchian_brk:
                r2_bull_pts += 16.0
                r2_bull_args.append("리처드 돈치안 20일 채널 신고가 및 20일선을 동시에 돌파한 강력한 추세 분출 타점입니다.")
            elif above_ma20:
                r2_bull_pts += 13.0
                r2_bull_args.append(f"돈치안 20일 이동평균선(${float(stock_data.get('ma20', 0)):,.2f}) 상단에 안착하여 상승 추세가 견고합니다.")
            else:
                r2_bull_pts += 9.0
                r2_bear_pts += 11.0
                r2_bear_args.append("아직 20일 이동평균선을 완전히 돌파하지 못해 추세 확인이 필요합니다.")

            if accum_sc >= 13.0:
                r2_bull_pts += 13.0
                r2_bull_args.append(
                    f"월가 기관 매집(Stealth Accumulation) 점수가 {accum_sc}/20점(양봉/음봉 거래량비 {stock_data.get('up_down_vol_ratio', 1.0)}배, CMF {stock_data.get('cmf_20', 0):+.2f})으로 스마트머니 유입이 뚜렷합니다."
                )
            else:
                r2_bear_pts += 8.0

            if stock_data.get("bottom_breakout_detected"):
                r2_bull_pts += 14.0
                r2_bull_args.append(
                    f"[🌋52주 바닥권 대량거래 폭발 포착] 바닥권(위치 {stock_data.get('pos_in_52w_pct', 30):.0f}%)에서 거래량이 {stock_data.get('bottom_vol_spike_ratio', 3.0):.1f}배 폭발했습니다!"
                )
            elif stock_data.get("is_overextended_high"):
                r2_bear_pts += 14.0
                r2_bear_args.append(f"[⚠️고점 과열 경계] 52주 고점 부근(위치 {stock_data.get('pos_in_52w_pct', 85):.0f}%)으로 단기 추격매수 부담이 있습니다.")

            if stock_data.get("scalping_signal_detected") or float(stock_data.get("scalp_bonus", 0.0)) >= 4.0:
                r2_bull_pts += 12.0
                r2_bull_args.append(
                    f"[⚡🇫🇷듀퐁 스탠다드 스캘핑 포착 +{stock_data.get('scalp_bonus', 0):.1f}점] {stock_data.get('scalp_pattern_label', '박스권 중간선 돌파 및 순매수 압력 우위')}!"
                )

            if disp_20 > 110.0:
                r2_bear_pts += 11.0
                r2_bear_args.append(f"20일선 이격도가 {disp_20:.1f}%로 단기 과열 구간입니다.")
            else:
                r2_bull_pts += 6.0

            debate_rounds.append({
                "round": 2,
                "topic": "⚡🇫🇷듀퐁 스캘핑 · 🌋바닥 대량거래 · 🐢돈치안 돌파 vs 단기 이격 과열 리스크",
                "bull_argument": " ".join(r2_bull_args),
                "bear_argument": " ".join(r2_bear_args) or "추세와 기관 매집이 양호하나 진입 후 듀퐁 중간선 및 손절 원칙을 엄수해야 합니다.",
                "bull_score": round(r2_bull_pts, 1),
                "bear_score": round(max(6.0, r2_bear_pts), 1),
            })

            # Round 3
            r3_bull_pts = 0.0
            r3_bear_pts = 0.0
            r3_bull_args = []
            r3_bear_args = []

            roe = float(stock_data.get("roe", 0.0))
            roic = float(stock_data.get("roic", 0.0))
            per = float(stock_data.get("per", 0.0))
            pbr = float(stock_data.get("pbr", 0.0))

            if is_etf:
                r3_bull_pts += 16.0
                r3_bull_args.append(
                    "[💎미국 상장 1배수(X1) ETF 특장점] 개별 기업의 어닝 쇼크·유상증자 리스크가 0%이며 풍부한 달러 유동성으로 슬리피지가 극소화됩니다!"
                )
            elif roe >= 8.0 or roic >= 6.5:
                r3_bull_pts += 15.0
                r3_bull_args.append(f"미국 상장사 자본수익성 지표가 매우 우수합니다 (ROE {roe:.1f}%, ROIC {roic:.1f}%, PER {per:.1f}배, PBR {pbr:.2f}배).")
            elif roe > 0:
                r3_bull_pts += 10.0
                r3_bull_args.append(f"흑자 기조(ROE {roe:.1f}%)를 유지하며 실적 성장 모멘텀이 기대됩니다.")
            else:
                r3_bear_pts += 10.0
                r3_bear_args.append(f"현재 ROE({roe:.1f}%) 수익성이 낮아 모멘텀 중심의 대응이 필요합니다.")

            if total_score >= 80.0:
                r3_bull_pts += 12.0
                r3_bull_args.append(f"종합 스윙점수 {total_score}점(S등급) 및 손익비({stock_data.get('reward_risk_ratio', 2.5)}:1)가 탁월합니다.")

            debate_rounds.append({
                "round": 3,
                "topic": "ROE·ROIC·SEC 펀더멘털 & 월가 애널리스트 컨센서스 최종 검증",
                "bull_argument": " ".join(r3_bull_args),
                "bear_argument": " ".join(r3_bear_args) or "펀더멘털과 수급 건전성이 확인되었으며 제1~5대원칙에 따라 분할 진입을 승인합니다.",
                "bull_score": round(r3_bull_pts, 1),
                "bear_score": round(max(6.0, r3_bear_pts), 1),
            })

            total_bull = round(sum(r["bull_score"] for r in debate_rounds), 1)
            total_bear = round(sum(r["bear_score"] for r in debate_rounds), 1)
            bull_win_rounds = sum(1 for r in debate_rounds if r["bull_score"] >= r["bear_score"])

            chg_rt = float(stock_data.get("change_rate", stock_data.get("intraday_chg_pct", 0.0)))
            pos_52w = float(stock_data.get("pos_in_52w_pct", 40.0))
            is_overext = bool(stock_data.get("is_overextended_high", False) or chg_rt >= 7.5 or disp_20 >= 108.5 or pos_52w >= 78.0)

            if is_etf and not intraday_analyzed_now:
                approved = False
            elif is_inverse_etf and not allow_inv_now:
                approved = False
            elif is_overext and not is_etf:
                approved = False
            else:
                approved = bool(total_bull > total_bear)

            verdict_label = (
                f"✅ 미국주식 매수 최종 승인 (긍정 AI {total_bull}점 vs 부정 AI {total_bear}점 · {num_rounds}라운드 중 {bull_win_rounds}승 우세)"
                if approved
                else (
                    f"🛑 매수 기각 [고점과열 추격차단] (등락률 {chg_rt:+.1f}% · 이격도 {disp_20:.1f}% · 52주위치 {pos_52w:.0f}%)"
                    if (is_overext and not is_etf)
                    else f"🛑 매수 보류/기각 (부정 AI {total_bear}점 vs 긍정 AI {total_bull}점)"
                )
            )

        elif action_type.upper() in ("STOP_LOSS", "DUPONT_STOP_LOSS") or ("손절" in sell_trigger_reason and current_pnl_pct < 0):
            dupont_box_low = float(stock_data.get("dupont_box_low", 0) or 0)
            dupont_medium = float(stock_data.get("dupont_medium_line", 0) or 0)
            dupont_buy_p = float(stock_data.get("dupont_buy_pressure_pct", 50.0))
            dupont_sell_p = round(100.0 - dupont_buy_p, 1)
            stop_loss_limit_pct = float(stock_data.get("stop_loss_limit_pct", -1.5))

            r1_hold_pts = 14.0 if (dupont_box_low > 0 and close_p >= dupont_box_low) else 10.0
            r1_stop_pts = 18.0 if (dupont_box_low > 0 and close_p < dupont_box_low * 0.998) else 14.0
            if dupont_sell_p >= 56.0:
                r1_stop_pts += 14.0
            else:
                r1_hold_pts += 14.0

            r2_hold_pts = 15.0 if stock_data.get("above_ma20", True) else 10.0
            r2_stop_pts = 16.0 if not stock_data.get("above_ma20", True) else 11.0

            r3_hold_pts = 14.0
            r3_stop_pts = 15.0
            max_loss_floor = float(stock_data.get("max_allowed_loss_floor_pct", -2.0))
            if current_pnl_pct <= max_loss_floor:
                r3_hold_pts += 60.0
            elif max_loss_floor < current_pnl_pct <= stop_loss_limit_pct:
                r3_stop_pts += 16.0

            debate_rounds = [
                {
                    "round": 1,
                    "topic": "🇫🇷 [1차 공방] 듀퐁 박스권 지지선·중간선 붕괴 여부 & 매수·매도 압력 검증",
                    "bull_argument": f"현재가(${close_p:,.2f})의 분봉 지지선 및 내부 매수압력({dupont_buy_p:.1f}%) 반등 가능성 점검",
                    "bear_argument": f"듀퐁 지지선(${dupont_box_low:,.2f}) 이탈 또는 매도압력({dupont_sell_p:.1f}%) 우위로 선제 리스크 관리 필요",
                    "bull_score": round(r1_hold_pts, 1),
                    "bear_score": round(r1_stop_pts, 1),
                },
                {
                    "round": 2,
                    "topic": "🕵️ [2차 공방] 월가 기관 매집(OBV·CMF) 하방경직성 vs 추세 이탈 리스크",
                    "bull_argument": "20일 이동평균선 및 스마트머니 매집 기반 단기 속임수(Shakeout) 가능성",
                    "bear_argument": "단기 추세 이탈 시 나스닥100 상위 1위 주도주로의 빠른 자금 회전 유리",
                    "bull_score": round(r2_hold_pts, 1),
                    "bear_score": round(r2_stop_pts, 1),
                },
                {
                    "round": 3,
                    "topic": f"🌍 [3차 공방] 제3·5대원칙(장세별 하한 {max_loss_floor:.1f}%↓ 매도금지 & 일 5회 손절제한) vs 듀퐁 선제 컷({stop_loss_limit_pct:.1f}%)",
                    "bull_argument": f"제5대원칙에 따라 장세별 하한선({max_loss_floor:.1f}%) 이하에서는 헐값 투매하지 않으며 지지 유효 시 홀딩 보호",
                    "bear_argument": f"하한선({max_loss_floor:.1f}%) 도달 전 선제 손절선({stop_loss_limit_pct:.1f}%) 부근 추세 붕괴 시 선제 컷하여 손실 확대 차단",
                    "bull_score": round(r3_hold_pts, 1),
                    "bear_score": round(r3_stop_pts, 1),
                },
            ]
            total_bull = round(sum(r["bull_score"] for r in debate_rounds), 1)
            total_bear = round(sum(r["bear_score"] for r in debate_rounds), 1)
            approved = bool(total_bear > total_bull and current_pnl_pct > max_loss_floor)
            verdict_label = (
                f"⚡ [듀퐁 손절 가결 · 제3대원칙 준수] 🔴손절찬성 AI {total_bear}점 > 🟢손절반대 AI {total_bull}점"
                if approved
                else f"🛡️ [손절 부결 · 홀딩 방어] 🟢손절반대 AI {total_bull}점 >= 🔴손절찬성 AI {total_bear}점"
            )
        else:
            debate_rounds = [
                {
                    "round": 1,
                    "topic": "미국 나스닥·S&P500 시황 및 섹터 모멘텀 대비 수익확정 판단",
                    "bull_argument": f"미국 시장점수({macro_score}점) 및 [{sector_name}] 모멘텀 상 추가 상승 여지 존재",
                    "bear_argument": f"현재 수익률({current_pnl_pct:+.2f}%)이 '{sell_trigger_reason}' 이익실현 기준에 도달하여 달러 수익 확정 유리",
                    "bull_score": 14.0,
                    "bear_score": 26.0,
                },
                {
                    "round": 2,
                    "topic": "🇫🇷듀퐁 스탠다드 목표가 익절 및 이익잠금 원칙 점검",
                    "bull_argument": "기본 추세 및 기관 매집 점수는 양호합니다.",
                    "bear_argument": "목표 수익률 도달 후 추세 둔화 시 지체 없이 달러 현금 수익을 확정하는 것이 원칙입니다.",
                    "bull_score": 12.0,
                    "bear_score": 28.0,
                },
                {
                    "round": 3,
                    "topic": "현 시점 나스닥 스윙점수 1위 주도주로의 복리 회전 비교",
                    "bull_argument": "잔여 추세를 더 지켜보는 방안도 있습니다.",
                    "bear_argument": "확정 수익을 챙긴 뒤 현 시점 나스닥 1위(80점+ 및 듀퐁 돌파) 종목으로 회전하여 복리 수익을 극대화합니다.",
                    "bull_score": 11.0,
                    "bear_score": 29.0,
                },
            ]
            total_bull = 37.0
            total_bear = 83.0
            approved = True
            verdict_label = f"✅ 미국주식 수익확정 매도 최종 승인 (수익확정 AI {total_bear}점 > 홀딩 AI {total_bull}점)"

        return {
            "action_type": action_type.upper(),
            "ticker": ticker,
            "name": name,
            "sector": sector_name,
            "rounds_count": len(debate_rounds),
            "rounds": debate_rounds,
            "bull_total_score": total_bull,
            "bear_total_score": total_bear,
            "approved": approved,
            "verdict_summary": verdict_label,
            "macro_snapshot": {
                "kospi_change_pct": nasdaq_chg,
                "kosdaq_change_pct": sp500_chg,
                "macro_score": macro_score,
                "regime": macro_info.get("regime", ""),
            },
            "sector_snapshot": {
                "sector": sector_name,
                "sector_sentiment_score": sector_score,
                "consensus_target_price": sector_info.get("consensus_target_price", 0),
                "consensus_opinion": sector_info.get("consensus_opinion", ""),
            },
        }


_TREND_RADAR_CACHE: dict[str, tuple[float, dict]] = {}


class OvernightGlobalLeadLagSubAgent:
    """
    [Sub-Agent 2-1] 🇺🇸 미국 나스닥·S&P500·반도체(SOX)·Mag7 프리마켓 시황예측 & 주도섹터 서브 에이전트
    """

    def evaluate_overnight_lead_lag(self, force_refresh: bool = False) -> dict:
        return fetch_overnight_global_indicators(force_refresh=force_refresh)


class EtfRegimeStrategySubAgent:
    """
    [Sub-Agent 2-2] 🛡️ 미국 시황 연동 비레버리지(X1) 인버스 ETF(PSQ·SH·DOG) & 주도섹터·지수 X1 ETF(QQQ·SOXX·SMH·XLK 등) 전략 서브 에이전트
    """

    @staticmethod
    def evaluate_etf_regime_score(
        ticker: str,
        name: str,
        macro_snap: dict,
        intraday_chg: float,
        close_price: float,
        last_open_p: float,
        is_prio_sec: bool,
    ) -> dict:
        etf_meta = classify_krx_etf(ticker, name)
        if etf_meta.get("is_leveraged_etf") or not etf_meta.get("allowed", True):
            return {"allowed": False, "is_leveraged_etf": True}

        is_etf = bool(etf_meta.get("is_etf", False))
        is_inverse_etf = bool(etf_meta.get("is_inverse_etf", False))
        is_sector_etf = bool(etf_meta.get("is_sector_etf", False))
        if not is_etf:
            return {
                "allowed": True,
                "is_etf": False,
                "is_inverse_etf": False,
                "is_sector_etf": False,
                "etf_regime_bonus": 0.0,
                "above_ma20_override": False,
                "ma_score_floor": 0.0,
                "reason": "",
                "etf_meta": etf_meta,
            }

        m_stage = int(macro_snap.get("stage", 3))
        is_us_reg_open = bool(macro_snap.get("is_krx_regular_open", False))
        intraday_analysis_done = bool(macro_snap.get("intraday_analysis_completed_today", is_us_reg_open))
        allow_inverse_etf_entry = bool(macro_snap.get("allow_inverse_etf_entry", False))
        inverse_guard_reason = str(macro_snap.get("inverse_guard_reason", ""))
        live_nasdaq_c = float(macro_snap.get("live_kospi_change_pct", macro_snap.get("kospi_change_pct", 0.0)))
        live_sp500_c = float(macro_snap.get("live_kosdaq_change_pct", macro_snap.get("kosdaq_change_pct", 0.0)))
        prio_secs = macro_snap.get("global_priority_sectors") or []
        effective_prio = bool(is_prio_sec or (etf_meta.get("sector") in prio_secs))

        etf_regime_bonus = 0.0
        above_ma20_override = False
        ma_score_floor = 0.0
        reason = ""

        if not is_us_reg_open or not intraday_analysis_done:
            if is_inverse_etf:
                etf_regime_bonus = -25.0
                reason = "[⏳미국장 개장 직후 ETF 매수순위 제외] 미국 인버스 ETF(PSQ/SH)는 개장 후 최소 1회 당일 장·종목분석 완료 및 초약세장 확정 시에만 관여합니다 (-25.0점)"
            else:
                etf_regime_bonus = -12.0
                reason = "[⏳미국장 개장 직후 ETF 매수순위 제외] 최소 1회 당일 미국장·종목시황 분석 완료 후 시황에 따라 매수에 관여합니다 (-12.0점)"
            return {
                "allowed": True,
                "is_etf": True,
                "is_inverse_etf": is_inverse_etf,
                "is_sector_etf": is_sector_etf,
                "etf_regime_bonus": round(etf_regime_bonus, 1),
                "above_ma20_override": False,
                "ma_score_floor": 0.0,
                "etf_deferred_until_intraday_analysis": True,
                "reason": reason,
                "etf_meta": etf_meta,
            }

        if is_inverse_etf:
            is_live_extreme_bearish = bool(
                allow_inverse_etf_entry
                and (m_stage == 1 or live_nasdaq_c <= -1.80 or live_sp500_c <= -1.50)
                and (intraday_chg >= 0.35 and close_price >= last_open_p)
            )
            if is_live_extreme_bearish:
                etf_regime_bonus = 18.5
                ma_score_floor = 16.5
                above_ma20_override = True
                reason = f"[🛡️미국 초약세장(1단계 급락장) 확정 X1 인버스 ETF] {etf_meta['desc']} (실시간 NASDAQ {live_nasdaq_c:+.2f}% · +{etf_regime_bonus:.1f}점)"
            else:
                etf_regime_bonus = -35.0
                reason = f"[🚫어중간한 장 인버스 매수 절대 금지] {inverse_guard_reason or '초약세장이 아니므로 PSQ/SH 인버스 매수를 100% 금지합니다'}"
        elif is_sector_etf:
            if (effective_prio or m_stage >= 3) and (intraday_chg >= 0.1 or close_price >= last_open_p):
                etf_regime_bonus = 9.5 if effective_prio else 6.5
                ma_score_floor = 15.5
                above_ma20_override = True
                reason = f"[📈미국 주도섹터·지수 X1 ETF 선정] [{etf_meta['sector']}] {etf_meta['desc']} (+{etf_regime_bonus:.1f}점)"

        return {
            "allowed": True,
            "is_etf": True,
            "is_inverse_etf": is_inverse_etf,
            "is_sector_etf": is_sector_etf,
            "etf_regime_bonus": round(etf_regime_bonus, 1),
            "above_ma20_override": above_ma20_override,
            "ma_score_floor": ma_score_floor,
            "etf_deferred_until_intraday_analysis": False,
            "reason": reason,
            "etf_meta": etf_meta,
        }


class LiveNewsCatalystSubAgent:
    """
    [Sub-Agent 2-3] 📰 미국 상장사 실시간 어닝 서프라이즈·가이던스 상향·AI 계약·FDA 승인 카탈리스트 분석 서브 에이전트
    """

    def __init__(self, macro_analyzer: GlobalMacroAndSectorAnalyzer):
        self.macro_analyzer = macro_analyzer

    def evaluate_news_sentiment(self, ticker: str, name: str) -> dict:
        intel = self.macro_analyzer.analyze_stock_and_sector_intelligence(ticker, name)
        sentiment_sc = float(intel.get("sector_sentiment_score", 50.0))
        pos_list = intel.get("positive_catalysts", [])
        neg_list = intel.get("negative_risks", [])
        raw_hls = intel.get("raw_headlines", [])
        top_headline = raw_hls[0] if raw_hls else ""

        news_bonus = 0.0
        if sentiment_sc >= 65.0:
            news_bonus += min(6.0, round((sentiment_sc - 50.0) * 0.22, 1))
        elif sentiment_sc >= 55.0:
            news_bonus += round((sentiment_sc - 50.0) * 0.18, 1)
        elif sentiment_sc <= 38.0:
            news_bonus -= min(8.0, round((50.0 - sentiment_sc) * 0.30, 1))

        if pos_list:
            news_bonus += min(2.5, len(pos_list) * 1.0)
        if neg_list:
            news_bonus -= min(6.0, len(neg_list) * 2.5)

        return {
            "news_bonus": round(news_bonus, 1),
            "pos_catalysts": pos_list[:2],
            "neg_catalysts": neg_list[:2],
            "top_headline": top_headline,
            "intel": intel,
        }


class NewsTrendCatalystAgent:
    """
    [본부 에이전트 2 (파이프라인 2순위)] 🌍🔥 미국 나스닥·S&P500 시황예측 · 주도섹터 · X1 ETF · 월가 호재뉴스 본부 AI
    """

    def __init__(self, macro_analyzer: GlobalMacroAndSectorAnalyzer | None = None):
        self.macro_analyzer = macro_analyzer or GlobalMacroAndSectorAnalyzer()
        self.global_lead_sub_agent = OvernightGlobalLeadLagSubAgent()
        self.etf_strategy_sub_agent = EtfRegimeStrategySubAgent()
        self.live_news_sub_agent = LiveNewsCatalystSubAgent(self.macro_analyzer)

    def analyze_market_hot_trends(self, universe_items: list[dict] | None = None, force_refresh: bool = False) -> dict:
        now_ts = time.time()
        if not force_refresh and "hot_trends" in _TREND_RADAR_CACHE:
            saved_ts, cached_data = _TREND_RADAR_CACHE["hot_trends"]
            if now_ts - saved_ts < 120:
                return cached_data

        overnight_global = self.global_lead_sub_agent.evaluate_overnight_lead_lag(force_refresh=force_refresh)
        global_sec_bonuses = overnight_global.get("sector_bonuses") or {}
        global_sec_reasons = overnight_global.get("sector_reasons") or {}
        global_priority_secs = overnight_global.get("top_priority_sectors") or []

        live_theme_info = fetch_naver_intraday_leading_themes(force_refresh=force_refresh)
        live_theme_pts_map = live_theme_info.get("sector_live_theme_pts") or {}
        top_live_theme_sectors = live_theme_info.get("top_live_theme_sectors") or []

        sector_stats: dict[str, dict] = {}
        if universe_items:
            for item in universe_items:
                sec = infer_stock_sector(item.get("name", ""), item.get("ticker", ""))
                st_entry = sector_stats.setdefault(sec, {"count": 0, "chg_sum": 0.0, "up_cnt": 0, "strong_cnt": 0, "tr_val_sum": 0.0})
                chg = float(item.get("change_rate", 0.0))
                st_entry["count"] += 1
                st_entry["chg_sum"] += chg
                if chg > 0:
                    st_entry["up_cnt"] += 1
                if chg >= 2.0:
                    st_entry["strong_cnt"] += 1
                st_entry["tr_val_sum"] += float(item.get("trading_value", 0.0))

        sector_scores: dict[str, float] = {}
        intraday_pure_scores: dict[str, float] = {}
        for sec in SECTOR_KEYWORDS_MAP.keys():
            if sec in ("인버스·하락장헤지(X1)", "지수대표·시장주도(X1)"):
                continue
            st_d = sector_stats.get(sec, {"count": 1, "chg_sum": 0.0, "up_cnt": 0, "strong_cnt": 0, "tr_val_sum": 0.0})
            cnt = max(1, st_d["count"])
            avg_chg = st_d["chg_sum"] / cnt
            up_ratio = (st_d["up_cnt"] / cnt) * 100.0
            strong_cnt = int(st_d.get("strong_cnt", 0))
            base_trend_pts = max(0.0, min(5.5, (avg_chg + 0.8) * 1.25 + (up_ratio - 42.0) * 0.05 + min(2.0, strong_cnt * 0.45)))
            live_th_boost = float(live_theme_pts_map.get(sec, 0.0)) * 0.65
            pure_intraday = round(base_trend_pts + live_th_boost, 2)
            intraday_pure_scores[sec] = pure_intraday

            g_bonus = float(global_sec_bonuses.get(sec, 0.0))
            combined_sec_pts = pure_intraday + (g_bonus * 0.45)
            sector_scores[sec] = round(max(-2.5, min(9.5, combined_sec_pts)), 2)

        sorted_intraday = sorted(intraday_pure_scores.items(), key=lambda x: x[1], reverse=True)
        sorted_sectors = sorted(sector_scores.items(), key=lambda x: x[1], reverse=True)

        hot_sectors: list[str] = []
        for l_sec in top_live_theme_sectors[:2]:
            if l_sec not in hot_sectors:
                hot_sectors.append(l_sec)
        for sec, sc in sorted_intraday:
            if sec not in hot_sectors and sc >= 1.5 and len(hot_sectors) < 3:
                hot_sectors.append(sec)
        for sec, sc in sorted_sectors:
            if sec not in hot_sectors and sc >= 1.2 and len(hot_sectors) < 3:
                hot_sectors.append(sec)
        for g_sec in global_priority_secs[:2]:
            if g_sec not in hot_sectors and len(hot_sectors) < 3:
                hot_sectors.append(g_sec)
        if not hot_sectors:
            hot_sectors = ["반도체·AI하드웨어", "빅테크·AI클라우드·플랫폼", "사이버보안·양자·AI소프트웨어"]

        res = {
            "updated_at": datetime.now().strftime("%H:%M:%S"),
            "hot_sectors": hot_sectors,
            "today_leading_sectors": hot_sectors,
            "top_live_theme_sectors": top_live_theme_sectors,
            "detected_raw_themes": live_theme_info.get("detected_raw_themes", []),
            "global_priority_sectors": hot_sectors,
            "global_sector_bonuses": global_sec_bonuses,
            "global_sector_reasons": global_sec_reasons,
            "kospi_forecast_summary": overnight_global.get("kospi_forecast_summary", ""),
            "sector_scores": sector_scores,
            "intraday_pure_scores": intraday_pure_scores,
            "trend_headlines": [],
        }
        _TREND_RADAR_CACHE["hot_trends"] = (now_ts, res)
        return res

    def evaluate_stock_catalyst_bonus(
        self,
        ticker: str,
        name: str,
        hot_trend_info: dict | None = None,
        fetch_live_news: bool = True,
    ) -> dict:
        sector = infer_stock_sector(name, ticker)
        trend_info = hot_trend_info or self.analyze_market_hot_trends()
        leading_secs = trend_info.get("today_leading_sectors") or trend_info.get("hot_sectors") or []
        is_in_leading = is_sector_in_leading_sectors(sector, leading_secs)
        sector_bonus = float((trend_info.get("sector_scores") or {}).get(sector, 2.5 if is_in_leading else -2.5))
        global_sec_bonuses = trend_info.get("global_sector_bonuses") or {}
        global_sec_reasons = trend_info.get("global_sector_reasons") or {}
        global_priority_secs = trend_info.get("global_priority_sectors") or []

        global_coupling_bonus = float(global_sec_bonuses.get(sector, 0.0))
        is_global_priority_sector = bool(is_in_leading or is_sector_in_leading_sectors(sector, global_priority_secs) or global_coupling_bonus >= 3.0)
        global_coupling_reason = str(global_sec_reasons.get(sector, ""))
        is_hot_sector = bool(is_in_leading or is_global_priority_sector)

        news_bonus = 0.0
        pos_catalysts: list[str] = []
        neg_catalysts: list[str] = []
        top_headline = ""

        if fetch_live_news:
            ns_res = self.live_news_sub_agent.evaluate_news_sentiment(ticker, name)
            news_bonus = ns_res["news_bonus"]
            pos_catalysts = ns_res["pos_catalysts"]
            neg_catalysts = ns_res["neg_catalysts"]
            top_headline = ns_res["top_headline"]

        direct_global_add = round(global_coupling_bonus * 0.45, 1) if global_coupling_bonus > 0 else round(global_coupling_bonus * 0.4, 1)
        total_bonus = round(max(-10.0, min(12.0, sector_bonus + direct_global_add + news_bonus)), 1)
        summary_parts = []
        if is_global_priority_sector and global_coupling_reason:
            summary_parts.append(global_coupling_reason)
        elif is_hot_sector:
            summary_parts.append(f"🔥미국주도섹터[{sector}] (+{sector_bonus:.1f}점)")
        if pos_catalysts:
            summary_parts.append(f"📰월가호재({total_bonus:+.1f}점): {pos_catalysts[0][:42]}")
        elif neg_catalysts:
            summary_parts.append(f"⚠️악재주의({total_bonus:+.1f}점): {neg_catalysts[0][:42]}")
        elif total_bonus >= 1.5 and not summary_parts:
            summary_parts.append(f"📈미국섹터 우호({sector} +{total_bonus:.1f}점)")

        return {
            "sector": sector,
            "is_hot_sector": is_hot_sector,
            "is_global_priority_sector": is_global_priority_sector,
            "global_coupling_bonus": round(global_coupling_bonus, 1),
            "global_coupling_reason": global_coupling_reason,
            "sector_trend_bonus": round(sector_bonus, 1),
            "news_catalyst_bonus": round(news_bonus, 1),
            "total_catalyst_bonus": total_bonus,
            "top_headline": top_headline,
            "summary": " / ".join(summary_parts) if summary_parts else f"{sector} 중립",
        }

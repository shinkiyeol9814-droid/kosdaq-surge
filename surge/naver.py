"""
네이버 금융 공개 엔드포인트 — 시장 전체 스냅샷, 분봉(백필용), 일봉, 뉴스.

시장 전체 스냅샷은 시가총액순 목록(페이지당 100종목)을 끝까지 넘기며 받는다.
코스피 약 25페이지 + 코스닥 약 19페이지, 페이지당 0.15초 안팎이라 몇 초면 끝난다.
"""
import html
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import time
from concurrent.futures import ThreadPoolExecutor

import requests

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_S = requests.Session()
_S.headers.update(H)


KST = timezone(timedelta(hours=9))
NEWS_SCAN = 10          # 종목 뉴스를 몇 건 훑을지
NEWS_RECENT_DAYS = 3    # 제목에 이름이 든 기사를 이 기간 안에서만 고른다(오래된 기사보다 최신 묶음 기사가 낫다)


def _get(url, timeout=10, tries=3):
    last = None
    for i in range(tries):
        try:
            r = _S.get(url, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last = RuntimeError(f"HTTP {r.status_code}")
        except Exception as e:      # 일시적 끊김은 잠깐 쉬고 다시
            last = e
        time.sleep(0.5 * (i + 1))
    raise last


def _num(s, default=0.0):
    try:
        return float(str(s).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _one_pass(market: str) -> dict:
    first = _get(f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page=1&pageSize=100")
    total = int(first.get("totalCount") or 0)
    pages = list(range(2, (total + 99) // 100 + 1))
    with ThreadPoolExecutor(max_workers=6) as ex:
        rest = list(ex.map(lambda p: _get(
            f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={p}&pageSize=100"), pages))
    out = {}
    for page in [first] + rest:
        for s in page.get("stocks", []):
            if s.get("stockEndType") != "stock":
                continue
            out[s["itemCode"]] = [
                s.get("stockName", ""),
                _num(s.get("closePriceRaw")),
                _num(s.get("fluctuationsRatio")),
                _num(s.get("accumulatedTradingValueRaw")),
                _num(s.get("marketValueRaw")),
            ]
    return out


def market_snapshot(market: str) -> dict:
    """
    {코드: [이름, 현재가, 등락률%, 누적거래대금(원), 시가총액(원)]} — 보통주만.
    코스피 목록엔 ETF·ETN이 섞여 있어(stockEndType) 걸러낸다. 우선주는 남긴다.

    시총순 페이지를 따로 받는 사이 순위가 바뀌면 경계의 종목이 빠지거나 겹친다(장 마감 뒤에도
    두 번 받으면 한두 종목씩 달랐다 — pageSize는 100이 상한). 두 번 받아 합친다.
    """
    a = _one_pass(market)
    b = _one_pass(market)
    a.update(b)
    return a


def daily_candles(code: str, start: str, end: str) -> list:
    """[[YYYYMMDD, 시가, 고가, 저가, 종가], ...] — start/end는 YYYYMMDD."""
    rows = _get(f"https://api.stock.naver.com/chart/domestic/item/{code}/day"
                f"?startDateTime={start}0000&endDateTime={end}2359")
    return [[r["localDate"], r["openPrice"], r["highPrice"], r["lowPrice"], r["closePrice"]]
            for r in rows if r.get("closePrice")]


def minute5_bars(code: str, start: str, end: str) -> list:
    """
    5분봉 [[YYYYMMDDHHMM, 대표가격, 거래량, 종가], ...]. 네이버는 최근 약 7거래일만 준다.
    필드 이름은 accumulatedTradingVolume이지만 실제로는 그 봉 하나의 거래량이다(1분봉 합 = 10분봉 값으로
    확인). 시각은 봉의 시작 — "1000" 봉은 10:00~10:05. 대표가격은 (고+저+종)/3.
    """
    rows = _get(f"https://api.stock.naver.com/chart/domestic/item/{code}/minute5"
                f"?startDateTime={start}0900&endDateTime={end}1530", timeout=20)
    out = []
    for r in rows:
        h, l, c = r.get("highPrice") or 0, r.get("lowPrice") or 0, r.get("currentPrice") or 0
        if c:
            out.append([r["localDateTime"][:12], (h + l + c) / 3 if h and l else c,
                        r.get("accumulatedTradingVolume") or 0, c])
    return out


def latest_news(code: str, name: str = ""):
    """종목 뉴스 한 건 (제목, 언론사, 링크, YYYYMMDDHHMM) 또는 None.
    네이버 종목 뉴스엔 본문에 이름만 나오는 묶음 기사(업종 결산 등)도 섞여서, 최신 한 건만 쓰면 엉뚱한 기사가
    붙곤 했다(세코닉스에 '심텍 결산' 기사). 그래서 최근 NEWS_SCAN건 중 NEWS_RECENT_DAYS일 안에 나온,
    제목에 종목명이 들어간 기사를 먼저 고르고, 없으면 최신 기사를 쓴다.

    네이버가 목록을 통째로 비워 주는 종목(신규 상장주)은 구글 뉴스 RSS로 넘어간다 — 아래 참고."""
    try:
        groups = _get(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize={NEWS_SCAN}&page=1", tries=2)
        items = [it for g in groups or [] for it in g.get("items", [])]
    except Exception:
        return _gnews_latest(name)
    if not items:
        return _gnews_latest(name)
    items.sort(key=lambda it: it.get("datetime", ""), reverse=True)
    since = (datetime.now(KST) - timedelta(days=NEWS_RECENT_DAYS)).strftime("%Y%m%d%H%M")
    key = name.replace(" ", "")
    pick = next((it for it in items if key and it.get("datetime", "") >= since
                 and key in html.unescape(it.get("title", "")).replace(" ", "")), items[0])
    url = f"https://n.news.naver.com/mnews/article/{pick['officeId']}/{pick['articleId']}"
    # 제목은 이미 HTML 이스케이프돼 온다(&quot; 등) — 화면이 다시 이스케이프하므로 풀어 둔다.
    return [html.unescape(pick.get("title", "")), pick.get("officeName", ""), url, pick.get("datetime", "")]


# ── 구글 뉴스 RSS 폴백 ────────────────────────────────────────────────────────
# 네이버 종목 뉴스가 **통째로 비는** 종목이 있다 — 신규 상장주가 특히 그렇다.
# 2026-12-03 실측: 엘리스(0158S0)·티앤이코리아(0053F0)·크리에이츠(439270) 모두
# HTTP 200에 빈 목록이고(pageSize·page를 어떻게 줘도 같다), 같은 코드가
# `m.stock.naver.com/api/stock/{code}/basic`에서는 멀쩡히 조회된다. 티앤이코리아는
# 10/29 상장 뒤 한 달 넘게 계속 비어 있었다. 기사 자체는 존재하므로(같은 날 구글
# 뉴스에서 17·10·6건) 네이버가 비었을 때만 이쪽으로 한 번 더 찾는다.
_GNEWS = "https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"

# ⚠️ 검색어에 '주가'를 붙이지 말 것. 같은 날 실측에서 `엘리스 주가`는 17건 중 종목
# 기사가 **2건**뿐이었다(젠슨 황 청문회 묶음이 밀고 들어온다). 종목명만 넣은 `엘리스`는
# 23건 중 19건이 제목에 이름이 든 종목 기사였다.

# ⚠️ '제목에 이름이 들어 있나'로만 거르면 둘이 샌다(둘 다 엘리스에서 실측).
#  1. 다른 낱말에 묻힌 경우 — `코자엘리스포르`(터키 축구팀). 이름 **앞**이 한글로
#     이어지면 버린다. 뒤는 못 막는다 — `엘리스가`·`엘리스는` 같은 조사가 붙는다.
#  2. 사람 이름 — 언론이 젠슨 황의 배우자를 `앨리스 황`과 `엘리스 황` **두 표기로**
#     섞어 쓴다. 표기가 같으니 이름 필터로는 안 걸린다(`초점은 엘리스 황`,
#     `젠슨황 "엘리스황, 중국 스파이라 믿지 않아"`). 이름 뒤에 성씨 한 자가
#     **낱말로** 붙으면 그 자리는 사람으로 보고 지운다.
# 성씨 목록에서 이·전·고·문·양·성·주·차·구·민·남·하·손·우는 **일부러 뺐다** —
# 제목에서 홀로 쓰이는 보통 낱말이라(`엘리스 주 52주 신고가`) 멀쩡한 기사를 버린다.
_SURNAMES = "김박최정강조윤장임한오서신권황안송홍류유배백허심노곽"
# ⚠️ 성씨 뒤에는 조사가 붙는다 — `엘리스 황과 성관계는…`(문화일보 2026-12-04)이
# "성씨 뒤가 한글이 아닐 것"만 보던 판정을 그대로 통과해 엉뚱한 기사가 붙었다. 그래서
# 성씨가 **낱말 하나로 끝날 때만** 사람으로 본다: 성씨 + 조사 하나(없어도 됨) + 한글 아님.
# `엘리스 황금기`는 금이 조사가 아니라 안 걸리고, `엘리스 강세`도 세가 조사가 아니라 남는다.
_PARTICLE = r"(?:과|와|은|는|이|가|의|을|를|도|에게|에겐|씨|님)?"


def _title_is_about(title: str, name: str) -> bool:
    """제목이 그 종목을 가리키나 — 위 두 함정을 거른 판정."""
    if not name:
        return False
    nm = re.escape(name.strip())
    # 사람 이름으로 쓰인 자리를 먼저 지운다(`엘리스 황과` → 삭제, `엘리스 강세`는 남는다).
    t = re.sub(nm + r"\s*[" + _SURNAMES + r"]" + _PARTICLE + r"(?![가-힣])", " ", title)
    return re.search(r"(?<![가-힣])" + nm, t) is not None


def _gnews_latest(name: str):
    """구글 뉴스 RSS에서 최근 7일 기사 한 건. 없으면 None."""
    if not name:
        return None
    url = _GNEWS.format(q=urllib.parse.quote(f"{name} when:7d"))
    try:
        r = _S.get(url, timeout=10)
        if r.status_code != 200:
            return None
        items = ET.fromstring(r.content).findall("./channel/item")
    except Exception:
        return None
    for it in items:                     # RSS가 최신순으로 준다
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("{*}source") or it.findtext("source") or "").strip()
        # 구글은 제목을 `본래 제목 - 언론사`로 준다. 언론사는 <source>에 따로 있으니 꼬리를 뗀다.
        if src and title.endswith(" - " + src):
            title = title[: -(len(src) + 3)]
        if not _title_is_about(title, name):
            continue
        try:
            when = parsedate_to_datetime(it.findtext("pubDate")).astimezone(KST).strftime("%Y%m%d%H%M")
        except Exception:
            when = datetime.now(KST).strftime("%Y%m%d%H%M")
        # 링크는 구글 리디렉션 주소다(원문으로 넘어간다) — 원문 주소는 RSS에 없다.
        return [html.unescape(title), src, (it.findtext("link") or "").strip(), when]
    return None

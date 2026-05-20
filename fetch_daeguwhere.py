"""
daeguwhere.com 행사 스크래퍼

페이지에 JSON-LD (schema.org) 형태로 행사 목록이 들어있어 정적 HTML 파싱만으로
이름·시작일·종료일·장소를 추출할 수 있다. 봇 차단·JS 렌더링 불필요.

수기 큐레이션 JSON(daegu_events_2026.json)과 합쳐서 사용하면
오타(예: '장미꽃 무릉' → '무렵') 정정과 누락 행사 보완이 가능하다.
"""

import re
import json
from html import unescape
from typing import Optional

import requests


_BASE = "https://daeguwhere.com"
_CATEGORY_PATHS = [
    "/대구-축제/",        # 축제·페스티벌 (주 카테고리)
    # 필요 시 추가 카테고리 페이지 — 동일 JSON-LD 구조 사용
    # "/대구-행사/",
    # "/대구-전시/",
    # "/대구-공연/",
]

_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Safari/537.36"),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def _fetch_html(path: str) -> Optional[str]:
    try:
        r = requests.get(_BASE + path, headers=_HEADERS, timeout=10)
        if r.ok:
            return r.text
    except Exception as e:
        print(f"⚠️  daeguwhere {path} 조회 오류: {e}")
    return None


def _parse_json_ld_events(html: str) -> list:
    """JSON-LD <script> 블록에서 Event 정보 추출."""
    blocks = re.findall(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
        html, re.DOTALL,
    )
    events = []
    for b in blocks:
        try:
            data = json.loads(unescape(b))
        except json.JSONDecodeError:
            continue
        graph = data.get("@graph", [data])
        for node in graph:
            if not isinstance(node, dict):
                continue
            items = node.get("itemListElement", [])
            for it in items:
                if not isinstance(it, dict):
                    continue
                # item이 한 단계 더 들어있는 경우와 평탄한 경우 모두 처리
                e = it.get("item", it)
                if not isinstance(e, dict):
                    continue
                if "startDate" not in e:
                    continue
                events.append(e)
    return events


def fetch_events_from_daeguwhere() -> list:
    """daeguwhere.com 축제 페이지에서 행사 추출.
    Returns: [
        {name, start_date, end_date, location_name, url, source}, ...
    ]
    """
    out = []
    seen = set()
    for path in _CATEGORY_PATHS:
        html = _fetch_html(path)
        if not html:
            continue
        for e in _parse_json_ld_events(html):
            name = e.get("name", "").strip()
            start = (e.get("startDate") or "")[:10]
            end   = (e.get("endDate")   or start)[:10]
            loc   = e.get("location", {})
            loc_name = loc.get("name", "") if isinstance(loc, dict) else ""
            url   = e.get("url", "")

            key = (name, start)
            if key in seen or not name or not start:
                continue
            seen.add(key)

            out.append({
                "name":          name,
                "start_date":    start,
                "end_date":      end,
                "location_name": loc_name,
                "url":           url,
                "source":        "daeguwhere",
            })
    print(f"🌐 daeguwhere.com에서 {len(out)}건 수집")
    return out


# ============================================================
# VENUE_DB 자동 매칭
# ============================================================
def map_to_venue_db(loc_name: str, fallback: str = "동성로") -> str:
    """daeguwhere의 location.name → 우리 VENUE_DB 키 매칭.
    매칭 안 되면 fallback (기본 동성로 — 도심 행사 일반).
    """
    # VENUE_DB import — 순환 의존 방지 위해 함수 내부
    from fetch_events import VENUE_DB

    if not loc_name:
        return fallback

    # 1) 완전 일치
    if loc_name in VENUE_DB:
        return loc_name

    # 2) 별칭 일치
    for v, info in VENUE_DB.items():
        if loc_name in info.get("aliases", []):
            return v

    # 3) 부분 문자열 매칭 (VENUE 이름이 loc_name에 포함)
    for v, info in VENUE_DB.items():
        if v in loc_name or any(a in loc_name for a in info.get("aliases", [])):
            return v
        if loc_name in v:
            return v

    # 4) 키워드 휴리스틱
    keywords = {
        "EXCO": "엑스코",
        "엑스코": "엑스코",
        "두류": "두류공원",
        "이곡장미공원": "두류공원",   # 이곡장미공원은 두류공원에 가까움 (서구)
        "동성로": "동성로",
        "수성못": "수성못",
        "앞산": "앞산",
        "팔공산": "팔공산",
        "약령시": "약령시",
        "라이온즈": "대구삼성라이온즈파크",
        "삼성라이온즈파크": "대구삼성라이온즈파크",
        "서문시장": "서문시장",
        "김광석": "김광석거리",
        "금호강": "금호강",
        "국채보상": "국채보상기념공원",
    }
    for kw, v in keywords.items():
        if kw in loc_name:
            return v

    return fallback


def to_curated_format(raw_events: list, default_times: tuple = (14, 22)) -> list:
    """daeguwhere 결과를 daegu_events_2026.json 형식으로 변환.
    duration_days, start_time, end_time, venue, category 부여.
    """
    from datetime import date as _date

    sh, eh = default_times
    out = []
    for r in raw_events:
        try:
            d1 = _date.fromisoformat(r["start_date"])
            d2 = _date.fromisoformat(r["end_date"])
            duration = max(1, (d2 - d1).days + 1)
        except ValueError:
            continue

        out.append({
            "name":          r["name"],
            "venue":         map_to_venue_db(r["location_name"]),
            "event_date":    r["start_date"],
            "duration_days": duration,
            "start_time":    sh,
            "end_time":      eh,
            "category":      "festival",
            "source_site":   "daeguwhere",
            "source_url":    r.get("url", ""),
            "raw_location":  r.get("location_name", ""),
        })
    return out

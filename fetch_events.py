"""
대구 행사 데이터 수집 모듈
- KBO 삼성라이온즈 홈경기: KBO 공식 사이트 스크래핑
- 대구 축제/문화행사: 한국관광공사 Tour API
"""

import requests
from bs4 import BeautifulSoup
from datetime import datetime, date
import json
import os
import re

# ============================================================
# 대구 축제 방문객 실측 DB
# ============================================================
# 출처: 문화체육관광부 2025·2026 지역축제 개최계획 현황 (방문객수 前년 기준)
# csv/대구_축제_방문객_통합.csv 에서 로드 (서버 시작 시 1회)
_FESTIVAL_VISITORS_PATH = os.path.join(
    os.path.dirname(__file__), "csv", "대구_축제_방문객_통합.csv"
)
_festival_visitor_db: list = []


def _load_festival_visitor_db():
    """축제 방문객 통합 CSV 로드. (이름 부분 매칭 룩업용)"""
    global _festival_visitor_db
    if _festival_visitor_db:
        return _festival_visitor_db
    try:
        import csv as _csv
        with open(_FESTIVAL_VISITORS_PATH, encoding="utf-8-sig") as f:
            reader = _csv.DictReader(f)
            _festival_visitor_db = [
                {
                    "name": r["name"].strip(),
                    "duration_days": int(r["duration_days"]),
                    "visitors_total": int(r["visitors_total"]),
                    "visitors_daily": int(r["visitors_daily"]),
                    "year": int(r["year"]),
                    "start_date": r.get("start_date", "").strip(),
                    "end_date":   r.get("end_date", "").strip(),
                }
                for r in reader
            ]
        # 최신 연도 우선 매칭되도록 정렬
        _festival_visitor_db.sort(key=lambda x: -x["year"])
        print(f"📊 축제 방문객 DB 로드: {len(_festival_visitor_db)}건")
    except FileNotFoundError:
        print(f"⚠️  축제 방문객 DB 없음: {_FESTIVAL_VISITORS_PATH}")
    return _festival_visitor_db


def _normalize_title(title: str) -> str:
    """매칭용 정규화: 회차·연도·공백 제거."""
    import re as _re
    t = _re.sub(r"제\d+회|20\d\d년?|\s+", "", title)
    return t.strip()


def _lookup_festival_visitors(title: str, event_date: "date | None" = None) -> "dict | None":
    """
    축제명에서 회차·연도 등 변동 요소를 제거한 후 DB에서 부분 일치 검색.

    날짜 필터링:
      - event_date 가 주어지면, CSV record의 (start_date, end_date) 범위 ±14일
        안에 들어가는 record만 동일 행사로 인정. 같은 이름이라도 날짜가 다르면 별개 행사로 판단.

    실측 vs 계획 구분:
      - 과거 연도(현재 연도 이전)는 '실측 (official_actual)'으로 사용
      - 현재 또는 미래 연도는 '신고 계획 (official_planned)'으로 표기 — 아직 집계 전이라 계획값
      - 둘 다 있으면 과거 실측을 우선 채택하고, 2026 계획값은 비교용 메타데이터로 함께 반환
    """
    db = _load_festival_visitor_db()
    if not db:
        return None
    norm_q = _normalize_title(title)
    if not norm_q or len(norm_q) < 4:
        return None

    from datetime import date as _date, datetime as _dt, timedelta as _td
    today_year = _date.today().year

    matches = []
    for row in db:
        norm_name = _normalize_title(row["name"])
        if not (norm_q in norm_name or norm_name in norm_q):
            continue
        # 날짜 윈도우 검사 (event_date 제공 시)
        if event_date is not None:
            try:
                sd = _dt.strptime(row["start_date"], "%Y-%m-%d").date()
                ed = _dt.strptime(row["end_date"],   "%Y-%m-%d").date()
            except (ValueError, KeyError):
                continue
            # event_date를 동일 연도로 정규화한 (월·일) 비교 — 같은 이름·다른 회차도 매칭하기 위함
            for ref_year in {row["year"], event_date.year}:
                try:
                    sd_y = sd.replace(year=ref_year)
                    ed_y = ed.replace(year=ref_year)
                    ev_y = event_date.replace(year=ref_year)
                except ValueError:
                    continue
                if sd_y - _td(days=14) <= ev_y <= ed_y + _td(days=14):
                    matches.append(row)
                    break
        else:
            matches.append(row)

    if not matches:
        return None

    # 과거(실측) 우선, 없으면 계획값
    past = [r for r in matches if r["year"] < today_year]
    planned = [r for r in matches if r["year"] >= today_year]

    if past:
        chosen = max(past, key=lambda r: r["year"])  # 가장 최근 실측
        status = "actual"
        compare = max(planned, key=lambda r: r["year"]) if planned else None
    else:
        chosen = max(planned, key=lambda r: r["visitors_daily"])
        status = "planned"
        compare = None

    result = {
        "visitors_daily":  chosen["visitors_daily"],
        "visitors_total":  chosen["visitors_total"],
        "source_year":     chosen["year"],
        "source_status":   status,   # "actual" | "planned"
        "matched_name":    chosen["name"],
        "duration_days":   chosen["duration_days"],
    }
    if compare:
        delta = chosen["visitors_daily"] - compare["visitors_daily"]
        delta_pct = round(delta / compare["visitors_daily"] * 100, 1) if compare["visitors_daily"] else 0
        # 비교는 "실측 vs 계획"의 방향이 맞도록: chosen=실측, compare=계획
        result["compare_year"]    = compare["year"]
        result["compare_daily"]   = compare["visitors_daily"]
        result["compare_delta"]   = delta            # 실측 − 계획 (음수면 계획 대비 감소)
        result["compare_delta_pct"] = delta_pct
    return result


# ============================================================
# 대구 주요 행사장 데이터베이스 (실제 정보 기반)
# ============================================================
VENUE_DB = {
    # === 야구장 ===
    "대구삼성라이온즈파크": {
        "location_coords": (35.8408, 128.6814),
        # 2024년 역명 변경: "대공원" → "수성알파시티"
        "nearby_stations": ["수성알파시티"],
        "line": "2호선 수성알파시티",
        "capacity": 24000,
        "modal_split": {"subway": 0.17, "bus": 0.16, "car": 0.57, "other": 0.10},
        "aliases": ["삼성라이온즈파크", "라이온즈파크"],
        "nearest_arterial_road": "범안로",
        "nearest_intersection":  "범어네거리",
    },

    # === 도심 행사장 (지하철 접근 우수, 분담률 높음) ===
    "두류공원": {
        # 두류공원 정문(두류역 1번 출구 인근)
        "location_coords": (35.8576, 128.5560),
        "nearby_stations": ["두류"],
        "line": "2호선 두류",
        "capacity": 30000,
        # ✅ B+D 분석 (옵션 3a): 치맥페스티벌 32.3% = 3,118 / 9,655 (KT 내국인)
        "modal_split": {"subway": 0.32, "bus": 0.25, "car": 0.33, "other": 0.10},
        "aliases": ["두류", "두류공원 일원"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 2025 치맥페스티벌)",
        "nearest_arterial_road": "와룡로",
        "nearest_intersection":  "두류네거리",
    },
    "동성로": {
        "location_coords": (35.8696, 128.5961),
        "nearby_stations": ["반월당", "중앙로"],
        "line": "1·2호선 반월당",
        "capacity": 20000,
        # ✅ B+D 분석 (옵션 3a): 국가유산 야행 46.5% = 18,021 / 38,716 (KT 내국인)
        "modal_split": {"subway": 0.46, "bus": 0.20, "car": 0.24, "other": 0.10},
        "aliases": ["동성로 일원", "동성로축제"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 2025 국가유산 야행)",
        "nearest_arterial_road": "달구벌대로",
        "nearest_intersection": "반월당네거리",
    },
    "국채보상기념공원": {
        "location_coords": (35.8693, 128.6005),
        "nearby_stations": ["반월당", "중앙로"],
        "line": "1·2호선 반월당·중앙로",
        "capacity": 10000,
        "modal_split": {"subway": 0.46, "bus": 0.20, "car": 0.24, "other": 0.10},
        "aliases": ["국채보상기념", "국채보상운동기념공원"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 도심 환승역 추정)",
        "nearest_intersection": "반월당네거리",
    },
    "약령시": {
        "location_coords": (35.8665, 128.5926),
        "nearby_stations": ["반월당"],
        "line": "1·2호선 반월당",
        "capacity": 8000,
        "modal_split": {"subway": 0.46, "bus": 0.20, "car": 0.24, "other": 0.10},
        "aliases": ["약령시 일원", "남성로"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 도심 환승역 추정)",
        "nearest_intersection": "반월당네거리",
    },
    "서문시장": {
        "location_coords": (35.8703, 128.5837),
        "nearby_stations": ["서문시장"],
        "line": "3호선 서문시장",
        "capacity": 15000,
        "modal_split": {"subway": 0.35, "bus": 0.25, "car": 0.30, "other": 0.10},
        "aliases": ["서문시장 일대"],
        "nearest_intersection": "반고개네거리",
    },

    # === 도심 외곽 (지하철 접근 양호, 분담률 중간) ===
    "수성못": {
        "location_coords": (35.8326, 128.6217),
        "nearby_stations": ["수성못", "황금"],
        "line": "3호선 수성못",
        "capacity": 15000,
        # ✅ B+D 분석 (옵션 3a): 수성못페스티벌 17.7% = 3,164 / 17,906 (KT 내국인)
        "modal_split": {"subway": 0.18, "bus": 0.22, "car": 0.50, "other": 0.10},
        "aliases": ["수성못 일원"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 2025 수성못페스티벌)",
        "nearest_arterial_road": "파동로",
        "nearest_intersection":  "수성못오거리",
    },
    "김광석거리": {
        "location_coords": (35.8654, 128.6123),
        "nearby_stations": ["대봉교", "신천"],
        "line": "3호선 대봉교 / 1호선 신천",
        "capacity": 8000,
        # ⚠️ D 분석에서 도심 노이즈로 신호 약함 (외곽 도심형으로 추정값 적용)
        "modal_split": {"subway": 0.20, "bus": 0.20, "car": 0.50, "other": 0.10},
        "aliases": ["김광석", "방천시장", "김광석다시그리기길"],
        "modal_split_source": "이동통신 분석 한계 — 도심 노이즈로 추정값",
        "nearest_arterial_road": "신천대로",
    },

    "엑스코": {
        # 실제 EXCO 정문 좌표 (북구 산격동) — 기존 (35.8843, 128.6166)은 동구 신암동으로 약 2.5km 오차
        "location_coords": (35.9077, 128.6125),
        "nearby_stations": [],   # ⚠️ 지하철 미접근 (시내버스 위주)
        "line": "지하철 미접근 — 시내버스 이용",
        "capacity": 30000,
        "modal_split": {"subway": 0.05, "bus": 0.30, "car": 0.55, "other": 0.10},
        "aliases": ["엑스코 일원", "북구 고성", "고성로", "EXCO"],
        "nearest_arterial_road": "호국로",
        "nearest_intersection":  "복현오거리",
    },
    "금호강": {
        # 산격동 시민체육광장 (금호강 둔치, 산격대교 부근) — 실측 좌표로 정정
        "location_coords": (35.8865, 128.6090),
        "nearby_stations": [],   # 칠성시장도 약 1.4km로 거리 멀어 미접근으로 분류
        "line": "지하철 미접근 — 시내버스 이용 권장",
        "capacity": 12000,
        "modal_split": {"subway": 0.05, "bus": 0.25, "car": 0.60, "other": 0.10},
        "aliases": ["금호강 둔치", "강정고령보", "북구 산격", "산격동"],
        "nearest_arterial_road": "호국로",
        "nearest_intersection":  "만평네거리",
    },

    # === 외곽 산악 (지하철 미접근, 자가용 비중 높음) ===
    "앞산": {
        # 앞산공원 안지랑 입구(안지랑역 도보 10분 내)
        "location_coords": (35.8390, 128.5814),
        "nearby_stations": ["안지랑"],
        "line": "1호선 안지랑",
        "capacity": 25000,
        # ✅ B+D 분석 (옵션 3a): 앞산 크리스마스 2.5% = 225 / 8,936 (KT 내국인)
        "modal_split": {"subway": 0.03, "bus": 0.17, "car": 0.70, "other": 0.10},
        "aliases": ["앞산 일원", "앞산공원", "앞산빨래터", "남구구민체육광장"],
        "modal_split_source": "이동통신+지하철 실측 결합 (이동통신 내국인 분모, 2025 앞산 크리스마스축제)",
        "nearest_arterial_road": "앞산순환로",
        "nearest_intersection":  "안지랑네거리",
    },
    "팔공산": {
        "location_coords": (35.9930, 128.6948),
        "nearby_stations": [],   # 지하철 미접근
        "line": "지하철 미접근 (시내버스만)",
        "capacity": 20000,
        "modal_split": {"subway": 0.05, "bus": 0.25, "car": 0.60, "other": 0.10},
        "aliases": ["팔공산 일원", "동화사", "갓바위"],
        "nearest_arterial_road": "팔공로",
        "nearest_intersection":  "휴양림입구네거리",
    },
}

_DEFAULT_VENUE = {
    "location_coords": (35.8722, 128.6025),
    "nearby_stations": ["반월당"],
    "line": "1·2호선",
    "capacity": 5000,
    "modal_split": {"subway": 0.25, "bus": 0.20, "car": 0.45, "other": 0.10},
    "aliases": [],
}

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

_CACHE_FILE = os.path.join(os.path.dirname(__file__), "events_cache.json")
_CACHE_TTL_HOURS = 24


# ============================================================
# 지하철역 좌표 로더 (data.go.kr 15013205 표준데이터)
# ============================================================
import math

# 대구 역사정보 CSV (원본 전체_도시철도역사정보 xlsx에서 대구만 추출).
# xlsx 직접 로드는 openpyxl이 메모리를 수백 MB 점유 → CSV로 경량화.
_STATION_COORDS_PATH = os.path.join(
    os.path.dirname(__file__), "csv", "대구도시철도_역사정보.csv"
)
_station_coords: dict = {}   # {역명: (lat, lon)}


def load_station_coords() -> dict:
    """대구 도시철도 역별 좌표 dict 로드. 캐시됨."""
    global _station_coords
    if _station_coords:
        return _station_coords
    try:
        import pandas as pd
        df = pd.read_csv(_STATION_COORDS_PATH)
        # 운영기관 = 대구교통공사 필터
        daegu = df[df["운영기관명"].astype(str).str.contains("대구", na=False)]
        for _, r in daegu.iterrows():
            name = str(r["역사명"]).strip()
            try:
                lat = float(r["역위도"])
                lon = float(r["역경도"])
                # 환승역은 노선별 중복되지만 좌표는 거의 동일 → 마지막 값으로 덮어씀
                _station_coords[name] = (lat, lon)
            except (ValueError, TypeError):
                continue
        print(f"📍 지하철 역 좌표 로드: {len(_station_coords)}개")
    except FileNotFoundError:
        print(f"⚠️  역 좌표 파일 없음: {_STATION_COORDS_PATH}")
    except Exception as e:
        print(f"⚠️  역 좌표 로드 오류: {e}")
    return _station_coords


_LINE_CODE_MAP = {"S2701": 1, "S2702": 2, "S2703": 3}
_subway_stations_cache: list = []


def load_subway_stations_for_map() -> list:
    """지도용 지하철역 데이터 — 호선·환승·좌표 포함. 캐시됨.
    Returns: [{id, name, line, lat, lon, transfer}, ...]
    """
    global _subway_stations_cache
    if _subway_stations_cache:
        return _subway_stations_cache
    try:
        import pandas as pd
        df = pd.read_csv(_STATION_COORDS_PATH)
        daegu = df[df["운영기관명"].astype(str).str.contains("대구", na=False)]
        for _, r in daegu.iterrows():
            line_code = str(r["노선번호"]).strip()
            if line_code not in _LINE_CODE_MAP:
                continue
            try:
                lat = float(r["역위도"])
                lon = float(r["역경도"])
            except (ValueError, TypeError):
                continue
            raw_name = str(r["역사명"]).strip()
            # 괄호 부역명 제거 — API와 VENUE_DB가 짧은 이름만 사용
            #   "명덕(2.28민주운동기념회관)" → "명덕"
            #   "신천(경북대입구)"            → "신천"
            short_name = raw_name.split("(")[0].strip()
            # 역번호 4자리 0패딩 — station_pixels.json 키('0115' 등)와 매칭.
            # CSV로 읽으면 정수화되어 앞 0이 사라지므로 복원.
            _rid = str(r["역번호"]).strip()
            if _rid.endswith(".0"):
                _rid = _rid[:-2]
            _rid = _rid.zfill(4)
            _subway_stations_cache.append({
                "id":         _rid,
                "name":       short_name,
                "name_full":  raw_name,   # 원본 보존 (참조용)
                "line":       _LINE_CODE_MAP[line_code],
                "lat":        lat,
                "lon":        lon,
                "transfer":   str(r["환승역구분"]).strip() == "환승역",
            })
        print(f"📍 지하철 지도 데이터 로드: {len(_subway_stations_cache)}개")
    except Exception as e:
        print(f"⚠️  지하철 지도 데이터 로드 오류: {e}")
    return _subway_stations_cache


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """두 좌표 간 거리(미터)."""
    R = 6_371_000
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


def find_nearby_stations(lat: float, lon: float, radius_m: int = 800) -> list:
    """좌표 기준 반경 내 지하철역 (거리순). [(역명, 거리m), ...]"""
    coords = load_station_coords()
    out = []
    for name, (slat, slon) in coords.items():
        d = haversine_m(lat, lon, slat, slon)
        if d <= radius_m:
            out.append((name, round(d)))
    return sorted(out, key=lambda x: x[1])


# 역명 alias: 좌측은 CSV(승하차)·VENUE_DB의 옛 이름, 우측은 좌표 데이터의 새 이름
_STATION_ALIASES = {
    "대공원": "수성알파시티",  # 2호선 대공원 → 수성알파시티(삼성라이온즈파크)
}


def get_station_distance(venue_coord: tuple, station_name: str) -> "int | None":
    """venue 좌표 ↔ 특정 역 거리(미터). 부분 일치 + alias 처리."""
    coords = load_station_coords()
    # alias 변환
    target = _STATION_ALIASES.get(station_name, station_name)
    for name, (lat, lon) in coords.items():
        if target in name or name.startswith(target):
            return round(haversine_m(venue_coord[0], venue_coord[1], lat, lon))
    return None


def validate_venue_db(actual_station_names: list, max_dist_m: int = 1500) -> list:
    """
    VENUE_DB nearby_stations 검증:
    1) 실제 CSV 역명에 존재하는지 (부분 일치)
    2) venue ↔ 역 거리가 max_dist_m 이내인지
    Returns: [(venue, station, kind, info), ...]
      kind = "missing" | "far"
    """
    errors = []
    for venue_name, info in VENUE_DB.items():
        venue_coord = info.get("location_coords")
        for station in info.get("nearby_stations", []):
            # ① 역명 존재 검증
            if not any(station in actual or actual.startswith(station)
                       for actual in actual_station_names):
                errors.append((venue_name, station, "missing", ""))
                continue
            # ② 거리 검증
            if venue_coord:
                d = get_station_distance(venue_coord, station)
                if d is not None and d > max_dist_m:
                    errors.append((venue_name, station, "far", f"{d}m"))
    return errors


# ============================================================
# 내부 헬퍼
# ============================================================
def _day_type(dt: date) -> str:
    wd = dt.weekday()
    if wd == 5:
        return "토요일"
    if wd == 6:
        return "일요일"
    return "평일"


# 삼성라이온즈 요일별 평균 관중 추정값 (최근 시즌 통계 기반)
_KBO_ATTENDANCE_BY_WEEKDAY = {
    0: 10000,  # 월
    1: 10000,  # 화
    2: 10000,  # 수
    3: 10000,  # 목
    4: 14000,  # 금
    5: 19000,  # 토
    6: 17000,  # 일
}


def _estimate_visitors(venue_name: str, dt: "date", title: str = "", duration_days: int = 1):
    """
    방문객 추정:
      1) 야구장: KBO 요일 기반 추정값
      2) 축제: 문화체육관광부 실측 DB 매칭 (이름 + 날짜 ±14일 윈도우)
              - 과거 연도 record 있으면 '실측' 사용 (most recent)
              - 미래/현재 연도만 있으면 '신고 계획' 사용
      3) Fallback: 행사장 capacity

    Returns: (visitors:int, source:str, extra:dict|None)
      source = "kbo_weekday"
             | "official_actual_YYYY"   (과거 실측)
             | "official_planned_YYYY"  (당해/미래 계획 신고값)
             | "venue_capacity"
      extra = 실측·계획 비교 메타 (있을 때만)
    """
    if venue_name == "대구삼성라이온즈파크":
        return _KBO_ATTENDANCE_BY_WEEKDAY.get(dt.weekday(), 13000), "kbo_weekday", None

    if title:
        match = _lookup_festival_visitors(title, event_date=dt)
        if match:
            tag = "official_actual" if match["source_status"] == "actual" else "official_planned"
            source = f"{tag}_{match['source_year']}"
            extra = None
            if "compare_year" in match:
                extra = {
                    "compare_year":      match["compare_year"],
                    "compare_daily":     match["compare_daily"],
                    "compare_delta":     match["compare_delta"],
                    "compare_delta_pct": match["compare_delta_pct"],
                }
            return match["visitors_daily"], source, extra

    return VENUE_DB.get(venue_name, _DEFAULT_VENUE)["capacity"], "venue_capacity", None


def classify_access(modal_split: dict) -> str:
    """행사장 modal_split → 접근유형 (subway / bus / mixed).
    분류 기준:
      - 지하철 중심: subway >= 35%
      - 버스 중심:   bus >= 25% AND subway < 15%
      - 혼합:        그 외
    """
    subway = modal_split.get("subway", 0)
    bus    = modal_split.get("bus",    0)
    if subway >= 0.35:
        return "subway"
    if bus >= 0.25 and subway < 0.15:
        return "bus"
    return "mixed"


ACCESS_LABELS = {
    "subway": ("🚇 지하철 중심", "#2563eb"),
    "bus":    ("🚌 버스 중심",   "#16a34a"),
    "mixed":  ("🔀 혼합형",       "#f59e0b"),
}


def _build_event(name, venue_name, event_date, start_time, end_time,
                 organizer="", description="", schedule=None, notices=None, website="",
                 duration_days=1):
    if isinstance(event_date, str):
        dt = datetime.strptime(event_date, "%Y-%m-%d").date()
    else:
        dt = event_date

    venue = VENUE_DB.get(venue_name, _DEFAULT_VENUE)
    visitors, source, extra = _estimate_visitors(venue_name, dt, name, duration_days)
    modal = venue.get("modal_split", _DEFAULT_VENUE["modal_split"])
    return {
        "name": name,
        "venue": venue_name,
        "category": "etc",
        "location_coords": venue["location_coords"],
        "nearby_stations": venue["nearby_stations"],
        "line": venue["line"],
        "expected_visitors": visitors,
        "visitors_source": source,  # kbo_weekday / official_actual_YYYY / official_planned_YYYY / venue_capacity
        "visitors_compare": extra,  # 실측·계획 비교 메타 (있을 때만)
        "event_date": dt.strftime("%Y-%m-%d"),
        "day_type": _day_type(dt),
        "start_time": start_time,
        "end_time": end_time,
        "modal_split": modal,
        "access_type": classify_access(modal),
        "organizer": organizer,
        "organizer_contact": "",
        "description": description,
        "schedule": schedule or [],
        "notices": notices or [],
        "website": website,
    }


def _match_venue(addr: str, title: str):
    """주소·행사명 텍스트에서 VENUE_DB 키 추정 (정식 이름 + alias 모두 검사)."""
    text = addr + " " + title
    for key, info in VENUE_DB.items():
        if key in text:
            return key
        for alias in info.get("aliases", []):
            if alias in text:
                return key
    return None


# ============================================================
# KBO 삼성라이온즈 홈경기 스크래핑
# ============================================================
_KBO_AJAX_URL = "https://www.koreabaseball.com/ws/Schedule.asmx/GetScheduleList"
_KBO_AJAX_HEADERS = {
    "User-Agent": _HEADERS["User-Agent"],
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.koreabaseball.com/Schedule/Schedule.aspx",
}


def _parse_kbo_month(year: int, month: int) -> list:
    resp = requests.post(
        _KBO_AJAX_URL,
        headers=_KBO_AJAX_HEADERS,
        data={
            "leId": "1",
            "srIdList": "0,9,6",
            "seasonId": str(year),
            "gameMonth": f"{month:02d}",
            "teamId": "",
        },
        timeout=10,
    )
    resp.raise_for_status()
    rows = resp.json().get("rows", [])

    games = []
    current_date = None

    for r in rows:
        cells = r.get("row", [])

        day_cell = next((c for c in cells if c.get("Class") == "day"), None)
        if day_cell:
            raw = BeautifulSoup(day_cell["Text"], "html.parser").get_text(strip=True)
            try:
                m_str, d_str = raw.split(".")[:2]
                current_date = date(year, int(m_str), int(d_str.split("(")[0]))
            except (ValueError, IndexError):
                pass

        if current_date is None:
            continue

        play_cell = next((c for c in cells if c.get("Class") == "play"), None)
        if not play_cell:
            continue

        play_soup = BeautifulSoup(play_cell["Text"], "html.parser")
        # 팀명 span (em 바깥, em 안쪽 숫자·vs 제외)
        all_spans = play_soup.find_all("span")
        teams = [s.get_text(strip=True) for s in all_spans
                 if s.get_text(strip=True) and not s.get_text(strip=True).isdigit()
                 and s.get_text(strip=True) != "vs"]

        if "삼성" not in teams:
            continue

        # 구장: 마지막에서 두 번째 셀
        stadium = BeautifulSoup(cells[-2]["Text"], "html.parser").get_text(strip=True)

        # 대구 홈경기만 포함 — 삼성은 일부 홈경기를 포항야구장에서 치르나
        # 대구 교통 서비스 범위 밖이므로 구장이 '대구'인 경기만 수집.
        # (원정 경기도 구장이 대구가 아니므로 함께 제외됨)
        if stadium != "대구":
            continue

        away_team = teams[0] if len(teams) >= 2 else "상대팀"

        time_cell = next((c for c in cells if c.get("Class") == "time"), None)
        time_text = BeautifulSoup(time_cell["Text"], "html.parser").get_text(strip=True) if time_cell else "18:30"
        try:
            start_h = int(time_text.replace(":", "")[:2])
        except (ValueError, IndexError):
            start_h = 18 if current_date.weekday() < 5 else 14

        ev = _build_event(
            name=f"삼성 vs {away_team}",
            venue_name="대구삼성라이온즈파크",
            event_date=current_date,
            start_time=start_h,
            end_time=start_h + 4,
            organizer="삼성라이온즈",
            description=f"{year} KBO 리그 삼성라이온즈 홈경기",
            notices=[{"title": "주차 안내", "body": "경기 당일 주차 혼잡 예상. 2호선 이용 권장."}],
        )
        ev["category"] = "kbo"
        games.append(ev)

    return games


def get_kbo_home_games(year: int = None) -> list:
    """KBO AJAX API로 삼성라이온즈 홈경기 수집. 실패 시 빈 리스트 반환."""
    if year is None:
        year = datetime.now().year

    games = []
    for month in range(1, 13):
        try:
            games.extend(_parse_kbo_month(year, month))
        except Exception as e:
            print(f"   KBO {month}월 파싱 오류: {e}")
    return games


# ============================================================
# 한국관광공사 Tour API — 대구 축제·문화행사
# ============================================================
def _fetch_tour_api(key: str, year: int) -> list:
    """Tour API에서 특정 연도 대구 축제 목록 원본 반환."""
    url = "https://apis.data.go.kr/B551011/KorService2/searchFestival2"
    params = {
        "serviceKey":     key,
        "areaCode":       "4",
        "eventStartDate": f"{year}0101",
        "eventEndDate":   f"{year}1231",
        "MobileApp":      "TrafficApp",
        "MobileOS":       "ETC",
        "_type":          "json",
        "numOfRows":      "100",
        "pageNo":         "1",
    }
    resp = requests.get(url, params=params, timeout=10)
    resp.raise_for_status()
    body = resp.json().get("response", {}).get("body", {})
    raw = body.get("items", {})
    if not raw:
        return []
    items = raw.get("item", [])
    return [items] if isinstance(items, dict) else items


def _items_to_events(items: list, estimated: bool = False) -> list:
    """Tour API 원본 아이템 목록 → 이벤트 딕셔너리 목록 변환."""
    festivals = []
    for item in items:
        title = item.get("title", "").strip()
        addr  = item.get("addr1", "").strip()
        start = item.get("eventstartdate", "")
        end   = item.get("eventenddate", "")
        if not title or not start:
            continue
        try:
            start_dt = datetime.strptime(start, "%Y%m%d").date()
        except ValueError:
            continue

        # 종료일로 행사 길이 추정 (기본 1일)
        duration_days = 1
        if end:
            try:
                end_dt = datetime.strptime(end, "%Y%m%d").date()
                duration_days = max(1, (end_dt - start_dt).days + 1)
            except ValueError:
                pass

        venue_name = _match_venue(addr, title) or "대구광역시"
        ev = _build_event(
            name=title,
            venue_name=venue_name,
            event_date=start_dt,
            start_time=10,
            end_time=22,
            description=addr,
            duration_days=duration_days,
        )
        ev["category"] = "festival"
        ev["duration_days"] = duration_days
        if estimated:
            ev["date_estimated"] = True   # 전년도 기반 추정 날짜 표시
        festivals.append(ev)
    return festivals


def _estimate_next_year(prev_items: list, target_year: int, existing_titles: set) -> list:
    """
    전년도 행사 목록에서 올해 미등록 정기 행사 날짜 추정.
    - 같은 월·같은 요일 순서(첫째/둘째/셋째 주 등)로 날짜 이동
    - 이미 올해 등록된 행사(title 기준)는 건너뜀
    """
    import calendar as _cal

    estimated = []
    for item in prev_items:
        title = item.get("title", "").strip()
        if not title or title in existing_titles:
            continue

        start_str = item.get("eventstartdate", "")
        try:
            prev_dt = datetime.strptime(start_str, "%Y%m%d").date()
        except ValueError:
            continue

        month = prev_dt.month
        weekday = prev_dt.weekday()   # 0=월 … 6=일
        # 해당 월에서 몇 번째 해당 요일인지 (1~5)
        week_num = (prev_dt.day - 1) // 7 + 1

        # 올해 같은 월의 같은 번째 요일 계산
        first_day = date(target_year, month, 1)
        first_weekday = first_day.weekday()
        diff = (weekday - first_weekday) % 7
        candidate_day = 1 + diff + (week_num - 1) * 7

        # 해당 월 마지막 날 초과 시 한 주 앞으로
        last_day = _cal.monthrange(target_year, month)[1]
        if candidate_day > last_day:
            candidate_day -= 7
        if candidate_day < 1:
            continue

        est_dt = date(target_year, month, candidate_day)
        item_copy = dict(item)
        item_copy["eventstartdate"] = est_dt.strftime("%Y%m%d")
        estimated.append(item_copy)

    return estimated


def get_daegu_festivals(api_key: str = None, year: int = None) -> list:
    """
    한국관광공사 Tour API로 대구(areaCode=4) 축제·행사 수집.

    올해 등록 행사가 적으면 전년도 데이터도 가져와
    정기 행사 날짜를 자동 추정해 보완.
    추정 행사는 date_estimated=True 플래그로 구분.
    """
    if year is None:
        year = datetime.now().year

    key = api_key or os.environ.get("TOUR_API_KEY", "")
    if not key:
        print("⚠️  TOUR_API_KEY 없음 — 환경변수 설정 후 재시작하면 축제 데이터도 표시됩니다.")
        return []

    try:
        # 올해 데이터
        print(f"   Tour API: {year}년 대구 축제 조회 중...")
        this_items = _fetch_tour_api(key, year)
        festivals = _items_to_events(this_items, estimated=False)
        print(f"   → {year}년 등록 행사 {len(festivals)}개")

        # 올해 행사가 10개 미만이면 전년도로 보완
        if len(festivals) < 10:
            print(f"   → 전년도({year-1}) 데이터로 정기 행사 보완 중...")
            prev_items = _fetch_tour_api(key, year - 1)
            existing_titles = {ev["name"] for ev in festivals}
            estimated_items = _estimate_next_year(prev_items, year, existing_titles)
            estimated_events = _items_to_events(estimated_items, estimated=True)
            print(f"   → 전년도 기반 추정 행사 {len(estimated_events)}개 추가")
            festivals += estimated_events

        return festivals

    except Exception as e:
        print(f"⚠️  Tour API 오류: {e}")
        return []


# ============================================================
# 캐시 처리
# ============================================================
def _load_cache():
    if not os.path.exists(_CACHE_FILE):
        return None
    try:
        with open(_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        cached_at = datetime.fromisoformat(data["cached_at"])
        age_h = (datetime.now() - cached_at).total_seconds() / 3600
        if age_h > _CACHE_TTL_HOURS:
            return None
        return data["events"]
    except Exception:
        return None


def _save_cache(events: list):
    try:
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"cached_at": datetime.now().isoformat(), "events": events},
                      f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️  캐시 저장 실패: {e}")


# ============================================================
# 통합 진입점
# ============================================================
_EVENTS_2026_PATH = os.path.join(
    os.path.dirname(__file__), "csv", "daegu_events_2026.json"
)


def load_curated_events_2026() -> list:
    """팀원이 정리한 2026 행사 일정 JSON 로드 → _build_event 형식으로 변환."""
    import json
    if not os.path.exists(_EVENTS_2026_PATH):
        print(f"⚠️  2026 행사 JSON 없음: {_EVENTS_2026_PATH}")
        return []
    try:
        with open(_EVENTS_2026_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        print(f"⚠️  2026 행사 JSON 로드 실패: {e}")
        return []

    events = []
    for r in raw:
        try:
            ev = _build_event(
                name=r["name"],
                venue_name=r["venue"],
                event_date=r["event_date"],
                start_time=r.get("start_time", 14),
                end_time=r.get("end_time", 21),
                duration_days=r.get("duration_days", 1),
                description=r.get("description", ""),
            )
            ev["category"] = r.get("category", "festival")
            ev["source"] = "curated_2026"   # 출처 표시
            events.append(ev)
        except Exception as e:
            print(f"⚠️  행사 변환 실패 ({r.get('name')}): {e}")
    return events


def _normalize_event_key(name: str, date_str: str) -> tuple:
    """행사 중복 판정용 키. 이름 정규화 + 시작 년·월."""
    # 공백·년도·괄호 제거
    norm = re.sub(r"\s+", "", name)
    norm = re.sub(r"20\d{2}", "", norm)
    norm = re.sub(r"\(.*?\)", "", norm)
    norm = re.sub(r"제\d+회", "", norm)
    # 앞 6글자만 사용 (행사명 변형 흡수)
    return (norm[:6], date_str[:7])  # ("대구치맥페스", "2026-07")


def _merge_events(*event_lists: list) -> list:
    """여러 출처의 행사 목록 병합 + 중복 제거.
    같은 (이름 첫 6글자, 시작 년월) 조합이면 중복으로 보고 나중 출처를 우선.
    """
    merged = {}
    for events in event_lists:
        for e in events:
            key = _normalize_event_key(e.get("name", ""), e.get("event_date", ""))
            merged[key] = e   # 뒤에 오는 출처가 덮어씀
    return list(merged.values())


def get_all_events(tour_api_key: str = None, use_cache: bool = True) -> list:
    """
    삼성라이온즈 KBO 홈경기 + 큐레이션 JSON + daeguwhere.com 스크래핑.
    오늘 이후 일정만 날짜순 정렬. 24시간 파일 캐시.

    출처별 역할:
      - KBO: 자동 스크래핑 (월별 일정)
      - 큐레이션 JSON: 팀원이 수기 정리한 정확한 행사 (28건)
      - daeguwhere.com: 자동 스크래핑 (JSON-LD) — 오타·날짜 정정 + 누락 보완
    """
    if use_cache:
        cached = _load_cache()
        if cached is not None:
            print("📦 캐시에서 행사 데이터 로드")
            return cached

    today = date.today()
    year  = today.year

    print("🔄 KBO 삼성라이온즈 홈경기 수집 중...")
    kbo = get_kbo_home_games(year)
    print(f"   → {len(kbo)}경기 수집")

    print("🔄 2026 큐레이션 행사 일정 로드 중...")
    curated = load_curated_events_2026()
    print(f"   → {len(curated)}개 행사 로드")

    # daeguwhere 스크래핑 (네트워크 실패해도 전체 흐름 안 끊김)
    daeguwhere = []
    try:
        import fetch_daeguwhere as dw
        raw = dw.fetch_events_from_daeguwhere()
        formatted = dw.to_curated_format(raw)
        for r in formatted:
            try:
                ev = _build_event(
                    name=r["name"],
                    venue_name=r["venue"],
                    event_date=r["event_date"],
                    start_time=r["start_time"],
                    end_time=r["end_time"],
                    duration_days=r["duration_days"],
                )
                ev["category"] = r["category"]
                ev["source"] = "daeguwhere"
                ev["source_url"] = r.get("source_url", "")
                daeguwhere.append(ev)
            except Exception as e:
                print(f"   ⚠️  daeguwhere → event 변환 실패 ({r.get('name')}): {e}")
        print(f"   → {len(daeguwhere)}개 daeguwhere 행사 변환")
    except Exception as e:
        print(f"⚠️  daeguwhere 스크래핑 실패 (캐시·큐레이션은 정상): {e}")

    # 병합: daeguwhere가 마지막 → 같은 키면 daeguwhere가 우선 (오타 정정 효과)
    festivals = _merge_events(curated, daeguwhere)
    print(f"   → 병합 후 축제 {len(festivals)}건 (중복 제거)")

    all_events = kbo + festivals
    upcoming = [e for e in all_events if e["event_date"] >= today.strftime("%Y-%m-%d")]
    upcoming.sort(key=lambda e: e["event_date"])

    _save_cache(upcoming)
    return upcoming

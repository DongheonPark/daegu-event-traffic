"""
주차장 통합 모듈 — 3개 API 결합

[1] 한국교통안전공단 (data.go.kr 15099883) — 전국 주차장
    - PrkSttusInfo / PrkRealtimeInfo
    - Base: http://apis.data.go.kr/B553881/Parking
    - 2026-05-11: 여전히 백엔드 미응답 ("Error forwarding request") → 폴백 사용

[2] 대구 수성구 실시간 (data.go.kr 15141850) ✅ 작동
    - parkingLotInfo: 시설 정보 (좌표·총면수·운영시간)
    - parkingLotRtSttus: 실시간 현황 (mrgnXXX = 잔여 면수)
    - Base: https://apis.data.go.kr/3460000/ParkingLotInfoService
    - 매칭: prkPlceId 완전 일치 (info·rt 모두 329건, 100% 매칭 검증됨)

[3] 대구시 부설주차장 (data.go.kr 15108762) — 백엔드 장애 ("Unexpected errors")

행사장 좌표 기준 반경 1km 내 주차장 자동 매칭 + 실시간 가용 면수 표시.
KOTSA 실패 시 수성구 데이터로 자동 폴백.
"""

import os
import math
import requests
from typing import Optional

# ============================================================
# 공통 유틸
# ============================================================
def _key() -> str:
    return os.environ.get("DAEGU_API_KEY", "") or os.environ.get("TOUR_API_KEY", "")


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


# ============================================================
# [1] 한국교통안전공단 KOTSA 주차정보 (전국)
# ============================================================
_KOTSA_BASE = "http://apis.data.go.kr/B553881/Parking"
_kotsa_facility_cache: list = []   # 시설 정보 (큰 데이터, 캐시)


def kotsa_fetch_facilities(max_pages: int = 20) -> list:
    """
    전국 주차장 시설정보 일괄 조회 (페이지네이션 포함).
    각 항목: prk_center_id, prk_plce_nm, prk_plce_adres,
             prk_plce_entrc_la(위도), prk_plce_entrc_lo(경도), prk_cmprt_co(총면수)
    """
    if _kotsa_facility_cache:
        return _kotsa_facility_cache

    key = _key()
    if not key:
        return []

    all_items = []
    for page in range(1, max_pages + 1):
        try:
            resp = requests.get(
                f"{_KOTSA_BASE}/PrkSttusInfo",
                params={
                    "serviceKey": key,
                    "numOfRows":  1000,
                    "pageNo":     page,
                    "format":     2,   # JSON
                },
                timeout=15,
            )
            resp.raise_for_status()
            body = resp.json()
            items = body.get("PrkSttusInfo", [])
            if isinstance(items, dict):
                items = [items]
            if not items:
                break
            all_items.extend(items)
            total = int(body.get("totalCount", 0))
            if len(all_items) >= total or len(items) < 1000:
                break
        except Exception as e:
            print(f"⚠️  KOTSA 시설정보 조회 오류 (page {page}): {e}")
            break

    print(f"🅿️  KOTSA 주차장 시설정보 {len(all_items)}건 로드")
    _kotsa_facility_cache.extend(all_items)
    return all_items


def kotsa_fetch_realtime(prk_center_ids: list = None) -> dict:
    """
    실시간 주차 가용 면수.
    prk_center_ids 지정 시 해당만 필터링 (미지정 시 전체).
    Returns: {prk_center_id: (총면수, 가용면수)}
    """
    key = _key()
    if not key:
        return {}

    result = {}
    for page in range(1, 30):
        try:
            resp = requests.get(
                f"{_KOTSA_BASE}/PrkRealtimeInfo",
                params={
                    "serviceKey": key,
                    "numOfRows":  1000,
                    "pageNo":     page,
                    "format":     2,
                },
                timeout=15,
            )
            resp.raise_for_status()
            body = resp.json()
            items = body.get("PrkRealtimeInfo", [])
            if isinstance(items, dict):
                items = [items]
            if not items:
                break
            for it in items:
                pid = it.get("prk_center_id")
                if not pid:
                    continue
                if prk_center_ids and pid not in prk_center_ids:
                    continue
                result[pid] = (
                    int(it.get("pkfc_ParkingLots_total", 0) or 0),
                    int(it.get("pkfc_Available_ParkingLots_total", 0) or 0),
                )
            total = int(body.get("totalCount", 0))
            if (page - 1) * 1000 + len(items) >= total or len(items) < 1000:
                break
        except Exception as e:
            print(f"⚠️  KOTSA 실시간 조회 오류 (page {page}): {e}")
            break

    return result


def get_nearby_parks(lat: float, lon: float, radius_m: int = 1000,
                     include_realtime: bool = True) -> list:
    """
    행사장 좌표 기준 반경 내 주차장 검색 + 실시간 가용 면수.
    1순위: KOTSA 전국 주차장 (15099883)
    2순위: 수성구 공영주차장 (15141850) — KOTSA 결과 비면 폴백
    Returns: [{name, addr, lat, lon, capacity, dist_m, available, total, source}, ...]
             거리순 정렬.
    """
    facilities = kotsa_fetch_facilities()
    nearby = []
    for f in facilities:
        try:
            plat = float(f["prk_plce_entrc_la"])
            plon = float(f["prk_plce_entrc_lo"])
        except (KeyError, ValueError, TypeError):
            continue
        d = _haversine_m(lat, lon, plat, plon)
        if d <= radius_m:
            nearby.append({
                "id":       f.get("prk_center_id", ""),
                "name":     f.get("prk_plce_nm", ""),
                "addr":     f.get("prk_plce_adres", ""),
                "lat":      plat,
                "lon":      plon,
                "capacity": int(f.get("prk_cmprt_co", 0) or 0),
                "dist_m":   round(d),
            })
    nearby.sort(key=lambda x: x["dist_m"])

    # 실시간 정보 결합
    if include_realtime and nearby:
        ids = [p["id"] for p in nearby if p["id"]]
        rt = kotsa_fetch_realtime(ids)
        for p in nearby:
            if p["id"] in rt:
                total, available = rt[p["id"]]
                p["total"]     = total
                p["available"] = available
                p["occupancy"] = round((total - available) / total * 100) if total > 0 else None
            else:
                p["total"]     = None
                p["available"] = None
                p["occupancy"] = None

    # KOTSA 결과 비면 수성구 폴백
    if not nearby:
        suseong = get_suseong_parks(lat, lon, radius_m, include_realtime)
        for p in suseong:
            p["source"] = "suseong"
        return suseong

    for p in nearby:
        p.setdefault("source", "kotsa")
    return nearby


def total_capacity_near(lat: float, lon: float, radius_m: int = 1000) -> Optional[int]:
    """행사장 반경 내 주차 총 면수 합계."""
    parks = get_nearby_parks(lat, lon, radius_m, include_realtime=False)
    if not parks:
        return None
    return sum(p["capacity"] for p in parks)


# 영향권 경계 (회의 결정 사항)
ZONE_CORE_M      = 500    # 핵심영향권: 도보
ZONE_EXTENDED_M  = 800    # 확장영향권: 도보 또는 버스
ZONE_AUXILIARY_M = 1500   # 보조영향권: 버스·택시


# 좌표 단위 zone 결과 캐시 — 같은 행사장 재진입 시 외부 API 호출 0
# 키: (round(lat, 4), round(lon, 4), include_realtime)
_zone_cache: dict = {}


def get_parks_by_zone(lat: float, lon: float,
                      include_realtime: bool = True) -> dict:
    """행사장 좌표 기준 3단계 영향권으로 분류.
    소스 우선순위: 대구시 통합(dg_pis) → KOTSA → 수성구 폴백.
    소스 간 중복은 좌표 50m 이내로 판단해 제거.
    Returns: {
        "core":      [...],   #   0 ~ 500m
        "extended":  [...],   # 500 ~ 800m
        "auxiliary": [...],   # 800 ~ 1500m
        "total":     N,       # 전체 주차장 수
    }
    """
    cache_key = (round(lat, 4), round(lon, 4), include_realtime)
    if cache_key in _zone_cache:
        return _zone_cache[cache_key]

    # 1) 대구시 통합 시스템 (가장 신뢰)
    dg_parks = get_dg_pis_parks(lat, lon, radius_m=ZONE_AUXILIARY_M,
                                include_realtime=include_realtime)
    # 2) 기존 KOTSA + 수성구 폴백
    kt_parks = get_nearby_parks(lat, lon, radius_m=ZONE_AUXILIARY_M,
                                include_realtime=include_realtime)

    # 좌표 50m 이내 중복 제거 (dg_pis 우선)
    merged = list(dg_parks)
    for k in kt_parks:
        dup = False
        for d in dg_parks:
            if _haversine_m(k["lat"], k["lon"], d["lat"], d["lon"]) < 50:
                dup = True
                break
        if not dup:
            merged.append(k)
    merged.sort(key=lambda x: x["dist_m"])

    zones = {"core": [], "extended": [], "auxiliary": []}
    for p in merged:
        d = p["dist_m"]
        if d <= ZONE_CORE_M:
            p["zone"] = "core"
            zones["core"].append(p)
        elif d <= ZONE_EXTENDED_M:
            p["zone"] = "extended"
            zones["extended"].append(p)
        else:
            p["zone"] = "auxiliary"
            zones["auxiliary"].append(p)
    zones["total"] = len(merged)
    _zone_cache[cache_key] = zones
    return zones


# ============================================================
# [3] 대구시 통합 주차정보시스템 (pis.daegu.go.kr)
# ============================================================
# 환경변수로 두 키를 분리 보관 (정보조회·실시간 혼잡도)
#   DAEGU_PARKING_INFO_KEY    — 주차장 정보 (위치·면수·운영시간·요금)
#   DAEGU_PARKING_RT_KEY      — 실시간 주차장 혼잡도
# pis.daegu.go.kr 자체 API (data.go.kr 아님)
_DG_PIS_BASE      = "https://pis.daegu.go.kr/api/serviceApply"
_DG_PIS_INFO_URL  = f"{_DG_PIS_BASE}/prkInfo"        # 주차장 정보 조회
_DG_PIS_RT_URL    = f"{_DG_PIS_BASE}/rltmPrkInfo"    # 실시간 주차장 혼잡도
_dg_pis_info_cache: list = []


def _dg_pis_call(url: str, key: str, params: dict, timeout: int = 30) -> Optional[dict]:
    """pis.daegu.go.kr API 호출 (공식 매뉴얼 인증 방식).
    인증: Authentication 헤더에 키 값 그대로 (Bearer 접두사 없음).
    """
    try:
        r = requests.get(
            url,
            params=params,
            headers={
                "Authentication": key,
                "Accept": "application/json;charset=UTF-8",
            },
            timeout=timeout,
        )
        if r.status_code != 200:
            print(f"⚠️  PIS API {r.status_code}: {r.text[:200]}")
            return None
        return r.json()
    except Exception as e:
        print(f"⚠️  PIS API 호출 오류: {e}")
        return None


def _dg_pis_info_key() -> str:
    return os.environ.get("DAEGU_PARKING_INFO_KEY", "").strip()


def _dg_pis_rt_key() -> str:
    return os.environ.get("DAEGU_PARKING_RT_KEY", "").strip()


def _extract_items(data: dict) -> list:
    """PIS 응답에서 data 배열 추출."""
    if not data:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("data", []) or []
    return []


def _paginate(url: str, key: str, per_page: int = 100, max_pages: int = 50) -> list:
    """PIS API 페이지네이션 일괄 수집."""
    all_items = []
    for page in range(1, max_pages + 1):
        data = _dg_pis_call(url, key,
                            {"pageNo": page, "numOfRows": per_page},
                            timeout=30)
        if not data:
            break
        items = _extract_items(data)
        if not items:
            break
        all_items.extend(items)
        tot_pages = data.get("totPageCnt") if isinstance(data, dict) else None
        if tot_pages and page >= tot_pages:
            break
        if len(items) < per_page:
            break
    return all_items


def _flatten_prk_info(entry: dict) -> dict:
    """prkInfo API 응답 entry (4개 sub-dict)를 평탄화.
    entry = {prkInfo, prkFcltInfo, prkOperInfo, prkZoneInfoList, ...}
    → 한 dict로 합쳐서 매칭·표시 쉽게.
    """
    if not isinstance(entry, dict):
        return {}
    flat = {}
    for sub_key in ("prkInfo", "prkFcltInfo", "prkOperInfo"):
        sub = entry.get(sub_key, {})
        if isinstance(sub, dict):
            flat.update(sub)
    # 리스트 필드는 그대로 보존
    for list_key in ("prkZoneInfoList", "prkDscntInfoList", "prkThemaInfoList"):
        if list_key in entry:
            flat[list_key] = entry[list_key]
    return flat


def dg_pis_fetch_info() -> list:
    """대구시 통합 주차정보시스템 — 주차장 정보 조회 (pis.daegu.go.kr/api/serviceApply/prkInfo).
    응답 구조: data[].{prkInfo, prkFcltInfo, prkOperInfo, prkZoneInfoList, ...}
    → 평탄화 후 캐시.
    """
    global _dg_pis_info_cache
    if _dg_pis_info_cache:
        return _dg_pis_info_cache

    key = _dg_pis_info_key()
    if not key:
        return []

    raw_items = _paginate(_DG_PIS_INFO_URL, key, per_page=500, max_pages=10)
    _dg_pis_info_cache = [_flatten_prk_info(e) for e in raw_items if e]
    if _dg_pis_info_cache:
        print(f"🅿️  대구시 통합 주차장 정보 API: {len(_dg_pis_info_cache):,}건 로드")
    else:
        print("⚠️  대구시 통합 주차장 정보 API 빈 응답 — 정적 CSV 폴백 사용")
    return _dg_pis_info_cache


def dg_pis_fetch_realtime() -> dict:
    """대구시 통합 주차정보시스템 — 실시간 혼잡도.
    응답 구조: data[].rltmPrkInfo.{pkltId, prkCnfSttsCd, totPrkNocmprt, totRmndPrkNocmprt}
    Returns: {pkltId: {"total": N, "available": M, "status": "여유/보통/혼잡"}}
    """
    key = _dg_pis_rt_key()
    if not key:
        return {}

    items = _paginate(_DG_PIS_RT_URL, key, per_page=500, max_pages=10)
    rt_map = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        # entry는 {rltmPrkInfo: {...}, prkAreaList: [...], ...}
        info = entry.get("rltmPrkInfo", entry)
        pid = info.get("pkltId") or info.get("prkCd") or info.get("주차장코드")
        if not pid:
            continue
        try:
            total = int(info.get("totPrkNocmprt") or info.get("총면수") or 0)
            avail = int(info.get("totRmndPrkNocmprt") or info.get("잔여면수") or 0)
        except (TypeError, ValueError):
            continue
        rt_map[str(pid)] = {
            "total":     total,
            "available": avail,
            "status":    info.get("prkCnfSttsCd", ""),  # "여유(점유 50%미만)" 등
        }
    if rt_map:
        print(f"🅿️  대구시 실시간 혼잡도: {len(rt_map):,}건")
    return rt_map


_DG_PIS_STATIC_PATH = "csv/대구광역시_통합주차정보_20250901.csv"
_dg_pis_static_cache = None


def dg_pis_load_static() -> list:
    """대구시 통합 주차정보 정적 CSV (2,218개) — API 응답 대기 없이 즉시 사용.
    실시간 잔여석은 제공 안 됨 (정적 데이터)지만 위치·면수·요금 등 풍부.
    """
    global _dg_pis_static_cache
    if _dg_pis_static_cache is not None:
        return _dg_pis_static_cache
    if not os.path.exists(_DG_PIS_STATIC_PATH):
        _dg_pis_static_cache = []
        return _dg_pis_static_cache
    try:
        import pandas as pd
        df = pd.read_csv(_DG_PIS_STATIC_PATH, encoding="cp949")
        _dg_pis_static_cache = df.to_dict("records")
        print(f"🅿️  대구시 통합 주차장 정적 데이터 {len(_dg_pis_static_cache):,}건 로드")
        return _dg_pis_static_cache
    except Exception as e:
        print(f"⚠️  대구시 통합 주차장 정적 로드 오류: {e}")
        _dg_pis_static_cache = []
        return _dg_pis_static_cache


def get_dg_pis_parks(lat: float, lon: float, radius_m: int = 1500,
                     include_realtime: bool = True) -> list:
    """대구시 통합 주차정보시스템 — API 우선, 실패 시 정적 CSV로 폴백.
    좌표 기준 반경 내 주차장 + 실시간 혼잡도(API 제공 시).
    """
    info_items = dg_pis_fetch_info()
    if not info_items:
        # API 실패 시 정적 CSV 사용
        info_items = dg_pis_load_static()
    if not info_items:
        return []

    nearby = []
    for f in info_items:
        # 위경도 — pis API: lat/lot, 정적 CSV: 위도/경도
        plat = (f.get("lat") or f.get("la") or f.get("위도")
                or f.get("prkPlceEntrcLa") or f.get("prkPlceLa"))
        plon = (f.get("lot") or f.get("lo") or f.get("경도") or f.get("lon")
                or f.get("prkPlceEntrcLo") or f.get("prkPlceLo"))
        try:
            plat = float(plat)
            plon = float(plon)
        except (TypeError, ValueError):
            continue

        d = _haversine_m(lat, lon, plat, plon)
        if d > radius_m:
            continue

        cap = (f.get("prkNoCmprt") or f.get("prkNocmprt")
               or f.get("prkCmprtCo") or f.get("총면수")
               or f.get("주차구획수") or f.get("일반(면수)") or 0)
        try:
            cap_int = int(cap) if str(cap).strip() not in ("", "nan", "None") else 0
        except (ValueError, TypeError):
            cap_int = 0
        nearby.append({
            "id":       str(f.get("pkltId") or f.get("prkCd")
                            or f.get("prkPlceId") or f.get("주차장코드")
                            or f.get("연번") or ""),
            "name":     str(f.get("pkltNm") or f.get("prkPlceNm")
                            or f.get("주차장명") or f.get("name") or ""),
            "addr":     str(f.get("roadNmAddr") or f.get("lotnoAddr")
                            or f.get("locplcAddr") or f.get("주소")
                            or f.get("지번주소") or ""),
            "lat":      plat,
            "lon":      plon,
            "capacity": cap_int,
            "dist_m":   round(d),
            "source":   "dg_pis",
            # 추가 필드 (pis API + 정적 CSV 공통)
            "type":     str(f.get("pkltSeCd") or f.get("주차장구분") or ""),
            "subtype":  str(f.get("pkltTypeCd") or f.get("주차장유형") or ""),
            "fee":      str(f.get("crgLevySeNm") or f.get("요금부과구분명") or ""),
            "manager":  str(f.get("mngInstNm") or f.get("관리기관명") or ""),
            "tel":      str(f.get("telno") or ""),
            "hourly_fee": f.get("gnrlOneHrCrg") or f.get("거주자주간요금") or "",
            "rt_enabled": f.get("sysgrpyYn") == "Y",  # 실시간 정보 제공 여부
        })
    nearby.sort(key=lambda x: x["dist_m"])

    if include_realtime and nearby:
        rt = dg_pis_fetch_realtime()
        for p in nearby:
            r = rt.get(p["id"])
            if r:
                total = r["total"] if r["total"] > 0 else p["capacity"]
                p["total"]     = total
                p["available"] = r["available"]
                p["occupancy"] = (round((total - r["available"]) / total * 100)
                                  if total > 0 else None)
                p["status_kor"] = r.get("status", "")
            else:
                p["total"]     = None
                p["available"] = None
                p["occupancy"] = None
                p["status_kor"] = ""

    return nearby


# ============================================================
# [2] 대구 수성구 실시간 주차장
# ============================================================
_SUSEONG_BASE = "https://apis.data.go.kr/3460000/ParkingLotInfoService"


def suseong_fetch_realtime() -> list:
    """
    수성구 주차장 실시간 현황.
    응답 필드는 활성화 후 응답 보고 보정 필요 (PDF에는 명시 안 됨).
    """
    key = _key()
    if not key:
        return []
    try:
        resp = requests.get(
            f"{_SUSEONG_BASE}/parkingLotRtSttus",
            params={
                "serviceKey": key,
                "numOfRows":  500,
                "pageNo":     1,
                "type":       "json",
            },
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json().get("response", {}).get("body", {})
        items = body.get("items", [])
        if isinstance(items, dict):
            items = items.get("item", [])
        return items if isinstance(items, list) else [items]
    except Exception as e:
        print(f"⚠️  수성구 실시간 조회 오류: {e}")
        return []


def suseong_fetch_info() -> list:
    """수성구 주차장 정보 (위치·면수)."""
    key = _key()
    if not key:
        return []
    try:
        resp = requests.get(
            f"{_SUSEONG_BASE}/parkingLotInfo",
            params={
                "serviceKey": key,
                "numOfRows":  500,
                "pageNo":     1,
                "type":       "json",
            },
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json().get("response", {}).get("body", {})
        items = body.get("items", [])
        if isinstance(items, dict):
            items = items.get("item", [])
        return items if isinstance(items, list) else [items]
    except Exception as e:
        print(f"⚠️  수성구 정보 조회 오류: {e}")
        return []


_suseong_cache: list = []


def get_suseong_parks(lat: float, lon: float, radius_m: int = 1000,
                      include_realtime: bool = True) -> list:
    """
    수성구 공영주차장 — 반경 내 검색 + 실시간 잔여 면수.
    info와 rt를 prkPlceId(완전 일치)로 매칭.
    Returns: [{id, name, addr, lat, lon, capacity, dist_m, total, available, occupancy}, ...]
    """
    global _suseong_cache
    if not _suseong_cache:
        _suseong_cache = suseong_fetch_info()
        if _suseong_cache:
            print(f"🅿️  수성구 주차장 정보 {len(_suseong_cache)}건 로드")
    info_items = _suseong_cache

    nearby = []
    for f in info_items:
        try:
            plat = float(f.get("prkPlceLa") or f.get("prkPlceEntrcLa"))
            plon = float(f.get("prkPlceLo") or f.get("prkPlceEntrcLo"))
        except (TypeError, ValueError):
            continue
        d = _haversine_m(lat, lon, plat, plon)
        if d <= radius_m:
            nearby.append({
                "id":       f.get("prkPlceId", ""),
                "name":     f.get("prkPlceNm", ""),
                "addr":     f.get("locplcAddr", ""),
                "lat":      plat,
                "lon":      plon,
                "capacity": int(f.get("prkCmprtCo") or f.get("parkngCo") or 0),
                "dist_m":   round(d),
            })
    nearby.sort(key=lambda x: x["dist_m"])

    if include_realtime and nearby:
        rt_items = suseong_fetch_realtime()
        # ID → (총, 잔여) 매핑 (info·rt 모두 동일 prkPlceId 사용)
        rt_map = {}
        for r in rt_items:
            pid = r.get("prkPlceId", "")
            if not pid:
                continue
            total = int(r.get("parkngCo") or 0)
            avail = int(r.get("mrgnParkngCo") or 0)
            rt_map[pid] = (total, avail)

        for p in nearby:
            if p["id"] in rt_map:
                total, avail = rt_map[p["id"]]
                p["total"]     = total if total > 0 else p["capacity"]
                p["available"] = avail
                p["occupancy"] = (
                    round((p["total"] - avail) / p["total"] * 100)
                    if p["total"] > 0 else None
                )
            else:
                p["total"]     = None
                p["available"] = None
                p["occupancy"] = None

    return nearby

"""
2025년 대구광역시 교통관련 기초조사 (시 공식 보고서) 데이터 모듈

조회 가능 항목:
 - 간선도로 20곳 첨두시 통행량 + 12시간 분포 (표 3-12, 3-20)
 - 교차로 46곳 첨두시 통행량 + 6시간 분포 (표 3-13)
 - 시 경계 24시간 시간대별 분포 (표 3-18)
 - 도로 카운터 기반 차종 구성비 (표 3-14~17) — KT 분담률 교차검증용

활용:
 - 방안 A: 행사장 인근 간선도로의 평소 시간대별 통행량 + 행사 추가 차량 추정
 - 방안 B: 행사장 인근 교차로의 평소 첨두율 + 행사로 인한 첨두 변화
 - 방안 C: 도로 카운터의 승용차 비율 vs KT 분담률의 자동차 비율 교차검증
 - 방안 D: 시간대별 곡선 보간 모델 검증용 reference distribution
"""

import os
import json
from typing import Optional

_PATH = os.path.join(os.path.dirname(__file__), "csv", "traffic_baseline.json")

_cache: Optional[dict] = None


def load() -> dict:
    """traffic_baseline.json 로드 (모듈 캐시)."""
    global _cache
    if _cache is not None:
        return _cache
    if not os.path.exists(_PATH):
        print(f"⚠️  교통량 기초조사 데이터 없음: {_PATH}")
        _cache = {}
        return _cache
    with open(_PATH, encoding="utf-8") as f:
        _cache = json.load(f)
    print(f"🚗 교통량 기초조사 로드 (간선도로 {len(_cache.get('arterial_roads', []))}곳, "
          f"교차로 {len(_cache.get('intersections', []))}곳)")
    return _cache


# ─── 조회 헬퍼 ─────────────────────────────────────────
def get_arterial_by_name(name: str) -> Optional[dict]:
    """간선도로명 부분 매칭 (예: '달구벌대로' → 첫 번째 매칭)."""
    if not name:
        return None
    data = load()
    for r in data.get("arterial_roads", []):
        if name in r["name"] or r["name"] in name:
            return r
    return None


def get_intersection_by_name(name: str) -> Optional[dict]:
    """교차로명 부분 매칭."""
    if not name:
        return None
    data = load()
    for x in data.get("intersections", []):
        if name in x["name"] or x["name"] in name:
            return x
    return None


def get_arterial_hourly(hour: int) -> Optional[dict]:
    """간선도로 시 전체의 그 시간대 통행량 (양방향/도심→외곽/외곽→도심)."""
    data = load()
    for row in data.get("arterial_hourly_total", []):
        if row["hour"] == hour:
            return row
    return None


def get_city_boundary_hourly(hour: int) -> Optional[dict]:
    """시 경계의 그 시간대 통행량."""
    data = load()
    for row in data.get("city_boundary_hourly", []):
        if row["hour"] == hour:
            return row
    return None


def vehicle_composition(category: str = "arterial") -> dict:
    """도로 카운터 기반 차종 구성비 (%).
    category: city_boundary / bridge / arterial / intersection
    """
    return load().get("vehicle_composition_pct", {}).get(category, {})


# ─── 분석 함수 ─────────────────────────────────────────
def estimate_road_load(arterial_name: str, hour: int) -> Optional[dict]:
    """간선도로 + 시각의 평소 시간대 통행량 추정 (실측 비례 분배).

    PDF에는 '간선도로 전체 시간대 분포'(표 3-20)와 '각 도로 12시간 총량'(표 3-12)만 있고,
    각 도로의 시간대별 실측은 없음. 두 데이터를 결합해 도로별 시간대 추정값을 산출.

    estimated = road_12h_total × (hour_total / sum_of_hour_totals)
    """
    road = get_arterial_by_name(arterial_name)
    if not road:
        return None

    data = load()
    hourly_all = data.get("arterial_hourly_total", [])
    if not hourly_all:
        return None

    sum_total = sum(h["both"] for h in hourly_all)
    target = next((h for h in hourly_all if h["hour"] == hour), None)
    if not target or sum_total == 0:
        return None

    proportion = target["both"] / sum_total
    estimated = round(road["daily_12h"] * proportion)

    return {
        "road":            road["name"],
        "section":         road["section"],
        "lanes":           road["lanes"],
        "hour":            hour,
        "estimated":       estimated,
        "daily_12h_total": road["daily_12h"],
        "peak_count":      road["peak_count"],
        "peak_pct":        road["peak_pct"],
        "proportion_of_day": round(proportion * 100, 2),
        "source":          "2025년 대구 교통관련 기초조사 (표 3-12·3-20 비례 분배)",
    }


def estimate_event_vehicles(visitors: int, car_share: float,
                            event_duration_h: float,
                            avg_occupancy: float = 1.3) -> int:
    """행사로 발생하는 추가 차량 대수/시 추정.

    visitors × car_share ÷ avg_occupancy ÷ event_duration
    = (방문객 × 자동차 분담률) / 평균 탑승인원 / 행사 시간

    avg_occupancy 1.3은 한국 통근·여가 평균값 (KTSO 통계 기준).
    """
    if visitors <= 0 or car_share <= 0 or event_duration_h <= 0:
        return 0
    return round(visitors * car_share / max(1.0, avg_occupancy) / event_duration_h)


def road_load_summary(arterial_name: str, hour: int,
                       event_visitors: int = 0,
                       car_share: float = 0.0,
                       event_duration_h: float = 3.0) -> Optional[dict]:
    """도로 부하 카드용 종합 정보 — baseline + 행사 추가 + 비율."""
    base = estimate_road_load(arterial_name, hour)
    if not base:
        return None
    extra = estimate_event_vehicles(event_visitors, car_share, event_duration_h)
    increase_pct = round(extra / base["estimated"] * 100, 1) if base["estimated"] else 0
    return {
        **base,
        "event_extra":   extra,
        "increase_pct":  increase_pct,
        "total":         base["estimated"] + extra,
    }


def intersection_event_impact(intersection_name: str,
                               event_visitors: int = 0,
                               car_share: float = 0.0,
                               event_duration_h: float = 3.0) -> Optional[dict]:
    """교차로 첨두율 + 행사 추가로 인한 첨두 영향 추정."""
    inter = get_intersection_by_name(intersection_name)
    if not inter:
        return None
    extra = estimate_event_vehicles(event_visitors, car_share, event_duration_h)
    new_peak = inter["peak_count"] + extra
    # 6시간 총량은 행사 시간만큼 증가 — 단순화하여 동일 분모로 첨두율만 비교
    new_peak_pct = round(new_peak / (inter["daily_6h"] + extra * event_duration_h) * 100, 2)
    return {
        "intersection":   inter["name"],
        "baseline_peak":  inter["peak_count"],
        "baseline_pct":   inter["peak_pct"],
        "event_extra":    extra,
        "estimated_peak": new_peak,
        "estimated_pct":  new_peak_pct,
        "daily_6h":       inter["daily_6h"],
        "source":         "2025년 대구 교통관련 기초조사 (표 3-13)",
    }


def normalized_arterial_distribution() -> dict:
    """간선도로 시간대 분포를 첨두=1.0으로 정규화 (방안 D: 곡선 검증용).
    Returns: {hour: ratio_to_peak}
    """
    data = load()
    rows = data.get("arterial_hourly_total", [])
    if not rows:
        return {}
    peak = max(r["both"] for r in rows)
    return {r["hour"]: round(r["both"] / peak, 3) for r in rows}


def normalized_city_boundary_distribution() -> dict:
    """시 경계 24시간 분포 정규화 (첨두=1.0)."""
    data = load()
    rows = data.get("city_boundary_hourly", [])
    if not rows:
        return {}
    peak = max(r["both"] for r in rows)
    return {r["hour"]: round(r["both"] / peak, 3) for r in rows}

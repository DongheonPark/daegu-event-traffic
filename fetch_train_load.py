"""
차편 내 누적 적재 인원 추정 (in-train load).

OD(Origin-Destination) 데이터 없이 역별 boarding/alighting을 노선 순서대로
누적해 차편 안 동시 적재 인원을 추정한다.

# 방법
1. 노선의 station_id 오름차순(DOWN) 또는 내림차순(UP)으로 역 정렬
2. 각 역의 (boarding, alighting) 양방향 합산 데이터를 단방향 절반(B/2, A/2)으로 분배
3. 단방향 차편 수로 나눠 차편당 boarding/alighting 산출
4. 누적: load[i] = max(0, load[i-1] + per_train_board - per_train_alight)
5. UP 방향은 역순으로 동일 계산

# 한계
- 양방향 절반 가정 — 첨두 시간 방향 비대칭(아침 = 시내방향)을 무시
- OD 매트릭스 없어서 진짜 이동 패턴은 모름. 그러나 in-train 적재의 **상한·하한 추정**은 신뢰
- 환승역(반월당 등)은 boarding 데이터가 두 호선 합산 → 호선당 균등 분할

# 캐시
(line, direction, hour, day_type) 단위로 노선 전체를 한 번에 계산해 dict 캐시.
역 N개의 누적 계산은 O(N) — 첫 호출만 비용 발생.
"""

import fetch_events as fe
import fetch_subway_schedule as fss


# 노선별 도심역 — 양방향 통근의 흡인점
# 도심까지 = 모이는 흐름 (alighting decay 작음 — 차편에 사람 남음)
# 도심 이후 = 빠지는 흐름 (alighting 그대로 적용 — 차편 비워짐)
_LINE_CENTER = {
    1: "반월당",      # 1·2호선 환승, 1호선 ID 0131
    2: "반월당",      # 2호선 ID 0231
    3: "청라언덕",    # 2·3호선 환승, 3호선 ID 0327
}

# 도심 진입 구간 alighting 감쇠 — 진입 구간은 '모이는 흐름'이라 하차가 적다.
# 0.3: 진입 구간에서 내리는 사람이 적어 차편에 누적이 잘 쌓이도록 보정.
ALIGHT_DECAY_INBOUND  = 0.3   # 도심 진입 (모이는 흐름)
ALIGHT_DECAY_OUTBOUND = 1.0   # 도심 진출 (빠지는 흐름)

# 노선·방향·시간·요일 → {역명: 차편당 적재 추정}
_cache: dict = {}


def _line_stations_ordered(line: int, direction: str) -> list:
    """노선의 역을 station_id 순으로 정렬.
    DOWN = 오름차순 (대구 1호선 설화명곡 → 안심)
    UP   = 내림차순 (안심 → 설화명곡)
    """
    stations = [s for s in fe.load_subway_stations_for_map() if s["line"] == line]
    stations.sort(key=lambda s: int(s["id"]))
    if direction.upper() == "UP":
        stations.reverse()
    return stations


def _trains_at_hour(trains: list, hour: int) -> int:
    """schedule API 응답 trains에서 그 시간대 차편 수."""
    h_str = str(hour)
    h_pad = f"{hour:02d}"
    return sum(1 for t in trains
               if isinstance(t.get("time"), str)
               and (t["time"].startswith(f"{h_str}:") or t["time"].startswith(f"{h_pad}:")))


def _hourly_station_avg(df, col_map, hour: int, day_kor: str = "평일") -> dict:
    """그 시각 모든 역의 평균 (boarding, alighting). 요일 필터링 적용.
    Returns: {역명: (boarding, alighting)}
    """
    import pandas as pd
    station_col = col_map["station"]
    hour_col = col_map["hour"]
    b_col = col_map["boarding"]
    a_col = col_map["alighting"]

    rows = df[df[hour_col] == hour]
    if rows.empty:
        return {}

    # 평일 필터링 — '년/월/일' 컬럼 활용. 없으면 전체 사용.
    if {"년", "월", "일"}.issubset(rows.columns):
        dt = pd.to_datetime(
            rows[["년", "월", "일"]].rename(columns={"년": "year", "월": "month", "일": "day"}),
            errors="coerce",
        )
        wd = dt.dt.weekday   # 0=월 ... 6=일
        if day_kor == "평일":
            rows = rows[wd < 5]
        elif day_kor in ("토요일", "토"):
            rows = rows[wd == 5]
        elif day_kor in ("일요일", "일", "공휴일", "휴일"):
            rows = rows[wd == 6]
        if rows.empty:
            return {}

    grouped = rows.groupby(station_col).agg(
        boarding=(b_col, "mean"),
        alighting=(a_col, "mean"),
    ).reset_index()
    return {row[station_col]: (float(row["boarding"]), float(row["alighting"]))
            for _, row in grouped.iterrows()}


def compute_line_load(df, col_map, line: int, direction: str,
                       hour: int, day_kor: str = "평일") -> dict:
    """노선·방향·시각의 모든 역 차편당 적재 추정 dict. 캐시됨.

    Returns:
        {역명: round(per_train_load, 1)}
    """
    cache_key = (line, direction.upper(), hour, day_kor)
    if cache_key in _cache:
        return _cache[cache_key]

    # 1) 그 시각 모든 역의 boarding/alighting 평균 (요일 필터링)
    ba = _hourly_station_avg(df, col_map, hour, day_kor)
    if not ba:
        _cache[cache_key] = {}
        return {}

    # 2) 노선 역 순서
    ordered = _line_stations_ordered(line, direction)
    if not ordered:
        _cache[cache_key] = {}
        return {}

    # 3) 단방향 차편 수 — 첫 역 schedule API에서 그 시간대 차편 수
    first_stn = ordered[0]["name"]
    sched = fss.fetch_schedule(first_stn, line, direction.upper(), "WEEKDAY")
    if sched and sched.get("trains"):
        trains_per_hr = max(1, _trains_at_hour(sched["trains"], hour))
    else:
        # 폴백: 시간대별 평균 운행 (출퇴근 12편, 일반 8편)
        trains_per_hr = 12 if hour in (7, 8, 17, 18) else 8

    # 4) 누적 적재 — 도심 진입 구간(inbound) / 진출 구간(outbound) 분기
    center_name = _LINE_CENTER.get(line)
    center_idx = next((i for i, s in enumerate(ordered)
                       if s["name"] == center_name), len(ordered) // 2)

    load = 0.0
    result = {}
    for idx, s in enumerate(ordered):
        # B/A 조회 — 평일 시간대 평균.
        # 환승역(반월당·명덕·청라언덕)은 승하차 데이터에 '역명+호선번호'로
        # 분리 저장됨 (반월당1=1호선, 반월당2=2호선). 짧은 이름으로 못 찾으면
        # 호선번호를 붙여 재조회 — 누락 시 환승 허브가 0 처리돼 큰 과소추정.
        b, a = ba.get(s["name"], (0.0, 0.0))
        if b == 0 and a == 0:
            b, a = ba.get(f"{s['name']}{line}", (0.0, 0.0))
        if b == 0 and a == 0 and s.get("name_full"):
            b, a = ba.get(s["name_full"], (0.0, 0.0))

        # 단방향 추정 (양방향의 절반)
        b_dir = b / 2.0
        a_dir = a / 2.0

        # 차편당 boarding / alighting
        per_b = b_dir / trains_per_hr
        per_a = a_dir / trains_per_hr

        # 누적 — 도심 전(inbound)은 alighting decay 작게, 도심 후(outbound)는 그대로
        decay = ALIGHT_DECAY_INBOUND if idx <= center_idx else ALIGHT_DECAY_OUTBOUND
        load = max(0.0, load + per_b - per_a * decay)
        result[s["name"]] = round(load, 1)

    _cache[cache_key] = result
    return result


def get_in_train_load(df, col_map, stn: str, line: int, direction: str,
                     hour: int, day_kor: str = "평일") -> float:
    """특정 역 정차 후(승하차 완료) 차편 안 추정 인원.
    역명 매칭은 정확 → 부분 매칭 순서로 시도.
    """
    loads = compute_line_load(df, col_map, line, direction, hour, day_kor)
    if stn in loads:
        return loads[stn]
    # 부분 매칭 (예: "동대구" 호출 → "동대구역" 결과)
    for k, v in loads.items():
        if stn in k or k in stn:
            return v
    return 0.0


def get_in_train_load_smooth(df, col_map, stn: str, line: int, direction: str,
                              hour: int, minute: int, day_kor: str = "평일") -> float:
    """분 단위 보간 — h시와 h+1시 적재값을 코사인 S-커브로 부드럽게 연결."""
    import math
    load_h = get_in_train_load(df, col_map, stn, line, direction, hour, day_kor)
    if minute == 0 or hour >= 23:
        return load_h
    load_next = get_in_train_load(df, col_map, stn, line, direction, hour + 1, day_kor)
    r = minute / 60.0
    r_smooth = 0.5 - 0.5 * math.cos(math.pi * r)  # 0~1, S-curve
    return load_h + (load_next - load_h) * r_smooth

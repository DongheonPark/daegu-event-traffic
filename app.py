from flask import Flask, render_template, abort, jsonify
from datetime import datetime
from typing import Optional
import sys
import os

# 카카오맵 JavaScript 키 (도메인 제한이 보호 역할이라 공개 OK)
KAKAO_JS_KEY = "2501d7e3c059ecbaf3ba03fc301a56e2"

# CLI 키 인자 → 환경변수 (로컬 실행용: python3 app.py <data.go.kr 키>)
# 배포 환경(gunicorn)은 sys.argv가 'app:app' 등이므로, 키 형태(긴 hex)일 때만 적용.
# 배포 시엔 WEATHER_API_KEY·DAEGU_API_KEY·TOUR_API_KEY를 환경변수로 직접 설정.
if (len(sys.argv) > 1 and len(sys.argv[1]) >= 32
        and all(c in "0123456789abcdefABCDEF" for c in sys.argv[1])):
    _key = sys.argv[1]
    os.environ.setdefault("WEATHER_API_KEY", _key)
    os.environ.setdefault("DAEGU_API_KEY", _key)
    os.environ.setdefault("TOUR_API_KEY", _key)

import daegu_event_traffic as det
import fetch_events as fe
import fetch_subway_schedule as fss
import fetch_bus as fb

app = Flask(__name__)

# 서버 시작 시 지하철 데이터 로드 (폴더 우선, 없으면 단일 CSV)
_SUBWAY_DATA_PATH = (
    "csv/역별일별시간별승하차인원현황20250531~20260228"
    if os.path.isdir("csv/역별일별시간별승하차인원현황20250531~20260228")
    else "csv/daegu_subway.csv"
)
_df, _col_map = det.load_subway_data(_SUBWAY_DATA_PATH)

# VENUE_DB 검증 (역명 존재 + 좌표 거리)
if _df is not None and _col_map.get("station"):
    _actual_stations = _df[_col_map["station"]].dropna().astype(str).unique().tolist()
    _venue_errors = fe.validate_venue_db(_actual_stations, max_dist_m=1500)
    if _venue_errors:
        print("⚠️  VENUE_DB 검증 경고:")
        for venue, station, kind, extra in _venue_errors:
            mark = "❌ 존재하지 않음" if kind == "missing" else f"⚠️  거리 1.5km 초과 ({extra})"
            print(f"     {venue}: '{station}' {mark}")
    else:
        print(f"✅ VENUE_DB 검증 통과 ({len(fe.VENUE_DB)}개 venue)")

# KBO 전체 경기 날짜 (과거 포함) — 평소 기준선에서 경기일 제외용
def _load_kbo_dates():
    try:
        games = fe.get_kbo_home_games(datetime.now().year)
        dates = [datetime.strptime(g["event_date"], "%Y-%m-%d").date() for g in games]
        print(f"⚾ KBO 홈경기일 {len(dates)}일 로드 (baseline 보정용)")
        return dates
    except Exception as e:
        print(f"⚠️  KBO 경기일 로드 실패: {e}")
        return []

_kbo_dates = _load_kbo_dates()

# 행사 목록 (캐시 사용, 최초 1회 수집)
_events: list = []

def _load_events():
    global _events
    tour_key = os.environ.get("TOUR_API_KEY", "")
    _events = fe.get_all_events(tour_api_key=tour_key or None)
    print(f"✅ 행사 {len(_events)}개 로드 완료")

_load_events()


@app.route("/")
def index():
    """시민용 메인 — 출발/목적지/시간 입력 + 오늘의 행사 + 다가오는 행사."""
    return render_template("index.html",
                           today_events=_today_event_summaries(),
                           upcoming=_upcoming_event_summaries(),
                           kakao_key=KAKAO_JS_KEY)


@app.route("/admin")
def admin():
    """관리자 패널 — 행사별 분석 카드 리스트 (기존 운영자 화면)."""
    return render_template("admin.html", events=enumerate(_events))


@app.route("/admin/verify")
def admin_verify():
    """데이터 교차 검증 페이지 — KT 분담률 vs PDF 도로 카운터 비교.
    발표 자료 및 데이터 신뢰성 입증용.
    """
    import fetch_traffic_survey as fts

    pdf_arterial = fts.vehicle_composition("arterial")
    pdf_intersection = fts.vehicle_composition("intersection")

    # 행사장별 환산 + 교차로 영향 종합
    venue_rows = []
    for venue, info in fe.VENUE_DB.items():
        modal = info.get("modal_split", {})
        if not modal:
            continue
        # 비교 1: 차량 환산 승용차 비율
        car_share  = modal.get("car", 0)
        bus_share  = modal.get("bus", 0)
        # 사람 100명당 차량 환산 (승용차 1.3 / 버스 30)
        cars  = 100 * car_share / 1.3
        buses = 100 * bus_share / 30.0
        total_veh = cars + buses
        veh_car_pct = round(cars / total_veh * 100, 1) if total_veh else 0
        diff = round(veh_car_pct - pdf_arterial.get("car", 0), 1)

        # 비교 3: 교차로 첨두 영향 (capacity 기준 추정)
        inter_name = info.get("nearest_intersection")
        impact = None
        if inter_name:
            impact = fts.intersection_event_impact(
                inter_name,
                info.get("capacity", 5000),
                car_share,
                3.0,
            )

        venue_rows.append({
            "venue":             venue,
            "kt_car_pct":        round(car_share * 100),
            "veh_car_pct":       veh_car_pct,
            "diff":              diff,
            "intersection":      inter_name or "—",
            "impact":            impact,
            "modal_split_source": info.get("modal_split_source", ""),
        })

    # 비교 3 증가율 내림차순 정렬
    venue_rows.sort(key=lambda r: (r["impact"]["event_extra"] / r["impact"]["baseline_peak"] * 100)
                                   if r.get("impact") else 0, reverse=True)

    # 비교 2: 시간대 분포 (시각화용)
    arterial_dist = fts.normalized_arterial_distribution()
    boundary_dist = fts.normalized_city_boundary_distribution()

    return render_template(
        "admin_verify.html",
        venue_rows=venue_rows,
        pdf_arterial=pdf_arterial,
        pdf_intersection=pdf_intersection,
        arterial_dist=sorted(arterial_dist.items()),
        boundary_dist=sorted(boundary_dist.items()),
    )


@app.route("/admin/<int:idx>")
def admin_event(idx: int):
    """운영기관 대시보드 — 행사 1건의 운영 시점 정보 종합.
    공모전 자료 ✓: 영향권 역·승하차 집중 시간·안내요원 배치·주차장.
    """
    if idx < 0 or idx >= len(_events):
        abort(404)
    event = _events[idx]

    # 1) 입장·퇴장 윈도우 (안내요원 배치 시간)
    st = event.get("start_time", 18)
    et = event.get("end_time",   21)
    arrival_window  = (max(0, st - 1), min(23, st + 0.5))   # -1h ~ +30분
    departure_window = (max(0, et - 0.25), min(24, et + 1)) # -15분 ~ +1h

    # 2) 영향권 역 + 거리
    affected_stations = []
    for stn_name in (event.get("nearby_stations") or []):
        for s in fe.load_subway_stations_for_map():
            if s["name"] == stn_name:
                d = _haversine_m(*event["location_coords"], s["lat"], s["lon"])
                affected_stations.append({
                    "name": stn_name, "line": s["line"], "dist_m": round(d),
                })

    # 3) 분담률 + 접근유형
    modal = event.get("modal_split", {})
    access = event.get("access_type", "mixed")

    # 4) 인근 주차장 (3단계)
    zones = None
    if event.get("location_coords"):
        try:
            import fetch_parking as fp
            zones = fp.get_parks_by_zone(*event["location_coords"])
        except Exception as e:
            print(f"⚠️  주차장 조회 실패: {e}")

    # 5) 도로 부하 + 교차로 첨두 (PDF 표 3-12·3-13·3-20)
    import fetch_traffic_survey as fts
    venue_info = fe.VENUE_DB.get(event.get("venue", ""), {})
    arterial = venue_info.get("nearest_arterial_road")
    inter_name = venue_info.get("nearest_intersection")
    car_share = (modal or {}).get("car", 0.5)
    duration = max(1.0, event.get("end_time", 21) - event.get("start_time", 18))
    visitors = event.get("expected_visitors", 0)

    # 도로 부하: 행사 시작 시각 기준
    road_load = None
    if arterial:
        road_load = fts.road_load_summary(
            arterial, event.get("start_time", 18),
            event_visitors=visitors, car_share=car_share, event_duration_h=duration,
        )
    intersection_impact = None
    if inter_name:
        intersection_impact = fts.intersection_event_impact(
            inter_name, event_visitors=visitors, car_share=car_share, event_duration_h=duration,
        )
    vehicle_comp = fts.vehicle_composition("arterial")

    return render_template(
        "admin_event.html",
        idx=idx, event=event,
        arrival_window=arrival_window,
        departure_window=departure_window,
        affected_stations=affected_stations,
        modal=modal, access=access,
        access_label=fe.ACCESS_LABELS.get(access, ("", "#94a3b8"))[0],
        zones=zones or {"core": [], "extended": [], "auxiliary": [], "total": 0},
        road_load=road_load,
        intersection_impact=intersection_impact,
        vehicle_comp=vehicle_comp,
        kakao_js_key=KAKAO_JS_KEY,
    )


@app.route("/check")
def check_route():
    """경로 영향 판정 (A/B/C/D 분기) + 결과 화면."""
    from flask import request

    args = request.args
    from_name = args.get("from", "").strip()
    to_name   = args.get("to",   "").strip()
    try:
        from_lat = float(args.get("from_lat") or 0) or None
        from_lon = float(args.get("from_lon") or 0) or None
        to_lat   = float(args.get("to_lat")   or 0) or None
        to_lon   = float(args.get("to_lon")   or 0) or None
    except ValueError:
        from_lat = from_lon = to_lat = to_lon = None

    # 입력 시간 파싱
    time_arg = args.get("time", "now").strip()
    if time_arg == "now":
        check_dt = datetime.now()
    else:
        try:
            check_dt = datetime.fromisoformat(time_arg)
        except ValueError:
            check_dt = datetime.now()

    today_iso = check_dt.date().isoformat()
    today_events = [e for e in _events if e.get("event_date") == today_iso]

    # 출발·목적 좌표 → 가장 가까운 역
    from_station = _nearest_station(from_lat, from_lon) if from_lat else None
    to_station   = _nearest_station(to_lat,   to_lon)   if to_lat   else None

    # 1) 목적지가 행사장인가? — 좌표 300m or venue 이름 매칭
    target_event = None
    if to_lat and to_lon:
        for e in today_events:
            ec = e.get("location_coords")
            if not ec:
                continue
            if _haversine_m(to_lat, to_lon, ec[0], ec[1]) <= 300:
                target_event = e
                break
    if not target_event and to_name:
        for e in today_events:
            venue = e.get("venue", "")
            aliases = fe.VENUE_DB.get(venue, {}).get("aliases", [])
            if to_name == venue or to_name in aliases:
                target_event = e
                break

    # 2) 경로 영향권 교차 — 출발역·목적역 중 하나가 행사 nearby_stations에 포함
    affected_events = []
    if not target_event:
        from_st_name = from_station["name"] if from_station else None
        to_st_name   = to_station["name"]   if to_station   else None
        for e in today_events:
            venue = e.get("venue", "")
            nearby = fe.VENUE_DB.get(venue, {}).get("nearby_stations", [])
            if not nearby:
                continue
            if (from_st_name and from_st_name in nearby) or \
               (to_st_name   and to_st_name   in nearby):
                affected_events.append(e)

    # 3) 시간 겹침 + 4) 접근 수단 분류
    focus_event = target_event or (affected_events[0] if affected_events else None)
    time_overlap, time_phase = (False, None)
    access = None
    modal_split = {}
    if focus_event:
        time_overlap, time_phase = _time_overlaps_event(check_dt, focus_event)
        venue = focus_event.get("venue", "")
        modal_split = fe.VENUE_DB.get(venue, {}).get("modal_split", {})
        access = focus_event.get("access_type") or fe.classify_access(modal_split)

    # 5) 분기 결정
    if target_event:
        category = "B" if access == "bus" else "A"
    elif affected_events:
        category = "C"
    else:
        category = "D"

    # D 케이스 보강: 목적지가 행사장이면 가장 가까운 미래 행사 알림 (과거 X)
    future_event_at_dest = None
    if category == "D" and (to_lat or to_name):
        for e in _events:
            ev_date = e.get("event_date")
            if not ev_date or ev_date <= today_iso:   # 오늘 이전 행사 제외
                continue
            ec = e.get("location_coords")
            matched = False
            if to_lat and ec and _haversine_m(to_lat, to_lon, ec[0], ec[1]) <= 300:
                matched = True
            elif to_name and (e.get("venue") == to_name or
                              to_name in fe.VENUE_DB.get(e.get("venue", ""), {}).get("aliases", [])):
                matched = True
            if matched:
                future_event_at_dest = e
                break

    # AI 개인화 추천 메시지 (Gemini)
    import fetch_ai as fai
    ai_recommendation = None
    if focus_event and category in ("A", "B", "C"):
        ai_recommendation = fai.generate_recommendation(category, {
            "from_name":      from_name,
            "to_name":        to_name,
            "check_time_str": check_dt.strftime("%Y-%m-%d %H:%M"),
            "event_name":     focus_event.get("name"),
            "event_venue":    focus_event.get("venue"),
            "time_overlap":   time_overlap,
        })

    # 시점 비교 — 지금·30분 후·1시간 후·1.5시간 후 혼잡도 (A/B/C 모두)
    time_comparison = []
    if focus_event and to_station:
        from datetime import timedelta
        for offset_min in [0, 30, 60, 90]:
            ct = check_dt + timedelta(minutes=offset_min)
            ov, _phase = _time_overlaps_event(ct, focus_event)
            time_comparison.append({
                "offset":    offset_min,
                "label":     "지금" if offset_min == 0 else f"+{offset_min}분",
                "time":      ct.strftime("%H:%M"),
                "in_window": ov,
            })

    # 출발역→도착역 노선 적재 변화 (같은 호선 직통 + 환승 케이스 모두 처리)
    segment_loads_list = []
    if from_station and to_station and _df is not None and _col_map.get("station"):
        try:
            hour_i = check_dt.hour
            min_i  = check_dt.minute
            day_kor = "평일" if check_dt.weekday() < 5 else (
                "토요일" if check_dt.weekday() == 5 else "일요일")
            time_label = check_dt.strftime("%H:%M")
            from_line = int(from_station.get("line", 0))
            to_line   = int(to_station.get("line", 0))
            if from_line == to_line and from_line > 0:
                sl = _build_segment_load(
                    from_station["name"], to_station["name"],
                    from_line, hour_i, min_i, day_kor,
                )
                if sl:
                    sl["time"] = time_label
                    sl["leg_label"] = "직통"
                    segment_loads_list.append(sl)
            elif from_line > 0 and to_line > 0:
                hub = TRANSFER_HUBS.get(frozenset([from_line, to_line]))
                if hub:
                    sl1 = _build_segment_load(
                        from_station["name"], hub, from_line, hour_i, min_i, day_kor,
                    )
                    sl2 = _build_segment_load(
                        hub, to_station["name"], to_line, hour_i, min_i, day_kor,
                    )
                    if sl1:
                        sl1["time"] = time_label
                        sl1["leg_label"] = f"1구간 · {from_line}호선"
                        sl1["transfer_at"] = hub
                        segment_loads_list.append(sl1)
                    if sl2:
                        sl2["time"] = time_label + " (환승 후)"
                        sl2["leg_label"] = f"2구간 · {to_line}호선"
                        segment_loads_list.append(sl2)
        except Exception as _e:
            print(f"⚠️  segment_loads 계산 실패: {_e}")
            segment_loads_list = []

    # 도로 부하 추정 (행사 매칭된 경우) — PDF 표 3-12·3-20 기반
    road_load = None
    if focus_event:
        import fetch_traffic_survey as fts
        venue = focus_event.get("venue", "")
        arterial = fe.VENUE_DB.get(venue, {}).get("nearest_arterial_road")
        if arterial:
            car_share = (modal_split or {}).get("car", 0.5)
            duration = max(1.0, focus_event.get("end_time", 21) - focus_event.get("start_time", 18))
            road_load = fts.road_load_summary(
                arterial, check_dt.hour,
                event_visitors=focus_event.get("expected_visitors", 0),
                car_share=car_share,
                event_duration_h=duration,
            )

    return render_template(
        "check.html",
        category=category,
        from_name=from_name, to_name=to_name,
        from_station=from_station, to_station=to_station,
        check_dt=check_dt,
        check_time_str=check_dt.strftime("%H:%M"),
        check_date_str=check_dt.strftime("%Y-%m-%d (%a)"),
        target_event=target_event,
        affected_events=affected_events,
        time_overlap=time_overlap,
        time_phase=time_phase,
        access=access,
        modal_split=modal_split,
        future_event_at_dest=future_event_at_dest,
        ai_recommendation=ai_recommendation,
        ai_available=fai.is_available(),
        time_comparison=time_comparison,
        road_load=road_load,
        segment_loads_list=segment_loads_list,
    )


def _today_event_summaries() -> list:
    """오늘의 행사 — 시민 메인의 카드 리스트 + 주요 공지사항용 요약 정보."""
    from datetime import date as _date
    import fetch_ai as fai
    today = _date.today().isoformat()
    rows = []
    for idx, e in enumerate(_events):
        if e.get("event_date") != today:
            continue
        access = e.get("access_type") or fe.classify_access(e.get("modal_split", {}))
        label, color = fe.ACCESS_LABELS.get(access, ("", "#94a3b8"))
        # AI 안내 문구 — 디스크 캐시 우선이라 시연 중 API 호출 없음
        msgs = fai.generate_display_messages(e)
        rows.append({
            "idx":      idx,
            "name":     e.get("name", ""),
            "venue":    e.get("venue", ""),
            "category": e.get("category", ""),
            "start":    e.get("start_time"),
            "end":      e.get("end_time"),
            "line":     e.get("line", ""),
            "visitors": e.get("expected_visitors", 0),
            "access":   access,
            "access_label": label,
            "access_color": color,
            "notice_general":   msgs.get("general", ""),
            "notice_arrival":   msgs.get("arrival", ""),
            "notice_departure": msgs.get("departure", ""),
            "notice_by_ai":     msgs.get("by_ai", False),
        })
    return rows


def _upcoming_event_summaries() -> dict:
    """다가오는 행사 — 이번 주(내일~+7일, 상세) + 이번 달(그 이후~월말, 간략 최대 5건).
    당일 행사는 '오늘의 행사'에 별도 표시되므로 제외.
    """
    from datetime import date as _date, timedelta
    today = _date.today()
    week_end = today + timedelta(days=7)
    if today.month == 12:
        month_end = _date(today.year + 1, 1, 1) - timedelta(days=1)
    else:
        month_end = _date(today.year, today.month + 1, 1) - timedelta(days=1)

    week, later = [], []
    for idx, e in enumerate(_events):
        try:
            ed = datetime.strptime(e["event_date"], "%Y-%m-%d").date()
        except (ValueError, KeyError, TypeError):
            continue
        if ed <= today:
            continue
        access = e.get("access_type") or fe.classify_access(e.get("modal_split", {}))
        label, _ = fe.ACCESS_LABELS.get(access, ("", "#94a3b8"))
        row = {
            "idx":         idx,
            "name":        e.get("name", ""),
            "venue":       e.get("venue", ""),
            "date":        e["event_date"],
            "date_short":  f"{ed.month}/{ed.day}",
            "category":    e.get("category", ""),
            "stations":    e.get("nearby_stations") or [],
            "access_label": label,
        }
        if ed <= week_end:
            week.append(row)
        elif ed <= month_end:
            later.append(row)
    week.sort(key=lambda r: r["date"])
    later.sort(key=lambda r: r["date"])
    return {"week": week, "later": later[:5]}


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    R = 6_371_000
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


def _nearest_station(lat: float, lon: float, max_m: int = 800) -> Optional[dict]:
    """좌표에서 가장 가까운 지하철역. max_m 초과면 None (도보 거리 기준).
    이전 1500m → 800m로 축소: 도보 한계점. 그 이상은 버스 권역으로 봄.
    """
    if not lat or not lon:
        return None
    best, best_d = None, float("inf")
    for s in fe.load_subway_stations_for_map():
        d = _haversine_m(lat, lon, s["lat"], s["lon"])
        if d < best_d:
            best, best_d = s, d
    if best and best_d <= max_m:
        return {**best, "dist_m": round(best_d)}
    return None


def _time_overlaps_event(check_dt, event: dict) -> tuple:
    """입력 시간이 행사 입장/퇴장 혼잡 윈도우와 겹치는지.
    Returns: (overlaps, phase) — phase: "arrival" | "departure" | None
    """
    start_h = event.get("start_time")
    end_h   = event.get("end_time")
    if start_h is None or end_h is None:
        return (False, None)
    check_h = check_dt.hour + check_dt.minute / 60
    # 입장 윈도우: start - 1h ~ start + 0.5h
    if start_h - 1 <= check_h <= start_h + 0.5:
        return (True, "arrival")
    # 퇴장 윈도우: end - 0.25h ~ end + 1h
    if end_h - 0.25 <= check_h <= end_h + 1:
        return (True, "departure")
    return (False, None)


@app.route("/analyze/<int:idx>")
def analyze(idx: int):
    if idx < 0 or idx >= len(_events):
        abort(404)
    event = _events[idx]
    # KBO 경기면 경기일 전체를 baseline에서 제외해 순수 평소값 산출
    exclude = _kbo_dates if event.get("category") == "kbo" else None
    result = det.run_analysis(event, df=_df, col_map=_col_map, save_report=False,
                              exclude_dates=exclude)

    html = result["report_html"]
    # 돌발 교통정보는 혼잡도와 직접 연결 안 되어 제거 (2026-05-15 결정)

    # 행사장 인근 주차장 — 영향권 3단계 (핵심 500m / 확장 800m / 보조 1.5km)
    # PIS·정적 CSV 우선이라 TOUR_API_KEY 없어도 동작
    if event.get("location_coords"):
        try:
            import fetch_parking as fp
            lat, lon = event["location_coords"]
            zones = fp.get_parks_by_zone(lat, lon)
            print(f"🅿️  {event.get('venue','?')} 주차장: "
                  f"core={len(zones['core'])} ext={len(zones['extended'])} "
                  f"aux={len(zones['auxiliary'])} total={zones['total']}")
            # 0건이어도 호출 — placeholder를 "주차장 없음" 안내로 교체
            new_html = _inject_parking(html, zones)
            if new_html == html:
                print("⚠️  주차장 placeholder 매칭 실패 — HTML 구조 변경됨")
            html = new_html
        except Exception as e:
            print(f"⚠️  주차장 조회 실패: {e}")
    return html


def _inject_parking(html: str, zones: dict) -> str:
    """주차장 데이터를 3단계 영향권으로 표시.
    zones = {"core": [...], "extended": [...], "auxiliary": [...], "total": N}
    """
    from datetime import datetime as _dt
    fetched_at = _dt.now().strftime("%H:%M")

    ZONE_META = [
        ("core",      "핵심영향권",   "500m 이내",         "도보 접근",         "#16a34a"),
        ("extended",  "확장영향권",   "500~800m",          "도보 또는 버스",    "#2563eb"),
        ("auxiliary", "보조영향권",   "800m~1.5km",        "버스·택시 권장",    "#94a3b8"),
    ]

    def _has_realtime(p):
        """실시간 잔여석 정보가 있으면 True."""
        return p.get("available") is not None and (p.get("total") or p.get("capacity"))

    def _row_realtime(p):
        """실시간 지원 — 잔여석 + 사용률 색상."""
        avail = p.get("available")
        total = p.get("total") or p.get("capacity")
        occupancy = (total - avail) / total
        color = "#16a34a" if occupancy < 0.5 else "#f59e0b" if occupancy < 0.85 else "#ef4444"
        badge = (f'<span style="background:{color};color:#fff;padding:2px 8px;'
                 f'border-radius:4px;font-size:.78rem">{round(occupancy*100)}% 사용</span>')
        return (f'<tr><td>{p["name"]}</td><td>{p["dist_m"]}m</td>'
                f'<td>{avail:,} / {total:,}석</td><td>{badge}</td></tr>')

    def _row_static(p):
        """위치만 — 총 면수 + 정보 없음 라벨."""
        avail_str = (f"총 {p['capacity']:,}석"
                     if p.get("capacity") else "면수 정보 없음")
        return (f'<tr><td>{p["name"]}</td><td>{p["dist_m"]}m</td>'
                f'<td>{avail_str}</td>'
                f'<td><span style="color:#94a3b8;font-size:.78rem">실시간 미지원</span></td></tr>')

    def _zone_table(parks_subset, header_color, header_label, description, with_occupancy):
        """주차장 하위 섹션 — 실시간/위치만 별도 테이블."""
        if not parks_subset:
            return ""
        rows = "".join((_row_realtime if with_occupancy else _row_static)(p) for p in parks_subset[:8])
        last_col_header = "혼잡도" if with_occupancy else "상태"
        return f"""
    <div style="margin-top:10px;padding:10px 12px;background:#fff;border-radius:6px;border:1px solid #e2e8f0">
      <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:6px">
        <span style="font-size:.85rem;font-weight:700;color:{header_color}">{header_label}</span>
        <span style="font-size:.76rem;color:#64748b">{description}</span>
        <span style="margin-left:auto;font-size:.76rem;color:#94a3b8">{len(parks_subset)}곳</span>
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:.86rem">
        <thead><tr style="background:#f8fafc;font-weight:700;color:#64748b">
          <th style="padding:6px;text-align:left">주차장</th>
          <th style="padding:6px;text-align:left">거리</th>
          <th style="padding:6px;text-align:left">가용</th>
          <th style="padding:6px;text-align:left">{last_col_header}</th>
        </tr></thead>
        <tbody>{rows}</tbody>
      </table>
    </div>"""

    zone_blocks = []
    for key, label, range_str, access, color in ZONE_META:
        parks = zones.get(key, [])
        if not parks:
            continue
        # 실시간 지원/미지원 분리
        realtime = [p for p in parks if _has_realtime(p)]
        static = [p for p in parks if not _has_realtime(p)]

        rt_section = _zone_table(realtime, "#16a34a",
                                  f"🟢 실시간 잔여석 제공 ({len(realtime)}곳)",
                                  "현재 점유율 기준 색상", True)
        st_section = _zone_table(static, "#64748b",
                                  f"📍 위치 정보만 ({len(static)}곳)",
                                  "실시간 미지원 — 도착해야 잔여 확인 가능", False)

        zone_blocks.append(f"""
  <div style="margin-top:14px;border-left:4px solid {color};padding:10px 14px;background:#f8fafc;border-radius:4px">
    <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:6px">
      <strong style="color:{color}">{label}</strong>
      <span style="font-size:.82rem;color:#64748b">{range_str} · {access}</span>
      <span style="margin-left:auto;font-size:.78rem;color:#64748b">{len(parks)}곳 ({len(realtime)} 실시간 · {len(static)} 위치만)</span>
    </div>
    {rt_section}
    {st_section}
  </div>""")

    # 출처 표기
    all_parks = (zones.get("core", []) + zones.get("extended", [])
                 + zones.get("auxiliary", []))
    sources = {p.get("source", "kotsa") for p in all_parks}
    notes = []
    if "dg_pis" in sources:
        notes.append("대구시 통합 주차정보시스템 (pis.daegu.go.kr)")
    if "kotsa" in sources:
        notes.append("한국교통안전공단(15099883)")
    if "suseong" in sources:
        notes.append("수성구 공영주차장(15141850)")
    source_note = "※ " + " + ".join(notes) if notes else ""

    # 요약 통계 — 실시간 제공 비율
    total = zones.get("total", 0)
    rt_total = sum(1 for p in all_parks if _has_realtime(p))
    st_total = total - rt_total
    rt_pct = round(rt_total / total * 100) if total > 0 else 0

    blocks_html = "".join(zone_blocks) or (
        '<p style="color:#94a3b8;text-align:center;padding:12px">'
        '반경 1.5km 내 등록된 주차장이 없습니다.</p>')

    parking_html = f"""
<div class="section">
  <h2>🅿️ 인근 주차 현황 <span style="font-size:.8rem;color:#94a3b8;font-weight:400">({fetched_at} 기준)</span></h2>

  <div style="display:flex;gap:10px;flex-wrap:wrap;margin:8px 0 12px">
    <div style="flex:1;min-width:140px;background:#f0fdf4;border-left:3px solid #16a34a;padding:8px 12px;border-radius:4px">
      <div style="font-size:.72rem;color:#166534">🟢 실시간 잔여석 제공</div>
      <div style="font-size:1.15rem;font-weight:700;color:#15803d">{rt_total}곳 ({rt_pct}%)</div>
    </div>
    <div style="flex:1;min-width:140px;background:#f8fafc;border-left:3px solid #94a3b8;padding:8px 12px;border-radius:4px">
      <div style="font-size:.72rem;color:#475569">📍 위치 정보만 (도착 후 잔여 확인)</div>
      <div style="font-size:1.15rem;font-weight:700;color:#475569">{st_total}곳 ({100 - rt_pct}%)</div>
    </div>
    <div style="flex:1;min-width:140px;background:#fef3c7;border-left:3px solid #f59e0b;padding:8px 12px;border-radius:4px">
      <div style="font-size:.72rem;color:#92400e">📊 총 영향권 내</div>
      <div style="font-size:1.15rem;font-weight:700;color:#92400e">{total}곳 (1.5km 이내)</div>
    </div>
  </div>

  <p style="font-size:.78rem;color:#64748b;margin:0 0 10px;line-height:1.6">
    영향권 3단계 — 핵심(500m 이내, 도보) · 확장(500~800m, 도보·버스) · 보조(800m~1.5km, 버스·택시).
    행사 시간대에는 인근 주차장 전반이 만석 가능성이 높으니 분담률·도로 부하 카드와 함께 참고하세요.
  </p>

  {blocks_html}

  <p style="margin-top:12px;padding:8px 10px;background:#fffbeb;border-left:3px solid #f59e0b;border-radius:4px;font-size:.76rem;color:#92400e;line-height:1.6">
    ⚠️ <b>한계:</b> 대구 공공주차장 중 실시간 잔여석 API를 제공하는 곳은 일부에 불과합니다.
    실시간 미지원 주차장은 위치·총 면수만 제공하므로 도착 후 직접 확인이 필요합니다.
    향후 시민 빈자리 보고 등 보완 방안을 검토 중입니다.
  </p>

  <p style="margin-top:6px;font-size:.74rem;color:#94a3b8">{source_note}</p>
</div>"""

    placeholder = """  <!-- 주차 현황 -->
  <div class="section">
    <h2>🅿️ 인근 주차 현황</h2>
    <div class="parking-placeholder">
      실시간 주차 데이터는 API 연동 후 제공됩니다.<br>
      <small>연동 예정: pis.daegu.go.kr 실시간 주차 API</small>
    </div>
  </div>"""
    return html.replace(placeholder, parking_html.strip())


@app.route("/refresh")
def refresh():
    """행사 데이터 강제 갱신 (캐시 무시)"""
    tour_key = os.environ.get("TOUR_API_KEY", "")
    global _events
    _events = fe.get_all_events(tour_api_key=tour_key or None, use_cache=False)
    return f"✅ {len(_events)}개 행사 갱신 완료. <a href='/'>홈으로</a>"


@app.route("/subway")
def subway_view():
    """공식 노선도 기반 지하철 페이지 — 출발/도착 선택 + 차편 혼잡도 (개발 중)."""
    return render_template("subway.html")


@app.route("/subway/edit")
def subway_edit():
    """노선도 이미지 위 각 역의 픽셀 좌표를 채집하는 편집 도구."""
    return render_template("subway_edit.html")


@app.route("/api/stations")
def api_stations():
    """대구 지하철 93개 역 데이터 (호선·환승·좌표)."""
    return jsonify(fe.load_subway_stations_for_map())


@app.route("/api/geocode")
def api_geocode():
    """장소명 → 좌표 (카카오 로컬 REST API 서버 프록시).
    클라이언트 직접 호출 시 Chrome ORB 차단 → 서버에서 호출 후 same-origin으로 반환.
    KAKAO_REST_KEY 환경변수 필요 (JS 키와 별도).
    """
    from flask import request
    import requests as _req

    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify([])

    # 환경변수 양쪽 호환 (KAKAO_REST_API_KEY 또는 KAKAO_REST_KEY)
    rest_key = (os.environ.get("KAKAO_REST_API_KEY") or
                os.environ.get("KAKAO_REST_KEY") or "").strip()
    if not rest_key:
        return jsonify({
            "error": "KAKAO_REST_API_KEY 미설정",
            "hint":  "카카오 디벨로퍼스에서 REST API 키 발급 후 환경변수로 설정하세요.",
        }), 503

    try:
        r = _req.get(
            "https://dapi.kakao.com/v2/local/search/keyword.json",
            params={
                "query":  q,
                "size":   5,
                # 대구 시청 부근 우선 + 30km 반경
                "x":      "128.6014",
                "y":      "35.8714",
                "radius": 20000,
            },
            headers={"Authorization": f"KakaoAK {rest_key}"},
            timeout=4,
        )
        if not r.ok:
            print(f"⚠️  카카오 지오코딩 {r.status_code}: {r.text[:200]}")
            return jsonify([]), 200
        docs = r.json().get("documents", [])
    except Exception as e:
        print(f"⚠️  지오코딩 오류: {e}")
        return jsonify([]), 200

    places = []
    for d in docs:
        try:
            lat = float(d["y"])
            lon = float(d["x"])
        except (KeyError, ValueError):
            continue
        places.append({
            "name":     d.get("place_name", ""),
            "kind":     "address",
            "lat":      lat,
            "lon":      lon,
            "line":     d.get("road_address_name") or d.get("address_name", ""),
            "category": d.get("category_group_name", ""),
        })
    return jsonify(places)


@app.route("/api/bus_stops")
def api_bus_stops():
    """행사장 좌표 기준 인근 시내버스 정류소 + 시간대별 승차 패턴.
    쿼리: ?lat=35.88&lon=128.62&radius=500&hour=18
    위치 파일 미확보 시 빈 리스트.
    """
    from flask import request
    try:
        lat = float(request.args.get("lat", "0"))
        lon = float(request.args.get("lon", "0"))
    except ValueError:
        return jsonify({"error": "lat·lon은 숫자여야 합니다"}), 400
    radius = int(request.args.get("radius", "500"))
    hour = request.args.get("hour")
    hour_i = int(hour) if hour and hour.isdigit() else None

    stops = fb.get_nearby_stops(lat, lon, radius_m=radius)
    # 시간대별 승차 패턴 + 배차간격 추가
    for s in stops[:30]:
        if hour_i is not None and s.get("stop_id"):
            pattern = fb.get_stop_hourly_pattern(s["stop_id"], "승차")
            s["avg_boarding"] = pattern.get(hour_i, None)
        # 배차간격 (정류소명 매칭, 평일 기준 상위 5개 노선)
        s["headways"] = fb.get_stop_headway(stop_id=s.get("stop_id"),
                                            stop_name=s["name"],
                                            day_type="평일")[:5]
    return jsonify({
        "stops":   stops,
        "has_location_data": bool(stops) or not fb.load_bus_stops().empty,
    })


@app.route("/api/places")
def api_places():
    """자동완성용 통합 장소 — 지하철역 + 행사장(별칭 포함) + 진행중인 행사장."""
    places = []
    seen = set()  # (name, kind) 중복 제거

    def _add(name, kind, lat, lon, **extra):
        key = (name, kind)
        if key in seen:
            return
        seen.add(key)
        places.append({"name": name, "kind": kind, "lat": lat, "lon": lon, **extra})

    # 지하철역
    for s in fe.load_subway_stations_for_map():
        _add(s["name"], "station", s["lat"], s["lon"],
             line=s["line"], transfer=s.get("transfer", False))

    # VENUE_DB 행사장 + 별칭
    for venue_name, info in fe.VENUE_DB.items():
        lat, lon = info["location_coords"]
        _add(venue_name, "venue", lat, lon,
             line=info.get("line", ""),
             nearby_stations=info.get("nearby_stations", []))
        for alias in info.get("aliases", []):
            _add(alias, "venue", lat, lon,
                 line=info.get("line", ""),
                 alias_of=venue_name,
                 nearby_stations=info.get("nearby_stations", []))

    # 진행 중인 실제 행사장(_events) — VENUE_DB에 없는 곳도 포함
    for e in _events:
        coords = e.get("location_coords")
        if not coords:
            continue
        _add(e.get("venue", ""), "event_venue", coords[0], coords[1],
             event_name=e.get("name", ""),
             event_date=e.get("event_date", ""))

    return jsonify(places)


@app.route("/api/schedule")
def api_schedule():
    """역별 열차 시각표.
    쿼리: ?stn=설화명곡&line=1&direction=DOWN&type=WEEKDAY
    """
    from flask import request
    stn = request.args.get("stn", "").strip()
    line = request.args.get("line", "").strip()
    direction = request.args.get("direction", "DOWN").upper()
    sched_type = request.args.get("type", "WEEKDAY").upper()

    if not stn or not line.isdigit():
        return jsonify({"error": "stn·line 파라미터가 필요합니다"}), 400

    data = fss.fetch_schedule(stn, int(line), direction, sched_type)
    if data is None:
        return jsonify({"error": "시간표 조회 실패"}), 502
    return jsonify(data)


# 호선별 객차 수 (혼잡도 임계값 산정에만 사용 — 표시는 차편당 인원)
LINE_CARS = {1: 6, 2: 6, 3: 3}


def _crowding_level(per_train: float, line: int = 1) -> dict:
    """차편당 인원 → 4단계 혼잡도 등급. 호선별 객차 수에 맞춰 임계값 조정."""
    cars = LINE_CARS.get(line, 6)
    # 객차당 30/60/100명 기준 (여유/보통/혼잡/매우혼잡)
    t1, t2, t3 = cars * 30, cars * 60, cars * 100
    if per_train < t1:
        return {"level": "여유", "color": "#16a34a", "emoji": "🟢"}
    if per_train < t2:
        return {"level": "보통", "color": "#2563eb", "emoji": "🔵"}
    if per_train < t3:
        return {"level": "혼잡", "color": "#f59e0b", "emoji": "🟡"}
    return {"level": "매우 혼잡", "color": "#dc2626", "emoji": "🔴"}


def _build_segment_load(from_name: str, to_name: str, line_no: int,
                         hour_i: int, min_i: int, day_kor: str) -> "dict | None":
    """같은 호선 내 from_name → to_name 구간의 정거장별 차편 적재량 dict.
    환승 헬퍼: 호출자가 호선과 출발/도착역을 명시.
    """
    if _df is None or not _col_map.get("station"):
        return None
    if line_no <= 0 or not from_name or not to_name or from_name == to_name:
        return None
    import fetch_train_load as ftl, math
    stations_line = [s for s in fe.load_subway_stations_for_map() if s["line"] == line_no]
    from_id = next((int(s["id"]) for s in stations_line if s["name"] == from_name), None)
    to_id   = next((int(s["id"]) for s in stations_line if s["name"] == to_name),   None)
    if from_id is None or to_id is None:
        return None
    direction = "DOWN" if from_id < to_id else "UP"
    load_h = ftl.compute_line_load(_df, _col_map, line_no, direction, hour_i, day_kor)
    load_n = ftl.compute_line_load(_df, _col_map, line_no, direction, hour_i + 1, day_kor) \
             if hour_i < 23 else load_h
    stations_line.sort(key=lambda s: int(s["id"]), reverse=(direction == "UP"))
    in_seg, seg_stations = False, []
    for s in stations_line:
        if s["name"] == from_name:
            in_seg = True
        if in_seg:
            seg_stations.append(s)
        if s["name"] == to_name:
            break
    r_smooth = 0.5 - 0.5 * math.cos(math.pi * (min_i / 60.0))
    cars_n = LINE_CARS.get(line_no, 6)
    seg_points = []
    for s in seg_stations:
        lh = load_h.get(s["name"], 0.0)
        ln = load_n.get(s["name"], lh)
        v = lh + (ln - lh) * r_smooth
        pc = v / cars_n if cars_n else 0
        seg_points.append({
            "station":  s["name"],
            "load":     round(v),
            "per_car":  round(pc, 1),
            "level":    _crowding_level(v, line_no),
        })
    if len(seg_points) < 2:
        return None
    return {
        "line":        line_no,
        "direction":   direction,
        "cars":        cars_n,
        "from":        from_name,
        "to":          to_name,
        "points":      seg_points,
        "max_per_car": max(p["per_car"] for p in seg_points),
    }


def _day_type_kor(day_type_code: str) -> str:
    return {"WEEKDAY": "평일", "SAT": "토요일", "HOLIDAY": "일요일"}.get(day_type_code, "평일")


def _find_event_at(date_str: str, station_name: str) -> "dict | None":
    """주어진 날짜·역에 영향을 줄 만한 행사 찾기.
    행사장 인근 역(VENUE_DB의 nearby_stations 매칭)에 한해서만 매칭.
    """
    if not date_str:
        return None
    for ev in _events:
        if ev["event_date"] != date_str:
            continue
        near = ev.get("nearby_stations") or []
        if any(station_name in n or n in station_name for n in near):
            return ev
    return None


def _hourly_totals(stn: str, day_kor: str, base_hour: int = 12) -> dict:
    """역 + 요일의 시간대별 평균 승하차 합 dict {hour: total}.
    get_normal_traffic이 base_hour ±2시간만 반환하므로, 차편 시각의 hour를 base로 사용.
    """
    try:
        nt = det.get_normal_traffic(_df, _col_map, stn, day_kor, base_hour)
        ha = nt.get("hourly_avg", {})
        return {int(h): (v.get("boarding", 0) + v.get("alighting", 0))
                for h, v in ha.items()}
    except Exception:
        return {}


def _spline_at(hourly: dict, h: int, m: int) -> float:
    """시간대별 총량을 분 단위로 보간한 추정값 반환.
    scipy 없이 자체 구현 — 인접 시간대 선형 보간 + 1차 미분 부드러움 적용.
    """
    if not hourly:
        return 0.0
    xs = sorted(hourly.keys())
    ys = [hourly[x] for x in xs]
    if len(xs) < 2:
        return float(ys[0]) if ys else 0.0

    t = h + m / 60
    # 범위 밖
    if t <= xs[0]:
        return float(ys[0])
    if t >= xs[-1]:
        return float(ys[-1])

    # 인접 두 시간대 찾기
    for i in range(len(xs) - 1):
        if xs[i] <= t <= xs[i + 1]:
            x0, x1 = xs[i], xs[i + 1]
            y0, y1 = ys[i], ys[i + 1]
            # 단순 선형 보간 + 정현파 가중치로 시간대 경계 부드럽게
            import math
            r = (t - x0) / (x1 - x0)
            r_smooth = 0.5 - 0.5 * math.cos(math.pi * r)   # 0~1, S-curve
            val = y0 + (y1 - y0) * r_smooth
            return max(0.0, float(val))
    return float(hourly.get(h, ys[0]))


def _count_trains_in_hour(stn: str, line: int, direction: str,
                          day_code: str, hour: int) -> int:
    """그 시간대에 그 역을 정차하는 한 방향 차편 수 (시간표 API 기반)."""
    sched = fss.fetch_schedule(stn, line, direction, day_code)
    if not sched:
        return 8
    count = sum(1 for t in sched["trains"]
                if t["time"].split(":")[0].isdigit()
                and int(t["time"].split(":")[0]) == hour)
    return max(1, count)   # 한 방향 차편만


@app.route("/api/stopover_times")
def api_stopover_times():
    """경유역들의 도착 시각 일괄 조회 (각 역 시간표에서 같은 차편 매칭).
    쿼리: ?stations=A,B,C&line=2&direction=DOWN&day=WEEKDAY&dest=수성알파시티&from_time=14:00
    매칭: destination이 같고 from_time 이후 가장 가까운 시각.
    """
    from flask import request
    stns = [s for s in request.args.get("stations", "").split(",") if s.strip()]
    line_s = request.args.get("line", "").strip()
    direction = request.args.get("direction", "DOWN").upper()
    day = request.args.get("day", "WEEKDAY").upper()
    dest = request.args.get("dest", "").strip() or None
    from_time = request.args.get("from_time", "00:00").strip()

    if not stns or not line_s.isdigit():
        return jsonify({"error": "stations·line 필수"}), 400
    line = int(line_s)
    try:
        fh, fm = from_time.split(":")[:2]
        from_min = int(fh) * 60 + int(fm)
    except ValueError:
        from_min = 0

    result = {}
    # 누적 시각 제약 — 이전 정거장 도착 시각보다 늦어야 같은 차편으로 판정
    cumulative_min = from_min
    for stn in stns:
        sched = fss.fetch_schedule(stn, line, direction, day)
        if not sched or not sched.get("trains"):
            result[stn] = None
            continue
        best_min = None
        best_time = None
        for t in sched["trains"]:
            if dest and t.get("destination") and t["destination"] != dest:
                continue
            try:
                hh, mm = t["time"].split(":")[:2]
                t_min = int(hh) * 60 + int(mm)
            except (ValueError, KeyError):
                continue
            # 핵심: 이전 정거장보다 1분 이상 뒤 + 출발 시각보다 1분 이상 뒤
            if t_min <= cumulative_min:
                continue
            if best_min is None or t_min < best_min:
                best_min = t_min
                best_time = t["time"]
        result[stn] = best_time
        if best_min is not None:
            cumulative_min = best_min   # 다음 정거장 기준 갱신
    return jsonify(result)


@app.route("/api/crowding")
def api_crowding():
    """특정 차편 혼잡도 추정 (스플라인 보간 + 시간표 기반 차편 수).
    쿼리: ?stn=설화명곡&line=1&dir=DOWN&time=17:25&day=WEEKDAY&date=2026-05-11
    """
    from flask import request
    stn = request.args.get("stn", "").strip()
    line_s = request.args.get("line", "").strip()
    direction = request.args.get("dir", "DOWN").upper()
    train_time = request.args.get("time", "").strip()
    day_code = request.args.get("day", "WEEKDAY").upper()
    date_str = request.args.get("date", "").strip()
    to_stn = request.args.get("to_stn", "").strip()  # 선택: 도착역 — segment 곡선 생성용

    if not stn or not line_s.isdigit() or ":" not in train_time:
        return jsonify({"error": "stn·line·time 파라미터가 필요합니다"}), 400
    line = int(line_s)
    h, m = train_time.split(":")[:2]
    hour_i, min_i = int(h), int(m)
    day_kor = _day_type_kor(day_code)

    # 시간대별 throughput (외부 검증·표시용 보존)
    hourly = _hourly_totals(stn, day_kor, base_hour=hour_i)
    spline_val = _spline_at(hourly, hour_i, min_i)
    trains_per_hour = _count_trains_in_hour(stn, line, direction, day_code, hour_i)

    # 차편 내 누적 적재 추정 (옵션 C — 노선 단위 누적 carry-over 모델)
    import fetch_train_load as ftl
    if _df is not None and _col_map.get("station"):
        per_train_normal = ftl.get_in_train_load_smooth(
            _df, _col_map, stn, line, direction, hour_i, min_i, day_kor,
        )
    else:
        # 데이터 미로드 시 폴백: 종전 throughput 모델
        per_train_normal = spline_val / trains_per_hour if trains_per_hour else 0

    # 행사 매칭
    event = _find_event_at(date_str, stn) if date_str else None
    event_addition = 0
    event_per_train = 0
    if event:
        modal = event.get("modal_split", {})
        subway_share = modal.get("subway", 0.2)
        visitors = event.get("expected_visitors", 0)
        evt_hours = max(1, event["end_time"] - event["start_time"])
        if event["start_time"] <= hour_i <= event["end_time"]:
            event_addition = round(visitors * subway_share / evt_hours)
            event_per_train = event_addition / trains_per_hour

    total_per_train = per_train_normal + event_per_train

    # 출발역 → 도착역 정거장별 차편 적재 변화 (to_stn 제공 시)
    segment_loads = None
    if to_stn and _df is not None and _col_map.get("station"):
        try:
            load_h = ftl.compute_line_load(_df, _col_map, line, direction, hour_i, day_kor)
            load_n = ftl.compute_line_load(_df, _col_map, line, direction, hour_i + 1, day_kor) \
                     if hour_i < 23 else load_h
            stations_line = [s for s in fe.load_subway_stations_for_map() if s["line"] == line]
            stations_line.sort(key=lambda s: int(s["id"]), reverse=(direction == "UP"))
            in_seg, seg_stations = False, []
            for s in stations_line:
                if s["name"] == stn:
                    in_seg = True
                if in_seg:
                    seg_stations.append(s)
                if s["name"] == to_stn:
                    break
            import math
            r = min_i / 60.0
            r_smooth = 0.5 - 0.5 * math.cos(math.pi * r)
            cars_n = LINE_CARS.get(line, 6)
            seg_points = []
            for s in seg_stations:
                lh = load_h.get(s["name"], 0.0)
                ln = load_n.get(s["name"], lh)
                v = lh + (ln - lh) * r_smooth
                pc = v / cars_n if cars_n else 0
                seg_points.append({
                    "station":  s["name"],
                    "load":     round(v),
                    "per_car":  round(pc, 1),
                    "level":    _crowding_level(v, line),
                })
            if len(seg_points) >= 2:
                segment_loads = {
                    "line":        line,
                    "direction":   direction,
                    "cars":        cars_n,
                    "from":        stn,
                    "to":          to_stn,
                    "time":        train_time,
                    "points":      seg_points,
                    "max_per_car": max(p["per_car"] for p in seg_points),
                }
        except Exception as _e:
            print(f"⚠️  /api/crowding segment_loads 계산 실패: {_e}")

    # 방안 D: PDF 시 공식 시간대 분포로 보간 모델 검증 (간선도로 + 시 경계)
    import fetch_traffic_survey as fts
    arterial_dist = fts.normalized_arterial_distribution()    # {hour: 0~1, 첨두=1.0}
    boundary_dist = fts.normalized_city_boundary_distribution()
    # 우리 보간값을 같은 형식으로 정규화 — base_hour가 hourly에 없으면 None
    spline_norm = None
    if hourly:
        peak_h_val = max(hourly.values()) if hourly else 0
        if peak_h_val > 0:
            spline_norm = round(spline_val / peak_h_val, 3)

    return jsonify({
        "station":          stn,
        "line":             line,
        "train_time":       train_time,
        "day_type":         day_kor,
        "trains_per_hour":  trains_per_hour,
        "spline_value":     round(spline_val, 1),
        "normal": {
            "per_train":        round(per_train_normal, 1),
            **_crowding_level(per_train_normal, line),
        },
        "event": {
            "present":          bool(event),
            "name":             event["name"] if event else None,
            "venue":            event["venue"] if event else None,
            "category":         event["category"] if event else None,
            "expected_visitors": event["expected_visitors"] if event else 0,
            "addition_per_train": round(event_per_train, 1),
        } if event else {"present": False},
        "estimated": {
            "per_train":        round(total_per_train, 1),
            **_crowding_level(total_per_train, line),
        },
        "cars_per_train":   LINE_CARS.get(line, 6),
        # 데이터 출처·산출 방법 명시 (신뢰성)
        "data_provenance": {
            "baseline_source":  "대구교통공사 역별 일별 시간대별 승하차 인원 (2025-05-31~2026-02-28, 평일 필터)",
            "schedule_source":  "대구교통공사 OpenAPI stationTime.php",
            "load_model":       "노선 단위 누적 carry-over (옵션 C): 노선 첫 역부터 station_id 순서로 차편당 boarding/alighting 누적. 양방향 합산 데이터를 단방향 절반 분배(B/2, A/2)하고 도심 진입 구간에서는 alighting decay 0.5, 도심 진출 구간은 1.0 적용",
            "interpolation":    "시 단위 누적 적재값을 분 단위로 코사인 S-커브 보간",
            "event_addition":   "행사 예상 관중 × 분담률(이동통신+지하철 실측) ÷ 행사 지속 시간 ÷ 시간당 차편",
            "thresholds":       f"객차당 30/60/100명 × 호선 객차수({LINE_CARS.get(line, 6)}량)",
            "limitations":      "OD(역-역 통행) 데이터 부재로 단방향 정확 추정 불가. 양방향 절반 분배는 평균 가정 — 첨두 시간 방향 비대칭은 노선 도심역 경계로 보정",
        },
        # 시간대별 곡선 외부 검증 — 시 공식 도로 카운터 분포와 비교
        "external_validation": {
            "spline_norm":             spline_norm,
            "arterial_ratio_at_hour":  arterial_dist.get(hour_i),
            "boundary_ratio_at_hour":  boundary_dist.get(hour_i),
            "note": ("우리 보간값(지하철 승하차 기반)을 시 공식 도로 카운터 "
                     "시간대 분포와 비교 — 첨두 위치·곡선 형태 일치도 확인용. "
                     "출처: 2025년 대구 교통관련 기초조사 표 3-18·3-20."),
        },
        "segment_loads": segment_loads,
    })


# ─── 환승 경로 ─────────────────────────────────────────
# 대구 도시철도 환승역 — 어느 두 호선이 어디서 환승하는지
TRANSFER_HUBS = {
    frozenset([1, 2]): "반월당",
    frozenset([1, 3]): "명덕",
    frozenset([2, 3]): "청라언덕",
}


@app.route("/api/route")
def api_route():
    """출발·도착 호선이 다를 때 환승 경로 안내 + 역간 소요시간 추정."""
    from flask import request
    try:
        o_line = int(request.args.get("origin_line"))
        d_line = int(request.args.get("dest_line"))
    except (TypeError, ValueError):
        return jsonify({"error": "호선 파라미터가 필요합니다"}), 400

    origin_id = request.args.get("origin_id", "")
    dest_id = request.args.get("dest_id", "")

    if o_line == d_line:
        return jsonify({"transfer_needed": False})

    hub = TRANSFER_HUBS.get(frozenset([o_line, d_line]))
    if not hub:
        return jsonify({"error": "지원하지 않는 환승 조합"}), 400

    # 1호선 환승역 ID 찾기 → 출발역에서 환승역까지 역수 계산
    stations = fe.load_subway_stations_for_map()
    seg1_stops, seg2_stops = 0, 0
    hub_id_o = next((s["id"] for s in stations if s["name"] == hub and s["line"] == o_line), None)
    hub_id_d = next((s["id"] for s in stations if s["name"] == hub and s["line"] == d_line), None)
    if origin_id and hub_id_o:
        seg1_stops = abs(int(origin_id) - int(hub_id_o))
    if dest_id and hub_id_d:
        seg2_stops = abs(int(dest_id) - int(hub_id_d))

    # 평균 정거장당 약 2분 (네이버 지도 실측 기준 ≈ 18분/9정거장)
    per_stop_min = 2.0
    seg1_min = round(seg1_stops * per_stop_min)
    seg2_min = round(seg2_stops * per_stop_min)
    walk_min = 3

    return jsonify({
        "transfer_needed":   True,
        "transfer_station":  hub,
        "from_line":         o_line,
        "to_line":           d_line,
        "seg1_stops":        seg1_stops,
        "seg1_minutes":      seg1_min,
        "seg2_stops":        seg2_stops,
        "seg2_minutes":      seg2_min,
        "walk_minutes":      walk_min,
        "total_minutes":     seg1_min + walk_min + seg2_min,
    })


if __name__ == "__main__":
    # 로컬 개발 전용 — 배포 환경(Render 등)은 gunicorn이 app 객체를 직접 구동 (Procfile 참고)
    # PORT 환경변수 있으면 사용, 없으면 5001 (macOS AirPlay Receiver 5000 포트 충돌 회피)
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", debug=True, port=port)

"""
대구교통공사 OpenAPI — 역별 열차 시각표

URL: https://www.dtro.or.kr/open_content_new/ko/OpenApi/stationTime.php
파라미터: STT_NM(역명), LINE_CD(호선), SCHEDULE_METH(UP/DOWN), SCHEDULE_TYPE(WEEKDAY/SAT/HOLIDAY)
응답: XML (RSS 형식)

주의: 사이트가 SecuiASM 봇 차단을 사용 — 첫 요청에서 sabSignature 추출 후
재요청해야 진짜 데이터 응답이 옴.
"""

import re
import requests
import xml.etree.ElementTree as ET
from typing import Optional

_URL = "https://www.dtro.or.kr/open_content_new/ko/OpenApi/stationTime.php"
_DOMAIN = "www.dtro.or.kr"

# 메모리 캐시 (역·방향·요일별 — 시간표는 자주 안 바뀜). None(실패)도 캐싱.
_cache: dict = {}

# 회로 차단기 — dtro.or.kr은 SECUI 방화벽이 해외 클라우드 IP(예: Render)를
# 차단/지연시킨다. 연속 실패가 누적되면 이후 호출은 HTTP 시도 없이 즉시 None 반환
# → 호출부의 폴백(기본 차편 수)이 동작. 502(워커 타임아웃) 방지.
_consecutive_failures = 0
_api_disabled = False
_FAILURE_THRESHOLD = 2


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15) Gecko/20100101 Firefox/120.0",
        "Referer": "https://www.dtro.or.kr/",
    })
    return s


def _bypass_secui(session: requests.Session, url: str, params: dict,
                  max_retries: int = 2) -> Optional[str]:
    """SecuiASM 우회 — 1차 요청에서 sabSignature 추출 후 쿠키 설정 + 2차 재요청.
    빈 응답 시 새 세션으로 재시도 (SecuiASM이 불안정하게 차단할 때 대응).
    timeout은 짧게(5초) — 차단 환경에서 빠르게 실패해 워커 타임아웃 방지."""
    import time
    for attempt in range(max_retries):
        try:
            r1 = session.get(url, params=params, timeout=5)
            sig = re.search(r"sabSignature\s*=\s*'([^']+)'", r1.text)
            if sig:
                session.cookies.set("sabFingerPrint", f"1920,1080,{_DOMAIN}",
                                    domain=_DOMAIN, path="/")
                session.cookies.set("sabSignature", sig.group(1),
                                    domain=_DOMAIN, path="/")
                r2 = session.get(url, params=params, timeout=5)
                text = r2.text
            else:
                # 이미 통과한 상태면 r1이 곧 데이터
                text = r1.text

            if "<apiData" in text:
                return text
            # 빈 응답 — 잠시 기다린 후 새 세션으로 재시도
            session.cookies.clear()
            time.sleep(0.4)
        except Exception as e:
            print(f"⚠️  DTRO 봇 차단 우회 오류 (시도 {attempt+1}): {e}")
            time.sleep(0.4)
    return None


def _parse_schedule_xml(xml_text: str) -> Optional[dict]:
    """응답 XML 파싱.
    Returns: {line, station_code, station_name, direction, trains: [{time, destination}, ...]}
    """
    try:
        root = ET.fromstring(xml_text)
        item = root.find(".//apiData")
        if item is None:
            return None
        line = item.findtext("LINE_NO", "").strip()
        code = item.findtext("STT_CD", "").strip()
        name = item.findtext("STT_NM", "").strip()
        meth = item.findtext("SCHEDULE_METH", "").strip()
        sched = item.findtext("SCHEDULE", "").strip()

        trains = []
        for t in sched.split(","):
            t = t.strip()
            if not t:
                continue
            # "6:48:00(안심)" 형태 → 시간 + 종착역 분리
            m = re.match(r"(\d{1,2}:\d{2})(?::\d{2})?\s*(?:\(([^)]+)\))?", t)
            if not m:
                continue
            trains.append({"time": m.group(1), "destination": m.group(2)})

        # DTRO API는 시간대 내부에서 역순(예: 18:59→18:03)으로 반환. 시각 오름차순 정렬.
        def _to_min(s: str) -> int:
            try:
                hh, mm = s.split(":")[:2]
                return int(hh) * 60 + int(mm)
            except (ValueError, AttributeError):
                return 0
        trains.sort(key=lambda x: _to_min(x["time"]))

        return {
            "line":         int(line) if line.isdigit() else line,
            "station_code": code,
            "station_name": name,
            "direction":    meth,
            "trains":       trains,
        }
    except ET.ParseError as e:
        print(f"⚠️  시간표 XML 파싱 오류: {e}")
        return None


def _synthesize_schedule(stt_nm: str, line_cd: int, schedule_meth: str,
                         schedule_type: str) -> dict:
    """API 미지원 호선용 합성 시간표.
    대구 도시철도 평균 운행 시각을 가정해 시간표를 생성한다.
    """
    # (start_h, start_m, end_h, end_m) — 운행 시각
    OP_HOURS = {
        "WEEKDAY": (5, 30, 23, 30),
        "SAT":     (5, 30, 23, 30),
        "HOLIDAY": (5, 30, 23, 30),
    }
    # 시간대별 운행 간격(분) — (start_h, end_h, interval_min)
    INTERVALS = {
        "WEEKDAY": [
            (5, 7, 8),     # 첫차~07시: 8분 간격
            (7, 9, 5),     # 출근 시간: 5분
            (9, 17, 7),    # 낮: 7분
            (17, 19, 5),   # 퇴근 시간: 5분
            (19, 24, 8),   # 저녁: 8분
        ],
        "SAT": [(5, 24, 8)],     # 토요일 일괄 8분
        "HOLIDAY": [(5, 24, 10)], # 일·공휴일 일괄 10분
    }
    sh, sm, eh, em = OP_HOURS.get(schedule_type, OP_HOURS["WEEKDAY"])
    intervals = INTERVALS.get(schedule_type, INTERVALS["WEEKDAY"])

    trains = []
    h, m = sh, sm
    while (h, m) <= (eh, em):
        trains.append({"time": f"{h}:{m:02d}", "destination": None})
        # 현재 시각의 간격 찾기
        gap = next((iv for s, e, iv in intervals if s <= h < e), 8)
        m += gap
        while m >= 60:
            m -= 60
            h += 1

    return {
        "line":         line_cd,
        "station_code": "",
        "station_name": stt_nm,
        "direction":    "하행" if schedule_meth == "DOWN" else "상행",
        "trains":       trains,
        "_synthetic":   True,   # 합성 데이터 표시
    }


def fetch_schedule(stt_nm: str, line_cd: int, schedule_meth: str = "DOWN",
                   schedule_type: str = "WEEKDAY") -> Optional[dict]:
    """
    특정 역·호선·방향·요일의 열차 시각표 조회.

    현재 대구교통공사 OpenAPI는 1호선 데이터만 응답한다(2·3호선 빈 응답).
    합성·임의 시간표를 만들지 않고, 미지원 호선은 None을 반환한다.
    (※ _synthesize_schedule 함수는 정직성 원칙에 따라 호출하지 않음.)
    """
    global _consecutive_failures, _api_disabled

    cache_key = (stt_nm, line_cd, schedule_meth, schedule_type)
    if cache_key in _cache:
        return _cache[cache_key]

    # 회로 차단 — 누적 실패 시 HTTP 시도 없이 즉시 None (폴백 동작)
    if _api_disabled:
        return None

    # 정확한 파라미터 조합: STT_NM + LINE_NO
    # (문서엔 STN_NM·LINE_CD로 적혀있지만 실제 API는 STT_NM·LINE_NO만 정상 응답)
    params = {
        "STT_NM":        stt_nm,
        "LINE_NO":       str(line_cd),
        "SCHEDULE_METH": schedule_meth,
        "SCHEDULE_TYPE": schedule_type,
    }
    session = _new_session()
    xml = _bypass_secui(session, _URL, params)
    result = _parse_schedule_xml(xml) if xml else None

    # 성공·실패 모두 캐싱 — 같은 키 재호출 시 외부 API 재시도 안 함
    _cache[cache_key] = result
    if result:
        _consecutive_failures = 0
    else:
        _consecutive_failures += 1
        if _consecutive_failures >= _FAILURE_THRESHOLD and not _api_disabled:
            _api_disabled = True
            print(f"⚠️  DTRO 시간표 API 연속 {_consecutive_failures}회 실패 — "
                  f"이후 호출 차단(폴백 차편 수 사용). 외부 IP 차단 가능성.")
    return result

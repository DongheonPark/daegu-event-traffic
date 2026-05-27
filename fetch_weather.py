"""
기상청 단기예보 API — 행사 당일 날씨 조회
getVilageFcst: 오늘 기준 최대 3일 이내 예보 제공
"""

import requests
import os
from datetime import datetime, timedelta
from typing import Optional

_API_BASE = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"

# 대구광역시 격자 좌표 (중구 기준)
_DAEGU_NX = 89
_DAEGU_NY = 77

# getVilageFcst 발표 시각 (매일 8회)
_BASE_TIMES = ["0200", "0500", "0800", "1100", "1400", "1700", "2000", "2300"]

# 같은 발표(base_date, base_time)의 1000건 응답은 변하지 않으므로
# 모듈 내 dict 캐시로 보관 → /analyze 매 클릭마다 외부 API 호출 제거.
_forecast_cache: dict = {}

_SKY_LABEL = {1: "맑음", 3: "구름많음", 4: "흐림"}
_SKY_EMOJI = {1: "☀️", 3: "⛅", 4: "☁️"}
_PTY_LABEL = {0: "없음", 1: "비", 2: "비/눈", 3: "눈", 4: "소나기"}
_PTY_EMOJI = {0: "", 1: "🌧️", 2: "🌨️", 3: "❄️", 4: "🌦️"}


def _latest_base(now: datetime) -> tuple[str, str]:
    """현재 시각 기준으로 가장 최근 발표 (base_date, base_time) 반환."""
    # 발표 후 약 10분이 지나야 데이터가 완성되므로 -10분 여유
    t = now - timedelta(minutes=10)
    t_hhmm = t.strftime("%H%M")
    # 최신 발표 시각 (발표시각 이전 중 가장 큰 값)
    base_time = "2300"
    base_date = (t - timedelta(days=1)).strftime("%Y%m%d")
    for bt in _BASE_TIMES:
        if t_hhmm >= bt:
            base_time = bt
            base_date = t.strftime("%Y%m%d")
    return base_date, base_time


def get_event_weather(event_date: str, event_hour: int, api_key: str = None) -> Optional[dict]:
    """
    행사 당일 특정 시각의 기상 예보를 반환.
    event_date: "YYYY-MM-DD"
    event_hour: 0-23 (정수)
    반환: {sky, sky_emoji, pty, pty_emoji, tmp, pop, reh, rain_factor}
           또는 None (예보 범위 초과 or API 오류)
    """
    key = api_key or os.environ.get("WEATHER_API_KEY", "")
    if not key:
        return None

    now = datetime.now()
    target_date = datetime.strptime(event_date, "%Y-%m-%d").date()
    today = now.date()
    days_ahead = (target_date - today).days

    # getVilageFcst는 오늘 포함 최대 3일 예보
    if days_ahead < 0 or days_ahead > 3:
        return None

    base_date, base_time = _latest_base(now)
    fcst_date = target_date.strftime("%Y%m%d")
    fcst_time = f"{event_hour:02d}00"

    # 같은 발표 사이클이면 캐시 hit — 매 분석 페이지 클릭마다 외부 호출 안 함.
    cache_key = (base_date, base_time)
    items = _forecast_cache.get(cache_key)
    if items is None:
        try:
            resp = requests.get(
                f"{_API_BASE}/getVilageFcst",
                params={
                    "serviceKey": key,
                    "pageNo": "1",
                    "numOfRows": "1000",
                    "dataType": "JSON",
                    "base_date": base_date,
                    "base_time": base_time,
                    "nx": _DAEGU_NX,
                    "ny": _DAEGU_NY,
                },
                timeout=6,
            )
            resp.raise_for_status()
            items = resp.json()["response"]["body"]["items"]["item"]
            _forecast_cache[cache_key] = items
        except Exception as e:
            print(f"⚠️  날씨 API 오류: {e}")
            return None

    # 특정 날짜·시각의 예보 항목 추출
    point = {i["category"]: i["fcstValue"]
             for i in items
             if i["fcstDate"] == fcst_date and i["fcstTime"] == fcst_time}

    if not point:
        # 해당 시각 예보가 없으면 가장 가까운 시간대 사용
        available = sorted(
            {i["fcstTime"] for i in items if i["fcstDate"] == fcst_date}
        )
        if not available:
            return None
        closest = min(available, key=lambda t: abs(int(t[:2]) - event_hour))
        point = {i["category"]: i["fcstValue"]
                 for i in items
                 if i["fcstDate"] == fcst_date and i["fcstTime"] == closest}

    try:
        sky = int(point.get("SKY", 1))
        pty = int(point.get("PTY", 0))
        tmp = float(point.get("TMP", 20))
        pop = int(point.get("POP", 0))
        reh = int(point.get("REH", 50))
    except (ValueError, TypeError):
        return None

    # 강수 시 지하철 이용률 가중치: 비/소나기 +15%, 눈 +10%
    rain_factor = 1.0
    if pty in (1, 4):
        rain_factor = 1.15
    elif pty in (2, 3):
        rain_factor = 1.10

    return {
        "sky": _SKY_LABEL.get(sky, "알 수 없음"),
        "sky_emoji": _SKY_EMOJI.get(sky, "🌤️"),
        "pty": _PTY_LABEL.get(pty, "알 수 없음"),
        "pty_emoji": _PTY_EMOJI.get(pty, ""),
        "tmp": tmp,
        "pop": pop,
        "reh": reh,
        "rain_factor": rain_factor,
    }

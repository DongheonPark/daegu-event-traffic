"""
Gemini API 호출 래퍼

용도:
 - 운영기관 대시보드: 행사별 전광판 안내 문구 자동 생성 (3종)
 - 시민 결과 화면: A/B/C/D 케이스별 개인화 추천 메시지

토큰 효율성·시연 안정성:
 - 행사·조합별 1회 호출 후 **디스크 파일 캐시** (ai_cache.json) → 서버 재시작 후에도 유지
 - 메모리 캐시도 병행 → 같은 프로세스 내 중복 호출 즉시 hit
 - quota 초과(429) 또는 키 미설정 시 폴백 메시지로 흐름 안 끊김
 - 워밍업: warmup_ai_cache.py 한 번 돌리면 행사 전체 캐시 생성 → 시연 중 API 호출 0
"""

import os
import json
import requests
from typing import Optional


_GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-2.5-flash:generateContent"
)

_CACHE_PATH = os.path.join(os.path.dirname(__file__), "ai_cache.json")

# 메모리 캐시 + 디스크 캐시 — 시작 시 디스크에서 로드, 매 호출 시 갱신·저장
_cache: dict = {}
_cache_loaded = False


def _load_cache() -> None:
    """디스크 캐시 로드 (한 번만)."""
    global _cache, _cache_loaded
    if _cache_loaded:
        return
    _cache_loaded = True
    if os.path.exists(_CACHE_PATH):
        try:
            with open(_CACHE_PATH, encoding="utf-8") as f:
                _cache = json.load(f)
            print(f"🤖 AI 캐시 로드: {len(_cache)}건 ({os.path.basename(_CACHE_PATH)})")
        except Exception as e:
            print(f"⚠️  AI 캐시 로드 오류: {e}")
            _cache = {}


def _save_cache() -> None:
    """디스크 캐시 저장 (atomic write)."""
    try:
        tmp = _CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CACHE_PATH)
    except Exception as e:
        print(f"⚠️  AI 캐시 저장 오류: {e}")


def _key() -> str:
    return os.environ.get("GEMINI_API_KEY", "").strip()


def is_available() -> bool:
    return bool(_key())


def generate(prompt: str, *, max_tokens: int = 400,
             cache_key: Optional[str] = None) -> Optional[str]:
    """Gemini로 텍스트 생성.
    캐시 우선 → 메모리 → 디스크에 저장. quota 초과·키 없음 시 None 반환.
    """
    _load_cache()

    # 캐시 hit (시연 중 99% 여기서 끝)
    if cache_key and cache_key in _cache:
        return _cache[cache_key]

    # 키 없으면 호출 안 함
    key = _key()
    if not key:
        return None

    try:
        r = requests.post(
            _GEMINI_URL,
            params={"key": key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.5,
                    # gemini-2.5는 thinking 모드가 출력 토큰을 소비 → 단순 작업엔 비활성화
                    "thinkingConfig": {"thinkingBudget": 0},
                    # 잘림 방지: 충분히 크게 잡음 (캐시되므로 비용 일회성)
                    "maxOutputTokens": max(max_tokens, 1024),
                },
            },
            timeout=15,
        )
        if r.status_code == 429:
            print("⚠️  Gemini quota 초과 — 폴백 사용 (캐시 워밍업 필요 시 warmup_ai_cache.py 실행)")
            return None
        if not r.ok:
            print(f"⚠️  Gemini {r.status_code}: {r.text[:200]}")
            return None
        data = r.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if cache_key:
            _cache[cache_key] = text
            _save_cache()
        return text
    except Exception as e:
        print(f"⚠️  Gemini 호출 오류: {e}")
        return None


# ============================================================
# 1. 전광판 안내 문구 (운영기관용)
# ============================================================
def generate_display_messages(event: dict) -> dict:
    """행사 정보로 전광판 문구 3종 생성.
    Returns: {"arrival": ..., "departure": ..., "general": ..., "by_ai": bool}
    """
    cache_key = f"display:{event.get('name')}:{event.get('event_date')}"
    _load_cache()

    # 캐시 hit 시 by_ai 플래그도 함께 복원
    if cache_key in _cache:
        cached = _cache[cache_key]
        if isinstance(cached, dict) and "arrival" in cached:
            return {**cached, "by_ai": True}

    if not is_available():
        return _fallback_display(event)

    venue = event.get("venue", "")
    line = event.get("line", "")
    nearby = event.get("nearby_stations", [])
    nearby_str = "·".join(nearby) if nearby else "지하철 미접근"
    visitors = event.get("expected_visitors", 0)
    st, et = event.get("start_time", 18), event.get("end_time", 21)

    prompt = f"""대구 도시철도 운영기관용 전광판 안내 문구 3종을 작성하세요.

행사 정보:
- 행사명: {event.get('name')}
- 행사장: {venue} ({line})
- 인근역: {nearby_str}
- 시간: {st}:00 ~ {et}:00
- 예상 관중: {visitors:,}명

다음 JSON 형식으로만 응답하세요. 다른 텍스트는 절대 포함하지 마세요.
{{
  "arrival": "입장 시간대(시작 1시간 전~) 안내 — 한 줄, 60자 이내, 정중한 존댓말",
  "departure": "퇴장 시간대(종료~1시간 후) 안내 — 한 줄, 60자 이내",
  "general": "행사 전반 안내 — 한 줄, 60자 이내, 시간·역명 포함"
}}"""

    raw = generate(prompt, max_tokens=300)  # cache_key 안 넘김 — 아래에서 직접 dict로 저장
    if not raw:
        return _fallback_display(event)

    # JSON 추출 (코드 블록 제거)
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1] if "```" in raw[3:] else raw
        if raw.startswith("json"):
            raw = raw[4:].strip()
    try:
        data = json.loads(raw)
        result = {
            "arrival":   data.get("arrival", ""),
            "departure": data.get("departure", ""),
            "general":   data.get("general", ""),
        }
        _cache[cache_key] = result
        _save_cache()
        return {**result, "by_ai": True}
    except json.JSONDecodeError:
        print(f"⚠️  Gemini 응답 JSON 파싱 실패: {raw[:200]}")
        return _fallback_display(event)


def _fallback_display(event: dict) -> dict:
    """Gemini 미사용 시 템플릿 폴백."""
    venue = event.get("venue", "")
    nearby = event.get("nearby_stations", [])
    station = nearby[0] if nearby else venue
    st, et = event.get("start_time", 18), event.get("end_time", 21)
    name = event.get("name", "행사")
    return {
        "arrival":   f"{st}:00 {name} 입장객으로 {station}역 일대 혼잡 예상. 시간 조정을 권장합니다.",
        "departure": f"{et}:00 {name} 종료 후 {station}역 승차 혼잡 예상. 인근 정류장 이용을 권장합니다.",
        "general":   f"오늘 {st}:00~{et}:00 {name}으로 {station}역 일대 혼잡 예상됩니다.",
        "by_ai":     False,
    }


# ============================================================
# 2. 시민 추천 메시지 (A/B/C/D 케이스)
# ============================================================
def generate_recommendation(case: str, ctx: dict) -> Optional[str]:
    """A/B/C/D 케이스별 자연어 추천. ctx는 from·to·time·event 등."""
    cache_key = (f"rec:{case}:{ctx.get('from_name')}:{ctx.get('to_name')}:"
                 f"{ctx.get('check_time_str')}:{ctx.get('event_name')}")
    _load_cache()
    if cache_key in _cache:
        return _cache[cache_key]
    if not is_available():
        return None

    case_desc = {
        "A": "행사장으로 가는 지하철 권역 이용자",
        "B": "행사장으로 가는 버스 권역 이용자 (지하철 미접근)",
        "C": "행사와 무관하지만 경로가 영향권을 지나가는 일반 시민",
        "D": "행사 영향 없는 일반 시민",
    }.get(case, "")

    prompt = f"""대구 행사 교통 혼잡 안내 서비스의 추천 메시지를 작성하세요.

사용자 상황:
- 분류: {case_desc}
- 출발: {ctx.get('from_name', '?')}
- 목적: {ctx.get('to_name', '?')}
- 시각: {ctx.get('check_time_str', '?')}
- 관련 행사: {ctx.get('event_name', '없음')}
- 시간 겹침: {'예' if ctx.get('time_overlap') else '아니오'}

요구사항:
- 2~3문장, 한국어 존댓말
- 구체적 시간·역명 포함
- "혼잡합니다" 단정 표현보다 "혼잡이 예상됩니다" 같은 추정 표현
- 광고·과장 표현 금지
- 줄바꿈 없이 한 단락"""

    return generate(prompt, max_tokens=250, cache_key=cache_key)


# ============================================================
# 3. 분석 페이지 자연어 요약 (daegu_event_traffic.py에서 사용)
# ============================================================
def generate_congestion_summary(event: dict, congestion: dict, forecast: dict) -> Optional[str]:
    """행사 혼잡도 시뮬레이션 요약 — 분석 페이지(/analyze/<idx>)에서 호출.
    캐시 우선. quota 초과·키 없음 시 None.
    """
    cache_key = (f"summary:{event.get('name')}:{event.get('event_date')}:"
                 f"{congestion.get('congestion_level')}:{forecast.get('peak_hour')}")
    _load_cache()
    if cache_key in _cache:
        return _cache[cache_key]
    if not is_available():
        return None

    hourly_lines = "\n".join(
        f"  - {h}시: {info.get('level','')}"
        for h, info in (forecast.get("hourly", {}) or {}).items()
        if info.get("level") in ("혼잡", "매우 혼잡", "극혼잡")
    )

    prompt = f"""다음 행사의 교통 혼잡도 예측을 3문단 정도의 자연스러운 한국어 보고문으로 작성하세요.

요구사항:
- 어느 시간대에 얼마나 혼잡할 것으로 예상되는지 중심으로 작성하세요.
- 마지막 문단에 혼잡이 완화되는 예상 시각을 언급하세요.

=== 행사 정보 ===
- 행사명: {event.get('name')}
- 장소: {event.get('venue')}
- 일시: {event.get('event_date')} ({event.get('day_type','')}) {event.get('start_time')}시 ~ {event.get('end_time')}시
- 예상 방문객: {event.get('expected_visitors', 0):,}명
- 인근 지하철역: {', '.join(event.get('nearby_stations') or [])} ({event.get('line','')})

=== 시뮬레이션 결과 ===
- 전체 혼잡도 수준: {congestion.get('congestion_level')} (평소 대비 {congestion.get('congestion_ratio', 0):.0%})
- 지하철 예상 수용 인원: 약 {congestion.get('subway_capacity', 0):,}명
- 예상 피크 시각: {forecast.get('peak_hour')}시 ({forecast.get('peak_level','')})
- 혼잡 예상 시간대:
{hourly_lines if hourly_lines else "  - 전 시간대 여유"}
"""
    return generate(prompt, max_tokens=600, cache_key=cache_key)

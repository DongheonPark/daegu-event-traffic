"""
Gemini AI 캐시 워밍업 스크립트
=================================

시연 직전 한 번만 실행 → ai_cache.json에 모든 행사·시민 시나리오 응답을 미리 생성.
이후 서버 운영 중에는 API 호출 0회, quota 압력 0.

사용법:
  python3 warmup_ai_cache.py

환경변수:
  GEMINI_API_KEY — 환경에 설정돼 있어야 함 (서버시작.command 참고)

생성 항목:
  1) 행사 N개 × 운영자 전광판 문구 3종 (display)
  2) 자주 사용될 시민 시나리오 N개 × A/B/C/D 추천 (rec)
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fetch_ai as fai
import fetch_events as fe


def warmup_summary_messages(events: list) -> tuple:
    """행사 분석 페이지(/analyze)에서 쓰는 summary 캐시 생성.

    매 페이지 클릭마다 Gemini를 호출하지 않도록, run_analysis를 한 번씩 돌려
    'summary:{name}:{date}:{level}:{peak_hour}' 키의 캐시를 채운다.
    daegu_event_traffic.run_analysis가 generate_llm_response → fai.generate를
    호출하면서 자동으로 _cache·디스크에 저장된다.
    """
    import daegu_event_traffic as det

    df, col_map = det.load_subway_data("daegu_subway.csv")
    n_hit = n_miss = n_skip = 0
    for e in events:
        if not e.get("nearby_stations"):
            n_skip += 1
            continue
        try:
            # save_report=False로 호출 — 디스크 파일 생성하지 않음.
            det.run_analysis(e, df=df, col_map=col_map, save_report=False)
            n_miss += 1
            print(f"  ✅ {e.get('name')} ({e.get('event_date')})")
        except Exception as ex:
            print(f"  ⚠️  {e.get('name')} 실패: {ex}")
        time.sleep(0.5)
    return n_hit, n_miss, n_skip


def warmup_display_messages(events: list) -> int:
    """행사별 전광판 문구 3종 캐시 생성."""
    n_hit = n_miss = 0
    for e in events:
        before = e.get("name"), e.get("event_date")
        cache_key = f"display:{before[0]}:{before[1]}"
        fai._load_cache()
        if cache_key in fai._cache:
            n_hit += 1
            continue
        result = fai.generate_display_messages(e)
        if result.get("by_ai"):
            n_miss += 1
            print(f"  ✅ {before[0]} ({before[1]})")
        else:
            print(f"  ⚠️  {before[0]} 폴백 (quota 또는 키 문제)")
        time.sleep(0.5)   # rate limit (15 RPM 안전권)
    return n_hit, n_miss


def warmup_recommendations() -> tuple:
    """대표적 시민 시나리오 미리 캐시 (자주 입력될 만한 조합)."""
    scenarios = []
    today = "2026-05-16 18:00"
    venues = list(fe.VENUE_DB.keys())[:6]
    for venue in venues:
        scenarios.append(("A", {
            "from_name": "반월당", "to_name": venue, "check_time_str": today,
            "event_name": f"{venue} 행사", "time_overlap": True,
        }))
        scenarios.append(("D", {
            "from_name": "동대구", "to_name": "수성구청", "check_time_str": today,
            "event_name": "없음", "time_overlap": False,
        }))
    n_hit = n_miss = 0
    for case, ctx in scenarios:
        cache_key = (f"rec:{case}:{ctx['from_name']}:{ctx['to_name']}:"
                     f"{ctx['check_time_str']}:{ctx['event_name']}")
        fai._load_cache()
        if cache_key in fai._cache:
            n_hit += 1
            continue
        text = fai.generate_recommendation(case, ctx)
        if text:
            n_miss += 1
            print(f"  ✅ [{case}] {ctx['from_name']} → {ctx['to_name']}")
        else:
            print(f"  ⚠️  [{case}] 폴백")
        time.sleep(0.5)
    return n_hit, n_miss


def main():
    if not fai.is_available():
        print("❌ GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")
        print("   서버시작.command를 source 하거나 export 후 재실행하세요.")
        sys.exit(1)

    print("=" * 60)
    print(" 🤖 Gemini AI 캐시 워밍업")
    print("=" * 60)

    events = fe.get_all_events()
    print(f"\n[1] 행사 {len(events)}건 전광판 문구 캐시 생성")
    print("-" * 60)
    h1, m1 = warmup_display_messages(events)
    print(f"   캐시 hit {h1} · 새로 생성 {m1}")

    print(f"\n[2] 시민 추천 메시지 캐시 생성")
    print("-" * 60)
    h2, m2 = warmup_recommendations()
    print(f"   캐시 hit {h2} · 새로 생성 {m2}")

    print(f"\n[3] 분석 페이지 summary 캐시 생성 (행사 {len(events)}건)")
    print("-" * 60)
    h3, m3, s3 = warmup_summary_messages(events)
    print(f"   새로 생성 {m3} · 지하철 미접근 행사 {s3}건 스킵")

    print("\n" + "=" * 60)
    print(f" ✅ 완료: 총 {h1+m1+h2+m2+m3}건 캐시 (신규 {m1+m2+m3}, 기존 {h1+h2})")
    print(f"    파일: {fai._CACHE_PATH}")
    print("=" * 60)


if __name__ == "__main__":
    main()

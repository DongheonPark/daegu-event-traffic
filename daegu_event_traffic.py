# ============================================================
# 대구 이벤트 교통 혼잡 예측 시스템
# ============================================================
# 필요한 라이브러리 설치 (Google Colab 또는 처음 실행 시):
# !pip install pandas folium google-generativeai
# ============================================================

import pandas as pd
import folium
import os
import warnings
from datetime import datetime

warnings.filterwarnings("ignore")

# TODO: 대구 버스 실시간 API 연동
# API: https://www.data.go.kr/data/15139134/openapi.do
# 정류소별 버스 도착예정정보 실시간 조회 가능

# TODO: 대구 주차장 실시간 혼잡도 API 연동
# API: https://pis.daegu.go.kr/opendata/

# TODO: KBO 경기 일정 자동 수집 (현재는 수동 입력)
# KBO 공식 API 없음 → 크롤링 필요

# TODO: 문화체육관광부 공연행사 API 연동으로 행사 자동 감지
# API: data.go.kr 전국공연행사정보표준데이터


# ============================================================
# Gemini API 설정
# ============================================================
try:
    import google.generativeai as genai

    # API 키는 환경변수에서 읽거나 아래에 직접 입력
    # 환경변수 설정 예시: export GEMINI_API_KEY="your_key"
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

    if GEMINI_API_KEY:
        genai.configure(api_key=GEMINI_API_KEY)
        gemini_model = genai.GenerativeModel("gemini-2.5-flash")
        GEMINI_AVAILABLE = True
    else:
        GEMINI_AVAILABLE = False
        print("⚠️  Gemini API 키가 설정되지 않았습니다. AI 분석은 건너뜁니다.")
        print("   GEMINI_API_KEY 환경변수를 설정하거나 코드에서 직접 입력해주세요.")

except ImportError:
    GEMINI_AVAILABLE = False
    print("⚠️  google-generativeai 라이브러리가 없습니다. pip install google-generativeai")



# ============================================================
# 컬럼명 자동 탐지용 키워드 맵핑 테이블
# ============================================================
COLUMN_KEYWORDS = {
    "station": ["역명", "역 명", "station", "정거장", "역이름", "역_명"],
    "line": ["호선", "호선명", "line", "노선", "노선명"],
    "date": ["일자", "날짜", "date", "ymd", "일", "기준일"],
    "hour": ["시간", "시간대", "hour", "시", "시간(시)"],
    "boarding": ["승차", "승차인원", "승차수", "boarding", "탑승"],
    "alighting": ["하차", "하차인원", "하차수", "alighting", "하차객"],
    "day_type": ["요일", "day", "요일구분", "평일토일"],
}


def _find_column(df_columns, keyword_list):
    """
    컬럼 목록에서 키워드에 해당하는 컬럼명을 찾아 반환.
    대소문자·공백 무시해서 유사 매칭 시도.
    """
    cols_lower = {c.lower().replace(" ", ""): c for c in df_columns}
    for kw in keyword_list:
        kw_clean = kw.lower().replace(" ", "")
        if kw_clean in cols_lower:
            return cols_lower[kw_clean]
    return None


def _detect_columns(df):
    """
    DataFrame에서 필요한 컬럼들을 자동으로 탐지하고
    표준 이름 → 실제 컬럼명 매핑 딕셔너리 반환.
    찾지 못한 컬럼은 None으로 표시.
    """
    mapping = {}
    for standard_name, keywords in COLUMN_KEYWORDS.items():
        found = _find_column(df.columns.tolist(), keywords)
        mapping[standard_name] = found
    return mapping


# ============================================================
# 함수 1: CSV 파일 로드 및 전처리
# ============================================================
def _load_raw_csv(filepath: str) -> "pd.DataFrame | None":
    """단일 CSV 파일 로드 (인코딩 자동 감지)."""
    for enc in ["euc-kr", "cp949", "utf-8-sig", "utf-8"]:
        try:
            return pd.read_csv(filepath, encoding=enc)
        except (UnicodeDecodeError, Exception):
            continue
    return None


def _collect_raw_dataframes(filepath: str) -> "pd.DataFrame | None":
    """
    filepath가 폴더면 연도별 최신 파일(중복 없이 전체 월 포함)만 선택해 합산.
    파일이면 단일 파일로 로드.
    공공데이터포털 누적 포맷(파일명 = 해당 연월까지 누적) 처리.
    """
    import re as _re

    if os.path.isdir(filepath):
        files = sorted(os.listdir(filepath))
        csv_files = [f for f in files if f.endswith(".csv")]
        if not csv_files:
            print(f"❌ 폴더에 CSV 파일이 없습니다: {filepath}")
            return None

        # 파일명에서 연도 추출 → 연도별로 가장 마지막(누적 최대) 파일 선택
        year_latest: dict = {}
        for f in csv_files:
            m = _re.search(r"(\d{4})(\d{2})\d{2}", f)
            if m:
                year = int(m.group(1))
                year_latest[year] = f  # 정렬돼 있으므로 마지막이 최신

        print(f"📂 폴더 로드: 연도별 최신 파일 {list(year_latest.values())}")
        dfs = []
        for year, fname in sorted(year_latest.items()):
            df = _load_raw_csv(os.path.join(filepath, fname))
            if df is not None:
                df["년"] = year
                dfs.append(df)
                print(f"   {year}년: {fname} ({len(df):,}행)")
        return pd.concat(dfs, ignore_index=True) if dfs else None

    else:
        if not os.path.exists(filepath):
            print(f"❌ CSV 파일을 찾을 수 없습니다: {filepath}")
            print("   공공데이터포털에서 '대구교통공사_역별일별시간별승하차인원현황'을 다운로드해주세요.")
            return None
        print(f"📂 파일 로드 중: {filepath}")
        return _load_raw_csv(filepath)


def load_subway_data(filepath="daegu_subway.csv"):
    """
    대구 도시철도 승하차 데이터를 로드하고 가로형 → 세로형 변환.
    filepath가 폴더면 연도별 최신(누적) 파일을 자동 선택해 합산.

    전처리 캐시(csv/subway_processed.pkl)가 있으면 melt를 생략하고 바로 로드.
    melt는 변환 중 메모리가 429MB까지 치솟아 512MB 등급 배포 환경에서 OOM 유발 —
    캐시 사용 시 peak가 ~70MB로 떨어진다. 캐시는 warmup_ai_cache.py 또는
    원본 CSV 변경 시 재생성 (아래 _save_subway_cache 참고).

    Returns:
        tuple: (DataFrame, 컬럼 매핑 딕셔너리) 또는 (None, None)
    """
    _pkl = os.path.join(os.path.dirname(__file__), "csv", "subway_processed.pkl")
    if os.path.exists(_pkl):
        try:
            cached = pd.read_pickle(_pkl)
            print(f"📦 지하철 전처리 캐시 로드: {len(cached['df']):,}행 (melt 생략)")
            return cached["df"], cached["col_map"]
        except Exception as e:
            print(f"⚠️  지하철 캐시 로드 실패 ({e}) — 원본 CSV에서 재생성")

    df_raw = _collect_raw_dataframes(filepath)
    if df_raw is None:
        return None, None

    print(f"\n📋 원본 컬럼 목록 ({len(df_raw.columns)}개): {df_raw.columns.tolist()}")

    # --- 가로형 → 세로형 변환 ---
    # 이 CSV는 "05시-06시", "06시-07시" 형태 컬럼에 인원수가 담긴 가로형 포맷.
    # get_normal_traffic이 사용할 수 있도록 (역명, hour, boarding, alighting) 세로형으로 변환.

    # 시간대 컬럼 식별 (숫자로 시작하는 "NN시-NN시" 패턴)
    import re as _re
    time_cols = [c for c in df_raw.columns if _re.match(r"\d+시-\d+시", str(c))]

    # 역명 컬럼 탐지
    station_col = _find_column(df_raw.columns.tolist(), COLUMN_KEYWORDS["station"])
    type_col = _find_column(df_raw.columns.tolist(), ["승하차", "구분", "type"])

    if time_cols and station_col and type_col:
        print(f"   시간대 컬럼 {len(time_cols)}개 감지 → 세로형으로 변환 중...")

        # 시간대 컬럼 숫자 변환 (int32 — 메모리 절약)
        for tc in time_cols:
            df_raw[tc] = pd.to_numeric(
                df_raw[tc].astype(str).str.replace(",", "", regex=False), errors="coerce"
            ).fillna(0).astype("int32")

        # 메모리 최적화 — melt 전에 df_raw 다운캐스트 (Render 512MB 등급 대응).
        # 역명을 category로 두면 melt로 19배 늘어난 행에서도 코드값만 복제돼 peak가 급감.
        df_raw[station_col] = df_raw[station_col].astype("category")
        for _ic in df_raw.columns:
            if (_ic not in time_cols and _ic != station_col
                    and pd.api.types.is_integer_dtype(df_raw[_ic])):
                df_raw[_ic] = pd.to_numeric(df_raw[_ic], downcast="integer")

        # 승차 / 하차 분리
        df_board = df_raw[df_raw[type_col].astype(str).str.contains("승차", na=False)].copy()
        df_alight = df_raw[df_raw[type_col].astype(str).str.contains("하차", na=False)].copy()

        # 각각 melt (가로 → 세로)
        id_cols = [c for c in df_raw.columns if c not in time_cols and c != type_col and c != "일계"]
        df_b = df_board.melt(id_vars=id_cols, value_vars=time_cols, var_name="시간대", value_name="boarding")
        df_a = df_alight.melt(id_vars=id_cols, value_vars=time_cols, var_name="시간대", value_name="alighting")

        # "05시-06시" → 시작 시각 정수 추출 (5, 6, 7, ...)
        def _extract_hour(s):
            m = _re.match(r"(\d+)시", str(s))
            return int(m.group(1)) if m else None

        df_b["hour"] = df_b["시간대"].apply(_extract_hour)
        df_a["hour"] = df_a["시간대"].apply(_extract_hour)

        # 합치기: 역명 + hour 기준으로 merge
        merge_keys = [station_col, "hour"] + [c for c in id_cols if c not in [station_col]]
        df = pd.merge(
            df_b[id_cols + ["hour", "boarding"]],
            df_a[id_cols + ["hour", "alighting"]],
            on=merge_keys,
            how="outer",
        )
        # outer merge 결측은 값 컬럼(boarding/alighting)에만 발생 —
        # id 컬럼은 merge key라 결측 없음. category 컬럼 .fillna(0) 충돌 회피.
        df["boarding"] = df["boarding"].fillna(0)
        df["alighting"] = df["alighting"].fillna(0)

        # 최종 df 메모리 최적화 — 110MB → ~12MB
        df[station_col] = df[station_col].astype("category")
        df["hour"] = df["hour"].astype("int8")
        for _c in ("boarding", "alighting"):
            df[_c] = pd.to_numeric(df[_c], downcast="integer")

        # 표준 컬럼 매핑 (이미 boarding/alighting/hour 컬럼이 존재)
        col_map = {
            "station": station_col,
            "hour": "hour",
            "boarding": "boarding",
            "alighting": "alighting",
            "line": _find_column(df.columns.tolist(), COLUMN_KEYWORDS["line"]),
            "date": _find_column(df.columns.tolist(), COLUMN_KEYWORDS["date"]),
            "day_type": _find_column(df.columns.tolist(), COLUMN_KEYWORDS["day_type"]),
        }

        print(f"✅ 변환 완료: {len(df):,}행 (역 {df[station_col].nunique()}개)")

    else:
        # 가로형 변환 실패 → 기존 자동 탐지 방식으로 fallback
        print("⚠️  가로형 포맷 자동 변환 실패. 컬럼 직접 탐지를 시도합니다.")
        df = df_raw
        col_map = _detect_columns(df)

        for standard, actual in col_map.items():
            status = f"✅ {actual}" if actual else "❌ 찾지 못함"
            print(f"   {standard:12s} → {status}")

    print(f"\n🔍 최종 컬럼 매핑: {col_map}")

    # 전처리 결과를 캐시로 저장 — 다음 실행부터 melt 생략
    try:
        pd.to_pickle({"df": df, "col_map": col_map}, _pkl)
        print(f"💾 지하철 전처리 캐시 저장: {os.path.basename(_pkl)}")
    except Exception as e:
        print(f"⚠️  지하철 캐시 저장 실패: {e}")

    return df, col_map


# ============================================================
# 함수 2: 특정 역·요일·시간대 평균 승하차 조회
# ============================================================
def get_normal_traffic(df, col_map, station_name, day_type, hour, exclude_dates=None):
    """
    평소(이벤트 없는 날) 특정 역의 시간대별 평균 승하차 인원 조회.
    이벤트 시간 전후 2시간 범위도 함께 계산.

    Args:
        df (DataFrame): 승하차 데이터
        col_map (dict): 컬럼 매핑 딕셔너리
        station_name (str): 역명
        day_type (str): 요일 구분 ('평일', '토요일', '일요일' 등)
        hour (int): 기준 시간 (0~23)
        exclude_dates (list[date] | None): 평균 계산에서 제외할 날짜 목록
                                           (예: 야구 경기일 → baseline에서 경기 영향 제거)

    Returns:
        dict: 시간대별 평균 승하차 및 범위 합계
    """
    # 필수 컬럼 확인
    station_col = col_map.get("station")
    hour_col = col_map.get("hour")
    boarding_col = col_map.get("boarding")
    alighting_col = col_map.get("alighting")

    if not all([station_col, hour_col, boarding_col, alighting_col]):
        print("❌ 필수 컬럼 매핑이 완료되지 않았습니다.")
        return _get_dummy_traffic(station_name, hour)

    # 역명으로 필터링 (부분 일치 허용)
    mask_station = df[station_col].astype(str).str.contains(station_name, na=False)
    df_station = df[mask_station]

    if df_station.empty:
        print(f"⚠️  '{station_name}' 역 데이터가 없습니다. 유사 역명 탐색 중...")
        all_stations = df[station_col].dropna().unique()
        similar = [s for s in all_stations if any(c in str(s) for c in station_name)]
        if similar:
            print(f"   유사한 역명: {similar[:5]}")
        else:
            print(f"   데이터에 존재하는 역명 예시: {list(all_stations[:10])}")
        print("   대신 추정값(더미 데이터)을 사용합니다.")
        return _get_dummy_traffic(station_name, hour)

    # 경기 날짜 제외: (월, 일) 기준으로 필터링
    if exclude_dates:
        exclude_md = {(d.month, d.day) for d in exclude_dates}
        keep = ~pd.Series(
            list(zip(df_station["월"].astype(int), df_station["일"].astype(int))),
            index=df_station.index,
        ).isin(exclude_md)
        df_station = df_station[keep]
        if df_station.empty:
            print(f"⚠️  경기일 제외 후 '{station_name}' 데이터가 비었습니다. 전체 사용.")
            mask_station = df[station_col].astype(str).str.contains(station_name, na=False)
            df_station = df[mask_station]

    # 요일 구분 컬럼이 있으면 필터링, 없으면 전체 사용
    day_col = col_map.get("day_type")
    if day_col and day_col in df_station.columns:
        mask_day = df_station[day_col].astype(str).str.contains(
            day_type.replace("요일", ""), na=False
        )
        df_filtered = df_station[mask_day]
        if df_filtered.empty:
            df_filtered = df_station
    else:
        df_filtered = df_station

    # 이벤트 시간 ±2시간 범위 설정
    hour_range = list(range(max(0, hour - 2), min(24, hour + 3)))

    # 각 시간대 평균 승하차 계산
    hourly_avg = {}
    for h in hour_range:
        mask_hour = df_filtered[hour_col] == h
        subset = df_filtered[mask_hour]
        if not subset.empty:
            avg_board = subset[boarding_col].mean()
            avg_alight = subset[alighting_col].mean()
        else:
            avg_board, avg_alight = 0, 0
        hourly_avg[h] = {
            "boarding": round(avg_board),
            "alighting": round(avg_alight),
            "total": round(avg_board + avg_alight),
        }

    # 기준 시간대 값
    base = hourly_avg.get(hour, {"boarding": 0, "alighting": 0, "total": 0})

    # 전체 범위 합계
    total_boarding = sum(v["boarding"] for v in hourly_avg.values())
    total_alighting = sum(v["alighting"] for v in hourly_avg.values())

    result = {
        "station": station_name,
        "day_type": day_type,
        "base_hour": hour,
        "base_boarding": base["boarding"],
        "base_alighting": base["alighting"],
        "base_total": base["total"],
        "hour_range": hour_range,
        "hourly_avg": hourly_avg,
        "range_total_boarding": total_boarding,
        "range_total_alighting": total_alighting,
        "range_total": total_boarding + total_alighting,
        "is_dummy": False,
    }
    return result


def _get_dummy_traffic(station_name, hour):
    """
    실제 데이터가 없을 때 사용하는 추정 더미 데이터 생성.
    대구 도시철도 평균 혼잡 수준 기반으로 추정.
    """
    # 시간대별 혼잡 패턴 (퇴근 피크 기준 상대값)
    peak_pattern = {
        7: 0.6, 8: 1.0, 9: 0.8, 10: 0.4, 11: 0.3,
        12: 0.5, 13: 0.4, 14: 0.3, 15: 0.3, 16: 0.5,
        17: 0.9, 18: 1.0, 19: 0.8, 20: 0.6, 21: 0.4,
        22: 0.3, 23: 0.2,
    }
    base_volume = 800  # 역당 시간당 평균 승하차 기준
    factor = peak_pattern.get(hour, 0.3)
    estimated = round(base_volume * factor)

    hour_range = list(range(max(0, hour - 2), min(24, hour + 3)))
    hourly_avg = {}
    for h in hour_range:
        f = peak_pattern.get(h, 0.3)
        vol = round(base_volume * f)
        hourly_avg[h] = {"boarding": vol // 2, "alighting": vol // 2, "total": vol}

    return {
        "station": station_name,
        "day_type": "추정",
        "base_hour": hour,
        "base_boarding": estimated // 2,
        "base_alighting": estimated // 2,
        "base_total": estimated,
        "hour_range": hour_range,
        "hourly_avg": hourly_avg,
        "range_total_boarding": sum(v["boarding"] for v in hourly_avg.values()),
        "range_total_alighting": sum(v["alighting"] for v in hourly_avg.values()),
        "range_total": sum(v["total"] for v in hourly_avg.values()),
        "is_dummy": True,
    }


# ============================================================
# 버스 승하차 데이터 로더 및 조회
# ============================================================
def load_bus_data(folder_path: str):
    """
    대구 시내버스 정류소별 시간대별 승하차인원 CSV 폴더를 로드.
    각 파일은 월별 총계. 전체 평균으로 집계해 반환.

    Returns:
        DataFrame: (정류소명, hour, boarding_avg, alighting_avg) 형태
    """
    import re as _re
    import calendar

    if not os.path.isdir(folder_path):
        print(f"⚠️  버스 데이터 폴더 없음: {folder_path}")
        return None

    files = sorted([f for f in os.listdir(folder_path) if f.endswith(".csv")])
    if not files:
        return None

    # 월 이름 → 일수 매핑용
    month_days = {f"2025년{m}월": calendar.monthrange(2025, m)[1] for m in range(1, 13)}

    dfs = []
    for fname in files:
        # 파일명에서 월 추출: "2025년5월"
        m = _re.search(r"(20\d\d년\d{1,2}월)", fname)
        month_label = m.group(1) if m else None
        days = month_days.get(month_label, 30) if month_label else 30

        df = _load_raw_csv(os.path.join(folder_path, fname))
        if df is None:
            continue

        # 시간대 컬럼 식별
        hour_cols = [c for c in df.columns if _re.match(r"\d+시$", str(c))]
        if not hour_cols or "정류소명" not in df.columns or "구분" not in df.columns:
            continue

        # 쉼표 제거 후 숫자 변환
        for hc in hour_cols:
            df[hc] = pd.to_numeric(
                df[hc].astype(str).str.replace(",", "", regex=False), errors="coerce"
            ).fillna(0)

        df_board  = df[df["구분"].str.contains("승차", na=False)].copy()
        df_alight = df[df["구분"].str.contains("하차", na=False)].copy()

        id_cols = ["정류소명", "정류소ID"] if "정류소ID" in df.columns else ["정류소명"]

        def _melt(d, val_name):
            d = d.melt(id_vars=id_cols, value_vars=hour_cols,
                       var_name="시간대", value_name=val_name)
            d["hour"] = d["시간대"].apply(
                lambda s: int(_re.match(r"(\d+)시", str(s)).group(1))
                if _re.match(r"(\d+)시", str(s)) else None
            )
            # 월 총계 → 일 평균
            d[val_name] = d[val_name] / days
            return d.drop(columns=["시간대"])

        mb = _melt(df_board,  "boarding")
        ma = _melt(df_alight, "alighting")
        merged = pd.merge(mb, ma, on=id_cols + ["hour"], how="outer").fillna(0)
        dfs.append(merged)

    if not dfs:
        print("❌ 버스 데이터 로드 실패")
        return None

    all_df = pd.concat(dfs, ignore_index=True)
    # 월별 평균 → 연간 평균
    result = (
        all_df.groupby(["정류소명", "hour"], as_index=False)
        .agg(boarding_avg=("boarding", "mean"), alighting_avg=("alighting", "mean"))
    )
    print(f"✅ 버스 데이터 로드 완료: {result['정류소명'].nunique()}개 정류소")
    return result


def get_normal_bus_traffic(bus_df, stop_names: list, hour: int) -> dict:
    """
    인근 버스 정류소들의 시간대별 평균 승하차 반환.
    stop_names: 부분 일치 허용 정류소명 목록
    """
    if bus_df is None or bus_df.empty:
        return {"stops": stop_names, "hourly": {}, "is_dummy": True}

    # 부분 일치로 필터
    pattern = "|".join(stop_names)
    mask = bus_df["정류소명"].str.contains(pattern, na=False)
    df_stops = bus_df[mask]

    if df_stops.empty:
        return {"stops": stop_names, "hourly": {}, "is_dummy": True}

    # 시간대별 합산 (여러 정류소 합계)
    hourly = {}
    for h in range(5, 24):
        row = df_stops[df_stops["hour"] == h]
        hourly[h] = {
            "boarding":  round(row["boarding_avg"].sum()),
            "alighting": round(row["alighting_avg"].sum()),
        }

    return {"stops": df_stops["정류소명"].unique().tolist(), "hourly": hourly, "is_dummy": False}


# ============================================================
# 행사 카테고리별 입장·퇴장 분배 패턴
# ============================================================
# 키: 시작/종료 시각 기준 시간 오프셋, 값: 비율 (합계 1.0)
INFLOW_PATTERNS = {
    "kbo":      {-2: 0.30, -1: 0.70},                # 짧은 시간 집중 입장
    "concert":  {-1: 0.80,  0: 0.20},                # 직전 집중
    "etc":      {-2: 0.30, -1: 0.70},
    # festival은 행사 길이에 따라 동적 생성 (_festival_inflow)
}

# 종료 시각 기준 분배 — 종료 직후가 피크, 시간 갈수록 감소가 자연스러움.
# KBO: 종료 22시 → 22시 55%(피크) / 23시 30% / +2h(24시) 15%는 막차 끊긴 시간대라
# 지하철로 흡수되지 않고 택시·도보 등 다른 수단으로 분산되어 버려짐(clip 처리).
# 즉 24시 이후 분량을 23시에 누적하는 clamp 방식이 23시 막대를 부풀리던 문제를
# 정직하게 인정 — "막차 끊긴 후 사람은 지하철역 안 옴"이 더 현실적.
OUTFLOW_PATTERNS = {
    "kbo":     {0: 0.55, 1: 0.30, 2: 0.15},
    "concert": {0: 0.55, 1: 0.30, 2: 0.15},
    "etc":     {0: 0.55, 1: 0.25, 2: 0.15, 3: 0.05},
}

# 체류 시간 시프트 모델 적용 (입장 분포를 N시간 후로 이동해 퇴장으로 사용)
DWELL_HOURS = {
    "festival": 4,   # 평균 체류 4시간 가정
}


def _festival_inflow(duration: int, dwell: int = 4) -> dict:
    """
    축제 입장 분포 (B 분석 실측 평균, 2025년 6건 축제):
      -3h: 13%, -2h: 14%, -1h: 15%, 시작: 16%, +1h: 15%
      +2h: 8%, +3h: 9%, +4h: 5%, +5h: 3%, +6h: 2%
    행사 길이가 짧으면 후반 비율을 행사 종료 -dwell까지로 잘라냄.
    """
    base = {
        -3: 0.134, -2: 0.139, -1: 0.149, 0: 0.163, 1: 0.154,
        2: 0.078, 3: 0.086, 4: 0.045, 5: 0.030, 6: 0.022,
    }
    # 행사 종료 -dwell 이후 시각은 자연스럽지 않으므로 잘라냄
    cutoff = max(0, duration - dwell)
    pattern = {k: v for k, v in base.items() if k <= cutoff}
    # 정규화 (잘라낸 만큼 합 1 유지)
    s = sum(pattern.values()) or 1
    return {k: v / s for k, v in pattern.items()}


def _build_inflow_outflow(event, subway_visitors: int):
    """
    행사 카테고리·길이에 따라 시간대별 입장(하차)·퇴장(승차) 분배 dict 반환.
    Returns: (inflow_by_hour, outflow_by_hour)
    """
    category = event.get("category", "etc")
    start_h = event["start_time"]
    end_h = event["end_time"]
    duration = max(1, end_h - start_h)

    # --- 입장 분배 ---
    if category == "festival":
        in_pattern = _festival_inflow(duration, DWELL_HOURS["festival"])
    else:
        in_pattern = INFLOW_PATTERNS.get(category, INFLOW_PATTERNS["etc"])

    inflow_by_hour = {}
    for offset, ratio in in_pattern.items():
        h = start_h + offset
        if 5 <= h <= 23:
            inflow_by_hour[h] = inflow_by_hour.get(h, 0) + round(subway_visitors * ratio)

    # --- 퇴장 분배 ---
    if category in DWELL_HOURS:
        # 체류 시간 시프트: 입장 시각 + N시간 = 퇴장 시각
        dwell = DWELL_HOURS[category]
        outflow_by_hour = {}
        for h, cnt in inflow_by_hour.items():
            out_h = h + dwell
            if 5 <= out_h <= 23:
                outflow_by_hour[out_h] = outflow_by_hour.get(out_h, 0) + cnt
    else:
        # 종료 시각 기준 분배 — 5~23시 범위 밖 시각은 clip(버림).
        # 자정 이후(막차 끊긴 시간)는 지하철로 흡수되지 않고 택시·도보 등 다른 수단으로
        # 분산되므로 23시에 누적(clamp)하는 대신 자연스럽게 모델에서 빠진다.
        # 이렇게 해야 종료 직후 시각(피크)이 후속 시각보다 작아지는 역전 현상이 방지됨.
        out_pattern = OUTFLOW_PATTERNS.get(category, OUTFLOW_PATTERNS["etc"])
        outflow_by_hour = {}
        for offset, ratio in out_pattern.items():
            h = end_h + offset
            if not (5 <= h <= 23):
                continue   # clip: 막차 끊긴 시간대 분량은 버림
            cnt = round(subway_visitors * ratio)
            outflow_by_hour[h] = outflow_by_hour.get(h, 0) + cnt

    return inflow_by_hour, outflow_by_hour


# ============================================================
# 함수 3: 혼잡도 계산
# ============================================================
def calculate_congestion(event, normal_traffic_list, rain_factor=1.0):
    """
    지하철 평소 승하차(실측 CSV) + 행사 방문객의 지하철 이용 추정치(분담률 가정)
    를 합산해 시간대별 혼잡도 배수를 산출.

    ⚠️ 한계 명시:
    - 평소 승하차: 대구교통공사 실측 데이터 (신뢰)
    - 분담률(지하철 17% 등): 표준 추정값 (KTDB 자료 확보 전까지 가정값)
    - 방문객 수: KBO 요일 추정 / 축제 키워드 추정 (정확한 값 아님)

    rain_factor: 비/눈 시 대중교통 분담률 가중 (1.0~1.15)
    """
    expected = event["expected_visitors"]
    start_h = event["start_time"]
    end_h = event["end_time"]

    # --- 이동 수단 분담률 (비 오면 대중교통 비율 증가) ---
    modal = event.get("modal_split", {"subway": 0.18, "bus": 0.17, "car": 0.55, "other": 0.10})
    subway_share = modal["subway"] * rain_factor
    bus_share    = modal["bus"]    * rain_factor
    car_share    = modal["car"]    / rain_factor
    other_share  = modal.get("other", 0.10)

    # 합계 1로 정규화
    total_share = subway_share + bus_share + car_share + other_share
    subway_share /= total_share

    # --- 행사 방문객 중 지하철 이용 추정치 ---
    subway_visitors = round(expected * subway_share)

    # --- 행사 시간대 평소 지하철 승하차 합산 (실측 CSV) ---
    normal_subway = 0
    for nt in normal_traffic_list:
        for h in range(start_h, min(end_h + 1, 24)):
            normal_subway += nt["hourly_avg"].get(h, {}).get("total", 0)

    # 행사일 지하철 이용량 = 평소 + 행사 유발 이용객
    event_subway = normal_subway + subway_visitors
    subway_ratio = event_subway / normal_subway if normal_subway > 0 else 99.9

    # --- 혼잡도 레벨 (지하철 배수 기준) ---
    if subway_ratio < 1.5:
        code, level, emoji = 0, "여유",   "🟢"
    elif subway_ratio < 3.0:
        code, level, emoji = 1, "보통",   "🟡"
    elif subway_ratio < 5.0:
        code, level, emoji = 2, "혼잡",   "🟠"
    else:
        code, level, emoji = 3, "극혼잡", "🔴"

    return {
        "expected_visitors":  expected,
        "subway_visitors":    subway_visitors,
        "subway_share":       round(subway_share * 100),
        "normal_subway":      round(normal_subway),
        "subway_ratio":       round(subway_ratio, 1),
        "subway_capacity":    round(event_subway),
        "congestion_ratio":   round(subway_ratio, 2),
        "congestion_level":   level,
        "congestion_emoji":   emoji,
        "congestion_code":    code,
        "duration_hours":     end_h - start_h,
    }


# ============================================================
# 함수 4: 시간대별 혼잡도 예측
# ============================================================
def generate_hourly_forecast(event, normal_traffic_list, rain_factor=1.0):
    """
    행사 당일 시간대별 예상 혼잡도를 계산.
    평소 승하차 데이터에 행사 유입/유출 인원을 시간대별로 분배해
    Chart.js 차트용 데이터로 반환.

    행사 인원 분배 모델 (지하철 이용 방문객 기준):
      - 시작 2시간 전: 지하철 이용 방문객의 30% 하차(입장)
      - 시작 1시간 전: 지하철 이용 방문객의 70% 하차(입장)  ← 직전 1시간에 집중
      - 행사 종료:     지하철 이용 방문객의 60% 승차(귀가)
      - 종료 +1시간:   25% 승차
      - 종료 +2시간:   15% 승차
      (입장·퇴장 모두 합계 100%)

    rain_factor 반영: 비가 오면 지하철 이용 방문객 비율 증가
    """
    start_h = event["start_time"]
    end_h   = event["end_time"]
    expected = event["expected_visitors"]

    # 이동 수단 분담률 적용 → 지하철 이용 방문객만 지하철 혼잡도에 반영
    modal = event.get("modal_split", {"subway": 0.18, "bus": 0.17, "car": 0.55, "other": 0.10})
    subway_share = modal["subway"] * rain_factor
    bus_share    = modal["bus"]    * rain_factor
    car_share    = modal["car"]    / rain_factor
    total_share  = subway_share + bus_share + car_share + modal.get("other", 0.10)
    subway_share /= total_share
    subway_visitors = round(expected * subway_share)

    # 시간대별 평소 하차(도착) / 승차(출발) 분리 집계
    base_alight_by_hour = {}
    base_board_by_hour  = {}
    for h in range(5, 24):
        base_alight_by_hour[h] = sum(
            nt["hourly_avg"].get(h, {}).get("alighting", 0) for nt in normal_traffic_list
        )
        base_board_by_hour[h] = sum(
            nt["hourly_avg"].get(h, {}).get("boarding", 0) for nt in normal_traffic_list
        )

    # 입장·퇴장 분배 (카테고리별 차별화: kbo / festival / concert)
    inflow_by_hour, outflow = _build_inflow_outflow(event, subway_visitors)

    hours = list(range(5, 24))
    base_alight_list    = []
    base_board_list     = []
    fore_alight_list    = []
    fore_board_list     = []
    level_list          = []

    for h in hours:
        b_al = base_alight_by_hour.get(h, 0)
        b_bo = base_board_by_hour.get(h, 0)

        # 입장(하차): inflow_by_hour에서 시간대별 인원 적용
        extra_alight = inflow_by_hour.get(h, 0)
        # 퇴장(승차): outflow에서 시간대별 인원 적용
        extra_board  = outflow.get(h, 0)

        fore_al = b_al + extra_alight
        fore_bo = b_bo + extra_board

        base_alight_list.append(b_al)
        base_board_list.append(b_bo)
        fore_alight_list.append(fore_al)
        fore_board_list.append(fore_bo)

        # 혼잡도 레벨: calculate_congestion과 동일한 기준(배수) 적용
        base_total = b_al + b_bo
        fore_total = fore_al + fore_bo
        if base_total > 0:
            ratio = fore_total / base_total
        else:
            ratio = 1.0 if (extra_alight + extra_board) == 0 else 2.0

        if ratio < 1.5:
            level = "여유"
        elif ratio < 3.0:
            level = "보통"
        elif ratio < 5.0:
            level = "혼잡"
        else:
            level = "극혼잡"

        level_list.append(level)

    # 피크: 행사 관련 시간대(입장+퇴장) 중 예측치 최대
    fore_total_list = [a + b for a, b in zip(fore_alight_list, fore_board_list)]
    event_hours = list(inflow_by_hour.keys()) + [h for h in outflow if h < 24]
    if event_hours:
        peak_hour  = max(event_hours, key=lambda h: fore_total_list[h - 5] if 0 <= h - 5 < len(fore_total_list) else 0)
        peak_level = level_list[peak_hour - 5] if 0 <= peak_hour - 5 < len(level_list) else "혼잡"
    else:
        peak_hour  = end_h
        peak_level = "혼잡"

    return {
        "hours":          hours,
        "base":           [a + b for a, b in zip(base_alight_list, base_board_list)],
        "forecast":       fore_total_list,
        "base_alighting": base_alight_list,
        "base_boarding":  base_board_list,
        "fore_alighting": fore_alight_list,
        "fore_boarding":  fore_board_list,
        "levels":         level_list,
        "peak_hour":      peak_hour,
        "peak_level":     peak_level,
    }


# ============================================================
# 함수 5: Gemini LLM — 혼잡도 시뮬레이션 요약 생성
# ============================================================
def generate_llm_response(event, congestion_result, forecast):
    """
    fetch_ai를 통한 캐시 사용 — 디스크 캐시(ai_cache.json) 적용.
    이전엔 매 분석 페이지 진입마다 Gemini 호출 → quota 빠르게 소진.
    """
    import fetch_ai as fai
    # forecast hourly 정보를 fetch_ai 포맷에 맞게 변환
    hourly = {}
    for h, lv in zip(forecast.get("hours", []), forecast.get("levels", [])):
        hourly[h] = {"level": lv}
    forecast_payload = {**forecast, "hourly": hourly}
    return fai.generate_congestion_summary(event, congestion_result, forecast_payload)


def _fallback_response(event, congestion_result, forecast):
    """
    Gemini API를 사용할 수 없을 때 규칙 기반으로 생성하는 혼잡도 예측 요약.
    """
    level = congestion_result["congestion_level"]
    stations = "·".join(event["nearby_stations"])
    peak_h = forecast["peak_hour"]
    peak_lv = forecast["peak_level"]
    end_h = event["end_time"]
    ratio = congestion_result["congestion_ratio"]

    level_desc = {
        "여유":   f"평소와 큰 차이 없이 원활할 것으로 예상됩니다.",
        "보통":   f"평소 대비 약 {ratio:.0%} 수준으로 다소 혼잡할 것으로 예상됩니다.",
        "혼잡":   f"평소 대비 약 {ratio:.0%} 수준으로 상당히 혼잡할 것으로 예상됩니다.",
        "극혼잡": f"평소 대비 약 {ratio:.0%} 수준으로 매우 심각한 혼잡이 예상됩니다.",
    }

    # 혼잡 시간대 목록
    congested_hours = [
        f"{h}시" for h, lv in zip(forecast["hours"], forecast["levels"])
        if lv in ("혼잡", "극혼잡")
    ]
    congested_str = ", ".join(congested_hours) if congested_hours else "없음"

    clear_hour = min(end_h + 2, 23)

    return (
        f"과거 {stations}역 승하차 데이터를 기반으로 시뮬레이션한 결과, "
        f"{event['name']} 행사 당일 인근 지하철역은 {level_desc.get(level, '')} "
        f"예상 방문객 {event['expected_visitors']:,}명 기준, "
        f"지하철 수용 가능 인원은 약 {congestion_result['subway_capacity']:,}명으로 추정됩니다.\n\n"
        f"시간대별로는 {peak_h}시에 {peak_lv} 수준의 피크가 예상되며, "
        f"혼잡 구간은 {congested_str}입니다. "
        f"행사 종료({end_h}시) 직후 귀가 인원이 집중될 것으로 보입니다.\n\n"
        f"혼잡은 {clear_hour}시 이후 점차 완화될 것으로 시뮬레이션됩니다."
    )


# ============================================================
# 함수 6: folium 지도 생성 (내부용 - HTML 리포트에 삽입됨)
# ============================================================
def _build_folium_map(event, congestion_result):
    """
    folium 지도 객체를 생성해서 반환. (파일 저장 없이 HTML 문자열로 추출용)
    """
    # 행사장 좌표 중심으로 지도 생성
    center_lat, center_lon = event["location_coords"]
    m = folium.Map(location=[center_lat, center_lon], zoom_start=15)

    # --- 혼잡도 레벨별 색깔 ---
    congestion_colors = {
        0: "green",   # 여유
        1: "orange",  # 보통
        2: "red",     # 혼잡
        3: "darkred", # 극혼잡
    }
    station_color = congestion_colors.get(congestion_result["congestion_code"], "red")

    # --- 행사장 마커 (빨간 별) ---
    venue_popup = folium.Popup(
        f"""
        <b>{event['name']}</b><br>
        장소: {event['venue']}<br>
        일시: {event['event_date']} {event['start_time']}~{event['end_time']}시<br>
        예상 관람객: {event['expected_visitors']:,}명<br>
        혼잡도: {congestion_result['congestion_emoji']} {congestion_result['congestion_level']}
        """,
        max_width=250,
    )
    folium.Marker(
        location=[center_lat, center_lon],
        popup=venue_popup,
        tooltip=f"🏟️ {event['venue']}",
        icon=folium.Icon(color="red", icon="star", prefix="fa"),
    ).add_to(m)

    # 지하철역 마커는 정확한 좌표 데이터 확보 후 추가 예정

    # 범례는 KPI 카드의 혼잡도 배지로 충분 → 별도 범례 박스 제거

    return m


# ============================================================
# 함수 6-2: 통합 HTML 리포트 생성
# ============================================================
def _visitor_source_label(event) -> str:
    """방문객 출처 작은 배지 HTML — 'official_actual' / 'official_planned' 등 새 포맷 대응."""
    src = event.get("visitors_source", "")
    if src.startswith("official_actual"):
        year = src.split("_")[-1]
        return (f'<span style="font-size:.7rem;color:#16a34a;background:#dcfce7;'
                f'padding:1px 6px;border-radius:3px;margin-left:4px">실측 {year}</span>')
    if src.startswith("official_planned"):
        year = src.split("_")[-1]
        return (f'<span style="font-size:.7rem;color:#0369a1;background:#dbeafe;'
                f'padding:1px 6px;border-radius:3px;margin-left:4px">신고 계획 {year}</span>')
    return '<span style="font-size:.7rem;color:#94a3b8">(추정)</span>'


def generate_no_subway_report(event) -> str:
    """지하철 미접근 행사장용 간이 리포트 (자가용·시내버스 안내)."""
    line = event.get("line", "지하철 미접근")
    visitors = event.get("expected_visitors", 0)
    visitor_label = _visitor_source_label(event)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{event['name']} — 교통 안내</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:'Apple SD Gothic Neo','Noto Sans KR',sans-serif;background:#f1f5f9;color:#1e293b;font-size:1rem}}
    header{{background:linear-gradient(135deg,#1e3a5f,#2563eb);color:#fff;padding:28px 40px}}
    header h1{{font-size:1.5rem;font-weight:700}}
    header p{{margin-top:6px;opacity:.85}}
    .container{{max-width:900px;margin:0 auto;padding:28px 20px}}
    .section{{background:#fff;border-radius:12px;padding:26px 30px;margin-bottom:20px;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
    .notice{{background:#fef3c7;border-left:4px solid #f59e0b;padding:18px 22px;border-radius:6px;line-height:1.7;margin-bottom:18px}}
    .notice b{{color:#92400e}}
    .info-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin-top:14px}}
    .info-item{{background:#f8fafc;padding:14px 18px;border-radius:8px}}
    .info-item .lbl{{font-size:.85rem;color:#64748b;margin-bottom:4px}}
    .info-item .val{{font-size:1.1rem;font-weight:700}}
    a.back{{display:inline-block;margin-top:14px;color:#2563eb;text-decoration:none;font-size:.9rem}}
  </style>
</head>
<body>
<header>
  <h1>🚦 {event['name']}</h1>
  <p>📍 {event['venue']} · 📅 {event['event_date']} ({event['day_type']}) {event['start_time']}:00 ~ {event['end_time']}:00</p>
</header>

<div class="container">
  <div class="section">
    <div class="notice">
      <b>🚇 이 행사장은 지하철로 직접 접근이 어렵습니다</b><br>
      행사장 인근에 도시철도역이 없어, <b>자가용 또는 시내버스</b> 이용이 권장됩니다.
      따라서 본 페이지에서는 지하철 혼잡도 시뮬레이션을 제공하지 않습니다.
    </div>
    <div class="info-grid">
      <div class="info-item"><div class="lbl">예상 방문객 {visitor_label}</div><div class="val">👥 {visitors:,}명</div></div>
      <div class="info-item"><div class="lbl">접근 안내</div><div class="val">🚌 {line}</div></div>
      <div class="info-item"><div class="lbl">행사 시간</div><div class="val">⏰ {event['start_time']}:00 ~ {event['end_time']}:00</div></div>
    </div>
  </div>

  <div class="section">
    <h2 style="font-size:1.05rem;margin-bottom:12px">🚌 시내버스 정보 안내</h2>
    <p style="font-size:.92rem;color:#475569;line-height:1.7">
      대구버스정보시스템(<a href="https://businfo.daegu.go.kr/" target="_blank" style="color:#2563eb">businfo.daegu.go.kr</a>)에서
      행사장 주변 시내버스 노선·시간을 확인할 수 있습니다.
    </p>
  </div>

  <!-- 주차 현황 -->
  <div class="section">
    <h2>🅿️ 인근 주차 현황</h2>
    <div class="parking-placeholder">
      실시간 주차 데이터는 API 연동 후 제공됩니다.<br>
      <small>연동 예정: pis.daegu.go.kr 실시간 주차 API</small>
    </div>
  </div>

  <a class="back" href="/">← 홈으로</a>
</div>
</body>
</html>"""


def generate_html_report(event, congestion_result, forecast, llm_response, weather=None, output_file="report.html"):
    """
    분석 결과 전체를 하나의 HTML 파일로 저장.
    구성: 이벤트 정보 + KPI 카드 + 시간대별 혼잡도 차트 +
          주차 현황(placeholder) + AI 시뮬레이션 요약 + 지도 + 행사 정보/공지
    """
    import re as _re

    # --- folium 지도 추출 ---
    try:
        folium_map = _build_folium_map(event, congestion_result)
        map_html = folium_map.get_root().render()
        body_match = _re.search(r"<body[^>]*>(.*?)</body>", map_html, _re.DOTALL)
        map_body = body_match.group(1) if body_match else "<p>지도를 불러올 수 없습니다.</p>"
        head_match = _re.search(r"<head[^>]*>(.*?)</head>", map_html, _re.DOTALL)
        map_head = head_match.group(1) if head_match else ""
    except Exception:
        map_body = "<p style='color:red;'>지도 생성에 실패했습니다.</p>"
        map_head = ""

    # --- 혼잡도 색상 ---
    level_colors = {"여유": "#22c55e", "보통": "#f59e0b", "혼잡": "#f97316", "극혼잡": "#ef4444"}
    badge_color = level_colors.get(congestion_result["congestion_level"], "#6b7280")

    # --- Chart.js 데이터 ---
    chart_labels      = str(forecast["hours"])
    chart_base_alight = str(forecast["base_alighting"])
    chart_base_board  = str(forecast["base_boarding"])
    chart_fore_alight = str(forecast["fore_alighting"])
    chart_fore_board  = str(forecast["fore_boarding"])
    chart_colors      = str([level_colors.get(lv, "#6b7280") for lv in forecast["levels"]])

    # --- 날씨 카드 HTML ---
    if weather:
        rain_note = ""
        if weather["rain_factor"] > 1.0:
            pct = round((weather["rain_factor"] - 1) * 100)
            rain_note = f'<span style="color:#ef4444;font-size:.82rem;margin-left:6px">→ 지하철 이용 +{pct}% 예상</span>'
        weather_html = f"""
<div class="section" style="border-left:4px solid #0ea5e9;padding-left:26px">
  <h2>🌤️ 행사 당일 기상 예보</h2>
  <div class="stat-grid" style="margin-top:12px">
    <div class="stat-item">
      <div class="s-label">하늘 상태</div>
      <div class="s-value">{weather['sky_emoji']} {weather['sky']}</div>
    </div>
    <div class="stat-item">
      <div class="s-label">강수 형태</div>
      <div class="s-value">{weather['pty_emoji'] or '—'} {weather['pty']}{rain_note}</div>
    </div>
    <div class="stat-item">
      <div class="s-label">기온</div>
      <div class="s-value">🌡️ {weather['tmp']}°C</div>
    </div>
    <div class="stat-item">
      <div class="s-label">강수 확률</div>
      <div class="s-value">💧 {weather['pop']}%</div>
    </div>
  </div>
</div>"""
    else:
        weather_html = ""

    # 버스 섹션은 정류소 매칭 신뢰성 문제로 제거됨 (실시간 혼잡도 API 확보 후 재검토)

    # --- 인근 지하철역 + 거리 표시 ---
    venue_coord = event.get("location_coords")
    station_parts = []
    try:
        import fetch_events as _fe
        for st in event.get("nearby_stations", []):
            d = _fe.get_station_distance(venue_coord, st) if venue_coord else None
            if d is not None:
                station_parts.append(f"{st}역 ({d:,}m)")
            else:
                station_parts.append(f"{st}역")
    except Exception:
        station_parts = [f"{st}역" for st in event.get("nearby_stations", [])]
    stations_with_dist = " · ".join(station_parts) + f" ({event.get('line', '')})"

    # --- 방문객 데이터 출처 라벨 (KPI 배지) + 산출 근거 (KPI 아래 한 줄) ---
    src = event.get("visitors_source", "")
    cmp_meta = event.get("visitors_compare") or {}
    if src.startswith("official_actual"):
        year = src.split("_")[-1]
        visitor_source_label = (
            f'<span style="font-size:.7rem;color:#16a34a;background:#dcfce7;'
            f'padding:1px 6px;border-radius:3px;margin-left:4px">실측 {year}</span>'
        )
        # 2026 계획값과 비교 가능하면 증감 표시
        if cmp_meta:
            sign = "+" if cmp_meta["compare_delta_pct"] >= 0 else ""
            visitor_source_detail = (
                f'📊 <b>산출 근거:</b> 문화체육관광부 {year}년 실측 일평균 방문객 채택. '
                f'(올해 {cmp_meta["compare_year"]} 신고 계획 {cmp_meta["compare_daily"]:,}명, '
                f'실측 대비 {sign}{cmp_meta["compare_delta_pct"]}%)'
            )
        else:
            visitor_source_detail = (
                f'📊 <b>산출 근거:</b> 문화체육관광부 {year}년 지역축제 자료 일평균 방문객 (날짜 ±14일 매칭).'
            )
    elif src.startswith("official_planned"):
        year = src.split("_")[-1]
        visitor_source_label = (
            f'<span style="font-size:.7rem;color:#0369a1;background:#dbeafe;'
            f'padding:1px 6px;border-radius:3px;margin-left:4px">신고 계획 {year}</span>'
        )
        visitor_source_detail = (
            f'📊 <b>산출 근거:</b> 문화체육관광부 {year}년 지역축제 개최계획 신고값 '
            f'(아직 행사 종료 전이라 실측 미집계, 주최측 신고 기준).'
        )
    elif src == "kbo_weekday":
        visitor_source_label = (
            '<span style="font-size:.7rem;color:#94a3b8">(KBO 요일별 평균)</span>'
        )
        wd = ["월", "화", "수", "목", "금", "토", "일"]
        try:
            from datetime import datetime as _dt
            d = _dt.strptime(event["event_date"], "%Y-%m-%d")
            day_kor = wd[d.weekday()]
        except Exception:
            day_kor = "?"
        visitor_source_detail = (
            f'📊 <b>산출 근거:</b> 삼성라이온즈 최근 시즌 요일별 평균 관중 추정값 '
            f'(월~목 10,000 / 금 14,000 / 토 19,000 / 일 17,000명). '
            f'현재 행사는 <b>{day_kor}요일</b>이므로 약 {event["expected_visitors"]:,}명으로 산출.'
        )
    else:
        visitor_source_label = (
            '<span style="font-size:.7rem;color:#94a3b8">(수용능력 가정)</span>'
        )
        visitor_source_detail = (
            f'📊 <b>산출 근거:</b> 문체부 실측 DB에 매칭되는 행사가 없어 '
            f'행사장 최대 수용능력({event["expected_visitors"]:,}명)을 가정값으로 사용. '
            f'실측 데이터 확보 시 정밀화 가능.'
        )

    # --- 분담률 출처 라벨 (이동통신 내국인 = 현지인+외지인 합산 분모) ---
    modal_src = event.get("modal_split_source", "")
    if "이동통신+지하철 실측 결합" in modal_src:
        modal_src_label = (
            f'<span style="font-size:.72rem;color:#16a34a;background:#dcfce7;'
            f'padding:2px 8px;border-radius:4px;margin-left:6px">'
            f'✓ {modal_src} (×3.3 점유율 보정 전)</span>'
        )
    elif "추정" in modal_src or "한계" in modal_src:
        modal_src_label = (
            f'<span style="font-size:.72rem;color:#92400e;background:#fef3c7;'
            f'padding:2px 8px;border-radius:4px;margin-left:6px">'
            f'? {modal_src or "표준 추정 분담률"}</span>'
        )
    else:
        modal_src_label = (
            '<span style="font-size:.72rem;color:#92400e;background:#fef3c7;'
            'padding:2px 8px;border-radius:4px;margin-left:6px">'
            '? 표준 추정 분담률</span>'
        )

    # --- LLM 응답 HTML 변환 ---
    def to_html(text):
        t = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        t = t.replace("\n", "<br>")
        t = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        return t

    llm_html = to_html(llm_response) if llm_response else ""

    # --- 행사 공지/일정 섹션 HTML ---
    notices_html = ""
    for n in event.get("notices", []):
        notices_html += f'<div class="notice-item"><b>{n["title"]}</b><p>{n["body"]}</p></div>'
    if not notices_html:
        notices_html = '<p class="empty-msg">등록된 공지사항이 없습니다.</p>'

    schedule_html = ""
    for s in event.get("schedule", []):
        schedule_html += f'<li><span class="sch-time">{s["time"]}</span>{s["title"]}</li>'
    if not schedule_html:
        schedule_html = '<li class="empty-msg">등록된 일정이 없습니다.</li>'

    organizer = event.get("organizer", "")
    description = event.get("description", "")

    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{event['name']} — 교통 혼잡 예측</title>
  {map_head}
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    html{{font-size:17px}}
    body{{font-family:'Apple SD Gothic Neo','Noto Sans KR',sans-serif;background:#f1f5f9;color:#1e293b;font-size:1rem}}
    header{{background:linear-gradient(135deg,#1e3a5f,#2563eb);color:#fff;padding:28px 40px}}
    header h1{{font-size:1.6rem;font-weight:700}}
    header p{{margin-top:6px;opacity:.85;font-size:1rem}}
    .container{{max-width:1100px;margin:0 auto;padding:28px 20px}}
    .kpi-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:28px}}
    .kpi{{background:#fff;border-radius:12px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
    .kpi .k-label{{font-size:.85rem;color:#64748b;margin-bottom:5px}}
    .kpi .k-value{{font-size:1.3rem;font-weight:700}}
    .badge{{display:inline-block;padding:3px 12px;border-radius:999px;color:#fff;font-weight:700;background:{badge_color}}}
    .section{{background:#fff;border-radius:12px;padding:26px 30px;margin-bottom:24px;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
    .section h2{{font-size:1.1rem;font-weight:700;margin-bottom:16px;padding-bottom:10px;border-bottom:2px solid #e2e8f0}}
    .chart-wrap{{position:relative;height:300px}}
    .stat-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:16px}}
    .stat-item{{background:#f8fafc;border-radius:8px;padding:12px 16px}}
    .stat-item .s-label{{font-size:.85rem;color:#64748b;margin-bottom:3px}}
    .stat-item .s-value{{font-size:1.05rem;font-weight:700}}
    .ai-box{{background:#f0f9ff;border-left:4px solid #2563eb;border-radius:0 8px 8px 0;padding:16px 20px;line-height:1.8;font-size:1rem}}
    .parking-placeholder{{background:#fafafa;border:2px dashed #cbd5e1;border-radius:8px;padding:20px;text-align:center;color:#94a3b8;font-size:.95rem}}
    .map-wrapper{{border-radius:10px;overflow:hidden;height:480px}}
    .event-grid{{display:grid;grid-template-columns:1fr 1fr;gap:20px}}
    @media(max-width:640px){{.event-grid{{grid-template-columns:1fr}}}}
    .notice-item{{padding:10px 0;border-bottom:1px solid #f1f5f9}}
    .notice-item:last-child{{border-bottom:none}}
    .notice-item b{{display:block;margin-bottom:4px;font-size:.95rem}}
    .notice-item p{{font-size:.9rem;color:#475569}}
    .sch-list{{list-style:none;padding:0}}
    .sch-list li{{display:flex;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid #f1f5f9;font-size:.95rem}}
    .sch-list li:last-child{{border-bottom:none}}
    .sch-time{{background:#1e3a5f;color:#fff;border-radius:4px;padding:2px 8px;font-size:.85rem;white-space:nowrap}}
    .empty-msg{{color:#94a3b8;font-size:.9rem}}
    footer{{text-align:center;padding:20px;color:#94a3b8;font-size:.85rem}}
  </style>
</head>
<body>
<header>
  <h1>🚦 {event['name']}</h1>
  <p>📍 {event['venue']} &nbsp;|&nbsp; 📅 {event['event_date']} ({event['day_type']}) &nbsp;{event['start_time']}:00 ~ {event['end_time']}:00{' &nbsp;|&nbsp; 주최: ' + organizer if organizer else ''}</p>
</header>

<div class="container">

  <!-- KPI 카드 -->
  <div class="kpi-grid">
    <div class="kpi"><div class="k-label">예상 방문객 {visitor_source_label}</div><div class="k-value">👥 {event['expected_visitors']:,}명</div></div>
    <div class="kpi"><div class="k-label">예상 혼잡도</div><div class="k-value"><span class="badge">{congestion_result['congestion_emoji']} {congestion_result['congestion_level']}</span></div></div>
    <div class="kpi"><div class="k-label">예상 피크 시각</div><div class="k-value">⏰ {forecast['peak_hour']}시 ({forecast['peak_level']})</div></div>
    <div class="kpi"><div class="k-label">지하철 평소 대비</div><div class="k-value">🚇 {congestion_result['subway_ratio']:.1f}배</div></div>
  </div>
  <div style="background:#f1f5f9;border-left:3px solid #64748b;padding:10px 14px;margin-top:12px;
              border-radius:4px;font-size:.85rem;color:#334155;line-height:1.7">
    {visitor_source_detail}
  </div>

  {weather_html}

  <!-- 시간대별 혼잡도 예측 차트 -->
  <div class="section">
    <h2>📈 시간대별 혼잡도 예측 (지하철 실측 + 시뮬레이션)</h2>
    <div class="stat-grid">
      <div class="stat-item"><div class="s-label">평소 시간대 합계 (실측)</div><div class="s-value">{congestion_result['normal_subway']:,}명</div></div>
      <div class="stat-item"><div class="s-label">행사 유발 지하철 이용 (추정)</div><div class="s-value">+{congestion_result['subway_visitors']:,}명</div></div>
      <div class="stat-item"><div class="s-label">예상 합계 / 평소 대비</div><div class="s-value">{congestion_result['subway_capacity']:,}명 ({congestion_result['subway_ratio']:.1f}배)</div></div>
      <div class="stat-item"><div class="s-label">인근 지하철역</div><div class="s-value">{stations_with_dist}</div></div>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:16px">
      <div>
        <div style="font-size:.9rem;font-weight:700;color:#0369a1;margin-bottom:8px">🚉 하차(도착) — 입장 혼잡</div>
        <div class="chart-wrap"><canvas id="alightChart"></canvas></div>
      </div>
      <div>
        <div style="font-size:.9rem;font-weight:700;color:#b45309;margin-bottom:8px">🚉 승차(출발) — 퇴장 혼잡</div>
        <div class="chart-wrap"><canvas id="boardChart"></canvas></div>
      </div>
    </div>
    <p style="margin-top:10px;font-size:.78rem;color:#94a3b8;line-height:1.6">
      ※ <b>평소 승하차</b>는 대구교통공사 실측 데이터({event['day_type']} 평균)이며,
      <b>행사 유발분</b>은 방문객 추정치 × 분담률(지하철 {congestion_result['subway_share']}%)로 계산한 시뮬레이션입니다.
      {modal_src_label}
    </p>
  </div>

  <!-- 주차 현황 -->
  <div class="section">
    <h2>🅿️ 인근 주차 현황</h2>
    <div class="parking-placeholder">
      실시간 주차 데이터는 API 연동 후 제공됩니다.<br>
      <small>연동 예정: pis.daegu.go.kr 실시간 주차 API</small>
    </div>
  </div>

  <!-- AI 시뮬레이션 요약 -->
  <div class="section">
    <h2>🤖 AI 혼잡도 시뮬레이션 요약</h2>
    {f'<div class="ai-box">{llm_html}</div>' if llm_html else '<div class="parking-placeholder">AI 분석 기능 준비 중입니다.<br><small>Gemini API 연동 후 제공됩니다.</small></div>'}
  </div>

  <!-- 카카오맵 지도 -->
  <div class="section">
    <h2>🗺️ 행사장 위치</h2>
    <div id="kakaoMap" style="width:100%;height:420px;border-radius:8px;background:#f1f5f9"></div>
    <p style="margin-top:8px;font-size:.85rem;color:#94a3b8">
      🎪 행사장 · 🚇 영향권 지하철역(빨강) · 🔴 핵심 500m / 🟠 확장 800m / ⚪ 보조 1.5km 반경 · 카카오맵 지도 API
    </p>
  </div>
  <script type="text/javascript"
          src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=2501d7e3c059ecbaf3ba03fc301a56e2&autoload=false&libraries=services"></script>
  <script>
  (function() {{
    const lat = {event['location_coords'][0]};
    const lon = {event['location_coords'][1]};
    const venueName = {repr(event['venue'])};
    const stations = {[{'name': s, 'lat': 0, 'lon': 0} for s in (event.get('nearby_stations') or [])]};
    function initMap() {{
      const c = new kakao.maps.LatLng(lat, lon);
      const map = new kakao.maps.Map(document.getElementById('kakaoMap'), {{ center: c, level: 6 }});

      // 영향권 반경 원 — 핵심 500m / 확장 800m / 보조 1.5km (대시보드와 동일)
      [
        {{ r: 1500, color: '#94a3b8' }},
        {{ r:  800, color: '#f59e0b' }},
        {{ r:  500, color: '#dc2626' }},
      ].forEach(z => {{
        new kakao.maps.Circle({{
          center: c, radius: z.r, strokeWeight: 2, strokeColor: z.color,
          strokeOpacity: 0.7, strokeStyle: 'dashed',
          fillColor: z.color, fillOpacity: 0.05, map: map,
        }});
      }});

      // 행사장 마커
      new kakao.maps.Circle({{
        center: c, radius: 14, strokeWeight: 3, strokeColor: '#1d4ed8',
        strokeOpacity: 1, fillColor: '#3b82f6', fillOpacity: 1, map: map,
      }});
      new kakao.maps.CustomOverlay({{
        position: c,
        content: `<div style="background:#1d4ed8;color:#fff;padding:3px 8px;border-radius:4px;
                              font-size:12px;font-weight:700;white-space:nowrap;transform:translate(-50%,-180%)">
                    🎪 ${{venueName}}
                  </div>`,
        map: map,
      }});

      // 인근 역 마커 — /api/stations에서 좌표 가져와 표시
      const wanted = new Set(stations.map(s => s.name));
      fetch('/api/stations').then(r => r.json()).then(all => {{
        all.forEach(s => {{
          if (!wanted.has(s.name.replace(/\\s*\\([^)]*\\)\\s*/g, '').trim())) return;
          const pos = new kakao.maps.LatLng(s.lat, s.lon);
          new kakao.maps.Circle({{
            center: pos, radius: 80, strokeWeight: 2, strokeColor: '#b91c1c',
            strokeOpacity: 1, fillColor: '#ef4444', fillOpacity: 0.6, map: map,
          }});
          new kakao.maps.CustomOverlay({{
            position: pos,
            content: `<div style="background:#b91c1c;color:#fff;padding:2px 7px;border-radius:4px;
                                  font-size:11px;font-weight:700;white-space:nowrap;transform:translate(-50%,-170%)">
                        🚇 ${{s.line}}호선 ${{s.name}}
                      </div>`,
            map: map,
          }});
        }});
      }});

      // 영향권 1.5km 사방이 모두 보이도록 범위 자동 조정
      const bounds = new kakao.maps.LatLngBounds();
      const dLat = 1500 / 111000;
      const dLon = 1500 / (111000 * Math.cos(lat * Math.PI / 180));
      bounds.extend(new kakao.maps.LatLng(lat + dLat, lon));
      bounds.extend(new kakao.maps.LatLng(lat - dLat, lon));
      bounds.extend(new kakao.maps.LatLng(lat, lon + dLon));
      bounds.extend(new kakao.maps.LatLng(lat, lon - dLon));
      map.setBounds(bounds);
    }}
    if (window.kakao && kakao.maps) {{ kakao.maps.load(initMap); }}
    else {{
      const wait = setInterval(() => {{
        if (window.kakao && kakao.maps) {{ clearInterval(wait); kakao.maps.load(initMap); }}
      }}, 100);
    }}
  }})();
  </script>

  {f'<div class="section"><h2>📋 행사 정보</h2><p style="color:#475569;font-size:.9rem">{description}</p></div>' if description else ''}

  <!-- 데이터 출처 및 한계 고지 -->
  <div class="section" style="background:#f8fafc;border-left:4px solid #94a3b8">
    <h2 style="font-size:1rem">ℹ️ 데이터 출처 및 한계 — 다중 출처 교차 검증</h2>
    <div style="font-size:.85rem;color:#475569;line-height:1.8">
      <p><b>✅ 실측 데이터</b></p>
      <ul style="margin-left:20px;margin-bottom:12px">
        <li>지하철 시간대별 승하차 — 대구교통공사 공식 통계</li>
        <li>이동통신 기반 방문자 — 한국관광 데이터랩 OpenAPI</li>
        <li>날씨 예보 — 기상청 단기예보 API</li>
        <li>축제 방문객 — 문화체육관광부 지역축제 자료</li>
        <li>경기 일정 — KBO 공식 사이트</li>
      </ul>
      <p><b>⭐ 분담률 (이동통신 + 지하철 실측 결합 분석 · 분모: 이동통신 내국인 = 현지인+외지인)</b></p>
      <ul style="margin-left:20px;margin-bottom:12px;font-size:.82rem">
        <li>도심 환승역(반월당): 국가유산 야행 분석</li>
        <li>도심 인접(두류공원): 치맥페스티벌 분석</li>
        <li>외곽(수성못): 수성못페스티벌 분석</li>
        <li>산악(앞산): 앞산 크리스마스축제 분석 (자가용 위주)</li>
      </ul>
      <p><b>⚠️ 한계점</b></p>
      <ul style="margin-left:20px;font-size:.82rem">
        <li><b>분담률 분모 모집단</b> — 한국관광 데이터랩의 KT 내국인(현지인+외지인) 사용. 외국인은 별도(SKT)이며 행사 비중 미미해 제외</li>
        <li><b>점유율 보정</b> — KT 단일 통신사(시장 점유율 약 30%) 기반이므로 분담률 절대값은 측정값의 약 1/3 수준으로 보아야 함. 임의 보정 대신 라벨 명시</li>
        <li><b>상대 비교는 신뢰 가능</b> — 위치 간 상대 순서(도심>외곽>산악)는 일관 유지</li>
        <li>방문객 수 — 문체부 신고값과 통신 데이터가 출처별 0.04~14배 차이 (모집단 정의 차이로 단순 비교 불가)</li>
        <li>분담률 — KTDB 공식 자료 또는 SKT 내국인 데이터 추가 시 정밀화 가능</li>
        <li><b>지하철 차편 적재량</b> — 역간 OD(역→역 통행) 데이터가 대구는 공개되지 않아
          (서울은 공개), 역별 승하차를 노선 순서로 누적하는 carry-over 모델로 추정.
          시간대·구간 간 상대 비교는 신뢰 가능하나 객차당 절대 인원은 ±오차가 큼.
          OD 데이터 확보 시 정밀 적재 계산으로 고도화 가능</li>
        <li>실시간 버스 혼잡도 — 공식 API 미제공</li>
      </ul>
    </div>
  </div>

</div>

<footer>대구 이벤트 교통 혼잡 예측 서비스 &nbsp;|&nbsp; 생성: {datetime.now().strftime('%Y-%m-%d %H:%M')}</footer>

<script>
(function() {{
  const labels     = {chart_labels};
  const baseAlight = {chart_base_alight};
  const foreAlight = {chart_fore_alight};
  const baseBoard  = {chart_base_board};
  const foreBoard  = {chart_fore_board};
  const colors     = {chart_colors};
  const lvls       = {str(forecast["levels"])};

  const commonOpts = {{
    responsive: true,
    maintainAspectRatio: false,
    plugins: {{
      legend: {{ position: 'top' }},
      tooltip: {{
        callbacks: {{
          afterLabel: function(ctx) {{
            if (ctx.datasetIndex === 1) return '혼잡도: ' + lvls[ctx.dataIndex];
            return '';
          }}
        }}
      }}
    }},
    scales: {{
      x: {{ grid: {{ display: false }} }},
      y: {{ beginAtZero: true, ticks: {{ callback: v => v.toLocaleString() }} }}
    }}
  }};

  // 색상 통일: 평소(초록) / 행사일(주황). 혼잡도 등급은 툴팁 텍스트로 전달.
  const NORMAL_FILL  = 'rgba(34,197,94,0.7)';     // 초록
  const NORMAL_LINE  = 'rgba(22,163,74,1)';
  const EVENT_FILL   = 'rgba(249,115,22,0.75)';   // 주황
  const EVENT_LINE   = 'rgba(234,88,12,1)';

  // 하차(도착) 차트 — 입장 혼잡
  new Chart(document.getElementById('alightChart'), {{
    type: 'bar',
    data: {{
      labels: labels.map(h => h + '시'),
      datasets: [
        {{
          label: '평소 하차 (명)',
          data: baseAlight,
          backgroundColor: NORMAL_FILL,
          borderColor: NORMAL_LINE,
          borderWidth: 1, borderRadius: 4,
        }},
        {{
          label: '행사일 예측 하차 (명)',
          data: foreAlight,
          backgroundColor: EVENT_FILL,
          borderColor: EVENT_LINE,
          borderWidth: 1, borderRadius: 4,
        }}
      ]
    }},
    options: commonOpts,
  }});

  // 승차(출발) 차트 — 퇴장 혼잡
  new Chart(document.getElementById('boardChart'), {{
    type: 'bar',
    data: {{
      labels: labels.map(h => h + '시'),
      datasets: [
        {{
          label: '평소 승차 (명)',
          data: baseBoard,
          backgroundColor: NORMAL_FILL,
          borderColor: NORMAL_LINE,
          borderWidth: 1, borderRadius: 4,
        }},
        {{
          label: '행사일 예측 승차 (명)',
          data: foreBoard,
          backgroundColor: EVENT_FILL,
          borderColor: EVENT_LINE,
          borderWidth: 1, borderRadius: 4,
        }}
      ]
    }},
    options: commonOpts,
  }});
}})();
</script>
</body>
</html>"""

    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"📁 HTML 리포트 저장 완료: {output_file}")

    return html


# ============================================================
# 함수 7: 메인 분석 파이프라인
# ============================================================
def run_analysis(event, df=None, col_map=None, save_report=True, exclude_dates=None):
    """
    이벤트 교통 혼잡 예측 전체 파이프라인 실행.

    Args:
        event (dict): 이벤트 정보 딕셔너리
        df (DataFrame): 사전에 로드된 승하차 데이터 (없으면 내부에서 로드 시도)
        col_map (dict): 컬럼 매핑 딕셔너리
        exclude_dates (list[date] | None): 평소 기준선 계산 시 제외할 날짜 목록
                                           (KBO 경기일을 제외해 순수 평소값 산출)

    Returns:
        dict: 전체 분석 결과 (혼잡도 + 셔틀 권고)
    """
    print("\n" + "=" * 48)
    print(" 이벤트 교통 혼잡 예측 시스템")
    print("=" * 48)
    print(f"📅 행사명: {event['name']}")
    print(f"📍 장소: {event['venue']}")
    print(f"👥 예상 관람객: {event['expected_visitors']:,}명")
    print(f"🕐 일시: {event['event_date']} ({event['day_type']}) "
          f"{event['start_time']}:00 ~ {event['end_time']}:00")

    # --- 데이터 로드 (아직 로드되지 않은 경우) ---
    if df is None:
        df, col_map = load_subway_data("daegu_subway.csv")
    # df가 None이어도 더미 데이터로 계속 진행

    # --- 지하철 미접근 venue 처리 ---
    if not event.get("nearby_stations"):
        print("\n⚠️  지하철 미접근 행사장 → 지하철 혼잡도 분석 생략")
        report_html = generate_no_subway_report(event)
        return {
            "event":         event,
            "no_subway":     True,
            "report_file":   None,
            "report_html":   report_html,
        }

    # --- 인근 역 교통량 조회 ---
    print("\n[1단계] 인근 역 평균 교통량 조회 중...")
    if exclude_dates:
        print(f"   ※ 경기일 {len(exclude_dates)}일 제외 후 순수 평소값 산출")
    normal_traffic_list = []
    for station in event["nearby_stations"]:
        nt = get_normal_traffic(
            df, col_map, station, event["day_type"], event["start_time"],
            exclude_dates=exclude_dates,
        ) if df is not None else _get_dummy_traffic(station, event["start_time"])
        normal_traffic_list.append(nt)

        data_type = "(추정)" if nt.get("is_dummy") else ""
        print(f"   {station}역 {event['day_type']} {event['start_time']}시 "
              f"평균 승하차: {nt['base_total']:,}명 {data_type}")

    # 버스 교통량 조회는 정류소 매칭 신뢰성 문제로 제거됨
    # (실시간 혼잡도 API 확보 후 재도입 예정)

    # --- 날씨 조회 (혼잡도 계산 전에 rain_factor 확보) ---
    print("\n[2단계] 날씨 예보 조회 중...")
    weather = None
    rain_factor = 1.0
    try:
        import fetch_weather as fw
        weather = fw.get_event_weather(
            event["event_date"],
            event["start_time"],
            api_key=os.environ.get("WEATHER_API_KEY", ""),
        )
        if weather:
            rain_factor = weather["rain_factor"]
            print(f"   → {weather['sky_emoji']} {weather['sky']} / "
                  f"{weather['pty_emoji']} {weather['pty']} / "
                  f"{weather['tmp']}°C / 강수확률 {weather['pop']}% / "
                  f"지하철 이용 보정 ×{rain_factor:.2f}")
        else:
            print("   → 예보 범위 초과 또는 API 키 미설정 (rain_factor=1.0 적용)")
    except Exception as e:
        print(f"   → 날씨 조회 실패: {e}")

    # --- 혼잡도 계산 (rain_factor 반영) ---
    print("\n[3단계] 혼잡도 계산 중...")
    congestion = calculate_congestion(event, normal_traffic_list, rain_factor=rain_factor)

    print(f"\n[데이터 분석 결과]")
    stations_str = "·".join(event["nearby_stations"])
    total_normal = sum(nt["base_total"] for nt in normal_traffic_list)
    print(f"- {stations_str}역 {event['day_type']} {event['start_time']}~{event['end_time']}시 "
          f"평균 승하차: {total_normal:,}명")
    print(f"- 지하철 예상 이용 (분담률 가정 {congestion['subway_share']}%): "
          f"{congestion['subway_visitors']:,}명 (평소 대비 {congestion['subway_ratio']:.1f}배)")
    print(f"- 혼잡도 예상: {congestion['congestion_level']} "
          f"{congestion['congestion_emoji']} (지하철 평소 대비 {congestion['subway_ratio']:.1f}배)")

    # --- 시간대별 혼잡도 예측 ---
    print("\n[4단계] 시간대별 혼잡도 예측 중...")
    forecast = generate_hourly_forecast(event, normal_traffic_list, rain_factor=rain_factor)
    print(f"   → 예상 피크: {forecast['peak_hour']}시 ({forecast['peak_level']})")

    # --- AI 시뮬레이션 요약 ---
    print("\n[5단계] AI 혼잡도 시뮬레이션 중...")
    llm_response = generate_llm_response(event, congestion, forecast)
    if not llm_response:
        # Gemini 캐시 미스 + quota/키 문제 시 규칙 기반 fallback으로 사용자 화면 비우지 않음
        llm_response = _fallback_response(event, congestion, forecast)
        print("   ⚠️  Gemini 호출 실패/미설정 — 규칙 기반 요약으로 폴백")

    print("\n[AI 시뮬레이션 결과]")
    print(llm_response)

    # --- HTML 리포트 생성 ---
    print("\n[6단계] HTML 리포트 생성 중...")
    report_filename = f"report_{event['name'].replace(' ', '_')}.html" if save_report else None
    try:
        report_html = generate_html_report(event, congestion, forecast, llm_response,
                                           weather=weather, output_file=report_filename)
        if save_report:
            print(f"\n[리포트 저장 완료]")
            print(f"📁 {report_filename}")
    except Exception as e:
        print(f"⚠️  HTML 리포트 생성 오류: {e}")
        report_html = ""
        report_filename = None

    print("=" * 48)

    return {
        "event": event,
        "congestion": congestion,
        "forecast": forecast,
        "llm_response": llm_response,
        "report_file": report_filename,
        "report_html": report_html,
    }


# ============================================================
# 메인 실행부: 두 시나리오 모두 분석
# ============================================================
def main():
    """
    두 가지 이벤트 시나리오를 모두 실행하는 메인 함수.
    CSV 파일을 한 번만 로드해서 두 분석에 재사용.
    """
    print("🚀 대구 이벤트 교통 혼잡 예측 시스템 시작\n")

    # CSV 파일을 한 번만 로드
    df, col_map = load_subway_data("daegu_subway.csv")

    # 시나리오 2: 치맥 페스티벌 (두류·내당역 실제 데이터 있음)
    print("\n" + "━" * 48)
    print("▶ 시나리오: 대구 치맥 페스티벌")
    print("━" * 48)
    result_festival = run_analysis(event_festival, df=df, col_map=col_map)

    print("\n✅ 분석 완료!")
    print(f"   생성된 HTML 리포트: {result_festival['report_file']}")
    print("   브라우저에서 해당 파일을 열면 분석 결과를 바로 확인할 수 있습니다.")

    return result_festival


# 직접 실행 시 main() 호출
if __name__ == "__main__":
    main()

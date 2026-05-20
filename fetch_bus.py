"""
대구 시내버스 정류소 데이터 모듈

[1] 정류소별 시간대별 승하차인원 — csv/대구광역시_정류소별 시간대별 승하차인원_20251231/
    (확보 완료, 12개월 통합 평균 산출)
[2] 정류소 위치 (좌표) — 미확보. data.go.kr "대구광역시 시내버스 정류소 위치정보" 필요.
    파일을 csv/ 안에 두면 load_bus_stops()가 자동 인식한다.
[3] 정류소·노선별 평균 배차간격 — 미확보. data.go.kr "대구광역시 시내버스 평균 배차간격" 필요.

좌표 데이터 결합 시 가능한 기능:
 - 행사장 좌표 기준 인근 정류소 매칭 (B 케이스: EXCO·금호강·팔공산)
 - 시간대별 정류소 혼잡 예측 (지하철과 동일한 보간 모델 적용 가능)
"""

import os
import glob
import math
from typing import Optional

_BUS_DIR = os.path.join(
    os.path.dirname(__file__),
    "csv",
    "대구광역시_정류소별 시간대별 승하차인원_20251231",
)

# 정류소 위치 파일 (csv/에서 자동 감지 — CSV·XLSX 둘 다)
_BUS_STOP_CANDIDATES = [
    "csv/대구광역시_시내버스 정류소 위치정보.xlsx",
    "csv/대구광역시_시내버스 정류소 위치정보.csv",
    "csv/대구광역시_시내버스_정류소_위치정보.csv",
    "csv/시내버스 정류소 위치정보.csv",
    "csv/bus_stops.csv",
]

# 배차간격 파일
_BUS_HEADWAY_CANDIDATES = [
    "csv/대구광역시_시내버스_정류소별_노선별_평균배차간격_20251114.xlsx",
    "csv/대구광역시_시내버스 평균 배차간격.csv",
    "csv/bus_headway.csv",
]

# 모듈 캐시
_bus_df = None
_bus_stops = None
_bus_headway = None


def _read_table(path):
    """파일 확장자 따라 CSV(cp949) 또는 XLSX 자동 로드."""
    import pandas as pd
    if path.lower().endswith(".xlsx"):
        return pd.read_excel(path)
    for enc in ("cp949", "euc-kr", "utf-8"):
        try:
            return pd.read_csv(path, encoding=enc)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("csv", b"", 0, 0, f"unreadable: {path}")


def _euc_kr_csv(path):
    """레거시 호환 (월별 승하차는 csv 전용)."""
    return _read_table(path)


def load_bus_boarding():
    """12개월 정류소 승하차 데이터 통합 로드. 캐시됨.
    컬럼: 년월, 정류소명, 정류소ID, 구분(승차/하차), 05시~23시
    """
    global _bus_df
    if _bus_df is not None:
        return _bus_df
    import pandas as pd

    paths = sorted(glob.glob(os.path.join(_BUS_DIR, "*.csv")))
    if not paths:
        print(f"⚠️  버스 승하차 파일 없음: {_BUS_DIR}")
        _bus_df = pd.DataFrame()
        return _bus_df

    dfs = []
    for p in paths:
        try:
            dfs.append(_euc_kr_csv(p))
        except Exception as e:
            print(f"⚠️  버스 CSV 로드 오류: {os.path.basename(p)} — {e}")

    _bus_df = pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()
    print(f"🚌 버스 승하차 데이터 {len(_bus_df):,}건 로드 ({len(paths)}개월)")
    return _bus_df


def load_bus_stops():
    """정류소 위치 데이터 로드. 파일 미확보 시 빈 DataFrame.
    예상 컬럼: 정류소ID, 정류소명, 위도, 경도
    """
    global _bus_stops
    if _bus_stops is not None:
        return _bus_stops
    import pandas as pd

    for path in _BUS_STOP_CANDIDATES:
        if os.path.exists(path):
            try:
                _bus_stops = _read_table(path)
                print(f"🚏 정류소 위치 {len(_bus_stops):,}곳 로드 ({os.path.basename(path)})")
                return _bus_stops
            except Exception as e:
                print(f"⚠️  정류소 위치 로드 오류: {e}")

    _bus_stops = pd.DataFrame()
    return _bus_stops


def load_bus_headway():
    """정류소·노선별 평균 배차간격 데이터 로드. 미확보 시 빈 DataFrame."""
    global _bus_headway
    if _bus_headway is not None:
        return _bus_headway
    import pandas as pd

    for path in _BUS_HEADWAY_CANDIDATES:
        if os.path.exists(path):
            try:
                _bus_headway = _read_table(path)
                print(f"⏱️  배차간격 {len(_bus_headway):,}건 로드 ({os.path.basename(path)})")
                return _bus_headway
            except Exception as e:
                print(f"⚠️  배차간격 로드 오류: {e}")

    _bus_headway = pd.DataFrame()
    return _bus_headway


# ============================================================
# 분석 함수
# ============================================================
def get_stop_hourly_pattern(stop_id, mode: str = "승차") -> dict:
    """특정 정류소의 시간대별(5~23시) 평균 승하차 인원.
    Returns: {5: avg, 6: avg, ..., 23: avg}
    """
    df = load_bus_boarding()
    if df.empty:
        return {}

    try:
        sid = int(stop_id)
    except (TypeError, ValueError):
        return {}

    rows = df[(df["정류소ID"] == sid) & (df["구분"] == mode)]
    if rows.empty:
        return {}

    result = {}
    for h in range(5, 24):
        col = f"{h:02d}시"
        if col in rows.columns:
            result[h] = float(rows[col].mean())
    return result


def get_top_busy_stops(top_n: int = 20, hour: Optional[int] = None,
                       mode: str = "승차") -> list:
    """가장 붐비는 정류소 (시간대 지정 시 그 시간 기준)."""
    df = load_bus_boarding()
    if df.empty:
        return []

    boarding = df[df["구분"] == mode]
    if hour is not None:
        col = f"{hour:02d}시"
        if col not in boarding.columns:
            return []
        agg = boarding.groupby(["정류소ID", "정류소명"])[col].mean()
    else:
        hour_cols = [f"{h:02d}시" for h in range(5, 24)
                     if f"{h:02d}시" in boarding.columns]
        agg = boarding.groupby(["정류소ID", "정류소명"])[hour_cols].mean().sum(axis=1)

    top = agg.nlargest(top_n)
    return [
        {"stop_id": int(sid), "name": sname, "avg": round(float(v), 1)}
        for (sid, sname), v in top.items()
    ]


def _haversine_m(lat1, lon1, lat2, lon2) -> float:
    R = 6_371_000
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


def get_nearby_stops(lat: float, lon: float, radius_m: int = 500) -> list:
    """행사장 좌표 기준 반경 내 시내버스 정류소.
    위치 데이터 미확보 시 빈 리스트 반환.
    Returns: [{stop_id, name, lat, lon, dist_m}, ...] 거리순.
    """
    stops = load_bus_stops()
    if stops.empty:
        return []

    # 컬럼 자동 추정 (data.go.kr 표준 / 시 자체 데이터 변형 대응)
    col_id = next((c for c in stops.columns
                   if "정류소ID" in c or "ID" == c or "id" == c.lower()), None)
    col_nm = next((c for c in stops.columns if "정류소명" in c or "명" == c[-1:]), None)
    col_la = next((c for c in stops.columns if "위도" in c or "lat" in c.lower()), None)
    col_lo = next((c for c in stops.columns if "경도" in c or "lon" in c.lower()), None)
    col_routes = next((c for c in stops.columns
                       if "경유노선" in c and "수" not in c), None)
    col_dong = next((c for c in stops.columns if c == "동" or "행정동" in c), None)
    col_gugun = next((c for c in stops.columns if c == "구군" or "시군구" in c), None)

    if not (col_la and col_lo and col_nm):
        print("⚠️  정류소 위치 파일 컬럼 추정 실패")
        return []

    nearby = []
    for _, r in stops.iterrows():
        try:
            plat = float(r[col_la])
            plon = float(r[col_lo])
        except (TypeError, ValueError):
            continue
        d = _haversine_m(lat, lon, plat, plon)
        if d <= radius_m:
            routes_str = str(r[col_routes]) if col_routes else ""
            routes_list = [x.strip() for x in routes_str.replace("+", ",").split(",")
                           if x.strip() and x.strip().lower() != "nan"]
            nearby.append({
                "stop_id":  str(r[col_id]) if col_id else "",
                "name":     str(r[col_nm]),
                "lat":      plat,
                "lon":      plon,
                "dist_m":   round(d),
                "routes":   routes_list,
                "n_routes": len(routes_list),
                "gugun":    str(r[col_gugun]) if col_gugun else "",
                "dong":     str(r[col_dong]) if col_dong else "",
            })
    nearby.sort(key=lambda x: x["dist_m"])
    return nearby


def get_stop_headway(stop_id=None, stop_name: str = "",
                     day_type: str = "평일") -> list:
    """특정 정류소를 지나는 노선들의 평균 배차간격.
    stop_id가 있으면 우선 사용, 없으면 정류소명으로 매칭.
    Returns: [{route, headway_min, direction, first, last, daily}, ...]
    """
    df = load_bus_headway()
    if df.empty:
        return []

    col_id = next((c for c in df.columns if "정류소" in c and "ID" in c), None)
    col_nm = next((c for c in df.columns if c == "정류소"), None)
    col_rt = next((c for c in df.columns if c == "노선"), None)
    col_hw = next((c for c in df.columns if "배차" in c or "간격" in c), None)
    col_dir = next((c for c in df.columns if "진행방향" in c or "방향" in c), None)
    col_typ = next((c for c in df.columns if "시간표유형" in c or "유형" in c), None)
    col_fst = next((c for c in df.columns if "첫차" in c), None)
    col_lst = next((c for c in df.columns if "막차" in c), None)
    col_cnt = next((c for c in df.columns if "운행횟수" in c), None)

    if not (col_rt and col_hw):
        return []

    rows = df
    if stop_id:
        try:
            sid = int(stop_id)
            rows = df[df[col_id] == sid] if col_id else df
        except (TypeError, ValueError):
            pass
    if (rows is df or rows.empty) and stop_name and col_nm:
        rows = df[df[col_nm] == stop_name]
    if col_typ and day_type:
        rows = rows[rows[col_typ] == day_type]

    return [
        {
            "route":       str(r[col_rt]),
            "headway_min": float(r[col_hw]),
            "direction":   str(r[col_dir]) if col_dir else "",
            "first":       str(r[col_fst]) if col_fst else "",
            "last":        str(r[col_lst]) if col_lst else "",
            "daily":       int(r[col_cnt]) if col_cnt and not __import__('pandas').isna(r[col_cnt]) else 0,
        }
        for _, r in rows.iterrows()
    ]

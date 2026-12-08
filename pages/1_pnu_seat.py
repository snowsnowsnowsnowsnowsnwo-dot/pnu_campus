"""부산대학교 도서관 홈페이지가 사용하는 공개 좌석 JSON을 읽습니다.

홈페이지의 IntroService.getSeatRooms$ 요청과 동일한 GET 요청입니다.
인증 정보 없이 조회하며, 예시 데이터나 저장된 좌석 수로 대체하지 않습니다.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
import re
import time
from typing import Any

import requests

HOME_URL = "https://lib.pusan.ac.kr/"
API_URL = "https://lib.pusan.ac.kr/pyxis-api/1/seat-rooms"
KST = timezone(timedelta(hours=9), name="KST")

# 홈페이지의 도서관 선택 탭과 같은 값: (roomTypeId, buildingId, branchId)
LIBRARIES = {
    "새벽벌도서관": (5, 2, 2),
    "중앙도서관": (18, 1, 1),
    "미리내열람실": (6, 3, 2),
    "의생명과학도서관": (7, 4, 4),
    "나노생명과학도서관": (8, 5, 5),
}


class SeatDataError(RuntimeError):
    """화면에 안내할 수 있는 좌석 조회 오류."""


@dataclass(frozen=True)
class SeatRoom:
    room_id: int
    name: str
    floor: str
    total: int
    occupied: int
    available: int
    unavailable: int
    chargeable: bool
    message: str

    @property
    def label(self) -> str:
        return f"{self.floor}층 · {self.name}" if self.floor else self.name


@dataclass(frozen=True)
class SeatSnapshot:
    library: str
    rooms: tuple[SeatRoom, ...]
    fetched_at: datetime
    source_url: str


def _integer(value: Any, field: str) -> int:
    """문자열 정수는 허용하지만 음수·소수·불리언·누락값은 거부합니다."""
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        number = int(value)
    else:
        raise SeatDataError(f"공식 데이터의 {field} 값이 올바른 정수가 아닙니다.")
    if number < 0:
        raise SeatDataError(f"공식 데이터의 {field} 값이 음수입니다.")
    return number


def parse_rooms(payload: Any) -> tuple[SeatRoom, ...]:
    """원본 수치를 검증하여 화면에서 사용할 형태로 변환합니다."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise SeatDataError("학교 서버가 좌석 조회 성공 응답을 보내지 않았습니다.")
    if payload.get("code") == "success.noRecord":
        return ()
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise SeatDataError("공식 좌석 데이터 구조가 변경되었거나 비어 있습니다.")
    items = data["list"]
    if "totalCount" in data and _integer(data["totalCount"], "열람실 수") != len(items):
        raise SeatDataError("열람실 목록이 일부만 도착했습니다. 다시 조회해 주세요.")

    result = []
    seen = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("seats"), dict):
            raise SeatDataError("좌석 수 항목이 누락되었습니다.")
        room_id = _integer(item.get("id"), "열람실 ID")
        name = item.get("name")
        if room_id in seen or not isinstance(name, str) or not name.strip():
            raise SeatDataError("열람실 이름이 없거나 열람실이 중복되었습니다.")
        seen.add(room_id)
        counts = {key: _integer(item["seats"].get(key), key)
                  for key in ("total", "occupied", "available", "unavailable")}
        # API의 total은 사용 불가 좌석을 별도로 둡니다.
        # unavailable을 total에서 다시 빼거나 available로 계산하지 않습니다.
        if counts["occupied"] + counts["available"] != counts["total"]:
            raise SeatDataError(f"{name}: 전체·사용 중·잔여 좌석의 합계가 일치하지 않습니다.")
        chargeable = item.get("isChargeable")
        if type(chargeable) is not bool:
            raise SeatDataError(f"{name}: 배정 가능 여부가 누락되었습니다.")
        message = unescape(re.sub(r"<[^>]*>", " ", str(item.get("unableMessage") or "")))
        result.append(SeatRoom(
            room_id=room_id, name=name.strip(),
            floor=str(item["floor"]) if item.get("floor") is not None else "",
            **counts, chargeable=chargeable,
            message=" ".join(message.split()),
        ))
    return tuple(result)


def fetch_seats(library: str) -> SeatSnapshot:
    """선택한 도서관의 좌석을 한 번 조회합니다. 실패하면 예외를 보냅니다."""
    if library not in LIBRARIES:
        raise SeatDataError("지원하지 않는 도서관입니다.")
    room_type, building, branch = LIBRARIES[library]
    params = {
        "roomTypeId": room_type, "smufMethodCode": "PC",
        "buildingId": building, "branchId": branch,
    }
    for attempt in range(2):
        try:
            response = requests.get(
                API_URL, params=params,
                headers={"User-Agent": "Mozilla/5.0 (PNU-Seat-Student-Project/2.1)",
                         "Accept": "application/json", "Referer": HOME_URL,
                         "Cache-Control": "no-cache"},
                timeout=(5, 20),
            )
            # 일시적인 서버 오류만 한 번 재시도합니다. 접근 거부는 반복하지 않습니다.
            if response.status_code in (408, 500, 502, 503, 504) and attempt == 0:
                time.sleep(0.6)
                continue
            response.raise_for_status()
            payload = response.json()
        except requests.exceptions.SSLError as exc:
            raise SeatDataError("공식 서버의 보안 연결을 확인하지 못했습니다. 컴퓨터 날짜와 인증서를 확인해 주세요.") from exc
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt == 0:
                time.sleep(0.6)
                continue
            raise SeatDataError("학교 서버에 2회 연결을 시도했지만 응답을 받지 못했습니다. '지금 새로고침'으로 다시 시도해 주세요.") from exc
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "오류"
            raise SeatDataError(f"학교 서버에서 HTTP {status} 응답을 받았습니다. 잠시 후 다시 시도해 주세요.") from exc
        except requests.RequestException as exc:
            raise SeatDataError("학교 서버 연결에 실패했습니다. 인터넷 연결과 공식 홈페이지를 확인해 주세요.") from exc
        except ValueError as exc:
            raise SeatDataError("학교 서버가 좌석 JSON 대신 다른 페이지를 반환했습니다.") from exc
        rooms = parse_rooms(payload)
        return SeatSnapshot(library, rooms, datetime.now(KST), response.url)
    raise SeatDataError("학교 서버에서 좌석 정보를 받지 못했습니다.")

# 기존 Streamlit 화면 (단독 실행 및 팀 프로젝트 페이지 공용)
import streamlit as st
import altair as alt
import pandas as pd


st.set_page_config(page_title="PNU 좌석현황 | 12.08 수정판", page_icon="📚", layout="wide")
st.markdown("""
<style>
.block-container {max-width:1180px; padding-top:2.4rem; padding-bottom:3rem;}
h1 {letter-spacing:-0.045em;}
div[data-testid="stMetric"] {background:white; border:1px solid #dce5f1;
    border-radius:14px; padding:18px 20px;}
div[data-testid="stMetricValue"] {color:#1167b1;}
</style>
""", unsafe_allow_html=True)

st.caption("2026.12.08 연결 수정판 · 부산대학교 공식 도서관 데이터")
st.title("부산대 도서관 좌석현황")
st.write("도서관과 열람실을 선택하고, 지금 남아 있는 좌석을 확인하세요.")

with st.sidebar:
    st.header("조회 설정")
    library = st.selectbox("도서관 선택", list(LIBRARIES), key="library")
    auto_refresh = st.toggle("60초마다 자동 새로고침", value=True)
    st.link_button("부산대 도서관 홈페이지", HOME_URL, width="stretch")
    st.caption("화면을 열어 둔 동안 자동 조회합니다. 좌석 배정은 공식 홈페이지 또는 PNUL 앱에서 진행하세요.")


@st.cache_data(ttl=55, show_spinner=False)
def load_data(selected_library: str):
    # 열람실을 바꾸는 동안 같은 자료를 재사용해 중복 요청을 줄입니다.
    # 캐시에는 직렬화 가능한 기본 자료형만 저장합니다.
    return asdict(fetch_seats(selected_library))


def restore_snapshot(data: dict) -> SeatSnapshot:
    """캐시에서 읽은 사전을 현재 실행의 좌석 객체로 복원합니다."""
    return SeatSnapshot(
        library=data["library"],
        rooms=tuple(SeatRoom(**room) for room in data["rooms"]),
        fetched_at=data["fetched_at"],
        source_url=data["source_url"],
    )


@st.fragment(run_every=60 if auto_refresh else None)
def dashboard():
    title_col, refresh_col = st.columns([4, 1])
    title_col.subheader(library)
    if refresh_col.button("지금 새로고침", width="stretch"):
        load_data.clear(library)

    try:
        with st.spinner("공식 도서관에서 좌석 수를 가져오는 중입니다. 연결이 늦으면 한 번 자동 재시도합니다..."):
            snapshot = restore_snapshot(load_data(library))
    except SeatDataError as error:
        st.error(f"실시간 좌석 조회 실패 · {error}")
        st.info("현재 좌석 수와 차트를 표시할 수 없습니다. '지금 새로고침'으로 다시 시도해 주세요.")
        return

    st.caption(f"조회 시각 {snapshot.fetched_at:%Y.%m.%d %H:%M:%S} (한국시간) · 부산대학교 공식 공개 데이터")
    if not snapshot.rooms:
        st.info("선택한 도서관에서 공개한 열람실 좌석 정보가 없습니다.")
        return

    labels = {room.room_id: room.label for room in snapshot.rooms}
    options = [0, *labels]
    widget_key = f"room_{library}"
    # 갱신 중 열람실이 삭제되어도 오래된 선택값이 남지 않게 합니다.
    if widget_key in st.session_state and st.session_state[widget_key] not in options:
        st.session_state[widget_key] = 0
    selected_room = st.selectbox(
        "열람실 선택", options,
        format_func=lambda value: "전체 열람실" if value == 0 else labels[value],
        key=widget_key,
    )
    rooms = [room for room in snapshot.rooms if selected_room == 0 or room.room_id == selected_room]
    total = sum(room.total for room in rooms)
    occupied = sum(room.occupied for room in rooms)
    available = sum(room.available for room in rooms)
    unavailable = sum(room.unavailable for room in rooms)
    ratio = occupied / total * 100 if total else 0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("전체 좌석", f"{total:,}석")
    c2.metric("사용 중", f"{occupied:,}석")
    c3.metric("잔여 좌석", f"{available:,}석")
    c4.metric("이용률", f"{ratio:.1f}%" if total else "—")

    closed = [room for room in rooms if not room.chargeable]
    if closed:
        st.warning("배정 제한 열람실이 포함되어 있습니다. 잔여 좌석이 있어도 현재 배정되지 않을 수 있습니다.")
        for room in closed:
            st.caption(f"{room.label}: {room.message or '학교 서버에서 배정 불가로 표시했습니다.'}")
    st.caption(f"사용 불가 좌석 {unavailable:,}석은 별도 항목입니다. 전체·사용 중·잔여 좌석은 공식 서버 값을 그대로 사용합니다.")

    # 차트 1개: 열람실별 사용 중/잔여 좌석을 누적 가로 막대로 비교합니다.
    st.subheader("열람실별 좌석 비교")
    chart_rows = []
    for room in rooms:
        for state, count, order in [("사용 중", room.occupied, 0), ("잔여 좌석", room.available, 1)]:
            chart_rows.append({
                "열람실": room.label, "좌석 상태": state, "좌석 수": count,
                "순서": order, "전체 좌석": room.total,
                "배정 상태": "배정 가능" if room.chargeable else "배정 제한",
            })
    chart = (
        alt.Chart(pd.DataFrame(chart_rows)).mark_bar(size=23, cornerRadiusEnd=3)
        .encode(
            x=alt.X("좌석 수:Q", stack="zero", title="좌석 수 (석)", axis=alt.Axis(tickMinStep=1)),
            y=alt.Y("열람실:N", title=None, sort=[room.label for room in rooms],
                    axis=alt.Axis(labelLimit=240)),
            color=alt.Color("좌석 상태:N", title=None,
                            scale=alt.Scale(domain=["사용 중", "잔여 좌석"], range=["#2364AD", "#38BFA3"]),
                            legend=alt.Legend(orient="top")),
            order=alt.Order("순서:Q", sort="ascending"),
            tooltip=["열람실:N", "좌석 상태:N", alt.Tooltip("좌석 수:Q", format=",d"),
                     alt.Tooltip("전체 좌석:Q", format=",d"), "배정 상태:N"],
        )
        .properties(height=max(150, 36 * len(rooms)))
        .configure_view(strokeWidth=0)
        .configure_axis(labelFont="sans-serif", titleFont="sans-serif", labelFontSize=12)
    )
    st.altair_chart(chart, width="stretch")

    with st.expander("정확한 좌석 수 보기"):
        table = pd.DataFrame([{
            "열람실": room.label, "전체 좌석": room.total, "사용 중": room.occupied,
            "잔여 좌석": room.available, "사용 불가": room.unavailable,
            "배정 상태": "배정 가능" if room.chargeable else "배정 제한",
        } for room in rooms])
        st.dataframe(table, hide_index=True, width="stretch")

    st.caption("조회 시각은 이 프로그램이 응답을 받은 시각입니다. 학교 시스템의 갱신 주기에 따라 실제 좌석과 차이가 날 수 있습니다.")
    st.markdown(f"[공식 홈페이지]({HOME_URL}) · [이번 조회의 원본 데이터]({snapshot.source_url})")


dashboard()

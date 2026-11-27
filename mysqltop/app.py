"""애플리케이션 상태와 키보드 처리. 터미널 I/O가 없어 단위 테스트하기 쉽다.

키는 문자열로 다룬다: 출력 가능한 문자는 그 문자 자체("q", "S", " "),
특수 키는 "UP" "DOWN" "LEFT" "RIGHT" "PGUP" "PGDN" "HOME" "END" "ENTER"
"ESC" "BACKSPACE" "TAB" "BTAB" "F1" "CTRL_C"."""

from __future__ import annotations

import datetime as _dt
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Deque, Dict, List, Optional, Tuple

from . import views
from .collector import (
    ErrorMsg,
    InfoMsg,
    Kill,
    KillTarget,
    Message,
    Refresh,
    Settings,
    Snapshot,
    SnapshotMsg,
)
from .metrics import Gauges, StatusRow, rates
from .model import (
    Deadlock,
    DigestRate,
    EventRate,
    FileRate,
    Mode,
    SchemaInfo,
    Session,
    Txn,
    digest_rates,
    event_rates,
    file_rates,
)
from .util import disp, pretty

HISTORY = 1000
MESSAGE_SECS = 6.0


class _Rated:
    """누적 카운터 스냅샷 두 개로 초당 값을 만든다 (W, I, P 모드)."""

    def __init__(self, fn):
        self._fn = fn
        self._prev: Optional[Tuple[float, dict]] = None
        self.rows: list = []
        self.ready = False

    def apply(self, cur: dict, taken: float) -> None:
        prev = self._prev
        self.ready = prev is not None
        self.rows = self._fn(cur, prev[1] if prev else cur, taken - prev[0] if prev else 1.0)
        self._prev = (taken, cur)


class ServerState:
    """모니터링 중인 서버 하나에 대해 알고 있는 모든 것."""

    def __init__(self, name: str):
        self.name = name
        self.status: Optional[dict] = None
        self.prev_status: Optional[dict] = None
        self.sessions: List[Session] = []
        self.txns: List[Txn] = []
        self.deadlock: Optional[Deadlock] = None
        self.innodb: Dict[str, str] = {}
        self._waits = _Rated(event_rates)
        self._files = _Rated(file_rates)
        self._digests = _Rated(digest_rates)
        self.schemas: List[SchemaInfo] = []
        self.tables: List[dict] = []
        self.history: Deque[StatusRow] = deque(maxlen=HISTORY)  # 최신 항목이 앞
        self.updated: Optional[_dt.datetime] = None
        self.error: Optional[str] = None
        self.mode_error: Optional[str] = None  # 상태는 정상이지만 모드 데이터 조회가 실패

    # 초당 값 목록 (views에서 쓴다)
    @property
    def waits(self) -> List[EventRate]:
        return self._waits.rows

    @property
    def waits_ready(self) -> bool:
        return self._waits.ready

    @property
    def files(self) -> List[FileRate]:
        return self._files.rows

    @property
    def files_ready(self) -> bool:
        return self._files.ready

    @property
    def digests(self) -> List[DigestRate]:
        return self._digests.rows

    @property
    def digests_ready(self) -> bool:
        return self._digests.ready

    def apply(self, snap: Snapshot) -> None:
        now = _dt.datetime.now()
        if self.status is not None:
            self.prev_status = self.status
        if self.prev_status is not None:
            r = rates(snap.status, self.prev_status)
            if r is not None:
                self.history.appendleft(
                    StatusRow(now.strftime("%H:%M:%S"), r, Gauges.from_status(snap.status))
                )
        self.status = snap.status
        if snap.sessions is not None:
            self.sessions = snap.sessions
        if snap.txns is not None:
            self.txns = snap.txns
        if snap.deadlock is not None:
            self.deadlock = snap.deadlock
        if snap.innodb is not None:
            self.innodb = snap.innodb
        if snap.waits is not None:
            self._waits.apply(snap.waits, snap.taken)
        if snap.files is not None:
            self._files.apply(snap.files, snap.taken)
        if snap.digests is not None:
            self._digests.apply(snap.digests, snap.taken)
        if snap.schemas is not None:
            self.schemas = snap.schemas
        if snap.tables is not None:
            self.tables = snap.tables
        self.mode_error = snap.error
        self.updated = now
        self.error = None


# --- 입력 모드 ---------------------------------------------------------------


@dataclass
class Normal:
    pass


@dataclass
class Help:
    pass


@dataclass
class Prompt:
    kind: str  # "interval" | "filter" | "kill"
    buf: str = ""
    target: Optional[KillTarget] = None
    label: str = ""


@dataclass
class Detail:
    title: str
    text: str
    scroll: int = 0


@dataclass
class Picker:
    """서버 선택 팝업: 입력한 글자로 거르고 ↑↓로 고른다."""

    query: str = ""
    sel: int = 0


# --- 키 입력 후 메인 루프가 해야 할 일 -------------------------------------------


@dataclass(frozen=True)
class Action:
    kind: str  # "none" | "quit" | "settings" | "command"
    command: Any = None


NONE = Action("none")
QUIT = Action("quit")
SETTINGS = Action("settings")


def command(c: Any) -> Action:
    return Action("command", c)


class App:
    def __init__(self, names: List[str], mode: Mode, interval: float, show_idle: bool):
        self.servers = [ServerState(n) for n in names]
        self.server = 0
        self.mode = mode
        self.interval = float(interval)
        self.paused = False
        self.show_idle = show_idle
        self.filter = ""
        self.sort: Dict[Mode, Tuple[int, bool]] = {}
        self.selected = 0
        self.input: Any = Normal()
        self._message: Optional[Tuple[str, float]] = None
        # A 모드에서 Enter로 서버에 들어갈 때 돌아갈 모드
        self.last_mode = mode if mode is not Mode.OVERVIEW else Mode.QUERIES

    def settings(self) -> Settings:
        return Settings(self.server, self.mode, self.interval, self.paused, self.show_idle)

    def cur(self) -> ServerState:
        return self.servers[self.server]

    def flash(self, msg: str) -> None:
        self._message = (msg, time.monotonic())

    def message(self) -> Optional[str]:
        """아직 유효한(최근) 메시지가 있으면 반환한다."""
        if self._message and time.monotonic() - self._message[1] < MESSAGE_SECS:
            return self._message[0]
        return None

    def on_message(self, msg: Message) -> None:
        if isinstance(msg, SnapshotMsg):
            if not 0 <= msg.server < len(self.servers):
                return
            snap = msg.snap
            # 이미 벗어난 모드의 늦게 도착한 스냅샷은 세션 목록을 버린다
            # (세션 목록은 모드마다 다르게 걸러진다).
            if msg.server == self.server and snap.mode != self.mode and snap.mode.uses_sessions:
                snap = replace(snap, sessions=None)
            self.servers[msg.server].apply(snap)
        elif isinstance(msg, ErrorMsg):
            if 0 <= msg.server < len(self.servers):
                self.servers[msg.server].error = msg.error
        elif isinstance(msg, InfoMsg):
            self.flash(msg.text)

    def table(self) -> views.Table:
        """필터와 정렬을 적용한 현재 모드의 테이블."""
        if self.mode is Mode.OVERVIEW:
            t = views.overview(self.servers)
        else:
            t = views.build(self.mode, self.cur(), self.show_idle)
        t.filter(self.filter)
        t.sort(self.sort.get(self.mode))
        return t

    def _current_sort(self, t: views.Table) -> Tuple[int, bool]:
        return self.sort.get(self.mode) or t.default_sort or (0, False)

    def _set_mode(self, m: Mode) -> Action:
        if m == self.mode:
            return command(Refresh())
        if m is not Mode.OVERVIEW:
            self.last_mode = m
        self.mode = m
        self.selected = 0
        if m.uses_sessions:
            self.servers[self.server].sessions = []
        self.servers[self.server].mode_error = None
        return SETTINGS

    def _move_sel(self, delta: int) -> None:
        length = len(self.table().rows)
        if length == 0:
            self.selected = 0
            return
        cur = min(self.selected, length - 1)
        self.selected = max(0, min(length - 1, cur + delta))

    def _selected_row(self) -> Optional[views.Row]:
        rows = self.table().rows
        if not rows:
            return None
        return rows[min(self.selected, len(rows) - 1)]

    def handle_key(self, key: str) -> Action:
        if key == "CTRL_C":
            return QUIT
        inp, self.input = self.input, Normal()
        if isinstance(inp, Normal):
            return self._normal_key(key)
        if isinstance(inp, Help):
            return NONE  # 아무 키나 누르면 도움말을 닫는다
        if isinstance(inp, Picker):
            return self._picker_key(inp, key)
        if isinstance(inp, Detail):
            lines = len(inp.text.splitlines())
            sc = inp.scroll
            if key in ("ESC", "q", "ENTER"):
                return NONE
            if key in ("DOWN", "j"):
                sc = min(sc + 1, lines)
            elif key in ("UP", "k"):
                sc = max(sc - 1, 0)
            elif key in ("PGDN", " "):
                sc = min(sc + 20, lines)
            elif key == "PGUP":
                sc = max(sc - 20, 0)
            elif key == "HOME":
                sc = 0
            elif key == "END":
                sc = max(0, lines - 10)
            self.input = replace(inp, scroll=sc)
            return NONE
        # Prompt
        if inp.kind == "kill":
            if key in ("y", "Y"):
                return command(Kill(self.server, inp.target))
            self.flash("kill cancelled")
            return NONE
        if key == "ESC":
            return NONE
        if key == "ENTER":
            return self._submit_prompt(inp)
        if key == "BACKSPACE":
            self.input = replace(inp, buf=inp.buf[:-1])
        elif len(key) == 1 and key.isprintable():
            self.input = replace(inp, buf=inp.buf + key)
        else:
            self.input = inp
        return NONE

    def _submit_prompt(self, p: Prompt) -> Action:
        if p.kind == "interval":
            try:
                v = float(p.buf.strip())
            except ValueError:
                v = None
            if v is not None and 0.1 <= v <= 3600.0:
                self.interval = v
                self.flash(f"refresh interval set to {disp(v)}s")
                return SETTINGS
            self.flash(f"invalid interval: {p.buf!r} (0.1 – 3600 seconds)")
            return NONE
        if p.kind == "filter":
            self.filter = p.buf.strip()
            self.selected = 0
        return NONE

    def _normal_key(self, key: str) -> Action:
        if key == "q":
            return QUIT
        if key in ("?", "F1"):
            self.input = Help()
            return NONE
        if len(key) == 1 and key.isascii() and key.isupper() and Mode.from_key(key):
            return self._set_mode(Mode.from_key(key))
        if key == "p":
            self.paused = not self.paused
            self.flash("paused" if self.paused else "resumed")
            return SETTINGS
        if key == "s":
            self.input = Prompt("interval", disp(self.interval))
            return NONE
        if key in ("f", "/"):
            self.input = Prompt("filter", self.filter)
            return NONE
        if key == "c":
            self.filter = ""
            self.flash("filter cleared")
            return NONE
        if key == "i":
            self.show_idle = not self.show_idle
            self.flash(
                "showing idle / background entries" if self.show_idle else "hiding idle entries"
            )
            return SETTINGS
        if key == " ":
            return command(Refresh())
        if key in ("n", "TAB"):
            return self._switch_server(1)
        if key in ("N", "BTAB"):
            return self._switch_server(-1)
        if key in ("DOWN", "j"):
            self._move_sel(1)
        elif key == "UP":
            self._move_sel(-1)
        elif key == "PGDN":
            self._move_sel(20)
        elif key == "PGUP":
            self._move_sel(-20)
        elif key == "HOME":
            self.selected = 0
        elif key == "END":
            self._move_sel(1 << 30)
        elif key in (">", "<", "RIGHT", "LEFT"):
            t = self.table()
            if not t.sortable:
                self.flash("this view has a fixed order")
                return NONE
            ncols = len(t.columns)
            c, desc = self._current_sort(t)
            c = (c + 1) % ncols if key in (">", "RIGHT") else (c - 1) % ncols
            self.sort[self.mode] = (c, desc)
            self.flash(f"sort by {t.columns[c].title}")
        elif key == "r":
            c, desc = self._current_sort(self.table())
            self.sort[self.mode] = (c, not desc)
        elif key == "w":
            self.input = Picker(sel=self.server)
        elif key == "ENTER" and self.mode is Mode.OVERVIEW:
            row = self._selected_row()
            if row is not None and row.server is not None:
                return self._focus(row.server, self.last_mode)
        elif key in ("ENTER", "e"):
            row = self._selected_row()
            if row is not None and row.detail is not None:
                text = row.detail if isinstance(row.detail, str) else pretty(row.detail)
                self.input = Detail(row.title, text)
            else:
                self.flash("no detail available for this row")
        elif key in ("k", "x"):
            # innotop처럼 k = 연결 끊기(KILL), x = 실행 중인 문장만 중단(KILL QUERY)
            row = self._selected_row()
            tid = row.kill if row is not None else None
            if tid is None:
                self.flash("nothing to kill here (select a row in Q, T, L or D mode)")
            elif key == "k":
                extra = " and roll back its transaction" if self.mode is Mode.TRANSACTIONS else ""
                self.input = Prompt("kill", "", KillTarget(tid, "connection"),
                                    f"KILL connection {tid}{extra}? (y/N)")
            else:
                self.input = Prompt("kill", "", KillTarget(tid, "query"),
                                    f"KILL QUERY {tid} (stop the running statement only)? (y/N)")
        return NONE

    def _switch_server(self, delta: int) -> Action:
        count = len(self.servers)
        if count <= 1:
            self.flash("only one server configured (pass several servers or names to monitor more)")
            return NONE
        if self.mode is Mode.OVERVIEW:
            self._move_sel(delta)  # A 모드에서는 행 이동과 같다
            return NONE
        return self._focus((self.server + delta) % count, self.mode)

    def _focus(self, index: int, mode: Mode) -> Action:
        """서버 `index`를 화면에 띄운다 (A 모드였으면 `mode`로 바꾼다)."""
        self.server = index
        if self.mode is Mode.OVERVIEW:
            self.mode = mode
        if self.mode.uses_sessions:
            self.servers[index].sessions = []
        self.selected = 0
        self.flash(f"server {index + 1}/{len(self.servers)}: {self.servers[index].name}")
        return SETTINGS

    # --- 서버 선택 팝업 ---

    def picker_matches(self, query: str) -> List[int]:
        """이름 또는 호스트에 `query`가 들어간 서버 번호 (대소문자 무시)."""
        q = query.lower()
        out = []
        for i, st in enumerate(self.servers):
            host = str((st.status or {}).get("host", ""))
            if q in st.name.lower() or q in host.lower():
                out.append(i)
        return out

    def _picker_key(self, p: Picker, key: str) -> Action:
        matches = self.picker_matches(p.query)
        pos = matches.index(p.sel) if p.sel in matches else 0
        if key == "ESC":
            return NONE
        if key == "ENTER":
            if not matches:
                self.flash(f"no server matches {p.query!r}")
                return NONE
            mode = self.last_mode if self.mode is Mode.OVERVIEW else self.mode
            return self._focus(matches[pos], mode)
        if key in ("DOWN", "TAB") and matches:
            p = replace(p, sel=matches[min(pos + 1, len(matches) - 1)])
        elif key in ("UP", "BTAB") and matches:
            p = replace(p, sel=matches[max(pos - 1, 0)])
        elif key == "PGDN" and matches:
            p = replace(p, sel=matches[min(pos + 10, len(matches) - 1)])
        elif key == "PGUP" and matches:
            p = replace(p, sel=matches[max(pos - 10, 0)])
        elif key == "BACKSPACE":
            q = p.query[:-1]
            m = self.picker_matches(q)
            p = Picker(q, p.sel if p.sel in m else (m[0] if m else 0))
        elif len(key) == 1 and key.isprintable():
            q = p.query + key
            m = self.picker_matches(q)
            p = Picker(q, p.sel if p.sel in m else (m[0] if m else 0))
        self.input = p
        return NONE

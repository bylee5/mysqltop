"""서버 상태를 범용 테이블로 바꾼다. 같은 테이블이 대화형 TUI와
비대화형(batch, TSV) 출력 양쪽에 쓰인다."""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, List, Optional, Tuple, Union

from .collector import SYSTEM_SCHEMAS, is_monitoring_digest
from .metrics import Gauges, Rates, com_counters, interval_secs, pct, rates, var
from .model import Mode, ReplStatus, blocking_chains, user_summary, wait_category
from .util import disp, fmt_bytes, fmt_ms, fmt_num, fmt_pct, fmt_rate, fmt_secs, get, num

if TYPE_CHECKING:
    from .app import ServerState

Sort = Optional[Tuple[int, bool]]  # (컬럼, 내림차순 여부)


@dataclass
class Cell:
    text: str
    key: Union[float, str]  # 숫자는 숫자순, 문자열은 대소문자 무시 알파벳순


def s(text: str) -> Cell:
    """텍스트 셀 (알파벳순 정렬)."""
    return Cell(text, text)


def n(v: float, text: str) -> Cell:
    """`text`로 표시하고 `v`로 정렬하는 숫자 셀."""
    return Cell(text, float(v))


def blank() -> Cell:
    return Cell("", -1.0)


def _sort_key(c: Cell):
    # 숫자가 문자열보다 앞에 온다.
    return (0, c.key) if isinstance(c.key, float) else (1, c.key.lower())


class Tone(Enum):
    NORMAL = "normal"
    DIM = "dim"
    GOOD = "good"
    WARN = "warn"
    BAD = "bad"


@dataclass
class Row:
    cells: List[Cell]
    tone: Tone = Tone.NORMAL
    detail: Any = None  # dict(키: 값으로 표시) 또는 str(그대로 표시)
    title: str = "detail"  # 상세 팝업 제목
    kill: Optional[int] = None  # KILL 대상 스레드 ID
    server: Optional[int] = None  # A 모드: 이 행이 가리키는 서버 번호


@dataclass(frozen=True)
class Column:
    title: str
    width: int  # 0이면 "남은 공간을 모두 사용"
    right: bool = False


def col(title: str, width: int) -> Column:
    return Column(title, width, False)


def num_col(title: str, width: int) -> Column:
    return Column(title, width, True)


@dataclass
class Table:
    title: str
    columns: List[Column]
    rows: List[Row] = field(default_factory=list)
    default_sort: Sort = None
    sortable: bool = True  # False면 행이 원래 순서를 유지한다 (예: 시계열)

    def filter(self, flt: str) -> None:
        """어느 셀이든 `flt`를 포함하는 행만 남긴다 (대소문자 무시)."""
        if not flt:
            return
        f = flt.lower()
        self.rows = [r for r in self.rows if any(f in c.text.lower() for c in r.cells)]

    def sort(self, sort: Sort) -> None:
        if not self.sortable:
            return
        sort = sort or self.default_sort
        if sort is None:
            return
        c, desc = sort
        if c < len(self.columns):
            # 안정 정렬: 동률 행은 원래 순서를 유지한다.
            self.rows.sort(key=lambda r: _sort_key(r.cells[c]), reverse=desc)


def _rates(st: "ServerState") -> Optional[Rates]:
    if st.status is None or st.prev_status is None:
        return None
    return rates(st.status, st.prev_status)


def _opt(v: Optional[float], fmt=fmt_num) -> str:
    return "n/a" if v is None else fmt(v)


def header(st: "ServerState") -> List[str]:
    """모든 모드 위에 표시되는 헤더: 서버 정보, 처리량, 자원."""
    status = st.status
    if status is None:
        return [f"{st.name}: waiting for first sample…"]
    g = Gauges.from_status(status)
    hostport = f"{g.host}:{g.port}" if g.port else g.host
    ed = f" {g.edition}" if g.edition else ""
    lines = [
        f"{hostport} │ {g.version}{ed} │ {g.role_text()} │ up {fmt_secs(g.uptime)} │ "
        f"conns {fmt_num(g.threads_connected)}/{fmt_num(g.max_conns)} ({fmt_pct(g.conn_pct())}) "
        f"max used {fmt_num(g.max_used)} │ bp {fmt_bytes(g.bp_size)} │ "
        f"flush_log {var(status, 'innodb_flush_log_at_trx_commit') or '?'} sync_binlog {var(status, 'sync_binlog') or '?'}"
    ]
    r = _rates(st)
    if r is None:
        lines.append("collecting baseline for rates…")
        return lines
    lines.append(
        f"qps {fmt_rate(r.questions)} │ sel {fmt_rate(r.select)} ins {fmt_rate(r.insert)} "
        f"upd {fmt_rate(r.update)} del {fmt_rate(r.delete)} │ commit {fmt_rate(r.commit)} "
        f"rollback {fmt_rate(r.rollback)} │ slow/s {fmt_rate(r.slow)} │ "
        f"conn/s {fmt_rate(r.connections)} aborted {fmt_rate(r.aborted_connects + r.aborted_clients)} │ "
        f"tmp disk/s {fmt_rate(r.tmp_disk)} │ full join/s {fmt_rate(r.full_join)} scan/s {fmt_rate(r.scan)}"
    )
    lines.append(
        f"threads run {fmt_num(g.threads_running)} conn {fmt_num(g.threads_connected)} "
        f"cached {fmt_num(g.threads_cached)} created/s {fmt_rate(r.threads_created)} │ "
        f"row lock waits/s {fmt_rate(r.row_lock_waits)} now {disp(g.row_lock_current)} "
        f"avg {fmt_ms(r.row_lock_wait_ms)} │ deadlocks/s {fmt_rate(r.deadlocks)} │ "
        f"history list {_opt(g.history_len)} │ open tables {fmt_num(g.open_tables)}/{fmt_num(g.table_cache)}"
    )
    lines.append(
        f"bp hit {fmt_pct(r.hit_ratio)} dirty {fmt_pct(g.dirty_pct())} free {fmt_pct(g.free_pct())} │ "
        f"rows/s rd {fmt_rate(r.rows_read)} ins {fmt_rate(r.rows_inserted)} upd {fmt_rate(r.rows_updated)} "
        f"del {fmt_rate(r.rows_deleted)} │ disk rd/s {fmt_rate(r.bp_reads)} flush/s {fmt_rate(r.pages_flushed)} │ "
        f"data r {fmt_bytes(r.data_read)}/s w {fmt_bytes(r.data_written)}/s │ redo {fmt_bytes(r.log_written)}/s │ "
        f"net in {fmt_bytes(r.bytes_in)}/s out {fmt_bytes(r.bytes_out)}/s"
    )
    return lines


def build(mode: Mode, st: "ServerState", show_idle: bool) -> Table:
    builders = {
        Mode.QUERIES: lambda: _queries(st, show_idle),
        Mode.TRANSACTIONS: lambda: _transactions(st),
        Mode.LOCKS: lambda: _locks(st),
        Mode.DEADLOCK: lambda: _deadlock(st),
        Mode.COMMANDS: lambda: _commands(st, show_idle),
        Mode.WAITS: lambda: _waits(st, show_idle),
        Mode.STATUS: lambda: _status_history(st),
        Mode.BUFFERS: lambda: _buffers(st),
        Mode.IO: lambda: _files(st, show_idle),
        Mode.REPLICATION: lambda: _replication(st),
        Mode.DIGESTS: lambda: _digests(st, show_idle),
        Mode.SCHEMAS: lambda: _schemas(st, show_idle),
        Mode.USERS: lambda: _users(st, show_idle),
        Mode.OVERVIEW: lambda: overview([st]),
    }
    t = builders[mode]()
    if st.mode_error and mode is not Mode.OVERVIEW:
        t.title = f"not available: {st.mode_error}"
    return t


# --- A: 전체 서버 -----------------------------------------------------------------


def overview_header(servers: List["ServerState"]) -> List[str]:
    """A 모드 헤더: 전체 서버 합계."""
    up = [st for st in servers if st.status is not None and not st.error]
    down = [st for st in servers if st.error]
    waiting = len(servers) - len(up) - len(down)
    qps = conns = running = 0.0
    lags = []
    for st in up:
        g = Gauges.from_status(st.status)
        conns += g.threads_connected
        running += g.threads_running
        if g.lag is not None:
            lags.append(g.lag)
        r = _rates(st)
        if r is not None:
            qps += r.questions
    line = (
        f"{len(servers)} servers │ {len(up)} up │ {len(down)} down"
        f"{f' │ {waiting} connecting' if waiting else ''} │ total qps {fmt_rate(qps)} │ "
        f"conns {fmt_num(conns)} │ running {fmt_num(running)} │ "
        f"max replica lag {fmt_secs(max(lags)) if lags else 'n/a'}"
    )
    lines = [line]
    if down:
        names = ", ".join(st.name for st in down[:5]) + (" …" if len(down) > 5 else "")
        lines.append(f"DOWN: {names}")
    return lines


_OVERVIEW_COLS = [
    col("Server", 26),
    col("Role", 16),
    col("Version", 16),
    num_col("Up", 7),
    num_col("Conns", 6),
    num_col("Run", 4),
    num_col("QPS", 8),
    num_col("Writes/s", 8),
    num_col("Slow/s", 6),
    num_col("Hit%", 6),
    num_col("LkWait", 6),
    num_col("HistLen", 7),
    num_col("Lag", 6),
    col("Status", 0),
]


def overview(servers: List["ServerState"]) -> Table:
    """A 모드: 서버마다 한 줄. Enter로 그 서버의 화면으로 들어간다."""
    rows: List[Row] = []
    for i, st in enumerate(servers):
        status = st.status
        err = (st.error or "").replace("status query failed: ", "")
        if status is None:
            text = f"DOWN: {err}" if st.error else "connecting…"
            cells = [s(st.name), s("")] + [blank() for _ in range(len(_OVERVIEW_COLS) - 3)] + [s(text)]
            rows.append(Row(cells, tone=Tone.BAD if st.error else Tone.DIM, server=i))
            continue
        g = Gauges.from_status(status)
        r = _rates(st)

        def rt(v: Optional[float], fmt=fmt_rate) -> Cell:
            return blank() if v is None else n(v, fmt(v))

        if st.error:
            tone, text = Tone.BAD, f"DOWN: {err}"
        elif g.repl_broken:
            tone, text = Tone.BAD, "replication stopped"
        elif (g.lag is not None and g.lag >= 10) or g.row_lock_current > 0 or g.conn_pct() >= 80:
            tone, text = Tone.WARN, "ok"
        else:
            tone, text = Tone.NORMAL, "ok"
        rows.append(
            Row(
                [
                    s(st.name),
                    s(g.role + (" (ro)" if g.read_only and g.role in ("standalone", "source") else "")),
                    s(g.version),
                    n(g.uptime, fmt_secs(g.uptime)),
                    n(g.threads_connected, fmt_num(g.threads_connected)),
                    n(g.threads_running, fmt_num(g.threads_running)),
                    rt(r.questions if r else None),
                    rt(r.writes if r else None),
                    rt(r.slow if r else None),
                    rt(r.hit_ratio if r else None, lambda v: f"{v:.1f}"),
                    n(g.row_lock_current, disp(g.row_lock_current)),
                    rt(g.history_len, fmt_num),
                    rt(g.lag, fmt_secs),
                    s(text),
                ],
                tone=tone,
                detail=_status_detail(status),
                title=f"server {st.name}",
                server=i,
            )
        )
    return Table(
        title=f"{len(servers)} servers (Enter = open server, w = pick server)",
        columns=list(_OVERVIEW_COLS),
        rows=rows,
    )


def _status_detail(status: dict) -> dict:
    """상세 팝업용: 서버 정보, 변수, 상태 변수 순."""
    out = {k: v for k, v in status.items() if k not in ("status", "vars", "metrics", "repl")}
    out["variables"] = status.get("vars", {})
    out["innodb_metrics"] = status.get("metrics", {})
    out["global status"] = status.get("status", {})
    return out


# --- Q: 프로세스 목록 ---------------------------------------------------------------


def _session_tone(o) -> Tone:
    state = o.state.lower()
    if o.trx_state == "LOCK WAIT" or "lock" in state and "waiting" in state:
        return Tone.BAD
    if o.active and o.secs >= 10.0:
        return Tone.WARN
    if not o.active:
        return Tone.DIM
    return Tone.NORMAL


def _queries(st: "ServerState", show_all: bool) -> Table:
    hidden = 0 if show_all else sum(1 for o in st.sessions if o.is_background())
    rows = []
    for o in st.sessions:
        if not show_all and o.is_background():
            continue
        rows.append(
            Row(
                [
                    n(o.id, str(o.id)),
                    s(o.user),
                    s(o.host),
                    s(o.db),
                    s(o.command),
                    n(o.secs, fmt_secs(o.secs)),
                    s(o.state),
                    n(-1 if o.trx_secs is None else o.trx_secs,
                      "" if o.trx_secs is None else fmt_secs(o.trx_secs)),
                    n(o.rows_locked, fmt_num(o.rows_locked) if o.rows_locked else ""),
                    s(o.info),
                ],
                tone=_session_tone(o),
                detail=o.raw | {"trx_secs": o.trx_secs, "trx_state": o.trx_state,
                                "trx_rows_locked": o.rows_locked, "trx_rows_modified": o.rows_modified},
                title=f"thread {o.id}",
                kill=o.id if o.id > 0 else None,
            )
        )
    title = (
        f"{len(rows)} threads ({hidden} sleeping/background hidden; i = show)"
        if hidden
        else f"{len(rows)} threads"
    )
    return Table(
        title=title,
        columns=[
            num_col("ID", 7),
            col("User", 12),
            col("Host", 18),
            col("DB", 12),
            col("Command", 10),
            num_col("Time", 7),
            col("State", 22),
            num_col("Trx", 7),
            num_col("RowLk", 6),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=(5, True),
    )


# --- T: InnoDB 트랜잭션 -------------------------------------------------------------


def _transactions(st: "ServerState") -> Table:
    rows = []
    idle = waiting = 0
    for t in st.txns:
        idle += t.idle
        waiting += t.state == "LOCK WAIT"
        if t.open_secs >= 30.0:
            tone = Tone.BAD
        elif t.open_secs >= 5.0 or t.state == "LOCK WAIT":
            tone = Tone.WARN
        else:
            tone = Tone.NORMAL
        state = "IDLE" if t.idle and t.state == "RUNNING" else t.state
        rows.append(
            Row(
                [
                    n(t.thread, str(t.thread)),
                    s(t.trx_id),
                    s(state),
                    n(t.open_secs, fmt_secs(t.open_secs)),
                    n(t.idle_secs, fmt_secs(t.idle_secs) if t.idle else ""),
                    n(t.wait_secs, fmt_secs(t.wait_secs) if t.wait_secs else ""),
                    n(t.rows_locked, fmt_num(t.rows_locked)),
                    n(t.rows_modified, fmt_num(t.rows_modified)),
                    n(t.tables_locked, disp(t.tables_locked)),
                    s(t.isolation),
                    s(t.user),
                    s(t.host),
                    s(t.db),
                    s(t.text),
                ],
                tone=tone,
                detail=t.raw,
                title=f"transaction {t.trx_id} (thread {t.thread})",
                kill=t.thread if t.thread > 0 else None,
            )
        )
    return Table(
        title=(f"{len(rows)} InnoDB transactions, {idle} idle in transaction, {waiting} in lock wait "
               "(k = kill connection, rolls back)"),
        columns=[
            num_col("ID", 7),
            col("TrxID", 15),
            col("State", 10),
            num_col("Open", 7),
            num_col("Idle", 7),
            num_col("Wait", 6),
            num_col("RowLk", 7),
            num_col("RowMod", 7),
            num_col("Tbl", 3),
            col("Isolation", 15),
            col("User", 12),
            col("Host", 16),
            col("DB", 12),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=(3, True),
    )


# --- L: 락 대기 체인 ---------------------------------------------------------------


def _locks(st: "ServerState") -> Table:
    chain = blocking_chains(st.sessions)
    heads = sum(1 for b in chain if b.depth == 0 and b.blocking > 0)
    rows = []
    for b in chain:
        o = b.session
        tid = ("  " * b.depth + ("└ " if b.depth else "")) + str(o.id)
        if b.depth == 0:
            tone = Tone.BAD  # 체인의 머리: 원인
        elif o.wait_secs >= 5:
            tone = Tone.WARN
        else:
            tone = Tone.NORMAL
        blocked_by = str(o.blocked_by) if o.blocked_by else ""
        if len(o.blockers) > 1:
            blocked_by += f"+{len(o.blockers) - 1}"
        rows.append(
            Row(
                [
                    Cell(tid, float(o.id)),
                    n(o.blocked_by, blocked_by),
                    n(b.blocking, str(b.blocking) if b.blocking else ""),
                    s(o.lock_kind),
                    s(o.lock_mode),
                    n(o.wait_secs, fmt_secs(o.wait_secs) if o.blocked_by else ""),
                    s(o.lock_object),
                    s(o.lock_data),
                    s(o.user),
                    s(o.command),
                    n(o.secs, fmt_secs(o.secs)),
                    n(-1 if o.trx_secs is None else o.trx_secs,
                      "" if o.trx_secs is None else fmt_secs(o.trx_secs)),
                    s(o.info),
                ],
                tone=tone,
                detail=o.raw | {"blocked_by": list(o.blockers), "lock_kind": o.lock_kind,
                                "lock_mode": o.lock_mode, "lock_object": o.lock_object,
                                "lock_data": o.lock_data, "trx_secs": o.trx_secs},
                title=f"thread {o.id}",
                kill=o.id if o.id > 0 else None,
            )
        )
    r = _rates(st)
    extra = (
        f" │ row lock waits/s {fmt_rate(r.row_lock_waits)} │ deadlocks/s {fmt_rate(r.deadlocks)}" if r else ""
    )
    return Table(
        title=f"{len(rows)} threads in {heads} lock-wait chains (blocker first; row = InnoDB, MDL = metadata){extra}",
        columns=[
            col("ID", 10),
            num_col("BlkBy", 6),
            num_col("Blocking", 8),
            col("Kind", 4),
            col("Mode", 14),
            num_col("Wait", 6),
            col("Object", 24),
            col("LockData", 14),
            col("User", 10),
            col("Command", 8),
            num_col("Time", 7),
            num_col("Trx", 7),
            col("Query", 0),
        ],
        rows=rows,
    )


# --- D: 마지막 교착 상태 -------------------------------------------------------------


def _deadlock(st: "ServerState") -> Table:
    d = st.deadlock
    rows: List[Row] = []
    title = "latest detected deadlock (SHOW ENGINE INNODB STATUS)"
    if d is not None:
        if d.error:
            title = d.error
        else:
            title = (f"latest deadlock {d.when} │ {len(d.txns)} transactions │ "
                     f"victim ({d.victim_no}) was rolled back │ Enter = full text")
            for t in d.txns:
                rows.append(
                    Row(
                        [
                            n(t.no, f"({t.no})"),
                            s("VICTIM" if t.victim else ""),
                            n(t.thread, str(t.thread)),
                            s(t.trx_id),
                            n(t.active_secs, fmt_secs(t.active_secs)),
                            s(t.user),
                            s(t.host),
                            s(t.rows_locked),
                            s(t.undo),
                            s(t.holds),
                            s(t.waits),
                            s(t.query),
                        ],
                        tone=Tone.BAD if t.victim else Tone.NORMAL,
                        detail=d.text,
                        title=f"deadlock {d.when}",
                        kill=None,
                    )
                )
    return Table(
        title=title,
        columns=[
            num_col("No", 4),
            col("Victim", 6),
            num_col("Thread", 7),
            col("TrxID", 12),
            num_col("Active", 7),
            col("User", 10),
            col("Host", 14),
            num_col("RowLk", 6),
            num_col("Undo", 5),
            col("Holds", 26),
            col("Waits for", 26),
            col("Query", 0),
        ],
        rows=rows,
        sortable=False,
    )


# --- C: 명령 요약 ----------------------------------------------------------------


def _commands(st: "ServerState", show_all: bool) -> Table:
    rows: List[Row] = []
    title = "Com_* counters (statements executed by type)"
    cur = st.status
    if cur is not None:
        c = com_counters(cur)
        prev = st.prev_status
        dt = interval_secs(cur, prev) if prev is not None else None
        p = com_counters(prev) if prev is not None else {}
        entries = []
        for name, total in c.items():
            if total <= 0 and not show_all:
                continue
            rate = max(0.0, total - p.get(name, total)) / dt if dt else 0.0
            entries.append((name, rate, total))
        sum_rate = sum(e[1] for e in entries)
        sum_total = sum(e[2] for e in entries)
        title = (f"{fmt_rate(sum_rate)} statements/s across {len(entries)} command types"
                 f"{'' if show_all else ' (never-used hidden; i = show all)'}")
        for name, rate, total in entries:
            rows.append(
                Row(
                    [
                        s(name),
                        n(rate, fmt_rate(rate)),
                        n(pct(rate, sum_rate), fmt_pct(pct(rate, sum_rate))),
                        n(total, fmt_num(total)),
                        n(pct(total, sum_total), fmt_pct(pct(total, sum_total))),
                    ],
                    tone=Tone.DIM if rate == 0 else Tone.NORMAL,
                )
            )
    return Table(
        title=title,
        columns=[col("Command", 28), num_col("/s", 9), num_col("Now%", 7), num_col("Total", 10),
                 num_col("Total%", 7)],
        rows=rows,
        default_sort=(1, True),
    )


# --- W: 대기 이벤트 ---------------------------------------------------------------


PS_OFF = "performance_schema is OFF (set performance_schema = ON in my.cnf and restart)"


def _ps_off(st: "ServerState") -> bool:
    return st.status is not None and var(st.status, "performance_schema").upper() == "OFF"


def _waits(st: "ServerState", show_all: bool) -> Table:
    rows: List[Row] = []
    ps_off = _ps_off(st)
    sum_rate = sum(e.wait_ms for e in st.waits)
    sum_total = sum(e.e.wait_ps for e in st.waits)
    for e in st.waits:
        if not show_all and st.waits_ready and e.wait_ms == 0:
            continue
        avg = e.wait_ms / e.count if e.count else (e.e.wait_ps / 1e9 / e.e.count if e.e.count else 0.0)
        rows.append(
            Row(
                [
                    s(e.e.name),
                    s(wait_category(e.e.name)),
                    n(e.wait_ms, fmt_rate(e.wait_ms)),
                    n(pct(e.wait_ms, sum_rate), fmt_pct(pct(e.wait_ms, sum_rate))),
                    n(e.count, fmt_rate(e.count)),
                    n(avg, fmt_ms(avg)),
                    n(e.e.wait_ps, fmt_secs(e.e.wait_ps / 1e12)),
                    n(pct(e.e.wait_ps, sum_total), fmt_pct(pct(e.e.wait_ps, sum_total))),
                    n(e.e.count, fmt_num(e.e.count)),
                ],
                tone=Tone.DIM if e.wait_ms == 0 else (Tone.WARN if "/lock/" in e.e.name else Tone.NORMAL),
            )
        )
    if ps_off:
        title = PS_OFF
    elif st.waits_ready:
        title = (f"{fmt_rate(sum_rate)} ms waited per second (performance_schema wait events, idle excluded)"
                 f"{'' if show_all else '; quiet events hidden, i = show all'}")
    else:
        title = "collecting baseline… (rates appear after the second sample)"
    return Table(
        title=title,
        columns=[
            col("Event", 44),
            col("Category", 12),
            num_col("ms/s", 9),
            num_col("Now%", 6),
            num_col("Waits/s", 8),
            num_col("AvgWait", 9),
            num_col("TotalTime", 10),
            num_col("Total%", 7),
            num_col("Waits", 9),
        ],
        rows=rows,
        default_sort=(2, True) if st.waits_ready else (6, True),
    )


# --- S: 시간별 상태 ---------------------------------------------------------------


def _status_history(st: "ServerState") -> Table:
    rows = []
    for h in st.history:
        r, g = h.rates, h.gauges
        rows.append(
            Row(
                [
                    s(h.time),
                    n(r.questions, fmt_rate(r.questions)),
                    n(r.select, fmt_rate(r.select)),
                    n(r.insert, fmt_rate(r.insert)),
                    n(r.update, fmt_rate(r.update)),
                    n(r.delete, fmt_rate(r.delete)),
                    n(r.commit, fmt_rate(r.commit)),
                    n(r.slow, fmt_rate(r.slow)),
                    n(g.threads_connected, fmt_num(g.threads_connected)),
                    n(g.threads_running, fmt_num(g.threads_running)),
                    n(r.rows_read, fmt_rate(r.rows_read)),
                    n(r.rows_inserted + r.rows_updated + r.rows_deleted,
                      fmt_rate(r.rows_inserted + r.rows_updated + r.rows_deleted)),
                    n(r.hit_ratio, f"{r.hit_ratio:.1f}"),
                    n(r.bp_reads, fmt_rate(r.bp_reads)),
                    n(r.pages_flushed, fmt_rate(r.pages_flushed)),
                    n(r.row_lock_waits, fmt_rate(r.row_lock_waits)),
                    n(r.deadlocks, fmt_rate(r.deadlocks)),
                    n(r.tmp_disk, fmt_rate(r.tmp_disk)),
                    n(r.log_written, fmt_bytes(r.log_written)),
                    n(r.bytes_in, fmt_bytes(r.bytes_in)),
                    n(r.bytes_out, fmt_bytes(r.bytes_out)),
                    n(-1 if g.lag is None else g.lag, "" if g.lag is None else f"{g.lag:.0f}"),
                ],
                tone=Tone.WARN if g.row_lock_current > 0 or r.deadlocks > 0 else Tone.NORMAL,
            )
        )
    return Table(
        title="one row per refresh, newest first; rates are per second",
        columns=[
            col("Time", 8),
            num_col("qps", 7),
            num_col("sel", 7),
            num_col("ins", 6),
            num_col("upd", 6),
            num_col("del", 6),
            num_col("cmt", 6),
            num_col("slow", 5),
            num_col("conn", 5),
            num_col("run", 4),
            num_col("rowRd", 7),
            num_col("rowChg", 6),
            num_col("hit%", 5),
            num_col("dskRd", 6),
            num_col("flush", 6),
            num_col("lkWt", 5),
            num_col("dlck", 4),
            num_col("tmpD", 5),
            num_col("redo/s", 7),
            num_col("netIn", 7),
            num_col("netOut", 7),
            num_col("lag", 5),
        ],
        rows=rows,
        sortable=False,
    )


# --- B: InnoDB 버퍼 풀 / 로그 --------------------------------------------------------


def _innodb_num(sections: dict, section: str, pattern: str) -> Optional[float]:
    m = re.search(pattern, sections.get(section, ""))
    return float(m.group(1)) if m else None


def _buffers(st: "ServerState") -> Table:
    rows: List[Row] = []
    cur = st.status
    if cur is not None:
        g = Gauges.from_status(cur)
        r = _rates(st)
        ps = g.page_size

        def gauge(name: str, v: str, tone: Tone = Tone.NORMAL) -> None:
            rows.append(Row([s(name), s(v), s("")], tone=tone))

        def rate(name: str, v: Optional[float], tone: Tone = Tone.NORMAL, fmt=fmt_rate) -> None:
            rows.append(Row([s(name), s(""), s("" if v is None else f"{fmt(v)}/s")], tone=tone))

        inst = num(cur, ["vars", "innodb_buffer_pool_instances"])
        gauge("buffer pool size", fmt_bytes(g.bp_size) + (f" ({disp(inst)} instances)" if inst else ""))
        gauge("pages total", f"{fmt_num(g.bp_pages)} ({fmt_bytes(g.bp_pages * ps)})")
        gauge("pages data", f"{fmt_num(g.bp_data)} ({fmt_bytes(g.bp_data * ps)})")
        gauge("pages free", f"{fmt_num(g.bp_free)} ({fmt_pct(g.free_pct())})",
              Tone.WARN if g.bp_pages and g.free_pct() < 1 else Tone.NORMAL)
        gauge("pages dirty", f"{fmt_num(g.bp_dirty)} ({fmt_pct(g.dirty_pct())})",
              Tone.WARN if g.dirty_pct() >= 75 else Tone.NORMAL)
        gauge("pages misc (adaptive hash, locks…)", fmt_num(g.bp_misc))
        if r is not None:
            gauge("hit ratio (this interval)", fmt_pct(r.hit_ratio), Tone.WARN if r.hit_ratio < 95 else Tone.NORMAL)
        reqs = num(cur, ["status", "Innodb_buffer_pool_read_requests"])
        disk = num(cur, ["status", "Innodb_buffer_pool_reads"])
        gauge("hit ratio (since start)", fmt_pct(100.0 - pct(disk, reqs)) if reqs else "n/a")
        rate("read requests (logical)", r.bp_read_requests if r else None)
        rate("reads from disk", r.bp_reads if r else None)
        rate("read-ahead pages", r.read_ahead if r else None)
        rate("read-ahead evicted unused", r.read_ahead_evicted if r else None)
        rate("write requests", r.bp_write_requests if r else None)
        rate("pages flushed", r.pages_flushed if r else None)
        rate("doublewrite pages", r.dblwr_pages if r else None)
        # 빈 페이지를 기다림 = 플러시가 쓰기를 못 따라감
        rate("waits for free page", r.bp_wait_free if r else None,
             Tone.BAD if r and r.bp_wait_free > 0 else Tone.NORMAL)

        sec = st.innodb or {}
        lsn = _innodb_num(sec, "LOG", r"Log sequence number\s+(\d+)")
        ckpt = _innodb_num(sec, "LOG", r"Last checkpoint at\s+(\d+)")
        flushed = _innodb_num(sec, "LOG", r"Log flushed up to\s+(\d+)")
        if lsn is not None:
            gauge("log sequence number", f"{lsn:.0f}")
        if lsn is not None and flushed is not None:
            gauge("log not yet flushed", fmt_bytes(max(0.0, lsn - flushed)))
        age = lsn - ckpt if lsn is not None and ckpt is not None else g.checkpoint_age
        if age is not None:
            cap = g.redo_capacity
            p = pct(age, cap) if cap else 0.0
            gauge("checkpoint age", f"{fmt_bytes(age)}" + (f" ({fmt_pct(p)} of {fmt_bytes(cap)} redo)" if cap else ""),
                  Tone.BAD if p >= 80 else Tone.WARN if p >= 60 else Tone.NORMAL)
        rate("redo written", r.log_written if r else None, fmt=fmt_bytes)
        rate("redo write requests", r.log_write_requests if r else None)
        rate("redo log fsyncs", r.log_fsyncs if r else None)
        rate("redo log waits (log buffer too small)", r.log_waits if r else None,
             Tone.WARN if r and r.log_waits > 0 else Tone.NORMAL)
        gauge("pending reads / writes / fsyncs",
              f"{disp(g.pending_reads)} / {disp(g.pending_writes)} / {disp(g.pending_fsyncs)}",
              Tone.WARN if g.pending_reads + g.pending_writes + g.pending_fsyncs > 0 else Tone.NORMAL)
        gauge("pending log writes + fsyncs", disp(g.pending_log))
        rate("data reads", r.data_reads if r else None)
        rate("data read", r.data_read if r else None, fmt=fmt_bytes)
        rate("data writes", r.data_writes if r else None)
        rate("data written", r.data_written if r else None, fmt=fmt_bytes)
        rate("data fsyncs", r.data_fsyncs if r else None)
        rate("rows read", r.rows_read if r else None)
        rate("rows inserted", r.rows_inserted if r else None)
        rate("rows updated", r.rows_updated if r else None)
        rate("rows deleted", r.rows_deleted if r else None)
        rate("row lock waits", r.row_lock_waits if r else None)
        gauge("row lock waits now", disp(g.row_lock_current), Tone.WARN if g.row_lock_current else Tone.NORMAL)
        gauge("row lock wait avg (since start)", fmt_ms(g.row_lock_avg_ms))
        hl = g.history_len
        gauge("history list length (undo not yet purged)", _opt(hl),
              Tone.BAD if hl and hl >= 1e6 else Tone.WARN if hl and hl >= 1e5 else Tone.NORMAL)
        inside = re.search(r"(\d+) queries inside InnoDB, (\d+) queries in queue", sec.get("ROW OPERATIONS", ""))
        if inside:
            gauge("queries inside InnoDB / in queue", f"{inside.group(1)} / {inside.group(2)}")
        ahi = re.search(r"([\d.]+) hash searches/s, ([\d.]+) non-hash searches/s",
                        sec.get("INSERT BUFFER AND ADAPTIVE HASH INDEX", ""))
        if ahi:
            gauge("adaptive hash searches/s (hash / non-hash)", f"{ahi.group(1)} / {ahi.group(2)}")
        if sec.get("error"):
            rows.append(Row([s("SHOW ENGINE INNODB STATUS"), s(sec["error"]), s("")], tone=Tone.DIM))
    return Table(
        title="InnoDB buffer pool, redo log and row operations",
        columns=[col("Metric", 44), num_col("Value", 36), num_col("Rate", 14)],
        rows=rows,
        sortable=False,
    )


# --- I: 파일 I/O ------------------------------------------------------------------


def _lat_tone(ms: float) -> Tone:
    return Tone.BAD if ms >= 100 else Tone.WARN if ms >= 20 else Tone.NORMAL


def _files(st: "ServerState", show_all: bool) -> Table:
    rows = []
    for f in st.files:
        total = f.read_bytes + f.write_bytes
        if not show_all and st.files_ready and total == 0 and f.fsyncs == 0:
            continue
        rows.append(
            Row(
                [
                    s(f.f.short),
                    s(f.f.kind),
                    n(total, fmt_bytes(total)),
                    n(f.reads, fmt_rate(f.reads)),
                    n(f.read_bytes, fmt_bytes(f.read_bytes)),
                    n(f.read_lat_ms, fmt_ms(f.read_lat_ms)),
                    n(f.writes, fmt_rate(f.writes)),
                    n(f.write_bytes, fmt_bytes(f.write_bytes)),
                    n(f.write_lat_ms, fmt_ms(f.write_lat_ms)),
                    n(f.fsyncs, fmt_rate(f.fsyncs)),
                    n(f.avg_read_ms, fmt_ms(f.avg_read_ms)),
                    n(f.avg_write_ms, fmt_ms(f.avg_write_ms)),
                    s(f.f.path),
                ],
                tone=_lat_tone(max(f.read_lat_ms, f.write_lat_ms)),
                detail=f.f.raw,
                title=f.f.path,
            )
        )
    if _ps_off(st):
        title = PS_OFF
    elif st.files_ready:
        title = "per-file I/O (performance_schema); latency = time per read/write in this interval" + (
            "" if show_all else " (idle files hidden; i = show all)"
        )
    else:
        title = "collecting baseline… (rates appear after the second sample)"
    return Table(
        title=title,
        columns=[
            col("File", 26),
            col("Type", 16),
            num_col("Total/s", 8),
            num_col("Reads/s", 8),
            num_col("Read/s", 8),
            num_col("rLat", 8),
            num_col("Writes/s", 8),
            num_col("Write/s", 8),
            num_col("wLat", 8),
            num_col("Fsync/s", 7),
            num_col("avgRLat", 8),
            num_col("avgWLat", 8),
            col("Path", 0),
        ],
        rows=rows,
        default_sort=(2, True),
    )


# --- R: 복제 ---------------------------------------------------------------------


def _replication(st: "ServerState") -> Table:
    rows: List[Row] = []
    title = "replication"
    repl = get(st.status, ["repl"]) if st.status else None
    if isinstance(repl, ReplStatus):
        g = Gauges.from_status(st.status)
        bits = [f"role {g.role_text()}"]
        gtid = var(st.status, "gtid_mode") or var(st.status, "gtid_strict_mode")
        if gtid:
            bits.append(f"gtid_mode {gtid}")
        if var(st.status, "log_bin").upper() == "ON":
            bits.append(f"binlog {var(st.status, 'binlog_format')}")
        else:
            bits.append("binlog OFF")
        bits.append(f"server_id {var(st.status, 'server_id')}")
        if repl.error:
            bits.append(repl.error)
        title = " │ ".join(bits)
        for c in repl.channels:
            if not c.healthy:
                tone = Tone.BAD
            elif c.lag is not None and c.lag >= 10:
                tone = Tone.WARN
            else:
                tone = Tone.NORMAL
            rows.append(
                Row(
                    [
                        s("channel"),
                        s(c.name or "(default)"),
                        s(c.source),
                        s(f"IO {c.io_running} / SQL {c.sql_running}"),
                        n(-1 if c.lag is None else c.lag, "NULL" if c.lag is None else fmt_secs(c.lag)),
                        s(f"read {c.source_log}:{c.read_pos:.0f} exec {c.exec_log}:{c.exec_pos:.0f}"),
                        s(c.last_error or c.sql_state or c.io_state),
                    ],
                    tone=tone,
                    detail=c.raw,
                    title=f"replica channel {c.name or '(default)'}",
                )
            )
        for m in repl.members:
            ok = m.state == "ONLINE"
            rows.append(
                Row(
                    [
                        s("GR member"),
                        s(f"{m.host}:{m.port}" + (" *" if m.is_local else "")),
                        s(m.role),
                        s(m.state),
                        blank(),
                        s(f"version {m.version}" if m.version else ""),
                        s(""),
                    ],
                    tone=Tone.GOOD if ok and m.role == "PRIMARY" else (Tone.NORMAL if ok else Tone.BAD),
                    detail=m.raw,
                    title=f"group member {m.host}:{m.port}",
                )
            )
        if repl.binlog:
            b = repl.binlog
            gtid_set = " ".join(str(b.get("Executed_Gtid_Set") or "").split())
            rows.append(
                Row(
                    [
                        s("binlog"),
                        s(str(b.get("File", ""))),
                        s(""),
                        s(f"{repl.replicas} replicas connected"),
                        blank(),
                        s(f"pos {b.get('Position', '')}"),
                        s(gtid_set),
                    ],
                    detail=b,
                    title="binary log status",
                )
            )
        if not rows and not repl.error:
            title += " │ not a replica, no group replication, no binary log"
    return Table(
        title=title,
        columns=[
            col("Kind", 9),
            col("Name", 22),
            col("Source / Role", 22),
            col("State", 24),
            num_col("Lag", 7),
            col("Position", 40),
            col("Error / Detail", 0),
        ],
        rows=rows,
        sortable=False,
    )


# --- P: 상위 쿼리 (statement digest) -------------------------------------------------


def _digests(st: "ServerState", show_all: bool) -> Table:
    rows = []
    now = get(st.status, ["now"]) if st.status else None
    hidden_mon = 0
    for q in st.digests:
        c = q.q
        if not show_all and is_monitoring_digest(c.text):
            hidden_mon += 1
            continue
        if not show_all and st.digests_ready and q.execs == 0:
            continue
        ago = (
            max(0.0, (now - c.last_seen).total_seconds())
            if isinstance(now, _dt.datetime) and c.last_seen is not None
            else None
        )
        avg = c.wait_ps / 1e9 / c.execs if c.execs else 0.0
        lock = c.lock_ps / 1e9 / c.execs if c.execs else 0.0
        ex = c.rows_examined / c.execs if c.execs else 0.0
        sent = c.rows_sent / c.execs if c.execs else 0.0
        noidx = pct(c.no_index, c.execs)
        rows.append(
            Row(
                [
                    n(q.execs, fmt_rate(q.execs)),
                    n(q.time_ms, fmt_rate(q.time_ms)),
                    n(avg, fmt_ms(avg)),
                    n(lock, fmt_ms(lock)),
                    n(ex, fmt_num(ex)),
                    n(sent, fmt_num(sent)),
                    n(c.execs, fmt_num(c.execs)),
                    n(c.wait_ps, fmt_secs(c.wait_ps / 1e12)),
                    n(c.errors, fmt_num(c.errors) if c.errors else ""),
                    n(noidx, fmt_pct(noidx) if c.no_index else ""),
                    n(c.tmp_disk, fmt_num(c.tmp_disk) if c.tmp_disk else ""),
                    Cell("" if ago is None else fmt_secs(ago), 0.0 if ago is None else -ago),
                    s(c.db),
                    s(c.text),
                ],
                tone=Tone.WARN if q.time_ms >= 500 else Tone.NORMAL,
                detail=c.raw,
                title=f"digest {c.digest[:16]}",
            )
        )
    extra = f"; {hidden_mon} monitoring/system digests hidden, i = show all" if hidden_mon else ""
    sort: Sort = (1, True) if st.digests_ready else (7, True)
    if _ps_off(st):
        title = PS_OFF
    elif st.digests_ready:
        title = "top 200 statement digests by total time; rates over the last interval (min 5s)" + extra
    else:
        title = "top 200 statement digests by total time (rates appear after the second sample, ≥5s)" + extra
    return Table(
        title=title,
        columns=[
            num_col("Execs/s", 8),
            num_col("ms/s", 8),
            num_col("AvgLat", 8),
            num_col("AvgLock", 8),
            num_col("RowsExam", 9),
            num_col("RowsSent", 9),
            num_col("Execs", 8),
            num_col("Time", 7),
            num_col("Err", 5),
            num_col("NoIdx", 6),
            num_col("TmpDsk", 6),
            num_col("LastRun", 8),
            col("DB", 12),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=sort,
    )


# --- O: 스키마 -------------------------------------------------------------------


def _schema_detail(st: "ServerState", schema: str) -> str:
    tables = [t for t in st.tables if str(t.get("table_schema")) == schema]
    tables.sort(key=lambda t: -(num(t, ["data_length"]) + num(t, ["index_length"])))
    lines = [f"{'table':<40} {'engine':<8} {'rows':>10} {'data':>9} {'index':>9} {'free':>9}"]
    for t in tables[:200]:
        lines.append(
            f"{str(t.get('table_name')):<40} {str(t.get('engine') or ''):<8} "
            f"{fmt_num(num(t, ['table_rows'])):>10} {fmt_bytes(num(t, ['data_length'])):>9} "
            f"{fmt_bytes(num(t, ['index_length'])):>9} {fmt_bytes(num(t, ['data_free'])):>9}"
        )
    if len(tables) > 200:
        lines.append(f"… {len(tables) - 200} more")
    return "\n".join(lines)


def _schemas(st: "ServerState", show_all: bool) -> Table:
    rows = []
    hidden = 0
    for sc in st.schemas:
        if not show_all and sc.name in SYSTEM_SCHEMAS:
            hidden += 1
            continue
        rows.append(
            Row(
                [
                    s(sc.name),
                    n(sc.tables, fmt_num(sc.tables)),
                    n(sc.rows, fmt_num(sc.rows)),
                    n(sc.data, fmt_bytes(sc.data)),
                    n(sc.index, fmt_bytes(sc.index)),
                    n(sc.total, fmt_bytes(sc.total)),
                    n(sc.free, fmt_bytes(sc.free)),
                    s(sc.engines),
                    s(f"{sc.largest} ({fmt_bytes(sc.largest_size)})" if sc.largest else ""),
                ],
                tone=Tone.WARN if "MyISAM" in sc.engines and sc.name not in SYSTEM_SCHEMAS else Tone.NORMAL,
                detail=_schema_detail(st, sc.name),
                title=f"schema {sc.name} (largest tables first)",
            )
        )
    total = sum(sc.total for sc in st.schemas)
    return Table(
        title=(f"{len(st.schemas)} schemas, {fmt_bytes(total)} data + index (row counts are estimates; "
               f"cached 30s; Enter = tables){f'; {hidden} system schemas hidden, i = show' if hidden else ''}"),
        columns=[
            col("Schema", 24),
            num_col("Tables", 7),
            num_col("Rows", 9),
            num_col("Data", 9),
            num_col("Index", 9),
            num_col("Total", 9),
            num_col("Free", 9),
            col("Engines", 18),
            col("Largest table", 0),
        ],
        rows=rows,
        default_sort=(5, True),
    )


# --- U: 사용자 -------------------------------------------------------------------


def _users(st: "ServerState", show_all: bool) -> Table:
    sessions = st.sessions if show_all else [o for o in st.sessions if o.user not in ("system user", "event_scheduler")]
    groups = user_summary(sessions, by_host=True)
    rows = []
    for u in groups:
        rows.append(
            Row(
                [
                    s(u.user),
                    s(u.host),
                    n(u.conns, str(u.conns)),
                    n(u.active, str(u.active)),
                    n(u.sleeping, str(u.sleeping)),
                    n(u.max_secs, fmt_secs(u.max_secs) if u.active else ""),
                    s(u.dbs),
                ],
                tone=Tone.WARN if u.max_secs >= 10 else Tone.NORMAL,
                detail="\n".join(
                    f"{o.id:>8}  {o.command:<10} {fmt_secs(o.secs):>7}  {o.db:<16} {o.info}" for o in u.sessions
                ),
                title=f"{u.user}@{u.host} threads",
            )
        )
    return Table(
        title=(f"{len(sessions)} connections from {len(groups)} user@host pairs"
               f"{'' if show_all else ' (system threads hidden; i = show)'}"),
        columns=[
            col("User", 20),
            col("Client host", 24),
            num_col("Conns", 6),
            num_col("Active", 6),
            num_col("Sleep", 6),
            num_col("MaxTime", 8),
            col("Databases", 0),
        ],
        rows=rows,
        default_sort=(2, True),
    )


def to_tsv(t: Table, with_header: bool) -> str:
    """batch 모드용 탭 구분 출력."""
    out = []
    if with_header:
        out.append("\t".join(c.title for c in t.columns) + "\n")
    for r in t.rows:
        out.append(
            "\t".join(c.text.replace("\t", " ").replace("\n", " ") for c in r.cells) + "\n"
        )
    return "".join(out)

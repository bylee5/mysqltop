"""데이터 모델: 화면 모드, 그리고 조회 결과(행 dict)를 타입이 있는 구조로 다룬다."""

from __future__ import annotations

import datetime as _dt
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .util import num, one_line, opt_num, string, truncate


class Mode(Enum):
    """화면 모드. innotop과 똑같이 대문자 키로 선택한다."""

    QUERIES = "Q"  # 프로세스 목록 — innotop "Query List"
    TRANSACTIONS = "T"  # InnoDB 트랜잭션 (idle in transaction 포함) — "InnoDB Txns"
    LOCKS = "L"  # 락 대기 체인 (InnoDB 행 락 + 메타데이터 락) — "Locks"
    DEADLOCK = "D"  # 마지막 교착 상태 (SHOW ENGINE INNODB STATUS) — "InnoDB Deadlocks"
    COMMANDS = "C"  # Com_* 초당 실행 수 — "Command Summary"
    WAITS = "W"  # performance_schema 대기 이벤트별 초당 대기 시간
    STATUS = "S"  # 갱신마다 주요 지표를 한 줄씩 — "Variables & Status"
    BUFFERS = "B"  # InnoDB 버퍼 풀 / 로그 / 행 작업 — "InnoDB Buffers"
    IO = "I"  # 파일별 I/O (performance_schema.file_summary_by_instance) — "InnoDB I/O"
    REPLICATION = "R"  # 복제 채널 · Group Replication — "Replication Status"(innotop M)
    DIGESTS = "P"  # 상위 쿼리 (events_statements_summary_by_digest)
    SCHEMAS = "O"  # 스키마별 테이블 수와 데이터/인덱스 크기
    USERS = "U"  # 사용자별 연결 요약 — "User Statistics"
    OVERVIEW = "A"  # 모든 서버를 한 줄씩 요약

    @property
    def key(self) -> str:
        return self.value

    @property
    def title(self) -> str:
        return _TITLES[self]

    @property
    def uses_sessions(self) -> bool:
        """세션 목록을 데이터 소스로 쓰는 모드 (모드를 바꾸면 목록을 비운다)."""
        return self in (Mode.QUERIES, Mode.LOCKS, Mode.USERS)

    @classmethod
    def from_key(cls, c: str) -> Optional["Mode"]:
        if len(c) != 1:
            return None
        c = c.upper()
        for m in cls:
            if m.value == c:
                return m
        return None


_TITLES = {
    Mode.QUERIES: "Query List",
    Mode.TRANSACTIONS: "InnoDB Transactions",
    Mode.LOCKS: "Lock Waits",
    Mode.DEADLOCK: "Latest Deadlock",
    Mode.COMMANDS: "Command Summary",
    Mode.WAITS: "Wait Events",
    Mode.STATUS: "Status Over Time",
    Mode.BUFFERS: "InnoDB Buffers",
    Mode.IO: "File I/O",
    Mode.REPLICATION: "Replication",
    Mode.DIGESTS: "Top Queries (digest)",
    Mode.SCHEMAS: "Schemas",
    Mode.USERS: "Users",
    Mode.OVERVIEW: "All Servers",
}


def _dt_or_none(v: Any) -> Optional[_dt.datetime]:
    return v if isinstance(v, _dt.datetime) else None


def secs_between(later: Optional[_dt.datetime], earlier: Optional[_dt.datetime]) -> float:
    if later is None or earlier is None:
        return 0.0
    return max(0.0, (later - earlier).total_seconds())


def lower_keys(d: Mapping) -> Dict[str, Any]:
    """information_schema 컬럼 이름은 버전마다 대소문자가 다르다 → 소문자로 통일."""
    return {str(k).lower(): v for k, v in d.items()}


def client_host(host: str) -> str:
    """"10.0.0.5:51234" → "10.0.0.5" (processlist의 Host에서 포트를 뗀다)."""
    if host.startswith("["):
        return host.split("]")[0] + "]"
    if host.count(":") == 1:
        return host.split(":")[0]
    return host


# --- 세션 (Q, L, U 모드) -----------------------------------------------------------

# 사용자 작업이 아닌 스레드. innotop이 기본으로 숨기는 것과 같다.
BACKGROUND_COMMANDS = frozenset(
    {"Sleep", "Daemon", "Binlog Dump", "Binlog Dump GTID", "Connect", "Killed", "Register Slave"}
)
BACKGROUND_USERS = frozenset({"system user", "event_scheduler", "system_user"})


@dataclass
class Session:
    """processlist의 스레드 하나 (+ 있으면 InnoDB 트랜잭션, 락 대기 정보)."""

    id: int = 0
    user: str = ""
    host: str = ""
    db: str = ""
    command: str = ""
    secs: float = 0.0
    state: str = ""
    info: str = ""  # 현재 문장 (한 줄)
    trx_secs: Optional[float] = None  # 열린 InnoDB 트랜잭션의 경과 시간
    trx_state: str = ""
    rows_locked: float = 0.0
    rows_modified: float = 0.0
    # 락 대기 (L 모드)
    blocked_by: int = 0
    wait_secs: float = 0.0
    lock_kind: str = ""  # "row" | "MDL"
    lock_mode: str = ""
    lock_object: str = ""  # db.table (index)
    lock_data: str = ""
    blockers: Tuple[int, ...] = ()
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "Session":
        d = lower_keys(row)
        # MariaDB의 TIME_MS가 있으면 소수점까지 쓴다.
        ms = opt_num(d, ["time_ms"])
        secs = ms / 1000.0 if ms is not None else num(d, ["time"])
        return cls(
            id=int(num(d, ["id"])),
            user=string(d, ["user"]),
            host=string(d, ["host"]),
            db=string(d, ["db"]),
            command=string(d, ["command"]),
            secs=max(0.0, secs),
            state=string(d, ["state"]),
            info=truncate(one_line(string(d, ["info"])), 2000),
            raw=dict(row),
        )

    @property
    def active(self) -> bool:
        return self.command not in BACKGROUND_COMMANDS

    def is_background(self) -> bool:
        """사용자 작업이 아닌 스레드 (Sleep, 복제/시스템 스레드 등). 기본으로 숨긴다."""
        if self.user in BACKGROUND_USERS:
            return True
        return not self.active


@dataclass
class LockWait:
    """대기 중인 스레드 → 막고 있는 스레드 한 쌍."""

    waiting: int
    blocking: int
    kind: str = "row"  # "row" | "MDL"
    mode: str = ""
    obj: str = ""
    data: str = ""
    wait_secs: float = 0.0
    blocker_waiting: bool = False  # 막는 쪽도 다른 락을 기다리는 중 (락을 가진 쪽이 아니라 대기열 앞사람)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping, kind: str = "row") -> "LockWait":
        d = lower_keys(row)
        schema = string(d, ["object_schema"])
        table = string(d, ["object_name"])
        # 5.7의 innodb_locks.lock_table은 "`db`.`t`" 형태
        if not schema and "." in table:
            schema, _, table = table.partition(".")
        table = table.replace("`", "")
        schema = schema.replace("`", "")
        obj = f"{schema}.{table}" if schema else table
        idx = string(d, ["index_name"])
        if idx:
            obj += f" ({idx})"
        return cls(
            waiting=int(num(d, ["waiting_thread"])),
            blocking=int(num(d, ["blocking_thread"])),
            kind=kind,
            mode=string(d, ["lock_mode"]),
            obj=obj,
            data=string(d, ["lock_data"]),
            wait_secs=num(d, ["wait_secs"]),
            blocker_waiting=string(d, ["blocking_state"]) == "LOCK WAIT",
            raw=dict(row),
        )


def attach_waits(sessions: List[Session], waits: Iterable[LockWait]) -> List[Session]:
    """락 대기 정보를 세션에 붙인다. 막는 스레드가 여럿이면(InnoDB는 같은 행을 먼저 기다리는
    스레드도 '막는 쪽'으로 보고한다) 락을 실제로 가진 스레드, 그중 가장 오래 일한 스레드를
    blocked_by로 고르고 나머지는 blockers에 남긴다."""
    by_id = {s.id: s for s in sessions}
    per_waiter: Dict[int, List[LockWait]] = {}
    for w in waits:
        if w.waiting and w.blocking and w.waiting != w.blocking:
            per_waiter.setdefault(w.waiting, []).append(w)
    for wid, ws in per_waiter.items():
        s = by_id.get(wid)
        if s is None:
            continue

        def score(w: LockWait) -> Tuple[int, int, float]:
            b = by_id.get(w.blocking)
            waiting = w.blocker_waiting or (b is not None and b.trx_state == "LOCK WAIT")
            # 행 락을 먼저, 락을 가진 쪽을 먼저, 그다음 오래 실행/트랜잭션을 연 스레드
            return (0 if w.kind == "row" else 1, 1 if waiting else 0,
                    -(b.trx_secs or b.secs) if b else 0.0)

        ws.sort(key=score)
        first = ws[0]
        s.blocked_by = first.blocking
        s.wait_secs = max(w.wait_secs for w in ws)
        s.lock_kind = first.kind
        s.lock_mode = first.mode
        s.lock_object = first.obj
        s.lock_data = first.data
        s.blockers = tuple(dict.fromkeys(w.blocking for w in ws))
    return sessions


@dataclass
class Blocking:
    """블로킹 체인에서 세션 하나의 위치."""

    session: Session
    depth: int = 0  # 0 = 체인의 머리(다른 세션을 막고 있지만 자신은 막히지 않음)
    head: int = 0
    blocking: int = 0  # 이 세션 뒤에 (직간접으로) 막혀 있는 세션 수


def blocking_chains(sessions: List[Session]) -> List[Blocking]:
    """세션 목록을 블로킹 트리 순서(머리 → 막힌 세션들, 깊이 우선)로 정렬한다.
    순환(교착 상태가 아직 해소되지 않은 순간 등)이 있어도 끝난다."""
    by_id = {s.id: s for s in sessions}
    children: Dict[int, List[int]] = {}
    for s in sessions:
        if s.blocked_by and s.blocked_by != s.id:
            children.setdefault(s.blocked_by, []).append(s.id)

    def count(sid: int, seen: set) -> int:
        total = 0
        for c in children.get(sid, []):
            if c not in seen:
                seen.add(c)
                total += 1 + count(c, seen)
        return total

    heads = [
        s.id
        for s in sessions
        if (not s.blocked_by or s.blocked_by not in by_id or s.blocked_by == s.id) and s.id in children
    ]
    out: List[Blocking] = []
    placed: set = set()

    def walk(sid: int, depth: int, head: int) -> None:
        if sid in placed or sid not in by_id:
            return
        placed.add(sid)
        out.append(Blocking(by_id[sid], depth, head, count(sid, {sid})))
        kids = [c for c in children.get(sid, []) if c in by_id]
        for c in sorted(kids, key=lambda x: (-count(x, {x}), -by_id[x].wait_secs, x)):
            walk(c, depth + 1, head)

    for h in sorted(heads, key=lambda x: -count(x, {x})):
        walk(h, 0, h)
    for s in sessions:
        if s.id not in placed:
            walk(s.id, 0 if not s.blocked_by else 1, s.blocked_by or s.id)
    return out


# --- 메타데이터 락 호환성 (mdl.cc의 행렬) -------------------------------------------

_MDL_TYPES = ["S", "SH", "SR", "SW", "SWLP", "SU", "SRO", "SNW", "SNRW", "X"]
_MDL_NAMES = {
    "SHARED": "S",
    "SHARED_HIGH_PRIO": "SH",
    "SHARED_READ": "SR",
    "SHARED_WRITE": "SW",
    "SHARED_WRITE_LOW_PRIO": "SWLP",
    "SHARED_UPGRADABLE": "SU",
    "SHARED_READ_ONLY": "SRO",
    "SHARED_NO_WRITE": "SNW",
    "SHARED_NO_READ_WRITE": "SNRW",
    "EXCLUSIVE": "X",
    "INTENTION_EXCLUSIVE": "IX",
}
# 요청(행) × 이미 부여된 락(열): "+" = 함께 가질 수 있음
_MDL_GRANTED = {
    "S":    "+++++++++-",
    "SH":   "+++++++++-",
    "SR":   "++++++++--",
    "SW":   "++++++----",
    "SWLP": "++++++----",
    "SU":   "+++++-+---",
    "SRO":  "+++--+++--",
    "SNW":  "+++---+---",
    "SNRW": "++--------",
    "X":    "----------",
}
# 요청(행) × 먼저 기다리는 락(열): "-" = 먼저 기다리는 쪽이 끝나야 부여됨
_MDL_PENDING = {
    "S":    "+++++++++-",
    "SH":   "++++++++++",
    "SR":   "++++++++--",
    "SW":   "+++++++---",
    "SWLP": "++++++----",
    "SU":   "+++++++++-",
    "SRO":  "+++-+++---",
    "SNW":  "+++++++++-",
    "SNRW": "+++++++++-",
    "X":    "++++++++++",
}


def _mdl_ok(table: Dict[str, str], req: str, other: str) -> bool:
    r, o = _MDL_NAMES.get(req, req), _MDL_NAMES.get(other, other)
    # IX는 스키마·전역 범위 락에만 쓰인다 (테이블 락만 보므로 호환으로 본다).
    if r not in table or o not in _MDL_TYPES:
        return True
    return table[r][_MDL_TYPES.index(o)] == "+"


def mdl_waits(rows: List[Mapping]) -> List[LockWait]:
    """metadata_locks 행(같은 테이블에 대기 중인 락이 있는 것만) → 대기 쌍.
    대기 중인 요청은 호환되지 않는 부여된 락, 그리고 우선순위가 앞선(호환되지 않는)
    다른 대기 요청에 막힌다. 예: 오래 열린 SELECT 트랜잭션 ← ALTER TABLE(X 대기)
    ← 새로 들어온 SELECT들(SR 대기)."""
    locks = [lower_keys(r) for r in rows]
    by_obj: Dict[Tuple[str, str], List[dict]] = {}
    for l in locks:
        by_obj.setdefault((string(l, ["object_schema"]), string(l, ["object_name"])), []).append(l)
    out: List[LockWait] = []
    for (schema, name), ls in by_obj.items():
        for w in ls:
            if string(w, ["lock_status"]) != "PENDING":
                continue
            wid = int(num(w, ["processlist_id"]))
            wtype = string(w, ["lock_type"])
            for o in ls:
                oid = int(num(o, ["processlist_id"]))
                if oid == wid or not oid:
                    continue
                otype = string(o, ["lock_type"])
                if string(o, ["lock_status"]) == "GRANTED":
                    blocks = not _mdl_ok(_MDL_GRANTED, wtype, otype)
                elif string(o, ["lock_status"]) == "PENDING":
                    blocks = not _mdl_ok(_MDL_PENDING, wtype, otype)
                else:
                    blocks = False
                if blocks:
                    out.append(
                        LockWait(
                            waiting=wid,
                            blocking=oid,
                            kind="MDL",
                            mode=wtype,
                            obj=f"{schema}.{name}" if schema else name,
                            data=f"held: {otype} ({string(o, ['lock_status']).lower()})",
                            wait_secs=num(w, ["wait_secs"]),
                            raw=dict(w),
                        )
                    )
    return out


# --- InnoDB 트랜잭션 (T 모드) --------------------------------------------------------


@dataclass
class Txn:
    trx_id: str = ""
    thread: int = 0
    state: str = ""  # RUNNING / LOCK WAIT / ROLLING BACK / COMMITTING
    idle: bool = False  # 세션이 Sleep 중인데 트랜잭션은 열려 있음
    open_secs: float = 0.0
    idle_secs: float = 0.0
    wait_secs: float = 0.0
    rows_locked: float = 0.0
    rows_modified: float = 0.0
    tables_locked: float = 0.0
    lock_structs: float = 0.0
    lock_memory: float = 0.0
    isolation: str = ""
    user: str = ""
    host: str = ""
    db: str = ""
    text: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "Txn":
        d = lower_keys(row)
        now = _dt_or_none(d.get("now"))
        command = string(d, ["command"])
        idle = command == "Sleep"
        state = string(d, ["trx_state"])
        q = string(d, ["trx_query"]) or string(d, ["info"])
        return cls(
            trx_id=string(d, ["trx_id"]),
            thread=int(num(d, ["trx_mysql_thread_id"])),
            state=state,
            idle=idle,
            open_secs=secs_between(now, _dt_or_none(d.get("trx_started"))),
            idle_secs=num(d, ["time"]) if idle else 0.0,
            wait_secs=secs_between(now, _dt_or_none(d.get("trx_wait_started"))) if state == "LOCK WAIT" else 0.0,
            rows_locked=num(d, ["trx_rows_locked"]),
            rows_modified=num(d, ["trx_rows_modified"]),
            tables_locked=num(d, ["trx_tables_locked"]),
            lock_structs=num(d, ["trx_lock_structs"]),
            lock_memory=num(d, ["trx_lock_memory_bytes"]),
            isolation=string(d, ["trx_isolation_level"]).lower(),
            user=string(d, ["user"]),
            host=string(d, ["host"]),
            db=string(d, ["db"]),
            text=truncate(one_line(q), 2000),
            raw=dict(row),
        )


# --- 교착 상태 (D 모드) -------------------------------------------------------------


@dataclass
class DeadlockTxn:
    no: int = 0
    trx_id: str = ""
    thread: int = 0
    user: str = ""
    host: str = ""
    active_secs: float = 0.0
    state: str = ""
    tables: str = ""  # 이 트랜잭션이 가졌거나 기다린 락의 테이블
    rows_locked: str = ""
    undo: str = ""
    holds: str = ""  # 가진 락 요약
    waits: str = ""  # 기다린 락 요약
    victim: bool = False
    query: str = ""
    text: str = ""  # 이 트랜잭션 부분 원문


@dataclass
class Deadlock:
    when: str = ""
    txns: List[DeadlockTxn] = field(default_factory=list)
    victim_no: int = 0
    text: str = ""  # LATEST DETECTED DEADLOCK 원문
    error: Optional[str] = None


_SECTION = re.compile(r"^-{3,}\n([A-Z /]+)\n-{3,}$", re.M)


def innodb_sections(status_text: str) -> Dict[str, str]:
    """SHOW ENGINE INNODB STATUS 출력 → {섹션 이름: 본문}."""
    out: Dict[str, str] = {}
    matches = list(_SECTION.finditer(status_text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(status_text)
        out[m.group(1).strip()] = status_text[m.end():end].strip("\n")
    return out


_LOCK_LINE = re.compile(
    r"RECORD LOCKS space id \d+ page no \d+ n bits \d+ index (?P<idx>\S+) of table (?P<tbl>\S+)"
    r" trx id (?P<trx>\S+) (?P<mode>[^\n]+)"
    r"|TABLE LOCK table (?P<ttbl>\S+) trx id (?P<ttrx>\S+) lock mode (?P<tmode>[^\n]+)"
)


def _locks(block: str) -> List[Tuple[str, str, str]]:
    """락 설명 블록 → [(trx id, 요약, 테이블)]."""
    out = []
    for m in _LOCK_LINE.finditer(block):
        if m.group("idx"):
            tbl = m.group("tbl").replace("`", "")
            mode = m.group("mode").replace(" waiting", "").strip()
            out.append((m.group("trx"), f"{mode} on {m.group('idx')} of {tbl}", tbl))
        else:
            tbl = m.group("ttbl").replace("`", "")
            mode = m.group("tmode").replace(" waiting", "").strip()
            out.append((m.group("ttrx"), f"table lock {mode} on {tbl}", tbl))
    return out


def _add(cur: str, item: str) -> str:
    items = [x for x in cur.split("; ") if x]
    if item not in items:
        items.append(item)
    return "; ".join(items)


_THREAD = re.compile(r"(?:MySQL|MariaDB) thread id (\d+), OS thread handle \S+, query id \d+ ?([^\n]*)")


def parse_deadlock(status_text: str) -> Deadlock:
    """SHOW ENGINE INNODB STATUS의 LATEST DETECTED DEADLOCK 섹션을 해석한다.
    MySQL 8.0("(1) HOLDS THE LOCK(S)"), 5.7, MariaDB("CONFLICTING WITH") 형식을 모두 읽는다:
    락 줄의 trx id로 어느 트랜잭션의 락인지 정한다."""
    sec = innodb_sections(status_text).get("LATEST DETECTED DEADLOCK")
    if not sec:
        return Deadlock(error="no deadlock detected since the server started")
    lines = sec.split("\n")
    # 첫 줄: "2024-05-01 12:00:00 0x7f…" (뒤는 스레드 핸들)
    first = lines[0].strip() if lines else ""
    m = re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", first)
    dl = Deadlock(when=m.group(0) if m else first, text=sec)
    parts = re.split(r"^\*\*\* (.*)$", sec, flags=re.M)
    cur: Optional[DeadlockTxn] = None
    lock_sections: List[Tuple[str, str]] = []  # (머리말, 본문)
    for i in range(1, len(parts), 2):
        head, body = parts[i].strip(), parts[i + 1] if i + 1 < len(parts) else ""
        m = re.match(r"\((\d+)\) TRANSACTION:?", head)
        if m:
            cur = DeadlockTxn(no=int(m.group(1)))
            dl.txns.append(cur)
            cur.text = body.strip("\n")
            tm = re.search(r"TRANSACTION (\S+), ACTIVE (\d+) sec(?:\s+([^\n]*))?", body)
            if tm:
                cur.trx_id = tm.group(1).rstrip(",")
                cur.active_secs = float(tm.group(2))
                cur.state = (tm.group(3) or "").strip()
            rl = re.search(r"(\d+) lock struct\(s\), heap size \d+, (\d+) row lock\(s\)(?:, undo log entries (\d+))?", body)
            if rl:
                cur.rows_locked = rl.group(2)
                cur.undo = rl.group(3) or ""
            th = _THREAD.search(body)
            if th:
                cur.thread = int(th.group(1))
                rest = th.group(2).split()
                cur.host = rest[0] if rest else ""
                cur.user = rest[1] if len(rest) > 1 else ""
                # 스레드 정보 줄 다음이 문장이다.
                cur.query = one_line(body[th.end():])
            continue
        m = re.match(r"WE ROLL BACK TRANSACTION \((\d+)\)", head)
        if m:
            dl.victim_no = int(m.group(1))
            continue
        lock_sections.append((head, body))
    by_trx = {t.trx_id: t for t in dl.txns}
    for head, body in lock_sections:
        waiting = "WAITING FOR THIS LOCK" in head
        for trx, summary, tbl in _locks(body):
            t = by_trx.get(trx)
            if t is None:
                continue
            if waiting:
                t.waits = _add(t.waits, summary)
            else:  # HOLDS THE LOCK(S) / CONFLICTING WITH
                t.holds = _add(t.holds, summary)
            t.tables = _add(t.tables, tbl)
    for t in dl.txns:
        t.victim = t.no == dl.victim_no
    return dl


# --- 대기 이벤트 (W 모드) -----------------------------------------------------------


@dataclass
class EventRaw:
    """performance_schema의 이벤트 하나 누적값 (대기 이벤트)."""

    name: str = ""
    count: float = 0.0
    wait_ps: float = 0.0  # picoseconds
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "EventRaw":
        d = lower_keys(row)
        return cls(
            name=string(d, ["event_name"]),
            count=num(d, ["count_star"]),
            wait_ps=num(d, ["sum_timer_wait"]),
            raw=dict(row),
        )


@dataclass
class EventRate:
    e: EventRaw
    count: float = 0.0  # 초당 횟수
    wait_ms: float = 0.0  # 초당 대기 시간(ms)


def event_rates(cur: Dict[str, EventRaw], prev: Dict[str, EventRaw], dt: float) -> List[EventRate]:
    dt = max(dt, 1e-3)
    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        out.append(
            EventRate(
                e=c,
                count=max(0.0, c.count - p.count) / dt,
                wait_ms=max(0.0, c.wait_ps - p.wait_ps) / 1e9 / dt,
            )
        )
    out.sort(key=lambda r: (-r.wait_ms, -r.e.wait_ps))
    return out


def wait_category(name: str) -> str:
    """"wait/io/file/innodb/innodb_data_file" → "io/file"."""
    parts = name.split("/")
    if len(parts) >= 3 and parts[0] == "wait":
        if parts[1] in ("io", "synch", "lock"):
            return f"{parts[1]}/{parts[2]}"
        return parts[1]
    return parts[0] if parts else ""


# --- 파일 I/O (I 모드) ------------------------------------------------------------


@dataclass
class FileRaw:
    """performance_schema.file_summary_by_instance의 파일 하나 누적값."""

    path: str = ""
    event: str = ""
    reads: float = 0.0
    read_bytes: float = 0.0
    read_ps: float = 0.0
    writes: float = 0.0
    write_bytes: float = 0.0
    write_ps: float = 0.0
    misc: float = 0.0  # fsync 등
    misc_ps: float = 0.0
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "FileRaw":
        d = lower_keys(row)
        return cls(
            path=string(d, ["file_name"]),
            event=string(d, ["event_name"]),
            reads=num(d, ["count_read"]),
            read_bytes=num(d, ["sum_number_of_bytes_read"]),
            read_ps=num(d, ["sum_timer_read"]),
            writes=num(d, ["count_write"]),
            write_bytes=num(d, ["sum_number_of_bytes_write"]),
            write_ps=num(d, ["sum_timer_write"]),
            misc=num(d, ["count_misc"]),
            misc_ps=num(d, ["sum_timer_misc"]),
            raw=dict(row),
        )

    @property
    def kind(self) -> str:
        """이벤트 이름의 마지막 부분: innodb_data_file, innodb_log_file, binlog, relaylog…"""
        return self.event.rsplit("/", 1)[-1]

    @property
    def short(self) -> str:
        """경로의 마지막 두 부분 (schema/table.ibd)."""
        p = self.path.replace("\\", "/").rstrip("/")
        parts = p.split("/")
        return "/".join(parts[-2:]) if len(parts) >= 2 else p


@dataclass
class FileRate:
    f: FileRaw
    reads: float = 0.0
    read_bytes: float = 0.0
    read_lat_ms: float = 0.0
    writes: float = 0.0
    write_bytes: float = 0.0
    write_lat_ms: float = 0.0
    fsyncs: float = 0.0
    avg_read_ms: float = 0.0
    avg_write_ms: float = 0.0


def file_rates(cur: Dict[str, FileRaw], prev: Dict[str, FileRaw], dt: float) -> List[FileRate]:
    dt = max(dt, 1e-3)
    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        dr = max(0.0, c.reads - p.reads)
        dw = max(0.0, c.writes - p.writes)
        out.append(
            FileRate(
                f=c,
                reads=dr / dt,
                read_bytes=max(0.0, c.read_bytes - p.read_bytes) / dt,
                read_lat_ms=max(0.0, c.read_ps - p.read_ps) / 1e9 / dr if dr else 0.0,
                writes=dw / dt,
                write_bytes=max(0.0, c.write_bytes - p.write_bytes) / dt,
                write_lat_ms=max(0.0, c.write_ps - p.write_ps) / 1e9 / dw if dw else 0.0,
                fsyncs=max(0.0, c.misc - p.misc) / dt,
                avg_read_ms=c.read_ps / 1e9 / c.reads if c.reads else 0.0,
                avg_write_ms=c.write_ps / 1e9 / c.writes if c.writes else 0.0,
            )
        )
    out.sort(key=lambda r: (-(r.read_bytes + r.write_bytes), r.f.path))
    return out


# --- 상위 쿼리 (P 모드) -------------------------------------------------------------


@dataclass
class DigestRaw:
    """events_statements_summary_by_digest의 (schema, digest) 하나 누적값."""

    key: str = ""
    db: str = ""
    digest: str = ""
    execs: float = 0.0
    wait_ps: float = 0.0
    lock_ps: float = 0.0
    errors: float = 0.0
    warnings: float = 0.0
    rows_sent: float = 0.0
    rows_examined: float = 0.0
    rows_affected: float = 0.0
    tmp_disk: float = 0.0
    no_index: float = 0.0
    sort_rows: float = 0.0
    last_seen: Optional[_dt.datetime] = None
    text: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "DigestRaw":
        d = lower_keys(row)
        db = string(d, ["schema_name"])
        digest = string(d, ["digest"])
        return cls(
            key=f"{db}/{digest}",
            db=db,
            digest=digest,
            execs=num(d, ["count_star"]),
            wait_ps=num(d, ["sum_timer_wait"]),
            lock_ps=num(d, ["sum_lock_time"]),
            errors=num(d, ["sum_errors"]),
            warnings=num(d, ["sum_warnings"]),
            rows_sent=num(d, ["sum_rows_sent"]),
            rows_examined=num(d, ["sum_rows_examined"]),
            rows_affected=num(d, ["sum_rows_affected"]),
            tmp_disk=num(d, ["sum_created_tmp_disk_tables"]),
            no_index=num(d, ["sum_no_index_used"]) + num(d, ["sum_no_good_index_used"]),
            sort_rows=num(d, ["sum_sort_rows"]),
            last_seen=_dt_or_none(d.get("last_seen")),
            text=truncate(one_line(string(d, ["digest_text"])), 2000),
            raw=dict(row),
        )


@dataclass
class DigestRate:
    q: DigestRaw
    execs: float = 0.0  # 초당 실행 수
    time_ms: float = 0.0  # 초당 실행 시간(ms) (1000 = 연결 하나가 쉬지 않고 실행)
    rows_examined: float = 0.0
    errors: float = 0.0


def digest_rates(cur: Dict[str, DigestRaw], prev: Dict[str, DigestRaw], dt: float) -> List[DigestRate]:
    dt = max(dt, 1e-3)

    def r(c: float, p: float) -> float:
        # TRUNCATE나 다이제스트 테이블이 가득 차 밀려나면 누적값이 줄어들 수 있다 → 0으로 본다.
        return max(0.0, c - p) / dt

    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        out.append(
            DigestRate(
                q=c,
                execs=r(c.execs, p.execs),
                time_ms=r(c.wait_ps, p.wait_ps) / 1e9,
                rows_examined=r(c.rows_examined, p.rows_examined),
                errors=r(c.errors, p.errors),
            )
        )
    out.sort(key=lambda x: (-x.time_ms, -x.q.wait_ps))
    return out


# --- 복제 (R 모드) ----------------------------------------------------------------


def _first(d: Mapping, *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


@dataclass
class Channel:
    """SHOW REPLICA STATUS(또는 SHOW SLAVE STATUS)의 채널 하나."""

    name: str = ""
    source: str = ""
    io_running: str = ""
    sql_running: str = ""
    lag: Optional[float] = None
    io_state: str = ""
    sql_state: str = ""
    source_log: str = ""
    read_pos: float = 0.0
    exec_log: str = ""
    exec_pos: float = 0.0
    relay_space: float = 0.0
    retrieved_gtid: str = ""
    executed_gtid: str = ""
    auto_position: bool = False
    last_error: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "Channel":
        d = dict(row)
        lag = _first(d, "Seconds_Behind_Source", "Seconds_Behind_Master")
        host = _first(d, "Source_Host", "Master_Host") or ""
        port = _first(d, "Source_Port", "Master_Port")
        err = ""
        for k in ("Last_IO_Error", "Last_SQL_Error", "Last_Error"):
            if d.get(k):
                err = str(d[k])
                break
        return cls(
            name=str(_first(d, "Channel_Name", "Connection_name") or ""),
            source=f"{host}:{port}" if port else str(host),
            io_running=str(_first(d, "Replica_IO_Running", "Slave_IO_Running") or ""),
            sql_running=str(_first(d, "Replica_SQL_Running", "Slave_SQL_Running") or ""),
            lag=None if lag is None or lag == "" else float(lag),
            io_state=str(_first(d, "Replica_IO_State", "Slave_IO_State") or ""),
            sql_state=str(_first(d, "Replica_SQL_Running_State", "Slave_SQL_Running_State") or ""),
            source_log=str(_first(d, "Source_Log_File", "Master_Log_File") or ""),
            read_pos=float(_first(d, "Read_Source_Log_Pos", "Read_Master_Log_Pos") or 0),
            exec_log=str(_first(d, "Relay_Source_Log_File", "Relay_Master_Log_File") or ""),
            exec_pos=float(_first(d, "Exec_Source_Log_Pos", "Exec_Master_Log_Pos") or 0),
            relay_space=float(d.get("Relay_Log_Space") or 0),
            retrieved_gtid=one_line(str(d.get("Retrieved_Gtid_Set") or "")),
            executed_gtid=one_line(str(_first(d, "Executed_Gtid_Set", "Gtid_IO_Pos") or "")),
            auto_position=str(_first(d, "Auto_Position", "Using_Gtid") or "0") not in ("0", "No", ""),
            last_error=one_line(err),
            raw=d,
        )

    @property
    def healthy(self) -> bool:
        return self.io_running == "Yes" and self.sql_running == "Yes"


@dataclass
class GrMember:
    host: str = ""
    port: int = 0
    state: str = ""
    role: str = ""
    version: str = ""
    is_local: bool = False
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping, local_uuid: str = "") -> "GrMember":
        d = lower_keys(row)
        return cls(
            host=string(d, ["member_host"]),
            port=int(num(d, ["member_port"])),
            state=string(d, ["member_state"]),
            role=string(d, ["member_role"]),
            version=string(d, ["member_version"]),
            is_local=bool(local_uuid) and string(d, ["member_id"]) == local_uuid,
            raw=dict(row),
        )


@dataclass
class ReplStatus:
    channels: List[Channel] = field(default_factory=list)
    members: List[GrMember] = field(default_factory=list)
    binlog: Optional[dict] = None  # SHOW BINARY LOG STATUS (소스일 때)
    replicas: int = 0  # 연결된 복제본 수 (Binlog Dump 스레드)
    error: Optional[str] = None

    def role(self) -> str:
        if self.members:
            local = next((m for m in self.members if m.is_local), None)
            role = (local.role if local else "") or "member"
            return f"GR {role.lower()}"
        if self.channels:
            return "replica"
        if self.replicas:
            return "source"
        return "standalone"

    def lag(self) -> Optional[float]:
        lags = [c.lag for c in self.channels if c.lag is not None]
        return max(lags) if lags else None

    def broken(self) -> bool:
        return any(not c.healthy for c in self.channels)


# --- 스키마 (O 모드) ---------------------------------------------------------------


@dataclass
class SchemaInfo:
    name: str = ""
    tables: int = 0
    rows: float = 0.0
    data: float = 0.0
    index: float = 0.0
    free: float = 0.0
    engines: str = ""
    largest: str = ""
    largest_size: float = 0.0
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping) -> "SchemaInfo":
        d = lower_keys(row)
        return cls(
            name=string(d, ["schema_name"]),
            tables=int(num(d, ["tables"])),
            rows=num(d, ["rows"]),
            data=num(d, ["data_bytes"]),
            index=num(d, ["index_bytes"]),
            free=num(d, ["free_bytes"]),
            engines=string(d, ["engines"]),
            largest=string(d, ["largest"]),
            largest_size=num(d, ["largest_bytes"]),
            raw=dict(row),
        )

    @property
    def total(self) -> float:
        return self.data + self.index


# --- 사용자 (U 모드) ---------------------------------------------------------------


@dataclass
class UserSummary:
    user: str = ""
    host: str = ""
    conns: int = 0
    active: int = 0
    sleeping: int = 0
    max_secs: float = 0.0
    dbs: str = ""
    sessions: List[Session] = field(default_factory=list)


def user_summary(sessions: List[Session], by_host: bool) -> List[UserSummary]:
    """세션을 사용자(by_host면 사용자@클라이언트 호스트)별로 묶는다."""
    groups: Dict[Tuple[str, str], UserSummary] = {}
    for s in sessions:
        host = client_host(s.host) if by_host else ""
        k = (s.user, host)
        u = groups.get(k)
        if u is None:
            u = groups[k] = UserSummary(user=s.user, host=host)
        u.conns += 1
        u.sessions.append(s)
        if s.command == "Sleep":
            u.sleeping += 1
        elif s.active:
            u.active += 1
            u.max_secs = max(u.max_secs, s.secs)
    for u in groups.values():
        u.dbs = ",".join(sorted({s.db for s in u.sessions if s.db}))
    return sorted(groups.values(), key=lambda u: (-u.conns, u.user, u.host))

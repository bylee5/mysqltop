"""MySQL / MariaDB와 통신한다. 모니터링 대상 서버마다 `Collector`가 하나씩 있으며,
`Worker`가 서버마다 수집 스레드를 돌려 스냅샷을 UI로 보낸다."""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

from .metrics import INNODB_METRICS, VARIABLES
from .model import (
    Channel,
    Deadlock,
    DigestRaw,
    EventRaw,
    FileRaw,
    GrMember,
    LockWait,
    Mode,
    ReplStatus,
    SchemaInfo,
    Session,
    Txn,
    attach_waits,
    innodb_sections,
    lower_keys,
    mdl_waits,
    parse_deadlock,
)
from .util import num, string

APP_NAME = "mysqltop"

try:  # 테스트(렌더링 등)는 PyMySQL 없이도 돌 수 있게 한다.
    import pymysql
    from pymysql.constants import CLIENT
except ImportError:  # pragma: no cover
    pymysql = None  # type: ignore[assignment]
    CLIENT = None  # type: ignore[assignment]


class CollectError(Exception):
    """수집 실패. 메시지는 이미 사람이 읽을 수 있는 형태다."""


def error_code(e: BaseException) -> Optional[int]:
    args = getattr(e, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


def short_err(e: BaseException) -> str:
    """PyMySQL 에러 (1045, "Access denied …") → "Access denied … (1045)"."""
    args = getattr(e, "args", ())
    if len(args) >= 2 and isinstance(args[0], int):
        msg = str(args[1]).strip()
        # "Can't connect to MySQL server on 'h' ([Errno 111] Connection refused)" 등은 그대로 둔다.
        return f"{msg} ({args[0]})"
    return str(e) or type(e).__name__


# 권한·구문·없는 테이블 오류: 연결은 멀쩡하다.
_SQL_ERRORS = {1044, 1054, 1064, 1109, 1142, 1143, 1146, 1193, 1227, 1356, 1370, 3167, 1295, 1235, 1305, 1095}


# --- 접속 -----------------------------------------------------------------------

SSL_MODES = ("DISABLED", "PREFERRED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY")


@dataclass
class ConnectOpts:
    host: str = "localhost"
    port: int = 3306
    socket: Optional[str] = None  # 유닉스 소켓 경로 (있으면 host/port 대신)
    user: Optional[str] = None
    password: Optional[str] = None
    database: Optional[str] = None
    ssl_mode: Optional[str] = None  # 없으면 PREFERRED
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    defaults_file: Optional[str] = None  # my.cnf ([client] 그룹에서 user/password 등)
    connect_timeout: int = 5
    read_timeout: int = 15

    def where(self) -> str:
        return self.socket or f"{self.host}:{self.port}"


def _ssl_kwargs(o: ConnectOpts) -> Dict[str, Any]:
    mode = (o.ssl_mode or "PREFERRED").upper()
    if mode == "DISABLED":
        return {"ssl_disabled": True}
    kw: Dict[str, Any] = {}
    if o.ssl_cert:
        kw["ssl_cert"] = o.ssl_cert
    if o.ssl_key:
        kw["ssl_key"] = o.ssl_key
    if mode in ("VERIFY_CA", "VERIFY_IDENTITY"):
        if o.ssl_ca:
            kw["ssl_ca"] = o.ssl_ca
        kw["ssl_verify_cert"] = True
        kw["ssl_verify_identity"] = mode == "VERIFY_IDENTITY"
        return kw
    if mode == "REQUIRED" or o.ssl_ca or o.ssl_cert:
        import ssl as _ssl

        ctx = _ssl.create_default_context(cafile=o.ssl_ca) if o.ssl_ca else _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        if o.ssl_cert:
            ctx.load_cert_chain(o.ssl_cert, o.ssl_key)
        return {"ssl": ctx}
    # PREFERRED: PyMySQL 1.1+는 ssl 인자를 주면 서버가 지원할 때만 TLS를 쓴다
    # (2.x는 기본값이 PREFERRED). caching_sha2_password의 전체 인증이 TLS 위에서 되도록
    # 검증 없는 컨텍스트를 준다.
    import ssl as _ssl

    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    major = int(str(getattr(pymysql, "__version__", "1")).split(".")[0] or 1) if pymysql else 1
    return {} if major >= 2 else {"ssl": ctx}


def connect_kwargs(o: ConnectOpts) -> Dict[str, Any]:
    kw: Dict[str, Any] = dict(
        user=o.user or None,
        password=o.password if o.password is not None else "",
        database=o.database or None,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=o.connect_timeout,
        read_timeout=o.read_timeout,
        write_timeout=o.read_timeout,
        client_flag=CLIENT.MULTI_STATEMENTS if CLIENT is not None else 0,
        program_name=APP_NAME,
    )
    if o.socket:
        kw["unix_socket"] = o.socket
    else:
        kw["host"] = o.host
        kw["port"] = int(o.port)
    if o.defaults_file:
        kw["read_default_file"] = o.defaults_file
        if o.password is None:
            kw.pop("password")  # my.cnf의 password를 쓰게 한다
    kw.update(_ssl_kwargs(o))
    return kw


def open_connection(o: ConnectOpts):
    if pymysql is None:
        raise CollectError("PyMySQL is not installed (pip install pymysql)")
    conn = pymysql.connect(**connect_kwargs(o))
    # 모니터링 연결은 메타데이터 락에 오래 묶이지 않아야 한다.
    for sql in ("SET SESSION lock_wait_timeout = 5",
                "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED"):
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
        except Exception:
            pass
    if (o.ssl_mode or "").upper() == "REQUIRED":
        with conn.cursor() as cur:
            cur.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
            row = cur.fetchone()
        if not row or not row[1]:
            conn.close()
            raise CollectError("--ssl-mode REQUIRED but the server does not support TLS")
    return conn


def rows_of(cur) -> List[Dict[str, Any]]:
    if cur.description is None:
        return []
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def result_sets(cur) -> List[List[Dict[str, Any]]]:
    """여러 문장으로 이뤄진 배치의 결과 집합 전부."""
    out = [rows_of(cur)]
    while cur.nextset():
        out.append(rows_of(cur))
    return out


# --- SQL ------------------------------------------------------------------------

MARK = "/* mysqltop */ "

STATUS_SQL = (
    MARK
    + "SELECT UNIX_TIMESTAMP(NOW(6)) AS ts, NOW() AS now, @@hostname AS host, @@port AS port, "
    "VERSION() AS version, @@version_comment AS version_comment, CONNECTION_ID() AS my_id, "
    "(SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE COMMAND LIKE 'Binlog Dump%') AS replicas; "
    "SHOW GLOBAL STATUS"
)

VARIABLES_SQL = (
    MARK + "SHOW GLOBAL VARIABLES WHERE Variable_name IN ("
    + ", ".join(f"'{v}'" for v in VARIABLES) + ")"
)

METRICS_SQL = (
    MARK + "SELECT * FROM information_schema.INNODB_METRICS WHERE NAME IN ("
    + ", ".join(f"'{m}'" for m in INNODB_METRICS) + ")"
)

PROCESSLIST_SQL = MARK + "SELECT * FROM information_schema.PROCESSLIST"
# 8.0.22+ (information_schema.PROCESSLIST를 쓸 수 없을 때)
PROCESSLIST_PS_SQL = MARK + "SELECT * FROM performance_schema.processlist"

TRX_BRIEF_SQL = (
    MARK
    + "SELECT trx_mysql_thread_id, trx_started, trx_state, trx_rows_locked, trx_rows_modified, "
    "NOW() AS now FROM information_schema.INNODB_TRX"
)

TXN_SQL = (
    MARK
    + """SELECT t.*, p.USER AS user, p.HOST AS host, p.DB AS db, p.COMMAND AS command,
       p.TIME AS time, p.INFO AS info, NOW() AS now
FROM information_schema.INNODB_TRX AS t
LEFT JOIN information_schema.PROCESSLIST AS p ON p.ID = t.trx_mysql_thread_id"""
)

# MySQL 8.0+: performance_schema.data_lock_waits
LOCK_WAITS_80_SQL = (
    MARK
    + """SELECT r.trx_mysql_thread_id AS waiting_thread, b.trx_mysql_thread_id AS blocking_thread,
       b.trx_state AS blocking_state, TIMESTAMPDIFF(SECOND, r.trx_wait_started, NOW()) AS wait_secs,
       wl.LOCK_MODE AS lock_mode, wl.LOCK_TYPE AS lock_type, wl.OBJECT_SCHEMA AS object_schema,
       wl.OBJECT_NAME AS object_name, wl.INDEX_NAME AS index_name, wl.LOCK_DATA AS lock_data
FROM performance_schema.data_lock_waits AS w
JOIN information_schema.INNODB_TRX AS r ON r.trx_id = w.REQUESTING_ENGINE_TRANSACTION_ID
JOIN information_schema.INNODB_TRX AS b ON b.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID
LEFT JOIN performance_schema.data_locks AS wl ON wl.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"""
)

# MySQL 5.7 / MariaDB: information_schema.INNODB_LOCK_WAITS
LOCK_WAITS_57_SQL = (
    MARK
    + """SELECT r.trx_mysql_thread_id AS waiting_thread, b.trx_mysql_thread_id AS blocking_thread,
       b.trx_state AS blocking_state, TIMESTAMPDIFF(SECOND, r.trx_wait_started, NOW()) AS wait_secs,
       l.lock_mode AS lock_mode, l.lock_type AS lock_type, l.lock_table AS object_name,
       l.lock_index AS index_name, l.lock_data AS lock_data
FROM information_schema.INNODB_LOCK_WAITS AS w
JOIN information_schema.INNODB_TRX AS r ON r.trx_id = w.requesting_trx_id
JOIN information_schema.INNODB_TRX AS b ON b.trx_id = w.blocking_trx_id
LEFT JOIN information_schema.INNODB_LOCKS AS l ON l.lock_id = w.requested_lock_id"""
)

# 대기 중인 메타데이터 락이 있는 테이블의 모든 락 (호환성은 model.mdl_waits에서 판단)
MDL_SQL = (
    MARK
    + """SELECT ml.OBJECT_SCHEMA AS object_schema, ml.OBJECT_NAME AS object_name,
       ml.LOCK_TYPE AS lock_type, ml.LOCK_STATUS AS lock_status, ml.LOCK_DURATION AS lock_duration,
       t.PROCESSLIST_ID AS processlist_id, t.PROCESSLIST_TIME AS wait_secs
FROM performance_schema.metadata_locks AS ml
JOIN performance_schema.threads AS t ON t.THREAD_ID = ml.OWNER_THREAD_ID
WHERE ml.OBJECT_TYPE = 'TABLE' AND t.PROCESSLIST_ID IS NOT NULL
  AND (ml.OBJECT_SCHEMA, ml.OBJECT_NAME) IN
      (SELECT OBJECT_SCHEMA, OBJECT_NAME FROM performance_schema.metadata_locks
       WHERE LOCK_STATUS = 'PENDING' AND OBJECT_TYPE = 'TABLE')"""
)

WAITS_SQL = (
    MARK
    + """SELECT EVENT_NAME, COUNT_STAR, SUM_TIMER_WAIT
FROM performance_schema.events_waits_summary_global_by_event_name
WHERE COUNT_STAR > 0 AND EVENT_NAME <> 'idle'"""
)

FILES_SQL = (
    MARK
    + """SELECT FILE_NAME, EVENT_NAME, COUNT_READ, SUM_NUMBER_OF_BYTES_READ, SUM_TIMER_READ,
       COUNT_WRITE, SUM_NUMBER_OF_BYTES_WRITE, SUM_TIMER_WRITE, COUNT_MISC, SUM_TIMER_MISC
FROM performance_schema.file_summary_by_instance
WHERE COUNT_STAR > 0"""
)

DIGESTS_SQL = (
    MARK
    + """SELECT SCHEMA_NAME, DIGEST, DIGEST_TEXT, COUNT_STAR, SUM_TIMER_WAIT, SUM_LOCK_TIME,
       SUM_ERRORS, SUM_WARNINGS, SUM_ROWS_AFFECTED, SUM_ROWS_SENT, SUM_ROWS_EXAMINED,
       SUM_CREATED_TMP_DISK_TABLES, SUM_NO_INDEX_USED, SUM_NO_GOOD_INDEX_USED, SUM_SORT_ROWS,
       FIRST_SEEN, LAST_SEEN
FROM performance_schema.events_statements_summary_by_digest
WHERE DIGEST IS NOT NULL
ORDER BY SUM_TIMER_WAIT DESC
LIMIT 200"""
)

TABLES_SQL = (
    MARK
    + """SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, DATA_FREE
FROM information_schema.TABLES
WHERE TABLE_TYPE <> 'VIEW' AND TABLE_SCHEMA NOT IN ('information_schema', 'performance_schema')"""
)

GR_SQL = MARK + "SELECT * FROM performance_schema.replication_group_members"

# 우리 자신의 모니터링 쿼리 (P 모드에서 숨긴다). 다이제스트 텍스트에는 주석이 없다.
SYSTEM_SCHEMAS = frozenset({"mysql", "sys", "performance_schema", "information_schema"})


def is_monitoring_digest(text: str) -> bool:
    t = text.lstrip().upper()
    return (
        t.startswith("SHOW ")
        or "`INFORMATION_SCHEMA`" in t
        or "`PERFORMANCE_SCHEMA`" in t
        or "INFORMATION_SCHEMA ." in t
        or "PERFORMANCE_SCHEMA ." in t
        or t.startswith("SET ")
        or t.startswith("SELECT `UNIX_TIMESTAMP`")
        or t.startswith("SELECT UNIX_TIMESTAMP")
    )


# --- 수집 ------------------------------------------------------------------------


@dataclass
class Snapshot:
    """서버 상태와 모드별 데이터. 해당 모드가 쓰지 않는(또는 캐시를 재사용한) 필드는 None."""

    mode: Mode
    status: dict
    sessions: Optional[List[Session]] = None
    txns: Optional[List[Txn]] = None
    deadlock: Optional[Deadlock] = None
    innodb: Optional[Dict[str, str]] = None  # SHOW ENGINE INNODB STATUS 섹션
    waits: Optional[Dict[str, EventRaw]] = None
    files: Optional[Dict[str, FileRaw]] = None
    digests: Optional[Dict[str, DigestRaw]] = None
    schemas: Optional[List[SchemaInfo]] = None
    tables: Optional[List[dict]] = None
    error: Optional[str] = None  # 모드 데이터만 실패했을 때 (상태는 정상)
    taken: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class KillTarget:
    id: int
    what: str = "connection"  # "connection" | "query"


DIGESTS_MIN_INTERVAL = 5.0  # 다이제스트 테이블은 크므로 최소 5초 간격으로만 조회한다
VARIABLES_CACHE_SECS = 60.0
SCHEMAS_CACHE_SECS = 30.0


class Collector:
    """서버 하나에 대한 연결과 수집. 한 번에 한 스레드만 사용한다.
    연결이 끊기면 다음 수집 때 다시 접속한다."""

    def __init__(self, opts: ConnectOpts, conn: Any = None):
        self.opts = opts
        self._conn = conn
        self._digests_at = 0.0
        self._vars: Optional[Tuple[float, Dict[str, str]]] = None
        self._schemas: Optional[Tuple[float, List[SchemaInfo], List[dict]]] = None
        # 서버 버전에 따라 고른 문장 (처음 실패하면 다른 쪽으로 바꾼다)
        self._lock_sql: Optional[str] = None
        self._repl_sql: Optional[str] = None
        self._metrics_ok = True
        self._gr_ok = True
        self._mdl_ok = True
        self._pl_sql = PROCESSLIST_SQL
        self.my_id = 0

    # --- 연결 ---

    def conn(self):
        if self._conn is None:
            try:
                self._conn = open_connection(self.opts)
            except CollectError:
                raise
            except Exception as e:
                raise CollectError(f"cannot connect: {short_err(e)}") from e
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _on_error(self, e: BaseException) -> None:
        # 권한·구문 오류가 아니면 연결 문제일 수 있으므로 다음에 새로 접속한다.
        if error_code(e) not in _SQL_ERRORS:
            self.close()

    def _query(self, sql: str, what: str, args: Any = None) -> List[Dict[str, Any]]:
        conn = self.conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                return rows_of(cur)
        except Exception as e:
            self._on_error(e)
            raise CollectError(f"{what} failed: {short_err(e)}") from e

    def _try(self, sql: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[BaseException]]:
        """실패해도 되는 조회: (행, None) 또는 (None, 예외). 연결 오류면 CollectError."""
        conn = self.conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                return rows_of(cur), None
        except Exception as e:
            if error_code(e) not in _SQL_ERRORS:
                self.close()
                raise CollectError(f"query failed: {short_err(e)}") from e
            return None, e

    # --- 상태 ---

    def server_status(self) -> dict:
        conn = self.conn()
        try:
            with conn.cursor() as cur:
                cur.execute(STATUS_SQL)
                sets = result_sets(cur)
        except Exception as e:
            self._on_error(e)
            raise CollectError(f"status query failed: {short_err(e)}") from e
        s = parse_status(sets)
        self.my_id = int(num(s, ["my_id"]))
        s["vars"] = self.variables()
        s["metrics"] = self.innodb_metrics()
        s["repl"] = self.repl_status(s["vars"])
        s["repl"].replicas = int(num(s, ["replicas"]))
        return s

    def variables(self) -> Dict[str, str]:
        now = time.monotonic()
        if self._vars and now - self._vars[0] < VARIABLES_CACHE_SECS:
            return self._vars[1]
        rows = self._query(VARIABLES_SQL, "variables query")
        out = {str(r["Variable_name"]).lower(): r["Value"] for r in rows}
        self._vars = (now, out)
        return out

    def innodb_metrics(self) -> Dict[str, float]:
        if not self._metrics_ok:
            return {}
        rows, err = self._try(METRICS_SQL)
        if rows is None:
            self._metrics_ok = False
            return {}
        out = {}
        for r in rows:
            d = lower_keys(r)
            enabled = str(d.get("status", "")).lower() == "enabled" or num(d, ["enabled"]) == 1
            if enabled:
                out[str(d["name"])] = num(d, ["count"])
        return out

    def repl_status(self, variables: Dict[str, str], binlog: bool = False) -> ReplStatus:
        rs = ReplStatus()
        mariadb = "mariadb" in str(variables.get("version", "")).lower()
        candidates = (
            [self._repl_sql] if self._repl_sql
            else (["SHOW ALL SLAVES STATUS", "SHOW SLAVE STATUS"] if mariadb
                  else ["SHOW REPLICA STATUS", "SHOW SLAVE STATUS"])
        )
        last_err: Optional[BaseException] = None
        for sql in candidates:
            rows, err = self._try(MARK + sql)
            if rows is not None:
                self._repl_sql = sql
                rs.channels = [Channel.from_row(r) for r in rows]
                last_err = None
                break
            last_err = err
            if error_code(err) in (1227, 1142):  # 권한 없음: 다른 문장도 마찬가지
                break
        if last_err is not None:
            rs.error = f"replica status: {short_err(last_err)}"
        if self._gr_ok:
            rows, err = self._try(GR_SQL)
            if rows is None:
                self._gr_ok = False
            else:
                uuid = str(variables.get("server_uuid", ""))
                members = [GrMember.from_row(r, uuid) for r in rows]
                # 플러그인만 설치돼 있고 그룹에 들어가지 않은 상태 (OFFLINE 한 줄) 는 무시한다.
                if any(m.state not in ("OFFLINE", "") for m in members):
                    rs.members = members
        if binlog:
            for sql in ("SHOW BINARY LOG STATUS", "SHOW MASTER STATUS"):
                rows, err = self._try(MARK + sql)
                if rows is not None:
                    rs.binlog = rows[0] if rows else None
                    break
        return rs

    # --- 모드별 수집 ---

    def collect(self, mode: Mode, show_idle: bool = False) -> Snapshot:
        status = self.server_status()
        snap = Snapshot(mode=mode, status=status)
        try:
            self._collect_mode(snap, mode, show_idle)
        except CollectError as e:
            if self._conn is None:  # 연결이 끊겼다: 서버 오류로 보고한다
                raise
            snap.error = str(e)
        snap.taken = time.monotonic()
        return snap

    def _collect_mode(self, snap: Snapshot, mode: Mode, show_idle: bool) -> None:
        if mode in (Mode.QUERIES, Mode.USERS):
            snap.sessions = self.sessions()
        elif mode is Mode.LOCKS:
            snap.sessions = self.lock_sessions()
        elif mode is Mode.TRANSACTIONS:
            snap.txns = [t for t in map(Txn.from_row, self._query(TXN_SQL, "transactions query"))
                         if t.thread != self.my_id]
        elif mode is Mode.DEADLOCK:
            text = self.innodb_status()
            snap.deadlock = parse_deadlock(text)
        elif mode is Mode.BUFFERS:
            try:
                snap.innodb = innodb_sections(self.innodb_status())
            except CollectError as e:
                snap.innodb = {"error": str(e)}
        elif mode is Mode.WAITS:
            snap.waits = {e.name: e for e in map(EventRaw.from_row, self._query(WAITS_SQL, "wait events query"))}
        elif mode is Mode.IO:
            snap.files = {f.path: f for f in map(FileRaw.from_row, self._query(FILES_SQL, "file I/O query"))}
        elif mode is Mode.REPLICATION:
            snap.status["repl"] = self.repl_status(snap.status.get("vars", {}), binlog=True)
            snap.status["repl"].replicas = int(num(snap.status, ["replicas"]))
        elif mode is Mode.DIGESTS:
            if time.monotonic() - self._digests_at >= DIGESTS_MIN_INTERVAL:
                rows = self._query(DIGESTS_SQL, "statement digest query")
                snap.digests = {q.key: q for q in map(DigestRaw.from_row, rows)}
                self._digests_at = time.monotonic()
        elif mode is Mode.SCHEMAS:
            snap.schemas, snap.tables = self.schemas()

    def processlist(self) -> List[Dict[str, Any]]:
        rows, err = self._try(self._pl_sql)
        if rows is None and self._pl_sql == PROCESSLIST_SQL:
            self._pl_sql = PROCESSLIST_PS_SQL
            rows, err = self._try(self._pl_sql)
        if rows is None:
            raise CollectError(f"processlist query failed: {short_err(err)}")
        return rows

    def sessions(self) -> List[Session]:
        """processlist + 열린 InnoDB 트랜잭션 요약. innotop처럼 자기 연결은 숨긴다."""
        out = [s for s in map(Session.from_row, self.processlist()) if s.id != self.my_id]
        rows, _ = self._try(TRX_BRIEF_SQL)
        if rows:
            by_id = {s.id: s for s in out}
            for r in rows:
                d = lower_keys(r)
                s = by_id.get(int(num(d, ["trx_mysql_thread_id"])))
                if s is None:
                    continue
                now, started = d.get("now"), d.get("trx_started")
                if now is not None and started is not None:
                    s.trx_secs = max(0.0, (now - started).total_seconds())
                s.trx_state = string(d, ["trx_state"])
                s.rows_locked = num(d, ["trx_rows_locked"])
                s.rows_modified = num(d, ["trx_rows_modified"])
        return out

    def lock_waits(self) -> List[LockWait]:
        waits: List[LockWait] = []
        candidates = [self._lock_sql] if self._lock_sql else [LOCK_WAITS_80_SQL, LOCK_WAITS_57_SQL]
        for sql in candidates:
            rows, err = self._try(sql)
            if rows is not None:
                self._lock_sql = sql
                waits += [LockWait.from_row(r) for r in rows]
                break
        if self._mdl_ok:
            rows, err = self._try(MDL_SQL)
            if rows is None:
                self._mdl_ok = False
            else:
                waits += mdl_waits(rows)
        return waits

    def lock_sessions(self) -> List[Session]:
        """락 대기에 관련된 세션 (대기 중이거나 누군가를 막고 있는 세션)."""
        sessions = self.sessions()
        waits = self.lock_waits()
        attach_waits(sessions, waits)
        involved = {w.waiting for w in waits} | {w.blocking for w in waits}
        # performance_schema가 꺼져 있으면(MariaDB 기본값) 메타데이터 락 정보가 없다.
        # processlist 상태로 대기 중인 스레드만이라도 보여 준다 (막는 쪽은 알 수 없음).
        for s in sessions:
            if s.id not in involved and s.state.startswith("Waiting for") and "metadata lock" in s.state:
                s.lock_kind, s.lock_mode = "MDL", "?"
                s.lock_data = "blocker unknown (performance_schema is off)"
                s.wait_secs = s.secs
                involved.add(s.id)
        return [s for s in sessions if s.id in involved]

    def innodb_status(self) -> str:
        rows = self._query(MARK + "SHOW ENGINE INNODB STATUS", "SHOW ENGINE INNODB STATUS")
        if not rows:
            return ""
        return str(rows[0].get("Status") or "")

    def schemas(self) -> Tuple[List[SchemaInfo], List[dict]]:
        """테이블 목록을 스키마별로 묶는다. 무거울 수 있어 30초 캐시한다."""
        now = time.monotonic()
        if self._schemas and now - self._schemas[0] < SCHEMAS_CACHE_SECS:
            return list(self._schemas[1]), self._schemas[2]
        rows = [lower_keys(r) for r in self._query(TABLES_SQL, "tables query")]
        agg: Dict[str, dict] = {}
        for r in rows:
            name = string(r, ["table_schema"])
            a = agg.setdefault(name, {"schema_name": name, "tables": 0, "rows": 0.0, "data_bytes": 0.0,
                                      "index_bytes": 0.0, "free_bytes": 0.0, "engines": set(),
                                      "largest": "", "largest_bytes": -1.0})
            size = num(r, ["data_length"]) + num(r, ["index_length"])
            a["tables"] += 1
            a["rows"] += num(r, ["table_rows"])
            a["data_bytes"] += num(r, ["data_length"])
            a["index_bytes"] += num(r, ["index_length"])
            a["free_bytes"] += num(r, ["data_free"])
            if r.get("engine"):
                a["engines"].add(str(r["engine"]))
            if size > a["largest_bytes"]:
                a["largest"], a["largest_bytes"] = string(r, ["table_name"]), size
        out = []
        for a in agg.values():
            a["engines"] = ",".join(sorted(a["engines"]))
            out.append(SchemaInfo.from_row(a))
        self._schemas = (now, out, rows)
        return list(out), rows

    def discover(self) -> Tuple[str, List[Tuple[str, int]]]:
        """복제 토폴로지의 서버들 (host, port): ("group", Group Replication 멤버 전부),
        없으면 ("replicas", SHOW REPLICAS의 복제본들 — report_host가 설정돼 있어야 보인다)."""
        st = self.server_status()
        repl = st.get("repl")
        if isinstance(repl, ReplStatus) and repl.members:
            return "group", [(m.host, m.port or 3306) for m in repl.members if m.host and m.state != "OFFLINE"]
        found: List[Tuple[str, int]] = []
        for sql in ("SHOW REPLICAS", "SHOW SLAVE HOSTS"):
            rows, err = self._try(MARK + sql)
            if rows is not None:
                for r in rows:
                    host = r.get("Host") or ""
                    if host:
                        found.append((str(host), int(r.get("Port") or 3306)))
                break
        return "replicas", found

    def kill(self, target: KillTarget) -> str:
        tid = int(target.id)
        if tid <= 0:
            raise ValueError(f"invalid thread id {tid}")
        word = "QUERY" if target.what == "query" else "CONNECTION"
        conn = self.conn()
        try:
            with conn.cursor() as cur:
                cur.execute(f"KILL {word} {tid}")
        except Exception as e:
            # Amazon RDS / Aurora: 다른 사용자의 스레드는 mysql.rds_kill로 끊는다.
            if error_code(e) in (1095, 1227):
                proc = "mysql.rds_kill_query" if word == "QUERY" else "mysql.rds_kill"
                try:
                    with conn.cursor() as cur:
                        cur.execute(f"CALL {proc}({tid})")
                    return f"CALL {proc}({tid}) sent"
                except Exception:
                    pass
            self._on_error(e)
            raise
        if word == "QUERY":
            return f"KILL QUERY {tid} sent (the connection stays open)"
        return f"KILL {tid} sent (an open transaction is rolled back)"


def parse_status(sets: List[List[Dict[str, Any]]]) -> dict:
    """STATUS_SQL 배치의 결과 집합들 → 상태 샘플 dict (metrics 모듈 참고)."""
    s: Dict[str, Any] = dict(sets[0][0]) if sets and sets[0] else {}
    ts = s.get("ts")
    if ts is not None:
        s["ts"] = float(ts)
    s["status"] = {str(r["Variable_name"]): r["Value"] for r in (sets[1] if len(sets) > 1 else [])}
    return s


# --- 백그라운드 수집 ---------------------------------------------------------------


@dataclass
class Settings:
    """백그라운드 스레드가 해야 할 일. UI가 갱신한다."""

    server: int
    mode: Mode
    interval: float
    paused: bool
    show_idle: bool


@dataclass(frozen=True)
class Refresh:
    pass


@dataclass(frozen=True)
class Kill:
    server: int
    target: KillTarget


Command = Union[Refresh, Kill]


@dataclass
class SnapshotMsg:
    server: int
    snap: Snapshot


@dataclass
class ErrorMsg:
    server: int
    error: str


@dataclass
class InfoMsg:
    text: str


Message = Union[SnapshotMsg, ErrorMsg, InfoMsg]


BACKGROUND_INTERVAL = 5.0  # 화면에 띄우지 않은 서버의 최소 수집 주기
MAX_BACKOFF = 30.0  # 실패가 이어질 때 재시도 간격의 상한


def plan(s: Settings, index: int, failures: int) -> Tuple[Mode, float]:
    """서버 `index`가 이번에 수집할 모드와 다음 수집까지 기다릴 시간.

    - 화면에 띄운 서버: 현재 모드 전체 수집, 갱신 주기마다
    - A(전체 요약) 모드: 모든 서버가 상태(+ 복제 상태), 갱신 주기마다
    - 그 밖의 서버: 상태만 (S 모드 이력·요약용), 최소 5초마다
    실패가 이어지면 화면에 띄운 서버가 아닌 한 간격을 두 배씩 늘린다 (최대 30초)."""
    if s.mode is Mode.OVERVIEW:
        mode, wait = Mode.OVERVIEW, s.interval
    elif index == s.server:
        return s.mode, s.interval
    else:
        mode, wait = Mode.STATUS, max(s.interval, BACKGROUND_INTERVAL)
    if failures:
        wait = min(MAX_BACKOFF, max(wait, wait * 2 ** min(failures - 1, 5)))
    return mode, wait


class _ServerWorker(threading.Thread):
    """서버 하나를 맡는 수집 스레드. 서버가 응답하지 않아도 다른 서버에는 영향이 없다."""

    def __init__(self, index: int, collector: Collector, pool: "Worker", out: "queue.Queue[Message]"):
        super().__init__(name=f"mysqltop-collector-{index}", daemon=True)
        self.index = index
        self._collector = collector
        self._pool = pool
        self._out = out
        self.wake = threading.Event()
        self.commands: "queue.Queue[Command]" = queue.Queue()

    def run(self) -> None:
        failures = 0
        while not self._pool.stopped.is_set():
            s = self._pool.settings()
            mode, wait = plan(s, self.index, failures)
            if not s.paused:
                try:
                    snap = self._collector.collect(mode, s.show_idle)
                    self._out.put(SnapshotMsg(self.index, snap))
                    failures = 0
                except CollectError as e:
                    failures += 1
                    self._out.put(ErrorMsg(self.index, str(e)))
                except Exception as e:  # 예기치 못한 오류에도 스레드는 살아 있어야 한다
                    failures += 1
                    self._out.put(ErrorMsg(self.index, f"{type(e).__name__}: {e}"))
                _, wait = plan(s, self.index, failures)
            self.wake.wait(wait)
            self.wake.clear()
            while True:
                try:
                    cmd = self.commands.get_nowait()
                except queue.Empty:
                    break
                if isinstance(cmd, Kill):
                    try:
                        text = self._collector.kill(cmd.target)
                    except Exception as e:
                        text = f"kill failed: {short_err(e)}"
                    self._out.put(InfoMsg(text))
                else:  # Refresh: 깨어난 것만으로 충분하다
                    failures = 0
        self._collector.close()


class Worker:
    """서버마다 수집 스레드를 하나씩 돌린다. 수집이 별도 스레드에서 돌기 때문에
    느린 서버나 죽은 서버가 있어도 키 입력과 다른 서버의 갱신이 막히지 않는다."""

    def __init__(self, collectors: List[Collector], settings: Settings, out: "queue.Queue[Message]"):
        self._settings = settings
        self._lock = threading.Lock()
        self.stopped = threading.Event()
        self._threads = [_ServerWorker(i, c, self, out) for i, c in enumerate(collectors)]

    def start(self) -> None:
        for t in self._threads:
            t.start()

    def settings(self) -> Settings:
        with self._lock:
            return self._settings

    def update_settings(self, s: Settings) -> None:
        with self._lock:
            self._settings = s
        for t in self._threads:
            t.wake.set()

    def send(self, cmd: Command) -> None:
        if isinstance(cmd, Kill):
            targets = [self._threads[cmd.server]]
        elif self.settings().mode is Mode.OVERVIEW:
            targets = self._threads
        else:
            targets = [self._threads[self.settings().server]]
        for t in targets:
            t.commands.put(cmd)
            t.wake.set()

    def stop(self) -> None:
        self.stopped.set()
        for t in self._threads:
            t.wake.set()

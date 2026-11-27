"""서버 상태 샘플(collector가 만드는 dict)에서 파생된 지표:
특정 시점의 게이지 값과 연속된 두 샘플로 계산한 초당 변화율.

상태 샘플의 구조 (collector.Collector.server_status):

    {
      "host", "port", "version", "version_comment", "my_id",
      "ts": 서버 시각 (UNIX 초, 마이크로초까지), "now": 서버 시각 (datetime),
      "status": {Variable_name: 값, ...},     # SHOW GLOBAL STATUS
      "vars": {Variable_name: 값, ...},       # SHOW GLOBAL VARIABLES (일부, 캐시)
      "metrics": {name: count, ...},          # information_schema.INNODB_METRICS (일부)
      "repl": ReplStatus,                     # 복제 채널 · Group Replication
    }
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

from .model import ReplStatus
from .util import get, num, opt_num, string

# (이름, SHOW GLOBAL STATUS 변수). 여러 변수면 합한다.
RATE_STATUS = {
    "questions": ("Questions",),
    "queries": ("Queries",),
    "select": ("Com_select",),
    "insert": ("Com_insert", "Com_insert_select"),
    "update": ("Com_update", "Com_update_multi"),
    "delete": ("Com_delete", "Com_delete_multi"),
    "replace": ("Com_replace", "Com_replace_select"),
    "commit": ("Com_commit",),
    "rollback": ("Com_rollback",),
    "slow": ("Slow_queries",),
    "connections": ("Connections",),
    "aborted_connects": ("Aborted_connects",),
    "aborted_clients": ("Aborted_clients",),
    "tmp_tables": ("Created_tmp_tables",),
    "tmp_disk": ("Created_tmp_disk_tables",),
    "full_join": ("Select_full_join",),
    "scan": ("Select_scan",),
    "range": ("Select_range",),
    "sort_merge": ("Sort_merge_passes",),
    "sort_rows": ("Sort_rows",),
    "read_rnd_next": ("Handler_read_rnd_next",),
    "read_key": ("Handler_read_key",),
    "read_next": ("Handler_read_next",),
    "rows_read": ("Innodb_rows_read",),
    "rows_inserted": ("Innodb_rows_inserted",),
    "rows_updated": ("Innodb_rows_updated",),
    "rows_deleted": ("Innodb_rows_deleted",),
    "bp_read_requests": ("Innodb_buffer_pool_read_requests",),
    "bp_reads": ("Innodb_buffer_pool_reads",),
    "bp_write_requests": ("Innodb_buffer_pool_write_requests",),
    "pages_flushed": ("Innodb_buffer_pool_pages_flushed",),
    "bp_wait_free": ("Innodb_buffer_pool_wait_free",),
    "read_ahead": ("Innodb_buffer_pool_read_ahead",),
    "read_ahead_evicted": ("Innodb_buffer_pool_read_ahead_evicted",),
    "pages_read": ("Innodb_pages_read",),
    "pages_written": ("Innodb_pages_written",),
    "data_reads": ("Innodb_data_reads",),
    "data_writes": ("Innodb_data_writes",),
    "data_read": ("Innodb_data_read",),
    "data_written": ("Innodb_data_written",),
    "data_fsyncs": ("Innodb_data_fsyncs",),
    "dblwr_pages": ("Innodb_dblwr_pages_written",),
    "log_written": ("Innodb_os_log_written",),
    "log_writes": ("Innodb_log_writes",),
    "log_write_requests": ("Innodb_log_write_requests",),
    "log_waits": ("Innodb_log_waits",),
    "log_fsyncs": ("Innodb_os_log_fsyncs",),
    "row_lock_waits": ("Innodb_row_lock_waits",),
    "row_lock_time": ("Innodb_row_lock_time",),  # ms
    "bytes_in": ("Bytes_received",),
    "bytes_out": ("Bytes_sent",),
    "threads_created": ("Threads_created",),
    "table_locks_waited": ("Table_locks_waited",),
    "opened_tables": ("Opened_tables",),
    "opened_files": ("Opened_files",),
    "binlog_cache_disk": ("Binlog_cache_disk_use",),
    "binlog_cache_use": ("Binlog_cache_use",),
    "mdl_deadlocks": ("Innodb_deadlocks",),  # MariaDB
}

# INNODB_METRICS 카운터 중 화면에 쓰는 것 (기본으로 켜져 있는 것들).
INNODB_METRICS = ("trx_rseg_history_len", "lock_deadlocks", "lock_timeouts", "log_lsn_checkpoint_age")

# 캐시해서 읽는 서버 변수.
VARIABLES = (
    "hostname", "port", "version", "version_comment", "server_id", "server_uuid",
    "read_only", "super_read_only", "max_connections", "max_user_connections",
    "innodb_buffer_pool_size", "innodb_buffer_pool_instances", "innodb_page_size",
    "innodb_log_file_size", "innodb_log_files_in_group", "innodb_redo_log_capacity",
    "innodb_flush_log_at_trx_commit", "innodb_io_capacity", "innodb_flush_method",
    "sync_binlog", "log_bin", "binlog_format", "gtid_mode", "gtid_strict_mode",
    "transaction_isolation", "tx_isolation", "table_open_cache", "open_files_limit",
    "thread_cache_size", "performance_schema", "long_query_time", "slow_query_log",
    "innodb_lock_wait_timeout", "lock_wait_timeout", "wait_timeout", "max_execution_time",
    "aurora_version", "wsrep_on",
)


def _st(s: Mapping, name: str) -> float:
    return num(s, ["status", name])


def status_sum(s: Mapping, names) -> float:
    return sum(_st(s, n) for n in names)


def var(s: Mapping, name: str) -> str:
    return string(s, ["vars", name])


def var_num(s: Mapping, name: str) -> float:
    return num(s, ["vars", name])


def product_name(version: str, comment: str) -> str:
    """"8.0.36" + "MySQL Community Server - GPL" → "MySQL 8.0.36",
    "11.4.2-MariaDB-ubu2404" → "MariaDB 11.4.2", Percona → "Percona 8.0.35-27"."""
    v = version.strip()
    low = (v + " " + comment).lower()
    if "mariadb" in low:
        return "MariaDB " + v.split("-")[0]
    if "percona" in low:
        return "Percona " + v.split("-log")[0]
    return "MySQL " + v.split("-")[0]


def edition(comment: str) -> str:
    c = comment.lower()
    for word, name in (("enterprise", "Enterprise"), ("community", "Community"),
                       ("percona xtradb cluster", "PXC"), ("source distribution", "source")):
        if word in c:
            return name
    return ""


@dataclass
class Gauges:
    """상태 샘플 하나에서 얻는 특정 시점의 값."""

    host: str = ""
    port: int = 0
    version: str = ""
    edition: str = ""
    role: str = "standalone"
    read_only: bool = False
    uptime: float = 0.0
    max_conns: float = 0.0
    threads_connected: float = 0.0
    threads_running: float = 0.0
    threads_cached: float = 0.0
    max_used: float = 0.0
    bp_size: float = 0.0
    bp_pages: float = 0.0
    bp_free: float = 0.0
    bp_data: float = 0.0
    bp_dirty: float = 0.0
    bp_misc: float = 0.0
    page_size: float = 16384.0
    row_lock_current: float = 0.0
    row_lock_avg_ms: float = 0.0
    history_len: Optional[float] = None
    checkpoint_age: Optional[float] = None
    redo_capacity: float = 0.0
    open_tables: float = 0.0
    table_cache: float = 0.0
    open_files: float = 0.0
    pending_reads: float = 0.0
    pending_writes: float = 0.0
    pending_fsyncs: float = 0.0
    pending_log: float = 0.0
    lag: Optional[float] = None
    repl_broken: bool = False

    @classmethod
    def from_status(cls, s: Mapping) -> "Gauges":
        st = lambda name: _st(s, name)  # noqa: E731
        repl = get(s, ["repl"])
        role = repl.role() if isinstance(repl, ReplStatus) and not repl.error else "standalone"
        ro = var(s, "super_read_only").upper() == "ON" or var(s, "read_only").upper() == "ON"
        redo = var_num(s, "innodb_redo_log_capacity") or (
            var_num(s, "innodb_log_file_size") * max(1.0, var_num(s, "innodb_log_files_in_group")))
        return cls(
            host=string(s, ["host"]) or var(s, "hostname"),
            port=int(num(s, ["port"])),
            version=product_name(string(s, ["version"]), string(s, ["version_comment"])),
            edition=edition(string(s, ["version_comment"])),
            role=role,
            read_only=bool(ro),
            uptime=st("Uptime"),
            max_conns=var_num(s, "max_connections"),
            threads_connected=st("Threads_connected"),
            threads_running=st("Threads_running"),
            threads_cached=st("Threads_cached"),
            max_used=st("Max_used_connections"),
            bp_size=var_num(s, "innodb_buffer_pool_size"),
            bp_pages=st("Innodb_buffer_pool_pages_total"),
            bp_free=st("Innodb_buffer_pool_pages_free"),
            bp_data=st("Innodb_buffer_pool_pages_data"),
            bp_dirty=st("Innodb_buffer_pool_pages_dirty"),
            bp_misc=st("Innodb_buffer_pool_pages_misc"),
            page_size=st("Innodb_page_size") or var_num(s, "innodb_page_size") or 16384.0,
            row_lock_current=st("Innodb_row_lock_current_waits"),
            row_lock_avg_ms=st("Innodb_row_lock_time_avg"),
            history_len=opt_num(s, ["metrics", "trx_rseg_history_len"]),
            checkpoint_age=opt_num(s, ["metrics", "log_lsn_checkpoint_age"]),
            redo_capacity=redo,
            open_tables=st("Open_tables"),
            table_cache=var_num(s, "table_open_cache"),
            open_files=st("Open_files"),
            pending_reads=st("Innodb_data_pending_reads"),
            pending_writes=st("Innodb_data_pending_writes"),
            pending_fsyncs=st("Innodb_data_pending_fsyncs"),
            pending_log=st("Innodb_os_log_pending_writes") + st("Innodb_os_log_pending_fsyncs"),
            lag=repl.lag() if isinstance(repl, ReplStatus) else None,
            repl_broken=repl.broken() if isinstance(repl, ReplStatus) else False,
        )

    def conn_pct(self) -> float:
        return pct(self.threads_connected, self.max_conns)

    def dirty_pct(self) -> float:
        return pct(self.bp_dirty, self.bp_pages)

    def free_pct(self) -> float:
        return pct(self.bp_free, self.bp_pages)

    def role_text(self) -> str:
        r = self.role
        if self.read_only and r in ("standalone", "source"):
            r += " (ro)"
        if self.lag is not None:
            r += f" lag {self.lag:.0f}s"
        elif r == "replica":
            r += " lag NULL"
        return r


def pct(part: float, whole: float) -> float:
    return part / whole * 100.0 if whole > 0 else 0.0


def interval_secs(cur: Mapping, prev: Mapping) -> Optional[float]:
    """두 샘플 사이의 경과 시간(초). 네트워크 지연이 변화율을 왜곡하지 않도록
    서버 시각(UNIX_TIMESTAMP(NOW(6)))을 쓴다. 그 사이에 서버가 재시작됐으면
    (Uptime이 줄었으면) None."""
    if _st(cur, "Uptime") < _st(prev, "Uptime"):
        return None
    c, p = opt_num(cur, ["ts"]), opt_num(prev, ["ts"])
    if c is None or p is None:
        return None
    dt = c - p
    return dt if dt > 0 else None


@dataclass
class Rates:
    dt: float = 0.0
    questions: float = 0.0
    queries: float = 0.0
    select: float = 0.0
    insert: float = 0.0
    update: float = 0.0
    delete: float = 0.0
    replace: float = 0.0
    commit: float = 0.0
    rollback: float = 0.0
    slow: float = 0.0
    connections: float = 0.0
    aborted_connects: float = 0.0
    aborted_clients: float = 0.0
    tmp_tables: float = 0.0
    tmp_disk: float = 0.0
    full_join: float = 0.0
    scan: float = 0.0
    range: float = 0.0
    sort_merge: float = 0.0
    sort_rows: float = 0.0
    read_rnd_next: float = 0.0
    read_key: float = 0.0
    read_next: float = 0.0
    rows_read: float = 0.0
    rows_inserted: float = 0.0
    rows_updated: float = 0.0
    rows_deleted: float = 0.0
    bp_read_requests: float = 0.0
    bp_reads: float = 0.0
    bp_write_requests: float = 0.0
    pages_flushed: float = 0.0
    bp_wait_free: float = 0.0
    read_ahead: float = 0.0
    read_ahead_evicted: float = 0.0
    pages_read: float = 0.0
    pages_written: float = 0.0
    data_reads: float = 0.0
    data_writes: float = 0.0
    data_read: float = 0.0
    data_written: float = 0.0
    data_fsyncs: float = 0.0
    dblwr_pages: float = 0.0
    log_written: float = 0.0
    log_writes: float = 0.0
    log_write_requests: float = 0.0
    log_waits: float = 0.0
    log_fsyncs: float = 0.0
    row_lock_waits: float = 0.0
    row_lock_time: float = 0.0
    bytes_in: float = 0.0
    bytes_out: float = 0.0
    threads_created: float = 0.0
    table_locks_waited: float = 0.0
    opened_tables: float = 0.0
    opened_files: float = 0.0
    binlog_cache_disk: float = 0.0
    binlog_cache_use: float = 0.0
    mdl_deadlocks: float = 0.0
    deadlocks: float = 0.0
    lock_timeouts: float = 0.0
    hit_ratio: float = 100.0  # 이 구간의 버퍼 풀 적중률
    row_lock_wait_ms: float = 0.0  # 이 구간 행 락 대기 한 번의 평균 시간

    @property
    def writes(self) -> float:
        return self.insert + self.update + self.delete + self.replace


def rates(cur: Mapping, prev: Mapping) -> Optional[Rates]:
    dt = interval_secs(cur, prev)
    if dt is None:
        return None

    def r(names) -> float:
        return max(0.0, status_sum(cur, names) - status_sum(prev, names)) / dt

    def m(name: str) -> float:
        return max(0.0, num(cur, ["metrics", name]) - num(prev, ["metrics", name])) / dt

    out = Rates(dt=dt, **{name: r(keys) for name, keys in RATE_STATUS.items()})
    out.deadlocks = m("lock_deadlocks") or out.mdl_deadlocks
    out.lock_timeouts = m("lock_timeouts")
    if out.bp_read_requests > 0:
        out.hit_ratio = max(0.0, 100.0 - pct(out.bp_reads, out.bp_read_requests))
    if out.row_lock_waits > 0:
        out.row_lock_wait_ms = out.row_lock_time / out.row_lock_waits
    return out


def com_counters(s: Mapping) -> dict:
    """Com_* 카운터 (Command Summary 모드)."""
    st = get(s, ["status"])
    if not isinstance(st, Mapping):
        return {}
    return {k[4:]: num(st, [k]) for k in st if k.startswith("Com_") and not k.startswith("Com_stmt_reprepare")}


@dataclass
class StatusRow:
    """S(시간별 상태) 화면의 한 줄."""

    time: str
    rates: Rates
    gauges: Gauges

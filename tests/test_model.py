import datetime as dt
import os
from decimal import Decimal

from mysqltop.metrics import Gauges, com_counters, interval_secs, product_name, rates
from mysqltop.model import (
    Channel,
    DigestRaw,
    EventRaw,
    FileRaw,
    LockWait,
    Mode,
    ReplStatus,
    Session,
    Txn,
    attach_waits,
    blocking_chains,
    client_host,
    digest_rates,
    event_rates,
    file_rates,
    innodb_sections,
    mdl_waits,
    parse_deadlock,
    user_summary,
    wait_category,
)

HERE = os.path.dirname(__file__)


def status(ts, uptime=100, questions=0, **extra):
    st = {
        "Uptime": str(uptime),
        "Questions": str(questions),
        "Com_select": str(questions // 2),
        "Com_insert": "10",
        "Innodb_buffer_pool_read_requests": str(questions * 10),
        "Innodb_buffer_pool_reads": str(questions // 10),
        "Innodb_buffer_pool_pages_total": "8192",
        "Innodb_buffer_pool_pages_free": "4096",
        "Innodb_buffer_pool_pages_dirty": "819",
        "Innodb_row_lock_waits": str(questions // 100),
        "Innodb_row_lock_time": str(questions),
        "Threads_connected": "12",
        "Threads_running": "3",
    }
    st.update(extra)
    return {
        "ts": ts, "host": "db1", "port": 3306, "version": "8.0.36",
        "version_comment": "MySQL Community Server - GPL",
        "status": st,
        "vars": {"max_connections": "151", "innodb_buffer_pool_size": str(128 << 20)},
        "metrics": {"trx_rseg_history_len": 42.0},
    }


def test_mode_keys():
    assert Mode.from_key("q") is Mode.QUERIES
    assert Mode.from_key("O") is Mode.SCHEMAS
    assert Mode.from_key("Z") is None
    assert Mode.from_key("QQ") is None
    assert len({m.value for m in Mode}) == len(Mode)


def test_gauges_and_rates():
    a = status(1000.0, 100, 1000)
    b = status(1002.0, 102, 3000)
    g = Gauges.from_status(b)
    assert g.version == "MySQL 8.0.36" and g.edition == "Community"
    assert g.conn_pct() == 12 / 151 * 100
    assert g.free_pct() == 50.0
    assert g.history_len == 42.0
    assert g.role == "standalone"
    assert interval_secs(b, a) == 2.0
    r = rates(b, a)
    assert r.questions == 1000.0
    assert r.select == 500.0
    assert r.insert == 0.0
    assert r.hit_ratio == 99.0  # 200 disk reads / 20000 requests
    assert r.row_lock_waits == 10.0 and r.row_lock_wait_ms == 100.0


def test_restart_resets_interval():
    a = status(1000.0, 500)
    b = status(1002.0, 2)  # Uptime이 줄었다 = 재시작
    assert interval_secs(b, a) is None
    assert rates(b, a) is None
    assert interval_secs(status(5.0), status(5.0)) is None


def test_product_names():
    assert product_name("8.4.0", "MySQL Community Server - GPL") == "MySQL 8.4.0"
    assert product_name("11.4.2-MariaDB-ubu2404", "mariadb.org binary distribution") == "MariaDB 11.4.2"
    assert product_name("8.0.35-27", "Percona Server (GPL), Release 27") == "Percona 8.0.35-27"
    assert product_name("5.7.44-log", "MySQL Community Server (GPL)") == "MySQL 5.7.44"


def test_com_counters():
    s = {"status": {"Com_select": "5", "Com_insert": "2", "Questions": "9"}}
    assert com_counters(s) == {"select": 5.0, "insert": 2.0}


def sess(i, cmd="Query", secs=1, **kw):
    row = {"ID": i, "USER": "app", "HOST": f"10.0.0.{i}:5{i}", "DB": "shop", "COMMAND": cmd,
           "TIME": secs, "STATE": "", "INFO": "SELECT  *\n FROM t"}
    row.update(kw)
    return Session.from_row(row)


def test_session_parse():
    s = sess(5)
    assert s.id == 5 and s.active and s.info == "SELECT * FROM t" and not s.is_background()
    assert sess(6, "Sleep").is_background()
    assert sess(7, "Daemon", USER="event_scheduler").is_background()
    assert sess(8, "Binlog Dump GTID").is_background()
    # MariaDB의 TIME_MS
    assert Session.from_row({"Id": 1, "Command": "Query", "Time": 1, "Time_ms": Decimal("1534.5")}).secs == 1.5345
    assert client_host("10.0.0.5:51234") == "10.0.0.5"
    assert client_host("localhost") == "localhost"
    assert client_host("[::1]:3306") == "[::1]"


def test_attach_waits_prefers_lock_holder():
    holder = sess(10, "Sleep", 30)
    holder.trx_secs = 30
    w1, w2 = sess(11, secs=5), sess(12, secs=4)
    waits = [
        LockWait(waiting=11, blocking=10, mode="X", obj="shop.t (PRIMARY)"),
        # InnoDB는 먼저 기다리는 11도 12를 막는다고 보고한다
        LockWait(waiting=12, blocking=11, mode="X", blocker_waiting=True),
        LockWait(waiting=12, blocking=10, mode="X"),
    ]
    attach_waits([holder, w1, w2], waits)
    assert w1.blocked_by == 10 and w2.blocked_by == 10
    assert w2.blockers == (10, 11)
    chain = blocking_chains([holder, w1, w2])
    assert [(b.session.id, b.depth, b.blocking) for b in chain] == [(10, 0, 2), (11, 1, 0), (12, 1, 0)]


def test_blocking_chain_with_cycle_terminates():
    a, b = sess(1), sess(2)
    a.blocked_by, b.blocked_by = 2, 1
    out = blocking_chains([a, b])
    assert sorted(x.session.id for x in out) == [1, 2]


def mdl(pid, typ, status, secs=1):
    return {"OBJECT_SCHEMA": "shop", "OBJECT_NAME": "t", "LOCK_TYPE": typ, "LOCK_STATUS": status,
            "PROCESSLIST_ID": pid, "WAIT_SECS": secs}


def test_mdl_waits_alter_pileup():
    # 30: 오래 열린 트랜잭션(SR 보유) ← 31: ALTER (X 대기) ← 32, 33: SELECT (SR 대기)
    rows = [
        mdl(30, "SHARED_READ", "GRANTED", 60),
        mdl(31, "SHARED_UPGRADABLE", "GRANTED", 20),
        mdl(31, "EXCLUSIVE", "PENDING", 20),
        mdl(32, "SHARED_READ", "PENDING", 5),
        mdl(33, "SHARED_READ", "PENDING", 3),
    ]
    waits = mdl_waits(rows)
    pairs = sorted((w.waiting, w.blocking) for w in waits)
    assert (31, 30) in pairs
    assert (32, 31) in pairs and (33, 31) in pairs
    assert (32, 30) not in pairs  # SR끼리는 호환
    sessions = [sess(30, "Sleep", 60), sess(31, secs=20), sess(32, secs=5), sess(33, secs=3)]
    attach_waits(sessions, waits)
    chain = blocking_chains(sessions)
    assert [(b.session.id, b.depth) for b in chain] == [(30, 0), (31, 1), (32, 2), (33, 2)]
    assert chain[1].session.lock_kind == "MDL" and chain[1].session.lock_mode == "EXCLUSIVE"


def test_lock_wait_parse_57_table_name():
    w = LockWait.from_row({"waiting_thread": 5, "blocking_thread": 4, "object_name": "`shop`.`orders`",
                           "index_name": "PRIMARY", "lock_mode": "X", "lock_data": "1"})
    assert w.obj == "shop.orders (PRIMARY)"


def test_txn_parse():
    now = dt.datetime(2024, 1, 1, 12, 0, 30)
    t = Txn.from_row({"trx_id": "1234", "trx_mysql_thread_id": 9, "trx_state": "RUNNING",
                      "trx_started": now - dt.timedelta(seconds=30), "command": "Sleep", "time": 25,
                      "trx_rows_locked": 3, "trx_isolation_level": "REPEATABLE READ", "now": now})
    assert t.idle and t.open_secs == 30 and t.idle_secs == 25 and t.isolation == "repeatable read"


def test_deadlock_parse():
    with open(os.path.join(HERE, "deadlock_80.txt"), encoding="utf-8") as f:
        text = f.read()
    assert "LATEST DETECTED DEADLOCK" in innodb_sections(text)
    d = parse_deadlock(text)
    assert d.error is None
    assert d.when == "2026-11-26 06:26:20"
    assert [t.no for t in d.txns] == [1, 2]
    t1, t2 = d.txns
    assert t1.thread == 53 and t1.trx_id == "12531" and t1.user == "root" and t1.host == "172.17.0.1"
    assert "UPDATE pair" in t1.query
    assert "mysqltop_demo.pair" in t1.holds and "PRIMARY" in t1.waits
    assert d.victim_no == 2 and t2.victim and not t1.victim
    assert parse_deadlock("no sections here").error


def test_rate_helpers():
    e1 = {"wait/io/file/innodb/x": EventRaw("wait/io/file/innodb/x", 10, 1e12)}
    e2 = {"wait/io/file/innodb/x": EventRaw("wait/io/file/innodb/x", 30, 3e12)}
    r = event_rates(e2, e1, 2.0)[0]
    assert r.count == 10.0 and r.wait_ms == 1000.0
    assert wait_category("wait/io/file/innodb/innodb_data_file") == "io/file"
    assert wait_category("wait/lock/table/sql/handler") == "lock/table"

    f1 = {"/d/ibdata1": FileRaw.from_row({"FILE_NAME": "/d/ibdata1", "EVENT_NAME": "wait/io/file/innodb/innodb_data_file"})}
    f2 = {"/d/ibdata1": FileRaw.from_row({"FILE_NAME": "/d/ibdata1", "EVENT_NAME": "wait/io/file/innodb/innodb_data_file",
                                          "COUNT_READ": 100, "SUM_NUMBER_OF_BYTES_READ": 1638400,
                                          "SUM_TIMER_READ": 100 * 2e9})}
    fr = file_rates(f2, f1, 2.0)[0]
    assert fr.reads == 50.0 and fr.read_bytes == 819200.0 and fr.read_lat_ms == 2.0
    assert fr.f.kind == "innodb_data_file" and fr.f.short == "d/ibdata1"

    q1 = {"a/1": DigestRaw.from_row({"SCHEMA_NAME": "a", "DIGEST": "1", "COUNT_STAR": 1, "SUM_TIMER_WAIT": 1e9})}
    q2 = {"a/1": DigestRaw.from_row({"SCHEMA_NAME": "a", "DIGEST": "1", "COUNT_STAR": 11, "SUM_TIMER_WAIT": 2001e9})}
    qr = digest_rates(q2, q1, 2.0)[0]
    assert qr.execs == 5.0 and qr.time_ms == 1000.0


def test_replication_parse():
    c = Channel.from_row({"Channel_Name": "", "Source_Host": "db0", "Source_Port": 3306,
                          "Replica_IO_Running": "Yes", "Replica_SQL_Running": "No",
                          "Seconds_Behind_Source": None, "Last_SQL_Error": "Duplicate entry"})
    assert c.source == "db0:3306" and not c.healthy and c.lag is None and c.last_error == "Duplicate entry"
    old = Channel.from_row({"Master_Host": "db0", "Master_Port": 3306, "Slave_IO_Running": "Yes",
                            "Slave_SQL_Running": "Yes", "Seconds_Behind_Master": 7})
    assert old.healthy and old.lag == 7.0
    rs = ReplStatus(channels=[c, old])
    assert rs.role() == "replica" and rs.lag() == 7.0 and rs.broken()
    assert ReplStatus(replicas=2).role() == "source"


def test_user_summary():
    ss = [sess(1), sess(2, "Sleep"), sess(3, HOST="10.0.0.1:999", USER="other")]
    ss[0].host = ss[1].host = "10.0.0.9:1"
    out = user_summary(ss, by_host=True)
    assert (out[0].user, out[0].host, out[0].conns, out[0].active, out[0].sleeping) == ("app", "10.0.0.9", 2, 1, 1)


def test_deadlock_parse_mariadb():
    with open(os.path.join(HERE, "deadlock_mariadb.txt"), encoding="utf-8") as f:
        d = parse_deadlock(f.read())
    assert d.error is None and len(d.txns) == 2
    t1, t2 = d.txns
    assert t1.thread == 31 and t1.user == "root" and t1.query == "UPDATE pair SET v = v + 1 WHERE id = 1"
    assert "pair" in t1.waits and "pair" in t1.holds  # CONFLICTING WITH의 trx id로 보유 락을 찾는다
    assert d.victim_no == 1 and t1.victim

"""앱 상태 · 키 처리 · 모드별 테이블 테스트 (서버 없이)."""

import datetime as dt
import os
import time

from mysqltop import views
from mysqltop.app import QUIT, SETTINGS, App, Normal, Picker, Prompt, command
from mysqltop.collector import ErrorMsg, Kill, KillTarget, Refresh, Snapshot, SnapshotMsg
from mysqltop.model import (
    Channel,
    DigestRaw,
    EventRaw,
    FileRaw,
    LockWait,
    Mode,
    ReplStatus,
    SchemaInfo,
    Session,
    Txn,
    attach_waits,
    parse_deadlock,
)

NOW = dt.datetime(2024, 1, 1, 12, 0, 0)
HERE = os.path.dirname(__file__)


def status(ts, questions=0, host="db1", repl=None):
    return {
        "ts": float(ts), "now": NOW, "host": host, "port": 3306, "version": "8.0.36",
        "version_comment": "MySQL Community Server - GPL", "my_id": 1,
        "status": {"Uptime": str(int(ts)), "Questions": str(questions), "Com_select": str(questions),
                   "Com_insert": "3", "Threads_connected": "7", "Threads_running": "2",
                   "Innodb_buffer_pool_pages_total": "100", "Innodb_buffer_pool_pages_free": "10"},
        "vars": {"max_connections": "100", "performance_schema": "ON", "log_bin": "ON",
                 "binlog_format": "ROW", "server_id": "1"},
        "metrics": {"trx_rseg_history_len": 5.0},
        "repl": repl or ReplStatus(),
    }


def sess(i, secs=1, cmd="Query", **kw):
    row = {"ID": i, "USER": "app", "HOST": "10.0.0.1:5000", "DB": "shop", "COMMAND": cmd,
           "TIME": secs, "STATE": "", "INFO": f"SELECT {i}"}
    row.update(kw)
    return Session.from_row(row)


def snap(mode, ts, **kw):
    return SnapshotMsg(0, Snapshot(mode=mode, status=status(ts, ts * 10), taken=time.monotonic(), **kw))


def new_app():
    return App(["a", "b"], Mode.QUERIES, 1.0, False)


def test_mode_switch_and_server_cycle():
    a = new_app()
    assert a.handle_key("S") == SETTINGS and a.mode is Mode.STATUS
    assert a.handle_key("S") == command(Refresh())
    assert a.handle_key("n") == SETTINGS and a.server == 1
    a.handle_key("n")
    assert a.server == 0
    assert a.handle_key("q") == QUIT


def test_interval_prompt():
    a = new_app()
    a.handle_key("s")
    assert a.input == Prompt("interval", "1")
    a.handle_key("BACKSPACE")
    for c in "2.5":
        a.handle_key(c)
    assert a.handle_key("ENTER") == SETTINGS
    assert a.interval == 2.5 and a.input == Normal()


def test_queries_history_filter_kill():
    a = new_app()
    ss = [sess(51, 1), sess(52, 50), sess(53, 3, cmd="Sleep"), sess(54, 9, USER="event_scheduler", cmd="Daemon")]
    a.on_message(snap(Mode.QUERIES, 1000, sessions=ss))
    assert not a.cur().history
    a.on_message(snap(Mode.QUERIES, 1002, sessions=ss))
    assert len(a.cur().history) == 1 and a.cur().history[0].rates.questions == 10.0
    t = a.table()
    assert [r.cells[0].text for r in t.rows] == ["52", "51"]  # Sleep/시스템 숨김, 오래된 순
    assert "2 sleeping/background hidden" in t.title
    a.filter = "SELECT 51"
    assert len(a.table().rows) == 1
    a.filter = ""
    a.handle_key("k")
    assert isinstance(a.input, Prompt) and a.input.kind == "kill"
    assert a.handle_key("y") == command(Kill(0, KillTarget(52, "connection")))
    a.handle_key("x")
    assert "KILL QUERY 52" in a.input.label
    assert a.handle_key("Y") == command(Kill(0, KillTarget(52, "query")))
    a.handle_key("x")
    a.handle_key("n")  # 취소
    assert a.input == Normal()
    a.handle_key("r")
    assert a.table().rows[0].cells[0].text == "51"
    a.handle_key("i")
    assert len(a.table().rows) == 4


def test_locks_tree_and_txn_kill():
    a = new_app()
    a.handle_key("L")
    ss = [sess(61, 5), sess(60, 9, cmd="Sleep")]
    attach_waits(ss, [LockWait(61, 60, mode="X", obj="shop.t (PRIMARY)", wait_secs=5)])
    a.on_message(snap(Mode.LOCKS, 1000, sessions=ss))
    t = a.table()
    assert [r.cells[0].text for r in t.rows] == ["60", "  └ 61"]
    assert "1 lock-wait chains" in t.title
    a.handle_key("T")
    txn = Txn.from_row({"trx_id": "77", "trx_mysql_thread_id": 70, "trx_state": "RUNNING",
                        "trx_started": NOW - dt.timedelta(seconds=40), "command": "Sleep", "time": 39, "now": NOW})
    a.on_message(snap(Mode.TRANSACTIONS, 1000, txns=[txn]))
    row = a.table().rows[0]
    assert row.cells[2].text == "IDLE" and row.tone is views.Tone.BAD
    a.handle_key("k")
    assert "roll back" in a.input.label
    assert a.handle_key("Y") == command(Kill(0, KillTarget(70, "connection")))


def test_rate_modes():
    a = new_app()
    w1 = {"wait/io/file/x": EventRaw("wait/io/file/x", 0, 0)}
    w2 = {"wait/io/file/x": EventRaw("wait/io/file/x", 20, 4e12)}
    f1 = {"/d/t.ibd": FileRaw.from_row({"FILE_NAME": "/d/t.ibd", "EVENT_NAME": "wait/io/file/innodb/innodb_data_file"})}
    f2 = {"/d/t.ibd": FileRaw.from_row({"FILE_NAME": "/d/t.ibd", "EVENT_NAME": "wait/io/file/innodb/innodb_data_file",
                                        "COUNT_READ": 100, "SUM_NUMBER_OF_BYTES_READ": 819200})}
    q1 = {"s/1": DigestRaw.from_row({"SCHEMA_NAME": "s", "DIGEST": "1", "COUNT_STAR": 1, "SUM_TIMER_WAIT": 1e9,
                                     "DIGEST_TEXT": "SELECT ? FROM t"})}
    q2 = {"s/1": DigestRaw.from_row({"SCHEMA_NAME": "s", "DIGEST": "1", "COUNT_STAR": 11, "SUM_TIMER_WAIT": 2001e9,
                                     "DIGEST_TEXT": "SELECT ? FROM t"}),
          "s/2": DigestRaw.from_row({"SCHEMA_NAME": "s", "DIGEST": "2", "COUNT_STAR": 9,
                                     "DIGEST_TEXT": "SHOW GLOBAL STATUS"})}
    a.on_message(SnapshotMsg(0, Snapshot(Mode.IO, status(1000), waits=w1, files=f1, digests=q1, taken=10.0)))
    assert not a.cur().files_ready
    a.on_message(SnapshotMsg(0, Snapshot(Mode.IO, status(1002, 40), waits=w2, files=f2, digests=q2, taken=12.0)))
    a.mode = Mode.IO
    assert a.table().rows[0].cells[3].text == "50.0"  # reads/s
    a.mode = Mode.DIGESTS
    t = a.table()
    assert [r.cells[13].text for r in t.rows] == ["SELECT ? FROM t"]  # 모니터링 쿼리 숨김
    assert t.rows[0].cells[0].text == "5.0" and t.rows[0].cells[1].text == "1000"
    a.mode = Mode.WAITS
    assert a.table().rows[0].cells[2].text == "2000"  # 4e12 ps = 4000ms / 2s
    a.mode = Mode.COMMANDS
    t = a.table()
    assert t.rows[0].cells[0].text == "select" and t.rows[0].cells[1].text == "20.0"


def test_every_mode_builds_with_and_without_data():
    a = new_app()
    for m in Mode:
        a.mode = m
        a.table()
        views.header(a.cur())
    with open(os.path.join(HERE, "deadlock_80.txt"), encoding="utf-8") as f:
        dl = parse_deadlock(f.read())
    repl = ReplStatus(channels=[Channel.from_row({"Source_Host": "db0", "Source_Port": 3306,
                                                  "Replica_IO_Running": "Yes", "Replica_SQL_Running": "Yes",
                                                  "Seconds_Behind_Source": 3})],
                      binlog={"File": "binlog.000001", "Position": 4})
    a.on_message(snap(Mode.STATUS, 1000))
    a.on_message(SnapshotMsg(0, Snapshot(
        Mode.STATUS, status(1002, 50, repl=repl), deadlock=dl, sessions=[sess(1)],
        innodb={"LOG": "Log sequence number 1000\nLog flushed up to 900\nLast checkpoint at 400"},
        schemas=[SchemaInfo(name="shop", tables=2, data=100)],
        tables=[{"table_schema": "shop", "table_name": "t", "data_length": 100}],
    )))
    for m in Mode:
        a.mode = m
        t = a.table()
        for r in t.rows:
            assert len(r.cells) == len(t.columns), f"{m} row width"
        assert len(views.header(a.cur())) == 4
    a.mode = Mode.BUFFERS
    assert any(r.cells[0].text == "checkpoint age" and r.cells[1].text == "600B" for r in a.table().rows)
    a.mode = Mode.REPLICATION
    t = a.table()
    assert "replica lag 3s" in t.title and t.rows[0].cells[0].text == "channel"
    a.mode = Mode.DEADLOCK
    assert a.table().rows[1].cells[1].text == "VICTIM"


def test_mode_error_shows_in_title():
    a = new_app()
    a.handle_key("W")
    a.on_message(SnapshotMsg(0, Snapshot(Mode.WAITS, status(1000), error="wait events query failed: denied (1142)")))
    assert a.table().title.startswith("not available: wait events query failed")


def test_overview_and_picker():
    app = App(["prod/db1", "prod/db2", "stage"], Mode.OVERVIEW, 1.0, False)
    for ts in (1000, 1002):
        for i in (0, 1):
            app.on_message(SnapshotMsg(i, Snapshot(Mode.OVERVIEW, status(ts, ts, host=f"DB{i}"))))
    app.on_message(ErrorMsg(2, "cannot connect: Can't connect to MySQL server (2003)"))
    t = app.table()
    assert [r.server for r in t.rows] == [0, 1, 2]
    assert t.rows[2].cells[-1].text.startswith("DOWN")
    assert all(len(r.cells) == len(t.columns) for r in t.rows)
    assert "2 up │ 1 down" in views.overview_header(app.servers)[0]
    app.handle_key("DOWN")
    assert app.handle_key("ENTER") == SETTINGS
    assert (app.server, app.mode) == (1, Mode.QUERIES)
    app.handle_key("A")
    app.handle_key("w")
    for c in "stag":
        app.handle_key(c)
    assert isinstance(app.input, Picker) and app.picker_matches(app.input.query) == [2]
    assert app.handle_key("ENTER") == SETTINGS and app.server == 2
    app.handle_key("w")
    app.handle_key("UP")
    assert app.input.sel == 1
    app.handle_key("ESC")
    assert app.input == Normal() and app.server == 2

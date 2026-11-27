"""실서버 테스트. 환경 변수가 없으면 건너뛴다.

    MYSQLTOP_TEST_SERVER=127.0.0.1:3306 MYSQLTOP_TEST_USER=root MYSQLTOP_TEST_PASSWORD=... pytest -s

`mysqltop_test` 데이터베이스를 만들어 쓰고 끝나면 지운다. 운영 서버에는 쓰지 말 것.
"""

import os
import threading
import time

import pytest

from mysqltop.app import App
from mysqltop.collector import Collector, KillTarget, connect_kwargs
from mysqltop.config import CliAuth, Config, PasswordSource, resolve
from mysqltop.model import Mode
from mysqltop.ui import Buffer, UiState, draw

SERVER = os.environ.get("MYSQLTOP_TEST_SERVER")
pytestmark = pytest.mark.skipif(not SERVER, reason="set MYSQLTOP_TEST_SERVER to run live tests")
DB = "mysqltop_test"


@pytest.fixture(scope="module")
def opts():
    pw = PasswordSource(prompt=lambda _: "", environ={}, use_keyring=False)
    t = resolve([SERVER], [], Config(), CliAuth(user=os.environ.get("MYSQLTOP_TEST_USER", "root"),
                                                password=os.environ.get("MYSQLTOP_TEST_PASSWORD", "")),
                pw=pw, environ={})[0]
    return t.opts


def connect(opts, db=DB):
    import pymysql

    kw = connect_kwargs(opts)
    kw["database"] = db
    kw["program_name"] = "mysqltop-test"
    kw["read_timeout"] = 60
    return pymysql.connect(**kw)


def run(c, sql):
    with c.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


@pytest.fixture(scope="module")
def db(opts):
    c = connect(opts, None)
    run(c, f"CREATE DATABASE IF NOT EXISTS {DB}")
    run(c, f"CREATE TABLE IF NOT EXISTS {DB}.hot (id INT PRIMARY KEY, v INT NOT NULL)")
    run(c, f"CREATE TABLE IF NOT EXISTS {DB}.meta (id INT PRIMARY KEY)")
    run(c, f"CREATE TABLE IF NOT EXISTS {DB}.pair (id INT PRIMARY KEY, v INT NOT NULL)")
    run(c, f"INSERT IGNORE INTO {DB}.hot VALUES (1, 0)")
    run(c, f"INSERT IGNORE INTO {DB}.pair VALUES (1, 0), (2, 0)")
    yield
    for (tid,) in run(c, f"SELECT ID FROM information_schema.PROCESSLIST WHERE DB = '{DB}'"):
        try:
            run(c, f"KILL {int(tid)}")
        except Exception:
            pass
    run(c, f"DROP DATABASE IF EXISTS {DB}")
    c.close()


def background(fn):
    out = {}

    def target():
        try:
            out["result"] = fn()
        except Exception as e:  # noqa: BLE001
            out["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, out


def wait_for(pred, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.3)
    return pred()


def test_every_mode_collects(opts, db):
    c = Collector(opts)
    try:
        for m in Mode:
            snap = c.collect(m, show_idle=True)
            assert snap.status["status"]["Uptime"]
            if m in (Mode.WAITS, Mode.IO, Mode.DIGESTS) and \
                    str(snap.status["vars"].get("performance_schema", "")).upper() == "OFF":
                continue
            assert snap.error is None, f"{m}: {snap.error}"
    finally:
        c.close()


def test_row_lock_chain_idle_txn_and_kill(opts, db):
    holder = connect(opts)
    run(holder, "BEGIN")
    run(holder, "UPDATE hot SET v = v + 1 WHERE id = 1")
    (holder_id,), = run(holder, "SELECT CONNECTION_ID()")
    waiter = connect(opts)
    run(waiter, "SET SESSION innodb_lock_wait_timeout = 30")
    (waiter_id,), = run(waiter, "SELECT CONNECTION_ID()")
    t, out = background(lambda: run(waiter, "UPDATE hot SET v = v + 1 WHERE id = 1"))
    c = Collector(opts)
    try:
        sessions = wait_for(lambda: [s for s in c.lock_sessions() if s.id == waiter_id and s.blocked_by])
        assert sessions, "waiter not seen in lock waits"
        assert sessions[0].blocked_by == holder_id and sessions[0].lock_kind == "row"
        assert "hot" in sessions[0].lock_object
        txns = c.collect(Mode.TRANSACTIONS).txns
        h = next(x for x in txns if x.thread == holder_id)
        assert h.idle
        assert any(x.thread == waiter_id and x.state == "LOCK WAIT" for x in txns)
        q = c.collect(Mode.QUERIES).sessions
        assert any(s.id == waiter_id and s.trx_state == "LOCK WAIT" for s in q)
        assert all(s.id != c.my_id for s in q)  # 자기 연결은 숨긴다
        # 원인 세션을 KILL하면 막혀 있던 UPDATE가 끝난다.
        assert "KILL" in c.kill(KillTarget(holder_id))
        t.join(15)
        assert not t.is_alive() and "error" not in out, out
    finally:
        c.close()
        for x in (holder, waiter):
            try:
                x.close()
            except Exception:
                pass


def test_metadata_lock_chain(opts, db):
    c = Collector(opts)
    probe = c.collect(Mode.LOCKS)
    if not c._mdl_ok:
        c.close()
        pytest.skip("performance_schema.metadata_locks not available")
    reader = connect(opts)
    run(reader, "BEGIN")
    run(reader, "SELECT * FROM meta")
    (reader_id,), = run(reader, "SELECT CONNECTION_ID()")
    alter = connect(opts)
    run(alter, "SET SESSION lock_wait_timeout = 30")
    (alter_id,), = run(alter, "SELECT CONNECTION_ID()")
    t, out = background(lambda: run(alter, "ALTER TABLE meta COMMENT = 'x'"))
    try:
        ps_on = str(probe.status["vars"].get("performance_schema", "")).upper() == "ON"
        found = wait_for(lambda: [s for s in c.lock_sessions() if s.id == alter_id and s.lock_kind == "MDL"])
        assert found, "ALTER waiting for the metadata lock is not shown"
        if found[0].blocked_by == 0:
            # 블로커를 알 수 없음: performance_schema OFF (MariaDB 기본) 또는 5.7의 MDL 계측 꺼짐
            assert not ps_on or str(probe.status["version"]).startswith("5.7")
            assert "unknown" in found[0].lock_data
        else:
            assert found[0].blocked_by == reader_id and found[0].lock_mode == "EXCLUSIVE"
        run(reader, "COMMIT")
        t.join(15)
        assert not t.is_alive() and "error" not in out, out
    finally:
        c.close()
        reader.close()
        alter.close()


def test_deadlock_detected(opts, db):
    a, b = connect(opts), connect(opts)
    run(a, "BEGIN")
    run(b, "BEGIN")
    run(a, "UPDATE pair SET v = v + 1 WHERE id = 1")
    run(b, "UPDATE pair SET v = v + 1 WHERE id = 2")
    t, out = background(lambda: run(a, "UPDATE pair SET v = v + 1 WHERE id = 2"))
    time.sleep(0.5)
    try:
        run(b, "UPDATE pair SET v = v + 1 WHERE id = 1")
    except Exception:
        pass
    t.join(10)
    for x in (a, b):
        try:
            run(x, "ROLLBACK")
        except Exception:
            pass
        x.close()
    c = Collector(opts)
    try:
        d = c.collect(Mode.DEADLOCK).deadlock
        assert d is not None and d.error is None and len(d.txns) == 2
        assert d.victim_no in (1, 2)
        assert any("pair" in x.holds or "pair" in x.waits for x in d.txns)
    finally:
        c.close()


def test_live_screens(opts, db):
    """실데이터로 모든 모드 화면을 그려 출력한다 (pytest -s로 보기)."""
    c = Collector(opts)
    app = App([SERVER], Mode.QUERIES, 1.0, True)
    try:
        for m in Mode:
            app.mode = m
            app.servers[0].apply(c.collect(m, True))
            if m in (Mode.STATUS, Mode.COMMANDS, Mode.WAITS, Mode.IO, Mode.BUFFERS):
                time.sleep(1)
                app.servers[0].apply(c.collect(m, True))
            buf = Buffer(180, 24)
            draw(app, buf, UiState())
            text = buf.text()
            assert m.title in text
            print(f"\n{text}")
    finally:
        c.close()

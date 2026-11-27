"""데모용 부하 생성기. mysqltop 화면(Q T L D C W I P U)에 보일 작업을 만든다.

    python scripts/loadgen.py -u root 127.0.0.1:3306        (비밀번호: MYSQL_PWD 또는 입력)
    python scripts/loadgen.py "mysql://root:pw@db1:3306" --duration 60 --drop

`mysqltop_demo` 데이터베이스를 만들고 그 안에서만 작업한다. 운영 서버에는 쓰지 말 것.
Ctrl-C로 중지. --drop을 주면 끝날 때 데이터베이스를 지운다.

만드는 작업 (사용자 이름은 접속 계정 그대로, 쿼리 주석에 역할이 붙는다):
  - writer   : insert / update 반복 (C, I, W 모드, redo 쓰기)
  - reader   : 인덱스 없는 컬럼으로 집계 반복 (P 모드 상위 쿼리, full scan)
  - blocker  : 행 락을 쥐고 몇 초씩 idle in transaction → 그 뒤에 막히는 waiter들 (L, T 모드)
  - deadlock : 두 세션이 서로 반대 순서로 행을 잠가 주기적으로 교착 상태를 만든다 (D 모드)
  - mdl      : 트랜잭션이 테이블을 읽은 채 쉬는 동안 ALTER TABLE이 메타데이터 락을 기다리고,
               그 뒤로 SELECT들이 줄을 선다 (L 모드의 MDL 체인)
  - slow     : 수 초 걸리는 쿼리 (Q 모드 Time 컬럼, k / x로 kill 해 보기)
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pymysql  # noqa: E402

from mysqltop.collector import ConnectOpts, connect_kwargs  # noqa: E402
from mysqltop.config import CliAuth, Config, resolve  # noqa: E402

DB = "mysqltop_demo"
stop = threading.Event()


def connect(base: ConnectOpts, db: str = DB):
    kw = connect_kwargs(ConnectOpts(**{**base.__dict__, "database": db}))
    kw["program_name"] = "loadgen"
    kw["read_timeout"] = 120
    return pymysql.connect(**kw)


def run(c, sql: str, args=None):
    with c.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def setup(base: ConnectOpts) -> None:
    c = connect(base, None)
    run(c, f"CREATE DATABASE IF NOT EXISTS {DB}")
    c.close()
    c = connect(base)
    run(c, """CREATE TABLE IF NOT EXISTS orders (
        id INT AUTO_INCREMENT PRIMARY KEY, customer INT NOT NULL, amount DECIMAL(10,2) NOT NULL,
        note VARCHAR(200) NULL, created DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    run(c, "CREATE TABLE IF NOT EXISTS hot (id INT PRIMARY KEY, v INT NOT NULL)")
    run(c, "CREATE TABLE IF NOT EXISTS pair (id INT PRIMARY KEY, v INT NOT NULL)")
    run(c, "CREATE TABLE IF NOT EXISTS meta (id INT PRIMARY KEY, v INT NOT NULL)")
    run(c, "INSERT IGNORE INTO hot VALUES (1, 0), (2, 0)")
    run(c, "INSERT IGNORE INTO pair VALUES (1, 0), (2, 0)")
    run(c, "INSERT IGNORE INTO meta VALUES (1, 0)")
    (count,), = run(c, "SELECT COUNT(*) FROM orders")
    if count < 20000:
        rows = [(random.randrange(1000), random.randrange(10000) / 100.0, "x" * random.randrange(50, 150))
                for _ in range(20000 - count)]
        with c.cursor() as cur:
            cur.executemany("INSERT INTO orders (customer, amount, note) VALUES (%s, %s, %s)", rows)
    c.close()


def loop(name: str, base: ConnectOpts, body) -> None:
    while not stop.is_set():
        try:
            c = connect(base)
            while not stop.is_set():
                body(c)
        except Exception as e:  # 연결이 kill되면 다시 접속한다
            if not stop.is_set():
                print(f"[{name}] {type(e).__name__}: {e}", file=sys.stderr)
                time.sleep(1)


def writer(c) -> None:
    run(c, "/* loadgen-writer */ INSERT INTO orders (customer, amount, note) VALUES (%s, %s, 'w')",
        (random.randrange(1000), random.randrange(10000) / 100.0))
    run(c, "/* loadgen-writer */ UPDATE orders SET amount = amount + 1 WHERE id = %s",
        (random.randrange(1, 20000),))
    time.sleep(0.01)


def reader(c) -> None:
    run(c, "/* loadgen-reader */ SELECT customer, SUM(amount) FROM orders WHERE note LIKE %s "
           "GROUP BY customer ORDER BY 2 DESC LIMIT 10", (f"%{random.choice('xyz')}%",))
    time.sleep(0.2)


def blocker(c) -> None:
    run(c, "BEGIN")
    run(c, "/* loadgen-blocker */ UPDATE hot SET v = v + 1 WHERE id = 1")
    stop.wait(random.uniform(5, 15))  # idle in transaction
    run(c, "COMMIT")
    stop.wait(2)


def waiter(c) -> None:
    try:
        run(c, "/* loadgen-waiter */ UPDATE hot SET v = v + 1 WHERE id = 1")
    except pymysql.err.OperationalError as e:
        if e.args[0] != 1205:  # lock wait timeout은 정상
            raise
    time.sleep(0.2)


def deadlocker(first: int, second: int):
    def body(c) -> None:
        try:
            run(c, "BEGIN")
            run(c, f"/* loadgen-deadlock */ UPDATE pair SET v = v + 1 WHERE id = {first}")
            time.sleep(0.5)
            run(c, f"/* loadgen-deadlock */ UPDATE pair SET v = v + 1 WHERE id = {second}")
            run(c, "COMMIT")
        except pymysql.err.OperationalError as e:
            if e.args[0] not in (1213, 1205):  # 교착 상태로 롤백된 쪽
                raise
            run(c, "ROLLBACK")
        stop.wait(random.uniform(10, 20))
    return body


def mdl_holder(c) -> None:
    run(c, "BEGIN")
    run(c, "/* loadgen-mdl */ SELECT * FROM meta")
    stop.wait(random.uniform(8, 12))  # SHARED_READ 메타데이터 락을 쥔 채 idle
    run(c, "COMMIT")
    stop.wait(15)


def mdl_alter(c) -> None:
    stop.wait(2)
    try:
        run(c, "SET SESSION lock_wait_timeout = 20")
        run(c, "/* loadgen-mdl */ ALTER TABLE meta COMMENT = %s", (f"t{random.randrange(1000)}",))
    except pymysql.err.OperationalError as e:
        if e.args[0] != 1205:
            raise
    stop.wait(20)


def mdl_reader(c) -> None:
    run(c, "SET SESSION lock_wait_timeout = 30")
    run(c, "/* loadgen-mdl */ SELECT COUNT(*) FROM meta")
    time.sleep(0.5)


def slow(c) -> None:
    run(c, "/* loadgen-slow */ SELECT SLEEP(%s)", (random.uniform(3, 8),))
    stop.wait(1)


def main() -> int:
    p = argparse.ArgumentParser(description="mysqltop demo load generator (test servers only)")
    p.add_argument("target", nargs="?", default=os.environ.get("MYSQL_HOST", "127.0.0.1"))
    p.add_argument("-u", "--user")
    p.add_argument("-p", "--password")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = until Ctrl-C)")
    p.add_argument("--drop", action="store_true", help=f"drop {DB} when finished")
    a = p.parse_args()
    t = resolve([a.target], [], Config(), CliAuth(user=a.user, password=a.password))[0]
    base = t.opts
    print(f"setting up {DB} on {base.where()} ...")
    setup(base)
    jobs = [("writer", writer)] * 3 + [("reader", reader)] * 2 + [("blocker", blocker)] + \
        [("waiter", waiter)] * 3 + [("deadlock", deadlocker(1, 2)), ("deadlock", deadlocker(2, 1))] + \
        [("mdl", mdl_holder), ("mdl", mdl_alter)] + [("mdl", mdl_reader)] * 2 + [("slow", slow)]
    threads = [threading.Thread(target=loop, args=(n, base, b), daemon=True) for n, b in jobs]
    for th in threads:
        th.start()
    print(f"{len(threads)} sessions running - Ctrl-C to stop")
    try:
        if a.duration:
            stop.wait(a.duration)
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    stop.set()
    print("stopping ...")
    if a.drop:
        c = connect(base, None)
        # 남은 부하 세션을 끊고 지운다.
        for (tid,) in run(c, "SELECT ID FROM information_schema.PROCESSLIST WHERE DB = %s", (DB,)):
            try:
                run(c, f"KILL {int(tid)}")
            except Exception:
                pass
        run(c, f"DROP DATABASE IF EXISTS {DB}")
        print(f"dropped {DB}")
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

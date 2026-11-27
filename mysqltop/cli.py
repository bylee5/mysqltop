"""mysqltop — innotop 스타일의 MySQL / MariaDB 실시간 모니터. CLI 진입점과 batch 모드."""

from __future__ import annotations

import argparse
import datetime as _dt
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import List, Optional, Tuple

from . import __version__, config, views
from .app import App
from .collector import SSL_MODES, CollectError, Collector
from .model import Mode

MODE_KEYS = " ".join(m.key for m in Mode)

EPILOG = """\
MODES: Q query list, T InnoDB transactions, L lock waits (row + metadata),
       D latest deadlock, C command summary, W wait events, S status over time,
       B InnoDB buffers, I file I/O, R replication, P top queries (digest),
       O schemas, U users, A all servers

SERVERS: a target is a server address, or a server / group name from the config file
  (~/.mysqltop.ini, or --config / MYSQLTOP_CONFIG). See --list.
  address:  [user@]host[:port]   |   [user@]/path/to/mysqld.sock
            mysql://[user[:password]@]host[:port][/database][?ssl-mode=REQUIRED&ssl-ca=PATH]
  Without a user name, the config / my.cnf user or your OS login name is used (like mysql).

PASSWORDS are never read from the config file. Lookup order:
  -p, password_env, MYSQLTOP_PASSWORD_<NAME>, MYSQL_PWD, keyring, my.cnf [client], prompt

EXAMPLES:
  mysqltop                                    (MYSQL_HOST or localhost)
  mysqltop -u monitor db1                     (password from env / my.cnf / prompt)
  mysqltop monitor@db1:3307
  mysqltop root@/var/run/mysqld/mysqld.sock
  mysqltop prod-db1                           (name from the config file)
  mysqltop -g prod                            (every server in group prod)
  mysqltop db1 --expand                       (also its replicas / Group Replication members)
  mysqltop db1 db2 db3                        (press n / w to switch, A for overview)
  mysqltop -b -m S -c 10 -i 1                 (vmstat-like batch output)
  mysqltop -b -m A -g prod -c 0 -i 10         (all servers, every 10s)
"""


def _mode(s: str) -> Mode:
    if len(s) != 1:
        raise argparse.ArgumentTypeError(f"mode is a single letter: {MODE_KEYS}")
    m = Mode.from_key(s)
    if m is None:
        raise argparse.ArgumentTypeError(f"unknown mode '{s}'")
    return m


def _ssl(s: str) -> str:
    v = s.strip().upper().replace("-", "_")
    if v not in SSL_MODES:
        raise argparse.ArgumentTypeError(f"--ssl-mode must be one of {', '.join(SSL_MODES)}")
    return v


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mysqltop",
        description="innotop-style real-time monitor for MySQL and MariaDB",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "targets",
        nargs="*",
        metavar="TARGET",
        help="server address, or server / group name from the config file "
        "[default: config 'default', env MYSQL_HOST, or localhost]",
    )
    p.add_argument("-g", "--group", action="append", default=[], help="monitor every server in a config group (repeatable)")
    p.add_argument("--config", help="config file (default ~/.mysqltop.ini or env MYSQLTOP_CONFIG)")
    p.add_argument("--list", action="store_true", help="list servers from the config file and exit")
    p.add_argument("--expand", action="store_true",
                   help="also monitor the replication topology (Group Replication members, or replicas from SHOW REPLICAS)")
    p.add_argument("-i", "--interval", type=float, help="refresh interval in seconds (default 2)")
    p.add_argument("-m", "--mode", type=_mode, help=f"start mode: {MODE_KEYS} (default Q; A for several servers)")
    p.add_argument("-u", "--user", help="MySQL user (overrides the address / config)")
    p.add_argument("-p", "--password", help="password (overrides everything else; prefer MYSQL_PWD or the prompt)")
    p.add_argument("--ask-pass", action="store_true", help="always prompt for the password")
    p.add_argument("-P", "--port", type=int, help="TCP port (default 3306, or MYSQL_TCP_PORT)")
    p.add_argument("-S", "--socket", help="unix socket file")
    p.add_argument("-D", "--database", help="default database (not needed for monitoring)")
    p.add_argument("--ssl-mode", type=_ssl, help="DISABLED, PREFERRED (default), REQUIRED, VERIFY_CA, VERIFY_IDENTITY")
    p.add_argument("--ssl-ca", help="CA certificate file (PEM)")
    p.add_argument("--ssl-cert", help="client certificate file (PEM)")
    p.add_argument("--ssl-key", help="client private key file (PEM)")
    p.add_argument("--defaults-file", help="my.cnf to read [client] user / password from (default ~/.my.cnf)")
    p.add_argument("--idle", action="store_true", default=None, help="start with sleeping / system threads shown")
    p.add_argument("-b", "--batch", action="store_true", help="non-interactive mode: tab-separated output instead of the TUI")
    p.add_argument("-c", "--count", type=int, default=1, help="batch iterations (0 = forever, default 1)")
    p.add_argument("-V", "--version", action="version", version=f"mysqltop {__version__}")
    return p


def friendly_error(server: str, e: BaseException) -> str:
    """흔한 접속 실패를 짧고 조치 가능한 메시지로 바꾼다."""
    msg = str(e)
    low = msg.lower()
    if "(1045)" in msg or "access denied" in low:
        return (
            f"{server}: access denied ({msg}).\n"
            "  Check the user / password:\n"
            "    mysqltop -u USER HOST            (password from MYSQL_PWD, ~/.my.cnf or the prompt)\n"
            "    or set user / password_env for the server in ~/.mysqltop.ini"
        )
    if "(1130)" in msg or "is not allowed to connect" in low:
        return (
            f"{server}: this client host is not allowed ({msg}).\n"
            "  Create the account for your client address, e.g. CREATE USER 'monitor'@'10.%' …"
        )
    if "cryptography" in low or "(2061)" in msg or "caching_sha2" in low or "sha256_password" in low:
        return (
            f"{server}: authentication needs TLS or RSA ({msg}).\n"
            "  Use TLS (do not pass --ssl-mode DISABLED), or install the 'cryptography' package\n"
            "  (pip install \"mysqltop[rsa]\") so caching_sha2_password can use RSA."
        )
    if "ssl" in low or "certificate" in low or "tls" in low:
        return (
            f"{server}: TLS problem ({msg}).\n"
            "  For self-signed certificates use --ssl-mode REQUIRED (no verification) or give --ssl-ca;\n"
            "  --ssl-mode DISABLED turns TLS off."
        )
    if ("(2003)" in msg or "(2002)" in msg or "(2013)" in msg or "timed out" in low
            or "can't connect" in low or "connection refused" in low or "cannot connect" in low):
        return (
            f"{server}: cannot connect ({msg}).\n"
            "  Check host / port (-P) / socket (-S), firewall and that mysqld listens on that address\n"
            "  (bind_address, skip_networking)."
        )
    if "(1227)" in msg or "(1142)" in msg:
        return (
            f"{server}: not authorized ({msg}).\n"
            "  The monitoring user needs PROCESS, REPLICATION CLIENT and SELECT on performance_schema."
        )
    return f"cannot query {server}: {msg}"


def open_targets(targets: List[config.Target], warn=None) -> List[Tuple[str, Collector]]:
    """접속 대상마다 수집기를 만들고, expand 대상은 복제 토폴로지로 펼친다.
    토폴로지 탐색에 실패하면 경고하고 시드 서버만 쓴다."""
    warn = warn or (lambda m: print(f"warning: {m}", file=sys.stderr))
    out: List[Tuple[str, Collector]] = []
    for t in targets:
        seed = Collector(t.opts)
        if not t.expand:
            out.append((t.label, seed))
            continue
        try:
            kind, found = seed.discover()
        except CollectError as e:
            warn(f"{t.label}: cannot discover the replication topology ({e}); monitoring the seed only")
            out.append((t.label, seed))
            continue
        if not found:
            warn(f"{t.label}: no Group Replication members or registered replicas found "
                 "(replicas need report_host); monitoring it directly")
            out.append((t.label, seed))
            continue
        if kind == "replicas":
            # SHOW REPLICAS는 복제본만 돌려준다: 소스(시드)도 함께 본다.
            out.append((t.label, seed))
        else:  # Group Replication 멤버 목록에는 시드도 들어 있다
            seed.close()
        for h, p in found:
            out.append((f"{t.label}/{h}:{p}", Collector(replace(t.opts, host=h, port=p, socket=None))))
    # 같은 대상이 여러 번 들어 있으면 한 번만 본다.
    seen, unique = set(), []
    for name, c in out:
        if name in seen:
            c.close()
            continue
        seen.add(name)
        unique.append((name, c))
    return unique


def _needs_baseline(mode: Mode) -> bool:
    return mode in (Mode.STATUS, Mode.COMMANDS, Mode.WAITS, Mode.BUFFERS, Mode.IO, Mode.DIGESTS, Mode.LOCKS)


def run_batch(collector: Collector, name: str, mode: Mode, interval: float, count: int, idle: bool) -> None:
    """innotop의 비대화형 모드: 탭 구분 출력을 `count`회 반복한다."""
    app = App([name], mode, interval, idle)
    out = sys.stdout
    wait = max(interval, 5.0) if mode is Mode.DIGESTS else interval
    # 초당 값을 쓰는 모드는 기준 샘플이 먼저 필요하다.
    if _needs_baseline(mode):
        app.servers[0].apply(collector.collect(mode, idle))
        time.sleep(wait)
    i = 0
    while True:
        app.servers[0].apply(collector.collect(mode, idle))
        table = app.table()
        if mode is Mode.STATUS:
            # vmstat 스타일: 헤더는 한 번만, 이후 샘플마다 한 줄.
            table.rows = table.rows[:1]
            out.write(views.to_tsv(table, i == 0))
        else:
            if i > 0:
                out.write("\n")
            out.write(f"# {_dt.datetime.now():%Y-%m-%d %H:%M:%S} {name} — {table.title}\n")
            out.write(views.to_tsv(table, True))
        out.flush()
        i += 1
        if count and i >= count:
            return
        time.sleep(wait)


def run_batch_overview(collectors: List[Collector], names: List[str], interval: float, count: int) -> None:
    """A 모드 batch: 모든 서버를 동시에 수집해 서버마다 한 줄씩 출력한다.
    응답하지 않는 서버는 Status 컬럼에 DOWN으로 나온다."""
    app = App(names, Mode.OVERVIEW, interval, False)
    out = sys.stdout

    def sample(pool: ThreadPoolExecutor) -> None:
        def one(c: Collector):
            try:
                return c.collect(Mode.OVERVIEW)
            except CollectError as e:
                return e

        for st, res in zip(app.servers, pool.map(one, collectors)):
            if isinstance(res, CollectError):
                st.error = str(res)
            else:
                st.apply(res)

    with ThreadPoolExecutor(max_workers=min(32, len(collectors))) as pool:
        sample(pool)  # 초당 값의 기준 샘플
        time.sleep(interval)
        i = 0
        while True:
            sample(pool)
            table = app.table()
            if i > 0:
                out.write("\n")
            out.write(f"# {_dt.datetime.now():%Y-%m-%d %H:%M:%S} — {views.overview_header(app.servers)[0]}\n")
            out.write(views.to_tsv(table, True))
            out.flush()
            i += 1
            if count and i >= count:
                return
            time.sleep(interval)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.list:
        print(config.describe(cfg))
        return 0

    interval = args.interval if args.interval is not None else (cfg.interval or 2.0)
    if not 0.1 <= interval <= 3600.0:
        print("error: --interval must be between 0.1 and 3600 seconds", file=sys.stderr)
        return 2
    if args.count < 0:
        print("error: --count must be 0 or more", file=sys.stderr)
        return 2
    idle = args.idle if args.idle is not None else bool(cfg.idle)

    cli = config.CliAuth(
        user=args.user, password=args.password, ask_password=args.ask_pass, port=args.port,
        socket=args.socket, database=args.database, ssl_mode=args.ssl_mode, ssl_ca=args.ssl_ca,
        ssl_cert=args.ssl_cert, ssl_key=args.ssl_key, defaults_file=args.defaults_file,
        expand=args.expand,
    )
    try:
        targets = config.resolve(args.targets, args.group, cfg, cli)
        opened = open_targets(targets)
    except config.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except CollectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):  # 비밀번호 입력 중 취소
        return 130
    names = [n for n, _ in opened]
    collectors = [c for _, c in opened]

    mode = args.mode or cfg.mode or (Mode.OVERVIEW if len(collectors) > 1 else Mode.QUERIES)

    # 서버가 하나뿐이면 접속할 수 없을 때 명확한 메시지와 함께 바로 종료한다.
    # 여러 대일 때는 죽은 서버가 있어도 시작하고, 화면에 DOWN으로 표시한 뒤 계속 재시도한다.
    if len(collectors) == 1 or (args.batch and mode is not Mode.OVERVIEW):
        try:
            collectors[0].server_status()
        except CollectError as e:
            print(f"error: {friendly_error(names[0], e)}", file=sys.stderr)
            for c in collectors:
                c.close()
            return 1

    try:
        if args.batch:
            try:
                # 파이프/파일로 보낼 때는 로캘 코드페이지(예: cp949) 대신 UTF-8로 쓴다.
                if sys.stdout.isatty():
                    sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
                else:
                    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
            except (AttributeError, ValueError):
                pass
            if mode is Mode.OVERVIEW:
                run_batch_overview(collectors, names, interval, args.count)
            else:
                if len(collectors) > 1:
                    print(f"note: batch mode {mode.key} shows the first server only ({names[0]}); "
                          "use -m A for all servers", file=sys.stderr)
                run_batch(collectors[0], names[0], mode, interval, args.count, idle)
        else:
            from .ui import run_tui  # curses는 TUI에서만 필요하다

            run_tui(collectors, names, mode, interval, idle)
    except CollectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # 예: mysqltop -b ... | head
        return 0
    finally:
        for c in collectors:
            c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

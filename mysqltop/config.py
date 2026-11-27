"""서버 목록 설정 파일(~/.mysqltop.ini)과 접속 대상·인증 정보 결정.

    [defaults]
    interval = 2
    user = monitor
    default = prod            ; 인자 없이 실행했을 때 접속할 서버 또는 그룹

    [server:prod-db1]
    server = db1.example.com:3306
    groups = prod
    expand = yes              ; 복제 토폴로지(GR 멤버 / 복제본)를 찾아 서버마다 따로 접속

접속 대상 문법 (CLI 인자와 설정 파일의 server 값):

    [user@]host[:port]
    [user@]/path/to/mysqld.sock
    mysql://[user[:password]@]host[:port][/database][?ssl-mode=REQUIRED&ssl-ca=…&socket=…]

비밀번호는 설정 파일에서 읽지 않는다. 찾는 순서:
  -p  >  password_env로 지정한 환경변수  >  MYSQLTOP_PASSWORD_<NAME>
      >  [defaults] password_env  >  MYSQL_PWD  >  OS 키체인(keyring, 선택)
      >  my.cnf의 [client] password (defaults_file, 없으면 ~/.my.cnf)  >  터미널에서 입력
"""

from __future__ import annotations

import configparser
import getpass
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote

from .collector import SSL_MODES, ConnectOpts
from .model import Mode

KEYRING_SERVICE = "mysqltop"
DEFAULT_PORT = 3306
_COMMON_KEYS = {"user", "password_env", "ssl_mode", "ssl_ca", "ssl_cert", "ssl_key", "defaults_file", "expand"}
_SERVER_KEYS = _COMMON_KEYS | {"server", "groups", "database"}
_DEFAULT_KEYS = _COMMON_KEYS | {"interval", "mode", "idle", "default"}


class ConfigError(Exception):
    pass


def default_path() -> Path:
    env = os.environ.get("MYSQLTOP_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".mysqltop.ini"


def _bool(v: str, where: str) -> bool:
    s = v.strip().lower()
    if s in ("1", "true", "yes", "on", "replicas", "topology"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ConfigError(f"{where}: expected yes/no, got {v!r}")


def _ssl_mode(v: Optional[str], where: str) -> Optional[str]:
    if v is None or not v.strip():
        return None
    s = v.strip().upper().replace("-", "_")
    if s not in SSL_MODES:
        raise ConfigError(f"{where}: ssl_mode must be one of {', '.join(SSL_MODES)}")
    return s


def _list(v: str) -> List[str]:
    return [x.strip() for x in re.split(r"[,\s]+", v) if x.strip()]


# --- 접속 대상 문법 -------------------------------------------------------------


@dataclass
class Address:
    """접속 대상 문자열을 해석한 결과."""

    host: str = "localhost"
    port: int = DEFAULT_PORT
    socket: Optional[str] = None
    user: Optional[str] = None
    password: Optional[str] = None
    database: Optional[str] = None
    ssl_mode: Optional[str] = None
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None

    def label(self) -> str:
        if self.socket:
            return self.socket
        return self.host if self.port == DEFAULT_PORT else f"{self.host}:{self.port}"


def _port(v: str, spec: str) -> int:
    if not v.isdigit() or not 0 < int(v) < 65536:
        raise ConfigError(f"invalid port {v!r} in {mask_address(spec)}")
    return int(v)


def _hostport(hostpart: str, spec: str) -> Tuple[str, int]:
    """host, host:port, [IPv6]:port, IPv6 → (host, port)."""
    if hostpart.startswith("["):
        m = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", hostpart)
        if not m:
            raise ConfigError(f"invalid address {mask_address(spec)}")
        return m.group(1), _port(m.group(2), spec) if m.group(2) else DEFAULT_PORT
    if hostpart.count(":") == 1:
        host, port = hostpart.split(":")
        return host or "localhost", _port(port, spec)
    return hostpart, DEFAULT_PORT  # 이름, IPv4, 또는 포트 없는 IPv6


def _is_socket(s: str) -> bool:
    return s.startswith("/") or s.endswith(".sock")


def parse_address(spec: str) -> Address:
    spec = spec.strip()
    m = re.match(r"^(mysql|mariadb)://(.*)$", spec, re.I)
    if not m:
        user = None
        if "@" in spec:
            user, spec = spec.rsplit("@", 1)
            user = user or None
        if not spec:
            raise ConfigError("empty server address")
        if _is_socket(spec):
            return Address(socket=spec, user=user)
        host, port = _hostport(spec, spec)
        return Address(host=host, port=port, user=user)

    rest = m.group(2)
    rest, _, query = rest.partition("?")
    userinfo, at, hostpath = rest.rpartition("@")
    if not at:
        hostpath, userinfo = rest, ""
    hostpart, _, db = hostpath.partition("/")
    a = Address(database=unquote(db) or None)
    if hostpart:
        a.host, a.port = _hostport(unquote(hostpart), spec)
    if userinfo:
        u, sep, pw = userinfo.partition(":")
        a.user = unquote(u) or None
        a.password = unquote(pw) if sep else None
    for k, v in parse_qsl(query, keep_blank_values=True):
        lk = k.lower().replace("-", "_")
        if lk in ("ssl_mode", "sslmode"):
            a.ssl_mode = _ssl_mode(v, k)
        elif lk == "ssl_ca":
            a.ssl_ca = v
        elif lk == "ssl_cert":
            a.ssl_cert = v
        elif lk == "ssl_key":
            a.ssl_key = v
        elif lk in ("socket", "unix_socket"):
            a.socket = v
        elif lk == "database":
            a.database = v
        else:
            raise ConfigError(f"unknown URI option {k!r} (ssl-mode, ssl-ca, ssl-cert, ssl-key, socket, database)")
    if not hostpart and not a.socket:
        raise ConfigError(f"missing host in {mask_address(spec)}")
    return a


def mask_address(spec: str) -> str:
    """에러 메시지에 비밀번호가 찍히지 않도록 URI의 인증 정보를 가린다."""
    return re.sub(r"((?:mysql|mariadb)://[^:@/]*):[^@/]*@", r"\1:***@", spec, flags=re.I)


# --- my.cnf ---------------------------------------------------------------------


def read_mycnf(path: Optional[str]) -> Dict[str, str]:
    """my.cnf의 [client] (그다음 [mysql]) 그룹. 없거나 읽을 수 없으면 빈 dict."""
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    cp = configparser.RawConfigParser(allow_no_value=True, strict=False, inline_comment_prefixes=("#", ";"))
    try:
        text = "\n".join(
            ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
            if not ln.lstrip().startswith("!")  # !include, !includedir
        )
        cp.read_string(text)
    except (OSError, configparser.Error):
        return {}
    out: Dict[str, str] = {}
    for sec in ("mysql", "client"):  # [client]가 우선
        if cp.has_section(sec):
            for k, v in cp.items(sec):
                if v is None:
                    continue
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                out[k.replace("-", "_")] = v
    return out


def default_mycnf() -> Optional[str]:
    p = Path.home() / ".my.cnf"
    return str(p) if p.is_file() else None


# --- 설정 파일 ------------------------------------------------------------------


@dataclass
class ServerDef:
    name: str
    server: str
    groups: List[str] = field(default_factory=list)
    user: Optional[str] = None
    password_env: Optional[str] = None
    database: Optional[str] = None
    ssl_mode: Optional[str] = None
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    defaults_file: Optional[str] = None
    expand: Optional[bool] = None


@dataclass
class Config:
    path: Optional[Path] = None
    servers: Dict[str, ServerDef] = field(default_factory=dict)  # 파일에 적힌 순서
    interval: Optional[float] = None
    mode: Optional[Mode] = None
    idle: Optional[bool] = None
    user: Optional[str] = None
    password_env: Optional[str] = None
    ssl_mode: Optional[str] = None
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    defaults_file: Optional[str] = None
    default: List[str] = field(default_factory=list)
    expand: bool = False

    def groups(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for s in self.servers.values():
            for g in s.groups:
                out.setdefault(g, []).append(s.name)
        return out


def load(path: Optional[str] = None) -> Config:
    """설정 파일을 읽는다. 경로를 명시하지 않았고 기본 파일이 없으면 빈 설정."""
    p = Path(path).expanduser() if path else default_path()
    if not p.exists():
        if path or os.environ.get("MYSQLTOP_CONFIG"):
            raise ConfigError(f"config file not found: {p}")
        return Config()
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";", "#"))
    try:
        with open(p, encoding="utf-8") as f:
            cp.read_file(f)
    except (OSError, configparser.Error) as e:
        raise ConfigError(f"{p}: {e}") from e

    cfg = Config(path=p)
    for sec in cp.sections():
        items = dict(cp.items(sec))
        where = f"{p} [{sec}]"
        if "password" in items or "pwd" in items:
            raise ConfigError(
                f"{where}: passwords are not read from the config file — use password_env, "
                "MYSQLTOP_PASSWORD_<NAME>, MYSQL_PWD, keyring, a my.cnf (defaults_file) or the prompt"
            )
        if sec == "defaults":
            unknown = set(items) - _DEFAULT_KEYS
            if unknown:
                raise ConfigError(f"{where}: unknown key(s): {', '.join(sorted(unknown))}")
            if "interval" in items:
                try:
                    cfg.interval = float(items["interval"])
                except ValueError:
                    raise ConfigError(f"{where}: interval must be a number") from None
            if "mode" in items:
                cfg.mode = Mode.from_key(items["mode"].strip())
                if cfg.mode is None:
                    raise ConfigError(f"{where}: unknown mode {items['mode']!r}")
            if "idle" in items:
                cfg.idle = _bool(items["idle"], f"{where} idle")
            if "expand" in items:
                cfg.expand = _bool(items["expand"], f"{where} expand")
            cfg.ssl_mode = _ssl_mode(items.get("ssl_mode"), f"{where} ssl_mode")
            cfg.ssl_ca = items.get("ssl_ca") or None
            cfg.ssl_cert = items.get("ssl_cert") or None
            cfg.ssl_key = items.get("ssl_key") or None
            cfg.defaults_file = items.get("defaults_file") or None
            cfg.user = items.get("user") or None
            cfg.password_env = items.get("password_env") or None
            cfg.default = _list(items.get("default", ""))
        elif sec.startswith("server:"):
            name = sec[len("server:"):].strip()
            if not name or "://" in name or "@" in name:
                raise ConfigError(f"{where}: invalid server name")
            unknown = set(items) - _SERVER_KEYS
            if unknown:
                raise ConfigError(f"{where}: unknown key(s): {', '.join(sorted(unknown))}")
            server = items.get("server", "").strip()
            if not server:
                raise ConfigError(f"{where}: 'server' is required (host, host:port or a socket path)")
            if re.match(r"^(mysql|mariadb)://[^/@]*:[^/@]*@", server, re.I):
                raise ConfigError(f"{where}: passwords are not read from the config file")
            try:
                parse_address(server)
            except ConfigError as e:
                raise ConfigError(f"{where}: {e}") from None
            cfg.servers[name] = ServerDef(
                name=name,
                server=server,
                groups=_list(items.get("groups", "")),
                user=items.get("user") or None,
                password_env=items.get("password_env") or None,
                database=items.get("database") or None,
                ssl_mode=_ssl_mode(items.get("ssl_mode"), f"{where} ssl_mode"),
                ssl_ca=items.get("ssl_ca") or None,
                ssl_cert=items.get("ssl_cert") or None,
                ssl_key=items.get("ssl_key") or None,
                defaults_file=items.get("defaults_file") or None,
                expand=_bool(items["expand"], f"{where} expand") if "expand" in items else None,
            )
        else:
            raise ConfigError(f"{p}: unknown section [{sec}] (use [defaults] or [server:NAME])")
    return cfg


def describe(cfg: Config) -> str:
    """--list 출력."""
    if not cfg.servers:
        where = cfg.path or default_path()
        return f"no servers configured ({where} not found or empty)"
    rows = [("NAME", "GROUPS", "USER", "EXPAND", "SERVER")]
    for s in cfg.servers.values():
        try:
            addr_user = parse_address(s.server).user
        except ConfigError:
            addr_user = None
        exp = s.expand if s.expand is not None else cfg.expand
        user = addr_user or s.user or cfg.user
        rows.append((s.name, ",".join(s.groups), user or "(default)",
                     "topology" if exp else "", mask_address(s.server)))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r[:4], widths)) + "  " + r[4] for r in rows]
    lines.append(f"\n({cfg.path})")
    return "\n".join(lines)


# --- 접속 대상 결정 ------------------------------------------------------------


@dataclass
class Target:
    label: str
    opts: ConnectOpts
    expand: bool = False


@dataclass
class CliAuth:
    user: Optional[str] = None
    password: Optional[str] = None
    ask_password: bool = False
    port: Optional[int] = None
    socket: Optional[str] = None
    database: Optional[str] = None
    ssl_mode: Optional[str] = None
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    defaults_file: Optional[str] = None
    expand: bool = False


def env_name(name: str) -> str:
    return "MYSQLTOP_PASSWORD_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def os_user() -> str:
    """mysql 클라이언트처럼 사용자 이름이 없으면 OS 로그인 이름을 쓴다."""
    try:
        return getpass.getuser() or "root"
    except Exception:
        return "root"


def _keyring(key: str, user: str) -> Optional[str]:
    try:
        import keyring  # 선택 의존성
    except ImportError:
        return None
    try:
        # 서버 이름별 항목이 먼저, 없으면 사용자 이름별 항목
        return keyring.get_password(KEYRING_SERVICE, key) or keyring.get_password(KEYRING_SERVICE, user)
    except Exception:
        return None


class PasswordSource:
    """비밀번호를 찾는다. 같은 사용자에 대해서는 한 번만 묻는다."""

    def __init__(self, prompt: Optional[Callable[[str], str]] = None,
                 environ: Optional[Dict[str, str]] = None, use_keyring: bool = True):
        self._environ = os.environ if environ is None else environ
        self._prompt = prompt
        self._asked: Dict[str, str] = {}
        self._use_keyring = use_keyring

    def find(self, key: str, user: str, envs: List[str], mycnf: Dict[str, str],
             force_prompt: bool = False, environ: Optional[Dict[str, str]] = None) -> Optional[str]:
        env = self._environ if environ is None else environ
        if not force_prompt:
            for e in envs:
                v = env.get(e)
                if v:
                    return v
        if user in self._asked:
            return self._asked[user]
        if not force_prompt:
            if self._use_keyring:
                v = _keyring(key, user)
                if v:
                    return v
            if "password" in mycnf and mycnf.get("user", user) == user:
                return mycnf["password"]
        prompt = self._prompt
        if prompt is None and sys.stdin.isatty():
            prompt = getpass.getpass
        if prompt is None:
            return None
        v = prompt(f"password for {user} ({key}): ")
        self._asked[user] = v
        return v


def _first(*vals):
    return next((v for v in vals if v is not None and v != ""), None)


def _target(label: str, spec: str, sd: Optional[ServerDef], cfg: Config,
            cli: CliAuth, pw: PasswordSource, env: Dict[str, str]) -> Target:
    a = parse_address(spec)
    defaults_file = _first(cli.defaults_file, sd.defaults_file if sd else None, cfg.defaults_file)
    mycnf = read_mycnf(defaults_file or default_mycnf())
    user = _first(cli.user, a.user, sd.user if sd else None, cfg.user, mycnf.get("user"),
                  env.get("MYSQL_USER")) or os_user()
    password = cli.password
    if password is None and a.password is not None and user == a.user:
        password = a.password
    if password is None:
        envs = []
        if sd and sd.password_env:
            envs.append(sd.password_env)
        if sd:
            envs.append(env_name(sd.name))
        if cfg.password_env:
            envs.append(cfg.password_env)
        envs.append("MYSQL_PWD")
        password = pw.find(sd.name if sd else a.label(), user, envs, mycnf, cli.ask_password, env)
    socket = _first(cli.socket, a.socket)
    port = a.port
    if cli.port is not None:
        port = cli.port
    elif port == DEFAULT_PORT and not a.socket and env.get("MYSQL_TCP_PORT", "").isdigit():
        port = int(env["MYSQL_TCP_PORT"])
    opts = ConnectOpts(
        host=a.host,
        port=port,
        socket=socket,
        user=user,
        password=password,
        database=_first(cli.database, a.database, sd.database if sd else None),
        ssl_mode=_first(cli.ssl_mode, a.ssl_mode, sd.ssl_mode if sd else None, cfg.ssl_mode),
        ssl_ca=_first(cli.ssl_ca, a.ssl_ca, sd.ssl_ca if sd else None, cfg.ssl_ca),
        ssl_cert=_first(cli.ssl_cert, a.ssl_cert, sd.ssl_cert if sd else None, cfg.ssl_cert),
        ssl_key=_first(cli.ssl_key, a.ssl_key, sd.ssl_key if sd else None, cfg.ssl_key),
        defaults_file=defaults_file,
    )
    expand = cli.expand or (sd.expand if sd and sd.expand is not None else cfg.expand)
    return Target(label, opts, expand)


def resolve(names: List[str], groups: List[str], cfg: Config, cli: CliAuth,
            pw: Optional[PasswordSource] = None, environ: Optional[Dict[str, str]] = None) -> List[Target]:
    """CLI 인자(서버 이름 · 그룹 이름 · 주소)와 -g 그룹을 접속 대상 목록으로 바꾼다.
    설정에 없는 이름은 호스트 주소로 본다."""
    env = os.environ if environ is None else environ
    pw = pw or PasswordSource(environ=env)
    all_groups = cfg.groups()
    picked: List[Tuple[str, str, Optional[ServerDef]]] = []  # (표시 이름, 주소, 설정)

    def add_name(n: str, strict: bool) -> None:
        if n in cfg.servers:
            sd = cfg.servers[n]
            picked.append((n, sd.server, sd))
        elif n in all_groups:
            picked.extend((m, cfg.servers[m].server, cfg.servers[m]) for m in all_groups[n])
        elif strict:
            known = ", ".join(list(cfg.servers) + [f"@{g}" for g in all_groups]) or "none"
            raise ConfigError(f"unknown server or group '{n}' (configured: {known}; see --list)")
        else:
            picked.append((parse_address(n).label(), n, None))

    for n in names:
        if n.startswith("@"):
            add_name(n[1:], strict=True)
        else:
            add_name(n, strict=False)
    for g in groups:
        if g not in all_groups:
            raise ConfigError(f"unknown group '{g}' (groups: {', '.join(all_groups) or 'none'})")
        add_name(g, strict=True)
    if not picked:
        if cfg.default:
            for n in cfg.default:
                add_name(n, strict=True)
        else:
            add_name(env.get("MYSQL_HOST", "localhost"), strict=False)

    seen = set()
    out = []
    for label, spec, sd in picked:
        if (label, spec) in seen:
            continue
        seen.add((label, spec))
        out.append(_target(label, spec, sd, cfg, cli, pw, env))
    return out

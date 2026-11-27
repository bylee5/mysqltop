import pytest

from mysqltop import config
from mysqltop.collector import ConnectOpts, connect_kwargs
from mysqltop.config import CliAuth, ConfigError, PasswordSource, parse_address, read_mycnf, resolve
from mysqltop.model import Mode


def test_parse_address_forms():
    a = parse_address("db1")
    assert (a.host, a.port, a.user, a.socket) == ("db1", 3306, None, None)
    a = parse_address("monitor@db1:3307")
    assert (a.host, a.port, a.user) == ("db1", 3307, "monitor")
    a = parse_address("root@/var/run/mysqld/mysqld.sock")
    assert (a.socket, a.user) == ("/var/run/mysqld/mysqld.sock", "root")
    a = parse_address("[::1]:3310")
    assert (a.host, a.port) == ("::1", 3310)
    assert parse_address("fe80::1").host == "fe80::1"
    a = parse_address("mysql://u:p%40ss@db2:3308/shop?ssl-mode=required&ssl-ca=/ca.pem")
    assert (a.user, a.password, a.host, a.port, a.database, a.ssl_mode, a.ssl_ca) == (
        "u", "p@ss", "db2", 3308, "shop", "REQUIRED", "/ca.pem")
    a = parse_address("mysql://root@/?socket=/tmp/mysql.sock")
    assert a.socket == "/tmp/mysql.sock"
    with pytest.raises(ConfigError):
        parse_address("db1:notaport")
    with pytest.raises(ConfigError):
        parse_address("mysql://db1?bogus=1")
    assert config.mask_address("mysql://u:secret@h") == "mysql://u:***@h"


def write(tmp_path, text):
    p = tmp_path / "mysqltop.ini"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_load_and_resolve(tmp_path):
    path = write(tmp_path, """
[defaults]
interval = 3
mode = l
user = monitor
ssl_mode = required
default = prod

[server:db1]
server = db1.example.com:3307
groups = prod, web
password_env = DB1_PW

[server:db2]
server = admin@db2
groups = prod
expand = yes
""")
    cfg = config.load(path)
    assert cfg.interval == 3.0 and cfg.mode is Mode.LOCKS and cfg.default == ["prod"]
    assert cfg.groups() == {"prod": ["db1", "db2"], "web": ["db1"]}
    pw = PasswordSource(prompt=lambda _: "typed", environ={}, use_keyring=False)
    env = {"DB1_PW": "s1", "MYSQLTOP_PASSWORD_DB2": "s2"}
    ts = resolve([], [], cfg, CliAuth(), pw=pw, environ=env)
    assert [t.label for t in ts] == ["db1", "db2"]
    t1, t2 = ts
    assert (t1.opts.host, t1.opts.port, t1.opts.user, t1.opts.password, t1.opts.ssl_mode) == (
        "db1.example.com", 3307, "monitor", "s1", "REQUIRED")
    assert (t2.opts.user, t2.opts.password, t2.expand) == ("admin", "s2", True)
    # 설정에 없는 이름은 주소로
    t = resolve(["other:3310"], [], cfg, CliAuth(user="x", password="y"), pw=pw, environ={})[0]
    assert (t.label, t.opts.host, t.opts.port, t.opts.user, t.opts.password) == ("other:3310", "other", 3310, "x", "y")
    with pytest.raises(ConfigError):
        resolve(["@nope"], [], cfg, CliAuth(), pw=pw, environ={})
    assert "db1" in config.describe(cfg)


def test_rejects_passwords_and_unknown_keys(tmp_path):
    with pytest.raises(ConfigError, match="passwords"):
        config.load(write(tmp_path, "[server:a]\nserver = h\npassword = x\n"))
    with pytest.raises(ConfigError, match="passwords"):
        config.load(write(tmp_path, "[server:a]\nserver = mysql://u:pw@h\n"))
    with pytest.raises(ConfigError, match="unknown key"):
        config.load(write(tmp_path, "[server:a]\nserver = h\nprot = 1\n"))
    with pytest.raises(ConfigError, match="ssl_mode"):
        config.load(write(tmp_path, "[defaults]\nssl_mode = sometimes\n"))
    with pytest.raises(ConfigError, match="not found"):
        config.load(str(tmp_path / "missing.ini"))


def test_password_lookup_order(tmp_path):
    cnf = tmp_path / "my.cnf"
    cnf.write_text("[client]\nuser = cnfuser\npassword = \"cnfpw\"  # comment\n!includedir /etc/x\n", encoding="utf-8")
    assert read_mycnf(str(cnf)) == {"user": "cnfuser", "password": "cnfpw"}
    cfg = config.Config()
    asked = []
    pw = PasswordSource(prompt=lambda m: asked.append(m) or "typed", environ={}, use_keyring=False)
    # my.cnf의 user / password
    t = resolve(["h"], [], cfg, CliAuth(defaults_file=str(cnf)), pw=pw, environ={})[0]
    assert (t.opts.user, t.opts.password) == ("cnfuser", "cnfpw") and not asked
    # MYSQL_PWD가 my.cnf보다 앞선다
    t = resolve(["h"], [], cfg, CliAuth(defaults_file=str(cnf)), pw=pw, environ={"MYSQL_PWD": "envpw"})[0]
    assert t.opts.password == "envpw"
    # --ask-pass는 항상 묻는다 (같은 사용자는 한 번만)
    t = resolve(["a", "b"], [], cfg, CliAuth(user="u", ask_password=True), pw=pw, environ={"MYSQL_PWD": "x"})
    assert [x.opts.password for x in t] == ["typed", "typed"] and len(asked) == 1


def test_connect_kwargs():
    kw = connect_kwargs(ConnectOpts(host="h", port=3307, user="u", password="p", ssl_mode="DISABLED"))
    assert kw["host"] == "h" and kw["port"] == 3307 and kw["ssl_disabled"] is True
    assert kw["program_name"] == "mysqltop" and kw["autocommit"] is True
    kw = connect_kwargs(ConnectOpts(socket="/tmp/s", user="u", ssl_mode="REQUIRED"))
    assert kw["unix_socket"] == "/tmp/s" and "host" not in kw and "ssl" in kw
    kw = connect_kwargs(ConnectOpts(user="u", ssl_mode="VERIFY_IDENTITY", ssl_ca="/ca"))
    assert kw["ssl_verify_cert"] and kw["ssl_verify_identity"] and kw["ssl_ca"] == "/ca"

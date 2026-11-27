# mysqltop

[innotop](https://github.com/innotop/innotop)을 Python으로 다시 만든 **MySQL / MariaDB용 실시간 모니터링 TUI**입니다.
[mongodbtop](https://github.com/bylee5/mongodbtop), [mssqltop](https://github.com/bylee5/mssqltop)과 같은 구조와 조작법을 씁니다.
innotop처럼 대문자 키 하나로 모드를 전환하고, 실행 중인 쿼리와 락 대기 체인을 보고, 문제 스레드를 바로 KILL할 수 있습니다.
TSV를 출력하는 비대화형(batch) 모드도 있습니다.

```
 mysqltop  [L] Lock Waits  │ server 1/1: db1  │ every 2s  │ 15:26:45
db1:3306 │ MySQL 8.4.3 Community │ standalone │ up 21m │ conns 18/151 (11.9%) max used 18 │ bp 128.0M │ flush_log 1 sync_binlog 1
qps 825 │ sel 330 ins 82.5 upd 165 del 0 │ commit 0 rollback 0 │ slow/s 0 │ conn/s 0 aborted 0 │ tmp disk/s 1.0 │ full join/s 0 scan/s 16
threads run 7 conn 18 cached 0 created/s 0 │ row lock waits/s 1.0 now 3 avg 3.00ms │ deadlocks/s 0 │ history list 101 │ open tables 470/4000
bp hit 100.0% dirty 7.5% free 77.0% │ rows/s rd 3302 ins 82 upd 165 del 0 │ disk rd/s 0 flush/s 402 │ data r 0B/s w 330K/s │ redo 245K/s │ net in 96K/s out 2.0M/s
 8 threads in 2 lock-wait chains (blocker first; row = InnoDB, MDL = metadata) ────────────────────────────────────────────
ID          BlkBy Blocking Kind Mode            Wait Object                   LockData                    Command   Time Query
48                       3                                                                                Sleep      6s
  └ 49         48+1        row  X,REC_NOT_GAP     6s shop.hot (PRIMARY)       1                           Query      6s UPDATE hot SET v = v + 1 WHERE id = 1
  └ 50         48          row  X,REC_NOT_GAP     6s shop.hot (PRIMARY)       1                           Query      6s UPDATE hot SET v = v + 1 WHERE id = 1
  └ 51         48+2        row  X,REC_NOT_GAP     6s shop.hot (PRIMARY)       1                           Query      6s UPDATE hot SET v = v + 1 WHERE id = 1
56                       3                                                                                Sleep      9s
  └ 55         56        2 MDL  EXCLUSIVE         2s shop.meta                held: SHARED_READ (granted) Query      2s ALTER TABLE meta …
    └ 54       55          MDL  SHARED_READ       2s shop.meta                held: EXCLUSIVE (pending)   Query      2s SELECT COUNT(*) FROM meta
    └ 58       55          MDL  SHARED_READ       2s shop.meta                held: EXCLUSIVE (pending)   Query      2s SELECT COUNT(*) FROM meta
```

## 모드

| 키 | 모드 | 데이터 소스 | innotop 대응 |
|---|---|---|---|
| `Q` | 쿼리 목록 — 스레드별 명령·시간·상태·현재 문장, 열린 InnoDB 트랜잭션 경과 시간과 잠근 행 수 | `information_schema.PROCESSLIST`, `INNODB_TRX` | Query List |
| `T` | InnoDB 트랜잭션 — **idle in transaction**(Sleep인데 트랜잭션이 열린 세션), LOCK WAIT, 잠근/수정한 행 수 | `INNODB_TRX` | InnoDB Transactions |
| `L` | 락 대기 체인 — 원인 스레드(락을 가진 쪽)부터 트리로. **InnoDB 행 락**과 **메타데이터 락(MDL)** 모두 | `data_lock_waits`(8.0+) / `INNODB_LOCK_WAITS`(5.7·MariaDB), `metadata_locks` | Locks / InnoDB Lock Waits |
| `D` | 마지막 교착 상태 — 트랜잭션별 스레드·가진 락·기다린 락·문장, 희생된 트랜잭션. `Enter`로 원문 | `SHOW ENGINE INNODB STATUS` | InnoDB Deadlocks |
| `C` | 명령 요약 — `Com_*` 문장 종류별 초당 실행 수와 비율 | `SHOW GLOBAL STATUS` | Command Summary |
| `W` | 대기 이벤트 — 이벤트별 초당 대기 시간, 평균 대기, 분류(io/file, synch/mutex, lock/table …) | `events_waits_summary_global_by_event_name` | — |
| `S` | 갱신마다 한 줄씩 쌓이는 상태 추이 (vmstat 스타일) | `SHOW GLOBAL STATUS` | Variables & Status |
| `B` | InnoDB 버퍼 — 버퍼 풀 페이지·적중률·dirty, 플러시, **checkpoint age**(redo 대비 %), redo 쓰기, history list length, 행 작업 | 상태 변수, `INNODB_METRICS`, `SHOW ENGINE INNODB STATUS` | InnoDB Buffers / I/O |
| `I` | 파일 I/O — 파일별 초당 읽기/쓰기·fsync와 구간 지연(ms) | `file_summary_by_instance` | InnoDB I/O |
| `R` | 복제 — 복제 채널(IO/SQL 스레드, 지연, 위치, 오류), Group Replication 멤버, 바이너리 로그 위치 | `SHOW REPLICA STATUS`, `replication_group_members`, `SHOW BINARY LOG STATUS` | Replication Status (`M`) |
| `P` | 상위 쿼리 — 다이제스트별 초당 실행·시간, 평균 지연·락 시간, 검사/반환 행, 인덱스 미사용, 디스크 임시 테이블 | `events_statements_summary_by_digest` | — |
| `O` | 스키마 — 테이블 수, 행 수(추정), 데이터/인덱스/여유 크기, 엔진, 가장 큰 테이블. `Enter`로 테이블 목록 | `information_schema.TABLES` | — |
| `U` | 사용자 — user@클라이언트 호스트별 연결 수·실행 중·Sleep·최장 실행 시간 | `PROCESSLIST` | User Statistics |
| `A` | 전체 서버 요약 — 서버마다 한 줄 (역할, QPS, 쓰기/s, slow/s, 적중률, 락 대기, history list, 복제 지연, DOWN) | 모든 서버의 상태 | — |

상단 헤더는 모든 모드에서 공통입니다: 서버/버전/에디션, 역할(standalone · source · replica + 지연 · GR primary/secondary, read_only),
업타임, 연결 수/`max_connections`, 버퍼 풀 크기, `innodb_flush_log_at_trx_commit`/`sync_binlog`,
QPS와 SELECT/INSERT/UPDATE/DELETE·COMMIT/ROLLBACK, slow query, 연결/중단, 디스크 임시 테이블, full join/scan,
스레드(running/connected/cached/created), 행 락 대기(초당·현재·평균), 교착 상태/s, history list length, 열린 테이블,
버퍼 풀 적중률/dirty/free, InnoDB 행 작업, 디스크 읽기·플러시, 데이터 I/O, redo 쓰기, 네트워크 송수신.

모든 초당 값은 **서버 시계(`UNIX_TIMESTAMP(NOW(6))`) 기준 두 샘플의 차이**로 계산하므로 네트워크 지연에 영향받지 않고,
`Uptime`이 줄어들면 재시작으로 보고 기준을 다시 잡습니다.

### 락 대기 체인(L)이 원인을 고르는 방법

- InnoDB는 같은 행을 **먼저 기다리는 스레드도** "막는 쪽"으로 보고합니다. mysqltop은 막는 쪽이 여럿이면
  **락을 실제로 가진 스레드**(자신은 LOCK WAIT가 아닌 쪽)를 부모로 고르고, 나머지는 `BlkBy` 컬럼에 `+N`으로 표시합니다.
- 메타데이터 락은 MySQL의 호환성 행렬(`mdl.cc`)로 판단합니다. 그래서 흔한 장애 패턴인
  "오래 열린 트랜잭션 ← `ALTER TABLE`(EXCLUSIVE 대기) ← 그 뒤에 줄 선 `SELECT`들"이 그대로 트리로 보입니다.
- `performance_schema`가 꺼져 있으면(MariaDB 기본값) 메타데이터 락의 원인을 알 수 없으므로,
  processlist 상태가 `Waiting for table metadata lock`인 스레드만 "blocker unknown"으로 보여 줍니다.

## 키

| 키 | 동작 |
|---|---|
| `Q T L D C W S B I R P O U A` | 모드 전환 (같은 키를 다시 누르면 즉시 새로고침) |
| `↑ ↓ PgUp PgDn Home End` | 행 선택 |
| `Enter` / `e` | 선택 행 상세 보기 (전체 문장, 교착 상태 원문, 스키마의 테이블 목록). **A 모드에서 `Enter`는 그 서버로 들어간다** (`e`는 상태 보기) |
| `k` | 선택한 스레드 `KILL` (연결 종료, 열린 트랜잭션은 롤백). `y`로 확인 |
| `x` | `KILL QUERY` — 실행 중인 문장만 중단하고 연결은 유지 (innotop과 같은 키). `y`로 확인 |
| `f` 또는 `/` | 부분 문자열 필터, `c` 필터 해제 |
| `<` `>` (`←` `→`) | 정렬 컬럼 변경, `r` 정렬 방향 반전 |
| `i` | Sleep·시스템 스레드 / 조용한 행 / 모니터링 다이제스트 / 시스템 스키마 표시 토글 |
| `s` | 갱신 주기 변경, `space` 즉시 갱신 |
| `p` | 일시정지 / 재개 |
| `n` / `N` / `Tab` | 다음 / 이전 서버 |
| `w` | 서버 선택 팝업 (글자를 입력해 이름·호스트로 거르고 `Enter`) |
| `?` | 도움말, `q` / `Ctrl-C` 종료 |

innotop이 Sleep 스레드를 숨기듯, Q 모드는 기본으로 `Sleep`, `Daemon`, `Binlog Dump` 같은 비작업 스레드와
`event_scheduler`·`system user` 스레드, 그리고 mysqltop 자신의 연결을 숨깁니다. `i`로 표시할 수 있습니다.
P 모드는 `SHOW …`, `information_schema`/`performance_schema` 조회 같은 모니터링 쿼리를 숨기고,
O 모드는 `mysql`, `sys` 스키마를 숨깁니다.

색상: 빨강 = 락 대기 원인·LOCK WAIT·교착 상태 희생자·복제 중단·빈 페이지 대기, 노랑 = 오래 실행(10초+)·
오래 열린 트랜잭션(5초+)·I/O 지연(20ms+)·복제 지연(10초+)·checkpoint age 60%+·history list 10만+, 회색 = 비활성.

## 사용법

```sh
mysqltop                                     # 설정의 default, 없으면 MYSQL_HOST 또는 localhost
mysqltop -u monitor db1                      # 비밀번호는 MYSQL_PWD / ~/.my.cnf / 입력
mysqltop monitor@db1:3307                    # 포트 지정 (-P 3307 도 됨)
mysqltop root@/var/run/mysqld/mysqld.sock    # 유닉스 소켓 (-S 도 됨)
mysqltop "mysql://monitor@db1:3306?ssl-mode=VERIFY_CA&ssl-ca=/etc/ssl/ca.pem"
mysqltop prod-db1                            # 설정 파일에 등록한 서버 이름
mysqltop -g prod                             # 그룹 전체 (A 모드로 시작)
mysqltop db1 --expand                        # Group Replication 멤버 / 복제본까지 함께
mysqltop --list                              # 등록된 서버 목록
mysqltop db1 -m L                            # 락 대기 화면부터 시작

# 비대화형(batch) 모드: TSV 출력. 스크립트/로그 수집용
mysqltop -b -m S -c 10 -i 1     # vmstat 처럼 1초마다 한 줄, 10회
mysqltop -b -m Q                # 현재 실행 중인 스레드 1회 덤프
mysqltop -b -m L -c 0 -i 5      # 5초마다 락 대기 체인, 무한 반복
mysqltop -b -m D                # 마지막 교착 상태
mysqltop -b -m A -g prod -c 0 -i 10   # 그룹 전체를 10초마다 서버당 한 줄 (A 외 모드는 첫 서버만)
```

옵션: `-i/--interval` 초 단위 갱신 주기(기본 2), `-m/--mode` 시작 모드(서버가 여럿이면 기본 A),
`-u/--user`, `-p/--password`, `--ask-pass`, `-P/--port`, `-S/--socket`, `-D/--database`,
`--ssl-mode`, `--ssl-ca`, `--ssl-cert`, `--ssl-key`, `--defaults-file`, `--idle`, `-g/--group`, `--config`, `--list`,
`--expand`, `-b/--batch`, `-c/--count`(0 = 무한).

### 접속 대상 문법

```
[user@]host[:port]
[user@][IPv6]:port
[user@]/path/to/mysqld.sock
mysql://[user[:password]@]host[:port][/database][?ssl-mode=…&ssl-ca=…&ssl-cert=…&ssl-key=…&socket=…]
```

사용자 이름이 없으면 mysql 클라이언트처럼 설정 파일 → `~/.my.cnf`의 `[client] user` → `MYSQL_USER` → OS 로그인 이름 순으로 정합니다.
포트가 없으면 `MYSQL_TCP_PORT` 또는 3306입니다.

TLS는 기본이 `PREFERRED`(서버가 지원하면 검증 없이 TLS 사용)라서 MySQL 8의 `caching_sha2_password` 인증도 추가 패키지 없이 됩니다.
`--ssl-mode DISABLED`로 TLS를 끄고 `caching_sha2_password` 계정에 접속하려면 RSA 키 교환용 `cryptography` 패키지가 필요합니다
(`pip install "mysqltop[rsa]"`, RPM에서는 `python3-cryptography`).

## 여러 서버 관리

### 설정 파일 `~/.mysqltop.ini`

경로는 `--config` 또는 환경변수 `MYSQLTOP_CONFIG`로 바꿀 수 있습니다. 파일이 없으면 인자로만 동작합니다.

```ini
[defaults]
interval = 2
user = monitor            ; 모든 서버의 기본 사용자
ssl_mode = REQUIRED
default = prod            ; 인자 없이 실행했을 때 접속할 서버 또는 그룹 (여러 개는 쉼표로)

[server:prod-db1]
server = db1.example.com:3306
groups = prod
expand = yes              ; Group Replication 멤버 / 복제본도 함께 모니터링

[server:prod-db2]
server = db2.example.com
groups = prod, analytics
password_env = DB2_PW     ; 이 서버의 비밀번호를 읽을 환경변수

[server:local]
server = root@/var/run/mysqld/mysqld.sock
```

- 서버 키: `server`(필수), `groups`, `user`, `password_env`, `database`, `ssl_mode`, `ssl_ca`, `ssl_cert`, `ssl_key`, `defaults_file`, `expand`
- `[defaults]` 키: `interval`, `mode`, `idle`, `user`, `password_env`, `ssl_mode`, `ssl_ca`, `ssl_cert`, `ssl_key`, `defaults_file`, `default`, `expand`
- 모르는 키가 있으면 오타로 보고 오류를 냅니다. 인자로 `@prod`처럼 쓰면 그룹을 명시할 수 있습니다.
- 설정에 없는 이름은 호스트 주소로 해석합니다.

### 비밀번호

**설정 파일에는 비밀번호를 쓰지 않습니다**(`password` 키나 URI의 비밀번호가 있으면 오류).
그래서 설정 파일을 팀과 공유하거나 git에 넣어도 됩니다. 비밀번호를 찾는 순서는 다음과 같습니다.

1. `-p` (또는 `--ask-pass`로 항상 입력)
2. 서버의 `password_env`가 가리키는 환경변수
3. `MYSQLTOP_PASSWORD_<NAME>` — 이름을 대문자로, 영숫자 외 문자는 `_`로 (`prod-db1` → `MYSQLTOP_PASSWORD_PROD_DB1`)
4. `[defaults] password_env`, 그다음 `MYSQL_PWD`
5. OS 키체인 — `pip install "mysqltop[keyring]"` 후 `keyring set mysqltop prod-db1` (서버 이름 대신 사용자 이름으로 저장해도 됨)
6. my.cnf의 `[client] password` — `defaults_file`(또는 `--defaults-file`), 없으면 `~/.my.cnf`
7. 터미널에서 입력 (같은 사용자는 한 번만 묻습니다. 비밀번호가 없는 계정은 그냥 Enter)

### 복제 토폴로지 펼치기

mysqltop은 innotop처럼 *인스턴스 하나*를 봅니다. `expand = yes` 또는 `--expand`를 쓰면
Group Replication 멤버(`performance_schema.replication_group_members`), 없으면 소스에 등록된 복제본(`SHOW REPLICAS`,
복제본에 `report_host`가 설정돼 있어야 보임)을 찾아 **서버마다 직접 연결**을 만듭니다.
화면에는 `prod-db1/db2.example.com:3306`처럼 표시되고, 인증 정보와 TLS 옵션은 그대로 이어받습니다. 목록은 시작할 때 한 번 가져옵니다.

### 수집 방식과 장애 격리

- 서버마다 수집 스레드가 따로 돕니다. 서버 하나가 느리거나 죽어도 다른 서버와 키 입력은 영향을 받지 않습니다.
- 기본 상태(`SHOW GLOBAL STATUS`, 서버 시각, 복제 상태)는 **다중 문장 한 번의 왕복**으로 가져오고, 서버 변수는 60초 캐시합니다.
- **화면에 띄운 서버**만 현재 모드의 무거운 수집(processlist, 락, 다이제스트, 테이블 목록 등)을 합니다.
  나머지 서버는 기본 상태만 5초(또는 갱신 주기 중 긴 쪽)마다 가져와 S 모드 이력과 A 모드 요약을 이어갑니다.
- 다이제스트(P)는 최소 5초 간격, 스키마 크기(O)는 30초 캐시합니다.
- 모니터링 연결은 `lock_wait_timeout = 5`, `READ COMMITTED`, autocommit으로 다른 작업을 막지 않습니다.
- 서버 버전에 맞는 문장을 자동으로 고릅니다: `SHOW REPLICA STATUS` / `SHOW SLAVE STATUS` / `SHOW ALL SLAVES STATUS`(MariaDB),
  `data_lock_waits`(8.0+) / `INNODB_LOCK_WAITS`(5.7, MariaDB), `SHOW BINARY LOG STATUS`(8.2+) / `SHOW MASTER STATUS`.
- 모드 데이터만 실패하면(권한 부족 등) 헤더는 계속 갱신하고 테이블 제목에 `not available: …`로 이유를 표시합니다.
- 실패한 서버는 화면에 빨간 `DOWN`으로 표시하고 계속 재시도합니다(연결 오류면 다시 접속). 화면에 띄운 서버가 아니면 간격을 두 배씩 늘립니다(최대 30초).
- 서버가 하나일 때만 시작 시 접속에 실패하면 원인별 안내(접근 거부, 호스트 불허, 인증/TLS, 네트워크, 권한)와 함께 바로 종료합니다.

### 지원 버전과 필요 권한

대상은 MySQL 5.7 / 8.0 / 8.4 LTS 이후, MariaDB 10.5 이후와 그 호환 서버(Percona Server 등)입니다.
실서버 테스트는 MySQL 8.4, MySQL 5.7, MariaDB 11.4에서 했습니다.

```sql
CREATE USER 'monitor'@'%' IDENTIFIED BY '...';
GRANT PROCESS, REPLICATION CLIENT ON *.* TO 'monitor'@'%';      -- 모든 스레드, InnoDB 상태, 복제 상태
GRANT SELECT ON performance_schema.* TO 'monitor'@'%';           -- 락 대기, 대기 이벤트, 파일 I/O, 다이제스트
GRANT CONNECTION_ADMIN ON *.* TO 'monitor'@'%';                  -- 다른 사용자의 스레드를 KILL하려면 (5.7: SUPER)
```

- `PROCESS`가 없으면 자기 스레드만 보이고 `SHOW ENGINE INNODB STATUS`(D 모드, checkpoint age)를 쓸 수 없습니다.
- W·I·P 모드와 메타데이터 락 원인 찾기는 `performance_schema = ON`이 필요합니다(MySQL 기본 ON, MariaDB 기본 OFF).
- Amazon RDS / Aurora에서는 다른 사용자의 스레드를 끊을 때 자동으로 `CALL mysql.rds_kill(…)` / `mysql.rds_kill_query(…)`를 씁니다.

## 설치

### 설치 파일 (RPM / MSI)

Python 패키지 관리자(pip) 없이 설치할 수 있는 패키지입니다. PyMySQL이 들어 있습니다.

**Amazon Linux 2023 / RHEL 9 계열** — `noarch` 패키지라 x86_64·aarch64 모두 됩니다. 시스템 python3(3.9 이상)을 사용합니다.

```sh
sudo dnf install ./mysqltop-0.1.0-1.amzn2023.noarch.rpm
mysqltop --version
sudo dnf remove mysqltop
```

- `/usr/bin/mysqltop`, 라이브러리는 `/usr/share/mysqltop`, 설정 예시는 `/usr/share/doc/mysqltop/mysqltop.ini.example`.
- `python3-cryptography`는 권장 의존성입니다(TLS 없이 `caching_sha2_password` 계정에 접속할 때만 필요).

**Windows (x64)** — `mysqltop-0.1.0-x64.msi`를 실행하면 `C:\Program Files\mysqltop`에 설치되고 시스템 PATH에 추가됩니다
(새 터미널에서 `mysqltop`). Python 런타임이 포함되어 있어 Python이 없어도 됩니다.

- 조용히 설치: `msiexec /i mysqltop-0.1.0-x64.msi /qn`, 제거는 "앱 및 기능" 또는 `msiexec /x mysqltop-0.1.0-x64.msi`.
- 설정 예시: `C:\Program Files\mysqltop\mysqltop.ini.example` → `~\.mysqltop.ini`로 복사해서 수정.
- 코드 서명이 없어 처음 실행할 때 SmartScreen 경고가 나올 수 있습니다.

설치 파일 만들기 (결과는 `dist/`):

```sh
packaging/rpm/build.sh               # RPM: Docker의 amazonlinux:2023 컨테이너에서 noarch 빌드
```

```powershell
packaging\windows\build.ps1         # MSI: PyInstaller로 실행 파일을 만들고 WiX 5로 묶음 (Python 3.9+, .NET 6+ 런타임 필요)
```

`build.ps1`은 `build\windows`에 빌드용 가상환경과 WiX(NuGet 패키지)를 받아서 쓰며 시스템에는 아무것도 설치하지 않습니다.

### 설치 스크립트 (소스에서, 업데이트 지원)

Python 3.9 이상과 git이 필요합니다. 가상환경을 만들어 설치하고 `mysqltop` 명령을 PATH에 연결합니다.

```sh
# Linux / macOS
curl -fsSL https://raw.githubusercontent.com/bylee5/mysqltop/main/install.sh | bash
./install.sh --update        # git pull 후 다시 설치
./install.sh --uninstall     # 명령 링크와 가상환경 제거 (~/.mysqltop.ini는 남김)
```

```powershell
# Windows (실행 정책에 막히면: powershell -ExecutionPolicy Bypass -File .\install.ps1)
.\install.ps1
.\install.ps1 -Update
.\install.ps1 -Uninstall
```

저장소 안에서 실행하면 그 소스로 설치하고, 밖에서 실행하면 `~/.local/share/mysqltop`(Windows: `%LOCALAPPDATA%\mysqltop`)에 clone합니다.
옵션: `--repo`, `--branch`, `--dir`, `--bin-dir`, `--python`, `--keyring` (PowerShell은 `-Repo`, `-Branch`, …).

### 직접 설치 (pip)

파이썬 의존성은 `PyMySQL`, 그리고 Windows에서만 `windows-curses`입니다.

```sh
pip install "git+https://github.com/bylee5/mysqltop.git"   # clone 없이 바로 (업데이트: --upgrade)
pip install .                 # clone한 소스에서
python -m mysqltop --help     # 설치 없이 실행 (의존성은 별도 설치)

# 개발용
python -m venv .venv
.venv/bin/pip install -e ".[test]"        # Windows: .venv\Scripts\pip ...
```

## 부하 생성 (데모용)

서버가 한가하면 Q·T·L·D 모드에 보일 작업이 없습니다. 테스트 서버라면 부하 스크립트로 화면을 채울 수 있습니다.
**운영 서버에는 쓰지 마세요.**

```sh
MYSQL_PWD=... python scripts/loadgen.py -u root 127.0.0.1:3306                 # Ctrl-C로 중지
python scripts/loadgen.py "mysql://root:PASSWORD@db1:3306" --duration 60 --drop # 60초 후 멈추고 데모 DB 삭제
```

`mysqltop_demo` 데이터베이스를 만들어(이미 있으면 그대로 사용) 그 안에서만 작업합니다. 필요 권한: 데이터베이스 생성, `--drop`은 삭제 권한.

| 작업 (쿼리 주석) | 개수 | 하는 일 | 보이는 화면 |
|---|---|---|---|
| `loadgen-writer` | 3 | insert / update 반복 | `C` 명령 비율, `I` 파일 쓰기, `B` redo·플러시 |
| `loadgen-reader` | 2 | 인덱스 없는 컬럼으로 집계 반복 | `P` 상위 쿼리(NoIdx 100%), 헤더 scan/s |
| `loadgen-blocker` | 1 | 행 락을 쥔 채 5~15초 쉬는 트랜잭션 | `T` IDLE 트랜잭션, `L` 체인의 머리 |
| `loadgen-waiter` | 3 | blocker가 잡은 행을 update | `L` 행 락 트리, `T` LOCK WAIT |
| `loadgen-deadlock` | 2 | 서로 반대 순서로 두 행을 잠금 (10~20초마다) | `D` 교착 상태, 헤더 deadlocks/s |
| `loadgen-mdl` | 4 | 트랜잭션이 테이블을 읽고 쉬는 동안 `ALTER TABLE`이 대기, 그 뒤로 `SELECT`가 줄 섬 | `L` 메타데이터 락 체인 |
| `loadgen-slow` | 1 | 수 초짜리 `SLEEP` | `Q` Time 컬럼 (`k` / `x`로 KILL 해 보기) |

다른 터미널에서 `mysqltop -u root 127.0.0.1 -m L`처럼 띄워서 확인합니다.
`--drop` 없이 실행했다면 `DROP DATABASE mysqltop_demo;`로 지웁니다.

## 테스트

```sh
pytest                                                   # 단위 + 렌더링 테스트
MYSQLTOP_TEST_SERVER=127.0.0.1:3306 MYSQLTOP_TEST_USER=root MYSQLTOP_TEST_PASSWORD=... pytest -s
```

실서버 테스트(`tests/test_live.py`)는 모든 모드 수집, 행 락 대기 체인·idle in transaction·LOCK WAIT 감지,
원인 스레드를 KILL해 막힌 UPDATE가 풀리는지, `ALTER TABLE`의 메타데이터 락 대기 감지, 교착 상태를 만들어 D 모드 해석을 검증합니다.
`test_live_screens`는 실데이터로 모든 모드 화면을 렌더링해 출력합니다(`-s`). 환경 변수가 없으면 건너뜁니다.
`mysqltop_test` 데이터베이스를 만들고 끝나면 지웁니다. 테스트용 서버 예:

```sh
docker run -d --name mysql-test -e MYSQL_ROOT_PASSWORD='Str0ng!Pass' -p 3306:3306 mysql:8.4
docker run -d --name maria-test -e MARIADB_ROOT_PASSWORD='Str0ng!Pass' -p 3307:3306 mariadb:11.4
MYSQLTOP_TEST_SERVER=127.0.0.1:3306 MYSQLTOP_TEST_USER=root MYSQLTOP_TEST_PASSWORD='Str0ng!Pass' pytest -s
```

## 구조

```
mysqltop/
  cli.py        CLI(argparse), 접속 오류 안내, batch 모드, 복제 토폴로지 펼치기
  config.py     설정 파일(~/.mysqltop.ini), 접속 대상 문법, my.cnf, 서버·그룹 이름 해석, 비밀번호 찾기
  collector.py  PyMySQL 접속, 버전별 SQL과 수집, KILL / KILL QUERY, 서버별 수집 스레드
  model.py      모드 정의, 스레드·트랜잭션·락 대기 체인·MDL 호환성·교착 상태·대기·파일·다이제스트·복제·스키마 파싱
  metrics.py    상태 변수 게이지와 초당 변화율 계산
  app.py        앱 상태, 서버별 상태/이력, 키 처리 (터미널 I/O 없음)
  views.py      상태 → 범용 테이블 (TUI와 batch TSV가 공유), 필터·정렬
  ui.py         화면 버퍼 렌더링과 curses 출력·이벤트 루프
  util.py       값 추출, 숫자/바이트/시간 포맷
scripts/        데모용 부하 생성기
tests/          pytest 테스트
packaging/      설치 파일 빌드 (rpm/: Amazon Linux 2023 noarch RPM, windows/: PyInstaller + WiX MSI)
install.sh      소스 설치 / 업데이트 / 제거 (Linux, macOS)
install.ps1     소스 설치 / 업데이트 / 제거 (Windows)
```

수집은 서버마다 별도 스레드에서 돌고 UI는 큐로 스냅샷을 받으므로, 느린 서버에서도 키 입력이 막히지 않습니다.
서버별 상태(S 모드 이력 포함)는 서버를 전환해도 유지됩니다. 화면은 먼저 문자 버퍼에 그린 뒤 curses로 출력하므로
렌더링을 터미널 없이 테스트할 수 있습니다.

## 라이선스

MIT

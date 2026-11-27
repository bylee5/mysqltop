# mysqltop RPM (Amazon Linux 2023, EL9 계열)
#
# 직접 rpmbuild 하지 말고 packaging/rpm/build.sh 를 쓰세요.
# build.sh 가 PyMySQL 을 _stagedir/lib 에 미리 받아 두고
# 이 spec 은 그것을 그대로 담는다 (AL2023 저장소의 python3-PyMySQL 버전과 무관하게 동작).
#
# 필요한 정의: pkg_version, _stagedir, _srcdir

%global debug_package %{nil}
# 받아 둔 모듈을 그대로 담는다: 바이트컴파일 / shebang 수정 생략
%global __os_install_post %{nil}
%global appdir %{_datadir}/mysqltop

Name:           mysqltop
Version:        %{pkg_version}
Release:        1%{?dist}
Summary:        innotop-style real-time TUI monitor for MySQL and MariaDB
# mysqltop: MIT, 포함한 PyMySQL: MIT
License:        MIT
URL:            https://github.com/bylee5/mysqltop
BuildArch:      noarch

Requires:       python3 >= 3.9
# caching_sha2_password 를 TLS 없이 쓸 때 RSA 키 교환에 필요하다 (TLS 를 쓰면 필요 없음).
Recommends:     python3-cryptography
# 포함한 모듈을 시스템 python 패키지로 내보내지 않는다.
AutoReqProv:    no

%description
mysqltop is an innotop-style real-time monitoring TUI for MySQL and MariaDB:
processlist (with KILL / KILL QUERY), InnoDB transactions, lock-wait chains
(row locks and metadata locks), the latest deadlock, command summary,
wait events, InnoDB buffer pool / redo, file I/O, replication and Group
Replication, top statement digests, schema sizes, users and an
all-servers overview. Pure Python; PyMySQL is bundled.

%prep
# 소스는 _srcdir, 의존성은 _stagedir 에서 바로 가져온다.

%build
# 빌드할 것 없음

%install
mkdir -p %{buildroot}%{appdir} %{buildroot}%{_bindir}
cp -a %{_stagedir}/lib/. %{buildroot}%{appdir}/
rm -rf %{buildroot}%{appdir}/bin

cat > %{buildroot}%{_bindir}/mysqltop <<'SHIM'
#!/usr/bin/python3 -s
import sys
sys.path.insert(0, "%{appdir}")
from mysqltop.cli import main
sys.exit(main())
SHIM
chmod 0755 %{buildroot}%{_bindir}/mysqltop

install -Dm0644 %{_srcdir}/README.md %{buildroot}%{_docdir}/%{name}/README.md
install -Dm0644 %{_srcdir}/mysqltop.ini.example %{buildroot}%{_docdir}/%{name}/mysqltop.ini.example
install -Dm0644 %{_srcdir}/LICENSE %{buildroot}%{_licensedir}/%{name}/LICENSE

%files
%{_bindir}/mysqltop
%{appdir}
%doc %{_docdir}/%{name}/README.md
%doc %{_docdir}/%{name}/mysqltop.ini.example
%license %{_licensedir}/%{name}/LICENSE

%changelog
* Thu Nov 26 2026 bylee5 - 0.1.0-1
- First RPM package

#!/usr/bin/env bash
# mysqltop RPM 을 Amazon Linux 2023 Docker 컨테이너에서 만든다.
#
#   packaging/rpm/build.sh
#
# 결과: dist/mysqltop-<version>-1.amzn2023.noarch.rpm
# mysqltop 과 PyMySQL 은 순수 Python 이라 noarch 패키지가 된다
# (x86_64 / aarch64 어느 쪽에서도 설치되고, python3 >= 3.9 인 EL9 계열에서도 동작한다).
# 필요: docker (인터넷 연결: amazonlinux 이미지, dnf, PyPI)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${AL2023_IMAGE:-amazonlinux:2023}"

mkdir -p "$ROOT/dist"
# Git Bash 에서 /src 같은 경로가 Windows 경로로 바뀌지 않게 한다.
export MSYS_NO_PATHCONV=1
docker run --rm \
    -v "$ROOT:/src:ro" -v "$ROOT/dist:/out" \
    -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
    "$IMAGE" bash -euo pipefail -c '
dnf install -y -q rpm-build python3-pip tar >/dev/null
VERSION=$(sed -n "s/^__version__ = \"\(.*\)\"/\1/p" /src/mysqltop/__init__.py)
echo "==> mysqltop $VERSION, $(python3 -V)"

# 소스 복사 (빌드 산출물 제외)
mkdir -p /build/src
tar -C /src --exclude=.git --exclude=.venv --exclude=build --exclude=dist \
    --exclude="*.egg-info" --exclude=__pycache__ -cf - . | tar -C /build/src -xf -

echo "==> collecting dependencies"
STAGE=/build/stage
PIP="python3 -m pip install -q --disable-pip-version-check --target $STAGE/lib"
# PyMySQL: 순수 Python wheel
$PIP --only-binary=:all: --no-deps "PyMySQL>=1.1"
# mysqltop 자체
$PIP --no-deps /build/src
find $STAGE/lib -name __pycache__ -prune -exec rm -rf {} +

echo "==> rpmbuild"
rpmbuild -bb --quiet \
    --define "_topdir /build/rpm" \
    --define "pkg_version $VERSION" \
    --define "_stagedir $STAGE" \
    --define "_srcdir /build/src" \
    /build/src/packaging/rpm/mysqltop.spec
cp /build/rpm/RPMS/noarch/*.rpm /out/
chown "$HOST_UID:$HOST_GID" /out/*.rpm 2>/dev/null || true
ls -l /out/*.rpm
'

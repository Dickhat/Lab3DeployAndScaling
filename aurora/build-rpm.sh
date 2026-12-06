#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PROJECT="$ROOT/aurora"
NAME=ru.mai.lab2tasks
SPEC="$PROJECT/rpm/$NAME.spec"
VERSION=$(awk '/^Version:/ { print $2; exit }' "$SPEC")
TOPDIR=${RPM_TOPDIR:-"$PROJECT/rpmbuild"}

command -v rpmbuild >/dev/null 2>&1 || {
    echo "rpmbuild is not installed; run this script inside the Aurora SDK build environment." >&2
    exit 1
}

mkdir -p "$TOPDIR/BUILD" "$TOPDIR/BUILDROOT" "$TOPDIR/RPMS" \
    "$TOPDIR/SOURCES" "$TOPDIR/SPECS" "$TOPDIR/SRPMS"
STAGING=$(mktemp -d "$TOPDIR/SOURCES/.stage.XXXXXX")
trap 'rm -rf -- "$STAGING"' EXIT
mkdir "$STAGING/$NAME-$VERSION"
cd "$PROJECT"
cp -R CMakeLists.txt "$NAME.desktop" src qml icons "$STAGING/$NAME-$VERSION/"
tar -C "$STAGING" -czf "$TOPDIR/SOURCES/$NAME-$VERSION.tar.gz" "$NAME-$VERSION"
cp "$SPEC" "$TOPDIR/SPECS/$NAME.spec"
rpmbuild --define "_topdir $TOPDIR" -ba "$TOPDIR/SPECS/$NAME.spec"

printf 'RPM output: %s\n' "$TOPDIR/RPMS"

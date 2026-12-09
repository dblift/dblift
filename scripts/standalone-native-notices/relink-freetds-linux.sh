#!/bin/sh
# Rebuild the Linux x86-64 CPython 3.11 pymssql extensions with shared FreeTDS.
set -eu

if [ "$#" -lt 2 ] || [ "$#" -gt 3 ]; then
    echo "Usage: sh $0 SOURCE_DIRECTORY NEW_OUTPUT_DIRECTORY [FREETDS_PATCH]" >&2
    exit 2
fi
if [ -e "$2" ] || [ -L "$2" ]; then
    echo "Output already exists: $2" >&2
    exit 1
fi
sources=$(realpath "$1")
output_parent=$(dirname -- "$2")
if [ ! -d "$output_parent" ]; then
    echo "Missing output directory parent: $output_parent" >&2
    exit 1
fi
output_parent=$(realpath -- "$output_parent")
output="$output_parent/$(basename -- "$2")"
python -c 'import platform, sys
if (platform.system(), platform.machine(), sys.implementation.name, sys.version_info[:2]) != ("Linux", "x86_64", "cpython", (3, 11)):
    sys.exit("Requires Linux x86-64 and CPython 3.11")'
patch_file=
if [ "$#" -eq 3 ]; then patch_file=$(realpath "$3"); fi

cd "$sources"
sha256sum --check <<'HASHES'
ff70d0c8ae8dd23e7b1314274d6e9d30b479998415760b3fa656754b737c2bd6  freetds-1.5.19.tar.gz
7c357e83054b66b91f356dd8ff6334295d9051c4d190c3a23ac940ec72ca547a  pymssql-2.4.6-8c23b48.tar.gz
HASHES

work=$(mktemp -d)
staged=
trap 'rm -rf -- "$work" "$staged"' EXIT
trap 'exit 1' HUP INT TERM
cd "$work"
tar xf "$sources/freetds-1.5.19.tar.gz"
tar xf "$sources/pymssql-2.4.6-8c23b48.tar.gz"
cd freetds-1.5.19
if [ -n "$patch_file" ]; then patch -p1 < "$patch_file"; fi
./configure --prefix="$work/prefix" --enable-shared --disable-static --with-openssl=yes \
    --disable-odbc --disable-apps --disable-server
make -j4
make install

cd "$work/pymssql-8c23b48486077146b01abbe91614cf640202f1b9"
SETUPTOOLS_SCM_PRETEND_VERSION=2.4.6 LINK_FREETDS_STATICALLY=NO \
    PYMSSQL_FREETDS_INCLUDEDIR="$work/prefix/include" PYMSSQL_FREETDS_LIBDIR="$work/prefix/lib" \
    python -m pip wheel --no-deps --wheel-dir="$work/wheels" .
python -m zipfile -e "$work"/wheels/*.whl "$work/unpacked"
extension=$(python -c 'import sysconfig; print(sysconfig.get_config_var("EXT_SUFFIX"))')
modules="$work/unpacked/pymssql"
readelf -d "$modules/_mssql$extension" | grep 'NEEDED.*libsybdb.so.5'

staged=$(mktemp -d "$output_parent/.relink-XXXXXX")
mkdir "$staged/pymssql"
cp "$modules/_mssql$extension" "$modules/_pymssql$extension" "$staged/pymssql/"
cp -L "$work/prefix/lib/libsybdb.so.5" "$staged/libsybdb.so.5"
mv -Tn "$staged" "$output"
test ! -e "$staged"

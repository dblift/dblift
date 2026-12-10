# Native components of the standalone DBLift package

This directory adds notices for the identified native components of the
wheels listed in `audited-wheels.txt`. See the parent
directory for Python package notices and hashes of the bundled native files.

## Sources by target

| Wheel and target | Native components | Build evidence |
| --- | --- | --- |
| Psycopg Binary 3.3.9, Linux x86-64 and macOS arm64 | libpq 18.6, OpenSSL 3.5.9, MIT Kerberos 1.22.2 and OpenLDAP 2.6.16 | [Matched wheel build](https://github.com/psycopg/psycopg/actions/runs/43127304274) and [native build recipe](https://github.com/psycopg/psycopg/blob/bced8a8993064a378d5ca852215d99f73f4c6cae/tools/ci/build_libpq.sh) |
| Psycopg Binary 3.3.9, Linux x86-64 | libcom_err from e2fsprogs 1.42.9-19.el7, keyutils 1.5.8-3.el7, Cyrus SASL 2.1.26-24.el7_9 and libxcrypt 4.5.2 | The ELF build IDs for libcom_err, keyutils and Cyrus SASL match the manylinux build image RPM files. The libxcrypt file matches the auditwheel hash prefix and the image's pkg-config version. |
| Psycopg Binary 3.3.9, Windows x64 | libpq 18.4, OpenSSL 3.6.5, LZ4 1.10.0 and zlib 1.3.2 | [Matched Windows wheel build](https://github.com/psycopg/psycopg/actions/runs/43127304274) and its [runner image](https://github.com/actions/runner-images/blob/win25-vs2026/20261103.298/images/windows/Windows2025-VS2026-Readme.md). The [vcpkg checkout](https://github.com/microsoft/vcpkg/tree/afa249f12f52ed8a3b919f195495ba8b330288d1) contains the patches applied by libpq 18.4#2, OpenSSL 3.6.5#2, LZ4 1.10.0 and zlib 1.3.2#2. |
| pymssql 2.4.6, Linux x86-64 | Statically linked FreeTDS 1.5.19, OpenSSL from AlmaLinux RPM `openssl-libs-1.1.1k-18.el8_6.x86_64` | [Matched Linux wheel build](https://github.com/pymssql/pymssql/actions/runs/40436287488/job/121965692619) and [AlmaLinux advisory](https://errata.almalinux.org/8/ALSA-2026-85968.html). The ELF build IDs and auditwheel hash prefixes for libssl and libcrypto match the RPM. |
| pymssql 2.4.6, Linux x86-64 | libcom_err, libgssapi_krb5, libk5crypto, libkrb5, libkrb5support, libkeyutils, libpcre2-8 and libselinux | The ELF build IDs and auditwheel hash prefixes match the AlmaLinux 8 binary RPMs listed with their source RPMs below. |
| pymssql 2.4.5, macOS arm64 | Statically linked FreeTDS 1.5.19, OpenSSL 3.6.3 | [Matched macOS wheel build](https://github.com/pymssql/pymssql/actions/runs/39343251230/job/118369636627) and the version string in the bundled libcrypto |
| pymssql 2.4.6, Windows x64 | Statically linked FreeTDS 1.5.19, win-iconv 0.0.8 and OpenSSL 4.0.3 | [Matched Windows wheel build](https://github.com/pymssql/pymssql/actions/runs/40436287488/job/121965614293) and the win-iconv download and static build in its log, and the version strings in the compiled extension |

The Linux CPython 3.11 cffi 2.1.1 wheel statically links libffi 3.4.6.
The [upstream build](https://github.com/python-cffi/cffi/blob/fd33e7700f0ebafe6f30bd5053f13327221b77a2/.github/workflows/ci.yaml#L167-L180)
renames the linked symbol to `cffistatic_ffi_call`, which is present in the
bundled extension. The accompanying [libffi notice](https://github.com/libffi/libffi/blob/3d0ce1e6fcf19f853894862abcbac0ae78a7be60/LICENSE)
is distinct from the Debian libffi8 notice for the shared runtime library.

The Windows x64 cffi 2.1.1 wheel compiles the vendored `libffi_x86_x64`
sources and links `win64.obj`, assembled from `win64.asm`. The driver source
archive includes both files in the cffi source distribution.
`cffi-windows-libffi-NOTICE` contains the directory license and the copyright
and permission notices in the compiled C sources and their headers. See
the [Windows build configuration](https://github.com/python-cffi/cffi/blob/fd33e7700f0ebafe6f30bd5053f13327221b77a2/setup.py#L132-L151)
and the [vendored license](https://github.com/python-cffi/cffi/blob/fd33e7700f0ebafe6f30bd5053f13327221b77a2/src/c/libffi_x86_x64/LICENSE).

The Linux, Windows and macOS CPython 3.11 PyYAML 6.0.4 extensions embed
libyaml 0.2.6. On macOS the extension exports libyaml’s version functions and
links only to libSystem. The Windows extension contains the 0.2.6 version
string and has no libyaml DLL dependency.
The [wheel workflow](https://github.com/yaml/pyyaml/blob/575f0e87bcc3b95f4df8da4aaddb0bef4e4553fc/.github/workflows/ci.yaml#L31-L34)
selects that version and the [build recipe](https://github.com/yaml/pyyaml/blob/575f0e87bcc3b95f4df8da4aaddb0bef4e4553fc/packaging/build/libyaml.sh)
builds the library statically. The archive includes the [libyaml notice](https://github.com/yaml/libyaml/blob/fc96aa689026e314f2177e69a2903ef045aec571/License).

The three pinned cryptography 50.0.2 wheels have the same 25 required external
Rust crates in their CycloneDX SBOMs. `cryptography-rust-NOTICES.txt` lists
each crate archive's SHA-256 and the paths and text of its licenses, notices and
acknowledgments. Identical texts are listed once with all their paths. The seven in-tree
cryptography crates are part of the cryptography source distribution included
in the source companion.

When updating cryptography, run the following for each platform's pinned wheel
and compare all three outputs before replacing the shared notice. The generator
verifies the wheel against the audit manifest and every downloaded crate
against the wheel's SBOM.

```sh
python scripts/generate_cryptography_notices.py --wheel "$wheel" --output /tmp/cryptography-rust-NOTICES.txt
cmp /tmp/cryptography-rust-NOTICES.txt scripts/standalone-native-notices/cryptography-rust-NOTICES.txt
```

Upstream source references:

- PostgreSQL [18.6](https://github.com/postgres/postgres/tree/REL_18_6) and
  [18.4](https://github.com/postgres/postgres/tree/REL_18_4).
- OpenSSL [3.5.9](https://github.com/openssl/openssl/tree/openssl-3.5.9),
  [3.6.3](https://github.com/openssl/openssl/tree/openssl-3.6.3),
  [3.6.5](https://github.com/openssl/openssl/tree/openssl-3.6.5) and
  [4.0.3](https://github.com/openssl/openssl/tree/openssl-4.0.3).
  The license file is byte-identical across these tags. The Linux pymssql wheel
  uses [the AlmaLinux packaging tree and patches](https://git.almalinux.org/rpms/openssl/src/tag/imports/c8/openssl-1.1.1k-18.el8_6).
  The notice comes from the exact binary RPM. The corresponding
  [AlmaLinux source RPM](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/openssl-1.1.1k-18.el8_6.src.rpm)
  has SHA-256 `c1bfee60358147ce916a310817311674abb29f8956f9a09d7e3a30a2aec850f8`.
- MIT Kerberos [1.22.2](https://github.com/krb5/krb5/tree/krb5-1.22.2-final),
  OpenLDAP [2.6.16](https://git.openldap.org/openldap/openldap/-/tree/OPENLDAP_REL_ENG_2_6_16)
  and libxcrypt [4.5.2](https://github.com/besser82/libxcrypt/tree/v4.5.2).
- LZ4 [1.10.0](https://github.com/lz4/lz4/tree/v1.10.0) and
  zlib [1.3.2](https://github.com/madler/zlib/tree/v1.3.2).
- FreeTDS [1.5.19 source archive](https://www.freetds.org/files/stable/freetds-1.5.19.tar.gz)
  SHA-256 `ff70d0c8ae8dd23e7b1314274d6e9d30b479998415760b3fa656754b737c2bd6`.
  See the pymssql build recipes for
  [2.4.5](https://github.com/pymssql/pymssql/blob/23d33502dfd3f291345e2bf9155c31a40d33b481/dev/build.py)
  and [2.4.6](https://github.com/pymssql/pymssql/blob/8c23b48486077146b01abbe91614cf640202f1b9/dev/build.py).

| CentOS Linux 7 source RPM | SHA-256 |
| --- | --- |
| [e2fsprogs-1.42.9-19.el7.src.rpm](https://vault.centos.org/7.9.2009/os/Source/SPackages/e2fsprogs-1.42.9-19.el7.src.rpm) | `718f64bd465d1770eaf6490157a861d3dba2846b4a636a67d27bd4d38e6b86cf` |
| [keyutils-1.5.8-3.el7.src.rpm](https://vault.centos.org/7.9.2009/os/Source/SPackages/keyutils-1.5.8-3.el7.src.rpm) | `eff16e16f707fd28436afe4cf7b7c2e34b9f827e7f6beacf3c6eecbf74e9f850` |
| [cyrus-sasl-2.1.26-24.el7_9.src.rpm](https://vault.centos.org/7.9.2009/updates/Source/SPackages/cyrus-sasl-2.1.26-24.el7_9.src.rpm) | `c49472bd08c6060f53a9dace005b81cf466836790d2dcb407a536820f6319e77` |

The additional Linux pymssql notices come from the matching AlmaLinux binary
RPMs. The krb5-libs `LICENSE` and `NOTICE` shipped by that RPM are byte-identical.

| AlmaLinux binary RPM (x86-64) | AlmaLinux source RPM | Source RPM SHA-256 |
| --- | --- | --- |
| `libcom_err-1.45.6-7.el8_10` | [e2fsprogs-1.45.6-7.el8_10.src.rpm](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/e2fsprogs-1.45.6-7.el8_10.src.rpm) | `7042d97c138a6b6c8d5a9282bf9bb736f8d377d4055fe0da2e0d3f459141b2a0` |
| `keyutils-libs-1.5.10-9.el8` | [keyutils-1.5.10-9.el8.src.rpm](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/keyutils-1.5.10-9.el8.src.rpm) | `13fec652f642858757755b64195189abef7c0ff8025e9807ddba467e4ad8fbb6` |
| `krb5-libs-1.18.2-34.el8_10` | [krb5-1.18.2-34.el8_10.src.rpm](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/krb5-1.18.2-34.el8_10.src.rpm) | `2ac8306fe7f9dad151f96017465e5144bc25729257f84f4e4b81c629d0630ef7` |
| `libselinux-2.9-11.el8_10` | [libselinux-2.9-11.el8_10.src.rpm](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/libselinux-2.9-11.el8_10.src.rpm) | `1a9f9af679cb4f57c4433012f829dccec9b38fe3ac749b63785f2b70f2875afd` |
| `pcre2-10.32-3.el8_6` | [pcre2-10.32-3.el8_6.src.rpm](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/pcre2-10.32-3.el8_6.src.rpm) | `c995278b025eaa5598ceb2117a5710338210839fa5bca2a3b4a279e8afd25cb9` |

These references record provenance for the identified components. Before public
redistribution, complete the audit of the other bundled native components and
provide the corresponding sources and relinking materials where applicable,
including for the statically linked FreeTDS extensions on each target. The
Linux companion provides a source rebuild and shared-library replacement below.

## Debian runtime sources

For the Linux x86-64 tarball and Debian package, CI also builds
`dblift-<version>-debian-sources.tar.gz`. Its manifest lists both artifact
digests and maps the eight bundled Debian library packages to their Debian
source package names and versions. The builder checks the binary versions
recorded in both artifacts and hashes the nine runtime libraries in each payload
against copies owned by those packages in the pinned Debian build image. It
verifies each source descriptor against the
SHA-256 pinned in `debian-sources.json`, and checks the size and SHA-256 of
every source file listed in that descriptor. Source downloads use the dated
Debian snapshot in the pin.

To build the companion locally, put the Linux tarball, the matching `.deb`
and both checksum files in `standalone-dist`. Run the following from the
repository root with Python 3.11, curl and ar available.

```sh
python scripts/build_standalone_debian_sources.py --artifact-dir standalone-dist --output-dir standalone-dist
```

After extracting the source companion, run `sha256sum --check SHA256SUMS`.
On Debian, for example, run `dpkg-source -x sources/libffi/*.dsc` from the
extracted directory to unpack libffi with its Debian changes.

## Driver source archive

The Linux rehearsal produces one companion archive for all three targets, named
`dblift-<version>-driver-sources.tar.gz`. Its `manifest.json` identifies the
DBLift wheel by SHA-256 and maps each target's audited dependency wheel hashes
to the upstream archives in `sources/`. Release builds take the published
universal wheel from PyPI. In a PR or manual rehearsal each runner builds its
own wheel, so the companion records the Linux runner's DBLift wheel digest.
The Psycopg and pymssql checkouts include their wheel build recipes. In the
extracted directory, run `sha256sum --check SHA256SUMS` to verify the files.


### Rebuild pymssql with shared FreeTDS on Linux

Extract the companion in your current directory. Use the following command on a
Docker host to build two CPython 3.11 extension modules and `libsybdb.so.5` in
a new `relink-output/replacement` directory. The builder uses the verified
FreeTDS and pymssql sources from the companion. It needs network access for
pymssql's Python build dependencies.

```sh
mkdir -p relink-output
docker run --rm --platform linux/amd64 \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD:/kit:ro" -v "$PWD/relink-output:/out" \
  python:3.11-bookworm@sha256:44a0a52367a650db49c0a09d2ecf3abf3940061538a3ec6ae456ba251bd3b149 \
  sh /kit/relink-freetds-linux.sh /kit/sources /out/replacement
```

The script accepts an optional third argument naming a FreeTDS patch to apply
with `patch -p1` after checking both input archives. Keep the patch in the
mounted directory and pass its path under `/kit`.

On Debian 12 x86-64, extract the matching Linux CLI archive into a fresh
directory named `cli-copy`. Install the rebuilt files in that copy:

```sh
cp relink-output/replacement/pymssql/*.so cli-copy/_internal/pymssql/
cp relink-output/replacement/libsybdb.so.5 cli-copy/_internal/
DBLIFT_DB_URL='mssql+pymssql://standalone:standalone@127.0.0.1:1433/standalone' \
  DBLIFT_DB_CONNECTION_TIMEOUT=3 LD_DEBUG=libs \
  ./cli-copy/dblift --log-level debug db check-connection >relink-probe.log 2>&1
grep 'calling init: .*_internal/libsybdb.so.5' relink-probe.log
```

With an unused loopback port the connection check exits nonzero. The loader
line identifies the replacement library. This probe exercises the frozen CLI's
driver loading and connection attempt. A live SQL Server migration, builds on
other platforms, and reproduction of the original static wheel are separate checks.

### Rebuild pymssql with FreeTDS on Windows x64

Open the Visual Studio x64 Native Tools Command Prompt with CPython 3.11 x64,
CMake, Git, gperf and native Windows Perl available on PATH. The recipe builds
static OpenSSL 4.0.3 from the verified source archive in the companion and
uses it for both FreeTDS and pymssql. MSVC NMake is sufficient. The optional
jom tool parallelizes the OpenSSL library build.

From the extracted driver source companion, run the following against a new
output directory. Add the path of a FreeTDS patch as the final argument to
rebuild with local changes. The recipe verifies the original source archives,
applies the optional patch to a private copy and uses the upstream pymssql
build to link FreeTDS into the Windows SQL Server extensions. Pip needs network
access for the Python build dependencies.

```bat
python relink-freetds-windows.py sources replacement
```

Extract the matching Windows CLI ZIP into a fresh directory named `cli-copy`.
Copy both extension files into that copy before running the CLI.

```bat
copy /Y replacement\pymssql\*.pyd cli-copy\_internal\pymssql\
cli-copy\dblift.exe --version
```

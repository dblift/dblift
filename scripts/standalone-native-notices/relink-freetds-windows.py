"""Rebuild the two Windows x64 pymssql modules with the supplied FreeTDS source."""

import argparse
import hashlib
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from zipfile import ZipFile

FREETDS = "freetds-1.5.19"
PYMSSQL = "pymssql-8c23b48486077146b01abbe91614cf640202f1b9"
SOURCE_HASHES = {
    f"{FREETDS}.tar.gz": "ff70d0c8ae8dd23e7b1314274d6e9d30b479998415760b3fa656754b737c2bd6",
    "pymssql-2.4.6-8c23b48.tar.gz": "7c357e83054b66b91f356dd8ff6334295d9051c4d190c3a23ac940ec72ca547a",
    "openssl-4.0.3.tar.gz": "325b5c806167c13b40b1ffeadfe0248197c00eccc4cf123ec1e28d2d2fd216d9",
    "win-iconv-0.0.8.zip": "2c29910a86470b4695885e78390f960e586f524a89fe2fc5f2f5e257e690c328",
}


def stage_sources(sources, workspace):
    for name, digest in SOURCE_HASHES.items():
        # Upstream dev/build.py reuses the two native inputs under its cache names.
        staged = workspace / ("win-iconv.zip" if name == "win-iconv-0.0.8.zip" else name)
        shutil.copyfile(sources / name, staged)
        with staged.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch: {name}")


def apply_freetds_patch(workspace, patch):
    archive = workspace / f"{FREETDS}.tar.gz"
    with tempfile.TemporaryDirectory(dir=workspace) as folder:
        with tarfile.open(archive) as tar:
            tar.extractall(folder)
        tree = Path(folder) / FREETDS
        subprocess.run(["git", "apply", "-p1", "--", patch.resolve()], cwd=tree, check=True)
        # Upstream extracts this private copy immediately before it configures FreeTDS.
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(tree, arcname=FREETDS)


def build_openssl(work):
    with tarfile.open(work / "openssl-4.0.3.tar.gz") as tar:
        tar.extractall(work)
    source = work / "openssl-4.0.3"
    prefix = work / "openssl-prefix"
    subprocess.run(
        [
            "perl",
            "Configure",
            "VC-WIN64A",
            "no-shared",
            "no-asm",
            "no-tests",
            f"--prefix={prefix}",
            "--libdir=lib",
        ],
        cwd=source,
        check=True,
    )
    subprocess.run(["nmake", "build_generated"], cwd=source, check=True)
    make = ["jom", "-j", "4"] if shutil.which("jom") else ["nmake"]
    subprocess.run([*make, "build_libs"], cwd=source, check=True)
    subprocess.run(["nmake", "install_dev"], cwd=source, check=True)
    # OpenSSL's no-shared build omits the suffix that pymssql's static link requests.
    for name in ("libssl", "libcrypto"):
        shutil.copyfile(prefix / "lib" / f"{name}.lib", prefix / "lib" / f"{name}_static.lib")
    return prefix


def build(sources, output, patch):
    if os.path.lexists(output):
        raise ValueError(f"Output already exists: {output}")
    if not output.parent.is_dir():
        raise ValueError(f"Missing output directory parent: {output.parent}")
    if (
        sys.platform != "win32"
        or platform.machine().upper() != "AMD64"
        or sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 11)
        or struct.calcsize("P") != 8
    ):
        raise ValueError("Requires Windows x64 and CPython 3.11 x64")
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        stage_sources(sources, work)
        if patch is not None:
            apply_freetds_patch(work, patch)
        with tarfile.open(work / "pymssql-2.4.6-8c23b48.tar.gz") as tar:
            tar.extractall(work)
        project = work / PYMSSQL
        prefix = work / "deps"
        openssl = build_openssl(work)
        # FreeTDS uses CMake FindOpenSSL while pymssql uses its own library search.
        # Pin both to the freshly built static libraries instead of the system install.
        toolchain = work / "openssl.cmake"
        root = openssl.as_posix()
        toolchain.write_text(
            f'set(OPENSSL_INCLUDE_DIR "{root}/include" CACHE PATH "")\n'
            f'set(LIB_EAY_RELEASE "{root}/lib/libcrypto.lib" CACHE FILEPATH "")\n'
            f'set(SSL_EAY_RELEASE "{root}/lib/libssl.lib" CACHE FILEPATH "")\n',
            encoding="utf-8",
        )
        subprocess.run(
            [
                sys.executable,
                "dev/build.py",
                "--ws-dir",
                work,
                "--prefix",
                prefix,
                "--freetds-version",
                "1.5.19",
                "--cmake",
                shutil.which("cmake") or "cmake",
            ],
            cwd=project,
            env={
                **os.environ,
                "CMAKE_TOOLCHAIN_FILE": str(toolchain),
                "OPENSSL_ROOT_DIR": str(openssl),
            },
            check=True,
        )
        config = (work / f"{FREETDS}-build/include/config.h").read_text()
        if "#define HAVE_OPENSSL 1" not in config.splitlines():
            raise ValueError("FreeTDS was built without OpenSSL")
        env = {
            **os.environ,
            "PYMSSQL_OPENSSL": str(openssl),
            "PYMSSQL_FREETDS": str(prefix),
            "PYMSSQL_FREETDS_INCLUDEDIR": str(prefix / "include"),
            "PYMSSQL_FREETDS_LIBDIR": str(prefix / "lib"),
            "LINK_FREETDS_STATICALLY": "YES",
            "LINK_OPENSSL": "YES",
            "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_PYMSSQL": "2.4.6",
        }
        subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", work, "."],
            cwd=project,
            env=env,
            check=True,
        )
        wheel = work / "pymssql-2.4.6-cp311-cp311-win_amd64.whl"
        with tempfile.TemporaryDirectory(dir=output.parent) as staging, ZipFile(wheel) as archive:
            replacement = Path(staging) / "replacement"
            modules = replacement / "pymssql"
            modules.mkdir(parents=True)
            for name in ("_mssql", "_pymssql"):
                filename = f"{name}.cp311-win_amd64.pyd"
                data = archive.read(f"pymssql/{filename}")
                if name == "_mssql" and b"OpenSSL 4.0.3 " not in data:
                    raise ValueError("SQL Server extension lacks the expected static OpenSSL 4.0.3")
                (modules / filename).write_bytes(data)
            # Windows rename refuses an existing destination, including a concurrent build.
            replacement.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("patch", type=Path, nargs="?")
    args = parser.parse_args()
    build(args.sources, args.output, args.patch)

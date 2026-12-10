#!/usr/bin/env bash
# Download a single immutable release for the local manager.
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID == 0 ]] || { echo '请使用 root 运行。' >&2; exit 1; }
ref=
if [[ ${1:-} == --ref ]]; then
    ref="${2:-}"
    [[ "$ref" =~ ^[0-9a-f]{40}$ ]] || { echo '需要完整 Git 提交 SHA。' >&2; exit 2; }
    shift 2
fi
if ! command -v curl >/dev/null || ! command -v python3 >/dev/null || [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
    apt-get update -o Acquire::Retries=3
    DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl python3
fi
if [[ -z "$ref" ]]; then
    ref="$(curl --proto '=https' -fsSL --retry 3 --connect-timeout 10 --max-time 45 \
        https://api.github.com/repos/liucong552-art/hy2jieshu/commits/main |
        python3 -I -c 'import json,sys; print(json.load(sys.stdin)["sha"])')"
    [[ "$ref" =~ ^[0-9a-f]{40}$ ]] || { echo '无法确认 main 的提交。' >&2; exit 1; }
fi
root=/usr/local/lib/hy2jieshu/releases
install -d -m 0700 "$root"
release="$root/$ref"
python3 -I - "$root" "$ref" <<'PY'
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

MANIFEST = "release-files.json"
INDEX = ".fingerprints.json"
# Only archives published before the manifest was introduced use this list.
LEGACY_FILES = set("""hy2jieshu.sh hy2jieshu.py hy2-menu.py hy2-wg.py hy2.sh vpswg.sh natjichang.sh
traffic.py hy2-guard.py hy2-abuse.py shared-components.json wg-reconcile.py
portbw.py portbw-install.sh portbw-tbf.service socks5.py socks5-install.sh socks5-traffic.py
socks5-audit.py jieshu-portstate.py""".split())
MENU_FILES = {"hy2-menu-views.py", "hy2-socks-history.py", "hy2-socks-whitelist.py"}
FILE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")
MAX_FILE_BYTES = 4 * 1024 * 1024


class InvalidRelease(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest_files(data):
    files = json.loads(data)["files"]
    if (not isinstance(files, list) or not files or
            any(not isinstance(name, str) or not FILE_NAME.fullmatch(name) for name in files)):
        raise InvalidRelease("发布文件清单无效。")
    names = set(files)
    if (len(names) != len(files) or MANIFEST in names or not LEGACY_FILES <= names or
            (MENU_FILES & names and not MENU_FILES <= names)):
        raise InvalidRelease("发布文件清单不完整或包含重复文件。")
    return names


def regular_bytes(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise InvalidRelease(f"发布文件缺失或类型异常：{path.name}")
    return path.read_bytes()


def verify(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise InvalidRelease("发布目录缺失或类型异常。")
    names = manifest_files(regular_bytes(directory / MANIFEST)) | {MANIFEST}
    index = json.loads(regular_bytes(directory / INDEX))
    if not isinstance(index, dict) or index.keys() != names:
        raise InvalidRelease("缓存索引未覆盖完整发布包。")
    for name, expected in index.items():
        if digest(regular_bytes(directory / name)) != expected:
            raise InvalidRelease(f"缓存的源码指纹不一致：{name}")
    for item in json.loads(regular_bytes(directory / "shared-components.json"))["files"]:
        name = item["path"]
        if name in names and index[name] != item["sha256"]:
            raise InvalidRelease(f"复用组件 SHA256 不匹配：{name}")


def extract(archive_path, prepared, ref):
    with tarfile.open(archive_path, "r:gz") as archive:
        members = {}
        for member in archive:
            folder, _, name = member.name.partition("/")
            if folder != f"hy2jieshu-{ref}" or not FILE_NAME.fullmatch(name):
                continue
            members.setdefault(name, []).append(member)

        def read_member(name):
            found = members.get(name, ())
            if len(found) != 1 or not found[0].isfile() or found[0].size > MAX_FILE_BYTES:
                raise InvalidRelease(f"发布包中的文件缺失、重复或类型异常：{name}")
            with archive.extractfile(found[0]) as source:
                return source.read()

        if MANIFEST in members:
            manifest = read_member(MANIFEST)
            names = manifest_files(manifest)
        else:
            # Rebuild older releases from the archive, including the complete menu
            # bundle when present. Never infer completeness from an old cache index.
            names = LEGACY_FILES | (MENU_FILES if MENU_FILES & members.keys() else set())
            manifest = json.dumps({"files": sorted(names)}).encode()
        index = {}
        for name in sorted(names):
            data = read_member(name)
            (prepared / name).write_bytes(data)
            index[name] = digest(data)
        (prepared / MANIFEST).write_bytes(manifest)
        index[MANIFEST] = digest(manifest)
        (prepared / INDEX).write_text(json.dumps(index), encoding="utf-8")
        (prepared / "hy2jieshu.py").chmod(0o755)


def publish(root, target, prepared):
    backup = None
    if os.path.lexists(target):
        # Keep the previous cache until the new package has been fully validated.
        backup = Path(tempfile.mkdtemp(prefix=f".invalid.{target.name}.", dir=root)) / "release"
        target.rename(backup)
    try:
        prepared.rename(target)
    except OSError:
        if backup is not None:
            backup.rename(target)
        raise
    if backup is not None:
        print(f"已恢复固定发布缓存 {target.name}，原缓存保留于 {backup}。")


def ensure(root, ref):
    target = root / ref
    fd = os.open(root / ".release-cache.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            verify(target)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        else:
            return
        with tempfile.TemporaryDirectory(prefix=".download.", dir=root) as temporary:
            stage = Path(temporary)
            archive = stage / "release.tgz"
            subprocess.run(["curl", "--proto", "=https", "-fsSL", "--retry", "3",
                            "--connect-timeout", "10", "--max-time", "120",
                            f"https://codeload.github.com/liucong552-art/hy2jieshu/tar.gz/{ref}",
                            "-o", archive], check=True)
            prepared = stage / "prepared"
            prepared.mkdir(mode=0o700)
            extract(archive, prepared, ref)
            verify(prepared)
            publish(root, target, prepared)


if __name__ == "__main__":
    try:
        ensure(Path(sys.argv[1]), sys.argv[2])
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        sys.exit(f"发布缓存准备失败：{error}")
PY
export HY2JIESHU_BOOTSTRAPPED_REF="$ref"
exec python3 -I "$release/hy2jieshu.py" "$@"

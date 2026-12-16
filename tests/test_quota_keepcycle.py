"""Quota reset with preserved 30-day cycle remains an installed, safe helper."""
from pathlib import Path
import re
import os
import tempfile
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "hy2.sh"
HELPER = ROOT / "pq_keepcycle.sh"


class KeepCycleTest(unittest.TestCase):
    def test_bash_syntax(self):
        for path in (INSTALLER, HELPER):
            with self.subTest(path=path.name):
                subprocess.run(["bash", "-n", str(path)], check=True, timeout=25)

    def test_exact_same_generated_script(self):
        source = INSTALLER.read_text(encoding="utf-8")
        matches = re.findall(
            r'cat >"\$\{HY2_SBIN_DIR\}/pq_keepcycle.sh" <<\'EOF\'\n(.*?)\nEOF\n'
            r'\s+chmod 755 "\$\{HY2_SBIN_DIR\}/pq_keepcycle.sh"',
            source, flags=re.S,
        )
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0] + "\n", HELPER.read_text(encoding="utf-8"))
        self.assertIn('/usr/local/sbin/pq_keepcycle.sh', source)
        self.assertIn('    "${HY2_SBIN_DIR}/pq_add.sh" "${HY2_SBIN_DIR}/pq_keepcycle.sh"', source)

    def test_origin_schedule_and_zero_usage(self):
        s = HELPER.read_text(encoding="utf-8")
        for required in (
            'TOTAL="$ORIGINAL"',
            'USED=$((ORIGINAL - BYTES))',
            'hy2_pq_write_meta "$PORT" "$TOTAL" "$USED" "$BYTES"',
            '"$NEXT" "$INTERVAL" "$Q_CREATED" "$RESET_EPOCH"',
            'hy2_pq_rebuild_port "$PORT" "$BYTES"',
            'REBUILD_PENDING 0',
        ):
            self.assertIn(required, s)

    def test_lock_owner_backup_and_fail_closed(self):
        s = HELPER.read_text(encoding="utf-8")
        for required in (
            'HY2_LOCK_DIR}/temp.lock', "hy2_pq_lock",
            'OWNER_KIND', 'OWNER_TAG', 'ORIGINAL_LIMIT_BYTES',
            'pq-keepcycle-', 'BACKUP/quota.env',
            'BACKUP/node.env', 'trap', 'EXPIRE == START + DURATION',
        ):
            self.assertIn(required, s)
        self.assertNotIn('nft flush ruleset', s)
        self.assertNotIn('systemctl stop wg', s)
        self.assertNotIn('source "$TEMP_META"', s)

    @unittest.skipUnless(getattr(os, "geteuid", lambda: 1)() == 0, "requires root and nftables")
    def test_real_quota_and_rebuild_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = INSTALLER.read_text()
            def stage(name, text):
                for folder in ("/usr/local", "/var/lib", "/etc/hysteria", "/run/hy2", "/var/log/hy2", "/root"):
                    text = text.replace(folder, tmp + folder)
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            for name in ("common.sh", "quota-lib.sh"):
                body = src.split("/"+name+"\" <<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
                stage("usr/local/lib/hy2/"+name, body)
            stage("keep", HELPER.read_text())
            (root / "root").mkdir()
            subprocess.run(["unshare","-n","bash","-ec",KERNEL_CASE], cwd=root,
                           env=dict(PATH=os.environ["PATH"]), check=True, timeout=40)

    def test_existing_reset_anchor_is_not_recomputed(self):
        source = HELPER.read_text(encoding="utf-8")
        self.assertEqual(source.count('NEXT="'), 1)
        self.assertEqual(source.count('INTERVAL="'), 1)
        self.assertIn('NEXT < EXPIRE', source)


KERNEL_CASE = r'''
set -eu
source usr/local/lib/hy2/quota-lib.sh
ip link set lo up
probe_udp() {
  python3 - "$port" "$1" <<'PY'
import socket, sys
port, expected = int(sys.argv[1]), sys.argv[2]
for incoming in (True, False):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
        rx.bind(("127.0.0.1", port if incoming else 0))
        tx.bind(("127.0.0.1", 0 if incoming else port))
        rx.settimeout(0.3)
        try:
            tx.sendto(b"quota", rx.getsockname())
        except PermissionError:
            # Local nft OUTPUT drops can synchronously return EPERM.
            if incoming or expected != "blocked":
                raise
        try:
            data = rx.recv(16)
        except TimeoutError:
            assert expected == "blocked", "unexpected UDP loss"
        else:
            assert expected == "open" and data == b"quota", "unexpected UDP delivery"
print("UDP input/output", expected)
PY
}
hy2_ensure_runtime_dirs
port=43123
now=$(date +%s)
tag=hy2-temp-case
q=$(hy2_quota_meta_file "$port")
m=$(hy2_temp_meta_file "$tag")
total=$((60*1024**3))
hy2_write_meta "$m" TAG=$tag CREATE_EPOCH=$now EXPIRE_EPOCH=$((now+7200)) DURATION_SECONDS=7200 PORT=$port PQ_LIMIT_BYTES=$total
hy2_pq_add_managed_port "$port" "$total" temp "$tag" 7200 "$((now+7200))"
hy2_pq_unlock
probe_udp open
if HY2_EXPECT_INSTANCE=stale bash keep $port 0 --remaining; then exit 1; fi
bash keep $port 0.0 --remaining
test "$(hy2_pq_state $port)" = exhausted
probe_udp blocked
bash keep $port 11.63 --remaining
test "$(hy2_pq_snapshot $port)" = "active|$total|51936892027|12487617413"
probe_udp open
hy2_meta_upsert "$q" RESET_INTERVAL_SECONDS 3600
hy2_meta_upsert "$q" NEXT_RESET_EPOCH "$now"
if bash keep $port 5 --remaining; then exit 1; fi
test "$(hy2_meta_get "$q" LIMIT_BYTES)" = 12487617413
hy2_meta_upsert "$q" NEXT_RESET_EPOCH "$((now+3600))"
real=$(command -v nft)
export real
cat >nft <<'EOF'
#!/bin/bash
if [[ $1 == -f && $2 == *quota-rebuild* ]]; then
  echo invalid-nft | "$real" -f -
  exit 1
fi
exec "$real" "$@"
EOF
chmod +x nft
if PATH="$PWD:$PATH" bash keep $port 5 --remaining; then exit 1; fi
test "$(hy2_meta_get "$q" REBUILD_PENDING)" = 1
probe_udp blocked
if bash keep $port 1 --remaining; then exit 1; fi
test "$(hy2_meta_get "$q" LIMIT_BYTES)" = 5368709120
hy2_pq_save_one "$q"
test "$(hy2_meta_get "$q" REBUILD_PENDING)" = 0
test "$(hy2_pq_state $port)" = active
test "$(hy2_pq_snapshot $port)" = "active|$total|59055800320|5368709120"
probe_udp open
'''


if __name__ == "__main__":
    unittest.main()

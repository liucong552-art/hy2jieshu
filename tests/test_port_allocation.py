"""Exercise the HY2 installer's generated allocator, without host networking."""
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "hy2.sh").read_text(encoding="utf-8")
COLLECT = "hy2_collect_used_ports() {" + SOURCE.split(
    "hy2_collect_used_ports() {", 1)[1].split("\n}", 1)[0] + "\n}\n"
ALLOCATE = SOURCE.split("declare -A FAILED_PORTS=()", 1)[1].split(
    "  CURRENT_ATTEMPT_ACTIVE=1", 1)[0]
SCRIPT = r'''
set -euo pipefail
HY2_TEMP_STATE_DIR=nodes HY2_QUOTA_STATE_DIR=quota HY2_IPLIMIT_STATE_DIR=ip
HY2_TEMP_CFG_DIR=cfg
PORT_START=$1 PORT_END=$2 MAX_START_RETRIES=1
hy2_die() { echo "$*" >&2; exit 1; }
hy2_main_port() { echo 443; }
hy2_meta_get() { sed -n 's/^PORT=//p' "$1"; }
hy2_acquire_lock_fd() { exec 6>"$2"; flock -w 1 6; }
ss() {
  [[ "$*" == "-H -lntu" ]] || return 1
  echo "tcp LISTEN 0 128 0.0.0.0:40000 0.0.0.0:*"
  echo "udp UNCONN 0 0 [::]:40001 [::]:*"
}
''' + COLLECT.replace('/usr/local/lib/jieshu-portstate.py', './ports.py').replace(
    '/var/lib/socks5-manager', './socks') + r'''
declare -A FAILED_PORTS=()
''' + ALLOCATE.replace('/run/lock', './lock') + r'''
  echo "$PORT"
done
'''


class PortAllocationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'nodes').mkdir()
        (self.root / 'nodes/hy2-temp-tmp-existing.env').write_text('PORT=40002\n')

    def allocate(self, first=40000, last=40003, reject=False):
        result = subprocess.run(['bash', '-s', '--', str(first), str(last)], input=SCRIPT,
                                cwd=self.root, text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode == 0, not reject, result.stderr)
        return result.stdout.strip()

    def test_standalone_skips_ipv4_tcp_ipv6_udp_and_metadata(self):
        self.assertEqual(self.allocate(), '40003')
        for port in (40000, 40001, 40002):
            self.allocate(port, port, reject=True)

    def test_shared_checker_runs_under_lock_and_respects_fixed_port(self):
        (self.root / 'ports.py').write_text(r'''
import fcntl
import sys
with open('lock/jieshu-ports.lock', 'a') as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        sys.exit('inventory must run under shared lock')
if sys.argv[1] == 'blocked':
    print('40000\n40001')
elif sys.argv[1:] != ['check', '40003']:
    sys.exit(1)
''')
        self.assertEqual(self.allocate(), '40003')
        self.assertEqual(self.allocate(40003, 40003), '40003')
        self.allocate(40000, 40000, reject=True)
        # Never release ownership before the node record is published.
        writer = SOURCE.split('hy2_write_meta "$META" "${META_LINES[@]}"', 1)[1]
        self.assertTrue(writer.lstrip().startswith("exec 6>&-"))

    def test_missing_or_failed_inventory_does_not_allocate(self):
        (self.root / 'socks/nodes').mkdir(parents=True)
        (self.root / 'socks/nodes/user.json').write_text('{"port":40000}')
        self.allocate(reject=True)
        (self.root / 'ports.py').write_text("raise SystemExit(1)\n")
        self.allocate(reject=True)
        self.allocate(40003, 40003, reject=True)


if __name__ == "__main__":
    unittest.main()

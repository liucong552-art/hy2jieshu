"""Quota reset with preserved 30-day cycle remains an installed, safe helper."""
from pathlib import Path
import re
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

    def test_existing_reset_anchor_is_not_recomputed(self):
        source = HELPER.read_text(encoding="utf-8")
        self.assertEqual(source.count('NEXT="'), 1)
        self.assertEqual(source.count('INTERVAL="'), 1)
        self.assertIn('NEXT < EXPIRE', source)


if __name__ == "__main__":
    unittest.main()

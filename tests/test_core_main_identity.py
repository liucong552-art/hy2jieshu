"""Exercise the generated main-node preflight and atomic metadata write offline."""
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "hy2.sh").read_text(encoding="utf-8")
MAIN = SOURCE.split('cat >"/root/onekey_hy2_main_tls.sh" <<\'EOF\'\n', 1)[1].split('\nEOF\n', 1)[0]
MENU = runpy.run_path(str(ROOT / "hy2-menu.py"))
OWNER = "a" * 32
ORIGINAL = "MAIN_PORT=443\nMAIN_PASSWORD=fixture\nINSTALL_EPOCH=1700000000\n"


def section(text, start, end):
    offset = text.index(start)
    return text[offset:text.index(end, offset)]


# Exercise real reader, caller and writer. Do not touch services or the host TBF registry.
SCRIPT = """
set -Eeuo pipefail
umask 077
HY2_MAIN_STATE_FILE=node/main.env
HY2_MAIN_PASSWORD_FILE=node/main.password
HY_LISTEN=0.0.0.0:443 HY_DOMAIN=update.example.com ACME_EMAIL= ACME_SH_VERSION=test
MASQ_URL=https://example.com ENABLE_SALAMANDER=0 SALAMANDER_PASSWORD= NODE_NAME=test
HYSTERIA_VERSION=v2.14.0 HYSTERIA_UPDATE_POLICY=install-only
ROTATE_CREDENTIALS=$1
hy2_die() { echo "$*" >&2; exit 1; }
""" + section(SOURCE, "hy2_write_meta() {", "hy2_meta_upsert() {") + section(
    SOURCE, "hy2_parse_port_from_listen() {", "hy2_parse_port_from_cfg() {"
) + section(MAIN, "previous_main_identity() {", "\nmain() {").replace(
    "/var/lib/portbw-tbf/policies.json", "policies.json"
) + "\nupdate() {\n" + section(MAIN, "  local main_port previous", "  begin_transaction") + """
  local main_password runtime_version=v2.14.0 crt=cert key=key
  main_password="$(cat "$HY2_MAIN_PASSWORD_FILE")"
""" + section(MAIN, '  hy2_write_meta "$HY2_MAIN_STATE_FILE"', "  systemctl daemon-reload") + """
}
update
"""


class MainIdentityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.meta = self.root / "node/main.env"
        self.meta.parent.mkdir()
        (self.root / "node/main.password").write_bytes(b"fixture\n")
        self.policy = self.root / "policies.json"

    def update(self, previous, policy=None, *, rotate=False, reject=False):
        if previous is not None:
            self.meta.write_bytes(previous.encode())
        if policy is not None:
            self.policy.write_text(json.dumps({"version": 1, "ports": {"443": policy}}), encoding="utf-8")
        before = self.policy.read_bytes() if self.policy.exists() else None
        result = subprocess.run(["bash", "-s", "--", str(int(rotate))], input=SCRIPT, cwd=self.root,
                                capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(self.policy.read_bytes() if self.policy.exists() else None, before)
        if reject:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("核验失败", result.stderr)
            self.assertEqual(self.meta.read_bytes(), previous.encode())
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            return MENU["DATA"]["fields"](self.meta)

    def test_owned_limit_stays_manageable_after_core_update(self):
        policy = {"owner": OWNER, "base": {"up": 10, "down": 10}}
        meta = self.update(ORIGINAL + f"PORTBW_OWNER={OWNER}\n", policy)
        identity = MENU["DATA"]["identity"]
        expected = identity(dict(MAIN_PORT="443", MAIN_PASSWORD="fixture", INSTALL_EPOCH="1700000000"))
        self.assertEqual(identity(meta), expected)
        self.assertEqual(meta["HYSTERIA_RUNTIME_VERSION"], "v2.14.0")
        self.assertEqual(meta["PORTBW_OWNER"], OWNER)
        node = dict(kind="hy2", main=True, instance=expected, meta=meta)
        with patch.dict(MENU["HELPER"], snapshot=lambda *_: ({"*": OWNER}, policy, "")):
            env, _ = MENU["scope"](SimpleNamespace(Failure=RuntimeError), "443", "limit", node, True, remove=True)
        self.assertEqual(env["HY2_SCOPE"], "node")

    def test_no_adoption_by_port_alone(self):
        for policy in ({"owner": OWNER}, {"base": {"up": 10}}):
            with self.subTest(policy=policy):
                meta = self.update(ORIGINAL, policy)
                self.assertEqual(meta["INSTALL_EPOCH"], "1700000000")
                self.assertNotIn("PORTBW_OWNER", meta)

    def test_first_install_and_no_active_policy(self):
        self.assertNotIn("PORTBW_OWNER", self.update(None))
        meta = self.update(ORIGINAL + f"PORTBW_OWNER={OWNER}\n")
        self.assertEqual(meta["PORTBW_OWNER"], OWNER)

    def test_conflicts_are_rejected_before_rewrite(self):
        owned = ORIGINAL + f"PORTBW_OWNER={OWNER}\n"
        for previous in (owned + f"PORTBW_OWNER={OWNER}\n", ORIGINAL + "PORTBW_OWNER=broken\n",
                         owned.replace("fixture", "changed")):
            with self.subTest(previous=previous):
                self.update(previous, {"owner": OWNER}, reject=True)
        self.update(owned, {"owner": "b" * 32}, reject=True)
        self.update(owned, {"owner": OWNER}, rotate=True, reject=True)


if __name__ == "__main__":
    unittest.main()

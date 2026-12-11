"""Exercise deployment changes without touching systemd or host paths."""
from argparse import Namespace
import base64
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

SOURCE = Path(__file__).resolve().parents[1] / "hy2jieshu.py"
spec = importlib.util.spec_from_file_location("installer", SOURCE)
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)
menu_spec = importlib.util.spec_from_file_location("menu", SOURCE.with_name("hy2-menu.py"))
menu = importlib.util.module_from_spec(menu_spec)
menu_spec.loader.exec_module(menu)
VPS_KEY = "A" * 43 + "="
NAT_KEY = "B" * 43 + "="


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        artifacts = {name: (label, files, (root / name,))
                     for name, (label, files, _) in manager.COMPONENTS.items()}
        for key, value in {"STATE": root, "VERSIONS": root / "versions.json",
                           "PENDING": root / "pending.json", "COMPONENTS": artifacts,
                           "WGS": root / "wireguard", "WG_RECEIPT": root / "wg-receipt.json",
                           "NAT_INTENT": root / "nat-init.json", "BIN": root,
                           "ENTRY": root / "entry", "REF": "a" * 40}.items():
            context = patch.object(manager, key, value)
            context.start()
            self.addCleanup(context.stop)

    def installed_wg(self, gateway=None):
        directory = manager.WGS / "wg-nat.jieshu"
        directory.mkdir(parents=True, exist_ok=True)
        manager.save(directory / "state.json", {"identity": VPS_KEY, "address": "10.66.66.3/24",
                                                  "peers": {"gateway": gateway} if gateway else {}})
        (manager.WGS / "wg-nat.env").write_text("WG_PORT=51827\n", encoding="utf-8")
        manager.COMPONENTS["wg"][2][0].write_text("installed", encoding="utf-8")

    def test_first_wg_install_displays_pinned_command_and_resume_repeats_it(self):
        calls = []

        def install(name, options, updating):
            calls.append((name, updating))
            if name == "wg":
                self.installed_wg()
            else:
                manager.COMPONENTS[name][2][0].touch()

        args = Namespace(wg_port=51827)
        initial, again = StringIO(), StringIO()
        with patch.object(manager, "publish"), patch.object(manager, "install_component", side_effect=install), \
                patch.object(manager, "first_setup", return_value={"domain": "hy2.example.org"}):
            with redirect_stdout(initial):
                manager.start(["wg", "traffic"], args)
            plan = manager.read(manager.PENDING)
            with redirect_stdout(again):
                manager.resume()
        self.assertEqual(calls, [("hy2", False), ("wg", False)])
        self.assertEqual(plan["remaining"], ["traffic"])
        self.assertTrue(plan["wait_wg"])
        for output in (initial, again):
            self.assertIn(f"本机 WireGuard 公钥：{VPS_KEY}", output.getvalue())
            self.assertIn(f"--ref {manager.REF} enroll {plan['id']} {VPS_KEY} hy2.example.org 51827", output.getvalue())

    def test_advanced_menu_reads_active_and_passive_options(self):
        cases = [
            (["1", "51827", "y", "51821", "nat.example.org:62021"],
             {"wg_port": 51827, "active": True, "nat_listen": 51821, "nat_endpoint": "nat.example.org:62021"}),
            (["1", "", "n", "192.0.2.12"], {"active": False, "endpoint": "192.0.2.12"}),
        ]
        for answers, expected in cases:
            with self.subTest(answers=answers), patch.object(manager, "installed", return_value=False), \
                    patch.object(manager, "start") as start, patch("builtins.input", side_effect=answers):
                menu.install_role(manager, "advanced")
            selected, options = start.call_args.args
            self.assertEqual(selected, {"wg"})
            self.assertEqual({name: getattr(options, name) for name in expected}, expected)

    def test_active_nat_registration_outputs_pinned_hy2_callback(self):
        receipt = {"key": NAT_KEY, "address": "10.66.66.3/24", "endpoint": "nat.example.org:62021"}
        args = manager.parse(["enroll", "a" * 24, VPS_KEY, "-", "51827", "--nat-listen", "51821",
                              "--nat-endpoint", receipt["endpoint"]])
        output = StringIO()
        with patch.object(manager, "prepare_exit") as prepare, patch.object(
                manager, "run", return_value=json.dumps(receipt)) as invoke, redirect_stdout(output):
            manager.enroll(args)
        prepare.assert_called_once_with(51821)
        self.assertEqual(invoke.call_args.args[2], "wg-exit")
        self.assertIn("--endpoint=-", invoke.call_args.args)
        self.assertEqual(invoke.call_args.kwargs["env"], {"WG_NAT_ENDPOINT": receipt["endpoint"]})
        self.assertIn("【第 2 次复制】", output.getvalue())
        self.assertIn(f"--ref {manager.REF} finish {args.plan_id} {VPS_KEY} {NAT_KEY} 10.66.66.3/24 "
                      "nat.example.org:62021", output.getvalue())

    def test_existing_nat_skips_initialization(self):
        state = manager.WGS / "wg-exit.jieshu/state.json"
        state.parent.mkdir(parents=True)
        state.write_text("{}", encoding="utf-8")
        shared = manager.BIN / "jieshu-wg"
        shared.write_text("existing", encoding="utf-8")
        with patch.object(manager.runpy, "run_path", return_value={"COORDINATOR_SHA": manager.digest(shared)}), \
                patch.object(manager, "run") as invoke:
            manager.prepare_exit(51821)
        invoke.assert_not_called()
        self.assertFalse(manager.NAT_INTENT.exists())

    def test_finish_checks_identity_resumes_and_can_be_repeated(self):
        self.installed_wg()
        plan = {"ref": manager.REF, "id": "b" * 24, "wait_wg": True, "remaining": [], "options": {}}
        manager.save(manager.PENDING, plan)
        args = Namespace(plan_id=plan["id"], vps_key=VPS_KEY, nat_key=NAT_KEY,
                         address="10.66.66.3/24", endpoint="-")
        with patch.object(manager, "run") as invoke, patch.object(manager, "publish"):
            with self.assertRaisesRegex(manager.Failure, "待办计划"):
                manager.finish(Namespace(**{**vars(args), "plan_id": "c" * 24}))
            with self.assertRaisesRegex(manager.Failure, "另一台 VPS"):
                manager.finish(Namespace(**{**vars(args), "vps_key": NAT_KEY}))
            invoke.assert_not_called()
            manager.finish(args)
            first = invoke.call_args
            self.assertEqual(first.args[:3], (manager.BIN / "hy2-wg", "apply", VPS_KEY))
            self.assertEqual(json.loads(base64.b64decode(first.args[3])),
                             {"key": NAT_KEY, "address": args.address, "endpoint": "-"})
            self.assertFalse(manager.PENDING.exists())
            self.installed_wg({"key": NAT_KEY, "host": "", "port": None})
            manager.finish(args)
            self.assertEqual(invoke.call_args, call(manager.BIN / "hy2-wg", "health", timeout=45))

    def test_paired_update_does_not_enter_enrollment(self):
        self.installed_wg({"key": NAT_KEY, "host": "", "port": None})
        manager.save(manager.VERSIONS, {"wg": {"sha": "b" * 40, "fingerprint": "old",
                                             "installed": manager.signatures("wg")}})
        with patch.object(manager, "publish"), patch.object(manager, "script") as script, \
                patch.object(manager, "print_nat_line") as instructions:
            manager.start(None)
        self.assertEqual(script.call_args_list, [call("vpswg.sh", "refresh", "51820"), call("natjichang.sh")])
        instructions.assert_not_called()
        self.assertFalse(manager.PENDING.exists())
        self.assertEqual(manager.vps_wg_state()["peers"]["gateway"]["key"], NAT_KEY)

    def test_unchanged_component_skips_service_installer(self):
        artifact = manager.COMPONENTS["portbw"][2][0]
        artifact.write_text("already installed")
        manager.save(manager.VERSIONS, {"portbw": {
            "sha": "b" * 40, "fingerprint": manager.fingerprint("portbw"),
            "installed": manager.signatures("portbw")}})
        with patch.object(manager, "publish") as publish, patch.object(manager, "install_component") as install:
            manager.start(None)
        install.assert_not_called()
        self.assertTrue(publish.called)
        self.assertFalse(manager.PENDING.exists())

    def test_resume_retries_only_incomplete_component(self):
        artifact = manager.COMPONENTS["socks5"][2][0]

        def install(*args):
            artifact.write_text("installed")

        with patch.object(manager, "publish"), patch.object(
                manager, "install_component", side_effect=manager.Failure("test transient failure")):
            with self.assertRaises(manager.Failure):
                manager.start(["socks5"])
        self.assertEqual(manager.read(manager.PENDING)["working"], "socks5")
        with patch.object(manager, "publish"), patch.object(manager, "install_component", side_effect=install):
            manager.resume()
        self.assertEqual(manager.read(manager.VERSIONS)["socks5"]["sha"], manager.REF)
        self.assertFalse(manager.PENDING.exists())

    def test_untracked_install_is_rejected_before_creating_plan(self):
        manager.COMPONENTS["socks5"][2][0].write_text("independent")
        with patch.object(manager, "install_component") as install:
            with self.assertRaisesRegex(manager.Failure, "全新部署"):
                manager.start(["socks5"])
        self.assertFalse(manager.PENDING.exists())
        install.assert_not_called()

    def test_subscription_preserves_native_scheme_and_skips_exhausted_nodes(self):
        root = Path(self.temp.name)
        main = root / "main.url"
        main.write_text("hy2://main.example\n")
        temp = root / "test.url"
        temp.write_text("hysteria2://temp.example\n")
        good = dict(kind="hy2", status="运行中", guard="正常", left=None, firewall="无", label="HY2", wg=None)
        nodes = [dict(good, main=True), dict(good, main=False, path=temp.with_suffix(".env")),
                 dict(good, main=False, path=root / "not-read.env", left=0)]
        output = root / "subscription.txt"
        with patch.object(menu, "MAIN_LINK", main), patch.object(menu, "ACTIVE_SUBSCRIPTION", output), \
                patch.dict(menu.VIEWS, {"snapshot": lambda _: (0, nodes)}), redirect_stdout(StringIO()):
            menu.subscriptions(manager)
        self.assertEqual(base64.b64decode(output.read_bytes()),
                         b"hy2://main.example\nhysteria2://temp.example")

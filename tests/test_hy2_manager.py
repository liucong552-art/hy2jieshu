"""Exercise deployment changes without touching systemd or host paths."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "hy2jieshu.py"
spec = importlib.util.spec_from_file_location("installer", SOURCE)
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        artifacts = {name: (label, files, (root / name,))
                     for name, (label, files, _) in manager.COMPONENTS.items()}
        for key, value in {"STATE": root, "VERSIONS": root / "versions.json",
                           "PENDING": root / "pending.json", "COMPONENTS": artifacts,
                           "ENTRY": root / "entry", "REF": "a" * 40}.items():
            context = patch.object(manager, key, value)
            context.start()
            self.addCleanup(context.stop)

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

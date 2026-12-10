from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import runpy
import shutil
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
REF = "a" * 40
LOADER = (ROOT / "hy2jieshu.sh").read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
BOOTSTRAP = {"__name__": "release_cache_test"}
exec(compile(LOADER, str(ROOT / "hy2jieshu.sh"), "exec"), BOOTSTRAP)
MANAGER = runpy.run_path(str(ROOT / "hy2jieshu.py"))["main"].__globals__


class ReleaseCacheTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.release = self.root / REF
        self.archive = self.root / "fixture.tgz"
        self.files = set(json.loads((ROOT / "release-files.json").read_bytes())["files"]) | {"future-menu-plugin.py"}
        self.download = Mock(side_effect=lambda command, **_: shutil.copyfile(self.archive, command[-1]))
        override = patch.dict(BOOTSTRAP, {"subprocess": SimpleNamespace(run=self.download)})
        override.start()
        self.addCleanup(override.stop)

    def make_archive(self, files, *, with_manifest=True, omit=(), link=None):
        bundled = {name: f"# archive content for {name}".encode() for name in files if name not in omit}
        bundled["shared-components.json"] = b'{"files": []}'
        if with_manifest:
            bundled["release-files.json"] = json.dumps({"files": sorted(files)}).encode()
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, value in bundled.items():
                member = tarfile.TarInfo(f"hy2jieshu-{REF}/{name}")
                if name == link:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "/etc/passwd"
                    archive.addfile(member)
                else:
                    member.size = len(value)
                    archive.addfile(member, BytesIO(value))

    def ensure(self):
        with redirect_stdout(StringIO()):
            BOOTSTRAP["ensure"](self.root, REF)

    def old_subset(self):
        self.release.mkdir()
        index = {}
        for name in BOOTSTRAP["LEGACY_FILES"]:
            data = f"old extractor: {name}".encode()
            (self.release / name).write_bytes(data)
            index[name] = BOOTSTRAP["digest"](data)
        (self.release / ".fingerprints.json").write_text(json.dumps(index))

    def test_legacy_cache_is_replaced_and_future_dependency_is_downloaded(self):
        self.old_subset()
        expected_backup = (self.release / "hy2-menu.py").read_bytes()
        self.make_archive(self.files)
        self.ensure()
        self.ensure()
        names = json.loads((self.release / ".fingerprints.json").read_bytes())
        self.assertEqual(set(names), self.files | {"release-files.json"})
        self.assertEqual((self.release / "future-menu-plugin.py").read_text(), "# archive content for future-menu-plugin.py")
        backups = list(self.root.glob(f".invalid.{REF}.*/release/hy2-menu.py"))
        self.assertEqual([path.read_bytes() for path in backups], [expected_backup])
        self.download.assert_called_once()

    def test_manifestless_releases_use_their_actual_menu_bundle(self):
        for files in (BOOTSTRAP["LEGACY_FILES"], BOOTSTRAP["LEGACY_FILES"] | BOOTSTRAP["MENU_FILES"]):
            with self.subTest(files=files):
                self.make_archive(files, with_manifest=False)
                with TemporaryDirectory() as dest:
                    root = Path(dest)
                    BOOTSTRAP["ensure"](root, REF)
                    manifest = json.loads((root / REF / "release-files.json").read_bytes())
                    self.assertEqual(set(manifest["files"]), files)

    def test_failed_download_or_missing_archive_file_preserves_old_cache(self):
        self.old_subset()
        old = (self.release / ".fingerprints.json").read_bytes()
        for omit, link in ((["hy2-menu-views.py"], None), ([], "hy2-menu-views.py")):
            with self.subTest(omit=omit, link=link):
                self.make_archive(self.files, omit=omit, link=link)
                with self.assertRaisesRegex(ValueError, "hy2-menu-views.py"):
                    self.ensure()
                self.assertEqual((self.release / ".fingerprints.json").read_bytes(), old)
        self.download.side_effect = OSError("offline")
        with self.assertRaisesRegex(OSError, "offline"):
            self.ensure()
        self.assertEqual((self.release / ".fingerprints.json").read_bytes(), old)
        self.assertEqual(list(self.root.glob('.download.*')), [])

    def test_missing_corrupt_and_symlinked_cache_files_are_recovered(self):
        self.make_archive(self.files)
        self.ensure()
        file = self.release / "hy2-menu-views.py"
        file.unlink()
        self.ensure()
        file.write_bytes(b"corrupt menu dependency")
        self.ensure()
        file.unlink()
        file.symlink_to(self.root / "not-a-release-file")
        self.ensure()
        self.assertFalse(file.is_symlink())
        self.assertEqual(file.read_text(), "# archive content for hy2-menu-views.py")
        self.assertEqual(self.download.call_count, 4)

    def test_publish_failure_reinstates_previous_directory(self):
        self.old_subset()
        prepared = self.root / "prepared"
        prepared.mkdir()
        original_rename = Path.rename

        def interrupted(path, destination):
            if path == prepared:
                raise OSError("publish failed")
            return original_rename(path, destination)

        with patch.object(Path, "rename", interrupted):
            with self.assertRaisesRegex(OSError, "publish failed"):
                BOOTSTRAP["publish"](self.root, self.release, prepared)
        self.assertTrue((self.release / "hy2-menu.py").is_file())

    def test_manager_requires_the_entire_menu_bundle(self):
        self.make_archive(self.files)
        self.ensure()
        MANAGER["verify_release"](self.release)
        manifest = self.release / "release-files.json"
        names = json.loads(manifest.read_bytes())["files"]
        manifest.write_text(json.dumps({"files": [name for name in names if not name.startswith("hy2-socks-")]}))
        with self.assertRaisesRegex(MANAGER["InvalidRelease"], "清单缺少必要文件"):
            MANAGER["verify_release"](self.release)

    def test_repository_manifest_lists_all_current_runtime_files(self):
        names = BOOTSTRAP["manifest_files"]((ROOT / "release-files.json").read_bytes())
        self.assertTrue(BOOTSTRAP["MENU_FILES"] <= names)
        self.assertTrue(all((ROOT / name).is_file() for name in names))

    def test_old_loader_invocation_recovers_once_and_keeps_the_action(self):
        self.old_subset()
        recover = Mock()
        with patch.dict(MANAGER, {"SOURCE": self.release, "RELEASES": self.root, "REF": REF,
                                  "recover_release": recover}), patch("os.geteuid", return_value=0), \
                patch.dict("os.environ", clear=True), redirect_stderr(StringIO()):
            MANAGER["main"](["update", "--apply-release"])
            with patch.dict("os.environ", {"HY2JIESHU_BOOTSTRAPPED_REF": REF}):
                with self.assertRaises(MANAGER["InvalidRelease"]):
                    MANAGER["main"](["update", "--apply-release"])
        recover.assert_called_once_with(["update", "--apply-release"])

    def test_resume_uses_original_ref_through_cache_recovery(self):
        pending = "b" * 40
        script = Mock()
        with patch.dict(MANAGER, {"REF": REF, "deployment_lock": nullcontext, "script": script,
                                  "read": Mock(return_value={"ref": pending})}):
            MANAGER["resume"]()
        script.assert_called_once_with("hy2jieshu.sh", "--ref", pending, "resume")

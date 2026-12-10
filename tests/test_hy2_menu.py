from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
import re
import runpy
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
MENU = runpy.run_path(str(ROOT / "hy2-menu.py"))["menu"].__globals__
HISTORY = runpy.run_path(str(ROOT / "hy2-socks-history.py"))["menu"].__globals__
INSTANCE = "a" * 32


class CommandError(Exception):
    pass


def api(*installed, hy2=True):
    return SimpleNamespace(Failure=CommandError, run=Mock(), MAIN=Mock(is_file=Mock(return_value=hy2)),
                           PENDING=Mock(exists=Mock(return_value=False)), status=Mock(), main=Mock(),
                           installed=lambda component: component in installed)


def node(kind, port, delta=1000, tag=None, **values):
    return dict(kind=kind, port=port, public=port, tag=tag or f"test-{port}", expiry=int(time.time()) + delta,
                state="active" if kind == "hy2" else "运行中", listening="yes", landing="local", family="4",
                total="2.00 GiB", used="1.00 GiB", left="1.00 GiB", percent="50.00%", quota="正常",
                ttl="1小时", expires="2026-12-10 23:00:00", ip="未启用", access="—", bw="—", wg="—",
                unit=f"test-{port}.service", phase="active", instance=INSTANCE, meta={}, **values)


class MenuTests(unittest.TestCase):
    def simulate(self, action, answers):
        out = StringIO()
        with redirect_stdout(out), patch("builtins.input", side_effect=answers) as read:
            action()
        self.assertEqual(read.call_count, len(answers))
        return out.getvalue()

    def test_main_port_audit_nested_returns_and_recovers_after_failure(self):
        app = api("socks5", hy2=False)
        account = node("socks5", 41037)
        app.run.side_effect = [CommandError("审计暂时不可用"), None, None, None]
        with patch.dict(MENU, {"snapshot": Mock(return_value=[account])}):
            output = self.simulate(lambda: MENU["menu"](app), [
                "41037", "15", "oops", "1", "7", "1", "8", "2", "4", "3", "5", "0", "0", "0", "0",
            ])
        self.assertIn("审计暂时不可用", output)
        self.assertIn("请选择列表里的编号", output)
        scope = {"JIESHU_EXPECT_INSTANCE": INSTANCE}
        self.assertEqual(app.run.call_args_list, [
            call("socks5", "access", "test-41037", 7, env=scope),
            call("socks5", "access", "test-41037", 8, env=scope),
            call("socks5", "access-domains", "test-41037", 4, env=scope),
            call("socks5", "access-errors", "test-41037", 5, "--all", env=scope),
        ])
        self.assertEqual(output.count("—— hy2jieshu 管理 ——"), 2)

    def test_node_refresh_cancel_and_failure_then_exit_after_delete(self):
        app = api()
        original = node("hy2", 41036)
        updated = dict(original, quota="用尽")
        app.run.side_effect = [None, CommandError("清理未完成"), None]
        with patch.dict(MENU, {"snapshot": Mock(side_effect=[[updated], [updated], [updated]]),
                               "node_lock": nullcontext, "check_hy2_identity": Mock()}):
            output = self.simulate(lambda: MENU["node_menu"](app, original), ["5", "12", "no", "12", "yes", "12", "yes"])
        self.assertIn("用尽", output)
        self.assertIn("清理未完成", output)
        cleanup = call("hy2_cleanup_one.sh", original["tag"], env={"FORCE": "1", "HY2_TEMP_LOCK_HELD": "1"})
        self.assertEqual(app.run.call_args_list, [call("hy2_audit.sh", "--occupancy", 41036), cleanup, cleanup])

    def test_overview_keeps_filters_and_order_after_node_and_invalid_port(self):
        app = api("socks5")
        nodes = [node("hy2", 41036), node("socks5", 41037, 2000), node("socks5", 41038, 1000)]
        draw, manage = Mock(), Mock()
        with patch.dict(MENU, {"snapshot": Mock(return_value=nodes), "table": draw, "node_menu": manage}):
            output = self.simulate(lambda: MENU["overview"](app), ["F", "4", "S", "2", "41038", "oops", "0"])
        self.assertEqual([[r[0] for r in c.args[1]] for c in draw.call_args_list], [
            [41036, 41037, 41038], [41037, 41038], [41038, 41037], [41038, 41037], [41038, 41037],
        ])
        self.assertIn("未完成", output)
        manage.assert_called_once_with(app, nodes[2])

    def test_port_collision_requires_selection_and_can_return(self):
        direct = node("hy2", 41036)
        mapped = dict(node("socks5", 41037), public=41036)
        self.simulate(lambda: self.assertIsNone(MENU["find"]([direct, mapped], "41036")), ["0"])
        self.simulate(lambda: self.assertIs(MENU["find"]([direct, mapped], "41036"), mapped), ["2"])

    def test_overview_passes_the_displayed_instance_when_a_port_is_reused(self):
        app = api("socks5")
        original = node("socks5", 41037)
        replacement = dict(original, instance="b" * 32)
        snap = Mock(side_effect=[[original], [replacement]])
        manage = Mock()
        with patch.dict(MENU, {"snapshot": snap, "node_menu": manage}):
            self.simulate(lambda: MENU["overview"](app), ["41037", "0"])
        manage.assert_called_once_with(app, original)

    def test_reused_port_does_not_retarget_open_socks_node_menu(self):
        app = api("socks5", hy2=False)
        shown = node("socks5", 41037)
        replacement = dict(shown, instance="b" * 32)
        with patch.dict(MENU, {"snapshot": Mock(return_value=[replacement])}):
            output = self.simulate(lambda: MENU["node_menu"](app, shown), ["1", "13", "0"])
        self.assertIn("原节点已不存在或实例已变化", output)
        app.run.assert_not_called()

    def test_narrow_chinese_table_has_one_frame_and_aligned_color(self):
        out = StringIO()
        out.isatty = lambda: True
        draw = MENU["table"]
        with patch.dict(draw.__globals__, {"terminal_width": lambda: 40}), redirect_stdout(out), \
                patch.dict("os.environ", {"TERM": "xterm"}, clear=True):
            draw(("节点与监听", "状态", "端口"),
                 [("较长的中文节点名称与公网地址 192.0.2.5\n第二行内容", "运行中", 41037)], right=(2,))
        lines = out.getvalue().splitlines()
        self.assertEqual(sum(row.startswith("┏") for row in lines), 1)
        self.assertTrue(lines[-1].endswith("┛"))
        self.assertIn("\x1b[32m运行中\x1b[0m", out.getvalue())
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]
        width = draw.__globals__["display_width"]
        self.assertEqual(len(set(map(width, plain))), 1)
        self.assertLessEqual(width(plain[0]), 40)
        self.assertGreater(sum(row.startswith("┃") for row in plain), 3)

    def test_live_limit_interrupt_returns_to_the_limits_menu(self):
        app = api("portbw")
        view = Mock(return_value=True)
        clock = SimpleNamespace(strftime=lambda _: "12:00:00", sleep=Mock(side_effect=KeyboardInterrupt))
        with patch.dict(MENU, {"VIEWS": {"limit_view": view}, "time": clock}):
            self.simulate(lambda: MENU["port_limit"](app, node("socks5", 41037)), ["3", "2", "0"])
        self.assertEqual(view.call_args_list, [call(app, 41037, detailed=True)] * 2)

    def test_history_uses_original_instance_and_no_overwrite_guard(self):
        app = api("socks5")
        app.run.side_effect = CommandError("端口对应的节点实例已变更")
        with self.assertRaisesRegex(CommandError, "实例已变更"):
            HISTORY["apply_row"](app, {"port": 41037, "instance": INSTANCE, "ips": {"8.8.8.8"}})
        app.run.assert_called_once_with(
            "/usr/local/lib/jieshu-portstate.py", "manage", "41037", INSTANCE,
            "python3", "-I", ROOT / "hy2-socks-whitelist.py", "white-set",
            env={"P": "41037", "IPS4": "8.8.8.8", "IPS6": "", "PROTO": "tcp", "JIESHU_WHITE_NEW": "1"},
        )

    def test_history_rejects_previous_instance_and_unattributed_logs(self):
        unit = "socks5-@test.service"
        row = dict(instance=INSTANCE, created=3, first=None, last=None, ok=0, fail=0, unattributed=0, ips=set())
        prefix = "one two three four five six seven eight nine ten"
        records = [{"_SYSTEMD_UNIT": unit, "MESSAGE": f"{prefix} I={token}"} for token in ("b" * 32, INSTANCE)]
        records.append({"_SYSTEMD_UNIT": unit, "MESSAGE": prefix, "_SYSTEMD_INVOCATION_ID": "old"})
        parser = Mock(return_value=(4, 0, "8.8.8.8", "host", 1, 1))
        HISTORY["collect"](records, parser, {unit: row}, 1, 9, {unit: "current"})
        parser.assert_called_once_with(f"{prefix} I={INSTANCE}", 3, 9)
        self.assertEqual((row["ips"], row["ok"], row["unattributed"]), ({"8.8.8.8"}, 1, 1))

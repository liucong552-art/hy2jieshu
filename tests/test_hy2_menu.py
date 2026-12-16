"""Output contracts for the frozen jieshu interface and the HY2 adapters."""
from contextlib import nullcontext, redirect_stdout
import hashlib
import inspect
import json
from io import StringIO
from pathlib import Path
import re
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
MENU = runpy.run_path(str(ROOT / "hy2-menu.py"))["menu"].__globals__
VIEWS = MENU["VIEWS"]["render"].__globals__
DATA = VIEWS["DATA"]
HISTORY = runpy.run_path(str(ROOT / "hy2-socks-history.py"))["menu"].__globals__
INSTANCE = "a" * 32
MAIN = "hy2jieshu 中文管理（也可直接输入端口）"
OVERVIEW_PROMPT = "输入端口管理，S 排序，F 筛选，R 刷新，D 原版明细，0 返回: "
HEADERS = ("端口", "类型", "状态", "有效期", "到期时间\n北京时间", "配额", "总配额", "已用",
           "剩余", "用量%", "IP占位", "占位时长", "限速\nMbps", "访问限制", "WG")
FIREWALL_OPTIONS = ["查看端口封禁", "查看来源黑名单", "查看来源白名单", "封禁端口", "恢复端口",
                    "加入黑名单", "移出黑名单", "清空端口黑名单", "添加或替换端口白名单", "解除端口白名单"]
LIMIT_OPTIONS = ["查看现有限速", "查看限速历史", "查看自动限速状态", "实时查看采样和保护倒计时",
                 "设置静态限速", "修改上传限速", "修改下载限速", "启用自动限速", "关闭自动限速", "取消此端口限速"]


class CommandError(Exception):
    pass


def api(*installed, hy2=True):
    return SimpleNamespace(Failure=CommandError, run=Mock(return_value=SimpleNamespace(returncode=0)),
                           read=Mock(return_value={}), script=Mock(),
                           MAIN=Mock(is_file=Mock(return_value=hy2)), PENDING=Mock(exists=Mock(return_value=False)),
                           status=Mock(), main=Mock(), installed=lambda component: component in installed)


def node(label, port, **changes):
    kind = "socks5" if label == "SOCKS5" else "hy2"
    values = dict(label=label, kind=kind, port=str(port), public=str(port), id=f"internal-test-tag-{port}",
                  ttl=None, expires=None, quota=None, used=None, left=None, pending=False,
                  slots=None, iplimit=0, sticky=None, limit="未限速", firewall="无", wg=None,
                  guard="正常", status="运行中", grace=0, main=False, meta={}, instance=INSTANCE,
                  unit=f"internal-test-{port}.service")
    values.update(changes)
    return values


def labels(text, title):
    section = text.split(f"—— {title} ——", 1)[1].split("  0. 返回", 1)[0]
    return re.findall(r"(?m)^  [0-9]+\. (.*)$", section)


class MenuTests(unittest.TestCase):
    def simulate(self, action, answers):
        out = StringIO()
        with redirect_stdout(out), patch("builtins.input", side_effect=answers) as read:
            action()
        self.assertEqual(read.call_count, len(answers))
        return out.getvalue(), [c.args[0] for c in read.call_args_list]

    def test_common_functions_are_textually_identical_to_frozen_reference(self):
        # SHA256 of the function source, without its final newline, from the pinned jieshu commit.
        originals = (
            (MENU, "choose", "32bf88d01b3f4bde27c6ffad7cf9d893fc1c52ab1279df985d75500d935c0955"),
            (MENU, "choose_number", "c40c6e87c549ce3b82632669a8df4aa527836f8c4721ca45ee9fec4388851dd5"),
            (MENU, "submenu", "8beae6c7df6f06d9a51f178b83e2fc68de938938b847722a7e073bd7f92a7291"),
            (MENU, "confirm", "b63e1de9b6a2c69791f8f3088542e330bf548f07413c9c3654023342b693e784"),
            (MENU, "auto_limit_options", "c458bea051a1eec8906610b6fa72bd2ca2726e0bb074468832acda942a1d9217"),
            (MENU, "live_limit", "7c9258108e01a1ccb514e4722b9526c81483024fc993e8f86e28b57046d3971b"),
            (VIEWS, "timestamp", "1d9de7396ee0b6f1528919d4abfc1dc4ecf57af8060cc82316f3cbca35d62966"),
            (VIEWS, "wrap_line", "11fe24982587397ac7c85f4df50573a63e299299a60d2abe409a8922469f9e76"),
            (VIEWS, "render_table", "2401b8240fc53753220b71879fb49c68dcdc0d6b1384693843e1e66207d9a2e3"),
            (VIEWS, "render_wg", "940fb8c8913ae0c640debe5f5227c23fd4604c94818e4b1fc902a027fe152412"),
            (VIEWS, "render_limit_status", "e896e7141ffc8a73f02ec535c585bff5341e18d387b1581ca0f0033cb94f0177"),
            (VIEWS, "render_limit_summary", "d447fb3f604856a093c116ed178cdd76ef5e79a588c4dc1d4e6d21f618c3fb5c"),
            (VIEWS, "socks_detail", "132b308b3f030263d4c1b7de692249f3f63895493aafa2662aa74271d9b09125"),
        )
        for namespace, name, expected in originals:
            with self.subTest(function=name):
                self.assertEqual(hashlib.sha256(inspect.getsource(namespace[name]).strip().encode()).hexdigest(), expected)

    def test_overview_exact_headers_order_dates_and_status_cells(self):
        draw = Mock()
        rows = [node("HY2", 443), node("WG-NAT", 40111, expires=1796995845, ttl=500, wg="正常",
                   quota=1024, used=256, left=768, iplimit=3, slots=1, sticky=120, limit="上传10Mbps / 下载20Mbps"),
                node("SOCKS5", 41037)]
        with patch.dict(VIEWS, {"render_table": draw}):
            VIEWS["render"](rows)
        headers, rendered = draw.call_args.args
        self.assertEqual(headers, HEADERS)
        self.assertEqual(draw.call_args.kwargs, {"right": (0, 6, 7, 8, 9, 10, 11)})
        self.assertEqual(rendered[0], ("443", "HY2", "运行中", "—", "—", "不限量", "不限量",
                                     "—", "—", "—", "未启用", "—", "未限速", "无", "—"))
        self.assertEqual(rendered[1], ("40111", "WG-NAT", "运行中", "8分20秒",
                                     VIEWS["timestamp"](1796995845).replace(" ", "\n"),
                                     "正常", "1.00 KiB", "256 B", "768 B", "25.00%", "1/3", "120s",
                                     "上10\n下20", "无", "正常"))
        self.assertEqual(rendered[2][1], "SOCKS5")
        self.assertNotIn("internal-test", str(rendered))

    def test_actual_render_keeps_15_aligned_columns_at_wide_and_narrow_sizes(self):
        for columns in (78, 220):
            with self.subTest(columns=columns):
                out = StringIO()
                out.isatty = lambda: True
                with patch.dict(VIEWS, {"terminal_width": lambda: columns}), redirect_stdout(out), \
                        patch.dict("os.environ", {"TERM": "xterm"}, clear=True):
                    VIEWS["render"]([node("WG-NAT", 40111, expires=1796995845, ttl=500, wg="正常")])
                raw = out.getvalue()
                plain = re.sub(r"\x1b\[[0-9;]*m", "", raw).splitlines()
                self.assertIn("[专] 节点专属", plain[0])
                plain = plain[1:]
                self.assertEqual(plain[0].count("┳"), 14)
                self.assertEqual(plain[-1].count("┻"), 14)
                self.assertTrue(all(row.count("│") == 14 for row in plain if row.startswith("┃")))
                self.assertEqual(len({VIEWS["display_width"](line) for line in plain}), 1)
                self.assertLessEqual(VIEWS["display_width"](plain[0]), columns)
                if columns == 220:
                    self.assertIn("\x1b[32m运行中\x1b[0m", raw)

    def test_failed_queries_are_not_rendered_as_unlimited_disabled_or_healthy(self):
        draw = Mock()
        with patch.dict(VIEWS, {"render_table": draw}):
            VIEWS["render"]([node("WG-NAT", 40111, status="无法确认", quota_state="无法确认", ip_known=False,
                                  limit="无法确认", firewall="无法确认", wg="无法确认")])
        row = draw.call_args.args[1][0]
        self.assertEqual(row[5:10], ("无法确认", "未知", "未知", "未知", "未知"))
        self.assertEqual(row[10:15], ("无法确认", "—", "无法确认", "无法确认", "无法确认"))
        for raw in (None, ("stale", "0", "0", "0"), ("active", "10", "2", "0")):
            self.assertIn(DATA["quota_values"](node("HY2", 443), raw)[3], ("无法确认", "防护异常"))

    def test_exact_main_title_and_common_option_order(self):
        app = api("traffic", "socks5", "guard", "portbw", "wg", "abuse")
        output, prompts = self.simulate(lambda: MENU["menu"](app), ["0"])
        self.assertEqual(prompts, ["请选择: "])
        self.assertEqual(labels(output, MAIN), [
            "全部节点", "按端口找节点", "创建节点与模板", "查询所有节点流量重置时间", "导出有效 HY2 订阅",
            "查看今日流量", "黑白名单与端口封禁", "端口限速", "一键故障诊断", "批量操作与待清理节点",
            "WG 出口管理", "安装或补装组件", "状态与安装结果", "安全更新", "Hysteria 核心与 TLS",
        ])

    def test_filter_sort_d_audit_invalid_port_and_back_keep_the_reference_behavior(self):
        app = api("socks5")
        rows = [node("HY2", 443), node("WG-NAT", 40111, ttl=600), node("SOCKS5", 41037, ttl=200)]
        draw, manage = Mock(), Mock()
        views = {"render": draw, "snapshot": Mock(return_value=(0, rows))}
        with patch.dict(MENU, {"manage_node": manage}):
            output, prompts = self.simulate(lambda: MENU["overview"](app, views),
                                            ["F", "2", "S", "2", "D", "", "invalid", "41037", "0"])
        self.assertEqual(prompts.count(OVERVIEW_PROMPT), 6)
        self.assertIn("按回车返回节点总览。", prompts)
        self.assertEqual(labels(output, "筛选"), ["全部", "七天内到期", "配额耗尽", "异常"])
        self.assertEqual(labels(output, "排序"), ["按端口", "按有效期", "按剩余流量"])
        orders = [[n["port"] for n in c.args[0]] for c in draw.call_args_list]
        self.assertEqual(orders, [["443", "40111", "41037"], ["40111", "41037"]] + [["41037", "40111"]] * 4)
        self.assertIn("请输入 1 到 65535 的端口号", output)
        self.assertEqual(app.run.call_args_list, [call("hy2_audit.sh", check=False), call("socks5", "audit", check=False)])
        manage.assert_called_once_with(app, rows[2])

    def test_port_collision_requires_selection_and_can_return(self):
        app = api("socks5")
        direct = node("HY2", 41036)
        mapped = node("SOCKS5", 41037, public="41036")
        rows = MENU["node_rows"](app, records=[direct, mapped])
        self.simulate(lambda: self.assertIsNone(MENU["find_port"](app, "41036", rows)), ["0"])
        self.simulate(lambda: self.assertIs(MENU["find_port"](app, "41036", rows), mapped), ["2"])

    def test_overview_passes_original_displayed_instance(self):
        app = api("socks5")
        original = node("SOCKS5", 41037)
        replacement = dict(original, instance="b" * 32)
        views = {"snapshot": Mock(side_effect=[(0, [original]), (0, [replacement])]), "render": Mock()}
        manage = Mock()
        with patch.dict(MENU, {"manage_node": manage}):
            self.simulate(lambda: MENU["overview"](app, views), ["41037", "0"])
        manage.assert_called_once_with(app, original)

    def test_reused_port_does_not_retarget_open_socks_menu(self):
        app = api("socks5", hy2=False)
        original = node("SOCKS5", 41037)
        replacement = dict(original, instance="b" * 32)
        with patch.dict(DATA, {"socks_records": lambda _: [replacement]}):
            output, _ = self.simulate(lambda: MENU["manage_node"](app, original), ["2"])
        self.assertIn("节点实例已变化", output)
        app.run.assert_not_called()

    def test_direct_port_and_nested_socks_audit_survive_error_and_return_one_level(self):
        app = api("socks5", hy2=False)
        account = node("SOCKS5", 41037)
        app.run.side_effect = [CommandError("审计暂时不可用"), None, None, None]
        with patch.dict(DATA, {"socks_records": lambda _: [dict(account, public_port=41037)]}):
            output, prompts = self.simulate(lambda: MENU["menu"](app), [
                "41037", "12", "7", "oops", "1", "1", "2", "3", "0", "0", "0", "0",
            ])
        self.assertEqual(labels(output, "访问审计"), ["访问概览", "完整域名排行", "错误码与明细"])
        self.assertIn("查询天数 [7]: ", prompts)
        self.assertIn("错误明细条数（0 显示全部） [50]: ", prompts)
        self.assertIn("审计暂时不可用", output)
        self.assertIn("请选择列表里的编号", output)
        scope = {"JIESHU_EXPECT_INSTANCE": INSTANCE}
        self.assertEqual(app.run.call_args_list, [
            call("socks5", "access", "41037", "7", env=scope),
            call("socks5", "access", "41037", "7", env=scope),
            call("socks5", "access-domains", "41037", "7", env=scope),
            call("socks5", "access-errors", "41037", "7", "--all", env=scope),
        ])
        self.assertEqual(output.count(f"—— {MAIN} ——"), 2)

    def test_hy2_node_menu_order_cancel_failed_delete_and_successful_return(self):
        app = api()
        original = node("HY2", 41036)
        app.run.side_effect = [None, CommandError("清理未完成"), None]
        with patch.dict(MENU, {"node_lock": nullcontext}), patch.dict(DATA, {"check_hy2_identity": Mock()}):
            output, prompts = self.simulate(lambda: MENU["manage_node"](app, original),
                                            ["5", "14", "n", "14", "YES", "14", "y"])
        title = f"管理 {original['id']} · 41036"
        self.assertEqual(labels(output, title), [
            "查看详情", "查看连接链接", "设置总配额并清零", "取消配额", "查询 IP 限制或占位",
            "设置 IP 限制", "取消 IP 限制", "查看当前 UDP 监听", "查看节点运行日志", "访问限制",
            "延长有效期", "仅清零已用流量", "修改本期剩余流量", "删除节点", "重设总配额并保留周期",
        ])
        self.assertIn("清理未完成", output)
        self.assertIn(f"永久删除节点 {original['id']}（端口 41036）及其配额和 IP 限制？ [y/N] ", prompts)
        cleanup = call("hy2_cleanup_one.sh", original["id"], env={"FORCE": "1", "HY2_TEMP_LOCK_HELD": "1"})
        self.assertEqual(app.run.call_args_list, [call("hy2_audit.sh", "--occupancy", "41036", env={}), cleanup, cleanup])

    def test_common_firewall_limit_wg_and_batch_layouts(self):
        app = api("socks5", "guard", "portbw", "wg")
        cases = (
            ("访问限制", lambda: MENU["firewall"](app), FIREWALL_OPTIONS +
                ["从 SOCKS5 成功访问历史创建白名单", "批量解除全部来源白名单"]),
            ("端口限速", lambda: MENU["limiter"](app), LIMIT_OPTIONS + ["核查全部限速的内核规则", "批量限速"]),
            ("WireGuard 管理 · wg-nat", lambda: MENU["wg_manage"](app, VIEWS),
             ["查看连接和接入服务器", "立即尝试恢复", "查看故障日志", "暂停自动恢复", "恢复自动维护",
              "查看本机公钥", "握手、防泄漏与出网检查", "双端登记", "编辑已有 Peer", "删除 Peer"]),
            ("批量操作与待清理节点", lambda: MENU["node_batches"](app, VIEWS),
             ["查看并重试待清理节点", "清空全部 HY2 临时节点", "清空全部 SOCKS5 节点"]),
        )
        for title, action, expected in cases:
            with self.subTest(menu=title):
                output, prompts = self.simulate(action, ["0"])
                self.assertEqual(labels(output, title), expected)
                self.assertEqual(prompts, ["请选择: "])
        app.run.assert_not_called()

    def test_batch_limit_classifies_instance_targets_and_uses_local_socks_port(self):
        app = api("portbw", "socks5")
        nodes = [
            ("WG-NAT · display text", node("HY2", 52101, meta={"LANDING": "local"})),
            ("HY2 · display text", node("WG-NAT", 52102, meta={"LANDING": "nat"})),
            ("SOCKS5", node("SOCKS5", 52103, public="62103")),
            ("Main", node("HY2", 443, main=True, meta={"LANDING": "local"})),
            ("Unknown type", node("HY2", 52104, meta={"LANDING": "unknown"})),
        ]
        apply = Mock()
        expected = ("--up", "50", "--down", "50", "--trigger", "80", "--after", "60s",
                    "--auto-up", "20", "--auto-down", "20", "--hold", "120s", "--cooldown", "0s")
        with patch.dict(MENU, {"node_rows": Mock(return_value=nodes), "owned_command": apply}):
            output, prompts = self.simulate(lambda: MENU["batch_limit"](app),
                                            ["1", "1", "y", "2", "1", "y", "3", "1", "y", "5"])
        self.assertEqual(labels(output.split("自动限速参数", 1)[0], "批量端口限速"), [
            "为全部 WG-NAT 临时节点设置自动限速", "为全部普通 HY2 临时节点设置自动限速",
            "为全部 SOCKS5 节点设置自动限速", "解除本机全部端口限速", "返回",
        ])
        self.assertEqual(apply.call_args_list, [
            call(app, nodes[index][1], "portbw", "auto", "set", str(port), *expected, landing=landing, env={"JIESHU_EXPECT_POLICY":"null"})
            for index, port, landing in ((1, 52102, "nat"), (0, 52101, "local"), (2, 52103, None))
        ])
        self.assertEqual(output.count("已更新 1 个端口，未更新 0 个。"), 3)
        confirmations = [prompt for prompt in prompts if "以下端口" in prompt]
        self.assertEqual([re.search(r"\d+", prompt)[0] for prompt in confirmations], ["52102", "52101", "52103"])

    def test_batch_limit_custom_cancel_empty_and_partial_failure(self):
        app = api("portbw", "socks5")
        nodes = [("SOCKS5", node("SOCKS5", 52101)), ("SOCKS5", node("SOCKS5", 52102))]
        apply = Mock(side_effect=[CommandError("端口已有独立限速"), None])
        with patch.dict(MENU, {"node_rows": Mock(return_value=nodes), "owned_command": apply}):
            output, prompts = self.simulate(lambda: MENU["batch_limit"](app), [
                "2", "3", "1", "n", "3", "2", "8", "9", "85", "5s", "2", "3", "20s", "7s", "y",
                "4", "5",
            ])
        self.assertIn("没有可选的普通 HY2 临时节点。", output)
        self.assertNotIn("输入 全部 确认", output)
        self.assertIn("端口 52101 未更新：端口已有独立限速", output)
        self.assertIn("已更新 1 个端口，未更新 1 个。", output)
        self.assertEqual(apply.call_count, 2)
        for request, (_, target) in zip(apply.call_args_list, nodes, strict=True):
            self.assertEqual(request.args, (app, target, "portbw", "auto", "set", target["port"],
                "--up", "8", "--down", "9", "--trigger", "85", "--after", "5s", "--auto-up", "2",
                "--auto-down", "3", "--hold", "20s", "--cooldown", "7s"))
        app.script.assert_not_called()

    def test_batch_limit_rejects_ssh_protected_and_cross_type_duplicate_ports(self):
        app = api("portbw", "socks5")
        apply = Mock()
        for port, other in (("22", []), ("443", []), ("52100", []),
                            ("52101", [("SOCKS5", node("SOCKS5", "52101"))])):
            nodes = [("HY2", node("HY2", port, meta={"LANDING": "local"})), *other]
            with self.subTest(port=port), patch.dict("os.environ", {"SSH_CONNECTION": "1 2 3 52100"}), patch.dict(
                MENU, {"node_rows": Mock(return_value=nodes), "owned_command": apply},
            ):
                output, _ = self.simulate(lambda: MENU["batch_limit"](app), ["2", "5"])
                self.assertIn("此批次含受保护端口或重复端口，未应用。", output)
        apply.assert_not_called()

    def test_batch_limit_rechecks_hy2_kind_under_lock_and_requires_socks_identity(self):
        app = api("portbw", "socks5")
        hy2 = node("HY2", 52101, meta={"LANDING": "local"})
        socks_nodes = [node("SOCKS5", 52102, instance=None), node("SOCKS5", 52103, instance="-")]
        rows = [("HY2", hy2), *(("SOCKS5", socks) for socks in socks_nodes)]
        with patch.dict(MENU, {"node_lock": nullcontext, "node_rows": Mock(return_value=rows)}), patch.dict(
            DATA, {"check_hy2_identity": Mock(return_value={"LANDING": "nat", "EXPIRE_EPOCH": "2147483647"})},
        ):
            output, _ = self.simulate(lambda: MENU["batch_limit"](app), ["2", "1", "y", "3", "1", "y", "5"])
        self.assertIn("端口 52101 未更新：节点类型已变化，请重新选择。", output)
        self.assertIn("端口 52102 未更新：无法确认所选节点实例。", output)
        self.assertIn("端口 52103 未更新：无法确认所选节点实例。", output)
        app.run.assert_not_called()

    def test_reset_view_includes_reference_headers_and_states(self):
        rows = [dict(port="443", label="HY2", quota=None, pending=False, created=None, expires=None,
                     deleting=False, interval=0, reset=0)]
        draw = Mock()
        with patch.dict(VIEWS, {"reset_records": lambda api: rows, "render_table": draw}):
            VIEWS["reset_view"](api(), "port", lambda: None)
        draw.assert_called_once_with(("端口", "类型", "重置周期", "下次重置（北京时间）", "距下次重置", "重置状态"),
                                     [("443", "HY2", "—", "—", "—", "不限量")], right=(0,))

    def test_live_limit_returns_on_ctrl_c_and_history_scope_returns_to_limit(self):
        app = api("portbw")
        app.run.return_value = ""
        view = Mock(return_value=True)
        clock = SimpleNamespace(strftime=lambda _: "12:00:00", sleep=Mock(side_effect=KeyboardInterrupt))
        with patch.dict(MENU, {"VIEWS": {"limit_view": view}, "time": clock}):
            output, _ = self.simulate(lambda: MENU["limiter"](app, "41037"), ["4", "3", "2", "1", "2", "0", "0"])
        self.assertIn("实时刷新当前速率、采样和计时，按 Ctrl+C 返回。", output)
        self.assertEqual(labels(output, "查询时段"), ["最近 24 小时", "全部留存日志"])
        self.assertEqual(view.call_args_list, [call(app, "41037", detailed=True)] * 2)
        self.assertIn("--since=24 hours ago", app.run.call_args_list[0].args)
        self.assertNotIn("--since=24 hours ago", app.run.call_args_list[1].args)

    def test_limit_history_displays_only_current_scope_business_events(self):
        app = api("portbw")
        messages = ["Started portbw-tbf.service", "41037 down: 自动降速 3 Mbps",
                    "41037 down: 恢复基础速度 8 Mbps", "41038 up: 内核队列无法应用"]
        app.run.return_value = "\n".join(json.dumps({"MESSAGE": message, "__REALTIME_TIMESTAMP": "1767225600000000"})
                                         for message in messages)
        for port in (None, "41037"):
            for scope in ("recent", "all"):
                with self.subTest(port=port, scope=scope):
                    out = StringIO()
                    with redirect_stdout(out):
                        MENU["limit_history_query"](app, port, scope)
                    expected = messages[1:3] if port else messages[1:]
                    self.assertEqual(out.getvalue().splitlines(),
                                     [f"2026-01-01T08:00:00+08:00 {message}" for message in expected])
        app.run.side_effect = CommandError("journalctl failed")
        with self.assertRaisesRegex(CommandError, "journalctl failed"):
            MENU["limit_history_query"](app, None, "all")

    def test_independent_limit_rechecks_hy2_then_uses_shared_port_lock(self):
        app = api("portbw")
        p = "41037"
        records = Mock(side_effect=[[node("HY2", p)], []])
        with patch.dict(MENU, {"node_lock": nullcontext}), patch.dict(DATA, {"hy2_records": records}):
            with self.assertRaisesRegex(CommandError, "实例已变更"):
                MENU["independent_limit"](app, p, "portbw", "up", p, "8")
            app.run.assert_not_called()
            MENU["independent_limit"](app, p, "portbw", "up", p, "8")
        self.assertEqual(app.run.call_args.args[3:], ("manage", p, "-", "portbw", "up", p, "8"))

    def test_expired_hy2_cannot_change_its_portbw_policy(self):
        app = api("portbw")
        with patch.dict(MENU, {"node_lock": nullcontext}), patch.dict(DATA, {
            "check_hy2_identity": Mock(return_value={"EXPIRE_EPOCH": "1", "PORTBW_OWNER": INSTANCE}),
        }):
            with self.assertRaisesRegex(CommandError, "已到期"):
                MENU["node_policy"](app, node("WG-NAT", 41037), "up", "41037", "8")
        app.run.assert_not_called()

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

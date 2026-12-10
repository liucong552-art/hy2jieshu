"""Check how the HY2 installer handles policy routing table queries."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "hy2-wg.py"
SPEC = importlib.util.spec_from_file_location("hy2_wg", SOURCE)
wg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wg)


class RouteTablePreflightTests(unittest.TestCase):
    def setUp(self):
        command = patch.object(wg.subprocess, "run")
        self.run = command.start()
        self.addCleanup(command.stop)

    def result(self, code, stdout, stderr=""):
        self.run.return_value = subprocess.CompletedProcess([], code, stdout, stderr)

    def test_missing_ipv4_and_ipv6_tables_accept_ubuntu_partial_json(self):
        for family in ("-4", "-6"):
            with self.subTest(family=family):
                self.result(2, "[", f"Error: ipv{family[1]}: FIB table does not exist.\nDump terminated\n")
                wg.check_route_table(family)
                args, options = self.run.call_args
                self.assertEqual(args[0], ["ip", "-j", family, "route", "show", "table", "100"])
                self.assertEqual(options["env"]["LC_ALL"], "C")

    def test_existing_empty_table_is_available(self):
        self.result(0, "[]\n")
        wg.check_route_table("-4")

    def test_existing_route_blocks_installation(self):
        for family, destination in (("-4", "198.18.0.1/32"), ("-6", "2001:db8::1/128")):
            with self.subTest(family=family):
                self.result(0, json.dumps([{"dst": destination, "type": "unreachable"}]))
                with self.assertRaisesRegex(ValueError, f"{family} 策略路由表 100 已被占用"):
                    wg.check_route_table(family)

    def test_command_failure_reports_exit_status_and_diagnostic(self):
        self.result(2, "[", "RTNETLINK answers: Operation not permitted\n")
        with self.assertRaisesRegex(ValueError, "退出码 2.*Operation not permitted"):
            wg.check_route_table("-6")

    def test_absent_table_exception_requires_matching_status_and_output(self):
        absent = "Error: ipv4: FIB table does not exist.\nDump terminated\n"
        for family, code, stdout, stderr in (
            ("-4", 1, "[", absent),
            ("-6", 2, "[", absent),
            ("-4", 2, '[{"dst":"default"}', absent),
            ("-4", 2, "[", absent + "Unexpected error\n"),
        ):
            with self.subTest(family=family, code=code, stdout=stdout, stderr=stderr):
                self.result(code, stdout, stderr)
                with self.assertRaisesRegex(ValueError, f"查询 {family} 策略路由表 100失败"):
                    wg.check_route_table(family)

    def test_invalid_output_on_success_blocks_installation(self):
        for stdout in ("", "[", "{}", "null", "[null]"):
            with self.subTest(stdout=stdout):
                self.result(0, stdout)
                with self.assertRaisesRegex(ValueError, "返回了无效"):
                    wg.check_route_table("-4")

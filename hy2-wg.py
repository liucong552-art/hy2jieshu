#!/usr/bin/python3 -I
"""HY2 binding and enrollment over the shared jieshu WireGuard coordinator."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path(__file__).resolve().parent
BIN = Path("/usr/local/sbin")
SHARED = BIN / "jieshu-wg"
UNITS = Path("/etc/systemd/system")
IFACE = "wg-nat"
WG_DIR = Path("/etc/wireguard")
META = WG_DIR / f"{IFACE}.env"
CONF = WG_DIR / f"{IFACE}.conf"
WG_STATE = WG_DIR / f"{IFACE}.jieshu"
RECORD = WG_STATE / "state.json"
TABLE = 100
RULE = 31000
OIF_RULE = RULE - 1
MARK = 2333
FAIL_METRIC = 42760
ROUTE_METRIC = 10
PLACEHOLDER = ipaddress.IPv4Interface("10.66.66.1/24")
NAT_REF = "bccc7a5d1f624aa93ec957ef7b63476d7be7e119"
NAT_SHA = "60036c15f58f8e83f18de7d07ca0ae70ded9532906ac706e2c6ae9ce3029da37"
COORDINATOR_SHA = "9f7ceb164df70a1d2008e54de762ed52be972975a9702f3e65ff3afd8123b625"


def run(*argv, capture=False, check=True, data=None, timeout=45):
    result = subprocess.run([str(arg) for arg in argv], text=True, capture_output=capture,
                            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
                            check=check, input=data, timeout=timeout)
    return result.stdout.strip() if capture else result.returncode


def systemctl(*argv, **kwargs):
    return run("systemctl", *argv, **kwargs)


def metadata():
    return dict(line.split("=", 1) for line in META.read_text().splitlines() if "=" in line)


def check_subnet(address):
    for dev in json.loads(run("ip", "-j", "-4", "addr", "show", capture=True)):
        if dev["ifname"] != IFACE and dev["ifname"] != "lo":
            for item in dev.get("addr_info", []):
                existing = ipaddress.IPv4Interface(f"{item['local']}/{item['prefixlen']}")
                if existing.network.overlaps(address.network):
                    raise ValueError(f"WireGuard 地址段与 {dev['ifname']} 冲突。")


@contextmanager
def configuration_lock():
    directory = Path("/run/hy2-wg")
    directory.mkdir(mode=0o755, exist_ok=True)
    fd = os.open(directory / "temp.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def coordinator():
    path = SHARED if Path(__file__).resolve() == BIN / "hy2-wg" else SOURCE / "wg-reconcile.py"
    if hashlib.sha256(path.read_bytes()).hexdigest() != COORDINATOR_SHA:
        raise ValueError("WireGuard 协调器 SHA256 不匹配。")
    return runpy.run_path(str(path))


def policy_rules(apply):
    for family, priority, selector, arguments in (
        ("-4", RULE, {"fwmark": hex(MARK)}, ("fwmark", MARK)),
        ("-4", OIF_RULE, {"oif": IFACE}, ("oif", IFACE)),
        ("-6", OIF_RULE, {"oif": IFACE}, ("oif", IFACE)),
    ):
        rules = json.loads(run("ip", "-j", family, "rule", "show", capture=True))
        current = [rule for rule in rules if rule.get("priority") == priority]
        if current:
            if len(current) != 1 or str(current[0].get("table")) != str(TABLE) or any(
                    current[0].get(key) != value for key, value in selector.items()):
                raise ValueError(f"{family} 策略路由优先级 {priority} 已被占用。")
        elif apply:
            run("ip", family, "rule", "add", "priority", priority, *arguments, "lookup", TABLE)


def check_route_table(family):
    label = f"{family} 策略路由表 {TABLE}"
    result = subprocess.run(["ip", "-j", family, "route", "show", "table", str(TABLE)],
                            text=True, capture_output=True, env={**os.environ, "LC_ALL": "C"},
                            timeout=45)
    output = result.stdout.strip()
    if result.returncode:
        diagnostic = result.stderr.strip()
        missing = f"Error: ipv{family[1:]}: FIB table does not exist.\nDump terminated"
        # iproute2 can leave the JSON array open when the kernel reports a missing table.
        if result.returncode == 2 and diagnostic == missing and output in ("", "[", "[]"):
            return
        raise ValueError(f"查询 {label}失败（退出码 {result.returncode}）：{diagnostic or '无错误详情'}")
    try:
        routes = json.loads(output)
    except json.JSONDecodeError as error:
        raise ValueError(f"查询 {label}返回了无效 JSON。") from error
    if not isinstance(routes, list) or any(not isinstance(route, dict) for route in routes):
        raise ValueError(f"查询 {label}返回了无效的路由列表。")
    if routes:
        raise ValueError(f"{label} 已被占用。")


def guard(down=False):
    for family in ("-4", "-6"):
        run("ip", family, "route", "replace", "prohibit", "default",
            "table", TABLE, "metric", FAIL_METRIC)
    policy_rules(True)
    if not down and Path(f"/sys/class/net/{IFACE}").exists():
        run("ip", "-4", "route", "replace", "default", "dev", IFACE,
            "table", TABLE, "metric", ROUTE_METRIC)


def install(action, port):
    if not 1 <= port <= 65535:
        raise ValueError("WireGuard 端口超出范围。")
    needed = {"wg": "wireguard-tools", "ip": "iproute2", "curl": "curl"}
    packages = sorted({package for command, package in needed.items() if not shutil.which(command)})
    if packages:
        run("apt-get", "update", "-o", "Acquire::Retries=3", timeout=180)
        run("apt-get", "install", "-y", *packages, timeout=180)
    engine = coordinator()
    with configuration_lock():
        fresh = not RECORD.is_file()
        if fresh:
            if action == "refresh":
                raise ValueError("WireGuard 登记缺失。")
            if any(os.path.lexists(path) for path in (CONF, META, WG_STATE)) or Path(f"/sys/class/net/{IFACE}").exists():
                raise ValueError("检测到旧版或独立 WireGuard 配置，请在全新环境安装。")
            check_subnet(PLACEHOLDER)
            policy_rules(False)
            for family in ("-4", "-6"):
                check_route_table(family)
            if run("ss", "-H", "-lun", f"sport = :{port}", capture=True):
                raise ValueError(f"UDP {port} 已被占用。")
        if SHARED.exists() and hashlib.sha256(SHARED.read_bytes()).hexdigest() != COORDINATOR_SHA:
            raise ValueError("本机已有其他版本的 WireGuard 协调器。")
        engine["install"]()
        write = engine["write_file"]
        write(BIN / "hy2-wg", Path(__file__).read_text(encoding="utf-8"), 0o755)
        for entry, arguments in (
            ("wg_nat_guard.sh", "guard"),
            ("wg_nat_healthcheck.sh", "health"),
            ("wg_nat_set_peer.sh", 'gateway "$@"'),
        ):
            write(BIN / entry, f'#!/bin/sh\nexec {BIN / "hy2-wg"} {arguments}\n', 0o755)
        write(UNITS / "wg-nat-guard@.service", """[Unit]
Description=Apply HY2 WireGuard OIF routes for %i
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/hy2-wg guard
""", 0o644)
        write(UNITS / "wg-nat-guard@.timer", """[Unit]
Description=Verify HY2 WireGuard OIF routes for %i
[Timer]
OnBootSec=10s
OnUnitInactiveSec=15s
[Install]
WantedBy=timers.target
""", 0o644)
        if fresh:
            engine["ensure_dir"](WG_DIR)
            private = run("wg", "genkey", capture=True)
            identity = run("wg", "pubkey", capture=True, data=private + "\n")
            base = (f"[Interface]\nAddress = {PLACEHOLDER}\nListenPort = {port}\n"
                    f"PrivateKey = {private}\nTable = off\n"
                    f"PostUp = {BIN / 'hy2-wg'} guard\nPostDown = {BIN / 'hy2-wg'} guard --down\n")
            with tempfile.TemporaryDirectory(prefix=".hy2-wg.", dir=WG_DIR) as staged:
                setup = Path(staged)
                write(setup / "base.conf", base)
                engine["write_json"](setup / "state.json", dict(
                    version=1, role="vps", identity=identity, address=str(PLACEHOLDER),
                    peers={}, retired=[], maintenance=False))
                os.rename(setup, WG_STATE)
                engine["sync_dir"](WG_DIR)
        if not CONF.is_file() or not META.is_file():
            state = engine["Interface"](IFACE).state()
            base = engine["read_secure"](WG_STATE / "base.conf")
            if state["role"] != "vps" or state["peers"] or engine["fields"](base).get("address") != state["address"]:
                raise ValueError("已有 WG 登记缺少基础配置或路由元数据。")
            if not CONF.is_file():
                write(CONF, base)
            if not META.is_file():
                listen = int(engine["fields"](base)["listenport"])
                write(META, f"WG_ADDR={state['address']}\nWG_PORT={listen}\nMARK={MARK}\n"
                      f"TABLE_ID={TABLE}\nRULE_PRIORITY={RULE}\nOIF_RULE_PRIORITY={OIF_RULE}\n"
                      f"FAILCLOSE_METRIC={FAIL_METRIC}\nWG_ROUTE_METRIC={ROUTE_METRIC}\n")
        systemctl("daemon-reload")
        guard()
        systemctl("enable", "--now", f"wg-quick@{IFACE}.service",
                  f"wg-nat-guard@{IFACE}.timer", f"jieshu-wg-reconcile@{IFACE}.timer")
        print(f"WireGuard {IFACE} 在线。")


def health(timeout=15):
    guard()
    route = json.loads(run("ip", "-j", "-4", "route", "get", "1.1.1.1", "oif", IFACE, capture=True))
    if not route or route[0].get("dev") != IFACE:
        raise ValueError("HY2 绑定流量未经过 WG。")
    until = time.monotonic() + timeout
    while True:
        status = json.loads(run(SHARED, "status", IFACE, "--json", capture=True))
        if status["live"] and any(peer["fresh"] for peer in status["peers"]):
            break
        if time.monotonic() >= until:
            raise ValueError("等待 WireGuard 握手，请检查双端状态后重试。")
        time.sleep(1)
    address = run("curl", "-4fsS", "--interface", f"if!{IFACE}", "--max-time", "8",
                  "https://api.ipify.org", capture=True)
    print(f"OK EXIT_IP={ipaddress.IPv4Address(address)}")


def enrollment_command(args):
    engine = coordinator()
    interface = engine["Interface"](IFACE)
    with interface.lock("vps", wait=15):
        state = interface.state()
        if state["peers"]:
            raise ValueError("本机已登记网关。")
    if not engine["PEER_NAME"].fullmatch(args.name) or args.name in {".", ".."}:
        raise ValueError("Peer 名称无效。")
    endpoint = "-"
    if args.endpoint:
        endpoint, _ = engine["parse_endpoint"](f"{args.endpoint}:51820")
    nat_endpoint = ""
    if args.nat_endpoint:
        host, port = engine["parse_endpoint"](args.nat_endpoint)
        nat_endpoint = f"{host}:{port}"
        if endpoint != "-":
            raise ValueError("主动模式使用 NAT 端点，被动模式使用 VPS 端点。")
    enroll = shlex.join([str(SHARED), "add", "wg-exit", args.name, state["identity"], "--enroll",
                         f"--endpoint={endpoint}", "--port", metadata()["WG_PORT"]])
    base = f"https://raw.githubusercontent.com/liucong552-art/jieshu/{NAT_REF}"
    print(f"\n本机 WireGuard 公钥：{state['identity']}")
    print("【第 1 次复制】请在 NAT 出口机以 root 完整执行下行。")
    print(
        "( set -eu; umask 077; if ! test -f /etc/wireguard/wg-exit.jieshu/state.json; then "
        'd=$(mktemp -d); trap \'rm -rf -- "$d"\' EXIT; '
        f'curl --proto =https -fsSL --retry 3 {base}/nat.sh -o "$d/nat.sh"; '
        f'curl --proto =https -fsSL --retry 3 {base}/wg-reconcile.py -o "$d/wg-reconcile.py"; '
        f'printf "%s  %s\\n" {NAT_SHA} "$d/nat.sh" {COORDINATOR_SHA} "$d/wg-reconcile.py" | sha256sum -c; '
        f'WG_LISTEN_PORT=51821 JIESHU_WG_REF={NAT_REF} bash "$d/nat.sh" init; fi; '
        f'printf "%s  %s\\n" {COORDINATOR_SHA} {SHARED} | sha256sum -c; '
        f'receipt=$(WG_NAT_ENDPOINT={shlex.quote(nat_endpoint)} {enroll}); '
        'printf "%s\\n" "【第 2 次复制】请在原 VPS 上以 root 完整执行下行。"; '
        f'printf "hy2jieshu wg apply %s %s\\n" {shlex.quote(state["identity"])} '
        '"$(printf "%s" "$receipt" | base64 -w0)" )')


def change_gateway(expected, key, address, endpoint, replace=False):
    engine = coordinator()
    interface = engine["Interface"](IFACE)
    engine["validate_key"](key)
    desired = ipaddress.IPv4Interface(address)
    if desired.network.prefixlen != 24 or desired.ip in {desired.network.network_address,
                                                          desired.network.broadcast_address}:
        raise ValueError("NAT 分配的地址无效。")
    check_subnet(desired)
    if endpoint != "-":
        engine["parse_endpoint"](endpoint)
    with configuration_lock():
        with interface.lock("vps", wait=15):
            state = interface.state()
            old = state["peers"].get("gateway")
            if replace:
                if not old or old["key"] != expected or str(desired) != state["address"]:
                    raise ValueError("现有网关的公钥或接口地址与修改请求不符。")
            elif expected != state["identity"]:
                raise ValueError("回填命令属于另一台 VPS。")
            elif old and (key != old["key"] or str(desired) != state["address"]
                          or endpoint != (f"{old['host']}:{old['port']}" if old["host"] else "-")):
                raise ValueError("现有网关与回填不符，修改时请显式指定原公钥。")
        run(SHARED, "gateway", IFACE, key, f"--address={desired}", f"--endpoint={endpoint}")
    health()


def delete_gateway(expected):
    engine = coordinator()
    engine["validate_key"](expected)
    interface = engine["Interface"](IFACE)
    with configuration_lock(), interface.lock("vps", wait=15):
        state = interface.state()
        gateway = state["peers"].get("gateway")
        if not gateway or gateway["key"] != expected:
            raise ValueError("现有网关与删除请求不符。")
        del state["peers"]["gateway"]
        state["retired"] = sorted(set(state["retired"]) | {expected})
        engine["write_json"](interface.state_path, state)
        engine["reconcile_locked"](interface, no_repair=True)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("install", "refresh"):
        commands.add_parser(action).add_argument("port", type=int)
    commands.add_parser("guard").add_argument("--down", action="store_true")
    commands.add_parser("health")
    commands.add_parser("status")
    commands.add_parser("reconcile")
    pair = commands.add_parser("pair")
    pair.add_argument("name")
    pair.add_argument("--endpoint", help="被动模式的 VPS 公网 IPv4 或域名")
    pair.add_argument("--nat-endpoint", help="主动模式的 NAT 公网域名或 IPv4:端口")
    apply = commands.add_parser("apply")
    apply.add_argument("vps_key")
    apply.add_argument("receipt")
    for action in ("gateway", "replace"):
        gateway = commands.add_parser(action)
        if action == "replace":
            gateway.add_argument("expected")
        gateway.add_argument("key")
        gateway.add_argument("address")
        gateway.add_argument("endpoint", nargs="?", default="-")
    commands.add_parser("delete").add_argument("expected")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError("请使用 root 运行。")
    if args.action in {"install", "refresh"}:
        install(args.action, args.port)
    elif args.action == "guard":
        guard(args.down)
    elif args.action == "health":
        health()
    elif args.action in {"status", "reconcile"}:
        run(SHARED, args.action, IFACE)
    elif args.action == "pair":
        enrollment_command(args)
    elif args.action == "apply":
        receipt = json.loads(base64.b64decode(args.receipt, validate=True))
        change_gateway(args.vps_key, receipt["key"], receipt["address"], receipt["endpoint"])
    elif args.action in {"gateway", "replace"}:
        expected = args.expected if args.action == "replace" else coordinator()["Interface"](IFACE).state()["identity"]
        change_gateway(expected, args.key, args.address, args.endpoint, args.action == "replace")
    elif args.action == "delete":
        delete_gateway(args.expected)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        message = "命令执行失败，请检查本机 WireGuard 和路由状态。" if isinstance(
            error, subprocess.SubprocessError) else str(error)
        sys.exit(f"hy2-wg: {message}")

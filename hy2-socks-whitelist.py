"""SOCKS5 whitelist operations from jieshu bccc7a5d1f624aa93ec957ef7b63476d7be7e119.

The HY2 menu dispatches writes through the installed jieshu-portstate instance lock.
"""
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def set_whitelist():
    port = int(os.environ["P"])
    owner = os.environ.get("JIESHU_RULE_OWNER", "")
    new_only = os.environ.get("JIESHU_WHITE_NEW", "") == "1"
    if owner and not re.fullmatch("[0-9a-f]{32}", owner):
        raise SystemExit("白名单归属标识无效")

    if os.geteuid() != 0 or not 1 <= port <= 65535:
        raise SystemExit("需要 root，端口必须为 1–65535")
    mode = os.environ.get("PROTO", "tcp").lower()
    if mode not in ("tcp", "udp", "both"):
        raise SystemExit("PROTO 必须为 tcp、udp 或 both")
    protocols = ("tcp", "udp") if mode == "both" else (mode,)


    def addresses(name, address_type):
        values = os.environ[name].replace(",", " ").split()
        if any("%" in ip for ip in values):
            raise SystemExit("请填写不带网卡后缀的 IP")
        return list(dict.fromkeys(str(address_type(ip)) for ip in values))


    ipv4 = addresses("IPS4", ipaddress.IPv4Address)
    ipv6 = addresses("IPS6", ipaddress.IPv6Address)
    if not (ipv4 or ipv6):
        raise SystemExit("IPv4、IPv6 不能同时为空")

    table = f"s5wl_{port}"
    directory = Path("/etc/jsh-whitelist")
    unit = Path("/etc/systemd/system/jsh-whitelist@.service")
    head = (
        f"add table inet {table}\n"
        f"add chain inet {table} input {{ type filter hook input priority -30; policy accept; }}\n"
    )
    rules = ""
    note = f' comment "jieshu-node:{owner}"' if owner else ""
    for protocol in protocols:
        for family, source, ips in (("ipv4", "ip", ipv4), ("ipv6", "ip6", ipv6)):
            exception = f"{source} saddr != {{ {', '.join(ips)} }} " if ips else ""
            rules += (
                f'add rule inet {table} input meta nfproto {family} '
                f'iifname != "lo" {protocol} dport {port} {exception}drop{note}\n'
            )

    with open("/run/lock/jsh-whitelist.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tables = subprocess.check_output(["nft", "-n", "list", "tables"], text=True)
        exists = f"table inet {table}" in tables.splitlines()
        saved = directory / f"{port}.nft"
        start_link = unit.parent / "sysinit.target.wants" / f"jsh-whitelist@{port}.service"
        if new_only and (exists or saved.exists() or start_link.is_symlink()):
            raise SystemExit("端口已有白名单或开机恢复配置，保留不变")
        if owner and not new_only and (exists or saved.exists() or start_link.is_symlink()):
            tag = f"jieshu-node:{owner}"
            if start_link.is_symlink() and not saved.exists():
                raise SystemExit("白名单开机归属无法确认")
            if saved.exists():
                configured = [row for row in saved.read_text(encoding="utf-8").splitlines()
                              if row.startswith("add rule ")]
                if not configured or any(tag not in row for row in configured):
                    raise SystemExit("白名单是独立规则或归属已变更，请先处理")
            if exists:
                current = json.loads(subprocess.check_output(["nft","-j","list","table","inet",table], text=True))
                rules_now = [entry["rule"] for entry in current["nftables"] if "rule" in entry]
                if not rules_now or any(row.get("comment") != tag for row in rules_now):
                    raise SystemExit("运行白名单归属不同，请先处理")
        batch = (f"flush chain inet {table} input\n" if exists else head) + rules
        subprocess.run(["nft", "-c", "-f", "-"], input=batch, text=True, check=True)
        committed = False
        try:
            subprocess.run(["nft", "-f", "-"], input=batch, text=True, check=True)
            directory.mkdir(mode=0o700, exist_ok=True)
            temp = directory / f".{port}.tmp"
            temp.write_text(head + rules, encoding="utf-8")
            temp.chmod(0o600)
            temp.replace(directory / f"{port}.nft")
            unit.write_text("""[Unit]
        Description=Jieshu IP whitelist %i
        DefaultDependencies=no
        After=local-fs.target nftables.service
        Before=sysinit.target network-pre.target
        [Service]
        Type=oneshot
        RemainAfterExit=yes
        ExecStartPre=-/usr/sbin/nft delete table inet s5wl_%i
        ExecStart=/usr/sbin/nft -f /etc/jsh-whitelist/%i.nft
        [Install]
        WantedBy=sysinit.target
        """, encoding="utf-8")
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "enable", f"jsh-whitelist@{port}.service"], check=True)
            committed = True
        finally:
            if new_only and not committed:
                # Before the transaction the white table/file/unit for this port
                # did not exist. Own changes can be removed without touching other ports.
                current = subprocess.run(["nft","-j","list","table","inet",table],
                                         capture_output=True, text=True)
                if current.returncode == 0:
                    installed = [entry["rule"] for entry in json.loads(current.stdout)["nftables"]
                                 if "rule" in entry]
                    if installed and all(row.get("comment") == f"jieshu-node:{owner}" for row in installed):
                        subprocess.run(["nft","delete","table","inet",table], check=True)
                if saved.is_file() and f"jieshu-node:{owner}" in saved.read_text(encoding="utf-8"):
                    subprocess.run(["systemctl", "disable", "--now", f"jsh-whitelist@{port}.service"],
                                   check=True)
                    saved.unlink()


    print(f"端口 {port}：白名单已更新，开机恢复已启用")
    print("协议：" + "、".join(protocol.upper() for protocol in protocols))
    print("IPv4：" + ("、".join(ipv4) or "禁止"))
    print("IPv6：" + ("、".join(ipv6) or "禁止"))


def list_whitelists():
    directory = Path("/etc/jsh-whitelist")
    tables = subprocess.check_output(["nft", "-n", "list", "tables"], text=True)
    live = {int(p) for p in re.findall(r"(?m)^table inet s5wl_([1-9][0-9]{0,4})$", tables)}
    saved = {
        int(file.stem): file for file in directory.glob("*.nft")
        if re.fullmatch(r"[1-9][0-9]{0,4}", file.stem)
    }
    ports = sorted(p for p in live | saved.keys() if p <= 65535)
    families = {"2": 4, "ipv4": 4, "10": 6, "ipv6": 6}
    sources = {"ip": 4, "ip6": 6}


    def parse(lines, port):
        rule = re.compile(
            rf'(?:meta nfproto (ipv4|ipv6|2|10)\s+)?'
            rf'iifname\s+!=\s+"lo"\s+(tcp|udp)\s+dport\s+{port}\s+'
            rf'(?:(ip6?) saddr\s+!=\s+(\{{[^{{}}]+\}}|\S+)\s+)?drop'
        )
        lists = {}
        valid = bool(lines)
        for line in lines:
            match = rule.fullmatch(re.sub(r'\s+comment "jieshu-node:[0-9a-f]{32}"$', "", line.strip()))
            if not match:
                valid = False
                continue
            family, protocol, source, values = match.groups()
            explicit = families.get(family)
            version = sources.get(source, explicit)
            if version is None or explicit not in (None, version):
                valid = False
                continue
            key = protocol, version
            if key in lists:
                valid = False
                continue
            try:
                ips = [ipaddress.ip_address(ip.strip()) for ip in values.strip("{}").split(",")] if values else []
                if any(ip.version != version or "%" in str(ip) for ip in ips):
                    raise ValueError
                lists[key] = "、".join(map(str, ips)) or "禁止"
            except ValueError:
                valid = False
        protocols = [p for p in ("tcp", "udp") if any((p, v) in lists for v in (4, 6))]
        valid = valid and bool(protocols) and all(
            (p, v) in lists for p in protocols for v in (4, 6)
        )
        return protocols, lists, valid


    print(f"========== IP白名单（{len(ports)}个端口）==========")
    for port in ports:
        table = f"s5wl_{port}"
        if port in live:
            result = subprocess.run(
                ["nft", "-n", "list", "chain", "inet", table, "input"],
                capture_output=True, text=True
            )
            lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            has_hook = any(re.fullmatch(r"type filter hook input priority .+; policy accept;", line) for line in lines)
            headers = (f"table inet {table} {{", "chain input {", "}")
            lines = [line for line in lines if line not in headers and not line.startswith("type ")]
            if result.returncode or not has_hook:
                lines = []
        else:
            prefix = f"add rule inet {table} input "
            lines = [
                line.removeprefix(prefix) for line in saved[port].read_text(encoding="utf-8").splitlines()
                if line.startswith(prefix)
            ]
        protocols, lists, valid = parse(lines, port)
        state = ("正常" if valid else "规则异常") if port in live else "未生效"
        enabled = port in saved and subprocess.run(
            ["systemctl", "is-enabled", "--quiet", f"jsh-whitelist@{port}.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0
        boot = "已启用" if enabled else "未启用"
        print(f"\n【端口 {port}】 {state} | 开机恢复：{boot}")
        print("协议：" + ("、".join(p.upper() for p in protocols) or "规则异常"))
        for protocol in protocols:
            for version in (4, 6):
                print(f"{protocol.upper()} IPv{version}：{lists.get((protocol, version), '规则异常')}")

    if not ports:
        print("没有设置任何白名单")


def remove_whitelist():
    if os.geteuid() != 0:
        raise SystemExit("必须使用 root")
    if sys.argv[2:]:
        raise SystemExit("白名单解除参数无效")
    port = int(os.environ["P"])
    if not 1 <= port <= 65535:
        raise SystemExit("端口必须为 1–65535")
    directory = Path("/etc/jsh-whitelist")
    template = Path("/etc/systemd/system/jsh-whitelist@.service")
    boot_directory = template.parent / "sysinit.target.wants"


    def numbers(pattern, body):
        return {int(item) for item in re.findall(pattern, body) if 1 <= int(item) <= 65535}


    with open("/run/lock/jsh-whitelist.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tables = subprocess.check_output(["nft", "-n", "list", "tables"], text=True)
        live = numbers(r"(?m)^table inet s5wl_([1-9][0-9]{0,4})$", tables)
        listed = subprocess.check_output(
            ["systemctl", "list-unit-files", "--no-legend", "--no-pager"], text=True
        )
        loaded = subprocess.check_output(
            ["systemctl", "list-units", "--type=service", "--all", "--plain",
             "--no-legend", "--no-pager"], text=True
        )
        links = "\n".join(link.name for link in boot_directory.glob("jsh-whitelist@*.service"))
        units = numbers(
            r"(?m)^\s*jsh-whitelist@([1-9][0-9]{0,4})\.service(?:\s|$)",
            "\n".join((listed, loaded, links))
        )
        saved = numbers(
            r"(?m)^([1-9][0-9]{0,4})\.nft$", "\n".join(file.name for file in directory.glob("*.nft"))
        )
        tag = "jieshu-node:" + os.environ["JIESHU_RULE_OWNER"]
        if port in units and port not in saved:
            raise SystemExit("白名单开机归属不明，请从全局管理处理")
        if port in saved:
            rows = [row for row in (directory / f"{port}.nft").read_text(encoding="utf-8").splitlines() if row.startswith("add rule ")]
            if not rows or any(not row.endswith(f'comment "{tag}"') for row in rows):
                raise SystemExit("白名单有其他归属，请从全局管理处理")
        if port in live:
            active = json.loads(subprocess.check_output(["nft", "-j", "list", "table", "inet", f"s5wl_{port}"], text=True))
            rules = [row["rule"] for row in active["nftables"] if "rule" in row]
            if not rules or any(row.get("comment") != tag for row in rules):
                raise SystemExit("运行白名单有其他归属，请从全局管理处理")
        if port in units or template.is_file():
            subprocess.run(
                ["systemctl", "disable", "--now", f"jsh-whitelist@{port}.service"],
                check=True
            )
        if port in live:
            subprocess.run(["nft", "delete", "table", "inet", f"s5wl_{port}"], check=True)
        (directory / f"{port}.nft").unlink(missing_ok=True)
        (directory / f".{port}.tmp").unlink(missing_ok=True)
        print(f"端口 {port}：白名单已解除")


if __name__ == "__main__":
    commands = {"white-set": set_whitelist, "white-list": list_whitelists, "white-del": remove_whitelist}
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in commands:
        sys.exit("白名单命令无效")
    if command != "white-list" and not re.fullmatch(r"[0-9a-f]{32}", os.environ.get("JIESHU_RULE_OWNER", "")):
        sys.exit("需要已确认的 SOCKS5 节点实例")
    os.umask(0o077)
    try:
        commands[command]()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        sys.exit(str(error))

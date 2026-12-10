"""Chinese terminal menu for the HY2 VPS and its installed components."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import time

ROOT = Path("/var/lib/hy2")
TEMP = ROOT / "temp"
FIREWALL = ROOT / "manual-guard/state.json"
TEMPLATES = Path("/var/lib/hy2jieshu/templates.json")
PORTBW = Path("/var/lib/portbw-tbf/policies.json")
MAIN_LINK = Path("/root/hy2_main_url.txt")
ACTIVE_SUBSCRIPTION = Path("/root/hy2_active_subscription_base64.txt")
SOURCE = Path(__file__).resolve().parent
VIEWS = runpy.run_path(str(SOURCE / "hy2-menu-views.py"))
table = VIEWS["render_table"]
SOCKS_CORE = Path("/usr/local/lib/socks5-manager/socks5.py")
SOCKS_POLICY = "/usr/local/lib/jieshu-portstate.py"
SOCKS_WHITELIST = SOURCE / "hy2-socks-whitelist.py"
QUOTA_STATUS = {"active": "正常", "exhausted": "用尽", "stale": "防护异常", "none": "未启用"}
SERVICE_STATUS = {"active": "运行", "inactive": "停止", "failed": "故障",
                  "activating": "启动中", "deactivating": "停止中"}


def prompt(label, default=""):
    value = input(f"{label}" + (f" [{default}]" if default != "" else "") + "：").strip()
    return value or str(default)


def number(text, minimum, maximum):
    if not re.fullmatch(r"[0-9]{1,10}", text) or not minimum <= int(text) <= maximum:
        raise ValueError(f"请输入 {minimum}～{maximum} 之间的整数。")
    return int(text)


def port(text):
    return number(text, 1, 65535)


def confirm(text):
    return prompt(f"{text}，输入 yes 确认") == "yes"


def choose(title, entries, *, by_port=None):
    print(f"\n—— {title} ——")
    for index, (label, _) in enumerate(entries, 1):
        print(f"  {index}. {label}")
    print("  0. 返回")
    while True:
        value = prompt("请选择编号或直接输入端口（P 端口可消除歧义）" if by_port else "请选择", "0")
        if value == "0":
            return None
        if re.fullmatch(r"[1-9][0-9]{0,4}", value) and int(value) <= len(entries):
            return entries[int(value) - 1][1]
        if by_port:
            match = re.fullmatch(r"(?:[Pp]\s+)?([0-9]{1,5})", value)
            if match and 1 <= int(match[1]) <= 65535:
                return partial(by_port, match[1])
        print("请选择列表里的编号。")


def operation_errors(api):
    return (api.Failure, ValueError, OSError, KeyError, subprocess.SubprocessError)


def run_choice(api, title, entries):
    while (action := choose(title, entries)) is not None:
        try:
            action()
        except operation_errors(api) as error:
            print(f"未完成：{error}")


def fields(file):
    return dict(line.split("=", 1) for line in file.read_text(encoding="utf-8").splitlines() if "=" in line)


def available(api, component):
    return api.installed(component)


def hy2_nodes(api):
    guards = api.read(FIREWALL)
    wg_health = "—"
    if available(api, "wg"):
        result = api.run("jieshu-wg", "status", "wg-nat", "--json", capture=True, check=False)
        if result.returncode:
            wg_health = "查询失败"
        else:
            wg = json.loads(result.stdout)
            if wg["maintenance"]:
                wg_health = "维护中"
            else:
                wg_health = "健康" if wg["live"] and any(p["fresh"] for p in wg["peers"]) else "未握手"
    nodes = []
    for line in api.run("hy2_audit.sh", "--tsv", capture=True).splitlines():
        (unit, state, port_text, listening, family, landing, quota, total, used, left, percent,
         ttl, expires, ip_limit, occupied, sticky) = line.split("\t")
        if not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
            continue
        p = int(port_text)
        tag = unit[:-len(".service")]
        metadata = TEMP / f"{tag}.env" if tag != "hy2" else ROOT / "main/main.env"
        meta = fields(metadata) if metadata.is_file() else {}
        restrictions = []
        if p in guards.get("paused", []):
            restrictions.append("暂停")
        for key, name in (("bans", "黑名单"), ("allowed", "白名单")):
            if guards.get(key, {}).get(port_text):
                restrictions.append(name)
        ip = "未启用" if ip_limit in ("-", "0") else "查询异常" if occupied == "异常" or not occupied.isdecimal() else (
            "空闲" if occupied == "0" else f"{occupied}/{ip_limit} · {sticky}s")
        expiry = int(meta.get("EXPIRE_EPOCH", "0") or "0") or None
        ttl = VIEWS["countdown"](expiry - int(time.time())) if expiry is not None else "—"
        public = meta.get("PUBLIC_PORT", p)
        nodes.append(dict(kind="hy2", tag=tag, unit=unit, state=state, listening=listening, family=family,
                          landing=landing, public=int(public), expiry=expiry,
                          port=p, quota=QUOTA_STATUS.get(quota, quota), total=total, used=used, left=left,
                          percent=percent, ttl=ttl, expires=expires, ip=ip, meta=meta, path=metadata,
                          access="、".join(restrictions) or "—", wg=wg_health if landing == "nat" else "—"))
    return nodes


def socks_nodes(api):
    core = runpy.run_path(str(SOCKS_CORE))
    try:
        accounts = core["nodes"]()
    except core["Fail"] as error:
        raise api.Failure(str(error)) from error
    if not accounts:
        return []
    try:
        counters = core["snapshot_pair"]()
    except core["Fail"]:
        counters = None
    listeners = VIEWS["output"](api, "ss", "-Hltn")
    tcp = {line.split()[3].rsplit(":", 1)[-1] for line in (listeners or "").splitlines() if len(line.split()) >= 4}
    rules = VIEWS["output"](api, "nft", "-j", "list", "tables")
    tables = {(row["table"].get("family"), row["table"].get("name"))
              for row in json.loads(rules)["nftables"] if "table" in row} if rules is not None else set()
    nodes = []
    now = int(time.time())
    for account in accounts:
        try:
            state = core["nstate"](account, snaps=counters)
        except core["Fail"] as error:
            raise api.Failure(str(error)) from error
        total, used, left, percent = core["quota_values"](account, state)
        p = account["port"]
        rules_for_node = []
        for table_name, path, active, saved in (
            (f"s5wl_{p}", Path(f"/etc/jsh-whitelist/{p}.nft"), "白名单", "白名单未加载"),
            (f"pause_vless_{p}", Path(f"/var/lib/jieshu/node-pauses/{p}"), "已封禁", "封禁未加载"),
        ):
            if ("inet", table_name) in tables:
                rules_for_node.append(active)
            elif path.is_file():
                rules_for_node.append(saved if rules is not None else "无法确认")
        listening = "未知" if listeners is None else "yes" if state["unit_active"] and str(p) in tcp else "no"
        phase = account["phase"]
        expiry = account["expires"]
        label = ("清理中" if phase == "deleting" else "待恢复" if phase != "active" else
                 "已到期" if expiry <= now else "无法确认" if listeners is None else
                 "运行中" if listening == "yes" else "服务或监听异常")
        quota = ("防护异常" if not state["protection_ready"] else "未启用" if total is None else
                 "无法确认" if left is None else "用尽" if left == 0 else "正常")
        occupied = state["ip_active"]
        ip = ("未启用" if not account["ip_limit"] else "查询异常" if occupied is None else
              f"{occupied}/{account['ip_limit']} · {account['sticky']}s")
        size = core["human_bytes"]
        nodes.append(dict(kind="socks5", tag=account["id"], port=p, public=account["public_port"],
                          unit=core["service"](account), instance=account["instance"], state=label,
                          phase=phase, listening=listening, family="", landing="local", expiry=expiry,
                          expires=VIEWS["timestamp"](expiry), ttl=VIEWS["countdown"](expiry - now),
                          total=size(total) if total is not None else "不限", used=size(used) if total else "—",
                          left=size(left) if total else "—", percent=percent or "-", quota=quota, ip=ip,
                          left_bytes=left if left is not None else float("inf"),
                          access="、".join(rules_for_node) or ("无法确认" if rules is None else "—"), wg="—",
                          reset=(account.get("quota") or {}).get("reset_at"), meta=state))
    return nodes


def snapshot(api):
    nodes = hy2_nodes(api) if api.MAIN.is_file() else []
    if available(api, "socks5"):
        nodes.extend(socks_nodes(api))
    policies = api.read(PORTBW).get("ports", {}) if available(api, "portbw") else {}
    for node in nodes:
        policy = policies.get(str(node["port"]))
        node["bw"] = ("自动" if policy.get("auto") else "静态") if policy else "—"
    return nodes


def status_label(node):
    if node["kind"] == "socks5":
        return node["state"]
    if node["expiry"] and node["expiry"] <= time.time():
        return "已到期"
    if node["listening"] == "yes":
        return "运行中"
    return "服务或监听异常" if node["state"] == "active" else SERVICE_STATUS.get(node["state"], node["state"])


def node_label(node):
    if node["kind"] == "socks5":
        return "SOCKS5 · TCP"
    role = "主节点" if node["tag"] == "hy2" else "WG-NAT" if node["landing"] == "nat" else "直连"
    return f"HY2 · {role} / IPv{node['family']}"


def listed_bytes(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(B|[KMGTPE]i?B)", value)
    return float(match[1]) * 1024 ** "BKMGTPE".index(match[2][0]) if match else float("inf")


def overview(api):
    view, sort = "A", "P"
    nodes = snapshot(api)
    filters = {
        "A": ("全部", lambda n: True),
        "L": ("HY2 直连", lambda n: n["kind"] == "hy2" and n["landing"] == "local"),
        "W": ("HY2 WG-NAT", lambda n: n["landing"] == "nat"),
        "X": ("SOCKS5", lambda n: n["kind"] == "socks5"),
        "T": ("七天内到期", lambda n: n["expiry"] is not None and 0 < n["expiry"] - time.time() <= 604800),
        "Q": ("配额耗尽", lambda n: n["quota"] == "用尽"),
        "D": ("异常或非监听", lambda n: n["listening"] != "yes" or n["quota"] == "防护异常"
              or (n["landing"] == "nat" and n["wg"] != "健康")),
    }
    sorts = {
        "P": ("端口", lambda n: n["port"]),
        "E": ("到期时间", lambda n: n["expiry"] or float("inf")),
        "B": ("剩余流量", lambda n: n.get("left_bytes", listed_bytes(n["left"]))),
        "U": ("用量比例", lambda n: -float(n["percent"].rstrip("%")) if n["percent"] not in ("-", "—") else 1),
    }
    while True:
        selected = sorted(filter(filters[view][1], nodes), key=lambda n: (sorts[sort][1](n), n["port"]))
        print(f"\n节点总览 · 筛选 {filters[view][0]} · 排序 {sorts[sort][0]}")
        table(("本机\n公网端口", "节点", "状态", "剩余\n到期北京时间", "总额\n已用\n剩余", "比例", "配额", "IP 占位",
               "限速", "访问限制", "WG"), [
            (f"{n['port']}\n{n['public']}" if n["public"] != n["port"] else n["port"],
             f"{node_label(n)}\n{n['tag']}", status_label(n), f"{n['ttl']}\n{n['expires']}",
             "\n".join((n["total"], n["used"], n["left"])), n["percent"], n["quota"], n["ip"],
             n["bw"], n["access"], n["wg"]) for n in selected], right=(0, 4, 5))
        if not selected:
            print("当前筛选无节点。")
        print("F 筛选 · S 排序 · R 刷新 · D 异常或非监听 · V 原生命令明细 · 可直接输入端口")
        command = prompt("输入端口管理，0 返回", "0").upper()
        if command == "0":
            return
        if command == "F":
            view = choose("筛选", [(label, key) for key, (label, _) in filters.items()]) or view
        elif command == "S":
            sort = choose("排序", [(label, key) for key, (label, _) in sorts.items()]) or sort
        elif command in filters:
            view = command
        elif command in sorts:
            sort = command
        else:
            try:
                if command == "V":
                    if api.MAIN.is_file():
                        api.run("hy2_audit.sh", check=False)
                    if available(api, "socks5"):
                        api.run("socks5", "audit", check=False)
                    continue
                if command != "R":
                    node = find(nodes, command)
                    if node is not None:
                        node_menu(api, node)
                nodes = snapshot(api)
            except operation_errors(api) as error:
                print(f"未完成：{error}")


def find(nodes, selected, *, disambiguate=True):
    selected = port(selected)
    matches = [node for node in nodes if selected == node["port"] or (disambiguate and selected == node["public"])]
    if not matches:
        raise ValueError(f"找不到端口 {selected} 对应的节点。")
    if len(matches) == 1:
        return matches[0]
    if not disambiguate:
        raise ValueError(f"端口 {selected} 对应多个节点，请逐个管理。")
    return choose("端口匹配多个节点，请核对本机和公网端口", [
        (f"{node_label(n)} · {n['tag']} · 本机 {n['port']} / 公网 {n['public']}", n) for n in matches])


def manage_port(api, selected):
    if selected not in ("", "0"):
        port(selected)
        node = find(snapshot(api), selected)
        if node is not None:
            node_menu(api, node)


def subscriptions(api):
    links = []
    for node in snapshot(api):
        if node.get("kind", "hy2") != "hy2":
            continue
        if (node["listening"] != "yes" or node["quota"] in {"用尽", "防护异常"} or "暂停" in node["access"]
                or (node["landing"] == "nat" and node["wg"] != "健康")
                or (node["tag"] != "hy2" and int(node["meta"]["EXPIRE_EPOCH"]) <= time.time())):
            continue
        path = MAIN_LINK if node["tag"] == "hy2" else node["path"].with_suffix(".url")
        if path.is_file():
            links.extend(line for line in path.read_text(encoding="utf-8").splitlines()
                         if line.startswith(("hy2://", "hysteria2://")))
    body = "\n".join(links)
    api.atomic(ACTIVE_SUBSCRIPTION, base64.b64encode(body.encode()) + b"\n")
    print(body or "当前没有有效节点。")
    print(f"Base64 订阅文件 {ACTIVE_SUBSCRIPTION}")


def reset_table(api, selected=None):
    now = int(time.time())
    rows = []
    for n in snapshot(api):
        if selected is not None and n["port"] != selected:
            continue
        if n["kind"] == "socks5":
            after = n.get("reset") or 0
        else:
            quota = ROOT / "quota" / f"{n['port']}.env"
            data = fields(quota) if quota.is_file() else {}
            after = int(data.get("NEXT_RESET_EPOCH", "0")) if int(data.get("RESET_INTERVAL_SECONDS", "0")) else 0
        expires = n["expiry"]
        if after > 0 and (expires is None or (now < expires and after < expires)):
            when = VIEWS["timestamp"](after)
            delta = after - now
            remaining = VIEWS["countdown"](delta) if delta > 0 else "到点待执行"
            rows.append((after, n["port"], node_label(n), when, remaining, n["quota"]))
    table(("端口", "类型", "下次重置（北京时间）", "剩余", "配额状态"),
          [row[1:] for row in sorted(rows)], right=(0,))
    if not rows:
        print("没有有效的自动重置计划。")


def resets(api):
    def by_port():
        selected = prompt("本机端口，0 返回", "0")
        if selected != "0":
            reset_table(api, port(selected))

    run_choice(api, "配额重置时间", [("查看全部节点", partial(reset_table, api)), ("按端口查询", by_port)])


def create(api):
    templates = api.read(TEMPLATES)
    if templates:
        print("模板 " + "、".join(sorted(templates)))
    name = prompt("使用模板名称（留空新建）") if templates else ""
    if name and name not in templates:
        raise ValueError("找不到该模板。")
    options = templates.get(name)
    if options is None:
        landing = prompt("出口 1. 直连  2. WG-NAT", "1") if available(api, "wg") else "1"
        if landing not in ("1", "2"):
            raise ValueError("无效的出口选项。")
        family = number(prompt("入站地址族 4 或 6", "4"), 4, 6)
        if family not in (4, 6):
            raise ValueError("地址族需为 4 或 6。")
        options = dict(D=str(number(prompt("有效期（小时）", "24"), 1, 596523) * 3600),
                       IP_VERSION=str(family), PQ_GIB=prompt("配额 GiB（留空无限制）"),
                       IP_LIMIT=str(number(prompt("来源 IP 数量上限", "0"), 0, 65535)),
                       IP_STICKY_SECONDS=str(number(prompt("IP 占位时间（秒）", "120"), 1, 2147483647)),
                       LANDING="nat" if landing == "2" else "local")
    env = dict(options)
    fixed = prompt("固定端口（留空自动分配）")
    if fixed:
        env.update(PORT_START=str(port(fixed)), PORT_END=str(port(fixed)))
    identifier = prompt("节点名（留空自动生成）")
    if identifier:
        env["id"] = identifier
    api.run("hy2_mktemp.sh", env=env)
    if not name:
        name = prompt("另存为模板（留空跳过）")
        if name:
            if name in templates and not confirm(f"覆盖模板 {name}"):
                return
            templates[name] = options
            api.save(TEMPLATES, templates)


def hy2_access_table(api, p=None):
    data = api.read(FIREWALL)
    rows = [(target, label, value) for key, label in (("bans", "黑名单"), ("allowed", "白名单"))
            for target, addresses in data.get(key, {}).items() for value in addresses
            if p is None or str(p) == str(target)]
    rows.extend((target, "暂停", "所有 UDP 来源") for target in data.get("paused", []) if p is None or p == target)
    table(("端口", "UDP 规则", "来源"), sorted(rows, key=lambda row: int(row[0])), right=(0,))
    if not rows:
        print("没有登记的 HY2 访问规则。")


def protection(api, node):
    p = node["port"]

    def change(command, addresses=()):
        if callable(addresses):
            addresses = addresses()
        if confirm(f"对 HY2 UDP 端口 {p} 执行本项访问限制操作"):
            with node_lock():
                check_hy2_identity(node)
                api.run("hy2-guard", command, p, *addresses)

    actions = [
        ("查看端口访问规则", partial(hy2_access_table, api, p)),
        ("屏蔽来源", partial(change, "ban", lambda: (prompt("IP 或 CIDR"),))),
        ("解除来源屏蔽", partial(change, "unban", lambda: (prompt("IP 或 CIDR"),))),
        ("清空此端口黑名单", partial(change, "clear")),
        ("设置 UDP 白名单", partial(change, "allow", lambda: prompt("IP/CIDR（空格分隔）").split())),
        ("解除白名单", partial(change, "unallow")),
        ("暂停端口", partial(change, "pause")),
        ("恢复端口", partial(change, "resume")),
    ]
    run_choice(api, f"端口 {p} · HY2 访问限制", actions)


@contextmanager
def node_lock(name="temp"):
    fd = os.open(f"/run/hy2/{name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def check_hy2_identity(node):
    try:
        current = fields(node["path"])
    except FileNotFoundError as error:
        raise ValueError("节点已不存在。") from error
    keys = ("TAG", "CREATE_EPOCH", "INSTALL_EPOCH", "PORT", "MAIN_PORT", "PASSWORD", "MAIN_PASSWORD")
    if not current or any(current.get(key) != node["meta"].get(key) for key in keys):
        raise ValueError("节点实例已变化，请从总览重新选择。")
    return current


def renew(api, node):
    hours = number(prompt("增加有效期（小时）"), 1, 596523)
    if not confirm(f"续期端口 {node['port']}"):
        return
    with node_lock(), node_lock("quota"):
        meta = check_hy2_identity(node)
        expires = int(meta["EXPIRE_EPOCH"])
        if expires <= int(time.time()):
            raise ValueError("节点已到期。")
        new_expiry = expires + hours * 3600
        duration = new_expiry - int(meta["CREATE_EPOCH"])
        if not 0 < duration <= 2147483647:
            raise ValueError("累计有效期超出范围。")
        replacements = {"EXPIRE_EPOCH": new_expiry, "DURATION_SECONDS": duration}

        def updated(path):
            text = path.read_text(encoding="utf-8")
            for key, value in replacements.items():
                text, occurrences = re.subn(rf"(?m)^{key}=.*$", f"{key}={value}", text)
                if occurrences != 1:
                    raise ValueError(f"到期时间字段异常：{path.name}")
            return text.encode()

        data = updated(node["path"])
        quota = ROOT / "quota" / f"{node['port']}.env"
        if quota.is_file():
            quota_data = fields(quota)
            if quota_data.get("OWNER_KIND") != "temp" or quota_data.get("OWNER_TAG") != node["tag"]:
                raise ValueError("现有配额归属与临时节点不符。")
            original_quota = quota.read_bytes()
            api.atomic(quota, updated(quota))
            try:
                api.atomic(node["path"], data)
            except OSError:
                api.atomic(quota, original_quota)
                raise
        else:
            api.atomic(node["path"], data)
    api.run("systemctl", "restart", node["unit"])
    print("续期完成，原配额周期、连接地址和凭据继续有效。")


def rates():
    options = (("up", "上传 Mbps", "40"), ("down", "下载 Mbps", "40"),
               ("auto-up", "降档上传 Mbps", "18"), ("auto-down", "降档下载 Mbps", "18"),
               ("trigger", "触发阈值 %", "90"), ("after", "触发持续时间", "45s"),
               ("hold", "保护时长", "120s"), ("cooldown", "冷却时长", "60s"))
    return [item for key, label, default in options for item in (f"--{key}", prompt(label, default))]


def node_policy(api, node, *arguments, remove=False):
    p = node["port"]
    with node_lock():
        current = check_hy2_identity(node)
        owner = current.get("PORTBW_OWNER")
        if remove:
            args = ("delete-owned", p, owner) if owner else ()
            if not args:
                raise ValueError("本节点没有登记的限速策略。")
            api.run("portbw", *args)
        else:
            if not owner:
                if arguments[:2] == ("auto", "off"):
                    raise ValueError("本节点没有登记的限速策略。")
                owner = secrets.token_hex(16)
                data = node["path"].read_bytes()
                api.atomic(node["path"], data.rstrip(b"\n") + f"\nPORTBW_OWNER={owner}\n".encode())
            api.run("portbw", *arguments, env={"JIESHU_RULE_OWNER": owner})
        api.run("logger", "-t", "hy2-portbw", f"port={p} action={arguments[:2] or ('delete',)}",
                check=False)


def socks_call(api, node, command, *args):
    # Native SOCKS5 commands validate this token while holding their manager lock.
    ref = node["port"] if node["tag"].isdecimal() else node["tag"]
    api.run("socks5", command, ref, *args, env={"JIESHU_EXPECT_INSTANCE": node["instance"]})


def socks_policy(api, node, *command, env=None):
    api.run(SOCKS_POLICY, "manage", node["port"], node["instance"], *command, env=env)


def limit_history(api, p=None):
    def show(recent):
        args = ["journalctl", "--no-pager", "-o", "short-iso"]
        if recent:
            args.append("--since=-24h")
        if p is not None:
            args.append(f"--grep=^({p} (up|down):|port={p} )")
        api.run(*args, "-u", "portbw-tbf.service", "+", "SYSLOG_IDENTIFIER=hy2-portbw",
                env={"TZ": "Asia/Shanghai"}, check=False)

    run_choice(api, "限速历史", [
        ("最近 24 小时", partial(show, True)), ("全部留存日志", partial(show, False)),
    ])


def live_limit(api, p):
    print("实时刷新采样和保护倒计时，按 Ctrl+C 返回。")
    try:
        while True:
            print(time.strftime("%H:%M:%S"))
            if not VIEWS["limit_view"](api, p, detailed=True):
                return
            time.sleep(2)
    except KeyboardInterrupt:
        print()


def port_limit(api, node):
    p = node["port"]

    def change(*command, remove=False):
        if not confirm(f"修改端口 {p} 的限速策略"):
            return
        if node["kind"] == "socks5":
            socks_policy(api, node, "portbw", *command)
        else:
            node_policy(api, node, *command, remove=remove)

    run_choice(api, f"端口 {p} · 限速", [
        ("查看现有限速", partial(VIEWS["limit_view"], api, p)),
        ("查看自动降档与内核状态", partial(VIEWS["limit_view"], api, p, detailed=True)),
        ("实时查看采样和保护倒计时", partial(live_limit, api, p)),
        ("限速历史", partial(limit_history, api, p)),
        ("静态限速（Mbps）", lambda: change("set", p, prompt("上传 Mbps"), prompt("下载 Mbps"))),
        ("修改上传限速", lambda: change("up", p, prompt("上传 Mbps"))),
        ("修改下载限速", lambda: change("down", p, prompt("下载 Mbps"))),
        ("启用自动降档（Mbps）", lambda: change("auto", "set", p, *rates())),
        ("关闭自动降档", lambda: change("auto", "off", p)),
        ("解除节点限速", lambda: change("del", p, remove=True)),
    ])


def batch_limit(api):
    selected = [n for n in snapshot(api) if n["landing"] == "nat" and n["listening"] == "yes"]
    if not selected:
        print("没有可设置限速的 WG-NAT 临时节点。")
        return
    protected = {22, 443}
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if len(connection) == 4 and connection[-1].isdigit():
        protected.add(int(connection[-1]))
    ports = [node["port"] for node in selected]
    if protected.intersection(ports) or len(set(ports)) != len(ports):
        raise ValueError("此批次含受保护端口或重复端口，未应用。")
    options = rates()
    if confirm("为这些 WG-NAT 端口设置自动降档 " + "、".join(map(str, ports))):
        completed = 0
        for node in selected:
            try:
                node_policy(api, node, "auto", "set", node["port"], *options)
                completed += 1
            except operation_errors(api) as error:
                print(f"{node['port']}：{error}")
        print(f"完成 {completed} 个，未完成 {len(selected) - completed} 个。")


DELETED = object()


def delete_node(api, node):
    if node["kind"] == "socks5":
        socks_call(api, node, "del")
    else:
        with node_lock():
            check_hy2_identity(node)
            api.run("hy2_cleanup_one.sh", node["tag"], env={"FORCE": "1", "HY2_TEMP_LOCK_HELD": "1"})
    return DELETED


def batch_nodes(api, pending=False):
    nodes = [n for n in snapshot(api) if n["tag"] != "hy2" or n["kind"] == "socks5"]
    if pending:
        nodes = [n for n in nodes if (n["kind"] == "hy2" and n["listening"] != "yes") or
                 (n["kind"] == "socks5" and (n["phase"] == "deleting" or n["expiry"] <= time.time()))]
    table(("本机端口", "类型", "节点", "状态", "到期北京时间"),
          [(n["port"], node_label(n), n["tag"], status_label(n), n["expires"]) for n in nodes], right=(0,))
    if not nodes:
        print("暂无可选节点。")
        return
    targets = prompt("输入待删除的本机端口（空格分隔），0 返回", "0")
    if targets == "0":
        return
    ports = dict.fromkeys(port(item) for item in targets.split())
    selected = [find(nodes, str(p), disambiguate=False) for p in ports]
    if not confirm("永久删除这些节点及其所属规则 " + "、".join(f"{n['tag']}({n['port']})" for n in selected)):
        return
    completed = 0
    for node in selected:
        try:
            delete_node(api, node)
            completed += 1
        except operation_errors(api) as error:
            print(f"{node['port']} 未删除或待恢复：{error}")
    print(f"完成 {completed} 个，未完成 {len(selected) - completed} 个。")


def pending_nodes(api):
    actions = [("查看待清理节点并重试清理", partial(batch_nodes, api, True)),
               ("选择临时节点批量删除", partial(batch_nodes, api))]
    if available(api, "portbw"):
        actions.append(("为 WG-NAT 临时节点批量设置自动降档", partial(batch_limit, api)))
    run_choice(api, "批量节点管理", actions)


def node_details(node):
    meta = node["meta"]
    address = meta.get("host") if node["kind"] == "socks5" else (
        meta.get("SERVER_ADDR") or meta.get("PUBLIC_DOMAIN") or meta.get("HY_DOMAIN"))
    table(("项目", "详情"), [
        ("节点", node["tag"]), ("类型", node_label(node)), ("运行状态", status_label(node)),
        ("连接地址", address or "—"), ("本机 / 公网端口", f"{node['port']} / {node['public']}"),
        ("到期北京时间", node["expires"]),
        ("剩余有效期", node["ttl"]), ("配额防护", node["quota"]),
        ("总配额 / 已用 / 剩余", f"{node['total']} / {node['used']} / {node['left']}"),
        ("来源 IP 占位", node["ip"]), ("访问限制", node["access"]),
        ("端口限速", node["bw"]), ("WG 出口", node["wg"]),
    ])


def node_traffic(api, command, selector):
    run_choice(api, "每日流量查询", [
        ("查看逐日明细", lambda: api.run(command, selector)),
        ("显示完整历史 JSON", lambda: api.run(command, selector, "--json")),
    ])


def hy2_actions(api, node):
    p = node["port"]
    tag = node["tag"]

    def checked(*command):
        # The native quota and IP helpers take their own HY2 locks.
        check_hy2_identity(node)
        api.run(*command)

    def quota_value():
        size = prompt("总配额 GiB")
        if confirm(f"设置端口 {p} 的配额并清零本期已用流量"):
            checked("pq_add.sh", p, size)

    def link():
        check_hy2_identity(node)
        path = MAIN_LINK if tag == "hy2" else node["path"].with_suffix(".url")
        print(path.read_text(encoding="utf-8").strip())

    actions = [
        ("查看节点详情", partial(node_details, node)), ("查看原生连接链接", link),
        ("查看节点日志", lambda: api.run("journalctl", "--no-pager", "-n", "40", "-u", node["unit"])),
        ("配额详情", lambda: api.run("pq_audit.sh", p)),
        ("查看来源 IP 占位", lambda: api.run("hy2_audit.sh", "--occupancy", p)),
        ("设置总配额并清零本期用量", quota_value),
        ("取消配额", lambda: checked("pq_del.sh", p) if confirm(f"取消端口 {p} 的配额") else None),
        ("设置来源 IP 限制", lambda: checked("ip_set.sh", p, prompt("IP 数量上限"), prompt("占位秒数", "120"))),
        ("取消来源 IP 限制", lambda: checked("ip_del.sh", p) if confirm(f"取消端口 {p} 的 IP 限制") else None),
    ]
    if tag != "hy2":
        actions.extend([
            ("调整本期剩余配额", lambda: checked("pq_keepcycle.sh", p, prompt("本期剩余 GiB"), "--remaining")
             if confirm(f"调整端口 {p} 的本期余额") else None),
            ("续期", partial(renew, api, node)),
            ("永久删除节点", lambda: delete_node(api, node) if confirm(f"永久删除端口 {p} 的节点") else None),
        ])
    if available(api, "traffic"):
        actions.append(("每日流量查询", partial(node_traffic, api, "hy2_traffic", "main" if tag == "hy2" else p)))
    if available(api, "abuse"):
        actions.append(("UDP 访问与滥用审计", lambda: api.run(
            "hy2-abuse", p, "--days", number(prompt("查询最近多少天", "7"), 1, 90))))
    if available(api, "guard"):
        actions.append(("访问限制与端口封禁", partial(protection, api, node)))
    return actions


def same_node(current, shown):
    if (current["kind"], current["tag"], current["port"]) != (shown["kind"], shown["tag"], shown["port"]):
        return False
    if shown["kind"] == "socks5":
        return current["instance"] == shown["instance"]
    return all(current["meta"].get(key) == shown["meta"].get(key)
               for key in ("CREATE_EPOCH", "INSTALL_EPOCH", "PASSWORD", "MAIN_PASSWORD"))


def node_menu(api, node):
    original = node
    title = f"节点管理 · {node['tag']} · {node['port']}"
    while True:
        if node is None:
            print("原节点已不存在或实例已变化。")
            actions = [("重新查询原节点", lambda: None)]
        else:
            table(("类型", "本机端口", "状态", "配额", "来源 IP", "到期北京时间"),
                  [(node_label(node), node["port"], status_label(node), node["quota"], node["ip"], node["expires"])],
                  right=(1,))
            actions = socks_actions(api, node) if node["kind"] == "socks5" else hy2_actions(api, node)
            if available(api, "portbw"):
                actions.append(("端口限速", partial(port_limit, api, node)))
        action = choose(title, actions)
        if action is None:
            return
        try:
            if action() is DELETED:
                return
        except operation_errors(api) as error:
            print(f"未完成：{error}")
        try:
            node = next((n for n in snapshot(api) if same_node(n, original)), None)
        except operation_errors(api) as error:
            print(f"刷新失败：{error}")


def setup(api):
    while True:
        options = [name for name in api.COMPONENTS if not available(api, name)]
        if not options:
            print("可选组件均已安装。")
            return
        print("可选组件 " + "  ".join(f"{i}. {api.COMPONENTS[name][0]}" for i, name in enumerate(options, 1)))
        text = prompt("选择组件编号（空格分隔），0 返回", "0")
        if text == "0":
            return
        try:
            choices = sorted({number(value, 1, len(options)) for value in text.split()})
            api.start([options[n - 1] for n in choices], argparse.Namespace(
                domain=None, core_version=None, tls=None, email=None, cert=None, key=None, wg_port=None))
        except operation_errors(api) as error:
            print(f"未完成：{error}")


def wg_menu(api):
    def status():
        return json.loads(api.run("jieshu-wg", "status", "wg-nat", "--json", capture=True))

    def show():
        state = status()
        table(("接口", "地址", "状态"), [(state["interface"], state["address"],
              "维护中" if state["maintenance"] else "运行" if state["live"] else "接口未运行")])
        VIEWS["render_wg"](state, state["peers"])

    def pair():
        name = prompt("NAT Peer 名称（须唯一）")
        mode = prompt("1. NAT 发起  2. VPS 发起", "1")
        if mode not in ("1", "2"):
            raise ValueError("请选择连接模式。")
        flag, label = ("--endpoint", "VPS 公网 IPv4 或域名") if mode == "1" else (
            "--nat-endpoint", "NAT 外部地址:端口（留空自动识别）")
        endpoint = prompt(label)
        api.run("hy2-wg", "pair", name, *([flag, endpoint] if endpoint else []))

    def gateway():
        state = status()
        current = next((peer for peer in state["peers"] if peer["name"] == "gateway"), None)
        if current is None:
            raise ValueError("请先登记 WireGuard 网关。")
        return state, current

    def replace():
        state, current = gateway()
        key = prompt("新网关公钥", current["key"])
        previous = f"{current['host']}:{current['port']}" if current["host"] else "-"
        endpoint = prompt("新 NAT 地址:端口（被动模式填 -）", previous)
        if confirm("修改网关后将重新核对 WireGuard 握手与出口"):
            api.run("hy2-wg", "replace", current["key"], key, state["address"], endpoint)

    def delete():
        state, current = gateway()
        VIEWS["render_wg"](state, [current])
        if confirm("删除当前网关会中断此 VPS 的 WG 出口"):
            api.run("hy2-wg", "delete", current["key"])

    run_choice(api, "WireGuard 出口管理", [
        ("查看状态", show),
        ("双端登记", pair),
        ("协调 Peer 与接口", lambda: api.run("hy2-wg", "reconcile")),
        ("出口与握手检查", lambda: api.run("hy2-wg", "health")),
        ("在线修改网关", replace),
        ("删除网关", delete),
    ])


def socks_audit(api, node):
    def report(command):
        days = number(prompt("查询最近多少天", "7"), 1, 90)
        flags = ()
        if command == "access-errors":
            limit = number(prompt("错误明细条数（0 显示全部）", "50"), 0, 10000)
            flags = ("--limit", limit) if limit else ("--all",)
        socks_call(api, node, command, days, *flags)

    run_choice(api, "SOCKS5 访问审计", [
        ("访问概览", partial(report, "access")), ("完整域名排行", partial(report, "access-domains")),
        ("错误码与明细", partial(report, "access-errors")),
    ])


def whitelist_report(api, p=None):
    report = api.run("python3", "-I", SOCKS_WHITELIST, "white-list", capture=True)
    VIEWS["whitelist_view"](report, str(p) if p is not None else None)


def whitelist_history(api, node=None):
    days = number(prompt("查询最近多少天", "90"), 1, 90)
    selected = (node["port"], node["instance"]) if node is not None else None
    runpy.run_path(str(SOURCE / "hy2-socks-history.py"))["menu"](api, days, confirm, VIEWS, selected)


def socks_whitelist(api, node):
    p = node["port"]

    def update():
        v4 = prompt("放行的 IPv4 地址（空格分隔）")
        v6 = prompt("放行的 IPv6 地址（空格分隔）")
        if not (v4 or v6):
            raise ValueError("至少输入一个放行地址。")
        if confirm(f"设置 SOCKS5 TCP 端口 {p} 的白名单，其他非回环来源将被拦截"):
            socks_policy(api, node, "python3", "-I", SOCKS_WHITELIST, "white-set",
                         env={"P": str(p), "IPS4": v4, "IPS6": v6, "PROTO": "tcp"})

    def remove():
        if confirm(f"解除 SOCKS5 TCP 端口 {p} 此实例的白名单"):
            socks_policy(api, node, "python3", "-I", SOCKS_WHITELIST, "white-del", env={"P": str(p)})

    run_choice(api, f"端口 {p} · SOCKS5 白名单", [
        ("查看白名单及开机恢复状态", partial(whitelist_report, api, p)),
        ("添加或替换此实例的 TCP 白名单", update), ("解除此实例的白名单", remove),
        ("从此实例的成功访问历史创建", partial(whitelist_history, api, node)),
    ])


def socks_actions(api, node):
    p = node["port"]
    execute = partial(socks_call, api, node)

    def change(label, command, *args):
        if confirm(f"{label} · SOCKS5 端口 {p}"):
            execute(command, *args)

    def renew_account():
        unit = choose("续期单位", [("分钟", 60), ("小时", 3600), ("天", 86400)])
        if unit:
            duration = number(prompt("增加有效期"), 1, 2147483647 // unit) * unit
            change("从原到期时间延长", "renew", duration, "--confirm")

    return [
        ("查看节点详情", partial(node_details, node)),
        ("查看连接链接", partial(execute, "link")),
        ("查看节点日志", lambda: api.run("journalctl", "--no-pager", "-n", "40", "-u", node["unit"])),
        ("配额详情", partial(execute, "quota")),
        ("查看来源 IP 占位", partial(execute, "ip-show")),
        ("设置总配额并清零本期用量", lambda: change("设定配额并清零", "pq-set", prompt("总配额 GiB"), "--confirm-reset")),
        ("取消配额", partial(change, "取消配额", "pq-del")),
        ("设置来源 IP 限制", lambda: change("设置 IP 限制", "ip-set", prompt("IP 数量上限"), prompt("占位秒数", "120"))),
        ("取消来源 IP 限制", partial(change, "取消 IP 限制", "ip-del")),
        ("调整本期剩余配额", lambda: change("调整本期余额", "pq-remaining", prompt("本期剩余 GiB"), "--confirm-reset")),
        ("仅清零本期已用流量", partial(change, "清零本期已用流量", "pq-clear", "--confirm-reset")),
        ("续期", renew_account),
        ("永久删除节点", lambda: delete_node(api, node) if confirm(f"永久删除端口 {p} 的节点") else None),
        ("每日流量查询", partial(node_traffic, api, "socks5-traffic", p)),
        ("访问审计", partial(socks_audit, api, node)),
        ("TCP 白名单", partial(socks_whitelist, api, node)),
    ]


def create_socks(api):
    seconds = number(prompt("有效期（小时）", "24"), 1, 596523) * 3600
    quota = prompt("流量配额 GiB（留空不限）")
    limit = number(prompt("来源 IP 数量上限", "0"), 0, 65535)
    sticky = number(prompt("IP 占位时间（秒）", "120"), 1, 2147483647)
    optional = []
    for option, label in (("--port", "固定本机端口"), ("--public-port", "公网映射端口")):
        value = prompt(f"{label}（留空用默认值）")
        if value:
            optional.extend((option, port(value)))
    identifier = prompt("账号 ID（留空自动分配）")
    if identifier:
        optional.extend(("--id", identifier))
    if quota:
        optional.extend(("--quota-gib", quota))
    api.run("socks5", "add", "--seconds", seconds, "--ip-limit", limit, "--sticky", sticky, *optional)


def create_menu(api):
    actions = []
    if api.MAIN.is_file():
        actions.append(("创建 HY2 节点或使用模板", partial(create, api)))
    if available(api, "socks5"):
        actions.append(("创建 SOCKS5 节点", partial(create_socks, api)))
    run_choice(api, "创建节点与模板", actions)


def select_port(api, handler):
    value = prompt("本机或公网端口，0 返回", "0")
    if value != "0":
        port(value)
        node = find(snapshot(api), value)
        if node is not None:
            handler(api, node)


def traffic(api):
    def by_node(inner_api, node):
        if node["kind"] == "socks5":
            node_traffic(inner_api, "socks5-traffic", node["port"])
        elif available(inner_api, "traffic"):
            node_traffic(inner_api, "hy2_traffic", "main" if node["tag"] == "hy2" else node["port"])
        else:
            print("未安装 HY2 每日流量组件。")

    actions = [("按端口查询每日流量", partial(select_port, api, by_node))]
    if api.MAIN.is_file() and available(api, "traffic"):
        actions.append(("HY2 今日流量", lambda: api.run("hy2_traffic")))
    if available(api, "socks5"):
        actions.append(("SOCKS5 今日流量", lambda: api.run("socks5-traffic")))
    run_choice(api, "今日及最近 30 天流量", actions)


def access_menu(api):
    def by_node(inner_api, node):
        if node["kind"] == "socks5":
            socks_whitelist(inner_api, node)
        elif available(inner_api, "guard"):
            protection(inner_api, node)
        else:
            print("未安装 HY2 访问限制组件。")

    actions = [("按端口管理访问限制", partial(select_port, api, by_node))]
    if available(api, "guard"):
        actions.append(("查看 HY2 UDP 黑白名单与封禁", partial(hy2_access_table, api)))
    if available(api, "socks5"):
        actions.extend([
            ("查看 SOCKS5 白名单", partial(whitelist_report, api)),
            ("从 SOCKS5 成功访问历史创建白名单", partial(whitelist_history, api)),
        ])
    run_choice(api, "黑白名单与端口封禁", actions)


def limit_menu(api):
    run_choice(api, "端口限速", [
        ("查看全部限速", partial(VIEWS["limit_view"], api)),
        ("核查全部限速的内核规则", partial(VIEWS["limit_view"], api, audit=True)),
        ("按端口管理", partial(select_port, api, port_limit)),
        ("全部端口限速历史", partial(limit_history, api)),
        ("为 WG-NAT 临时节点批量设置自动降档", partial(batch_limit, api)),
    ])


def core_tls(api):
    def certificate():
        path = fields(api.MAIN)["TLS_CERT"]
        api.run("openssl", "x509", "-in", path, "-noout", "-subject", "-issuer", "-dates")

    run_choice(api, "Hysteria 核心与 TLS", [
        ("查看核心版本", lambda: api.run("hysteria", "version")),
        ("查看 TLS 证书期限", certificate),
        ("明确更新核心", lambda: api.main(["core", prompt("目标核心版本", "latest")])
         if confirm("更新 Hysteria 核心并重启受管 Hysteria 服务") else None),
    ])


def menu(api):
    while True:
        actions = []
        hy2 = api.MAIN.is_file()
        socks = available(api, "socks5")
        if hy2 or socks:
            actions.extend([
                ("全部节点", partial(overview, api)),
                ("按端口管理节点", partial(select_port, api, node_menu)),
                ("创建节点与模板", partial(create_menu, api)),
                ("所有节点流量重置时间", partial(resets, api)),
                ("批量操作与待清理节点", partial(pending_nodes, api)),
            ])
        if hy2:
            actions.extend([
                ("导出有效 HY2 订阅", partial(subscriptions, api)),
                ("一键故障诊断", lambda: api.run("hy2_doctor.sh")),
                ("Hysteria 核心版本与 TLS", partial(core_tls, api)),
            ])
        if (hy2 and available(api, "traffic")) or socks:
            actions.append(("今日及最近 30 天流量", partial(traffic, api)))
        if available(api, "guard") or socks:
            actions.append(("黑白名单与端口封禁", partial(access_menu, api)))
        if available(api, "portbw"):
            actions.append(("端口限速", partial(limit_menu, api)))
        if available(api, "wg"):
            actions.append(("WG 出口管理", partial(wg_menu, api)))
        actions.extend([
            ("安装或补装组件", partial(setup, api)),
            ("状态与安装结果", api.status),
            ("安全更新", lambda: api.main(["update"])),
        ])
        if api.PENDING.exists():
            actions.append(("续办安装或更新", api.resume))
        try:
            action = choose("hy2jieshu 管理", actions, by_port=partial(manage_port, api) if hy2 or socks else None)
            if action is None:
                return
            action()
        except operation_errors(api) as error:
            print(f"未完成：{error}")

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
import secrets
import time
import unicodedata

ROOT = Path("/var/lib/hy2")
TEMP = ROOT / "temp"
FIREWALL = ROOT / "manual-guard/state.json"
TEMPLATES = Path("/var/lib/hy2jieshu/templates.json")
PORTBW = Path("/var/lib/portbw-tbf/policies.json")
MAIN_LINK = Path("/root/hy2_main_url.txt")
ACTIVE_SUBSCRIPTION = Path("/root/hy2_active_subscription_base64.txt")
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


def choose(title, entries):
    print(f"\n{title}")
    for index, (label, _) in enumerate(entries, 1):
        print(f"  {index}. {label}")
    print("  0. 返回")
    value = number(prompt("请选择", "0"), 0, len(entries))
    return entries[value - 1][1] if value else None


def run_choice(title, entries):
    action = choose(title, entries)
    if action:
        return action()


def fields(file):
    return dict(line.split("=", 1) for line in file.read_text(encoding="utf-8").splitlines() if "=" in line)


def available(api, component):
    return api.installed(component)


def width(text):
    return sum(2 if unicodedata.east_asian_width(character) in "WF" else 1 for character in text)


def table(headers, rows):
    data = [list(map(str, row)) for row in (headers, *rows)]
    widths = [max(map(width, column)) for column in zip(*data)]
    for row in data:
        print("  ".join(value + " " * (size - width(value)) for value, size in zip(row, widths)).rstrip())


def snapshot(api):
    guards = api.read(FIREWALL)
    policies = api.read(PORTBW).get("ports", {})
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
        policy = policies.get(port_text)
        nodes.append(dict(tag=tag, unit=unit, state=state, listening=listening, family=family, landing=landing,
                          port=p, quota=QUOTA_STATUS.get(quota, quota), total=total, used=used, left=left,
                          percent=percent, ttl=ttl, expires=expires, ip=ip, meta=meta, path=metadata,
                          bw=("自动" if policy.get("auto") else "静态") if policy else "—",
                          access="、".join(restrictions) or "—", wg=wg_health if landing == "nat" else "—"))
    return nodes


def overview(api):
    view, sort = "all", "port"
    nodes = snapshot(api)
    filters = {"A": "all", "L": "local", "W": "nat", "D": "stopped"}
    sorts = {"P": "port", "E": "expires", "U": "percent"}
    while True:
        selected = [n for n in nodes if view == "all" or n["landing"] == view
                    or (view == "stopped" and n["listening"] != "yes")]
        if sort == "percent":
            selected.sort(key=lambda n: float(n["percent"].rstrip("%")) if n["percent"] != "-" else -1,
                          reverse=True)
        else:
            selected.sort(key=lambda n: (n[sort], n["port"]))
        table(("端口", "节点", "状态", "剩余", "到期北京时间", "总额/已用/剩余", "比例", "配额", "IP 占位",
               "限速", "访问限制", "WG"), [
            (n["port"], "主节点" if n["tag"] == "hy2" else ("WG" if n["landing"] == "nat" else "普通")
             + f"/IPv{n['family']}", SERVICE_STATUS.get(n["state"], n["state"]), n["ttl"], n["expires"],
             "/".join((n["total"], n["used"], n["left"])), n["percent"], n["quota"], n["ip"],
             n["bw"], n["access"], n["wg"]) for n in selected])
        print("筛选 A 全部 · L 普通 · W WG · D 非监听 | 排序 P 端口 · E 到期 · U 用量 | R 刷新")
        command = prompt("输入端口管理，0 返回", "0").upper()
        if command == "0":
            return
        if command in filters:
            view = filters[command]
        elif command in sorts:
            sort = sorts[command]
        elif command == "R":
            nodes = snapshot(api)
        else:
            try:
                node_menu(api, find(nodes, command))
                nodes = snapshot(api)
            except (ValueError, api.Failure) as error:
                print(error)


def find(nodes, selected):
    selected = port(selected)
    match = next((node for node in nodes if node["port"] == selected), None)
    if match is None:
        raise ValueError(f"找不到 HY2 端口 {selected}。")
    return match


def subscriptions(api):
    links = []
    for node in snapshot(api):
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


def resets(api):
    now = int(time.time())
    rows = []
    for n in snapshot(api):
        quota = ROOT / "quota" / f"{n['port']}.env"
        if not quota.is_file():
            continue
        data = fields(quota)
        after = int(data.get("NEXT_RESET_EPOCH", "0"))
        period = int(data.get("RESET_INTERVAL_SECONDS", "0"))
        expires = int(n["meta"].get("EXPIRE_EPOCH", "0"))
        if after > 0 and period > 0 and (expires == 0 or after < expires):
            when = api.run("date", "-d", f"@{after}", "+%F %T", env={"TZ": "Asia/Shanghai"}, capture=True)
            delta = after - now
            remaining = f"{delta // 86400} 天 {delta % 86400 // 3600} 小时" if delta > 0 else "待重置"
            rows.append((n["port"], when, remaining, n["quota"]))
    table(("端口", "下次重置（北京时间）", "剩余", "配额状态"), rows)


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


def protection(api, p):
    actions = [
        ("屏蔽来源", lambda: api.run("hy2-guard", "ban", p, prompt("IP 或 CIDR"))),
        ("解除来源屏蔽", lambda: api.run("hy2-guard", "unban", p, prompt("IP 或 CIDR"))),
        ("设置 UDP 白名单", lambda: api.run("hy2-guard", "allow", p, *prompt("IP/CIDR（空格分隔）").split())),
        ("解除白名单", lambda: api.run("hy2-guard", "unallow", p)),
        ("暂停端口", lambda: api.run("hy2-guard", "pause", p)),
        ("恢复端口", lambda: api.run("hy2-guard", "resume", p)),
        ("设置来源 IP 限制", lambda: api.run("ip_set.sh", p, prompt("IP 数量上限"), prompt("占位秒数", "120"))),
        ("取消来源 IP 限制", lambda: api.run("ip_del.sh", p)),
    ]
    run_choice(f"端口 {p} · 访问限制", actions)


@contextmanager
def node_lock(name="temp"):
    fd = os.open(f"/run/hy2/{name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def renew(api, node):
    hours = number(prompt("增加有效期（小时）"), 1, 596523)
    if not confirm(f"续期端口 {node['port']}"):
        return
    with node_lock(), node_lock("quota"):
        meta = fields(node["path"])
        if (meta["CREATE_EPOCH"], meta["PASSWORD"]) != (node["meta"]["CREATE_EPOCH"], node["meta"]["PASSWORD"]):
            raise ValueError("节点身份已变化。")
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
        if not node["path"].is_file():
            raise ValueError("节点已不存在。")
        current = fields(node["path"])
        if any(current.get(key) != node["meta"].get(key) for key in ("TAG", "CREATE_EPOCH", "PORT", "MAIN_PORT", "PASSWORD")):
            raise ValueError("节点已变化，请返回总览刷新。")
        owner = current.get("PORTBW_OWNER")
        if remove:
            args = ("delete-owned", p, owner) if owner else ()
            if not args:
                raise ValueError("本节点没有登记的限速策略。")
            api.run("portbw", *args)
        else:
            if not owner:
                owner = secrets.token_hex(16)
                data = node["path"].read_bytes()
                api.atomic(node["path"], data.rstrip(b"\n") + f"\nPORTBW_OWNER={owner}\n".encode())
            api.run("portbw", *arguments, env={"JIESHU_RULE_OWNER": owner})
        api.run("logger", "-t", "hy2-portbw", f"port={p} action={arguments[:2] or ('delete',)}",
                check=False)


def port_limit(api, node):
    p = node["port"]
    run_choice(f"端口 {p} · 限速", [
        ("查看策略和内核状态", lambda: api.run("portbw", "show", p)),
        ("静态限速（Mbps）", lambda: node_policy(api, node, "set", p, prompt("上传 Mbps"), prompt("下载 Mbps"))),
        ("自动降档（Mbps）", lambda: node_policy(api, node, "auto", "set", p, *rates())),
        ("解除节点限速", lambda: node_policy(api, node, remove=True)),
        ("最近 24 小时历史", lambda: api.run("journalctl", "--no-pager", "--since=-24h",
                                    "-u", "portbw-tbf.service", "-t", "hy2-portbw",
                                    "--grep", f"^({p} |port={p} )", check=False)),
    ])


def batch_limit(api):
    selected = [n for n in snapshot(api) if n["landing"] == "nat" and n["listening"] == "yes"]
    if not selected:
        print("没有可设置限速的 WG-NAT 临时节点。")
        return
    options = rates()
    if confirm("为这些 WG-NAT 端口设置自动降档 " + "、".join(str(n["port"]) for n in selected)):
        for node in selected:
            try:
                node_policy(api, node, "auto", "set", node["port"], *options)
            except (ValueError, api.Failure) as error:
                print(f"{node['port']}：{error}")


def pending_nodes(api):
    nodes = [n for n in snapshot(api) if n["tag"] != "hy2" and n["listening"] != "yes"]
    table(("端口", "节点", "状态", "到期北京时间"),
          [(n["port"], n["tag"], SERVICE_STATUS.get(n["state"], n["state"]), n["expires"]) for n in nodes])
    if nodes:
        targets = prompt("输入要永久删除的端口（空格分隔，留空返回）")
        selected = [find(nodes, item) for item in dict.fromkeys(targets.split())]
        if selected and confirm("删除选中的节点及其保护规则"):
            for node in selected:
                api.run("hy2_cleanup_one.sh", node["tag"], env={"FORCE": "1"})


def node_menu(api, node):
    p = node["port"]
    tag = node["tag"]
    table(("端口", "节点", "配额状态", "来源 IP", "访问限制", "到期北京时间"),
          [(p, tag, node["quota"], node["ip"], node["access"], node["expires"])])
    actions = [
        ("查看节点日志", lambda: api.run("journalctl", "--no-pager", "-n", "40", "-u", node["unit"])),
        ("配额详情", lambda: api.run("pq_audit.sh", p)),
        ("查看来源 IP 占位", lambda: api.run("hy2_audit.sh", "--occupancy", p)),
        ("重设总配额并清零本期用量", lambda: api.run("pq_add.sh", p, prompt("总配额 GiB"))
         if confirm(f"清零端口 {p} 的本期累计用量") else None),
    ]
    if tag != "hy2":
        actions.append(("调整本期剩余配额", lambda: api.run("pq_keepcycle.sh", p,
                        prompt("本期剩余 GiB"), "--remaining")
                        if confirm(f"调整端口 {p} 的本期余额") else None))
        actions.append(("续期", partial(renew, api, node)))
        actions.append(("永久删除节点", lambda: api.run("hy2_cleanup_one.sh", tag, env={"FORCE": "1"})
                        if confirm(f"永久删除端口 {p}") else None))
    if available(api, "traffic"):
        actions.append(("查看最近 30 天流量", lambda: api.run("hy2_traffic", p)))
    if available(api, "guard"):
        actions.append(("访问限制与端口封禁", partial(protection, api, p)))
    if available(api, "portbw"):
        actions.append(("端口限速", partial(port_limit, api, node)))
    run_choice("节点管理", actions)


def setup(api):
    options = [name for name in api.COMPONENTS if not available(api, name)]
    if not options:
        print("可选组件均已安装。")
        return
    print("可选组件 " + "  ".join(f"{i}. {api.COMPONENTS[name][0]}" for i, name in enumerate(options, 1)))
    text = prompt("选择组件编号（空格分隔，留空返回）")
    if text:
        choices = sorted({number(value, 1, len(options)) for value in text.split()})
        api.start([options[n - 1] for n in choices], argparse.Namespace(
            domain=None, core_version=None, tls=None, email=None, cert=None, key=None, wg_port=None))


def wg_menu(api):
    def pair():
        name = prompt("NAT Peer 名称（须唯一）")
        mode = prompt("1. NAT 发起  2. VPS 发起", "1")
        if mode not in ("1", "2"):
            raise ValueError("请选择连接模式。")
        flag, label = ("--endpoint", "VPS 公网 IPv4 或域名") if mode == "1" else (
            "--nat-endpoint", "NAT 外部地址:端口（留空自动识别）")
        endpoint = prompt(label)
        api.run("hy2-wg", "pair", name, *([flag, endpoint] if endpoint else []))

    def replace():
        state = json.loads(api.run("jieshu-wg", "status", "wg-nat", "--json", capture=True))
        current = next((peer for peer in state["peers"] if peer["name"] == "gateway"), None)
        if current is None:
            raise ValueError("请先登记 WireGuard 网关。")
        key = prompt("新网关公钥", current["key"])
        previous = f"{current['host']}:{current['port']}" if current["host"] else "-"
        endpoint = prompt("新 NAT 地址:端口（被动模式填 -）", previous)
        if confirm("修改网关后将重新核对 WireGuard 握手与出口"):
            api.run("hy2-wg", "replace", current["key"], key, state["address"], endpoint)

    run_choice("WireGuard 出口管理", [
        ("查看状态", lambda: api.run("hy2-wg", "status")),
        ("双端登记", pair),
        ("协调 Peer 与接口", lambda: api.run("hy2-wg", "reconcile")),
        ("出口与握手检查", lambda: api.run("hy2-wg", "health")),
        ("在线修改网关", replace),
        ("删除网关", lambda: api.run("hy2-wg", "delete", prompt("确认删除的网关公钥"))
         if confirm("删除网关会中断此 VPS 的 WG 出口") else None),
    ])


def traffic(api):
    selected = prompt("端口（留空查看所有节点今日流量）")
    api.run("hy2_traffic", *([port(selected)] if selected else []))


def socks5(api):
    def add():
        seconds = number(prompt("有效期（小时）", "24"), 1, 596523) * 3600
        quota = prompt("流量配额 GiB（可留空）")
        limit = number(prompt("来源 IP 数量上限", "0"), 0, 65535)
        api.run("socks5", "add", "--seconds", seconds, "--ip-limit", limit,
                *(["--quota-gib", quota] if quota else []))

    run_choice("SOCKS5 管理", [
        ("账号列表与配额", lambda: api.run("socks5", "list")),
        ("创建账号", add),
        ("查询来源 IP 占位", lambda: api.run("socks5", "ip-show", port(prompt("监听端口")))),
        ("续期", lambda: api.run("socks5", "renew", port(prompt("监听端口")),
                                number(prompt("增加有效秒数"), 1, 2147483647), "--confirm")),
        ("流量与访问审计", lambda: api.run("socks5", "access", port(prompt("监听端口")), "7")),
    ])


def core_tls(api):
    def certificate():
        path = fields(api.MAIN)["TLS_CERT"]
        api.run("openssl", "x509", "-in", path, "-noout", "-subject", "-issuer", "-dates")

    run_choice("Hysteria 核心与 TLS", [
        ("查看核心版本", lambda: api.run("hysteria", "version")),
        ("查看 TLS 证书期限", certificate),
        ("明确更新核心", lambda: api.main(["core", prompt("目标核心版本", "latest")])
         if confirm("更新 Hysteria 核心并重启受管 Hysteria 服务") else None),
    ])

def menu(api):
    while True:
        actions = []
        if api.MAIN.is_file():
            actions.extend([
                ("全部节点", partial(overview, api)),
                ("按端口管理节点", lambda: node_menu(api, find(snapshot(api), prompt("HY2 端口")))),
                ("创建节点与模板", partial(create, api)),
                ("所有节点流量重置时间", partial(resets, api)),
                ("导出有效 HY2 订阅", partial(subscriptions, api)),
                ("一键故障诊断", lambda: api.run("hy2_doctor.sh")),
                ("批量操作与待清理节点", partial(pending_nodes, api)),
                ("Hysteria 核心版本与 TLS", partial(core_tls, api)),
            ])
        if available(api, "traffic"):
            actions.append(("今日及最近 30 天流量", partial(traffic, api)))
        if available(api, "guard"):
            actions.append(("黑白名单与端口封禁", lambda: run_choice("访问限制", [
                ("查看全部规则", lambda: api.run("hy2-guard", "status")),
                ("按端口管理规则", lambda: protection(api, port(prompt("HY2 端口")))),
            ])))
        if available(api, "portbw"):
            actions.append(("端口限速", lambda: run_choice("端口限速", [
                ("报告与内核核验", lambda: api.run("portbw", "audit")),
                ("按端口管理", lambda: port_limit(api, find(snapshot(api), prompt("HY2 端口")))),
                ("为 WG-NAT 临时节点批量设置自动降档", partial(batch_limit, api)),
            ])))
        if available(api, "wg"):
            actions.append(("WG 出口管理", partial(wg_menu, api)))
        if available(api, "socks5"):
            actions.append(("SOCKS5 账号管理", partial(socks5, api)))
        actions.extend([
            ("安装或补装组件", partial(setup, api)),
            ("状态与安装结果", api.status),
            ("安全更新", lambda: api.main(["update"])),
        ])
        if api.PENDING.exists():
            actions.append(("续办安装或更新", api.resume))
        try:
            action = choose("hy2jieshu 管理", actions)
            if action is None:
                return
            action()
        except (ValueError, api.Failure, OSError) as error:
            print(error)

"""Chinese views from jieshu df291e0794354e0759e1fbc9257bf419ca43d1eb, with HY2 data adapters."""
import datetime as dt
from types import SimpleNamespace
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import time
import unicodedata

BJ = dt.timezone(dt.timedelta(hours=8))
DATA = runpy.run_path(str(Path(__file__).with_name("hy2-menu-data.py")))
SOCKS_CORE = Path("/usr/local/lib/socks5-manager/socks5.py")
D30 = 30 * 86400
PHASES = {"monitor": "监测", "hold": "降速保护", "cooldown": "冷却", "static": "静态"}
WG_REPAIR = {"apply_failed": "配置应用失败", "endpoint_unresolved": "目标解析失败",
             "awaiting_handshake": "等待对端回应", "waiting_for_peer": "等待对端连接"}
STATUS_COLORS = {
    "运行中": 32, "正常": 32, "配置异常": 31, "服务或监听异常": 31, "异常": 31,
    "已到期": 31, "已封禁": 31, "待恢复": 33, "用尽": 31, "清理中": 33,
    "无法确认": 33, "白名单未加载": 33, "封禁未加载": 33, "防护异常": 31, "到点待执行": 33, "等待重置": 32,
    "近期已握手": 32, "握手已久": 33, "尚未握手": 33, "接口未运行": 31, "尚未加载": 33,
    "未收到响应": 33, "探测成功": 32,
}


def timestamp(value):
    return dt.datetime.fromtimestamp(value, BJ).strftime("%Y-%m-%d %H:%M:%S") if value else "—"


def countdown(value):
    if value is None:
        return "—"
    value = max(0, value)
    d, left = divmod(value, 86400)
    h, left = divmod(left, 3600)
    m, seconds = divmod(left, 60)
    return f"{d}天{h}时" if d else f"{h}时{m}分" if h else f"{m}分{seconds}秒"


def amount(value):
    if value is None:
        return "未知"
    for exponent, unit in reversed(list(enumerate(("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"), start=1))):
        scale = 1024 ** exponent
        if value >= scale:
            return f"{value/scale:.2f} {unit}"
    return f"{value:,} B"


def output(api, *command):
    try:
        return api.run(*command, capture=True)
    except (api.Failure, OSError, subprocess.SubprocessError):
        return None


def table_rows(items, table):
    return [item for item in items if any(
        isinstance(rec, dict) and rec.get("family") == "inet"
        and (rec.get("table") == table or (kind == "table" and rec.get("name") == table))
        for kind, rec in item.items())]


integer = DATA["integer"]


def reset_records(api):
    for node in DATA["hy2_records"](api):
        expected = node["meta"].get("PQ_LIMIT_BYTES", "")
        path = DATA["HY2"] / "quota" / f"{node['port']}.env"
        quota = DATA["fields"](path)
        total = integer(quota.get("ORIGINAL_LIMIT_BYTES"))
        pending = (not node["instance"] or quota.get("REBUILD_PENDING") == "1" or
                   bool((expected or path.exists()) and not total))
        expires = None if node["main"] else integer(node["meta"].get("EXPIRE_EPOCH"))
        yield dict(port=node["port"], label=node["label"], quota=total, pending=pending,
                   created=integer(node["meta"].get("CREATE_EPOCH")),
                   expires=expires, quota_created=integer(quota.get("CREATED_EPOCH")),
                   deleting=False,
                   interval=integer(quota.get("RESET_INTERVAL_SECONDS", "0" if not quota else "")),
                   reset=integer(quota.get("NEXT_RESET_EPOCH", "0" if not quota else "")))
    for node in DATA["socks_records"](api):
        configured = node.get("quota")
        quota = configured if isinstance(configured, dict) else {}
        reset = quota.get("reset_at") or 0
        yield dict(port=str(node["port"]), label="SOCKS5", quota=integer(quota.get("original")),
                   pending=bool(node.get("pending") or (configured is not None and not integer(quota.get("original")))),
                   created=integer(node.get("created")), expires=integer(node.get("expires")),
                   deleting=node.get("phase") == "deleting",
                   interval=D30 if reset else 0, reset=integer(reset))


def abnormal(node):
    return (node["status"] != "运行中" or node["wg"] not in ("正常", None) or node["pending"]
            or node.get("guard") in ("防护异常", "无法确认")
            or node["limit"] == "无法确认" or "异常" in node["limit"]
            or "未加载" in node["firewall"] or node["firewall"] == "无法确认")


def limit_policies(api, labels=None):
    if not api.installed("portbw"):
        return {}
    raw = output(api, "portbw", "report", "--json")
    try:
        entries = json.loads(raw)
        ports = {}
        helper = ownership()
        for entry in entries:
            if labels is not None:
                labels[str(entry["port"])] = helper["describe"](entry["port"], helper["policy_owner"](entry.get("policy")))
            directions = entry["directions"]
            if set(directions) != {"up", "down"} or any(
                    type(row["target"]) not in (int, float) or not isinstance(row["phase"], str)
                    or type(row["healthy"]) is not bool for row in directions.values()):
                raise ValueError
            ports[str(entry["port"])] = directions
        return ports
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def hy2_restrictions(port, protection, marks, known):
    if protection is None or not known:
        return ["无法确认"]
    restriction = []
    for kind, label in (("pause", "已封禁"), ("ban", "黑名单"), ("allow", "白名单")):
        prefix = f"hy2-guard-{kind}:{port}"
        live = any(mark == prefix or mark.startswith(prefix + ":") for mark in marks)
        saved = port in protection["paused" if kind == "pause" else "bans" if kind == "ban" else "allowed"]
        if saved or live:
            restriction.append(label if live else ("封禁" if kind == "pause" else label) + "未加载")
    return restriction


def snapshot(api, *, check_wg=True):
    now = int(time.time())
    # The native SOCKS5 validator expects symbolic protocol names in nft JSON.
    raw = output(api, "nft", "-j", "-a", "list", "ruleset")
    try:
        rules = json.loads(raw)["nftables"] if raw else None
    except (ValueError, KeyError, TypeError):
        rules = None
    units = output(api, "systemctl", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager")
    unit_status = {cols[0]: cols[2] for row in (units or "").splitlines()
                   if len(cols := row.split()) >= 3}
    ss = output(api, "ss", "-Hltn")
    listeners = {value.rsplit(":", 1)[-1] for row in (ss or "").splitlines()
                 if len(cols := row.split()) >= 4 for value in [cols[3]]}
    table_names = {r["table"]["name"] for r in rules or () if "table" in r}
    by_set = {(x["set"]["table"], x["set"]["name"]): x["set"] for x in rules or () if "set" in x}
    bans = {match[1] for row in rules or () if (match := re.match(
        r"jshcidr:([0-9]+):", row.get("rule", {}).get("comment") or ""))}
    for item in by_set.get(("jsh_ipban", "banned"), {}).get("elem", ()):
        if isinstance(item, dict):
            data = item.get("elem", item)
            data = data.get("val", data) if isinstance(data, dict) else {}
            fields = data.get("concat", ()) if isinstance(data, dict) else ()
            if fields:
                bans.add(str(fields[-1]))
    helper = ownership()
    book = inventory(helper)
    badges = {"节点专属": "[专]", "独立端口": "[独]", "旧版独立": "[旧]", "混合归属": "[混]"}
    labels = {}
    policies = limit_policies(api, labels)
    nodes = DATA["hy2_snapshot"](api, now, check_wg)
    protection = DATA["guard_state"](api)
    raw_marks = DATA["guard_marks"](rules)
    marks = {x.split(" ", 1)[0] for x in raw_marks}
    if SOCKS_CORE.is_file() and api.installed("socks5"):
        socks = runpy.run_path(str(SOCKS_CORE))
        snaps = {name: table_rows(rules or (), name) for name in ("s5m_ip", "s5m_quota")}
        for n in DATA["socks_records"](api):
            q = n.get("quota")
            quota_invalid = q is not None and (not isinstance(q, dict) or
                                               type(q.get("original")) is not int or q["original"] <= 0)
            used = left = None
            guard = "无法确认"
            if rules is not None:
                guard = "正常" if socks["ready"](n, snaps) else "防护异常"
                if q and not quota_invalid:
                    try:
                        used = min(q["original"], q["saved"] + socks["live_bytes"](n, snaps))
                        left = q["original"] - used
                    except (socks["Fail"], KeyError, TypeError, ValueError):
                        guard = "防护异常"
            nodes.append(dict(kind="socks5", label="SOCKS5", port=str(n["port"]), id=n["id"], main=False,
                              instance=n.get("instance"),
                              public=str(n["public_port"]), unit=socks["service"](n), expires=n["expires"],
                              quota=q["original"] if q and not quota_invalid else None, used=used, left=left,
                              quota_state=("配置异常" if quota_invalid else "待恢复" if n["pending"] else
                                           "无法确认" if rules is None else None),
                              slots=socks["occupied_ip_slots"](n, snaps["s5m_ip"]), iplimit=n["ip_limit"],
                              ip_known=rules is not None,
                              sticky=n["sticky"], domain=n.get("host"), guard=guard,
                              pending=n["pending"] or n.get("pending_ip", False),
                              deleting=n["phase"] == "deleting", wg=None, grace=0))
    for n in nodes:
        p = n["port"]
        restriction = []
        if f"pause_vless_{p}" in table_names:
            restriction.append("已封禁")
        elif (Path("/var/lib/jieshu/node-pauses") / p).is_file():
            restriction.append("封禁未加载")
        if p in bans:
            restriction.append("黑名单")
        if f"s5wl_{p}" in table_names:
            restriction.append("白名单")
        elif (Path("/etc/jsh-whitelist") / f"{p}.nft").is_file():
            restriction.append("白名单未加载")
        status = "清理中" if n["deleting"] else "已到期" if n["expires"] and n["expires"] <= now else (
            "无法确认" if ss is None or units is None else "运行中" if unit_status.get(n["unit"]) == "active"
            and p in listeners else "服务或监听异常")
        if book and (p in book.bans or p in book.bad) and p not in bans:
            restriction.append("黑名单未加载")
        mapping = {"封禁":"pause", "黑名单":"black", "白名单":"white"}
        restriction = [text + badges.get(rule_label(helper, book, p, family), "[!]")
                       for text in restriction for label, family in mapping.items() if label in text]
        if p in labels:
            n["limit_badge"] = badges.get(labels[p], "[!]")
        if n["kind"] == "hy2":
            for text in hy2_restrictions(p, protection, marks, rules is not None):
                kind = "pause" if "封禁" in text else "ban" if "黑名单" in text else "allow"
                label = guard_badge(protection, raw_marks, p, kind) if text != "无法确认" else text
                restriction.append(text + badges.get(label, "[!]"))
            status = n["status"]
        flags = policies.get(p, {}) if policies is not None else None
        n.update(firewall="、".join(dict.fromkeys(restriction)) or ("无法确认" if rules is None else "无"),
                 limit=("无法确认" if flags is None else " / ".join(
                     f"{'上传' if d=='up' else '下载'}{float(row['target'])/1000000:g}Mbps"
                     f" {PHASES.get(row['phase'], row['phase'])}{'' if row.get('healthy') else '异常'}"
                     for d,row in flags.items())) or "未限速",
                 status=status, ttl=None if n["expires"] is None else n["expires"]-now)
    return now, nodes


def char_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def display_width(value):
    return sum(map(char_width, value))


def terminal_width():
    return shutil.get_terminal_size(fallback=(120, 24)).columns


def wrap_line(value, width):
    lines = []
    while display_width(value) > width:
        used = 0
        for cut, char in enumerate(value):
            used += char_width(char)
            if used > width:
                break
        space = value.rfind(" ", 0, cut + 1)
        # Keep space-separated values together when a whole value fits a line.
        if space > 0:
            cut = space
        lines.append(value[:cut].rstrip())
        value = value[cut:].lstrip()
    lines.append(value)
    return lines


def table_widths(cells):
    return [max(2, max(display_width(line) for cell in column for line in cell)) for column in zip(*cells)]


def render_table(headers, rows, *, right=()):
    if not rows:
        return
    cells = [[value.split("\n") for value in row] for row in (headers, *rows)]
    widths = table_widths(cells)
    available = max(terminal_width() - len(headers) - 1, len(headers) * 2)
    preferred_minimum = min(8, available // len(headers))
    minimums = [min(w, preferred_minimum) for w in widths]
    if sum(widths) > available:
        # Keep one frame and preserve every column. Wrap only the cells that
        # need it, prioritizing room for columns that fit on one short line.
        excess = sum(widths) - available
        slack = [w - minimum for w, minimum in zip(widths, minimums)]
        remaining_room = sum(slack)
        for i, room in enumerate(slack):
            if not excess:
                break
            shrink = (excess * room + remaining_room - 1) // remaining_room
            widths[i] -= shrink
            excess -= shrink
            remaining_room -= room

    colored = sys.stdout.isatty() and os.environ.get("TERM") not in (None, "", "dumb") and "NO_COLOR" not in os.environ

    def pad(value, i, *, header=False):
        spaces = " " * (widths[i] - display_width(value))
        color = STATUS_COLORS.get(value) if colored and not header else None
        body = f"\x1b[{color}m{value}\x1b[0m" if color else value
        return spaces + body if i in right and not header else body + spaces

    bars = ["━" * width for width in widths]
    divide = "┣" + "╋".join(bars) + "┫"
    print("┏" + "┳".join(bars) + "┓")
    for row_number, row in enumerate(cells):
        if row_number:
            print(divide)
        wrapped = [[part for line in cell for part in wrap_line(line, width)]
                   for cell, width in zip(row, widths)]
        for line in range(max(map(len, wrapped))):
            print("┃" + "│".join(pad(cell[line] if line < len(cell) else "", i, header=row_number == 0)
                                 for i, cell in enumerate(wrapped)) + "┃")
    print("┗" + "┻".join(bars) + "┛")


def rate_cell(value):
    value = value.replace("上传", "上").replace("下载", "下").replace("Mbps", "")
    return value.replace("降速保护", "保护").replace(" / ", "\n")


def render_wg(snapshot, peers, *, numbered=False):
    if not peers:
        print("当前没有已登记的 Peer。")
        return
    exit_side = snapshot["role"] == "exit"
    address_label = "隧道 IP" if exit_side else "允许网段"
    server_label = "接入服务器" if exit_side else "出口"
    rows = []
    for peer in peers:
        if not snapshot["live"]:
            status = "接口未运行"
        elif not peer["loaded"]:
            status = "尚未加载"
        elif peer["fresh"]:
            status = "近期已握手"
        elif peer["age"] is not None:
            status = "握手已久"
        else:
            status = "尚未握手" if not peer["handshake"] else "握手时间异常"
        if snapshot["live"] and not peer["fresh"] and peer["repair"] in WG_REPAIR:
            status += "\n" + WG_REPAIR[peer["repair"]]
        target = f"{peer['host']}:{peer['port']}" if peer["host"] else "由对端发起"
        actual = "—" if peer["actual"] == "(none)" else peer["actual"]
        name = peer["name"] if exit_side else "NAT 网关"
        last = timestamp(peer["handshake"]).replace(" ", "\n")
        rows.append((name, peer["allowed"], target, actual, status, last, countdown(peer["age"])))
    headers = (server_label, address_label, "目标 Endpoint", "实际 Endpoint", "连接状态",
               "最近握手\n北京时间", "距上次握手")
    if terminal_width() < 105:
        headers = (f"{server_label}\n{address_label}", "Endpoint\n目标 / 实际",
                   "连接状态", "最近握手\n北京时间\n距上次握手")
        rows = [(f"{name}\n{address}", f"{target}\n{actual}", status, f"{last}\n{age}前" if age != "—" else last)
                for name, address, target, actual, status, last, age in rows]
    if numbered:
        headers = ("序号", *headers)
        rows = [(str(number), *row) for number, row in enumerate(rows, 1)]
    render_table(headers, rows, right=(0,) if numbered else ())


FIREWALL_PROTOCOLS = ("TCP", "UDP")


def protocol_groups(entries, *, merge=True):
    if merge and "TCP" in entries and "UDP" in entries and entries["TCP"] == entries["UDP"]:
        yield "TCP+UDP", entries["TCP"]
        if "—" in entries:
            yield "—", entries["—"]
        return
    for protocol in (*FIREWALL_PROTOCOLS, "—"):
        if protocol in entries:
            yield protocol, entries[protocol]


def ownership():
    helper = runpy.run_path(str(Path(__file__).with_name("jieshu-portstate.py")))
    shared = helper["describe"]
    def describe(port, owner):
        if owner in ("-", "legacy") or not helper["valid_id"](owner):
            return shared(port, owner)
        try:
            records = native_records(port)
            if not records:
                return shared(port, owner)
            if len(records) != 1:
                return "归属异常"
            node, = records
            token = node["meta"].get("PORTBW_OWNER")
            if "PORTBW_OWNER" in node["meta"] and not helper["valid_id"](token):
                return "归属异常"
            return native_label(node, owner, token)
        except (OSError, ValueError, KeyError):
            return "无法确认"
    helper["describe"] = describe
    return helper


def native_records(port):
    return [n for n in DATA["hy2_records"](SimpleNamespace(MAIN=DATA["HY2"] / "main/main.env"))
            if n["port"] == str(port)]


def native_label(node, owner, token):
    if owner == "-":
        return "独立端口"
    if not node or owner != token:
        return "已失配"
    meta = node["meta"]
    if not node["instance"]:
        return "归属异常"
    if not node["main"] and (meta.get("DELETE_PENDING") == "1" or
            (DATA["integer"](meta.get("EXPIRE_EPOCH")) or 0) <= time.time()):
        return "待清理"
    return "节点专属"


def guard_label(data, raw, p, kind, address=None):
    if data is None or raw is None:
        return "无法确认"
    key = f"{kind}:{p}"
    if address:
        key += ":" + address
    try:
        owners = data.get("owners", {})
        if not isinstance(owners, dict):
            return "归属异常"
        owner = owners.get(key, "-")
        if key in owners and (not isinstance(owner, str) or not re.fullmatch("[a-f0-9]{32}", owner)):
            return "归属异常"
        note = "" if owner == "-" else f" jieshu-node:{owner}"
        expected = {"hy2-guard-" + key + suffix + note for suffix in ((":4", ":6") if kind == "allow" else ("",))}
        live = {m for m in raw if m.split(" ", 1)[0] in {e.split(" ", 1)[0] for e in expected}}
        saved = (p in data["paused"] if kind == "pause" else p in data["allowed"] if kind == "allow"
                 else address in data["bans"].get(p, []))
        if not saved or live != expected:
            return "归属异常"
        if owner == "-":
            return "独立端口"
        matches = native_records(p)
        if len(matches) > 1:
            return "归属异常"
        node = matches[0] if matches else None
        return native_label(node, owner, node and node["instance"])
    except (ValueError, OSError, TypeError, AttributeError):
        return "无法确认"


def guard_badge(data, raw, p, kind):
    if kind != "ban":
        return guard_label(data, raw, p, kind)
    prefix = "hy2-guard-ban:" + p + ":"
    addresses = set(data["bans"].get(p, [])) | {m.split(" ")[0][len(prefix):] for m in raw if m.startswith(prefix)}
    labels = {guard_label(data, raw, p, kind, a) for a in addresses}
    for issue in ("归属异常", "无法确认", "已失配", "待清理"):
        if issue in labels:
            return issue
    return "混合归属" if len(labels) > 1 else next(iter(labels), "无法确认")


def inventory(helper):
    try:
        return helper["Inventory"]()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        return None


def rule_label(helper, book, p, family, address=None):
    if book is None:
        return "无法确认"
    try:
        rows, _ = book.inspect(p, family)
        if address:
            return helper["describe"](p, rows.get(address, "!"))
        labels = {helper["describe"](p, owner) for owner in rows.values()}
        for issue in ("归属异常", "无法确认", "已失配", "待清理"):
            if issue in labels:
                return issue
        return "混合归属" if len(labels) > 1 else next(iter(labels), "无法确认")
    except (OSError, ValueError, KeyError):
        return "无法确认"


def summarize(labels):
    problems = sorted({p + " " + label for p, label in labels if label in
                       ("已失配", "待清理", "归属异常", "无法确认")})
    if problems:
        print("需核查（含运行与持久化归属冲突）：" + "、".join(problems))


def render_firewall(headers, rows, port):
    visible = sorted((row for row in rows if port is None or row[0] == port),
                     key=lambda row: int(row[0]))
    helper = ownership()
    book = inventory(helper)
    family = "black" if "来源地址" in headers else "pause" if "封禁" in headers else "white"
    if family == "black" and book:
        try:
            book.check_black_write()
        except RuntimeError as error:
            print(f"需核查：{error}")
        for p in book.bad:
            if p.isdigit() and (not port or p == port):
                visible.append((p, "—", "异常条目", "—", "规则异常", "无法确认"))
        if "*" in book.bad:
            print("黑名单存在无法确认端口的异常规则")
    if visible:
        labeled = [r if len(r) == len(headers)+1 else (*r, rule_label(helper, book, r[0], family, r[2] if family == "black" else None))
                   for r in visible]
        render_table((*headers, "归属"), labeled, right=(0,))
        summarize((r[0], r[-1]) for r in labeled)
    else:
        print(f"端口 {port} 无此类访问限制。" if port else "当前无此类访问限制。")


def saved_firewall_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def saved_whitelist(text, port):
    # The writer stores one rule per protocol and address family.
    rules = re.findall(
        rf'(?m)^add rule inet s5wl_{port} input meta nfproto ipv([46]) '
        rf'iifname != "lo" (tcp|udp) dport {port} (?:(?:ip|ip6) saddr != \{{ ([^}}]+) \}} )?drop(?: |$)',
        text,
    )
    return {(protocol.upper(), version): normalize_allowlist(addresses.split(", ")) if addresses else "禁止"
            for version, protocol, addresses in rules}


def normalize_allowlist(addresses):
    return "、".join(sorted(set(addresses)))


def whitelist_view(report, port=None, *, directory=Path("/etc/jsh-whitelist"), extra=()):
    rows = list(extra)
    headers = ("端口", "状态", "开机恢复", "协议", "允许的 IPv4", "允许的 IPv6")
    blocks = re.split(r"(?m)^【端口 (\d+)】", report)[1:]
    for number, block in zip(blocks[::2], blocks[1::2]):
        info = re.match(r" ([^\n|]+) \| 开机恢复：([^\n]+)", block)
        if info is None:
            rows.append((number, "无法确认", "—", "—", "—", "—"))
            continue
        state, boot = info.groups()
        live = {(proto, version): value for proto, version, value in
                re.findall(r"(?m)^(TCP|UDP) IPv([46])：([^\n]*)", block)}
        saved = saved_whitelist(saved_firewall_text(directory / f"{number}.nft"), number)
        entries = {}
        for protocol in FIREWALL_PROTOCOLS:
            keys = [(protocol, version) for version in ("4", "6")]
            current = [live.get(key) for key in keys]
            restored = [saved.get(key) for key in keys]
            if not any(current + restored):
                continue
            status = state if any(current) else "未生效"
            recovery = boot if any(restored) else "未启用"
            if recovery == "已启用" and None in restored:
                recovery += "\n配置不完整"
            values = []
            for active, configured in zip(current, restored):
                active = normalize_allowlist((active or configured or "—").split("、"))
                if configured and configured != active:
                    active += f"\n恢复：{configured}"
                values.append(active)
            entries[protocol] = (status, recovery, *values, restored)
        if not entries:
            entries["—"] = (state, boot, "—", "—", None)
        for protocol, (status, recovery, ipv4, ipv6, _) in protocol_groups(entries, merge=state != "规则异常"):
            rows.append((number, status, recovery, protocol, ipv4, ipv6))
    render_firewall(headers, rows, port)
    return [row[0] for row in rows]


def firewall_nft(api, *target, optional=False):
    result = api.run("nft", "-n", "list", *target, capture=True, check=False, env={"LC_ALL": "C"})
    if result.returncode:
        if optional and result.stderr.startswith("Error: No such file or directory"):
            return ""
        raise api.Failure(result.stderr.strip() or "无法读取防火墙规则。")
    return result.stdout


def pause_view(api, port=None, *, directory=Path("/var/lib/jieshu/node-pauses"), extra=()):
    rows = list(extra)
    tables = firewall_nft(api, "tables")
    live = set(re.findall(r"(?m)^table inet pause_vless_([0-9]{1,5})$", tables))
    saved = {path.name for path in directory.glob("*") if re.fullmatch(r"[0-9]{1,5}", path.name)}
    for number in live | saved:
        if port is not None and number != port:
            continue
        chain = firewall_nft(api, "chain", "inet", f"pause_vless_{number}", "input", optional=True) if number in live else ""
        owner = saved_firewall_text(directory / number).strip()
        configured = re.fullmatch(r"[a-f0-9]{32}", owner) is not None
        entries = {}
        for protocol, verdict in (("TCP", "reject with tcp reset"), ("UDP", "drop")):
            rules = re.findall(rf"(?m)^.*\b{protocol.lower()} dport {number}\s+.*$", chain)
            if not rules and not configured:
                continue
            standard = re.fullmatch(rf'iifname != "lo" {protocol.lower()} dport {number} {verdict}'
                                    r'(?: comment "jieshu-node:([a-f0-9]{32})")?',
                                    rules[0].strip()) if len(rules) == 1 else None
            boot = "已登记" if configured else "未登记"
            if configured and rules and (not standard or standard[1] != owner):
                boot = "配置不一致"
            status = "已封禁" if standard else "规则异常" if rules else "未生效"
            entries[protocol] = (status, boot)
        state = "完整封禁" if sum(status == "已封禁" for status, _ in entries.values()) == 2 else "规则不完整"
        for protocol, (status, boot) in protocol_groups(entries or {"—": ("未封禁", "未登记")},
                                                        merge=state == "完整封禁" or not chain):
            rows.append((number, protocol, status, boot, state))
    render_firewall(("端口", "协议", "封禁", "开机恢复", "状态"), rows, port)


def blacklist_entries(text, *, legacy):
    protocols = {"6": "TCP", "17": "UDP", "tcp": "TCP", "udp": "UDP"}
    if legacy:
        elements = re.search(r"elements\s*=\s*\{([^}]*)\}", text)
        if elements is None:
            return set()
        rule = re.search(r"meta l4proto (\{[^}]+\}|\w+) ip saddr \. th dport @banned drop", text)
        enabled = set(protocols[p] for p in re.findall(r"\w+", rule[1]) if p in protocols) if rule else {"—"}
        return {(p, protocol, address) for address, p in re.findall(r"([\d.]+) \. (\d+)", elements[1])
                for protocol in enabled}

    entries = set()
    for line in text.splitlines():
        tag = re.search(r' comment "jshcidr:(\d+):([\d./]+)(?: jieshu-node:[a-f0-9]{32})?"$', line)
        if tag is None:
            continue
        number, address = tag.groups()
        try:
            source = ipaddress.IPv4Network(address)
        except ValueError:
            entries.add((number, "—", address))
            continue
        address = str(source.network_address) if source.prefixlen == 32 else str(source)
        rule = re.fullmatch(rf'ip saddr {re.escape(address)}(?:/32)? '
                            rf'(?:(tcp|udp) dport {number}|meta l4proto (\{{[^}}]+\}}|\w+) th dport {number})'
                            r' (?:counter(?: packets \d+ bytes \d+)? )?drop', line[:tag.start()].strip())
        enabled = {protocols[p] for p in re.findall(r"\w+", rule[1] or rule[2]) if p in protocols} if rule else set()
        entries.update((number, protocol, address) for protocol in enabled or {"—"})
    return entries


def blacklist_view(api, port=None, *, directory=Path("/etc"), extra=()):
    entries = {}
    for service, table in (("jsh-cidrban", "jsh_cidrban"), ("jsh-ipban", "jsh_ipban")):
        legacy = table == "jsh_ipban"
        live = blacklist_entries(firewall_nft(api, "table", "inet", table, optional=True), legacy=legacy)
        saved = blacklist_entries(saved_firewall_text(directory / f"{service}.nft"), legacy=legacy)
        boot = bool(saved) and api.run("systemctl", "is-enabled", "--quiet", f"{service}.service",
                                       capture=True, check=False).returncode == 0
        for number, protocol, address in live | saved:
            key = number, protocol, address
            status = "规则异常" if protocol == "—" else "已封禁" if key in live else "未生效"
            recovery = "已启用" if boot and key in saved else "未启用"
            entries.setdefault(number, {}).setdefault(protocol, set()).add((address, status, recovery))
    rows = list(extra)
    for number, protocols in entries.items():
        for protocol, rules in protocol_groups(protocols):
            for address, status, recovery in sorted(rules):
                kind = "整个网段" if "/" in address else "单独IP"
                rows.append((number, protocol, address, kind, status, recovery))
    render_firewall(("端口", "协议", "来源地址", "类型", "状态", "开机恢复"), rows, port)


def hy2_firewall_rows(api, action):
    if not api.installed("guard"):
        return []
    data = DATA["guard_state"](api)
    try:
        if data is None:
            raise ValueError
        rules = json.loads(api.run("nft", "-j", "list", "ruleset", capture=True))["nftables"]
        raw_marks = DATA["guard_marks"](rules)
        marks = {x.split(" ", 1)[0] for x in raw_marks}
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise api.Failure("无法读取 HY2 访问限制状态。") from error
    boot = api.run("systemctl", "is-enabled", "--quiet", "hy2-manual-guard.service",
                   capture=True, check=False).returncode == 0
    if action == "pause-list":
        live = {mark.rsplit(":", 1)[-1] for mark in marks if re.fullmatch(r"hy2-guard-pause:\d+", mark)}
        return [(p, "UDP", "已封禁" if p in live else "未生效",
                 "已登记" if p in data["paused"] and boot else "未登记",
                 "完整封禁" if p in live else "规则不完整", guard_label(data, raw_marks, p, "pause")) for p in live | data["paused"]]
    if action == "black-list":
        live = {(m[1], m[2]) for mark in marks if (m := re.fullmatch(r"hy2-guard-ban:(\d+):(.+)", mark))}
        saved = {(p, address) for p, addresses in data["bans"].items() for address in addresses}
        return [(p, "UDP", address, "单独IP" if address.endswith("/128" if ":" in address else "/32") else "整个网段",
                 "已封禁" if (p, address) in live else "未生效",
                 "已启用" if (p, address) in saved and boot else "未启用", guard_label(data, raw_marks, p, "ban", address))
                for p, address in sorted(live | saved)]
    live = {(m[1], m[2]) for mark in marks if (m := re.fullmatch(r"hy2-guard-allow:(\d+):([46])", mark))}
    rows = []
    for p in set(data["allowed"]) | {p for p, _ in live}:
        try:
            allowed = [ipaddress.ip_network(address) for address in data["allowed"].get(p, ())]
        except ValueError as error:
            raise api.Failure(f"端口 {p} 的 HY2 白名单配置异常。") from error
        families = [(p, family) in live for family in ("4", "6")]
        status = "正常" if all(families) and allowed else "规则异常" if any(families) else "未生效"
        recovery = "已启用" if boot and p in data["allowed"] else "未启用"
        entries = [normalize_allowlist(str(address) for address in allowed if address.version == family)
                   or ("禁止" if allowed else "—") for family in (4, 6)]
        rows.append((p, status, recovery, "UDP", *entries, guard_label(data, raw_marks, p, "allow")))
    return rows


def tcp_connections(report, port):
    rows = [tuple(fields[-4:]) for line in report.splitlines()
            if len(fields := line.split()) >= 4]
    if rows:
        render_table(("接收队列", "发送队列", "本机地址", "对端地址"), rows, right=(0, 1))
    else:
        print(f"端口 {port} 当前没有已建立的 TCP 连接。")


def udp_listeners(report, port):
    rows = [tuple(fields[-4:]) for line in report.splitlines() if len(fields := line.split()) >= 4]
    if rows:
        render_table(("接收队列", "发送队列", "本机地址", "对端地址"), rows, right=(0, 1))
    else:
        print(f"端口 {port} 当前没有 UDP 监听。")


HY2_DETAIL = dict(zip(
    "NAME STATE PORT LISN IPV LANDING QUOTA LIMIT USED LEFT USE% TTL EXPBJ IPLM IPACT STKY".split(),
    ("节点标识", "服务状态", "本机端口", "端口监听", "入站协议", "出口", "配额状态", "总配额",
     "已用流量", "剩余流量", "使用比例", "剩余有效期", "到期（北京时间）",
     "限制来源 IP 数", "当前占位数", "占位时长"),
))
DETAIL_VALUES = {
    "active": "运行中", "inactive": "未运行", "failed": "失败", "missing": "缺失",
    "reloading": "重载中", "activating": "启动中", "deactivating": "停止中",
    "yes": "是", "no": "否", "none": "未设置", "stale": "状态异常", "exhausted": "已耗尽",
    "pending": "待恢复", "blocked": "已阻断", "expired": "已到期", "permanent": "永久",
    "N/A": "无法确认", "-": "—",
}
SOCKS_DETAIL = {
    "id": "节点标识", "instance": "实例标识", "instance_audit": "实例审计",
    "port": "本机端口", "public_port": "公网端口", "public_host": "公网地址",
    "username": "用户名", "created": "创建（北京时间）", "expires": "到期（北京时间）",
    "seconds": "配置有效期", "ip_limit": "限制来源 IP 数", "sticky": "占位时长",
    "connections": "用户并发", "connection_rate": "每60秒新建连接", "maxconn": "最大连接数", "quota": "流量配额",
    "pending": "配额待恢复", "pending_ip": "IP 限制待恢复", "phase": "节点阶段",
    "protection_ready": "防护就绪", "ip_active": "当前占位数", "unit_active": "服务运行",
    "original": "总配额", "saved": "已保存用量", "reset_at": "下次重置（北京时间）",
    "live_used": "实时计数", "realtime_available": "实时计数可用", "remaining_estimate": "估算剩余",
}


def hy2_detail(node, report):
    # HY2's native TSV is the counterpart of the VLESS audit table.
    for line in report.splitlines():
        row = line.split("\t")
        if len(row) != len(HY2_DETAIL) or row[0] != node["unit"]:
            continue
        rows = [("节点类型", node["label"])]
        for key, value in zip(HY2_DETAIL, row):
            if key == "QUOTA" and value == "active":
                value = "已启用"
            elif key == "IPV" and value in ("4", "6"):
                value = "IPv" + value
            elif key == "STKY" and value.isdigit():
                value += "s"
            elif key == "TTL" and (duration := re.fullmatch(r"(\d+)d(\d+)h(\d+)m(\d+)s", value)):
                d, h, m, seconds = map(int, duration.groups())
                value = f"{d}天{h}时{m}分{seconds}秒"
            elif key == "LANDING":
                value = {"local": "直连", "nat": "WG-NAT"}.get(value, value)
            rows.append((HY2_DETAIL[key], DETAIL_VALUES.get(value, value or "—")))
        address = node["meta"].get("PUBLIC_DOMAIN") or node["meta"].get("HY_DOMAIN")
        if address:
            rows.append(("公网地址", address))
        return rows
    raise ValueError("selected audit row absent")


def socks_detail(data):
    if not isinstance(data, dict) or not data.get("id"):
        raise ValueError("unexpected SOCKS5 detail")
    rows = [("节点类型", "SOCKS5")]
    for field, value in data.items():
        fields = value.items() if field == "quota" and isinstance(value, dict) else [(field, value)]
        for key, item in fields:
            if item is None:
                display = "不限量" if key == "quota" else "未知"
            elif isinstance(item, bool):
                display = "是" if item else "否"
            elif key in ("connections", "connection_rate") and item == 0:
                display = "关闭"
            elif key == "reset_at" and type(item) is int and (item == 0 or item >= data["expires"]):
                display = "到期前无自动重置"
            elif type(item) is int and key in ("created", "expires", "reset_at"):
                display = timestamp(item) if item else "未设置"
            elif type(item) is int and key in ("seconds", "sticky"):
                display = f"{item}s"
            elif type(item) is int and key in ("original", "saved", "live_used", "remaining_estimate"):
                display = f"{item:,} B"
            elif key == "phase" and isinstance(item, str):
                display = {"active": "已启用", "creating": "创建中", "deleting": "清理中"}.get(item, item)
            else:
                display = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            rows.append((SOCKS_DETAIL.get(key, key), display))
    return rows


def node_detail(node, result):
    socks = node["kind"] == "socks5"
    try:
        rows = socks_detail(json.loads(result.stdout)) if socks else hy2_detail(node, result.stdout)
    except ValueError:
        print("无法提取所选节点的详情，以下为原始查询结果。")
        if result.stdout.strip():
            print(result.stdout.rstrip())
    else:
        render_table(("项目", "详情"), rows)
    if result.stderr.strip():
        print(result.stderr.rstrip(), file=sys.stderr)
    if result.returncode:
        scope = "HY2 全量审计" if not socks and node["main"] else "节点查询或审计"
        print(f"{scope}发现异常或未完成（退出码 {result.returncode}）。")


def render(nodes):
    print("[专] 节点专属  [独] 独立端口  [旧] 旧版独立  [混] 混合归属  [!] 需核查")
    issues = [n["port"] for n in nodes if "[!]" in n.get("firewall", "") or n.get("limit_badge") == "[!]"]
    if issues:
        print("归属待核查端口：" + "、".join(issues))
    rows = []
    wg_notes = []
    now = int(time.time())
    for n in nodes:
        port = n["port"]
        public = n.get("public", port)
        label = port if public == port else f"{port}\n公网\n{public}"
        quota_state = n.get("quota_state") or ("待恢复" if n["pending"] else
                       "不限量" if n["quota"] is None else "配置异常" if n["quota"] <= 0 else
                       "无法确认" if n["left"] is None else "用尽" if n["left"] == 0 else "正常")
        unlimited = quota_state == "不限量"
        total, used, left = (("不限量", "—", "—") if unlimited else
                             tuple(amount(n[k]) for k in ("quota", "used", "left")))
        if unlimited:
            percent = "—"
        elif n["used"] is None or not n["quota"]:
            percent = "未知"
        else:
            ratio = n["used"] / n["quota"]
            percent = f"{ratio:.4%}" if 0 < ratio < 0.0001 else f"{ratio:.2%}"
        slots = "未启用" if not n["iplimit"] else f"{n['slots'] if n['slots'] is not None else '?'}/{n['iplimit']}"
        if not n["iplimit"] and not n.get("ip_known", True):
            slots = "无法确认"
        sticky = f"{n['sticky']}s" if n["iplimit"] and n.get("sticky") else "—"
        wg = n["wg"] or "—"
        if wg not in ("—", "正常", "配置异常", "无法确认", "故障"):
            wg_notes.append(f"{port} WG：" + " ".join(wg.split()))
            wg = "异常"
        elif wg == "故障":
            wg = "异常"
        if n["grace"]:
            wg_notes.append(f"{port} WG 清理宽限剩余 {countdown(n['grace'] + 259200 - now)}")
        status = n["status"]
        if status == "运行中" and n.get("guard") in ("防护异常", "无法确认"):
            status += "\n" + n["guard"]
        ttl, expires = countdown(n["ttl"]), timestamp(n["expires"]).replace(" ", "\n")
        speed = rate_cell(n["limit"]) + n.get("limit_badge", "")
        firewall = n["firewall"].replace("、", "\n")
        rows.append((label, n["label"], status, ttl, expires, quota_state, total, used, left,
                     percent, slots, sticky, speed, firewall, wg))
    headers = ("端口", "类型", "状态", "有效期", "到期时间\n北京时间", "配额", "总配额", "已用",
               "剩余", "用量%", "IP占位", "占位时长", "限速\nMbps", "访问限制", "WG")
    render_table(headers, rows, right=(0, 6, 7, 8, 9, 10, 11))
    for note in wg_notes:
        print(note)


def reset_before_expiry(node):
    reset, expires = node["reset"], node["expires"]
    if reset and expires and reset >= expires:
        return None
    return reset


def reset_view(api, sort, select_port):
    port = select_port() if sort == "selected" else None
    if sort == "selected" and not port:
        return
    now = int(time.time())
    rows = []
    nodes = sorted(reset_records(api), key=lambda n: (
        (reset_before_expiry(n) or 10**15, int(n["port"])) if sort == "reset" else (int(n["port"]),)))
    for n in nodes:
        if port and n["port"] != port:
            continue
        reset, interval = n["reset"], n["interval"]
        scheduled = reset_before_expiry(n)
        # Renewal preserves the existing quota cycle anchor.
        anchors = (n["created"], n.get("quota_created"))
        invalid = (reset is None or interval not in (0, D30) or bool(reset) != bool(interval)
                   or (reset and not any(anchor and reset > anchor and (reset - anchor) % D30 == 0
                                         for anchor in anchors)))
        status = ("清理中" if n["deleting"] else "已到期" if n["expires"] and n["expires"] <= now
                  else "配置异常" if invalid or n["pending"] else "不限量" if n["quota"] is None
                  else "未启用" if not reset else "到期前无下次重置" if not scheduled
                  else "到点待执行" if reset <= now else "等待重置")
        rows.append((n["port"], n["label"], "30天" if interval == D30 else "—",
                     timestamp(scheduled), countdown(scheduled-now) if scheduled else "—", status))
    render_table(("端口", "类型", "重置周期", "下次重置（北京时间）", "距下次重置", "重置状态"), rows, right=(0,))
    if not rows:
        print(f"未找到端口 {port}。" if port else "当前没有节点。")


def render_limit_status(items):
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    now = time.clock_gettime(clock) if clock is not None else None
    rows, notes = [], []
    for entry in items:
        for key, direction in (("up", "上传"), ("down", "下载")):
            view = entry["directions"][key]
            phase = view["phase"]
            deadline = view.get("until")
            waiting = f"{max(0, deadline - now):.0f}s" if (
                deadline is not None and now is not None and phase in ("hold", "cooldown")) else "—"
            sample, average = view.get("mbps"), view.get("window_mbps")
            rows.append((str(entry["port"]), direction, f"{view['target']/1e6:g}",
                         PHASES.get(phase, phase), f"{sample:g}" if sample is not None else "—",
                         f"{average:g}" if average is not None else "—", f"{view.get('seconds', 0):g}s",
                         waiting, str(view.get("drops", 0)), "正常" if view["healthy"] else "异常"))
            if view.get("error"):
                notes.append(f"{entry['port']} {direction}：{view['error']}")
    print("速率单位 Mbps")
    helper = ownership()
    labels = {str(item["port"]): helper["describe"](item["port"], helper["policy_owner"](item.get("policy"))) for item in items}
    rows = [(*row, labels[row[0]]) for row in rows]
    summarize(labels.items())
    render_table(("端口", "方向", "生效限速", "阶段", "实时速率", "窗口均速", "累计时间", "剩余保护/冷却",
                  "丢包", "内核", "归属"), rows, right=(0, 2, 4, 5, 6, 7, 8))
    for note in notes:
        print(note)


def render_limit_summary(api, items):
    helper = ownership()
    listeners = output(api, "ss", "-Hltnu")
    listened = {line.split()[4].rsplit(":", 1)[-1] for line in (listeners or "").splitlines()
                if len(line.split()) > 4}
    rows = []
    for entry in items:
        p = str(entry["port"])
        policy, directions = entry["policy"], entry["directions"]
        auto = policy.get("auto")
        up, down = directions["up"], directions["down"]
        current = f"{up['target']/1e6:g}/{down['target']/1e6:g}"
        base = policy["base"]
        normal = f"{base['up']/1e6:g}/{base['down']/1e6:g}"
        reduced = f"{auto['limit']['up']/1e6:g}/{auto['limit']['down']/1e6:g}" if auto else "—"
        phase = "/".join(PHASES.get(d["phase"], d["phase"]) for d in (up, down))
        tuning = (f"{auto['trigger_bp']/100:g}%", f"{auto['after']}s", f"{auto['hold']}s",
                  f"{auto['cooldown']}s") if auto else ("—",) * 4
        listening = "无法确认" if listeners is None else "是" if p in listened else "否"
        healthy = "正常" if all(d["healthy"] for d in (up, down)) else "异常"
        rows.append((p, "自动" if auto else "静态", current, normal, reduced, phase,
                     *tuning, listening, healthy, helper["describe"](p, helper["policy_owner"](policy))))
    summarize((row[0], row[-1]) for row in rows)
    print("单位 Mbps（上传/下载）")
    render_table(("端口", "模式", "当前", "基础", "降速", "阶段", "阈值", "持续", "保护",
                  "冷却", "监听", "内核", "归属"), rows, right=(0, 2, 3, 4, 6, 7, 8, 9))


def limit_view(api, port=None, *, detailed=False, audit=False):
    command = ("portbw", "audit") if audit else (
        ("portbw", "report") if port is None else ("portbw", "show", port))
    result = api.run(*command, "--json", capture=True, check=False)
    stderr = result.stderr.strip()
    if not result.stdout.strip():
        if result.returncode == 2 and "--json" in stderr:
            # The standalone legacy command has its own report presentation.
            fallback = api.run(*command, check=False)
            return fallback.returncode == 0
        print(stderr or "无法读取限速状态。")
        return False
    try:
        items = json.loads(result.stdout)
        if not isinstance(items, list):
            raise ValueError
        if not items:
            print("暂无限速策略。" if port is None else f"端口 {port} 暂无限速策略。")
        elif detailed or audit:
            render_limit_status(items)
        else:
            render_limit_summary(api, items)
    except (KeyError, TypeError, ValueError):
        print("限速查询返回了无法识别的数据。" + (f" {stderr}" if stderr else ""))
        return False
    if audit:
        if result.returncode == 0:
            print("限速内核校验通过。")
        else:
            print("限速内核校验失败，请查看上方详情。")
    elif result.returncode and stderr:
        print(stderr)
    return result.returncode == 0


def diagnose(api):
    _, nodes = snapshot(api)
    render(nodes)
    print("\n公网入站与外部防火墙：未进行外部验证")
    pending = [n["port"] for n in nodes if n["deleting"] or n["pending"]]
    if pending:
        print("待清理或配额事务："+"、".join(pending))
    source = Path("/usr/local/lib/jieshu-portstate.py")
    if source.is_file():
        try:
            ports = runpy.run_path(str(source))["inspect_ports"]()
            managed = {int(n["port"]) for n in nodes}
            orphan = {p: causes for p,causes in ports.items()
                      if p not in managed and causes-{"系统监听"}}
            for p,causes in sorted(orphan.items()):
                print(f"端口 {p} 保留或残留规则："+ "、".join(sorted(causes)))
        except (OSError, RuntimeError, ValueError) as error:
            print(f"无法确认端口残留：{error}")
    domains = {}
    for node in nodes:
        host = node.get("domain")
        if host and host.upper() not in ("AUTO", "-"):
            domains.setdefault(host, []).append(node["port"])
    settings_path = Path("/etc/socks5-manager/settings.json")
    if api.installed("socks5") and settings_path.is_file():
        default = api.read(settings_path).get("host")
        if default and default.upper() not in ("AUTO", "-"):
            domains.setdefault(default, [])
    for name, ports in sorted(domains.items()):
        try:
            result = api.run("getent", "ahostsv4", name, capture=True, check=False, timeout=8)
            addresses = sorted({line.split()[0] for line in result.stdout.splitlines() if line.strip()})
        except (api.Failure, OSError, subprocess.SubprocessError):
            addresses = []
        scope = f"（端口 {', '.join(ports)}）" if ports else ""
        print(f"DNS {name}{scope}: " + ("、".join(addresses) or "解析失败或无法确认"))

    if api.MAIN.is_file():
        api.run("hy2_doctor.sh", check=False)

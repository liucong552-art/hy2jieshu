"""Shared presentation algorithms adapted from jieshu bccc7a5d1f624aa93ec957ef7b63476d7be7e119."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unicodedata

FIREWALL_PROTOCOLS = ("TCP", "UDP")
BJ = dt.timezone(dt.timedelta(hours=8))
PHASES = {"monitor": "监测", "hold": "降速保护", "cooldown": "冷却", "static": "静态"}
WG_REPAIR = {"apply_failed": "配置应用失败", "endpoint_unresolved": "目标解析失败",
             "awaiting_handshake": "等待对端回应", "waiting_for_peer": "等待对端连接"}
STATUS_COLORS = {
    "运行中": 32, "正常": 32, "配置异常": 31, "服务或监听异常": 31, "异常": 31,
    "已到期": 31, "已封禁": 31, "待恢复": 33, "用尽": 31, "清理中": 33,
    "无法确认": 33, "白名单未加载": 33, "封禁未加载": 33, "防护异常": 31, "到点待执行": 33, "等待重置": 32,
    "近期已握手": 32, "握手已久": 33, "尚未握手": 33, "接口未运行": 31, "尚未加载": 33,
    "未收到响应": 33, "探测成功": 32,
    "运行": 32, "健康": 32, "停止": 33, "故障": 31, "未握手": 33,
    "查询失败": 31, "维护中": 33, "保护": 33, "降速保护": 33, "配置不完整": 31,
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
    cells = [[str(value).split("\n") for value in row] for row in (headers, *rows)]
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


def render_wg(snapshot, peers):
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
    render_table(headers, rows)


def protocol_groups(entries, *, merge=True):
    if merge and "TCP" in entries and "UDP" in entries and entries["TCP"] == entries["UDP"]:
        yield "TCP+UDP", entries["TCP"]
        if "—" in entries:
            yield "—", entries["—"]
        return
    for protocol in (*FIREWALL_PROTOCOLS, "—"):
        if protocol in entries:
            yield protocol, entries[protocol]


def render_firewall(headers, rows, port):
    visible = sorted((row for row in rows if port is None or row[0] == port),
                     key=lambda row: int(row[0]))
    if visible:
        render_table(headers, visible, right=(0,))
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


def whitelist_view(report, port=None, *, directory=Path("/etc/jsh-whitelist")):
    rows = []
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
    render_table(("端口", "方向", "生效限速", "阶段", "实时速率", "窗口均速", "累计时间", "剩余保护/冷却",
                  "丢包", "内核"), rows, right=(0, 2, 4, 5, 6, 7, 8))
    for note in notes:
        print(note)


def render_limit_summary(api, items):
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
                     *tuning, listening, healthy))
    print("单位 Mbps（上传/下载）")
    render_table(("端口", "模式", "当前", "基础", "降速", "阶段", "阈值", "持续", "保护",
                  "冷却", "监听", "内核"), rows, right=(0, 2, 3, 4, 6, 7, 8, 9))


def limit_view(api, port=None, *, detailed=False, audit=False):
    command = ("portbw", "audit") if audit else (
        ("portbw", "report") if port is None else ("portbw", "show", port))
    result = api.run(*command, "--json", capture=True, check=False)
    stderr = result.stderr.strip()
    if not result.stdout.strip():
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

"""Read HY2 state and identify the instance selected in the menu."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

HY2 = Path("/var/lib/hy2")
SOCKS = Path("/var/lib/socks5-manager")
FIREWALL = HY2 / "manual-guard/state.json"
HY2_FIELDS = ("TAG", "CREATE_EPOCH", "INSTALL_EPOCH", "PORT", "MAIN_PORT", "PASSWORD", "MAIN_PASSWORD")


def fields(path):
    try:
        return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
                    if re.match(r"^[A-Z][A-Z0-9_]*=", line))
    except FileNotFoundError:
        return {}


def integer(value):
    text = str(value)
    return int(text) if re.fullmatch(r"[0-9]{1,18}", text) else None


def identity(meta):
    if not (meta.get("PASSWORD") and integer(meta.get("CREATE_EPOCH")) or
            meta.get("MAIN_PASSWORD") and integer(meta.get("INSTALL_EPOCH"))):
        return None
    return hashlib.sha256("\0".join(meta.get(key, "") for key in HY2_FIELDS).encode()).hexdigest()[:32]


def hy2_records(api):
    if not api.MAIN.is_file():
        return
    for path in (api.MAIN, *sorted((HY2 / "temp").glob("*.env"))):
        meta = fields(path)
        main = path == api.MAIN
        port = integer(meta.get("MAIN_PORT" if main else "PORT"))
        if port is None or not 1 <= port <= 65535:
            # A record without a usable port cannot be targeted by the menu.
            continue
        tag = "main" if main else path.stem
        instance = identity(meta) if main or meta.get("TAG") == tag else None
        yield dict(kind="hy2", id=tag, main=main, label="WG-NAT" if meta.get("LANDING") == "nat" else "HY2",
                   port=str(port), unit="hy2.service" if main else f"{tag}.service", path=path, meta=meta,
                   instance=instance)


def socks_records(api):
    if api.installed("socks5"):
        for path in sorted((SOCKS / "nodes").glob("*.json")):
            node = api.read(path)
            if node and node.get("id") == path.stem:
                yield node


def check_hy2_identity(api, node):
    current = fields(node["path"])
    if not node["instance"] or identity(current) != node["instance"]:
        raise api.Failure("节点实例已变化，请从总览重新选择。")
    return current


def output(api, *command):
    try:
        return api.run(*command, capture=True)
    except (api.Failure, OSError, subprocess.SubprocessError):
        return None


def audit_rows(api):
    text = output(api, "hy2_audit.sh", "--tsv")
    if text is None:
        return {}
    return {row[0]: row for line in text.splitlines() if len(row := line.split("\t")) == 16}


def quota_snapshots(api, ports):
    script = '''set -euo pipefail
source /usr/local/lib/hy2/common.sh
source /usr/local/lib/hy2/quota-lib.sh
hy2_pq_lock
for port in "$@"; do
    printf '%s|' "$port"
    hy2_pq_snapshot "$port"
done
'''
    text = output(api, "bash", "-c", script, "hy2-menu-quota", *ports)
    return {row[0]: row[1:] for line in (text or "").splitlines() if len(row := line.split("|")) == 5}


def quota_values(node, raw):
    declared = node["meta"].get("PQ_LIMIT_BYTES", "")
    stated = integer(declared) if declared else 0
    state, total, used, left = raw or ("unknown", "0", "0", "0")
    total, used, left = integer(total), integer(used), integer(left)
    if state == "none" and stated == 0 and not (HY2 / "quota" / f"{node['port']}.env").exists():
        return None, None, None, None
    if (state in ("active", "exhausted") and total and used is not None and left is not None and
            used + left == total and (left == 0) == (state == "exhausted") and stated in (0, total)):
        return total, used, left, None
    guard = "防护异常" if raw and (state == "stale" or stated is None or stated) else "无法确认"
    return total or stated or None, None, None, guard


def ip_slots(node, audit):
    declared = integer(node["meta"].get("IP_LIMIT", "0"))
    if audit is None:
        return declared, None, None, False
    limit, active, sticky = audit[13:16]
    # A missing state file for a configured limit is a protection problem.
    if limit in ("-", "0"):
        return declared, None, None, declared == 0
    limit = integer(limit)
    return limit, integer(active), integer(sticky), bool(limit and integer(active) is not None)


def wg_status(api):
    wg = output(api, "jieshu-wg", "status", "wg-nat", "--json")
    try:
        snapshot = json.loads(wg)
        if (not snapshot["live"] or snapshot["maintenance"] or
                not any(p["name"] == "gateway" and p["fresh"] for p in snapshot["peers"])):
            return "故障"
    except (ValueError, TypeError, KeyError):
        return "无法确认"
    route = output(api, "ip", "-j", "-4", "route", "get", "1.1.1.1", "oif", "wg-nat")
    try:
        return "正常" if any(r.get("dev") == "wg-nat" for r in json.loads(route)) else "故障"
    except (ValueError, TypeError, AttributeError):
        return "无法确认"


def hy2_snapshot(api, now, check_wg):
    records = list(hy2_records(api))
    if not records:
        return []
    audit = audit_rows(api)
    quota = quota_snapshots(api, sorted({n["port"] for n in records}))
    wg = wg_status(api) if check_wg and any(n["label"] == "WG-NAT" for n in records) else None
    for node in records:
        row = audit.get(node["unit"])
        if row and row[2] != node["port"]:
            row = None
        total, used, left, quota_state = quota_values(node, quota.get(node["port"]))
        limit, slots, sticky, ip_known = ip_slots(node, row)
        expires = None if node["main"] else integer(node["meta"].get("EXPIRE_EPOCH"))
        status = ("配置异常" if not node["instance"] or (not node["main"] and not expires) else
                  "已到期" if expires and expires <= now else "无法确认" if row is None else
                  "运行中" if row[1] == "active" and row[3] == "yes" else "服务或监听异常")
        guard = ("防护异常" if quota_state == "防护异常" or (limit and not ip_known) else
                 "无法确认" if quota_state or not ip_known else "正常")
        wg_state = wg if node["label"] == "WG-NAT" else None
        if wg_state and node["meta"].get("WG_IF") != "wg-nat":
            wg_state = "配置异常"
        node.update(quota=total, used=used, left=left, quota_state=quota_state, pending=False,
                    slots=slots, iplimit=limit, ip_known=ip_known, sticky=sticky, expires=expires,
                    ttl=None if expires is None else expires - now, status=status, guard=guard,
                    deleting=not node["main"] and bool(expires and expires <= now), wg=wg_state,
                    grace=integer(node["meta"].get("WATCHDOG_GRACE_START_EPOCH")) or 0)
    return records


def guard_state(api):
    try:
        data = api.read(FIREWALL)
        paused, bans, allowed = data.get("paused", []), data.get("bans", {}), data.get("allowed", {})
        if (not isinstance(paused, list) or not all(type(p) is int for p in paused) or
                not all(isinstance(group, dict) and all(isinstance(val, list) and
                        all(isinstance(ip, str) for ip in val) for val in group.values())
                        for group in (bans, allowed))):
            raise ValueError
        return {"paused": set(map(str, paused)), "bans": bans, "allowed": allowed}
    except (OSError, ValueError, AttributeError):
        return None


def guard_marks(rules):
    return {rule.get("comment") for item in rules or () if (rule := item.get("rule")) and
            rule.get("table") == "hy2_manual_guard" and isinstance(rule.get("comment"), str)}

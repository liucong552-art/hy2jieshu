"""Chinese menu from jieshu df291e0794354e0759e1fbc9257bf419ca43d1eb with HY2 commands."""
import argparse
import base64
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import sys
import time


SOURCE = Path(__file__).resolve().parent
VIEWS = runpy.run_path(str(SOURCE / "hy2-menu-views.py"))
DATA = VIEWS["DATA"]
fields = DATA["fields"]
ROOT = DATA["HY2"]
MAIN_LINK = Path("/root/hy2_main_url.txt")
ACTIVE_SUBSCRIPTION = Path("/root/hy2_active_subscription_base64.txt")
FIREWALL_SCRIPT = "hy2-menu-admin.sh"


def confirm(description):
    return input(f"{description} [y/N] ").strip().lower() in ("y", "yes")


def choose(title, rows, *, port_entry=False):
    print(f"\n—— {title} ——")
    for number, (label, _) in enumerate(rows, 1):
        print(f"  {number}. {label}")
    print("  0. 返回")
    return choose_number([value for _, value in rows], port_entry=port_entry)


def choose_number(values, *, port_entry=False, prompt="请选择: "):
    while True:
        value = input(prompt).strip()
        if value in ("", "0"):
            return None
        if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(values):
            return values[int(value) - 1]
        if port_entry and re.fullmatch(r"[1-9][0-9]{0,4}", value) and int(value) <= 65535:
            return ("port", value)
        print("请选择列表里的编号。")


def submenu(api, title, rows, handle):
    while (action := choose(title, rows)) is not None:
        try:
            if handle(action) is False:
                return
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError, HELPER["PortError"], GUARD["GuardError"]) as error:
            print(f"未完成：{error}")


def field(prompt, default=""):
    return input(f"{prompt}{' [' + default + ']' if default else ''}: ").strip() or default


def integer(api, label, minimum=0, maximum=2**31 - 1, default="", optional=False):
    text = field(label, default)
    if not text and optional:
        return ""
    if not re.fullmatch(r"[0-9]{1,12}", text) or not minimum <= int(text) <= maximum:
        raise api.Failure(f"{label}需要 {minimum}～{maximum} 之间的整数。")
    return str(int(text))


def decimal(api, label, optional=False):
    value = field(label)
    if value or not optional:
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", value):
            raise api.Failure(f"{label}需要非负数字。")
    return value


def select_modules(api, current, extra):
    selected = set(current)
    while True:
        rows = [(f"{'●' if name in selected else '○'} {api.COMPONENTS[name][0]}", name)
                for name in extra]
        choice = choose("选择组件", [("完成选择", "done"), *rows])
        if choice is None:
            return None
        if choice == "done":
            return selected
        selected.symmetric_difference_update({choice})


def installation(api):
    rows = [("普通 HY2", "hy2"), ("HY2 + WG-NAT", "wg"),
            ("独立 SOCKS5", "socks"), ("自选组件", "custom"), ("高级 WG-NAT 部署", "advanced")]
    submenu(api, "安装或补装", rows, lambda role: install_role(api, role))


def install_role(api, role):
    presets = {
        "hy2": (["hy2"], ["traffic", "guard", "abuse", "portbw"]),
        "wg": (["wg"], ["traffic", "guard", "abuse", "portbw"]),
        "advanced": (["wg"], ["traffic", "guard", "abuse", "portbw"]),
        "socks": (["socks5"], ["portbw"]),
        "custom": ([], list(api.COMPONENTS)),
    }
    required, extras = presets[role]
    selected = select_modules(api, (), extras)
    if selected is None or not (selected or required):
        return
    options = {}
    if role == "advanced":
        if api.installed("wg"):
            raise api.Failure("高级部署只用于首次接入。现有接口可从 WG 出口管理查看与维护。")
        value = integer(api, "VPS WG 端口（默认 51820）", 1, 65535, optional=True)
        if value:
            options["wg_port"] = int(value)
        options["active"] = confirm("启用 VPS 主动连接？")
        if options["active"]:
            options["nat_listen"] = int(integer(api, "新 NAT 固定监听端口", 1, 65535, default="51820"))
            endpoint = field("NAT 公网域名或 IPv4:UDP 端口（留空由 NAT 自动检测）")
            if endpoint:
                options["nat_endpoint"] = api.wg_endpoint(endpoint)
        else:
            endpoint = field("VPS WG 域名或 IPv4（留空沿用 HY2 域名）")
            if endpoint:
                options["endpoint"] = api.wg_host(endpoint)
    choices = set(required) | selected
    print("选定：" + "、".join(api.COMPONENTS[name][0] for name in api.COMPONENTS if name in choices))
    api.start(choices, argparse.Namespace(domain=None, core_version=None, tls=None, email=None,
                                          cert=None, key=None, **options))
    return False


def node_rows(api, which=None, *, records=None):
    rows = []
    if which in (None, "hy2"):
        hy2 = DATA["hy2_records"](api) if records is None else (n for n in records if n["kind"] == "hy2")
        for n in hy2:
            label = "HY2 主节点" if n["main"] else f"{n['label']} · {n['meta'].get('ID', n['id'])}"
            rows.append((f"{label} · {n['port']}", n))
    if which in (None, "socks5"):
        socks = DATA["socks_records"](api) if records is None else (n for n in records if n["kind"] == "socks5")
        for n in socks:
            item = n if records is not None else dict(kind="socks5", id=n["id"], port=str(n["port"]),
                public=str(n["public_port"]), main=False, instance=n.get("instance"), label="SOCKS5",
                unit=f"socks5-@{n['id']}.service")
            rows.append((f"SOCKS5 · {item['id']} · {item['port']}", item))
    return rows


def templates_for_menu(data):
    templates = {}
    for name, spec in data.items():
        if not isinstance(spec, dict):
            continue
        if "kind" in spec:
            templates[name] = spec
        elif "D" in spec:
            templates[name] = dict(kind="wg" if spec.get("LANDING") == "nat" else "hy2",
                                   duration=spec["D"], quota=spec.get("PQ_GIB", ""),
                                   ip_limit=spec.get("IP_LIMIT", "0"),
                                   sticky=spec.get("IP_STICKY_SECONDS", "120"),
                                   family=spec.get("IP_VERSION", "4"))
    return templates


def public_host(api, value):
    value = value.lower().rstrip(".")
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        try:
            return api.host(value)
        except ValueError as error:
            raise api.Failure("端点需要有效域名或 IPv4") from error


def create_node(api):
    kinds = [("HY2 临时节点", "hy2", api.MAIN.is_file()),
             ("HY2 WG-NAT 临时节点", "wg", api.MAIN.is_file() and api.installed("wg")),
             ("SOCKS5 账号", "socks5", api.installed("socks5"))]
    path = api.STATE / "templates.json"
    allowed = {kind for _, kind, present in kinds if present}
    while True:
        templates = templates_for_menu(api.read(path))
        choices = [(label, ("new", kind)) for label, kind, present in kinds if present]
        choices += [(f"模板 · {name}（{spec['kind']}）", ("load", name))
                    for name, spec in sorted(templates.items()) if spec["kind"] in allowed]
        if templates:
            choices.append(("删除模板", ("delete", "")))
        selected = choose("创建节点", choices)
        if selected is None:
            return
        try:
            if create_selected_node(api, path, templates, selected) is False:
                return
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError, HELPER["PortError"], GUARD["GuardError"]) as error:
            print(f"未完成：{error}")


def create_selected_node(api, path, templates, selected):
    operation, value = selected
    if operation == "delete":
        name = choose("删除模板", [(name, name) for name in sorted(templates)])
        if name and confirm(f"删除模板 {name}？"):
            with api.deployment_lock():
                templates = api.read(path)
                templates.pop(name, None)
                api.save(path, templates)
        return
    if operation == "new":
        seconds = choose("有效期单位", [("分钟", 60), ("小时", 3600), ("天", 86400)])
        if seconds is None:
            return
        amount = integer(api, "有效期", 1)
        quota = decimal(api, "配额 GiB（留空表示不限制）", optional=True)
        limit = integer(api, "来源 IP 数量（0 表示不限制）", default="0")
        sticky = integer(api, "IP 占位秒数", 1, default="120") if limit != "0" else "120"
        spec = {"kind": value, "duration": str(int(amount) * seconds), "quota": quota,
                "ip_limit": limit, "sticky": sticky, "family": "4"}
        if value != "socks5" and (fields(api.MAIN).get("HY_IPV6_DOMAIN") or fields(api.DEFAULTS).get("HY_IPV6_DOMAIN")):
            if confirm("使用 IPv6 入站？"):
                spec["family"] = "6"
    else:
        spec = templates[value]
    keep = False
    fixed = integer(api, "监听端口（留空自动分配）", 1, 65535, optional=True)
    while fixed:
        check = (json.loads(api.run(POLICY, "inspect", fixed, capture=True))
                 if Path(POLICY).is_file() else {"reasons": [], "keep": False})
        if "HY2 节点" not in check["reasons"] and any(n["port"] == fixed for n in DATA["hy2_records"](api)):
            check = {"reasons": [*check["reasons"], "HY2 节点"], "keep": False}
        if not check["reasons"]:
            break
        print(f"端口 {fixed} 现状："+"、".join(check["reasons"]))
        choices = [("更换端口或重新选择", "retry"), ("查看并处理端口的防火墙规则", "firewall")]
        if api.installed("portbw"):
            choices.append(("查看并处理此端口限速", "limiter"))
        if check["keep"]:
            choices.insert(0, ("保留独立规则并继续", "keep"))
        change = choose("端口有占用或残留", choices)
        if change == "keep" and confirm(f"为新节点有意保留端口 {fixed} 的独立规则？"):
            keep = True
            break
        if change == "firewall":
            firewall(api, fixed)
        elif change == "limiter":
            limiter(api, fixed)
        elif change is None:
            return
        elif change == "retry":
            fixed = integer(api, "监听端口（留空自动分配）", 1, 65535, optional=True)
    env = {"D": spec["duration"], "IP_LIMIT": spec["ip_limit"], "IP_STICKY_SECONDS": spec["sticky"]}
    if keep:
        env["JIESHU_KEEP_PORT_RULES"] = "1"
    if spec["quota"]:
        env["PQ_GIB"] = spec["quota"]
    if spec["kind"] == "socks5":
        args = ["socks5", "add"]
        if operation == "new" and confirm("自定义连接限制？默认用户并发及新建速率关闭，节点最大 512"):
            spec["limits"] = edit_connections(api)
        if "limits" in spec:
            args += limit_flags(spec["limits"])
        if fixed:
            args += ["--port", fixed]
        if confirm("指定 SOCKS5 公网地址和端口映射？"):
            args += ["--host", public_host(api, field("公网域名或 IPv4")),
                     "--public-port", integer(api, "公网映射端口", 1, 65535)]
        api.run(*args, env=env)
    else:
        env["IP_VERSION"] = spec["family"]
        if fixed:
            env.update(PORT_START=fixed, PORT_END=fixed)
        env["LANDING"] = "nat" if spec["kind"] == "wg" else "local"
        api.run("hy2_mktemp.sh", env=env)
    if operation == "new":
        name = field("保存为模板的名称（留空跳过）")
        if name:
            if len(name) > 48 or not name.isprintable():
                print("节点已创建。模板名称需为不超过 48 个可显示字符。")
                return False
            with api.deployment_lock():
                templates = api.read(path)
                if name not in templates or confirm(f"覆盖模板 {name}？"):
                    templates[name] = spec if spec["kind"] == "socks5" else dict(
                        LANDING=env["LANDING"], D=spec["duration"], PQ_GIB=spec["quota"],
                        IP_LIMIT=spec["ip_limit"], IP_STICKY_SECONDS=spec["sticky"], IP_VERSION=spec["family"])
                    api.save(path, templates)
    return False


@contextmanager
def node_lock(name="temp"):
    directory = Path("/run/hy2")
    directory.mkdir(mode=0o755, exist_ok=True)
    fd = os.open(directory / f"{name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def renew(api, node, seconds):
    with node_lock(), node_lock("quota"):
        meta = DATA["check_hy2_identity"](api, node)
        expires = int(meta["EXPIRE_EPOCH"])
        if expires <= int(time.time()):
            raise ValueError("节点已到期。")
        new_expiry = expires + int(seconds)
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
            if quota_data.get("OWNER_KIND") != "temp" or quota_data.get("OWNER_TAG") != node["id"]:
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


HELPER = runpy.run_path(str(SOURCE / "jieshu-portstate.py"))
GUARD = runpy.run_path(str(SOURCE / "hy2-guard.py"))


def scope(api, p, family, target, selected, *, addresses=(), creating=False, remove=False, batch=False):
    native = bool(target and target["kind"] == "hy2")
    token = (target["instance"] if target else None)
    if target and not HELPER["valid_id"](token):
        raise api.Failure("无法核对节点身份")
    if native and family == "limit":
        token = target["meta"].get("PORTBW_OWNER")
        if "PORTBW_OWNER" in target["meta"] and not HELPER["valid_id"](token):
            raise api.Failure("PORTBW_OWNER 归属异常")
    try:
        rows, data, version = HELPER["snapshot"](p, family)
        if family != "limit":
            state = GUARD["load"]()
            key = {"white":"allow", "pause":"pause", "black":"ban"}[family] + ":" + p
            native_rows = {k[len(key)+1:] or "*": state.get("owners", {}).get(k, "-")
                           for k in GUARD["rule_keys"](state) if k == key or k.startswith(key + ":")}
            if native_rows and rows:
                raise api.Failure("同端口同时存在 HY2 与通用规则，保留待核查")
            if native_rows or (native and not rows):
                family = "guard"
                rows, version = native_rows, GUARD["version"](state)
    except (RuntimeError, KeyError, TypeError, GUARD["GuardError"], subprocess.SubprocessError) as exc:
        raise api.Failure(f"端口 {p} 无法核对规则：{exc}") from exc
    if "!" in rows.values():
        raise api.Failure("运行与持久化归属不一致或标记异常")
    if addresses:
        if family != "guard" and any(":" in a for a in addresses):
            raise api.Failure("通用黑名单仅支持 IPv4")
        requested = set(addresses if family == "guard" else (a.removesuffix("/32") for a in addresses))
        rows = {a:v for a,v in rows.items() if a in requested}
        if creating and rows:
            raise api.Failure("指定黑名单已存在，禁止重复添加")
        if remove and set(rows) != requested:
            raise api.Failure("部分地址未登记")
    if remove and not rows:
        raise api.Failure("没有可解除的规则")
    owners = {"-" if v == "legacy" else v for v in rows.values()}
    if len(owners) > 1:
        raise api.Failure("黑名单混合归属，请按归属分组移出")
    if family == "guard" and not native and owners != {"-"}:
        raise api.Failure("原 HY2 实例已失配")
    if owners and owners != {"-"} and owners != {token}:
        raise api.Failure("归属已失配，拒绝接管")
    bound = owners != {"-"} if owners else bool(target)
    if selected and target and not target["main"] and not bound:
        raise api.Failure("已有独立端口规则，请从主菜单处理")
    if family == "black" and native and creating and not owners:
        raise api.Failure("此端口已有通用黑名单，请先核对归属")
    if not owners and target and not target["main"] and not selected:
        answer = field(f"端口 {p} · {target['label']}  1. 节点专属（随节点清理）  2. 独立端口（长期保留）  0. 返回", "1")
        if answer not in ("1", "2"):
            raise api.Failure("已取消")
        bound = answer == "1"
    if family == "guard" and native and target["main"] and not owners:
        bound = False  # Permanent HY2 UDP rules historically have no instance tag.
    if not batch:
        print(f"端口 {p} · " + ("节点专属" if bound else "独立端口") +
              (f" · {len(rows)} 条" if rows else " · 新建"))
    if family == "guard":
        plan = {"HY2_GUARD_OWNER": token if bound else "-", "HY2_GUARD_VERSION":version}
        if native and target["main"]:
            other, kind, pending = HELPER["principal"](int(p))
            if other != "-" and (kind != "主节点" or pending):
                raise api.Failure("端口同时存在其他受管实例")
            plan["HY2_PEER"] = other
        return plan, state
    if native and family == "limit":
        return {"JIESHU_EXPECT_POLICY":json.dumps(data), "HY2_SCOPE":"node" if bound else "port"}, data
    return {"JIESHU_FAMILY":family,"JIESHU_TARGET":token if bound else "-", "JIESHU_VERSION":version}, data


def recheck(api, p, target):
    if target and target["kind"] == "hy2":
        current = DATA["check_hy2_identity"](api, target)
        if not target["main"] and (current.get("DELETE_PENDING") == "1" or
                (DATA["integer"](current.get("EXPIRE_EPOCH")) or 0) <= int(time.time())):
            raise api.Failure("节点已到期或待清理")
        return current
    if any(n["port"] == p for n in DATA["hy2_records"](api)):
        raise api.Failure("端口已分配给 HY2 节点，请重新查询")


def dispatch(api, p, target, env, operation, addresses=()):
    with node_lock():
        recheck(api, p, target)
        socks = target and target["kind"] == "socks5"
        expected = target["instance"] if socks else "-"
        if "HY2_GUARD_OWNER" in env:
            if not api.installed("guard") or Path("/usr/local/sbin/hy2-guard").read_bytes() != (SOURCE / "hy2-guard.py").read_bytes():
                raise api.Failure("请先安装或升级 HY2 访问限制组件")
            action = {"pause":"pause", "unpause":"resume", "black-add":"ban", "black-del":"unban",
                      "black-clear":"clear", "white-set":"allow", "white-del":"unallow"}[operation]
            with HELPER["locked"]():
                if HELPER["identity_at"](int(p), allow_unmanaged=True) != env.get("HY2_PEER", expected):
                    raise api.Failure("端口实例已变化")
                family = "pause" if operation in ("pause", "unpause") else operation.split("-")[0]
                if HELPER["snapshot"](p, family)[0]:
                    raise api.Failure("通用规则已变化，请重新核查")
                api.run("hy2-guard", action, p, *addresses, env=env)
        else:
            helper = (sys.executable, "-I", SOURCE / "jieshu-portstate.py")
            if env["JIESHU_TARGET"] != "-" and operation == "pause":
                api.run(*helper, "pause", p, expected, env=env)
            else:
                api.run(*helper, "manage", p, expected, "bash", SOURCE / FIREWALL_SCRIPT, operation, env=env)


def check_tbf(api):
    installed = Path("/usr/local/sbin/portbw").resolve()
    if installed == Path("/usr/local/lib/portbw/portbw.py"):
        raise api.Failure("旧版常驻 portbw 请使用独立命令管理")
    if (installed == Path("/usr/local/lib/portbw-tbf/portbw.py")
            and installed.read_bytes() != (SOURCE / "portbw.py").read_bytes()):
        raise api.Failure("当前 TBF 版本与菜单不一致，请先完成安全升级")


def apply_limit(api, p, target, args, env):
    if target and target["kind"] == "hy2":
        owned_command(api, target, *args, env=env)
    else:
        check_tbf(api)
        with node_lock():
            recheck(api, p, target)
            api.run(sys.executable, "-I", SOURCE / "jieshu-portstate.py", "manage", p,
                    target["instance"] if target else "-", *args, env=env)


def clear_group(api, ports, family):
    plans = {}
    for p in sorted(set(ports), key=int):
        target, _ = access_target(api, p)
        env, data = scope(api, p, family, target, False, remove=True, batch=True)
        plans[p] = (target, env, data)
    if not plans:
        return
    independent = [p for p, (_, env, _) in plans.items() if env.get("HY2_SCOPE") == "port" or
                   env.get("JIESHU_TARGET", env.get("HY2_GUARD_OWNER")) == "-"]
    print(f"节点专属 {len(plans)-len(independent)}，独立端口 {len(independent)}：" + "、".join(independent))
    if field("解除以下端口 " + "、".join(plans) + "，输入 全部 确认") != "全部":
        return
    previous = None
    for p, (target, env, data) in plans.items():
        if family == "limit":
            apply_limit(api, p, target, ("portbw", "del", p), env)
        else:
            if "HY2_GUARD_VERSION" in env:
                if previous is None:
                    previous = data
                env["HY2_GUARD_VERSION"] = GUARD["version"](previous)
                previous = GUARD["mutate"](previous, int(p), "unallow", [], env["HY2_GUARD_OWNER"])
            dispatch(api, p, target, dict(env, PORT=p, P=p), "white-del")
        print(f"已解除端口 {p}")


def node_policy(api, node, *arguments, remove=False, landing=None, env=None):
    p = node["port"]
    with node_lock():
        current = DATA["check_hy2_identity"](api, node)
        if landing is not None and current.get("LANDING") != landing:
            raise api.Failure("节点类型已变化，请重新选择。")
        if not node["main"] and (DATA["integer"](current.get("EXPIRE_EPOCH")) or 0) <= int(time.time()):
            raise api.Failure("节点已到期，请等待自动清理。")
        owner = current.get("PORTBW_OWNER")
        if "PORTBW_OWNER" in current and not HELPER["valid_id"](owner):
            raise api.Failure("PORTBW_OWNER 标记异常")
        if owner != node["meta"].get("PORTBW_OWNER") or current.get("DELETE_PENDING") == "1":
            raise api.Failure("限速归属已变化或节点待清理")
        options = dict(env or {})
        independent = options.pop("HY2_SCOPE", "node") == "port"
        with HELPER["locked"]():
            if HELPER["identity_at"](int(p), allow_unmanaged=True) != "-":
                raise api.Failure("其他服务同时占用此端口")
            old = HELPER["read_policies"]().get(p)
            added = None
            if independent:
                if old is not None and HELPER["policy_owner"](old) != "-":
                    raise api.Failure("不是独立限速")
            else:
                if old is not None and HELPER["policy_owner"](old) != owner:
                    raise api.Failure("已有独立限速或归属失配")
                if not owner:
                    if remove or arguments[:2] == ("auto", "off"):
                        raise ValueError("本节点没有登记的限速策略。")
                    owner = secrets.token_hex(16)
                    data = node["path"].read_bytes()
                    added = data.rstrip(b"\n") + f"\nPORTBW_OWNER={owner}\n".encode()
                    api.atomic(node["path"], added)
                    node["meta"]["PORTBW_OWNER"] = owner
                options["JIESHU_RULE_OWNER"] = owner
            options.setdefault("JIESHU_EXPECT_POLICY", json.dumps(old))
            try:
                api.run("portbw", *arguments, env=options)
            except (api.Failure, OSError, subprocess.SubprocessError):
                # A committed policy must never lose its cleanup token.
                if added and p not in HELPER["read_policies"]() and node["path"].read_bytes() == added:
                    api.atomic(node["path"], data)
                    node["meta"].pop("PORTBW_OWNER")
                raise
        api.run("logger", "-t", "hy2-portbw", f"port={p} action={arguments[:2] or ('delete',)}",
                check=False)


POLICY = "/usr/local/lib/jieshu-portstate.py"


def access_target(api, port, node=None):
    matches = [n for _, n in node_rows(api) if n["port"] == port]
    if len(matches) > 1:
        raise api.Failure("本机端口存在多个节点，无法安全确认归属")
    if node is not None:
        if not matches or matches[0]["instance"] != node["instance"]:
            raise api.Failure("节点实例已变化")
        return matches[0], True
    return (matches[0], True) if matches else (None, False)


def owned_command(api, node, *args, env=None, landing=None):
    if args[0] == "portbw":
        check_tbf(api)
    if node["kind"] == "hy2":
        node_policy(api, node, *args[1:], remove=args[1] == "del", landing=landing, env=env)
    else:
        instance = node.get("instance")
        if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
            raise api.Failure("无法确认所选节点实例。")
        with node_lock():
            recheck(api, node["port"], node)
            api.run(sys.executable, "-I", SOURCE / "jieshu-portstate.py", "manage", node["port"], instance, *args, env=env)


def independent_limit(api, port, *args):
    # Keep the HY2 creation lock while the shared helper checks SOCKS5 and
    # executes the command under its port lock.
    with node_lock():
        if any(n["port"] == port for n in DATA["hy2_records"](api)):
            raise api.Failure("端口对应的节点实例已变更，请重新选择。")
        api.run(sys.executable, "-I", SOURCE / "jieshu-portstate.py", "manage", port, "-", *args)


def firewall(api, selected_port=None, *, node=None):
    rows = [("查看端口封禁", "pause-list"), ("查看来源黑名单", "black-list"),
            ("查看来源白名单", "white-list"), ("封禁端口", "pause"), ("恢复端口", "unpause"),
            ("加入黑名单", "black-add"), ("移出黑名单", "black-del"), ("清空端口黑名单", "black-clear"),
            ("添加或替换端口白名单", "white-set"), ("解除端口白名单", "white-del")]
    if selected_port is None:
        if api.installed("socks5"):
            rows.append(("从 SOCKS5 成功访问历史创建白名单", "white-history"))
        rows.append(("批量解除全部来源白名单", "white-clear"))
    labels = {action: label for label, action in rows}
    submenu(api, "访问限制" + (" · 节点专属" if node and not node["main"] else ""), rows,
            lambda op: firewall_action(api, op, labels[op], selected_port, node))


def clear_whitelists(api):
    report = api.script(FIREWALL_SCRIPT, "white-list", capture=True)
    extra = VIEWS["hy2_firewall_rows"](api, "white-list")
    VIEWS["whitelist_view"](report, extra=extra)
    socks = list(dict.fromkeys(re.findall(r"(?m)^【端口 (\d+)】", report)))
    udp = DATA["guard_state"](api)
    if udp is None:
        raise api.Failure("无法读取 HY2 白名单配置。")
    clear_group(api, [*socks, *udp["allowed"]], "white")


def firewall_action(api, operation, label, selected_port, node):
    if operation == "white-clear":
        clear_whitelists(api)
        return
    if operation == "white-history":
        runpy.run_path(str(SOURCE / "hy2-socks-history.py"))["menu"](api, integer, confirm, VIEWS)
        return
    if operation.endswith("-list"):
        extra = VIEWS["hy2_firewall_rows"](api, operation)
        if operation == "white-list":
            VIEWS["whitelist_view"](api.script(FIREWALL_SCRIPT, operation, capture=True), selected_port, extra=extra)
        else:
            VIEWS["blacklist_view" if operation == "black-list" else "pause_view"](api, selected_port, extra=extra)
        return
    p = selected_port or integer(api, "本机监听端口（请核对，尤其是 SSH 端口）", 1, 65535)
    target, managed = access_target(api, p, node)
    if managed and target is None:
        return
    hy2 = target and target["kind"] == "hy2"
    env = {"PORT": p, "P": p}
    addresses = []
    if operation in ("black-add", "black-del"):
        addresses = field("来源 IP 或规范 CIDR，多个用空格分隔").split()
        if not addresses:
            raise api.Failure("至少输入一个来源地址。")
        # scope selects the actual backend, including independent HY2 bans after expiry.
        addresses = [str(ipaddress.ip_network(item)) for item in addresses]
        env["IPS"] = " ".join(addresses)
    if operation == "white-set":
        protocols = [("TCP", "tcp"), ("UDP", "udp"), ("TCP 和 UDP", "both")]
        proto = choose("协议范围", protocols[1:2] if hy2 else protocols)
        if not proto:
            return
        v4 = field("允许的 IPv4 列表，空格分隔；留空拦截非回环 IPv4").split()
        v6 = field("允许的 IPv6 列表，空格分隔；留空拦截非回环 IPv6").split()
        if not (v4 or v6):
            raise api.Failure("至少输入一个放行地址。")
        ips4, ips6 = [str(ipaddress.IPv4Address(item)) for item in v4], [str(ipaddress.IPv6Address(item)) for item in v6]
        addresses = [*ips4, *ips6]
        env.update(PROTO=proto, IPS4=" ".join(ips4), IPS6=" ".join(ips6))
    family = "pause" if operation in ("pause", "unpause") else operation.split("-")[0]
    plan, _ = scope(api, p, family, target, node is not None, addresses=addresses if family == "black" else (),
                    creating=operation == "black-add", remove=operation in ("unpause", "black-del", "black-clear", "white-del"))
    if confirm(f"{label}，目标本机端口 {p}，继续？"):
        dispatch(api, p, target, dict(env, **plan), operation, addresses)


def auto_limit_options(api, *, previous=None):
    parameters = (
        ("up", "基础上传 Mbps", "50"), ("down", "基础下载 Mbps", "50"),
        ("trigger", "触发阈值百分比", "80"), ("after", "触发时长（秒填 s，分钟填 m）", "60s"),
        ("auto-up", "降档上传 Mbps", "20"), ("auto-down", "降档下载 Mbps", "20"),
        ("hold", "保护时长（如 120s）", "120s"), ("cooldown", "冷却时长（如 0s）", "0s"),
    )
    if previous and previous.get("auto"):
        auto = previous["auto"]
        values = {d: f"{previous['base'][d]/1e6:.6f}".rstrip("0").rstrip(".") for d in ("up", "down")}
        values.update({"auto-"+d: f"{auto['limit'][d]/1e6:.6f}".rstrip("0").rstrip(".") for d in ("up", "down")})
        values.update({key: f"{auto[key]}s" for key in ("after", "hold", "cooldown")})
        values["trigger"] = f"{auto['trigger_bp']/100:g}"
        return {key: field(label, values[key]) for key, label, _ in parameters}
    print("默认：基础 ↑50 ↓50 Mbps，80% 累计 60 秒，降至 ↑20 ↓20 Mbps，保护 120 秒，冷却 0 秒。")
    profile = choose("自动限速参数", [("使用默认值", "default"), ("自定义", "custom")])
    if not profile:
        return None
    options = {}
    for flag, label, default in parameters:
        options[flag] = field(label, default) if profile == "custom" else default
    return options


def auto_limit_args(options):
    return [part for flag, value in options.items() for part in (f"--{flag}", value)]


def limit_history(api, port=None):
    submenu(api, "查询时段", [("最近 24 小时", "recent"), ("全部留存日志", "all")],
            lambda scope: limit_history_query(api, port, scope))


def limit_history_query(api, port, scope):
    args = ["journalctl", "--no-pager", "-u", "portbw-tbf.service", "-o", "json", "--output-fields=MESSAGE"]
    if scope == "recent":
        args.append("--since=24 hours ago")
    log = api.run(*args, capture=True, env={"TZ": "Asia/Shanghai"})
    event = re.compile(rf"^{port or '[0-9]{1,5}'} (?:up|down): ")
    beijing = timezone(timedelta(hours=8))
    found = False
    for line in log.splitlines():
        entry = json.loads(line)
        message = entry.get("MESSAGE")
        if isinstance(message, str) and event.match(message):
            timestamp = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000, beijing)
            print(f"{timestamp.isoformat(timespec='seconds')} {message}")
            found = True
    if not found:
        print("暂无限速历史记录。")


def live_limit(api, port, view):
    print("实时刷新当前速率、采样和计时，按 Ctrl+C 返回。")
    try:
        while True:
            print(time.strftime("%H:%M:%S"))
            if not view(api, port, detailed=True):
                return
            time.sleep(2)
    except KeyboardInterrupt:
        print()


BATCH_LIMIT_TYPES = {"wg": " WG-NAT 临时节点", "hy2": "普通 HY2 临时节点", "socks5": " SOCKS5 节点"}


def batch_limit(api):
    while True:
        print("\n—— 批量端口限速 ——")
        for number, name in enumerate(BATCH_LIMIT_TYPES.values(), 1):
            print(f"  {number}. 为全部{name}设置自动限速")
        print("  4. 解除本机全部端口限速\n  5. 返回")
        action = choose_number([*BATCH_LIMIT_TYPES, "clear", None])
        if action is None:
            return
        try:
            batch_limit_action(api, action)
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError, HELPER["PortError"], GUARD["GuardError"]) as error:
            print(f"未完成：{error}")


def select_batch_targets(targets, before, policy_owner):
    fresh, owned, independent, unknown = [], [], [], []
    for node in targets:
        p = node["port"]
        if p not in before:
            fresh.append(node)
            continue
        owner = policy_owner(before[p])
        expected = node["meta"].get("PORTBW_OWNER") if node["kind"] == "hy2" else node.get("instance")
        if owner == "-":
            independent.append(p)
        elif owner == expected and re.fullmatch("[0-9a-f]{32}", owner or ""):
            owned.append(node)
        else:
            unknown.append(p)
    print(f"未限速 {len(fresh)}，已有专属 {len(owned)}，跳过独立 {len(independent)}，跳过异常 {len(unknown)}")
    for label, group in (("独立", independent), ("异常", unknown)):
        if group:
            print(label + "端口：" + "、".join(map(str, group)))
    if not owned:
        return fresh
    print("已有专属端口：" + "、".join(str(n["port"]) for n in owned))
    mode = choose("批量范围", [("仅设置未限速节点（推荐）", "new"),
                              ("同时替换已有专属限速（含自定义）", "replace")])
    return fresh + owned if mode == "replace" else fresh if mode == "new" else []


def batch_limit_action(api, action):
    if action == "clear":
        clear_group(api, HELPER["read_policies"](), "limit")
        return
    landing = {"wg": "nat", "hy2": "local"}.get(action)
    nodes = [node for _, node in node_rows(api)]
    targets = [node for node in nodes if not node["main"] and (
        node["kind"] == "socks5" if action == "socks5" else
        node["kind"] == "hy2" and node["meta"].get("LANDING") == landing
    )]
    protected = {22, 443}
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if len(connection) == 4 and connection[-1].isdigit():
        protected.add(int(connection[-1]))
    ports = [int(n["port"]) for n in targets]
    port_counts = Counter(int(node["port"]) for node in nodes)
    if protected.intersection(ports) or any(port_counts[port] > 1 for port in ports):
        raise api.Failure("此批次含受保护端口或重复端口，未应用。")
    if not targets:
        print(f"没有可选的{BATCH_LIMIT_TYPES[action]}。")
        return
    before = HELPER["read_policies"]()
    targets = select_batch_targets(targets, before, HELPER["policy_owner"])
    if not targets:
        print("没有可应用的端口，未修改。")
        return
    ports = [int(n["port"]) for n in targets]
    options = auto_limit_options(api)
    if options is None or not confirm("为以下端口设置自动限速（参数变化时重设计时）？"
                                          + "、".join(map(str, sorted(ports)))):
        return
    args = auto_limit_args(options)
    applied = 0
    for n in targets:
        try:
            owned_command(api, n, "portbw", "auto", "set", n["port"], *args, landing=landing,
                          env={"JIESHU_EXPECT_POLICY": json.dumps(before.get(n["port"]))})
            applied += 1
        except (api.Failure, OSError, subprocess.SubprocessError) as error:
            print(f"端口 {n['port']} 未更新：{error}")
    print(f"已更新 {applied} 个端口，未更新 {len(ports) - applied} 个。")


def limiter(api, selected_port=None, *, node=None):
    actions = [("查看现有限速", "report"), ("查看限速历史", "logs"),
               ("查看自动限速状态", "auto-status"), ("实时查看采样和保护倒计时", "live"),
               ("设置静态限速", "set"), ("修改上传限速", "up"), ("修改下载限速", "down"),
               ("启用自动限速", "auto"), ("关闭自动限速", "off"), ("取消此端口限速", "del")]
    if not selected_port:
        actions.extend((("核查全部限速的内核规则", "audit"), ("批量限速", "batch")))
    submenu(api, "端口限速" + (" · 节点专属" if node and not node["main"] else ""), actions,
            lambda action: limit_action(api, action, selected_port, node))


def limit_action(api, action, selected_port, node):
    if action in ("report", "audit", "auto-status", "live"):
        view = VIEWS["limit_view"]
        if action == "audit":
            view(api, audit=True)
        elif action == "report":
            view(api, selected_port)
        else:
            port = selected_port or integer(api, "限制的本机端口", 1, 65535)
            if action == "live":
                live_limit(api, port, view)
            else:
                view(api, port, detailed=True)
        return
    if action == "logs":
        port = selected_port or integer(api, "输入本机端口（留空查询全部）", 1, 65535, optional=True)
        limit_history(api, port)
        return
    if action == "batch":
        batch_limit(api)
        return
    p = selected_port or integer(api, "限制的本机端口", 1, 65535)
    target, managed = access_target(api, p, node)
    if managed and target is None:
        return
    env, previous = scope(api, p, "limit", target, node is not None, remove=action in ("off", "del"))
    if previous and previous.get("auto"):
        if action == "set" and not confirm("设置静态限速将关闭现有自动模式，继续？"):
            return
        if action in ("up", "down"):
            print("仅修改基础速度，保留自动参数及保护、冷却截止时间。")
    if action in ("set", "auto", "up", "down"):
        if action == "set":
            args = ["portbw", "set", p, decimal(api, "上传 Mbps"), decimal(api, "下载 Mbps")]
        elif action in ("up", "down"):
            args = ["portbw", action, p, decimal(api, "上传 Mbps" if action == "up" else "下载 Mbps")]
        else:
            options = auto_limit_options(api, previous=previous)
            if options is None:
                return
            args = ["portbw", "auto", "set", p, *auto_limit_args(options)]
    elif confirm(f"调整端口 {p} 的限速？"):
        args = ["portbw", "auto", "off", p] if action == "off" else ["portbw", "del", p]
    else:
        return
    apply_limit(api, p, target, args, env)


def find_port(api, value, rows=None):
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise api.Failure("请输入 1 到 65535 的端口号")
    port = str(int(value))
    rows = node_rows(api) if rows is None else rows
    candidates = [(label, n) for label,n in rows if port in (n["port"],n.get("public",n["port"]))]
    if not candidates:
        print(f"未找到端口 {port} 对应的节点")
        return None
    if len(candidates) == 1:
        return candidates[0][1]
    return choose("此端口匹配多个节点，请核对本机和公网端口",
                  [(f"{label} · 公网 {n.get('public', n['port'])}", n) for label,n in candidates])


def manage_node(api, node):
    while node:
        try:
            if not node_action(api, node):
                return
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError, HELPER["PortError"], GUARD["GuardError"]) as error:
            print(f"未完成：{error}")


LIMIT_FIELDS = (("connections", "用户并发（0 关闭）", 0, 2048),
                ("connection_rate", "每60秒新建连接（0 关闭）", 0, 4095),
                ("maxconn", "节点最大连接数", 1, 4096))


def limit_flags(values):
    return ["--connections", str(values["connections"]), "--rate", str(values["connection_rate"]),
            "--maxconn", str(values["maxconn"])]


def edit_connections(api, previous=None):
    values = dict(previous or {"connections": 0, "connection_rate": 0, "maxconn": 512})
    for k, label, low, high in LIMIT_FIELDS:
        values[k] = int(integer(api, label, low, high, default=str(values[k])))
    if values["connections"] > values["maxconn"]:
        raise api.Failure("用户并发不能高于节点最大连接数")
    return values


def connection_limits(api, execute, ref, confirm_change):
    data = json.loads(execute("socks5", "limits", ref, capture=True))
    old = {k: data[k] for k, *_ in LIMIT_FIELDS}
    def summary(values):
        return " / ".join(str(values[k] or "关闭") for k, *_ in LIMIT_FIELDS)
    print("配置值（用户并发 / 每60秒新建 / 节点最大）：" + summary(old))
    if data["pending"] or data["override"]:
        print("有待恢复事务或服务覆盖，实际限制可能不同，请先核实。")
        return
    mode = choose("连接限制", [("修改参数（回车保留原值）", "edit"), ("恢复默认：关闭 / 关闭 / 512", "reset")])
    if not mode:
        return
    new = edit_connections(api, old) if mode == "edit" else dict(connections=0, connection_rate=0, maxconn=512)
    if new == old:
        print("配置未变，无需重启。")
        return
    if confirm_change(f"{summary(old)} → {summary(new)}，仅重启此运行中的节点并断开现有连接，确认？"):
        execute("socks5", "limits-set", ref, *limit_flags(new), "--confirm",
                env={"JIESHU_EXPECT_LIMITS": json.dumps(old)})


def node_action(api, node):
    p, name, socks = node["port"], node["id"], node["kind"] == "socks5"
    owner = node.get("instance")
    ref = p if socks and name.isdecimal() else name
    scope = {"JIESHU_EXPECT_INSTANCE": owner} if socks and owner else {}

    def execute(*args, env=None, **kwargs):
        if not socks and args[0] in ("pq_add.sh", "pq_del.sh", "pq_keepcycle.sh", "ip_set.sh", "ip_del.sh"):
            DATA["check_hy2_identity"](api, node)
            if not node["main"] and args[0].startswith("pq_"):
                scope["HY2_EXPECT_INSTANCE"] = owner
        return api.run(*args, env={**(env or {}), **scope}, **kwargs)

    actions = [("查看详情", "show"), ("查看连接链接", "link"),
               ("设置总配额并清零", "quota"), ("取消配额", "quota-del"),
               ("查询 IP 限制或占位", "ips"), ("设置 IP 限制", "ip-set"),
               ("取消 IP 限制", "ip-del"),
               ("查看当前 TCP 连接" if socks else "查看当前 UDP 监听", "connections"), ("查看节点运行日志", "logs"),
               ("访问限制", "firewall")]
    if api.installed("socks5" if socks else "traffic"):
        actions.append(("每日流量", "traffic"))
    if socks or api.installed("abuse"):
        actions.append(("滥用 / 访问审计", "audit"))
    if api.installed("portbw"):
        actions.append(("端口限速", "limit"))
    if not node["main"]:
        actions.extend([("延长有效期", "renew"), ("仅清零已用流量", "quota-clear"),
                        ("修改本期剩余流量", "quota-remaining"), ("删除节点", "delete")])
        if not socks:
            actions.append(("重设总配额并保留周期", "quota-reset"))
    if socks:
        actions.append(("SOCKS5 连接限制", "limits"))
    action = choose(f"管理 {name} · {p}", actions)
    if action is None:
        return False
    if socks:
        current = next((n for n in DATA["socks_records"](api) if n.get("id") == name), None)
        if not owner or current is None or current.get("instance") != owner:
            print("节点实例已变化，请从总览重新选择。")
            return False
    else:
        DATA["check_hy2_identity"](api, node)
    if action == "limits":
        connection_limits(api, execute, ref, confirm)
    elif action == "connections":
        if socks:
            report = execute("ss", "-Htn", "state", "established", f"( sport = :{p} )", capture=True)
            VIEWS["tcp_connections"](report, p)
        else:
            report = execute("ss", "-Hlun", f"( sport = :{p} )", capture=True)
            VIEWS["udp_listeners"](report, p)
    elif action == "logs":
        unit = node["unit"]
        count = integer(api, "最近日志行数", 1, 1000, default="80")
        execute("journalctl", "--no-pager", "-u", unit, "-n", count, "-o", "short-iso", env={"TZ": "Asia/Shanghai"})
    elif action == "show":
        if socks:
            result = execute("socks5", "show", ref, capture=True, check=False)
        else:
            result = execute("hy2_audit.sh", "--tsv", *(("--tag", name) if not node["main"] else ()),
                             capture=True, check=False)
        VIEWS["node_detail"](node, result)
    elif action == "link":
        if socks:
            execute("socks5", "link", ref)
        else:
            path = MAIN_LINK if node["main"] else node["path"].with_suffix(".url")
            print(path.read_text(encoding="utf-8").strip())
    elif action == "ips":
        if socks:
            execute("socks5", "ip-show", ref)
        else:
            execute("hy2_audit.sh", "--occupancy", p)
    elif action == "ip-set":
        limit = integer(api, "最大来源 IP 数量", 1)
        sticky = integer(api, "占位秒数", 1, default="120")
        execute(*(["socks5", "ip-set", ref, limit, sticky] if socks else ["ip_set.sh", p, limit, sticky]))
    elif action == "ip-del":
        if confirm(f"解除 {name} 的来源 IP 数量限制？"):
            execute(*(["socks5", "ip-del", ref] if socks else ["ip_del.sh", p]))
    elif action == "quota":
        amount = decimal(api, "配额 GiB")
        if confirm(f"设置 {name} 的配额为 {amount} GiB；原命令可能重置当前用量。继续？"):
            execute(*(["socks5", "pq-set", ref, amount, "--confirm-reset"] if socks else ["pq_add.sh", p, amount]))
    elif action == "quota-del":
        if confirm(f"解除 {name} 的配额并清除本期配额状态？"):
            execute(*(["socks5", "pq-del", ref] if socks else ["pq_del.sh", p]))
    elif action == "renew":
        unit = choose("续期时长单位", [("分钟", 60), ("小时", 3600), ("天", 86400)])
        if unit:
            seconds = str(int(integer(api, "延长时长", 1, 2147483647 // unit)) * unit)
            if confirm(f"从端口 {p} 的原到期时间延长 {seconds} 秒？运行中的目标节点可能短暂断开。"):
                if socks:
                    execute("socks5", "renew", ref, seconds, "--confirm")
                else:
                    renew(api, node, seconds)
    elif action in ("quota-reset", "quota-remaining", "quota-clear"):
        value = "" if action == "quota-clear" else decimal(
            api, "重置后配额 GiB" if action == "quota-reset" else "本期剩余 GiB")
        if confirm(f"为端口 {p} 执行此次配额变更？原周期与每日真实流量记录保留。"):
            if socks:
                execute("socks5", "pq-clear" if action == "quota-clear" else "pq-remaining", ref,
                        *([value] if value else []), "--confirm-reset")
            else:
                if action == "quota-clear":
                    quota = fields(ROOT / "quota" / f"{p}.env")
                    value = DATA["integer"](quota.get("ORIGINAL_LIMIT_BYTES"))
                    if not value:
                        raise api.Failure("此节点没有可清零的配额。")
                    with localcontext() as context:
                        context.prec = 64
                        value = str(Decimal(value) / Decimal(1024 ** 3))
                args = ["pq_keepcycle.sh", p, value]
                if action == "quota-remaining":
                    args.append("--remaining")
                execute(*args)
    elif action == "audit":
        days = integer(api, "查询天数", 1, 90, default="7")
        if socks:
            def access_audit(report):
                flags = []
                if report == "access-errors":
                    count = integer(api, "错误明细条数（0 显示全部）", 0, 10000, default="50")
                    flags = ["--all"] if count == "0" else ["--limit", count]
                execute("socks5", report, p, days, *flags)
            submenu(api, "访问审计", [("访问概览", "access"), ("完整域名排行", "access-domains"),
                                  ("错误码与明细", "access-errors")], access_audit)
        else:
            execute("hy2-abuse", p, "--days", days)
    elif action == "traffic":
        def node_traffic(mode):
            execute("socks5-traffic" if socks else "hy2_traffic", "main" if node["main"] else p,
                    *(("--json",) if mode == "json" else ()))
        submenu(api, "每日流量查询", [("查看逐日明细", "table"), ("显示完整历史 JSON", "json")], node_traffic)
    elif action == "delete":
        if confirm(f"永久删除节点 {name}（端口 {p}）及其配额和 IP 限制？"):
            if socks:
                execute("socks5", "del", ref)
            else:
                delete_hy2(api, node)
            return False
    elif action == "firewall":
        firewall(api, p, node=node)
    elif action == "limit":
        limiter(api, p, node=node)
    return True


def overview(api, views):
    if not (api.MAIN.is_file() or api.installed("socks5")):
        return
    sort = "port"
    selected = "all"
    _, nodes = views["snapshot"](api)
    while True:
        items = nodes.copy()
        if selected == "soon":
            items = [n for n in items if n["ttl"] is not None and 0 < n["ttl"] <= 7*86400]
        elif selected == "quota":
            items = [n for n in items if n["left"] == 0]
        elif selected == "broken":
            items = [n for n in items if views["abnormal"](n)]
        items.sort(key=lambda n: (int(n["port"]),) if sort == "port" else
                   ((n[sort] is None), n[sort] or 0, int(n["port"])))
        views["render"](items)
        if not items:
            print("当前筛选无节点。")
        value = input("输入端口管理，S 排序，F 筛选，R 刷新，D 原版明细，0 返回: ").strip().lower()
        if value in ("", "0"):
            return
        if value == "s":
            sort = choose("排序", [("按端口", "port"), ("按有效期", "ttl"), ("按剩余流量", "left")]) or sort
        elif value == "f":
            selected = choose("筛选", [("全部", "all"), ("七天内到期", "soon"), ("配额耗尽", "quota"),
                                     ("异常", "broken")]) or selected
        elif value == "r":
            _, nodes = views["snapshot"](api)
        elif value == "d":
            for name, args, present in (("hy2", ("hy2_audit.sh",), api.MAIN.is_file()),
                                        ("socks5", ("socks5", "audit"), api.installed("socks5"))):
                if present:
                    result = api.run(*args, check=False)
                    if result.returncode:
                        print(f"{name} 原版审计发现异常或检查未完成（退出码 {result.returncode}）。")
            input("按回车返回节点总览。")
        else:
            try:
                node = find_port(api, value, rows=node_rows(api, records=nodes))
            except api.Failure as error:
                print(f"未完成：{error}")
                continue
            if node:
                manage_node(api, node)
                _, nodes = views["snapshot"](api)


def delete_hy2(api, node):
    with node_lock():
        DATA["check_hy2_identity"](api, node)
        api.run("hy2_cleanup_one.sh", node["id"], env={"FORCE": "1", "HY2_TEMP_LOCK_HELD": "1"})


def node_batches(api, views):
    submenu(api, "批量操作与待清理节点", [("查看并重试待清理节点", "retry"),
                                      ("清空全部 HY2 临时节点", "hy2"),
                                      ("清空全部 SOCKS5 节点", "socks5")],
            lambda action: node_batch_action(api, views, action))


def node_batch_action(api, views, action):
    rows = node_rows(api)
    if action == "retry":
        _, nodes = views["snapshot"](api, check_wg=False)
        by_id = {(n["kind"], n["id"]): n for _, n in rows}
        pending = [by_id[(n["kind"], n["id"])] for n in nodes if n["deleting"] and (n["kind"], n["id"]) in by_id]
        selection = choose("待清理端口", [(n["port"], n) for n in pending])
        if not selection or not confirm(f"重试永久清理端口 {selection['port']} 的原节点？"):
            return
        targets = [selection]
    else:
        targets = [n for _, n in rows if n["kind"] == action and not n["main"]]
        if not targets:
            print("当前无待删除节点")
            return
        print("将永久删除端口："+ "、".join(n["port"] for n in targets))
        if field("输入 全部 确认永久删除") != "全部":
            return
    failed = 0
    for node in targets:
        scope = {"JIESHU_EXPECT_INSTANCE": node["instance"]}
        try:
            if node["kind"] == "socks5":
                if not node["instance"]:
                    raise api.Failure("无法确认所选节点实例。")
                ref = node["port"] if node["id"].isdecimal() else node["id"]
                api.run("socks5", "del", ref, env=scope)
            else:
                delete_hy2(api, node)
        except (api.Failure, OSError, subprocess.SubprocessError) as error:
            failed += 1
            print(f"端口 {node['port']} 未删除或待恢复：{error}")
    print(f"完成 {len(targets)-failed} 个，未完成 {failed} 个。")
    return False


def wg_manage(api, views):
    interface = "wg-nat"
    actions = [("查看连接和接入服务器", "status"), ("立即尝试恢复", "reconcile"), ("查看故障日志", "logs"),
               ("暂停自动恢复", "on"), ("恢复自动维护", "off"), ("查看本机公钥", "pub"),
               ("握手、防泄漏与出网检查", "health"), ("双端登记", "pair"),
               ("编辑已有 Peer", "edit"), ("删除 Peer", "delete")]
    submenu(api, f"WireGuard 管理 · {interface}", actions,
            lambda action: wg_action(api, views, interface, action))


def wg_action(api, views, interface, action):
    if action in ("status", "edit", "delete"):
        snapshot = json.loads(api.run("jieshu-wg", "status", interface, "--json", capture=True))
        peers = snapshot["peers"]
        if action == "status":
            print(f"{interface} · 本机隧道 IP {snapshot['address']}")
            print(f"接口{'运行中' if snapshot['live'] else '未运行'} · "
                  f"自动恢复{'已暂停' if snapshot['maintenance'] else '已启用'}")
            views["render_wg"](snapshot, peers)
        else:
            views["render_wg"](snapshot, peers, numbered=True)
            if peers and (peer := choose_number(peers, prompt="输入 Peer 序号，0 返回: ")):
                wg_peer_action(api, views, snapshot, peer, action)
    elif action == "reconcile" and confirm("立即检查并尝试恢复此接口？"):
        api.run("jieshu-wg", action, interface)
    elif action == "logs":
        api.run("journalctl", "--no-pager", "-u", f"jieshu-wg-reconcile@{interface}.service", "-n", "80",
                "-o", "short-iso", env={"TZ": "Asia/Shanghai"})
    elif action in ("on", "off"):
        label = "暂停自动恢复" if action == "on" else "恢复自动维护"
        if confirm(f"{interface} {label}？"):
            api.run("jieshu-wg", "maintenance", interface, action)
            print(f"{interface} 已{label}。")
    elif action == "pub":
        print(api.run("wg", "show", interface, "public-key", capture=True))
    elif action == "health":
        api.run("hy2-wg", "health", timeout=45)
    elif action == "pair":
        if api.read(api.PENDING).get("wait_wg"):
            api.resume()
            return
        name = field("NAT Peer 名称（须唯一）")
        mode = choose("连接模式", [("NAT 发起", "nat"), ("VPS 发起", "vps")])
        if mode is None:
            return
        flag, label = (("--endpoint", "VPS 公网 IPv4 或域名") if mode == "nat" else
                       ("--nat-endpoint", "NAT 公网域名或 IPv4:UDP 端口（留空由 NAT 自动检测）"))
        default = fields(api.MAIN).get("HY_DOMAIN", "") if mode == "nat" else ""
        endpoint = field(label, default)
        if mode == "nat" and not endpoint:
            raise api.Failure("请输入 VPS 公网 IPv4 或域名。")
        api.run("hy2-wg", "pair", name, *([flag, endpoint] if endpoint else []))


def wg_peer_action(api, views, snapshot, peer, action):
    name = "NAT 网关"
    if action == "delete":
        print("将删除以下接入服务器")
        views["render_wg"](snapshot, [peer])
        if confirm(f"删除 {name}（{peer['allowed']}）？该 VPS 的 WG-NAT 节点将失去出口。"):
            api.run("hy2-wg", "delete", peer["key"])
            print(f"已删除 {name}（{peer['allowed']}）。")
    else:
        print(f"正在编辑 {name}（{peer['allowed']}）")
        previous = f"{peer['host']}:{peer['port']}" if peer["host"] else "-"
        endpoint = field("NAT 域名或 IPv4:UDP 端口，NAT 主动连接填 -", previous)
        key = field("NAT 公钥（留空保留原值）") or peer["key"]
        if confirm(f"更新 {name}，保留已分配地址 {snapshot['address']}？"):
            api.run("hy2-wg", "replace", peer["key"], key, snapshot["address"], endpoint)


def subscriptions(api):
    _, nodes = VIEWS["snapshot"](api)
    links = []
    for node in nodes:
        if (node["kind"] != "hy2" or node["status"] != "运行中" or node["guard"] != "正常" or
                node["left"] == 0 or "已封禁" in node["firewall"] or
                (node["label"] == "WG-NAT" and node["wg"] != "正常")):
            continue
        path = MAIN_LINK if node["main"] else node["path"].with_suffix(".url")
        if path.is_file():
            links.extend(line for line in path.read_text(encoding="utf-8").splitlines()
                         if line.startswith(("hy2://", "hysteria2://")))
    body = "\n".join(links)
    api.atomic(ACTIVE_SUBSCRIPTION, base64.b64encode(body.encode()) + b"\n")
    return body


def core_tls(api):
    submenu(api, "Hysteria 核心与 TLS", [
        ("查看核心版本", "version"), ("查看 TLS 证书期限", "certificate"), ("明确更新核心", "update"),
    ], lambda action: core_action(api, action))


def core_action(api, action):
    if action == "version":
        api.run("hysteria", "version")
    elif action == "certificate":
        api.run("openssl", "x509", "-in", fields(api.MAIN)["TLS_CERT"], "-noout", "-subject", "-issuer", "-dates")
    elif confirm("更新 Hysteria 核心并重启受管 Hysteria 服务？"):
        api.main(["core", field("目标核心版本", "latest")])


def menu(api):
    views = VIEWS
    while True:
        try:
            options = []
            if api.MAIN.is_file() or api.installed("socks5"):
                options.extend([("全部节点", "overview"), ("按端口找节点", "manage"),
                                ("创建节点与模板", "create"), ("查询所有节点流量重置时间", "reset-time")])
            if api.MAIN.is_file():
                options.append(("导出有效 HY2 订阅", "export"))
            if api.installed("traffic") or api.installed("socks5"):
                options.append(("查看今日流量", "traffic"))
            if api.installed("guard") or api.installed("socks5"):
                options.append(("黑白名单与端口封禁", "firewall"))
            if api.installed("portbw"):
                options.append(("端口限速", "limit"))
            options.append(("一键故障诊断", "doctor"))
            if api.MAIN.is_file() or api.installed("socks5"):
                options.append(("批量操作与待清理节点", "batch"))
            if api.installed("wg"):
                options.append(("WG 出口管理", "wg"))
            options.extend([("安装或补装组件", "install"), ("状态与安装结果", "status"), ("安全更新", "update")])
            if api.MAIN.is_file():
                options.append(("Hysteria 核心与 TLS", "core-tls"))
            if api.PENDING.exists():
                options.extend([("续办安装或更新", "resume"), ("取消未完成计划", "cancel")])
            action = choose("hy2jieshu 中文管理（也可直接输入端口）", options, port_entry=True)
            if action is None:
                return
            if action == "install":
                installation(api)
            elif action == "status":
                api.status(views["render_table"])
            elif action == "update":
                api.main(["update", "--review-plan"])
            elif action == "resume":
                api.resume()
            elif action == "cancel":
                with api.deployment_lock():
                    if api.read(api.PENDING).get("working"):
                        raise api.Failure("当前组件尚未完成，请先续办。")
                    if confirm("取消计划？已安装的组件和已登记的 Peer 会保留。"):
                        api.PENDING.unlink(missing_ok=True)
            elif action == "create":
                create_node(api)
            elif action == "manage":
                while (value := field("本机或公网映射端口（0 或留空返回）")) not in ("", "0"):
                    try:
                        manage_node(api, find_port(api, value))
                    except api.Failure as error:
                        print(f"未完成：{error}")
            elif isinstance(action, tuple) and action[0] == "port":
                manage_node(api, find_port(api, action[1]))
            elif action == "overview":
                overview(api, views)
            elif action == "reset-time":
                rows = [("按端口", "port"), ("按最近重置时间", "reset"), ("只看指定端口", "selected")]
                submenu(api, "重置时间查询", rows, lambda sort: views["reset_view"](
                    api, sort, lambda: integer(api, "本机端口", 1, 65535, optional=True)))
            elif action == "doctor":
                views["diagnose"](api)
            elif action == "batch":
                node_batches(api, views)
            elif action == "export":
                subscription = subscriptions(api)
                print(f"订阅已保存至 {ACTIVE_SUBSCRIPTION}")
                if confirm("在当前终端显示订阅及连接凭据？"):
                    print(subscription or "当前没有有效节点。")
            elif action == "traffic":
                if api.installed("traffic"):
                    api.run("hy2_traffic")
                if api.installed("socks5"):
                    api.run("socks5-traffic")
            elif action == "firewall":
                firewall(api)
            elif action == "limit":
                limiter(api)
            elif action == "wg":
                wg_manage(api, views)
            elif action == "core-tls":
                core_tls(api)
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError, HELPER["PortError"], GUARD["GuardError"]) as error:
            print(f"未完成：{error}")

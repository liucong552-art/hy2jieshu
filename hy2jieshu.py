#!/usr/bin/python3 -I
"""Install and manage a pinned HY2 deployment on a fresh VPS."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request

SOURCE = Path(__file__).resolve().parent
REF = SOURCE.name
RELEASES = Path("/usr/local/lib/hy2jieshu/releases")
STATE = Path("/var/lib/hy2jieshu")
BIN = Path("/usr/local/sbin")
UNITS = Path("/etc/systemd/system")
HY2 = Path("/var/lib/hy2")
DEFAULTS = Path("/etc/default/hy2-main")
MAIN = HY2 / "main/main.env"
VERSIONS = STATE / "versions.json"
PENDING = STATE / "pending.json"
WG_RECEIPT = STATE / "wg-receipt.json"
NAT_INTENT = STATE / "nat-init.json"
WGS = Path("/etc/wireguard")
ENTRY = BIN / "hy2jieshu"
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
COMPONENTS = {
    "hy2": ("HY2 节点", ("hy2.sh",), (BIN / "hy2_mktemp.sh", BIN / "hy2_audit.sh",
            BIN / "hy2_doctor.sh", Path("/usr/local/lib/hy2/common.sh"),
            Path("/usr/local/lib/hy2/quota-lib.sh"), Path("/usr/local/lib/hy2/iplimit-lib.sh"),
            Path("/root/onekey_hy2_main_tls.sh"))),
    "wg": ("WireGuard VPS", ("vpswg.sh", "hy2-wg.py", "wg-reconcile.py", "natjichang.sh"),
           (BIN / "hy2-wg", BIN / "jieshu-wg", BIN / "wg_nat_guard.sh",
            BIN / "wg_nat_healthcheck.sh", BIN / "hy2_mktemp_nat.sh")),
    "traffic": ("HY2 每日流量", ("traffic.py",), (BIN / "hy2_traffic",)),
    "guard": ("黑白名单与端口封禁", ("hy2-guard.py",), (BIN / "hy2-guard",)),
    "abuse": ("HY2 访问审计", ("hy2-abuse.py",), (BIN / "hy2-abuse",)),
    "portbw": ("TBF 端口限速", ("portbw-install.sh", "portbw.py", "portbw-tbf.service"),
               (BIN / "portbw", UNITS / "portbw-tbf.service")),
    "socks5": ("SOCKS5", ("socks5-install.sh", "socks5.py", "socks5-traffic.py",
               "socks5-audit.py", "jieshu-portstate.py"), (BIN / "socks5", BIN / "socks5-traffic",
               Path("/usr/local/lib/socks5-manager/socks5.py"),
               Path("/usr/local/lib/socks5-manager/traffic.py"),
               Path("/usr/local/lib/socks5-manager/audit.py"),
               Path("/usr/local/lib/jieshu-portstate.py"))),
}
GROUP = {"hy2", "wg", "traffic", "guard", "abuse"}
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:[-.][A-Za-z0-9.-]+)?\Z")
RELEASE_MANIFEST = "release-files.json"
MENU_FILES = {"hy2-menu.py", "hy2-menu-data.py", "hy2-menu-views.py", "hy2-menu-admin.sh",
              "hy2-socks-history.py", "hy2-socks-whitelist.py"}


class Failure(Exception):
    pass


class InvalidRelease(Failure):
    pass


def run(*args, env=None, capture=False, check=True, timeout=None):
    result = subprocess.run([str(arg) for arg in args], capture_output=capture, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout,
                            env={"PATH": PATH, "HOME": "/root", "LANG": "C.UTF-8",
                                 "TERM": os.environ.get("TERM", "dumb"), **(env or {})})
    if check and result.returncode:
        if capture and result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        raise Failure(f"{Path(args[0]).name} 执行失败（退出码 {result.returncode}）")
    return result.stdout.strip() if capture and check else result


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def atomic(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(prefix=".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, data):
    atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


@contextmanager
def deployment_lock():
    STATE.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(STATE / "deploy.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("已有组合安装或更新在执行。") from None
        yield
    finally:
        os.close(fd)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_release(directory):
    def metadata(name):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise InvalidRelease(f"缓存缺少有效的 {name}。")
        return read(path)

    try:
        files = metadata(RELEASE_MANIFEST)["files"]
        if (not isinstance(files, list) or any(not isinstance(name, str) or
                not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name) for name in files)):
            raise InvalidRelease("发布文件清单无效。")
        required = {"hy2jieshu.py", "hy2jieshu.sh", "shared-components.json"} | MENU_FILES
        required.update(name for _, sources, _ in COMPONENTS.values() for name in sources)
        names = set(files)
        if len(names) != len(files) or RELEASE_MANIFEST in names or not required <= names:
            raise InvalidRelease("发布文件清单缺少必要文件或含有重复文件。")
        index = metadata(".fingerprints.json")
        if not isinstance(index, dict) or index.keys() != names | {RELEASE_MANIFEST}:
            raise InvalidRelease("缓存索引未覆盖完整发布包。")
        for name, sha in index.items():
            path = directory / name
            if path.is_symlink() or not path.is_file() or digest(path) != sha:
                raise InvalidRelease(f"发布目录源码指纹不匹配：{name}")
        for item in metadata("shared-components.json")["files"]:
            if item["path"] in index and index[item["path"]] != item["sha256"]:
                raise InvalidRelease(f"复用组件 SHA256 不匹配：{item['path']}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InvalidRelease(f"无法核对发布缓存：{error}") from error


def recover_release(argv):
    # Already-installed older loaders only copied a fixed subset of the new
    # archive. Fetch this exact commit's loader rather than using an incomplete
    # or mismatched copy from that cache.
    with tempfile.TemporaryDirectory(prefix="hy2jieshu-recover.") as temporary:
        bootstrap = Path(temporary) / "hy2jieshu.sh"
        run("curl", "--proto", "=https", "-fsSL", "--retry", "3", "--connect-timeout", "10", "--max-time", "45",
            f"https://raw.githubusercontent.com/liucong552-art/hy2jieshu/{REF}/hy2jieshu.sh", "-o", bootstrap)
        run("bash", bootstrap, "--ref", REF, *argv)


def fingerprint(name):
    return hashlib.sha256(b"".join(bytes.fromhex(digest(SOURCE / file))
                                   for file in COMPONENTS[name][1])).hexdigest()


def installed(name):
    return any(os.path.lexists(path) for path in COMPONENTS[name][2])


def signatures(name):
    return {str(path): (os.readlink(path) + " " if path.is_symlink() else "") + digest(path)
            for path in COMPONENTS[name][2] if path.is_file()}


def is_active(unit):
    return run("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def script(name, *args, **kwargs):
    return run("bash", SOURCE / name, *args, **kwargs)


def publish():
    if os.path.lexists(ENTRY) and (not ENTRY.is_symlink() or ENTRY.resolve().parent.parent != RELEASES):
        raise Failure(f"{ENTRY} 由其他程序占用。")
    temp = Path(tempfile.mkdtemp(prefix=".hy2jieshu.", dir=BIN))
    try:
        (temp / ENTRY.name).symlink_to(SOURCE / "hy2jieshu.py")
        os.replace(temp / ENTRY.name, ENTRY)
        sync_directory(BIN)
    finally:
        (temp / ENTRY.name).unlink(missing_ok=True)
        temp.rmdir()


def host(value):
    value = value.lower().rstrip(".")
    if "." not in value or value.replace(".", "").isdigit() or len(value) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in value.split(".")):
        raise Failure("请输入有效的 TLS 域名。")
    return value


def wg_host(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        try:
            return host(value)
        except Failure as error:
            raise Failure("请输入有效的公网域名或 IPv4。") from error


def wg_endpoint(value):
    if value == "-":
        return value
    address, _, port = value.rpartition(":")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise Failure("请输入 NAT 公网域名或 IPv4:UDP 端口。")
    return f"{wg_host(address)}:{int(port)}"


def bootstrap_line(*args):
    url = f"https://raw.githubusercontent.com/liucong552-art/hy2jieshu/{REF}/hy2jieshu.sh"
    arguments = shlex.join(["--ref", REF, *map(str, args)])
    return ('( set -e; umask 077; f=$(mktemp); trap \'rm -f -- "$f"\' EXIT; '
            'if ! command -v curl >/dev/null || ! test -s /etc/ssl/certs/ca-certificates.crt; then '
            'apt-get update && apt-get install -y ca-certificates curl; fi; '
            f'curl --proto \'=https\' -fsSL --retry 3 {url} -o "$f"; bash "$f" {arguments} )')


def vps_wg_state():
    return read(WGS / "wg-nat.jieshu/state.json")


def print_nat_line(plan):
    key = vps_wg_state()["identity"]
    options = plan["options"]
    metadata = dict(line.split("=", 1) for line in (WGS / "wg-nat.env").read_text().splitlines() if "=" in line)
    endpoint = "-" if options.get("active") else options["endpoint"]
    args = ["enroll", plan["id"], key, endpoint, metadata["WG_PORT"]]
    for flag in ("nat_endpoint", "nat_listen"):
        if options.get(flag):
            args.extend(("--" + flag.replace("_", "-"), options[flag]))
    print(f"\n本机 WireGuard 公钥：{key}")
    print(f"【第 1 次复制】请在 NAT 出口机以 root 完整执行下行。提交 {REF}")
    print(bootstrap_line(*args), flush=True)
    print("可现在离开本机。NAT 输出的下一行将完成回填，并续装所选组件。")


def prepare_exit(listen):
    pins = runpy.run_path(str(SOURCE / "hy2-wg.py"))
    state = WGS / "wg-exit.jieshu/state.json"
    shared = BIN / "jieshu-wg"
    intent = read(NAT_INTENT)
    if intent or not state.is_file():
        expected = {"ref": REF, "listen": listen}
        if intent and intent != expected:
            raise Failure("NAT 首次初始化尚未完成，请原样重试最初的第 1 条命令。")
        if not intent and any(os.path.lexists(WGS / path) for path in ("wg-exit.conf", "wg-exit.env", "wg-exit.jieshu")):
            raise Failure("发现未由 jieshu-wg 管理的出口，请先核对现有配置。")
        if shared.exists() and digest(shared) != pins["COORDINATOR_SHA"]:
            raise Failure("本机已有其他版本的 WireGuard 协调器。")
        save(NAT_INTENT, expected)
        with tempfile.TemporaryDirectory(prefix="hy2-nat-enroll.") as directory:
            source = Path(directory)
            installer = source / "nat.sh"
            run("curl", "--proto", "=https", "-fsSL", "--retry", "3", "--connect-timeout", "10", "--max-time", "45",
                f"https://raw.githubusercontent.com/liucong552-art/jieshu/{pins['NAT_REF']}/nat.sh", "-o", installer)
            if digest(installer) != pins["NAT_SHA"]:
                raise Failure("NAT 安装器 SHA256 不匹配。")
            shutil.copyfile(SOURCE / "wg-reconcile.py", source / "wg-reconcile.py")
            run("bash", installer, "init", env={"WG_LISTEN_PORT": str(listen or ""),
                                               "JIESHU_WG_REF": pins["NAT_REF"]}, timeout=240)
    if not state.is_file() or not shared.is_file() or digest(shared) != pins["COORDINATOR_SHA"]:
        raise Failure("未找到完整的受管 NAT 出口，或 WireGuard 协调器 SHA256 不匹配。")
    NAT_INTENT.unlink(missing_ok=True)


def enroll(args):
    if not re.fullmatch(r"[a-f0-9]{24}", args.plan_id) or not re.fullmatch(r"[A-Za-z0-9+/]{43}=", args.vps_key):
        raise Failure("安装计划编号或 VPS WireGuard 公钥无效。")
    endpoint = "-" if args.endpoint == "-" else wg_host(args.endpoint)
    nat_endpoint = wg_endpoint(args.nat_endpoint) if args.nat_endpoint not in (None, "", "-") else ""
    if endpoint != "-" and nat_endpoint:
        raise Failure("由 NAT 发起连接时只需 VPS 端点。")
    for port in (args.port, args.nat_listen):
        if port is not None and not 1 <= port <= 65535:
            raise Failure("WireGuard UDP 端口超出范围。")
    name = f"vps-{hashlib.sha256(args.vps_key.encode()).hexdigest()[:16]}" if endpoint == "-" else endpoint[:80]
    with deployment_lock():
        prepare_exit(args.nat_listen)
        receipt = json.loads(run(BIN / "jieshu-wg", "add", "wg-exit", name, args.vps_key, "--enroll",
                                 f"--endpoint={endpoint}", f"--port={args.port}",
                                 env={"WG_NAT_ENDPOINT": nat_endpoint}, capture=True))
    print(f"\nPeer 已登记，WG 地址 {receipt['address']}。")
    print("【第 2 次复制】请在原 VPS 上以 root 完整执行下行。")
    print(bootstrap_line("finish", args.plan_id, args.vps_key, receipt["key"], receipt["address"],
                         receipt["endpoint"]), flush=True)


def finish(args):
    address = str(ipaddress.IPv4Interface(args.address))
    endpoint = wg_endpoint(args.endpoint)
    reply = dict(key=args.nat_key, address=address, endpoint=endpoint)
    receipt = dict(ref=REF, id=args.plan_id, vps=args.vps_key, **reply)
    with deployment_lock():
        state = vps_wg_state()
        if args.vps_key != state.get("identity"):
            raise Failure("回填命令属于另一台 VPS。")
        plan = read(PENDING)
        if not plan:
            gateway = state.get("peers", {}).get("gateway", {})
            current = f"{gateway['host']}:{gateway['port']}" if gateway.get("host") else "-"
            if (read(WG_RECEIPT) != receipt or
                    (gateway.get("key"), state.get("address"), current) != (args.nat_key, address, endpoint)):
                raise Failure("本机没有与该命令匹配的安装计划。")
            print("此回填已完成，复查健康状态。")
            run(BIN / "hy2-wg", "health", timeout=45)
            return
        if (plan["ref"], plan.get("id")) != (REF, args.plan_id) or "wg" in plan["remaining"]:
            raise Failure("回填命令与本机待办计划不匹配。")
        if plan.get("wait_wg"):
            encoded = base64.b64encode(json.dumps(reply).encode()).decode("ascii")
            run(BIN / "hy2-wg", "apply", args.vps_key, encoded, timeout=90)
            save(WG_RECEIPT, receipt)
            plan["wait_wg"] = False
            save(PENDING, plan)
        elif read(WG_RECEIPT) != receipt:
            raise Failure("回填命令与已确认的网关不符。")
        continue_plan(plan)


def core_version(requested):
    if requested in ("", "latest"):
        with urllib.request.urlopen("https://api.github.com/repos/apernet/hysteria/releases/latest", timeout=15) as response:
            tag = json.load(response)["tag_name"]
            requested = tag[len("app/"):] if tag.startswith("app/") else tag
    if not VERSION.fullmatch(requested):
        raise Failure("Hysteria 版本需采用 vX.Y.Z 格式。")
    return requested


def first_setup(args):
    domain = host(args.domain or input("HY2 域名（使用 ACME 时先配置本机 A 记录）: ").strip())
    version = args.core_version
    if version is None:
        version = input("Hysteria 核心版本（留空固定为官方稳定最新版）: ").strip()
    mode = args.tls
    if mode is None:
        mode = {"": "acme", "1": "acme", "2": "existing"}.get(
            input("TLS 方式 1. ZeroSSL  2. 导入证书 [1]: ").strip())
    if mode not in {"acme", "existing"}:
        raise Failure("无效的 TLS 方式。")
    options = dict(domain=domain, core=core_version(version), tls=mode)
    if mode == "acme":
        email = args.email or input("ZeroSSL 邮箱: ").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise Failure("请输入有效的证书通知邮箱。")
        options["email"] = email
    else:
        for key, prompt in (("cert", "完整证书 PEM 路径: "), ("key", "私钥 PEM 路径: ")):
            path = Path(getattr(args, key) or input(prompt).strip()).resolve()
            if not path.is_file():
                raise Failure(f"证书或私钥文件不存在：{path}")
            options[key] = str(path)
    return options


def install_hy2(options, updating):
    if updating:
        if not MAIN.is_file():
            raise Failure("主节点状态缺失，请恢复状态后重试。")
        script("hy2.sh", "refresh")
        return
    if MAIN.is_file() and is_active("hy2.service"):
        return
    script("hy2.sh")
    settings = {"HY_DOMAIN": options["domain"], "ACME_EMAIL": options.get("email", ""),
                "HY2_TLS_MODE": options["tls"], "HYSTERIA_VERSION": options["core"]}
    text = DEFAULTS.read_text(encoding="utf-8")
    for name, value in settings.items():
        line = f"{name}={shlex.quote(value)}"
        text, count = re.subn(rf"(?m)^{name}=.*$", lambda _: line, text)
        if not count:
            text += line + "\n"
    atomic(DEFAULTS, text.encode())
    if options["tls"] == "existing":
        destination = Path("/etc/hysteria/certs") / options["domain"]
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name, key in (("fullchain.pem", "cert"), ("privkey.pem", "key")):
            path = destination / name
            data = Path(options[key]).read_bytes()
            if path.exists() and path.read_bytes() != data:
                raise Failure("目标证书路径已有不同文件，请核对安装计划。")
            if not path.exists():
                atomic(path, data)
    run("bash", "/root/onekey_hy2_main_tls.sh", env={"HY2_SHOW_LINKS": "0"})
    if not is_active("hy2.service"):
        raise Failure("HY2 主服务尚未运行。")
    print("主节点链接位于 /root/hy2_main_url.txt，可在菜单查看。")


def install_component(name, options, updating):
    print(f"\n安装或更新 {COMPONENTS[name][0]}", flush=True)
    if name == "hy2":
        install_hy2(options, updating)
    elif name == "traffic":
        run("python3", "-I", SOURCE / "traffic.py", "--install")
    elif name == "wg":
        script("vpswg.sh", "refresh" if updating else "install", str(options.get("wg_port", 51820)))
        script("natjichang.sh")
    elif name == "guard":
        run("python3", "-I", SOURCE / "hy2-guard.py", "install")
    elif name == "abuse":
        data = (SOURCE / "hy2-abuse.py").read_bytes()
        compile(data, "hy2-abuse.py", "exec")
        atomic(BIN / "hy2-abuse", data, 0o755)
    elif name == "portbw":
        if not (BIN / "portbw").exists():
            if not shutil.which("tc"):
                run("apt-get", "update", "-o", "Acquire::Retries=3")
                run("apt-get", "install", "-y", "iproute2", env={"DEBIAN_FRONTEND": "noninteractive"})
            script("portbw-install.sh", "check")
            script("portbw-install.sh", "install")
        else:
            script("portbw-install.sh", "upgrade")
        script("portbw-install.sh", "verify")
    elif name == "socks5":
        script("socks5-install.sh", "update" if installed(name) else "install",
               env={"AUTO_DEPS": "1", "JIESHU_MANAGED_SOCKS5": "1"})


def refuse_unmanaged(name):
    extra = {
        "hy2": (MAIN, DEFAULTS, Path("/etc/hysteria/main.yaml"), UNITS / "hy2.service",
                Path("/var/lib/hy2/temp"), Path("/var/lib/hy2/uninstalled-units")),
        "wg": (Path("/etc/wireguard/wg-nat.conf"), Path("/etc/wireguard/wg-nat.env"),
               Path("/etc/wireguard/wg-nat.jieshu")),
        "portbw": (Path("/etc/portbw/config.json"), Path("/usr/local/lib/portbw/portbw.py"),
                   UNITS / "portbw-watch.service"),
    }.get(name, ())
    if installed(name) or any(os.path.lexists(path) for path in extra):
        raise Failure(f"检测到独立或旧版 {COMPONENTS[name][0]}。本入口仅支持全新部署，原组件归属保持不变。")
    if name == "hy2" and shutil.which("hysteria"):
        raise Failure("已存在独立 Hysteria 核心，请在全新系统部署。")


def verify_installed(name, record):
    if record["installed"] != signatures(name):
        raise Failure(f"{COMPONENTS[name][0]} 的已安装文件与登记不符。")


def continue_plan(plan):
    if plan.get("wait_wg") and "wg" not in plan["remaining"]:
        print_nat_line(plan)
        return
    versions = read(VERSIONS)
    for name in plan["remaining"]:
        current = versions.get(name)
        expected = fingerprint(name)
        if current and expected == current["fingerprint"]:
            verify_installed(name, current)
            print(f"指纹一致，跳过 {COMPONENTS[name][0]}。")
        else:
            if plan.get("working") != name:
                if current:
                    verify_installed(name, current)
                else:
                    refuse_unmanaged(name)
                plan["working"] = name
                save(PENDING, plan)
            options = plan["options"]
            install_component(name, options, bool(current))
            actual = signatures(name)
            if len(actual) != len(COMPONENTS[name][2]):
                raise Failure(f"{COMPONENTS[name][0]} 缺少安装产物。")
            versions[name] = dict(sha=REF, fingerprint=expected, installed=actual)
            save(VERSIONS, versions)
        plan["remaining"] = plan["remaining"][1:]
        plan.pop("working", None)
        save(PENDING, plan)
        if name == "wg" and plan.get("wait_wg"):
            print_nat_line(plan)
            return
    publish()
    PENDING.unlink()
    sync_directory(STATE)
    print(f"部署完成 {REF}")


def start(requested, args=None):
    with deployment_lock():
        if PENDING.exists():
            raise Failure("已有待续办计划，请运行 hy2jieshu resume。")
        versions = read(VERSIONS)
        names = set(requested) if requested is not None else set(versions)
        if requested is not None and names & GROUP:
            names.add("hy2")
        for name in names:
            if name in versions:
                verify_installed(name, versions[name])
            else:
                refuse_unmanaged(name)
        options = first_setup(args) if "hy2" in names and "hy2" not in versions else {}
        if getattr(args, "wg_port", None) is not None:
            if not 1 <= args.wg_port <= 65535:
                raise Failure("WireGuard UDP 端口超出范围。")
            options["wg_port"] = args.wg_port
        plan = dict(ref=REF, remaining=[name for name in COMPONENTS if name in names], options=options)
        if requested is not None and "wg" in names and not vps_wg_state().get("peers", {}).get("gateway"):
            active = bool(getattr(args, "active", False))
            endpoint = getattr(args, "endpoint", None)
            nat_endpoint = getattr(args, "nat_endpoint", None)
            nat_listen = getattr(args, "nat_listen", None)
            if (active and endpoint) or (not active and nat_endpoint):
                raise Failure("VPS 主动连接时配置 NAT 端点，NAT 主动连接时配置 VPS 端点。")
            if nat_listen is not None and not 1 <= nat_listen <= 65535:
                raise Failure("WireGuard UDP 端口超出范围。")
            options.update(active=active)
            if active:
                options["nat_listen"] = nat_listen or 51820
                if nat_endpoint not in (None, "", "-"):
                    options["nat_endpoint"] = wg_endpoint(nat_endpoint)
            else:
                domain = options.get("domain") or runpy.run_path(str(SOURCE / "hy2-menu-data.py"))["fields"](MAIN).get("HY_DOMAIN")
                options["endpoint"] = wg_host(endpoint or domain or "")
                if nat_listen is not None:
                    options["nat_listen"] = nat_listen
            plan.update(id=secrets.token_hex(12), wait_wg=True)
        save(PENDING, plan)
        if not os.path.lexists(ENTRY):
            publish()
        continue_plan(plan)


def status(render=None):
    versions = read(VERSIONS)
    states = {"hy2": "hy2.service", "wg": "wg-quick@wg-nat.service",
              "traffic": "hy2-traffic.timer", "portbw": "portbw-tbf.service",
              "socks5": "socks5-watch.timer"}
    print(f"\nhy2jieshu 提交 {REF}" if render else f"hy2jieshu {REF}")
    rows = []
    for name, (label, _, _) in COMPONENTS.items():
        record = versions.get(name)
        if record:
            health = "已安装" if name not in states else "运行中" if is_active(states[name]) else "未运行"
            if name == "guard":
                result = run("hy2-guard", "audit", capture=True, check=False)
                health = "防护生效" if result.returncode == 0 else "防护异常"
            if record["installed"] != signatures(name):
                health = "已安装文件有变更"
            if render:
                rows.append((label, "未运行或待配置" if health == "未运行" else health, record["sha"][:12]))
            else:
                print(f"  {label}  {health}  {record['sha'][:12]}  SHA256 {record['fingerprint']}")
        elif installed(name):
            if render:
                health = "未运行或待配置" if name in states and not is_active(states[name]) else "已安装"
                rows.append((label, health, "独立安装"))
            else:
                print(f"  {label}  独立安装或待续办")
    if render:
        if rows:
            render(("组件", "状态", "安装版本"), rows)
        else:
            print("尚未安装组件。")
    plan = read(PENDING)
    if plan:
        waiting = plan.get("wait_wg") and "wg" not in plan["remaining"]
        if render:
            phase = "等待 WG 回填" if waiting else "可继续安装"
            print(f"  有待续办计划  {plan['ref'][:12]}  {phase}")
        else:
            detail = "等待 WG 回填" if waiting else "、".join(plan["remaining"])
            print(f"  待续办 {plan['ref']}   {detail}")


def resume():
    with deployment_lock():
        plan = read(PENDING)
        if not plan:
            print("没有待续办计划。")
            return
        if plan["ref"] == REF:
            continue_plan(plan)
            return
    if not re.fullmatch(r"[a-f0-9]{40}", plan["ref"]):
        raise Failure("待办计划的固定版本无效。")
    script("hy2jieshu.sh", "--ref", plan["ref"], "resume")


def review_update():
    if PENDING.exists():
        raise Failure("请先完成或取消待办计划。")
    versions = read(VERSIONS)
    changed = [label for name, (label, _, _) in COMPONENTS.items()
               if name in versions and versions[name]["fingerprint"] != fingerprint(name)]
    if changed:
        print("将检查更新的组件：" + "、".join(changed))
        print("组件原有安装器可能重载相应服务；常规更新保留原有 Hysteria 核心版本。")
        if input("继续更新？ [y/N] ").strip().lower() not in ("y", "yes"):
            return
    start(None)
    if not changed:
        print("没有需要更新的组件，管理菜单已切换到目标提交。")


def parse(argv):
    parser = argparse.ArgumentParser(prog="hy2jieshu", description=__doc__)
    commands = parser.add_subparsers(dest="action")
    setup = commands.add_parser("setup")
    setup.add_argument("components", nargs="+", choices=tuple(COMPONENTS))
    setup.add_argument("--domain")
    setup.add_argument("--email")
    setup.add_argument("--tls", choices=("acme", "existing"))
    setup.add_argument("--cert")
    setup.add_argument("--key")
    setup.add_argument("--core-version")
    setup.add_argument("--wg-port", type=int)
    setup.add_argument("--endpoint")
    setup.add_argument("--active", action="store_true")
    setup.add_argument("--nat-endpoint")
    setup.add_argument("--nat-listen", type=int)
    registration = commands.add_parser("enroll", help=argparse.SUPPRESS)
    registration.add_argument("plan_id")
    registration.add_argument("vps_key")
    registration.add_argument("endpoint")
    registration.add_argument("port", type=int)
    registration.add_argument("--nat-endpoint")
    registration.add_argument("--nat-listen", type=int)
    callback = commands.add_parser("finish", help=argparse.SUPPRESS)
    for field in ("plan_id", "vps_key", "nat_key", "address", "endpoint"):
        callback.add_argument(field)
    commands.add_parser("status")
    commands.add_parser("resume")
    update = commands.add_parser("update")
    update.add_argument("--ref")
    update.add_argument("--apply-release", action="store_true", help=argparse.SUPPRESS)
    update.add_argument("--review-plan", action="store_true", help=argparse.SUPPRESS)
    core = commands.add_parser("core")
    core.add_argument("version")
    wg = commands.add_parser("wg")
    wg.add_argument("args", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv=None):
    os.umask(0o077)
    if os.geteuid() != 0:
        raise Failure("请使用 root 运行。")
    if SOURCE.parent != RELEASES or not re.fullmatch(r"[a-f0-9]{40}", REF):
        raise Failure("请使用 hy2jieshu.sh 下载并运行固定发布包。")
    try:
        verify_release(SOURCE)
    except InvalidRelease as error:
        if os.environ.get("HY2JIESHU_BOOTSTRAPPED_REF") == REF:
            raise
        print(f"{error} 正在从固定提交恢复发布缓存。", file=sys.stderr)
        recover_release(sys.argv[1:] if argv is None else argv)
        return
    args = parse(argv)
    if args.action == "setup":
        start(args.components, args)
    elif args.action == "enroll":
        enroll(args)
    elif args.action == "finish":
        finish(args)
    elif args.action == "status":
        status()
    elif args.action == "resume":
        resume()
    elif args.action == "wg":
        run(BIN / "hy2-wg", *args.args)
    elif args.action == "core":
        with deployment_lock():
            if PENDING.exists() or "hy2" not in read(VERSIONS):
                raise Failure("请先完成 HY2 安装或续办。")
            verify_installed("hy2", read(VERSIONS)["hy2"])
            run("bash", "/root/onekey_hy2_main_tls.sh",
                env={"HYSTERIA_VERSION": core_version(args.version), "HY2_SHOW_LINKS": "0"})
    elif args.action == "update":
        if args.apply_release:
            if args.review_plan:
                review_update()
            else:
                start(None)
        else:
            if PENDING.exists():
                raise Failure("已有待续办计划，请运行 hy2jieshu resume。")
            flags = ["--ref", args.ref] if args.ref else []
            review = ["--review-plan"] if args.review_plan else []
            script("hy2jieshu.sh", *flags, "update", "--apply-release", *review)
    else:
        menu = runpy.run_path(str(SOURCE / "hy2-menu.py"))
        menu["menu"](sys.modules[__name__])


if __name__ == "__main__":
    try:
        main()
    except (Failure, OSError, ValueError, KeyError, EOFError, KeyboardInterrupt, subprocess.TimeoutExpired) as error:
        print(f"hy2jieshu: {error or type(error).__name__}", file=sys.stderr)
        sys.exit(1)

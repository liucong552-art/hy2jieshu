"""Keep the instance-scoped whitelist entry used by history previews."""
import os
from pathlib import Path
import re
import sys


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("white-set", "white-list", "white-del"):
        sys.exit("白名单命令无效")
    if sys.argv[1] != "white-list" and not re.fullmatch(r"[0-9a-f]{32}", os.environ.get("JIESHU_RULE_OWNER", "")):
        sys.exit("需要已确认的 SOCKS5 节点实例")
    script = Path(__file__).with_name("hy2-menu-admin.sh")
    os.execv("/usr/bin/bash", ["bash", str(script), sys.argv[1]])


if __name__ == "__main__":
    main()

# hy2jieshu

在全新 Debian 或 Ubuntu VPS 上部署和管理 Hysteria 2。支持普通 HY2、临时节点、WG-NAT、配额、IP 限制、每日流量、访问规则和 TBF 端口限速。SOCKS5 可单独选装。

## 安装

请以 root 登录全新系统。使用 ZeroSSL 时，先将域名的 A 记录指向服务器并开放证书验证所需的 TCP/80。已有证书可以直接导入。

```bash
( set -e; umask 077; f=$(mktemp); trap 'rm -f -- "$f"' EXIT; if ! command -v curl >/dev/null || ! test -s /etc/ssl/certs/ca-certificates.crt; then apt-get update && apt-get install -y ca-certificates curl; fi; curl --proto '=https' -fsSL --retry 3 https://raw.githubusercontent.com/liucong552-art/hy2jieshu/main/hy2jieshu.sh -o "$f"; bash "$f" )
```

| 使用场景 | 菜单选择 |
| --- | --- |
| 普通 HY2 | 安装 HY2 节点，可选流量、访问控制、审计和限速。 |
| HY2 使用 NAT 出口 | 选择「HY2 + WG-NAT」。安装到 WireGuard 时会显示 VPS 公钥和第 1 条命令，在 NAT 执行后将第 2 条命令复制回 VPS。 |
| 选装 SOCKS5 | 只选择 SOCKS5，或在已装 HY2 的 VPS 补装。 |
| 旧版或独立安装 | 使用现有组件原生入口维护。组合安装器检测到冲突会退出。 |

NAT 出口使用冻结版 [jieshu](https://github.com/liucong552-art/jieshu/tree/bccc7a5d1f624aa93ec957ef7b63476d7be7e119)。同一个 NAT 可以接入多个 VPS，HY2 和 VLESS 各使用独立公钥和 WireGuard 地址。

## 日常维护

| 命令 | 用途 |
| --- | --- |
| `hy2jieshu` | 打开中文菜单 |
| `hy2jieshu status` | 查询组件归属、登记指纹和待办 |
| `hy2jieshu resume` | 按原提交继续未完成的部署 |
| `hy2jieshu update` | 更新受管组件 |
| `hy2jieshu core vX.Y.Z` | 明确更新 Hysteria 核心 |

每轮安装、补装和更新使用一个完整 Git 提交。常规更新保留已有密码、节点、证书、配额、流量历史和核心版本。首次安装可选官方稳定版或指定核心版本。

受管更新按目标提交的发布清单校验文件。发现缓存缺失或指纹不符时，会从同一提交重新下载，校验通过后才替换缓存，原目录保留供核查。如果旧入口在启动前就因缓存损坏退出，可用上面的安装入口重新下载加载器，向其传入 `--ref <完整提交 SHA> resume` 续办原计划，或传入 `--ref <完整提交 SHA> update --apply-release` 继续受管更新。

## 文档

- [部署、WireGuard 配对、独立命令和恢复](docs/FRESH_VPS_DEPLOY.md)
- [SOCKS5、TBF 与 WireGuard 上游源码清单](shared-components.json)
- [历史实机验收记录](tests/REAL_MACHINE_ACCEPTANCE_2026-11-15.md) · [早期记录](tests/REAL_MACHINE_ACCEPTANCE_2026-11-04.md)

# 在全新 VPS 上部署 HY2

组合入口要求全新 Debian 或 Ubuntu 系统。推荐使用发行版仍在维护的版本。安装前检查 UDP/443、UDP/51820 和计划使用的临时端口。SSH 保持可用。检测到未登记的 HY2、WireGuard 或旧端口限速组件时，安装器会提示冲突并退出。

## 首次安装和 TLS

从 [README](../README.md#安装) 下载组合入口。首次安装固定 Hysteria 稳定发布版本或用户指定的 `vX.Y.Z`。默认使用 ZeroSSL 和 acme.sh。先让域名的 A 记录指向 VPS，开放验证用 TCP/80，再填写域名和邮箱。有效的现有证书可通过「导入证书」选项提供证书链和私钥，节点继续使用该证书对应的 SNI。导入证书由管理员负责续期。

安装器默认创建 UDP/443 主节点。临时节点通过菜单设置有效期、GiB 配额、入站地址族、IP 上限、占位秒数及可选端口。IPv6 入站需先在 `/etc/default/hy2-main` 配置指向 VPS 的 `HY_IPV6_DOMAIN`。WG-NAT 的业务出站为 IPv4。主、临时节点链接可在菜单本机查看。

用于固定发布包的非交互入口如下。把域名、邮箱和版本替换为实际值。

```bash
bash hy2jieshu.sh --ref "$FULL_COMMIT_SHA" setup hy2 wg traffic guard abuse portbw \
  --domain hy2.example.com --tls acme --email admin@example.com --core-version vX.Y.Z
```

## WireGuard 双端登记

1. 在 VPS 选择「HY2 + WG-NAT」。安装到 WireGuard 时会显示本机公钥和第 1 条完整命令，并等待回填。标准方式由 NAT 向 HY2 域名的 UDP/51820 发起连接。
2. 在 NAT 出口机执行第 1 条命令。全新的出口使用冻结版 jieshu 初始化 `wg-exit`。已运行相同冻结版的出口直接在线登记 Peer。两者都按公钥分配唯一地址并输出回填命令。
3. 把第 2 条完整命令复制回原 VPS。回填核验安装计划和本机公钥，检查握手、OIF 策略及 IPv4 出口，然后续装所选组件。需要重新显示第 1 条命令时，运行 `hy2jieshu resume`。

「高级 WG-NAT 部署」可自定义 VPS 的 WG UDP 端口。由 NAT 发起时可填写独立的 VPS WG 地址，留空沿用 HY2 域名。由 VPS 发起时可指定新 NAT 的固定监听端口及公网映射，留空公网映射时由 NAT 检测。已有 NAT 接口需事先有固定监听端口。安装完成后仍可从「WG 出口管理 → 双端登记」获取登记命令。

NAT 机使用 `jieshu-wg status wg-exit` 查询 Peer，用 `jieshu-wg --help` 查看操作。删除时使用 `jieshu-wg delete wg-exit PEER --expect-key PUBLIC_KEY` 明确指定对象。已有 VLESS VPS 和 HY2 VPS 可各占一个 Peer，共用这个出口。NAT 管理命令详见 [冻结版 jieshu WG 文档](https://github.com/liucong552-art/jieshu/blob/bccc7a5d1f624aa93ec957ef7b63476d7be7e119/docs/wg-nat-recovery.md)。

HY2 将 TCP 和 UDP 出站绑定到 `wg-nat`。OIF 策略表保留 `prohibit` 路由，独立 IPv6 OIF 规则阻断该接口的 IPv6 出站。WireGuard 协调器负责 Peer 握手、端点和接口恢复。使用 `hy2jieshu wg health` 核验握手和实际出口。

## 独立命令

组合管理安装后，原生入口仍可使用。

| 用途 | 命令 |
| --- | --- |
| 节点和保护审计 | `hy2_audit.sh`、`hy2_doctor.sh`、`pq_audit.sh PORT` |
| 每日及最近 30 天流量 | `hy2_traffic`、`hy2_traffic PORT` |
| 限速和内核核验 | `portbw show PORT`、`portbw audit` |
| 流量限制 | `pq_add.sh PORT GIB`、`pq_keepcycle.sh PORT GIB` |
| 节点访问规则 | `hy2-guard status`、`hy2-guard audit` |
| WireGuard | `hy2-wg status`、`hy2-wg health`、`wg_nat_set_peer.sh KEY ADDRESS [ENDPOINT]` |
| SOCKS5 | `socks5 list`、`socks5 ip-show PORT`、`socks5 access PORT 7` |

TBF 菜单和 CLI 使用 Mbps。每节点策略带有独立标识，永久删除节点时只清理它登记的策略。用全局 CLI 建立的独立策略由其所有者处理。SOCKS5 独立处理 TCP，按需安装，HY2 使用自身出站。

## 更新、续办与恢复

使用 `hy2jieshu status` 核对受管组件和提交。 `hy2jieshu update` 从 main 解析完整提交，同指纹组件跳过。菜单改动只发布新管理入口。例行更新不调用核心安装器。安装或更新中断时，`hy2jieshu resume` 使用原计划与发布包。启动新任务前需要完成待办。

保留权限受控的 VPS 快照。回退管理版本使用 `hy2jieshu update --ref FULL_COMMIT_SHA`。只应回到已验证能读取当前状态的新版提交，且各组件自身的安全检查必须通过。已有服务数据、密码、私钥与计数器备份只存放于本机或受控位置。需恢复整机快照时，核对快照之后创建的节点和累计流量。

核心更新通过 `hy2jieshu core vX.Y.Z` 独立执行。Hysteria 核心更新失败时保留原核心并尝试恢复原服务。证书使用现有 ACME 任务续期。手动导入证书时，先备份原文件并核验域名、有效期及密钥匹配，再在维护窗口重新加载。

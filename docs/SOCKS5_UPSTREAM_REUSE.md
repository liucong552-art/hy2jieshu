# 冻结版 SOCKS5 组件

SOCKS5 是可选的独立组件。组合部署复用 jieshu 冻结提交 `6f828e59b2b19932abeb8e641cfdec3d239d666b` 的管理命令、安装器、审计、每日流量和端口状态工具。

指纹和 Git Blob 记录在 [共享组件清单](../shared-components.json)。安装时与同一个发布包的配套文件一起使用，SOCKS5 安装器同时核对自身固定的 SHA256。已复用的源码包含只读来源 IP 查询及跨日时钟回退的流量历史保护。

在 NAT 出口上，公共组件由 jieshu 管理。在 HY2 VPS 上可通过组合菜单补装 SOCKS5。

# 阶段二实机记录及部署 · v1.0.0

2026-12-26 至 27 日。测试覆盖真实 SIM7600 和 UniFi Network，以及一个隔离的 Linux GRE 对端。三层纳管、蜂窝出口与真实 UDM 主备切换分开验收。

| 项目 | 已验证结果 |
|---|---|
| 环境 | Debian 13.8，WSL2 内核 6.18.58.1，Python 3.13.5，ModemManager 1.24.0，NetworkManager 1.52.1，usbipd-win 5.3.0。 |
| 硬件 | SIMCOM_SIM7600CE-T，LE20B04SIM7600M22，USB 1e0e:9001，simtech 插件，QMI 控制口与 qmi_wwan 数据口，raw-IP。 |
| 真实会话 | LTE 本地注册，初始 EPS 和普通数据承载可分别读回。主机与模组 IPv4 一致，收到两个 DNS 和 1500 字节 MTU。经历主动断开、重新连接、卡锁测试及重启恢复。 |
| 控制器 | Network 11.1.65 经三层 set-inform 识别 U-LTE Pro，接管并下发配置。已观察正常心跳、兼容版本请求、配置版本一致、独立通知和 HTTP 200 应答。 |
| 真实 PIN | 用户在 UniFi 输入一次错误码及一次正确码。两次均有模组回读、对应通知及控制器应答。已恢复原码与原来的关闭状态，PIN1 剩余 3 次，PUK1 剩余 10 次。 |
| 显示 | 未配置时 27/28，锁卡时 37，连接时 11–14，待命时 8/9/7。访客端和管理页共用原厂素材与帧数据。 |
| 数据面 | 隔离网关通过 GRE、SNAT 和真实 SIM7600 完成运营商 DNS 解析和 HTTPS HEAD，返回 200。独立的 WWAN 绑定探测收到应答。合成网络另验证 TCP、UDP、DNS、MTU/MSS、断线、路由冲突及清理。 |
| 仍待验证 | 现场 UDM 创建 gre1 后的完整 LAN 客户端切换与回切、长时间稳定性、实际漫游、带认证的运营商 APN、双模组和真实换卡。MBIM 仅有对象模型测试，未切换本机 USB 组合。 |

## 接入设备

在原生 Debian 上准备 `modemmanager`、`network-manager`、`dbus`、`iproute2`、`nftables`、`sudo`、`util-linux`、`bind9-dnsutils` 和 `iputils-ping`。先确认安装和启用 NetworkManager 不影响原有有线管理链路。模组端口只能交给一套管理服务。已有容器或串口工具占用时，先停止占用者。

1. 用 `lsusb -t`、`udevadm info -a -n /dev/cdc-wdm0` 确认 USB 父设备。参考 [udev 规则](78-ulte-sim7600.rules.example)修改父路径和标签，在 `/etc/udev/rules.d/` 以 `.rules` 为后缀安装。保留发行版自带的端口类型规则。重新加载规则后重新枚举模组。
2. 检查 `mmcli -L` 和 `nmcli device status`。MM 的 `Device` 需匹配选择的标签。NM 的 `Udi` 需指向该 MM 对象，且设备由 NM 管理。标识、设备路径和运营商信息不宜随终端输出公开。
3. 用普通用户执行 [README](../README.md) 中的 probe 与启动命令。服务通过系统 D-Bus 使用 MM 和 NM，操作权限由发行版的 D-Bus 和 polkit 控制。主进程拒绝 root。网络辅助进程通过 sudo 启动，切回当前用户，仅保留 `CAP_NET_ADMIN`，以私有套接字接收配置。可使用交互式 `sudo -v`。已有私有凭据文件的部署可用 `ULTE_SUDO_FILE` 指向该文件，内容只交给 sudo 的标准输入。

### Windows 与 WSL

参考 [WSL 的 USB 接入](https://learn.microsoft.com/en-us/windows/wsl/connect-usb)、[镜像网络](https://learn.microsoft.com/en-us/windows/wsl/networking)和 [Hyper-V 防火墙](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/hyper-v-firewall)。从管理员 PowerShell 绑定目标 BUSID，使用 `usbipd attach --wsl --busid <BUSID>` 后在 WSL 内确认端口。机器重启或拔插后需复查挂载情况。

[防火墙脚本](../tools/windows-lan.ps1)同时配置 Windows 和 WSL 的入站规则。示例地址仅用于说明，请换成 Windows 上实际的镜像 LAN 地址。

```powershell
.\tools\windows-lan.ps1 -Address 192.168.10.50 -ClientPrefixLength 16 -WhatIf
.\tools\windows-lan.ps1 -Address 192.168.10.50 -ClientPrefixLength 16
.\tools\windows-lan.ps1 -Address 192.168.10.50 -Remove -WhatIf
```

Web TCP 8787 与发现 UDP 10001 可按私网前缀授权。发现服务仅答复本地网段。IP 协议 47 单独限定外层对端。若用 `--gre-remote` 指定对端，应同步传入 `-GrePeer`。移除规则时使用同一地址及端口并传入 `-Remove`。本次已从 Windows 检查两套规则及实际页面访问。

本次 WSL 的 MM、NM、D-Bus 和蜂窝接口运行在私有环境中，有线口留在原网络命名空间。已有该部署时可按以下方式连接，普通原生 Linux 无需这些环境变量和 PID。私有总线和命名空间随实验进程终止，不能跨重启沿用 PID。

```bash
run=$(cat .local/lab/runpath)
export DBUS_SYSTEM_BUS_ADDRESS="unix:path=$run/bus"
pid=$(cat "$run/pid")
test -S "$run/bus" && test -e "/proc/$pid/ns/net"
uv run --frozen unifi-lte-plus run --interface eth1 --modem sim7600 \
  --device ulte-lab --allow-control --managed-data --signal-interval 5 \
  --wwan-netns-pid "$pid"
```

## 会话与配置确认

**已注册但没有数据承载** 常见于只有初始 EPS 附着、临时拨号已退出，或 NM 尚未激活连接。MM 的初始 EPS 与普通 bearer 分开读取。需要普通承载、激活的 NM 连接、匹配的网络端口和 IPv4 地址同时成立，才显示数据会话已连接。信号、注册、会话和公网可达分别取证。

- 维护会话使用 [AddAndActivateConnection2](https://networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.html)，以设备对象、设备 ID 和 SIM ID 限定。使用易失配置，绑定 D-Bus 客户端，关闭自动连接、IPv6、默认路由及自动 DNS。NM 的 [IPv4 路由表](https://networkmanager.dev/docs/api/latest/settings-ipv4.html)为 7600。程序只断开自己创建的连接。本机手动断开暂停自动重连，重新连接或策略改变后恢复。
- 对明确 APN，核对实际 APN 与漫游权限。MM 省略漫游属性时，核对当前设备和 SIM 后读取 NM 的 [home-only](https://networkmanager.dev/docs/api/latest/settings-gsm.html)。自动 APN 使用本地网络。新策略或掉线触发重新拨号，失败按指数间隔退避。
- `lte-set-profile` 是临时覆盖，下一次 `setparam` 恢复站点配置。本机手动会话可使用账号和密码。控制器的 PAP、CHAP、PAP-CHAP 按 [NM 移动宽带实现](https://github.com/NetworkManager/NetworkManager/blob/main/src/core/devices/wwan/nm-modem-broadband.c)映射为允许的认证方式，核对 NM 设置和 MM 承载回读。仅有 PPP 接口时不确认 QMI 或 MBIM 会话。账号和密码不写入项目配置，冷启动需要凭据时请求重发。
- 配置中的外置天线、PoE 直通保存在「UniFi 配置」。两项在原板驱动 GPIO，SIM7600 上跳过硬件动作。若出现 `modem_not_confirmed`，先检查锁状态、会话所有者、APN、漫游、认证和计量。服务保留旧的应用版本直到回读一致。

## LTE 流量节省

启用 `--managed-data` 并由 UniFi 启用 LTE 配置文件后，程序根据 MM 的收发字节数判断是否限速。计量有采样延迟。以下两项任一满足即可触发，缺省或为零的阈值不参与判断。

| UniFi 字段 | 触发条件 |
|---|---|
| `lte.datasaving.limit.monthly` | 当前 SIM 账期的上下行总量达到指定字节数。重拨保留账期用量。 |
| `lte.datasaving.limit.activity` | 本次活动截至上次采样的上下行累计量超过指定字节数。最近 60 秒上行达到 8192 字节开始活动，降至 4096 字节或以下结束。 |

`lte.datasaving.throttle.tx` 控制当前 WWAN 出口，`lte.datasaving.throttle.rx` 控制 `ulte-gre` 出口。单位为 kbit/s，零或缺省表示该方向不限速。触发条件全部解除时撤销限速。达到硬上限时仍优先停用数据会话。

程序在 WWAN 网络命名空间内逐方向选择算法。优先使用 `sch_cake`，不可用时改用 `sch_tbf`。这两种方式作用于整个接口出口。已有自定义队列或无法挂载队列时，保留原队列，在 `inet ulte_wwan` 的 `saving` 链用 `nft_limit` 仅限制 GRE 与 WWAN 之间的转发流量。超额丢包可能引起重传。策略变化或重建会话时重新选择算法。

在 WebUI 核对上下行目标、实际算法和降级原因，也可在蜂窝命名空间内运行 `tc -j qdisc show` 和 `nft list chain inet ulte_wwan saving`。登录后的 `/api/status` 在 `tunnel.shaping` 返回触发原因及生效方向的 `rate`、`algorithm`、`degraded` 和 `reason`。成功回读所有请求方向后，UniFi 收到 `lte_saving="1"`，OLED 显示限速。若出现 `shaping_failed`，服务保留转发并定期重试，可能继续产生超额费用。检查内核模块、tc、nftables 和接口队列后再核对状态。

## UniFi 与显示

- 使用 [三层纳管](https://help.ui.com/hc/en-us/articles/204909754-Remote-Adoption-Layer-3)时，WebUI 的 Inform 地址在原有凭据上更新。HTTP 默认端口 8080，HTTPS 默认 443，支持自定义端口。清空手动选择可用「恢复默认」。已有站点时恢复已纳管控制器，尚未纳管时恢复自动发现。地址中不能含用户名、密码、查询参数或其他路径。
- Network 11.1.65 对待接管的 ULTE 设备会因缺少 IMEI 显示「准备中」，Pro 向导还要求 ICCID。接管前的 HTTP 404 可与等待接管并存。自动发现和指定目标的普通及事件 inform 均保留可用的 LTE 字段。诊断下载与页面字段预览省略唯一标识。
- 27 页取决于是否已收到 `lte.1.status`。仅写入管理凭据或尚在等待配置确认均不能替代检查该键。启动时也检查已收到但待应用的配置。定位交替显示原厂图标与黑屏。完整优先级见[固件对照](firmware.zh-CN.md)。
- 已纳管时，卡锁待解锁会显示 PIN 表单。本次路径为「设备 → U-LTE Pro → 设置 → LTE → PIN 码」。通过 [MM SIM 接口](https://www.freedesktop.org/software/ModemManager/api/latest/gdbus-org.freedesktop.ModemManager1.Sim.html)提交，先核对同一张卡和剩余次数。错码时 PIN1 由 3 降至 2，正确后回到 3，两次分别收到 `valid=0` 和 `valid=1` 的应答。临时改码和恢复仅用于本轮测试。运行服务不会自动更改卡锁或轮试 PIN。
- 主机 uptime、负载、CPU、内存来自 [Linux procfs](https://docs.kernel.org/filesystems/proc.html)，接口计数来自 [Linux 网络统计](https://docs.kernel.org/networking/statistics.html)。系统与服务运行时间分开显示。数据类型、计量周期和事件顺序见[事件说明](events.md)。

## GRE 联调

默认外层远端为有线网关。内层参数来自 `lte.gre.tunnel.ip/netmask`，/31 和 /30 可推导相邻地址。当前站点的 UDM 有可路由的管理地址，但设备所在子网没有匹配的网关本地 IP。Network 日志明确记录省略 U-LTE GRE 隧道，数据库中的备用 WAN 定义没有转成内核的 `gre1`。不能把 inform 地址或回程路由优选源视为已经创建的 GRE 对端。

`--managed-data` 等待确认自建会话后才启用转发。隧道先在有线侧创建，可将未启用的接口移交蜂窝命名空间，外层套接字保留在有线侧。内层仅允许已配置对端源地址的 IPv4 流量，回包依赖连接跟踪。此路径假定网关在进入 GRE 前使用其隧道地址进行源转换。对端保留客户端源地址的站点需另验。

| 资源 | 用途 |
|---|---|
| `ulte-gre` | GRE 外层开销 24 字节。有线 MTU 1500 时内层 MTU 1476，TCP MSS 取 1436、内层 MTU 减 40、蜂窝 MTU 减 40 的最小值。 |
| 规则 17600–17602 和路由表 47600 | 将 GRE 入站、回程及指定蜂窝源地址的包约束到独立表。终结路由阻止蜂窝口消失后回落到有线默认路由。 |
| nftables `inet ulte_wwan` | 仅对经指定蜂窝口转发的包做 SNAT。发往隧道本端 53 端口的 TCP、UDP 请求转给首个运营商 DNS。没有运营商 DNS 时不代答。 |
| 内核开关 | 仅设置 GRE 和蜂窝接口的转发及蜂窝口的反向路径检查。回收时按接口编号和原值恢复。正常运行不更改全局转发、宿主 DNS 或默认路由。 |

新会话完成转发配置和收到 `lte-check-connectivity` 时，绑定蜂窝地址和接口向 `ping.ui.com` 发起单次探测。需允许当前用户组使用 ICMP 数据报套接字。可在蜂窝网络命名空间内查看 `net.ipv4.ping_group_range`。只在明确成功后排队上报。站点禁用 ICMP 时，可独立核对 DNS 和 HTTPS。

后续实网验收时，将有线端接入 UDM 直接管理的子网，核实两端隧道和物理网关地址、协议 47 的双向计数、DNS、HTTPS 与大包。保持管理路径可用，再在安排好的网络维护窗口执行主 WAN 断开与恢复，记录客户端出口、丢包和切换耗时。本轮没有中断主 WAN。

# UniFi LTE Plus 可行性评估与实施计划

2026-12-23 · 本文保留实施前的评估与验收口径。进展见[一阶段记录](stage1.md)和[二阶段实机记录](stage2.md)。实施时已确认一项调整，控制器下发升级目标版本时，模拟设备持久化并回报该版本，项目代码与本地原厂素材不变。

**首个目标是欧版 U-LTE Pro（`ULTEPEU`）。** 普通 Linux 主机实现 UniFi 协议和必要的设备行为，OLED 使用从本地参考固件导入的原厂点阵字体和图像。无需运行原厂程序、加载原厂内核模块或启动 MIPS 模拟器。目标拓扑是一台有线 Linux 主机、一只 USB 蜂窝模组、一个 UniFi 网关和 LAN 上的 GRE 备用 WAN。建议首版先验证 IPv4。

### 交付顺序

分为两个开发阶段和第三阶段的端到端联网验收。三阶段各有独立通过条件，详见[实施与验收](#5-实施与验收)。

| 阶段 | 使用的模组 | 交付物 | 通过标准 |
|---|---|---|---|
| 一 · 展示、纳管与隧道 | Mock modem | 原厂素材 OLED、WebUI、ULTEPEU 纳管、真实 GRE | 不插模组即可回放状态，测试网关创建备用 WAN，GRE 内层双向收发可验证 |
| 二 · 真实设备与双向控制 | SIM7600 | udev 绑定、QMI / MBIM 适配、状态上报、PIN 与 APN 等控制 | 指令能到达目标设备，读取实际结果并同步给控制器、WebUI 和 OLED |
| 三 · 联网与切换 | 已验证的真机组合 | GRE 到蜂窝的转发、DNS、路由隔离、主备切换 | LAN 客户端能经蜂窝联网，主 WAN 恢复后回切，失效时无旁路 |

### 仿真边界

这里将“ULTEEU”理解为欧版自备 SIM 的 U-LTE Pro。7.0.110 设备表给出的对应值是 `U-LTE-Pro-EU`、`e612`、`ULTEPEU`，与[公开的控制器设备记录](https://github.com/Kane610/aiounifi/issues/745)一致。暂未找到 `ULTEEU` 作为线上 model 值的依据。初代 `ULTE`、美版 `ULTEPUS` 和上游 U5G Max 仅作对照，首版不自动切换身份。

| 边界 | 首版要实现的行为 | 可省略的部分 |
|---|---|---|
| UniFi 控制面 | 稳定设备身份，首次发现与纳管，周期 inform，配置下发与版本确认，重启恢复，Forget。按目标控制器实际使用的方式支持 Locate 和 LTE 设置 | 原厂 mcad 进程、设备操作系统、交互式 SSH 环境、通用远程命令执行 |
| 蜂窝设备 | 用 Linux 服务管理真实 SIM7600，读取真实状态并转换为控制器所需的字段和事件 | Sierra 初始化流程、uiwwand 私有套接字兼容层、原厂 modem 固件管理 |
| 转发 | 直接用 Linux GRE、策略路由、NAT、DNS 和 MTU 管理承载流量，网关负责主备选择 | 原厂脚本运行环境、交换芯片和整机硬件仿真、热点待机时的探测代答 |
| 展示 | OLED 以原厂位图和字形渲染，WebUI、OLED 和 UniFi 上报共享状态 | ultedisplayd 进程、OLED 内核驱动运行环境、物理帧缓冲设备 |
| 硬件和升级 | 如实标注不支持的实体功能，区分兼容版本和项目版本，遇到未知命令保留脱敏诊断 | PoE 透传、外置天线切换、刷写官方镜像、假装升级成功 |

第一阶段只模拟蜂窝模组。纳管、配置下发、GRE 封装与解封装在隔离的真实测试网络验证。遇到配置未生成、版本或地区限制、额外设备认证要求时，记录失败阶段和控制器版本。控制器只显示设备在线时，备用 WAN 和隧道仍标为待验证。

| 目标 | 可行性判断 | 最大不确定性 |
|---|---|---|
| 独立 Git 历史和选择性复用 | 高 | 保留上游来源、许可与适用测试，替换与热点绑定的行为 |
| U-LTE 纳管及备用 WAN | 需优先验证 | 控制器是否接受对应机型、生成 WAN 并正确下发配置 |
| SIM7600 的 QMI 连接 | 较高 | 具体子型号、USB 组合、网络与固件 |
| SIM7600 的 MBIM 连接 | 有条件可行 | USB 组合可用性以及 MM 是否选用 MBIM 路径 |
| udev 绑定、拔插恢复 | 较高 | 相同序列号、多模组、接口乱序及 NM 版本差异 |
| WebUI 原厂素材 OLED | 驱动有内置图像表和三档字体 | 字形编码、屏幕编号与状态映射、竖屏方向及动态叠加需对照验证 |

## 1. 固件和上游分别能证明什么

本地参考包 `u-lte-emu-20261223.tar.zst` 属于第三方内容，压缩包及其解包产物不入库。通用构建和协议测试不依赖此包，原厂 OLED 验收单独使用本地导入的素材。下表路径相对包内 `u-lte-emu/`。依据限于脚本、二进制中可读的设备表和显示说明，以及包内已有的启动记录。没有执行包内程序。

| 依据 | 观察 | 设计影响 |
|---|---|---|
| `rootfs/usr/etc/.version` 与 `unifi/rootfs/usr/etc/.version` | 分别为 IL.qca956x 7.0.110 和 UMBBE630 8.0.4 | 分开管理两代协议。后者与上游 U5G Max 对应。 |
| `rootfs/usr/lib/libubnt.so.1.0.0`、`scripts/build_flash.py:36`、`run/smoke_test.txt:115` | 设备表有 e611 / ULTE、e612 / ULTEPEU、e613 / ULTEPUS。仿真 EEPROM 选 e613，日志识别为 U-LTE-Pro | 目前的启动记录只能作为美版 Pro 的参考。另行验证欧版与初代。 |
| `rootfs/etc/ltecfg/modem_init.sh:5–23` | Sierra RC76xx 和 WP76xx 分支 | SIM7600 另建适配。原厂初始化、升级和复位操作不移植。 |
| `rootfs/etc/ltecfg/activate_lte_failover_tunnel.sh:10–43,68–157` | 读取 `lte.gre.tunnel.ip` 与 `lte.gre.tunnel.netmask`，检查 ready，从 uiwwand 取地址、DNS、MTU，配置 QMI raw-IP、GRE、MSS、NAT、策略路由与 DNS | 复用网络行为。动态使用配置和 bearer 数据，避免硬编码接口、隧道地址与全局清表。 |
| `rootfs/etc/ltecfg/uiwwand_event.sh:12–22,76–101` 与 `ulte_mca_report.sh:30–43,109–174` | 连接事件激活隧道，另有 activity 事件。ready 可对应 `lte_connected=yes`，有活动时另报 `lte_failover=true` | 独立追踪注册、数据会话、互联网可达、网关切换和实际流量。 |
| `rootfs/sbin/ubntbox`、`rootfs/usr/bin/mcad`、`ulte_mca_report.sh` | 可见 `lte.1.apn`、`lte.1.roaming`、`lte.simpin.*`、`lte.datalimit.*` 等配置名，报告含 `lte_*`、`sim_pin_*`，值类型有字符串、布尔、整数 | 建立配置和上报的两份字段表。脚本输出是 mcad 的输入，最终 inform 层级、类型、缺省值和命令需另行确认。 |
| `unifi/rootfs/etc/mbbcfg/activate_mbb_network_inet_interface.sh` | 使用 `mbb.gre.tunnel.*`，区分 primary_internet 与 failover | U5G 的主 WAN 能力不外推到 U-LTE。 |

[官方备份模式说明](https://help.ui.com/hc/en-us/articles/29887153953559-UniFi-5G-and-LTE-Backup-Best-Practices)确认 LAN 上的 GRE 方案。[欧版 Pro](https://eu.store.ui.com/eu/en/category/internet-solutions/collections/unifi-lte-backup/products/u-lte-pro)支持自备 SIM，[美版 Pro](https://techspecs.ui.com/unifi/integrations/u-lte-backup-pro?s=us)标注 AT&T。欧版是优先验证的候选，具体控制器能否生成备用 WAN 仍待验证。[公开的欧版控制器样本](https://github.com/Kane610/aiounifi/issues/745)也能看到 ULTEPEU 和 LTE 字段，但控制器 API 可能已经做过转换。仅保留字段结构，去掉真实设备和用户数据。

## 2. 自建基线和复用边界

上游评审快照为 [zachdekoning/unifi-hotspot-gateway @ 1743ada](https://github.com/zachdekoning/unifi-hotspot-gateway/tree/1743ada29ad6b34b49789883e27181b8860fcdcb)。评审时本地 main 尚无提交。建议采用单次压缩导入（squash），挑选源码和测试，合并为一个无父提交的初始快照，在提交说明和来源清单中记录上游 URL、完整 SHA、保留组件与改动。后续独立提交，仍可查阅和挑选上游修复。保留[原 MIT 许可及版权声明](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/LICENSE)。固件、rootfs、仿真镜像、原厂图形和真实配置全部排除在版本管理之外。

建议 README 文字

> 如果你希望用手机热点作为 UniFi 的按需备用 WAN，推荐 [Zach de Koning 的 UniFi Hotspot Gateway](https://github.com/zachdekoning/unifi-hotspot-gateway)。本项目基于其工作独立维护，感谢 Zach de Koning 对 UniFi 设备接管、GRE 转发和测试工具的贡献。

| 组件 | 建议 |
|---|---|
| [inform、agent、测试体系](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/docs/architecture.md) | 保留编解码、接管流程框架、鉴权和测试方法。逐机型验证配置应用与 Forget。将配置接收、成功应用和状态反馈分开。 |
| [main.py](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/uhg/main.py#L50-L85) 和 [payload.py](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/uhg/payload.py#L85-L145) | 替换启动与热更新中的 mbb 配置解析、合成 IMEI/ICCID、Wi-Fi 信号和虚拟 SIM。设备身份保持稳定，换 SIM 不应触发重新接管。分开显示项目版本、兼容机型版本和模组版本。去掉模拟升级成功的逻辑。 |
| [datapath.py](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/uhg/datapath.py#L98-L195) | 保留 GRE、nftables、独立路由表与 MSS 的思路。原代码要求 Wi-Fi 网关、假定内层对端为本机地址加一。按实际隧道前缀、网关和会话路由验证，支持无显式下一跳、动态网卡和地址变更。 |
| engine、hotspot、dnsprobe、WebUI 和安装器 | 移除扫描、热点优先级、按目标数拨号、空闲断开、本地代答探测与 Wi-Fi 配置接管。改为真实蜂窝会话、真实 DNS、接管状态与独立的链路自检。 |

## 3. SIM7600、QMI、MBIM 和 udev

推荐使用 Linux 内核驱动、ModemManager（MM）、NetworkManager（NM）和 D-Bus。上层只向 NM 请求连接，由 NM 调用 MM 管理数据会话。通过 MM 读取 SIM、注册和无线状态，用 NM 获取已生效的接口与路由。服务不同时调用 qmicli、mbimcli 或串口脚本抢占连接。仅在确认特定固件缺失必要能力后，评估独占设备的单独后端。

| 验证项 | QMI | MBIM |
|---|---|---|
| 已有依据 | [Linux qmi_wwan](https://github.com/torvalds/linux/blob/master/drivers/net/usb/qmi_wwan.c) 收录 1e0e:9001，多个型号共用。MM 有 [SimTech 端口规则](https://github.com/linux-mobile-broadband/ModemManager/blob/main/src/plugins/simtech/77-mm-simtech-port-types.rules)。 | [Linux 上游提交](https://github.com/torvalds/linux/commit/cc6730df08a291e51e145bc65e24ffb5e2f17ab6)记录 SIM7500/7600 在 1e0e:9003 呈现 MBIM 接口。该提交处理串口，实际数据驱动另查 cdc_mbim。 |
| 实机验收 | 检查 qmi_wwan、MM 端口类型、QMI bearer 与实际出口。覆盖 raw-IP、MTU、静态地址或 DHCP。 | 检查 cdc_mbim、MM 的 MBIM 控制端口和 bearer、实际数据接口与 IP 设置。若退回 PPP，不能算通过。 |
| 风险 | 不同后缀、固件和 USB 组合可能给出其他标识和能力。 | 所核对的 [SimTech 插件](https://github.com/linux-mobile-broadband/ModemManager/blob/main/src/plugins/simtech/mm-plugin-simtech.c)声明 QMI，未声明 MBIM。[通用插件](https://github.com/linux-mobile-broadband/ModemManager/blob/main/src/plugins/generic/mm-plugin-generic.c)有 MBIM 路径，仍需确认实机插件选择、编译选项和连接结果。 |

两种协议分别建兼容性记录，写明完整型号、固件、USB 组合、内核、MM/NM 版本、控制协议、注册、拨号、断线恢复和可用指标。若目标 SIM7600 固件只暴露一种协议，另一种可在第二只兼容设备验证，发布时分开标注。默认不自动修改 USB 组合或刷写模组。

### 设备如何绑定

1. udev 对选定的物理 USB 设备打稳定标签。先用厂商和产品号筛选候选，再看可信且唯一的序列号，缺失或重复时绑定固定 USB 物理拓扑。切换模式时按同一父设备识别，避免取包含接口编号的完整端口路径作为组名。
2. 按 [MM 端口分组](https://modemmanager.org/docs/modemmanager/port-and-device-detection/)给同一模组的相关端口一致的 `ID_MM_PHYSDEV_UID`。保留已有端口角色规则。udev 只做识别，常驻服务监听 D-Bus，启动时也枚举现存设备。避免依赖 ttyUSB2、cdc-wdm0、wwan0 或 Modem/0。
3. [NM 1.56 起](https://networkmanager.dev/docs/libnm/latest/NMSettingGsm.html)可用 [gsm.device-uid](https://www.networkmanager.dev/docs/api/latest/settings-gsm.html) 限制配置文件。旧版本从 [MM Modem.Device](https://github.com/linux-mobile-broadband/ModemManager/blob/main/introspection/org.freedesktop.ModemManager1.Modem.xml) 找到 UID 对应的对象，再通过 [NM Device.Udi](https://www.networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.Device.html) 做当次关联，关闭配置自动连接，向 [ActivateConnection](https://networkmanager.dev/docs/api/latest/gdbus-org.freedesktop.NetworkManager.html) 显式传目标设备。热插拔后重新解析，匹配不唯一时禁止拨号。
4. 拔出立即让出口不可用，清理本项目的旧路由、DNS 和会话状态。对晚到的旧设备事件做隔离。插入、重启服务或恢复供电后重新绑定并核对 SIM，防止意外在另一张卡上漫游或消耗流量。

### 蜂窝与转发验收范围

- **连接管理** 覆盖缺卡、PIN/PUK 和剩余次数、注册与拒绝原因、漫游策略、APN 自动或手动、鉴权、拨号、超时退避、掉线重连和换卡。PIN 错误停止自动尝试。对控制器和本地都能设置的项目显示来源及实际生效值，只有验证过的下发字段才执行。
- **真实数据** 按能力提供运营商、MCC/MNC、RAT、频段、小区、RSSI、RSRP、RSRQ、SNR 或 SINR、IP、DNS、MTU 和流量。未提供的指标标记未知。WebUI 与日志隐藏敏感标识，PIN、PUK 和 APN 密码不回显。流量按 SIM 和账期持久化，处理计数器归零，区分探测与转发流量。软限提示、硬限停用和恢复需单独验收。
- **备用链路** 默认保持数据会话，允许 UniFi 实际探测，预计有少量待机流量。注册成功、会话建立、互联网可用和业务切换分别记录。缺少网关明确切换事件时，只显示经测量的流量活动和推断状态。单个心跳不算接管。自检仅验证蜂窝路径，完整切换需在测试网关断开主 WAN 再恢复。
- **隔离** 按 [MM bearer 的 IP 方法](https://modemmanager.org/docs/modemmanager/ip-connectivity-setup-in-lte-modems/)处理地址配置。由 NM 将 WWAN 路由放入[独立表](https://www.networkmanager.dev/docs/api/latest/settings-ipv4.html)，项目负责 GRE 转发规则、出口限制和隧道 DNS。GRE 与主动蜂窝探测在 WWAN 断开时都不能绕回主 WAN。管理流量保留在有线 LAN。检查 DNS、MTU、TCP MSS、大包、地址重叠和意外 IPv6 默认路由。仅 IPv6 的 APN 需另验 IPv4 转换能力。

## 4. WebUI 模拟 OLED

`rootfs/lib/modules/4.4.153/ssd1317fb-spi.ko` 内置说明明确面板为 128×64，支持方向、信号格、进度条和反显。`run/smoke_test.txt:69–71` 显示启动方向为竖屏、帧缓冲 1024 字节。`rootfs/usr/bin/ultedisplayd` 使用 /dev/oledchar，读取无线、SIM、流量、Locate 和隧道活动。

### 原厂素材和渲染

本次核对的 7.0.110 驱动文件 SHA-256 为 `2e6fb8b4301a7b825975580aba04118e2f3c3b67204f374966c4ff3e5cf53f09`。驱动内置说明中，`%j` 选择 6×8、5×8、8×8 字体，`%s` 按编号和屏幕方向加载内置图像，`%u` 更新信号格。已确认这些显示能力，尚未解码或导出素材，也未对照实机画面。

1. **离线导入。** 第一阶段从本地参考包静态读取驱动数据，核对版本、字体字形、图像编号、尺寸、方向和位序。用 `ultedisplayd` 中的布局信息核对状态与画面的对应关系。保留来源摘要和素材索引，确保同一输入可重复导入。运行时只需要导入后的数据。
2. **素材隔离。** 本地约定 `.local/oled/` 存放字体、图像、索引及对照帧，排除在 Git、发布包和公开测试产物之外。仓库可保留导入逻辑、格式说明与合成测试数据。WebUI 缺少素材时显示导入提示，保留其他功能，原厂 OLED 验收标为未通过。
3. **单色渲染。** 在 **64×128** 竖屏画布上按原厂像素坐标合成屏幕底图、原厂点阵字形、0–5 格信号、进度条和 Locate 反显。关闭插值并按整数倍缩放。Mock 标识和额外诊断文字放在屏幕外，避免遮挡原厂画面。
4. **对照验收。** 第一阶段用固定时间、用量和信号的 mock 场景逐帧检查方向、字距、裁切、动态区域和状态切换。单独核对静态位图和动态叠加。记录缺少对照帧的画面，未经核验的画面不标注像素级一致。状态过期时清除旧信号与在线提示。

### 界面状态与实际链路

| 已知事实 | 建议界面 | 验收要点 |
|---|---|---|
| 绑定设备消失 | 模组离线 | 旧信号失效，撤销蜂窝出口，保留 LAN 管理 |
| 模组存在，SIM 缺失或锁定 | 插卡、PIN 或 PUK 提示 | 状态可区分，显示可用的剩余次数 |
| 已注册，尚无数据会话 | 正在连接或显示拨号错误 | 信号良好也不能显示已联网 |
| 会话存在，互联网探测失败 | 蜂窝不可达 | 区分运营商侧故障与 GRE 未配置，禁止本地伪造探测成功 |
| 蜂窝可达，GRE 尚未就绪 | 蜂窝在线，等待网关 | 独立呈现纳管、隧道和蜂窝状态 |
| 备用路径可达，仅有健康检查 | 待命 | 上报连接状态，保留真实计费流量 |
| 已观察到业务经 GRE 转发 | 正在转发 | 显示实时速率。网关未明确报告切换时标明推断依据 |
| 触发流量限制 | 限速或已停用 | 显示生效策略、账期及恢复条件 |

## 5. 实施与验收

以下均为计划项。当前仅进行静态评估，三个阶段均未开始实施。

### 第一阶段 · Mock modem、原厂 OLED、WebUI、纳管和 GRE

**目标是拔掉所有蜂窝设备也能完整验收这一阶段。** 需要本地 OLED 素材和独立的 UniFi 测试站点。通用开发环境可先做离线回放和 Linux 网络命名空间测试，单独记录真实网关的验收结果。

- [ ] **独立基线。** 按第 2 节选择性 squash 导入，保留来源、推荐、致谢及许可。检查干净构建与发布清单，避免将本地第三方输入打包。
- [ ] **统一模组接口。** 用一份带时间戳、设备标识、会话代次和数据来源的状态快照驱动上报、WebUI 和 OLED。将设备当前状态、待应用的配置、操作结果分开。Mock 与真机使用相同的读取、订阅、命令和结果接口，第一阶段无需安装真实模组服务。
- [ ] **可重复的 Mock 场景。** 回放开机、无卡、PIN/PUK、搜索、注册、连接、待命、信号变化、用量、限速、断线及恢复。模拟 PIN 错误、命令超时和重复下发。模拟控制只修改测试状态，不接触物理模组。WebUI 显著标出 Mock，生产模式禁止静默回退到模拟数据。
- [ ] **WebUI 和 OLED。** 完成登录、状态总览、原厂素材导入结果、模拟屏、模组状态、控制器状态、隧道诊断及脱敏事件记录。验证第 4 节画面与状态同步，区分模拟蜂窝状态、实际纳管结果和实测 GRE 流量。
- [ ] **ULTEPEU 纳管。** 在隔离站点完成发现、Adopt、周期 inform、配置确认、重新下发、服务重启和 Forget。确认网关生成备用 WAN，记录脱敏的机型、版本、配置键、字段类型和支持的命令。用 mock 状态验证控制器显示。仅 U5G Max 流程通过时，ULTEPEU 仍标为未验证。
- [ ] **真实 GRE。** 从控制器配置取地址与掩码，确认外层 LAN 两端及内层对端。用测试网关通过隧道向本机或隔离测试端点发起受控请求并接收应答，对照外层 GRE、内层报文和双向计数。验证配置变更后重建、重启后恢复、Forget 后清理。隧道接口显示 UP 或只有模拟计数均不足以通过。
- [ ] **隔离。** 禁止 mock 模式将隧道业务转发到宿主默认出口，禁止代答公网健康探测。没有真实上游时允许控制器把 WAN 判为不可用。在隔离环境内完成内层往返即可，公网连通性留给第三阶段。

[上游曾记录](https://github.com/zachdekoning/unifi-hotspot-gateway/blob/1743ada29ad6b34b49789883e27181b8860fcdcb/docs/architecture.md#4-what-the-gateway-reports)部分 U5G 字段缺失影响整站配置下发。U-LTE 的必填字段需在测试站点独立验证。

### 第二阶段 · SIM7600 及双向状态与控制

**目标是用真机替换 mock 后，复用第一阶段的界面、纳管和隧道逻辑。** 在同一目标设备上验证命令执行与状态回读。此阶段可建立数据会话并读取 IP 参数，LAN 客户端经蜂窝访问互联网留给第三阶段。

| 方向 | 数据或操作 | 验收要求 |
|---|---|---|
| SIM7600 → 服务 → UniFi、WebUI、OLED | 插拔、卡状态、锁类型、剩余次数、注册、运营商、信号、流量、会话、IP 与错误 | 按各显示端支持的字段上报。设备移除、换卡或超时后，旧数据及时失效 |
| UniFi 或 WebUI → 服务 → SIM7600 | PIN 解锁、APN、认证、漫游、连接与断开 | 按来源和能力校验，绑定当前模组与 SIM，防止重复执行。分别验证控制器下发和本地操作 |
| SIM7600 → 服务 → 请求方及状态视图 | 成功、拒绝、超时、当前生效值、锁状态与剩余次数 | 回读实际状态再确认。只传执行结果，PIN、PUK、APN 密码不回传、不写日志、不进测试样本 |

- [ ] 按第 3 节完成 udev 绑定，测试拔插乱序、两只同型号模组、模组消失后重新出现、换卡和服务重启。旧请求不得作用于新设备或新 SIM。
- [ ] 分别记录 QMI、MBIM 的型号、固件、USB 组合、驱动、MM 插件、实际控制协议、注册、会话参数和重拨结果。实际走 PPP 或仅发现控制口不算对应协议通过。
- [ ] 核实控制器对 `lte.simpin.*`、`lte.1.*` 的实际下发语义与可回报字段。建立配置优先级和冲突提示，避免本地与控制器循环覆盖。若某项只能从 WebUI 操作，明确标为本地能力，保留控制器对应的待验项。
- [ ] PIN 下发前先检查当前锁状态，按一次明确请求执行一次，重复 inform、配置重放、重连和进程重启均不得重复试码。错误或结果未知时先回读，停止自动重试。参考 [MM SIM 解锁接口](https://github.com/linux-mobile-broadband/ModemManager/blob/main/introspection/org.freedesktop.ModemManager1.Sim.xml)与 [Modem 锁状态](https://github.com/linux-mobile-broadband/ModemManager/blob/main/introspection/org.freedesktop.ModemManager1.Modem.xml)。失败、耗尽和 PUK 场景优先用 mock 验证，真机用已知正确的 PIN 做解锁回读。
- [ ] 验证无服务、禁漫游、错误 APN、配额耗尽、掉线恢复及跨会话流量累计。逐项对照第一阶段的状态回放，记录模组不提供的指标。

### 第三阶段 · 端到端联网和主备切换

**验收路径为 LAN 客户端 → UniFi 网关 → GRE → Linux 主机 → SIM7600 → 互联网，包含回程。** 禁用 mock，分别记录每种已具备测试条件的协议组合。

- [ ] 按真实会话配置启用独立路由表、限定出口的 NAT、DNS 转发与 MTU/MSS。验证主机管理流量保持在有线 LAN，蜂窝会话及 GRE 地址变化后能重建路径。
- [ ] 主 WAN 正常时记录备用 WAN 真实探测和待机流量。断开主 WAN 后从 LAN 客户端验证 DNS、HTTPS、大包和低流量长连接。对照网关切换事件、GRE 和 WWAN 两侧计数及实际出口，排除宿主默认路由旁路。
- [ ] 恢复主 WAN，确认业务回切、蜂窝回到待命。再测试拔模组、失去信号、会话中断、DNS 失效、流量硬限和恢复。验证备用 WAN 真实失效、隧道无旁路、管理网仍可达。
- [ ] 记录切换与恢复耗时、丢包、待机用量、跨重启状态和异常原因。建议多轮切换与 24 小时稳定性测试，卸载后核对宿主网络恢复。

### 依赖、交付记录与估算

每阶段保留环境版本、脱敏用例、实际结果和未通过项。第一阶段记录网关型号、UniFi OS、Network 版本、原厂素材来源摘要与 GRE 往返证据。第二阶段补充模组和协议兼容矩阵。第三阶段补充不同协议的切换、恢复及稳定性报告。含第三方画面或真实身份信息的原始证据仅保存在本地。

按一位熟悉 Linux 网络的开发者估算，第一阶段约 7–12 人日，第二阶段约 5–9 人日，第三阶段约 4–7 人日，合计 **16–28 人日**。假设测试网关及对应阶段所需的硬件齐备，原厂点阵数据可解析，MM 能直接驱动目标 USB 组合。额外 MBIM 后端、多个控制器大版本、IPv6-only 网络或额外的固件格式适配需另估。稳定性测试按实际经过时间另计。

**当前证据缺口** 尚未解码原厂素材或对照真机显示，尚未在目标 UniFi 网关验证 ULTEPEU 纳管与 GRE，评估时环境也未枚举到 SIM7600。第一阶段可在没有 SIM7600 的情况下开展。

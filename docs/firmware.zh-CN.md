# U-LTE Pro EU 7.0.110 固件对照

本文根据本地参考包 `u-lte-emu-20261223.tar.zst` 内的 `u-lte-emu/rootfs` 整理。脚本默认位于 `etc/ltecfg`。除文件偏移外，地址为大端 ELF 虚拟地址。所列 `uiwwand` 代码为 MIPS32r2，`mcad`、`ubntbox`、`ultedisplayd` 等含 MIPS16 代码，函数指针最低位可表示指令模式。分析时未运行原机程序。

## 控制器下发版本核对（2026-12-27）

**官方镜像和本地参考镜像逐字节相同。** [站点记录](stage1.md)中用户发起升级后，项目的上报值从 `7.0.110` 变为 `7.0.110.16137`。Mock 和 SIM7600 各自保存的目标版本均为后者，来源均为控制器。项目只保存目标版本，本次按该版本从[官方下载页](https://ui.com/download/software/u-lte-pro)另行取包核对。

| 证据 | 核对结果 |
|---|---|
| [官方发布记录](https://fw-update.ui.com/api/firmware/348e6514-2b72-4bbb-b8e9-d42e8e714f6d) | ULTE 正式版 `v7.0.110+16137`，2025-03-25 发布。 |
| 两份镜像 | 均为 9,375,777 字节，SHA-256 均为 `b9a5dd4880c77ae3d82b2cc9c2135a282c7f3c93c916459198a88ac6e303950a`，与官方记录一致。 |
| 镜像头和根文件系统 | `UBNT` 头记录 `IL.qca956x.v7.0.110+16137.250220.1055`。根文件系统的 `usr/etc/.version` 为 `7.0.110`，`usr/etc/.build` 为 `16137`。 |
| 解包对照 | 内核及内嵌 CPIO 与参考包中的对应原始数据逐字节相同。对照 `rootfs` 目录，846 个普通文件的路径和内容、452 个符号链接的路径和目标全部一致。比较链接目标时去掉 CPIO 末尾的 NUL。 |

[官方说明](https://community.ui.com/releases/UniFi-LTE-7-0-110/50111354-af4e-4385-a4e0-851adc93db84)仅提到设备稳定性改善。本地参考已包含这一构建，纳管、SIM PIN、LTE 状态机、用量、事件、GRE 和 OLED 均无新增差异。两份相同镜像无法说明相对更早版本的稳定性改动。

**已修复**　默认发现报文、普通 inform 和事件 inform 统一使用 `7.0.110.16137`。已保存的控制器版本仍优先。收到与当前上报值相同的升级指令时，保留原版本来源，不重复记录模拟升级。

**待验证**　站点日志没有记录控制器判定可升级的原因。下次在隔离站点使用全新 Mock 状态，核对首次发现、纳管和重启后是否仍提示升级。若后续收到不同构建，先比对官方摘要和镜像，再分析有变化的脚本与程序。管理页可进一步区分参考版本、实际上报值和版本来源。

## 如何复核

在仓库根目录用 Bash、GNU tar、zstd 和 xz 复核。`cmp` 成功时无输出，退出码为 0。以下偏移仅用于上表中的确切构建，最后一条命令应输出内嵌 CPIO 的 SHA-256 `dd920b96151fb819c7d630627be772d2cacb4a9bb4af5983e50dcee26b688823`。

```bash
set -euo pipefail
mkdir -p .local/firmware
dir=$(mktemp -d .local/firmware/ULTE-7.0.110.16137.XXXXXX)
name=IL.qca956x_7.0.110+16137.250220.1055.bin
curl -fsSL --proto '=https' "https://dl.ui.com/unifi/firmware/ULTE/7.0.110.16137/$name" -o "$dir/$name"
tar --zstd -xOf u-lte-emu-20261223.tar.zst --occurrence=1 "u-lte-emu/$name" > "$dir/reference.bin"
sha256sum "$dir/$name" "$dir/reference.bin"
cmp "$dir/$name" "$dir/reference.bin"
dd if="$dir/$name" iflag=skip_bytes,count_bytes skip=337042 count=9038463 bs=1M status=none |
  xz -dc --format=lzma | tail -c +$((0x3a8cc0+1)) | xz -dc --format=lzma --single-stream | sha256sum
```

核对版本、兼容规则和上报行为时，已导入 OLED 素材可跳过第二条命令。

```bash
uv run --frozen python -m tools.verify_firmware u-lte-emu-20261223.tar.zst
uv run --frozen unifi-lte-plus import-oled u-lte-emu-20261223.tar.zst
uv run --frozen python -W error -m unittest tests.test_firmware tests.test_control tests.test_events
```

[校验器](../tools/verify_firmware.py)核对 16 个文件的 SHA-256，用版本和构建号复核默认上报值，并检查状态表、信号文字与阈值、硬限预留量。[回归测试](../tests/test_firmware.py)覆盖事件顺序、字段类型、时间边界和选定画面的像素摘要。下文列出静态分支，控制器与 SIM7600 上的观察结果见[阶段二记录](stage2.md)。

| 环节 | 代码落点 | v1.0.0 行为 |
|---|---|---|
| 配置与指令 | [解析](../ulte/settings.py)、[纳管状态机](../ulte/agent.py) | 分开记录接收和应用版本。PIN 验证与 profile 操作需核对回读。 |
| 射频和数据 | [采样](../ulte/cellular/reader.py)、[会话](../ulte/cellular/connection.py) | MM、NM 代替原机 SWI 接口。独立显示初始 EPS、普通承载及已配置的主机地址。 |
| 事件与统计 | [通知](../ulte/events.py)、[映射](../ulte/firmware.py)、[系统](../ulte/system.py)、[载荷](../ulte/payload.py) | 按实际观测生成通知。兼容 11.1.65 的 PIN 别名另行输出。 |
| 显示 | [OLED](../ulte/oled.py) | WebUI 和访客屏共用同一帧。保留 IP、MAC、页面节奏和定位动画。 |
| 隧道 | [有线端](../ulte/nethelper.py)、[蜂窝端](../ulte/forward.py) | 保留有线网关选择、MSS 上限和 IPv4 转发。使用独立策略表和 nftables 规则。DNS 转交首个可用运营商地址。 |
| 硬件差异 | [实机后端](../ulte/cellular/backend.py) | 显示外置天线和 PoE 直通的配置值，不驱动原板 GPIO，也不合成 GPIO 回读。 |

## 下发路径

- `mcad` 0x40df5a、0x40e0ac–0x40e106、0x40e520–0x40e5da、0x409a04–0x409ba6 读根对象的 `_type=setparam` 与字符串 `mgmt_cfg`、`system_cfg`。系统配置校验含 `users.1.status`、`netconf.1.status`、`sshd.status` 三键是否存在，成功后调用 `apply-config`。0x40d110–0x40d12c 常规载入时 `mgmt.cfgversion` 覆盖 `cfgversion`，默认 `?`。0x412454–0x41246e 按字符串上报。版本回报本身不能证明蜂窝链路已建立。
- `ubntbox` 0x574bd4 表项为 `lte`，标志 0、启动回调 0x46ba09、增量回调 0x46bc15。0x46ce22–0x46ce88 以 `%s.status` 和标志位构造常规启用条件，故缺 `lte.status` 默认关。0x43192c–0x431a2a 检查启用后调用插件。通用布尔 `libubnt.so.1.0.0` 0xc44c、0xb7d0、0x601d0/0x601ec 的真值为 `on/enabled/1/enable/active/true`，假值为 `off/disabled/0/disable/inactive/false`，忽略大小写，其他值回退调用方缺省。
- `ubntbox` 0x46b33c–0x46b916 依次构造可选 `verify-pin`、可选 `set-profile`、`set-thresholds`、可选 `set-data-saving`，写入 `/etc/uiwwand.json` 数组。0x46bc14–0x46bc8a 中 `lte.1.status` 或 `lte.burnin.enabled` 变更时退出增量处理。其余按变更组生成 `uiwwand-ctl` 调用。文件载入和在线控制共同进入 `uiwwand` 0x40a1ec，分别传执行标志 0、1，见 0x40e158–0x40e440、0x40a778–0x40a790。在线请求的 `method` 为字符串，参数位于 `params`，成功返回 `result`，失败返回整数 `error`。

| system_cfg 键 | 决策与执行 | 回读或边界 |
|---|---|---|
| `lte.1.status`、`lte.burnin.enabled` | 均默认关。普通路径前者开启才生成上述配置，关闭进入 setup_provisioning，仍注册 uiwwand、watchdog、ultedisplayd。burnin 另走工厂路径。 | `ubntbox` 0x46ba64–0x46bb10。停用和用尽配额的状态不同。 |
| `lte.1.externalantenna`、`lte.1.poepassthrough` | 默认关，分别写 GPIO1、9，0x46a7f0–0x46a88a。 | 脚本 100–103、165–166 读 GPIO 得 `lte_ext_ant`、`lte_poe`。无该硬件时不应把期望值当回读。 |
| `lte.failovermode` | 0x46ba82–0x46ba8e 用布尔缺省 0 读取，该路径未见使用其返回值。 | `lte_failover` 取决于活动记录。 |
| `lte.1.apn`、`username`、`password`、`auth`、`roaming`，后四键同前缀 | 0x46b34a–0x46b3ba、0x46b4de–0x46b602。e612 未配置 APN 时省去此方法，配置时传字符串 `apn`、可选 `username/password/auth-type`、布尔 `roaming-allowed`，默认真。只有 e611 强制内置 APN 且漫游默认假。 | `get-profile` 为 uiwwand 缓存，0x40b680–0x40b74c。0x406a60–0x406ac0 优先已设配置，未设时采用查到的默认配置。 |
| `lte.simpin.status`、`lte.simpin.pin` | 0x46b3bc–0x46b3e6、0x46b448–0x46b4dc。必须有 PIN 且状态逐字等于 `enabled` 才生成 `verify-pin`，参数 `pin` 为字符串。 | 触发验证，不代表更改卡锁开关。项目在卡确实待解锁时按指令执行，验证值不入配置文件。 |
| `lte.gre.tunnel.ip/netmask` | `activate_lte_failover_tunnel.sh` 10–45、68–104、157–167。默认 100.127.173.120 和 255.255.255.254，要求 ready、LAN 地址和 br0 网关，后者为 GRE 外层远端。 | 未见读取 `lte.gre.tunnel.peer`。脚本 108–154 用独立路由表 3、NAT、DNS，MSS 取 1436 与蜂窝 MTU 减 40 较小者。 |

### 独立控制命令

`mcad` 0x40e82c–0x40e846、0x40f706–0x40f912 读 `_type=cmd`，`cmd` 和各 `lte-…` 字段均在根对象。0x40f8c2–0x40f8ec 才封装为内部方法。没有发现把所有内部查询方法直接开放给控制器的证据。

| cmd | 参数与分支 |
|---|---|
| `lte-verify-pin` | 0x40f716–0x40f770 要求字符串 `lte-pin-code`，转 `verify-pin` 的 `pin`。 |
| `lte-set-profile` | 0x40f772–0x40f874 要求字符串 `lte-apn`，可选 `lte-username`、`lte-password`、`lte-auth-type` 字符串。另取 `lte-roaming-allowed`，此命令默认假，布尔或整数非零为真。见 libubnt 0x1c9d8–0x1ca66。 |
| `lte-check-connectivity` | 0x40f878–0x40f888 启动 `ulte_connectivity_check.sh` 5–14。绑定 wwan0 单次探测，仅成功发 EVENT_CONNECTIVITY_DETECTED，状态取小写。 |
| `lte-reset-usage` | 0x40f88a–0x40f8ac 识别名称，调用 json_object_set_new 时首参为零，随后跳过写文件和控制调用。内部 `reset-usage` 确有清零逻辑，见 uiwwand 0x40a568、0x409460、0x4109d4。静态路径不能证明该控制器命令会清零。 |
| `locate`、`set-locate`、`unset-locate` | 0x40e980–0x40e99c、0x40edbe–0x40edd6、0x40eee0。首个走 led-locate 30 秒，后两个按原命令单独传给 syswrapper。 |

### 认证与 SIM

`uiwwand` 0x408620–0x408930 只按大写 `PAP`、`CHAP`、`PAP-CHAP` 映射 1、2、3，其他回读 `NONE`。0x41b0a4–0x41b1f0 比较配置，SIM 不兼容会跳过设置或自动连接。0x41aef0–0x41b038 以 QMI SWI profile 1 写 APN 和非空认证信息、PDP 类型 0 即 IPv4。0x416108–0x416138 传漫游 0 即 allowed，1 即 home-only。SWI 接口属原机实现，SIM7600 必须另做生效验证。

`uiwwand` 0x408ca4–0x408d5c、0x40c1e0、表 0x433280、0x41b1f8–0x41b268 区分载入配置与即时验证。0x4163b8–0x4164cc、0x40c2b8–0x40c4c8 检查状态有效、锁开启、未验证、未阻塞、剩余次数非零、ICCID 非空、PIN 长度 4 至 8。剩余次数不等于 3 时，`uiwwand_bad_pin.sh` 20–26 检查同卡同一错误 PIN。验证结果见 0x4162cc–0x416394、0x40c4d0、`uiwwand_event.sh` 96–100。未证实原机严格校验仅数字。

0x418548–0x4186e4、跳表 0x41f7a4、libqmi 0x244fc4 和 0x407924–0x407c78 确认 `sim_pin_lock/verified`。待验为真/假，已验为真/真，未开启 PIN 为假/真，阻塞或永久阻塞为真/假。只转发 PIN1 剩余次数，与 PUK1 次数分开。成功就绪不表示次数为零。SIM 信息未就绪或处于验证中可返回错误。

### 用量

- `ubntbox` 0x46b3d8–0x46b406、0x46b604–0x46b77a。软硬限为 `lte.datalimit.soft/hard`，默认 0，按无符号十进制字节读。hard 严格大于 1 GiB 时扣 100 MiB 得有效限额，见 0x46b9a8、0x46ba04。内部 `limit` 为有效限额的字符串。通知先加入 soft，若 soft 小于有效限额再加两者向下取整中点，再顺读 `lte.datalimit.threshold.1` 至 `.8`，遇缺即止，每项为 soft 乘百分数除 100 向下取整的字节字符串。`startday` 转整数 `cycle-start-day`。uiwwand 0x4096c4–0x409848 读至多 10 项并排序，起始日超出 1–31 回退 1。
- 0x46b77c–0x46b82e 固定 `activity` 的 window 60、threshold-high 字符串 8192、threshold-low 字符串 4096、monitor-tx 真。0x46b830–0x46b900 在 `lte.datasaving.limit.monthly/activity` 任一存在时构造 `set-data-saving`，对应 monthly-limit/activity-limit 字节字符串，可选 `lte.datasaving.throttle.tx/rx` 为整数 kbit/s。内部回读 `get-thresholds` 0x409ac4、`get-data-saving` 0x40a070。普通上报只取用量和节流状态，事件条件见[事件说明](events.md)。

## 无线与最终 inform

`uiwwand` 0x407738–0x407814 取状态名称、去掉 `STATE_` 并小写。`ulte_mca_report.sh` 5–10、30–43、105–176 仅在有进程且不处于 modem_init 时输出非空键值。ready → `yes/home`，data_limit → `no/suspended`，其余 → `no/searching`，分别为 `lte_connected/lte_radio`。即使漫游也沿用该分支。根字段 `lte_pdptype` 固定 `IPV4`。ready 且隧道状态文件首字符为 1 才输出布尔 `lte_failover=true`，其他情形省略。

- `uiwwand` 跳表 0x41dbc0、0x407de4–0x408420 中 mode 按 0 至 6 为 `unknown/CDMA/GSM/HDR/WCDMA/LTE/TDMA`。脚本 45–68、131–149 把 mode 复制到 `lte_mode`、`lte_radio_mode`、`lte_rat`。0x419214–0x4192d4 和 0x40813c–0x408304 的 LTE 分支使用有符号 RSSI、RSRQ、RSRP 整数，通常分别以 dBm、dB、dBm 表示，SNR 乘 0.1 得实数。脚本只读不输出 snr，sinr 在 HDR 支路 0x408010。LTE 不补 `lte_sinr`。
- 0x41e308 的 LTE 分支 0x40bf24–0x40c058 对 RSRP 和 RSRQ 分别计算严格高于多少个门限，两档取较大值。0x432908 取 −125、−115、−105、−95、−85，0x432920 取 −125、−16、−13、−10、−7，末尾各有 0 哨兵。正常负值输出 0 至 5 档，等号留在低档，−105/−10 得 3。缺测策略需按 SIM7600 单独处理，不能把未知当 0。
- 脚本取 `signal` 字符串。0x4083b0–0x408420、0x40bb48、0x41e2f0 的 0 至 5 档依次为 `No signal strength (0)`、`Very weak signal strength (1)`、`Weak signal strength (2)`、`Good signal strength (3)`、`Strong signal strength (4)`、`Very strong signal strength (5)`。独立整数 `signal-bars` 供其他消费者使用。
- 0x419478–0x4194fc、libqmi 0x74a40 和表 0x246d88 取当前活动频段昵称，例如 `eutran-3`。0x415b1c、0x415b68、0x415ca8 取 3GPP 小区 ID 与当前 PLMN 名称，后者为 `lte_networkoperator`，另有 SIM SPN。0x418ce4 取 SWI 收发信道。脚本输出 `lte_rx_chan/tx_chan`，未输出单独 `channel`。0x415914–0x4159d0 的 service-status、cell-access-status、sim-reject-info 对应 libqmi 表 0x246968、0x2463e0、0x2462c0，例值依次为 `available`、`all-calls`、`available`。
- 0x40894c–0x408c9c 的 `get-profile` 返回当前缓存，脚本 69–88、109–121 取 APN、用户名、密码、认证类型，未转发 roaming-allowed。`get-default-profile` 按 valid 决定是否附四项，并返回 valid 和 carrier_id。0x40dbf8–0x40dcf8 的 APN 列表元素含字符串 apn、username、password、type 和整数 authtype。应避免把认证信息复制进项目日志、界面或未纳管上报。

`mcad` 0x40bc38–0x40bc64 新建根 JSON 后调用 0x412150。0x40bd8e–0x40bdc8 可追加 `inform_as_notif=true`、`notif_reason=event`、`notif_payload`，0x40be6a 序列化同一根对象。普通 noop 的 interval 限于 10–300，`inform_min_interval` 整数 10，见 0x40d03a、0x40df92–0x40dfc2、0x40be22。immediate 另有分支。

| 最终根字段 | JSON 类型与证据 |
|---|---|
| `sim_pin_lock`、`sim_pin_verified`、`lte_ext_ant`、`lte_poe`、`lte_sim_incompatible` | 布尔。0x4121a6–0x412206、0x412252–0x412284 对脚本值 atoi 后取真假。 |
| `sim_pin_tries_remaining`、`lte_sim_mcc`、`lte_sim_mnc` | 整数。0x412208–0x412234、0x412286–0x4122e0。MNC 前导零不保留。 |
| `lte_failover`、`lte_apn_list` | 前者只在脚本输出 true 时为布尔真。后者按 JSON 解析，失败跳过。0x412236–0x412250、0x4122e2–0x4122f8。 |
| 其他非空输出 | 0x4122fa–0x412354 走 json_string，包括 IMEI、ICCID、信号、`lte_rxbytes/txbytes` 十进制字节串和 `lte_default_carrier_id`。`lte_saving`、`lte_default_profile_valid`、`lte_hplmn_denied/serving` 均为字符串 `"0"/"1"`。jshn 0x40158a–0x401598 用十进制输出布尔，jshn.sh 159–162、212–214、269–276 保留此值。 |

脚本列出但未见赋值的 `lte_enabled`、`lte_bw`、`lte_status` 等通常不会出现。没有发现额外 `lte_is_sim_pin_*` 或 `lte_sim_pin_tries_left` 的生成证据。以上是该版本原机静态路径，无法证明 UniFi API 会按原始字段展示。

## 完整状态映射

`uiwwand` 事件名表 0x4326e0，状态名表 0x43270c，初态 0x43289c 为 1。0x406efc 读取 0x432730 + 4 × (10 × 旧状态 + 事件号)，共 18 个非零格。表内略去 `STATE_` 和 `EVENT_`。未列格包括 UPDATING 整行均忽略。已有待处理事件时新事件会跳过，见 0x406f6c–0x407068。

|旧状态|事件 → 新状态|
|---|---|
|MODEM_INIT|MODEM_READY → SIM_ACTIVATION|
|SIM_ACTIVATION|SIM_READY → SEARCHING，CONNECTED → READY，SIM_REMOVED → SIM_ACTIVATION|
|SEARCHING|REGISTERED → CONNECTING，CONNECTED → READY，SIM_REMOVED → SIM_ACTIVATION，DATA_LIMIT_REACHED → DATA_LIMIT|
|CONNECTING|UNREGISTERED → SEARCHING，CONNECTED → READY，SIM_REMOVED → SIM_ACTIVATION，DATA_LIMIT_REACHED → DATA_LIMIT|
|READY|UNREGISTERED → SEARCHING，DISCONNECTED → CONNECTING，SIM_REMOVED → SIM_ACTIVATION，DATA_LIMIT_REACHED → DATA_LIMIT|
|DATA_LIMIT|SIM_REMOVED → SIM_ACTIVATION，DATA_LIMIT_CLEARED → SEARCHING|

0x406dd8–0x406ed8 先写新状态、调用事件处理器，再异步运行 `uiwwand_event.sh event EVENT_* STATE_*`。通用通知使用大写全名和新状态。0x407738–0x407814 的 `get-state` 跳过前 6 字符再逐字 `tolower`，得到小写 `ready` 等。连接性通知直接用此小写值。

## 动作与通知

- `uiwwand_event.sh` 6–24 先发 `EVT_LTE_Event`，CONNECTED 再激活隧道、首次持久化激活状态、调用 `ulte_connectivity_check.sh`。后者 5–14 先取状态，再绑定 wwan0 单次探测 ping.ui.com，仅成功发 `EVENT_CONNECTIVITY_DETECTED`，状态通常为 `ready`。控制器 `lte-check-connectivity` 也触发此脚本，见 `mcad` 0x40f878。
- REACHED / CLEARED 在 0x406c20 / 0x406c74 经 0x43328c / 0x433290 间接调 0x41b26c / 0x41b2b4。分别设置 / 清除阻止自动连接标志，并异步调用 WDS autoconnect，状态参数 0 / 1，恢复时附 roaming，见 0x416008–0x416174。接着脚本 6–10、32–49 先发通用事件，REACHED 再将 wwan0 置 down，读取 `sum-total`，发 `EVT_LTE_HardLimitCutoff`，只带 softlimit 和 excess。CLEARED 将接口置 up。脚本调用顺序明确，WDS 结果与网络到达顺序未验证。
- 96–133 行另有 `EVT_LTE_PinVerified` 的 valid/retries，`EVT_LTE_SimIncompatible` 的 mcc/mnc，以及 `EVT_LTE_DefaultProfileSet`。后两者短暂等待纳管连接，最长约 30 秒。原脚本可能发送 APN 凭据。当前实现不构造默认配置凭据事件。
- `usr/bin/mca-custom-alert.sh` 22–35、44–54、97 排除默认和未知设备，所有 `-v` 值均为字符串。`mcad` 0x4109cc–0x410ac8 再检查 managed/upgrade（2/4）且非默认，加载事件 JSON。0x40bc5e 先装入 LTE 字段，0x40bd8e–0x40bdc8 事件分支再写 `inform_as_notif=true`、`notif_reason="event"`、对象 `notif_payload` 并跳过普通统计。队列重试策略属于项目实现。

## 阈值及流量

1. `ubntbox` 0x46b3d8–0x46b406、0x46b604–0x46b77a 读取 soft、hard（缺省 0）与 startday（缺省 1）。仅 hard > 1 GiB 时 H = hard − 100 MiB，否则 H = hard。limit 取 H，notify 取 soft、H 大于 soft 时附加 soft + floor((H − soft)/2)、连续 threshold.1 至 .8 的 floor(soft × p/100)，缺号即止。字节值均为十进制字符串。
2. `uiwwand` 0x4096c4–0x4097cc 收最多 10 项并排序。比较器 0x40949c 只做低 32 位差，不能假定大值排序可靠。0x40f51c–0x40f7c4 先查非零 H 且新总量 ≥ H，置 limited 并提交 REACHED，直接返回。否则清 limited，提交 CLEARED（由状态表过滤），从槽 9 至 0 找到非零 T 且旧和 < T ≤ 新和，只调用一次 usage，参数为新总量。
3. `uiwwand_event.sh` 26–30、51–74 要求原始 soft、hard 均非空，字符串 0 通过。新和 < soft 才发 `EVT_LTE_Threshold`（softlimit/used），否则发 `EVT_LTE_HardLimitUsed`（softlimit/excess/hard_data_left）。剩余按原始 hard 减新和，下限 0。显式 hard=0 仍可在达到 soft 时发后者，且不会停用。`ulte_common.sh` 3–34 按 1024 换算，截断一位，达到 1000 进下一单位。警报保留空格。
4. 0x4107d8–0x4107f8 每秒调 0x40ff74。0x410230–0x410508 分方向读 wwan0 的 tx_bytes / rx_bytes，只有 prior 非零且 current > prior 才计入差额，首次、回退计 0，任一路读取失败跳过本次；两方向之和用于阈值。0x40e750、0x40eb68、0x40f0ec–0x40f2b8、`wp76xx_migrate.sh` 45–53 显示按 ICCID 保存 rx-total、tx-total、timestamp、timestamp-cycle-start。优先运行缓存，缺失读持久层。每次更新运行 JSON，`uiwwand_stats.sh` 3–14 每 300 秒持久化。0x40f2dc 注册信号号 2，回调日志写 SIGTERM，实际触发信号不按日志断言。
5. 0x409820–0x409848 接受 startday 1–31，越界归 1。0x40e460 和 `uiwwand_time_valid.sh` 3–9 检查 NTP 就绪和时区，另有 0x419764–0x419774 设置模组时间成功后的有效标志。0x41021c 仅有有效时间才调用 0x40f300。将已存起点按本地时间加 1 月经 mktime 求边界，若无起点或 now ≥ 边界，按当前年月、配置日、午夜构造新起点并清双向总量。未见无效月日截至月底或首次早于 startday 时回推上月。历史总量非零却无起点时，0x4100d0–0x410194 另行补起点并保留总量。0x4108b4 更新配置仅复制参数。
6. `ubntbox` 0x46b77c–0x46b7d2 配置 60 秒、仅监测 TX、阈值 8192 / 4096。0x40fcf0、0x41050c–0x410614 累加窗口内增量，剔除年龄 ≥ 窗口的样本。`activity-average` 实为窗口字节和。0x40f7cc–0x40fa44 达高线启动、低于或等于低线停止，中间维持。启动和结束脚本改写隧道状态，结束格式串为 `offllu`，脚本仍落到关闭分支。0x40fa48–0x40fcc4 在非零 monthly 且新和 ≥ monthly，或非零 activity-limit 且此前活动双向累计 > activity-limit 时启用 saving。0x410620–0x4106e0 随后才把本次增量加到活动累计，非活动清零。脚本 76–94 用 wwan0 / gre1 的 CAKE 分别限上 / 下行 kbit/s。
7. 本地 reset-usage 0x40a568 → 0x409460 → 0x4109d4 只清双向总量，保留时间戳，有卡时强制写入。远程 `mcad` 0x40f88a–0x40f8ac 虽匹配 lte-reset-usage，却以空对象走写入并跳过 0x40f8c2–0x40f8e6 的公共提交，远程效果待验证。

## 上报字段类型与采样时长

- `uiwwand` 0x408f18–0x40942c 的 get-usage 返回十进制字符串 tx/rx/sum-total、activity-average、tx/rx-activity，布尔 limited/activity/saving，两时间戳有效才附时戳和日期。`ulte_mca_report.sh` 5–10、30–43、94–98、105–176 在进程缺失或 modem_init 时跳过 LTE 段。ready → yes/home，data_limit → no/suspended，其余 no/searching。只转发 lte_rxbytes、lte_txbytes、lte_saving 字符串。ready 且隧道状态首字为 1 才附 lte_failover=true。lte_pdptype 固定 IPV4。
- `mcad` 0x412150–0x412358 以实际转换覆盖脚本注释。sim_pin_lock、sim_pin_verified、lte_ext_ant、lte_poe、lte_sim_incompatible 为布尔，sim_pin_tries_remaining、lte_sim_mcc、lte_sim_mnc 为整数，lte_apn_list 按 JSON 解析，其他一般为字符串。事件里的 mcc/mnc 仍是字符串。
- 普通 inform 的 sys_stats 包括整数 mem_total/used/buffer、字符串 loadavg_1/5/15 和可选 cpu-load。接口 rx/tx 字节、包、错包、丢包、rx_multicast 为整数。system-stats 的 cpu/mem 为一位小数字符串，uptime 为整数字符串。见 0x413010–0x4130ba、0x4137ea–0x4138c2、0x413bea–0x413c9a。0x412e88 和 0x413cc8 的单调时钟差写 time_ms，0x413d08–0x413d24 用 (time_ms + 999) 整除 1000 写 stats_inform_interval，表示采集耗时。

## e612 的选择顺序

`usr/lib/libubnt.so.1.0.0` 文件偏移 0x2f514/0x2f554 为 U-LTE-Pro-EU / ULTEPEU，同一记录的 0x31ef4/0x321f8 为 e612。两侧 e611、e613 记录间距均为 0x2f4c。守护进程 0x400ed2–400f14 只将 `systemid == "e611"` 单列，e612 和 e613 均走普通分支。e611 未激活时的 HPLMN、301 秒、46/33/37 特例见 0x4013ee–401456，不适用于 e612。

| 优先 | 条件 | 输出 | 证据 |
|---|---|---|---|
| 1 | IsLocated 为真 | 0 页 U 图标与黑屏各 1 秒 | 0x400f16–400f2c、40126c–401280 |
| 2 | card-present 为假 | 37 页 INSERT / SIM CARD | 0x40114a–40115e、401286–401290 |
| 3 | incompatible 为真 | 37 页 CHECK / SIM CARD | 0x401162–401174、401292–40129c |
| 4 | pin-blocked 为真 | 37 页 PUK CODE / REQUIRED | 0x40156e–401582、40129e–4012a8 |
| 5 | 已收到 LTE 配置且 pin-lock 真、pin-verified 假 | 37 页 PIN CODE / REQUIRED | 0x401538–401568、4012b0–4012c2 |
| 6 | /var/run/ipready.br0 首行为空 | 15–18 OBTAINING IP ADDRESS 四帧 | 0x400f30–400f4e、4012c4–4012cc |
| 7 | 未收到 LTE 配置 | 27 PENDING ADOPTION、28 设备 IP/MAC 各 5 秒 | 0x400f52–400fec、4012ce–401340 |
| 8 | get-state 的 state 为 ready | 备用 8→9→7，活动 4→5→3 | 0x401342–4013ec |
| 9 | searching、connecting、sim_activation | 分别 23–26、11–14、37–40 四帧 | 0x401458–40148c |
| 10 | data_limit | 29 CHECK ACCOUNT 与 9 用量各 5 秒，无有效日期则保持 29 | 0x40148e–4014d4 |
| 11 | 其余状态 | 本轮不写屏，之前图像或动画可能保留 | 0x401498→4014d6 |

“已收到 LTE 配置”是 `/tmp/system.cfg` 的 `lte.1.status` 值曾非空，标志在该进程内锁存。静态核对原包 `usr/etc/default-e612.cfg`，没有该键。它与当前是否在线、配置是否 enabled 含义各异。SIM 布尔字段校验类型，无效字段可能保留上次结果。守护进程读四个 uiwwand 请求的位置为 0x401016、401064、4010f4、40118a。显示逻辑和采集逻辑各自按单调时钟约每秒调度，0x40124a–40125e、4014d6–4014ea。0x40186a–4018a2 对相同的显示指令去重。

## 定位、动画及跨进程调度

- `mcad` 0x40edbe–40edd6 比对 set-locate、unset-locate，0x40eee0 调 syswrapper_impl。原包 `usr/etc/syswrapper.sh:2654–2687` 检查忙状态及锁后将 `/proc/ubnthal/status/IsLocated` 写为 true 或 false。此分支没有时限。2647–2653 的 led-locate 走另一脚本。开机 `mcad` 0x40cf76–40cf7e 清标记，0x4126ce–4126ee 反读生成 `locating` 布尔。libubnt 的 system_is_xxx 0x17248–172e4 对 /proc 比较字符串 true。
- 定位先显示 0 页，清 (0,80,80,50) 并裁切。原图亮点只占 y44–69，实际仍为完整 U。随后黑屏、图标交替，延迟各 1000 ms。0x4020e4–402118 中的 %i 只改变局部绘图色。整屏 %m0/%m1 每秒翻转属于 `ubntbox` 0x46ba76–46bac4 的 `lte.burnin.enabled` 老化测试。
- 0x4018e0–40191a 先立即刷 N，再循环 N、N+1、N+2、N+3，逐帧延迟 250 ms。驱动 0x4370–43e8、3e30–3e88 的 %g 先等待再刷，所以首帧 N 约持续 500 ms，之后 250 ms 换一帧。27/28 的动画无立即刷屏，首次 27 延迟约 5 秒。
- `mcad` 0x40e0ac–40e126 在 setparam 解析 mgmt_cfg，读取到 cfgversion 且与旧值不同、旧值为 `?` 时写锁级 7，立即刷 41，随后循环 42、43、44、41，各延迟 250 ms。驱动确有 10 页 ADOPTING 进度条 (11,80,44,4)，见 0x4a08–4a30，未在这条路径使用。锁最高时其他进程的低优先级写可能被忽略，不能由进程内部选择顺序断言屏幕最终效果。固件升级另见 `etc/ltecfg/lteUpgradeProgress.sh:34–43` 和 `modem_init.sh:50–51`。

## OLED 用量、日期与活动状态

- `etc/ltecfg/uiwwand_event.sh:76–84` 将 activity on/off 原子写入 `/var/run/ulte_tunnel_state`。0x400fee–40101a 检查首字节是否为 1。对应 `ulte_mca_report.sh:30–43,171–174`，ready 为 connected=yes、radio=home，同一标志为 1 才输出 lte_failover=true。data_limit 为 no/suspended。脚本 45–67、94–98、144–152 取 signal 文本、收发分量及 saving。事件脚本 86–94 单独处理整形。
- 0x40134e–4013ec 的 ready 计数器 0x41295c 先 +1 再模 15，0–4 显示 4/8，5–9 显示 5/9，10–14 显示 3/7。无有效日期且落在 5–9 时直接置 10。saving 仅覆盖 4/8 的下半部。data_limit 用独立的 0x412950 先 +1 再模 10。两者跨分支保留，稳定时每页约 5 秒，首次从 1 起算。
- `uiwwand` 0x408f58–409058 对 rx-total 和 tx-total 作 64 位加法，sum-total 为十进制字符串。0x409184–40927c 以 localtime_r 和无补零的年/月/日生成 date、date-cycle-start。显示端 0x4011d4–401240、401ae0–401b18、401c54–401c90 取二者首个 / 后的部分，拼成起始至当前，如 `12/1-12/26`。两日期任一无 / 则该次格式化失败。
- 0x401b1a–401c52、401caa–401cae，常量 0x401cf0–401d08，单位表 0x4024a0。少于 1024 B 保留 B，否则只要值加 0.5 大于 999 且还有下一单位，就除 1024，依次 KB、MB、GB、TB。先取 h = floor(值 × 100 + 0.5)，再以 h / 100 浮点格式化。h 能被 100 整除或 h≥10000 时取 0 位，余下若 h 能被 10 整除或 h≥1000 则取 1 位，否则取 2 位。数值串与单位共少于 7 字符时插一个空格。

## 字形与像素

坐标为左上原点的 (x,y)，矩形为 (x,y,w,h)。0x400df2 使用方向 3。驱动 .data 文件偏移 0x7de0，0x47bc–485c 加载相对偏移 0x1570 + (2×id+1)×1024 的竖屏图并逐字节取反。0x1c1c–1c94、2020–2104、2160–21dc 对应 64×128，左低位，每字形 8 行。字体 0、1、2 依次为 6×8、5×8、8×8，相对偏移 0x970、0x170、0x1170。居中函数 0x401924–40194c 以字节数计算，左界加上（右界或 64 减左界再减字符串像素宽）除以 2，整数除法向零截断。

- 37 页 SIM 文本先清 (0,67,80,50)。字体 0，首行 y67，INSERT、CHECK、PUK CODE、PIN CODE 的起笔 x 分别为 7、9、2、2，字符串开头均含一个空格。次行 (2,77) 同样含一个前导空格。29 页清 (0,50,80,60)，在 (11,67) 写 ` CHECK `，(5,77) 写 ` ACCOUNT`。字符串偏移 0x2124、217c、21d4、2230、2424。
- 4/8、3/7 居中显示 mode，字体 0，y97。saving 时清 (0,70,60,40)，改在 (8,80)、(17,90) 写 LIMITING 和 SPEED。5/9 日期行字体 1、y66，总量行字体 2、y82，均居中。28 页 IPv4 四段分别在 x 范围 [3,33)、[33,58) 居中，y29、42。MAC 六组大写十六进制位于 x7、26、45，y83、97。见 0x4012d0–40133e 及字符串偏移 0x228c、2338、2394、1e70。访客预览同样完整显示。
- `uiwwand` 0x4083b0–40841c 将同一强度值用于 signal-bars 整数和 signal 文本，0x40bb48–40bbfc 按 0–5 查表。LTE 计算见 0x40bf24–40c058，文件偏移 0x22908 起为 RSRP 阈值 −125、−115、−105、−95、−85 和 RSRQ 阈值 −125、−16、−13、−10、−7，分别数严格超过的阈值并取较大者。显示端 0x4010ce–4010e0 读取整数。
- 驱动 0x4928–4a44、2604–28d0、1de8–1f98。3/7/46 大格起点 x8/9/8，y38，宽 47 高 34，从 i=0 开始每隔 10 像素画宽 7、高 10+6i 的一格，底行 y71。顶底行点 x+2..4，次顶次底点 x+1、5，中间点 x+0、6。亮格填实，暗格保留轮廓。4/8 小格起点 (25,35)，5/9 为 (25,42)，宽 14 高 12，每隔 3 像素画宽 2、高 4+2i 的实心格，未到等级的格全部擦除。

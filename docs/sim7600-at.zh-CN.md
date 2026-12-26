# SIM7600 的 AT 接口与阶段二实现

## 本地资料及适用范围

优先阅读 `SIM7500/SIM7600 AT Command Manual V3.00`，2021-11-18，512 页。补充材料为 `SIM7500/SIM7600/SIM7800 SMS Application Note V3.00`，2022-02-08，15 页。页码均按 PDF 的印刷页编号。

两份文件已逐字节比对，存放在本地工作区 `.local/reference/`。文本索引为 `at-v3.txt` 和 `sms-v3.txt`。文件与索引不进入 Git、源码包或 wheel。其他检出目录需要自行放入相同文件。[SIMCom 下载入口](https://cn.simcom.com/service-929.html) 请求登录。[厂商技术资料目录](https://cn.simcom.com/technical_files.html?filetype=3&pro_cat=0&pro_li=69&time=0) 可查系列资料，本文按本地的 V3.00 原文和当前机器回读核对，未确认登录后的文件与上传件逐字节相同。

| 文件 | SHA-256 |
|---|---|
| AT | `69e4d956898fadcff20986af8dc5596c8eb36f2d048b056ba97310f60471b7c7` |
| SMS | `29052584f331bcd3c40dca90820558f53bc3a0d051749f96594a36d661261c1d` |

## 首次独占读取

在本机 ModemManager 接管前，先检查同组串口和 cdc-wdm 没有其他使用者，再按 USB 父路径和接口号 02 打开主 AT 口。本次设备的 00、01、02、03、04 分别对应诊断、GNSS、主 AT、副 AT、音频，05 对应 QMI 和网络口。实际枚举是 ttyUSB0–4 和 cdc-wdm0。拔插后编号可能整体改变。设备报出的 USB 序列号形似占位值，不用它区分模组。

AT 手册第 19–23 页要求串行化请求并处理命令终止响应。查询以 CR 结束，先剥离回显和空行，只认对应响应前缀，等待独立的 OK、ERROR、+CME ERROR 或 +CMS ERROR 结束。异步上报可能插入命令响应，不能用收到首行当作成功，也不能记录未知整行。超时后先恢复同步。会消耗尝试次数或改变联网状态的操作不自动重发。

运行服务期间只使用 ModemManager 和 NetworkManager 的 D-Bus 接口。ModemManager 负责物理端口、QMI 或 MBIM 协议，NetworkManager 负责主机网络配置。不要在它们持有端口时再启动其他 AT 读写程序或拨号器。参见 [ModemManager 端口识别](https://modemmanager.org/docs/modemmanager/port-and-device-detection/) 与 [LTE IP 配置分工](https://modemmanager.org/docs/modemmanager/ip-connectivity-setup-in-lte-modems/)。

## AT、实机和应用的对应关系

| AT 命令与手册页 | 本机首次读数或语义 | 应用依据和限制 |
|---|---|---|
| CGMI / CGMM / CGMR，47–49 | SIMCOM INCORPORATED、SIMCOM_SIM7600CE-T、LE20B04SIM7600M22 | 以 USB 父设备、Device 标签、Model 和 DeviceIdentifier 共同判断。D-Bus 厂商名也可能来自芯片商，不只匹配厂商字符串。 |
| CGSN、CICCID，49–51、57 | 标识模组与卡 | 控制前复查 SIM 路径和 SimIdentifier，换卡后旧操作失效。UniFi 普通和事件 inform 按真机发送可用的 IMEI、ICCID，含自动发现、手动指定和接管前的首包。本地页面字段预览、日志与诊断省略两项原值。 |
| CUSBPIDSWITCH?，411–412 | 9001，内核枚举 1e0e:9001 | 只确认当前 USB 组合。写入可能触发重枚举，未改 PID。QMI 还须确认主端口类型、qmi_wwan、普通承载和实际网络接口。MBIM 需要另行实测。 |
| CFUN?、CPIN?、SPIC，56–57、63–64 | 功能级 1，卡 READY，SPIC 为 3、10、3、10 | 顺序为 PIN1、PUK1、PIN2、PUK2。MM 报 SIM-PIN2 与 PIN1 已就绪可以同时成立。卡锁是否启用、是否已通过、PIN1 剩余数分开上报，PUK 的次数不替代 PIN1。 |
| CREG?、CGREG?、CEREG?，84–86、184–186、110–112 | 分别 0,3、0,1、0,1 | 第一个字段是上报模式，第二个才是注册状态。电路域被拒与分组域、EPS 本地注册可以共存。只依赖 CREG 会误报离线。语音、VoLTE 和短信可用性均不能由此保证。 |
| COPS?、CNSMOD?，86–88、108–110 | CHN-UNICOM，接入技术 7，系统模式 8 | 本次两条命令分别指向 E-UTRAN、LTE。当前网络来自 3GPP OperatorName/Code，SIM 归属网来自 SIM OperatorIdentifier。不要用归属运营商替代漫游时的服务网。 |
| CSQ，65–66 | 20,99 | 常规 0–31 按 −113+2n 估算 RSSI，边界是截断值。20 约 −73 dBm。99 表示未知，第二项不是信号格数。其他制式的扩展编码不能套用 LTE 刻度。 |
| CPSI?，105–108 | LTE Online，460-01，Band 3，EARFCN 1900 | 本次末尾数值依次为 −89、−953、−694、16。手册可确认 RSRP 为十分之一 dBm，本固件已带负号，得到 −95.3 dBm。不要再次取反。其余列缺统一精度保证，运行时用 MM Signal.Lte 的单位化值，保留 SNR 和 SINR 的区别。 |
| CGATT?、CGACT?、CGDCONT?，186–190 | 已附着，CID 1 活跃，2–6 未激活 | 当时主机 WWAN 接口仍 DOWN。默认附着上下文的存在，不能证明有可用的用户面。连接判据见下节。 |
| CGDATA / CGPADDR / CGAUTH，208–215 | 数据模式、PDP 地址、认证参数 | 不通过串口进入 PPP。仅有 PDP 地址也不能确认主机已配置。认证查询可能返回明文，不采集原始响应。 |

## 一条“已连接”结论需要哪些证据

1. MM 的目标模组满足 VID/PID、型号、主端口类型和驱动组合，SIM 可用，3GPP 为本地或许可的漫游注册。仅短信和紧急服务不算可用数据注册。
2. 唯一的已连接普通数据承载指向这个模组的网络端口。过滤初始 EPS 承载，不接受 PPP。NM 的 Udi 对应同一个 MM 对象，设备为 managed，IP 接口匹配，活动连接有效。
3. NM 的 IPv4 地址已配置。静态法必须与 MM 提供的地址相同，DHCP 法等待主机读回。临时连接还要核对实际 SIM、设备、APN、漫游策略、路由表、DNS 限制和 IPv6 设置。参见 [MM Modem 属性](https://www.freedesktop.org/software/ModemManager/api/latest/gdbus-org.freedesktop.ModemManager1.Modem.html)、[Bearer 属性](https://www.freedesktop.org/software/ModemManager/api/latest/gdbus-org.freedesktop.ModemManager1.Bearer.html)。
4. 公网探测和故障转移单独验证。测试中的“无数据承载”表示当前没有普通用户面连接。即使数据会话成立，也不会自动声明公网可达或 GRE 正在承载业务。

AT 的射频数据用于一次现场交叉核对。当前用户无权调用 GetCellInfo，故没有把首次读取的 Band 3 固定到后续快照。CurrentBands 表示允许频段集合，不能替代服务小区频段。信号格按[固件映射](firmware.zh-CN.md)计算。

## 短信说明的影响

应用说明第 7–11 页区分文本和 PDU、接收存储、读取、删除、写入与发送。CPMS 的三个存储选择分别关系到读删、写发和新消息存放。部分读取会改变未读状态，CMGRD 还会删除。文本模式使用 UCS2 时，号码和正文的编码均需按指令解释，不能把所有字段当普通 UTF-8。语音通话和当前网络状态也可能影响接收或发送。

第 12–15 页及 AT 手册第 226 页起说明 CNMI 的设置与通知。存储通知 +CMTI 只给存储位置和索引，直接通知 +CMT 可能紧跟正文，+CDS 是状态报告。切换通知、字符集或存储会影响其他客户端。现阶段只判断 MM 是否导出 Messaging、Voice 接口，不列出、读取、发送、删除短信，不拨打或接听电话，不把异步正文写入日志。实卡的 PIN 正反例和恢复结果见[阶段二记录](stage2.md)。未做 PUK、电话或短信操作。

# LTE 事件与模组接口

## 触发与验证

设备在完成纳管、应用配置并收到正常 inform 应答后发送通知。通知单独使用一次加密 inform，携带 `inform_as_notif=true`、`notif_reason=event` 和对象形式的 `notif_payload`。事件名写入 `event_string`。普通和事件 inform 都携带可用的 LTE 字段。事件容器省略主机统计。

| 条件 | 事件 | 通知内容 |
|---|---|---|
| 达到提醒值的某个百分比 | `EVT_LTE_Threshold` | 提醒值和已用流量 |
| 达到提醒值且仍有硬限余额 | `EVT_LTE_HardLimitUsed` | 提醒值、超出量、剩余额度 |
| 达到硬限且模组确认会话已停用 | `EVT_LTE_HardLimitCutoff` | 提醒值、超出量 |
| 绑定蜂窝接口的连通性检查明确成功 | `EVT_LTE_Event` | `EVENT_CONNECTIVITY_DETECTED` 和小写 `ready` |
| 模组、SIM、注册、连接或配额状态切换 | `EVT_LTE_Event` | `EVENT_*` 与 `STATE_*` |
| 同一张卡的 PIN 校验有明确结果且与锁状态一致 | `EVT_LTE_PinVerified` | 是否成功和剩余 PIN 次数 |
| 模组明确报告卡不兼容，且提供有效 MCC/MNC | `EVT_LTE_SimIncompatible` | 移动国家码与网络码 |

按[原厂事件表](firmware.zh-CN.md)处理状态变化。仅直接观察到对应转换时才生成事件。连接进入 `STATE_READY`，断开回到 `STATE_CONNECTING`，用尽进入 `STATE_DATA_LIMIT`，解除后为 `STATE_SEARCHING`。未注册时不会把射频信号当作成功连接。

- 百分比按软限乘百分数除以 100 向下取整到字节。连续读取至多八个档位。一次跨多档只发最高档。软限小于实际停用点时，额外设置两者中点提醒。
- 硬限严格大于 1 GiB 时预留 100 MiB。达到实际停用点后先确认会话已停用，发通用状态事件，再发截止通知。超额余额按控制器原始硬限计算，最低为零。
- 提醒分支要求 soft 和 hard 两键都有值。显式 hard=0 时达到软限仍发 HardLimitUsed，继续保持会话。缺失 hard 时不触发该分支。格式化数值按 1024 换算并截断到一位小数，协议使用 GB 等标签。
- 模组活动状态取最近 60 秒的发送增量总和。达到 8192 字节进入活动，低至 4096 字节及以下退出，中间保持原状态。只在 ready 且活动时上报 `lte_failover=true`。这反映本次会话流量，不能单独判断网关主备切换结果。

初次绑定和用量策略改变时以当前读数作为基准。同一配置和账期内，重复快照、计数暂时回落、数据连接重建和重复下发均不会重发同一档。切换 SIM 或账期会清理失效的待发提醒。重置 Mock 账期后，计数从 0 开始，可重新触发。Mock 场景是固定样本，重启默认进入待命。

事件队列最多保留 32 条、15 分钟。待发记录和去重进度随纳管状态原子保存。失败时按 2 至 60 秒退避，重启后恢复，Forget 清空。只有成功解析受信任的 `noop` 响应才算已应答。若响应丢失，重发可能在控制器产生重复事件。当前应答、待发、丢弃和错误状态见 `controller.reports`。

在控制器系统日志核实设备、时间、已用流量和提醒值。站点的推送或邮件需另行核对。实际验证结果见[一阶段记录](stage1.md)与[二阶段记录](stage2.md)。

## 后端接入

- 实现 [ModemBackend](../ulte/modem.py)。`read()` 和订阅回调使用同一份不可变 `Snapshot`。在 asyncio 事件循环内发布。设备重绑、换卡及会话重建时递增 `generation`。同一代次内时间戳不得倒退。
- `configure()` 异步接收已过滤的配置，成功应用后返回同一设备、同一 SIM、同一代次的回读快照。未确认时返回 `None`。不成功、超时或对象已变化时保留旧的应用版本，报告 `modem_not_confirmed`。
- PIN 等一次性操作与可重放配置分离。仅在明确验证并回读后附带 `PinCheck`。不在快照、事件、诊断或日志中写入 PIN、PUK 或 APN 密码。Mock 的解锁动作不接收真实 PIN。非 Mock 后端禁用 `/api/mock`。
- 未知指标使用 `None`。以 `usage_period` 标识稳定账期，`rx` 和 `tx` 提供该账期累计字节。计数不可用时省略账期，界面显示未知并暂停用量提醒。设备路径、IMEI、ICCID 和账期标识均不对 WebUI 暴露。
- [SIM7600 后端](../ulte/cellular/backend.py)按系统总线信号和定时采样刷新。用量按 SIM 和本地账期存储，按每个方向分别计算增量。计数回退重设基线，无完整读数时不估算流量。运营商账单可能与观测值不同。使用本地时区，月份不含指定日期时沿用原机日期归一化逻辑。
- 登录后可见 APN 和会话参数。直接控制命令与配置文件携带的 APN 认证数据仅供当前进程创建易失连接。PAP 和 CHAP 需回读允许的认证方式。新进程缺少凭据时请求重新配置。

## 普通 inform 字段

| 字段 | 类型与来源 |
|---|---|
| `sys_stats.mem_total`、`mem_used`、`mem_buffer` | 整数字节，来自 /proc/meminfo。使用量按总量减可用量计算。 |
| `sys_stats.loadavg_1`、`loadavg_5`、`loadavg_15` | 字符串，来自 /proc/loadavg。可选的 cpu-load 省略。 |
| `system-stats.cpu`、`mem`、`uptime` | 百分比为一位小数字符串，运行秒数为整数字符串。CPU 使用 /proc/stat 增量。 |
| `uptime`、`time_ms`、`stats_inform_interval` | 系统运行秒数、采集毫秒数、向上取整的采集秒数，均为整数。与 inform 发送间隔分开。 |
| `if_table` 和 `port_table` | 实际有线接口的收发字节、包、错包、丢包和 rx_multicast，整数。接口表使用 br0 兼容名。 |
| `lte_rxbytes`、`lte_txbytes` | 当前 SIM 账期累计字节的十进制字符串，不与管理口计数混用。 |

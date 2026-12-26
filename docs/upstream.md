# 来源清单

独立根提交选择性导入 [zachdekoning/unifi-hotspot-gateway](https://github.com/zachdekoning/unifi-hotspot-gateway/tree/1743ada29ad6b34b49789883e27181b8860fcdcb)，完整快照为 `1743ada29ad6b34b49789883e27181b8860fcdcb`。保留 Zach de Koning 的 MIT 许可及版权声明。项目与上游各自维护。

| 上游 | 本项目使用及改动 |
|---|---|
| `uhg/inform.py` | TNBU 编解码，补充长度、加密标记和解压上限检查 |
| `uhg/auth.py` | PBKDF2 密码验证、会话和登录限速，改用限时会话、独立 CSRF 校验和内网来源检查 |
| `uhg/agent.py`、`uhg/config.py` | inform 状态机与键值解析，改用 asyncio、受限发现、分离配置接收和应用、持久化兼容版本 |
| `uhg/sysinfo.py`、`uhg/payload.py` | Linux 状态读取与基础字段，按 ULTEPEU、Mock 与 SIM7600 快照重新组装 LTE 上报 |
| `tests/test_units.py` | 编解码、密码和限速用例，调整包名 |
| 架构说明、`uhg/firmware.py`、网络测试设计 | 参考纳管时序、控制器请求版本跟随与隔离拓扑。没有移植热点引擎、Wi-Fi 配置、探测代答、固件目录轮询或安装器 |

## 互操作参考

- [UniFi Device Adoption](https://help.ui.com/hc/en-us/articles/360012622613-UniFi-Device-Adoption) 与 [Required Ports Reference](https://help.ui.com/hc/en-us/articles/218506997-Required-Ports-Reference) 的发现和 inform 端口。
- [非官方发现协议说明](https://jrjparks.github.io/unofficial-unifi-guide/protocols/discovery.html) 的设备公告与 TLV 结构。实现仅应答受支持的本地发现请求。
- [公开 ULTEPEU API 样本](https://github.com/Kane610/aiounifi/issues/745) 仅用于核对型号、板卡修订与字段类型，未导入用户标识、秘密或原始报文。
- 本地 7.0.110 参考包的 `ulte_mca_report.sh`、`uiwwand_event.sh`、`mca-custom-alert.sh`、`mcad`、隧道配置脚本、`ultedisplayd` 和 OLED 驱动用于静态核对。包、参考二进制、字体、对照帧和运行配置均排除在 Git 与发布包之外。

## 显示数据格式

仅接受驱动 SHA-256 为 `2e6fb8b4301a7b825975580aba04118e2f3c3b67204f374966c4ff3e5cf53f09` 的版本。该 ELF 的 `.data` 位于文件偏移 `0x7de0`。字体 0、1、2 的相对偏移依次为 `0x970`、`0x170`、`0x1170`，每字形按八行存储。每行低位对应左边像素。

图像表从 `0x1570` 开始，每槽 1024 字节，编号乘二后加方向最低位。50 组槽位包含空槽，数量不等同于可用画面数。导入时按驱动行为逐字节反相，渲染使用方向 3 的竖屏槽位。导出 `index.json` 记录来源、槽位和文件摘要。运行时显示缺失或摘要不匹配提示。动态信号、文字和定位动画在内存中合成。

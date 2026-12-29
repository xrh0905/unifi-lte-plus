# UniFi LTE Plus

在 Linux 上用 SIM7600 接入 UniFi Network，兼容 U-LTE Pro EU（`ULTEPEU`、`e612`）的发现、纳管、LTE 配置、统计、事件和 OLED 显示。也可使用内置模拟模组离线调试。

**v1.0.0** 已在 SIM7600CE-T、QMI 和 Network 11.1.65 上完成纳管、配置回读、真实 SIM PIN 验证和事件应答。隔离网关经 GRE 和真实蜂窝出口完成 DNS 与 HTTPS 往返。跨网段站点的 UDM 没有生成网关侧隧道，主备切换仍待联调。详见[实机记录](docs/stage2.md)。

## 启动

使用普通用户，在同一工作目录运行。需要 Python 3.13 或更新版本和 uv。以下命令以 Debian 13 为例。纳管模式需要 iproute2、nftables、sudo、util-linux 和支持 IPv4 GRE 的内核。实机模式还需要 ModemManager、NetworkManager、系统 D-Bus 及相应权限。蜂窝探测使用 `dig` 和 `ping`。

```bash
uv sync --frozen
uv run unifi-lte-plus probe --device ulte-lab
sudo -v
uv run unifi-lte-plus run --interface enp4s0 --modem sim7600 \
  --device ulte-lab --managed-data --allow-control --signal-interval 5
```

把 `enp4s0` 换成接入 UniFi 网关的有线接口，把 `ulte-lab` 换成 ModemManager 的 `Device` 值。可先按 [udev 示例](docs/78-ulte-sim7600.rules.example)给指定 USB 物理端口设一个稳定名称。只有一台设备时，省略 `probe` 的 `--device` 可先确认识别结果。

| 参数 | 行为 |
|---|---|
| `--interface` | 在指定接口启用管理页、UDP 10001 发现、inform 和 GRE。 |
| `--managed-data` | 根据 UniFi 的 LTE 策略建立和维护临时 IPv4 会话，自动选择已回读的 WWAN 接口转发 GRE。可产生蜂窝流量和漫游费用。 |
| `--allow-control` | 在 `127.0.0.1` 增加直接拨号、断开和解锁。局域网页面可设置 Inform 地址与定位。 |
| `--signal-interval 5` | 每 5 秒采样详细信号。已存在的采样器保持原设置。 |
| `--gre-remote` | 在已确认网关实际 GRE 源时指定外层对端。默认使用有线网关。 |
| `--wwan-interface` | 可选，限定蜂窝接口名。默认跟随当前会话。 |
| `--wwan-netns-pid` | 可选，指定持有蜂窝网络命名空间的进程 PID。D-Bus 也须指向同一套 MM 和 NM 服务。 |

程序在终端输出访问地址和首次生成的密码。默认管理页为 `http://<有线接口 IPv4>:8787/`，本机控制页为 `http://127.0.0.1:8787/`，独立屏幕为 `/oled`。HTTP 明文传输，请在可信内网使用。访客可查看 OLED，包括待纳管时显示的 IP 和 MAC。管理操作需要登录。

## 纳管和转发

1. 在 UniFi Network 的设备列表中确认型号和 MAC，选择接管。设备会向本地发现的控制器上报，跨网段时在 WebUI 的「UniFi Network」中填写 IP、域名、完整 URL 或 `set-inform http://unifi.example.com:8080/inform`。保存后立即尝试上报。
2. 自动发现和手动指定都按真实 SIM 和模组上报 IMEI、ICCID、APN、蜂窝地址等可用字段。11.1.65 依赖 IMEI 和 ICCID 进入 U-LTE Pro 流程。更改地址保留现有站点凭据，迁移站点前应在原站点移除设备。
3. 下发后核对「UniFi 配置」和「数据会话」。外置天线和 PoE 直通显示控制器的开关值，SIM7600 不执行原机 GPIO 动作。通过 UniFi 或本机输入 PIN 前，请核实剩余次数。
4. 要让 UDM 自动创建备用 WAN 隧道，请将设备接到该网关有本地接口的 LAN 或 VLAN。三层 inform 可以跨网段纳管，GRE 还取决于网关侧配置及双向 IP 协议 47。控制器地址和隧道外层对端可以不同。

启用 `--managed-data` 后，UniFi 的 LTE 流量节省策略在月度用量或单次活动用量达到触发条件时自动限速。上下行分别优先使用 CAKE，缺少内核支持时降级为 TBF。接口已有自定义队列或无法使用 tc 时，改用 nftables 对超额转发流量丢包。WebUI 显示实际算法和降级原因。**所有限速方式都失败时仍保留转发，可能继续产生流量费用。** 详见[限速策略与排障](docs/stage2.md#lte-流量节省)。

运行时文件、模组账期、纳管凭据、密码哈希及导入素材保存在当前目录的 `.local/`，不要共享该目录。实机与模拟模组使用独立的纳管状态。登录页提供密码恢复说明。按 Ctrl+C 停止，正常退出清理本项目的网络规则和自建会话，保留纳管状态。

```bash
uv run unifi-lte-plus status
uv run unifi-lte-plus reset-password --sim7600
```

## 离线调试和 OLED

```bash
# 有原厂参考包时导入点阵素材
uv run unifi-lte-plus import-oled u-lte-emu-20261223.tar.zst

# 下列模式任选其一
uv run unifi-lte-plus run --standalone --modem mock
uv run unifi-lte-plus run --standalone --modem sim7600 --device ulte-lab --allow-control
uv run unifi-lte-plus run --interface enp4s0 --modem mock
```

`--standalone` 关闭控制器联动与 GRE，默认监听回环，可用 `--web-interface enp4s0` 在局域网展示。此时不提供直接实机操作。独立模式重置密码使用 `--standalone` 或 `--lan-view`。纳管模式的 Mock 使用无参数的 `reset-password`，可回放场景、推进用量提醒、测试 GRE 端点往返，事件会送到已接管它的控制器。

素材可跳过。导入器校验驱动摘要，提取字体、位图和索引，不运行固件。原厂包、点阵和 PDF 均不随项目发布。控制器下发的兼容升级仅更新设备上报版本，不下载或刷写固件。

## 验证

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen python -W error -m unittest discover
uv run --frozen python -W error -m tests.browser
unshare --user --map-root-user --net .venv/bin/python -W error -m tests.netns
unshare --user --map-root-user --net .venv/bin/python -W error -m tests.linkage
unshare --user --map-root-user --net .venv/bin/python -W error -m tests.forward
uv build
```

浏览器测试使用 Chromium。网络测试需要支持用户命名空间、veth、GRE 和 nftables。`tests.forward` 还需要 tc、CAKE 或 TBF、fq_codel 和 nft_limit。默认测试不操作真实设备，缺少参考素材时跳过对应的画面检查。

## 技术资料

- [阶段二部署、实机记录和排障](docs/stage2.md) · [阶段一联调记录](docs/stage1.md) · [初始计划](docs/plan-and-assessment.zh-CN.md)
- [原厂固件对照](docs/firmware.zh-CN.md) · [事件与模组接口](docs/events.md) · [SIM7600 AT 与短信资料](docs/sim7600-at.zh-CN.md)
- [来源与许可](docs/upstream.md) · [Windows 和 WSL 入站规则](tools/windows-lan.ps1)

感谢 Zach de Koning 的 [UniFi Hotspot Gateway](https://github.com/zachdekoning/unifi-hotspot-gateway)。本项目在其设备接管与协议工作的基础上独立维护。

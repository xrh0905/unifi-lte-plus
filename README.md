# UniFi LTE Plus

Linux 上的 U-LTE Pro EU（`ULTEPEU` / `e612`）互操作测试服务。第一阶段使用 Mock modem、原厂 OLED 素材、UniFi 发现和 inform，以及仅用于端点往返的 IPv4 GRE。

**当前状态**　已在 UDM Pro、UniFi OS 6.0.19、Network 11.1.61 上验证发现、纳管、配置下发、兼容版本更新、备用 WAN 创建及 GRE 往返。模拟网络可达仅表示选中的测试场景，不能作为真实联网依据。详见[阶段记录与联调清单](docs/stage1.md)。

## 快速启动

在项目目录使用普通用户运行。需要 Python 3.13、uv、iproute2、nftables、sudo、setpriv 和带 `ip_gre` 的 Linux 内核。当前辅助进程使用 Debian 的 `/usr/bin/python3`、`/usr/sbin/ip` 和 `/usr/sbin/nft`。安装 NetworkManager 后可额外读取 DHCP 选项 43。

```bash
uv sync --frozen
uv run unifi-lte-plus import-oled u-lte-emu-20261223.tar.zst
sudo -v
uv run unifi-lte-plus run --interface enp4s0 --modem mock --web-port 8787
```

没有参考包时可跳过导入，WebUI 显示素材缺失提示。重新导入后重启服务。导入器只从归档流读取指定的驱动，核对 SHA-256 后导出字体、位图和索引，不执行固件。原厂素材只能由本地持有者提供。

在支持 sudo 时间戳的交互终端使用 `sudo -v`。已具备私有凭据文件的环境也可将 `ULTE_SUDO_FILE` 设为其路径后直接启动。程序只把该文件描述符交给 sudo 的标准输入。请勿将密码本身写入环境、命令行或仓库。辅助进程切回当前用户并只保留 `CAP_NET_ADMIN`，主服务不需要 root。

终端打印有线地址上的 HTTPS 网址、证书 SHA-256 指纹和首次生成的管理员密码。首次访问自签名 HTTPS 时先核对证书指纹。页面只接受有线 IPv4 子网和指定 Host。管理员登录只需密码。以下命令可在同一目录另开终端执行。

```bash
uv run unifi-lte-plus status
openssl x509 -in .local/https.pem -noout -fingerprint -sha256
uv run unifi-lte-plus reset-password
```

`reset-password` 会生成并显示新密码，旧会话随后失效，无需重启。前台进程按 Ctrl+C 停止，正常退出会清理本项目的 GRE 接口和隔离规则，保留身份、纳管凭据、已接收的必要配置和兼容版本。未安装后台服务。

## 联调注意事项

- 首次使用有线接口 MAC 作为设备身份并持久化。控制器可能将该接口已有的客户端记录与模拟设备关联。服务只在指定接口处理 UDP 10001，按 DHCP、DNS `unifi` 和默认网关查找本子网控制器，主动访问 TCP 8080 的 `/inform`。
- 在 UniFi Network 核对型号与 MAC 后手动 Adopt。HTTP 404 仅是待纳管线索。无论是否已纳管，都不要用模拟状态判断公网可用性。本阶段不要断开主 WAN。
- 模拟模组使用固定测试 IMEI，插卡场景另外提供测试 ICCID，供 U-LTE Pro 向导读取。请使用测试用 APN 和账号。登录后可查看 APN、认证方式、漫游、流量阈值和硬件选项。账号和密码只保留是否设置。硬限作用于模拟会话。Mock 不执行真实拨号或硬件控制。
- 兼容固件默认 `7.0.110`。已纳管控制器发送带版本的 `upgrade` 后，服务持久化目标版本并立即刷新 inform。发现报文和 WebUI 同步更新。Forget 保留该版本。程序不访问升级 URL，不刷写硬件，也不改变项目或素材版本。
- 控制器下发有效的 `lte.gre.tunnel.ip` 和 `lte.gre.tunnel.netmask` 后才建隧道。仅允许来自内层对端、目标为本机隧道 IP 的 ICMP Echo 及回包。没有业务转发、NAT、DNS 代答或公网探测代答。
- 所有本地状态、管理员哈希、TLS 私钥、纳管密钥和原厂素材位于当前目录的 `.local/`。不要共享该目录。WebUI 提供脱敏诊断下载。
- 加密 inform 和 UDP 发现用于设备互操作。仅在受信任、有授权的 LAN 上使用。额外认证、控制器型号限制、配置语义和字段兼容性仍需在目标站点确认。

## 验证

```bash
uv run python -W error -m unittest discover
uv run ruff check .
uv run ruff format --check .
uv run python -m tests.browser
unshare --user --map-root-user --net .venv/bin/python -m tests.netns
uv build
```

浏览器测试使用 Chromium，已安装系统 Chromium 时优先使用它。测试控制器只绑定回环地址。网络测试使用临时网络命名空间和 veth，需要允许创建用户命名空间。首次使用内核 GRE 时 Linux 可能自动加载模块并创建处于 DOWN 的缺省接口。通用测试不需要原厂输入，素材对照用例在未导入时跳过。

## 来源与致谢

如果你希望用手机热点作为 UniFi 的按需备用 WAN，推荐 [Zach de Koning 的 UniFi Hotspot Gateway](https://github.com/zachdekoning/unifi-hotspot-gateway)。本项目基于其工作独立维护，感谢 Zach de Koning 对 UniFi 设备接管、GRE 转发和测试工具的贡献。

见[来源清单](docs/upstream.md)、[MIT 许可](LICENSE)和[初始评估](docs/plan-and-assessment.zh-CN.md)。本项目为独立兼容性测试项目。第三方固件及素材不随项目分发。

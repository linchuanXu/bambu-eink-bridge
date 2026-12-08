# bambu-eink-bridge

拓竹（Bambu Lab）3D 打印机 → 墨水屏的中转脚本。配合 Xteink X4 墨水屏上的轻应用「拓竹打印监控」使用：在家里常开的 Windows / Mac / NAS / 树莓派上运行它，墨水屏上就能看到打印进度、温度、风扇、耗材和 AMS 余量。

[English below](#english)

## 为什么需要它

拓竹打印机在局域网里只通过 MQTT（TLS，8883 端口）推送状态，墨水屏轻应用只能发 HTTP 请求。这个脚本连上打印机，把推送合并成完整状态，再用 HTTP 提供一份精简 JSON 给墨水屏读。

- 只用 Python 3 自带的库，不用 `pip install` 任何东西。
- 数据只在你家局域网里走：打印机 → 你的电脑 → 墨水屏，不经过任何第三方服务器。
- 只读，不会向打印机发控制命令（只发「请推送全部状态」的请求）。

## 准备

1. 打印机屏幕上：
   - **设置 → 网络**：记下 **IP 地址** 和 **局域网访问码**（Access Code）。
   - **设置 → 设备**：记下 **序列号**。
2. 运行脚本的电脑要和打印机、墨水屏连同一个 Wi-Fi（同一个局域网），并且保持开机、不睡眠。
3. 安装 Python 3：
   - Mac：一般已自带。终端里输入 `python3 --version` 能看到版本号即可；第一次可能提示安装命令行工具，按提示装就行。
   - Windows：到 <https://www.python.org/downloads/> 下载安装，**安装时勾选「Add python.exe to PATH」**。

## 运行

下载本仓库（右上角 Code → Download ZIP，解压）。

- **Windows**：双击 `start-windows.bat`。
- **Mac**：双击 `start-mac.command`。如果提示「无法打开」，右键 → 打开。

第一次运行会问打印机 IP、序列号、访问码，填完存进旁边的 `bambu_bridge.json`，以后双击直接启动。启动后窗口里会显示：

```
HTTP 已启动：轻应用里填 http://192.168.1.20:8765
```

把这个地址填进墨水屏「拓竹打印监控」的设置页（按 OK 或点屏幕 → 中转地址）。窗口要一直开着，关掉就停止更新。

Windows 第一次运行如果弹出防火墙提示，请选择**允许**（勾选「专用网络」），否则墨水屏连不上。

也可以用命令行：

```bash
python3 bambu_bridge.py --host 192.168.1.50 --serial 01P00A123456789 --code 12345678 --name H2S
```

| 参数 | 说明 |
| --- | --- |
| `--host` `--serial` `--code` | 打印机 IP、序列号、局域网访问码（也可用环境变量 `BAMBU_HOST` / `BAMBU_SERIAL` / `BAMBU_CODE`） |
| `--name` | 屏幕上显示的名字，默认用识别出的机型 |
| `--port` | HTTP 端口，默认 8765 |
| `--token` | 可选口令，设了以后墨水屏也要填同样的口令 |
| `--mock` | 不连打印机，模拟一台正在打印的机器，先试墨水屏用 |

## 接口

- `GET /status`：精简状态（约 1 KB），墨水屏用这个。
- `GET /raw`：合并后的原始报文，显示不对时可以打开看看实际字段。
- 设了 `--token` 时，请求要带 `?token=口令`。

`/status` 示例：

```json
{"v":1,"name":"H2S","online":true,"state":"RUNNING","state_text":"打印中","file":"手机支架_v3",
 "pct":13,"remain_min":118,"finish_hm":"17:38","layer":5,"layers":90,"wifi":"-33dBm",
 "temps":{"nozzle":220,"nozzle_target":220,"bed":55,"bed_target":55,"chamber":27},
 "fans":{"part":100,"aux":70,"chamber":30},
 "spool":{"type":"PLA","remain_g":990,"remain_pct":99,"rfid":true,"src":"AMS1-1"},
 "ams":[{"id":0,"humidity":5,"temp":24,"trays":[{"slot":1,"type":"PLA","remain_g":990,"remain_pct":99}]}],
 "alarms":0,"hms":[]}
```

## 长期运行

- NAS / 树莓派：`python3 bambu_bridge.py ...` 配合 systemd、Docker 或 NAS 的计划任务开机自启。
- Mac：把 `start-mac.command` 加到「系统设置 → 通用 → 登录项」。
- Windows：把 `start-windows.bat` 的快捷方式放进 `shell:startup` 文件夹。

## 能不能连、会不会被拦

拓竹 2025 年起收紧了第三方**控制**打印机，但官方 wiki 写明「发送打印机状态更新，例如给 Home Assistant 这类工具的 MQTT 状态推送」不受影响（[Third-party Integration](https://wiki.bambulab.com/en/software/third-party-integration)）。这个脚本只读状态、不发控制命令，所以：

- 先试保持云端模式（继续用 Bambu Handy），用打印机 IP + 局域网访问码连；ha-bambulab 的局域网连接就是这样用的。
- 连不上时到打印机「设置 → 局域网模式」打开 LAN Only：官方 wiki 对 H 系列 / P2S / X 系列用访问码连接的说明里，第一步就是打开它（[Enable LAN Mode](https://wiki.bambulab.com/en/knowledge-sharing/enable-lan-mode)）。代价是 Bambu Handy 远程看不了。
- 不需要开「开发者模式」——那是给要**控制**打印机的软件用的。
- 如果一直连不上：对照打印机屏幕上的访问码和 IP 重新填一遍（删掉旁边的 bambu_bridge.json 再双击就会重新询问），并确认电脑和打印机在同一网段。

## 数据从哪来、准不准

字段含义逐项对照过社区协议文档 [OpenBambuAPI](https://github.com/Doridian/OpenBambuAPI/blob/main/mqtt.md) 和 Home Assistant 拓竹插件 [ha-bambulab](https://github.com/greghesp/ha-bambulab) 的源码（`pybambu/models.py`、`utils.py`），处理方式和 ha-bambulab 一致：

| 显示 | 来源 |
| --- | --- |
| 进度、剩余时间（分钟）、层数、文件名 | `mc_percent`、`mc_remaining_time`、`layer_num` / `total_layer_num`、`subtask_name` |
| 喷头 / 热床 / 舱室温度 | 新固件（H2 等）优先读 `device.extruder/bed/ctc`（一个整数里低 16 位当前、高 16 位目标），否则读 `nozzle_temper` 等老字段。P1 / A1 没有舱室传感器，不显示 |
| 风扇 | `cooling_fan_speed` 零件风扇、`big_fan1_speed` 辅助风扇、`big_fan2_speed` 舱室风扇，0–15 档换成百分比后向上取整到 10% |
| 当前耗材 | 单喷头看 `ams.tray_now`，双喷头（H2D 等）看当前喷头的 `snow`；AMS HT 的编号从 128 开始 |
| 料盘余量 | 有 `remain_g` 直接用；否则 `remain`（%）×`tray_weight`。打印机里关了「估算剩余耗材」时不显示百分比 |
| AMS 湿度 | `humidity_raw`（百分比，新固件才有）；老固件只有 1–5 的等级，不显示，以免误读 |
| 告警 | `hms` 列表（编码同官方 wiki 的 HMS 页面，去掉了「首层检测中」这类提示）+ `print_error` |
| 机型 | 连上时发 `get_version`，按 `product_name` 识别 |

P1 / A1 只推变化的字段，脚本连上时要一次全量（`pushall`）再合并增量；不会定时重复要全量（OpenBambuAPI 提醒 P1P 上不要频繁发）。

还没在每个机型的真机上逐一验证。数值不对请开 issue，附上 `/raw` 的内容（可以删掉序列号）。

非拓竹官方项目。Bambu Lab 是其所有者的商标。

---

## English

A bridge from Bambu Lab 3D printers to e-ink. It pairs with the **Bambu Print Monitor** app on the Xteink X4 e-ink device: run it on an always-on Windows / Mac / NAS / Raspberry Pi at home, and the device shows print progress, temperatures, fans, filament and AMS levels.

**Why:** the printer only publishes status over MQTT (TLS, port 8883) on your LAN, while e-ink apps can only make HTTP requests. This script connects to the printer, merges its reports into a full state, and serves a compact JSON over HTTP. Python 3 standard library only, no `pip install`. Data stays on your LAN. Read-only: it never sends control commands (only a "push all status" request).

**Setup:** on the printer, find the **IP address** and **LAN Access Code** under Settings → Network, and the **serial number** under Settings → Device. Read-only status is not affected by Bambu's 2025 authorization changes (see the official [Third-party Integration](https://wiki.bambulab.com/en/software/third-party-integration) page), so Developer Mode is not needed. Try with the printer in cloud mode first; if it can't connect, turn on LAN Only mode (Bambu's [Enable LAN Mode](https://wiki.bambulab.com/en/knowledge-sharing/enable-lan-mode) page lists it as step 1 for access-code connections on H-series / P2S / X-series). The computer must be on the same Wi-Fi as the printer and the e-ink device, and stay awake. Install Python 3 (Windows: tick "Add python.exe to PATH").

**Run:** download this repo, then double-click `start-windows.bat` (Windows) or `start-mac.command` (Mac; if blocked, right-click → Open). On first run it asks for the IP, serial and access code and saves them to `bambu_bridge.json`. It then prints:

```
HTTP 已启动：轻应用里填 http://192.168.1.20:8765
```

Enter that address in the app's settings (press OK or tap the screen → Bridge address). Keep the window open. On Windows, allow the firewall prompt (private networks).

Command line: `python3 bambu_bridge.py --host IP --serial SERIAL --code CODE [--name H2S] [--port 8765] [--token SECRET] [--mock]`.

Endpoints: `GET /status` (compact, used by the device), `GET /raw` (merged raw report for debugging). With `--token`, add `?token=SECRET`.

Field handling follows [OpenBambuAPI](https://github.com/Doridian/OpenBambuAPI/blob/main/mqtt.md) and [ha-bambulab](https://github.com/greghesp/ha-bambulab).

Not affiliated with Bambu Lab. Bambu Lab is a trademark of its owner. MIT licensed.

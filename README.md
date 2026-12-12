# MoTouBox（摩投盒子）

> **摩托车无损无线 CarPlay / CarLife 投屏 & 原车仪表简图导航一体盒**  
> 基于 **Radxa Zero 3W（RK3566 1GB）+ `MoTouBox_V1.0` 车规扩展板 + 3D 打印外壳**，实车已跑通 **凯越 450RR（思骑 TFT 1280×640，`SV=3.0.7 / CV=1`）**。

- **当前正式版固件**：`v1.0.31`（[motou-box-v1.0.31.ota.zip](dist/motou-box-v1.0.31.ota.zip)）
- **最新测试版固件**：`v1.0.32-beta4`（[motou-box-v1.0.32-beta4.ota.zip](dist/motou-box-v1.0.32-beta4.ota.zip) —— 新增信号显示、BLE 竞态/残留句柄清理、HCI RSSI、17818 假死自愈、HFP 超时与冷启动优化）
- **完整项目进度与路线图**：详见 [PROJECT_STATUS_AND_ROADMAP.md](PROJECT_STATUS_AND_ROADMAP.md)

---

## 一、核心特性

- **通电即用 · 断电无忧**：随原车电门供电；系统启用 `OverlayFS` 只读根文件系统 + 持久化回写（`relay/persist.py`），熄火直接断电不损 TF 卡。
- **独立双模无线手机互联**：
  - **无线 CarPlay**（`relay/carplay_engine.py`）：内置 AirPlay RTSP + Pair-Setup / Pair-Verify + MFiSAP + 蓝牙 HFP-AG / iAP2 引导，支持 `0x4E0B` 校时、日夜深色模式自动切换、OEM「KOVE」图标回主桌面。
  - **原生 CarLife / CarWith / Jovi InCar**（`relay/carlife_receiver.py`）：内置 Protobuf 与 TCP `7240 / 8240 / 9240` + UDP 发现 + 客户端主动回连，支持手把硬按键注入。
  - **双机一键切换**：支持同时记忆 iPhone 与 Android 设备，通过网页控制台或手把快捷切换。
- **思骑仪表全屏投屏与抗干扰传输**（`relay/kove_cluster.py` + `relay/video_pipeline.py`）：
  - 完整对齐思骑三端口 `17818 / 15457 / 15456` 协议，WMM `AC_VO` 心跳防退屏、首帧 IDR 门控、解码异常自动向手机请求新 IDR 自愈。
  - 450RR 实车校准画面：`1280×560` 源码无拉伸缩放至 `1280×484 @ top=78` 居中黑边填充，避让顶部/底部状态条与右侧档位浮窗。
- **原车仪表 BLE 简图导航 + 点亮原车蓝牙图标**（`relay/route_guidance.py` + `relay/cluster_ble_navi.py`）：
  - 实时提取 CarPlay `type=130` iAP2 RouteGuidance 转向箭头、距离、路名与 ETA。
  - CarPlay 切入 5GHz 释放 `hci0` 后，通过 **Direct L2CAP ATT (`CID=4`, `MTU=247`)** + **BLE SMP Just-Works 加密配对绑定**直连思骑仪表，在原车仪表面板同步显示简图导航并点亮底栏蓝牙图标。
- **原车左手把 GPIO 失效安全直控**（`relay/gpio_controller.py`）：
  - 4 键（上/下/确认/返回）+ 预留 6 键（左/右）独立低电平采样，实车 HID 响应延迟 **2–4 ms**。
  - `BACK` 键串联常闭光继电器（`CPC1117NTR` / `AQY412EH`），未通电或死机 100% 物理透传原车；长按返回 `>= 450ms` 无缝交还原车仪表。
- **移动端 Web 控制台 & 离线 OTA**（`relay/web_portal.py` + `relay/ota_manager.py`）：
  - 手机连盒子 5GHz 热点访问 `http://192.168.50.1:8080`，支持：
    - 仪表 Wi-Fi / 手机 5G / 仪表 BLE / 手机蓝牙 **实时信号强度（dBm + 百分比 + 信号格）**；
    - 仪表 Wi-Fi 扫描与多网络记忆切换；
    - BLE 简图协议模式/MAC 绑定/手动推送测试；
    - 离线 `.ota.zip` 校验升级与一键回滚、导出诊断日志。

---

## 二、目录结构

```text
MoTouBox/
├── README.md                         # 本使用说明与总览
├── PROJECT_STATUS_AND_ROADMAP.md     # 项目全景进度、已完成里程碑与待办路线图
├── dist/                             # 离线 OTA 固件包（v1.0.31 正式版 / v1.0.32-beta2）
├── relay/                            # MoTouBox 核心固件源码（Python）
│   ├── main.py                       # 主守护进程 & 自检 CLI
│   ├── config.py                     # 车型预设、GPIO 引脚与分辨率配置
│   ├── carplay_engine.py             # 独立无线 CarPlay 引擎 (AirPlay + iAP2 + BlueZ)
│   ├── carlife_receiver.py           # 原生 CarLife / CarWith / Jovi InCar 接收端
│   ├── kove_cluster.py               # 思骑仪表三端口协议 (17818/15457/15456)
│   ├── cluster_ble_navi.py           # 思骑 BLE L2CAP ATT + SMP 加密简图导航客户端
│   ├── route_guidance.py             # CarPlay iAP2 RouteGuidance 解析与图标映射
│   ├── gpio_controller.py            # 手把 GPIO 状态机与无缝交接
│   ├── video_pipeline.py             # H.264 缩放补边/直传管线
│   ├── wifi_manager.py               # 仪表 Wi-Fi 扫描/记忆/自愈 & 信号采集
│   ├── web_portal.py                 # 移动端 Web 控制台 (192.168.50.1:8080)
│   ├── ota_manager.py                # 离线 OTA 校验安装与断电自动回滚
│   └── persist.py                    # OverlayFS 下蓝牙配对与配置持久化
├── system/                           # Debian / DietPi 系统服务、udev、hostapd、OverlayFS 脚本
├── hardware/pcb/                     # MoTouBox_V1.0 车规扩展板 KiCad 工程与嘉立创生产包
├── docs/                             # 接线图、刷机指南与思骑协议逆向手册
│   ├── 01_WIRING_AND_PINOUT.md       # 40-Pin 定义、原理图与接线说明
│   ├── 02_SETUP_AND_FLASHING.md      # 镜像刷写、部署与 OverlayFS 锁定
│   ├── 03_THINKERRIDE_PROTOCOL_GUIDE.md # 思骑协议完整逆向与多车型适配指南
│   └── wiring_diagram.png / .svg     # 高清接线总图
├── tests/                            # 离线单元测试套件
└── tools/                            # OTA 打包脚本 (build_ota.py) 与 TF 卡更新脚本
```

---

## 三、使用说明

### 1. 硬件接线与装车
- 详细引脚定义与线束接法见 [01_WIRING_AND_PINOUT.md](docs/01_WIRING_AND_PINOUT.md) 与 [wiring_diagram.png](docs/wiring_diagram.png)。
- 扩展板生产包位于 [hardware/pcb/production/](hardware/pcb/production/)（可直接发嘉立创打板 + 单面 SMT）。
- 系统刷写与初始部署见 [02_SETUP_AND_FLASHING.md](docs/02_SETUP_AND_FLASHING.md)。

### 2. 首次上车配对
1. 打开摩托车电门给 MoTouBox 通电，等待约 20 秒完成启动。
2. 手机打开蓝牙搜索并连接 **`KOVE`**（可在 Web 控制台修改名称），确认配对并允许 CarPlay / 通讯录权限。
3. 手机连接 MoTouBox 5GHz 热点（默认名称 `KOVE`），浏览器访问 **`http://192.168.50.1:8080`**：
   - 在「仪表 Wi-Fi 连接」中扫描并连接原车仪表热点（盒子会自动记住并在开机时自愈重连）；
   - 如需调整安全视口或长按上键进全屏时长，可在「常用设置 → 高级设置」中微调后保存。

### 3. 手把快捷键说明
- **全屏投屏中**：
  - 短按 **上 / 下 / 确认 / 返回**：控制 CarPlay / CarLife 光标与选择（响应延迟 2–4 ms）。
  - **长按 返回（`>= 450ms`）**：无缝退回原车仪表界面。
- **任意状态下**：
  - **同时长按 `上 + 确认` 3 秒**：重置盒子蓝牙配对记录。
  - **CarPlay 桌面点击「KOVE」图标**：随时回到 MoTouBox 主页。

### 4. 头盔蓝牙耳机与语音助手
- **iPhone（无线 CarPlay）**：连接后自动释放蓝牙引导链路，长按确认键唤醒 Siri，直接通过头盔蓝牙耳机麦克风收音，无需额外设置。
- **vivo 手机（Jovi InCar / CarLife 通道）**：由于 MoTouBox 不含车载麦克风，需在手机端进入 **Jovi InCar 设置**，将 **「使用车机收音」（关闭后将使用手机收音）** 设为**关闭**；关闭后长按确认键唤醒语音助手即可通过头盔蓝牙耳机收音。

### 5. 离线 OTA 升级与日志诊断
1. 手机连上 MoTouBox 5GHz 热点，打开 `http://192.168.50.1:8080`。
2. 在「固件升级与诊断」中选择 `.ota.zip` 升级包上传即可自动校验并重启生效（若升级过程中意外断电，下次开机自动回滚至上一版本）。
3. 遇到异常时可点击 **「导出诊断日志」** 保存完整运行快照与日志，并可结合页面顶部的 **Wi-Fi / 蓝牙信号强度（dBm）** 排查安装位置遮挡或干扰问题。

---

## 四、支持车型与项目进度

| 车型 / 仪表协议 | 当前状态 | 说明 |
| :--- | :---: | :--- |
| **凯越 450RR**（思骑 TFT 1280×640，`SV=3.0.7 / CV=1`） | ✅ 已实车跑通 | 全屏投屏 + 4 键手把直控 + BLE 简图导航与蓝牙图标点亮 |
| **通用思骑仪表**（旧版 `CV=""` / `8762DW` / 6 键手把） | 🟡 协议就绪 | 协议与视口参数已支持，待更多实车验证 |
| **凯越 450RR 2026 款 / 曼岛二代**（尔雅 Erya 协议） | 🟡 适配中 | 已完成实车抓包，协议适配器开发中 |
| **凯越 450RR 性能版 / 曼岛一代 / 625X**（亿联 / 云摩） | ⚪ 规划中 | 预留预设位，待实车协议采集后适配 |

- **当前固件**：`v1.0.31` 正式版已稳定跑通；`v1.0.32-beta4` 已部署实机，包含网页端 Wi-Fi/蓝牙信号显示、BLE 竞态与残留句柄修复、`17818` 假死自愈及冷启动提速。
- **视频编解码状态**：当前 DietPi 主线内核（`6.18.60-current-rockchip64`）无 Rockchip BSP `/dev/mpp_service` 节点，稳定使用 `ffmpeg_x264`（74 分钟实测 78,734 帧无异常）；若后续换用 BSP 内核镜像，固件已自带 `ffmpeg_rkmpp` / `gstreamer` 自动探测启用。
- **硬件进度**：`MoTouBox_V1.0` 扩展板（12V→5V + 6 键隔离）已完成嘉立创 Gerber/BOM/CPL 导出（DRC 0 错误），待打板实测与一体化防水外壳设计。
- 详细进度与待办清单见 [PROJECT_STATUS_AND_ROADMAP.md](PROJECT_STATUS_AND_ROADMAP.md)。

---

## 五、开发与测试

```bash
# 运行离线单元测试
python3 -m unittest tests/test_relay.py

# 构建离线 OTA 升级包 (.ota.zip)
python3 tools/build_ota.py --version 1.0.32 --notes "MoTouBox release" --out dist/motou-box-v1.0.32.ota.zip
```

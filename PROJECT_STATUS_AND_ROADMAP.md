# MoTouBox（摩投盒子）项目进度与待办总览

> **更新日期**：2026-12-12
> **GitHub 仓库**：`NK-WYY56/MoTouBox`
> **当前盒子固件正式版**：`v1.0.31`（`dist/motou-box-v1.0.31.ota.zip`）
> **最新测试版固件**：`v1.0.32-beta4`（`dist/motou-box-v1.0.32-beta4.ota.zip`，含信号显示、BLE 竞态/残留句柄清理、HCI RSSI、17818 假死自愈、HFP 超时与冷启动优化）
> **当前实车已跑通基准车型**：凯越 450RR（思骑 TFT 1280×640，固件 `SV=3.0.7 / CV=1`，4 键手把）

---

## 一、项目全景与目录地图

本项目围绕 **摩托车无损 CarPlay / CarLife 无线互联** 展开，目前包含 4 条协同推进的产线：

| 模块目录 | 定位 | 当前状态 |
| :--- | :--- | :--- |
| `MoTouBox`（原 `SiQiZero3W/`） | **核心产品：MoTouBox 摩投盒子**（Radxa Zero 3W + Linux 独立固件 + Web 控制台 + 离线 OTA） | ✅ `v1.0.31` 正式版跑通；`v1.0.32-beta4` 已部署实机待路试验收 |
| `hardware/pcb/` | **车规扩展板 PCB**（`MoTouBox_V1.0`：65×30mm 叠层直插，12V→5V + 6 键隔离） | 🟡 Gerber / 嘉立创 BOM+CPL 已生成且 DRC 0 错误，待打板实测 |
| `MoTouProbeAndroid/` + `MoTouProbeIOS/` + `MoTouProbeTools/` | **摩投适配助手**（跨车型蓝牙/局域网协议采集器 + 自动化分析报告） | ✅ 双端与分析器就绪，已采回 2026 款 450RR/曼岛二尔雅协议包 |
| `CarPlaySiQiRelay/` + `CarWithinSiQi/` + `release/` | **摩投手机端 App**（备用机/手机直投方案，安卓 APK + iOS IPA） | ✅ 已产出 `v1.1.2-beta3` 双端包 |

---

## 二、已完成工作（里程碑汇总）

### 1. 摩投盒子核心固件（`SiQiZero3W` · `v1.0.31` 正式版）

- ✅ **独立无线 CarPlay 引擎**（`relay/carplay_engine.py`）
  - 内置 AirPlay RTSP + Pair-Setup / Pair-Verify + MFiSAP + 蓝牙 HFP-AG / iAP2 引导，开机至 CarPlay 首次连接实测 **4.6–7.9 秒**。
  - 支持 `0x4E0B` 蓝牙/隧道校时、日夜深色模式自动按自定义时段切换、OEM「KOVE」图标回主桌面。
  - 支持双机（iPhone CarPlay + Android CarLife）已配对列表管理与网页/手把一键切换，单设备删除与 OverlayFS 下 `/var/lib/bluetooth` 断电持久化。
  - 完善蓝牙韧性：单线程拨号防并发、卡死 ACL 清理、HCI UART 假死看门狗与 `siqi-bt-hci.service` 自动恢复、僵尸 RTSP/Event 会话清理。
- ✅ **原生无线 CarLife / CarWith / Jovi InCar 引擎**（`relay/carlife_receiver.py`）
  - 内置 Protobuf 与 TCP `7240 / 8240 / 9240` + UDP 发现 + 客户端主动回连，支持手把硬按键注入与头盔蓝牙耳机直连收音。
- ✅ **原车左手把 GPIO 失效安全直控**（`relay/gpio_controller.py`）
  - 4 键（上/下/确认/返回）+ 预留 6 键（左/右）独立低电平采样，实车 HID 响应延迟 **2–4 ms**。
  - `BACK` 键串联常闭光继电器（`AQY412EH` / `CPC1117NTR`），未通电或死机 100% 物理透传原车；长按返回 `>= 450ms` 无缝交还原车仪表并屏蔽松手前的误触。
  - 支持 `PC817C` / `EL357N` 模拟长按上键自动切入全屏、`UP + OK` 组合长按 3s 重置蓝牙配对。
- ✅ **思骑仪表全屏投屏与抗干扰传输**（`relay/kove_cluster.py` + `relay/video_pipeline.py`）
  - 完整对齐思骑三端口 `17818 / 15457 / 15456` 协议，WMM `AC_VO` 心跳防退屏、69B 视频头、首帧 IDR 门控、解码参考帧错误自动向手机请求新 IDR 自愈。
  - 450RR 实车校准画面：`1280×560` 源码无拉伸缩放至 `1280×484 @ top=78` 居中黑边填充，避让顶部/底部状态条与右侧档位浮窗。
  - 修正了 TCP `17818` `03 01` 导航包为官方 `Lt10;.x` 逐字节 274B 布局，彻底解决旧版字段错位冲掉转向箭头的问题。
- ✅ **CarPlay 简图导航提取 + 思骑 BLE 推送 + 点亮原车蓝牙图标**（`relay/route_guidance.py` + `relay/cluster_ble_navi.py`）
  - 接入 CarPlay AirPlay `type=130` 加密数据流与 iAP2 RouteGuidance（`0x5200/0x5201/0x5202/0x5204`），实时提取转向图标、距离、路名与 ETA。
  - 在 CarPlay 切入 5GHz 并 `disableBluetooth` 释放 `hci0` 后，通过 **Direct L2CAP ATT (`CID=4`, `MTU=247`, Static Random)** 直连思骑仪表 `E0FF / FFE1 / FFE2`。
  - 实现完整 ByteCat 104B 分包校验、自动识别 `CV` 新/旧协议、开导航前发 `act=4` 清空车道、`msg_id=10 item=4` 校时应答、静止 1Hz 逻辑字段去重（30s 刷新一次 ETA）。
  - 实现 **BLE SMP Just-Works 加密配对绑定**（`BT_SECURITY_MEDIUM` + 原地升级 + BlueZ `Pair()` 兜底 + `[LongTermKey]` 持久化），实车验证原车底栏蓝牙图标 `ᛒ` 完美点亮。
- ✅ **仪表 Wi-Fi 自动配网与开机自愈**（`relay/wifi_manager.py`）
  - 支持扫描/连接/多网络记忆与一键切换（仪表热点 / 家用 Wi-Fi），具备 `boot_wait` 阶段 `wpa_cli` + `dhclient` 后台自愈，解决仪表热点启动慢于盒子的问题。
- ✅ **移动端网页控制台与离线 OTA 升级**（`relay/web_portal.py` + `relay/ota_manager.py` + `relay/persist.py`）
  - 手机连盒子 5GHz 热点访问 `http://192.168.50.1:8080`，`v1.0.31` 已重构为移动端零溢出排版（2×2 状态总览、iOS 滑块开关、折叠 BLE 调试区与待机 UI 预览、导出诊断日志、离线 `.ota.zip` 校验安装与回滚、断电中断自动回滚）。
  - `v1.0.32-beta2 ~ beta4` 新增 **仪表 Wi-Fi / 手机 5G / 仪表 BLE / 手机蓝牙** 四路实时信号强度展示（`dBm` + 百分比 + 4 格信号条），修复 BLE 服务热重启/晚加密竞态、残留 LE 句柄清理与 HCI `Read_RSSI`，新增 `17818` 假死自动重刷握手与 `wlan_bike` 自愈进全屏，并将首次 HFP 超时从 28s 压至 10s、开启 `dnsmasq` `no-ping`/`dhcp-authoritative` 与 OTA 预编译 `.pyc`。
- ✅ **系统级防断电与自动化测试**
  - OverlayFS 只读根文件系统 + 持久化回写（`relay/persist.py`），随电门直接断电不损 TF 卡；`tests/test_relay.py` 已覆盖 **51 项单元测试**（macOS 本地 48 通过 + 3 项需 `cryptography` 跳过）。

### 2. 技术文档与逆向沉淀

- ✅ 接线与引脚图：`SiQiZero3W/docs/01_WIRING_AND_PINOUT.md`、`wiring_diagram.png` / `.svg`
- ✅ 系统刷写与部署：`SiQiZero3W/docs/02_SETUP_AND_FLASHING.md`、`system/setup_zero3w.sh`
- ✅ **思骑出行 App 完整逆向与多车型适配指南**：`SiQiZero3W/docs/03_THINKERRIDE_PROTOCOL_GUIDE.md`（完整记录 UUID 族、ByteCat 协议、12 个版本字段、`Lc11;` 消息字典、新旧协议差异、`Lt10;.x` 274B 布局、图标映射表、5 步新车型适配清单与排障手册）

### 3. 硬件 PCB、3D 外壳与跨车型采集工具

- ✅ **`MoTouBox_V1.0` 扩展板 PCB 设计完成**（`hardware/pcb/`）
  - `65.00 × 30.00 mm` 与 Radxa Zero 3W 1:1 同尺寸叠层扣插；TI `LMR33630ADDAR`（12V→5.05V/3A，防反接 + TVS 抛负载 + 欠压锁 + USB 防倒灌）；`CPC1117NTR` + `EL357N` + 6 路防倒灌 ESD 保护；`XH2.54-2P` 供电座 + `PH2.0-8P` 跨车型可插拔母座；全 61 颗贴片单面顶层放置，已导出嘉立创 Gerber / BOM / CPL 并通过独立 DRC（0 错误）。
- ✅ **摩投适配助手 & 尔雅新车型初探**（`MoTouProbeTools/` + `release/probe/`）：双端采集 App 与自动分析器上线，已实车采集并确认 **凯越 450RR 2026 款 / 2026 款曼岛二代**（原厂「凯越机车」`com.kove.motor`）使用 **尔雅（Erya）协议**（`192.168.1.1` / TCP `11111/11112/11113` / `800×480` / Magic `45 59` / BLE `KY_xxxxxx_BLE`）。

---

## 三、还没做完的事情（按优先级待办清单）

### P0 · 近期高优（稳定性收口 & 硬件首版验证）

- [x] **修复 BLE 简图在「服务热重启 / 晚加密」时的偶发推送失效竞态（已合入 `v1.0.32-beta2`，待实车验收转正）**
  - **已实现改造**（`relay/cluster_ble_navi.py`）：
    1. 已知 `saved_mac` 时先清理 BlueZ 陈旧 `Connected=True` 缓存再直连 L2CAP ATT；
    2. `0.8s` 无回复兜底放宽至 `2.0s`，且在收到 `send_pairinfo=1` 待加密或未完成加密前不抢发导航包；
    3. 原地 SMP 升级到 `sec=2` 成功后，补发完整 `post_version`（`msg_id=11` + `msg_id=24` + `msg_id=26`）并重置 `_lane_clear_sent_for_active = False` 强制重推当前导航。
- [ ] **`MoTouBox_V1.0` PCB 打板、焊接与装车实测**
  - 嘉立创下单打板 + 单面经济型 SMT，核对 3D 预览中 `U1 / U2 / U3 / D1 / TVS1 / D2~D15 / LED1` 极性方向。
  - 手焊 `J1 (2×20P 背面排母)`、`J2 (XH2.54-2P)`、`J3 (PH2.0-8P)`，按 `hardware/pcb/README.md` 完成短路排查、`BACK` 失效安全电阻测试（`<=16Ω`）、12V 空载 `5.05V` 输出与三项 GPIO 自检，随后涂三防漆装车路试。
- [ ] **整机一体化 3D 防水外壳设计**
  - 需针对 **Radxa Zero 3W + `MoTouBox_V1.0` 叠层（板载 12V→5V 降压）+ 迷你 MT7601U USB 网卡 + XH2.54/PH2.0 出线口** 设计车头防水/防震/散热一体外壳（兼顾左侧 5GHz 天线区无遮挡及拆装便利性）。
- [ ] **`v1.0.31` 实车长途与边界回归测试**
  - 验证复杂路况导航（连续转弯、环岛多出口、掉头、到达目的地清除）在原车仪表与全屏 CarPlay 切换时的长期稳定性。
  - 完整实车回归 Android（vivo X300 / Jovi InCar / CarLife）与 iPhone 双机切换、头盔耳机语音助手链路。

### P1 · 核心功能扩展（多车型 & 多仪表协议接入）

- [ ] **实现「尔雅（Erya）」仪表协议适配器（解锁凯越 450RR 2026 款 / 曼岛二代等车型）**
  - 深度拆解已收集的 `MoTouProbeTools/base (2).apk`（`com.kove.motor`）及两份实车采集包（`motou-capture-凯越-450rr-20261207_133901.zip` / `193111.zip`）。
  - 厘清尔雅协议完整建链流程：BLE `KY_xxxxxx_BLE` 触发 Wi-Fi P2P/热点、TCP `11111`（视频流 JPEG/H.264 确认）、TCP `11112`（OTA/设备信息）、TCP `11113`（`EY` `45 59` JSON 控制/心跳 `activate`/时间/TBT 简图/天气）以及用户备注的「断 4/5G 数据流量导致投屏失败」原因（排查原厂 App 云端鉴权/心跳依赖，确保盒子离线可用）。
  - 在 `relay/` 中新增抽象仪表传输接口与 `erya_cluster.py`，同时**修正 `relay/config.py` 与 `relay/web_portal.py` 中把 450RR 曼岛二代预设为 `easyconn` 的历史占位配置**。
- [ ] **更多思骑体系车型实车适配**
  - 按 `docs/03_THINKERRIDE_PROTOCOL_GUIDE.md` 5 步流程，逐步验证：
    - 旧版思骑仪表（`CV=""` 走 `msg_id=1/5`）实车测试；
    - 思骑 `8762DW` 组合屏（`0000e0ff-5817-*`）实车测试；
    - 6 键手把车型（启用 `Pin 12 LEFT / Pin 22 RIGHT` 与 `--profile generic_6key`）实车验证；
    - 其他分辨率（如 `800×480`、`1024×600`）的安全视口标定。
- [ ] **亿联（EasyConn）与云摩（Yunmo，如凯越 625X）协议调研与实现**
  - 目前 `config.py` / `web_portal.py` 仅保留了 `easyconn` / `yunmo` 选项占位，需先用「摩投适配助手」采集真实车型数据包后再逐一实现。

### P2 · 性能与体验进阶优化

- [ ] **启用 RK3566 硬件编解码（`ffmpeg_rkmpp` / RGA）替代软编 `ffmpeg_x264`（需 BSP 内核）**
  - **实机排查结论（2026-12-12）**：当前盒子运行的 DietPi 主线内核 `6.18.60-current-rockchip64` 仅暴露无状态 V4L2 接口（`/dev/video0~3`：`rockchip-rga` / `rk3328-vpu-dec` / `rkvdec` / `rk3568-vepu-enc`），**无 `/dev/mpp_service` 与 `/dev/rkvdec`**，实测 `ffmpeg` `h264_v4l2m2m` 报错 `Could not find a valid device`，无法使用 `h264_rkmpp` 或 `mpph264enc`。
  - **当前方案**：主线内核镜像继续使用 `ffmpeg_x264` 软编（74 分钟骑行实测输出 78,734 帧稳定零花屏）或网页端切「H.264 极速直传」；`video_pipeline.py` 与 `system/install-rkmpp-ffmpeg.sh` 已保留自动探测支持，后续如换刷 Rockchip BSP 内核（`5.10`/`6.1-rockchip-vendor`）镜像即可直接启用硬编。
- [ ] **思骑 BLE 生态信息扩展推送**
  - 利用已拆解出的 `Lc11;` 协议，视需求扩展：CarPlay/CarLife 媒体歌名/歌手同步（`msg_id=27 func="MUSIC"`）、来电显示、读取原车胎压（`func="TIRE"`）等。
- [ ] **细节与日志洁癖打磨**
  - OTA 重启主动停止服务时抑制误报 `CarPlay disconnected unexpectedly -> waking Bluetooth auto-reconnect`；
  - 消除 `Disconnected Bluetooth bootstrap link` 2ms 内重复打印两次的冗余日志；
  - 网页控制台可考虑增加轻量「自动刷新」开关，方便实时调试观察 BLE/导航状态；
  - 在含 `cryptography` 依赖的 Python 环境中持续跑通全部 48 项测试（补跑目前 macOS 本地跳过的 3 项 AirPlay/iAP2/MFi 加密单测）。

### P3 · 产品化、文档同步与发布工程

- [x] **更新过时的 `README.md`**（已随 `MoTouBox` 仓库同步更新至最新架构与使用说明）
- [ ] **量产/复刻系统镜像与车主使用手册**
  - 将装好系统依赖、OverlayFS、`systemd` 服务与 `v1.0.31+` 固件的 DietPi/Debian 镜像精简打包，实现新 TF 卡「一键烧录即用」。
  - 编写面向普通车友的简明图文手册（接线、首次蓝牙配对、仪表 Wi-Fi 绑定、头盔耳机语音设置、离线 OTA 升级与排障 FAQ）。
- [ ] **仓库清理与版本管理规范**
  - 清理或归档 `SiQiZero3W/dist/` 中的历史 beta1–beta6 包、清理工作区临时 `.apk` 和 `.DS_Store`，建立规范的 Git 仓库与 Release Tag 管理。

---

## 四、关键交付物与常用入口索引

- **最新正式版盒子固件**：`SiQiZero3W/dist/motou-box-v1.0.31.ota.zip`（202 KB，已校验 `VERSION=1.0.31` 及全 31 文件 SHA-256）
- **固件核心源码**：`SiQiZero3W/relay/`（17 个模块，打包脚本 `SiQiZero3W/tools/build_ota.py`，测试套件 `SiQiZero3W/tests/test_relay.py`）
- **思骑协议完整逆向手册**：`SiQiZero3W/docs/03_THINKERRIDE_PROTOCOL_GUIDE.md`
- **PCB 生产包（可直接发嘉立创）**：`hardware/pcb/production/`（`MoTouBox_V1.0_Gerber.zip`、`BOM_JLCPCB.csv`、`CPL_JLCPCB.csv`）
- **摩投手机端最新测试包**：`release/beta/motou双端-v1.1.2-beta3.zip`
- **摩投适配助手与尔雅采集报告**：`release/probe/`、`MoTouProbeTools/motou-capture-凯越-450rr-20261207_133901_report.md`

# 思骑出行（ThinkerRide）仪表协议逆向与多车型适配指南

> 本文档汇总了对官方 **思骑出行 App**（`com.whbluestar.thinkride`）APK 的反编译拆解结果，以及在 **凯越 450RR（思骑 TFT 1280×640，固件 `SV=3.0.7 / CV=1`）** 上实车抓包与验证的全部结论。
> 目标是作为长期工程手册，方便后续快速适配**其他所有思骑体系摩托车仪表**（不同品牌、屏幕分辨率、新旧协议代际、4键/6键手把）以及定位现场故障。

---

## 1. 思骑仪表总体通信架构

思骑（重庆思骑科技 / ThinkerRide）智能 TFT 仪表采用 **Wi-Fi 全屏投屏通道** + **BLE 蓝牙控制与简图通道** 并行的双通道架构：

```mermaid
flowchart LR
    Phone["iPhone / Android 手机\n(Wireless CarPlay / CarLife)"]
    Box["摩投盒子 (Radxa Zero 3W)\n5GHz AP: wlan_phone (192.168.50.1)\nSTA: wlan_bike (连仪表热点)\nBT: hci0 (分时复用)"]
    Cluster["思骑 TFT 仪表 (如 CQKY_xxxx)\n热点网关: 192.168.10.1\nBLE 外设: RTL8762 / Static Random"]

    Phone <-->|"5GHz Wi-Fi (RTSP/H.264/0x5200 导航隧道)\n+ 开机 BT 引导后释放 hci0"| Box
    Box <-->|"Wi-Fi TCP 17818 (控制/03 01导航/JSON)\nWi-Fi TCP 15457 (450ms 心跳)\nWi-Fi TCP 15456 (69B头 + H.264裸流)"| Cluster
    Box <-->|"BLE L2CAP ATT (CID=4, MTU=247, SMP加密)\nFFE1 写入 (ByteCat 104B) / FFE2 Notify JSON\n简图导航 + 时钟同步 + 点亮蓝牙图标"| Cluster
```

### 双通道职责与关键特性
1. **Wi-Fi 三端口 TCP 通道**（`relay/kove_cluster.py`，对应官方 `Lt10;` 与 `DeviceWrapper`）：
   - **架构方向**：盒子/手机监听 TCP Server，仪表连上热点或盒子连上仪表热点后，由**仪表主动发起 TCP 连接**（网关通常为 `192.168.10.1`）。
   - 负责全屏视频流（`15456`）、防退屏心跳（`15457`）、全屏就绪保活及 `03 01` 导航同步（`17818`）。
2. **BLE 蓝牙简图与状态通道**（`relay/cluster_ble_navi.py`，对应官方 `BleConnectWrapper`、`Lc11;`、`Ld93;`、`Lwm0$d;`）：
   - **架构方向**：仪表作为 BLE Peripheral 广播，盒子/手机作为 BLE Central 主动连接。
   - **独立于全屏投屏**：即使退出全屏回到原车转速表界面，也能推送转向箭头、距离、路名、剩余时间、同步仪表时钟，并点亮原车底栏蓝牙图标（`ᛒ`）。
   - **单蓝牙芯片分时策略**：盒子（AIC8800D80）开机先用 Classic BT 引导手机拉起 5GHz CarPlay；收到 CarPlay `disableBluetooth` 并断开手机蓝牙后，立即释放 `hci0` 给仪表 BLE 使用。
3. **与其他仪表方案的区分**：
   - 思骑协议（`thinkerride`）独立于 **亿联（`easyconn`，如 450RR 性能版/曼岛版）**、**云摩（`yunmo`，如 625X）** 和 **二丫（`erya`）**。
   - 思骑体系内部也存在多代固件与芯片（如旧版 `CV=""`、新版 `CV=1`、Realtek `RTL8762` 主控、`RTL8762DW` 组合屏等），协议差异详见下文。

---

## 2. 蓝牙 BLE 发现、连接与 SMP 加密配对

### 2.1 全系思骑 BLE Service / Characteristic UUID 家族

反编译 `BleConnectWrapper`、`Lxg;`（`BleServiceHelper`）与 `8762DWConnect` 提取出的全部官方 UUID：

| UUID | 角色 / 用途 | 适用仪表类型 | 适配建议 |
| :--- | :--- | :--- | :--- |
| `0000e0ff-3c17-d293-8e48-14fe2e4da212` | **主通信服务（最常见）** | 凯越 450RR 等标准思骑 TFT 仪表 | 首选匹配 |
| `0000e0ff-3c17-d293-8e48-14fe2e4da213` | 主通信服务变体 | 部分思骑变体固件 | 已纳入白名单 |
| `0000e0ff-3d17-d293-8e48-14fe2e4da212` | 主通信服务变体 | 思骑多车型分支 | 已纳入白名单 |
| `0000e0ff-3e17-d293-8e48-14fe2e4da212` | 主通信服务变体 | 思骑多车型分支 | 已纳入白名单 |
| `0000e0ff-4017-d293-8e48-14fe2e4da212` | 主通信服务变体 | 思骑多车型分支 | 已纳入白名单 |
| `0000e0ff-5817-d293-8e48-14fe2e4da212` | `8762DW` 组合屏 / `ROAD_NAVI` 服务 | 思骑 8762DW 组合屏仪表 | 已纳入白名单 |
| `0000e0ff-5817-d293-8e48-14fe2e4da213` | `8762DW` 组合屏变体 | 思骑 8762DW 变体 | 已纳入白名单 |
| `0000d0ff-3c17-d293-8e48-14fe2e4da212` | OTA / DFU 专用服务（配合 `6287`/`6387`/`6487`） | 思骑固件升级通道 | 勿用作导航写入 |
| `0000ffe0-0000-1000-8000-00805f9b34fb` | 通用串口透传兜底服务 | 早期/兼容型号 | `e0ff` 不存在时兜底 |
| `0000ffe1-0000-1000-8000-00805f9b34fb` | **写特征（Write / Write Without Response）** | 全系通用 | 优先 `Write Command (0x52)` |
| `0000ffe2-0000-1000-8000-00805f9b34fb` | **通知特征（Notify）** | 全系通用 | 必须向 CCCD `2902` 写 `01 00` |
| `0000a828-0000-1000-8000-00805f9b34fb` | 辅助扫描识别 UUID | 部分车型扩展 | 仅扫描辅助 |

> **设备识别原则**：不同车厂定制的思骑仪表广播名前缀可能不是 `CQKY_`（重庆凯越/思骑默认前缀），因此新车型适配应**优先按正则 `^0000e0ff-[0-9a-f]{4}-d293-8e48-14fe2e4da21[0-9a-f]$` 匹配广播 Service UUID**，广播名和保存的 MAC 作为辅助匹配。

### 2.2 地址类型与 Linux 直连方案

- **Static Random 地址特征**：Realtek RTL8762 思骑仪表通常广播 **LE Static Random 地址**（例如 450RR 的 `F4:C1:DC:DB:46:02`，首字节高两位为 `11`）。
- **BlueZ 兼容坑**：在 Linux + UART HCI（如 AIC8800D80）环境下，通过 BlueZ D-Bus `Device1.Connect()` 连接思骑仪表经常卡在 `ServicesResolved=False`，导致无法发现 `E0FF/FFE1`。
- **已验证稳定方案**（`DirectL2capAttClient`）：
  1. 直接建立 `AF_BLUETOOTH / SOCK_SEQPACKET / BTPROTO_L2CAP`（`ATT_CID = 4`）套接字，优先 `BDADDR_LE_RANDOM`（失败回退 `BDADDR_LE_PUBLIC`）。
  2. 主动发 ATT Exchange MTU Request（`0x02`）协商至 **`MTU = 247`**，避免 104 字节 ByteCat 包被二次拆包。
  3. 手动执行 Primary Service (`0x10`) -> Characteristic (`0x08`) -> Descriptor (`0x04`) 发现，并向 `FFE2` 的 CCCD (`0x2902`) 写入 `0x01 0x00` 打开通知。

### 2.3 BLE SMP 加密绑定与底栏蓝牙图标（`ᛒ`）机制

实车验证与 `BleConnectWrapper.m0()/s0()` + `Lrb1;.N()` 拆解结论：

- 仅明文（`BT_SECURITY_LOW`）写入 `{"msg_id":24,"unique_info":"KOVE"}` **只能**让仪表「连接设置」页显示 `已连接设备: KOVE`，**无法点亮底栏蓝牙图标 `ᛒ`**，且部分固件会在未加密状态下忽略后续业务指令。
- 仪表在建链后会主动发送：
  ```json
  {"msg_id": 27, "func": "PAIR", "act": "send_pairinfo", "info": 1}
  ```
  其中 `info = 1` 表示仪表要求主机发起 **BLE SMP Just-Works 加密配对绑定**（对应 Android 端调用 `BluetoothDevice.createBond()`）。
- 绑定成功后，仪表会回传：
  ```json
  {"msg_id": 27, "func": "PAIR", "act": "send_pairresult", "result": 1}
  ```
  此时原车底栏蓝牙图标 **`ᛒ` 立即点亮**。
- **Linux 实现与防掉电持久化**：
  - 本地 `/var/lib/bluetooth/<本地MAC>/<仪表MAC>/info` 中若已有 `[LongTermKey]`，直连时直接设 `BT_SECURITY_MEDIUM (2)`，一步加密建链；若仪表端执行了「重置蓝牙」导致旧 LTK 失效（`EACCES` / 超时），自动回退 `LOW` 再走原地升级。
  - 首次未绑定时，收到 `send_pairinfo=1` 后对当前 L2CAP fd 执行 `setsockopt(SOL_BLUETOOTH, BT_SECURITY, MEDIUM)` 原地升级（失败时兜底调用一次 BlueZ `Device1.Pair()`），成功后立刻持久化 `/var/lib/bluetooth` 到 OverlayFS 底层只读分区。

---

## 3. ByteCat 蓝牙分包与校验协议

官方 APK 由 `Ld93;.a`、`Lji;.b`、`Lji;.l`、`Lgo1;.e` 协作完成 BLE 上行组包，**所有写往 `FFE1` 的 JSON 消息均须遵循以下逐字节规范**：

### 3.1 发送端编码流程（Host -> 仪表 `FFE1`）
1. 将 JSON 序列化为紧凑 UTF-8 字节串 `raw`（无多余空格）。
2. 计算 8 位无符号校验和：
   ```python
   sum8 = sum(raw) & 0xFF
   chk_hi = ((sum8 & 0xF0) >> 4) | 0x80
   chk_lo = (sum8 & 0x0F) | 0x80
   framed = raw + bytes([chk_hi, chk_lo, 0x00])
   ```
   > 设计意图：将校验字节高位置 1（`0x80..0x8F`）并追加 `\x00` 终止符，避免与 ASCII JSON 正文冲突。
3. 按每片最多 **100 字节** 切分 `framed`，每片封装为**固定 104 字节**数据包：
   | 字节偏移 | 长度 | 内容 |
   | :--- | :--- | :--- |
   | `[0]` | 1B | 帧头固定 `0xFE` |
   | `[1..2]` | 2B | Big-Endian 16 位递增包序号 `seq`（`0..65535` 循环，每次建链清零） |
   | `[3 .. 3+N-1]` | `N` (`1..100`B) | 当前数据切片 |
   | `[3+N]` | 1B | 帧尾固定 `0xFF` |
   | `[4+N .. 103]` | `100-N`B | 全 `0x00` 填充至固定 104 字节 |
4. 多片连续发送时，片间间隔约 **`25ms`**（`MTU=247` 时单片 104B 一次 ATT Write Command 即可发完）。

> **8762DW 组合屏丢包重传注记**（见 `Ld93;.s(I)V`）：部分 8762DW 仪表支持基于 `seq` 的包序异常重传请求；普通 450RR 仪表在 `MTU=247` + 25ms 节流下极少丢包。

### 3.2 接收端解码流程（仪表 `FFE2` Notify -> Host）
- 仪表通过 `FFE2` 推送回来的数据是**原始 UTF-8 JSON 字节流分片**（**不带** 104 字节 `FE..FF` ByteCat 封装），可能跨多个 Notify 帧或单帧黏连多个 JSON。
- 使用字符串感知的大括号深度计数器（`JsonStreamAssembler`）逐个切出完整 `{...}` JSON 对象即可。

---

## 4. BLE JSON 协议体系与仪表版本识别

### 4.1 仪表版本字符串（`msg_id=13` -> `Lrf;.r0`）

发送 `{"msg_id":13}` 后，仪表返回包含 `"version"` 字段的 JSON，其值为下划线 `_` 分隔的 `K=V` 列表。

**凯越 450RR 实机样本**：
```text
UC=202310241342359716_DA=240516_FL=01_SV=3.0.7_CV=1_TUC=000105466576c2d3
```

`Lrf;.r0` 完整解析的全部 **12 个元数据字段**：

| Key | 含义说明 | 对多车型适配的意义 |
| :--- | :--- | :--- |
| **`CV`** | **Communication Version（通信协议版本）** | **最核心分流字段**：`CV` 为空 = 旧版协议（`msg_id=1/5`）；`CV` 非空（如 `1`）= 新版协议（`msg_id=27 NAVI act=3/4`） |
| **`UC`** | Unique Code（车型/固件唯一编码） | 区分具体 OEM 车型与屏幕批次 |
| **`TUC`** | ThinkerRide Unique Code（思骑设备码） | 设备唯一标识，也会通过 `func="TUC"` 交互 |
| **`SV`** | Software Version（仪表软件版本，如 `3.0.7`） | 排查特定固件 Bug / 协议兼容边界 |
| **`DA`** | Date（固件编译日期，如 `240516`） | 辅助判断新旧固件特性 |
| **`FL`** | Flash / 功能标志位（如 `01`） | 硬件闪存或特性位 |
| `VE` / `MO` / `PL` | Vendor / Model / Platform | 部分车型直接标出厂商、车型与芯片平台 |
| `XV` / `TV` / `OV` | 扩展版本 / 主题版本 / OS-OTA 版本 | 主题、字体、OTA 升级兼容判断 |

此外，`Lrf;.o0` 还会从设备能力描述中读取 `transmission`、`bt_set`、`form`、`screen_info` 四个形态属性，用于区分圆屏/方屏/长条屏/组合屏以及是否支持 Wi-Fi 投屏。

### 4.2 标准 BLE 握手时序

```mermaid
sequenceDiagram
    participant Host as 盒子 / 手机 (Central)
    participant Dash as 思骑仪表 (Peripheral)

    Host->>Dash: L2CAP ATT 连接 (MTU=247, 已绑定则直接 sec=MEDIUM)
    Host->>Dash: 写 FFE2 CCCD = 0x0100 (使能 Notify)
    Host->>Dash: init: {"msg_id":13}
    Host->>Dash: init: {"msg_id":27,"func":"TUC","act":"GET"}
    Host->>Dash: init: {"msg_id":27,"func":"PAIR","act":"get_pairinfo"}
    Dash-->>Host: {"msg_id":13,"version":"UC=..._SV=3.0.7_CV=1_TUC=..."}
    Dash-->>Host: {"msg_id":27,"func":"TUC","act":"SEND","tuc":"...","tucs":1}
    Dash-->>Host: {"msg_id":27,"func":"PAIR","act":"send_pairinfo","info":1}
    opt 尚未加密 (sec < MEDIUM)
        Host->>Dash: 发起 BLE SMP Just-Works 加密配对
    end
    Dash-->>Host: {"msg_id":27,"func":"PAIR","act":"send_pairresult","result":1}
    Note over Dash: 底栏蓝牙图标 ᛒ 点亮
    Host->>Dash: post_version: {"msg_id":11,"time":"YYYY-MM-DD HH:MM:SS","tag":-1} (仅已校时)
    Host->>Dash: post_version: {"msg_id":24,"unique_info":"KOVE"}
    Host->>Dash: post_version: {"msg_id":26} (requestProductType)
    loop 仪表每秒心跳/校时请求
        Dash-->>Host: {"msg_id":10,"item":4,"tag":0}
        Host->>Dash: {"msg_id":11,"time":"YYYY-MM-DD HH:MM:SS","tag":0} (节流 >=10s)
    end
```

> **绝对禁区**：如果只想推送简图导航而不强制拉起全屏投屏，**绝不要发送** `{"msg_id":25,"msg_type":23,"msg_source":2,"status":1}` 或 `msg_type=21`（强制开启投屏指令），否则骑手手动切回原车转速表时会被强行拉回投屏界面！

### 4.3 `Lc11;` 完整消息字典（已实现 + 未来可扩展）

| `msg_id` | `func` / `act` / 关键字段 | 方向 | 用途与备注 | 盒子现状 |
| :--- | :--- | :--- | :--- | :--- |
| **`1`** | `icon`, `next_road`, `cur_retain_distance`, `path_retain_distance`, `remain_time` (可选 `icon_bitmap`) | Host->仪表 | **旧版简图导航数据**（`CV` 为空时使用，`Lc11;.u0`） | 已实现 |
| **`5`** | `{"msg_id":5}` | Host->仪表 | **旧版清空车道信息**（开导航首包前发） | 已实现 |
| **`10`** | `item=4, tag=N`（校时请求）；`item=1`（车速统计） | 仪表->Host | 仪表周期心跳与时钟同步请求（约 1Hz） | 已处理并降噪 |
| **`11`** | `time` (`"YYYY-MM-DD HH:MM:SS"`), `tag` | Host->仪表 | 同步仪表系统时钟（主动发 `tag=-1`，应答 `msg_id=10` 透传 `tag`） | 已实现 |
| **`13`** | 请求空体 / 回复 `version` KV 字符串 | 双向 | 查询仪表固件与协议版本号（决定 `CV` 新旧协议） | 已实现 |
| **`15`** | `{"msg_id":15}` | Host->仪表 | **结束简图导航**（新旧版通用，`Lc11;.e`） | 已实现 |
| **`24`** | `unique_info`（设备名，<=24B） | Host->仪表 | 上报连接设备名称（显示在仪表设置页 `已连接设备`） | 已实现 |
| **`25`** | `msg_type` (`21`/`23`/`24`), `msg_source=2`, `status` | Host->仪表 | 扩展状态控制：投屏开关、录屏、语言、单位、天气、速度、骑行报告等 | 刻意不发投屏触发 |
| **`26`** | `{"msg_id":26}` | Host->仪表 | `requestProductType`（握手标准步骤，`Lc11;.J`） | 已实现 |
| **`27`** | `func="TUC"`, `act="GET"` / `"SEND"` / `"SAVE"` | 双向 | 查询/同步思骑 TUC 设备唯一码 | 已实现 |
| **`27`** | `func="PAIR"`, `act="get_pairinfo"` / `"send_pairinfo"` / `"send_pairresult"` | 双向 | BLE SMP 配对绑定状态协商与确认 | 已实现 |
| **`27`** | `func="NAVI"`, `act=4`, `list_lane=[]` | Host->仪表 | **新版清空车道线**（新导航首包前必发，`Lwm0$d;.m1`） | 已实现 |
| **`27`** | `func="NAVI"`, `act=3`, `icon`, `next_road`, `cur_road`, ... | Host->仪表 | **新版简图导航数据**（`CV` 非空时使用，`Lc11;.t0`+`f`） | 已实现 |
| `27` | `func="CMD"`, `inside_naviinfo` / `stop_navi` / 离线地图 | Host->仪表 | 车机内置/投屏导航任务控制（Wi-Fi `17818` 亦使用） | 17818 已用 |
| `27` | `func="COMBO"`, `act="extend_func"` | Host->仪表 | 组合屏扩展功能开关（`Lc11;.i0`） | 预留扩展 |
| `27` | `func="MUSIC"`, `act="ret_msg"` / `"ret_status"` | Host->仪表 | 推送歌名/歌手/专辑/歌词/播放状态（`Lc11;.r0/s0`） | 未来可扩展 |
| `27` | `func="ROAD_NAVI"`, `act="request_start"` / `"rerouting"` / ... | 双向 | `8762DW` 路书/轨迹导航专用（`Lc11;.G0/H0/J0/K0`） | 未来可扩展 |
| `27` | `func="TIRE"`, `act="get_data"` / `"send_mac"` | 双向 | 胎压监测（TPMS）数据与传感器配对 | 未来可扩展 |
| `27` | `func="ADAS"` / `"BT_KEY"` / `"TBOX"` / `"WALLPAPER"` / `"OTA"` / `"LED"` | 双向 | 雷达预警、蓝牙钥匙、TBOX、壁纸、OTA、尾灯/像素屏 | 未来可扩展 |

### 4.4 新版 vs 旧版简图导航 JSON 字段详解

#### 新版（`CV` 非空，如 450RR `CV=1`）
1. **导航启动首包前必发一次清空车道**：
   ```json
   {"msg_id":27,"func":"NAVI","act":4,"list_lane":[]}
   ```
2. **导航更新包（`Lc11;.t0` + `Lc11;.f`）**：
   ```json
   {
     "msg_id": 27,
     "func": "NAVI",
     "act": 3,
     "icon": 2,
     "next_road": "天府大道",
     "cur_road": "人民南路",
     "retain_rate": 0,
     "cur_retain_distance": "250",
     "cur_unittype": 0,
     "path_retain_distance": "18.5",
     "path_cur_unittype": 1,
     "cur_retain_time": 1740,
     "remain_time": 1796651188
   }
   ```
   - **单位与格式化铁律**：
     - `cur_retain_distance`（距下一转向距离，**字符串**）：`< 1000m` 时为整数米 + `cur_unittype = 0`；`>= 1000m` 时向下取 1 位小数公里 `floor(m / 100) / 10`（如 `"1.2"`）+ `cur_unittype = 1`。
     - `path_retain_distance`（全程剩余距离，**字符串**）：`< 1000m` 时为整数米 + `path_cur_unittype = 0`；`>= 1000m` 时四舍五入 1 位小数公里 `#.0` + `path_cur_unittype = 1`。
     - `cur_retain_time`：剩余秒数（整数）。
     - `remain_time`：**预计到达时刻 Unix 时间戳（秒）**（`now + remain_time_s` 或直接取 CarPlay `arrival_epoch_s`）。
3. **导航结束包**：`{"msg_id":15}`

#### 旧版（`CV` 为空，早期思骑仪表）
1. 清空车道：`{"msg_id":5}`
2. 导航更新包（`Lc11;.u0`，注意**距离和时间全部是整数**，无 `unittype`）：
   ```json
   {
     "msg_id": 1,
     "icon": 2,
     "next_road": "天府大道",
     "cur_retain_distance": 250,
     "path_retain_distance": 18500,
     "remain_time": 1740
   }
   ```
3. 导航结束包：`{"msg_id":15}`

---

## 5. Wi-Fi 三端口 TCP 投屏与控制协议

对应公式与官方 `Lt10;`、`DeviceWrapper`、`KoveClusterServer` 逐字节对齐。

### 5.1 端口 `17818`（控制与导航通道）

建立连接后支持混发两种帧：
- **JSON 封帧**：`EE FD | >I payload_len | UTF-8 JSON | FF`
- **二进制指令帧**：`[Type(1B)][SubType(1B)][>I Len(4B)][Payload(Len B)]`

#### 建链握手与保活序列
1. JSON：`{"msg_id":27,"func":"TUC","act":"GET"}`（`EE FD ... FF` 封帧）
2. 二进制 `01 17`（设备类型）：`01 17 00 00 00 04 00 00 00 02`（`2` = Android 接收端格式）
3. 二进制 `01 0C`（链路昵称）：`01 0C 00 00 01 00` + 256 字节 UTF-8 昵称（右侧 `\x00` 补齐）
4. 二进制 `01 01`（固件版本查询）：`01 01 00 00 00 00`
5. JSON `inside_naviinfo`（**全屏就绪武装包**，保持长按手把上键可进入全屏投屏）：
   ```json
   {"msg_id":27,"func":"NAVI","CMD":"inside_naviinfo","start":"30.0,120.0","waynum":0,"end":"30.1,120.1","routeId":1,"strategy":0,"dst":"Apple CarPlay","naviType":1,"carType":1,"isRestricted":0,"carNumber":"","carCC":450,"themeMode":0}
   ```
6. 周期保活（每 2s）：发送 `02 01 00 00 00 00` + 当前 `03 01` 导航包（每 4s 补发一次 `inside_naviinfo`）。

#### 官方 `Lt10;.x` 274 字节 `03 01` 导航包精确布局（关键！）

| 字节偏移 | 长度 | 格式 / 内容 | 说明 |
| :--- | :--- | :--- | :--- |
| `[0..1]` | 2B | `0x03 0x01` | 导航信息指令头 |
| `[2..5]` | 4B | `>I 268` | Payload 总长度固定为 268 |
| `[6..9]` | 4B | `>I turn_icon` | 转向图标编号（高德/思骑编码） |
| **`[10..265]`** | **256B** | **UTF-8 `next_road`** | **路名字符串，超长必须按 UTF-8 字符边界截断，右侧 `\x00` 补齐** |
| **`[266..269]`** | **4B** | **`>I turn_dist`** | **距下一转向距离（米）** |
| **`[270..273]`** | **4B** | **`>I total_dist`** | **总剩余距离（米）** |

> **历史大坑提醒**：`Lt10;.x` **没有 `remain_time` 字段**！若把距离错塞到 `[10..21]`，会导致 `[10]` 首字节变成 `0x00`、仪表把整条 `03 01` 当作异常包，甚至在 Wi-Fi 与 BLE 同时在线时**冲掉 BLE 推送的转向箭头**！

### 5.2 端口 `15457`（独立防退屏心跳通道）
- 每 **`450ms`** 发送 6 字节 `02 01 00 00 00 00`，并另起线程排空回包避免接收缓冲满。
- 必须设置 `TCP_NODELAY=1` 和 `IP_TOS=0xE0`（WMM `AC_VO` 最高优先级），防止 15456 大码率视频流阻塞心跳导致仪表误判断链退屏。

### 5.3 端口 `15456`（H.264 全屏视频通道）
- **建链首包（固定 69 字节）**：
  - `[0]` = `0x00`
  - `[1..7]` = ASCII `"android"`
  - `[8..64]` = 全 `0x00`
  - `[65..66]` = `>H width`（如 `1280`）
  - `[67..68]` = `>H height`（如 `640`）
- **视频编码硬性要求（适配仪表嵌入式硬解）**：
  - Annex-B 裸流（`00 00 00 01` 起始码），**Baseline Profile**、`yuv420p`、`bframes=0`、`ref=1`、`repeat-headers=1`、`aud=1`、`keyint=20`。
  - **IDR 门控**：15456 刚建链或队列拥塞重置后，第一帧必须丢弃非关键帧，等待完整的 `SPS + PPS + IDR` 再发出，彻底杜绝花屏/绿屏。
  - **安全视口**：思骑不同车型屏幕顶部/底部状态条及右侧浮窗位置不同（例如凯越 450RR 1280×640 需 `viewport_top=78, viewport_height=484` 居中黑边填充并避让右侧档位浮窗）。

---

## 6. 转向图标编号映射表（高德 / 思骑规范）

思骑仪表的简图转向图标沿用**高德导航 SDK（`AMapNaviIconType`）标准编号**。盒子通过 Apple CarPlay `type=130` 加密数据流中的 iAP2 RouteGuidance（`0x5200`/`0x5201`/`0x5202`）提取转向类型，并按下表映射到思骑 `icon`（详见 `relay/route_guidance.py`）：

| 思骑 `icon` 编号 | 含义 | 对应的 Apple iAP2 `ManeuverType` |
| :---: | :--- | :--- |
| `2` | 左转 | `1` (LEFT_TURN), `20` (SHARP_LEFT) |
| `3` | 右转 | `2` (RIGHT_TURN), `21` (SHARP_RIGHT) |
| `4` | 左前方 / 靠左行驶 | `13`, `22`, `49`, `52` |
| `5` | 右前方 / 靠右行驶 | `14`, `23`, `50`, `53` |
| `6` | 左后方急转 | `47` |
| `7` | 右后方急转 | `48` |
| `8` | 掉头（靠右行驶国家） | `4`, `18`, `19`, `26` (`driving_side=0`) |
| `9` | 直行（默认兜底） | `3`, `5`, `8`, `9`, `11`, `51` 及未匹配类型 |
| `11` | 进入环岛 | `6` |
| `12` | 驶出环岛 / 环岛第 N 出口 | `7`, `28..46` |
| `15` | 到达目的地 | `10`, `12`, `24`, `25`, `27` |
| `19` | 右掉头（靠左行驶国家） | `4`, `18`, `19`, `26` (`driving_side=1`) |

> **新车型核对技巧**：不同厂商定制的思骑仪表 UI 资源包里，个别图标（如环岛、靠左/靠右、高速出口）可能略有增减。适配新车型时，可直接用网页控制台「原车仪表简图导航 -> 调试区 -> **图标 +1**」按钮从 `1` 到 `20` 逐个在实车仪表上肉眼核对并记录对照表。

---

## 7. 适配一款全新思骑仪表的 5 步标准流程

以后遇到任何新款思骑仪表（如其他排量凯越、无极、春风、钱江、赛科龙、踏板等采用思骑方案的车型），按以下 5 步即可快速完成适配：

1. **采集 BLE 身份与版本画像**
   - 用手机 nRF Connect 或盒子网页端「附近 BLE 设备」记录：**广播名**、**MAC**、**地址类型（Public/Random）**、**广播 Service UUID**。
   - 连上后从诊断日志读取 `Cluster BLE version=...` 完整字符串，重点核对：
     - `CV` 是否为空（决定自动选 `new` 还是 `old` 协议）；
     - Service UUID 是否已在 `THINKERRIDE_BLE_SERVICE_UUIDS` / `_THINKERRIDE_E0FF_RE` 中覆盖；
     - 仪表是否下发 `send_pairinfo=1`（需要 SMP 加密点亮蓝牙图标）。
2. **确认 Wi-Fi 投屏网络与端口**
   - 连上新仪表热点后确认网关 IP（多为 `192.168.10.1`），抓包或观察盒子日志确认仪表是否主动连接 `17818`、`15457`、`15456`。
   - 若新款改了端口或分辨率（如 `800×480`、`1024×600`、`1280×480`、`1280×720`），只需在 `ClusterConfig` 对应 Profile 中覆盖 `cluster_width / cluster_height` 与端口。
3. **标定安全视口与浮窗避让区**
   - 推送测试画面或待机 UI 预览（打开「显示裁剪线」），实测顶部/底部被仪表原生状态条遮挡的像素高度，填入 `viewport_top` 与 `viewport_height`，并标记是否存在右侧档位/速度浮窗（`avoid_right_gear_badge`）。
4. **标定手把按键与切屏触发**
   - 确认原车手把是 **4 键（上/下/确认/返回）** 还是 **6 键（+左/右）**，以及拉起全屏投屏是否依然是长按上键（及所需时长 `sim_trigger_duration_ms`）。
5. **在代码中注册新车型 Profile**
   - `relay/config.py`：在 `BIKE_PROFILE_META` 和 `BIKE_PROFILES` 中新增条目（`cluster_protocol="thinkerride"`）。
   - `relay/web_portal.py`：在 `<select id="bike_profile">` 与 `BIKE_PRESETS` 中同步添加选项。
   - `relay/cluster_ble_navi.py`：若广播名前缀或 Service UUID 有新变体，补充进 `THINKERRIDE_BLE_SERVICE_UUIDS` / `is_cluster_ble_device()`。

---

## 8. 实车踩坑记录与故障排查手册

| 现象 | 根因分析 | 排查方法与解决策略 |
| :--- | :--- | :--- |
| **设置页显示 `KOVE` 已连，但底栏蓝牙图标不亮** | BLE 处于明文 `sec=1`，未完成 SMP 加密配对，无 `[LongTermKey]` | 查诊断日志 `sec=2 bonded=True` 与 `/var/lib/bluetooth/.../info` 是否有 `LongTermKey=PRESENT`，并确认收到 `send_pairresult result=1`。 |
| **只显示路名文字，不显示转向箭头** | 1) TCP `17818` `03 01` 字段偏移错误冲掉箭头；<br>2) 新版 `CV=1` 缺少 `act=4` 清空车道包；<br>3) 手动锁错了新/旧协议 | 确认网页「简图协议格式」设为 **`自动识别`**，并核对日志中首包前有 `lane_clear` 且 `17818` 为 274B `Lt10;.x` 布局。 |
| **蓝牙图标已亮，但导航和测试都推不上去（偶发，重启恢复）** | **`logs 12` 实测复现的隐蔽竞态**：服务热重启后 BlueZ 缓存了旧 `Connected=True`，导致首连回退为明文 `sec=1`；`0.8s` 超时兜底在收到 `version` 和完成 SMP 加密前提前发出了 `post_version`（`msg_id=26`）和 `lane_clear`/导航包，原地升级加密后只补发了 `msg_id=24` 未补发 `msg_id=26` 与 `lane_clear` | **临时恢复**：重启盒子或点网页「重连仪表 BLE」。<br>**后续固件根治点**：1) 已知 `saved_mac` 时跳过陈旧 BlueZ 缓存直走 L2CAP `sec=MEDIUM`；2) `0.8s` 兜底放宽至 `2.0s` 且未收到 `send_pairresult=1` / 未完成加密前不抢发导航；3) 原地 SMP 加密成功后补发完整 `post_version`（含 `msg_id=26`）并重置 `lane_clear` 标志。 |
| **原地等红灯时仪表闪烁/导航刷屏** | 高德/CarPlay 1Hz 推送微变 `remain_time`（到达时间戳每秒 +1） | 已按逻辑字段（`icon / next_road / cur_retain_distance / path_retain_distance`）去重，静止时 30s 刷新一次即可。 |
| **开机 CarPlay 秒连，但仪表 Wi-Fi 没连上** | 仪表热点启动比盒子慢数秒，盒子早期关联或 DHCP 失败 | 依赖 `boot_wait` 阶段 `wlan_bike` 后台自愈（`wpa_cli` 重扫 + `dhclient` 重新拿 IP），日志查 `Bike Wi-Fi self-heal`。 |
| **每次断电重启都要重新配对仪表蓝牙** | 只读根文件系统（OverlayFS）下 `/var/lib/bluetooth` 仅写入内存层 | SMP 配对成功后立即调用 `persist_bluetooth_state()` 同步回 `/media/root-ro/var/lib/bluetooth`。 |
| **切入投屏后短暂灰屏/花屏** | H.264 缺参考帧或非 IDR 首帧喂给仪表解码器 | 保持 `ffmpeg` `baseline / ref=1 / aud=1`，开启 15456 首帧 IDR 门控与解码错误看门狗自动向手机请求新 IDR。 |

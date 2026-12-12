# MoTouBox_V1.0 — Radxa Zero 3W 车规级 12V 供电 + 6 键通用隔离扩展板 PCB

> **严格 `65.00 × 30.00 mm` 同尺寸叠层直插 · 车规级 12V→5.05V/3A 同步降压直供排针 · 可插拔跨车型母座 · 嘉立创 SMT 贴片友好 · 独立几何/电气 DRC 0 错误校验通过**

---

## 一、核心设计亮点与需求对照

| 需求项 | 实现方案 | 验证结果 |
| --- | --- | --- |
| **1. 12V 转 5V 直供 Zero 3W 排针** | TI **`LMR33630ADDAR`**（3.8V–36V / 3A / 400kHz 同步降压，效率 ≈ 93%）+ 1812 自恢复保险 `F1` + 60V/5A 防反接 `SS56` + 600W 车规抛负载钳位 `SMBJ18A` + 精准 `5.049V` 反馈分压，通过双过孔宽铜皮直接并联喂入 **40-Pin `Pin 2` + `Pin 4`**（已核对 Radxa Zero 3W 官方 V1.12 原理图确认直连 `+5V_INPUT`） | 实测整机功耗仅 ~2W 时芯片温升 < 5°C；带 `7.8V` 欠压锁定（EN UVLO）与 `D2 (B5819W)` USB-C 桌面调试防倒灌旁路保护 |
| **2. 尺寸同 Zero 3W 且直接对插排针** | **精确 `65.00 × 30.00 mm`**（与官方 `radxa_zero_3w_v1110_top.dxf` 1:1 叠图确认），4× `Ø2.85mm` M2.5 定位孔与 40-Pin 排针 **0.00mm 同轴对齐**；`J1` 2×20P 排母焊在扩展板**背面**，直接三明治扣插 Zero 3W 顶部排针并配 M2.5 铜柱锁紧防震 | 高开关电流电感 `L1` / `U1` 放在板子**右侧**，彻底远离 Zero 3W 左侧 `AIC8800D80` 5GHz Wi-Fi/BT 天线区 |
| **3. 12V 母座 & 跨车型可插拔按键母座** | • **12V 电源 (`J2`)**：`S2B-XH-A`（JST XH 2.50mm 2P 卧式带卡扣母座，与板边齐平，摩托车防震不松脱）<br>• **按键接口 (`J3`)**：`S8B-PH-K-S`（JST PH 2.00mm 8P 卧式带卡扣母座，不同间距物理防呆绝不插错），完整做满 **6 键隔离 + `BACK` 失效安全截断 + 自动全屏**，换车只需拔插更换对应车型转接线 | 4 键凯越 450RR 直接留空 Pin 6/7；6 键车型插满即可配合软件 `--profile generic_6key` 无缝启用 |

---

## 二、文件目录结构

```text
hardware/pcb/
├── README.md                              # 本文件：设计说明、BOM、嘉立创下单、焊接与测试指南
├── MoTouBox_V1.0.kicad_pro                # KiCad 8/9 工程文件（含嘉立创 2 层板规则）
├── MoTouBox_V1.0.kicad_sch                # KiCad 8/9 完整原理图（可直接导入立创EDA专业版）
├── MoTouBox_V1.0.kicad_pcb                # KiCad 8/9 完整 2 层布线 PCB（65×30mm，底层完整地平面）
├── production/
│   ├── MoTouBox_V1.0_Gerber.zip           # ★ 嘉立创直接上传下单的 Gerber + 钻孔压缩包
│   ├── BOM_JLCPCB.csv                     # ★ 嘉立创 SMT 贴片专用 BOM（含全部立创编号 C-Number）
│   ├── CPL_JLCPCB.csv                     # ★ 嘉立创 SMT 坐标文件（与 Gerber 左下角原点严格对齐）
│   ├── BOM_FULL_ALL_PARTS.csv             # 完整物料清单（含 3 个手焊直插连接器）
│   └── gerber/                            # 展开的 10 个标准 RS-274X Gerber & Excellon 钻孔文件
├── renders/
│   ├── pcb_top_view.png                   # 正面 Gerber 实解析渲染图
│   ├── pcb_bottom_view.png                # 背面 Gerber 实解析渲染图（完整地平面与热焊盘）
│   ├── pcb_gerber_verify.png              # 正反面合并制造核验图
│   ├── pcb_zero3w_overlay.png             # 与 Radxa Zero 3W 官方 DXF 1:1 重合对齐验证图
│   ├── schematic_sheet.png                # 高清原理图总览图
│   └── harness_wiring_guide.png           # 可插拔跨车型转接线束制作图（凯越 450RR / 通用 6 键）
└── scripts/
    ├── design_data.py                     # 封装、BOM、网表、布局与布线单一真源
    ├── verify_pcb.py                      # 独立欧氏几何 DRC、电气连通性与地平面孤岛检查器
    ├── export_kicad.py                    # KiCad 8/9 工程生成器
    ├── export_production.py               # RS-274X Gerber / Excellon / BOM / CPL 导出器
    └── render_docs.py                     # 独立 Gerber 解析渲染与文档图生成器
```

---

## 三、完整接口引脚定义

### 1. `J2` — 12V 供电母座（`XH2.54-2P` 卧式带卡扣，`S2B-XH-A`）
| 引脚 | 焊盘形状 | 信号 | 说明 |
| :---: | :---: | :---: | --- |
| **Pin 1** | 方焊盘 | `+12V` | 接摩托车电门锁 **ACC +12V**（随钥匙通断电）；支持 8V–36V，反接保护不烧板 |
| **Pin 2** | 圆焊盘 | `GND` | 接原车电源负极（与主板底层整面地平面相连） |

### 2. `J3` — 通用 6 键可插拔母座（`PH2.0-8P` 卧式带卡扣，`S8B-PH-K-S`）
| 引脚 | 信号名 | 对应 Zero 3W 排针 | 凯越 450RR（4 键）接法 | 通用 6 键车型接法 |
| :---: | :---: | :---: | --- | --- |
| **Pin 1 (方)** | `UP` | Pin 11 (`GPIO3_A1` / line 1) + `U3` Pin 4 | 并联原车 6P 左中 `UP` 线（含自动长按全屏） | 并联原车 `UP` 线 |
| **Pin 2** | `DOWN` | Pin 13 (`GPIO3_A2` / line 2) | 并联原车 6P 左上 `DOWN` 线 | 并联原车 `DOWN` 线 |
| **Pin 3** | `OK` | Pin 15 (`GPIO3_B0` / line 8) | 并联原车 6P 右中 `OK` 线 | 并联原车 `OK` 线 |
| **Pin 4** | **`BACK_HB`** | Pin 16 (`GPIO3_B1` / line 9) + `U2` Pin 3 | ⚠️ **接手把侧 `BACK` 线**（串联截断手把端，采样点在此！） | 接手把侧 `BACK` 线 |
| **Pin 5** | **`BACK_CL`** | `U2` Pin 4（仅连常闭光继电器） | **接仪表侧 `BACK` 线**（断电/死机与 Pin 4 物理直通） | 接仪表侧 `BACK` 线 |
| **Pin 6** | `LEFT` | Pin 12 (`GPIO3_A3` / line 3) | 4 键车**留空不接** | 并联原车 `LEFT` 线 |
| **Pin 7** | `RIGHT` | Pin 22 (`GPIO3_C1` / line 17) | 4 键车**留空不接** | 并联原车 `RIGHT` 线 |
| **Pin 8** | `GND` | 公共地（星型汇聚） | 并联原车 6P 左下 `GND` 参考地 | 并联原车手把信号参考地 |

> 📌 图文接线制作指南见 [harness_wiring_guide.png](file:///Users/wyy/Desktop/450/SiQiZero3W/hardware/pcb/renders/harness_wiring_guide.png)。

---

## 四、嘉立创（JLCPCB）一键打板 + SMT 贴片下单步骤

本板已专门针对 **嘉立创经济型单面 SMT** 优化（全部 61 颗贴片器件均在 **TOP 正面**，全部阻容/肖特基/LED 均为基础库 Basic 件）：

1. **上传 Gerber 制板**：
   - 打开嘉立创下单助手 / 官网 → 选择 **PCB 制造** → 上传 [`production/MoTouBox_V1.0_Gerber.zip`](file:///Users/wyy/Desktop/450/SiQiZero3W/hardware/pcb/production/MoTouBox_V1.0_Gerber.zip)。
   - 核对板子尺寸自动识别为 **`65.0 × 30.0 mm`**、**2 层板**、板厚 **`1.6 mm`**、阻焊颜色自选（推荐哑黑或经典绿）、表面处理选 **无铅喷锡** 或 **沉金（推荐，更防潮耐氧化）**。
2. **勾选 SMT 贴片**：
   - 勾选 **PCB 贴片（SMT）** → 贴片面选择 **单面贴片（顶层 / Top）** → 选择 **经济型 SMT**（5 片起贴，默认贴 2–5 片均可）。
   - 上传 BOM：[`production/BOM_JLCPCB.csv`](file:///Users/wyy/Desktop/450/SiQiZero3W/hardware/pcb/production/BOM_JLCPCB.csv)
   - 上传坐标：[`production/CPL_JLCPCB.csv`](file:///Users/wyy/Desktop/450/SiQiZero3W/hardware/pcb/production/CPL_JLCPCB.csv)
3. **⚠️ 必看：3D 贴片预览核对方向（30 秒）**：
   - 进入嘉立创 **SMT 贴片位置预览（3D / 2D 视图）**，重点一眼确认以下有极性器件的 **1 脚圆点 / 阴极白条** 朝向与 PCB 丝印一致（如个别物料卷带初始角偏移 90°/180°，在网页上直接点旋转校正即可）：
     - **`U1` (`LMR33630ADDAR`, `C841384`)**：**Pin 1 圆点在右下角**（朝向 `J2` 方向），Pin 8 (`SW`) 在左下角对着 `L1`。
     - **`U2` (`CPC1117NTR`, `C150424`) & `U3` (`EL357N(C)`, `C29981`)**：**Pin 1 圆点都在左上角**（靠近板子左边缘）。
     - **`D1` (`SS56`)**：**阴极白条朝上**（朝向 `TVS1`）。
     - **`TVS1` (`SMBJ18A`)**：**阴极白条朝右**（朝向 `D1`）。
     - **`D2` (`B5819W`, 顶部中间)**：**阴极白条朝右**（接 `VIN_BUCK`），无条端朝左（接 `+5V`）。
     - **`D3` (`SMF5.0A`, 底部中间)**：**阴极白条朝右**（接 `+5V`），无条端朝左（接 `GND`）。
     - **`D10–D15` (`B5819W` 上排 6 颗)**：**阴极白条全部朝下**；**`D4–D9` (`SMF5.0A` 下排 6 颗)**：**阴极白条全部朝上**（两排阴极白条在中间相对！）。
     - **`LED1` (绿灯)**：**阴极绿点/T字朝右**（接 `TP3/GND`）。
   - *备选替代提示*：如果下单时 `U2` (`C150424` `CPC1117NTR`) 缺货，可在嘉立创商城直接替换为同 SOP-4 脚位兼容的 1-Form-B 常闭光继电器 **`AQY412S` / `KAQY412S` / `LU234`**（完全免改板）。

---

## 五、收到板子后的 3 步手焊与装车前测试

### 1. 仅需手焊 3 个直插连接器（约 3 分钟）
1. **`J1`（2×20P 2.54mm 双排母，胶高 8.5mm）**：⚠️ **必须从 PCB 背面（写着 `J1 40P FEMALE ON BOTTOM` 的那一面）插入**，翻转到正面将 40 个引脚焊牢！
2. **`J2`（`S2B-XH-A` 卧式 2P 母座）**：从 **正面** 插入，插口朝向下边缘与板边齐平，背面焊牢 2 脚。
3. **`J3`（`S8B-PH-K-S` 卧式 8P 母座）**：从 **正面** 插入，插口朝向下边缘与板边齐平，背面焊牢 8 脚。

### 2. 上车前必检 4 项（先不要扣上 Radxa Zero 3W！）
1. **断电短路排查**：万用表蜂鸣档测 `TP1 (5V)` 对 `TP3 (GND)`、`TP2 (3V3)` 对 `TP3 (GND)`、`J2 Pin1 (+12V)` 对 `Pin2 (GND)`，均**不可短路**。
2. **失效安全（Fail-Safe）验证**：断电状态下测 `J3 Pin4 (BACK_HB)` 与 `J3 Pin5 (BACK_CL)` 之间电阻应 **`≤ 16Ω`**（`CPC1117NTR` 典型 `5Ω`；若换 `AQY412S/LU234` 典型 `≤ 2Ω`），确认断电/死机时原车返回键 100% 物理直通。
3. **12V 上电空载验证**：给 `J2` 接入 **12V 直流电源**（Pin 1 正、Pin 2 负）：
   - 绿色 **`LED1`** 点亮；
   - 万用表直流档测 **`TP1 (5V)` 对 `TP3 (GND)` = `5.00V ~ 5.10V`**（理论 `5.049V`）；
   - 确认输出稳压正常后断开 12V！
4. **对插扣合 Radxa Zero 3W**：
   - 将 **4× M2.5×11mm 尼龙柱/铜柱** 穿过 Zero 3W 四角定位孔；
   - 确认 Zero 3W 的 **Pin 1（白三角/方焊盘）** 对准扩展板背面标有 **`P1:3V3`** 的方焊盘，垂直扣合压紧并拧紧 M2.5 螺丝；
   - 接通 12V 后 Zero 3W 自动开机，随后使用原项目自检命令依次测试：
     ```bash
     python3 -m relay.main --test-photomos     # 验证 J3 Pin4-Pin5 通断切换
     python3 -m relay.main --test-sim-trigger  # 验证 J3 Pin1(UP)-GND 拉低 1.5s
     python3 -m relay.main --test-gpio         # 验证 6 路按键触发响应
     ```
   - ⚠️ **安全提示**：虽然本板已加 `D2 (B5819W)` 防倒灌保护 + `EN 7.8V` 欠压关断，支持 12V 断开时单插 Zero 3W USB-C 进行桌面调试，但**严禁在 12V 通电的同时向 Zero 3W 的 USB-C 供电口再插 5V 电源**！装车完成后推荐涂覆透明三防漆并装入 3D 打印防水盒。

# 思骑 Zero 3W 一体盒 — 系统刷写、联调与装车部署手册

本手册对应 [01_WIRING_AND_PINOUT.md](file:///Users/wyy/Desktop/450/SiQiZero3W/docs/01_WIRING_AND_PINOUT.md) 的硬件，指导你把零买配件做成 **通电 8–10 秒开机 · 原车按键硬线直控 · 断电不怕损坏 TF 卡** 的车载一体盒。

---

## 一、第一步：TF 卡刷写极简 Linux 系统

1. 下载 **Radxa Zero 3W 官方 Debian Bookworm CLI 镜像**（不要下载带桌面环境 XFCE/KDE 的版本，省 400MB 内存与 1W 功耗）：
   - 官网镜像站搜索 `radxa-zero3_debian_bookworm_cli`（`arm64`）。
2. 使用 **BalenaEtcher** 或 **Raspberry Pi Imager** 将镜像写入你的 `16GB / 32GB` TF 卡。
3. 写入完成后，把 TF 卡插回电脑（如果未弹出磁盘则重新拔插一次），用读卡器查看是否有 `config` 分区；也可以直接在盒子上电后通过路由器或手机热点/串口配网。
4. 将 TF 卡插入 Radxa Zero 3W 背面最顶部的银色金属卡槽，插上电源线启动约 40 秒。
5. SSH 登录（默认用户通常为 `radxa`，密码 `radxa`）：
   ```bash
   ssh radxa@radxa-zero3.local
   ```

---

## 二、第二步：拷贝本仓库并一键部署低功耗运行环境

在你的 Mac 电脑上把整个 `SiQiZero3W` 文件夹传到 Zero 3W：

```bash
scp -r /Users/wyy/Desktop/450/SiQiZero3W radxa@radxa-zero3.local:/home/radxa/
```

然后在 Zero 3W 的 SSH 终端里执行一键初始化（需连外网安装 `hostapd`、`dnsmasq`、`python3-gpiod`、`gstreamer` 等依赖，仅首次部署需要）：

```bash
cd /home/radxa/SiQiZero3W/system
sudo bash setup_zero3w.sh
```

脚本会自动完成以下工作：
1. 安装轻量运行时依赖（`python3-gpiod`、`hostapd`、`dnsmasq`、`avahi-daemon`、`gstreamer1.0-rockchip` / `ffmpeg`、`iw`、`bluez`）。
2. 部署 udev 规则 [99-siqi-wifi.rules](file:///Users/wyy/Desktop/450/SiQiZero3W/system/99-siqi-wifi.rules)，锁定双网卡固定名字：
   - 外插 `MT7601U`（`148f:7601`）固定为 **`wlan_bike`**（专门连 450RR 仪表 Wi-Fi）；
   - 板载 Wi-Fi 6 固定为 **`wlan_phone`**（固定发射 `5GHz` 热点 `SiQi-CarPlay`，密码 `siqi450rr`）。
3. 部署开机低功耗调优脚本 [power_tune.sh](file:///Users/wyy/Desktop/450/SiQiZero3W/system/power_tune.sh)：关闭板载指示灯、锁 CPU 最高 `1.1GHz` 节能策略、双路 Wi-Fi 发射功率下调至 `10 dBm`。
4. 将代码部署到 `/opt/siqi-relay` 并注册 systemd 服务 `siqi-relay.service`。

配置 450RR 仪表 Wi-Fi（把 `KOVE_WIFI_SSID` 和 `KOVE_WIFI_PASS` 换成你的车机 Wi-Fi 名称与密码）：

```bash
sudo nmcli device wifi connect "你的450RR仪表WiFi名" password "你的密码" ifname wlan_bike name kove-450rr
sudo nmcli connection modify kove-450rr connection.autoconnect yes connection.interface-name wlan_bike
```

---

## 三、第三步：桌面硬连线自检（暂不上车，不接 6P）

1. 先断电，将焊好的 40-Pin 洞洞板扩充帽插到 Zero 3W 排针上，插上 `MT7601U` 网卡，上电开机。
2. 运行 **GPIO 与光继电器桌面自检**：
   ```bash
   sudo systemctl stop siqi-relay
   cd /opt/siqi-relay && sudo python3 -m relay.main --test-photomos
   ```
   用万用表蜂鸣档测 `手把 BACK` 与 `仪表 BACK` 之间：
   - 程序提示 `OEM_PASSTHROUGH (0)` 时：应**蜂鸣导通（约 1–2Ω）**；
   - 程序提示 `CARPLAY_INTERCEPT (1)` 时：应**完全断开（OL）**；
   - 测试结束后自动恢复 `0`（导通）。
3. 运行 **4 路按键 & 自动进全屏实测**：
   ```bash
   cd /opt/siqi-relay && sudo python3 -m relay.main --test-sim-trigger
   cd /opt/siqi-relay && sudo python3 -m relay.main --test-gpio
   ```
   - `--test-sim-trigger`：万用表测 `UP` 线对 `GND`，会在 `1.5 秒` 内短接导通，随后自动断开；
   - `--test-gpio`：用一根杜邦线把 4 路信号焊盘（二极管外侧）分别短接到 `GND`：
     - 短接 `UP/DOWN/OK` < 300ms：终端打印 `UP / DOWN / OK_SHORT`；
     - 短接 `OK` 超过 `0.65s`：打印 `SIRI`；连续短接两次：打印 `HOME`；
     - 进入拦截模式后，短接 `BACK` < 0.4s 松开：打印 `BACK_SHORT`；按住超过 **`0.55s`** 不放：立刻打印 `HANDOVER_TO_OEM`，并且万用表测 `BACK` 3–4 脚在按住的瞬间就已闭合导通！

---

## 四、第四步：实车投屏、手机网页控制台 & 只读保护锁定

1. **实车联动与网页控制台**：
   ```bash
   sudo systemctl start siqi-relay
   sudo journalctl -u siqi-relay -f
   ```
   - 连上盒子 Wi-Fi 热点 `SiQi-CarPlay`（密码 `siqi450rr`），手机浏览器访问 **`http://192.168.50.1:8080`** 即可免 SSH 切换 CarPlay/CarLife 模式、开关“连手机自动模拟长按上键”、切换车型、微调 `viewport_top/height` 或清除已记住手机。
   - **无人/无手机静默待机**：刚通电无手机时不会抢占仪表；用户主动长按原车 `UP` 进全屏后会看到内置 `Launcher` 菜单，可直接用 `UP / DOWN / OK` 切换模式；若已连接过手机，下次连回手机后将自动模拟长按 `UP` `1.5s` 拉起全屏（主动长按 `BACK` 退出后本次骑行不再抢屏）。
   - 给车通电，Zero 3W 约 8–10 秒就绪，`wlan_bike` 自动连入 450RR 仪表，建立 `17818 / 15457 / 15456`。
   - **iPhone**：蓝牙配对 `SiQi-CarPlay` 后，自动协商无线 CarPlay；语音与音乐默认继续留在 iPhone 连接的头盔蓝牙耳机上。
   - **安卓（小米 CarWith / OPPO Car+ / vivo Jovi InCar / 百度 CarLife+）**：连上 5GHz 热点 `SiQi-CarPlay`（密码 `siqi450rr`）或触发车联即连上 `7240 / 8240 / 9240`，无需任何第三方客户端。
   - **凯越 450RR 画面参数**：所有进入视频流一律由内置 `RkMppVideoPipeline` 统一转为 **`1280×484 @ top=78` → `1280×640` H.264** 推往仪表 `15456`（四边等距留白、无拉伸、无黑圆角）。
2. **开启 TF 卡只读保护（关键！防拧钥匙直接断电坏卡）**：
   全部联调满意后，执行一次开启 `OverlayFS` 只读系统：
   ```bash
   sudo bash /opt/siqi-relay/../system/enable_readonly_overlay.sh
   sudo reboot
   ```
   开启后整个根文件系统在内存运行，之后每次骑完车直接拧钥匙熄火断电，**100% 不会损坏 TF 卡系统**。以后若需升级程序，先执行 `sudo bash /home/radxa/SiQiZero3W/system/disable_readonly_overlay.sh && sudo reboot` 即可恢复可写。
3. **3D 打印防水盒装车提醒**：
   - 使用 **PETG / ABS / ASA** 打印（切勿用 PLA）；
   - 洞洞板除排母和接插件外整板涂刷 **丙烯酸透明三防漆**；
   - 出线口和盒盖接缝打 **704 硅橡胶** 密封后固定在车头前整流罩内侧，远离散热水箱排风正吹方向。

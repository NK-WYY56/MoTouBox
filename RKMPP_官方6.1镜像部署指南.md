# 摩投盒子（MoTouBox）Radxa Zero 3W 官方 6.1 镜像（RKMPP 硬编）部署指南

本指南面向 **Radxa Zero 3W（RK3566 / 1GB RAM）**，基于瑞莎官方测试通过的 **Debian 12 Bookworm + Linux 6.1 BSP 镜像（`radxa-zero3_bookworm_kde_b1`）**，完成从空白 TF 卡刷机、裁剪桌面、部署 MoTouBox 固件、启用 RKMPP/RGA 硬件编解码，到封板制作只读量产母盘的完整流程。

---

## 1. 架构目标与前置准备

### 1.1 为什么切换至官方 6.1 BSP 镜像
- **解锁硬件编解码**：原生自带 `/dev/mpp_service`（VPU）和 `/dev/rga`（2D 硬件缩放/格式转换），将视频转码从 CPU `libx264` 卸载到硬件引擎，预计降低 **50%–70%+** 的视频处理 CPU 占用与整机发热。
- **免编译硬编插件**：瑞莎官方 Bookworm 源自带 `gstreamer1.0-rockchip1`（提供 `mppvideodec`、`mpph264enc` 等），与 `relay/video_pipeline.py` 的自动探测逻辑无缝衔接。
- **原厂驱动匹配度高**：板载 AIC8800D80（Wi-Fi 6 + 蓝牙 UART）与内核、设备树原厂配套，适合做量产母盘。

### 1.2 硬件与软件清单
- **空白 TF 卡**：建议 16GB 或 32GB 高耐久（High Endurance）A1/V30 卡（**原 DietPi TF 卡保持不动，作为兜底备份**）。
- **主板与外设**：Radxa Zero 3W、外接 **MT7601U** USB 无线网卡（VID:PID `148f:7601`）、稳定的 5V/3A 电源（或 12V-5V 车载降压供电）。
- **官方镜像**：从 Radxa Docs（Zero 3 资源下载汇总页）下载 `radxa-zero3_bookworm_kde_b1` 镜像。
- **烧录工具**：balenaEtcher 或 Raspberry Pi Imager（选择“自定义镜像”，不勾选树莓派专属高级配置）。
- **本地代码仓库**：`/Users/wyy/Desktop/450/MoTouBox`。

---

## 2. 阶段一：刷写镜像与裁剪桌面环境

### 2.1 刷卡与首次 SSH 登录
1. 使用烧录工具将 `radxa-zero3_bookworm_kde_b1` 写入新 TF 卡。
2. 插入 Zero 3W，接通电源并通过网线/路由器（或串口/HDMI）连接局域网，查看路由器分配的 IP 地址。
3. 通过 SSH 登录（官方默认账号通常为 `radxa`，密码 `radxa`）：
   ```bash
   ssh radxa@<板子IP>
   ```
4. 建议同步设置时区（避免日志时间戳偏移）：
   ```bash
   sudo timedatectl set-timezone Asia/Shanghai
   ```

### 2.2 关闭 KDE 桌面并释放内存（必做）
`kde_b1` 默认启动 SDDM 与 KDE Plasma 桌面，在 1GB 内存的 Zero 3W 上会占用 300–500MB 内存并拖慢冷启动 10 秒以上。作为车载无头盒子，第一步必须切回纯命令行启动：

```bash
# 切换默认启动目标为多用户命令行模式
sudo systemctl set-default multi-user.target

# 禁用显示管理器与车载用不到的后台服务
sudo systemctl disable --now sddm
sudo systemctl disable --now cups cups-browsed ModemManager 2>/dev/null || true
```

### 2.3 验证 6.1 内核与 RKMPP/RGA 设备节点
```bash
uname -r
ls -l /dev/mpp_service /dev/rga
```
预期结果：
- 内核版本为 `6.1.x`（Rockchip BSP）。
- `/dev/mpp_service` 与 `/dev/rga` 均存在。

---

## 3. 阶段二：处理板载蓝牙串口冲突

瑞莎官方镜像通常会自带 AIC8800 蓝牙初始化服务（在开机时对 `/dev/ttyS1` 执行复位与 `hciattach`）。而 MoTouBox 的 `system/siqi-bt-hci.service` 也会接管 `/dev/ttyS1`，且特意配置了等待 `wlan_phone` 和 `hostapd` 就绪后再拉起蓝牙，以防止 `COUNTRY_UPDATE` 冲断蓝牙串口。

**两个服务同时启用会争抢 `/dev/ttyS1` 导致蓝牙失败。** 请先排查镜像自带服务：

```bash
systemctl list-unit-files | grep -iE 'bt|hci|aic|bluetooth'
```

- 保留标准的 `bluetooth.service`。
- **实测提示（`radxa-zero3_bookworm_kde_b1`）**：镜像里的 `rsetup-aic8800-reset@.service` 会通过 `Wants=` 强制拉起 `rsetup-hciattach@ttyS1.service`（已带 `nosleep` 且能正常拿到有效 MAC），因此仅 `disable` 是不够的。
  - **推荐**：直接保留原厂 `rsetup-hciattach@ttyS1.service`，禁用 `siqi-bt-hci.service`（新版 `setup_zero3w.sh` 已自动识别处理，防止每秒撞 `Device or resource busy`）。
  - 若确实需要让 `siqi-bt-hci.service` 接管，则必须执行 `sudo systemctl mask rsetup-hciattach@ttyS1.service`。

---

## 4. 阶段三：部署 MoTouBox 固件与基础网络

### 4.1 上传代码仓库到板子
在 Mac 终端中将 `MoTouBox` 同步至 Zero 3W（排除大体积 `dist/` 历史包和 `.git/`）：

```bash
rsync -avz --exclude='.git' --exclude='dist' --exclude='__pycache__' \
  /Users/wyy/Desktop/450/MoTouBox/ radxa@<板子IP>:/home/radxa/MoTouBox/
```

### 4.2 插入 MT7601U 网卡并运行一键部署脚本
将 **MT7601U** USB 无线网卡插到 Zero 3W，然后在板子 SSH 中执行：

```bash
cd /home/radxa/MoTouBox
sudo bash system/setup_zero3w.sh
```

该脚本会自动完成以下工作：
1. 安装 Python 3、`python3-libgpiod`、`gpiod`、`python3-cryptography`、`python3-dbus`、`python3-gi`、`gir1.2-glib-2.0`、`python3-pil`、`fonts-wqy-microhei`、`hostapd`、`dnsmasq`、`avahi-daemon`、`iw`、`bluez`、`ffmpeg`，先装通用 GStreamer 包（`gstreamer1.0-tools`、`plugins-base`、`plugins-good`），再单独尝试安装 `gstreamer1.0-rockchip1`（避免后者缺失导致前三个也被跳过）。
2. 部署 `relay/` 与 `system/` 至 `/opt/siqi-relay/relay` 和 `/opt/siqi-relay/system`（确保第 7 节只读与 `/data` 分区脚本可直接运行）。
3. 安装双网卡 udev 规则（`/etc/udev/rules.d/99-siqi-wifi.rules`）：
   - 外接 MT7601U（`148f:7601`）→ `wlan_bike`
   - 板载 SDIO AIC8800（`*mmc*`）→ `wlan_phone`
4. 配置 5GHz 手机热点（`hostapd-siqi.conf`：SSID `KOVE`，密码 `12345678`，5GHz 信道 36）与 DHCP（`dnsmasq-siqi.conf`：`192.168.50.1/24`，分配 `192.168.50.10–50`，不下发 DNS 保证手机保留 4G/5G 蜂窝网络）。
5. 启用 `siqi-power-tune.service`、`siqi-bt-hci.service`、`bluetooth.service`、`hostapd`、`dnsmasq`、`avahi-daemon`、`siqi-relay.service`。

### 4.3 确保 `wlan_phone` 静态 IP 生效（Bookworm 关键适配）
瑞莎 Bookworm 默认使用 NetworkManager，`setup_zero3w.sh` 将 `wlan_phone` 设为了 NetworkManager `unmanaged`，转而通过 `/etc/network/interfaces.d/siqi-ap` 配置 `192.168.50.1/24`。请确保 `ifupdown` 已安装，防止重启后 `wlan_phone` 没有静态 IP：

```bash
sudo apt-get install -y ifupdown
sudo reboot
```

---

## 5. 阶段四：重启后 5 项核心验收

重启并重新 SSH 登录后，按以下 5 步逐一核对。

### 5.1 验证双网卡命名、静态 IP 与热点服务
```bash
ip -br addr show wlan_phone wlan_bike
systemctl status hostapd dnsmasq --no-pager -l
```
合格标准：
- `wlan_phone` 状态为 `UP`，IP 为 `192.168.50.1/24`。
- `wlan_bike` 正常出现。
- `hostapd` 与 `dnsmasq` 均为 `active (running)`，手机可搜到 5GHz 热点 `KOVE`。

> **若 `wlan_phone` 没有分配到 `192.168.50.1/24`**：可给 `hostapd` 增加一个 systemd drop-in 兜底：
> ```bash
> sudo mkdir -p /etc/systemd/system/hostapd.service.d
> sudo tee /etc/systemd/system/hostapd.service.d/ip.conf <<'EOF'
> [Service]
> ExecStartPre=/sbin/ip addr replace 192.168.50.1/24 dev wlan_phone
> EOF
> sudo systemctl daemon-reload && sudo systemctl restart hostapd dnsmasq
> ```

### 5.2 验证板载 AIC8800 蓝牙
```bash
systemctl status siqi-bt-hci.service bluetooth.service --no-pager
hciconfig -a
```
合格标准：
- `siqi-bt-hci.service` 与 `bluetooth.service` 均正常运行。
- `hci0` 状态为 `UP RUNNING`，且 `BD Address` 为有效 MAC 地址（**不能是 `00:00:00:00:00:00`**）。

### 5.3 验证 GPIO 编号与手把按键
`siqi-relay.service` 默认指定 `--gpio-chip /dev/gpiochip3`，停止时通过 `gpioset --mode=exit gpiochip3 10=0 20=0` 确保 PhotoMOS 与 SIM_TRIGGER 释放。请先核对 6.1 内核下的 chip 映射：

```bash
gpiodetect
cd /opt/siqi-relay && sudo python3 -m relay.main --test-gpio
```
合格标准：
- `gpiochip3` 正常对应 RK3566 GPIO Bank 3（32 lines）。
- 按下测试按键时终端能即时打印边沿事件，响应延迟保持在 2–4ms 级别。

### 5.4 验证 GStreamer RKMPP 硬编插件
`relay/video_pipeline.py` 的 `_detect_backend()` 会按 `gstreamer` → `ffmpeg_rkmpp` → `ffmpeg_x264` 的优先级自动探测硬件编码器。执行检查：

```bash
gst-inspect-1.0 mpph264enc | head -n 5
gst-inspect-1.0 mppvideodec | head -n 5
gst-inspect-1.0 rgaconvert | head -n 5
gst-inspect-1.0 videobox | head -n 5
```
并查询 `siqi-relay` 当前自动选中的后端（网页端默认绑定 `192.168.50.1:8080`，仅在 `192.168.50.1` 不可用时才回退 `127.0.0.1`）：
```bash
curl -s 192.168.50.1:8080/api/status | python3 -m json.tool | grep -E 'backend|proc_alive|last_error'
```
合格标准：`"backend": "gstreamer"`，且 `last_error` 为空。

> 提示：`_detect_backend()` 目前只检查 `mpph264enc`，建议起流投屏时再确认一次 `backend` 没有因缺失 `rgaconvert`/`videobox` 或 `mpph264enc` 参数不匹配（如 `profile=baseline`）而回退成 `ffmpeg_x264`。

### 5.5 实测结论（`gstreamer1.0-rockchip1 1.14-4`）
在 `radxa-zero3_bookworm_kde_b1` 上实测发现：
- **没有 `rgaconvert`**，且 **`videobox` 不支持 `NV12`**（直接用会报错并回退 `ffmpeg_x264`）。
- **最佳管线已直接写入 `relay/video_pipeline.py`**：使用 `mppvideodec format=NV12 width=1280 height=484 ! compositor background=black sink_0::ypos=78 ! video/x-raw,format=NV12,width=1280,height=640 ! mpph264enc bps=... gop=20 qp-init=24 profile=baseline header-mode=each-idr`（全屏 `top=0` 时跳过 `compositor`）。
- **实测对比（10s `1280×560 @ 30fps` → `1280×640`）**：
  - `ffmpeg_x264`：耗时 `8.28s`，总 CPU `14.84s`（约 148% @ 实时）
  - 优化后 GStreamer RKMPP：耗时 `2.19s`，总 CPU **`3.10s`**（约 31% @ 实时，**CPU 降低 79.1%**，300/300 帧零报错）
- 冷启动首次 `gst-inspect-1.0` 扫描耗时约 `15s`，`video_pipeline.py` 探测超时已调至 `20s`，不会再误回退 `ffmpeg_x264`。

如仍需源码编译 `ffmpeg-rockchip`（备选）：
  1. 编译前先挂 **2GB 临时 Swap**，避免 1GB 内存编译触发 OOM：
     ```bash
     sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
     sudo mkswap /swapfile && sudo swapon /swapfile
     ```
  2. 依次源码编译安装 `nyanmisaka/mpp`（`jellyfin-mpp` 分支）、`nyanmisaka/rk-mirrors`（`jellyfin-rga` 分支）和 `nyanmisaka/ffmpeg-rockchip`（**务必使用 `make -j2`**，不要用 `-j$(nproc)`）。
  3. **修正 `video_pipeline.py` 第 805–845 行**：给输入端补上 `-hwaccel rkmpp -hwaccel_output_format drm_prime`，并将 `vf` 中的 `scale_rkrga` 与软件滤镜 `pad` 之间加入 `hwdownload,format=nv12` 与 `hwupload`（否则 `drm_prime` 帧无法直接喂给 CPU `pad` 滤镜，会触发失败并回退 `ffmpeg_x264`）。
  4. 编译验证通过后关闭并删除临时 Swap：
     ```bash
     sudo swapoff /swapfile && sudo rm -f /swapfile
     ```

---

## 6. 阶段五：实车 / 桌测与温控压测

### 6.1 配对仪表 Wi-Fi（首次）
使用 `nmcli` 可快速在桌面测试阶段将 `wlan_bike` 连接到凯越 450RR 仪表热点：
```bash
sudo nmcli dev wifi list ifname wlan_bike
sudo nmcli dev wifi connect "<仪表WiFi名>" password "<密码>" ifname wlan_bike
```
> **注意（封板只读前必看）**：`nmcli` 会将配置写入 `/etc/NetworkManager/system-connections/`，而 `relay/wifi_manager.py` 与 `system/setup-data-partition.sh` 默认持久化的是 `/etc/wpa_supplicant/wpa_supplicant.conf`。开启只读 `/data` 前，建议统一通过盒子网页端（或 `wpa_supplicant.conf`）保存仪表 Wi-Fi，避免重启丢失。

### 6.2 投屏压测与关键指标核对
手机连接 `KOVE`（或蓝牙配对自动切 5GHz CarPlay），连续导航投屏 **15 分钟**，同时在另一个 SSH 窗口监控（也可直接看网页端 `http://192.168.50.1:8080` 的 CPU 占用与芯片温度）：

```bash
# 实时查看 CPU 占用、视频后端与 SoC 温度
watch -n 2 '
  echo "=== Temp (mC) ===";
  cat /sys/class/thermal/thermal_zone*/temp;
  echo "=== Pipeline ===";
  curl -s 192.168.50.1:8080/api/status | python3 -c "import sys,json; d=json.load(sys.stdin); print(d[\"runtime\"][\"video_pipeline\"])";
  echo "=== Top CPU ===";
  ps -eo pid,comm,%cpu,%mem --sort=-%cpu | head -n 6
'
```

验收检查项：
- [ ] `backend` 稳定保持在 `gstreamer`（或 `ffmpeg_rkmpp`），未发生回退至 `ffmpeg_x264`。
- [ ] 画面分辨率与黑边对齐正常（`1280×640`，`viewport_top=78`，`viewport_height=484`），静态主界面无卡滞 1 帧现象。
- [ ] 整机 CPU 占用大幅低于软编时期，SoC 温度明显更低且无过热降频。
- [ ] 手把按键控制 CarPlay/CarLife 响应正常，熄火断电与重新上电冷启动回连稳定。

---

## 7. 阶段六：只读文件系统与量产母盘封板

所有功能实车验证通过后，再启用防断电只读保护并制作批量出货母盘。

### 7.1 （推荐）配置独立 128MB 持久化 `/data` 分区
如果希望根分区 100% 永久只读，同时保留用户蓝牙配对、车机 Wi-Fi 配置和 OTA 升级能力：
1. 在电脑上用 `gparted` / `fdisk` 将 TF 卡主分区末尾缩出 128MB，新建 ext4 分区并打卷标 `MOTOU_DATA`：
   ```bash
   sudo mkfs.ext4 -L MOTOU_DATA /dev/<新建分区>
   ```
2. 插回板子启动后运行：
   ```bash
   sudo bash /opt/siqi-relay/system/setup-data-partition.sh
   ```

### 7.2 量产前清理（避免把个人测试信息打进母盘）
```bash
# 清理开发调试用 Wi-Fi 连接（保留通用配置，删除个人家庭 Wi-Fi）
sudo nmcli connection show
# sudo nmcli connection delete "<你的家庭WiFi名>"

# 清理 apt 缓存与历史测试日志，减小母盘镜像体积
sudo apt-get clean
sudo journalctl --vacuum-time=1m
history -c
sudo rm -f ~/.bash_history /root/.bash_history
```

### 7.3 启用只读 OverlayFS 并验证生效
```bash
sudo bash /opt/siqi-relay/system/enable_readonly_overlay.sh

# 瑞莎官方镜像使用 extlinux.conf + initrd，务必刷新 initramfs 与引导配置
sudo update-initramfs -u
sudo u-boot-update 2>/dev/null || true
sudo reboot
```

重启后**必须**验证 `/` 已由 `overlay` 接管：
```bash
mount | grep -E 'overlay| / '
```
看到根目录 `/` 的文件系统类型为 `overlay`（底层的 `ext4` 挂在 `/media/root-ro` 为 `ro`）即代表防断电保护生效。

> 以后如需临时修改系统或升级内核，运行 `sudo bash /opt/siqi-relay/system/disable_readonly_overlay.sh && sudo reboot` 即可切回可写模式，改完后再重新执行 `enable_readonly_overlay.sh`。

### 7.4 导出量产母盘镜像
1. 执行 `sudo poweroff`，彻底断电后拔出 TF 卡插入电脑读卡器。
2. 使用磁盘工具（Mac 可用 `dd` 配合 `pishrink` 在 Linux 上压缩空白空间）导出 `.img` 镜像，作为预售发货的统一量产母盘。

---

## 8. 常见故障速查表

| 现象 | 可能原因 | 排查与修复命令 |
| :--- | :--- | :--- |
| `wlan_phone` 启动后没有 `192.168.50.1` | 缺少 `ifupdown` 或 NetworkManager 抢占网卡 | 检查 `/etc/NetworkManager/conf.d/99-siqi-unmanaged.conf`，安装 `ifupdown` 或给 `hostapd` 加 `ExecStartPre` 设 IP |
| `hciconfig` 显示 `BD Address: 00:00:00:00:00:00` 或无 `hci0` | 官方自带蓝牙服务与 `siqi-bt-hci.service` 抢占 `/dev/ttyS1` | `ps aux \| grep hciattach` 检查是否出现两个进程，禁用官方自带 AIC8800 蓝牙服务后重启 |
| `/api/status` 显示 `backend: ffmpeg_x264` | 缺少 `gstreamer1.0-rockchip1` 或 `rgaconvert` 报错触发自动回退 | 跑 `journalctl -u siqi-relay -n 100 --no-pager` 查看管线报错，按 5.5 节切换 `videoconvert` 或 `ffmpeg_rkmpp` |
| 启用 `overlayroot` 重启后 `/` 仍是 `ext4` | `extlinux.conf` 未加载包含 `overlayroot` hook 的新 `initrd` | 执行 `sudo update-initramfs -u && sudo u-boot-update`，核对 `/boot/extlinux/extlinux.conf` 中的 `initrd` 路径 |
| 投屏启动 5 秒后黑屏或花屏 | 仪表 Wi-Fi 信道干扰或编码器缺少首帧 IDR | 查看 `journalctl -u siqi-relay -f` 确认是否有 `VideoPipeline stderr` 或 `decoder_error` 触发重拉 IDR |

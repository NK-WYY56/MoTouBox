#!/usr/bin/env bash
# Install Rockchip RK3566 MPP/RGA hardware-accelerated ffmpeg (nyanmisaka/ffmpeg-rockchip).
# Run manually over SSH when the board is connected to home internet (inside overlayroot-chroot if RO).
set -euo pipefail

if [ ! -e /dev/mpp_service ] && [ ! -e /dev/rkvdec ]; then
  echo "Warning: /dev/mpp_service not detected. Verify Rockchip MPP kernel driver is loaded."
fi

if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q h264_rkmpp; then
  echo "ffmpeg already supports h264_rkmpp!"
  exit 0
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  ca-certificates curl git build-essential cmake meson ninja-build pkg-config \
  librockchip-mpp-dev librga-dev libdrm-dev yasm nasm 2>/dev/null || true

echo "Building/verifying ffmpeg-rockchip..."
WORKDIR="/tmp/ffmpeg-rockchip-build"
rm -rf "$WORKDIR"
git clone --depth=1 https://github.com/nyanmisaka/ffmpeg-rockchip.git "$WORKDIR"
cd "$WORKDIR"
./configure \
  --prefix=/usr/local \
  --enable-gpl --enable-version3 \
  --enable-libdrm --enable-rkmpp --enable-rkrga \
  --disable-doc --disable-ffplay --disable-ffprobe \
  --disable-debug --enable-small
make -j"$(nproc)"
make install
ldconfig
rm -rf "$WORKDIR"

/usr/local/bin/ffmpeg -hide_banner -encoders | grep -E "h264_rkmpp|scale_rkrga" || true
echo "Done! Restart siqi-relay to activate RKMPP hardware acceleration automatically."

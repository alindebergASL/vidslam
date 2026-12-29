#!/usr/bin/env bash
# Install ffmpeg/ffprobe and the DejaVu fonts the renderer and mock
# providers use. apt first (bounded, so a mirror outage can't hang the job,
# and tried again: what was downloaded is kept), then prebuilt files for
# whatever is still missing. The prebuilt FFmpeg is one fixed release, the
# version apt gives on this runner: a development build reads colour tags and
# places pictures differently, and failed tests nobody had broken.
set -uo pipefail

FFMPEG_VERSION=8.0.1
MICROMAMBA=micromamba-2.10.0-1.tar.bz2
MICROMAMBA_SHA256=ac4e93e4e20c41525042e7c789efc6a3a615a954dfed52afebe83ddafe4199ad

FONT_DIR=/usr/share/fonts/truetype/dejavu
have_all() {
  command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null && [ -f "$FONT_DIR/DejaVuSans-Bold.ttf" ]
}

if ! have_all; then
  APT="-o Acquire::Retries=3 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20"
  timeout 240 sudo apt-get $APT update || echo "apt update failed or timed out"
  for attempt in 1 2 3; do
    timeout 180 sudo apt-get $APT install -y --no-install-recommends ffmpeg fonts-dejavu-core && break
    echo "apt install attempt $attempt failed or timed out"
    sleep 5
    sudo dpkg --configure -a || true  # in case it was stopped halfway through unpacking
  done
fi

fetch() {  # url dest
  for attempt in 1 2 3; do
    curl -fsSL --retry 3 --connect-timeout 20 --max-time 300 -o "$2" "$1" && return 0
    echo "download attempt $attempt of $1 failed"; sleep 10
  done
  return 1
}

tmp=$(mktemp -d)
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  echo "installing ffmpeg $FFMPEG_VERSION from conda-forge"
  fetch "https://conda.anaconda.org/conda-forge/linux-64/$MICROMAMBA" "$tmp/micromamba.tar.bz2" || exit 1
  echo "$MICROMAMBA_SHA256  $tmp/micromamba.tar.bz2" | sha256sum -c - || exit 1
  tar -xjf "$tmp/micromamba.tar.bz2" -C "$tmp" bin/micromamba || exit 1
  sudo env MAMBA_ROOT_PREFIX="$tmp/root" timeout 300 "$tmp/bin/micromamba" create -y -q -p /opt/ffmpeg \
    --override-channels -c conda-forge "ffmpeg=$FFMPEG_VERSION=gpl*" || exit 1
  sudo ln -sf /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/
fi
if [ ! -f "$FONT_DIR/DejaVuSans-Bold.ttf" ]; then
  echo "installing the DejaVu fonts"
  fetch https://github.com/dejavu-fonts/dejavu-fonts/releases/download/version_2_37/dejavu-fonts-ttf-2.37.tar.bz2 "$tmp/dejavu.tar.bz2" || exit 1
  tar -xjf "$tmp/dejavu.tar.bz2" -C "$tmp"
  sudo mkdir -p "$FONT_DIR"
  sudo cp "$tmp"/dejavu-fonts-ttf-2.37/ttf/*.ttf "$FONT_DIR/"
  command -v fc-cache >/dev/null && sudo fc-cache -f >/dev/null || true
fi
sudo rm -rf "$tmp"

ffmpeg -hide_banner -version | head -1
ffprobe -hide_banner -version | head -1
ls "$FONT_DIR"/DejaVuSans.ttf "$FONT_DIR"/DejaVuSans-Bold.ttf

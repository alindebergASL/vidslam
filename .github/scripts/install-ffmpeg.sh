#!/usr/bin/env bash
# Install ffmpeg/ffprobe and the DejaVu fonts the renderer and mock
# providers use. apt first (bounded, so a mirror outage can't hang the job,
# and tried again: what was downloaded is kept, and from the second try the
# runner's nearby mirror is left out), then prebuilt files from GitHub
# releases for whatever is still missing. The prebuilt FFmpeg is a release
# build: a development build once placed pictures differently and failed
# tests nobody had broken.
set -uo pipefail

FONT_DIR=/usr/share/fonts/truetype/dejavu
MIRRORS=/etc/apt/apt-mirrors.txt  # nearest first
# One build, so that a fallback today is the one tested before. Month-end
# builds are kept for long, daily ones for about two weeks: when this one is
# gone, take a newer month-end one, its sum from that release's checksums.sha256.
BUILD=autobuild-2026-11-30-12-45/ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1.tar.xz
BUILD_SHA256=3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da
have_all() {
  command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null && [ -f "$FONT_DIR/DejaVuSans-Bold.ttf" ]
}

nearby_mirror_out() {
  if grep -qs "^[^#]*//archive.ubuntu.com" "$MIRRORS"; then
    sudo sed -i "/azure/d" "$MIRRORS"
  fi
}

if ! have_all; then
  APT="-o Acquire::Retries=3 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20"
  for attempt in 1 2 3; do
    # Without Error-Mode a list that couldn't be fetched is only a warning.
    timeout 90 sudo apt-get $APT -o APT::Update::Error-Mode=any update && break
    echo "apt update attempt $attempt failed or timed out"
    nearby_mirror_out
    [ "$attempt" = 3 ] || sleep 5
  done
  for attempt in 1 2 3; do
    timeout 180 sudo apt-get $APT install -y --no-install-recommends ffmpeg fonts-dejavu-core && break
    echo "apt install attempt $attempt failed or timed out"
    sleep 5
    sudo dpkg --configure -a || true  # in case it was stopped halfway through unpacking
    nearby_mirror_out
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
  echo "installing a prebuilt ffmpeg release"
  fetch "https://github.com/BtbN/FFmpeg-Builds/releases/download/$BUILD" "$tmp/ffmpeg.tar.xz" || exit 1
  echo "$BUILD_SHA256  $tmp/ffmpeg.tar.xz" | sha256sum -c - || exit 1
  tar -xJf "$tmp/ffmpeg.tar.xz" -C "$tmp" || exit 1
  sudo install -m 0755 "$tmp"/ffmpeg-*/bin/ffmpeg "$tmp"/ffmpeg-*/bin/ffprobe /usr/local/bin/
fi
if [ ! -f "$FONT_DIR/DejaVuSans-Bold.ttf" ]; then
  echo "installing the DejaVu fonts"
  fetch https://github.com/dejavu-fonts/dejavu-fonts/releases/download/version_2_37/dejavu-fonts-ttf-2.37.tar.bz2 "$tmp/dejavu.tar.bz2" || exit 1
  tar -xjf "$tmp/dejavu.tar.bz2" -C "$tmp"
  sudo mkdir -p "$FONT_DIR"
  sudo cp "$tmp"/dejavu-fonts-ttf-2.37/ttf/*.ttf "$FONT_DIR/"
  command -v fc-cache >/dev/null && sudo fc-cache -f >/dev/null || true
fi
rm -rf "$tmp"

# Installed isn't enough: they must run (a half-unpacked one doesn't).
ffmpeg -hide_banner -version >/dev/null && ffprobe -hide_banner -version >/dev/null || exit 1
ffmpeg -hide_banner -version | head -1
ffprobe -hide_banner -version | head -1
ls "$FONT_DIR"/DejaVuSans.ttf "$FONT_DIR"/DejaVuSans-Bold.ttf

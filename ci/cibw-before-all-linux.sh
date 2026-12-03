#!/bin/sh
# Run by cibuildwheel in its Linux build containers: Git, which applies patches/ to TagLib, and ffmpeg, which makes the
# tests' audio
set -eu
if command -v apk >/dev/null; then
  # musllinux (Alpine)
  apk add --no-cache git ffmpeg
else
  # manylinux_2_28 (AlmaLinux 8): ffmpeg comes from RPM Fusion, which needs EPEL and PowerTools
  dnf install -y git epel-release dnf-plugins-core
  dnf config-manager --set-enabled powertools
  dnf install -y "https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-$(rpm -E %rhel).noarch.rpm"
  dnf install -y ffmpeg
fi
ffmpeg -hide_banner -version | head -1

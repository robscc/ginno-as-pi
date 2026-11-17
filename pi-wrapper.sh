#!/bin/bash
# pi 影子 wrapper：把 Multica daemon 对 pi 的调用转发给 Ginno。
# 回切真 pi：export GINNO_PI_REAL=1，或 touch ~/.config/pi-shim/off
if [ -n "$GINNO_PI_REAL" ] || [ -f "$HOME/.config/pi-shim/off" ]; then
  exec /opt/homebrew/bin/pi "$@"
fi
exec /Users/songchenshuan/.local/bin/ginno-pi "$@"

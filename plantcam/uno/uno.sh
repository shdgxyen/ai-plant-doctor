#!/bin/bash
# 在树莓派上读写 Uno 固件（avrdude 装在 ~/.local/avrdude，不需要 sudo）
#   ./uno.sh backup            把 Uno 现在的固件读出来存成 backup-时间.hex
#   ./uno.sh flash <文件.hex>  烧录固件（烧录期间网页服务会暂时断开 Uno）
set -euo pipefail
cd "$(dirname "$0")"
AVR=~/.local/avrdude/root
PORT=$(ls /dev/serial/by-id/*1a86*7523* 2>/dev/null | head -1 || true)
PORT=${PORT:-/dev/ttyUSB0}

avrdude() {
  # 最多 2 分钟：万一串口出问题也不会一直卡住
  LD_LIBRARY_PATH=$AVR/usr/lib/aarch64-linux-gnu timeout 120 "$AVR/usr/bin/avrdude" \
    -C "$AVR/etc/avrdude.conf" -p atmega328p -c arduino -P "$PORT" -b 115200 "$@"
}

port_in_use() {
  local dev
  dev=$(readlink -f "$PORT")
  for p in /proc/[0-9]*; do
    ls -l "$p/fd" 2>/dev/null | grep -q " -> $dev\$" && return 0
  done
  return 1
}

# 烧录 / 备份前先建“烧录中”锁文件：网页服务看到它就松开串口、也不会去重连（包括刚重启的服务），
# 确认没有进程占着串口才开始，否则两边同时读写会把固件写坏；脚本退出时自动删锁，网页服务随后自动重连
LOCK=/tmp/plantcam-uno-flashing
acquire_port() {
  touch "$LOCK"
  trap 'rm -f "$LOCK"' EXIT
  for _ in $(seq 1 15); do
    port_in_use || return 0
    sleep 1
  done
  echo "串口仍被占用，已取消（Uno 上的程序没有改动）"
  exit 1
}

case "${1:-}" in
  backup)
    out="backup-$(date +%Y%m%d-%H%M%S).hex"
    acquire_port
    avrdude -U "flash:r:$out:i"
    echo "已备份到 $PWD/$out"
    ;;
  flash)
    [ -f "${2:-}" ] || { echo "用法: $0 flash <文件.hex>"; exit 1; }
    acquire_port
    # 这块 CH340 串口偶尔丢一个字节导致校验失败，失败就重烧，最多 3 次
    ok=0
    for try in 1 2 3; do
      if avrdude -U "flash:w:$2:i"; then ok=1; break; fi
      echo "== 第 $try 次烧录校验失败，重试"
    done
    [ $ok = 1 ] || { echo "烧录失败"; exit 1; }
    echo "烧录成功"
    ;;
  *)
    echo "用法: $0 backup | flash <文件.hex>"
    exit 1
    ;;
esac

#!/bin/sh
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DATA_DIR="${DATA_DIR:-/data}"
MUSIC_DIR="${MUSIC_DIR:-/music}"
NCM_INBOX_DIR="${NCM_INBOX_DIR:-/ncm_inbox}"

mkdir -p "$DATA_DIR" "$MUSIC_DIR" "$NCM_INBOX_DIR"

if [ "$(id -u)" = "0" ]; then
    # 仅递归修正小体积的 /data 目录权限
    chown -R "${PUID}:${PGID}" "$DATA_DIR"

    # 对音乐库与收件箱仅修正顶层目录，避免重启时扫描海量文件卡顿
    chown "${PUID}:${PGID}" "$MUSIC_DIR" "$NCM_INBOX_DIR" 2>/dev/null || true

    exec gosu "${PUID}:${PGID}" "$@"
else
    exec "$@"
fi

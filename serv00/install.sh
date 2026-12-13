#!/bin/sh
set -eu
cd "$(dirname "$0")"

# Serv00（FreeBSD）安装脚本。它会随 tar.gz 一起下发，无需单独上传。
# 前置：先在 DevilWEB 面板 -> Ports -> Add port 申请一个 TCP 端口（例如 12345）。

PKG="wb2api-freebsd-amd64.tar.gz"
[ -f "$PKG" ] || { echo "缺少 $PKG，请把构建产物传到本目录" >&2; exit 1; }

PORT="${WB2A_PORT:-${1:-}}"
if [ -z "$PORT" ]; then
    echo "用法: WB2A_PORT=12345 sh install.sh   （12345 换成你在面板申请的端口）" >&2
    exit 1
fi

echo "[install] 解压……"
tar -xzf "$PKG" -C .
chmod +x wb2api login signin credit 2>/dev/null || true
for s in login.sh signin.sh credit.sh install.sh; do
    [ -f "$s" ] && chmod +x "$s" 2>/dev/null || true
done

[ -f config.json ] || cp config.example.json config.json
mkdir -p auths data

export WB2A_LISTEN="0.0.0.0:${PORT}"
export WB2A_NO_BROWSER=1

echo "[install] 重启进程……"
pkill -f "[w]b2api -config" 2>/dev/null || true
sleep 1
nohup ./wb2api -config config.json >> wb2api.log 2>&1 &
sleep 2

if pgrep -f "[w]b2api -config" >/dev/null 2>&1; then
    echo "[install] 已启动。最近日志："
    tail -n 15 wb2api.log || true
else
    echo "[install] 启动失败，日志：" >&2
    tail -n 30 wb2api.log || true
    exit 1
fi

# 保活：每 5 分钟检查一次，进程没了就拉起（Serv00 重启机器后也能自动恢复）
CRON_CMD="cd $PWD && pgrep -f wb2api >/dev/null 2>&1 || (WB2A_LISTEN=0.0.0.0:${PORT} WB2A_NO_BROWSER=1 nohup ./wb2api -config config.json >> wb2api.log 2>&1 &)"
( crontab -l 2>/dev/null | grep -v 'wb2api -config' ; echo "*/5 * * * * $CRON_CMD" ) | crontab -
echo "[install] 已写入 crontab 保活（每 5 分钟）"

echo ""
echo "[install] 完成。"
echo "  面板: http://<你的登录名>.serv00.net:${PORT}/panel/"
echo "  自检: curl -s http://127.0.0.1:${PORT}/healthz   （池空时 503 正常）"
echo "  注意: Serv00 要求 90 天内至少登录一次面板或 SSH，否则删号"

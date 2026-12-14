#!/usr/bin/env bash
set -euo pipefail

# Render Free 实例文件系统是临时盘，每次休眠/重启/重部署都会清空。
# 因此把账号凭证与状态文件全部放到可写的临时目录，凭证由下面三种方式之一注入还原：
#   1) 环境变量 WB2A_AUTHS_B64        —— 一行 base64（tar.gz 的 base64）
#   2) Secret File /etc/secrets/auths.b64    —— 同上内容，存成文件，避免环境变量过长
#   3) Secret File /etc/secrets/auths.tar.gz —— 直接上传 tar.gz 二进制
# 优先级按上面顺序，先命中先用；校验不通过就忽略并空池启动，绝不让容器退出。
BASE=/tmp/wb2api
AUTH_DIR="$BASE/auths"
TARBALL="$BASE/auths.tar.gz"
SECRETS="${WB2A_SECRETS_DIR:-/etc/secrets}"
mkdir -p "$AUTH_DIR" "$BASE/data"

SRC="none"
if [ -n "${WB2A_AUTHS_B64:-}" ]; then
    SRC="WB2A_AUTHS_B64"
elif [ -f "$SECRETS/auths.b64" ]; then
    SRC="$SECRETS/auths.b64"
elif [ -f "$SECRETS/auths.tar.gz" ]; then
    SRC="$SECRETS/auths.tar.gz"
fi

ok=0
if [ "$SRC" = "WB2A_AUTHS_B64" ]; then
    if printf '%s' "$WB2A_AUTHS_B64" | base64 -d > "$TARBALL" 2>/dev/null; then
        ok=1
    fi
elif [ "$SRC" = "$SECRETS/auths.b64" ]; then
    if base64 -d < "$SRC" > "$TARBALL" 2>/dev/null; then
        ok=1
    fi
elif [ "$SRC" = "$SECRETS/auths.tar.gz" ]; then
    if cp "$SRC" "$TARBALL" 2>/dev/null; then
        ok=1
    fi
fi

if [ "$ok" = "1" ] && tar -tzf "$TARBALL" >/dev/null 2>&1; then
    tar -xzf "$TARBALL" -C "$AUTH_DIR"
    n=$(ls -1 "$AUTH_DIR" | wc -l | tr -d ' ')
    echo "[entrypoint] restored $n auth file(s) from $SRC"
    rm -f "$TARBALL"
else
    rm -f "$TARBALL"
    if [ "$SRC" = "none" ]; then
        echo "[entrypoint] no auths source; start with empty account pool (add via panel)"
    else
        echo "[entrypoint] $SRC 不是有效的 base64 tar.gz，已忽略；池从空开始，可在面板添加账号"
    fi
fi

# ---------------------------------------------------------------------------
# 进程 1：网关（只监听内网，不对外暴露）
# ---------------------------------------------------------------------------
export WB2A_AUTH_DIR="$AUTH_DIR"
export WB2A_STATE_FILE="$BASE/state.json"
export WB2A_NO_BROWSER=1
export WB2A_LISTEN="127.0.0.1:${WB2A_INTERNAL_PORT:-7863}"
# MCP 走内网回源，不必绕出公网再进来
export WB2A_BASE_URL="http://${WB2A_LISTEN}/v1"

# config.json 不存在时程序会自动生成推荐配置；WB2A_API_KEY 会覆盖其中的 api_key。
/app/wb2api -config "$BASE/config.json" &
GW_PID=$!
echo "[entrypoint] gateway pid=$GW_PID listen=$WB2A_LISTEN"

# ---------------------------------------------------------------------------
# 进程 2：MCP 服务（给超级小爱，内网）
# ---------------------------------------------------------------------------
export MCP_PORT="${MCP_PORT:-8001}"
python3 -u /app/server.py &
MCP_PID=$!
echo "[entrypoint] mcp pid=$MCP_PID listen=127.0.0.1:$MCP_PORT path=/mcp"

# ---------------------------------------------------------------------------
# 进程 3：反向代理（挂公网端口，按路径分流）
# ---------------------------------------------------------------------------
export WB2A_INTERNAL_URL="http://${WB2A_LISTEN}"
export MCP_INTERNAL_URL="http://127.0.0.1:${MCP_PORT}"
export PORT="${PORT:-10000}"
python3 -u /app/proxy.py &
PROXY_PID=$!
echo "[entrypoint] proxy pid=$PROXY_PID listen=0.0.0.0:$PORT"

cleanup() {
    trap - TERM INT EXIT
    echo "[entrypoint] 收到退出信号，停止子进程" >&2
    kill "$GW_PID" "$MCP_PID" "$PROXY_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup TERM INT EXIT

# 任一子进程退出即整体退出（Render 会重启整个容器），
# 避免出现「代理活着但网关死了」的假可用状态。
while kill -0 "$GW_PID" 2>/dev/null \
   && kill -0 "$MCP_PID" 2>/dev/null \
   && kill -0 "$PROXY_PID" 2>/dev/null; do
    sleep 2
done

echo "[entrypoint] 有子进程退出（gateway/mcp/proxy），整体退出以触发重启" >&2
kill "$GW_PID" "$MCP_PID" "$PROXY_PID" 2>/dev/null || true
exit 1

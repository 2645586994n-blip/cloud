#!/bin/sh
set -eu

# Render Free 实例文件系统是临时盘，每次休眠/重启/重部署都会清空。
# 因此把账号凭证与状态文件全部放到可写的临时目录，凭证由环境变量注入还原。
BASE=/tmp/wb2api
AUTH_DIR="$BASE/auths"
mkdir -p "$AUTH_DIR" "$BASE/data"

if [ -n "${WB2A_AUTHS_B64:-}" ]; then
    # 先校验是「有效 base64 + 有效 tar.gz」再解包。
    # 否则填了占位值（如 empty / 待填）时 base64 -d 会失败，set -e 直接让容器退出。
    if printf '%s' "$WB2A_AUTHS_B64" | base64 -d 2>/dev/null | tar -tzf - >/dev/null 2>&1; then
        printf '%s' "$WB2A_AUTHS_B64" | base64 -d | tar -xzf - -C "$AUTH_DIR"
        echo "[entrypoint] restored auths from WB2A_AUTHS_B64"
    else
        echo "[entrypoint] WB2A_AUTHS_B64 不是有效的 base64 tar 包，已忽略；池从空开始，可在面板添加账号"
    fi
else
    echo "[entrypoint] WB2A_AUTHS_B64 empty; start with empty account pool (add via panel)"
fi

export WB2A_AUTH_DIR="$AUTH_DIR"
export WB2A_STATE_FILE="$BASE/state.json"
export WB2A_NO_BROWSER=1
# Render 为 Docker 服务注入 PORT，必须监听 0.0.0.0 上的该端口。
export WB2A_LISTEN="0.0.0.0:${PORT:-10000}"

# config.json 不存在时程序会自动生成推荐配置；WB2A_API_KEY 会覆盖其中的 api_key。
exec /app/wb2api -config "$BASE/config.json"

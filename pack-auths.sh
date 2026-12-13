#!/bin/sh
set -eu

# 用法: ./pack-auths.sh [auths目录]  默认 ./auths
# 把本地 OAuth 登录得到的 workbuddy*.json 打包成一行 base64，
# 粘贴到 Render 的 WB2A_AUTHS_B64 环境变量即可在无持久盘的免费实例上还原账号池。
DIR="${1:-./auths}"
if [ ! -d "$DIR" ]; then
    echo "找不到目录: $DIR" >&2
    exit 1
fi

cd "$DIR"
set -- workbuddy*.json
if [ ! -f "$1" ]; then
    echo "目录里没有 workbuddy*.json，请先在面板或 login.sh 完成 OAuth 登录" >&2
    exit 1
fi

echo "[pack-auths] 打包 $# 个凭证文件:" >&2
for f in "$@"; do echo "  - $f" >&2; done
tar -czf - "$@" | base64 -w0
echo "" >&2
echo "[pack-auths] 上面那行 base64 就是 WB2A_AUTHS_B64 的值" >&2

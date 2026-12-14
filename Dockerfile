FROM ghcr.io/misakano7545/workbuddy2api-panel:latest AS upstream

# 上游镜像 = alpine + CGO_ENABLED=0 的纯静态 Go 二进制，
# 整包搬到 Debian 上跑没有 libc 问题（静态链接，不依赖 glibc/musl）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ca-certificates：Go 二进制访问 workbuddy 上游 HTTPS 必需
# tzdata：TZ=Asia/Shanghai 生效
# passwd：提供 useradd
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata passwd \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -u 10001 -m -s /bin/bash app

WORKDIR /app

COPY --from=upstream /app/wb2api /app/wb2api
RUN chmod 755 /app/wb2api

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY server.py proxy.py entrypoint.sh /app/
RUN chmod 755 /app/entrypoint.sh

USER app

# PORT 由 Render 注入；另两个是容器内网端口，不对外暴露
ENV PORT=10000 \
    MCP_PORT=8001 \
    WB2A_INTERNAL_PORT=7863

EXPOSE 10000

ENTRYPOINT ["/bin/bash", "/app/entrypoint.sh"]

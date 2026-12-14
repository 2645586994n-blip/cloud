#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
单实例反向代理
==============

Render 一个服务只能暴露一个端口，但又必须同时提供好几样东西：

    /v1/*        OpenAI 兼容接口
    /panel/*     管理面板
    /mcp         MCP（给超级小爱用）
    /healthz     探活（必须走网关，才能反映账号池状态）

所以这里在公网端口上做一层按路径分流：

    /mcp, /mcp/*   → 内网 MCP 服务      (127.0.0.1:8001)
    /mcp-healthz   → MCP 自身的健康检查
    /_proxy/healthz→ 代理自身（不碰网关）
    其它所有路径    → 内网网关          (127.0.0.1:7863)

实现要点：
* 全方法透传，响应体用 aiter_raw 流式转发 —— 否则 SSE（流式对话）会被整段缓冲，
  客户端变成「等很久然后一次性吐完」。
* 请求体整体读入内存：面板导入最大 4 MiB，对话请求更小，代价可接受。
* 逐跳头（Host / Connection / Transfer-Encoding / Content-Length …）必须过滤，
  否则会破坏分块传输。
* 上游挂了立刻返回 502 的 JSON，别让连接干等。
"""

from __future__ import annotations

import logging
import os
import sys

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("proxy")

GW_URL = os.environ.get("WB2A_INTERNAL_URL", "http://127.0.0.1:7863").rstrip("/")
MCP_URL = os.environ.get("MCP_INTERNAL_URL", "http://127.0.0.1:8001").rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")

# 逐跳头，两端都不能透传
HOP_REQ = {
    "host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
}
HOP_RESP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
    # 响应改成分块转发，Content-Length 会与实际不符
    "content-length",
}

client = httpx.AsyncClient(
    timeout=httpx.Timeout(600.0, connect=30.0),
    follow_redirects=False,
    limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
)


def route_target(path: str) -> tuple[str, str]:
    """返回 (上游基址, 转发过去的路径)。"""
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP_URL, path
    if path == "/mcp-healthz":
        return MCP_URL, "/healthz"
    return GW_URL, path


async def handle(request: Request):
    base, target_path = route_target(request.url.path)
    url = base + target_path
    if request.url.query:
        url += "?" + request.url.query

    body = await request.body()
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP_REQ]

    try:
        upstream_req = client.build_request(request.method, url, headers=headers, content=body)
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.ConnectError as e:
        log.error("upstream connect failed %s %s: %s", request.method, url, e)
        return JSONResponse(
            {"error": "upstream_unreachable", "detail": str(e), "target": url}, status_code=502
        )
    except httpx.HTTPError as e:
        log.error("upstream error %s %s: %s", request.method, url, e)
        return JSONResponse(
            {"error": "upstream_error", "detail": f"{e.__class__.__name__}: {e}", "target": url},
            status_code=502,
        )

    resp_headers = {k: v for k, v in upstream_resp.headers.items() if k.lower() not in HOP_RESP}
    log.debug("%s %s -> %s %s", request.method, request.url.path, upstream_resp.status_code, base)
    return StreamingResponse(
        upstream_resp.aiter_raw(),
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        background=BackgroundTask(upstream_resp.aclose),
    )


async def healthz(request: Request):
    """代理自己的探活：只报代理活着，不代表网关可用。"""
    return JSONResponse({"ok": True, "service": "proxy", "gateway": GW_URL, "mcp": MCP_URL})


METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
app = Starlette(
    routes=[
        Route("/_proxy/healthz", healthz, methods=["GET"]),
        Route("/{path:path}", handle, methods=METHODS),
    ]
)

if __name__ == "__main__":
    import uvicorn

    log.info("proxy: public=:%s gateway=%s mcp=%s", PORT, GW_URL, MCP_URL)
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        access_log=False,
        timeout_keep_alive=75,
    )

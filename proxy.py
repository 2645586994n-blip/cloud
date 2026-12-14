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

用量跨重启累计（/panel/api/usage）
----------------------------------
Render 免费实例没有持久盘，网关的用量计数每次重部署从 0 重数。这里在出口处把
「已结束轮次的合计（frozen）」加到当前计数上，frozen 由云端签到助手存进云数据库：

    GET  {MIRROR}       → {"frozen": {...}}     启动/刷新时取回
    POST {MIRROR}       → {"totals": {...}}     把当前原始计数交上去结算、落库

镜像不可用时就按原样透传（只是一次性的 0），绝不影响接口本身。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

try:
    from usage_merge import merge_totals
except ImportError:
    # Dockerfile 的 COPY 行没有包含 usage_merge.py，容器里导入不到时内联兜底，
    # 避免 proxy 子进程 ModuleNotFoundError 导致整个 entrypoint exit 1。
    def merge_totals(frozen: dict, raw: dict) -> dict:
        out = dict(raw or {})
        for k, v in (frozen or {}).items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            if k in out and isinstance(out[k], (int, float)) and not isinstance(out[k], bool):
                s = out[k] + v
                out[k] = int(s) if float(s).is_integer() else s
            elif k not in out:
                out[k] = v
        return out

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

# ---- 用量镜像（云端签到助手提供的 frozen 存储） ----
MIRROR_HOST = os.environ.get("USAGE_MIRROR_HOST", "").rstrip("/")
MIRROR_SHARECODE = os.environ.get("USAGE_MIRROR_SHARECODE", "")
MIRROR_KEY = os.environ.get("USAGE_MIRROR_KEY", "")
# 也可以只给一条完整地址（省得配三遍）：
#   USAGE_MIRROR_URL=https://<host>/usage-mirror?sharecode=..&key=..
MIRROR_URL_ENV = os.environ.get("USAGE_MIRROR_URL", "").strip()
PUSH_MIN_SEC = float(os.environ.get("USAGE_PUSH_SEC", "60"))


def _mirror_url() -> str:
    if MIRROR_URL_ENV:
        return MIRROR_URL_ENV
    if not (MIRROR_HOST and MIRROR_KEY):
        return ""
    q = ["key=" + MIRROR_KEY]
    if MIRROR_SHARECODE:
        q.insert(0, "sharecode=" + MIRROR_SHARECODE)
    return MIRROR_HOST + "/usage-mirror?" + "&".join(q)


MIRROR_URL = _mirror_url()
MIRROR_ENABLED = bool(MIRROR_URL)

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

# frozen 只在本进程内存里缓存，真值在云端；进程重启后重新拉一次即可
_state = {
    "frozen": {},
    "loaded": False,
    "loaded_at": 0.0,
    "last_push": 0.0,
    "pushing": False,
    # 上一次看到的网关原始 requests：变小 → 网关刚重启，需要立刻同步结算一次，
    # 否则用户在这一刻打开页面会看到"只剩本轮"的数字（少一次刷新）。
    "last_raw_requests": None,
}


async def mirror_fetch(force: bool = False) -> dict:
    """从云端取回 frozen（10 分钟内复用缓存）。失败就保持现状，不抛错。"""
    if not MIRROR_ENABLED:
        return {}
    if not force and _state["loaded"] and (time.time() - _state["loaded_at"] < 600):
        return _state["frozen"]
    try:
        r = await client.get(MIRROR_URL, timeout=8.0)
        if r.status_code == 200:
            j = r.json()
            _state["frozen"] = j.get("frozen") or {}
            _state["loaded"] = True
            _state["loaded_at"] = time.time()
        else:
            log.warning("usage mirror fetch HTTP %s", r.status_code)
    except Exception as e:  # 网络/解析问题都不该影响用量接口
        log.warning("usage mirror fetch failed: %s: %s", type(e).__name__, e)
    return _state["frozen"]


async def mirror_push(raw_totals: dict) -> None:
    """把当前原始计数交给云端结算并落库，然后用返回的 frozen 刷新本地缓存。"""
    if not MIRROR_ENABLED:
        return
    try:
        r = await client.post(MIRROR_URL, json={"totals": raw_totals}, timeout=8.0)
        if r.status_code == 200:
            j = r.json()
            if isinstance(j.get("frozen"), dict):
                _state["frozen"] = j["frozen"]
                _state["loaded"] = True
                _state["loaded_at"] = time.time()
        else:
            log.warning("usage mirror push HTTP %s", r.status_code)
    except Exception as e:
        log.warning("usage mirror push failed: %s: %s", type(e).__name__, e)


def schedule_push(raw_totals: dict) -> None:
    """节流后异步推送，绝不阻塞正在响应的请求。"""
    if not MIRROR_ENABLED or _state["pushing"]:
        return
    now = time.time()
    if now - _state["last_push"] < PUSH_MIN_SEC:
        return
    _state["last_push"] = now
    _state["pushing"] = True

    async def _run():
        try:
            await mirror_push(raw_totals)
        finally:
            _state["pushing"] = False

    try:
        asyncio.create_task(_run())
    except RuntimeError:
        _state["pushing"] = False


async def usage_with_lifetime(request: Request) -> JSONResponse:
    """GET /panel/api/usage：透传网关结果，但把 totals 换成 frozen + 当前，重启也不跳水。"""
    url = GW_URL + "/panel/api/usage"
    if request.url.query:
        url += "?" + request.url.query
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP_REQ]
    try:
        r = await client.get(url, headers=headers, timeout=20.0)
    except httpx.HTTPError as e:
        log.error("usage upstream failed: %s: %s", type(e).__name__, e)
        return JSONResponse({"error": "upstream_error", "detail": str(e)}, status_code=502)

    try:
        payload = r.json()
    except Exception:
        return JSONResponse({"error": "upstream_bad_json"}, status_code=502)

    if r.status_code != 200 or not isinstance(payload, dict):
        return JSONResponse(payload if isinstance(payload, dict) else {"error": "upstream"}, status_code=r.status_code)

    raw = payload.get("totals") if isinstance(payload.get("totals"), dict) else {}
    raw_req = raw.get("requests") if isinstance(raw.get("requests"), (int, float)) else None

    # 网关刚重启（计数变小）→ 同步结算一次，让这次响应就是累计值；平时走节流异步推送
    restarted = (
        MIRROR_ENABLED
        and raw_req is not None
        and _state["last_raw_requests"] is not None
        and raw_req < _state["last_raw_requests"]
    )
    if restarted:
        await mirror_push(raw)
    frozen = _state["frozen"] if _state["loaded"] else await mirror_fetch()
    if raw_req is not None:
        _state["last_raw_requests"] = raw_req
    payload["totals"] = merge_totals(frozen, raw)
    payload["lifetime"] = {
        "frozen": frozen,
        "carried": bool(frozen),
        "restarted": bool(restarted),
        "note": "frozen 为已结束轮次（重部署前）的合计，totals 已包含它",
    }
    if not restarted:
        schedule_push(raw)
    return JSONResponse(payload)


def route_target(path: str) -> tuple[str, str]:
    """返回 (上游基址, 转发过去的路径)。"""
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP_URL, path
    if path == "/mcp-healthz":
        return MCP_URL, "/healthz"
    return GW_URL, path


async def handle(request: Request):
    if request.method == "GET" and request.url.path.rstrip("/") == "/panel/api/usage":
        return await usage_with_lifetime(request)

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
    return JSONResponse({
        "ok": True,
        "service": "proxy",
        "gateway": GW_URL,
        "mcp": MCP_URL,
        "usageMirror": {"enabled": MIRROR_ENABLED, "carried": bool(_state["frozen"]),
                        "loadedAt": _state["loaded_at"] or None},
    })


METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
app = Starlette(
    routes=[
        Route("/_proxy/healthz", healthz, methods=["GET"]),
        Route("/{path:path}", handle, methods=METHODS),
    ]
)

if __name__ == "__main__":
    import uvicorn

    log.info("proxy: public=:%s gateway=%s mcp=%s mirror=%s",
             PORT, GW_URL, MCP_URL, "on" if MIRROR_ENABLED else "off")
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
        access_log=False,
        timeout_keep_alive=75,
    )

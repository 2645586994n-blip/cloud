#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workbuddy MCP 桥接服务
======================

把已有的 workbuddy2api 网关（OpenAI 兼容）包装成一个 MCP Server，
供「超级小爱」等 MCP 客户端调用。

设计要点
--------
* 传输：Streamable HTTP（超级小爱要求），端点在 `/mcp`
* 鉴权：Bearer Token，令牌由环境变量 MCP_BEARER_TOKEN 指定；
        留空则不加鉴权（内网/调试用）
* 探活：`/healthz` 恒 200 且不鉴权，给 Render 与外部保活打
* 无状态：stateless_http=True，客户端不必维持 session id，
        小爱这类"加完就不管"的场景更稳
* 工具失败不抛异常，一律返回人类可读的中文错误，避免客户端拿 500
"""

from __future__ import annotations

import json
import logging
import os
import sys

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("wb-mcp")

# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
# 合并部署时走内网回源（127.0.0.1:7863），省一次出网再入网
BASE_URL = os.environ.get("WB2A_BASE_URL", "http://127.0.0.1:7863/v1").rstrip("/")
API_KEY = os.environ.get("WB2A_API_KEY", "")
DEFAULT_MODEL = os.environ.get("WB2A_MODEL", "cn:deepseek-v4.1-flash")
# 给"长文总结"这类任务留一个更便宜的备选
CHEAP_MODEL = os.environ.get("WB2A_CHEAP_MODEL", "cn:glm-5.3-flash")
BEARER = os.environ.get("MCP_BEARER_TOKEN", "")
# 合并部署时公网端口由 proxy 占用，MCP 只监听内网端口 MCP_PORT
PORT = int(os.environ.get("MCP_PORT") or os.environ.get("PORT", "8001"))
UPSTREAM_TIMEOUT = float(os.environ.get("WB2A_TIMEOUT", "180"))

MODEL_ALIASES = {
    "fast": "cn:fast-model",
    "balanced": "cn:balanced-model",
    "deep": "cn:deep-model",
    "free": "cn:hy4flash-free",
    "deepseek": "cn:deepseek-v4.1-flash",
    "glm": "cn:glm-5.3-flash",
    "kimi": "cn:kimi-k3.1-pro",
}


def resolve_model(name: str | None) -> str:
    """把口语化的模型名（fast/deepseek/...）映射成上游 id。"""
    if not name:
        return DEFAULT_MODEL
    key = name.strip()
    if key in MODEL_ALIASES:
        return MODEL_ALIASES[key]
    if not key.startswith("cn:"):
        # 上游要求 cn: 前缀，用户少写时补上
        return "cn:" + key
    return key


async def chat(prompt: str, model: str, system: str = "", max_tokens: int = 8192) -> str:
    """调网关的 /v1/chat/completions，返回纯文本。所有异常都转成中文提示。

    注意：不同上游模型对 max_tokens 的态度不一样——
    deep/balanced/fast 这类「聚合档」会严格按 max_tokens 截断（finish_reason=length），
    而 deepseek-v4.1-flash 一类会忽略它。所以默认给足 8192，
    并且在 finish_reason=length 时明确告知被截断，绝不能把半截话当完整回答返回。
    """
    if not API_KEY:
        return "服务端未配置 WB2A_API_KEY，无法调用模型。请检查环境变量。"

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(UPSTREAM_TIMEOUT, connect=30.0)) as c:
            r = await c.post(f"{BASE_URL}/chat/completions", json=payload, headers=headers)
    except httpx.TimeoutException:
        return f"上游超时（超过 {int(UPSTREAM_TIMEOUT)} 秒未返回）。可能是实例正在冷启动，稍后重试一次通常就好。"
    except httpx.HTTPError as e:
        return f"连接上游失败：{e.__class__.__name__}: {e}"

    if r.status_code != 200:
        # 尽量把上游的错误信息原样带出去，方便定位（额度、模型名、鉴权）
        snippet = r.text[:400].replace("\n", " ")
        hint = {
            401: "网关鉴权失败（WB2A_API_KEY 不对）",
            404: "模型不存在，检查模型名是否带 cn: 前缀",
            429: "上游限流或账号额度耗尽",
            503: "网关没有可用账号（池子空了）",
        }.get(r.status_code, "上游返回异常")
        return f"{hint}。HTTP {r.status_code}：{snippet}"

    try:
        data = r.json()
        choice = data["choices"][0]
        msg = choice["message"]
    except (json.JSONDecodeError, KeyError, IndexError):
        return f"上游返回格式不认识：{r.text[:400]}"

    text = (msg.get("content") or "").strip()
    if not text and msg.get("reasoning_content"):
        text = (msg.get("reasoning_content") or "").strip()
    if not text:
        return "模型返回了空内容，重试一次或换个模型（把 model 参数填 deepseek 试试）。"

    finish = (choice.get("finish_reason") or "").lower()
    usage = data.get("usage") or {}
    log.info(
        "chat ok model=%s finish=%s tokens=%s credit=%s",
        model, finish, usage.get("completion_tokens"), usage.get("credit"),
    )
    if finish == "length":
        text += (
            "\n\n——（以上输出达到 max_tokens 上限被截断，不是完整回答。"
            "可以把 max_tokens 调大后重问，或让我分几次继续写。）"
        )
    return text


# --------------------------------------------------------------------------
# MCP 服务与工具
# --------------------------------------------------------------------------
try:
    mcp = FastMCP("workbuddy", stateless_http=True, json_response=True)
except TypeError:  # 老版本 SDK 不支持这两个参数
    mcp = FastMCP("workbuddy")


def clamp_tokens(v, default: int = 8192, lo: int = 256, hi: int = 32000) -> int:
    """把 max_tokens 收敛到安全区间；0/空/非法值一律用默认值。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    if n <= 0:
        return default
    return max(lo, min(hi, n))


@mcp.tool()
async def ask_workbuddy(question: str, model: str = "", max_tokens: int = 0) -> str:
    """把问题交给 WorkBuddy 的多模型池作答，适合需要长推理、较新知识或代码能力的难题。

    Args:
        question: 用户要问的完整问题，用自然语言描述，越具体越好。
        model: 可选。想指定模型时填 fast(快)、balanced(均衡)、deep(最强)、
               free(免费)、deepseek、glm、kimi；不填则用默认模型。
        max_tokens: 可选。回答长度上限，默认 8192，允许 256–32000。
                    需要长文/多部分回答时调大（如 16000），否则可能在半句被截断。
    """
    if not question or not question.strip():
        return "问题是空的，请把要问的内容说清楚。"
    return await chat(question.strip(), resolve_model(model), max_tokens=clamp_tokens(max_tokens))


@mcp.tool()
async def summarize(text: str, focus: str = "") -> str:
    """总结一段长文本，输出要点、结论和关键数字。

    Args:
        text: 需要总结的原文，可以很长。
        focus: 可选。只想关注某个方面时填这里，例如"只看财务数据"或"列出待办事项"。
    """
    if not text or not text.strip():
        return "没有收到需要总结的文本。"
    system = "你是一个摘要助手。用简洁的中文输出要点，保留关键数字、人名、时间和结论，不要复述原文，不要客套话。"
    prompt = text.strip()
    if focus and focus.strip():
        prompt = f"【只关注】{focus.strip()}\n\n【原文】\n{prompt}"
    return await chat(prompt, CHEAP_MODEL, system=system, max_tokens=4096)


@mcp.tool()
async def translate(text: str, target_language: str = "英文") -> str:
    """翻译文本，中英日韩等常见语言都支持，保留原有段落与术语。

    Args:
        text: 要翻译的原文。
        target_language: 目标语言，例如 英文、中文、日文、韩文。默认英文。
    """
    if not text or not text.strip():
        return "没有收到需要翻译的文本。"
    system = (
        f"你是专业翻译。把用户给的内容翻译成{target_language}，"
        "保持原意、语气和分段，专有名词保留原文并在必要时加括号注释，只输出译文。"
    )
    return await chat(text.strip(), CHEAP_MODEL, system=system, max_tokens=4096)


@mcp.tool()
async def list_models() -> str:
    """列出当前网关可用的模型及其计费倍率，供选择 ask_workbuddy 的 model 参数。"""
    if not API_KEY:
        return "服务端未配置 WB2A_API_KEY。"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=30.0)) as c:
            r = await c.get(
                f"{BASE_URL}/models", headers={"Authorization": f"Bearer {API_KEY}"}
            )
    except httpx.HTTPError as e:
        return f"获取模型列表失败：{e.__class__.__name__}: {e}"
    if r.status_code != 200:
        return f"获取模型列表失败，HTTP {r.status_code}：{r.text[:300]}"

    try:
        items = r.json().get("data", [])
    except json.JSONDecodeError:
        return f"返回格式不认识：{r.text[:300]}"

    lines = []
    for m in items:
        mid = m.get("id", "")
        credits = m.get("credits")
        name = m.get("name", "")
        if credits is None:  # 图像/视频类，不走 chat
            continue
        lines.append(f"{mid}（{name}，倍率 {credits}）")
    return "可用对话模型：\n" + "\n".join(lines) if lines else "没有可用的对话模型。"


# --------------------------------------------------------------------------
# HTTP 外壳：健康检查 + Bearer 鉴权
# --------------------------------------------------------------------------
app = mcp.streamable_http_app()


async def _healthz(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "service": "workbuddy-mcp",
            "mcp_path": "/mcp",
            "upstream": BASE_URL,
            "model": DEFAULT_MODEL,
            "auth_required": bool(BEARER),
        }
    )


# 健康检查必须在挂载路由最前面，且不受鉴权影响
app.router.routes.insert(0, Route("/healthz", _healthz))


class BearerGuard:
    """纯 ASGI 中间件：除 /healthz 外，校验 Authorization: Bearer <token>。"""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/healthz" or not BEARER:
            await self.inner(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        got = (headers.get(b"authorization") or b"").decode("latin-1")
        if got == f"Bearer {BEARER}" or got == BEARER:
            await self.inner(scope, receive, send)
            return

        log.warning("401 unauthorized path=%s", scope.get("path"))
        resp = JSONResponse(
            {"jsonrpc": "2.0", "error": {"code": -32001, "message": "unauthorized"}, "id": None},
            status_code=401,
        )
        await resp(scope, receive, send)


app = BearerGuard(app)


if __name__ == "__main__":
    import uvicorn

    log.info("starting: port=%s upstream=%s model=%s auth=%s",
             PORT, BASE_URL, DEFAULT_MODEL, "on" if BEARER else "off")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level=os.environ.get("LOG_LEVEL", "info").lower())

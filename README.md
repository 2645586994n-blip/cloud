# 三合一单实例部署（网关 + 面板 + MCP）

一个 Render 服务同时提供三样东西，**只占一份实例额度**：

```
公网 0.0.0.0:$PORT
├── /mcp, /mcp/*        → 内网 127.0.0.1:8001  MCP 服务（超级小爱调用）
├── /mcp-healthz        → 内网 127.0.0.1:8001  MCP 健康检查
├── /_proxy/healthz     → 代理自身（不碰网关）
└── 其它全部             → 内网 127.0.0.1:7863  wb2api 网关
        /v1/*     OpenAI 兼容接口
        /panel/*  管理面板
        /healthz  探活（反映账号池状态，保活用这个）
```

## 为什么这么拆

* Render 免费版一个服务只暴露一个端口，多个进程只能在内网各开一个端口。
* 合并的意义：免费额度是**每工作区 750 实例小时/月**（≈ 一个实例跑满 30 天）。
  网关保活后已吃满这个额度，再开第二个常驻服务必然超限、月底双双被停。合进同一个容器就没有第二份额度。
* 上游镜像的 Go 二进制是 `CGO_ENABLED=0` 静态链接，可以直接搬到 Debian 镜像里跑，
  所以 `Dockerfile` 用多阶段：`COPY --from=upstream` 取出二进制，再叠一层 Python。

## 进程结构

| 文件 | 角色 | 端口 |
|---|---|---|
| `entrypoint.sh` | 还原凭证、拉起三个进程、任一退出即整体退出 | — |
| `/app/wb2api` | 网关（来自上游镜像，静态二进制） | 内网 7863 |
| `server.py` | MCP 服务（Streamable HTTP，`/mcp`） | 内网 8001 |
| `proxy.py` | 按路径分流的反向代理 | 公网 `$PORT` |

代理的三个容易踩的点，代码里都处理了：

1. **流式必须流式转发** —— 用 `aiter_raw()`，否则 SSE 被整段缓冲，流式对话变成「等很久然后一次性吐完」。
2. **逐跳头必须过滤** —— `Host`/`Connection`/`Transfer-Encoding`/`Content-Length` 透传会破坏分块传输。
3. **压缩原样透传** —— 保留上游 `content-encoding`，别再解一遍。

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `WB2A_API_KEY` | 是 | 网关 API Key |
| `MCP_BEARER_TOKEN` | 建议 | 小爱里「Auth Token」填同一个值，`openssl rand -hex 24` 生成 |
| `WB2A_AUTHS_B64` | 建议 | 账号凭证的 base64 tar.gz（持久副本，重部署自动还原） |
| `TZ` | 否 | `Asia/Shanghai` |
| `PORT` | 自动 | Render 注入 |

可选微调：`MCP_PORT`（默认 8001）、`WB2A_INTERNAL_PORT`（默认 7863）、`WB2A_MODEL`、`WB2A_CHEAP_MODEL`。

## 部署与验证顺序

先补凭证、再推代码，每步都能单独验证：

1. Render → Environment → 填 `WB2A_AUTHS_B64` 与 `MCP_BEARER_TOKEN` → Save。
   等 Live 后 `curl.exe -s https://<域名>/healthz`，应 `"total":7`。
2. 推本仓库，Render 自动重建。
3. 日志应依次出现：
   ```
   [entrypoint] restored 7 auth file(s) from WB2A_AUTHS_B64
   [entrypoint] gateway pid=.. listen=127.0.0.1:7863
   [entrypoint] mcp pid=.. listen=127.0.0.1:8001 path=/mcp
   [entrypoint] proxy pid=.. listen=0.0.0.0:10000
   ```
4. 四条命令验完：
   ```powershell
   curl.exe -s https://<域名>/healthz
   curl.exe -s https://<域名>/v1/models -H "Authorization: Bearer <API_KEY>"
   curl.exe -s https://<域名>/mcp-healthz
   curl.exe -s -X POST https://<域名>/mcp -H "Authorization: Bearer <MCP_TOKEN>" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}'
   ```

## 超级小爱侧

系统设置 → 小米澎湃 AI → 超级小爱 → MCP 服务 → `+`

- 服务器 url：`https://<域名>/mcp`
- 名称：`WorkBuddy`
- Auth Token：`MCP_BEARER_TOKEN` 的值
- 回列表确认「已连接」，然后**切到专家模式**再说话（普通模式不走 MCP）
- 音箱不支持，仅手机/平板；需超级小爱 8.2.3.1619+

四个工具：`ask_workbuddy`（问模型，可指定 fast/balanced/deep/free/deepseek/glm/kimi）、
`summarize`（长文摘要）、`translate`（翻译）、`list_models`（列模型与倍率）。

## 回滚

万一合并版起不来：Render → 该服务 → **Deploys** → 上一个成功部署 → **Rollback**。
旧镜像与旧部署都还在，回滚是分钟级的事。

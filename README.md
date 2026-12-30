<div align="center">

# 模型远程使用个人中转

**把 NAT 后面那台有 GPU 的电脑，变成任何客户端都能直接调用的 OpenAI 兼容模型端点。**

零客户端 · 零入站端口 · SSE 零缓冲 · 零吞吐损耗

![license](https://img.shields.io/badge/license-MIT-blue.svg)
![platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-6E7781.svg)
![entry](https://img.shields.io/badge/entry-nginx%208080-009639.svg?logo=nginx&logoColor=white)
![tunnel](https://img.shields.io/badge/tunnel-SSH%20reverse%20%C2%B7%20loopback-1F6FEB.svg)
![stream](https://img.shields.io/badge/SSE-zero--buffer-FF6F00.svg)

</div>

> 家里的 GPU 机器在路由器后面，没有公网 IP；云服务器没有显卡。
> 本项目让算力机**主动**连上一台 1C1G 的小服务器，把本机模型变成一个带 token 鉴权的 `http://<server>:8080/v1` 端点，
> 笔记本、手机、Claude Code、CC Switch、Codex、OpenClaw……任何 OpenAI / Anthropic 兼容客户端**只填 URL + Key** 就能用。

---

## 目录

- [为什么是它](#为什么是它)
- [架构](#架构)
- [性能实测](#性能实测)
- [三步上线](#三步上线)
- [客户端怎么接](#客户端怎么接)
- [目录结构](#目录结构)
- [验证清单](#验证清单)
- [排错速查](#排错速查)
- [安全模型](#安全模型)
- [路线图](#路线图)
- [卸载](#卸载)

---

## 为什么是它

通用内网穿透（frp、rathole、Cloudflare Tunnel…）解决的是“把端口露出去”；模型网关（LiteLLM 等）解决的是“在服务器上聚合模型”。
本项目只做一件事——**本地 LLM 算力的零客户端出口**，并为流式推理把每一层都拧到低延迟：

| 能力 | 通用隧道 | 模型网关 | 本项目 |
|---|---|---|---|
| NAT 后的算力机无需公网 IP / 端口映射 | 是 | 否 | 是 |
| 客户端零安装（只填 URL + Key） | 通常要装客户端或备域名 | 是 | 是 |
| 为 SSE 流式优化（零缓冲、长连接、不损 tok/s） | 不专门 | 多一层转发 | 是，实测 |
| token 鉴权 + 限流 + 最小暴露面 | 视方案 | 是 | 是（只开放 `/v1/`） |
| 隧道 / 任务看门狗、断线自愈、心跳 | 视方案 | 否 | 是 |
| 是否多一层网关 | 否 | 是 | 否，直连模型端口 |

**定调**：不是“又一个 frp”，而是“给本地模型用的最后一公里出口”。

---

## 架构

```mermaid
flowchart LR
    C["携带端<br/>笔记本 · 手机 · agent"] -->|"HTTP :8080 · Bearer token"| N

    subgraph S["公网服务器（1C1G 起）"]
        direction LR
        N["nginx :8080<br/>token 鉴权 · 限流 · SSE 零缓冲"] --> T["127.0.0.1:18092<br/>sshd"]
        T --> P("常驻反向隧道")
    end

    P -.->|"SSH -R：算力机主动出站 · 只绑 loopback"| W

    subgraph W["算力机（NAT 后）"]
        direction LR
        R["127.0.0.1:1235<br/>模型路由 / 推理服务"] --> G["GPU 引擎"]
    end
```

一次请求的路径（4 跳）：

1. 客户端 → `<server>:8080/v1/...`，带 `Authorization: Bearer <token>`（或 `x-api-key`）
2. nginx 校验 token → 限流 → `proxy_buffering off` 直通 `127.0.0.1:18092`（upstream `keepalive` 复用）
3. SSH 反向隧道到达算力机 `127.0.0.1:<localPort>`（模型路由 / 推理服务）
4. 流式响应原路返回：**每个 SSE chunk 立即转发，不攒包、不落盘**

> 隧道端口只绑 `127.0.0.1`：公网不可见；公网只看到带鉴权的 8080。

---

## 性能实测

设计目标：**中转不产生 token 生成损耗，固定开销压到网络 RTT 的物理下限。**

### 做法

| 环节 | 调优 |
|---|---|
| nginx 入口 | `proxy_buffering off`（SSE 零缓冲）、`proxy_http_version 1.1` + `Connection ""` + upstream `keepalive 32`、`proxy_socket_keepalive on`、`tcp_nodelay on`、`gzip off`、`listen … reuseport backlog=4096`、`keepalive_timeout 180s` / `keepalive_requests 100000`、`client_body_buffer_size 4m`、`client_max_body_size 64m`、`proxy_read_timeout 3600s`、access_log `buffer=64k flush=5s` |
| 服务器内核 | `tcp_congestion_control=bbr`、`default_qdisc=fq`、`tcp_slow_start_after_idle=0`、`tcp_notsent_lowat=16384`（`/etc/sysctl.d/99-model-relay.conf`，安装脚本自动写入） |
| SSH 隧道 | `-N -T`、`ExitOnForwardFailure=yes`、`ServerAliveInterval=10 × CountMax=2`、`TCPKeepAlive=yes`、`IPQoS=lowdelay`、`Compression=no`（小流量低延迟优先）；任何异常都不退出，由每分钟看门狗任务兜底 |
| 算力机 | 隧道**直连模型路由 / 引擎的 OpenAI 端口**，不经过任何中间网关；本机其他 agent 走自己的网关，两条线互不影响 |

### 实测（2026-12-30）

环境：Qwen4-35B-A3B（`basalt-35b-abliterated`），客户端与算力机同一出口，经 2C2G 云服务器 + SSH 反向隧道；本机直连同一路由作对照。

| 指标 | 经中转 8080 | 本机直连 | 差值 |
|---|---|---|---|
| 短流式 TTFB（5 次中位） | **0.163 s** | ~0.05 s | +≈0.11 s |
| 700 tokens 生成速度 | 167.8–197.6 tok/s | 201.5–209.2 tok/s | 同刻对比，落在 GPU 波动区间（<6%） |
| ~6.2K tokens 冷前缀 TTFT | 0.221 s | 0.053 s | +0.17 s |
| 并发 2 条流式 | 0.48 s 全部完成 | — | 单槽排队，正常 |

> 固定延迟 ≈ `2 × RTT(客户端↔服务器) + 2 × 单程(服务器↔算力机) + prefill + 首 token`。
> 它与 token 生成无关，服务器离两端越近越低：实测本机到上海节点 RTT ≈ 37 ms，到济南节点 ≈ 9 ms，TTFB 差值随 RTT 线性变化。
> 服务器侧调优前后短流式 TTFB 中位均为 0.163 s —— 原链路已贴物理下限，调优消除的是长连接重建、突发慢启动、发送排队、日志写盘等抖动源。

### 复现

```bash
RELAY_TOKEN=<token> python bench/perf_bench.py \
  --relay http://<server>:8080/v1/chat/completions \
  --local http://127.0.0.1:1235/v1/chat/completions \
  --model basalt-35b-abliterated
```

---

## 三步上线

### 1. 服务器（公网 Linux，1C1G 起）

```bash
git clone https://github.com/<you>/personal-model-relay.git
cd personal-model-relay
sudo RELAY_TOKEN="$(openssl rand -hex 24)" bash scripts/install-server.sh
```

脚本会（幂等）：装 `nginx` / `python3` → 写内核网络调优（BBR + fq，失败不阻断）→ 渲染 nginx 配置（只开放带 token 的 `/v1/`，其余 404）→ `nginx -t` → reload。
结束时**只显示一次** token，请立刻存入密码管理器。历史面板默认关闭（`INSTALL_PANEL=1` 可装采样服务）。

### 2. 算力机（NAT 后，Windows 或 Linux）

**Windows（推荐：计划任务 + 看门狗）**

```powershell
powershell -ExecutionPolicy Bypass -File compute\windows\install-task.ps1 `
  -ServerHost relay.example.com -SshUser relay -KeyPath "$HOME\.ssh\relay_ed25519" -LocalPort 8091
```

- 任务触发器：**开机 + 登录 + 每 1 分钟看门狗**（`MultipleInstances=IgnoreNew`：实例活着不重复起，死了最迟 1 分钟拉起）
- `relay-tunnel.ps1`：断线 5 秒重连、`ServerAliveInterval=10 × CountMax=2`、任何异常都不退出，日志 `%USERPROFILE%\relay-tunnel.log`

**Linux**

```bash
sudo cp compute/linux/relay-tunnel.service /etc/systemd/system/
sudo systemctl edit relay-tunnel   # 填 Environment= 里的 SERVER_HOST / LOCAL_PORT
sudo systemctl enable --now relay-tunnel
```

两者都等价于：

```bash
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=10 -o ServerAliveCountMax=2 \
    -o TCPKeepAlive=yes -o Compression=no -i ~/.ssh/relay_ed25519 \
    -R 127.0.0.1:18092:127.0.0.1:8091 relay@relay.example.com
```

> 注意 `-R 127.0.0.1:...`：显式绑定 loopback，避免隧道端口被公网访问。

### 3. 客户端（什么都不装）

```bash
# 鉴权检查：401
curl -s -o /dev/null -w '%{http_code}\n' http://relay.example.com:8080/v1/models

# 模型列表
curl -s http://relay.example.com:8080/v1/models -H "Authorization: Bearer $RELAY_TOKEN"

# 流式对话
curl -N http://relay.example.com:8080/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"basalt-35b-abliterated","messages":[{"role":"user","content":"只回复两个字：通了"}],"stream":true}'
```

---

## 客户端怎么接

| 客户端类型 | Base URL | 认证 | 说明 |
|---|---|---|---|
| OpenAI 兼容（CC Switch / Codex / OpenClaw / 任意 SDK） | `http://<server>:8080/v1` | `Authorization: Bearer <token>` | 模型填 `/v1/models` 返回的 id |
| Anthropic 兼容（Claude Code 等） | `http://<server>:8080`（不带 `/v1`） | `x-api-key: <token>` 或 `Authorization: Bearer <token>` | 模型同样填 `/v1/models` 的 id |

`client/` 下有 curl / OpenClaw / Python 的配置样例。

> nginx 在转发给本地上游时会把 `Authorization` / `x-api-key` 覆写为上游自己的 key（模板里默认值 `sk-local-claude`，换上游时改模板），客户端的真实 token 不会到达算力机。

---

## 目录结构

```
server/nginx/llm-relay.conf.template   nginx 站点模板（token 鉴权、SSE 零缓冲、限流、性能参数）
server/hist/hist.py, panel.js, systemd/model-hist.service   历史峰值面板（可选，默认关闭）
compute/windows/*.ps1                  反向隧道 + 计划任务（看门狗、断线重连）
compute/linux/relay-tunnel.service     systemd 版本
client/*                               客户端样例（curl / OpenClaw / Python）
bench/perf_bench.py                    端到端性能基准（TTFB / tok/s / 长前缀 / 并发）
scripts/install-server.sh              一键安装（幂等；写 sysctl 调优、渲染 nginx、reload）
scripts/uninstall-server.sh            一键卸载（默认保留历史数据）
scripts/rotate-token.sh                轮换 token
docs/architecture.md                   设计说明与边界
docs/troubleshooting.md                502 / 401 / 断线 / 卡顿排查
AGENT-HANDOFF.md                       给「另一个人的 agent」的交接说明书
```

---

## 验证清单

| 检查 | 命令 | 期望 |
|---|---|---|
| 隧道在听 | `ss -tlnp \| grep 18092` | `127.0.0.1:18092` 有 sshd |
| 鉴权生效 | `curl -i .../v1/models` | 无 token 401 |
| 最小暴露面 | `curl -s -o /dev/null -w '%{http_code}' http://<server>:8080/` | 404（只开放 `/v1/`） |
| 限流生效 | 短时间高频请求 | 429 |
| 端到端 | `curl .../v1/chat/completions` | 200 且有内容 |
| 断线自愈 | 算力机断网 10 秒后恢复 | 约 25 秒内自动重连（10×2 心跳 + 5 秒重试） |

---

## 排错速查

| 现象 | 原因 | 处理 |
|---|---|---|
| 401 | token 错或没带 | 请求头 `Authorization: Bearer <token>` 或 `x-api-key: <token>` |
| 访问 `/`、`/props` 返回 404 | 正常：只开放 `/v1/` | 无需处理 |
| 429 | 每 IP 超过 20 r/s（burst 40） | 检查客户端是否在重试风暴 |
| 502 | 隧道断开：`ss -tlnp \| grep 18092` 无监听 | 算力机看 `relay-tunnel.log` / 计划任务 `ModelRelayTunnel`；服务器看 `sshd` |
| 502 但 18092 在听 | 算力机的模型路由 / 引擎没起 | 在算力机上 `curl 127.0.0.1:<localPort>/v1/models` |
| 400 模型不存在 | 模型名不是上游真实的 id | `GET /v1/models` 查 |
| 慢 | 首 token 慢是本地 prefill；长输出看 tok/s | 降上下文；按[性能实测](#性能实测)复现定位 |

日志位置：服务器 `/var/log/nginx/access.log`、`/var/log/nginx/error.log`；算力机 `%USERPROFILE%\relay-tunnel.log`（Windows）或 `journalctl -u relay-tunnel`（Linux）。

---

## 安全模型

- **token 是唯一入口凭据**：48 位随机十六进制；只存服务器 `/etc/nginx/.relay-token.conf`（600）与客户端密钥库；不进 Git、不进日志。
- **最小暴露面**：公网只开放带 token 的 `/v1/`，其余路径一律 404；响应头隐藏 nginx 版本；每 IP 频率限制（20 r/s、burst 40，超限 429）。
- **隧道端口不对外**：`-R 127.0.0.1:...` + 服务器 `GatewayPorts no`（默认）；SSH 用户仅用于端口转发（`restrict,port-forwarding`）。
- **上游 key 不下发**：nginx 在服务端把认证头覆写为上游 key，真实 token 不落到算力机。
- **公网明文是默认值，不是推荐值**：生产请前置 TLS（Caddy 自动证书 / 反代 443 / Cloudflare Tunnel / WireGuard）。加密与 HTTP/2 是下一阶段（见路线图）。
- **审计**：nginx access log 记录 IP / UA / 状态码 / 字节数。

---

## 路线图

- [x] SSH 反向隧道 + 计划任务看门狗（每分钟自愈）
- [x] token 鉴权 / 限流 / 最小暴露面（只开放 `/v1/`）
- [x] SSE 零缓冲，实测中转不损吞吐
- [x] 可复现端到端基准（`bench/perf_bench.py`）
- [ ] TLS + HTTP/2 入口（Caddy 自动证书；明文关闭）
- [ ] 多模型路由 / 别名映射（算力机侧模型槽与切换）
- [ ] 按 key 的用量 / TTFT / tok/s 指标与报表
- [ ] Docker Compose 一键部署

---

## 卸载

```bash
sudo bash scripts/uninstall-server.sh            # 保留历史数据
sudo bash scripts/uninstall-server.sh --purge    # 连历史数据一起删
```

算力机侧：`schtasks /Delete /TN "ModelRelayTunnel" /F` 或 `systemctl disable --now relay-tunnel`。

---

## License

MIT。见 [LICENSE](LICENSE)。

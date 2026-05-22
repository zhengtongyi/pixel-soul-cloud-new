# 部署说明

Pixel Soul Cloud 的部署对象是 WebSocket gateway。无 Docker 本地 stack 是主路径；默认路径使用 Qwen3-ASR server、GPT-SoVITS API 和 gateway。Docker Compose 保留为可选 gateway-only 路径。

## 部署拓扑

```text
ESP32-S3 Device
  -> WebSocket :8765
  -> Pixel Soul Cloud gateway
      -> ASR provider
      -> Agent provider
      -> TTS provider
```

gateway 负责设备协议和 AI 编排；provider server 仍是独立进程。默认本地 stack 是 Qwen3-ASR + GPT-SoVITS + gateway，三者通过 HTTP / WebSocket 连接。

## 本地无 Docker 部署

从仓库根目录运行一键入口：

```bash
./scripts/run_local_stack.sh
```

也可以手动分步：

```bash
./scripts/bootstrap_local_stack.sh
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
```

停止：

```bash
./scripts/stop_local_stack.sh
```

`bootstrap_local_stack.sh` 会准备 gateway `.venv`、Qwen3-ASR venv，下载或复用 ModelScope ASR 模型，并生成 `deploy/local/config/` 下的本地 provider config。Agent 默认使用 `mock`，用于无外部 Agent server 的本地 smoke；需要 Hermes / OpenAI-compatible Agent 时，可设置 `PIXEL_SOUL_LOCAL_AGENT_PROVIDER=openai_chat` 后重新执行 bootstrap。

`start_local_stack.sh` 会按 ASR -> TTS -> gateway 顺序启动服务。ASR / TTS wrapper 在启动期加载模型，`/health` 返回 `ok=true` 表示模型已加载。`smoke_local_stack.sh` 会验证 ASR、TTS 和 gateway WebSocket 主路径。

TTS 默认指向已经启动的 GPT-SoVITS API，地址由 `PIXEL_SOUL_TTS_PORT` 控制，默认 `9880`。可使用 `cloud_new/scripts/start_gpt_sovits_api.sh` 启动当前开发环境中的 GPT-SoVITS `api_v2.py`。

本地 stack 默认端口：

| 服务 | 默认地址 |
|---|---|
| Qwen3-ASR | `http://127.0.0.1:8001` |
| GPT-SoVITS | `http://127.0.0.1:9880` |
| gateway | `ws://0.0.0.0:8765` |

更多目录、环境变量和 smoke 细节见 [本地一键 Stack](local-stack.md)。

Windows + WSL 场景可参考 [cloud_new/scripts/](../cloud_new/scripts/) 中的启动和 TCP relay 脚本。

## Docker Compose（可选）

Docker Compose 是可选路径，适合只把 gateway 放进容器、provider 继续跑在宿主机或远端的场景。

```bash
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f pixel-soul-cloud
```

Compose 服务：

- 服务名：`pixel-soul-cloud`
- 默认容器名：`pixel-soul-cloud-new`
- 默认端口映射：`${CLOUD_NEW_PORT:-8765}:8765`
- 启动命令：`python -m cloud_new.app.server`

## Docker 与 provider 网络

默认 Docker 配置位于 [deploy/docker/config/](../deploy/docker/config/)，用于让容器内 gateway 通过 `host.docker.internal` 访问宿主机 provider。

常见默认意图：

| Provider | 默认外部服务 |
|---|---|
| ASR | 宿主机 Qwen3-ASR server |
| Agent | 宿主机 Hermes / OpenAI-compatible gateway |
| TTS | 宿主机 GPT-SoVITS 或其他 TTS server |

如果 provider 运行在其他机器或容器网络中，需要修改对应 config 的 endpoint。

## 部署检查清单

- gateway 端口已开放，设备能访问。
- `CLOUD_NEW_HOST` / `CLOUD_NEW_PORT` 符合部署网络。
- ASR / Agent / TTS config 指向真实可访问 endpoint。
- `API_SERVER_KEY` 或其他密钥只存在于运行环境，不在仓库中。
- provider 进程已启动并通过 `scripts/smoke_local_stack.sh` 或对应 real smoke 验证。
- 设备声明的音频格式与 gateway 支持范围一致。

## 常见排障

### 设备连不上 gateway

- 检查 gateway 是否监听正确 host/port。
- 如果使用 Docker Compose，检查 Docker 端口映射。
- 检查 Windows / WSL / LAN 防火墙。
- 检查设备连接的是宿主机可达 IP，而不是容器内部地址。

### 连接后立即断开

- 第一帧必须是 JSON `connect`。
- `device_id` 必须形如 `device_aabbccddeeff`。
- `input_audio_config` 和 `output_audio_config` 必须完整且在支持范围内。

### `hello` 后没有 AI 回复

- `hello` 只创建 active session；如果 `cold_start_warmup=false`，不一定有问候音频。
- 检查是否收到 `hello_ack`。
- 检查 TTS provider 是否可用。

### 上行音频后没有回复文本或下行 PCM

- 流式主路径下，确认已发送 `audio_stream_start`，且后续 binary frame 符合 `connect.input_audio_config`。
- 如果走旧 one-shot 回滚路径，`audio` JSON 后必须紧跟 binary frame。
- `audio_format`、`sample_rate`、`channels`、`bits_per_sample` 必须匹配 `connect.input_audio_config`。
- 检查 ASR / Agent / TTS provider 是否可访问。
- 检查是否收到 `error` 或 `voice_pipeline_busy`。

### provider 连接失败

- 检查 provider config endpoint。
- Docker 中访问宿主机服务时优先确认 `host.docker.internal` 是否可用。
- 检查 provider 自身日志。
- 先运行 `scripts/smoke_local_stack.sh` 或对应 real smoke，再运行完整 session smoke。

## 安全边界

- 不把真实 API key、cookie、token、签名 URL 写入镜像、文档或 git。
- 不把 provider 私有模型路径和测试 record 放进公开文档。
- 不向设备下发第三方 API key 或 Cloud 内部 `agent_session_key`。

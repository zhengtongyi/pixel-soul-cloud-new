# 配置说明

Pixel Soul Cloud 的配置分为 gateway 服务配置、provider 配置和测试/smoke 配置。

默认本地 stack 是 Qwen3-ASR + CosyVoice + gateway，主路径是无 Docker 本地运行。Docker Compose 只作为可选 gateway 容器路径。

本地 stack 的目录、端口和 provider 安装变量见 [本地一键 Stack](local-stack.md)。

## Gateway 服务配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `CLOUD_NEW_HOST` | `0.0.0.0` | WebSocket server 监听地址。 |
| `CLOUD_NEW_PORT` | `8765` | WebSocket server 监听端口。 |
| `CLOUD_NEW_IDLE_TIMEOUT_S` | `60` | 空闲超时时间；`0`、`none`、`off`、`false` 表示关闭。 |

这些变量可写入 `.env`，也可在 shell 中直接设置。

## Provider 配置加载顺序

ASR / Agent / TTS 都遵循相同加载逻辑：

```text
显式传入 path
  -> 环境变量指定 path
  -> 同目录 *.config.json
  -> 同目录 *.config.example.json
```

| 类型 | 环境变量 | 本地配置文件 | 示例配置文件 |
|---|---|---|---|
| ASR | `PIXEL_SOUL_ASR_CONFIG` | `cloud_new/clients/asr_client/asr_client.config.json` | `cloud_new/clients/asr_client/asr_client.config.example.json` |
| Agent | `PIXEL_SOUL_AGENT_CONFIG` | `cloud_new/clients/agent_client/agent_client.config.json` | `cloud_new/clients/agent_client/agent_client.config.example.json` |
| TTS | `PIXEL_SOUL_TTS_CONFIG` | `cloud_new/clients/tts_client/tts_client.config.json` | `cloud_new/clients/tts_client/tts_client.config.example.json` |

建议真实部署时复制 example 为本地 config：

```bash
cp cloud_new/clients/asr_client/asr_client.config.example.json cloud_new/clients/asr_client/asr_client.config.json
cp cloud_new/clients/agent_client/agent_client.config.example.json cloud_new/clients/agent_client/agent_client.config.json
cp cloud_new/clients/tts_client/tts_client.config.example.json cloud_new/clients/tts_client/tts_client.config.json
```

再通过环境变量显式指向：

```bash
export PIXEL_SOUL_ASR_CONFIG=cloud_new/clients/asr_client/asr_client.config.json
export PIXEL_SOUL_AGENT_CONFIG=cloud_new/clients/agent_client/agent_client.config.json
export PIXEL_SOUL_TTS_CONFIG=cloud_new/clients/tts_client/tts_client.config.json
```

## Agent API key

Agent provider 可通过配置中的 `api_key_env` 指定读取哪个环境变量。当前 `.env.example` 提供：

```text
API_SERVER_KEY=replace_with_real_key
```

真实 key 只能放在本地 `.env`、部署系统密钥或运行环境变量中，不能提交到仓库。

## Docker 默认配置（可选）

Docker Compose 使用 [deploy/docker/config/](../deploy/docker/config/) 中的默认 provider 配置。默认意图是让容器内 gateway 通过 `host.docker.internal` 访问宿主机上的 provider 服务。

Docker 默认配置不代表 provider server 会被自动启动。

## 本地 stack 生成配置

`scripts/bootstrap_local_stack.sh` 会生成以下本地配置文件：

```text
deploy/local/config/asr_client.config.json
deploy/local/config/agent_client.config.json
deploy/local/config/tts_client.config.json
```

这些文件由本地环境生成，默认不提交。ASR / TTS 指向本机 Qwen3-ASR 和 CosyVoice provider；Agent 默认使用 `mock`，需要真实 Hermes / OpenAI-compatible Agent 时可设置：

```bash
export PIXEL_SOUL_LOCAL_AGENT_PROVIDER=openai_chat
export HERMES_PORT=8645
export AGENT_MODEL=deepseek-v4-flash
```

然后重新执行 `./scripts/bootstrap_local_stack.sh` 生成配置。

本地 stack 常用安装变量：

| 环境变量 | 说明 |
|---|---|
| `PIXEL_SOUL_AI_HOME` | provider runtime 根目录。 |
| `ASR_HOME` | ASR server runtime 目录。 |
| `TTS_HOME` | TTS server runtime 目录。 |
| `PIXEL_SOUL_ASR_PORT` | Qwen3-ASR wrapper 端口。 |
| `PIXEL_SOUL_ASR_STREAMING` | 设置为 `1` 时，本地 stack 启动 streaming ASR wrapper，并让 gateway 的设备 streaming 协议接入该 wrapper。 |
| `PIXEL_SOUL_ASR_WRAPPER_MODULE` | 显式覆盖 ASR uvicorn app module。 |
| `PIXEL_SOUL_TTS_PORT` | CosyVoice wrapper 端口。 |
| `PIXEL_SOUL_GATEWAY_PORT` | gateway WebSocket 端口。 |
| `QWEN3_REPO` | 显式指定 Qwen3-ASR 仓库目录。 |
| `COSYVOICE_REPO` | 显式指定 CosyVoice 仓库目录。 |
| `ASR_VENV` | 显式指定 ASR venv。 |
| `TTS_VENV` | 显式指定 TTS venv。 |
| `QWEN3_MODEL_DIR` | 显式指定 ASR 模型目录。 |
| `COSYVOICE_MODEL_DIR` | 显式指定 TTS 模型目录。 |
| `PIP_INDEX_URL` | pip 安装源。 |

## 音频配置边界

设备在 `connect` 中声明本次连接的输入和输出音频能力：

- 输入格式：`pcm_s16le` 或 `wav`
- 输出格式：`pcm_s16le`
- 采样率：`16000` / `24000` / `48000`
- 声道：`1`
- 位深：`16`
- `gain_db`：`-24` 到 `24`

`DeviceSession` 会按连接时协商的输出配置创建 VoicePipeline，并要求每轮 `audio` metadata 与输入配置一致。

## 测试和 smoke 环境变量

| 环境变量 | 用途 |
|---|---|
| `PIXEL_SOUL_ASR_REAL_SMOKE` | 开启真实 ASR smoke。 |
| `PIXEL_SOUL_ASR_SMOKE_WAV` | 指定 ASR / session smoke 使用的 wav 输入。 |
| `PIXEL_SOUL_TTS_SMOKE_TEXT` | 指定 `smoke_local_stack.sh` 使用的 TTS 文本。 |
| `PIXEL_SOUL_LOCAL_SKIP_SMOKE` | 设置为 `1` 时，`run_local_stack.sh` 启动后跳过 smoke。 |
| `PIXEL_SOUL_ASR_SMOKE_PCM_SAMPLE_RATE` | 指定 PCM smoke 输入采样率。 |
| `PIXEL_SOUL_ASR_SMOKE_PCM_CHANNELS` | 指定 PCM smoke 输入声道。 |
| `PIXEL_SOUL_ASR_SMOKE_PCM_BITS` | 指定 PCM smoke 输入位深。 |
| `PIXEL_SOUL_AGENT_REAL_SMOKE` | 开启真实 Agent smoke。 |
| `PIXEL_SOUL_TTS_REAL_SMOKE` | 开启真实 TTS smoke。 |
| `PIXEL_SOUL_SESSION_REAL_SMOKE` | 开启 DeviceSession 真实链路 smoke。 |
| `PIXEL_SOUL_SESSION_CONTROL_WAV` | 指定控制词 session smoke 音频。 |
| `PIXEL_SOUL_APP_SCENARIO_RECORD` | 开启 WebSocket server 场景记录 smoke。 |

默认测试不应依赖这些变量。

## 敏感信息边界

不要提交：

- `.env`
- `agent.env`
- 真实 API key、cookie、token、签名 URL
- 真实 provider 私有 endpoint
- 模型权重和本地模型目录
- 测试 record、真实音频输出、运行日志

可以提交：

- `*.config.example.json`
- 不含密钥的文档和示例
- mock 测试代码

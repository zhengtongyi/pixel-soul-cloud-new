# Provider 说明

Pixel Soul Cloud 通过 clients 层适配外部 ASR、Agent 和 TTS provider。gateway 负责调用 provider，不把模型塞进 gateway 进程。默认本地 stack 会以独立进程启动 Qwen3-ASR server、CosyVoice server 和 gateway；GPT-SoVITS 是可选 TTS provider。

## 支持矩阵

| 类型 | Provider | 说明 | 是否外部服务 |
|---|---|---|---|
| ASR | `qwen3_api` | HTTP ASR 服务，默认 endpoint 由 provider 配置决定。 | 是 |
| ASR | `qwen3_local` | 本地 Qwen3-ASR 模型，需要额外依赖和本地模型路径。 | 否，但依赖本地模型环境 |
| Agent | `openai_chat` | OpenAI-compatible Chat Completions / Hermes gateway，支持 streaming。 | 是 |
| Agent | `mock` | 测试用 Agent。 | 否 |
| TTS | `cosyvoice_api` | CosyVoice HTTP TTS 服务。 | 是 |
| TTS | `gpt_sovits_api` | GPT-SoVITS HTTP TTS 服务，需要模型路径和 voice preset。 | 是 |
| TTS | `voxcpm2` | VoxCPM2 MCP / Gradio 风格服务。 | 是 |

## 配置入口

| 类型 | 环境变量 | 默认查找文件 | example 文件 |
|---|---|---|---|
| ASR | `PIXEL_SOUL_ASR_CONFIG` | `cloud_new/clients/asr_client/asr_client.config.json` | `cloud_new/clients/asr_client/asr_client.config.example.json` |
| Agent | `PIXEL_SOUL_AGENT_CONFIG` | `cloud_new/clients/agent_client/agent_client.config.json` | `cloud_new/clients/agent_client/agent_client.config.example.json` |
| TTS | `PIXEL_SOUL_TTS_CONFIG` | `cloud_new/clients/tts_client/tts_client.config.json` | `cloud_new/clients/tts_client/tts_client.config.example.json` |

加载顺序：显式传入 path -> 环境变量 -> 本地 `*.config.json` -> `*.config.example.json`。

真实部署时应复制 example 为本地 config，并通过环境变量指向本地文件。真实 API key、cookie、token、模型路径和私有 endpoint 不应提交到仓库。

## ASR

ASR client 接收设备上传的音频，输出 transcript 和 provider timing。

### `qwen3_api`

- 通过 HTTP 调用外部 Qwen3-ASR server。
- 配置项包括 `url`、`model`、`language`、`timeout_s`、`max_queue_size`。
- 适合 Docker gateway 访问宿主机或远端 provider。
- 本地 stack 默认通过 `deploy/local/qwen3_asr_wrapper.py` 暴露 `/v1/audio/transcriptions` 和 `/health`。
- 设置 `PIXEL_SOUL_ASR_STREAMING=1` 时，本地 stack 改用 `deploy/local/qwen3_asr_streaming_wrapper.py`，额外暴露 `/v1/audio/streaming/start`、`/chunk`、`/finish` 和 `DELETE /session/{session_id}`；该 wrapper 依赖 Qwen3-ASR vLLM runtime，同时保留 `/v1/audio/transcriptions` 作为回滚路径。
- 同一开关也会让 gateway 为 `DeviceSession` 注入 Qwen3 streaming HTTP client；设备走 `audio_stream_start + binary PCM` 时会实时调用 streaming endpoint，不再等 `audio_stream_end` 后才 one-shot 转写。

### `qwen3_local`

- 在 gateway 进程中加载本地 Qwen3-ASR 模型。
- 需要额外安装 `torch`、`qwen_asr` 等可选依赖。
- 需要配置 `model_path`。
- 当前 `requirements.txt` 只包含 gateway 核心依赖，不包含本地模型全量依赖。

## Agent

Agent client 接收 ASR transcript，生成回复文本；`openai_chat` 支持 streaming。

### `openai_chat`

- 调用 OpenAI-compatible Chat Completions endpoint。
- 默认用途是对接 Hermes Agent gateway。
- 使用配置中的 `api_key_env` 读取 API key，默认环境变量为 `API_SERVER_KEY`。
- 可通过 `session_header` 传递 cloud 内部派生的 `agent_session_key`。

### `mock`

- 用于默认测试和本地开发。
- 不访问网络。

## TTS

TTS client 接收一段回复文本，输出 provider 原始音频；随后由 AudioNormalizer 归一化为设备输出格式。

### `cosyvoice_api`

- 调用外部 CosyVoice HTTP 服务。
- 支持 voice preset、prompt text、prompt wav 等配置。
- 可配置保温间隔。
- 本地 stack 默认通过 `deploy/local/cosyvoice_wrapper.py` 暴露 `/v1/audio/speech`。
- CosyVoice 官方 `Matcha-TTS` 依赖通过 git 子模块和 `PYTHONPATH` 加载，不对 CosyVoice 仓库根目录执行 `pip install -e`。

### `gpt_sovits_api`

- 调用外部 GPT-SoVITS HTTP 服务。
- 官方仓库：<https://github.com/RVC-Boss/GPT-SoVITS.git>。
- 需要配置 `gpt_path`、`sovits_path`、voice preset 和参考音频/文本。
- 可配置 top_k、top_p、temperature、speed、cut_punc 等 provider 参数。

### `voxcpm2`

- 通过 VoxCPM2 MCP / Gradio 风格接口生成音频。
- 支持上传参考音频、工具调用和下载生成音频。
- 默认 provider 类型是 `voxcpm2`，但真实可用性取决于外部服务。

## clients 共性

每类 client 通常包含：

```text
base.py      统一接口
types.py     Request / Result / timing / provider_info
config.py    配置加载
factory.py   根据 provider 创建实现
errors.py    统一错误和错误码
client_*.py  具体 provider 接入
```

ASR 和 TTS provider 使用 queue / worker 保护外部模型或服务，避免无限并发压垮 provider。provider 失败会映射为稳定错误码，再由 DeviceSession 转为设备可见的 `error`。

## 文档边界

- 主文档只记录当前支持矩阵和稳定配置入口。
- 具体 provider 的长篇维护笔记保留在源码目录或 [archive/](archive/) 中。
- 不在文档中提交真实 key、token、cookie、模型路径、签名 URL 或测试 record。

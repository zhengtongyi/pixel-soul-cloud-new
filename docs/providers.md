# Provider 说明

Pixel Soul Cloud 通过 clients 层适配外部 ASR、Agent 和 TTS provider。gateway 负责调用 provider，不把模型塞进 gateway 进程。默认本地路径使用 Qwen3-ASR、GPT-SoVITS 和 gateway；GPT-SoVITS server 由本地模型环境独立启动。

## 支持矩阵

| 类型 | Provider | 说明 | 是否外部服务 |
|---|---|---|---|
| ASR | `qwen3_api` | HTTP ASR 服务，默认 endpoint 由 provider 配置决定。 | 是 |
| ASR | `qwen3_local` | 本地 Qwen3-ASR 模型，需要额外依赖和本地模型路径。 | 否，但依赖本地模型环境 |
| Agent | `openai_chat` | OpenAI-compatible Chat Completions / Hermes gateway，支持 streaming。 | 是 |
| Agent | `mock` | 测试用 Agent。 | 否 |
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

流式设备协议中的 server-side endpointing 不属于 ASR provider：Cloud 先在 `DeviceSession` active stream 边界用 `AudioEndpointDetector` 判断语音尾端，再调用 streaming ASR session `finish()` 取得 final transcript。这样 provider client 只负责 ASR HTTP / 模型适配，不承担 WakeNet、stop intent 或设备状态机职责。

端点检测默认使用轻量 RMS detector，便于无额外模型依赖的本地 smoke；真实部署可通过环境变量切换到 Silero ONNX VAD。Silero 模型不提交到仓库，参考旧工程资源：`D:\Tools\ESP-IDF\projects\LLM_Agent\models\silero-vad-onnx\silero_vad.onnx`。

### `qwen3_api`

- 通过 HTTP 调用外部 Qwen3-ASR server。
- 配置项包括 `url`、`model`、`language`、`timeout_s`、`max_queue_size`。
- 适合 Docker gateway 访问宿主机或远端 provider。
- 本地 stack 默认通过 `deploy/local/qwen3_asr_wrapper.py` 暴露 `/v1/audio/transcriptions` 和 `/health`。
- 设置 `PIXEL_SOUL_ASR_STREAMING=1` 时，本地 stack 改用 `deploy/local/qwen3_asr_streaming_wrapper.py`，额外暴露 `/v1/audio/streaming/start`、`/chunk`、`/finish` 和 `DELETE /session/{session_id}`；该 wrapper 依赖 Qwen3-ASR vLLM runtime，同时保留 `/v1/audio/transcriptions` 作为回滚路径。
- 同一开关也会让 gateway 为 `DeviceSession` 注入 Qwen3 streaming HTTP client；设备走 `audio_stream_start + binary PCM` 时会实时调用 streaming endpoint，不再等 `audio_stream_end` 后才 one-shot 转写。
- vLLM streaming ASR 对本地 GPU/内存要求更高；8GB 级开发机同跑 streaming ASR 和 GPT-SoVITS 可能启动后 EngineCore 退出。资源不足时保持默认 one-shot ASR wrapper，仍可验证设备 streaming 输入协议和 TTS streaming 下行。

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

TTS client 接收一段回复文本，主路径以 streaming 方式输出 provider 原始音频；随后由 Cloud 按设备 `connect.output_audio_config` 归一化或重采样为可直接播放的 PCM。旧 one-shot 输出仍保留为回滚路径。

### `gpt_sovits_api`

- 调用外部 GPT-SoVITS HTTP 服务。
- 官方仓库：<https://github.com/RVC-Boss/GPT-SoVITS.git>。
- 需要配置 `gpt_path`、`sovits_path`、voice preset 和参考音频/文本。
- 可配置 top_k、top_p、temperature、speed、cut_punc 等 provider 参数。
- GPT-SoVITS `api_v2.py` 的 `/tts` 支持 request 级 streaming；当前主路径默认使用 `streaming_mode=3` + `media_type=raw`。
- 当前 v2Pro/v2ProPlus raw 输出按 `pcm_s16le / mono / 32000Hz` 处理，Cloud 使用 FFmpeg `aresample=resampler=soxr` 增量重采样到设备协商输出，默认 `pcm_s16le / mono / 16000Hz`。
- `api_v2.py` 不接收旧 `api.py` 的 `-s/-g` 参数，模型版本由 `-c` 指向的 `tts_infer.yaml` 决定。真实 smoke 应使用临时配置把 `custom.version` 设为 `v2ProPlus`，避免改写仓库默认配置。
- `streaming_mode=true` 在 Python 中等价于 `1`，只走旧版分段返回；需要真实 token streaming 时使用数字 `2` 或 `3`。

## TTS streaming 可用性基线

当前结论：

| Provider | 真实 streaming 结论 | 备注 |
|---|---|---|
| GPT-SoVITS `api_v2.py` | 可用，当前主路径。 | `streaming_mode=3` + `raw` 在短句/长句 smoke 中首包约 2.1-2.6s；非流式 raw 短句首包约 31.9s。 |

当前接入边界：`TtsClient.stream_synthesize()` 逐片输出 provider 音频；`VoicePipeline` 在 Agent 句子进入 TTS 前发送 `reply_text`，随后边收 TTS 边产出设备 PCM；`DeviceSession` 下行纯 binary PCM，不再发送主路径 `audio_chunk`。协议目标见 [ADR 0001](adr/0001-streaming-audio-plane.md)。

## 已弃用 Provider 记录

CosyVoice 曾作为候选 TTS provider 验证，当前已从仓库 client、默认配置和本地 stack 中移除，不再作为可运行路径维护。移除原因：

- 原 wrapper 聚合完整 WAV 后返回，不是模型级流式 TTS；CPU workaround 下短句首包约 30.5s、长句约 81.7s，首包基本等同整段完成。
- 官方 `runtime/python/fastapi/server.py` 虽使用 `StreamingResponse`，但当前 CosyVoice3 endpoint 存在 prompt wav tensor 二次 `load_wav()` 的断流问题。
- 本机 GPU 路径不可作为可用基线：`torch 2.3.1+cu121` 能看到 RTX 5060，但不支持 `sm_120`，请求会报 `no kernel image is available for execution on the device`。fake `CUDA_HOME` 只能绕过 deepspeed 导入检查，不能解决 GPU kernel 执行问题。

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

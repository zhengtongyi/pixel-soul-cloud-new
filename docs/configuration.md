# 配置说明

当前配置围绕 `ai-session-ws/1` 主路径组织。

## 媒体能力

设备在 `session_start.input_media_config` 和 `session_start.output_media_config` 中声明媒体能力；Server 在 `session_start_ack` 中回显本次接受的配置。

支持范围：

| 字段 | 支持值 |
|---|---|
| input `format` | `pcm_s16le`, `wav` |
| output `format` | `pcm_s16le` |
| `sample_rate` | `16000`, `24000`, `48000` |
| `channels` | `1` |
| `bits_per_sample` | `16` |
| `gain_db` | `-24` 到 `24` |

session active 后，binary input audio 按协商的 input config 解释；下行 binary PCM 按协商的 output config 播放。

## Input Audio Enhancer

生产工厂默认在 `binary PCM receive -> ASR` 之间启用输入音频增强。当前实现使用一个持久 FFmpeg 子进程处理 `pcm_s16le / mono / 16-bit` 流式 PCM，不按 chunk 重启 FFmpeg；Cloud 默认不再启用 server-side VAD，设备侧 VAD 停止上行 PCM 后，由 200ms audio gap 触发 ASR final。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `PIXEL_SOUL_INPUT_ENHANCER_PROVIDER` | `ffmpeg` | 输入增强 provider；`off/none/false/0` 表示 bypass |
| `PIXEL_SOUL_INPUT_ENHANCER_FILTER` | `speechnorm=e=6.0:c=2.0:r=0.0005:f=0.0005:t=0.005,alimiter=limit=0.707:level=0` | FFmpeg filter chain |
| `PIXEL_SOUL_INPUT_ENHANCER_ENABLE_AFFTDN` | `false` | 为 `true/1/on/yes` 时在前面追加 `afftdn=nr=8:nf=-45` FFT 降噪 |
| `PIXEL_SOUL_INPUT_ENHANCER_DUMP_DIR` | 空 | 非空时保存 raw/processed `.pcm`，用于联调 |

增强失败、FFmpeg 不存在或输入媒体不是 `pcm_s16le / mono / 16-bit` 时，Server 会 bypass 原始 PCM 并记录日志，不关闭 session。

## Timeout

| 配置 | 默认 | 对外 reason |
|---|---|---|
| `CLOUD_NEW_IDLE_TIMEOUT_S` | `45.0` | 统一 session idle timeout，对外 reason 为 `input_audio_idle_timeout` |
| DeviceSession input audio gap final timeout | `0.2` | 上行 PCM 断流后触发 ASR `finish(reason="input_audio_gap_timeout")`，不直接关闭 session |

`CLOUD_NEW_IDLE_TIMEOUT_S=0/none/off/false` 可关闭 input idle timeout。

## LLM client

`ControlIntentClassifier` 使用独立的 `clients.llm_client` 配置，不发送正常 Agent 的 session header，也不复用主 `agent_session_key`。

推荐部署方式：

- 通过 `PIXEL_SOUL_LLM_CONFIG` 指向独立的 `llm_client.config.json`。
- 或在调用 `create_gateway_from_config_files()` 时显式传入 `llm_config_path`。
- Docker 示例配置见 `deploy/docker/config/llm_client.config.json`。

为兼容旧部署，`create_gateway_from_config_files()` 在没有 `llm_config_path` 时仍会回退读取 `agent_config_path`。新部署建议把分类 LLM 和正常 Agent 配置拆开，避免把 `session_header`、streaming、Hermes profile 等 Agent 专用字段混入分类链路。

## ASR streaming

`asr_client.config.json` 当前 provider 支持 `streaming_enabled`：

```json
{
  "default_provider": "qwen3_api",
  "providers": {
    "qwen3_api": {
      "url": "http://127.0.0.1:8001",
      "model": "Qwen3-ASR-0.6B",
      "streaming_enabled": false
    }
  }
}
```

`false` 使用非流式 `qwen3_asr_wrapper:app`，Cloud 会缓存设备上行 PCM，并在 200ms 上行断流后一次性调用 ASR。`true` 使用 `qwen3_asr_streaming_wrapper:app`，Cloud 会为每个 input stream 创建 provider streaming session。当前本地联调默认建议 `false`，避免 Qwen3 streaming vLLM 常驻显存挤压 GPT-SoVITS TTS。

未配置 `streaming_enabled` 时，仍兼容旧环境变量 `PIXEL_SOUL_ASR_STREAMING=1`。

## Provider Warmup

Agent 与 GPT-SoVITS TTS client 都支持后台保温。Gateway 启动时会收集 client 上的 `start_background_tasks()` 并启动后台任务。

| 配置 | 默认 | 说明 |
|---|---|---|
| Agent `warmup_interval_s` | `35.0` | 每 35 秒 tick 检查一次状态；`0` 表示关闭 |
| Agent `warmup_timeout_s` | `15.0` | Agent 保温请求超时 |
| Agent `warmup_agent_session_key` | `pixel_soul_agent_warmup` | Hermes 保温会话固定 key |
| Agent `warmup_text` | `只回复数字 1，不要解释，不要添加标点。` | 非流式保温请求内容，payload 限制 `max_tokens=1` |
| TTS `warmup_interval_s` | `35.0` | 每 35 秒 tick 检查一次状态；`0` 表示关闭 |
| TTS `warmup_text` | `1` | GPT-SoVITS 保温文本，生成音频会被丢弃 |

保温请求只用于保持 provider 热度，不属于 `ai-session-ws/1` 设备协议，也不会产生设备侧 `turn_new/output_text/binary/turn_done`。

## GPT-SoVITS TTS Performance

| 环境变量/配置 | 默认 | 说明 |
|---|---|---|
| `GPT_SOVITS_DEVICE` | `cuda` | GPT-SoVITS API 启动设备；本地低延迟链路默认使用 GPU |
| `GPT_SOVITS_IS_HALF` | `true` | 使用半精度，降低显存和推理开销 |
| TTS `sample_steps` | `16` | 和设备默认低延迟配置对齐；可按听感临时升到 `24/32` |
| TTS `if_sr` | `false` | 默认关闭二次超采样，避免额外延迟 |

当前主路径保持 GPT-SoVITS 非流式 `synthesize()`，由 `VoicePipeline` 做短句级 TTS 预取，避免 provider streaming 音质下降。

## Endpoint Detector

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `PIXEL_SOUL_VAD_PROVIDER` | `off` | endpoint detector provider；默认关闭，表示由设备侧 VAD 决定上行断流。可选 `off`、`rms`、`silero` |
| `PIXEL_SOUL_VAD_RMS_THRESHOLD` | `80` | RMS fallback 阈值；仅显式启用 `rms` 时生效 |
| `PIXEL_SOUL_VAD_THRESHOLD` | `0.20` | Silero ONNX 语音概率阈值；仅显式启用 `silero` 时生效 |

默认 `off` 时 Cloud 不主动用 VAD/RMS 切分语音，只在收到过 PCM 后检测 200ms 无新 PCM 并调用 ASR `finish(input_audio_gap_timeout)`。显式启用 endpoint detector 时，它也只判断音频边界，不判断唤醒词、业务意图或停止命令。
## Local `.env`

本地 Windows gateway 和 WSL provider 启动脚本会读取仓库根目录 `.env` 作为默认环境变量来源；已存在的进程环境变量优先级更高，脚本参数仍可覆盖对应启动参数。

当前真实设备联调用的建议值：

| 变量 | 建议值 | 说明 |
|---|---|---|
| `CLOUD_NEW_PORT` | `8769` | Windows gateway WebSocket 端口 |
| `PIXEL_SOUL_ASR_STREAMING` | 空 | 旧兼容开关；优先使用 `asr_client.config.json` 的 `streaming_enabled` |
| `PIXEL_SOUL_VAD_PROVIDER` | `off` | 默认使用设备侧 VAD；Cloud 只靠 200ms 上行断流触发 ASR final |
| `PIXEL_SOUL_VAD_MODEL_PATH` | `models/silero-vad-onnx/silero_vad.onnx` | 本地模型文件，相对仓库根目录 |
| `PIXEL_SOUL_VAD_THRESHOLD` | `0.20` | Silero 语音概率阈值；仅显式启用 `silero` 时使用 |
| `PIXEL_SOUL_VAD_MIN_SPEECH_MS` | `100` | 最短有效语音时长；仅显式启用 Cloud endpoint detector 时使用 |
| `PIXEL_SOUL_VAD_MIN_SILENCE_MS` | `900` | endpoint 静音时长；仅显式启用 Cloud endpoint detector 时使用 |

`.env`、`models/` 和真实 provider key 均为本地文件，不提交到仓库。

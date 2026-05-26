# 本地 Stack

本地 stack 用于启动 gateway 和可选 provider wrapper，验证当前 `ai-session-ws/1` 主链路。

## 常用命令

```bash
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
./scripts/stop_local_stack.sh
```

## 关键环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PIXEL_SOUL_GATEWAY_PORT` | `8765` | gateway WebSocket 端口 |
| `PIXEL_SOUL_ASR_PORT` | `8001` | Qwen3-ASR wrapper 端口 |
| `PIXEL_SOUL_ASR_STREAMING` | `0` | `1` 时使用 streaming ASR wrapper；外部设备协议仍是 ai-session binary input audio |
| `PIXEL_SOUL_TTS_PORT` | `9880` | GPT-SoVITS API 端口 |
| `PIXEL_SOUL_LOCAL_AGENT_PROVIDER` | `mock` | 本地默认 Agent provider |
| `PIXEL_SOUL_VAD_PROVIDER` | `rms` | Cloud server-side endpoint detector |
| `PIXEL_SOUL_SMOKE_ENDPOINT_SILENCE_MS` | `1200` | smoke 音频后追加尾静音，用于触发 endpoint |

## Smoke 覆盖

`scripts/smoke_local_stack.sh` 应验证：

- ASR `/health`。
- TTS 端口和基础合成。
- gateway WebSocket 主路径：

```text
session_start
  -> session_start_ack
  -> binary input audio + tail silence
  -> turn_new
  -> output_text
  -> binary output audio
  -> turn_done
  -> session_close
```

可覆盖音频：

```bash
export PIXEL_SOUL_ASR_SMOKE_WAV=/path/to/audio.wav
export PIXEL_SOUL_TTS_SMOKE_TEXT=你好
```

## 注意

- BOOT 后长期无 WakeNet 收到 `session_close(reason="input_audio_idle_timeout")` 是正常收口。
- `PIXEL_SOUL_ASR_STREAMING=1` 只改变 Cloud 内部 ASR provider，不改变设备外部 WebSocket 协议。
- provider 真实 endpoint、API key、cookie、token 不应写入 smoke record 或文档。

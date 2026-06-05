# 本地 Stack

本地 stack 用于启动 gateway 和可选 provider wrapper，验证当前 `ai-session-ws/1` 主链路。

## 常用命令

```bash
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
./scripts/stop_local_stack.sh
```

Provider 也支持独立起停，便于只重启某个模型服务而不影响其它组件：

```bash
bash cloud_new/scripts/start_qwen3_asr_api.sh
bash cloud_new/scripts/stop_qwen3_asr_api.sh

powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\start_pi_agent_gateway.ps1
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\stop_pi_agent_gateway.ps1

bash cloud_new/scripts/start_gpt_sovits_api.sh
bash cloud_new/scripts/stop_gpt_sovits_api.sh
```

`scripts/start_local_stack.sh` 会复用 ASR / TTS 独立脚本；Gateway 可单独使用 `cloud_new/scripts/start_cloud_new.sh` 或 Windows 下的 `cloud_new/scripts/start_cloud_new_windows.ps1`。

## 关键环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PIXEL_SOUL_GATEWAY_PORT` | `8765` | gateway WebSocket 端口 |
| `PIXEL_SOUL_ASR_PORT` | `8001` | Qwen3 ASR 非流式 server 端口 |
| `PIXEL_SOUL_ASR_STREAMING` | `0` | 旧兼容开关；优先使用 `asr_client.config.json` 的 `streaming_enabled` |
| `PIXEL_SOUL_TTS_PORT` | `9880` | GPT-SoVITS API 端口 |
| `PIXEL_SOUL_LOCAL_AGENT_PROVIDER` | `mock` | 本地默认 Agent provider |
| `PIXEL_SOUL_VAD_PROVIDER` | `off` | Cloud 默认不启用 server-side VAD；设备侧 VAD 断流后由 300ms gap 触发 ASR final |
| `PIXEL_SOUL_SMOKE_ENDPOINT_SILENCE_MS` | `1200` | 历史 smoke 尾静音配置；当前主路径更依赖停止上行 PCM 触发 gap final |

## Smoke 覆盖

`scripts/smoke_local_stack.sh` 应验证：

- ASR `/health`。
- TTS 端口和基础合成。
- gateway WebSocket 主路径：

```text
session_start
  -> session_start_ack
  -> binary input audio
  -> 300ms input audio gap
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
- `asr_client.config.json` 的 `streaming_enabled` 只改变 Cloud 内部 ASR provider，不改变设备外部 WebSocket 协议。
- provider 真实 endpoint、API key、cookie、token 不应写入 smoke record 或文档。
## Windows gateway + WSL providers

当前真实设备联调推荐拆分运行：

- Windows gateway: `cloud_new/scripts/start_gateway_windows.ps1`
- WSL ASR: `cloud_new/scripts/start_qwen3_asr_api.sh`
- Windows pi-agent gateway: `cloud_new/scripts/start_pi_agent_gateway.ps1`
- WSL TTS: `cloud_new/scripts/start_gpt_sovits_api.sh`

Recommended one-command entry:

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action start
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action verify
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action stop
```

Default ports: Qwen3 ASR `8001`, pi-agent `8787`, GPT-SoVITS `9880`, Windows gateway `8769`.

这些脚本都会读取仓库根目录 `.env`。默认 `.env` 中使用：

```text
CLOUD_NEW_PORT=8769
PIXEL_SOUL_VAD_PROVIDER=off
PIXEL_SOUL_VAD_MODEL_PATH=models/silero-vad-onnx/silero_vad.onnx
```

默认 `deploy/local/config/asr_client.config.json` 使用 `qwen3_api`，`streaming_enabled=false`。设备侧仍持续上传 PCM，Cloud 在 300ms 上行断流后一次性调用 Qwen3 ASR。Fun-ASR 脚本保留为手动实验路径；`PIXEL_SOUL_ASR_STREAMING` 只作为旧配置兜底。Silero ONNX 模型仍可放在 `models/silero-vad-onnx/silero_vad.onnx` 供显式实验使用，`models/` 已被 `.gitignore` 忽略；真实设备主路径默认不启用 Cloud Silero/RMS VAD。

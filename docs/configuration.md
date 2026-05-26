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

## Timeout

| 配置 | 默认 | 对外 reason |
|---|---|---|
| `CLOUD_NEW_IDLE_TIMEOUT_S` | `45.0` | `input_audio_idle_timeout` |
| DeviceSession no-voice timeout | `45.0` | `no_voice_timeout` |

`CLOUD_NEW_IDLE_TIMEOUT_S=0/none/off/false` 可关闭 input idle timeout。

## Endpoint Detector

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `PIXEL_SOUL_VAD_PROVIDER` | `rms` | endpoint detector provider，可选 `rms`、`silero` |
| `PIXEL_SOUL_VAD_RMS_THRESHOLD` | `80` | RMS fallback 阈值 |
| `PIXEL_SOUL_VAD_THRESHOLD` | `0.20` | Silero ONNX 语音概率阈值 |

endpoint detector 只判断音频边界，不判断唤醒词、业务意图或停止命令。

# 测试说明

默认回归不依赖真实 ASR/TTS/Agent provider，协议基线为 `ai-session-ws/1`。

## 单元与集成回归

```powershell
python -m unittest discover -s cloud_new/tests/app
python -m unittest discover -s cloud_new/tests/pipeline
python -m unittest discover -s cloud_new/tests/asr_client
python -m unittest discover -s cloud_new/tests/tts_client
python -m unittest discover -s cloud_new/tests/agent_client
python -m unittest discover -s cloud_new/tests/audio
```

## App 协议覆盖

`cloud_new/tests/app/test_ai_session_protocol.py` 覆盖当前外部协议：

- `session_start` / `session_start_ack`。
- `invalid_session_start`、pre-session `session_close(protocol_error)`。
- `wake_start` 无 ACK、无 turn，`server_busy` 不关闭 session。
- binary input audio 触发 `turn_new -> output_text -> binary -> turn_done`。
- no-final、empty transcript、noise transcript 不发送 `turn_new/turn_done`。
- 新 turn 替换旧 output context。
- active 后旧协议消息触发 `unsupported_message_type + session_close(protocol_error)`。
- post-session timeout/client request/protocol error 的 `session_close` 带 `session_id`。
- 默认 `input_audio_idle_timeout` / `no_voice_timeout` 为 45 秒。

## Real Smoke

`cloud_new/tests/app/test_device_session_real_smoke.py` 默认跳过；设置 `PIXEL_SOUL_SESSION_REAL_SMOKE=1` 和 `PIXEL_SOUL_ASR_SMOKE_WAV` 后，使用真实 provider 跑 ai-session 主链路：

```text
session_start -> session_start_ack -> binary audio -> turn_new -> output_text -> binary PCM -> turn_done -> session_close
```

真实 provider smoke 需要显式环境变量启用，失败时应记录 provider、模型、endpoint 和失败原因。

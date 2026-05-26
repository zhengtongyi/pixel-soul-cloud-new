# 架构说明

Pixel Soul Cloud 是设备与外部 AI provider 之间的 WebSocket 语音 gateway。当前对外协议只保留 `ai-session-ws/1`，协议细节以 [protocol.md](protocol.md) 为准。

## 主链路

```text
ESP32-S3 Device
  -> session_start / wake_start / binary input audio / session_close
  -> cloud_new.app.server.WebSocketTransport
  -> cloud_new.app.gateway.Gateway
  -> cloud_new.app.device_session.DeviceSession
  -> streaming ASR session + endpoint detector
  -> Pre-Agent Router
  -> cloud_new.pipeline.voice_pipeline.VoicePipeline
  -> Agent client streaming
  -> TTS client streaming
  -> StreamingPcmResampler / AudioNormalizer
  -> output_text + independent binary PCM + turn_done
```

旧 `connect/hello/audio/audio_stream_start/audio_stream_end/cancel/end/connect_ack/hello_ack/session_ended/disconnect/asr_partial/asr_final/turn_cancelled/reply_text/ping/pong` 不再是当前对外入口；active session 后收到旧 JSON 消息会触发 `unsupported_message_type` 和 `session_close(reason="protocol_error")`。

## 模块职责

| 路径 | 职责 |
|---|---|
| `cloud_new/app/server.py` | WebSocket server 与 transport adapter，只处理 frame 类型和 JSON decode；transport decode error 抛出结构化 `ProtocolFrameError`，不直接发送协议级 `error/session_close`。 |
| `cloud_new/app/gateway.py` | 只读取第一帧 `session_start`，校验 `protocol_version`、`client_id`、媒体能力，处理 session 创建前的 protocol error，并按 `client_id` 管理连接替换。内部 session map 仍使用历史命名 `device_id`。 |
| `cloud_new/app/device_session.py` | 单连接 owner，维护 active session、continuous input stream、active output turn、timeout、session 创建后的 protocol error 和下行 frame。 |
| `cloud_new/app/factory.py` | 从 ASR / Agent / TTS 配置创建 Gateway 和每连接 VoicePipeline。 |
| `cloud_new/pipeline/voice_pipeline.py` | 编排 Agent/TTS streaming 和设备 PCM 输出，不拥有 WebSocket/session 生命周期。 |
| `cloud_new/pipeline/pre_agent_router.py` | 在 Agent 前处理停止、退出和设备动作等控制文本。 |
| `cloud_new/audio/endpoint_detector.py` | 对持续上行 PCM 做服务端端点检测。 |
| `cloud_new/audio/audio_normalizer.py` | 将 one-shot TTS 输出归一化为设备协商 PCM。 |
| `cloud_new/audio/streaming_resampler.py` | 将 streaming TTS raw PCM 增量重采样为设备协商 PCM。 |

## Gateway

Gateway 只处理 `session_start`：

- 第一帧不是 JSON object：`error(code="invalid_json", scope="connection")`。
- 第一帧不是 `session_start`：`error(code="expected_session_start", scope="connection")`。
- `protocol_version` 不是 `ai-session-ws/1`：`error(code="unsupported_protocol_version", scope="connection")`。
- 缺少 `client_id` 或 session_start 结构非法：`error(code="invalid_session_start", scope="connection")`。
- 媒体配置非法：`error(code="invalid_session_start", scope="connection")`。
- pre-session protocol error 后发送 `session_close(reason="protocol_error")`，该帧可不带 `session_id`。
- WebSocketTransport 抛出的 `invalid_json/invalid_frame_type` 由 Gateway 按 pre-session protocol error 收口。
- session 创建失败时只下发固定公开消息 `session create failed`，真实异常只进入内部日志；随后按 `session_close(reason="protocol_error")` 收口。

## DeviceSession

DeviceSession 固定为 ai-session 语义：

- `session_start` 创建 active session 并下发 `session_start_ack`。
- `wake_start` 只作为本地唤醒后的预热通知，无 ACK，不创建 turn。
- session active 后 binary frame 直接作为 input audio。
- streaming ASR 和 endpoint detector 识别有效文本后，Server 成功建立 voice job 才分配 active output context 并下发 `turn_new`。
- `VoicePipeline` 的可展示文本映射为顶层 `output_text`，PCM 以独立 binary frame 下发。
- `turn_done` 只在对应 `turn_new` 已成功发送且仍为当前 active output context 时下发。
- no-final、empty transcript、noise transcript、可忽略 ASR error 不产生 `turn_new/turn_done`，只重置 ASR/endpoint 状态并保持 session active。
- 新 `turn_new` 隐式替换旧 output context；旧 turn 迟到输出会被丢弃。
- post-session transport decode error 由 DeviceSession 发送带 active `session_id` 的 `error(..., scope="connection")` 和 `session_close(reason="protocol_error")` 后关闭 WebSocket。
- post-session `session_close` 只有携带当前 active `session_id` 才能生效；缺失、空字符串或不匹配时只返回 `session_id_mismatch`，保持当前 session active，不发送 `session_close(protocol_error)`，不关闭 WebSocket。
- `server_busy` 是 session-scope、retryable 错误，不默认关闭 session。

`session_close` 校验流程：

```text
active session
  recv session_close
      |
      v
check session_id
  |-- missing/empty  -> error(session_id_mismatch), keep active
  |-- other session  -> error(session_id_mismatch), keep active
  |-- active session -> close current session and WebSocket
```

## Timeout

| 条件 | 对外收口 |
|---|---|
| session active 后长期没有 binary input audio | `session_close(reason="input_audio_idle_timeout", session_id=...)`，默认 45 秒 |
| input stream 长期没有有效人声 final | `session_close(reason="no_voice_timeout", session_id=...)`，默认 45 秒 |
| protocol error | `error(..., scope="connection")` 后 `session_close(reason="protocol_error")` |

BOOT 后长期没有 WakeNet 导致 `input_audio_idle_timeout` 是正常收口，不是协议错误。

## 边界

- `agent_session_key` 只在 Cloud 内部派生并传给 Agent provider，不下发给设备。
- provider secret、真实 endpoint、cookie、token、堆栈不得进入对外协议。
- pipeline 只通过 callback 交回文本和 PCM，不直接发送 WebSocket frame。

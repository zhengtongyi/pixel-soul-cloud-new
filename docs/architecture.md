# 架构说明

Pixel Soul Cloud 是设备与外部 AI provider 之间的 WebSocket 语音 gateway。当前对外协议只保留 `ai-session-ws/1`，协议细节以 [protocol.md](protocol.md) 为准。

## 主链路

```text
ESP32-S3 Device
  -> session_start / wake_start / turn_terminate / binary input audio / session_close
  -> cloud_new.app.server.WebSocketTransport
  -> cloud_new.app.gateway.Gateway
  -> cloud_new.app.device_session.DeviceSession
  -> raw input audio split
      -> input audio enhancer -> streaming ASR session
      -> 300ms input audio gap -> ASR finish
  -> Pre-Agent Router
  -> cloud_new.pipeline.voice_pipeline.VoicePipeline
  -> Agent client streaming
  -> TTS client synthesize
  -> AudioNormalizer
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
| `cloud_new/pipeline/voice_pipeline.py` | 编排 Agent streaming、句级 TTS synthesize 和设备 PCM 输出，不拥有 WebSocket/session 生命周期。 |
| `cloud_new/pipeline/control_intent_classifier.py` | 对所有非空 ASR final 做四类控制意图分类；默认本地 MiniLM 优先，低置信直接按 `normal` 进入 Agent。 |
| `cloud_new/audio/input_enhancer.py` | 用持久 FFmpeg 子进程对上行 `pcm_s16le` 做 `speechnorm + alimiter` 增强，可选 `afftdn` FFT 降噪；失败时 bypass。 |
| `cloud_new/audio/endpoint_detector.py` | 可选服务端端点检测；当前默认 `off`，主路径由设备侧 VAD 停止上行 PCM，Cloud 用 300ms gap 触发 ASR final。 |
| `cloud_new/audio/audio_normalizer.py` | 将 one-shot TTS 输出归一化为设备协商 PCM。 |
| `cloud_new/audio/streaming_resampler.py` | 历史增量重采样工具；当前主路径使用 `audio_normalizer.py` 做句级 one-shot 归一化。 |

## Gateway

Gateway 只处理 `session_start`：

- 第一帧不是 JSON object：`error(code="invalid_json", scope="connection")`。
- 第一帧不是 `session_start`：`error(code="expected_session_start", scope="connection")`。
- `protocol_version` 不是 `ai-session-ws/1`：`error(code="unsupported_protocol_version", scope="connection")`。
- 缺少 `client_id`、`client_id` 为空或非字符串：`error(code="invalid_session_start", scope="connection")`。
- 媒体配置缺失、结构非法或字段不支持：`error(code="invalid_media_config", scope="connection")`。
- pre-session protocol error 后发送 `session_close(reason="protocol_error")`，该帧可不带 `session_id`。
- WebSocketTransport 抛出的 `invalid_json/invalid_frame_type` 由 Gateway 按 pre-session protocol error 收口。
- session 创建失败时只下发固定公开消息 `session create failed`，真实异常只进入内部日志；随后按 `session_close(reason="protocol_error")` 收口。

## DeviceSession

DeviceSession 固定为 ai-session 语义：

- `session_start` 创建 active session 并下发 `session_start_ack`。
- `wake_start` 无 ACK；缺省只作为本地唤醒通知，`cold_start_warmup=true` 时会尝试创建 `wake_greeting` turn 并下发问候音频。
- `turn_terminate(reason="key_click")` 显式终止匹配的 active turn，返回 `turn_terminate_ack`；它不创建新 turn、不发送 `turn_done`、不关闭 session。
- session active 后 binary frame 直接作为 input audio。
- hard-mute 窗口之外，上行 PCM 经 input audio enhancer 后送入 streaming ASR；原始字节数仍用于 `bytes_received`。
- 当前主路径由设备侧 VAD 在一句话结束时停止上行 PCM；Cloud 在 300ms 无新 PCM 后调用 ASR `finish(input_audio_gap_timeout)`。
- streaming ASR 产生有效 final 文本后，Server 成功建立 voice job 才分配 active output context 并下发 `turn_new`。
- `VoicePipeline` 的可展示文本映射为顶层 `output_text`，PCM 以独立 binary frame 下发。
- 当前实现会在 output 首次下发后 1.5 秒内丢弃上行 PCM，1.5 秒后再用短文本、短语气词和 LCS overlap guard 过滤疑似 TTS 回声/干扰。
- 当前 turn 的 voice worker 或 output 尚未完成时，45 秒 session idle timer 暂停。1.5 秒 hard-mute 后仍允许 ASR 识别 `end_session` 和设备反控；语音 `stop_output` 默认忽略，播放期硬打断由 KEY `turn_terminate` 负责。
- 每个短句的 TTS synthesize 音频归一化后作为下行 binary frame 发送；Cloud 不再做 provider 内部分片或 200ms 聚合，播放缓冲交由设备侧处理。
- `turn_done` 只在对应 `turn_new` 已成功发送且仍为当前 active output context 时下发。
- 当前 turn 正常 `turn_done` 后，会关闭播放期间由回声/静音 PCM 创建的 input stream；下一轮用户 PCM 重新创建输入窗口。
- no-final、empty transcript、noise transcript、可忽略 ASR error 不产生 `turn_new/turn_done`，只重置 ASR/endpoint 状态并保持 session active。
- 新 `turn_new` 隐式替换旧 output context；旧 turn 迟到输出会被丢弃。
- `turn_terminate` 命中后复用 voice job cancellation，关闭残留 input stream，清理 output context 和 hard-mute；后续 PCM 可立即建立新的输入窗口。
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
| session active 后 45 秒未成功进入 Agent/voice job | `session_close(reason="input_audio_idle_timeout", session_id=...)`，默认 45 秒 |
| 上行 PCM 断流 300ms | 调用 ASR `finish(reason="input_audio_gap_timeout")` 触发 final；不直接关闭 session |
| protocol error | `error(..., scope="connection")` 后 `session_close(reason="protocol_error")` |

BOOT 后长期没有 WakeNet 导致 `input_audio_idle_timeout` 是正常收口，不是协议错误。

## 边界

- `agent_session_key` 只在 Cloud 内部派生并传给 Agent provider，不下发给设备。
- provider secret、真实 endpoint、cookie、token、堆栈不得进入对外协议。
- pipeline 只通过 callback 交回文本和 PCM，不直接发送 WebSocket frame。

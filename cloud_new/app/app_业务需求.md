# app 业务需求

`cloud_new.app` 是当前 `ai-session-ws/1` WebSocket gateway 的业务入口。当前对外协议只保留 `session_start -> session_start_ack -> wake_start(optional) -> binary PCM -> turn_new -> output_text -> binary PCM -> turn_done -> session_close`。

## 业务目标

- 只接受 `ai-session-ws/1` 的 `session_start` 作为第一帧。
- 按外部 `client_id` 管理连接，内部可继续映射为 `device_id`。
- session active 后直接接收 binary input audio，不再要求显式 stream 控制 JSON。
- 对有效 ASR final 创建 Server-owned `turn_id`，并下发 `turn_new`。
- 下行文本使用顶层 `output_text`，音频使用独立 binary PCM。
- 只在成功创建 active output context 后发送 `turn_done`。
- 通过 `session_close` 统一 timeout、client request、protocol error 和 server shutdown 收口。

## 非当前协议

旧 `connect`、`hello`、`audio`、`audio_stream_start`、`audio_stream_end`、`cancel`、`end`、`reply_text`、应用层 JSON `ping/pong` 等不是当前主路径。active session 后收到旧 JSON 消息，返回 `unsupported_message_type`，随后 `session_close(reason="protocol_error", session_id=...)` 并关闭 WebSocket。

## 错误与 Timeout

| 场景 | 对外行为 |
|---|---|
| 缺少 `client_id` 或 session_start 非法 | `invalid_session_start` |
| 媒体配置非法 | `invalid_session_start` |
| active 后旧消息 | `unsupported_message_type` + `session_close(protocol_error)` |
| BOOT 后长期无 WakeNet / 无上行 PCM | `session_close(input_audio_idle_timeout)`，默认 45 秒，正常收口 |
| 持续输入但无有效人声 | `session_close(no_voice_timeout)`，默认 45 秒 |
| Server 忙 | `error(code="server_busy", retryable=true, scope="session")`，不默认关闭 session |

pre-session protocol error 的 `session_close(protocol_error)` 可不带 `session_id`；post-session close 必须带当前 `session_id`。

## 无有效输入

no-final、empty transcript、noise transcript、可忽略 ASR error 不产生 `turn_new`，也不发送 `turn_done`。Server 只重置 ASR/endpoint 状态并保持 session active，后续 PCM 仍可形成新 turn。

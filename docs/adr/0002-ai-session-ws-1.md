# ADR 0002: 外部设备协议收敛为 ai-session-ws/1

## 状态

已接受。

## 背景

ADR 0001 确立了双向连续 binary PCM 的方向，但仍保留 `connect`、`audio_stream_start`、`asr_final`、`reply_text`、`turn_cancelled`、`disconnect` 等过渡协议语言。当前 Cloud/Firmware 对接需要一个单一、可测试、可拒绝旧消息的外部协议。

## 决策

外部 WebSocket 协议只保留 `ai-session-ws/1`：Client 第一帧发送 `session_start`，Server 返回 `session_start_ack`；session active 后，Client 可发送 `wake_start`、`turn_terminate`、`session_close` 和 binary input PCM，Server 下发 `turn_new`、`output_text`、binary output PCM、`turn_terminate_ack`、`turn_done`、`error` 和 `session_close`。

旧 `connect`、`hello`、`audio`、`audio_stream_start`、`audio_stream_end`、`cancel`、`end`、`connect_ack`、`hello_ack`、`session_ended`、`disconnect`、`asr_partial`、`asr_final`、`turn_cancelled`、`reply_text` 以及应用层 JSON `ping/pong` 不属于当前外部协议；active session 后收到这些消息，Server 返回 `unsupported_message_type` 并以 `session_close(reason="protocol_error")` 关闭连接。

## 影响

- `turn_id` 由 Server 在有效人声 final 后分配，每个 `turn_new` 建立新的 output context。
- KEY 单击使用 `turn_terminate` 显式终止匹配的 active turn；Server 返回 `turn_terminate_ack`，清理 output context 并保持 session active，不复用 `turn_done` 或 `turn_cancelled`。
- no-final、empty transcript、noise transcript 不产生 turn，也不发送 `turn_done`。
- pre-session protocol error 可发送不带 `session_id` 的 `session_close`；post-session 的 `session_close` 必须携带当前 `session_id`。
- 45 秒 session idle timeout 对外统一为 `input_audio_idle_timeout`；上行 PCM 断流 100ms 只触发 ASR final，不作为 session close reason。

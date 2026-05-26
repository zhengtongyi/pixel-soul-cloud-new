# app 设计开发说明

本文记录 `cloud_new.app` 当前实现。协议以 `docs/protocol.md` 的 `ai-session-ws/1` 为准。

## 模块

| 文件 | 设计职责 |
|---|---|
| `server.py` | WebSocket transport adapter，负责 text/binary frame 读取、JSON decode、pre-session protocol error。 |
| `gateway.py` | 只读取第一帧 `session_start`，校验版本、`client_id` 和媒体配置，创建/替换 `DeviceSession`。 |
| `device_session.py` | 单连接 owner，维护 active session、input stream、turn/output context、timeout、error 和下行帧。 |
| `factory.py` | 组装 ASR/Agent/TTS provider client、VoicePipeline、Gateway。 |

## Gateway 设计

`Gateway` 不处理普通业务消息。它只做：

1. `recv_json()` 读取首帧。
2. 校验 `type == "session_start"`。
3. 校验 `protocol_version == "ai-session-ws/1"`。
4. 校验 `client_id` 非空。
5. 校验 input/output media config。
6. 使用 `client_id` 创建 `DeviceSession`；内部字段名仍为 `device_id`，仅表示连接表 key。
7. 新 session 创建成功后替换同 `client_id` 的旧连接。

非法首帧统一 `error(..., scope="connection")` + `session_close(reason="protocol_error")` + WebSocket close。此时尚未创建 session，`session_close` 可不带 `session_id`。

## DeviceSession 设计

`DeviceSession.run()` 固定 ai-session：

1. 校验传入 payload 是当前 session 的 `session_start`。
2. 生成 `session_id` 和内部 `agent_session_key`。
3. 返回 `session_start_ack`。
4. 循环读取 JSON 或 binary frame。
5. JSON 只处理 `wake_start` 和 `session_close`。
6. binary frame 进入 streaming ASR session 和 endpoint detector。

active 后收到其他 JSON type 时，返回 `unsupported_message_type`，随后 `session_close(reason="protocol_error", session_id=...)` 并关闭连接。

## Turn / Output Context

- ASR final 文本到达后，Server 生成新的 `turn_id` 并发送 `turn_new`。
- 如果旧 turn 正在输出，新 turn 会替换旧 output context。
- 旧 turn 的迟到 `output_text`、binary PCM、`turn_done` 会因 `turn_id` 不再匹配而丢弃。
- `turn_done` 只允许由仍然 active 的当前 turn 发送。
- no-final、empty、noise、可忽略 ASR error 不发送 `turn_new/turn_done`。

## Timeout

| 内部条件 | 对外 reason | 默认 |
|---|---|---|
| session active 后无 binary input audio | `input_audio_idle_timeout` | 45 秒 |
| active input stream 长时间无有效人声 final | `no_voice_timeout` | 45 秒 |
| protocol error | `protocol_error` | 不适用 |

BOOT 后长期没有 WakeNet 导致 `input_audio_idle_timeout` 是正常收口。

## Error

`_send_error()` 会输出稳定公开错误：

- busy 类 provider / pipeline 错误映射为 `server_busy`。
- `server_busy` 使用 `retryable=true`、`scope=session`，不默认关闭 session。
- 协议错误使用 `retryable=false`、`scope=connection`。
- provider 内部路径、真实 endpoint、token、cookie、堆栈不得下发。

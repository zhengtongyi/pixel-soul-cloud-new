# WebSocket 协议

本文描述 ESP32-S3 设备与 Pixel Soul Cloud gateway 之间当前唯一对外协议：`ai-session-ws/1`。JSON 消息使用 WebSocket text frame；音频输入和输出使用独立 binary frame。

当前主路径：

```text
Client                         Server
  |                               |
  | session_start                 |
  |------------------------------>|
  | session_start_ack             |
  |<------------------------------|
  | wake_start(optional)          |
  |------------------------------>|
  | binary input audio...         |
  |------------------------------>|
  | turn_new                      |
  |<------------------------------|
  | output_text                   |
  |<------------------------------|
  | binary output audio...        |
  |<------------------------------|
  | turn_terminate(optional)      |
  |------------------------------>|
  | turn_terminate_ack            |
  |<------------------------------|
  | turn_done                     |
  |<------------------------------|
  | session_close                 |
  |<----------------------------->|
```

旧消息 `connect`、`hello`、`audio`、`audio_stream_start`、`audio_stream_end`、`cancel`、`end`、`connect_ack`、`hello_ack`、`session_ended`、`disconnect`、`asr_partial`、`asr_final`、`turn_cancelled`、`reply_text` 以及应用层 JSON `ping`、`pong` 不属于当前对外协议。session active 后收到这些旧消息，Server 返回 `error(code="unsupported_message_type", retryable=false, scope="connection")`，随后发送 `session_close(reason="protocol_error")` 并关闭 WebSocket。

## 连接与 Session

- 第一帧必须是 JSON object，且 `type == "session_start"`。
- `protocol_version` 必须是 `ai-session-ws/1`。
- `client_id` 是外部协议字段；Server 内部可能映射为 `device_id` 用于连接表。
- `input_media_config` 和 `output_media_config` 声明本 session 的媒体能力。
- `session_start_ack.accepted=true` 后 session active，Client 可以发送 `wake_start`、KEY 单击产生的 `turn_terminate`，也可以直接持续上传 binary PCM。

非法首帧收口：

```text
error(code=expected_session_start|invalid_json|invalid_frame_type|unsupported_protocol_version|invalid_session_start|invalid_media_config,
      retryable=false,
      scope=connection)
session_close(reason=protocol_error)  # pre-session 例外：可不带 session_id
WebSocket close
```

缺少 `client_id`、`client_id` 为空或非字符串时，错误码使用 `invalid_session_start`。`input_media_config` / `output_media_config` 缺失、非 JSON object，或媒体字段非法/不支持时，错误码使用 `invalid_media_config`。

WebSocket transport decode error 在 `session_start_ack` 前由 Gateway 作为 pre-session protocol error 处理；在 `session_start_ack` 后由 DeviceSession 作为 post-session protocol error 处理。post-session protocol error 的 `error` 和 `session_close(reason="protocol_error")` 都必须携带当前 active `session_id`。

如果 Server 创建 session 失败，错误码使用 `session_create_failed`，公开消息固定为 `session create failed`，随后发送 `session_close(reason="protocol_error")` 并关闭 WebSocket。真实异常只允许进入内部日志，不得下发给设备。

## 媒体配置

```json
{
  "media_type": "audio",
  "format": "pcm_s16le",
  "sample_rate": 16000,
  "channels": 1,
  "bits_per_sample": 16
}
```

| 字段 | 支持值 |
|---|---|
| `media_type` | `audio` |
| input `format` | `pcm_s16le`, `wav` |
| output `format` | `pcm_s16le` |
| `sample_rate` | `16000`, `24000`, `48000` |
| `channels` | `1` |
| `bits_per_sample` | `16` |

## Client -> Server

### `session_start`

```json
{
  "type": "session_start",
  "protocol_version": "ai-session-ws/1",
  "client_id": "device_aabbccddeeff",
  "trace_id": "optional-trace-id",
  "input_media_config": {
    "media_type": "audio",
    "format": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "bits_per_sample": 16
  },
  "output_media_config": {
    "media_type": "audio",
    "format": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "bits_per_sample": 16
  }
}
```

### `wake_start`

`wake_start` 只表示 Client 本地 WakeNet 已触发，它没有 ACK，也不是 binary PCM 的前置条件。

当 `cold_start_warmup=false` 或缺省时，Server 只记录唤醒通知，不创建 turn、不分配 `turn_id`。

当 `cold_start_warmup=true` 时，Server 会尝试创建一个 `wake_greeting` voice job。入队成功后，Server 下发 `turn_new -> output_text -> binary PCM -> turn_done`，其中 `turn_new.data.text` 为空字符串，表示这不是 ASR final 产生的用户文本。

```json
{
  "type": "wake_start",
  "session_id": "sess_xxx",
  "trace_id": "optional-trace-id",
  "reason": "wake_word",
  "cold_start_warmup": true
}
```

如果 Server 忙，返回：

```json
{
  "type": "error",
  "code": "server_busy",
  "message": "server busy",
  "retryable": true,
  "scope": "session",
  "session_id": "sess_xxx"
}
```

`server_busy` 不默认关闭 session。设备侧如果 `wake_start` 发送失败，不应继续盲目上传本次 wake 后 PCM，应按 session 错误策略重试或等待下一次唤醒。

### binary input audio

`session_start_ack.accepted=true` 后，Client 发送 binary input audio frame。当前主路径由设备侧 VAD 在一句话结束时停止上行 PCM；Server 根据 `session_start.input_media_config` 解释音频，送入 streaming ASR，并在 100ms 无新 PCM 后调用 ASR `finish(input_audio_gap_timeout)` 取得 final。

### `turn_terminate`

设备 KEY 单击需要停止当前播报 turn 时发送。它不是 ASR 文本，不创建新 `turn_new`，不触发 Agent/TTS，也不关闭 session。

```json
{
  "type": "turn_terminate",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id",
  "reason": "key_click"
}
```

`session_id`、`turn_id`、`reason` 必填；`reason` 当前只接受 `key_click`。`session_id` 不匹配时返回 `session_id_mismatch`，session 保持 active。当前无 active turn 或 `turn_id` 不匹配时，Server 返回 `turn_terminate_ack(accepted=false)`，不关闭 session，也不取消其他 turn。

### `session_close`

任一方需要结束 session 时发送：

```json
{
  "type": "session_close",
  "session_id": "sess_xxx",
  "reason": "client_request",
  "trace_id": "optional-trace-id"
}
```

session active 后，`session_close` 只有携带当前 `session_id` 才能生效。缺失、空字符串或不匹配当前 active session 的 `session_close.session_id` 都视为 `session_id_mismatch`：

```json
{
  "type": "error",
  "code": "session_id_mismatch",
  "retryable": false,
  "scope": "session",
  "session_id": "sess_xxx"
}
```

接收方必须保持当前 session active，不发送 `session_close(reason="protocol_error")`，不关闭 WebSocket。只有 `session_close.session_id == active_session_id` 时，接收方才按 remote close 收口当前 session。pre-session protocol error 是唯一允许 Server 发送不带 `session_id` 的 `session_close(reason="protocol_error")` 的场景。

## Server -> Client

### `session_start_ack`

```json
{
  "type": "session_start_ack",
  "accepted": true,
  "client_id": "device_aabbccddeeff",
  "session_id": "sess_xxx",
  "trace_id": "optional-trace-id",
  "input_media_config": {},
  "output_media_config": {}
}
```

### `turn_new`

Server 识别到有效人声、通过 output echo guard 并成功建立 voice job 后发送；`wake_start(cold_start_warmup=true)` 成功建立 `wake_greeting` voice job 后也会发送。`turn_id` 由 Server 分配。新的 `turn_new` 是强边界；如果旧 turn 尚未 `turn_done`，旧 output context 被隐式替换，旧 turn 的迟到 `output_text`、binary PCM、`turn_done` 都会被丢弃，不再额外发送 `turn_cancelled`。

```json
{
  "type": "turn_new",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id",
  "data": {
    "text": "你好"
  }
}
```

无 final、空 transcript、noise transcript、可忽略 ASR error 不产生 `turn_new`，也不发送 `turn_done`；Server 只重置 ASR/endpoint 状态并保持 session active。

### `output_text`

```json
{
  "type": "output_text",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id",
  "chunk_index": 1,
  "text": "收到，马上来。"
}
```

`output_text` 只表示可展示文本，不表示严格的 binary audio 边界。当前 Cloud 实现会把每句 `output_text` 放在该句首段有效 PCM 前发送；客户端不应依赖它切分 binary audio。当前实现还会在 output 首次下发后的 1.5 秒内丢弃上行 binary PCM，以避免设备播放回声触发自打断。1.5 秒后恢复 ASR；普通有效人声通过短文本/短语气词和 LCS 回声过滤后会创建新 `turn_new` 并隐式替换旧 output context。语音 `stop_output` 默认忽略，不产生 `turn_new/turn_done`；播放期硬打断由 KEY `turn_terminate` 负责。当前 turn 的 voice/output 仍 active 时，45 秒 session idle timer 暂停，`turn_done` 后重新计时。

### binary output audio

Server 以独立 binary frame 下发 PCM。binary output audio 不携带 JSON metadata，归属由当前 active output context 决定。当前 Cloud 实现保留 Agent SSE 分句，但每个短句使用非流式 `TtsClient.synthesize()` 生成完整音频；该短句音频归一化后作为 binary frame 下发，不再做 provider 内部分片或云端 200ms 聚合；播放 jitter buffer 由设备侧负责。

### `turn_terminate_ack`

```json
{
  "type": "turn_terminate_ack",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id",
  "accepted": true,
  "reason": "key_click"
}
```

`accepted=true` 表示 Server 已终止匹配的 active turn，取消未下发输出、清理 output context 和 hard-mute 状态，并保持 session active。`accepted=false` 表示本次请求没有命中可终止 turn，`reason` 为 `no_active_turn` 或 `turn_mismatch`。ACK 只用于诊断和测试闭环，设备不需要等待 ACK 才停止本地播放。

### `turn_done`

```json
{
  "type": "turn_done",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id"
}
```

`turn_done` 只表示当前 turn 正常完成，不关闭 session。Server 只有在成功发送过对应 `turn_new`，且该 `turn_id` 仍是当前 active output context 时，才会发送 `turn_done`。`turn_terminate` 主动终止的 turn 不再发送 `turn_done`。

### `session_close`

| reason | 含义 | 默认超时 |
|---|---|---|
| `input_audio_idle_timeout` | session active 后 45 秒未成功进入 Agent/voice job；BOOT 后长期无 WakeNet、上行 PCM 断流或持续无有效 final 都按此正常收口。 | 45 秒 |
| `protocol_error` | 收到非法协议消息。 | 不适用 |
| `client_request` | Client 或语音意图主动结束。 | 不适用 |
| `internal_error` | Server 内部不可恢复错误。 | 不适用 |
| `server_shutdown` | Server 替换连接或关闭。 | 不适用 |

post-session 的 `input_audio_idle_timeout`、`client_request`、`protocol_error` 都必须携带 `session_id`。

## 错误结构

```json
{
  "type": "error",
  "code": "server_busy",
  "message": "server busy",
  "retryable": true,
  "scope": "session",
  "session_id": "sess_xxx",
  "turn_id": "turn_xxx",
  "trace_id": "optional-trace-id"
}
```

约定：

- `server_busy` 必须是 `retryable=true`、`scope=session`，且不默认关闭 session。
- session 创建失败使用固定公开错误 `error(code="session_create_failed", message="session create failed", retryable=false, scope=connection)`，不得下发真实异常文本。
- transport decode error 和非法消息类型是 `retryable=false`、`scope=connection`。pre-session 由 Gateway 发送不带 `session_id` 的 `session_close(reason="protocol_error")`；post-session 由 DeviceSession 发送带 active `session_id` 的 `session_close(reason="protocol_error")` 并关闭 WebSocket。
- active 后 `session_close.session_id` 缺失、为空或不匹配时返回 `session_id_mismatch`，该错误是 `scope=session`，不发送 `session_close(protocol_error)`，不关闭 WebSocket。
- active 后 `turn_terminate` 缺少必填字段或 `reason` 非法时返回 `invalid_turn_terminate`，该错误是 `scope=session`，不发送 `session_close(protocol_error)`，不关闭 WebSocket。
- provider 内部路径、token、cookie、真实 endpoint、堆栈等不得下发给设备。

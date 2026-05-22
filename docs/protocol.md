# WebSocket 协议

本文描述 ESP32-S3 设备与 Pixel Soul Cloud gateway 之间的 WebSocket 协议。JSON 消息使用 text frame，音频使用 binary frame。

## 连接约定

- 设备连接 gateway 的 WebSocket 地址，默认端口为 `8765`。
- 第一帧必须是 JSON `connect`。
- 如果第一帧不是合法 JSON object 或 `type != "connect"`，gateway 返回 `error` 后关闭连接。
- `device_id` 必须匹配 `device_aabbccddeeff`，其中后缀是 12 位小写十六进制字符。

## 音频能力

`connect` 中声明输入和输出音频能力：

| 方向 | 支持值 |
|---|---|
| 输入格式 | `pcm_s16le`、`wav` |
| 输出格式 | `pcm_s16le` |
| 采样率 | `16000`、`24000`、`48000` |
| 声道 | `1` |
| 位深 | `16` |
| 增益 | `gain_db` 为 `-24` 到 `24` 的整数，默认 `0` |

## 上行消息

### `connect`

第一帧，声明设备身份和音频配置。

```json
{
  "type": "connect",
  "device_id": "device_aabbccddeeff",
  "trace_id": "optional-trace-id",
  "input_audio_config": {
    "format": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "bits_per_sample": 16,
    "gain_db": 0
  },
  "output_audio_config": {
    "format": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "bits_per_sample": 16,
    "gain_db": 0
  }
}
```

### `hello`

创建或确认 active session。

```json
{
  "type": "hello",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "trace_id": "optional-trace-id",
  "cold_start_warmup": true
}
```

已有 active session 时，`hello.session_id` 必须与当前 session 匹配；匹配时 gateway 只回 ack，不重复启动问候。

### `audio` + binary

上传一轮用户语音。`audio` JSON 后必须紧跟一个 binary frame。

```json
{
  "type": "audio",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "trace_id": "optional-trace-id",
  "audio_format": "pcm_s16le",
  "sample_rate": 16000,
  "channels": 1,
  "bits_per_sample": 16,
  "actual_bytes": 32000,
  "duration_ms": 1000,
  "purpose": "turn"
}
```

binary payload 的长度应与 `actual_bytes` 一致；音频格式必须匹配 `connect.input_audio_config`。`purpose` 可省略，默认等同 `turn`。

`purpose=control_probe` 用于播放/思考中的打断确认：Cloud 只执行 ASR + pre-agent route，不进入 Agent/TTS。命中停止短句时下发 `turn_cancelled`；未命中时下发 `control_probe_done`，保持当前回复继续。

### `audio_stream_start` + binary... + server-side endpoint

流式 ASR 主路径。`connect` 负责协商输入音频格式；`audio_stream_start` 后连续 binary frame 都按 `connect.input_audio_config` 解释，当前固件对齐格式为 `pcm_s16le / 16000 / mono / 16-bit`。

```json
{
  "type": "audio_stream_start",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "stream_id": "stream_001",
  "trace_id": "optional-trace-id"
}
```

Cloud 在 active stream 内执行 server-side endpointing：检测到“有足够语音 + 尾部静音”后，主动 flush 当前 ASR session，发送 `asr_final`，并继续保留同一个 upstream stream 接收后续音频。这样设备 WakeNet 后可以持续上行 PCM，不需要依赖本地 VAD 的 `SPEECH_END/TIMEOUT` 来切分业务 turn。

`audio_stream_end` 仍保留为显式结束当前 stream 的回滚/收口消息，通常只在设备主动结束 session、watchdog timeout 或禁用 AI 时发送：

```json
{
  "type": "audio_stream_end",
  "session_id": "sess_001",
  "stream_id": "stream_001",
  "reason": "user_done"
}
```

连续 stream 下，`turn_id` 由设备在 `audio_stream_start` 时生成并在该 stream 生命周期内保持稳定。Cloud 的每次 server-side endpoint 都会复用该 `turn_id` 下发 `asr_final`、`reply_text` 和 `turn_done`；设备按这些事件序列进入下一轮监听，不要求 Cloud 为每个 utterance 派生新 `turn_id`。

没有 active stream 时收到 binary frame，Cloud 返回协议错误；已有 active stream 时，binary frame 进入当前流式 ASR session 和端点检测器。旧版 one-shot `audio + binary` 和 `purpose=control_probe` 保留作为回滚路径。

### `cancel`

取消当前 voice job，保留 active session。

```json
{
  "type": "cancel",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "reason": "client_cancel",
  "trace_id": "optional-trace-id"
}
```

如果 `turn_id` 存在，必须与当前 turn 匹配。

### `end`

结束 active session。

```json
{
  "type": "end",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "reason": "user_end",
  "trace_id": "optional-trace-id"
}
```

`end.session_id` 必须匹配当前 active session。

## 下行消息

### `connect_ack`

```json
{
  "type": "connect_ack",
  "device_id": "device_aabbccddeeff",
  "accepted": true,
  "trace_id": "optional-trace-id",
  "input_audio_config": { "format": "pcm_s16le", "sample_rate": 16000, "channels": 1, "bits_per_sample": 16, "gain_db": 0 },
  "output_audio_config": { "format": "pcm_s16le", "sample_rate": 16000, "channels": 1, "bits_per_sample": 16, "gain_db": 0 }
}
```

### `hello_ack`

```json
{
  "type": "hello_ack",
  "device_id": "device_aabbccddeeff",
  "started": true,
  "session_id": "sess_001",
  "trace_id": "optional-trace-id"
}
```

`started: false` 表示该 session 已存在，本次 hello 只是确认。

### `event`

用于 session 和 turn 状态事件。

```json
{
  "type": "event",
  "event": "session_started",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "trace_id": "optional-trace-id",
  "data": {}
}
```

当前常见事件包括 `session_started`、`session_ended`、`turn_done`、`turn_cancelled`、`control_probe_done`。

`turn_cancelled` 可能由设备上行 `cancel` 触发，也可能由 `control_probe` 识别到 `停下 / 别说了 / 太吵了` 等停止短句触发。停止短句触发时，`reason` 为 `stop_text`，`data.user_text` 带 ASR 文本。

流式 ASR 进展也通过 `event` 下发：

```json
{
  "type": "event",
  "event": "asr_partial",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "stream_id": "stream_001",
  "trace_id": "optional-trace-id",
  "data": {
    "user_text": "你好",
    "text": "你好"
  }
}
```

`asr_final` 使用同一结构。LISTENING 状态收到 final transcript 后进入 `Pre-Agent Router -> Agent -> TTS streaming -> reply_text + binary PCM -> turn_done`；THINKING/SPEAKING 忙时只识别短 stop intent，命中后取消当前 turn 并下发 `turn_cancelled(reason=stop_text)`，非 stop 长句只记录并忽略，不排队。

### `reply_text`

Agent 产出可展示句子并进入 TTS 时，Cloud 下发独立文本事件。该事件只驱动文本展示，不代表音频边界，也不要求设备立即启动播放。

```json
{
  "type": "event",
  "event": "reply_text",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "trace_id": "optional-trace-id",
  "data": {
    "kind": "reply",
    "text": "你好，我在。",
    "chunk_index": 0
  }
}
```

### binary PCM 下行音频流

Cloud session active 后，TTS 音频直接通过独立 binary frame 连续下发。设备按 `connect_ack.output_audio_config` 解释每帧 PCM；当前默认输出为 `pcm_s16le / 16000Hz / mono / 16-bit`。

下行 binary frame 不携带 JSON metadata，不与 `reply_text` 一一配对。设备收到首帧 binary PCM 时打开播放输出，后续 frame 直接写入；收到 `turn_done`、`turn_cancelled`、`disconnect` 或本地 `end` 时停止当前播放输出。

### `audio_chunk` + binary PCM（回滚路径）

旧版 one-shot TTS 回滚路径仍保留：`audio_chunk` JSON 后紧跟 binary PCM。新流式主路径不依赖该消息；新设备应优先支持独立 binary PCM。

### `error`

```json
{
  "type": "error",
  "code": "session_not_started",
  "message": "session is not started",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001",
  "turn_id": "turn_001",
  "trace_id": "optional-trace-id"
}
```

常见错误码包括：

- `invalid_connect`
- `expected_connect`
- `device_id_mismatch`
- `unsupported_message_type`
- `invalid_hello`
- `session_not_started`
- `session_id_mismatch`
- `invalid_audio_metadata`
- `audio_binary_missing`
- `voice_pipeline_busy`
- `invalid_cancel`
- `turn_id_mismatch`
- `invalid_end`
- `asr_failed`
- `asr_provider_busy`
- `agent_failed`
- `tts_failed`
- `tts_provider_busy`
- `audio_normalize_failed`
- `internal_error`

### `disconnect`

```json
{
  "type": "disconnect",
  "reason": "session_replaced",
  "device_id": "device_aabbccddeeff",
  "session_id": "sess_001"
}
```

Cloud 主动流式超时时只发送一帧 `disconnect` 后关闭连接，不再补发 `session_ended`：

- `audio_stream_idle_timeout`：active stream 45 秒没有收到音频 frame。
- `asr_text_timeout`：active stream 120 秒内没有产出 final transcript。

## 状态语义

```text
connected
  -> connect accepted
  -> hello creates active session
  -> audio_stream_start creates upstream audio stream
  -> server-side endpoint creates one voice turn
  -> asr_final creates one voice turn
  -> reply_text + binary PCM stream + event turn_done
  -> next server-side endpoint in the same stream, or cancel/end
```

- `connect` 只确认连接身份和音频能力，不等同于 AI session 开始。
- `hello` 创建 active session，并可能触发冷启动问候。
- `audio` 只在 active session 内有效。
- `audio_stream_start` 创建当前上行音频流；Cloud 通过 server-side endpointing 主动切分 ASR turn。
- `audio_stream_end` 是显式结束 stream 的回滚/收口消息，不是连续流主路径每轮必发消息。
- 下行音频按 `connect_ack.output_audio_config` 连续发送 binary PCM；`reply_text` 只承载文本展示语义。
- `audio_chunk` 仅作为旧 one-shot TTS 回滚路径保留。
- `cancel` 取消当前 voice job，session 保持可用。
- `end` 结束 active session。
- 同一 `device_id` 新连接创建成功后，旧连接会被替换。

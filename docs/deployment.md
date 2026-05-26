# 部署说明

部署目标是启动 `cloud_new.app.server`，对外提供 `ai-session-ws/1` WebSocket gateway。

## 启动

```bash
python -m cloud_new.app.server
```

常用环境变量：

| 变量 | 说明 |
|---|---|
| `CLOUD_NEW_HOST` | 监听地址，默认 `0.0.0.0` |
| `CLOUD_NEW_PORT` | WebSocket 端口，默认 `8765` |
| `CLOUD_NEW_IDLE_TIMEOUT_S` | `input_audio_idle_timeout` 默认 45 秒；`0/none/off/false` 表示关闭 |

## 协议检查

- 第一帧必须是 `session_start`。
- `protocol_version` 必须是 `ai-session-ws/1`。
- `client_id`、`input_media_config`、`output_media_config` 必须完整合法。
- `session_start_ack` 后才能上传 binary input audio。
- active 后旧协议 JSON 会触发 `unsupported_message_type + session_close(protocol_error)`。

## 排障

### 建连后立即关闭

- 检查第一帧是否是 JSON object。
- 检查 `type == "session_start"`。
- 检查 `client_id` 是否非空。
- 检查媒体配置是否符合 [protocol.md](protocol.md)。
- 非法首帧的 `session_close(protocol_error)` 可不带 `session_id`。

### 上传音频后没有输出

- 检查是否已经收到 `session_start_ack.accepted=true`。
- 检查 binary input audio 是否符合 `input_media_config`。
- 检查 ASR / Agent / TTS provider 是否可用。
- no-final、empty transcript、noise transcript 不会产生 `turn_new/turn_done`，session 会保持 active。
- 如果收到 `server_busy`，它是 session-scope retryable error，不代表 session 已关闭。

### Timeout

- `input_audio_idle_timeout`：active 后长期没有收到 binary input audio，默认 45 秒。BOOT 后长期无 WakeNet 时这是正常收口。
- `no_voice_timeout`：input stream 长期没有有效人声 final，默认 45 秒。
- post-session `session_close` 必须带 `session_id`。

## 安全边界

不要把真实 API key、cookie、token、签名 URL、provider 私有 endpoint、堆栈和模型路径写入日志、文档或测试记录。

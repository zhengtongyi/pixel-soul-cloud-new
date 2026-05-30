# Pixel Soul Cloud New PRD

## 目标

云端 gateway 作为 ESP32-S3 设备与 ASR/Agent/TTS provider 之间的实时语音会话服务。当前外部协议只支持 `ai-session-ws/1`。

## 当前主路径

```text
session_start
  -> session_start_ack
  -> wake_start(optional)
  -> binary input audio
  -> turn_new
  -> output_text
  -> binary output audio
  -> turn_done
  -> session_close
```

## 必须满足

- 第一帧必须是 `session_start`。
- `client_id` 缺失或非法返回 `invalid_session_start`。
- 媒体配置缺失、结构非法或字段不支持返回 `invalid_media_config`。
- session active 后直接接收 binary input audio。
- 云端可在送入 ASR 前对上行 PCM 做 FFmpeg input audio enhancement；当前默认由设备侧 VAD 停止上行 PCM，Cloud 在 500ms audio gap 后触发 ASR final。增强失败时 ASR 必须 bypass 原始 PCM，不能影响 session。
- `turn_id` 由 Server 在 `turn_new` 中分配。
- `output_text` 是顶层 JSON 消息，音频输出是独立 binary PCM。
- no-final、empty transcript、noise transcript 不创建 turn，不发送 `turn_done`。
- 新 `turn_new` 替换旧 output context。
- `server_busy` 是 `retryable=true`、`scope=session`，不默认关闭 session。
- timeout 统一通过 `session_close` 收口。

## 非目标

- 本轮不修改设备侧实现。
- 本轮不调整 ASR/TTS/Agent provider 结构。
- 本轮不新增 ADR。
- 旧 `connect/hello/audio/audio_stream_start/audio_stream_end/cancel/end/reply_text/ping/pong` 不再作为当前协议兼容入口。

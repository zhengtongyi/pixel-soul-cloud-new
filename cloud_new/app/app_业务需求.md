# app 业务需求

`cloud_new.app` 是当前 `ai-session-ws/1` WebSocket gateway 的业务入口。当前对外协议只保留 `session_start -> session_start_ack -> wake_start(optional) -> binary PCM -> turn_new -> output_text -> binary PCM -> turn_done -> session_close`。

## 业务目标

- 只接受 `ai-session-ws/1` 的 `session_start` 作为第一帧。
- 按外部 `client_id` 管理连接，内部可继续映射为 `device_id`。
- session active 后直接接收 binary input audio，不再要求显式 stream 控制 JSON。
- `wake_start(cold_start_warmup=true)` 成功建立 voice job 后创建 `wake_greeting` turn，下发问候文本和音频；缺省或 `false` 时只记录唤醒通知。
- hard-mute 窗口之外，上行 `pcm_s16le` 经 FFmpeg input audio enhancer 后送入 ASR；增强失败时 ASR bypass 使用原始 PCM。Cloud 默认不启用 server-side VAD/RMS，改由设备侧 VAD 在 endpoint 后停止上行 PCM。
- 对通过 echo guard 的有效 ASR final 创建 Server-owned `turn_id`，并下发 `turn_new`。
- ASR final 先做本地明确控制短句路由；疑似控制长文本通过专用 `clients.llm_client` 做非流式分类，失败时回退正常 Agent streaming。
- 下行文本使用顶层 `output_text`，音频使用独立 binary PCM。
- 只在成功创建 active output context 后发送 `turn_done`。
- 当前 output 首次下发后的 3 秒内丢弃上行 PCM，不进入 ASR，也不识别停止词。
- 通过 `session_close` 统一 timeout、client request、protocol error 和 server shutdown 收口。

## 非当前协议

旧 `connect`、`hello`、`audio`、`audio_stream_start`、`audio_stream_end`、`cancel`、`end`、`reply_text`、应用层 JSON `ping/pong` 等不是当前主路径。active session 后收到旧 JSON 消息，返回 `unsupported_message_type`，随后 `session_close(reason="protocol_error", session_id=...)` 并关闭 WebSocket。

## 错误与 Timeout

| 场景 | 对外行为 |
|---|---|
| 缺少 `client_id`、空 `client_id` 或非字符串 `client_id` | `invalid_session_start` |
| 媒体配置缺失、结构非法或字段不支持 | `invalid_media_config` |
| active 后旧消息 | `unsupported_message_type` + `session_close(protocol_error)` |
| 45 秒未成功进入 Agent/voice job | `session_close(input_audio_idle_timeout)`，正常收口 |
| 上行 PCM 断流 200ms | 手动调用 ASR `finish(input_audio_gap_timeout)`，不直接关闭 session |
| Server 忙 | `error(code="server_busy", retryable=true, scope="session")`，不默认关闭 session |

pre-session protocol error 的 `session_close(protocol_error)` 可不带 `session_id`；post-session close 必须带当前 `session_id`。

## 无有效输入

no-final、empty transcript、noise transcript、可忽略 ASR error 不产生 `turn_new`，也不发送 `turn_done`。Server 只重置 ASR/endpoint 状态并保持 session active，后续 PCM 仍可形成新 turn。

## 控制意图

明确控制短句由本地路由执行，不进入 Agent/TTS。疑似控制但不确定的自然语言文本先调用内部 `ControlIntentClassifier`；分类为 control 时执行本地控制，分类为 normal/uncertain 或 classifier 失败时继续原 Agent streaming 链路。

`ControlIntentClassifier` 使用专用 `cloud_new.clients.llm_client` 发起 OpenAI Chat Completions 格式非流式请求，不复用正常 `AgentClient`，不发送主 `agent_session_key`。`stop_output`、`volume_up/down` 命中时收口为 `turn_done`；`end_session` 命中时发送 `session_close(client_request)`。本轮不新增 `event/device_control`、`control_suggestion` 等外部 frame。

## 播放回声防打断

为了避免设备播放 TTS 时被自身扬声器回声打断，Cloud 在 output active 后做两层保护：

- 首次成功发送 `output_text` 或 binary PCM 后 3 秒内，所有上行 binary PCM 直接丢弃，不创建 ASR session、不跑 endpoint，也不识别 `stop`。
- 3 秒后恢复 ASR。ASR final 先走本地 exact 控制路由；普通文本如果归一化后有效显示字符数 `<= 2`，或与最近下发 TTS 文本的 `LCS(asr, tts) / len(asr) >= 0.85`，则视为回声并忽略；3 个有效字符及以上允许进入新 turn。
- 当前 turn 正在 voice worker / output active 期间，45 秒 session idle timer 暂停，避免长回复播放中被输入超时关闭 session。
- 当前 turn 正常 `turn_done` 后，播放期间创建的 input stream 会被关闭；下一轮用户 PCM 到达时重新创建干净的输入窗口。

被 echo guard 忽略的文本不产生 `turn_new/turn_done/error`，session 保持 active。

## 输入音频增强

生产 gateway 默认通过 `PIXEL_SOUL_INPUT_ENHANCER_PROVIDER=ffmpeg` 启用输入增强；可显式设为 `off` 关闭。默认 filter chain 为 `speechnorm=e=6.0:c=2.0:r=0.0005:f=0.0005:t=0.005,alimiter=limit=0.707:level=0`，用于把偏低语音拉到更易识别范围并把峰值限制在约 `-3 dBFS`。`PIXEL_SOUL_INPUT_ENHANCER_ENABLE_AFFTDN=true` 时在链路前追加 `afftdn=nr=8:nf=-45` 做 FFT 降噪。

enhancer 只处理 `pcm_s16le / mono / 16-bit`。FFmpeg 不存在、进程失败或输入格式不支持时，Cloud 必须继续使用原始 PCM，不能因此关闭 session。

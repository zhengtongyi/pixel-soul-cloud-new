# app 设计开发说明

本文记录 `cloud_new.app` 当前实现。协议以 `docs/protocol.md` 的 `ai-session-ws/1` 为准。

## 模块

| 文件 | 设计职责 |
|---|---|
| `server.py` | WebSocket transport adapter，负责 text/binary frame 读取、JSON decode、pre-session protocol error。 |
| `gateway.py` | 只读取第一帧 `session_start`，校验版本、`client_id` 和媒体配置，创建/替换 `DeviceSession`。 |
| `device_session.py` | 单连接 owner，维护 active session、input stream、turn/output context、timeout、error 和下行帧。 |
| `factory.py` | 组装 ASR/Agent/TTS provider client、专用 LLM client、VoicePipeline、ControlIntentClassifier、Gateway。 |
| `audio/input_enhancer.py` | 用持久 FFmpeg 子进程增强上行 PCM；失败时 bypass。 |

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
5. JSON 只处理 `wake_start`、`turn_terminate` 和 `session_close`；`wake_start(cold_start_warmup=true)` 会在 voice worker 空闲时入队 `wake_greeting` turn。
6. output hard-mute 窗口内的 binary frame 直接丢弃。
7. 其他 binary frame 经 input audio enhancer 后进入 streaming ASR session；当前默认不启用 Cloud endpoint detector。
8. 设备侧 VAD 在一句话结束时停止上行 PCM；Cloud 在 300ms 无新 PCM 后调用 ASR `finish(input_audio_gap_timeout)`。

active 后收到其他 JSON type 时，返回 `unsupported_message_type`，随后 `session_close(reason="protocol_error", session_id=...)` 并关闭连接。

## Turn / Output Context

- ASR final 文本先进入 `ControlIntentClassifier`；未分类为控制类的文本再经过 output echo guard。
- 未被 echo guard 忽略的 ASR final，或 `cold_start_warmup=true` 的 wake greeting，才生成新的 `turn_id` 并发送 `turn_new`。
- 分类通过且未被 echo guard 忽略后发送 `turn_new`；控制类不进入 Agent/TTS，`normal` 或分类失败时进入正常 Agent streaming。
- 如果旧 turn 正在输出，新 turn 会替换旧 output context。
- 旧 turn 的迟到 `output_text`、binary PCM、`turn_done` 会因 `turn_id` 不再匹配而丢弃。
- `turn_done` 只允许由仍然 active 的当前 turn 发送。
- no-final、empty、noise、可忽略 ASR error 不发送 `turn_new/turn_done`。
- 当前 turn 首次成功下发 `output_text` 或 binary PCM 后，`DeviceSession` 记录 output start，并关闭现有 input stream。
- output start 后 1.5 秒内，binary input 不进入 ASR；1.5 秒后 ASR final 先跑 control classifier，再对普通文本做 short-text / short-filler / LCS echo guard。
- voice worker 正在处理当前 turn，或当前 turn 已开始 output 但尚未 `turn_done` 时，45 秒 session idle timer 暂停；recv loop 使用短轮询保持可打断。
- 若播放期间的回声/静音 PCM 创建了 input stream，当前 turn 正常 `turn_done` 后会关闭该 stream，避免把播放期空输入状态带入下一轮 listening。
- `turn_terminate(reason="key_click")` 只在 `session_id/turn_id` 匹配当前 active turn 时生效：复用 voice job cancellation，关闭残留 input stream，清理 output context 和 hard-mute，重启 listening idle timer，再发送 `turn_terminate_ack(accepted=true)`。
- `turn_terminate` 无 active turn 或 `turn_id` 不匹配时只返回 `turn_terminate_ack(accepted=false)`；非法 payload 返回 `invalid_turn_terminate`。这些场景都保持 session active。

## Input Audio Enhancer

- `factory.py` 给生产 `DeviceSession` 注入 `create_input_audio_enhancer()`；直接构造的单测 session 可按需注入 fake/bypass。
- 默认 provider 为 `ffmpeg`，可用 `PIXEL_SOUL_INPUT_ENHANCER_PROVIDER=off` 关闭。
- 默认 FFmpeg chain 为 `speechnorm + alimiter`，可通过 `PIXEL_SOUL_INPUT_ENHANCER_ENABLE_AFFTDN=true` 前置 `afftdn` FFT 降噪。
- enhancer 接收原始 `pcm_s16le / mono / 16-bit` streaming PCM，输出仍为同规格 PCM。
- `bytes_received` 记录原始字节数；ASR 使用增强后的 PCM。Cloud endpoint detector 默认关闭，显式启用时才使用原始 PCM 做服务端端点实验。
- enhancer 内部失败时返回原始 PCM bypass；`DeviceSession` 对非预期 enhancer 异常也会 bypass 原始 PCM 并保持 session active。

## Pre-Agent Route

- `pre_agent_router` 不再参与运行链路。
- `ControlIntentClassifier` 对所有非空 ASR final 做四类分类：`normal`、`stop_output`、`end_session`、`control`。
- `control` 通过 `control_action` 区分 `volume_up`、`volume_down`、`pause`、`next`、`previous`。
- `ControlIntentClassifier` 默认本地 MiniLM 优先；低置信 `<0.75` 或模型错误时直接按 `normal` 进入 Agent。LLM fallback 仅在显式配置时启用。
- classifier 不复用正常 `AgentClient`，也不发送正常 Agent 的 `agent_session_key` 或 Hermes session header。
- classifier 返回 control 时由 `DeviceSession` 执行本地控制；返回 normal/uncertain、非法 JSON、timeout 或 provider error 时继续正常 Agent/TTS。
- 语音 `stop_output` 默认关闭，命中时由 `DeviceSession` 在创建 `turn_new` 前忽略本段输入；`PIXEL_SOUL_ENABLE_VOICE_STOP_OUTPUT=true` 时才恢复旧的 `turn_done` 收口。
- 命中 `volume_up/down` 等设备反控时只发送当前 turn 的 `turn_done`，不新增外部控制帧；`end_session` 发送 `session_close(client_request)`。

## Timeout

| 内部条件 | 对外 reason | 默认 |
|---|---|---|
| 45 秒未成功进入 Agent/voice job | `input_audio_idle_timeout` | 45 秒 |
| 上行 PCM 断流 | ASR `finish(input_audio_gap_timeout)` | 300ms |
| protocol error | `protocol_error` | 不适用 |

BOOT 后长期没有 WakeNet 导致 `input_audio_idle_timeout` 是正常收口。

## Error

`_send_error()` 会输出稳定公开错误：

- busy 类 provider / pipeline 错误映射为 `server_busy`。
- `server_busy` 使用 `retryable=true`、`scope=session`，不默认关闭 session。
- 协议错误使用 `retryable=false`、`scope=connection`。
- provider 内部路径、真实 endpoint、token、cookie、堆栈不得下发。

# VoicePipeline 业务需求

## 1. 定位

`VoicePipeline` 是 Cloud 语音业务的一轮 ASR、Agent stream、句级非流式 TTS 和音频归一化编排模块，负责把设备上行音频或已识别文本转换成设备可播放的 `PipelineAudioChunk`。

它负责：

- 调用 ASR provider，把设备上行音频转成文本。
- 调用 Agent streaming provider，消费 `delta / done` 事件。
- 按 `min_sentence_chars`、完整句标点、`max_sentence_chars` 上限和 Agent done 做句子切分。
- 每句 TTS 产出首段有效 PCM 前，通知上层发送一次 `reply_text`。
- 调用 `TtsClient.synthesize()` 为每个短句生成完整 provider 音频；后续短句允许提前提交 TTS task 做预取。
- 对 provider 音频使用 `normalize_tts_audio()` 做 one-shot 归一化。
- 按 `chunk_index` 顺序将每个短句的归一化 PCM 生成下发 chunk；云端不再做 TTS 内部流式分片或 200ms 聚合。
- 生成 `PipelineAudioChunk` 并交给上层 `send_chunk`。

它不负责：

- WebSocket 连接和 frame 收发。
- 设备 JSON 协议和下行 binary frame 协议。
- `session_start / wake_start / session_close` 状态机。
- server-side endpointing 和 active upstream stream 生命周期。
- `session_id / turn_id / agent_session_key` 生成。
- 控制意图 LLM 分类请求和本地控制执行。
- `input_audio_idle_timeout`。
- 真实设备下行 `output_text`、`turn_done`、`session_close` 或 binary frame 发送。

主链路：

```text
DeviceSession
  -> VoicePipeline.transcribe_audio(audio)
  -> ControlIntentClassifier for every non-empty ASR final text
  -> VoicePipeline.run_text_turn(...)
  -> Agent stream delta/done
  -> sentence ready
  -> TtsClient.synthesize(sentence)
  -> normalize_tts_audio()
  -> send_reply_text(text) before first valid PCM
  -> send normalized PCM chunk
  -> send_chunk(PipelineAudioChunk)
  -> DeviceSession sends audio to device
```

模块级业务流程图：

```text
+-------------------------------+
| DeviceSession                 |
| 收到设备音频或已识别文本        |
+---------------+---------------+
                |
                v
+-------------------------------+
| VoicePipeline.transcribe_audio |
| 调用 ASR provider 转文本        |
+---------------+---------------+
                |
                v
+-------------------------------+
| ASR 文本有效?                  |
+-------+---------------+-------+
        |               |
        | 否            | 是
        v               v
+----------------+   +-------------------------------+
| PipelineError  |   | ControlIntentClassifier       |
| 空文本 / 噪声   |   | 进入 Agent 前控制路由          |
+----------------+   +---------------+---------------+
                                    |
                                    v
                    +-------------------------------+
                    | 控制路由结果                   |
                    +-------+---------------+-------+
                            |               |
                            | 控制意图       | normal
                            v               v
              +---------------------+   +-------------------------------+
              | app 层处理控制语义   |   | VoicePipeline.run_text_turn  |
              | 不进入 Agent/TTS     |   | 消费 Agent stream             |
              +---------------------+   +---------------+---------------+
                                                      |
                                                      v
                                      +-------------------------------+
                                      | Agent event: delta / done      |
                                      | 标点、长度上限或 done 触发 ready |
                                      +---------------+---------------+
                                                      |
                                                      v
                                      +-------------------------------+
                                      | TTS 有效 PCM 前                |
                                      | send_reply_text(sentence)      |
                                      +---------------+---------------+
                                                      |
                                                      v
                                      +-------------------------------+
                                      | TtsClient.synthesize           |
                                      | 生成 provider 短句完整音频      |
                                      +---------------+---------------+
                                                      |
                                                      v
                                      +-------------------------------+
                                      | normalize_tts_audio            |
                                      | 归一化 / 重采样为设备 PCM      |
                                      +---------------+---------------+
                                                      |
                                                      v
                                      +-------------------------------+
                                      | PCM 有效?                      |
                                      +-------+---------------+-------+
                                              |               |
                                              | 否            | 是
                                              v               v
                                      +---------------+   +-------------------------------+
                                      | PipelineError |   | send_chunk                    |
                                      | normalize 失败 |   | PipelineAudioChunk            |
                                      +---------------+   +---------------+---------------+
                                                              |
                                                              v
                                                      +-------------------------------+
                                                      | DeviceSession                 |
                                                      | 下发设备音频                   |
                                                      +-------------------------------+
```

职责边界图：

```text
+-------------------------+        +-------------------------+
| DeviceSession           |        | Provider clients        |
| WebSocket / session     |        | ASR / Agent / TTS       |
| turn / timeout / events |        | provider protocol       |
+-----------+-------------+        +------------+------------+
            |                                   ^
            | AudioTurnInput / user_text        |
            v                                   | AsrRequest
+-------------------------+                     | AgentRequest
| VoicePipeline           +---------------------+ TtsRequest
| ASR / Agent stream      |
| sentence / TTS synthesize|
| orchestration           |
+-----------+-------------+
            |
            | TTS audio ref
            v
+-------------------------+
| cloud_new.audio         |
| normalize_tts_audio     |
| normalize_tts_audio     |
+-----------+-------------+
            |
            | NormalizedAudio
            v
+-------------------------+
| VoicePipeline           |
| PipelineAudioChunk      |
| reply_text callback     |
+-----------+-------------+
            |
            v
+-------------------------+
| Device                  |
| ai-session JSON / binary|
| audio playback          |
+-------------------------+
```

## 2. ASR

`transcribe_audio(audio)` 负责把一段设备音频转为可进入控制路由或 Agent 的文本。

规则：

- 输入为 `AudioTurnInput`。
- `AudioTurnInput.upload` 必须包含音频格式、采样率、声道、位深、实际字节数和时长等元数据。
- `VoicePipeline` 使用 `AudioUploadInfo` 构造 `AsrAudioMetadata`。
- ASR 返回文本会先 `strip()`。
- ASR 空文本抛 `PipelineError(code="audio_empty_transcript")`。
- ASR 把咳嗽、语气声、单个 ASCII 字母等噪声误识别为文本时，抛 `PipelineError(code="audio_noise_transcript")`。
- `stop / cancel / 停下` 等实时停止词不能被噪声过滤误杀。
- ASR provider busy 保留 `asr_provider_busy`。

## 3. Pre-Agent Router 边界

`pre_agent_router` 已不再参与运行链路。`DeviceSession` 在拿到非空 ASR final 后统一调用 `ControlIntentClassifier`。

它识别：

- `empty`：空文本，不进入 Agent。
- `stop`：明确停止/取消短句。
- `end_session`：明确结束会话短句。
- `device_action`：明确设备动作短句，只返回内部 action hint。
- `normal`：普通用户输入，继续进入 Agent。

规则：

- 本地控制分类由 MiniLM 分类头给出，低置信 `<0.75` 直接按 `normal` 进入 Agent。
- 设备反向控制类使用更保守的本地阈值 `0.85`；短 ASR 错字或短噪声命中 hard negative 时直接按 `normal`。
- 所有非空 ASR final 文本都进入 `ControlIntentClassifier`，不再依赖 trigger lexicon。
- “能不能停下”“请你别说了”“请把音量调大一点”等复杂文本由 classifier 判定；分类失败时继续进入 Agent。
- `agent_hint` 只作为本轮轻量提示传给 Agent，不在 pipeline 内保存长期偏好。
- `VoicePipeline.run_text_turn()` 接收上层传入的 `agent_hint`，但不自行判断控制意图。

`ControlIntentClassifier` 不属于 `VoicePipeline` 主链路。它由 `DeviceSession` 调用，默认先用本地 MiniLM 分类；低置信 `<0.75`、设备反控低于 `0.85`、短 ASR 错字或模型错误时直接返回 `normal`，交给 Agent。LLM fallback 仅在显式配置时启用。分类结果只给 app 层解析，不进入 sentence split、`output_text` 或 TTS。语音 `stop_output` 默认只作为分类结果被忽略；KEY `turn_terminate` 是播放期打断主路径。

## 4. Agent streaming / TTS synthesize

`run_text_turn(..., send_chunk)` 负责把有效用户文本转换为一轮回复音频。

规则：

- `AgentRequest` 必须携带 `device_id / session_id / turn_id / agent_session_key / trace_id`。
- `agent_session_key` 只传给 Agent provider，不能进入 `PipelineAudioChunk`，也不能下发设备。
- `AgentRequest.agent_hint` 会合并业务 hint 和短句输出约束。
- Agent `delta` 到来后追加到句子 buffer。
- 自然停顿标点 `。！？!?；，,` 在累计文本达到 `min_sentence_chars` 后触发句子 ready。
- 累计文本不足 `min_sentence_chars` 时，即使命中完整句标点，也继续合并后续文本，避免频繁 TTS 破坏连贯性。
- 逗号、顿号、冒号、英文分号和小数点不触发 TTS，避免短回复和天气数值被切碎。
- 未遇到完整句标点但累计达到 `max_sentence_chars` 时，必须强制切分并进入 TTS。
- 默认目标是每个 TTS 文本尽量落在 `10~25` 字；Agent `done` 产生的尾包允许小于 `10` 字。
- Agent `done` 时 flush 剩余可播文本。
- 每句调用 `TtsClient.synthesize()`；默认最多预取 `3` 个未下发短句，TTS 并发默认 `1`，避免 8GB 显存环境下并发 OOM。
- TTS request 使用 `TtsOutputConfig(mode="bytes", preferred_format="raw")`。
- TTS provider 返回完整短句音频后，通过 `normalize_tts_audio()` 转为设备 PCM。
- 每句有效 PCM 发送前，先调用一次 `send_reply_text(sentence, kind, chunk_index)`。
- 后句可以提前合成，但必须按 `chunk_index` 顺序发送，不能乱序播放。
- 每个短句生成一个 `PipelineAudioChunk` 并调用 `send_chunk`；云端不再按 provider 内部分片或固定时长重切 PCM。
- 如果 TTS 失败、取消或没有有效 PCM，不发送该句 `reply_text`。
- 没有任何可合成文本时，抛 `PipelineError(code="agent_empty_reply")`。
- TTS provider busy 保留 `tts_provider_busy`。
- 其他 TTS provider 错误映射为 `tts_failed`。
- 音频归一化失败映射为 `audio_normalize_failed`。

当前 Agent 输出约束：

```text
请使用自然、连贯、完整的中文口语回答，避免换行、列表、Markdown、emoji、英文缩写和复杂符号。
使用 。！？!?； 断句。
每句话尽可能保持十到二十五个字；如果文本较长，请拆成多句，不要省略必要内容。
仅使用3500常用汉字、常见口语地名设备字和常见标点。
数字请改用中文数字表达。
不要输出表情符号、英文、阿拉伯数字和生僻字。
```

## 5. TTS 音频归一化

`normalize_tts_audio(audio_ref)` 把 provider TTS 输出转换成设备 PCM。

规则：

- 如果 provider 输出 `pcm / pcm_s16le / s16le / raw`：
  - 默认来源采样率为 provider 返回值，缺省为 `32000`。
  - 默认来源声道为 provider 返回值，缺省为 `1`。
  - 如果来源格式、采样率、声道、增益已经匹配目标设备格式，则直接包装为目标 PCM。
  - 如果不匹配，则使用 FFmpeg/libsoxr 一次性重采样为目标 PCM。
- 如果 provider 输出非 raw 格式：
  - 每个完整 `TtsAudioRef` 独立调用 `normalize_tts_audio()`。
- provider 返回空音频或空 PCM 时，最终抛 `PipelineError(code="audio_normalize_failed")`。

## 6. wake greeting

`run_wake_turn(..., send_chunk)` 复用 `run_text_turn()`；当 `DeviceSession` 由 `wake_start(cold_start_warmup=true)` 触发时，会传入 server-owned `turn_id`，对外仍走标准 `turn_new -> output_text -> binary PCM -> turn_done`：

- `user_text` 使用 `VoicePipelineConfig.warmup_user_text`。
- `kind` 固定为 `wake_greeting`。
- `agent_hint` 要求“用户刚刚唤醒设备，请用一句简短问候回应。”
- 可选 `send_reply_text` 仍按“首段有效 PCM 前发送一次文本”的顺序执行。

## 7. send_chunk 契约

`send_chunk` 是 app 层传入的最小音频发送回调。

规则：

- 参数只允许是 `PipelineAudioChunk`。
- `PipelineAudioChunk` 包含 `kind / text / chunk_index / pcm_bytes / audio_format / sample_rate / channels / bits_per_sample / duration_ms`。
- 同一句 TTS synthesize 生成一个相同 `chunk_index` 的 `PipelineAudioChunk`，chunk 是该短句完整 provider 音频归一化后的 PCM。
- `PipelineAudioChunk` 不携带 `agent_session_key`。
- `VoicePipeline` 不知道回调内部是否发送 JSON 或 binary。
- `DeviceSession` 负责在回调中检查 session/turn 是否仍有效。
- `send_chunk` 抛异常时，本轮 pipeline 失败。

## 8. cancel 与 timeout 归属

取消是 best-effort：

- `DeviceSession` 调用 `set_cancel_requested(True)`。
- 下一次 `run_text_turn()` 开始时重置 cancel 标志。
- `VoicePipeline` 在 Agent stream 事件后、每句 TTS 前、TTS synthesize 完成后、send 前检查取消标志。
- 取消时会取消尚未下发的 TTS task；已进入 provider 推理的请求不强杀。
- 取消后抛 `PipelineError(code="turn_cancelled")`。

Timeout 不归 `VoicePipeline` 维护：

- `input_audio_idle_timeout` 由 app 层维护。
- 45 秒 session idle timeout 由 `DeviceSession` 维护，对外统一为 `input_audio_idle_timeout`。
- 设备播放/接收 watchdog 由设备侧维护。

这样避免设备、app、pipeline 三处同时清理同一轮状态。

## 9. 测试要求

默认使用 fake ASR / Agent / TTS，不依赖真实 provider。

必须覆盖：

- ASR request 构造。
- 空 transcript。
- 噪声 transcript。
- 控制词不被噪声过滤误杀。
- Agent request 携带短句输出约束。
- 上层 route hint 能合并进 Agent hint。
- Agent delta 按完整句标点和长度上限切句。
- TTS task 可以预取，但输出必须保持 `chunk_index` 顺序。
- Agent done flush。
- `reply_text` 在该句首段有效 PCM 前发送一次。
- TTS 使用 `synthesize()`，输出 preferred format 为 `raw`。
- TTS raw PCM one-shot 归一化。
- 每个短句的归一化 PCM 下发一次，不做 200ms 聚合。
- TTS provider busy / ASR provider busy 错误码保留。
- ASR / Agent / TTS provider error 映射。
- normalize 失败。
- wake greeting。
- cancel requested。
- `agent_session_key` 不出现在 `PipelineAudioChunk`。

真实 provider 可用性必须单独 smoke，不用 fake 结果替代。

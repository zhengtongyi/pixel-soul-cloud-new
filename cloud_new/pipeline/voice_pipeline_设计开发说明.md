# VoicePipeline 设计开发说明

## 1. 文件边界

`cloud_new/pipeline` 当前由以下文件组成：

```text
cloud_new/pipeline/voice_pipeline.py
cloud_new/pipeline/control_intent_classifier.py
cloud_new/pipeline/control_intent_classifier.py
cloud_new/pipeline/types.py
cloud_new/pipeline/events.py
cloud_new/pipeline/__init__.py
```

职责划分：

- `voice_pipeline.py`：ASR -> Agent stream -> 句子切分 -> TTS synthesize -> PCM chunk 的核心编排。
- `control_intent_classifier.py`：对所有非空 ASR final 做四类控制意图分类，本地 MiniLM 优先，低置信 `<0.75` 直接按 `normal` 进入 Agent；LLM fallback 仅显式配置时启用。
- `types.py`：pipeline 与 app 层共享的 session、turn、audio 输入和 ID 派生类型。
- `events.py`：轻量 session/error event 数据结构。
- `__init__.py`：导出 pipeline 对外使用的类型和函数。

`voice_pipeline.py` 不直接发送设备协议消息；它只通过回调把文本和 PCM 交给上层。

文件关系图：

```text
+----------------------------+
| app.DeviceSession          |
| session / WebSocket        |
| timeout / turn state       |
+------+------+--------------+
       |      |
       |      v
       |  +----------------------------+
       |  | control_intent_classifier  |
       |  | MiniLM / optional LLM      |
       |  +----------------------------+
       |              |
       |              v
       |  +----------------------------+
       |  | control_intent_classifier  |
       |  | clients.llm_client.complete|
       |  +----------------------------+
       |
       v
+----------------------------+
| voice_pipeline.py          |
| ASR -> Agent stream        |
| sentence -> TTS -> PCM     |
+------+------+------+------+
       |      |      |
       |      |      v
       |      |  +----------------------------+
       |      |  | clients.tts_client         |
       |      |  | TTS synthesize provider     |
       |      |  +----------------------------+
       |      |
       |      v
       |  +----------------------------+
       |  | clients.agent_client       |
       |  | Agent stream provider      |
       |  +----------------------------+
       |
       v
+----------------------------+        +----------------------------+
| clients.asr_client         |        | cloud_new.audio            |
| ASR provider               |        | normalize / resample       |
+----------------------------+        +----------------------------+

+----------------------------+        +----------------------------+
| types.py                   |        | events.py                  |
| AudioTurnInput / ID 派生    |        | SessionEvent / ErrorEvent  |
+----------------------------+        +----------------------------+
```

## 2. 公开类型与回调接口

### `VoicePipelineConfig`

```python
@dataclass(frozen=True)
class VoicePipelineConfig:
    target_audio_format: str = "pcm_s16le"
    target_sample_rate: int = 16000
    target_channels: int = 1
    target_gain_db: int = 0
    min_sentence_chars: int = 10
    max_sentence_chars: int = 25
    tts_prefetch_queue_size: int = 3
    tts_concurrency: int = 1
    warmup_user_text: str = "用户已唤醒，请给一句简短问候。"
```

说明：

- `target_*` 是设备输出 PCM 约束，必须和固件播放格式保持一致。
- `min_sentence_chars` 是标点触发 TTS 的最小合并阈值，默认 `10`，用于减少过短文本频繁请求 TTS。
- `max_sentence_chars` 是单个 `reply_text` / TTS request 的硬上限；未遇到完整句标点时，达到该长度也必须 flush。
- 默认切句目标是 `10~25` 字；Agent done 的尾包允许小于 `10` 字。
- `tts_prefetch_queue_size` 是未下发 TTS task 的最大预取窗口，默认 `3`。
- `tts_concurrency` 是同一 turn 内 TTS synthesize 并发数，默认 `1`，避免本地 8GB 显存环境抢占。
- TTS raw one-shot 输出会经 `normalize_tts_audio()` 转为设备 PCM。

### `PipelineAudioChunk`

```python
@dataclass(frozen=True)
class PipelineAudioChunk:
    kind: str
    text: str
    chunk_index: int
    pcm_bytes: bytes
    audio_format: str
    sample_rate: int
    channels: int
    bits_per_sample: int
    duration_ms: int | None = None
```

说明：

- `PipelineAudioChunk` 是 pipeline 交给 app 层的最小可播放音频单元。
- `text` 是该段 PCM 对应的句子文本。
- `chunk_index` 是句子序号，从一开始递增。
- 同一句 TTS synthesize 产生一个相同 `chunk_index` 的 PCM chunk；chunk 对应该短句完整 provider 音频归一化后的 PCM。
- `pcm_bytes` 已是设备可播放 PCM。
- 不包含 `agent_session_key`、provider token、cookie、模型路径或设备下行 JSON metadata。

### 回调类型

```python
ChunkSender = Callable[[PipelineAudioChunk], Awaitable[None]]
ReplyTextSender = Callable[..., Awaitable[None]]
```

说明：

- `send_reply_text` 在每句首段有效 PCM 发送前调用一次。
- `send_chunk` 在每句非空归一化 PCM 准备好后调用。
- `VoicePipeline` 不知道这些回调内部如何映射到 WebSocket JSON 或 binary frame。

### `PipelineError`

```python
class PipelineError(Exception):
    code: str
    message: str
```

`DeviceSession` 负责把 `PipelineError.code` 转成稳定设备错误、`output_text`、`turn_done` 或 `session_close`。

## 3. API

### `transcribe_audio()`

```python
async def transcribe_audio(audio: AudioTurnInput) -> str
```

业务流程图：

```text
+----------------------------+
| AudioTurnInput             |
| audio + upload metadata    |
+-------------+--------------+
              |
              v
+----------------------------+
| _build_asr_request         |
| 构造 AsrRequest             |
+-------------+--------------+
              |
              v
+----------------------------+
| asr_client.transcribe      |
| 调用 ASR provider           |
+------+------+--------------+
       |      |
       |      | AsrError
       |      v
       |  +----------------------------+
       |  | 错误映射                   |
       |  | busy -> asr_provider_busy  |
       |  | other -> asr_failed        |
       |  +----------------------------+
       v
+----------------------------+
| trim transcript            |
+-------------+--------------+
              |
              v
+----------------------------+
| transcript 为空?           |
+------+------+--------------+
       |      |
       | 是   | 否
       v      v
+------------------+   +----------------------------+
| PipelineError    |   | 噪声文本?                  |
| audio_empty      |   +------+------+--------------+
+------------------+          |      |
                              | 是   | 否
                              v      v
                    +------------------+   +----------------------------+
                    | PipelineError    |   | 返回有效 transcript        |
                    | audio_noise      |   +----------------------------+
                    +------------------+
```

阶段：

1. 调用 `_build_asr_request(audio)`。
2. 调用 `asr_client.transcribe()`。
3. trim transcript。
4. 过滤空文本。
5. 过滤噪声文本。
6. 返回有效 transcript。

### `run_text_turn()`

```python
async def run_text_turn(
    *,
    device_id: str,
    session_id: str,
    agent_session_key: str,
    user_text: str,
    kind: str,
    send_chunk: ChunkSender,
    send_reply_text: ReplyTextSender | None = None,
    turn_id: str | None = None,
    trace_id: str | None = None,
    agent_hint: str | None = None,
) -> None
```

业务流程图：

```text
+----------------------------+
| 重置 cancel 标志            |
+-------------+--------------+
              |
              v
+----------------------------+
| _build_agent_request       |
| 构造 AgentRequest           |
+-------------+--------------+
              |
              v
+----------------------------+
| agent_client.stream        |
| 消费 Agent stream           |
+------+------+--------------+
       |      |
       |      | AgentClientError
       |      v
       |  +----------------------------+
       |  | PipelineError              |
       |  | agent_failed               |
       |  +----------------------------+
       v
+----------------------------+
| Agent event                |
+------+------+------+-------+
       |      |      |
       |      |      | 未知事件
       |      |      v
       |      |  +----------------------------+
       |      |  | 忽略并继续消费 stream       |
       |      |  +----------------------------+
       |      |
       |      | done
       |      v
       |  +----------------------------+
       |  | _flush_sentence            |
       |  | flush 剩余文本             |
       |  +-------------+--------------+
       |                |
       | delta          v
       v        +----------------------------+
+----------------------------+
| _sentences_from_delta      |
| 按标点和长度上限切句        |
+-------------+--------------+
              |
              v
+----------------------------+
| 产生句子?                  |
+------+------+--------------+
       |      |
       | 否   | 是
       v      v
+-------------+   +----------------------------+
| 继续消费     |   | _stream_sentence_to_pcm    |
| stream       |   | TTS 首段 PCM 前发文本       |
+-------------+   +-------------+--------------+
                               |
                               v
                  +----------------------------+
                  | TTS synthesize -> PCM       |
                  | send_reply_text + chunk    |
                  +-------------+--------------+
                                |
                                v
                  +----------------------------+
                  | 检查 cancel / 继续 stream   |
                  +-------------+--------------+
                                |
                                v
                  +----------------------------+
                  | stream 结束后 chunk 数为 0? |
                  +------+------+--------------+
                         |      |
                         | 是   | 否
                         v      v
                  +------------------+   +----------------------------+
                  | PipelineError    |   | 本轮完成                   |
                  | agent_empty_reply|   +----------------------------+
                  +------------------+
```

阶段：

1. 重置 cancel 标志。
2. 构造 `AgentRequest`。
3. 消费 `agent_client.stream()`。
4. 处理 `delta / done`。
5. 句子 ready 时创建 `_synthesize_sentence_to_pcm()` task，继续消费 Agent stream。
6. TTS task 对 `synthesize()` 输出做 one-shot 归一化。
7. 下发阶段按 `chunk_index` 顺序等待 task 完成。
8. 首个有效 PCM 发送前调用一次 `send_reply_text`，再发送 `PipelineAudioChunk`。
9. 无可播文本时抛 `agent_empty_reply`。

### `run_wake_turn()`

```python
async def run_wake_turn(
    *,
    device_id: str,
    session_id: str,
    agent_session_key: str,
    turn_id: str | None = None,
    trace_id: str | None = None,
    send_chunk: ChunkSender,
    send_reply_text: ReplyTextSender | None = None,
) -> None
```

等价于调用 `run_text_turn()`：

```text
user_text = config.warmup_user_text
kind = "wake_greeting"
agent_hint = "用户刚刚唤醒设备，请用一句简短问候回应。"
```

`DeviceSession` 在 `wake_start(cold_start_warmup=true)` 入队成功后传入 server-owned `turn_id`，因此 wake greeting 对设备仍表现为标准 `turn_new -> output_text -> binary PCM -> turn_done`。

### `set_cancel_requested()`

```python
def set_cancel_requested(cancel_requested: bool = True) -> None
```

只设置本轮取消标志；取消检查由 `run_text_turn()` 和 `_stream_sentence_to_pcm()` 内部多个检查点完成。

## 4. ASR 实现

`_build_asr_request()` 将 app 层音频输入转换为 provider client request：

```text
AudioTurnInput.audio -> AsrRequest.audio_bytes
AudioUploadInfo.audio_format -> AsrAudioMetadata.audio_format
AudioUploadInfo.sample_rate -> AsrAudioMetadata.sample_rate
AudioUploadInfo.channels -> AsrAudioMetadata.channels
AudioUploadInfo.bits_per_sample -> AsrAudioMetadata.bits_per_sample
AudioUploadInfo.duration_ms -> AsrAudioMetadata.duration_ms
AudioUploadInfo.actual_bytes 或 len(audio) -> AsrAudioMetadata.bytes_len
AudioTurnInput.trace_id -> AsrRequest.trace_id
```

噪声文本规则：

- 去掉常见标点和空白后为空：交给空文本逻辑处理。
- `ah / uh / um / hmm / hm / mm / er / eh` 视为噪声。
- 单个 ASCII 字母视为噪声。
- 全部由 `嗯啊呃哦喔唔咳哈哼` 等填充音组成时视为噪声。

错误映射：

| 来源 | PipelineError code |
| --- | --- |
| ASR empty transcript | `audio_empty_transcript` |
| ASR noise transcript | `audio_noise_transcript` |
| ASR busy | `asr_provider_busy` |
| 其他 ASR error | `asr_failed` |
| 非预期异常 | `internal_error` |

## 5. Agent request 与 hint

`_build_agent_request()` 构造：

```text
user_text
AgentRequestMetadata.device_id
AgentRequestMetadata.session_id
AgentRequestMetadata.turn_id
AgentRequestMetadata.agent_session_key
AgentRequestMetadata.trace_id
agent_hint
```

`agent_session_key` 是 Cloud 内部 Agent 会话 key：

- 只进入 `AgentRequestMetadata`。
- 不写入 `PipelineAudioChunk`。
- 不通过 `send_reply_text` 下发。
- 不通过 `send_chunk` 下发。

`_build_agent_hint()` 会把上层传入的 route hint 与短句输出约束合并：

```text
请使用自然、连贯、完整的中文口语回答，避免换行、列表、Markdown、emoji、英文缩写和复杂符号。
使用 。！？!?； 断句。
每句话尽可能保持十到二十五个字；如果文本较长，请拆成多句，不要省略必要内容。
仅使用3500常用汉字、常见口语地名设备字和常见标点，数字请改用中文数字表达。
不要输出表情符号、英文、阿拉伯数字和生僻字。
```

## 6. Agent stream 事件处理

`run_text_turn()` 消费 `agent_client.stream(request)`。

### `delta`

- 记录首个 delta 延迟日志。
- 调用 `_sentences_from_delta(delta, sentence_chars)`。
- 当句子 ready 时，进入 `TTS synthesize -> 有效 PCM 前 reply_text -> PCM`。

### `done`

- 记录 Agent 总耗时、首 token、HTTP TTFB 等诊断日志。
- 调用 `_flush_sentence(sentence_chars)`。
- 如果还有剩余可播文本，则作为最后一句进入 TTS。

未知事件直接忽略。

## 7. 字符与分句规则

当前先合并过短文本，再优先按完整句标点切 TTS，并用长度上限兜底：

```python
_SENTENCE_PUNCTUATION = set("。！？!?；")
```

规则：

- `。！？!?；，,` 在累计文本达到 `min_sentence_chars` 后触发句子 ready。
- 累计文本不足 `min_sentence_chars` 时继续合并，避免过短文本频繁 TTS。
- 逗号、顿号、冒号、英文分号和小数点不切句。
- 未遇到完整句标点但累计达到 `max_sentence_chars` 时，必须强制切分。
- Agent done 会 flush 剩余文本，尾包允许小于 `min_sentence_chars`。
- `_flush_sentence()` 会丢弃空文本和纯标点文本。
- `_is_common_display_char()` 用 AI Footer 字符边界过滤 LLM 输出。
- 常用汉字、ASCII 可显示字符和允许的中文标点可以进入句子 buffer。
- 表情符号、生僻字等不在显示边界内的字符默认丢弃。

相关常量：

- `_SENTENCE_CHARS`：3500 常用汉字和 ASCII 基础字符。
- `_DISPLAY_EXTRA_HANZI`：业务额外允许的地名、设备、口语等汉字。
- `_DISPLAY_EXTRA_CHARS`：额外允许的中文/英文标点。

## 8. TTS synthesize 与音频归一化

`_synthesize_sentence_to_pcm()` 是每句文本到设备 PCM 的准备入口；`run_text_turn()` 负责按顺序下发准备好的 chunk。

业务流程图：

```text
+----------------------------+
| 句子文本                   |
+-------------+--------------+
              |
              v
+----------------------------+
| _build_tts_request         |
| preferred_format = raw     |
+-------------+--------------+
              |
              v
+----------------------------+
| tts_client.synthesize        |
| 获取 provider 短句完整音频     |
+------+------+----------------+
       |      |
       |      | TtsError
       |      v
       |  +----------------------------+
       |  | 错误映射                   |
       |  | busy -> tts_provider_busy  |
       |  | other -> tts_failed        |
       |  +----------------------------+
       v
+----------------------------+
| normalize_tts_audio         |
| one-shot 归一化为设备 PCM    |
+-------------+--------------+
              |
              v
+----------------------------+
| normalized PCM chunk       |
+------+------+--------------+
       |      |
       | 空   | 非空
       v      v
+-------------+   +----------------------------+
| 继续等待下片 |   | 构造 PipelineAudioChunk     |
+-------------+   +-------------+--------------+
                                |
                                v
                  +----------------------------+
                  | send_chunk                 |
                  | 交给 app 层下发             |
                  +-------------+--------------+
                                |
                                v
                  +----------------------------+
                  | 短句音频已发送?             |
                  +------+------+--------------+
                         |      |
                         | 否   | 是
                         v      v
                  +-------------+   +----------------------------+
                  | 继续归一化   |   | pcm_chunks == 0?          |
                  +-------------+   +------+------+--------------+
                                           |      |
                                           | 是   | 否
                                           v      v
                                  +------------------+   +----------------------------+
                                  | PipelineError    |   | TTS synthesize 完成        |
                                  | normalize_failed |   +----------------------------+
                                  +------------------+
```

阶段：

1. 句子 ready 后创建 TTS task，并受 `tts_concurrency` 限制。
2. task 内调用 `_build_tts_request()` 和 `self._tts_client.synthesize(tts_request)`。
3. task 内调用 `normalize_tts_audio()` 做 one-shot 归一化。
4. task 返回该短句对应的 `PipelineAudioChunk` 列表。
5. `run_text_turn()` 按 `chunk_index` 顺序等待 task，首个有效 PCM 前调用一次 `send_reply_text(text, kind, chunk_index)`。
6. 云端不再做 TTS 内部流式分片或 200ms PCM 聚合，播放缓冲交由设备侧处理。
7. 调用 `send_chunk(chunk)`。
8. 记录 TTS synthesize 耗时、PCM chunk 数量和 PCM 字节数。

`_build_tts_request()` 当前输出配置：

```python
TtsOutputConfig(mode="bytes", preferred_format="raw")
```

`normalize_tts_audio()` 处理 raw PCM：

```text
+----------------------------+
| 读取 TtsAudioRef            |
+-------------+--------------+
              |
              v
+----------------------------+
| audio_ref 是否为空?         |
+------+------+--------------+
       |      |
       | 是   | 否
       v      v
+-------------+   +----------------------------+
| return      |   | format 是 raw/pcm?         |
+-------------+   +------+------+--------------+
                         |      |
                         | 否   | 是
                         v      v
          +-------------------------+   +----------------------------+
          | 非 raw fallback         |   | 确定 source_sample_rate    |
          | normalize_tts_audio     |   | 确定 source_channels       |
          +------------+------------+   +-------------+--------------+
                       |                              |
                       v                              v
          +-------------------------+   +----------------------------+
          | yield NormalizedAudio   |   | 目标格式已匹配?            |
          +-------------------------+   +------+------+--------------+
                                               |      |
                                               | 是   | 否
                                               v      v
                                    +------------------+   +----------------------------+
                                    | PCM 直接包装     |   | FFmpeg/libsoxr            |
                                    |                  |   | one-shot 重采样            |
                                    +--------+---------+   +-------------+--------------+
                                             |                         |
                                             v                         v
                                    +------------------------------------------+
                                    | yield NormalizedAudio                    |
                                    +------------------------------------------+
```

`normalize_tts_audio()` 处理 raw PCM：

- 读取 `TtsAudioRef` 判断格式。
- `pcm / pcm_s16le / s16le / raw` 视为 raw PCM。
- 来源采样率缺省为 `32000`。
- 来源声道缺省为 `1`。
- 如果目标格式、采样率、声道和增益已经匹配，则直接包装后输出。
- 如果不匹配，则使用 FFmpeg/libsoxr one-shot 重采样。

`normalize_tts_audio()` 处理非 raw provider 音频：

- 每个完整 `TtsAudioRef` 独立调用 `normalize_tts_audio()`。
- 归一化失败映射为 `audio_normalize_failed`。

当前主路径是 provider 非流式 TTS：

- `VoicePipeline` 调用 `TtsClient.synthesize()`。
- 设备侧播放体验来自 Agent SSE 句子级增量、短句级 TTS synthesize 和有序 TTS task 预取；Cloud 不再做 200ms PCM 聚合。
- `PipelineAudioChunk` 只承载 PCM 与对应文本，是否发 JSON/binary 由 `DeviceSession` 决定。

## 9. ControlIntentClassifier 实现

`route_pre_agent_text(user_text)` 返回 `PreAgentRouteResult`：

```text
+----------------------------+
| user_text                  |
+-------------+--------------+
              |
              v
+----------------------------+
| strip                      |
| 剥离首尾常见标点           |
+-------------+--------------+
              |
              v
+----------------------------+
| route_text 为空?           |
+------+------+--------------+
       |      |
       | 是   | 否
       v      v
+------------------+   +----------------------------+
| empty            |   | 命中 end_session 文本?     |
| 不 call Agent    |   +------+------+--------------+
+------------------+          |      |
                              | 是   | 否
                              v      v
                    +------------------+   +----------------------------+
                    | end_session      |   | 命中 stop 短句且非否定?   |
                    | 不 call Agent    |   +------+------+--------------+
                    +------------------+          |      |
                                                  | 是   | 否
                                                  v      v
                                        +------------------+   +----------------------------+
                                        | stop             |   | 命中 device_action?        |
                                        | 不 call Agent    |   +------+------+--------------+
                                        +------------------+          |      |
                                                                      | 是   | 否
                                                                      v      v
                                                            +------------------+   +----------------------------+
                                                            | device_action    |   | normal                     |
                                                            | 返回 action hint |   | should_call_agent = true   |
                                                            +------------------+   | 可附带 agent_hint          |
                                                                                   +----------------------------+
```

`route_pre_agent_text(user_text)` 返回 `PreAgentRouteResult`：

```python
@dataclass(frozen=True)
class PreAgentRouteResult:
    should_call_agent: bool
    intent_type: str
    user_text: str
    agent_hint: str | None = None
    reason: str | None = None
```

处理顺序：

1. trim 输入文本。
2. 剥离首尾常见标点。
3. 空文本返回 `intent_type="empty"`。
4. 分类为 `stop_output` 时返回控制结果；`DeviceSession` 默认忽略该结果，不进入 Agent/TTS，也不创建 turn。
5. 其他文本返回 `intent_type="normal"`。

stop 判断规则：

- 只剥离整句首尾常见标点。
- 英文控制词使用 casefold。
- 中文短句和中英混合 ASR 文本都由分类器判断，不再依赖 exact/canonical 命中。
- 本地分类对设备反向控制类使用 `0.85` 阈值，并用 hard negative / 短文本保护过滤 `照。`、`白白` 等 ASR 错字和噪声。
- 否定句、长句继续进入 Agent；结束会话和设备动作文本交给 `DeviceSession` 执行。
- 语音 `stop_output` 保留为分类标签，但默认不执行播放终止；KEY `turn_terminate` 是播放期打断主路径。

## 10. types.py

`types.py` 提供 app 层和 pipeline 层共享的数据结构：

```python
@dataclass(frozen=True)
class DeviceSessionInfo:
    device_id: str
    active_session_id: str | None
    current_turn_id: str | None
```

```python
@dataclass(frozen=True)
class SessionStartRequest:
    cold_start_warmup: bool = False
    trace_id: str | None = None
```

```python
@dataclass(frozen=True)
class AudioUploadInfo:
    audio_format: str
    sample_rate: int
    channels: int
    bits_per_sample: int
    actual_bytes: int | None = None
    duration_ms: int | None = None
```

```python
@dataclass(frozen=True)
class AudioTurnInput:
    audio: bytes
    upload: AudioUploadInfo
    trace_id: str | None = None
```

`derive_agent_session_key(device_id, active_session_id)` 使用 `sha256("{device_id}:{active_session_id}")` 派生 Cloud 内部 Agent 会话 key。

规则：

- `device_id` 和 `active_session_id` 必须是非空字符串。
- 派生结果只用于 Cloud 内部 Agent 侧会话关联。
- 不下发设备。

## 11. events.py

`events.py` 当前只定义轻量事件数据结构：

- `SessionEvent`
- `ErrorEvent`

它们是 gateway/app 层可复用的数据容器，不承载 provider 协议，也不表示设备 WebSocket 的完整 JSON schema。

## 12. cancel

取消检查点：

- Agent stream 每次事件处理后。
- 每个句子进入 TTS 前。
- TTS synthesize 完成并归一化后。
- `send_chunk` 前。
- turn 取消时，未下发的 TTS task 会被取消并清理。

取消时抛出：

```text
PipelineError(code="turn_cancelled")
```

`run_text_turn()` 开始时会把 `_cancel_requested` 重置为 `False`，避免上一轮 cancel 污染下一轮。

## 13. 错误映射

| 来源 | PipelineError code |
| --- | --- |
| ASR empty transcript | `audio_empty_transcript` |
| ASR noise transcript | `audio_noise_transcript` |
| ASR busy | `asr_provider_busy` |
| 其他 ASR error | `asr_failed` |
| Agent provider error | `agent_failed` |
| Agent empty reply | `agent_empty_reply` |
| TTS busy | `tts_provider_busy` |
| 其他 TTS error | `tts_failed` |
| TTS synthesize empty PCM | `audio_normalize_failed` |
| normalize error | `audio_normalize_failed` |
| cancel | `turn_cancelled` |
| 非预期异常 | `internal_error` |

## 14. 测试边界

pipeline 单测只验证编排行为，不验证设备 WebSocket：

- `transcribe_audio()` request 和错误。
- 空 transcript 和噪声 transcript。
- 控制词不被噪声过滤误杀。
- `run_text_turn()` 生成 PCM chunk。
- `reply_text` 在该句首段有效 PCM 前发送一次。
- Agent hint 拼接。
- 标点切句和 done flush。
- TTS `synthesize()` 调用。
- TTS task 预取与按序下发。
- raw PCM one-shot 归一化和重采样。
- 短句 PCM 直接下发。
- provider error 映射。
- wake greeting。
- cancel。

以下行为由 app 层或端到端 smoke 覆盖：

- WebSocket JSON/binary frame。
- `session_start / wake_start / session_close`。
- server-side endpointing。
- `asr_ignored`。
- `turn_done / session_close`。
- 下行音频 frame。
- 同 `device_id` 连接替换。
- `input_audio_idle_timeout`。

默认验证命令：

```bash
python3 -m unittest discover -s cloud_new/tests/pipeline
git diff --check
```

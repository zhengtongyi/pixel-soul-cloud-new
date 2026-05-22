# ADR 0001: 流式主路径采用双向连续音频流

## 状态

已接受，待实现。

## 背景

当前 gateway 已有一套过渡协议：

- 上行流式 ASR 通过 `audio_stream_start`、连续 binary PCM、`audio_stream_end` 驱动。
- 下行 TTS 仍通过 `audio_chunk` JSON 后紧跟 binary PCM 下发。
- 回复文本暂时挂在 `audio_chunk.text` 上。

这套协议让上行流式 ASR 可以先跑通，但如果把同一模式继续扩展到流式 TTS，下行每段音频都需要额外 metadata 配对，设备播放会继续依赖 chunk 控制帧，文本展示也会和 provider 音频切片耦合。

流式主路径的目标是让设备在 session active 后持续处理音频，而不是把音频再包装回“一帧 JSON + 一帧音频”的分段 turn 协议。

## 决策

后续流式主路径按双向连续音频流收敛：

1. `connect` 负责协商上下行音频格式。
2. session 建立后，上行设备音频和下行 Cloud 音频都使用连续 binary PCM frame。
3. 音频 binary frame 本身不携带 JSON metadata；接收方按已协商的音频配置解释字节流。
4. 回复文本从音频 chunk 解耦。Agent 句子进入 TTS 时，Cloud 下发独立的句子级 reply text event，设备按文本事件刷新 Footer。
5. JSON 保留为控制面和文本面，不重新承担音频分片 metadata：
   - 连接握手与 session 生命周期
   - `asr_partial` / `asr_final`
   - reply text event
   - `turn_cancelled`
   - `turn_done` 或等价轮次完成事件
   - `error` / `disconnect`

## 取舍

### 采用连续 binary 音频流

- 设备上行和下行处理模型一致。
- 播放链路不需要等待每段 PCM 前置 metadata 才能消费音频。
- TTS provider 的真实 streaming chunk 粒度不再泄漏到设备协议。

### 保留最小 JSON 控制面

- cancel、disconnect、文本进展和错误仍需要明确语义。
- 音频流和控制消息解耦后，后续可以单独收敛文本展示和轮次状态。

### 不立即改写当前协议文档

当前 [协议说明](../protocol.md) 描述的是已经实现的过渡协议，仍是现阶段联调依据。等 Cloud 和固件切换到双向连续音频流后，再同步更新协议、架构说明和固件模块文档。

## 影响

后续 TTS streaming 接入至少需要调整：

- `TtsClient`：提供可逐片消费的音频输出边界。
- `VoicePipeline`：允许 TTS 音频边生成边下发。
- `DeviceSession`：下行从 `audio_chunk` metadata 配对迁移到纯 binary 音频流。
- 文本事件：用句子级 reply text event 替代 `audio_chunk.text`。

旧 one-shot 音频路径是否保留作回滚路径，由实际切换阶段再根据调用方收口，不在本 ADR 中提前删除。

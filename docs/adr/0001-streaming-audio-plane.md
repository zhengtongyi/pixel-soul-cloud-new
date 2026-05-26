# ADR 0001: 流式主路径采用双向连续音频流

## 状态

已被 [ADR 0002](0002-ai-session-ws-1.md) 取代。本文保留为历史决策记录，不再代表当前外部设备协议。

## 背景

此前 gateway 有一套过渡协议：

- 上行流式 ASR 通过 `audio_stream_start`、连续 binary PCM、`audio_stream_end` 驱动。
- 下行 TTS 仍通过 `audio_chunk` JSON 后紧跟 binary PCM 下发。
- 回复文本暂时挂在 `audio_chunk.text` 上。

这套协议让上行流式 ASR 可以先跑通，但如果把同一模式继续扩展到流式 TTS，下行每段音频都需要额外 metadata 配对，设备播放会继续依赖 chunk 控制帧，文本展示也会和 provider 音频切片耦合。

流式主路径的目标是让设备在 session active 后持续处理音频，而不是把音频再包装回“一帧 JSON + 一帧音频”的分段 turn 协议。

## 决策

流式主路径按双向连续音频流收敛：

1. `connect` 负责协商上下行音频格式。
2. session 建立后，上行设备音频和下行 Cloud 音频都使用连续 binary PCM frame。
3. 音频 binary frame 本身不携带 JSON metadata；接收方按已协商的音频配置解释字节流。
4. 上行连续 PCM 的业务 turn 由 Cloud server-side endpointing 切分；设备侧 WakeNet 只负责启动 stream，本地 VAD 不再决定业务分段。
5. 回复文本从音频 chunk 解耦。Agent 句子进入 TTS 时，Cloud 下发独立的句子级 reply text event，设备按文本事件刷新 Footer。
6. JSON 保留为控制面和文本面，不重新承担音频分片 metadata：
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

### 采用 Cloud server-side endpointing

- 设备持续上传 WakeNet 后的 AFE mono PCM，降低本地 VAD 不稳定对业务 turn 的影响。
- Cloud 可以统一处理 endpoint、ASR final、stop intent 和 timeout 兜底，场景测试集中在 gateway。
- `turn_id` 在一个 active stream 内保持稳定，避免为每个 utterance 新增控制帧；多轮由 `asr_final/reply_text/turn_done` 事件序列推进。

### 更新当前协议文档

当前 [协议说明](../protocol.md) 已描述双向连续音频主路径。`audio_chunk` 只作为旧 one-shot TTS 回滚路径保留，不再是流式主路径的下行协议。

## 影响

本决策对应的实现边界：

- `TtsClient`：提供可逐片消费的音频输出边界。
- `VoicePipeline`：允许 TTS 音频边生成边下发。
- `DeviceSession`：上行通过 server-side endpointing 切分 ASR turn；下行从 `audio_chunk` metadata 配对迁移到纯 binary 音频流。
- 文本事件：用句子级 `reply_text` event 替代 `audio_chunk.text`。

旧 one-shot 音频路径保留作回滚路径，便于设备和 provider 回退联调。

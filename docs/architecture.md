# 架构说明

Pixel Soul Cloud 是设备与外部 AI provider 之间的 WebSocket 语音 gateway。它负责连接管理、session/turn 状态、ASR -> Agent -> TTS 编排和设备音频格式归一化。

## 主链路

```text
ESP32-S3 Device
  -> WebSocket JSON/Binary frames
  -> cloud_new.app.server.WebSocketTransport
  -> cloud_new.app.gateway.Gateway
  -> cloud_new.app.device_session.DeviceSession
  -> cloud_new.audio.endpoint_detector.AudioEndpointDetector
  -> cloud_new.pipeline.voice_pipeline.VoicePipeline
  -> ASR client
  -> Pre-Agent Router
  -> Agent client streaming
  -> TTS client streaming
  -> cloud_new.audio.streaming_resampler.StreamingPcmResampler / AudioNormalizer
  -> reply_text event + continuous binary PCM
```

## 关键源码入口

| 路径 | 职责 |
|---|---|
| `cloud_new/app/server.py` | WebSocket server 入口，默认监听 `0.0.0.0:8765`。 |
| `cloud_new/app/gateway.py` | 只处理连接第一帧 `connect`，校验设备和音频能力，按 `device_id` 管理连接替换。 |
| `cloud_new/app/device_session.py` | 管理单设备 session、turn、cancel/end、idle timeout 和下行消息。 |
| `cloud_new/app/factory.py` | 从 ASR / Agent / TTS 配置创建 Gateway。 |
| `cloud_new/pipeline/voice_pipeline.py` | 编排 ASR、Agent、TTS streaming 和设备 PCM 输出。 |
| `cloud_new/pipeline/pre_agent_router.py` | 在 Agent 前处理停止、退出和设备动作等控制词。 |
| `cloud_new/audio/endpoint_detector.py` | 对 active upstream PCM stream 做服务端端点检测，只判断音频边界。 |
| `cloud_new/audio/audio_normalizer.py` | 将 one-shot TTS 输出归一化为设备协商的 PCM。 |
| `cloud_new/audio/streaming_resampler.py` | 将 streaming TTS raw PCM 增量重采样为设备协商的 PCM。 |
| `cloud_new/clients/` | ASR / Agent / TTS provider client 抽象和具体实现。 |

## 模块职责

### Server

`server.py` 将真实 WebSocket connection 适配成 Gateway 需要的最小接口：接收 JSON、接收 binary、发送 JSON、发送 binary、关闭连接。server 不理解业务协议，只负责 frame 类型和 JSON 解析。

### Gateway

Gateway 只读取第一条 `connect`：

- 校验第一帧必须是 JSON object。
- 校验 `type == "connect"`。
- 校验 `device_id` 格式为 `device_aabbccddeeff`。
- 校验输入/输出音频能力。
- 新 session 创建成功后，替换同 `device_id` 的旧 session。

普通业务消息不在 Gateway 层处理，连接接管后交给 DeviceSession。

### DeviceSession

DeviceSession 是单设备连接的状态机：

- `hello` 创建 active session。
- `audio` 创建一轮 voice job。
- `audio_stream_start` 创建持续上行音频流；后续 binary PCM 由服务端端点检测切出 ASR turn。
- `cancel` 取消当前 voice job，但保留 active session。
- `end` 结束 active session。
- provider 失败只结束当前 turn。
- 下发 `connect_ack`、`hello_ack`、`event`、独立 binary PCM、`error`、`disconnect`。

DeviceSession 为每个连接持有独立 VoicePipeline，因此 pipeline 的 cancel 状态按设备连接隔离；ASR / Agent / TTS client 可由 factory 复用。

服务端端点检测属于 DeviceSession 的 active stream 边界：它只消费 `connect.input_audio_config` 对应的 PCM，输出“是否到达语音尾端”。它不判断 WakeNet、不判断 stop intent，也不直接调用 Agent/TTS。检测到 endpoint 后，DeviceSession flush 当前 streaming ASR session，处理 `asr_final`，然后在同一个 upstream stream 内创建下一段 ASR session。

### VoicePipeline

VoicePipeline 编排一轮音频处理：

1. 将设备音频交给 ASR client。
2. 通过 Pre-Agent Router 处理控制词和 agent hint。
3. 调用 Agent client 生成回复，支持 streaming delta。
4. 按句子边界切分 TTS 请求。
5. 句子进入 TTS 前触发 `reply_text` 回调，供设备展示。
6. 调用 TTS client streaming 合成音频。
7. 将 provider 音频增量归一化为设备输出配置，并产出一个或多个 `PipelineAudioChunk`。主路径由 DeviceSession 只取其中 PCM，以独立 binary frame 下发；`audio_chunk` metadata 仅保留为回滚路径。

### Clients / Providers

clients 层隔离外部 provider 的协议差异：

- ASR：音频转文本。
- Agent：文本生成和 streaming。
- TTS：文本转音频。

provider server 多数是外部服务，不由 gateway 进程自动部署。详细见 [Provider 说明](providers.md)。

## 设计边界

- 本仓库不是 ESP-IDF 固件仓库。
- Docker Compose 只部署 gateway，不部署全套 AI provider。
- `agent_session_key` 只在 Cloud 内部派生并传给 Agent provider，不下发给设备。
- 默认测试不依赖真实 provider。
- 当前实现以单设备 session 状态正确性和 provider 保护为主，不承诺高并发能力。

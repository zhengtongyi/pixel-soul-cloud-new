# Pixel Soul Cloud PRD

## 1. 产品定位

Pixel Soul Cloud 是 Pixel Soul Manga 设备的云端 AI 语音 gateway。它接收 ESP32-S3 设备通过 WebSocket 上传的语音数据，编排 ASR、Agent 和 TTS provider，把 AI 回复文本和设备可播放的 PCM 音频下发给设备。

本仓库聚焦 cloud gateway，不包含 ESP-IDF 固件源码；公开主路径提供 Qwen3-ASR + GPT-SoVITS + gateway 的本地运行 stack，不覆盖所有外部 AI provider 的生产部署。

## 2. 目标用户和场景

### 设备用户

- 通过 BOOT 长按、唤醒词或设备侧入口进入 AI 会话。
- 说出一轮语音后，设备上传音频到 cloud gateway。
- 设备接收 AI 回复文本和 TTS 音频，显示文本并播放音频。
- 用户可继续多轮对话、打断当前回复、取消当前轮次或结束会话。

### 设备端开发者

- 按 WebSocket 协议实现 `connect -> hello -> audio_stream_start -> binary PCM -> cancel/end`。
- 处理 `connect_ack`、`hello_ack`、`event(reply_text/asr/turn)`、独立 binary PCM、旧版 `audio_chunk` 回滚、`error` 和 `disconnect`。
- 保证音频格式、session_id、turn_id 与协议一致。

### 部署和维护人员

- 运行 cloud gateway。
- 配置默认本地 stack 或外部 ASR / Agent / TTS provider。
- 通过默认测试和 real smoke 验证链路。
- 排查设备连接、provider 故障和音频格式问题。

## 3. 功能需求

### 3.1 WebSocket 设备接入

- Gateway 监听 WebSocket 连接，默认地址由 `CLOUD_NEW_HOST` / `CLOUD_NEW_PORT` 决定。
- 第一帧必须是 JSON `connect`。
- `connect` 校验 `device_id` 和输入/输出音频能力。
- 同一 `device_id` 的新连接创建成功后替换旧连接。

### 3.2 Session 生命周期

- `hello` 创建 active session。
- active session 内可处理多轮 audio turn。
- `cancel` 取消当前 voice job，但保留 active session。
- `end` 结束 active session。
- idle timeout 可结束空闲连接或会话。

### 3.3 语音处理链路

每轮 audio turn 的主链路为：

```text
设备音频 -> ASR -> Pre-Agent Router -> Agent streaming -> TTS -> AudioNormalizer -> 设备 PCM
```

要求：

- ASR 将 `pcm_s16le` 或 `wav` 输入转换为 transcript。
- Pre-Agent Router 可识别停止、结束、设备动作等轻量控制词。
- Agent 支持 OpenAI-compatible streaming 或 mock provider。
- TTS 将回复文本转换为 provider 原始音频，GPT-SoVITS 主路径支持 streaming raw PCM。
- Cloud 将 TTS 输出增量归一化或重采样为设备协商的 PCM 格式。
- Cloud 先下发句子级 `reply_text` event，再连续下发独立 binary PCM；旧 `audio_chunk` JSON + binary 仅作为回滚路径保留。

### 3.4 错误处理

- 对设备只暴露稳定错误码和简洁 message。
- 不向设备下发 provider 原始异常、模型本地路径、API key、cookie、token 或内部 `agent_session_key`。
- ASR / Agent / TTS 失败只结束当前 turn，不应默认结束整个连接。

## 4. 非功能需求

- 默认测试不依赖真实模型、Hermes、GPT-SoVITS 或第三方 API。
- provider 可替换，ASR / Agent / TTS 通过 client factory 和配置文件选择。
- 真实 provider smoke 必须显式启用，避免默认测试消耗外部资源。
- 文档和配置应清楚区分 gateway 与外部 provider 的部署边界。
- 音频格式必须稳定，设备侧可按固定约定解码播放。

## 5. 范围边界

本仓库包含：

- Python WebSocket gateway。
- DeviceSession 和 VoicePipeline。
- ASR / Agent / TTS provider client。
- Docker Compose gateway 部署配置。
- 默认 unittest、mock integration 和 real smoke 入口。

本仓库不包含：

- ESP-IDF 固件源码。
- Hermes、GPT-SoVITS、VoxCPM2 等可选外部 provider 的完整部署。
- 模型权重、真实 API key、cookie、token、签名 URL、真实测试 record 和运行日志。
- 长期记忆、用户画像或高并发服务承诺。

## 6. 相关文档

- [架构说明](architecture.md)
- [使用说明](usage.md)
- [WebSocket 协议](protocol.md)
- [Provider 说明](providers.md)
- [测试说明](testing.md)
- [历史归档](archive/)

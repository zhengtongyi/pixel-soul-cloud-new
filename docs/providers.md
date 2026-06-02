# Provider 说明

Cloud 通过 ASR、Agent、TTS provider 完成语音会话，但 provider 协议不暴露给设备。设备只看到 `ai-session-ws/1` 的 `turn_new/output_text/binary/turn_terminate_ack/turn_done/error/session_close`。

## ASR

- 默认本地 stack 使用 Qwen3 ASR 非流式 provider，通过 `deploy/local/qwen3_asr_wrapper.py` 暴露 `/v1/audio/transcriptions` 和 `/health`。
- `asr_client.config.json` 的当前 provider 可设置 `streaming_enabled`。默认 `qwen3_api` 为 `false`，设备侧仍流式上传 PCM，Cloud 在 300ms gap 后一次性调用 `/v1/audio/transcriptions`。为 `true` 时仅用于 Qwen3 streaming 回退实验：本地 stack 使用 `deploy/local/qwen3_asr_streaming_wrapper.py`，并为 `DeviceSession` 注入 streaming ASR client。Fun-ASR 保留为可选实验 provider。
- 没有配置 `streaming_enabled` 时，仍兼容旧环境变量 `PIXEL_SOUL_ASR_STREAMING=1`。
- 设备侧始终走 ai-session：`session_start_ack` 后持续上传 binary input audio；是否使用 one-shot 或 streaming ASR 是 Cloud 内部 provider 选择。
- vLLM streaming ASR 对 GPU/内存要求更高；资源不足或 TTS 延迟变高时保持默认 `streaming_enabled=false`，仍可验证外部 WebSocket 协议和 TTS 下行。

## Agent

Agent client 接收 ASR final text，生成回复文本；`openai_chat` 支持 streaming。Cloud 内部派生的 `agent_session_key` 可传给 provider，但不得下发给设备。

`openai_chat` 支持后台保温：Gateway startup 会调用 `start_background_tasks()`，client 每 35 秒检查一次状态。若当前没有真实请求且上个周期也没有真实请求，则用固定 `agent_session_key=pixel_soul_agent_warmup` 发起一次非流式请求，内容要求 provider 只回复 `1`，并限制 `max_tokens=1`。保温请求不属于设备协议，不产生 `turn_new/output_text/binary/turn_done`。

## TTS

TTS 主路径使用 `TtsClient.synthesize()` 为每个 Agent 分句输出 provider 完整短句音频，再由 Cloud 按 `session_start_ack.output_media_config` 归一化或重采样为设备可播放 PCM。Agent 仍然使用 streaming delta；TTS 不再使用 provider streaming PCM。

`gpt_sovits_api` 支持后台保温：默认每 35 秒检查一次状态，只有没有真实请求且上个周期无真实请求时才发送保温 TTS。默认保温文本为 `1`，生成的音频只用于保持 provider 热度，会被完整读取后丢弃，不下发设备，也不占用公开 TTS 队列。

本地 GPT-SoVITS 启动脚本默认使用 `GPT_SOVITS_DEVICE=cuda` 和 `GPT_SOVITS_IS_HALF=true`。TTS 配置默认 `sample_steps=16`、`if_sr=false`，优先降低首段延迟并保留非流式音质。

`cosyvoice_api` 是可选灰度 provider，默认不启用。它面向本地 CosyVoice wrapper，支持 `provider_mode=streaming|synthesize`，用于后续对比 provider 级流式音频质量和首包延迟。

当前对外边界：

- `VoicePipeline` 按 Agent delta 切出 `10~25` 字短句，允许 `，` 和 `,` 作为自然停顿断句，并提前提交后续短句的非流式 TTS task。
- `VoicePipeline` 仍按 `chunk_index` 顺序下发，后句允许提前合成但不能乱序播放。
- `DeviceSession` 将文本下发为 `output_text`，文本仍在该句首段 PCM 前发送。
- PCM 以独立 binary frame 下发。
- 主路径不发送 `audio_chunk` JSON metadata。

## Provider 错误

- provider busy 映射为 `server_busy`。
- `server_busy` 必须是 `retryable=true`、`scope=session`，不默认关闭 session。
- provider 内部路径、真实 endpoint、token、cookie、堆栈不得写入对外错误消息。

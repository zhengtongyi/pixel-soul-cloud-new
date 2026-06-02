# 测试说明

默认回归不依赖真实 ASR/TTS/Agent provider，协议基线为 `ai-session-ws/1`。

## 单元与集成回归

```powershell
python -m unittest discover -s cloud_new/tests/app
python -m unittest discover -s cloud_new/tests/pipeline
python -m unittest discover -s cloud_new/tests/asr_client
python -m unittest discover -s cloud_new/tests/tts_client
python -m unittest discover -s cloud_new/tests/agent_client
python -m unittest discover -s cloud_new/tests/audio
```

## App 协议覆盖

`cloud_new/tests/app/test_ai_session_protocol.py` 覆盖当前外部协议：

- `session_start` / `session_start_ack`。
- `invalid_session_start`、`invalid_media_config`、pre-session `session_close(protocol_error)`。
- `wake_start` 无 ACK；`cold_start_warmup=true` 会触发 `wake_greeting` turn，缺省或 `false` 不创建 turn，`server_busy` 不关闭 session。
- binary input audio 触发 `turn_new -> output_text -> binary -> turn_done`。
- input audio enhancer 在 hard-mute 之外处理上行 PCM；ASR 使用增强后的 PCM；默认不启用 Cloud endpoint detector/VAD，设备侧 VAD 停止上行后由 300ms gap final 收尾。
- no-final、empty transcript、noise transcript 不发送 `turn_new/turn_done`。
- output 首次下发后 1.5 秒内上行 PCM 不进入 ASR；1.5 秒后短文本、短语气词和 LCS overlap 回声会被忽略。
- output/voice active 期间暂停 45 秒 session idle timer；`turn_done` 后会清理播放期 input stream，下一轮输入重新计时。
- KEY 单击 `turn_terminate` 命中 active turn 后返回 `turn_terminate_ack(accepted=true)`，不发送 `turn_done/session_close`；无 active turn、turn mismatch、非法 payload 和 session mismatch 保持 session active。
- `turn_terminate` 会清理 hard-mute；ACK 后立即上传的 PCM 可进入新的 ASR input stream。
- Agent 仍按 SSE 分句；每个短句使用非流式 TTS synthesize，归一化 PCM 作为下行 binary frame 发送，不做 200ms 聚合。
- 新 turn 替换旧 output context。
- active 后旧协议消息触发 `unsupported_message_type + session_close(protocol_error)`。
- post-session timeout/client request/protocol error 的 `session_close` 带 `session_id`。
- 默认 session idle timeout 为 45 秒，对外统一为 `input_audio_idle_timeout`；上行 PCM 断流 300ms 只触发 ASR final。

## Real Smoke

`cloud_new/tests/app/test_device_session_real_smoke.py` 默认跳过；设置 `PIXEL_SOUL_SESSION_REAL_SMOKE=1` 和 `PIXEL_SOUL_ASR_SMOKE_WAV` 后，使用真实 provider 跑 ai-session 主链路：

```text
session_start -> session_start_ack -> binary audio -> turn_new -> output_text -> binary PCM -> turn_done -> session_close
```

真实 provider smoke 需要显式环境变量启用，失败时应记录 provider、模型、endpoint 和失败原因。

## Audio Enhancer 覆盖

`cloud_new/tests/audio/test_input_enhancer.py` 覆盖 FFmpeg input enhancer：可输出 `pcm_s16le`、低音量 RMS 上升、高峰值受 `alimiter` 保护、FFmpeg 缺失时 bypass、`close()` 后子进程退出。

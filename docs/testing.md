# 测试说明

Pixel Soul Cloud 使用标准库 `unittest` 作为默认测试框架。默认测试应快速、稳定，并且不依赖真实模型、Hermes、GPT-SoVITS 或第三方 API。

## 测试分层

| 分层 | 目标 | 是否默认运行 |
|---|---|---|
| Unit Test | 验证单模块业务逻辑。 | 是 |
| Contract / Interface Test | 验证模块边界输入输出契约。 | 是 |
| Local Integration Test | 组合本地模块和 fake provider 验证主链路。 | 是 |
| Real Smoke Test | 验证真实 ASR / Agent / TTS provider 可用。 | 否，需要环境变量显式开启 |
| E2E Smoke | 验证真实 WebSocket frame 和少量主路径。 | 否，需要环境变量显式开启 |

默认原则：

```text
单模块开发靠 mock
模块边界靠 contract/interface test
真实 provider 能力靠 smoke
Gateway 协议靠接口测试
全链路只做少量 happy path
```

## 运行默认测试

推荐：

```bash
./scripts/run_tests.sh
```

等价手工命令：

```bash
python -m unittest discover -s cloud_new/tests/app
python -m unittest discover -s cloud_new/tests/pipeline
python -m unittest discover -s cloud_new/tests/asr_client
python -m unittest discover -s cloud_new/tests/tts_client
python -m unittest discover -s cloud_new/tests/agent_client
python -m unittest discover -s cloud_new/tests/audio
```

## 测试目录

| 目录 | 说明 |
|---|---|
| `cloud_new/tests/app` | Gateway、DeviceSession、server 和 WebSocket frame 行为。 |
| `cloud_new/tests/pipeline` | VoicePipeline、事件、类型和 Pre-Agent Router。 |
| `cloud_new/tests/asr_client` | ASR client、配置、provider adapter 和 smoke 入口。 |
| `cloud_new/tests/agent_client` | Agent client、stream parser 和 smoke 入口。 |
| `cloud_new/tests/tts_client` | TTS client、provider adapter 和 real smoke。 |
| `cloud_new/tests/audio` | 音频归一化、streaming resampler 和 server-side endpoint detector。 |

## Real smoke

默认本地 stack 可以直接运行：

```bash
./scripts/smoke_local_stack.sh
```

该脚本会检查 ASR / TTS `/health`、上传 wav 验证 ASR、输入 `你好` 验证 TTS，并通过真实 WebSocket 验证 gateway 主路径。gateway smoke 会发送 `audio_stream_start`、连续 PCM 和尾静音，不再发送 `audio_stream_end`，以覆盖 Cloud server-side endpointing。

流式多场景 smoke：

```bash
python scripts/smoke_stream_scenarios.py
```

该脚本要求本地 stack 已启动，覆盖同一 upstream stream 内多轮 endpoint、句中短停顿不断句、首轮处理中插入 stop 音频后下发 `turn_cancelled(reason=stop_text)`、busy 中普通插话不取消不排队，以及静音/噪声不进入 Agent/TTS。

真实 provider smoke 必须显式开启：

| smoke | 环境变量 | 额外输入 |
|---|---|---|
| ASR real smoke | `PIXEL_SOUL_ASR_REAL_SMOKE=1` | `PIXEL_SOUL_ASR_SMOKE_WAV`；PCM 可配采样率/声道/位深。 |
| Agent real smoke | `PIXEL_SOUL_AGENT_REAL_SMOKE=1` | 真实 Agent config，不能是 mock provider。 |
| TTS real smoke | `PIXEL_SOUL_TTS_REAL_SMOKE=1` | 真实 TTS config，不能是 mock provider。 |
| DeviceSession real smoke | `PIXEL_SOUL_SESSION_REAL_SMOKE=1` | audio turn 需要 `PIXEL_SOUL_ASR_SMOKE_WAV`。 |
| WebSocket server record smoke | `PIXEL_SOUL_APP_SCENARIO_RECORD=1` | 使用 fake Gateway 验证真实 WebSocket text/binary frame。 |

真实 smoke 结论应记录：

- provider 名称。
- model 或 model path 摘要。
- endpoint 或本地地址摘要。
- 输入音频格式。
- 输出音频格式。
- 成功耗时或失败原因。

不要提交真实音频、模型权重、API key、cookie、token 或私有日志。

### TTS streaming provider probe

TTS streaming 能力验证使用独立 probe，也覆盖当前 `TtsClient.stream_synthesize()` 主路径。`TtsClient.synthesize()` 仍保留为 one-shot 回滚接口。

GPT-SoVITS `api_v2.py` 示例：

```bash
PYTHONPATH=. python -m cloud_new.tests.tts_client.tts_streaming_provider_smoke \
  --provider gpt-sovits-v2 \
  --endpoint http://127.0.0.1:9881/tts \
  --prompt-wav cloud_new/clients/tts_client/voice/voice0_template.wav \
  --prompt-text '你好，小智，咋们明天去哪里玩啊'
```

记录输出在：

```text
cloud_new/tests/record/v0.6/tts_streaming_provider/
```

该目录已被 `.gitignore` 忽略。结论判断时要区分 HTTP `StreamingResponse` 和模型级流式：只有首个有效音频 chunk 明显早于整段完成，才算具备后续接入价值。

## 场景记录

场景记录统一位于：

```text
cloud_new/tests/record/v0.6/scenarios/<scenario_id>/latest/
```

当前 app 层重点场景包括：

| scenario_id | 说明 |
|---|---|
| `app_websocket_server_e2e` | 真实 WebSocket server/client text/binary frame。 |
| `app_device_session_real_audio_turn` | 真实 ASR -> Agent -> TTS audio turn。 |
| `app_device_session_real_wake` | 冷启动问候。 |
| `app_device_session_real_audio_control1..5` | 控制词和普通语音路由。 |
| `app_device_session_real_interrupt_during_turn` | turn 处理中收到 `end`。 |
| `app_device_session_real_disconnect_during_turn` | turn 处理中 WebSocket 断连。 |

server-side endpointing 的默认测试覆盖：

- `cloud_new/tests/audio/test_endpoint_detector.py`：语音后足够静音触发 endpoint、短静音不触发、句中短停顿不切断一轮、纯静音不触发。
- `cloud_new/tests/app/test_device_session.py`：不发送 `audio_stream_end` 也能完成一轮；endpoint 后无 final 只发 `turn_done`；同一 stream 内多次 endpoint 支持多轮；busy 状态下 stop final 触发 `turn_cancelled`；busy 状态下频繁普通插话不取消、不排队。

## 人工 App AI cases

人工/半自动场景脚本说明见 [cloud_new/scripts/app_ai_cases/README.md](../cloud_new/scripts/app_ai_cases/README.md)。主测试文档只保留策略和入口，具体脚本参数以脚本目录文档为准。

## 什么时候跑 real smoke

- 新增或修改 provider adapter。
- 修改 provider 配置、认证、response parser。
- 修改 `agent_session_key` 或 Agent streaming 行为。
- 修改 TTS 分段、音频解析或 AudioNormalizer。
- 发版前或真实设备联调前。
- mock 测试通过但真实链路异常时。

## PRD 覆盖

当前 cloud gateway 的需求见 [PRD](PRD.md)。测试策略应覆盖 PRD 中的设备接入、session 生命周期、语音主链路、cancel/end 和错误处理，不要求默认测试访问真实 provider。

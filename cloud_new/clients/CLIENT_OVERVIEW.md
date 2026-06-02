# cloud_new Client 说明

当前 clients 的权威说明已整理到 [../../docs/providers.md](../../docs/providers.md)。

历史版 client 总览已归档到 [../../docs/archive/clients_legacy_notes.md](../../docs/archive/clients_legacy_notes.md)。旧版文档中关于“未发现独立 agent_client”的说法已经过期；当前源码包含 `cloud_new/clients/agent_client`，并支持 `openai_chat` 与 `mock` provider。

## 当前 clients 分类

| 类型 | 路径 | 说明 |
|---|---|---|
| ASR | `asr_client/` | `funasr_api`、`qwen3_api`、`qwen3_local`。 |
| Agent | `agent_client/` | `openai_chat`、`mock`。 |
| TTS | `tts_client/` | `gpt_sovits_api`、`voxcpm2`、可选 `cosyvoice_api`。 |

## 配置入口

| 类型 | 环境变量 | example |
|---|---|---|
| ASR | `PIXEL_SOUL_ASR_CONFIG` | `asr_client/asr_client.config.example.json` |
| Agent | `PIXEL_SOUL_AGENT_CONFIG` | `agent_client/agent_client.config.example.json` |
| TTS | `PIXEL_SOUL_TTS_CONFIG` | `tts_client/tts_client.config.example.json` |

## Provider 保温

Gateway startup 会启动 Agent/TTS client 自身的后台保温任务。`openai_chat` Agent 默认每 35 秒用固定 `agent_session_key=pixel_soul_agent_warmup` 发起一次只回复 `1` 的非流式保温请求；`gpt_sovits_api` TTS 默认每 35 秒用文本 `1` 保温并丢弃音频。保温请求不属于设备协议，不会产生 `turn_new/output_text/binary/turn_done`。

详细 provider 支持矩阵、配置加载顺序和部署边界见 [../../docs/providers.md](../../docs/providers.md)。

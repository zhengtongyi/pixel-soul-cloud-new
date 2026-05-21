# cloud_new Client 说明

当前 clients 的权威说明已整理到 [../../docs/providers.md](../../docs/providers.md)。

历史版 client 总览已归档到 [../../docs/archive/clients_legacy_notes.md](../../docs/archive/clients_legacy_notes.md)。旧版文档中关于“未发现独立 agent_client”的说法已经过期；当前源码包含 `cloud_new/clients/agent_client`，并支持 `openai_chat` 与 `mock` provider。

## 当前 clients 分类

| 类型 | 路径 | 说明 |
|---|---|---|
| ASR | `asr_client/` | `qwen3_api`、`qwen3_local`。 |
| Agent | `agent_client/` | `openai_chat`、`mock`。 |
| TTS | `tts_client/` | `cosyvoice_api`、`gpt_sovits_api`、`voxcpm2`。 |

## 配置入口

| 类型 | 环境变量 | example |
|---|---|---|
| ASR | `PIXEL_SOUL_ASR_CONFIG` | `asr_client/asr_client.config.example.json` |
| Agent | `PIXEL_SOUL_AGENT_CONFIG` | `agent_client/agent_client.config.example.json` |
| TTS | `PIXEL_SOUL_TTS_CONFIG` | `tts_client/tts_client.config.example.json` |

详细 provider 支持矩阵、配置加载顺序和部署边界见 [../../docs/providers.md](../../docs/providers.md)。

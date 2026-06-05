# 部署说明

部署目标是启动 `cloud_new.app.server`，对外提供 `ai-session-ws/1` WebSocket gateway。

## 启动

```bash
python -m cloud_new.app.server
```

常用环境变量：

| 变量 | 说明 |
|---|---|
| `CLOUD_NEW_HOST` | 监听地址，默认 `0.0.0.0` |
| `CLOUD_NEW_PORT` | WebSocket 端口，默认 `8765` |
| `CLOUD_NEW_IDLE_TIMEOUT_S` | `input_audio_idle_timeout` 默认 45 秒；`0/none/off/false` 表示关闭 |
| `PIXEL_SOUL_INPUT_ENHANCER_PROVIDER` | 输入音频增强 provider，默认 `ffmpeg`；`off` 表示 bypass |
| `PIXEL_SOUL_INPUT_ENHANCER_ENABLE_AFFTDN` | 是否启用 `afftdn` FFT 降噪，默认关闭 |
| `PIXEL_SOUL_INPUT_ENHANCER_DUMP_DIR` | raw/processed PCM 调试 dump 目录，默认关闭 |
| `PIXEL_SOUL_LLM_CONFIG` | 可选控制意图 LLM 配置路径；默认本地分类不再使用，只有显式启用 LLM provider/fallback 时才读取 |

Docker 部署可参考 `deploy/docker/config/llm_client.config.json`。该配置只用于显式启用的控制意图 LLM 分类，不应包含正常 Agent streaming/session header 专用字段。

## Local MiniLM Classifier

新部署默认使用本地 MiniLM 做全量 ASR final 控制意图分类。低置信度 `<0.75` 或本地模型错误时直接按 `normal` 交给 Agent，不再默认请求远程 `LLM_CLIENT`。首次部署需要准备本地模型和分类头：

```powershell
python -m pip install -r requirements-local-classifier.txt
$env:HF_ENDPOINT="https://hf-mirror.com"
python -m cloud_new.scripts.download_local_classifier_model
python -m cloud_new.scripts.train_local_control_classifier
```

模型缓存和训练产物默认放在：

```text
deploy/local/models/hf
deploy/local/models/control_intent_minilm.joblib
```

Default local classifier configuration:

```text
PIXEL_SOUL_LOCAL_CLASSIFIER_MODEL_PATH=deploy/local/models/hf/models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/snapshots/e8f8c211226b894fcb81acc59f3b34ba3efd5f42
PIXEL_SOUL_LOCAL_CLASSIFIER_REMOTE_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
PIXEL_SOUL_LOCAL_CLASSIFIER_ALLOW_DOWNLOAD=false
PIXEL_SOUL_LOCAL_CLASSIFIER_ARTIFACT=deploy/local/models/control_intent_minilm.joblib
PIXEL_SOUL_LOCAL_CLASSIFIER_DEVICE=cpu
```

`control_intent_minilm.joblib` is small and tracked. The HuggingFace encoder cache stays local and ignored.

这些文件不提交到仓库。若 GPU 显存影响 GPT-SoVITS，可设置：

```text
PIXEL_SOUL_LOCAL_CLASSIFIER_DEVICE=cpu
```

## 协议检查

- 第一帧必须是 `session_start`。
- `protocol_version` 必须是 `ai-session-ws/1`。
- `client_id`、`input_media_config`、`output_media_config` 必须完整合法。
- `session_start_ack` 后才能上传 binary input audio。
- active 后旧协议 JSON 会触发 `unsupported_message_type + session_close(protocol_error)`。

## 排障

### 建连后立即关闭

- 检查第一帧是否是 JSON object。
- 检查 `type == "session_start"`。
- 检查 `client_id` 是否非空。
- 检查媒体配置是否符合 [protocol.md](protocol.md)。
- 非法首帧的 `session_close(protocol_error)` 可不带 `session_id`。

### 上传音频后没有输出

- 检查是否已经收到 `session_start_ack.accepted=true`。
- 检查 binary input audio 是否符合 `input_media_config`。
- 如果上传音量偏低，可确认 FFmpeg 是否可用、`PIXEL_SOUL_INPUT_ENHANCER_PROVIDER` 是否为 `ffmpeg`；必要时打开 `PIXEL_SOUL_INPUT_ENHANCER_DUMP_DIR` 对比 raw/processed PCM。
- 检查 ASR / Agent / TTS provider 是否可用。
- no-final、empty transcript、noise transcript 不会产生 `turn_new/turn_done`，session 会保持 active。
- 如果收到 `server_busy`，它是 session-scope retryable error，不代表 session 已关闭。

### Timeout

- `input_audio_idle_timeout`：session active 后 45 秒未成功进入 Agent/voice job。BOOT 后长期无 WakeNet、上行 PCM 断流或持续无有效 final 都是正常收口。
- 上行 PCM 断流 300ms 只触发 ASR `finish(reason="input_audio_gap_timeout")`，不是 session close reason。
- post-session `session_close` 必须带 `session_id`。

## 安全边界

不要把真实 API key、cookie、token、签名 URL、provider 私有 endpoint、堆栈和模型路径写入日志、文档或测试记录。

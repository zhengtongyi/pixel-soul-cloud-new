# 本地一键 Stack

本文说明无 Docker 本地 stack 的安装、启动、验证和排障。该路径面向 Linux / WSL 开发环境，是公开仓库的默认体验路径。

## 组成

```text
Qwen3-ASR server   :8001
GPT-SoVITS API     :9880
Pixel Soul gateway :8765
```

三者保持独立进程。gateway 只负责设备协议和 AI 编排，仍通过 HTTP 调用 ASR / TTS provider，不把模型塞进 gateway 进程。

## 一键运行

从仓库根目录执行：

```bash
./scripts/run_local_stack.sh
```

脚本顺序：

```text
bootstrap_local_stack.sh
  -> start_local_stack.sh
  -> smoke_local_stack.sh
```

如果只想安装和启动，不跑真实 smoke：

```bash
PIXEL_SOUL_LOCAL_SKIP_SMOKE=1 ./scripts/run_local_stack.sh
```

## 分步命令

```bash
./scripts/bootstrap_local_stack.sh
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
./scripts/stop_local_stack.sh
```

`bootstrap_local_stack.sh` 会准备 gateway `.venv`、Qwen3-ASR venv、下载或复用 ASR 模型，并生成 `deploy/local/config/` 下的 provider config。TTS 默认指向 GPT-SoVITS API；`start_local_stack.sh` 会尝试通过 `cloud_new/scripts/start_gpt_sovits_api.sh` 启动本机 GPT-SoVITS，失败时会给出明确错误。

## 默认目录

| 内容 | 默认路径 |
|---|---|
| gateway venv | `<repo>/.venv` |
| provider runtime | `$PIXEL_SOUL_AI_HOME`，默认 `/root/ai/servers` |
| ASR runtime | `$PIXEL_SOUL_AI_HOME/qwen3-asr` |
| ASR repo | `$PIXEL_SOUL_AI_HOME/qwen3-asr/repo/Qwen3-ASR` |
| ASR venv | `$PIXEL_SOUL_AI_HOME/qwen3-asr/venv` |
| ASR model | `$PIXEL_SOUL_AI_HOME/qwen3-asr/models/Qwen3-ASR-0.6B` |
| 生成配置 | `deploy/local/config/` |
| pid 文件 | `deploy/local/run/` |
| 日志 | `deploy/local/logs/` |

兼容旧 ASR 目录：如果默认 repo 或模型目录不存在，但检测到下列旧部署目录，脚本会直接复用，避免重复 clone 或下载。

```text
/root/ai/Qwen3-ASR
/root/ai/servers/qwen3-asr/models/Qwen3-ASR-06B
```

## GPT-SoVITS

默认 TTS provider 是 `gpt_sovits_api`，配置指向：

```text
http://127.0.0.1:9880/
```

仓库内保留两份本地辅助脚本：

```bash
cloud_new/scripts/start_gpt_sovits_api.sh
cloud_new/scripts/stop_gpt_sovits_api.sh
```

这些脚本默认启动 GPT-SoVITS `api_v2.py`，使用 `/tts` streaming endpoint。默认运行参数：

```text
GPT_SOVITS_ROOT=$HOME/ai/GPT-SoVITS
GPT_SOVITS_PYTHON=$HOME/miniconda3/envs/gpt-sovits/bin/python
GPT_SOVITS_PORT=9880
GPT_SOVITS_MODEL_VERSION=v2ProPlus
GPT_SOVITS_DEVICE=cpu
```

如果你的 GPT-SoVITS 仓库、Python 环境或模型路径不同，可以通过环境变量覆盖。GPT-SoVITS 模型和虚拟环境不放入本仓库。

## 常用环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PIXEL_SOUL_AI_HOME` | `/root/ai/servers` | provider repo、venv、model 的根目录。 |
| `ASR_HOME` | `$PIXEL_SOUL_AI_HOME/qwen3-asr` | ASR server runtime 目录。 |
| `PIXEL_SOUL_ASR_PORT` | `8001` | Qwen3-ASR wrapper 端口。 |
| `PIXEL_SOUL_ASR_STREAMING` | `0` | 设置为 `1` 时启动 `qwen3_asr_streaming_wrapper:app`，并让 gateway 的设备 streaming 协议接入该 endpoint；one-shot endpoint 仍保留。 |
| `PIXEL_SOUL_ASR_WRAPPER_MODULE` | 自动选择 | 显式覆盖 ASR uvicorn app；未设置时按 `PIXEL_SOUL_ASR_STREAMING` 选择 wrapper。 |
| `QWEN3_ASR_MAX_MODEL_LEN` | `8192` | streaming ASR vLLM 上下文长度；默认值面向 8GB 级开发显存，显存更大时可调高。 |
| `PIXEL_SOUL_TTS_PORT` | `9880` | GPT-SoVITS API 端口。 |
| `PIXEL_SOUL_GATEWAY_PORT` | `8765` | gateway WebSocket 端口。 |
| `PIXEL_SOUL_LOCAL_AGENT_PROVIDER` | `mock` | 本地 stack 默认 Agent provider。 |
| `QWEN3_REPO_URL` | `https://github.com/QwenLM/Qwen3-ASR.git` | ASR 官方仓库地址。 |
| `QWEN3_REPO` | 自动推导 | 显式指定 Qwen3-ASR 仓库目录。 |
| `ASR_VENV` | 自动推导 | 显式指定 ASR venv。 |
| `QWEN3_MODEL_ID` | `Qwen/Qwen3-ASR-0.6B` | ModelScope ASR 模型 ID。 |
| `QWEN3_MODEL_DIR` | 自动推导 | 显式指定 ASR 模型目录。 |
| `GPT_SOVITS_ROOT` | `$HOME/ai/GPT-SoVITS` | GPT-SoVITS 官方仓库目录。 |
| `GPT_SOVITS_PYTHON` | `$HOME/miniconda3/envs/gpt-sovits/bin/python` | GPT-SoVITS Python 解释器。 |
| `GPT_SOVITS_GPT_PATH` | `GPT_SoVITS/pretrained_models/s1v3.ckpt` | GPT 模型路径，可相对 `GPT_SOVITS_ROOT`。 |
| `GPT_SOVITS_SOVITS_PATH` | `GPT_SoVITS/pretrained_models/v2Pro/s2Gv2ProPlus.pth` | SoVITS 模型路径，可相对 `GPT_SOVITS_ROOT`。 |
| `GPT_SOVITS_MODEL_VERSION` | `v2ProPlus` | 写入临时 `tts_infer.yaml` 的模型版本。 |
| `GPT_SOVITS_DEVICE` | `cpu` | 写入临时 `tts_infer.yaml` 的推理设备；当前公开脚本默认 CPU，避免不兼容 GPU 直接失败。 |
| `GPT_SOVITS_IS_HALF` | `false` | 写入临时 `tts_infer.yaml` 的半精度开关。 |
| `PIXEL_SOUL_VAD_PROVIDER` | `rms` | Cloud server-side endpointing provider；可设为 `silero`。 |
| `PIXEL_SOUL_VAD_MODEL_PATH` | 空 | Silero ONNX 模型路径；模型不放入仓库。 |
| `PIXEL_SOUL_SMOKE_ENDPOINT_SILENCE_MS` | `1200` | gateway smoke 在 WAV 后追加的尾静音，用于触发 Cloud endpoint。 |
| `PIP_INDEX_URL` | 阿里云 PyPI 镜像 | pip 安装源。 |

需要真实 Hermes / OpenAI-compatible Agent 时：

```bash
export PIXEL_SOUL_LOCAL_AGENT_PROVIDER=openai_chat
export API_SERVER_KEY=...
./scripts/bootstrap_local_stack.sh
```

## Smoke 验证

```bash
./scripts/smoke_local_stack.sh
```

验证内容：

- ASR `/health`：确认 Qwen3-ASR wrapper 已加载模型。
- TTS TCP：确认 GPT-SoVITS API 端口可连接。
- ASR：上传默认 wav，要求返回非空 transcript。
- TTS：输入 `你好`，要求 GPT-SoVITS `/tts` streaming 返回非空 raw PCM。
- gateway：通过真实 WebSocket 完成 `connect -> hello -> audio_stream_start -> binary PCM + 尾静音 -> server-side endpoint -> reply_text + binary PCM -> turn_done`。旧 one-shot `audio -> audio_chunk + binary` 仅作为回滚 smoke。

本地 stack 已启动后，可额外运行流式场景 smoke：

```bash
python scripts/smoke_stream_scenarios.py
```

该脚本覆盖同一 upstream stream 内连续两轮，以及首轮处理中插入 stop 音频触发 `turn_cancelled(reason=stop_text)`。

启用 streaming ASR wrapper：

```bash
PIXEL_SOUL_ASR_STREAMING=1 ./scripts/start_local_stack.sh
```

该开关同时切换本地 Qwen3-ASR provider wrapper 和 gateway 的 streaming ASR client。设备 WebSocket 的 streaming ASR 协议见 [协议说明](protocol.md)，旧 one-shot `audio` 路径仍可作为回滚路径。

注意：默认本地 stack 仍使用 one-shot Qwen3-ASR wrapper，设备侧和 gateway 协议已经按 `audio_stream_start + binary PCM` 接入。`PIXEL_SOUL_ASR_STREAMING=1` 依赖 Qwen3-ASR vLLM runtime，和 GPT-SoVITS 同机运行时可能受显存/内存限制；开发机资源不足时先保持默认 ASR wrapper，不影响验证双向音频协议和 streaming TTS 主链路。

默认 ASR wav：

```text
cloud_new/tests/wav/audio_weather1.wav
```

可覆盖：

```bash
export PIXEL_SOUL_ASR_SMOKE_WAV=/path/to/audio.wav
export PIXEL_SOUL_TTS_SMOKE_TEXT=你好
```

## 排障

端口被占用：

```bash
./scripts/status_local_stack.sh
```

脚本只会停止自己记录或可识别的 pid。端口被未知进程占用时会直接报错，不会误杀。

查看日志：

```bash
tail -f deploy/local/logs/asr.log
tail -f deploy/local/logs/gateway.log
tail -f /tmp/pixel_soul_gpt_sovits/api_9880.log
```

ASR 启动失败时优先检查：

- `QWEN3_MODEL_DIR` 是否指向真实模型目录。
- 当前机器是否有足够内存 / 显存。
- `deploy/local/logs/asr.log` 中的模型加载异常。

GPT-SoVITS 启动失败时优先检查：

- `GPT_SOVITS_ROOT` 是否指向官方仓库目录。
- `GPT_SOVITS_PYTHON` 是否指向可运行的 Python 环境。
- `GPT_SOVITS_GPT_PATH` / `GPT_SOVITS_SOVITS_PATH` 是否指向真实模型文件。
- `/tmp/pixel_soul_gpt_sovits/api_9880.log` 中的模型加载异常。

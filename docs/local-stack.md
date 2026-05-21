# 本地一键 Stack

本文说明无 Docker 本地 stack 的安装、启动、验证和排障。该路径面向 Linux / WSL 开发环境，是公开仓库的默认体验路径。

## 组成

```text
Qwen3-ASR server  :8001
CosyVoice server  :50000
Pixel Soul gateway :8765
```

三者保持独立进程。gateway 仍通过 HTTP 调用 ASR / TTS provider，不把模型塞进 gateway 进程。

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

`start_local_stack.sh` 会在 ASR / TTS wrapper 启动期加载模型。`/health` 返回 `ok=true` 表示服务进程已加载模型，而不是只检查模型目录存在。

## 默认目录

| 内容 | 默认路径 |
|---|---|
| gateway venv | `<repo>/.venv` |
| provider runtime | `$PIXEL_SOUL_AI_HOME`，默认 `/root/ai/servers` |
| ASR runtime | `$PIXEL_SOUL_AI_HOME/qwen3-asr` |
| TTS runtime | `$PIXEL_SOUL_AI_HOME/cosyvoice` |
| ASR repo | `$PIXEL_SOUL_AI_HOME/qwen3-asr/repo/Qwen3-ASR` |
| TTS repo | `$PIXEL_SOUL_AI_HOME/cosyvoice/repo/CosyVoice` |
| ASR venv | `$PIXEL_SOUL_AI_HOME/qwen3-asr/venv` |
| TTS venv | `$PIXEL_SOUL_AI_HOME/cosyvoice/venv` |
| ASR model | `$PIXEL_SOUL_AI_HOME/qwen3-asr/models/Qwen3-ASR-0.6B` |
| TTS model | `$PIXEL_SOUL_AI_HOME/cosyvoice/models/Fun-CosyVoice3-0.5B-2512` |
| 生成配置 | `deploy/local/config/` |
| pid 文件 | `deploy/local/run/` |
| 日志 | `deploy/local/logs/` |

兼容旧目录：如果默认 repo 或模型目录不存在，但检测到下列旧部署目录，脚本会直接复用，避免重复 clone 或下载。

```text
/root/ai/Qwen3-ASR
/root/ai/CosyVoice
/root/ai/servers/qwen3-asr/models/Qwen3-ASR-06B
/root/ai/servers/cosyvoice/models/Fun-CosyVoice3-0.5B-2512
```

## CosyVoice 与 Matcha-TTS

CosyVoice 官方仓库依赖 `third_party/Matcha-TTS` 子模块。当前一键路径采用：

```text
git clone --recursive
git submodule update --init --recursive
PYTHONPATH=<CosyVoice>:<CosyVoice>/third_party/Matcha-TTS:<repo>/deploy/local
```

不对 CosyVoice 仓库根目录执行 `pip install -e`，因为当前官方仓库根目录没有 `setup.py` / `pyproject.toml`。`Matcha-TTS` 也不单独作为默认 pip 包安装，而是按官方子模块路径加载。

## 常用环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PIXEL_SOUL_AI_HOME` | `/root/ai/servers` | provider repo、venv、model 的根目录。 |
| `ASR_HOME` | `$PIXEL_SOUL_AI_HOME/qwen3-asr` | ASR server runtime 目录。 |
| `TTS_HOME` | `$PIXEL_SOUL_AI_HOME/cosyvoice` | TTS server runtime 目录。 |
| `PIXEL_SOUL_ASR_PORT` | `8001` | Qwen3-ASR wrapper 端口。 |
| `PIXEL_SOUL_ASR_STREAMING` | `0` | 设置为 `1` 时启动 `qwen3_asr_streaming_wrapper:app`，并让 gateway 的设备 streaming 协议接入该 endpoint；one-shot endpoint 仍保留。 |
| `PIXEL_SOUL_ASR_WRAPPER_MODULE` | 自动选择 | 显式覆盖 ASR uvicorn app；未设置时按 `PIXEL_SOUL_ASR_STREAMING` 选择 wrapper。 |
| `PIXEL_SOUL_TTS_PORT` | `50000` | CosyVoice wrapper 端口。 |
| `PIXEL_SOUL_GATEWAY_PORT` | `8765` | gateway WebSocket 端口。 |
| `PIXEL_SOUL_LOCAL_AGENT_PROVIDER` | `mock` | 本地 stack 默认 Agent provider。 |
| `QWEN3_REPO_URL` | `https://github.com/QwenLM/Qwen3-ASR.git` | ASR 官方仓库地址。 |
| `COSYVOICE_REPO_URL` | `https://github.com/FunAudioLLM/CosyVoice.git` | TTS 官方仓库地址。 |
| `QWEN3_REPO` | 自动推导 | 显式指定 Qwen3-ASR 仓库目录。 |
| `COSYVOICE_REPO` | 自动推导 | 显式指定 CosyVoice 仓库目录。 |
| `ASR_VENV` | 自动推导 | 显式指定 ASR venv。 |
| `TTS_VENV` | 自动推导 | 显式指定 TTS venv。 |
| `QWEN3_MODEL_ID` | `Qwen/Qwen3-ASR-0.6B` | ModelScope ASR 模型 ID。 |
| `COSYVOICE_MODEL_ID` | `FunAudioLLM/Fun-CosyVoice3-0.5B-2512` | ModelScope TTS 模型 ID。 |
| `QWEN3_MODEL_DIR` | 自动推导 | 显式指定 ASR 模型目录。 |
| `COSYVOICE_MODEL_DIR` | 自动推导 | 显式指定 TTS 模型目录。 |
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

- `GET /health`：确认 ASR / TTS 模型已加载。
- ASR：上传默认 wav，要求返回非空 transcript。
- TTS：输入 `你好`，要求返回非空 wav。
- gateway：通过真实 WebSocket 完成 `connect -> hello -> audio -> audio_chunk + binary`。

启用 streaming ASR wrapper：

```bash
PIXEL_SOUL_ASR_STREAMING=1 ./scripts/start_local_stack.sh
```

该开关同时切换本地 Qwen3-ASR provider wrapper 和 gateway 的 streaming ASR client。设备 WebSocket 的 streaming ASR 协议见 [协议说明](protocol.md)，旧 one-shot `audio` 路径仍可作为回滚路径。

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

脚本只会停止自己记录的 pid。端口被未知进程占用时会直接报错，不会误杀。

查看日志：

```bash
tail -f deploy/local/logs/asr.log
tail -f deploy/local/logs/tts.log
tail -f deploy/local/logs/gateway.log
```

CosyVoice 启动失败时优先检查：

- `third_party/Matcha-TTS/matcha` 是否存在。
- `PYTHONPATH` 是否包含 CosyVoice 仓库和 `third_party/Matcha-TTS`。
- `COSYVOICE_MODEL_DIR` 是否指向真实模型目录。

ASR 启动失败时优先检查：

- `QWEN3_MODEL_DIR` 是否指向真实模型目录。
- 当前机器是否有足够内存 / 显存。
- `deploy/local/logs/asr.log` 中的模型加载异常。

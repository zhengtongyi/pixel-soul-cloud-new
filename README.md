# Pixel Soul Cloud New

`pixel-soul-cloud-new` 是 Pixel Soul Manga 设备的云端 AI 语音 gateway。它接收 ESP32-S3 设备通过 WebSocket 上传的音频，按 `ASR -> Agent -> TTS -> PCM` 编排后，把回复文本和可播放 PCM 下发给设备。

设备固件仓库：<https://gitee.com/zhengtongyi/pixel-soul-manga-esp32>

## 当前状态

- 已实现设备 WebSocket session / turn 协议。
- 已实现 `DeviceSession`、`VoicePipeline`、ASR / Agent / TTS client 分层。
- 已覆盖多轮对话、打断、主动退出、超时退出、迟到 chunk 丢弃和 busy 恢复等核心场景。
- 真实 provider 可对接 Qwen3-ASR、Hermes / OpenAI-compatible Agent、CosyVoice、GPT-SoVITS 和 VoxCPM2。
- 无 Docker 本地运行是默认主路径；默认本地 stack 是 Qwen3-ASR + CosyVoice + gateway。
- Docker Compose 降级为可选路径，只部署 cloud gateway；provider server 需要独立运行或另行配置。

本仓库不是 ESP-IDF 固件仓库，也不包含外部 AI provider 的完整部署。

## 快速开始

本地无 Docker（主路径）：

```bash
./scripts/bootstrap_local_stack.sh
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
```

默认本地 stack 由本仓库 gateway、Qwen3-ASR provider 和 CosyVoice provider 组成；脚本会创建 gateway `.venv`、provider 独立 venv、下载或复用 ModelScope 模型，并生成 `deploy/local/config/` 下的本地 provider config。模型权重、venv、日志和生成配置不放入 git。

停止本地 stack：

```bash
./scripts/stop_local_stack.sh
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
cp .env.example .env
python -m cloud_new.app.server
```

Docker Compose（可选）：

```bash
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f pixel-soul-cloud
```

Compose 只启动 gateway，默认通过 `host.docker.internal` 访问宿主机 provider，不会自动启动 Qwen3-ASR、CosyVoice、GPT-SoVITS 或其他模型服务。

默认服务地址：

```text
ws://0.0.0.0:8765
```

## 文档

| 文档 | 用途 |
|---|---|
| [docs/README.md](docs/README.md) | 文档入口和推荐阅读路径。 |
| [docs/PRD.md](docs/PRD.md) | 当前 cloud gateway 产品需求和范围边界。 |
| [docs/architecture.md](docs/architecture.md) | 系统主链路、模块职责和源码入口。 |
| [docs/usage.md](docs/usage.md) | 本地运行和设备侧最小交互流程。 |
| [docs/configuration.md](docs/configuration.md) | 环境变量、配置文件和敏感信息边界。 |
| [docs/deployment.md](docs/deployment.md) | 本地无 Docker 部署、可选 Docker Compose、provider 边界和排障。 |
| [docs/protocol.md](docs/protocol.md) | ESP32-S3 与 gateway 的 WebSocket 协议。 |
| [docs/providers.md](docs/providers.md) | ASR / Agent / TTS provider 支持矩阵。 |
| [docs/testing.md](docs/testing.md) | unittest、mock 测试和 real smoke 策略。 |

历史需求、阶段设计和旧维护笔记保存在 [docs/archive/](docs/archive/)，仅作背景参考。

## 目录结构

```text
cloud_new/
  app/       WebSocket gateway、DeviceSession、server 入口
  audio/     TTS 音频归一化，输出设备可播放 PCM
  clients/   ASR / Agent / TTS provider client
  pipeline/  VoicePipeline 编排与句子切分
  scripts/   本地启动、停止、smoke 辅助脚本
  tests/     单元测试、mock 集成测试、real smoke 入口
scripts/     仓库级安装、启动和测试脚本
deploy/      本地 stack wrapper、生成配置目录和 Docker Compose 可选配置
docs/        当前权威文档和历史归档
```

## 配置

可复制 [.env.example](.env.example) 为 `.env` 后按本地 provider 环境补充配置。真实 API key、模型权重、测试 record 和运行日志不入库。

常用配置文件：

```text
cloud_new/clients/asr_client/asr_client.config.example.json
cloud_new/clients/agent_client/agent_client.config.example.json
cloud_new/clients/tts_client/tts_client.config.example.json
```

`scripts/bootstrap_local_stack.sh` 会生成本地 stack 使用的配置：

```text
deploy/local/config/asr_client.config.json
deploy/local/config/agent_client.config.json
deploy/local/config/tts_client.config.json
```

真实部署时请复制 example 为本地 config，再通过环境变量指向本地文件：

```bash
export PIXEL_SOUL_ASR_CONFIG=cloud_new/clients/asr_client/asr_client.config.json
export PIXEL_SOUL_AGENT_CONFIG=cloud_new/clients/agent_client/agent_client.config.json
export PIXEL_SOUL_TTS_CONFIG=cloud_new/clients/tts_client/tts_client.config.json
```

完整说明见 [docs/configuration.md](docs/configuration.md)。

## 测试

默认测试优先使用 mock provider，不依赖真实模型或第三方服务：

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

真实 ASR / TTS / Agent smoke 必须通过显式环境变量开启，并只提交摘要，不提交原始 record、音频输出或模型文件。完整说明见 [docs/testing.md](docs/testing.md)。

## 可选依赖

- `websockets`：运行 WebSocket server 必需，已在 `requirements.txt` 中声明。
- `ffmpeg`：仅在启用音频增益归一化等需要外部转码的路径时需要。
- `numpy` / `torch` / `qwen_asr`：仅在启用本地 `qwen3_local` ASR provider 时需要。
- Qwen3-ASR、CosyVoice、Hermes 等 server 建议各自使用独立虚拟环境和独立模型目录运行。
- GPT-SoVITS 官方仓库：<https://github.com/RVC-Boss/GPT-SoVITS.git>。它是可选 TTS provider，不是默认本地 stack。

## 安全边界

- 不提交 `.env`、`agent.env`、真实 API key、cookie、token、签名 URL。
- 不向设备下发第三方 API key 或 `agent_session_key`。
- 模型权重、provider server 部署目录、测试 record 和运行日志放在本地运行环境，不放入代码仓库。

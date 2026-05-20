# Pixel Soul Cloud New

`pixel-soul-cloud-new` 是 Pixel Soul Manga 设备的云端 AI 服务。它接收 ESP32-S3 设备通过 WebSocket 上传的 16k PCM 音频，按 `ASR -> Agent -> TTS -> PCM` 编排后，把回复文本和可播放 PCM 下发给设备。

设备固件仓库：<https://gitee.com/zhengtongyi/pixel-soul-manga-esp32>

## 当前状态

- 已实现设备 WebSocket session / turn 协议。
- 已实现 `DeviceSession`、`VoicePipeline`、ASR/Agent/TTS client 分层。
- 已覆盖多轮对话、打断、主动退出、超时退出、迟到 chunk 丢弃和 busy 恢复等核心场景。
- 真实 provider 可对接 Qwen3-ASR server、Hermes Agent gateway、CosyVoice/GPT-SoVITS API。
- Docker Compose 是云端 gateway 的一键部署主路径；provider server 仍建议独立虚拟环境运行。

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
deploy/      Docker Compose 默认 provider 配置
```

## 快速开始

Docker Compose：

```bash
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f pixel-soul-cloud
```

容器只运行 Pixel Soul Cloud gateway。默认 Docker 配置在 `deploy/docker/config/`，通过 `host.docker.internal` 访问宿主机上的 Qwen3-ASR、Hermes 和 CosyVoice server。

Linux / WSL：

```bash
./scripts/install.sh
cp .env.example .env
./scripts/run_dev.sh
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m cloud_new.app.server
```

默认服务地址：

```text
ws://0.0.0.0:8765
```

## 配置

可复制 `.env.example` 为 `.env` 后按本地 provider 环境补充配置。真实 API key、模型权重、测试 record 和运行日志不入库。

常用配置文件：

```text
cloud_new/clients/asr_client/asr_client.config.example.json
cloud_new/clients/agent_client/agent_client.config.example.json
cloud_new/clients/tts_client/tts_client.config.example.json
```

真实部署时请复制 example 为本地 config，再通过环境变量指向本地文件：

```bash
export PIXEL_SOUL_ASR_CONFIG=cloud_new/clients/asr_client/asr_client.config.json
export PIXEL_SOUL_AGENT_CONFIG=cloud_new/clients/agent_client/agent_client.config.json
export PIXEL_SOUL_TTS_CONFIG=cloud_new/clients/tts_client/tts_client.config.json
```

## 测试

默认测试优先使用 mock provider，不依赖真实模型或第三方服务：

```bash
./scripts/run_tests.sh
```

等价手工命令：

```bash
python3 -m unittest discover -s cloud_new/tests/app
python3 -m unittest discover -s cloud_new/tests/pipeline
python3 -m unittest discover -s cloud_new/tests/asr_client
python3 -m unittest discover -s cloud_new/tests/tts_client
python3 -m unittest discover -s cloud_new/tests/agent_client
python3 -m unittest discover -s cloud_new/tests/audio
```

真实 ASR/TTS/Agent smoke 必须通过显式环境变量开启，并只提交摘要，不提交原始 record、音频输出或模型文件。

## 可选依赖

- `websockets`：运行 WebSocket server 必需，已在 `requirements.txt` 中声明。
- `ffmpeg`：仅在启用音频增益归一化等需要外部转码的路径时需要。
- `numpy` / `torch` / `qwen_asr`：仅在启用本地 `qwen3_local` ASR provider 时需要。
- Qwen3-ASR、CosyVoice、Hermes 等 server 建议各自使用独立虚拟环境和独立模型目录运行。

## 安全边界

- 不提交 `.env`、`agent.env`、真实 API key、cookie、token、签名 URL。
- 不向设备下发第三方 API key 或 `agent_session_key`。
- 模型权重、provider server 部署目录、测试 record 和运行日志放在本地运行环境，不放入代码仓库。

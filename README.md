# Pixel Soul Cloud New

`pixel-soul-cloud-new` 是 Pixel Soul Manga 设备的云端 AI 语音 gateway。它接收 ESP32-S3 设备通过 WebSocket 上传的音频，按 `ASR -> Agent -> TTS -> PCM` 编排后，把回复文本和可播放 PCM 下发给设备。

## 演示视频

[![Pixel Soul 桌面摆件 AI 语音交互演示](docs/assets/demo-cover.jpg)](https://www.bilibili.com/video/BV1LdEs62EFB/)

观看演示视频：[B站 BV1LdEs62EFB](https://www.bilibili.com/video/BV1LdEs62EFB/)

视频覆盖三页 UI 展示、AI 天气多轮对话、按键打断播报，以及 Game 页交互。

## 相关仓库

| 仓库 | 职责 | GitHub | Gitee |
| --- | --- | --- | --- |
| 云端服务 | ASR、Agent、TTS 和 provider runtime | [pixel-soul-cloud-new](https://github.com/zhengtongyi/pixel-soul-cloud-new) | [pixel-soul-cloud-new](https://gitee.com/zhengtongyi/pixel-soul-cloud-new) |
| 设备固件 | ESP32-S3 固件、设备侧协议和设备侧文档 | [pixel-soul-manga-esp32](https://github.com/zhengtongyi/pixel-soul-manga-esp32) | [pixel-soul-manga-esp32](https://gitee.com/zhengtongyi/pixel-soul-manga-esp32) |
| Pi Agent Gateway | Pi Agent gateway/provider 运行仓库 | [pixel-soul-pi-agent-gateway](https://github.com/zhengtongyi/pixel-soul-pi-agent-gateway) | [pixel-soul-pi-agent-gateway](https://gitee.com/zhengtongyi/pixel-soul-pi-agent-gateway) |

## 当前状态

- 已实现设备 WebSocket `ai-session-ws/1` session / turn 协议，流式主路径为持续上行 PCM、Cloud server-side endpointing、`output_text` JSON + 连续 binary PCM 下行。
- 已实现 `DeviceSession`、`VoicePipeline`、ASR / Agent / TTS client 分层。
- 已覆盖多轮对话、打断、主动退出、超时退出、迟到 chunk 丢弃和 busy 恢复等核心场景。
- 真实 provider 可对接 Qwen3-ASR、Hermes / OpenAI-compatible Agent、GPT-SoVITS 和 VoxCPM2。
- 无 Docker 本地 stack 是默认主路径：Qwen3-ASR server + GPT-SoVITS API + gateway。
- Docker Compose 保留为可选 gateway-only 路径。

本仓库不包含模型权重。默认一键脚本会把 provider 源码、venv、模型、日志和生成配置放在本地运行目录，不提交到 git。

## 快速开始

Linux / WSL 主路径：

```bash
./scripts/run_local_stack.sh
```

Current recommended Windows + WSL one-command path:

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action start
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action verify
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action stop
```

Default real-device ports: Qwen3 ASR `8001`, pi-agent `8787`, GPT-SoVITS `9880`, Windows gateway `8769`.

该命令会依次执行 bootstrap、start 和 smoke。默认目录为 `$PIXEL_SOUL_AI_HOME`，未设置时使用 `/root/ai/servers`。

也可以手动分步执行：

```bash
./scripts/bootstrap_local_stack.sh
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
```

停止本地 stack：

```bash
./scripts/stop_local_stack.sh
```

默认服务地址：

```text
Qwen3-ASR   http://127.0.0.1:8001
GPT-SoVITS  http://127.0.0.1:9880
gateway     ws://0.0.0.0:8765
```

Docker Compose（可选）：

```bash
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f pixel-soul-cloud
```

Compose 只启动 gateway，默认通过 `host.docker.internal` 访问宿主机 provider，不会自动启动 Qwen3-ASR、GPT-SoVITS 或其他模型服务。

## 文档

| 文档 | 用途 |
|---|---|
| [docs/README.md](docs/README.md) | 文档入口和推荐阅读路径。 |
| [docs/PRD.md](docs/PRD.md) | 当前 cloud gateway 产品需求和范围边界。 |
| [docs/architecture.md](docs/architecture.md) | 系统主链路、模块职责和源码入口。 |
| [docs/local-stack.md](docs/local-stack.md) | 无 Docker 一键本地 stack 安装、启动、smoke 和排障。 |
| [docs/usage.md](docs/usage.md) | 本地运行和设备侧最小交互流程。 |
| [docs/configuration.md](docs/configuration.md) | 环境变量、配置文件和敏感信息边界。 |
| [docs/deployment.md](docs/deployment.md) | 部署路径、Docker Compose 可选方案和 provider 边界。 |
| [docs/protocol.md](docs/protocol.md) | ESP32-S3 与 gateway 的 WebSocket 协议。 |
| [docs/providers.md](docs/providers.md) | ASR / Agent / TTS provider 支持矩阵。 |
| [docs/testing.md](docs/testing.md) | unittest、mock 测试和 real smoke 策略。 |

模块过程文档与源码同目录，主要记录各模块的具体职责、逻辑说明和实现演进。历史需求、阶段设计和旧维护笔记保存在 [docs/archive/](docs/archive/)，仅作背景参考。

## 目录结构

```text
cloud_new/
  app/       WebSocket gateway、DeviceSession、server 入口
  audio/     TTS 音频归一化，输出设备可播放 PCM
  clients/   ASR / Agent / TTS provider client
  pipeline/  VoicePipeline 编排与句子切分
  tests/     单元测试、mock 集成测试、real smoke 入口
deploy/      本地 stack wrapper、生成配置目录和 Docker Compose 可选配置
docs/        当前权威文档和历史归档
scripts/     仓库级安装、启动、停止、smoke 和测试脚本
```

## 测试

默认测试使用 mock provider，不依赖真实模型或第三方服务：

```bash
./scripts/run_tests.sh
```

真实本地 stack 验证：

```bash
./scripts/smoke_local_stack.sh
```

完整说明见 [docs/testing.md](docs/testing.md)。

## 安全边界

- 不提交 `.env`、`agent.env`、真实 API key、cookie、token、签名 URL。
- 不向设备下发第三方 API key 或 Cloud 内部 `agent_session_key`。
- 模型权重、provider server 部署目录、测试 record 和运行日志放在本地运行环境，不放入代码仓库。

# 使用说明

本文说明如何在本地运行 Pixel Soul Cloud gateway，并完成设备侧的最小交互。

## 环境要求

- Python 3.11 或兼容运行环境。
- 安装 [requirements.txt](../requirements.txt) 中的核心依赖。
- 主路径：本地无 Docker stack，默认包含 Qwen3 ASR + GPT-SoVITS + gateway。
- 可选：外部 ASR / Agent / TTS provider 服务。
- 可选：ESP32-S3 设备或 WebSocket 客户端。

核心 gateway 依赖主要是 `websockets`。本地 Qwen3 ASR 和 GPT-SoVITS 是默认 stack provider。

## 一键运行

本地无 Docker（主路径）：

```bash
./scripts/run_local_stack.sh
```

该脚本会安装 gateway 依赖、准备 Qwen3 ASR 独立虚拟环境、下载或复用 ASR 模型、生成本地 provider config、检查 GPT-SoVITS API、启动 gateway，并执行 smoke。模型和 venv 默认放在 `$PIXEL_SOUL_AI_HOME`，未设置时为 `/root/ai/servers`。

分步运行：

```bash
./scripts/bootstrap_local_stack.sh
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
./scripts/smoke_local_stack.sh
```

完整说明见 [本地一键 Stack](local-stack.md)。

仅运行 gateway 时可手工安装：

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## 启动本地 stack

Linux / WSL：

```bash
./scripts/start_local_stack.sh
./scripts/status_local_stack.sh
```

停止：

```bash
./scripts/stop_local_stack.sh
```

本地 stack 默认端口：

```text
Qwen3 ASR  http://127.0.0.1:8001
GPT-SoVITS http://127.0.0.1:9880
gateway    ws://0.0.0.0:8765
```

仅 gateway 手工启动：

```bash
python -m cloud_new.app.server
```

Windows PowerShell：

```powershell
python -m cloud_new.app.server
```

默认监听：

```text
ws://0.0.0.0:8765
```

可通过环境变量覆盖：

```bash
export CLOUD_NEW_HOST=0.0.0.0
export CLOUD_NEW_PORT=8765
export CLOUD_NEW_IDLE_TIMEOUT_S=45
```

## Docker Compose（可选）

```bash
cp .env.example .env
docker compose build
docker compose up -d
docker compose logs -f pixel-soul-cloud
```

Docker Compose 只启动 gateway。默认 Docker 配置通过 `host.docker.internal` 访问宿主机上的 ASR / Agent / TTS provider；不会自动启动 Qwen3 ASR、GPT-SoVITS 或其他外部模型服务。

## 最小交互流程

设备侧按以下顺序通信：

```text
1. 建立 WebSocket 连接
2. 发送 session_start JSON
3. 接收 session_start_ack
4. 可选发送 wake_start JSON，通知本地 WakeNet 已触发
5. 持续发送 binary input audio
6. 接收 turn_new
7. 接收 output_text
8. 接收连续 binary output audio 并播放
9. 可选：KEY 单击时发送 turn_terminate，接收 turn_terminate_ack
10. 正常播放完成时接收 turn_done
11. 继续持续上行下一轮音频，或发送 session_close
```

完整字段见 [WebSocket 协议](protocol.md)。

## 设备侧注意事项

- `client_id` 是设备或客户端身份，建议保持稳定。
- `session_start_ack.accepted=true` 表示 AI session active。
- `wake_start` 没有 ACK，也不是 binary PCM 的前置条件；`cold_start_warmup=true` 时 Server 会尝试下发一次 `wake_greeting` turn，缺省或 `false` 时只记录唤醒通知。
- `wake_start` 发送失败后设备不要继续盲目上传本次 PCM，应按 session 错误策略处理。
- session active 后的 binary 音频按 `session_start_ack.input_media_config` 解释。
- 下行 `output_text` 只更新文本展示；下行音频是独立连续 binary PCM。
- 收到新 `turn_new` 时，设备应把旧 output context 视为已被隐式替换。
- KEY 单击可发送 `turn_terminate(reason="key_click")` 主动终止当前 turn；设备不需要等待 `turn_terminate_ack` 才停止本地播放，session 保持 active。
- `session_close` 结束 session；BOOT 后长期无 WakeNet 收到 `input_audio_idle_timeout` 是正常收口。

## 音频格式

| 方向 | 支持值 |
|---|---|
| 输入格式 | `pcm_s16le`、`wav` |
| 输出格式 | `pcm_s16le` |
| 采样率 | `16000`、`24000`、`48000` |
| 声道 | `1` |
| 位深 | `16` |

设备应按 `session_start_ack.output_media_config` 播放下行独立 binary PCM；主路径不依赖 `audio_chunk` 元数据决定播放格式。

## 下一步

- 对接设备协议：阅读 [WebSocket 协议](protocol.md)。
- 配置真实 provider：阅读 [配置说明](configuration.md) 和 [Provider 说明](providers.md)。
- 部署 gateway：优先阅读 [部署说明](deployment.md) 的本地无 Docker 路径；Docker Compose 仅作为可选路径。
- 验证修改：阅读 [测试说明](testing.md)。

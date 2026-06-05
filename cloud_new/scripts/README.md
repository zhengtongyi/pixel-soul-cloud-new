# cloud_new scripts

本目录放置本地开发和联调用的服务管理脚本。当前推荐部署形态是：

```text
ASR / TTS:       Ubuntu-24.04-PIXEL WSL
Agent / Gateway: Windows
ESP32 WebSocket: ws://<Windows LAN IP>:8769
```

默认端口：

```text
ASR(Qwen3):     127.0.0.1:8001
Hermes optional: 127.0.0.1:8645
TTS:            127.0.0.1:9880
Windows gateway 0.0.0.0:8769
pi-agent gateway 127.0.0.1:8787
```

## 本地文本分类模型

Gateway 默认使用 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` 做全量 ASR final 控制意图分类。首次使用前先准备依赖、模型缓存和训练后的分类头：

```powershell
python -m pip install -r requirements-local-classifier.txt
$env:HF_ENDPOINT="https://hf-mirror.com"
python -m cloud_new.scripts.download_local_classifier_model
python -m cloud_new.scripts.train_local_control_classifier
python -m cloud_new.scripts.benchmark_local_control_classifier
```

默认产物：

```text
deploy\local\models\hf
deploy\local\models\control_intent_minilm.joblib
```

Gateway cold start should prefer a local snapshot path and avoid HuggingFace by default:

```text
PIXEL_SOUL_LOCAL_CLASSIFIER_MODEL_PATH=deploy/local/models/hf/models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/snapshots/e8f8c211226b894fcb81acc59f3b34ba3efd5f42
PIXEL_SOUL_LOCAL_CLASSIFIER_REMOTE_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
PIXEL_SOUL_LOCAL_CLASSIFIER_CACHE_DIR=deploy/local/models/hf
PIXEL_SOUL_LOCAL_CLASSIFIER_ALLOW_DOWNLOAD=false
PIXEL_SOUL_LOCAL_CLASSIFIER_ARTIFACT=deploy/local/models/control_intent_minilm.joblib
PIXEL_SOUL_LOCAL_CLASSIFIER_DEVICE=cpu
```

Only enable remote download when bootstrapping or repairing the local model:

```text
PIXEL_SOUL_LOCAL_CLASSIFIER_ALLOW_DOWNLOAD=true
```

如果分类模型影响 GPT-SoVITS GPU 显存，设置：

```text
PIXEL_SOUL_LOCAL_CLASSIFIER_DEVICE=cpu
```

## 一键管理

从仓库根目录执行：

```powershell
cd D:\Tools\ESP-IDF\projects\worktrees\pixel-soul-cloud-new-asr-streaming
```

查看状态：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action status
```

一键启动 `Ubuntu-24.04-PIXEL` 内的 ASR / TTS、Windows 侧 pi-agent gateway，并启动 Windows gateway：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action start
```

一键只启动 ASR / pi-agent gateway / TTS，不启动 Windows gateway：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action start -SkipGateway
```

一键停止服务，包括 Windows gateway、WSL 内 ASR / Hermes Agent / TTS，以及 pi-agent gateway：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action stop
```

注意：`stop` 只停止服务，不会关闭 `Ubuntu-24.04-PIXEL` WSL 实例。

一键重启：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action restart
```

轻量验证 WebSocket 握手：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action verify
```

完整验证握手和单轮真实音频：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action verify -Full
```

常用参数：

```powershell
# 指定 gateway 端口
-GatewayPort 8769

# 指定 gateway 监听地址
-GatewayHost 0.0.0.0

# 指定 pi-agent gateway 端口
-PiAgentPort 8787

# 指定 pi-agent profile 目录
-PiAgentProfile D:\path\to\profile

# 指定 pi-agent 助手人格文件
-PiAgentAssistantFile D:\path\to\assistant.md

# 指定 pi-agent 用户画像文件
-PiAgentUserFile D:\path\to\user.md

# 指定 pi-agent 专属 env 文件
-PiAgentEnvFile D:\path\to\pi_agent_gateway.env

# 指定 WSL 实例
-WslDistro Ubuntu-24.04-PIXEL

# 指定 Windows gateway 日志目录
-RuntimeDir D:\Tools\ESP-IDF\projects\worktrees\pixel-soul-cloud-new-asr-streaming\deploy\local\logs

# 指定 Agent 配置；默认已使用 deploy\local\config\agent_client.config.json 指向 pi-agent
-AgentConfig D:\path\to\agent_client.custom.config.json

# start 时显式启动 Hermes Agent（默认不启动）
-StartHermes

# stop/restart 时跳过 pi-agent gateway
-SkipPiAgent

# start 时跳过 Hermes Agent
-SkipHermes

# start 时跳过 Windows gateway
-SkipGateway
```

## 单服务管理

这些命令用于排障时单独启动或停止某个服务。

启动 ASR：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/start_qwen3_asr_api.sh"
```

停止 ASR：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/stop_qwen3_asr_api.sh"
```

启动 Hermes Agent：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/start_hermes_gateway.sh"
```

停止 Hermes Agent：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/stop_hermes_gateway.sh"
```

启动 TTS：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/start_gpt_sovits_api.sh"
```

默认 GPT-SoVITS 会使用：

```text
GPT_SOVITS_DEVICE=cuda
GPT_SOVITS_IS_HALF=true
```

如果要临时回退 CPU，可在本地 `.env` 或启动 shell 中覆盖这两个变量。TTS 配置默认 `sample_steps=16`、`if_sr=false`，优先保证设备侧低延迟。

停止 TTS：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "cd /mnt/d/Tools/ESP-IDF/projects/worktrees/pixel-soul-cloud-new-asr-streaming && bash cloud_new/scripts/stop_gpt_sovits_api.sh"
```

启动 Windows gateway：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\start_gateway_windows.ps1 -Port 8769
```

停止 Windows gateway：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\stop_gateway_windows.ps1 -Port 8769
```

## pi-agent gateway

pi-agent gateway 是独立的 Windows 侧 provider gateway，默认端口 `8787`。统一脚本的 `start` 默认会启动 pi-agent gateway，`stop/restart` 默认会一起停止 pi-agent gateway。pi-agent 默认读取专属 env 文件里的 `PI_AGENT_DEEPSEEK_API_KEY`，脚本会把它映射给 runtime profile 需要的 `DEEPSEEK_API_KEY`。`API_SERVER_KEY` 只属于 Hermes gateway，不用于 pi-agent。

默认 profile 是当前仓库内的良子实例：

```text
cloud_new\scripts\pi_agent_profiles\liangzi
```

这个 profile 包含独立的 `profile.json`、`assistant.md`、`user.md`、`skills\` 和 `extensions\`。启动脚本会把 profile 复制到 runtime 目录，再由 pi-agent gateway 合并：

```text
assistant.md + user.md -> runtime\assistant.md
```

也就是说用户画像由 `user.md` 隔离，不需要修改 `pixel-soul-pi-agent-gateway` 仓库，也不会在 cloud_new 里手动拼接用户信息。

专属 env 模板：

```text
cloud_new\scripts\pi_agent_gateway.env.example
```

本机真实 env 路径：

```text
deploy\local\config\pi_agent_gateway.env
```

真实 env 至少需要：

```text
PI_AGENT_DEEPSEEK_API_KEY=你的_pi_agent_key
```

启动脚本会把专属 env 写入 runtime profile：

```text
deploy\local\logs\pi_agent_profile_8787\.env
```

这样 pi-agent 实例使用自己的 profile `.env` 运行，不依赖 cloud_new 根 `.env`，也不会读取 Hermes 的 `API_SERVER_KEY`。

当前仓库默认提供 pi-agent 助手人格文件：

```text
cloud_new\scripts\pi_agent_profiles\liangzi\assistant.md
```

当前仓库默认提供 pi-agent 用户画像文件：

```text
cloud_new\scripts\pi_agent_profiles\liangzi\user.md
```

启动 pi-agent gateway 时，脚本会复制 profile 内的 `assistant.md` 和 `user.md`。需要本机临时覆盖助手人格时，可创建 `deploy\local\config\pi_agent_assistant.md`；需要覆盖用户画像时，启动脚本传 `-UserFile D:\path\to\user.md`，统一脚本传 `-PiAgentUserFile D:\path\to\user.md`。本轮没有做 Agent 文本流后处理、emoji 清洗或英文替换。

通过统一脚本启动：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action start
```

通过统一脚本停止：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\manage_cloud_stack_windows.ps1 -Action stop
```

启动：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\start_pi_agent_gateway.ps1
```

停止：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\stop_pi_agent_gateway.ps1
```

Windows gateway 指向 pi-agent 的示例：

```powershell
powershell -ExecutionPolicy Bypass -File .\cloud_new\scripts\start_gateway_windows.ps1 -Port 8769 -AgentConfig D:\path\to\agent_client.pi_agent.config.json
```

## 日志位置

Windows gateway：

```text
deploy\local\logs\gateway_windows.out.log
deploy\local\logs\gateway_windows.err.log
deploy\local\logs\gateway_windows.pid
```

ASR：

```text
deploy\local\logs\asr.log
```

Hermes Agent：

```text
/tmp/pixel_soul_hermes/gateway_8645.log
```

TTS：

```text
/tmp/pixel_soul_gpt_sovits/api_9880.log
```

Mock 验证记录：

```text
cloud_new\tests\_artifacts\
```

## 状态排查

Windows 可见端口：

```powershell
Get-NetTCPConnection -State Listen |
  Where-Object { $_.LocalPort -in 8001,8645,8769,8787,9880 } |
  Select-Object LocalAddress,LocalPort,OwningProcess |
  Format-Table -AutoSize
```

WSL 内端口：

```powershell
wsl -d Ubuntu-24.04-PIXEL -- bash -lc "ss -lntp | grep -E ':(8001|8645|9880)\b' || true"
```

WSL 实例状态：

```powershell
wsl -l -v
```

## 注意事项

- 不要手动把 API key 打到日志或 README。
- 默认 `stop` 脚本只停止服务，不关闭 `Ubuntu-24.04-PIXEL`。
- Windows gateway 默认读取 `deploy\local\config\agent_client.config.json`，当前默认指向 pi-agent gateway。
- 如果端口被占用，先用 `-Action status` 找到占用进程，再按对应脚本停止。
- `verify -Full` 会真实请求 ASR / Agent / TTS，比握手验证更慢，也会产生下行音频记录。

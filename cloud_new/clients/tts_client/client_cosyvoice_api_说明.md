# client_cosyvoice_api 工作说明

`client_cosyvoice_api.py` 是 `cloud_new` 的 CosyVoice HTTP provider。它接收文本，按配置拼装 multipart 请求，调用已经启动的 CosyVoice server，并返回 WAV bytes 或文件路径。

## 业务职责

1. 接收统一的 `TtsRequest`。
2. 校验文本、输出模式和最大长度。
3. 根据 `voice_id` 选择 prompt 文本和 prompt wav。
4. 通过 multipart HTTP POST 调用 `/v1/audio/speech`。
5. 校验响应必须是非空音频，而不是 JSON 错误。
6. 返回统一的 `TtsResult`。
7. 使用单 worker 队列串行请求，并支持空闲保温。

## 请求路径

```text
-----------------------------+
| TtsRequest(text, voice_id)  |
+--------------+--------------+
               |
               v
| validate_tts_request()      |
+--------------+--------------+
               |
               v
| select CosyVoice preset     |
+--------------+--------------+
               |
               v
| POST /v1/audio/speech       |
+--------------+--------------+
               |
               v
| TtsResult(audio wav)        |
```

## 配置

推荐默认配置：

```json
{
  "default_provider": "cosyvoice_api",
  "providers": {
    "cosyvoice_api": {
      "url": "http://127.0.0.1:50000",
      "model_version": "Fun-CosyVoice3-0.5B-2512",
      "default_voice_id": "default",
      "default_format": "wav",
      "max_text_chars": 120,
      "max_queue_size": 1,
      "timeout_s": 240,
      "warmup_interval_s": 10,
      "voices": {
        "default": {
          "prompt_wav_path": "voice/voice0_template.wav",
          "prompt_text": "You are a helpful assistant.<|endofprompt|>希望你以后能够做的比我还好呦。"
        }
      }
    }
  }
}
```

`prompt_text` 保留 CosyVoice3 要求的 `<|endofprompt|>`。如果服务端 wrapper 收到普通 prompt，也会补齐前缀；配置里显式写出是为了让问题更容易定位。

公开仓库中的 `voice/voice0_template.wav` 只作为可运行示例。真实部署时建议复制 `tts_client.config.example.json` 为本地 `tts_client.config.json`，再把 `prompt_wav_path` 改成本机 provider 环境中的音色样本路径；本地配置文件不提交。

## 保温逻辑

`warmup_interval_s > 0` 时，client 在空闲超过间隔后用固定文本 `你好` 发起一次低优先级请求。

保温不会进入公开请求队列；如果真实请求正在执行，或队列里已有真实请求，保温会直接跳过。

## 运行边界

`cosyvoice_api` 只管理 HTTP 请求，不负责启动/停止 CosyVoice server。server 的虚拟环境、模型目录和生命周期属于部署层。

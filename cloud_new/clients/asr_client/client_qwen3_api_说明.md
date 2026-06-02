# client_qwen3_api 工作说明

`client_qwen3_api.py` 是 `cloud_new` 的 Qwen3-ASR HTTP provider。它不加载本地模型，只负责把 `AsrRequest` 里的音频交给已经启动的 ASR server。

## 业务职责

1. 接收统一的 `AsrRequest`。
2. 校验 `audio_path` / `audio_bytes` 输入。
3. 将 `pcm_s16le` 或 `wav` 统一物化成临时 WAV 文件。
4. 通过 multipart HTTP POST 调用 `/v1/audio/transcriptions`。
5. 将 JSON 响应转换成统一的 `AsrResult`。
6. 使用单 worker 队列串行请求，避免同时压垮 GPU server。

## 请求路径

```text
-----------------------------+
| AsrRequest                  |
+--------------+--------------+
               |
               v
| validate_audio_source()     |
+--------------+--------------+
               |
               v
| asyncio.Queue               |
+--------------+--------------+
               |
               v
| materialize_wav_file()      |
+--------------+--------------+
               |
               v
| POST /v1/audio/transcriptions |
+--------------+--------------+
               |
               v
| AsrResult                   |
```

## 配置

`asr_client.config.json` 中推荐使用：

```json
{
  "default_provider": "qwen3_api",
  "providers": {
    "qwen3_api": {
      "url": "http://127.0.0.1:8001",
      "model": "Qwen3-ASR-06B",
      "language": null,
      "timeout_s": 120,
      "max_queue_size": 2,
      "streaming_enabled": false
    }
  }
}
```

`language` 是 provider 级配置；默认不传，让 Qwen3-ASR 自己识别。当前没有把语言做成单次请求覆盖项。

`streaming_enabled=false` 时，DeviceSession 会缓存设备上行 PCM，并在 300ms 上行断流后通过 `/v1/audio/transcriptions` 做一次性识别。`true` 时会启用 Qwen3 streaming wrapper 和 streaming ASR session；该模式对 GPU/显存占用更高。

## 返回与日志

`provider_info.raw` 中记录：

- `queue_wait_ms`
- `audio_prepare_ms`
- `provider_latency_ms`
- `server_elapsed_ms`
- `language`
- `bytes_len`
- `endpoint`

这些字段用于性能分析和 smoke 记录，不作为上层业务稳定协议。

## 运行边界

`qwen3_api` 只管理 HTTP 调用，不负责启动/停止 Qwen3-ASR server。server 的虚拟环境、模型目录和生命周期属于部署层。

---
name: memory
description: 当用户要求记住、忘记、更新偏好，或者持久用户上下文会改善后续回答时使用。
---

# 记忆

按正常 Pi 工具方式使用记忆工具：

- `memory_find`：回答依赖用户稳定偏好、习惯、事实或设备设置的问题前，先检索已有记忆。
- `memory_upsert`：保存持久偏好、事实、习惯、关系或设备设置。
- `memory_delete`：当用户要求忘记、删除或更正某条记忆时使用。

记忆分类保持简单：`preference`、`fact`、`habit`、`relationship`、`device`、`other`。

敏感级别：

- `normal`：可以安全用于用户画像摘要。
- `sensitive`：可以存储，但只有直接相关时才提及。
- `secret`：普通回答里不要复述。

不要保存一次性请求、临时情绪或只对当前轮有用的信息。优先更新已有 key，避免创建重复记忆。

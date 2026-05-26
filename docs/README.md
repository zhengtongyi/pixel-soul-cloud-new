# Pixel Soul Cloud 文档

这里是 `pixel-soul-cloud-new` 的当前权威文档入口。主文档面向读者、设备端对接者、部署人员和贡献者；模块过程文档与源码同目录，历史需求和阶段性设计材料保存在 [archive/](archive/) 中，仅作背景参考。

## 推荐阅读路径

- 新读者：先看仓库 [README](../README.md)，再看 [本地一键 Stack](local-stack.md)、[使用说明](usage.md) 和 [架构说明](architecture.md)。
- 设备端对接：看 [WebSocket 协议](protocol.md)，再看 [使用说明](usage.md)。
- 部署人员：优先看 [本地一键 Stack](local-stack.md)，再看 [部署说明](deployment.md)、[配置说明](configuration.md) 和 [Provider 说明](providers.md)。
- 贡献者：看 [架构说明](architecture.md)、[测试说明](testing.md) 和 [Provider 说明](providers.md)。

## 主文档

| 文档 | 用途 |
|---|---|
| [PRD](PRD.md) | 当前 cloud gateway 的产品需求、功能范围和边界。 |
| [架构说明](architecture.md) | 系统主链路、模块职责和源码入口。 |
| [本地一键 Stack](local-stack.md) | 无 Docker 本地 stack 安装、启动、smoke 和排障。 |
| [使用说明](usage.md) | 本地运行、最小交互流程和设备侧注意事项。 |
| [配置说明](configuration.md) | 环境变量、配置文件加载顺序和敏感信息边界。 |
| [部署说明](deployment.md) | 本地无 Docker 部署、可选 Docker Compose、外部 provider 边界和常见排障。 |
| [WebSocket 协议](protocol.md) | 设备与 gateway 的消息、状态机和音频格式约定。 |
| [Provider 说明](providers.md) | ASR / Agent / TTS provider 支持矩阵和配置入口。 |
| [测试说明](testing.md) | unittest、mock 测试、real smoke 和场景记录规则。 |
| [ADR 0001](adr/0001-streaming-audio-plane.md) | 历史流式音频决策，已被 ADR 0002 取代。 |
| [ADR 0002](adr/0002-ai-session-ws-1.md) | 当前外部设备协议收敛为 `ai-session-ws/1` 的决策。 |

## 归档文档

[archive/](archive/) 中保存历史业务需求、阶段设计和旧说明。归档文档可能与当前源码不完全一致；实现行为以当前源码和主文档为准。

模块目录下的过程文档主要覆盖具体职责、内部逻辑说明和实现演进，适合需要追溯设计取舍时阅读，不作为当前接口契约。

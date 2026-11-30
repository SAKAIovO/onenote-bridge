# OneNote Bridge

OneNote Bridge 是面向 Windows 桌面版 OneNote 的本地知识库服务。OneNote 保存原始笔记，SQLite 保存可重建的检索索引，Agent 通过 MCP 标准输入输出连接。

## 开发状态

当前提交建立 v0.1 仓库和依赖基线。COM 适配器、索引、MCP 服务和写入流程将在功能分支中实现。

## 准备开发环境

需要 Windows 10 或 11、Microsoft OneNote 桌面版、Python 3.11 及以上版本和 uv。在项目根目录安装锁定的开发依赖。

```powershell
uv sync --locked --python 3.12
```

## 数据存储

v0.1 约定将索引、写前 XML 快照和日志放在用户的 `%LOCALAPPDATA%\OneNoteBridge\`。工作区仅用于代码和合成测试数据。写入默认关闭，首次全量索引由用户主动触发。

[架构](docs/ARCHITECTURE.md) · [贡献指南](CONTRIBUTING.md) · [安全说明](docs/SECURITY.md) · [许可证状态](docs/OPEN_SOURCE_READINESS.md)

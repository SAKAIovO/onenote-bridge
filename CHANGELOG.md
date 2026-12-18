# Changelog

## 0.1.1

- 每次操作结束后释放 OneNote COM 连接，避免长驻 MCP 进程持有失效连接或占用 OneNote 进程。
- 统一全部 MCP 读取与索引工具的预期错误为结构化 `ToolError`，与 CLI 诊断保持一致，保留“不存在与不可访问返回相同诊断”的隐私边界并隐藏异常栈。
- 采用 MIT 开源许可证，补全 `pyproject.toml` 元数据与 `pydantic` 直接依赖声明，同步更新构建校验脚本以验证 wheel/sdist 中的 `LICENSE`。
- 优化 `README.md` 快速安装与 MCP 接入指南，清理私有开发阶段文案并补充安全问题反馈入口。

## 0.1.0

- Windows Office 16 COM 读取、OneNote XML 解析、SQLite 增量索引、中文检索和 MCP 读取工具。
- CLI 支持诊断、索引管理、实时读取、搜索，以及创建页面和追加纯文本。
- 创建和追加均只新增正文。可选标题作为建议返回，用户在 OneNote 中手动命名。创建回执分别记录页面、正文和标题状态。
- 默认只读，提交需使用已批准的一次性预览。Bridge 在更新前备份原始 XML，在写入后核对正文和操作标记。
- 通过合成 COM 测试、真实临时笔记本测试和 Windows CI 配置进行发布前验证。真实 Office 测试需显式启用。

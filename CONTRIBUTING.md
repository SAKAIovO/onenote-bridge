# 参与开发

从 `main` 创建功能或修复分支。v0.1 在 `feat/v0.1-implementation` 上开发。依赖变更请同步更新 `pyproject.toml` 和 `uv.lock`。

按功能阶段提交。显式暂存相关路径，检查 `git status --short`、`git diff --check` 和 `git diff --cached`，提交后检查日志及工作树。通过指向 `main` 的 Pull Request 交付。

测试 fixture 使用虚构的页面内容、对象 ID 和链接。真实 OneNote 集成测试在当前用户的 Windows 桌面会话运行。写入集成测试还需要维护者指定 `ONENOTE_TEST_SECTION_ID`。

# 参与开发

新功能与修复请基于 `main` 创建独立功能分支，完成后提交 Pull Request 合入 `main`。依赖变更同步维护 `pyproject.toml` 和 `uv.lock`。按功能使用 Conventional Commits，明确暂存路径，提交前检查 `git diff --check`、`git diff --cached` 和工作树。本项目遵循 [MIT License](LICENSE)。

## Agent 接口边界

新增操作先在核心服务实现权限、目标完整性和适用的审计规则，再接入 MCP 和 CLI。所有 SQLite 连接、查询、事务及表迁移放入 `storage/`。接口适配器只传领域参数和返回结果，禁止直接使用数据库、接受任意 SQL、返回数据库文件或添加绕过核权的调试端点。普通日志避免记录页面 XML、正文和写入参数。测试内部存储只使用合成内容和专用临时目录，ACL 测试通过独立的 `LOCALAPPDATA` 或内部注入路径运行。

## 本地检查

在 Windows 仓库根目录执行：

```powershell
uv sync --locked --python 3.12
uv run --locked ruff check .
uv run --locked pytest -q --strict-markers -m "not integration"
python tools/build_candidate.py build/my-new-candidate
```

普通测试使用临时 SQLite、合成 XML 和可控的 OneNote 适配器。在 Windows STA 线程上验证调用路径，无需安装或启动 OneNote。MCP 测试覆盖工具分派和实际 stdio 子进程。索引测试覆盖 FTS5 和子串降级路径。加入回归测试时只使用虚构的页面、对象 ID 和链接。

## 本地真实 COM 测试

需要已安装并可连接的 Office 16 桌面 OneNote、交互式 Windows 用户会话、可写的本地临时目录，以及创建本地笔记本的权限。普通 `pytest` 会跳过此项。单独启用：

```powershell
$env:ONENOTE_RUN_INTEGRATION = '1'
try {
    uv run --locked pytest -q --strict-markers -m integration
} finally {
    Remove-Item Env:\ONENOTE_RUN_INTEGRATION -ErrorAction SilentlyContinue
}
```

测试每次创建唯一的临时目录、笔记本、分区、索引与备份。从 COM 层级核实笔记本路径和分区归属后才创建测试页面。它经 MCP 创建、经 CLI 追加、回读、逐字节核对备份，并分别验证过期预览和原生日期冲突。写入开关只在测试进程内临时设置。退出时非强制关闭专用笔记本并清理目录。异常中断或路径归属核验失败时，需手动核对以 `OneNoteBridge-test-` 开头的临时目录。此测试不接受现有分区 ID。

若桌面会话不允许自动创建隔离笔记本，可在 OneNote 中手工创建新的本地临时笔记本及分区，通过 `list_sections` 核实归属。按照 README 对该分区创建虚构页面、追加两行文本、比较写前备份与原页，再尝试提交已使用的预览 ID。最后只关闭并清理自己创建的测试笔记本。

标题隔离回归使用两个独立 STA 客户端。第二个客户端原生改名并读回，Bridge 随后提交正文。原覆盖窗口可用以下命令单独复核。核对输出中的相同时间戳、外部标题和正文审计结果。

```powershell
$env:ONENOTE_RUN_INTEGRATION = '1'
.\.venv\Scripts\python.exe -m pytest -qs --runxfail 'tests/test_live_onenote.py::test_real_concurrent_title[after_final_check]'
```

## CI 与发布

`Windows CI` 在 push 和 pull request 上运行。Windows Hosted Runner 使用 Python 3.11 与 3.12，通过锁文件安装依赖，运行 Ruff，构建 sdist 和 wheel，在测试环境安装 wheel、检查入口并运行全部非集成测试。真实 Office 场景留在本地桌面运行。

从已验证工作区运行 `python tools/build_candidate.py <尚不存在的输出目录>`。此命令分别构建 wheel 和 sdist，逐文件对照工作区，再从 sdist 独立重建并对照 wheel。成功后在该目录写入 `candidate.json`，包含版本、候选标志和两个归档的 SHA-256。交付时只使用该清单对应的文件。每次选择新目录，构建器会拒绝已有目录及仓库 `dist/`。工作区存在未提交修改时，清单只对应这次候选。正式版本的提交、标签和发布由维护者决定。

交付前检查 wheel 和 sdist 清单、Git 暂存区与忽略规则。保留可核查的测试计数、提交 ID 和未验证项。不得提交个人 SQLite、XML、备份、笔记本、日志或凭据。许可与依赖信息见 [LICENSE](LICENSE) 和 [第三方依赖](docs/THIRD_PARTY_DEPENDENCIES.md)。

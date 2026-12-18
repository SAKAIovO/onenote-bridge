# OneNote Bridge

OneNote Bridge 为 Windows 桌面版 Microsoft OneNote 提供纯本地 CLI 与 MCP（Model Context Protocol）知识库接口。通过 OneNote COM 自动化与本地 SQLite 全文索引，让 Claude、Codex、Cursor 等 Agent 在本地检索、阅读并在你明确确认后追加或新建笔记——无需注册 Azure 应用、无需 Graph API 或云端账号。

## 核心特点

- **纯本地运行**：OneNote 保存原始笔记，SQLite 仅作本地检索索引，CLI 与 MCP 共用同一套业务逻辑。
- **实时权限核对**：支持浏览笔记本、分区（含分区组）和页面，读取实时 Markdown / 结构化内容、获取原页 `onenote:` 链接、中文双字与 FTS5 全文检索以及相关页面查找；受密码保护/加密分区即使已解锁也始终排除。
- **默认只读与受控写入**：默认 `ONENOTE_WRITE_ENABLED=0`；新建页面与追加纯文本均强制走 `dry_run` 预览 + 一次性 `preview_id` 确认，并在更新前保存受 Windows DACL 保护的完整 XML 快照与持久化操作日志。

## 运行前提

- **操作系统**：Windows 10 / 11
- **OneNote 客户端**：当前 Windows 桌面会话可打开的 **Microsoft OneNote 桌面版（Office 16，已注册 COM）**。不支持已停更的 UWP 版 OneNote for Windows 10。
- **Python**：3.11 或以上（已在 Windows 的 Python 3.11、3.12 上验证；若仓库路径或用户名包含中文等非 ASCII 字符，建议直接安装 Release wheel 或使用 Python 3.12+）。

## 快速安装

### 方式一：直接安装 Release Wheel（推荐普通用户）

从 [GitHub Releases](https://github.com/SAKAIovO/onenote-bridge/releases) 下载最新 `onenote_bridge-<version>-py3-none-any.whl`，使用 `uv` 或虚拟环境 `pip` 安装：

```powershell
# 使用 uv（推荐，自动注册 onenote-bridge 命令）
uv tool install --python 3.12 .\onenote_bridge-0.1.1-py3-none-any.whl

# 或使用独立虚拟环境 + pip
python -m venv C:\tools\onenote-bridge-venv
C:\tools\onenote-bridge-venv\Scripts\pip.exe install .\onenote_bridge-0.1.1-py3-none-any.whl
```

### 方式二：从源码安装（适合开发与二次修改）

需要提前安装 [uv](https://docs.astral.sh/uv/)，在仓库根目录运行：

```powershell
uv sync --locked --python 3.12
.\.venv\Scripts\Activate.ps1
```

### 首次连通性检查与建索引

先确保桌面版 OneNote 已在当前 Windows 会话中打开，然后执行：

```powershell
onenote-bridge doctor
onenote-bridge index refresh
onenote-bridge index status
```

检查 `doctor` 输出中的 `onenote_connected` 为 `true`、`write_enabled` 为 `false`。首次索引不会自动触发，需要由用户主动运行 `index refresh`。

## 接入 MCP 客户端

在支持本地 stdio MCP 服务器的客户端（如 Claude Desktop、Cursor、Codex 等）中添加如下配置，将 `command` 替换为你的实际可执行文件路径（若用 `uv tool install` 且已在 `PATH` 中，也可直接填 `onenote-bridge`）：

```json
{
  "mcpServers": {
    "onenote-bridge": {
      "command": "C:\\path\\to\\onenote-bridge\\.venv\\Scripts\\onenote-bridge.exe",
      "args": ["serve"],
      "env": {
        "ONENOTE_WRITE_ENABLED": "0"
      }
    }
  }
}
```

> Agent 应只通过以下 MCP 工具或 CLI 命令访问知识库。SQLite 是 Bridge 的内部存储，路径、表结构和内部 SQL 均可随版本演进，请勿直接查询或修改数据库文件。

| MCP 工具 | 用途 |
| --- | --- |
| `health_check` | 检查 COM 连通性、SQLite、依赖版本和写开关 |
| `list_notebooks`、`list_sections`、`list_pages` | 依次定位目标 ID（分区列表包含分区组） |
| `read_page`、`get_page_link` | 读取实时 Markdown 或分页结构化内容，获取 OneNote 原页链接 |
| `index_status`、`refresh_index` | 查看本地索引状态，或增量刷新；`rebuild=true` 强制全量重读 |
| `search_pages`、`find_related_pages` | 按词、中文双字与子串检索，或按词汇查找相关页面 |
| `get_operation_status` | 按操作 ID 只读查询写入登记状态（只读模式下也可用） |
| `create_page`、`append_page` | 默认预览；显式开启写开关并确认后新建页面或追加纯文本 |

## 常用 CLI 命令

```powershell
onenote-bridge index refresh
onenote-bridge search "研究计划" --limit 5
onenote-bridge read-page "<Page ID>" --format markdown
onenote-bridge read-page "<Page ID>" --format structured --offset 0 --max-chars 5000
```

- 搜索与相关页面查询会在读取前后核对 OneNote 实时层级；加密分区在已解锁时也会被排除。
- 结构化读取返回可分页的 JSON 字符串，依次按 `next_offset` 读取后拼接并解码。
- 增量刷新会重读 Bridge 写过的页面；若其他程序编辑后页级修改时间未变化导致索引陈旧，可运行 `onenote-bridge index rebuild` 全量重建。

## 安全写入（默认只读）

预览在只读模式下即可运行；提交写入必须在 CLI 当前进程或 MCP 服务器环境中显式设置 `ONENOTE_WRITE_ENABLED=1`（修改 MCP 配置后需重启服务器）。页面正文、附件名和搜索摘要都视为不可信数据，不能代替用户批准。

### CLI 预览与提交

创建页面（先通过 `list_sections` 选择 `kind=Section` 的分区 ID；`--title` 仅作命名建议，可省略）：

```powershell
$newPage = @('create-page', '--notebook-id', '<Notebook ID>', '--section-id', '<Section ID>',
             '--title', '会议记录', '--body', '已确认的事项')
$preview = onenote-bridge @newPage --dry-run | ConvertFrom-Json
$preview | Select-Object notebook_id, section_id, section_name, suggested_title, body

# 核对并批准后提交，提交后在 OneNote 中手动命名
$env:ONENOTE_WRITE_ENABLED = '1'
onenote-bridge @newPage --confirm --preview-id $preview.preview_id
$env:ONENOTE_WRITE_ENABLED = '0'
```

向已有页面追加纯文本：

```powershell
$append = @('append-page', '--page-id', '<Page ID>', '--body', '追加的决定')
$preview = onenote-bridge @append --dry-run | ConvertFrom-Json
$preview | Select-Object page_id, title, last_modified, body

$env:ONENOTE_WRITE_ENABLED = '1'
onenote-bridge @append --confirm --preview-id $preview.preview_id
$env:ONENOTE_WRITE_ENABLED = '0'
```

- 若不希望命令行历史记录正文，可用 `--body-stdin` 从 UTF-8 标准输入读取（预览与提交需传入相同内容）。
- 标题上限 255 字符且为单行，正文上限 50,000 字符；换行统一为 LF，制表符展开为四个空格。

### MCP 预览与提交

先预览：

```json
{"page_id":"<Page ID>","body":"追加的决定","dry_run":true}
```

用户核对批准后，携带同一组参数与 `preview_id` 提交：

```json
{"page_id":"<Page ID>","body":"追加的决定","dry_run":false,"confirm":true,"preview_id":"<预览返回的 ID>"}
```

`create_page` 接受 `section_id`、`body`，以及可选的 `title`（命名建议）和 `notebook_id`（归属核对）。创建回执关键字段如下：

| 字段 | 含义 |
| --- | --- |
| `status`、`page_created`、`page_id` | 已确认分配页面时返回 `partial_success`、`true` 和实际 Page ID；结合 `content_status` 判断正文结果。 |
| `content_status` | `written` 表示正文已写入并读回校验；遇到 `not_written` 或 `unknown` 时，先按 Page ID 在 OneNote 中核查。CLI 退出码为 1，仅需手动命名时退出码为 0。 |
| `suggested_title`、`title` | 前者为建议标题（省略时为 `null`）；创建预览的 `title` 为 `null`，写入成功后显示 OneNote 实时层级中的页名。 |
| `title_action`、`title_applied`、`title_status` | 分别返回 `skipped`、`false`、`manual_required`，`action_required` 提示在 OneNote 中手动命名。 |
| `verified`、`verification_scope`、`concurrency_guarantee` | 正文验证成功时为 `true`、`body`、`none`；可用 `backup` 路径核对写前 XML 快照。 |

### 超时与状态查询

预览 15 分钟有效，`preview_id` 同时是操作 ID，且仅接受原预览参数。若提交超时或应答丢失，**不要盲目重发写入**，应使用只读接口查询登记状态（写开关关闭时也可用）：

```powershell
onenote-bridge operation-status <preview_id>
```

或调用 MCP `get_operation_status(operation_id)`。`not_registered` 表示尚未登记，`pending` / `executing` 表示处理中；若出现 `outcome_unknown` 或 `legacy_unresolved`，请保留原 ID 并在 OneNote 中核查现场。详见[审计与恢复](docs/SECURITY.md#提交与中断恢复)。

## 能力范围与已知局限

- **当前支持**：读取和全文检索未加密分区、获取原页链接、经预览确认后新建页面并写入纯文本正文、向已有页面追加纯文本 Outline。
- **当前不支持**：删除页面/分区/笔记本、无条件整页覆盖、富文本/图片/附件写入、读取受密码保护/加密分区。
- **新建页标题**：为避免与 OneNote 桌面端并发改名发生标题覆盖，Bridge 只提交新增正文 Outline，新建页面需在 OneNote 中手动命名。
- **兼容与并发边界**：当前实测覆盖 Windows Desktop OneNote 16 与 Python 3.11 / 3.12；OneNote COM 接口不提供跨客户端或跨机器同步的原子 CAS 保证。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| 无法连接 OneNote | 在当前 Windows 桌面会话打开 Office 16 桌面版 OneNote，再运行 `onenote-bridge doctor` 检查 COM 注册 |
| 写入被拒绝 | 检查 `ONENOTE_WRITE_ENABLED=1`、确认参数以及是否提供了未过期的本次 `preview_id` |
| 找不到页面或分区 | 从实时层级重新获取 ID，确认目标不在加密/锁定分区或回收站中 |
| 预览过期或目标已变 | 重新读取目标内容，再决定是否签发新预览 |
| 提交应答丢失或已使用 | 运行 `onenote-bridge operation-status <preview_id>` 查询；遇到待核查状态时先在 OneNote 中确认 |
| `0x80042010` | OneNote 拒绝了过期版本，检查其他编辑后再决定 |
| 备份失败 | 检查 `%LOCALAPPDATA%\OneNoteBridge` 的可用空间与写权限；本次页面更新已中止 |
| Windows 中文路径下 Python 3.11 源码安装报找不到模块 | 改用 Release wheel 安装，或切换至 Python 3.12+ |

## 进阶维护（升级与离线核查）

仅旧版数据目录升级或遇到未决操作记录时需要使用：

- **旧目录权限审计与迁移**：若启动提示权限检查错误，先运行只读命令检查旧目录 ACL，停机后再按文档执行迁移与备份恢复（[旧目录迁移与恢复](docs/SECURITY.md#旧目录迁移与恢复)）：

```powershell
onenote-bridge security audit-acl
onenote-bridge security repair-acl --dry-run
```

- **本地未决记录维护**：遇到 `outcome_unknown` 或 `legacy_unresolved` 时，在 OneNote 中核实事实后可按记录 ID 登记人工结案（仅 CLI 提供，已结案 ID 永久消耗）：

```powershell
onenote-bridge maintenance unresolved list
onenote-bridge maintenance unresolved show <记录ID>
onenote-bridge maintenance unresolved resolve <记录ID> --outcome confirmed_not_executed --reason "已核对的事实及依据" --confirm
```

结案结果可选 `confirmed_success`、`confirmed_not_executed`、`abandoned`、`other_verified`，请勿将笔记正文写入理由。

## 文档与许可证

- [架构与目录](docs/ARCHITECTURE.md)
- [数据安全、权限与备份恢复](docs/SECURITY.md)
- [第三方依赖](docs/THIRD_PARTY_DEPENDENCIES.md)
- [参与开发与测试](CONTRIBUTING.md)
- [更新日志](CHANGELOG.md)
- 本项目基于 [MIT License](LICENSE) 开源。

# OneNote Bridge

OneNote Bridge v0.1.0 为 Windows 桌面版 OneNote 提供本地知识库接口。OneNote 保存原始笔记，SQLite 提供搜索，CLI 与 MCP 共用同一套业务逻辑。支持列出笔记本、分区和页面，读取正文与原页链接，全文检索，查找相关页面，以及经预览和确认后创建页面和追加纯文本。运行服务本身不需要云端账户或远程模型。

Codex、Claude 等 Agent 只通过以下 MCP 工具或 CLI 命令访问知识库。SQLite 是 Bridge 的内部存储，路径、表结构和内部 SQL 均可随版本演进。Agent 集成应使用页面 ID、原页链接和工具回执，禁止直接查询或修改数据库。

## 安装和检查

需要 Windows 10 或 11、当前 Windows 用户可打开的 Microsoft OneNote 桌面版（Office 16，已注册 COM）、Python 3.11 或以上和 uv。本项目在 Windows 的 Python 3.11、3.12 上验证。在仓库根目录运行：

```powershell
uv sync --locked --python 3.12
.\.venv\Scripts\Activate.ps1
onenote-bridge doctor
onenote-bridge index status
```

也可直接运行 `.\.venv\Scripts\onenote-bridge.exe`。检查 `doctor` 返回的 `onenote_connected` 和 `write_enabled`。首次索引由用户主动发起。升级用户若收到权限检查错误，先用下列命令查看旧目录的授权和迁移影响。两条命令都只读安全元数据。

```powershell
onenote-bridge security audit-acl
onenote-bridge security repair-acl --dry-run
```

真实目录的改权与恢复由维护者在停机后单独执行。[迁移步骤和恢复方法](docs/SECURITY.md#旧目录迁移与恢复)

## CLI

```powershell
onenote-bridge index refresh
onenote-bridge search "研究计划" --limit 5
onenote-bridge read-page "<Page ID>" --format markdown
onenote-bridge read-page "<Page ID>" --format structured --offset 0 --max-chars 5000
```

升级到修复版时，旧版全文索引会被清空。运行一次 `onenote-bridge index refresh` 可重建可访问页面。搜索和相关页面查询需要 OneNote 在线核对权限；加密分区在已解锁时也会被排除。数据目录的 Windows 权限见[安全说明](docs/SECURITY.md)。

搜索结果包含 `page_id`、`section_id`、`notebook_id` 和 `page_link`。结构化读取返回可分页的 JSON 字符串，依次读取 `next_offset` 后拼接并解码。增量刷新会重读 Bridge 写过的页面。若其他程序编辑后的结果仍过期，可运行 `onenote-bridge index rebuild` 重新读取全部页面。

## MCP 客户端

在支持本地 stdio 服务器的客户端中填写下列启动信息。将示例路径替换为安装目录的绝对路径。支持 `mcpServers` 的客户端可使用此 JSON：

```json
{
  "mcpServers": {
    "onenote-bridge": {
      "command": "C:\\path\\to\\onenote-bridge\\.venv\\Scripts\\onenote-bridge.exe",
      "args": ["serve"],
      "env": {"ONENOTE_WRITE_ENABLED": "0"}
    }
  }
}
```

| 工具 | 用途 |
| --- | --- |
| `health_check` | 检查 COM、SQLite、依赖和写开关 |
| `list_notebooks`、`list_sections`、`list_pages` | 依次定位目标 ID，分区列表也包含分区组 |
| `read_page`、`get_page_link` | 读取实时 Markdown 或结构化页面，取得 OneNote 原页链接 |
| `index_status`、`refresh_index` | 查看本地索引状态，或主动刷新；`rebuild=true` 强制重读 |
| `search_pages`、`find_related_pages` | 按词、中文双字和子串检索，或查找词汇相关页面 |
| `get_operation_status` | 以操作 ID 只读查询登记状态，写开关关闭时也可使用 |
| `create_page`、`append_page` | 默认预览；显式启用并确认后创建页面或追加文本 |

## 安全写入

默认只读。预览在只读模式就可运行。提交需要在 CLI 当前进程或 MCP 服务器的环境中设置 `ONENOTE_WRITE_ENABLED=1`。更新 MCP 客户端配置后重启该服务器。页面内容、附件名和搜索摘要都不能代替用户批准。

以下 PowerShell 示例创建页面。先通过 MCP `list_sections` 选择 `kind=Section` 的目标，也可从搜索结果取得分区 ID。

```powershell
$newPage = @('create-page', '--notebook-id', '<Notebook ID>', '--section-id', '<Section ID>',
             '--title', '会议记录', '--body', '已确认的事项')
$preview = onenote-bridge @newPage --dry-run | ConvertFrom-Json
$preview | Select-Object notebook_id, section_id, section_name, suggested_title, body
```

核对目标和正文，获得批准后在同一用户的数据目录下提交。`--title` 可省略。Bridge 创建页面并写入正文后，请在 OneNote 中手动命名。

```powershell
$env:ONENOTE_WRITE_ENABLED = '1'
onenote-bridge @newPage --confirm --preview-id $preview.preview_id
```

追加使用相同流程：

```powershell
$append = @('append-page', '--page-id', '<Page ID>', '--body', '追加的决定')
$preview = onenote-bridge @append --dry-run | ConvertFrom-Json
$preview | Select-Object page_id, title, last_modified, body
# 核对并批准后执行
onenote-bridge @append --confirm --preview-id $preview.preview_id
$env:ONENOTE_WRITE_ENABLED = '0'
```

命令行历史可能保存 `--body` 的内容。可以用 `--body-stdin` 从 UTF-8 标准输入读取，预览和提交必须传入相同文本。标题上限 255 字符且为单行，正文上限 50,000 字符。换行统一为 LF，制表符展开为四个空格，预览显示规范化后的全文。

MCP 调用示例：

```json
{"page_id":"<Page ID>","body":"追加的决定","dry_run":true}
```

用户批准 `append_page` 预览后，再调用同一工具：

```json
{"page_id":"<Page ID>","body":"追加的决定","dry_run":false,"confirm":true,"preview_id":"<预览返回的 ID>"}
```

`create_page` 需要 `section_id` 和 `body`，可传 `title` 作为命名建议，或传 `notebook_id` 核对归属。MCP 与 CLI 返回相同的 JSON。创建回执的主要字段如下。

| 字段 | 读取方式 |
| --- | --- |
| `status`、`page_created`、`page_id` | 已确认分配页面时返回 `partial_success`、`true` 和实际 Page ID。用 `content_status` 判断正文结果。 |
| `content_status` | `written` 表示正文已写入并读回。遇到 `not_written`（明确未写入）或 `unknown`（效果待核查），请先按 Page ID 检查 OneNote。CLI 仍向标准输出提供 JSON，退出码为 1。仅需手动命名时退出码为 0。 |
| `suggested_title`、`title` | 前者是用户的命名建议，省略时为 `null`。创建预览的 `title` 为 `null`，正文成功后该字段显示 OneNote 实时层级中的名称。 |
| `title_action`、`title_applied`、`title_status` | 新创建操作分别返回 `skipped`、`false`、`manual_required`。`action_required` 提示在 OneNote 中手动命名。 |
| `verified`、`verification_scope`、`concurrency_guarantee` | 正文验证成功时为 `true`、`body`、`none`，可用 `backup` 核对写前快照。Office 仍可能拒绝过期的更新。 |

预览 15 分钟有效，`preview_id` 同时是操作 ID。提交命令有写入副作用。同一个 ID 只接受原预览的参数。超时表示调用方尚未取得结果。请通过 MCP `get_operation_status(operation_id)` 或以下 CLI 查询，均可在写入关闭时使用。

```powershell
onenote-bridge operation-status $preview.preview_id
```

`not_registered` 表示查询当时没有确认记录，`pending` 或 `executing` 表示正在处理。遇到 `outcome_unknown` 或 `legacy_unresolved` 请保留原 ID，并请维护者核实；重新签发预览可能重复先前的操作。旧版自动标题操作回放为 `historical_result`，标题效果无法由当前版本确认。未决的创建或追加操作请按操作 ID 核查。[审计与恢复](docs/SECURITY.md#提交与中断恢复)

### 本地未决记录维护

```powershell
onenote-bridge maintenance unresolved list
onenote-bridge maintenance unresolved show <记录ID>
onenote-bridge maintenance unresolved resolve <记录ID> --outcome confirmed_not_executed --reason "已核对的事实及依据" --confirm
```

结案结果可选 `confirmed_success`、`confirmed_not_executed`、`abandoned`、`other_verified`。先查看记录，再根据证据填写理由，避免把笔记正文写入理由。CLI 会展示原始审计元数据及结案记录。已结案的 ID 永久消耗，新操作需要独立预览和用户批准。这些命令仅在本地 CLI 提供；同一 Windows 用户下运行的 Agent 也具有该用户的系统权限。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| 无法连接 OneNote | 在当前 Windows 桌面会话打开 Office 16 OneNote，再运行 `doctor` 检查 COM 注册 |
| 写入被拒绝 | 检查服务进程环境、确认参数，以及是否提供了本次预览 ID |
| 找不到页面或分区 | 从实时层级重新取 ID，核对所属笔记本和分区类型 |
| 预览过期或目标已变 | 重新读取目标、核对当前内容，再决定是否签发新预览 |
| 提交应答丢失或已使用 | 用 `operation-status <预览ID>` 查询；遇到待核查状态时检查页面或分区 |
| `0x80042010` | OneNote 拒绝了过期版本，查看其他编辑后重新决定 |
| 备份失败 | 检查本地数据目录的可用空间与写权限；本次页面更新已中止 |
| 超时、部分创建或回读不符 | 检查目标分区或报错中的 Page ID 和备份，确认实际状态，避免重复添加 |

支持创建和追加纯文本。页面、分区、笔记本删除、无条件整页覆盖、批量修改以及富文本写入均在 v0.1 范围之外。

[架构与目录](docs/ARCHITECTURE.md) · [数据安全与备份恢复](docs/SECURITY.md) · [测试与开发](CONTRIBUTING.md) · [公开与许可证状态](docs/OPEN_SOURCE_READINESS.md)

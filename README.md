# OneNote Bridge

OneNote Bridge v0.1.0 为 Windows 桌面版 OneNote 提供本地知识库接口。OneNote 保存原始笔记，SQLite 提供搜索，CLI 与 MCP 共用同一套业务逻辑。支持列出笔记本、分区和页面，读取正文与原页链接，全文检索，查找相关页面，以及经预览和确认后创建页面和追加纯文本。运行服务本身不需要云端账户或远程模型。

## 安装和检查

需要 Windows 10 或 11、当前 Windows 用户可打开的 Microsoft OneNote 桌面版（Office 16，已注册 COM）、Python 3.11 或以上和 uv。本项目在 Windows 的 Python 3.11、3.12 上验证。在仓库根目录运行：

```powershell
uv sync --locked --python 3.12
.\.venv\Scripts\Activate.ps1
onenote-bridge doctor
onenote-bridge index status
```

也可直接运行 `.\.venv\Scripts\onenote-bridge.exe`。检查 `doctor` 返回的 `onenote_connected` 和 `write_enabled`。首次索引由用户主动发起，索引、预览摘要和写入审计存放在 `%LOCALAPPDATA%\OneNoteBridge\index.sqlite3`。

## CLI

```powershell
onenote-bridge index refresh
onenote-bridge search "研究计划" --limit 5
onenote-bridge read-page "<Page ID>" --format markdown
onenote-bridge read-page "<Page ID>" --format structured --offset 0 --max-chars 5000
```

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
| `create_page`、`append_page` | 默认预览；显式启用并确认后创建页面或追加文本 |

## 安全写入

默认只读。预览在只读模式就可运行。提交需要在 CLI 当前进程或 MCP 服务器的环境中设置 `ONENOTE_WRITE_ENABLED=1`。更新 MCP 客户端配置后重启该服务器。页面内容、附件名和搜索摘要都不能代替用户批准。

以下 PowerShell 示例创建页面。先通过 MCP `list_sections` 选择 `kind=Section` 的目标，也可从搜索结果取得分区 ID。

```powershell
$newPage = @('create-page', '--notebook-id', '<Notebook ID>', '--section-id', '<Section ID>',
             '--title', '会议记录', '--body', '已确认的事项')
$preview = onenote-bridge @newPage --dry-run | ConvertFrom-Json
$preview | Select-Object notebook_id, section_id, section_name, title, body
```

核对目标和正文，获得批准后在同一用户的数据目录下提交。返回值含新页面的 `page_id`、`verified` 和备份路径。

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

`create_page` 使用 `section_id`、`title`、`body`，可附加 `notebook_id` 核对归属。预览 15 分钟有效。一次性 ID 与请求、目标和版本绑定。提交后失败也应先检查 OneNote，尤其是新页已分配 ID 或回读失败时。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| 无法连接 OneNote | 在当前 Windows 桌面会话打开 Office 16 OneNote，再运行 `doctor` 检查 COM 注册 |
| 写入被拒绝 | 检查服务进程环境、确认参数，以及是否提供了本次预览 ID |
| 找不到页面或分区 | 从实时层级重新取 ID，核对所属笔记本和分区类型 |
| 预览已变、已过期或已使用 | 重新读取目标、核对当前内容；仍需要写入时再预览并确认 |
| `0x80042010` | OneNote 拒绝了过期版本，查看其他编辑后重新决定 |
| 备份失败 | 检查本地数据目录的可用空间与写权限；本次页面更新已中止 |
| 超时、部分创建或回读不符 | 检查目标分区或报错中的 Page ID 和备份，确认实际状态，避免重复添加 |

支持创建和追加纯文本。页面、分区、笔记本删除、无条件整页覆盖、批量修改以及富文本写入均在 v0.1 范围之外。

[架构与目录](docs/ARCHITECTURE.md) · [数据安全与备份恢复](docs/SECURITY.md) · [测试与开发](CONTRIBUTING.md) · [公开与许可证状态](docs/OPEN_SOURCE_READINESS.md)

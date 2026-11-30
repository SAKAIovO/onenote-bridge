# 本地数据、写入和恢复

默认值为 `ONENOTE_WRITE_ENABLED=0`，只有字面值 `1` 启用提交。预览会读取目标，通过 SQLite 记录随机 ID、请求摘要、目标版本和失效时间。预览返回的正文用于用户核对。CLI 输出、终端历史和 MCP 客户端收到的正文均需按个人数据保管。

## 写入边界

1. 创建前验证目标是实际分区，并核对可选的笔记本 ID。追加前从 COM 取得含二进制数据的页面 XML，验证命名空间、Page ID 和修改时间。服务将标题和正文作为纯文本，分别处理 HTML 和 XML 转义。
2. 预览默认开启。客户端展示目标和规范化后的正文。只有用户启用写入、提交相同请求与预览 ID 并明确确认后，服务才可修改 OneNote。
3. 提交占用一次性预览，并写入审计。创建使用 `CreateNewPage` 取得新页 ID，再填入标题和正文。如果填充失败，用户可能看到一个新页，错误会尽可能包含 Page ID。
4. 每次更新前，将 COM 的原始 XML 写入 `%LOCALAPPDATA%\OneNoteBridge\backups\`，刷盘后将临时文件改名为 `.xml`。文件名包含 UTC 时间和操作 ID，XML 根节点包含 Page ID。备份失败会中止更新。程序异常退出可能留下未完成的 `.tmp`。
5. Bridge 的 COM 调用由本机命名互斥锁串行化。提交时将当前 XML 摘要与预览比对，备份后再读取并逐字比对。随后调用 `UpdatePageContent`，传入读取到的非零预期修改时间，`force=false`。追加的增量 XML 只含 Page ID 和新 Outline。
6. 提交后回读新增对象、文本和标题。追加还会比对原标题及原有带对象 ID 的页级对象。发现不一致会报告结果待核查，保留快照和阶段记录。系统不会自动重试或回滚已发出的 COM 操作。

本机 Office 16 实测中，追加后页面的 `lastModifiedTime` 有时保持不变。最后一次读取和原生更新之间仍有一个 COM 调用窗口。如果外部编辑恰在该窗口内发生，而且 Office 沿用同一时间戳，COM 可能接受追加。此时增量不含原对象，回读可报告检测到的并发变化。需要应用级排他事务的场景超出 v0.1 的保证。[Microsoft OneNote COM 更新语义](https://learn.microsoft.com/en-us/office/client-developer/onenote/application-interface-onenote#updatepagecontent-method)

SQLite 的 `write_audit` 记录操作 ID、类型、Page ID、时间、适用的摘要和结果。失败阶段只存元数据；`started` 表示可能中断。索引本身包含笔记正文。备份包含 OneNote 导出的原始内容，可能包含二进制数据、本地路径和作者信息。程序不自动过期删除备份。请使用 Windows 账户权限保护数据目录，并按个人保留要求管理磁盘空间。报告问题只提供版本、阶段和经过检查的 HRESULT。

## 从备份恢复

先停止新的写入并保存当前页的副本。根据返回的 `backup` 路径或操作 ID 找到对应 XML，核对文件名中的 UTC 时间和根节点的 `ID`。使用副本核对和整理内容，以免丢失备份之后的其他编辑。

若要找回标题、段落、列表或表格文字，可用项目自带解析器从快照导出 Markdown。以下命令只读取 XML，并在其旁边新建 UTF-8 文本文件。请将路径替换为选中的快照：

```powershell
$snapshot = '<完整备份 XML 路径>'
.\.venv\Scripts\python.exe -c "import sys; from pathlib import Path; from onenote_bridge.parser.onenote_xml import parse_page, markdown; p=Path(sys.argv[1]); text=markdown(parse_page(p.read_bytes())); f=p.with_suffix('.recovered.md').open('x', encoding='utf-8'); f.write(text); f.close()" $snapshot
```

打开导出的文件，将需要的内容复制到 OneNote 新页面并与当前页对照。图像、附件和不支持的元素会显示占位符；保留原始 XML 以供核对。要还原完整布局或附件，请优先检查 OneNote 的“页面版本”或桌面备份，在另一个页面核实恢复结果。Bridge v0.1 未提供将任意 XML 导回原页的命令，XML 快照也不能替代整本 OneNote 备份。

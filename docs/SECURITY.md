# 本地数据、写入和恢复

默认 `ONENOTE_WRITE_ENABLED=0`。启用提交仍需有效预览和用户明确确认。CLI 输出、终端历史、MCP 客户端以及人工导出的文件可能保存用户已经看过的内容。

## 哪些页面可以访问

Bridge 检查 2013 命名空间下的实时笔记本层级。Section 的 `encrypted` 或 `locked` 为真时，整个分区始终排除，包括已经输入密码的加密分区。该架构规定两项缺省值均为假。无法解析的标志、不完整分区、缺失的页面归属和 COM 故障均禁止返回受影响的缓存。清除密码保护并确认归属后，可通过刷新重新索引。[OneNote 2013 XML 架构](https://github.com/stevencohn/OneMore/blob/main/Reference/0336.OneNoteApplication_2013.xsd)

搜索和相关词在生成结果前后都核对实时层级。旧数据库第一次打开时清空可再生的笔记本、分区、页面和全文索引，保留写入操作证据。出现访问变化时会清除失去授权的记录、重建 FTS5，清空失去分区归属的请求标题，整理数据库并截断 WAL。若旧 SQLite 读事务占用 WAL，清理标记会持久化，本次缓存查询失败。关闭旧读事务后再次查询即可完成清理。

## 本地 Windows 权限

默认数据目录为 `%LOCALAPPDATA%\OneNoteBridge`。存储层在创建目录的同一个 Windows 调用中设置受保护的 DACL，关闭从父目录继承。当前 Bridge 进程的用户 SID、SYSTEM（`S-1-5-18`）和本机 Administrators（`S-1-5-32-544`）有完全控制权，可管理本用户的缓存、备份和权限迁移。目录 ACE 向文件和子目录继承，覆盖数据库、活动 WAL/SHM、回滚日志、备份目录、临时备份和发布后的 XML。未给 Everyone、Users、Authenticated Users 或 CodexSandboxUsers 增加组授权。普通启动先校验已有 ACL、所有者、对象类型和文件硬链接，遇到不符合策略的对象即在打开 SQLite 前停止。备份写入前也检查目标目录。[Microsoft 对新对象安全描述符的说明](https://learn.microsoft.com/en-us/windows/win32/secauthz/security-descriptors-for-new-objects)

Agent 的公共接口是 MCP 和 CLI。Windows 用有效访问令牌中的 SID 和权限检查 DACL。若 Agent 和 Bridge 使用相同的未受限用户令牌，二者都能以该用户身份直接读取文件。移除额外 ACE 只会撤回依赖该授权的主体今后打开文件的权限。已打开的句柄、此前复制的数据、管理员特权和同一身份内运行的代码均需另行考虑。[Microsoft AccessCheck](https://learn.microsoft.com/en-us/windows/win32/secauthz/how-dacls-control-access-to-an-object)

## 旧目录迁移与恢复

用实际运行 Bridge 的账户执行预览。两个命令均不初始化数据库、不连接 COM、不创建目录或备份。

```powershell
onenote-bridge security audit-acl
onenote-bridge security repair-acl --dry-run
```

JSON 按对象列出相对路径、卷和文件 ID、Owner、现有 SDDL、ACE、继承保护、保留/移除/新增的 SID 和目标 DACL。ACE 的 `flags` 中 1、2 和 16 分别表示向文件继承、向目录继承、来自父级。核对 `runtime_sid`、MCP 与 CLI 的实际令牌，再审查每个对象。新增允许项、取消拒绝项或增大掩码都可能扩大有效权限。若旧 DACL 允许额外主体写入，还须单独评估既有文件的完整性。看到 `absent` 表示尚未创建。看到 `repair_needed` 时，普通启动会提示先处理权限。

**维护者明确批准后**，关闭所有使用此目录的 MCP、CLI 和其他读写器，重新预览。保持数据目录离线，执行以下命令，保存返回的 `backup_id` 并复查。

```powershell
onenote-bridge security repair-acl --apply
onenote-bridge security audit-acl
```

实际改权前，Bridge 在同一用户的本地应用数据目录中新建独立受保护的 `OneNoteBridge-ACL-<ID>\acl.json`。快照保存完整对象清单、文件标识、Owner、主组、DACL 和继承状态，并在首次修改前刷盘。该文件只包含权限元数据。迁移仅修改 DACL，保留原 Owner 和 SACL。索引和写入互斥锁串行化本版本的维护操作，文件需可独占打开，重解析点、硬链接、未知条目和不可信所有者需要人工复核。修复逐项回读，失败时按父目录到子项的顺序回滚。退出中断时也可按备份目录中的 ID 找回原状态。

恢复也应在 Bridge 停止时单独授权。先核对快照对应的目录、账户和对象，再执行下列命令。恢复会重新启用快照中原有的读取授权。

```powershell
onenote-bridge security restore-acl --backup-id <32位备份ID> --apply
onenote-bridge security audit-acl
```

恢复前另存当前 ACL。对象清单、文件 ID 或 Owner 有变化时会停止。若发生部分回滚、文件被替换或辅助文件已消失，保留受保护的快照并保持离线，由维护者按卷、文件 ID 和 Owner 核实原对象，使用 Windows 文件安全管理工具恢复对应 DACL 和继承设置后再次审计。禁止将历史 ACL 套用到同名替换文件，也不要递归重置整个用户配置文件。

数据库与 XML 备份均包含明文。备份是用于人工恢复的原始快照，可能包括附件、作者与路径，保留在 `%LOCALAPPDATA%\OneNoteBridge\backups\`。访问策略变更不会撤回旧客户端已收到的数据，也不会清除这些独立备份、系统快照或 SSD 的历史物理页。

## 提交与中断恢复

预览绑定规范化参数摘要、笔记本、分区和目标版本。追加还绑定 Page ID 与完整原页的摘要，创建绑定建议标题和正文。有效期为 15 分钟。确认先在一个 SQLite 写事务中消耗预览、登记操作 ID 和意图，再交给 STA。早期未记录归属的未消费预览需要重新预览和批准。请在停用旧版进程后升级。

| 只读状态 | 维护含义 |
| --- | --- |
| `not_registered` | 当前没有确认记录。仅创建预览也会得到此状态。 |
| `pending`、`executing` | 提交者已登记，或工作线程已取得执行权。稍后查询同一 ID。 |
| `succeeded` | 新操作的正文通过读回并已提交回执。旧库保留原有成功记录及其验证边界。 |
| `failed_no_effect` | 新操作在外部写入前失败，或追加被明确拒绝。原 ID 已消耗，另行写入需要新的预览和批准。 |
| `partial_success` | 已分配新页，正文明确未写。先检查已分配的 Page ID。 |
| `outcome_unknown`、`legacy_unresolved` | 结果或历史身份信息不足。禁止盲目再写，保留现场并人工核实。 |
| `manually_resolved` | 维护者已记录核查结论。原 ID 永久拒绝执行。 |

超时或应答丢失时，使用 `onenote-bridge operation-status <ID>` 或 MCP `get_operation_status`。两个入口均以只读方式查询。首次读到处理中、随后发现执行者失联时，会用新的连接重读已提交结果。证据仍不足时返回 `outcome_unknown`。已持久化正文验证回执的成功操作另返回 `receipt.verified` 和 `receipt.verification_scope`。标题、内容及备份路径仅在原有授权边界内可见。

确认命令具有副作用。对已登记操作再次确认时，服务回放回执或在可访问且已知的 Page ID 上核实结果。核实比对原始备份摘要、唯一新增的操作标记、完整正文及原有正文对象。创建的分区差集、单一候选和相同标题均不足以认领页面。SQLite 与 OneNote COM 使用独立事务，无法保证 Exactly-Once。

创建先记录分配边界，再调用 Office，取得新 ID 后立即提交 `allocated`。正文只提交新的 Outline。标题由用户在 OneNote 中手动设置。历史成功创建的回放保留 `legacy_auto_write` 与 `title_applied=null`。页级时间无法提供跨客户端原子 CAS；写后读回只证明当时观察到的正文。[OneNote COM 更新语义](https://learn.microsoft.com/en-us/office/client-developer/onenote/application-interface-onenote#updatepagecontent-method)

未知创建仅阻止已知目标分区内的新建，未知追加保护已知 Page ID。迁移保留原记录；缺失分区的创建单独列入待核实清单。缺失操作 ID 的旧行有独立的维护记录 ID，无法据此识别原调用。维护者按 README 中的 `maintenance unresolved` 命令核实，记录 Windows 用户 SID、UTC 时间、前后状态、结果及理由。手工确认成功不会补造机器验证回执。CLI 与 MCP 共享当前 Windows 用户身份。

## XML 备份准入及清理

完整 XML 先留在内存。服务按实时层级确认 Page ID、分区、笔记本和访问标志，再打开已核权的专用目录。临时文件通过 Windows CREATE_NEW 携带受保护 DACL 创建，同一句柄核验所有者、授权与保护标志后才写入、刷盘并改名。提交前再次核对页面版本和访问范围。备份与 SQLite 辅助文件使用同一受信主体集合。

收到明确拒绝、发现页面变化，或无法再确认访问时，删除本次备份并验证路径已消失。备份生命周期可在 `maintenance unresolved show <ID>` 的 `backup_events` 查看。`critical_cleanup_failed` 表示程序未能确认删除。维护者应按审计路径核查文件是否存在及其实际 ACL；因权限异常而拒绝准入的快照仍可能保留异常授权。已提交、其后验证或最终登记结果不确定且仍可确认访问时，可保留快照供只读核实。突然终止可能留下受保护的临时文件或 XML，可按准备事件中的路径和操作 ID 检查。正常删除的验证仅针对目录项，NTFS、系统快照和存储介质可能保留历史字节。

更新可能已经发出、即时回读又失败时，Bridge 先按原 Page、Section 和 Notebook ID 复核层级，再读取页面并校验 XML 根身份，随后复核层级和快照的受保护 DACL。通过后，同一事务按操作 ID 登记 `retained` 事件、原快照路径及未知结果。此时仍需核实写入结果。明确拒绝、身份变化或复核失败均走原有清理流程。

OneNote 授权与文件系统之间存在时间差。目录句柄和创建时 DACL 保护文件访问，Office 或其他客户端仍可在最后一次核权后改变页面归属。先前合法生成的历史备份有独立的保留周期。相同 Windows 用户身份下的进程始终可以使用该用户的文件访问权。

## 从备份恢复

先停止新的写入并保存当前页的副本。根据返回的 `backup` 路径或操作 ID 找到对应 XML，核对文件名中的 UTC 时间和根节点的 `ID`。使用副本核对和整理内容，以免丢失备份之后的其他编辑。

若要找回标题、段落、列表或表格文字，可用项目自带解析器从快照导出 Markdown。以下命令只读取 XML，并在其旁边新建 UTF-8 文本文件。请将路径替换为选中的快照：

```powershell
$snapshot = '<完整备份 XML 路径>'
.\.venv\Scripts\python.exe -c "import sys; from pathlib import Path; from onenote_bridge.parser.onenote_xml import parse_page, markdown; p=Path(sys.argv[1]); text=markdown(parse_page(p.read_bytes())); f=p.with_suffix('.recovered.md').open('x', encoding='utf-8'); f.write(text); f.close()" $snapshot
```

打开导出的文件，将需要的内容复制到 OneNote 新页面并与当前页对照。图像、附件和不支持的元素会显示占位符；保留原始 XML 以供核对。要还原完整布局或附件，请优先检查 OneNote 的“页面版本”或桌面备份，在另一个页面核实恢复结果。Bridge v0.1 未提供将任意 XML 导回原页的命令，XML 快照也不能替代整本 OneNote 备份。

## SQLite 运行库

CLI 和 MCP 共用 WAL 数据库。部署时可用 `python -c "import sqlite3; print(sqlite3.sqlite_version)"` 检查实际运行库。SQLite 已修复并发写入与检查点之间可能造成数据库损坏的 WAL-reset 问题。共享数据库部署请使用 SQLite 3.51.3 及更高版本，或包含该修复的回移版本（例如 3.44.6、3.50.7）。[SQLite 官方说明](https://sqlite.org/wal.html#the_wal_reset_bug)

## 报告安全问题

如发现访问控制绕过、本地权限缺陷、意外写入或数据泄露风险，请优先通过 GitHub Security Advisories 私密反馈，或在公开 Issue 中仅提供最小合成复现信息。切勿在公开反馈中附上真实笔记正文、XML 快照、本机 SID 或个人路径。

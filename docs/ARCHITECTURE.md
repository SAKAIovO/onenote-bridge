# v0.1 架构

OneNote 桌面版保存权威数据。Agent 层（包括 Codex、Claude 和后续客户端）通过接口层的 MCP stdio 或 CLI 调用 Bridge。两种入口分别适配协议和参数，共用同一个核心服务层。

```text
Agent → MCP / CLI → Bridge 核心服务
                       ├─ 访问检查、预览确认、审计和回读
                       ├─ OneNote COM 层 → 交互式桌面 OneNote
                       └─ 内部 Storage 层 → SQLite
```

搜索、索引刷新、可见性校验及写入恢复由核心服务调度。SQLite 的位置、表、FTS5、SQL、连接、事务和迁移均由内部存储层维护。Python 类供项目内部组合和测试使用。新增 Agent 只需实现 MCP 或 CLI 客户端。维护者的 ACL 命令经过独立的核心入口，仅检查文件系统安全元数据，因此旧库被拒绝启动时也能预览修复。

| 路径 | 职责 |
| --- | --- |
| `src/onenote_bridge/cli.py`、`server.py` | 参数、工具注册、结果与错误展示 |
| `core.py`、`models.py` | 组合服务、读取页面、层级模型和分页 |
| `writes.py` | 创建和追加的预览、确认、一次性提交、版本核对、备份、回读和审计 |
| `com/client.py` | 使用本机 Office 类型库和 vtable 调用 COM，传递原生 HRESULT |
| `com/dispatcher.py`、`com/mutex.py` | 专用 STA 线程，跨 Bridge 进程串行化一次完整 COM 操作 |
| `parser/onenote_xml.py`、`parser/write_xml.py` | 解析页面与 HTML 片段、渲染文本、构造新对象的增量 XML |
| `storage/database.py`、`storage/sync.py` | 连接、表迁移、可见性清理、增量扫描和事务发布 |
| `storage/search.py`、`storage/audit.py` | 索引排名查询、写入预览及审计的事务 |
| `storage/permissions.py`、`storage/acl_migration.py` | 启动前校验、安全创建、离线权限预览和恢复 |
| `search/` | 读取前后重新核权、词元和相关词提供程序 |
| `tests/`、`.github/workflows/` | 合成回归测试、隔离的真实 COM 场景、Windows CI |

读取页面时，核心层通过 dispatcher 取得 COM XML 和原页链接，再解析和分页。搜索在读取 SQLite 前后核对实时层级。权限清理独立提交，只保留可以确认页面、分区和笔记本归属的索引记录。刷新在内存暂存正文，发布前重新核对层级。Bridge 提交前为目标页记录重读标记，避免 Office 沿用旧修改时间时增量扫描遗漏本次写入。并发扫描仅清除自己观察到的标记。

创建和追加都由 `Bridge.writes` 提供。CLI 和 MCP 调用相同方法，权限与版本判断在服务内完成。预览只把摘要存入本地数据库，允许 CLI 与 MCP 在同一 Windows 用户的数据目录内使用同一预览。确认在进入 dispatcher 队列前，以 SQLite 的唯一操作 ID 原子消耗预览并登记意图。工作线程在跨会话写入互斥锁内通过条件更新取得执行权。内核对象标识活动的提交者与执行者，进程退出后释放；重启时恢复未完成记录。再次确认同 ID 仅返回处理状态、回执或基于完整备份和 Outline 操作标记的只读核实结果。独立状态接口读取日记，不执行核实或 COM。备份事件和人工结案保存在同一个存储层。

页面创建与追加共用只生成新正文 Outline 的 XML 构造器。创建建议标题仅用于预览、请求匹配和回执。COM 更新入口接受指定 Page ID 下的新增正文对象。实际显示名称由 OneNote 提供，用户可在原生界面随时命名。

## Windows 部署选择

v0.1 采用方案 A。MCP stdio 进程或 CLI 由交互用户启动，共用该用户的索引与 Office 会话。安装只需要本地程序和依赖。目录 ACL 限制其他 Windows 主体，项目接口约束同一用户下的 Agent。

若要求操作系统强制隔离，方案 B 可将存储与核心服务放在独立低权限 Windows 账户或服务 SID 下，MCP 和 CLI 都作为无数据库权限的本地 IPC 客户端。Named Pipe 应拒绝远程连接，为被允许的用户或登录会话设置显式 DACL，按连接验证客户端令牌，并防止客户端连接到伪造的服务端。服务在完成调用者鉴权后以自己的身份访问私有数据库，按同一套规则核对分区、预览和审计。数据库与备份仅向服务身份提供日常数据访问权限，服务二进制、配置及其父目录也须防止 Agent 修改或替换。[Microsoft Named Pipe 权限](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights) · [客户端令牌模拟](https://learn.microsoft.com/en-us/windows/win32/ipc/impersonating-a-named-pipe-client)

这一选择增加账户与服务安装、升级、恢复、IPC 认证以及多用户会话路由的成本。微软指出桌面 Office 自动化依赖用户配置文件和交互桌面。需要原型验证按会话运行的 COM 适配器，以及它和存储服务之间的授权边界。若还要强制所有笔记读取都经过 IPC，需同时隔离 Agent 对桌面 OneNote COM 和原始笔记文件的访问。独立安全主体和授权 IPC 是数据库隔离条件，Windows Service 是可选的承载方式。本版保留现有交互式部署。[Microsoft Office 自动化限制](https://support.microsoft.com/en-us/visio/considerations-for-server-side-automation-of-office)

[写入边界、并发限制及备份](SECURITY.md)

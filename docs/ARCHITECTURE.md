# v0.1 架构

OneNote 桌面版保存权威数据。调用方可使用 CLI、MCP stdio 或 Python 核心类 `Bridge`。核心模块独立于任何 Agent，启动服务按需连接 Office，索引由客户端主动触发。

| 路径 | 职责 |
| --- | --- |
| `src/onenote_bridge/cli.py`、`server.py` | 参数、工具注册、结果与错误展示 |
| `core.py`、`models.py` | 组合服务、读取页面、层级模型和分页 |
| `writes.py` | 创建和追加的预览、确认、一次性提交、版本核对、备份、回读和审计 |
| `com/client.py` | 使用本机 Office 类型库和 vtable 调用 COM，传递原生 HRESULT |
| `com/dispatcher.py`、`com/mutex.py` | 专用 STA 线程，跨 Bridge 进程串行化一次完整 COM 操作 |
| `parser/onenote_xml.py`、`parser/write_xml.py` | 解析页面与 HTML 片段、渲染文本、构造新对象的增量 XML |
| `storage/database.py`、`storage/sync.py` | SQLite、FTS5、预览和审计、增量索引和事务发布 |
| `search/` | 中文双字与词元、全文排名、字面匹配、相关页面 |
| `tests/`、`.github/workflows/` | 合成回归测试、隔离的真实 COM 场景、Windows CI |

读取页面时，核心层通过 dispatcher 取得 COM XML 和原页链接，再解析和分页。搜索走本地 SQLite。索引完整扫描成功才清理失效记录，部分或失败扫描保留旧数据。Bridge 提交前为目标页记录重读标记，避免 Office 沿用旧修改时间时增量扫描遗漏本次写入。并发扫描仅清除自己观察到的标记。

创建和追加都由 `Bridge.writes` 提供。CLI 和 MCP 调用相同方法，权限与版本判断在服务内完成。预览只把摘要存入本地数据库，允许 CLI 与 MCP 在同一 Windows 用户的数据目录内使用同一预览。单次提交在一个 dispatcher 任务内完成。一旦进入实际写入阶段，重复提交同一预览将被拒绝。

[写入边界、并发限制及备份](SECURITY.md)

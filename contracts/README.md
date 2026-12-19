# FileButler v2.0.0 接口契约目录

本目录存放 Rust 主进程（`src-tauri/`）、Python Sidecar（`worker/`）与 Vue 前端共享的**单一真相源（SSOT）契约**：

- `schema-v2.sql`：四库（`user.db`、`catalog.db`、`content.db`、`knowledge.db`）的精确 DDL、单写者规则与新增元数据表。每段以 `-- @db:<filename>` 标记，供 Rust 与 Python 启动建表及测试校验共用。
- `rpc-protocol-v2.json`：Windows Named Pipe JSON-RPC 2.0 传输协议、握手与控制方法，以及全部前端 `api(method, ...args)` 端点的权威归属路由（`rust` / `sidecar` / `hybrid`）。

## 变更纪律
- 多模块并行开发时，本目录由主协调者统一维护，各业务 Lane 禁止擅自修改字段名或方法签名。
- 任何契约变更必须同步通过 `tests/test_v200_contracts.py` 自动化校验。

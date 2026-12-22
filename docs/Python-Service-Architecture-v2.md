# Python 端服务架构 v2

本文件是**通用关系数据库的 Python 端 v2 框架**，不特化任何调用方，不硬编码业务表、业务规则或业务接口。

## 1. 定位与边界

v2 是通用关系数据库服务：调用方通过 SQL 自行定义 schema、表、约束、索引、视图、序列、触发器、函数、用户和权限。

**Python 端负责**：HTTP/JSON 协议、认证会话、SQL 前端、绑定、计划、执行、Catalog、通用约束、索引维护、事务状态机、保存点、锁语义、权限、触发器、函数、系统目录、结果编码、备份恢复编排、故障关闭、加密策略与密钥调用。

**C++ `db_hotpath` 负责**：物理行存储、B+ 树索引、排序、WAL/fsync/checkpoint/REDO-UNDO、页与索引原子持久化、可选透明存储加密与物理备份恢复。

**C++ 不负责**：SQL 解析、表名/列名、会话、权限、触发器、函数、业务规则。  
**Python 不假装实现**：页级 WAL、掉电恢复、MVCC、并发 B+ 树。断电保护必须由 C++ Engine 提供；Python 负责恢复状态门控、故障关闭和备份恢复编排。

---

## 2. 总体分层

```text
客户端
  │ HTTP/JSON + TLS（可选，或由反向代理终止）
  ▼
HTTP 层
  路由 · 请求体限制 · Content-Type · JSON 编解码 · TLS 配置
  ▼
Protocol v2 / Dispatcher
  认证会话 · capabilities · limits · 错误码 · 执行权检查
  ├── AuthService：登录/登出、密码哈希、用户状态
  ├── SessionManager：session_id、current_user、roles、tx_state、busy
  ├── ExecutionGate：全局数据库执行权 owner、DB_BUSY/SESSION_BUSY
  ├── TransactionManager：none/active/aborted
  ├── SavepointManager：保存点栈 + undo log
  ├── LockManager：表锁/行锁语义、SELECT FOR UPDATE、全局串行兜底
  ├── PrivilegeChecker：对象/列/视图/函数/序列/密钥权限
  └── RecoveryCoordinator：启动恢复状态、故障关闭联动
  ▼
SQL 层 v2
  Lexer → Parser → Binder → Planner → Executor
  ├── ExpressionEvaluator / FunctionLibrary
  ├── AggregateEngine：COUNT/SUM/AVG/MIN/MAX、GROUP BY/HAVING、DISTINCT、CASE
  ├── JoinEngine / SubqueryEngine / SetOperationEngine
  ├── CTEExpander（非递归 WITH）
  ├── DDLExecutor / AlterTableRebuilder / DependencyManager
  ├── ConstraintEngine / IndexMaintainer
  ├── SequenceManager
  ├── ViewExpander
  ├── FunctionManager / ProceduralRuntime
  └── TriggerManager / TriggerExecutor（NEW/OLD、行级/语句级）
  ▼
Catalog v2
  Schema / Table / Column / Constraint / Index / View / Sequence
  Trigger / Function / User / Role / Grant / ColumnGrant / CatalogVersion
  ├── SystemCatalog：只读派生系统视图
  └── SessionParameterManager：search_path/timezone/statement_timeout/isolation
  ▼
Storage Gateway
  唯一 import db_hotpath 的模块
  Engine/TableStore/BPlusTreeIndex/sort_indices 包装
  recovery_bridge：恢复状态、checkpoint、backup/restore
  encryption_bridge：存储加密能力协商/密钥句柄/配置
  HotpathError → SqlError / INTERNAL_ERROR
  ▼
C++ db_hotpath
  TableStore · BPlusTreeIndex · sort_indices
  WAL · fsync · REDO/UNDO · Checkpoint · 页/索引原子持久化
  可选：透明存储加密、物理备份恢复
```

依赖只能向下；只有 `StorageGateway` 接触 `db_hotpath`。

---

## 3. 完整目录结构

```text
src/python/db_service/
  __main__.py
  config.py
  service_state.py
  lifecycle.py
  bootstrap.py

  http/
    server.py
    router.py
    request_parser.py
    response_writer.py
    tls.py

  protocol/
    v2_schemas.py
    codes.py
    limits.py
    capabilities.py

  security/
    password_hasher.py
    key_provider.py
    envelope_encryption.py
    column_crypto.py
    crypto_policy.py
    audit.py
    redaction.py

  auth/
    service.py
    user_manager.py
    role_manager.py

  session/
    manager.py
    session.py
    context.py
    tx_state.py

  dispatch/
    dispatcher.py
    execution_gate.py

  transaction/
    manager.py
    savepoint_manager.py
    undo_log.py
    lock_manager.py
    isolation.py

  sql/
    lexer.py
    parser.py
    ast_nodes.py
    binder.py
    planner.py
    executor.py
    expression.py
    aggregates.py
    join.py
    subquery.py
    set_ops.py
    cte.py
    type_system.py
    function_library.py
    query_rewriter.py
    sql_errors.py

  catalog/
    models.py
    dictionary.py
    bootstrap.py
    version.py
    dependency.py

  ddl/
    executor.py
    alter_table.py
    schema.py
    sequence.py
    index_ddl.py
    view_ddl.py

  constraints/
    engine.py
    foreign_key.py
    naming.py

  indexes/
    maintainer.py

  sequences/
    manager.py

  views/
    expander.py

  privileges/
    checker.py
    column_privilege.py
    grant_manager.py

  functions/
    manager.py
    evaluator.py
    procedural.py

  triggers/
    manager.py
    executor.py
    context.py

  system_catalog/
    views.py
    parameters.py

  result/
    encoder.py

  storage/
    engine_gateway.py
    handle_registry.py
    hotpath_error_map.py
    row_codec.py
    recovery_bridge.py
    encryption_bridge.py

  ops/
    recovery.py
    backup.py
    restore.py
    checkpoint.py
    concurrency_policy.py
    metrics.py
    health.py

  common/
    logging.py
    errors.py
    locking.py
```

---

## 4. 核心模块职责

### 4.1 HTTP / Protocol

- `/api/v2`：`/health`、`/sessions`、`/sessions/{id}/execute`、`/sessions/{id}/script`、`DELETE /sessions/{id}`。
- `GET /health` 返回 `protocol_version=2`、`capabilities`、`limits`、恢复状态。
- `capabilities` 声明：`alter_table`、`sequences`、`triggers`、`functions`、`auth`、`privileges`、`column_privileges`、`system_catalog`、`savepoints`、`crash_recovery`、`backup`、`column_encryption`、`storage_encryption`。
- 认证失败 401；权限不足 `SQL_ERROR` + `42501`；`DB_BUSY` 带 `Retry-After: 1`；Engine 未就绪/恢复失败 503。

### 4.2 Auth / Session / Privilege

- `AuthService`：登录/登出、密码哈希、用户启用/禁用；不存明文密码。
- `SessionManager`：`session_id`、`current_user`、`roles`、`tx_state`、busy、全部失效。
- `PrivilegeChecker`：schema USAGE、表/视图 SELECT/INSERT/UPDATE/DELETE、列级 SELECT/UPDATE、函数 EXECUTE、序列 USAGE、密钥访问。
- `GrantManager`：GRANT/REVOKE、OWNER、GRANT OPTION、角色继承、SET ROLE。
- 权限检查点：Binder 做名称解析和基础权限；Executor 做执行时及 `SECURITY DEFINER` 切换。

### 4.3 ExecutionGate / Transaction / Savepoint / Lock

- `ExecutionGate`：管全局数据库执行权 owner，负责 `DB_BUSY`/`SESSION_BUSY`；不跨 HTTP 请求长期持有线程锁。
- `TransactionManager`：`none/active/aborted`；失败后除 `ROLLBACK` 外返回 `25P02`。
- `SavepointManager`：保存点栈 + `UndoLog`，回滚表行与索引前镜像。
- `LockManager`：表锁/行锁语义、`SELECT ... FOR UPDATE`、全局串行兜底；`SET TRANSACTION ISOLATION LEVEL` 接受并声明实际为串行化等效。
- 实际 `db_hotpath` 调用由短锁/单线程执行器串行化。

### 4.4 SQL 层 v2

支持通用 PostgreSQL 风格子集：

- DDL：CREATE/ALTER/DROP TABLE、SCHEMA、INDEX、VIEW、SEQUENCE、TRIGGER、FUNCTION、USER/ROLE、GRANT/REVOKE。
- DML：INSERT/UPDATE/DELETE ... RETURNING、INSERT ... SELECT。
- 查询：INNER/LEFT/RIGHT/FULL/CROSS JOIN、UNION/UNION ALL/INTERSECT/EXCEPT、非递归 WITH、标量/IN/EXISTS 子查询、CASE/COALESCE/NULLIF/CAST、BETWEEN/IN/LIKE、GROUP BY/HAVING、COUNT/SUM/AVG/MIN/MAX、COUNT(DISTINCT)、ORDER BY/LIMIT/OFFSET。
- 基础函数：字符串、数学、日期、空值函数；`CURRENT_DATE`、`CURRENT_TIMESTAMP`、`CURRENT_USER`。
- 未支持语法返回 `0A000`，不悄悄换方言。

### 4.5 Catalog / DDL / 依赖

- Catalog 是权威元数据，存 Engine 保留 `table_id`；DDL/ALTER/GRANT/触发器/函数与物理对象同 Engine 事务提交。
- `DependencyManager`：视图、触发器、函数、外键、索引依赖；默认 `RESTRICT`，`CASCADE` 可扩展。
- `AlterTableRebuilder`：同一 Engine 事务内建新表 → 扫描转换 → 插入 → 删旧索引/旧表 → 更新 Catalog → 重建索引；失败整体回滚。
- `SystemCatalog` 只读派生系统视图，不重复存元数据。

### 4.6 约束 / 索引 / 序列 / 视图

- `ConstraintEngine`：NOT NULL、CHECK、PK、UNIQUE、FK、外键动作、约束命名。
- `IndexMaintainer`：只同步物理 B+ 树；唯一约束通过唯一索引落地；C++ 不知道外键。
- `SequenceManager`：CREATE SEQUENCE、SERIAL/IDENTITY、nextval/currval。
- `ViewExpander`：只读视图展开；支持视图内 `CURRENT_USER` 等会话过滤。

### 4.7 函数 / 触发器

- 先函数后触发器，避免依赖倒置。
- `FunctionManager`：SQL 标量函数、重载、默认参数、易变性、`SECURITY INVOKER/DEFINER`、`RETURNS trigger`。
- `ProceduralRuntime`：受限过程：DECLARE/BEGIN/END/IF/RETURN/RAISE、变量赋值、SELECT INTO、DML。
- `TriggerManager/Executor`：BEFORE/AFTER、INSERT/UPDATE/DELETE、行级/语句级、`NEW/OLD`、`TG_OP`、递归深度限制、触发器内禁止事务控制；失败使语句失败、事务 `aborted`。

### 4.8 加密与安全

- 传输：`http/tls.py` 或反向代理终止 TLS。
- 凭据：`password_hasher.py` 使用 Argon2id/bcrypt/scrypt + 随机盐。
- 密钥：`key_provider.py` 管主密钥/数据密钥，来自 KMS、环境变量或受保护密钥文件；不写日志、不进 Catalog 明文。
- 存储加密：`encryption_bridge` 向 Engine 传配置/密钥句柄；若 Engine 不支持页级加密，`capabilities.storage_encryption=false`，不得谎报。
- 列级加密：`column_crypto.py` 提供 encrypt/decrypt SQL 函数，密文存 BYTES/TEXT；密钥访问受权限控制。
- 备份加密：`ops/backup.py` 与密钥管理配合。
- 审计脱敏：`audit.py` 记录登录失败、权限变更、密钥访问；`redaction.py` 保证日志/错误不泄露密码、密钥、密文原文。
- 密钥轮换：`envelope_encryption.py` 支持数据密钥封装/解封和轮换。

### 4.9 Storage Gateway / Recovery / Backup

- `EngineGateway` 是唯一 `import db_hotpath` 的模块。
- `recovery_bridge`：启动恢复状态、checkpoint、backup/restore。
- `encryption_bridge`：存储加密能力协商。
- `HotpathError` 只在 StorageGateway 映射；`IO_ERROR`、`INTERNAL_ERROR`、Engine 终态关闭 → `INTERNAL_ERROR`，全部会话失效，`/health` 503。
- `ops/backup.py`：冷备编排：获取执行权 → 回滚/关闭会话 → Engine.close → 复制 data_dir → 重新 Engine.open；热备按 Engine 能力协商。
- `ops/restore.py`：停服 → 替换数据目录 → Engine.open → Catalog 一致性校验 → 启动。

---

## 5. 请求与事务流程

```text
POST /api/v2/sessions
  → AuthService 认证
  → SessionManager 创建 session，记录 current_user/roles
  → 201

POST /api/v2/sessions/{id}/execute
  → 协议校验 → 会话查找 → SESSION_BUSY/DB_BUSY
  → SQL 拆分恰好一条
  → Binder 权限/名称/类型
  → TransactionManager 决定自动提交或加入事务
  → Executor：表达式/函数/触发器/约束/索引/序列
  → ResultEncoder
  → 更新 tx_state，释放/保留执行权

POST /api/v2/sessions/{id}/script
  → 词法拆分、丢弃空语句
  → 不自动包事务；逐条执行
  → 失败停止，返回 statement_index
  → 成功返回 results，tx_state 只在顶层

DELETE /sessions/{id}
  → 回滚 active/aborted，释放执行权和会话
```

---

## 6. 启动、关闭与断电保护

### 启动

1. 解析配置，`Engine.open(data_dir)` 自动执行 WAL 恢复。
2. Engine 返回恢复状态：`clean` / `recovered` / `recovery_failed`。
3. `recovery_failed`：不启动 HTTP，记录错误，`/health` 503。
4. 加载 Catalog，版本校验/迁移；失败则失败关闭。
5. 初始化 Auth/Session/Gate/RecoveryCoordinator。
6. `/health` 返回 `ok`，`capabilities.crash_recovery=true`。

### 关闭

1. 停收请求。
2. 回滚/关闭全部会话。
3. 可选 checkpoint。
4. `Engine.close()`，保证已提交事务持久化、未提交回滚。

### 断电语义

- `COMMIT` 返回成功前必须 WAL `fsync`；未 fsync 不得报告成功。
- 网络断线/超时不能推断提交失败或成功；客户端用新会话核对。
- `INTERNAL_ERROR` 后全部会话失效，等待 `/health` 恢复。
- 恢复后已提交数据保留，未提交不生效。
- Python 不实现 WAL；`RecoveryCoordinator` 负责恢复状态门控和故障关闭。

---

## 7. C++ Engine 契约要求

行存储/索引/排序接口保持兼容，但 Engine 生命周期需扩展或提供兼容桥接：

- `Engine.open(data_dir)` 返回恢复状态，完成自动 REDO/UNDO。
- `Engine.commit()` 成功返回前完成 WAL fsync。
- `Engine.checkpoint()` 可选，用于截断日志和备份。
- `Engine.backup(target)` / `Engine.restore(source)` 或由 Python 冷备编排。
- 恢复失败、日志损坏、页校验失败抛 `IO_ERROR`/`INTERNAL_ERROR`，Engine 终态关闭。
- 存储加密如支持，`Engine.open` 接收加密配置/密钥句柄；不支持则能力声明为 false。

---

## 8. v1 → v2 路线

| 阶段 | 内容 |
|---|---|
| P0 | 抽离 StorageGateway、SessionManager、ExecutionGate、TransactionManager；v1 不回归 |
| P1 | Catalog v2 + CatalogVersion + 依赖图 + 系统目录派生 |
| P2 | DDL 完整：IF EXISTS、DROP CASCADE/RESTRICT、ALTER COLUMN、约束命名、外键动作、序列/SERIAL |
| P3 | 查询/表达式补全：JOIN、UNION、子查询、CTE、CASE/CAST/COALESCE、聚合、基础函数库 |
| P4 | 事务完整：SAVEPOINT/ROLLBACK TO/RELEASE、undo log、隔离级别声明、LockManager、READ ONLY |
| P5 | 认证与权限：用户/角色、GRANT/REVOKE、OWNER、GRANT OPTION、列级权限、权限检查点 |
| P6 | 加密与安全：TLS、密码哈希、KeyProvider、列级加密、审计、脱敏、存储加密能力协商 |
| P7 | 函数与受限过程：SQL 函数、触发器函数、重载、易变性、SECURITY DEFINER |
| P8 | 触发器：BEFORE/AFTER、行级/语句级、递归守卫、失败 aborted |
| P9 | 断电保护与备份：Engine 恢复状态、WAL fsync、checkpoint、冷备/恢复编排 |
| P10 | 协议 v2：认证会话、capabilities、v1 兼容路由 |

---

## 9. 验收重点

- v2 DDL/ALTER/GRANT/触发器/函数与 Engine 事务一致，失败无残留。
- 保存点回滚能撤销表行和索引变更。
- 越权返回 `42501`；授权后成功；列级权限生效。
- 触发器能读写 `NEW/OLD`；失败使事务 `aborted`。
- SQL 函数可在 SELECT 调用；触发器函数可被 `CREATE TRIGGER` 引用。
- 系统目录只读派生，不重复存元数据。
- 断电恢复：已提交保留、未提交消失；恢复失败拒绝服务；`/health` 503。
- 备份恢复后 Catalog 与物理对象一致。
- 加密能力 false 时不得谎报；密钥不进日志。
- C++ `db_hotpath` 行存储/索引/排序接口兼容；Engine 恢复/checkpoint 契约有实现或明确能力声明。
- Python 不硬编码任何调用方业务规则。

---

## 10. 通用性红线

Python 端任何模块不得：

- 硬编码具体应用的表名、列名、约束、视图或初始化 SQL；
- 内置具体业务规则或业务接口；
- 把某个应用的 schema 当作数据库内核结构；
- 让 C++ 识别表名、SQL、会话或业务含义；
- 绕过 `StorageGateway` 直接接触 `db_hotpath`；
- 在 Engine 不支持时谎报断电恢复或透明存储加密。

**结论：这份 v2 框架覆盖通用关系数据库 Python 侧基础闭环：SQL/查询/聚合、DDL/ALTER、约束/索引/序列、视图/系统目录、事务/保存点/锁语义、认证/权限/列权限、函数/触发器、加密/密钥/审计、备份恢复编排、断电恢复门控与故障关闭；同时明确 C++ Engine 必须承担的 WAL/fsync/REDO-UNDO/checkpoint 责任。**

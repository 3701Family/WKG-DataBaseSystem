# WKG 数据库 HTTP-JSON 通讯接口 v2.0

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v2.0（框架 v2.0 基线） |
| 编写日期 | 2026-12-22 |
| 定位 | 框架 v2.0 的 `/api/v2` 对外 HTTP/JSON 协议；实现前先冻结本契约 |
| 传输方式 | HTTP/1.1 + UTF-8 JSON；TLS 可选或由反向代理终止 |
| 默认监听端口 | `12224`（实际 host、port 由部署配置决定） |
| 接口根路径 | `/api/v2` |
| 前置契约 | [Communication-Protocol.md](Communication-Protocol.md) v1.4（仅适用于可选启用的 `/api/v1` 兼容路由） |
| 配套底层契约 | [Python-Cpp_InterfaceDesign-v2.md](Python-Cpp_InterfaceDesign-v2.md) |
| SQL 方言 | PostgreSQL 风格受支持子集；v2 能力清单见第 8 节 |

本文与 `Python-Cpp_InterfaceDesign-v2.md` 共同作为框架 v2.0 的 Python 端实现与验收依据。
v1.4 中未在本文修改的请求校验、JSON 标量编码、结果字段和网络安全性规则继续沿用；
发生冲突时以本文件为准。

## 1. 与 v1 的主要变化

1. 新路径为 `/api/v2`，`protocol_version` 为 `2`；默认端口仍为 `12224`。
2. 创建会话需要用户名/密码认证；会话记录 `current_user`、`roles`、`tx_state`、`busy`。
3. `GET /health` 增加 `capabilities` 对象，声明当前运行实例可用能力。
4. 新增保存点、只读事务、用户/角色/权限、序列、触发器、函数、ALTER TABLE、系统目录和列级加密等 SQL 能力。
5. 权限不足是 `SQL_ERROR` + SQLSTATE `42501`；认证失败是新的 HTTP 401 错误 `AUTH_FAILED`。
6. `/api/v1` 兼容路由**默认关闭**，只有部署配置显式启用时才保留 v1.4 行为（不认证）；
   不得在对外部署中默认开启。
7. 本版本不新增 HTTP 路由；仍只有五个接口。用户、角色、GRANT、备份等通过 SQL 或运维配置完成，
   不臆造额外管理端点。

## 2. 基本约定

- 所有 JSON 文本编码为 UTF-8；带请求体的方法必须发送 `Content-Type: application/json`。
- 所有 JSON 响应（含错误）的 `Content-Type` 为 `application/json; charset=utf-8`；成功 `DELETE` 为 204 无响应体。
- 请求体默认上限为 `1,048,576` 字节；`max_rows` 默认上限 `10,000`，缺省 `1,000`；
  实际值以当前实例的 `GET /api/v2/health` 返回的 `limits` 为准。
- 请求 JSON 不接受未定义的顶层字段。协议/请求形状失败返回 400 `INVALID_REQUEST`，且不改变会话的 `tx_state`。
- 会话 ID 是不透明 bearer 标识，不是登录凭证；持有一个有效 `session_id` 可以以该会话身份执行 SQL，
  必须通过 TLS 或受保护网络传输并妥善保管。v2 不引入单独的 `Authorization` 头。
- TLS 可选：
  - 服务可直接启用 TLS（配置证书/私钥/最低协议版本）并使用 `https://`；
  - 或服务只监听回环/受信内网，由反向代理终止 TLS；
  - 没有 TLS 的部署只在回环地址或完全受信的网络中使用。
- `/api/v1` 兼容路由仅在显式启用时存在，行为严格等于 v1.4，始终不认证；v2 的认证和权限不会注入 v1 路由。
  启用 v1 兼容路由的实例应在受信环境运行，并视为迁移兼容用途。

## 3. 接口一览

路径均相对于 `/api/v2`：

| 方法与路径 | 用途 | 成功状态 | 认证 |
| --- | --- | --- | --- |
| `GET /health` | 就绪状态、协议版本、实际限额和能力 | 200 | 不需要 |
| `POST /sessions` | 认证并创建会话（登录） | 201 | 请求体提供用户名/密码 |
| `POST /sessions/{session_id}/execute` | 执行一条 SQL | 200 | 有效 session |
| `POST /sessions/{session_id}/script` | 按顺序执行 SQL 脚本 | 200 | 有效 session |
| `DELETE /sessions/{session_id}` | 回滚未提交事务并删除会话（登出） | 204 | 有效 session |

路径不存在返回 404 `ROUTE_NOT_FOUND`；路径存在但方法不支持返回 405 `METHOD_NOT_ALLOWED` 且响应头带
`Allow`。响应始终为 JSON 错误结构，不能返回 HTML 堆栈。

## 4. 健康检查

### `GET /api/v2/health`

不需要会话，不执行 SQL，不受当前事务或 `DB_BUSY` 影响。只有 Engine 已打开、字典加载/迁移完成、
认证子系统已就绪且服务可以创建会话时，才返回 200：

```json
{
  "status": "ok",
  "protocol_version": 2,
  "limits": {
    "max_request_bytes": 1048576,
    "max_rows": 10000,
    "default_max_rows": 1000
  },
  "capabilities": {
    "alter_table": true,
    "sequences": true,
    "triggers": true,
    "functions": true,
    "auth": true,
    "privileges": true,
    "system_catalog": true,
    "savepoints": true,
    "column_encryption": true,
    "storage_encryption": false,
    "backup": false
  }
}
```

`capabilities` 每项为布尔值，客户端必须忽略不认识的键，并只按值为 `true` 的能力分支：

- `alter_table`：`ALTER TABLE ...` 及其索引/约束重建；
- `sequences`：序列、`SERIAL`/`IDENTITY`、`nextval/currval`；
- `triggers`、`functions`：受限过程运行时和触发器；
- `auth`、`privileges`：本文件的认证、角色与对象级 GRANT/REVOKE；
- `system_catalog`：只读的 `information_schema` 风格系统视图和会话参数；
- `savepoints`：`SAVEPOINT` / `ROLLBACK TO` / `RELEASE`；
- `column_encryption`：Python 列级加密函数及密钥访问检查可用；
- `storage_encryption`：**当前运行实例**是否在以 Engine 透明加密方式打开的数据目录上运行。
  只有 `db_hotpath` 提供框架 v2.0 的加密扩展且数据目录以密钥打开时为 `true`；否则为 `false`，
  不能把 OS/卷加密或列级加密伪装成该能力。
- `backup`：是否启用了服务端备份能力；v2.0 不定义备份 HTTP 路由，本项默认 `false`，客户端不得据此猜测端点。

未就绪、停服、Engine 终态关闭或初始管理员尚未引导完成时返回 503：

```json
{
  "error": {
    "code": "SERVICE_UNAVAILABLE",
    "sqlstate": null,
    "message": "Service is not ready",
    "tx_state": null
  }
}
```

## 5. 会话接口

### 5.1 创建会话（登录）

`POST /api/v2/sessions`

请求体字段：

| 字段 | 必填 | 类型 | 规则 |
| --- | --- | --- | --- |
| `username` | 是 | string | 非空；按数据库标识符的用户名精确匹配（未加引号的名字由 SQL 层规则折叠小写） |
| `password` | 是 | string | 非空原文密码；仅用于本次认证，不写入日志/错误/响应 |
| `client_name` | 否 | string | 最长 100 个字符，仅用于诊断 |

不接受未知字段。多余/缺失字段、类型不对、空用户名或空密码是 400 `INVALID_REQUEST`。
密码校验失败（含不存在的用户名、错误密码、已禁用用户）统一返回 401 `AUTH_FAILED`，消息不得泄露
用户名是否存在：

```json
{
  "error": {
    "code": "AUTH_FAILED",
    "sqlstate": "28P01",
    "message": "authentication failed",
    "tx_state": null
  }
}
```

认证失败不得创建会话，不得消耗/改变其它会话的执行权或事务状态。登录失败按安全审计策略记录（不含密码）。

成功返回 **201 Created**：

```json
{
  "session_id": "s_7f3c2e0b1a9d4c8fa5c85b3c0e2a7d61",
  "protocol_version": 2,
  "current_user": "alice",
  "roles": ["alice", "app_role"],
  "tx_state": "none"
}
```

- `current_user`：本次认证的登录名。
- `roles`：该用户的有效角色名数组，包含登录名本身以及通过 `GRANT role TO user/role` 递归生效的角色；
  顺序不保证。数组是创建会话时的快照，实际权限检查始终读取 Catalog 的当前授权状态。
- `session_id` 使用不可猜随机字符串，不复用已删除 ID；只存在于当前服务进程，不提供枚举接口。
- 会话成功创建后若发生认证子系统内部故障，按 500 `INTERNAL_ERROR` 规则使全部会话失效。
- 服务端不提供匿名会话、HTTP 注册接口或默认口令。初始管理员由部署配置/运维初始化；用户目录为空且未完成
  初始管理员引导时，服务不能对外返回健康就绪。

### 5.2 执行 SQL

`POST /api/v2/sessions/{session_id}/execute`

请求体与 v1.4 相同：

| 字段 | 必填 | 类型 | 规则 |
| --- | --- | --- | --- |
| `sql` | 是 | string | 按 SQL 词法拆分为非空语句后必须恰好一条；否则 400 `INVALID_REQUEST` |
| `params` | 否 | array | 默认 `[]`；只允许 JSON 标量；`$n` 编号/重复/个数规则沿用 v1.4 第 5 节 |
| `max_rows` | 否 | integer | `0..limits.max_rows`；缺省 `limits.default_max_rows`；只截断返回，不取消执行 |

请求先完成协议字段校验，再校验会话并获取本会话执行权；会话必须属于当前有效用户且未被禁用。
权限、类型、语法和执行错误由 SQL 层返回 `SQL_ERROR`。成功结果结构沿用 v1.4：
`kind`、`columns`、`rows`、`affected_rows`、`truncated`、`tx_state`；本版本没有新的结果字段。

认证/权限相关规则：

- 任一语句在 Binder/Executor 的名称解析、读写对象或函数/序列/密钥访问检查中发现权限不足，
  返回 HTTP 400 `SQL_ERROR`，`sqlstate="42501"`（`insufficient_privilege`）。
- 权限错误是 SQL 错误：`active` 事务中失败后 `tx_state` 变为 `aborted`；自动提交模式下该语句整体回滚，
  `tx_state` 保持 `none`。
- 每个请求都重新检查会话对应用户是否仍存在/启用；被删除或禁用的用户、以及因内部故障被清除的会话，
  后续请求返回 404 `SESSION_NOT_FOUND`（`tx_state` 为 `null`）。
- 无权限读取/写入表、视图、函数、序列、schema、密钥时不得泄露对象内容；具体对象存在性提示可为通用错误。

### 5.3 执行 SQL 脚本

`POST /api/v2/sessions/{session_id}/script`

仅接受 `sql`（string）和可选 `max_rows`；不接受 `params`、`username`、`password` 或其它字段。
脚本由 SQL 词法层按顶层分号拆分并丢弃空语句，至少一条；不自动包事务；逐条执行并在首次失败时停止。
每条语句适用与 `/execute` 相同的认证/权限/事务/保存点/约束规则，`max_rows` 对每条结果集分别生效。

成功响应与 v1.4 相同：`results` 数组（每个元素是单个结果结构，但不带 `tx_state`）以及顶层 `tx_state`。
失败响应不返回部分 `results`，错误对象带 0 基 `statement_index`（只数非空语句）。
脚本中出现 `$n` 按绑定错误 `SQL_ERROR` 处理（`/script` 不接收参数）。

### 5.4 删除会话（登出）

`DELETE /api/v2/sessions/{session_id}`

成功 204 无响应体；不存在/已删除/因认证失效的会话返回 404 `SESSION_NOT_FOUND`。
若会话处于 `active` 或 `aborted`，必须先成功回滚整个事务，再释放执行权和会话；回滚失败属于
500 `INTERNAL_ERROR` 并触发全局会话失效，不能声称删除成功。

## 6. JSON 中的 SQL 值

SQL 值类型与 v1.4 完全一致，不新增 `type_code`：

- `BOOL` → JSON boolean；
- `INT` → 参数可传 JSON 整数或十进制整数字符串；结果在 `±9007199254740991` 内为 JSON number，
  否则为十进制字符串；始终按有符号 64 位和列的 SQL 子类型检查范围；
- `DECIMAL` → 十进制字符串（参数 JSON number 返回 `SQL_ERROR`，不得静默舍入或用二进制浮点）；
- `TEXT` → string；`VARCHAR(n)` 长度由 SQL 层检查；
- `DATE` → `YYYY-MM-DD`；
- `TIMESTAMP` → 带时区的 RFC 3339 字符串，服务端归一化为 UTC 输出，如 `2026-12-22T03:42:27.123456Z`；
- `TIMESTAMP_NTZ` → 不带时区偏移的 `YYYY-MM-DDTHH:MM:SS[.ffffff]`；
- `BYTES` → 标准 Base64 字符串。

`NULL` 为 JSON `null`。参数的编号、重用、跳号和个数规则沿用 v1.4 第 5 节。
新增的列级加密函数把密文保存在已有 `BYTES`/`TEXT` 列中，不改变 JSON 编码。

## 7. 事务、保存点、并发与错误

### 7.1 会话状态

每个会话始终是 `none`、`active` 或 `aborted`，并在每个 `/execute` 响应和 `/script` 最外层响应中返回。
除下面新增的保存点规则外，v1.4 第 6.1 节状态机全部继续适用：

- `none` 下没有显式事务，单条 SQL 自动提交；成功/失败后仍为 `none`；
- `START TRANSACTION`（`BEGIN` 别名）成功后为 `active`，并在显式事务期间持有数据库执行权；
- `active` 中再次 `START TRANSACTION`/`BEGIN` 是无害空操作；
- `active` 中任意 SQL 失败后变为 `aborted`，之后除 `ROLLBACK`、`ROLLBACK TO SAVEPOINT` 或删除会话外
  其余 SQL 返回 `SQLSTATE=25P02`；`COMMIT` 不会提交；
- `none` 下 `COMMIT`/`ROLLBACK` 是无害空操作；
- `aborted` 下的 `ROLLBACK` 成功后回到 `none`。

### 7.2 保存点（`capabilities.savepoints=true`）

SQL 支持：

```sql
SAVEPOINT name;
ROLLBACK TO [SAVEPOINT] name;
RELEASE [SAVEPOINT] name;
```

- 保存点命令只在显式事务中有意义：`none` 状态返回 `SQL_ERROR`，SQLSTATE `25P01`。
- `SAVEPOINT name` 压入保存点；重复名称遮蔽旧同名保存点。名字按 SQL 标识符规则折叠/保留大小写。
- `ROLLBACK TO name` 撤销该保存点建立之后的行和索引前镜像，**保留该保存点本身**，并释放其后建立的保存点；
  在 `active` 和 `aborted` 状态都可用；成功后状态为 `active`。不存在的保存点或已被释放的保存点返回
  `SQL_ERROR`，SQLSTATE `3B001`。
- `RELEASE name` 释放该保存点及其后建立的保存点，事务保持 `active`；`aborted` 状态下的释放返回 `25P02`。
- v2.0 保存点恢复范围是 DML 造成的行及索引变化。活动保存点存在期间执行 DDL/GRANT/REVOKE/触发器或函数
  等 Catalog 变更返回 `SQL_ERROR`（`0A000`），并让当前显式事务进入 `aborted`；DDL 本身只在整事务
  `ROLLBACK`/提交边界上生效。序列的 `nextval` 不因保存点回滚而回退。
- 成功/失败后的 `tx_state` 仍以响应顶层字段为准；`/script` 中保存点同样按上述规则参与 `statement_index`。

### 7.3 隔离级别与只读事务

v2 内核仍是全局串行执行，不提供 MVCC 或并发快照。接受
`SET TRANSACTION ISOLATION LEVEL READ COMMITTED|REPEATABLE READ|SERIALIZABLE` 以及
`START TRANSACTION READ ONLY` / `SET TRANSACTION READ ONLY`：

- 任何隔离级别声明都按全局串行化语义执行，不声称提供并发读一致性或非阻塞；
- `READ ONLY` 显式事务中写表、写序列、DDL、GRANT 等写操作返回 `SQL_ERROR`，SQLSTATE `25006`，
  并使事务进入 `aborted`；只读查询、事务命令和保存点回滚仍可用；
- 在 `none` 状态设置事务级参数只在当前显式事务生效；`SET` 的会话级参数作用于当前会话。

### 7.4 并发限制

v1.4 第 6.2～6.3 节的 `SESSION_BUSY`、`DB_BUSY` + `Retry-After: 1`、全局 `ExecutionGate`、
`GET /health` 不受 DB_BUSY 影响、创建/删除不因 DB_BUSY 被拒绝等规则全部不变。
认证失败不改变已有会话状态；用户被禁用/删除后的当前请求按 404 `SESSION_NOT_FOUND` 处理。

### 7.5 错误响应

统一错误结构保持 v1.4：

```json
{
  "error": {
    "code": "SQL_ERROR",
    "sqlstate": "42501",
    "message": "permission denied for table ...",
    "tx_state": "aborted"
  }
}
```

新增/明确的状态码与 SQLSTATE：

| HTTP | error.code / SQLSTATE | 触发条件 |
| --- | --- | --- |
| 401 | `AUTH_FAILED` / `28P01` | 用户名/密码错误、用户已禁用；只在 `POST /sessions` 出现 |
| 400 | `SQL_ERROR` / `42501` | 权限不足（对象/函数/序列/密钥访问） |
| 400 | `SQL_ERROR` / `3B001` | 未定义或已释放的保存点 |
| 400 | `SQL_ERROR` / `25P01` | `SAVEPOINT`/`ROLLBACK TO`/`RELEASE` 不在显式事务中 |
| 400 | `SQL_ERROR` / `25006` | `READ ONLY` 事务中尝试写入 |
| 400 | `SQL_ERROR` / `0A000` | 未支持功能，或活动保存点存在时的 DDL/Catalog 变更 |

v1.4 的全部错误码、HTTP 状态、`REQUEST_TOO_LARGE`/`UNSUPPORTED_MEDIA_TYPE`、`INTERNAL_ERROR` 后全部会话失效
与 `/health` 503 规则不变。`INTERNAL_ERROR` 的 `tx_state` 仍为 `null`。

## 8. SQL 能力清单（v2.0）

以下能力是框架 v2.0 的目标集合；服务端只对 `capabilities` 中实际为 `true` 的项承诺：

- DDL：`CREATE [UNIQUE] INDEX`、`DROP ... [IF EXISTS] [CASCADE|RESTRICT]`、完整性约束命名、
  `ALTER TABLE`（增删改列、增删约束、重建索引）、schema、sequence、view、trigger、function、
  user、role；DDL 与 Catalog 元数据在同一 Engine 事务中提交/回滚。
- 序列：`CREATE SEQUENCE`、`SERIAL`/`IDENTITY`、`nextval`、`currval`；序列分配不因保存点回滚
  （`ROLLBACK` 是否回退序列值由序列元数据声明；v2.0 默认不回退）。
- DML/查询：`INSERT ... SELECT`、`INNER/LEFT/RIGHT/FULL/CROSS JOIN`、`UNION/INTERSECT/EXCEPT`、
  子查询、`EXISTS/IN`、`CASE/COALESCE/NULLIF/CAST`、基础字符串/数学/日期函数、
  `GROUP BY/HAVING/ORDER BY/LIMIT/OFFSET`。
- 认证与权限：用户启用/禁用/改密、角色、`GRANT/REVOKE`、OWNER、`GRANT OPTION`、schema USAGE、
  表/视图 DML、函数 EXECUTE、序列 USAGE、密钥访问；默认按对象属主和已授权角色检查。
- 函数/触发器：受限过程运行时（`DECLARE/BEGIN/END/IF/RETURN/RAISE` 等子集）、
  `SECURITY INVOKER/DEFINER`、`BEFORE/AFTER` 触发器、行级/语句级、`NEW/OLD`、递归深度限制；
  触发器内禁止事务控制，失败使语句失败并在显式事务中进入 `aborted`。不支持完整 PL/pgSQL 以外的过程语言。
- 系统目录：只读 `information_schema` 风格视图从 Catalog 派生；`SHOW`/`SET` 会话参数
  （如 `search_path`、`timezone`、`statement_timeout`；超时若要取消执行必须由 Python 在语句边界实现，
  不声称能中断正在运行的 C++ 原始调用）。
- 列级加密：`encrypt(key_name TEXT, plaintext TEXT) RETURNS BYTEA`、
  `decrypt(key_name TEXT, ciphertext BYTEA) RETURNS TEXT`；密钥由部署的 KeyProvider 提供，
  函数访问受权限检查。NULL 参数返回 NULL；密钥缺失/无权限/认证失败按 `SQL_ERROR` 报告适当的
  `42501`/`22000`/`22P02` SQLSTATE，具体错误消息不得包含密钥材料。对密文的等值/范围/唯一约束
  不具备明文语义，应用应自行使用额外确定性摘要列（若需要），不得把随机加密值当作可排序明文。
- 未列入或不支持的 PostgreSQL 功能返回 `SQL_ERROR`，常见 SQLSTATE `0A000`；不得静默换方言。

## 9. 安全与部署边界

- 密码只以不可逆加盐哈希保存，绝不出现在日志、错误响应、审计明文或协议回显中。
- 登录失败、权限变更、GRANT/REVOKE、密钥访问写入安全审计；密码/密钥/密文原文不写日志。
- 列级加密密钥来自 KeyProvider/KMS/受保护密钥文件，不写入 Catalog 明文；
  存储透明加密只由 `db_hotpath` API 版本/能力协商，Python 不伪造 `storage_encryption=true`。
- TLS 不是在传输层之外的替代品：没有 TLS 的 `/api/v2` 仅在回环或受保护内网使用。
- v2.0 不包含匿名注册、OAuth/OIDC、PostgreSQL wire protocol、完整 pg_catalog、应用业务表或业务规则。
  备份 HTTP 路由、WAL/崩溃恢复、MVCC/并发事务、死锁检测和页级备份恢复不在本版协议范围。

## 10. 与 v1.4 的兼容检查清单

实现 v2.0 时应至少验证：

1. `GET /api/v2/health` 返回 `protocol_version=2`、完整 `limits` 和按运行实例如实填写的 `capabilities`；
2. 错误密码/禁用用户返回 401 `AUTH_FAILED`，不创建会话；缺字段/未知字段仍是 400 `INVALID_REQUEST`；
3. 创建会话返回 `current_user`/`roles`，后续 `/execute`、`/script`、`DELETE` 需要有效会话；
4. 权限不足返回 400 `SQL_ERROR` + `42501`，在 `active` 事务中变为 `aborted`；
5. `SAVEPOINT`/`ROLLBACK TO`/`RELEASE`、`READ ONLY` 和隔离级别声明的状态转换符合第 7 节；
6. `DB_BUSY` 带 `Retry-After: 1`，`SESSION_BUSY`、`INTERNAL_ERROR` 失效、`/health` 503 与 v1.4 一致；
7. 每个返回 2xx 的 `/script` 摘要仍只有顶层 `tx_state`；失败带正确 `statement_index`；
8. 在 `db_hotpath` API v1 下 `storage_encryption=false` 且服务可正常运行；API v2 时按实际配置报告；
9. v1 兼容路由只有在显式开启时才存在，默认不可匿名访问任何 `/api/v1` 写入口。

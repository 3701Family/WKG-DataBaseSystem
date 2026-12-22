# WKG 数据库 HTTP-JSON 通讯接口 v2.0

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v2.0（按 2026-12-22 修订后的框架重规划） |
| 编写日期 | 2026-12-22 |
| 定位 | 框架 v2.0 的 `/api/v2` 对外 HTTP/JSON 协议 |
| 传输方式 | HTTP/1.1 + UTF-8 JSON；TLS 可选或由反向代理终止 |
| 默认监听端口 | `12224`（实际 host、port 由部署配置决定） |
| 接口根路径 | `/api/v2` |
| 前置版本 | [Communication-Protocol.md](Communication-Protocol.md) v1.4（仅 `/api/v1` 兼容路由使用） |
| 框架依据 | [Python-Service-Architecture-v2.md](Python-Service-Architecture-v2.md)（含 WAL/fsync/恢复/备份要求） |
| 配套底层契约 | [Python-Cpp_InterfaceDesign-v2.md](Python-Cpp_InterfaceDesign-v2.md) |
| SQL 方言 | PostgreSQL 风格受支持子集；v2 能力范围见第 8 节 |

本文完整定义框架 v2.0 的 HTTP 层、认证会话、SQL 能力范围、事务/保存点、权限、加密接口语义和
错误契约。实现与验收以本文为准；v1.4 只用于可选启用的 `/api/v1` 兼容路由。

## 1. 与 v1 的主要变化

1. 新路径为 `/api/v2`，`protocol_version` 为 `2`；默认端口仍为 `12224`。
2. 创建会话需要用户名/密码认证；会话记录 `current_user`、`roles`、`tx_state`、`busy`。
3. `GET /health` 增加 `capabilities` 对象，声明当前运行实例真实可用的能力。
4. 新增保存点、只读事务、隔离级别声明、用户/角色/GRANT、schema、ALTER TABLE、序列、
   触发器、函数、非递归 CTE、系统目录、会话参数、列级权限和加密等 SQL 语义。
5. 权限不足是 `SQL_ERROR` + SQLSTATE `42501`；认证失败是新的 HTTP 401 错误 `AUTH_FAILED`。
6. `/api/v1` 兼容路由**默认关闭**；只有部署配置显式启用才保留 v1.4 行为（不认证），
   不得在对外部署中默认开启。
7. v2.0 不新增 HTTP 路由；仍只有五个接口。用户、角色、GRANT 通过 SQL 完成，备份恢复通过运维编排；
   `/health` 新增恢复状态，`capabilities` 新增 `column_privileges` 与 `crash_recovery`。
8. 没有新增 SQL 标量 `type_code`；列级密文使用已有 `BYTES`/`TEXT` 列。
9. **断电保护是 v2.0 强制能力**：`COMMIT` 返回成功前 Engine 必须完成 WAL `fsync`；启动必须完成 REDO/UNDO
   并如实报告 `clean`/`recovered`。没有崩溃恢复的 Engine 不能作为完整的 v2.0 服务就绪。
   本协议不暴露任何可绕过 WAL 的“快速提交”选项。

## 2. 基本约定

- 所有 JSON 文本编码为 UTF-8。带请求体的方法必须发 `Content-Type: application/json`；
  参数只允许 `charset=utf-8`。`Content-Type` 缺失或不匹配返回 415。
- 所有 JSON 响应（含错误）的 `Content-Type` 为 `application/json; charset=utf-8`；
  成功 `DELETE` 返回 204，无响应体、无 `Content-Type`。
- 请求体默认上限 `1,048,576` 字节；`max_rows` 默认上限 `10,000`，缺省 `1,000`；
  实际值以当前实例的 `GET /api/v2/health` 返回的 `limits` 为准。请求体超限返回 413。
- 请求 JSON 只接受对象；不接受未定义的顶层字段。协议/请求形状错误返回 400 `INVALID_REQUEST`，
  且不改变已有会话的 `tx_state`。
- `session_id` 是不透明 bearer 标识，不是登录凭证本身；持有有效 `session_id` 可执行该会话的 SQL。
  必须通过 TLS 或受保护网络传输并妥善保管。v2 不增加 `Authorization` 头或 token 端点。
- TLS 可选：
  - 服务直接启用 TLS（证书/私钥/最低协议版本由部署配置）时使用 `https://`；
  - 或服务只监听回环/受信内网，由反向代理终止 TLS；
  - 没有 TLS 时 `/api/v2` 的密码和会话 ID 都是明文传输，只能用于回环或完全受信网络。
- `/api/v1` 兼容路由只有在显式配置启用时才存在，行为严格等于 v1.4 且始终不认证；
  v2 的认证、权限和 capabilites 不注入 v1 路由。启用 v1 兼容路由视为迁移兼容，需受信部署。

## 3. 接口一览

路径均相对于 `/api/v2`：

| 方法与路径 | 用途 | 成功状态 | 认证 |
| --- | --- | --- | --- |
| `GET /health` | 就绪状态、协议版本、实际限额和运行时能力 | 200 | 不需要 |
| `POST /sessions` | 认证并创建会话（登录） | 201 | 请求体提供用户名/密码 |
| `POST /sessions/{session_id}/execute` | 执行一条 SQL | 200 | 有效 session |
| `POST /sessions/{session_id}/script` | 按顺序执行 SQL 脚本 | 200 | 有效 session |
| `DELETE /sessions/{session_id}` | 回滚未提交事务并删除会话（登出） | 204 | 有效 session |

路径不存在返回 404 `ROUTE_NOT_FOUND`；路径存在但方法不支持返回 405 `METHOD_NOT_ALLOWED`，
响应头带 `Allow`，响应体为 JSON 错误。HTTP 层不解析 SQL、不维护事务状态。

## 4. 健康检查

### `GET /api/v2/health`

不需要会话，不执行 SQL，不受当前事务或 `DB_BUSY` 影响。只有 Engine 已打开并完成启动恢复
（`recovery_status` 为 `clean` 或 `recovered`）、数据字典已加载/迁移、认证子系统及 KeyProvider
初始化完成、服务能够创建会话时才返回 200：

```json
{
  "status": "ok",
  "protocol_version": 2,
  "recovery_status": "clean",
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
    "column_privileges": true,
    "system_catalog": true,
    "savepoints": true,
    "crash_recovery": true,
    "column_encryption": true,
    "storage_encryption": false,
    "backup": true
  }
}
```

`capabilities` 每项为布尔值，表示**当前运行实例**是否实际可用该能力；客户端必须忽略不认识的键，
只对值为 `true` 的项使用对应 SQL/功能，不能只按版本号猜能力：

| 能力键 | 含义与为 true 的条件 |
| --- | --- |
| `alter_table` | 支持 `ALTER TABLE` 及 Python 侧表重建；v2.0 核心实现稳定后必须为 true |
| `sequences` | 支持序列、`SERIAL`/`IDENTITY`、`nextval/currval` |
| `triggers` | 支持 BEFORE/AFTER 触发器和受限过程运行时 |
| `functions` | 支持 SQL 标量函数、过程函数和 `SECURITY INVOKER/DEFINER` |
| `auth` | 用户名/密码登录、登出和用户状态管理可用 |
| `privileges` | 角色、GRANT/REVOKE、属主及对象级权限检查可用 |
| `column_privileges` | 列级 SELECT/UPDATE 权限与列授权可用（与 `privileges` 分开如实声明） |
| `system_catalog` | 只读 `information_schema` 视图和 `SHOW`/`SET` 会话参数可用 |
| `savepoints` | `SAVEPOINT`/`ROLLBACK TO`/`RELEASE` 可用 |
| `crash_recovery` | Engine 提供 WAL + fsync/FlushFileBuffers + REDO/UNDO 恢复且已完成启动恢复；**v2.0 完整就绪必须为 true**。缺失时服务不得进入正常服务状态，不能以 Python 定时快照冒充 |
| `column_encryption` | 列级加密函数已启用且已配置至少一个 KeyProvider/密钥；否则为 false |
| `storage_encryption` | Engine 支持透明存储加密且当前以加密方式打开数据目录时为 true；不支持/未配置时为 false，不得谎报 |
| `backup` | Python 备份编排（冷备/已协商的热备）已启用时为 true；v2.0 不定义备份 HTTP 路由，冷备可用时可以且应当为 true |

`recovery_status` 只能出现在 200 响应中且只有两个值：

- `clean`：本次启动不需要恢复（上次干净关闭或全新数据库）；
- `recovered`：启动时已成功执行 WAL REDO/UNDO 并完成一致性校验，随后才返回 200。

`recovery_failed` 不可返回 200：WAL 损坏、恢复失败或页校验失败时 Engine 进入终态关闭，服务绝不进入
就绪状态、不创建会话、不执行 SQL。普通部署不开放业务端口；仅管理用的健康端点（若部署启动）
只能返回 503 `SERVICE_UNAVAILABLE`。不得重试 COMMIT 或让客户端继续写同一数据库。

未就绪、停服、Engine 终态关闭、恢复失败、缺少 `crash_recovery`、字典/迁移失败或初始管理员尚未引导
完成时返回 503：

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

请求体字段（不接受其它顶层字段）：

| 字段 | 必填 | 类型 | 规则 |
| --- | --- | --- | --- |
| `username` | 是 | string | 非空；按 Catalog 中用户名精确匹配（区分大小写）。通过未加引号的 SQL 创建的用户名已经折叠为小写 |
| `password` | 是 | string | 非空原文密码；只用于认证，不写日志、错误、审计明文或回显 |
| `client_name` | 否 | string | 最长 100 个字符，仅用于服务日志/诊断 |

字段缺失、类型不对、空字符串或者未知字段属于 400 `INVALID_REQUEST`。
密码错误、用户名不存在、用户已禁用统一返回 401 `AUTH_FAILED`，不得泄露用户是否存在：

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

认证失败不创建会话，不改变任何已有会话的执行权或 `tx_state`。登录/失败按审计策略记录；
审计不得包含密码原文。服务端不提供匿名会话、HTTP 注册接口或默认口令。初始管理员由部署配置/
运维初始化；用户目录为空且未完成引导时 `/health` 不能返回 ok。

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
- `roles`：该用户的有效角色名数组，包含登录名本身和通过 `GRANT role TO user/role` 递归生效的角色；
  顺序不保证。数组是创建会话时的快照，每次权限判断仍读取 Catalog 当前授权状态。
- `session_id` 是 `s_` 前缀加高熵随机字符，不复用已删除 ID；仅存在于内存，不提供枚举接口。
- 会话没有空闲过期计时器；客户端断开 TCP 不会自动删除会话。
- 用户被删除/禁用后，该用户的现存会话在下一次请求失效并返回 404 `SESSION_NOT_FOUND`。

### 5.2 执行 SQL

`POST /api/v2/sessions/{session_id}/execute`

请求体字段：

| 字段 | 必填 | 类型 | 规则 |
| --- | --- | --- | --- |
| `sql` | 是 | string | 按词法拆分为非空语句后必须恰好一条；空、只有分号/注释或多条都是 400 `INVALID_REQUEST` |
| `params` | 否 | array | 默认 `[]`；只能包含 JSON 标量（null/bool/number/string），不能嵌套对象/数组 |
| `max_rows` | 否 | integer | `0..limits.max_rows`；缺省 `limits.default_max_rows`；只截断返回行，不取消执行 |

处理顺序：

1. HTTP 层检查 Content-Type、大小、UTF-8 JSON 对象和顶层字段；
2. Dispatcher 查认证会话（不存在返回 404 `SESSION_NOT_FOUND`，请求体校验先于或后于会话查找的
   错误优先级：形状错误始终 400，不改变任何会话状态）；
3. 同会话在途返回 409 `SESSION_BUSY`；全局执行权属其它会话返回 409 `DB_BUSY` + `Retry-After: 1`；
4. 词法拆分恰好一条语句，再由 Binder 检查名称、参数、类型和权限；
5. TransactionManager 决定自动提交或加入当前显式事务；
6. Executor 执行 DDL/DML/查询/函数/触发器/约束/索引/序列/加密函数并编码结果；
7. 成功响应带执行后的 `tx_state`，再释放/保留执行权。

请求中的 `$n` 参数、类型绑定和非法值错误属于 SQL 绑定错误，映射为 `SQL_ERROR`；
协议字段缺失、未知顶层字段、`params` 形状不是标量数组、`max_rows` 越界等属于 `INVALID_REQUEST`。

成功响应（有结果集）示例：

```json
{
  "kind": "rows",
  "columns": [
    {"name": "id", "type_code": "INT", "type_name": "integer"},
    {"name": "name", "type_code": "TEXT", "type_name": "character varying(20)"}
  ],
  "rows": [[1, "alice"], [2, null]],
  "affected_rows": null,
  "truncated": false,
  "tx_state": "active"
}
```

命令结果示例：

```json
{
  "kind": "command",
  "columns": [],
  "rows": [],
  "affected_rows": 1,
  "truncated": false,
  "tx_state": "active"
}
```

结果字段规则：

- `kind` 为 `rows`（`SELECT`、`RETURNING`、`nextval/currval`、`SHOW` 等）或 `command`；
- `columns` 按位置对应 `rows[i]`，列名可重复；别名/表达式名可能重复，客户端不能把行当按名对象；
- `columns[].type_code` 是第 6 节的八种之一；`type_name` 仅供显示，不能用于分支；
- NULL 是 JSON `null`；`max_rows=0` 合法，返回空 `rows` 和列信息，仍可据 `truncated` 判断是否有截断；
- `affected_rows`：DML 的实际影响行数（即使带 `RETURNING` 也是实际行数）；查询、DDL、
  `START TRANSACTION/COMMIT/ROLLBACK/SAVEPOINT/RELEASE` 为 `null`；
- `truncated` 仅在结果集行数超过 `max_rows` 时为 true；命令恒为 false；
- `tx_state` 是成功执行后本会话的状态；错误响应在 `error.tx_state` 中给出。

### 5.3 执行 SQL 脚本

`POST /api/v2/sessions/{session_id}/script`

只接受 `sql`（string）和可选 `max_rows`（规则同 `/execute`）；不接受 `params`、`username`、
`password` 或其它字段（出现即为 400 `INVALID_REQUEST`）。

- 词法层按顶层分号拆分，字符串、双引号标识符、行注释、块注释中的分号不是分隔符；
- 丢弃空语句后至少一条，否则 400 `INVALID_REQUEST`；
- 不自动包事务；逐条顺序执行，每条语句的自动提交/显式事务/保存点规则与 `/execute` 相同；
- 整个脚本请求持有一次数据库执行权和本会话 busy 标记；结束时若 `tx_state="none"` 释放，
  若为 `active`/`aborted` 则由本会话继续持有执行权；
- `max_rows` 对每条产生结果集的语句分别生效；被截断不阻止后续语句；
- 任何语句 SQL 错误立即停止，HTTP 400 `SQL_ERROR`，错误对象带 0 基 `statement_index`
  （仅数丢弃空语句后的非空语句）；不返回部分 `results`；
- 前面已自动提交的语句保留；显式事务中未提交修改保持挂起，直到客户端 `ROLLBACK`；
- 成功返回 200：

```json
{
  "results": [
    {"kind": "command", "columns": [], "rows": [], "affected_rows": null, "truncated": false},
    {"kind": "rows", "columns": [{"name": "n", "type_code": "INT", "type_name": "integer"}],
     "rows": [[1]], "affected_rows": null, "truncated": false}
  ],
  "tx_state": "none"
}
```

每个 `results[i]` 不带 `tx_state`，顶层只出现一次。脚本中的 `$n` 不会被绑定：
真正的占位符（字符串/标识符/注释之外）返回 `SQL_ERROR`（通常是 `08P01`）。

### 5.4 删除会话（登出）

`DELETE /api/v2/sessions/{session_id}`

- 成功 204 无响应体；会话不存在、已删除、用户失效或服务重启后返回 404 `SESSION_NOT_FOUND`。
- 若会话为 `active` 或 `aborted`，先成功回滚整个显式事务（保存点不能代替登出回滚），再释放执行权和
  删除会话；回滚失败属于 500 `INTERNAL_ERROR`，使全部会话失效，不能声称删除成功。
- 删除会话只回滚本会话，不影响其它会话；清理代码可忽略 404。

## 6. JSON 中的 SQL 标量

`params` 的元素和 `rows` 的单元格都是 SQL 标量。NULL 一律 JSON `null`；其它类型由 `type_code` 解释：

| `type_code` | SQL 类型（PostgreSQL 风格） | JSON 编码规则 |
| --- | --- | --- |
| `BOOL` | `BOOLEAN`/`BOOL` | JSON `true`/`false` |
| `INT` | `SMALLINT`/`INTEGER`/`BIGINT`/`INT2/INT4/INT8` | 参数可为 JSON 整数或十进制整数字符串；结果在 `±9007199254740991` 内返回 JSON number，否则返回十进制字符串；必须落在有符号 64 位和具体列类型范围内 |
| `DECIMAL` | `NUMERIC(p,s)`/`DECIMAL(p,s)`，也允许无精度 | 参数必须是十进制字符串（JSON number 不接受）；结果为十进制字符串，精确计算，不用二进制浮点，有限值 |
| `TEXT` | `TEXT`/`VARCHAR(n)`/`CHARACTER VARYING(n)` | JSON string；`VARCHAR(n)` 的长度由 SQL 层检查（字符数） |
| `DATE` | `DATE` | `YYYY-MM-DD` |
| `TIMESTAMP` | `TIMESTAMP WITH TIME ZONE`/`TIMESTAMPTZ` | RFC 3339 字符串（`Z` 或 `+08:00` 等时区偏移）；归一化到 UTC；输出如 `2026-12-22T03:42:27.123456Z` |
| `TIMESTAMP_NTZ` | `TIMESTAMP WITHOUT TIME ZONE`/`TIMESTAMP` | 无时区的 `YYYY-MM-DDTHH:MM:SS[.ffffff]`；不接受 `Z`/偏移；墙上时间原样保存和比较 |
| `BYTES` | `BYTEA` | 标准 Base64 字符串（带 `=` 填充）；输出也是标准 Base64 |

补充规则：

- `DATE` 只接受日期，不接受带时间的 datetime 值；`BOOL` 不能与 `INT` 混用；两种时间戳不能混用。
- `TIMESTAMP` 输入的非零偏移换算为 UTC 后保存；输出保留到微秒、可省略末尾零；换算越界报错。
- `TIMESTAMP_NTZ` 不做时区换算。`DECIMAL(p,s)` 精度 `1≤p≤38`、`0≤s≤p`；超范围失败，
  不得静默舍入成二进制浮点数。
- `params` 必须是数组；元素只能是 `null`、布尔、数字或字符串。对象/数组属于协议形状错误
  `INVALID_REQUEST`；类型不符、溢出、坏 Base64/日期等属于 SQL 绑定错误 `SQL_ERROR`
  （常见 `22P02`、`22003`、`22007`、`22008`、`42804`）。
- 占位符只有字符串字面量、双引号标识符、注释之外的 `$n` 才算；`'$1'`、`"c$1"`、注释里的 `$n`
  不是占位符。`n` 从 1 开始。
- 设源码实际引用的最大编号为 N：`params` 长度必须等于 N；可跳号（只用 `$2` 时 N=2，仍要给 2 个参数），
  重复引用共享同一个实参；没有占位符时 `params` 必须为空。`$0`、超出现有实参数量、个数不符等返回
  `SQL_ERROR`（`08P01`/`42P02` 等）。参数不能用于表名、列名、排序方向等标识符位置。
- SQL 上下文决定目标类型（如把字符串 `"42"` 绑定到 INT 列/`::INT`）；不能绑定的值必须报 SQL 错误，
  不能静默截断、舍入或换方言。

## 7. 认证、用户、角色与权限

### 7.1 用户与角色模型

- Catalog v2 保存用户（可登录账号）和角色（权限集合）；每个用户同时拥有同名的有效角色身份。
  用户/角色名遵循初始化时是否加双引号的标识符规则：未加引号折叠小写，双引号保留大小写；
  具体名称在 Catalog 内唯一。
- 内置超级用户角色为 `wkg_admin`（名称由初始化保留），具备全部对象/密钥权限和用户管理权限。
  初始管理员由服务端部署配置创建并加入 `wkg_admin`；不提供 HTTP 匿名注册或默认密码。
- `CREATE ROLE name` 创建不可登录角色；`CREATE USER name PASSWORD '...'` 创建可登录用户（自动拥有
  同名角色）；`ALTER USER name PASSWORD '...' | ENABLE | DISABLE`；DROP 用户/角色遵循依赖检查；
  删除/禁用用户后其已有会话按 5.1 失效。密码只保存不可逆加盐哈希（Argon2id/bcrypt/scrypt 之一，
  每个口令独立随机盐）；禁止明文、可逆加密或在任何响应/日志中回显。
- 角色成员关系支持 `GRANT role TO user_or_role` / `REVOKE role FROM ...`；
  权限按直接/递归角色成员关系和对象属主计算。循环授权不得导致无限递归。
- 支持 `SET [SESSION|LOCAL] ROLE role_name` / `SET ROLE NONE` / `RESET ROLE`：只能切换到登录用户
  已被授予的角色（或 NONE 回到登录身份），`current_user`/`CURRENT_USER` 反映当前有效角色，授权仍按
  当前 Catalog 与角色递归成员关系计算。切换到未授予角色返回 `42501`；会话创建响应中的 `current_user`
  是登录身份，后续 `SET ROLE` 仅改变本会话授权上下文。无权使用 `SET ROLE` 的会话不能借角色继承越权。

### 7.2 GRANT/REVOKE 与对象权限

支持的权限：

- schema 的 `USAGE`/`CREATE`（使用对象/在 schema 创建对象）；
- 表/视图的 `SELECT`/`INSERT`/`UPDATE`/`DELETE`；
- 表/视图的**列级权限** `SELECT(col,...)` / `UPDATE(col,...)`；与表级权限分开存储为 ColumnGrant，
  仅授予指定列，不能通过列级授权获得 INSERT/DELETE/表级全列权限；
- 序列的 `USAGE`（`nextval`/`currval`）和 `UPDATE`（`setval` 若支持）；
- 函数的 `EXECUTE`；
- 密钥的 `USAGE`（列级 `encrypt`/`decrypt` 的密钥访问）。

语法采用 PostgreSQL 风格：

```sql
GRANT privilege [, ...] ON [TABLE|VIEW|SEQUENCE|SCHEMA|FUNCTION|KEY] object TO grantee [, ...] [WITH GRANT OPTION];
REVOKE [GRANT OPTION FOR] privilege [, ...] ON ... FROM grantee [, ...] [CASCADE|RESTRICT];
GRANT role [, ...] TO user_or_role [, ...];
REVOKE role [, ...] FROM user_or_role [, ...];
GRANT SELECT (col_a, col_b), UPDATE (col_b) ON TABLE table_name TO grantee [, ...] [WITH GRANT OPTION];
REVOKE [GRANT OPTION FOR] SELECT (col_a) ON TABLE table_name FROM grantee [, ...];
```

- 对象创建者成为 OWNER；OWNER 和 `wkg_admin` 成员隐含拥有全部权限；默认不授予 PUBLIC 或匿名访问。
- 带 `WITH GRANT OPTION` 的授权可以被 grantee 继续授予同一权限；`REVOKE` 由 grantor/OWNER/管理员执行，
  级联规则按 PostgreSQL 风格的授权来源计算；无权授权返回 `42501`。
- 权限在每次解析/执行时按 Catalog 当前状态重新检查；会话创建响应中的 `roles` 只是快照。
- 权限不足是 SQL 错误：HTTP 400、`error.code="SQL_ERROR"`、`sqlstate="42501"`；在 `active`
  显式事务中失败后 `tx_state="aborted"`，自动提交模式下该语句整体回滚并保持 `none`。
- 列级权限检查点：SELECT 投影/WHERE/GROUP/ORDER 中引用无权限列必须返回 `42501`；
  UPDATE 的 SET/WHERE 引用无权限列也返回 `42501`；表级 SELECT/UPDATE 仍覆盖全部列。列权限通过
  `GRANT/REVOKE ... (column)` 动态生效，`health.capabilities.column_privileges` 必须如实报告。
- 对不存在对象的探测不得泄露对象内容；对象不存在与权限不足可按 PostgreSQL 惯例分别
  `42P01`/`42703`/`42501`，但错误文本不得包含受保护的数据。

## 8. SQL 能力与语法边界（v2.0）

以下为 v2.0 目标方言；客户端以 `health.capabilities` 的真实布尔值为准。未支持语法/类型/函数返回
`SQL_ERROR`，常见 SQLSTATE `0A000`（未支持功能）或 `42883`/`42704`（未定义对象）。

### 8.1 Schema 与名称解析

- 支持 `CREATE SCHEMA name [AUTHORIZATION owner]`、`DROP SCHEMA [IF EXISTS] name [CASCADE|RESTRICT]`。
- 默认存在 schema `public`；v1→v2 迁移的既有表/索引/视图归入 `public`。
- 对象名可用 `schema.name` 限定；未限定时按会话 `search_path`（默认 `public`）顺序查找。
  未加引号标识符折叠小写，双引号保留大小写并用 `""` 转义。
- `search_path` 可通过 `SET search_path TO schema [, ...]` / `SET search_path = ...` 会话级修改，
  `SHOW search_path` 读取；`SET`/`SHOW` 规则见 8.7。对象创建默认放在 `search_path` 第一个
  可建对象的 schema（默认 `public`）；无 CREATE 权限返回 `42501`。

### 8.2 DDL 与 ALTER TABLE

- 保留 v1 的 `CREATE TABLE`、`DROP TABLE`、`CREATE [UNIQUE] INDEX`、`DROP INDEX`、
  `CREATE VIEW`、`DROP VIEW`，并补齐 `IF [NOT] EXISTS`、`CASCADE`/`RESTRICT`、命名约束、
  schema 限定名和完整约束语法。
- 表定义列类型沿用第 6 节八种；另支持 `SMALLSERIAL`/`SERIAL`/`BIGSERIAL` 和
  `GENERATED {ALWAYS | BY DEFAULT} AS IDENTITY`（内部由拥有序列 + 默认值实现）。
  `SERIAL` 对应自增 INT，分配值不因事务/保存点回滚而回收（见 8.4）。
- `ALTER TABLE` 支持：
  - `ADD [COLUMN] [IF NOT EXISTS] col type [constraints]`；
  - `DROP [COLUMN] [IF EXISTS] col [CASCADE|RESTRICT]`；
  - `RENAME [COLUMN] old TO new`、`RENAME TO new_table_name`；
  - `ALTER [COLUMN] col [SET DATA] TYPE new_type`（使用赋值转换；不能隐式转换则 `42804`）；
  - `ALTER [COLUMN] col SET/DROP DEFAULT expr`、`SET/DROP NOT NULL`；
  - `ADD [CONSTRAINT name] ...`、`DROP CONSTRAINT [IF EXISTS] name [CASCADE|RESTRICT]`；
  - `ALTER TABLE ... OWNER TO role`（需 OWNER/管理员权限）。
- Python 侧 `AlterTableRebuilder` 在同一个 Engine 事务内完成建新表/索引、扫描转换、回填、
  约束校验、切换目录和删除旧对象；失败整体回滚，不留半张新表/半套索引。
- 默认 `DROP`/`ALTER` 遇到依赖对象（视图、外键、索引、触发器、函数等）为 `RESTRICT` 并报
  `SQLSTATE 2BP01`；`CASCADE` 只扩展声明的依赖对象，必须有明确的对象级规则，不能误删无关表数据。
- `CREATE INDEX` 支持多列、唯一、`IF NOT EXISTS`、schema 限定和并行无关的普通 btree；
  索引表达式、部分索引、倒序/自定义 collation 仍不支持（`0A000`）。

### 8.3 约束与外键动作

- `NOT NULL`、`CHECK`、`PRIMARY KEY`、`UNIQUE`、`FOREIGN KEY` 的创建、命名、校验和 SQLSTATE 沿用
  v1（`23502`、`23505`、`23503`、`23514` 等）；主键/唯一约束使用 C++ 唯一 B+ 树索引落地。
- 外键支持 `MATCH SIMPLE` 和 `ON DELETE`/`ON UPDATE` 的
  `NO ACTION`（默认，语句结束时检查）、`RESTRICT`、`CASCADE`、`SET NULL`、`SET DEFAULT`。
  级联动作在同一语句/事务内执行，遵守子表约束和递归护栏；自引用/循环外键不得无限递归。
- 约束默认不可延迟（`DEFERRABLE` 不在 v2.0 范围，`0A000`）。失败必须让当前 SQL 整体失败：
  自动提交则回滚该语句；显式事务进入 `aborted`。

### 8.4 序列与自增值

- 支持 `CREATE SEQUENCE name [INCREMENT BY n] [MINVALUE n|NO MINVALUE]
  [MAXVALUE n|NO MAXVALUE] [START WITH n] [CYCLE|NO CYCLE]`、
  `DROP SEQUENCE [IF EXISTS] name [, ...] [CASCADE|RESTRICT]`。
- `nextval('sequence_name'::text) RETURNS INT` 和 `currval('sequence_name'::text) RETURNS INT`
  （名字按 `search_path` 解析，也可 schema 限定）：
  - `nextval` 在全局执行权下原子递增并返回新值；事务或保存点回滚**不回退**已分配的值，
    调用方必须容忍序列间隙；
  - `currval` 返回当前会话最近一次 `nextval` 的值；本会话尚未调用过该序列时返回
    `SQL_ERROR`（`55000`）；
  - 无序列 `USAGE` 权限返回 `42501`；达到边界且 `NO CYCLE` 返回 `SQL_ERROR`，
    SQLSTATE `2200H`（sequence_generator_limit_exceeded）。
- `SERIAL`/`IDENTITY` 列在省略值或指定 `DEFAULT` 时调用拥有序列的 `nextval`；
  `GENERATED ALWAYS` 显式插入非 `DEFAULT` 值返回 `SQL_ERROR`（`428C9`）。
- 序列值 64 位有符号 INT；序列定义属于 Catalog 元数据并随 DDL 同样通过字典行持久化。

### 8.5 查询、表达式与函数

- 在 v1 基础上支持 `INSERT ... SELECT`；
  支持 `INNER/LEFT/RIGHT/FULL [OUTER] JOIN`、`CROSS JOIN`、`JOIN ... USING` 和 `ON` 条件，
  NULL 语义按 PostgreSQL；`NATURAL JOIN` 不在 v2.0 范围（`0A000`）。
- 集合运算 `UNION`、`INTERSECT`、`EXCEPT` 及对应的 `ALL` 形式；不带 `ALL` 默认去重，
  `ALL` 保留重复，NULL 按相等参与去重，语义按 PostgreSQL。
- 子查询支持标量、`IN (SELECT ...)`、`EXISTS`、派生表和相关引用；结果类型/空值规则沿用 v1。
- 支持**非递归** `WITH [RECURSIVE 省略] name [(columns)] AS (SELECT ...) [, ...] SELECT ...`；
  CTE 是查询内临时命名结果，可被主查询多次引用，不写入 Catalog；CTE 内 DML、递归
  `WITH RECURSIVE`、物化提示不在 v2.0 范围（`0A000`）。CTE 内的权限检查与展开后的查询相同。
- 表达式支持 `CASE`（简单/搜索式）、`COALESCE`、`NULLIF`、`CAST`/`::`（第 6 节类型）、
  `IS [NOT] NULL/TRUE/FALSE/UNKNOWN`、`[NOT] IN/BETWEEN/LIKE`、`AND/OR/NOT`、
  算术/比较/字符串连接 `||`；NULL 三值逻辑和整数/精确 DECIMAL 规则沿用 v1。
- 聚合函数 `COUNT/SUM/AVG/MIN/MAX`（含 `DISTINCT`）、`GROUP BY/HAVING/ORDER BY` 的
  `ASC/DESC`、`NULLS FIRST/LAST`（默认 `ASC` 时 `NULLS LAST`、`DESC` 时 `NULLS FIRST`）、
  `DISTINCT`、`LIMIT/OFFSET` 沿用 v1；联接后聚合/分组按 PostgreSQL 语义。
- 基础函数库至少包含：
  - 字符串：`length`/`char_length`、`lower`、`upper`、`trim/ltrim/rtrim`、`substring`、
    `replace`、`concat`、`position`；
  - 数学：`abs`、`ceil/ceiling`、`floor`、`round`、`trunc`、`mod`、`power`；
  - 日期时间：`CURRENT_DATE`、`CURRENT_TIMESTAMP`、`LOCALTIMESTAMP`、`EXTRACT`、`date_trunc`；
  - 会话身份：`CURRENT_USER`（返回当前有效角色/登录身份，受 `SET ROLE` 影响）、
    `SESSION_USER`（登录身份，可选实现）；未实现时能力不得谎报。
  - 类型转换/空值：`CAST`、`COALESCE`、`NULLIF`。
  函数参数/返回类型按重载解析，未支持函数返回 `42883`，不对字符串/数值做隐式危险转换。
- 不支持（除非 capability 明确声明）的窗口函数、递归 CTE、`MERGE`、`COPY`、`DO`、PL/pgSQL
  之外的存储过程、自定义类型、数组/JSON 类型等返回 `0A000` 或语法错误，不静默解释为别的方言。

### 8.6 视图、函数与触发器

- 视图 `CREATE VIEW name AS SELECT ...`、`DROP VIEW [IF EXISTS] name [CASCADE|RESTRICT]`；
  视图只读，查询时由 Python 按 Catalog 定义展开；支持视图定义中引用 `CURRENT_USER` 等会话函数
  作为会话过滤，权限仍由当前用户/视图所有者与调用者规则决定；依赖视图/基表删除受
  `RESTRICT/CASCADE` 管理。
- 函数：

  ```sql
  CREATE FUNCTION name([arg type [DEFAULT expr], ...])
    RETURNS type
    LANGUAGE {sql | plpgsql}
    [IMMUTABLE | STABLE | VOLATILE]
    [SECURITY INVOKER | DEFINER]
    AS 'body';
  DROP FUNCTION [IF EXISTS] name([arg types]) [CASCADE|RESTRICT];
  ```

  支持按参数类型重载、默认参数、易变性声明、`SECURITY INVOKER`（默认）/`DEFINER`
  （执行时临时切换到函数 OWNER 权限，结束/异常后恢复）。`LANGUAGE sql` 的 body 是受限的
  单条返回表达式/查询；`LANGUAGE plpgsql` 使用受限过程子集：
  `DECLARE` 变量（含类型/默认值）、`BEGIN ... END`、赋值 `:=`/`=`、`IF ... THEN ... ELSIF ... ELSE ... END IF`、
  `RETURN [expr]`、`RAISE [EXCEPTION 'message' [USING ERRCODE = 'xxxxx']]` 和 SQL 语句。
  不实现游标、异常块 `EXCEPTION`、动态 SQL、集合返回、匿名块、完整 PL/pgSQL。
- 触发器：

  ```sql
  CREATE TRIGGER name {BEFORE | AFTER} {INSERT | UPDATE | DELETE} [OR ...]
    ON table [FOR EACH {ROW | STATEMENT}]
    EXECUTE FUNCTION function_name();
  DROP TRIGGER [IF EXISTS] name ON table [CASCADE|RESTRICT];
  ```

  - 触发器函数必须 `RETURNS trigger`；行级 `BEFORE` 可返回修改后的 `NEW`、`NULL`（跳过该行）或原行；
    `AFTER` 行级返回忽略；删除行用 `OLD`，插入行无 `OLD`，更新行两者都有；语句级无单行 `NEW/OLD`。
  - 触发器按事件匹配、表、时序和名称稳定顺序执行；同一表同事件可有多个触发器。触发器中的 SQL
    复用同一执行器/权限/约束/索引路径，失败使外层语句失败（显式事务变 `aborted`）。
  - 触发器/函数内禁止 `COMMIT`/`ROLLBACK`/`SAVEPOINT`/`RELEASE`（`2D000`），禁止访问临时表等
    非事务资源；递归调用深度有上限（默认 16，可配置），超限返回 `SQL_ERROR`（`54001`），
    不能无限递归或栈溢出。
  - 函数/触发器定义、启用状态和依赖存放在 Catalog；DDL 与其它 DDL 采用相同 Engine 事务边界。

### 8.7 系统目录与会话参数

- `information_schema` 为只读派生视图，不重复存储元数据；至少提供：
  `schemata`、`tables`、`columns`、`views`、`table_constraints`、`key_column_usage`、
  `referential_constraints`、`sequences`、`routines`、`triggers`。列名采用 PostgreSQL
  `information_schema` 风格的最小稳定集合；系统视图不允许 DML/DDL（`42501`/`0A000`）。
  不实现完整 `pg_catalog`。
- 会话参数支持 `SHOW name`、`SET [SESSION|LOCAL] name TO/= value`、`RESET name`：
  - `search_path`：schema 名列表，默认 `public`；详见 8.1；
  - `timezone`：IANA 时区名或固定偏移，默认服务本地时区；影响 `CURRENT_DATE`、
    `CURRENT_TIMESTAMP`/本地时间函数的会话时区语义和 `TIMESTAMP` 显示；不改变已存储的时间戳绝对时刻；
  - `statement_timeout`：非负整数毫秒，`0` 表示不限制，默认 `0`；
  `SET LOCAL` 只在当前显式事务内生效；在 `none` 状态调用 `SET LOCAL` 为无害空操作
  （不改变会话值，返回命令成功）。显式事务提交/回滚后 `SET LOCAL` 的值恢复。
- `statement_timeout` 由 Python 在执行器可检查的边界/行循环中强制，超时返回 `SQL_ERROR`，
  `sqlstate="57014"`，自动提交回滚当前语句，显式事务变 `aborted`；**不声称能打断正在执行的 C++
  原生单次调用**（如已进入 `sort_indices` 或长 `commit`），因此超时是协作式、尽力而为的软限制。
- `information_schema` 查询和 `SHOW` 结果按普通 rows 结果返回；参数值非法返回 `22023`/`42804`。

### 8.8 列级加密函数

- 当 `capabilities.column_encryption=true` 时支持：

  ```sql
  encrypt(key_name TEXT, plaintext TEXT) RETURNS BYTEA
  decrypt(key_name TEXT, ciphertext BYTEA) RETURNS TEXT
  ```

  参数/返回值可为 NULL：任一参数 NULL 时返回 NULL；`key_name` 按精确字符串匹配 KeyProvider 中的密钥名，
  不通过 `search_path`。密钥由部署的 KeyProvider/KMS/受保护密钥文件提供，不进 Catalog 明文/日志/错误。
- `encrypt` 使用带认证的已配置列级加密算法，每次调用生成独立随机 nonce/IV，输出自描述密文
  （含算法版本、nonce、标签等必要信息），不得使用无认证或确定性 ECB 模式。
  `decrypt` 验证认证标签，错误密钥、损坏/篡改密文返回 `SQL_ERROR`（`22000`），不输出错误明文。
- 调用者必须对对应 `KEY` 拥有 `USAGE` 权限，否则 `42501`；密钥不存在返回 `42704`；
  参数类型/解码不符返回 `42804`/`22P02`。错误消息不得包含密钥或明文。
- `decrypt` 只在 SQL 结果中返回明文；日志/审计/查询错误不得记录参数明文或密钥。
- 密文列的索引、UNIQUE、范围、ORDER BY 按密文字节语义工作，**不是明文语义**：
  `a = b` 不表示明文相等；应用如需可搜索等值应额外保存经评估的确定性摘要列（例如哈希）
  并自担安全权衡。不得向 C++ 发送列密钥或要求 C++ 解释密文。

## 9. 事务、保存点、并发与错误

### 9.1 会话事务状态

每个会话始终处于 `none`、`active`、`aborted` 之一，并在每个成功 `/execute` 响应和 `/script`
最外层响应中返回；错误对象带当前/错误后的 `tx_state`：

- `none`：无显式事务；单条 SQL 自动提交。成功/失败后仍为 `none`（失败回滚该语句）。
- `none --START TRANSACTION/BEGIN--> active`；成功后该会话持有数据库执行权直到提交/回滚/删除。
- `active --COMMIT--> none`（成功持久化）；`active --ROLLBACK--> none`（放弃整个事务）。
- `active` 中再次 `START TRANSACTION`/`BEGIN` 是无害空操作，不嵌套、不丢失事务。
- `active` 中任意 SQL 失败（语法、绑定、约束、权限、执行等）后变为 `aborted`。
- `aborted` 中除 `ROLLBACK`、`ROLLBACK TO [SAVEPOINT]`、删除会话外，其它 SQL 返回
  `SQL_ERROR`/`25P02`；`COMMIT` 不提交。
- `aborted --ROLLBACK--> none`。`aborted --ROLLBACK TO savepoint--> active`（见 9.2）。
- `none` 下 `COMMIT`/`ROLLBACK` 是无害空操作。
- `v1.4` 的 DDL/DML 同事务边界、`DELETE` 回滚、网络失败不自动重试、`INTERNAL_ERROR` 使全部会话
  失效并让 `/health` 返回 503 等规则全部继续适用。

### 9.2 保存点

SQL：`SAVEPOINT name;`、`ROLLBACK TO [SAVEPOINT] name;`、`RELEASE [SAVEPOINT] name;`

- 仅在显式事务中有意义：`none` 状态返回 `SQL_ERROR`，`25P01`；`aborted` 中只有
  `ROLLBACK TO`（存在有效保存点）可执行，其它保存点命令返回 `25P02`。
- `SAVEPOINT name` 压入保存点；重复名称遮蔽旧同名保存点，回滚/释放先匹配最新；名字按 SQL
  标识符规则折叠/保留大小写。`aborted` 下不能新建保存点。
- `ROLLBACK TO name` 恢复该保存点之后的行和索引前镜像，**保留该保存点本身**，释放其后建立的保存点；
  成功后状态为 `active`。在 `active`/`aborted` 都可用；名称不存在或已释放返回 `SQL_ERROR`，
  `sqlstate="3B001"`。
- `RELEASE name` 释放该保存点及其后建立的保存点，保持 `active`；不存在的名字 `3B001`；
  `aborted` 中返回 `25P02`。
- v2.0 保存点只回滚 DML 的行/索引变化（含触发器/外键动作造成的行变化）；存在任何活动保存点时，
  DDL、GRANT/REVOKE、函数/触发器定义等 Catalog 变更返回 `SQL_ERROR`/`0A000`，并使当前显式事务
  `aborted`。DDL 的原子性只在整事务提交/回滚边界保证。
- 序列的 `nextval`/自增分配不因保存点或整事务回滚而回收（见 8.4）。
- `/script` 中的保存点与 `/execute` 相同；失败时按非空语句 `statement_index` 定位并停止。

### 9.3 隔离级别与只读事务

- v2 仍是全局串行执行，不提供 MVCC/并发快照或并发写事务；接受
  `SET TRANSACTION ISOLATION LEVEL READ COMMITTED|REPEATABLE READ|SERIALIZABLE` 及
  `START TRANSACTION READ ONLY`/`SET TRANSACTION READ ONLY`/`READ WRITE` 声明；声明都按全局
  串行化语义处理，不冒充并发隔离。
- 新 `LockManager` 提供表锁/行锁逻辑语义与 `SELECT ... FOR UPDATE`：显式事务中查询到的行被本会话
  持有行锁，表锁在相应语句/事务期间生效，至 COMMIT/ROLLBACK/删除会话释放；在全局
  `ExecutionGate` 单 owner 下锁请求不会与其它会话真实竞争，不能因此声称支持并发读写或 MVCC。
  `SELECT ... FOR UPDATE` 为只读事务时返回 `25006` 并使事务进入 `aborted`。
- `READ ONLY` 事务中写表、序列、DDL、GRANT/REVOKE、触发器等写操作返回 `SQL_ERROR`，
  `sqlstate="25006"`，并使事务进入 `aborted`；`SELECT`、事务命令、保存点回滚仍允许。
  在 `none` 状态写语句照常自动提交；会话级/事务级只读设置按 PostgreSQL 语义生效。

### 9.4 并发限制

沿用 v1.4：

- 同会话同一时刻只允许一个在途 `/execute` 或 `/script`；否则 409 `SESSION_BUSY`，不改变状态；
  同会话正在执行时 `DELETE` 也按 `SESSION_BUSY` 处理。
- 全局 `ExecutionGate` 同一时刻 owner 只能是一个会话；显式事务持有到 COMMIT/ROLLBACK/删除，
  `aborted` 会话只靠成功 ROLLBACK 或删除释放；其它会话 `/execute` `/script` 返回 409 `DB_BUSY`
  且必须带 `Retry-After: 1`。`GET /health` 和 `POST /sessions` 不受 DB_BUSY 影响；
  删除其它无主会话不因 DB_BUSY 被拒绝。
- 实际 C++ 调用由 Python EngineGateway 的短引擎级锁串行化；**禁止跨 HTTP 请求长期持线程锁**。
- `DB_BUSY`/`SESSION_BUSY` 是协议层并发错误，不是 SQL 错误，不使事务 `aborted`。

### 9.5 断电、WAL 与提交可见性（强制）

> 实现说明：当前 C++ API v2 Engine 采用**全量快照原子提交**——事务提交写临时快照并完成
> `fsync`/`FlushFileBuffers`，再以原子替换发布并同步目录；这是契约允许的等价持久化方案，
> 未实现独立增量 WAL 日志。已提交/未提交/崩溃恢复语义与下文相同。

- `COMMIT` 返回 200 且 `tx_state="none"` 之前，C++ Engine 必须将本次事务的 WAL 记录（含提交记录）
  持久化：写入并完成 `fsync`/Windows `FlushFileBuffers`；fsync 失败必须返回错误，不能报告提交成功。
  Engine 可自行选择 WAL/redo/undo/影子页实现，但必须保证已提交事务在进程强杀或断电后重开可恢复。
- 未提交事务（`active`、`aborted`、网络断开未 COMMIT、进程崩溃）在重开后不得生效；成功提交后
  数据、索引、Catalog 元数据/DDL 必须一起保留。恢复必须幂等，不重复应用已提交修改。
- `Engine.commit()` 返回 500 `INTERNAL_ERROR` 时结果未知；客户端**不得自动重试 COMMIT/ROLLBACK**，
  必须用新会话查询数据核对。HTTP/IPC 响应丢失或网络超时同样不能推断提交成功或失败。
- 启动恢复成功（`clean` 或 `recovered`）前 `/health` 不返回 200；`recovered` 必须已完成
  REDO/UNDO、索引/目录一致性验证。`recovery_failed`、WAL 损坏或页校验失败时全部会话失效、
  服务停止写服务并保持 503；不允许以 Python 定时复制/快照冒充 WAL 或断电保护。
- Engine 的 `IO_ERROR`/`INTERNAL_ERROR`/`CLOSED` 或任何使 Engine 终态关闭的失败，处理同 v1：
  全部会话失效、`/health` 503；只有重新启动并成功恢复后才能接受新会话。
- 关机/checkpoint 过程中断电必须仍可在下次启动恢复；checkpoint/截断日志不能早于其 WAL 持久化。

### 9.6 错误结构、状态码与 SQLSTATE

所有 HTTP 非 2xx 响应体统一：

```json
{
  "error": {
    "code": "SQL_ERROR",
    "sqlstate": "42501",
    "message": "permission denied for table orders",
    "tx_state": "aborted"
  }
}
```

`error.statement_index` 只出现在 `/script` 的 SQL 错误（以及脚本词法错误）中；`INTERNAL_ERROR`
的 `tx_state` 为 `null`，消息不得含堆栈/内部路径/密钥/密码/明文。

HTTP 与 `error.code`：

| HTTP | `error.code` | 触发条件 |
| --- | --- | --- |
| 400 | `INVALID_REQUEST` | JSON/字段/类型/未知顶层字段、`max_rows` 越界、`params` 非标量、空/多语句等请求形状问题，不改变 `tx_state` |
| 400 | `SQL_ERROR` | 语法/绑定/权限/约束/执行/保存点/只读/超时等 SQL 错误，具体看 `sqlstate` |
| 401 | `AUTH_FAILED` | 登录用户名/密码/用户状态失败；只在创建会话时出现 |
| 404 | `ROUTE_NOT_FOUND` | 路径不符合五个路由模板 |
| 404 | `SESSION_NOT_FOUND` | 会话不存在、已删除、用户失效、重启/终态失效后 |
| 405 | `METHOD_NOT_ALLOWED` | 已知路径不支持该 HTTP 方法；响应头必须带 `Allow` |
| 409 | `SESSION_BUSY` | 同会话已有在途执行请求（含 DELETE 遇到在途） |
| 409 | `DB_BUSY` | 全局执行权属于另一会话；响应头必须带 `Retry-After: 1` |
| 413 | `REQUEST_TOO_LARGE` | 请求体超过配置上限 |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | 带请求体但未使用 `application/json`/非法 charset |
| 500 | `INTERNAL_ERROR` | 服务端/持久化内部故障；`tx_state=null`，全部会话失效，`/health` 503，不得重试 COMMIT/ROLLBACK |
| 503 | `SERVICE_UNAVAILABLE` | 未就绪、停服、终端关闭、字典/迁移/密钥初始化失败 |

常用 SQLSTATE（v2.0 完整实现集合，按上下文使用）：

`23502` NOT NULL、`23503` 外键、`23505` 唯一、`23514` CHECK、`42601` 语法、`42703` 未定义列、
`42P01` 未定义表、`42704` 未定义对象/类型/密钥、`42710` 重复对象、`42P07` 重复表/索引、
`42883` 未定义函数/操作符、`42804` 类型不符、`22P02` 非法输入、`22003` 溢出、`22007/22008`
日期时间格式/越界、`22012` 除零、`22023` 非法参数值、`22000` 数据异常（加密认证失败等）、
`08P01` 参数个数不符、`42P02` 未定义参数、`0A000` 未支持功能、`42501` 权限不足、
`25P01` 无活动事务、`25P02` 事务已失败、`25006` 只读事务禁止写、`2BP01` 依赖对象阻止 DROP、
`42830` 外键定义无效、`3B001` 无效保存点、`428C9` GENERATED ALWAYS 显式值、`55000` 前置状态不符、
`57014` 语句超时/取消、`54001` 递归/程序上限、`2D000` 非法事务终止（函数/触发器内事务控制）、
`2200H` 序列生成器达到边界。

协议层错误（`SESSION_BUSY`、`DB_BUSY`、`INVALID_REQUEST`、`REQUEST_TOO_LARGE`、`AUTH_FAILED` 等）
不使显式事务 `aborted`；SQL 错误在 `active` 中失败才按状态机转换。

## 10. 安全、TLS、审计与脱敏

- 密码以 Argon2id/bcrypt/scrypt 之一的带盐不可逆哈希保存；每个口令独立随机盐，参数/算法随哈希
  记录以支持后续升级；日志、审计、错误、SQL 回显不得包含明文密码或可逆副本。
- 审计至少记录：登录成功/失败（用户名、时间、来源地址/`client_name`、结果）、用户
  创建/禁用/删除、角色/GRANT/REVOKE 变更、密钥访问/列加解密调用、敏感 DDL、内部故障；
  审计格式可为服务端日志/事件文件，但不得落入密码、密钥、明文 SQL 参数或密文原文。
- 日志/错误进行脱敏（redaction）：不输出密码、密钥、连接串中的秘密、明文列数据、内部堆栈路径。
  SQL 文本可记录为审计摘要但不得把绑定参数中的敏感值直接落日志。
- TLS 可选：配置证书/私钥/最低 TLS 版本；支持通过反向代理终止时服务只监听回环/受信内网。
  协议不提供自动重定向或 CORS 自动放行；v2.0 不实现用户注册/密码找回/令牌/OAuth/OIDC。
- 存储透明加密按 `Python-Cpp_InterfaceDesign-v2.md` 的 Engine 能力协商；Engine 不支持或未以密钥打开时
  `storage_encryption` 必须如实 false。若部署要求透明存储加密而引擎不支持，启动失败/健康 503，
  不得悄悄明文运行；Python 层不得声称 OS/卷加密或列级加密等于透明存储加密。

## 11. 启动、关闭、迁移与就绪

1. 解析配置（host/port/data_dir/limits/TLS/KeyProvider/是否要求存储加密/是否启用 legacy v1）。
2. `Engine.open(data_dir)`（必要时传入存储加密密钥）自动执行 WAL 恢复。Engine 必须声明/提供
   `crash_recovery`；返回 `clean` 或 `recovered` 后才继续。无崩溃恢复能力、`recovery_failed`、
   恢复中 WAL/页损坏或 I/O 失败：不得启动正常业务服务，不加载可写 Catalog，记录诊断，保持不可用
   （管理健康端点只能 503）；原目录保留供取证/恢复，不自动重写破坏现场。
3. 加载并校验数据字典；CatalogVersion=1→2 在单 Engine 事务中迁移，失败回滚并保持未就绪。
4. 初始化认证用户/角色（首次管理员由运维配置）、Session/Gate/Transaction/Lock/RecoveryCoordinator。
5. 启动 HTTP（可选 TLS），就绪后 `/api/v2/health` 返回 200，带 `recovery_status` 和完整 capabilities。

停止时：停止接收新请求 → 等待/拒绝新会话 → 回滚并关闭全部会话、释放执行权 → 关闭表/索引句柄 →
可选 checkpoint（不得早于 WAL 持久化）→ `Engine.close()`（保证已提交持久化、未提交回滚）→ 释放端口。
服务重启后内存会话全部消失，旧 `session_id` 返回 404；已提交数据/DDL 保留，未提交事务不生效
（无论干净关闭还是强制断电）。用户禁用/删除、全部会话失效和终态关闭使 `/health` 503 / 旧会话 404
的规则同 v1.4。

## 12. v2.0 验收检查清单

- **V2-01 健康与能力**：`/api/v2/health` 返回 `protocol_version=2`、完整 `limits`、
  13 个 capability 键（含 `column_privileges`、`crash_recovery`）且值随运行实例真实变化；
  `recovery_status` 为 `clean`/`recovered`；明文/不支持时 `storage_encryption=false`；
  缺少 `crash_recovery` 时不得返回 200。
- **V2-02 认证**：正确密码 201；错误密码、不存在用户、禁用用户均为 401 `AUTH_FAILED`/`28P01`
  且不创建会话/不泄露用户存在；缺字段/未知字段 400；密码不进入响应/日志。
- **V2-03 会话**：响应含 `current_user`、`roles`、`tx_state`；`DELETE` 204/404；
  禁用/删除用户后的旧会话 404；服务重启旧会话 404。
- **V2-04 请求兼容**：v1.4 的 execute/script 请求形状、JSON 八种类型、`params` 规则、
  `max_rows`/`truncated`、重复列名、NULL、`affected_rows` 全部由 v2 保持；
  协议/绑定错误分层一致。
- **V2-05 权限**：无 SELECT/INSERT/UPDATE/DELETE/USAGE/EXECUTE/KEY 权限返回 400 `SQL_ERROR`/`42501`；
  active 中失败 → `aborted`，自动提交失败 → `none`；OWNER/`wkg_admin` 可通过；GRANT/REVOKE 动态生效。
- **V2-05b 列级权限 / SET ROLE**：列级 SELECT/UPDATE 授权只允许目标列，未授权列引用返回 `42501`；
  `SET ROLE`/`RESET ROLE` 只能切换已授予角色，`CURRENT_USER` 与权限随之改变。
- **V2-06 用户/角色 DDL**：CREATE USER/ROLE、ALTER USER 改密/禁用、DROP 级联/限制、
  role membership 和 GRANT OPTION 生效，无权限授权被拒绝。
- **V2-07 DDL/ALTER**：`ALTER TABLE` 增删列、改型、默认/NOT NULL/约束、重命名、
  OWNER；DependencyManager 的 RESTRICT/CASCADE；重建失败原子回滚；旧索引/句柄一致。
- **V2-08 序列**：CREATE/DROP SEQUENCE、nextval/currval、SERIAL/IDENTITY；
  nextval 在回滚/保存点回滚后不回退；currval 会话隔离/前置错误；越界和权限错误。
- **V2-09 保存点**：嵌套/重名/ROLLBACK TO/RELEASE；aborted 中 ROLLBACK TO 恢复 active；
  不存在保存点 `3B001`；保存点内 DDL `0A000`；序列不回退；脚本 statement_index。
- **V2-10 只读与隔离**：READ ONLY 事务写入 25006 → aborted；隔离级别声明不冒充 MVCC；
  COMMIT/ROLLBACK 状态转换及 DB_BUSY 仍正确。
- **V2-11 查询**：RIGHT/FULL/CROSS JOIN、UNION/INTERSECT/EXCEPT、CASE/COALESCE/NULLIF/CAST、
  INSERT SELECT、非递归 WITH/CTE、CURRENT_USER、基础函数、聚合/HAVING/ORDER BY/子查询语义；
  未支持语法 0A000。
- **V2-12 视图/函数/触发器**：只读视图与依赖；函数重载/默认参数/SECURITY DEFINER；
  BEFORE/AFTER、行级/语句级、NEW/OLD、触发器内禁止事务控制 2D000、递归上限 54001、
  失败使语句失败/显式事务 aborted。
- **V2-13 系统目录与参数**：information_schema 只读视图、SHOW/SET/RESET search_path/
  timezone/statement_timeout；statement_timeout 57014 及事务状态；系统视图不可写。
- **V2-14 列级加密**：有 KeyProvider 时 encrypt/decrypt 往返、NULL、随机 nonce 不同密文、
  篡改/错密钥 22000、无 USAGE 42501、未知密钥 42704；密文列查询索引按字节语义，
  明文不泄露；无 KeyProvider 时 capability=false / 0A000。
- **V2-15 存储加密（可选）**：Engine 支持时正确密钥 true、无/错密钥错误；支持但未用密钥时 false、
  不支持时 false；密钥不泄日志；配置要求但引擎不支持时启动失败/health 503；
  存储加密 false 不得影响已具备 `crash_recovery` 的 v2.0 正常运行。
- **V2-16 并发与故障**：SESSION_BUSY、DB_BUSY + Retry-After、`/health` 不受 DB_BUSY、
  客户端断连不影响会话、INTERNAL_ERROR 后全部会话 404 + health 503、旧 v1 路由默认 404
  但显式 legacy 开启后行为等于 v1.4。
- **V2-17 断电保护（强制）**：在已提交 COMMIT 返回成功后、未提交事务执行中、WAL 写入/fsync/
  checkpoint/关闭各阶段强杀进程或模拟掉电，重开必须得到全部已提交数据、无未提交数据、索引与
  Catalog 一致；WAL 尾部截断/校验失败/recovery_failed 拒绝就绪且 `/health` 503；
  fsync 失败时 COMMIT 不得报告成功；网络断开不能推断提交结果。
- **V2-18 备份恢复编排**：冷备（取得执行权→关闭/回滚会话→Engine.close→复制→重开）与恢复
  （停服→替换目录→Engine.open/恢复→Catalog 校验→就绪）测试；恢复后数据、索引、权限/目录一致；
  备份失败不得留下可写的半状态；热备仅在 Engine 声明能力时允许。

## 13. v2.0 明确不包含

- 不是 PostgreSQL wire protocol，不支持 `psql`/libpq 直连或完整 `pg_catalog`；
- 无匿名注册、OAuth/OIDC、JWT/API 令牌、GRANT 以外的细粒度角色安全策略；
- 无 MVCC/并发写事务/死锁检测/真正并发快照隔离；`LockManager` 提供逻辑表/行锁和
  `SELECT ... FOR UPDATE` 语义，实际由全局串行/ExecutionGate 兜底，不是并发 B+ 树；
- **断电保护是 v2.0 强制项**：必须有 C++ Engine 的 WAL/fsync/REDO-UNDO/checkpoint/恢复状态与验证；
  不支持「无 WAL 的 v2 正常就绪」；不提供时间点恢复（PITR）、任意时刻日志归档或跨库分布式恢复；
- 无完整 PL/pgSQL、窗口函数、递归 CTE、外部数据类型、扩展、触发器之外的存储过程机制；
- 无备份/恢复 HTTP 路由；Python 负责冷备/恢复编排和断电后一致性校验，热备/物理备份按 Engine 能力协商；
  备份能力默认应启用（`backup=true`），不定义线上 HTTP 备份端点；
- 无页级存储透明加密的强制要求：它是可选 Engine 能力，缺失时如实报 false；
- 无具体应用表、业务规则或业务接口；调用方通过 SQL 建立自己的 schema/对象并自行授权。

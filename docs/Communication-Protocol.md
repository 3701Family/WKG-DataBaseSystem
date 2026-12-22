# WKG 数据库 HTTP-JSON 通讯接口 v1

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v1.0 |
| 编写日期 | 2026-12-22 |
| 面向读者 | 数据库客户端开发者；实现 Python 数据库服务的开发人员 |
| 传输方式 | HTTP/1.1 + UTF-8 JSON |
| 默认监听端口 | `8000`（实际 host、port 由服务部署配置决定） |
| 接口根路径 | `/api/v1` |
| SQL 方言 | PostgreSQL 风格的受支持子集，详见 [Python-Cpp_InterfaceDesign.md](Python-Cpp_InterfaceDesign.md) 第 2 节 |
| 不属于本协议 | 任何具体应用的业务接口、用户界面和业务规则 |

本协议是 **数据库服务** 对客户端提供的网络接口。调用方发 SQL，服务返回行或命令结果；协议不包含任何具体应用的业务接口。数据库服务不限定调用方的实现语言或应用形态，任何能发送 HTTP 请求的客户端都可以使用。

## 1. 基本约定

- 一个客户端先创建一个**会话**（session），再用该会话执行一条条 SQL，最后删除会话。
- 会话在服务端是内存状态，主要保存当前事务状态。`session_id` **不是登录凭证**；v1 不含用户名/口令认证、权限校验或 TLS。服务应只部署在可信网络或由部署方放在受保护的网关之后。
- 客户端必须把 `session_id` 当作不透明字符串原样带回；不要解析它、不能在不同用户之间复用会话。持有会话 ID 的人可以借此会话执行 SQL，必须妥善保管。
- 每个 HTTP 请求只处理一条 SQL 语句；多条语句分多次请求。SQL 的事务命令 `BEGIN`、`COMMIT`、`ROLLBACK` 也通过执行接口发送，不另设事务端点。
- 服务根据配置监听端口。本地环境可以用 `http://127.0.0.1:8000/api/v1`，部署后使用服务端提供的 `http://<host>:8000/api/v1`。客户端应把地址作为配置项。
- 所有 JSON 文本编码为 UTF-8。带请求体的方法必须发 `Content-Type: application/json`。成功返回 JSON 时使用 `Content-Type: application/json; charset=utf-8`；删除会话成功无响应体。
- 请求体默认上限为 1,048,576 字节；`max_rows` 最大默认 10,000，缺省 1,000。实际值以 `GET /health` 返回的 `limits` 为准。
- 请求 JSON 中不接受未定义的顶层字段；响应可能增加新字段，客户端应忽略不认识的字段。
- v1 不提供服务端语句取消、进度查询、异步任务或会话到期计时器。HTTP 客户端自己的超时只表示它停止等待，不代表 SQL 没执行（见第 7 节）。

## 2. 接口一览

下表中的路径都相对于 `/api/v1`：

| 方法与路径 | 用途 | 成功状态 |
| --- | --- | --- |
| `GET /health` | 查看服务是否就绪、协议版本和实际限额 | 200 |
| `POST /sessions` | 创建一个会话 | 201 |
| `POST /sessions/{session_id}/execute` | 在该会话中执行一条 SQL | 200 |
| `DELETE /sessions/{session_id}` | 回滚未提交事务并删除会话 | 204 |

服务重启后内存里的会话全部消失，旧 `session_id` 一律返回 `SESSION_NOT_FOUND`；客户端重新创建会话即可。客户端断开 TCP/HTTP 连接不会自动删除会话；v1 也不设置空闲到期计时器，会话会一直保留到调用删除接口或服务重启/正常停服。应用必须在结束使用时调用删除接口。

## 3. 健康检查

### `GET /api/v1/health`

不需要会话。成功返回 200：

```json
{
  "status": "ok",
  "protocol_version": 1,
  "limits": {
    "max_request_bytes": 1048576,
    "max_rows": 10000,
    "default_max_rows": 1000
  }
}
```

- `status` 为 `ok` 才表示数据库已就绪可接受新会话；未完成启动或正在停服时返回 503，错误体见第 6 节。
- 这是无副作用、只读的就绪检查，不执行 SQL，也不受当前是否有事务在执行的影响。

## 4. 会话接口

### 4.1 创建会话

`POST /api/v1/sessions`

请求体可以为空对象 `{}`，也可以带可选的诊断名称：

```json
{
  "client_name": "example-client"
}
```

- `client_name`：可选字符串，最长 100 个字符，仅用于服务日志/诊断，不参与身份认证，不影响权限。
- 请求体可以省略或为 `{}`。不要求先执行 `BEGIN`；新会话的 `tx_state` 是 `none`。

成功返回 **201 Created**：

```json
{
  "session_id": "s_7f3c2e0b1a9d4c8fa5c85b3c0e2a7d61",
  "protocol_version": 1,
  "tx_state": "none"
}
```

- `session_id` 是服务生成的不透明字符串，客户端只保存、原样使用。
- 会话只存在于当前服务进程；不提供查询/枚举所有会话的接口。

### 4.2 执行 SQL

`POST /api/v1/sessions/{session_id}/execute`

请求体：

```json
{
  "sql": "SELECT 姓名, 联系方式 FROM 人员 WHERE 人员编号 = $1",
  "params": ["P20260001"],
  "max_rows": 100
}
```

| 字段 | 必填 | 类型 | 规则 |
| --- | --- | --- | --- |
| `sql` | 是 | string | 非空，只能含一条 SQL 语句；可用分号结束，但分号后不能再有第二条 |
| `params` | 否 | array | 默认 `[]`；按顺序绑定 `$1`、`$2`……；值编码见第 5 节；个数必须等于占位符个数 |
| `max_rows` | 否 | integer | `0` 到服务 `limits.max_rows`；缺省为 `limits.default_max_rows`；只限制返回行数，不取消语句 |

请求处理规则：

- 服务器先验证协议字段，再让 Python SQL 层按 PostgreSQL 方言解析/绑定/执行。未支持的 SQL 功能返回 `SQL_ERROR`（常见 SQLSTATE `0A000`），不会悄悄换成另一种方言。
- 占位符只能通过 `params` 绑定；应用不得把用户输入的字符串拼进 SQL。v1 只支持 `$1` 形式的参数占位符。
- 没有显式事务时，本次 SQL 是一个自动提交事务：语句成功则提交，失败则回滚该语句，响应 `tx_state="none"`。
- 语句会触发数据字典中声明的各类约束和索引维护；具体表、视图、触发器等由数据库管理员或应用侧按自己的模式创建，不由本协议硬编码。
- 执行期间同一会话不能并行发第二个 `/execute`；必须等上一个请求结束（见第 6 节的 `SESSION_BUSY`）。
- `max_rows` 截断只影响返回给客户端的行，不撤销已经执行的 DML。`max_rows=0` 是合法的：返回空的 `rows` 和列信息，仍可据 `truncated` 判断是否有行。
- `execute` 不提供分页游标。需要翻页时在 SQL 中使用 `ORDER BY … LIMIT … OFFSET …`；不写明 `ORDER BY` 时结果顺序不作承诺。

成功执行返回 **200 OK**，有两种结果：

**有结果集**（`SELECT`、带 `RETURNING` 的 DML 等）：

```json
{
  "kind": "rows",
  "columns": [
    {"name": "姓名", "type_code": "TEXT", "type_name": "character varying(50)"},
    {"name": "联系方式", "type_code": "TEXT", "type_name": "character varying(100)"}
  ],
  "rows": [
    ["张三", "13800000000"],
    ["李四", null]
  ],
  "affected_rows": null,
  "truncated": false,
  "tx_state": "none"
}
```

**命令结果**（普通 DML、DDL、`BEGIN`/`COMMIT`/`ROLLBACK` 等）：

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

结果字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `kind` | `"rows"` 或 `"command"` | 是否有结果集 |
| `columns` | array | 位置与 `rows[i]` 一一对应；`command` 时为空数组 |
| `columns[].name` | string | 结果列标签；别名/表达式可能产生重名，不能把一行转成按名字索引的对象 |
| `columns[].type_code` | string | 第 5 节的类型代码；客户端按它解释值 |
| `columns[].type_name` | string 或 null | 服务端显示用类型名，仅供显示，不用于程序分支 |
| `rows` | array of array | 每个内层数组与 `columns` 等长；NULL 是 JSON `null`；`command` 时为空 |
| `affected_rows` | integer 或 null | DML 实际影响的行数；查询、DDL、`BEGIN/COMMIT/ROLLBACK` 为 null。带 `RETURNING` 的 DML 仍给实际行数 |
| `truncated` | boolean | `true` 表示结果还有行没返回；只在结果集超过 `max_rows` 时为真；命令恒为 false |
| `tx_state` | `"none"`、`"active"`、`"aborted"` | 本请求执行成功后的会话事务状态 |

`truncated=true` 时客户端必须提示“结果不完整”，不能当作完整列表；更不要自动重跑带副作用的 DML。对于报表或大量行，用 SQL 的 `LIMIT/OFFSET` 在业务层分页，并自行保证 `ORDER BY`。

### 4.3 删除会话

`DELETE /api/v1/sessions/{session_id}`

- 成功返回 **204 No Content**，无响应体。
- 如果会话里有 `active` 或 `aborted` 事务，先回滚该事务，再释放会话和它持有的数据库执行权。
- 会话不存在（已删除、服务重启/过期）返回 404 `SESSION_NOT_FOUND`。清理代码可以忽略这个 404。
- 客户端应在结束使用时主动调用；不要依赖“连接断开会自动清理”。

## 5. JSON 里的 SQL 值

`params` 中的每个元素、`rows` 中的每个单元格都是一个 SQL 标量。NULL 一律为 JSON `null`；其他类型按 `columns[].type_code` 解释。

| `type_code` | SQL 类型（PostgreSQL 方言） | JSON 编码示例 |
| --- | --- | --- |
| `BOOL` | `BOOLEAN` | `true` / `false` |
| `INT` | `SMALLINT/INTEGER/BIGINT` | 见下方规则 |
| `DECIMAL` | `NUMERIC` / `DECIMAL` | `"95.50"`、`"-12.5"`（必须是十进制字符串，不能用 JSON 浮点数） |
| `TEXT` | `TEXT` / `VARCHAR(n)` | `"张三"` |
| `DATE` | `DATE` | `"2026-12-22"` |
| `TIMESTAMP` | `TIMESTAMP WITH TIME ZONE` | `"2026-12-22T03:42:27.123456Z"`；输入可带任意合法时区偏移 |
| `TIMESTAMP_NTZ` | `TIMESTAMP WITHOUT TIME ZONE` | `"2026-12-22T11:42:27.123456"`，不能带 `Z` 或时区偏移 |
| `BYTES` | `BYTEA` | Base64 字符串，如 `"AQID"` |

`INT` 的规则（避免 JSON 数字在部分运行时中丢失 64 位整数精度）：

- `params` 中的 `INT` 可以是 JSON 整数，或十进制整数字符串；必须落在有符号 64 位范围。
- 结果中的 `INT` 若在 `±9007199254740991`（可由 IEEE 754 双精度浮点数精确表示的整数范围）内返回 JSON number，否则返回十进制字符串。客户端要把两种都按整数处理；需要大整数运算时使用相应的任意精度整数类型。
- `affected_rows` 是协议自己的计数，使用 JSON number；它不属于上述列值编码。
- 类型不符、溢出或 `DECIMAL` 使用 JSON 数字时，服务返回 `SQL_ERROR`（SQLSTATE `22P02` 或 `42804` 等，按上下文），不静默舍入。

时间格式约定：

- `DATE` 输入/输出都是 `YYYY-MM-DD`。
- `TIMESTAMP` 是带时区的绝对时刻。输入用 RFC 3339（`Z` 或 `+08:00` 等偏移）；服务统一以 UTC 输出，保留到微秒（能省略末尾的零）。它不表示无时区的本地时间。
- `TIMESTAMP_NTZ` 是墙上时间，统一输出形如 `YYYY-MM-DDTHH:MM:SS[.ffffff]`，绝对不带时区偏移。应用若要按学校本地时间展示，就使用此类型；不要把 `Z` 字符串传给该类型。
- `BYTES` 使用标准 Base64（带 `=` 填充）；输入字符串解码失败返回 SQLSTATE `22P02`。

参数绑定按 SQL 中 `$1`、`$2`……的位置进行。服务端应在执行前检查参数个数；SQL 上下文决定目标类型，例如把字符串 `"42"` 作为 `$1` 绑定到整数列的参数时按 PostgreSQL 的赋值转换规则处理；不能绑定的值返回 `22P02`/`42804`。不要把 SQL 标识符（表名、列名、排序方向）做成 `$n` 参数，它们只能由应用从固定白名单选择并拼入 SQL。

## 6. 事务、并发与错误

### 6.1 会话事务状态

每个会话始终处于三种状态之一，每次 `/execute` 的响应（成功或 SQL 错误）都带 `tx_state`：

| 状态 | 含义 |
| --- | --- |
| `none` | 没有显式事务；刚才的语句已按自动提交处理 |
| `active` | 已执行 `BEGIN`，显式事务尚未结束 |
| `aborted` | 显式事务中发生了 SQL 错误，事务不可继续提交，只能回滚 |

状态规则：

1. 向 `none` 会话执行 `BEGIN` 后变为 `active`。服务在显式事务期间持有数据库执行权，直到提交或回滚。
2. `active` 会话的 `COMMIT` 成功时持久化并变回 `none`；`ROLLBACK` 放弃本事务的修改并变回 `none`。
3. `active` 会话中任意 SQL 语句失败（语法、绑定、约束、不允许的 DDL、执行错误）后，该会话变为 `aborted`。此后除 `ROLLBACK`（或删除会话）之外，任何 SQL 都以 SQLSTATE `25P02` 被拒绝；`COMMIT` 也不会提交，必须先 `ROLLBACK`。
4. `aborted` 状态的 `ROLLBACK` 成功后变为 `none`。不要在 `aborted` 上直接新建事务；客户端先回滚。
5. 在 `active` 时再次 `BEGIN` 返回 `SQL_ERROR`（SQLSTATE `25001`，状态仍为 `active`）；在 `aborted` 时 `BEGIN` 返回 `25P02`。在 `none` 时 `COMMIT`/`ROLLBACK` 是无害的空操作，成功且状态仍为 `none`。
6. v1 不支持保存点/嵌套事务。DDL 只能在自动提交状态执行；在显式事务中执行 DDL 属于 SQL 错误，按第 3 条处理。
7. `DELETE /sessions/{id}` 总是先回滚当前的事务（若有），再删除会话；服务停止/重启使会话失效，未提交事务不生效。服务重启后的数据持久性遵守数据库接口文档的提交边界。

**客户端事务规则：** 失败后先看 `error.tx_state`。如果为 `aborted`，立即发 `ROLLBACK`，再向调用方返回失败；不要发 `COMMIT` 试图挽回，也不要只“忽略错误继续执行”。

### 6.2 并发限制

课程设计的 v1 内核是串行执行：

- 同一会话同一时刻只能有一个在途 `/execute`。再次并发请求立即返回 **409 `SESSION_BUSY`**；不会产生第二个执行顺序，也不会改变事务状态。
- 数据库执行权同一时刻只属于一个会话。会话在成功执行 `BEGIN` 后持有它到 `COMMIT`/`ROLLBACK`（或删除会话）；自动提交语句持有到该语句完成。其他会话此时请求 `/execute` 返回 **409 `DB_BUSY`**，响应头带 `Retry-After: 1`，不改变请求会话的原事务状态。`GET /health`、创建/删除不因 `DB_BUSY` 被拒绝（同一会话正在执行时删除仍按 `SESSION_BUSY` 处理）。
- `DB_BUSY` 不是事务失败，也不是 SQL 错误；客户端可等待后重试，或提示用户稍后再试。**不要自动重试带副作用的非幂等请求**，除非应用能保证幂等。
- 会话不要长期停在 `active`：它会让其他会话持续得到 `DB_BUSY`，直到提交/回滚或删除。

### 6.3 错误响应格式

HTTP 非 2xx 的响应体统一为：

```json
{
  "error": {
    "code": "SQL_ERROR",
    "sqlstate": "23505",
    "message": "duplicate key value violates unique constraint ...",
    "tx_state": "aborted"
  }
}
```

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `code` | string | 稳定的协议/服务层错误码，见下表；客户端按它和 `sqlstate` 分支，不按 `message` 分支 |
| `sqlstate` | string 或 null | SQL 错误的 5 字符 SQLSTATE；非 SQL 错误为 null |
| `message` | string | 面向调用方/开发者的诊断文本；显示时必须当纯文本，不当作可信 HTML |
| `tx_state` | string 或 null | 与该会话相关的错误带当前/错误后的状态；不能确定时为 null |

| HTTP | `error.code` | 触发条件 |
| --- | --- | --- |
| 400 | `INVALID_REQUEST` | JSON 语法错、字段缺失/类型不对、未知顶层字段、`max_rows` 越界、`params` 个数/编码不合协议 |
| 400 | `SQL_ERROR` | 单条 SQL 失败：语法、未定义对象、类型、约束、触发器拒绝、事务状态不允许等；具体看 `sqlstate` |
| 404 | `SESSION_NOT_FOUND` | 会话 ID 不存在、已删除、因重启/清理失效 |
| 409 | `SESSION_BUSY` | 同一会话已有在途执行请求 |
| 409 | `DB_BUSY` | 数据库执行权被另一会话占用；可能带 `Retry-After: 1` |
| 413 | `REQUEST_TOO_LARGE` | 请求体超过 `limits.max_request_bytes` |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | 带请求体但没有使用 `application/json` |
| 500 | `INTERNAL_ERROR` | 服务端未预期故障；响应不包含堆栈/内部路径 |
| 503 | `SERVICE_UNAVAILABLE` | 数据库尚未就绪或正在停服；可稍后重试 `/health` |

常见 SQLSTATE：`23505` 唯一约束冲突、`23502` NOT NULL、`23503` 外键、`23514` CHECK、`42601` 语法错误、`42703` 未定义列、`42P01` 未定义表、`22P02` 输入语法错、`42804` 数据类型不符、`0A000` 未支持功能、`25001` 事务已在进行、`25P02` 事务已失败只能回滚。SQLSTATE 的适用规则与 PostgreSQL 相同：例如约束错误发生在 `active` 事务中时，`error.tx_state` 为 `aborted`，客户端需回滚。

说明：`SESSION_BUSY`、`DB_BUSY`、`INVALID_REQUEST`、`REQUEST_TOO_LARGE` 等协议层失败本身不会使事务变为 `aborted`；它们不是 SQL 执行结果。若无法确定事务状态，就按 `tx_state` 字段处理。

## 7. 网络失败与重试

- 客户端收到网络断开、连接重置或自己的 HTTP 超时，**不能推断 SQL 没有执行或事务没有提交**。请求可能已在服务端完成，只是响应没回来。不要盲目重放 DML、DDL 或 `COMMIT`。
- 还能访问原会话时，先用只读查询核对状态，再决定提交/回滚/继续；会话返回 404 说明服务端已无该会话，此时未提交事务必须重做。
- 明确的 `DB_BUSY`/`SESSION_BUSY` 可以有限等待后重试，建议指数退避并设置上限。明确的 `SQL_ERROR` 不要原样自动重试；按 `sqlstate` 修正后重新发起业务操作。
- v1 没有幂等键/请求 ID 自动去重机制；需要业务幂等的调用方请在应用层实现。

## 8. 典型调用流程

字段和顺序的示意如下（`s_…` 表示服务返回的会话 ID；所有路径以 `/api/v1` 开头）：

```text
POST /api/v1/sessions
{"client_name": "example-client"}
→ 201 {"session_id": "s_…", "protocol_version": 1, "tx_state": "none"}

POST /api/v1/sessions/s_…/execute
{"sql": "BEGIN"}
→ 200 {"kind": "command", "columns": [], "rows": [], "affected_rows": null,
       "truncated": false, "tx_state": "active"}

POST /api/v1/sessions/s_…/execute
{"sql": "SELECT 姓名 FROM 人员 WHERE 人员编号 = $1", "params": ["P20260001"], "max_rows": 100}
→ 200 {"kind": "rows", "columns": [{"name": "姓名", "type_code": "TEXT"}],
       "rows": [["张三"]], "affected_rows": null, "truncated": false,
       "tx_state": "active"}

POST /api/v1/sessions/s_…/execute
{"sql": "COMMIT"}
→ 200 {"kind": "command", "tx_state": "none", ...}

DELETE /api/v1/sessions/s_…
→ 204
```

- 执行成功或失败都要先看响应的 `tx_state`；`SQL_ERROR` 后若为 `aborted`，先执行 `ROLLBACK`。
- 返回的行通过 `columns[].type_code` 解释，不能依赖 `type_name` 分支，也不能假定列名唯一。
- 若执行过程中需要结束会话，在清理路径发 `DELETE`；SQL 文本中的表名和字段名由调用方按数据库模式填写。

## 9. Python 后端实现要求

本节给数据库服务实现者核对功能是否齐全，不改变上面的客户端契约：

1. 实现 HTTP/1.1 服务，默认端口 8000，暴露第 2 节的四个路径；JSON 编解码和错误状态码按本文。会话表保存在内存，`session_id` 使用足够随机的不可猜字符串，不能复用已删除 ID。
2. 启动时先完成 `db_hotpath.Engine.open` 和 Python 数据字典的加载，再响应 `health.status="ok"`；停服时停止接收请求、回滚并关闭所有会话、最后关闭 Engine。
3. 每个会话记录 `tx_state`；实现 `none/active/aborted` 的转换、显式事务持有执行权、`ROLLBACK`/删除会话释放。数据库操作调用 Python SQL 层/`db_hotpath`，不能让 HTTP 层自己改表或绕过数据字典。
4. 同一会话的在途请求用互斥状态拒绝（`SESSION_BUSY`）；全局执行权被其他会话占用时按第 6.2 节返回 `DB_BUSY` 和 `Retry-After`。不要用不受控的多线程并发调用 `db_hotpath.Engine`。
5. 实现 `sql` 单语句检查、`$n` 参数绑定、`max_rows` 截断和 `affected_rows/kind/columns/rows/truncated` 映射；返回结果必须保留列顺序和重复列名，NULL 不能变成字符串 `"null"`。
6. 把 Python/SQL 层错误映射为第 6 节的 `error` 结构和 SQLSTATE；约束/语法错误不要让 HTTP 服务器返回 HTML 堆栈。内部异常只留日志，响应为通用 `INTERNAL_ERROR`。
7. 读取/遵守 `limits`；请求体过大时返回 413。v1 的认证/授权不实现，因此必须把服务暴露在受信网络或经过外部网关；如果以后加鉴权，应作为新协议版本或兼容扩展定义，不能私自要求客户端多带未知字段。
8. 为每个 `/execute` 在响应中给出准确的 `tx_state`，包括 SQL 错误后是 `aborted` 还是 `none`；`DELETE` 会话后的未提交事务必须回滚，已提交数据按 C++ 持久化边界保留。

## 10. 最小验收用例

| 编号 | 场景 | 预期 |
| --- | --- | --- |
| A-01 | `GET /health` | 200，返回 `protocol_version=1` 和实际 limits；不创建会话/事务 |
| A-02 | 创建并删除会话 | 201 返回不透明 `session_id`/`tx_state=none`；DELETE 204；再用该 ID 执行返回 404 `SESSION_NOT_FOUND` |
| A-03 | 参数化查询 | `$1` 按位置绑定；字符串/布尔/整数/Decimal/日期/两种时间戳/BYTEA 往返符合第 5 节；NULL 为 JSON null |
| A-04 | 结果结构 | `kind="rows"` 时 columns/rows 等长；重名列保持位置；`kind="command"` 时 columns/rows 为空；DML 的 `affected_rows` 正确 |
| A-05 | `max_rows` | 小于总行数时 `truncated=true` 且只返回上限行；恰好等于总行数时为 false；`max_rows=0` 合法；超上限为 400 `INVALID_REQUEST` |
| A-06 | 事务提交/回滚 | BEGIN→active，DML→COMMIT 后正常关闭再重开仍在；ROLLBACK 后无修改；无显式事务的语句自动提交 |
| A-07 | 失败事务 | active 中约束/语法错误后返回 `SQL_ERROR` 且 `tx_state=aborted`；非 ROLLBACK 的后续 SQL 返回 `25P02`；ROLLBACK 后恢复 none |
| A-08 | 唯一约束提示 | 重复业务键返回 HTTP 400、`error.code=SQL_ERROR`、`sqlstate=23505`，客户端能按 SQLSTATE 区分具体数据库错误；不误判为 HTTP 服务异常 |
| A-09 | 并发保护 | 同会话并发 `/execute` 得 409 `SESSION_BUSY`；另一会话在持有显式事务期间 `/execute` 得 409 `DB_BUSY`，释放后可正常执行 |
| A-10 | 参数/请求校验 | 缺 `sql`、未知字段、错误 JSON、错误 `max_rows`、错误的参数编码返回 `INVALID_REQUEST`；超过请求体上限返回 413 |
| A-11 | 会话清理 | 删除带 active/aborted 事务的会话会回滚；应用断开连接不视为删除；服务重启后旧 ID 返回 404 |
| A-12 | 网络失败 | 客户端超时/断线后不会自行重放 DML/COMMIT；调用方能按第 7 节核对原会话的状态 |

## 11. v1 不包含的内容

- 不含任何具体应用的业务接口、用户界面、用户注册登录或业务角色权限。
- 不含用户名口令认证、访问令牌、GRANT/REVOKE 等数据库级权限（数据库可部署在可信网络或受保护网关之后）。
- 不含 TLS、CORS 自动放行、请求限速、服务端取消/超时、异步任务、进度查询、WebSocket/长连接推送和旧版本 `/api/v0`。
- 不含多语句请求、服务端游标/分页 token、保存点、批量 COPY。分页用 SQL 的 `LIMIT/OFFSET`；需要事务时用 `BEGIN/COMMIT/ROLLBACK`。
- 不含 PostgreSQL wire protocol；SQL 方言参照 PostgreSQL 不等于网络协议兼容 `psql`。本协议只使用 HTTP/JSON 字段，不能把 PostgreSQL 客户端库指向本端口。

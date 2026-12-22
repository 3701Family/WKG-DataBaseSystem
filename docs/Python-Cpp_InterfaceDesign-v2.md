# Python—C++ 接口设计（框架 v2.0）

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v2.0（框架 v2.0 完整契约） |
| 编写日期 | 2026-12-22 |
| 定位 | 框架 v2.0 的 Python 端与 C++ `db_hotpath` 扩展边界；实现前冻结 |
| 基线契约 | [Python-Cpp_InterfaceDesign.md](Python-Cpp_InterfaceDesign.md) v3.3（API v1 历史基线） |
| 配套协议 | [Communication-Protocol-v2.md](Communication-Protocol-v2.md) |
| 扩展模块 | `db_hotpath` API v1（强制基线）；API v2（可选存储透明加密扩展） |

本文是框架 v2.0 的完整 Python—C++ 契约，包含必须继续实现的 API v1 基线、v2 的可选加密扩展以及
Python 侧新增功能的边界结论。与历史文档冲突时以本文为准。

**一句话边界：** Python 负责网络/协议、会话、认证、权限、SQL、数据字典、约束、事务/保存点、
触发器、函数、序列、列级加密和生命周期；C++ `db_hotpath` 只负责带类型行存储、B+ 树索引和
原生排序，并在 API v2 可选扩展下提供存储透明加密。C++ 不解析 SQL、不认识表名/列名/用户名/角色/权限、
触发器、函数、密钥名或业务规则。

## 1. 职责边界

### 1.1 Python 侧必须负责

- HTTP/1.1 JSON 服务、可选 TLS、请求体/`Content-Type` 校验、错误响应；
- 认证（用户名/密码哈希）、会话、用户/角色/GRANT/REVOKE、对象级与密钥访问权限、审计/脱敏；
- SQL 词法/语法/绑定/类型检查/名称解析/计划/执行，DDL/ALTER TABLE 重建、依赖管理；
- Data Dictionary/Catalog（schema、表、列、约束、索引、视图、序列、触发器、函数、用户/角色/授权）、
  系统目录只读视图、会话参数、CatalogVersion 与 v1→v2 迁移；
- 保存点栈和 Python UndoLog、事务状态机、ExecutionGate、全局串行执行调度；
- 约束（NOT NULL/CHECK/PK/UNIQUE/FK 及外键动作）、显式索引维护、结果编码；
- 列级加密、KeyProvider/信封密钥管理、列级密钥访问；存储加密能力协商与密钥传递；
- 生命周期、启动一致性检查、关闭、全部会话失效、错误到协议/ SQLSTATE 的映射。

### 1.2 C++ `db_hotpath` 负责

1. `Engine` 生命周期与底层事务边界（打开/关闭/begin/commit/rollback），可选 API v2 存储透明加密；
2. `TableStore` 按 `table_id` 读写带类型行、稳定 RID、批量原子插入和有界扫描；
3. `BPlusTreeIndex` 按 `index_id` 保存类型化键元组 → RID 集合的唯一/非唯一索引；
4. `sort_indices` 原生多键排序、NULL 次序、稳定性和 top-N；
5. 物理表/索引 ID 清单与物理签名校验；
6. 在 API v2 时对 `data_dir` 的落盘文件进行透明认证加密。

C++ 不负责：SQL、表名/列名、用户名、权限、Catalog、约束语义、外键动作、触发器、函数、序列、
视图、保存点、审计、密码、列级加密或应用业务规则；不接收 SQL 字符串或密钥名。
**只有 Python Storage Gateway（`storage/engine_gateway.py`）可以 `import db_hotpath`。**

## 2. 类型、行、键与比较

### 2.1 类型代码与 Python 边界值

`TypeCode` 是以下八种大写字符串；`Scalar` 是 `None | bool | int | Decimal | str | bytes | date | datetime`；
`Row` 和 `Key` 是 `tuple[Scalar, ...]`，按位置解释，不能用字典代替。

| `type_code` | SQL 类型（Python 方言） | Python 边界值 |
| --- | --- | --- |
| `BOOL` | `BOOLEAN`/`BOOL` | `bool`（不能用 0/1 冒充） |
| `INT` | `SMALLINT`/`INTEGER`/`BIGINT` | `int`，有符号 64 位；SQL 层按具体列检查更小范围 |
| `DECIMAL` | `NUMERIC(p,s)`/`DECIMAL(p,s)` | 有限 `Decimal`，精确值；不接受 NaN/Infinity/sNaN；不转 float/double |
| `TEXT` | `TEXT`/`VARCHAR(n)` | `str`（Unicode）；长度/编码由 SQL 层与 C++ 类型校验 |
| `DATE` | `DATE` | `datetime.date`（不接受 `datetime`） |
| `TIMESTAMP` | `TIMESTAMP WITH TIME ZONE` | timezone-aware `datetime`；存储/比较按绝对时刻并归一化为 UTC；返回偏移 0 的 aware datetime，微秒保留 |
| `TIMESTAMP_NTZ` | `TIMESTAMP WITHOUT TIME ZONE` | `tzinfo is None` 的 naïve `datetime`；墙上时间原样保存/比较/返回，不做时区换算 |
| `BYTES` | `BYTEA` | `bytes` |

- `BOOL` 不能与 `INT` 混用；`DATE` 不接受 `datetime`；两种时间戳不能混用；
  `TIMESTAMP` 收到 naïve、`TIMESTAMP_NTZ` 收到 aware 都抛 `TYPE_ERROR`。
- `INT` 超出有符号 64 位、非有限 Decimal、类型/行长度不符、传入未知 `type_code` 等抛
  `HotpathError.code="TYPE_ERROR"`（未知/空 `type_code` 序列等形态错误见错误表）。
- C++ 校验列数/类型，但不检查 SQL NOT NULL、UNIQUE、CHECK、FK 等约束（这些由 Python 负责；
  唯一索引冲突由 C++ 索引抛 `UNIQUE_VIOLATION`）。
- 行、键返回均为新的 Python 元组副本；C++ 不保留对传入容器的引用。

### 2.2 值顺序（索引/排序共用）

| `type_code` | 升序规则 |
| --- | --- |
| `BOOL` | `False < True` |
| `INT` | 64 位整数数值升序 |
| `DECIMAL` | 精确数值升序；`1.0`/`1.000`/`1E+0` 等价，`-0` 与 `0` 等价；按数值比较，不按字符串/系数 |
| `TEXT` | UTF-8 字节序（C/POSIX collation） |
| `DATE` | 日期升序 |
| `TIMESTAMP` | 归一化到 UTC 的绝对时刻升序 |
| `TIMESTAMP_NTZ` | naïve 日期时间字段按墙上时间升序 |
| `BYTES` | 无符号字节字典序 |
| 含 NULL 的键/排序 | 索引内部 NULL 始终排在所有非 NULL 之后；`sort_indices` 的 NULL 位置由 `SortField` 决定，默认 PostgreSQL 规则：ASC→NULLS LAST、DESC→NULLS FIRST |

复合 `Key` 按第 0、1、…分量依次比较；同一分量不跨类型强转（如 `bool` vs `int`、`INT` vs `DECIMAL`、
`str` vs `bytes` 在 `sort_indices` 中视为混合类型 `TYPE_ERROR`，SQL 层须先显式转换）。
比较必须在 C++ 原生代码内完成，不能逐元素回调 Python。

## 3. API 版本与能力协商

### 3.1 接受版本

- Python 框架 v2.0 接受 `db_hotpath.API_VERSION` 为 **1 或 2**；其它值在导入/启动阶段失败，
  不尝试兼容或降级。
- **API_VERSION == 1**：完全沿用历史 API v1（所有既有类/函数/语义/错误表），没有 API v2 扩展；
  此时 Python v2 仍可提供除透明存储加密之外的全部 v2 功能。
- **API_VERSION == 2**：API v1 全部符号与语义不变，另加第 5 节的存储透明加密扩展。
  只有实际实现该扩展的 C++ 构建才报告 2；当前未实现的构建保持 1。
- `ENGINE_VERSION` 是诊断字符串，不用于功能分支；不要从它推断能力。

### 3.2 API v2 新增模块属性

```python
API_VERSION: int                    # == 2
ENGINE_VERSION: str
CAPABILITIES: tuple[str, ...]       # 必须包含 "storage_encryption"；可包含未来能力名
```

- `CAPABILITIES` 是小写能力名字符串元组；当前定义 `"storage_encryption"`。Python 必须忽略
  不认识的未来名字，不得因出现新能力名而拒绝启动。
- API v2 若缺少合法 `CAPABILITIES`（不是字符串元组或缺少 `"storage_encryption"`），
  Python 启动失败，不能把半实现 API v2 当作可用加密。
- `API_VERSION == 1` 没有 `CAPABILITIES` 和 `Engine.is_encrypted`；Python 不得访问。
- Python 的 `encryption_bridge` 只有在 `API_VERSION == 2` 且能力包含 `"storage_encryption"` 时
  才调用 `Engine.open(..., encryption_key=...)`。若部署要求透明存储加密但当前 Engine 不支持，
  启动失败并保持 `/health` 503；未要求加密时 API v1 正常运行并在 `/api/v2/health` 报告
  `capabilities.storage_encryption=false`。

## 4. API v1 强制基线（完整保留）

### 4.1 模块表面

```python
API_VERSION: int
ENGINE_VERSION: str

class HotpathError(Exception):
    code: str
    message: str

class SortField:
    descending: bool
    nulls_first: bool | None
    def __init__(self, descending: bool = False, nulls_first: bool | None = None) -> None: ...

class Engine:
    @staticmethod
    def open(data_dir: str) -> Engine: ...
    def close(self) -> None: ...
    is_closed: bool
    in_transaction: bool
    def begin(self) -> None: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def create_table(self, table_id: int, column_types: Sequence[str]) -> TableStore: ...
    def open_table(self, table_id: int, column_types: Sequence[str]) -> TableStore: ...
    def drop_table(self, table_id: int) -> None: ...
    def create_index(self, index_id: int, key_types: Sequence[str], *, unique: bool = False) -> BPlusTreeIndex: ...
    def open_index(self, index_id: int, key_types: Sequence[str], *, unique: bool = False) -> BPlusTreeIndex: ...
    def drop_index(self, index_id: int) -> None: ...
    def list_table_ids(self) -> tuple[int, ...]: ...
    def list_index_ids(self) -> tuple[int, ...]: ...

class TableStore:
    table_id: int
    column_types: tuple[str, ...]
    is_closed: bool
    def insert(self, row: Row) -> int: ...
    def insert_many(self, rows: Sequence[Row]) -> tuple[int, ...]: ...
    def get(self, rid: int) -> Row | None: ...
    def get_many(self, rids: Sequence[int]) -> tuple[Row | None, ...]: ...
    def update(self, rid: int, row: Row) -> bool: ...
    def delete(self, rid: int) -> bool: ...
    def scan(self, *, after_rid: int | None = None, limit: int | None = None) -> tuple[tuple[int, Row], ...]: ...
    def count(self) -> int: ...
    def close(self) -> None: ...

class BPlusTreeIndex:
    index_id: int
    key_types: tuple[str, ...]
    unique: bool
    is_closed: bool
    def insert(self, key: Key, rid: int) -> None: ...
    def insert_many(self, entries: Sequence[tuple[Key, int]]) -> None: ...
    def delete(self, key: Key, rid: int) -> bool: ...
    def lookup(self, key: Key, *, limit: int | None = None) -> tuple[int, ...]: ...
    def prefix_lookup(self, prefix: Key, *, limit: int | None = None) -> tuple[int, ...]: ...
    def prefix_range(self, prefix_len: int, low: Key | None = None, high: Key | None = None, *, low_inclusive: bool = True, high_inclusive: bool = False, limit: int | None = None) -> tuple[int, ...]: ...
    def range(self, low: Key | None = None, high: Key | None = None, *, low_inclusive: bool = True, high_inclusive: bool = False, limit: int | None = None) -> tuple[int, ...]: ...
    def close(self) -> None: ...

def sort_indices(keys: Sequence[Key], fields: Sequence[SortField], *, limit: int | None = None) -> tuple[int, ...]: ...
```

`API_VERSION == 2` 时 `Engine.open` 增加关键字参数 `encryption_key: bytes | None = None` 并增加
`is_encrypted` 只读属性（第 5 节）；其余全部签名完全相同。

### 4.2 Engine 生命周期与事务

- `Engine.open(data_dir)`：打开或创建目录，取得排他目录所有权，加载已持久化表/索引/RID 分配信息。
  目录不可用/损坏/占用抛 `HotpathError`（占用为 `DATA_DIR_IN_USE`，I/O 为 `IO_ERROR`，无法解释的持久状态为
  `INTERNAL_ERROR`；空/非法参数按错误表）。
- `is_closed`：只读；`close()` 幂等。正常关闭或关闭抛错后，`is_closed` 都为 `True`、全部句柄 `CLOSED`、
  目录锁释放；之后业务方法抛 `CLOSED`。首次关闭若有未提交事务先回滚；回滚/文件 I/O 失败抛
  `IO_ERROR`/`INTERNAL_ERROR` 但 Engine 不重新打开，必须重新 `Engine.open`。
- 一个 Engine 同一时刻至多一个活动事务。`begin()` 开启底层写事务；已有活动事务抛
  `TRANSACTION_ALREADY_ACTIVE`。`commit()` 原子持久化表、索引和物理表/索引目录修改；`rollback()`
  恢复事务开始前已提交状态。无活动事务的 `commit/rollback` 抛 `NO_ACTIVE_TRANSACTION`（不使 Engine 终态关闭）。
- 读取（`get/get_many/scan/count/list_*`、索引查询）事务内外都可用：事务外读最后已提交状态；
  事务内读“本事务未提交修改 + 已提交基底”。写入、DDL、索引写、`begin` 后的物理变更必须处于活动事务；
  事务外写入抛 `NO_ACTIVE_TRANSACTION`。
- 校验类错误（`INVALID_ARGUMENT`、`TYPE_ERROR`、`UNIQUE_VIOLATION`、`NOT_FOUND`、`ALREADY_EXISTS`、
  `SCHEMA_MISMATCH`、`NO_ACTIVE_TRANSACTION`、`TRANSACTION_ALREADY_ACTIVE`）不自动结束底层事务、不得留下
  部分修改；`insert_many` 与索引 `insert_many` 调用级原子。`RESOURCE_EXHAUSTED` 可保持 Engine 打开
  （保证本次无部分修改且可回滚），否则 C++ 必须报 `IO_ERROR`/`INTERNAL_ERROR` 并终态关闭。
- **失败后置条件**：除 `NO_ACTIVE_TRANSACTION` 外，`commit()`/`rollback()` 抛任何 `HotpathError` 后
  `in_transaction=False`、`is_closed=True`、全部句柄 `CLOSED`、目录锁释放，只能重新 open；
  `commit()` 抛错时提交结果未知，不能重试；`close()` 抛错也已完成逻辑关闭。除 `commit/rollback/close`
  外任何方法抛 `IO_ERROR`/`INTERNAL_ERROR` 也立即终态关闭。只有校验/调用类错误可保持打开与原事务状态。
- 事务提交/回滚后：本事务新建对象的句柄在回滚后关闭；随后删除再回滚的对象必须重新 `open_*`；
  已提交对象的新句柄在提交后继续有效；`drop_*` 后旧句柄立即失效且回滚不复活。`close()` 使全部句柄失效。
- `API v1 事务是物理提交边界；Python 在其内做 DDL/DML/索引维护，但保存点/aborted/回滚前镜像由 Python 负责，
  C++ 不实现 SQL savepoint、嵌套事务或 MVCC。

### 4.3 Engine 表/索引目录操作

- `create_table(table_id, column_types)`：在活动事务中创建物理表；`table_id` 正整数；`column_types` 非空
  八类型序列；返回 `TableStore`；ID 已存在 `ALREADY_EXISTS`，非法参数 `INVALID_ARGUMENT`。
- `open_table(table_id, column_types)`：打开已存在（已提交或本事务新建）的物理表；不存在 `NOT_FOUND`；
  类型序列不符 `SCHEMA_MISMATCH`。`drop_table` 前 Python 必须先关闭依赖索引/表句柄并先删索引。
- `drop_table(table_id)`：删除物理表及行；不存在 `NOT_FOUND`；成功后旧句柄失效。
- `create_index(index_id, key_types, *, unique=False)`：在活动事务中创建空索引；ID 正整数；键类型非空序列；
  返回 `BPlusTreeIndex`；ID 已存在 `ALREADY_EXISTS`。
- `open_index(index_id, key_types, *, unique=False)`：打开持久化索引；不存在 `NOT_FOUND`；
  `key_types`/`unique` 与持久化定义不符 `SCHEMA_MISMATCH`；`drop_index` 不级联到表，旧句柄立即失效。
- `list_table_ids()`/`list_index_ids()`：返回当前事务可见的全部分配 ID（含本事务新建、排除本事务已删除），
  按整数升序。Python 用其在启动时判断新库/损坏字典。
- 表/索引 ID 命名空间独立，都可与对方重复；IDs 由 Python 字典分配，C++ 不保存名称。C++ 只保存最小物理签名
  （列类型序列、索引 key_types/unique）供 open 校验，不保存逻辑名称/可空/默认/约束/视图/权限。
- 索引不绑定表也不自动维护；Python 在每行插入/更新/删除时显式维护全部相关索引。

### 4.4 TableStore

- 只读属性 `table_id`、`column_types`、`is_closed`；同一表可多句柄，指向同一状态。
- `insert(row)` 校验列数/类型后插入，返回新的正整数 `RowId`（有符号 64 位、不复用，跨提交/回滚/重开稳定）；
  失败（`TYPE_ERROR` 等）不插入。`insert_many(rows)` 按顺序返回 RID 元组，全部成功或全部不生效（本次调用原子）；
  空序列返回空元组。
- `get(rid)` 返回当前事务可见行元组或 `None`；非法 RID（非正整数/int64 外）`INVALID_ARGUMENT`。
  `get_many(rids)` 保序、重复 RID 返回同一行、缺失对应 `None`，任一非法 RID 整次 `INVALID_ARGUMENT`。
- `update(rid,row)` 整行替换，成功 `True`，RID 不存在 `False`；类型/列数不符 `TYPE_ERROR`；RID 不变。
  `delete(rid)` 存在删除 `True`，不存在 `False`。二者都不自动维护索引。
- `scan(*, after_rid=None, limit=None)` 返回 `(rid,row)` 元组，按 RID 升序、只含 `rid > after_rid`
  （不存在 RID 也可作定位值）；`limit=None` 全部、非负整数最多取前 limit 条（0 为空元组、负值为
  `INVALID_ARGUMENT`）；`after_rid` 必须 `>=0` 的 int64 或 None。若需一致多页视图应处于同一 Engine 事务。
- `count()` 当前可见行数；`close()` 幂等关闭句柄，不影响表数据或其它句柄，之后操作 `CLOSED`。
- 允许把 `None` 写入任何支持列（除非 Python 已因 NOT NULL 拒绝）；C++ 不做业务约束；返回值是副本元组。

### 4.5 BPlusTreeIndex

- 只读属性 `index_id`、`key_types`、`unique`、`is_closed`；键长度/类型必须匹配，`rid` 正整数，否则
  `TYPE_ERROR`/`INVALID_ARGUMENT`。
- 所有键按 2.2 升序、非 NULL 在前、NULL 在后、相等键内按 RID 升序（第一版固定升序，不支持倒序索引）。
- `insert(key,rid)` 唯一冲突抛 `UNIQUE_VIOLATION` 且不修改；相同 `(key,rid)` 幂等成功不重复；
  非唯一索引允许多 RID 共享键。`insert_many(entries)` 调用级原子，任一失败整批不修改。
- 唯一规则按 PostgreSQL 默认：**完整 key 任一分量为 NULL 时不与其他含 NULL 键视为重复**（可多条 NULL 键）；
  相同 `(key,rid)` 仍幂等。`DECIMAL` 唯一按数值等价。
- `delete(key,rid)` 删除完全相同键+RID，成功 `True`，否则 `False`。
- `lookup(key, *, limit=None)` 完整键精确匹配（`None` 作为 NULL 值相等）；返回 RID 升序元组。
  `prefix_lookup(prefix, *, limit=None)` 前缀长度 1..len(key_types)，返回按完整 key 升序、RID 升序的匹配 RID。
  `prefix_range(prefix_len, low=None, high=None, *, low_inclusive=True, high_inclusive=False, limit=None)`
  仅按前 prefix_len 列比较，prefix_len 1..len(key_types)，low/high 元组长度必须等于 prefix_len 或 None；
  越界 `INVALID_ARGUMENT`，类型/长度不符 `TYPE_ERROR`。
- `range(low=None, high=None, *, low_inclusive=True, high_inclusive=False, limit=None)` 完整键全序区间；
  low/high=None 为无界（与 `(None,)` 的 NULL 键不同）；low>high 或逻辑空返回空元组；NULL 端点参与索引全序排序。
- `limit=None` 全部；`0` 空元组；负数 `INVALID_ARGUMENT`；limit 只截取已排序结果前 limit 个，不是游标；
  要判断是否还有可请求 N+1。
- `close()` 幂等关闭句柄，不影响索引数据；之后操作 `CLOSED`。

### 4.6 sort_indices

```python
sort_indices(keys: Sequence[Key], fields: Sequence[SortField], *, limit: int | None = None) -> tuple[int, ...]
```

- 模块级纯函数，线程安全，不依赖 Engine；不修改输入。`keys` 每项等长、非空 Key；`fields` 长度等于键列数。
  `keys` 为空时返回空元组（此时不要求 fields 长度，但 limit 仍须合法）。
- `SortField(descending=False, nulls_first=None)`：默认 NULL 位置 PostgreSQL 语义（ASC→LAST、DESC→FIRST），
  显式 True/False 覆盖；NULL 与非 NULL 分组，组内非 NULL 按方向排序。返回稳定排序后的输入下标；
  完全并列保持原始相对顺序。`limit=None` 全部、0 空、负数 `INVALID_ARGUMENT`；要求使用原生比较器，
  limit 明显小于 n 时使用部分排序/堆选择 O(n log k)，不先全排再切片；重计算释放 GIL。
- 非 NULL 每个键分量必须同类（`bool` 与 `int` 不同、`INT` 与 `DECIMAL` 不同，混用 `TYPE_ERROR`）；
  某分量全 NULL 视为相等；键长度不一致/零长度键/fields 长度不符 `INVALID_ARGUMENT`。

### 4.7 错误契约与 Python 映射

所有 C++ 操作失败抛 `HotpathError`；`code` 是稳定字符串，`message` 仅供诊断，Python 不解析 message 分支。
pybind11 参数形态不匹配的 Python `TypeError` 属于调用方程序错误，不是数据库错误；进入方法体后的
校验失败必须为 `HotpathError`。

| code | 触发条件 / 语义 | Python 映射（仅当 Engine 仍可用时） |
| --- | --- | --- |
| `INVALID_ARGUMENT` | 非法 ID/limit/列类型序列形态/non-positive RID 等 | 通常是程序错误；按上下文 SQL 错误或启动配置错误 |
| `TYPE_ERROR` | 行/键长度或元素类型不符、INT 越界、非有限 Decimal、两种时间戳混用、排序键混合类型 | `SQL_ERROR`：`22P02`/`42804`/`22003` 按上下文 |
| `ALREADY_EXISTS` | create_table/create_index ID 已存在 | 内部一致性/程序错误 |
| `DATA_DIR_IN_USE` | Engine.open 目录已被另一打开 Engine 占用 | 启动失败，非 SQLSTATE |
| `NOT_FOUND` | open_*/drop_* 对象不存在 | 按上下文 `42P01`/`42703` 或启动一致性错误 |
| `SCHEMA_MISMATCH` | open_table/open_index 物理签名不符 | 内部/一致性错误 |
| `UNIQUE_VIOLATION` | 唯一索引冲突（完整非 NULL 键重复） | `SQL_ERROR` `23505` |
| `NO_ACTIVE_TRANSACTION` | 无活动事务时写/DDL/commit/rollback | 程序错误（不关闭 Engine） |
| `TRANSACTION_ALREADY_ACTIVE` | 已有活动事务时 begin | 程序错误（不关闭 Engine） |
| `CLOSED` | Engine/句柄已关闭/失效 | 终态关闭路径：`INTERNAL_ERROR`/500，全部会话失效 |
| `IO_ERROR` | 文件/页/日志读写或落盘失败 | 终态/内部故障，不能映射为普通 SQL 错误 |
| `RESOURCE_EXHAUSTED` | 内存/文件空间等失败；Engine 仍可用时无部分修改且可回滚 | `SQL_ERROR` `53200`；若 Engine 已关闭则内部故障 |
| `INTERNAL_ERROR` | 不应发生的内部错误 | 终态/内部故障；不向客户端泄露细节 |

API v2 新增的 `ENCRYPTION_REQUIRED`、`WRONG_ENCRYPTION_KEY`、`ENCRYPTION_STATE_MISMATCH` 是
`Engine.open` 的启动/打开错误，映射见第 5 节，不属于 SQLSTATE。

## 5. API v2 存储透明加密扩展（可选）

### 5.1 新增签名与属性

```python
API_VERSION: int                         # == 2
CAPABILITIES: tuple[str, ...]            # 必须包含 "storage_encryption"

class Engine:
    @staticmethod
    def open(data_dir: str, *, encryption_key: bytes | None = None) -> Engine: ...

    @property
    def is_encrypted(self) -> bool: ...
```

- `data_dir` 仍是唯一位置参数；`encryption_key` 只能关键字传入，默认 `None` 与 API v1 `open(data_dir)` 相同。
- `is_encrypted` 只读 bool，Engine 成功打开后恒可读取，关闭后仍可读取；表示当前目录实例是否以加密模式打开。
- `encryption_key` 必须是恰好 32 字节的 `bytes`（若实现额外支持更长密钥，必须单独文档化；v2.0 基线为 32）。
  长度/形态不符抛 `HotpathError.code="INVALID_ARGUMENT"`，不创建/修改目录；Python 在调用前校验并视为
  启动配置错误，不记录密钥。

### 5.2 打开/创建/重开状态

| 目录状态 | `encryption_key=None` | 提供正确 32 字节 `encryption_key` |
| --- | --- | --- |
| 不存在/空目录 | 创建明文目录，`is_encrypted=False` | 创建加密目录，`is_encrypted=True` |
| 已存在明文目录 | 正常打开，`is_encrypted=False` | `ENCRYPTION_STATE_MISMATCH`，不修改 |
| 已存在加密目录 | `ENCRYPTION_REQUIRED` | 正确密钥：`is_encrypted=True`；错误：`WRONG_ENCRYPTION_KEY`，不修改 |

打开失败必须不返回 Engine 对象、释放目录排他锁、不留下可被误认成功的半成品；`DATA_DIR_IN_USE` 仍独立
优先检查。加密目录的密钥/认证头校验在打开阶段完成，错误或截断/损坏的密文头/认证标签一律不能读出明文；
错误消息不得含密钥、明文或内部路径。同一加密目录正确密钥正常关闭后可重开，已提交表/行/索引/字典
均恢复；未提交事务按 v1 回滚；`close()` 幂等与锁释放规则不变。不得明文降级打开加密目录。

### 5.3 加密机密性/完整性要求

- C++ 内部算法、密钥派生/随机数、页/快照/WAL/临时文件格式自由，但对外必须满足：
  1. 所有 Engine 持久化的数据（表行、索引键/RID、物理目录与签名、保留字典表内容及实现可能产生的
     日志/undo/临时/备份文件）在 `data_dir` 落盘均为机密，不能直接读出明文行/键/字典；
  2. 使用带认证的加密（认证标签失败必须拒绝读取/打开），不能使用无认证或 ECB 等确定性模式；
     每次写入使用不可预测 nonce/IV，相同明文不能以相同密文直接重复出现；
  3. `encryption_key` 不写入 `data_dir`、日志、审计或异常消息；C++ 只在内存持有，不再需要时尽力清零；
     密钥保管/加密封装/解封由 Python KeyProvider 负责；
  4. `commit/rollback` 的原子持久性、表/索引一致性、rollback 后旧句柄失效、物理签名检查、
     `sort_indices` 等所有 API v1 行为/返回类型/错误码含义不变；
  5. `TableStore`、`BPlusTreeIndex`、`sort_indices` 的公开类型/签名不因加密改变，仍看到明文的原生
     行/键/RID（内存中）；C++ 不把密钥暴露给 Python 的 SQL/结果。
- v2.0 API v2 不新增 `Engine.rekey()`、按表/列加密、备份/恢复加密、密钥轮换方法。DEK 不变时
  Python KeyProvider 可以在 Engine 外重新包装/轮换主密钥（信封加密）；真正更换 DEK 需未来版本接口
  或逻辑导出/重加密，不属于 v2.0。

### 5.4 新增 `HotpathError.code` 与 Python 行为

| code | 触发 |
| --- | --- |
| `ENCRYPTION_REQUIRED` | 数据目录已加密但未提供 `encryption_key` |
| `WRONG_ENCRYPTION_KEY` | 提供了错误密钥，或加密头/认证标签校验失败、密文损坏 |
| `ENCRYPTION_STATE_MISMATCH` | 对已存在明文目录提供加密密钥（不隐式转换） |

这三个错误只发生在 `Engine.open`，是启动/打开错误，**不是 SQLSTATE，也不能映射成 `SQL_ERROR`**；
Python 让服务启动失败或保持未就绪，`/health` 返回 503 `SERVICE_UNAVAILABLE`，错误响应不含密钥/明文/内部路径。
`INVALID_ARGUMENT`（密钥长度/形态）同样是启动配置错误。
已打开 Engine 的运行期加密 I/O/认证失败属于 `IO_ERROR`/`INTERNAL_ERROR`：按 v1 终态关闭规则处理，
映射为协议 `INTERNAL_ERROR`/HTTP 500，全部会话失效，`/health` 503。

## 6. 数据字典、版本迁移与一致性

- Python Data Dictionary 权威副本在 Engine 保留 `table_id=1` 的普通表中，以普通带类型行保存
  （JSON 文本载荷 + 根行）；C++ 只当普通表/行读写，不解析 JSON、表名或逻辑字段。
  v2.0 仍使用该保留表，不新增保留物理表；任何未来保留 ID 必须文档化且 Python 用户 ID 分配避开。
- v2 CatalogVersion=2 的元数据包括：schema、table、column、constraint、index、view、
  sequence、trigger、function、user、role、grant、catalog version、会话默认参数等；
  它们是 Python 字典行中的逻辑元数据，不改变任何 C++ 物理类型代码。
- 启动：`Engine.open` 成功后 Python 打开保留字典表读取根记录；若读到 CatalogVersion=1，
  必须在**同一个 Engine 事务**中完成 v1→v2 迁移（迁移既有对象到 `public`、补用户/角色/权限
  基础元数据等，保留原 table_id/index_id/物理签名/数据），提交成功才就绪；失败回滚并停止服务。
- 新库：保留表存在且根合法则加载；保留表不存在且 `list_table_ids()/list_index_ids()` 都为空才可初始化；
  存在任意物理对象但字典缺失/根缺失/版本/类型不符/物理 ID集合不一致/物理签名 probe 不符 → 停止服务并
  报一致性错误，不猜测修复、不重建覆盖。新库初始化仍在同一 Engine 事务中建保留表+根记录。
- DDL/ALTER/GRANT/触发器/函数/权限等 Catalog 变更与物理 DDL 在同一个 Engine 事务中提交/回滚；
  物理 `create_*`/`drop_*` 调用顺序由 Python 保证（先字典行更新再物理动作，失败整体 rollback）。
- Python 分配 `table_id`/`index_id` 为正整数并避开保留 ID；`list_table_ids/list_index_ids` 是启动
  一致性判断唯一来源；C++ 不提供逻辑名、owner、ACL 或版本信息。

## 7. Python v2 全量职责（不新增 C++ 方法）

以下 v2 功能全部由 Python 通过 API v1 的现有表/索引/排序调用完成；C++ 接口无需变化：

- **保存点**：SAVEPOINT/ROLLBACK TO/RELEASE 的保存点栈与行/索引前镜像 UndoLog 在 Python。
  C++ 没有页级 savepoint；Python 用已有 `insert/update/delete` 与索引维护恢复 DML 前镜像。
  存在活动保存点时 DDL/Catalog 变更的策略按 HTTP 协议 v2 第 9.2 节（返回 0A000）；
  序列 nextval 不回退。失败时 Python 让事务 `aborted`，须整事务 ROLLBACK/删除会话释放。
- **ALTER TABLE 重建**：Python 在同一 Engine 事务内建新 table_id/index_id、扫描转换旧表行、插入、
  建索引、校验约束、更新字典、关闭+drop 旧索引/旧表；读旧快照/写新表均用普通 TableStore API。
  失败整体回滚，旧对象/数据不变。视图/触发器/函数/外键/索引依赖由 Python DependencyManager 处理。
- **序列/SERIAL/IDENTITY**：Python Catalog/SequenceManager 维护计数元数据与原子递增；持久化在字典行。
  C++ 没有 sequence 对象；nextval 分配在全局执行权下进行，不因事务/保存点回滚回收。
- **视图/函数/触发器/受限过程**：词法/解析/绑定/权限/执行/递归深度限制/触发器调度全部 Python；
  触发器 SQL 仍经 `TableStore`/索引维护。C++ 不知道视图/函数/触发器/用户名/角色。
- **Catalog v2/系统目录**：所有元数据存保留字典表；`information_schema` 只读视图从 Catalog 派生；
  C++ 不解析逻辑名称、不重复存系统目录。
- **认证/密码/权限/审计**：Argon2id/bcrypt/scrypt+盐的不可逆哈希、用户/角色、GRANT/REVOKE/
  OWNER/GRANT OPTION、对象/函数/序列/密钥权限、登录/失败/权限变更审计和日志脱敏全 Python；
  C++ 只保存普通数据行，不接触密码/角色/权限。
- **列级加密**：Python `column_crypto` 的 `encrypt/decrypt` 在函数层产生/解密 `BYTES`/`TEXT` 密文；
  KeyProvider/密钥访问权限/随机 nonce/认证标签全 Python。C++ 只保存密文列值（普通类型校验），
  不持有列密钥；对密文的排序/唯一/范围按字节语义，应用需用额外摘要列实现可搜索明文语义。
  `capabilities.column_encryption` 仅在已配置 KeyProvider 且启用时 true。
- **TLS**：Python HTTP 层/反向代理；可选证书/私钥/最低版本配置，C++ 不参与。
- **备份编排**：v2.0 不新增 C++ 备份/恢复方法；`backup` 默认 false，不直接复制打开中的 Engine 文件来
  假装一致备份。以后新增备份接口必须另立 API 版本/能力并完成双方验收。

API v1 仍被 Python v2 接受：除透明存储加密必须 API v2 外，以上 v2 逻辑均可运行在 API v1 之上。
Python 不得硬编码要求 `API_VERSION == 2`，也不得在 API v1 上报告 `storage_encryption=true`。

## 8. 线程、GIL、生命周期与版本

- Engine/TableStore/BPlusTreeIndex 非线程安全。Python 用 EngineGateway 短引擎级 `RLock`
  串行化每次原生调用，并在整个底层事务的调用序列期间不让其它线程进入 C++；**跨 HTTP 请求的
  显式事务由 ExecutionGate 逻辑 owner 管理，不长时间持有线程锁**。只读调用同样串行化。
- `sort_indices` 是纯函数，可被 Python 在多线程并发调用；C++ 必须线程安全并释放 GIL。
  重计算/可能阻塞的调用（`sort_indices`、`insert_many`、`get_many`、`scan`、`count`、`commit`、
  `rollback`、`open`/恢复、加密全文件 I/O）在 C++ 内释放 GIL，返回前重新获取；不得在 GIL 释放时
  回调 Python 或持有 `py::object`。
- 返回值均为新 Python 副本；C++ 不保存对 Python 容器的引用；Engine 持有的底层状态长于所有句柄；
  Python 按 `句柄.close()` → `Engine.close()` 顺序释放。API v2 关闭时同样释放锁/句柄/未提交事务，
  不因加密保留后台线程或密钥句柄。
- 版本规则：删除/改名、改变既有参数/返回值语义/错误码含义必须递增 API_VERSION；纯内部优化不需要。
  API v2 的增量扩展对 API v1 向后兼容，只有实际实现加密能力的 C++ 才报告 2。

## 9. 验收用例

### 9.1 API v1 基线（每项仍必须通过，API v1/API v2 都适用）

1. 模块符号/签名/属性、`API_VERSION==1`（或 v2 时基线相同）、`HotpathError.code/message`；
2. `Engine.open` 新目录/独占 `DATA_DIR_IN_USE`/close 后重开/未关闭句柄 `CLOSED`；
3. begin/commit/rollback 持久性、正常关闭未提交回滚、重开恢复；
4. 表 CRUD、稳定不重用 RID、`get/get_many/scan(after_rid,limit)/count` 顺序与边界；
5. 八种类型及 NULL 往返、错误行整体拒绝、`insert_many` 原子、空序列；
6. open_table/open_index 签名一致、`SCHEMA_MISMATCH`、`NOT_FOUND`、drop 后旧句柄关闭；
7. 索引唯一/非唯一、幂等重复 `(key,rid)`、删除不存在、重开恢复、升序+NULL 后置+RID 次序；
8. 唯一非 NULL 冲突不修改、含 NULL 重复允许、批量冲突整批不生效；
9. lookup/prefix_lookup/prefix_range/range 闭开边界、空范围、NULL 键、`None` 无界 vs `(None,)`、limit 截取；
10. 排序多键升降、NULL 默认/显式、稳定并列、空 keys、全 NULL、limit=0/k、混合类型/长度错误；
11. 大输入/小 limit 原生比较、GIL 释放、`sort_indices` 多线程、关闭后无悬空引用；
12. 表+索引事务原子性、索引唯一冲突后整条语句/事务可回滚、DDL create/drop rollback 无残留；
13. `TIMESTAMP` aware/UTC 归一化与返回偏移 0、`TIMESTAMP_NTZ` naïve 原样、混用 `TYPE_ERROR`；
14. `DECIMAL` 数值等价（1.0/1.00/1E+0、-0/0）在写/查/删/唯一/排序全按精确值；
15. 失败后置条件：commit/rollback 异常后 Engine 终态关闭、目录锁释放、重新 open 可读；
    其他 IO/INTERNAL 同样终态；普通 RESOURCE_EXHAUSTED 无部分修改且可回滚；
16. 数据字典与 DDL 同 Engine 事务、迁移/启动一致性、新库初始化判定（见第 6 节）；
17. 包括 `after_rid` 分页/`get_many`/新增类型等在内的测试不得回归。

### 9.2 API v2 可选加密扩展（C++ 实现 API v2 时必须通过）

1. **API 协商**：API v1 模块无 `CAPABILITIES`/`is_encrypted` 时 Python v2 仍可运行；API v2 模块
   `API_VERSION==2`、`CAPABILITIES` 是含 `"storage_encryption"` 的字符串元组；
   缺少能力声明/非元组在 Python 启动失败。
2. **新建加密**：空目录 + 正确 32 字节密钥 → `is_encrypted=True`；建表、插入、提交、关闭、用同密钥
   重开后数据/索引/字典完整；`Engine.open(dir)` 无密钥报 `ENCRYPTION_REQUIRED`。
3. **错误密钥/状态**：加密目录+错误密钥报 `WRONG_ENCRYPTION_KEY`，不改文件、不泄露信息；
   明文目录+密钥报 `ENCRYPTION_STATE_MISMATCH`；错误密钥长度/非 bytes 报 `INVALID_ARGUMENT`；
   失败后无残留目录锁，可用正确参数重新 open。
4. **落盘机密性/完整性**：加密目录关闭后扫描其中全部文件（快照、索引、任何日志/临时文件、字典载荷）
   不得出现写入的唯一明文文本/数字标记；修改密文任一字节能被认证检测并拒绝读取，不能输出错误明文。
5. **事务/算法**：加密模式下 v1 的全部事务、批量原子性、唯一冲突、回滚、提交、DDL/drop、两种时间戳、
   DECIMAL 数值等价、索引前缀/范围、sort_indices 等验收全部通过；commit/rollback 失败后仍终态关闭。
6. **Python 映射**：API v1 + 未要求加密 → 服务运行且 health `storage_encryption=false`；
   API v1 + 要求加密 → 启动失败/health 503；API v2 + 正确密钥 → health true；
   API v2 + 明文打开 → false；密钥/口令不进入日志/错误/健康响应。
7. **密钥边界**：主密钥重新包装（DEK 不变）不需要重开 Engine；无 `rekey()` 的 API v2 不能声称
   已完成 DEK 轮换；API v2 不得接受/忽略错误密钥后仍打开成功。

## 10. 明确不在 v2.0 C++ 接口范围

- SQL 词法/解析/绑定/优化/执行、表名/列名/用户名/角色/权限、视图/函数/触发器/序列/保存点逻辑；
- 行/列级加密函数、密钥名、KeyProvider、密码哈希、TLS、审计（Python 侧）；
- 页级/行级 savepoint、MVCC、并发事务、死锁检测、分布式事务；
- WAL/崩溃恢复、页级备份/恢复、备份加密 API（未来另立 API 版本/能力）；
- 任何具体应用的业务表、业务规则或 PostgreSQL wire protocol。

若 C++ 未实现第 5 节的可选 API v2 扩展，框架 v2.0 仍可完全依赖 API v1 基线运行；此时
`storage_encryption` 必须如实为 false，不能把 OS/卷加密或列级加密冒充存储透明加密。

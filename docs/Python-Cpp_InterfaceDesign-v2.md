# Python—C++ 接口设计（框架 v2.0）

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v2.0（按 2026-12-22 修订框架重规划；WAL/断电保护为强制项） |
| 编写日期 | 2026-12-22 |
| 定位 | 框架 v2.0 的 Python 端与 C++ `db_hotpath` 扩展边界；实现前冻结 |
| 基线契约 | [Python-Cpp_InterfaceDesign.md](Python-Cpp_InterfaceDesign.md) v3.3（API v1 历史基线） |
| 框架依据 | [Python-Service-Architecture-v2.md](Python-Service-Architecture-v2.md) |
| 配套协议 | [Communication-Protocol-v2.md](Communication-Protocol-v2.md) |
| 扩展模块 | `db_hotpath` API v1（历史存储基线）；API v2（v2.0 服务必需：WAL/fsync/REDO-UNDO/恢复状态；可选存储加密） |

本文是框架 v2.0 的完整 Python—C++ 契约，包含必须继续实现的 API v1 存储接口基线、v2 强制要求的
WAL/fsync/崩溃恢复生命周期、可选 checkpoint/存储加密以及 Python 侧新增功能的边界结论。
与历史文档冲突时以本文为准。

**一句话边界：** Python 负责网络/协议、会话、认证/权限、SQL、数据字典、约束、事务/保存点/锁语义、
触发器、函数、序列、列级加密、恢复门控和备份恢复编排；C++ `db_hotpath` 负责带类型行存储、
B+ 树索引、原生排序以及 **WAL/fsync/checkpoint/REDO-UNDO/页与索引原子持久化**，并在可选扩展下提供
透明存储加密。C++ 不解析 SQL、不认识表名/列名/用户名/角色/权限、触发器、函数、密钥名或业务规则。
**Python 不得假装实现页级 WAL 或掉电恢复。**

## 1. 职责边界

### 1.1 Python 侧必须负责

- HTTP/1.1 JSON 服务、可选 TLS、请求体/`Content-Type` 校验、错误响应；
- 认证（用户名/密码哈希）、会话、用户/角色/GRANT/REVOKE、对象级与密钥访问权限、审计/脱敏；
- 列级 SELECT/UPDATE 权限（ColumnGrant）、`SET ROLE`、`CURRENT_USER` 的会话授权上下文；
- SQL 词法/语法/绑定/类型检查/名称解析/计划/执行，DDL/ALTER TABLE 重建、依赖管理；
- Data Dictionary/Catalog（schema、表、列、约束、索引、视图、序列、触发器、函数、用户/角色/授权）、
  系统目录只读视图、会话参数、CatalogVersion 与 v1→v2 迁移；
- 保存点栈和 Python UndoLog、事务状态机、ExecutionGate、LockManager 的表/行锁逻辑语义、
  `SELECT ... FOR UPDATE`、全局串行执行调度；
- 约束（NOT NULL/CHECK/PK/UNIQUE/FK 及外键动作）、显式索引维护、结果编码；
- 列级加密、KeyProvider/信封密钥管理、列级密钥访问；存储加密能力协商与密钥传递；
- 生命周期、启动恢复状态门控、Catalog 一致性检查、关闭、全部会话失效、错误到协议/ SQLSTATE 的映射；
- `RecoveryCoordinator`：`clean`/`recovered`/`recovery_failed` 门控、恢复失败拒绝服务/故障关闭；
- 备份恢复编排：冷备（获取执行权→回滚/关闭会话→Engine.close→复制 data_dir→重新 open）、恢复
  （停服→替换目录→Engine.open/恢复→Catalog 一致性校验）；热备仅在 Engine 声明能力时协商；
  Python 不用文件定时快照冒充 WAL，不在 Engine 仍打开时直接复制活数据目录。

### 1.2 C++ `db_hotpath` 负责

1. `Engine` 生命周期与底层事务边界（打开/关闭/begin/commit/rollback）；
2. **API v2 强制 WAL/fsync/原子提交、REDO-UNDO 恢复、`recovery_status`、页与索引一致性、
   可选 checkpoint**（第 5 节）；可选 API v2 透明存储加密（第 6 节）；
3. `TableStore` 按 `table_id` 读写带类型行、稳定 RID、批量原子插入和有界扫描；
4. `BPlusTreeIndex` 按 `index_id` 保存类型化键元组 → RID 集合的唯一/非唯一索引；
5. `sort_indices` 原生多键排序、NULL 次序、稳定性和 top-N；
6. 物理表/索引 ID 清单与物理签名校验；
7. 可选存储加密时对 `data_dir` 的落盘文件（含 WAL/日志/临时文件）进行透明认证加密。

C++ 不负责：SQL、表名/列名、用户名、权限、Catalog、约束语义、外键动作、触发器、函数、序列、
视图、保存点/锁业务、审计、密码、列级加密或应用业务规则；不接收 SQL 字符串或密钥名。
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

- **Python 服务 v2.0 要求 `db_hotpath.API_VERSION == 2`**；其它值在导入/启动阶段失败，
  不尝试兼容或降级。API v1 只保留给旧版 v1.4 产品/兼容模式，不得作为已具备断电保护的 v2.0 服务启动。
- **API_VERSION == 1**：完全沿用历史 API v1（所有既有类/函数/语义/错误表），没有 WAL/recovery、
  checkpoint、加密等 API v2 扩展；缺少断电保护，不能用于本框架 v2.0 正常就绪。
- **API_VERSION == 2**：API v1 全部符号与语义不变，另加第 5 节强制 WAL/fsync/恢复/可选 checkpoint；
  第 6 节存储加密仍为可选能力。只有真正实现 WAL/REDO-UNDO/恢复状态契约的 C++ 构建才报告 2。
- `ENGINE_VERSION` 是诊断字符串，不用于功能分支；不要从它推断能力。

### 3.2 API v2 新增模块属性

```python
API_VERSION: int                    # == 2
ENGINE_VERSION: str
CAPABILITIES: tuple[str, ...]       # 必须包含 "crash_recovery"；可选 "checkpoint"/"storage_encryption"
```

- `CAPABILITIES` 是小写能力名字符串元组。v2.0 **必须**包含 `"crash_recovery"`（API v2 的 WAL/fsync/
  REDO-UNDO 恢复契约）；可选 `"checkpoint"`（`Engine.checkpoint()` 可用）和
  `"storage_encryption"`（第 6 节）。Python 必须忽略不认识的未来名字，不得因出现新能力名而拒绝启动。
- API v2 若缺少合法 `CAPABILITIES`、或不是字符串元组、或缺少 `"crash_recovery"`，
  Python 启动失败/不可用（`recovery_failed` 或配置错误），不能把半实现 API v2 当作具备断电保护的 v2.0；
  不得以 Python 层定时快照、复制文件或“每次 commit 后手动刷盘”来补此缺。
- `API_VERSION == 1` 没有 `CAPABILITIES` 和 `Engine.is_encrypted`；Python 不得访问。
- Python 的 `encryption_bridge` 只有在 `API_VERSION == 2` 且能力包含 `"storage_encryption"` 时
  才调用带 `encryption_key` 的 `Engine.open`。要求透明存储加密但 Engine 不支持时启动失败/健康 503；
  未要求时可在具备 `crash_recovery` 的 API v2 上启动，`capabilities.storage_encryption=false`。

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

`API_VERSION == 2` 时 `Engine.open` 增加关键字参数 `encryption_key: bytes | None = None`，并增加
`recovery_status`、`is_encrypted` 只读属性；若 `CAPABILITIES` 含 `"checkpoint"` 还提供 `checkpoint()`
（第 5、6 节）。其余 API v1 方法的签名与语义保持完全相同；WAL/恢复语义见第 5 节。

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
`Engine.open` 的启动/打开错误，映射见第 6 节，不属于 SQLSTATE。

## 5. API v2 强制：WAL、fsync、恢复与 checkpoint

### 5.1 API v2 新增签名与恢复状态

```python
API_VERSION: int                         # == 2
CAPABILITIES: tuple[str, ...]            # 必须含 "crash_recovery"；可选 "checkpoint" / "storage_encryption"

class Engine:
    @staticmethod
    def open(data_dir: str, *, encryption_key: bytes | None = None) -> Engine: ...

    @property
    def recovery_status(self) -> str: ...   # "clean" 或 "recovered"；成功打开后只读

    @property
    def is_encrypted(self) -> bool: ...     # 未启用存储加密也必须有此属性（false）

    def checkpoint(self) -> None: ...       # 仅当 CAPABILITIES 含 "checkpoint" 时可用
```

- `Engine.open` 在返回前**自动完成启动恢复**（WAL 扫描、REDO/UNDO、页/索引一致性验证）。成功返回后
  `recovery_status` 只能是 `"clean"`（新库或上次干净关闭）或 `"recovered"`（存在需要恢复的 WAL 且恢复成功）；
  API 不把 `"recovery_failed"` 作为带 Engine 对象的状态返回。
- 恢复失败、WAL/日志损坏、页/索引校验失败、恢复 I/O 失败时 `Engine.open` 抛
  `HotpathError.code="IO_ERROR"` 或 `"INTERNAL_ERROR"`，**不返回 Engine**、释放目录排他锁；不截断/覆盖
  原始文件以便取证，不静默丢弃已提交记录。Python 记录 `recovery_failed` 并拒绝 v2 服务就绪。
- `DATA_DIR_IN_USE`、参数/加密打开错误仍按本文件既有规则处理；`recovery_status` 成功打开后恒可读，
  关闭后仍可读。API v1 没有这些属性。
- `checkpoint()` 仅在 `CAPABILITIES` 包含 `"checkpoint"` 时存在；Python 必须按能力检查后调用，不能在
  缺失时假定有该方法。`is_encrypted` 在 API v2 必须存在，未启用加密目录时为 `False`。

### 5.2 WAL、提交与 fsync 的强制规则

1. 所有表/索引/物理目录的修改必须经过活动 Engine 事务并产生可恢复的 WAL/undo-redo 记录。
   C++ 内部可选择 WAL 格式、页布局、redo/undo、影子页或等价方案，但必须满足本节外部语义。
2. `Engine.commit()` 只有在本次事务的 WAL 变更记录与提交记录已经写入持久介质并完成
   **fsync / Windows `FlushFileBuffers` / 等价持久化**后才可返回。不得仅写入 OS 缓存或用
   Python `fsync`、`flush`、定时快照代替；不得提供跳过 fsync 的“快速提交”参数。
3. WAL 顺序必须早于或同时保证相应数据页/索引页的持久化（write-ahead 规则）。使用组提交/批处理时，
   任何一个成功返回必须保证该事务及其之前所有已成功提交事务已经持久化；失败时不得报告成功。
4. `commit()` 写 WAL/fsync/发布提交记录失败：抛 `HotpathError`（`IO_ERROR` 或 `INTERNAL_ERROR`），
   Engine 进入终态关闭；提交结果未知，Python 不得自动重试 COMMIT，全部会话失效并映射 `INTERNAL_ERROR`。
5. `rollback()` 和未提交事务的修改在崩溃/强杀/断电后不得生效；已返回成功的 `commit()` 在随后任意时刻
   进程崩溃或断电后重开必须保留。`close()` 成功前应确保已提交数据持久化；关闭时存在未提交事务按其
   既有语义回滚/拒绝，不使其变成已提交数据。
6. `begin/commit/rollback/close` 的 API v1 错误后置条件（终态关闭、句柄失效、目录锁释放、只能重开）
   全部继续适用；WAL 不得把失败提交变成长时间未决的可写状态。

### 5.3 恢复完整性

- `Engine.open` 恢复流程必须：识别最后一个有效日志/提交边界，对已提交事务按序且**恰好一次**重放 REDO，
  对未提交/不完整事务执行 UNDO 或等价回滚；验证表、索引、RID/物理目录/物理签名与页校验。
- 崩溃时在任意语句/任意字节位置截断的尾部 WAL（torn write）：仅当能证明其不属于已完成提交时可丢弃/忽略
  尾片段；不能把已 fsync 提交标记的事务丢掉。日志/页校验和损坏属于恢复失败，不得重建为空库或忽略错误。
- 恢复必须幂等：恢复过程中再次崩溃后重开仍能得到相同已提交状态；重复 `commit()` 不得被重放两次。
  已提交行的 RID 在恢复后稳定；物理表/索引 ID 与 `list_table_ids/list_index_ids` 一致。
- 恢复只负责物理一致性，不执行 SQL/业务规则、不解析 Catalog JSON；Python 在 Engine 成功 open 后
  加载/校验 Catalog 并据此门控。若 Catalog 与物理对象不一致，按第 7 节停止服务，不自动猜测修复。
- 必须覆盖以下故障注入验收：COMMIT 成功返回后立即强杀进程、提交各阶段强杀、断电模拟、
  fsync 失败、WAL 尾部截断、WAL/页校验字节翻转、恢复中再次崩溃、checkpoint 中崩溃。
  恢复失败必须保持原目录可用于后续取证/恢复，且 `/health` 不为 200。

### 5.4 checkpoint（可选能力）

> 当前实现说明：API v2 采用全量快照原子提交：临时快照 `fsync`/`FlushFileBuffers` → 原子替换 →
> 目录同步；恢复时读取最后一份完整快照并清理未完成的临时快照。这是本契约允许的“影子页/等价方案”，
> 不是独立 WAL；`checkpoint()` 重写已提交快照，`crash_recovery` 声明的断电安全语义由该方案提供。

- 若声明 `"checkpoint"`，`Engine.checkpoint()` 必须刷新所有已提交脏页/索引/WAL、原子写入并 fsync
  持久化 checkpoint 元数据，之后才可安全截断/回收已被 checkpoint 覆盖的 WAL。崩溃发生在 checkpoint
  任意阶段都必须能在下次 open 恢复；只截断已确认持久且不再需要的日志。
- checkpoint 成功返回前完成持久化；失败抛 `IO_ERROR`/`INTERNAL_ERROR` 并使 Engine 终态关闭。
  Python 可在关闭/备份编排前尝试调用，但不是每笔 COMMIT 的必需步骤；未声明能力时不得调用，
  WAL 可持续增长并由恢复扫描处理，具体容量/性能由 C++ 说明。

### 5.5 备份/恢复编排与 Python 门控

- v2.0 基线采用 **Python 冷备编排**（框架 4.9）：获取执行权 → 回滚/关闭会话 → `Engine.close()` →
  仅复制已关闭且一致的 `data_dir`（含其 WAL/元数据）→ 重新 `Engine.open` 并校验；备份目录必须可通过
  `Engine.open` 恢复。不得在 Engine 打开/有活动事务时直接复制文件目录冒充一致热备。
- 恢复编排：停服 → 校验/替换完整数据目录 → `Engine.open` 自动恢复 → Catalog/物理一致性校验 →
  重新开放服务。恢复失败保持不可用，不以空库启动。
- API v2 **不要求** `Engine.backup(target)`/`Engine.restore(source)` 签名；未来若提供 C++ 热备/物理备份，
  必须另立能力名/版本并单独验收，不得混入 v2.0 的 `crash_recovery` 语义或谎报 `backup=true`。
- Python `RecoveryCoordinator` 必须：Engine 未 open/恢复失败/缺 `crash_recovery` 时 `ready=false`；
  `clean` 或 `recovered` 后仍需 Catalog 校验通过才允许 `/health` 200；`recovery_failed` 记录审计/日志并
  保持 503，不创建业务会话。

## 6. API v2 可选扩展：存储透明加密

### 6.1 可选能力与签名

```python
# API v2 模块始终有这些成员；仅当 CAPABILITIES 含 "storage_encryption" 才支持非空密钥。
# 不支持时 Python 不传密钥，is_encrypted 恒为 False。
```

- `data_dir` 仍是唯一位置参数；`encryption_key` 只能关键字传入，默认 `None` 与 API v1 `open(data_dir)` 相同。
- `is_encrypted` 只读 bool，Engine 成功打开后恒可读取，关闭后仍可读取；表示当前目录实例是否以加密模式打开。
- 仅当 `CAPABILITIES` 包含 `"storage_encryption"` 时允许传入非 `None` 的密钥；否则 Python 不传密钥，
  直接传密钥是无效配置（`INVALID_ARGUMENT`），不得把未加密目录当作加密目录。存储加密是可选能力：
  **不具备它仍可满足 v2.0**，只要 `crash_recovery` 等强制项为 true。
- `encryption_key` 必须是恰好 32 字节的 `bytes`（若实现额外支持更长密钥，必须单独文档化；v2.0 基线为 32）。
  长度/形态不符抛 `HotpathError.code="INVALID_ARGUMENT"`，不创建/修改目录；Python 在调用前校验并视为
  启动配置错误，不记录密钥。

### 6.2 打开/创建/重开状态

| 目录状态 | `encryption_key=None` | 提供正确 32 字节 `encryption_key` |
| --- | --- | --- |
| 不存在/空目录 | 创建明文目录，`is_encrypted=False` | 创建加密目录，`is_encrypted=True` |
| 已存在明文目录 | 正常打开，`is_encrypted=False` | `ENCRYPTION_STATE_MISMATCH`，不修改 |
| 已存在加密目录 | `ENCRYPTION_REQUIRED` | 正确密钥：`is_encrypted=True`；错误：`WRONG_ENCRYPTION_KEY`，不修改 |

打开失败必须不返回 Engine 对象、释放目录排他锁、不留下可被误认成功的半成品；`DATA_DIR_IN_USE` 仍独立
优先检查。加密目录的密钥/认证头校验在打开阶段完成，错误或截断/损坏的密文头/认证标签一律不能读出明文；
错误消息不得含密钥、明文或内部路径。同一加密目录正确密钥正常关闭后可重开，已提交表/行/索引/字典
均恢复；未提交事务按 v1 回滚；`close()` 幂等与锁释放规则不变。不得明文降级打开加密目录。

### 6.3 加密机密性/完整性要求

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

### 6.4 新增 `HotpathError.code` 与 Python 行为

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

## 7. 数据字典、版本迁移与一致性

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

## 8. Python v2 全量职责（除第 5 节 WAL/recovery 外不新增 C++ 存储方法）

以下 v2 功能全部由 Python 通过 API v2 保留的现有表/索引/排序调用完成；除第 5 节 WAL/fsync/恢复/
checkpoint 外，C++ 无需为这些逻辑功能新增方法：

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
- **备份编排**：v2.0 不要求 C++ `Engine.backup/restore` 方法；Python 冷备编排
  （关闭 Engine 后复制完整 data_dir，再重开）是基线，`capabilities.backup` 在编排可用时为 true。
  不直接复制打开中的 Engine 文件假装一致热备；未来新增 C++ 热备必须另立 API 版本/能力并单独验收。

**框架 v2.0 的 Python 服务必须使用 API_VERSION == 2 且 `CAPABILITIES` 含 `"crash_recovery"`。**
API v1 可以继续承载旧版 v1.4，但不能作为本框架 v2.0 的正常就绪后端（缺少 WAL/恢复）；Python 不得把
API v1 上的 `crash_recovery` 报成 true，也不得在缺少它时启动业务 HTTP 服务。存储加密仍可与
API v2 的 crash_recovery 能力无关地如实为 false。

## 9. 线程、GIL、生命周期与版本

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
  API v2 的存储接口对 API v1 向后兼容，但只有实现 WAL/fsync/REDO-UNDO/恢复状态契约的 C++ 才报告 2；
  仅仅实现存储加密而没有崩溃恢复的构建不得报告符合 v2.0 的 API v2。

## 10. 验收用例

### 10.1 API v1 存储基线（API v2 的强制基础，每项仍必须通过）

1. 模块符号/签名/属性、`API_VERSION==2`（基线方法与 API v1 相同）、`HotpathError.code/message`；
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
16. 数据字典与 DDL 同 Engine 事务、迁移/启动一致性、新库初始化判定（见第 7 节）；
17. 包括 `after_rid` 分页/`get_many`/新增类型等在内的测试不得回归。

### 10.2 API v2 断电保护/恢复（强制）与可选加密

1. **API 协商（强制）**：`API_VERSION==2`、`CAPABILITIES` 是含 `"crash_recovery"` 的字符串元组；
   API v1/缺少 `crash_recovery` 时 Python v2 服务必须启动失败/健康 503，不得报告 `crash_recovery=true`。
   `checkpoint`/`storage_encryption` 仅按能力可选。
2. **提交持久性**：`commit()` 返回成功后立即强杀进程（包括提交记录刚 fsync 前后各点）重开，表/索引/
   RID/字典及 DDL 全部保留；未提交事务在 commit 前强杀后重开不可见；重复重开幂等不重复修改。
3. **断电/故障注入**：WAL write/fsync、checkpoint、表/索引页写入各阶段强杀或模拟掉电；尾部 WAL
   截断/不完整记录可安全恢复；页/日志校验损坏、fsync 失败或恢复失败必须抛 `IO_ERROR`/`INTERNAL_ERROR`，
   不返回 Engine、不截断原目录、健康 503；恢复中再次崩溃仍可恢复。禁止跳过 fsync 的提交路径。
4. **恢复完整性**：多事务提交顺序、rollback/aborted、DDL create/drop、批量插入唯一冲突、索引前缀/范围、
   两种时间戳与 DECIMAL 数值等价在崩溃恢复后一致；`recovery_status` 为 `recovered`，干净关闭重开为
   `clean`；恢复失败绝不返回假 `clean`/空库。
5. **checkpoint**：声明能力时，checkpoint 前/中/后崩溃均恢复全部已提交；只有已持久化覆盖的 WAL 可回收；
   未声明能力时 Python 不调用且其缺失不影响 crash_recovery。checkpoint 失败后 Engine 终态关闭。
6. **Python 门控/备份**：open 成功后 catalog 校验通过才 health 200；`clean`/`recovered` 可见，
   recovery_failed 或缺少 crash_recovery 时 503；冷备关闭后复制、恢复后重开并校验 Catalog/物理对象一致；
   备份/恢复失败不可写半状态；Python 不得直接复制打开中的数据目录或定时快照冒充 WAL。
7. **可选加密协商**：`storage_encryption` 未声明时 Python 不传密钥且 health false 仍可正常 v2 服务；
   声明时正确密钥 → is_encrypted true/health true；无密钥/错密钥报 `ENCRYPTION_REQUIRED`/
   `WRONG_ENCRYPTION_KEY`；明文目录+密钥 `ENCRYPTION_STATE_MISMATCH`；密钥不进日志/错误。
8. **加密落盘/事务**：启用加密后全部文件（含 WAL、日志、临时、快照、索引、字典）无明文标记；
   密文/标签被篡改拒绝读取；加密模式下 CRUD/批量原子性/唯一冲突/回滚/提交/DDL/重启恢复全部通过；
   密钥错误/损坏不得打开为明文；commit/rollback 失败仍终态关闭。
9. **密钥边界**：主密钥重新包装（DEK 不变）不需要重开 Engine；无 `rekey()` 的 API v2 不能声称
   已完成 DEK 轮换；API v2 不得接受/忽略错误密钥后仍打开成功。

## 11. 明确不在 v2.0 C++ 接口范围

- SQL 词法/解析/绑定/优化/执行、表名/列名/用户名/角色/权限、视图/函数/触发器/序列/保存点逻辑；
- 行/列级加密函数、密钥名、KeyProvider、密码哈希、TLS、审计（Python 侧）；
- 页级/行级 savepoint、MVCC、并发事务、死锁检测、分布式事务；
- 页级热备/物理备份恢复/备份加密 API（v2.0 基线是 Python 冷备编排；未来另立 API 版本/能力）；
- WAL 内部格式、日志/页面布局与 checkpoint 算法实现细节由 C++ 内部决定，但必须满足第 5 节外部契约。
- 任何具体应用的业务表、业务规则或 PostgreSQL wire protocol。

若 C++ 未实现第 5 节的 API v2 强制 WAL/fsync/恢复契约，则该后端**不是**框架 v2.0 的合格引擎：
Python 应报告未就绪/启动失败，不能以 API v1 正常运行来冒充 v2.0，也不能用 Python 定时快照/复制文件
冒充 WAL/断电保护。存储透明加密仍为可选；不具备时 `storage_encryption=false` 仍可满足 v2.0。

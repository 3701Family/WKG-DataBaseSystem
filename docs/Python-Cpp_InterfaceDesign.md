# Python—C++ 接口设计（Python-first，数据库系统）

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v3.2（按 2026-12-22 修订关系模型更新；同步 HTTP 协议审查） |
| 编写日期 | 2026-12-22 |
| 定位 | 课程设计：Python 实现数据库系统主体，C++ 只提供高性能底层对象和算法 |
| SQL 方言 | 以 PostgreSQL 15/16 的常用语法、语义为参照，支持范围见第 2 节；不追求完整兼容 |
| C++ 扩展模块 | `db_hotpath`（pybind11，API v1） |
| 类型化存根 | [`interface/db_hotpath.pyi`](interface/db_hotpath.pyi) |
| 取代 | 本文取代此前按“C++ 内核 + Python 薄门面”写的 `academic_core` v1/v2 方案；旧存根已废止 |

**一句话边界：Python 负责数据库系统的框架、SQL、数据字典、事务流程和对外服务；C++ 只负责表记录存储、B+ 树索引、排序这些性能敏感部分。C++ 不解析 SQL、不认识表名、不管理会话，也不内置学生管理系统的任何业务规则。**

> **v3.1 修订说明。** 本版依据 2026-12-22 修订的《学业过程管理系统ER图_关系模型_合并版》重新核对：应用模型为 24 张全局基表加人员组织、教学资源、学业成绩、账号权限四个域的只读展示视图；姓名只在人员表，联系表覆盖负责、先修、选课记录等。它们仍是 Python 数据字典中的上层应用模式，不是 C++ 内置结构。对接口的影响只有：补充无时区时间戳类型及相应比较规则，并在 2.4 节记录新模型的类型/键/约束适配。C++ 的对象、方法及调用形状不变。

## 1. 职责边界与功能清单

```text
外部应用（另一团队）
        │ TCP 端口；Python 自定义协议
        ▼
Python 数据库系统
    网络服务 · 会话/连接 · SQL 解析/绑定/计划/执行调度
    数据字典 · 约束/视图等 SQL 语义 · 事务管理 · 结果编码
        │ 只调用 db_hotpath；传递整数 ID、带类型的行/键，不传 SQL
        ▼
C++ db_hotpath
    TableStore（记录读写） · BPlusTreeIndex（索引） · sort_indices（排序）
        │
        ▼
    数据目录与索引文件
```

### 1.1 Python 侧必须负责的内容

| 范围 | Python 侧功能 |
| --- | --- |
| 对外服务 | 监听端口、协议编解码、连接与会话、请求调度、错误返回、关闭 |
| SQL 前端 | 词法、语法、标识符大小写规则、字面量、`$n` 参数、绑定、类型检查、名称解析 |
| SQL 执行 | 投影、过滤、连接、聚合、分组、去重、排序调用、LIMIT/OFFSET、DML、DDL 等；按计划调用 `TableStore`/`BPlusTreeIndex`/`sort_indices` |
| 数据字典 | 表名与 `table_id`、列名/类型/可空性/默认值、约束、索引定义、视图定义等；持久化及启动加载 |
| 事务与调度 | SQL 标准事务语句 `START TRANSACTION`、`COMMIT`、`ROLLBACK` 的管理，何时调用底层 `begin/commit/rollback`，以及 Python 侧全局执行锁 |
| 数据库语义 | NOT NULL、CHECK、外键、主键/唯一约束（借助唯一索引）、类型/长度/精度检查、SQLSTATE |
| 应用边界 | 不硬编码学生管理系统表结构或业务规则；它们只是应用团队通过 SQL 建立的对象 |
| 结果 | 把 RID 找成行、把行组装为结果集、执行 PostgreSQL 风格的类型转换和输出格式 |

### 1.2 C++ `db_hotpath` 侧只负责的内容

1. `Engine`：打开/关闭数据目录，管理底层持久化事务边界。
2. `TableStore`：按 `table_id` 保存和读写带类型行，分配稳定 `RowId`。
3. `BPlusTreeIndex`：按 `index_id` 保存有序键到 `RowId` 的映射，提供唯一/非唯一索引操作。
4. `sort_indices`：对带类型键数组计算稳定排序后的下标排列，包括多键、升降序、NULL 次序和 top-N。

C++ 不负责：SQL 文本解析、表名/列名、数据字典、网络、会话、用户、权限、SQLSTATE、查询计划、连接/聚合算法、业务校验、数据字典持久化。C++ 也不接收 SQL 字符串。

### 1.3 总体实现约束

- 课程设计采用 **Python 侧单写者、全局串行执行**：Python 用一把引擎级锁包住整个数据库事务，因此 C++ 不需要实现 MVCC、行锁、死锁检测或并发的 B+ 树。并发客户端可以连接，数据库操作排队执行。
- C++ 的返回值只包含原生值对象、整数 ID 和 Python 已声明的类型；不向 Python 返回内部指针。
- 这是通用于任何应用的关系数据库底层，不允许出现“学生、教师、选课、成绩”等内置名称或规则。
- C++ 的性能实现属于存储和算法细节（页、槽、节点、缓冲、日志、落盘格式）；只要满足本文语义，内部格式自由。

## 2. PostgreSQL 方言与支持范围

本节约束 Python 的 SQL 层；C++ 接口只认识第 3 节的类型代码和键。

### 2.1 采用的 PostgreSQL 规则

- SQL 关键字不区分大小写；未加双引号的标识符折叠为小写，双引号中的标识符保留大小写，双引号内部用 `""` 转义。
- 字符串使用单引号，内部用 `''` 转义；注释支持 `--` 行注释和 `/* ... */` 块注释。
- Python 的底层执行接口一次只处理一条 SQL；客户端参数用 `$1`、`$2` 占位，类型由 SQL 层绑定。`?` 和 `TOP` 等非 PostgreSQL 写法不接受。
- 类型转换、比较、NULL 传播使用 PostgreSQL 风格语义；错误返回 PostgreSQL 风格的 SQLSTATE。
- 默认排序规则固定为 C/POSIX 字符串顺序（UTF-8 字节序）；不实现本地化 collation。这与 PostgreSQL 使用 `COLLATE "C"` 的效果一致。
- `ORDER BY` 的 NULL 默认位置与 PostgreSQL 相同：`ASC` 默认 `NULLS LAST`，`DESC` 默认 `NULLS FIRST`；显式 `NULLS FIRST/LAST` 优先。
- DML 支持 PostgreSQL 的 `RETURNING`；行数限制用 `LIMIT … OFFSET …`。
- 错误 SQLSTATE 例：`23505` 唯一约束冲突、`23502` NOT NULL、`23503` 外键、`23514` CHECK、`42601` 语法错误、`42703` 未定义列、`42P01` 未定义表、`22P02` 非法输入表示、`0A000` 未支持功能。SQLSTATE 由 Python 映射，不属于 `HotpathError`。

### 2.2 第一版支持的类型

| PostgreSQL 类型 | `db_hotpath` 的 `type_code` | Python 边界值 |
| --- | --- | --- |
| `BOOLEAN` | `BOOL` | `bool` |
| `SMALLINT`、`INTEGER`、`BIGINT` | `INT` | `int`，有符号 64 位；SQL 层按具体类型检查更小范围 |
| `NUMERIC(p,s)`、`DECIMAL(p,s)` | `DECIMAL` | `decimal.Decimal`，精确、有限值 |
| `TEXT`、`VARCHAR(n)` | `TEXT` | `str`（Unicode；长度由 SQL 层检查） |
| `DATE` | `DATE` | `datetime.date` |
| `TIMESTAMP WITH TIME ZONE` | `TIMESTAMP` | 带时区的 `datetime.datetime` |
| `TIMESTAMP WITHOUT TIME ZONE` | `TIMESTAMP_NTZ` | 不带时区的 `datetime.datetime` |
| `BYTEA` | `BYTES` | `bytes` |

- `C++` 不得用二进制浮点保存 `DECIMAL`；`Decimal` 不转成 `float`/`double`。`NaN`、`Infinity`、`sNaN` 不接受（`TYPE_ERROR`）。
- `TIMESTAMP` 必须是 timezone-aware 的 `datetime`，存储为绝对时刻并归一化到 UTC；比较按绝对时刻。它对应 PostgreSQL 的 `TIMESTAMP WITH TIME ZONE`/`TIMESTAMPTZ`。
- `TIMESTAMP_NTZ` 接受 `tzinfo is None` 的 naïve `datetime`，表示不带时区的墙上时间；不换算时区，直接保存和比较本地日期时间。它对应 PostgreSQL 的 `TIMESTAMP WITHOUT TIME ZONE`。新关系模型中的 `DATETIME` 字段（选课时间、退课时间、录入时间、修改时间、提交时间、成绩截止时间等）按此类型落地。
- 两个时间戳类型不能混用：把带时区的值传给 `TIMESTAMP_NTZ`，或把无时区值传给 `TIMESTAMP`，都必须抛 `TYPE_ERROR`，不能自行假设时区。
- `DATE` 只接受 `date`，不接受 `datetime`；`BOOL` 只接受 `bool`，不能把 Python 的 `True/False` 当作 `INT`；反过来也不能把整数当布尔。
- NULL 统一用 `None` 表示。

### 2.3 第一版 SQL 子集

Python 的 SQL 层至少实现以下 PostgreSQL 风格能力；不在清单内的语法或类型明确返回“不支持”，不能悄悄解释为别的方言。

- DDL：`CREATE TABLE`、`DROP TABLE`、`CREATE [UNIQUE] INDEX`、`DROP INDEX`；表定义支持列类型、`NOT NULL`、`DEFAULT`、`PRIMARY KEY`、`UNIQUE`、`CHECK`、`REFERENCES` 外键。第一版不要求 `ALTER TABLE`。
- 视图：`CREATE VIEW name AS SELECT ...`、`DROP VIEW name`；视图定义保存在 Python 数据字典，查询时展开为底层 SQL。第一版视图只读，不要求可更新视图。
- DML：`INSERT ... VALUES`（可多行）、`UPDATE ... SET ... WHERE`、`DELETE ... WHERE`，均支持 `RETURNING`。
- 查询：`SELECT` 列表和列别名、`WHERE`、`INNER/LEFT JOIN`、`DISTINCT`、`GROUP BY`、`HAVING`、`ORDER BY`（ASC/DESC、NULLS FIRST/LAST）、`LIMIT/OFFSET`、`COUNT/SUM/AVG/MIN/MAX`、基本算术和比较表达式、AND/OR/NOT、`IS [NOT] NULL`、`IN (…)`、简单子查询。
- 事务命令：SQL 标准的 `START TRANSACTION`、`COMMIT`、`ROLLBACK`；PostgreSQL 还接受 `BEGIN` 作为 `START TRANSACTION` 的别名。文档示例统一写标准语法，由 Python 的事务管理器处理，再调用 `Engine.begin/commit/rollback`。
- 时间函数：至少支持 `CURRENT_DATE`、`CURRENT_TIMESTAMP`（会话本地时间），用于列默认值；写入 `TIMESTAMP_NTZ` 时取无时区的当前本地墙上时间，写入 `TIMESTAMP` 时带时区。
- 列名按 PostgreSQL 规则解析；未加引号名字折叠为小写。`SERIAL`/`IDENTITY`、数组、JSON、区间、枚举、自定义函数/类型、窗口函数、递归 CTE、PL/pgSQL、存储过程、触发器和扩展不属于第一版。若课程任务书要求，再由 Python 侧另立功能设计，不修改本热路径接口。
- PostgreSQL 的线协议、`psql` 直连、完整 `pg_catalog` 不在目标内。Python 对外使用自己的简单协议，协议另行定义。

### 2.4 与 2026-12-22 修订关系模型的对齐

本节只记录“上层模型用了什么、Python 如何承接、是否改 C++ 接口”。它不把业务表硬编码进 `db_hotpath`。

| 新模型中的用法 | Python 侧承接 | 对 `db_hotpath` 的影响 |
| --- | --- | --- |
| 24 张全局基表只保留一套；`学生/教师/辅导员` 不再存姓名，姓名只在 `人员` | 表名、列名和视图定义只在 Python 数据字典中；四域“含姓名”的局部模式解释为 JOIN 人员后的只读视图，不创建重复基表 | 无；C++ 只按 `table_id` 和类型序列存行 |
| 大量 `VARCHAR` 自然主键（如学号、工号、课程编码），以及复合主键/唯一键（如 `先修(课程编码, 先修课程编码)`、`负责(辅导员工号, 班级编码, 任职开始日期)`） | SQL 层按 `TEXT` 存入；唯一性使用对应的多列 `BPlusTreeIndex`，键为按列顺序组成的元组；`PRIMARY KEY` 额外负责非空和唯一 | 使用现有 `key_types` 元组和 `BPlusTreeIndex`；无需新对象。SQL 表主键与 C++ 的整数 `RowId` 相互独立，C++ 表的 `table_id` 仍由 Python 分配 |
| 同一个业务实体可有多条历史关系（负责同一班级多段任职）、先修双外键、选课记录多项复合唯一约束 | 数据字典记录列顺序、唯一键和索引；DML 时按现有“表操作 + 各索引操作”维护 | 无 API 改动；`NULL` 键、复合键和前缀查找已有规则 |
| 注册申请的申请账号、审核账号、角色分别引用用户账号或角色；审核账号可空；审核人不得等于申请人 | 外键、自引用、空值语义与跨列 CHECK 都由 Python 的绑定/执行层校验；必要时使用唯一索引 | C++ 不识别“申请/审核”业务含义；可空 FK 不进入唯一索引键时直接存 `None` |
| 大量 CHECK：学制/学分/容量/座位数/总教学周数 > 0；分数 0～100；评分 1～5；星期 1～7；节次 > 0；起周 ≤ 止周；状态与时间/审核字段一致等 | SQL 层解析 CHECK 表达式并在插入/更新时校验，不满足映射为 `23514`；文本状态用 `TEXT` + CHECK，不依赖 PostgreSQL ENUM | 无；C++ 只对列做类型和长度/精度层的 `TYPE_ERROR` |
| `成绩截止时间`、`选课时间`、`退课时间`、`录入时间`、`修改时间`、`提交时间` 等无时区时间 | PostgreSQL 方言使用 `TIMESTAMP WITHOUT TIME ZONE`，绑定到 `TIMESTAMP_NTZ`；比较不做时区换算；`当前时间` 由 Python 的 `CURRENT_TIMESTAMP` 逻辑提供 | 新增 `TIMESTAMP_NTZ` 类型代码与自然时间比较；接口方法不变 |
| `学制/年级/容量/座位数` 等原逻辑模型中的 `TINYINT/SMALLINT` 数值 | 在 PostgreSQL 方言下以 `SMALLINT/INTEGER` 表达并加非负 CHECK；统一映射到 C++ `INT`，64 位范围，SQL 层校验业务范围 | 无；沿用现有 `INT` |
| `专业名称、班级、角色名称、权限(资源,操作)` 等唯一性；`用户账号.人员编号` 等 1:1 约束 | Python 数据字典保存唯一键；各唯一键建立一个 `unique=True` 的 B+ 树索引；`NULL` 唯一语义沿用 PostgreSQL | 无新接口，沿用唯一索引的 NULL 规则 |
| 同一教室或教师在同一星期、节次、周段冲突；模型说明“由应用层事务或触发器校验” | 第一版由 Python 的串行事务执行检查（全局执行锁覆盖 `START TRANSACTION…COMMIT`），不声明 PL/pgSQL 触发器支持；以后如加触发器，也先由 Python 调度 | 无；`db_hotpath` 不新增触发器解析/执行接口 |

说明：应用团队资料中的 MySQL 8 示例 DDL 只用于表达关系模型，**不是本数据库的 SQL 方言**；落到本系统时按上面映射使用 PostgreSQL 类型和语法。视图本身只在 Python 展开，C++ 不存视图定义，也不会因为视图查询而重复创建基表。

## 3. 类型、行、键与比较规则

### 3.1 Python 边界类型

`TypeCode` 是上表的八个大写字符串；`Scalar` 是 `None | bool | int | Decimal | str | bytes | date | datetime`；`Row` 是 `tuple[Scalar, ...]`；`Key` 也是 `tuple[Scalar, ...]`。位置固定，不能使用字典。

- 存入某列的非空值必须与列的 `type_code` 完全匹配：`INT` 为 64 位有符号整数；`DECIMAL` 为有限 `Decimal`；`TEXT` 为 `str`；`DATE` 为 `date` 且不是 `datetime`；`TIMESTAMP` 为带时区 `datetime`；`TIMESTAMP_NTZ` 为无时区 `datetime`；`BYTES` 为 `bytes`；`BOOL` 为 `bool`。NULL 用 `None`，C++ 不做列的可空性判断，SQL 层负责 NOT NULL。
- 超出 int64、非有限 Decimal、类型不符、行长度不符均抛 `TYPE_ERROR`，且不能发生部分写入。
- 行的返回值为新的 Python 元组；不可变。C++ 不保留对传入 Python 容器的引用。

### 3.2 值的大小顺序（索引和排序共用）

同一列/键位置的比较按下表进行；不跨类型强转。

| `type_code` | 升序规则 |
| --- | --- |
| `BOOL` | `False < True` |
| `INT` | 数值升序 |
| `DECIMAL` | 精确数值升序 |
| `TEXT` | UTF-8 字节序（C/POSIX collation） |
| `DATE` | 日期时间顺序，早的在前 |
| `TIMESTAMP` | 按归一化后的绝对时刻先后 |
| `TIMESTAMP_NTZ` | 无时区的本地日期时间按日期、时间字段先后比较，不做时区换算 |
| `BYTES` | 无符号字节字典序 |
| NULL（仅排序或索引键允许时） | 按调用参数决定；索引内部统一排在所有非 NULL 值之后 |

`Key` 是多列组合：按第 0 个分量比较，相等再比较第 1 个，以此类推。比较必须不是 Python 回调逐元素完成的；C++ 用自身类型标签和对应比较器实现。`INT` 与 `DECIMAL`、`str` 与 `bytes` 等混合类型视为 `TYPE_ERROR`，SQL 层要用显式转换先统一类型。

## 4. Engine：生命周期与存储事务

接口签名见 [`db_hotpath.pyi`](interface/db_hotpath.pyi)。`db_hotpath` 是 C++ 扩展模块，`API_VERSION` 必须等于 `1`，`ENGINE_VERSION` 只用于诊断。

### 4.1 打开和关闭

- `Engine.open(data_dir)`：打开或创建目录，取得数据目录的排他所有权，加载已保存的物理表、索引与 RID 分配信息，返回就绪对象。目录不可用/损坏/被占用时抛 `HotpathError`。同一目录同时只能有一个打开的 `Engine`。
- `Engine.is_closed`：只读属性。`close()`：幂等；若有未提交事务先回滚，再关闭文件、释放目录锁，并使其全部 `TableStore`/`BPlusTreeIndex` 句柄失效。关闭后调用任何需要引擎的方法均抛 `CLOSED`（`close()` 本身可重复调用）。
- 正常关闭后重新打开时只保留成功 `commit()` 的结果；已 `rollback()` 的未提交数据、表和索引定义必须不存在，不能出现“表有了、页没写全”的半状态。**第一版不要求掉电/进程被强杀后的崩溃恢复**；若课程扩展要求，可在 C++ 内部增加日志/快照恢复，不改变本接口语义。

### 4.2 底层事务

Python 是事务流程的决策者，C++ 实现这些底层调用的原子落盘。**一个 Engine 同一时刻至多一个活动事务。**

| 方法 | 语义 |
| --- | --- |
| `begin()` | 开启底层写事务。已有活动事务时抛 `TRANSACTION_ALREADY_ACTIVE`。 |
| `commit()` | 把本事务对表、索引和物理表/索引目录的全部修改原子地持久化，然后结束事务。成功返回后重开数据目录必须能恢复这些修改。提交失败不得让 Python 误以为成功；事务不能只提交一部分。 |
| `rollback()` | 撤销本事务的全部表、索引和物理目录修改，回到事务开始前的已提交状态，然后结束事务。`Engine` 关闭时也执行此语义。 |
| `in_transaction` | 是否处于活动事务。 |

- 读取方法（`TableStore.get/scan/count`、`BPlusTreeIndex.lookup/prefix_lookup/range`）可在事务外或事务内调用。事务外读取最后一次已提交状态；事务内读取“本事务未提交的修改 + 已提交基底”，即自己写的行和索引条目立即可见。
- 所有写方法（表的 `insert`/`insert_many`/`update`/`delete`、索引的 `insert`/`insert_many`/`delete`）以及物理目录变更（`create_table`、`drop_table`、`create_index`、`drop_index`）必须在活动事务中调用，否则抛 `NO_ACTIVE_TRANSACTION`。`open_table`/`open_index` 是只读句柄操作，事务内外都可用。
- `commit()`/`rollback()` 在无活动事务时抛 `NO_ACTIVE_TRANSACTION`。回滚后的表和索引恢复原内容，已提交的对象继续可用；本事务中新建随后回滚的对象句柄关闭，随后被删除后回滚的对象必须重新 `open_*` 才能取得新句柄。
- 除提交/回滚和关闭引起的事务结束外，校验类错误（如 `TYPE_ERROR`、`UNIQUE_VIOLATION`）不自动结束底层事务；由 Python 决定是否 `rollback()`。`insert_many`/index `insert_many` 失败必须保证该次调用不留下部分修改。
- C++ 不实现 SQL 级的 `aborted` 状态、保存点或嵌套事务；这些由 Python 的事务状态机管理。
- Python 必须用一把引擎级锁包住从 `begin` 到 `commit/rollback` 的整个事务，并保证任何单个 `Engine` 方法不与其他方法并发。C++ 对象不需要线程安全。多个网络连接可以存在，但数据库调用按这把锁串行化。
- 事务是物理提交边界。Python 可在里面进行 DDL/DML/索引维护；数据字典的更新、SQL 回滚规则和用户可见隔离均由 Python 决定。

### 4.3 表与索引的创建、打开和删除

| 方法 | 语义 |
| --- | --- |
| `create_table(table_id, column_types)` | 在当前事务中创建物理表，返回该表的 `TableStore`。`table_id` 是 Python 数据字典分配的正整数；`column_types` 是非空序列，每项为 `TypeCode`。ID 已存在抛 `ALREADY_EXISTS`。 |
| `open_table(table_id, column_types)` | 打开已存在（已提交或本事务新建）的物理表，返回 `TableStore`。表不存在抛 `NOT_FOUND`；传入的列类型与持久化的物理表定义不符抛 `SCHEMA_MISMATCH`。 |
| `drop_table(table_id)` | 在当前事务中删除物理表及其全部行。表不存在抛 `NOT_FOUND`。必须由 Python 先关闭该表句柄并先删除依赖索引；C++ 不自动删除索引。成功调用后旧 `TableStore` 句柄失效（`CLOSED`），即使之后回滚也不会复活，必须重新 `open_table`。 |
| `create_index(index_id, key_types, unique=False)` | 在当前事务中创建空 B+ 树索引。`index_id` 为 Python 分配的正整数；`key_types` 是非空类型序列；`unique` 表示唯一索引。ID 已存在抛 `ALREADY_EXISTS`。 |
| `open_index(index_id, key_types, unique=False)` | 打开持久化索引；不存在抛 `NOT_FOUND`；`key_types` 或 `unique` 与持久化定义不同抛 `SCHEMA_MISMATCH`。 |
| `drop_index(index_id)` | 在当前事务中删除索引，返回无值；不存在抛 `NOT_FOUND`。旧索引句柄立即失效，回滚也不复活。 |

- `table_id` 和 `index_id` 是两个独立的正整数命名空间，可以与对方重复。ID 由 Python 数据字典分配；C++ 不保存表名、索引名或列名。
- C++ 为表持久化一份最小的**物理签名**（列类型序列）并为索引持久化 `key_types`、`unique`，用于 `open_*` 校验；这不是逻辑数据字典。名称、可空性、默认值、约束、视图等只在 Python 中。
- 索引不绑定表，也不自动维护。Python 对每一行插入、更新、删除负责同步所有相关索引；没有索引或不需要索引时直接用表扫描。这种显式维护换来简单、可预测的底层接口。
- 所有由 `create_*` 返回的句柄都在当前事务提交后继续有效；若事务回滚，新建对象的句柄变为关闭。`Engine.close()` 后所有句柄失效。

## 5. TableStore：行存储

`TableStore` 是某张物理表的句柄；同一进程可对同一张表调用多次 `open_table` 得到多个句柄，它们指向同一份表状态。表的写入仍必须在活动事务中。只读属性：`table_id`、`column_types`（按创建时的顺序返回元组）、`is_closed`。

| 方法 | 输入与行为 | 返回值与错误 |
| --- | --- | --- |
| `insert(row)` | 校验列数、每列类型后插入一行 | 返回新 `RowId`（正整数）；失败抛 `TYPE_ERROR` 等，不插入 |
| `insert_many(rows)` | 按顺序批量插入；全部成功或全部不生效（对本次调用原子） | 返回按输入顺序排列的 `RowId` 元组；空序列返回空元组 |
| `get(rid)` | 按 RID 查当前事务可见的行 | 找到返回 `Row`，不存在返回 `None`；非法 RID 抛 `INVALID_ARGUMENT` |
| `update(rid, row)` | 用完整新行替换该 RID 的整行；校验列数/类型 | 更新成功返回 `True`；RID 不存在返回 `False`；不自动更新索引 |
| `delete(rid)` | 删除该 RID 的行 | 存在并删除返回 `True`，不存在返回 `False`；不自动从索引删条目 |
| `scan(*, limit=None)` | 返回当前事务可见的全部行快照，按 `RowId` 升序；`limit` 为非负整数时只取前 `limit` 行，`None` 表示全部 | `tuple[tuple[int, Row], ...]`；每项是 `(rid, row)`；这是物化结果，不保持游标 |
| `count()` | 当前事务可见行数 | 非负整数 |
| `close()` | 幂等关闭此句柄，不影响表的数据或其它句柄 | 无返回值；之后此句柄抛 `CLOSED` |

补充约定：

- `RowId` 是 C++ 分配的有符号 64 位正整数，在当前表存在期间不复用，跨提交/回滚/重开保持稳定。删除后再插入得到新 RID。绝不能把 RID 当成业务主键；它只是物理行定位符。
- 允许把 `None` 写入任何支持的列，除非 SQL 层已经用 NOT NULL 拒绝。C++ 只做类型/长度/arity 检查，不判断业务约束。
- 行和键输入、输出均为 Python 元组；行长度严格等于列数。`scan`、`get` 返回的元组和行是副本，后续修改不会影响存储。
- `scan(limit=0)` 返回空元组；负 `limit` 抛 `INVALID_ARGUMENT`。`scan` 和 `get` 读到的内容包含当前未提交事务的写入。
- 更新一行不会改变其 RID。若行内容导致唯一索引冲突，C++ 的索引插入/检查报错，Python 负责回滚或撤销整条 SQL。
- 表句柄 `close()` 不删表。`drop_table` 后才失效。`drop_table` 前 Python 必须先把依赖索引删掉。

## 6. BPlusTreeIndex：有序索引

`BPlusTreeIndex` 是某个物理索引的句柄，保存“键元组 → RID 集合”。它不保存整行、不校验 RID 对应的行是否存在，也不自动跟随表写入更新。键的列数、类型由创建时的 `key_types` 决定；所有键按第 3.2 节的规则**升序**、**非 NULL 值在前、NULL 值在后**排列，相等键内按 RID 升序。第一版不支持倒序索引；倒序排序由 `sort_indices` 完成。

只读属性：`index_id`、`key_types`（元组）、`unique`、`is_closed`。

| 方法 | 输入与行为 | 返回值与错误 |
| --- | --- | --- |
| `insert(key, rid)` | 键长度/类型必须匹配；`rid` 为正整数 | 无返回值。唯一索引冲突抛 `UNIQUE_VIOLATION` 且不修改；同一 `(key, rid)` 已存在视为幂等成功，不产生重复条目 |
| `insert_many(entries)` | `entries` 是 `(key, rid)` 的序列；全部成功或全部不生效（就本次调用而言） | 无返回值；任一唯一冲突/类型错误则整批不修改；空序列无操作 |
| `delete(key, rid)` | 删除完全相同的键和 RID | 找到并删除返回 `True`，不存在返回 `False` |
| `lookup(key)` | 精确查找完整键（NULL 也按值相等处理） | 返回所有匹配 RID，按 RID 升序组成元组；无匹配返回空元组 |
| `prefix_lookup(prefix)` | 前缀长度 1 到 `len(key_types)`；匹配键的前若干个分量等于 prefix，后列任意 | 返回匹配 RID，按完整键升序、RID 升序；非法前缀长度/类型抛 `TYPE_ERROR`/`INVALID_ARGUMENT` |
| `range(low=None, high=None, *, low_inclusive=True, high_inclusive=False)` | 按键的全序返回区间；`low`/`high` 可为完整 `Key`，`None` 表示该侧无界；包含性由两个布尔参数指定 | 返回匹配 RID，顺序同上；low > high 或边界逻辑为空时返回空元组 |
| `close()` | 幂等关闭句柄，不影响索引数据；句柄关闭后操作抛 `CLOSED` | 无返回值 |

补充约定：

- `unique=True` 时，对“所有分量都非 NULL 的完整键”只允许一个 RID；冲突必须在插入前完整检查，失败不能留下半插节点。**唯一索引含 NULL 的规则按 PostgreSQL 默认**：键中任一分量为 NULL 时，不与其他含 NULL 的键视为重复，因此可有多条 NULL 键；完全相同的 `(key, rid)` 仍幂等。非唯一索引允许任意多 RID 共享同一个键。
- `range` 的 `low`、`high` 是完整键元组；`None` 是整个参数缺省（无界），而 `(None,)` 是“键值为 NULL”的一列键，两者不同。复合键按元组字典序逐分量比较；NULL 分量按本接口规定的全序排在非 NULL 后。范围端点的 NULL 参与排序而不是未知真值。
- `range` 默认左闭右开，适合 Python 区间；SQL 层要 `BETWEEN` 时传 `low_inclusive=True, high_inclusive=True`。`prefix_lookup` 是复合索引常用的左前缀扫描，不要求 Python 自己计算后继键。
- 插入/删除必须是原子操作，失败后树结构、唯一性和已存在条目都不变；唯一冲突时不得改变索引。索引重建由 Python 清空旧索引（`drop_index` + `create_index`）后批量插入，或使用新 ID 重建。
- 索引通过 Engine 的事务持久化；`commit()` 后重开必须恢复条目与顺序。表删除不级联删除索引，Python 必须先 `drop_index`。索引键里包含 `None` 的规则见上；`lookup((None,))` 查找的是 NULL 键，不是“任意值”。

## 7. sort_indices：排序算法

```python
sort_indices(keys: Sequence[Key], fields: Sequence[SortField], *, limit: int | None = None) -> tuple[int, ...]
```

模块级纯函数，不依赖 `Engine`，不修改输入。

- `keys` 的每一项是一个等长 `Key` 元组；`fields` 的每项是 `SortField(descending=False, nulls_first=None)`，长度必须等于键列数。`fields` 第 i 项控制键的第 i 个分量。
- `SortField.descending` 为真表示降序。`SortField.nulls_first` 为 `None` 时使用 PostgreSQL 默认：`ASC` → NULL 在最后；`DESC` → NULL 在最前。显式 `True/False` 覆盖默认。NULL 与非 NULL 不论方向都以该规则分组，组内非 NULL 按方向排序。
- 排序稳定：完全并列的两个键保持它们在 `keys` 中的相对顺序。稳定的规则是确定性排序，SQL 不因并列顺序获得额外保证。
- 返回的是输入下标（`0..len(keys)-1`）的排列，Python 用它选择或重排原始行。无匹配返回空元组；`limit=0` 返回空元组；`limit` 为 `None` 返回全部下标；`limit` 为正整数时只返回排序后的前 `limit` 个下标。负 `limit` 抛 `INVALID_ARGUMENT`。
- 每个键分量在非 NULL 值上必须同类；不同类型（如 `INT` 与 `DECIMAL`）抛 `TYPE_ERROR`，由 SQL 层先做显式转换。一个分量全是 `None` 时视为相等。不同行的键元组长度不一致、`fields` 长度不一致均抛 `INVALID_ARGUMENT`。
- 比较规则与第 3.2 节相同：`BOOL`、64 位 `INT`、精确 `DECIMAL`、C collation 的 `TEXT`、`DATE`、归一化的带时区 `TIMESTAMP`、无时区 `TIMESTAMP_NTZ`、`BYTES`。不能用 Python 的 `sorted` 或 Python 比较回调替代 C++ 内层循环。
- 要求 C++ 使用原生比较器，避免逐比较跨越 pybind11；对 `limit` 明显小于 `n` 的情况应使用部分排序/堆选择（目标 `O(n log k)`），而不是先排全部再切片。不得把 O(n log n) 之外的可避免 Python 工作放回 Python。

## 8. 错误契约与 SQLSTATE

C++ 所有接口失败统一抛 `db_hotpath.HotpathError`。`HotpathError.code` 是稳定字符串，`message` 是供开发/日志使用的诊断文本；Python 不解析 `message` 来分支，而是根据 `code`（以及自己的 SQL 上下文）映射 SQLSTATE 和用户提示。C++ 不返回 SQLSTATE。

| `code` | 触发条件 |
| --- | --- |
| `INVALID_ARGUMENT` | ID 非正、`limit` 为负、列/键类型序列为空、函数参数形态不合法等 |
| `TYPE_ERROR` | 行/键长度不对，值不符合列/键类型，整数越界，非有限 Decimal，TIME/DATE 类型错误，排序键混合类型等 |
| `ALREADY_EXISTS` | `create_table`/`create_index` 的 ID 已存在 |
| `NOT_FOUND` | `open_*`/`drop_*` 指向不存在的对象 |
| `SCHEMA_MISMATCH` | `open_table` 的列类型或 `open_index` 的键类型/`unique` 与持久化物理定义不符 |
| `UNIQUE_VIOLATION` | 唯一索引插入或批量插入出现完整非 NULL 键重复 |
| `NO_ACTIVE_TRANSACTION` | 没有活动事务时执行写方法、DDL 或 commit/rollback |
| `TRANSACTION_ALREADY_ACTIVE` | 已有活动事务时再次 `begin()` |
| `CLOSED` | Engine 已关闭或 TableStore/BPlusTreeIndex 句柄已关闭/失效 |
| `IO_ERROR` | 文件、页、日志读写或落盘失败 |
| `RESOURCE_EXHAUSTED` | 分配内存/文件空间等资源失败 |
| `INTERNAL_ERROR` | 不应发生的内部错误；Python 只向客户端返回通用内部错误 |

- 校验错误不得留下任何部分修改；唯一冲突、类型错误后索引/表仍等于调用前。`insert_many` 和 `BPlusTreeIndex.insert_many` 的“本次调用原子”在表上仍受更大事务的 `rollback` 保护。
- `Engine.open` 的所有失败（目录不可用、损坏、占用）也必须是 `HotpathError`，不能抛裸的 `std::exception` 文本。Python 的 `TypeError`（参数 Python 类型不对）是程序错误，不算数据库错误；`HotpathError` 用于值层面的可诊断错误。
- Python 侧示例映射：`UNIQUE_VIOLATION`→`23505`，`TYPE_ERROR`→`22P02`/`42804`（按上下文），`NOT_FOUND`→`42P01`/`42703`，`RESOURCE_EXHAUSTED`→`53200`，其他底层 I/O/内部错误→`58030`/`XX000` 或通用内部错误。映射由 Python 负责。

## 9. 线程、GIL、生命周期与版本

- **Engine/TableStore/BPlusTreeIndex 不是线程安全对象。** Python 用引擎级 `RLock` 把所有表、索引和事务方法调用串行化，并在整个 `begin...commit/rollback` 期间持锁。C++ 不需要锁管理、MVCC 或并发 B+ 树。只读查询也在同一把锁下进行；第一版不承诺并发事务调度。
- **`sort_indices` 是纯函数**，只读入参与局部内存，可以由 Python 在不同线程并发调用；C++ 实现必须线程安全（不访问 Engine 全局可变状态）。
- 重计算和可能阻塞的调用（`sort_indices`、批量插入、扫描、commit/rollback、打开/恢复）必须在 C++ 中释放 GIL，再执行原生循环和 I/O；返回前重新取得 GIL。转换参数/结果时持有 GIL。C++ 不得在 GIL 被释放时调用 Python、持有 `py::object` 或回调 Python。
- 行、键、排序结果在返回前复制为 Python 对象；C++ 不存储对 Python 对象的引用。`Engine` 持有的底层状态必须比它的所有 `TableStore`/`BPlusTreeIndex` 句柄长寿；Python 应在退出前按 `句柄.close()` → `Engine.close()` 顺序释放。
- `TableStore.close()`/`BPlusTreeIndex.close()` 只关闭句柄，不删除数据。`Engine.close()` 关闭全部句柄；丢弃句柄不能替代显式关闭。`drop_*` 使其旧句柄立即 `CLOSED`；回滚也不会重新激活旧句柄。
- API 版本：模块 `db_hotpath`，`API_VERSION == 1`。Python 在导入时校验。删除/改名、改动参数/返回语义或错误码含义必须递增 `API_VERSION`；纯内部优化不需要。
- C++ 内部可使用页式存储、槽目录、写时复制、undo/redo 或简化快照等实现事务和持久化，接口不规定文件格式；但必须满足第 4 节可观察的持久性、回滚和重开语义。

## 10. Python 侧实现责任与数据字典

### 10.1 数据字典由 Python 持有

每张表至少记录：`table_id`、SQL 表名、列名和属性（类型、长度/精度、可空、默认值）、主键/唯一约束、外键、CHECK、索引定义和 `index_id`。每个索引记录：`index_id`、所属 `table_id`、键列、是否唯一。视图和应用账号也由 Python 保存；触发器不属于第一版范围，如以后课程要求再另立设计。C++ 只收到 `table_id`、`index_id`、类型代码序列、`unique` 和实际行/键。

Python 自己的数据字典可以用 JSON 等简单格式持久化，并保证自己的写入原子性；C++ 只持久化行/索引数据和检查物理签名所需的最小元数据。Python 在启动时先读数据字典，再对每个表/索引调用 `open_table`/`open_index`；若数据字典存在而物理对象缺失，应报告一致性错误并按初始化策略处理。数据字典中行的类型必须与 C++ 打开时传入的类型一致。

DDL 的协调规则由 Python 负责：验证、分配 ID、在一个底层事务内调用 `create_table`/`create_index`，并在元数据落稳后提交；失败则回滚底层事务并恢复字典。删表前先删其索引、关闭句柄。C++ 的 `create/drop` 是物理动作；Python 必须处理两者之间的一致提交和重启恢复。

### 10.2 Python 端执行流程

1. **SQL 前端**：按 PostgreSQL 子集解析，标识符折叠规则，参数 `$n`，绑定类型；未支持语法返回 `0A000` 或语法错误。
2. **计划**：单表过滤/投影在 Python 中执行；等值/范围条件有索引时调用 `lookup/prefix_lookup/range` 取 RID，再用 `TableStore.get` 取行；排序和 top-N 调用 `sort_indices`；连接、分组、聚合等暂在 Python 中完成，若以后成为瓶颈可另立增量接口，不得改变本接口语义。
3. **执行与事务**：Python 事务管理器在用户执行 `START TRANSACTION` 或隐式语句事务时取全局锁、调用 `Engine.begin()`，执行各 SQL 和索引维护，成功后 `commit()`，异常/回滚时 `rollback()`。SQL 的 `aborted` 状态、保存点语义和自动提交策略属于 Python 层，不要求 C++ 识别。
4. **约束与索引维护**：NOT NULL/CHECK/外键/类型长度等在 Python 校验；PRIMARY KEY/UNIQUE 通过 `unique` B+ 树索引由 C++ 检查。插入/更新/删除时 Python 对每个相关索引调用对应方法；唯一冲突后必须让整个 SQL 语句（及按 SQL 规则整个事务）回滚，不能留下表写入或部分索引条目。`insert_many` 的调用级原子不代替外层事务回滚。
5. **查询结果**：RID 还原为行、列别名、类型和 NULL 序列化由 Python 负责；`RETURNING`、聚合、`LIMIT/OFFSET` 使用 Python 结果编码，与 C++ 无关。
6. **外部服务**：网络协议、会话、连接管理、异常映射、资源限制、关闭流程都由 Python 实现。对外协议不在本接口内。

## 11. 验收用例（C++ 先按这些自测，再与 Python 联调）

| 编号 | 场景 | 通过条件 |
| --- | --- | --- |
| H-01 | 模块与签名 | `API_VERSION==1`；`db_hotpath` 暴露 `.pyi` 的全部类、属性和函数；`HotpathError.code/message` 可读；错误为 `HotpathError` 而非裸异常 |
| H-02 | 打开与独占 | 新目录可 `Engine.open`；同目录第二个打开失败；`close` 后可重开；未关句柄操作抛 `CLOSED` |
| H-03 | 事务与持久化 | `begin` 后插入，`rollback` 后消失；`commit` 后正常关闭并重开仍在；未提交内容在正常关闭时被回滚且重开不存在；不要求模拟掉电恢复 |
| H-04 | 表操作 | 插入返回正整数 RID，RID 在提交/重开/更新后稳定且不复用；`get/update/delete/scan/count` 行为与第 5 节一致；事务内读到自己写入；`scan(limit)` 按 RID 升序 |
| H-05 | 类型与批量 | 八种类型及 NULL 往返无精度损失；错误行整体拒绝；`insert_many` 中任一行类型错误时全部不插入；空序列正确 |
| H-06 | 表重开与模式 | `open_table` 类型签名一致才成功；不一致 `SCHEMA_MISMATCH`；不存在 `NOT_FOUND`；drop 后正确关闭句柄 |
| H-07 | 索引基本 | 唯一/非唯一插入、幂等重复 `(key,rid)`、删除不存在返回假、重开恢复；结果按 key 升序、NULL 最后、RID 升序 |
| H-08 | 唯一与 NULL | 唯一索引相同非 NULL 键冲突且不修改，含 NULL 键的重复按 PostgreSQL 默认允许；批量冲突整批不生效 |
| H-09 | 范围与前缀 | `lookup`、复合键 `prefix_lookup`、`range` 的闭开端点、空范围、含 NULL 键、`None` 无界与 `(None,)` 键可区分；结果顺序正确 |
| H-10 | 排序语义 | 多键升降序、NULLS 默认/显式、稳定并列、空键、全 NULL 列、`limit=0/k` 正确；不同方向不影响 NULL 分组规则 |
| H-11 | 排序错误与性能 | 类型混用/长度错误抛 `TYPE_ERROR`/`INVALID_ARGUMENT`；大输入或小 limit 用 C++ 原生比较，行为正确且 GIL 释放 |
| H-12 | 事务与索引原子性 | 表插入+索引插入后回滚，两者都恢复；索引唯一冲突时整次 `insert_many` 不改变；DDL create/drop 在 rollback 后不残留 |
| H-13 | 串行/GIL/生命周期 | Python 不必在 C++ 上做线程同步；重计算期间 GIL 释放；`sort_indices` 可从不同线程并发；结果对象独立、关闭后不悬空 |
| H-14 | 两种时间戳 | `TIMESTAMP` 保存带时区绝对时刻并按 UTC 比较；`TIMESTAMP_NTZ` 只接受无时区 `datetime`，按本地墙上时间比较，往返不丢微秒；把 aware 传入 `TIMESTAMP_NTZ` 或把 naïve 传入 `TIMESTAMP` 都抛 `TYPE_ERROR`；按时间排序的 NULL 规则正确 |

Python 联调验收另需覆盖：SQL 解析和 PostgreSQL 方言规则、数据字典加载、约束到 SQLSTATE 的映射、查询结果正确性、网络会话和事务异常回滚。应用团队的学生表、选课规则等不在本接口验收内，除非他们明确要求作为上层 SQL 负载。

## 12. 本版明确不做和后续增量

- C++ 不实现 SQL 解析/计划/执行器、会话、认证、权限、数据字典、SQLSTATE、通用约束执行或网络协议；这些由 Python 层负责。触发器属于第一版范围外；若以后增加，也不把触发器执行下放到 C++ 热路径接口。
- C++ 第一版不实现并发事务、MVCC、死锁检测、保存点、备份恢复管理接口、查询优化器、临时表/游标或分布式功能。并发由 Python 全局锁串行化。
- B+ 树第一版固定升序、NULLS LAST，支持唯一/非唯一、前缀与区间；不要求倒序索引或自定义 collation。缓存大小、页大小、树节点顺序、写盘格式由 C++ 决定。
- `sort_indices` 第一版只排序调用方已在内存中提供的键数组；外部归并排序、连接/聚合算子、哈希表等如果后续成为性能热点，可按相同风格增量增加，不破坏 API v1。
- 接口变更先改 `.pyi` 和本文再改实现；不得让 C++ 同学按旧 `academic_core` v1/v2 文档开工。

# Python—C++ 接口设计（框架 v2.0）

| 项目 | 内容 |
| --- | --- |
| 文档版本 | v2.0（框架 v2.0 契约） |
| 编写日期 | 2026-12-22 |
| 定位 | 框架 v2.0 的 Python 端与 `db_hotpath` 扩展边界；先冻结接口，再实现 |
| 基线契约 | [Python-Cpp_InterfaceDesign.md](Python-Cpp_InterfaceDesign.md) v3.3；其 API v1 的类型、行、键、事务、错误和线程规则继续有效 |
| 类型化存根 | 基线见 [db_hotpath.pyi](interface/db_hotpath.pyi)；API v2 增量见第 3 节 |
| 配套协议 | [Communication-Protocol-v2.md](Communication-Protocol-v2.md) |

本文不重复基线文档的 API v1 签名与行为。除本文明确新增的 API v2 可选扩展外，
Python 框架 v2.0 对 `db_hotpath` 的调用必须保持 API v1 的形状和语义。

**边界结论：** v2.0 的保存点、ALTER TABLE 重建、序列、视图、触发器、函数、用户/角色/授权、
系统目录、会话参数、认证、列级加密、TLS 和列级密钥管理都在 Python 侧实现。
C++ 唯一需要新增的可选能力是**带认证的存储透明加密**；它通过 API v2 的版本/能力协商暴露，
不得影响 API v1 的既有行为和文件语义。C++ 不解析 SQL、表名、用户名、权限、触发器、函数或密钥名。

## 1. API 版本与能力协商

### 1.1 基线（所有 Python v2 实例必须兼容）

- 接受的 `db_hotpath.API_VERSION` 为 **1 或 2**；其它值在 Python 导入/启动阶段失败，不尝试降级。
- `API_VERSION == 1` 与基线文档 v3.3（`db_hotpath.pyi`）完全一致，API v1 的
  `Engine`、`TableStore`、`BPlusTreeIndex`、`sort_indices`、类型代码、错误码和线程约束不变。
- Python v2 的 Storage Gateway 是唯一 `import db_hotpath` 的模块；其他 Python 模块只看到
  Python 包装对象，不得接触原生句柄或 `HotpathError`。
- v2.0 不新增任何类型的存储 `TypeCode`；仍是 `BOOL/INT/DECIMAL/TEXT/DATE/TIMESTAMP/TIMESTAMP_NTZ/BYTES`
  八种。列级密文使用已有 `BYTES`/`TEXT` 列保存。

### 1.2 API v2 可选扩展（存储透明加密）

`API_VERSION == 2` 表示“API v1 全集 + 本文第 3 节的存储加密扩展”。仅当 C++ 扩展实现了加密能力时
才把模块版本声明为 2；当前未实现的 API v1 扩展继续报告 1。

API v2 模块新增：

```python
API_VERSION: int                    # == 2
ENGINE_VERSION: str                 # 诊断用途，格式由 C++ 决定
CAPABILITIES: tuple[str, ...]       # 必须包含 "storage_encryption"；可含未来新增能力名

class Engine:
    @staticmethod
    def open(data_dir: str, *, encryption_key: bytes | None = None) -> Engine: ...

    @property
    def is_encrypted(self) -> bool: ...
```

- `CAPABILITIES` 是稳定的小写能力名字符串元组。当前只定义 `"storage_encryption"`；
  Python 必须忽略不认识的未来能力名，不能仅因出现新名称就拒绝启动。
- 若 `API_VERSION == 2` 但没有合法 `CAPABILITIES`（不是字符串元组或缺少 `"storage_encryption"`），
  Python 启动失败，不能把半实现的 API v2 当成可用加密。
- `Engine.open` 的 `data_dir` 仍是唯一位置参数；`encryption_key` 只能作为关键字传入。
  `encryption_key=None`（缺省）与 API v1 的 `Engine.open(data_dir)` 语义相同。
- `Engine.is_encrypted` 只读、返回 `bool`；在 Engine 成功打开后恒可读取，关闭后也可读取。
  它表示**当前数据目录实例是否以加密模式打开**，不是算法诊断。
- `API_VERSION == 1` 时不存在 `Engine.is_encrypted` 和 `CAPABILITIES`，Python 不得访问；其启动路径
  与基线完全一致。

如果部署配置要求或期望透明存储加密，而当前 `db_hotpath` 是 API v1（不支持），
Python 必须在启动阶段拒绝该配置并保持 `/health` 503，不得悄悄以明文打开。
如果未要求透明存储加密，API v1 下正常启动，`/api/v2/health.capabilities.storage_encryption=false`。
API v2 但没有用密钥打开明文目录时，该能力同样为 `false`；用 API v2 的 `encryption_key` 成功打开
加密目录时为 `true`。API v2 未传密钥打开新建空目录时按普通明文目录处理，`is_encrypted=false`。

## 2. 存储加密扩展的精确语义（仅 API v2）

### 2.1 打开/创建/重开

`encryption_key` 必须是长度恰为 **32 字节** 的 `bytes`（或实现另外明确文档化的更强密钥长度）；
其它 Python 类型由 pybind11 的普通参数转换错误处理，长度不符抛 `HotpathError.code="INVALID_ARGUMENT"`
且不创建/修改数据目录。Python 侧在调用前校验长度，并把错误当作启动配置错误，不能泄漏密钥内容。

`Engine.open(data_dir, *, encryption_key=key)` 的状态规则：

| 目录状态 | `encryption_key=None` | 提供 32 字节 `encryption_key` |
| --- | --- | --- |
| 不存在或空目录 | 创建普通明文目录，`is_encrypted=false` | 创建加密目录，`is_encrypted=true` |
| 已存在的明文目录 | 正常打开，`is_encrypted=false` | `HotpathError.code="ENCRYPTION_STATE_MISMATCH"`，不修改文件 |
| 已存在的加密目录 | `HotpathError.code="ENCRYPTION_REQUIRED"` | 密钥正确则打开，`is_encrypted=true`；错误则 `WRONG_ENCRYPTION_KEY`，不修改文件 |

上述打开失败必须：不留下半打开的 Engine、释放目录排他锁、不产生可被误认为成功的新文件；
失败不返回 Engine 对象，因此不存在“终态关闭的 Engine”需要调用方关闭。仍遵守
`DATA_DIR_IN_USE`（已被另一打开的 Engine 占用）优先/独立检查。

- 加密目录的密钥校验必须在打开阶段完成；错误密钥、截断/损坏的加密头、认证标签失败一律报
  `WRONG_ENCRYPTION_KEY`（或已有 `INTERNAL_ERROR` 用于已认证但内部损坏的情况），不能泄露密钥、明文或内部路径。
- 同一加密目录用正确密钥正常关闭后可重开，已提交的表、行、索引、物理签名、字典表数据均可恢复；
  未提交事务仍按 v1 语义回滚。`close()` 后的排他锁释放和幂等性不变。
- 不得提供“先以明文打开、忘记密钥就在后台降级”的路径。数据一旦以密钥创建，之后无密钥/错误密钥只能失败。
- C++ API v2 的加密算法、密钥派生/随机数、页/快照/WAL 内部格式由 C++ 自行决定；对外契约只要求：
  1. 静态落盘的 Engine 数据必须机密（无法从快照、索引文件、日志、临时文件或备份文件中直接读取行/键/字典明文）；
  2. 必须使用带认证的加密（认证标签校验失败必须拒绝打开/读取），不能使用无认证或 ECB 类确定性模式；
     每次写入使用不可预测的 nonce/IV，相同明文不得在落盘文件中直接重复出现；
  3. 不把 `encryption_key` 或其可逆副本写入 `data_dir`、错误消息、审计或日志；内存中的密钥副本在不再需要时
     尽力清零。密钥本身的保管、加密封装、解密后交给 Engine 的职责在 Python KeyProvider；
  4. `commit()`/`rollback()` 的原子持久性、索引与表一致性、`sort_indices` 行为、API v1 的返回值/异常类型均不改变；
  5. 不得把密钥或加密能力语义暴露给 `sort_indices`、`TableStore`、`BPlusTreeIndex` 的公开类型/签名
     （它们看到的仍是原生行、键和 RID）。
- API v2 不新增 `Engine.rekey()`、按表/列加密、备份/恢复加密或密钥轮换方法。
  数据密钥（DEK）不变时，Python 可以用 KeyProvider 重新包装/轮换主密钥（信封加密在 Python/密钥存储完成）；
  真正更换 DEK 需要通过未来版本接口或逻辑导出/重新加密流程，不属于 v2.0。

### 2.2 API v2 新增的 `HotpathError.code`

| code | 触发 |
| --- | --- |
| `ENCRYPTION_REQUIRED` | 数据目录已加密，但 `encryption_key` 为 `None`/未提供 |
| `WRONG_ENCRYPTION_KEY` | 提供了错误的 32 字节密钥，或加密头/认证标签校验失败 |
| `ENCRYPTION_STATE_MISMATCH` | 对已存在的明文目录提供了加密密钥（不会隐式转换） |

这些是 `Engine.open` 的启动/打开错误，不是 SQLSTATE，也不得映射为 `SQL_ERROR`：
Python 让服务启动失败（或尚未开放端口），`/health` 返回 503 `SERVICE_UNAVAILABLE`；
错误消息和响应不能包含密钥/明文。`INVALID_ARGUMENT`（密钥长度/形态错误）同样是配置错误。
已打开 Engine 的 v1 终态关闭规则不变：只有 `IO_ERROR`、`INTERNAL_ERROR`、`CLOSED` 等运行时故障
导致终态关闭和全部会话失效。

## 3. API v2 增量签名（等价 Python 类型契约）

```python
API_VERSION: int                       # 仅 API v2 时为 2
ENGINE_VERSION: str
CAPABILITIES: tuple[str, ...]          # API v2；包含 "storage_encryption"

class Engine:
    @staticmethod
    def open(data_dir: str, *, encryption_key: bytes | None = None) -> Engine: ...
    @property
    def is_encrypted(self) -> bool: ...
```

`Engine` 的 `close/is_closed/in_transaction/begin/commit/rollback/create_table/open_table/drop_table/
create_index/open_index/drop_index/list_table_ids/list_index_ids`，以及 `TableStore`、
`BPlusTreeIndex`、`sort_indices` 的全部方法和属性均保持基线 v3.3 不变。
API v2 的 C++ 实现必须继续在 `commit`/`rollback`/`close` 失败后满足终态关闭后置条件；
加密读写失败也不能留下部分页面或可用的半开 Engine。

## 4. 完全由 Python 负责、无需 C++ 接口变化的功能

以下模块/语义由 Python 通过现有 API v1 的表/索引/排序调用完成；C++ 不认识这些逻辑对象：

- **保存点**：`SAVEPOINT`、`ROLLBACK TO SAVEPOINT`、`RELEASE SAVEPOINT` 的保存点栈与行/索引前镜像
  UndoLog 全在 Python；C++ 不提供页级 savepoint。失败后 Python 负责通过既有 `update/delete`/
  索引操作恢复前镜像，或让事务进入 `aborted`。活动保存点期间的 DDL 限制见 HTTP 协议 v2 第 7.2 节。
- **ALTER TABLE**：Python 在同一个 Engine 事务中分配新 table_id/index_id、建新表/新索引、扫描并转换数据、
  重建索引、关闭并 drop 旧对象、更新保留字典表；C++ 只看到已有的 create/open/drop/scan/insert 调用。
- **序列**：`CREATE SEQUENCE`、`SERIAL`/`IDENTITY`、`nextval/currval` 的计数状态和原子递增由 Python
  Catalog/SequenceManager 维护并通过字典行事务持久化；C++ 不实现 sequence 对象。
- **视图、函数、触发器和受限过程**：解析、绑定、展开、权限检查、触发器调度和过程执行都在 Python；
  触发器产生的 DML 仍通过 `TableStore`/`BPlusTreeIndex` 执行。C++ 不知道触发器、函数、用户名或角色。
- **Catalog v2 / 系统目录**：schema、user、role、grant、sequence、trigger、function、view 等元数据
  以普通行存放在 Engine 的保留 `table_id`（字典表）中；`information_schema` 风格只读视图由 Python
  从 Catalog 派生。C++ 不解析字典行里的 JSON/逻辑名称。
- **权限、认证、密码哈希、TLS、审计脱敏、列级加密**：全部 Python 侧；C++ 只存传入的值、键、
  行和 RID。列级加密在 Python 函数层产生 `BYTES`/`TEXT` 密文后再写入普通列，C++ 不做加密也不持有列密钥。
- **列级排序/索引**：对密文列的排序、范围查找和唯一约束按密文字节语义工作；Python 不向 C++
  发送明文或密钥。需要明文语义时按 HTTP 协议 v2 第 8 节由应用设计额外摘要列。
- **备份编排**：v2.0 不新增 C++ 备份/恢复方法，也不宣称页级备份能力；`/api/v2/health` 的
  `backup` 默认为 `false`。若未来 C++ 增加备份接口，必须另立 API 版本/能力并在 C++/Python 双方验收；
  不得在 Python 中直接复制打开中的 Engine 文件来假装一致备份。

API v1 仍可被 Python v2 使用：以上功能全在 Python 层完成，只有**透明存储加密**要求 API v2 扩展。
因此 Python v2 必须通过能力协商决定，不得硬编码要求 `API_VERSION == 2`，也不能在 API v1 上报告
`storage_encryption=true`。

## 5. 数据字典、版本迁移与一致性

- v2.0 继续使用 Engine 保留 `table_id=1` 的普通表保存数据字典；C++ 仍只按普通 `TEXT/INT/...` 行读写。
  多出的用户、角色、GRANT、序列、触发器、函数、schema 等只是 Python 字典中的元数据，不改变 C++ 表签名。
- 字典包含 `CatalogVersion=2`。启动时若读到 v1 字典，Python 必须在**同一个 Engine 事务**中完成
  v1→v2 迁移（保留原 table/index ID、数据和物理签名）再提交；迁移失败回滚并保持服务未就绪。
  迁移过程 C++ 不需要新方法，只作为事务内的普通表/索引操作。
- 若物理表/索引与字典缺失、签名不符、版本未知或保留表损坏，沿用 v1 的一致性错误流程：
  停止服务并报告错误，不重建覆盖、不猜测修复；加密目录额外遵守第 2 节的密钥/目录状态检查。
- `list_table_ids`/`list_index_ids`、`DATA_DIR_IN_USE`、目录排他锁和重开一致性规则保持 v1 不变。

## 6. 错误、线程与生命周期（补充）

- API v1 的错误映射表不变：`UNIQUE_VIOLATION→23505`、`TYPE_ERROR→22P02/42804/22003` 按 SQL 上下文、
  `NOT_FOUND→42P01/42703`、`RESOURCE_EXHAUSTED→53200`（仅 Engine 仍可用时为 SQL 错误）；
  `IO_ERROR`/`INTERNAL_ERROR`/`CLOSED` 或任何使 Engine 终态关闭的失败仍走 `INTERNAL_ERROR` 和全部会话失效。
- API v2 的打开加密错误（第 2.2 节）只发生在 `Engine.open`，不走 SQLSTATE；运行期的加密 IO/认证标签错误
  使 Engine 按 v1 规则终态关闭，Python 映射为 `INTERNAL_ERROR`，全部会话失效、`/health` 503。
- 线程规则不变：Engine/TableStore/BPlusTreeIndex 非线程安全；Python 用 EngineGateway 短 `RLock`
  串行化每一次原生调用，ExecutionGate 管理跨 HTTP 请求的逻辑执行权；不跨请求长期持有线程锁。
  `sort_indices` 仍是纯函数，可在不同线程并发调用并释放 GIL；加密不改变其输入/输出契约。
- 生命周期不变：Python 先 `handle.close()` 再 `Engine.close()`；API v2 关闭时同样保证文件锁释放、
  句柄失效和未提交事务回滚，不因加密而保留后台线程/密钥句柄。

## 7. API v2 验收用例（C++ 实现加密扩展时）

API v1 的全部基线验收用例继续通过。新增 API v2 至少验证：

1. **API 协商**：API v1 模块无 `CAPABILITIES`/`is_encrypted` 也能被 Python v2 正常使用；
   API v2 模块 `API_VERSION==2`、`CAPABILITIES` 包含 `"storage_encryption"`。
2. **新建加密**：空目录 + 正确 32 字节密钥 → `is_encrypted=True`；建表、插入、提交、关闭重开
   不需额外参数之外的变化即可读回全部行/索引；`Engine.open(dir)` 无密钥报 `ENCRYPTION_REQUIRED`。
3. **错误密钥/状态**：加密目录 + 错误密钥报 `WRONG_ENCRYPTION_KEY` 且不修改/不暴露数据；
   明文目录 + 密钥报 `ENCRYPTION_STATE_MISMATCH`；错误长度/非 bytes 报 `INVALID_ARGUMENT`；
   所有失败后目录锁已释放，可用正确参数重新打开。
4. **落盘机密性**：加密目录关闭后，扫描其中全部文件（含快照、索引、日志/临时文件、字典表载荷），
   不应出现明显写入的唯一文本/数字标记；改动密文任一字节能被认证检测并拒绝/失败，不能读出错误明文。
5. **事务语义**：加密模式下 `insert_many`/索引唯一冲突/回滚/提交/终态关闭的原子性、
   位置查找、范围、前缀、DECIMAL 数值等价和两种时间戳语义全部与 API v1 一致。
6. **Python 启动映射**：API v1 + 未要求加密 → `/api/v2/health.capabilities.storage_encryption=false` 且可服务；
   API v1 + 要求加密 → 启动失败/health 503；API v2 + 正确密钥打开 → 能力 true；
   API v2 + 明文打开 → 能力 false；密钥不进入日志/错误/审计。
7. **密钥轮换边界**：主密钥重新包装不改变 Engine 看到的 DEK 时无需重开加密目录；
   没有 `rekey()` 的 API v2 不能伪装数据密钥轮换已完成。

## 8. 明确不在 v2.0 C++ 接口范围内

- SQL 解析/绑定/优化/执行、表名/列名/用户名、视图、触发器和函数过程执行；
- 页级/行级 savepoint、MVCC、并发事务、死锁检测、分布式事务；
- WAL/崩溃恢复、页级备份/恢复、备份加密 API（未来另立 API 版本/能力）；
- 行/列级加密函数、密钥名与密钥策略（列级加密在 Python，存储透明加密在 C++ API v2）；
- 任何业务表、学生/教师等具体应用语义，或 PostgreSQL wire protocol。

如果 C++ 未实现第 3 节的可选扩展，框架 v2.0 仍可仅依赖 API v1 的全部基线能力运行；
这时 `storage_encryption` 必须如实为 `false`，不能把 OS/卷加密或列级加密冒充透明存储加密。

# WKG-DataBaseSystem

一个普通的数据库系统。WKG-DataBaseSystem 是一个 **Python 数据库系统**：对外
服务与协议、会话、SQL 解析/绑定/计划/执行、数据字典、事务流程和结果编码都由
Python 侧负责。

`db_hotpath` 是本项目使用的 C++ 原生扩展（当前实现 API v2，并保留 API v1
基线），承担性能敏感的底层存储与算法：带类型行存储、B+ 树复合键索引、原生
多键排序，以及 v2 的 WAL/fsync/崩溃恢复与可选存储透明加密。C++ 不解析 SQL，
不管理表名、数据字典、会话或业务规则。

相关文档：

- [Python—C++ 接口设计](docs/Python-Cpp_InterfaceDesign.md)
- [db_hotpath 类型存根](docs/interface/db_hotpath.pyi)
- [HTTP-JSON 通讯协议](docs/Communication-Protocol.md)
- [HTTP-JSON 通讯协议 v2.0](docs/Communication-Protocol-v2.md)
- [Python—C++ 接口设计 v2.0](docs/Python-Cpp_InterfaceDesign-v2.md)
- [Python 端服务架构 v2.0（含 WAL/断电保护与恢复要求）](docs/Python-Service-Architecture-v2.md)

## 项目结构

```text
src/
  python/
    db_service/  Python 数据库服务主体（HTTP、会话、SQL、字典、事务、执行器）
    db_cli/     独立 HTTP 命令行客户端
  cpp/         C++ 热路径扩展 db_hotpath，仅实现底层存储与算法
    core/
    sorting/
    index/
    storage/
    bindings/
tests/
  python/
    db_hotpath/  Python 侧 db_hotpath 接口契约、边界与对拍测试
    db_service/  Python 数据库服务单元测试与端到端协议测试
    db_cli/      命令行客户端输入、格式化与交互集成测试
  cpp/
    db_hotpath/  C++ 原生测试（CTest）
docs/          接口设计与通讯协议
CMakeLists.txt  仅用于构建 C++ 热路径扩展
```

测试按“语言 → 模块”划分。其他 Python 侧模块的测试放在各自的
`tests/python/<module>/` 下，不与 `db_hotpath` 混放。

C++ 构建目录应放在仓库外（例如 `../.build-hotpath`）。Python 发布用的 `build/`
文件夹位于仓库根目录并且已被 `.gitignore` 忽略；不要提交其中的生成文件。

## Python 数据库服务

Python 主体位于 `src/python/db_service`。启动前需要让 Python 能导入已构建的
`db_hotpath` 扩展，并把 `src/python` 加入模块搜索路径：

```powershell
$env:PYTHONPATH = "$PWD\src\python;$(Resolve-Path ..\.build-hotpath\Release)"
python -m db_service --host 127.0.0.1 --port 12224 --data-dir D:\db-data\wkg
```

默认端口为 `12224`，接口根路径为 `/api/v1`。源码方式未传入 `--data-dir` 时，
默认使用当前工作目录下的 `data/`。资源上限可通过
`--max-request-bytes`、`--max-rows`、`--default-max-rows` 配置，实际生效值以
`GET /api/v1/health` 返回的 `limits` 为准。数据目录应放在仓库外的持久位置。

## v2.0 服务

当前 v2.0 使用 `db_hotpath` API v2；缺少 `crash_recovery` 的旧扩展不能作为 v2.0 服务启动。
默认协议根路径为 `/api/v2`，`/api/v1` 仅在显式 `--enable-v1-legacy` 时兼容启用。
首次初始化数据库必须提供初始管理员（不会生成默认口令）：

```powershell
$env:PYTHONPATH = "$PWD\src\python;$(Resolve-Path ..\.build-hotpath\Release)"
python -m db_service --host 127.0.0.1 --port 12224 --data-dir D:\db-data\wkg `
  --bootstrap-admin admin --bootstrap-admin-password 'change-this-password'
```

也可用环境变量 `WKGDB_BOOTSTRAP_ADMIN`、`WKGDB_BOOTSTRAP_ADMIN_PASSWORD`。
`GET /api/v2/health` 返回 `protocol_version=2`、`recovery_status`（`clean`/`recovered`）和按实现
如实填写的 `capabilities`；当前已支持 `information_schema` 只读系统目录和列级 SELECT/UPDATE 权限，
未实现的 ALTER TABLE、函数、触发器、备份等能力如实报告 `false`。

## Python 命令行客户端

独立的 HTTP 客户端位于 `src/python/db_cli`，不直接访问数据库文件或 `db_hotpath`：

```powershell
$env:PYTHONPATH = "$PWD\src\python"
python -m db_cli --host 127.0.0.1 --port 12224
python -m db_cli --host 127.0.0.1 --port 12224 -c "SELECT 1;"
python -m db_cli --host 127.0.0.1 --port 12224 --protocol v2 `
  --username admin --password 'change-this-password'
```

提供 `--username/--password` 时自动使用 `/api/v2` 认证会话；也可用
`WKGDB_USERNAME`/`WKGDB_PASSWORD` 环境变量。`--legacy-v1` 仅供 v1.4 兼容模式。

交互模式支持多行 SQL（按顶层 `;` 结束）、`\?`、`\conninfo`、`\q`，提示符会随
`tx_state` 变为 `wkg=>`、`wkg=*>`、`wkg=!>`。标准输入被重定向时按管道模式逐条
执行，遇到错误返回非零退出码；也可以使用 `-c/--command` 执行一次性命令。

## Windows 发布程序

仓库根目录的 `build/`（已被 `.gitignore` 忽略）本身是可整体放进 release 的
完整程序目录，内含：

```text
build/
  wkgdb-server.exe     # 双击启动 HTTP 服务，默认监听 127.0.0.1:12224
  wkgdb-cli.exe        # 双击打开独立交互客户端，连接上面的服务
  _internal/           # Python 运行时、库与 db_hotpath 扩展
```

打包后的 server 在未指定 `--data-dir` 时默认使用
`%LOCALAPPDATA%\WKG-DataBaseSystem\data`，不会把可变数据写进程序目录或临时解包
目录；CLI 默认连接 `127.0.0.1:12224`，也可用 `--host`、`--port` 指定地址。

## 安全说明

当前 v1 是明文实现，尚未提供任何加密能力：

- HTTP/JSON 连接为明文，没有 TLS；
- `hotpath.snapshot` 等本地存储文件不加密，数据字典也是 Engine 内的明文 JSON 行；
- 没有用户名/口令、令牌或 GRANT/REVOKE 权限控制，`session_id` 只是随机会话标识。

因此服务只应部署在本机或受保护的可信网络内；敏感环境需要自行使用系统级磁盘加密、
HTTPS 反向代理和网络隔离。落盘加密与账号权限属于尚未实现的新增需求。

## C++ 热路径扩展（db_hotpath）

以下内容只涉及 `db_hotpath` 原生扩展的开发，不是整个 Python 数据库系统的启动
或安装入口。扩展构建依赖支持 C++20 的 MSVC、CMake、Python 3.9+（含开发头）
以及 vcpkg 安装的 pybind11。以当前机器为例：

```powershell
cmake -S . -B ../.build-hotpath -G "Visual Studio 18 2026" -A x64 `
  -DCMAKE_PREFIX_PATH="D:/Development/vcpkg/installed/x64-windows" `
  -DPython_EXECUTABLE="C:/Python314/python.exe"
cmake --build ../.build-hotpath --config Release --parallel
```

当前扩展的 `API_VERSION` 为 `2`，`CAPABILITIES` 包含 `"crash_recovery"` 与
`"storage_encryption"`：

- `crash_recovery`：提交前写入带校验的 WAL 并完成 fsync/`FlushFileBuffers`，启动时
  自动恢复并报告 `recovery_status`（`clean`/`recovered`）；尾部不完整帧可丢弃，
  校验损坏的 WAL 会拒绝打开。
- `storage_encryption`：`Engine.open(..., encryption_key=<32 字节>)` 使用
  AES-256-GCM 对 WAL 落盘数据做透明认证加密，并校验错误密钥、目录状态和密文篡改。
- 当前版本未声明 `"checkpoint"` 能力，WAL 持续追加并由启动恢复扫描。

当前 `db_hotpath` 的 Python 绑定契约测试位于 `tests/python/db_hotpath`，可这样运行：

```powershell
$env:PYTHONPATH = (Resolve-Path ../.build-hotpath/Release)
python -m pytest tests/python/db_hotpath -q
```

运行全部 Python 测试时使用 `python -m pytest tests/python -q`。

`tests/cpp/db_hotpath` 中的原生 C++ 测试由 CMake 的 `BUILD_TESTING` 选项构建，
可用 CTest 单独运行：

```powershell
ctest --test-dir ../.build-hotpath -C Release --output-on-failure
```

测试默认使用系统临时目录；可用环境变量 `DB_HOTPATH_TEST_ROOT` 指定测试数据库
目录的父目录。构建产物和 pytest 缓存不提交。

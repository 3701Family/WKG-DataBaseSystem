# WKG-DataBaseSystem

一个普通的数据库系统。本仓库的 `db_hotpath` 扩展（API v1）提供 C++ 热路径：
带类型行存储、B+ 树复合键索引和原生多键排序。接口契约见
[`docs/Python-Cpp_InterfaceDesign.md`](docs/Python-Cpp_InterfaceDesign.md) 与
[`docs/interface/db_hotpath.pyi`](docs/interface/db_hotpath.pyi)。

## 源码结构

```text
CMakeLists.txt
src/
  cpp/
    core/       错误类型、八种标量、精确 DECIMAL 与日期时间比较
    sorting/    原生多键稳定排序及小堆 top-N
    index/      B+ 树节点、分裂/借位/合并、范围与前缀查询
    storage/    Engine 事务、目录锁、原子快照、TableStore、索引状态
    bindings/   pybind11 绑定、Python 值与错误转换（C++）
  python/       Python 数据库框架代码（当前为预留目录）
tests/
  cpp/          C++ 原生测试（当前为预留目录）
  python/       pytest 契约、边界与随机对拍测试
```

构建目录应放在仓库外（例如 `../.build-hotpath`），不要把生成文件写入源码目录。

## 构建

依赖：支持 C++20 的 MSVC、CMake、Python 3.9+（含开发头）以及 vcpkg 安装的
pybind11。以当前机器为例：

```powershell
cmake -S . -B ../.build-hotpath -G "Visual Studio 18 2026" -A x64 `
  -DCMAKE_PREFIX_PATH="D:/Development/vcpkg/installed/x64-windows" `
  -DPython_EXECUTABLE="C:/Python314/python.exe"
cmake --build ../.build-hotpath --config Release --parallel
```

## 测试

```powershell
$env:PYTHONPATH = (Resolve-Path ../.build-hotpath/Release)
python -m pytest tests/python -q
```

测试默认使用系统临时目录；可用环境变量 `DB_HOTPATH_TEST_ROOT` 指定测试数据库
目录的父目录。C++ 源码位于 `src/cpp`、Python 源码位于 `src/python`，测试按语言
分别位于 `tests/cpp`、`tests/python`；构建产物和 pytest 缓存不提交。

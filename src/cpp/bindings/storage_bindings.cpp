#include "bindings/storage_bindings.hpp"

#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <cstdint>
#include <cstring>
#include <memory>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#include "core/errors.hpp"
#include "bindings/python_convert.hpp"
#include "storage/engine.hpp"
#include "storage/index_store.hpp"
#include "storage/table.hpp"

namespace db_hotpath::bindings {
namespace py = pybind11;

namespace {

py::tuple type_codes_to_tuple(const std::vector<TypeCode>& types) {
    py::tuple result(types.size());
    for (std::size_t i = 0; i < types.size(); ++i) {
        result[i] = py::str(type_code_name(types[i]));
    }
    return result;
}

py::tuple ids_to_tuple(const std::vector<std::int64_t>& ids) {
    py::tuple result(ids.size());
    for (std::size_t i = 0; i < ids.size(); ++i) {
        result[i] = py::int_(ids[i]);
    }
    return result;
}

std::shared_ptr<Engine> python_engine_open(py::str path_object,
                                           py::object encryption_key_object) {
    Py_ssize_t length = 0;
    const char* data = PyUnicode_AsUTF8AndSize(path_object.ptr(), &length);
    if (data == nullptr) {
        PyErr_Clear();
        fail("INVALID_ARGUMENT", "data_dir must be valid UTF-8 text");
    }
    std::string path(data, static_cast<std::size_t>(length));
    if (path.find('\0') != std::string::npos) {
        fail("INVALID_ARGUMENT", "data_dir must not contain NUL characters");
    }
    std::optional<SecretKey> key;
    if (!encryption_key_object.is_none()) {
        if (!PyBytes_Check(encryption_key_object.ptr())) {
            fail("INVALID_ARGUMENT",
                 "encryption_key must be exactly 32 bytes of bytes");
        }
        char* key_data = nullptr;
        Py_ssize_t key_length = 0;
        if (PyBytes_AsStringAndSize(encryption_key_object.ptr(), &key_data,
                                    &key_length) != 0) {
            PyErr_Clear();
            fail("INVALID_ARGUMENT", "encryption_key is not valid bytes");
        }
        if (key_length !=
            static_cast<Py_ssize_t>(kEncryptionKeyBytes)) {
            fail("INVALID_ARGUMENT",
                 "encryption_key must be exactly 32 bytes of bytes");
        }
        key.emplace(SecretKey::from_bytes(
            reinterpret_cast<const std::uint8_t*>(key_data)));
    }
    std::shared_ptr<Engine> engine;
    try {
        py::gil_scoped_release release;
        engine = Engine::open(path, key.has_value() ? &*key : nullptr);
    } catch (...) {
        if (key.has_value()) {
            key->clear();
        }
        throw;
    }
    if (key.has_value()) {
        key->clear();
    }
    return engine;
}

void bind_engine(py::module_& module) {
    py::class_<Engine, std::shared_ptr<Engine>>(
        module, "Engine", "Native storage engine with transactional persistence")
        .def_static("open", &python_engine_open, py::arg("data_dir"),
                    py::kw_only(), py::arg("encryption_key") = py::none(),
                    "Open or create a data directory")
        .def("close", [](Engine& engine) {
            py::gil_scoped_release release;
            engine.close();
        })
        .def_property_readonly("is_closed", &Engine::is_closed)
        .def_property_readonly("in_transaction", &Engine::in_transaction)
        .def_property_readonly("recovery_status",
                               [](const Engine& engine) {
                                   return engine.recovery_status();
                               })
        .def_property_readonly("is_encrypted", &Engine::is_encrypted)
        .def("begin", &Engine::begin)
        .def("commit", [](Engine& engine) {
            py::gil_scoped_release release;
            engine.commit();
        })
        .def("rollback", [](Engine& engine) {
            py::gil_scoped_release release;
            engine.rollback();
        })
        .def("create_table",
             [](Engine& engine, py::object id_object,
                py::sequence type_objects) {
                 engine.ensure_open();
                 engine.ensure_active();
                 const std::int64_t table_id =
                     pyconv::parse_id(id_object, "table_id");
                 auto column_types =
                     pyconv::parse_type_codes(type_objects);
                 return engine.create_table(table_id, std::move(column_types));
             },
             py::arg("table_id"), py::arg("column_types"))
        .def("open_table",
             [](Engine& engine, py::object id_object,
                py::sequence type_objects) {
                 engine.ensure_open();
                 const std::int64_t table_id =
                     pyconv::parse_id(id_object, "table_id");
                 const auto column_types =
                     pyconv::parse_type_codes(type_objects);
                 return engine.open_table(table_id, column_types);
             },
             py::arg("table_id"), py::arg("column_types"))
        .def("drop_table",
             [](Engine& engine, py::object id_object) {
                 engine.ensure_open();
                 engine.ensure_active();
                 const std::int64_t table_id =
                     pyconv::parse_id(id_object, "table_id");
                 engine.drop_table(table_id);
             },
             py::arg("table_id"))
        .def("list_table_ids",
             [](const Engine& engine) {
                 return ids_to_tuple(engine.list_table_ids());
             })
        .def("create_index",
             [](Engine& engine, py::object id_object,
                py::sequence key_type_objects, bool unique) {
                 engine.ensure_open();
                 engine.ensure_active();
                 const std::int64_t index_id =
                     pyconv::parse_id(id_object, "index_id");
                 auto key_types =
                     pyconv::parse_type_codes(key_type_objects);
                 return engine.create_index(index_id, std::move(key_types),
                                            unique);
             },
             py::arg("index_id"), py::arg("key_types"), py::kw_only(),
             py::arg("unique") = false)
        .def("open_index",
             [](Engine& engine, py::object id_object,
                py::sequence key_type_objects, bool unique) {
                 engine.ensure_open();
                 const std::int64_t index_id =
                     pyconv::parse_id(id_object, "index_id");
                 const auto key_types =
                     pyconv::parse_type_codes(key_type_objects);
                 return engine.open_index(index_id, key_types, unique);
             },
             py::arg("index_id"), py::arg("key_types"), py::kw_only(),
             py::arg("unique") = false)
        .def("drop_index",
             [](Engine& engine, py::object id_object) {
                 engine.ensure_open();
                 engine.ensure_active();
                 const std::int64_t index_id =
                     pyconv::parse_id(id_object, "index_id");
                 engine.drop_index(index_id);
             },
             py::arg("index_id"))
        .def("list_index_ids",
             [](const Engine& engine) {
                 return ids_to_tuple(engine.list_index_ids());
             });
}

void bind_table_store(py::module_& module) {
    py::class_<TableStore, std::shared_ptr<TableStore>>(
        module, "TableStore", "Handle to one physical table")
        .def_property_readonly("table_id", &TableStore::table_id)
        .def_property_readonly(
            "column_types",
            [](const TableStore& store) {
                return type_codes_to_tuple(store.column_types());
            })
        .def_property_readonly("is_closed", &TableStore::is_closed)
        .def("insert",
             [](const std::shared_ptr<TableStore>& store,
                py::object row_object) {
                 store->ensure_writable();
                 Row row = pyconv::parse_row(row_object,
                                             store->column_types());
                 std::int64_t rid = 0;
                 {
                     py::gil_scoped_release release;
                     rid = store->insert(std::move(row));
                 }
                 return rid;
             },
             py::arg("row"))
        .def("insert_many",
             [](const std::shared_ptr<TableStore>& store,
                py::sequence rows_object) {
                 store->ensure_writable();
                 py::object fast = pyconv::fast_sequence(
                     rows_object, "INVALID_ARGUMENT",
                     "rows must be a sequence of row tuples");
                 const Py_ssize_t count =
                     PySequence_Fast_GET_SIZE(fast.ptr());
                 std::vector<Row> rows;
                 rows.reserve(static_cast<std::size_t>(count));
                 for (Py_ssize_t i = 0; i < count; ++i) {
                     rows.push_back(pyconv::parse_row(
                         py::handle(PySequence_Fast_GET_ITEM(fast.ptr(), i)),
                         store->column_types()));
                 }
                 std::vector<std::int64_t> rids;
                 {
                     py::gil_scoped_release release;
                     rids = store->insert_many(std::move(rows));
                 }
                 return pyconv::rids_to_python(rids);
             },
             py::arg("rows"))
        .def("get",
             [](const std::shared_ptr<TableStore>& store,
                py::object rid_object) -> py::object {
                 store->ensure_usable();
                 const std::int64_t rid =
                     pyconv::parse_id(rid_object, "rid");
                 std::optional<Row> row;
                 {
                     py::gil_scoped_release release;
                     row = store->get(rid);
                 }
                 if (!row.has_value()) {
                     return py::none();
                 }
                 return pyconv::row_to_python(*row, store->column_types());
             },
             py::arg("rid"))
        .def("get_many",
             [](const std::shared_ptr<TableStore>& store,
                py::sequence rids_object) {
                 store->ensure_usable();
                 const auto rids =
                     pyconv::parse_rid_sequence(rids_object, "rid");
                 std::vector<std::optional<Row>> rows;
                 {
                     py::gil_scoped_release release;
                     rows = store->get_many(rids);
                 }
                 py::tuple result(rows.size());
                 for (std::size_t i = 0; i < rows.size(); ++i) {
                     if (rows[i].has_value()) {
                         result[i] = pyconv::row_to_python(
                             *rows[i], store->column_types());
                     } else {
                         result[i] = py::none();
                     }
                 }
                 return result;
             },
             py::arg("rids"))
        .def("update",
             [](const std::shared_ptr<TableStore>& store,
                py::object rid_object, py::object row_object) {
                 store->ensure_writable();
                 const std::int64_t rid =
                     pyconv::parse_id(rid_object, "rid");
                 Row row = pyconv::parse_row(row_object,
                                             store->column_types());
                 bool updated = false;
                 {
                     py::gil_scoped_release release;
                     updated = store->update(rid, std::move(row));
                 }
                 return updated;
             },
             py::arg("rid"), py::arg("row"))
        .def("delete",
             [](const std::shared_ptr<TableStore>& store,
                py::object rid_object) {
                 store->ensure_writable();
                 const std::int64_t rid =
                     pyconv::parse_id(rid_object, "rid");
                 bool deleted = false;
                 {
                     py::gil_scoped_release release;
                     deleted = store->erase(rid);
                 }
                 return deleted;
             },
             py::arg("rid"))
        .def("scan",
             [](const std::shared_ptr<TableStore>& store,
                py::object after_rid_object, py::object limit_object) {
                 store->ensure_usable();
                 const auto after_rid = pyconv::parse_optional_nonnegative(
                     after_rid_object, "after_rid");
                 const auto limit =
                     pyconv::parse_optional_nonnegative(limit_object, "limit");
                 std::vector<std::pair<std::int64_t, Row>> rows;
                 {
                     py::gil_scoped_release release;
                     rows = store->scan(after_rid, limit);
                 }
                 py::tuple result(rows.size());
                 for (std::size_t i = 0; i < rows.size(); ++i) {
                     py::tuple item(2);
                     item[0] = py::int_(rows[i].first);
                     item[1] = pyconv::row_to_python(
                         rows[i].second, store->column_types());
                     result[i] = std::move(item);
                 }
                 return result;
             },
             py::kw_only(), py::arg("after_rid") = py::none(),
             py::arg("limit") = py::none())
        .def("count",
             [](const std::shared_ptr<TableStore>& store) {
                 std::uint64_t count = 0;
                 {
                     py::gil_scoped_release release;
                     count = store->count();
                 }
                 return py::int_(count);
             })
        .def("close", [](TableStore& store) { store.close(); });
}

}  // namespace

void bind_storage(py::module_& module) {
    bind_engine(module);
    bind_table_store(module);
}

}  // namespace db_hotpath::bindings

#include "bindings/index_bindings.hpp"

#include <pybind11/pybind11.h>

#include <cstdint>
#include <memory>
#include <optional>
#include <utility>
#include <vector>

#include "core/errors.hpp"
#include "bindings/python_convert.hpp"
#include "storage/engine.hpp"
#include "storage/index_store.hpp"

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

Key parse_prefix(py::handle object, const std::vector<TypeCode>& key_types) {
    if (!PyTuple_Check(object.ptr())) {
        fail("TYPE_ERROR", "prefix must be a tuple");
    }
    const Py_ssize_t prefix_length = PyTuple_GET_SIZE(object.ptr());
    if (prefix_length <= 0 ||
        prefix_length > static_cast<Py_ssize_t>(key_types.size())) {
        fail("INVALID_ARGUMENT", "prefix length is outside the index key");
    }
    const std::vector<TypeCode> prefix_types(
        key_types.begin(),
        key_types.begin() + static_cast<std::ptrdiff_t>(prefix_length));
    return pyconv::parse_key(object, prefix_types);
}

std::optional<Key> optional_key(py::handle object,
                                const std::vector<TypeCode>& types) {
    if (object.is_none()) {
        return std::nullopt;
    }
    return pyconv::parse_key(object, types);
}

std::vector<TypeCode> prefix_type_slice(
    const std::vector<TypeCode>& types, std::size_t length) {
    return std::vector<TypeCode>(
        types.begin(),
        types.begin() + static_cast<std::ptrdiff_t>(length));
}

}  // namespace

void bind_index(py::module_& module) {
    py::class_<BPlusTreeIndex, std::shared_ptr<BPlusTreeIndex>>(
        module, "BPlusTreeIndex",
        "Handle to one physical ordered composite-key index")
        .def_property_readonly("index_id", &BPlusTreeIndex::index_id)
        .def_property_readonly(
            "key_types",
            [](const BPlusTreeIndex& index) {
                return type_codes_to_tuple(index.key_types());
            })
        .def_property_readonly("unique", &BPlusTreeIndex::unique)
        .def_property_readonly("is_closed", &BPlusTreeIndex::is_closed)
        .def("insert",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object key_object, py::object rid_object) {
                 index->ensure_writable();
                 Key key =
                     pyconv::parse_key(key_object, index->key_types());
                 const std::int64_t rid =
                     pyconv::parse_id(rid_object, "rid");
                 py::gil_scoped_release release;
                 index->insert(std::move(key), rid);
             },
             py::arg("key"), py::arg("rid"))
        .def("insert_many",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::sequence entries_object) {
                 index->ensure_writable();
                 py::object fast = pyconv::fast_sequence(
                     entries_object, "INVALID_ARGUMENT",
                     "entries must be a sequence of (key, rid) tuples");
                 const Py_ssize_t count =
                     PySequence_Fast_GET_SIZE(fast.ptr());
                 std::vector<std::pair<Key, std::int64_t>> entries;
                 entries.reserve(static_cast<std::size_t>(count));
                 for (Py_ssize_t i = 0; i < count; ++i) {
                     PyObject* entry =
                         PySequence_Fast_GET_ITEM(fast.ptr(), i);
                     if (!PyTuple_Check(entry) ||
                         PyTuple_GET_SIZE(entry) != 2) {
                         fail("TYPE_ERROR",
                              "each index entry must be a (key, rid) tuple");
                     }
                     Key key = pyconv::parse_key(
                         py::handle(PyTuple_GET_ITEM(entry, 0)),
                         index->key_types());
                     const std::int64_t rid = pyconv::parse_id(
                         py::handle(PyTuple_GET_ITEM(entry, 1)), "rid");
                     entries.emplace_back(std::move(key), rid);
                 }
                 py::gil_scoped_release release;
                 index->insert_many(std::move(entries));
             },
             py::arg("entries"))
        .def("delete",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object key_object, py::object rid_object) {
                 index->ensure_writable();
                 const Key key =
                     pyconv::parse_key(key_object, index->key_types());
                 const std::int64_t rid =
                     pyconv::parse_id(rid_object, "rid");
                 py::gil_scoped_release release;
                 return index->erase(key, rid);
             },
             py::arg("key"), py::arg("rid"))
        .def("lookup",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object key_object, py::object limit_object) {
                 index->ensure_usable();
                 const Key key =
                     pyconv::parse_key(key_object, index->key_types());
                 const auto limit = pyconv::parse_optional_nonnegative(
                     limit_object, "limit");
                 std::vector<std::int64_t> rids;
                 {
                     py::gil_scoped_release release;
                     rids = index->lookup(key, limit);
                 }
                 return pyconv::rids_to_python(rids);
             },
             py::arg("key"), py::kw_only(),
             py::arg("limit") = py::none())
        .def("prefix_lookup",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object prefix_object, py::object limit_object) {
                 index->ensure_usable();
                 const Key prefix =
                     parse_prefix(prefix_object, index->key_types());
                 const auto limit = pyconv::parse_optional_nonnegative(
                     limit_object, "limit");
                 std::vector<std::int64_t> rids;
                 {
                     py::gil_scoped_release release;
                     rids = index->prefix_lookup(prefix, limit);
                 }
                 return pyconv::rids_to_python(rids);
             },
             py::arg("prefix"), py::kw_only(),
             py::arg("limit") = py::none())
        .def("prefix_range",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object prefix_len_object, py::object low_object,
                py::object high_object, bool low_inclusive,
                bool high_inclusive, py::object limit_object) {
                 index->ensure_usable();
                 const std::int64_t prefix_len = pyconv::parse_control_int(
                     prefix_len_object, 1,
                     static_cast<std::int64_t>(index->key_types().size()),
                     "prefix_len");
                 const auto prefix_types = prefix_type_slice(
                     index->key_types(),
                     static_cast<std::size_t>(prefix_len));
                 const auto low =
                     optional_key(low_object, prefix_types);
                 const auto high =
                     optional_key(high_object, prefix_types);
                 const auto limit = pyconv::parse_optional_nonnegative(
                     limit_object, "limit");
                 std::vector<std::int64_t> rids;
                 {
                     py::gil_scoped_release release;
                     rids = index->prefix_range(
                         static_cast<std::size_t>(prefix_len), low, high,
                         low_inclusive, high_inclusive, limit);
                 }
                 return pyconv::rids_to_python(rids);
             },
             py::arg("prefix_len"), py::arg("low") = py::none(),
             py::arg("high") = py::none(), py::kw_only(),
             py::arg("low_inclusive") = true,
             py::arg("high_inclusive") = false,
             py::arg("limit") = py::none())
        .def("range",
             [](const std::shared_ptr<BPlusTreeIndex>& index,
                py::object low_object, py::object high_object,
                bool low_inclusive, bool high_inclusive,
                py::object limit_object) {
                 index->ensure_usable();
                 const auto low =
                     optional_key(low_object, index->key_types());
                 const auto high =
                     optional_key(high_object, index->key_types());
                 const auto limit = pyconv::parse_optional_nonnegative(
                     limit_object, "limit");
                 std::vector<std::int64_t> rids;
                 {
                     py::gil_scoped_release release;
                     rids = index->range(low, high, low_inclusive,
                                         high_inclusive, limit);
                 }
                 return pyconv::rids_to_python(rids);
             },
             py::arg("low") = py::none(), py::arg("high") = py::none(),
             py::kw_only(), py::arg("low_inclusive") = true,
             py::arg("high_inclusive") = false,
             py::arg("limit") = py::none())
        .def("close", [](BPlusTreeIndex& index) { index.close(); });
}

}  // namespace db_hotpath::bindings

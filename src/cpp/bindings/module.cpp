#include <pybind11/pybind11.h>
#include <pybind11/eval.h>
#include <pybind11/stl.h>

#include <cstddef>
#include <cstdint>
#include <exception>
#include <limits>
#include <memory>
#include <optional>
#include <string>
#include <utility>

#include "core/errors.hpp"
#include "bindings/index_bindings.hpp"
#include "bindings/python_convert.hpp"
#include "bindings/storage_bindings.hpp"
#include "sorting/sort.hpp"

namespace py = pybind11;
using namespace db_hotpath;

namespace {

PyObject* g_hotpath_error_type = nullptr;

void set_hotpath_error(const HotpathError& error) {
    if (g_hotpath_error_type == nullptr) {
        PyErr_SetString(PyExc_RuntimeError, error.what());
        return;
    }
    PyObject* instance = PyObject_CallFunction(
        g_hotpath_error_type, "ss", error.code().c_str(), error.what());
    if (instance == nullptr) {
        PyErr_Clear();
        PyErr_SetString(g_hotpath_error_type, error.what());
        return;
    }
    PyErr_SetObject(g_hotpath_error_type, instance);
    Py_DECREF(instance);
}

void register_error_type(py::module_& module) {
    py::dict namespace_;
    namespace_["__name__"] = "db_hotpath";
    py::exec(
        "class HotpathError(Exception):\n"
        "    def __init__(self, code, message):\n"
        "        self.code = code\n"
        "        self.message = message\n"
        "        super().__init__(code, message)\n",
        namespace_);
    py::object error_type = namespace_["HotpathError"];
    error_type.attr("__module__") = "db_hotpath";
    module.attr("HotpathError") = error_type;
    g_hotpath_error_type = error_type.release().ptr();

    py::register_exception_translator([](std::exception_ptr exception) {
        if (!exception) {
            return;
        }
        try {
            std::rethrow_exception(exception);
        } catch (const HotpathError& error) {
            set_hotpath_error(error);
        } catch (const std::bad_alloc&) {
            set_hotpath_error(HotpathError(
                "RESOURCE_EXHAUSTED", "native memory allocation failed"));
        }
    });
}

py::tuple py_sort_indices(py::sequence keys, py::sequence fields,
                          py::object limit_object) {
    const auto limit_value =
        pyconv::parse_optional_nonnegative(limit_object, "limit");

    py::object fast_fields = pyconv::fast_sequence(
        fields, "INVALID_ARGUMENT", "fields must be a sequence of SortField");
    const Py_ssize_t field_count = PySequence_Fast_GET_SIZE(fast_fields.ptr());
    std::vector<SortFieldSpec> specs;
    specs.reserve(static_cast<std::size_t>(field_count));
    for (Py_ssize_t i = 0; i < field_count; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(fast_fields.ptr(), i);
        if (!py::isinstance<SortField>(py::handle(item))) {
            fail("INVALID_ARGUMENT", "fields must contain SortField objects");
        }
        const auto& field = py::cast<const SortField&>(py::handle(item));
        specs.push_back(SortFieldSpec{field.descending(), field.nulls_first()});
    }

    py::object fast_keys = pyconv::fast_sequence(
        keys, "INVALID_ARGUMENT", "keys must be a sequence of key tuples");
    const Py_ssize_t key_count = PySequence_Fast_GET_SIZE(fast_keys.ptr());
    if (key_count == 0) {
        return py::tuple();
    }

    std::vector<Key> parsed_keys;
    parsed_keys.reserve(static_cast<std::size_t>(key_count));
    for (Py_ssize_t i = 0; i < key_count; ++i) {
        PyObject* key_object = PySequence_Fast_GET_ITEM(fast_keys.ptr(), i);
        if (!PyTuple_Check(key_object)) {
            fail("TYPE_ERROR", "each key must be a tuple");
        }
        const Py_ssize_t column_count = PyTuple_GET_SIZE(key_object);
        Key key;
        key.reserve(static_cast<std::size_t>(column_count));
        for (Py_ssize_t column = 0; column < column_count; ++column) {
            key.push_back(pyconv::parse_sort_value(
                              py::handle(PyTuple_GET_ITEM(key_object, column)))
                              .value);
        }
        parsed_keys.push_back(std::move(key));
    }

    std::optional<std::size_t> limit;
    if (limit_value.has_value()) {
        constexpr std::uint64_t kSizeMax =
            std::numeric_limits<std::size_t>::max();
        const auto requested = static_cast<std::uint64_t>(*limit_value);
        limit = requested > kSizeMax ? static_cast<std::size_t>(kSizeMax)
                                     : static_cast<std::size_t>(requested);
    }

    std::vector<std::size_t> order;
    {
        py::gil_scoped_release release;
        order = sort_keys(std::move(parsed_keys), specs, limit);
    }

    py::tuple result(order.size());
    for (std::size_t i = 0; i < order.size(); ++i) {
        result[i] = py::int_(order[i]);
    }
    return result;
}

}  // namespace

PYBIND11_MODULE(db_hotpath, module) {
    module.doc() =
        "Native hot-path storage, B+ tree index and sorting for the database";
    module.attr("API_VERSION") = 2;
    module.attr("CAPABILITIES") =
        py::make_tuple("crash_recovery", "storage_encryption");
#ifndef DB_HOTPATH_ENGINE_VERSION
#define DB_HOTPATH_ENGINE_VERSION "1.0.0"
#endif
    module.attr("ENGINE_VERSION") = DB_HOTPATH_ENGINE_VERSION;

    pyconv::initialize();
    register_error_type(module);
    bindings::bind_storage(module);
    bindings::bind_index(module);

    py::class_<SortField>(module, "SortField",
                          "One ORDER BY key: direction and NULL placement")
        .def(py::init([](bool descending, py::object nulls_first) {
                 std::optional<bool> placement;
                 if (!nulls_first.is_none()) {
                     if (!PyBool_Check(nulls_first.ptr())) {
                         throw py::type_error(
                             "nulls_first must be bool or None");
                     }
                     placement = nulls_first.ptr() == Py_True;
                 }
                 return SortField(descending, placement);
             }),
             py::arg("descending") = false,
             py::arg("nulls_first") = py::none())
        .def_property_readonly("descending", &SortField::descending)
        .def_property_readonly("nulls_first", &SortField::nulls_first);

    module.def("sort_indices", &py_sort_indices,
               "Return a stable ordering of key positions",
               py::arg("keys"), py::arg("fields"), py::kw_only(),
               py::arg("limit") = py::none());
}

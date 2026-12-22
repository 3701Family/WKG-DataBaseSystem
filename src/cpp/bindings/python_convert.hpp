#pragma once

#include <pybind11/pybind11.h>

#include <cstdint>
#include <optional>
#include <vector>

#include "core/types.hpp"

namespace db_hotpath::pyconv {

namespace py = pybind11;

// Must be called once from module initialization with the GIL held.
void initialize();

[[nodiscard]] py::object fast_sequence(py::handle object,
                                       const char* error_code,
                                       const char* message);

[[nodiscard]] std::vector<TypeCode> parse_type_codes(py::handle sequence);
[[nodiscard]] std::int64_t parse_control_int(py::handle object,
                                            std::int64_t minimum,
                                            std::int64_t maximum,
                                            const char* name);
[[nodiscard]] std::int64_t parse_id(py::handle object, const char* name);
[[nodiscard]] std::int64_t parse_nonnegative(py::handle object,
                                            const char* name);
[[nodiscard]] std::optional<std::int64_t> parse_optional_nonnegative(
    py::handle object, const char* name);
[[nodiscard]] std::vector<std::int64_t> parse_rid_sequence(py::handle sequence,
                                                         const char* name);

[[nodiscard]] Value parse_value(py::handle object, TypeCode type);
[[nodiscard]] Row parse_row(py::handle object,
                            const std::vector<TypeCode>& column_types);
[[nodiscard]] Key parse_key(py::handle object,
                            const std::vector<TypeCode>& key_types);

struct TypedValue {
    std::optional<TypeCode> type;
    Value value;
};
[[nodiscard]] TypedValue parse_sort_value(py::handle object);

[[nodiscard]] py::object value_to_python(const Value& value, TypeCode type);
[[nodiscard]] py::tuple row_to_python(const Row& row,
                                      const std::vector<TypeCode>& types);
[[nodiscard]] py::tuple rids_to_python(const std::vector<std::int64_t>& rids);

}  // namespace db_hotpath::pyconv

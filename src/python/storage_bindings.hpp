#pragma once

#include <pybind11/pybind11.h>

namespace db_hotpath::bindings {

void bind_storage(pybind11::module_& module);

}  // namespace db_hotpath::bindings

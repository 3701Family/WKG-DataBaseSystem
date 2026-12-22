#pragma once

#include <cstddef>
#include <optional>
#include <vector>

#include "core/types.hpp"

namespace db_hotpath {

class SortField {
public:
    SortField(bool descending, std::optional<bool> nulls_first)
        : descending_(descending), nulls_first_(nulls_first) {}

    [[nodiscard]] bool descending() const noexcept {
        return descending_;
    }
    [[nodiscard]] const std::optional<bool>& nulls_first() const noexcept {
        return nulls_first_;
    }

private:
    bool descending_;
    std::optional<bool> nulls_first_;
};

struct SortFieldSpec {
    bool descending = false;
    std::optional<bool> nulls_first;
};

// Consumes already-validated typed keys, infers one concrete type per column,
// and returns a stable ordering of original key positions.
[[nodiscard]] std::vector<std::size_t> sort_keys(
    std::vector<Key> keys, const std::vector<SortFieldSpec>& fields,
    std::optional<std::size_t> limit);

}  // namespace db_hotpath

#include "sorting/sort.hpp"

#include <algorithm>
#include <functional>
#include <numeric>
#include <queue>
#include <utility>

#include "core/errors.hpp"

namespace db_hotpath {
namespace {

std::optional<TypeCode> value_type_code(const Value& value) {
    switch (value.index()) {
        case 0:
            return std::nullopt;
        case 1:
            return TypeCode::BOOL;
        case 2:
            return TypeCode::INT;
        case 3:
            return TypeCode::DECIMAL;
        case 4:
            return TypeCode::TEXT;
        case 5:
            return TypeCode::DATE;
        case 6:
            return TypeCode::TIMESTAMP;
        case 7:
            return TypeCode::TIMESTAMP_NTZ;
        case 8:
            return TypeCode::BYTES;
        default:
            fail("INTERNAL_ERROR", "unexpected value representation");
    }
}

struct ResolvedField {
    TypeCode type;
    bool descending;
    bool nulls_first;
};

struct RowComparator {
    const std::vector<Key>* keys;
    const std::vector<ResolvedField>* fields;

    bool operator()(std::size_t lhs_index, std::size_t rhs_index) const {
        const Key& lhs = (*keys)[lhs_index];
        const Key& rhs = (*keys)[rhs_index];
        for (std::size_t column = 0; column < fields->size(); ++column) {
            const bool lhs_null = is_null(lhs[column]);
            const bool rhs_null = is_null(rhs[column]);
            if (lhs_null || rhs_null) {
                if (lhs_null && rhs_null) {
                    continue;
                }
                return (*fields)[column].nulls_first ? lhs_null : rhs_null;
            }
            const std::int64_t order =
                compare_values(lhs[column], rhs[column],
                               (*fields)[column].type);
            if (order != 0) {
                return (*fields)[column].descending ? order > 0 : order < 0;
            }
        }
        // The input position is the final tie-breaker, which makes the sort
        // stable and turns the ordering into a strict total order.
        return lhs_index < rhs_index;
    }
};

}  // namespace

std::vector<std::size_t> sort_keys(std::vector<Key> keys,
                                   const std::vector<SortFieldSpec>& fields,
                                   std::optional<std::size_t> limit) {
    if (keys.empty()) {
        return {};
    }
    const std::size_t column_count = keys.front().size();
    if (column_count == 0) {
        fail("INVALID_ARGUMENT", "sort keys must not have zero columns");
    }
    if (fields.size() != column_count) {
        fail("INVALID_ARGUMENT",
             "sort field count does not match key column count");
    }
    for (const Key& key : keys) {
        if (key.size() != column_count) {
            fail("INVALID_ARGUMENT", "sort keys have inconsistent lengths");
        }
    }

    std::vector<std::optional<TypeCode>> inferred(column_count);
    for (const Key& key : keys) {
        for (std::size_t column = 0; column < column_count; ++column) {
            const auto type = value_type_code(key[column]);
            if (!type.has_value()) {
                continue;
            }
            if (!inferred[column].has_value()) {
                inferred[column] = type;
            } else if (*inferred[column] != *type) {
                fail("TYPE_ERROR",
                     "sort key column mixes incompatible value types");
            }
        }
    }

    std::vector<ResolvedField> resolved;
    resolved.reserve(column_count);
    for (std::size_t column = 0; column < column_count; ++column) {
        const bool descending = fields[column].descending;
        resolved.push_back(ResolvedField{
            inferred[column].value_or(TypeCode::BOOL), descending,
            fields[column].nulls_first.value_or(descending)});
    }

    if (limit.has_value() && *limit == 0) {
        return {};
    }
    const std::size_t count = keys.size();
    const std::size_t wanted =
        limit.has_value() ? std::min(*limit, count) : count;
    const RowComparator comparator{&keys, &resolved};

    std::vector<std::size_t> result;
    if (!limit.has_value() || wanted >= count) {
        result.resize(count);
        std::iota(result.begin(), result.end(), 0);
        std::sort(result.begin(), result.end(), comparator);
        return result;
    }

    // Top-N: keep the best `wanted` rows in a max-heap (worst at the top).
    // The row index is part of the total order, preserving stable semantics.
    std::priority_queue<std::size_t, std::vector<std::size_t>, RowComparator>
        heap(comparator);
    for (std::size_t index = 0; index < count; ++index) {
        if (heap.size() < wanted) {
            heap.push(index);
        } else if (comparator(index, heap.top())) {
            heap.pop();
            heap.push(index);
        }
    }
    result.reserve(wanted);
    while (!heap.empty()) {
        result.push_back(heap.top());
        heap.pop();
    }
    std::sort(result.begin(), result.end(), comparator);
    return result;
}

}  // namespace db_hotpath

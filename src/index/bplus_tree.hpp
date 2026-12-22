#pragma once

#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <vector>

#include "core/types.hpp"

namespace db_hotpath {

class BPlusTree;

struct IndexEntry {
    Key key;
    std::int64_t rid = 0;
};

namespace detail {
struct BPlusTreeNode;
}

// Ordered map from fully typed composite keys to RIDs.  The leaf order is
// (key ascending with NULLS LAST, then RID ascending).  The tree intentionally
// knows nothing about uniqueness policy beyond exact (key, RID) deduplication;
// that policy belongs to the index handle and still uses this tree for checks.
class BPlusTree {
public:
    explicit BPlusTree(std::vector<TypeCode> key_types);
    ~BPlusTree();

    BPlusTree(const BPlusTree&) = delete;
    BPlusTree& operator=(const BPlusTree&) = delete;
    BPlusTree(BPlusTree&& other) noexcept;
    BPlusTree& operator=(BPlusTree&& other) noexcept;

    // Returns false when the exact (key, rid) pair already exists.
    [[nodiscard]] bool insert(const Key& key, std::int64_t rid);
    [[nodiscard]] bool contains(const Key& key, std::int64_t rid) const;
    // Returns false when the exact (key, rid) pair does not exist.
    [[nodiscard]] bool erase(const Key& key, std::int64_t rid);
    [[nodiscard]] std::size_t size() const noexcept;
    [[nodiscard]] const std::vector<TypeCode>& key_types() const noexcept;

    [[nodiscard]] std::vector<std::int64_t> lookup(
        const Key& key, std::optional<std::size_t> limit = std::nullopt) const;
    [[nodiscard]] std::vector<std::int64_t> prefix_lookup(
        const Key& prefix,
        std::optional<std::size_t> limit = std::nullopt) const;
    [[nodiscard]] std::vector<std::int64_t> prefix_range(
        std::size_t prefix_len, const std::optional<Key>& low,
        const std::optional<Key>& high, bool low_inclusive,
        bool high_inclusive,
        std::optional<std::size_t> limit = std::nullopt) const;
    [[nodiscard]] std::vector<std::int64_t> range(
        const std::optional<Key>& low, const std::optional<Key>& high,
        bool low_inclusive, bool high_inclusive,
        std::optional<std::size_t> limit = std::nullopt) const;

    void for_each_entry(
        const std::function<void(const IndexEntry&)>& visitor) const;

private:
    std::unique_ptr<detail::BPlusTreeNode> root_;
    std::vector<TypeCode> key_types_;
    std::size_t size_ = 0;
};

}  // namespace db_hotpath

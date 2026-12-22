#pragma once

#include <cstdint>
#include <memory>
#include <optional>
#include <utility>
#include <vector>

#include "core/types.hpp"

namespace db_hotpath {

class Engine;
struct IndexData;

// Handle to one physical B+ tree index.  Several handles may point at the same
// IndexData; drop_index() invalidates all of them through IndexData::generation.
class BPlusTreeIndex {
public:
    BPlusTreeIndex(std::shared_ptr<Engine> engine,
                   std::shared_ptr<IndexData> data);
    ~BPlusTreeIndex() = default;

    BPlusTreeIndex(const BPlusTreeIndex&) = delete;
    BPlusTreeIndex& operator=(const BPlusTreeIndex&) = delete;

    [[nodiscard]] std::int64_t index_id() const noexcept;
    [[nodiscard]] const std::vector<TypeCode>& key_types() const noexcept;
    [[nodiscard]] bool unique() const noexcept;
    [[nodiscard]] bool is_closed() const noexcept;

    void ensure_usable() const;
    void ensure_writable() const;

    void insert(Key key, std::int64_t rid);
    void insert_many(std::vector<std::pair<Key, std::int64_t>> entries);
    [[nodiscard]] bool erase(const Key& key, std::int64_t rid);

    [[nodiscard]] std::vector<std::int64_t> lookup(
        const Key& key, std::optional<std::int64_t> limit) const;
    [[nodiscard]] std::vector<std::int64_t> prefix_lookup(
        const Key& prefix, std::optional<std::int64_t> limit) const;
    [[nodiscard]] std::vector<std::int64_t> prefix_range(
        std::size_t prefix_len, const std::optional<Key>& low,
        const std::optional<Key>& high, bool low_inclusive,
        bool high_inclusive, std::optional<std::int64_t> limit) const;
    [[nodiscard]] std::vector<std::int64_t> range(
        const std::optional<Key>& low, const std::optional<Key>& high,
        bool low_inclusive, bool high_inclusive,
        std::optional<std::int64_t> limit) const;

    void close() noexcept;

private:
    std::shared_ptr<Engine> engine_;
    std::shared_ptr<IndexData> data_;
    std::uint64_t generation_;
    bool closed_ = false;
};

}  // namespace db_hotpath

#include "storage/index_store.hpp"

#include <limits>
#include <new>
#include <utility>

#include "core/errors.hpp"
#include "storage/engine.hpp"

namespace db_hotpath {
namespace {

bool all_non_null(const Key& key) {
    for (const Value& value : key) {
        if (is_null(value)) {
            return false;
        }
    }
    return true;
}

std::optional<std::size_t> limit_to_size(
    const std::optional<std::int64_t>& limit) {
    if (!limit.has_value()) {
        return std::nullopt;
    }
    const auto requested = static_cast<std::uint64_t>(*limit);
    constexpr std::uint64_t kSizeMax =
        std::numeric_limits<std::size_t>::max();
    return requested > kSizeMax ? static_cast<std::size_t>(kSizeMax)
                                : static_cast<std::size_t>(requested);
}

}  // namespace

BPlusTreeIndex::BPlusTreeIndex(std::shared_ptr<Engine> engine,
                               std::shared_ptr<IndexData> data)
    : engine_(std::move(engine)),
      data_(std::move(data)),
      generation_(data_->generation) {}

std::int64_t BPlusTreeIndex::index_id() const noexcept {
    return data_->index_id;
}

const std::vector<TypeCode>& BPlusTreeIndex::key_types() const noexcept {
    return data_->key_types;
}

bool BPlusTreeIndex::unique() const noexcept {
    return data_->unique;
}

bool BPlusTreeIndex::is_closed() const noexcept {
    return closed_ || data_->generation != generation_ ||
           engine_->is_closed();
}

void BPlusTreeIndex::ensure_usable() const {
    if (is_closed()) {
        fail("CLOSED", "index handle is closed");
    }
}

void BPlusTreeIndex::ensure_writable() const {
    ensure_usable();
    engine_->ensure_active();
}

void BPlusTreeIndex::insert(Key key, std::int64_t rid) {
    ensure_writable();
    if (data_->tree.contains(key, rid)) {
        return;
    }
    if (data_->unique && all_non_null(key) &&
        !data_->tree.lookup(key, 1).empty()) {
        fail("UNIQUE_VIOLATION", "duplicate key in unique index");
    }

    UndoRecord record;
    record.kind = UndoKind::ERASE_INDEX_ENTRY;
    record.index = data_;
    record.rid = rid;
    record.key = key;
    engine_->undo.reserve(engine_->undo.size() + 1);
    try {
        const bool inserted = data_->tree.insert(key, rid);
        if (!inserted) {
            engine_->terminal_error(
                "INTERNAL_ERROR",
                "index insertion found an unexpected duplicate entry");
        }
    } catch (const std::bad_alloc&) {
        engine_->terminal_error(
            "INTERNAL_ERROR",
            "index insertion failed during native memory allocation");
    }
    engine_->undo.push_back(std::move(record));
}

void BPlusTreeIndex::insert_many(
    std::vector<std::pair<Key, std::int64_t>> entries) {
    ensure_writable();
    if (entries.empty()) {
        return;
    }

    // Validate uniqueness and de-duplicate the whole batch against both the
    // existing tree and earlier entries in this batch before mutating it.
    BPlusTree pending(data_->key_types);
    std::vector<std::size_t> new_positions;
    new_positions.reserve(entries.size());
    for (std::size_t i = 0; i < entries.size(); ++i) {
        const Key& key = entries[i].first;
        const std::int64_t rid = entries[i].second;
        if (data_->tree.contains(key, rid) || pending.contains(key, rid)) {
            continue;
        }
        if (data_->unique && all_non_null(key)) {
            if (!data_->tree.lookup(key, 1).empty() ||
                !pending.lookup(key, 1).empty()) {
                fail("UNIQUE_VIOLATION",
                     "duplicate key in unique index batch");
            }
        }
        const bool inserted = pending.insert(key, rid);
        if (!inserted) {
            continue;
        }
        new_positions.push_back(i);
    }
    if (new_positions.empty()) {
        return;
    }

    std::vector<UndoRecord> records;
    records.reserve(new_positions.size());
    for (const std::size_t position : new_positions) {
        UndoRecord record;
        record.kind = UndoKind::ERASE_INDEX_ENTRY;
        record.index = data_;
        record.rid = entries[position].second;
        record.key = entries[position].first;
        records.push_back(std::move(record));
    }
    const std::size_t undo_start = engine_->undo.size();
    engine_->undo.reserve(undo_start + records.size());

    try {
        for (std::size_t i = 0; i < records.size(); ++i) {
            const auto& entry = entries[new_positions[i]];
            const bool inserted =
                data_->tree.insert(entry.first, entry.second);
            if (!inserted) {
                engine_->terminal_error(
                    "INTERNAL_ERROR",
                    "index batch found an entry that should not exist");
            }
            engine_->undo.push_back(std::move(records[i]));
        }
    } catch (const HotpathError&) {
        throw;
    } catch (const std::bad_alloc&) {
        // A failed node allocation during structural mutation cannot be
        // guaranteed to leave the tree usable; terminal-close the engine
        // instead of exposing an ambiguous transaction state.
        engine_->terminal_error(
            "INTERNAL_ERROR",
            "index batch insertion failed during native memory allocation");
    } catch (...) {
        engine_->terminal_error(
            "INTERNAL_ERROR", "index batch insertion failed unexpectedly");
    }
}

bool BPlusTreeIndex::erase(const Key& key, std::int64_t rid) {
    ensure_writable();
    if (!data_->tree.contains(key, rid)) {
        return false;
    }
    UndoRecord record;
    record.kind = UndoKind::RESTORE_INDEX_ENTRY;
    record.index = data_;
    record.rid = rid;
    record.key = key;
    engine_->undo.reserve(engine_->undo.size() + 1);
    try {
        const bool erased = data_->tree.erase(key, rid);
        if (!erased) {
            engine_->terminal_error(
                "INTERNAL_ERROR",
                "index deletion lost an entry that was present");
        }
    } catch (const std::bad_alloc&) {
        engine_->terminal_error(
            "INTERNAL_ERROR",
            "index deletion failed during native memory allocation");
    }
    engine_->undo.push_back(std::move(record));
    return true;
}

std::vector<std::int64_t> BPlusTreeIndex::lookup(
    const Key& key, std::optional<std::int64_t> limit) const {
    ensure_usable();
    return data_->tree.lookup(key, limit_to_size(limit));
}

std::vector<std::int64_t> BPlusTreeIndex::prefix_lookup(
    const Key& prefix, std::optional<std::int64_t> limit) const {
    ensure_usable();
    return data_->tree.prefix_lookup(prefix, limit_to_size(limit));
}

std::vector<std::int64_t> BPlusTreeIndex::prefix_range(
    std::size_t prefix_len, const std::optional<Key>& low,
    const std::optional<Key>& high, bool low_inclusive, bool high_inclusive,
    std::optional<std::int64_t> limit) const {
    ensure_usable();
    return data_->tree.prefix_range(prefix_len, low, high, low_inclusive,
                                    high_inclusive, limit_to_size(limit));
}

std::vector<std::int64_t> BPlusTreeIndex::range(
    const std::optional<Key>& low, const std::optional<Key>& high,
    bool low_inclusive, bool high_inclusive,
    std::optional<std::int64_t> limit) const {
    ensure_usable();
    return data_->tree.range(low, high, low_inclusive, high_inclusive,
                             limit_to_size(limit));
}

void BPlusTreeIndex::close() noexcept {
    closed_ = true;
}

std::shared_ptr<BPlusTreeIndex> Engine::create_index(
    std::int64_t index_id, std::vector<TypeCode> key_types, bool unique) {
    ensure_open();
    ensure_active();
    if (indexes.find(index_id) != indexes.end()) {
        fail("ALREADY_EXISTS", "index id already exists");
    }
    auto index =
        std::make_shared<IndexData>(index_id, std::move(key_types), unique);
    auto handle = std::make_shared<BPlusTreeIndex>(shared_from_this(), index);
    const std::size_t undo_size = undo.size();
    undo.push_back(UndoRecord{.kind = UndoKind::CREATE_INDEX, .index = index});
    try {
        const auto [position, inserted] = indexes.emplace(index_id, index);
        (void)position;
        if (!inserted) {
            undo.pop_back();
            fail("ALREADY_EXISTS", "index id already exists");
        }
    } catch (const std::bad_alloc&) {
        if (undo.size() > undo_size) {
            undo.pop_back();
        }
        fail("RESOURCE_EXHAUSTED", "cannot allocate index metadata");
    } catch (...) {
        if (undo.size() > undo_size) {
            undo.pop_back();
        }
        throw;
    }
    return handle;
}

std::shared_ptr<BPlusTreeIndex> Engine::open_index(
    std::int64_t index_id, const std::vector<TypeCode>& key_types,
    bool unique) const {
    ensure_open();
    const auto position = indexes.find(index_id);
    if (position == indexes.end()) {
        fail("NOT_FOUND", "index does not exist");
    }
    if (position->second->key_types != key_types ||
        position->second->unique != unique) {
        fail("SCHEMA_MISMATCH",
             "index key types or uniqueness do not match the stored schema");
    }
    auto self = std::const_pointer_cast<Engine>(shared_from_this());
    return std::make_shared<BPlusTreeIndex>(std::move(self),
                                            position->second);
}

void Engine::drop_index(std::int64_t index_id) {
    ensure_open();
    ensure_active();
    const auto position = indexes.find(index_id);
    if (position == indexes.end()) {
        fail("NOT_FOUND", "index does not exist");
    }
    auto index = position->second;
    undo.push_back(UndoRecord{.kind = UndoKind::DROP_INDEX, .index = index});
    indexes.erase(position);
    ++index->generation;
}

std::vector<std::int64_t> Engine::list_index_ids() const {
    ensure_open();
    std::vector<std::int64_t> ids;
    ids.reserve(indexes.size());
    for (const auto& [index_id, index] : indexes) {
        (void)index;
        ids.push_back(index_id);
    }
    return ids;
}

}  // namespace db_hotpath

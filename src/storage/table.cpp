#include "storage/table.hpp"

#include <algorithm>
#include <limits>
#include <new>

#include "core/errors.hpp"
#include "storage/engine.hpp"

namespace db_hotpath {
namespace {

constexpr std::uint64_t kMaxRidPlusOne =
    static_cast<std::uint64_t>(INT64_MAX) + 1;

}  // namespace

TableStore::TableStore(std::shared_ptr<Engine> engine,
                       std::shared_ptr<TableData> data)
    : engine_(std::move(engine)),
      data_(std::move(data)),
      generation_(data_->generation) {}

std::int64_t TableStore::table_id() const noexcept {
    return data_->table_id;
}

const std::vector<TypeCode>& TableStore::column_types() const noexcept {
    return data_->column_types;
}

bool TableStore::is_closed() const noexcept {
    return closed_ || data_->generation != generation_ ||
           engine_->is_closed();
}

void TableStore::ensure_usable() const {
    if (is_closed()) {
        fail("CLOSED", "table handle is closed");
    }
}

void TableStore::ensure_writable() const {
    ensure_usable();
    engine_->ensure_active();
}

std::int64_t TableStore::insert(Row row) {
    ensure_writable();
    if (data_->next_rid > kMaxRidPlusOne ||
        data_->next_rid > static_cast<std::uint64_t>(INT64_MAX)) {
        fail("RESOURCE_EXHAUSTED", "no RowId remains for this table");
    }
    const std::int64_t rid = static_cast<std::int64_t>(data_->next_rid);
    ++data_->next_rid;
    engine_->rid_highwater_dirty_ = true;
    const std::size_t undo_size = engine_->undo.size();
    engine_->undo.push_back(
        UndoRecord{.kind = UndoKind::ERASE_ROW, .table = data_, .rid = rid});
    try {
        const auto [position, inserted] =
            data_->rows.emplace(rid, std::move(row));
        (void)position;
        if (!inserted) {
            engine_->undo.pop_back();
            fail("INTERNAL_ERROR", "allocated RowId already exists");
        }
    } catch (const std::bad_alloc&) {
        if (engine_->undo.size() > undo_size) {
            engine_->undo.pop_back();
        }
        fail("RESOURCE_EXHAUSTED", "cannot allocate table row");
    } catch (...) {
        if (engine_->undo.size() > undo_size) {
            engine_->undo.pop_back();
        }
        throw;
    }
    return rid;
}

std::vector<std::int64_t> TableStore::insert_many(std::vector<Row> rows) {
    ensure_writable();
    if (rows.empty()) {
        return {};
    }
    if (data_->next_rid > kMaxRidPlusOne) {
        fail("RESOURCE_EXHAUSTED", "no RowId remains for this table");
    }
    const std::uint64_t available = kMaxRidPlusOne - data_->next_rid;
    if (static_cast<std::uint64_t>(rows.size()) > available) {
        fail("RESOURCE_EXHAUSTED", "not enough RowIds for this batch");
    }

    std::vector<std::int64_t> rids;
    rids.reserve(rows.size());
    engine_->rid_highwater_dirty_ = true;
    const std::size_t undo_start = engine_->undo.size();
    try {
        engine_->undo.reserve(undo_start + rows.size());
    } catch (const std::bad_alloc&) {
        fail("RESOURCE_EXHAUSTED", "cannot allocate batch undo log");
    }

    std::size_t inserted_count = 0;
    try {
        for (std::size_t i = 0; i < rows.size(); ++i) {
            const std::int64_t rid =
                static_cast<std::int64_t>(data_->next_rid);
            ++data_->next_rid;
            engine_->undo.push_back(
                UndoRecord{.kind = UndoKind::ERASE_ROW, .table = data_, .rid = rid});
            const auto [position, inserted] =
                data_->rows.emplace(rid, std::move(rows[i]));
            (void)position;
            if (!inserted) {
                for (std::size_t j = 0; j < inserted_count; ++j) {
                    data_->rows.erase(rids[j]);
                }
                engine_->undo.resize(undo_start);
                fail("INTERNAL_ERROR", "allocated RowId already exists");
            }
            rids.push_back(rid);
            ++inserted_count;
        }
    } catch (const std::bad_alloc&) {
        for (std::size_t j = 0; j < inserted_count; ++j) {
            data_->rows.erase(rids[j]);
        }
        engine_->undo.resize(undo_start);
        fail("RESOURCE_EXHAUSTED", "cannot allocate table rows");
    } catch (...) {
        for (std::size_t j = 0; j < inserted_count; ++j) {
            data_->rows.erase(rids[j]);
        }
        engine_->undo.resize(undo_start);
        throw;
    }
    return rids;
}

std::optional<Row> TableStore::get(std::int64_t rid) const {
    ensure_usable();
    const auto position = data_->rows.find(rid);
    if (position == data_->rows.end()) {
        return std::nullopt;
    }
    return position->second;
}

std::vector<std::optional<Row>> TableStore::get_many(
    const std::vector<std::int64_t>& rids) const {
    ensure_usable();
    std::vector<std::optional<Row>> result;
    result.reserve(rids.size());
    for (const std::int64_t rid : rids) {
        const auto position = data_->rows.find(rid);
        if (position == data_->rows.end()) {
            result.emplace_back(std::nullopt);
        } else {
            result.emplace_back(position->second);
        }
    }
    return result;
}

bool TableStore::update(std::int64_t rid, Row row) {
    ensure_writable();
    const auto position = data_->rows.find(rid);
    if (position == data_->rows.end()) {
        return false;
    }
    try {
        UndoRecord record;
        record.kind = UndoKind::RESTORE_ROW;
        record.table = data_;
        record.rid = rid;
        record.row = position->second;
        engine_->undo.push_back(std::move(record));
    } catch (const std::bad_alloc&) {
        fail("RESOURCE_EXHAUSTED", "cannot allocate row update undo entry");
    }
    position->second = std::move(row);
    return true;
}

bool TableStore::erase(std::int64_t rid) {
    ensure_writable();
    const auto position = data_->rows.find(rid);
    if (position == data_->rows.end()) {
        return false;
    }
    try {
        UndoRecord record;
        record.kind = UndoKind::RESTORE_ROW;
        record.table = data_;
        record.rid = rid;
        record.row = position->second;
        engine_->undo.push_back(std::move(record));
    } catch (const std::bad_alloc&) {
        fail("RESOURCE_EXHAUSTED", "cannot allocate row delete undo entry");
    }
    data_->rows.erase(position);
    return true;
}

std::vector<std::pair<std::int64_t, Row>> TableStore::scan(
    std::optional<std::int64_t> after_rid,
    std::optional<std::int64_t> limit) const {
    ensure_usable();
    std::vector<std::pair<std::int64_t, Row>> result;
    if (limit.has_value() && *limit == 0) {
        return result;
    }
    auto position =
        after_rid.has_value() ? data_->rows.upper_bound(*after_rid)
                              : data_->rows.begin();
    if (limit.has_value()) {
        result.reserve(static_cast<std::size_t>(
            std::min<std::uint64_t>(static_cast<std::uint64_t>(*limit),
                                    data_->rows.size())));
    } else {
        result.reserve(data_->rows.size());
    }
    while (position != data_->rows.end()) {
        if (limit.has_value() &&
            result.size() >= static_cast<std::size_t>(*limit)) {
            break;
        }
        result.emplace_back(position->first, position->second);
        ++position;
    }
    return result;
}

std::uint64_t TableStore::count() const {
    ensure_usable();
    return static_cast<std::uint64_t>(data_->rows.size());
}

void TableStore::close() noexcept {
    closed_ = true;
}

}  // namespace db_hotpath

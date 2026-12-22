#pragma once

#include <cstdint>
#include <map>
#include <memory>
#include <optional>
#include <utility>
#include <vector>

#include "core/types.hpp"

namespace db_hotpath {

class Engine;

// Shared logical state of one physical table.  `generation` invalidates all
// previously issued handles when a table is dropped or a creation is undone;
// rollback can then restore the same object without reviving old handles.
struct TableData {
    std::int64_t table_id = 0;
    std::vector<TypeCode> column_types;
    std::map<std::int64_t, Row> rows;
    std::uint64_t next_rid = 1;
    std::uint64_t generation = 1;
};

class TableStore {
public:
    TableStore(std::shared_ptr<Engine> engine,
               std::shared_ptr<TableData> data);
    ~TableStore() = default;

    TableStore(const TableStore&) = delete;
    TableStore& operator=(const TableStore&) = delete;

    [[nodiscard]] std::int64_t table_id() const noexcept;
    [[nodiscard]] const std::vector<TypeCode>& column_types() const noexcept;
    [[nodiscard]] bool is_closed() const noexcept;

    void ensure_usable() const;
    void ensure_writable() const;

    [[nodiscard]] std::int64_t insert(Row row);
    [[nodiscard]] std::vector<std::int64_t> insert_many(
        std::vector<Row> rows);
    [[nodiscard]] std::optional<Row> get(std::int64_t rid) const;
    [[nodiscard]] std::vector<std::optional<Row>> get_many(
        const std::vector<std::int64_t>& rids) const;
    [[nodiscard]] bool update(std::int64_t rid, Row row);
    [[nodiscard]] bool erase(std::int64_t rid);
    [[nodiscard]] std::vector<std::pair<std::int64_t, Row>> scan(
        std::optional<std::int64_t> after_rid,
        std::optional<std::int64_t> limit) const;
    [[nodiscard]] std::uint64_t count() const;
    void close() noexcept;

private:
    std::shared_ptr<Engine> engine_;
    std::shared_ptr<TableData> data_;
    std::uint64_t generation_;
    bool closed_ = false;
};

}  // namespace db_hotpath

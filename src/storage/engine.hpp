#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "storage/table.hpp"

namespace db_hotpath {

class DirectoryLock;

enum class UndoKind {
    ERASE_ROW,
    RESTORE_ROW,
    CREATE_TABLE,
    DROP_TABLE,
};

struct UndoRecord {
    UndoKind kind = UndoKind::ERASE_ROW;
    std::shared_ptr<TableData> table;
    std::int64_t rid = 0;
    Row row;
};

// Engine owns the data directory, the transaction undo log and all committed
// or uncommitted table state.  It is intentionally single-threaded; Python
// serializes calls with its engine-level lock.
class Engine : public std::enable_shared_from_this<Engine> {
public:
    static std::shared_ptr<Engine> open(const std::string& utf8_directory);

    ~Engine();
    Engine(const Engine&) = delete;
    Engine& operator=(const Engine&) = delete;

    [[nodiscard]] bool is_closed() const noexcept {
        return closed_;
    }
    [[nodiscard]] bool in_transaction() const noexcept {
        return active_tx_;
    }

    void ensure_open() const;
    void ensure_active() const;

    void begin();
    void commit();
    void rollback();
    void close();

    [[nodiscard]] std::shared_ptr<TableStore> create_table(
        std::int64_t table_id, std::vector<TypeCode> column_types);
    [[nodiscard]] std::shared_ptr<TableStore> open_table(
        std::int64_t table_id, const std::vector<TypeCode>& column_types) const;
    void drop_table(std::int64_t table_id);
    [[nodiscard]] std::vector<std::int64_t> list_table_ids() const;

    // Invalidates every Engine and handle and releases the directory lock.
    // Safe to call repeatedly and from destructors.
    void shutdown_noexcept() noexcept;

    // Used only after an unrecoverable storage failure.  The engine is already
    // terminal-closed by the time this function throws.
    [[noreturn]] void terminal_error(const std::string& code,
                                     const std::string& message);

    // Internal state.  It is public only to the storage implementation and the
    // Python binding layer, never as Python attributes.
    std::filesystem::path directory;
    std::unique_ptr<DirectoryLock> lock;
    std::map<std::int64_t, std::shared_ptr<TableData>> tables;
    std::vector<UndoRecord> undo;
    bool closed_ = false;
    bool active_tx_ = false;
    bool rid_highwater_dirty_ = false;

private:
    Engine() = default;
    void rollback_pending();
};

}  // namespace db_hotpath

#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <vector>

#include "index/bplus_tree.hpp"
#include "storage/crypto.hpp"
#include "storage/table.hpp"

namespace db_hotpath {

class DirectoryLock;
class BPlusTreeIndex;
struct IndexData;

enum class UndoKind {
    ERASE_ROW,
    RESTORE_ROW,
    CREATE_TABLE,
    DROP_TABLE,
    ERASE_INDEX_ENTRY,
    RESTORE_INDEX_ENTRY,
    CREATE_INDEX,
    DROP_INDEX,
};

struct UndoRecord {
    UndoKind kind = UndoKind::ERASE_ROW;
    std::shared_ptr<TableData> table;
    std::shared_ptr<IndexData> index;
    std::int64_t rid = 0;
    Row row;
    Key key;
};

// IndexData owns the ordered map for one physical index.  Like TableData it
// uses a generation token so rollback can restore the object without reviving
// handles invalidated by drop_index().
struct IndexData {
    IndexData(std::int64_t id, std::vector<TypeCode> types, bool is_unique)
        : index_id(id),
          key_types(std::move(types)),
          unique(is_unique),
          tree(key_types) {}

    std::int64_t index_id = 0;
    std::vector<TypeCode> key_types;
    bool unique = false;
    BPlusTree tree;
    std::uint64_t generation = 1;
};

// Engine owns the data directory, the transaction undo log and all committed
// or uncommitted table state.  It is intentionally single-threaded; Python
// serializes calls with its engine-level lock.
class Engine : public std::enable_shared_from_this<Engine> {
public:
    static std::shared_ptr<Engine> open(
        const std::string& utf8_directory,
        const SecretKey* encryption_key = nullptr);

    ~Engine();
    Engine(const Engine&) = delete;
    Engine& operator=(const Engine&) = delete;

    [[nodiscard]] bool is_closed() const noexcept {
        return closed_;
    }
    [[nodiscard]] bool in_transaction() const noexcept {
        return active_tx_;
    }
    [[nodiscard]] const std::string& recovery_status() const noexcept {
        return recovery_status_;
    }
    [[nodiscard]] bool is_encrypted() const noexcept {
        return encrypted_;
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

    [[nodiscard]] std::shared_ptr<BPlusTreeIndex> create_index(
        std::int64_t index_id, std::vector<TypeCode> key_types, bool unique);
    [[nodiscard]] std::shared_ptr<BPlusTreeIndex> open_index(
        std::int64_t index_id, const std::vector<TypeCode>& key_types,
        bool unique) const;
    void drop_index(std::int64_t index_id);
    [[nodiscard]] std::vector<std::int64_t> list_index_ids() const;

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
    std::map<std::int64_t, std::shared_ptr<IndexData>> indexes;
    std::vector<UndoRecord> undo;
    bool closed_ = false;
    bool active_tx_ = false;
    bool rid_highwater_dirty_ = false;
    bool encrypted_ = false;
    std::optional<SecretKey> encryption_key_;
    std::string recovery_status_ = "clean";
    std::uint64_t wal_next_sequence_ = 1;
    bool wal_last_record_clean_ = false;

private:
    Engine() = default;
    void rollback_pending();
    void persist_current_state();
};

}  // namespace db_hotpath

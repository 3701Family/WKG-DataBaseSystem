#include "storage/engine.hpp"

#include <filesystem>
#include <new>
#include <system_error>
#include <utility>

#include "core/errors.hpp"
#include "storage/snapshot.hpp"
#include "storage/wal.hpp"

namespace db_hotpath {

std::shared_ptr<Engine> Engine::open(const std::string& utf8_directory,
                                     const SecretKey* encryption_key) {
    if (utf8_directory.empty()) {
        fail("INVALID_ARGUMENT", "data_dir must not be empty");
    }
    std::shared_ptr<Engine> engine;
    DirectoryLock acquired_lock;
    try {
        const std::filesystem::path requested(std::u8string(
            reinterpret_cast<const char8_t*>(utf8_directory.data()),
            utf8_directory.size()));
        std::error_code error;
        const bool already_exists = std::filesystem::exists(requested, error);
        if (error) {
            fail("IO_ERROR",
                 "cannot inspect data directory: " + error.message());
        }
        if (already_exists) {
            if (!std::filesystem::is_directory(requested, error) || error) {
                fail("IO_ERROR", "data_dir exists but is not a directory");
            }
        } else {
            std::filesystem::create_directories(requested, error);
            if (error) {
                fail("IO_ERROR",
                     "cannot create data directory: " + error.message());
            }
            if (!std::filesystem::is_directory(requested, error) || error) {
                fail("IO_ERROR", "data_dir is not a directory");
            }
        }
        const std::filesystem::path absolute =
            std::filesystem::absolute(requested, error);
        const std::filesystem::path directory = error ? requested : absolute;
        error.clear();

        bool had_entries_before_lock = false;
        {
            std::error_code scan_error;
            std::filesystem::directory_iterator iterator(requested,
                                                          scan_error);
            if (scan_error) {
                fail("IO_ERROR",
                     "cannot inspect data directory: " + scan_error.message());
            }
            const std::filesystem::directory_iterator end;
            if (iterator != end) {
                had_entries_before_lock = true;
            }
        }

        acquired_lock = DirectoryLock::acquire(directory);
        engine = std::shared_ptr<Engine>(new Engine());
        engine->directory = directory;
        engine->lock =
            std::make_unique<DirectoryLock>(std::move(acquired_lock));

        const bool marker_exists = encryption_marker_exists(directory);
        std::error_code inspect_error;
        const bool snapshot_exists =
            std::filesystem::exists(directory / "hotpath.snapshot",
                                    inspect_error);
        if (inspect_error) {
            fail("IO_ERROR", "cannot inspect data directory");
        }
        const bool wal_exists =
            std::filesystem::exists(directory / "hotpath.wal", inspect_error);
        if (inspect_error) {
            fail("IO_ERROR", "cannot inspect data directory");
        }
        if (encryption_key != nullptr) {
            if (marker_exists) {
                if (!verify_encryption_marker(directory, *encryption_key)) {
                    fail("WRONG_ENCRYPTION_KEY",
                         "encryption key verification failed");
                }
                engine->encryption_key_.emplace();
                engine->encryption_key_->copy_from(*encryption_key);
                engine->encrypted_ = true;
            } else if (had_entries_before_lock || snapshot_exists ||
                       wal_exists) {
                fail("ENCRYPTION_STATE_MISMATCH",
                     "cannot enable encryption on an existing plaintext "
                     "directory");
            } else {
                create_encryption_marker(directory, *encryption_key);
                engine->encryption_key_.emplace();
                engine->encryption_key_->copy_from(*encryption_key);
                engine->encrypted_ = true;
            }
        } else if (marker_exists) {
            fail("ENCRYPTION_REQUIRED",
                 "an encryption key is required for this data directory");
        }

        const SecretKey* active_key =
            engine->encrypted_ ? &*engine->encryption_key_ : nullptr;
        const WalRecovery recovered = scan_wal(directory, active_key);
        if (recovered.last_state.has_value()) {
            deserialize_state(*recovered.last_state, *engine);
        } else if (engine->encrypted_) {
            if (snapshot_exists) {
                fail("INTERNAL_ERROR",
                     "encrypted storage contains unexpected plaintext data");
            }
        } else {
            load_snapshot(*engine);
        }
        engine->recovery_status_ = recovered.recovery_status;
        engine->wal_next_sequence_ = recovered.next_sequence;
        engine->wal_last_record_clean_ = recovered.last_record_clean;
        finalize_wal(directory, recovered);
        return engine;
    } catch (const HotpathError&) {
        if (engine) {
            engine->shutdown_noexcept();
        }
        throw;
    } catch (const std::bad_alloc&) {
        if (engine) {
            engine->shutdown_noexcept();
        }
        fail("RESOURCE_EXHAUSTED",
             "not enough memory to open the data directory");
    } catch (const std::filesystem::filesystem_error& exception) {
        if (engine) {
            engine->shutdown_noexcept();
        }
        fail("IO_ERROR", exception.what());
    } catch (const std::exception& exception) {
        if (engine) {
            engine->shutdown_noexcept();
        }
        fail("INTERNAL_ERROR",
             std::string("cannot open data directory: ") + exception.what());
    } catch (...) {
        if (engine) {
            engine->shutdown_noexcept();
        }
        fail("INTERNAL_ERROR", "cannot open data directory");
    }
}

Engine::~Engine() {
    shutdown_noexcept();
}

void Engine::ensure_open() const {
    if (closed_) {
        fail("CLOSED", "engine is closed");
    }
}

void Engine::ensure_active() const {
    ensure_open();
    if (!active_tx_) {
        fail("NO_ACTIVE_TRANSACTION", "no active transaction");
    }
}

void Engine::begin() {
    ensure_open();
    if (active_tx_) {
        fail("TRANSACTION_ALREADY_ACTIVE",
             "a transaction is already active");
    }
    undo.clear();
    active_tx_ = true;
}

void Engine::persist_current_state() {
    const std::vector<std::uint8_t> payload = serialize_state(*this);
    const SecretKey* key = encrypted_ ? &*encryption_key_ : nullptr;
    append_wal_state(directory, wal_next_sequence_, payload, key);
    ++wal_next_sequence_;
    wal_last_record_clean_ = false;
}

void Engine::commit() {
    ensure_open();
    if (!active_tx_) {
        fail("NO_ACTIVE_TRANSACTION", "no active transaction to commit");
    }
    if (undo.empty() && !rid_highwater_dirty_) {
        undo.clear();
        active_tx_ = false;
        return;
    }
    try {
        persist_current_state();
    } catch (const HotpathError& exception) {
        const std::string code = exception.code();
        const std::string message = exception.message();
        shutdown_noexcept();
        throw HotpathError(code, "commit failed: " + message);
    } catch (const std::bad_alloc&) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "commit failed: memory allocation error");
    } catch (const std::exception& exception) {
        const std::string message = exception.what();
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "commit failed: " + message);
    } catch (...) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "commit failed with an unknown error");
    }
    undo.clear();
    rid_highwater_dirty_ = false;
    active_tx_ = false;
}

void Engine::rollback_pending() {
    try {
        for (auto position = undo.rbegin(); position != undo.rend();
             ++position) {
            UndoRecord& record = *position;
            switch (record.kind) {
                case UndoKind::ERASE_ROW:
                    record.table->rows.erase(record.rid);
                    break;
                case UndoKind::RESTORE_ROW: {
                    record.table->rows.insert_or_assign(
                        record.rid, std::move(record.row));
                    break;
                }
                case UndoKind::CREATE_TABLE:
                    tables.erase(record.table->table_id);
                    ++record.table->generation;
                    break;
                case UndoKind::DROP_TABLE: {
                    const auto [inserted_position, inserted] = tables.emplace(
                        record.table->table_id, record.table);
                    (void)inserted_position;
                    if (!inserted) {
                        fail("INTERNAL_ERROR",
                             "rollback found a duplicate table id");
                    }
                    ++record.table->generation;
                    break;
                }
                case UndoKind::ERASE_INDEX_ENTRY:
                    if (!record.index->tree.erase(record.key, record.rid)) {
                        fail("INTERNAL_ERROR",
                             "rollback could not erase an index entry");
                    }
                    break;
                case UndoKind::RESTORE_INDEX_ENTRY:
                    if (!record.index->tree.insert(record.key, record.rid)) {
                        fail("INTERNAL_ERROR",
                             "rollback could not restore an index entry");
                    }
                    break;
                case UndoKind::CREATE_INDEX:
                    indexes.erase(record.index->index_id);
                    ++record.index->generation;
                    break;
                case UndoKind::DROP_INDEX: {
                    const auto [inserted_position, inserted] = indexes.emplace(
                        record.index->index_id, record.index);
                    (void)inserted_position;
                    if (!inserted) {
                        fail("INTERNAL_ERROR",
                             "rollback found a duplicate index id");
                    }
                    ++record.index->generation;
                    break;
                }
            }
        }
        undo.clear();
        if (rid_highwater_dirty_) {
            persist_current_state();
            rid_highwater_dirty_ = false;
        }
        active_tx_ = false;
    } catch (const HotpathError& exception) {
        const std::string code = exception.code();
        const std::string message = exception.message();
        shutdown_noexcept();
        throw HotpathError(code, "rollback failed: " + message);
    } catch (const std::bad_alloc&) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "rollback failed: memory allocation error");
    } catch (const std::exception& exception) {
        const std::string message = exception.what();
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "rollback failed: " + message);
    } catch (...) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "rollback failed with an unknown error");
    }
}

void Engine::rollback() {
    ensure_open();
    if (!active_tx_) {
        fail("NO_ACTIVE_TRANSACTION", "no active transaction to roll back");
    }
    rollback_pending();
}

void Engine::close() {
    if (closed_) {
        return;
    }
    try {
        if (active_tx_) {
            // rollback_pending terminal-closes on failure; let that error
            // reach Python while keeping close() itself safe to call again.
            rollback_pending();
        }
        if (!wal_last_record_clean_) {
            const SecretKey* key = encrypted_ ? &*encryption_key_ : nullptr;
            append_wal_clean(directory, wal_next_sequence_, key);
            ++wal_next_sequence_;
            wal_last_record_clean_ = true;
        }
    } catch (const HotpathError& exception) {
        const std::string code = exception.code();
        const std::string message = exception.message();
        shutdown_noexcept();
        throw HotpathError(code, message);
    } catch (const std::bad_alloc&) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "close failed: memory allocation error");
    } catch (const std::exception& exception) {
        const std::string message = exception.what();
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "close failed: " + message);
    } catch (...) {
        shutdown_noexcept();
        fail("INTERNAL_ERROR", "close failed with an unknown error");
    }
    shutdown_noexcept();
}

void Engine::shutdown_noexcept() noexcept {
    closed_ = true;
    active_tx_ = false;
    rid_highwater_dirty_ = false;
    undo.clear();
    tables.clear();
    indexes.clear();
    if (encryption_key_.has_value()) {
        encryption_key_->clear();
        encryption_key_.reset();
    }
    if (lock) {
        lock->release();
    }
}

void Engine::terminal_error(const std::string& code,
                            const std::string& message) {
    shutdown_noexcept();
    throw HotpathError(code, message);
}

std::shared_ptr<TableStore> Engine::create_table(
    std::int64_t table_id, std::vector<TypeCode> column_types) {
    ensure_open();
    ensure_active();
    if (tables.find(table_id) != tables.end()) {
        fail("ALREADY_EXISTS", "table id already exists");
    }

    auto table = std::make_shared<TableData>();
    table->table_id = table_id;
    table->column_types = std::move(column_types);
    // Allocate the returned handle before changing the transaction state.
    auto handle = std::make_shared<TableStore>(shared_from_this(), table);
    const std::size_t undo_size = undo.size();
    undo.push_back(
        UndoRecord{.kind = UndoKind::CREATE_TABLE, .table = table});
    try {
        const auto [position, inserted] = tables.emplace(table_id, table);
        (void)position;
        if (!inserted) {
            undo.pop_back();
            fail("ALREADY_EXISTS", "table id already exists");
        }
    } catch (const std::bad_alloc&) {
        if (undo.size() > undo_size) {
            undo.pop_back();
        }
        fail("RESOURCE_EXHAUSTED", "cannot allocate table metadata");
    } catch (...) {
        if (undo.size() > undo_size) {
            undo.pop_back();
        }
        throw;
    }
    return handle;
}

std::shared_ptr<TableStore> Engine::open_table(
    std::int64_t table_id, const std::vector<TypeCode>& column_types) const {
    ensure_open();
    const auto position = tables.find(table_id);
    if (position == tables.end()) {
        fail("NOT_FOUND", "table does not exist");
    }
    if (position->second->column_types != column_types) {
        fail("SCHEMA_MISMATCH",
             "table column types do not match the stored schema");
    }
    auto self = std::const_pointer_cast<Engine>(shared_from_this());
    return std::make_shared<TableStore>(std::move(self), position->second);
}

void Engine::drop_table(std::int64_t table_id) {
    ensure_open();
    ensure_active();
    const auto position = tables.find(table_id);
    if (position == tables.end()) {
        fail("NOT_FOUND", "table does not exist");
    }
    auto table = position->second;
    undo.push_back(UndoRecord{.kind = UndoKind::DROP_TABLE, .table = table});
    tables.erase(position);
    ++table->generation;
}

std::vector<std::int64_t> Engine::list_table_ids() const {
    ensure_open();
    std::vector<std::int64_t> ids;
    ids.reserve(tables.size());
    for (const auto& [table_id, table] : tables) {
        (void)table;
        ids.push_back(table_id);
    }
    return ids;
}

}  // namespace db_hotpath

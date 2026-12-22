#pragma once

#include <filesystem>
#include <cstdint>
#include <vector>

#include "storage/crypto.hpp"

namespace db_hotpath {

class Engine;

// Exclusive ownership of one data directory, enforced both in-process and
// across processes by the operating system.
class DirectoryLock {
public:
    static DirectoryLock acquire(const std::filesystem::path& directory);

    DirectoryLock() noexcept = default;
    ~DirectoryLock();

    DirectoryLock(const DirectoryLock&) = delete;
    DirectoryLock& operator=(const DirectoryLock&) = delete;
    DirectoryLock(DirectoryLock&& other) noexcept;
    DirectoryLock& operator=(DirectoryLock&& other) noexcept;

    void release() noexcept;

private:
#ifdef _WIN32
    void* handle_ = nullptr;
#else
    int descriptor_ = -1;
#endif
};

// Serializes the complete current physical state (tables, indexes and RID
// high-water marks) into the self-checking snapshot payload used by WAL.
[[nodiscard]] std::vector<std::uint8_t> serialize_state(const Engine& engine);

// Parses and validates a snapshot payload, replacing the in-memory state.
void deserialize_state(const std::vector<std::uint8_t>& bytes, Engine& engine);

// Loads a legacy API v1 plaintext snapshot, used as the base when no WAL data
// frame exists yet.
void load_snapshot(Engine& engine);

// Encrypted-directory marker helpers.  The marker contains only an
// authenticated verifier block, never the key or plaintext database data.
[[nodiscard]] bool encryption_marker_exists(
    const std::filesystem::path& directory);
void create_encryption_marker(const std::filesystem::path& directory,
                              const SecretKey& key);
[[nodiscard]] bool verify_encryption_marker(
    const std::filesystem::path& directory, const SecretKey& key);

}  // namespace db_hotpath

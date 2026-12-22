#pragma once

#include <filesystem>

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

// Loads the committed snapshot if it exists.  Missing snapshot means a new
// empty directory; malformed state raises HotpathError(INTERNAL_ERROR).
void load_snapshot(Engine& engine);

// Writes a complete new snapshot and atomically replaces the old one.
void write_snapshot(const Engine& engine);

}  // namespace db_hotpath

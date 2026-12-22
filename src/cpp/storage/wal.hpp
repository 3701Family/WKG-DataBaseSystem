#pragma once

#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <vector>

#include "storage/crypto.hpp"

namespace db_hotpath {

struct WalRecovery {
    std::string recovery_status = "clean";
    std::optional<std::vector<std::uint8_t>> last_state;
    std::size_t valid_end = 0;
    std::uint64_t next_sequence = 1;
    bool needs_header_reset = false;
    bool torn_tail = false;
    bool last_record_clean = false;
};

// Read-only validation of the WAL.  Corruption raises INTERNAL_ERROR; an
// incomplete trailing record is reported as torn_tail and is not applied.
[[nodiscard]] WalRecovery scan_wal(
    const std::filesystem::path& directory,
    const SecretKey* encryption_key = nullptr);

// Creates/resets the WAL header when needed and truncates a torn tail.  It is
// called only after the recovered state was parsed successfully.
void finalize_wal(const std::filesystem::path& directory,
                  const WalRecovery& recovery);

// Write-ahead log append operations.  Both return only after the frame has
// been written and fsync/FlushFileBuffers has completed successfully.
void append_wal_state(const std::filesystem::path& directory,
                      std::uint64_t sequence,
                      const std::vector<std::uint8_t>& state_payload,
                      const SecretKey* encryption_key = nullptr);
void append_wal_clean(const std::filesystem::path& directory,
                      std::uint64_t sequence,
                      const SecretKey* encryption_key = nullptr);

}  // namespace db_hotpath

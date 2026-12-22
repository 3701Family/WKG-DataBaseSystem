#include "storage/wal.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <limits>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

#include "core/errors.hpp"

namespace db_hotpath {
namespace {

constexpr std::array<std::uint8_t, 8> kWalMagic = {'D', 'B', 'H', 'P',
                                                   'W', 'A', 'L', '1'};
constexpr std::array<std::uint8_t, 8> kFrameMagic = {'D', 'B', 'H', 'P',
                                                     'F', 'R', 'M', '1'};
constexpr std::uint32_t kWalFormatVersion = 1;
constexpr std::size_t kWalHeaderSize = 24;
constexpr std::size_t kFrameHeaderSize = 52;
constexpr std::size_t kFrameFooterSize = 16;
constexpr std::uint64_t kPlainFooterMarker = 0x44424850464F4F54ULL;
constexpr std::uint8_t kFrameData = 1;
constexpr std::uint8_t kFrameClean = 2;
constexpr const char* kWalName = "hotpath.wal";

[[noreturn]] void corrupt_wal() {
    fail("INTERNAL_ERROR", "write-ahead log integrity check failed");
}

std::string system_error_text(
#ifdef _WIN32
    unsigned long error
#else
    int error
#endif
) {
#ifdef _WIN32
    return std::system_category().message(static_cast<int>(error));
#else
    return std::generic_category().message(error);
#endif
}

std::uint64_t fnv1a64(const std::uint8_t* data, std::size_t size) noexcept {
    std::uint64_t hash = 1469598103934665603ULL;
    for (std::size_t i = 0; i < size; ++i) {
        hash ^= data[i];
        hash *= 1099511628211ULL;
    }
    return hash;
}

std::uint32_t read_u32(const std::uint8_t* data) noexcept {
    return static_cast<std::uint32_t>(data[0]) |
           (static_cast<std::uint32_t>(data[1]) << 8) |
           (static_cast<std::uint32_t>(data[2]) << 16) |
           (static_cast<std::uint32_t>(data[3]) << 24);
}

std::uint64_t read_u64(const std::uint8_t* data) noexcept {
    std::uint64_t value = 0;
    for (int shift = 0; shift < 64; shift += 8) {
        value |= static_cast<std::uint64_t>(data[shift / 8]) << shift;
    }
    return value;
}

void write_u32(std::uint8_t* data, std::uint32_t value) noexcept {
    for (int shift = 0; shift < 32; shift += 8) {
        data[shift / 8] = static_cast<std::uint8_t>(value >> shift);
    }
}

void write_u64(std::uint8_t* data, std::uint64_t value) noexcept {
    for (int shift = 0; shift < 64; shift += 8) {
        data[shift / 8] = static_cast<std::uint8_t>(value >> shift);
    }
}

std::array<std::uint8_t, kWalHeaderSize> make_wal_header() {
    std::array<std::uint8_t, kWalHeaderSize> header{};
    std::copy(kWalMagic.begin(), kWalMagic.end(), header.begin());
    write_u32(header.data() + 8, kWalFormatVersion);
    write_u32(header.data() + 12, 0);
    write_u64(header.data() + 16,
              fnv1a64(header.data(), kWalHeaderSize - 8));
    return header;
}

bool valid_wal_header(const std::uint8_t* data) noexcept {
    return std::equal(kWalMagic.begin(), kWalMagic.end(), data) &&
           read_u32(data + 8) == kWalFormatVersion &&
           read_u64(data + 16) == fnv1a64(data, kWalHeaderSize - 8);
}

std::vector<std::uint8_t> read_wal_file(
    const std::filesystem::path& path) {
    std::error_code error;
    const auto size = std::filesystem::file_size(path, error);
    if (error) {
        fail("IO_ERROR", "cannot read write-ahead log");
    }
    if (size > static_cast<std::uintmax_t>(
                   std::numeric_limits<std::size_t>::max()) ||
        size > static_cast<std::uintmax_t>(
                   std::numeric_limits<std::streamsize>::max())) {
        fail("RESOURCE_EXHAUSTED", "write-ahead log is too large");
    }
    std::vector<std::uint8_t> bytes(static_cast<std::size_t>(size));
    std::ifstream input(path, std::ios::binary);
    if (!input) {
        fail("IO_ERROR", "cannot open write-ahead log");
    }
    if (!bytes.empty() &&
        !input.read(reinterpret_cast<char*>(bytes.data()),
                    static_cast<std::streamsize>(bytes.size()))) {
        fail("IO_ERROR", "cannot read write-ahead log");
    }
    return bytes;
}

void write_whole_durable(const std::filesystem::path& path,
                         const std::vector<std::uint8_t>& data) {
#ifdef _WIN32
    HANDLE handle =
        CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) {
        fail("IO_ERROR", "cannot create write-ahead log: " +
                             system_error_text(GetLastError()));
    }
    std::size_t offset = 0;
    bool good = true;
    while (offset < data.size()) {
        const std::size_t chunk =
            std::min<std::size_t>(data.size() - offset, 1U << 30);
        DWORD written = 0;
        if (!WriteFile(handle, data.data() + offset,
                       static_cast<DWORD>(chunk), &written, nullptr) ||
            written == 0) {
            good = false;
            break;
        }
        offset += written;
    }
    if (good && !FlushFileBuffers(handle)) {
        good = false;
    }
    const DWORD error = good ? ERROR_SUCCESS : GetLastError();
    if (!CloseHandle(handle) && good) {
        good = false;
    }
    if (!good) {
        fail("IO_ERROR", "cannot persist write-ahead log header: " +
                             system_error_text(error));
    }
#else
    const int descriptor =
        ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (descriptor < 0) {
        fail("IO_ERROR", "cannot create write-ahead log");
    }
    std::size_t offset = 0;
    bool good = true;
    int error = 0;
    while (offset < data.size()) {
        const ssize_t written =
            ::write(descriptor, data.data() + offset, data.size() - offset);
        if (written < 0) {
            if (errno == EINTR) {
                continue;
            }
            good = false;
            error = errno;
            break;
        }
        offset += static_cast<std::size_t>(written);
    }
    if (good && ::fsync(descriptor) != 0) {
        good = false;
        error = errno;
    }
    if (::close(descriptor) != 0 && good) {
        good = false;
        error = errno;
    }
    if (!good) {
        fail("IO_ERROR", "cannot persist write-ahead log header: " +
                             system_error_text(error));
    }
#endif
}

void atomic_replace_file(const std::filesystem::path& source,
                         const std::filesystem::path& destination) {
#ifdef _WIN32
    if (!MoveFileExW(source.c_str(), destination.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        fail("IO_ERROR", "cannot install write-ahead log header: " +
                             system_error_text(GetLastError()));
    }
#else
    if (::rename(source.c_str(), destination.c_str()) != 0) {
        fail("IO_ERROR", "cannot install write-ahead log header: " +
                             system_error_text(errno));
    }
#endif
}

void truncate_durable(const std::filesystem::path& path,
                      std::uint64_t size) {
#ifdef _WIN32
    HANDLE handle =
        CreateFileW(path.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                    OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) {
        fail("IO_ERROR", "cannot open write-ahead log for recovery");
    }
    LARGE_INTEGER position{};
    position.QuadPart = static_cast<LONGLONG>(size);
    bool good = SetFilePointerEx(handle, position, nullptr, FILE_BEGIN) != 0 &&
                SetEndOfFile(handle) != 0 && FlushFileBuffers(handle) != 0;
    const DWORD error = good ? ERROR_SUCCESS : GetLastError();
    if (!CloseHandle(handle) && good) {
        good = false;
    }
    if (!good) {
        fail("IO_ERROR", "cannot finalize write-ahead log recovery: " +
                             system_error_text(error));
    }
#else
    const int descriptor = ::open(path.c_str(), O_RDWR);
    if (descriptor < 0) {
        fail("IO_ERROR", "cannot open write-ahead log for recovery");
    }
    bool good = ::ftruncate(descriptor, static_cast<off_t>(size)) == 0 &&
                ::fsync(descriptor) == 0;
    const int error = errno;
    if (::close(descriptor) != 0 && good) {
        good = false;
    }
    if (!good) {
        fail("IO_ERROR", "cannot finalize write-ahead log recovery: " +
                             system_error_text(error));
    }
#endif
}

std::vector<std::uint8_t> make_frame(std::uint8_t type,
                                     std::uint64_t sequence,
                                     const std::vector<std::uint8_t>& payload,
                                     const SecretKey* key) {
    if (payload.size() >
        static_cast<std::size_t>(std::numeric_limits<std::uint64_t>::max())) {
        fail("RESOURCE_EXHAUSTED", "write-ahead log record is too large");
    }
    std::vector<std::uint8_t> frame;
    frame.resize(kFrameHeaderSize + payload.size() + kFrameFooterSize);
    std::copy(kFrameMagic.begin(), kFrameMagic.end(), frame.begin());
    write_u32(frame.data() + 8, 1);
    frame[12] = type;
    write_u64(frame.data() + 16, sequence);
    write_u64(frame.data() + 24,
              static_cast<std::uint64_t>(payload.size()));
    std::uint8_t* footer = frame.data() + kFrameHeaderSize + payload.size();
    if (key == nullptr) {
        // Bytes 32..43 hold the nonce (zero in plaintext mode).
        write_u64(frame.data() + 44,
                  fnv1a64(frame.data(), kFrameHeaderSize - 8));
        if (!payload.empty()) {
            std::copy(payload.begin(), payload.end(),
                      frame.begin() +
                          static_cast<std::ptrdiff_t>(kFrameHeaderSize));
        }
        write_u64(footer, fnv1a64(payload.data(), payload.size()));
        write_u64(footer + 8, kPlainFooterMarker);
        return frame;
    }
    std::array<std::uint8_t, kAeadNonceBytes> nonce{};
    std::array<std::uint8_t, kAeadTagBytes> tag{};
    std::vector<std::uint8_t> ciphertext;
    const std::span<const std::uint8_t> aad(frame.data(), 32);
    if (!aead_seal(*key, aad, payload, nonce, ciphertext, tag) ||
        ciphertext.size() != payload.size()) {
        fail("INTERNAL_ERROR", "cannot encrypt write-ahead log record");
    }
    std::copy(nonce.begin(), nonce.end(), frame.begin() + 32);
    write_u64(frame.data() + 44,
              fnv1a64(frame.data(), kFrameHeaderSize - 8));
    if (!ciphertext.empty()) {
        std::copy(ciphertext.begin(), ciphertext.end(),
                  frame.begin() +
                      static_cast<std::ptrdiff_t>(kFrameHeaderSize));
    }
    std::copy(tag.begin(), tag.end(), footer);
    return frame;
}

void append_frame_durable(const std::filesystem::path& path,
                          const std::vector<std::uint8_t>& frame) {
#ifdef _WIN32
    HANDLE handle =
        CreateFileW(path.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                    OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) {
        fail("IO_ERROR", "cannot open write-ahead log for append");
    }
    LARGE_INTEGER size{};
    if (!GetFileSizeEx(handle, &size) ||
        size.QuadPart < static_cast<LONGLONG>(kWalHeaderSize)) {
        CloseHandle(handle);
        fail("IO_ERROR", "write-ahead log header is missing");
    }
    LARGE_INTEGER zero{};
    bool good = SetFilePointerEx(handle, zero, nullptr, FILE_END) != 0;
    std::size_t offset = 0;
    while (good && offset < frame.size()) {
        const std::size_t chunk =
            std::min<std::size_t>(frame.size() - offset, 1U << 30);
        DWORD written = 0;
        if (!WriteFile(handle, frame.data() + offset,
                       static_cast<DWORD>(chunk), &written, nullptr) ||
            written == 0) {
            good = false;
            break;
        }
        offset += written;
    }
    if (good && !FlushFileBuffers(handle)) {
        good = false;
    }
    const DWORD error = good ? ERROR_SUCCESS : GetLastError();
    if (!CloseHandle(handle) && good) {
        good = false;
    }
    if (!good) {
        fail("IO_ERROR", "write-ahead log append failed: " +
                             system_error_text(error));
    }
#else
    const int descriptor = ::open(path.c_str(), O_RDWR);
    if (descriptor < 0) {
        fail("IO_ERROR", "cannot open write-ahead log for append");
    }
    const off_t end = ::lseek(descriptor, 0, SEEK_END);
    bool good = end >= static_cast<off_t>(kWalHeaderSize);
    int error = good ? 0 : EIO;
    std::size_t offset = 0;
    while (good && offset < frame.size()) {
        const ssize_t written =
            ::write(descriptor, frame.data() + offset, frame.size() - offset);
        if (written < 0) {
            if (errno == EINTR) {
                continue;
            }
            good = false;
            error = errno;
            break;
        }
        offset += static_cast<std::size_t>(written);
    }
    if (good && ::fsync(descriptor) != 0) {
        good = false;
        error = errno;
    }
    if (::close(descriptor) != 0 && good) {
        good = false;
    }
    if (!good) {
        fail("IO_ERROR", "write-ahead log append failed: " +
                             system_error_text(error));
    }
#endif
}

}  // namespace

WalRecovery scan_wal(const std::filesystem::path& directory,
                     const SecretKey* encryption_key) {
    const std::filesystem::path path = directory / kWalName;
    std::error_code error;
    const bool exists = std::filesystem::exists(path, error);
    if (error) {
        fail("IO_ERROR", "cannot inspect write-ahead log");
    }
    WalRecovery result;
    if (!exists) {
        result.needs_header_reset = true;
        return result;
    }
    const std::vector<std::uint8_t> bytes = read_wal_file(path);
    if (bytes.size() < kWalHeaderSize) {
        corrupt_wal();
    }
    if (!valid_wal_header(bytes.data())) {
        corrupt_wal();
    }
    result.valid_end = kWalHeaderSize;
    std::size_t offset = kWalHeaderSize;
    std::uint64_t expected_sequence = 1;
    bool last_record_clean = false;
    bool has_record = false;
    while (offset < bytes.size()) {
        const std::size_t remaining = bytes.size() - offset;
        if (remaining < kFrameHeaderSize) {
            result.torn_tail = true;
            break;
        }
        const std::uint8_t* header = bytes.data() + offset;
        if (!std::equal(kFrameMagic.begin(), kFrameMagic.end(), header) ||
            read_u32(header + 8) != 1 ||
            read_u64(header + 44) !=
                fnv1a64(header, kFrameHeaderSize - 8)) {
            corrupt_wal();
        }
        const std::uint8_t type = header[12];
        if (type != kFrameData && type != kFrameClean) {
            corrupt_wal();
        }
        if (header[13] != 0 || header[14] != 0 || header[15] != 0) {
            corrupt_wal();
        }
        const std::uint64_t sequence = read_u64(header + 16);
        const std::uint64_t payload_length = read_u64(header + 24);
        if (sequence != expected_sequence) {
            corrupt_wal();
        }
        if (remaining < kFrameHeaderSize + kFrameFooterSize) {
            result.torn_tail = true;
            break;
        }
        const std::size_t available_payload =
            remaining - kFrameHeaderSize - kFrameFooterSize;
        if (payload_length > static_cast<std::uint64_t>(available_payload)) {
            result.torn_tail = true;
            break;
        }
        const std::size_t payload_size =
            static_cast<std::size_t>(payload_length);
        const std::uint8_t* payload = header + kFrameHeaderSize;
        const std::uint8_t* footer = payload + payload_size;
        if (encryption_key == nullptr) {
            if ((type == kFrameClean && payload_size != 0) ||
                (type == kFrameData && payload_size == 0)) {
                corrupt_wal();
            }
            if (read_u64(footer + 8) != kPlainFooterMarker ||
                read_u64(footer) != fnv1a64(payload, payload_size)) {
                corrupt_wal();
            }
            if (type == kFrameData) {
                result.last_state.emplace(payload, payload + payload_size);
                last_record_clean = false;
            } else {
                last_record_clean = true;
            }
        } else {
            std::vector<std::uint8_t> plaintext;
            const std::span<const std::uint8_t> aad(header, 32);
            const std::span<const std::uint8_t> nonce(header + 32,
                                                       kAeadNonceBytes);
            const std::span<const std::uint8_t> ciphertext(payload,
                                                           payload_size);
            const std::span<const std::uint8_t> tag(footer, kAeadTagBytes);
            if (!aead_open(*encryption_key, aad, nonce, ciphertext, tag,
                           plaintext)) {
                fail("WRONG_ENCRYPTION_KEY",
                     "write-ahead log authentication failed");
            }
            if ((type == kFrameClean && !plaintext.empty()) ||
                (type == kFrameData && plaintext.empty())) {
                corrupt_wal();
            }
            if (type == kFrameData) {
                result.last_state = std::move(plaintext);
                last_record_clean = false;
            } else {
                last_record_clean = true;
            }
        }
        has_record = true;
        ++expected_sequence;
        offset += kFrameHeaderSize + payload_size + kFrameFooterSize;
        result.valid_end = offset;
    }
    result.next_sequence = expected_sequence;
    result.last_record_clean = has_record && last_record_clean;
    result.recovery_status =
        has_record && !last_record_clean ? "recovered" : "clean";
    return result;
}

void finalize_wal(const std::filesystem::path& directory,
                  const WalRecovery& recovery) {
    const std::filesystem::path path = directory / kWalName;
    if (recovery.needs_header_reset) {
        const auto header = make_wal_header();
        const std::filesystem::path temporary =
            directory / "hotpath.wal.init";
        try {
            write_whole_durable(
                temporary,
                std::vector<std::uint8_t>(header.begin(), header.end()));
            atomic_replace_file(temporary, path);
        } catch (...) {
            std::error_code ignored;
            std::filesystem::remove(temporary, ignored);
            throw;
        }
        return;
    }
    std::error_code error;
    const auto size = std::filesystem::file_size(path, error);
    if (error) {
        fail("IO_ERROR", "cannot inspect write-ahead log size");
    }
    if (size < recovery.valid_end) {
        corrupt_wal();
    }
    if (static_cast<std::uint64_t>(size) > recovery.valid_end) {
        truncate_durable(path, recovery.valid_end);
    }
}

void append_wal_state(const std::filesystem::path& directory,
                      std::uint64_t sequence,
                      const std::vector<std::uint8_t>& state_payload,
                      const SecretKey* encryption_key) {
    const auto frame =
        make_frame(kFrameData, sequence, state_payload, encryption_key);
    append_frame_durable(directory / kWalName, frame);
}

void append_wal_clean(const std::filesystem::path& directory,
                      std::uint64_t sequence,
                      const SecretKey* encryption_key) {
    const auto frame = make_frame(kFrameClean, sequence, {}, encryption_key);
    append_frame_durable(directory / kWalName, frame);
}

}  // namespace db_hotpath

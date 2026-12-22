#include "storage/snapshot.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <limits>
#include <map>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>
#endif

#include "core/errors.hpp"
#include "storage/engine.hpp"

namespace db_hotpath {
namespace {

constexpr std::array<std::uint8_t, 8> kMagic = {'D', 'B', 'H', 'P',
                                                'A', 'T', 'H', '1'};
constexpr std::uint32_t kFormatVersion = 2;
constexpr const char* kSnapshotName = "hotpath.snapshot";
constexpr const char* kTemporarySnapshotName = "hotpath.snapshot.tmp";
constexpr const char* kLockName = "hotpath.lock";
constexpr const char* kMarkerName = "hotpath.encryption";
constexpr const char* kTemporaryMarkerName = "hotpath.encryption.tmp";
constexpr std::array<std::uint8_t, 8> kMarkerMagic = {
    'D', 'B', 'H', 'M', 'A', 'R', 'K', '1'};
constexpr std::uint32_t kMarkerVersion = 1;
constexpr std::size_t kMarkerSize = 64;
constexpr std::array<std::uint8_t, 24> kMarkerPlaintext = {
    'W', 'K', 'G', '-', 'H', 'O', 'T', 'P', 'A', 'T', 'H', '-',
    'E', 'N', 'C', 'R', 'Y', 'P', 'T', 'E', 'D', '-', 'V', '2'};
constexpr std::uint64_t kMaxRidPlusOne =
    static_cast<std::uint64_t>(INT64_MAX) + 1;

[[noreturn]] void corrupt_snapshot() {
    fail("INTERNAL_ERROR", "stored database snapshot is corrupt");
}

bool all_non_null(const Key& key) {
    for (const Value& value : key) {
        if (is_null(value)) {
            return false;
        }
    }
    return true;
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

std::uint64_t fnv1a(const std::uint8_t* data, std::size_t size) noexcept {
    std::uint64_t hash = 1469598103934665603ULL;
    for (std::size_t i = 0; i < size; ++i) {
        hash ^= data[i];
        hash *= 1099511628211ULL;
    }
    return hash;
}

class Writer {
public:
    void u8(std::uint8_t value) {
        bytes_.push_back(value);
    }

    void u32(std::uint32_t value) {
        for (int shift = 0; shift < 32; shift += 8) {
            bytes_.push_back(static_cast<std::uint8_t>(value >> shift));
        }
    }

    void u64(std::uint64_t value) {
        for (int shift = 0; shift < 64; shift += 8) {
            bytes_.push_back(static_cast<std::uint8_t>(value >> shift));
        }
    }

    void i64(std::int64_t value) {
        u64(static_cast<std::uint64_t>(value));
    }

    void i32(std::int32_t value) {
        u32(static_cast<std::uint32_t>(value));
    }

    void raw(const std::uint8_t* data, std::size_t size) {
        bytes_.insert(bytes_.end(), data, data + size);
    }

    void text(std::string_view value) {
        raw(reinterpret_cast<const std::uint8_t*>(value.data()), value.size());
    }

    [[nodiscard]] std::vector<std::uint8_t>& bytes() noexcept {
        return bytes_;
    }

    [[nodiscard]] const std::vector<std::uint8_t>& bytes() const noexcept {
        return bytes_;
    }

private:
    std::vector<std::uint8_t> bytes_;
};

class Reader {
public:
    Reader(const std::uint8_t* data, std::size_t size)
        : data_(data), size_(size) {}

    [[nodiscard]] std::size_t remaining() const noexcept {
        return size_ - position_;
    }

    [[nodiscard]] bool exhausted() const noexcept {
        return position_ == size_;
    }

    void require(std::size_t count) const {
        if (count > remaining()) {
            corrupt_snapshot();
        }
    }

    std::uint8_t u8() {
        require(1);
        return data_[position_++];
    }

    std::uint32_t u32() {
        require(4);
        std::uint32_t value = 0;
        for (int shift = 0; shift < 32; shift += 8) {
            value |= static_cast<std::uint32_t>(data_[position_++]) << shift;
        }
        return value;
    }

    std::uint64_t u64() {
        require(8);
        std::uint64_t value = 0;
        for (int shift = 0; shift < 64; shift += 8) {
            value |= static_cast<std::uint64_t>(data_[position_++]) << shift;
        }
        return value;
    }

    std::int64_t i64() {
        return static_cast<std::int64_t>(u64());
    }

    std::int32_t i32() {
        return static_cast<std::int32_t>(u32());
    }

    std::string text(std::uint64_t length) {
        if (length > remaining() ||
            length > static_cast<std::uint64_t>(
                         std::numeric_limits<std::size_t>::max())) {
            corrupt_snapshot();
        }
        std::string result(
            reinterpret_cast<const char*>(data_ + position_),
            static_cast<std::size_t>(length));
        position_ += static_cast<std::size_t>(length);
        return result;
    }

    std::uint64_t count(std::uint64_t minimum_bytes_per_item) {
        const std::uint64_t value = u64();
        if (minimum_bytes_per_item == 0 ||
            value > remaining() / minimum_bytes_per_item ||
            value > static_cast<std::uint64_t>(
                        std::numeric_limits<std::size_t>::max())) {
            corrupt_snapshot();
        }
        return value;
    }

private:
    const std::uint8_t* data_;
    std::size_t size_;
    std::size_t position_ = 0;
};

void write_value(Writer& writer, const Value& value, TypeCode type) {
    if (is_null(value)) {
        writer.u8(0);
        return;
    }
    writer.u8(1);
    switch (type) {
        case TypeCode::BOOL:
            writer.u8(std::get<BoolValue>(value).value ? 1 : 0);
            return;
        case TypeCode::INT:
            writer.i64(std::get<IntValue>(value).value);
            return;
        case TypeCode::DECIMAL: {
            const auto& decimal = std::get<DecimalValue>(value);
            writer.u8(decimal.negative ? 1 : 0);
            writer.i64(decimal.exponent);
            writer.i64(decimal.original_exponent);
            if (decimal.digits.size() > UINT32_MAX) {
                fail("RESOURCE_EXHAUSTED", "decimal is too large to persist");
            }
            writer.u32(static_cast<std::uint32_t>(decimal.digits.size()));
            writer.text(decimal.digits);
            return;
        }
        case TypeCode::TEXT: {
            const auto& text = std::get<TextValue>(value).value;
            writer.u64(text.size());
            writer.text(text);
            return;
        }
        case TypeCode::DATE:
            writer.i32(std::get<DateValue>(value).days);
            return;
        case TypeCode::TIMESTAMP:
            writer.i64(std::get<TimestampValue>(value).micros);
            return;
        case TypeCode::TIMESTAMP_NTZ:
            writer.i64(std::get<TimestampNtzValue>(value).micros);
            return;
        case TypeCode::BYTES: {
            const auto& data = std::get<BytesValue>(value).value;
            writer.u64(data.size());
            writer.text(data);
            return;
        }
    }
    fail("INTERNAL_ERROR", "cannot persist an unknown type code");
}

Value read_value(Reader& reader, TypeCode type) {
    const std::uint8_t tag = reader.u8();
    if (tag == 0) {
        return std::monostate{};
    }
    if (tag != 1) {
        corrupt_snapshot();
    }
    switch (type) {
        case TypeCode::BOOL: {
            const std::uint8_t raw = reader.u8();
            if (raw > 1) {
                corrupt_snapshot();
            }
            return BoolValue{raw == 1};
        }
        case TypeCode::INT:
            return IntValue{reader.i64()};
        case TypeCode::DECIMAL: {
            const std::uint8_t negative = reader.u8();
            if (negative > 1) {
                corrupt_snapshot();
            }
            DecimalValue decimal;
            decimal.negative = negative == 1;
            decimal.exponent = reader.i64();
            decimal.original_exponent = reader.i64();
            const std::uint32_t length = reader.u32();
            if (length == 0) {
                corrupt_snapshot();
            }
            decimal.digits = reader.text(length);
            for (const char digit : decimal.digits) {
                if (digit < '0' || digit > '9') {
                    corrupt_snapshot();
                }
            }
            if (decimal.digits == "0") {
                if (decimal.exponent != 0) {
                    corrupt_snapshot();
                }
            } else {
                if (decimal.digits.front() == '0' ||
                    decimal.digits.back() == '0' ||
                    decimal.exponent < decimal.original_exponent) {
                    corrupt_snapshot();
                }
                const std::uint64_t stripped =
                    static_cast<std::uint64_t>(decimal.exponent) -
                    static_cast<std::uint64_t>(decimal.original_exponent);
                if (stripped > 1'000'000'000ULL) {
                    corrupt_snapshot();
                }
            }
            return decimal;
        }
        case TypeCode::TEXT:
            return TextValue{reader.text(reader.u64())};
        case TypeCode::DATE: {
            const std::int64_t days = reader.i32();
            if (!valid_date_days(days)) {
                corrupt_snapshot();
            }
            return DateValue{static_cast<std::int32_t>(days)};
        }
        case TypeCode::TIMESTAMP: {
            const std::int64_t micros = reader.i64();
            if (!valid_timestamp_micros(micros)) {
                corrupt_snapshot();
            }
            return TimestampValue{micros};
        }
        case TypeCode::TIMESTAMP_NTZ: {
            const std::int64_t micros = reader.i64();
            if (!valid_timestamp_micros(micros)) {
                corrupt_snapshot();
            }
            return TimestampNtzValue{micros};
        }
        case TypeCode::BYTES:
            return BytesValue{reader.text(reader.u64())};
    }
    corrupt_snapshot();
}

void write_snapshot_file(const std::filesystem::path& path,
                         const std::vector<std::uint8_t>& data) {
#ifdef _WIN32
    HANDLE handle = CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr,
                                CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) {
        fail("IO_ERROR", "cannot create snapshot file: " +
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
        fail("IO_ERROR",
             "cannot write snapshot file: " + system_error_text(error));
    }
#else
    const int descriptor =
        ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (descriptor < 0) {
        fail("IO_ERROR", "cannot create snapshot file: " +
                             system_error_text(errno));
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
        fail("IO_ERROR",
             "cannot write snapshot file: " + system_error_text(error));
    }
#endif
}

void atomic_replace_file(const std::filesystem::path& source,
                         const std::filesystem::path& destination) {
#ifdef _WIN32
    if (!MoveFileExW(source.c_str(), destination.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
        fail("IO_ERROR", "cannot replace snapshot file: " +
                             system_error_text(GetLastError()));
    }
#else
    if (::rename(source.c_str(), destination.c_str()) != 0) {
        fail("IO_ERROR", "cannot replace snapshot file: " +
                             system_error_text(errno));
    }
#endif
}

void remove_file_noexcept(const std::filesystem::path& path) noexcept {
    std::error_code ignored;
    std::filesystem::remove(path, ignored);
}

std::vector<std::uint8_t> read_snapshot_file(
    const std::filesystem::path& path) {
    std::error_code error;
    const auto size = std::filesystem::file_size(path, error);
    if (error) {
        fail("IO_ERROR", "cannot inspect snapshot file: " + error.message());
    }
    if (size > static_cast<std::uintmax_t>(
                   std::numeric_limits<std::size_t>::max()) ||
        size > static_cast<std::uintmax_t>(
                   std::numeric_limits<std::streamsize>::max())) {
        corrupt_snapshot();
    }
    std::vector<std::uint8_t> bytes(static_cast<std::size_t>(size));
    std::ifstream input(path, std::ios::binary);
    if (!input) {
        fail("IO_ERROR", "cannot open snapshot file for reading");
    }
    if (!bytes.empty() &&
        !input.read(reinterpret_cast<char*>(bytes.data()),
                    static_cast<std::streamsize>(bytes.size()))) {
        fail("IO_ERROR", "cannot read snapshot file");
    }
    return bytes;
}

}  // namespace

DirectoryLock DirectoryLock::acquire(
    const std::filesystem::path& directory) {
    DirectoryLock result;
    const std::filesystem::path lock_path = directory / kLockName;
#ifdef _WIN32
    HANDLE handle =
        CreateFileW(lock_path.c_str(), GENERIC_READ | GENERIC_WRITE, 0,
                    nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle == INVALID_HANDLE_VALUE) {
        const DWORD error = GetLastError();
        if (error == ERROR_SHARING_VIOLATION ||
            error == ERROR_LOCK_VIOLATION) {
            fail("DATA_DIR_IN_USE",
                 "data directory is already opened by an Engine");
        }
        fail("IO_ERROR", "cannot lock data directory: " +
                             system_error_text(error));
    }
    result.handle_ = handle;
#else
    const int descriptor =
        ::open(lock_path.c_str(), O_RDWR | O_CREAT, 0644);
    if (descriptor < 0) {
        fail("IO_ERROR", "cannot open data directory lock: " +
                             system_error_text(errno));
    }
    if (::flock(descriptor, LOCK_EX | LOCK_NB) != 0) {
        const int error = errno;
        ::close(descriptor);
        if (error == EWOULDBLOCK || error == EAGAIN) {
            fail("DATA_DIR_IN_USE",
                 "data directory is already opened by an Engine");
        }
        fail("IO_ERROR", "cannot lock data directory: " +
                             system_error_text(error));
    }
    result.descriptor_ = descriptor;
#endif
    return result;
}

DirectoryLock::~DirectoryLock() {
    release();
}

DirectoryLock::DirectoryLock(DirectoryLock&& other) noexcept {
#ifdef _WIN32
    handle_ = other.handle_;
    other.handle_ = nullptr;
#else
    descriptor_ = other.descriptor_;
    other.descriptor_ = -1;
#endif
}

DirectoryLock& DirectoryLock::operator=(DirectoryLock&& other) noexcept {
    if (this != &other) {
        release();
#ifdef _WIN32
        handle_ = other.handle_;
        other.handle_ = nullptr;
#else
        descriptor_ = other.descriptor_;
        other.descriptor_ = -1;
#endif
    }
    return *this;
}

void DirectoryLock::release() noexcept {
#ifdef _WIN32
    if (handle_ != nullptr) {
        CloseHandle(handle_);
        handle_ = nullptr;
    }
#else
    if (descriptor_ >= 0) {
        ::flock(descriptor_, LOCK_UN);
        ::close(descriptor_);
        descriptor_ = -1;
    }
#endif
}

void deserialize_state(const std::vector<std::uint8_t>& bytes,
                       Engine& engine) {
    constexpr std::size_t kPrefixSize = kMagic.size() + sizeof(std::uint32_t);
    if (bytes.size() < kPrefixSize + sizeof(std::uint64_t) ||
        !std::equal(kMagic.begin(), kMagic.end(), bytes.begin())) {
        corrupt_snapshot();
    }
    std::uint32_t version = 0;
    for (std::size_t i = 0; i < sizeof(version); ++i) {
        version |=
            static_cast<std::uint32_t>(bytes[kMagic.size() + i]) << (i * 8);
    }
    if (version != kFormatVersion) {
        corrupt_snapshot();
    }
    const std::size_t checksum_offset = bytes.size() - sizeof(std::uint64_t);
    std::uint64_t stored_checksum = 0;
    for (std::size_t i = 0; i < sizeof(stored_checksum); ++i) {
        stored_checksum |=
            static_cast<std::uint64_t>(bytes[checksum_offset + i]) << (i * 8);
    }
    if (stored_checksum != fnv1a(bytes.data(), checksum_offset)) {
        corrupt_snapshot();
    }

    Reader reader(bytes.data() + kPrefixSize, checksum_offset - kPrefixSize);
    const std::uint32_t table_count = reader.u32();
    if (table_count > reader.remaining()) {
        corrupt_snapshot();
    }
    std::map<std::int64_t, std::shared_ptr<TableData>> loaded_tables;
    std::map<std::int64_t, std::shared_ptr<IndexData>> loaded_indexes;
    try {
        for (std::uint32_t table_index = 0; table_index < table_count;
             ++table_index) {
            auto table = std::make_shared<TableData>();
            table->table_id = reader.i64();
            if (table->table_id <= 0) {
                corrupt_snapshot();
            }
            table->next_rid = reader.u64();
            if (table->next_rid == 0 ||
                table->next_rid > kMaxRidPlusOne) {
                corrupt_snapshot();
            }
            const std::uint32_t column_count = reader.u32();
            if (column_count == 0 ||
                column_count > reader.remaining()) {
                corrupt_snapshot();
            }
            table->column_types.reserve(column_count);
            for (std::uint32_t column = 0; column < column_count; ++column) {
                const std::uint8_t type = reader.u8();
                if (type > static_cast<std::uint8_t>(TypeCode::BYTES)) {
                    corrupt_snapshot();
                }
                table->column_types.push_back(static_cast<TypeCode>(type));
            }
            const std::uint64_t minimum_row_bytes =
                static_cast<std::uint64_t>(sizeof(std::int64_t)) +
                column_count;
            const std::uint64_t row_count =
                reader.count(minimum_row_bytes);
            std::int64_t previous_rid = 0;
            for (std::uint64_t row_index = 0; row_index < row_count;
                 ++row_index) {
                const std::int64_t rid = reader.i64();
                if (rid <= previous_rid || rid <= 0 ||
                    static_cast<std::uint64_t>(rid) >= table->next_rid) {
                    corrupt_snapshot();
                }
                previous_rid = rid;
                Row row;
                row.reserve(column_count);
                for (std::uint32_t column = 0; column < column_count;
                     ++column) {
                    row.push_back(
                        read_value(reader, table->column_types[column]));
                }
                table->rows.emplace(rid, std::move(row));
            }
            if (!loaded_tables.emplace(table->table_id, std::move(table))
                     .second) {
                corrupt_snapshot();
            }
        }
        const std::uint32_t index_count = reader.u32();
        if (index_count > reader.remaining()) {
            corrupt_snapshot();
        }
        for (std::uint32_t index_number = 0; index_number < index_count;
             ++index_number) {
            const std::int64_t index_id = reader.i64();
            if (index_id <= 0) {
                corrupt_snapshot();
            }
            const std::uint8_t unique_byte = reader.u8();
            if (unique_byte > 1) {
                corrupt_snapshot();
            }
            const std::uint32_t key_count = reader.u32();
            if (key_count == 0 || key_count > reader.remaining()) {
                corrupt_snapshot();
            }
            std::vector<TypeCode> key_types;
            key_types.reserve(key_count);
            for (std::uint32_t column = 0; column < key_count; ++column) {
                const std::uint8_t type = reader.u8();
                if (type > static_cast<std::uint8_t>(TypeCode::BYTES)) {
                    corrupt_snapshot();
                }
                key_types.push_back(static_cast<TypeCode>(type));
            }
            auto index = std::make_shared<IndexData>(
                index_id, std::move(key_types), unique_byte == 1);
            const std::uint64_t entry_count = reader.count(
                static_cast<std::uint64_t>(sizeof(std::int64_t)) + key_count);
            for (std::uint64_t entry_number = 0; entry_number < entry_count;
                 ++entry_number) {
                Key key;
                key.reserve(key_count);
                for (std::uint32_t column = 0; column < key_count; ++column) {
                    key.push_back(
                        read_value(reader, index->key_types[column]));
                }
                const std::int64_t rid = reader.i64();
                if (rid <= 0) {
                    corrupt_snapshot();
                }
                if (!index->tree.insert(key, rid)) {
                    corrupt_snapshot();
                }
                if (index->unique && all_non_null(key) &&
                    index->tree.lookup(key, 2).size() > 1) {
                    corrupt_snapshot();
                }
            }
            if (index->tree.size() != entry_count) {
                corrupt_snapshot();
            }
            if (!loaded_indexes.emplace(index_id, std::move(index)).second) {
                corrupt_snapshot();
            }
        }
    } catch (const std::bad_alloc&) {
        fail("RESOURCE_EXHAUSTED",
             "not enough memory to load the database snapshot");
    }
    if (!reader.exhausted()) {
        corrupt_snapshot();
    }

    engine.tables = std::move(loaded_tables);
    engine.indexes = std::move(loaded_indexes);
    engine.undo.clear();
    engine.active_tx_ = false;
    engine.rid_highwater_dirty_ = false;
}

void load_snapshot(Engine& engine) {
    const std::filesystem::path path = engine.directory / kSnapshotName;
    std::error_code error;
    const bool exists = std::filesystem::exists(path, error);
    if (error) {
        fail("IO_ERROR", "cannot inspect data directory: " + error.message());
    }
    if (!exists) {
        return;
    }
    const std::vector<std::uint8_t> bytes = read_snapshot_file(path);
    deserialize_state(bytes, engine);
}

std::vector<std::uint8_t> serialize_state(const Engine& engine) {
    Writer writer;
    writer.raw(kMagic.data(), kMagic.size());
    writer.u32(kFormatVersion);
    if (engine.tables.size() > UINT32_MAX) {
        fail("RESOURCE_EXHAUSTED", "too many tables to persist");
    }
    writer.u32(static_cast<std::uint32_t>(engine.tables.size()));
    for (const auto& [table_id, table] : engine.tables) {
        writer.i64(table_id);
        writer.u64(table->next_rid);
        writer.u32(static_cast<std::uint32_t>(table->column_types.size()));
        for (const TypeCode type : table->column_types) {
            writer.u8(static_cast<std::uint8_t>(type));
        }
        writer.u64(static_cast<std::uint64_t>(table->rows.size()));
        for (const auto& [rid, row] : table->rows) {
            writer.i64(rid);
            for (std::size_t column = 0; column < row.size(); ++column) {
                write_value(writer, row[column], table->column_types[column]);
            }
        }
    }
    if (engine.indexes.size() > UINT32_MAX) {
        fail("RESOURCE_EXHAUSTED", "too many indexes to persist");
    }
    writer.u32(static_cast<std::uint32_t>(engine.indexes.size()));
    for (const auto& [index_id, index] : engine.indexes) {
        writer.i64(index_id);
        writer.u8(index->unique ? 1 : 0);
        writer.u32(static_cast<std::uint32_t>(index->key_types.size()));
        for (const TypeCode type : index->key_types) {
            writer.u8(static_cast<std::uint8_t>(type));
        }
        writer.u64(static_cast<std::uint64_t>(index->tree.size()));
        std::uint64_t written = 0;
        index->tree.for_each_entry([&](const IndexEntry& entry) {
            for (std::size_t column = 0; column < entry.key.size(); ++column) {
                write_value(writer, entry.key[column],
                            index->key_types[column]);
            }
            writer.i64(entry.rid);
            ++written;
        });
        if (written != index->tree.size()) {
            fail("INTERNAL_ERROR",
                 "index entry count changed while writing snapshot");
        }
    }
    const std::uint64_t checksum =
        fnv1a(writer.bytes().data(), writer.bytes().size());
    writer.u64(checksum);
    return writer.bytes();
}

bool encryption_marker_exists(const std::filesystem::path& directory) {
    std::error_code error;
    const bool exists =
        std::filesystem::exists(directory / kMarkerName, error);
    if (error) {
        fail("IO_ERROR", "cannot inspect encrypted storage marker");
    }
    return exists;
}

void create_encryption_marker(const std::filesystem::path& directory,
                              const SecretKey& key) {
    std::vector<std::uint8_t> aad(kMarkerMagic.begin(), kMarkerMagic.end());
    for (int shift = 0; shift < 32; shift += 8) {
        aad.push_back(static_cast<std::uint8_t>(kMarkerVersion >> shift));
    }
    std::array<std::uint8_t, kAeadNonceBytes> nonce{};
    std::array<std::uint8_t, kAeadTagBytes> tag{};
    std::vector<std::uint8_t> ciphertext;
    if (!aead_seal(key, aad, kMarkerPlaintext, nonce, ciphertext, tag) ||
        ciphertext.size() != kMarkerPlaintext.size()) {
        fail("INTERNAL_ERROR", "cannot initialize encrypted storage");
    }
    std::vector<std::uint8_t> bytes;
    bytes.reserve(kMarkerSize);
    bytes.insert(bytes.end(), kMarkerMagic.begin(), kMarkerMagic.end());
    bytes.insert(bytes.end(), aad.begin() + kMarkerMagic.size(), aad.end());
    bytes.insert(bytes.end(), nonce.begin(), nonce.end());
    bytes.insert(bytes.end(), ciphertext.begin(), ciphertext.end());
    bytes.insert(bytes.end(), tag.begin(), tag.end());

    const std::filesystem::path temporary = directory / kTemporaryMarkerName;
    const std::filesystem::path final_path = directory / kMarkerName;
    try {
        write_snapshot_file(temporary, bytes);
        atomic_replace_file(temporary, final_path);
    } catch (...) {
        remove_file_noexcept(temporary);
        throw;
    }
}

bool verify_encryption_marker(const std::filesystem::path& directory,
                              const SecretKey& key) {
    const std::filesystem::path path = directory / kMarkerName;
    const std::vector<std::uint8_t> bytes = read_snapshot_file(path);
    if (bytes.size() != kMarkerSize ||
        !std::equal(kMarkerMagic.begin(), kMarkerMagic.end(), bytes.begin())) {
        return false;
    }
    std::uint32_t version = 0;
    for (std::size_t i = 0; i < sizeof(version); ++i) {
        version |= static_cast<std::uint32_t>(bytes[8 + i]) << (i * 8);
    }
    if (version != kMarkerVersion) {
        return false;
    }
    const std::span<const std::uint8_t> aad(bytes.data(), 12);
    const std::span<const std::uint8_t> nonce(bytes.data() + 12,
                                              kAeadNonceBytes);
    const std::span<const std::uint8_t> ciphertext(bytes.data() + 24,
                                                   kMarkerPlaintext.size());
    const std::span<const std::uint8_t> tag(
        bytes.data() + 24 + kMarkerPlaintext.size(), kAeadTagBytes);
    std::vector<std::uint8_t> plaintext;
    if (!aead_open(key, aad, nonce, ciphertext, tag, plaintext)) {
        return false;
    }
    if (plaintext.size() != kMarkerPlaintext.size()) {
        return false;
    }
    std::uint8_t difference = 0;
    for (std::size_t i = 0; i < kMarkerPlaintext.size(); ++i) {
        difference |= static_cast<std::uint8_t>(
            plaintext[i] ^ kMarkerPlaintext[i]);
    }
    return difference == 0;
}

}  // namespace db_hotpath

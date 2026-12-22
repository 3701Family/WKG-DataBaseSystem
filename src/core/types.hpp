#pragma once

#include <cstdint>
#include <string>
#include <string_view>
#include <variant>
#include <vector>

namespace db_hotpath {

inline constexpr std::int64_t kMaxInt64 = INT64_MAX;

enum class TypeCode : std::uint8_t {
    BOOL,
    INT,
    DECIMAL,
    TEXT,
    DATE,
    TIMESTAMP,
    TIMESTAMP_NTZ,
    BYTES,
};

struct BoolValue {
    bool value;
};

struct IntValue {
    std::int64_t value;
};

// Exact decimal value.  `digits` is the canonical coefficient (no trailing
// zeroes, "0" for zero), and `exponent` its matching base-10 exponent.
// `original_exponent` is the exponent of Decimal.as_tuple() supplied by
// Python, which lets a round-trip preserve the decimal scale and -0.
struct DecimalValue {
    bool negative = false;
    std::string digits = "0";
    std::int64_t exponent = 0;
    std::int64_t original_exponent = 0;

    [[nodiscard]] bool is_zero() const noexcept {
        return digits == "0";
    }
};

struct TextValue {
    std::string value;
};

// Days since 1970-01-01.
struct DateValue {
    std::int32_t days;
};

// Microseconds since 1970-01-01T00:00:00Z for TIMESTAMP, or since the same
// local wall-clock epoch for TIMESTAMP_NTZ.
struct TimestampValue {
    std::int64_t micros;
};

struct TimestampNtzValue {
    std::int64_t micros;
};

struct BytesValue {
    std::string value;
};

using Value = std::variant<std::monostate, BoolValue, IntValue, DecimalValue,
                           TextValue, DateValue, TimestampValue,
                           TimestampNtzValue, BytesValue>;
using Row = std::vector<Value>;
using Key = std::vector<Value>;

[[nodiscard]] std::int64_t days_from_civil(int year, unsigned month,
                                           unsigned day) noexcept;
void civil_from_days(std::int64_t days, int& year, unsigned& month,
                     unsigned& day) noexcept;
[[nodiscard]] std::int64_t datetime_to_micros(int year, unsigned month,
                                              unsigned day, unsigned hour,
                                              unsigned minute, unsigned second,
                                              unsigned micros) noexcept;
void micros_to_datetime(std::int64_t micros, int& year, unsigned& month,
                        unsigned& day, unsigned& hour, unsigned& minute,
                        unsigned& second, unsigned& usec) noexcept;
[[nodiscard]] bool valid_date_days(std::int64_t days) noexcept;
[[nodiscard]] bool valid_timestamp_micros(std::int64_t micros) noexcept;

[[nodiscard]] std::int64_t compare_decimal(const DecimalValue& lhs,
                                           const DecimalValue& rhs) noexcept;

// Compares two non-NULL values of the same type.
[[nodiscard]] std::int64_t compare_values(const Value& lhs, const Value& rhs,
                                          TypeCode type) noexcept;

// Compares typed keys.  NULLs are ordered last unless nulls_last is false.
[[nodiscard]] std::int64_t compare_keys(const Key& lhs, const Key& rhs,
                                        const std::vector<TypeCode>& types,
                                        bool nulls_last = true) noexcept;

[[nodiscard]] bool is_null(const Value& value) noexcept;
[[nodiscard]] const char* type_code_name(TypeCode type) noexcept;
[[nodiscard]] bool parse_type_code(std::string_view name,
                                   TypeCode& out) noexcept;
[[nodiscard]] std::string type_code_list(const std::vector<TypeCode>& types);

}  // namespace db_hotpath

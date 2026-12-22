#include "core/types.hpp"

#include <algorithm>
#include <cstdint>
#include <string_view>
#include <utility>

namespace db_hotpath {
namespace {

// Compares exponent_lhs + length_lhs with exponent_rhs + length_rhs without
// overflowing a signed 64-bit integer.
int compare_decimal_orders(std::int64_t lhs_exponent, std::size_t lhs_length,
                           std::int64_t rhs_exponent,
                           std::size_t rhs_length) noexcept {
    const auto lhs_len = static_cast<std::uint64_t>(lhs_length);
    const auto rhs_len = static_cast<std::uint64_t>(rhs_length);
    if (lhs_exponent >= rhs_exponent) {
        const std::uint64_t exponent_difference =
            static_cast<std::uint64_t>(lhs_exponent) -
            static_cast<std::uint64_t>(rhs_exponent);
        if (rhs_len <= lhs_len) {
            return exponent_difference == 0 && rhs_len == lhs_len ? 0 : 1;
        }
        const std::uint64_t length_difference = rhs_len - lhs_len;
        if (exponent_difference == length_difference) {
            return 0;
        }
        return exponent_difference < length_difference ? -1 : 1;
    }

    const std::uint64_t exponent_difference =
        static_cast<std::uint64_t>(rhs_exponent) -
        static_cast<std::uint64_t>(lhs_exponent);
    if (rhs_len >= lhs_len) {
        return -1;
    }
    const std::uint64_t length_difference = lhs_len - rhs_len;
    if (exponent_difference == length_difference) {
        return 0;
    }
    return exponent_difference > length_difference ? -1 : 1;
}

}  // namespace

std::int64_t days_from_civil(int year, unsigned month,
                             unsigned day) noexcept {
    year -= month <= 2;
    const std::int64_t era = (year >= 0 ? year : year - 399) / 400;
    const unsigned yoe = static_cast<unsigned>(year - era * 400);
    const unsigned doy =
        (153 * (month + (month > 2 ? -3 : 9)) + 2) / 5 + day - 1;
    const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + static_cast<std::int64_t>(doe) - 719468;
}

void civil_from_days(std::int64_t days, int& year, unsigned& month,
                     unsigned& day) noexcept {
    days += 719468;
    const std::int64_t era = (days >= 0 ? days : days - 146096) / 146097;
    const unsigned doe = static_cast<unsigned>(days - era * 146097);
    const unsigned yoe =
        (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    const std::int64_t y = static_cast<std::int64_t>(yoe) + era * 400;
    const unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    const unsigned mp = (5 * doy + 2) / 153;
    day = doy - (153 * mp + 2) / 5 + 1;
    month = mp + (mp < 10 ? 3 : -9);
    year = static_cast<int>(y + (month <= 2));
}

std::int64_t datetime_to_micros(int year, unsigned month, unsigned day,
                                unsigned hour, unsigned minute, unsigned second,
                                unsigned micros) noexcept {
    constexpr std::int64_t kMicrosPerDay = 86'400'000'000LL;
    return days_from_civil(year, month, day) * kMicrosPerDay +
           static_cast<std::int64_t>(hour * 3'600'000'000ULL +
                                     minute * 60'000'000ULL +
                                     second * 1'000'000ULL + micros);
}

void micros_to_datetime(std::int64_t micros, int& year, unsigned& month,
                        unsigned& day, unsigned& hour, unsigned& minute,
                        unsigned& second, unsigned& usec) noexcept {
    constexpr std::int64_t kMicrosPerDay = 86'400'000'000LL;
    std::int64_t days = micros / kMicrosPerDay;
    std::int64_t rem = micros % kMicrosPerDay;
    if (rem < 0) {
        rem += kMicrosPerDay;
        --days;
    }
    civil_from_days(days, year, month, day);
    hour = static_cast<unsigned>(rem / 3'600'000'000LL);
    rem %= 3'600'000'000LL;
    minute = static_cast<unsigned>(rem / 60'000'000LL);
    rem %= 60'000'000LL;
    second = static_cast<unsigned>(rem / 1'000'000LL);
    usec = static_cast<unsigned>(rem % 1'000'000LL);
}

bool valid_date_days(std::int64_t days) noexcept {
    int year = 0;
    unsigned month = 0;
    unsigned day = 0;
    civil_from_days(days, year, month, day);
    return year >= 1 && year <= 9999;
}

bool valid_timestamp_micros(std::int64_t micros) noexcept {
    constexpr std::int64_t kMin =
        -62'135'596'800'000'000LL;  // 0001-01-01T00:00:00.000000
    constexpr std::int64_t kMax =
        253'402'300'799'999'999LL;  // 9999-12-31T23:59:59.999999
    return micros >= kMin && micros <= kMax;
}

std::int64_t compare_decimal(const DecimalValue& lhs,
                             const DecimalValue& rhs) noexcept {
    const bool lhs_zero = lhs.is_zero();
    const bool rhs_zero = rhs.is_zero();
    if (lhs_zero && rhs_zero) {
        return 0;
    }
    if (lhs_zero) {
        return rhs.negative ? 1 : -1;
    }
    if (rhs_zero) {
        return lhs.negative ? -1 : 1;
    }
    if (lhs.negative != rhs.negative) {
        return lhs.negative ? -1 : 1;
    }

    const auto sign = lhs.negative ? -1 : 1;
    // Compare scientific magnitudes: |value| = digits * 10^exponent.
    const int magnitude_order =
        compare_decimal_orders(lhs.exponent, lhs.digits.size(), rhs.exponent,
                               rhs.digits.size());
    if (magnitude_order != 0) {
        return magnitude_order * sign;
    }
    const std::size_t count = std::max(lhs.digits.size(), rhs.digits.size());
    for (std::size_t i = 0; i < count; ++i) {
        const char a = i < lhs.digits.size() ? lhs.digits[i] : '0';
        const char b = i < rhs.digits.size() ? rhs.digits[i] : '0';
        if (a != b) {
            return (a < b ? -1 : 1) * sign;
        }
    }
    return 0;
}

std::int64_t compare_values(const Value& lhs, const Value& rhs,
                            TypeCode type) noexcept {
    switch (type) {
        case TypeCode::BOOL: {
            const bool a = std::get<BoolValue>(lhs).value;
            const bool b = std::get<BoolValue>(rhs).value;
            return a == b ? 0 : (a ? 1 : -1);
        }
        case TypeCode::INT: {
            const auto a = std::get<IntValue>(lhs).value;
            const auto b = std::get<IntValue>(rhs).value;
            return a == b ? 0 : (a < b ? -1 : 1);
        }
        case TypeCode::DECIMAL:
            return compare_decimal(std::get<DecimalValue>(lhs),
                                   std::get<DecimalValue>(rhs));
        case TypeCode::TEXT:
            return std::get<TextValue>(lhs)
                .value.compare(std::get<TextValue>(rhs).value) < 0
                ? -1
                : (std::get<TextValue>(lhs).value ==
                           std::get<TextValue>(rhs).value
                       ? 0
                       : 1);
        case TypeCode::DATE: {
            const auto a = std::get<DateValue>(lhs).days;
            const auto b = std::get<DateValue>(rhs).days;
            return a == b ? 0 : (a < b ? -1 : 1);
        }
        case TypeCode::TIMESTAMP: {
            const auto a = std::get<TimestampValue>(lhs).micros;
            const auto b = std::get<TimestampValue>(rhs).micros;
            return a == b ? 0 : (a < b ? -1 : 1);
        }
        case TypeCode::TIMESTAMP_NTZ: {
            const auto a = std::get<TimestampNtzValue>(lhs).micros;
            const auto b = std::get<TimestampNtzValue>(rhs).micros;
            return a == b ? 0 : (a < b ? -1 : 1);
        }
        case TypeCode::BYTES: {
            const auto& a = std::get<BytesValue>(lhs).value;
            const auto& b = std::get<BytesValue>(rhs).value;
            const int result = a.compare(b);
            return result == 0 ? 0 : (result < 0 ? -1 : 1);
        }
    }
    return 0;
}

std::int64_t compare_keys(const Key& lhs, const Key& rhs,
                          const std::vector<TypeCode>& types,
                          bool nulls_last) noexcept {
    for (std::size_t i = 0; i < types.size(); ++i) {
        const bool lhs_null = is_null(lhs[i]);
        const bool rhs_null = is_null(rhs[i]);
        if (lhs_null || rhs_null) {
            if (lhs_null && rhs_null) {
                continue;
            }
            if (nulls_last) {
                return lhs_null ? 1 : -1;
            }
            return lhs_null ? -1 : 1;
        }
        const auto result = compare_values(lhs[i], rhs[i], types[i]);
        if (result != 0) {
            return result;
        }
    }
    return 0;
}

bool is_null(const Value& value) noexcept {
    return std::holds_alternative<std::monostate>(value);
}

const char* type_code_name(TypeCode type) noexcept {
    switch (type) {
        case TypeCode::BOOL:
            return "BOOL";
        case TypeCode::INT:
            return "INT";
        case TypeCode::DECIMAL:
            return "DECIMAL";
        case TypeCode::TEXT:
            return "TEXT";
        case TypeCode::DATE:
            return "DATE";
        case TypeCode::TIMESTAMP:
            return "TIMESTAMP";
        case TypeCode::TIMESTAMP_NTZ:
            return "TIMESTAMP_NTZ";
        case TypeCode::BYTES:
            return "BYTES";
    }
    return "UNKNOWN";
}

bool parse_type_code(std::string_view name, TypeCode& out) noexcept {
    if (name == "BOOL") {
        out = TypeCode::BOOL;
    } else if (name == "INT") {
        out = TypeCode::INT;
    } else if (name == "DECIMAL") {
        out = TypeCode::DECIMAL;
    } else if (name == "TEXT") {
        out = TypeCode::TEXT;
    } else if (name == "DATE") {
        out = TypeCode::DATE;
    } else if (name == "TIMESTAMP") {
        out = TypeCode::TIMESTAMP;
    } else if (name == "TIMESTAMP_NTZ") {
        out = TypeCode::TIMESTAMP_NTZ;
    } else if (name == "BYTES") {
        out = TypeCode::BYTES;
    } else {
        return false;
    }
    return true;
}

std::string type_code_list(const std::vector<TypeCode>& types) {
    std::string result;
    for (std::size_t i = 0; i < types.size(); ++i) {
        if (i != 0) {
            result += ", ";
        }
        result += type_code_name(types[i]);
    }
    return result;
}

}  // namespace db_hotpath

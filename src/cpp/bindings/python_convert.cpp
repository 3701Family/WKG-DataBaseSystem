#include "bindings/python_convert.hpp"

#include <datetime.h>

#include <climits>
#include <cstdint>
#include <string>
#include <string_view>
#include <utility>

#include "core/errors.hpp"

namespace db_hotpath::pyconv {
namespace {

PyObject* g_decimal_type = nullptr;

[[noreturn]] void python_failure(const char* code, const char* message) {
    PyErr_Clear();
    fail(code, message);
}

std::int64_t signed_int64(py::handle object, const char* code,
                          const char* name) {
    if (!PyLong_Check(object.ptr()) || PyBool_Check(object.ptr())) {
        fail(code, std::string(name) + " must be a Python int (not bool)");
    }
    int overflow = 0;
    const long long value =
        PyLong_AsLongLongAndOverflow(object.ptr(), &overflow);
    if (overflow != 0 || (value == -1 && PyErr_Occurred())) {
        PyErr_Clear();
        fail(code, std::string(name) + " is outside signed 64-bit range");
    }
    return static_cast<std::int64_t>(value);
}

DecimalValue decimal_from_python(py::handle object) {
    const int is_decimal = PyObject_IsInstance(object.ptr(), g_decimal_type);
    if (is_decimal < 0) {
        python_failure("TYPE_ERROR", "cannot inspect decimal value");
    }
    if (is_decimal == 0) {
        fail("TYPE_ERROR", "DECIMAL column requires decimal.Decimal");
    }

    PyObject* finite =
        PyObject_CallMethod(object.ptr(), "is_finite", nullptr);
    if (finite == nullptr) {
        python_failure("TYPE_ERROR", "cannot inspect decimal value");
    }
    const int finite_result = PyObject_IsTrue(finite);
    Py_DECREF(finite);
    if (finite_result < 0) {
        python_failure("TYPE_ERROR", "cannot inspect decimal value");
    }
    if (finite_result == 0) {
        fail("TYPE_ERROR", "DECIMAL requires a finite value");
    }

    PyObject* tuple = PyObject_CallMethod(object.ptr(), "as_tuple", nullptr);
    if (tuple == nullptr) {
        python_failure("TYPE_ERROR", "cannot read decimal tuple");
    }
    if (!PyTuple_Check(tuple) || PyTuple_GET_SIZE(tuple) != 3) {
        Py_DECREF(tuple);
        fail("TYPE_ERROR", "unexpected decimal tuple");
    }

    PyObject* sign_object = PyTuple_GET_ITEM(tuple, 0);
    PyObject* digits_object = PyTuple_GET_ITEM(tuple, 1);
    PyObject* exponent_object = PyTuple_GET_ITEM(tuple, 2);
    if (!PyLong_Check(sign_object) || !PyTuple_Check(digits_object) ||
        !PyLong_Check(exponent_object)) {
        Py_DECREF(tuple);
        fail("TYPE_ERROR", "invalid decimal representation");
    }
    const long sign = PyLong_AsLong(sign_object);
    if ((sign == -1 && PyErr_Occurred()) || (sign != 0 && sign != 1)) {
        Py_DECREF(tuple);
        python_failure("TYPE_ERROR", "invalid decimal sign");
    }
    int exponent_overflow = 0;
    const long long original_exponent =
        PyLong_AsLongLongAndOverflow(exponent_object, &exponent_overflow);
    if (exponent_overflow != 0 ||
        (original_exponent == -1 && PyErr_Occurred())) {
        Py_DECREF(tuple);
        python_failure("TYPE_ERROR",
                       "DECIMAL exponent cannot be represented exactly");
    }

    const Py_ssize_t digit_count = PyTuple_GET_SIZE(digits_object);
    if (digit_count <= 0) {
        Py_DECREF(tuple);
        fail("TYPE_ERROR", "invalid decimal digits");
    }
    std::string digits;
    digits.reserve(static_cast<std::size_t>(digit_count));
    for (Py_ssize_t i = 0; i < digit_count; ++i) {
        PyObject* item = PyTuple_GET_ITEM(digits_object, i);
        const long digit = PyLong_AsLong(item);
        if ((digit == -1 && PyErr_Occurred()) || digit < 0 || digit > 9) {
            Py_DECREF(tuple);
            python_failure("TYPE_ERROR", "invalid decimal digit");
        }
        digits.push_back(static_cast<char>('0' + digit));
    }
    Py_DECREF(tuple);

    DecimalValue result;
    result.negative = sign == 1;
    result.original_exponent = static_cast<std::int64_t>(original_exponent);
    if (digits.find_first_not_of('0') == std::string::npos) {
        result.digits = "0";
        result.exponent = 0;
        return result;
    }

    std::size_t trailing_zeroes = 0;
    while (digits.size() > 1 && digits.back() == '0') {
        digits.pop_back();
        ++trailing_zeroes;
    }
    if (trailing_zeroes >
            static_cast<std::size_t>(INT64_MAX) ||
        original_exponent >
            INT64_MAX - static_cast<std::int64_t>(trailing_zeroes)) {
        fail("TYPE_ERROR", "DECIMAL exponent cannot be represented exactly");
    }
    result.digits = std::move(digits);
    result.exponent = static_cast<std::int64_t>(original_exponent +
                                                trailing_zeroes);
    return result;
}

py::object decimal_to_python(const DecimalValue& value) {
    if (g_decimal_type == nullptr) {
        fail("INTERNAL_ERROR", "decimal support is not initialized");
    }
    std::size_t trailing_zeroes = 0;
    if (!value.is_zero()) {
        if (value.exponent < value.original_exponent) {
            fail("INTERNAL_ERROR", "invalid stored decimal exponent");
        }
        const std::uint64_t difference =
            static_cast<std::uint64_t>(value.exponent) -
            static_cast<std::uint64_t>(value.original_exponent);
        if (difference > 1'000'000'000ULL) {
            fail("INTERNAL_ERROR", "invalid stored decimal exponent");
        }
        trailing_zeroes = static_cast<std::size_t>(difference);
    }
    const std::size_t digit_count =
        value.is_zero() ? 1 : value.digits.size() + trailing_zeroes;
    PyObject* digits = PyTuple_New(static_cast<Py_ssize_t>(digit_count));
    if (digits == nullptr) {
        python_failure("RESOURCE_EXHAUSTED", "cannot allocate decimal digits");
    }
    for (std::size_t i = 0; i < digit_count; ++i) {
        char digit = '0';
        if (!value.is_zero()) {
            digit = i < value.digits.size()
                        ? value.digits[i]
                        : '0';
        }
        PyObject* item = PyLong_FromLong(digit - '0');
        if (item == nullptr) {
            Py_DECREF(digits);
            python_failure("RESOURCE_EXHAUSTED",
                           "cannot allocate decimal digit");
        }
        PyTuple_SET_ITEM(digits, static_cast<Py_ssize_t>(i), item);
    }
    PyObject* exponent = PyLong_FromLongLong(value.original_exponent);
    PyObject* sign = PyLong_FromLong(value.negative ? 1 : 0);
    PyObject* arguments = PyTuple_New(3);
    if (exponent == nullptr || sign == nullptr || arguments == nullptr) {
        Py_XDECREF(exponent);
        Py_XDECREF(sign);
        Py_XDECREF(arguments);
        Py_DECREF(digits);
        python_failure("RESOURCE_EXHAUSTED", "cannot allocate decimal value");
    }
    PyTuple_SET_ITEM(arguments, 0, sign);
    PyTuple_SET_ITEM(arguments, 1, digits);
    PyTuple_SET_ITEM(arguments, 2, exponent);
    PyObject* result = PyObject_CallOneArg(g_decimal_type, arguments);
    Py_DECREF(arguments);
    if (result == nullptr) {
        python_failure("RESOURCE_EXHAUSTED", "cannot construct Decimal value");
    }
    return py::reinterpret_steal<py::object>(result);
}

std::int64_t micros_from_parts(int year, unsigned month, unsigned day,
                               unsigned hour, unsigned minute, unsigned second,
                               unsigned micros) {
    return datetime_to_micros(year, month, day, hour, minute, second, micros);
}

std::int64_t timestamp_micros_from_python(py::handle object,
                                          bool require_aware) {
    if (!PyDateTime_Check(object.ptr())) {
        fail("TYPE_ERROR", "timestamp column requires datetime.datetime");
    }
    PyObject* tzinfo = PyDateTime_DATE_GET_TZINFO(object.ptr());
    if (require_aware) {
        if (tzinfo == nullptr || tzinfo == Py_None) {
            fail("TYPE_ERROR", "TIMESTAMP requires a timezone-aware datetime");
        }
        PyObject* offset =
            PyObject_CallMethod(object.ptr(), "utcoffset", nullptr);
        if (offset == nullptr) {
            python_failure("TYPE_ERROR",
                           "cannot determine the datetime UTC offset");
        }
        const bool no_offset = offset == Py_None;
        Py_DECREF(offset);
        if (no_offset) {
            fail("TYPE_ERROR", "TIMESTAMP requires a timezone-aware datetime");
        }

        PyObject* utc =
            PyObject_CallMethod(object.ptr(), "astimezone", "O",
                                PyDateTimeAPI->TimeZone_UTC);
        if (utc == nullptr) {
            python_failure(
                "TYPE_ERROR",
                "TIMESTAMP value cannot be normalized to UTC within range");
        }
        if (!PyDateTime_Check(utc)) {
            Py_DECREF(utc);
            fail("INTERNAL_ERROR", "astimezone returned a non-datetime");
        }
        const std::int64_t micros = micros_from_parts(
            PyDateTime_GET_YEAR(utc), static_cast<unsigned>(
                                          PyDateTime_GET_MONTH(utc)),
            static_cast<unsigned>(PyDateTime_GET_DAY(utc)),
            static_cast<unsigned>(PyDateTime_DATE_GET_HOUR(utc)),
            static_cast<unsigned>(PyDateTime_DATE_GET_MINUTE(utc)),
            static_cast<unsigned>(PyDateTime_DATE_GET_SECOND(utc)),
            static_cast<unsigned>(PyDateTime_DATE_GET_MICROSECOND(utc)));
        Py_DECREF(utc);
        return micros;
    }

    if (tzinfo != Py_None) {
        fail("TYPE_ERROR", "TIMESTAMP_NTZ requires a timezone-naive datetime");
    }
    return micros_from_parts(
        PyDateTime_GET_YEAR(object.ptr()),
        static_cast<unsigned>(PyDateTime_GET_MONTH(object.ptr())),
        static_cast<unsigned>(PyDateTime_GET_DAY(object.ptr())),
        static_cast<unsigned>(PyDateTime_DATE_GET_HOUR(object.ptr())),
        static_cast<unsigned>(PyDateTime_DATE_GET_MINUTE(object.ptr())),
        static_cast<unsigned>(PyDateTime_DATE_GET_SECOND(object.ptr())),
        static_cast<unsigned>(PyDateTime_DATE_GET_MICROSECOND(object.ptr())));
}

}  // namespace

void initialize() {
    PyDateTime_IMPORT;
    if (PyDateTimeAPI == nullptr) {
        PyErr_Clear();
        fail("INTERNAL_ERROR", "cannot initialize Python datetime C API");
    }
    if (g_decimal_type == nullptr) {
        py::object decimal_module = py::module_::import("decimal");
        py::object decimal_type = decimal_module.attr("Decimal");
        g_decimal_type = decimal_type.release().ptr();
    }
}

py::object fast_sequence(py::handle object, const char* error_code,
                         const char* message) {
    PyObject* fast = PySequence_Fast(object.ptr(), message);
    if (fast == nullptr) {
        PyErr_Clear();
        fail(error_code, message);
    }
    return py::reinterpret_steal<py::object>(fast);
}

std::vector<TypeCode> parse_type_codes(py::handle sequence) {
    py::object fast = fast_sequence(sequence, "INVALID_ARGUMENT",
                                    "type codes must be a sequence");
    const Py_ssize_t count = PySequence_Fast_GET_SIZE(fast.ptr());
    if (count <= 0) {
        fail("INVALID_ARGUMENT", "type code sequence must not be empty");
    }
    std::vector<TypeCode> result;
    result.reserve(static_cast<std::size_t>(count));
    for (Py_ssize_t i = 0; i < count; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(fast.ptr(), i);
        if (!PyUnicode_Check(item)) {
            fail("INVALID_ARGUMENT", "type code must be a string");
        }
        Py_ssize_t size = 0;
        const char* text = PyUnicode_AsUTF8AndSize(item, &size);
        if (text == nullptr) {
            python_failure("INVALID_ARGUMENT",
                           "type code must be valid UTF-8 text");
        }
        TypeCode code{};
        if (!parse_type_code(std::string_view(text, static_cast<std::size_t>(size)),
                             code)) {
            fail("INVALID_ARGUMENT",
                 "unknown type code at position " + std::to_string(i));
        }
        result.push_back(code);
    }
    return result;
}

std::int64_t parse_control_int(py::handle object, std::int64_t minimum,
                               std::int64_t maximum, const char* name) {
    const std::int64_t value =
        signed_int64(object, "INVALID_ARGUMENT", name);
    if (value < minimum || value > maximum) {
        fail("INVALID_ARGUMENT",
             std::string(name) + " is outside the allowed range");
    }
    return value;
}

std::int64_t parse_id(py::handle object, const char* name) {
    return parse_control_int(object, 1, kMaxInt64, name);
}

std::int64_t parse_nonnegative(py::handle object, const char* name) {
    return parse_control_int(object, 0, kMaxInt64, name);
}

std::optional<std::int64_t> parse_optional_nonnegative(py::handle object,
                                                       const char* name) {
    if (object.is_none()) {
        return std::nullopt;
    }
    return parse_nonnegative(object, name);
}

std::vector<std::int64_t> parse_rid_sequence(py::handle sequence,
                                             const char* name) {
    py::object fast = fast_sequence(sequence, "INVALID_ARGUMENT",
                                    "RID collection must be a sequence");
    const Py_ssize_t count = PySequence_Fast_GET_SIZE(fast.ptr());
    std::vector<std::int64_t> result;
    result.reserve(static_cast<std::size_t>(count));
    for (Py_ssize_t i = 0; i < count; ++i) {
        result.push_back(parse_id(PySequence_Fast_GET_ITEM(fast.ptr(), i), name));
    }
    return result;
}

Value parse_value(py::handle object, TypeCode type) {
    if (object.is_none()) {
        return std::monostate{};
    }
    switch (type) {
        case TypeCode::BOOL:
            if (!PyBool_Check(object.ptr())) {
                fail("TYPE_ERROR", "BOOL value must be bool");
            }
            return BoolValue{object.ptr() == Py_True};
        case TypeCode::INT: {
            if (!PyLong_Check(object.ptr()) || PyBool_Check(object.ptr())) {
                fail("TYPE_ERROR", "INT value must be a Python int (not bool)");
            }
            return IntValue{signed_int64(object, "TYPE_ERROR", "integer value")};
        }
        case TypeCode::DECIMAL:
            return decimal_from_python(object);
        case TypeCode::TEXT: {
            if (!PyUnicode_Check(object.ptr())) {
                fail("TYPE_ERROR", "TEXT value must be str");
            }
            Py_ssize_t size = 0;
            const char* data = PyUnicode_AsUTF8AndSize(object.ptr(), &size);
            if (data == nullptr) {
                python_failure("TYPE_ERROR",
                               "TEXT value must be encodable as UTF-8");
            }
            return TextValue{std::string(data, static_cast<std::size_t>(size))};
        }
        case TypeCode::DATE: {
            if (!PyDate_Check(object.ptr()) ||
                PyDateTime_Check(object.ptr())) {
                fail("TYPE_ERROR", "DATE value must be date (not datetime)");
            }
            return DateValue{static_cast<std::int32_t>(
                days_from_civil(PyDateTime_GET_YEAR(object.ptr()),
                                static_cast<unsigned>(
                                    PyDateTime_GET_MONTH(object.ptr())),
                                static_cast<unsigned>(
                                    PyDateTime_GET_DAY(object.ptr()))))};
        }
        case TypeCode::TIMESTAMP:
            return TimestampValue{timestamp_micros_from_python(object, true)};
        case TypeCode::TIMESTAMP_NTZ:
            return TimestampNtzValue{
                timestamp_micros_from_python(object, false)};
        case TypeCode::BYTES: {
            if (!PyBytes_Check(object.ptr())) {
                fail("TYPE_ERROR", "BYTES value must be bytes");
            }
            char* data = nullptr;
            Py_ssize_t size = 0;
            if (PyBytes_AsStringAndSize(object.ptr(), &data, &size) != 0) {
                python_failure("TYPE_ERROR", "invalid bytes value");
            }
            return BytesValue{std::string(data, static_cast<std::size_t>(size))};
        }
    }
    fail("INTERNAL_ERROR", "unreachable type code");
}

Row parse_row(py::handle object, const std::vector<TypeCode>& column_types) {
    if (!PyTuple_Check(object.ptr())) {
        fail("TYPE_ERROR", "row must be a tuple");
    }
    if (PyTuple_GET_SIZE(object.ptr()) !=
        static_cast<Py_ssize_t>(column_types.size())) {
        fail("TYPE_ERROR", "row has the wrong number of values");
    }
    Row row;
    row.reserve(column_types.size());
    for (std::size_t i = 0; i < column_types.size(); ++i) {
        row.push_back(parse_value(
            py::handle(PyTuple_GET_ITEM(object.ptr(),
                                        static_cast<Py_ssize_t>(i))),
            column_types[i]));
    }
    return row;
}

Key parse_key(py::handle object, const std::vector<TypeCode>& key_types) {
    if (!PyTuple_Check(object.ptr())) {
        fail("TYPE_ERROR", "key must be a tuple");
    }
    if (PyTuple_GET_SIZE(object.ptr()) !=
        static_cast<Py_ssize_t>(key_types.size())) {
        fail("TYPE_ERROR", "key has the wrong number of values");
    }
    Key key;
    key.reserve(key_types.size());
    for (std::size_t i = 0; i < key_types.size(); ++i) {
        key.push_back(parse_value(
            py::handle(PyTuple_GET_ITEM(object.ptr(),
                                        static_cast<Py_ssize_t>(i))),
            key_types[i]));
    }
    return key;
}

TypedValue parse_sort_value(py::handle object) {
    if (object.is_none()) {
        return TypedValue{std::nullopt, std::monostate{}};
    }
    if (PyBool_Check(object.ptr())) {
        return TypedValue{TypeCode::BOOL,
                          BoolValue{object.ptr() == Py_True}};
    }
    if (PyLong_Check(object.ptr())) {
        return TypedValue{
            TypeCode::INT,
            IntValue{signed_int64(object, "TYPE_ERROR", "sort key value")}};
    }
    if (PyDateTime_Check(object.ptr())) {
        const bool aware = PyDateTime_DATE_GET_TZINFO(object.ptr()) != Py_None;
        if (aware) {
            return TypedValue{
                TypeCode::TIMESTAMP,
                TimestampValue{timestamp_micros_from_python(object, true)}};
        }
        return TypedValue{
            TypeCode::TIMESTAMP_NTZ,
            TimestampNtzValue{timestamp_micros_from_python(object, false)}};
    }
    if (PyDate_Check(object.ptr())) {
        return TypedValue{
            TypeCode::DATE,
            DateValue{static_cast<std::int32_t>(days_from_civil(
                PyDateTime_GET_YEAR(object.ptr()),
                static_cast<unsigned>(PyDateTime_GET_MONTH(object.ptr())),
                static_cast<unsigned>(PyDateTime_GET_DAY(object.ptr()))))}};
    }
    if (PyUnicode_Check(object.ptr())) {
        return TypedValue{TypeCode::TEXT, parse_value(object, TypeCode::TEXT)};
    }
    if (PyBytes_Check(object.ptr())) {
        return TypedValue{TypeCode::BYTES,
                          parse_value(object, TypeCode::BYTES)};
    }
    if (g_decimal_type != nullptr &&
        PyObject_IsInstance(object.ptr(), g_decimal_type) == 1) {
        return TypedValue{TypeCode::DECIMAL, decimal_from_python(object)};
    }
    if (PyErr_Occurred()) {
        PyErr_Clear();
    }
    fail("TYPE_ERROR", "unsupported sort key value type");
}

py::object value_to_python(const Value& value, TypeCode type) {
    if (is_null(value)) {
        return py::none();
    }
    switch (type) {
        case TypeCode::BOOL:
            return py::bool_(std::get<BoolValue>(value).value);
        case TypeCode::INT:
            return py::int_(std::get<IntValue>(value).value);
        case TypeCode::DECIMAL:
            return decimal_to_python(std::get<DecimalValue>(value));
        case TypeCode::TEXT: {
            const auto& text = std::get<TextValue>(value).value;
            PyObject* result = PyUnicode_DecodeUTF8(
                text.data(), static_cast<Py_ssize_t>(text.size()), "strict");
            if (result == nullptr) {
                python_failure("INTERNAL_ERROR",
                               "stored TEXT is not valid UTF-8");
            }
            return py::reinterpret_steal<py::object>(result);
        }
        case TypeCode::DATE: {
            int year = 0;
            unsigned month = 0;
            unsigned day = 0;
            civil_from_days(std::get<DateValue>(value).days, year, month, day);
            PyObject* result = PyDate_FromDate(year, static_cast<int>(month),
                                               static_cast<int>(day));
            if (result == nullptr) {
                python_failure("INTERNAL_ERROR", "stored DATE is invalid");
            }
            return py::reinterpret_steal<py::object>(result);
        }
        case TypeCode::TIMESTAMP: {
            int year = 0;
            unsigned month = 0, day = 0, hour = 0, minute = 0, second = 0,
                     usec = 0;
            micros_to_datetime(std::get<TimestampValue>(value).micros, year,
                               month, day, hour, minute, second, usec);
            PyObject* result = PyDateTimeAPI->DateTime_FromDateAndTime(
                year, static_cast<int>(month), static_cast<int>(day),
                static_cast<int>(hour), static_cast<int>(minute),
                static_cast<int>(second), static_cast<int>(usec),
                PyDateTimeAPI->TimeZone_UTC, PyDateTimeAPI->DateTimeType);
            if (result == nullptr) {
                python_failure("INTERNAL_ERROR",
                               "stored TIMESTAMP is invalid");
            }
            return py::reinterpret_steal<py::object>(result);
        }
        case TypeCode::TIMESTAMP_NTZ: {
            int year = 0;
            unsigned month = 0, day = 0, hour = 0, minute = 0, second = 0,
                     usec = 0;
            micros_to_datetime(std::get<TimestampNtzValue>(value).micros, year,
                               month, day, hour, minute, second, usec);
            PyObject* result = PyDateTimeAPI->DateTime_FromDateAndTime(
                year, static_cast<int>(month), static_cast<int>(day),
                static_cast<int>(hour), static_cast<int>(minute),
                static_cast<int>(second), static_cast<int>(usec), Py_None,
                PyDateTimeAPI->DateTimeType);
            if (result == nullptr) {
                python_failure("INTERNAL_ERROR",
                               "stored TIMESTAMP_NTZ is invalid");
            }
            return py::reinterpret_steal<py::object>(result);
        }
        case TypeCode::BYTES: {
            const auto& bytes = std::get<BytesValue>(value).value;
            PyObject* result = PyBytes_FromStringAndSize(
                bytes.data(), static_cast<Py_ssize_t>(bytes.size()));
            if (result == nullptr) {
                python_failure("RESOURCE_EXHAUSTED",
                               "cannot allocate BYTES value");
            }
            return py::reinterpret_steal<py::object>(result);
        }
    }
    fail("INTERNAL_ERROR", "unreachable type code");
}

py::tuple row_to_python(const Row& row,
                        const std::vector<TypeCode>& types) {
    py::tuple result(row.size());
    for (std::size_t i = 0; i < row.size(); ++i) {
        result[i] = value_to_python(row[i], types[i]);
    }
    return result;
}

py::tuple rids_to_python(const std::vector<std::int64_t>& rids) {
    py::tuple result(rids.size());
    for (std::size_t i = 0; i < rids.size(); ++i) {
        result[i] = py::int_(rids[i]);
    }
    return result;
}

}  // namespace db_hotpath::pyconv

#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#ifdef _DEBUG
#include <crtdbg.h>
#endif

#include "core/errors.hpp"
#include "core/types.hpp"
#include "index/bplus_tree.hpp"
#include "sorting/sort.hpp"
#include "storage/engine.hpp"
#include "storage/index_store.hpp"

namespace {

using namespace db_hotpath;
namespace fs = std::filesystem;

class TestFailure : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

void check_true(bool condition, const char* expression, int line) {
    if (!condition) {
        throw TestFailure("line " + std::to_string(line) + ": " +
                          expression);
    }
}

#define CHECK_TRUE(...) \
    check_true(static_cast<bool>((__VA_ARGS__)), #__VA_ARGS__, __LINE__)

template <typename Function>
void expect_error(std::string_view expected_code, Function&& function,
                  const char* expression) {
    try {
        std::forward<Function>(function)();
    } catch (const HotpathError& error) {
        if (error.code() == expected_code) {
            return;
        }
        throw TestFailure(std::string("line expected HotpathError.") +
                          std::string(expected_code) + " from " + expression +
                          ", got " + error.code() + ": " + error.message());
    } catch (const std::exception& error) {
        throw TestFailure(std::string("unexpected raw exception from ") +
                          expression + ": " + error.what());
    }
    throw TestFailure(std::string("expected HotpathError.") +
                      std::string(expected_code) + " from " + expression);
}

#define EXPECT_ERROR(code, ...) \
    expect_error((code), [&]() { static_cast<void>((__VA_ARGS__)); }, \
                 #__VA_ARGS__)

std::string path_utf8(const fs::path& path) {
    const std::u8string text = path.u8string();
    return std::string(reinterpret_cast<const char*>(text.data()),
                       text.size());
}

fs::path test_root() {
    std::optional<std::string> configured;
#ifdef _WIN32
    char* raw_value = nullptr;
    std::size_t raw_length = 0;
    if (_dupenv_s(&raw_value, &raw_length, "DB_HOTPATH_TEST_ROOT") == 0 &&
        raw_value != nullptr) {
        configured = std::string(raw_value);
        std::free(raw_value);
    }
#else
    if (const char* raw_value = std::getenv("DB_HOTPATH_TEST_ROOT")) {
        if (raw_value[0] != '\0') {
            configured = std::string(raw_value);
        }
    }
#endif
    if (configured.has_value() && !configured->empty()) {
        return fs::path(*configured);
    }
    std::error_code error;
    const fs::path temporary = fs::temp_directory_path(error);
    if (error) {
        throw TestFailure("cannot locate a temporary directory: " +
                          error.message());
    }
    return temporary;
}

class TempDir {
public:
    TempDir() {
        static int sequence = 0;
        const fs::path root = test_root();
        std::error_code error;
        fs::create_directories(root, error);
        if (error) {
            throw TestFailure("cannot create native test root: " +
                              error.message());
        }
        for (int attempt = 0; attempt < 100; ++attempt) {
            const auto stamp = std::chrono::steady_clock::now()
                                   .time_since_epoch()
                                   .count();
            path_ = root / ("db_hotpath_native_" +
                            std::to_string(++sequence) + "_" +
                            std::to_string(stamp));
            std::error_code create_error;
            if (fs::create_directory(path_, create_error)) {
                return;
            }
            if (create_error) {
                throw TestFailure("cannot create native test directory: " +
                                  create_error.message());
            }
        }
        throw TestFailure("cannot allocate a unique native test directory");
    }

    ~TempDir() {
        std::error_code ignored;
        fs::remove_all(path_, ignored);
    }

    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;

    [[nodiscard]] const fs::path& path() const noexcept {
        return path_;
    }

private:
    fs::path path_;
};

DecimalValue make_decimal(std::string digits, std::int64_t exponent,
                          bool negative = false) {
    DecimalValue value;
    value.negative = negative;
    value.original_exponent = exponent;
    if (digits.find_first_not_of('0') == std::string::npos) {
        value.digits = "0";
        value.exponent = 0;
        return value;
    }
    std::size_t removed = 0;
    while (digits.size() > 1 && digits.back() == '0') {
        digits.pop_back();
        ++removed;
    }
    value.digits = std::move(digits);
    value.exponent = exponent + static_cast<std::int64_t>(removed);
    return value;
}

bool same_value(const Value& lhs, const Value& rhs) {
    if (lhs.index() != rhs.index()) {
        return false;
    }
    switch (lhs.index()) {
        case 0:
            return true;
        case 1:
            return std::get<BoolValue>(lhs).value ==
                   std::get<BoolValue>(rhs).value;
        case 2:
            return std::get<IntValue>(lhs).value ==
                   std::get<IntValue>(rhs).value;
        case 3:
            return compare_decimal(std::get<DecimalValue>(lhs),
                                   std::get<DecimalValue>(rhs)) == 0;
        case 4:
            return std::get<TextValue>(lhs).value ==
                   std::get<TextValue>(rhs).value;
        case 5:
            return std::get<DateValue>(lhs).days ==
                   std::get<DateValue>(rhs).days;
        case 6:
            return std::get<TimestampValue>(lhs).micros ==
                   std::get<TimestampValue>(rhs).micros;
        case 7:
            return std::get<TimestampNtzValue>(lhs).micros ==
                   std::get<TimestampNtzValue>(rhs).micros;
        case 8:
            return std::get<BytesValue>(lhs).value ==
                   std::get<BytesValue>(rhs).value;
        default:
            return false;
    }
}

bool same_row(const Row& lhs, const Row& rhs) {
    if (lhs.size() != rhs.size()) {
        return false;
    }
    for (std::size_t i = 0; i < lhs.size(); ++i) {
        if (!same_value(lhs[i], rhs[i])) {
            return false;
        }
    }
    return true;
}

bool entry_less(const IndexEntry& lhs, const IndexEntry& rhs,
                const std::vector<TypeCode>& types) {
    const std::int64_t order = compare_keys(lhs.key, rhs.key, types, true);
    if (order != 0) {
        return order < 0;
    }
    return lhs.rid < rhs.rid;
}

Key tree_key(int value) {
    Value first = value % 151 == 0 ? Value{std::monostate{}}
                                    : Value{IntValue{value}};
    if (value % 37 == 0) {
        return Key{std::move(first), std::monostate{}};
    }
    char buffer[16];
    std::snprintf(buffer, sizeof(buffer), "%05d", value);
    return Key{std::move(first), TextValue{buffer}};
}

std::uint64_t lcg_next(std::uint64_t& state) {
    state = state * 6364136223846793005ULL + 1442695040888963407ULL;
    return state;
}

void test_types_and_decimal_comparison() {
    CHECK_TRUE(days_from_civil(1970, 1, 1) == 0);
    const std::pair<int, unsigned> dates[] = {
        {1, 1}, {1970, 1}, {2024, 2}, {9999, 12}};
    const unsigned days_of_month[] = {1, 1, 29, 31};
    for (std::size_t i = 0; i < 4; ++i) {
        int year = 0;
        unsigned month = 0;
        unsigned day = 0;
        const unsigned month_value = dates[i].second;
        const std::int64_t serial = days_from_civil(
            dates[i].first, month_value, days_of_month[i]);
        civil_from_days(serial, year, month, day);
        CHECK_TRUE(year == dates[i].first && month == month_value &&
                   day == days_of_month[i]);
        CHECK_TRUE(valid_date_days(serial));
    }
    const std::int64_t micros =
        datetime_to_micros(2024, 1, 2, 3, 4, 5, 6);
    int year = 0;
    unsigned month = 0, day = 0, hour = 0, minute = 0, second = 0,
             usec = 0;
    micros_to_datetime(micros, year, month, day, hour, minute, second, usec);
    CHECK_TRUE(year == 2024 && month == 1 && day == 2 && hour == 3 &&
               minute == 4 && second == 5 && usec == 6);
    const std::int64_t min_micros = datetime_to_micros(1, 1, 1, 0, 0, 0, 0);
    const std::int64_t max_micros =
        datetime_to_micros(9999, 12, 31, 23, 59, 59, 999999);
    CHECK_TRUE(valid_timestamp_micros(min_micros));
    CHECK_TRUE(valid_timestamp_micros(max_micros));
    CHECK_TRUE(!valid_timestamp_micros(min_micros - 1));
    CHECK_TRUE(!valid_timestamp_micros(max_micros + 1));

    const DecimalValue one = make_decimal("100", -2);
    const DecimalValue one_short = make_decimal("1", 0);
    const DecimalValue one_e5 = make_decimal("1", 5);
    const DecimalValue negative_one = make_decimal("1", 0, true);
    const DecimalValue negative_zero = make_decimal("000", -2, true);
    const DecimalValue zero = make_decimal("0", 0);
    const DecimalValue neg_150 = make_decimal("1500", -3, true);
    const DecimalValue neg_15 = make_decimal("15", -1, true);
    CHECK_TRUE(one.digits == "1" && one.exponent == 0 &&
               one.original_exponent == -2);
    CHECK_TRUE(compare_decimal(one, one_short) == 0);
    CHECK_TRUE(compare_decimal(one, one_e5) < 0);
    CHECK_TRUE(compare_decimal(negative_one, one) < 0);
    CHECK_TRUE(compare_decimal(negative_one, zero) < 0);
    CHECK_TRUE(compare_decimal(negative_zero, zero) == 0);
    CHECK_TRUE(negative_zero.is_zero());
    CHECK_TRUE(compare_decimal(neg_150, neg_15) == 0);
    CHECK_TRUE(compare_decimal(neg_15, negative_one) < 0);
    const DecimalValue huge_low{false, "1",
                                std::numeric_limits<std::int64_t>::max() - 2,
                                std::numeric_limits<std::int64_t>::max() - 2};
    const DecimalValue huge_high{false, "9",
                                 std::numeric_limits<std::int64_t>::max() - 2,
                                 std::numeric_limits<std::int64_t>::max() - 2};
    CHECK_TRUE(compare_decimal(huge_low, huge_high) < 0);

    CHECK_TRUE(compare_values(Value{BoolValue{false}}, Value{BoolValue{true}},
                              TypeCode::BOOL) < 0);
    CHECK_TRUE(compare_values(Value{IntValue{-5}}, Value{IntValue{2}},
                              TypeCode::INT) < 0);
    CHECK_TRUE(compare_values(Value{DecimalValue{one}},
                              Value{DecimalValue{one_short}},
                              TypeCode::DECIMAL) == 0);
    CHECK_TRUE(compare_values(Value{TextValue{"a"}}, Value{TextValue{"z"}},
                              TypeCode::TEXT) < 0);
    CHECK_TRUE(compare_values(Value{TextValue{"\xC3\xA9"}},
                              Value{TextValue{"z"}}, TypeCode::TEXT) > 0);
    CHECK_TRUE(compare_values(Value{DateValue{1}}, Value{DateValue{2}},
                              TypeCode::DATE) < 0);
    CHECK_TRUE(compare_values(Value{TimestampValue{1}},
                              Value{TimestampValue{2}},
                              TypeCode::TIMESTAMP) < 0);
    CHECK_TRUE(compare_values(Value{TimestampNtzValue{2}},
                              Value{TimestampNtzValue{1}},
                              TypeCode::TIMESTAMP_NTZ) > 0);
    CHECK_TRUE(compare_values(Value{BytesValue{std::string("\x00", 1)}},
                              Value{BytesValue{std::string("\x00\x01", 2)}},
                              TypeCode::BYTES) < 0);
    CHECK_TRUE(compare_values(Value{BytesValue{std::string("\xFF", 1)}},
                              Value{BytesValue{std::string("\x7F", 1)}},
                              TypeCode::BYTES) > 0);

    const std::vector<TypeCode> key_types{TypeCode::INT, TypeCode::TEXT};
    const Key smaller{IntValue{1}, TextValue{"z"}};
    const Key larger{IntValue{2}, TextValue{"a"}};
    const Key with_null{std::monostate{}, TextValue{"a"}};
    CHECK_TRUE(compare_keys(smaller, larger, key_types, true) < 0);
    CHECK_TRUE(compare_keys(larger, with_null, key_types, true) < 0);
    CHECK_TRUE(compare_keys(larger, with_null, key_types, false) > 0);
    CHECK_TRUE(compare_keys(Key{IntValue{1}, TextValue{"a"}},
                            Key{IntValue{1}, TextValue{"a"}}, key_types,
                            true) == 0);

    TypeCode parsed = TypeCode::BOOL;
    CHECK_TRUE(parse_type_code("TIMESTAMP_NTZ", parsed));
    CHECK_TRUE(parsed == TypeCode::TIMESTAMP_NTZ);
    CHECK_TRUE(std::string_view(type_code_name(parsed)) == "TIMESTAMP_NTZ");
    CHECK_TRUE(!parse_type_code("FLOAT", parsed));
    CHECK_TRUE(parse_type_code("BYTES", parsed) && parsed == TypeCode::BYTES);
}

void test_sort_keys_native() {
    const std::vector<Key> keys{
        Key{IntValue{2}, TextValue{"b"}},
        Key{IntValue{1}, TextValue{"c"}},
        Key{IntValue{2}, TextValue{"a"}},
        Key{std::monostate{}, TextValue{"z"}},
        Key{IntValue{1}, std::monostate{}},
        Key{IntValue{2}, std::monostate{}},
    };
    const std::vector<SortFieldSpec> ascending_then_descending{
        {false, std::nullopt}, {true, std::nullopt}};
    const std::vector<std::size_t> expected{4, 1, 5, 0, 2, 3};
    CHECK_TRUE(sort_keys(keys, ascending_then_descending, std::nullopt) ==
               expected);
    CHECK_TRUE(sort_keys(keys, ascending_then_descending,
                         std::optional<std::size_t>{3}) ==
               std::vector<std::size_t>{4, 1, 5});
    CHECK_TRUE(sort_keys(keys, ascending_then_descending,
                         std::optional<std::size_t>{0})
                   .empty());
    CHECK_TRUE(sort_keys(keys, ascending_then_descending,
                         std::optional<std::size_t>{100}) == expected);

    const std::vector<SortFieldSpec> descending_nulls_last{
        {true, std::nullopt}, {true, false}};
    CHECK_TRUE(sort_keys(keys, descending_nulls_last, std::nullopt) ==
               std::vector<std::size_t>{3, 0, 2, 5, 1, 4});
    const std::vector<SortFieldSpec> explicit_nulls_first{
        {false, true}, {true, true}};
    CHECK_TRUE(sort_keys(keys, explicit_nulls_first, std::nullopt) ==
               std::vector<std::size_t>{3, 4, 1, 5, 0, 2});

    const std::vector<Key> tied{
        Key{IntValue{1}}, Key{IntValue{0}}, Key{IntValue{1}},
        Key{IntValue{1}}, Key{IntValue{0}}, Key{IntValue{1}}};
    const std::vector<SortFieldSpec> one_field{{false, std::nullopt}};
    const std::vector<std::size_t> tied_order{1, 4, 0, 2, 3, 5};
    CHECK_TRUE(sort_keys(tied, one_field, std::nullopt) == tied_order);
    for (std::size_t limit = 0; limit <= tied.size() + 1; ++limit) {
        const std::vector<std::size_t> sliced(tied_order.begin(),
                                               tied_order.begin() +
                                                   std::min(limit, tied.size()));
        CHECK_TRUE(sort_keys(tied, one_field, limit) == sliced);
    }

    const std::vector<Key> all_null{Key{std::monostate{}},
                                    Key{std::monostate{}}};
    CHECK_TRUE(sort_keys(all_null, one_field, std::nullopt) ==
               std::vector<std::size_t>{0, 1});

    CHECK_TRUE(sort_keys(std::vector<Key>{}, {}, std::nullopt).empty());

    const std::vector<Key> zero_column_keys{Key{}};
    EXPECT_ERROR("INVALID_ARGUMENT",
                 sort_keys(zero_column_keys, std::vector<SortFieldSpec>{},
                           std::nullopt));
    const std::vector<Key> inconsistent{
        Key{IntValue{1}}, Key{IntValue{1}, IntValue{2}}};
    EXPECT_ERROR("INVALID_ARGUMENT",
                 sort_keys(inconsistent, one_field, std::nullopt));
    EXPECT_ERROR("INVALID_ARGUMENT",
                 sort_keys(tied, std::vector<SortFieldSpec>{}, std::nullopt));
    const std::vector<Key> mixed{Key{IntValue{1}}, Key{BoolValue{true}}};
    EXPECT_ERROR("TYPE_ERROR", sort_keys(mixed, one_field, std::nullopt));
}

void test_bplus_tree_native_regression() {
    const std::vector<TypeCode> types{TypeCode::INT, TypeCode::TEXT};
    BPlusTree tree(types);
    std::vector<IndexEntry> entries;
    entries.reserve(3500);
    for (int i = 0; i < 3500; ++i) {
        entries.push_back(IndexEntry{tree_key(i), static_cast<std::int64_t>(i + 1)});
        CHECK_TRUE(tree.insert(entries.back().key, entries.back().rid));
    }
    CHECK_TRUE(tree.size() == entries.size());
    CHECK_TRUE(!tree.insert(entries[0].key, entries[0].rid));

    std::vector<IndexEntry> model = entries;
    std::sort(model.begin(), model.end(),
              [&](const IndexEntry& lhs, const IndexEntry& rhs) {
                  return entry_less(lhs, rhs, types);
              });
    std::vector<std::int64_t> expected_all;
    expected_all.reserve(model.size());
    for (const IndexEntry& entry : model) {
        expected_all.push_back(entry.rid);
    }
    CHECK_TRUE(tree.range(std::nullopt, std::nullopt, true, false,
                          std::nullopt) == expected_all);
    CHECK_TRUE(tree.range(std::nullopt, std::nullopt, true, false, 37) ==
               std::vector<std::int64_t>(expected_all.begin(),
                                         expected_all.begin() + 37));
    CHECK_TRUE(tree.lookup(tree_key(151), 1) ==
               std::vector<std::int64_t>{152});
    CHECK_TRUE(tree.prefix_lookup(Key{IntValue{151}}, std::nullopt).empty());
    CHECK_TRUE(tree.prefix_lookup(Key{std::monostate{}}, 1) ==
               std::vector<std::int64_t>{152});

    const std::vector<TypeCode> first_column_types{TypeCode::INT};
    std::vector<std::int64_t> expected_prefix;
    for (const IndexEntry& entry : model) {
        if (compare_keys(Key{entry.key[0]}, Key{IntValue{100}},
                         first_column_types, true) >= 0 &&
            compare_keys(Key{entry.key[0]}, Key{IntValue{110}},
                         first_column_types, true) <= 0) {
            expected_prefix.push_back(entry.rid);
        }
    }
    CHECK_TRUE(tree.prefix_range(1, Key{IntValue{100}}, Key{IntValue{110}},
                                 true, true, std::nullopt) == expected_prefix);
    const Key range_low = tree_key(100);
    const Key range_high = tree_key(120);
    std::vector<std::int64_t> expected_range;
    for (const IndexEntry& entry : model) {
        if (compare_keys(entry.key, range_low, types, true) >= 0 &&
            compare_keys(entry.key, range_high, types, true) < 0) {
            expected_range.push_back(entry.rid);
        }
    }
    CHECK_TRUE(tree.range(range_low, range_high, true, false, std::nullopt) ==
               expected_range);

    std::vector<int> order(3500);
    for (int i = 0; i < 3500; ++i) {
        order[static_cast<std::size_t>(i)] = i;
    }
    std::uint64_t rng = 42;
    for (std::size_t i = order.size() - 1; i > 0; --i) {
        const std::size_t other =
            static_cast<std::size_t>(lcg_next(rng) % (i + 1));
        std::swap(order[i], order[other]);
    }
    std::vector<bool> alive(3500, true);
    for (std::size_t step = 0; step < order.size(); ++step) {
        const IndexEntry& entry =
            entries[static_cast<std::size_t>(order[step])];
        CHECK_TRUE(tree.erase(entry.key, entry.rid));
        CHECK_TRUE(!tree.erase(entry.key, entry.rid));
        alive[static_cast<std::size_t>(entry.rid - 1)] = false;
        if (step % 200 == 199 || step == 2999 || step == 3499) {
            std::vector<std::int64_t> expected;
            for (const IndexEntry& sorted_entry : model) {
                if (alive[static_cast<std::size_t>(sorted_entry.rid - 1)]) {
                    expected.push_back(sorted_entry.rid);
                }
            }
            CHECK_TRUE(tree.range(std::nullopt, std::nullopt, true, false,
                                  std::nullopt) == expected);
            CHECK_TRUE(tree.lookup(entry.key).empty());
        }
    }
    CHECK_TRUE(tree.size() == 0);
    CHECK_TRUE(tree.range(std::nullopt, std::nullopt, true, false,
                          std::nullopt)
                   .empty());
    const Key reused{IntValue{42}, TextValue{"reuse"}};
    CHECK_TRUE(tree.insert(reused, 9001));
    CHECK_TRUE(tree.range(std::nullopt, std::nullopt, true, false,
                          std::nullopt) ==
               std::vector<std::int64_t>{9001});
    CHECK_TRUE(tree.erase(reused, 9001));
    CHECK_TRUE(tree.size() == 0);
}

void test_engine_table_and_transactions() {
    TempDir directory;
    const std::string path = path_utf8(directory.path());
    auto engine = Engine::open(path);
    CHECK_TRUE(!engine->is_closed());
    CHECK_TRUE(!engine->in_transaction());
    CHECK_TRUE(engine->recovery_status() == "clean");
    EXPECT_ERROR("DATA_DIR_IN_USE", Engine::open(path));
    EXPECT_ERROR("NO_ACTIVE_TRANSACTION", engine->commit());
    EXPECT_ERROR("NO_ACTIVE_TRANSACTION", engine->rollback());
    EXPECT_ERROR("NO_ACTIVE_TRANSACTION",
                 engine->create_table(5, std::vector<TypeCode>{TypeCode::INT}));
    engine->begin();
    auto table = engine->create_table(
        5, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    CHECK_TRUE(engine->list_table_ids() == std::vector<std::int64_t>{5});
    EXPECT_ERROR("ALREADY_EXISTS",
                 engine->create_table(5, std::vector<TypeCode>{TypeCode::INT}));
    const auto rids = table->insert_many(std::vector<Row>{
        Row{IntValue{1}, TextValue{"a"}},
        Row{IntValue{2}, TextValue{"b"}},
        Row{IntValue{3}, std::monostate{}},
    });
    CHECK_TRUE(rids == (std::vector<std::int64_t>{1, 2, 3}));
    engine->commit();
    EXPECT_ERROR("NO_ACTIVE_TRANSACTION",
                 table->insert(Row{IntValue{4}, std::monostate{}}));
    engine->begin();
    CHECK_TRUE(table->update(2, Row{IntValue{20}, TextValue{"changed"}}));
    CHECK_TRUE(!table->update(999, Row{IntValue{0}, TextValue{""}}));
    CHECK_TRUE(table->erase(1));
    CHECK_TRUE(!table->erase(1));
    CHECK_TRUE(!table->get(1).has_value());
    const auto many = table->get_many(
        std::vector<std::int64_t>{2, 99, 2, 3});
    CHECK_TRUE(many.size() == 4);
    CHECK_TRUE(many[0].has_value() &&
               same_row(*many[0], Row{IntValue{20}, TextValue{"changed"}}));
    CHECK_TRUE(!many[1].has_value());
    CHECK_TRUE(many[2].has_value() && many[3].has_value() &&
               same_row(*many[3], Row{IntValue{3}, std::monostate{}}));
    auto rows = table->scan(std::nullopt, std::nullopt);
    CHECK_TRUE(rows.size() == 2 && rows[0].first == 2 && rows[1].first == 3);
    engine->rollback();
    CHECK_TRUE(table->count() == 3);
    rows = table->scan(std::nullopt, std::nullopt);
    CHECK_TRUE(rows.size() == 3 && rows[0].first == 1 &&
               same_row(rows[0].second, Row{IntValue{1}, TextValue{"a"}}));
    const auto page = table->scan(1, 1);
    CHECK_TRUE(page.size() == 1 && page[0].first == 2 &&
               same_row(page[0].second, Row{IntValue{2}, TextValue{"b"}}));
    CHECK_TRUE(table->scan(0, 0).empty());

    engine->begin();
    engine->drop_table(5);
    CHECK_TRUE(table->is_closed());
    CHECK_TRUE(engine->list_table_ids().empty());
    engine->rollback();
    CHECK_TRUE(table->is_closed());
    CHECK_TRUE(engine->list_table_ids() == std::vector<std::int64_t>{5});
    auto restored = engine->open_table(
        5, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    CHECK_TRUE(restored->count() == 3);
    EXPECT_ERROR("SCHEMA_MISMATCH",
                 engine->open_table(5, std::vector<TypeCode>{TypeCode::INT}));
    EXPECT_ERROR("NOT_FOUND",
                 engine->open_table(99, std::vector<TypeCode>{TypeCode::INT}));

    engine->begin();
    auto created = engine->create_table(9, std::vector<TypeCode>{TypeCode::BOOL});
    static_cast<void>(created->insert(Row{BoolValue{true}}));
    CHECK_TRUE(engine->list_table_ids() ==
               (std::vector<std::int64_t>{5, 9}));
    engine->rollback();
    CHECK_TRUE(created->is_closed());
    CHECK_TRUE(engine->list_table_ids() == std::vector<std::int64_t>{5});

    engine->begin();
    static_cast<void>(restored->insert(Row{IntValue{4}, std::monostate{}}));
    engine->commit();
    restored->close();
    engine->close();
    CHECK_TRUE(engine->is_closed());
    EXPECT_ERROR("CLOSED", engine->list_table_ids());
    engine->close();

    auto again = Engine::open(path);
    CHECK_TRUE(again->list_table_ids() == std::vector<std::int64_t>{5});
    again->begin();
    auto reopened = again->open_table(
        5, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    CHECK_TRUE(reopened->count() == 4);
    const auto reopened_rows = reopened->scan(std::nullopt, std::nullopt);
    CHECK_TRUE(reopened_rows.size() == 4 && reopened_rows.back().first == 4 &&
               same_row(reopened_rows.back().second,
                        Row{IntValue{4}, std::monostate{}}));
    CHECK_TRUE(reopened->insert(Row{IntValue{5}, TextValue{"rolled"}}) == 5);
    again->rollback();
    again->begin();
    CHECK_TRUE(reopened->insert(Row{IntValue{6}, TextValue{"rolled-again"}}) == 6);
    again->rollback();
    again->close();
    CHECK_TRUE(reopened->is_closed());

    auto third = Engine::open(path);
    third->begin();
    auto table_third = third->open_table(
        5, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    CHECK_TRUE(table_third->insert(Row{IntValue{7}, TextValue{"fresh"}}) == 7);
    third->rollback();
    third->close();
}

void test_engine_indexes_and_unique_persistence() {
    TempDir directory;
    const std::string path = path_utf8(directory.path());
    auto engine = Engine::open(path);
    engine->begin();
    static_cast<void>(engine->create_table(
        1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}));
    auto unique = engine->create_index(
        1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}, true);
    CHECK_TRUE(engine->list_table_ids() == std::vector<std::int64_t>{1});
    CHECK_TRUE(engine->list_index_ids() == std::vector<std::int64_t>{1});

    const Key k1{IntValue{1}, TextValue{"a"}};
    unique->insert(k1, 10);
    unique->insert(k1, 10);
    EXPECT_ERROR("UNIQUE_VIOLATION", unique->insert(k1, 11));
    CHECK_TRUE(unique->lookup(k1, std::nullopt) ==
               std::vector<std::int64_t>{10});
    const Key k2{IntValue{1}, std::monostate{}};
    unique->insert(k2, 12);
    unique->insert(k2, 13);
    CHECK_TRUE(unique->lookup(k2, std::nullopt) ==
               (std::vector<std::int64_t>{12, 13}));

    std::vector<std::pair<Key, std::int64_t>> conflicting_batch;
    conflicting_batch.emplace_back(Key{IntValue{2}, TextValue{"b"}}, 20);
    conflicting_batch.emplace_back(k1, 21);
    EXPECT_ERROR("UNIQUE_VIOLATION", unique->insert_many(conflicting_batch));
    CHECK_TRUE(unique->range(std::nullopt, std::nullopt, true, false,
                             std::nullopt) ==
               (std::vector<std::int64_t>{10, 12, 13}));
    const Key k3{IntValue{2}, TextValue{"b"}};
    const std::vector<std::pair<Key, std::int64_t>> in_batch_conflict{
        {k3, 22}, {k3, 23}};
    EXPECT_ERROR("UNIQUE_VIOLATION", unique->insert_many(in_batch_conflict));
    CHECK_TRUE(unique->lookup(k3, std::nullopt).empty());

    const Key k4{IntValue{3}, std::monostate{}};
    const Key k5{std::monostate{}, std::monostate{}};
    const std::vector<std::pair<Key, std::int64_t>> good_batch{
        {k3, 22}, {k3, 22}, {k4, 24}, {k5, 25}, {k5, 26}};
    unique->insert_many(good_batch);
    CHECK_TRUE(unique->lookup(k3, std::nullopt) ==
               std::vector<std::int64_t>{22});
    CHECK_TRUE(unique->lookup(k4, std::nullopt) ==
               std::vector<std::int64_t>{24});
    CHECK_TRUE(unique->lookup(k5, std::nullopt) ==
               (std::vector<std::int64_t>{25, 26}));
    CHECK_TRUE(unique->range(std::nullopt, std::nullopt, true, false,
                             std::nullopt) ==
               (std::vector<std::int64_t>{10, 12, 13, 22, 24, 25, 26}));

    auto index = engine->create_index(
        2, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}, false);
    const std::vector<std::pair<Key, std::int64_t>> nonunique_entries{
        {Key{IntValue{1}, TextValue{"a"}}, 1},
        {Key{IntValue{1}, TextValue{"a"}}, 2},
        {Key{IntValue{1}, TextValue{"a"}}, 4},
        {Key{IntValue{1}, std::monostate{}}, 3},
        {Key{IntValue{2}, TextValue{"a"}}, 5},
        {Key{IntValue{2}, TextValue{"b"}}, 6},
        {Key{std::monostate{}, TextValue{"z"}}, 7},
        {Key{std::monostate{}, std::monostate{}}, 8}};
    index->insert_many(nonunique_entries);
    const std::vector<std::int64_t> nonunique_order{1, 2, 4, 3, 5, 6, 7, 8};
    CHECK_TRUE(index->range(std::nullopt, std::nullopt, true, false,
                            std::nullopt) == nonunique_order);
    CHECK_TRUE(index->lookup(Key{IntValue{1}, TextValue{"a"}}, std::nullopt) ==
               (std::vector<std::int64_t>{1, 2, 4}));
    CHECK_TRUE(index->prefix_lookup(Key{IntValue{1}}, std::nullopt) ==
               (std::vector<std::int64_t>{1, 2, 4, 3}));
    CHECK_TRUE(index->prefix_range(1, Key{IntValue{1}}, Key{IntValue{2}},
                                   true, true, std::nullopt) ==
               (std::vector<std::int64_t>{1, 2, 4, 3, 5, 6}));
    CHECK_TRUE(index->range(Key{IntValue{1}, std::monostate{}},
                            Key{IntValue{2}, TextValue{"b"}}, true, false,
                            std::nullopt) ==
               (std::vector<std::int64_t>{3, 5}));
    CHECK_TRUE(index->range(std::nullopt, std::nullopt, true, false, 3) ==
               (std::vector<std::int64_t>{1, 2, 4}));
    index->insert_many(nonunique_entries);
    CHECK_TRUE(index->range(std::nullopt, std::nullopt, true, false,
                            std::nullopt) == nonunique_order);
    engine->commit();
    EXPECT_ERROR("NO_ACTIVE_TRANSACTION",
                 index->insert(Key{IntValue{9}, TextValue{"x"}}, 99));
    unique->close();
    index->close();
    engine->close();

    auto again = Engine::open(path);
    CHECK_TRUE(again->list_table_ids() == std::vector<std::int64_t>{1});
    CHECK_TRUE(again->list_index_ids() ==
               (std::vector<std::int64_t>{1, 2}));
    again->begin();
    auto reopened_unique = again->open_index(
        1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}, true);
    auto reopened_index = again->open_index(
        2, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}, false);
    EXPECT_ERROR("SCHEMA_MISMATCH",
                 again->open_index(
                     1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT},
                     false));
    CHECK_TRUE(reopened_unique->lookup(k3, std::nullopt) ==
               std::vector<std::int64_t>{22});
    CHECK_TRUE(reopened_index->lookup(
                   Key{IntValue{1}, TextValue{"a"}}, std::nullopt) ==
               (std::vector<std::int64_t>{1, 2, 4}));
    CHECK_TRUE(reopened_index->range(std::nullopt, std::nullopt, true, false,
                                     std::nullopt) == nonunique_order);

    again->drop_index(2);
    CHECK_TRUE(reopened_index->is_closed());
    CHECK_TRUE(again->list_index_ids() == std::vector<std::int64_t>{1});
    again->rollback();
    CHECK_TRUE(reopened_index->is_closed());
    CHECK_TRUE(again->list_index_ids() ==
               (std::vector<std::int64_t>{1, 2}));
    auto restored = again->open_index(
        2, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT}, false);
    CHECK_TRUE(restored->range(std::nullopt, std::nullopt, true, false,
                               std::nullopt) == nonunique_order);

    again->begin();
    auto temporary = again->create_index(
        3, std::vector<TypeCode>{TypeCode::BOOL}, false);
    temporary->insert(Key{BoolValue{true}}, 1);
    again->rollback();
    CHECK_TRUE(temporary->is_closed());
    CHECK_TRUE(again->list_index_ids() ==
               (std::vector<std::int64_t>{1, 2}));

    again->begin();
    auto table77 = again->create_table(
        77, std::vector<TypeCode>{TypeCode::INT});
    auto index77 = again->create_index(
        77, std::vector<TypeCode>{TypeCode::INT}, true);
    const std::int64_t rid = table77->insert(Row{IntValue{5}});
    index77->insert(Key{IntValue{5}}, rid);
    CHECK_TRUE(again->list_table_ids() ==
               (std::vector<std::int64_t>{1, 77}));
    CHECK_TRUE(again->list_index_ids() ==
               (std::vector<std::int64_t>{1, 2, 77}));
    again->rollback();
    CHECK_TRUE(again->list_table_ids() == std::vector<std::int64_t>{1});
    CHECK_TRUE(again->list_index_ids() ==
               (std::vector<std::int64_t>{1, 2}));
    CHECK_TRUE(table77->is_closed() && index77->is_closed());
    again->close();
}

void test_engine_open_errors_commit_failure_and_corruption() {
    TempDir directory;
    EXPECT_ERROR("INVALID_ARGUMENT", Engine::open(""));
    const fs::path plain_file = directory.path() / "plain-file";
    {
        std::ofstream output(plain_file, std::ios::binary);
        output << "not a directory";
    }
    EXPECT_ERROR("IO_ERROR", Engine::open(path_utf8(plain_file)));

    const fs::path database = directory.path() / "db";
    const std::string database_path = path_utf8(database);
    {
        auto engine = Engine::open(database_path);
        engine->begin();
        auto table = engine->create_table(
            1, std::vector<TypeCode>{TypeCode::INT});
        static_cast<void>(table->insert(Row{IntValue{1}}));
        engine->commit();

        const fs::path wal = database / "hotpath.wal";
        const fs::path wal_backup = database / "hotpath.wal.backup";
        const fs::path blocker = database / "hotpath.wal";
        std::error_code error;
        fs::rename(wal, wal_backup, error);
        CHECK_TRUE(!error);
        fs::create_directory(blocker, error);
        CHECK_TRUE(!error);
        engine->begin();
        static_cast<void>(table->insert(Row{IntValue{2}}));
        EXPECT_ERROR("IO_ERROR", engine->commit());
        CHECK_TRUE(engine->is_closed());
        CHECK_TRUE(!engine->in_transaction());
        CHECK_TRUE(table->is_closed());
        engine->close();
        std::error_code ignored;
        fs::remove(blocker, ignored);
        fs::rename(wal_backup, wal, ignored);
        CHECK_TRUE(!ignored);
    }

    auto reopened = Engine::open(database_path);
    CHECK_TRUE(reopened->recovery_status() == "recovered");
    CHECK_TRUE(reopened->list_table_ids() == std::vector<std::int64_t>{1});
    reopened->begin();
    auto table = reopened->open_table(
        1, std::vector<TypeCode>{TypeCode::INT});
    const auto rows = table->scan(std::nullopt, std::nullopt);
    CHECK_TRUE(rows.size() == 1 &&
               same_row(rows[0].second, Row{IntValue{1}}));
    reopened->rollback();
    reopened->close();

    const fs::path wal = database / "hotpath.wal";
    {
        std::fstream stream(wal, std::ios::in | std::ios::out |
                                      std::ios::binary);
        CHECK_TRUE(stream.good());
        stream.seekg(-1, std::ios::end);
        char byte = 0;
        stream.read(&byte, 1);
        CHECK_TRUE(stream.good());
        byte = static_cast<char>(byte ^ 0x5A);
        stream.seekp(-1, std::ios::end);
        stream.write(&byte, 1);
        CHECK_TRUE(stream.good());
    }
    EXPECT_ERROR("INTERNAL_ERROR", Engine::open(database_path));
    EXPECT_ERROR("INTERNAL_ERROR", Engine::open(database_path));
}

void test_engine_encrypted_wal_and_key_errors() {
    TempDir directory;
    std::array<std::uint8_t, 32> raw_key{};
    std::array<std::uint8_t, 32> raw_other{};
    for (std::size_t i = 0; i < raw_key.size(); ++i) {
        raw_key[i] = static_cast<std::uint8_t>(i);
        raw_other[i] = static_cast<std::uint8_t>(255 - i);
    }
    const SecretKey key = SecretKey::from_bytes(raw_key.data());
    const SecretKey other = SecretKey::from_bytes(raw_other.data());
    const fs::path database = directory.path() / "encrypted";
    const std::string path = path_utf8(database);

    auto engine = Engine::open(path, &key);
    CHECK_TRUE(engine->is_encrypted());
    CHECK_TRUE(engine->recovery_status() == "clean");
    engine->begin();
    auto table = engine->create_table(
        1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    static_cast<void>(table->insert(
        Row{IntValue{1}, TextValue{"native-encrypted-secret-5c2e"}}));
    engine->commit();
    engine->close();
    CHECK_TRUE(engine->is_encrypted());

    EXPECT_ERROR("ENCRYPTION_REQUIRED", Engine::open(path));
    EXPECT_ERROR("WRONG_ENCRYPTION_KEY", Engine::open(path, &other));
    auto reopened = Engine::open(path, &key);
    CHECK_TRUE(reopened->is_encrypted());
    CHECK_TRUE(reopened->recovery_status() == "clean");
    reopened->begin();
    auto reopened_table = reopened->open_table(
        1, std::vector<TypeCode>{TypeCode::INT, TypeCode::TEXT});
    const auto rows = reopened_table->scan(std::nullopt, std::nullopt);
    CHECK_TRUE(rows.size() == 1 &&
               same_row(rows[0].second,
                        Row{IntValue{1},
                            TextValue{"native-encrypted-secret-5c2e"}}));
    reopened->rollback();
    reopened->close();

    const fs::path plain = directory.path() / "plain";
    const std::string plain_path = path_utf8(plain);
    auto plain_engine = Engine::open(plain_path);
    CHECK_TRUE(!plain_engine->is_encrypted());
    plain_engine->close();
    EXPECT_ERROR("ENCRYPTION_STATE_MISMATCH", Engine::open(plain_path, &key));

    const fs::path wal = database / "hotpath.wal";
    std::vector<char> bytes;
    {
        std::ifstream input(wal, std::ios::binary);
        bytes.assign(std::istreambuf_iterator<char>(input),
                     std::istreambuf_iterator<char>());
    }
    CHECK_TRUE(!bytes.empty());
    const std::string marker = "native-encrypted-secret-5c2e";
    CHECK_TRUE(std::search(bytes.begin(), bytes.end(), marker.begin(),
                           marker.end()) == bytes.end());
    bytes.back() = static_cast<char>(bytes.back() ^ 0x5A);
    {
        std::ofstream output(wal, std::ios::binary | std::ios::trunc);
        output.write(bytes.data(), static_cast<std::streamsize>(bytes.size()));
    }
    EXPECT_ERROR("WRONG_ENCRYPTION_KEY", Engine::open(path, &key));
    EXPECT_ERROR("WRONG_ENCRYPTION_KEY", Engine::open(path, &key));
}

}  // namespace

int main() {
#ifdef _DEBUG
    _CrtSetReportMode(_CRT_ASSERT, _CRTDBG_MODE_FILE);
    _CrtSetReportFile(_CRT_ASSERT, _CRTDBG_FILE_STDERR);
    _CrtSetReportMode(_CRT_ERROR, _CRTDBG_MODE_FILE);
    _CrtSetReportFile(_CRT_ERROR, _CRTDBG_FILE_STDERR);
#endif
    const std::vector<std::pair<const char*, void (*)()>> tests{
        {"types and decimal comparison", &test_types_and_decimal_comparison},
        {"native sort keys", &test_sort_keys_native},
        {"B+ tree split/merge regression", &test_bplus_tree_native_regression},
        {"engine table and transactions", &test_engine_table_and_transactions},
        {"engine index uniqueness and persistence",
         &test_engine_indexes_and_unique_persistence},
        {"engine open errors and storage failures",
         &test_engine_open_errors_commit_failure_and_corruption},
        {"engine encrypted WAL and key errors",
         &test_engine_encrypted_wal_and_key_errors},
    };
    int failed = 0;
    for (const auto& [name, function] : tests) {
        try {
            function();
            std::cout << "[PASS] " << name << std::endl;
        } catch (const TestFailure& failure) {
            ++failed;
            std::cout << "[FAIL] " << name << ": " << failure.what()
                      << std::endl;
        } catch (const HotpathError& error) {
            ++failed;
            std::cout << "[FAIL] " << name << ": unexpected HotpathError."
                      << error.code() << ": " << error.message()
                      << std::endl;
        } catch (const std::exception& error) {
            ++failed;
            std::cout << "[FAIL] " << name << ": unexpected exception: "
                      << error.what() << std::endl;
        }
    }
    std::cout << (tests.size() - static_cast<std::size_t>(failed)) << "/"
              << tests.size() << " native test groups passed" << std::endl;
    return failed == 0 ? 0 : 1;
}

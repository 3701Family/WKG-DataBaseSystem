#pragma once

#include <exception>
#include <string>
#include <utility>

namespace db_hotpath {

// Exception type used for every database-operation error crossing the Python
// boundary. Python binding failures remain pybind11 TypeErrors.
class HotpathError final : public std::exception {
public:
    HotpathError(std::string code, std::string message)
        : code_(std::move(code)), message_(std::move(message)) {}

    [[nodiscard]] const char* what() const noexcept override {
        return message_.c_str();
    }

    [[nodiscard]] const std::string& code() const noexcept {
        return code_;
    }

    [[nodiscard]] const std::string& message() const noexcept {
        return message_;
    }

private:
    std::string code_;
    std::string message_;
};

[[noreturn]] inline void fail(const char* code, std::string message) {
    throw HotpathError(code, std::move(message));
}

}  // namespace db_hotpath

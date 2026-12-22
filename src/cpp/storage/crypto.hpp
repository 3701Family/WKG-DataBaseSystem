#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <span>
#include <vector>

namespace db_hotpath {

inline constexpr std::size_t kEncryptionKeyBytes = 32;
inline constexpr std::size_t kAeadNonceBytes = 12;
inline constexpr std::size_t kAeadTagBytes = 16;

// Owns raw key bytes and wipes them on destruction, explicit clear and move.
class SecretKey {
public:
    SecretKey() noexcept = default;
    ~SecretKey();

    SecretKey(const SecretKey&) = delete;
    SecretKey& operator=(const SecretKey&) = delete;
    SecretKey(SecretKey&& other) noexcept;
    SecretKey& operator=(SecretKey&& other) noexcept;

    static SecretKey from_bytes(const std::uint8_t* bytes);
    void copy_from(const SecretKey& other) noexcept;
    void clear() noexcept;

    [[nodiscard]] const std::uint8_t* data() const noexcept {
        return bytes_.data();
    }
    [[nodiscard]] static constexpr std::size_t size() noexcept {
        return kEncryptionKeyBytes;
    }

private:
    std::array<std::uint8_t, kEncryptionKeyBytes> bytes_{};
};

// AES-256-GCM seal/open.  aad is authenticated but not encrypted.  Every seal
// generates a fresh unpredictable 96-bit nonce through the OS RNG.
[[nodiscard]] bool aead_seal(
    const SecretKey& key, std::span<const std::uint8_t> aad,
    std::span<const std::uint8_t> plaintext,
    std::array<std::uint8_t, kAeadNonceBytes>& nonce,
    std::vector<std::uint8_t>& ciphertext,
    std::array<std::uint8_t, kAeadTagBytes>& tag);

// On authentication failure, partial plaintext is wiped before returning.
[[nodiscard]] bool aead_open(
    const SecretKey& key, std::span<const std::uint8_t> aad,
    std::span<const std::uint8_t> nonce,
    std::span<const std::uint8_t> ciphertext,
    std::span<const std::uint8_t> tag,
    std::vector<std::uint8_t>& plaintext);

}  // namespace db_hotpath

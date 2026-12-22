#include "storage/crypto.hpp"

#include <algorithm>
#include <cstring>
#include <limits>
#include <utility>

#ifdef _WIN32
#include <windows.h>
#include <bcrypt.h>
#else
#include <climits>
#include <openssl/evp.h>
#include <openssl/rand.h>
#endif

namespace db_hotpath {
namespace {

void secure_zero(void* data, std::size_t size) noexcept {
    if (data == nullptr || size == 0) {
        return;
    }
#ifdef _WIN32
    SecureZeroMemory(data, size);
#else
    volatile auto* cursor = static_cast<volatile unsigned char*>(data);
    while (size-- > 0) {
        *cursor++ = 0;
    }
#endif
}

#ifdef _WIN32
struct AlgorithmHandle {
    BCRYPT_ALG_HANDLE value = nullptr;
    ~AlgorithmHandle() {
        if (value != nullptr) {
            BCryptCloseAlgorithmProvider(value, 0);
        }
    }
};

struct SymmetricKeyHandle {
    BCRYPT_KEY_HANDLE value = nullptr;
    ~SymmetricKeyHandle() {
        if (value != nullptr) {
            BCryptDestroyKey(value);
        }
    }
};

bool create_gcm_handles(const SecretKey& key, AlgorithmHandle& algorithm,
                        SymmetricKeyHandle& symmetric) {
    if (BCryptOpenAlgorithmProvider(&algorithm.value, BCRYPT_AES_ALGORITHM,
                                    nullptr, 0) < 0) {
        return false;
    }
    if (BCryptSetProperty(
            algorithm.value, BCRYPT_CHAINING_MODE,
            reinterpret_cast<PUCHAR>(
                const_cast<wchar_t*>(BCRYPT_CHAIN_MODE_GCM)),
            sizeof(BCRYPT_CHAIN_MODE_GCM), 0) < 0) {
        return false;
    }
    return BCryptGenerateSymmetricKey(
               algorithm.value, &symmetric.value, nullptr, 0,
               const_cast<PUCHAR>(key.data()),
               static_cast<ULONG>(SecretKey::size()), 0) >= 0;
}
#endif

}  // namespace

SecretKey::~SecretKey() {
    clear();
}

SecretKey::SecretKey(SecretKey&& other) noexcept : bytes_(other.bytes_) {
    other.clear();
}

SecretKey& SecretKey::operator=(SecretKey&& other) noexcept {
    if (this != &other) {
        clear();
        bytes_ = other.bytes_;
        other.clear();
    }
    return *this;
}

SecretKey SecretKey::from_bytes(const std::uint8_t* bytes) {
    SecretKey key;
    std::copy_n(bytes, kEncryptionKeyBytes, key.bytes_.begin());
    return key;
}

void SecretKey::copy_from(const SecretKey& other) noexcept {
    if (this != &other) {
        clear();
        bytes_ = other.bytes_;
    }
}

void SecretKey::clear() noexcept {
    secure_zero(bytes_.data(), bytes_.size());
}

bool aead_seal(const SecretKey& key, std::span<const std::uint8_t> aad,
               std::span<const std::uint8_t> plaintext,
               std::array<std::uint8_t, kAeadNonceBytes>& nonce,
               std::vector<std::uint8_t>& ciphertext,
               std::array<std::uint8_t, kAeadTagBytes>& tag) {
#ifdef _WIN32
    if (plaintext.size() > static_cast<std::size_t>(ULONG_MAX)) {
        return false;
    }
    AlgorithmHandle algorithm;
    SymmetricKeyHandle symmetric;
    if (!create_gcm_handles(key, algorithm, symmetric)) {
        return false;
    }
    if (BCryptGenRandom(nullptr, nonce.data(),
                        static_cast<ULONG>(nonce.size()),
                        BCRYPT_USE_SYSTEM_PREFERRED_RNG) < 0) {
        return false;
    }
    try {
        ciphertext.resize(plaintext.size());
    } catch (...) {
        return false;
    }
    BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO info;
    BCRYPT_INIT_AUTH_MODE_INFO(info);
    info.pbNonce = nonce.data();
    info.cbNonce = static_cast<ULONG>(nonce.size());
    info.pbAuthData = aad.empty()
                          ? nullptr
                          : const_cast<PUCHAR>(aad.data());
    info.cbAuthData = static_cast<ULONG>(aad.size());
    info.pbTag = tag.data();
    info.cbTag = static_cast<ULONG>(tag.size());
    std::uint8_t dummy = 0;
    PUCHAR input = plaintext.empty()
                       ? &dummy
                       : const_cast<PUCHAR>(plaintext.data());
    PUCHAR output =
        ciphertext.empty() ? &dummy : ciphertext.data();
    ULONG written = 0;
    const NTSTATUS status = BCryptEncrypt(
        symmetric.value, input, static_cast<ULONG>(plaintext.size()), &info,
        nullptr, 0, output, static_cast<ULONG>(ciphertext.size()), &written,
        0);
    if (status < 0 || written != ciphertext.size()) {
        secure_zero(ciphertext.data(), ciphertext.size());
        ciphertext.clear();
        secure_zero(tag.data(), tag.size());
        return false;
    }
    return true;
#else
    if (plaintext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX) ||
        ciphertext.size() > static_cast<std::size_t>(INT_MAX)) {
        return false;
    }
    EVP_CIPHER_CTX* context = EVP_CIPHER_CTX_new();
    if (context == nullptr) {
        return false;
    }
    ciphertext.resize(plaintext.size());
    bool ok = RAND_bytes(nonce.data(), static_cast<int>(nonce.size())) == 1 &&
              EVP_EncryptInit_ex(context, EVP_aes_256_gcm(), nullptr, nullptr,
                                 nullptr) == 1 &&
              EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_SET_IVLEN,
                                  static_cast<int>(nonce.size()),
                                  nullptr) == 1 &&
              EVP_EncryptInit_ex(context, nullptr, nullptr, key.data(),
                                 nonce.data()) == 1;
    int length = 0;
    int total = 0;
    if (ok && !aad.empty()) {
        ok = EVP_EncryptUpdate(
                 context, nullptr, &length,
                 aad.data(), static_cast<int>(aad.size())) == 1;
    }
    if (ok && !plaintext.empty()) {
        ok = EVP_EncryptUpdate(
                 context, ciphertext.data(), &length, plaintext.data(),
                 static_cast<int>(plaintext.size())) == 1;
        total += length;
    }
    if (ok) {
        ok = EVP_EncryptFinal_ex(
                 context, ciphertext.empty() ? nullptr : ciphertext.data() + total,
                 &length) == 1;
        total += length;
    }
    if (ok) {
        ok = EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_GET_TAG,
                                 static_cast<int>(tag.size()), tag.data()) == 1;
    }
    EVP_CIPHER_CTX_free(context);
    if (!ok || total != static_cast<int>(plaintext.size())) {
        secure_zero(ciphertext.data(), ciphertext.size());
        ciphertext.clear();
        secure_zero(tag.data(), tag.size());
        return false;
    }
    return true;
#endif
}

bool aead_open(const SecretKey& key, std::span<const std::uint8_t> aad,
               std::span<const std::uint8_t> nonce,
               std::span<const std::uint8_t> ciphertext,
               std::span<const std::uint8_t> tag,
               std::vector<std::uint8_t>& plaintext) {
#ifdef _WIN32
    if (ciphertext.size() > static_cast<std::size_t>(ULONG_MAX)) {
        return false;
    }
    AlgorithmHandle algorithm;
    SymmetricKeyHandle symmetric;
    if (!create_gcm_handles(key, algorithm, symmetric)) {
        return false;
    }
    try {
        plaintext.resize(ciphertext.size());
    } catch (...) {
        return false;
    }
    BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO info;
    BCRYPT_INIT_AUTH_MODE_INFO(info);
    info.pbNonce = const_cast<PUCHAR>(nonce.data());
    info.cbNonce = static_cast<ULONG>(nonce.size());
    info.pbAuthData = aad.empty()
                          ? nullptr
                          : const_cast<PUCHAR>(aad.data());
    info.cbAuthData = static_cast<ULONG>(aad.size());
    info.pbTag = const_cast<PUCHAR>(tag.data());
    info.cbTag = static_cast<ULONG>(tag.size());
    std::uint8_t dummy = 0;
    PUCHAR input = ciphertext.empty()
                       ? &dummy
                       : const_cast<PUCHAR>(ciphertext.data());
    PUCHAR output = plaintext.empty() ? &dummy : plaintext.data();
    ULONG written = 0;
    const NTSTATUS status = BCryptDecrypt(
        symmetric.value, input, static_cast<ULONG>(ciphertext.size()), &info,
        nullptr, 0, output, static_cast<ULONG>(plaintext.size()), &written, 0);
    if (status < 0 || written != ciphertext.size()) {
        secure_zero(plaintext.data(), plaintext.size());
        plaintext.clear();
        return false;
    }
    return true;
#else
    if (ciphertext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX) ||
        plaintext.size() > static_cast<std::size_t>(INT_MAX)) {
        return false;
    }
    EVP_CIPHER_CTX* context = EVP_CIPHER_CTX_new();
    if (context == nullptr) {
        return false;
    }
    plaintext.resize(ciphertext.size());
    bool ok = EVP_DecryptInit_ex(context, EVP_aes_256_gcm(), nullptr, nullptr,
                                 nullptr) == 1 &&
              EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_SET_IVLEN,
                                  static_cast<int>(nonce.size()),
                                  nullptr) == 1 &&
              EVP_DecryptInit_ex(context, nullptr, nullptr, key.data(),
                                 nonce.data()) == 1;
    int length = 0;
    int total = 0;
    if (ok && !aad.empty()) {
        ok = EVP_DecryptUpdate(
                 context, nullptr, &length, aad.data(),
                 static_cast<int>(aad.size())) == 1;
    }
    if (ok && !ciphertext.empty()) {
        ok = EVP_DecryptUpdate(
                 context, plaintext.data(), &length, ciphertext.data(),
                 static_cast<int>(ciphertext.size())) == 1;
        total += length;
    }
    if (ok) {
        ok = EVP_CIPHER_CTX_ctrl(
                 context, EVP_CTRL_GCM_SET_TAG, static_cast<int>(tag.size()),
                 const_cast<std::uint8_t*>(tag.data())) == 1;
    }
    if (ok) {
        ok = EVP_DecryptFinal_ex(
                 context, plaintext.empty() ? nullptr : plaintext.data() + total,
                 &length) == 1;
        total += length;
    }
    EVP_CIPHER_CTX_free(context);
    if (!ok || total != static_cast<int>(ciphertext.size())) {
        secure_zero(plaintext.data(), plaintext.size());
        plaintext.clear();
        return false;
    }
    return true;
#endif
}

}  // namespace db_hotpath

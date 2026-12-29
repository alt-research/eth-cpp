#include "wallet.hpp"
#include <openssl/crypto.h>
#include <openssl/rand.h>
#include <secp256k1.h>
#include <secp256k1_recovery.h>
#include <cerrno>
#include <charconv>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

namespace eth {
namespace {
template <typename T, size_t N> struct Secret {
    T data[N]{};
    Secret() = default;
    Secret(const Secret &) = delete;
    Secret &operator=(const Secret &) = delete;
    ~Secret() { OPENSSL_cleanse(data, sizeof(data)); }
};
using Key = Secret<unsigned char, 32>;

// An explicit format prevents accidentally loading an Engine JWT secret or
// P2P identity. Never create or change the wallet file on the user's behalf.
void load_key(const std::string &path, Key &key) {
    static constexpr std::string_view prefix = "eth-cpp-dev-wallet-v1:";
    constexpr size_t length = prefix.size() + 64;
    const int fd = open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    require(fd >= 0, "cannot open wallet key file");
    struct File {
        int fd;
        ~File() { close(fd); }
    } file{fd};
    struct stat st{};
    require(fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && st.st_nlink == 1 && st.st_uid == geteuid() &&
                ((st.st_mode & 07777) == 0600 || (st.st_mode & 07777) == 0400),
            "wallet key must be a private, singly linked file owned by this user (0400 or 0600)");
    require(st.st_size == length || st.st_size == length + 1, "invalid wallet key file");
    Secret<char, length + 2> text;
    size_t used = 0;
    while (used < sizeof(text.data)) {
        auto n = read(fd, text.data + used, sizeof(text.data) - used);
        if (n < 0 && errno == EINTR)
            continue;
        require(n >= 0, "cannot read wallet key file");
        if (!n)
            break;
        used += size_t(n);
    }
    require(used == size_t(st.st_size) && (used == length || text.data[length] == '\n') &&
                std::string_view(text.data, prefix.size()) == prefix,
            "invalid wallet key file");
    auto p = text.data + prefix.size();
    for (auto &byte : key.data) {
        auto [end, ec] = std::from_chars(p, p + 2, byte, 16);
        require(ec == std::errc{} && end == p + 2, "invalid wallet key encoding");
        p += 2;
    }
}

void check_quantity(const Json &value) {
    const auto &s = str(value);
    require(s.starts_with("0x") && s.size() >= 3 && s.size() <= 66 && (s.size() == 3 || s[2] != '0') &&
                s.find_first_not_of("0123456789abcdefABCDEF", 2) == std::string::npos,
            "expected a canonical hex quantity");
}

// The ordinary fill path checks fork, fee and transaction type consistency.
// Also reject malformed nested entries before an omitted field can change
// the intent of the signature.
void validate_input(const Json &input, bool send) {
    for (auto name : {"gas", "value", "chainId", "nonce", "type", "gasPrice", "maxFeePerGas",
                      "maxPriorityFeePerGas", "maxFeePerBlobGas"})
        if (input.contains(name))
            check_quantity(input.at(name));
    for (auto name : {"data", "input", "to"})
        if (input.contains(name) && !input.at(name).is_null())
            require(str(input.at(name)).starts_with("0x"), "expected hex data");
    if (input.contains("accessList")) {
        const auto &access = input.at("accessList");
        require(access.is_array(), "invalid access list");
        for (const auto &row : access) {
            require(row.is_object() && row.size() == 2 && str(row.at("address")).starts_with("0x") &&
                        row.at("storageKeys").is_array(),
                    "invalid access list entry");
            for (const auto &slot : row.at("storageKeys"))
                require(str(slot).starts_with("0x"), "invalid access list slot");
        }
    }
    if (input.contains("authorizationList")) {
        const auto &auths = input.at("authorizationList");
        require(auths.is_array(), "invalid authorization list");
        for (const auto &auth : auths) {
            require(auth.is_object() && auth.size() == 6 && str(auth.at("address")).starts_with("0x"),
                    "expected signed EIP-7702 authorization");
            for (auto name : {"chainId", "nonce", "yParity", "r", "s"})
                check_quantity(auth.at(name));
        }
    }
    if (input.contains("blobs") || input.contains("blobVersionedHashes") ||
        (input.contains("type") && u64(input.at("type")) == 3)) {
        require(!send, "blob submission requires eth_sendRawTransaction with a verified sidecar");
        require(input.contains("maxFeePerBlobGas"), "expected blob fee");
        if (input.contains("blobVersionedHashes")) {
            require(input.at("blobVersionedHashes").is_array(), "expected versioned hashes");
            for (const auto &hash : input.at("blobVersionedHashes"))
                require(str(hash).starts_with("0x"), "invalid blob versioned hash");
        }
    }
    if (!send)
        require(input.contains("gas") && input.contains("nonce") &&
                    (input.contains("gasPrice") ||
                     (input.contains("maxFeePerGas") && input.contains("maxPriorityFeePerGas"))),
                "eth_signTransaction requires gas, nonce and explicit fees");
}

Hash signing_hash(Transaction &tx) {
    require(tx.v == 0 && tx.r == 0 && tx.s == 0, "expected unsigned transaction");
    if (tx.type == Transaction::Type::legacy) {
        require(tx.chain_id <= (UINT64_MAX - 36) / 2, "legacy chain ID overflow");
        // EIP-155 puts the chain ID and two zero fields in place of v,r,s.
        tx.v = tx.chain_id;
        return digest(rlp_encode(tx));
    }
    require(tx.type >= Transaction::Type::access_list && tx.type <= Transaction::Type::set_code,
            "unsupported signing envelope");
    // EIP-2718 signs type || RLP(fields). Strip the three unsigned zero
    // fields and encode a new list header, which may have a different width.
    auto encoded = rlp_encode(tx);
    auto body = single_list(View(encoded).substr(1));
    require(body.size() >= 3 && body.substr(body.size() - 3) == bytes(3, 0x80),
            "unexpected unsigned envelope");
    body.remove_suffix(3);
    return digest(bytes{encoded.front()} + list(bytes(body)));
}
} // namespace

struct Wallet::Signer {
    struct Destroy {
        void operator()(secp256k1_context *ctx) const { secp256k1_context_destroy(ctx); }
    };
    std::unique_ptr<secp256k1_context, Destroy> ctx{secp256k1_context_create(SECP256K1_CONTEXT_NONE)};
    Key key;
    Address account;

    explicit Signer(const std::string &path) {
        Key seed;
        require(ctx && RAND_priv_bytes(seed.data, sizeof(seed.data)) == 1 &&
                    secp256k1_context_randomize(ctx.get(), seed.data),
                "cannot initialize wallet signer");
        load_key(path, key);
        secp256k1_pubkey pub;
        unsigned char encoded[65];
        size_t size = sizeof(encoded);
        require(secp256k1_ec_pubkey_create(ctx.get(), &pub, key.data) &&
                    secp256k1_ec_pubkey_serialize(ctx.get(), encoded, &size, &pub,
                                                  SECP256K1_EC_UNCOMPRESSED) &&
                    size == sizeof(encoded),
                "invalid wallet signing key");
        auto hash = digest({encoded + 1, 64});
        account = fixed<Address>({hash.bytes + 12, 20});
    }

    void check_sender(const Json &sender) const {
        require(str(sender).starts_with("0x"), "expected a sender address");
        if (field<Address>(sender) != account)
            throw RpcError(-32000, "unknown signing account");
    }

    bytes sign(const Hash &hash) const {
        secp256k1_ecdsa_recoverable_signature signature;
        bytes encoded(65, 0);
        int parity = -1;
        if (!secp256k1_ecdsa_sign_recoverable(ctx.get(), &signature, hash.bytes, key.data, nullptr,
                                              nullptr) ||
            !secp256k1_ecdsa_recoverable_signature_serialize_compact(ctx.get(), encoded.data(), &parity,
                                                                     &signature) ||
            (parity != 0 && parity != 1))
            throw RpcError(-32000, "signing failed");
        encoded[64] = uint8_t(parity);
        return encoded;
    }
};

Wallet::Wallet(const std::string &path) : signer(std::make_unique<Signer>(path)) {}
Wallet::~Wallet() = default;
bool Wallet::handles(std::string_view method) {
    return method == "eth_accounts" || method == "eth_sign" || method == "eth_signTransaction" ||
           method == "eth_sendTransaction";
}
Json Wallet::request(Node &node, std::string_view method, const Json &params) const {
    require(params.is_array(), "expected positional parameters");
    if (method == "eth_accounts") {
        require(params.empty(), "no parameters expected");
        return Json::array({hex_data(signer->account)});
    }
    if (method == "eth_sign") {
        require(params.size() == 2 && str(params[1]).starts_with("0x"), "expected account and data");
        signer->check_sender(params[0]);
        const auto message = data_of(params[1]);
        const auto prefix = "\x19"
                            "Ethereum Signed Message:\n" +
                            std::to_string(message.size());
        auto signature = signer->sign(digest(bytes(prefix.begin(), prefix.end()) + message));
        signature[64] += 27;
        return hex_data(signature);
    }
    bool send = method == "eth_sendTransaction";
    if (!send && method != "eth_signTransaction")
        throw RpcError(-32601, "Method not found");
    require(params.size() == 1 && params[0].is_object(), "expected one transaction");
    signer->check_sender(params[0].at("from"));
    validate_input(params[0], send);
    TransactionSidecar sidecar;
    auto tx = node.prepare_transaction(params, sidecar);
    require(tx.sender == signer->account && tx.nonce != UINT64_MAX && tx.gas_limit > 0,
            "invalid signing transaction");
    for (const auto &auth : tx.authorization_list)
        require((auth.chain_id == 0 || auth.chain_id == tx.chain_id) && auth.nonce != UINT64_MAX &&
                    recover_authority(auth).has_value(),
                "invalid EIP-7702 authorization");
    auto signature = signer->sign(signing_hash(tx));
    tx.v = signature[64];
    if (tx.type == Transaction::Type::legacy)
        tx.v += 35 + 2 * tx.chain_id;
    tx.r = intx::be::unsafe::load<uint256>(signature.data());
    tx.s = intx::be::unsafe::load<uint256>(signature.data() + 32);
    auto raw = rlp_encode(tx);
    const auto checked = signed_transaction(raw);
    require(checked.sender == signer->account && checked.chain_id_protected() &&
                checked.chain_id == tx.chain_id && checked.type == tx.type,
            "signed transaction failed recovery");
    if (send)
        return node.request("eth_sendRawTransaction", Json::array({hex_data(raw)}));
    return sidecar.result(raw, checked);
}
} // namespace eth

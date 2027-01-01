#include "node.hpp"
#include "pool_rpc.hpp"
#include "rpc_fields.hpp"
#include "trace.hpp"
#include <test/state/errors.hpp>
#include <filesystem>
#include <fcntl.h>
#include <iostream>
#include <unistd.h>

namespace eth {
namespace {
template <typename T> T next_field(View &row) {
    T value;
    if (!rlp::decode(row, value))
        throw Missing("corrupt block access list field");
    return value;
}

std::string storage_word(View &row) {
    return hex_data(intx::be::store<Bytes32>(next_field<uint256>(row)));
}

enum class Change { Storage, Balance, Nonce, Code };
Json changes(View &row, Change kind) {
    auto entries = sublist(row);
    auto out = Json::array();
    while (!entries.empty()) {
        auto entry = sublist(entries);
        Json change{{"index", qty(next_field<uint32_t>(entry))}};
        switch (kind) {
        case Change::Storage:
            change["value"] = storage_word(entry);
            break;
        case Change::Balance:
            change["value"] = qty(next_field<uint256>(entry));
            break;
        case Change::Nonce:
            change["value"] = qty(next_field<uint64_t>(entry));
            break;
        case Change::Code:
            change["code"] = hex_data(next_field<bytes>(entry));
            break;
        }
        if (!entry.empty())
            throw Missing("corrupt block access list change");
        out.push_back(std::move(change));
    }
    return out;
}

// EIP-7928 uses minimal RLP integers for storage keys and values. The
// execution API returns both as 32-byte DATA, unlike balances and nonces.
Json decoded_access_list(View data) {
    auto accounts = single_list(data);
    auto out = Json::array();
    while (!accounts.empty()) {
        auto account = sublist(accounts);
        Json row{{"address", hex_data(next_field<Address>(account))}};
        auto slots = sublist(account);
        auto &writes = row["storageChanges"] = Json::array();
        while (!slots.empty()) {
            auto slot = sublist(slots);
            auto key = storage_word(slot);
            writes.push_back({{"key", key}, {"changes", changes(slot, Change::Storage)}});
            if (!slot.empty())
                throw Missing("corrupt block access list slot");
        }
        auto keys = sublist(account);
        auto &reads = row["storageReads"] = Json::array();
        while (!keys.empty())
            reads.push_back(storage_word(keys));
        row["balanceChanges"] = changes(account, Change::Balance);
        row["nonceChanges"] = changes(account, Change::Nonce);
        row["codeChanges"] = changes(account, Change::Code);
        if (!account.empty())
            throw Missing("corrupt block access list account");
        out.push_back(std::move(row));
    }
    return out;
}

// EIP-55 applies to the human-readable pool description only.
std::string checksum(const Address &address) {
    auto text = hex_data(address);
    const auto hash = digest({reinterpret_cast<const uint8_t *>(text.data() + 2), 40});
    for (size_t i = 0; i < 40; ++i) {
        auto &letter = text[i + 2];
        if (letter >= 'a' && (hash.bytes[i / 2] & (i % 2 ? 0x08 : 0x80)))
            letter -= 'a' - 'A';
    }
    return text;
}

} // namespace

// Public calls and eth_fillTransaction use GenericTransaction. Calls nested
// in eth_simulateV1 use GenericCallTransaction, with their own extensions.
void validate_transaction_fields(const Json &input, TransactionSchema schema) {
    const bool simulation = schema == TransactionSchema::Simulation;
    auto address = [](const Json &v) {
        // Addresses may use mixed-case checksums.
        const auto &hex = str(v);
        require(hex.size() == 42 && hex.starts_with("0x"), "expected 20-byte address");
        require(hex.find_first_not_of("0123456789abcdefABCDEF", 2) == std::string::npos,
                "bad hex data");
    };
    auto byte = [](const Json &v) { require(rpc_hex(v).size() <= 4, "expected hex byte"); };
    auto data = [](const Json &v) {
        require(v == "0x" || rpc_hex(v).size() % 2 == 0, "expected hex bytes");
    };
    for (const auto &[name, value] : input.items()) {
        if (name == "nonceKeys") {
            // An ordinary Bogota call can carry an empty array. Nonempty
            // keys in a simulation are checked by the frame parser.
            if (simulation)
                require(value.is_array(), "expected nonce keys");
            else
                require(value.is_array() && value.empty(), "expected empty nonce keys");
        } else if (name == "type") {
            byte(value);
        } else if (name == "nonce" || (simulation && (name == "gas" || name == "chainId"))) {
            rpc_index(value);
        } else if (name == "from" || name == "to") {
            if (name != "to" || !value.is_null())
                address(value);
        } else if (name == "input" || name == "data") {
            data(value);
        } else if (name == "accessList") {
            require(value.is_array(), "expected access list");
            for (const auto &row : value) {
                require(row.is_object() && row.size() == 2 && row.at("storageKeys").is_array(),
                        "invalid access list entry");
                address(row.at("address"));
                for (const auto &slot : row.at("storageKeys"))
                    require(rpc_hex(slot).size() == 66, "expected 32-byte storage key");
            }
        } else if (name == "authorizationList" && !simulation) {
            require(value.is_array(), "expected authorizations");
            for (const auto &auth : value) {
                address(auth.at("address"));
                for (auto field : {"chainId", "nonce", "r", "s"})
                    rpc_quantity(auth.at(field));
                for (auto field : {"yParity", "v"})
                    if (auth.contains(field))
                        byte(auth.at(field));
            }
        } else if (name == "blobVersionedHashes" ||
                   (!simulation && (name == "blobs" || name == "commitments" || name == "proofs"))) {
            require(value.is_array(), "expected blob fields");
            for (const auto &v : value) {
                if (name == "blobVersionedHashes")
                    require(rpc_hex(v).size() == 66, "expected 32-byte versioned hash");
                else
                    data(v);
            }
        } else if (simulation) {
            // The simulation parser handles frame fields and Besu's
            // unsigned authority extension alongside signed authorizations.
            if (name == "value" || name == "gasPrice" || name == "maxFeePerGas" ||
                name == "maxPriorityFeePerGas" || name == "maxFeePerBlobGas")
                require(rpc_quantity(value).size() <= 66, "quantity exceeds uint256");
        } else {
            rpc_quantity(value);
        }
    }
}

namespace {
uint256 fee_cap(uint256 base, uint256 tip = {}) {
    require(base <= (~uint256{} - tip) / 2, "fee cap overflow");
    return base * 2 + tip;
}
} // namespace

Json Node::block_access_list(const Json &params, bool raw) {
    Hash id{};
    try {
        require(params.is_array() && params.size() == 1, "expected one block");
        if (params.front() != "pending")
            id = resolve_tag(params.front());
    } catch (const Invalid &) {
        // Besu uses INVALID_BLOCK_PARAMS for both missing and malformed selectors.
        // A valid but noncanonical hash raises a separate EIP-1898 RpcError.
        throw RpcError(-32602, "Invalid block param (block not found)");
    }
    if (!db.has(id)) {
        if (raw)
            throw RpcError(-32001, "Resource not found");
        return nullptr;
    }
    auto header = db.header(id);
    if (header.rev < Revision::AMSTERDAM)
        throw RpcError(-32001, "Resource not found");
    auto encoded = db.access_list(id);
    if (!encoded || digest(*encoded) != header.bal) {
        // A snapshot can retain the header but omit the parent state or body.
        // Never try replay across that boundary, even if trie nodes happen to survive.
        if (header.number <= db.state_floor || !db.body_available(id) || !db.has(header.parent_hash)) {
            if (encoded)
                throw Missing("incorrect stored block access list hash");
            throw RpcError(4444, "Pruned history unavailable");
        }
        // Recover a missing or stale index entry by validating just this block
        // against its own parent. All execution writes stay in the local store.
        try {
            auto block = db.block(id);
            auto parent = db.header(header.parent_hash);
            require(block.h.hash == id && parent.hash == header.parent_hash,
                    "incorrect stored block hash");
            auto history = db.history(parent);
            auto store = db.state();
            encoded = execute(store, history, parent, block, db.chain, jobs).bal;
            require(digest(*encoded) == header.bal, "incorrect rebuilt block access list hash");
        } catch (const Invalid &e) {
            // Report invalid stored data as an internal error.
            throw Missing(e.what());
        }
    }
    if (raw)
        return hex_data(*encoded);
    return decoded_access_list(*encoded);
}

std::string inspect_transaction(const Json &tx) {
    auto target = tx.at("to").is_null() ? "contract creation" : checksum(field<Address>(tx.at("to")));
    auto decimal = [&](const char *name) { return intx::to_string(quantity(tx.at(name))); };
    return target + ": " + decimal("value") + " wei + " + decimal("gas") + " gas × " +
           decimal("gasPrice") + " wei";
}

namespace {
struct PoolFilter {
    enum class Op { Any, Equal, Less, Greater };
    struct Number {
        Op op = Op::Any;
        uint256 bound{};
        bool accepts(uint256 n) const {
            return op == Op::Any || (op == Op::Equal && n == bound) || (op == Op::Less && n < bound) ||
                   (op == Op::Greater && n > bound);
        }
    };
    Number gas, price, nonce, value;
    std::optional<Address> from, to;
    bool creation = false;

    void parse(const Json &filters) {
        require(filters.is_object(), "expected pending transaction filters");
        for (auto &[field_name, clause] : filters.items()) {
            auto *number = field_name == "gas"        ? &gas
                           : field_name == "gasPrice" ? &price
                           : field_name == "value"    ? &value
                           : field_name == "nonce"    ? &nonce
                                                      : nullptr;
            // Besu ignores unrecognized properties and empty filter maps.
            if ((!number && field_name != "from" && field_name != "to") || clause.is_null())
                continue;
            require(clause.is_object() && clause.size() <= 1, "expected one operator per filter");
            if (clause.empty())
                continue;
            auto op = clause.begin().key();
            for (auto &c : op)
                if ('A' <= c && c <= 'Z')
                    c += 'a' - 'A';
            const auto &target = *clause.begin();
            if (number) {
                require(op == "eq" || op == "lt" || op == "gt", "invalid numeric pool operator");
                number->op = op == "eq" ? Op::Equal : op == "lt" ? Op::Less : Op::Greater;
                number->bound = number == &nonce ? uint256{u64(target)} : quantity(target);
            } else if (field_name == "to" && op == "action") {
                require(target.is_string(), "expected creation action");
                creation = true;
            } else {
                require(op == "eq", "invalid address pool operator");
                (field_name == "from" ? from : to) = field<Address>(target);
            }
        }
    }
};
} // namespace

Json besu_pending_transactions(const std::deque<PoolTx> &pool, const Json &params) {
    require(params.size() <= 2, "expected optional limit and filters");
    size_t limit = pool.size();
    if (!params.empty() && !params[0].is_null()) {
        require(params[0].is_number_unsigned() && u64(params[0]) <= INT32_MAX, "invalid pool limit");
        limit = u64(params[0]);
    }
    PoolFilter filter;
    if (params.size() == 2 && !params[1].is_null())
        filter.parse(params[1]);

    auto rows = Json::array();
    size_t remaining = 16 * 1024 * 1024 - 2; // Count brackets, separators and encoded sidecars.
    for (auto &entry : pool) {
        if (rows.size() == limit)
            break;
        if ((filter.from && entry.sender != filter.from) || !filter.nonce.accepts(entry.nonce) ||
            !filter.price.accepts(entry.fee_cap))
            continue;

        Json row;
        if (entry.raw.front() == 6) {
            // A frame does not have a single creation target or signer.
            if (filter.to || filter.creation || !filter.value.accepts(0))
                continue;
            row = tx_json(entry.raw);
            if (!filter.gas.accepts(quantity(row.at("gas"))))
                continue;
        } else {
            auto tx = decode_transaction(entry.raw);
            if (!tx || !entry.sender)
                throw Missing("invalid pooled transaction");
            if ((filter.to && tx->to != filter.to) || (filter.creation && tx->to) ||
                !filter.gas.accepts(uint64_t(tx->gas_limit)) || !filter.value.accepts(tx->value))
                continue;
            tx->sender = *entry.sender;
            row = transaction_json(entry.raw, *tx);
            row["blockTimestamp"] = nullptr;
            row["publicKey"] = hex_data(pending_public_key(*tx, entry.raw));
        }
        row["raw"] = hex_data(entry.network());
        const auto size = row.dump().size() + !rows.empty();
        if (size > remaining)
            throw RpcError(-32005, "pending result too large, reduce limit or narrow filters");
        remaining -= size;
        rows.push_back(std::move(row));
    }
    return rows;
}

Transaction Node::prepare_transaction(const Json &params, TransactionSidecar &sidecar) {
    require(params.size() == 1 && params[0].is_object(), "expected one transaction");
    const auto &input = params[0];
    auto call = Json::object();
    for (const auto &[name, value] : input.items()) {
        if (name == "blobs" || name == "commitments" || name == "proofs")
            continue;
        require(name == "type" || name == "chainId" || name == "from" || name == "to" ||
                    name == "gas" || name == "value" || name == "nonce" || name == "data" ||
                    name == "input" || name == "gasPrice" || name == "maxFeePerGas" ||
                    name == "maxPriorityFeePerGas" || name == "accessList" ||
                    name == "maxFeePerBlobGas" || name == "blobVersionedHashes" ||
                    name == "authorizationList",
                "unsupported transaction field");
        call[name] = value;
    }
    const bool blobs = input.contains("blobs");
    require(blobs || (!input.contains("commitments") && !input.contains("proofs")),
            "sidecar fields require blobs");
    const bool blob_tx = blobs || call.contains("blobVersionedHashes");
    auto header = db.header(db.tag("latest"));
    const bool legacy_price = call.contains("gasPrice") || header.rev < Revision::LONDON;
    auto kind = call.contains("authorizationList") ? 4u
                : blob_tx                          ? 3u
                : !legacy_price                    ? 2u
                : call.contains("accessList")      ? 1u
                                                   : 0u;
    if (call.contains("type")) {
        auto requested = u64(call.at("type"));
        require(requested <= 4, "unsupported transaction type");
        kind = unsigned(requested);
    }
    require(!call.contains("chainId") || u64(call.at("chainId")) == db.chain.id, "incorrect chain ID");
    require((kind != 0 || !call.contains("accessList")) &&
                (kind < 1 || header.rev >= Revision::BERLIN) &&
                (kind < 2 || header.rev >= Revision::LONDON) && (kind == 3) == blob_tx &&
                (kind == 3 || !call.contains("maxFeePerBlobGas")) &&
                (kind == 4) == call.contains("authorizationList"),
            "transaction fields do not match type or fork");
    if (blob_tx) {
        // Even with explicit gas, apply the block and per-transaction limits
        // before decoding blobs or doing any KZG work.
        const auto &items = input.at(blobs ? "blobs" : "blobVersionedHashes");
        require(items.is_array(), "expected blob array");
        if (header.rev < Revision::CANCUN || items.empty())
            throw RpcError(-32000, "invalid blob fields");
        if (items.size() > db.chain.at(header.timestamp).blob.max ||
            (header.rev >= Revision::OSAKA && items.size() > MAX_TX_BLOB_COUNT))
            throw RpcError(-32000, make_error_code(BLOB_GAS_LIMIT_EXCEEDED).message());
        require(call.contains("to") && !call.at("to").is_null(), "transaction requires destination");
        require(!call.contains("gasPrice"), "unexpected gasPrice");
        if (blobs)
            call["blobVersionedHashes"] = sidecar.prepare(input, header.rev);
    }
    if (kind < 2) {
        require(!call.contains("maxFeePerGas") && !call.contains("maxPriorityFeePerGas"),
                "unexpected dynamic fees");
        if (!call.contains("gasPrice"))
            call["gasPrice"] = fees("eth_gasPrice", Json::array());
    } else {
        require(!call.contains("gasPrice"), "unexpected gasPrice");
        if (!call.contains("maxPriorityFeePerGas"))
            call["maxPriorityFeePerGas"] = fees("eth_maxPriorityFeePerGas", Json::array());
        if (!call.contains("maxFeePerGas"))
            call["maxFeePerGas"] = qty(fee_cap(quantity(fees("eth_baseFee", Json::array())),
                                               quantity(call["maxPriorityFeePerGas"])));
        if (kind == 3 && !call.contains("maxFeePerBlobGas"))
            call["maxFeePerBlobGas"] = qty(fee_cap(quantity(fees("eth_blobBaseFee", Json::array()))));
    }
    auto store = db.state();
    World state(store, header.state_root);
    auto tx = parse_call(call, header, state, false);
    tx.type = Transaction::Type(kind);
    require(tx.to || !tx.data.empty(), "contract creation requires input");
    require(kind < 3 || tx.to.has_value(), "transaction requires destination");
    if (kind == 3) {
        for (const auto &hash : tx.blob_hashes)
            require(hash.bytes[0] == 1, "unsupported blob hash version");
        require(tx.max_blob_gas_price != 0, "zero blob fee cap");
    }
    require(kind != 4 || !tx.authorization_list.empty(), "empty authorization list");
    tx.nonce =
        call.contains("nonce")
            ? u64(call.at("nonce"))
            : u64(request("eth_getTransactionCount", Json::array({hex_data(tx.sender), "pending"})));
    auto gas = call.contains("gas") ? u64(call.at("gas")) : u64(simulate(Json::array({call}), true));
    require(gas <= INT64_MAX, "gas overflow");
    tx.gas_limit = int64_t(gas);
    return tx;
}

Json Node::fill_transaction(const Json &params) {
    require(params.size() == 1 && params[0].is_object(), "expected one transaction");
    validate_transaction_fields(params[0]);
    TransactionSidecar sidecar;
    auto tx = prepare_transaction(params, sidecar);
    // The signed decoder correctly rejects a legacy envelope with zero v, r and s.
    return sidecar.result(rlp_encode(tx), tx);
}

std::string Node::encode_witness(const Store &store, const History &history,
                                 const std::unordered_set<Hash> &programs) {
    // ExtWitness headers are embedded lists in ascending height order. Code
    // and trie nodes are byte strings sorted by the bytes, not by their hashes.
    bytes headers;
    for (size_t i = 0; i < history.hashes.size(); ++i)
        headers += db.header(history.hashes.at(history.oldest + int64_t(i))).encode();
    std::vector<View> codes, nodes;
    for (const auto &[hash, data] : store.known)
        (programs.contains(hash) ? codes : nodes).emplace_back(data);
    std::sort(codes.begin(), codes.end());
    std::sort(nodes.begin(), nodes.end());
    return hex_data(list(list(headers) + rlp::encode(codes) + rlp::encode(nodes) + bytes{0xc0}));
}

namespace {
// Diagnostic data is separate from chain state. The ring never grows past
// ten blocks, and the sequence and row are committed in the same transaction.
constexpr size_t bad_limit = 10;
struct BadIndex {
    uint64_t last = 0;
    std::vector<std::pair<uint64_t, Hash>> rows;
    explicit BadIndex(const std::optional<bytes> &index) {
        if (!index)
            return;
        auto view = single_list(*index);
        if (!rlp::decode_multi(view, last, rows) || !view.empty() || rows.size() > bad_limit ||
            rows.size() > last)
            throw Missing("corrupt bad block index");
    }
};
std::string bad_key(uint64_t seq) {
    return "bad-block-" + std::to_string(seq % bad_limit);
}
std::string bad_name(uint64_t seq, const std::pair<uint64_t, Hash> &row) {
    auto n = std::to_string(seq);
    return std::string(10 - std::min<size_t>(10, n.size()), '0') + n + "-" + std::to_string(row.first) +
           "-" + hex_data(row.second) + ".txt";
}
struct File {
    int fd;
    ~File() {
        if (fd >= 0)
            close(fd);
    }
};
} // namespace

void Database::record_bad(const Block &b, const char *reason) noexcept try {
    auto index = BadIndex(get("bad-index"));
    for (const auto &[_, hash] : index.rows)
        if (hash == b.h.hash)
            return;
    if (index.last == UINT64_MAX)
        throw Missing("bad block sequence overflow");
    auto raw = b.encode();
    std::string old;
    if (index.rows.size() == bad_limit) {
        old = bad_name(index.last - bad_limit + 1, index.rows.front());
        index.rows.erase(index.rows.begin());
    }
    ++index.last;
    index.rows.emplace_back(b.h.number, b.h.hash);
    import_group([&] {
        put(bad_key(index.last), raw);
        put("bad-index", rlp::encode_tuple(index.last, index.rows));
    });
    // Keep a user-readable reason alongside the DB. Neither stale text files
    // nor an in-memory fixture can inject data into debug_getBadBlocks.
    auto path = sqlite3_db_filename(db, "main");
    if (!path || !*path)
        return;
    auto dir = std::filesystem::path(path).parent_path() / "bad";
    std::filesystem::create_directory(dir);
    File folder{open(dir.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)};
    if (folder.fd < 0)
        throw Missing("cannot open bad block folder");
    if (!old.empty())
        unlinkat(folder.fd, old.c_str(), 0);
    auto name = bad_name(index.last, index.rows.back());
    auto text = "block " + std::to_string(b.h.number) + " " + hex_data(b.h.hash) + "\nafter " +
                hex_data(b.h.parent_hash) + "\n" + reason + "\neth-c++\n";
    File report{openat(folder.fd, name.c_str(), O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600)};
    if (report.fd < 0 || ::write(report.fd, text.data(), text.size()) != ssize_t(text.size()))
        throw Missing("cannot write bad block report");
} catch (const std::exception &e) {
    // Never change a payload's validation status because diagnostics failed.
    std::cerr << "Bad block report unavailable: " << e.what() << '\n';
}

std::optional<Block> Database::bad_block(const Hash &id) {
    // A hash miss must not expand every rejected block into RPC JSON.
    const auto index = BadIndex(get("bad-index"));
    auto seq = index.last;
    for (auto it = index.rows.rbegin(); it != index.rows.rend(); ++it, --seq) {
        if (it->second != id)
            continue;
        auto b = Block::decode(object(bad_key(seq)), chain);
        if (b.h.hash != id || uint64_t(b.h.number) != it->first)
            throw Missing("incorrect bad block index");
        return b;
    }
    return std::nullopt;
}

Json Database::bad_blocks() {
    const auto index = BadIndex(get("bad-index"));
    auto out = Json::array();
    auto seq = index.last;
    for (auto it = index.rows.rbegin(); it != index.rows.rend(); ++it) {
        auto raw = object(bad_key(seq--));
        try {
            auto b = Block::decode(raw, chain);
            if (b.h.hash != it->second || uint64_t(b.h.number) != it->first)
                throw Missing("incorrect bad block index");
            auto row = block_json(b, raw.size(), false);
            out.push_back(
                {{"block", std::move(row)}, {"hash", hex_data(b.h.hash)}, {"rlp", hex_data(raw)}});
        } catch (const Invalid &) {
            // An invalid envelope may be unrepresentable as an RPC block.
        }
    }
    return out;
}
} // namespace eth

#include "block.hpp"
#include "block_size.hpp"
#include "difficulty.hpp"
#include "payload_reader.hpp"
#include "stateless.hpp"
#include <bit>
#include <charconv>
#include <limits>
namespace eth {
using R = Revision;
Hash transaction_id(View raw) {
    if (!raw.empty() && raw.front() == 6)
        return frame_info(raw).hash;
    return digest(raw);
}
void Chain::test_schedule(const Json &cfg) {
    // Early Amsterdam fixtures predate EIP-7843. This flag is read
    // exclusively on the historical test path, never from live chains.
    test_pre_slot_headers = cfg.value("testPreSlotHeaders", false);
    // Historic fixture chains can use fork-specific EIP-7840 schedules.
    if (cfg.contains("blobSchedule")) {
        const auto &blobs = cfg.at("blobSchedule");
        for (std::string fork : {"cancun", "prague", "osaka", "bpo1", "bpo2", "amsterdam"}) {
            auto key = fork + "Time";
            if (!cfg.contains(key) || !blobs.contains(fork))
                continue;
            auto &entry = blobs.at(fork);
            auto target = u64(entry.at("target")), max = u64(entry.at("max")),
                 fraction = u64(entry.at("baseFeeUpdateFraction"));
            require(target <= max && max && max <= UINT16_MAX && fraction && fraction <= UINT32_MAX,
                    "invalid fixture blob schedule");
            test_blob_schedule[u64(cfg.at(key))] = {uint16_t(target), uint16_t(max),
                                                    uint32_t(fraction)};
        }
    }
    if (cfg.contains("terminalTotalDifficulty") && quantity(cfg.at("terminalTotalDifficulty")) == 0)
        return;
    const auto activation = [&](const char *key) {
        return cfg.contains(key) ? u64(cfg.at(key)) : UINT64_MAX;
    };
    muir = activation("muirGlacierBlock");
    arrow = activation("arrowGlacierBlock");
    gray = activation("grayGlacierBlock");
    if (cfg.value("daoForkSupport", false) && cfg.contains("daoForkBlock"))
        dao_block = activation("daoForkBlock");
    schedule.emplace_back(0, R::FRONTIER);
    for (auto [key, rev] :
         std::initializer_list<std::pair<const char *, R>>{{"homesteadBlock", R::HOMESTEAD},
                                                           {"eip150Block", R::TANGERINE_WHISTLE},
                                                           {"eip158Block", R::SPURIOUS_DRAGON},
                                                           {"byzantiumBlock", R::BYZANTIUM},
                                                           {"constantinopleBlock", R::PETERSBURG},
                                                           {"petersburgBlock", R::PETERSBURG},
                                                           {"istanbulBlock", R::ISTANBUL},
                                                           {"berlinBlock", R::BERLIN},
                                                           {"londonBlock", R::LONDON},
                                                           {"mergeNetsplitBlock", R::PARIS}}) {
        if (!cfg.contains(key))
            continue;
        auto at = u64(cfg.at(key));
        require(at >= schedule.back().first, "out-of-order test schedule");
        schedule.emplace_back(at, rev);
    }
}
Revision Chain::revision(uint64_t time, uint64_t number) const {
    if (!schedule.empty()) {
        auto rev = R::FRONTIER;
        for (auto [at, fork] : schedule) {
            if (at > number)
                break;
            rev = fork;
        }
        if (rev < R::PARIS)
            return rev;
    }
    return at(time).rev;
}
Rules Chain::at(uint64_t t) const {
    if (later_rules && t >= 15000)
        return *later_rules;
    if (fixed_rules)
        return *fixed_rules;
    const auto before = [t](const std::optional<uint64_t> &fork) { return !fork || t < *fork; };
    if (before(cancun))
        return {before(shanghai) ? R::PARIS : R::SHANGHAI, {0, 0, 1}};
    const auto rev = before(prague)      ? R::CANCUN
                     : before(osaka)     ? R::PRAGUE
                     : before(amsterdam) ? R::OSAKA
                                         : R::AMSTERDAM;
    if (!test_blob_schedule.empty()) {
        auto after = test_blob_schedule.upper_bound(t);
        if (after != test_blob_schedule.begin())
            return {rev, std::prev(after)->second};
    }
    if (rev == R::CANCUN)
        return {R::CANCUN, {3, 6, 3338477}};
    if (before(bpo1))
        return {rev, {6, 9, 5007716}};
    if (before(bpo2))
        return {rev, {10, 15, 8346193}};
    return {rev, {14, 21, 11684671}, orbit_devnet_1 || !before(bogota)};
}
Chain Chain::network(std::string_view name) {
    if (name == "mainnet")
        return {};
    if (name == "hoodi")
        return {560048, 0, 0, 1742999832, 1761677592, 1762365720, 1762955544, 1797361944, {}, {}};
    if (name == "sepolia")
        return {11155111,   1677557088, 1706655072, 1741159776, 1760427360,
                1761017184, 1761607008, 1791294816, {},         {}};
    throw Invalid("network must be mainnet, hoodi or sepolia");
}
Chain Chain::fixture(const Json &test) {
    auto &cfg = test.at("config");
    Chain c;
    c.id = u64(cfg.at("chainid"));
    c.contracts = RequestContracts{c.id};
    auto parse = [&](std::string name) {
        bool bogota = false;
        if (name == "Bogota" || name == "BogotaBPOIncrease" || name == "BogotaBPODecrease") {
            bogota = true;
        } else if (name == "BPOIncrease" || name == "BPODecrease") {
            bogota = str(test.at("network")).starts_with("Bogota");
            name = (bogota ? "Bogota" : "Amsterdam") + name;
        }
        static const std::map<std::string, R> early{{"Frontier", R::FRONTIER},
                                                    {"Homestead", R::HOMESTEAD},
                                                    {"TangerineWhistle", R::TANGERINE_WHISTLE},
                                                    {"SpuriousDragon", R::SPURIOUS_DRAGON},
                                                    {"Byzantium", R::BYZANTIUM},
                                                    {"ConstantinopleFix", R::PETERSBURG},
                                                    {"Istanbul", R::ISTANBUL},
                                                    {"Berlin", R::BERLIN},
                                                    {"London", R::LONDON}};
        if (auto it = early.find(name); it != early.end())
            return Rules{it->second, {0, 0, 1}};
        R rev;
        if (name == "Paris")
            rev = R::PARIS;
        else if (name == "Shanghai")
            rev = R::SHANGHAI;
        else if (name == "Cancun")
            rev = R::CANCUN;
        else if (name == "Prague")
            rev = R::PRAGUE;
        else if (name == "Osaka" || name == "BPO1" || name == "BPO2")
            rev = R::OSAKA;
        else if (bogota || name == "Amsterdam" || name == "AmsterdamBPOIncrease" ||
                 name == "AmsterdamBPODecrease")
            rev = R::AMSTERDAM;
        else
            throw Missing("unsupported fork " + name);
        BlobParams b{0, 0, 1};
        if (rev >= R::CANCUN) {
            auto &sc = cfg.at("blobSchedule");
            if (!sc.contains(name) && rev == R::AMSTERDAM)
                name = "BPO2";
            auto &row = sc.at(name);
            auto target = u64(row.at("target")), max = u64(row.at("max")),
                 fraction = u64(row.at("baseFeeUpdateFraction"));
            require(target <= max && max && max <= UINT16_MAX && fraction && fraction <= UINT32_MAX,
                    "bad blob params");
            b = {uint16_t(target), uint16_t(max), uint32_t(fraction)};
        }
        return Rules{rev, b, bogota};
    };
    auto name = str(test.at("network"));
    auto cut = name.find("To");
    c.fixed_rules = parse(name.substr(0, cut));
    if (cut != std::string::npos) {
        require(name.ends_with("AtTime15k"), "unknown transition time");
        c.later_rules = parse(name.substr(cut + 2, name.size() - cut - 2 - 9));
    }
    return c;
}
bytes Header::encode() const {
    // The bloom alone makes the list prefix at least three bytes. Leave
    // room for it and let replace grow it for oversized test inputs.
    constexpr size_t prefix = 3;
    bytes b(prefix, 0);
    b.reserve(768);
    auto fixed_field = [&](const auto &x) {
        constexpr auto size = sizeof(x.bytes);
        static_assert(size > 1); // No single-byte RLP special case.
        b += rlp::internal::encode_length<rlp::SHORT_STRING_BASE>(size);
        b.append(x.bytes, size);
    };
    fixed_field(parent_hash);
    fixed_field(ommers_hash);
    fixed_field(coinbase);
    fixed_field(state_root);
    fixed_field(tx_root);
    fixed_field(receipt_root);
    fixed_field(bloom);
    auto append = [&](const auto &...x) { ((b += rlp::encode(x)), ...); };
    append(difficulty, number, gas_limit, gas_used, timestamp, extra_data);
    fixed_field(prev_randao);
    append(nonce);
    if (rev >= R::LONDON)
        append(base_fee);
    if (rev >= R::SHANGHAI)
        fixed_field(withdrawal_root);
    if (rev >= R::CANCUN) {
        append(blob_gas_used.value(), excess_blob_gas.value());
        fixed_field(parent_beacon_block_root);
    }
    if (rev >= R::PRAGUE)
        fixed_field(requests);
    if (rev >= R::AMSTERDAM) {
        fixed_field(bal);
        if (!pre_slot_header)
            append(slot_number.value());
    }
    b.replace(0, prefix, rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(b.size() - prefix));
    return b;
}
static int64_t narrow(uint64_t x) {
    require(x <= INT64_MAX, "header integer exceeds int64");
    return static_cast<int64_t>(x);
}
Header Header::decode(View raw, const Chain &c) {
    auto v = single_list(raw);
    Header h;
    uint64_t diff, n, gl, gu, t;
    require(rlp::decode_multi(v, h.parent_hash, h.ommers_hash, h.coinbase, h.state_root, h.tx_root,
                              h.receipt_root, h.bloom.bytes, diff, n, gl, gu, t, h.extra_data,
                              h.prev_randao, h.nonce),
            "malformed header");
    h.difficulty = narrow(diff);
    h.number = narrow(n);
    h.gas_used = narrow(gu);
    h.gas_limit = narrow(gl);
    h.timestamp = std::bit_cast<int64_t>(t);
    h.rev = c.revision(t, n);
    if (h.rev >= R::LONDON)
        require(rlp::decode(v, h.base_fee), "missing base fee");
    h.chain_id = c.id;
    if (h.rev >= R::SHANGHAI)
        require(rlp::decode(v, h.withdrawal_root), "withdrawals root");
    if (h.rev >= R::CANCUN)
        require(rlp::decode_multi(v, h.blob_gas_used.emplace(), h.excess_blob_gas.emplace(),
                                  h.parent_beacon_block_root),
                "blob header");
    if (h.rev >= R::PRAGUE)
        require(rlp::decode(v, h.requests), "requests hash");
    if (h.rev >= R::AMSTERDAM) {
        require(rlp::decode(v, h.bal), "Amsterdam header");
        h.pre_slot_header = c.test_pre_slot_headers && v.empty();
        if (!h.pre_slot_header)
            require(rlp::decode(v, h.slot_number.emplace()), "Amsterdam slot number");
    }
    require(v.empty() && h.nonce.size() == 8, "malformed header tail");
    h.hash = digest(raw);
    return h;
}
static std::optional<uint64_t> decode_payload_quantity(const Json &j, bool fee) {
    const auto &s = str(j);
    if (!s.starts_with("0x") || s.size() <= 2 || s.size() > (fee ? 66 : 18) ||
        (s.size() > 3 && s[2] == '0'))
        throw PayloadFormatError("invalid payload QUANTITY");
    uint64_t n{};
    const auto end = s.data() + s.size();
    const auto [p, ec] = std::from_chars(s.data() + 2, end, n, 16);
    if (p != end || ec == std::errc::invalid_argument)
        throw PayloadFormatError("invalid payload QUANTITY");
    if (ec == std::errc::result_out_of_range)
        return std::nullopt;
    return n;
}
uint64_t payload_quantity(const Json &j, bool fee) {
    const auto n = decode_payload_quantity(j, fee);
    // baseFeePerGas is a 256-bit parameter. A syntactically valid fee
    // outside this execution backend's range is a block-level failure.
    require(n.has_value(), "quantity exceeds uint64");
    return *n;
}
void PayloadReader::check_common_fields(const Json &j) {
    // The caller checks the timestamp, transaction array and version-specific fields.
    // Do not narrow numbers to backend limits, decode transactions or compare
    // commitments on a fork where this payload version cannot execute.
    const PayloadReader read{true};
    for (auto key : {"blockHash", "parentHash", "stateRoot", "receiptsRoot", "prevRandao"})
        read.field<Hash>(j.at(key));
    read.field<Address>(j.at("feeRecipient"));
    read.field<BloomFilter>(j.at("logsBloom"));
    for (auto key : {"blockNumber", "gasLimit", "gasUsed"})
        read.number(j.at(key));
    decode_payload_quantity(j.at("baseFeePerGas"), true);
    read.data(j.at("extraData"));
    for (const auto &tx : j.at("transactions"))
        read.data(tx);
    if (auto it = j.find("withdrawals"); it != j.end() && !it->is_null())
        read.withdrawals(*it);
}
std::vector<Requests> PayloadReader::execution_requests(const Json &items) const {
    require(items.is_array(), "requests array");
    std::vector<Requests> requests;
    for (const auto &item : items) {
        auto d = data(item);
        if (d.size() < 2 || (!requests.empty() && d.front() <= requests.back().raw_data.front()))
            throw PayloadFormatError(rpc ? invalid_requests : "Invalid request sequence");
        requests.emplace_back(static_cast<Requests::Type>(d.front()), View(d).substr(1));
    }
    return requests;
}
// These wire quantities are wider than the execution backend. Decode them
// last and check all four encodings before reporting any range failure.
static void read_header_limits(Header &h, const Json &j, bool engine, const PayloadReader &read) {
    const auto number = read.number(j.at(engine ? "blockNumber" : "number"));
    const auto gas_limit = read.number(j.at("gasLimit"));
    const auto gas_used = read.number(j.at("gasUsed"));
    if (h.rev >= R::LONDON)
        h.base_fee = read.number(j.at("baseFeePerGas"), true);
    h.number = narrow(number);
    h.gas_limit = narrow(gas_limit);
    h.gas_used = narrow(gas_used);
}
static Header common(const Json &j, const Chain &c, bool engine, const PayloadReader &read) {
    const bool rpc = read.rpc;
    Header h;
    h.parent_hash = read.field<Hash>(j.at("parentHash"));
    h.coinbase = read.field<Address>(
        j.at(engine ? "feeRecipient" : (j.contains("miner") ? "miner" : "coinbase")));
    h.state_root = read.field<Hash>(j.at("stateRoot"));
    h.receipt_root =
        read.field<Hash>(j.at(!rpc && j.contains("receiptTrie") ? "receiptTrie" : "receiptsRoot"));
    h.bloom = read.field<BloomFilter>(j.at(!rpc && j.contains("bloom") ? "bloom" : "logsBloom"));
    h.timestamp = std::bit_cast<int64_t>(read.number(j.at("timestamp")));
    h.extra_data = read.data(j.at("extraData"));
    h.prev_randao = read.field<Bytes32>(j.at(engine ? "prevRandao" : "mixHash"));
    h.rev = c.at(h.timestamp).rev;
    h.chain_id = c.id;
    if (h.rev >= R::CANCUN) {
        h.blob_gas_used = read.number(j.at("blobGasUsed"));
        h.excess_blob_gas = read.number(j.at("excessBlobGas"));
    }
    if (h.rev >= R::AMSTERDAM)
        h.slot_number = read.number(j.at("slotNumber"));
    return h;
}
Header Header::from_json(const Json &j, const Chain &c) {
    if (j.is_string())
        return decode(data_of(j), c);
    const PayloadReader read{false};
    auto h = common(j, c, false, read);
    read_header_limits(h, j, false, read);
    h.ommers_hash = field<Hash>(j.at(j.contains("uncleHash") ? "uncleHash" : "sha3Uncles"));
    h.tx_root =
        field<Hash>(j.at(j.contains("transactionsTrie") ? "transactionsTrie" : "transactionsRoot"));
    h.difficulty = narrow(u64(j.at("difficulty")));
    h.nonce = data_of(j.at("nonce"));
    if (h.rev >= R::SHANGHAI)
        h.withdrawal_root = field<Hash>(j.at("withdrawalsRoot"));
    if (h.rev >= R::CANCUN)
        h.parent_beacon_block_root = field<Hash>(j.at("parentBeaconBlockRoot"));
    if (h.rev >= R::PRAGUE)
        h.requests = field<Hash>(j.at("requestsHash"));
    if (h.rev >= R::AMSTERDAM)
        h.bal = field<Hash>(j.at("blockAccessListHash"));
    h.hash = digest(h.encode());
    if (j.contains("hash"))
        require(h.hash == field<Hash>(j.at("hash")), "header hash mismatch");
    return h;
}
Json Header::json() const {
    Json j = {{"parentHash", hex_data(parent_hash)},
              {"sha3Uncles", hex_data(ommers_hash)},
              {"miner", hex_data(coinbase)},
              {"stateRoot", hex_data(state_root)},
              {"transactionsRoot", hex_data(tx_root)},
              {"receiptsRoot", hex_data(receipt_root)},
              {"logsBloom", hex_data(bloom)},
              {"difficulty", qty(difficulty)},
              {"number", qty(number)},
              {"gasLimit", qty(gas_limit)},
              {"gasUsed", qty(gas_used)},
              {"timestamp", qty(uint64_t(timestamp))},
              {"extraData", hex_data(extra_data)},
              {"mixHash", hex_data(prev_randao)},
              {"nonce", hex_data(nonce)},
              {"baseFeePerGas", qty(base_fee)},
              {"hash", hex_data(hash)}};
    if (rev < R::LONDON)
        j.erase("baseFeePerGas");
    if (rev >= R::SHANGHAI)
        j["withdrawalsRoot"] = hex_data(withdrawal_root);
    if (rev >= R::CANCUN) {
        j["blobGasUsed"] = qty(*blob_gas_used);
        j["excessBlobGas"] = qty(*excess_blob_gas);
        j["parentBeaconBlockRoot"] = hex_data(parent_beacon_block_root);
    }
    if (rev >= R::PRAGUE)
        j["requestsHash"] = hex_data(requests);
    if (rev >= R::AMSTERDAM) {
        j["blockAccessListHash"] = hex_data(bal);
        if (!pre_slot_header)
            j["slotNumber"] = qty(*slot_number);
    }
    return j;
}
Hash withdrawal_root(const std::vector<Withdrawal> &rows) {
    std::vector<bytes> encoded;
    encoded.reserve(rows.size());
    for (auto &w : rows)
        encoded.push_back(rlp_encode(w));
    return ordered_root(encoded);
}
template <bool copy_transactions>
static View decode_block(View raw, const Chain &c, Block &b, const Header *verified = nullptr,
                         View wire = {}) {
    auto body = single_list(raw);
    const auto header = take(body).raw;
    // An exact byte match reuses the successful decode and hash check.
    // Keep all body checks below, including the size bound and ommer digest.
    if (verified && header == wire && verified->chain_id == c.id &&
        verified->rev == c.revision(verified->timestamp, verified->number) &&
        (!verified->pre_slot_header || c.test_pre_slot_headers))
        b.h = *verified;
    else
        b.h = Header::decode(header, c);
    const auto fields = body;
    if (b.h.rev >= R::OSAKA)
        require(raw.size() <= 8388608, "block too large");
    auto txs = sublist(body);
    while (!txs.empty()) {
        auto tx = take(txs);
        require(tx.is_list || (!tx.payload.empty() && tx.payload.front() < 0x80),
                "bad transaction envelope");
        if constexpr (copy_transactions)
            b.txs.emplace_back(tx.is_list ? tx.raw : tx.payload);
    }
    auto uncles = take(body);
    require(uncles.is_list && digest(uncles.raw) == b.h.ommers_hash, "ommers hash");
    if (b.h.rev >= R::PARIS)
        require(uncles.payload.empty(), "post-merge ommers");
    while (!uncles.payload.empty()) {
        auto u = Header::decode(take(uncles.payload).raw, c);
        require(b.uncles.size() < 2 && u.number < b.h.number && b.h.number - u.number <= 6 &&
                    (b.uncles.empty() || b.uncles.front().hash != u.hash),
                "ommer age or duplicate");
        b.h.ommers.push_back({u.coinbase, uint32_t(b.h.number - u.number)});
        b.uncles.push_back(std::move(u));
    }
    if (b.h.rev >= R::SHANGHAI) {
        auto ws = sublist(body);
        while (!ws.empty()) {
            auto v = sublist(ws);
            auto &w = b.h.withdrawals.emplace_back();
            require(rlp::decode_multi(v, w.index, w.validator_index, w.recipient, w.amount_in_gwei) &&
                        v.empty(),
                    "bad withdrawal");
        }
    }
    require(body.empty(), "block tail");
    return fields;
}
Block Block::decode(View raw, const Chain &c) {
    Block b;
    decode_block<true>(raw, c, b);
    return b;
}
Block Block::decode_attachment(View raw, const Chain &c, const Header &verified, View wire) {
    Block b;
    decode_block<true>(raw, c, b, &verified, wire);
    return b;
}
View Block::checked_body_fields(View raw, const Chain &c, const Hash &id) {
    // As in Geth's raw body serving path, the peer needs the original
    // envelopes. Keep the decoder's checks without copying each transaction.
    Block b;
    auto fields = decode_block<false>(raw, c, b);
    if (b.h.hash != id)
        throw Missing("damaged stored block");
    if (b.h.excess_blob_gas)
        (void)compute_blob_gas_price(c.at(b.h.timestamp).blob, *b.h.excess_blob_gas);
    return fields;
}
namespace {
size_t width(uint64_t n) {
    return (std::bit_width(n) + 7) / 8;
}
size_t framed(size_t n) {
    return 1 + n + (n > rlp::SHORT_LENGTH_LIMIT ? width(n) : 0);
}
size_t integer_size(uint64_t n) {
    return n < 0x80 ? 1 : 1 + width(n);
}
size_t withdrawal_size(const Header &h) {
    if (h.rev < R::SHANGHAI)
        return 0;
    size_t size = 0;
    for (const auto &w : h.withdrawals)
        size += framed(integer_size(w.index) + integer_size(w.validator_index) + 1 +
                       sizeof(w.recipient.bytes) + integer_size(w.amount_in_gwei));
    return framed(size);
}
// A single byte below 0x80 is its own RLP string. Legacy lists already
// include their prefix. Stored receipt rows also preserve raw RLP strings.
bool needs_prefix(View item, uint8_t raw_base) {
    return item.front() < raw_base && (item.size() != 1 || item.front() >= rlp::SHORT_STRING_BASE);
}
size_t envelope_size(View item, uint8_t raw_base) {
    require(!item.empty(), raw_base == rlp::SHORT_LIST_BASE ? "empty transaction" : "empty receipt");
    return needs_prefix(item, raw_base) ? framed(item.size()) : item.size();
}
size_t tx_size(View tx) {
    return envelope_size(tx, rlp::SHORT_LIST_BASE);
}
size_t envelopes_size(const std::vector<bytes> &items, uint8_t raw_base) {
    size_t size = 0;
    for (const auto &item : items)
        size += envelope_size(item, raw_base);
    return size;
}
// Write the list into its destination without allocating a temporary RLP
// string per typed item or copying the complete list through another buffer.
void append_envelopes(bytes &out, const std::vector<bytes> &items, uint8_t raw_base, size_t size) {
    out += rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(size);
    for (const auto &item : items) {
        if (needs_prefix(item, raw_base))
            out += rlp::internal::encode_length<rlp::SHORT_STRING_BASE>(item.size());
        out += item;
    }
}
size_t block_size(const Block &block, size_t header_size) {
    const auto txs = envelopes_size(block.txs, rlp::SHORT_LIST_BASE);
    size_t ommers = 0;
    for (const auto &uncle : block.uncles)
        ommers += uncle.encode().size();
    return framed(header_size + framed(txs) + framed(ommers) + withdrawal_size(block.h));
}
} // namespace

bytes Result::encoded_receipts() const {
    const auto size = envelopes_size(receipts, rlp::SHORT_STRING_BASE);
    bytes out;
    out.reserve(framed(size));
    append_envelopes(out, receipts, rlp::SHORT_STRING_BASE, size);
    return out;
}
static bytes block_packet(const Block &block, const bytes &header) {
    const auto txs = envelopes_size(block.txs, rlp::SHORT_LIST_BASE);
    bytes ommers;
    for (auto &u : block.uncles)
        ommers += u.encode();
    bytes withdrawals;
    if (block.h.rev >= R::SHANGHAI)
        withdrawals = rlp::encode(block.h.withdrawals);
    // Emit the outer prefix first. The transaction list goes directly
    // into its final buffer, even when a withdrawal list follows it.
    const auto size = header.size() + framed(txs) + framed(ommers.size()) + withdrawals.size();
    bytes out;
    out.reserve(framed(size));
    out += rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(size);
    out += header;
    append_envelopes(out, block.txs, rlp::SHORT_LIST_BASE, txs);
    out += rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(ommers.size());
    out += ommers;
    out += withdrawals;
    return out;
}
bytes Block::encode() const {
    return block_packet(*this, h.encode());
}
bytes Block::encode_body() const {
    return block_packet(*this, {});
}
ProposalSize::ProposalSize(const Header &h) {
    auto bound = h;
    bound.gas_used = h.gas_limit;
    bound.blob_gas_used = 0;
    // PoS ommers are empty. An Osaka or later header always has a two-byte
    // length field, so the blob gas integer can grow without changing it.
    fixed = bound.encode().size() - integer_size(0) + framed(0) + withdrawal_size(h);
}
bool ProposalSize::append(View raw, size_t blobs) {
    const auto new_size = transactions + tx_size(raw);
    const auto new_gas = blob_gas + blobs * GAS_PER_BLOB;
    if (framed(fixed + integer_size(new_gas) + framed(new_size)) > (8u << 20))
        return false;
    transactions = new_size;
    blob_gas = new_gas;
    return true;
}
size_t Block::encoded_size() const {
    return block_size(*this, h.encode().size());
}
template <bool Stateless>
static Block decode_payload(const Json &params, const Chain &c, unsigned version, bool rpc) {
    const PayloadReader read{rpc};
    auto &j = params.at(0);
    Block b;
    auto &h = b.h;
    const auto expected_hash = read.field<Hash>(j.at("blockHash"));
    h = common(j, c, true, read);
    unsigned want = h.rev >= R::AMSTERDAM  ? 5
                    : h.rev >= R::PRAGUE   ? 4
                    : h.rev >= R::CANCUN   ? 3
                    : h.rev >= R::SHANGHAI ? 2
                                           : 1;
    if (version == 6 && want == 5 && c.at(h.timestamp).bogota)
        want = 6;
    require(version == want && params.size() == (want == 6   ? 5
                                                 : want >= 4 ? 4
                                                 : want == 3 ? 3
                                                             : 1),
            "wrong payload version or arity");
    auto supplied = [&](const char *name) { return j.contains(name) && !j.at(name).is_null(); };
    require(want >= 5 || (!supplied("slotNumber") && !supplied("blockAccessList")),
            "premature Amsterdam fields");
    require(want >= 3 || (!supplied("blobGasUsed") && !supplied("excessBlobGas")),
            "premature Cancun fields");
    require(want >= 2 || !supplied("withdrawals"), "premature withdrawals");
    require(j.at("transactions").is_array(), "transactions array");
    b.txs.reserve(j.at("transactions").size());
    for (auto &tx : j.at("transactions"))
        b.txs.push_back(read.data(tx));
    if (want >= 2) {
        h.withdrawals = read.withdrawals(j.at("withdrawals"));
        h.withdrawal_root = withdrawal_root(h.withdrawals);
    }
    if (want >= 3) {
        h.parent_beacon_block_root = read.field<Hash>(params.at(2));
        require(params.at(1).is_array(), "blob hashes array");
        b.expected_blobs.emplace();
        for (auto &x : params.at(1))
            b.expected_blobs->push_back(read.field<Hash>(x));
    }
    if (want >= 4)
        h.requests = calculate_requests_hash(read.execution_requests(params.at(3)));
    if (want >= 5)
        h.bal = digest(read.data(j.at("blockAccessList")));
    // A malformed argument is an RPC error even if another field would
    // make the block invalid (Cancun newPayloadV3, step 1).
    read_header_limits(h, j, true, read);
    require(std::none_of(b.txs.begin(), b.txs.end(), [](auto &tx) { return tx.empty(); }), "empty tx");
    h.tx_root = ordered_root(b.txs);
    const auto header = h.encode();
    h.hash = digest(header);
    if constexpr (!Stateless)
        if (h.hash != expected_hash)
            throw PayloadHashMismatch{};
    if (h.rev >= R::OSAKA && block_size(b, header.size()) > 8388608)
        throw PayloadTooLarge{};
    return b;
}
Block Block::payload(const Json &params, const Chain &c, unsigned version, bool rpc) {
    return decode_payload<false>(params, c, version, rpc);
}
Block stateless_payload(const Json &params, const Chain &chain, unsigned version) {
    // Geth's ExecutableDataToBlockNoHash accepts a template whose two
    // roots are blank. Its block hash cannot be checked during decoding.
    return decode_payload<true>(params, chain, version, true);
}
uint256 pow_difficulty(const Chain &chain, Revision rev, uint64_t height, uint64_t elapsed,
                       uint256 parent_difficulty, bool parent_has_ommers) {
    require(rev < R::PARIS && height > 0 && elapsed > 0, "invalid PoW difficulty input");
    int64_t factor;
    uint64_t delay = 0;
    if (rev == R::FRONTIER)
        factor = elapsed < 13 ? 1 : -1;
    else if (rev < R::BYZANTIUM)
        factor = 1 - int64_t(std::min<uint64_t>(100, elapsed / 10));
    else {
        factor = std::max<int64_t>(-99, (parent_has_ommers ? 2 : 1) -
                                            int64_t(std::min<uint64_t>(101, elapsed / 9)));
        // Bomb-only forks do not change the EVM revision.
        delay = height >= chain.gray                       ? 11400000
                : height >= chain.arrow                    ? 10700000
                : rev >= R::LONDON                         ? 9700000
                : height >= chain.muir || rev == R::BERLIN ? 9000000
                : rev == R::BYZANTIUM                      ? 3000000
                                                           : 5000000;
    }
    auto checked_add = [](uint256 a, uint256 b) {
        auto sum = intx::addc(a, b);
        require(!sum.carry, "difficulty overflow");
        return sum.value;
    };
    // The magnitude is at most 99/2048 of the parent, so neither the
    // multiplication nor a negative adjustment can wrap.
    const auto adjustment = (parent_difficulty >> 11) * uint64_t(std::abs(factor));
    auto value =
        factor < 0 ? parent_difficulty - adjustment : checked_add(parent_difficulty, adjustment);
    const auto period = height > delay ? (height - delay) / 100000 : 0;
    if (period >= 2) {
        require(period - 2 < 256, "difficulty bomb overflow");
        value = checked_add(value, uint256{1} << (period - 2));
    }
    // The execution specs apply the floor after adding the bomb.
    return std::max(value, uint256{131072});
}
void validate_header(const Header &h, const Header &p, const Chain &c) {
    require(h.parent_hash == p.hash && h.number > 0 && h.number - 1 == p.number, "wrong parent");
    require(uint64_t(h.timestamp) > uint64_t(p.timestamp), "timestamp");
    require(h.extra_data.size() <= 32, "extra data too long");
    if (c.dao_block && uint64_t(h.number) >= *c.dao_block && uint64_t(h.number) - *c.dao_block < 10) {
        const std::string_view marker = "dao-hard-fork";
        require(h.extra_data.size() == marker.size() &&
                    std::equal(marker.begin(), marker.end(), h.extra_data.begin()),
                "DAO fork marker");
    }
    if (h.rev < R::PARIS) {
        require(h.difficulty > 0 && p.difficulty >= 0, "difficulty");
        const auto expected =
            pow_difficulty(c, h.rev, uint64_t(h.number), uint64_t(h.timestamp) - uint64_t(p.timestamp),
                           uint64_t(p.difficulty), p.ommers_hash != EmptyListHash);
        require(expected == uint64_t(h.difficulty), "difficulty");
    } else
        require(h.difficulty == 0 && h.nonce == bytes(8, 0) && h.ommers_hash == EmptyListHash,
                "PoS header");
    const bool london = h.rev >= R::LONDON && p.rev < R::LONDON;
    require(!london || p.gas_limit <= INT64_MAX / 2, "gas limit overflow");
    auto bound = london ? p.gas_limit * 2 : p.gas_limit;
    require(p.gas_limit >= 5000 && h.gas_limit >= 5000 && h.gas_used <= h.gas_limit &&
                std::abs(h.gas_limit - bound) < bound / 1024,
            "gas limit");
    if (london)
        require(h.base_fee == 1'000'000'000, "initial base fee");
    else if (h.rev >= R::LONDON)
        require(calc_base_fee(p.gas_limit, p.gas_used, p.base_fee) == h.base_fee, "wrong base fee");
    if (h.rev >= R::CANCUN) {
        auto bp = c.at(h.timestamp).blob;
        auto prev = p.excess_blob_gas.value_or(0);
        auto price = compute_blob_gas_price(bp, prev);
        require(*h.excess_blob_gas == calc_excess_blob_gas(h.rev, bp, p.blob_gas_used.value_or(0), prev,
                                                           p.base_fee, price),
                "excess blob gas");
        require(*h.blob_gas_used <= max_blob_gas_per_block(bp), "blob limit");
    }
}
Hash History::get_block_hash(int64_t n) const noexcept {
    if (auto it = hashes.find(n); it != hashes.end())
        return it->second;
    if (parent_of && !failure && n >= 0 && n < oldest && oldest - n < 256) {
        try {
            while (n < oldest && hashes.size() < 256) {
                auto parent = parent_of(hashes.at(oldest), oldest);
                hashes.emplace(oldest - 1, parent);
                --oldest;
            }
            if (n == oldest)
                return hashes.at(n);
        } catch (...) {
            // EVMC callbacks cannot propagate exceptions through the interpreter.
            failure = std::current_exception();
            return {};
        }
    }
    missing = n;
    return {};
}
void History::check() const {
    if (failure)
        std::rethrow_exception(failure);
    if (missing)
        throw Missing("missing ancestor " + std::to_string(*missing));
}
} // namespace eth

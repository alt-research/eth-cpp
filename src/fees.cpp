#include "node.hpp"
#include <algorithm>

namespace eth {
namespace {
uint64_t child_base_fee(const Chain &chain, const Header &h) {
    if (h.rev < Revision::LONDON) {
        // The first London header uses the initial fee, independent of parent gas usage.
        const auto next = chain.revision(h.timestamp, uint64_t(h.number) + 1);
        return next >= Revision::LONDON ? 1'000'000'000 : 0;
    }
    return calc_base_fee(h.gas_limit, h.gas_used, h.base_fee);
}

uint256 child_blob_fee(const Header &h, const BlobParams &bp) {
    if (h.rev < Revision::CANCUN)
        return 0;
    auto excess = *h.excess_blob_gas;
    auto current = compute_blob_gas_price(bp, excess);
    auto next = calc_excess_blob_gas(h.rev, bp, *h.blob_gas_used, excess, h.base_fee, current);
    return compute_blob_gas_price(bp, next);
}

uint256 tip(View raw, const Header &h) {
    if (raw.front() == 6) {
        auto info = frame_info(raw, &h);
        return intx::be::load<uint256>(info.price) - h.base_fee;
    }
    auto tx = decode_transaction(raw);
    if (!tx || tx->max_gas_price < h.base_fee)
        throw Missing("invalid fee in stored transaction");
    return std::min(tx->max_priority_gas_price, tx->max_gas_price - h.base_fee);
}

// Receipt gas is the percentile weight, including on two-dimensional gas
// forks where the header total can differ from the sum of the receipts.
std::vector<uint256> rewards(const Block &b, View encoded, const std::vector<double> &points) {
    std::vector<uint256> result(points.size());
    if (b.txs.empty())
        return result;
    auto rows = single_list(encoded);
    std::vector<std::pair<uint256, uint64_t>> sorted;
    sorted.reserve(b.txs.size());
    uint64_t total = 0;
    for (auto &tx : b.txs) {
        auto item = take(rows);
        auto fields = item.is_list ? item.payload : single_list(item.payload.substr(1));
        if (tx.front() != 6)
            take(fields);
        uint64_t gas;
        if (!rlp::decode(fields, gas) || gas < total || gas > INT64_MAX)
            throw Missing("invalid receipt gas");
        sorted.emplace_back(tip(tx, b.h), gas - total);
        total = gas;
    }
    if (!rows.empty())
        throw Missing("extra receipts");
    std::sort(sorted.begin(), sorted.end());
    uint64_t gas = sorted.front().second;
    size_t j = 0;
    for (size_t i = 0; i < points.size(); ++i) {
        auto threshold = uint64_t(double(total) * points[i] / 100.0);
        while (gas < threshold && j + 1 < sorted.size())
            gas += sorted[++j].second;
        result[i] = sorted[j].first;
    }
    return result;
}

std::vector<uint256> rewards(Database &db, const Hash &id, const std::vector<double> &points) {
    auto b = db.block(id);
    return rewards(b, b.txs.empty() ? bytes{} : db.receipts(id), points);
}
} // namespace

// OpenEthereum samples effective prices once per transaction, with a 1-based
// percentile rank. Never cross a missing body or use a partial oversized sample.
std::optional<uint256> Node::graph_historical_price() {
    std::vector<uint256> prices;
    size_t bytes_left = 64u << 20;
    auto h = db.header(db.tag("latest"));
    for (int i = 0; i < 100 && h.number > 0 && h.number >= db.block_floor; ++i) {
        if (h.tx_root != EMPTY_MPT_HASH) {
            auto block = db.block(h.hash);
            auto size = block.encoded_size();
            if (size > bytes_left || block.txs.size() > 100'000 - prices.size())
                return {};
            bytes_left -= size;
            for (const auto &tx : block.txs)
                prices.push_back(block.h.base_fee + tip(tx, block.h));
        }
        h = db.header(h.parent_hash);
    }
    const auto rank = prices.size() / 2;
    if (!rank)
        return {};
    auto price = prices.begin() + (rank - 1);
    std::nth_element(prices.begin(), price, prices.end());
    return *price;
}

Json Node::fees(const std::string &method, const Json &params) {
    // Snap keeps headers before the pivot but lacks receipts through the pivot.
    const auto reward_floor = std::max(db.block_floor, db.receipt_floor);
    if (method != "eth_feeHistory") {
        require(params.empty(), "no parameters expected");
        auto h = db.header(db.tag("latest"));
        if (method == "eth_blobBaseFee")
            return qty(child_blob_fee(h, db.chain.at(h.timestamp).blob));
        auto base = child_base_fee(db.chain, h);
        if (method == "eth_baseFee")
            return qty(base);
        // The priority fee is a local suggestion. Use the latest nonempty
        // block's gas-weighted median within a bounded lookback.
        uint256 premium{};
        for (int i = 0; i < 20 && h.number > 0 && h.number >= reward_floor; ++i) {
            if (h.tx_root != EMPTY_MPT_HASH) {
                premium = rewards(db, h.hash, {50}).front();
                break;
            }
            h = db.header(h.parent_hash);
        }
        return qty(method == "eth_gasPrice" ? premium + base : premium);
    }
    require(params.size() == 2 || params.size() == 3, "expected block count, newest and percentiles");
    auto count = u64(params.at(0));
    require(count > 0, "empty fee history");
    std::vector<double> points;
    if (params.size() == 3 && !params[2].is_null()) {
        require(params[2].is_array() && params[2].size() <= 100, "invalid percentiles");
        for (auto &value : params[2]) {
            require(value.is_number(), "invalid percentile");
            auto p = value.get<double>();
            require(p >= 0 && p <= 100 && (points.empty() || p > points.back()),
                    "percentiles must increase from 0 to 100");
            points.push_back(p);
        }
    }
    auto id = params[1] == "pending" ? db.tag("latest") : resolve_tag(params[1]);
    if (!db.has(id))
        throw RpcError(-32001, "Unknown block");
    auto h = db.header(id);
    require(db.canonical(h.number) == id, "noncanonical newest block");
    // Archive-only nodes have no pool. Preserve their latest-header fallback.
    std::optional<PendingBlock> sample;
    if (params[1] == "pending" && !db.historical_archive && h.rev >= Revision::PARIS)
        h = sample.emplace(pending_block()).block.h;
    if (!points.empty()) {
        if (h.number < reward_floor)
            throw RpcError(4444, "Pruned history unavailable");
        count = std::min(count, uint64_t(h.number - reward_floor) + 1);
    }
    count = std::min<uint64_t>({count, uint64_t(h.number) + 1, points.empty() ? 1024u : 128u});
    auto oldest = uint64_t(h.number) + 1 - count;
    Json out{{"oldestBlock", qty(oldest)}};
    for (uint64_t i = 0; i < count; ++i) {
        const bool pending = sample && i + 1 == count;
        auto row = pending ? h : db.header(db.canonical(int64_t(oldest + i)));
        auto bp = db.chain.at(row.timestamp).blob;
        out["baseFeePerGas"].push_back(qty(row.base_fee));
        out["gasUsedRatio"].push_back(double(row.gas_used) / double(row.gas_limit));
        out["baseFeePerBlobGas"].push_back(qty(row.excess_blob_gas
                ? compute_blob_gas_price(bp, *row.excess_blob_gas) : uint256{}));
        out["blobGasUsedRatio"].push_back(row.blob_gas_used && bp.max
                ? double(*row.blob_gas_used) / double(max_blob_gas_per_block(bp)) : 0.0);
        if (!points.empty()) {
            Json values = Json::array();
            auto tips = pending ? rewards(sample->block, sample->result.encoded_receipts(), points)
                                : rewards(db, row.hash, points);
            for (auto &value : tips)
                values.push_back(qty(value));
            out["reward"].push_back(std::move(values));
        }
    }
    out["baseFeePerGas"].push_back(qty(child_base_fee(db.chain, h)));
    out["baseFeePerBlobGas"].push_back(qty(child_blob_fee(h, db.chain.at(h.timestamp).blob)));
    return out;
}
} // namespace eth

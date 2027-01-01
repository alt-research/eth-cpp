#include "node.hpp"
#include "fees.hpp"
#include "frame_price.hpp"
#include "rpc_fields.hpp"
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

uint256 tip(View raw, const Header &h, std::optional<uint64_t> used = {}) {
    if (raw.front() == 6) {
        // Validate the complete stored envelope before reading its fee fields.
        const auto info = frame_info(raw, &h);
        if (used) {
            require(*used <= info.gas, "invalid stored frame gas");
            auto fields = single_list(raw.substr(1));
            for (unsigned i = 0; i < 5; ++i)
                take(fields);
            auto budget = sublist(fields);
            uint256 fee, priority;
            std::vector<Hash> hashes;
            require(rlp::decode_multi(budget, fee, priority) && budget.empty() &&
                        rlp::decode(fields, hashes) && fields.empty(),
                    "invalid stored frame budget");
            return settled_frame_price(h, fee, priority, hashes.size(), *used) - h.base_fee;
        }
        return intx::be::load<uint256>(info.price) - h.base_fee;
    }
    auto tx = decode_transaction(raw);
    if (!tx || tx->max_gas_price < h.base_fee)
        throw Missing("invalid fee in stored transaction");
    return std::min(tx->max_priority_gas_price, tx->max_gas_price - h.base_fee);
}

// Receipt deltas determine settled frame tips and percentile weights. Their
// sum can differ from the header gas total on forks with two gas dimensions.
void for_each_reward(const Block &b, View encoded, auto visit) {
    auto rows = single_list(encoded);
    uint64_t total = 0;
    for (auto &tx : b.txs) {
        auto item = take(rows);
        require(!tx.empty() && (item.is_list ? tx.front() >= 0xc0
                                             : !item.payload.empty() && item.payload.front() == tx.front()),
                "wrong receipt type");
        auto fields = item.is_list ? item.payload : single_list(item.payload.substr(1));
        if (tx.front() != 6)
            take(fields);
        uint64_t gas;
        if (!rlp::decode(fields, gas) || gas < total || gas > INT64_MAX)
            throw Missing("invalid receipt gas");
        visit(tip(tx, b.h, gas - total), gas - total);
        total = gas;
    }
    if (!rows.empty())
        throw Missing("extra receipts");
}

using GasWeights = std::vector<std::pair<uint256, uint64_t>>;
GasWeights gas_weights(const Block &b, View encoded) {
    if (b.txs.empty())
        return {};
    GasWeights sorted;
    sorted.reserve(std::min<size_t>(b.txs.size(), 16));
    for_each_reward(b, encoded, [&](uint256 price, uint64_t weight) {
        if (!sorted.empty() && sorted.back().first == price)
            sorted.back().second += weight;
        else
            sorted.emplace_back(price, weight);
    });
    std::sort(sorted.begin(), sorted.end());
    // Equal tips give the same reward at every threshold in the run.
    // Retain only the final cumulative weight of each distinct price.
    uint64_t cumulative = 0;
    size_t distinct = 0;
    for (const auto &entry : sorted) {
        cumulative += entry.second;
        if (distinct == 0 || sorted[distinct - 1].first != entry.first)
            sorted[distinct++] = entry;
        sorted[distinct - 1].second = cumulative;
    }
    sorted.resize(distinct);
    return sorted;
}

std::vector<uint256> percentiles(const GasWeights &sorted, const std::vector<double> &points) {
    std::vector<uint256> result(points.size());
    if (sorted.empty())
        return result;
    const auto total = sorted.back().second;
    size_t j = 0;
    for (size_t i = 0; i < points.size(); ++i) {
        auto threshold = uint64_t(double(total) * points[i] / 100.0);
        while (sorted[j].second < threshold && j + 1 < sorted.size())
            ++j;
        result[i] = sorted[j].first;
    }
    return result;
}
} // namespace

uint256 execution_fees(const Block &b, View receipts) {
    // Use settled receipt deltas even when the header gas has two dimensions.
    // The effective execution price includes the base fee but excludes blob fees.
    uint256 fees{};
    for_each_reward(b, receipts, [&](uint256 priority, uint64_t used) {
        fees += (b.h.base_fee + priority) * used;
    });
    return fees;
}

// Retain at most one full request of each kind. The canonical end and
// parent hashes select a single branch, even after a same-height reorg.
struct FeeWindow {
    static constexpr size_t header_limit = 1024;
    static constexpr size_t reward_limit = 128;
    struct Row {
        int64_t number = -1;
        Hash hash{}, parent{};
        std::string base, blob;
        double ratio{}, blob_ratio{};
    };
    struct Weights {
        int64_t number = -1;
        Hash hash{};
        GasWeights sorted;
    };
    std::array<Row, header_limit> headers;
    std::array<Weights, reward_limit> weights;

    static Row project(const Chain &chain, const Header &h) {
        const auto bp = chain.at(h.timestamp).blob;
        return {h.number,
                h.hash,
                h.parent_hash,
                qty(h.base_fee),
                qty(h.excess_blob_gas ? compute_blob_gas_price(bp, *h.excess_blob_gas) : uint256{}),
                double(h.gas_used) / double(h.gas_limit),
                h.blob_gas_used && bp.max
                    ? double(*h.blob_gas_used) / double(max_blob_gas_per_block(bp))
                    : 0.0};
    }
    const Row &read(Database &db, const Hash &hash, int64_t number) {
        auto &row = headers[uint64_t(number) % headers.size()];
        if (row.number != number || row.hash != hash) {
            const auto h = db.header(hash);
            if (h.number != number)
                throw Missing("inconsistent fee history ancestry");
            row = project(db.chain, h);
        }
        return row;
    }
    std::vector<uint256> rewards(Database &db, const Hash &hash, int64_t number,
                                 const std::vector<double> &points) {
        auto &slot = weights[uint64_t(number) % weights.size()];
        if (slot.number != number || slot.hash != hash) {
            const auto block = db.block(hash);
            auto sorted = gas_weights(block, block.txs.empty() ? bytes{} : db.receipts(hash));
            // A large block with many equal tips can still fit in the
            // window. Never retain the scratch space of a large sort.
            if (sorted.size() > 512)
                return percentiles(sorted, points);
            if (sorted.capacity() > sorted.size())
                sorted = GasWeights(sorted.begin(), sorted.end());
            slot = {number, hash, std::move(sorted)};
        }
        return percentiles(slot.sorted, points);
    }
};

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
            auto frame = [](const auto &tx) { return tx.front() == 6; };
            if (db.chain.at(h.timestamp).bogota &&
                std::any_of(block.txs.begin(), block.txs.end(), frame)) {
                if (h.number < db.receipt_floor)
                    return {};
                auto encoded = db.receipts(h.hash);
                if (encoded.size() > bytes_left)
                    return {};
                bytes_left -= encoded.size();
                for_each_reward(block, encoded, [&](uint256 price, uint64_t) {
                    prices.push_back(block.h.base_fee + price);
                });
            } else {
                for (const auto &tx : block.txs)
                    prices.push_back(block.h.base_fee + tip(tx, block.h));
            }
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
                if (!fee_window)
                    fee_window = std::make_shared<FeeWindow>();
                premium = fee_window->rewards(db, h.hash, h.number, {50}).front();
                break;
            }
            h = db.header(h.parent_hash);
        }
        return qty(method == "eth_gasPrice" ? premium + base : premium);
    }
    require(params.is_array() && (params.size() == 2 || params.size() == 3),
            "expected block count, newest and percentiles");
    // Preserve the decimal count extension supported by Erigon and Geth.
    const auto &size = params[0];
    if (size.is_string() && str(size).find_first_not_of("0123456789") != std::string::npos)
        rpc_quantity(size);
    auto count = u64(size);
    const auto &newest = params[1];
    std::optional<int64_t> number;
    if (newest != "latest" && newest != "pending" && newest != "earliest" && newest != "safe" &&
        newest != "finalized") {
        const auto height = rpc_index(newest);
        require(height <= INT64_MAX, "newest block exceeds int64");
        number = int64_t(height);
    }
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
    // The execution API requires both arrays even for a zero-block request.
    if (!count)
        return Json{
            {"oldestBlock", "0x0"}, {"baseFeePerGas", Json::array()}, {"gasUsedRatio", Json::array()}};
    auto id = number                ? db.canonical(*number)
              : newest == "pending" ? db.tag("latest")
                                    : resolve_tag(newest);
    if (!db.has(id))
        throw RpcError(-32001, "Unknown block");
    auto h = db.header(id);
    require(db.canonical(h.number) == id, "noncanonical newest block");
    // Archive-only nodes have no pool. Preserve their latest-header fallback.
    std::optional<PendingBlock> sample;
    if (newest == "pending" && !db.historical_archive && h.rev >= Revision::PARIS)
        h = sample.emplace(pending_block()).block.h;
    if (!points.empty()) {
        if (h.number < reward_floor)
            throw RpcError(4444, "Pruned history unavailable");
        count = std::min(count, uint64_t(h.number - reward_floor) + 1);
    }
    count = std::min<uint64_t>({count, uint64_t(h.number) + 1,
                                points.empty() ? FeeWindow::header_limit : FeeWindow::reward_limit});
    const auto oldest = uint64_t(h.number) + 1 - count;
    Json::array_t base(count + 1), blob(count + 1), gas(count), blob_gas(count);
    Json::array_t reward(points.empty() ? 0 : count);
    base.back() = qty(child_base_fee(db.chain, h));
    blob.back() = qty(child_blob_fee(h, db.chain.at(h.timestamp).blob));
    if (!fee_window)
        fee_window = std::make_shared<FeeWindow>();
    auto hash = id;
    for (size_t i = count; i-- > 0;) {
        // A pending sample can change without a new canonical head. Never
        // publish it into the retained header or reward windows.
        const bool pending = sample && i + 1 == count;
        std::optional<FeeWindow::Row> temporary;
        const auto &row = pending ? temporary.emplace(FeeWindow::project(db.chain, h))
                                  : fee_window->read(db, hash, int64_t(oldest + i));
        base[i] = row.base;
        blob[i] = row.blob;
        gas[i] = row.ratio;
        blob_gas[i] = row.blob_ratio;
        if (!points.empty()) {
            auto tips =
                pending
                    ? percentiles(gas_weights(sample->block, sample->result.encoded_receipts()), points)
                    : fee_window->rewards(db, row.hash, row.number, points);
            Json::array_t values;
            values.reserve(tips.size());
            for (const auto &value : tips)
                values.push_back(qty(value));
            reward[i] = std::move(values);
        }
        if (!i && !pending && row.hash != db.canonical(row.number))
            throw Missing("disconnected fee history");
        hash = row.parent;
    }
    Json out{{"oldestBlock", qty(oldest)}};
    out["baseFeePerGas"] = std::move(base);
    out["baseFeePerBlobGas"] = std::move(blob);
    out["gasUsedRatio"] = std::move(gas);
    out["blobGasUsedRatio"] = std::move(blob_gas);
    if (!points.empty())
        out["reward"] = std::move(reward);
    return out;
}
} // namespace eth

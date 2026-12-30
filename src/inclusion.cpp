#include "inclusion.hpp"
#include "node.hpp"
#include <test/state/state_diff.hpp>
#include <unordered_set>

namespace eth {
namespace {
constexpr size_t max_list_bytes = 8192, max_payload = (8 << 20) - (1 << 12), framing = 4;
bool eligible(View raw) {
    return !raw.empty() && raw.front() != 3 && raw.front() != 6;
}

// The last BAL index is post-processing. Sender and recipient metadata at
// indices 0..N are enough for pre-execution validation, including EIP-2780.
// Do not read the final state root, which already includes withdrawals.
void before_withdrawals(World &state, View bal, size_t count,
                        const std::unordered_set<Address> &relevant) {
    StateDiff diff;
    auto accounts = single_list(bal);
    while (!accounts.empty()) {
        auto fields = sublist(accounts);
        auto address = fixed<Address>(take(fields).payload);
        if (!relevant.contains(address))
            continue;
        sublist(fields);
        sublist(fields);
        auto last = [&]() {
            auto changes = sublist(fields);
            View value;
            while (!changes.empty()) {
                auto pair = sublist(changes);
                uint64_t index;
                if (!rlp::decode(pair, index))
                    throw Missing("bad BAL index from VM");
                if (index <= count)
                    value = pair;
            }
            return value;
        };
        auto balance = last(), nonce = last(), code = last();
        if (balance.empty() && nonce.empty() && code.empty())
            continue;
        auto info = state.get_account(address).value_or(StateView::Account{});
        state.check();
        if ((!balance.empty() && !rlp::decode(balance, info.balance)) ||
            (!nonce.empty() && !rlp::decode(nonce, info.nonce)))
            throw Missing("bad BAL account from VM");
        auto &entry = diff.modified_accounts.emplace_back();
        entry.addr = address;
        entry.balance = info.balance;
        entry.nonce = info.nonce;
        if (!code.empty())
            entry.code = bytes(take(code).payload);
    }
    state.apply(diff);
}
} // namespace

std::vector<bytes> read_inclusions(const Json &items, bool legacy, bytes *encoded) {
    require(items.is_array(), "expected inclusion list");
    std::vector<bytes> list;
    std::unordered_set<Hash> seen;
    for (auto &item : items) {
        if (legacy && item == "")
            continue;
        require(item.is_string() && str(item).starts_with("0x"), "expected inclusion DATA");
        auto raw = data_of(item);
        // The build identity covers order and multiplicity before eligibility filtering.
        if (encoded)
            *encoded += rlp::encode(raw);
        if (eligible(raw) && raw.size() + framing <= max_payload && seen.insert(digest(raw)).second)
            list.push_back(std::move(raw));
    }
    return list;
}

std::vector<bytes> appendable(Store &store, const Header &parent, const Block &b, const Result &r,
                              const std::vector<bytes> &listed, bool proposal) {
    if (listed.empty())
        return {};
    size_t size = r.bal.size();
    for (auto &req : r.requests)
        if (req.raw_data.size() > 1)
            size += req.raw_data.size();
    std::unordered_set<Hash> present;
    for (auto &raw : b.txs) {
        size += raw.size() + framing;
        present.insert(digest(raw));
    }

    struct Candidate {
        const bytes &raw;
        Transaction tx;
    };
    std::vector<Candidate> candidates;
    std::unordered_set<Address> relevant;
    for (auto &raw : listed) {
        if (size + raw.size() + framing > max_payload || present.contains(digest(raw)))
            continue;
        try {
            auto tx = signed_transaction(raw, b.h.rev);
            if (!tx.blob_hashes.empty())
                continue;
            relevant.insert(tx.sender);
            if (tx.to)
                relevant.insert(*tx.to);
            candidates.push_back({raw, std::move(tx)});
        } catch (const Invalid &) {
            // A malformed byte string in a well-formed DATA array is ignored.
        }
    }
    if (candidates.empty())
        return {};
    World state(store, parent.state_root);
    before_withdrawals(state, r.bal, b.txs.size(), relevant);
    auto regular = b.h.gas_limit - int64_t(r.regular_gas_used);
    auto state_left = b.h.gas_limit - int64_t(r.state_gas_used);
    std::vector<bytes> add;
    std::vector<const Candidate *> order;
    for (auto &c : candidates)
        order.push_back(&c);
    if (proposal)
        std::stable_sort(order.begin(), order.end(), [](auto a, auto b) {
            return std::tie(a->tx.sender, a->tx.nonce) < std::tie(b->tx.sender, b->tx.nonce);
        });
    for (auto *c : order) {
        auto &tx = c->tx;
        if (size + c->raw.size() + framing > max_payload)
            continue;
        auto checked = validate_transaction(state, b.h, tx, b.h.rev, regular, state_left, 0);
        state.check();
        if (std::holds_alternative<std::error_code>(checked))
            continue;
        add.push_back(c->raw);
        if (!proposal)
            break;
        // Optimistically pack consecutive nonces. Only a successful block
        // execution commits this choice. Recheck the real BAL and both gas
        // counters after every batch, including newly funded senders.
        size += c->raw.size() + framing;
        regular -= std::min<int64_t>(tx.gas_limit, MAX_TX_GAS_LIMIT);
        state_left -= tx.gas_limit;
        auto account = state.get_account(tx.sender);
        state.check();
        auto balance = account ? account->balance : uint256{};
        StateDiff change;
        change.modified_accounts.push_back({tx.sender, tx.nonce + 1, balance, {}, {}});
        state.apply(change);
    }
    return add;
}

Json Node::inclusion_list() {
    auto out = Json::array();
    if (pool.empty())
        return out;
    size_t left = max_list_bytes;
    std::unordered_set<Address> blocked;
    for (auto *tx : executable(db.header(db.tag("latest")))) {
        if (!blocked.empty() && tx->sender && blocked.contains(*tx->sender))
            continue;
        // A later nonce cannot stand on its own after an omitted predecessor.
        // Leave space available to independent senders in the same pool.
        if (!eligible(tx->raw) || tx->raw.size() > left) {
            if (tx->sender)
                blocked.insert(*tx->sender);
            continue;
        }
        out.push_back(hex_data(tx->raw));
        left -= tx->raw.size();
        if (left == 0)
            break;
    }
    return out;
}
} // namespace eth

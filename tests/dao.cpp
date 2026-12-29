#include "dao.hpp"
#include "block.hpp"
#include <array>
#include <iostream>

namespace {
using namespace eth;

// Independent roots generated offline with Geth 3c308e7c515e72f6494fba4326a60fa1e440f7c5.
// Use state.New(types.EmptyRootHash, state.NewDatabaseForTesting()), populate
// each allocation, then call misc.ApplyDAOHardFork and IntermediateRoot
// with params.Rules{IsHomestead:true}. Empty accounts must be retained.
constexpr auto empty_post = "0x8c9022b18fcb51a9b7d9d87f4f2043dd7771e0e47df997d4fb35cb59d72dff9a";
constexpr auto funded_pre = "0x558c400993607feb32728c73b5872664d2723070d321ca74f942bf3f2873b459";
constexpr auto funded_post = "0x4e2c1e0cf3a59b91b88da2680cf2e6c3e6ea761976e63a505cee166af4c790f8";
constexpr auto recovery = 0xbf4ed7b27f1d666546e30d74d50d173d20bca754_address;
constexpr auto dao = 0xbb9bc244d798123fde783fcc1c72d3bb8c189413_address;
constexpr std::array accounts{
    0xd4fe7bc31cedb7bfb8a345f31e668033056b2728_address, // first child
    dao,
    0x807640a13483f8ac783c557fcdf27be11ea4ac7a_address, // extra balance
    recovery,
    0x00112233445566778899aabbccddeeff00112233_address, // unrelated
};

void empty() {
    Store store;
    World world(store, EMPTY_MPT_HASH);
    apply_dao(world);
    require(hex_data(world.commit()) == empty_post, "incorrect set of DAO accounts");
}

void funded() {
    Store store;
    StateDiff initial;
    const auto key = intx::be::store<Bytes32>(uint256{1});
    for (uint8_t i = 1; i <= accounts.size(); ++i) {
        auto value = intx::be::store<Bytes32>(uint256{10} * i);
        initial.modified_accounts.push_back(
            {accounts[i - 1], i, uint256{i} << 128, bytes{0x60, i, 0}, {{key, value}}});
    }
    World pre(store, EMPTY_MPT_HASH);
    pre.apply(initial);
    const auto root = pre.commit();
    require(hex_data(root) == funded_pre, "funded DAO test pre-state");

    World world(store, root);
    apply_dao(world);
    const auto post = world.commit();
    require(hex_data(post) == funded_post, "funded DAO test post-state");
    World checked(store, post);
    for (uint8_t i = 1; i <= accounts.size(); ++i) {
        auto address = accounts[i - 1];
        const auto account = checked.get_account(address);
        require(account && account->nonce == i, "DAO changed nonce");
        const auto expected = i <= 3 ? 0u : i == 4 ? 10u : 5u;
        require(account->balance == uint256{expected} << 128, "DAO transfer amount");
        require(checked.get_account_code(address) == bytes{0x60, i, 0}, "DAO changed code");
        require(checked.get_storage(address, key) == intx::be::store<Bytes32>(uint256{10} * i),
                "DAO changed storage");
    }
    checked.check();
    apply_dao(checked);
    require(checked.commit() == post, "second transfer from drained accounts");
}

void overflow() {
    Store store;
    World world(store, EMPTY_MPT_HASH);
    StateDiff initial;
    initial.modified_accounts.push_back({dao, 0, 1, {}, {}});
    initial.modified_accounts.push_back({recovery, 0, ~uint256{}, {}, {}});
    world.apply(initial);
    const auto root = world.commit();
    try {
        apply_dao(world);
    } catch (const Invalid &) {
        require(world.commit() == root, "partial DAO transfer on overflow");
        return;
    }
    throw Invalid("DAO recovery balance wrapped");
}

void activation() {
    Chain chain;
    chain.test_schedule({{"homesteadBlock", 0u}, {"daoForkSupport", true}, {"daoForkBlock", 5u}});
    Store store;
    Header parent;
    parent.number = 3;
    parent.rev = Revision::HOMESTEAD;
    parent.gas_limit = 4'000'000;
    parent.difficulty = 131072;
    parent.state_root = allocate(store, {{hex_data(dao), {{"balance", "0x7"}}}});
    parent.hash = digest(parent.encode());
    const auto marker = unhex("64616f2d686172642d666f726b");
    const uint256 reward = 5'000'000'000'000'000'000ULL;
    History history;
    for (int64_t number = 4; number <= 15; ++number) {
        Block block;
        auto &h = block.h;
        h.number = number;
        h.parent_hash = parent.hash;
        h.timestamp = parent.timestamp + 12;
        h.gas_limit = parent.gas_limit;
        h.difficulty = parent.difficulty;
        h.rev = chain.revision(h.timestamp, h.number);
        h.coinbase = dao; // A post-transfer block reward is never drained again.
        if (number >= 5 && number < 15) {
            bool rejected = false;
            try {
                validate_header(h, parent, chain);
            } catch (const Invalid &) {
                rejected = true;
            }
            require(rejected, "allowed missing DAO marker");
            h.extra_data = marker;
        }
        execute(store, history, parent, block, chain, 1, true);
        execute(store, history, parent, block, chain, 1);
        World state(store, h.state_root);
        auto sender = state.get_account(dao);
        auto refund = state.get_account(recovery);
        state.check();
        if (number == 4) {
            require(sender && sender->balance == reward + 7 && !refund, "early DAO transition");
        } else {
            require(sender && sender->balance == reward * uint64_t(number - 4), "DAO reward timing");
            require(refund && refund->balance == reward + 7, "DAO transition height");
        }
        parent = h;
    }
}
} // namespace

int main() {
    try {
        empty();
        funded();
        overflow();
        activation();
        std::cout << "DAO fork Geth roots, account preservation, activation and marker window passed\n";
        return 0;
    } catch (const std::exception &e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}

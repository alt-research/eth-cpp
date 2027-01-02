#include "node.hpp"
#include "../src/filters.hpp"
#include "../src/receipt_range.hpp"
#include "../src/frame.hpp"
#include "../src/history.hpp"
#include "../src/import_cache.hpp"
#include "../src/peer.hpp"
#include "../src/snap_batch.hpp"
#include "../src/trie_node.hpp"
#include "../src/state_walk.hpp"
#include "../src/access_list.hpp"
#include "interpreter.hpp"
#include "orbit_evm.hpp"
#include <evmone/constants.hpp>
#include <test/state/host.hpp>
#include <test/state/bal.hpp>
#include <filesystem>
#include <iostream>
#include <unistd.h>
#include <map>
#include <random>
#include <set>
namespace eth {
void frame_sender_tests() {
    int64_t gas = NEW_ACCOUNT_STATE_GAS;
    require(charge_frame_sender(UINT64_MAX - 1, false, gas) == EVMC_SUCCESS &&
                gas == NEW_ACCOUNT_STATE_GAS,
            "last valid sender increment");
    require(charge_frame_sender(UINT64_MAX, false, gas) == EVMC_FAILURE &&
                gas == NEW_ACCOUNT_STATE_GAS,
            "sender nonce limit must halt exceptionally");
    require(charge_frame_sender(0, true, gas) == EVMC_SUCCESS && gas == 0,
            "sender creation at exact state gas");
    gas = NEW_ACCOUNT_STATE_GAS - 1;
    require(charge_frame_sender(0, true, gas) == EVMC_OUT_OF_GAS &&
                gas == NEW_ACCOUNT_STATE_GAS - 1,
            "sender creation with insufficient state gas");
}
#ifdef ETHCPP_BOGOTA
void frame_rpc_tests() {
    Address sender{};
    sender.bytes[19] = 0x42;
    auto limits = rlp::encode_tuple(uint64_t{10000}, uint64_t{123});
    auto frame = list(unhex("0x028080") + limits + unhex("0x80") + rlp::encode(unhex("0xabcdef")));
    auto fees = rlp::encode_tuple(uint64_t{5000000}, uint64_t{3});
    auto raw = unhex("0x06") +
               list(unhex("0x01c080") + rlp::encode(sender) + list(frame + frame) + fees + list({}));
    Block block;
    block.h.base_fee = 2;
    block.txs.push_back(raw);
    auto tx = tx_json(raw, &block.h);
    require(tx.at("hash") == hex_data(transaction_id(raw)) && tx.at("frames").size() == 2 &&
                tx.at("gasPrice") == "0x5" && tx.at("frames").at(0).at("data") == "0xabcdef" &&
                tx.at("frames").at(1).at("stateGas") == "0x7b",
            "frame fields");
    auto event = list(rlp::encode(sender) + list({}) + rlp::encode(unhex("0xab")));
    auto success = list(unhex("0x01") + limits + list(event));
    auto failed = list(unhex("0x80c28080c0"));
    auto receipt = unhex("0x06") +
                   list(rlp::encode(uint64_t{30000}) + rlp::encode(sender) + list(success + failed));
    auto row = receipt_list(block, list(rlp::encode(receipt)), {}, 0);
    auto &parts = row.at("frameReceipts");
    require(row.at("status") == "0x0" && row.at("payer") == hex_data(sender) &&
                parts.at(0).at("gasUsed") == qty(10123) && parts.at(0).at("logs") == row.at("logs") &&
                parts.at(1).at("logs").empty() && row.at("logs").at(0).at("logIndex") == "0x0",
            "frame logs and gas");
}
#endif
void fork_schedule_tests() {
    Json cfg = {{"chainId", "0x1"}};
    require(Chain::from_config(cfg).at(UINT64_MAX).rev == Revision::PARIS,
            "missing timestamp forks must stay inactive");
    // Add each milestone at the same last representable second. Each
    // partial schedule must stop at its last explicitly configured fork.
    auto activate = [&](const char *key, Revision rev, uint64_t target) {
        cfg[key] = UINT64_MAX;
        const auto chain = Chain::from_config(cfg);
        const auto at = chain.at(UINT64_MAX);
        require(chain.at(UINT64_MAX - 1).rev == Revision::PARIS && at.rev == rev &&
                    at.blob.target == target && !at.bogota,
                "wrong fork or blob schedule at the uint64 boundary");
    };
    activate("shanghaiTime", Revision::SHANGHAI, 0);
    activate("cancunTime", Revision::CANCUN, 3);
    activate("pragueTime", Revision::PRAGUE, 6);
    activate("osakaTime", Revision::OSAKA, 6);
    activate("bpo1Time", Revision::OSAKA, 10);
    activate("bpo2Time", Revision::OSAKA, 14);
    activate("amsterdamTime", Revision::AMSTERDAM, 14);

    auto reject = [](const Json &bad, std::string_view reason) {
        try {
            Chain::from_config(bad);
        } catch (const Invalid &e) {
            require(std::string_view(e.what()) == reason, "unexpected schedule rejection");
            return;
        }
        throw Invalid("invalid fork schedule accepted");
    };
    for (auto key :
         {"cancunTime", "pragueTime", "osakaTime", "bpo1Time", "bpo2Time", "amsterdamTime"})
        reject({{"chainId", "0x1"}, {key, UINT64_MAX}}, "bad fork order");
    for (auto key : {"hegotaTime", "hezeTime", "heze_time", "bogota_time"})
        reject({{"chainId", 1}, {"bogotaTime", 0}, {key, 0}}, "multiple Bogota activation fields");
    reject({{"chainId", 1}, {"hezeTime", 12}, {"hegotaTime", 24}}, "multiple Bogota activation fields");
    auto early = cfg;
    early["amsterdamTime"] = UINT64_MAX - 1;
    reject(early, "bad fork order");
    cfg["blobSchedule"]["bpo2"] = {{"target", 14u}, {"max", 21u},
                                   {"baseFeeUpdateFraction", 11684671u}};
    Chain::from_config(cfg);
    cfg["blobSchedule"]["bpo2"]["target"] = 13u;
    reject(cfg, "unsupported blob schedule");
}

void fork_filter_tests() {
    // Published mainnet vectors from EIP-2124 and Geth core/forkid.
    const auto genesis =
        fixed<Hash>(unhex("0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3"));
    const std::set<uint64_t> blocks{1150000, 1920000, 2463000,  2675000,  4370000,  7280000,
                                    9069000, 9200000, 12244000, 12965000, 13773000, 15050000};
    const std::set<uint64_t> times{1681338455, 1710338135, 1746612311};
    auto id = [](uint32_t checksum, uint64_t next) {
        bytes bytes4(4, 0);
        intx::be::unsafe::store(bytes4.data(), checksum);
        return rlp::encode_tuple(bytes4, next);
    };
    Header head{};
    PeerForks forks;
    forks.configure(genesis, head, blocks, times);
    require(forks.current == id(0xfc64ec04, 1150000), "Frontier fork ID");
    head.number = 1150000;
    head.timestamp = 1457981393;
    forks.configure(genesis, head, blocks, times);
    require(forks.current == id(0x97c2c34c, 1920000), "Homestead fork ID");
    require(forks.accepts(id(0x97c2c34c, 0)) && forks.accepts(id(0x97c2c34c, 1150001)) &&
                !forks.accepts(id(0x97c2c34c, 1150000)) && !forks.accepts(id(0x97c2c34c, 1457981393)),
            "same chain, different next fork");
    require(forks.accepts(id(0xfc64ec04, 1150000)) && !forks.accepts(id(0xfc64ec04, 0)) &&
                !forks.accepts(id(0xfc64ec04, 1150001)) && forks.accepts(id(0xdce96c2d, 0)) &&
                !forks.accepts(id(0xaffeaffe, 0)),
            "fork subsets and supersets");
    head.number = 20000000;
    head.timestamp = 1681338455;
    forks.configure(genesis, head, blocks, times);
    require(forks.current == id(0xdce96c2d, 1710338135) && forks.accepts(id(0xf0afd0e3, 1681338455)) &&
                !forks.accepts(id(0xf0afd0e3, 0)) && !forks.accepts(id(0xdce96c2d, 1681338455)) &&
                forks.accepts(id(0xdce96c2d, 1681338456)),
            "timestamp fork equality");
    require(!forks.accepts(rlp::encode_tuple(bytes(3, 0), uint64_t{0})) &&
                !forks.accepts(rlp::encode_tuple(unhex("dce96c2d"), uint64_t{0}, uint64_t{0})),
            "malformed fork ID");
    forks.configure(genesis, head, {}, {});
    require(forks.current == id(0xfc64ec04, 0) && !forks.accepts(id(0xdce96c2d, 0)),
            "a refreshed schedule must drop old checksums");
}

void orbit_precompile_tests() {
    // geth core/vm/testdata/precompiles/ecRecover.json, ValidKey.
    auto input = unhex("18c547e4f7b0f325ad1e56f57e26c745b09a3e503d86e00e5255ff7f715d3d1c"
                       "000000000000000000000000000000000000000000000000000000000000001c"
                       "73b1693892219d736caba55bdb67216e485557ea6b6af75f37096c9aa6a5a75f"
                       "eeb940b1d03b21e36b0e47e79769f095fe2ab855bd91e3a38756b7d75a9c4549");
    const auto expected = unhex("000000000000000000000000a94f5374fce5edbc8e2a8697c15331677e6ebf0b");
    const auto addr = fixed<Address>(View{expected}.substr(12));
    Store store;
    World world(store, EMPTY_MPT_HASH);
    Header header;
    header.rev = Revision::AMSTERDAM;
    header.chain_id = 708091751; // Chain ID alone must not enable new rules.
    Transaction tx{};
    History regular;
    OrbitHashes orbit(regular);
    auto &[vm, ctx] = interpreter();
    auto invoke = [&](State &state, const BlockHashes &history, int64_t gas, View data) {
        Host host{header.rev, vm, ctx, state, header, history, tx};
        evmc_message msg{};
        msg.kind = EVMC_CALL;
        msg.code_address.bytes[19] = 1;
        msg.recipient = msg.code_address;
        msg.gas = gas;
        msg.input_data = data.data();
        msg.input_size = data.size();
        return host.call(msg);
    };
    auto succeeds = [&](const evmc::Result &r, int64_t left, View result) {
        require(r.status_code == EVMC_SUCCESS && r.gas_left == left &&
                    View{r.output_data, r.output_size} == result,
                "ecRecover output or gas");
    };
    State state{world};
    succeeds(invoke(state, regular, 3000, input), 0, expected);
    require(invoke(state, orbit, 2799, {}).status_code == EVMC_OUT_OF_GAS, "base undercharge");
    succeeds(invoke(state, orbit, 2800, {}), 0, {});
    require(invoke(state, orbit, 5899, input).status_code == EVMC_OUT_OF_GAS, "cold undercharge");
    require(!state.access(addr).loaded, "out-of-gas recovery recorded a BAL read");
    auto checkpoint = state.checkpoint();
    succeeds(invoke(state, orbit, 5900, input), 0, expected);
    succeeds(invoke(state, orbit, 3001, input), 1, expected);
    state.rollback(checkpoint);
    require(state.access(addr).loaded && state.access(addr).access_status == EVMC_ACCESS_COLD,
            "rollback lost the read or retained warmth");
    // Only an exact 23-byte delegation indicator is exempt from the raw-code check.
    bytes code(23, 0);
    code[0] = 0xef;
    code[1] = 1;
    for (size_t len : {22, 23, 24}) {
        code.resize(len);
        StateDiff d;
        d.modified_accounts.push_back({addr, 1, 0, code, {}});
        world.apply(d);
        State fresh{world};
        succeeds(invoke(fresh, orbit, 5901, input), 1, len == 23 ? View{expected} : View{});
    }
    world.check();
}
void creation_storage_tests() {
    // A CREATE target can be funded and hold storage without code or a
    // nonce. Distinguish a wipe from preserving, reading or merely updating it.
    Address sender{}, target{};
    sender.bytes[19] = 0x20;
    target.bytes[19] = 0x21;
    auto word = [](unsigned n) { return intx::be::store<Bytes32>(uint256{n}); };
    auto &[vm, context] = interpreter();
    Header h{};
    h.rev = Revision::AMSTERDAM;
    Transaction tx{};
    tx.sender = sender;
    History history;
    Store store;
    World genesis(store, EMPTY_MPT_HASH);
    StateDiff initial;
    initial.modified_accounts.push_back({sender, 1, 25, {}, {}});
    initial.modified_accounts.push_back(
        {target, 0, 8, {}, {{word(0), word(7)}, {word(1), word(9)}, {word(2), word(5)}}});
    genesis.apply(initial);
    const auto root = genesis.commit();
    enum class Outcome { Restore, Clear, Revert };
    for (auto kind : {EVMC_CREATE, EVMC_CREATE2}) {
        for (auto outcome : {Outcome::Restore, Outcome::Clear, Outcome::Revert}) {
            const bool clear = outcome == Outcome::Clear, revert = outcome == Outcome::Revert;
            World world(store, root);
            require(world.get_storage(target, word(1)) == word(9), "pre-creation slot");
            State state{world};
            Host host{h.rev, vm, context, state, h, history, tx};
            // Put SLOAD(1)+7 into slot zero. Its pre-block value is 7, so
            // this is a fresh SSTORE for gas but a read in the block list.
            auto code = unhex("600154600701600055");
            if (clear)
                code += unhex("6000600055");
            if (revert)
                code += unhex("60006000fd");
            evmc_message msg{};
            msg.kind = kind;
            msg.sender = to_evmc_address(sender);
            msg.recipient = to_evmc_address(target);
            msg.value.bytes[31] = 1;
            msg.gas = 200000;
            msg.input_data = code.data();
            msg.input_size = code.size();
            auto result = host.call(msg);
            require(result.status_code == (revert ? EVMC_REVERT : EVMC_SUCCESS), "creation status");
            auto diff = state.build_diff(h.rev);
            BalBuilder builder;
            builder.record_diff(1, diff, world);
            auto list = builder.build();
            auto it = std::find_if(list.accounts.begin(), list.accounts.end(),
                                   [&](const auto &a) { return a.addr == target; });
            require(it != list.accounts.end(), "creation missing from access list");
            if (clear) {
                require(it->storage_reads == std::vector<uint256>{1} &&
                            it->storage_changes.size() == 1 && it->storage_changes[0].slot == 0,
                        "missing slot deletion");
                const auto &writes = it->storage_changes[0].changes;
                require(writes.size() == 1 && writes[0].index == 1 && writes[0].value == 0,
                        "explicit zero SSTORE lost");
            } else {
                require(it->storage_changes.empty() && it->storage_reads == std::vector<uint256>{0, 1},
                        "creation access list");
            }
            world.apply(diff);
            World post(store, world.commit());
            auto account = post.get_account(target);
            require(account && account->nonce == (revert ? 0 : 1) &&
                        account->balance == (revert ? 8 : 9) &&
                        post.get_storage(target, word(0)) == word(clear ? 0 : 7) &&
                        post.get_storage(target, word(1)) == word(revert ? 9 : 0) &&
                        post.get_storage(target, word(2)) == word(revert ? 5 : 0),
                    "creation did not replace or roll back storage");
            post.check();
            if (!revert) {
                State again{post};
                Host retry{h.rev, vm, context, again, h, history, tx};
                require(retry.call(msg).status_code == EVMC_FAILURE, "nonce collision");
            }
        }
    }
}

void writeback_tests() {
    Store store;
    StateDiff diff;
    Address account{};
    diff.modified_accounts.push_back({account, 0, 0, {}, {}});
    // An absent account with zero balance and nonce still has to be created.
    World genesis(store, EMPTY_MPT_HASH);
    genesis.apply(diff);
    auto root = genesis.commit();
    require(root != EMPTY_MPT_HASH, "absent account ignored");
    store.known = std::move(store.writes);
    store.writes.clear();
    World next(store, root);
    next.apply(diff);
    require(next.commit() == root && store.writes.empty(), "unchanged account rewritten");

    auto &entry = diff.modified_accounts.front();
    entry.code = bytes{0x5b, 0x00};
    next.apply(diff);
    entry.code.reset();
    Bytes32 slot{}, value{};
    value.bytes[31] = 42;
    entry.modified_storage.emplace_back(slot, value);
    next.apply(diff);
    entry.modified_storage.clear();
    next.apply(diff); // An unchanged touch must preserve both earlier writes.
    const auto writes = store.writes.size();
    auto preview = next.account_record(account);
    require(preview && preview->info.has_storage && preview->storage != EMPTY_MPT_HASH &&
                store.writes.size() == writes, "account preview published trie nodes");
    auto updated = next.commit();
    require(preview->storage == read_account(store, updated, account).value().storage,
            "account preview disagrees with commit");
    World check(store, updated);
    require(updated != root && check.get_account_code(account) == bytes{0x5b, 0x00} &&
                check.get_storage(account, slot) == value,
            "earlier changes lost");
    check.check();
    entry.code = bytes{}; // Explicitly clear code without changing balance or nonce.
    check.apply(diff);
    World cleared(store, check.commit());
    require(cleared.get_account_code(account).empty() && cleared.get_storage(account, slot) == value,
            "code removal ignored");
    require(!store.writes.contains(evmone::state::Account::EMPTY_CODE_HASH),
            "code removal stored an empty bytecode object");
    cleared.check();
    entry.modified_storage.emplace_back(slot, Bytes32{});
    Store lazy;
    lazy.load = [&](const Hash &key) { return store.get(key); };
    World cold(lazy, updated);
    cold.apply(diff);
    require(cold.account_record(account).value().storage == EMPTY_MPT_HASH && lazy.writes.empty(),
            "account preview missed uncached storage");
    cleared.apply(diff);
    auto empty = cleared.account_record(account);
    require(empty && !empty->info.has_storage && empty->storage == EMPTY_MPT_HASH,
            "account preview retained a cleared slot");
    StateDiff removal;
    removal.deleted_accounts.push_back(account);
    cleared.apply(removal);
    require(!cleared.account_record(account), "account preview retained a deleted account");
}
void recent_header_tests() {
    Database db(":memory:");
    auto store = [&](int64_t n, Hash parent, uint8_t branch) {
        Block b{};
        auto &h = b.h;
        h.number = n;
        h.parent_hash = parent;
        h.timestamp = n * 12;
        h.extra_data = {branch};
        h.hash = digest(h.encode());
        db.save(b, {}, {});
        return h.hash;
    };
    // Exercise repeated height collisions and competing branches.
    std::vector<Hash> ids;
    db.import_group([&] {
        for (int64_t i = 0; i <= 2048; ++i)
            ids.push_back(store(i, i ? ids.back() : Hash{}, 0));
    });
    auto sibling = store(2048, ids[2047], 1);
    for (const auto &id : ids)
        require(db.header(id).hash == id, "recent header mismatch");
    for (auto id : {sibling, ids[2048], ids[1536], sibling, ids[2048]}) {
        auto h = db.find_header(id);
        require(h && h->hash == id && h->extra_data.front() == (id == sibling),
                "header collision returned the wrong branch");
        auto path = db.history(*h);
        require(path.get_block_hash(h->number - 255) == ids[h->number - 255], "wrong ancestor");
        path.check();
    }
    struct Abort {};
    Hash candidate{};
    try {
        db.import_group([&] {
            candidate = store(2049, sibling, 1);
            require(db.header(candidate).parent_hash == sibling, "uncommitted header missing");
            require(db.peer_headers(candidate, 2, 0, true, 1 << 20) ==
                        db.header(candidate).encode() + db.header(sibling).encode(),
                    "uncommitted wire header missing");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(!db.has(candidate) && !db.find_header(candidate) &&
                db.peer_headers(candidate, 1, 0, false, 1 << 20).empty() &&
                db.header(sibling).parent_hash == ids[2047],
            "stale header after rollback");
    Block damaged{};
    damaged.h.hash = candidate;
    damaged.h.number = 2049;
    db.save(damaged, {}, {});
    bool rejected = false;
    try {
        db.find_header(candidate);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected, "accepted a header under the wrong hash");
    rejected = false;
    try {
        db.peer_headers(candidate, 1, 0, false, 1 << 20);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected, "served a header under the wrong hash");
    // An oversized fixture header bypasses wire retention but is still served.
    damaged.h.extra_data = bytes(1100, 42);
    damaged.h.hash = digest(damaged.h.encode());
    db.save(damaged, {}, {});
    for (int i = 0; i < 2; ++i)
        require(db.peer_headers(damaged.h.hash, 1, 0, false, 1 << 20) == damaged.h.encode(),
                "oversized header encoding");
}
void peer_header_scan_tests() {
    Database db(":memory:");
    struct Row {
        Hash id;
        bytes wire;
    };
    auto save = [&](size_t n, Hash parent, uint8_t branch) {
        Block block{};
        auto &h = block.h;
        h.number = n;
        h.parent_hash = parent;
        h.timestamp = 12 * n;
        h.gas_limit = 30'000'000;
        h.tx_root = h.receipt_root = h.state_root = EMPTY_MPT_HASH;
        h.extra_data = bytes(1 + n % 32, branch);
        // Capture the oracle before insertion. Reading it back via header()
        // would warm the cache and could hide a wrong branch on both sides.
        auto wire = h.encode();
        h.hash = digest(wire);
        db.save(block, {}, {});
        return Row{h.hash, std::move(wire)};
    };
    std::vector<Row> chain;
    chain.reserve(4097);
    db.import_group([&] {
        for (size_t i = 0; i <= 4096; ++i)
            chain.push_back(save(i, i ? chain.back().id : Hash{}, 0));
    });
    db.choose(db.header(chain.back().id), {}, {});
    constexpr size_t budget = 2 << 20;
    auto scan = [&](size_t low, size_t count, size_t stride, bool reverse) {
        auto at = [&](size_t i) -> const Row & {
            return chain.at(low + (reverse ? count - 1 - i : i) * stride);
        };
        for (size_t done = 0; done < count;) {
            // Match the five 120-header pages in the loopback comparison.
            // Larger requests must stop at 1,024 and resume at the next item.
            const auto ask = count == 600 ? size_t{120} : count - done;
            const auto n = std::min<size_t>(ask, 1024);
            bytes expected;
            for (size_t i = 0; i < n; ++i)
                expected += at(done + i).wire;
            require(db.peer_headers(at(done).id, ask, stride - 1, reverse, budget) == expected,
                    "wrong canonical peer header sequence");
            done += n;
        }
    };
    struct Abort {};
    for (size_t count : {512, 600, 1024, 1536})
        for (size_t stride : {1, 2})
            for (bool reverse : {false, true}) {
                // Rollback drops all decoded and wire entries. Leave SQLite
                // warm, then repeat the identical scan without a reset.
                try {
                    db.import_group([] { throw Abort{}; });
                } catch (const Abort &) {
                }
                scan(1, count, stride, reverse);
                scan(1, count, stride, reverse);
            }

    // Heights 1, 1025, 2049 and 3073 collide in both ring sizes.
    scan(1, 4, 1024, false);
    scan(1, 4, 1024, true);
    // More entries than 4,096 hints guarantee a pair. It also collides
    // modulo 2,048. Alternate the actual pair instead of assuming a hash.
    std::vector<size_t> hints(4096, chain.size());
    bool collided = false;
    for (size_t i = 0; i < chain.size(); ++i) {
        auto &other = hints[std::hash<Hash>{}(chain[i].id) % hints.size()];
        if (other == chain.size()) {
            other = i;
            continue;
        }
        require(chain[other].id != chain[i].id, "duplicate fixture header");
        for (auto n : {other, i, other, i})
            scan(n, 1, 1, false);
        collided = true;
        break;
    }
    require(collided, "missing header hint collision");

    scan(3497, 600, 1, false);
    auto old = chain[4095], old_tip = chain[4096];
    chain[4095] = save(4095, chain[4094].id, 1);
    chain[4096] = save(4096, chain[4095].id, 1);
    db.choose(db.header(chain.back().id), {}, {});
    // Put displaced entries back in the same slots as the canonical suffix.
    require(db.peer_headers(old_tip.id, 3, 0, true, budget) ==
                old_tip.wire + old.wire + chain[4094].wire,
            "wrong retained parent after reorg");
    scan(4093, 4, 1, false);
    require(db.peer_headers(old.id, 2, 0, false, budget) == old.wire,
            "displaced header acquired a canonical child");
    scan(4093, 2, 2, false);
    scan(3497, 600, 1, true);

    Hash pending{};
    try {
        db.import_group([&] {
            auto sibling = save(4095, chain[4094].id, 2);
            pending = sibling.id;
            require(db.peer_headers(pending, 1, 0, false, budget) == sibling.wire,
                    "missing provisional sibling");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(!db.has(pending) && db.peer_headers(pending, 1, 0, false, budget).empty() &&
                db.canonical(4095) == chain[4095].id,
            "rolled-back sibling changed canonical reply");
    scan(4093, 4, 1, true);
}
void reattached_transaction_tests() {
    Database db(":memory:");
    auto save = [&](int64_t number, const Hash &parent, std::vector<bytes> txs) {
        Block b{};
        b.h.number = number;
        b.h.timestamp = 12 * number;
        b.h.parent_hash = parent;
        b.h.gas_limit = 30'000'000;
        b.txs = std::move(txs);
        b.h.tx_root = ordered_root(b.txs);
        b.h.hash = digest(b.h.encode());
        db.save(b, {}, {});
        return b;
    };
    const auto genesis = save(0, {}, {});
    const bytes shared{0xc1, 0x01}, left{0xc1, 0x02}, right{0xc1, 0x03};
    const auto a = save(1, genesis.h.hash, {shared, left});
    const auto b = save(1, genesis.h.hash, {right, shared});
    // Reattach both stored branches. Shared transactions change position
    // and owner, but branch-specific rows have their original location.
    auto verify = [&](const Block *chosen) {
        for (size_t i = 0; i < chosen->txs.size(); ++i) {
            std::optional<size_t> index;
            require(db.transaction_block(transaction_id(chosen->txs[i]), &index) == chosen->h.hash &&
                        index == i,
                    "wrong reattached transaction position");
        }
        require(db.transaction_block(transaction_id(chosen == &a ? right : left)) == Hash{},
                "detached transaction still canonical");
    };
    for (auto *chosen : {&a, &b, &a, &b}) {
        db.choose(chosen->h, {}, {});
        verify(chosen);
    }
    // A rewind and a later extension arrive in separate fork-choice calls.
    // Reattach both the same branch and a sibling with a moved transaction.
    auto *prior = &b;
    for (auto *chosen : {&b, &a, &b}) {
        const auto rewind = db.choose(genesis.h, {}, {});
        require(rewind.previous == prior->h.hash && rewind.detached == prior->txs,
                "wrong transaction set after rewind");
        for (const auto &tx : prior->txs)
            require(db.transaction_block(transaction_id(tx)) == Hash{}, "rewound transaction visible");
        const auto attach = db.choose(chosen->h, {}, {});
        require(attach.previous == genesis.h.hash && attach.detached.empty(), "wrong reattachment");
        verify(chosen);
        prior = chosen;
    }
}

void forkchoice_path_tests() {
    // The database can attach a branch longer than the header cache in one
    // forkchoice. A path stores the head first and publishes events oldest first.
    Database db(":memory:");
    auto journal = std::make_shared<EventLog>();
    db.events = journal;
    auto save = [&](int64_t number, const Hash &parent, uint8_t branch) {
        Block block{};
        auto &h = block.h;
        h.number = number;
        h.parent_hash = parent;
        h.extra_data = {branch};
        h.timestamp = 12 * number;
        h.gas_limit = 30'000'000;
        h.tx_root = h.receipt_root = h.state_root = EMPTY_MPT_HASH;
        h.hash = digest(h.encode());
        db.save(block, {}, {});
        return h.hash;
    };
    std::vector<Hash> ids{save(0, {}, 0)};
    db.import_group([&] {
        for (int64_t n = 1; n <= 1025; ++n)
            ids.push_back(save(n, ids.back(), 0));
    });
    auto tip = db.header(ids.back());
    db.choose(tip, ids[1024], ids[512]);
    // Heights 1 and 1025 share a cache slot in both rings. Each reply must
    // release its borrowed header before another lookup replaces it.
    auto encoded = [&](const Hash &id) { return db.header(id).encode(); };
    const auto backward = encoded(ids[1025]) + encoded(ids[513]) + encoded(ids[1]);
    require(db.peer_headers(ids[1025], 8, 511, true, 1 << 20) == backward,
            "sparse header reply across collisions");
    const auto start = encoded(ids[1023]);
    require(db.peer_headers(ids[1023], 8, 0, false, 1 << 20) ==
                start + encoded(ids[1024]) + encoded(ids[1025]),
            "peer header ceiling");
    require(db.peer_headers(ids[1023], 8, 0, false, start.size()) == start &&
                db.peer_headers(ids[1023], 8, UINT64_MAX, true, 1 << 20) == start &&
                db.peer_headers(ids[1023], 0, 0, false, 1 << 20).empty(),
            "bounded peer header reply");
    require(db.tag("safe") == ids[1024] && db.tag("finalized") == ids[512], "path checkpoints");
    require(journal->next == 1025 && journal->rows.size() == 1025, "path event count");
    for (size_t n = 1; n < ids.size(); ++n) {
        const auto &event = journal->rows[n - 1];
        require(db.canonical(n) == ids[n] && event.kind == ChainEvent::Added && event.hash == ids[n],
                "path order");
    }

    auto alt = save(1024, ids[1023], 1);
    auto child = save(1025, alt, 1);
    auto next = db.header(child);
    bool rejected = false;
    try {
        db.choose(next, ids[1024], ids[512]);
    } catch (const Invalid &) {
        rejected = true;
    }
    require(rejected && db.tag("latest") == ids.back() && journal->next == 1025,
            "accepted checkpoint on detached branch");
    db.choose(next, alt, ids[512]);
    require(db.peer_headers(ids[1023], 8, 0, false, 1 << 20) ==
                start + encoded(alt) + encoded(child) &&
                db.peer_headers(ids[1025], 8, 511, true, 1 << 20) == backward &&
                db.peer_headers(ids[1024], 2, 0, false, 1 << 20) == encoded(ids[1024]),
            "peer header reply tracks new head and retains exact displaced ancestors");
    require(db.canonical(1023) == ids[1023] && db.canonical(1024) == alt && db.canonical(1025) == child,
            "wrong forkchoice branch");
    require(journal->next == 1029 && journal->rows.size() == 1029 &&
                journal->rows[1025].hash == ids[1025] && journal->rows[1026].hash == ids[1024] &&
                journal->rows[1027].hash == alt && journal->rows[1028].hash == child,
            "forkchoice reorg order");

    // Corrupt ancestry must not shift a hash into the missing height.
    auto broken = db.header(save(1027, child, 2));
    rejected = false;
    try {
        db.choose(broken, alt, ids[512]);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected && db.tag("latest") == child && db.canonical(1026) == Hash{} &&
                db.canonical(1027) == Hash{} && journal->next == 1029,
            "accepted nonconsecutive headers");

    // An immediate extension may supply the same checkpoint for both
    // labels. Resolve it on the candidate path and report the old tip.
    auto extension = db.header(save(1026, child, 3));
    // A sibling of the direct parent is still off-branch, even at the
    // same height as the durable tip. Reject it in either checkpoint.
    for (bool final : {false, true}) {
        rejected = false;
        try {
            db.choose(extension, final ? child : ids.back(), final ? ids.back() : ids[512], true);
        } catch (const Invalid &) {
            rejected = true;
        }
        require(rejected && db.tag("latest") == child && db.canonical(1026) == Hash{} &&
                    journal->next == 1029,
                "direct extension accepted detached checkpoint");
    }
    auto attached = db.choose(extension, extension.hash, extension.hash, true);
    require(!attached.stale && attached.previous == child && attached.detached.empty() &&
                db.tag("latest") == extension.hash && db.tag("safe") == extension.hash &&
                db.tag("finalized") == extension.hash && journal->next == 1030,
            "direct extension checkpoints");
    auto repeat = db.choose(extension, extension.hash, extension.hash, true);
    require(!repeat.stale && repeat.previous == extension.hash && journal->next == 1030,
            "duplicate extension published");
    // Only Engine calls can ignore a stale canonical ancestor. A competing
    // block at the same height still conflicts with the finalized branch.
    auto stale = db.choose(next, {}, {}, true);
    require(stale.stale && stale.previous == extension.hash && stale.detached.empty(),
            "forgot stale canonical ancestor");
    for (bool engine : {false, true}) {
        rejected = false;
        try {
            db.choose(engine ? tip : next, {}, {}, engine);
        } catch (const RpcError &e) {
            rejected = e.code == -38006;
        }
        require(rejected && db.tag("latest") == extension.hash && journal->next == 1030,
                "accepted reorg past finality");
    }

    // The Engine lookup may have authenticated this header before attachment.
    // A changed stored header or malformed body must still abort the choice.
    const auto id = save(1027, extension.hash, 4);
    const auto selected = db.find_header(id);
    require(selected.has_value(), "missing forkchoice candidate");
    Block replacement{};
    replacement.h = *selected;
    replacement.h.extra_data = {5};
    db.save(replacement, {}, {});
    rejected = false;
    try {
        db.choose(*selected, id, id, true);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected && db.tag("latest") == extension.hash && db.tag("n1027") == Hash{} &&
                journal->next == 1030,
            "attachment ignored a replaced header");
    replacement.h = *selected;
    replacement.uncles.push_back(extension);
    db.save(replacement, {}, {});
    rejected = false;
    try {
        db.choose(*selected, id, id, true);
    } catch (const Invalid &) {
        rejected = true;
    }
    require(rejected && db.tag("latest") == extension.hash && db.tag("n1027") == Hash{} &&
                journal->next == 1030,
            "attachment ignored a malformed body");
    replacement.uncles.clear();
    db.save(replacement, {}, {});
    db.choose(*selected, id, id, true);
    require(db.canonical(1027) == id && journal->next == 1031, "failed repaired attachment");
}

void rpc_read_tests() {
    Database db(":memory:");
    const bytes value{0x12, 0x34};
    const auto id = digest(value);
    size_t loads = 0;
    auto read = [&](bool pending = false, size_t reserve = 0) {
        auto s = db.state();
        s.load = [&](const Hash &) {
            ++loads;
            auto data = value;
            data.reserve(reserve);
            return data;
        };
        Database::RpcReads reuse(db, s, pending);
        require(s.get(id) == value, "changed RPC state node");
    };
    read();
    read();
    require(loads == 1, "verified RPC object was not reused");
    read(true);
    db.import_group([&] { read(); });
    read();
    require(loads == 3, "RPC reads leaked into pending or import");
    db.save_pending(id, value);
    read(false, (2u << 20) + 1);
    read();
    require(loads == 5, "retained RPC data across a write or above the buffer limit");

    // Even short values need a bound on hash-table overhead.
    {
        auto s = db.state();
        Database::RpcReads reuse(db, s, false);
        for (uint64_t i = 0; i < 4096; ++i) {
            auto raw = rlp::encode(i);
            s.load = [raw](const Hash &) { return raw; };
            s.get(digest(raw));
        }
    }
    read();
    require(loads == 6, "retained too many RPC objects");

    // A partial Snap walk that encounters an absent child must discard
    // even the objects it borrowed from an earlier successful read.
    try {
        auto s = db.state();
        s.load = [](const Hash &) -> bytes { throw Missing("missing storage node"); };
        Database::RpcReads reuse(db, s, false);
        require(s.known.contains(id), "missing verified node on a shared read");
        s.get(digest(bytes{0x42}));
        require(false, "accepted missing child");
    } catch (const Missing &) {
    }
    read();
    require(loads == 7, "retained partial storage walk");
}

void prefetch_tests() {
    Database db(":memory:");
    Block block{};
    block.h.number = 1;
    block.h.hash = digest(block.h.encode());
    Store parent;
    for (uint64_t i = 1; i <= 128; ++i)
        parent.save(rlp::encode(i));
    const auto damaged = parent.save(bytes{0x01, 0x02});
    parent.writes.at(damaged) = bytes{0x03};
    db.save(block, {}, parent);

    Store child;
    const bytes other{0x80, 0x81};
    size_t points = 0;
    child.load = [&](const Hash &) {
        ++points;
        auto value = other;
        value.reserve(256);
        return value;
    };
    db.prefetch_parent(child, block.h.hash, parent.writes.size());
    require(child.known.empty(), "prefetch must not install unverified nodes");
    for (const auto &[id, value] : parent.writes)
        if (id != damaged)
            require(child.get(id) == value, "prefetched state object");
    bool rejected = false;
    try {
        child.get(damaged);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected && points == 0 && !child.known.contains(damaged), "unchecked range read");
    require(child.get(digest(other)) == other && points == 1, "missing point lookup");
    auto check_capacity = [](Store &store) {
        size_t retained = 0;
        for (const auto &[id, value] : store.known) {
            require(store.get(id) == value, "changed verified object");
            retained += value.capacity();
        }
        require(retained == store.loaded_capacity, "verified buffer capacity");
    };
    check_capacity(child);

    // Fill the next receipt range with unrelated rows. Reusing state at a
    // later height must still repair a damaged value and find old objects
    // even if an in-place update left them outside the new receipt range.
    Store middle;
    for (uint64_t i = 1000; i < 1256; ++i)
        middle.save(rlp::encode(i));
    block.h.number = 2;
    block.h.hash = digest(block.h.encode());
    db.save(block, {}, middle);
    parent.writes.at(damaged) = bytes{0x01, 0x02};
    block.h.number = 3;
    block.h.hash = digest(block.h.encode());
    db.save(block, {}, parent);
    auto fresh = db.state();
    db.prefetch_parent(fresh, block.h.hash, parent.writes.size());
    for (const auto &[id, value] : parent.writes)
        require(fresh.get(id) == value, "state overwrite or fallback failed");

    // The first scan stops at the byte budget with an unread row. Reuse
    // the statement for another short range with a different anchor.
    for (size_t size : {132u * 1024, 96u}) {
        Store small, reader;
        for (uint8_t i = 0; i < 8; ++i)
            small.save(bytes(size, i));
        ++block.h.number;
        block.h.hash = digest(block.h.encode());
        db.save(block, {}, small);
        size_t missed = 0;
        reader.load = [&](const Hash &id) {
            ++missed;
            return small.writes.at(id);
        };
        db.prefetch_parent(reader, block.h.hash, small.writes.size());
        require(reader.loaded_capacity == 0, "counted an unverified object");
        for (const auto &[id, value] : small.writes)
            require(reader.get(id) == value, "small range read");
        check_capacity(reader);
        require(missed == (size > 128u * 1024 ? 1u : 0u), "range budget or reset");
    }
}

void peer_dispatch_tests() {
    wire::Queries peer;
    const int fd = peer.dispatch_fd();
    auto flags = fcntl(fd, F_GETFD), status = fcntl(fd, F_GETFL);
    require(flags >= 0 && (flags & FD_CLOEXEC) && status >= 0 && (status & O_NONBLOCK),
            "peer dispatch descriptor flags");
    auto ready = [&](bool expected) {
        // The request's own deadline bounds this wait. Empty checks never
        // sleep and a queued call must remain visible until consumed.
        pollfd p{fd, POLLIN, 0};
        int n;
        do {
            n = poll(&p, 1, expected ? 4000 : 0);
        } while (n < 0 && errno == EINTR);
        require(n == int(expected) && p.revents == (expected ? POLLIN : 0),
                "unexpected peer dispatch readiness");
    };
    auto request = [&](uint8_t code) {
        return std::async(std::launch::async, [&peer, code] {
            return peer.query(code, bytes{code}, {});
        });
    };
    ready(false);
    auto headers = request(3);
    ready(true);
    bool busy = false;
    try {
        peer.query(5, {}, {});
    } catch (const Invalid &) {
        busy = true;
    }
    require(busy, "overwrote pending peer request");
    auto first = peer.pop();
    require(first && first->code == 3 && first->fields == bytes{3}, "lost header request");
    ready(false);

    // A second request can arrive while the first response is in flight.
    auto bodies = request(5);
    ready(true);
    first->response.set_value(bytes{4});
    require(headers.get() == bytes{4}, "wrong header reply");
    ready(true);
    auto second = peer.pop();
    require(second && second->code == 5 && second->fields == bytes{5}, "lost body request");
    second->response.set_value(bytes{6});
    require(bodies.get() == bytes{6} && !peer.pop(), "wrong body reply or duplicate request");
    ready(false);

    auto pending = request(3);
    ready(true);
    peer.close();
    ready(false);
    try {
        pending.get();
    } catch (const Invalid &) {
        require(!peer.retired.stop_requested() && !peer.pop(), "closed peer timed out");
        return;
    }
    throw Invalid("closed peer supplied a response");
}

void peer_body_row_tests() {
    auto path = (std::filesystem::temp_directory_path() / "eth-body-XXXXXX").string();
    const int fd = mkstemp(path.data());
    require(fd >= 0, "temporary peer store");
    close(fd);
    struct Remove {
        const char *file;
        ~Remove() { unlink(file); }
    } cleanup{path.c_str()};
    auto sql = [&](const char *statement) {
        sqlite3 *conn = nullptr;
        const int rc = sqlite3_open(path.c_str(), &conn);
        std::unique_ptr<sqlite3, decltype(&sqlite3_close)> file(conn, sqlite3_close);
        require(rc == SQLITE_OK &&
                    sqlite3_exec(conn, statement, nullptr, nullptr, nullptr) == SQLITE_OK,
                "legacy body store");
    };
    sql("CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID");
    Block b{};
    const auto id = b.h.hash = digest(b.h.encode());
    {
        Database db(path);
        db.save(b, {}, {});
        require(db.peer_body(id, true) == b.encode_body(), "legacy peer body");
    }
    sql("DELETE FROM kv WHERE substr(k,1,1)=x'62'");
    {
        Database db(path);
        bool missing = false;
        try {
            db.peer_body(id, true);
        } catch (const Missing &) {
            missing = true;
        }
        require(missing, "missing body for a known header treated as an unknown hash");
        db.save(b, {}, {});
        require(db.peer_body(id, true) == b.encode_body(), "body query did not recover");
    }
    // A trigger can remove just the header. A previously decoded header
    // must not turn the retained block row back into an available reply.
    sql("CREATE TRIGGER orphan AFTER INSERT ON kv "
        "WHEN length(NEW.k)=33 AND substr(NEW.k,1,1)=x'62' "
        "BEGIN DELETE FROM kv WHERE length(k)=33 AND substr(k,1,1)=x'68'; END");
    {
        Database db(path);
        require(db.header(id).hash == id && db.peer_body(id, true) == b.encode_body(),
                "failed to warm body and header");
        db.save(b, {}, {});
        require(db.peer_body(id, true).empty() && db.peer_body(id) == b.encode_body(),
                "orphan served through a cached header");
        db.block_floor = 1;
        require(db.peer_body(id, true).empty(), "orphan served through the genesis exception");
    }
    sql("DROP TRIGGER orphan");
    sql("DELETE FROM kv WHERE substr(k,1,1)=x'68'");
    Database db(path);
    require(db.peer_body(id, true).empty(), "orphan body without a header was served");
}

void peer_body_append_tests() {
    Database db(":memory:");
    Block block{};
    block.h.ommers_hash = EmptyListHash;
    block.h.hash = digest(block.h.encode());
    db.save(block, {}, {});
    // Walk all envelopes even though the reply borrows the original bytes.
    // A malformed last item, ommer list or extra field must still fail.
    const auto header = block.h.encode();
    const auto mixed = list(bytes{0xc1, 0x01, 0x82, 0x02, 0x03});
    const auto raw = list(header + mixed + bytes{0xc0});
    const auto fields = Block::checked_body_fields(raw, db.chain, block.h.hash);
    require(fields == mixed + bytes{0xc0} && fields.data() + fields.size() == raw.data() + raw.size(),
            "peer body did not borrow the original lists");
    for (const auto &bad : {list(header + bytes{0xc3, 0xc1, 0x01, 0x80, 0xc0}),
                            list(header + mixed + bytes{0xc1, 0xc0}),
                            list(header + mixed + bytes{0xc0, 0xc0})}) {
        bool rejected = false;
        try {
            Block::checked_body_fields(bad, db.chain, block.h.hash);
        } catch (const Invalid &) {
            rejected = true;
        }
        require(rejected, "served malformed block fields");
    }
    bytes expected = block.encode_body(), out = expected;
    // The first two body payloads span the short/long RLP boundary.
    // The last row exceeds cache admission even without its response.
    for (size_t n : {52, 53, 96, 9000}) {
        block.h.parent_hash = block.h.hash;
        ++block.h.number;
        block.txs = {bytes(n, 2)};
        const auto id = block.h.hash = digest(block.h.encode());
        db.save(block, {}, {});
        const auto body = block.encode_body();
        for (int pass = 0; pass < 2; ++pass) {
            // Exercise both the joined lookup and the cached-header path.
            if (pass)
                require(db.header(id).hash == id, "missing body test header");
            require(!db.append_peer_body(id, out, body.size() - 1) && out == expected,
                    "short budget left a partial body");
            expected += body;
            require(db.append_peer_body(id, out, body.size()) && out == expected,
                    "body did not fit exact remaining budget");
            require(db.peer_body(id, true) == body, "cache retained the response prefix");
        }
        if (n == 96) {
            // An exhausted budget must not conceal a corrupt replacement.
            auto bad = block;
            bad.h.extra_data = {1};
            db.save(bad, {}, {});
            bool rejected = false;
            try {
                db.append_peer_body(id, out, 0);
            } catch (const Missing &) {
                rejected = true;
            }
            require(rejected && out == expected, "damaged row altered the preceding bodies");
            db.save(block, {}, {});
        }
    }
    require(!db.append_peer_body({}, out, 1 << 20) && out == expected, "gap altered body reply");
    db.block_floor = block.h.number + 1;
    require(!db.append_peer_body(block.h.hash, out, 1 << 20) && out == expected,
            "pruned body extended the reply");
}

void peer_body_tests() {
    Database db(":memory:");
    Block block{};
    block.h.ommers_hash = EmptyListHash;
    const auto id = block.h.hash = digest(block.h.encode());
    db.save(block, {}, {});
    const auto empty = db.block(id).encode_body();
    require(db.peer_body(id) == empty && db.peer_body(id) == empty, "peer body encoding");

    require(db.peer_body({}, true).empty() && db.peer_body(id, true) == empty,
            "peer availability for unknown hash and genesis");

    // A byte change under the same key must still enter the full decoder.
    // Exercise both a different embedded header and invalid ommers.
    auto damaged = block;
    damaged.h.extra_data = {1};
    db.save(damaged, {}, {});
    bool rejected = false;
    try {
        db.peer_body(id);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected, "cached body hid a damaged embedded header");
    rejected = false;
    try {
        db.peer_body(id, true);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected, "joined body hid a damaged embedded header");
    damaged = block;
    damaged.uncles.push_back(block.h);
    db.save(damaged, {}, {});
    rejected = false;
    try {
        db.peer_body(id);
    } catch (const Invalid &) {
        rejected = true;
    }
    require(rejected, "cached body hid invalid ommers");
    rejected = false;
    try {
        db.peer_body(id, true);
    } catch (const Invalid &) {
        rejected = true;
    }
    require(rejected, "joined body hid invalid ommers");
    db.save(block, {}, {});
    require(db.peer_body(id) == empty, "repaired body missing");
    require(db.peer_body(id, true) == empty, "available repaired body missing");

    // The total change count includes a transaction's rolled-back writes.
    // A body read within that transaction must never get a reusable stamp.
    struct Abort {};
    auto replacement = block;
    replacement.txs = {list(rlp::encode(uint64_t(12)))};
    const auto alternate = replacement.encode_body();
    require(alternate != empty && db.peer_body(id, true) == empty, "missing committed body");
    try {
        db.import_group([&] {
            db.save(replacement, {}, {});
            require(db.peer_body(id, true) == alternate && db.peer_body(id, true) == alternate,
                    "cached body hid uncommitted replacement");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(db.peer_body(id, true) == empty && db.peer_body(id, true) == empty,
            "rolled-back replacement survived");
    db.save(replacement, {}, {});
    require(db.peer_body(id, true) == alternate, "committed replacement hidden");
    db.save(block, {}, {});
    require(db.peer_body(id, true) == empty, "restored body hidden");

    // A rolled-back row must disappear even if it populated a cache slot.
    auto child = block;
    child.h.parent_hash = id;
    child.h.number = 1;
    const auto other = child.h.hash = digest(child.h.encode());
    try {
        db.import_group([&] {
            db.save(child, {}, {});
            require(db.peer_body(other) == empty, "uncommitted body missing");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    rejected = false;
    try {
        db.peer_body(other);
    } catch (const Missing &) {
        rejected = true;
    }
    require(rejected && !db.body_available(other) && db.peer_body(other, true).empty(),
            "rolled-back body still visible");

    // Rewrap a canonical body with legacy and typed transactions, including
    // the single-byte and long RLP forms. Keep the availability floor exact.
    child.h.rev = Revision::SHANGHAI;
    child.h.timestamp = db.chain.shanghai.value();
    child.h.withdrawals.push_back({0, 128, {}, 42});
    child.txs = {list(rlp::encode(uint64_t(12))), bytes{1}, bytes(96, 2)};
    const auto shanghai = child.h.hash = digest(child.h.encode());
    db.save(child, {}, {});
    for (int i = 0; i < 2; ++i)
        require(db.peer_body(shanghai, true) == child.encode_body(), "Shanghai wire body");
    db.block_floor = 2;
    require(db.peer_body(shanghai, true).empty() && db.peer_body(id, true) == empty,
            "cached peer body crossed retained floor");
    db.block_floor = 1;
    require(db.peer_body(shanghai, true) == child.encode_body(), "body at retained floor");
    db.block_floor = 0;

    // Overflow a single probe window, then replace one of its rows.
    // The home slot alone must never select a different block's body.
    std::array<std::vector<Block>, 1024> buckets;
    for (uint64_t n = 2; n <= 2 + 8 * buckets.size(); ++n) {
        auto sample = block;
        sample.h.number = int64_t(n);
        sample.txs = {list(rlp::encode(n))};
        sample.h.hash = digest(sample.h.encode());
        auto &rows = buckets[std::hash<Hash>{}(sample.h.hash) % buckets.size()];
        rows.push_back(std::move(sample));
        if (rows.size() != 9)
            continue;
        for (const auto &b : rows) {
            db.save(b, {}, {});
            require(db.peer_body(b.h.hash) == b.encode_body(), "colliding body");
        }
        auto changed = rows.back();
        changed.txs.clear();
        db.save(changed, {}, {});
        require(db.peer_body(changed.h.hash) == empty, "stale body in full window");
        db.save(rows.back(), {}, {});
        for (auto it = rows.rbegin(); it != rows.rend(); ++it)
            require(db.peer_body(it->h.hash) == it->encode_body(), "evicted body");
        break;
    }
}
void block_reply_tests() {
    Database db(":memory:");
    Block block{};
    block.h.ommers_hash = EmptyListHash;
    const auto id = block.h.hash = digest(block.h.encode());
    db.save(block, {}, {});
    const auto full = db.block_json(db.block(id), block.encoded_size(), true).dump();
    std::string encoded;
    for (int i = 0; i < 2; ++i) {
        db.block_reply(id, false, encoded);
        require(encoded == full, "full block reply");
        db.block_reply(id, true, encoded);
        require(encoded == "[]", "empty receipt reply");
    }
    // Replacing an input row under its old key must reach the decoder.
    auto broken = block;
    broken.h.extra_data = {1};
    db.save(broken, {}, {});
    for (bool receipts : {false, true}) {
        bool rejected = false;
        try {
            db.block_reply(id, receipts, encoded);
        } catch (const Missing &) {
            rejected = true;
        }
        require(rejected, "cached block reply hid a damaged header");
    }
    Result bad{};
    bad.receipts = {bytes{0xc0}};
    db.save(block, bad, {});
    bool rejected = false;
    try {
        db.block_reply(id, true, encoded);
    } catch (const Invalid &) {
        rejected = true;
    }
    require(rejected, "cached receipts hid a changed receipt count");
}
void receipt_range_tests() {
    {
        wire::SyncBlock s{};
        s.header.number = 1000;
        s.genesis = {digest(bytes{1}), bytes{1}};
        s.recent = {{digest(bytes{3}), bytes{3}}, {digest(bytes{2}), bytes{2}}};
        auto tip = rlp::encode(s.recent.front().first);
        require(s.headers(tip, 3, 0, true) == bytes{3, 2} &&
                    s.headers(tip, 3, 999, true) == bytes{3, 1} &&
                    s.headers(rlp::encode(uint64_t{998}), 3, 0, false).empty() &&
                    s.headers(rlp::encode(s.genesis.first), 3, UINT64_MAX, false) == bytes{1} &&
                    s.headers(tip, 0, 0, true).empty(),
                "sync header window gap and stride boundaries");
    }
    {
        Block block{};
        const auto receipt = list(unhex("0x01825208") + rlp::encode(bytes(256, 0)) + list({}));
        const auto typed = bytes{2} + receipt;
        block.txs = {bytes{0xc0}, bytes{2, 0xc0}};
        block.h.tx_root = ordered_root(block.txs);
        block.h.receipt_root = ordered_root({receipt, typed});
        verify_stored_roots(block, list(receipt + rlp::encode(typed)));
        auto reject = [&](const bytes &rows) {
            try {
                verify_stored_roots(block, rows);
            } catch (const Invalid &) {
                return;
            }
            throw Invalid("accepted inconsistent receipt envelope");
        };
        reject(list(rlp::encode(receipt) + rlp::encode(typed)));
        reject(list(receipt + rlp::encode(typed) + receipt));
        block.h.receipt_root = ordered_root({receipt, bytes{1} + receipt});
        reject(list(receipt + rlp::encode(bytes{1} + receipt)));
    }
    {
        wire::SyncBlock snapshot{};
        snapshot.header.number = 1;
        snapshot.header.rev = Revision::AMSTERDAM;
        snapshot.header.blob_gas_used = 0;
        snapshot.header.excess_blob_gas = 0;
        snapshot.header.slot_number = 1;
        snapshot.access_list = list(list({}));
        snapshot.header.bal = digest(*snapshot.access_list);
        snapshot.header.hash = digest(snapshot.header.encode());
        auto requests = rlp::encode(Hash{}) + rlp::encode(snapshot.header.hash);
        require(wire::sync_access_lists(requests, 2, snapshot.header, &snapshot) ==
                    list(bytes{0x80} + *snapshot.access_list) &&
                    wire::sync_access_lists(requests, 2, snapshot.header, nullptr) ==
                        list(bytes{0x80, 0x80}),
                "sync access list missing and available positions");
        const auto hashes = list(rlp::encode(snapshot.header.hash));
        const auto fields = unhex("0x01825208");
        const auto stored = list(fields + rlp::encode(bytes(256, 0)) + list({}));
        snapshot.receipts = list(stored + rlp::encode(bytes{2} + stored));
        const auto legacy = list(bytes{0x80} + fields + list({}));
        const auto typed = list(bytes{2} + fields + list({}));
        auto reply = [&](unsigned version, View args) {
            return wire::serve_sync_block(15, version, 7, args, snapshot.header, &snapshot);
        };
        require(reply(69, hashes) == list(bytes{7} + list(list(legacy + typed))) &&
                    reply(70, bytes{1} + hashes) == list(bytes{7, 0x80} + list(list(typed))) &&
                    reply(72, bytes{2} + hashes) == list(bytes{7, 0x80} + list(list({}))),
                "advertised sync receipt offsets and bloom elision");
    }
    // Match the ordinary full-row decoder on valid, truncated, noncanonical
    // and overflowing headers. A skipped item need not be a receipt itself.
    auto check = [](View raw, uint64_t skip) {
        int expected = -1, actual = -1;
        try {
            auto rows = single_list(raw);
            auto left = skip;
            while (left && !rows.empty()) {
                take(rows);
                --left;
            }
            expected = int(raw.size() - rows.size());
        } catch (const Invalid &) {
        }
        try {
            actual = receipt_suffix_start(int(raw.size()), skip, [&](uint8_t *dst, int n, int pos) {
                if (n <= 0 || n > 9 || pos < 0 || size_t(pos + n) > raw.size())
                    throw Missing("bad receipt prefix read");
                std::copy_n(raw.data() + pos, n, dst);
            });
        } catch (const Invalid &) {
        }
        require(actual == expected, "receipt prefix differs from full RLP");
    };
    for (unsigned tag = 0; tag < 256; ++tag) {
        for (auto next : {0, 1, 55, 56, 128, 255}) {
            bytes raw(66, uint8_t(next));
            raw.front() = uint8_t(tag);
            check(raw, 1);
            check(list(raw), 1);
            check(list(raw.substr(0, 2)), 1);
        }
    }
    for (auto n : {0, 1, 55, 56, 255, 256, 65535, 65536}) {
        auto raw = list(rlp::encode(bytes(n, 0xab)) + list(bytes(n, 0x7f)));
        for (auto skip : {uint64_t{1}, uint64_t{2}, UINT64_MAX})
            check(raw, skip);
        check(View{raw}.substr(0, raw.size() - 1), 1);
    }

    Database db(":memory:");
    Block block{};
    const auto id = block.h.hash = digest(block.h.encode());
    Result r{};
    r.receipts = {list(rlp::encode(bytes(1 << 20, 3))), unhex("0x02c0"), bytes{0xc0}};
    db.save(block, r, {});
    const auto tail = list(rlp::encode(r.receipts[1]) + r.receipts[2]);
    require(!db.receipt_suffix(id, 0) && db.receipt_suffix(id, 1) == tail &&
                db.receipt_suffix(id, 2) == list(r.receipts[2]) &&
                db.receipt_suffix(id, 4096) == bytes{0xc0} && !db.receipt_suffix(id, UINT64_MAX),
            "receipt continuation offset");
    struct Abort {};
    try {
        db.import_group([&] {
            auto shorter = r;
            shorter.receipts.pop_back();
            db.save(block, shorter, {});
            require(db.receipt_suffix(id, 1) == list(rlp::encode(r.receipts[1])),
                    "stale receipt suffix");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(db.receipt_suffix(id, 1) == tail, "rolled-back receipt suffix");
    r.receipts.insert(r.receipts.begin(), bytes{0x81, 0x01});
    db.save(block, r, {});
    bool invalid = false;
    try {
        db.receipt_suffix(id, 1);
    } catch (const Invalid &) {
        invalid = true;
    }
    require(invalid, "noncanonical skipped receipt accepted");
    r.receipts[0] = bytes{0xc0};
    db.save(block, r, {});
    require(!db.receipt_suffix(id, 1) && db.receipts(id) == r.encoded_receipts(),
            "large suffix should use the full-row visitor");
    db.save(block, {}, {});
    require(!db.receipt_suffix(id, 1), "small receipt row entered incremental path");

    // Legacy history stores are WITHOUT ROWID and cannot use sqlite3_blob_open.
    auto path = (std::filesystem::temp_directory_path() / "eth-receipt-XXXXXX").string();
    const int fd = mkstemp(path.data());
    require(fd >= 0, "temporary receipt store");
    close(fd);
    struct Remove {
        const char *file;
        ~Remove() { unlink(file); }
    } cleanup{path.c_str()};
    {
        sqlite3 *conn = nullptr;
        const int rc = sqlite3_open(path.c_str(), &conn);
        std::unique_ptr<sqlite3, decltype(&sqlite3_close)> legacy(conn, sqlite3_close);
        const char *schema = "CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID";
        require(rc == SQLITE_OK && sqlite3_exec(conn, schema, nullptr, nullptr, nullptr) == SQLITE_OK,
                "legacy receipt schema");
    }
    Database legacy(path);
    r.receipts.erase(r.receipts.begin());
    legacy.save(block, r, {});
    const auto expected = r.encoded_receipts();
    require(!legacy.receipt_suffix(id, 1) &&
                legacy.visit_receipts(id, [&](View row) { return row == expected; }),
            "legacy receipt fallback");
}
void envelope_tests() {
    Block b{};
    Result r{};
    bytes txs, receipts;
    for (auto size : {1, 2, 55, 56, 255, 256, 65535, 65536}) {
        for (uint8_t tag : {2, 0x80, 0xc0}) {
            bytes item(size, 0x42);
            item.front() = tag;
            b.txs.push_back(item);
            r.receipts.push_back(item);
            txs += tag < 0xc0 ? rlp::encode(item) : item;
            receipts += tag < 0x80 ? rlp::encode(item) : item;
        }
        require(b.encode_body() == list(list(txs) + bytes{0xc0}), "transaction list encoding");
        require(b.encode().size() == b.encoded_size(), "transaction list size");
        require(r.encoded_receipts() == list(receipts), "receipt list encoding");
    }
    r.receipts.emplace_back();
    try {
        r.encoded_receipts();
    } catch (const Invalid &) {
        return;
    }
    throw Invalid("empty receipt accepted");
}
void receipt_view_tests() {
    Database db(":memory:");
    Block block{};
    const auto id = block.h.hash = digest(block.h.encode());
    bool missing = false;
    try {
        db.visit_receipts(id, [](View) { return true; });
    } catch (const Missing &) {
        missing = true;
    }
    require(missing, "missing receipt row was accepted");
    db.save(block, {}, {});
    const auto empty = db.receipts(id);
    require(empty == bytes{0xc0} && !db.visit_receipts(id, [](View) { return false; }),
            "receipt rejection ignored");
    // A failed conversion must release the borrowed row and must never
    // expose data from an aborted import to the next peer request.
    struct Abort {};
    Result result{};
    result.receipts.push_back(unhex("0x02c0"));
    const auto expected = result.encoded_receipts();
    bool aborted = false;
    try {
        db.import_group([&] {
            db.save(block, result, {});
            db.visit_receipts(id, [&](View raw) -> bool {
                require(raw == expected, "stale receipt in import");
                throw Abort{};
            });
        });
    } catch (const Abort &) {
        aborted = true;
    }
    require(aborted && db.visit_receipts(id, [&](View raw) { return raw == empty; }),
            "rolled back receipt still visible");
    db.save(block, result, {});
    require(db.visit_receipts(id, [&](View raw) { return raw == expected; }) &&
                db.receipts(id) == expected,
            "receipt access after failed conversion");
}
void receipt_checkpoint_tests() {
    // Compare every receipt against cumulative writes from the block's parent.
    Store store, reference;
    store.witness_only = true;
    World world(store, EMPTY_MPT_HASH), cumulative(reference, EMPTY_MPT_HASH);
    auto receipt = [&](const StateDiff &diff) {
        world.apply(diff);
        cumulative.apply(diff);
        auto root = world.checkpoint();
        require(root == cumulative.commit(), "intermediate receipt root");
        return root;
    };
    const Address account{};
    const bytes code{0xc0};
    Bytes32 slot{}, first{}, second{};
    first.bytes[31] = 1;
    second.bytes[31] = 2;
    StateDiff create;
    create.modified_accounts.push_back({account, 1, 10, code, {{slot, first}}});
    // Exceed the final-commit parallel storage threshold for witnesses.
    for (uint8_t i = 1; i <= 32; ++i) {
        Address other{};
        other.bytes[19] = i;
        create.modified_accounts.push_back({other, 0, 1, {}, {{slot, second}}});
    }
    auto initial = receipt(create);
    require(store.code_writes.contains(digest(code)), "checkpoint lost code marker");
    store.known = std::move(store.writes);
    store.writes.clear();
    require(world.checkpoint() == initial && store.writes.empty(), "checkpoint replayed prior edits");
    require(world.get_storage(account, slot) == first, "witness lost generated storage");

    StateDiff write;
    write.modified_accounts.push_back({account, 1, 10, {}, {{slot, second}}});
    auto overwritten = receipt(write);
    require(world.get_storage(account, slot) == second, "stale slot after receipt");
    write.modified_accounts.front().modified_storage.front().second = Bytes32{};
    receipt(write);
    auto cleared = world.get_account(account);
    require(cleared && !cleared->has_storage && world.get_storage(account, slot) == Bytes32{},
            "cleared storage after receipt");

    StateDiff remove;
    remove.deleted_accounts.push_back(account);
    receipt(remove);
    require(!world.get_account(account), "deleted account after receipt");
    StateDiff recreate;
    recreate.modified_accounts.push_back({account, 0, 7, {}, {}});
    receipt(recreate);
    require(world.get_account_code(account).empty() && world.get_storage(account, slot) == Bytes32{},
            "recreated account retained old state");
    // Keep one beneficiary hot while the other addresses cross the receipt
    // cache bound. Compare its view with a fresh lookup after each receipt.
    for (uint8_t i = 1; i <= 32; ++i) {
        Address other{};
        other.bytes[19] = i;
        require(world.get_storage(other, slot) == second, "receipt sibling storage");
        StateDiff delta;
        delta.modified_accounts.push_back({account, i, i, {}, {{slot, i % 2 ? first : Bytes32{}}}});
        auto root = receipt(delta);
        World reopened(store, root);
        auto live = world.get_account(account), disk = reopened.get_account(account);
        require(live && disk && live->nonce == disk->nonce && live->balance == disk->balance &&
                    live->code_hash == disk->code_hash && live->has_storage == disk->has_storage &&
                    world.get_storage(account, slot) == reopened.get_storage(account, slot),
                "cached account differs from reopened receipt");
        reopened.check();
        world.check();
    }
    StateDiff reward;
    reward.modified_accounts.push_back({account, 0, 12, {}, {}});
    world.apply(reward);
    cumulative.apply(reward);
    require(world.commit() == cumulative.commit(), "reward after receipt checkpoints");
    World previous(store, overwritten);
    require(previous.get_storage(account, slot) == second && previous.get_account_code(account) == code,
            "earlier receipt state lost");
    previous.check();
}
void retained_payload_tests() {
    Node::SingleReply body, envelope;
    Json expected;
    {
        auto genesis = Json::parse(R"({"config":{"chainId":31337,"londonBlock":0,
            "terminalTotalDifficulty":0},"gasLimit":"0x1c9c380","alloc":{}})");
        Node node(":memory:", genesis, 1);
        auto origin = node.request("eth_getBlockByNumber", Json::array({"latest", false})).at("hash");
        auto zero = hex_data(Hash{});
        Json state = {{"headBlockHash", origin}, {"safeBlockHash", zero}, {"finalizedBlockHash", zero}};
        auto build = [&](uint64_t time) {
            Json attrs = {{"timestamp", qty(time)},
                          {"prevRandao", zero},
                          {"suggestedFeeRecipient", hex_data(Address{})}};
            return node.request("engine_forkchoiceUpdatedV1", Json::array({state, attrs})).at("payloadId");
        };
        auto args = Json::array({build(1)});
        expected = node.request("engine_getPayloadV2", args);
        require(node.request("engine_getPayloadV1", args, false, &body).is_null() &&
                    node.request("engine_getPayloadV2", args, false, &envelope).is_null() &&
                    body.payload && envelope.payload &&
                    body.payload.get() == &envelope.payload->at("executionPayload"),
                "Paris single replies must share the frozen proposal");
        for (uint64_t i = 2; i <= 10; ++i)
            build(i);
        try {
            node.request("engine_getPayloadV2", args);
            throw Invalid("retained reply revived an evicted payload ID");
        } catch (const RpcError &e) {
            require(e.code == -38001, "expected an unknown payload after eviction");
        }
    }
    require(*envelope.payload == expected, "evicted response changed before serialization");
    envelope.payload.reset();
    require(*body.payload == expected.at("executionPayload"), "V1 body lost its owning envelope");
}
void payload_root_tests() {
    // Only the decoder can bind an Engine body. Neither a mutable Block
    // nor a moved-from payload may convey previously verified roots.
    static_assert(!std::is_constructible_v<EnginePayload, Block>);
    static_assert(!std::is_move_constructible_v<EnginePayload>);
    static_assert(std::is_same_v<decltype(std::declval<EnginePayload &>().block()), const Block &>);
    Chain chain;
    chain.shanghai = 0;
    Header parent{};
    parent.gas_limit = 30000000;
    parent.state_root = EMPTY_MPT_HASH;
    Block built{};
    auto &h = built.h;
    h.gas_limit = parent.gas_limit;
    h.timestamp = h.number = 1;
    h.rev = Revision::SHANGHAI;
    h.withdrawals.push_back({0, 0, {}, 1});
    History history;
    Store store;
    execute(store, history, parent, built, chain, 1, true);
    auto input = h.json();
    input["blockHash"] = input.at("hash");
    input["blockNumber"] = input.at("number");
    input["prevRandao"] = input.at("mixHash");
    input["feeRecipient"] = input.at("miner");
    input["transactions"] = Json::array();
    input["withdrawals"] = Json::array({Json{{"index", "0x0"},
                                             {"validatorIndex", "0x0"},
                                             {"address", hex_data(Address{})},
                                             {"amount", "0x1"}}});
    EnginePayload decoded(Json::array({input}), chain, 2);
    decoded.execute(store, history, parent, chain, 1);
    auto reject = [&](Block copy, std::string_view reason) {
        require(!EnginePayload::owns(&decoded, copy), "body commitment leaked to a copy");
        try {
            execute(store, history, parent, copy, chain, 1);
        } catch (const Invalid &e) {
            require(std::string_view{e.what()}.starts_with(reason), "unexpected validation error");
            return;
        }
        throw Invalid("modified body accepted");
    };
    auto edited = decoded.block();
    edited.txs.push_back(bytes{0xc0});
    reject(edited, "transactions root");
    edited = decoded.block();
    edited.h.withdrawals[0].amount_in_gwei++;
    reject(edited, "withdrawals root");
}
void history_tests() {
    auto hash_at = [](int64_t height) { return digest(rlp::encode(uint64_t(height))); };
    History history;
    history.hashes[257] = hash_at(257);
    history.oldest = 257;
    int loads = 0;
    history.parent_of = [&](const Hash &h, int64_t n) {
        require(h == hash_at(n), "wrong branch");
        ++loads;
        return hash_at(n - 1);
    };
    require(history.get_block_hash(257) == hash_at(257) && loads == 0, "unnecessary parent read");
    require(history.get_block_hash(250) == hash_at(250) && loads == 7, "ancestor walk");
    require(history.get_block_hash(252) == hash_at(252) && loads == 7, "ancestor reread");
    require(history.get_block_hash(2) == hash_at(2) && loads == 255, "256-block boundary");
    history.check();
    require(history.get_block_hash(1) == Hash{} && loads == 255, "history bound");
    try {
        history.check();
        throw Invalid("missing ancestor accepted");
    } catch (const Missing &) {
    }
    History broken;
    broken.hashes[1] = hash_at(1);
    broken.oldest = 1;
    broken.parent_of = [](const Hash &, int64_t) -> Hash { throw Missing("database read failed"); };
    require(broken.get_block_hash(0) == Hash{}, "failed read");
    try {
        broken.check();
        throw Invalid("database error ignored");
    } catch (const Missing &) {
    }
}
void analysis_tests() {
    AnalysisCache cache;
    require(!cache.get({}) && !cache.get(bytes(AnalysisCache::max_size + 1, 0)),
            "unbounded code cache");
    bytes body(512, 0);
    body[2] = 0x5b;
    auto first = cache.get(body);
    require(first && first->check_jumpdest(2), "missing jump destination");
    require(cache.get(bytes(body)) == first, "identical code was rescanned");
    // Force equal lengths and identical selector bytes while hiding a JUMPDEST in PUSH1.
    body[1] = 0x60;
    auto second = cache.get(body);
    require(second != first && !second->check_jumpdest(2), "stale code used for a different program");
    for (uint8_t n = 1; n <= 8; ++n) {
        body[3] = n;
        cache.get(body);
    }
    require(first->check_jumpdest(2) && first->code()[1] == 0, "evicted live caller was overwritten");
    require(cache.get(first->code()) != first, "least recently used entry was not evicted");
}
void header_encoding_tests() {
    Header h{};
    uint8_t seed = 0;
    auto fill = [&](auto &x) {
        for (auto &byte : x.bytes)
            byte = ++seed;
    };
    fill(h.parent_hash);
    fill(h.ommers_hash);
    fill(h.coinbase);
    fill(h.state_root);
    fill(h.tx_root);
    fill(h.receipt_root);
    fill(h.bloom);
    fill(h.prev_randao);
    fill(h.withdrawal_root);
    fill(h.parent_beacon_block_root);
    fill(h.requests);
    fill(h.bal);
    h.number = 127;
    h.timestamp = -1;
    h.gas_limit = 30000000;
    h.gas_used = 128;
    h.base_fee = 256;
    h.blob_gas_used = 131072;
    h.excess_blob_gas = 0;
    h.slot_number = UINT64_MAX;
    auto check = [&] {
        bytes fields;
        auto put = [&](const auto &...x) { ((fields += rlp::encode(x)), ...); };
        put(h.parent_hash, h.ommers_hash, h.coinbase, h.state_root, h.tx_root, h.receipt_root,
            View(h.bloom), h.difficulty, h.number, h.gas_limit, h.gas_used, h.timestamp,
            h.extra_data, h.prev_randao, h.nonce);
        if (h.rev >= Revision::LONDON)
            put(h.base_fee);
        if (h.rev >= Revision::SHANGHAI)
            put(h.withdrawal_root);
        if (h.rev >= Revision::CANCUN)
            put(*h.blob_gas_used, *h.excess_blob_gas, h.parent_beacon_block_root);
        if (h.rev >= Revision::PRAGUE)
            put(h.requests);
        if (h.rev >= Revision::AMSTERDAM) {
            put(h.bal);
            if (!h.pre_slot_header)
                put(*h.slot_number);
        }
        require(h.encode() == list(fields), "header field encoding changed");
    };
    for (auto rev : {Revision::FRONTIER, Revision::LONDON, Revision::SHANGHAI, Revision::CANCUN,
                     Revision::PRAGUE, Revision::AMSTERDAM}) {
        h.rev = rev;
        check();
    }
    h.pre_slot_header = true;
    h.extra_data = bytes(32, 0x42);
    check();
    // Header encoding also serves negative fixtures with an oversized field.
    h.extra_data = bytes(65536, 0x42);
    check();
}
void block_size_tests() {
    // As in Geth TestBlockSize, compare the counter to actual RLP bytes,
    // including prefix transitions for the transaction and the nested lists.
    Block b{};
    auto check = [&] {
        auto raw = b.encode();
        require(b.encoded_size() == raw.size(), "block size differs from RLP");
        // Compare with the nested-list representation, independently
        // framing the transactions, ommers and optional withdrawals.
        bytes txs, ommers;
        for (const auto &tx : b.txs)
            txs += tx.front() < 0xc0 ? rlp::encode(tx) : tx;
        for (const auto &uncle : b.uncles)
            ommers += uncle.encode();
        auto body = list(txs) + list(ommers);
        if (b.h.rev >= Revision::SHANGHAI)
            body += rlp::encode(b.h.withdrawals);
        require(raw == list(b.h.encode() + body), "block packet differs from nested RLP");
        require(b.encode_body() == list(body), "peer packet differs from nested RLP");
        // A reply can contain several bodies. Rebuild only the current block.
        const bytes next{0xc2, 0xc0, 0xc0};
        const auto packet = list(body) + next;
        View remaining{packet};
        require(wire::join_block_body(b.h, remaining) == raw && remaining == next,
                "downloaded block or remaining bodies differ from wire RLP");
        auto fields = single_list(raw);
        require(take(fields).raw == b.h.encode(), "block header differs from RLP");
        require(b.encode_body() == list(bytes{fields}), "peer body differs from block RLP");
    };
    check();
    b.h.rev = Revision::FRONTIER;
    b.uncles.resize(2);
    b.uncles[0].rev = Revision::FRONTIER;
    b.uncles[1].extra_data.resize(32);
    check();
    b.uncles.clear();
    b.h.rev = Revision::SHANGHAI;
    check();
    for (uint64_t x : {uint64_t{0}, uint64_t{127}, uint64_t{128}, uint64_t{256}, UINT64_MAX}) {
        b.h.withdrawals.push_back({x, x, {}, x});
        check();
    }
    b.h.rev = Revision::AMSTERDAM;
    b.h.slot_number = b.h.blob_gas_used = b.h.excess_blob_gas = 0;
    for (size_t len : {1, 2, 53, 54, 55, 56, 57, 253, 254, 255, 256, 257, 65532, 65535, 65536}) {
        b.txs = {bytes(len, 2)};
        check();
        b.txs.push_back(list(bytes(len, 0x80)));
        check();
    }
    b.h.pre_slot_header = true;
    b.txs = {{0x00}, {0x7f}, {0x80}, {0xbf}, {0xc0}};
    check();
    b.txs = {{}};
    try {
        b.encoded_size();
        throw Invalid("empty envelope counted");
    } catch (const Invalid &e) {
        require(std::string_view(e.what()) == "empty transaction", "empty envelope check");
    }
}

void osaka_size_limit_tests() {
    // Probe the Engine decoder on both sides of the inclusive EIP-7934
    // limit. The synthetic envelope only tests sizing, before execution.
    Chain chain;
    chain.shanghai = chain.cancun = chain.prague = chain.osaka = 0;
    Block b{};
    auto &h = b.h;
    h.rev = Revision::OSAKA;
    h.blob_gas_used = h.excess_blob_gas = 0;
    h.withdrawal_root = EMPTY_MPT_HASH;
    h.requests = calculate_requests_hash({});
    constexpr size_t limit = 8 * 1024 * 1024;
    auto &tx = b.txs.emplace_back(limit - 4096, 2);
    const auto overhead = b.encode().size() - tx.size();
    for (const auto size : {limit - 1, limit, limit + 1}) {
        tx.resize(size - overhead);
        h.tx_root = ordered_root(b.txs);
        h.hash = digest(h.encode());
        require(b.encode().size() == size && b.encoded_size() == size, "Osaka RLP length");
        const auto raw = b.encode();
        try {
            auto fields = Block::checked_body_fields(raw, chain, h.hash);
            require(size <= limit && list(bytes{fields}) == b.encode_body(), "wrong Osaka body");
        } catch (const Invalid &e) {
            require(size > limit && std::string_view(e.what()) == "block too large",
                    "wrong Osaka peer rejection");
        }
        auto input = h.json();
        input["blockHash"] = input.at("hash");
        input["blockNumber"] = input.at("number");
        input["prevRandao"] = input.at("mixHash");
        input["feeRecipient"] = input.at("miner");
        input["withdrawals"] = Json::array();
        auto params = Json::array({input, Json::array(), hex_data(Hash{}), Json::array()});
        params[0]["transactions"] = Json::array();
        params[0]["transactions"].push_back(hex_data(tx));
        try {
            Block::payload(params, chain, 4, true);
            require(size <= limit, "oversized block accepted");
        } catch (const Invalid &e) {
            require(size > limit && std::string_view(e.what()) == "block too large",
                    "wrong Osaka rejection");
        }
    }
}
void ordered_tests() {
    require(ordered_root({bytes{}}) == EMPTY_MPT_HASH, "empty singleton");
    // The only key is RLP(0) = 0x80. Its compact leaf path is 0x2080.
    const bytes path{0x20, 0x80};
    for (auto &value : {bytes{0x01}, bytes{0x80}, bytes(56, 0x5a), bytes(4096, 0xee)})
        require(ordered_root({value}) == digest(list(rlp::encode(path) + rlp::encode(value))),
                "singleton transaction root");
    std::mt19937 rng(2929);
    for (size_t size : {0, 1, 2, 15, 16, 17, 63, 127, 128, 129, 130, 255, 256, 257, 1024, 4097}) {
        std::vector<bytes> items;
        std::vector<Edit> edits;
        for (size_t i = 0; i < size; ++i) {
            items.emplace_back(1 + rng() % 65, uint8_t(rng()));
            edits.push_back({nibbles(rlp::encode(i)), items.back()});
        }
        Store reference;
        require(ordered_root(items) == update(reference, EMPTY_MPT_HASH, edits), "ordered root");
        edits.clear();
        for (size_t i = 0; i < size; ++i) {
            if (i % 3 == 0)
                items[i].clear();
            else
                edits.push_back({nibbles(rlp::encode(i)), items[i]});
        }
        require(ordered_root(items) == update(reference, EMPTY_MPT_HASH, edits),
                "ordered root with empty entries");
    }
    // Alternate short embedded children, 32-byte hashed children and long
    // RLP strings. Reuse the same encoding buffer across index boundaries.
    std::vector<bytes> sparse(65537);
    std::vector<Edit> leaves;
    auto add = [&](size_t index, size_t length, uint8_t value) {
        sparse[index] = bytes(length, value);
        leaves.push_back({nibbles(rlp::encode(index)), sparse[index]});
    };
    add(0, 1, 0x80);
    add(1, 28, 0x01);
    add(2, 29, 0x02);
    add(3, 1, 0x7f);
    add(127, 55, 0x03);
    add(128, 56, 0x04);
    add(255, 255, 0x05);
    add(256, 256, 0x06);
    add(65535, 65536, 0x07);
    add(65536, 1, 0);
    Store reference;
    require(ordered_root(sparse) == update(reference, EMPTY_MPT_HASH, leaves),
            "ordered root at RLP and embedding boundaries");
}
void parallel_trie_tests() {
    // Build a full root with 16 independently hashed subtries. Exercise
    // replacement, inlining, unary collapse and total deletion.
    Store seed;
    std::vector<Edit> items;
    for (unsigned i = 0; i < 256; ++i)
        items.push_back({nibbles(bytes{uint8_t(i)}), bytes(64, uint8_t(i))});
    auto parent = update(seed, EMPTY_MPT_HASH, items);
    require(seed.get(parent).size() == 532, "expected full branch");
    seed.known = std::move(seed.writes);
    seed.writes.clear();
    seed.witness_only = true;
    for (unsigned keep : {240, 32, 16, 1, 0}) {
        auto edits = items;
        for (size_t i = 0; i < edits.size(); ++i)
            edits[i].value = (keep == 32 ? i % 8 == 0 : i < keep) ? bytes(1, uint8_t(i)) : bytes{};
        Store serial = seed, split = seed;
        auto expected = update(serial, parent, edits);
        require(update(split, parent, edits, 6) == expected && split.writes == serial.writes,
                "parallel trie root or generated nodes");
    }
    auto missing = fixed<Hash>(View{seed.get(parent)}.substr(4 + 11 * 33, 32));
    require(seed.known.erase(missing) == 1, "test subtree missing");
    try {
        update(seed, parent, items, 6);
        throw Invalid("accepted missing parallel subtree");
    } catch (const Missing &) {
        require(seed.writes.empty(), "published incomplete parallel result");
    }
}
void raw_trie_tests() {
    Store s;
    auto apply = [&](const Hash &root, std::vector<Edit> edits) { return update_raw(s, root, edits); };

    // The odd flag occupies a nibble that must not participate in path matching.
    for (size_t length = 0; length <= 64; ++length) {
        bytes key(length, 0);
        for (size_t i = 0; i < length; ++i)
            key[i] = uint8_t((length + i) % 16);
        const bytes value{0x83};
        const auto id = apply(EMPTY_MPT_HASH, {{key, value}});
        std::vector<bytes> proof;
        require(lookup(s, id, key) == value && lookup_raw(s, id, key, &proof) == value &&
                    proof.size() == 1 && digest(proof.front()) == id,
                "compact leaf lookup");
        if (!key.empty()) {
            auto sibling = key;
            sibling.back() ^= 1;
            require(lookup(s, id, sibling).empty() && lookup_raw(s, id, View{key}.substr(0, length - 1)).empty(),
                    "compact leaf mismatch");
            const auto split = apply(id, {{sibling, {0x40}}});
            require(lookup(s, split, key) == value && lookup_raw(s, split, sibling) == bytes{0x40},
                    "compact extension lookup");
        }
    }

    // ethereum/tests TrieTests/trietest.json, branch-value-update.
    const bytes abc{'a', 'b', 'c'}, abcd{'a', 'b', 'c', 'd'};
    const Edit short_key{nibbles(abc), abc}, long_key{nibbles(abcd), abcd};
    auto root = apply(EMPTY_MPT_HASH, {{short_key.path, {'1', '2', '3'}}});
    root = apply(root, {long_key});
    root = apply(root, {short_key});
    auto leaf = apply(EMPTY_MPT_HASH, {long_key});
    require(root == 0x7a320748f780ad9ad5b0837302075ce0eeba6c26e3d8562c67ccc0f1b273298a_hash &&
                apply(EMPTY_MPT_HASH, {long_key, short_key}) == root &&
                apply(leaf, {short_key}) == root,
            "raw trie prefix root");
    require(lookup_raw(s, root, short_key.path) == abc && lookup_raw(s, root, long_key.path) == abcd &&
                lookup_raw(s, root, bytes{6, 1}).empty(),
            "raw trie prefix lookup");
    require(apply(root, {{short_key.path, {}}}) == leaf &&
                apply(root, {{long_key.path, {}}}) == apply(EMPTY_MPT_HASH, {short_key}),
            "collapse valued branch under extension");

    // A literal zero at the root has the same encoded length as an empty
    // terminal. The 532-byte full branch shortcut must distinguish the two.
    const Edit zero{{}, {0}};
    auto single = apply(EMPTY_MPT_HASH, {zero});
    require(single == digest(unhex("c22000")), "empty path leaf");
    std::vector<Edit> children;
    for (uint8_t i = 0; i < 16; ++i)
        children.push_back({bytes(64, i), bytes(48, i)});
    auto full = apply(EMPTY_MPT_HASH, children);
    auto valued = apply(full, {zero});
    require(next_raw(s, full, {}) == children.front().path &&
                previous_raw(s, full, children.back().path) == children[14].path &&
                !previous_raw(s, full, children.front().path) &&
                previous_raw(s, valued, children.front().path) == bytes{},
            "full branch neighbors");
    require(full == update(s, EMPTY_MPT_HASH, children) && lookup_raw(s, full, {}).empty() &&
                valued == apply(single, children) && apply(valued, {{{}, {}}}) == full,
            "full branch terminal insertion and deletion");
    Store sparse;
    sparse.known.emplace(valued, s.get(valued));
    std::vector<bytes> proof;
    require(lookup_raw(sparse, valued, {}, &proof) == zero.value && proof.size() == 1 &&
                proof.front() == s.get(valued),
            "root terminal proof");
    for (auto &child : children) {
        require(lookup_raw(s, valued, child.path) == child.value, "valued branch child");
        child.value.clear();
    }
    require(apply(valued, children) == single && apply(full, children) == EMPTY_MPT_HASH,
            "full branch collapse");

    auto rejects = [](auto operation) {
        try {
            operation();
        } catch (const Invalid &) {
            return true;
        }
        return false;
    };
    require(rejects([&] { lookup(s, valued, children.front().path); }) &&
                rejects([&] { update(s, valued, children); }),
            "prefix-free trie accepted a valued branch");
    for (const auto &bad : {bytes{16}, bytes(65, 0)})
        require(rejects([&] { lookup_raw(s, full, bad); }) &&
                    rejects([&] { previous_raw(s, full, bad); }) &&
                    rejects([&] { next_raw(s, EMPTY_MPT_HASH, bad); }) &&
                    rejects([&] { apply(EMPTY_MPT_HASH, {{bad, {1}}}); }),
                "invalid raw path accepted");
    auto malformed = s.get(valued);
    malformed.back() = 0xc0;
    require(rejects([&] { lookup_raw(s, s.save(malformed), {}); }), "list used as branch value");
}
void raw_neighbor_tests() {
    Store s;
    auto root = EMPTY_MPT_HASH;
    std::set<bytes> model;
    const std::vector<bytes> probes{{},        {0},       {0, 0},       {3},
                                    {3, 1},    {3, 1, 4}, {3, 1, 4, 5}, {3, 1, 4, 8},
                                    {3, 1, 5}, {9, 2},    {15},         bytes(64, 15)};
    auto check = [&](std::vector<Edit> edits) {
        for (const auto &e : edits) {
            if (e.value.empty())
                model.erase(e.path);
            else
                model.insert(e.path);
        }
        root = update_raw(s, root, edits);
        auto probe = [&](const bytes &path) {
            auto lo = model.lower_bound(path), hi = model.upper_bound(path);
            auto previous = previous_raw(s, root, path), next = next_raw(s, root, path);
            require(lo == model.begin() ? !previous : previous == *std::prev(lo), "raw predecessor");
            require(hi == model.end() ? !next : next == *hi, "raw successor");
        };
        for (const auto &key : probes)
            probe(key);
        for (uint8_t a = 0; a < 16; ++a)
            for (uint8_t b = 0; b < 16; ++b)
                probe({a, b});
    };
    check({});
    check({{{}, {0}}});
    check({{{0}, {1}},
           {{3}, {2}},
           {{3, 1, 4, 5}, {3}},
           {{3, 1, 4, 8}, {4}},
           {{9, 2}, {5}},
           {bytes(64, 15), {6}}});
    check({{{}, {}}, {{3}, {}}, {{3, 1, 4, 8}, {}}, {bytes(64, 15), {}}});

    // Only the middle leaf is available. The higher sibling beginning with
    // 14 cannot precede its prefix, so even that query needs no sibling read.
    const bytes middle{7, 7};
    std::vector<Edit> leaves{{{1, 1}, bytes(48, 1)}, {middle, bytes(48, 2)}, {{14, 14}, bytes(48, 3)}};
    root = update_raw(s, EMPTY_MPT_HASH, leaves);
    std::vector<bytes> proof;
    lookup_raw(s, root, middle, &proof);
    Store sparse;
    for (const auto &node : proof)
        sparse.save(node);
    require(proof.size() == 2 && next_raw(sparse, root, bytes{4}) == middle &&
                previous_raw(sparse, root, bytes{14}) == middle,
            "raw neighbor required unrelated subtrees");
    try {
        next_raw(sparse, root, middle);
        throw Invalid("missing successor witness treated as end of trie");
    } catch (const Missing &) {
    }

    // The root extension alone rules out whole ranges on either side.
    leaves = {{{9, 3, 0}, bytes(48, 1)}, {{9, 3, 4}, bytes(48, 2)}};
    root = update_raw(s, EMPTY_MPT_HASH, leaves);
    sparse.save(s.get(root));
    require(!previous_raw(sparse, root, bytes{9, 2}) && !previous_raw(sparse, root, bytes{9, 3}) &&
                !next_raw(sparse, root, bytes{9, 4}),
            "raw neighbor crossed disjoint extension");
}
void full_branch_edits() {
    // Two full branch levels. The general raw-key algorithm is an independent
    // reference for these equal-length paths, including the exact saved objects.
    Store seed;
    std::vector<Edit> leaves;
    for (unsigned i = 0; i < 256; ++i)
        leaves.push_back({nibbles(bytes{uint8_t(i)}), bytes(64, uint8_t(i))});
    const auto root = update(seed, EMPTY_MPT_HASH, leaves);
    require(mpt::full_branch(seed.get(root)), "expected full branch");
    auto compare = [&](std::vector<Edit> edits) {
        Store actual, control;
        actual.base = control.base = &seed;
        auto expected = update_raw(control, root, edits);
        require(update(actual, root, edits) == expected && actual.writes == control.writes,
                "full branch edit differs from general path");
    };
    for (unsigned i = 0; i < 16; ++i) {
        std::vector<Edit> edits;
        for (unsigned j = 0; j < 16; ++j) {
            const auto &path = leaves[16 * i + j].path;
            edits.push_back({path, {}});
            compare(edits); // Include transitions to a single child and an empty branch.
            for (size_t n : {1, 28, 29, 30, 32, 97})
                compare({{path, bytes(n, 0x42)}});
        }
        edits.resize(14);
        for (size_t k = 0; k < edits.size(); ++k)
            edits[k].value = bytes(k % 3 ? 3 : 80, 0x84);
        compare(edits);
    }
    Store sparse;
    sparse.known.emplace(root, seed.get(root));
    std::vector<Edit> edits{leaves.front()};
    try {
        update(sparse, root, edits);
        throw Invalid("accepted missing subtree on full branch");
    } catch (const Missing &) {
        require(sparse.writes.empty(), "published incomplete full branch");
    }
}
void trie_tests() {
    full_branch_edits();
    for (auto path : {bytes{0x10}, bytes(33, 0x11)}) {
        auto raw = list(rlp::encode(path) + mpt::nil);
        auto visit = [](const Hash &, mpt::Role, bytes &) -> std::optional<View> {
            return {};
        };
        try {
            mpt::walk_node(raw, mpt::Role::Storage, 0, visit);
        } catch (const Invalid &) {
            continue;
        }
        throw Invalid("accepted empty extension child");
    }
    for (bool leaf : {false, true}) {
        for (size_t length = leaf ? 0 : 1; length <= 64; ++length) {
            bytes compact(1 + length / 2, 0xab);
            compact.front() = (leaf ? 0x20 : 0) | (length % 2 ? 0x1a : 0);
            auto raw = list(rlp::encode(compact) + rlp::encode(bytes(32, 1)));
            mpt::ParsedNode<false, false> walk(raw);
            mpt::TrieNode full(raw);
            require(walk.leaf == leaf && walk.path == length && walk.path == full.path.size() &&
                        walk.tail == full.tail,
                    "compact path depth");
            if (leaf) {
                // Cover both parities and the single-byte flag case. The
                // expected RLP above does not use the trie encoder.
                Store store;
                std::vector<Edit> edits{{full.path, bytes(32, 1)}};
                const auto root = update(store, EMPTY_MPT_HASH, edits);
                require(root == digest(raw) && store.get(root) == raw, "compact leaf encoding");
            }
        }
    }
    for (auto compact : {bytes{0}, bytes{0x21}, bytes{0x40}, bytes(34, 0x20)}) {
        auto raw = list(rlp::encode(compact) + bytes{0x80});
        try {
            (void)mpt::ParsedNode<false, false>(raw);
        } catch (const Invalid &) {
            continue;
        }
        throw Invalid("accepted malformed compact path");
    }
    require(ordered_root({}) == EMPTY_MPT_HASH, "empty trie");
    // ethereum/tests TrieTests/trietest_secureTrie.json, emptyValues.
    Store s;
    Hash h = EMPTY_MPT_HASH;
    for (auto [key, value] :
         std::initializer_list<std::pair<std::string, std::string>>{{"do", "verb"},
                                                                    {"ether", "wookiedoo"},
                                                                    {"horse", "stallion"},
                                                                    {"shaman", "horse"},
                                                                    {"doge", "coin"},
                                                                    {"ether", ""},
                                                                    {"dog", "puppy"},
                                                                    {"shaman", ""}}) {
        std::vector<Edit> edits{
            {path_of(digest(bytes(key.begin(), key.end()))), bytes(value.begin(), value.end())}};
        h = update(s, h, edits);
    }
    require(h == 0x29b235a58c3c25ab83010c327d5932bcf05324b7d6b1185e650798034783ca9d_hash,
            "secure trie root");

    // An extension proves non-membership without exposing the branch it points to.
    std::vector<Edit> leaves{{{9, 3}, bytes(45, 1)}, {{9, 4}, bytes(44, 2)}};
    auto full = update(s, EMPTY_MPT_HASH, leaves);
    Store sparse;
    sparse.known.emplace(full, s.get(full));
    std::vector<Edit> erase{{{2, 3}, {}}};
    require(update(sparse, full, erase) == full, "deletion outside extension changed root");
    try {
        lookup(sparse, full, leaves[0].path);
        throw Invalid("missing proof accepted");
    } catch (const Missing &) {
    }
    // Many edits in one branch, then delete down to a single leaf. Check old roots as well.
    std::mt19937 rng(571);
    std::map<bytes, bytes> model;
    h = EMPTY_MPT_HASH;
    for (unsigned round = 0; round < 90; ++round) {
        std::map<bytes, bytes> batch;
        for (unsigned i = 0; i < 32; ++i) {
            auto k = nibbles(bytes{0, uint8_t(rng() % 4), uint8_t(rng() % 32)});
            batch[k] = bytes(rng() % 3 ? 1 + rng() % 65 : 0, uint8_t(rng()));
        }
        std::vector<Edit> edits, all;
        auto previous = h;
        for (auto &[k, v] : batch)
            edits.push_back({k, v});
        h = update(s, previous, edits);
        for (auto &[k, v] : batch) {
            require(lookup(s, previous, k) == model[k], "old root mutated");
            require(lookup(s, h, k) == v, "value mismatch");
            model[k] = v;
        }
        for (auto &[k, v] : model)
            if (!v.empty())
                all.push_back({k, v});
        Store rebuilt;
        require(h == update(rebuilt, EMPTY_MPT_HASH, all), "batch root");
    }
}
void hex_tests() {
    std::mt19937 rng(221);
    for (size_t len = 0; len < 130; ++len) {
        bytes d(len, 0);
        for (auto &byte : d)
            byte = uint8_t(rng());
        auto text = hex_data(d);
        for (size_t i = 2; i < text.size(); ++i)
            if (text[i] >= 'a' && (rng() & 1))
                text[i] -= 32;
        require(unhex(text) == d, "mixed-case hex roundtrip");
    }
    for (int c = 0; c < 256; ++c) {
        bool valid = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
        for (int offset : {0, 17, 31, 32, 63, 65}) {
            std::string text(66, 'a');
            text[offset] = char(c);
            bool accepted = true;
            try {
                unhex(text);
            } catch (const Invalid &) {
                accepted = false;
            }
            require(accepted == valid, "hex classification");
        }
    }
}
void history_sender_tests() {
    // The two EIP-155 LOG_CALLS in engine.py differ only in signature.
    const auto fields = unhex("0xf86580847735940082ea6094") + bytes(20, 0x0c) + unhex("0x808082f4f6");
    const auto first = fields + unhex(
        "0xa05fd10d6cc67d6be307e59a9a780e6bbbf05f5636195bc2a9df227a47a6062518"
        "a07736fd705ab24b5a096d812457cc1e31a47b6ce70f376a502a4b2c32f4350623");
    const auto second = fields + unhex(
        "0xa0d2ef0c11f42f49cd0e37178ac6a244cd87cf020f52f90d2e268e63c1f38be545"
        "a0304b82b3094ffbde8e1b7862d1c07a4d569fd08d5632961149adab0fd49498d0");
    Block block{};
    block.h.rev = Revision::SPURIOUS_DRAGON;
    block.txs = {first};
    const HistorySenders senders(block);
    require(hex_data(senders.recover(0, first, block.h.rev)) ==
                "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf",
            "wrong prepared sender");
    block.txs.front() = second;
    for (size_t i : {0, 1})
        require(hex_data(senders.recover(i, block.txs.front(), block.h.rev)) ==
                    "0x2b5ad5c4795c026514f8317c7a215e218dccd6cf",
                "wrong sender after envelope or index change");
    auto rejected = [&](View raw, Revision rev, const char *reason) {
        try {
            senders.recover(0, raw, rev);
            throw Invalid("accepted invalid history signature");
        } catch (const Invalid &e) {
            require(std::string_view(e.what()) == reason, "wrong history sender rejection");
        }
    };
    rejected(first, Revision::HOMESTEAD, "premature EIP-155 transaction");
    auto damaged = first;
    std::fill(damaged.end() - 32, damaged.end(), 0xff);
    rejected(damaged, block.h.rev, "high s");
}

void import_cache_tests() {
    constexpr uint64_t entries = 42000;
    ImportCache group;
    Store first;
    for (uint64_t i = 0; i < entries; ++i)
        first.save(rlp::encode(i));
    group.remember(first);
    Store second;
    group.attach(second);
    require(second.base->known.size() == entries, "stopped caching small objects with room left");
    for (uint64_t i = 0; i < entries; ++i) {
        auto data = rlp::encode(i);
        require(second.get(digest(data)) == data, "cached object changed");
    }
    // The extra entries alone cost over 1 MiB. Skip an oversized
    // object without losing a smaller one or duplicating a prior key.
    const auto key = second.save(rlp::encode(uint64_t{42}));
    auto large = second.save(bytes(15 << 20, 0xab));
    auto small = second.save(bytes(32, 0xcd));
    group.remember(second);
    Store third;
    group.attach(third);
    require(third.base->known.size() == entries + 1 && !third.base->known.contains(large) &&
                third.get(key) == rlp::encode(uint64_t{42}) && third.get(small) == bytes(32, 0xcd),
            "verified object cache budget");
    ImportCache next_group;
    Store fresh;
    next_group.attach(fresh);
    require(fresh.base->known.empty(), "import cache crossed a transaction boundary");
}
void archive_write_batch(uint64_t count) {
    Database db(":memory:");
    db.historical_archive = true;
    const bytes code{0xc0, 1}, later{0xc1, 2};
    const auto key = digest(code), other = digest(later);
    struct Abort {};
    auto attempt = [&](bool abort) {
        db.import_group([&] {
            ImportCache group;
            Store small;
            for (uint64_t i = 0; i < 30; ++i)
                small.save(rlp::encode(i));
            small.save_code(code);
            group.stage_history(small, false);
            require(small.writes.contains(key) && small.code_writes.contains(key),
                    "small batch should be saved immediately");
            Store first;
            group.attach(first);
            for (uint64_t i = 0; i < count; ++i)
                first.save(rlp::encode(i));
            first.save_code(code);
            Block block{};
            block.h.number = 1;
            block.h.hash = digest(block.h.encode());
            group.stage_history(first, false);
            require(first.writes.empty() && first.code_writes.empty(), "unstaged archive writes");
            db.save(block, {}, first);
            group.remember(first);
            require(!db.bytecode(key), "staged code already visible");
            auto second = db.state();
            group.attach(second);
            require(second.get(key) == code, "lost staged code");
            second.save_code(code);
            second.save_code(later);
            group.stage_history(second, false);
            group.remember(second);
            auto last = db.state();
            group.attach(last);
            require(last.get(other) == later, "lost later code");
            last.save_code(code);
            group.stage_history(last, true);
            require(last.writes.size() == count + 2 && last.code_writes.size() == 2 &&
                        last.base->writes.empty() && last.base->code_writes.empty(),
                    "archive write batch not drained");
            block.h.parent_hash = block.h.hash;
            block.h.number = 2;
            block.h.hash = digest(block.h.encode());
            db.save(block, {}, last);
            if (abort)
                throw Abort{};
        });
    };
    try {
        attempt(true);
        throw Invalid("expected archive rollback");
    } catch (const Abort &) {
    }
    require(!db.bytecode(key) && !db.bytecode(other), "archive writes survived rollback");
    attempt(false);
    require(db.bytecode(key) == code && db.bytecode(other) == later, "missing archive code markers");
    auto fresh = db.state();
    for (uint64_t i = 0; i < count; ++i) {
        auto value = rlp::encode(i);
        require(fresh.get(digest(value)) == value, "missing staged archive object");
    }
}
void archive_write_tests() {
    archive_write_batch(31); // One code marker plus 31 objects reaches the staging threshold.
    archive_write_batch(4096);
}
void block_state_tests() {
    Store s;
    Address a{}, b{}, c{};
    b.bytes[19] = 1;
    c.bytes[19] = 2;
    Json alloc;
    alloc[hex_data(a)] = {{"code", "0xc0"}, {"storage", {{"0x0", "0x1"}, {"0x1", "0x2"}}}};
    const auto intermediate = allocate(s, alloc);
    const auto stale = read_account(s, intermediate, a)->storage;
    alloc[hex_data(a)]["code"] = "0x80"; // Also hashes to EMPTY_MPT_HASH.
    alloc[hex_data(a)]["storage"]["0x0"] = "0x3";
    const auto storage = read_account(s, allocate(s, alloc), a)->storage;
    // This code object also serves as a storage branch. Preserve its
    // marker and descend into its hashed children in the storage role.
    const auto code = s.get(storage);
    alloc[hex_data(b)] = {{"code", hex_data(code)}};
    alloc[hex_data(c)] = {{"code", "0xc101"}};
    const auto root = allocate(s, alloc);
    s.save_code(s.get(root)); // A stale marker on a still-live state node.
    const auto count = s.writes.size();
    s.load = [](const Hash &) -> bytes { throw Invalid("unexpected archive load"); };
    retain_block_state(s, root);
    require(s.writes.size() < count && !s.writes.contains(intermediate) && !s.writes.contains(stale) &&
                !s.writes.contains(digest(bytes{0xc0})),
            "stale checkpoint objects retained");
    require(s.code_writes == std::unordered_set<Hash>{storage, digest(bytes{0xc1, 1})},
            "wrong retained code markers");
    World world(s, root);
    require(world.get_account_code(a) == bytes{0x80} && world.get_account_code(b) == code &&
                world.get_account_code(c) == bytes{0xc1, 1} &&
                intx::be::load<uint256>(world.get_storage(a, {})) == 3 &&
                intx::be::load<uint256>(world.get_storage(a, intx::be::store<Bytes32>(uint256{1}))) ==
                    2,
            "missing block-end state");
    world.check();
    // An inherited root stops the walk without loading the old trie.
    Store next;
    next.load = s.load;
    next.save_code(bytes{0xc0});
    retain_block_state(next, root);
    require(next.writes.empty() && next.code_writes.empty(), "inherited root checkpoint");
}

void snapshot_staging_tests() {
    Database db(":memory:");
    Store objects;
    for (uint64_t i = 0; i < 17000; ++i)
        objects.save_code(bytes{0xc0} + rlp::encode(i));

    // A partial download may commit only complete objects and no chain labels.
    struct Interrupted {};
    Hash first{};
    size_t committed = 0;
    try {
        snap::stage_objects(objects, [&](auto rows) {
            require(!rows.empty() && rows.size() < objects.writes.size(), "unbounded snapshot batch");
            db.save_snapshot_objects(rows, objects.code_writes);
            committed = rows.size();
            first = rows.front()->first;
            throw Interrupted{};
        });
        throw Invalid("uninterrupted snapshot stage");
    } catch (const Interrupted &) {
    }
    size_t count = 0;
    for (auto &[hash, value] : objects.writes)
        if (db.bytecode(hash) == value)
            ++count;
    require(count == committed && !db.state_floor && db.tag("latest") == Hash{},
            "interrupted snapshot publication");

    // Replay must repair differing bytes as well as fill missing rows.
    auto stage = [&](const Store &s) {
        snap::stage_objects(s, [&](auto rows) { db.save_snapshot_objects(rows, s.code_writes); });
    };
    Store damaged;
    damaged.writes[first] = bytes{0xc1};
    stage(damaged);
    stage(objects);
    for (auto &[hash, value] : objects.writes)
        require(db.bytecode(hash) == value, "missing snapshot code or marker");
}

// Capture just this connection at open to observe statement runs and snapshots.
auto open_snap_test_db(const std::string &path, bool read_only) {
    static thread_local sqlite3 *captured = nullptr;
    auto capture = +[](sqlite3 *db, char **, const sqlite3_api_routines *) {
        captured = db;
        return SQLITE_OK;
    };
    const auto hook = reinterpret_cast<void (*)()>(capture);
    require(sqlite3_auto_extension(hook) == SQLITE_OK, "capture Snap connection");
    struct Cancel {
        void (*hook)();
        ~Cancel() { sqlite3_cancel_auto_extension(hook); }
    } cancel{hook};
    auto db = std::make_unique<Database>(path, read_only);
    auto *handle = captured;
    captured = nullptr;
    require(handle && sqlite3_db_readonly(handle, "main") == int(read_only), "wrong Snap connection");
    return std::pair{std::move(db), handle};
}

int statement_runs(sqlite3 *handle) {
    int total = 0;
    for (auto *s = sqlite3_next_stmt(handle, nullptr); s; s = sqlite3_next_stmt(handle, s))
        total += sqlite3_stmt_status(s, SQLITE_STMTSTATUS_RUN, 0);
    return total;
}

void peer_height_cache_tests() {
    auto [connection, handle] = open_snap_test_db(":memory:", false);
    auto &db = *connection;
    Block b{};
    bytes expected;
    Hash genesis{};
    for (int n = 0; n < 8; ++n) {
        auto &h = b.h;
        h.number = n;
        h.parent_hash = h.hash;
        h.hash = digest(h.encode());
        db.save(b, {}, {});
        if (!n)
            genesis = h.hash;
        expected += h.encode();
    }
    db.choose(b.h, {}, {});
    auto scan = [&] { return db.peer_headers(genesis, 8, 0, false, 1 << 20); };
    require(scan() == expected, "cold peer height scan");
    const auto warm = statement_runs(handle);
    // A warm scan still consults the latest label, but no height rows.
    require(scan() == expected && statement_runs(handle) == warm + 1,
            "repeated canonical height lookups");
    const char *remove = "DELETE FROM kv WHERE k=CAST('n7' AS BLOB)";
    require(sqlite3_exec(handle, "BEGIN", nullptr, nullptr, nullptr) == SQLITE_OK &&
                sqlite3_exec(handle, remove, nullptr, nullptr, nullptr) == SQLITE_OK,
            "stage missing canonical height");
    expected.resize(expected.size() - b.h.encode().size());
    require(scan() == expected, "uncommitted height removal was ignored");
    require(sqlite3_exec(handle, "ROLLBACK", nullptr, nullptr, nullptr) == SQLITE_OK &&
                scan() == expected + b.h.encode(),
            "rollback did not restore canonical height");
    require(sqlite3_exec(handle, remove, nullptr, nullptr, nullptr) == SQLITE_OK && scan() == expected,
            "committed height removal was ignored");
}

void peer_access_list_cache_tests() {
    auto [connection, handle] = open_snap_test_db(":memory:", false);
    auto &db = *connection;
    Block b{};
    auto &h = b.h;
    h.rev = Revision::AMSTERDAM;
    h.timestamp = int64_t(*db.chain.amsterdam);
    h.slot_number = h.blob_gas_used = h.excess_blob_gas = 0;
    h.bal = EmptyListHash;
    h.hash = digest(h.encode());
    db.save(b, {}, {});
    h.parent_hash = h.hash;
    h.number = 1;
    Result result;
    result.bal = list(list(rlp::encode(Address{}) + bytes(5, 0xc0)));
    h.bal = digest(result.bal);
    h.hash = digest(h.encode());
    db.save(b, result, {});

    auto read = [&] { return db.peer_access_list(h.hash); };
    const auto before = statement_runs(handle);
    require(read() == result.bal, "cold peer BAL lookup");
    const auto warm = statement_runs(handle);
    require(warm > before && read() == result.bal && statement_runs(handle) == warm,
            "repeated peer BAL lookup used SQLite");
    // Even before the first write, an open transaction must bypass the cache.
    db.import_group([&] {
        const auto count = statement_runs(handle);
        require(read() == result.bal && statement_runs(handle) > count, "cached BAL in transaction");
    });
    const auto damage = "UPDATE kv SET v=x'c0' WHERE length(k)=33 AND substr(k,1,1)=x'61'";
    require(sqlite3_exec(handle, damage, nullptr, nullptr, nullptr) == SQLITE_OK &&
                sqlite3_changes(handle) == 1 && !read(),
            "cached BAL hid a changed row");
    const auto rejected = statement_runs(handle);
    require(!read() && statement_runs(handle) > rejected, "negative peer BAL lookup was cached");

    // SQLite's total change count need not advance on rollback. A positive
    // read inside the repair transaction must never become a reusable hit.
    struct Abort {};
    try {
        db.import_group([&] {
            db.save(b, result, {});
            require(read() == result.bal, "missing uncommitted BAL repair");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(!read(), "cached BAL repair survived rollback");
    db.save(b, result, {});
    require(read() == result.bal, "missing committed BAL repair");
}

void snap_bytecode_tests() {
    auto [connection, handle] = open_snap_test_db(":memory:", false);
    auto &db = *connection;
    auto stage = [&](const Store &s) {
        snap::stage_objects(s, [&](auto rows) { db.save_snapshot_objects(rows, s.code_writes); });
    };
    Store objects;
    const bytes code(56, 0x60), ambiguous{0xc1, 1}, large(32769, 0x42);
    const auto id = objects.save_code(code);
    const auto trie = objects.save(ambiguous);
    const auto big = objects.save_code(large);
    stage(objects);
    const auto a = rlp::encode(id), b = rlp::encode(trie), empty = rlp::encode(digest(bytes{}));
    const auto ca = rlp::encode(code), cb = rlp::encode(ambiguous);
    {
        auto store = db.state();
        Database::RpcReads reads(db, store, false);
        require(store.get(trie) == ambiguous, "failed to warm trie entry");
    }
    for (int i = 0; i < 2; ++i) {
        require(db.snap_bytecodes(empty + b + a + b + a + a, code.size()) ==
                    rlp::encode(bytes{}) + ca + ca,
                "wrong Snap bytecode marker, order or raw budget");
        require(db.snap_bytecodes(rlp::encode(big), 0) == rlp::encode(large),
                "oversize cache entry changed first code");
    }
    objects.save_code(ambiguous);
    stage(objects);
    for (int i = 0; i < 2; ++i)
        require(db.snap_bytecodes(a + b + a, code.size()) == ca + cb, "missing Snap code marker");

    // Address more codes than the table can hold, then revisit every hash.
    Store batch;
    std::array<std::optional<Hash>, 64> homes{};
    bytes keys, expected, collision, pair;
    for (uint64_t n = 0; n < 65; ++n) {
        const bytes value{0x60, uint8_t(n)};
        const auto hash = batch.save_code(value);
        auto &first = homes[std::hash<Hash>{}(hash) % homes.size()];
        if (first) {
            collision = rlp::encode(*first) + rlp::encode(hash);
            pair = rlp::encode(batch.get(*first)) + rlp::encode(value);
        } else
            first = hash;
        keys += rlp::encode(hash);
        expected += rlp::encode(value);
    }
    stage(batch);
    // At least two codes share a home slot. The second request should
    // serve both verified entries without executing another SQLite query.
    const auto before = statement_runs(handle);
    require(!collision.empty() && db.snap_bytecodes(collision, 1024) == pair, "Snap collision order");
    const auto warm = statement_runs(handle);
    require(warm > before && db.snap_bytecodes(collision, 1024) == pair &&
                statement_runs(handle) == warm,
            "colliding Snap codes evicted one another");
    for (int i = 0; i < 2; ++i)
        require(db.snap_bytecodes(keys, 1024) == expected, "Snap code cache collision");

    Store damaged;
    damaged.writes[id] = bytes{0x42};
    auto reject = [&] {
        try {
            db.snap_bytecodes(a, 1024);
            require(false, "Snap code cache hid a damaged row");
        } catch (const Missing &) {
        }
    };
    require(db.snap_bytecodes(a, 0) == ca, "failed to warm Snap code");
    stage(damaged);
    reject();
    stage(objects);
    require(db.snap_bytecodes(a, 0) == ca, "missing repaired Snap code");
    struct Abort {};
    const auto transient = rlp::encode(damaged.save_code(bytes{0x61}));
    try {
        db.import_group([&] {
            Block block{};
            block.h.number = 1;
            block.h.hash = digest(block.h.encode());
            db.save(block, {}, damaged);
            reject();
            require(db.snap_bytecodes(transient, 0) == rlp::encode(bytes{0x61}),
                    "missing uncommitted code");
            throw Abort{};
        });
    } catch (const Abort &) {
    }
    require(db.snap_bytecodes(transient + a, 0) == ca, "Snap code survived rollback");
}

void snap_marker_tests() {
    // A storage branch was also used as code, but no live account needs that code.
    Store objects;
    Address addr{};
    Json alloc;
    alloc[hex_data(addr)] = {{"storage", {{"0x0", "0x1"}, {"0x1", "0x2"}}}};
    const auto root = allocate(objects, alloc);
    const auto storage = read_account(objects, root, addr)->storage;
    const auto code = objects.get(storage);
    require(objects.save_code(code) == storage && objects.code_writes.contains(storage),
            "expected an ambiguous code object");
    const auto key = rlp::encode(storage);
    auto seed = [&](Database &db) {
        Block block{};
        auto &h = block.h;
        h.tx_root = h.receipt_root = h.state_root = EMPTY_MPT_HASH;
        h.hash = digest(h.encode());
        db.save(block, {}, {});
        h.parent_hash = h.hash;
        h.number = 1;
        h.timestamp = 12;
        h.state_root = root;
        h.hash = digest(h.encode());
        db.save(block, {}, objects);
        db.choose(h, h.hash, h.hash);
    };
    bytes repeated, reply;
    for (int i = 0; i < 64; ++i) {
        repeated += key;
        reply += rlp::encode(code);
    }
    auto warm = [&](Database &db) {
        for (int i = 0; i < 2; ++i) {
            require(db.snap_bytecodes(key, 0) == rlp::encode(code), "missing marked Snap code");
            require(db.snap_bytecodes(repeated, reply.size()) == reply, "wrong repeated Snap code");
        }
    };
    auto unmarked = [&](Database &db) {
        require(db.state().get(storage) == code && !db.bytecode(storage) &&
                    db.snap_bytecodes(repeated, reply.size()).empty() &&
                    db.snap_bytecodes(key + key, 1024).empty(),
                "unmarked storage branch served as code");
    };
    for (bool cooperative : {false, true}) {
        Database db(":memory:");
        seed(db);
        warm(db);
        std::function<void()> handoff;
        if (cooperative)
            handoff = [] {};
        require(db.prune(1, handoff).at("removed") == "0x0", "pruned a live object");
        unmarked(db);
    }

    // Model a read-only snapshot ending on an error. Capture just this test
    // connection at open so the test can end the transaction deterministically.
    auto path = (std::filesystem::temp_directory_path() / "eth-snap-XXXXXX").string();
    const int fd = mkstemp(path.data());
    require(fd >= 0, "temporary Snap store");
    close(fd);
    struct Remove {
        const char *file;
        ~Remove() { unlink(file); }
    } cleanup{path.c_str()};
    {
        Database db(path);
        seed(db);
    }
    sqlite3 *writer = nullptr;
    const int rc = sqlite3_open(path.c_str(), &writer);
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> owner(writer, sqlite3_close);
    require(rc == SQLITE_OK &&
                sqlite3_exec(writer, "PRAGMA journal_mode=DELETE", nullptr, nullptr, nullptr) == SQLITE_OK,
            "open Snap marker writer");
    auto [reader, handle] = open_snap_test_db(path, true);
    warm(*reader);
    const auto child = reader->canonical(1);
    require(reader->header(child).number == 1 && !reader->peer_body(child, true).empty(),
            "missing read-only body");
    const auto changes = sqlite3_total_changes64(handle);
    require(sqlite3_exec(handle, "ROLLBACK", nullptr, nullptr, nullptr) == SQLITE_OK,
            "end read-only Snap snapshot");
    const auto remove = "DELETE FROM kv WHERE length(k)=33 AND substr(k,1,1)=x'63'";
    require(sqlite3_exec(writer, remove, nullptr, nullptr, nullptr) == SQLITE_OK &&
                sqlite3_changes(writer) == 1 && sqlite3_total_changes64(handle) == changes,
            "expected external marker deletion only");
    unmarked(*reader);
    require(sqlite3_exec(writer, "DELETE FROM kv WHERE length(k)=33 AND substr(k,1,1)=x'68'",
                         nullptr, nullptr, nullptr) == SQLITE_OK &&
                sqlite3_changes(writer) == 2 && sqlite3_total_changes64(handle) == changes,
            "expected external header deletion");
    require(reader->peer_body(child, true).empty(), "body outlived its read-only snapshot");
}

void snap_batch_tests() {
    // Exercise the Snap packet layer with structurally valid BALs of
    // exact RLP lengths. The four-byte outer list prefix counts for a
    // cache packet, but only raw BAL bytes count toward window usage.
    auto make_bal = [](size_t size) {
        Address address{};
        auto row = [&](size_t length) {
            if (++address.bytes[19] == 0)
                ++address.bytes[18];
            auto code = list(rlp::encode_tuple(uint64_t{1}, bytes(length, 0)));
            return list(rlp::encode(address) + bytes(4, 0xc0) + code);
        };
        constexpr size_t chunk = 12 << 10;
        auto overhead = row(chunk).size() - chunk;
        bytes rows;
        while (size - 4 - rows.size() > (20 << 10))
            rows += row(chunk);
        rows += row(size - 4 - rows.size() - overhead);
        auto encoded = list(rows);
        require(encoded.size() == size, "BAL test size");
        bal::validate(encoded);
        return encoded;
    };
    constexpr size_t mib = 1 << 20;
    std::array<Header, 2> headers{};
    auto first = make_bal(5 * mib);
    headers[0].bal = digest(first);
    for (size_t size : {10 * mib - 1, 10 * mib, 10 * mib + 1}) {
        auto second = make_bal(size - 4 - first.size());
        headers[1].bal = digest(second);
        auto batch = snap::read_batch(list(first + uint8_t{0x80}), headers, snap::window_bytes);
        auto gaps = batch.gaps();
        require(gaps == std::vector<size_t>{1} && batch.encoded_size == first.size(), "BAL gap");
        auto extra =
            snap::read_batch(list(second), headers, snap::window_bytes - batch.encoded_size, gaps);
        batch.entries[1] = std::move(extra.entries[0]);
        batch.encoded_size += extra.encoded_size;
        auto packet = batch.packet();
        if (size <= 10 * mib) {
            require(packet.size() == size && packet == list(first + second), "BAL cache boundary");
            auto replayed = snap::read_batch(packet, headers, snap::window_bytes);
            require(replayed.entries == batch.entries, "cached BAL packet changed");
        } else {
            require(packet.empty(), "cached oversized merged BAL reply");
            try {
                snap::read_batch(list(first + second), headers, snap::window_bytes);
            } catch (const Invalid &) {
                continue;
            }
            throw Invalid("accepted oversized BAL reply");
        }
    }

    // The last 256 entries stay in the publishable window. A packet
    // crossing from the prior window cannot borrow its remaining bytes.
    snap::Windows windows{258, first.size()};
    snap::Batch crossing{{first, list({}), list({})}, first.size() + 2};
    require(windows.packet_budget(2) == first.size() && windows.packet_budget(3) == snap::window_bytes,
            "wrong packet allowance at BAL window boundary");
    try {
        windows.consume(crossing);
        throw Invalid("overran previous BAL window");
    } catch (const snap::Unavailable &) {
        require(windows.left == 258 && windows.available == first.size(), "partial BAL charge");
    }
    ++windows.available;
    windows.consume(crossing);
    require(windows.left == 255 && windows.available == snap::window_bytes - 1,
            "wrong charges across BAL window boundary");

    size_t budget = snap::window_bytes;
    auto consume = [&](const bytes &value) {
        headers[0].bal = digest(value);
        auto batch = snap::read_batch(list(value), headers, budget);
        budget -= batch.encoded_size;
    };
    auto large = make_bal(8 * mib);
    for (unsigned i = 0; i < 3; ++i)
        consume(large);
    consume(make_bal(8 * mib - 1));
    require(budget == 1, "BAL window below 32 MiB");
    consume(list({}));
    require(budget == 0, "BAL window at 32 MiB");
    try {
        consume(list({}));
    } catch (const snap::Unavailable &) {
        return;
    }
    throw Invalid("accepted BAL window above 32 MiB");
}
void invalid_encodings() {
    for (auto input : {"0x8101", "0xb800", "0xf80180", "0x8301", "0xff0000000000000000"}) {
        auto raw = unhex(input);
        View v = raw;
        try {
            take(v);
        } catch (const Invalid &) {
            continue;
        }
        throw Invalid("accepted malformed RLP");
    }
}
} // namespace eth
int main() try {
    eth::frame_sender_tests();
#ifdef ETHCPP_BOGOTA
    eth::frame_rpc_tests();
#endif
    eth::fork_schedule_tests();
    eth::fork_filter_tests();
    eth::orbit_precompile_tests();
    eth::creation_storage_tests();
    eth::writeback_tests();
    eth::recent_header_tests();
    eth::peer_header_scan_tests();
    eth::forkchoice_path_tests();
    eth::reattached_transaction_tests();
    eth::rpc_read_tests();
    eth::prefetch_tests();
    eth::peer_dispatch_tests();
    eth::peer_body_tests();
    eth::peer_body_append_tests();
    eth::peer_body_row_tests();
    eth::block_reply_tests();
    eth::receipt_range_tests();
    eth::envelope_tests();
    eth::receipt_view_tests();
    eth::receipt_checkpoint_tests();
    eth::retained_payload_tests();
    eth::payload_root_tests();
    eth::history_tests();
    eth::analysis_tests();
    eth::header_encoding_tests();
    eth::block_size_tests();
    eth::osaka_size_limit_tests();
    eth::ordered_tests();
    eth::raw_trie_tests();
    eth::raw_neighbor_tests();
    eth::trie_tests();
    eth::history_sender_tests();
    eth::import_cache_tests();
    eth::archive_write_tests();
    eth::block_state_tests();
    eth::parallel_trie_tests();
    eth::snapshot_staging_tests();
    eth::peer_height_cache_tests();
    eth::peer_access_list_cache_tests();
    eth::snap_bytecode_tests();
    eth::snap_marker_tests();
    eth::snap_batch_tests();
    eth::invalid_encodings();
    eth::hex_tests();
    std::cout << "ok\n";
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}

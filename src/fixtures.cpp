#include "node.hpp"
#include "difficulty.hpp"
#include "bogota.hpp"
#include "frame.hpp"
#include "orbit_evm.hpp"
#include <atomic>
#include "interpreter.hpp"
#include <filesystem>
#include <iostream>
#include <mutex>
namespace eth {
namespace {
// State-test BLOCKHASH uses the hash of a decimal block height.
struct TestHistory final : BlockHashes {
    Hash get_block_hash(int64_t n) const noexcept override {
        auto s = std::to_string(n);
        return keccak256({reinterpret_cast<const uint8_t *>(s.data()), s.size()});
    }
};
Rules state_rules(const std::string &fork, const Json &cfg, uint64_t timestamp) {
    return Chain::fixture(Json{{"network", fork}, {"config", cfg}}).at(timestamp);
}
// DifficultyTests nest individually counted rows under each fork. Detect
// them by their fields, including single-file runs outside the source tree.
bool difficulty_group(const Json &test) {
    for (const auto &[fork, rows] : test.items())
        if (fork != "_info" && rows.is_object())
            for (const auto &row : rows)
                if (row.contains("currentDifficulty") || row.contains("parentUncles"))
                    return true;
    return false;
}
Chain difficulty_chain(std::string fork) {
    Chain chain;
    if (fork == "Constantinople")
        fork = "ConstantinopleFix";
    else if (fork == "MuirGlacier") {
        chain.muir = 0;
        fork = "Istanbul";
    } else if (fork == "ArrowGlacier" || fork == "GrayGlacier") {
        if (fork == "GrayGlacier")
            chain.gray = 0;
        else
            chain.arrow = 0;
        fork = "London";
    }
    chain.fixed_rules = state_rules(fork, Json{{"chainid", "0x1"}}, 0);
    require(chain.fixed_rules->rev < Revision::PARIS, "not a PoW fork");
    return chain;
}
void difficulty_case(const Json &row, const Chain &chain) {
    const auto timestamp = u64(row.at("currentTimestamp"));
    const auto parent_time = u64(row.at("parentTimestamp"));
    const auto ommers = u64(row.at("parentUncles"));
    require(timestamp > parent_time && ommers <= 1, "invalid difficulty case");
    const auto calculated =
        pow_difficulty(chain, chain.fixed_rules->rev, u64(row.at("currentBlockNumber")),
                       timestamp - parent_time, quantity(row.at("parentDifficulty")), ommers != 0);
    const auto expected = quantity(row.at("currentDifficulty"));
    if (calculated != expected)
        throw Invalid("difficulty " + qty(calculated) + ", expected " + qty(expected));
}
void transaction_case(const Json &test, const std::string &fork, const Json &expected) {
    Json cfg = {{"chainid", "0x1"}, {"blobSchedule", Json::object()}};
    const Chain mainnet;
    auto blob = mainnet
                    .at(fork == "Cancun"                      ? mainnet.cancun
                        : fork == "Prague" || fork == "Osaka" ? mainnet.prague
                                                              : mainnet.amsterdam)
                    .blob;
    cfg["blobSchedule"][fork] = {{"target", blob.target},
                                 {"max", blob.max},
                                 {"baseFeeUpdateFraction", blob.base_fee_update_fraction}};
    // These historical names have the same envelope and intrinsic gas rules.
    auto network = fork == "EIP150"           ? "TangerineWhistle"
                   : fork == "EIP158"         ? "SpuriousDragon"
                   : fork == "Constantinople" ? "ConstantinopleFix"
                   : fork == "Cancnun"        ? "Cancun"
                                              : fork;
    if (network == "Cancun" && fork != network) {
        auto schedule = mainnet.at(mainnet.cancun).blob;
        cfg["blobSchedule"]["Cancun"] = {{"target", schedule.target},
                                         {"max", schedule.max},
                                         {"baseFeeUpdateFraction", schedule.base_fee_update_fraction}};
        blob = schedule;
    }
    auto rev = state_rules(network, cfg, 0).rev;
    auto raw = data_of(test.at("txbytes"));
    if (fork == "Bogota" && !raw.empty() && raw.front() == 6) {
        FrameInfo info;
        try {
            info = frame_info(raw);
            require(info.chain == 1, "chain id");
        } catch (const Invalid &) {
            if (expected.contains("exception"))
                return;
            throw;
        }
        require(!expected.contains("exception"), "unexpectedly accepted frame transaction");
        require(info.hash == field<Hash>(expected.at("hash")) &&
                    info.sender == field<Address>(expected.at("sender")),
                "frame transaction hash or sender");
        require(info.intrinsic == u64(expected.at("intrinsicGas")), "frame intrinsic gas");
        return;
    }
    Address sender;
    int64_t intrinsic;
    try {
        intrinsic = inspect_envelope(raw, rev, blob, sender);
    } catch (const Invalid &) {
        if (expected.contains("exception"))
            return;
        throw;
    }
    require(!expected.contains("exception"), "accepted a transaction expected to fail");
    require(field<Address>(expected.at("sender")) == sender, "sender");
    require(field<Hash>(expected.at("hash")) == digest(raw), "transaction hash");
    require(u64(expected.at("intrinsicGas")) == uint64_t(intrinsic), "intrinsic gas");
}
void sync_case(const Json &test) {
    Node node(test);
    auto send = [&](const Json &entry) {
        return node.request("engine_newPayloadV" + str(entry.at("newPayloadVersion")),
                            entry.at("params"));
    };
    const auto &tip = test.at("syncPayload");
    auto early = send(tip);
    require(early.at("status") == "SYNCING" && early.at("latestValidHash").is_null(),
            "missing parent status");
    for (auto &p : test.at("engineNewPayloads")) {
        auto result = send(p);
        require(result.at("status") == "VALID" &&
                    result.at("latestValidHash") == p.at("params").at(0).at("blockHash"),
                "sync ancestor");
    }
    auto result = send(tip);
    require(result.at("status") == "VALID" &&
                result.at("latestValidHash") == tip.at("params").at(0).at("blockHash"),
            "sync tip");
    auto zero = hex_data(Hash{});
    Json fc = {{"headBlockHash", result.at("latestValidHash")},
               {"safeBlockHash", zero},
               {"finalizedBlockHash", zero}};
    auto selected = node.request("engine_forkchoiceUpdatedV" + str(tip.at("forkchoiceUpdatedVersion")),
                                 Json::array({fc, nullptr}));
    require(selected.at("payloadStatus").at("status") == "VALID", "sync fork choice");
}
// All post rows in a single state fixture start from the same allocation.
// Keep its immutable trie local to this fixture. Each transition writes only
// to its own overlay, including failed transitions and different forks.
struct PreState {
    Store store;
    Hash root;
    explicit PreState(const Json &pre) : root(allocate(store, pre)) {}
};
void state_case(const Json &test, const Json &expected, const Rules &rules, const PreState &pre) {
    const auto &env = test.at("env");
    BlockInfo h;
    h.chain_id = u64(test.at("config").at("chainid"));
    h.number = u64(env.at("currentNumber"));
    h.timestamp = std::bit_cast<int64_t>(u64(env.at("currentTimestamp")));
    h.coinbase = field<Address>(env.at("currentCoinbase"));
    h.gas_limit = u64(env.at("currentGasLimit"));
    if (env.contains("currentBaseFee"))
        h.base_fee = u64(env.at("currentBaseFee"));
    if (env.contains("currentRandom"))
        h.prev_randao = field<Bytes32>(env.at("currentRandom"));
    if (env.contains("currentDifficulty"))
        h.difficulty = u64(env.at("currentDifficulty"));
    if (rules.rev < Revision::PARIS)
        h.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(h.difficulty)});
    if (env.contains("currentExcessBlobGas")) {
        h.excess_blob_gas = u64(env.at("currentExcessBlobGas"));
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    }
    if (env.contains("slotNumber"))
        h.slot_number = u64(env.at("slotNumber"));
    auto &[vm, ctx] = interpreter();
    Store store;
    store.base = &pre.store;
    auto root = pre.root;
    World world(store, root);
    TestHistory history;
#ifdef ETHCPP_BOGOTA
    if (rules.bogota) {
        Block b;
        static_cast<BlockInfo &>(b.h) = h;
        b.h.rev = Revision::AMSTERDAM;
        b.h.blob_gas_used = 0;
        b.txs.push_back(data_of(expected.at("txbytes")));
        return bogota_state_case(store, history, root, b, rules.blob, expected);
    }
#endif
    std::optional<Transaction> tx;
    bool accepted = false;
    Hash logs = EmptyListHash;
    OrbitHashes orbit{history};
    try {
        const auto raw = data_of(expected.at("txbytes"));
#ifndef ETHCPP_BOGOTA
        if (rules.bogota && !raw.empty() && raw.front() == 6) {
            auto frame = execute_frame(world, h, orbit, raw, h.gas_limit, h.gas_limit,
                                       max_blob_gas_per_block(rules.blob), 0);
            world.check();
            world.apply(frame.receipt.state_diff);
            logs = digest(rlp::encode(frame.receipt.logs));
            accepted = true;
        } else
#endif
            tx = signed_transaction(raw, rules.rev);
    } catch (const Invalid &) {
        if (!expected.contains("expectException"))
            throw;
    }
    if (tx) {
        auto valid = validate_transaction(world, h, *tx, rules.rev, h.gas_limit, h.gas_limit,
                                          max_blob_gas_per_block(rules.blob));
        world.check();
        if (auto props = std::get_if<TransactionProperties>(&valid)) {
            accepted = true;
            std::optional<Vouches> vouches;
            if (rules.bogota)
                vouches.emplace();
            auto &hashes = rules.bogota ? static_cast<const BlockHashes &>(orbit) : history;
            auto r = transition(world, h, hashes, *tx, rules.rev, vm, ctx, *props);
            if (vouches)
                vouches->apply(r.state_diff);
            world.apply(r.state_diff);
            logs = digest(rlp::encode(r.logs));
        } else if (!expected.contains("expectException"))
            throw Invalid(std::get<std::error_code>(valid).message());
    }
    require(accepted != expected.contains("expectException"),
            "unexpected state transaction acceptance");
    require(world.commit() == field<Hash>(expected.at("hash")), "state test root mismatch");
    require(logs == field<Hash>(expected.at("logs")), "state test log hash mismatch");
}
// Engine X separates the shared pre-allocation from the payload graphs.
// A group's trie is immutable after loading. Every graph uses a fresh overlay.
struct Allocation {
    Store store;
    Hash root;
    Json header;
    uint64_t chain_id;
    std::string network;
    explicit Allocation(const std::filesystem::path &path) {
        auto j = Json::parse(read_file(path.string()));
        require(j.at("groupHash") == path.stem().string(), "allocation group hash");
        network = str(j.at("network"));
        chain_id = u64(j.at("chainId"));
        header = std::move(j.at("genesis"));
        root = allocate(store, j.at("pre"));
        require(root == field<Hash>(header.at("stateRoot")), "allocation root");
    }
};
void check_diff(Store &db, Hash root, const Json &diff) {
    for (auto &[key, account] : diff.items()) {
        auto actual = read_account(db, root, fixed<Address>(unhex(key)));
        if (account.is_null()) {
            require(!actual, "expected account deletion");
            continue;
        }
        require(actual.has_value(), "missing post-state account");
        if (account.contains("balance"))
            require(actual->info.balance == quantity(account.at("balance")), "post-state balance");
        if (account.contains("nonce"))
            require(actual->info.nonce == u64(account.at("nonce")), "post-state nonce");
        if (account.contains("code"))
            require(actual->info.code_hash == digest(data_of(account.at("code"))), "post-state code");
        if (account.contains("storage"))
            for (auto &[slot, value] : account.at("storage").items()) {
                auto k = intx::be::store<Bytes32>(quantity(slot));
                require(read_slot(db, actual->storage, k) == intx::be::store<Bytes32>(quantity(value)),
                        "post-state storage");
            }
    }
}
struct SyncCounts {
    std::atomic<size_t> valid = 0, invalid = 0, unavailable = 0, rpc_only = 0;
};
void check_case(const Json &test, const Chain &c, bool engine, const Allocation *group,
                FixtureMode mode, SyncCounts &counts) {
    Store db;
    auto genesis = Header::from_json(group ? group->header : test.at("genesisBlockHeader"), c);
    if (group) {
        require(engine && group->chain_id == c.id && group->network == str(test.at("network")),
                "allocation network");
        db.base = &group->store;
    } else
        require(genesis.state_root == allocate(db, test.at("pre")), "genesis state root");
    if (test.contains("genesisRLP")) {
        auto buf = data_of(test.at("genesisRLP"));
        auto body = single_list(buf);
        require(take(body).raw == genesis.encode(), "genesis RLP");
    }
    if (mode != FixtureMode::Direct) {
        Node::check_engine_fixture(c, genesis, group ? group->store : db, test);
        if (mode != FixtureMode::EngineSync)
            return;
        auto targets = test.find("syncPayloads");
        if (targets == test.end() || targets->is_null()) {
            ++counts.rpc_only;
            return;
        }
        require(targets->is_array(), "expected sync target array");
        if (targets->empty()) {
            ++counts.rpc_only;
            return;
        }
        require(group != nullptr, "missing Engine X allocation");
        const auto report = Node::check_sync_targets(c, genesis, group->store, test);
        counts.valid += report.valid;
        counts.invalid += report.invalid;
        counts.unavailable += report.unavailable;
        return;
    }
    auto last = genesis.hash;
    std::unordered_map<Hash, Header> heads{{last, genesis}};
    std::unordered_map<Hash, std::vector<Hash>> included;
    for (auto &entry : test.at(engine ? "engineNewPayloads" : "blocks")) {
        bool reject = entry.contains("expectException") || entry.contains("validationError") ||
                      entry.contains("errorCode");
        Block b;
        try {
            if (engine)
                b = Block::payload(entry.at("params"), c, unsigned(u64(entry.at("newPayloadVersion"))));
            else
                b = Block::decode(data_of(entry.at("rlp")), c);
            auto it = heads.find(b.h.parent_hash);
            require(it != heads.end(), "unknown parent");
            History history;
            for (auto ancestor = it; ancestor != heads.end() && history.hashes.size() < 256;) {
                history.hashes.emplace(ancestor->second.number, ancestor->first);
                ancestor = heads.find(ancestor->second.parent_hash);
            }
            for (auto &ommer : b.uncles) {
                require(ommer.number > 0 && history.hashes.contains(ommer.number - 1) &&
                            history.hashes.at(ommer.number - 1) == ommer.parent_hash &&
                            history.hashes.at(ommer.number) != ommer.hash,
                        "ommer ancestry");
                validate_header(ommer, heads.at(ommer.parent_hash), c);
                for (auto height = ommer.number + 1; height < b.h.number; ++height) {
                    auto &past = included[history.hashes.at(height)];
                    require(std::find(past.begin(), past.end(), ommer.hash) == past.end(),
                            "already included ommer");
                }
            }
            execute(db, history, it->second, b, c, 1);
        } catch (const Invalid &) {
            if (reject)
                continue;
            throw;
        } catch (const Json::exception &) {
            if (engine && reject && entry.contains("errorCode"))
                continue;
            throw;
        }
        require(!reject, "accepted a block expected to fail");
        last = b.h.hash;
        for (auto &u : b.uncles)
            included[last].push_back(u.hash);
        heads.emplace(last, std::move(b.h));
    }
    require(last == field<Hash>(test.at("lastblockhash")), "last block hash mismatch");
    if (group)
        check_diff(db, heads.at(last).state_root, test.at("postStateDiff"));
}
// Each file is independent, but file sizes vary by orders of magnitude.
// Start larger files first and let workers claim another file as they finish.
// Keep single-thread runs in path order for reproducing individual failures.
template <class F>
void fixture_files(const std::vector<std::filesystem::path> &paths, unsigned jobs, F work) {
    if (jobs <= 1 || paths.size() < 2)
        return parallel_for(paths.size(), 1, work);
    std::vector<std::pair<uintmax_t, size_t>> order;
    order.reserve(paths.size());
    for (size_t i = 0; i < paths.size(); ++i) {
        std::error_code ec;
        auto size = std::filesystem::file_size(paths[i], ec);
        // Let the ordinary fixture reader report any I/O error.
        order.emplace_back(ec ? 0 : size, i);
    }
    std::sort(order.begin(), order.end(), [](auto a, auto b) {
        return a.first != b.first ? a.first > b.first : a.second < b.second;
    });
    std::atomic<size_t> next = 0;
    parallel_for(std::min<size_t>(paths.size(), jobs), jobs, [&](size_t) {
        for (;;) {
            auto n = next.fetch_add(1, std::memory_order_relaxed);
            if (n >= order.size())
                return;
            work(order[n].second);
        }
    });
}
} // namespace
// Engine X may reuse one large allocation in thousands of independent
// graphs. Its trie is already built and checked against the genesis root.
// Share only those immutable nodes. The header, indices, post-state and
// rejected blocks still belong to a new in-memory database for each graph.
Database::Database(const Store &fixture) : Database(":memory:") {
    fixture_base = &fixture;
}

// The Hegotá fixture release still uses the V5 dialect on Bogota.
Node::Node(const Chain &rules, const Header &genesis, const Store &pre)
    : db(pre), jobs(1), legacy_engine(true) {
    db.chain = rules;
    Block block;
    block.h = genesis;
    db.save(block, {}, {});
}

// Exercise exactly the same JSON-RPC error mapping as authenticated requests.
// EEST errorCode is a decimal string. It takes precedence over validationError,
// which describes the reason for rejecting the block.
void Node::check_engine_fixture(const Chain &rules, const Header &genesis, const Store &pre,
                                const Json &test) {
    Node node(rules, genesis, pre);
    auto &db = node.db;
    auto last = db.tag("latest");
    size_t index = 0;
    for (const auto &entry : test.at("engineNewPayloads")) {
        auto method = "engine_newPayloadV" + str(entry.at("newPayloadVersion"));
        auto &params = entry.at("params");
        auto out = fixture_rpc(
            node, {{"jsonrpc", "2.0"}, {"method", method}, {"id", ++index}, {"params", params}});
        auto mismatch = [&](const std::string &expected) {
            throw Invalid(method + " #" + std::to_string(index) + " expected " + expected + ", got " +
                          out.dump().substr(0, 320));
        };
        require(out.at("id") == index && out.at("jsonrpc") == "2.0", "Engine response id");
        if (entry.contains("errorCode")) {
            const auto &code = str(entry.at("errorCode"));
            if (!out.contains("error") || out.contains("result") ||
                out.at("error").at("code").dump() != code)
                mismatch(code);
            continue;
        }
        const bool invalid = entry.contains("validationError") || entry.contains("expectException");
        const char *expected = invalid ? "INVALID" : "VALID";
        if (out.contains("error") || !out.contains("result") ||
            out.at("result").at("status") != expected)
            mismatch(expected);
        const auto &status = out.at("result");
        if (!invalid) {
            last = field<Hash>(params.at(0).at("blockHash"));
            if (status.at("latestValidHash") != hex_data(last) ||
                !status.at("validationError").is_null())
                mismatch("VALID with the submitted hash");
        }
    }
    require(last == field<Hash>(test.at("lastblockhash")), "last accepted payload hash");
    const auto root = db.header(last).state_root;
    if (test.contains("postStateHash") && !test.at("postStateHash").is_null())
        require(root == field<Hash>(test.at("postStateHash")), "post-state root");
    if (test.contains("postStateDiff")) {
        auto store = db.state();
        check_diff(store, root, test.at("postStateDiff"));
    }
}

// A sync target is a framework-generated child of an authored leaf. Select
// ancestors by hash, independently for each target, including invalid siblings.
// The Engine receives the target only. Its parents arrive as RLP blocks without
// the Engine's blob-hash list, request list or supplied access list bytes.
Node::SyncReport Node::check_sync_targets(const Chain &rules, const Header &genesis, const Store &pre,
                                          const Json &test) {
    auto link = [](const Json &entry, const char *name) {
        return field<Hash>(entry.at("params").at(0).at(name));
    };
    std::unordered_map<Hash, const Json *> graph;
    for (const auto &entry : test.at("engineNewPayloads"))
        require(graph.emplace(link(entry, "blockHash"), &entry).second, "duplicate peer block");
    SyncReport report;
    for (const auto &tip : test.at("syncPayloads")) {
        const auto head = link(tip, "blockHash");
        auto id = link(tip, "parentHash");
        require(id != genesis.hash && !graph.contains(head), "invalid sync target");
        size_t depth = 0;
        std::optional<Hash> bad_parent;
        for (; id != genesis.hash; ++depth) {
            require(depth < graph.size(), "cyclic peer path");
            const auto it = graph.find(id);
            require(it != graph.end(), "missing peer ancestor");
            const auto &entry = *it->second;
            id = link(entry, "parentHash");
            // The walk is backwards. The earliest failure determines latestValidHash.
            if (entry.contains("validationError") || entry.contains("expectException"))
                bad_parent = id;
        }
        Node node(rules, genesis, pre);
        const auto payload = "engine_newPayloadV" + str(tip.at("newPayloadVersion"));
        const auto choice = "engine_forkchoiceUpdatedV" + str(tip.at("forkchoiceUpdatedVersion"));
        const auto zero = hex_data(Hash{});
        const Json labels = {
            {"headBlockHash", hex_data(head)}, {"safeBlockHash", zero}, {"finalizedBlockHash", zero}};
        auto submit = [&]() { return node.request(payload, tip.at("params")); };
        auto select = [&]() {
            return node.request(choice, Json::array({labels, nullptr})).at("payloadStatus");
        };
        auto syncing = [](const Json &status) {
            require(status.at("status") == "SYNCING" && status.at("latestValidHash").is_null(),
                    "sync target must wait for parent");
        };
        syncing(submit());
        syncing(select());

        struct Unavailable {};
        size_t served = 0;
        auto source = [&](const Hash &hash, const Chain &chain) {
            auto it = graph.find(hash);
            require(it != graph.end(), "unexpected peer request");
            const auto &entry = *it->second;
            // Only classify failures the fixture explicitly allows. A decode
            // or execution failure on the peer path must still surface.
            auto allows = [&](std::string_view error) {
                auto expected = entry.value("validationError", std::string{});
                return ("|" + expected + "|").find("|BlockException." + std::string(error) + "|") !=
                       std::string::npos;
            };
            Block block;
            try {
                block = Block::payload(entry.at("params"), chain,
                                       unsigned(u64(entry.at("newPayloadVersion"))));
            } catch (const PayloadHashMismatch &) {
                if (!allows("INVALID_BLOCK_HASH"))
                    throw;
                throw Unavailable{};
            } catch (const PayloadTooLarge &) {
                if (!allows("RLP_BLOCK_LIMIT_EXCEEDED"))
                    throw;
                throw Unavailable{};
            }
            ++served;
            return Block::decode(block.encode(), chain);
        };
        try {
            node.sync_from(source);
        } catch (const Unavailable &) {
            require(node.db.tag("latest") == genesis.hash && node.sync_target() == head,
                    "unavailable ancestor changed forkchoice");
            syncing(submit());
            syncing(select());
            ++report.unavailable;
            continue;
        }
        require(served == depth && node.sync_target() == Hash{}, "incomplete peer recovery");
        require(node.db.tag("latest") == (bad_parent ? genesis.hash : head), "wrong head after sync");
        if (bad_parent)
            ++report.invalid;
        else
            ++report.valid;
        const auto expected = bad_parent ? "INVALID" : "VALID";
        auto latest = bad_parent.value_or(head);
        if (bad_parent && node.db.header(latest).difficulty != 0)
            latest = {};
        auto verdict = [&](const Json &final) {
            require(final.at("status") == expected && final.at("latestValidHash") == hex_data(latest),
                    "unexpected sync verdict or latestValidHash");
        };
        verdict(submit());
        verdict(select());
    }
    return report;
}
int fixtures(const std::string &dir, unsigned jobs, FixtureMode mode) {
    SyncCounts counts;
    namespace fs = std::filesystem;
    std::vector<fs::path> paths;
    if (fs::is_regular_file(dir))
        paths.emplace_back(dir);
    else
        for (auto &entry : fs::recursive_directory_iterator(dir))
            if (entry.is_regular_file() && entry.path().extension() == ".json")
                paths.push_back(entry.path());
    // Only resolve group IDs against enumerated sibling files. Never
    // interpret untrusted fixture strings as paths.
    std::vector<fs::path> sources;
    std::erase_if(paths, [&](const fs::path &p) {
        if (p.parent_path().filename() != "pre_alloc")
            return false;
        sources.push_back(p);
        return true;
    });
    std::vector<std::unique_ptr<Allocation>> groups(sources.size());
    fixture_files(sources, jobs,
                  [&](size_t i) { groups[i] = std::make_unique<Allocation>(sources[i]); });
    std::unordered_map<std::string, const Allocation *> index;
    for (size_t i = 0; i < sources.size(); ++i)
        require(index.emplace(sources[i].stem().string(), groups[i].get()).second,
                "duplicate allocation group");
    const auto &allocations = index;
    std::sort(paths.begin(), paths.end());
    std::atomic<size_t> passed = 0, failed = 0, skipped = 0;
    std::mutex log;
    auto fail = [&](const std::string &name, const std::exception &e) {
        auto n = ++failed;
        if (n <= 30) {
            std::lock_guard lock(log);
            std::cerr << name << " " << e.what() << '\n';
        }
    };
    fixture_files(paths, jobs, [&](size_t i) {
        try {
            auto file = Json::parse(read_file(paths[i].string()));
            for (auto &[name, test] : file.items()) {
                if (mode != FixtureMode::Direct &&
                    (!test.contains("engineNewPayloads") || test.contains("syncPayload"))) {
                    fail(name, Invalid("expected Engine or Engine X fixture"));
                    continue;
                }
                if (mode == FixtureMode::EngineSync && !test.contains("preHash")) {
                    fail(name, Invalid("--engine-sync requires Engine X fixtures"));
                    continue;
                }
                if (test.contains("txbytes") && test.contains("result")) {
                    for (auto &[fork, result] : test.at("result").items()) {
                        try {
                            transaction_case(test, fork, result);
                            ++passed;
                        } catch (const Missing &) {
                            ++skipped;
                        } catch (const std::exception &e) {
                            fail(name + " " + fork, e);
                        }
                    }
                    continue;
                }
                if (test.contains("steps")) {
                    try {
                        reorg_case(test);
                        ++passed;
                    } catch (const std::exception &e) {
                        fail(name, e);
                    }
                    continue;
                }
                if (test.contains("post") && test.contains("env") && test.contains("config")) {
                    std::optional<PreState> pre;
                    for (auto &[fork, rows] : test.at("post").items()) {
                        for (auto &entry : rows) {
                            if (!entry.contains("txbytes")) {
                                ++skipped;
                                continue;
                            }
                            try {
                                Rules rules;
                                try {
                                    rules = state_rules(fork, test.at("config"),
                                                        u64(test.at("env").at("currentTimestamp")));
                                } catch (const Missing &) {
                                    ++skipped;
                                    continue;
                                }
                                if (!pre)
                                    pre.emplace(test.at("pre"));
                                state_case(test, entry, rules, *pre);
                                ++passed;
                            } catch (const std::exception &e) {
                                fail(name, e);
                            }
                        }
                    }
                    continue;
                }
                bool engine = test.contains("engineNewPayloads");
                if (!engine && !test.contains("blocks")) {
                    if (!difficulty_group(test)) {
                        ++skipped;
                        continue;
                    }
                    for (auto &[fork, rows] : test.items()) {
                        if (fork == "_info")
                            continue;
                        Chain chain;
                        try {
                            require(rows.is_object() && !rows.empty(), "empty difficulty group");
                            chain = difficulty_chain(fork);
                        } catch (const Missing &) {
                            skipped += rows.size();
                            continue;
                        } catch (const std::exception &e) {
                            fail(name + " " + fork, e);
                            continue;
                        }
                        for (auto &[id, row] : rows.items()) {
                            try {
                                difficulty_case(row, chain);
                                ++passed;
                            } catch (const std::exception &e) {
                                fail(name + " " + fork + " " + id, e);
                            }
                        }
                    }
                    continue;
                }
                try {
                    Chain c;
                    try {
                        c = Chain::fixture(test);
                    } catch (const Missing &) {
                        ++skipped;
                        continue;
                    }
                    const Allocation *group = nullptr;
                    if (test.contains("preHash")) {
                        auto found = allocations.find(str(test.at("preHash")));
                        require(found != allocations.end(),
                                "run Engine X with its pre_alloc directory");
                        group = found->second;
                    }
                    check_case(test, c, engine, group, mode, counts);
                    if (test.contains("syncPayload"))
                        sync_case(test);
                    ++passed;
                } catch (const std::exception &e) {
                    fail(name, e);
                }
            }
        } catch (const std::exception &e) {
            fail(paths[i].string(), e);
        }
    });
    if (mode == FixtureMode::EngineSync)
        std::cout << "Sync targets: " << counts.valid << " valid, " << counts.invalid << " invalid, "
                  << counts.unavailable << " unavailable, " << counts.rpc_only << " RPC-only graphs\n";
    std::cout << passed << " passed, " << failed << " failed, " << skipped << " skipped in "
              << paths.size() << " files\n";
    return failed || !passed;
}
} // namespace eth

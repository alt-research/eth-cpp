#include "block.hpp"
#include "node.hpp"
#include "history.hpp"
#include <iostream>
#include <chrono>
#include <filesystem>
#include <atomic>
#include <future>
#include <thread>
#include <condition_variable>
namespace eth {
int run(int argc, char **argv) {
    if (argc < 2)
        throw Invalid("use replay, history, sync, audit, orbit, fixtures or serve");
    std::string cmd = argv[1];
    if (cmd == "rpc-fixtures")
        return rpc_fixtures(argc, argv);
    if (cmd == "audit")
        return audit_orbit(argc, argv);
    if (cmd == "history")
        return import_history(argc, argv);
    if (cmd == "sync")
        return sync_chain(argc, argv);
    if (cmd == "serve")
        return serve(argc, argv);
    std::vector<std::string> paths;
    std::vector<std::string> samples;
    bool tip_receipts = false, in_memory = false;
    std::string_view devnet = "orb-devnet-1";
    unsigned jobs = 1;
    Chain c;
    std::string genesis;
    bool batch = false;
    auto mode = FixtureMode::Direct;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--network" && i + 1 < argc) {
            if (cmd == "orbit")
                devnet = argv[++i];
            else
                c = Chain::network(argv[++i]);
        } else if (cmd == "orbit" && arg == "--sample" && i + 1 < argc) {
            samples.emplace_back(argv[++i]);
        } else if (cmd == "orbit" && arg == "--tip-receipts") {
            tip_receipts = true;
        } else if (cmd == "orbit" && arg == "--in-memory") {
            in_memory = true;
        } else if (arg == "--genesis" && i + 1 < argc) {
            genesis = argv[++i];
            if (cmd != "orbit") {
                const auto spec = Json::parse(read_file(genesis));
                c = Chain::from_config(spec.at("config"), false,
                                       spec.contains("difficulty") ? u64(spec.at("difficulty")) : 0);
            }
        } else if (arg == "--jobs" && i + 1 < argc) {
            auto n = std::stoul(argv[++i]);
            require(n >= 1 && n <= 64, "jobs must be 1..64");
            jobs = unsigned(n);
        } else if (cmd == "fixtures" && (arg == "--engine-rpc" || arg == "--engine-sync")) {
            require(mode == FixtureMode::Direct, "choose one Engine fixture mode");
            mode = arg == "--engine-sync" ? FixtureMode::EngineSync : FixtureMode::EngineRpc;
        } else if (arg == "--batch")
            batch = true;
        else
            paths.push_back(arg);
    }
    if (cmd == "orbit") {
        require(!batch && !genesis.empty() && !paths.empty(),
                "usage: eth-cpp orbit --genesis genesis.json [--network DEVNET] [--jobs N] "
                "[--sample BLOCK.json] [--tip-receipts] [--in-memory] BLOCK0.json [BLOCK1.json ...]");
        return orbit_replay(genesis, paths, jobs, devnet, samples, tip_receipts, in_memory);
    }
    if (cmd == "fixtures" && paths.size() == 1)
        return fixtures(paths[0], jobs, mode);
    if (cmd != "replay" || paths.empty())
        throw Invalid("usage: eth-cpp replay [--batch] [--jobs N] [--network mainnet|hoodi|sepolia | "
                      "--genesis FILE] FILE...");
    const auto start = std::chrono::steady_clock::now();
    size_t passed = 0, failed = 0, missing = 0, txs = 0;
    uint64_t gas = 0;
    struct Outcome {
        std::optional<Report> result;
        std::string error;
        bool invalid = false;
    };
    std::vector<Outcome> results(paths.size());
    // Start the largest witnesses first. Workers claim the next file as soon
    // as they finish, while results stay indexed by the original argument order.
    std::vector<std::pair<uintmax_t, size_t>> order;
    if (batch && jobs > 1) {
        for (size_t i = 0; i < paths.size(); ++i) {
            std::error_code err;
            auto size = std::filesystem::file_size(paths[i], err);
            order.emplace_back(err ? 0 : size, i);
        }
        std::stable_sort(order.begin(), order.end(), [](auto a, auto b) { return a.first > b.first; });
    }
    std::atomic<size_t> next = 0;
    auto process = [&](size_t i, auto &&work) {
        auto &r = results[i];
        try {
            r.result = work();
        } catch (const Invalid &e) {
            r.error = e.what();
            r.invalid = true;
        } catch (const std::exception &e) {
            r.error = e.what();
        }
    };
    if (!batch && jobs > 1 && paths.size() > 1) {
        // One reader prepares the following witness while the caller executes
        // the current block. There is never more than one prefetched witness.
        std::mutex lock;
        std::condition_variable_any ready;
        std::optional<std::future<ReplayInput>> slot;
        std::jthread reader([&](std::stop_token stop) {
            for (size_t i = 0; i < paths.size(); ++i) {
                std::packaged_task<ReplayInput()> task(
                    [&, i] { return read_witness(paths[i], c, i == 0 ? jobs : 1); });
                {
                    std::unique_lock guard(lock);
                    if (!ready.wait(guard, stop, [&] { return !slot; }))
                        return;
                    slot.emplace(task.get_future());
                }
                ready.notify_one();
                task();
            }
        });
        for (size_t i = 0; i < paths.size(); ++i) {
            std::unique_lock guard(lock);
            ready.wait(guard, [&] { return slot.has_value(); });
            auto next_block = std::move(*slot);
            guard.unlock();
            next_block.wait();
            guard.lock();
            slot.reset();
            guard.unlock();
            ready.notify_one();
            process(i, [&] { return next_block.get().run(c, jobs - 1); });
        }
    } else if (order.empty()) {
        for (size_t i = 0; i < paths.size(); ++i)
            process(i, [&] { return read_witness(paths[i], c, jobs).run(c, jobs); });
    } else {
        auto workers = std::min<size_t>(jobs, order.size());
        parallel_for(workers, jobs, [&](size_t) {
            for (;;) {
                auto i = next.fetch_add(1, std::memory_order_relaxed);
                if (i >= order.size())
                    return;
                auto index = order[i].second;
                process(index, [&] { return read_witness(paths[index], c, 1).run(c, 1); });
            }
        });
    }
    for (size_t i = 0; i < paths.size(); ++i) {
        auto &v = results[i];
        if (!v.result) {
            std::cerr << paths[i] << (v.invalid ? " invalid: " : " unchecked: ") << v.error << "\n";
            if (v.invalid)
                ++failed;
            else
                ++missing;
            continue;
        }
        auto &r = *v.result;
        std::cout << r.number << " " << hex_data(r.hash) << " is valid, with " << r.gas << " gas\n";
        passed++;
        gas += r.gas;
        txs += r.txs;
    }
    const auto secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    std::cerr << passed << " passed, " << failed << " invalid, " << missing << " unchecked, " << txs
              << " transactions, " << gas << " gas in " << secs << " s, " << gas / 1e6 / secs
              << " Mgas/s\n";
    return failed || missing ? 1 : 0;
}
} // namespace eth
int main(int argc, char **argv) try { return eth::run(argc, argv); } catch (const eth::InUse &e) {
    std::cerr << e.what() << "\n";
    return 1;
} catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 2;
}

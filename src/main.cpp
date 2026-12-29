#include "block.hpp"
#include "node.hpp"
#include <iostream>
#include <chrono>
namespace eth {
int run(int argc, char **argv) {
    if (argc < 2)
        throw Invalid("use replay, fixtures or serve");
    std::string cmd = argv[1];
    if (cmd == "serve")
        return serve(argc, argv);
    std::vector<std::string> paths;
    unsigned jobs = 1;
    Chain c;
    bool batch = false;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--network" && i + 1 < argc)
            c = Chain::network(argv[++i]);
        else if (arg == "--jobs" && i + 1 < argc) {
            auto n = std::stoul(argv[++i]);
            require(n >= 1 && n <= 64, "jobs must be 1..64");
            jobs = unsigned(n);
        } else if (arg == "--batch")
            batch = true;
        else
            paths.push_back(arg);
    }
    if (cmd == "fixtures" && paths.size() == 1)
        return fixtures(paths[0], jobs);
    if (cmd != "replay" || paths.empty())
        throw Invalid(
            "usage: eth-cpp replay [--batch] [--jobs N] [--network mainnet|hoodi|sepolia] FILE...");
    const auto start = std::chrono::steady_clock::now();
    size_t passed = 0, failed = 0, missing = 0, txs = 0;
    uint64_t gas = 0;
    struct Outcome {
        std::optional<Report> result;
        std::string error;
        bool invalid = false;
    };
    std::vector<Outcome> results(paths.size());
    parallel_for(paths.size(), batch ? jobs : 1, [&](size_t i) {
        auto &r = results[i];
        try {
            r.result = replay(paths[i], c, batch ? 1 : jobs);
        } catch (const Invalid &e) {
            r.error = e.what();
            r.invalid = true;
        } catch (const std::exception &e) {
            r.error = e.what();
        }
    });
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
int main(int argc, char **argv) try { return eth::run(argc, argv); } catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 2;
}

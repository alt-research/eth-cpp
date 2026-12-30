// Signature fixtures from execution-specs and eth-rattle. No signing keys needed.
#include "../src/frame.hpp"
#include <iostream>
#include <sstream>

namespace {
using namespace eth;

void legacy(View key, View message, View signature, bool expected) {
    require(key.size() == 36 && message.size() == 32 && signature.size() == 5646,
            "unexpected devnet 0 vector");
    const auto hash = digest(key);
    const View commitment{hash.bytes, sizeof(hash.bytes)};
    const auto proof = bytes{key} + bytes{signature};
    require(frame_sphincs_devnet0(commitment, message, proof) == expected, "devnet 0 signature");
    require(!frame_sphincs(key, message, signature), "devnet 0 accepted as devnet 1");
    require(!frame_sphincs_devnet0(commitment, message, signature), "missing public key");
    require(!frame_sphincs_devnet0(message, message, proof), "wrong key commitment");
}

void rattle(const std::string &file, bool current) {
    std::istringstream in(read_file(file));
    std::string key, message, word, signature;
    in >> key >> message;
    while (in >> word)
        signature += word;
    auto k = unhex(key), m = unhex(message), s = unhex(signature);
    if (current) {
        require(frame_sphincs(k, m, s), "devnet 1 signature");
        require(!frame_sphincs_devnet0(k, m, s), "devnet 1 accepted as devnet 0");
    } else
        legacy(k, m, s, true);
}
} // namespace

int main(int argc, char **argv) try {
    using namespace eth;
    require(argc == 4, "expected legacy and current EELS vectors, then eth-rattle checkout");
    for (int version = 0; version < 2; ++version) {
        auto vectors = Json::parse(read_file(argv[1 + version]));
        require(vectors.is_array() && vectors.size() == 6, "wrong EELS release");
        unsigned valid = 0;
        for (const auto &v : vectors) {
            const auto msg = data_of(v.at("message"));
            const bool expected = v.at("valid");
            if (version == 0) {
                require(msg.size() == 36 && msg.substr(32) == bytes(4, 0), "devnet 0 padding");
                legacy(data_of(v.at("publicKey")), msg.substr(0, 32), data_of(v.at("signature")),
                       expected);
            } else {
                auto key = data_of(v.at("publicKey")), sig = data_of(v.at("signature"));
                require(key.size() == 40 && msg.size() == 40 && sig.size() == 6772,
                        "unexpected devnet 1 vector");
                require(frame_sphincs(key, msg, sig) == expected, "devnet 1 signature");
                require(!frame_sphincs_devnet0(key, msg, sig), "devnet 1 accepted as devnet 0");
            }
            std::cout << "version " << version << " " << str(v.at("name")) << " validity matched "
                      << expected << '\n';
            valid += expected;
        }
        require(valid == 3, "missing EELS controls");
    }
    const auto base = std::string(argv[3]) + "/crates/sphincs/tests/";
    rattle(base + "signature144.txt", false);
    rattle(base + "signature160.txt", true);
    std::cout << "Both eth-rattle signatures and schedule separation passed\n";
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}

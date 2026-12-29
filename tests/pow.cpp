#include "block.hpp"
#include "difficulty.hpp"
#include "pow.hpp"
#include <filesystem>
#include <iostream>

namespace {
using namespace eth;

// Historical mainnet RLP from clients pinned by references.lock. These
// vectors are embedded so CTest does not require a reference checkout.
// Nimbus portal/tests/blocks/mainnet_blocks_selected.json. Blocks 1-3
// have no transactions. Block 3 includes a competing height-one ommer.
constexpr auto block1 =
    "f90216f90211a0d4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3a01dcc4de8de"
    "c75d7aab85b567b6ccd41ad312451b948a7413f0a142fd40d493479405a56e2d52c817161883f50c441c3228cf"
    "e54d9fa0d67e4d450343046425ae4271474353857ab860dbc0a1dde64b41b5cd3a532bf3a056e81f171bcc55a6"
    "ff8345e692c0f86e5b48e01b996cadc001622fb5e363b421a056e81f171bcc55a6ff8345e692c0f86e5b48e01b"
    "996cadc001622fb5e363b421b90100000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "008503ff80000001821388808455ba422499476574682f76312e302e302f6c696e75782f676f312e342e32a096"
    "9b900de27b6ac6a67742365dd65f55a0526c41fd18e1b16f1a1215c2e66f5988539bd4979fef1ec4c0c0";
constexpr auto block2 =
    "f9021df90218a088e96d4537bea4d9c05d12549907b32561d3bf31f45aae734cdc119f13406cb6a01dcc4de8de"
    "c75d7aab85b567b6ccd41ad312451b948a7413f0a142fd40d4934794dd2f1e6e498202e86d8f5442af596580a4"
    "f03c2ca04943d941637411107494da9ec8bc04359d731bfd08b72b4d0edcbd4cd2ecb341a056e81f171bcc55a6"
    "ff8345e692c0f86e5b48e01b996cadc001622fb5e363b421a056e81f171bcc55a6ff8345e692c0f86e5b48e01b"
    "996cadc001622fb5e363b421b90100000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "008503ff00100002821388808455ba4241a0476574682f76312e302e302d30636463373634372f6c696e75782f"
    "676f312e34a02f0790c5aa31ab94195e1f6443d645af5b75c46c04fbf9911711198a0ce8fdda88b853fa261a86"
    "aa9ec0c0";
constexpr auto block3 =
    "f90434f90218a0b495a1d7e6663152ae92708da4843337b958146015a2802f4193a410044698c9a06b17b938c6"
    "e4ef18b26ad81b9ca3515f27fd9c4e82aac56a1fd8eab288785e41945088d623ba0fcf0131e0897a91734a4d83"
    "596aa0a076ab0b899e8387436ff2658e2988f83cbf1af1590b9fe9feca3714f8d1824940a056e81f171bcc55a6"
    "ff8345e692c0f86e5b48e01b996cadc001622fb5e363b421a056e81f171bcc55a6ff8345e692c0f86e5b48e01b"
    "996cadc001622fb5e363b421b90100000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "008503fe802ffe03821388808455ba4260a0476574682f76312e302e302d66633739643332642f6c696e75782f"
    "676f312e34a065e12eec23fe6555e6bcdb47aa25269ae106e5f16b54e1e92dcee25e1c8ad037882e9344e0cbde"
    "83cec0f90215f90212a0d4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3a01dcc"
    "4de8dec75d7aab85b567b6ccd41ad312451b948a7413f0a142fd40d4934794c8ebccc5f5689fa8659d83713341"
    "e5ad19349448a01e6e030581fd1873b4784280859cd3b3c04aa85520f08c304cf5ee63d3935adda056e81f171b"
    "cc55a6ff8345e692c0f86e5b48e01b996cadc001622fb5e363b421a056e81f171bcc55a6ff8345e692c0f86e5b"
    "48e01b996cadc001622fb5e363b421b90100000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000008503ff80000001821388808455ba42429a59617465732052616e64616c6c202d2045746865724e696e"
    "6a61a0f8c94dfe61cf26dcdf8cffeda337cf6a903d65c449d7691a022837f6e2d994598868b769c5451a7aea";

// Erigon execution/types/testdata/headers-mainnet-01894.rlp, first header
// and the following header's parent hash. The London base fee is present.
constexpr auto london =
    "f90215a062df83e32b76aff1496a6dcb7e1ef2533468a60133965c6c1b7c63edd6d993bea01dcc4de8dec75d7a"
    "ab85b567b6ccd41ad312451b948a7413f0a142fd40d4934794ea674fdde714fd979de3edf0f56aa9716b898ec8"
    "a0f98eccd633638ce22f69384ad75a41fc9ea34d8bf8c9fb49db5d96264ef3f256a06be6332f12ad794b0a1ef7"
    "bab6bde6f1689d9676eba562f55bddac66f3331094a01eaaada1664dc0ac267098cdcc8d2a2061c54d7251168b"
    "1613b2c2b894a5d37fb901009b2b750be74669a2d6b5b73d8453932ba8f03f06da2bf71cca1beaabdeccf18ad5"
    "f35b633a320ef772d8ff38f601593b4300c1285e5e7995d2785bbe78fe63ecfc0eeb66d2e7a53e6aae1b8b19f7"
    "e4f4c8bf19a44fc2d2796ea6ff39e945cfec7b049cb057b3dabe1b4cf0cf08a86e4bffea9f474c5bfd46571bcb"
    "f785cf7e8f9eed6902fbef7e5ccf7b2e82acdc5d9fc79affef71dbee9b9fb154f9ff7d8d3eeadea39f9d276ebf"
    "8fdec0ee1f6265a6f747c7bdcc77d6bf7dff678f6c5f30f57f71ac3efcf4f1b6fa762d534ff95d0c8553abf70d"
    "8a777a3f95ff4e4caf6baddffafdac8eb5aa9a75ac5fb31f9eca42dd03f50cc77db7db4149cff1c6a2f87b872b"
    "50aa7a80874f83ecc0008401caa85f8401812e9a84631e02848c617369612d65617374322d38a0ac98c8834ee4"
    "027b40c14aaa9990bdd3cf02c407731896562c88e14af7641a7d889bc59b63d1186024850398ad99a5";
constexpr auto london_hash = "0x497d4f7cd54fae7511fc5cd7b835608324482ded03fd7f5e0013ee3aeb7fd934";

template <typename F> void reject(F check) {
    try {
        check();
    } catch (const Invalid &) {
        return;
    }
    throw std::runtime_error("accepted invalid PoW input");
}

void difficulty() {
    using R = Revision;
    Chain c;
    c.muir = 9'200'000;
    c.arrow = 13'773'000;
    c.gray = 15'050'000;
    const auto parent = uint256{1} << 192;
    auto bomb = [&](R rev, uint64_t height, unsigned exponent) {
        require(pow_difficulty(c, rev, height, 9, parent, false) == parent + (uint256{1} << exponent),
                "bomb delay");
    };
    bomb(R::ISTANBUL, c.muir - 1, 39);
    bomb(R::ISTANBUL, c.muir, 0);
    bomb(R::LONDON, c.arrow - 1, 38);
    bomb(R::LONDON, c.arrow, 28);
    bomb(R::LONDON, c.gray - 1, 41);
    bomb(R::LONDON, c.gray, 34);
    require(pow_difficulty(c, R::FRONTIER, 200000, 13, 131072, false) == 131072,
            "minimum after difficulty bomb");
    require(pow_difficulty(c, R::HOMESTEAD, 1, UINT64_MAX, parent, false) ==
                parent - 99 * (parent >> 11),
            "wide timestamp or negative adjustment");
    require(pow_difficulty(c, R::HOMESTEAD, 25'700'000, 10, parent, false) ==
                parent + (uint256{1} << 255),
            "largest bomb exponent");
    reject([&] { pow_difficulty(c, R::FRONTIER, 25'800'000, 13, 131072, false); });
    reject([&] { pow_difficulty(c, R::FRONTIER, 1, 1, ~uint256{}, false); });
    reject([&] { pow_difficulty(c, R::HOMESTEAD, 25'700'000, 10, uint256{1} << 255, false); });
}

void frontier() {
    Chain c;
    c.fixed_rules = Rules{Revision::FRONTIER, {0, 0, 1}};
    auto one = Block::decode(unhex(block1), c);
    auto two = Block::decode(unhex(block2), c);
    auto three = Block::decode(unhex(block3), c);
    require(one.h.number == 1 && three.uncles.size() == 1 && three.uncles[0].number == 1,
            "expected historical mainnet blocks");
    validate_header(two.h, one.h, c);
    validate_header(three.h, two.h, c);
    parallel_for(3, 3, [&](size_t i) { validate_pow_seals(i == 0 ? one : (i == 1 ? two : three)); });

    auto corrupt = [&](auto change) {
        auto h = one.h;
        change(h);
        reject([&] { validate_pow_seal(h); });
    };
    corrupt([](Header &h) { h.nonce[0] ^= 1; });
    corrupt([](Header &h) { h.nonce.pop_back(); });
    corrupt([](Header &h) { h.prev_randao.bytes[31] ^= 1; });
    corrupt([](Header &h) { h.extra_data[0] ^= 1; });
    corrupt([](Header &h) { ++h.difficulty; });
    corrupt([](Header &h) { h.difficulty = 0; });
    // At difficulty 1 a final-hash check alone would accept any mix.
    corrupt([](Header &h) { h.difficulty = 1; });
    corrupt([](Header &h) { h.number = 0; });
    corrupt([](Header &h) { h.number = INT64_MAX; });
    corrupt([](Header &h) { h.rev = Revision::PARIS; });
    three.uncles[0].nonce[7] ^= 1;
    reject([&] { validate_pow_seals(three); });
}

void london_epoch() {
    Chain c;
    c.fixed_rules = Rules{Revision::LONDON, {0, 0, 1}};
    auto h = Header::decode(unhex(london), c);
    require(h.number == 15515648 && hex_data(h.hash) == london_hash, "London vector");
    validate_pow_seal(h);
    ++h.base_fee;
    reject([&] { validate_pow_seal(h); });
}

// Optional offline integration with Nimbus tests/test_stateless. Both
// Frontier witnesses supply one parent, no ommers and legacy transactions.
void nimbus(const std::filesystem::path &dir, int64_t number, size_t txs, int64_t gas,
            std::string_view hash) {
    auto load = [&](std::string_view kind) {
        const auto name = "mainnet_" + std::to_string(number) + "_" + std::string(kind) + ".json";
        return Json::parse(read_file((dir / name).string()));
    };
    const auto doc = load("block"), witness = load("witness");
    Chain c;
    c.fixed_rules = Rules{Revision::FRONTIER, {0, 0, 1}};
    Block block;
    block.h = Header::from_json(doc, c);
    require(doc.at("uncles").empty() && witness.at("headers").size() == 1, "unexpected Nimbus witness");
    for (const auto &tx : doc.at("transactions")) {
        require(u64(tx.at("type")) == 0, "expected a legacy transaction");
        const auto to = tx.at("to").is_null() ? bytes{} : data_of(tx.at("to"));
        auto raw =
            rlp::encode_tuple(u64(tx.at("nonce")), quantity(tx.at("gasPrice")), u64(tx.at("gas")), to,
                              quantity(tx.at("value")), data_of(tx.at("input")), u64(tx.at("v")),
                              quantity(tx.at("r")), quantity(tx.at("s")));
        require(digest(raw) == field<Hash>(tx.at("hash")), "Nimbus transaction hash");
        block.txs.push_back(std::move(raw));
    }
    ReplayInput input;
    input.block = Block::decode(block.encode(), c);
    input.parent = Header::from_json(witness.at("headers").at(0), c);
    input.history.hashes[input.parent.number] = input.parent.hash;
    input.store.witness_only = true;
    for (auto key : {"state", "codes"})
        for (const auto &row : witness.at(key)) {
            auto value = data_of(row);
            input.store.known.try_emplace(digest(value), std::move(value));
        }
    validate_pow_seal(input.parent);
    validate_pow_seals(input.block);
    const auto report = input.run(c, 2);
    require(report.number == number && report.txs == txs && report.gas == gas &&
                hex_data(report.hash) == hash,
            "wrong Nimbus replay result");
    std::cout << "Nimbus mainnet " << number << " " << hash << " txs=" << txs << " gas=" << gas << "\n";
}
} // namespace

int main(int argc, char **argv) try {
    if (argc == 3 && std::string_view{argv[1]} == "--nimbus") {
        nimbus(argv[2], 100, 0, 0,
               "0xdfe2e70d6c116a541101cecbb256d7402d62125f6ddc9b607d49edc989825c64");
        nimbus(argv[2], 73141, 3, 231648,
               "0xd24707ed7813e6fdbd8bdf8bbb9847639884f5fe72c3cbe2b3f754f4d58799fd");
        return 0;
    }
    eth::require(argc == 1, "usage: pow-tests [--nimbus TEST_STATELESS_DIR]");
    difficulty();
    frontier();
    london_epoch();
    frontier(); // The previous epoch remains safe to share after switching.
    std::cout << "mainnet Ethash seals, ommers and London base fee verified\n";
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}

#include "node.hpp"
#include <zlib.h>
#include <set>

namespace eth {
// EIP-2124 feeds each distinct post-genesis fork in order. All block forks
// precede timestamp forks, including bomb delays with no EVM revision change.
void PeerForks::configure(const Hash &genesis, const Header &head, const std::set<uint64_t> &blocks,
                          const std::set<uint64_t> &times) {
    // Before Osaka blob transactions require the complete ETH/71 wrapper.
    max_eth = head.rev < Revision::OSAKA ? 71 : 72;
    timestamp = uint64_t(head.timestamp);
    schedule.clear();
    auto crc = crc32(0, genesis.bytes, 32);
    auto record = [&](uint64_t next) {
        bytes sum(4, 0);
        intx::be::unsafe::store(sum.data(), uint32_t(crc));
        schedule.push_back({std::move(sum), next});
        uint8_t encoded[8];
        intx::be::unsafe::store(encoded, next);
        crc = crc32(crc, encoded, sizeof(encoded));
    };
    for (auto fork : blocks)
        record(fork);
    for (auto fork : times)
        record(fork);
    record(0);
    active = 0;
    while (active < blocks.size() && schedule[active].next <= uint64_t(head.number))
        ++active;
    position = uint64_t(head.number);
    if (active == blocks.size() && !times.empty()) {
        position = timestamp;
        while (schedule[active].next && schedule[active].next <= timestamp)
            ++active;
    }
    current = rlp::encode_tuple(schedule[active].checksum, schedule[active].next);
}

bool PeerForks::accepts(View encoded) const {
    if (schedule.empty())
        return false;
    auto fields = single_list(encoded);
    auto checksum = take(fields);
    uint64_t next{};
    if (checksum.is_list || checksum.payload.size() != 4 || !rlp::decode(fields, next) ||
        !fields.empty())
        return false;
    // EIP-2124 with Geth's time-fork extension. Peers on the same fork
    // can know different future schedules until an advertised fork passes.
    if (checksum.payload == View(schedule[active].checksum)) {
        constexpr uint64_t timestamp_threshold = 1438269973;
        return !next || (next > position && (next <= timestamp_threshold || next > timestamp));
    }
    for (size_t i = 0; i < schedule.size(); ++i) {
        if (checksum.payload == View(schedule[i].checksum))
            return i > active || next == schedule[i].next;
    }
    return false;
}

Json Database::configuration(PeerForks *forks) {
    auto genesis = header(canonical(0));
    auto head = header(tag("latest"));
    auto first = uint64_t(genesis.timestamp), now = uint64_t(head.timestamp);
    std::set<uint64_t> blocks, times;
    for (auto &[name, value] : config.items()) {
        if (value.is_null())
            continue;
        if (name.ends_with("Block") && name != "terminalBlock" && u64(value) > 0)
            blocks.insert(u64(value));
        if (name.ends_with("Time") && u64(value) > first)
            times.insert(u64(value));
    }
    auto crc = crc32(0, genesis.hash.bytes, 32);
    auto feed = [&](uint64_t value) {
        uint8_t encoded[8];
        intx::be::unsafe::store(encoded, value);
        crc = crc32(crc, encoded, sizeof(encoded));
    };
    for (auto n : blocks)
        feed(n);
    if (forks)
        forks->configure(genesis.hash, head, blocks, times);
    auto describe = [&](uint64_t t) {
        auto rule = chain.at(t);
        auto rev = rule.rev;
        using R = Revision;
        uint8_t fork[4];
        intx::be::unsafe::store(fork, uint32_t(crc));
        Json schedule = nullptr;
        if (rev >= R::CANCUN)
            schedule = {{"target", rule.blob.target},
                        {"max", rule.blob.max},
                        {"baseFeeUpdateFraction", rule.blob.base_fee_update_fraction}};
        Json pre = Json::object(), system = Json::object();
        constexpr const char *names[] = {"ECREC",
                                         "SHA256",
                                         "RIPEMD160",
                                         "ID",
                                         "MODEXP",
                                         "BN254_ADD",
                                         "BN254_MUL",
                                         "BN254_PAIRING",
                                         "BLAKE2F",
                                         "KZG_POINT_EVALUATION",
                                         "BLS12_G1ADD",
                                         "BLS12_G1MSM",
                                         "BLS12_G2ADD",
                                         "BLS12_G2MSM",
                                         "BLS12_PAIRING_CHECK",
                                         "BLS12_MAP_FP_TO_G1",
                                         "BLS12_MAP_FP2_TO_G2"};
        auto count = rev >= R::PRAGUE ? 17 : rev >= R::CANCUN ? 10 : 9;
        for (int i = 0; i < count; i++) {
            Address addr{};
            addr.bytes[19] = uint8_t(i + 1);
            pre[names[i]] = hex_data(addr);
        }
        if (rev >= R::OSAKA)
            pre["P256VERIFY"] = "0x0000000000000000000000000000000000000100";
        if (rev >= R::CANCUN)
            system["BEACON_ROOTS_ADDRESS"] = "0x000f3df6d732807ef1319fb7b8bb8522d0beac02";
        if (rev >= R::PRAGUE) {
            system["DEPOSIT_CONTRACT_ADDRESS"] =
                hex_data(config.contains("depositContractAddress")
                             ? field<Address>(config.at("depositContractAddress"))
                             : Address{});
            system["CONSOLIDATION_REQUEST_PREDEPLOY_ADDRESS"] =
                "0x0000bbddc7ce488642fb579f8b00f3a590007251";
            system["HISTORY_STORAGE_ADDRESS"] = "0x0000f90827f1c53a10cb7a02335b175320002935";
            system["WITHDRAWAL_REQUEST_PREDEPLOY_ADDRESS"] =
                "0x00000961ef480eb55e80d19ad83579a64c007002";
        }
        if (rev >= R::AMSTERDAM) {
            system["BUILDER_DEPOSIT_CONTRACT_ADDRESS"] = "0x0000bff46984e3725691fa540a8c7589300d8282";
            system["BUILDER_EXIT_CONTRACT_ADDRESS"] = "0x000064d678505ad48f8ccb093bc65613800e8282";
        }
        if (rule.bogota) {
            system["VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS"] =
                chain.legacy_queues ? "0x0000a087e18201adfab5f03b33cb571f7e158344"
                                    : "0x8874c93c00294137fc7f76089058d1cdf40a8483";
            system["BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS"] =
                chain.legacy_queues ? "0x00001d225e8c1148b8f9c412a514727f9808ee20"
                                    : "0xb02e5e352e1abbd14ebb6968110cac90270b8483";
        }
        return Json{{"activationTime", t <= first ? 0 : t}, {"chainId", qty(chain.id)},
                    {"forkId", hex_data({fork, 4})},        {"blobSchedule", std::move(schedule)},
                    {"systemContracts", std::move(system)}, {"precompiles", std::move(pre)}};
    };
    auto active = first;
    auto i = times.begin();
    while (i != times.end() && *i <= now) {
        active = *i++;
        feed(active);
    }
    Json response = {{"current", describe(active)}, {"next", nullptr}, {"last", nullptr}};
    for (; i != times.end(); ++i) {
        feed(*i);
        if (response["next"].is_null())
            response["next"] = describe(*i);
        if (*i == *times.rbegin())
            response["last"] = describe(*i);
    }
    return response;
}
} // namespace eth

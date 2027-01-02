#include "block.hpp"
#include <simdjson.h>
namespace eth {
ReplayInput read_witness(const std::string &path, const Chain &chain, unsigned jobs) {
    // Keep the worker's DOM storage, but release the padded source as
    // soon as the DOM owns its decoded strings.
    thread_local simdjson::dom::parser parser(512 * 1024 * 1024);
    simdjson::dom::element doc;
    if (path.ends_with(".gz")) {
        auto input = read_file(path);
        doc = parser.parse(input).value();
    } else {
        auto input = simdjson::padded_string::load(path).value();
        doc = parser.parse(input).value();
    }
    auto w = doc["witness"].get_object().value();
    auto b = Block::decode(unhex(doc["block"].get_string().value()), chain);
    History history;
    std::optional<Header> parent;
    const auto headers = w["headers"].get_array().value();
    for (auto value : headers) {
        auto ancestor = Header::from_json(Json::parse(simdjson::minify(value)), chain);
        if (parent && (parent->hash != ancestor.parent_hash || ancestor.number - 1 != parent->number))
            throw Missing("disconnected witness headers");
        history.hashes[ancestor.number] = ancestor.hash;
        parent = std::move(ancestor);
    }
    if (!parent || parent->hash != b.h.parent_hash)
        throw Missing("no matching parent");
    const auto state = w["state"].get_array().value();
    const auto codes = w["codes"].get_array().value();
    const auto count = state.size() + codes.size();
    Store store;
    store.witness_only = true;
    store.known.reserve(count);
    if (jobs <= 1 || count < 2) {
        // A single worker can populate the store directly, without keeping
        // one encoded view and a second (hash, data) row per entry.
        for (auto objects : {state, codes}) {
            for (auto item : objects) {
                auto data = unhex(item.get_string().value());
                const auto hash = digest(data);
                store.known.try_emplace(hash, std::move(data));
            }
        }
    } else {
        std::vector<std::string_view> encoded;
        encoded.reserve(count);
        for (auto objects : {state, codes})
            for (auto item : objects)
                encoded.emplace_back(item.get_string().value());
        std::vector<std::pair<Hash, bytes>> rows(encoded.size());
        parallel_for(rows.size(), jobs, [&](size_t i) {
            auto &[hash, data] = rows[i];
            data = unhex(encoded[i]);
            hash = digest(data);
        });
        for (auto &[hash, data] : rows)
            store.known.try_emplace(hash, std::move(data));
    }
    return {std::move(b), std::move(*parent), std::move(history), std::move(store)};
}
Report ReplayInput::run(const Chain &chain, unsigned jobs) {
    execute(store, history, parent, block, chain, jobs);
    return {block.h.number, block.h.hash, block.h.gas_used, block.txs.size()};
}
} // namespace eth

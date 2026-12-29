#include "block.hpp"
#include <simdjson.h>
namespace eth {
ReplayInput read_witness(const std::string &path, const Chain &chain, unsigned jobs) {
    // Reuse the DOM and the padded read buffer across witnesses on this worker.
    thread_local simdjson::dom::parser parser(512 * 1024 * 1024);
    simdjson::dom::element doc;
    if (path.ends_with(".gz")) {
        auto input = read_file(path);
        doc = parser.parse(input).value();
    } else {
        doc = parser.load(path).value();
    }
    auto w = doc["witness"].get_object().value();
    auto raw = unhex(doc["block"].get_string().value());
    auto b = Block::decode(raw, chain);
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
    std::vector<std::string_view> encoded;
    for (auto key : {"state", "codes"}) {
        const auto objects = w[key].get_array().value();
        for (auto v : objects)
            encoded.emplace_back(v.get_string().value());
    }
    std::vector<std::pair<Hash, bytes>> rows(encoded.size());
    parallel_for(rows.size(), jobs, [&](size_t i) {
        auto &[hash, data] = rows[i];
        data = unhex(encoded[i]);
        hash = digest(data);
    });
    Store store;
    store.witness_only = true;
    store.known.reserve(rows.size());
    for (auto &[hash, data] : rows)
        store.known.try_emplace(hash, std::move(data));
    return {std::move(b), std::move(*parent), std::move(history), std::move(store)};
}
Report ReplayInput::run(const Chain &chain, unsigned jobs) {
    execute(store, history, parent, block, chain, jobs);
    return {block.h.number, block.h.hash, block.h.gas_used, block.txs.size()};
}
} // namespace eth

#include "block.hpp"
#include <simdjson.h>
#include <algorithm>
#include <array>
#include <bit>
#include <climits>
#include <cstdio>
#include <cstring>
#include <memory>

namespace eth {
namespace {
// Mirror padded_string::load, but keep a medium-sized allocation per
// reader for sequential decoding. The view expires at the next read on
// this thread or when the caller releases its one-off buffer.
std::string_view read_plain(const std::string &path, unsigned jobs, simdjson::padded_string &owned) {
#ifdef __linux__
    if (jobs <= 1) {
        struct CloseFile {
            void operator()(std::FILE *stream) const noexcept { std::fclose(stream); }
        };
        std::unique_ptr<std::FILE, CloseFile> file(std::fopen(path.c_str(), "rb"));
        if (!file || std::fseek(file.get(), 0, SEEK_END) != 0)
            throw simdjson::simdjson_error(simdjson::IO_ERROR);
        const auto end = std::ftell(file.get());
        if (end < 0 || end == LONG_MAX || std::fseek(file.get(), 0, SEEK_SET) != 0)
            throw simdjson::simdjson_error(simdjson::IO_ERROR);
        const auto length = size_t(end);
        thread_local simdjson::padded_string scratch;
        constexpr size_t max_keep = 32u << 20;
        auto *input = &owned;
        if (length >= (1u << 20) && length <= max_keep) {
            if (scratch.size() < length || !scratch.data())
                scratch = simdjson::padded_string(std::bit_ceil(length));
            if (scratch.data())
                input = &scratch;
        } else if (length > max_keep)
            scratch = simdjson::padded_string{};
        if (input == &owned)
            owned = simdjson::padded_string(length);
        if (!input->data())
            throw simdjson::simdjson_error(simdjson::MEMALLOC);
        const auto n = std::fread(input->data(), 1, length, file.get());
        if (std::fclose(file.release()) != 0 || n != length)
            throw simdjson::simdjson_error(simdjson::IO_ERROR);
        // Shorter inputs must have their own clean padding. No stale
        // bytes from a previous witness may be visible to the parser.
        std::memset(input->data() + length, 0, simdjson::SIMDJSON_PADDING);
        return {input->data(), length};
    }
#else
    (void)jobs;
#endif
    owned = simdjson::padded_string::load(path).value();
    return {owned.data(), owned.size()};
}

// Borrow flat hex arrays only when both keys are unambiguous. Keep their
// brackets in the DOM so the normal parser checks the surrounding grammar.
using Groups = std::array<std::string_view, 2>;
std::optional<Groups> split_witness(std::string_view text, std::string &meta) {
    constexpr std::array<std::string_view, 2> keys{R"("state")", R"("codes")"};
    Groups groups;
    for (size_t i = 0; i < groups.size(); ++i) {
        auto pos = text.find(keys[i]);
        if (pos == text.npos)
            return {};
        auto tail = text.substr(pos + keys[i].size());
        if (!tail.starts_with(":[") && !tail.starts_with(": ["))
            return {};
        tail.remove_prefix(tail[1] == '[' ? 2 : 3);
        const auto end = tail.find(']');
        if (end == text.npos)
            return {};
        groups[i] = tail.substr(0, end);
    }
    auto [a, b] = groups;
    if (a.data() > b.data())
        std::swap(a, b);
    if (a.data() + a.size() >= b.data())
        return {};
    meta.reserve(text.size() - a.size() - b.size());
    meta.append(text.data(), a.data());
    meta.append(a.data() + a.size(), b.data());
    meta.append(b.data() + b.size(), text.data() + text.size());
    // Escaped keys or a second occurrence could point at another array.
    if (meta.find('\\') != meta.npos)
        return {};
    for (const auto key : keys) {
        const auto pos = meta.find(key);
        if (pos == meta.npos || meta.find(key, pos + 1) != meta.npos)
            return {};
    }
    return groups;
}

ReplayInput decode_witness(simdjson::dom::element doc, const Chain &chain, unsigned jobs,
                           const Groups *plain = nullptr) {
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
    if (plain) {
        require(count == 0, "not compact witness arrays");
        // Both slices fit in one input of at most 512 MiB. Narrow lanes
        // suffice for the count even if every input byte is a comma.
        uint32_t entries = 0;
        for (auto group : *plain) {
            entries += !group.empty();
            for (char c : group)
                entries += c == ',';
        }
        require(entries <= 262144, "not compact witness arrays");
        store.known.reserve(entries);
        // The only accepted interiors are empty or comma-separated quoted
        // strings. unhex checks every byte, so control bytes, escapes and
        // non-ASCII text cannot bypass the ordinary JSON/hex validation.
        for (auto group : *plain) {
            while (!group.empty()) {
                require(group.front() == '"', "expected hex string");
                group.remove_prefix(1);
                const auto end = group.find('"');
                require(end != group.npos, "unterminated hex string");
                auto data = unhex(group.substr(0, end));
                const auto hash = digest(data);
                store.known.try_emplace(hash, std::move(data));
                group.remove_prefix(end + 1);
                if (group.empty())
                    break;
                require(group.starts_with(','), "expected comma");
                group.remove_prefix(1);
                if (group.starts_with(' '))
                    group.remove_prefix(1);
                require(!group.empty(), "trailing comma");
            }
        }
        return {std::move(b), std::move(*parent), std::move(history), std::move(store)};
    }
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
} // namespace

ReplayInput read_witness(const std::string &path, const Chain &chain, unsigned jobs) {
    // Reuse the parser between files. For large single-worker inputs,
    // decode plain hex straight from the source while it is still alive.
    thread_local simdjson::dom::parser parser(512 * 1024 * 1024);
    simdjson::dom::element doc;
    if (path.ends_with(".gz")) {
        auto input = read_file(path);
        doc = parser.parse(input).value();
    } else {
        simdjson::padded_string owned;
        const auto input = read_plain(path, jobs, owned);
        if (jobs <= 1 && input.size() >= (1u << 20) && input.size() <= (512u << 20)) {
            std::string meta;
            if (auto groups = split_witness(input, meta)) {
                try {
                    return decode_witness(parser.parse(meta).value(), chain, jobs, &*groups);
                } catch (const std::bad_alloc &) {
                    throw;
                } catch (const std::exception &) {
                    // Noncanonical arrays or malformed files must retain
                    // the original diagnostic and failure classification.
                }
            }
        }
        doc = parser.parse(input.data(), input.size(), false).value();
    }
    return decode_witness(doc, chain, jobs);
}
Report ReplayInput::run(const Chain &chain, unsigned jobs) {
    execute(store, history, parent, block, chain, jobs);
    return {block.h.number, block.h.hash, block.h.gas_used, block.txs.size()};
}
} // namespace eth

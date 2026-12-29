#pragma once
#include "core.hpp"
#include <bitset>

namespace eth {
// Use the same JSON lexer as ordinary RPC. Record a duplicate when inserting
// the decoded key, before the DOM would lose that fact. Each batch item has
// its own bit. No second parse or per-payload copy of the key set is needed.
struct RpcInput final : Json::json_sax_t {
    static constexpr size_t batch_limit = 32;
    Json request;
    std::bitset<batch_limit> repeated;

    explicit RpcInput(const std::string &text, bool authenticated) {
        if (!authenticated)
            request = Json::parse(text, nullptr, false);
        else if (!Json::sax_parse(text, static_cast<Json::json_sax_t *>(this)))
            request = Json::value_t::discarded;
    }

  private:
    // While reading a child we never append siblings, so its address remains
    // stable even for arrays. The lexer checks object key/value ordering.
    std::vector<Json *> parents;
    Json *member = nullptr;
    Json &slot() {
        if (parents.empty())
            return request;
        if (parents.back()->is_array())
            return parents.back()->emplace_back();
        return *member;
    }
    bool value(Json item) {
        slot() = std::move(item);
        return true;
    }
    bool enter(Json item) {
        auto &child = slot();
        child = std::move(item);
        parents.push_back(&child);
        return true;
    }
    bool leave() {
        parents.pop_back();
        return true;
    }
    bool null() override { return value(nullptr); }
    bool boolean(bool v) override { return value(v); }
    bool number_integer(number_integer_t v) override { return value(v); }
    bool number_unsigned(number_unsigned_t v) override { return value(v); }
    bool number_float(number_float_t v, const string_t &) override { return value(v); }
    bool string(string_t &v) override { return value(std::move(v)); }
    bool binary(binary_t &v) override { return value(std::move(v)); }
    bool start_object(size_t) override { return enter(Json::object()); }
    bool start_array(size_t) override { return enter(Json::array()); }
    bool end_object() override { return leave(); }
    bool end_array() override { return leave(); }
    bool key(string_t &name) override {
        auto &fields = parents.back()->get_ref<Json::object_t &>();
        auto [it, inserted] = fields.try_emplace(std::move(name));
        member = &it->second;
        if (!inserted) {
            const auto i = request.is_array() ? request.size() - 1 : 0;
            if (i < batch_limit)
                repeated.set(i);
        }
        return true;
    }
    bool parse_error(size_t, const std::string &, const Json::exception &) override { return false; }
};
} // namespace eth

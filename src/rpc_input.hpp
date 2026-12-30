#pragma once
#include "core.hpp"
#include <array>

namespace eth {
// Use the same JSON lexer as ordinary RPC. Record a duplicate when inserting
// the decoded key, before the DOM would lose that fact. Preserve the location
// for FCU, where malformed attributes are handled only after a valid choice.
struct RpcInput final : Json::json_sax_t {
    static constexpr size_t batch_limit = 32;
    Json request;
    enum class Duplicate : uint8_t { None, SecondArgument, Request };
    std::array<Duplicate, batch_limit> repeated{};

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
    bool inside_second_argument() const {
        // The current object may be nested, e.g. a withdrawal. While
        // reading it the active argument is the last element of params.
        const size_t root = request.is_array() ? 1 : 0;
        if (parents.size() < root + 3)
            return false;
        auto &item = *parents[root];
        auto params = item.find("params");
        return params != item.end() && &*params == parents[root + 1] && params->is_array() &&
               params->size() == 2;
    }
    bool key(string_t &name) override {
        auto &fields = parents.back()->get_ref<Json::object_t &>();
        auto [it, inserted] = fields.try_emplace(std::move(name));
        member = &it->second;
        if (!inserted) {
            const auto i = request.is_array() ? request.size() - 1 : 0;
            if (i < batch_limit && repeated[i] != Duplicate::Request)
                repeated[i] = inside_second_argument() ? Duplicate::SecondArgument : Duplicate::Request;
        }
        return true;
    }
    bool parse_error(size_t, const std::string &, const Json::exception &) override { return false; }
};
} // namespace eth

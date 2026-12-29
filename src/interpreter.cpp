#include "interpreter.hpp"
#include <cstring>

namespace eth {
thread_local bool trace_implicit_stop = false;
thread_local bool trace_interrupted = false;
AnalysisCache::Entry AnalysisCache::get(View code) {
    if (code.size() < 64 || code.size() > max_size)
        return {};
    // EVMC passes code bytes, without a verified code hash. This inexpensive
    // selector only chooses a set. Even a collision must match every byte.
    size_t bucket = code.size() ^ code[code.size() / 2] ^ code[code.size() - 13];
    auto &set = sets[bucket % sets.size()];
    size_t i = 0;
    Entry hit;
    for (; i < set.size() && set[i]; ++i) {
        auto previous = set[i]->code();
        if (previous.size() == code.size() &&
            std::memcmp(previous.data(), code.data(), code.size()) == 0) {
            hit = std::move(set[i]);
            break;
        }
    }
    if (!hit) {
        hit = std::make_shared<baseline::CodeAnalysis>(baseline::analyze(code));
        if (i == set.size())
            --i;
    }
    for (; i > 0; --i)
        set[i] = std::move(set[i - 1]);
    set[0] = hit;
    return hit;
}

namespace {
evmc_result execute_cached(evmc_vm *instance, VMContext &context, const evmc_host_interface *host,
                           evmc_host_context *host_context, Revision rev, const evmc_message *msg,
                           const uint8_t *code, size_t size) noexcept {
    if (msg->kind != EVMC_CREATE && msg->kind != EVMC_CREATE2) {
        thread_local AnalysisCache cache;
        // Keep the caller's code alive if a nested call evicts this entry.
        if (auto analysis = cache.get({code, size}))
            return baseline::execute(*static_cast<VM *>(instance), context, *host, host_context, rev,
                                     *msg, *analysis);
    }
    return baseline::execute(instance, context, host, host_context, rev, msg, code, size);
}
} // namespace
Interpreter::Interpreter() {
    vm.execute = execute_cached;
}
Interpreter &interpreter() {
    thread_local Interpreter instance;
    return instance;
}
} // namespace eth

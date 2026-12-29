#pragma once
#include "core.hpp"
#include <evmone/baseline.hpp>
#include <evmone/vm.hpp>
#include <evmone/vm_context.hpp>

namespace eth {
// Only padded bytecode and its JUMPDEST map. Neither depends on the block,
// caller, revision or address with the pinned evmone baseline interpreter.
class AnalysisCache {
    using Entry = std::shared_ptr<const baseline::CodeAnalysis>;
    std::array<std::array<Entry, 4>, 64> sets{};

  public:
    static constexpr size_t max_size = 32 * 1024;
    Entry get(View code);
};

// One context and analysis cache per execution thread across all entry points.
struct Interpreter {
    VM vm;
    VMContext context;
    Interpreter();
};
Interpreter &interpreter();
} // namespace eth

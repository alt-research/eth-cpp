#pragma once
#include "node.hpp"

namespace eth {
enum class EngineMethod { Attributes, NewPayload, GetPayload, GetBlobs };

// Called only after rejecting a version. The method families change versions
// at different forks, and getPayloadV2 also accepts Paris payloads.
inline RpcError unsupported_fork(const Chain &chain, EngineMethod method, unsigned version,
                                 uint64_t timestamp) {
    struct Fork {
        const char *name;
        std::optional<uint64_t> time;
    };
    const Fork paris{"PARIS", 0}, shanghai{"SHANGHAI", chain.shanghai},
        cancun{"CANCUN", chain.cancun}, prague{"PRAGUE", chain.prague},
        osaka{"OSAKA", chain.osaka}, amsterdam{"AMSTERDAM", chain.amsterdam},
        bogota{"BOGOTA", chain.bogota}, end{"", std::nullopt};
    auto describe = [&](Fork from, Fork until) -> Json {
        if (chain.fixed_rules)
            return nullptr;
        if (!from.time)
            return std::string(from.name) + " not configured";
        if (timestamp < *from.time)
            return std::string(from.name) + " configured to start at timestamp: " +
                   std::to_string(*from.time);
        if (until.time && timestamp >= *until.time)
            return "block timestamp " + std::to_string(timestamp) +
                   " is after the first unsupported milestone: " + until.name +
                   " at timestamp " + std::to_string(*until.time);
        return nullptr;
    };
    auto window = [&](std::initializer_list<Fork> forks) -> Json {
        if (!version || version >= forks.size())
            return nullptr;
        return describe(forks.begin()[version - 1], forks.begin()[version]);
    };
    Json detail;
    switch (method) {
    case EngineMethod::Attributes:
        detail = window({paris, shanghai, cancun, amsterdam, bogota, end});
        break;
    case EngineMethod::NewPayload:
        detail = window({paris, shanghai, cancun, prague, amsterdam, bogota, end});
        break;
    case EngineMethod::GetPayload:
        detail = window({paris, shanghai, cancun, prague, osaka, amsterdam, end});
        break;
    case EngineMethod::GetBlobs:
        detail = window({cancun, osaka});
        break;
    }
    return RpcError(-38005, "Unsupported fork", std::move(detail));
}
} // namespace eth

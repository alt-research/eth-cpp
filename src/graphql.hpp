#pragma once
#include "node.hpp"
namespace eth {
// Query-local post-state of a speculative child. Never published to the
// block database or placed in the Engine proposal cache.
struct GraphState {
    Header header;
    Store store;
};
// The caller serializes access to the node for the whole operation.
struct GraphResponse {
    int status;
    Json body;
};
GraphResponse graphql(Node &, const Json &);
} // namespace eth

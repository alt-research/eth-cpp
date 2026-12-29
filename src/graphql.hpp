#pragma once
#include "node.hpp"
namespace eth {
// The caller serializes access to the node for the whole operation.
struct GraphResponse {
    int status;
    Json body;
};
GraphResponse graphql(Node &, const Json &, bool legacy = false);
} // namespace eth

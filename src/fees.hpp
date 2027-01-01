#pragma once
#include "block.hpp"

namespace eth {
uint256 execution_fees(const Block &block, View receipts);
}

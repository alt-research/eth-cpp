#pragma once
#include <test/state/block.hpp>
#include <test/state/rlp_decode.hpp>
#include <test/utils/rlp.hpp>
#include <test/utils/rlp_encode.hpp>
#include <test/utils/mpt_hash.hpp>
#include <nlohmann/json.hpp>
#include <exception>
#include <functional>
#include <stdexcept>
#include <string>
#include <pthread.h>
#include <deque>
#include <unordered_map>

namespace eth {
using namespace evmone;
using namespace evmone::state;
using Json = nlohmann::json;
using View = bytes_view;
using Data = std::unordered_map<Hash, bytes>;

struct InUse : std::runtime_error {
    using runtime_error::runtime_error;
};
struct Invalid : std::runtime_error {
    using runtime_error::runtime_error;
};
struct Missing : std::runtime_error {
    using runtime_error::runtime_error;
};
inline void require(bool ok, const char *why) {
    if (!ok)
        throw Invalid(why);
}
std::string read_file(const std::string &path);
bytes unhex(std::string_view s);
std::string hex_data(View data);
inline std::string hex_data(const Bytes32 &h) {
    return hex_data({h.bytes, 32});
}
inline std::string hex_data(const Address &a) {
    return hex_data({a.bytes, 20});
}
template <class T> T fixed(View v) {
    T out{};
    require(v.size() == sizeof(out.bytes), "wrong data width");
    std::copy(v.begin(), v.end(), out.bytes);
    return out;
}
inline const std::string &str(const Json &j) {
    return j.get_ref<const std::string &>();
}
inline bytes data_of(const Json &j) {
    return unhex(str(j));
}
template <class T> T field(const Json &j) {
    return fixed<T>(data_of(j));
}
uint256 quantity(const Json &j);
uint64_t u64(const Json &j);
inline std::string qty(uint256 n) {
    return "0x" + intx::to_string(n, 16);
}
inline Hash digest(View v) {
    return keccak256({v.data(), v.size()});
}
inline bytes list(const bytes &body) {
    return rlp::internal::wrap_list(body);
}
struct Item {
    View raw, payload;
    bool is_list;
};
Item take(View &src);
inline View sublist(View &src) {
    auto i = take(src);
    require(i.is_list, "expected list");
    return i.payload;
}
inline View single_list(View v) {
    auto body = sublist(v);
    require(v.empty(), "trailing RLP");
    return body;
}
// EVM call frames use native recursion. The default pthread stack on Darwin
// is too small to run the full 1024 call levels on a background thread.
class Worker {
    std::function<void()> task;
    pthread_t thread{};

  public:
    explicit Worker(std::function<void()> fn);
    ~Worker();
    Worker(const Worker &) = delete;
    Worker &operator=(const Worker &) = delete;
};
template <typename F> void parallel_for(size_t size, unsigned jobs, F work) {
    if (jobs <= 1 || size < 2) {
        for (size_t i = 0; i < size; ++i)
            work(i);
        return;
    }
    jobs = static_cast<unsigned>(std::min<size_t>(jobs, size));
    std::vector<std::exception_ptr> errors(jobs);
    auto run = [&](size_t t) {
        try {
            for (size_t i = t; i < size; i += jobs)
                work(i);
        } catch (...) {
            errors[t] = std::current_exception();
        }
    };
    std::deque<Worker> workers;
    for (size_t t = 1; t < jobs; t++)
        workers.emplace_back([&, t] { run(t); });
    run(0);
    workers.clear();
    for (auto &ex : errors)
        if (ex)
            std::rethrow_exception(ex);
}
} // namespace eth

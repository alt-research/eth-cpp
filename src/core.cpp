#include "core.hpp"
#include <zlib.h>
#include <array>
#include <memory>
namespace eth {
std::string read_file(const std::string &path) {
    std::unique_ptr<gzFile_s, decltype(&gzclose)> f(gzopen(path.c_str(), "rb"), gzclose);
    if (!f)
        throw Missing("cannot open " + path);
    std::string out;
    std::array<char, 65536> buf;
    for (;;) {
        int n = gzread(f.get(), buf.data(), buf.size());
        if (n < 0 || (!n && !gzeof(f.get())))
            throw Missing("read failed " + path);
        if (!n)
            break;
        out.append(buf.data(), n);
        if (out.size() > 512 * 1024 * 1024)
            throw Missing("file larger than 512 MiB");
    }
    int err = 0;
    gzerror(f.get(), &err);
    if (err != Z_OK && err != Z_STREAM_END)
        throw Missing("incomplete file " + path);
    return out;
}
static constexpr auto digits = [] {
    std::array<uint8_t, 256> d{};
    d.fill(255);
    for (int i = 0; i < 10; ++i)
        d['0' + i] = i;
    for (int i = 0; i < 6; ++i)
        d['a' + i] = d['A' + i] = 10 + i;
    return d;
}();
bytes unhex(std::string_view s) {
    if (s.starts_with("0x"))
        s.remove_prefix(2);
    require(s.size() % 2 == 0, "odd hex data");
    bytes b(s.size() / 2, 0);
    unsigned bad = 0;
    for (size_t i = 0; i < b.size(); ++i) {
        unsigned a = digits[uint8_t(s[2 * i])], c = digits[uint8_t(s[2 * i + 1])];
        bad |= a | c;
        b[i] = static_cast<uint8_t>((a << 4) | c);
    }
    require(bad < 16, "bad hex data");
    return b;
}
std::string hex_data(View v) {
    constexpr char chars[] = "0123456789abcdef";
    std::string r(2 + 2 * v.size(), '0');
    r[1] = 'x';
    for (size_t i = 0; i < v.size(); ++i) {
        r[2 * i + 2] = chars[v[i] >> 4];
        r[2 * i + 3] = chars[v[i] & 15];
    }
    return r;
}
uint256 quantity(const Json &j) {
    if (j.is_number_unsigned())
        return j.get<uint64_t>();
    auto &s = str(j);
    require(!s.empty() && s.size() <= 78 && s != "0x", "bad quantity");
    try {
        return intx::from_string<uint256>(s);
    } catch (const std::exception &) {
        throw Invalid("bad quantity");
    }
}
uint64_t u64(const Json &j) {
    auto n = quantity(j);
    require(n <= UINT64_MAX, "quantity exceeds uint64");
    return static_cast<uint64_t>(n);
}
Item take(View &src) {
    auto start = src;
    rlp::Header h;
    require(rlp::decode_header(src, h), "invalid RLP");
    auto payload = src.substr(0, h.payload_length);
    src.remove_prefix(h.payload_length);
    return {start.substr(0, start.size() - src.size()), payload, h.is_list};
}
} // namespace eth

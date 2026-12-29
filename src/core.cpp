#include "core.hpp"
#include <zlib.h>
#include <array>
#include <memory>
#if defined(__SSSE3__)
#include <tmmintrin.h>
#elif defined(__aarch64__) && defined(__ARM_NEON)
#include <arm_neon.h>
#endif
namespace eth {
Worker::Worker(std::function<void()> fn) : task(std::move(fn)) {
    pthread_attr_t attr;
    if (auto e = pthread_attr_init(&attr))
        throw std::system_error(e, std::generic_category());
    auto error = pthread_attr_setstacksize(&attr, 32 * 1024 * 1024);
    if (!error)
        error = pthread_create(
            &thread, &attr,
            [](void *p) -> void * {
                static_cast<Worker *>(p)->task();
                return nullptr;
            },
            this);
    pthread_attr_destroy(&attr);
    if (error)
        throw std::system_error(error, std::generic_category(), "cannot start worker");
}
Worker::~Worker() {
    pthread_join(thread, nullptr);
}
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
    size_t i = 0;
    // Check both ranges before combining the nibbles. All loads are within
    // the supplied view, including for unpadded strings in the JSON DOM.
#if defined(__SSSE3__)
    auto invalid = _mm_setzero_si128();
    for (; i + 16 <= b.size(); i += 16) {
        auto decode = [&](const char *p) {
            auto x = _mm_loadu_si128(reinterpret_cast<const __m128i *>(p));
            auto digit = _mm_sub_epi8(x, _mm_set1_epi8('0'));
            auto letter = _mm_sub_epi8(_mm_or_si128(x, _mm_set1_epi8(32)), _mm_set1_epi8('a'));
            auto alpha = _mm_subs_epu8(letter, _mm_set1_epi8(5));
            auto decimal = _mm_subs_epu8(digit, _mm_set1_epi8(9));
            invalid = _mm_or_si128(invalid, _mm_min_epu8(decimal, alpha));
            auto value = _mm_min_epu8(digit, _mm_add_epi8(letter, _mm_set1_epi8(10)));
            return _mm_maddubs_epi16(value, _mm_set1_epi16(0x0110));
        };
        auto lo = decode(s.data() + 2 * i);
        auto hi = decode(s.data() + 2 * i + 16);
        _mm_storeu_si128(reinterpret_cast<__m128i *>(b.data() + i), _mm_packus_epi16(lo, hi));
    }
    require(_mm_movemask_epi8(_mm_cmpeq_epi8(invalid, _mm_setzero_si128())) == 65535, "bad hex data");
#elif defined(__aarch64__) && defined(__ARM_NEON)
    auto invalid = vdupq_n_u8(0);
    for (; i + 16 <= b.size(); i += 16) {
        auto pair = vld2q_u8(reinterpret_cast<const uint8_t *>(s.data() + 2 * i));
        auto decode = [&](uint8x16_t x) {
            auto d = vsubq_u8(x, vdupq_n_u8('0'));
            auto a = vsubq_u8(vorrq_u8(x, vdupq_n_u8(32)), vdupq_n_u8('a'));
            invalid =
                vorrq_u8(invalid, vandq_u8(vcgtq_u8(d, vdupq_n_u8(9)), vcgtq_u8(a, vdupq_n_u8(5))));
            return vminq_u8(d, vaddq_u8(a, vdupq_n_u8(10)));
        };
        auto hi = decode(pair.val[0]);
        auto lo = decode(pair.val[1]);
        vst1q_u8(b.data() + i, vorrq_u8(vshlq_n_u8(hi, 4), lo));
    }
    require(!vmaxvq_u8(invalid), "bad hex data");
#endif
    for (; i < b.size(); ++i) {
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

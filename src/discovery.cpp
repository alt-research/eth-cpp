#include "discovery.hpp"
#include <sstream>
#include <sys/stat.h>

namespace eth::wire {
namespace {
struct NodeFile {
    int fd;
    ~NodeFile() {
        if (fd >= 0)
            close(fd);
    }
    void validate() const {
        struct stat info{};
        require(fd >= 0 && fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_nlink == 1 &&
                    info.st_size <= 4096,
                "invalid discovery nodes file");
    }
};
std::vector<std::string> read_nodes(const std::string &path, size_t limit = 8) {
    std::vector<std::string> saved;
    NodeFile file{open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)};
    if (file.fd < 0 && errno == ENOENT)
        return {};
    file.validate();
    char buf[4097];
    auto count = read(file.fd, buf, sizeof(buf));
    require(count >= 0 && count <= 4096, "cannot read discovery nodes");
    std::istringstream rows(std::string(buf, size_t(count)));
    for (std::string line; std::getline(rows, line);) {
        if (line.empty())
            continue;
        require(saved.size() < limit && line.size() <= 512, "too many saved peers");
        saved.push_back(std::move(line));
    }
    return saved;
}

void write_nodes(const std::string &path, const std::string &data) {
    require(data.size() <= 4096, "discovery nodes file exceeds size limit");
    NodeFile original{open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)};
    if (original.fd >= 0 || errno != ENOENT)
        original.validate();
    auto temp = path + ".XXXXXX";
    NodeFile file{mkstemp(temp.data())};
    require(file.fd >= 0, "cannot create discovery nodes file");
    if (fcntl(file.fd, F_SETFD, FD_CLOEXEC) != 0 ||
        write(file.fd, data.data(), data.size()) != ssize_t(data.size()) || fsync(file.fd) != 0 ||
        rename(temp.c_str(), path.c_str()) != 0) {
        unlink(temp.c_str());
        throw Missing("cannot write discovery nodes");
    }
    NodeFile dir{open(path.substr(0, path.rfind('/')).c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC)};
    if (dir.fd < 0 || fsync(dir.fd) != 0)
        throw Missing("cannot sync discovery directory");
}
} // namespace
Json Discovery::exchange(uint8_t code, const std::string &value) {
    require(!value.empty() && value.size() <= 8192, "invalid discovery request");
    auto buf = reinterpret_cast<const uint8_t *>(value.data());
    std::lock_guard guard(ipc);
    transport.send(code, bytes{buf, value.size()});
    auto packet = transport.receive(code);
    return Json::parse(packet.begin(), packet.end());
}
Discovery::Discovery(const std::string &binary, View key, const std::string &data, const Json &settings)
    : transport(binary, "--local-discovery"), path(data + "/nodes"), fork(str(settings.at("fork"))) {
    transport.send(255, bytes{key});
    identity = exchange(1, settings.dump());
    for (const auto &name : read_nodes(path))
        saved.push_back({resolve(name).first, name.starts_with("enr:") ? name : ""});
    // The URL list remains authoritative. Verify signatures again, and
    // attach a sequence only if the exact saved endpoint still matches.
    if (!saved.empty())
        for (const auto &record : read_nodes(path + ".enr", 9)) {
            require(record.starts_with("enr:"), "expected signed discovery record");
            auto url = resolve(record).first;
            for (auto &peer : saved)
                if (peer.url == url)
                    peer.record = record;
        }
}
void Discovery::update_fork(View id) {
    auto next = hex_data(id).substr(2);
    if (next == fork)
        return;
    auto record = str(exchange(4, next));
    require(record.starts_with("enr:") && record.size() <= 512, "invalid local discovery response");
    identity["enr"] = std::move(record);
    fork = std::move(next);
}
std::pair<std::string, std::optional<uint64_t>> Discovery::resolve(const std::string &name) {
    require(!name.empty() && name.size() <= 512, "invalid discovery peer");
    auto result = exchange(2, name);
    require(result.is_object(), "expected loopback enode or signed ENR");
    std::optional<uint64_t> sequence;
    if (name.starts_with("enr:"))
        sequence = result.at("seq").get<uint64_t>();
    return {str(result.at("url")), sequence};
}
void Discovery::remember(const std::string &url, const std::string &name) {
    // Keep the existing enode format for the peer list. A companion file
    // stores only signed records, including changes at an unchanged port.
    auto next = saved;
    auto key = url.substr(0, url.find('@') + 1);
    auto row = std::find_if(next.begin(), next.end(),
                            [&](const auto &peer) { return peer.url.starts_with(key); });
    if (row == next.end()) {
        require(next.size() < 8, "saved peer limit");
        next.emplace_back();
        row = std::prev(next.end());
    }
    const bool moved = row->url != url;
    const bool signed_update = name.starts_with("enr:") && row->record != name;
    if (moved || signed_update) {
        // Publish the signed records first. Keep the previous endpoint's
        // signature for one update so that an interrupted URL replacement
        // still restores its sequence. At most one extra record is needed.
        std::string urls, records;
        if (moved && !row->record.empty())
            records = row->record + "\n";
        row->url = url;
        if (signed_update)
            row->record = name;
        for (const auto &peer : next) {
            urls += peer.url + "\n";
            if (!peer.record.empty())
                records += peer.record + "\n";
        }
        if (signed_update)
            write_nodes(path + ".enr", records);
        if (moved)
            write_nodes(path, urls);
        saved = std::move(next);
    }
    // Validation alone must not start a UDP worker for a rejected record.
    require(exchange(5, url) == true, "cannot watch discovery peer");
}
} // namespace eth::wire

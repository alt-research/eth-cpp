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
    NodeFile file{open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)};
    if (file.fd < 0 && errno == ENOENT)
        return;
    file.validate();
    char buf[4097];
    auto count = read(file.fd, buf, sizeof(buf));
    require(count >= 0 && count <= 4096, "cannot read discovery nodes");
    std::istringstream rows(std::string(buf, size_t(count)));
    for (std::string line; std::getline(rows, line);) {
        if (line.empty())
            continue;
        require(saved.size() < 8 && line.size() <= 512, "too many saved peers");
        saved.push_back(std::move(line));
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
std::string Discovery::resolve(const std::string &name) {
    require(!name.empty() && name.size() <= 512, "invalid discovery peer");
    auto result = exchange(2, name);
    require(result.is_string(), "expected loopback enode or signed ENR");
    return str(result);
}
void Discovery::remember(const std::string &url) {
    if (std::find(saved.begin(), saved.end(), url) != saved.end())
        return;
    require(saved.size() < 8, "saved peer limit");
    NodeFile file{
        open(path.c_str(), O_APPEND | O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600)};
    file.validate();
    auto line = url + "\n";
    require(write(file.fd, line.data(), line.size()) == ssize_t(line.size()),
            "cannot write discovery nodes");
    saved.push_back(url);
}
} // namespace eth::wire

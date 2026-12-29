#include "peer.hpp"
#include <atomic>

namespace eth {
namespace {
using namespace std::chrono_literals;
struct Session {
    std::string id;
    std::shared_ptr<std::atomic_bool> done;
    std::jthread worker;
};
} // namespace

std::jthread Node::dns_discovery(const std::string &binary, const std::vector<std::string> &trees,
                                 unsigned connections, std::mutex &lock) {
    // Start synchronously so a bad operator URL is reported before "listening".
    // The helper validates URLs without contacting DNS until asked for a peer.
    auto connect = [binary, settings = Json(trees).dump()] {
        auto helper = std::make_unique<wire::Transport>(binary, "--discovery-tree");
        helper->send(1, bytes{reinterpret_cast<const uint8_t *>(settings.data()), settings.size()});
        auto reply = helper->receive(1);
        require(Json::parse(reply.begin(), reply.end()) == true, "invalid discovery tree URL");
        return helper;
    };
    auto helper = connect();
    return std::jthread([this, binary, connections, &lock, connect,
                         helper = std::move(helper)](std::stop_token stop) mutable {
        // Only this coordinator owns the helper and worker list. Neither
        // resolving a DNS tree nor dialing a candidate holds the node lock.
        std::vector<Session> sessions;
        std::unordered_map<std::string, wire::Clock::time_point> cooldown;
        bool requested = false;
        while (!stop.stop_requested()) {
            try {
                std::erase_if(sessions, [](const Session &s) { return s.done->load(); });
                if (sessions.size() >= connections) {
                    std::this_thread::sleep_for(100ms);
                    continue;
                }
                if (!helper)
                    helper = connect();
                if (!requested) {
                    helper->send(2, bytes{0});
                    requested = true;
                }
                if (!helper->ready(100))
                    continue;
                auto raw = helper->receive(2);
                requested = false;
                auto row = Json::parse(raw.begin(), raw.end());
                auto id = str(row.at("id"));
                auto url = str(row.at("enr"));
                require(id.size() == 64 && id.find_first_not_of("0123456789abcdef") == id.npos &&
                            url.starts_with("enr:") && url.size() > 4 && url.size() <= 512 &&
                            url.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                                                  "0123456789_-",
                                                  4) == url.npos,
                        "invalid DNS discovery response");
                {
                    std::lock_guard guard(lock);
                    if (use_snap && !initialized()) {
                        // Bootstrap needs direct SNAP/1 sessions. Never share
                        // that connection with the live ETH gossip stream.
                        if (std::find(dns_bootstrap.begin(), dns_bootstrap.end(), url) ==
                            dns_bootstrap.end()) {
                            if (dns_bootstrap.size() == 32)
                                dns_bootstrap.erase(dns_bootstrap.begin());
                            dns_bootstrap.push_back(url);
                        }
                        continue;
                    }
                    dns_bootstrap.clear();
                }
                auto now = wire::Clock::now();
                std::erase_if(cooldown, [&](const auto &entry) { return entry.second <= now; });
                if (cooldown.contains(id) || std::any_of(sessions.begin(), sessions.end(),
                                                         [&](const Session &s) { return s.id == id; }))
                    continue;
                cooldown.emplace(id, now + 30s);
                auto done = std::make_shared<std::atomic_bool>(false);
                auto dial = [this, binary, url, &lock, done](std::stop_token token) {
                    try {
                        peer_session(binary, url, lock, token);
                    } catch (const std::exception &e) {
                        std::cerr << "DNS peer session: " << e.what() << '\n';
                    }
                    *done = true;
                };
                sessions.push_back({std::move(id), done, std::jthread(std::move(dial))});
            } catch (const std::exception &e) {
                std::cerr << "DNS discovery: " << e.what() << '\n';
                helper.reset();
                requested = false;
                for (int i = 0; i < 50 && !stop.stop_requested(); ++i)
                    std::this_thread::sleep_for(100ms);
            }
        }
        for (auto &session : sessions)
            session.worker.request_stop();
    });
}
} // namespace eth

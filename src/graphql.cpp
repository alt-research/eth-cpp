#include "graphql.hpp"
#include <cctype>
#include <map>
#include <set>
#include <string_view>
#include <vector>

namespace eth {
namespace gql {
using Text = std::string_view;
struct Def {
    Text owner, name, type;
    std::map<Text, Text> args;
};
static const Def fields[] = {
#include "graphql_schema.inc"
    // Geth's Amsterdam fields postdate the pinned execution API schema.
    {"Block", "slotNumber", "Long", {}},
    {"Block", "blockAccessListHash", "Bytes32", {}},
    // Older clients expose the cumulative PoW difficulty too.
    {"Block", "totalDifficulty", "BigInt", {}},
    {"*", "__typename", "String!", {}},
};
const Def &definition(Text type, Text name) {
    for (const auto &f : fields)
        if ((f.owner == type || f.owner == "*") && f.name == name)
            return f;
    throw Invalid("unknown field " + std::string(type) + "." + std::string(name));
}

Text strip(Text type) {
    while (!type.empty() && (type.back() == '!' || type.back() == ']'))
        type.remove_suffix(1);
    while (type.starts_with('['))
        type.remove_prefix(1);
    return type;
}
bool scalar(Text type) {
    return type == "Long" || type == "BigInt" || type == "Bytes" || type == "Bytes32" ||
           type == "Address" || type == "Boolean" || type == "String";
}
void validate(Text type, Json &v) {
    if (v.is_null()) {
        require(!type.ends_with('!'), "missing required value");
        return;
    }
    if (type.ends_with('!'))
        type.remove_suffix(1);
    if (type.starts_with('[')) {
        require(v.is_array() && v.size() <= 1024, "invalid input list");
        for (auto &entry : v)
            validate(type.substr(1, type.size() - 2), entry);
    } else if (type == "Address")
        field<Address>(v);
    else if (type == "Bytes32")
        field<Hash>(v);
    else if (type == "Bytes")
        data_of(v);
    else if (type == "Long")
        v = qty(u64(v));
    else if (type == "BigInt")
        v = qty(quantity(v));
    else if (type == "Boolean")
        require(v.is_boolean(), "expected Boolean");
    else {
        require(v.is_object() &&
                    (type == "CallData" || type == "FilterCriteria" || type == "BlockFilterCriteria"),
                "expected input object");
        for (auto &[k, value] : v.items()) {
            auto &f = definition(type, k);
            require(f.owner == type, "invalid input field");
            validate(f.type, value);
        }
        for (auto it = v.begin(); it != v.end();) {
            if (it->is_null())
                it = v.erase(it);
            else
                ++it;
        }
    }
}
struct Selection {
    std::string key, name;
    Json args = Json::object();
    std::vector<Selection> children;
    Text type;
    bool omit = false;
};

// Parse and check the entire selection before dispatching a mutation. Limit
// request complexity separately from the number of returned rows.
class Parser {
    Text text;
    Json variables;
    std::set<std::string> declared;
    unsigned nodes = 0;
    void skip() {
        while (!text.empty()) {
            char ch = text.front();
            if (ch == '#') {
                auto end = text.find_first_of("\n\r");
                text = end == Text::npos ? Text{} : text.substr(end);
            } else if (ch == ',' || ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n')
                text.remove_prefix(1);
            else
                break;
        }
    }
    bool eat(char c) {
        skip();
        if (!text.starts_with(c))
            return false;
        text.remove_prefix(1);
        return true;
    }
    void expect(char c) { require(eat(c), "unexpected GraphQL token"); }
    std::string name() {
        skip();
        auto letter = [](char c) { return c == '_' || std::isalpha(static_cast<unsigned char>(c)); };
        require(!text.empty() && letter(text.front()), "expected GraphQL name");
        size_t n = 1;
        while (n < text.size() &&
               (letter(text[n]) || std::isdigit(static_cast<unsigned char>(text[n]))))
            ++n;
        require(n <= 256, "name too long");
        auto s = std::string(text.substr(0, n));
        text.remove_prefix(n);
        return s;
    }
    Json value(int depth = 0) {
        require(depth < 20 && ++nodes <= 4096, "input too complex");
        if (eat('$')) {
            auto key = name();
            require(declared.contains(key), "undeclared variable");
            return variables.value(key, Json(nullptr));
        }
        if (eat('{'))
            return pairs('}', depth + 1);
        if (eat('[')) {
            Json a = Json::array();
            while (!eat(']'))
                a.push_back(value(depth + 1));
            return a;
        }
        require(!text.empty(), "missing input");
        if (text.front() == '"') {
            for (size_t i = 1; i < text.size(); ++i) {
                if (text[i] == '\\') {
                    ++i;
                    continue;
                }
                if (text[i] == '"') {
                    auto s = Json::parse(text.substr(0, i + 1));
                    text.remove_prefix(i + 1);
                    return s;
                }
            }
            throw Invalid("unterminated string");
        }
        auto n = text.find_first_not_of("0123456789");
        if (n == Text::npos)
            n = text.size();
        if (n) {
            require(n <= 78 && (n == 1 || text[0] != '0'), "bad integer");
            std::string number(text.substr(0, n));
            text.remove_prefix(n);
            return number;
        }
        auto key = name();
        if (key == "null")
            return nullptr;
        if (key == "true")
            return true;
        if (key == "false")
            return false;
        throw Invalid("unsupported input");
    }
    Json pairs(char end, int depth = 0) {
        Json args = Json::object();
        while (!eat(end)) {
            auto key = name();
            expect(':');
            require(!args.contains(key), "duplicate field or argument");
            args[key] = value(depth);
        }
        return args;
    }
    std::string variable_type(int depth = 0) {
        require(depth < 4, "nested variable type");
        std::string t;
        if (eat('[')) {
            t = "[" + variable_type(depth + 1) + "]";
            expect(']');
        } else {
            t = name();
            require(scalar(t) || t == "FilterCriteria" || t == "BlockFilterCriteria" || t == "CallData",
                    "invalid input type");
        }
        if (eat('!'))
            t += '!';
        return t;
    }
    std::vector<Selection> selection(Text type, int depth = 0) {
        require(depth < 15, "selection too deep");
        std::set<std::string> keys;
        std::vector<Selection> selections;
        expect('{');
        while (!eat('}')) {
            require(++nodes <= 4096 && selections.size() < 256, "too many fields");
            Selection f;
            f.key = name();
            f.name = eat(':') ? name() : f.key;
            require(keys.insert(f.key).second, "duplicate response key");
            auto &def = definition(type, f.name);
            if (eat('('))
                f.args = pairs(')');
            for (auto &[k, v] : f.args.items()) {
                auto it = def.args.find(k);
                require(it != def.args.end(), "unknown argument");
                validate(it->second, v);
            }
            for (auto [k, t] : def.args) {
                require(!t.ends_with('!') || f.args.contains(k), "missing required argument");
                if (f.args.contains(k) && f.args.at(k).is_null())
                    f.args.erase(std::string(k));
            }
            while (eat('@')) {
                auto dir = name();
                require(dir == "include" || dir == "skip", "unsupported directive");
                expect('(');
                auto args = pairs(')');
                require(args.size() == 1 && args.contains("if") && args["if"].is_boolean(),
                        "invalid directive");
                f.omit |= (dir == "skip") == args["if"].get<bool>();
            }
            f.type = strip(def.type);
            if (!scalar(f.type))
                f.children = selection(f.type, depth + 1);
            selections.push_back(std::move(f));
        }
        require(!selections.empty(), "empty selection");
        return selections;
    }

  public:
    explicit Parser(const Json &request)
        : text(str(request.at("query"))), variables(request.value("variables", Json::object())) {
        if (variables.is_null())
            variables = Json::object();
        require(text.size() <= 131072 && variables.is_object(), "invalid query or variables");
    }
    std::pair<Text, std::vector<Selection>> parse(const Json &request) {
        Text root = "Query";
        std::string op;
        skip();
        if (!text.starts_with('{')) {
            auto kind = name();
            require(kind == "query" || kind == "mutation", "expected a query or mutation");
            if (kind == "mutation")
                root = "Mutation";
            skip();
            if (!text.starts_with('(') && !text.starts_with('{'))
                op = name();
            if (eat('(')) {
                while (!eat(')')) {
                    expect('$');
                    auto key = name();
                    expect(':');
                    auto t = variable_type();
                    auto fallback = eat('=') ? value() : Json(nullptr);
                    require(declared.insert(key).second, "duplicate variable");
                    if (!variables.contains(key))
                        variables[key] = std::move(fallback);
                    validate(t, variables[key]);
                }
            }
        }
        if (request.contains("operationName") && !request.at("operationName").is_null())
            require(request.at("operationName") == op, "unknown operation");
        auto result = selection(root);
        skip();
        require(text.empty(), "expected one operation");
        return {root, std::move(result)};
    }
};

class Executor {
    Node &node;
    size_t remaining = 32768, bytes_left = 16u << 20, calls = 1024, simulations = 8;
    // A transaction can appear on multiple branches. Keep at most one block
    // of receipts per query, selected by the actual block in the result.
    Json receipt_block, receipts, raw_receipts;

    Json rpc(const std::string &method, Json params = Json::array()) {
        require(calls > 0, "too many lookups");
        --calls;
        return node.request(method, params);
    }
    static Json member(const Json &obj, Text key) {
        return obj.contains(key) ? obj.at(key) : Json(nullptr);
    }
    static Json account(const Json &address, const Json &at) {
        if (address.is_null())
            return nullptr;
        return Json{{"address", address}, {"at", at}};
    }
    static Json at(const Json &block) {
        if (block.contains("hash"))
            return Json{{"blockHash", block.at("hash")}};
        return "latest";
    }
    Json block(const Json &arg) {
        require(!(arg.contains("hash") && arg.contains("number")), "supply either hash or number");
        Json result = arg.contains("hash")
                          ? rpc("eth_getBlockByHash", {arg.at("hash"), true})
                          : rpc("eth_getBlockByNumber", {arg.value("number", "latest"), true});
        require(!result.is_null(), "block not found");
        return result;
    }
    Json logs(Json filter, const Json &where) {
        if (!where.is_null())
            filter["blockHash"] = where;
        if (filter.contains("addresses")) {
            if (!filter["addresses"].empty())
                filter["address"] = filter["addresses"];
            filter.erase("addresses");
        }
        if (filter.contains("topics"))
            for (auto &t : filter["topics"])
                if (t.is_array() && t.empty())
                    t = nullptr;
        return rpc("eth_getLogs", {filter});
    }
    Json call(const Selection &sel, const Json &tag) {
        require(simulations > 0, "too many simulations");
        --simulations;
        const auto &data = sel.args.at("data");
        if (sel.name == "estimateGas")
            return rpc("eth_estimateGas", {data, tag});
        auto trace =
            rpc("debug_traceCall",
                {data, tag, {{"tracer", "callTracer"}, {"tracerConfig", {{"onlyTopCall", true}}}}});
        return Json{{"data", trace.value("output", "0x")},
                    {"status", trace.contains("error") ? "0x0" : "0x1"},
                    {"gasUsed", trace.at("gasUsed")}};
    }
    Json receipt(const Json &tx, const Selection &s) {
        const auto &hash = tx.at("blockHash");
        const bool raw = s.name == "rawReceipt";
        if (hash.is_null())
            return raw ? Json("0x") : Json(nullptr);
        if (hash != receipt_block) {
            receipt_block = hash;
            receipts = raw_receipts = nullptr;
        }
        auto &list = raw ? raw_receipts : receipts;
        if (list.is_null())
            list = rpc(raw ? "debug_getRawReceipts" : "eth_getBlockReceipts", {hash});
        auto index = u64(tx.at("transactionIndex"));
        require(list.is_array() && index < list.size(), "block receipt unavailable");
        const auto &row = list.at(index);
        if (raw)
            return row;
        require(row.at("transactionHash") == tx.at("hash"), "inconsistent receipt index");
        if (s.name == "createdContract")
            return account(member(row, "contractAddress"), s.args.value("block", "latest"));
        return member(row, s.name);
    }
    Json transaction(const Json &tx, const Selection &s) {
        const auto &k = s.name;
        if (k == "inputData")
            return tx.at("input");
        if (k == "index")
            return member(tx, "transactionIndex");
        if (k == "from" || k == "to")
            return account(tx.at(k), s.args.value("block", "latest"));
        if (k == "block")
            return member(tx, "blockHash").is_null()
                       ? Json(nullptr)
                       : rpc("eth_getBlockByHash", {tx.at("blockHash"), true});
        if (k == "raw") {
            if (tx.at("blockHash").is_null())
                return rpc("debug_getRawTransaction", {tx.at("hash")});
            return rpc("eth_getRawTransactionByBlockHashAndIndex",
                       {tx.at("blockHash"), tx.at("transactionIndex")});
        }
        if (k == "effectiveTip") {
            auto price = quantity(tx.at("gasPrice"));
            if (member(tx, "blockHash").is_null())
                return nullptr;
            auto header = rpc("eth_getHeaderByHash", {tx.at("blockHash")});
            auto base = quantity(header.value("baseFeePerGas", "0x0"));
            return qty(price > base ? price - base : uint256{});
        }
        if (k == "rawReceipt" || k == "createdContract" || k == "logs" || k == "gasUsed" ||
            k == "cumulativeGasUsed" || k == "effectiveGasPrice" || k == "status" ||
            k == "blobGasUsed" || k == "blobGasPrice")
            return receipt(tx, s);
        return member(tx, k);
    }
    Json get(Text type, const Json &obj, const Selection &s) {
        const auto &k = s.name;
        const auto &args = s.args;
        if (k == "__typename")
            return std::string(type);
        if (type == "Mutation")
            return rpc("eth_sendRawTransaction", {args.at("data")});
        if (type == "Query") {
            if (k == "block")
                return block(args);
            if (k == "blocks") {
                auto tip = u64(rpc("eth_blockNumber"));
                auto first = args.contains("from") ? u64(args.at("from")) : tip;
                auto last = args.contains("to") ? u64(args.at("to")) : tip;
                require(first <= last && last <= tip && last - first < 128, "invalid block range");
                Json out = Json::array();
                for (auto i = first; i <= last; ++i)
                    out.push_back(project("Block", block({{"number", qty(i)}}), s.children));
                return out;
            }
            if (k == "logs")
                return logs(args.at("filter"), nullptr);
            if (k == "transaction")
                return rpc("eth_getTransactionByHash", {args.at("hash")});
            if (k == "pending")
                return Json{{"transactions", rpc("eth_pendingTransactions")}};
            if (k == "syncing") {
                auto v = rpc("eth_syncing");
                return v == false ? Json(nullptr) : v;
            }
            if (k == "gasPrice")
                return rpc("eth_gasPrice");
            if (k == "maxPriorityFeePerGas")
                return rpc("eth_maxPriorityFeePerGas");
            if (k == "chainID")
                return rpc("eth_chainId");
        }
        if (type == "Account") {
            auto &address = obj.at("address");
            auto where = obj.at("at");
            if (k == "address")
                return address;
            if (k == "transactionCount")
                return rpc("eth_getTransactionCount", {address, where});
            // The node exposes the executable pool nonce, but has no
            // pending state snapshot for balance, code or storage.
            if (where == "pending")
                where = "latest";
            if (k == "balance")
                return rpc("eth_getBalance", {address, where});
            if (k == "code")
                return rpc("eth_getCode", {address, where});
            return rpc("eth_getStorageAt", {address, args.at("slot"), where});
        }
        if (type == "Block" || type == "Pending") {
            if (k == "account")
                return account(args.at("address"), type == "Pending" ? Json("pending") : at(obj));
            if (k == "transactionCount")
                return qty(obj.at("transactions").size());
            if (k == "transactionAt") {
                auto i = u64(args.at("index"));
                auto &list = obj.at("transactions");
                return i < list.size() ? list[i] : Json(nullptr);
            }
            if (k == "call" || k == "estimateGas")
                return call(s, at(obj));
            if (k == "parent")
                return u64(obj.at("number")) == 0
                           ? Json(nullptr)
                           : rpc("eth_getBlockByHash", {obj.at("parentHash"), true});
            if (k == "miner")
                return account(obj.at(k), args.value("block", "latest"));
            if (k == "ommerHash")
                return obj.at("sha3Uncles");
            if (k == "ommerCount")
                return qty(obj.at("uncles").size());
            if (k == "ommerAt")
                return rpc("eth_getUncleByBlockHashAndIndex", {obj.at("hash"), args.at("index")});
            if (k == "ommers") {
                Json list = Json::array();
                for (size_t i = 0; i < obj.at("uncles").size(); ++i)
                    list.push_back(rpc("eth_getUncleByBlockHashAndIndex", {obj.at("hash"), qty(i)}));
                return list;
            }
            if (k == "totalDifficulty")
                return qty(node.graph_difficulty(field<Hash>(obj.at("hash"))));
            if (k == "nextBaseFeePerGas") {
                if (!obj.contains("baseFeePerGas"))
                    return nullptr;
                return qty(calc_base_fee(u64(obj.at("gasLimit")), u64(obj.at("gasUsed")),
                                         u64(obj.at("baseFeePerGas"))));
            }
            if (k == "rawHeader" || k == "raw")
                return rpc(k == "rawHeader" ? "debug_getRawHeader" : "debug_getRawBlock",
                           {obj.at("hash")});
            if (k == "logs")
                return logs(args.at("filter"), obj.at("hash"));
        }
        if (type == "Transaction")
            return transaction(obj, s);
        if (type == "Log") {
            if (k == "index")
                return obj.at("logIndex");
            if (k == "account")
                return account(obj.at("address"), args.value("block", "latest"));
            if (k == "transaction")
                return rpc("eth_getTransactionByBlockHashAndIndex",
                           {obj.at("blockHash"), obj.at("transactionIndex")});
        }
        if (type == "Withdrawal" && k == "validator")
            return obj.at("validatorIndex");
        return member(obj, k);
    }

  public:
    explicit Executor(Node &n) : node(n) {}
    Json project(Text type, const Json &obj, const std::vector<Selection> &selection) {
        if (obj.is_null())
            return nullptr;
        if (obj.is_array()) {
            require(obj.size() <= remaining, "result too large");
            Json list = Json::array();
            for (const auto &row : obj)
                list.push_back(project(type, row, selection));
            return list;
        }
        Json result = Json::object();
        for (auto &f : selection) {
            if (f.omit)
                continue;
            require(remaining > 0, "result too complex");
            --remaining;
            auto v = get(type, obj, f);
            if (!f.children.empty() && !(type == "Query" && f.name == "blocks"))
                v = project(f.type, v, f.children);
            if (f.children.empty()) {
                auto length = v.is_string() ? str(v).size() : v.dump().size();
                require(length + f.key.size() + 4 <= bytes_left, "result too large");
                bytes_left -= length + f.key.size() + 4;
            }
            result[f.key] = std::move(v);
        }
        return result;
    }
};
} // namespace gql

GraphResponse graphql(Node &node, const Json &request) {
    auto error = [](int status, std::string message) {
        return GraphResponse{status,
                             Json{{"errors", Json::array({{{"message", message.substr(0, 512)}}})}}};
    };
    try {
        auto [root, selection] = gql::Parser(request).parse(request);
        return {200, Json{{"data", gql::Executor(node).project(root, Json::object(), selection)}}};
    } catch (const RpcError &e) {
        return error(400, e.what());
    } catch (const Invalid &e) {
        return error(400, e.what());
    } catch (const Json::exception &) {
        return error(400, "Invalid GraphQL parameters");
    } catch (const std::exception &) {
        return error(500, "Internal error");
    }
}
} // namespace eth

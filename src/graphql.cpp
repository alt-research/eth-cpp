#include "graphql.hpp"
#include <algorithm>
#include <cctype>
#include <charconv>
#include <map>
#include <set>
#include <string_view>
#include <vector>

namespace eth {
Json Node::graph_pool_tx(size_t index) const {
    return tx_json(pool.at(index).raw);
}
Json Node::graph_ommers(const Hash &parent) {
    // A PoW block includes complete ommer headers. Bodies are stored separately.
    auto headers = db.block(parent).uncles;
    auto list = Json::array();
    for (const auto &header : headers) {
        auto item = header.json();
        item["rawHeader"] = hex_data(header.encode());
        list.push_back(std::move(item));
    }
    return list;
}
Json Node::graph_next_fee(const Json &block) const {
    if (!block.contains("baseFeePerGas")) {
        if (db.chain.revision(u64(block.at("timestamp")), u64(block.at("number")) + 1) <
            Revision::LONDON)
            return nullptr;
        return qty(1'000'000'000);
    }
    return qty(calc_base_fee(u64(block.at("gasLimit")), u64(block.at("gasUsed")),
                             u64(block.at("baseFeePerGas"))));
}
Json Node::graph_call(const PendingBlock &candidate, const Json &data, const Json &trace) {
    return simulate(Json::array({data}), false, false, &trace, &candidate);
}
namespace gql {
using Text = std::string_view;
constexpr size_t max_errors = 32;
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
const Def *lookup(Text type, Text name) {
    for (const auto &f : fields)
        if ((f.owner == type || f.owner == "*") && f.name == name)
            return &f;
    return nullptr;
}

// Validation reports a source location before any resolver runs. Count UTF-8
// characters, including characters in preceding comments, rather than bytes.
struct ValidationError : Invalid {
    Json locations;
    static Json location(Text prefix) {
        size_t line = 1, column = 1;
        char previous = 0;
        for (unsigned char ch : prefix) {
            if (ch == '\n' || ch == '\r') {
                if (ch != '\n' || previous != '\r')
                    ++line;
                column = 1;
            } else if ((ch & 0xc0) != 0x80)
                ++column;
            previous = ch;
        }
        return {{"line", line}, {"column", column}};
    }
    ValidationError(Text prefix, const std::string &message, std::optional<Text> related = {})
        : Invalid(message), locations(Json::array({location(prefix)})) {
        if (related)
            locations.push_back(location(*related));
    }
};

struct ScalarError : Invalid {
    using Invalid::Invalid;
};

// Geth accepts decimal Long strings with a sign and canonical 0x quantities.
// Keep the execution API's full unsigned range for nonnegative values.
Json long_value(const Json &v, bool allow_negative) {
    if (v.is_number_unsigned())
        return qty(v.get<uint64_t>());
    if (v.is_number_integer()) {
        auto n = v.get<int64_t>();
        require(n >= 0 || allow_negative, "invalid block number");
        return n < 0 ? v : Json(qty(static_cast<uint64_t>(n)));
    }
    if (v.is_boolean())
        throw ScalarError("unexpected type bool for Long");
    if (!v.is_string())
        throw ScalarError("expected integer or string for Long");
    Text raw = str(v);
    uint64_t value{};
    if (raw.starts_with("0x")) {
        auto digits = raw.substr(2);
        if (digits.empty())
            throw ScalarError("hex string \"0x\"");
        if (digits.size() > 1 && digits.front() == '0')
            throw ScalarError("hex number with leading zero digits");
        auto [end, ec] = std::from_chars(digits.data(), digits.data() + digits.size(), value, 16);
        if (ec == std::errc::result_out_of_range)
            throw ScalarError("hex number > 64 bits");
        if (ec != std::errc{} || end != digits.data() + digits.size())
            throw ScalarError("invalid hex string");
    } else {
        auto decimal = [&](Text digits, auto &n) {
            auto [end, ec] = std::from_chars(digits.data(), digits.data() + digits.size(), n);
            if (ec != std::errc{} || end != digits.data() + digits.size()) {
                // Bound reflected text even when escaping control characters.
                auto sample =
                    raw.size() <= 64 ? std::string(raw) : std::string(raw.substr(0, 64)) + "...";
                auto quoted = Json(sample).dump(-1, ' ', false, Json::error_handler_t::replace);
                throw ScalarError("strconv.ParseInt: parsing " + quoted +
                                  (ec == std::errc::result_out_of_range ? ": value out of range"
                                                                        : ": invalid syntax"));
            }
        };
        if (raw.starts_with('-')) {
            int64_t number{};
            decimal(raw, number);
            require(allow_negative, "invalid block number");
            return number < 0 ? Json(number) : Json("0x0");
        }
        decimal(raw.starts_with('+') ? raw.substr(1) : raw, value);
    }
    return qty(value);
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
bool input_object(Text type) {
    return type == "CallData" || type == "FilterCriteria" || type == "BlockFilterCriteria";
}
// The execution API has only concrete object types, no interfaces or unions.
Text object_type(Text name) {
    for (const auto &f : fields)
        if (f.owner == name && !input_object(name))
            return f.owner;
    throw Invalid("invalid fragment type");
}
bool compatible(Text declared, Text expected, bool has_default) {
    if (expected.ends_with('!')) {
        if (!declared.ends_with('!') && !has_default)
            return false;
        expected.remove_suffix(1);
    }
    if (declared.ends_with('!'))
        declared.remove_suffix(1);
    if (declared.starts_with('[') && expected.starts_with('['))
        return compatible(declared.substr(1, declared.size() - 2),
                          expected.substr(1, expected.size() - 2), false);
    return declared == expected;
}
// Compare parser-built arguments before variable substitution. Two uses of
// the same variable have different source locations but the same identity.
bool same_input(const Json &a, const Json &b) {
    if (a.type() != b.type() || a.size() != b.size())
        return false;
    if (a.is_array())
        return std::equal(a.begin(), a.end(), b.begin(), same_input);
    if (!a.is_object())
        return a == b;
    if (a.contains("$"))
        return b.contains("$") && a.at("$") == b.at("$");
    for (auto &[key, value] : a.items()) {
        auto other = b.find(key);
        if (other == b.end() || !same_input(value, *other))
            return false;
    }
    return true;
}
struct Selection {
    // A spread has no response key. An inline fragment also has no name.
    std::string key, name;
    Json args = Json::object();
    std::vector<Selection> children;
    Text type;
    bool omit = false;
    Json directives = nullptr;
    size_t arg_bytes = 0;
    const Def *field = nullptr;
};
struct Operation {
    Text root;
    std::vector<Selection> fields;
    Json errors = Json::array();
};
struct Fragment {
    Text type;
    std::vector<Selection> fields;
    bool used = false, visiting = false;
};
struct Variable {
    std::string type;
    Json value;
    size_t bytes, offset, name_offset;
    bool has_default, used = false;
};
struct Input {
    bool literal = true, allow_negative = false;
    Json *errors = nullptr;
    Text variable{};
    size_t offset = 0;
};

// Parse the whole document before expanding its fragments. Merge by response
// key before binding arguments, so distinct variables cannot hide a conflict
// and a repeated mutation is executed only once.
class Parser {
    struct Definition {
        Text root;
        std::string name;
        size_t offset;
        std::map<std::string, Variable> variables;
        std::vector<Selection> fields;
    };
    Text source, text;
    std::string op;
    size_t op_offset = 0;
    bool selected = false;
    Json variables;
    std::map<std::string, Variable> declared;
    std::map<std::string, Fragment> fragments;
    unsigned nodes = 0, expanded = 0;
    size_t input_left = 16u << 20;
    void charge(size_t bytes) {
        require(bytes <= input_left, "expanded input too large");
        input_left -= bytes;
    }
    void validate(Text type, Json &v, Input input = {}) {
        // Only parser-built values can carry these markers. Neither '$' nor
        // '#' can be a GraphQL input field name. Never expand supplied JSON.
        if (input.literal && v.contains("$")) {
            auto &key = str(v.at("$"));
            auto use = source.substr(0, v.at("@").get<size_t>());
            auto it = declared.find(key);
            if (it == declared.end())
                throw ValidationError(use,
                                      "Variable \"$" + key + "\" is not defined" +
                                          (op.empty() ? "" : " by operation \"" + op + "\"") + ".",
                                      source.substr(0, op_offset));
            auto &var = it->second;
            if (!compatible(var.type, type, var.has_default)) {
                auto effective = var.type;
                if (var.has_default && !effective.ends_with('!'))
                    effective += '!';
                throw ValidationError(source.substr(0, var.offset),
                                      "Variable \"$" + key + "\" of type \"" + effective +
                                          "\" used in position expecting type \"" + std::string(type) +
                                          "\".",
                                      use);
            }
            var.used = true;
            // Validate references in every operation. Request variables
            // belong only to the operation selected for execution.
            if (!selected)
                return;
            charge(var.bytes);
            v = var.value;
            input.literal = false;
        }
        if (input.literal && v.contains("#"))
            v = Json(v.at("#"));
        if (v.is_null()) {
            if (type.ends_with('!') && !input.variable.empty())
                throw ValidationError(source.substr(0, input.offset),
                                      "Variable \"" + std::string(input.variable) +
                                          "\" has invalid value null.\nExpected type \"" +
                                          std::string(type) + "\", found null.");
            require(!type.ends_with('!'), "missing required value");
            return;
        }
        if (type.ends_with('!'))
            type.remove_suffix(1);
        if (type.starts_with('[')) {
            // Coerce each list dimension independently, e.g. a single topic
            // is one alternative in the first position. Variable declarations
            // still have to match the list type before coercion.
            if (!v.is_array())
                v = Json::array({std::move(v)});
            require(v.size() <= 1024, "invalid input list");
            input.allow_negative = false;
            for (auto &entry : v)
                validate(type.substr(1, type.size() - 2), entry, input);
        } else if (type == "Address")
            v = hex_data(field<Address>(v));
        else if (type == "Bytes32" || type == "Bytes") {
            // GraphQL decodes mixed-case hex. Pass canonical strings to the
            // RPC resolvers so scalar validation and execution agree.
            require(str(v).starts_with("0x"), "expected 0x-prefixed bytes");
            v = type == "Bytes32" ? hex_data(field<Hash>(v)) : hex_data(data_of(v));
        } else if (type == "Long") {
            // Convert supplied JSON when binding it to an argument, where we
            // know whether negative indices are allowed and which field failed.
            if (!input.variable.empty() && v.is_primitive())
                return;
            try {
                v = long_value(v, input.allow_negative);
            } catch (const ScalarError &e) {
                if (!input.errors)
                    throw;
                require(input.errors->size() < max_errors, "too many GraphQL errors");
                input.errors->push_back({{"message", e.what()}});
            }
        } else if (type == "BigInt")
            v = qty(quantity(v));
        else if (type == "Boolean")
            require(v.is_boolean(), "expected Boolean");
        else if (type == "String")
            require(v.is_string(), "expected String");
        else {
            if (!v.is_object() && !input.variable.empty())
                throw ValidationError(source.substr(0, input.offset),
                                      "Variable \"" + std::string(input.variable) +
                                          "\" must be an input object of type \"" + std::string(type) +
                                          "\".");
            require(v.is_object() && input_object(type), "expected input object");
            input.allow_negative = false;
            for (auto &[k, value] : v.items()) {
                auto f = lookup(type, k);
                require(f && f->owner == type, "invalid input field");
                validate(f->type, value, input);
            }
            for (auto it = v.begin(); it != v.end();) {
                if (it->is_null())
                    it = v.erase(it);
                else
                    ++it;
            }
        }
    }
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
    Json value(int depth = 0, bool constant = false) {
        require(depth < 20 && ++nodes <= 4096, "input too complex");
        if (eat('$')) {
            require(!constant, "variable in default value");
            auto offset = source.size() - text.size() - 1;
            return Json{{"$", name()}, {"@", offset}};
        }
        if (eat('{'))
            return pairs('}', depth + 1, constant);
        if (eat('[')) {
            Json a = Json::array();
            while (!eat(']'))
                a.push_back(value(depth + 1, constant));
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
        bool negative = text.starts_with('-');
        if (negative)
            text.remove_prefix(1);
        auto n = text.find_first_not_of("0123456789");
        if (n == Text::npos)
            n = text.size();
        if (n) {
            require(n <= 78 && (n == 1 || text[0] != '0'), "bad integer");
            std::string number(text.substr(0, n));
            text.remove_prefix(n);
            return Json{{"#", negative ? "-" + number : number}};
        }
        require(!negative, "bad integer");
        auto key = name();
        if (key == "null")
            return nullptr;
        if (key == "true")
            return true;
        if (key == "false")
            return false;
        throw Invalid("unsupported input");
    }
    Json pairs(char end, int depth = 0, bool constant = false, const Def *field = nullptr) {
        Json args = Json::object();
        while (!eat(end)) {
            auto offset = source.size() - text.size();
            auto key = name();
            if (field && !field->args.contains(key))
                throw ValidationError(source.substr(0, offset),
                                      "Unknown argument \"" + key + "\" on field \"" +
                                          std::string(field->name) + "\" of type \"" +
                                          std::string(field->owner) + "\".");
            expect(':');
            require(!args.contains(key), "duplicate field or argument");
            args[key] = value(depth, constant);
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
            require(scalar(t) || input_object(t), "invalid input type");
        }
        if (eat('!'))
            t += '!';
        return t;
    }
    void directives(Selection &f) {
        while (eat('@')) {
            auto dir = name();
            require(dir == "include" || dir == "skip", "unsupported directive");
            require(!f.directives.contains(dir), "duplicate directive");
            expect('(');
            auto args = pairs(')');
            require(args.size() == 1 && args.contains("if"), "invalid directive");
            f.directives[dir] = std::move(args.at("if"));
        }
    }
    std::vector<Selection> selection(Text type, int depth = 0) {
        require(depth < 15, "selection too deep");
        std::vector<Selection> selections;
        expect('{');
        while (!eat('}')) {
            require(++nodes <= 4096 && selections.size() < 256, "too many fields");
            auto &f = selections.emplace_back();
            if (text.starts_with("...")) {
                text.remove_prefix(3);
                skip();
                f.type = type;
                if (!text.starts_with('{') && !text.starts_with('@')) {
                    auto target = name();
                    if (target == "on")
                        require(name() == type, "incompatible inline fragment");
                    else
                        f.name = std::move(target);
                }
                directives(f);
                if (f.name.empty())
                    f.children = selection(type, depth + 1);
                continue;
            }
            auto offset = source.size() - text.size();
            f.key = name();
            f.name = eat(':') ? name() : f.key;
            f.field = lookup(type, f.name);
            if (!f.field)
                throw ValidationError(source.substr(0, offset), "Cannot query field \"" + f.name +
                                                                    "\" on type \"" +
                                                                    std::string(type) + "\".");
            f.type = strip(f.field->type);
            if (eat('(')) {
                auto start = text.size();
                f.args = pairs(')', 0, false, f.field);
                require(!f.args.empty(), "empty arguments");
                f.arg_bytes = start - text.size();
            }
            for (auto [k, t] : f.field->args)
                if (t.ends_with('!') && !f.args.contains(k))
                    throw ValidationError(source.substr(0, offset),
                                          "Field \"" + f.name + "\" argument \"" + std::string(k) +
                                              "\" of type \"" + std::string(t) +
                                              "\" is required but not provided.");
            directives(f);
            if (!scalar(f.type))
                f.children = selection(f.type, depth + 1);
        }
        require(!selections.empty(), "empty selection");
        return selections;
    }
    void merge(std::vector<Selection> &out, const std::vector<Selection> &items, bool hidden = false,
               int depth = 0) {
        require(depth < 15, "expanded selection too deep");
        for (const auto &f : items) {
            require(++expanded <= 4096, "expanded selection too complex");
            bool omit = hidden;
            for (auto &[dir, condition] : f.directives.items()) {
                auto flag = condition;
                validate("Boolean!", flag);
                if (selected)
                    omit |= (dir == "skip") == flag.get<bool>();
            }
            if (f.key.empty()) {
                if (f.name.empty())
                    merge(out, f.children, omit, depth + 1);
                else {
                    auto it = fragments.find(f.name);
                    require(it != fragments.end(), "unknown fragment");
                    auto &frag = it->second;
                    require(frag.type == f.type, "incompatible fragment");
                    require(!frag.visiting, "cyclic fragment");
                    frag.used = frag.visiting = true;
                    merge(out, frag.fields, omit, depth + 1);
                    frag.visiting = false;
                }
                continue;
            }
            charge(f.arg_bytes);
            auto pos = std::find_if(out.begin(), out.end(), [&](auto &s) { return s.key == f.key; });
            if (pos == out.end()) {
                require(out.size() < 256, "too many expanded fields");
                out.push_back({f.key, f.name, f.args, {}, f.type, omit});
                pos = out.end() - 1;
                pos->field = f.field;
            } else {
                require(pos->name == f.name && same_input(pos->args, f.args),
                        "conflicting response key");
                // Serial mutation order follows the first included occurrence.
                if (pos->omit && !omit) {
                    std::rotate(pos, pos + 1, out.end());
                    pos = out.end() - 1;
                    pos->omit = false;
                }
            }
            // Hidden branches participate in validation but never contribute
            // visible children when a sibling selects the same parent.
            if (!f.children.empty())
                merge(pos->children, f.children, omit, depth + 1);
        }
    }
    void bind(Text type, std::vector<Selection> &fields, Json &errors) {
        for (auto &f : fields) {
            const auto &def = *f.field;
            auto before = errors.size();
            for (auto &[k, v] : f.args.items()) {
                const bool allow_negative = (type == "Query" && f.name == "block" && k == "number") ||
                                            (type == "Block" && k == "index");
                validate(def.args.at(k), v,
                         {.allow_negative = allow_negative, .errors = selected ? &errors : nullptr});
            }
            // Like Geth, omit fields whose arguments failed scalar conversion.
            // Continue validating every selection before resolving siblings.
            f.omit |= errors.size() != before;
            for (auto it = f.args.begin(); it != f.args.end();)
                if (it->is_null())
                    it = f.args.erase(it);
                else
                    ++it;
            bind(f.type, f.children, errors);
        }
    }
    void variable() {
        require(++nodes <= 4096, "too many variables");
        expect('$');
        auto offset = source.size() - text.size() - 1;
        skip();
        auto name_offset = source.size() - text.size();
        auto key = name();
        if (auto it = declared.find(key); it != declared.end())
            throw ValidationError(source.substr(0, it->second.name_offset),
                                  "There can be only one variable named \"" + key + "\".",
                                  source.substr(0, name_offset));
        expect(':');
        auto type = variable_type();
        Json fallback;
        if (eat('=')) {
            fallback = value(0, true);
            validate(type, fallback, {.allow_negative = true});
        }
        bool has_default = !fallback.is_null();
        declared.emplace(key, Variable{type, std::move(fallback), 0, offset, name_offset, has_default});
    }

  public:
    explicit Parser(const Json &request)
        : source(str(request.at("query"))), text(source),
          variables(request.value("variables", Json::object())) {
        if (variables.is_null())
            variables = Json::object();
        require(text.size() <= 131072 && variables.is_object(), "invalid query or variables");
    }
    Operation parse(const Json &request) {
        std::vector<Definition> definitions;
        std::set<std::string> names;
        for (skip(); !text.empty(); skip()) {
            require(++nodes <= 4096, "too many definitions");
            auto offset = source.size() - text.size();
            auto kind = text.starts_with('{') ? "query" : name();
            if (kind == "fragment") {
                auto key = name();
                require(key != "on" && name() == "on", "invalid fragment definition");
                auto type = object_type(name());
                require(fragments.emplace(key, Fragment{type, selection(type)}).second,
                        "duplicate fragment");
                continue;
            }
            require(kind == "query" || kind == "mutation", "expected a query or mutation");
            Text root = kind == "mutation" ? "Mutation" : "Query";
            std::string key;
            skip();
            if (!text.starts_with('(') && !text.starts_with('{'))
                key = name();
            require(names.empty() || (!key.empty() && !names.contains("")),
                    "anonymous operation must be the only operation");
            require(names.insert(key).second, "duplicate operation name");
            declared.clear();
            if (eat('(')) {
                do {
                    variable();
                } while (!eat(')'));
            }
            definitions.push_back({root, std::move(key), offset, std::move(declared), selection(root)});
        }
        require(!definitions.empty(), "missing operation");
        Text requested;
        if (request.contains("operationName") && !request.at("operationName").is_null())
            requested = str(request.at("operationName"));
        require(definitions.size() == 1 || !requested.empty(), "operation name required");
        Operation result{};
        for (auto &def : definitions) {
            op = std::move(def.name);
            op_offset = def.offset;
            declared = std::move(def.variables);
            selected = requested.empty() || requested == op;
            if (selected) {
                for (auto &[key, var] : declared) {
                    if (auto it = variables.find(key); it != variables.end())
                        var.value = std::move(*it);
                    validate(var.type, var.value,
                             {.literal = false, .variable = key, .offset = var.offset});
                    var.bytes = var.value.dump().size();
                }
            }
            // Fragment expansion and input limits are shared by the document.
            Operation current{def.root, {}};
            merge(current.fields, def.fields);
            bind(current.root, current.fields, current.errors);
            for (const auto &[name, var] : declared)
                if (!var.used)
                    throw ValidationError(source.substr(0, var.offset),
                                          "Variable \"$" + name + "\" is never used" +
                                              (op.empty() ? "" : " in operation \"" + op + "\"") + ".");
            if (selected)
                result = std::move(current);
        }
        require(!result.root.empty(), "unknown operation");
        for (const auto &[_, frag] : fragments)
            require(frag.used, "unused fragment");
        return result;
    }
};

// Keep response paths on the traversal stack. Allocate their JSON form only
// when a resolver fails. Keys are response aliases and list indices are numbers.
struct Path {
    const Path *parent;
    Text key;
    size_t index = 0;

    Json json() const {
        auto result = parent ? parent->json() : Json::array();
        if (key.empty())
            result.push_back(index);
        else
            result.push_back(std::string(key));
        return result;
    }
};

class Executor {
    Node &node;
    bool legacy;
    Json historical_price;
    std::optional<uint64_t> query_height;
    size_t remaining = 32768, bytes_left = 16u << 20, calls = 1024, simulations = 8;
    Json errors;
    // A transaction can appear on multiple branches. Keep at most one block
    // of receipts per query, selected by the actual block in the result.
    Json receipt_block, receipts, raw_receipts;
    Json ommer_parent, ommer_headers, ommer_hash, ommer_body;
    std::optional<PendingBlock> candidate;
    bool attempted = false;

    // Resource exhaustion stops the operation. Ordinary field errors may
    // leave usable data in other fields of the same query.
    struct Limit : Invalid {
        using Invalid::Invalid;
    };
    static void budget(bool ok, const char *message) {
        if (!ok)
            throw Limit(message);
    }
    void report(const Path &path, Text message) {
        budget(errors.size() < max_errors, "too many GraphQL errors");
        errors.push_back({{"message", std::string(message.substr(0, 512))}, {"path", path.json()}});
    }
    Json resolve(const Path &path, bool required, auto read) {
        auto count = errors.size();
        try {
            auto v = read();
            if (v.is_null() && required && count == errors.size())
                report(path, "Non-null field returned null");
            return v;
        } catch (const Limit &) {
            throw;
        } catch (const Invalid &e) {
            report(path, e.what());
        } catch (const RpcError &e) {
            report(path, e.what());
        } catch (const Json::exception &) {
            report(path, "Invalid GraphQL parameters");
        }
        return nullptr;
    }

    void charge_lookup(size_t count = 1) {
        budget(calls >= count, "too many lookups");
        calls -= count;
    }
    PendingBlock &pending_state() {
        if (!candidate) {
            require(!attempted, "pending state unavailable");
            attempted = true;
            budget(simulations > 0, "too many simulations");
            --simulations;
            candidate.emplace(node.pending_block());
        }
        return *candidate;
    }
    Json rpc(const std::string &method, Json params = Json::array()) {
        charge_lookup();
        return node.request(method, params);
    }
    uint64_t height() {
        // The chain head stays pinned throughout this operation.
        if (!query_height)
            query_height = u64(rpc("eth_blockNumber"));
        return *query_height;
    }
    static void check_order(uint64_t first, uint64_t last) {
        require(first <= last, "invalid from and to block combination: from > to");
    }
    Json current_price() {
        const auto head = rpc("eth_getHeaderByNumber", {"latest"});
        const auto tip = quantity(rpc("eth_maxPriorityFeePerGas"));
        const auto base = quantity(head.value("baseFeePerGas", "0x0"));
        return qty(tip + std::min(base, ~tip));
    }
    Json gas_price() {
        if (!legacy)
            return current_price();
        // Aliases share a single lookback for this pinned head.
        if (historical_price.is_null()) {
            charge_lookup(100);
            auto price = node.graph_historical_price();
            historical_price = price ? Json(qty(*price)) : current_price();
        }
        return historical_price;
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
        require(!(arg.contains("hash") && arg.contains("number")),
                "only one of number or hash must be specified");
        if (arg.contains("number") && arg.at("number").is_number_integer() && arg.at("number") < 0)
            return nullptr;
        Json result = arg.contains("hash")
                          ? rpc("eth_getBlockByHash", {arg.at("hash"), true})
                          : rpc("eth_getBlockByNumber", {arg.value("number", "latest"), true});
        require(!result.is_null(),
                arg.contains("hash") ? "header for hash not found" : "block not found");
        return result;
    }
    const Json &body(const Json &obj) {
        if (obj.contains("transactions"))
            return obj;
        // Only an ommer can arrive as a bare header. Look up its own block
        // by hash, never the canonical block at the same height. Cache misses
        // too, since a selection often asks for both lists and their counts.
        const auto &id = obj.at("hash");
        if (id != ommer_hash) {
            ommer_body = rpc("eth_getBlockByHash", {id, true});
            ommer_hash = id;
        }
        return ommer_body;
    }
    Json body_member(const Json &obj, const Selection &s, bool transactions) {
        const auto &block = body(obj);
        if (block.is_null())
            return nullptr;
        const auto &items = block.at(transactions ? "transactions" : "uncles");
        if (s.name == "transactionCount" || s.name == "ommerCount")
            return qty(items.size());
        const bool indexed = s.args.contains("index");
        uint64_t index = 0;
        if (indexed) {
            const auto &arg = s.args.at("index");
            if (arg.is_number_integer() && arg < 0)
                return nullptr;
            index = u64(arg);
            if (index >= items.size())
                return nullptr;
        }
        if (transactions || items.empty())
            return indexed ? items.at(index) : items;
        const auto &parent = block.at("hash");
        if (parent != ommer_parent) {
            charge_lookup();
            ommer_headers = node.graph_ommers(field<Hash>(parent));
            ommer_parent = parent;
        }
        return indexed ? ommer_headers.at(index) : ommer_headers;
    }
    Json logs(Json filter, const Json &where) {
        if (!where.is_null())
            filter["blockHash"] = where;
        else if (filter.contains("fromBlock") || filter.contains("toBlock")) {
            // Both omitted bounds default to latest. Explicit reversed bounds
            // fail before the log filter evaluates defaults and the head.
            auto tip = height();
            const bool from = filter.contains("fromBlock"), to = filter.contains("toBlock");
            auto first = from ? u64(filter.at("fromBlock")) : tip;
            auto last = to ? u64(filter.at("toBlock")) : tip;
            if (from && to)
                check_order(first, last);
            else
                require(first <= last, "invalid block range params");
            require(last <= tip, "block range extends beyond current head block");
        }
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
    Json call(const Selection &sel, const Json &tag, bool pending) {
        budget(simulations > 0, "too many simulations");
        --simulations;
        const auto &data = sel.args.at("data");
        if (sel.name == "estimateGas")
            return rpc("eth_estimateGas", {data, tag});
        Json opts{{"tracer", "callTracer"}, {"tracerConfig", {{"onlyTopCall", true}}}};
        Json trace;
        if (pending) {
            charge_lookup();
            trace = node.graph_call(pending_state(), data, opts);
        } else
            trace = rpc("debug_traceCall", {data, tag, opts});
        return Json{{"data", trace.value("output", "0x")},
                    {"status", trace.contains("error") ? "0x0" : "0x1"},
                    {"gasUsed", trace.at("gasUsed")}};
    }
    Json receipt(const Json &tx, const Selection &s, Text field = {}) {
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
        return member(row, field.empty() ? Text(s.name) : field);
    }
    Json transaction(const Json &tx, const Selection &s) {
        const auto &k = s.name;
        if (k == "inputData")
            return tx.at("input");
        if (k == "index")
            return member(tx, "transactionIndex");
        if (k == "accessList" && tx.at("type") == "0x0")
            return Json::array();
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
            if (member(tx, "blockHash").is_null())
                return nullptr;
            // Frame GASPRICE uses the reservation. Only the receipt knows the settled tip.
            auto price = tx.at("type") == "0x6" ? quantity(receipt(tx, s, "effectiveGasPrice"))
                                                : quantity(tx.at("gasPrice"));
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
    Json rows(const Path &path, const Selection &s, size_t size, auto row) {
        budget(size <= remaining, "result too large");
        bool required = s.field->type.ends_with("!]") || s.field->type.ends_with("!]!");
        auto values = Json::array();
        bool failed = false;
        for (size_t i = 0; i < size; ++i) {
            Path entry{&path, {}, i};
            auto v =
                resolve(entry, required, [&] { return project(s.type, row(i), s.children, &entry); });
            if (v.is_null() && required)
                failed = true;
            if (!failed)
                values.push_back(std::move(v));
        }
        return failed ? Json(nullptr) : std::move(values);
    }
    Json get(Text type, const Json &obj, const Selection &s, const Path &path) {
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
                require(args.contains("from"), "from block number must be specified");
                auto tip = height();
                auto first = u64(args.at("from"));
                auto last = args.contains("to") ? u64(args.at("to")) : tip;
                check_order(first, last);
                require(last - first < 128, "invalid block range");
                last = std::min(last, tip);
                // Stream the range one full block at a time.
                return rows(path, s, first > last ? 0 : last - first + 1,
                            [&](size_t i) { return block({{"number", qty(first + i)}}); });
            }
            if (k == "logs")
                return logs(args.at("filter"), nullptr);
            if (k == "transaction")
                return rpc("eth_getTransactionByHash", {args.at("hash")});
            if (k == "pending")
                return Json::object();
            if (k == "syncing") {
                auto v = rpc("eth_syncing");
                return v == false ? Json(nullptr) : v;
            }
            if (k == "gasPrice")
                return gas_price();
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
            if (where == "pending") {
                charge_lookup();
                auto &state = pending_state();
                auto record =
                    read_account(state.store, state.block.h.state_root, field<Address>(address))
                        .value_or(Record{});
                if (k == "balance")
                    return qty(record.info.balance);
                if (k == "code")
                    return record.info.code_hash == evmone::state::Account::EMPTY_CODE_HASH
                               ? "0x"
                               : hex_data(state.store.get(record.info.code_hash));
                return hex_data(read_slot(state.store, record.storage, field<Hash>(args.at("slot"))));
            }
            if (k == "balance")
                return rpc("eth_getBalance", {address, where});
            if (k == "code")
                return rpc("eth_getCode", {address, where});
            return rpc("eth_getStorageAt", {address, args.at("slot"), where});
        }
        if (type == "Block" || type == "Pending") {
            if (k == "account")
                return account(args.at("address"), type == "Pending" ? Json("pending") : at(obj));
            if (type == "Pending" && k == "transactions")
                return rpc("eth_pendingTransactions");
            if (type == "Pending" && k == "transactionCount")
                return rpc("txpool_status").at("pending");
            if (k == "transactions" || k == "transactionCount" || k == "transactionAt")
                return body_member(obj, s, true);
            if (k == "ommers" || k == "ommerCount" || k == "ommerAt")
                return body_member(obj, s, false);
            if (k == "call" || k == "estimateGas")
                return call(s, at(obj), type == "Pending");
            if (k == "parent")
                return u64(obj.at("number")) == 0
                           ? Json(nullptr)
                           : rpc("eth_getBlockByHash", {obj.at("parentHash"), true});
            if (k == "miner")
                return account(obj.at(k), args.value("block", "latest"));
            if (k == "ommerHash")
                return obj.at("sha3Uncles");
            if (k == "rawHeader" && obj.contains("rawHeader"))
                return obj.at("rawHeader");
            if (k == "totalDifficulty")
                return qty(node.graph_difficulty(field<Hash>(obj.at("hash"))));
            if (k == "nextBaseFeePerGas")
                return node.graph_next_fee(obj);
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

    Json project(Text type, const Json &obj, const std::vector<Selection> &selection,
                 const Path *parent) {
        if (obj.is_null())
            return nullptr;
        Json result = Json::object();
        bool failed = false;
        for (auto &f : selection) {
            if (f.omit)
                continue;
            budget(remaining > 0, "result too complex");
            --remaining;
            Path path{parent, f.key};
            bool required = f.field->type.ends_with('!');
            auto v = resolve(path, required, [&] {
                // Stream all pool entries in admission order for the legacy
                // view. Nonce gaps never affect pending execution or accounts.
                if (legacy && type == "Pending" &&
                    (f.name == "transactionCount" || f.name == "transactions")) {
                    charge_lookup();
                    const auto count = node.graph_pool_size();
                    if (f.name == "transactionCount")
                        return Json(qty(count));
                    return rows(path, f, count, [&](size_t i) { return node.graph_pool_tx(i); });
                }
                auto value = get(type, obj, f, path);
                if (f.children.empty() || (type == "Query" && f.name == "blocks"))
                    return value;
                if (value.is_array())
                    return rows(path, f, value.size(),
                                [&](size_t i) -> const Json & { return value.at(i); });
                return project(f.type, value, f.children, &path);
            });
            if (v.is_null() && required) {
                failed = true;
                if (type == "Mutation")
                    break;
            }
            if (f.children.empty()) {
                auto length = v.is_string() ? str(v).size() : v.dump().size();
                budget(length + f.key.size() + 4 <= bytes_left, "result too large");
                bytes_left -= length + f.key.size() + 4;
            }
            if (!failed)
                result[f.key] = std::move(v);
        }
        return failed ? Json(nullptr) : std::move(result);
    }

  public:
    Executor(Node &n, bool compat) : node(n), legacy(compat) {}
    GraphResponse execute(Operation op) {
        Json body;
        errors = std::move(op.errors);
        body["data"] = project(op.root, Json::object(), op.fields, nullptr);
        if (errors.empty())
            return {200, std::move(body)};
        body["errors"] = std::move(errors);
        return {400, std::move(body)};
    }
};
} // namespace gql

GraphResponse graphql(Node &node, const Json &request, bool legacy) {
    auto error = [](int status, std::string message) {
        return GraphResponse{status,
                             Json{{"errors", Json::array({{{"message", message.substr(0, 512)}}})}}};
    };
    try {
        return gql::Executor(node, legacy).execute(gql::Parser(request).parse(request));
    } catch (const gql::ValidationError &e) {
        auto response = error(400, e.what());
        response.body["errors"][0]["locations"] = e.locations;
        return response;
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

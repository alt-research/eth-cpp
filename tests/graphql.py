"""GraphQL over the public loopback HTTP port, with real node state."""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch
from engine import LOG_CALLS, RAW, SENDER, TO, ZERO, extended_genesis, fc, start
from inclusion import genesis as fork_genesis
from wallet import DEV_FILE, DYNAMIC, LEGACY


def operations(post, head):
    # Variables have operation-local scope, even through shared fragments.
    doc = """
        query Read($value:Long!, $show:Boolean!) { ...Header }
        fragment Header on Query { block(number:$value) @include(if:$show) { hash } }
        query Default($value:Long=0, $show:Boolean=true) { ...Header chainID }
        query Balance($value:Address!) { block { account(address:$value) { address } } }
        mutation Write($value:Bytes!) { sendRawTransaction(data:$value) }
    """
    assert post(doc, operation="Read", variables=dict(value=0, show=True)) == {
        "block": {"hash": head}}
    assert post(doc, operation="Default") == {"block": {"hash": head}, "chainID": "0x7a69"}
    assert post(doc, operation="Default", variables=dict(show=False)) == {"chainID": "0x7a69"}
    assert post(doc, operation="Balance", variables=dict(value=SENDER)) == {
        "block": {"account": {"address": SENDER}}}
    post(doc, operation="Read", variables=dict(show=True), status=400)
    for name in (None, "", "read", False, ["Default"]):
        post(doc, operation=name, status=400)
    # No mutation may run before the entire document passes validation.
    write = 'mutation Write {sendRawTransaction(data:"' + RAW + '")} '
    for invalid in [
        "{chainID}", "query Write{chainID}", "query Other{unknown}",
        "query Other{block(number:$missing){hash}}", "query Other($flag:Boolean!){chainID}",
        "query Other($x:Address!){block(number:$x){hash}}",
        "query Other{chainID @skip(if:1)}", 'query Other{block(number:"0x00"){hash}}',
        "query Other{...Bad} fragment Bad on Query{...Bad}",
        "query Other{a:gasPrice a:chainID}",
    ]:
        post(write + invalid, operation="Write", status=400)
    post("{chainID} " + write, operation="Write", status=400)
    assert post(write + "query Read{chainID}", operation="Read") == {"chainID": "0x7a69"}
    assert post("{pending{transactionCount}}") == {"pending": {"transactionCount": "0x0"}}


def fragments(post, head):
    # Definitions can precede or follow the operation. The selection order
    # and the value of a directive must not leak fields from omitted spreads.
    query = """
        fragment Identity on Block {
          account(address:$who) { address ...Nonce }
          ... on Block @skip(if:$show) { __typename }
        }
        query Head($who:Address!, $show:Boolean=true) {
          ...Summary @skip(if:true)
          block { ...Identity hash }
          ... on Query { ...Summary @include(if:$show) }
          ... @skip(if:true) { block { timestamp } }
        }
        fragment Nonce on Account { n:transactionCount }
        fragment Summary on Query {
          block { number hash account(address:$who) { code ...Nonce } }
        }
    """
    account = dict(address=SENDER, n="0x0")
    assert post(query, variables=dict(who=SENDER), operation="Head") == {
        "block": dict(number="0x0", hash=head, account=dict(account, code="0x"))}
    assert post(query, variables=dict(who=SENDER, show=False)) == {
        "block": dict(__typename="Block", hash=head, account=account)}
    post(query, variables=dict(who=SENDER, show=None), status=400)
    post("query($show:Boolean! = null){ ... @include(if:$show){ chainID } }",
         variables=dict(show=True), status=400)
    post("query($f:FilterCriteria!){ logs(filter:$f){index} }",
         variables={"f": {"$": "f"}}, status=400)
    assert post("{ chainID chainID ... { ...Q } } fragment Q on Query { chainID }") == {
        "chainID": "0x7a69"}
    assert post("{ block { ... on Block @include(if:false) { hash } } }") == {"block": {}}
    assert post("""fragment B on Block {number ... on Block {hash}}
                   { blocks(from:0,to:2) { ...B } }""") == {
        "blocks": [dict(number="0x0", hash=head)]}
    # Argument order, including order inside input objects, is immaterial.
    assert post("""{ logs(filter:{addresses:[],topics:[]}){data}
                     ... on Query {logs(filter:{topics:[],addresses:[]}){index}} }""") == {"logs": []}
    # Merged fields run once. Distinct aliases retain their simulation cost.
    call = 'call(data:{to:"' + SENDER + '"}){status}'
    assert post("{block{" + "...Run " * 12 + "}} fragment Run on Block {" + call + "}") == {
        "block": {"call": {"status": "0x1"}}}
    post("{block{" + " ".join(f"a{i}:{call}" for i in range(9)) + "}}", status=400)
    # A pending projection counts once, even across aliased calls.
    assert len(post("{pending{" + " ".join(f"a{i}:{call}" for i in range(7)) + "}}")["pending"]) == 7
    post("{pending{" + " ".join(f"a{i}:{call}" for i in range(8)) + "}}", status=400)
    for bad in [
            "{ ...Missing @skip(if:true) }",
            "{ ...F } fragment F on Account { address }",
            "{ ...F } fragment F on String { __typename }",
            "{ ...F } fragment F on CallData { __typename }",
            "{ ...F } fragment F on Unknown { __typename }",
            "{ ...F } fragment F on Query { chainID } fragment F on Query { gasPrice }",
            "{ ...F } fragment F on Query @skip(if:false) { chainID }",
            "{ ...F } fragment F on Query { ...F }",
            "{ ...A } fragment A on Query { ...B @skip(if:true) } fragment B on Query { ...A }",
            "{ chainID } fragment Unused on Query { chainID }",
            "fragment Q on Query { chainID }",
            "fragment on on Query { chainID } { chainID }",
            "{ ... on Block { number } }", "{ ... on Query {} }", "{ ... }",
            "{ ... @skip(if:true) @skip(if:false) {chainID} }",
            "{ ...F @include(unless:true) } fragment F on Query {chainID}",
            "{ ...F @skip(if:1) } fragment F on Query {chainID}",
            "{ ...F @skip(if:$missing) } fragment F on Query {chainID}",
            "{ ... @skip(if:true) { block { account { address } } } }",
            "{ chainID ... on Query @skip(if:true) { chainID:gasPrice } }",
            "{ block{v:number} ...F } fragment F on Query { block{v:hash} }",
            "{ b:block(number:0){hash} b:block(number:1){hash} }",
            '{ b:block(number:0){hash} b:block(number:"0"){hash} }',
            "query ($a:Long=0,$b:Long=0) { b:block(number:$a){hash} b:block(number:$b){number} }",
            "query ($n:Long=1) { ...F @include(if:$n) } fragment F on Query {chainID}",
            "query ($n:Long=0) { ...F } fragment F on Query { chainID }",
            "query ($n:Long=0,$m:Long=$n) { block(number:$m){hash} }"]:
        post(bad, status=400)
    # The expanded tree is bounded independently of the small source text.
    for depth, width in [(18, 1), (9, 3)]:
        source = "{ ...F0 } "
        for i in range(depth):
            source += f"fragment F{i} on Query {{" + f"...F{i + 1} " * width + "} "
        post(source + f"fragment F{depth} on Query {{ chainID }}", status=400)
    names = [f"a{i}:chainID" for i in range(257)]
    post("{ ...F " + names[-1] + " } fragment F on Query { " + " ".join(names[:-1]) + " }",
         status=400)


def resolver_errors(post):
    # Geth validates the field at the alias location, even in a later fragment.
    source = 'query Example { ...Head }\r\n# test π\nfragment Head on Query {\n block { badAlias:noSuchField } }'
    for query, message, line, column in [
        (source, 'Cannot query field "noSuchField" on type "Block".', 4, 10),
        ('{ block(unknown:42) { number } }',
         'Unknown argument "unknown" on field "block" of type "Query".', 1, 9),
        ('{ block { account { balance } } }',
         'Field "account" argument "address" of type "Address!" is required but not provided.', 1, 11),
    ]:
        assert post(query, status=400) == {
            "errors": [dict(message=message, locations=[dict(line=line, column=column)])]}

    missing = f'block(number:0,hash:"{ZERO}"){{number}}'
    assert post("{missing:" + missing + " chainID}", status=400) == {
        "errors": [dict(message="only one of number or hash must be specified", path=["missing"])],
        "data": dict(missing=None, chainID="0x7a69")}
    assert post("{ chainID history:blocks { number } }", status=400) == {
        "errors": [dict(message="from block number must be specified", path=["history"])],
        "data": None}
    # Unknown heights keep the nullable field and the Hive/Besu HTTP error.
    for number in [1, "1", "0x1"]:
        assert post("query($n:Long!){chainID b:block(number:$n){hash}}",
                    variables=dict(n=number), status=400) == {
            "errors": [dict(message="block not found", path=["b"])],
            "data": dict(chainID="0x7a69", b=None)}
    assert post(f'{{b:block(hash:"{ZERO}"){{number}} chainID}}', status=400) == {
        "errors": [dict(message="header for hash not found", path=["b"])],
        "data": dict(chainID="0x7a69", b=None)}
    reversed_range = "invalid from and to block combination: from > to"
    for field, message in [
            ("blocks(from:1){number}", reversed_range),
            ("blocks(from:2,to:1){number}", reversed_range),
            ("logs(filter:{fromBlock:1,toBlock:0}){index}", reversed_range),
            ("logs(filter:{fromBlock:1}){index}", "invalid block range params"),
            ("logs(filter:{toBlock:1}){index}", "block range extends beyond current head block")]:
        assert post("{chainID r:" + field + "}", status=400) == {
            "errors": [dict(message=message, path=["r"])], "data": None}

    # A call is nullable, whereas estimateGas must propagate a failure up
    # through its enclosing block. Successful aliases retain their data.
    bad = '(data:{gasPrice:"0x1",maxFeePerGas:"0x2"})'
    result = post("{a:block{failed:call" + bad + "{status} number} b:block{bad:estimateGas" + bad +
                  "} chainID}", status=400)
    assert result["data"] == dict(a=dict(failed=None, number="0x0"), b=None, chainID="0x7a69")
    assert [e["path"] for e in result["errors"]] == [["a", "failed"], ["b", "bad"]]

    # More errors than the bounded response permits abort the operation.
    result = post("{" + " ".join(f"b{i}:" + missing for i in range(33)) + "}", status=400)
    assert result == {"errors": [{"message": "too many GraphQL errors"}]}
    # A non-null root failure must stop the next mutation before it submits.
    result = post('mutation { first:sendRawTransaction(data:"0x01") '
                  'second:sendRawTransaction(data:"' + RAW + '") }', status=400)
    assert result["data"] is None and [e["path"] for e in result["errors"]] == [["first"]]
    assert post("{pending{transactionCount}}") == {"pending": dict(transactionCount="0x0")}


def london_activation(root):
    genesis, blocks = root / "genesis.json", root / "empty.rlp"
    blocks.write_bytes(b"")
    query = json.dumps({"query": "{ block { baseFeePerGas nextBaseFeePerGas } }"})
    pending = json.dumps({"query": f'{{pending{{account(address:"{TO}"){{balance}}}}}}'})
    for height, expected in ((1, hex(1_000_000_000)), (2, None)):
        config = dict(chainId=31337, berlinBlock=0, londonBlock=height, terminalTotalDifficulty=10**15)
        genesis.write_text(json.dumps(dict(config=config, gasLimit="0x1c9c380",
                                           difficulty="0x100000", alloc={})))
        result = subprocess.run([sys.argv[1], "rpc-fixtures", genesis, blocks], capture_output=True,
                                text=True, input=query + "\n" + pending + "\n", timeout=5, check=True)
        head, error = map(json.loads, result.stdout.splitlines())
        assert head["body"]["data"]["block"] == dict(baseFeePerGas=None, nextBaseFeePerGas=expected)
        assert error["status"] == 400 and "post-Merge" in str(error), error


def pending_state(root, post, flags):
    chain = extended_genesis()
    # Return storage[0], first overwriting it from calldata when present.
    code = "0x36156009575f355f555b5f545f5260205ff3"
    chain["alloc"][TO] = dict(balance="0x0", code=code, storage={ZERO: "0x7"})
    def word(n):
        return "0x" + format(n, "064x")

    write = dict(DYNAMIC, gas="0x186a0", nonce="0x0", input=word(42), value="0x5")
    directory = root / "pending"
    directory.mkdir()
    with start(directory, genesis=chain, extra=flags) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        first = rpc("eth_sendTransaction", write)
        initcode = "0x6001600c60003960016000f300"
        rpc("eth_sendTransaction", dict(DYNAMIC, nonce="0x1", gas="0x186a0",
                                       to=None, value="0x0", input=initcode))
        created = "0x" + rpc("web3_sha3", "0xd694" + SENDER[2:] + "01")[-40:]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=SENDER,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        ident = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)["payloadId"]
        block = rpc("engine_getPayloadV3", ident)["executionPayload"]
        assert len(block["transactions"]) == 2
        query = """
            query($a:Address!, $c:Address!, $s:Bytes32!, $v:Bytes!) {
              pending {
                account(address:$a) { balance storage(slot:$s) code }
                deployed:account(address:$c) { code }
                before:call(data:{to:$a}) { status data }
                write:call(data:{to:$a,data:$v}) { status data }
                after:call(data:{to:$a}) { status data }
              }
            }
        """
        expected = dict(account=dict(balance="0x5", storage=word(42), code=code),
                        deployed=dict(code="0x00"), before=dict(status="0x1", data=word(42)),
                        write=dict(status="0x1", data=word(99)), after=dict(status="0x1", data=word(42)))
        variables = dict(a=TO, c=created, s=ZERO, v=word(99))
        assert post(query, variables=variables)["pending"] == expected
        assert rpc("engine_getPayloadV3", ident)["executionPayload"] == block
        assert rpc("eth_getStorageAt", TO, ZERO, "latest") == word(7)
        assert rpc("eth_getCode", created, "latest") == "0x"
        assert rpc("eth_getTransactionReceipt", first) is None
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        assert rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        assert rpc("eth_getStorageAt", TO, ZERO, "latest") == word(42)
        assert rpc("eth_getCode", created, "latest") == "0x00"
        assert post("{ pending { transactionCount } }")["pending"]["transactionCount"] == "0x0"
        assert rpc("engine_forkchoiceUpdatedV3", fc(head), None)["payloadStatus"]["status"] == "VALID"
        assert rpc("eth_getStorageAt", TO, ZERO, "latest") == word(7)
        assert post(query, variables=variables)["pending"] == expected
    directory = root / "budget"
    directory.mkdir()
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP="21000"), start(directory, genesis=chain, extra=flags) as rpc:
        rpc("eth_sendTransaction", write)
        post(f'{{pending{{account(address:"{TO}"){{balance}}}}}}', status=400)
        assert post("{pending{transactionCount}}")["pending"]["transactionCount"] == "0x1"
        # JSON-RPC shares the execution cap. Transaction-pool reads are still usable.
        rpc("eth_getBlockByNumber", "pending", False, error=-32005)
        rpc("eth_getStorageAt", TO, ZERO, "pending", error=-32005)
        rpc("eth_call", {"to": TO}, "pending", error=-32005)
        assert rpc("txpool_status")["pending"] == "0x1"
        assert rpc("eth_getStorageAt", TO, ZERO, "latest") == word(7)


def frame_prices(root, post, flags):
    from bogota_tracing import install
    from frame import DEST, rlp
    from inclusion import attrs

    directory = root / "frame-prices"
    directory.mkdir()
    spec = fork_genesis()
    senders = [bytes([i]) * 20 for i in (0x42, 0x43)]
    for sender in senders:
        spec["alloc"]["0x" + sender.hex()] = dict(balance=hex(10**18), code="0x60035f5faa")
    verify = [1, 3, b"", [20000, 0], 0, b""]
    action = [2, 0, DEST, [1_000_000, 0], 0, b""]
    fee, tip = 10**15, 10**9
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            start(directory, genesis=spec, extra=[*flags, "--graphql-legacy"]) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, parent, attrs(1, []))["hash"]
        for sender in senders:
            body = rlp([31337, [], 0, sender, [verify, action], [fee, tip], []])
            rpc("eth_sendRawTransaction", "0x06" + body.hex())
        pending = post("{pending{transactions{effectiveGasPrice effectiveTip}}}")
        assert pending["pending"]["transactions"] == [dict(effectiveGasPrice=None, effectiveTip=None)] * 2
        block = install(rpc, head, attrs(2, []))
        price = int(block["baseFeePerGas"], 16) + tip
        # Unused gas releases enough of the budget to pay the full priority fee.
        data = post("{gasPrice block{transactions{gas gasPrice effectiveGasPrice effectiveTip}}}")
        txs = data["block"]["transactions"]
        assert len(txs) == 2
        for tx in txs:
            assert int(tx["gasPrice"], 16) == fee // int(tx["gas"], 16) < price
            assert tx["effectiveGasPrice"] == hex(price)
            assert tx["effectiveTip"] == hex(tip), data
        assert data["gasPrice"] == hex(price), data


def legacy_profile(root, post, flags):
    directory = root / "profiles"
    directory.mkdir()
    legacy = [*flags, "--graphql-legacy"]
    bump = "--txpool-local-price-bump"
    fee, tip = 2_000_000_098, 101

    def bid(cap, premium):
        return dict(DYNAMIC, nonce="0x3", maxFeePerGas=hex(cap), maxPriorityFeePerGas=hex(premium))

    def submit(rpc, tx):
        raw = rpc("eth_signTransaction", tx)["raw"]
        return post('mutation($s:Bytes!){sendRawTransaction(data:$s)}',
                    variables=dict(s=raw))["sendRawTransaction"]

    def check_pool(rpc, queued=None, first=None):
        assert rpc("txpool_status") == dict(pending=hex(int(bool(first))), queued="0x1")
        assert [tx["hash"] for tx in rpc("eth_pendingTransactions")] == ([first] if first else [])
        query = ('{ pending { transactionCount transactions { hash nonce } estimateGas(data:{}) '
                 f'account(address:"{TO}") {{ balance }} }} }}')
        rows = [dict(hash=h, nonce=n) for h, n in [(first, "0x0"), (queued, "0x3")] if h]
        assert post(query)["pending"] == dict(transactionCount=hex(len(rows)), transactions=rows,
                                              estimateGas=hex(53000),
                                              account=dict(balance=LEGACY["value"] if first else "0x0"))

    # Restart the same journal with each policy independently selected.
    with start(directory, extra=flags) as rpc:
        queued = submit(rpc, bid(fee, tip))
        check_pool(rpc)
    with start(directory, extra=legacy) as rpc:
        check_pool(rpc, queued)
        rpc("eth_sendTransaction", bid(fee + 1, tip + 1), error=-32000)
        first = rpc("eth_sendTransaction", LEGACY)
        rows = post("{pending{transactions{hash}}}")["pending"]["transactions"]
        assert [row["hash"] for row in rows] == [queued, first]
    with start(directory, extra=[*flags, bump, "0"]) as rpc:
        check_pool(rpc, first=first)
        for weak in [bid(fee, tip + 1), bid(fee + 1, tip), bid(fee - 1, tip + 1)]:
            rpc("eth_sendTransaction", weak, error=-32000)
        assert rpc("eth_getTransactionByHash", queued)["hash"] == queued
        fee, tip = fee + 1, tip + 1
        queued = submit(rpc, bid(fee, tip))
    with start(directory, extra=[*legacy, bump, "17"]) as rpc:
        check_pool(rpc, queued, first)
        cap, premium = fee + fee * 17 // 100, tip + tip * 17 // 100
        rpc("eth_sendTransaction", bid(cap - 1, premium), error=-32000)
        rpc("eth_sendTransaction", bid(cap, premium - 1), error=-32000)
        changed = rpc("eth_sendTransaction", bid(cap, premium))
        assert changed != queued and rpc("eth_getTransactionByHash", queued) is None
        check_pool(rpc, changed, first)

    # Count each transaction once, use effective prices, and follow the chosen
    # branch on a reorg. Aliases share one bounded historical lookup.
    directory = root / "history-price"
    directory.mkdir()
    with start(directory, extra=legacy) as rpc:
        def confirm(parent, stamp, *txs):
            for tx in txs:
                rpc("eth_sendTransaction", tx)
            attrs = dict(timestamp=hex(stamp), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[])
            ident = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)["payloadId"]
            block = rpc("engine_getPayloadV3", ident)["executionPayload"]
            assert len(block["transactions"]) == len(txs)
            assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
            head = block["blockHash"]
            assert rpc("engine_forkchoiceUpdatedV3", fc(head), None)["payloadStatus"]["status"] == "VALID"
            return head, int(block["baseFeePerGas"], 16)

        genesis = rpc("eth_getBlockByNumber", "latest", False)
        assert post("{gasPrice}")["gasPrice"] == genesis["baseFeePerGas"]
        one, base = confirm(genesis["hash"], 12, dict(DYNAMIC, nonce="0x0"),
                            dict(LEGACY, nonce="0x1", gasPrice=hex(1_700_000_000)),
                            dict(LEGACY, nonce="0x2", gasPrice=hex(2_400_000_000)))
        assert post("{gasPrice}")["gasPrice"] == hex(base + 1)  # rank 1 of 3
        confirm(one, 24, bid(2_800_000_000, 2_700_000_000))
        estimate = rpc("eth_gasPrice")
        prices = post("{" + " ".join(f"p{i}:gasPrice" for i in range(20)) + "}")
        assert set(prices.values()) == {hex(1_700_000_000)}  # rank 2 of 4
        assert rpc("eth_gasPrice") == estimate != prices["p0"]
        assert rpc("engine_forkchoiceUpdatedV3", fc(one), None)["payloadStatus"]["status"] == "VALID"
        assert post("{gasPrice}")["gasPrice"] == hex(base + 1)

    for invalid in [[bump], [bump, "-1"], [bump, "0x1"], [bump, "101"], [bump, "0", bump, "8"],
                    ["--graphql-legacy"], ["--graphql-legacy", "--graphql-legacy"],
                    ["--mainnet-archive", "--rpc-port", "8545", bump, "0"]]:
        cmd = [sys.argv[1], "serve", "--genesis", Path(__file__).with_name("genesis.json"),
               "--data", directory, "--port", "0", *invalid]
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        reason = "missing option value" if invalid == [bump] else invalid[0]
        assert result.returncode and reason in result.stderr.decode(), result


def variable_errors(post):
    def check(query, variables, message, *locations):
        assert post(query, variables=variables, status=400) == {
            "errors": [dict(message=message, locations=[dict(line=i, column=j) for i, j in locations])]}

    check("query($a:Address!){logs(filter:{addresses:$a}){index}}", dict(a=SENDER),
          'Variable "$a" of type "Address!" used in position expecting type "[Address!]".',
          (1, 7), (1, 43))
    check("fragment F on Query { block {account(address:$n){address}} }\r\n query Test($n:Long!){...F}",
          dict(n=0), 'Variable "$n" of type "Long!" used in position expecting type "Address!".',
          (2, 13), (1, 46))
    check("query($n:Long=1){ ...F @include(if:$n) } fragment F on Query {chainID}", {},
          'Variable "$n" of type "Long!" used in position expecting type "Boolean!".',
          (1, 7), (1, 36))
    check("query Foo{block(number:$n){hash}}", {}, 'Variable "$n" is not defined by operation "Foo".',
          (1, 24), (1, 1))
    check("query Foo($n:Long){chainID}", {}, 'Variable "$n" is never used in operation "Foo".', (1, 11))
    check("query Foo($n:Long,$n:Long){block(number:$n){hash}}", dict(n=0),
          'There can be only one variable named "n".', (1, 12), (1, 20))
    check("query($f:FilterCriteria!){logs(filter:$f){index}}", dict(f=True),
          'Variable "f" must be an input object of type "FilterCriteria".', (1, 7))
    for values in [{}, {"a": None}]:
        check("query($a:Address!){block{account(address:$a){address}}}", values,
              'Variable "a" has invalid value null.\nExpected type "Address!", found null.', (1, 7))
    for topics, expected in [([None], "[Bytes32!]!"), ([[None]], "Bytes32!")]:
        check("query($t:[[Bytes32!]!]){logs(filter:{topics:$t}){index}}", dict(t=topics),
              f'Variable "t" has invalid value null.\nExpected type "{expected}", found null.', (1, 7))
    # The source offsets are different, but the same argument still merges.
    assert post("""query($a:Address!){
        logs(filter:{addresses:[$a]}) { index } logs(filter:{addresses:[$a]}) { topics }
    }""", variables=dict(a=SENDER)) == {"logs": []}
    post("""query($a:Address!, $b:Address!){
        logs(filter:{addresses:[$a]}) { index } logs(filter:{addresses:[$b]}) { topics }
    }""", variables=dict(a=SENDER, b=SENDER), status=400)


def scalar_inputs(post, head):
    # Bytes32 literals and supplied variables both use the decoded hash.
    upper = "0x" + head[2:].upper()
    assert post('query($h:Bytes32!){ a:block(hash:$h){hash} b:block(hash:"' + upper +
                '"){hash} }', variables=dict(h=upper)) == dict(a=dict(hash=head), b=dict(hash=head))
    for bad in (upper[2:], upper[:-2], upper + "00", upper[:-1] + "g"):
        post('query($h:Bytes32!){block(hash:$h){hash}}', variables=dict(h=bad), status=400)
    mixed = "0x" + SENDER[2:].upper()
    assert post("""query ($a:Address!, $i:Long!, $n:Long="+000") {
        block(number:$n) { account(address:$a) {address}
            low:transactionAt(index:-9223372036854775808){hash}
            high:transactionAt(index:$i){hash} }
        pending { account(address:$a) {address} }
    }""", variables=dict(a=mixed, i=2**64 - 1)) == {
        "block": dict(account=dict(address=SENDER), low=None, high=None),
        "pending": dict(account=dict(address=SENDER))}
    for value, message in [
            ("bad", 'strconv.ParseInt: parsing "bad": invalid syntax'),
            ("+-1", 'strconv.ParseInt: parsing "+-1": invalid syntax'),
            (str(2**64), f'strconv.ParseInt: parsing "{2**64}": value out of range'),
            ("0x", 'hex string "0x"'), ("0x00", "hex number with leading zero digits"),
            ("0xg", "invalid hex string"), (hex(2**64), "hex number > 64 bits"),
            (True, "unexpected type bool for Long")]:
        expected = {"errors": [{"message": message}], "data": {"chainID": "0x7a69"}}
        assert post("{chainID block(number:" + json.dumps(value) + "){number}}", status=400) == expected
        assert post("query($n:Long!){chainID block(number:$n){number}}",
                    variables=dict(n=value), status=400) == expected
    bad = post('{block{number transactionAt(index:"-"){hash}}}', status=400)
    assert bad["data"] == {"block": {"number": "0x0"}}
    bad = post('query($n:Long){block(number:$n){number}}',
               variables=dict(n="a" + "π" * 10000), status=400)
    assert bad["data"] == {} and len(bad["errors"][0]["message"]) <= 512
    post("{block(number:1.5){number}}", status=400)
    post("query($n:Long){block(number:$n){number}}", variables=dict(n=0.5), status=400)


def log_filters(post, receipts):
    event = receipts[1]["logs"][0]
    address, topic = event["address"], event["topics"][0]
    expected = [dict(index=event["logIndex"])]
    # A topic is one alternative in a single position. Coercion applies to
    # literals, defaults and JSON values supplied for list and object variables.
    assert post(f'''{{logs(filter:{{addresses:"{address}",topics:"{topic}"}}){{index}}
                     block{{logs(filter:{{addresses:"{address}",topics:["{topic}"]}}){{index}}}}}}''') == {
        "logs": expected, "block": {"logs": expected}}
    query = f'''query($a:[Address!]="{address}",$t:[[Bytes32!]!]="{topic}") {{
        logs(filter:{{addresses:$a,topics:$t}}) {{index}}
    }}'''
    assert post(query) == {"logs": expected}
    assert post(query, variables=dict(a=address, t=[topic])) == {"logs": expected}
    assert post(query, variables=dict(a=TO, t=topic)) == {"logs": []}
    assert post(query, variables=dict(t=[topic, topic])) == {"logs": []}
    assert post("query($f:FilterCriteria!){logs(filter:$f){index}}",
                variables=dict(f=dict(addresses=address, topics=[[ZERO, topic]]))) == {"logs": expected}
    for malformed in [[None], [[None]], "0x11", [topic] * 1025]:
        post(query, variables=dict(t=malformed), status=400)
    post("query($a:Address!){logs(filter:{addresses:$a}){index}}",
         variables=dict(a=address), status=400)


def test(root):
    with socket.socket() as stream:
        stream.bind(("127.0.0.1", 0))
        port = stream.getsockname()[1]
    flags = ["--rpc-port", str(port)]

    def post(query, *, variables=None, operation=None, status=200, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", "/graphql", json.dumps(dict(query=query, variables=variables,
                                                              operationName=operation)),
                         {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            wire = response.read()
            assert response.status == status, (query, response.status, wire[:300])
            if status not in (200, 400):
                return
            reply = json.loads(wire)
            if status == 400:
                assert "errors" in reply and "json.exception" not in str(reply), reply
                return reply
            else:
                return reply["data"]
        finally:
            conn.close()

    def public(method, params):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", "/", json.dumps(dict(jsonrpc="2.0", id=1, method=method,
                                                      params=params)), {"Content-Type":"application/json"})
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    trace = ["debug_traceCall", [{"to": SENDER}, "latest", {"tracer": "callTracer"}]]
    with start(root, extra=flags):
        post("{chainID}", status=404)
        assert public(*trace)["error"]["code"] == -32601
        assert public("trace_block", ["earliest"])["error"]["code"] == -32601
        assert public("trace_blockOpcodeGas", ["earliest"])["error"]["code"] == -32601
        assert public("trace_transactionOpcodeGas", [ZERO])["error"]["code"] == -32601
    with start(root, extra=[*flags, "--graphql", "--rpc-trace"]) as rpc:
        assert public(*trace)["result"] == rpc(trace[0], *trace[1])
        assert public("trace_block", ["earliest"])["result"] == []
        assert public("trace_blockOpcodeGas", ["earliest"])["result"] == rpc("trace_blockOpcodeGas", "earliest")
        assert public("trace_transactionOpcodeGas", [ZERO])["result"] is None
        assert public("trace_unknown", [])["error"]["code"] == -32601
        assert public("engine_exchangeCapabilities", [[]])["error"]["code"] == -32601
        assert public("engine_hasBlobs", [[ZERO]])["error"]["code"] == -32601
        assert public("admin_prune", [])["error"]["code"] == -32601
        header = rpc("eth_getBlockByNumber", "latest", False)
        assert post("{chainID syncing { currentBlock }}") == {"chainID": "0x7a69", "syncing": None}
        operations(post, header["hash"])
        fragments(post, header["hash"])
        resolver_errors(post)
        variable_errors(post)
        scalar_inputs(post, header["hash"])
        gas = post("{ gasPrice maxPriorityFeePerGas }")
        assert int(gas["gasPrice"], 16) == int(gas["maxPriorityFeePerGas"], 16) + int(header["baseFeePerGas"], 16)
        assert post("query($i:Long!){block{transactionAt(index:-1){hash} ommerAt(index:$i){hash}}}",
                    variables={"i": -1}) == {"block": dict(transactionAt=None, ommerAt=None)}
        assert post("""{ block {
            transactionCount transactions { hash } transactionAt(index:0) { hash }
            ommerCount ommers { hash } ommerAt(index:0) { hash }
        }}""") == {"block": dict(transactionCount="0x0", transactions=[], transactionAt=None,
                                 ommerCount="0x0", ommers=[], ommerAt=None)}
        assert post('query($n:Long!){ a:block(number:-1){hash} b:block(number:"-33"){hash} '
                    'c:block(number:$n){hash} }', variables={"n": -500}) == dict(a=None, b=None, c=None)
        assert post("{blocks(from:1,to:3){number}}") == {"blocks": []}
        source = """query Info($address: Address!, $height: Long = 0, $flag: Boolean!){
          head: block(number:$height) {
            __typename hash parent { number }
            account(address:$address) { address balance code @skip(if:$flag) }
          }
        }"""
        vars = dict(address=SENDER, flag=True)
        result = post(source, variables=vars, operation="Info")["head"]
        assert result == dict(__typename="Block", hash=header["hash"], parent=None,
                              account=dict(address=SENDER, balance=rpc("eth_getBalance", SENDER, "latest")))
        post(source, variables=vars, operation="Wrong", status=400)
        post(source, variables=dict(flag=True), status=400)
        assert post("{blocks(from:0,to:0){number hash}}") == {
            "blocks": [dict(number="0x0", hash=header["hash"])]}
        addr = "0x" + "09" * 20
        result = post('query ($a:Address!){ block { call(data:{to:$a}){ status data gasUsed } } }',
                      variables={"a": addr})["block"]["call"]
        assert result["data"] == "0x" + format(42, "064x") and result["status"] == "0x1"
        assert int(result["gasUsed"], 16) > 21000
        # A contract origin is valid for an unsigned simulation. Reading
        # storage through the origin must still execute its code.
        call = {"from": addr, "to": addr}
        assert rpc("eth_call", call, "latest") == result["data"]
        assert int(rpc("eth_estimateGas", call, "latest"), 16) >= 21000
        estimate = rpc("eth_estimateGas", dict(to=addr, data="0xabcd"), "latest")
        assert post('query($to:Address!){block{estimateGas(data:{to:$to,data:"0xAbCd"})}}',
                    variables=dict(to=addr)) == dict(block=dict(estimateGas=estimate))
        for bad in ["{unknown}", "{admin_prune}", "{ block { hash {number} } }",
                    "{block {account{address}}}", "{block(from:3){number}}", "{chainID chainID:gasPrice}",
                    "{blocks{number}}", "{blocks(from:0,to:128){number}}", "{blocks(from:-1){number}}",
                    "{block(number:-9223372036854775809){number}}", "{block(number:-01){hash}}",
                    "{chainID} mutation {sendRawTransaction(data:\"0x00\")}",
                    "{block{slotNumber(index:0)}}", "{block{blockAccessListHash{hash}}}",
                    "{block{" + "parent{" * 32 + "hash" + "}" * 34, "{block(number:1){hash}}"]:
            post(bad, status=400)
        post("{chainID}", headers={"Origin": "https://invalid.example"}, status=403)
        post("{chainID}", headers={"Content-Type": "text/plain"}, status=415)
        post("{chainID}", headers={"Host": "invalid.example"}, status=403)
        post('mutation {sendRawTransaction(data:"' + RAW + '") unknown}', status=400)
        post('mutation {sendRawTransaction(data:"' + RAW[2:] + '")}', status=400)
        prefix = "mutation Send($tx:Bytes!) {sendRawTransaction(data:$tx) ...More} "
        for invalid in ['sendRawTransaction(data:"0x01")', 'other:sendRawTransaction',
                        'other:sendRawTransaction(data:$missing)', '...More @skip(if:true)']:
            post(prefix + "fragment More on Mutation {" + invalid + "}", variables={"tx": RAW},
                 status=400)
        assert post("""mutation ($tx:Bytes!) { ...Send @skip(if:true) }
                       fragment Send on Mutation { sendRawTransaction(data:$tx) }""",
                    variables={"tx": RAW}) == {}
        assert post("{pending {transactionCount}}")["pending"]["transactionCount"] == "0x0"
        tx = post("query Other($tx:Long!){block(number:$tx){hash}} " + prefix + """fragment More on Mutation {
                   ... on Mutation { sendRawTransaction(data:$tx) }
                   sendRawTransaction(data:$tx)
                 }""",
                  operation="Send", variables={"tx": RAW})["sendRawTransaction"]
        assert tx == rpc("eth_getTransactionByHash", tx)["hash"]
        assert post("{ pending{transactionCount transactions{hash from{address}}} }")["pending"] == {
            "transactionCount": "0x1", "transactions": [{"hash": tx, "from": {"address": SENDER}}]}
        pending = post("""query ($a:Address!) {
          block { account(address:$a) { transactionCount } }
          pending { account(address:$a) { transactionCount balance }
                    estimateGas(data:{})
                    transactions { raw rawReceipt block { hash } status accessList { address } } }
        }""", variables={"a": SENDER})
        signed = rpc("eth_getTransactionByHash", tx)
        balance = int(rpc("eth_getBalance", SENDER, "latest"), 16)
        balance -= int(signed["value"], 16) + 21000 * int(signed["gasPrice"], 16)
        assert pending["block"]["account"]["transactionCount"] == "0x0"
        assert pending["pending"] == {
            "account": {"transactionCount": "0x1", "balance": hex(balance)},
            "estimateGas": hex(53000),
            "transactions": [dict(raw=RAW, rawReceipt="0x", block=None, status=None, accessList=[])]}

    key = root / "dev-wallet"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    wallet = [*flags, "--graphql", "--wallet-key", str(key)]
    pending_state(root, post, wallet)
    legacy_profile(root, post, wallet)
    frame_prices(root, post, [*flags, "--graphql"])
    london_activation(root)
    directory = root / "amsterdam"
    directory.mkdir()
    genesis = fork_genesis()
    del genesis["config"]["bogotaTime"]
    genesis["config"]["amsterdamTime"] = 12
    with start(directory, genesis=genesis, extra=[*flags, "--graphql"]) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        missing = dict(slotNumber=None, blockAccessListHash=None)
        assert post("{block {slotNumber blockAccessListHash}}") == {"block": missing}
        signed = {rpc("eth_sendRawTransaction", raw): raw for _, raw in LOG_CALLS}
        # The projected block crosses the Amsterdam activation boundary.
        assert post(f'{{pending{{account(address:"{SENDER}"){{balance}}}}}}')["pending"]["account"]["balance"] != rpc(
            "eth_getBalance", SENDER, "latest")
        attrs = dict(timestamp="0x24", slotNumber="0x3", prevRandao=ZERO,
                     suggestedFeeRecipient=TO, parentBeaconBlockRoot=ZERO,
                     withdrawals=[], targetGasLimit=genesis["gasLimit"])
        choice = rpc("engine_forkchoiceUpdatedV4", fc(parent), attrs)
        result = rpc("engine_getPayloadV6", choice["payloadId"])
        block = result["executionPayload"]
        assert len(block["transactions"]) == 2
        assert rpc("engine_newPayloadV5", block, [], ZERO, result["executionRequests"])["status"] == "VALID"
        head = block["blockHash"]
        receipts = rpc("eth_getBlockReceipts", head)
        raw = rpc("debug_getRawReceipts", head)
        query = """query ($hash: Bytes32!) {
          block(hash:$hash) {
            slotNumber blockAccessListHash parent { slotNumber blockAccessListHash }
            transactions {
              hash raw rawReceipt status gasUsed
              logs { index transaction { hash index block { hash slotNumber } } }
            }
          }
        }"""
        expected = dict(slotNumber="0x3", blockAccessListHash=rpc("web3_sha3", block["blockAccessList"]),
                        parent=missing, transactions=[])
        for i, receipt in enumerate(receipts):
            tx = receipt["transactionHash"]
            owner = dict(hash=tx, index=hex(i), block=dict(hash=head, slotNumber="0x3"))
            assert len(receipt["logs"]) == 2
            expected["transactions"].append(dict(
                hash=tx, raw=signed[tx], rawReceipt=raw[i], status="0x1", gasUsed=receipt["gasUsed"],
                logs=[dict(index=log["logIndex"], transaction=owner) for log in receipt["logs"]]))
        # The block is valid but its transactions are still pending by hash.
        # Receipt and log lookups must stay on the selected fork.
        assert rpc("eth_blockNumber") == "0x0"
        assert rpc("eth_getTransactionReceipt", receipts[0]["transactionHash"]) is None
        assert post(query, variables={"hash": head}) == {"block": expected}
        assert rpc("engine_forkchoiceUpdatedV4", fc(head), None)["payloadStatus"]["status"] == "VALID"
        assert post(query, variables={"hash": head}) == {"block": expected}
        log_filters(post, receipts)
        # A failed non-null transaction member nulls the nullable list, with
        # both array indices in the path. A nullable block result survives.
        errors = post("""{ chainID b:blocks(from:0,to:1) {
                            tx:transactions { src:from(block:77) { n:transactionCount } }
                          }}""", status=400)
        assert errors["data"] == dict(chainID="0x7a69", b=[dict(tx=[]), dict(tx=None)])
        assert [e["path"] for e in errors["errors"]] == [
            ["b", 1, "tx", i, "src", "n"] for i in range(2)]
        # Block entries and the range itself are non-null.
        errors = post("{ b:blocks(from:0,to:1){m:miner(block:99){funds:balance}} chainID }", status=400)
        assert errors["data"] is None
        assert [e["path"] for e in errors["errors"]] == [["b", i, "m", "funds"] for i in range(2)]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        test(Path(folder))
    print("GraphQL validation, null propagation, profiles, mutations and fork transitions passed")

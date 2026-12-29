"""GraphQL over the public loopback HTTP port, with real node state."""
import http.client
import json
from pathlib import Path
import socket
import tempfile
from engine import LOG_CALLS, RAW, SENDER, TO, ZERO, fc, start
from inclusion import genesis as fork_genesis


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
    with start(root, extra=[*flags, "--graphql", "--rpc-trace"]) as rpc:
        assert public(*trace)["result"] == rpc(trace[0], *trace[1])
        assert public("engine_exchangeCapabilities", [[]])["error"]["code"] == -32601
        assert public("admin_prune", [])["error"]["code"] == -32601
        header = rpc("eth_getBlockByNumber", "latest", False)
        assert post("{chainID syncing { currentBlock }}") == {"chainID": "0x7a69", "syncing": None}
        fragments(post, header["hash"])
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
        prefix = "mutation Send($tx:Bytes!) {sendRawTransaction(data:$tx) ...More} "
        for invalid in ['sendRawTransaction(data:"0x01")', 'other:sendRawTransaction',
                        'other:sendRawTransaction(data:$missing)', '...More @skip(if:true)']:
            post(prefix + "fragment More on Mutation {" + invalid + "}", variables={"tx": RAW},
                 status=400)
        assert post("""mutation ($tx:Bytes!) { ...Send @skip(if:true) }
                       fragment Send on Mutation { sendRawTransaction(data:$tx) }""",
                    variables={"tx": RAW}) == {}
        assert post("{pending {transactionCount}}")["pending"]["transactionCount"] == "0x0"
        tx = post(prefix + """fragment More on Mutation {
                   ... on Mutation { sendRawTransaction(data:$tx) }
                   sendRawTransaction(data:$tx)
                 }""",
                  variables={"tx": RAW})["sendRawTransaction"]
        assert tx == rpc("eth_getTransactionByHash", tx)["hash"]
        assert post("{ pending{transactionCount transactions{hash from{address}}} }")["pending"] == {
            "transactionCount": "0x1", "transactions": [{"hash": tx, "from": {"address": SENDER}}]}
        pending = post("""query ($a:Address!) {
          block { account(address:$a) { transactionCount } }
          pending { account(address:$a) { transactionCount balance }
                    transactions { raw rawReceipt block { hash } status } }
        }""", variables={"a": SENDER})
        assert pending["block"]["account"]["transactionCount"] == "0x0"
        assert pending["pending"] == {
            "account": {"transactionCount": "0x1", "balance": rpc("eth_getBalance", SENDER, "latest")},
            "transactions": [dict(raw=RAW, rawReceipt="0x", block=None, status=None)]}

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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        test(Path(folder))
    print("GraphQL queries, fragments, merging, variables, validation and loopback mutations passed")

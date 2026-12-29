"""GraphQL over the public loopback HTTP port, with real node state."""
import http.client
import json
from pathlib import Path
import socket
import tempfile
from engine import LOG_CALLS, RAW, SENDER, TO, ZERO, fc, start
from inclusion import genesis as fork_genesis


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
                    "{block {account{address}}}", "{block(from:3){number}}", "{chainID chainID}",
                    "{chainID} mutation {sendRawTransaction(data:\"0x00\")}",
                    "{block{slotNumber(index:0)}}", "{block{blockAccessListHash{hash}}}",
                    "{block{" + "parent{" * 32 + "hash" + "}" * 34, "{block(number:1){hash}}"]:
            post(bad, status=400)
        post("{chainID}", headers={"Origin": "https://invalid.example"}, status=403)
        post("{chainID}", headers={"Content-Type": "text/plain"}, status=415)
        post("{chainID}", headers={"Host": "invalid.example"}, status=403)
        post('mutation {sendRawTransaction(data:"' + RAW + '") unknown}', status=400)
        assert post("{pending {transactionCount}}")["pending"]["transactionCount"] == "0x0"
        tx = post("mutation ($tx:Bytes!){sendRawTransaction(data:$tx)}",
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
    print("GraphQL queries, variables, validation, mutation and loopback HTTP passed")

import asyncio
from copy import deepcopy
import json

import pytest

from zoj_lsp.profiles import REGISTRY
from zoj_lsp.protocol import (
    Document, MAX_DOCUMENT_BYTES, MAX_MESSAGE_BYTES, PeerPolicy, ProtocolError,
    encode_frame, parse_message, read_frame,
)

SID = "a" * 32


def ready_policy(profile="cpp17"):
    peer = PeerPolicy(REGISTRY[profile], SID)
    sent, _ = peer.from_client({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    peer.from_server({"jsonrpc": "2.0", "id": sent["id"], "result": {"capabilities": {"textDocumentSync": 2}}})
    peer.from_client({"jsonrpc": "2.0", "method": "initialized"})
    return peer


def open_document(peer, text="int main() {}", version=1):
    return peer.from_client({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
        "textDocument": {"uri": peer.document.uri, "languageId": peer.profile.language_id,
                         "version": version, "text": text}}})


def request(peer, method="textDocument/hover", request_id=7):
    return peer.from_client({"jsonrpc": "2.0", "id": request_id, "method": method, "params": {
        "textDocument": {"uri": peer.document.uri}, "position": {"line": 0, "character": 1}}})[0]


def change(peer, text, version=2):
    return peer.from_client({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {
        "textDocument": {"uri": peer.document.uri, "version": version}, "contentChanges": [{"text": text}]}})


@pytest.mark.parametrize("text", ['[]', '{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}',
                                    '{"x":' + '[' * 40 + '1' + ']' * 40 + '}', 'x' * (MAX_MESSAGE_BYTES + 1)])
def test_json_rejects_batches_duplicates_nonfinite_deep_and_large(text):
    with pytest.raises(ProtocolError):
        parse_message(text)


def test_framing_uses_utf8_byte_count_and_handles_split_reads():
    async def run():
        message = {"jsonrpc": "2.0", "method": "example", "params": {"text": "한글😀"}}
        frame = encode_frame(message)
        reader = asyncio.StreamReader(limit=8192)
        task = asyncio.create_task(read_frame(reader))
        for offset in range(0, len(frame), 3):
            reader.feed_data(frame[offset:offset + 3])
            await asyncio.sleep(0)
        reader.feed_eof()
        assert await task == message
    asyncio.run(run())


@pytest.mark.parametrize("frame", [b"Content-Length: 3\n\n{}", b"Content-Length: -1\r\n\r\n",
    b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
    b"Content-Length: 99999999\r\n\r\n", b"Content-Length: 4\r\n\r\n{}",
    b"Unexpected: x\r\nContent-Length: 2\r\n\r\n{}", b"x" * 9000 + b"\r\n\r\n"])
def test_malformed_truncated_or_oversized_stdio_frames_fail_closed(frame):
    async def run():
        reader = asyncio.StreamReader(limit=8192)
        reader.feed_data(frame)
        reader.feed_eof()
        with pytest.raises(ProtocolError):
            await read_frame(reader)
    asyncio.run(run())


def test_utf16_incremental_edits_crlf_and_surrogate_boundaries_are_transactional():
    doc = Document("file:///workspace/test/Main.cc", "cpp")
    doc.open({"textDocument": {"uri": doc.uri, "languageId": "cpp", "version": 1, "text": "A😀B\r\n한글\n"}})
    doc.change({"textDocument": {"uri": doc.uri, "version": 2}, "contentChanges": [
        {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 3}},
         "rangeLength": 2, "text": "ok"},
        {"range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 2}}, "text": "!"},
    ]})
    assert doc.text == "AokB\r\n한글!\n" and doc.version == 2
    old = doc.text
    with pytest.raises(ProtocolError):
        doc.change({"textDocument": {"uri": doc.uri, "version": 3}, "contentChanges": [
            {"text": "A😀B"}, {"range": {"start": {"line": 8, "character": 0}, "end": {"line": 8, "character": 0}}, "text": "x"}]})
    assert doc.text == old and doc.version == 2
    with pytest.raises(ProtocolError):
        Document.offset("A😀B", {"line": 0, "character": 2})
    assert Document.offset("A😀B", {"line": 0, "character": 3}) == 2


def test_document_limit_accepts_exact_bytes_and_never_truncates_or_commits_oversize():
    peer = ready_policy()
    text = "x" * MAX_DOCUMENT_BYTES
    open_document(peer, text)
    assert peer.document.text == text
    with pytest.raises(ProtocolError):
        change(peer, text + "x")
    assert peer.document.version == 1 and peer.document.text == text
    with pytest.raises(ProtocolError):
        change(peer, "bad", 1)


def test_initialize_discards_untrusted_paths_commands_environment_and_capabilities():
    peer = PeerPolicy(REGISTRY["cpp23"], SID)
    forwarded, _ = peer.from_client({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
        "processId": 1, "rootUri": "file:///etc", "workspaceFolders": [{"uri": "file:///secrets"}],
        "initializationOptions": {"command": "sh", "env": {"KEY": "stolen"}},
        "capabilities": {"workspace": {"applyEdit": True}},
    }})
    assert forwarded["params"]["rootUri"] == "file:///workspace/" + SID
    assert forwarded["params"]["processId"] is None
    assert forwarded["params"]["capabilities"]["workspace"]["applyEdit"] is False
    assert "stolen" not in json.dumps(forwarded)
    assert "file:///etc" not in json.dumps(forwarded)


def test_foreign_uri_stale_versions_and_reopen_version_reuse_are_rejected():
    peer = ready_policy()
    open_document(peer)
    with pytest.raises(ProtocolError):
        peer.from_client({"jsonrpc": "2.0", "id": 2, "method": "textDocument/hover", "params": {
            "textDocument": {"uri": "file:///workspace/other/Main.cc"}, "position": {"line": 0, "character": 0}}})
    peer.from_client({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": peer.document.uri}}})
    with pytest.raises(ProtocolError):
        open_document(peer, "changed", 1)
    open_document(peer, "changed", 2)


def test_stale_responses_and_unversioned_diagnostics_are_not_relabelled():
    peer = ready_policy()
    open_document(peer)
    sent = request(peer)
    change(peer, "int changed;", 2)
    reply, _ = peer.from_server({"jsonrpc": "2.0", "id": sent["id"], "result": {"contents": "old"}})
    assert reply["id"] == 7 and reply["error"]["code"] == -32801
    for version in (None, 1, True):
        params = {"uri": peer.document.uri, "diagnostics": []}
        if version is not None:
            params["version"] = version
        assert peer.from_server({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": params}) == (None, None)
    params = {"uri": peer.document.uri, "version": 2, "diagnostics": []}
    assert peer.from_server({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": params})[0]["params"] == params


def test_cancellation_remaps_ids_and_late_response_cannot_hit_reused_client_id():
    peer = ready_policy()
    open_document(peer)
    old = request(peer, request_id=9)
    cancelled, reply = peer.from_client({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": 9}})
    assert cancelled["params"]["id"] == old["id"]
    assert reply["id"] == 9 and reply["error"]["code"] == -32800
    replies, _ = peer.expire(float("inf"))
    assert replies == []
    new = request(peer, request_id=9)
    assert old["id"] != new["id"]
    assert peer.from_server({"jsonrpc": "2.0", "id": old["id"], "result": {"contents": "old"}}) == (None, None)
    assert peer.from_server({"jsonrpc": "2.0", "id": new["id"], "result": {"contents": "new"}})[0]["result"]["contents"] == "new"


def test_cancelled_cold_server_requests_do_not_exhaust_pending_capacity():
    peer = ready_policy()
    open_document(peer)
    server_ids = []
    for request_id in range(100):
        server_ids.append(request(peer, request_id=request_id)["id"])
        peer.from_client({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": request_id}})
    assert not peer.pending and not peer.client_ids
    fresh = request(peer, request_id=1)
    for old in server_ids:
        assert peer.from_server({"jsonrpc": "2.0", "id": old, "result": {"contents": "stale"}}) == (None, None)
    assert peer.from_server({"jsonrpc": "2.0", "id": fresh["id"], "result": {"contents": "current"}})[0]["result"]["contents"] == "current"


def test_commands_edits_and_server_configuration_cannot_cross_the_boundary():
    peer = ready_policy("python311")
    open_document(peer, "import math")
    sent, reply = peer.from_client({"jsonrpc": "2.0", "id": 9, "method": "workspace/executeCommand", "params": {"command": "sh"}})
    assert sent is None and reply["error"]["code"] == -32601
    browser, reply = peer.from_server({"jsonrpc": "2.0", "id": "server1", "method": "workspace/applyEdit", "params": {"edit": {}}})
    assert browser is None and reply["error"]["code"] == -32601
    browser, reply = peer.from_server({"jsonrpc": "2.0", "id": "server2", "method": "workspace/configuration", "params": {
        "items": [{"section": "python"}, {"section": "python.analysis"}, {"section": "unknown"}]}})
    assert browser is None and reply["result"][0]["pythonPath"].endswith("python3.11")
    assert reply["result"][1]["autoSearchPaths"] is False and reply["result"][2] == {}


def test_completion_resolve_only_accepts_current_server_items_and_strips_commands():
    peer = ready_policy()
    open_document(peer)
    sent = request(peer, method="textDocument/completion")
    item = {"label": "coordinate", "data": {"id": 7}, "command": {"command": "unsafe"}}
    browser, _ = peer.from_server({"jsonrpc": "2.0", "id": sent["id"], "result": {"items": [item], "isIncomplete": False}})
    clean = browser["result"]["items"][0]
    assert "command" not in clean
    resolved, _ = peer.from_client({"jsonrpc": "2.0", "id": 2, "method": "completionItem/resolve", "params": clean})
    assert resolved["params"] == clean
    with pytest.raises(ProtocolError):
        peer.from_client({"jsonrpc": "2.0", "id": 3, "method": "completionItem/resolve", "params": {**clean, "data": {"id": 8}}})
    change(peer, "int changed;", 2)
    with pytest.raises(ProtocolError):
        peer.from_client({"jsonrpc": "2.0", "id": 4, "method": "completionItem/resolve", "params": clean})


def test_definition_locations_outside_the_owned_document_are_not_forwarded():
    peer = ready_policy()
    open_document(peer)
    sent = request(peer, method="textDocument/definition")
    browser, _ = peer.from_server({"jsonrpc": "2.0", "id": sent["id"], "result": [
        {"uri": "file:///workspace/another/Main.cc", "range": {}}, {"uri": "file:///etc/passwd", "range": {}},
        {"uri": peer.document.uri, "range": {}},
    ]})
    assert browser["result"] == [{"uri": peer.document.uri, "range": {}}]


def test_full_sync_language_servers_receive_reconstructed_current_text():
    peer = PeerPolicy(REGISTRY["cpp17"], SID)
    sent, _ = peer.from_client({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    peer.from_server({"jsonrpc": "2.0", "id": sent["id"], "result": {"capabilities": {"textDocumentSync": 1}}})
    open_document(peer, "abc")
    forwarded, _ = peer.from_client({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {
        "textDocument": {"uri": peer.document.uri, "version": 2}, "contentChanges": [
            {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "text": "HELLO"}]}})
    assert forwarded["params"]["contentChanges"] == [{"text": "aHELLOc"}]


def test_diagnostic_pull_stays_bound_to_document_version():
    policy = PeerPolicy(REGISTRY['java21'], 'a' * 32)
    policy.initialized = True
    uri = policy.document.uri
    policy.from_client({'jsonrpc': '2.0', 'method': 'textDocument/didOpen', 'params': {
        'textDocument': {'uri': uri, 'languageId': 'java', 'version': 1, 'text': 'class Main {}'}}})
    request, _ = policy.from_client({'jsonrpc': '2.0', 'id': 3, 'method': 'textDocument/diagnostic', 'params': {'textDocument': {'uri': uri}}})
    policy.from_client({'jsonrpc': '2.0', 'method': 'textDocument/didChange', 'params': {
        'textDocument': {'uri': uri, 'version': 2}, 'contentChanges': [{'text': 'class Main { int x; }'}]}})
    result, _ = policy.from_server({'jsonrpc': '2.0', 'id': request['id'], 'result': {'kind': 'full', 'items': []}})
    assert result['error']['code'] == -32801


def test_prepared_analyzer_uses_ticket_uri_and_rejects_stale_diagnostics():
    from zoj_lsp.profiles import REGISTRY
    from zoj_lsp.protocol import PeerPolicy, ProtocolError
    peer = PeerPolicy(REGISTRY['cpp17'], '1' * 32)
    private = peer.document.uri
    peer.initialized = True
    peer.document.version = 0
    peer.bind_prepared('2' * 32, {"capabilities": {}})
    with pytest.raises(ProtocolError):
        peer.bind_prepared('3' * 32, {})
    public = peer.document.uri
    def send(method, params, **fields):
        return peer.from_client(dict(jsonrpc="2.0", method=method, params=params, **fields))
    send("initialize", {}, id=6)
    with pytest.raises(ProtocolError):
        send("initialize", {}, id=7)
    send("textDocument/didOpen", {"textDocument": dict(uri=public, version=0, languageId="cpp", text="int i;")})
    def diagnostics(uri, version):
        return peer.from_server(dict(jsonrpc="2.0", method="textDocument/publishDiagnostics",
                                     params=dict(uri=uri, version=version, diagnostics=[])))[0]
    assert diagnostics(private, 0) is None
    assert diagnostics(public, 1) is None
    assert diagnostics(private, 1)["params"]["uri"] == public
    req, _ = send("textDocument/definition", dict(textDocument=dict(uri=public), position=dict(line=0, character=0)), id=9)
    assert req["params"]["textDocument"]["uri"] == private
    result, _ = peer.from_server(dict(jsonrpc="2.0", id=req["id"], result=[dict(uri=private), dict(uri="file:///other")]))
    assert result["result"] == [dict(uri=public)]
    with pytest.raises(ProtocolError):
        send("textDocument/didClose", dict(textDocument=dict(uri=private)))

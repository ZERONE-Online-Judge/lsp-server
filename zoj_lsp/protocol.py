"""Bounded single-document LSP policy and UTF-16 incremental synchronization."""
from copy import deepcopy
from dataclasses import dataclass
import json
import re
import time

from .profiles import REGISTRY, server_settings, initialization_options
from .server_entrypoint import workspace_ids

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
FEATURES = {
    "textDocument/completion", "completionItem/resolve", "textDocument/hover",
    "textDocument/signatureHelp", "textDocument/definition", "textDocument/references",
    "textDocument/documentSymbol", "textDocument/diagnostic",
}
POSITION_METHODS = FEATURES - {"completionItem/resolve", "textDocument/documentSymbol", "textDocument/diagnostic"}


class ProtocolError(ValueError):
    pass


def require(value, message="Invalid language protocol message"):
    if not value:
        raise ProtocolError(message)


def integer(value):
    return type(value) is int and -(2**53) < value < 2**53


def valid_id(value):
    return integer(value) or (isinstance(value, str) and 0 < len(value) <= 100)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def parse_message(text):
    require(isinstance(text, str), "Only text WebSocket messages are supported")
    try:
        require(len(text.encode("utf-8")) <= MAX_MESSAGE_BYTES, "Language message is too large")
        data = json.loads(text, object_pairs_hook=_object_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ProtocolError("Non-finite JSON")))
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("Invalid language protocol JSON") from error
    require(isinstance(data, dict), "JSON-RPC batches are not supported")
    stack, nodes = [(data, 0)], 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        require(depth <= 32 and nodes <= 20000, "Language message nesting limit exceeded")
        if isinstance(value, dict):
            stack.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
    return data


def serialize(message):
    try:
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        require(len(text.encode("utf-8")) <= MAX_MESSAGE_BYTES, "Language response is too large")
        return text
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("Invalid language response") from error


def error_reply(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class Document:
    def __init__(self, uri, language):
        self.uri, self.language = uri, language
        self.text, self.version, self.opened = "", -1, False

    @staticmethod
    def source(value):
        require(isinstance(value, str), "Document text must be a string")
        try:
            require(len(value.encode("utf-8")) <= MAX_DOCUMENT_BYTES, "Document exceeds the analysis limit")
        except UnicodeError as error:
            raise ProtocolError("Invalid document Unicode") from error
        return value

    @staticmethod
    def offset(text, position):
        require(isinstance(position, dict) and set(position) == {"line", "character"}, "Invalid UTF-16 position")
        line, character = position["line"], position["character"]
        require(integer(line) and integer(character) and line >= 0 and character >= 0, "Invalid UTF-16 position")
        start, current = 0, 0
        for match in re.finditer(r"\r\n|\r|\n", text):
            if current == line:
                end = match.start()
                break
            start, current = match.end(), current + 1
        else:
            require(current == line, "Position is outside the document")
            end = len(text)
        encoded = text[start:end].encode("utf-16-le")
        require(character * 2 <= len(encoded), "Position is outside the document")
        try:
            return start + len(encoded[:character * 2].decode("utf-16-le"))
        except UnicodeError as error:
            raise ProtocolError("Position splits a UTF-16 surrogate pair") from error

    def open(self, params):
        require(not self.opened and isinstance(params, dict))
        item = params.get("textDocument")
        require(isinstance(item, dict) and item.get("uri") == self.uri and item.get("languageId") == self.language)
        version = item.get("version")
        require(integer(version) and version > self.version, "Document versions must increase")
        text = self.source(item.get("text"))
        self.text, self.version, self.opened = text, version, True
        return {"textDocument": {"uri": self.uri, "languageId": self.language, "version": version, "text": text}}

    def change(self, params):
        require(self.opened and isinstance(params, dict))
        item, changes = params.get("textDocument"), params.get("contentChanges")
        require(isinstance(item, dict) and item.get("uri") == self.uri)
        version = item.get("version")
        require(integer(version) and version > self.version, "Document versions must increase")
        require(isinstance(changes, list) and 1 <= len(changes) <= 32, "Too many document changes")
        text, accepted = self.text, []
        for change in changes:
            require(isinstance(change, dict) and not set(change) - {"range", "rangeLength", "text"})
            replacement = self.source(change.get("text"))
            if "range" not in change:
                require(len(changes) == 1 and "rangeLength" not in change, "Invalid full document update")
                text = replacement
                accepted.append({"text": replacement})
            else:
                area = change["range"]
                require(isinstance(area, dict) and set(area) == {"start", "end"}, "Invalid edit range")
                start, end = self.offset(text, area["start"]), self.offset(text, area["end"])
                require(start <= end, "Reversed edit range")
                if "rangeLength" in change:
                    require(integer(change["rangeLength"]) and change["rangeLength"] ==
                            len(text[start:end].encode("utf-16-le")) // 2, "Invalid UTF-16 range length")
                text = self.source(text[:start] + replacement + text[end:])
                accepted.append({"range": deepcopy(area), "text": replacement})
        self.text, self.version = text, version
        return {"textDocument": {"uri": self.uri, "version": version}, "contentChanges": accepted}


@dataclass
class Pending:
    client_id: object
    method: str
    version: int | None
    deadline: float


class PeerPolicy:
    """All browser input and all language-server output cross this policy."""
    def __init__(self, profile, session_id, *, max_pending=16, request_timeout=15, peers=()):
        self.profile = profile
        self.document = Document(profile.uri(session_id), profile.language_id)
        self.server_uri = self.document.uri
        self.prepared_result = None
        self.root_uri = self.document.uri.rsplit("/", 1)[0]
        self.workspaces = workspace_ids(profile.id, session_id, peers)
        self.folders = [{"uri": REGISTRY[key].uri(sid).rsplit("/", 1)[0],
                         "name": key if peers else "submission"} for key, sid in self.workspaces.items()]
        self.max_pending, self.request_timeout = max_pending, request_timeout
        self.pending, self.client_ids, self.completions = {}, {}, {}
        self.sequence, self.initializing, self.initialized, self.sync_kind = 0, False, False, 2

    def bind_prepared(self, session_id, result, profile_id=None):
        """Hand off a pristine engine once. Keep its workspace and request IDs private."""
        require(self.prepared_result is None and self.initialized and not self.pending
                and not self.document.opened and self.document.version == 0)
        target = profile_id or self.profile.id
        require(target in self.workspaces)
        self.profile = REGISTRY[target]
        self.server_uri = self.profile.uri(self.workspaces[target])
        self.root_uri = self.server_uri.rsplit("/", 1)[0]
        self.document = Document(self.profile.uri(session_id), self.profile.language_id)
        self.completions.clear()
        self.initializing = self.initialized = False
        self.prepared_result = result

    @staticmethod
    def key(value):
        return type(value).__name__, value

    def _request(self, item, method, params, now):
        request_id = item.get("id")
        require(valid_id(request_id), "Invalid request identity")
        key = self.key(request_id)
        require(key not in self.client_ids, "Duplicate in-flight request identity")
        require(len(self.pending) < self.max_pending, "Too many in-flight analysis requests")
        self.sequence += 1
        server_id = f"zoj-{self.sequence}"
        self.pending[server_id] = Pending(request_id, method,
            self.document.version if method in FEATURES else None, now + (60 if method == "initialize" else 25 if method == "textDocument/diagnostic" else self.request_timeout))
        self.client_ids[key] = server_id
        return {"jsonrpc": "2.0", "id": server_id, "method": method, "params": params}

    def from_client(self, item, now=None):
        """Returns (server message, immediate browser reply), either can be None."""
        now = time.monotonic() if now is None else now
        require(item.get("jsonrpc") == "2.0" and isinstance(item.get("method"), str))
        require(not set(item) - {"jsonrpc", "id", "method", "params"})
        method, params = item["method"], item.get("params", {})
        if method == "initialize":
            require(not self.initializing and not self.initialized)
            require(isinstance(params, dict))
            self.initializing = True
            if self.prepared_result is not None:
                require(valid_id(item.get("id")))
                self.initialized = True
                return None, {"jsonrpc": "2.0", "id": item["id"], "result": self.prepared_result}
            # No caller-controlled initialization options, files, projects, paths,
            # environment, commands or dynamic registration reach the server.
            trusted = {"processId": None, "rootUri": self.root_uri,
                       "workspaceFolders": self.folders,
                       "capabilities": {
                           "general": {"positionEncodings": ["utf-16"]}, "offsetEncoding": ["utf-16"],
                           "workspace": {"configuration": True, "workspaceFolders": True, "applyEdit": False},
                           "textDocument": {"publishDiagnostics": {"versionSupport": True},
                               "diagnostic": {"dynamicRegistration": False, "relatedDocumentSupport": False},
                               "completion": {"completionItem": {"snippetSupport": False,
                                   "documentationFormat": ["markdown", "plaintext"],
                                   "resolveSupport": {"properties": ["documentation", "detail", "additionalTextEdits", "textEdit", "insertText"]}}}},
                       }, "initializationOptions": initialization_options(self.profile.id)}
            return self._request(item, method, trusted, now), None
        if method == "$/cancelRequest":
            require("id" not in item and isinstance(params, dict) and valid_id(params.get("id")))
            server_id = self.client_ids.get(self.key(params["id"]))
            if server_id:
                pending = self.pending.pop(server_id)
                self.client_ids.pop(self.key(pending.client_id), None)
                # A cold server may not answer cancellation promptly. Release
                # admission now; internal monotonically unique IDs ensure its
                # eventual response cannot attach to a newer browser request.
                return ({"jsonrpc": "2.0", "method": method, "params": {"id": server_id}},
                        error_reply(pending.client_id, -32800, "Analysis request cancelled"))
            return None, None
        require(self.initialized, "Initialize the language connection first")
        if method == "initialized":
            require("id" not in item)
            if self.prepared_result is not None:
                return None, None
            return {"jsonrpc": "2.0", "method": method, "params": {}}, None
        if method == "shutdown":
            return self._request(item, method, None, now), None
        if method == "exit":
            require("id" not in item)
            return {"jsonrpc": "2.0", "method": method}, None
        if method in {"textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"}:
            require("id" not in item)
            if method.endswith("didOpen"):
                forwarded = self.document.open(params)
            elif method.endswith("didChange"):
                forwarded = self.document.change(params)
                if self.sync_kind == 1:
                    forwarded["contentChanges"] = [{"text": self.document.text}]
                self.completions.clear()
            else:
                require(self.document.opened and isinstance(params, dict)
                        and isinstance(params.get("textDocument"), dict)
                        and params["textDocument"].get("uri") == self.document.uri)
                self.document.opened = False
                self.completions.clear()
                forwarded = {"textDocument": {"uri": self.document.uri}}
            doc = forwarded["textDocument"]
            doc["uri"] = self.server_uri
            if self.prepared_result is not None and "version" in doc:
                # The private bootstrap document used version zero.
                doc["version"] += 1
                require(integer(doc["version"]))
            return {"jsonrpc": "2.0", "method": method, "params": forwarded}, None
        if method not in FEATURES:
            if "id" in item and valid_id(item["id"]):
                return None, error_reply(item["id"], -32601, "This language operation is unavailable")
            raise ProtocolError("Unsupported language operation")
        require(self.document.opened and isinstance(params, dict), "Open a document first")
        if method == "completionItem/resolve":
            digest = serialize(params)
            require(digest in self.completions, "Unknown or stale completion item")
            forwarded = deepcopy(self.completions[digest])
        else:
            require(isinstance(params.get("textDocument"), dict)
                    and params["textDocument"].get("uri") == self.document.uri, "Document identity mismatch")
            forwarded = {"textDocument": {"uri": self.server_uri}}
            if method in POSITION_METHODS:
                self.document.offset(self.document.text, params.get("position"))
                forwarded["position"] = deepcopy(params["position"])
            if method == "textDocument/references":
                context = params.get("context", {})
                require(isinstance(context, dict) and type(context.get("includeDeclaration", False)) is bool)
                forwarded["context"] = {"includeDeclaration": context.get("includeDeclaration", False)}
            elif method == "textDocument/completion" and "context" in params:
                context = params["context"]
                require(isinstance(context, dict) and context.get("triggerKind") in {1, 2, 3})
                forwarded["context"] = {"triggerKind": context["triggerKind"]}
                if context.get("triggerKind") == 2:
                    char = context.get("triggerCharacter")
                    require(isinstance(char, str) and len(char) == 1)
                    forwarded["context"]["triggerCharacter"] = char
        return self._request(item, method, forwarded, now), None

    def _sanitize(self, value, depth=0):
        require(depth <= 32, "Language response nesting limit exceeded")
        if isinstance(value, list):
            require(len(value) <= 5000, "Too many language results")
            return [clean for child in value if (clean := self._sanitize(child, depth + 1)) is not None]
        if isinstance(value, dict):
            for key in ("uri", "targetUri"):
                if key in value and value[key] != self.server_uri:
                    return None
            return {key: self.document.uri if key in {"uri", "targetUri"} else self._sanitize(child, depth + 1)
                    for key, child in value.items()
                    if key not in {"command", "codeDescription"}}
        return value

    def from_server(self, item):
        """Returns (browser message, trusted server reply), either can be None."""
        require(isinstance(item, dict) and item.get("jsonrpc") == "2.0")
        method, params = item.get("method"), item.get("params", {})
        if method is not None:
            require(isinstance(method, str))
            if "id" in item:
                require(valid_id(item["id"]))
                if method == "workspace/configuration":
                    require(isinstance(params, dict) and isinstance(params.get("items"), list) and len(params["items"]) <= 32)
                    def section(name, scope):
                        key = self.profile.id
                        if isinstance(scope, str):
                            for folder, candidate in zip(self.folders, self.workspaces):
                                if scope == folder["uri"] or scope.startswith(folder["uri"] + "/"):
                                    key = candidate
                                    break
                        settings = server_settings(key)
                        if name in settings:
                            return settings[name]
                        result = settings
                        for key in name.split("."):
                            result = result.get(key, {}) if isinstance(result, dict) else {}
                        return result
                    result = [section(i.get("section", ""), i.get("scopeUri"))
                              if isinstance(i, dict) and isinstance(i.get("section", ""), str) else {}
                              for i in params["items"]]
                elif method == "workspace/workspaceFolders":
                    result = self.folders
                elif method == "workspace/diagnostic/refresh":
                    return {"jsonrpc": "2.0", "method": "zoj/diagnosticsRefresh", "params": {}}, {"jsonrpc": "2.0", "id": item["id"], "result": None}
                elif method == "window/workDoneProgress/create":
                    result = None
                else:
                    return None, error_reply(item["id"], -32601, "Client operations are disabled")
                return None, {"jsonrpc": "2.0", "id": item["id"], "result": result}
            if method == "textDocument/publishDiagnostics":
                if (not self.document.opened or not isinstance(params, dict)
                        or params.get("uri") != self.server_uri
                        or not integer(params.get("version"))
                        or params["version"] != self.document.version + int(self.prepared_result is not None)):
                    return None, None
                require(isinstance(params.get("diagnostics"), list) and len(params["diagnostics"]) <= 500)
                return {"jsonrpc": "2.0", "method": method, "params": self._sanitize(
                    dict(params, version=self.document.version))}, None
            # No unsolicited server operations, filesystem reads, task commands,
            # source-containing logs, progress floods or edits reach the browser.
            return None, None
        server_id = item.get("id")
        require(valid_id(server_id))
        pending = self.pending.pop(server_id, None)
        if pending is None:
            return None, None
        self.client_ids.pop(self.key(pending.client_id), None)
        if pending.version is not None and (not self.document.opened or pending.version != self.document.version):
            return error_reply(pending.client_id, -32801, "Document changed during analysis"), None
        if "error" in item:
            # Do not reflect stderr, absolute paths or arbitrary exception text.
            return error_reply(pending.client_id, -32603, "Language analysis could not complete"), None
        require("result" in item)
        result = item["result"]
        if pending.method == "initialize":
            require(isinstance(result, dict) and isinstance(result.get("capabilities"), dict))
            caps = result["capabilities"]
            require(caps.get("positionEncoding", "utf-16") == "utf-16")
            require(result.get("offsetEncoding", "utf-16") in ("utf-16", ["utf-16"]))
            sync = caps.get("textDocumentSync", 2)
            self.sync_kind = sync.get("change", 2) if isinstance(sync, dict) else sync
            require(self.sync_kind in (1, 2), "Language server cannot synchronize documents")
            allowed = {"completionProvider", "hoverProvider", "signatureHelpProvider", "definitionProvider",
                       "referencesProvider", "documentSymbolProvider", "diagnosticProvider"}
            caps = {key: self._sanitize(value) for key, value in caps.items() if key in allowed}
            caps.update(positionEncoding="utf-16", textDocumentSync={"openClose": True, "change": 2})
            result = {"capabilities": caps}
            self.initialized = True
        else:
            result = self._sanitize(result)
            if pending.method == "textDocument/diagnostic":
                require(isinstance(result, dict) and result.get("kind") == "full"
                        and isinstance(result.get("items"), list) and len(result["items"]) <= 500)
                result = {"kind": "full", "items": result["items"]}
            if pending.method == "textDocument/completion":
                values = result.get("items", []) if isinstance(result, dict) else result if isinstance(result, list) else []
                require(len(values) <= 1000, "Too many completion results")
                self.completions = {serialize(value): deepcopy(value) for value in values if isinstance(value, dict)}
        return {"jsonrpc": "2.0", "id": pending.client_id, "result": result}, None

    def expire(self, now=None):
        now = time.monotonic() if now is None else now
        browser, server = [], []
        for server_id, pending in list(self.pending.items()):
            if pending.deadline <= now:
                self.pending.pop(server_id)
                self.client_ids.pop(self.key(pending.client_id), None)
                browser.append(error_reply(pending.client_id, -32800, "Analysis request timed out"))
                server.append({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": server_id}})
        return browser, server


async def read_frame(reader):
    """LSP framing is bytes, never a newline-delimited JSON approximation."""
    headers, size = {}, 0
    while True:
        try:
            line = await reader.readline()
        except (ValueError, RuntimeError) as error:
            raise ProtocolError("Language frame header is too large") from error
        require(line and line.endswith(b"\r\n"), "Malformed language frame header")
        size += len(line)
        require(size <= 8192, "Language frame header is too large")
        if line == b"\r\n":
            break
        try:
            key, value = line[:-2].decode("ascii").split(":", 1)
        except (UnicodeError, ValueError) as error:
            raise ProtocolError("Malformed language frame header") from error
        key = key.strip().lower()
        require(key not in headers and key in {"content-length", "content-type"})
        headers[key] = value.strip()
    value = headers.get("content-length", "")
    require(re.fullmatch(r"[0-9]{1,8}", value) is not None, "Missing language frame length")
    length = int(value)
    require(0 < length <= MAX_MESSAGE_BYTES, "Language frame is too large")
    try:
        raw = await reader.readexactly(length)
        return parse_message(raw.decode("utf-8"))
    except (UnicodeError, EOFError) as error:
        raise ProtocolError("Incomplete language frame") from error


def encode_frame(message):
    body = serialize(message).encode("utf-8")
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body

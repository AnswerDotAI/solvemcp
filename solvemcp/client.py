r"""High-level Model Context Protocol (MCP) client over stdio, Streamable HTTP, and legacy HTTP+SSE transports.

Construct a client with `MCPClient.stdio` for local subprocess servers or `MCPClient.http` for remote servers (which auto-detects Streamable HTTP and falls back to legacy HTTP+SSE on 4xx). Use `MCPClient` as a context manager; once initialized, server tools with valid Python identifiers are attached directly as callable attributes alongside `call_tool` and `rpc`.

```python
with MCPClient.stdio(["python", "-m", "my_mcp_server"]) as mcp:
    print(list(mcp.tools))
    res = mcp.call_tool("echo", text="hello")
```

Methods raise `MCPRemoteError` on JSON-RPC errors, `MCPTimeout` when a request exceeds `request_timeout`, `MCPTransportError` on subprocess or HTTP failures, and `MCPError` on protocol negotiation errors.
"""
# - order: 1
# - title: Client

import contextlib, itertools, threading
from typing import Any, Callable, Iterator

import httpx
from concurrent.futures import Future
from fastcore.meta import delegates
from fastcore.utils import *
from fastcore.funccall import mk_tool

from .transports import (LegacySSETransport, MCPError, MCPRemoteError, MCPTimeout, MCPTransport, MCPTransportError,
    StdioTransport, StreamableHTTPTransport, _messages)


def _rpc_msg(method:str, params:dict|None, *, id_:Any=None):
    msg = dict(jsonrpc='2.0', method=method)
    if id_ is not None: msg['id'] = id_
    if params is not None: msg['params'] = params
    return msg


class MCPClient:
    """A pragmatic MCP client with stdio + HTTP transports.

    - `rpc(method, params)` sends a JSON-RPC request and waits for the result.
    - `rpc_stream(...)` yields streamed JSON-RPC messages (Streamable HTTP only).
    - `refresh_tools()` fetches tools and attaches callables as attributes.
    """

    supported_protocol_versions = ('2025-06-18', '2025-03-26', '2024-11-05')

    def __init__(self, transport:MCPTransport, *, client_name:str='solvemcp', client_version:str='0.1.0',
        capabilities:dict|None=None, protocol_version:str|None=None, init_timeout:float=20.0,
        request_timeout:float=30.0, auto_initialize:bool=True, auto_tools:bool=True):
        self.t = transport
        self.client_info = dict(name=client_name, version=client_version)
        self.capabilities = capabilities or {}
        self.request_timeout = request_timeout

        self.protocol_version = protocol_version or self.supported_protocol_versions[0]
        self.server_info = None
        self.server_capabilities = None
        self.instructions = None

        self._ids = itertools.count(1)
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._handlers = {}
        self._server_request_handler = None

        try:
            self.t.start(self._on_message)
            if auto_initialize: self.initialize(timeout=init_timeout)
            if auto_tools: self.refresh_tools()
        except BaseException:
            self.close()
            raise

    # --- constructors

    @classmethod
    @delegates(StdioTransport.__init__)
    def stdio(cls, cmd:list[str], **kwargs):
        "Create an MCP client using stdio (subprocess)."
        opts = {k:kwargs.pop(k) for k in ('cwd', 'env', 'stderr', 'text', 'debug') if k in kwargs}
        return cls(StdioTransport(cmd, **opts), **kwargs)

    @classmethod
    @delegates(StreamableHTTPTransport.__init__)
    def http(cls, url:str, **kwargs):
        "Auto-detect Streamable HTTP vs legacy HTTP+SSE (per 2025-06-18 backwards compat guidance)."
        opts = {k:kwargs.pop(k) for k in ('headers', 'timeout', 'debug') if k in kwargs}
        kwargs.setdefault('init_timeout', None)  # HTTP initialization uses request_timeout by default.
        try: return cls(StreamableHTTPTransport(url, **opts), **kwargs)
        except MCPTransportError as e:
            cause = e.__cause__
            if not isinstance(cause, httpx.HTTPStatusError) or not cause.response.is_client_error: raise
        return cls(LegacySSETransport(url, **opts), **kwargs)

    # --- lifecycle

    def initialize(self, *, timeout:float|None=None, capabilities:dict|None=None, protocol_version:str|None=None):
        "Negotiate protocol version with the server, populate server metadata, and send `notifications/initialized`."
        if protocol_version: self.protocol_version = protocol_version
        init_params = dict(protocolVersion=self.protocol_version, capabilities=capabilities or self.capabilities, clientInfo=self.client_info)

        last_err = None
        versions = (self.protocol_version,) + tuple(v for v in self.supported_protocol_versions if v != self.protocol_version)
        for ver in versions:
            init_params['protocolVersion'] = ver
            try: resp = self.rpc('initialize', init_params, timeout=timeout or self.request_timeout)
            except MCPRemoteError as e:
                last_err = e
                if e.code == -32602 or 'Unsupported protocol version' in e.message: continue
                raise

            pv = resp.get('protocolVersion') or resp.get('protocol_version')
            if pv and pv not in self.supported_protocol_versions: raise MCPError(f'Server negotiated unsupported protocol version: {pv}')
            if pv: self.protocol_version = pv

            # Inform transport (HTTP header)
            if hasattr(self.t, 'protocol_version'):
                with contextlib.suppress(Exception): setattr(self.t, 'protocol_version', self.protocol_version)

            self.server_info = dict2obj(resp.get('serverInfo', {}))
            self.server_capabilities = dict2obj(resp.get('capabilities', {}))
            self.instructions = resp.get('instructions')
            self.notify('notifications/initialized', {})
            return dict2obj(resp)

        if last_err: raise last_err
        raise MCPError('Failed to initialize')

    def close(self):
        "Close the underlying transport and release any subprocess or HTTP resources."
        with contextlib.suppress(Exception): self.t.close()

    def listen(self):
        "Open a background server->client SSE stream (Streamable HTTP only; no-op if unsupported by server)."
        if hasattr(self.t, 'listen'): return self.t.listen()
        raise MCPTransportError('listen() requires Streamable HTTP transport')

    def __enter__(self): return self

    def __exit__(self, exc_type, exc, tb): self.close()

    # --- dispatch

    @contextlib.contextmanager
    def _request(self, method, params, id_, reply=None):
        with self._pending_lock:
            if id_ is None: id_ = next(i for i in self._ids if i not in self._pending)
            elif id_ in self._pending: raise MCPError(f'Request {id_!r} already pending')
            self._pending[id_] = reply
        try: yield _rpc_msg(method, params, id_=id_)
        finally:
            with self._pending_lock: del self._pending[id_]

    def _on_message(self, msg:dict):
        if isinstance(msg, list):
            for m in msg: self._on_message(m)
            return
        if not isinstance(msg, dict): return

        if 'method' not in msg:
            if 'id' not in msg or not ('result' in msg or 'error' in msg): return
            with self._pending_lock:
                pending = self._pending.get(msg['id'])
                if pending is not None and not pending.done(): pending.set_result(msg)
        elif 'id' not in msg: self._emit(msg['method'], dict2obj(msg))
        elif self._server_request_handler is None:
            self._send_resp_error(msg['id'], code=-32601, message='Method not found')
        else:
            try: res = self._server_request_handler(dict2obj(msg))
            except Exception as e: self._send_resp_error(msg['id'], code=-32000, message=str(e))
            else: self._send_resp_ok(msg['id'], res)

    def on(self, method:str, f:Callable[[AttrDict], Any]):
        "Register a handler `f(msg)` for inbound server notifications matching `method`."
        self._handlers.setdefault(method, []).append(f)
        return f

    def on_server_request(self, f:Callable[[AttrDict], Any]):
        "Register a handler `f(msg)` for server-initiated JSON-RPC requests."
        self._server_request_handler = f
        return f

    def _emit(self, method:str, msg:AttrDict):
        for f in self._handlers.get(method, []):
            with contextlib.suppress(Exception): f(msg)

    # --- sending

    def _responses(self, payload:dict|list, *, stream:bool=False):
        try:
            replies = self.t.send(payload, stream=stream)
            if stream and replies is None: raise MCPTransportError('Transport did not return a stream iterator')
            yield from _messages(replies)
        except httpx.HTTPError as e: raise MCPTransportError(str(e)) from e

    def _send(self, payload):
        for msg in self._responses(payload): self._on_message(msg)

    def notify(self, method:str, params:dict|None=None):
        "Send a JSON-RPC notification (no response expected)."
        msg = _rpc_msg(method, params=params)
        self._send(msg)
        return True

    def cancel(self, request_id:Any, *, reason:str|None=None):
        "Send a `notifications/cancelled` message for an in-flight `request_id`."
        params = {'requestId': request_id}
        if reason: params['reason'] = reason
        self.notify('notifications/cancelled', params)

    def _send_resp_ok(self, id_:Any, result:Any): self._send(dict(jsonrpc='2.0', id=id_, result=result))

    def _send_resp_error(self, id_:Any, *, code:int, message:str, data:Any=None):
        err = dict(code=code, message=message)
        if data is not None: err['data'] = data
        self._send(dict(jsonrpc='2.0', id=id_, error=err))

    # --- requests

    def rpc(self, method:str, params:dict|None=None, *, id_:Any=None, timeout:float|None=None, stream:bool=False)->Any:
        "Send a JSON-RPC request and return its result (or stream iterator when `stream=True`)."
        if stream: return self.rpc_stream(method, params=params, id_=id_)

        reply = Future()
        with self._request(method, params, id_, reply) as msg:
            rid = msg['id']
            self._send(msg)
            try: resp = reply.result(timeout or self.request_timeout)
            except TimeoutError:
                if hasattr(self.t, 'check_alive'): self.t.check_alive()
                if method != 'initialize':
                    with contextlib.suppress(Exception): self.cancel(rid, reason='timeout')
                raise MCPTimeout(f'Timeout waiting for response to {method}') from None
        if 'error' in resp:
            err = resp['error']
            raise MCPRemoteError(err.get('code', -32000), err.get('message', 'Error'), err.get('data'), method=method, id=rid)
        return dict2obj(resp['result'])

    def rpc_stream(self, method:str, params:dict|None=None, *, id_:Any=None)->Iterator[AttrDict]:
        "Send a JSON-RPC request and yield streamed SSE messages (Streamable HTTP only)."
        if not isinstance(self.t, StreamableHTTPTransport):
            raise MCPTransportError('rpc_stream is supported only for Streamable HTTP responses (SSE)')

        with self._request(method, params, id_) as msg:
            for raw in self._responses(msg, stream=True):
                self._on_message(raw)
                yield dict2obj(raw)

    # --- tools

    def refresh_tools(self):
        "Fetch `tools/list` and attach valid identifier tool names as callable attributes."
        try: res = self.rpc('tools/list', {})
        except MCPRemoteError:
            self.tools = AttrDict()
            return self.tools

        tools = res.get('tools', [])
        self.tools = AttrDict({t['name']: dict2obj(t) for t in tools})

        for t in self.tools.values():
            name = t.name
            if not name or not name.isidentifier(): continue
            if hasattr(self, name): continue
            setattr(self, name, mk_tool(self.call_tool, t))
        return self.tools

    def call_tool(self, name:str, **kwargs)->AttrDict:
        "Invoke server tool `name` with keyword arguments."
        return self.rpc('tools/call', dict(name=name, arguments=kwargs))

    def call_tool_stream(self, name:str, **kwargs)->Iterator[AttrDict]:
        "Call tool `name` and stream SSE responses (Streamable HTTP only)."
        return self.rpc_stream('tools/call', params=dict(name=name, arguments=kwargs))

    def __dir__(self):
        base = set(super().__dir__())
        tools = set(getattr(self, 'tools', {}).keys())
        return sorted(base | tools)


__all__ = ['MCPClient']

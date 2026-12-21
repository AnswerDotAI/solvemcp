r"""MCP transport implementations (`StdioTransport`, `StreamableHTTPTransport`, `LegacySSETransport`), SSE parsers, and error types.

Most callers construct transports indirectly through `MCPClient.stdio` or `MCPClient.http`. Use `sse_events` and `sse_json_messages` directly to parse Server-Sent Events streams, or subclass `MCPTransport` for custom transports.
"""
# - order: 2
# - title: Transports

import contextlib, json, os, subprocess, threading
from itertools import chain
from typing import Any, Callable, Iterable, Iterator

import httpx


"""## Errors"""

class MCPError(Exception): "Base MCP client error."


class MCPRemoteError(MCPError):
    "JSON-RPC error returned by server."

    def __init__(self, code:int, message:str, data:Any=None, *, method:str|None=None, id:Any=None):
        super().__init__(f"{message} (code={code})")
        self.code, self.message, self.data, self.method, self.id = code, message, data, method, id


class MCPTimeout(MCPError): "Request timed out."


class MCPTransportError(MCPError): "Transport-level error."


def _messages(payload):
    if isinstance(payload, dict): yield payload
    elif isinstance(payload, Iterable): yield from (m for m in payload if isinstance(m, dict))


"""## SSE parsing

Parse Server-Sent Events streams returned by Streamable HTTP and legacy HTTP+SSE MCP servers.
"""

def sse_events(lines:Iterable[str])->Iterator[dict]:
    r"""Parse SSE events from an iterable of decoded lines.

    Yields dicts with keys such as `event`, `data`, `id`, and `retry` when present; consecutive `data:` lines join with `\n`.

    ```{python}
    list(sse_events(['event: message', 'data: {"ok": true}', '']))
    ```
    """
    ev, data = {}, []
    for raw in chain(lines, ('',)):
        if raw is None: continue
        line = raw.rstrip('\r\n')
        if not line:
            if data: ev['data'] = '\n'.join(data)
            if ev: yield ev
            ev, data = {}, []
        elif not line.startswith(':'):
            field, _, value = line.partition(':')
            value = value.removeprefix(' ')
            if field == 'data': data.append(value)
            else: ev[field] = value


def _event_data(ev):
    if 'data' not in ev: return
    if ev.get('event') == 'endpoint': yield ev
    else:
        with contextlib.suppress(json.JSONDecodeError): yield json.loads(ev['data'])


def sse_json_messages(lines:Iterable[str])->Iterator[Any]:
    "Yield parsed JSON payloads from SSE events with a `data` field. Preserves legacy `endpoint` events."
    for ev in sse_events(lines): yield from _event_data(ev)


def _event_messages(ev):
    if ev.get('event') != 'endpoint':
        for data in _event_data(ev): yield from _messages(data)


"""## Transports"""

class MCPTransport:
    """Minimal transport interface.

    - `send(msg)` sends a JSON-RPC message (dict or list).
    - For synchronous-response transports, `send` may return an iterable of inbound messages.
    - For async-inbound transports, inbound messages arrive via `start(on_message)`.
    """

    def start(self, on_message:Callable[[dict], None]): ...

    def send(self, msg:dict|list, *, stream:bool=False): ...

    def close(self): ...


class StdioTransport(MCPTransport):
    "Subprocess stdio transport (newline-delimited JSON)."

    def __init__(self, cmd:list[str], *, cwd:str|None=None, env:dict|None=None, stderr:bool=True, text:bool=True,
        debug:Callable[[str], None]|None=None):
        if env is None: env = {k:v for k,v in os.environ.items() if k != 'PYTHONSAFEPATH'}
        self.cmd, self.cwd, self.env = cmd, cwd, env
        self._debug = debug
        self._proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if stderr else subprocess.DEVNULL, text=text)
        self._stop = threading.Event()
        self._send_lock = threading.Lock()
        self._stderr_lines = []

    @property
    def proc(self): return self._proc

    def _decode_line(self, line): return line if self._proc.text_mode else line.decode(errors='replace')

    def _read_stdout(self, on_message):
        for line in self._proc.stdout:
            if self._stop.is_set(): break
            if not line.strip(): continue
            try: payload = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                if self._debug: self._debug(f'Invalid JSON from stdio server: {e!r} ({self._decode_line(line).rstrip()[:200]!r})')
                continue
            for msg in _messages(payload): on_message(msg)

    def _read_stderr(self):
        for line in self._proc.stderr:
            self._stderr_lines.append(line)
            if self._debug and (msg := self._decode_line(line).rstrip()): self._debug(f'stdio stderr: {msg}')

    def start(self, on_message:Callable[[dict], None]):
        threading.Thread(target=self._read_stdout, args=(on_message,), name='mcp-stdio-stdout', daemon=True).start()
        if self._proc.stderr: threading.Thread(target=self._read_stderr, name='mcp-stdio-stderr', daemon=True).start()

    @property
    def stderr_output(self):
        if self._proc.text_mode: return ''.join(self._stderr_lines)
        return b''.join(self._stderr_lines).decode(errors='replace')

    def check_alive(self):
        "Raise MCPTransportError if subprocess has exited."
        rc = self._proc.poll()
        if rc is None: return
        err = self.stderr_output.strip()
        msg = f'Server process exited with code {rc}'
        if err: msg += f':\n{err}'
        raise MCPTransportError(msg)

    def send(self, msg:dict|list, *, stream:bool=False):
        if stream: raise MCPTransportError('stdio transport does not support per-request HTTP streaming')
        self.check_alive()
        if self._proc.stdin is None: raise MCPTransportError('stdin is closed')
        s = json.dumps(msg, ensure_ascii=False, separators=(',', ':')) + '\n'
        with self._send_lock:
            try:
                self._proc.stdin.write(s if self._proc.text_mode else s.encode())
                self._proc.stdin.flush()
            except BrokenPipeError as e: raise MCPTransportError('Server stdin closed') from e

    def close(self, *, timeout:float=2.0, kill_timeout:float=1.0):
        self._stop.set()
        with contextlib.suppress(Exception):
            if self._proc.stdin: self._proc.stdin.close()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=timeout)
            return
        with contextlib.suppress(Exception):
            self._proc.terminate()
            self._proc.wait(timeout=kill_timeout)
            return
        with contextlib.suppress(Exception): self._proc.kill()


class _HTTPTransport(MCPTransport):
    def __init__(self, headers, timeout, debug):
        self._base_headers = headers or {}
        self._c = httpx.Client(timeout=timeout, headers=headers)
        self._debug = debug
        self._stop = threading.Event()
        self._thread = None

    def _listen(self, url, headers, on_message):
        if self._thread and self._thread.is_alive(): return
        self._stop.clear()
        self._thread = threading.Thread(target=self._read_events, args=(url, headers, on_message), daemon=True)
        self._thread.start()

    def _read_events(self, url, headers, on_message):
        try:
            with self._c.stream('GET', url, headers=headers) as resp:
                if resp.status_code == 405: return
                resp.raise_for_status()
                if not resp.headers.get('content-type', '').startswith('text/event-stream'): return
                for ev in sse_events(resp.iter_lines()):
                    if self._stop.is_set(): return
                    self._event(ev)
                    for msg in _event_messages(ev): on_message(msg)
        except (httpx.HTTPError, MCPTransportError, OSError, RuntimeError, ValueError) as e:
            if self._debug: self._debug(f'SSE listener stopped: {e!r}')

    def close(self):
        self._stop.set()
        with contextlib.suppress(Exception): self._c.close()


class StreamableHTTPTransport(_HTTPTransport):
    """Streamable HTTP transport (protocol >= 2025-03-26).

    One endpoint supports:
    - POST: send a JSON-RPC message. Requests may return JSON or SSE stream.
    - GET: optionally open an SSE stream for server->client notifications/requests.
    """

    def __init__(self, endpoint:str, *, headers:dict|None=None, timeout:float=30.0, debug:Callable[[str], None]|None=None):
        super().__init__({'Accept':'application/json, text/event-stream'} | (headers or {}), timeout, debug)
        self.endpoint = endpoint
        self.session_id = self.protocol_version = self._last_event_id = self._on_message = None

    def _headers(self):
        h = {}
        if self.session_id: h['Mcp-Session-Id'] = self.session_id
        if self.protocol_version: h['MCP-Protocol-Version'] = self.protocol_version
        return h

    def _event(self, ev):
        if 'id' in ev: self._last_event_id = ev['id']

    def start(self, on_message:Callable[[dict], None]): self._on_message = on_message

    def listen(self):
        "Open a background GET SSE stream (if supported)."
        if self._on_message is None: raise MCPTransportError('start(on_message) must be called before listen()')
        headers = self._headers() | {'Accept': 'text/event-stream'}
        if self._last_event_id: headers['Last-Event-ID'] = self._last_event_id
        self._listen(self.endpoint, headers, self._on_message)

    def _post(self, msg):
        headers = {} if isinstance(msg, dict) and msg.get('method') == 'initialize' else self._headers()
        with self._c.stream('POST', self.endpoint, json=msg, headers=headers) as resp:
            if sid := resp.headers.get('Mcp-Session-Id'): self.session_id = sid
            if resp.status_code == 202: return
            resp.raise_for_status()
            ct = resp.headers.get('content-type', '')
            if ct.startswith('application/json'): yield from _messages(json.loads(resp.read()))
            elif ct.startswith('text/event-stream'):
                for ev in sse_events(resp.iter_lines()): yield from _event_messages(ev)
            else: raise MCPTransportError(f'Unknown content-type: {ct}')

    def send(self, msg:dict|list, *, stream:bool=False):
        messages = self._post(msg)
        return messages if stream else list(messages)


class LegacySSETransport(_HTTPTransport):
    """Legacy HTTP+SSE transport (protocol 2024-11-05).

    - GET to server URL opens SSE.
    - First event: `endpoint` with POST URL for client->server messages.
    - Subsequent events contain JSON-RPC messages in data.
    """

    def __init__(self, sse_url:str, *, headers:dict|None=None, timeout:float=30.0, debug:Callable[[str], None]|None=None):
        super().__init__(headers, timeout, debug)
        self.sse_url = sse_url
        self._ready = threading.Event()
        self._send_lock = threading.Lock()

    def _event(self, ev):
        if ev.get('event') == 'endpoint' and 'data' in ev:
            self._post_url = httpx.URL(self.sse_url).join(ev['data'].strip())
            self._ready.set()

    def start(self, on_message:Callable[[dict], None]):
        self._listen(self.sse_url, {'Accept': 'text/event-stream'} | self._base_headers, on_message)

    def send(self, msg:dict|list, *, stream:bool=False):
        if stream: raise MCPTransportError('Legacy SSE does not support per-request HTTP streaming')
        if self._thread is None: raise MCPTransportError("Call start() before sending to the legacy server")
        if not self._ready.wait(5): raise MCPTransportError('Legacy SSE server did not send an endpoint event')
        with self._send_lock: r = self._c.post(self._post_url, json=msg)
        if r.status_code >= 400: raise MCPTransportError(f'HTTP {r.status_code}: {r.text[:200]}')


__all__ = ['MCPError', 'MCPRemoteError', 'MCPTimeout', 'MCPTransportError', 'sse_events', 'sse_json_messages', 'MCPTransport', 'StdioTransport', 'StreamableHTTPTransport', 'LegacySSETransport']

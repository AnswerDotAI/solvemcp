#!/usr/bin/env python
from fastcore.test import expect_fail, test_eq

import http.server, json, sys, threading
from contextlib import closing, contextmanager
from queue import Queue
from pathlib import Path

from fake_payloads import TOOLS, initialize_result, listing_notification, rpc_error, rpc_result, tools_list_result, tool_call_result
from solvemcp import *


@contextmanager
def _http_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'FakeMCP/0'
        protocol_version = 'HTTP/1.1'

        def _send(self, body=b'', ctype='application/json', status=200, **headers):
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            for k,v in headers.items(): self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _events(self, *messages, prefix=''):
            text = prefix + ''.join(f'data: {json.dumps(m)}\n\n' for m in messages)
            self._send(text.encode(), 'Text/Event-Stream; charset=utf-8')

        def do_GET(self):
            self._events(listing_notification(), prefix='event: endpoint\ndata: /mcp\n\n')

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            method, rid = msg['method'], msg.get('id')
            if method == 'notifications/initialized': return self._send(status=202)
            if method == 'unavailable': return self._send(status=503)
            if method == 'tools/list': return self._events(listing_notification(), tools_list_result(rid))
            headers = {}
            if method == 'initialize':
                headers['Mcp-Session-Id'] = 'sess-1'
                reply = rpc_result(rid, initialize_result(msg['params']['protocolVersion'], server_name='fake-http'))
            elif method == 'tools/call':
                reply = tool_call_result(rid, msg['params']['arguments']['text'])
            else: reply = rpc_error(rid)
            self._send(json.dumps(reply).encode(), **headers)

        def log_message(self, format, *args): return

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try: yield f'http://127.0.0.1:{srv.server_port}/mcp'
        finally: srv.shutdown()


if __name__ == '__main__':
    sample = 'data: {"a":1}\n\ndata: {"b":2}\n\n'
    test_eq(list(sse_json_messages(sample.splitlines())), [{'a':1}, {'b':2}])
    test_eq(list(sse_events(['data: one\r\n', 'data: two\r\n', '\r\n', 'data: end'])), [{'data':'one\ntwo'}, {'data':'end'}])
    cmd = [sys.executable, '-u', str(Path(__file__).with_name('echoserver.py'))]
    for text in (True, False):
        dbg = Queue()
        with MCPClient.stdio(cmd, text=text, debug=dbg.put) as c:
            test_eq(c.echo(text='hi').content[0].text, 'hi')
            test_eq(c.echo(text='noisy').content[0].text, 'noisy')
            msgs = [dbg.get(timeout=2) for _ in range(2)]
            assert any('Invalid JSON' in m and 'not json' in m for m in msgs), msgs
            assert any('stdio stderr: server warning' in m for m in msgs), msgs

    with _http_server() as url:
        with MCPClient.http(url, client_name='t', client_version='0') as c:
            test_eq(c.echo(text='yo').content[0].text, 'yo')
            with closing(c.rpc_stream('tools/list', id_=0)) as stream:
                test_eq(next(stream).method, 'notifications/message')
                with expect_fail(MCPError, contains='already pending'): c.rpc('tools/list', id_=0)
            test_eq(c.rpc('tools/list', id_=0).tools[0].name, 'echo')
            reply, = c.call_tool_stream('echo', text='streamed JSON')
            test_eq(reply.result.content[0].text, 'streamed JSON')
            with expect_fail(MCPTransportError): list(c.rpc_stream('unavailable'))
            seen = Queue()
            c.on('notifications/message', seen.put)
            c.listen()
            test_eq(seen.get(timeout=2).params.data, 'listing')
            TOOLS.clear()
            c.refresh_tools()
            assert not hasattr(c, 'echo') and 'echo' not in dir(c)

        with closing(LegacySSETransport(url)) as t:
            t.start(seen.put)
            t.send(dict(method='notifications/initialized'))
            test_eq(seen.get(timeout=2), listing_notification())
    print('ok')

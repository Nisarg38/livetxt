"""CPython transport. Included only in the generated Python deployment."""

import asyncio
import base64
import os
import sys
import json
from types import SimpleNamespace as NS
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Response:
    def __init__(self, body, status=200, content_type="text/plain"):
        self.body, self.status, self.content_type = body, status, content_type
        self.ok = 200 <= status < 300

    @classmethod
    def json(cls, value, status=200):
        return cls(json.dumps(value), status, "application/json")

    async def text(self):
        return self.body


async def fetch(url, method, headers, body, timeout=30, redirect="follow"):
    def perform():
        req = Request(
            url,
            data=body.encode() if body is not None else None,
            headers=headers,
            method=method,
        )
        try:
            from urllib.request import build_opener, HTTPRedirectHandler

            class NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, *args):
                    return None

            opener = (
                build_opener(NoRedirect()) if redirect == "manual" else build_opener()
            )
            try:
                upstream = opener.open(req, timeout=timeout)
            except HTTPError as exc:
                upstream = exc
            with upstream:
                raw = upstream.read(100001)
                if len(raw) > 100000:
                    raise Failure("HTTP response too large", 413)
                charset = upstream.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(charset, errors="replace")
                except LookupError:
                    text = raw.decode(errors="replace")
                result = Response(text, upstream.status)
                result.content, result.headers = raw, dict(upstream.headers)
                return result
        except TimeoutError:
            raise Failure("Upstream request timed out", 504) from None
        except OSError:
            raise Failure("Upstream connection failed", 502) from None

    return await asyncio.to_thread(perform)


class WorkerEntrypoint:
    def __init__(self, env):
        self.env = env


def dispatch(path, method, headers, body):
    if path.split("?")[0] == "/v1/stream":
        return Response("Streaming unavailable on this transport", 501)

    async def text():
        return body

    req = NS(
        url=path,
        method=method,
        headers={k.title(): v for k, v in headers.items()},
        text=text,
    )
    env = NS(
        **{
            k: v
            for k, v in os.environ.items()
            if k.startswith("LIVETXT_") or k == "OPENAI_API_KEY"
        }
    )
    if DEV:
        env.LIVETXT_KEY = LOCAL_KEY
        if SIMULATION:
            env.SIMULATE = "1"
    return asyncio.run(Default(env).fetch(req))


def handler(event, context):
    """Lambda Function URL / API Gateway HTTP API payload v2."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode()
        except (TypeError, ValueError):
            return dict(
                statusCode=400,
                headers={"content-type": "application/json"},
                body=json.dumps({"error": "Invalid request body"}),
            )
    response = dispatch(
        event["rawPath"],
        event["requestContext"]["http"]["method"],
        event.get("headers") or {},
        body,
    )
    return dict(
        statusCode=response.status,
        headers={"content-type": response.content_type},
        body=response.body,
    )


class LocalHandler(BaseHTTPRequestHandler):
    def read_body(self):
        lengths = self.headers.get_all("Content-Length", [])
        encodings = self.headers.get_all("Transfer-Encoding", [])
        if len(lengths) > 1 or len(encodings) > 1 or (lengths and encodings):
            raise ValueError()
        if not encodings:
            size = lengths[0] if lengths else "0"
            if not size.isdecimal():
                raise ValueError()
            n = int(size)
            if n > REQUEST_LIMIT:
                raise OverflowError()
            data = self.rfile.read(n)
            if len(data) != n:
                raise ValueError()
            return data
        if encodings[0].lower() != "chunked":
            raise ValueError()
        data = bytearray()
        while True:
            line = self.rfile.readline(1024)
            if not line.endswith(b"\r\n"):
                raise ValueError()
            size = line[:-2].split(b";", 1)[0]
            if not size or any(c not in b"0123456789abcdefABCDEF" for c in size):
                raise ValueError()
            n = int(size, 16)
            if n + len(data) > REQUEST_LIMIT:
                raise OverflowError()
            if not n:
                # Discard bounded optional trailers, never treat them as headers.
                for _ in range(64):
                    trailer = self.rfile.readline(1024)
                    if trailer == b"\r\n":
                        return data
                    if not trailer.endswith(b"\r\n") or b":" not in trailer:
                        raise ValueError()
                raise ValueError()
            chunk = self.rfile.read(n)
            if len(chunk) != n or self.rfile.read(2) != b"\r\n":
                raise ValueError()
            data.extend(chunk)

    def do_POST(self):
        try:
            raw = self.read_body().decode()
        except OverflowError:
            response = Response.json({"error": "Body too large"}, status=413)
        except ValueError:
            response = Response.json({"error": "Malformed request body"}, status=400)
        else:
            response = dispatch(self.path, self.command, self.headers, raw)
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.end_headers()
        self.wfile.write(response.body.encode())

    do_GET = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST


def serve():
    import secrets

    global LOCAL_KEY
    LOCAL_KEY = os.environ.get("LIVETXT_DEV_KEY") or secrets.token_hex(32)
    with ThreadingHTTPServer(
        (
            "0.0.0.0" if TARGET in ("docker", "cloudflare") else "127.0.0.1",
            int(sys.argv[1]),
        ),
        LocalHandler,
    ) as server:
        print("Ready on", server.server_address, flush=True)
        server.serve_forever()

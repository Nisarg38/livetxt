"""Buffered, journaled client subset for SDK applications importing aiohttp."""

from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import Failure  # noqa: TC004


def install_aiohttp(turn):
    import asyncio
    import json
    import threading
    from http import HTTPStatus

    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL

    http = turn.modules["httpx"]
    if not hasattr(turn, "http_slot"):
        turn.http_slot = threading.Lock()

    def refuse(*args, **kw):
        turn.reject(Failure("Unsupported aiohttp operation in SDK replay", 409))

    class Buffered:
        def __init__(self, reply, method, url, headers):
            self.status = reply.status_code
            self.headers = CIMultiDictProxy(CIMultiDict(reply.headers))
            self.url = URL(url)
            self.method = method
            self.request_info = aiohttp.RequestInfo(
                self.url, method, CIMultiDictProxy(CIMultiDict(headers)), self.url
            )
            self.reply = reply
            self.ok = self.status < 400
            try:
                self.reason = HTTPStatus(self.status).phrase
            except ValueError:
                self.reason = ""

        def raise_for_status(self):
            if not self.ok:
                raise aiohttp.ClientResponseError(
                    self.request_info,
                    (),
                    status=self.status,
                    message=self.reason,
                    headers=self.headers,
                )

        async def text(self, encoding=None, errors="strict"):
            return self.reply.content.decode(encoding or "utf-8", errors)

        async def read(self):
            return self.reply.content

        async def json(
            self, *, encoding=None, loads=json.loads, content_type="application/json"
        ):
            mime = self.headers.get("content-type", "").split(";")[0].lower().strip()
            if (
                content_type
                and mime != content_type
                and not (content_type == "application/json" and mime.endswith("+json"))
            ):
                raise aiohttp.ContentTypeError(
                    self.request_info,
                    (),
                    status=self.status,
                    message="Unexpected content type",
                    headers=self.headers,
                )
            return loads(await self.text(encoding))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Request:
        def __init__(self, send):
            self.send = send

        def __await__(self):
            if self.send is None:
                raise RuntimeError("Cannot reuse an awaited request")
            send, self.send = self.send, None
            return send().__await__()

        async def __aenter__(self):
            return await self

        async def __aexit__(self, *args):
            pass

    def unsupported(name):
        if name.startswith("__"):
            raise AttributeError(name)
        refuse()

    class Session:
        def __init__(
            self, *, headers=None, timeout=None, raise_for_status=False, **extra
        ):
            if extra or not isinstance(raise_for_status, bool):
                refuse()
            self.closed = False
            self.headers = CIMultiDict(headers or {})
            self.timeout = timeout
            self.raise_errors = raise_for_status

        async def __aenter__(self):
            return self

        async def close(self):
            self.closed = True

        async def __aexit__(self, *args):
            await self.close()

        def request(
            self,
            method,
            url,
            *,
            params=None,
            headers=None,
            json=None,
            timeout=None,
            allow_redirects=True,
            **extra,
        ):
            method = method.upper()
            if (
                extra
                or method not in ("GET", "POST")
                or (method == "GET" and json is not None)
            ):
                refuse()
            target = URL(url)
            if params:
                target = target.extend_query(params)
            if method == "POST" and (
                not isinstance(json, dict)
                or str(target)
                not in (
                    turn.env.LIVETXT_ACTION_URL,
                    getattr(turn.env, "LIVETXT_SETUP_URL", None),
                )
            ):
                turn.reject(
                    Failure(
                        "aiohttp POST needs a JSON object and the configured action URL",
                        409,
                    )
                )
            combined = self.headers.copy()
            combined.update(headers or {})
            limit = timeout if timeout is not None else self.timeout
            if isinstance(limit, aiohttp.ClientTimeout):
                if any((limit.connect, limit.sock_connect, limit.sock_read)):
                    refuse()
                limit = limit.total

            async def send():
                if self.closed:
                    raise RuntimeError("Session is closed")
                try:
                    reply = await http.AsyncClient().request(
                        method,
                        str(target),
                        headers=dict(combined),
                        json=json,
                        timeout=limit if limit is not None else 30,
                        follow_redirects=False,
                    )
                except http.TimeoutException as exc:
                    raise TimeoutError(str(exc)) from exc
                except http.ConnectError as exc:
                    raise aiohttp.ClientConnectionError(str(exc)) from exc
                except asyncio.CancelledError:
                    turn.reject(
                        Failure("aiohttp interrupted. Retry the same input ID.", 503)
                    )
                if allow_redirects and 300 <= reply.status_code < 400:
                    turn.reject(
                        Failure("aiohttp redirects unavailable in SDK replay", 409)
                    )
                result = Buffered(reply, method, target, combined)
                if self.raise_errors:
                    result.raise_for_status()
                return result

            return Request(send)

        def get(self, url, **kw):
            return self.request("GET", url, **kw)

        def post(self, url, **kw):
            return self.request("POST", url, **kw)

        __getattr__ = staticmethod(unsupported)

    api = ModuleType("aiohttp")
    api.ClientSession = Session
    api.ClientTimeout = aiohttp.ClientTimeout
    for name, cls in vars(aiohttp).items():
        if isinstance(cls, type) and issubclass(cls, aiohttp.ClientError):
            setattr(api, name, cls)
    api.__getattr__ = unsupported
    turn.modules["aiohttp"] = api

"""Turn-local Requests API for the SDK bundle. No process-global patches."""

import asyncio
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import Failure, encode  # noqa: TC004


def install_requests(turn):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from http import HTTPStatus

    import requests

    http = turn.modules["httpx"]
    owner = asyncio.get_running_loop()
    owner_thread = threading.get_ident()
    turn.http_slot = threading.Lock()
    api = ModuleType("requests")
    api.exceptions = requests.exceptions
    api.Response = requests.Response
    for name, cls in vars(requests.exceptions).items():
        if isinstance(cls, type) and issubclass(cls, requests.RequestException):
            setattr(api, name, cls)

    def refuse(*args, **kwargs):
        turn.reject(Failure("Unsupported Requests operation in SDK replay", 409))

    async def exchange(
        method,
        url,
        *,
        params=None,
        headers=None,
        timeout=30,
        json=None,
        allow_redirects=None,
        **extra,
    ):
        if extra or allow_redirects or method not in ("GET", "POST"):
            refuse()
        if method == "GET" and json is not None:
            refuse()
        try:
            prepared = requests.Request(
                method, url, params=params, headers=headers
            ).prepare()
            if method == "POST" and (
                not isinstance(json, dict)
                or prepared.url
                not in (
                    *turn.action_routes,
                    turn.env.LIVETXT_ACTION_URL,
                    getattr(turn.env, "LIVETXT_SETUP_URL", None),
                )
            ):
                turn.reject(
                    Failure(
                        "Requests POST needs a JSON object and the configured action URL",
                        409,
                    )
                )
            if method == "POST":
                prepared.body = encode(json).encode()
                prepared.prepare_content_length(prepared.body)
                prepared.headers.setdefault("Content-Type", "application/json")
            try:
                result = await http.AsyncClient().request(
                    method,
                    prepared.url,
                    headers=dict(prepared.headers),
                    json=json,
                    follow_redirects=False,
                    timeout=timeout,
                )
            except http.TimeoutException as exc:
                raise requests.Timeout(str(exc), request=prepared) from exc
            except http.ConnectError as exc:
                raise requests.ConnectionError(str(exc), request=prepared) from exc
            if 300 <= result.status_code < 400 and allow_redirects is not False:
                turn.reject(
                    Failure("Requests redirects unavailable in SDK replay", 409)
                )
            response = requests.Response()
            response.request = prepared
            response.url = prepared.url
            response.status_code = result.status_code
            try:
                response.reason = HTTPStatus(response.status_code).phrase
            except ValueError:
                response.reason = ""
            response.headers = requests.structures.CaseInsensitiveDict(result.headers)
            response.encoding = requests.utils.get_encoding_from_headers(
                response.headers
            )
            response._content = result.content
            response._content_consumed = True
            return response
        except asyncio.CancelledError:
            turn.reject(
                Failure("Requests exchange interrupted. Retry the same input ID.", 503)
            )

    def sync(method, url, **kwargs):
        if threading.get_ident() != owner_thread:
            # asyncio.to_thread, or a synchronous SDK tool. The owner loop
            # must perform all journal operations while it is running.
            return asyncio.run_coroutine_threadsafe(
                exchange(method, url, **kwargs), owner
            ).result()
        # The synchronous API blocks its caller. Use an isolated event loop
        # for the shared journal adapter when invoked from a coroutine.
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, exchange(method, url, **kwargs)).result()

    def get(url, params=None, **kwargs):
        return sync("GET", url, params=params, **kwargs)

    def post(url, data=None, json=None, **kwargs):
        if data is not None:
            refuse()
        return sync("POST", url, json=json, **kwargs)

    api.get, api.post = get, post

    def unknown(name):
        if name.startswith("__"):
            raise AttributeError(name)
        refuse()

    api.__getattr__ = unknown
    turn.modules["requests"] = api

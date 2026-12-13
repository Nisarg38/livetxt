"""Buffered, journaled client subset for SDK applications importing aiohttp."""

from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .action_protocol import event_headers  # noqa: TC004
    from .runtime import Failure, digest, encode, fetch  # noqa: TC004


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

    template = turn.env.LIVETXT_EVENT_URL
    event_url = None
    if template:
        from urllib.parse import urlsplit

        participant = "txtp_" + digest([turn.identity, "participant"])[:24]
        event_url = template.replace("{participant}", participant)
        try:
            parsed = urlsplit(event_url)
            canonical = str(URL(event_url))
        except ValueError:
            turn.reject(Failure("Invalid LIVETXT_EVENT_URL", 503))
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.scheme not in ("http", "https")
            or (parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "::1"))
            or (
                "{participant}" in template
                and "{participant}" not in urlsplit(template).path.split("/")
            )
            or template.count("{participant}") > 1
            or "{" in event_url
            or "}" in event_url
            or canonical != event_url
            or event_url in turn.action_routes
            or event_url
            in (
                turn.env.LIVETXT_ACTION_URL,
                turn.env.LIVETXT_SETUP_URL,
                turn.env.LIVETXT_MCP_RECEIPT_URL,
            )
        ):
            turn.reject(Failure("Invalid or overlapping LIVETXT_EVENT_URL", 503))

        # Callback writes can race model generation. Keep their ordering within
        # the input, independent of the timing of model and tool completions.
        delivery_lock = asyncio.Lock()
        counts = {}
        turn.event_clock = {}

        def check_clock(task):
            samples, cursor = turn.event_clock.pop(task)
            if len(samples) != cursor:
                turn.reject(Failure("Incomplete event clock replay", 409))

        def sample_event_clock(task, kind, args, generate):
            samples, cursor = turn.event_clock[task]
            marker = digest([kind, args])
            if turn.journal.replaying:
                if cursor >= len(samples) or samples[cursor][0] != marker:
                    turn.reject(Failure("Event clock replay diverged", 409))
            else:
                samples.append([marker, generate()])
            turn.event_clock[task][1] += 1
            return samples[cursor][1]

        turn.sample_event_clock = sample_event_clock

        async def finish_events():
            async with delivery_lock:
                if turn.fault:
                    raise turn.fault
                for task in list(turn.event_clock):
                    check_clock(task)
                tape = turn.journal
                if counts.get(tape.index, 0) != len(
                    tape.steps[tape.index].get("deliveries", ())
                ):
                    turn.reject(Failure("Event history incomplete", 409))

        turn.finish_events = finish_events

        async def deliver(payload, headers, timeout):
            tape = turn.journal
            index = tape.index
            if not tape.request.get("_text_session"):
                turn.reject(Failure("Events require a signed text session", 403))
            if turn.in_setup() or turn.suspended:
                turn.reject(Failure("Events require an active text turn", 409))
            if headers:
                turn.reject(
                    Failure("Event delivery does not forward custom headers", 409)
                )
            if not isinstance(timeout, (float, int)) or not 0 < timeout <= 300:
                turn.reject(Failure("Invalid event timeout", 409))
            body = encode(payload)
            if len(body.encode()) > 100000:
                turn.reject(Failure("Event exceeds delivery limit", 413))
            async with delivery_lock:
                if turn.fault:
                    raise turn.fault
                if index != tape.index:
                    turn.reject(Failure("Event crossed a turn boundary", 409))
                ordinal = counts.get(index, 0)
                if ordinal >= 128:
                    turn.reject(Failure("Too many events in one turn", 413))
                counts[index] = ordinal + 1
                key = digest([event_url, body])
                entries = tape.steps[index].setdefault("deliveries", [])
                if tape.replaying:
                    if ordinal >= len(entries) or entries[ordinal][0] != key:
                        turn.reject(Failure("Event replay diverged", 409))
                    text = entries[ordinal][1]
                else:
                    try:
                        signed = event_headers(
                            turn.env.LIVETXT_ACTION_KEY,
                            tape.request,
                            body.encode(),
                            endpoint=event_url,
                            ordinal=ordinal,
                        )
                    except ValueError:
                        turn.reject(
                            Failure("Configure a dedicated action signing key", 503)
                        )
                    try:
                        response = await fetch(
                            event_url,
                            method="POST",
                            body=body,
                            headers={"content-type": "application/json", **signed},
                            timeout=timeout,
                            redirect="manual",
                        )
                    except Exception:  # noqa: BLE001 - bind transport failures even if the app catches them
                        turn.reject(
                            Failure(
                                "Event outcome unknown. Retry the same input ID.", 503
                            )
                        )
                    if response.status in (401, 403):
                        turn.reject(Failure("Event authorization denied", 403))
                    if response.status == 409:
                        turn.reject(
                            Failure("Event conflicts with a committed operation", 409)
                        )
                    receipt = {k.lower(): v for k, v in response.headers.items()}
                    if (
                        response.status != 200
                        or receipt.get("idempotency-key") != signed["idempotency-key"]
                    ):
                        turn.reject(
                            Failure(
                                "Missing event receipt. Retry the same input ID.", 503
                            )
                        )
                    try:
                        text = response.content.decode("utf-8")
                        value = json.loads(text)
                        if not isinstance(value, dict):
                            raise TypeError()
                        encode(value)
                    except (ValueError, TypeError):
                        turn.reject(
                            Failure(
                                "Invalid event receipt. Retry the same input ID.", 503
                            )
                        )
                    entries.append([key, text, []])
                # Callback timing after an acknowledgement must not depend on
                # how fast the service replied relative to unrelated tasks.
                task = asyncio.current_task()
                if task in turn.background_tasks:
                    if task in turn.event_clock:
                        check_clock(task)
                    turn.event_clock[task] = [entries[ordinal][2], 0]
                return http.Response(
                    200, text, {"content-type": "application/json"}, None
                )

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
                    event_url,
                    *turn.action_routes,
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
                    if method == "POST" and str(target) == event_url:
                        try:
                            reply = await deliver(
                                json, combined, limit if limit is not None else 30
                            )
                        except asyncio.CancelledError:
                            turn.reject(
                                Failure("Event cancelled with unknown outcome", 503)
                            )
                        except Failure as exc:
                            turn.reject(exc)
                        except Exception:  # noqa: BLE001 - bind transport failures even if the app catches them
                            turn.reject(Failure("Event delivery failed", 503))
                        return Buffered(reply, method, target, combined)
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

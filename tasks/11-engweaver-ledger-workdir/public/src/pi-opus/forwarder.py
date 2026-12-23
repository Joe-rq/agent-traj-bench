# Copyright 2026 The EngWeaver Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Local forwarder between Pi and an OpenAI-compatible model endpoint.

Pi is pointed at this forwarder instead of `MODEL_BASE_URL`. For a streaming
request that carries tools, the forwarder asks the endpoint for `logprobs`,
reads the whole answer, and lets `repair` rebuild a tool call the endpoint
dropped. Every other answer, and every answer `repair` passes, reaches Pi byte
for byte.

Pi never loses a request to this layer. The two fields are written into Pi's
own request, which is sent as it is whenever they cannot be. An endpoint that
answers 400 or 422 to the request with them gets Pi's own request again; once
the endpoint takes that, `logprobs` is not asked for again in this task. An
endpoint that cannot be reached, or that stops before the end of its answer,
gives Pi a 502, which Pi retries as it would any failure of the endpoint. If
`repair` itself fails, the answer goes on untouched. The whole answer is read
before anything reaches Pi, so Pi never sees half of one, and every failure
below happens before Pi has received a byte.

A streamed answer ends at `data: [DONE]`, so an endpoint that keeps its
connection open after that holds nobody up. A redirect within the endpoint is
followed here. Closing the forwarder ends every answer that is still being
read and sends nothing more to the endpoint, with one exception: a request
that was being sent at that very moment goes on being sent, and its answer is
dropped unread. It waits a moment for each handler to return. A request still
waiting for its status line cannot be cut, as only the call that waits holds
its socket.

The endpoint is reached through the proxy environment variables and nothing
else. `TASK_REPAIR=0` leaves the forwarder off and Pi connected directly.
Logs hold metadata only: never a request, an answer, a URL or a key.
"""

from __future__ import annotations

import asyncio
import collections
import http.server
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

import repair

# Statuses that may mean the endpoint refused the logprobs parameters
REJECTED = (400, 422)
# Statuses that send the client to another URL (RFC 9110 15.4), and those of
# them after which it sends a GET without a body
REDIRECTED = (301, 302, 303, 307, 308)
RESTARTED = (301, 302, 303)
# The port each scheme has when none is written out
PORTS = {"https": 443, "http": 80}
# How many requests to the endpoint one of Pi's may cost, redirects included
MAX_REDIRECTS = 10
# The line that ends a streamed answer, as the endpoints write it: on a line
# of its own, ended by a line break or so far only by blank space
DONE_LINE = re.compile(
    rb"(?:\A|(?<=\n))data: ?\[DONE\](?:[ \t\r]*\n|[ \t\r]*\r|[ \t\r]+\Z)"
)
# The fields asked for, as they are written into Pi's own request
ASKING = b'"logprobs":true,"top_logprobs":' + str(repair.TOP_LOGPROBS).encode()
# Headers that belong to one connection and are never passed on (RFC 9110 7.6.1)
HOP_BY_HOP = frozenset(
    "connection keep-alive proxy-authenticate proxy-authorization te trailer"
    " transfer-encoding upgrade".split()
)
# Headers that describe the body of a request: when a redirect turns it into
# a GET, the body is not sent again and neither are they
BODY = frozenset(
    "content-encoding content-language content-location content-type".split()
)
# What Pi is told when the endpoint's answer could not be got
LOST = {
    "unreachable": "the model endpoint could not be reached",
    "cut": "the model endpoint stopped before the end of its answer",
}
MAX_LINES = 1000
# How long closing the forwarder waits at most for the handlers to return
WAIT_SEC = 1.0


def enabled() -> bool:
  """Returns whether `TASK_REPAIR` leaves the forwarder on (the default)."""
  value = os.environ.get("TASK_REPAIR", "1").strip().lower()
  return value not in ("0", "off", "false", "no")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
  """Leaves a redirect to another origin to Pi, which follows it as without
  this layer."""

  def redirect_request(self, *unused):
    return None


def build_opener() -> urllib.request.OpenerDirector:
  """Returns an opener that reaches the endpoint through the proxy environment.

  Only `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` are read; system
  proxy settings are not. Without the variables every request is direct.
  """
  proxies = urllib.request.getproxies_environment()
  proxies = {
      scheme: url for scheme, url in proxies.items() if url and scheme != "no"
  }
  # urllib has no use for ALL_PROXY on its own
  for scheme in ("http", "https"):
    proxies.setdefault(scheme, proxies.get("all"))
  proxies = {scheme: url for scheme, url in proxies.items() if url}
  return urllib.request.build_opener(
      _NoRedirect, urllib.request.ProxyHandler(proxies)
  )


def ask(original: bytes) -> bytes | None:
  """Returns Pi's request with the logprobs fields written in at the top.

  Pi's own bytes are kept: nothing in them is read out and written again.

  Args:
    original: The request body as Pi sent it, known to be a JSON object that
      has neither field.

  Returns:
    The request with the two fields before its closing brace, or None when
    they cannot be written in: the request is in another encoding of JSON,
    or does not end with the brace that closes it.
  """
  if original.startswith((b"\x00", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
    return None
  head = original.rstrip(b" \t\r\n")
  if not head.endswith(b"}"):
    return None
  at = len(head) - 1  # the brace that closes the top-level object
  empty = original[:at].rstrip(b" \t\r\n").endswith(b"{")
  return original[:at] + (ASKING if empty else b"," + ASKING) + original[at:]


def ended(tail: bytes, before: bool) -> bool:
  """Returns whether `tail`, the end of an answer as last read, holds a whole
  `DONE` line.

  Args:
    tail: The end of the answer: what the last read brought, behind it the
      end of what had come before it.
    before: More came before `tail`, so that its first byte is in the middle
      of something, wherever a read happened to cut it. It is no line's first
      byte then, unless a line break is there to say so.

  Returns:
    True when a line that is nothing but `data: [DONE]` has ended, whatever
    came after it in the same read.
  """
  return DONE_LINE.search(tail, 1 if before else 0) is not None


def same_origin(url: str, target: str) -> bool:
  """Returns whether `target` is on the origin of `url`. The port that is the
  scheme's own may be written out or left out."""

  def origin(where):
    parts = urllib.parse.urlsplit(where)
    try:
      port = parts.port
    except ValueError:  # not a number: nothing is left to compare but the text
      return parts.scheme.lower(), parts.netloc.lower()
    scheme = parts.scheme.lower()
    return scheme, parts.hostname, port or PORTS.get(scheme)

  return origin(url) == origin(target)


def _descriptor(response) -> int | None:
  """Returns the descriptor of the socket an answer is being read from, or
  None when there is none to get."""
  stream = getattr(response, "fp", None)  # an HTTPError's is the response
  stream = getattr(stream, "fp", None) or stream
  try:
    fd = getattr(stream, "raw", None).fileno()
  except (AttributeError, OSError, ValueError):
    return None
  return fd if isinstance(fd, int) and fd >= 0 else None


def _held(response) -> int | None:
  """Returns a descriptor of its own for the socket an answer is being read
  from, for the caller to close, or None when there is none to get.

  The read itself closes the socket when it has the whole answer, and the
  number is free for the next connection at once. One held here is not, until
  the caller lets it go.
  """
  fd = _descriptor(response)
  if fd is None:
    return None
  try:
    return os.dup(fd)
  except OSError:
    return None


def _cut(fd: int) -> None:
  """Shuts the socket of descriptor `fd` down both ways. The descriptor stays
  open for the one reading from it to close.

  Raises:
    OSError: The socket cannot be shut down.
  """
  sock = socket.socket(fileno=fd)
  try:
    sock.shutdown(socket.SHUT_RDWR)
  finally:
    sock.detach()


def hop_by_hop(headers) -> set[str]:
  """Returns the header names that belong to one connection only."""
  names = set(HOP_BY_HOP)
  for name, value in headers.items():
    if name.lower() == "connection":
      names.update(part.strip().lower() for part in value.split(","))
  return names


class _Failed(Exception):
  """The whole answer could not be got; `kind` and `error` say how, and
  `status` is the one the endpoint had given already, if it gave one."""

  def __init__(self, kind: str, error: str, status: int | None = None):
    super().__init__(kind, error)
    self.kind, self.error, self.status = kind, error, status


def _class(error: BaseException) -> str:
  """Returns an exception's class name: its reason's, for a `URLError`."""
  reason = getattr(error, "reason", None)
  return type(reason or error).__name__


class _Server(http.server.ThreadingHTTPServer):
  """Holds what the request handlers of one task share."""

  daemon_threads = True

  def __init__(
      self,
      upstream: str,
      prefix: str,
      opener: urllib.request.OpenerDirector,
      timeout: float,
  ):
    self.upstream, self.prefix = upstream, prefix
    self.opener, self.timeout = opener, timeout
    self.logprobs = True  # False once the endpoint has refused them
    self.log: Callable[[str], None] | None = None
    self.lines: collections.deque[str] = collections.deque(maxlen=MAX_LINES)
    self.tally: collections.Counter[str] = collections.Counter()
    self.count = 0
    self.lock = threading.Lock()
    self.reading: dict[int, int] = {}  # answers being read: id, socket
    self.stopped: set[int] = set()  # among them, those `finish` has ended
    self.closed = False  # once `finish` has run: nothing is read or sent
    self.serving: set[threading.Thread] = set()  # the handlers at work
    super().__init__(("127.0.0.1", 0), _Handler)

  def process_request(self, request, client_address) -> None:
    """Serves `request` in a daemon thread, which `serving` keeps track of."""
    thread = threading.Thread(
        target=self._serve,
        args=(request, client_address),
        daemon=self.daemon_threads,
    )
    with self.lock:
      self.serving.add(thread)
    try:
      thread.start()
    except BaseException:  # nothing will ever serve it
      with self.lock:
        self.serving.discard(thread)
      raise

  def _serve(self, request, client_address) -> None:
    """Serves one request, then leaves `serving`."""
    try:
      self.process_request_thread(request, client_address)
    finally:
      with self.lock:
        self.serving.discard(threading.current_thread())

  def take(self) -> int:
    """Returns the next request's number."""
    with self.lock:
      self.count += 1
      return self.count

  def note(self, number: int, text: str, kind: str | None = None) -> None:
    """Keeps one metadata line for an event.

    Args:
      number: The request's number, from `take`.
      text: What happened. Never a request, an answer, a URL or a key.
      kind: The word that counts this event in the summary line, if any.
    """
    self.remember(f"forward: #{number} {text}")
    if kind:
      with self.lock:
        self.tally[kind] += 1

  def remember(self, line: str) -> None:
    """Keeps a line in memory, writes it to stderr and passes it to `log`."""
    self.lines.append(line)
    try:
      print(line, file=sys.stderr, flush=True)
    except (OSError, ValueError):  # stderr is gone during shutdown
      pass
    if self.log:
      try:
        self.log(line)
      except Exception:  # noqa: BLE001 - logging must not fail a request
        pass

  def finish(self) -> None:
    """Stops listening, ends every answer that is still being read, then waits
    up to `WAIT_SEC` in all for the handlers to return."""
    self.shutdown()
    self.server_close()
    with self.lock:
      self.closed = True
      sockets = list(self.reading.values())
      self.stopped.update(self.reading)
      # Under the lock: a socket that left `reading` has had its descriptor
      # let go, and its number may belong to another connection by then
      for fd in sockets:
        try:
          _cut(fd)
        except OSError:
          pass
      serving = list(self.serving)
    # A handler whose answer was cut notes how the answer ended and returns
    # at once, so that its line comes before the summary and is counted in it.
    # Any other is left to end on its own
    deadline = time.monotonic() + WAIT_SEC
    for thread in serving:
      thread.join(max(0.0, deadline - time.monotonic()))

  def summary(self) -> None:
    """Writes one line with how many requests had which outcome."""
    if not self.count:
      return self.remember("forward: no request went through")
    counted = ", ".join(f"{kind} {n}" for kind, n in self.tally.most_common())
    self.remember(f"forward: {self.count} request(s): {counted}")


class _Handler(http.server.BaseHTTPRequestHandler):
  """Forwards one request to the endpoint and answers with what came back."""

  protocol_version = "HTTP/1.1"
  server: _Server

  def log_message(self, *unused) -> None:
    pass

  def do_GET(self) -> None:
    self.forward()

  def do_POST(self) -> None:
    self.forward()

  def read_body(self) -> bytes:
    """Returns Pi's request body, de-chunked when it arrived in chunks.

    Raises:
      OSError: The body could not be read.
      ValueError: A chunked body is malformed.
    """
    if (self.headers.get("Transfer-Encoding") or "").lower() != "chunked":
      return self.rfile.read(int(self.headers.get("Content-Length") or 0))
    chunks = []
    while True:
      line = self.rfile.readline(1024)
      size = int(line.split(b";", 1)[0].strip() or b"0", 16)
      if not size:
        while self.rfile.readline(1024).strip():  # a blank line ends them
          pass
        return b"".join(chunks)
      chunks.append(self.rfile.read(size))
      self.rfile.readline(1024)  # the chunk's closing CRLF

  def open(self, request):
    """Returns the endpoint's answer to `request`, whatever its status.

    Raises:
      _Failed: The endpoint could not be reached (`unreachable`).
    """
    try:
      return self.server.opener.open(request, timeout=self.server.timeout)
    except urllib.error.HTTPError as error:  # error statuses are answers too
      return error
    except Exception as error:  # noqa: BLE001 - only the class name is kept
      raise _Failed("unreachable", _class(error)) from error

  def fetch(self, raw: bytes, stream: bool = False):
    """Returns the endpoint's complete answer as `(status, headers, body)`.

    A redirect within the endpoint's own origin is followed here, the way a
    client follows one: with the method and body that the status keeps. How
    many were followed is left in `followed`; the last of `MAX_REDIRECTS`
    requests is not, and its answer is Pi's.

    Args:
      raw: The request body to send on.
      stream: The request asks for a stream. Its answer is whole at
        `data: [DONE]`, whether or not the endpoint ends it there.

    Raises:
      _Failed: The endpoint could not be reached (`unreachable`), stopped
        before the end of its answer (`cut`), or the forwarder was closed
        (`cut`): before the request was sent, before a hop of it, while its
        answer was being read, or while the status line was being waited for.
        Only the exception's class name is kept, never its message. The
        status the endpoint had given is kept too, when it gave one.
    """
    skip = hop_by_hop(self.headers) | {"host", "content-length"}
    headers = {}
    for name, value in self.headers.items():
      if name.lower() not in skip:
        if name in headers:  # one header sent twice is joined with a comma
          headers[name] += f", {value}"
        else:
          headers[name] = value
    headers.update({"Accept-Encoding": "identity", "Connection": "close"})
    # Pi asks below the base path; the endpoint is asked the same below its own
    path = self.path
    base = self.server.prefix
    if base and path.startswith(base):
      path = path[len(base) :]
    url = self.server.upstream + path
    method, data = self.command, raw if self.command == "POST" else None
    self.followed = 0
    while True:
      # The task is over: nothing more goes to the endpoint, not a hop either
      if self.server.closed:
        raise _Failed("cut", "stopped")
      sent = dict(headers)
      if data is not None:
        sent["Content-Length"] = str(len(data))
      request = urllib.request.Request(
          url, data=data, method=method, headers=sent
      )
      response = self.open(request)
      location = (
          response.headers.get("Location")
          if response.status in REDIRECTED
          else None
      )
      target = urllib.parse.urljoin(url, location) if location else url
      # A redirect to anywhere else is an answer like any other: Pi follows it
      if not location or not same_origin(url, target):
        break
      if self.followed == MAX_REDIRECTS - 1:
        break
      try:
        response.close()
      except Exception:  # noqa: BLE001 - that hop's answer, which is done with
        pass
      url = target
      if response.status in RESTARTED:
        # The body is not sent again, and neither is what described it
        for name in [name for name in headers if name.lower() in BODY]:
          del headers[name]
        method, data = "GET", None
      self.followed += 1
    headers = response.headers
    chunked = "chunked" in (headers.get("Transfer-Encoding") or "").lower()
    length = None if chunked else headers.get("Content-Length")
    key, held = id(response), _held(response)
    with self.server.lock:
      stopped = self.server.closed
      if held is not None:
        self.server.reading[key] = held
    failed = None
    try:
      chunks, tail, whole, before = [], b"", False, False
      while not stopped:  # an answer that comes after the close is not read
        piece = response.read1(65536)
        if not piece:
          break
        chunks.append(piece)
        if stream:
          # Seen as the last read left it, with the end of what came before:
          # a line the read cut in two is whole in it, wherever that was
          tail += piece
          if ended(tail, before):
            whole = True
            break
          before, tail = before or len(tail) > 64, tail[-64:]
      body = b"".join(chunks)
    except Exception as error:  # noqa: BLE001 - the body is incomplete
      failed = _Failed("cut", _class(error), response.status)
    finally:
      with self.server.lock:
        stopped = stopped or key in self.server.stopped
        self.server.reading.pop(key, None)
        self.server.stopped.discard(key)
      if held is not None:
        # Only now may its number be another connection's
        try:
          os.close(held)
        except OSError:
          pass
      try:
        response.close()
      except Exception:  # noqa: BLE001 - the answer has been read
        pass
    if stopped:
      raise _Failed("cut", "stopped")
    if failed:
      raise failed
    if length is not None and not whole and str(len(body)) != length.strip():
      # read1 reports a body cut short before its Content-Length as ended
      raise _Failed("cut", "short body", response.status)
    return response.status, headers, body

  def rebuild(self, body: bytes, headers, tools) -> tuple[bytes, str, str]:
    """Returns the body to send Pi, a line and a kind saying what was done.

    Args:
      body: The endpoint's complete answer.
      headers: The endpoint's response headers.
      tools: The request's tool list.

    Returns:
      A tuple of `(body, result, kind)`. The line starts with `repaired`, `pass`
      or `error`; the kind is `repaired`, `error` or `pass-` plus the reason.
    """
    encoding = (headers.get("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("", "identity"):
      return body, "pass compressed", "pass-compressed"  # Pi decodes it itself
    try:
      decision = repair.decide(body.decode("utf-8", errors="replace"), tools)
      if decision["action"] == "repair":
        calls = decision["calls"]
        # A name the request does not list is the model's own text
        names = ", ".join(
            call["name"][:40]
            if repair.tool_named(tools, call["name"])
            else "unlisted"
            for call in calls
        )
        return (
            repair.rebuilt(decision).encode(),
            f"repaired {len(calls)} call(s) ({decision['why']}): {names}",
            "repaired",
        )
    except Exception as error:  # noqa: BLE001 - the answer goes on as it was
      return body, f"error {type(error).__name__}", "error"
    detail = ""
    if decision["why"] == "body-unusable":
      detail = " [" + ", ".join(decision["bodies"]) + "]"
    elif decision["why"] == "unparsed":
      detail = f" ({len(decision['unparsed'])})"
    return body, "pass " + decision["why"] + detail, "pass-" + decision["why"]

  def relay(self, status: int, headers, data: bytes, own: bool = False) -> None:
    """Answers Pi with `status`, the headers that may pass on, and `data`.

    Args:
      status: The status to answer with.
      headers: The endpoint's response headers, or this layer's own.
      data: The body.
      own: The answer is this layer's, and gets a `Server` and a `Date` of its
        own. The endpoint's headers pass on as they are.
    """
    # From the headers as they came: a name sent in two fields is two fields
    skip = hop_by_hop(headers) | {"content-length"}
    if own:
      self.send_response(status)
    else:
      self.send_response_only(status)
    for name, value in headers.items():
      if name.lower() not in skip:
        self.send_header(name, value)
    self.send_header("Content-Length", str(len(data)))
    self.send_header("Connection", "close")
    self.end_headers()
    self.wfile.write(data)

  def answer(self, status: int, message: str) -> None:
    """Answers Pi with a JSON error written by this layer."""
    error = {"error": {"message": message, "type": "forwarder_error"}}
    data = json.dumps(error).encode()
    self.relay(status, {"Content-Type": "application/json"}, data, own=True)

  def forward(self) -> None:
    """Forwards one request; the `logprobs` fields are all that is ever added
    to what Pi sent."""
    server, number = self.server, self.server.take()
    try:
      self.deliver(number)
    except OSError:
      # Pi went while it waited: the answer has nobody left to be written to.
      # Nothing more is read from that connection: `relay` asked to close it
      server.note(number, "pi closed the connection before the answer")

  def deliver(self, number: int) -> None:
    """Forwards request `number` and answers Pi with what the endpoint said.

    Args:
      number: The request's number, from `take`.

    Raises:
      OSError: Pi is no longer connected, so no answer can be written.
    """
    server, started = self.server, time.monotonic()
    try:
      original = self.read_body()
    except (OSError, ValueError):
      server.note(number, "400 unreadable request body", "unreadable")
      return self.answer(400, "the forwarder could not read the request body")
    try:
      request = json.loads(original) if original else None
    except (ValueError, RecursionError):  # unreadable, or nested too deeply
      request = None
    agent = (
        isinstance(request, dict)
        and bool(request.get("tools"))
        and bool(request.get("stream"))
    )
    raw, added, asked, tools = original, False, False, ()
    if agent and server.logprobs:
      asked, tools = True, request.get("tools") or ()
      if "logprobs" not in request and "top_logprobs" not in request:
        raw = ask(original) or original
        added = raw != original
    stream = isinstance(request, dict) and request.get("stream") is True
    try:
      first = None  # the status that refused the request with the fields
      try:
        status, headers, body = self.fetch(raw, stream)
        if added and status in REJECTED:
          first = status
      except _Failed as failed:
        # The status line had come; the error body behind it had not, whole.
        # The answer is that status all the same
        if not added or failed.status not in REJECTED:
          raise
        first = failed.status
      if first is not None:
        # The request with the fields was refused: send what Pi sent
        status, headers, body = self.fetch(original, stream)
        if 200 <= status < 300:
          # The endpoint takes Pi's own request: it was the fields
          server.logprobs, asked = False, False
          server.note(
              number, f"{first} logprobs refused: sent again without", "refused"
          )
        else:
          server.note(number, f"{first} with logprobs, {status} without")
    except _Failed as failed:
      server.note(number, f"502 {failed.kind} {failed.error}", failed.kind)
      return self.answer(502, f"{LOST[failed.kind]} ({failed.error})")
    if asked and status == 200:
      data, result, kind = self.rebuild(body, headers, tools)
    elif asked:
      data, result, kind = body, f"http {status}", "http"
    elif agent:
      data, result, kind = body, "off", "off"
    else:
      data, result, kind = body, "plain", "plain"
    if self.followed:
      server.note(
          number, f"redirected {self.followed} time(s), followed", "redirected"
      )
    server.note(
        number,
        f"{status} {time.monotonic() - started:.1f}s {result}",
        kind,
    )
    self.relay(status, headers, data)


class Forwarder:
  """The local forwarder of one task. `url` is the base URL to give Pi."""

  def __init__(
      self,
      log: Callable[[str], None] | None,
      base_url: str,
      timeout_sec: float,
  ):
    """Starts listening on 127.0.0.1.

    Args:
      log: Receives every line this forwarder writes, or None.
      base_url: The endpoint's base URL, as `MODEL_BASE_URL` gives it.
      timeout_sec: How long any one wait for the endpoint may last. Give it the
        same patience Pi is configured with: then Pi, not this layer, decides
        when a request is lost.

    Raises:
      ValueError: `base_url` is not an `http` or `https` URL with a host.
      OSError: No port could be bound on 127.0.0.1.
      RuntimeError: No thread could be started to serve on it.
    """
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
      raise ValueError("the model base URL has no http or https host")
    prefix = parts.path.rstrip("/")
    self._server = _Server(
        base_url.rstrip("/"), prefix, build_opener(), timeout_sec
    )
    self._server.log = log
    self.url = f"http://127.0.0.1:{self._server.server_address[1]}{prefix}"
    serve = self._server.serve_forever
    try:
      threading.Thread(  # named, so that a test can wait for its end
          target=serve,
          kwargs={"poll_interval": 0.1},
          daemon=True,
          name="forwarder",
      ).start()
    except BaseException:
      self._server.server_close()  # nothing will ever be served on it
      raise

  @property
  def lines(self) -> list[str]:
    """Returns the metadata lines written so far."""
    return list(self._server.lines)

  async def close(self) -> None:
    """Stops the forwarder and writes its summary line.

    What has to happen happens in a thread of its own, and is finished there
    even if the task awaiting here is cancelled on the way: work left waiting
    in a pool goes undone when nobody awaits it any more. A forwarder that
    cannot be stopped is written about, and is not a failure of the task.
    The task is let go whatever the stopping leaves undone.
    """
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def finish() -> None:
      if not done.done():
        done.set_result(None)

    def stopping() -> None:
      try:
        try:
          self._server.finish()
        except Exception as error:  # noqa: BLE001 - only the class name is kept
          self._server.remember(f"forward: not stopped ({type(error).__name__})")
        finally:
          self._server.summary()
      finally:
        try:
          loop.call_soon_threadsafe(finish)
        except RuntimeError:  # the loop is closed: nobody is waiting any more
          pass

    try:
      threading.Thread(  # named, so that a test can wait for its end
          target=stopping, daemon=True, name="forwarder-close"
      ).start()
    except Exception:  # noqa: BLE001 - no thread: nothing else is left to do it
      stopping()
    await done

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

"""A scripted stand-in for the model endpoint, and builders for its answers.

The streams are built the way the real endpoint (SGLang serving gpt-oss)
builds them: one token per frame, each in `logprobs.content`. A tool call in
its canonical form is delivered in `tool_calls`; any other form is dropped,
and its words leak into the reasoning text. Test code decides what the
endpoint answers to each request.

Only the tests in this directory use this module.
"""

from __future__ import annotations

import http.server
import json
import re
import threading
import time

SPECIAL = re.compile(r"<\|[a-z]+\|>")
TOKEN = re.compile(r"[A-Za-z_]+|\s+|[^\sA-Za-z_]")
OPEN_ANALYSIS = "<|channel|>analysis<|message|>"
OPEN_FINAL = "<|start|>assistant<|channel|>final<|message|>"
FORMS = (
    "canonical",
    "bare-code",
    "commentary-code",
    "no-constrain",
    "no-message",
    "no-recipient",
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "run a command",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "codemode",
            "description": "run a script",
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "edit a file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
]


def header(form, name):
  """Returns the head of a call message. `canonical` is the form the endpoint
  accepts; the others are forms gpt-oss has been seen to write."""
  to = "functions." + name
  if form == "canonical":
    head = "<|start|>assistant<|channel|>commentary"
    return f"{head} to={to}<|constrain|>json<|message|>"
  if form == "bare-code":  # the most common dropped form
    return f"<|start|>assistant<|channel|>analysis to={to} code<|message|>"
  if form == "commentary-code":
    return f"<|start|>assistant<|channel|>commentary to={to} code<|message|>"
  if form == "no-constrain":
    return f"<|start|>assistant<|channel|>commentary to={to} json<|message|>"
  if form == "no-message":  # the body follows the head directly
    return f"<|start|>assistant<|channel|>analysis to={to} json"
  if form == "no-recipient":  # no recipient: not a call
    return "<|start|>assistant<|channel|>analysis code<|message|>"
  raise ValueError(form)


def tokens_of(text):
  """Returns `text` as tokens: each special marker whole, the rest split into
  words, whitespace and signs (a recipient arrives in several pieces)."""
  out = []
  for part in re.split(r"(<\|[a-z]+\|>)", text):
    if part:
      out.extend([part] if SPECIAL.fullmatch(part) else TOKEN.findall(part))
  return out


def stream(messages):
  """Returns a streamed answer as `text/event-stream`.

  Args:
    messages: In order, each one of
      `("analysis", text)`: the words go to `reasoning_content`;
      `("final", text)`: the words go to `content`;
      `("dropped", text)`: a call the endpoint dropped: the head's words and
      the body all leak into `reasoning_content`;
      `("held", text, call)`: a call the endpoint delivers: no word is sent
      as text, and the `tool_calls` frame comes before the last two tokens.

  Returns:
    The complete stream, ending in `data: [DONE]`.
  """
  ident, created, model = "0" * 8 + "f" * 24, 1795701492, "gpt-oss-120b"
  completion = reasoning = 0

  def frame(choices, usage=None):
    obj = {
        "id": ident,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": choices,
    }
    if usage is not None:
      obj["usage"] = usage
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

  def token_frame(token, field=None, text=None):
    nonlocal completion
    completion += 1
    entry = {
        "token": token,
        "bytes": list(token.encode()),
        "logprob": -0.25,
        "top_logprobs": [
            {"token": token, "bytes": list(token.encode()), "logprob": -0.25}
        ]
        + [
            {
                "token": "<|end|>",
                "bytes": [60, 124, 101, 110, 100, 124, 62],
                "logprob": -9.5 - 3 * i,
            }
            for i in range(4)
        ],
    }
    delta = (
        {"reasoning_content": text}
        if field != "content"
        else {"role": None, "content": text, "reasoning_content": None}
    )
    return frame(
        [
            {
                "index": 0,
                "delta": delta,
                "logprobs": {"content": [entry]},
                "finish_reason": None,
                "matched_stop": None,
            }
        ]
    )

  out = [
      frame(
          [
              {
                  "index": 0,
                  "delta": {
                      "reasoning_content": None,
                      "role": "assistant",
                      "content": "",
                  },
                  "logprobs": None,
                  "finish_reason": None,
                  "matched_stop": None,
              }
          ]
      )
  ]
  delivered = False

  def call_frame(call):
    return frame(
        [
            {
                "index": 0,
                "delta": {
                    "role": None,
                    "content": None,
                    "reasoning_content": None,
                    "tool_calls": [
                        {
                            "id": "call_" + call["id"],
                            "index": call["index"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": call["arguments"],
                            },
                        }
                    ],
                },
                "logprobs": None,
                "finish_reason": None,
                "matched_stop": None,
            }
        ],
        usage=None,
    )

  def word(token):  # the text a token shows as; None for a special marker
    return None if SPECIAL.fullmatch(token) else token

  def leak(index, token):  # a dropped call goes on as reasoning text
    text = word(token)
    return text if text is None else ("\n\n" if index == 0 else "") + text

  for message in messages:
    kind, text = message[0], message[1]
    tokens = tokens_of(text)
    if kind == "held":
      call = message[2]
      for token in tokens[:-2]:
        out.append(token_frame(token))
      out.append(call_frame(call))
      for token in tokens[-2:]:
        out.append(token_frame(token))
      delivered = True
      continue
    # Up to <|message|> (or the body's first token) the endpoint sends no text
    marks = [i for i, t in enumerate(tokens) if t == "<|message|>"]
    if marks:
      cut = marks[0] + 1
    else:
      braces = [i for i, t in enumerate(tokens) if t.startswith("{")]
      cut = braces[0] if braces else len(tokens)
    for token in tokens[:cut]:
      out.append(token_frame(token))
    body = tokens[cut:]
    if kind == "analysis":
      reasoning += len(body)
      out += [token_frame(t, text=word(t)) for t in body]
    elif kind == "dropped":  # the dropped message continues the reasoning
      out += [token_frame(t, text=leak(i, t)) for i, t in enumerate(body)]
    elif kind == "final":
      out += [token_frame(t, field="content", text=word(t)) for t in body]
  finish = "tool_calls" if delivered else "stop"
  out.append(
      frame(
          [
              {
                  "index": 0,
                  "delta": {"reasoning_content": None},
                  "logprobs": None,
                  "finish_reason": finish,
                  "matched_stop": 200012,
              }
          ]
      )
  )
  out.append(
      frame(
          [],
          usage={
              "prompt_tokens": 1000,
              "total_tokens": 1000 + completion,
              "completion_tokens": completion,
              "prompt_tokens_details": {"cached_tokens": 64},
              "reasoning_tokens": reasoning,
          },
      )
  )
  out.append("data: [DONE]\n\n")
  return "".join(out)


def one_call(form, name, payload, index=0):
  """Returns the stream messages of one call. A dict payload becomes a JSON
  body; a string is the body as written (bare code)."""
  body = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
  text = header(form, name) + body + "<|call|>"
  call = {
      "id": f"{index:024x}",
      "index": index,
      "name": name,
      "arguments": json.dumps(
          payload if isinstance(payload, dict) else {"code": payload}
      ),
  }
  return [("held", text, call)] if form == "canonical" else [("dropped", text)]


def think(text):
  """Returns a reasoning message."""
  return ("analysis", OPEN_ANALYSIS + text + "<|end|>")


def say(text):
  """Returns a final-answer message."""
  return ("final", OPEN_FINAL + text + "<|return|>")


def dropped(form, name, payload, stop="<|call|>"):
  """Returns a call message the endpoint drops."""
  body = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
  return ("dropped", header(form, name) + body + stop)


def held(name, payload):
  """Returns a call message the endpoint delivers."""
  return one_call("canonical", name, payload)[0]


def empty():
  """Returns the reasoning-only message of a turn that ends with neither a
  call nor text."""
  text = OPEN_ANALYSIS + "I am not sure what to do next." + "<|end|>"
  return ("analysis", text)


def without_logprobs(text):
  """Returns `text` with every frame's `logprobs` emptied: a gateway that does
  not pass them on."""
  out = []
  for line in text.split("\n"):
    if line.startswith("data: {"):
      obj = json.loads(line[5:])
      for choice in obj.get("choices") or []:
        choice["logprobs"] = None
      line = "data: " + json.dumps(obj, ensure_ascii=False)
    out.append(line)
  return "\n".join(out)


def finish_as(text, reason):
  """Returns `text` with its finish reason replaced (`length` cuts it off)."""
  return text.replace('"finish_reason": "stop"', f'"finish_reason": "{reason}"')


def plain_ok():
  """Returns a complete answer that is not streamed, as the Kit's probe gets."""
  return {
      "id": "0" * 8 + "f" * 24,
      "object": "chat.completion",
      "created": 1795701492,
      "model": "gpt-oss-120b",
      "choices": [
          {
              "index": 0,
              "message": {
                  "role": "assistant",
                  "content": "OK",
                  "reasoning_content": "Say OK.",
              },
              "logprobs": None,
              "finish_reason": "stop",
              "matched_stop": 200002,
          }
      ],
      "usage": {
          "prompt_tokens": 20,
          "total_tokens": 26,
          "completion_tokens": 6,
          "prompt_tokens_details": {"cached_tokens": 0},
          "reasoning_tokens": 5,
      },
  }


class Reply:
  """What the scripted endpoint answers to one request.

  Attributes:
    status: HTTP status.
    body: Response body.
    content_type: Value for `Content-Type`, or None to send none.
    headers: Extra response headers.
    framing: `whole` sends `body` with `Content-Length`; `chunked` sends it in
      pieces; `cut` stops after the first piece without ending the body;
      `short` claims a `Content-Length` longer than what it sends; `open` sends
      every piece but never ends the body, and keeps the connection until the
      other side closes it.
    delay: Seconds to wait before the status line.
    pause: Seconds between pieces when the framing sends pieces.
  """

  def __init__(
      self,
      body=b"",
      status=200,
      content_type="text/event-stream",
      headers=None,
      framing="whole",
      delay=0,
      pause=0,
  ):
    self.body = body if isinstance(body, bytes) else body.encode()
    self.status, self.content_type = status, content_type
    self.headers, self.framing = headers or {}, framing
    self.delay, self.pause = delay, pause


def sse(text, **options):
  """Returns a streamed answer."""
  return Reply(text, **options)


def plain(obj, status=200, **options):
  """Returns a JSON answer."""
  return Reply(json.dumps(obj), status, "application/json", **options)


def refusal(word="logprobs", status=400):
  """Returns the error the endpoint gives for an unsupported parameter."""
  return plain(
      {
          "error": {
              "message": f"Unsupported parameter: '{word}'",
              "type": "invalid_request_error",
          }
      },
      status,
  )


class Model(http.server.ThreadingHTTPServer):
  """A scripted endpoint: `answer(request, headers) -> Reply` decides every
  answer, `seen` keeps every request (`body`, `headers`, `path`), and `left`
  holds the moment of each connection that went away as it was answered."""

  daemon_threads = True

  def __init__(self, answer):
    self.answer, self.seen = answer, []
    self.left: list[float] = []
    super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(http.server.BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  server: Model

  def log_message(self, *unused):
    pass

  def do_GET(self):
    self.serve()

  def do_POST(self):
    self.serve()

  def serve(self):
    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
    self.server.seen.append(
        {"body": raw, "headers": dict(self.headers.items()), "path": self.path}
    )
    try:
      request = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
      request = None
    out = self.server.answer(request, dict(self.headers.items()))
    if out.delay:
      time.sleep(out.delay)
    try:
      self.send(out)
    except OSError:  # the client went away: the tests do that on purpose
      self.server.left.append(time.monotonic())

  def send(self, out):
    self.send_response_only(out.status)  # no `Server` or `Date` of its own
    for name, value in out.headers.items():
      self.send_header(name, value)
    if out.content_type:
      self.send_header("Content-Type", out.content_type)
    if out.framing == "whole":
      self.send_header("Content-Length", str(len(out.body)))
      self.end_headers()
      self.wfile.write(out.body)
      return
    body = out.body
    pieces = [body[i : i + 200] for i in range(0, len(body), 200)] or [b""]
    if out.framing == "short":
      self.send_header("Content-Length", str(len(out.body) + 50))
      self.end_headers()
      self.wfile.write(out.body[: len(out.body) // 2])
      self.wfile.flush()
      self.close_connection = True
      return
    self.send_header("Transfer-Encoding", "chunked")
    self.end_headers()
    pieces = pieces[:1] if out.framing == "cut" else pieces
    for piece in pieces:
      self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
      self.wfile.flush()
      if out.pause:
        time.sleep(out.pause)
    if out.framing == "chunked":
      self.wfile.write(b"0\r\n\r\n")
    elif out.framing == "open":
      self.hold()
    self.close_connection = True  # `cut` and `open`: the body is never ended

  def hold(self, seconds=3):
    """Keeps the connection up to `seconds`, or until the other side closes."""
    self.connection.settimeout(seconds)
    try:
      self.connection.recv(1)  # empty once the other side has closed
    except OSError:
      pass


def serve(answer):
  """Starts a scripted endpoint in a daemon thread.

  Args:
    answer: `(request_body_or_None, headers) -> Reply`, called for every
      request.

  Returns:
    The server. `server_address[1]` is its port; `seen` keeps the requests;
    `shutdown()` and `server_close()` stop it.
  """
  server = Model(answer)
  threading.Thread(
      target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
  ).start()
  return server

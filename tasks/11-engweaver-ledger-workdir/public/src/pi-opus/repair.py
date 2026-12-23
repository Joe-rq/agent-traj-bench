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

"""Rebuilds a tool call the endpoint dropped, from the tokens it streamed.

gpt-oss often writes a function call the way it writes a built-in tool call
(an `analysis` channel with a bare `code` type). An endpoint that accepts only
the canonical form drops the whole call, the arguments leak into the reasoning
text, and Pi sees a reply that ended with neither text nor a tool call. The
model did finish writing the call: the streaming response's `logprobs` still
carry every token it wrote.

One rule: a message whose recipient is not `assistant` is a tool call,
whatever its channel or type. The tokens are used exactly as written. When
the endpoint delivered calls itself, the response passes through untouched.

This module reads only the tool list of the request it is given. It names no
tools and looks at no task content. Pure functions: no network, no files,
no printing.
"""

import hashlib
import json
import re

# Alternative tokens requested per position; only the first is used
TOP_LOGPROBS = 5
START, MESSAGE = "<|start|>", "<|message|>"
STOPS = ("<|call|>", "<|end|>", "<|return|>")
# A recipient such as functions.bash; the endpoint splits it into tokens
RECIPIENT = r"[A-Za-z0-9_.\-]+"
_HEAD = (
    r"^(?:<\|start\|>)?(?P<role>\w+)?"
    r"(?:\s+to=(?P<to1>"
    + RECIPIENT
    + r"))?"
    r"(?:<\|channel\|>(?P<channel>\w+))?"
    r"(?:\s+to=(?P<to2>"
    + RECIPIENT
    + r"))?"
    r"\s*"
)
_TAIL = r"(?P<constrain><\|constrain\|>)?"
HEADER = re.compile(
    _HEAD + _TAIL + r"(?:\s*(?P<type>[A-Za-z_]\w*))?\s*$",
    re.S,
)
# A header without <|message|> is followed directly by its body. Only a body
# that starts with { is matched; anything else stays unparsed and is reported
HEADER_NO_MESSAGE = re.compile(
    _HEAD + _TAIL + r"\s*(?:(?P<type>json|code)\s*)?(?=\{)",
    re.S,
)
_OMIT = object()


def frames(text):
  """Yields the JSON objects of a stream in order, skipping bad lines.

  Args:
    text: Raw `text/event-stream` response body.

  Yields:
    Each `data:` payload that decodes to a JSON object, up to `[DONE]`.
  """
  for line in text.split("\n"):
    line = line.strip()
    if not line.startswith("data:"):
      continue
    payload = line[5:].strip()
    if payload == "[DONE]":
      return
    try:
      obj = json.loads(payload)
    except ValueError:
      continue
    if isinstance(obj, dict):
      yield obj


def token_bytes(item):
  """Returns a logprob entry's token as the raw bytes the model emitted.

  Args:
    item: One entry of a choice's `logprobs.content`.

  Returns:
    The `bytes` field when present, else the `token` text encoded as UTF-8.
  """
  data = item.get("bytes")
  if isinstance(data, list):
    return bytes(data)
  return str(item.get("token", "")).encode()


def read(text):
  """Returns what a streamed response contains.

  Args:
    text: Raw `text/event-stream` response body.

  Returns:
    A dict with `meta` (id, model, created), `tokens` (every logprob entry),
    `calls` (the calls the endpoint delivered), `reasoning`, `content`,
    `finish` (the last finish reason) and `usage`.
  """
  meta = {"id": "chatcmpl-repaired", "model": "", "created": 0}
  tokens, calls, reasoning, content, parts = [], [], [], [], {}
  finish, usage = None, None
  for obj in frames(text):
    if obj.get("model") and not meta["model"]:
      meta = {
          "id": obj.get("id") or meta["id"],
          "model": obj["model"],
          "created": obj.get("created") or 0,
      }
    if isinstance(obj.get("usage"), dict):
      usage = obj["usage"]
    for choice in obj.get("choices") or []:
      delta = choice.get("delta") or {}
      if delta.get("reasoning_content"):
        reasoning.append(delta["reasoning_content"])
      if delta.get("content"):
        content.append(delta["content"])
      for call in delta.get("tool_calls") or []:
        part = parts.setdefault(
            call.get("index") or 0, {"id": None, "name": None, "arguments": ""}
        )
        part["id"] = part["id"] or call.get("id")
        function = call.get("function") or {}
        part["name"] = part["name"] or function.get("name")
        part["arguments"] += function.get("arguments") or ""
      logprobs = choice.get("logprobs")
      if logprobs and logprobs.get("content"):
        tokens.extend(logprobs["content"])
      if choice.get("finish_reason"):
        finish = choice["finish_reason"]
  return {
      "meta": meta,
      "tokens": tokens,
      "calls": [parts[i] for i in sorted(parts)],
      "reasoning": "".join(reasoning),
      "content": "".join(content),
      "finish": finish,
      "usage": usage,
  }


def parse_message(segment):
  """Returns one message parsed from the tokens after a `<|start|>`, or None.

  Args:
    segment: Token text of one message, without its leading `<|start|>`.

  Returns:
    A dict describing the message (`kind` is `call`, `reasoning`, `text`,
    `other-role` or `unparsed`), or None when the segment is blank.
  """
  head, found, body = segment.partition(MESSAGE)
  if found:
    match = HEADER.match(head)
  else:
    match = HEADER_NO_MESSAGE.match(segment)
    if match:
      body = segment[match.end() :]
  if not match:
    if segment.strip():
      return {"kind": "unparsed", "head": segment[:120], "body": "", "tail": 0}
    return None
  to = match.group("to2") or match.group("to1")
  message = {
      "role": match.group("role"),
      "to": to,
      "channel": match.group("channel"),
      "type": (match.group("type") or "").strip(),
      "constrain": bool(match.group("constrain")),
      "has_message": found,
      "head": (head if found else segment[: match.end()])[:160],
  }
  cut, stop = len(body), None
  for mark in STOPS:  # the body ends at the first stop token
    at = body.find(mark)
    if at >= 0 and at < cut:
      cut, stop = at, mark
  message.update(
      body=body[:cut], stop=stop, tail=body[cut + len(stop) :] if stop else ""
  )
  if message["role"] not in (None, "assistant"):
    message["kind"] = "other-role"  # a tool result the model wrote itself
  elif to and to != "assistant":
    message["kind"] = "call"
    message["canonical"] = bool(
        to.startswith("functions.")
        and message["channel"] == "commentary"
        and message["constrain"]
        and message["type"] == "json"
        and found
        and stop == "<|call|>"
    )
  elif message["channel"] == "analysis":
    message["kind"] = "reasoning"
  else:
    message["kind"] = "text"
  return message


def parse_tokens(tokens):
  """Splits the streamed tokens into messages.

  The whole text is joined first: recipients and tool names are split across
  several tokens.

  Args:
    tokens: Every logprob entry of the response.

  Returns:
    A dict with `text_len` and `messages` (each from `parse_message`).
  """
  raw = b"".join(token_bytes(t) for t in tokens)
  text = raw.decode("utf-8", errors="replace")
  segments = text.split(START)
  messages = []
  for segment in segments:
    message = parse_message(segment)
    if message:
      messages.append(message)
  return {"text_len": len(text), "messages": messages}


def name_of(recipient):
  """Returns the tool name for a recipient: functions.bash is bash."""
  if recipient.startswith("functions."):
    return recipient[len("functions.") :]
  return recipient


def tool_named(tools, name):
  """Returns the tool called `name` from `tools`, or None."""
  for tool in tools or ():
    function = tool.get("function") if isinstance(tool, dict) else None
    if (function or {}).get("name") == name:
      return tool
  return None


def is_json_object(text):
  """Returns whether `text` decodes to a JSON object."""
  try:
    return isinstance(json.loads(text), dict)
  except ValueError:
    return False


def arguments_for(name, body, tools):
  """Returns the arguments of a call and where they came from.

  A body that is not usable gives `(None, reason)`.

  Args:
    name: Tool name the model wrote.
    body: The call's body text.
    tools: The request's tool list.

  Returns:
    A tuple of `(arguments_json, source)`. Three sources: a body that is a
    JSON object already (`json`); a tool with exactly one string parameter,
    wrapped (`wrapped`, as for bare JavaScript); a tool the request lists and
    an empty body (`empty`, which becomes `{}` whatever the tool requires).
  """
  text = body.strip()
  if is_json_object(text):
    return text, "json"
  tool = tool_named(tools, name)
  if not text:
    return ("{}", "empty") if tool else (None, "empty-body-unknown-tool")
  if text[0] in "{[":  # looks like JSON but does not parse: likely cut off
    return None, "broken-json"
  if tool is None:
    return None, "not-json-unknown-tool"
  schema = tool["function"].get("parameters") or {}
  props = schema.get("properties") or {}
  required = set(schema.get("required") or ())
  if len(props) == 1:
    prop, spec = next(iter(props.items()))
    types = spec.get("type") if isinstance(spec, dict) else None
    types = types if isinstance(types, list) else [types]
    if "string" in types and required <= {prop}:
      return json.dumps({prop: body}, ensure_ascii=False), "wrapped"
  return None, "not-json"


def decide(upstream, tools=()):
  """Decides what to do with a complete upstream response.

  Args:
    upstream: Raw `text/event-stream` response body.
    tools: The request's tool list.

  Returns:
    A dict with `action`, either `pass` (forward the response untouched) or
    `repair` (send `rebuilt(decision)` instead), and `why`. A response
    without tokens (the gateway dropped `logprobs`), an unusable body, or a
    message that does not parse all pass, with the reason in `why`.
  """
  stream = read(upstream)
  messages = parse_tokens(stream["tokens"])["messages"]
  written = [m for m in messages if m["kind"] == "call"]
  out = {
      "action": "pass",
      "why": "",
      "tokens": len(stream["tokens"]),
      "finish": stream["finish"],
      "content": stream["content"],
      "upstream_calls": [c["name"] for c in stream["calls"]],
      "written": [
          {
              "name": name_of(m["to"]),
              "canonical": m.get("canonical", False),
              "json": is_json_object(m["body"]),
              "stop": m["stop"],
          }
          for m in written
      ],
      "unparsed": [m["head"] for m in messages if m["kind"] == "unparsed"],
      "other_roles": sum(1 for m in messages if m["kind"] == "other-role"),
      "kinds": {
          kind: sum(1 for m in messages if m["kind"] == kind)
          for kind in ("reasoning", "text", "call")
      },
  }
  if not stream["tokens"]:
    out["why"] = "no-logprobs"
  elif stream["calls"]:
    if len(stream["calls"]) >= len(written):
      out["why"] = "delivered"
    else:
      out["why"] = "delivered-fewer-than-written"
  elif not written:
    out["why"] = "unparsed" if out["unparsed"] else "no-call-written"
  else:
    filled = [
        arguments_for(name_of(m["to"]), m["body"], tools) for m in written
    ]
    if any(args is None for args, _ in filled):
      out["why"], out["bodies"] = "body-unusable", [how for _, how in filled]
    else:
      out.update(
          action="repair",
          why="dropped",
          meta=stream["meta"],
          usage=stream["usage"],
          reasoning="".join(
              m["body"] for m in messages if m["kind"] == "reasoning"
          ),
          content="".join(m["body"] for m in messages if m["kind"] == "text"),
          calls=[
              {
                  "name": name_of(m["to"]),
                  "arguments": args,
                  "how": how,
                  "canonical": m["canonical"],
                  "stop": m["stop"],
              }
              | {"tail": len(m["tail"])}
              for m, (args, how) in zip(written, filled)
          ],
      )
  return out


def call_id(index, call):
  """Returns the id of a rebuilt call; it depends only on the call's content."""
  return "call_" + hashlib.sha1(
      f"{index}:{call['name']}:{call['arguments']}".encode()
  ).hexdigest()[:24]


def _pieces(text, size=80):
  while text:
    piece, text = text[:size], text[size:]
    yield piece


def rebuilt(decision):
  """Writes a repaired decision as a canonical stream.

  The order is role, reasoning (rebuilt from the tokens, without the dropped
  message), content, calls, finish, usage. The frames copy what the endpoint
  sends when it delivers a call itself.

  Args:
    decision: A decision whose `action` is `repair`.

  Returns:
    The complete `text/event-stream` body, ending in `data: [DONE]`.
  """
  meta = decision["meta"]

  def frame(choices, usage=_OMIT):
    obj = {
        "id": meta["id"],
        "object": "chat.completion.chunk",
        "created": meta["created"],
        "model": meta["model"],
        "choices": choices,
    }
    if usage is not _OMIT:
      obj["usage"] = usage
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

  def open_(delta):
    return [
        {
            "index": 0,
            "delta": delta,
            "logprobs": None,
            "finish_reason": None,
            "matched_stop": None,
        }
    ]

  role = {"reasoning_content": None, "role": "assistant", "content": ""}
  out = [frame(open_(role))]
  for piece in _pieces(decision["reasoning"]):
    out.append(frame(open_({"reasoning_content": piece})))
  if decision["content"]:
    text = {
        "role": None,
        "content": decision["content"],
        "reasoning_content": None,
    }
    out.append(frame(open_(text)))
  for index, call in enumerate(decision["calls"]):
    out.append(
        frame(
            open_(
                {
                    "role": None,
                    "content": None,
                    "reasoning_content": None,
                    "tool_calls": [
                        {
                            "id": call_id(index, call),
                            "index": index,
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": call["arguments"],
                            },
                        }
                    ],
                }
            ),
            usage=None,
        )
    )
  out.append(
      frame(
          [
              {
                  "index": 0,
                  "delta": {"reasoning_content": None},
                  "logprobs": None,
                  "finish_reason": "tool_calls",
                  "matched_stop": 200012,
              }
          ]
      )
  )
  out.append(frame([], usage=decision["usage"] or {}))
  out.append("data: [DONE]\n\n")
  return "".join(out)

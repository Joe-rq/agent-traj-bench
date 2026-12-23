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

"""Tests for the forwarder as `harness` starts it.

`forwarder_for` decides per task whether Pi goes through the forwarder and
hands it the task log. One serve process answers many tasks, so every
forwarder must stop. One that cannot start is done without and written about,
and so is a line that arrives once its task is over.

    uv run --no-project python -I -B tests/test_harness_forwarder.py
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import warnings
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import fakemodel  # noqa: E402
import harness  # noqa: E402
import taskbridge  # noqa: E402

# The whole environment as the tests need it: nothing from the machine is read
ENV = {"MODEL_BASE_URL": "http://127.0.0.1:9/v1", "TASK_REPAIR": ""}
NATIVES = ("ANTHROPIC_BASE_URL", "GOOGLE_GEMINI_BASE_URL")
REQUEST = {
    "model": "m",
    "stream": True,
    "messages": [{"role": "user", "content": "Read note.txt."}],
    "tools": fakemodel.TOOLS,
}
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def NOTHING(request, headers):
  """An empty stream: what the endpoint answers unless a test says more."""
  return fakemodel.sse(fakemodel.stream([]))


class FakeSession:
  """What `forwarder_for` needs of a `taskbridge.Session`: its `log`."""

  def __init__(self):
    self.lines: list[str] = []

  async def log(self, text: str) -> None:
    self.lines.append(text)
    await asyncio.sleep(0)  # the real one awaits a send


class ForwarderForTests(unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    # The forwarder writes its lines to stderr as well; keep them out of the way
    self.noise = io.StringIO()
    self._stderr = contextlib.redirect_stderr(self.noise)
    self._stderr.__enter__()
    patcher = mock.patch.dict(os.environ, ENV, clear=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.upstream = self.forward = None

  async def _asyncioTearDown(self):
    # Closed on the loop that started it, as `solve` does
    if self.forward:
      await self.forward.close()
    if self.upstream:
      self.upstream.shutdown()
      self.upstream.server_close()
    self._stderr.__exit__(None, None, None)
    self.assertNotIn(
        "Traceback (most recent call last)",
        self.noise.getvalue(),
        "a thread of the forwarder or of the endpoint crashed",
    )

  def endpoint(self):
    """Starts a scripted endpoint and makes it `MODEL_BASE_URL`."""
    self.upstream = fakemodel.serve(NOTHING)
    os.environ["MODEL_BASE_URL"] = f"http://127.0.0.1:{self.port}/v1"

  @property
  def port(self):
    return self.upstream.server_address[1]

  def post(self, url):
    """Posts one agent request; returns the status the forwarder answered."""
    request = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(REQUEST).encode(),
        headers={"Content-Type": "application/json"},
    )
    return self.send(request)

  def get(self, url):
    """Gets from the forwarder; returns the status it answered."""
    return self.send(urllib.request.Request(url))

  def send(self, request):
    """Returns the status the forwarder answered, or raises if it is gone."""
    try:
      response = DIRECT.open(request, timeout=30)
    except urllib.error.HTTPError as error:
      response = error
    with response:
      return response.status

  async def test_a_closed_forwarder_no_longer_listens(self):
    # One serve process answers many tasks: a forwarder left open would pile up
    forward = self.forward = await harness.forwarder_for(FakeSession())
    url = forward.url + "/models"
    self.assertEqual(self.get(url), 502)  # nothing answers upstream
    await forward.close()
    self.forward = None
    with self.assertRaises(urllib.error.URLError):
      self.get(url)

  async def test_the_lines_reach_the_task_log(self):
    self.endpoint()
    session = FakeSession()
    forward = self.forward = await harness.forwarder_for(session)
    self.assertEqual(self.post(forward.url), 200)
    await forward.close()
    self.forward = None
    # The threads of the forwarder hand a line over in two steps, one turn
    # of the event loop each: starting `log`, then running it
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    self.assertEqual(len(session.lines), 2, session.lines)
    self.assertRegex(
        session.lines[0], r"^forward: #1 200 \d+\.\d+s pass no-logprobs$"
    )
    self.assertEqual(
        session.lines[1], "forward: 1 request(s): pass-no-logprobs 1"
    )

  async def test_pi_is_sent_to_a_local_url_with_the_endpoint_s_path(self):
    forward = self.forward = await harness.forwarder_for(FakeSession())
    self.assertRegex(forward.url, r"^http://127\.0\.0\.1:\d+/v1$")
    # `solve` hands this URL to `configure`; without one Pi gets the endpoint
    self.assertEqual(harness.provider(forward.url)[1]["baseUrl"], forward.url)
    self.assertEqual(
        harness.provider()[1]["baseUrl"], os.environ["MODEL_BASE_URL"]
    )

  async def test_the_forwarder_waits_as_long_as_pi_does(self):
    forward = self.forward = await harness.forwarder_for(FakeSession())
    self.assertEqual(
        forward._server.timeout, harness.SETTINGS["httpIdleTimeoutMs"] / 1000
    )

  async def test_off_returns_none(self):
    for value in ("0", "off", "false", "no"):
      with self.subTest(value=value), mock.patch.dict(
          os.environ, {"TASK_REPAIR": value}
      ):
        session = FakeSession()
        self.assertIsNone(await harness.forwarder_for(session))
        self.assertEqual(session.lines, [])

  async def test_native_providers_get_none(self):
    for name in NATIVES:
      with self.subTest(name=name), mock.patch.dict(
          os.environ, {name: "http://127.0.0.1:9"}
      ):
        session = FakeSession()
        self.assertIsNone(await harness.forwarder_for(session))
        self.assertEqual(session.lines, [])

  async def test_a_bad_endpoint_url_is_reported_and_done_without(self):
    os.environ["MODEL_BASE_URL"] = "not a url"
    session = FakeSession()
    self.assertIsNone(await harness.forwarder_for(session))
    self.assertEqual(
        session.lines,
        [
            "forward: not started (ValueError); pi connects to the endpoint"
            " itself"
        ],
    )

  async def test_a_forwarder_that_cannot_listen_leaves_pi_on_the_endpoint(self):
    self.endpoint()
    session = FakeSession()
    failure = OSError("synthetic")  # as when no port can be bound
    with mock.patch.object(
        harness.forwarder._Server, "__init__", side_effect=failure
    ):
      self.assertIsNone(await harness.forwarder_for(session))
    self.assertEqual(
        session.lines,
        ["forward: not started (OSError); pi connects to the endpoint itself"],
    )
    # `solve` then gives Pi the endpoint's own address
    self.assertEqual(
        harness.provider()[1]["baseUrl"], os.environ["MODEL_BASE_URL"]
    )

  async def test_a_forwarder_that_cannot_start_leaves_pi_on_the_endpoint(self):
    self.endpoint()
    session = FakeSession()
    starting = mock.patch.object(
        threading.Thread, "start", side_effect=RuntimeError("can't start")
    )
    with starting:
      self.assertIsNone(await harness.forwarder_for(session))
    self.assertEqual(
        session.lines,
        [
            "forward: not started (RuntimeError); pi connects to the endpoint"
            " itself"
        ],
    )


class TaskLogTests(unittest.TestCase):
  """Lines a forwarder writes once its task is over."""

  def test_a_line_after_the_loop_is_closed_is_dropped_quietly(self):
    # A thread of the forwarder may outlive the task by a moment
    async def start():
      return harness._TaskLog(FakeSession())

    loop = asyncio.new_event_loop()
    task_log = loop.run_until_complete(start())
    loop.close()
    with warnings.catch_warnings(record=True) as seen:
      warnings.simplefilter("always")
      task_log("forward: late line")
    self.assertEqual((task_log.session.lines, seen), ([], []))


class ClosingSession(FakeSession):
  """What `solve` needs of a session before Pi runs: its task text and place."""

  instruction = "synthetic"
  workdir = "/app"
  final_message = ""

  async def usage(self, model, **fields):
    pass

  def time_left(self):
    return None


class ClosingTests(unittest.IsolatedAsyncioTestCase):
  """Order and cancellation around closing the forwarder after Pi exits."""

  class Relay:
    def __init__(self, session):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *unused):
      return False

    def env(self):
      return {}

  class Forward:
    url = "http://127.0.0.1:9/v1"

    def __init__(self, events, hang=False):
      self.events, self.hang, self.closes = events, hang, 0
      self.entered = asyncio.Event()

    async def close(self):
      self.closes += 1
      self.events.append("forward-closed")
      self.entered.set()
      if self.hang and self.closes == 1:
        await asyncio.Event().wait()

  @staticmethod
  def configure(agent_dir, relay, session, env, base):
    return "model", "m"

  async def test_the_forwarder_closes_before_the_ledger_probe(self):
    events = []
    forward = self.Forward(events)

    async def run_process(argv, session, **kwargs):
      await kwargs["on_line"](json.dumps({
          "type": "message_end",
          "message": {
              "role": "assistant", "stopReason": "stop",
              "content": [{"type": "text", "text": "done"}], "usage": {},
          },
      }).encode())
      events.append("pi-exited")
      return taskbridge.Finished(0, "", False)

    async def log_ledger(session):
      events.append("probe")
      return "present"

    async def forwarder_for(session):
      return forward

    with mock.patch.dict(os.environ, {"ENG_REVIEW": "1"}), \
        mock.patch.object(harness, "forwarder_for", forwarder_for), \
        mock.patch.object(harness, "configure", self.configure), \
        mock.patch.object(harness, "log_ledger", log_ledger), \
        mock.patch.object(taskbridge, "Relay", self.Relay), \
        mock.patch.object(taskbridge, "run_process", run_process):
      self.assertEqual(await harness.solve(ClosingSession()), "done")
    self.assertEqual(events, ["pi-exited", "forward-closed", "probe"])
    self.assertEqual(forward.closes, 1)

  async def test_cancelling_while_the_forwarder_closes_closes_it_once(self):
    events = []
    forward = self.Forward(events, hang=True)

    async def run_process(argv, session, **kwargs):
      return taskbridge.Finished(0, "", False)

    async def log_ledger(session):
      events.append("probe")
      return "absent"

    async def forwarder_for(session):
      return forward

    with mock.patch.object(harness, "forwarder_for", forwarder_for), \
        mock.patch.object(harness, "configure", self.configure), \
        mock.patch.object(harness, "log_ledger", log_ledger), \
        mock.patch.object(taskbridge, "Relay", self.Relay), \
        mock.patch.object(taskbridge, "run_process", run_process):
      task = asyncio.create_task(harness.solve(ClosingSession()))
      await asyncio.wait_for(forward.entered.wait(), 5)
      task.cancel()
      with self.assertRaises(asyncio.CancelledError):
        await task
    self.assertEqual(forward.closes, 1)
    self.assertNotIn("probe", events)


class UsageSession(FakeSession):
  """What `Run` needs of a session besides `log`: `usage` and `final_message`."""

  def __init__(self):
    super().__init__()
    self.final_message = ""
    self.reported: list[dict] = []

  async def usage(self, model, **fields):
    self.reported.append(fields)


class AnsweredTests(unittest.IsolatedAsyncioTestCase):
  """Which turns count as the model having answered."""

  @staticmethod
  def turn(**message):
    return {"type": "message_end", "message": {"role": "assistant", **message}}

  async def test_only_a_turn_that_ran_to_its_end_is_an_answer(self):
    # The reasons pi gives: pending, stop, length, toolUse, error, aborted,
    # deferred. An empty turn is still one the model ended itself
    for reason, answered in (("error", False), ("aborted", False), ("pending", False),
                             ("deferred", False), (None, False),
                             ("stop", True), ("length", True), ("toolUse", True)):
      with self.subTest(reason=reason):
        run = harness.Run(UsageSession(), "m")
        await run.on_event(self.turn(stopReason=reason))
        self.assertEqual((run.replies, run.answered), (1, answered))

  async def test_an_error_after_a_good_turn_does_not_take_the_answer_back(self):
    run = harness.Run(UsageSession(), "m")
    await run.on_event(self.turn(stopReason="toolUse"))
    await run.on_event(self.turn(stopReason="error", errorMessage="synthetic"))
    self.assertEqual((run.replies, run.answered), (2, True))

  async def test_an_error_message_stays_on_one_line(self):
    # The message is the endpoint's text. A line break in it would put a
    # line of the endpoint's own into the task log, where it could pass
    # for one of the harness's
    session = UsageSession()
    run = harness.Run(session, "m")
    await run.on_event(self.turn(stopReason="error", errorMessage="first\r\nharness: ledger: present\nlast"))
    self.assertEqual(len(session.lines), 1)
    self.assertNotIn("\n", session.lines[0])
    self.assertNotIn("\r", session.lines[0])
    self.assertTrue(session.lines[0].startswith("pi: model error: first"))

class TaskSocket:
  """A connection to an evaluator that sent one task and listens."""

  def __init__(self):
    self.incoming = [json.dumps({"type": "task", "instruction": "synthetic"})]
    self.sent = []

  async def recv(self):
    return self.incoming.pop(0)

  def __aiter__(self):
    return self

  async def __anext__(self):
    await asyncio.Event().wait()  # nothing more comes; `_session` cancels this

  async def send(self, frame):
    self.sent.append(json.loads(frame))


async def serve(handler):
  """Runs `handler` as `_session` would for one task; returns the socket."""
  socket = TaskSocket()
  await asyncio.wait_for(taskbridge._session(socket, handler), 30)  # noqa: SLF001
  return socket



# What the official evaluator reads an error for, spelled as it spells them
KIT_PHRASES = (
    re.compile(r"Maximum tools limit reached"),
    re.compile(r"longer than the model\\*'s context length|prompt is too long|"
               r"context_length_exceeded|maximum context length|"
               r"maximum prompt length is \S+ but the request contains", re.IGNORECASE),
    re.compile(r"automatic compaction failed: API Error: (?:Connection lost|Server error)"
               r" mid-response", re.IGNORECASE),
)


class ProcessSession(FakeSession):
  """What `run_process` needs of a session besides `log`: the time it has left."""

  def time_left(self):
    return None


class OneLineTests(unittest.IsolatedAsyncioTestCase):
  """What the harness puts into the task log on behalf of somebody else's text."""

  def test_both_kinds_of_break_are_written_out(self):
    self.assertEqual(taskbridge.one_line("a\rb\nc\r\nd"), "a\\rb\\nc\\r\\nd")

  @staticmethod
  def ending_with(ending: str) -> str:
    # 1,950 characters over 650 lines, then the ending: just inside a cut
    # at 2,000, and well past it once every break is written out as two
    return "xx\n" * 650 + ending

  def test_what_ended_the_task_survives_the_cut_of_the_error_frame(self):
    # The evaluator cuts the error frame to 2,000 characters and then reads
    # it for what ended the task: a provider limit, a context overflow.
    # Breaks written out as two characters would push that past the cut
    for ending in ("Maximum tools limit reached", "prompt is too long",
                   "context_length_exceeded"):
      with self.subTest(ending=ending):
        message = self.ending_with(ending)
        self.assertLessEqual(len(message), 2000)
        self.assertNotIn(ending, taskbridge.one_line(message)[:2000])  # the hazard
        kept = taskbridge.one_line(message, keep_length=True)[:2000]
        self.assertIn(ending, kept)
        self.assertNotIn("\n", kept)

  async def test_the_error_frame_reaches_the_evaluator_with_its_end(self):
    ending = "Maximum tools limit reached"

    async def failing(session):
      raise RuntimeError(self.ending_with(ending))

    socket = await serve(failing)
    self.assertEqual([frame["type"] for frame in socket.sent], ["error"])
    message = socket.sent[0]["message"]
    self.assertLessEqual(len(message), 2000)
    self.assertTrue(message.endswith(ending), message[-60:])

  async def test_the_wait_never_runs_past_the_time_kept_for_the_answer(self):
    # On a short task the time kept for the answer shrinks; the probe's
    # wait shrinks with it, so the answer still gets its share
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    left = [None]
    session.time_left = lambda: left[0]
    real_wait_for = asyncio.wait_for
    waits = []

    async def noting(coro, timeout):
      waits.append(timeout)
      return await real_wait_for(coro, timeout)

    with mock.patch.object(harness.asyncio, "wait_for", noting):
      await harness.log_ledger(session)
      left[0] = 10.0
      await harness.log_ledger(session)
      left[0] = 0.5
      await harness.log_ledger(session)
    # Each call waits twice: for the answer, then to write the line down.
    # Both stay inside the time the task has left
    self.assertEqual(waits[0::2], [harness.LEDGER_WAIT_SEC, 10.0 - harness.LEDGER_LOG_SEC, 0.0])
    self.assertEqual(waits[1::2], [harness.LEDGER_LOG_SEC, harness.LEDGER_LOG_SEC, 0.5])
    self.assertEqual(session.lines, ["ledger: present", "ledger: present", "ledger: unknown"])

  async def test_with_no_time_left_the_line_is_not_written(self):
    # The answer has had the task's time. With none left, the line is not
    # even begun: the driver finds no reading and stops for a person
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    session.time_left = lambda: 0.0
    entered, finished = [], []

    async def noting(text):
      entered.append(text)
      session.lines.append(text)
      finished.append(text)

    session.log = noting
    self.assertEqual(await harness.log_ledger(session), "unknown")
    self.assertEqual((entered, finished, session.lines), ([], [], []))

  async def test_a_log_line_that_outlasts_the_time_left_is_cancelled(self):
    # With a little time left, the wait for the line is cut to what is left:
    # the line does not finish, and the caller is not held past the task
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    session.time_left = lambda: 0.05
    entered, finished = [], []

    async def slow(text):
      entered.append(text)
      try:
        await asyncio.sleep(0.5)
      except asyncio.CancelledError:
        finished.append("cancelled")
        raise
      session.lines.append(text)
      finished.append("written")

    session.log = slow
    started = time.monotonic()
    state = await harness.log_ledger(session)
    self.assertEqual(state, "unknown")
    self.assertEqual(entered, ["ledger: unknown"])
    self.assertEqual(finished, ["cancelled"])
    self.assertEqual(session.lines, [])
    self.assertLess(time.monotonic() - started, 0.2)


  def test_flattening_does_not_join_two_lines_into_a_phrase(self):
    # One phrase the evaluator reads for, split over two lines of the agent's
    # stderr, is not that phrase. Written on one line it must not become it:
    # that would change how the evaluator classes the task
    for broken in ("Maximum tools\nlimit reached", "prompt is\ntoo long",
                   "context\n_length_exceeded",
                   "automatic compaction failed: API Error: Server error\nmid-response"):
      with self.subTest(broken=broken):
        written = "x" * 39 + "\n" + broken
        flat = taskbridge.one_line(written, keep_length=True)
        self.assertNotIn("\n", flat)
        for phrase in KIT_PHRASES:
          self.assertIsNone(phrase.search(written))  # it never was the phrase
          self.assertIsNone(phrase.search(flat), flat)

  async def test_the_end_of_the_error_survives_the_cut_with_the_exception_type_in_front(self):
    # The frame is the exception's type, a colon and the message, cut at
    # 2,000 characters. The end is kept exactly where the uncut original ends
    for ending in ("Maximum tools limit reached", "prompt is too long",
                   "context_length_exceeded"):
      for total in (2000, 2001):
        with self.subTest(ending=ending, total=total):
          body = self.ending_with(ending)
          message = "x" * (total - 14 - len(body)) + body  # with "RuntimeError: " in front: `total`
          self.assertEqual(len("RuntimeError: " + message), total)

          async def failing(session, message=message):
            raise RuntimeError(message)

          socket = await serve(failing)
          kept = socket.sent[0]["message"]
          self.assertEqual(len(kept), 2000)
          self.assertEqual(kept, ("RuntimeError: " + taskbridge.one_line(message, keep_length=True))[:2000])
          self.assertEqual(ending in kept, total <= 2000)


  async def test_the_no_answer_error_keeps_both_ends_of_a_full_stderr(self):
    # The frame carries "RuntimeError: " and the harness's own prefix in
    # front of stderr. Kit cuts it at 2,000 characters and reads it for what
    # ended the task: a keyword at either end of a full-length stderr must
    # reach it whole
    for ending in ("Maximum tools limit reached", "prompt is too long",
                   "context_length_exceeded"):
      for total in (2000, 2001):
        for at in ("start", "end"):
          with self.subTest(ending=ending, total=total, at=at):
            pad = "x" * (total - len(ending))
            stderr = ending + pad if at == "start" else pad + ending
            self.assertEqual(len(stderr), total)
            message = harness.no_answer_message(1, stderr)
            self.assertLessEqual(len("RuntimeError: " + message), 2000)

            async def failing(session, message=message):
              raise RuntimeError(message)

            socket = await serve(failing)
            kept = socket.sent[0]["message"]
            self.assertLessEqual(len(kept), 2000)
            self.assertIn(ending, kept)
            self.assertTrue(
                any(phrase.search(kept) for phrase in KIT_PHRASES[:2]), kept
            )

  async def test_the_no_answer_error_keeps_both_ends_of_a_multiline_stderr(self):
    first, last = "Maximum tools limit reached", "prompt is too long"
    stderr = first + "\n" + "x" * 2500 + "\n" + last
    frame = "RuntimeError: " + harness.no_answer_message(1, stderr)
    self.assertLessEqual(len(frame), 2000)
    self.assertTrue(
        frame.startswith(
            "RuntimeError: pi exited with 1 before the model answered: " + first
        ),
        frame[:120],
    )
    self.assertTrue(frame.endswith(last), frame[-60:])

  def test_clip_ends_keeps_the_length_and_both_ends(self):
    text = "head" + "x" * 3000 + "tail"
    clipped = taskbridge.clip_ends(text, 2000)
    self.assertEqual(len(clipped), 2000)
    self.assertTrue(clipped.startswith("head"))
    self.assertTrue(clipped.endswith("tail"))
    self.assertEqual(clipped.count("\t"), 1)
    self.assertEqual(taskbridge.clip_ends("short", 2000), "short")
    self.assertEqual(taskbridge.clip_ends("abcdef", 0), "")
    self.assertEqual(taskbridge.clip_ends("abcdef", 1), "a")

  async def test_an_overlong_stderr_line_keeps_both_its_ends(self):
    ending = "prompt is too long"
    line = "x" * 2400 + ending
    child = f"import sys; sys.stderr.write({line + chr(10)!r})"
    session = ProcessSession()
    quiet = contextlib.redirect_stderr(io.StringIO())
    with quiet:
      done = await asyncio.wait_for(
          taskbridge.run_process(
              [sys.executable, "-c", child], session, log_prefix="pi: "
          ),
          60,
      )
    self.assertEqual((done.code, done.stopped), (0, False))
    self.assertLessEqual(len(done.stderr), 2000)
    self.assertTrue(done.stderr.startswith("x" * 500))
    self.assertTrue(done.stderr.endswith(ending))
    message = harness.no_answer_message(done.code, done.stderr)
    self.assertLessEqual(len("RuntimeError: " + message), 2000)
    self.assertIn(ending, message)
    self.assertEqual(len(session.lines), 1)
    self.assertLessEqual(len(session.lines[0]), 2000)
    self.assertIn(ending, session.lines[0])

  async def test_a_tool_name_cannot_break_into_lines(self):
    # The name is the endpoint's text too
    session = UsageSession()
    run = harness.Run(session, "m")
    await run.on_event({"type": "tool_execution_start",
                        "toolName": "x\rharness: ledger: present", "args": {"path": "y"}})
    self.assertEqual(len(session.lines), 1)
    self.assertNotIn("\r", session.lines[0])
    self.assertIn("\\rharness: ledger: present", session.lines[0])

  async def test_an_exception_without_a_summary_is_sent_on_one_line(self):
    # No summary was written, so what the evaluator gets is the error frame,
    # and it copies that into the task log

    class Socket:
      def __init__(self):
        self.incoming = [json.dumps({"type": "task", "instruction": "synthetic"})]
        self.sent = []

      async def recv(self):
        return self.incoming.pop(0)

      def __aiter__(self):
        return self

      async def __anext__(self):
        await asyncio.Event().wait()  # nothing more comes; `_session` cancels this

      async def send(self, frame):
        self.sent.append(json.loads(frame))

    async def failing(session):
      raise RuntimeError("first\nharness: ledger: present")

    socket = Socket()
    await asyncio.wait_for(taskbridge._session(socket, failing), 30)  # noqa: SLF001
    self.assertEqual([frame["type"] for frame in socket.sent], ["error"])
    self.assertEqual(socket.sent[0]["message"], "RuntimeError: first\tharness: ledger: present")

  async def test_an_exception_after_a_summary_stays_on_one_line(self):
    # `solve` may fail after it wrote a summary; what failed goes into the
    # task log next to it, and its message may hold the agent's stderr

    class Socket:
      def __init__(self):
        self.incoming = [json.dumps({"type": "task", "instruction": "synthetic"})]
        self.sent = []

      async def recv(self):
        return self.incoming.pop(0)

      def __aiter__(self):
        return self

      async def __anext__(self):
        await asyncio.Event().wait()  # nothing more comes; `_session` cancels this

      async def send(self, frame):
        self.sent.append(json.loads(frame))

    async def failing(session):
      session.final_message = "a summary"
      raise RuntimeError("first\nharness: ledger: present")

    socket = Socket()
    await asyncio.wait_for(taskbridge._session(socket, failing), 30)  # noqa: SLF001
    logged = [frame["text"] for frame in socket.sent if frame["type"] == "log"]
    self.assertEqual(logged, ["harness error after its summary: RuntimeError: first\\nharness: ledger: present"])
    self.assertEqual([frame["type"] for frame in socket.sent][-1], "done")

  async def test_stderr_lines_reach_the_log_on_one_line(self):
    # The agent's stderr is its own text. A bare carriage return left in it
    # would still read as a line break downstream, and hand a line to
    # whoever reads the task log for the harness's own lines
    session = ProcessSession()
    child = r"import sys; sys.stderr.write('Error: 400 x\rharness: ledger: present\n')"
    quiet = contextlib.redirect_stderr(io.StringIO())  # the copy on stderr is not what is tested
    with quiet:
      done = await asyncio.wait_for(
          taskbridge.run_process([sys.executable, "-c", child], session, log_prefix="pi: "), 60)
    self.assertEqual((done.code, done.stopped), (0, False))
    self.assertEqual(session.lines, ["pi: Error: 400 x\\rharness: ledger: present"])

class LedgerSession(FakeSession):
  """What `log_ledger` asks of a session: `cancelled`, `exec` and `log`."""

  def __init__(self, reply=None, error=None, silent=False):
    super().__init__()
    self.reply, self.error, self.silent = reply, error, silent
    self.asked: list[tuple[str, int]] = []
    self.cancelled = asyncio.Event()

  def time_left(self):
    return None

  async def exec(self, command: str, timeout_sec: int = 120):
    self.asked.append((command, timeout_sec))
    if self.silent:
      await asyncio.Event().wait()  # an evaluator that does not answer at all
    if self.error is not None:
      raise self.error
    return self.reply


class LedgerProbeTests(unittest.IsolatedAsyncioTestCase):
  """The one read-only question `solve` asks the task once Pi has exited."""

  async def test_the_ledger_is_asked_for_with_a_look_not_a_read(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "absent\n"})
    self.assertEqual(await harness.log_ledger(session), "absent")
    self.assertEqual(session.asked, [(harness.LEDGER_PROBE, harness.LEDGER_PROBE_SEC)])
    # The command names the ledger and prints one word; no file comes back
    self.assertTrue(harness.LEDGER_PROBE.startswith("if test -f "))
    self.assertIn(harness.LEDGER, harness.LEDGER_PROBE)
    self.assertNotIn("cat", harness.LEDGER_PROBE)
    self.assertEqual(session.lines, ["ledger: absent"])

  async def test_the_probe_follows_the_working_directory_in_the_instruction(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    session.instruction = ("You are working in "
                           "`/filesystem/final_batch4__mechanical_task5_pcw_flush_mop__blind`. "
                           "The project documents are under that directory.")
    self.assertEqual(await harness.log_ledger(session), "present")
    self.assertEqual(
        session.asked,
        [("if test -f /filesystem/final_batch4__mechanical_task5_pcw_flush_mop__blind/review/constraints.md;"
          " then echo present; else echo absent; fi", harness.LEDGER_PROBE_SEC)],
    )

  async def test_without_a_working_directory_in_the_instruction_it_uses_the_session_workdir(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "absent\n"})
    session.instruction = "Read note.txt, then reply done."
    self.assertEqual(await harness.log_ledger(session), "absent")
    self.assertEqual(session.asked, [(harness.LEDGER_PROBE, harness.LEDGER_PROBE_SEC)])

  async def test_a_ledger_that_is_there_is_present(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    self.assertEqual(await harness.log_ledger(session), "present")
    self.assertEqual(session.lines, ["ledger: present"])

  async def test_an_answer_that_says_exactly_one_thing_is_believed(self):
    for reply in ({"exit_code": 1, "output": "absent\n"},
                  {"exit_code": 0, "output": ""},
                  {"exit_code": 0, "output": "bash: cd: /gone: No such file\n"},
                  {"exit_code": None, "output": "present\n"},
                  {"exit_code": 0, "output": "present\nabsent\n"},
                  {}):
      with self.subTest(reply=reply):
        session = LedgerSession(reply=reply)
        self.assertEqual(await harness.log_ledger(session), "unknown")
        self.assertEqual(session.lines, ["ledger: unknown"])

  async def test_a_container_that_cannot_be_asked_is_unknown(self):
    for error in (taskbridge.TaskError("the task is over"),
                  taskbridge.Cancelled(), ConnectionError()):
      with self.subTest(error=type(error).__name__):
        session = LedgerSession(error=error)
        self.assertEqual(await harness.log_ledger(session), "unknown")
        self.assertEqual(session.lines, ["ledger: unknown"])

  async def test_a_cancelled_task_is_not_asked(self):
    # The evaluator closes the socket 10 s after cancel: nothing may hold `solve` up
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})
    session.cancelled.set()
    self.assertEqual(await harness.log_ledger(session), "unknown")
    self.assertEqual(session.asked, [])
    self.assertEqual(session.lines, ["ledger: unknown"])

  async def test_a_log_that_is_closed_ends_the_probe_quietly(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "absent\n"})

    async def closed(text):
      raise ConnectionError()

    session.log = closed
    self.assertEqual(await harness.log_ledger(session), "absent")

  def test_the_probe_fits_in_the_time_kept_for_the_answer(self):
    # Pi is stopped `STOP_BEFORE_SEC` before the deadline so its answer arrives;
    # the worst the probe can take must stay inside that margin
    self.assertLess(harness.LEDGER_WAIT_SEC + harness.LEDGER_LOG_SEC, harness.STOP_BEFORE_SEC)
    self.assertLessEqual(harness.LEDGER_PROBE_SEC, harness.LEDGER_WAIT_SEC)

  async def test_a_container_that_never_answers_is_unknown_in_bounded_time(self):
    # `Session.request` waits for the evaluator's frame for as long as the
    # socket is open: the wait for the answer needs a bound of its own
    session = LedgerSession(silent=True)
    waits = mock.patch.multiple(harness, LEDGER_WAIT_SEC=0.05, LEDGER_LOG_SEC=1)
    with waits:
      state = await asyncio.wait_for(harness.log_ledger(session), 5)
    self.assertEqual(state, "unknown")
    self.assertEqual(session.asked, [(harness.LEDGER_PROBE, harness.LEDGER_PROBE_SEC)])
    self.assertEqual(session.lines, ["ledger: unknown"])

  async def test_a_log_that_never_goes_out_does_not_hold_up_the_task(self):
    session = LedgerSession(reply={"exit_code": 0, "output": "present\n"})

    async def stuck(text):
      await asyncio.Event().wait()

    session.log = stuck
    with mock.patch.object(harness, "LEDGER_LOG_SEC", 0.05):
      state = await asyncio.wait_for(harness.log_ledger(session), 5)
    self.assertEqual(state, "present")

  async def test_a_cancel_during_the_probe_goes_on_as_any_cancel(self):
    # The evaluator cancels the task while the probe waits: `solve` must not
    # turn that into `unknown` and carry on; `_session` is waiting for it
    session = LedgerSession(silent=True)
    probe = asyncio.create_task(harness.log_ledger(session))
    await asyncio.sleep(0.01)
    probe.cancel()
    with self.assertRaises(asyncio.CancelledError):
      await probe
    self.assertEqual(session.lines, [])


class LedgerCommandTests(unittest.TestCase):
  """What the probe command itself says, asked of a real shell. The fakes above
  answer from the production constant and so cannot tell its words apart."""

  def setUp(self):
    self.work = pathlib.Path(tempfile.mkdtemp(prefix="engw-ledger-"))
    self.addCleanup(shutil.rmtree, self.work, True)

  def ask(self):
    """Runs the probe as the task container does: `bash -c`, in the workdir."""
    done = subprocess.run(["/bin/bash", "-c", harness.LEDGER_PROBE], cwd=self.work,
                          capture_output=True, text=True, timeout=30)
    return done.returncode, done.stdout.strip()

  def test_with_no_ledger_it_says_absent(self):
    self.assertEqual(self.ask(), (0, "absent"))

  def test_with_the_ledger_there_it_says_present(self):
    ledger = self.work / harness.LEDGER
    ledger.parent.mkdir(parents=True)
    ledger.write_text("synthetic\n", encoding="utf-8")
    self.assertEqual(self.ask(), (0, "present"))

  def test_an_empty_ledger_is_there_all_the_same(self):
    # What it says is nobody's business here: not the probe's, and not the
    # score's either (the ledger sits outside the deliverables)
    ledger = self.work / harness.LEDGER
    ledger.parent.mkdir(parents=True)
    ledger.write_text("", encoding="utf-8")
    self.assertEqual(self.ask(), (0, "present"))

  def test_the_path_the_skill_names_is_the_one_asked_about(self):
    # The skill's own rule 9, written out here: a constant that drifted
    # to another path cannot agree with itself
    ledger = self.work / "review" / "constraints.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("synthetic\n", encoding="utf-8")
    self.assertEqual(self.ask(), (0, "present"))

  def test_a_directory_where_the_ledger_would_be_is_no_ledger(self):
    (self.work / harness.LEDGER).mkdir(parents=True)
    self.assertEqual(self.ask(), (0, "absent"))

  def test_the_command_looks_in_the_instruction_workdir(self):
    taskdir = self.work / "final_batch"
    ledger = taskdir / harness.LEDGER
    ledger.parent.mkdir(parents=True)
    ledger.write_text("synthetic\n", encoding="utf-8")

    class Task:
      instruction = f"You are working in `{taskdir}`. Do the task."

    done = subprocess.run(["/bin/bash", "-c", harness.ledger_probe(Task())], cwd=self.work,
                          capture_output=True, text=True, timeout=30)
    self.assertEqual((done.returncode, done.stdout.strip()), (0, "present"))

  def test_a_ledger_only_in_the_session_root_does_not_count(self):
    taskdir = self.work / "final_batch"
    taskdir.mkdir()
    ledger = self.work / harness.LEDGER
    ledger.parent.mkdir(parents=True)
    ledger.write_text("synthetic\n", encoding="utf-8")

    class Task:
      instruction = f"You are working in `{taskdir}`. Do the task."

    done = subprocess.run(["/bin/bash", "-c", harness.ledger_probe(Task())], cwd=self.work,
                          capture_output=True, text=True, timeout=30)
    self.assertEqual((done.returncode, done.stdout.strip()), (0, "absent"))

  def test_a_ledger_somewhere_else_does_not_count(self):
    elsewhere = self.work / "elsewhere" / pathlib.Path(harness.LEDGER).name
    elsewhere.parent.mkdir()
    elsewhere.write_text("synthetic\n", encoding="utf-8")
    self.assertEqual(self.ask(), (0, "absent"))


if __name__ == "__main__":
  unittest.main()

# Copyright 2026 Google LLC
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

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message. `nudge.ts` asks Pi for one more model request when a turn ends with
neither a tool call nor text; `TASK_NUDGE` is the most reminders one task gets,
and unset turns them off. With the review skill on, `solve` asks the task
container once, read-only, whether the skill's ledger is there, in a task whose
model answered. What it finds is logged as `ledger: present` / `absent` /
`unknown`, a line nothing else in the task log starts with.
For the OpenAI-compatible provider, Pi reaches the endpoint through
`forwarder`, which reads each answer whole and rebuilds a tool call the
endpoint dropped (`repair`); `TASK_REPAIR=0` turns the forwarder off.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

import forwarder
import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
CATALOG_TIMEOUT_SEC = 30
# Pi settings: retry failed requests up to 8 times with exponential backoff
# from 2 s to 60 s (~4 minutes total, versus Pi's 14 s default), set a 1-hour
# HTTP idle timeout so long max-effort thinking is not cut off at 5 minutes,
# and keep `streaming` cache warming so Pi refreshes Claude's prompt cache
# during long commands.
SETTINGS = {
    "defaultProjectTrust": "never",
    "quietStartup": True,
    "cacheWarming": "streaming",
    "retry": {"maxRetries": 8, "baseDelayMs": 2000, "maxAgentDelayMs": 60000},
    "httpIdleTimeoutMs": 3_600_000,
}
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. When you are done, reply with a short summary of"
    " what you delivered and where."
)
TIME_NOTE = (
    " You have about {minutes} minutes in all; leave time to finish the"
    " deliverables."
)
# `-ns` below turns off discovered and configured skills; an explicit `--skill`
# still loads. The review skill travels with the submission.
SKILL = HERE / "skills" / "eng-review"
# The skill writes its ledger here (its rule 9). Once a task is over, `solve`
# looks for it: a `test -f` that prints one word and reads nothing of the file.
LEDGER = "review/constraints.md"
LEDGER_PROBE = f"if test -f {shlex.quote(LEDGER)}; then echo present; else echo absent; fi"
LEDGER_PROBE_SEC = 15  # the container's own bound on the command
# Ours: an evaluator that does not answer at all must not hold up `solve`
LEDGER_WAIT_SEC = 20
# The ways a Pi turn can end that mean the model produced something. A turn
# that errored or was aborted produced nothing, whatever reason Pi gives.
ANSWERED_STOP = ("stop", "length", "toolUse")
LEDGER_LOG_SEC = 5


def review_on() -> bool:
  """Returns whether the review skill is loaded: `ENG_REVIEW=0` turns it off."""
  return os.environ.get("ENG_REVIEW", "1") != "0"


def note(session: taskbridge.Session) -> str:
  """Returns the text appended to Pi's system prompt for a task.

  Pi is stopped `STOP_BEFORE_SEC` before the deadline, so the prompt note
  reports the remaining time available before that cutoff.

  Args:
    session: Active task session.

  Returns:
    `NOTE` for the task's workdir, plus `TIME_NOTE` when the task has a limit.
  """
  left = session.time_left()
  text = NOTE.format(workdir=session.workdir)
  if left is None:
    return text
  return text + TIME_NOTE.format(minutes=int(left // 60))


def provider(base_url: str | None = None) -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Args:
    base_url: Where an OpenAI-compatible endpoint is reached, such as the
      forwarder's URL; the endpoint's own when None.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": base_url or os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
    base_url: str | None = None,
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.
    base_url: Where Pi reaches an OpenAI-compatible endpoint: the
      forwarder's URL, or None for the endpoint's own.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider(base_url)
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL}]
    models.write_text(json.dumps({"providers": {name: config}}))
  (agent_dir / "settings.json").write_text(json.dumps(SETTINGS))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class _TaskLog:
  """Hands the forwarder's lines to the task log, from whichever thread
  writes them.

  Each line is queued on the event loop. The summary is queued before `solve`
  returns, and the loop writes it out before it resumes whoever awaits `solve`.
  """

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.loop = asyncio.get_running_loop()

  def __call__(self, line: str) -> None:
    writing = self.session.log(line)
    try:
      asyncio.run_coroutine_threadsafe(writing, self.loop)
    except RuntimeError:  # the loop is closed: the task is over
      writing.close()


async def forwarder_for(
    session: taskbridge.Session,
) -> forwarder.Forwarder | None:
  """Starts the forwarder between Pi and an OpenAI-compatible endpoint.

  There is none for Claude and Gemini, which use their native APIs, and
  none when `TASK_REPAIR` turns it off. One that cannot start is reported
  and done without: Pi then connects to the endpoint itself.

  Args:
    session: Active task session.

  Returns:
    The forwarder, which `solve` closes, or None.
  """
  if not forwarder.enabled() or provider()[0] != "model":
    return None
  try:
    return forwarder.Forwarder(
        _TaskLog(session),
        os.environ["MODEL_BASE_URL"],
        SETTINGS["httpIdleTimeoutMs"] // 1000,
    )
  except Exception as e:  # noqa: BLE001 - only the class name is reported
    await session.log(
        f"forward: not started ({type(e).__name__}); "
        "pi connects to the endpoint itself"
    )
    return None


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0
    # A turn that errored or was aborted is reported like any other; in it
    # the model produced nothing
    self.answered = False
    self.nudges = 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      # Once answered, answered: an error or an abort after a good turn
      # does not take that back
      self.answered = self.answered or message.get("stopReason") in ANSWERED_STOP
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        # Kept on one line: the message is the endpoint's text, and a line
        # break in it would put a line of the endpoint's own into the log
        error = taskbridge.one_line(str(message.get("errorMessage")))
        await self.session.log(f"pi: model error: {error}")
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          # The name is the endpoint's text too; the arguments are JSON, which
          # has no line break of its own
          f"pi: {taskbridge.one_line(str(event.get('toolName')))}"
          f" {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")
    elif kind == "entry_appended" and (event.get("entry") or {}).get(
        "customType"
    ) == "nudge":
      self.nudges += 1
      await self.session.log(f"pi: nudge {self.nudges}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


async def log_ledger(session: taskbridge.Session) -> str:
  """Logs whether the review ledger is there once a task is over and its model has answered.

  Asks the task container one read-only question: is `LEDGER` there, relative
  to the working directory the agent's tools resolve paths against. Nothing of
  the file is read. A cancelled task is not asked. An answer that is neither
  `present` nor `absent`, or that does not come within `LEDGER_WAIT_SEC`, gives
  `unknown`; whatever goes wrong here is written down and left there, and the
  task goes on to its own answer. Neither wait runs past the time kept for
  that answer; with none of it left, the line is not written at all.

  Args:
    session: The task's session, after Pi has exited.

  Returns:
    `present`, `absent`, or `unknown`.
  """
  state = "unknown"
  try:
    if not session.cancelled.is_set():
      # Not past the task's own deadline either: on a short task the time
      # kept for the answer shrinks, and the wait has to fit in what is left
      left = session.time_left()
      wait = LEDGER_WAIT_SEC if left is None else max(0.0, min(LEDGER_WAIT_SEC, left - LEDGER_LOG_SEC))
      result = await asyncio.wait_for(
          session.exec(LEDGER_PROBE, timeout_sec=LEDGER_PROBE_SEC), wait
      )
      said = str(result.get("output") or "").split()
      if result.get("exit_code") == 0 and said in (["present"], ["absent"]):
        state = said[0]
  except Exception:  # noqa: BLE001 - not known either way; the task goes on
    pass
  # The line waits for what is left after the answer. With nothing left it
  # is not written: the driver then finds no reading and stops for a person
  left = session.time_left()
  log_wait = LEDGER_LOG_SEC if left is None else max(0.0, min(LEDGER_LOG_SEC, left))
  try:
    await asyncio.wait_for(session.log(f"ledger: {state}"), log_wait)
  except Exception:  # noqa: BLE001 - a closed session has nowhere to log
    pass
  return state


def no_answer_message(code: int, stderr: str) -> str:
  """Returns the error message for Pi exiting before the model answered.

  The evaluator puts the exception's type in front of this message and cuts
  the whole frame at 2,000 characters. Kit reads the whole frame for what
  ended the task, which may be written at either end of stderr: flatten it
  first, then keep both its start and its end within the room left after
  the prefix.

  Args:
    code: Pi's exit code.
    stderr: The tail of Pi's stderr, as `run_process` captured it.

  Returns:
    The message to raise, at most 2,000 characters once the evaluator puts
    "RuntimeError: " in front.
  """
  head = f"pi exited with {code} before the model answered:"
  room = 2000 - len("RuntimeError: ") - len(head) - 1
  flat = taskbridge.one_line(stderr, keep_length=True)
  return f"{head} {taskbridge.clip_ends(flat, room)}"


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input. For the OpenAI-compatible provider, Pi reaches the endpoint
  through `forwarder` instead of `MODEL_BASE_URL`.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  forward = await forwarder_for(session)
  try:
    with tempfile.TemporaryDirectory(
        prefix="pi-",
        dir=os.environ.get("HOME") or None,
        ignore_cleanup_errors=True,
    ) as scratch:
      agent_dir, work = (
          pathlib.Path(scratch) / "agent",
          pathlib.Path(scratch) / "work",
      )
      agent_dir.mkdir()
      work.mkdir()
      async with taskbridge.Relay(session) as relay:
        env = relay.env()
        env.update(
            PI_CODING_AGENT_DIR=str(agent_dir),
            PI_OFFLINE="1",
            PI_SKIP_VERSION_CHECK="1",
            PI_TELEMETRY="0",
            NODE_NO_WARNINGS="1",
            TASK_WORKDIR=session.workdir,
            TASK_NUDGE=os.environ.get("TASK_NUDGE", ""),
            TASK_NUDGE_ECHO=os.environ.get("TASK_NUDGE_ECHO", ""),
        )
        base = forward.url if forward else None
        name, model = await asyncio.to_thread(
            configure, agent_dir, relay, session, env, base
        )
        argv = [
            PI,
            "--print",
            "--mode",
            "json",
            "--no-session",
            "-nc",
            "-ns",
            "-np",
            "-na",
        ]
        if review_on():
            argv += ["--skill", str(SKILL)]
        argv += [
            "-e",
            str(HERE / "task-tools.ts"),
            "--provider",
            name,
            "--model",
            model,
            "--thinking",
            THINKING,
            "--append-system-prompt",
            note(session),
        ]
        run = Run(session, model)
        done = await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=run.on_line,
            stdin=session.instruction.encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: ",
        )
        # Pi is over. Close the forwarder before any end-of-task probe: a
        # request still in flight during the probe would be counted in the
        # skill arm and not in the baseline arm.
        if forward:
          closing, forward = forward, None
          await closing.close()
      # Only a task whose model answered is asked. The leaderboard reads a
      # start that failed before any model output off there being no tool
      # call in the trajectory; the probe must not be that call.
      if review_on() and run.answered:
        await log_ledger(session)
  finally:
    if forward:
      await forward.close()
  if not run.replies:
    # The tail is Pi's stderr. The evaluator copies what is sent into the
    # task log, and a line of it must not pass for one of the harness's own
    raise RuntimeError(no_answer_message(done.code, done.stderr))
  return session.final_message or "(pi stopped without a final message)"

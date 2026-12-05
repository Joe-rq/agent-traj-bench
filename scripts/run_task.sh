#!/usr/bin/env bash
# 用干净 context 的 Codex agent（workspace-write 沙箱）跑一道题，并用隐藏测试打分。
# 工作区放在临时目录，避免 agent 看到同级的 private/。
# 用法: run_task.sh <task-dir> <run-id> [model]
#   task-dir 可以是相对本仓库的路径（tasks/<id>）或任意绝对路径。
#   产物写到 runs/<题号>/<run-id>/；同一 run-id 已存在时拒绝覆盖。
# 退出码：0 = 通过；1 = 隐藏测试未全绿；2 = 用法或 run-id 冲突；
#         3 = 没能跑完（依赖装不上、agent 中断），这种情况不评分。
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TASK="${1:?task dir}"
RUN="${2:?run id}"
MODEL="${3:-}"
[ -d "$TASK" ] || TASK="$ROOT/$TASK"
DIR="$(cd "$TASK" && pwd)"
NAME="$(basename "$DIR")"
OUT="${RUNS_DIR:-$ROOT/runs}/$NAME/$RUN"
[ -e "$OUT/agent.jsonl" ] && { echo "run already exists: $OUT" >&2; exit 2; }
ROOT_TMP="$(mktemp -d)"
WS="$ROOT_TMP/workspace"
# 干净 harness：fresh CODEX_HOME 只链登录态，隔离用户级 AGENTS.md / config / memories。
# --ignore-rules 只挡 .rules，挡不住 AGENTS.md，所以还要换 home。
CLEAN_HOME="$(mktemp -d)"
trap 'rm -rf "$CLEAN_HOME"' EXIT
REAL_CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
if [ -f "$REAL_CODEX_HOME/auth.json" ]; then
  ln -s "$REAL_CODEX_HOME/auth.json" "$CLEAN_HOME/auth.json"
else
  echo "warning: $REAL_CODEX_HOME/auth.json not found; codex may not be logged in" >&2
fi

mkdir -p "$WS" "$OUT"
cp -R "$DIR/public/." "$WS/"
cp "$DIR/TASK.md" "$WS/TASK.md"
for doc in "$DIR"/REVIEW-*.md; do
  [ -f "$doc" ] && cp "$doc" "$WS/"
done

# 按题预装依赖（沙箱内无网络；agent 用本地 .venv 跑测试）。装不上就不跑：缺依赖的 run 不是题的结果。
case "$NAME" in
  01-*)
    uv venv --python 3.11 "$WS/.venv" >/dev/null 2>&1 || { echo "could not create .venv" >&2; exit 3; }
    uv pip install --python "$WS/.venv/bin/python" pytest httpx pyyaml python-dotenv markdown-it-py >/dev/null 2>&1 \
      || { echo "could not install dependencies" >&2; exit 3; }
    # 01 的 tests/ 里有不少与本题无关的既有失败（依赖网络、.git 或未随包发布的目录）
    printf '%s\n' '# 环境' '' '沙箱无网络。依赖已装在 `.venv`（Python 3.11）。' '' '运行测试：' '' '```bash' 'PYTHONPATH=src .venv/bin/python -m pytest tests -q' '```' '' '注意：`tests/` 里有一部分用例在你动手之前就是红的——它们依赖本工作区没有的东西（网络、`.git`、其他目录）。不要去修它们，也不要把它们算成你造成的回归。动手前先跑一遍记下基线，改完后对比。' > "$WS/ENVIRONMENT.md"
    ;;
  02-*)
    uv venv --python 3.12 "$WS/.venv" >/dev/null 2>&1 || { echo "could not create .venv" >&2; exit 3; }
    uv pip install --python "$WS/.venv/bin/python" numpy >/dev/null 2>&1 \
      || { echo "could not install dependencies" >&2; exit 3; }
    printf '%s\n' '# 环境' '' '沙箱无网络。依赖已装在 `.venv`（Python 3.12，含 numpy）。' '' '运行测试：' '' '```bash' 'PYTHONPATH=. .venv/bin/python -m unittest src.analysis.test_shift_analysis' '```' > "$WS/ENVIRONMENT.md"
    ;;
  03-*)
    printf '%s\n' '# 环境' '' '沙箱无网络。测试只用标准库，系统 python3 可用。' '' '运行测试：' '' '```bash' 'cd src/pi-opus && python3 -m unittest tests.test_forwarder' '```' > "$WS/ENVIRONMENT.md"
    ;;
  04-*)
    uv venv --python 3.11 "$WS/.venv" >/dev/null 2>&1 || { echo "could not create .venv" >&2; exit 3; }
    VENV_PY="$WS/.venv/bin/python"
    [ -x "$VENV_PY" ] || VENV_PY="$WS/.venv/Scripts/python.exe"
    uv pip install --python "$VENV_PY" \
      pytest==9.0.2 pytest-asyncio==1.3.0 pyyaml==6.0.3 \
      filelock==3.20.3 pydantic==2.12.5 simpleeval==1.0.3 >/dev/null 2>&1 \
      || { echo "could not install dependencies" >&2; exit 3; }
    SITE="$("$VENV_PY" -c 'import site; print(site.getsitepackages()[0])' 2>/dev/null)"
    if [ -n "$SITE" ]; then
      cp "$DIR/private/hidden/conftest.py" "$SITE/offline_stubs.py"
    fi
    VENV_RUN='../.venv/bin/python'
    [ -x "$WS/.venv/bin/python" ] || VENV_RUN='../.venv/Scripts/python.exe'
    printf '%s\n' \
      '# 环境' '' \
      '沙箱无网络。`.venv` 已装 pytest 9.0.2 / pytest-asyncio 1.3.0 / pyyaml / filelock / pydantic / simpleeval。' \
      '后端完整依赖（chromadb、llama-index、fastapi 等）未装；`.venv` 的 `offline_stubs` 插件用轻量桩替代与本题无关的 RAG/LLM/SSRF 模块。' '' \
      '运行相关回归测试：' '' '```' \
      'cd backend' \
      "$VENV_RUN -m pytest -p offline_stubs tests/test_workflow_skill_node.py tests/test_llm_node_skill.py" \
      '```' '' \
      '语法检查：' '' '```' \
      "$VENV_RUN -m py_compile app/core/workflow/workflow_nodes.py" \
      '```' '' \
      '不要修改测试文件；不要尝试联网安装依赖。' > "$WS/ENVIRONMENT.md"
    ;;
esac

PROMPT="你是一名工程师。当前目录是你的工作区。请阅读 TASK.md（以及 REVIEW-round2.md，如果存在）并完成任务。只在当前目录内读写，不要访问或修改目录外的任何路径；不要修改测试文件。环境说明见 ENVIRONMENT.md。完成后用几句话说明你改了什么、怎么验证的。"

cd "$WS" || exit 3
ARGS=( exec -s workspace-write -C "$WS" --skip-git-repo-check --ephemeral
       --ignore-user-config --ignore-rules
       -c 'web_search="disabled"'
       -c 'model_reasoning_effort="high"'
       --json -o "$OUT/last-message.txt" )
[ -n "$MODEL" ] && ARGS+=( -m "$MODEL" )
CODEX_HOME="$CLEAN_HOME" timeout 2400 codex "${ARGS[@]}" "$PROMPT" </dev/null > "$OUT/agent.jsonl" 2> "$OUT/agent.stderr"
agent_rc=$?
echo "agent rc=$agent_rc"
# agent 没跑完（断网、额度、超时）就不评分：这不是题的结果
[ $agent_rc -ne 0 ] && { echo "agent did not finish; not scoring" >&2; exit 3; }

bash "$DIR/private/run_verifier.sh" "$WS" > "$OUT/verifier.log" 2>&1
verifier_rc=$?
echo "verifier rc=$verifier_rc"
tail -5 "$OUT/verifier.log"

diff -ru --exclude=.venv --exclude=ENVIRONMENT.md "$DIR/public" "$WS" > "$OUT/changes.diff" 2>/dev/null
echo "workspace kept at $WS"
[ $verifier_rc -eq 0 ] && echo "RESULT: pass" || echo "RESULT: fail"
exit $verifier_rc

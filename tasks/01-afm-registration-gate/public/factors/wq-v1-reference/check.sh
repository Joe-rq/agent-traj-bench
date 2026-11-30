#!/usr/bin/env bash
# WQ V1 结果档案检查器
# 用法：check.sh [--release] <要检查的档案.md> [更多档案.md...]
#
# 默认：验证四类结果记录的结构、固定 scope、主指标和跨字段语义。
# --release：在默认检查之上，只放行可进入 factors/ 的 recognized_factor。
# 退出码：0=机器闸通过；1=档案违规；2=检查器或输入错误。
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NEG="$HERE/negatives.md"
release=0

if [ "${1:-}" = "--release" ]; then
  release=1
  shift
fi

if [ $# -lt 1 ]; then
  echo "用法：$(basename "$0") [--release] <要检查的档案.md> [更多档案.md...]" >&2
  exit 2
fi
if [ ! -f "$NEG" ]; then
  echo "找不到 $NEG" >&2
  exit 2
fi
for f in "$@"; do
  if [ ! -f "$f" ] || [ ! -r "$f" ]; then
    echo "检查不了：$f 不是可读的普通文件。" >&2
    exit 2
  fi
  # 全文 CR 拒（与 dossier.parse 同规则：CRLF/CR-only/正文孤立 CR 都不收）
  if LC_ALL=C grep -q "$(printf '\r')" -- "$f"; then
    echo "✗ $f 含 CR（先归一为 LF 再过闸）" >&2
    exit 2
  fi
done

fence() {
  awk -v tag="$1" '$0=="```"tag{f=1;next} /^```$/{f=0} f' "$NEG" \
    | grep -v '^[[:space:]]*$' | grep -v '^[[:space:]]*#'
}

PATTERNS="$(fence PATTERNS)"
CHECKS="$(fence CHECKLIST)"
if [ -z "$PATTERNS" ]; then
  echo "negatives.md 的 PATTERNS 段是空的——没有护栏可查。" >&2
  exit 2
fi

fails=0
pattern_total=0
while IFS=$'\t' read -r pat note; do
  [ -z "${pat:-}" ] && continue
  pattern_total=$((pattern_total + 1))
  # LC_ALL=C 钉死 locale：glibc UTF-8 下 [[:alnum:]] 会匹配多字节字符，护栏静默变松
  hits="$(LC_ALL=C grep -nEH -e "$pat" -- "$@")"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    fails=$((fails + 1))
    printf '✗ 字面闸：%s　%s\n' "$pat" "${note:-}"
    printf '%s\n' "$hits" | sed 's/^/    /' | head -5
  elif [ "$rc" -ne 1 ]; then
    echo "第 $pattern_total 条模式无法执行：$pat" >&2
    exit 2
  fi
done <<< "$PATTERNS"

frontmatter() {
  awk '
    NR == 1 {
      if ($0 != "---") exit 2
      inside = 1
      next
    }
    inside && $0 == "---" {
      closed = 1
      exit
    }
    inside { print }
    END { if (!closed) exit 3 }
  ' "$1"
}

body() {
  awk '
    NR == 1 {
      if ($0 != "---") exit 2
      inside = 1
      next
    }
    inside && $0 == "---" {
      closed = 1
      inside = 0
      next
    }
    closed { print }
    END { if (!closed) exit 3 }
  ' "$1"
}

meta_count() {
  printf '%s\n' "$1" | awk -v key="$2" 'index($0, key ":") == 1 { n++ } END { print n + 0 }'
}

meta_value() {
  printf '%s\n' "$1" | awk -v key="$2" '
    index($0, key ":") == 1 {
      sub("^" key ":[[:space:]]*", "")
      sub(/[[:space:]]+$/, "")
      print
    }
  '
}

expect_value() {
  actual="$1"
  expected="$2"
  label="$3"
  if [ "$actual" != "$expected" ]; then
    echo "  ✗ $label 必须是 '$expected'，实际是 '${actual:-<空>}'"
    file_fails=$((file_fails + 1))
  fi
}

require_concrete() {
  actual="$1"
  label="$2"
  # 大小写归一：None/NULL/Unknown 与 none/null/unknown 同判（与 dossier._is_concrete 对齐）
  case "$(printf '%s' "$actual" | tr '[:upper:]' '[:lower:]')" in
    ""|none|null|n/a|na|unknown|todo|tbd|fixme|on|yes|off|no|true|false|".inf"|".nan"|"~"|"<"*">"|*"待补"*|*"待定"*)
      echo "  ✗ $label 必须是稳定、非占位的值"
      file_fails=$((file_fails + 1))
      ;;
  esac
}

# 判定卡 frontmatter 只收平面裸标量（key: value，冒号后恰好一个 ASCII 空格）：
# 键顶格驼蛇；值不以结构指示符/引号开头、不含制表符、不含「: 」与「 #」——
# 这是在 bash 与 PyYAML 两个解析器之间划定的共同子集，越界即拒（两边同规则）
flat_scalar_check() {
  printf '%s\n' "$1" | awk '
    # tab 检查在空行跳过之前：仅含 TAB 的"空行"也是 tab 违规（与 Python 同拒）
    index($0, "\t") {
      print "  ✗ frontmatter 不允许制表符：" $0
      exit
    }
    /^[[:space:]]*$/ { next }
    !/^[A-Za-z_][A-Za-z0-9_]*: / {
      print "  ✗ frontmatter 行必须是「key: value」（键顶格、冒号后恰好一个空格）：" $0
      exit
    }
    /^[A-Za-z_][A-Za-z0-9_]*: [][{}&*!|>?"#@`%,:-]/ || /^[A-Za-z_][A-Za-z0-9_]*: '"'"'/ {
      print "  ✗ frontmatter 值不得以结构指示符/引号/注释符开头：" $0
      exit
    }
    {
      v = substr($0, index($0, ": ") + 2)
      if (v == "") { print "  ✗ frontmatter 值为空（键存在但无值）：" $0; exit }
      if (index(v, ": ")) { print "  ✗ frontmatter 值内不允许「: 」：" $0; exit }
      if (index(v, " #")) { print "  ✗ frontmatter 值内不允许行内注释：" $0; exit }
      if (v ~ /^ / || v ~ /[ \t]$/) { print "  ✗ frontmatter 值不允许首尾空白：" $0; exit }
    }
  '
}

# 任意键重复（YAML 会静默覆盖后值）——不只查必填键
dup_key_check() {
  printf '%s\n' "$1" | awk -F': ' '
    /^[A-Za-z_][A-Za-z0-9_]*: / {
      if (seen[$1]++) { print $1; exit }
    }
  '
}

# RFC3339 日历语义（外形正则之后）：月日时分秒与 offset 的数值域都真实存在
# ——2026-02-31T25:61:61Z 这种「形状对、日历假」的时间不许过闸
rfc3339_calendar_ok() {
  printf '%s\n' "$1" | awk '
    {
      t = $0
      y = substr(t,1,4)+0; mo = substr(t,6,2)+0; d = substr(t,9,2)+0
      h = substr(t,12,2)+0; mi = substr(t,15,2)+0; s = substr(t,18,2)+0
      if (y < 1) exit 1
      if (mo < 1 || mo > 12) exit 1
      split("31 28 31 30 31 30 31 31 30 31 30 31", dm, " ")
      if (y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)) dm[2] = 29
      if (d < 1 || d > dm[mo]) exit 1
      if (h > 23 || mi > 59 || s > 59) exit 1
      off = substr(t, 20)
      if (off != "Z") {
        oh = substr(off, 2, 2)+0; om = substr(off, 5, 2)+0
        if (oh > 23 || om > 59) exit 1
        # offset 归一 UTC 越出年份边界（年 1/年 9999 之外不可表示）
        if (y == 9999 && mo == 12 && d == 31 && substr(off, 1, 1) == "-") {
          total = h*3600 + mi*60 + s + oh*3600 + om*60
          if (total >= 86400) exit 1
        }
        if (y == 1 && mo == 1 && d == 1 && substr(off, 1, 1) == "+") {
          total = h*3600 + mi*60 + s - (oh*3600 + om*60)
          if (total < 0) exit 1
        }
      }
      exit 0
    }
  '
}

required_fields="schema_version record_id outcome_class counts_as_success primary_metric region universe delay ready_to_submit active human_confirmation evidence_origin simulation_status check_status correlation_status audit_status research_denominator decision_effect plan_id grant_id attempt_id wq_alpha_id raw_observation_ref operational_evidence evidence_captured_at candidate_source"
required_headings="
## 一句话结论
## 假设与经济逻辑
## 表达式与数据
## 不可变计划与授权
## WQ 原始观测与指标
## Check、稳健性与相关性
## 分类依据与决策影响
## 人工确认与状态历史
## 来源链"

seen_records="|"
seen_attempts="|"
seen_alphas="|"

for f in "$@"; do
  echo
  echo "检查：$f"
  file_fails=0
  meta="$(frontmatter "$f")"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "  ✗ 文件必须以一对 --- 包住的 YAML 判定卡开头"
    fails=$((fails + 1))
    continue
  fi

  # 平面标量文法：畸形 YAML（junk: [ 等）不许从 bash 闸漏过（与 dossier.parse 同拒）
  scalar_bad="$(flat_scalar_check "$meta")"
  if [ -n "$scalar_bad" ]; then
    echo "$scalar_bad"
    fails=$((fails + 1))
    continue
  fi
  dup_key="$(dup_key_check "$meta")"
  if [ -n "$dup_key" ]; then
    echo "  ✗ 字段 $dup_key 出现多次（重复键）"
    fails=$((fails + 1))
    continue
  fi

  for key in $required_fields; do
    count="$(meta_count "$meta" "$key")"
    if [ "$count" -ne 1 ]; then
      echo "  ✗ 字段 $key 必须恰好出现一次，实际 $count 次"
      file_fails=$((file_fails + 1))
    elif [ -z "$(meta_value "$meta" "$key")" ]; then
      echo "  ✗ 字段 $key 不能为空"
      file_fails=$((file_fails + 1))
    fi
  done

  schema_version="$(meta_value "$meta" schema_version)"
  record_id="$(meta_value "$meta" record_id)"
  outcome_class="$(meta_value "$meta" outcome_class)"
  counts_as_success="$(meta_value "$meta" counts_as_success)"
  primary_metric="$(meta_value "$meta" primary_metric)"
  region="$(meta_value "$meta" region)"
  universe="$(meta_value "$meta" universe)"
  delay="$(meta_value "$meta" delay)"
  ready_to_submit="$(meta_value "$meta" ready_to_submit)"
  active="$(meta_value "$meta" active)"
  human_confirmation="$(meta_value "$meta" human_confirmation)"
  evidence_origin="$(meta_value "$meta" evidence_origin)"
  simulation_status="$(meta_value "$meta" simulation_status)"
  check_status="$(meta_value "$meta" check_status)"
  correlation_status="$(meta_value "$meta" correlation_status)"
  audit_status="$(meta_value "$meta" audit_status)"
  research_denominator="$(meta_value "$meta" research_denominator)"
  decision_effect="$(meta_value "$meta" decision_effect)"
  plan_id="$(meta_value "$meta" plan_id)"
  grant_id="$(meta_value "$meta" grant_id)"
  attempt_id="$(meta_value "$meta" attempt_id)"
  wq_alpha_id="$(meta_value "$meta" wq_alpha_id)"
  raw_observation_ref="$(meta_value "$meta" raw_observation_ref)"
  operational_evidence="$(meta_value "$meta" operational_evidence)"
  evidence_captured_at="$(meta_value "$meta" evidence_captured_at)"
  candidate_source="$(meta_value "$meta" candidate_source)"

  expect_value "$schema_version" "wq-factor-dossier/v1" "schema_version"
  expect_value "$primary_metric" "ready_to_submit" "primary_metric"
  expect_value "$region" "USA" "region"
  expect_value "$universe" "TOP3000" "universe"
  expect_value "$delay" "1" "delay"

  if ! grep -Eq '^wqv1-[a-z0-9][a-z0-9._-]*$' <<< "$record_id"; then
    echo "  ✗ record_id 必须匹配 wqv1-[a-z0-9._-]+"
    file_fails=$((file_fails + 1))
  fi
  if ! grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(Z|[+-][0-9]{2}:[0-9]{2})$' <<< "$evidence_captured_at"; then
    echo "  ✗ evidence_captured_at 必须是带时区的 RFC3339 秒级时间"
    file_fails=$((file_fails + 1))
  elif ! rfc3339_calendar_ok "$evidence_captured_at"; then
    echo "  ✗ evidence_captured_at 不是真实存在的日历时间（月日/时分秒/offset 越界）"
    file_fails=$((file_fails + 1))
  fi
  # WQ 远端标识字符域（与台账写入口、dossier.py 同一条正则；首字符字母——
  # 数字开头会被 YAML 数字强转，同卡两个身份；占位词另由 require_concrete 拦）
  if ! grep -Eq '^[A-Za-z0-9_-]{1,64}$' <<< "$wq_alpha_id"; then
    echo "  ✗ wq_alpha_id 必须匹配 ^[A-Za-z0-9_-]{1,64}\$（空串/空白/非法字符都拒）"
    file_fails=$((file_fails + 1))
  fi
  case "$counts_as_success" in true|false) ;; *) echo "  ✗ counts_as_success 只能是 true/false"; file_fails=$((file_fails + 1));; esac
  case "$ready_to_submit" in true|false) ;; *) echo "  ✗ ready_to_submit 只能是 true/false"; file_fails=$((file_fails + 1));; esac
  case "$active" in true|false) ;; *) echo "  ✗ active 只能是 true/false"; file_fails=$((file_fails + 1));; esac
  case "$outcome_class" in pending|recognized_factor|effective_negative|no_value|operational_error) ;;
    *) echo "  ✗ outcome_class 不是四类合法值之一"; file_fails=$((file_fails + 1));;
  esac
  case "$check_status" in passed|failed|not_run) ;; *) echo "  ✗ check_status 只能是 passed/failed/not_run"; file_fails=$((file_fails + 1));; esac
  case "$correlation_status" in passed|failed|not_run) ;; *) echo "  ✗ correlation_status 只能是 passed/failed/not_run"; file_fails=$((file_fails + 1));; esac
  case "$simulation_status" in completed|not_completed) ;; *) echo "  ✗ simulation_status 只能是 completed/not_completed"; file_fails=$((file_fails + 1));; esac
  case "$audit_status" in passed|failed|not_run) ;; *) echo "  ✗ audit_status 只能是 passed/failed/not_run"; file_fails=$((file_fails + 1));; esac
  case "$candidate_source" in replay|generated) ;; *) echo "  ✗ candidate_source 只能是 replay/generated"; file_fails=$((file_fails + 1));; esac

  require_concrete "$plan_id" plan_id
  require_concrete "$grant_id" grant_id
  require_concrete "$attempt_id" attempt_id
  # 会变值的数字形态（YAML 强转后与原文不同：012345→5349 八进制、0x1A、1_000、1e5）
  # 与 Python 的漂移比对同拒；纯十进制（12345）无漂移，放行
  for idf in plan_id grant_id attempt_id raw_observation_ref confirmation_ref confirmed_alpha_id confirmed_evidence_ref wq_alpha_id decision_effect operational_evidence; do
    idv="$(meta_value "$meta" "$idf")"
    if grep -Eq '^(0[0-9xXoObB].*|[0-9][0-9_]*_.*|[0-9]+\.[0-9_]*([eE][+-]?[0-9]+)?.*|\.[0-9_]+([eE][+-]?[0-9]+)?.*|[+-][0-9].*|[0-9]+:[0-9]{1,2}(:[0-9]{1,2}(\.[0-9]*)?|\.[0-9]+)?)$' <<< "$idv"; then
      echo "  ✗ $idf 是会变值的数字形态（YAML 强转身份漂移）"
      file_fails=$((file_fails + 1))
    fi
    # 时间形态：yaml 解析成 datetime 后归一——bash 读原文、系统读归一值，两个身份
    if grep -Eq '^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}([Tt ]|[0-9:]|$)' <<< "$idv"; then
      echo "  ✗ $idf 是时间形态（YAML 时间强转身份漂移）"
      file_fails=$((file_fails + 1))
    fi
  done

  case "$seen_records" in *"|$record_id|"*) echo "  ✗ 重复 record_id"; file_fails=$((file_fails + 1));; esac
  case "$seen_attempts" in *"|$attempt_id|"*) echo "  ✗ 重复 attempt_id"; file_fails=$((file_fails + 1));; esac
  seen_records="$seen_records$record_id|"
  seen_attempts="$seen_attempts$attempt_id|"
  if [ "$outcome_class" = recognized_factor ]; then
    case "$seen_alphas" in *"|$wq_alpha_id|"*) echo "  ✗ 重复认可 Alpha"; file_fails=$((file_fails + 1));; esac
    seen_alphas="$seen_alphas$wq_alpha_id|"
  fi

  if [ "$active" = "true" ] && [ "$outcome_class" != "recognized_factor" ]; then
    echo "  ✗ active: true 只能属于 recognized_factor，且不改变主指标"
    file_fails=$((file_fails + 1))
  fi

  # replay 是管道验证，不计为新挖出的因子（2026-09-05 维护者口头拍板）
  if [ "$candidate_source" = "replay" ] && [ "$counts_as_success" = "true" ]; then
    echo "  ✗ replay 记录 counts_as_success 必须为 false"
    file_fails=$((file_fails + 1))
  fi

  case "$outcome_class" in
    pending)
      expect_value "$counts_as_success" "false" "pending.counts_as_success"
      expect_value "$ready_to_submit" "false" "pending.ready_to_submit"
      expect_value "$active" "false" "pending.active"
      expect_value "$human_confirmation" "not_confirmed" "pending.human_confirmation"
      expect_value "$evidence_origin" "wq_brain" "pending.evidence_origin"
      expect_value "$simulation_status" "completed" "pending.simulation_status"
      expect_value "$check_status" "passed" "pending.check_status"
      expect_value "$correlation_status" "passed" "pending.correlation_status"
      expect_value "$audit_status" "passed" "pending.audit_status"
      expect_value "$research_denominator" "included" "pending.research_denominator"
      expect_value "$decision_effect" "await_platform_confirmation" "pending.decision_effect"
      expect_value "$operational_evidence" "none" "pending.operational_evidence"
      require_concrete "$wq_alpha_id" wq_alpha_id
      require_concrete "$raw_observation_ref" raw_observation_ref
      ;;
    recognized_factor)
      # 计成果口径按候选来源分：generated 确认即计 true；replay 是管道验证回放，
      # 确认照走但恒 false（与 dossier.py 的 replay 豁免同规则）
      if [ "$candidate_source" = "replay" ]; then
        expect_value "$counts_as_success" "false" "recognized_factor(replay).counts_as_success"
      else
        expect_value "$counts_as_success" "true" "recognized_factor.counts_as_success"
      fi
      expect_value "$ready_to_submit" "true" "recognized_factor.ready_to_submit"
      expect_value "$human_confirmation" "confirmed" "recognized_factor.human_confirmation"
      expect_value "$evidence_origin" "wq_brain" "recognized_factor.evidence_origin"
      expect_value "$simulation_status" "completed" "recognized_factor.simulation_status"
      expect_value "$check_status" "passed" "recognized_factor.check_status"
      expect_value "$correlation_status" "passed" "recognized_factor.correlation_status"
      expect_value "$audit_status" "passed" "recognized_factor.audit_status"
      expect_value "$research_denominator" "included" "recognized_factor.research_denominator"
      expect_value "$decision_effect" "promote_to_factors" "recognized_factor.decision_effect"
      expect_value "$operational_evidence" "none" "recognized_factor.operational_evidence"
      require_concrete "$wq_alpha_id" wq_alpha_id
      require_concrete "$raw_observation_ref" raw_observation_ref
      for key in confirmation_ref confirmed_alpha_id confirmed_evidence_ref; do
        if [ "$(meta_count "$meta" "$key")" -ne 1 ]; then
          echo "  ✗ 认可必须有唯一 $key"
          file_fails=$((file_fails + 1))
        fi
        require_concrete "$(meta_value "$meta" "$key")" "$key"
      done
      expect_value "$(meta_value "$meta" confirmed_alpha_id)" "$wq_alpha_id" "确认的 Alpha ID"
      expect_value "$(meta_value "$meta" confirmed_evidence_ref)" "$raw_observation_ref" "确认的证据版本"
      ;;
    effective_negative)
      expect_value "$counts_as_success" "false" "effective_negative.counts_as_success"
      expect_value "$ready_to_submit" "false" "effective_negative.ready_to_submit"
      expect_value "$active" "false" "effective_negative.active"
      expect_value "$human_confirmation" "not_confirmed" "effective_negative.human_confirmation"
      expect_value "$evidence_origin" "wq_brain" "effective_negative.evidence_origin"
      expect_value "$simulation_status" "completed" "effective_negative.simulation_status"
      expect_value "$audit_status" "passed" "effective_negative.audit_status"
      expect_value "$research_denominator" "included" "effective_negative.research_denominator"
      expect_value "$operational_evidence" "none" "effective_negative.operational_evidence"
      require_concrete "$decision_effect" decision_effect
      if [ "$decision_effect" = "promote_to_factors" ]; then
        echo "  ✗ effective_negative 不能使用 promote_to_factors"
        file_fails=$((file_fails + 1))
      fi
      require_concrete "$wq_alpha_id" wq_alpha_id
      require_concrete "$raw_observation_ref" raw_observation_ref
      ;;
    no_value)
      expect_value "$counts_as_success" "false" "no_value.counts_as_success"
      expect_value "$ready_to_submit" "false" "no_value.ready_to_submit"
      expect_value "$active" "false" "no_value.active"
      expect_value "$human_confirmation" "not_confirmed" "no_value.human_confirmation"
      expect_value "$evidence_origin" "wq_brain" "no_value.evidence_origin"
      expect_value "$simulation_status" "completed" "no_value.simulation_status"
      expect_value "$audit_status" "passed" "no_value.audit_status"
      expect_value "$research_denominator" "included" "no_value.research_denominator"
      expect_value "$decision_effect" "none" "no_value.decision_effect"
      expect_value "$operational_evidence" "none" "no_value.operational_evidence"
      require_concrete "$wq_alpha_id" wq_alpha_id
      require_concrete "$raw_observation_ref" raw_observation_ref
      ;;
    operational_error)
      expect_value "$counts_as_success" "false" "operational_error.counts_as_success"
      expect_value "$ready_to_submit" "false" "operational_error.ready_to_submit"
      expect_value "$active" "false" "operational_error.active"
      expect_value "$human_confirmation" "not_confirmed" "operational_error.human_confirmation"
      expect_value "$research_denominator" "excluded" "operational_error.research_denominator"
      expect_value "$decision_effect" "none" "operational_error.decision_effect"
      expect_value "$audit_status" "passed" "operational_error.audit_status"
      case "$evidence_origin" in wq_brain|local_executor) ;;
        *) echo "  ✗ operational_error.evidence_origin 只能是 wq_brain/local_executor"; file_fails=$((file_fails + 1));;
      esac
      require_concrete "$operational_evidence" operational_evidence
      ;;
  esac

  # 正文九块只在判定卡之后的正文里找（标题塞进 frontmatter 不算），
  # 且代码围栏与 HTML 注释里的标题不算证据块——与 dossier.py 同规则
  body_text="$(body "$f" | awk '
    # 围栏状态机（与 dossier.py 同规则）：≤3 空格缩进、``` 或 ~~~，
    # 关闭围栏必须同字符且长度不短于起始。
    # 不用 match() 三参数（gawk 专有）——RSTART/RLENGTH 便携取围栏串
    {
      if (match($0, /^ {0,3}(`{3,}|~{3,})/)) {
        tok = substr($0, RSTART, RLENGTH)
        sub(/^ +/, "", tok)
        c = substr(tok, 1, 1); n = length(tok)
        if (!fenced) { fenced = 1; fence_ch = c; fence_len = n; next }
        # 关闭必须「纯围栏符」：```python 带 info string 是围栏内容不是关闭符
        if (c == fence_ch && n >= fence_len) {
          rest = $0
          sub(/^ {0,3}(`{3,}|~{3,})/, "", rest)
          if (rest ~ /^[ \t]*$/) fenced = 0
          next
        }
        next
      }
      if (fenced) next
      if (/<!--/) commented = 1
      if (!commented) print
      if (commented && /-->/) commented = 0
    }
  ')"
  while IFS= read -r heading; do
    [ -z "$heading" ] && continue
    if ! grep -Fxq -- "$heading" <<< "$body_text"; then
      echo "  ✗ 缺少固定正文块：$heading"
      file_fails=$((file_fails + 1))
    fi
  done <<< "$required_headings"

  if [ "$release" -eq 1 ] && [ "$outcome_class" != "recognized_factor" ]; then
    echo "  ✗ 发布门只放行 recognized_factor；当前为 ${outcome_class:-<空>}"
    file_fails=$((file_fails + 1))
  fi
  if [ "$release" -eq 1 ] && [ "$candidate_source" = "replay" ]; then
    echo "  ✗ 发布门拒绝 replay 记录进入 factors/（回放是管道验证，不是新因子）"
    file_fails=$((file_fails + 1))
  fi

  if [ "$file_fails" -eq 0 ]; then
    if [ "$release" -eq 1 ]; then
      echo "  ✓ 机器发布闸通过：可进入人工清单；这不授权 Submit"
    else
      echo "  ✓ 四类结构闸通过：outcome_class=$outcome_class"
    fi
  else
    fails=$((fails + file_fails))
  fi
done

echo
if [ -n "$CHECKS" ]; then
  echo "人工核对清单（机器不判，逐条确认）："
  printf '%s\n' "$CHECKS" | sed 's/^/  □ /'
  echo
fi

if [ "$fails" -gt 0 ]; then
  echo "不通过：发现 $fails 项机器可判违规（含命中的字面护栏）。"
  exit 1
fi

echo "通过：$pattern_total 条字面护栏、字段与分类条件均未触发。"
echo "这里只验记录格式，不证明引用真实存在、用户确实确认或证据仍新鲜；生产发布还需证据核验。"
echo "人工清单仍必须完成；通过本脚本不授权 simulation、Check 或 Submit。"
exit 0

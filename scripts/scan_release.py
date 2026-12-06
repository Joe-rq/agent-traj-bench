#!/usr/bin/env python3
"""发布前扫描：本机路径、非示例邮箱、疑似密钥。有命中即非零退出。

只报告文件、行号和规则名，不打印命中的内容。

用法: uv run --no-project python scripts/scan_release.py [path ...]
      缺省扫描本仓库（跳过 .git、runs、.venv）。
"""
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP = {".git", "runs", ".venv", "__pycache__"}
# 示例域名：测试夹具里的假地址
EXAMPLE_DOMAINS = {
    "example.com", "example.org", "example.net", "example.invalid",
    "test.com", "localhost",
}
# 明确占位符：04 的公开配置默认值，不是个人邮箱
# vendored compiler-sfc 的公开 MIT 署名，不是用户隐私
PLACEHOLDER_EMAILS = {"admin@mail.com", "feross@feross.org"}
RULES = {
    # 写死的本机绝对路径会带出用户名
    "local-path": re.compile(r"/(?:Users|home)/[A-Za-z0-9_.-]+"),
    # 真实邮箱；示例域名除外
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "secret": re.compile(
        r"(?:sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}"
        r"|gho_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|hf_[A-Za-z0-9]{30,}|glpat-[A-Za-z0-9_-]{20,}"
        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,})"
    ),
}
# URL 里的 user:pass@host 不是邮箱
URL_USERINFO = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s/'\"]*@")


def files_under(path):
  if path.is_file():
    yield path
    return
  for p in sorted(path.rglob("*")):
    if any(part in SKIP for part in p.parts):
      continue
    if p.is_file() and not p.is_symlink():
      yield p


def fragments(p, text):
  """逐行产出扫描单元。JSONL 先解码：否则转义后的 `\\n@decorator` 会连成假邮箱。"""
  if p.suffix != ".jsonl":
    yield from text.splitlines()
    return
  for line in text.splitlines():
    try:
      obj = json.loads(line)
    except ValueError:
      yield line
      continue
    stack = [obj]
    while stack:
      value = stack.pop()
      if isinstance(value, str):
        yield from value.splitlines()
      elif isinstance(value, dict):
        stack.extend(value.values())
      elif isinstance(value, list):
        stack.extend(value)


def scan(paths):
  hits = scanned = skipped = 0
  for path in paths:
    for p in files_under(path):
      try:
        text = p.read_text(encoding="utf-8")
      except (UnicodeDecodeError, OSError):
        skipped += 1
        print(f"skipped (not UTF-8 text): {p}")
        continue
      scanned += 1
      for no, line in enumerate(fragments(p, text), 1):
        for name, rule in RULES.items():
          found = rule.search(URL_USERINFO.sub("", line) if name == "email" else line)
          if name == "email" and found and (
              found.group(0).split("@")[-1].lower() in EXAMPLE_DOMAINS
              or found.group(0).lower() in PLACEHOLDER_EMAILS
          ):
            found = None
          if found:
            hits += 1
            print(f"{p}:{no}: {name}")
  print(f"scanned {scanned} text files, skipped {skipped}, {hits} hit(s)")
  return 1 if hits else 0


if __name__ == "__main__":
  sys.exit(scan([pathlib.Path(a) for a in sys.argv[1:]] or [ROOT]))

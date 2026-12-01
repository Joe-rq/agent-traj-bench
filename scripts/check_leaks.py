#!/usr/bin/env python3
"""检查一道题的 public/ 是否混入了答案侧材料。

结构性泄漏一律失败：`.git`、`private/`、`hidden/`、`oracle*.patch`、`run_verifier.sh`。
文本里出现“隐藏测试 / 参考解 / 修复提交”等字样只报警告，不判失败（项目文档可能合法提到）。

用法: python3 scripts/check_leaks.py tasks/<task>
退出码: 0 干净；1 有结构性泄漏；2 参数或目录错误。
"""
import pathlib
import sys

FORBIDDEN_DIRS = {".git", "private", "hidden"}
FORBIDDEN_NAMES = {"oracle.patch", "run_verifier.sh"}
TEXT_MARKERS = ("oracle.patch", "run_verifier.sh", "private/hidden", "隐藏测试", "参考解", "修复提交")
MAX_SCAN_BYTES = 2 * 1024 * 1024


def is_forbidden_file(name: str) -> bool:
    return name in FORBIDDEN_NAMES or name.startswith("oracle") and name.endswith(".patch")


def looks_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法: check_leaks.py <task-dir>", file=sys.stderr)
        return 2
    task = pathlib.Path(argv[1]).resolve()
    public = task / "public"
    if not public.is_dir():
        print(f"✗ {task}: 没有 public/", file=sys.stderr)
        return 2

    errors, warnings = [], []
    for path in sorted(public.rglob("*")):
        rel = path.relative_to(public)
        if any(part in FORBIDDEN_DIRS for part in rel.parts):
            errors.append(f"禁止的目录/路径: public/{rel}")
            continue
        if path.is_file() and is_forbidden_file(path.name):
            errors.append(f"禁止的文件: public/{rel}")
            continue
        if path.is_symlink():
            target = path.resolve()
            if task / "private" in target.parents or task not in target.parents:
                errors.append(f"可疑软链: public/{rel} -> {target}")
            continue
        if not path.is_file() or path.stat().st_size > MAX_SCAN_BYTES:
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            warnings.append(f"读不了 public/{rel}: {exc}")
            continue
        if looks_binary(data):
            continue
        text = data.decode("utf-8", errors="ignore")
        hits = [m for m in TEXT_MARKERS if m in text]
        if hits:
            warnings.append(f"文本含可疑词 {hits}: public/{rel}")

    for line in warnings:
        print(f"⚠️  {line}")
    if errors:
        for line in errors:
            print(f"✗ {line}")
        print(f"✗ {task.name}: public/ 有 {len(errors)} 处结构性泄漏")
        return 1
    print(f"✓ {task.name}: public/ 无结构性泄漏" + (f"（{len(warnings)} 条警告）" if warnings else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

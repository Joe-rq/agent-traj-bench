#!/usr/bin/env python3
"""给一道题算内容指纹，防止题面/快照/判据改了之后旧验证记录仍然生效。

覆盖: TASK.md · public/ · private/hidden/ · private/oracle.patch · private/run_verifier.sh
     · meta.json 里驱动评分的 verifier.expect / test_paths / cheat_path
口径: 相对路径 + 文件字节，按路径排序后逐个喂进 SHA-256；排除缓存与 .git。

用法:
  python3 scripts/task_fingerprint.py tasks/<task>           打印指纹
  python3 scripts/task_fingerprint.py tasks/<task> --write   写进 meta.json 的 fingerprint 字段
"""
import hashlib
import json
import pathlib
import sys

COVERS = [
    "TASK.md",
    "public/",
    "private/hidden/",
    "private/oracle.patch",
    "private/run_verifier.sh",
    "meta.json#verifier.(expect|test_paths|cheat_path)",
]
SCORING_META_KEYS = ("expect", "test_paths", "cheat_path")
EXCLUDE_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def files(task):
    for rel in ("TASK.md", "private/oracle.patch", "private/run_verifier.sh"):
        path = task / rel
        if path.is_file():
            yield path.relative_to(task), path
    for root in (task / "public", task / "private" / "hidden"):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(task)
            if any(part in EXCLUDE_DIRS for part in rel.parts):
                continue
            if path.is_file() and path.suffix not in EXCLUDE_SUFFIXES and not path.is_symlink():
                yield rel, path


def fingerprint(task: pathlib.Path) -> str:
    digest = hashlib.sha256()
    items = sorted(files(task), key=lambda item: item[0].as_posix())
    if not items:
        raise ValueError(f"没有可指纹的文件: {task}")
    for rel, path in items:
        digest.update(rel.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    meta_path = task / "meta.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            meta = {}
        verifier = meta.get("verifier", {}) if isinstance(meta, dict) else {}
        payload = {key: verifier.get(key) for key in SCORING_META_KEYS}
        digest.update(b"meta.json#verifier\0")
        digest.update(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or (len(argv) == 3 and argv[2] != "--write"):
        print("用法: task_fingerprint.py <task-dir> [--write]", file=sys.stderr)
        return 2
    task = pathlib.Path(argv[1]).resolve()
    if not task.is_dir():
        print(f"✗ 不是目录: {task}", file=sys.stderr)
        return 2
    value = fingerprint(task)
    if len(argv) == 2:
        print(value)
        return 0
    meta_path = task / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    meta["fingerprint"] = {"algorithm": "sha256", "value": value, "covers": COVERS}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {meta_path}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

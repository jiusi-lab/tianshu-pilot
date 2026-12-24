#!/usr/bin/env python3
"""Mechanically enforced documentation hygiene checks for tianshu-pilot (CI gate)."""

from __future__ import annotations

import ast
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC_DOCS = [
    "SKILL.md",
    "README.md",
    "README.zh-CN.md",
    "QUICKSTART_TRIAL.md",
    "BENCHMARKS.md",
    "references/anti-false-green-qa-spec.md",
    "references/cross-os-driver-matrix.md",
    "references/cli-and-capabilities-ref.md",
]

# Legacy pre-rebase internal version markers that must not reappear in v1.0.0 docs
STALE_VERSION_RE = re.compile(r"\bv(?:1\.[45]|2\.\d+(?:\.\d+)?|3\.\d+(?:\.\d+)?|4\.\d+(?:\.\d+)?)\b")
# Internal/private patterns that must never leak into the public OSS repo docs
INTERNAL_LEAK_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|\d{7,11}@qq\.com|192\.168\.\d+\.\d+)")
LOCAL_REF_RE = re.compile(
    r"(?:scripts|examples|references|docs|templates|desktop)/[A-Za-z0-9_./\-]+\.(?:py|sh|md|json|html|png|gif|yml)"
)


def _extract_night_shift_actions(mcp_path: pathlib.Path) -> list[str]:
    tree = ast.parse(mcp_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
            if "name" in keys and "inputSchema" in keys:
                kv = dict(zip(keys, node.values))
                name_node = kv["name"]
                if isinstance(name_node, ast.Constant) and name_node.value == "omni_night_shift":
                    schema = ast.literal_eval(kv["inputSchema"])
                    return list(schema["properties"]["action"]["enum"])
    raise AssertionError("omni_night_shift tool schema not found in omni_mcp_server.py")


class TestDocsHygiene(unittest.TestCase):
    def test_no_stale_versions_or_internal_leaks(self) -> None:
        violations = []
        for rel in PUBLIC_DOCS:
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing documented file: {rel}")
            txt = p.read_text(encoding="utf-8")
            for idx, line in enumerate(txt.splitlines(), 1):
                for m in STALE_VERSION_RE.finditer(line):
                    # Allow explicit third-party references (e.g., Tailwind CSS v4) — regex only matches v1.4/1.5/2.x/3.x/4.x
                    violations.append(f"{rel}:{idx} stale version '{m.group(0)}'")
                for m in INTERNAL_LEAK_RE.finditer(line):
                    violations.append(f"{rel}:{idx} internal token '{m.group(0)}'")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_all_local_doc_references_exist(self) -> None:
        missing = []
        for rel in PUBLIC_DOCS:
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for ref in sorted(set(LOCAL_REF_RE.findall(txt))):
                if not (REPO_ROOT / ref).exists():
                    missing.append(f"{rel} -> {ref}")
        self.assertEqual(missing, [], "Broken local file references:\n" + "\n".join(missing))

    def test_skill_md_stays_compact(self) -> None:
        size_bytes = (REPO_ROOT / "SKILL.md").stat().st_size
        self.assertLessEqual(
            size_bytes,
            14 * 1024,
            f"SKILL.md exceeded 14 KB context budget ({size_bytes} B); move details to references/",
        )

    def test_readme_night_shift_enums_match_mcp_schema(self) -> None:
        real_actions = _extract_night_shift_actions(REPO_ROOT / "scripts" / "omni_mcp_server.py")
        for rel in ("README.md", "README.zh-CN.md"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            missing = [act for act in real_actions if act not in txt]
            self.assertEqual(missing, [], f"{rel} missing omni_night_shift enum(s): {missing}")


if __name__ == "__main__":
    unittest.main()

"""Automated public-repository hygiene gate: zero internal URLs, paths, or legacy domain leaks."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Patterns that must NEVER appear anywhere in the public repository.
FORBIDDEN_PATTERNS = [
    re.compile(r"targethunter\.(?:ru|dev|io)", re.I),
    re.compile(r"markhunter", re.I),
    re.compile(r"mark-dev", re.I),
    re.compile(r"mark_ai", re.I),
    re.compile(r"/dev/th/", re.I),
    re.compile(r"answer_checker", re.I),
    re.compile(r"checker\.check\.check"),
    re.compile(r"vibe-api\.", re.I),
]

SKIP_DIRS = {".git", "__pycache__", ".venv", "openspec"}
TEXT_SUFFIXES = {".py", ".toml", ".yaml", ".yml", ".json", ".md", ".sh", ".js", ".css", ".html", ".xml", ""}


class TestRepoHygiene(unittest.TestCase):
    def test_no_internal_urls_paths_or_domain_leaks(self):
        offenders: list[str] = []
        for path in ROOT.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if rel == Path("tests/test_repo_hygiene.py"):
                continue
            if path.suffix not in TEXT_SUFFIXES:
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(content.splitlines(), 1):
                for pat in FORBIDDEN_PATTERNS:
                    if pat.search(line):
                        offenders.append(f"{rel}:{lineno}: matched {pat.pattern}")
        self.assertEqual(offenders, [], "Public repo hygiene check failed:\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()

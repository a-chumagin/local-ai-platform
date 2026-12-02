"""Repository files as Git sees them, for the tree-walk tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def repo_files() -> list[Path]:
    """Tracked files plus new files not ignored by .gitignore.

    New files count so that a secret is caught before its first commit;
    ignored files (.env, .env.keys, .venv) are not part of the repository.
    """
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    paths = (ROOT / p for p in out.decode().split("\0") if p)
    return sorted(p for p in paths if p.is_file())


def is_git_ignored(rel_path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", rel_path], cwd=ROOT, check=False
    )
    return result.returncode == 0


def read_text(path: Path) -> str | None:
    """File text, or None for a binary file."""
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")

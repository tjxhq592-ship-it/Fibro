"""Reject missing/decreasing/invalid SemVer increments relative to the actual base."""
from __future__ import annotations

import re
import subprocess
import sys

from scripts.dev_release import ROOT, VERSION_RE, release_info


def check_transition(previous: str, current: str, paths: list[str]) -> None:
    if not all(re.fullmatch(VERSION_RE, value) for value in (previous, current)):
        raise ValueError("Invalid version format")
    old = tuple(map(int, previous.split(".")))
    new = tuple(map(int, current.split(".")))
    user_code = any(
        p == "main.py" or p.startswith(("app/", "assets/")) and p != "app/__init__.py"
        for p in paths
    )
    if old == new:
        if user_code:
            raise ValueError("App change requires a version increment and changelog")
        return
    a, b, c = old
    if new not in {(a, b, c + 1), (a, b + 1, 0), (a + 1, 0, 0)}:
        raise ValueError("Expected exactly one PATCH, MINOR or MAJOR increment")
    # Major changes still require explicit independent owner authorization.


def main(base: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        raise ValueError("Invalid base SHA")
    prior = subprocess.check_output(
        ["git", "show", f"{base}:app/__init__.py"], cwd=ROOT, text=True, encoding="utf-8"
    )
    versions = re.findall(r'^__version__ = "([^"]+)"$', prior, re.M)
    if len(versions) != 1:
        raise ValueError("Base version unknown")
    current, _ = release_info()
    paths = subprocess.check_output(
        ["git", "diff", "--name-only", "-z", base, "HEAD"], cwd=ROOT, text=True, encoding="utf-8"
    ).split("\0")
    check_transition(versions[0], current, paths)
    print(f"Verified version transition: {versions[0]} -> {current}")


if __name__ == "__main__":
    main(sys.argv[1])

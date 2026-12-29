#!/usr/bin/env python3
"""Materialize the pinned comparison corpus outside the source tree."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def git(path, *args):
    env = dict(os.environ, GIT_LFS_SKIP_SMUDGE="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(["git", "-C", str(path), *args], env=env, text=True).strip()


def sync(line):
    repo, commit = line.split()
    dest = args.directory / repo.split("/")[1]
    if not dest.exists():
        dest.mkdir(parents=True)
        git(dest, "init", "-q")
        git(dest, "remote", "add", "origin", f"https://github.com/{repo}.git")
    if not (dest / ".git").exists():
        raise RuntimeError(f"refusing to replace {dest}")
    if not git(dest, "rev-list", "-1", "--all"):
        git(dest, "fetch", "-q", "--depth=1", "origin", commit)
        git(dest, "checkout", "-q", "--detach", commit)
    if git(dest, "rev-parse", "HEAD") != commit or git(dest, "status", "--porcelain"):
        raise RuntimeError(f"unexpected revision or local changes at {dest}")
    print(repo, commit, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--directory", type=Path, default=ROOT / ".cache" / "refs")
    args = p.parse_args()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(sync, (ROOT / "references.lock").read_text().splitlines()))

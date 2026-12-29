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
    p.add_argument("--only", action="append", help="materialize only this OWNER/REPO")
    args = p.parse_args()
    lines = (ROOT / "references.lock").read_text().splitlines()
    if args.only:
        unknown = set(args.only) - {line.split()[0] for line in lines}
        if unknown:
            p.error("unknown references " + ", ".join(sorted(unknown)))
        lines = [line for line in lines if line.split()[0] in args.only]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(sync, lines))

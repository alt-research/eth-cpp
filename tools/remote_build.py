#!/usr/bin/env python3
"""Build the tracked working tree in an isolated, incremental SSH workspace."""
import argparse
import inspect
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import zipfile


def remote():
    # Sent to the SSH host as Python source. Only standard library imports.
    import atexit
    import fcntl
    import io
    import json
    import os
    from pathlib import Path
    import re
    import socket
    import subprocess
    import sys
    import zipfile

    args = json.loads(sys.argv[1])
    base = Path(args["workspace_root"]).expanduser()
    if not base.is_absolute():
        sys.exit("Expected an absolute remote workspace root")
    root = base / args["name"]
    marker = root / ".eth-cpp-tracked"
    if not root.exists():
        root.mkdir(parents=True, mode=0o700)
        marker.write_text("[]")
    if root.is_symlink() or marker.is_symlink() or not marker.is_file():
        sys.exit(f"Refusing unmanaged workspace {root}")
    lock = marker.open("r+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    # Keep the lock through private server shutdown, even on an exception.
    atexit.register(lock.close)
    root = root.resolve()
    src, build = root / "src", root / "build"
    if src.is_symlink() or build.is_symlink():
        sys.exit("Workspace directories must not be symlinks")
    src.mkdir(exist_ok=True)
    archive = zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read()))
    files, previous = set(archive.namelist()), set(json.load(lock))
    for name in files | previous:
        if (src / name).resolve() != src / name or Path(name).is_absolute():
            sys.exit(f"Unsafe source path {name}")
    if "CMakeLists.txt" not in files:
        sys.exit("Missing root CMakeLists.txt")
    for name in previous - files:
        stale = src / name
        stale.unlink(missing_ok=True)
        for parent in stale.parents:
            if parent == src or not parent.is_dir() or any(parent.iterdir()):
                break
            parent.rmdir()
    changed = 0
    updated = previous - files
    for name in files:
        dest = src / name
        data = archive.read(name)
        if not dest.is_file() or dest.read_bytes() != data:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            updated.add(name)
            changed += 1
        mode = 0o755 if archive.getinfo(name).external_attr >> 16 & 0o111 else 0o644
        if dest.stat().st_mode & 0o777 != mode:
            dest.chmod(mode)
    for key, paths in (("PATH", args["bin_dir"]), ("LD_LIBRARY_PATH", args["lib_dir"])):
        if paths:
            prefix = [os.path.expanduser(p) for p in paths]
            os.environ[key] = os.pathsep.join(prefix + ([os.environ[key]] if os.getenv(key) else []))
    # Older sccache releases can restore an object without its depfile.
    # Ninja then records zero dependencies and ignores later header edits.
    # Invalidate only the affected tracked sources in this private copy.
    if (build / ".ninja_deps").exists() and any(
            Path(name).suffix in {".h", ".hpp", ".inc", ".inl", ".tpp"} for name in updated):
        deps = subprocess.check_output(["ninja", "-t", "deps"], cwd=build, text=True)
        for line in deps.splitlines():
            match = re.fullmatch(r"CMakeFiles/[^/]+\.dir/(.+\.(?:cpp|cc|c))\.o: #deps 0, .*", line)
            if match and match[1] in files:
                print(f"Refreshing {match[1]} after missing Ninja dependencies", flush=True)
                (src / match[1]).touch()
    lock.seek(0)
    json.dump(sorted(files), lock)
    lock.truncate()
    lock.flush()
    print(f"{root}  {changed} updated, {len(previous - files)} removed", flush=True)

    if args["sccache_mib"]:
        # Keep the compiler cache alongside the stable source and build paths.
        # Use a private server for the duration of this workspace's lock.
        for key, name in (("SCCACHE_DIR", "sccache"), ("TMPDIR", "tmp"),
                          ("XDG_CACHE_HOME", "cache")):
            directory = root / name
            if directory.is_symlink():
                sys.exit(f"Refusing symlinked cache directory {directory}")
            directory.mkdir(mode=0o700, exist_ok=True)
            os.environ[key] = str(directory)
        os.environ["SCCACHE_CACHE_SIZE"] = f"{args['sccache_mib']}M"
        os.environ.pop("SCCACHE_SERVER_UDS", None)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            os.environ["SCCACHE_SERVER_PORT"] = str(listener.getsockname()[1])
        subprocess.run(["sccache", "--start-server"], check=True)
        atexit.register(subprocess.run, ["sccache", "--stop-server"])
    config = ["cmake", "-S", src, "-B", build, "-G", "Ninja", "-DETHCPP_SCCACHE=ON"]
    config.append(f"-DETHCPP_ARCHIVE_REVISION={args['revision']}")
    if args["deps"]:
        deps = Path(args["deps"]).expanduser().resolve(strict=True)
        sources = sorted(p for p in deps.glob("*-src") if p.is_dir())
        if not sources:
            sys.exit(f"No FetchContent source directories under {deps}")
        for path in sources:
            config.append(f"-DFETCHCONTENT_SOURCE_DIR_{path.name[:-4].upper()}={path}")
    for definition in args["define"]:
        key, value = definition.split("=", 1)
        config.append(f"-D{key}={os.path.expanduser(value)}")
    subprocess.run(config, check=True)
    target = ["--target", *args["target"]] if args["target"] else []
    jobs = ["--parallel", str(args["jobs"])]
    subprocess.run(["cmake", "--build", build, *jobs, *target], check=True)
    if args["test"] is not None:
        subprocess.run(["ctest", "--test-dir", build, *jobs, "--output-on-failure",
                        "--no-tests=error", "-R", args["test"]], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH host or alias")
    parser.add_argument("--name", default="dev", help="workspace name under the remote workspace root")
    parser.add_argument("--workspace-root", default="~/.cache/eth-cpp-build",
                        help="parent directory on the remote host (default: %(default)s)")
    parser.add_argument("--sccache-mib", type=int, metavar="N",
                        help="use a private N MiB compiler cache in the remote workspace")
    parser.add_argument("-j", "--jobs", type=int, default=6)
    parser.add_argument("-D", "--define", action="append", default=[], metavar="NAME=VALUE")
    parser.add_argument("--bin-dir", action="append", default=[], help="prepend remote PATH")
    parser.add_argument("--lib-dir", action="append", default=[], help="prepend remote LD_LIBRARY_PATH")
    parser.add_argument("--deps", help="remote prepopulated FetchContent directory containing *-src trees")
    parser.add_argument("--target", action="append", default=[], help="CMake target (repeatable)")
    parser.add_argument("--test", nargs="?", const=".", metavar="REGEX", help="run CTest after building")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.name) or args.jobs < 1:
        parser.error("expected a workspace name and a positive job count")
    if args.host.startswith("-") or any("=" not in d for d in args.define):
        parser.error("expected an SSH host and NAME=VALUE definitions")
    if args.sccache_mib is not None and args.sccache_mib < 1:
        parser.error("--sccache-mib must be positive")
    root = Path(__file__).resolve().parents[1]
    # Send only the parent revision, never Git metadata. Working-tree edits
    # share their local checkout's base, like a local incremental build.
    args.revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, text=True).strip()[:8]
    names = subprocess.check_output(["git", "ls-files", "--cached", "-z"], cwd=root)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
        for raw in names.split(b"\0"):
            name = os.fsdecode(raw)
            path = root / name
            if not name or not path.exists():
                continue
            if path.resolve() != path or not path.is_file():
                parser.error(f"expected a regular tracked file at {name}")
            archive.write(path, name)
    command = shlex.join(["python3", "-c", inspect.getsource(remote) + "\nremote()", json.dumps(vars(args))])
    return subprocess.run(["ssh", "-T", args.host, command], input=buf.getvalue()).returncode


if __name__ == "__main__":
    raise SystemExit(main())

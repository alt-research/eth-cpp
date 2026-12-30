"""Read-only pinned Geth source and local Go module archives for comparison tools."""
import os
from pathlib import Path
import subprocess

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]


def add_geth_args(parser):
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    gopath = Path(os.environ.get("GOPATH", str(Path.home() / "go")).split(os.pathsep)[0])
    parser.add_argument("--modcache", type=Path, default=os.environ.get("GOMODCACHE", gopath / "pkg/mod"),
                        help="local Go module cache containing cache/download")
    parser.add_argument("--build-cache", type=Path, help="reuse compiled Go objects in this directory")


def isolated_geth(repo, work, modcache, build_cache=None):
    pin = reference_pins()["ethereum/go-ethereum"]
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_NO_REPLACE_OBJECTS="1")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

    if (Path(git("rev-parse", "--show-toplevel")).resolve() != repo or git("rev-parse", "HEAD") != pin
            or git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")):
        raise ValueError(f"expected a clean Geth checkout at {pin}")
    downloads = modcache / "cache/download"
    if not downloads.is_dir():
        raise ValueError(f"missing Go module archives at {downloads}")

    # Build only the pinned files. A file-only Go proxy lets the isolated
    # module cache read local archives without writing to the caller's cache.
    source = work / "geth"
    source.mkdir()
    archive = work / "geth.tar"
    git("archive", "--format=tar", "-o", archive, pin)
    subprocess.run(["tar", "-xf", archive, "-C", source], check=True)
    archive.unlink()
    env.update(HOME=str(work), TMPDIR=str(work), GOTMPDIR=str(work), GOENV="off", GOWORK="off",
               GOTOOLCHAIN="local", GOCACHE=str(work / "cache"), GOPATH=str(work / "go"),
               GOMODCACHE=str(work / "modules"), GOPROXY=downloads.as_uri(), GOSUMDB="off",
               GONOPROXY="none", GOVCS="*:off", GOPRIVATE="", GOTELEMETRY="off", GOMAXPROCS="3",
               GOFLAGS="-mod=readonly -modcacherw -buildvcs=false -p=3")
    if build_cache is not None:
        # Keep the source and module directories disposable. Trim their
        # random prefixes so Go can reuse compiled objects across runs.
        env["GOCACHE"] = str(build_cache.resolve())
        env["GOFLAGS"] += " -trimpath"
    return source, env

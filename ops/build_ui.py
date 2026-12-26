"""Compile a reviewed Time Hacker presentation commit without the live environment."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile

SOURCE = Path("/data/claude_project/timehacker")
FLAGS = ("NEXT_PUBLIC_TIME_HACKER_COGNITIVE_REDESIGN", "NEXT_PUBLIC_TIME_HACKER_REASONING_CAMPAIGN")
INPUTS = "src public tests package.json pnpm-lock.yaml pnpm-workspace.yaml next.config.ts postcss.config.mjs tsconfig.json vitest.config.ts".split()
DISPLAY = {"src/components/" + f + ".tsx" for f in ("rankings-panel", "timer-stage", "time-hacker-app")}
DISPLAY.update(("src/game/timer.ts", "src/game/share-card.ts", "tests/unit/timer.test.ts"))


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=SOURCE)


def review(base, commit):
    for sha in (base, commit):
        require(re.fullmatch("[0-9a-f]{40}", sha) and
                git("rev-parse", sha + "^{commit}").decode().strip() == sha, "unknown revision")
    git("merge-base", "--is-ancestor", base, commit)
    files = set(git("diff", "--no-renames", "--name-only", base, commit).decode().splitlines())
    app = {f for f in files if not (f.startswith("ops/") or f == "deploy.sh")}
    require(app and app <= DISPLAY, "outside reviewed display scope")
    def scoring(sha):
        src = git("show", sha + ":src/game/timer.ts").decode()
        return (src.split("export function")[0].replace('import type { Locale } from "@/i18n/config";\n\n', ""),
                src[src.index("export function measureGame("):])
    require(scoring(base) == scoring(commit), "timing contract changed")
    for entry in git("ls-tree", "-r", commit, "--", *INPUTS).decode().splitlines():
        require(entry.startswith("100644 blob ") and ".env" not in entry, "unexpected source entry")


def environment(flags):
    require(set(flags) == set(FLAGS) and all(v in ("0", "1") for v in flags.values()), "public flags")
    return {**flags, "NODE_ENV": "production", "NEXT_TELEMETRY_DISABLED": "1",
            "DATABASE_URL": "postgresql://fixture@127.0.0.1:1/unavailable"}


@contextmanager
def compile_ui(commit, flags):
    # Private disposable workspace, no inherited environment, no lifecycle scripts.
    with tempfile.TemporaryDirectory(prefix="timehacker-", dir="/data") as temp:
        root = Path(temp)
        work = root / "project"
        work.mkdir()
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", commit, "--", *INPUTS], cwd=SOURCE, stdout=archive, check=True)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                tar.extractall(work, filter="data")
        shutil.copy2(shutil.which("node"), root / "node")
        pnpm = Path(shutil.which("pnpm")).resolve()
        require(pnpm.name == "pnpm.cjs", "pnpm layout")
        shutil.copytree(pnpm.parent.parent, root / "pnpm", symlinks=True)
        lock = hashlib.sha256((work / "pnpm-lock.yaml").read_bytes()).hexdigest()
        cache = Path("/data/prod/timehacker/backups/build-only-v1") / ("store-" + lock)
        offline = cache.is_dir()
        if offline:
            require(cache.resolve() == cache and cache.parent.stat().st_mode & 0o077 == 0,
                    "unexpected dependency cache")
            store = root / ".local/share/pnpm/store"
            store.mkdir(parents=True)
            for directory in [store, *store.parents]:
                if directory == root:
                    break
                os.chown(directory, 65534, 65534)
            subprocess.run(["cp", "-a", "--reflink=auto", cache, store / "v10"], check=True)
        for path in [root, work, *work.rglob("*")]:
            os.chown(path, 65534, 65534)
        env = dict(environment(flags), PATH=f"{root}:/usr/bin:/bin", HOME=temp, TMPDIR=temp,
                   CI="1", RAYON_NUM_THREADS="2", NODE_OPTIONS="--max-old-space-size=1350")
        sandbox = ["nice", "-n", "12", "taskset", "-c", "0,1", "setpriv", "--reuid=65534",
                   "--regid=65534", "--clear-groups", "--no-new-privs"]
        def step(name, args, variables, network=False):
            print(name, flush=True)
            # Turbopack workers talk over localhost. Only loopback exists inside
            # this new namespace and the parent host's sockets are unreachable.
            isolated = ["unshare", "-n", "--", "/bin/sh", "-ec",
                        '/usr/sbin/ip link set dev lo up; exec "$@"', "loopback"]
            cmd = ([] if network else isolated) + sandbox + args
            proc = subprocess.run(cmd, cwd=work, env=variables, timeout=600,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if proc.returncode:
                # Only isolated subprocesses with synthetic environment can reach this log.
                print("\n".join(line[:180] for line in proc.stdout.splitlines()[-14:]), flush=True)
            require(proc.returncode == 0, name + " failed")
            print(name + " OK", flush=True)
        install = {k: env[k] for k in ("HOME", "PATH", "CI", "TMPDIR")}
        step("frozen install", ["node", str(root / "pnpm/bin/pnpm.cjs"), "install", "--frozen-lockfile",
             "--ignore-scripts", "--registry=https://registry.npmjs.org", "--network-concurrency=6",
             "--fetch-retries=2", "--reporter=append-only", *(["--offline"] if offline else [])],
             install, network=not offline)
        step("timer, share and stage tests", ["node_modules/.bin/vitest", "run", "--maxWorkers=1",
             "tests/unit/timer.test.ts", "tests/unit/share.test.ts", "tests/component/timer-stage.test.tsx"],
             dict(env, NODE_ENV="test"))
        step("standalone build", ["node_modules/.bin/next", "build"], env)
        out = work / ".next/standalone"
        require(out.is_dir() and not out.is_symlink(), "missing standalone")
        shutil.copytree(work / ".next/static", out / ".next/static", symlinks=True)
        shutil.copytree(work / "public", out / "public", symlinks=True)
        yield out, work


def compatible(live, built, work):
    # Source roots are embedded by Next even when server options are identical.
    def normalized(path, root):
        return path.read_bytes().replace(os.fsencode(root), b"<project>")
    require(normalized(live / "server.js", SOURCE) == normalized(built / "server.js", work), "server.js drift")
    def config(folder, root):
        return json.loads(normalized(folder / ".next/required-server-files.json", root))["config"]
    require(config(live, SOURCE) == config(built, work), "Next configuration drift")
    require((live / "package.json").read_bytes() == (built / "package.json").read_bytes(), "package drift")
    for path in built.rglob("*"):
        rel = path.relative_to(built)
        require(not path.name.startswith(".env"), "embedded environment")
        if path.is_symlink():
            # Standalone tracing can leave optional transitive pnpm links dangling.
            # They are never shipped. Match their exact target and resolution state.
            actual = live / rel
            require(path.resolve().is_relative_to(built) and actual.resolve().is_relative_to(live),
                    "external artifact link")
            require(actual.is_symlink() and os.readlink(actual) == os.readlink(path)
                    and actual.exists() == path.exists()
                    and (path.exists() or rel.parts[0] == "node_modules"),
                    "dependency link changed: " + str(rel))
        elif rel.parts[0] in ("public", "node_modules") and path.is_file():
            require((live / rel).is_file() and path.read_bytes() == (live / rel).read_bytes(),
                    "runtime input changed: " + str(rel))

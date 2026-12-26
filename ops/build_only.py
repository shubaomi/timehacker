"""Linux-only release of Time Hacker .next, never the full deployment."""
from contextlib import contextmanager
from pathlib import Path
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_ui import FLAGS, SOURCE, compatible, compile_ui, environment, require, review

PROD = Path("/data/prod/timehacker")
LIVE = PROD / "standalone"
STATE = PROD / "backups/build-only-v1"
FULL = Path("/var/lib/hongrun-recovery-v5/timehacker")
FIRST = "qJhNSpG408xpS245MaTol"
BASE = "74e408cb6c8d09fa271191e8917185d2bb546908"
LOCAL = "http://127.0.0.1:3008"
PORT = 31978
CACHE = (Path("cache"), Path("server/route-cache"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(path, omit=()):
    h = hashlib.sha256()
    def visit(item):
        rel = item.relative_to(path)
        if rel in omit:
            require(item.is_dir() and not item.is_symlink(), "invalid excluded directory")
            return
        if item.is_symlink():
            value = "link:" + os.readlink(item)
        elif item.is_file():
            value = digest(item.read_bytes())
        else:
            require(item.is_dir(), "invalid runtime entry")
            value = "directory"
        info = item.lstat()
        h.update(json.dumps([str(rel), info.st_mode, info.st_uid, info.st_gid, value]).encode())
        if value == "directory":
            for child in sorted(item.iterdir()):
                visit(child)
    visit(path)
    return h.hexdigest()


def runtime():
    apps = [m for m in json.loads(subprocess.check_output(["pm2", "jlist"])) if m["name"] == "timehacker"]
    require(len(apps) == 1, "PM2 identity")
    m = apps[0]["pm2_env"]
    require(m["pm_cwd"] == str(LIVE) and m["pm_exec_path"] == str(LIVE / "server.js")
            and m["exec_mode"] == "fork_mode" and str(m["PORT"]) == "3008"
            and m["HOSTNAME"] == "127.0.0.1" and m["NODE_ENV"] == "production", "unexpected service")
    require(m["node_version"] == subprocess.check_output(["node", "-p", "process.versions.node"],
                                                        text=True).strip(), "Node version")
    flags = {name: m[name] for name in FLAGS}
    environment(flags)
    require(bool(m.get("DATABASE_URL")), "database binding absent")
    keys = ("env", "exec_mode", "pm_exec_path", "pm_cwd", "node_version", "args", "node_args", "exec_interpreter")
    # Both persisted PM2 inputs and their effective values, never the plaintext.
    settings = [{k: m.get(k) for k in keys}, {k: m.get(k) for k in m["env"]}]
    return digest(json.dumps(settings, sort_keys=True).encode()), flags


def guard():
    cfg = PROD / ".env.production"
    require(cfg.is_file() and not cfg.is_symlink(), "configuration layout")
    pm, flags = runtime()
    return {"pm2": pm, "env": fingerprint(cfg), "shell": fingerprint(LIVE, (Path(".next"),)),
            "backup": fingerprint(PROD / ".standalone-previous"), "flags": flags}


def artifact(folder):
    path = folder / ".next"
    require(path.resolve(strict=True) == path, "linked runtime")
    build = (path / "BUILD_ID").read_text().strip()
    require(re.fullmatch("[A-Za-z0-9_-]{8,80}", build), "invalid build id")
    for item in path.rglob("*"):
        if item.is_symlink():
            require(item.resolve(strict=True).is_relative_to(folder / "node_modules"), "invalid Next link")
    return {"id": build, "hash": fingerprint(path, CACHE)}


def budget(build=False):
    stat = os.statvfs(PROD)
    require(stat.f_bavail * stat.f_frsize >= (5500 if build else 3200) * 2**20
            and stat.f_favail >= (180000 if build else 12000), "disk reserve")
    if build:
        available = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1])
        require(available >= 1500 * 1024, "memory reserve")


def durable(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(data, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    durable(path.parent)


def exchange(a, b):
    require(a.stat().st_dev == b.stat().st_dev, "cross-device release")
    fn = ctypes.CDLL(None, use_errno=True).renameat2
    if fn(-100, os.fsencode(a), -100, os.fsencode(b), 2):
        raise OSError(ctypes.get_errno(), "atomic exchange failed")
    for parent in (a.parent, b.parent):
        durable(parent)


def retain_static(old, new):
    for path in old.rglob("*"):
        require(not path.is_symlink(), "linked static asset")
        if path.is_file():
            target = new / path.relative_to(old)
            if target.exists():
                require(target.read_bytes() == path.read_bytes(), "static collision: " + path.name)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)


def origin(old):
    if old["id"] == FIRST:
        record = PROD / "backups/20261010T173610Z/source-sha.txt"
        require(record.read_text().strip() == BASE, "base source")
        return BASE
    for path in STATE.glob("*/receipt.json"):
        prior = json.loads(path.read_text())
        if prior["new"] == old and prior["status"] == "live":
            return prior["commit"]
    raise RuntimeError("unregistered live version")


def prepare(path, commit):
    budget(True)
    require(not path.exists(), "commit already prepared")
    before, old = guard(), artifact(LIVE)
    base = origin(old)
    review(base, commit)
    ready(LOCAL, LIVE, old)
    print("preflight OK", old["id"], flush=True)
    with tempfile.TemporaryDirectory(dir=STATE) as temp, compile_ui(commit, before["flags"]) as (built, work):
        compatible(LIVE, built, work)
        budget()
        slot = Path(temp) / "slot"
        shutil.copytree(LIVE, slot, symlinks=True, ignore=lambda p, n: [".next"] if Path(p) == LIVE else [])
        shutil.copystat(LIVE, slot)
        shutil.copytree(built / ".next", slot / ".next", symlinks=True)
        retain_static(LIVE / ".next/static", slot / ".next/static")
        new = artifact(slot)
        require(new["id"] != old["id"] and artifact(LIVE) == old and guard() == before, "live changed")
        require(fingerprint(slot, (Path(".next"),)) == before["shell"], "preview shell mismatch")
        receipt = dict(commit=commit, base=base, old=old, new=new, guard=before, status="prepared")
        save(Path(temp) / "receipt.json", receipt)
        os.rename(temp, path)
        durable(STATE)
        print("prepared", new["id"], flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def ready(url, folder, version):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    def fetch(path):
        with client.open(url + path, timeout=4) as response:
            require(response.status == 200, "response status")
            return response.read()
    for _ in range(15):
        try:
            body = fetch("/")
            build = version["id"]
            require(build.encode() in body, "HTML version")
            chunks = re.findall(rb'"/_next/static/(chunks/[a-zA-Z0-9._~-]+\.js)"', body)
            require(chunks, "missing chunks")
            for name in [build + "/_buildManifest.js", chunks[-1].decode()]:
                require(fetch("/_next/static/" + name) == (folder / ".next/static" / name).read_bytes(),
                        "asset mismatch")
            return
        except (OSError, RuntimeError) as e:
            error = e
            time.sleep(0.6)
    raise RuntimeError("readiness failed") from error


@contextmanager
def serve(folder, version, flags):
    env = dict(environment(flags), PATH=os.environ["PATH"], HOSTNAME="127.0.0.1", PORT=str(PORT))
    proc = subprocess.Popen(["node", "server.js"], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ready(f"http://127.0.0.1:{PORT}", folder, version)
        require(proc.poll() is None, "preview exited")
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def restart():
    subprocess.run(["pm2", "restart", "timehacker"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=45, check=True)


def verify(path, meta, live):
    other = "new" if live == "old" else "old"
    require(artifact(LIVE) == meta[live] and artifact(path / "slot") == meta[other], "artifact drift")
    require(guard() == meta["guard"], "configuration or runtime drift")
    require(fingerprint(path / "slot", (Path(".next"),)) == meta["guard"]["shell"], "preview runtime drift")


@contextmanager
def locked():
    require(PROD.resolve(strict=True) == PROD and LIVE.resolve(strict=True) == LIVE, "runtime layout")
    require(STATE.parent.resolve(strict=True) == STATE.parent, "backup layout")
    STATE.mkdir(mode=0o700, exist_ok=True)
    FULL.mkdir(mode=0o700, parents=True, exist_ok=True)
    for d in (STATE, FULL):
        require(d.resolve() == d and d.stat().st_uid == 0 and not d.stat().st_mode & 0o022, "unsafe state")
    with (FULL / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for entry in (FULL / "pending", PROD / ".standalone-next", PROD / ".standalone-previous.next",
                      Path("/var/lib/hongrun-runtime-v1/timehacker/pending.tar.gz")):
            require(not os.path.lexists(entry), "other release pending")
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "preview", "publish", "check", "rollback", "recover"])
    parser.add_argument("commit")
    arg = parser.parse_args()
    os.umask(0o077)
    require(os.geteuid() == 0 and re.fullmatch("[a-f0-9]{40}", arg.commit), "expected administrator and full SHA")
    path = STATE / arg.commit
    with locked():
        pending = STATE / "pending"
        if arg.action == "recover":
            require(json.loads(pending.read_text())["commit"] == arg.commit, "no matching pending release")
        else:
            require(not os.path.lexists(pending), "resolve pending release")
        if arg.action == "prepare":
            return prepare(path, arg.commit)
        require(path.resolve(strict=True) == path, "release layout")
        meta = json.loads((path / "receipt.json").read_text())
        require(meta["commit"] == arg.commit, "wrong receipt")
        dispatch(arg.action, path, meta)


def accepted(prefix, build):
    print(prefix, build, flush=True)
    if not select.select([sys.stdin], [], [], 240)[0]:
        return False
    return os.read(sys.stdin.fileno(), 128).strip() == b"ACCEPT " + build.encode()


def finish(path, meta, status):
    save(path / "receipt.json", {**meta, "status": status})
    (STATE / "pending").unlink()
    durable(STATE)


def restore(path, meta, source):
    other = "new" if source == "old" else "old"
    current = artifact(LIVE)
    slot = path / "slot"
    if current == meta[other]:
        require(artifact(slot) == meta[source], "rollback copy drift")
        exchange(LIVE / ".next", slot / ".next")
    else:
        require(current == meta[source], "unknown runtime, manual inspection required")
    restart()
    ready(LOCAL, LIVE, meta[source])
    verify(path, meta, source)
    finish(path, meta, "verified" if source == "old" else "live")
    print("restored", meta[source]["id"], flush=True)


def change(path, meta, source):
    target = "new" if source == "old" else "old"
    budget()
    ready(LOCAL, LIVE, meta[source])
    verify(path, meta, source)
    save(STATE / "pending", {"commit": meta["commit"], "source": source})
    try:
        exchange(LIVE / ".next", path / "slot/.next")
        restart()
        ready(LOCAL, LIVE, meta[target])
        verify(path, meta, target)
        if target == "new":
            require(accepted("VERIFY", meta[target]["id"]), "browser acceptance missing")
            ready(LOCAL, LIVE, meta[target])
            verify(path, meta, target)
        finish(path, meta, "live" if target == "new" else "rolled-back")
    except BaseException:
        if (STATE / "pending").exists():
            restore(path, meta, source)
        raise
    print("active", meta[target]["id"], "rollback", meta[source]["id"], flush=True)


def dispatch(action, path, meta):
    if action == "recover":
        source = json.loads((STATE / "pending").read_text())["source"]
        require(source in ("old", "new"), "invalid journal")
        return restore(path, meta, source)
    status = meta["status"]
    if action == "publish":
        require(status == "verified", "preview required")
        return change(path, meta, "old")
    if action == "rollback":
        require(status == "live", "not the active release")
        return change(path, meta, "new")
    current = "new" if status == "live" else "old"
    verify(path, meta, current)
    ready(LOCAL, LIVE, meta[current])
    if action == "preview":
        require(current == "old", "already live")
        with serve(path / "slot", meta["new"], meta["guard"]["flags"]):
            require(accepted("PREVIEW", meta["new"]["id"]), "preview not accepted")
        verify(path, meta, "old")
        save(path / "receipt.json", {**meta, "status": "verified"})
        status = "verified"
    print(status, "active", meta[current]["id"], "configuration, dependencies and both artifacts verified")


def interrupted(*args):
    raise InterruptedError("release interrupted")


if __name__ == "__main__":
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, interrupted)
    main()

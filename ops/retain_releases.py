"""Post-acceptance only. Only retire intact builds registered by this deployer."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

APP = "timehacker"
BASE = Path("/data/prod")
STATE = Path("/var/lib/hongrun-releases")
VERSION = re.compile(r"[0-9]{8}T[0-9]{6}Z")
PARTS = ["."]


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def fingerprint(folder):
    # Metadata of the entire build, not the folder mtime. Never descend into links.
    digest = hashlib.sha256()
    def visit(p):
        s = p.lstat()
        check(not p.name.startswith(".env") and not p.name.endswith((".sqlite", ".db", ".sql.gz"))
              and p.name not in {"uploads", "backups", "private"}, "unexpected persistent files")
        check(stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode) or stat.S_ISLNK(s.st_mode),
              "unexpected file type")
        digest.update(repr((str(p.relative_to(folder)), s.st_dev, s.st_ino, s.st_mode,
                            s.st_size, s.st_mtime_ns, s.st_ctime_ns)).encode("utf8", "surrogateescape"))
        if stat.S_ISDIR(s.st_mode):
            for child in sorted(p.iterdir()):
                visit(child)
        elif stat.S_ISLNK(s.st_mode):
            check(folder in p.resolve().parents, "external link")
    check(folder.is_dir() and not folder.is_symlink(), "invalid artifact")
    check(not any((folder / n).exists() for n in ("data", "logs", "runtime", "shared")),
          "persistent directory in artifact")
    visit(folder)
    return digest.hexdigest()


def identity(path):
    check(path.resolve(strict=True) == path and path.is_dir(), "not a physical release")
    check(any("node_modules" not in item.parts for item in path.rglob("server.js")), "missing standalone server")
    return [path.stat().st_dev, path.stat().st_ino, *[fingerprint(path / part) for part in PARTS]]


def referenced(path):
    needle = os.fsencode(path)
    # Also catch nested bind mounts and processes not managed by PM2.
    if needle in Path("/proc/self/mountinfo").read_bytes():
        return True
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for name in ("cmdline", "environ", "maps"):
                if needle in (proc / name).read_bytes():
                    return True
            for link in [proc / "cwd", proc / "exe", *list((proc / "fd").iterdir())]:
                try:
                    if needle in os.fsencode(os.readlink(link)):
                        return True
                except FileNotFoundError:
                    pass
        except (FileNotFoundError, ProcessLookupError):
            continue
    configs = [Path("/root/.pm2/dump.pm2"), Path("/etc/crontab")]
    for folder in ("/etc/nginx", "/etc/systemd/system", "/etc/cron.d", "/var/spool/cron/crontabs"):
        configs.extend(Path(folder).rglob("*"))
    if any(f.is_file() and needle in f.read_bytes() for f in configs):
        return True
    # A different app may still point one of its top-level artifacts into this release.
    roots = [BASE, path.parent, *(p for p in BASE.iterdir() if not p.is_symlink() and p.is_dir())]
    for root in roots:
        for link in root.iterdir():
            if link.is_symlink() and (link.resolve() == path or path in link.resolve().parents):
                return True
    return False


def retain(prod, new, previous, mode):
    if mode == "off":
        return
    check(mode in ("apply", "dry-run"), "invalid retention mode")
    check(prod == BASE / APP, "custom path; no retention")
    live = prod / ".standalone-previous"
    releases = prod / "releases"
    check(releases.resolve(strict=True) == releases and releases.is_dir(), "unsafe release root")
    check(new.parent == releases and VERSION.fullmatch(new.name), "invalid release")
    check(live.is_symlink() and live.resolve(strict=True) == new, "not current")
    check(not previous or (live.parent / previous).is_dir(), "broken previous release")
    old = (live.parent / previous).resolve(strict=True) if previous else None
    ledger = STATE / (APP + ".json")
    check(STATE.resolve() == STATE and not ledger.is_symlink(), "unsafe ledger")
    if STATE.exists():
        check(STATE.stat().st_uid == os.geteuid() and not STATE.stat().st_mode & 0o022, "unsafe ledger owner")
    history = json.loads(ledger.read_text()) if ledger.exists() else {}
    check(isinstance(history, dict) and all(VERSION.fullmatch(k) for k in history), "bad registry")
    key = identity(new)
    check(history.get(new.name, key) == key, "existing release changed")
    history.pop(new.name, None)
    history[new.name] = key
    # Protect the last three distinct acceptances even after manual rollback or retry.
    protected = {new, old, *[releases / n for n in list(history)[-3:]]}
    previous_link = prod / "previous"
    if previous_link.is_symlink():
        protected.add(previous_link.resolve(strict=True))
    check(shutil.rmtree.avoids_symlink_attacks, "requires fd-safe removal")
    for name in list(history):
        path = releases / name
        if not old or old == new or path in protected:
            continue
        try:
            if not path.exists() and not path.is_symlink():
                del history[name]
                continue
            check(not referenced(path), "in use")
            check(identity(path) == history[name], "changed since acceptance")
            check(live.is_symlink() and live.resolve(strict=True) == new, "active release changed")
            check(old.is_dir() and (not previous_link.is_symlink() or previous_link.resolve(strict=True) != path),
                  "rollback target changed")
            if mode == "dry-run":
                print("[retention] would retire", path)
                continue
            for part in PARTS:
                shutil.rmtree(path / part)
            del history[name]
            print("[retention] retired", path, PARTS)
        except (OSError, ValueError) as error:
            print("[retention] keeping", path, error, file=sys.stderr)
    if mode == "apply":
        STATE.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=STATE, mode="w", delete=False) as tmp:
            json.dump(history, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, ledger)
    print("[retention]", mode, "current:", new, "rollback:", old, "registered:", len(history))


if __name__ == "__main__":
    try:
        retain(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], os.getenv("RELEASE_RETENTION", "apply"))
    except (ValueError, OSError, RuntimeError) as exc:
        sys.exit("[retention] skipped: " + str(exc))

"""Linux tests. Pass --drill SHA only for a prepared slot on the deployment host."""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import json
import os
import shutil
import sys
import tempfile
import unittest
import hashlib
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_only as release

DRILL = sys.argv.pop() if len(sys.argv) == 3 and sys.argv[1] == "--drill" else None
if DRILL:
    sys.argv.pop()


class Safety(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()

    def test_low_disk(self):
        with patch.object(release.os, "statvfs", return_value=os.statvfs_result([1] * 10)):
            with self.assertRaisesRegex(RuntimeError, "reserve"):
                release.budget()

    def test_atomic_swap_and_return(self):
        a, b = self.root / "a", self.root / "b"
        a.mkdir()
        b.mkdir()
        (a / "x").write_text("old")
        release.exchange(a, b)
        self.assertEqual((b / "x").read_text(), "old")
        release.exchange(a, b)
        self.assertEqual((a / "x").read_text(), "old")

    def test_static_collision(self):
        a, b = self.root / "a", self.root / "b"
        a.mkdir()
        b.mkdir()
        for folder in (a, b):
            (folder / "chunk.js").write_text(folder.name)
        with self.assertRaisesRegex(RuntimeError, "collision"):
            release.retain_static(a, b)

    def test_preview_required(self):
        with self.assertRaisesRegex(RuntimeError, "preview"):
            release.dispatch("publish", self.root, {"status": "prepared"})

    def test_no_secret_environment(self):
        with patch.dict(os.environ, {"DATABASE_URL": "never-inherit", "TOKEN": "blocked"}):
            env = release.environment(dict.fromkeys(release.FLAGS, "1"))
            self.assertNotIn("TOKEN", env)
            self.assertIn("127.0.0.1:1/", env["DATABASE_URL"])
        with self.assertRaises(RuntimeError):
            release.environment({"DATABASE_URL": "1"})

    def test_linked_cache_rejected(self):
        (self.root / "cache").symlink_to(self.root)
        with self.assertRaises(RuntimeError):
            release.fingerprint(self.root, release.CACHE)

    def test_compare_only_verified_build_roots(self):
        from build_ui import next_config, SOURCE
        folder = self.root / ".next"
        folder.mkdir()
        record = folder / "required-server-files.json"
        def write(root, trace=None, extra=False):
            record.write_text(json.dumps({"appDir": root, "config": {
                "outputFileTracingRoot": trace or root, "turbopack": {"root": root},
                "extra": extra}}))
        write(str(SOURCE))
        original = next_config(self.root)
        first = "/data/timehacker-abcdef12/project"
        second = "/data/timehacker-ghij3456/project"
        write(first)
        self.assertEqual(next_config(self.root), original)
        with self.assertRaises(RuntimeError):
            next_config(self.root, Path(second))
        write(second, extra=True)
        self.assertNotEqual(next_config(self.root, Path(second)), original)
        for source, trace in [(first, second), ("/tmp/untrusted", None), (first + "/../project", None)]:
            write(source, trace)
            with self.assertRaises(RuntimeError):
                next_config(self.root)

    def test_discard_only_private_installer_after_linking(self):
        from build_ui import finish_install
        modules = self.root / "project/node_modules"
        modules.mkdir(parents=True)
        cli = self.root / "pnpm"
        cli.mkdir()
        store = self.root / ".local/share/pnpm/store/v10"
        store.mkdir(parents=True)
        source = store / "sample"
        source.write_bytes(b"installed")
        os.link(source, modules / "installed")
        link = modules / "linked"
        link.symlink_to(source)
        with self.assertRaisesRegex(RuntimeError, "installer"):
            finish_install(self.root)
        self.assertTrue(source.is_file())
        link.unlink()
        finish_install(self.root)
        self.assertFalse(store.exists())
        self.assertFalse(cli.exists())
        self.assertEqual((modules / "installed").read_bytes(), b"installed")

    def test_reject_installer_path_alias(self):
        from build_ui import finish_install
        (self.root / "project/node_modules").mkdir(parents=True)
        (self.root / "pnpm").mkdir()
        (self.root / ".local").symlink_to(self.root / "project")
        with self.assertRaisesRegex(RuntimeError, "installer"):
            finish_install(self.root)
        self.assertTrue((self.root / "project/node_modules").is_dir())

    @unittest.skipUnless(os.geteuid() == 0, "requires private Linux sandbox")
    def test_offline_store(self):
        from build_ui import copy_store
        raw, archive = self.root / "raw", self.root / "packed"
        raw.mkdir(mode=0o700)
        os.chown(raw, 65534, 65534)
        (raw / "files").mkdir()
        (raw / "index").mkdir()
        (raw / "files" / "sample").write_bytes(b"offline")
        copy_store(raw, self.root / "original")
        self.assertEqual((self.root / "original/files/sample").read_bytes(), b"offline")
        archive.mkdir(mode=0o700)
        z = archive / "offline.tar.zst"
        subprocess.run(["tar", "--zstd", "-cf", z, "-C", raw, "."], check=True)
        checksum = archive / "sha256"
        checksum.write_text(hashlib.sha256(z.read_bytes()).hexdigest() + "\n")
        for f in (z, checksum):
            f.chmod(0o600)
        copy_store(archive, self.root / "unpacked")
        sample = self.root / "unpacked/files/sample"
        self.assertEqual(sample.read_bytes(), b"offline")
        self.assertEqual(sample.stat().st_uid, 65534)
        z.write_bytes(b"damaged")
        with self.assertRaisesRegex(RuntimeError, "digest"):
            copy_store(archive, self.root / "bad")
        self.assertFalse((self.root / "bad").exists())
        z.unlink()
        z.symlink_to(checksum)
        with self.assertRaises(RuntimeError):
            copy_store(archive, self.root / "link")
        z.unlink()
        checksum.unlink()
        with self.assertRaises(RuntimeError):
            copy_store(archive, self.root / "missing")

    @unittest.skipUnless(DRILL, "requires a prepared server slot")
    def test_actual_two_builds(self):
        # Only read live and prepared inputs. Exchange two disposable copies and
        # replace PM2 with a private loopback Node process using synthetic settings.
        release.budget()
        src = release.STATE / DRILL
        meta = json.loads((src / "receipt.json").read_text())
        self.assertEqual(meta["commit"], DRILL)
        self.assertIn(meta["status"], ("prepared", "verified"))
        release.verify(src, meta, "old")
        live, state = self.root / "runtime", self.root / "state"
        local = state / DRILL
        local.mkdir(parents=True)
        for original, dest in ((release.LIVE, live), (src / "slot", local / "slot")):
            def skip_cache(folder, names):
                return [name for name in names if Path(folder) / name in
                        (original / ".next/cache", original / ".next/server/route-cache")]
            shutil.copytree(original, dest, symlinks=True, ignore=skip_cache)
        current = ExitStack()
        self.addCleanup(current.close)
        url = "http://127.0.0.1:31979"
        flags = meta["guard"]["flags"]

        def restart():
            current.close()
            current.enter_context(release.serve(live, release.artifact(live), flags))

        def apply(action):
            receipt = json.loads((local / "receipt.json").read_text())
            release.dispatch(action, local, receipt)

        with patch.multiple(release, LIVE=live, STATE=state, PORT=31979, LOCAL=url, restart=restart), \
                patch.object(release, "guard", return_value=meta["guard"]) as guard, \
                patch.object(release, "accepted", return_value=False) as accept:
            self.stack.callback(current.close)
            release.save(local / "receipt.json", {**meta, "status": "verified"})
            restart()
            apply("check")
            guard.return_value = {}
            with self.assertRaisesRegex(RuntimeError, "drift"):
                apply("publish")
            guard.return_value = meta["guard"]
            with self.assertRaisesRegex(RuntimeError, "acceptance"):
                apply("publish")
            self.assertFalse((state / "pending").exists())
            apply("check")
            accept.return_value = True
            apply("publish")
            apply("check")
            apply("rollback")
            apply("check")
            release.save(state / "pending", {"commit": DRILL, "source": "old"})
            release.exchange(live / ".next", local / "slot/.next")
            apply("recover")
            apply("check")
            self.assertEqual(release.artifact(live), meta["old"])
            current.close()
        release.verify(src, meta, "old")


if __name__ == "__main__":
    unittest.main(verbosity=2)

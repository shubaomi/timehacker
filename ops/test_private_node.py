"""Run on the Linux build host as root, with the same Node as the app."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_ui import private_node


@unittest.skipUnless(sys.platform == "linux" and os.getuid() == 0, "Linux root build runner")
class PrivateNode(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/data")
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name)
        self.target = self.bin / "node"

    def test_child_only_and_failure(self):
        wrapper = private_node(self.bin)
        env = dict(PATH=f"{self.bin}:/usr/bin:/bin")
        child = wrapper + ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs"]
        script = 'test "$(id -u)" = 65534 && test ! -w "$1" && test "$(command -v node)" = "$1" && node -v'
        self.assertEqual(subprocess.check_output(child + ["/bin/sh", "-ec", script, "test", self.target], env=env),
                         subprocess.check_output([shutil.which("node"), "-v"]))
        self.assertEqual(subprocess.run(child + ["/bin/sh", "-c", "exit 7"], env=env).returncode, 7)
        self.assertEqual(self.target.stat().st_size, 0)
        self.assertFalse(os.path.samefile(self.target, shutil.which("node")))

    def test_wrong_binary_refused(self):
        with patch("build_ui.NODE_SHA256", "0" * 64), self.assertRaisesRegex(RuntimeError, "Node digest"):
            private_node(self.bin)
        self.assertFalse(self.target.exists())

    def test_writable_directory_refused(self):
        self.bin.chmod(0o777)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            private_node(self.bin)

    def test_occupied_mountpoint_refused(self):
        self.target.symlink_to(self.bin / "missing")
        with self.assertRaises(FileExistsError):
            private_node(self.bin)
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

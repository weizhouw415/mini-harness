import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workers.common.filesystem import remove_tree


class RemoveTreeTest(unittest.TestCase):
    def test_removes_workspace_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            (root / "sub").mkdir(parents=True)
            (root / "sub" / "file.txt").write_text("data")
            remove_tree(root)
            self.assertFalse(root.exists())
            remove_tree(root)  # a missing workspace is not an error

    def test_retries_transient_windows_sharing_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            attempts = []

            def flaky(path):
                attempts.append(path)
                if len(attempts) < 3:
                    raise PermissionError(32, "The process cannot access the file because it is being used by another process")

            with patch("workers.common.filesystem.os.name", "nt"), \
                 patch("workers.common.filesystem.shutil.rmtree", side_effect=flaky), \
                 patch("workers.common.filesystem.time.sleep") as sleep:
                remove_tree(root)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(sleep.call_count, 2)

    def test_posix_permission_error_raises_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            root.mkdir()
            with patch("workers.common.filesystem.os.name", "posix"), \
                 patch("workers.common.filesystem.shutil.rmtree", side_effect=PermissionError(13, "Permission denied")):
                with self.assertRaises(PermissionError):
                    remove_tree(root)

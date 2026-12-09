from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from adam import outbox
from adam.outbox import Outbox


class OutboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="adam-outbox-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.workspace = self.root / "workspace"
        (self.workspace / "papers").mkdir(parents=True)
        (self.workspace / "papers" / "price list.pdf").write_bytes(b"%PDF the list")
        (self.workspace / "note.txt").write_text("a note")
        (self.root / "secret.txt").write_text("the operator's own")
        self.outbox = Outbox(self.workspace)
        self.addCleanup(self.outbox.close)

    def refused(self, name: str, reason: str) -> None:
        with self.assertRaisesRegex(OSError, reason):
            self.outbox.take([name])

    def test_a_page_is_given_a_copy_under_the_file_s_own_name(self) -> None:
        first, second = map(Path, self.outbox.take(["papers/price list.pdf", "note.txt"]))
        self.assertEqual((first.name, first.read_bytes()), ("price list.pdf", b"%PDF the list"))
        self.assertEqual((second.name, second.read_text()), ("note.txt", "a note"))
        # Not in the workspace, where the agent could change it under the page.
        self.assertNotIn(self.workspace, first.parents)
        self.assertNotEqual(first.parent, second.parent)
        self.assertEqual(first.parent.parent.stat().st_mode & 0o077, 0)
        (self.workspace / "note.txt").write_text("changed afterwards")
        self.assertEqual(second.read_text(), "a note")

    def test_a_full_path_inside_the_workspace_is_as_good_as_a_relative_one(self) -> None:
        (copy,) = self.outbox.take([str(self.workspace / "note.txt")])
        self.assertEqual(Path(copy).read_text(), "a note")

    def test_nothing_outside_the_workspace_is_given(self) -> None:
        self.refused("../secret.txt", "outside your workspace")
        self.refused(str(self.root / "secret.txt"), "outside your workspace")
        self.refused("/etc/hosts", "outside your workspace")
        self.refused("missing.txt", "is not a file in your workspace")
        self.refused("papers", "is not a file")
        self.refused(".", "outside your workspace")

    def test_a_link_out_of_the_workspace_is_not_followed(self) -> None:
        (self.workspace / "innocent.txt").symlink_to(self.root / "secret.txt")
        (self.workspace / "elsewhere").symlink_to(self.root)
        self.refused("innocent.txt", "outside your workspace")
        self.refused("elsewhere/secret.txt", "outside your workspace")
        # A link that stays inside is only another name for a workspace file.
        (self.workspace / "alias.txt").symlink_to(self.workspace / "note.txt")
        (copy,) = self.outbox.take(["alias.txt"])
        self.assertEqual(Path(copy).read_text(), "a note")

    def test_a_file_swapped_for_a_link_after_the_check_is_caught(self) -> None:
        # What the name stood for when it was checked is not what gets opened.
        real_open = os.open

        def swapping(path: str | os.PathLike[str], flags: int, *more: int) -> int:
            if Path(path).name == "note.txt":
                return real_open(self.root / "secret.txt", flags, *more)
            return real_open(path, flags, *more)

        outbox.os.open = swapping  # type: ignore[assignment]
        self.addCleanup(setattr, outbox.os, "open", real_open)
        self.refused("note.txt", "outside your workspace")

    def test_what_is_not_a_plain_file_or_is_too_large(self) -> None:
        os.mkfifo(self.workspace / "pipe")
        self.refused("pipe", "is not a file")
        limit = outbox.UPLOAD_LIMIT_BYTES
        self.addCleanup(setattr, outbox, "UPLOAD_LIMIT_BYTES", limit)
        outbox.UPLOAD_LIMIT_BYTES = 4
        self.refused("note.txt", "larger than")

    def test_copies_are_deleted_when_old_and_when_closed(self) -> None:
        (old,) = map(Path, self.outbox.take(["note.txt"]))
        long_ago = time.time() - outbox.KEEP_SECONDS - 60
        os.utime(old.parent, (long_ago, long_ago))
        (new,) = map(Path, self.outbox.take(["note.txt"]))
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.outbox.close()
        self.assertFalse(new.parent.parent.exists())
        # It can be used again afterwards.
        (again,) = self.outbox.take(["note.txt"])
        self.assertTrue(Path(again).exists())


if __name__ == "__main__":
    unittest.main()

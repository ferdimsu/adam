"""Files received for a handoff: where they go, what is refused, that none stays."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from unittest import mock

from adam.handoff.uploads import UPLOAD_LIMIT_BYTES, UploadError, Uploads, safe_name


async def pieces(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


class UploadsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="handoff-uploads-test-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        patched = mock.patch.object(tempfile, "tempdir", str(self.folder))
        patched.start()
        self.addCleanup(patched.stop)
        self.uploads = Uploads()

    def kept(self) -> list[Path]:
        return sorted(self.folder.rglob("*"))

    async def test_nothing_is_created_until_a_file_arrives(self) -> None:
        self.assertEqual(self.kept(), [])

        self.uploads.close()

        self.assertEqual(self.kept(), [])

    async def test_a_file_is_written_under_its_own_name_in_a_private_folder(self) -> None:
        path = await self.uploads.receive("scan.pdf", pieces(b"%PDF", b"-1.7"))

        self.assertEqual(path.name, "scan.pdf")
        self.assertEqual(path.read_bytes(), b"%PDF-1.7")
        root = path.parent.parent
        self.assertEqual(root.parent, self.folder)
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)

    async def test_two_files_with_the_same_name_do_not_overwrite_each_other(self) -> None:
        first = await self.uploads.receive("photo.jpg", pieces(b"front"))
        second = await self.uploads.receive("photo.jpg", pieces(b"back"))

        self.assertNotEqual(first, second)
        self.assertEqual((first.read_bytes(), second.read_bytes()), (b"front", b"back"))

    async def test_a_file_that_grows_past_the_limit_is_refused_and_removed(self) -> None:
        half = b"\0" * (UPLOAD_LIMIT_BYTES // 2)

        with self.assertRaises(UploadError) as refused:
            await self.uploads.receive("big.bin", pieces(half, half, b"\0"))

        self.assertEqual(refused.exception.status, 413)
        self.assertEqual([path for path in self.kept() if path.is_file()], [])

    async def test_a_file_of_exactly_the_limit_is_taken(self) -> None:
        half = b"\0" * (UPLOAD_LIMIT_BYTES // 2)

        path = await self.uploads.receive("big.bin", pieces(half, half))

        self.assertEqual(path.stat().st_size, UPLOAD_LIMIT_BYTES)

    async def test_closing_deletes_everything(self) -> None:
        await self.uploads.receive("one.txt", pieces(b"1"))
        await self.uploads.receive("two.txt", pieces(b"2"))

        self.uploads.close()

        self.assertEqual(self.kept(), [])

    async def test_ending_deletes_what_no_page_holds_and_keeps_the_rest(self) -> None:
        held = await self.uploads.receive("held.txt", pieces(b"1"))
        await self.uploads.receive("loose.txt", pieces(b"2"))
        self.assertTrue(self.uploads.keep([held]))

        self.uploads.end()

        self.assertEqual([path.name for path in self.kept() if path.is_file()], ["held.txt"])
        self.assertEqual(held.read_bytes(), b"1")
        with self.assertRaises(UploadError) as refused:
            await self.uploads.receive("late.txt", pieces(b"late"))
        self.assertEqual(refused.exception.status, 410)

    async def test_the_folder_goes_with_the_last_file_that_was_held(self) -> None:
        first = await self.uploads.receive("first.txt", pieces(b"1"))
        second = await self.uploads.receive("second.txt", pieces(b"2"))
        self.uploads.keep([first, second])
        self.uploads.end()

        self.uploads.drop([first])
        self.assertEqual([path.name for path in self.kept() if path.is_file()], ["second.txt"])
        self.uploads.drop([second])

        self.assertEqual(self.kept(), [])

    async def test_a_dropped_file_is_deleted_at_once_and_more_can_follow(self) -> None:
        first = await self.uploads.receive("first.txt", pieces(b"1"))
        self.uploads.keep([first])

        self.uploads.drop([first])

        self.assertEqual([path for path in self.kept() if path.is_file()], [])
        second = await self.uploads.receive("second.txt", pieces(b"2"))
        self.assertEqual(second.read_bytes(), b"2")

    async def test_a_file_that_is_already_gone_cannot_be_held(self) -> None:
        late = await self.uploads.receive("late.txt", pieces(b"1"))
        self.uploads.end()

        self.assertFalse(self.uploads.keep([late]))

        self.assertEqual(self.kept(), [])

    async def test_closing_deletes_what_was_held_too(self) -> None:
        held = await self.uploads.receive("held.txt", pieces(b"1"))
        self.uploads.keep([held])
        self.uploads.end()

        self.uploads.close()

        self.assertEqual(self.kept(), [])

    async def test_nothing_can_be_received_after_closing(self) -> None:
        self.uploads.close()

        with self.assertRaises(UploadError) as refused:
            await self.uploads.receive("late.txt", pieces(b"late"))

        self.assertEqual(refused.exception.status, 410)
        self.assertEqual(self.kept(), [])

    async def test_a_file_still_arriving_when_the_handoff_ends_is_not_kept(self) -> None:
        async def interrupted() -> AsyncIterator[bytes]:
            yield b"first part"
            self.uploads.close()
            yield b"second part"

        with self.assertRaises(UploadError) as refused:
            await self.uploads.receive("slow.txt", interrupted())

        self.assertEqual(refused.exception.status, 410)
        self.assertEqual(self.kept(), [])

    async def test_a_file_whose_last_bytes_arrive_as_the_handoff_ends_is_not_kept(self) -> None:
        async def interrupted() -> AsyncIterator[bytes]:
            yield b"all of it"
            self.uploads.close()

        with self.assertRaises(UploadError):
            await self.uploads.receive("slow.txt", interrupted())

        self.assertEqual(self.kept(), [])

    async def test_an_upload_that_breaks_off_leaves_nothing(self) -> None:
        async def broken() -> AsyncIterator[bytes]:
            yield b"some"
            raise ConnectionError("The person went offline.")

        with self.assertRaises(ConnectionError):
            await self.uploads.receive("partial.txt", broken())

        self.assertEqual([path for path in self.kept() if path.is_file()], [])


class FileNameTest(unittest.TestCase):
    def test_an_ordinary_name_is_kept(self) -> None:
        self.assertEqual(safe_name("Résumé été 2026.pdf"), "Résumé été 2026.pdf")

    def test_a_name_cannot_point_anywhere_else(self) -> None:
        self.assertEqual(safe_name("../../etc/passwd"), "_.._etc_passwd")
        self.assertEqual(safe_name("C:\\Users\\me\\id.png"), "C__Users_me_id.png")
        self.assertEqual(safe_name(".bashrc"), "bashrc")
        self.assertEqual(safe_name("a\x00b\nc"), "a_b_c")
        for name in ("", ".", "..", "   "):
            self.assertEqual(safe_name(name), "file", repr(name))

    def test_a_very_long_name_is_cut_but_keeps_its_extension(self) -> None:
        cut = safe_name("x" * 500 + ".jpeg")

        self.assertLessEqual(len(cut), 120)
        self.assertTrue(cut.endswith(".jpeg"))
        self.assertLessEqual(len(safe_name("y" * 500)), 120)



if __name__ == "__main__":
    unittest.main()

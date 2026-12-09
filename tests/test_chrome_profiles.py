"""Browser profiles: which exist, making new ones, and how many may run at once."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict, Unpack

from fixture_site import FixtureSite
from test_chrome_page import CHROME, browsers_on

from adam.chrome.launcher import ChromeOptions
from adam.chrome.profiles import ProfileError, Profiles


class _Limits(TypedDict, total=False):
    max_tabs: int | None
    max_profiles: int
    max_running: int


class ProfilesCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-profiles-test-")).resolve() / "profiles"
        self.addCleanup(shutil.rmtree, self.folder.parent, ignore_errors=True)

    def profiles(self, **limits: Unpack[_Limits]) -> Profiles:
        profiles = Profiles(
            self.folder,
            lambda folder: ChromeOptions(profile_dir=folder, headless=True),
            human_speed=0,
            **limits,
        )
        self.addAsyncCleanup(profiles.close)
        return profiles


class NamesTest(ProfilesCase):
    def test_the_default_profile_exists_before_anything_was_made(self) -> None:
        profiles = self.profiles()
        self.assertEqual(profiles.names, ["default"])
        self.assertFalse(self.folder.exists())

    def test_a_created_profile_is_an_empty_folder_and_is_listed(self) -> None:
        profiles = self.profiles()
        profiles.create("shop-2")
        self.assertEqual(profiles.names, ["default", "shop-2"])
        self.assertEqual(list((self.folder / "shop-2").iterdir()), [])
        # Another daemon on the same folder finds it too.
        self.assertEqual(self.profiles().names, ["default", "shop-2"])

    def test_names_that_could_leave_the_folder_or_confuse_are_refused(self) -> None:
        profiles = self.profiles()
        for name in ("", "..", "a/b", "../x", "Shop", "-x", "a" * 33, "a b", 7):
            with self.subTest(name), self.assertRaises(ProfileError) as refused:
                profiles.create(name)  # type: ignore[arg-type]
            self.assertEqual(refused.exception.code, "INVALID_NAME")
        self.assertFalse(self.folder.exists())

    def test_a_name_is_not_taken_twice_and_the_number_is_limited(self) -> None:
        profiles = self.profiles(max_profiles=2)
        profiles.create("second")
        for name, code in (("second", "PROFILE_EXISTS"), ("default", "PROFILE_EXISTS"),
                           ("third", "TOO_MANY_PROFILES")):
            with self.subTest(name), self.assertRaises(ProfileError) as refused:
                profiles.create(name)
            self.assertEqual(refused.exception.code, code)

    def test_folders_that_are_no_profiles_are_not_listed(self) -> None:
        self.folder.mkdir(parents=True)
        (self.folder / "Has Spaces").mkdir()
        (self.folder / "a-file").write_text("")
        (self.folder / "linked").symlink_to(self.folder.parent)
        (self.folder / "real").mkdir()
        self.assertEqual(self.profiles().names, ["default", "real"])

    def test_an_unknown_profile_has_no_browser(self) -> None:
        with self.assertRaises(ProfileError) as refused:
            self.profiles().browser("nobody")
        self.assertEqual(refused.exception.code, "UNKNOWN_PROFILE")
        self.assertIn("default", str(refused.exception))


@unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
class RunningTest(ProfilesCase):
    def setUp(self) -> None:
        super().setUp()
        self.site = FixtureSite().__enter__()
        self.addCleanup(self.site.__exit__)

    async def test_two_profiles_run_two_browsers_that_share_no_cookies(self) -> None:
        profiles = self.profiles()
        profiles.create("second")
        first = await profiles.page()
        await first.goto(self.site.page("index.html"))
        await first.evaluate("document.cookie = 'who=first; max-age=600'")

        other_tab = await profiles.page(tab="other")
        await other_tab.goto(self.site.page("index.html"))
        self.assertEqual(await other_tab.evaluate("document.cookie"), "who=first")

        second = await profiles.page("second")
        await second.goto(self.site.page("index.html"))
        self.assertEqual(await second.evaluate("document.cookie"), "")
        self.assertEqual(sorted(profiles.running), ["default", "second"])
        self.assertTrue(browsers_on(self.folder / "second"))

        await profiles.close()
        self.assertEqual(profiles.running, {})
        for name in ("default", "second"):
            self.assertEqual(browsers_on(self.folder / name), [])

    async def test_no_more_browsers_run_than_allowed(self) -> None:
        profiles = self.profiles(max_running=1)
        profiles.create("second")
        await profiles.page()
        with self.assertRaises(ProfileError) as refused:
            await profiles.page("second")
        self.assertEqual(refused.exception.code, "TOO_MANY_BROWSERS")
        self.assertIn("default", str(refused.exception))
        # More tabs of the one that runs are not more browsers.
        await profiles.page(tab="more")

        await profiles.browser().close_tab("main")
        await profiles.browser().close_tab("more")
        page = await profiles.page("second")
        await page.goto(self.site.page("index.html"))
        self.assertEqual(sorted(profiles.running), ["second"])


if __name__ == "__main__":
    unittest.main()

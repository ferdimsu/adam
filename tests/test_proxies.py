from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable
from pathlib import Path

from adam.proxies import Proxies, Proxy, ProxyError, parse

PASSWORD = "s3cret-Passw0rd"


class ParseTest(unittest.TestCase):
    def test_the_ways_a_proxy_is_written(self) -> None:
        for text, expected in (
            ("http://203.0.113.5:8080", ("http", "203.0.113.5", 8080, "", "")),
            (f"http://alice:{PASSWORD}@proxy.example:3128", ("http", "proxy.example", 3128,
                                                            "alice", PASSWORD)),
            ("HTTPS://Proxy.Example:443/", ("https", "proxy.example", 443, "", "")),
            (f"socks5://alice:{PASSWORD}@[2001:db8::1]:1080", ("socks5", "2001:db8::1", 1080,
                                                               "alice", PASSWORD)),
            ("socks4://proxy.example:1080", ("socks4", "proxy.example", 1080, "", "")),
            # Percent-encoding lets a login hold what an address cannot.
            ("http://al%40ice:p%3A%2Fw%40rd@proxy.example:1", ("http", "proxy.example", 1,
                                                               "al@ice", "p:/w@rd")),
            # As providers list them, taken as http.
            ("proxy.example:8000", ("http", "proxy.example", 8000, "", "")),
            (f"  Proxy.Example:8000:alice:{PASSWORD}\n", ("http", "proxy.example", 8000,
                                                          "alice", PASSWORD)),
            ("proxy.example:8000:alice:pass:with:colons", ("http", "proxy.example", 8000,
                                                           "alice", "pass:with:colons")),
            ("proxy.example:65535", ("http", "proxy.example", 65535, "", "")),
        ):
            with self.subTest(text=text):
                proxy = parse(text, "p1")
                self.assertEqual(
                    (proxy.scheme, proxy.host, proxy.port, proxy.username, proxy.password),
                    expected,
                )
                self.assertEqual(proxy.name, "p1")

    def test_what_is_no_proxy_is_refused_without_repeating_the_password(self) -> None:
        for text, problem in (
            (f"ftp://alice:{PASSWORD}@proxy.example:21", "'ftp' is not a kind of proxy"),
            (f"http://alice:{PASSWORD}@proxy.example", "names no port"),
            (f"http://alice:{PASSWORD}@:8080", "names no host"),
            (f"http://alice:{PASSWORD}@proxy.example:0", "port is not a number"),
            (f"http://alice:{PASSWORD}@proxy.example:65536", "port is not a number"),
            (f"http://alice:{PASSWORD}@proxy.example:http", "port is not a number"),
            (f"http://alice:{PASSWORD}@proxy.example:8080/path", "something follows the port"),
            (f"http://alice:{PASSWORD}@proxy.example:8080?a=b", "something follows the port"),
            (f"socks4://alice:{PASSWORD}@proxy.example:1080", "socks4 has no user names"),
            ("socks4://alice@proxy.example:1080", "socks4 has no user names"),
            (f"proxy.example:99999:alice:{PASSWORD}", "port is not a number"),
            (f"proxy.example:8080:{PASSWORD}", "neither an address"),
            ("proxy.example", "neither an address"),
            (f"alice:{PASSWORD}@proxy.example:8080", "no scheme"),
            # A password that should have been percent-encoded spills out of the login.
            (f"http://alice:{PASSWORD}#x@proxy.example:8080", "percent-encoded"),
            (f"http://alice:{PASSWORD}/x@proxy.example:8080", "percent-encoded"),
            (f"http://{PASSWORD}/x@proxy.example:8080", "percent-encoded"),
            (f"http://alice:{PASSWORD}@[nonsense:8080", "no address adam can read"),
            (f"http://alice:{PASSWORD}@bad_host!:8080", "host is not a host name"),
            (f"proxy.example:8080:alice:{PASSWORD}\x00", "control character"),
            ("", "empty"),
        ):
            with self.subTest(text=text):
                with self.assertRaises(ProxyError) as raised:
                    parse(text)
                message = str(raised.exception)
                self.assertEqual(raised.exception.code, "INVALID_PROXY")
                self.assertIn(problem, message)
                self.assertIn("http://host:port", message)
                self.assertNotIn(PASSWORD, message)
                self.assertNotIn("s3cret", message)
                self.assertIsNone(raised.exception.__cause__)

    def test_what_may_be_shown_of_a_proxy(self) -> None:
        proxy = parse(f"socks5://alice:{PASSWORD}@[2001:db8::1]:1080", "p1")
        self.assertEqual(proxy.address, "socks5://[2001:db8::1]:1080")
        self.assertEqual(
            proxy.public(),
            {"name": "p1", "address": "socks5://[2001:db8::1]:1080", "user": "alice"},
        )


def stop(process: subprocess.Popen[str]) -> None:
    process.kill()
    process.wait()
    for pipe in (process.stdin, process.stdout):
        if pipe is not None:
            pipe.close()


def name(proxy: Proxy | None) -> str:
    """The name of a proxy that must be there."""
    assert proxy is not None
    return proxy.name


class ProxiesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-proxies-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.path = self.folder / "private" / "proxies.json"
        self.pool = Proxies(self.path)

    def add(self, count: int) -> list[Proxy]:
        return self.pool.add(
            [f"10.0.0.{number}:8000:user{number}:{PASSWORD}" for number in range(1, count + 1)]
        )

    def refused(self, code: str, call: Callable[..., object], *arguments: object) -> str:
        with self.assertRaises(ProxyError) as raised:
            call(*arguments)
        self.assertEqual(raised.exception.code, code)
        self.assertNotIn(PASSWORD, str(raised.exception))
        return str(raised.exception)

    def write(self, content: object) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(content if isinstance(content, str) else json.dumps(content))
        os.chmod(self.path, 0o600)

    def test_a_pool_that_is_not_there_yet_is_empty(self) -> None:
        self.assertEqual(self.pool.all(), [])
        self.assertEqual(self.pool.assignments(), {})
        self.assertIsNone(self.pool.of("default"))
        # Without proxies adam runs without a pool: nothing is bound, nothing written.
        self.assertIsNone(self.pool.assign("default"))
        self.assertFalse(self.folder.joinpath("private").exists())

    def test_proxies_are_named_in_order_unless_given_a_name(self) -> None:
        added = self.add(2)
        self.assertEqual([proxy.name for proxy in added], ["p1", "p2"])
        (home,) = self.pool.add(["socks5://home.example:1080"], name="home-line")
        self.assertEqual(home.name, "home-line")
        self.pool.add(["10.0.0.9:8000"], name="p3")
        self.assertEqual([proxy.name for proxy in self.pool.add(["10.0.0.10:8000"])], ["p4"])
        self.assertEqual(
            [proxy.name for proxy in Proxies(self.path).all()],
            ["p1", "p2", "home-line", "p3", "p4"],
        )
        self.assertEqual(Proxies(self.path).all()[0].password, PASSWORD)

    def test_a_name_is_for_one_proxy_and_follows_the_rule(self) -> None:
        for texts, name in ((["10.0.0.1:8000", "10.0.0.2:8000"], "two"), ([], "none"),
                            (["10.0.0.1:8000"], "Home"), (["10.0.0.1:8000"], "a b"),
                            (["10.0.0.1:8000"], "")):
            with self.subTest(texts=texts, name=name):
                self.refused("INVALID_NAME", self.pool.add, texts, name)
        self.assertEqual(self.pool.all(), [])

    def test_the_same_proxy_or_name_is_not_added_twice(self) -> None:
        self.pool.add([f"http://alice:{PASSWORD}@proxy.example:8000"], name="office")
        message = self.refused("PROXY_EXISTS", self.pool.add, ["10.0.0.1:8000"], "office")
        self.assertIn("named office", message)
        # The same address and login is the same proxy, however written and whatever its name.
        for text in (
            f"proxy.example:8000:alice:{PASSWORD}",
            f"HTTP://alice:{PASSWORD}@Proxy.Example:8000",
        ):
            with self.subTest(text=text):
                message = self.refused("PROXY_EXISTS", self.pool.add, [text])
                self.assertIn("http://proxy.example:8000 with the user alice", message)
                self.assertIn("as office", message)
                self.assertNotIn(PASSWORD, message)
        # Another password is another proxy: a provider may reach every address
        # it sells through one host and user name, and choose it by the password.
        self.pool.add(["proxy.example:8000:alice:other", "http://alice@proxy.example:8000"])
        # So is another user, port or scheme.
        self.pool.add(["proxy.example:8000:bob:x", "proxy.example:8001:alice:x"])
        self.pool.add(["socks5://alice:x@proxy.example:8000"])
        self.assertEqual(len(self.pool.all()), 6)
        message = self.refused("PROXY_EXISTS", self.pool.add, ["10.0.0.1:1", "10.0.0.1:1"])
        self.assertIn("Nothing was added", message)
        self.assertEqual(len(self.pool.all()), 6)

    def test_one_invalid_proxy_adds_none(self) -> None:
        texts = ["10.0.0.1:8000", f"http://alice:{PASSWORD}@10.0.0.2", "10.0.0.3:8000"]
        message = self.refused("INVALID_PROXY", self.pool.add, texts)
        self.assertIn("Proxy 2 of the 3 given", message)
        self.assertIn("Nothing was added", message)
        self.assertEqual(self.pool.all(), [])
        self.assertFalse(self.path.exists())

    def test_a_profile_keeps_the_first_free_proxy_it_is_given(self) -> None:
        self.add(3)
        first = self.pool.assign("default")
        self.assertEqual(name(first), "p1")
        self.assertEqual(self.pool.assign("default"), first)
        self.assertEqual(self.pool.of("default"), first)
        self.assertEqual(Proxies(self.path).assign("default"), first)
        self.assertEqual(name(self.pool.assign("shop")), "p2")
        self.pool.release("default")
        # The freed proxy is the first free one again, in the pool's order.
        self.assertEqual(name(self.pool.assign("third")), "p1")
        self.assertEqual(name(self.pool.assign("default")), "p3")
        self.assertEqual(
            self.pool.assignments(), {"default": "p3", "shop": "p2", "third": "p1"}
        )
        self.assertIsNone(self.pool.of("nobody"))

    def test_a_full_pool_has_no_proxy_for_another_profile(self) -> None:
        self.add(2)
        self.pool.assign("one")
        self.pool.assign("two")
        message = self.refused("NO_FREE_PROXY", self.pool.assign, "three")
        for expected in ("three", "adam proxy add", "adam proxy release"):
            self.assertIn(expected, message)
        self.assertNotIn("three", self.pool.assignments())
        # The profiles that have one still get it.
        self.assertEqual(name(self.pool.assign("two")), "p2")
        self.pool.add(["10.0.0.3:8000"])
        self.assertEqual(name(self.pool.assign("three")), "p3")

    def test_a_proxy_bound_to_a_profile_is_not_removed(self) -> None:
        self.add(2)
        self.pool.assign("shop")
        message = self.refused("PROXY_IN_USE", self.pool.remove, "p1")
        for expected in ("shop", "adam proxy assign shop NAME", "adam proxy release shop"):
            self.assertIn(expected, message)
        self.pool.remove("p2")
        self.assertEqual([proxy.name for proxy in self.pool.all()], ["p1"])
        message = self.refused("UNKNOWN_PROXY", self.pool.remove, "p2")
        self.assertIn("p1", message)
        self.pool.release("shop")
        self.pool.remove("p1")
        self.assertEqual(Proxies(self.path).all(), [])

    def test_the_operator_moves_a_profile_to_another_proxy(self) -> None:
        self.add(3)
        self.pool.assign("shop")
        self.pool.assign("bank")
        self.assertEqual(self.pool.move("shop", "p3").name, "p3")
        self.assertEqual(name(self.pool.of("shop")), "p3")
        # Its own proxy again is no change; another profile's is refused.
        self.assertEqual(self.pool.move("shop", "p3").name, "p3")
        message = self.refused("PROXY_IN_USE", self.pool.move, "shop", "p2")
        self.assertIn("bank", message)
        self.refused("UNKNOWN_PROXY", self.pool.move, "shop", "p9")
        # A profile not used yet may be given one ahead of time.
        self.assertEqual(self.pool.move("later", "p1").name, "p1")
        self.assertEqual(name(self.pool.assign("later")), "p1")

    def test_release_says_whether_the_profile_was_bound(self) -> None:
        self.add(1)
        self.pool.assign("shop")
        self.assertTrue(self.pool.release("shop"))
        self.assertFalse(self.pool.release("shop"))
        self.assertIsNone(self.pool.of("shop"))

    def test_a_profile_bound_to_a_proxy_that_is_gone_is_not_given_another(self) -> None:
        self.write(
            {
                "version": 1,
                "proxies": [{"name": "p1", "scheme": "http", "host": "10.0.0.1", "port": 8000}],
                "profiles": {"shop": "p7"},
            }
        )
        for call in (self.pool.of, self.pool.assign):
            with self.subTest(call=call.__name__):
                message = self.refused("PROXY_GONE", call, "shop")
                self.assertIn("p7", message)
                self.assertIn("adam proxy assign shop NAME", message)
        self.assertEqual(self.pool.move("shop", "p1").name, "p1")

    def test_the_file_and_its_folder_are_for_this_user_only(self) -> None:
        self.add(1)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(
            sorted(path.name for path in self.path.parent.iterdir()),
            ["proxies.json", "proxies.json.lock"],
        )
        stored = json.loads(self.path.read_text())
        self.assertEqual(
            stored,
            {
                "version": 1,
                "proxies": [
                    {
                        "name": "p1",
                        "scheme": "http",
                        "host": "10.0.0.1",
                        "port": 8000,
                        "username": "user1",
                        "password": PASSWORD,
                    }
                ],
                "profiles": {},
            },
        )
        os.chmod(self.path, 0o640)
        message = self.refused("PROXIES_UNSAFE", Proxies(self.path).all)
        self.assertIn(f"chmod 600 {self.path}", message)

    def test_a_file_that_is_not_a_pool_says_so(self) -> None:
        good = {"name": "p1", "scheme": "http", "host": "10.0.0.1", "port": 8000}
        contents: list[object] = [
            "not json",
            [],
            {"version": 2, "proxies": []},
            {"proxies": {}},
            {"proxies": [], "profiles": []},
            {"proxies": ["http://10.0.0.1:8000"]},
            {"proxies": [good | {"name": "P 1"}]},
            {"proxies": [good | {"port": "8000"}]},
            {"proxies": [good | {"port": True}]},
            {"proxies": [good | {"port": 0}]},
            {"proxies": [good | {"scheme": "ftp"}]},
            {"proxies": [good | {"host": None}]},
            {"proxies": [good | {"password": 5}]},
            {"proxies": [good | {"scheme": "socks4", "username": "a", "password": PASSWORD}]},
            {"proxies": [good, good | {"host": "10.0.0.2"}]},
            {"proxies": [good], "profiles": {"shop": 1}},
            {"proxies": [good], "profiles": {"shop": "p1", "bank": "p1"}},
        ]
        for content in contents:
            with self.subTest(content=content):
                self.write(content)
                message = self.refused("PROXIES_UNREADABLE", Proxies(self.path).all)
                self.assertIn(str(self.path), message)
        # A file without profiles is a pool none of them is bound to yet.
        self.write({"version": 1, "proxies": [good | {"scheme": "HTTP", "host": "A.Example"}]})
        (proxy,) = Proxies(self.path).all()
        self.assertEqual((proxy.scheme, proxy.host, proxy.username), ("http", "a.example", ""))

    def test_the_daemon_sees_what_the_command_wrote_and_the_other_way(self) -> None:
        daemon, command = Proxies(self.path), Proxies(self.path)
        self.assertIsNone(daemon.assign("shop"))
        command.add(["10.0.0.1:8000"])
        self.assertEqual(name(daemon.assign("shop")), "p1")
        self.assertEqual(command.assignments(), {"shop": "p1"})
        self.refused("PROXY_IN_USE", command.remove, "p1")
        command.add(["10.0.0.2:8000"])
        command.move("shop", "p2")
        self.assertEqual(name(daemon.of("shop")), "p2")
        # A change is made from a fresh reading, even if the file looks the same.
        daemon.release("shop")
        self.assertEqual(command.assignments(), {})

    @unittest.skipIf(sys.platform == "win32", "Windows has no flock")
    def test_a_change_waits_for_the_other_process_to_finish_its_own(self) -> None:
        self.add(2)
        lock = self.path.with_name("proxies.json.lock")
        # Another process holds the lock, as the daemon would while binding a profile.
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                textwrap.dedent(
                    f"""
                    import fcntl, os, sys
                    handle = os.open({str(lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    print("locked", flush=True)
                    sys.stdin.readline()
                    """
                ),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(stop, holder)
        assert holder.stdout is not None and holder.stdin is not None
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        script = (
            "import sys\nfrom pathlib import Path\nfrom adam.proxies import Proxies\n"
            f"print(Proxies(Path({str(self.path)!r})).assign('shop').name)\n"
        )
        waiting = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(stop, waiting)
        with self.assertRaises(subprocess.TimeoutExpired):
            waiting.wait(timeout=0.5)
        self.assertEqual(self.pool.assignments(), {})
        # The holder lets go once its input ends.
        holder.communicate(timeout=10)
        out, _ = waiting.communicate(timeout=10)
        self.assertEqual(out.strip(), "p1")
        self.assertEqual(self.pool.assignments(), {"shop": "p1"})


if __name__ == "__main__":
    unittest.main()

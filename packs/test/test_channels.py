"""Tests of channels.py, and of the channels.json of this repository."""

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import channels  # noqa: E402
from channels import read_channels  # noqa: E402
from signed_index import ChannelError  # noqa: E402

DEMO = {"repository_id": 1, "workflow": ".github/workflows/build.yml", "artifact": "packs", "files": [],
        "channel": "demo/dependency-indexes", "prefixes": ["lib-"], "ids": ["demo-std"]}
# The same packs, from another artifact.
TWIN = dict(DEMO, artifact="other-packs")
REPOSITORY = channels.ROOT


class ChannelsTest(unittest.TestCase):
    def read(self, content):
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder, "channels.json")
            path.write_text(content if isinstance(content, str) else json.dumps(content))
            return read_channels(path)

    def refuses(self, message, content):
        with self.assertRaisesRegex(ChannelError, message):
            self.read(content)

    def test_the_file_of_this_repository(self):
        sources = read_channels()
        self.assertEqual({name: source.channel for name, source in sources.items()},
                         {"ruby": "ruby/dependency-indexes", "python": "python/dependency-indexes",
                          "typescript": "typescript/dependency-indexes", "jvm": "jvm/dependency-indexes",
                          "php": "php/dependency-indexes", "rust": "rust/dependency-indexes",
                          "go": "go/dependency-indexes"})
        self.assertEqual({name: source.repository_id for name, source in sources.items()},
                         {"ruby": 1509999548, "python": 1509999303, "typescript": 1509999184, "jvm": 1509999678,
                          "php": 1261928060, "rust": 1260079771, "go": 1261714098})
        self.assertTrue(sources["ruby"].may_bring("gem-rack"))
        self.assertFalse(sources["ruby"].may_bring("GEM-rack"))
        self.assertFalse(sources["ruby"].may_bring("gems"))
        self.assertTrue(sources["python"].may_bring("pypi-requests"))
        self.assertFalse(sources["python"].may_bring("pypy"))
        self.assertTrue(sources["python"].may_bring("python-stdlib-3.14"))
        self.assertFalse(sources["python"].may_bring("python-stdlib-3.1"))
        self.assertFalse(sources["python"].may_bring("gem-rack"))
        self.assertTrue(sources["typescript"].may_bring("npm-react"))
        self.assertFalse(sources["typescript"].may_bring("maven-guava"))
        self.assertTrue(sources["jvm"].may_bring("maven-guava"))
        self.assertTrue(sources["jvm"].may_bring("openjdk-jdk"))
        self.assertFalse(sources["jvm"].may_bring("openjdk-jdk-2"))
        self.assertFalse(sources["jvm"].may_bring("npm-react"))
        self.assertTrue(sources["php"].may_bring("vendor-laravel-framework"))
        self.assertTrue(sources["php"].may_bring("php-src-stubs-php-8-4"))
        self.assertFalse(sources["php"].may_bring("php-src-stubs-php-8-6"))
        self.assertFalse(sources["php"].may_bring("php-src-stubs"))
        self.assertFalse(sources["php"].may_bring("crate-serde"))
        self.assertTrue(sources["rust"].may_bring("crate-serde"))
        self.assertFalse(sources["rust"].may_bring("go-stdlib-1.26"))
        self.assertTrue(sources["go"].may_bring("go-stdlib-1.26"))
        self.assertFalse(sources["go"].may_bring("go-x"))
        self.assertFalse(sources["go"].may_bring("vendor-a"))

    def test_what_a_source_may_bring(self):
        demo = self.read({"demo": DEMO})["demo"]
        self.assertEqual([one for one in ("lib-a", "demo-std", "demo-std-2", "a-lib-", "lib") if demo.may_bring(one)],
                         ["lib-a", "demo-std"])

    def test_sources_of_one_channel_do_not_overlap(self):
        for prefixes, ids in ((["lib-"], []), (["lib-a"], []), (["li"], []), ([], ["lib-a"]), (["demo-"], []),
                              ([], ["demo-std"]), (["LIB-"], []), ([], ["Lib-a"]), ([], ["Demo-Std"])):
            with self.subTest(prefixes=prefixes, ids=ids):
                other = dict(TWIN, prefixes=prefixes, ids=ids)
                self.refuses("one and two may both bring", {"one": DEMO, "two": other})
                self.refuses("one and two may both bring", {"one": other, "two": DEMO})
                self.read({"one": DEMO, "two": dict(other, channel="other/dependency-indexes")})
        self.read({"one": DEMO, "two": dict(TWIN, prefixes=["app-"], ids=["demo-std-2"])})

    def test_every_pair_is_compared(self):
        apart = dict(DEMO, artifact="app-packs", prefixes=["app-"], ids=[])
        self.refuses("two and three may both bring", {"one": apart, "two": DEMO, "three": TWIN})

    def test_channels_do_not_lie_inside_each_other(self):
        for channel in ("Demo/dependency-indexes", "demo", "demo/dependency-indexes/lib-a"):
            for sources in ({"one": DEMO, "two": dict(TWIN, channel=channel)}, {"one": dict(TWIN, channel=channel), "two": DEMO}):
                self.refuses("are one folder, or one is inside the other", sources)
        self.read({"one": DEMO, "two": dict(TWIN, channel="demo/dependency-indexes-2")})

    def test_sources_do_not_share_an_artifact(self):
        other = dict(DEMO, channel="other/dependency-indexes")
        self.refuses("one and two are the same artifact", {"one": DEMO, "two": other})
        for field, value in (("repository_id", 2), ("workflow", ".github/workflows/other.yml"), ("artifact", "other-packs")):
            self.read({"one": DEMO, "two": dict(other, **{field: value})})

    def test_fields(self):
        self.refuses("source 'demo': must have the fields", {"demo": dict(DEMO, note="x")})
        for field in DEMO:
            self.refuses("source 'demo': must have the fields", {"demo": {k: v for k, v in DEMO.items() if k != field}})

    def test_values(self):
        for field, values in (
            ("repository_id", (0, -1, True, "1", None)),
            ("workflow", ("build.yml", ".github/workflows/../build.yml", ".github/workflows/a/b.yml", ".github/workflows/a", None)),
            ("artifact", ("", "a/b", "..", None)),
            ("channel", ("..", "demo/..", "../demo", "demo/../other", "demo/./x", "/demo", "demo/", "demo//x", "", None)),
            ("files", ("COMMIT", ["../COMMIT"], ["a/b"], None)),
            ("prefixes", ("lib-", [""], ["../"], [1], None)),
            ("ids", ("demo", [""], ["a/b"], None)),
        ):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.refuses("source 'demo': %s must" % field, {"demo": dict(DEMO, **{field: value})})

    def test_a_source_that_brings_nothing(self):
        self.refuses("both empty", {"demo": dict(DEMO, prefixes=[], ids=[])})

    def test_the_file_as_a_whole(self):
        self.refuses("must be an object", [])
        self.refuses("source 'demo': must be an object", {"demo": []})
        self.refuses("the name must be", {"../demo": DEMO})
        self.refuses("same key twice", '{"demo": 1, "demo": 2}')


class ListsTest(unittest.TestCase):
    CHANNEL = DEMO["channel"]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        sources = {"demo": DEMO, "other": dict(TWIN, channel="other/dependency-indexes", prefixes=["app-"], ids=[])}
        (self.root / "channels.json").write_text(json.dumps(sources))
        for name, value in (("ROOT", self.root), ("read_channels", lambda: read_channels(self.root / "channels.json"))):
            patch = mock.patch.object(channels, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, name, *lines):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines))
        return path

    def test_good(self):
        self.assertEqual((channels.read_withdrawn(self.CHANNEL), channels.read_replace(self.CHANNEL)), ({}, {}))
        self.write(f"withdrawn/{self.CHANNEL}.txt", "# why", "", "lib-a@v1 0.1.0 the reason, in words", "demo-std@2 1 x")
        self.write(f"replace/{self.CHANNEL}.txt", "lib-a@v1 0.2.0", "lib-a@v1 0.3.0")
        self.assertEqual(list(channels.read_withdrawn(self.CHANNEL).values()),
                         [("lib-a", "v1", "0.1.0", "the reason, in words"), ("demo-std", "2", "1", "x")])
        self.assertEqual(list(channels.read_replace(self.CHANNEL).values()),
                         [("lib-a", "v1", "0.2.0"), ("lib-a", "v1", "0.3.0")])
        self.assertEqual(channels.read_withdrawn("other/dependency-indexes"), {})

    def test_bad_lines(self):
        for kind, read, lines in (
            ("withdrawn", channels.read_withdrawn, ("lib-a@v1", "lib-a@v1 0.1.0", "lib-a v1 0.1.0 x", "lib-*@v1 1 x", "lib-a@ 1 x")),
            ("replace", channels.read_replace, ("lib-a", "lib-a@", "lib-a@*", "lib-a@v1", "lib-a@v1 0.1.0 x")),
        ):
            for line in lines:
                with self.subTest(kind=kind, line=line), self.assertRaisesRegex(ChannelError, "line 1 does not have the form"):
                    self.write(f"{kind}/{self.CHANNEL}.txt", line)
                    read(self.CHANNEL)
        self.write(f"replace/{self.CHANNEL}.txt", "lib-a@v1 1", "lib-a@v1 1")
        with self.assertRaisesRegex(ChannelError, "line 2: lib-a@v1 is there twice"):
            channels.read_replace(self.CHANNEL)
        for kind, read, rest in (("withdrawn", channels.read_withdrawn, "1 x"), ("replace", channels.read_replace, "1")):
            for again in ("lib-A@v1", "lib-a@1", "lib-a@v1.0.0"):
                self.write(f"{kind}/{self.CHANNEL}.txt", f"lib-a@v1 {rest}", f"{again} {rest}")
                with self.subTest(kind=kind, again=again), self.assertRaisesRegex(ChannelError, "line 2: .* is there twice"):
                    read(self.CHANNEL)
        self.write(f"replace/{self.CHANNEL}.txt", "app-a@v1 1")
        with self.assertRaisesRegex(ChannelError, "no source of this channel may bring app-a"):
            channels.read_replace(self.CHANNEL)

    def test_a_list_that_no_channel_reads(self):
        for name in ("demo/dependency-index.txt", self.CHANNEL, "dependency-indexes.txt"):
            path = self.write(f"withdrawn/{name}", "")
            with self.subTest(name), self.assertRaisesRegex(ChannelError, "belongs to no channel"):
                channels.read_withdrawn(self.CHANNEL)
            path.unlink()

    def test_the_lists_of_this_repository(self):
        with mock.patch.object(channels, "ROOT", REPOSITORY), mock.patch.object(channels, "read_channels", read_channels):
            for channel in {source.channel for source in read_channels().values()}:
                channels.read_withdrawn(channel)
                channels.read_replace(channel)


if __name__ == "__main__":
    unittest.main()

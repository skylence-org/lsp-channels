"""Tests of channels.py, and of the channels.json of this repository."""

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from channel_index import ChannelError  # noqa: E402
from channels import read_channels  # noqa: E402

DEMO = {"repository_id": 1, "workflow": ".github/workflows/build.yml", "artifact": "packs",
        "channel": "demo/dependency-indexes", "prefixes": ["lib-"], "ids": ["demo-std"]}
# The same packs, from another artifact.
TWIN = dict(DEMO, artifact="other-packs")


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
                         {"ruby": "ruby/dependency-indexes", "python": "python/dependency-indexes"})
        self.assertEqual({name: source.repository_id for name, source in sources.items()},
                         {"ruby": 1509999548, "python": 1509999303})
        self.assertTrue(sources["ruby"].may_bring("gem-rack"))
        self.assertFalse(sources["ruby"].may_bring("GEM-rack"))
        self.assertFalse(sources["ruby"].may_bring("gems"))
        self.assertTrue(sources["python"].may_bring("pypi-requests"))
        self.assertFalse(sources["python"].may_bring("pypy"))
        self.assertTrue(sources["python"].may_bring("python-stdlib-3.14"))
        self.assertFalse(sources["python"].may_bring("python-stdlib-3.1"))
        self.assertFalse(sources["python"].may_bring("gem-rack"))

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


if __name__ == "__main__":
    unittest.main()

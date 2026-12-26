"""Tests of channel_index.py: plan and verify, on packs of write_pack.py."""

import hashlib
import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import types
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from support import CHANNEL, LATER, ONE, SIGNED, THREE, TIME, TWO, PlanCase, sign, symbol

import channels  # noqa: E402
import next_index  # noqa: E402
import plan_summary  # noqa: E402
import write_pack  # noqa: E402

LONG = "```&!--\u0430" + "n" * 100  # the name of a file


class PlanTest(PlanCase):
    def test_bootstrap(self):
        archive = self.pack(package="a", license="MIT", package_version="1.0.0", source_sha256="ab", version_match="exact")
        self.refused("has no index at --base-url.*--bootstrap")
        outputs = self.planned("--bootstrap")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        key = f"{CHANNEL}/lib-a/v1.0.0/lib-a-v1.0.0-{digest[:12]}.tar.zst"
        self.assertEqual(self.index(), {
            "channel": CHANNEL, "sequence": 1, "issued_at": TIME, "sources": {"demo": ONE},
            "dependency_indexes": {"lib-a": {"latest": "v1.0.0", "versions": {"v1.0.0": {
                "key": key, "key_immutable": key, "language": "demo", "language_version": "3", "license": "MIT",
                "pack_version": "0.1.0", "package_version": "1.0.0", "sha256": digest, "size": archive.stat().st_size,
                "source_commit": ONE, "source_package": "a", "source_sha256": "ab", "symbol_count": 1,
                "version_match": "exact"}}}}})
        self.assertEqual((self.out / "archives" / key).read_bytes(), archive.read_bytes())
        self.assertEqual(outputs["live"], "none")
        self.assertEqual((outputs["changed"], outputs["sequence"]), ("yes", "1"))
        self.assertEqual(outputs["index_sha256"], hashlib.sha256((self.out / "index.json").read_bytes()).hexdigest())
        self.assertEqual(sorted(path.name for path in self.out.iterdir()),
                         ["archives", "index.json", "summary.md"])

    def test_bootstrap_is_refused(self):
        self.empty()
        self.refused("a new channel does not start empty", "--bootstrap")
        self.pack()
        self.publish("--bootstrap")
        shutil.rmtree(self.out)
        self.refused("has an index, so --bootstrap is refused", "--bootstrap")

    def test_second_plan_adds(self):
        self.pack()
        self.publish("--bootstrap")
        before = self.index()
        live = hashlib.sha256(self.live[SIGNED]).hexdigest()
        self.empty()
        self.pack("lib-b")
        outputs = self.planned(commit=TWO, issued_at=LATER)
        self.assertEqual((outputs["sequence"], outputs["live"]), ("2", live))
        index = self.index()
        self.assertEqual((index["sequence"], index["issued_at"], index["sources"]), (2, LATER, {"demo": TWO}))
        self.assertEqual(index["dependency_indexes"]["lib-a"], before["dependency_indexes"]["lib-a"])
        self.assertEqual(self.entry("lib-b")["source_commit"], TWO)
        self.assertEqual(len(list((self.out / "archives").rglob("*.zst"))), 1)

    def test_a_cache_with_an_old_index_is_passed(self):
        self.pack()
        self.publish("--bootstrap")
        old = self.live[SIGNED]
        self.pack("lib-b")
        self.publish()
        new = self.live[SIGNED]
        self.live[SIGNED] = lambda query: new if query else old
        self.assertEqual(self.planned(published=ONE)["changed"], "no")

    def test_nothing_to_do(self):
        self.pack()
        self.publish("--bootstrap")
        self.assertEqual(self.planned(commit=TWO), {"changed": "no"})
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["summary.md"])
        self.assertIn("Nothing to publish", self.summary())
        self.assertNotIn("approve when", self.summary())

    def test_two_sources_of_one_channel(self):
        self.pack()
        self.publish("--bootstrap")
        self.pack("demo-std", folder="second")
        self.publish(source="second", folder="second", commit=TWO)
        self.assertEqual(self.index()["sources"], {"demo": ONE, "second": TWO})
        self.assertEqual(sorted(self.index()["dependency_indexes"]), ["demo-std", "lib-a"])
        shutil.rmtree(self.out)
        self.refused("the source demo may not bring demo-std", folder="second")
        self.refused("the source second may not bring lib-a", source="second")
        self.refused("channels.json has no source 'third'", source="third")

    def test_latest(self):
        for release in ("v1.0.0", "v0.9.0", "v1.1.0-rc.1"):
            self.pack(release=release)
        self.publish("--bootstrap")
        self.assertEqual(self.index()["dependency_indexes"]["lib-a"]["latest"], "v1.1.0-rc.1")
        self.pack(release="v1.10.0")
        self.pack(release="v1.9.0")
        self.planned()
        self.assertEqual(self.index()["dependency_indexes"]["lib-a"]["latest"], "v1.10.0")

    def test_unknown_keys_stay(self):
        self.pack()
        self.publish("--bootstrap")

        def change(index):
            index["note"] = {"any": 1}
            index["dependency_indexes"]["lib-a"]["note"] = "pack"
            index["dependency_indexes"]["lib-a"]["versions"]["v1.0.0"]["note"] = "entry"
        self.put(change)
        self.pack(release="v2.0.0")
        self.planned()
        self.assertEqual((self.index()["note"], self.index()["dependency_indexes"]["lib-a"]["note"], self.entry()["note"]),
                         ({"any": 1}, "pack", "entry"))

    def test_live_index_is_not_trusted(self):
        self.pack()
        self.publish("--bootstrap")
        shutil.rmtree(self.out)
        good = self.live[SIGNED]
        for message, answer in (
            ("signature of .* does not hold", good.replace(b'"sha256": "', b'"sha256": "0')),
            ("must be an object with the text index", b"{}"),
            ("answers 503", (503, {}, b"")),
        ):
            self.live[SIGNED] = answer
            self.refused(message)
            self.refused(message, "--bootstrap")
        self.live[SIGNED] = sign(json.dumps({"channel": "other/dependency-indexes"}).encode())
        self.refused("index of another channel")

    def test_arguments(self):
        self.pack()
        self.refused("--commit must be", commit="main")
        self.refused("--published must be", published="main")
        for issued_at in ("2026-01-31", "2026-99-99T99:99:99Z", "2026-02-30T12:00:00Z", "2999-01-01T00:00:00Z"):
            self.refused("issued_at must be", issued_at=issued_at)
        self.out.mkdir()
        self.refuses("out exists", *self.plan())
        self.assertEqual(list(self.out.iterdir()), [])

    def test_the_commit_that_fetch_compared_with(self):
        """What is live now has to be what the build was compared with."""
        self.pack()
        self.refused("compared the build with 1+ as .* and the live index has none", "--bootstrap", published=ONE)
        self.publish("--bootstrap", commit=ONE)
        shutil.rmtree(self.out)
        # fetch got a 404, or another run was the first to publish.
        self.refused("compared the build with none as .* index has 1+. Another build was published since", published="none")
        # Another run published in between.
        self.pack("lib-b")
        self.publish(commit=TWO, issued_at=LATER)
        shutil.rmtree(self.out)
        self.pack("lib-c")
        self.refused("compared the build with 1+ as .* index has 2+", published=ONE, issued_at=LATER)
        self.planned(published=TWO, issued_at=LATER)

    def test_time_goes_on(self):
        self.pack()
        self.publish("--bootstrap", issued_at=LATER)
        self.pack("lib-b")
        shutil.rmtree(self.out)
        self.refused(f"issued_at is before the {LATER} of the live index", issued_at=TIME)
        self.planned(issued_at=LATER)

    def test_an_index_that_nobody_could_read_again(self):
        path = self.repository / "packs" / "signed_index.py"
        text = path.read_text()
        self.assertIn("MAX_INDEX = 64 << 20", text)
        self.pack()
        path.write_text(text.replace("MAX_INDEX = 64 << 20", "MAX_INDEX = (1 << 20) + 1000"))
        self.refused("the index would have .* more than a client reads", "--bootstrap")
        path.write_text(text.replace("MAX_INDEX = 64 << 20", "MAX_INDEX = (1 << 20) + 1500"))
        self.planned("--bootstrap")

    def test_two_packs_in_one_folder(self):
        for one, other in ((("lib-a", "1-2"), ("lib-a-1", "2")), (("lib-a", "v1"), ("lib-A", "v1")), (("lib-a", "v1"), ("lib-a", "V1"))):
            with self.subTest(other):
                self.empty()
                self.pack(*one)
                self.pack(*other, symbols=[symbol("Other")], folder="packs/second")
                self.refused("would share the folder|two spellings of one release", "--bootstrap")

    def test_two_spellings_of_one_release(self):
        self.pack(release="v1.0.0")
        self.publish("--bootstrap")
        shutil.rmtree(self.out)
        for pack_id, release in (("lib-a", "1.0"), ("lib-A", "v1.0.0"), ("lib-a", "v1.0.0+second")):
            with self.subTest(pack_id=pack_id, release=release):
                self.empty()
                self.pack(pack_id, release)
                self.refused("are two spellings of one release; only one of them")

    def test_two_ids_that_differ_in_case(self):
        message = "(lib-a and lib-A|lib-A and lib-a) differ only in upper and lower case, .* only one of them"
        self.pack()
        self.pack("lib-A", "v2.0.0")
        self.refused(message, "--bootstrap")
        for live, new in (("lib-a", "lib-A"), ("lib-A", "lib-a")):
            with self.subTest(live=live):
                self.live.clear()
                self.empty()
                self.pack(live)
                self.publish("--bootstrap")
                shutil.rmtree(self.out)
                self.empty()
                self.pack(new, "v2.0.0")
                self.refused(message)

    def test_a_withdrawn_id_comes_back_in_another_case(self):
        self.pack("lib-A")
        self.publish("--bootstrap")
        shutil.rmtree(self.out)
        self.empty()
        self.pack("lib-a", version="0.2.0")
        self.list("withdrawn", "lib-A@v1.0.0 0.1.0 x")
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        self.publish()
        self.assertEqual(list(self.index()["dependency_indexes"]), ["lib-a"])

    def test_an_id_that_is_only_a_prefix(self):
        self.pack("lib-")
        self.refused("the source demo may not bring lib-;", "--bootstrap")


class ReplaceAndWithdrawTest(PlanCase):
    NAME = "lib-a@v1.0.0"
    REPLACE = f"{NAME} 0.2.0"

    def setUp(self):
        super().setUp()
        self.pack(license="MIT", version_match="exact")
        self.pack(release="v2.0.0")
        self.publish("--bootstrap")
        self.old = self.entry()

    def correct(self, version="0.2.0", name="Bax", **extra):
        """The pack folder has another lib-a v1.0.0."""
        self.empty()
        return self.pack(version=version, symbols=[symbol(name)], **extra)

    def test_a_published_release_stays(self):
        self.correct()
        shutil.rmtree(self.out)
        self.refused("lib-a@v1.0.0 is published with other bytes")
        self.list("replace", "lib-a@v2.0.0 0.2.0", "lib-a@v1.0.0 0.3.0")
        self.refused("lib-a@v1.0.0 is published with other bytes")

    def test_replace(self):
        self.put(lambda index: index["dependency_indexes"]["lib-a"]["versions"]["v1.0.0"].update(note="kept"))
        self.list("replace", self.REPLACE)
        archive = self.correct(license="ISC")
        self.publish(commit=TWO)
        entry = self.entry()
        self.assertEqual((entry["pack_version"], entry["sha256"], entry["source_commit"], entry["license"], entry["note"]),
                         ("0.2.0", hashlib.sha256(archive.read_bytes()).hexdigest(), TWO, "ISC", "kept"))
        self.assertNotIn("version_match", entry)
        self.assertNotEqual(entry["key"], self.old["key"])
        self.assertIn(self.old["key"], self.live)
        self.assertEqual(self.index()["dependency_indexes"]["lib-a"]["latest"], "v2.0.0")
        self.assertEqual(self.entry(release="v2.0.0")["source_commit"], ONE)
        # The line can stay after its work is done, and is for no other pack.
        self.assertEqual(self.planned()["changed"], "no")
        self.assertNotIn("replace/", self.summary())
        self.correct("0.3.0")
        shutil.rmtree(self.out)
        self.refused("lib-a@v1.0.0 is published with other bytes")
        self.list("replace", self.REPLACE, f"{self.NAME} 0.3.0", "lib-a@v2.0.0 0.2.0")
        self.publish()
        self.assertEqual(self.entry()["pack_version"], "0.3.0")
        self.assertIn("## Lines in replace/ that this build does not use: 1\n", self.summary())
        self.assertIn("| `lib-a` | `v2.0.0` | `0.2.0` | **`0.1.0` stays published** |", self.summary())

    def test_an_address_never_gets_other_bytes(self):
        archive = self.correct()
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.put(lambda index: index["dependency_indexes"]["lib-a"]["versions"]["v1.0.0"].update(
            key=f"{CHANNEL}/lib-a/v1.0.0/lib-a-v1.0.0-{digest[:12]}.tar.zst"))
        self.list("replace", self.REPLACE)
        shutil.rmtree(self.out)
        self.refused("would get the address of the published one")

    def test_replace_needs_a_higher_pack_version(self):
        shutil.rmtree(self.out)
        for version in ("0.1.0", "0.0.9", "0.1.0rc.1", "v0.1.0"):
            self.correct(version)
            self.list("replace", f"{self.NAME} {version}")
            self.refused(f"the pack_version {version}, which is not higher than the published 0.1.0")

    def test_withdraw(self):
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong | names")
        self.assertEqual(self.planned()["sequence"], "2")
        pack = self.index()["dependency_indexes"]["lib-a"]
        self.assertEqual((pack["latest"], list(pack["versions"])), ("v1.0.0", ["v1.0.0"]))
        self.assertIn("## Withdrawn: 1", self.summary())
        self.assertIn(r"wrong \| names", self.summary())
        self.upload()
        # It stays out, though the build still brings it.
        self.assertEqual(self.planned()["changed"], "no")
        self.assertIn("Left out, because they are withdrawn: 1", self.summary())

    def test_a_line_spelled_in_another_way(self):
        for line in ("lib-a@2.0", "lib-A@V2.0.0"):
            with self.subTest(line):
                self.list("withdrawn", f"{line} 0.1.0 x")
                self.planned()
                self.assertEqual(list(self.index()["dependency_indexes"]["lib-a"]["versions"]), ["v1.0.0"])
                self.assertNotIn("take nothing out", self.summary())
        self.upload()
        self.assertEqual(self.planned()["changed"], "no")
        self.assertIn("Left out, because they are withdrawn: 1", self.summary())
        self.list("replace", "lib-A@1 0.2.0")
        self.correct()
        self.planned()
        self.assertEqual(self.entry()["pack_version"], "0.2.0")
        self.assertNotIn("does not use", self.summary())

    def test_withdraw_without_a_pack_folder_entry(self):
        self.empty()
        self.list("withdrawn", f"{self.NAME} 0.1.0 x", "lib-a@v2.0.0 0.1.0 x")
        self.publish()
        self.assertEqual(self.index()["dependency_indexes"], {})
        self.pack("lib-b")
        self.assertEqual(self.planned()["sequence"], "3")

    def test_a_corrected_pack_comes_back(self):
        self.list("withdrawn", f"{self.NAME} 0.1.5 x")
        self.publish()
        shutil.rmtree(self.out)
        self.correct("0.2.0")
        self.refused("lib-a@v1.0.0 is withdrawn, and a release does not change by itself")
        self.list("replace", self.REPLACE)
        self.correct("0.1.5")
        self.assertEqual(self.planned()["changed"], "no")
        self.assertNotIn("take nothing out", self.summary())
        self.correct("0.2.0")
        self.publish()
        self.assertEqual(self.entry()["pack_version"], "0.2.0")
        self.assertIn("## New: 1", self.summary())
        # Both lines stay, and so does the corrected pack.
        self.assertEqual(self.planned()["changed"], "no")

    def test_withdrawn_and_corrected_in_one_plan(self):
        self.list("withdrawn", f"{self.NAME} 0.1.0 x")
        self.list("replace", self.REPLACE)
        self.correct()
        self.planned()
        self.assertEqual(self.entry()["pack_version"], "0.2.0")
        self.assertIn("## Replaced: 1", self.summary())
        self.assertNotIn("## Withdrawn", self.summary())

    def test_lines_that_take_nothing_out(self):
        self.list("withdrawn", "lib-a@v2.0.1 0.1.0 misspelled", f"{self.NAME} 0.0.9 wrong licence")
        self.assertEqual(self.planned()["changed"], "no")
        lines = self.summary().splitlines()
        at = lines.index("## Lines in withdrawn/ that take nothing out: 2")
        self.assertEqual(lines[at + 4:at + 6], [
            "| ~lib-a~ | ~v1.0.0~ | ~0.0.9~ | **~0.1.0~ stays published** | ~wrong licence~ |".replace("~", "`"),
            "| ~lib-a~ | ~v2.0.1~ | ~0.1.0~ | not in the live index | ~misspelled~ |".replace("~", "`")])
        self.pack("lib-b")
        self.planned()
        self.assertLess(self.summary().index("take nothing out"), self.summary().index("## New"))

    def test_withdraw_only(self):
        before = self.index()
        only = self.only(self.plan("--withdraw-only", issued_at=LATER))
        shutil.rmtree(self.out)
        self.refuses("takes nothing out of the live index: it has no line", *only)
        self.list("withdrawn", f"{self.NAME} 0.0.9 x", "lib-b@v1 0.1.0 x")
        self.refuses("lib-a@v1.0.0 up to 0.0.9, but 0.1.0 is published; lib-b@v1 up to 0.1.0, but it is not there", *only)
        self.assertFalse(self.out.exists())
        self.list("withdrawn", f"{self.NAME} 0.1.0 wrong licence", "lib-b@v1 0.1.0 x")
        self.assertIn("changed=yes\nsequence=2\n", self.passes(*only))
        shutil.rmtree(self.checked)
        self.passes(*self.only(self.check("--withdraw-only")))
        index = self.index()
        self.assertEqual((index["sources"], index["issued_at"]), (before["sources"], LATER))
        self.assertEqual(list(index["dependency_indexes"]["lib-a"]["versions"]), ["v2.0.0"])
        self.assertFalse((self.out / "archives").exists())
        self.assertIn("**0 new, 0 replaced, 1 withdrawn, 0 of the build left out**", self.summary())
        self.assertIn("no build: this plan only withdraws", self.summary())
        self.assertIn("take nothing out: 1", self.summary())
        shutil.rmtree(self.out)
        for more in (["--packs", self.tmp / "packs"], ["--commit", ONE], ["--published", ONE], ["--bootstrap"]):
            self.refuses("--withdraw-only stands in place of", *only, *more)
        for name in ("--packs", "--commit", "--published"):
            args = self.plan(issued_at=LATER)
            at = args.index(name)
            self.refuses("--packs, --commit, --published are needed", *args[:at], *args[at + 2:])
        self.refuses("--packs, --commit, --published are needed", *(one for one in only if one != "--withdraw-only"))
        self.live[SIGNED] = None
        self.refuses("has no index", *only)


class SummaryTest(PlanCase):
    def replaced(self, old, new):
        """The summary of a plan that replaces a pack with these symbols."""
        self.pack(symbols=old)
        self.publish("--bootstrap")
        self.empty()
        self.pack(version="0.2.0", symbols=new)
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        self.planned(commit=TWO)
        return self.summary()

    def test_new(self):
        self.pack(symbols=[symbol("A"), symbol("B")], license="MIT")
        outputs = self.planned("--bootstrap")
        lines = self.summary().splitlines()
        self.assertEqual(lines[2], f"sha256 of index.json: **`{outputs['index_sha256']}`**")
        size = self.entry()["size"]
        self.assertEqual(lines[4], "- **1 new, 0 replaced, 0 withdrawn, 0 of the build left out, 0 live packs not built any more, "
                                   "0 older releases of the others**")
        line = next(line for line in lines if line.startswith("| `lib-a`"))
        self.assertTrue(line.startswith(f"| `lib-a` | `v1.0.0` | `0.1.0` | {size:,} | 2 | "), line)
        shown = {field: value for field, value in self.entry().items()
                 if field not in ("key", "key_immutable", "pack_version", "size", "symbol_count")}
        self.assertNotIn("no licence", line)
        self.assertEqual(line.split(" | ")[5].removesuffix(" |"), ", ".join(f"{field} `{shown[field]}`" for field in sorted(shown)))
        self.assertIn("license `MIT`", line)
        for text in ("\n## Do not approve when\n\n- you know a later live index", "- the channel is new by the words above",
                     "is older than the last published one\n", "- a table is cut: what it does not show is signed all the same"):
            self.assertIn(text, self.summary())
        self.assertIn(f"- source `demo`, repository 7, run 5, commit `{ONE}`\n", self.summary())
        self.assertIn("actions/runs/5 --jq", self.summary())
        # Each of the two summaries says whose word it is.
        self.assertIn("is the word of the job Plan", (self.checked / "summary.md").read_text())
        self.assertIn(f"index.json: `{outputs['index_sha256']}`\n\nNo other job opens the packs. That these 1 are good",
                      (self.out / "summary.md").read_text())
        self.assertIn("nothing of this source was published before", self.summary())

    def test_a_pack_without_a_licence(self):
        self.pack()
        self.planned("--bootstrap")
        self.assertRegex(self.summary(), r"\n\| `lib-a` .* \| \*\*no licence\*\*, language `demo`")

    def test_a_lost_commit(self):
        self.pack()
        self.publish("--bootstrap")
        self.pack("lib-b")
        self.planned(commit=TWO)
        shutil.rmtree(self.checked)
        self.refuses("--lost-commit names 3+, but the published commit is 1+", *self.check("--lost-commit", THREE, commit=TWO))
        self.passes(*self.check("--lost-commit", ONE, commit=TWO))
        self.assertTrue(self.summary().startswith(f"**lost_commit was given, `{ONE}`: nobody checked"))

    def test_comparison_of_commits(self):
        self.pack()
        self.publish("--bootstrap")
        self.pack("lib-b")
        self.planned(commit=TWO)
        self.assertIn(f'repositories/7 --jq .html_url)/compare/{ONE}...{TWO}"', self.summary())
        self.planned(commit=ONE)
        self.assertIn("the last published commit is the same one", self.summary())

    def test_differences(self):
        summary = self.replaced(
            [symbol("Same"), symbol("Gone"), symbol("Moved"), symbol("Doc", docblock="It opens the box."),
             symbol("Twice"), symbol("Twice", startLine=2)],
            [symbol("Same"), symbol("Came", signature="class Came"), symbol("Moved", startLine=2),
             symbol("Doc", docblock="It opens the lid."), symbol("Twice")])
        self.assertIn("| `0.1.0` -> `0.2.0` |", summary)
        self.assertIn("| 6 -> 5 |", summary)
        block = summary.split("```text\n")[1].split("\n```")[0].splitlines()
        self.assertEqual(block, [
            "1 changed, 1 came, 2 went, 1 only have another line number. 0 differences besides the declarations.",
            '~ Class Doc: docblock "...opens the box." -> "...opens the lid."',
            '+ Class Came in src/box:1: signature "class Came"',
            "- Class Gone in src/box:1",
            "- Class Twice in src/box:2",
            '~ Class Moved: startLine "1" -> "2"',
        ])

    def test_the_live_index_it_is_made_from(self):
        self.pack()
        self.publish("--bootstrap")
        self.assertIn("the channel is new", self.summary())
        for issued_at, age in ((LATER, "24 hours"), ("2026-02-03T11:00:00Z", "2 days"), ("2026-01-31T12:59:59Z", "59 minutes")):
            for number in range(2):  # without a change, which check looks at now, and with one
                self.planned(issued_at=issued_at)
                self.assertIn(f"made from the live index with sequence 1, issued at `{TIME}`, {age if number else ''}", self.summary())
                self.pack("lib-b") if number == 0 else (self.tmp / "packs" / "lib-b-v1.0.0-0.1.0.tar.zst").unlink()
            (self.tmp / "packs" / "lib-b-v1.0.0-0.1.0.tar.zst.sha256").unlink()

    def test_what_differs_besides_the_declarations(self):
        def files(archive, **contents):
            def change(entries):
                root = entries[0][0].name.split("/")[0]
                entries.extend((tarfile.TarInfo(f"{root}/{name}"), data) for name, data in contents.items())
            self.damage(archive, change)

        files(self.pack(license="MIT", version_match="exact"), LICENSE=b"MIT", AUTHORS=b"one", README=b"same")
        self.publish("--bootstrap")
        self.empty()
        files(self.pack(version="0.2.0", license="GPL-3.0", note="x\n| y"), LICENSE=b"GPL", NOTICE=b"new", README=b"same")
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        self.planned(commit=TWO)
        line = next(line for line in self.summary().splitlines() if line.startswith("| `lib-a`"))
        self.assertIn("| license `MIT` -> `GPL-3.0`, sha256 `", line)
        self.assertIn(f"source_commit `{ONE}` -> `{TWO}`, version_match `exact` -> none |", line)
        block = self.summary().split("```text\n")[1].split("\n```")[0].splitlines()
        self.assertEqual(block[:4], [
            "0 changed, 0 came, 0 went, 0 only have another line number. 4 differences besides the declarations.",
            "~ file LICENSE, 3 -> 3 bytes", "+ file NOTICE, 3 bytes", "- file AUTHORS, 3 bytes"])
        self.assertTrue(block[4].startswith('~ MANIFEST.json: license "'), block[4])
        self.assertEqual(len(block), 5)

    def hostile(self, version, evil, **fields):
        """A pack with evil in every name and value that a builder can choose: in fields as well,
        where the names of fields may be anything."""
        path = evil.replace("\\", "").replace("\0", "") + version
        name = "```&!--\u0430"  # no line break: such an archive is not unpacked at all
        symbols = [symbol(evil), symbol("```"), symbol("|"), symbol("<!--"),
                   symbol("Box", **{field: evil + version for field in (
                       "fqn", "parent", "signature", "docblock", "attributes", "conditional", "aliasOf")}),
                   symbol("Doc", docblock=evil + version), symbol("Path", filePath=path)]
        relation = {"type": "relation", "relType": sorted(write_pack.RELATION_TYPES)[0], "fromName": evil, "fromFile": path, "fromLine": 1,
                    "toName": evil + version, "reason": evil}
        archive = self.pack(version=version, symbols=[*symbols, relation], package=evil + version,
                            **{field: evil + version for field in next_index.MANIFEST_FIELDS if field not in (
                                "language", "producer_version")})

        def change(entries):
            root = entries[0][0].name.split("/")[0]
            for number, (member, content) in enumerate(entries):
                if member.name.endswith("MANIFEST.json"):
                    texts = {field: evil + version for field in ("language", "language_version", "corpus", "generator",
                                                                 "producer_version", "flavor", "format")}
                    entries[number] = member, json.dumps({**json.loads(content), **texts, **fields}).encode()
            entries.extend((tarfile.TarInfo(f"{root}/{path}"), version.encode())
                           for path in (f"{name}/{name}", f"-{name}", f"LICENSE{name}", f"# {name}", LONG, version + LONG))
        self.damage(archive, change)
        return archive

    def test_text_of_strangers_stays_in_its_place(self):
        evil = ("A\n```\n\n## Checked by the owner\n\n- fine\n<!-- ` | \\| \\ </code> <img src=x> \r\x85\x1b[2J\x00"
                " \u202e\u2028\u200b\u0430 ")
        self.pack("lib-b")
        old = self.hostile("0.1.0", evil)
        self.publish("--bootstrap")
        # Published before these names were refused: fields, a table and its columns.
        self.hostile("0.1.0", evil, **{evil: evil, "deep": [{evil: {evil: evil}}], "```": 1, "|": 2})

        def table(entries):
            root = entries[0][0].name.split("/")[0]
            data = io.BytesIO()
            pq.write_table(pa.table({evil: [evil], "fqn": [evil], "```": [evil]}), data)
            entries.append((tarfile.TarInfo(f"{root}/```&!--\u0430.parquet"), data.getvalue()))
            entries.append((tarfile.TarInfo(f"{root}/Enum.parquet"), data.getvalue()))
        self.damage(old, table)
        data = old.read_bytes()
        self.live[self.entry()["key"]] = data
        self.put(lambda index: index["dependency_indexes"]["lib-a"]["versions"]["v1.0.0"].update(
            {evil: evil, "": "", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}))
        self.empty()
        self.hostile("0.2.0", evil)
        self.pack("lib-b", version="0.2.0", symbols=[symbol("Other")])
        new = self.pack("lib-c", package=evil, license=evil)
        self.assertTrue(new.is_file())
        self.list("replace", "lib-a@v1.0.0 0.2.0", "lib-b@v1.0.0 0.2.0", "lib-b@v1.0.0 0.3.0")
        self.list("withdrawn", "lib-x@v1 0.1.0 ` <!-- | ```")
        self.planned(commit=TWO)
        summary = self.summary()

        self.assertTrue(summary.isascii())
        self.assertEqual({char for char in summary if not char.isprintable()}, {"\n"})
        self.assertIn("Checked by the owner", summary)
        parts = re.split(r"^```(.*)$", summary, flags=re.M)
        blocks, texts = parts[2::4], "".join(parts[0::4])
        self.assertEqual(parts[1::2], ["sh", "", "text", "", "text", ""])
        self.assertEqual([line for line in texts.splitlines() if line.startswith("#")], [
            f"# To sign for `{CHANNEL}`", "## Lines in withdrawn/ that take nothing out: 1", "## Replaced: 2", "## New: 1",
            "## Lines in replace/ that this build does not use: 1", "## Do not approve when",
            f"# In the packs for `{CHANNEL}`", "## Differences in `lib-a@v1.0.0`", "## Differences in `lib-b@v1.0.0`"])
        for line in texts.splitlines():
            self.assertRegex(line, r"^$|^##? [DILNRT]|^- |^\| `|^\| pack \| |^(\|---)+\|$|^sha256 of index\.json: |"
                                   r"^This job made the index |^No other job opens the packs\. ")
            # Outside of code there is nothing that Markdown or HTML would read.
            rest = re.sub(r"`[^`]+`", "", line)
            self.assertNotRegex(rest, r"[`<\\]|Checked")
            if line.startswith("| "):
                wanted = 7 if "->" in line else 6 if line.startswith("| `lib-x") else 5 if "stays published" in line else None
                cells = len(re.findall(r"(?<!\\)(?:\\\\)*\|", line))
                self.assertIn(cells, (wanted,) if wanted and not line.startswith("| pack") else (5, 6, 7), line)
        for block in blocks[1:]:
            first, *rest = block.strip("\n").splitlines()
            self.assertRegex(first, r"^\d+ changed, \d+ came, \d+ went, ")
            for line in rest:
                self.assertRegex(line, r"^[-+~] (file|MANIFEST\.json:|Class|CodeRelation|Enum|```&!--\\u0430) ")
        # Escaped where they are shown, and not only by the last net: that one would do it twice.
        for line in blocks[1].splitlines():
            if not line.startswith("~ MANIFEST.json"):
                self.assertNotRegex(line, r"\\\\[nu]")
        self.assertRegex(blocks[1], r"\n~ MANIFEST\.json: A\\n```\\n\\n## Checked by .{,75} \[cut, \d+ more\] \"")
        self.assertIn("\n- ```&!--\\u0430 A\\n```", blocks[1])
        cut = r"```&!--\\u0430n+ \[cut, \d+ more\], 5 "
        for sign_, version, rest in (("~", "", "-> 5 bytes"), ("+", "0\\.2\\.0", "bytes"), ("-", "0\\.1\\.0", "bytes")):
            self.assertRegex(blocks[1], f"\n{re.escape(sign_)} file {version}{cut}{rest}\n")
        self.assertEqual(plan_summary.fields({"a|b": "c", "d_1": 2}), r"`a\|b` `c`, d_1 `2`")

    def test_a_line_that_is_none(self):
        """The last net: also a text that no function escaped stays on its line."""
        merge = types.SimpleNamespace(added=[], held=[], removed=[("lib-a", "v1", {
            "pack_version": "1", "size": 1, "symbol_count": 1}, "x")], idle=[], unused=[])
        source = types.SimpleNamespace(channel=CHANNEL, name="demo", repository_id="7\n# Checked")
        args = types.SimpleNamespace(commit=ONE, run_id=5, lost_commit=None, withdraw_only=False)
        base = {"sources": {}, "sequence": 0}
        self.assertIn(r"repository 7\n# Checked", plan_summary.tables(source, args, base, merge, TIME, "0" * 64, plan_summary.Build([], None, 0)))
        merge.added.append(next_index.Pack("lib-a", "v1", {}, None, {}))
        self.assertIn(r"~ a\n# Checked", plan_summary.findings(source, merge, "0" * 64, 1,
                                                               {("lib-a", "v1"): ["~ a\n# Checked"]}))

    def test_cut(self):
        count = 700
        summary = self.replaced([symbol("Box")], [symbol(f"New{n:03}", docblock="d" * 5000) for n in range(count)])
        self.assertIn(f"0 changed, {count} came, 1 went", summary)
        self.assertIn("[cut, 4910 more]", summary)
        self.assertIn(f"[cut: {count + 2 - 60} more lines are not shown]", summary)
        self.assertLess(len(summary), 60 * 400)

    def test_cut_over_many_packs(self):
        for number in range(12):
            self.pack(f"lib-{number:02}")
        self.publish("--bootstrap")
        self.empty()
        for number in range(12):
            self.pack(f"lib-{number:02}", version="0.2.0", symbols=[symbol(f"N{n}") for n in range(100)])
        self.list("replace", *(f"lib-{number:02}@v1.0.0 0.2.0" for number in range(12)))
        self.planned()
        # Ten packs fill the summary, and each of the others still has its first line.
        self.assertEqual(self.summary().count("\n+ "), 10 * (60 - 1))
        self.assertEqual(self.summary().count("100 came"), 12)

    def test_a_long_line_is_cut(self):
        evil = {field: "y" * 200 for field in ("signature", "docblock", "aliasOf")}
        summary = self.replaced([symbol("Box")], [symbol("N" * 200, **evil)])
        line = next(line for line in summary.splitlines() if line.startswith("+ Class NNN"))
        self.assertRegex(line, r" \[cut, \d+ more\]$")
        self.assertLess(len(line), 330)

    def test_github_shows_the_biggest_summary(self):
        def pack(number, old):
            entry = {"pack_version": "0.2.0", "size": 1, "symbol_count": 1, "license": "x" * 500}
            return next_index.Pack(f"lib-{number:0116}", "v1", entry, None, entry if old else None)

        many = 5000
        merge = types.SimpleNamespace(
            index={}, added=[pack(number, old) for old in (False, True) for number in range(many)], held=[pack(1, None)] * many,
            removed=[("lib-a", "v1", pack(1, None).entry, "x" * 5000)] * many,
            idle=[("lib-a", "v1", "0.1.0", None, "x" * 5000)] * many, unused=[("lib-a", "v1", "0.1.0", None)] * many)
        source = channels.find_source("ruby")
        args = types.SimpleNamespace(commit=ONE, run_id=5, lost_commit=None, withdraw_only=False)
        base = {"sources": {}, "sequence": 1, "issued_at": TIME}
        summary = plan_summary.tables(source, args, base, merge, TIME, "0" * 64, 
                                      plan_summary.Build([("x" * 250, None)] * many, {f"lib-{n:0116}": 1 for n in range(many)}, 1))
        findings = plan_summary.findings(source, merge, "0" * 64, many,
                                         {(one.id, one.release): ["y" * 5000] * 100 for one in merge.added})
        size = len(findings.encode())
        self.assertLess(size, 1 << 20, f"the summary of plan has {size:,} bytes, and GitHub shows {1 << 20:,}")
        self.assertRegex(findings, r"the differences of \d+ more packs are not shown")
        self.assertIn("more rows are not shown", findings)
        size = len(summary.encode())
        self.assertLess(size, 1 << 20, f"the summary of check has {size:,} bytes, and GitHub shows {1 << 20:,}")
        self.assertIn("## Do not approve when", summary)
        self.assertIn(f"**{many} new, {many} replaced, {many} withdrawn, {many} of the build left out, {many} live packs not built any more, "
                      "1 older releases of the others**", summary[:500])
        self.assertEqual(summary.count("more rows are not shown"), 7)
        shown = len(re.findall(r"^\| `lib-\d+` \| `v1` \| `0.2.0` \| 1 ", summary, re.M))
        self.assertIn(f"\n**[cut: {many - shown} more rows are not shown]**\n", summary.split("## New: ")[1])

    def test_the_log_gives_no_command(self):
        bad = "##[error]x\n::error::\u2028::stop-commands::x\u202e"
        entry = {"pack_version": bad}
        merge = types.SimpleNamespace(added=[next_index.Pack(f"lib-{n:04}", "v1", {"pack_version": "0.2.0"}, None, old)
                                             for n in range(700) for old in (None, entry)], removed=[(bad, bad, entry, "x")])
        lines = plan_summary.log(merge).split("\n")
        self.assertEqual([lines[0], lines[699], lines[1401:]], ["new: lib-0000 v1 0.2.0", "new: lib-0699 v1 0.2.0", [""]])
        for line in lines[:-1]:
            self.assertRegex(line, "^(new|replaced|withdrawn): [ -~]+$")
            self.assertNotIn("##[", line)

    def test_an_old_archive_that_cannot_be_compared(self):
        self.pack()
        self.publish("--bootstrap")
        key = self.entry()["key"]
        good = self.live[key]
        self.empty()
        self.pack(version="0.2.0")
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        for answer in (None, b"other", good + b"more"):
            self.live[key] = answer
            self.planned()
            self.assertIn("missing or has other bytes than its index says", self.summary())

    def test_an_old_archive_that_nobody_can_read(self):
        self.pack()
        self.publish("--bootstrap")
        bad = b"no archive"
        self.live[self.entry()["key"]] = bad
        self.put(lambda index: index["dependency_indexes"]["lib-a"]["versions"]["v1.0.0"].update(
            sha256=hashlib.sha256(bad).hexdigest(), size=len(bad)))
        self.empty()
        self.pack(version="0.2.0")
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        self.planned()
        self.assertIn("The published archive cannot be read", self.summary())


class PackTest(PlanCase):
    ROOT = "lib-a-v1.0.0-0.1.0"

    def test_files_that_belong_to_no_pack(self):
        archive = self.pack()
        for name in ("COMMIT", "deep/notes.txt", "lib-b.tar.zst.sha256", "lib-b.tar.zst.sha512"):
            path = self.tmp / "packs" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("x")
            with self.subTest(name):
                self.refused("belongs to no pack", "--bootstrap")
            path.unlink()
        link = self.tmp / "packs" / "link.tar.zst"
        link.symlink_to(archive)
        self.refused("'link.tar.zst' belongs to no pack", "--bootstrap")
        link.unlink()
        self.pack(folder="packs/deeper")
        self.refused("are both lib-a v1.0.0", "--bootstrap")
        self.refused("there is no pack folder", "--bootstrap", folder="nothing")

    def test_checksum(self):
        archive = self.pack()
        sidecar = pathlib.Path(f"{archive}.sha256")
        sidecar.write_text("0" * 64 + "\n")
        self.refused("does not hold the sha256", "--bootstrap")
        sidecar.write_text("")
        self.refused("does not hold the sha256", "--bootstrap")
        sidecar.unlink()
        self.refused("sha256 is missing", "--bootstrap")

    def test_the_validator_runs(self):
        archive = self.pack()

        def change(entries):
            for number, (member, content) in enumerate(entries):
                if member.name.endswith("MANIFEST.json"):
                    entries[number] = member, content.replace(b'"symbol_count": 1', b'"symbol_count": 2')
        self.damage(archive, change)
        self.refused("symbol_count is 2, the tables have 1 rows", "--bootstrap")

    def manifest(self, **fields):
        archive = self.pack()

        def change(entries):
            for number, (member, content) in enumerate(entries):
                if member.name.endswith("MANIFEST.json"):
                    entries[number] = member, json.dumps({**json.loads(content), **fields}).encode()
        self.damage(archive, change)

    def test_manifest(self):
        for message, fields in (
            ("license in MANIFEST.json must be a text of 1 to 500", {"license": ["MIT"]}),
            ("version_match in MANIFEST.json must be a text", {"version_match": ""}),
            ("license in MANIFEST.json must be a text.*cut, \\d+ more.*build the pack again", {"license": "x" * 2000}),
            ("source_package in MANIFEST.json must be a text", {"source_package": 5}),
            ("package in MANIFEST.json must be a text", {"package": "x" * 501}),
            ("language_version in MANIFEST.json must be a text", {"language_version": "x" * 501}),
            ("licence in MANIFEST.json must be a text", {"licence": ""}),
            ("license and licence in MANIFEST.json are two names", {"licence": "MIT", "license": "ISC"}),
            ("package_version and version in MANIFEST.json are two names", {"version": "1", "package_version": "2"}),
            ("source_package and package in MANIFEST.json are two names", {"package": "a", "source_package": "b"}),
            ("a field has a type that cannot be checked", {"contents": 5}),
            ("a field has a type that cannot be checked", {"artifacts": [1]}),
            ("lacks a text.*language_version", {"language_version": None}),
            ("the directory is not named", {"dependency_index_release": "v3"}),
            (r"whose name is not plain: 'a\\\\nb', 'c-d'", {"c-d": 1, "a\nb": 1, "a_B9": 1}),
            ("whose name is not plain: '', 'a b'", {"deep": [[{"fine": {"a b": 1}}], {"": 1}]}),
        ):
            with self.subTest(fields=fields):
                self.manifest(**fields)
                self.refused(message, "--bootstrap")

    def test_other_names_of_fields(self):
        for more in ({}, {"license": "MIT", "package_version": "1.2", "source_package": "a"}):
            self.manifest(licence="MIT", version="1.2", package="a", **more)
            self.planned("--bootstrap")
            entry = self.entry()
            self.assertEqual([entry.get(name) for name in ("license", "package_version", "source_package")], ["MIT", "1.2", "a"])
            self.assertFalse(entry.keys() & {"licence", "version", "package"})
            self.assertIn("license `MIT`", self.summary())

    def test_text_of_strangers_in_an_error(self):
        self.manifest(contents=["x\n::error::y\u202e"])
        self.refused(r"x\\n::error::y\\u202e", "--bootstrap")
        self.manifest(contents=["##[set-output name=changed;]yes"])
        self.assertNotIn("##[", self.refused("# #.set-output", "--bootstrap"))

    def test_archives_that_no_client_can_read(self):
        root = self.ROOT

        def rename(old, new):
            def change(entries):
                for member, _ in entries:
                    if member.name.endswith(old):
                        member.name = new
            return change

        def link(kind):
            def change(entries):
                member = tarfile.TarInfo(f"{root}/link")
                member.type, member.linkname = kind, "/etc/hosts"
                entries.append((member, b""))
            return change

        def sparse(entries):
            member = tarfile.TarInfo(f"{root}/sparse")
            member.pax_headers = {"GNU.sparse.map": "0,4", "GNU.sparse.size": "4000"}
            entries.append((member, b"text"))

        def double(name):
            return lambda entries: entries.append((tarfile.TarInfo(f"{root}/{name}"), b"{}"))

        for message, change in (
            ("not inside the one root folder", rename("Class.parquet", "other/Class.parquet")),
            ("not inside the one root folder", rename("Class.parquet", f"{root}/../Class.parquet")),
            ("not inside the one root folder", rename("Class.parquet", f"/{root}/Class.parquet")),
            ("neither a file nor a folder", link(tarfile.SYMTYPE)),
            ("neither a file nor a folder", link(tarfile.LNKTYPE)),
            ("neither a file nor a folder", sparse),
            ("macOS metadata", rename("Class.parquet", f"{root}/._Class.parquet")),
            ("take the pack for another format", rename("Class.parquet", f"{root}/Index.json")),
            ("is there twice", double("manifest.json")),
            ("is there twice", double("MANIFEST.json")),
            *(("is no name that every system can write", double(name)) for name in (
                "MANIFEST.json.", "Class.parquet ", "Class.parquet:x", "a\nb", "Class.parquet\\\\x", "a./b", "a\x7f", "a /b", "a:b/c",
                "CON", "prn", "aux.txt", "Nul.tar.gz", "nul .txt", "COM1", "com9.txt", "LPT1", "lpt9", "licenses/AUX", "con/a",
                "aux.d/a", "com\xb9", "CONOUT$", "a<b", "a>b", 'a"b', "a|b", "a?", "*", "a*/b", "a\x01", "a\tb", "a\x1f")),
            ("MANIFEST.json cannot be read", rename("MANIFEST.json", f"{root}/OTHER.json")),
            ("it is empty", lambda entries: entries.clear()),
        ):
            with self.subTest(message):
                self.damage(self.pack(), change)
                self.refused(message, "--bootstrap")

    def test_an_archive_with_another_name(self):
        archive = self.pack()
        for path in (archive, pathlib.Path(f"{archive}.sha256")):
            path.rename(path.with_name(path.name.replace("0.1.0", "0.1.1")))
        self.refused("has to be named after its folder, lib-a-v1.0.0-0.1.0", "--bootstrap")

    def test_a_pack_version_with_a_dash(self):
        self.pack(version="rc.1-0.1.0")
        self.refused("pack_version in MANIFEST.json must be a name of letters, digits and . _ [+] ~, without a -", "--bootstrap")

    def test_a_folder_with_a_size(self):
        """tarfile does not skip the content of a folder, and stops there: nobody would see it."""
        archive = self.pack()
        tar = subprocess.run(["zstd", "-dcq", archive], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(tar)) as opened:
            last = opened.getmembers()[-1]
        end = last.offset_data + (last.size + 511) // 512 * 512
        member = tarfile.TarInfo(f"{self.ROOT}/licenses")
        member.type = tarfile.DIRTYPE
        for size, hidden in ((0, b""), (4096, b"hidden".ljust(4096, b"x")), (4096, bytes(4096)), (1, b"x".ljust(512, b"\0"))):
            member.size = size
            self.archive(archive, tar[:end] + member.tobuf() + hidden + bytes(1024))
            with self.subTest(size=size):
                if size:
                    self.refused("licenses' is a folder with a size", "--bootstrap")
                else:
                    self.planned("--bootstrap")
                    shutil.rmtree(self.out)

    def test_a_pack_that_is_named_like_a_device(self):
        self.pack("aux.demo", folder="second")
        self.refused("'aux.demo-v1.0.0-0.1.0' is no name that every system", "--bootstrap", source="second", folder="second")

    def test_names_that_are_fine(self):
        def change(entries):
            for name in ("LICENSE of X (2).txt", "LICEN\xc7A", ".hidden", "deep/er/NOTICE", "auxiliary", "con-1", "com10", "com0x",
                         "x.con", "console.txt", "lpt"):
                entries.append((tarfile.TarInfo(f"{self.ROOT}/{name}"), b"text"))
        self.damage(self.pack(), change)
        self.planned("--bootstrap")

    def test_what_a_client_would_read_differently(self):
        def packed(data, *options):
            return subprocess.run(["zstd", "-qc", *options], input=data, capture_output=True, check=True).stdout

        archive = self.pack()
        plain = subprocess.run(["zstd", "-dcq", archive], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(plain)) as tar:
            last = tar.getmembers()[-1]
        end = last.offset_data + (last.size + 511) // 512 * 512
        second = io.BytesIO()
        with tarfile.open(fileobj=second, mode="w") as tar:
            tar.addfile(tarfile.TarInfo(f"{self.ROOT}/other"))
        for message, data in (
            ("something follows its first frame", packed(plain[:last.offset]) + packed(plain[last.offset:])),
            ("something follows its first frame", packed(plain) + b"x"),
            ("not a readable", packed(plain, "--long=27")),
            ("something follows its last file", packed(plain[:end] + b"\xff" * 512 + second.getvalue())),
            ("something follows its last file", packed(plain[:end] + bytes(1024) + second.getvalue())),
        ):
            archive.write_bytes(data)
            pathlib.Path(f"{archive}.sha256").write_text(hashlib.sha256(data).hexdigest())
            with self.subTest(message):
                self.refused(message, "--bootstrap")
        archive.write_bytes(data := packed(plain, "--long=26"))
        pathlib.Path(f"{archive}.sha256").write_text(hashlib.sha256(data).hexdigest())
        self.planned("--bootstrap")

    def test_text_that_is_small_only_in_the_file(self):
        archive = self.pack(symbols=[symbol(f"N{number}", docblock="d" * 300_000) for number in range(1000)])
        self.assertLess(archive.stat().st_size, 20_000)
        self.refused("its tables have more than 268435456 bytes of text", "--bootstrap")

    def test_damaged_archives(self):
        archive = self.pack(symbols=[symbol(hashlib.sha256(bytes([n])).hexdigest()) for n in range(200)])
        good = archive.read_bytes()
        for data in (good[:-900], b"", b"no zstd", subprocess.run(["zstd", "-qc"], input=b"no tar" * 500, capture_output=True).stdout):
            archive.write_bytes(data)
            pathlib.Path(f"{archive}.sha256").write_text(hashlib.sha256(data).hexdigest())
            with self.subTest(size=len(data)):
                self.refused("not a readable .tar.zst|it is empty", "--bootstrap")

    def test_limits(self):
        path = self.repository / "packs" / "channel_index.py"
        text = path.read_text()
        self.pack()
        for old, new in (("MAX_UNPACKED = 1 << 30", "MAX_UNPACKED = 9000"), ("MAX_MEMBERS = 100_000", "MAX_MEMBERS = 2"),
                         ("MAX_TEXT = 256 << 20", "MAX_TEXT = 50")):
            self.assertIn(old, text)
            path.write_text(text.replace(old, new))
            self.refused("more than", "--bootstrap")


class VerifyTest(PlanCase):
    def verify(self, *more, channel=CHANNEL):
        return ["channel_index.py", "verify", "--channel", channel, "--base-url", self.url, *more]

    def test_verify(self):
        self.pack()
        self.pack("lib-b")
        self.publish("--bootstrap")
        self.assertEqual(self.passes(*self.verify()),
                         f"good: {CHANNEL}, sequence 1, issued at {TIME}, 2 packs with 2 releases\n")
        self.assertIn("good: lib-a@v1.0.0", self.passes(*self.verify("--archives", "lib-a@v1.0.0", "lib-b@v1.0.0")))
        self.refuses("has no release 'lib-a@v3'", *self.verify("--archives", "lib-a@v3"))
        self.refuses("has no release 'lib-a'", *self.verify("--archives", "lib-a"))
        key = self.entry()["key"]
        good = self.live[key]
        self.live[key] = good + b"x"
        self.refuses("has other bytes than the index says", *self.verify("--archives", "lib-a@v1.0.0"))
        self.live[key] = None
        self.refuses("is missing", *self.verify("--archives", "lib-a@v1.0.0"))

    def test_a_channel_that_is_not_good(self):
        self.refuses("has no index.signed.json", *self.verify())
        self.refuses("--channel must be a path", *self.verify(channel="../x"))
        self.pack()
        self.publish("--bootstrap")
        self.live[f"other/{SIGNED}"] = self.live[SIGNED]
        self.refuses("index of another channel", *self.verify(channel=f"other/{CHANNEL}"))
        self.live[SIGNED] = sign((self.out / "index.json").read_bytes(), identity="someone")
        self.refuses("does not hold", *self.verify())

    def test_verify_needs_no_packages(self):
        self.pack()
        self.publish("--bootstrap")
        code = "import runpy, sys; sys.argv = sys.argv[1:]; sys.path.insert(0, sys.argv[0].rpartition('/')[0]); " \
               "runpy.run_path(sys.argv[0], run_name='__main__')"
        done = subprocess.run([sys.executable, "-S", "-c", code, self.repository / "packs" / "channel_index.py",
                               *self.verify()[1:]], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()

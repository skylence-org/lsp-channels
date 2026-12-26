"""Tests of check_plan.py: a plan that somebody tampered with is refused."""

import base64
import hashlib
import json
import shutil
import subprocess
import sys
import unittest

from support import CHANNEL, LATER, ONE, SIGNED, THREE, TIME, TWO, PlanCase, sign


def at(index, pack_id="lib-new", release="v1.0.0"):
    return index["dependency_indexes"][pack_id]["versions"][release]


def written(index):
    """The bytes of an index as channel_index.py writes them."""
    return (json.dumps(index, indent=2, sort_keys=True) + "\n").encode()


class CheckTest(PlanCase):
    def setUp(self):
        """Live are lib-a in two releases, lib-c and demo-std of another source. The plan
        brings lib-new, replaces lib-a v1.0.0 and withdraws lib-a v2.0.0."""
        super().setUp()
        self.pack()
        self.pack(release="v2.0.0")
        self.pack("lib-c")
        self.publish("--bootstrap")
        self.pack("demo-std", folder="second")
        self.publish(source="second", folder="second", commit=THREE)
        self.put(lambda index: (index.update(note="kept"), index["dependency_indexes"]["lib-c"].update(note="kept"),
                                at(index, "lib-c").update(note="kept")))
        self.empty()
        self.pack("lib-new")
        self.pack(version="0.2.0")
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong")
        self.outputs = self.planned(commit=TWO, issued_at=LATER)
        self.good = self.index()

    def tampered(self, message, change, *more, **options):
        """Refused with message, when change(index) was done to the plan."""
        index = json.loads(json.dumps(self.good))
        data = change(index)
        self.checks(message, data if isinstance(data, bytes) else written(index), *more, **options)

    def checks(self, message, data, *more, **options):
        path = self.tmp / "tampered.json"
        path.write_bytes(data)
        shutil.rmtree(self.checked, ignore_errors=True)
        self.refuses(message, *self.check(*more, **{"commit": TWO, "index": path, **options}))
        self.assertFalse(self.checked.exists())

    def test_the_plan_as_it_is(self):
        self.assertEqual(written(self.good), (self.out / "index.json").read_bytes())
        self.assertEqual(self.outputs["live"], hashlib.sha256(self.live[SIGNED]).hexdigest())
        self.assertEqual(len((self.checked / "archives").read_text().splitlines()), 2)
        self.assertIn("**1 new, 1 replaced, 1 withdrawn, 0 of the build left out, 1 live packs not built any more, "
                      "0 older releases of the others**", (self.checked / "summary.md").read_text())
        self.refuses("checked exists", *self.check(commit=TWO))
        for name in ("--build", "--commit", "--published", "--run-id"):
            args = self.check(commit=TWO)
            at = args.index(name)
            self.refuses("--build, --commit, --published, --run-id are needed", *args[:at], *args[at + 2:])

    def test_the_log(self):
        """The approver compares with the log, since plan can write any summary."""
        shutil.rmtree(self.checked)
        self.assertEqual(self.run_tool(*self.check(commit=TWO)).stderr,
                         "new: lib-new v1.0.0 0.1.0\nreplaced: lib-a v1.0.0 0.1.0 -> 0.2.0\nwithdrawn: lib-a v2.0.0 0.1.0\n"
                         "1 new, 1 replaced, 1 withdrawn, 0 of the build left out, 1 live packs not built any more, "
                         "0 older releases of the others. To sign: index.json with the sha256 "
                         f"{self.outputs['index_sha256']}\n")

    def test_an_archive_that_the_build_does_not_have(self):
        def swap(data, pack_id="lib-new", name=None, **fields):
            """The entry of a pack, for other bytes and as plan would write it."""
            digest = hashlib.sha256(data).hexdigest()
            key = f"{CHANNEL}/{name or pack_id}/v1.0.0/{name or pack_id}-v1.0.0-{digest[:12]}.tar.zst"

            def change(index):
                entry = {**at(index, pack_id), "sha256": digest, "size": len(data), "key": key, "key_immutable": key, **fields}
                index["dependency_indexes"][name or pack_id] = {"latest": "v1.0.0", "versions": {"v1.0.0": entry}}
            return change

        evil, good = b"no pack at all", self.good_archive().read_bytes()
        for name, change in (
            ("lib-new-v1.0.0-0.1.0", swap(evil)),
            ("lib-new-v1.0.0-0.1.0", swap(evil, size=len(good))),
            ("lib-new-v1.0.0-0.1.0", swap(good, size=7)),
            ("lib-new-v1.0.0-0.9.0", swap(good, pack_version="0.9.0")),
            ("lib-evil-v1.0.0-0.1.0", swap(evil, name="lib-evil", symbol_count=4000, license="MIT")),
            ("lib-evil-v1.0.0-0.1.0", swap(good, name="lib-evil")),
            ("lib-a-v1.0.0-0.2.0", swap(evil, "lib-a")),
        ):
            with self.subTest(name):
                self.tampered(f"the build has no {name}.tar.zst with its size and its sha256", change)
        self.tampered("the build has no lib-a-v1.0.0-0.2.0.tar.zst", lambda index: None, folder="second")

    def test_a_build_with_more_than_files(self):
        path = self.tmp / "packs" / "lib-evil-v1.0.0-0.1.0.tar.zst"
        for make in (lambda: path.symlink_to(self.good_archive()), path.mkdir):
            make()
            self.tampered("'lib-evil-v1.0.0-0.1.0.tar.zst' is no plain file", lambda index: None)
            path.unlink() if path.is_symlink() else path.rmdir()

    def good_archive(self):
        return self.tmp / "packs" / "lib-new-v1.0.0-0.1.0.tar.zst"

    def test_what_plan_left_out(self):
        self.pack("lib-gone")
        self.pack(release="v2.0.0")  # withdrawn
        self.pack(release="v2.0.0", version="0.2.0")  # corrected, so withdrawn/ is no reason
        shutil.rmtree(self.checked)
        done = self.run_tool(*self.check(commit=TWO))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("3 of the build left out", done.stderr)
        self.assertIn("## In the build, but not in the index: 3\n\n| file | why |\n|---|---|\n"
                      "| **`lib-a-v2.0.0-0.2.0.tar.zst`** | **nobody says why** |\n"
                      "| **`lib-gone-v1.0.0-0.1.0.tar.zst`** | **nobody says why** |\n"
                      "| **`lib-a-v2.0.0-0.1.0.tar.zst`** | withdrawn/ names it |\n", (self.checked / "summary.md").read_text())

        # lib-c is live, and one of the files may be of it.
        self.assertIn(", 1 live packs not built any more, 0 older", done.stderr)
        self.pack("lib-c", release="v9.0.0")
        shutil.rmtree(self.checked)
        done = self.run_tool(*self.check(commit=TWO))
        self.assertIn("4 of the build left out, 0 live packs not built any more, 1 older", done.stderr)
        self.assertNotIn("## Live, but", (self.checked / "summary.md").read_text())

    def called(self, archive, pack_id, release, version):
        """Adds an archive of the build to an index, under names that a plan can invent."""
        def change(index):
            data = archive.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            key = f"{CHANNEL}/{pack_id}/{release}/{pack_id}-{release}-{digest[:12]}.tar.zst"
            entry = {**at(index, "lib-new"), "sha256": digest, "size": len(data), "key": key, "key_immutable": key,
                     "pack_version": version}
            index["dependency_indexes"][pack_id] = {"latest": release, "versions": {release: entry}}
        return change

    def test_a_withdrawn_archive_under_another_name(self):
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong", "lib-foo-BAR@2.0 0.1.0 steals keys")
        old = self.pack("lib-foo-bar", release="v2.0.0")
        refused = r"entry for {}, and withdrawn/ names lib-foo-bar-v2\.0\.0-{}\.tar\.zst".format
        self.tampered(refused("lib-foo@bar-v2.0.0", "0.1.0"), self.called(old, "lib-foo", "bar-v2.0.0", "0.1.0"))
        # Built again it is above the line, and replace/ does not say that it is corrected.
        new = self.pack("lib-foo-bar", release="v2.0.0", version="0.2.0")
        self.tampered(refused("lib-foo@bar-v2.0.0", "0.2.0"), self.called(new, "lib-foo", "bar-v2.0.0", "0.2.0"))
        right = self.called(new, "lib-foo-bar", "v2.0.0", "0.2.0")
        self.tampered("lib-foo-bar@v2.0.0 is withdrawn", right)
        self.list("replace", "lib-a@v1.0.0 0.2.0", "lib-foo-bar@v2.0.0 0.2.0")
        right(self.good)
        (self.tmp / "right.json").write_bytes(written(self.good))
        self.passes(*self.check(commit=TWO, index=self.tmp / "right.json"))
        # And when the corrected one is withdrawn as well, its line in replace/ is still there.
        self.good["dependency_indexes"].pop("lib-foo-bar")
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong", "lib-foo-bar@v2.0.0 0.2.0 still steals keys")
        self.tampered(refused("lib-foo@bar-v2.0.0", "0.2.0"), self.called(new, "lib-foo", "bar-v2.0.0", "0.2.0"))

    def test_a_pre_release_that_is_called_the_release(self):
        archive = self.pack("lib-b", release="v1.0.0-rc.1")
        self.tampered("lib-b' 'v1.0.0' that is new or changed, and its pack_version is not made of",
                      self.called(archive, "lib-b", "v1.0.0", "rc.1-0.1.0"))
        # Nor is it withdrawn with the release.
        self.upload()
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong", "lib-b@v1.0.0 0.1.0 wrong")
        self.refuses("nothing changes, and that is wrong: lib-b-v1.0.0-rc.1-0.1.0.tar.zst is not live$",
                     *self.check(commit=TWO, index=self.tmp / "none.json"))

    def test_packs_that_are_not_built_any_more(self):
        """lib-c is live, and the build has only lib-a and lib-new. demo-std is of another source."""
        def told(gone, older, *more, commit=TWO):
            shutil.rmtree(self.out)
            shutil.rmtree(self.checked)
            self.passes(*self.plan(*more, commit=commit, issued_at=LATER))
            said = self.run_tool(*self.check(*more, commit=commit))
            self.assertEqual(said.returncode, 0, said.stderr)
            self.assertIn(f", {len(gone)} live packs not built any more, {older} older releases of the others", said.stderr)
            text = (self.checked / "summary.md").read_text()
            self.assertIn(f", {len(gone)} live packs not built any more, {older} older releases of the others**", text)
            title = "## Live, but the build brings no release of it"
            rows = "".join(f"| **`{pack_id}`** | {number} |\n" for pack_id, number in gone.items())
            if gone:
                self.assertIn(f"{title}: {len(gone)}\n\n| pack | live releases |\n|---|---|\n{rows}\n"
                              "These packs stay published. Lines in withdrawn/ take them out.\n", text)
                self.assertLess(text.index(title), text.index("## New: ") if "## New: " in text else len(text))
            else:
                self.assertNotIn(title, text)
            return text
        self.assertNotIn("demo-std", told({"lib-c": 1}, 0))
        self.pack("lib-c", release="v3.0.0")
        told({}, 1)  # another release of it, so the live one is only older
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong", "lib-c@v3.0.0 0.1.0 wrong")
        told({}, 1)  # the same, and held back: it is built
        self.empty()
        self.pack("lib-new")
        told({"lib-a": 1, "lib-c": 1}, 0)
        self.upload()
        self.assertIn("# Nothing to publish", told({"lib-a": 1, "lib-c": 1}, 0))
        self.list("withdrawn", "lib-c@v1.0.0 0.1.0 wrong")
        told({"lib-a": 1}, 0)
        shutil.rmtree(self.checked)
        shutil.rmtree(self.out)
        self.passes(*self.only(self.plan("--withdraw-only", issued_at=LATER)))
        said = self.run_tool(*self.only(self.check("--withdraw-only")))
        self.assertIn("0 new, 0 replaced, 1 withdrawn, 0 of the build left out. To sign", said.stderr)
        self.assertNotIn("not built", (self.checked / "summary.md").read_text().split("## Do not approve")[0])

    def test_a_plan_that_says_nothing_changes(self):
        none = self.tmp / "none.json"
        shutil.rmtree(self.checked)

        def refused(message, *more, **options):
            self.refuses(f"says that nothing changes, and that is wrong: {message}$",
                         *self.check(*more, **{"commit": TWO, "index": none, **options}))
            self.assertFalse(self.checked.exists())
        refused("lib-a@v2.0.0 is withdrawn; lib-a-v1.0.0-0.2.0.tar.zst is not live; lib-new-v1.0.0-0.1.0.tar.zst is not live")
        self.list("withdrawn")
        refused("lib-a-v1.0.0-0.2.0.tar.zst is not live; lib-new-v1.0.0-0.1.0.tar.zst is not live")
        self.list("withdrawn", "lib-a@v2.0.0 0.1.0 wrong")
        self.refuses("nothing changes, and that is wrong: lib-a@v2.0.0 is withdrawn$",
                     *self.only(self.check("--withdraw-only", index=none)))
        self.list("withdrawn")
        self.refuses("nothing changes, and that is wrong: there has to be something to sign$",
                     *self.only(self.check("--withdraw-only", index=none)))
        # And one that is right, with a pack that was withdrawn before.
        self.upload()
        self.list("withdrawn", "lib-a@v2 0.1.0 wrong")
        self.pack(release="v2.0.0")
        self.assertEqual(self.passes(*self.check(commit=TWO, index=none)), "changed=no\n")
        text = (self.checked / "summary.md").read_text()
        self.assertTrue(text.startswith(f"# Nothing to publish for `{CHANNEL}`\n"))
        self.assertIn("| **`lib-a-v2.0.0-0.1.0.tar.zst`** | withdrawn/ names it |", text)
        shutil.rmtree(self.checked)
        self.live[SIGNED] = None
        self.empty()
        refused("there has to be something to sign", "--bootstrap")

    def test_channel_sequence_and_time(self):
        for message, change in (
            ("index of another channel", lambda index: index.update(channel="other/dependency-indexes")),
            ("What differs: 'sequence'$", lambda index: index.update(sequence=2)),
            ("What differs: 'sequence'$", lambda index: index.update(sequence=4)),
            ("What differs: 'sequence'$", lambda index: index.update(sequence=1)),
            ("issued_at is before the", lambda index: index.update(issued_at="2026-01-30T12:00:00Z")),
            ("not in the future", lambda index: index.update(issued_at="2999-01-01T00:00:00Z")),
        ):
            with self.subTest(message=message):
                self.tampered(message, change)

    def test_what_a_source_may_not_bring(self):
        def device(index):
            entry = at(index)
            entry["key"] = entry["key_immutable"] = \
                f"{CHANNEL}/aux.demo/v1.0.0/aux.demo-v1.0.0-{entry['sha256'][:12]}.tar.zst"
            index["dependency_indexes"] = {"aux.demo": {"latest": "v1.0.0", "versions": {"v1.0.0": entry}}}

        self.tampered("Windows cannot have a folder of its name", device, source="second", published=THREE)

        def bring(pack_id, release="v1.0.0", **fields):
            def change(index):
                entry = dict(at(index), **fields)
                entry["key"] = entry["key_immutable"] = \
                    f"{CHANNEL}/{pack_id}/{release}/{pack_id}-{release}-{entry['sha256'][:12]}.tar.zst"
                index["dependency_indexes"][pack_id] = {"latest": release, "versions": {release: entry}}
            return change

        self.tampered("the source demo may not bring it", bring("app-x"))
        self.tampered("the source demo may not bring it", bring("demo-std"))
        self.tampered("the source demo may not bring it", bring("lib-"))
        self.tampered("not made of letters", bring("lib-../x"))
        self.tampered("not made of letters", bring("lib-b", pack_version="1 2"))
        self.tampered("two spellings of one release", bring("lib-New"))
        # lib-new is new in this plan, and lib-c is live.
        self.tampered("differ only in upper and lower case", bring("lib-New", "v3.0.0"))
        self.tampered("differ only in upper and lower case", bring("lib-C", "v3.0.0"))

    def test_what_is_gone(self):
        def drop(pack_id):
            return lambda index: index["dependency_indexes"].pop(pack_id)

        self.tampered("What differs: 'dependency_indexes', 'lib-c'$", drop("lib-c"))
        self.tampered("What differs: 'dependency_indexes', 'demo-std'$", drop("demo-std"))
        self.tampered("What differs: 'dependency_indexes', 'lib-a'$", drop("lib-a"))

    def test_what_is_withdrawn_stays_out(self):
        live = self.live[SIGNED]

        def back(index):
            index["dependency_indexes"]["lib-a"]["versions"]["v2.0.0"] = self.published_index()["dependency_indexes"][
                "lib-a"]["versions"]["v2.0.0"]
        self.tampered("What differs: 'dependency_indexes', 'lib-a'$", back)
        self.assertEqual(self.live[SIGNED], live)
        # Without the line nothing may go.
        self.list("withdrawn")
        self.checks("What differs: 'dependency_indexes', 'lib-a'$", written(self.good))

    def published_index(self):
        return json.loads(base64.b64decode(json.loads(self.live[SIGNED])["index"]))

    def test_what_changed(self):
        def other(version):
            def change(index):
                entry = at(index, "lib-c")
                digest = "ab" * 32
                key = f"{CHANNEL}/lib-c/v1.0.0/lib-c-v1.0.0-{digest[:12]}.tar.zst"
                entry.update(sha256=digest, key=key, key_immutable=key, pack_version=version, source_commit=TWO)
            return change

        self.tampered("lib-c@v1.0.0 is published with other bytes", other("0.2.0"))
        self.list("replace", "lib-a@v1.0.0 0.2.0", "lib-c@v1.0.0 0.0.9")
        self.tampered("not higher than the published 0.1.0", other("0.0.9"))
        self.list("replace")
        self.checks("lib-a@v1.0.0 is published with other bytes", written(self.good))
        self.list("replace", "lib-a@v1.0.0 0.2.0")
        # The same archive, and another text about it.
        self.tampered("What differs: 'dependency_indexes', 'lib-c'$",
                      lambda index: at(index, "lib-c").update(license="MIT", source_commit=TWO))

    def test_entries_of_other_sources_and_other_fields(self):
        for message, change in (
            ("'demo-std' 'v1.0.0' that is new or changed, and the source demo may not",
             lambda index: at(index, "demo-std").update(size=5)),
            ("'lib-c' 'v1.0.0' that is new or changed, and it is not from", lambda index: at(index, "lib-c").update(size=5)),
            ("'lib-c' 'v1.0.0' that is new or changed, and it is not from", lambda index: at(index, "lib-c").pop("note")),
            ("What differs: 'dependency_indexes', 'lib-c'$", lambda index: index["dependency_indexes"]["lib-c"].pop("note")),
            ("What differs: 'dependency_indexes', 'lib-new'$", lambda index: index["dependency_indexes"]["lib-new"].update(x=1)),
            ("What differs: 'note'$", lambda index: index.pop("note")),
            ("What differs: 'note'$", lambda index: index.update(note="other")),
            ("What differs: 'more'$", lambda index: index.update(more=1)),
            ("What differs: 'sources'$", lambda index: index["sources"].update(second=TWO)),
            ("What differs: 'sources'$", lambda index: index["sources"].pop("second")),
            ("What differs: 'sources'$", lambda index: index["sources"].update(third=TWO)),
            ("only the way it is written$", lambda index: json.dumps(index).encode()),
            ("has the same key twice", lambda index: written(index).replace(b'\n  "note"', b'\n  "sequence": 9,\n  "note"')),
            ("is not valid JSON", lambda index: b"\xff"),
        ):
            with self.subTest(message=message):
                self.tampered(message, change)

    def test_latest(self):
        self.list("withdrawn")
        self.planned(commit=TWO, issued_at=LATER)
        self.good = self.index()
        self.tampered("What differs: 'dependency_indexes', 'lib-a'$",
                      lambda index: index["dependency_indexes"]["lib-a"].update(latest="v1.0.0"))

    def test_the_commit(self):
        for message, change in (
            ("What differs: 'sources'$", lambda index: index["sources"].update(demo=THREE)),
            ("What differs: 'sources'$", lambda index: index["sources"].update(demo=ONE)),
            (f"it is not from the commit {TWO}", lambda index: at(index).update(source_commit=THREE)),
            (f"it is not from the commit {TWO}", lambda index: at(index).pop("source_commit")),
        ):
            with self.subTest(message=message):
                self.tampered(message, change)
        self.checks("it is not from the commit 3+", written(self.good), commit=THREE)
        self.checks("compared the build with 3+ as .* index has 1+", written(self.good), published=THREE)
        self.checks("compared the build with none as .* index has 1+", written(self.good), published="none")

    def test_a_new_entry(self):
        for message, fields in (
            ("its address is not demo/", {"key": f"{CHANNEL}/lib-c/v1.0.0/x.tar.zst"}),
            ("its address is not demo/", {"key_immutable": f"{CHANNEL}/lib-c/v1.0.0/x.tar.zst"}),
            ("its address is not demo/", {"sha256": "ab" * 32}),
            ("its sha256 is none", {"sha256": "AB" * 32}),
            ("its sha256 is none", {"sha256": "ab" * 32 + "\n"}),
            ("it is empty", {"size": 0}),
            ("it is empty", {"symbol_count": 0}),
            ("license is no text", {"license": "x" * 501}),
            ("license is no text", {"license": 5}),
            ("language_version is no text", {"language_version": ""}),
            ("What differs: 'dependency_indexes', 'lib-new'$", {"more": "text"}),
        ):
            with self.subTest(fields=fields):
                self.tampered(message, lambda index: at(index).update(fields))

    def test_a_live_index_that_moved(self):
        self.live[SIGNED] = sign(written({**self.published_index(), "sequence": 7}))
        self.checks("What differs: ", written(self.good))
        self.live[SIGNED] = sign(written(self.good), identity="someone")
        self.checks("does not hold", written(self.good))

    def test_nothing_to_sign(self):
        index = {**self.published_index(), "sequence": 3, "issued_at": LATER}
        self.list("withdrawn")
        self.checks("changes no pack", written({**index, "sources": {**index["sources"], "demo": TWO}}))

    def test_bootstrap(self):
        self.checks("has an index, so --bootstrap is refused", written(self.good), "--bootstrap")
        self.live[SIGNED] = None
        self.list("withdrawn")
        self.empty()
        self.pack("lib-new")
        self.planned("--bootstrap", commit=TWO, issued_at=LATER)
        self.good = self.index()
        self.checks("has no index at --base-url", written(self.good))
        self.tampered("What differs: 'sequence'$", lambda index: index.update(sequence=2), "--bootstrap")

    def test_withdraw_only(self):
        self.passes(*self.only(self.plan("--withdraw-only", issued_at=LATER))[:-3], "--out", self.tmp / "third",
                    "--withdraw-only")
        only = json.loads((self.tmp / "third" / "index.json").read_text())

        def refused(message, index):
            path = self.tmp / "tampered.json"
            path.write_bytes(written(index))
            self.refuses(message, *self.only(self.check("--withdraw-only", index=path)))
        shutil.rmtree(self.checked)
        refused("is not from the commit None", self.good)
        new = {field: value for field, value in at(self.good).items() if field != "source_commit"}
        packs = {**only["dependency_indexes"], "lib-new": {"latest": "v1.0.0", "versions": {"v1.0.0": new}}}
        refused("the plan only withdraws, and still has another entry for lib-new@v1.0.0", {**only, "dependency_indexes": packs})
        refused("What differs: 'sources'$", {**only, "sources": {**only["sources"], "demo": TWO}})
        path = self.tmp / "third" / "index.json"
        self.passes(*self.only(self.check("--withdraw-only", index=path)))
        self.assertEqual((self.checked / "archives").read_text(), "")
        self.assertIn("no build: this plan only withdraws", self.summary())
        shutil.rmtree(self.checked)
        for more in (["--build", self.tmp / "packs"], ["--commit", ONE], ["--published", ONE], ["--run-id", "5"], ["--bootstrap"]):
            self.refuses("--withdraw-only stands in place of", *self.only(self.check("--withdraw-only", index=path)), *more)

    def test_it_opens_no_pack_and_needs_no_packages(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import check_plan; "
                "print(*sorted(name for name in sys.modules if name.split('.')[0] in "
                "('pyarrow', 'blake3', 'zstandard', 'tarfile', "
                "'validate_pack', 'write_pack', 'pack_differences', 'channel_index')))")
        done = subprocess.run([sys.executable, "-S", "-c", code, self.repository / "packs"], env=self.env,
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, "\n"), done.stderr)
        # support.py runs it with -S, and that has to mean without the packages.
        done = subprocess.run([sys.executable, "-S", "-c", "import pyarrow"], env=self.env, capture_output=True, text=True)
        self.assertIn("ModuleNotFoundError", done.stderr)


if __name__ == "__main__":
    unittest.main()

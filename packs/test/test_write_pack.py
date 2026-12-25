"""Tests of the writer. Run: python -m unittest discover -s packs/test"""

import hashlib
import io
import json
import os
import pathlib
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from write_pack import PackError, move_pack, write_pack  # noqa: E402

MANIFEST = {
    "type": "manifest", "id": "lib-demo", "release": "v1.2.0", "language": "demo",
    "language_version": "any", "producer_version": "0.1.0", "corpus": "demo-registry",
    "generator": "demo-packs 0.1.0", "built_at": "2026-01-02T03:04:05.678Z",
    "extra": {"package": "demo"},
}
NAME = "lib-demo-v1.2.0-0.1.0"
TWELVE = ["id", "name", "filePath", "startLine", "endLine", "fqn", "parent",
          "signature", "docblock", "attributes", "conditional", "aliasOf"]


def symbol(**fields):
    return {"type": "symbol", "kind": "Class", "name": "Box", "filePath": "src/box",
            "startLine": 3, "endLine": 9, "fqn": "Box"} | fields


def relation(**fields):
    return {"type": "relation", "fromName": "Box", "fromFile": "src/box", "fromLine": 3,
            "toName": "Base", "relType": "EXTENDS"} | fields


class WriterTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)

    def write(self, *lines, out="out", manifest=MANIFEST, **options):
        data = "".join(json.dumps(line) + "\n" for line in [manifest, *lines])
        return write_pack(io.BytesIO(data.encode()), self.tmp / out, **options)

    def fails(self, message, *lines, **options):
        with self.assertRaisesRegex(PackError, message):
            self.write(*lines, **options)

    def test_schema_and_empty_function_table(self):
        pack = self.write(symbol())
        self.assertEqual(pack.name, NAME)
        for table, rows in (("Class", 1), ("Function", 0)):
            found = pq.read_table(pack / f"{table}.parquet")
            self.assertEqual(found.num_rows, rows)
            self.assertEqual(found.schema.names, TWELVE)
            for field in found.schema:
                number = field.name in ("startLine", "endLine")
                self.assertEqual(field.type, pa.int64() if number else pa.string())
                self.assertFalse(field.nullable)
        self.assertFalse((pack / "CodeRelation.parquet").exists())

    def test_missing_text_becomes_empty(self):
        row = pq.read_table(self.write(symbol()) / "Class.parquet").to_pylist()[0]
        self.assertEqual(row["id"], "Class:src/box:3:Box")
        self.assertEqual({row[c] for c in TWELVE[6:]}, {""})

    def test_same_id_gets_a_number(self):
        pack = self.write(symbol(fqn="b.Box"), symbol(fqn="a.Box"), symbol(fqn="c.Box"))
        rows = pq.read_table(pack / "Class.parquet").to_pylist()
        self.assertEqual([(r["id"], r["fqn"]) for r in rows], [
            ("Class:src/box:3:Box", "a.Box"),
            ("Class:src/box:3:Box:2", "b.Box"),
            ("Class:src/box:3:Box:3", "c.Box"),
        ])

    def test_a_name_that_ends_like_a_number(self):
        pack = self.write(symbol(), symbol(fqn="a"), symbol(name="Box:2"), symbol(name="Box:2", fqn="a"), symbol(fqn="b"))
        ids = pq.read_table(pack / "Class.parquet")["id"].to_pylist()
        self.assertEqual(ids, [f"Class:src/box:3:Box{end}" for end in ("", ":2", ":2:2", ":3", ":4")])

    def test_receiver_is_a_column_of_all_tables_or_none(self):
        pack = self.write(symbol(), symbol(kind="Method", receiver="Text"))
        for table in ("Class", "Method", "Function"):
            self.assertEqual(pq.read_schema(pack / f"{table}.parquet").names, [*TWELVE, "receiver"])
        self.assertEqual(pq.read_table(pack / "Method.parquet")["receiver"].to_pylist(), ["Text"])

    def test_relations(self):
        pack = self.write(relation(), relation(relType="IMPLEMENTS", reason="mixin", fromFqn="a.Box"))
        table = pq.read_table(pack / "CodeRelation.parquet")
        self.assertEqual(table.schema.names, ["fromName", "fromFile", "fromLine", "toName",
                                              "relType", "reason", "fromFqn", "toFqn"])
        self.assertEqual(table["reason"].to_pylist(), ["", "mixin"])

    def test_manifest(self):
        pack = self.write(symbol(), relation())
        manifest = json.loads((pack / "MANIFEST.json").read_text())
        self.assertEqual(manifest["dependency_index_format_version"], 2)
        self.assertEqual(manifest["contents"], ["Class", "Function", "CodeRelation"])
        self.assertEqual(manifest["symbol_count"], 1)
        self.assertEqual(manifest["built_at"], "2026-01-02T03:04:05Z")
        self.assertEqual(manifest["package"], "demo")
        for entry in manifest["artifacts"]:
            data = (pack / entry["name"]).read_bytes()
            self.assertEqual(entry["byte_len"], len(data))
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())

    def test_order_of_lines_changes_no_byte(self):
        lines = [symbol(), symbol(fqn="a.Box"), symbol(kind="Method"), relation(), relation(toName="A")]
        archive = f"{NAME}.tar.zst"
        self.write(*lines, out="one")
        self.write(*reversed(lines), out="two")
        self.assertEqual((self.tmp / "one" / archive).read_bytes(), (self.tmp / "two" / archive).read_bytes())

    def test_archive(self):
        extra = self.tmp / "extra"
        (extra / "licenses").mkdir(parents=True)
        (extra / "licenses" / "LICENSE").write_text("free")
        pack = self.write(symbol(), extra_files=extra)
        archive = pack.with_name(f"{NAME}.tar.zst")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(archive.with_name(f"{NAME}.tar.zst.sha256").read_text(), f"{digest}  {NAME}.tar.zst\n")
        data = pa.CompressedInputStream(pa.OSFile(str(archive)), "zstd").read()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            entries = tar.getmembers()
        self.assertEqual([e.name for e in entries], [NAME] + [f"{NAME}/{name}" for name in (
            "Class.parquet", "Function.parquet", "MANIFEST.json", "licenses", "licenses/LICENSE")])
        for entry in entries:
            self.assertEqual((entry.uid, entry.gid, entry.mtime), (0, 0, 1767323045))
            self.assertEqual(entry.mode, 0o755 if entry.isdir() else 0o644)

    def test_file_modes_do_not_get_into_the_archive(self):
        extra = self.tmp / "extra"
        (extra / "licenses").mkdir(parents=True)
        (extra / "licenses" / "LICENSE").write_text("free")
        self.write(symbol(), out="one", extra_files=extra)
        (extra / "licenses" / "LICENSE").chmod(0o700)
        before = os.umask(0o077)
        self.addCleanup(os.umask, before)
        self.write(symbol(), out="two", extra_files=extra)
        one, two = ((self.tmp / out / f"{NAME}.tar.zst").read_bytes() for out in ("one", "two"))
        self.assertEqual(one, two)

    def test_written_again(self):
        self.write(symbol(), symbol(kind="Method"))
        pack = self.write(symbol())
        self.assertFalse((pack / "Method.parquet").exists())
        self.assertEqual(sorted(p.name for p in pack.parent.iterdir()),
                         [NAME, f"{NAME}.tar.zst", f"{NAME}.tar.zst.sha256"])

    def content(self, folder):
        return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}

    def test_a_failed_move_changes_nothing(self):
        old = self.write(symbol(), symbol(kind="Method")).parent
        new = self.write(symbol(), out="new")
        before = self.content(old), self.content(new.parent)
        real = os.replace
        for broken in range(1, 7):
            calls = []

            def replace(source, target):
                calls.append(source)
                if len(calls) == broken:
                    raise OSError("disk full")
                real(source, target)

            with self.subTest(broken), mock.patch("os.replace", replace), self.assertRaisesRegex(OSError, "disk full"):
                move_pack(new, old)
            self.assertEqual((self.content(old), self.content(new.parent)), before)
        move_pack(new, old)
        self.assertEqual(self.content(old), before[1])

    def test_ctrl_c_during_the_moves_changes_nothing(self):
        old = self.write(symbol(), symbol(kind="Method")).parent
        new = self.write(symbol(), out="new")
        before = self.content(old), self.content(new.parent)
        real = os.replace
        for last in range(1, 7):
            calls = []

            def replace(source, target):
                calls.append(source)
                real(source, target)
                if len(calls) == last:
                    raise KeyboardInterrupt

            with self.subTest(last), mock.patch("os.replace", replace), self.assertRaises(KeyboardInterrupt):
                move_pack(new, old)
            self.assertEqual((self.content(old), self.content(new.parent)), before)

    def test_a_folder_that_is_no_pack_stays(self):
        kept = self.tmp / "out" / NAME / "mine"
        kept.parent.mkdir(parents=True)
        kept.write_text("x")
        self.fails("exists and is no pack", symbol())
        self.assertEqual(self.content(self.tmp / "out"), {pathlib.Path(NAME, "mine"): b"x"})

    def test_a_folder_in_the_place_of_the_archive_stays(self):
        (self.tmp / "out" / f"{NAME}.tar.zst").mkdir(parents=True)
        self.fails("exists and is no file", symbol())
        self.assertFalse((self.tmp / "out" / NAME).exists())

    def test_errors_name_the_line(self):
        self.fails("input line 2: unknown type 'thing'", {"type": "thing"})
        self.fails("input line 3: unknown field 'colour'", symbol(), symbol(colour="red"))
        self.fails("input line 2: unknown field 'id'", symbol(id="x"))
        self.fails("input line 2: a symbol line needs 'name'", symbol(name=""))
        self.fails("input line 2: unknown kind 'Trai'", symbol(kind="Trai"))
        self.fails("input line 2: startLine must be a line number", symbol(startLine="3"))
        self.fails("input line 2: startLine must be a line number", symbol(startLine=0))
        self.fails("input line 2: startLine must be a line number", symbol(startLine=True))
        self.fails("input line 2: fromLine must be a line number", relation(fromLine=0))
        self.fails("input line 2: NaN is not JSON", symbol(startLine=float("nan")))
        self.fails("input line 2: endLine 1 is before startLine 3", symbol(endLine=1))
        self.fails("input line 2: signature must be a string", symbol(signature=None))
        self.fails("input line 2: name is not valid Unicode", symbol(name="\ud800"))
        self.fails("input line 2: unknown relType 'USES'", relation(relType="USES"))
        self.fails("input line 2: the first line, and no other", MANIFEST)
        self.fails("input line 1: the first line, and no other", manifest=symbol())

    def test_paths_that_leave_the_package(self):
        for path in ("/etc/passwd", "../x", "a/../../x", "a/..", "./x", "a/./x", "a//x", "a/", "a\\x", "a\0x", "C:x", "c:/x"):
            with self.subTest(path=path):
                self.fails(r"input line 3: filePath is not a plain path", symbol(), symbol(filePath=path))
                self.fails(r"input line 2: fromFile is not a plain path", relation(fromFile=path))

    def test_paths_with_dots_in_a_name(self):
        for path in ("a/..b/c...rb", ".hidden/x.", "ab:c"):
            pack = self.write(symbol(filePath=path), relation(fromFile=path))
            self.assertEqual(pq.read_table(pack / "Class.parquet")["filePath"].to_pylist(), [path])

    def test_manifest_line_errors(self):
        for change, message in (
            ({"built_at": ""}, "needs 'built_at'"),
            ({"built_at": "2026-01-02 03:04"}, "RFC 3339"),
            ({"built_at": "2026-01-02T03:04:05+02:00"}, "RFC 3339"),
            ({"id": "../up"}, "directory name"),
            ({"owner": "me"}, "unknown field 'owner'"),
            ({"extra": {"a": "\ud800"}}, "input line 1: extra is not valid Unicode"),
            ({"extra": {"language": "x"}}, "must not set the manifest field 'language'"),
        ):
            with self.subTest(change):
                self.fails(message, manifest=MANIFEST | change)

    def test_input_that_is_nested_too_deeply(self):
        deep = "[" * 200_000 + "]" * 200_000
        line = json.dumps(MANIFEST).replace('{"package"', '{"a": ' + deep + ', "package"')
        with self.assertRaisesRegex(PackError, "input line 1: nested too deeply"):
            write_pack(io.BytesIO(line.encode()), self.tmp / "out")

    def test_a_link_is_no_extra_file(self):
        extra = self.tmp / "extra"
        extra.mkdir()
        (self.tmp / "secret").write_text("x")
        for target in ("secret", "."):
            (extra / "LICENSE").symlink_to(self.tmp / target)
            self.fails("extra file LICENSE is no regular file", extra_files=extra)
            (extra / "LICENSE").unlink()

    def test_refused_extra_files(self):
        for number, name in enumerate(("index.json", "sub/Index.json", "More.parquet", "MANIFEST.json")):
            with self.subTest(name):
                path = self.tmp / f"extra{number}" / name
                path.parent.mkdir(parents=True)
                path.write_text("{}")
                self.fails("has a name that readers", extra_files=self.tmp / f"extra{number}")
        self.assertEqual(list((self.tmp / "out").iterdir()), [])


if __name__ == "__main__":
    unittest.main()

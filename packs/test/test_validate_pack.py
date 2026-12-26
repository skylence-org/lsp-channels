"""Tests of the validator: a good pack, then one damage at a time."""

import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from validate_pack import Checker  # noqa: E402
from write_pack import artifact, write_pack  # noqa: E402

LINES = [
    {"type": "manifest", "id": "lib-demo", "release": "v1", "language": "demo", "language_version": "any",
     "producer_version": "1", "corpus": "demo", "generator": "demo", "built_at": "2026-01-02T03:04:05Z"},
    {"type": "symbol", "kind": "Class", "name": "Box", "filePath": "src/box", "startLine": 1, "endLine": 3, "fqn": "Box"},
    {"type": "symbol", "kind": "Class", "name": "Lid", "filePath": "src/box", "startLine": 2, "endLine": 2, "fqn": "Lid"},
    {"type": "relation", "fromName": "Box", "fromFile": "src/box", "fromLine": 1, "toName": "Base", "relType": "EXTENDS"},
]


class ValidatorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = pathlib.Path(folder.name)
        self.source = tmp / "source"
        (self.source / "src").mkdir(parents=True)
        (self.source / "src" / "box").write_text("1\n2\n3\n")
        self.pack = write_pack(io.BytesIO("\n".join(map(json.dumps, LINES)).encode()), tmp / "out")

    def assert_problem(self, message, **options):
        problems = Checker(self.pack, self.source, **options).run()
        self.assertTrue(any(message in problem for problem in problems), f"{message!r} not in {problems}")

    def change_manifest(self, **fields):
        path = self.pack / "MANIFEST.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | fields))

    def change_table(self, change, name="Class"):
        """Rewrites a table and its hash, so that only the change itself is wrong."""
        path = self.pack / f"{name}.parquet"
        pq.write_table(change(pq.read_table(path)), path)
        artifacts = json.loads((self.pack / "MANIFEST.json").read_text())["artifacts"]
        self.change_manifest(artifacts=[artifact(self.pack / entry["name"]) for entry in artifacts])

    def set_first(self, column, value, name="Class"):
        def change(table):
            index = table.schema.get_field_index(column)
            field = table.schema.field(index)
            values = [value, *table[column].to_pylist()[1:]]
            return table.set_column(index, field, pa.array(values, field.type))
        self.change_table(change, name)

    def test_good_pack(self):
        self.assertEqual(Checker(self.pack, self.source, ["Class"]).run(), [])

    def test_columns(self):
        self.change_table(lambda t: t.drop_columns(["docblock"]))
        self.assert_problem("wrong columns: Class has id name")

    def test_column_type(self):
        def change(table):
            index = table.schema.get_field_index("startLine")
            return table.set_column(index, pa.field("startLine", pa.int32(), nullable=False), table["startLine"].cast(pa.int32()))
        self.change_table(change)
        self.assert_problem("wrong column type: Class.startLine is")

    def test_receiver_column(self):
        def change(table):
            field = pa.field("receiver", pa.string(), nullable=False)
            return table.add_column(0, field, pa.array([""] * table.num_rows))
        self.change_table(change)
        self.assert_problem("wrong columns: Class has receiver id")

    def test_manifest(self):
        self.change_manifest(dependency_index_format_version=1)
        self.assert_problem("dependency_index_format_version is not 2")
        self.change_manifest(dependency_index_format_version=2)
        self.change_manifest(symbol_count=7)
        self.assert_problem("symbol_count is 7, the tables have 2 rows")
        self.change_manifest(contents=["Class", "Function"])
        self.assert_problem("contents does not list the Parquet files")
        self.change_manifest(dependency_index_release="v2")
        self.assert_problem("the directory is not named")
        (self.pack / "MANIFEST.json").write_text("{")
        self.assert_problem("MANIFEST.json cannot be read")

    def test_hash(self):
        path = self.pack / "Class.parquet"
        pq.write_table(pq.read_table(path).slice(0, 1), path)
        self.assert_problem("size or hash differs from the manifest: Class.parquet")

    def test_damaged_file(self):
        (self.pack / "Class.parquet").write_bytes(b"PAR1 broken")
        self.assert_problem("cannot be read as Parquet: Class")

    def test_duplicate_id(self):
        self.change_table(lambda t: pa.concat_tables([t.slice(0, 1), t.slice(0, 1)]))
        self.assert_problem("duplicate id: Class:src/box:1:Box")

    def test_id_of_another_row(self):
        self.set_first("id", "Class:src/box:2:Box")
        self.assert_problem("the id does not fit its row: Class:src/box:2:Box")

    def test_places(self):
        for column, value, message in (
            ("filePath", "/etc/passwd", "a path that is not inside the package"),
            ("filePath", "src/../../x", "a path that is not inside the package"),
            ("filePath", "C:/x", "a path that is not inside the package"),
            ("filePath", "src/lid", "a file the package does not have: src/lid"),
            ("endLine", 9, "a line after the end of the file"),
            ("startLine", 0, "an impossible line range"),
            ("fqn", "", "empty fqn"),
        ):
            with self.subTest(column=column, value=value):
                original = {p: p.read_bytes() for p in self.pack.iterdir()}
                self.set_first(column, value)
                self.assert_problem(message)
                for path, data in original.items():
                    path.write_bytes(data)

    def test_a_long_signature(self):
        # Two bytes each in UTF-8, so characters are not what counts.
        self.set_first("signature", "\u00e9" * 4096)
        self.assertEqual(Checker(self.pack, self.source).run(), [])
        self.set_first("signature", "\u00e9" * 4096 + "x")
        self.assertEqual(Checker(self.pack, self.source).run(),
                         ["a signature of more than 8192 bytes: Class:src/box:1:Box has 8193"])

    def test_relation(self):
        self.set_first("fromFile", "gone", "CodeRelation")
        self.assert_problem("a file the package does not have: gone")
        self.set_first("relType", "USES", "CodeRelation")
        self.assert_problem("unknown relType: USES")

    def test_a_source_that_is_a_link_out_of_the_package(self):
        outside = self.source.parent / "outside"
        (self.source / "src" / "box").rename(outside)
        (self.source / "src" / "box").symlink_to(outside)
        self.assert_problem("a file the package does not have: src/box")

    def run_script(self, *arguments):
        script = pathlib.Path(__file__).resolve().parents[1] / "validate_pack.py"
        return subprocess.run([sys.executable, "-B", script, self.pack, *arguments], capture_output=True, text=True)

    def test_only_a_good_pack_is_moved(self):
        out = self.source.parent / "good"
        bad = self.run_script("--move-to", out, "--require", "Method")
        self.assertEqual((bad.returncode, bad.stdout), (1, ""))
        self.assertIn("a required kind has no rows: Method", bad.stderr)
        self.assertFalse(out.exists())
        good = self.run_script("--move-to", out, "--source", self.source)
        self.assertEqual((good.returncode, good.stdout, good.stderr), (0, f"{out / self.pack.name}\n", ""))
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         [f"lib-demo-v1-1{end}" for end in ("", ".tar.zst", ".tar.zst.sha256")])
        self.assertEqual(list(self.pack.parent.iterdir()), [])

    def test_empty_kind(self):
        self.assert_problem("a required kind has no rows: Method", require=["Method"])
        self.change_table(lambda t: t.slice(0, 0))
        self.assert_problem("listed in contents but empty: Class")

    def test_index_json(self):
        (self.pack / "index.json").write_text("{}")
        self.assert_problem("index.json makes a reader")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Checks a finished dependency pack against the format in docs/packs.md.

    python validate_pack.py PACK [--source DIR] [--move-to OUT] [--require KIND ...]

--source is the unpacked package the pack was made from. With it the paths and
line numbers are compared with the files. Prints every problem, exit code 1.
A pack without problems is moved into the folder of --move-to, with its archive.
"""

import argparse
import collections
import json
import pathlib
import re
import sys

import pyarrow as pa
import pyarrow.parquet as pq

from write_pack import (
    ALWAYS_WRITTEN, FORMAT_VERSION, KINDS, LINE_COLUMNS, RECEIVER, RELATION_COLUMNS,
    RELATION_TABLE, RELATION_TYPES, SYMBOL_COLUMNS, PackError, artifact, move_pack, stays_inside,
)

MANIFEST_TEXTS = (
    "dependency_index_id", "dependency_index_release", "flavor", "format", "corpus",
    "generator", "language", "language_version", "pack_version", "built_at",
)
PLAIN_NAME = re.compile(r"[A-Za-z0-9_]+")  # of a field in the manifest
MAX_SIGNATURE = 8192  # bytes in UTF-8. A longer one has more in it than a declaration
SHOWN = 5  # examples per kind of problem


class Checker:
    def __init__(self, pack, source=None, require=()):
        self.pack, self.source, self.require = pack, source, require
        self.problems = collections.defaultdict(list)
        self.line_counts = {}

    def report(self, problem, example=""):
        self.problems[problem].append(example)

    def run(self):
        """The problems found, as lines of text."""
        try:
            manifest = json.loads((self.pack / "MANIFEST.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return [f"MANIFEST.json cannot be read: {error}"]
        tables = self.check_manifest(manifest)
        rows = {name: self.read(name) for name in tables}
        self.check_symbols(manifest, {n: r for n, r in rows.items() if n != RELATION_TABLE})
        self.check_relations(rows.get(RELATION_TABLE) or [])
        return [self.line(problem, examples) for problem, examples in self.problems.items()]

    @staticmethod
    def line(problem, examples):
        named = [e for e in examples if e]
        more = f" and {len(named) - SHOWN} more" if len(named) > SHOWN else ""
        return problem + (f": {', '.join(named[:SHOWN])}{more}" if named else "")

    def check_manifest(self, manifest):
        if manifest.get("dependency_index_format_version") != FORMAT_VERSION:
            self.report(f"dependency_index_format_version is not {FORMAT_VERSION}")
        for field in MANIFEST_TEXTS:
            if not isinstance(manifest.get(field), str) or not manifest[field]:
                self.report("the manifest lacks a text", field)
        for field in sorted(set(field_names(manifest))):
            if not PLAIN_NAME.fullmatch(field):
                self.report("a field of the manifest whose name is not plain", repr(field))
        parts = ("dependency_index_id", "dependency_index_release", "pack_version")
        if self.pack.resolve().name != "-".join(str(manifest.get(part)) for part in parts):
            self.report("the directory is not named id-release-pack_version", self.pack.name)

        tables = manifest.get("contents", [])
        unknown = [t for t in tables if t not in (*KINDS, RELATION_TABLE)]
        for table in unknown:
            self.report("unknown table in contents", str(table))
        files = sorted(p.name for p in self.pack.glob("*.parquet"))
        if files != sorted(f"{table}.parquet" for table in tables):
            self.report("contents does not list the Parquet files of the pack")
        artifacts = {entry.get("name"): entry for entry in manifest.get("artifacts", [])}
        if sorted(artifacts) != files:
            self.report("artifacts does not list the Parquet files of the pack")
        for name in files:
            if name in artifacts and artifacts[name] != artifact(self.pack / name):
                self.report("size or hash differs from the manifest", name)
        if ALWAYS_WRITTEN not in tables:
            self.report(f"{ALWAYS_WRITTEN}.parquet is missing")
        if (self.pack / "index.json").exists():
            self.report("index.json makes a reader take the pack for another format")
        return [t for t in tables if t not in unknown and f"{t}.parquet" in files]

    def read(self, name):
        """The rows of a table, or None when its columns are wrong."""
        try:
            table = pq.read_table(self.pack / f"{name}.parquet")
        except (OSError, pa.ArrowException) as error:
            self.report("cannot be read as Parquet", f"{name} ({error})")
            return None
        expected = RELATION_COLUMNS if name == RELATION_TABLE else SYMBOL_COLUMNS
        if name != RELATION_TABLE and RECEIVER in table.schema.names:
            expected = (*SYMBOL_COLUMNS, RECEIVER)
        if tuple(table.schema.names) != expected:
            self.report("wrong columns", f"{name} has {' '.join(table.schema.names)}")
            return None
        for field in table.schema:
            kind = pa.int64() if field.name in LINE_COLUMNS else pa.string()
            if field.type != kind or field.nullable:
                self.report("wrong column type", f"{name}.{field.name} is {field}")
                return None
        return table.to_pylist()

    def check_symbols(self, manifest, rows):
        count = sum(len(r) for r in rows.values() if r)
        if manifest.get("symbol_count") != count:
            self.report(f"symbol_count is {manifest.get('symbol_count')}, the tables have {count} rows")
        for kind, found in rows.items():
            if found == [] and kind != ALWAYS_WRITTEN:
                self.report("listed in contents but empty", kind)
        for kind in self.require:
            if not rows.get(kind):
                self.report("a required kind has no rows", kind)
        seen = set()
        for kind, found in rows.items():
            for row in found or ():
                if row["id"] in seen:
                    self.report("duplicate id", row["id"])
                seen.add(row["id"])
                if not row["id"].startswith(f"{kind}:{row['filePath']}:{row['startLine']}:"):
                    self.report("the id does not fit its row", row["id"])
                for field in ("name", "fqn"):
                    if not row[field]:
                        self.report(f"empty {field}", row["id"])
                size = len(row["signature"].encode("utf-8"))
                if size > MAX_SIGNATURE:
                    self.report(f"a signature of more than {MAX_SIGNATURE} bytes", f"{row['id']} has {size}")
                self.check_place(row["id"], row["filePath"], row["startLine"], row["endLine"])

    def check_relations(self, rows):
        for row in rows:
            name = f"{row['fromName']} -> {row['toName']}"
            if not row["fromName"] or not row["toName"]:
                self.report("a relation without both names", name)
            if row["relType"] not in RELATION_TYPES:
                self.report("unknown relType", row["relType"])
            self.check_place(name, row["fromFile"], row["fromLine"], row["fromLine"])

    def check_place(self, name, file, start, end):
        if not stays_inside(file):
            self.report("a path that is not inside the package", f"{name} in {file!r}")
        elif not 1 <= start <= end:
            self.report("an impossible line range", f"{name} {start}..{end}")
        elif self.source is not None:
            count = self.count_lines(file)
            if count is None:
                self.report("a file the package does not have", file)
            elif end > count:
                self.report("a line after the end of the file", f"{name} line {end} of {count}")

    def count_lines(self, file):
        if file not in self.line_counts:
            path = self.source / file
            inside = path.is_file() and path.resolve().is_relative_to(self.source.resolve())
            self.line_counts[file] = len(path.read_bytes().split(b"\n")) if inside else None
        return self.line_counts[file]


def field_names(value):
    """The names of all fields in a JSON value, at every depth."""
    if isinstance(value, dict):
        yield from value
        value = list(value.values())
    if isinstance(value, list):
        for one in value:
            yield from field_names(one)


def main():
    parser = argparse.ArgumentParser(description="Check a dependency pack.")
    parser.add_argument("pack", type=pathlib.Path)
    parser.add_argument("--source", type=pathlib.Path, help="the unpacked package")
    parser.add_argument("--move-to", type=pathlib.Path, metavar="OUT", help="folder that gets a good pack and its archive")
    parser.add_argument("--require", nargs="*", default=[], metavar="KIND", help="kinds that must have rows")
    args = parser.parse_args()
    problems = Checker(args.pack, args.source, args.require).run()
    for problem in problems:
        print(f"{args.pack.name}: {problem}", file=sys.stderr)
    if problems:
        sys.exit(1)
    if args.move_to:
        try:
            print(move_pack(args.pack, args.move_to))
        except (PackError, OSError) as error:
            sys.exit(f"validate_pack: {error}")


if __name__ == "__main__":
    main()

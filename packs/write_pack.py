#!/usr/bin/env python3
"""Writes a dependency pack: JSON Lines in, a pack directory and its archive out.

Knows no programming language. The input format is described in docs/packs.md.

    python write_pack.py --out DIR [--extra-files DIR] [INPUT.jsonl | -]
"""

import argparse
import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tarfile
import tempfile

import blake3
import pyarrow as pa
import pyarrow.parquet as pq

FORMAT_VERSION = 2
# The kinds of the pack format, in the order the manifest lists them.
KINDS = (
    "Namespace", "Class", "Interface", "Trait", "Enum", "Const", "Function",
    "Method", "Property", "Struct", "Module", "TypeAlias", "Static", "Macro",
)
ALWAYS_WRITTEN = "Function"
RELATION_TABLE = "CodeRelation"
RELATION_TYPES = ("EXTENDS", "IMPLEMENTS", "USES_TRAIT")

SYMBOL_COLUMNS = (
    "id", "name", "filePath", "startLine", "endLine", "fqn", "parent",
    "signature", "docblock", "attributes", "conditional", "aliasOf",
)
RECEIVER = "receiver"  # a 13th column, only in packs that use it
RELATION_COLUMNS = (
    "fromName", "fromFile", "fromLine", "toName", "relType", "reason", "fromFqn", "toFqn",
)
LINE_COLUMNS = {"startLine", "endLine", "fromLine"}

MANIFEST_FIELDS = (
    "id", "release", "language", "language_version", "producer_version",
    "corpus", "generator", "built_at",
)
REQUIRED = {
    "symbol": ("kind", "name", "filePath", "startLine", "endLine"),
    "relation": ("fromName", "fromFile", "fromLine", "toName", "relType"),
}
FIELDS = {
    "symbol": {"kind", RECEIVER, *SYMBOL_COLUMNS} - {"id"},
    "relation": set(RELATION_COLUMNS),
}
# These become the name of a directory.
NAME_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*")
DRIVE = re.compile(r"[A-Za-z]:")
UTC_TIME = re.compile(r"(\d{4}-\d\d-\d\d)[Tt](\d\d:\d\d:\d\d)(\.\d+)?([Zz]|[+-]00:00)")


class PackError(Exception):
    """The input or the pack is wrong; the message says where."""


def text(value, field):
    if not isinstance(value, str):
        raise PackError(f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PackError(f"{field} is not valid Unicode: {error.reason}") from None
    return value


def stays_inside(path):
    """Whether a reader can join the path to the folder of the package."""
    parts = path.split("/")
    return not ({"", ".", ".."} & set(parts) or "\\" in path or "\0" in path or DRIVE.match(path))


def parse_time(value):
    match = UTC_TIME.fullmatch(text(value, "built_at"))
    try:
        if match:
            return datetime.datetime.fromisoformat(f"{match[1]}T{match[2]}+00:00")
    except ValueError:
        pass
    raise PackError(f"built_at must be an RFC 3339 time in UTC, not {value!r}")


def check_manifest(line):
    unknown = line.keys() - {"type", "extra", *MANIFEST_FIELDS}
    if unknown:
        raise PackError(f"unknown field {min(unknown)!r} in the manifest line")
    for field in MANIFEST_FIELDS:
        if not text(line.get(field, ""), field):
            raise PackError(f"the manifest line needs {field!r}")
    for field in ("id", "release", "producer_version"):
        if not NAME_PART.fullmatch(line[field]):
            raise PackError(f"{field} cannot be part of a directory name: {line[field]!r}")
    parse_time(line["built_at"])
    if not isinstance(line.get("extra", {}), dict):
        raise PackError("extra must be an object")
    try:
        json.dumps(line.get("extra"), indent=2, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as error:
        raise PackError(f"extra is not valid Unicode: {error.reason}") from None


def check_row(line):
    kind = line["type"]
    unknown = line.keys() - FIELDS[kind] - {"type"}
    if unknown:
        raise PackError(f"unknown field {min(unknown)!r} in a {kind} line")
    for field in REQUIRED[kind]:
        if line.get(field) in (None, ""):
            raise PackError(f"a {kind} line needs {field!r}")
    row = {}
    for field in FIELDS[kind]:
        value = line.get(field, "")
        if field in LINE_COLUMNS:
            if type(value) is not int or not 1 <= value < 2**63:
                raise PackError(f"{field} must be a line number")
            row[field] = value
        else:
            row[field] = text(value, field)
    path = "filePath" if kind == "symbol" else "fromFile"
    if not stays_inside(row[path]):
        raise PackError(f"{path} is not a plain path inside the package: {row[path]!r}")
    if kind == "symbol":
        if row["kind"] not in KINDS:
            raise PackError(f"unknown kind {row['kind']!r}")
        if row["endLine"] < row["startLine"]:
            raise PackError(f"endLine {row['endLine']} is before startLine {row['startLine']}")
    elif row["relType"] not in RELATION_TYPES:
        raise PackError(f"unknown relType {row['relType']!r}")
    return row


def reject_constant(name):
    raise PackError(f"{name} is not JSON")


def read_input(stream):
    """The manifest line, the symbols and the relations of a binary stream."""
    manifest, rows = None, {"symbol": [], "relation": []}
    for number, raw in enumerate(stream, 1):
        try:
            line = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
            kind = line.get("type") if isinstance(line, dict) else None
            if (number == 1) != (kind == "manifest"):
                raise PackError("the first line, and no other, must be the manifest")
            if number == 1:
                check_manifest(line)
                manifest = line
            elif kind in ("symbol", "relation"):
                rows[kind].append(check_row(line))
            else:
                raise PackError(f"unknown type {kind!r}")
        except (PackError, ValueError) as error:
            raise PackError(f"input line {number}: {error}") from None
        except RecursionError:
            raise PackError(f"input line {number}: nested too deeply") from None
    if manifest is None:
        raise PackError("the input is empty")
    return manifest, rows["symbol"], rows["relation"]


def add_ids(rows):
    """Kind:filePath:startLine:name; the second of the same id gets ":2", and so on."""
    bases = ["{kind}:{filePath}:{startLine}:{name}".format_map(row) for row in rows]
    taken, seen = set(bases), {}
    for base, row in zip(bases, rows):
        number = seen.get(base, 0) + 1
        while number > 1 and f"{base}:{number}" in taken:  # a name can end in ":2" itself
            number += 1
        seen[base] = number
        row["id"] = base if number == 1 else f"{base}:{number}"


def write_table(path, columns, rows):
    schema = pa.schema(
        [pa.field(c, pa.int64() if c in LINE_COLUMNS else pa.string(), nullable=False) for c in columns]
    )
    table = pa.table({c: [row[c] for row in rows] for c in columns}, schema=schema)
    pq.write_table(table, path, compression="zstd")


def write_tables(directory, symbols, relations):
    """Writes one file per table and returns their names in manifest order."""
    columns = SYMBOL_COLUMNS
    if any(row[RECEIVER] for row in symbols):
        columns += (RECEIVER,)
    order = [c for c in columns if c != "id"]
    tables = []
    for kind in KINDS:
        rows = [row for row in symbols if row["kind"] == kind]
        if not rows and kind != ALWAYS_WRITTEN:
            continue
        rows.sort(key=lambda row: [row[c] for c in order])
        add_ids(rows)
        rows.sort(key=lambda row: row["id"])
        write_table(directory / f"{kind}.parquet", columns, rows)
        tables.append(kind)
    if relations:
        relations = sorted(relations, key=lambda row: [row[c] for c in RELATION_COLUMNS])
        write_table(directory / f"{RELATION_TABLE}.parquet", RELATION_COLUMNS, relations)
        tables.append(RELATION_TABLE)
    return tables


def artifact(path):
    data = path.read_bytes()
    return {
        "name": path.name,
        "byte_len": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "blake3": blake3.blake3(data).hexdigest(),
    }


def write_manifest(directory, line, tables, symbol_count):
    manifest = {
        "dependency_index_format_version": FORMAT_VERSION,
        "dependency_index_id": line["id"],
        "dependency_index_release": line["release"],
        "flavor": "facts-parquet",
        "format": "dir",
        "corpus": line["corpus"],
        "generator": line["generator"],
        "language": line["language"],
        "language_version": line["language_version"],
        "pack_version": line["producer_version"],
        "symbol_count": symbol_count,
        "contents": tables,
        "artifacts": [artifact(directory / f"{table}.parquet") for table in tables],
        "built_at": parse_time(line["built_at"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    extra = line.get("extra", {})
    clash = extra.keys() & manifest.keys()
    if clash:
        raise PackError(f"extra must not set the manifest field {min(clash)!r}")
    content = json.dumps(manifest | extra, indent=2, ensure_ascii=False) + "\n"
    (directory / "MANIFEST.json").write_text(content, encoding="utf-8", newline="\n")


def copy_extra_files(source, directory):
    if not source.is_dir():
        raise PackError(f"no folder of extra files at {source}")
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        name = path.name.lower()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise PackError(f"extra file {relative} is no regular file")
        if name in ("index.json", "manifest.json") or name.endswith(".parquet"):
            raise PackError(f"extra file {relative} has a name that readers of a pack give a meaning")
        if path.is_file():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())


def write_archive(directory, target, mtime):
    """tar with zstd whose bytes depend on the content of the pack alone."""
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in [directory, *sorted(directory.rglob("*"))]:
            entry = tarfile.TarInfo(path.relative_to(directory.parent).as_posix())
            entry.mtime = mtime
            if path.is_dir():
                entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(entry)
            else:
                data = path.read_bytes()
                entry.size, entry.mode = len(data), 0o644
                tar.addfile(entry, io.BytesIO(data))
    codec = pa.Codec("zstd", compression_level=19)
    target.write_bytes(codec.compress(content.getvalue(), asbytes=True))


def move_pack(pack, out):
    """Moves a pack, its archive and the checksum into out. After an error nothing there has changed."""
    names = (pack.name, f"{pack.name}.tar.zst", f"{pack.name}.tar.zst.sha256")
    if (out / pack.name).exists() and not (out / pack.name / "MANIFEST.json").is_file():
        raise PackError(f"{out / pack.name} exists and is no pack")
    for name in names[1:]:
        if (out / name).exists() and not (out / name).is_file():
            raise PackError(f"{out / name} exists and is no file")
    out.mkdir(parents=True, exist_ok=True)
    done = []
    with tempfile.TemporaryDirectory(prefix=".old-", dir=out) as old:
        try:
            for name in names:
                # Noted first, as Ctrl-C can come right after a move.
                if (out / name).exists():
                    done.append((out / name, pathlib.Path(old, name)))
                    os.replace(*done[-1])
                done.append((pack.with_name(name), out / name))
                os.replace(*done[-1])
        except BaseException:
            for source, target in reversed(done):
                if not source.exists():
                    os.replace(target, source)
            raise
    return out / pack.name


def write_pack(stream, out, extra_files=None):
    """Writes the directory, NAME.tar.zst and NAME.tar.zst.sha256 into out."""
    line, symbols, relations = read_input(stream)
    name = "{id}-{release}-{producer_version}".format_map(line)
    out.mkdir(parents=True, exist_ok=True)
    # Everything is made aside first, so a failure leaves no half a pack.
    with tempfile.TemporaryDirectory(prefix=".pack-", dir=out) as scratch:
        directory = pathlib.Path(scratch, name)
        directory.mkdir()
        if extra_files is not None:
            copy_extra_files(extra_files, directory)
        tables = write_tables(directory, symbols, relations)
        write_manifest(directory, line, tables, len(symbols))
        archive = pathlib.Path(scratch, f"{name}.tar.zst")
        write_archive(directory, archive, int(parse_time(line["built_at"]).timestamp()))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksum = pathlib.Path(scratch, f"{archive.name}.sha256")
        checksum.write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
        return move_pack(directory, out)


def main():
    parser = argparse.ArgumentParser(description="Write a dependency pack from JSON Lines.")
    parser.add_argument("input", nargs="?", default="-", help="JSON Lines, or - for stdin")
    parser.add_argument("--out", required=True, type=pathlib.Path, help="folder that gets the pack")
    parser.add_argument("--extra-files", type=pathlib.Path, help="folder copied into the pack")
    args = parser.parse_args()
    try:
        if args.input == "-":
            pack = write_pack(sys.stdin.buffer, args.out, args.extra_files)
        else:
            with open(args.input, "rb") as stream:
                pack = write_pack(stream, args.out, args.extra_files)
    except (PackError, OSError) as error:
        sys.exit(f"write_pack: {error}")
    print(pack)


if __name__ == "__main__":
    main()

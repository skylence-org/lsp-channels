"""Compares a pack with the one it replaces, for the summary of a plan.

Needs pyarrow. What a pack says goes through shown() of plan_summary.py, the names too.
"""

import collections
import json
import os.path
import re

import pyarrow as pa
import pyarrow.parquet as pq

from plan_summary import shown
from signed_index import sha256
from write_pack import RELATION_TABLE

PLACES = {"startLine", "endLine", "fromLine"}
# What a new version of a pack always changes in its manifest.
ALWAYS_NEW = {"artifacts", "built_at", "pack_version", "symbol_count"}
NOTICE = re.compile("licen[cs]e|copying|notice|copyright", re.I)


class Unreadable(Exception):
    """The tables of a pack cannot be read."""


def declarations(folder):
    """(table, name) -> how often each row of that name is in an unpacked pack"""
    found = collections.defaultdict(collections.Counter)
    for path in sorted(folder.glob("*.parquet")):
        try:
            rows = pq.read_table(path).to_pylist()
        except (OSError, ValueError, pa.ArrowException) as error:
            raise Unreadable(f"{path.name}: {error}") from None
        for row in rows:
            row = {field: str(value) for field, value in row.items() if field != "id"}
            if path.stem == RELATION_TABLE:
                name = f"{row.get('fromFqn') or row.get('fromName')} {row.get('relType')} {row.get('toName')}"
            else:
                name = row.get("fqn") or row.get("name")
            found[path.stem, str(name)][tuple(row.items())] += 1
    return found


def change(name, old, new):
    """One line on a row that has other values. Only the part that differs is shown."""
    parts = []
    for field in sorted(old.keys() | new.keys()):
        before, after = old.get(field, ""), new.get(field, "")
        if before != after:
            same = max(0, len(os.path.commonprefix([before, after])) - 10)
            start = "..." if same else ""
            parts.append(f'{shown(field)} "{start}{shown(before[same:])}" -> "{start}{shown(after[same:])}"')
    return f"~ {name}: {', '.join(parts)}"


def whole(sign, name, row):
    place = f"{row.get('filePath') or row.get('fromFile')}:{row.get('startLine') or row.get('fromLine')}"
    texts = [f'{field} "{shown(row[field])}"' for field in ("signature", "docblock", "aliasOf", "reason") if row.get(field)]
    return f"{sign} {name} in {shown(place)}{': ' if texts else ''}{', '.join(texts)}"


def other_files(folder):
    """What an unpacked pack has besides its tables: path -> (bytes, sha256), and the manifest."""
    files = {}
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        if path.is_file() and not (path.parent == folder and path.suffix == ".parquet") and name != "MANIFEST.json":
            files[name] = path.stat().st_size, sha256(path.read_bytes())
    manifest = json.loads((folder / "MANIFEST.json").read_text(encoding="utf-8"))
    return files, {field: json.dumps(value) for field, value in manifest.items() if field not in ALWAYS_NEW}


def compare_files(old, new):
    (before, old_manifest), (after, new_manifest) = old, new
    # A licence first: that is what a correction is most often about.
    names = sorted(before.keys() | after.keys(), key=lambda name: (not NOTICE.search(name), name))
    lines = []
    for name in names:
        if name not in after:
            lines.append(f"- file {shown(name)}, {before[name][0]:,} bytes")
        elif name not in before:
            lines.append(f"+ file {shown(name)}, {after[name][0]:,} bytes")
        elif before[name] != after[name]:
            lines.append(f"~ file {shown(name)}, {before[name][0]:,} -> {after[name][0]:,} bytes")
    if old_manifest != new_manifest:
        lines.append(change("MANIFEST.json", old_manifest, new_manifest))
    return lines


def compare(old, new, old_files, new_files):
    """What is different between two packs, as lines of text."""
    files = compare_files(old_files, new_files)
    changed, moved, came, went = [], [], [], []
    for key in sorted(old.keys() | new.keys()):
        name = f"{shown(key[0])} {shown(key[1])}"
        before = [dict(row) for row in sorted((old[key] - new[key]).elements())]
        after = [dict(row) for row in sorted((new[key] - old[key]).elements())]
        for one, other in zip(before, after):
            fields = {field for field in one.keys() | other.keys() if one.get(field) != other.get(field)}
            (moved if fields <= PLACES else changed).append(change(name, one, other))
        both = min(len(before), len(after))
        went += [whole("-", name, row) for row in before[both:]]
        came += [whole("+", name, row) for row in after[both:]]
    return [f"{len(changed)} changed, {len(came)} came, {len(went)} went, {len(moved)} only have another line number. "
            f"{len(files)} differences besides the declarations.",
            *files, *changed, *came, *went, *moved]

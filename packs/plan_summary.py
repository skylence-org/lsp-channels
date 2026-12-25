"""Writes the summary of a plan, for the person who approves it.

Names and texts in a pack come from strangers, and so do the names of its fields,
files, tables and columns. All of it goes through shown(), as printable ASCII, and
stands in code: in a block after a sign at the start of the line, or between
backticks. So none of it can end the block, hide or look like a part of the summary.
"""

import collections
import json
import os.path
import re

import pyarrow as pa
import pyarrow.parquet as pq

from signed_index import sha256, utc_time
from validate_pack import PLAIN_NAME
from write_pack import RELATION_TABLE

# GitHub shows nothing of a summary above 1 MiB. So every part has its room, and says
# what it left out.
NEW_ROOM = 300_000  # bytes of the table of new packs
ROOM = 80_000  # bytes of each other table
DIFFERENCES_ROOM = 200_000  # bytes of all differences
LINES_PER_PACK = 60
LINES = 600
WIDTH = 300
VALUE = 90  # characters of one value
PLACES = {"startLine", "endLine", "fromLine"}
# Fields of an entry that need no name in a table: two are made from the sha256, and
# the others have a column.
IN_COLUMNS = {"key", "key_immutable", "pack_version", "size", "symbol_count"}
# What a new version of a pack always changes in its manifest.
ALWAYS_NEW = {"artifacts", "built_at", "pack_version", "symbol_count"}


NOTICE = re.compile("licen[cs]e|copying|notice|copyright", re.I)


class Unreadable(Exception):
    """The tables of a pack cannot be read."""


def shown(value, limit=VALUE):
    """value as printable ASCII on one line, cut at limit."""
    text = str(value).encode("unicode_escape").decode("ascii")
    return text if len(text) <= limit else f"{text[:limit]} [cut, {len(text) - limit} more]"


def code(text, limit=WIDTH):
    """text as code, inside a table too."""
    return "`" + (shown(text, limit) or " ").replace("`", "'").replace("|", "\\|") + "`"


def field_name(field):
    return field if PLAIN_NAME.fullmatch(field) else code(field, VALUE)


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


def fitting(lines, room):
    """As many of the lines as there is room for."""
    for number, line in enumerate(lines):
        room -= len(line) + 1
        if room < 0:
            return lines[:number]
    return lines


def section(title, head, rows, room=ROOM):
    if not rows:
        return []
    rows = [f"| {' | '.join(row)} |" for row in rows]
    some = fitting(rows, room)
    cut = ["", f"**[cut: {len(rows) - len(some)} more rows are not shown]**"] if len(some) < len(rows) else []
    return ["", f"## {title}: {len(rows)}", "", f"| {' | '.join(head)} |", "|---" * len(head) + "|", *some, *cut]


def of(entry):
    return [code(entry["pack_version"]), f"{entry['size']:,}", f"{entry['symbol_count']:,}"]


def value(entry, field):
    return code(entry[field], VALUE) if field in entry else "none"


def fields(entry):
    return ", ".join(f"{field_name(field)} {value(entry, field)}" for field in sorted(entry.keys() - IN_COLUMNS))


def changed_fields(old, new):
    return ", ".join(f"{field_name(field)} {value(old, field)} -> {value(new, field)}"
                     for field in sorted((old.keys() | new.keys()) - IN_COLUMNS) if old.get(field) != new.get(field))


def age(old, new):
    minutes = int((utc_time(new) - utc_time(old)).total_seconds()) // 60
    for size, unit in ((24 * 60, "days"), (60, "hours")):
        if minutes >= 2 * size:
            return f"{minutes // size} {unit}"
    return f"{minutes} minutes"


def render(source, args, base, merge, outputs, differences):
    """The summary as Markdown. args are those of plan."""
    commit = args.commit
    new = [pack for pack in merge.added if pack.old is None]
    replaced = [pack for pack in merge.added if pack.old is not None]
    lines = [f"# Plan for {code(source.channel)}", ""]
    if outputs["changed"] == "yes":
        lines += [f"sha256 of index.json: **{code(outputs['index_sha256'])}**", "",
                  f"- **{len(new)} new, {len(replaced)} replaced, {len(merge.removed)} withdrawn**",
                  f"- sequence {outputs['sequence']}, issued at {code(args.issued_at)}"]
    else:
        lines += ["**Nothing to publish:** the live channel has all of this already.", ""]
    if base["sequence"]:
        lines += [f"- made from the live index with sequence {base['sequence']}, issued at {code(base['issued_at'])}, "
                  f"{age(base['issued_at'], args.issued_at)} earlier. If you know of a later one, somebody put an old "
                  "index back: do not approve"]
    else:
        lines += ["- the channel is new, it has no index yet"]
    lines += [f"- source {code(source.name)}, repository {source.repository_id}, "
              + ("no build: this plan only withdraws" if args.withdraw_only else f"commit {code(commit)}")]
    last = base["sources"].get(source.name)
    if args.withdraw_only:
        pass
    elif last is None:
        lines += ["- nothing of this source was published before, so there is no commit to compare with"]
    elif last != commit:
        lines += [f"- last published commit {code(last)}. The repository is not public, and its name is not here. With "
                  "access to it, this opens the comparison:", "", "```sh",
                  f'open "$(gh api repositories/{source.repository_id} --jq .html_url)/compare/{last}...{commit}"', "```"]
    else:
        lines += ["- the last published commit is the same one"]

    def live(version):
        return f"**{code(version)} stays published**" if version else "not in the live index"

    head = ("pack", "release", "pack_version", "bytes", "declarations")
    lines += section("Lines in withdrawn/ that take nothing out", ("pack", "release", "up to pack_version", "now", "reason"),
                     [[code(pack_id), code(release), code(version), live(now), code(reason)]
                      for pack_id, release, version, now, reason in sorted(merge.idle, key=lambda one: one[3] is None)])
    lines += section("Withdrawn", (*head, "reason"), [[code(pack_id), code(release), *of(entry), code(reason)]
                                                      for pack_id, release, entry, reason in merge.removed])
    lines += section("Replaced", (*head, "what else differs"),
                     [[code(pack.id), code(pack.release),
                       *(f"{old} -> {now}" for old, now in zip(of(pack.old), of(pack.entry))),
                       changed_fields(pack.old, pack.entry)] for pack in replaced])
    lines += section("New", (*head, "what else the index says"),
                     [[code(pack.id), code(pack.release), *of(pack.entry), fields(pack.entry)] for pack in new], NEW_ROOM)
    lines += section("Left out, because they are withdrawn", head,
                     [[code(pack.id), code(pack.release), *of(pack.entry)] for pack in merge.held])
    lines += section("Lines in replace/ that this build does not use", ("pack", "release", "pack_version", "now"),
                     [[code(pack_id), code(release), code(version), live(now)]
                      for pack_id, release, version, now in merge.unused])
    end = []
    if outputs["changed"] == "yes":
        end = ["", "## Do not approve when", "",
               "- you know a later live index than the one named above, by its sequence or its time",
               "- a line above says that a release stays published, and it was meant to go",
               "- a pack that was withdrawn before is under New, and nobody corrected it",
               "- the summary starts with the note that lost_commit was given, and you know of no force push",
               "- this is another attempt of the run than the one you read",
               "- another plan of this channel is approved already: reject this one"]
    left, room = LINES, DIFFERENCES_ROOM
    for number, pack in enumerate(replaced):
        found = [shown_line(line) for line in differences[pack.id, pack.release]]
        some = found[:max(1, min(LINES_PER_PACK, left))]
        block = ["", f"## Differences in {code(pack.id + '@' + pack.release)}", "", "```text", *some]
        if len(some) < len(found):
            block += [f"[cut: {len(found) - len(some)} more lines are not shown]"]
        block += ["```"]
        if fitting(block, room) != block:
            lines += ["", f"**[cut: the differences of {len(replaced) - number} more packs are not shown]**"]
            break
        left -= len(some)
        room -= sum(len(line) + 1 for line in block)
        lines += block
    # Each of them is one line, also when a text got here in another way than shown().
    return "\n".join(line if line.isascii() and line.isprintable() else shown(line, WIDTH) for line in lines + end) + "\n"


def shown_line(line):
    return line if len(line) <= WIDTH else f"{line[:WIDTH]} [cut, {len(line) - WIDTH} more]"

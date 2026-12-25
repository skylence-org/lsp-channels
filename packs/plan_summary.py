"""Writes the two summaries of a plan, for the person who approves it: tables() is that
of check_plan.py, with what will be signed, and findings() that of channel_index.py
plan, with what it found in the packs.

Names and texts in a pack come from strangers, and so do the names of its fields,
files, tables and columns. All of it goes through shown(), as printable ASCII, and
stands in code: in a block after a sign at the start of the line, or between
backticks. So none of it can end the block, hide or look like a part of the summary.
"""

import collections
import re

from signed_index import one_line, utc_time

# GitHub shows nothing of a summary above 1 MiB. So every part has its room, and says
# what it left out.
PACKS_ROOM = 300_000  # bytes of the table of new packs, and of that of replaced ones
ROOM = 80_000  # bytes of each other table
DIFFERENCES_ROOM = 200_000  # bytes of all differences
LINES_PER_PACK = 60
LINES = 600
WIDTH = 300
VALUE = 90  # characters of one value
# Fields of an entry that need no name in a table: two are made from the sha256, and
# the others have a column.
IN_COLUMNS = {"key", "key_immutable", "pack_version", "size", "symbol_count"}


# What check_plan.py found in the build beside the new packs:
#   left    (name, the line of withdrawn/ that says why, or None) of each archive that is
#           not in the index
#   gone    id -> number of live releases, for the packs of the source that it brings no
#           release of. None without a build
#   older   the number of live releases that it does not bring of the other packs
Build = collections.namedtuple("Build", "left gone older")


def shown(value, limit=VALUE):
    """value as printable ASCII on one line, cut at limit."""
    text = str(value).encode("unicode_escape").decode("ascii")
    return text if len(text) <= limit else f"{text[:limit]} [cut, {len(text) - limit} more]"


def code(text, limit=WIDTH):
    """text as code, inside a table too."""
    return "`" + (shown(text, limit) or " ").replace("`", "'").replace("|", "\\|") + "`"


def field_name(field):
    return field if re.fullmatch("[A-Za-z0-9_]+", field) else code(field, VALUE)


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


def text(lines):
    # Each of them is one line, also when a text got here in another way than shown().
    return "\n".join(line if line.isascii() and line.isprintable() else shown(line, WIDTH) for line in lines) + "\n"


def made_from(base, issued_at):
    if not base["sequence"]:
        return "- the channel is new, it has no index yet"
    return (f"- made from the live index with sequence {base['sequence']}, issued at {code(base['issued_at'])}, "
            f"{age(base['issued_at'], issued_at)} earlier. If you know of a later one, somebody put an old index back: "
            "do not approve")


def live(version):
    return f"**{code(version)} stays published**" if version else "not in the live index"


def idle(merge):
    return section("Lines in withdrawn/ that take nothing out", ("pack", "release", "up to pack_version", "now", "reason"),
                   [[code(pack_id), code(release), code(version), live(now), code(reason)]
                    for pack_id, release, version, now, reason in sorted(merge.idle, key=lambda one: (one[3] is None, one))])


def unused(merge):
    return section("Lines in replace/ that this build does not use", ("pack", "release", "pack_version", "now"),
                   [[code(pack_id), code(release), code(version), live(now)]
                    for pack_id, release, version, now in sorted(merge.unused, key=str)])


def beside(build):
    """What the build has and the index has not, and the other way round."""
    lines = section("In the build, but not in the index", ("file", "why"),
                    [[f"**{code(name)}**", "withdrawn/ names it" if why else "**nobody says why**"]
                     for name, why in sorted(build.left, key=lambda one: (one[1] is not None, one[0]))])
    if build.gone:
        lines += section("Live, but the build brings no release of it", ("pack", "live releases"),
                         [[f"**{code(pack_id)}**", str(number)] for pack_id, number in sorted(build.gone.items())])
        lines += ["", "These packs stay published. Lines in withdrawn/ take them out."]
    return lines


def counts(merge, build):
    replaced = sum(pack.old is not None for pack in merge.added)
    said = (f"{len(merge.added) - replaced} new, {replaced} replaced, {len(merge.removed)} withdrawn, "
            f"{len(build.left)} of the build left out")
    if build.gone is not None:
        said += f", {len(build.gone)} live packs not built any more, {build.older} older releases of the others"
    return said


def log(merge):
    """A line for the log for each release that changes, all of them. It begins with a word
    of ours, and one_line takes out what a runner looks for elsewhere in a line."""
    lines = {"new": [], "replaced": [], "withdrawn": []}
    for pack in merge.added:
        version = pack.entry["pack_version"]
        if pack.old is None:
            lines["new"].append((pack.id, pack.release, version))
        else:
            lines["replaced"].append((pack.id, pack.release, f"{pack.old['pack_version']} -> {version}"))
    for pack_id, release, entry, _ in merge.removed:
        lines["withdrawn"].append((pack_id, release, entry["pack_version"]))
    return "".join(one_line(f"{what}: {' '.join(shown(text, WIDTH) for text in one)}") + "\n"
                   for what, ones in lines.items() for one in sorted(ones))


def nothing(source, base, merge, issued_at, build):
    """The summary of check_plan.py when there is nothing to sign, as Markdown."""
    lines = [f"# Nothing to publish for {code(source.channel)}", "",
             "The live channel has all of the build already, apart from what withdrawn/ names. This job compared the sha256 "
             "of each archive.", "", f"- **{counts(merge, build)}**", made_from(base, issued_at)]
    return text(lines + beside(build) + idle(merge) + unused(merge))


HEAD = ("pack", "release", "pack_version", "bytes", "declarations")


def tables(source, args, base, merge, issued_at, digest, build):
    """What will be signed, as Markdown. args are those of check_plan.py."""
    new = [pack for pack in merge.added if pack.old is None]
    replaced = [pack for pack in merge.added if pack.old is not None]
    lines = []
    if args.lost_commit:
        lines += [f"**lost_commit was given, {code(args.lost_commit)}: nobody checked that this build comes after the "
                  "published one. Approve only if you know of the force push.**", ""]
    lines += [f"# To sign for {code(source.channel)}", "", f"sha256 of index.json: **{code(digest)}**", "",
              f"- **{counts(merge, build)}**",
              f"- sequence {base['sequence'] + 1}, issued at {code(issued_at)}", made_from(base, issued_at)]
    if args.withdraw_only:
        lines += [f"- source {code(source.name)}, no build: this plan only withdraws"]
    else:
        run = f"repositories/{source.repository_id}/actions/runs/{args.run_id}"
        lines += [f"- source {code(source.name)}, repository {source.repository_id}, run {args.run_id}, commit "
                  f"{code(args.commit)}"]
        last = base["sources"].get(source.name)
        if last is None:
            lines += ["- nothing of this source was published before, so there is no commit to compare with"]
        elif last == args.commit:
            lines += ["- the last published commit is the same one"]
        else:
            lines += [f"- last published commit {code(last)}"]
        lines += ["- the repository is not public, and its name is not here. With access to it, this opens the run"
                  + (":" if last in (None, args.commit) else " and the comparison of the commits:"), "", "```sh",
                  f'open "$(gh api {run} --jq .html_url)"']
        if last not in (None, args.commit):
            lines += [f'open "$(gh api repositories/{source.repository_id} --jq .html_url)/compare/{last}...{args.commit}"']
        lines += ["```"]
    lines += ["", "This job made the index once more, from the live one, the two lists and the new entries, and found the "
              "archive of each new entry in the build. It opened none: that a pack is valid, its declarations, its licence, "
              "its language and what else the index says of it, and how a replaced one differs, is the word of the job Plan."]
    lines += beside(build) + idle(merge)
    lines += section("Withdrawn", (*HEAD, "reason"), [[code(pack_id), code(release), *of(entry), code(reason)]
                                                      for pack_id, release, entry, reason in merge.removed])
    lines += section("Replaced", (*HEAD, "what else differs"),
                     [[code(pack.id), code(pack.release),
                       *(f"{old} -> {now}" for old, now in zip(of(pack.old), of(pack.entry))),
                       changed_fields(pack.old, pack.entry)] for pack in replaced], PACKS_ROOM)
    lines += section("New", (*HEAD, "what else the index says"),
                     [[code(pack.id), code(pack.release), *of(pack.entry),
                       ("" if "license" in pack.entry else "**no licence**, ") + fields(pack.entry)] for pack in new], PACKS_ROOM)
    lines += unused(merge)
    lines += ["", "## Do not approve when", "",
              "- you know a later live index than the one named above, by its sequence or its time",
              "- the channel is new by the words above, and you know that it is not",
              "- the comparison shows that the commit of the build is older than the last published one",
              "- a table is cut: what it does not show is signed all the same",
              "- a file of the build is left out, and nobody says why",
              "- a pack that is not built any more was meant to go: withdraw it first",
              "- a line above says that a release stays published, and it was meant to go",
              "- a pack that was withdrawn before is under New, and nobody corrected it",
              "- lost_commit was given, and you know of no force push",
              "- the log of the job Check does not name the same sha256, numbers and releases: only that job can write it",
              "- this is another attempt of the run than the one you read",
              "- another plan of this channel is approved already: reject this one"]
    return text(lines)


def findings(source, merge, digest, opened, differences):
    """What plan found in the packs, as Markdown. digest is that of index.json, or None
    when nothing changes."""
    lines = [f"# In the packs for {code(source.channel)}", ""]
    if digest:
        lines += [f"sha256 of index.json: {code(digest)}", "",
                  f"No other job opens the packs. That these {opened} are good, and all of the text below, is the word of "
                  "this job alone. What will be signed is in the summary of the job Check."]
    else:
        lines += ["This job found nothing to publish. Whether that is true is in the summary of the job Check."]
    lines += section("Left out, because they are withdrawn", HEAD,
                     [[code(pack.id), code(pack.release), *of(pack.entry)] for pack in merge.held])
    replaced = [pack for pack in merge.added if pack.old is not None]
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
    return text(lines)


def shown_line(line):
    return line if len(line) <= WIDTH else f"{line[:WIDTH]} [cut, {len(line) - WIDTH} more]"

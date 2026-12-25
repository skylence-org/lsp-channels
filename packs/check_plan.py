#!/usr/bin/env python3
"""Checks the index that channel_index.py plan made, before anybody signs it.

    check_plan.py --source NAME --index FILE --base-url URL --out OUT --build DIR
                  --commit SHA --published SHA|none --run-id N [--lost-commit SHA] [--bootstrap]
    check_plan.py --source NAME --index FILE --base-url URL --out OUT --withdraw-only

plan opens files that strangers made, so its word alone is not enough for a signature.
This reads FILE as text of a stranger, takes only its new and changed entries, and
makes the index once more: from the live one, which it reads itself, withdrawn/ and
replace/. It refuses FILE when that gives other bytes. Each of those entries has to be
one that the source may bring, for the commit of the build, under the address that
goes with its sha256. And DIR, what fetch_build.py left, has to have the archive, with
this name, size and sha256. An archive that withdrawn/ names is refused under any id and
release that its name can be read as.

When there is no FILE, plan says that nothing changes. That is refused when withdrawn/
takes something out, or when DIR has an archive that is neither live nor withdrawn.

A source can stop building a pack, and the live one stays all the same. So the packs
of this source that DIR has no release of are named, and nothing is refused for them.

It hashes archives and opens none. So it stays the word of plan that a pack is valid,
and what it says of itself: the number of declarations, language, licence and the other
texts in its entry. The new folder OUT gets

    index.json     the bytes to sign
    archives       for sha256sum -c: the archives that this index is the first to name,
                   as archives/ADDRESS
    summary.md     for the person who approves

and without a change only summary.md. On stdout it prints lines for $GITHUB_OUTPUT:
changed (yes or no), and with a change channel, index_sha256, archives_sha256, and
live, the sha256 of the live index.signed.json, or none. On stderr it names each new,
replaced and withdrawn release and gives the numbers, for the log.

It needs cosign 3, and nothing but the standard library of Python.
"""

import argparse
import collections
import datetime
import pathlib
import re
import sys

import plan_summary
from channels import find_source, read_replace, read_withdrawn
from next_index import (
    ARCHIVE_SUFFIX, ENTRY_FIELDS, MANIFEST_FIELDS, PACK_VERSION, Merge, Pack, archive_key, check_arguments, is_reserved,
    is_text, next_index, read_base,
)
from signed_index import MAX_INDEX, NAME, ChannelError, is_higher, one_line, parse_index, release_id, releases, sha256


def new_pack(source, commit, pack_id, release, entry):
    """The pack that an entry of the plan stands for, if it can be one of this source."""
    def need(condition, wanted):
        if not condition:
            raise ChannelError(f"the plan has an entry for {pack_id!r} {release!r} that is new or changed, and {wanted}")

    need(NAME.fullmatch(pack_id) and NAME.fullmatch(release), "its names are not made of letters, digits and . _ + ~ -")
    need(PACK_VERSION.fullmatch(entry["pack_version"]), "its pack_version is not made of letters, digits and . _ + ~")
    need(source.may_bring(pack_id), f"the source {source.name} may not bring it")
    need(not is_reserved(f"{pack_id}-{release}"), "Windows cannot have a folder of its name")
    need(entry.get("source_commit") == commit, f"it is not from the commit {commit}")
    need(re.fullmatch("[0-9a-f]{64}", entry["sha256"]), "its sha256 is none")
    key = archive_key(source.channel, pack_id, release, entry["sha256"])
    need(entry["key"] == key and entry.get("key_immutable") == key, f"its address is not {key}")
    need(entry["size"] > 0 and entry["symbol_count"] > 0, "it is empty")
    for field in ("language_version", *(MANIFEST_FIELDS.keys() & entry.keys())):
        need(is_text(entry[field]), f"{field} is no text for the index")
    return Pack(pack_id, release, {field: value for field, value in entry.items() if field in ENTRY_FIELDS}, None, None)


def differs(planned, made):
    """Where two indexes are not the same, for a message."""
    where = [field for field in sorted(planned.keys() | made.keys()) if planned.get(field) != made.get(field)]
    packs = [one["dependency_indexes"] for one in (planned, made)]
    ids = [pack_id for pack_id in sorted(packs[0].keys() | packs[1].keys()) if packs[0].get(pack_id) != packs[1].get(pack_id)]
    return ", ".join(map(repr, where + ids)) or "only the way it is written"


def read_build(folder):
    """name -> (size, sha256) of the archives in a build"""
    files = {}
    for path in sorted(folder.iterdir()):
        if path.is_symlink() or not path.is_file():
            raise ChannelError(f"{path.name!r} is no plain file, and fetch_build.py leaves nothing else")
        if path.name.endswith(ARCHIVE_SUFFIX):
            data = path.read_bytes()
            files[path.name] = len(data), sha256(data)
    return files


def withdrawn_lines(name, withdrawn):
    """(release_id, pack_version, whether that is above the line) for each line of
    withdrawn/ that an archive can be meant by. Where the id ends in its name and the
    release begins is not known here, so every place counts."""
    *parts, version = name.removesuffix(ARCHIVE_SUFFIX).split("-")
    for end in range(1, len(parts)):
        key = release_id("-".join(parts[:end]), "-".join(parts[end:]))
        if key in withdrawn:
            yield key, version, is_higher(version, withdrawn[key][2])


def not_built(source, index, build, left):
    """Of what the index has from this source: id -> number of releases, for the packs that
    the build brings no release of, and the number of releases that it does not bring of
    the others. left is as in plan_summary.Build."""
    digests = {digest for _, digest in build.values()}
    # What a line in withdrawn/ keeps out of the index is built all the same. And a file
    # that nobody gives a reason for counts for every id that it can be of.
    brought = {why[0] for _, why in left if why}
    unknown = tuple(name.lower() for name, why in left if not why)
    missing = collections.Counter()
    for (pack_id, _), entry in releases(index).items():
        if entry["sha256"] in digests:
            brought.add(pack_id.lower())
        elif source.may_bring(pack_id):
            missing[pack_id] += 1
    gone = {pack_id: number for pack_id, number in missing.items()
            if pack_id.lower() not in brought and not any(name.startswith(f"{pack_id.lower()}-") for name in unknown)}
    return gone, sum(missing.values()) - sum(gone.values())


def check(args):
    check_arguments(args, "build", "commit", "published", "run_id")
    if args.lost_commit and (args.withdraw_only or args.lost_commit != args.published):
        raise ChannelError(f"--lost-commit names {args.lost_commit}, but the published commit is {args.published}")
    if args.out.exists():
        raise ChannelError(f"{args.out} exists; give a new folder")
    source = find_source(args.source)
    data = planned = None
    issued_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.index.exists():
        with open(args.index, "rb") as file:
            data = file.read(MAX_INDEX + 1)
        if len(data) > MAX_INDEX:
            raise ChannelError("the index of the plan is more than a client reads")
        planned = parse_index(data, source.channel)
        issued_at = planned["issued_at"]
    live, base = read_base(args, source, issued_at)
    withdrawn, replace = read_withdrawn(source.channel), read_replace(source.channel)

    known = releases(base)
    packs = [new_pack(source, args.commit, *key, entry) for key, entry in sorted(releases(planned or base).items())
             if known.get(key) != entry]
    if args.withdraw_only and packs:
        raise ChannelError(f"the plan only withdraws, and still has another entry for {packs[0].id}@{packs[0].release}")
    merge = Merge(base, packs, withdrawn, replace)
    if planned:
        if not (merge.added or merge.removed):
            raise ChannelError("the plan changes no pack, so there is nothing to sign")
        made = next_index(source, args, issued_at, base, merge)
        if made != data:
            raise ChannelError("the index of the plan is not the one that the live index, its new entries, withdrawn/ and "
                               f"replace/ make. What differs: {differs(planned, parse_index(made, source.channel))}")

    build = read_build(args.build) if args.build else {}
    for pack in merge.added:
        name = f"{pack.id}-{pack.release}-{pack.entry['pack_version']}{ARCHIVE_SUFFIX}"
        if build.get(name) != (pack.entry["size"], pack.entry["sha256"]):
            raise ChannelError(f"the plan has an entry for {pack.id}@{pack.release}, and the build has no {name} with its "
                               "size and its sha256")
        # As Merge asks it of the id and the release that plan gives: a corrected pack needs both.
        if not all(higher and (key, version) in replace for key, version, higher in withdrawn_lines(name, withdrawn)):
            raise ChannelError(f"the plan has an entry for {pack.id}@{pack.release}, and withdrawn/ names {name}")
    listed = {entry["sha256"] for entry in releases(merge.index).values()}
    left = [(name, next((key for key, _, higher in withdrawn_lines(name, withdrawn) if not higher), None))
            for name, (_, digest) in build.items() if digest not in listed]
    # Merge knows only the entries of the plan, and not what a line keeps out of the build.
    merge.idle = [line for line in merge.idle if release_id(*line[:2]) not in dict(left).values()]
    if not planned:
        missing = [f"{pack_id}@{release} is withdrawn" for pack_id, release, *_ in merge.removed]
        missing += [f"{name} is not live" for name, why in left if not why]
        if missing or args.withdraw_only or live is None:
            raise ChannelError("the plan says that nothing changes, and that is wrong: "
                               f"{'; '.join(missing) or 'there has to be something to sign'}")

    gone, older = not_built(source, merge.index, build, left) if args.build else (None, 0)
    found = plan_summary.Build(left, gone, older)
    args.out.mkdir(parents=True)
    said = plan_summary.log(merge) + plan_summary.counts(merge, found)
    if planned:
        archives = "".join(f"{pack.entry['sha256']}  archives/{pack.entry['key']}\n" for pack in merge.added).encode()
        (args.out / "index.json").write_bytes(data)
        (args.out / "archives").write_bytes(archives)
        summary = plan_summary.tables(source, args, base, merge, issued_at, sha256(data), found)
        print(f"changed=yes\nchannel={source.channel}\nindex_sha256={sha256(data)}\narchives_sha256={sha256(archives)}\n"
              f"live={live.digest if live else 'none'}")
        said += f". To sign: index.json with the sha256 {sha256(data)}"
    else:
        summary = plan_summary.nothing(source, base, merge, issued_at, found)
        print("changed=no")
    (args.out / "summary.md").write_text(summary, encoding="ascii")
    print(said, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--source", required=True, metavar="NAME", help="a source in channels.json")
    parser.add_argument("--index", required=True, type=pathlib.Path, metavar="FILE",
                        help="index.json of the plan, if it made one")
    parser.add_argument("--base-url", required=True, metavar="URL", help="the public address the channels are below")
    parser.add_argument("--out", required=True, type=pathlib.Path, metavar="OUT", help="a folder that does not exist yet")
    parser.add_argument("--build", type=pathlib.Path, metavar="DIR", help="the packs that fetch_build.py left")
    parser.add_argument("--commit", metavar="SHA", help="the commit of the build, from fetch_build.py")
    parser.add_argument("--published", metavar="SHA", help="the commit fetch_build.py compared with, or none")
    parser.add_argument("--run-id", type=int, metavar="N", help="the run that built the packs")
    parser.add_argument("--lost-commit", metavar="SHA", help="what fetch_build.py got as --after-force-push")
    parser.add_argument("--withdraw-only", action="store_true", help="the plan has no build, it only withdraws")
    parser.add_argument("--bootstrap", action="store_true", help="the channel has no index yet")
    args = parser.parse_args()
    try:
        check(args)
    except (ChannelError, OSError) as error:
        sys.exit(f"check_plan: {one_line(error)}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Checks the index that channel_index.py plan made, before anybody signs it.

    check_plan.py --source NAME --index FILE --base-url URL --out OUT
                  --commit SHA --published SHA|none --run-id N [--lost-commit SHA] [--bootstrap]
    check_plan.py --source NAME --index FILE --base-url URL --out OUT --withdraw-only

plan opens files that strangers made, so its word alone is not enough for a signature.
This reads FILE as text of a stranger, takes only its new and changed entries, and
makes the index once more: from the live one, which it reads itself, withdrawn/ and
replace/. It refuses FILE when that gives other bytes. Each of those entries has to be
one that the source may bring, for the commit of the build, under the address that
goes with its sha256.

It opens no pack. That the packs are good stays the word of plan. The new folder OUT
gets

    index.json     the bytes to sign
    archives       for sha256sum -c: the archives that this index is the first to name,
                   as archives/ADDRESS
    summary.md     for the person who approves

On stdout it prints lines for $GITHUB_OUTPUT: channel, index_sha256, archives_sha256,
and live, the sha256 of the live index.signed.json, or none.

It needs cosign 3, and nothing but the standard library of Python.
"""

import argparse
import pathlib
import re
import sys

import plan_summary
from channels import find_source, read_replace, read_withdrawn
from next_index import (
    ENTRY_FIELDS, MANIFEST_FIELDS, Merge, Pack, archive_key, check_arguments, is_reserved, is_text, next_index, read_base,
)
from signed_index import MAX_INDEX, NAME, ChannelError, one_line, parse_index, releases, sha256


def new_pack(source, commit, pack_id, release, entry):
    """The pack that an entry of the plan stands for, if it can be one of this source."""
    def need(condition, wanted):
        if not condition:
            raise ChannelError(f"the plan has an entry for {pack_id!r} {release!r} that is new or changed, and {wanted}")

    need(NAME.fullmatch(pack_id) and NAME.fullmatch(release) and NAME.fullmatch(entry["pack_version"]),
         "its names are not made of letters, digits and . _ + ~ -")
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


def check(args):
    check_arguments(args, "commit", "published", "run_id")
    if args.lost_commit and (args.withdraw_only or args.lost_commit != args.published):
        raise ChannelError(f"--lost-commit names {args.lost_commit}, but the published commit is {args.published}")
    if args.out.exists():
        raise ChannelError(f"{args.out} exists; give a new folder")
    source = find_source(args.source)
    with open(args.index, "rb") as file:
        data = file.read(MAX_INDEX + 1)
    if len(data) > MAX_INDEX:
        raise ChannelError("the index of the plan is more than a client reads")
    planned = parse_index(data, source.channel)
    live, base = read_base(args, source, planned["issued_at"])

    known = releases(base)
    packs = [new_pack(source, args.commit, *key, entry) for key, entry in sorted(releases(planned).items())
             if known.get(key) != entry]
    if args.withdraw_only and packs:
        raise ChannelError(f"the plan only withdraws, and still has another entry for {packs[0].id}@{packs[0].release}")
    merge = Merge(base, packs, read_withdrawn(source.channel), read_replace(source.channel))
    if not (merge.added or merge.removed):
        raise ChannelError("the plan changes no pack, so there is nothing to sign")
    made = next_index(source, args, planned["issued_at"], base, merge)
    if made != data:
        raise ChannelError("the index of the plan is not the one that the live index, its new entries, withdrawn/ and "
                           f"replace/ make. What differs: {differs(planned, parse_index(made, source.channel))}")

    archives = "".join(f"{pack.entry['sha256']}  archives/{pack.entry['key']}\n" for pack in merge.added).encode()
    args.out.mkdir(parents=True)
    (args.out / "index.json").write_bytes(data)
    (args.out / "archives").write_bytes(archives)
    summary = plan_summary.tables(source, args, base, merge, planned["issued_at"], sha256(data))
    (args.out / "summary.md").write_text(summary, encoding="ascii")
    print(f"channel={source.channel}\nindex_sha256={sha256(data)}\narchives_sha256={sha256(archives)}\n"
          f"live={live.digest if live else 'none'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--source", required=True, metavar="NAME", help="a source in channels.json")
    parser.add_argument("--index", required=True, type=pathlib.Path, metavar="FILE", help="index.json of the plan")
    parser.add_argument("--base-url", required=True, metavar="URL", help="the public address the channels are below")
    parser.add_argument("--out", required=True, type=pathlib.Path, metavar="OUT", help="a folder that does not exist yet")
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

"""What the next index of a channel is: the live one, the new packs and the two lists.

channel_index.py plan makes an index with this, and check_plan.py makes it once more
in another job, out of nothing but the live index and the new entries. So nothing here
opens a pack, and nothing but the standard library of Python is needed.
"""

import collections
import copy
import datetime
import json
import re

from signed_index import (
    COMMIT, MAX_INDEX, ChannelError, is_higher, parse_index, read_live, release_id, releases, utc_time, version_key,
)

ARCHIVE_SUFFIX = ".tar.zst"
# A NAME without a -. An archive is named id-release-pack_version, and an id and a release
# may have a - themselves. So at least the end of the name can be read in one way only.
PACK_VERSION = re.compile("[A-Za-z0-9][A-Za-z0-9._+~]*")
MAX_VALUE = 500  # characters of a text that goes into the index
# Taken from the manifest into the entry, when it has them: the name in the index, and
# another name that the manifest may use.
MANIFEST_FIELDS = {"language": None, "license": "licence", "package_version": "version", "producer_version": None,
                   "source_package": "package", "source_sha256": None, "version_match": None}
# What this tool writes into an entry. On a replacement no old value of these stays.
ENTRY_FIELDS = {
    "key", "key_immutable", "language_version", "pack_version", "sha256", "size", "source_commit", "symbol_count",
    *MANIFEST_FIELDS,
}

# old: the entry this pack replaces, or None
Pack = collections.namedtuple("Pack", "id release entry path old")


def archive_key(channel, pack_id, release, digest):
    return f"{channel}/{pack_id}/{release}/{pack_id}-{release}-{digest[:12]}{ARCHIVE_SUFFIX}"


def is_reserved(name):
    """Whether Windows takes a name of a file or a folder for a device: aux, NUL.txt."""
    return re.fullmatch("con|prn|aux|nul|conin[$]|conout[$]|(com|lpt)[0-9\u00b9\u00b2\u00b3]",
                        name.split(".")[0].rstrip(" "), re.I) is not None


def is_text(value):
    """Whether value can go into an entry as a text."""
    return isinstance(value, str) and 0 < len(value) <= MAX_VALUE


def check_arguments(args, *wanted):
    """What plan and check_plan.py ask of their arguments: those that name a build, or
    --withdraw-only in their place."""
    names = [f"--{name.replace('_', '-')}" for name in wanted]
    given = [name for name in wanted if getattr(args, name)]
    if args.withdraw_only and (given or args.bootstrap):
        raise ChannelError(f"--withdraw-only stands in place of {', '.join(names)}, and goes with no --bootstrap")
    if not args.withdraw_only and given != list(wanted):
        raise ChannelError(f"{', '.join(names)} are needed, or --withdraw-only in their place")
    if args.commit and not COMMIT.fullmatch(args.commit):
        raise ChannelError("--commit must be the 40 digits of a commit")
    if args.published not in (None, "none") and not COMMIT.fullmatch(args.published):
        raise ChannelError("--published must be the 40 digits of a commit, or none")


def read_base(args, source, issued_at):
    """(what is live or None, the index that the next one is made from)"""
    time, now = utc_time(issued_at), datetime.datetime.now(datetime.timezone.utc)
    if time is None or time > now + datetime.timedelta(minutes=5):
        raise ChannelError("issued_at must be a time like 2026-01-31T12:00:00Z, and not in the future")
    live = read_live(args.base_url, source.channel, fresh=True)
    if live is None and not args.bootstrap:
        raise ChannelError(f"{source.channel} has no index at --base-url. When it is a new channel, add --bootstrap")
    if live is not None and args.bootstrap:
        raise ChannelError(f"{source.channel} has an index, so --bootstrap is refused: it would start the channel again")
    base = live.index if live else {"dependency_indexes": {}, "sequence": 0, "sources": {}}
    if live is not None and time < utc_time(base["issued_at"]):
        raise ChannelError(f"issued_at is before the {base['issued_at']} of the live index")
    published = base["sources"].get(source.name) or "none"
    if not args.withdraw_only and args.published != published:
        raise ChannelError(f"fetch_build.py compared the build with {args.published} as the published commit, and the live "
                           f"index has {published}. Another build was published since, or one of the two answers was "
                           "wrong: fetch and plan again")
    return live, base


class Merge:
    """What the packs and the two lists of the channel do to its live index."""

    def __init__(self, base, packs, withdrawn, replace):
        self.index = copy.deepcopy(base)
        self.added, self.held, self.unused = [], [], []
        known = releases(base)
        for key, entry in known.items():
            line = withdrawn.get(release_id(*key))
            if line and not is_higher(entry["pack_version"], line[2]):
                del self.index["dependency_indexes"][key[0]]["versions"][key[1]]
        for pack in packs:
            key = pack.id, pack.release
            name, version = f"{pack.id}@{pack.release}", pack.entry["pack_version"]
            old, line = known.get(key), withdrawn.get(release_id(*key))
            if line and not is_higher(version, line[2]):
                self.held.append(pack)
                continue
            if old is not None and old["sha256"] == pack.entry["sha256"]:
                continue
            if (release_id(*key), version) not in replace and (old is not None or line):
                raise ChannelError(f"{name} is {'published with other bytes' if old else 'withdrawn'}, and a release "
                                   "does not change by itself; build a new release, or correct this one with a "
                                   f"higher pack_version and the line \"{name} PACK_VERSION\" in replace/")
            if old is not None and not is_higher(version, old["pack_version"]):
                raise ChannelError(f"{name}: the new pack has the pack_version {version}, which is not higher than "
                                   f"the published {old['pack_version']}; build it with a newer pack writer")
            if old is not None and pack.entry["key"] == old["key"]:
                raise ChannelError(f"{name}: the new archive would get the address of the published one, because both "
                                   "sha256 start alike; build the pack again with another pack_version")
            versions = self.index["dependency_indexes"].setdefault(pack.id, {"versions": {}})["versions"]
            kept = {field: value for field, value in (old or {}).items() if field not in ENTRY_FIELDS}
            versions[pack.release] = {**kept, **pack.entry}
            self.added.append(pack._replace(old=old))
        listed = releases(self.index)
        self.removed = [(*key, known[key], withdrawn[release_id(*key)][3]) for key in sorted(known.keys() - listed.keys())]
        # Lines that did nothing here: (pack id, release, pack_version of the line, the
        # published one or None, and for withdrawn/ the reason).
        now = {release_id(*key): entry["pack_version"] for key, entry in listed.items()}
        gone = {release_id(*key[:2]) for key in self.removed} | {release_id(pack.id, pack.release) for pack in self.held}
        self.idle = [(pack_id, release, version, now.get(key), reason)
                     for key, (pack_id, release, version, reason) in withdrawn.items() if key not in gone]
        self.unused = [(*line, now.get(key)) for (key, version), line in replace.items()
                       if key not in now or is_higher(version, now[key])]
        for pack_id in {pack.id for pack in self.added} | {key[0] for key in self.removed}:
            pack = self.index["dependency_indexes"][pack_id]
            if pack["versions"]:
                pack["latest"] = max(pack["versions"], key=version_key)
            else:
                del self.index["dependency_indexes"][pack_id]

        # A client installs a pack into this folder, and a second one would push it out.
        same, ids, folders = {}, {}, {}
        for name in listed:
            twin = same.setdefault(release_id(*name), name)
            if twin != name:
                raise ChannelError(f"{'@'.join(twin)} and {'@'.join(name)} are two spellings of one release; "
                                   "only one of them can be in the channel")
            # Upper and lower case do not count in the ids of withdrawn/ and replace/, so a line for a release of one
            # id can hit the other.
            twin = ids.setdefault(name[0].lower(), name[0])
            if twin != name[0]:
                raise ChannelError(f"{twin} and {name[0]} differ only in upper and lower case, and as ids of packs they "
                                   "count as the same; only one of them can be in the channel. The way out is a line "
                                   "in withdrawn/ for each release of one of the two")
            twin = folders.setdefault("-".join(name).lower(), name)
            if twin != name:
                raise ChannelError(f"{'@'.join(twin)} and {'@'.join(name)} would share the folder {'-'.join(name)} "
                                   "at a client; name one of them differently")


def next_index(source, args, issued_at, base, merge):
    """The bytes of the index that comes after base."""
    index = {**merge.index, "channel": source.channel, "sequence": base["sequence"] + 1, "issued_at": issued_at,
             "sources": base["sources"] if args.withdraw_only else {**base["sources"], source.name: args.commit}}
    data = (json.dumps(index, indent=2, sort_keys=True) + "\n").encode("utf-8")
    parse_index(data, source.channel)
    # In base64 and with its bundle it has to be readable for the next plan.
    if len(data) * 4 // 3 + (1 << 20) > MAX_INDEX:
        raise ChannelError(f"the index would have {len(data)} bytes, and signed that is more than a client reads")
    return data

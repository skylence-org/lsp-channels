"""Reads channels.json, and the lists of releases that a maintainer withdraws or replaces.

channels.json says which build may bring which packs into which channel. It is an
object with one entry per source, by name. A source is one build of one
repository, and several can fill one channel:

    repository_id   the number of the repository at GitHub, which outlives a rename
    workflow        the path of the build workflow in that repository
    artifact        the name of the artifact with the packs. It is flat, and holds
                    .tar.zst files, a .tar.zst.sha256 beside each, and nothing else
    files           names of further files the artifact may have; they are not used
    channel         the folder of the channel, for example demo/dependency-indexes
    prefixes, ids   the packs it may bring: ids that start with one of the
                    prefixes and go on after it, and these whole ids

Every field is required and no other is allowed. No pack id may belong to two
sources of one channel, no two sources may share an artifact, and no channel may
lie inside another. Upper and lower case count as the same in this, because many
disks do not tell them apart.

withdrawn/{channel}.txt has the releases that leave the index of a channel and
stay out, one per line, with a reason:

    lib-demo@v1.2.0 0.1.0 what is wrong with it

This is for packs up to that pack_version. A corrected one needs a higher
pack_version and a line in the second list, replace/{channel}.txt. That has the
releases that may get another archive, each with the one pack_version it is for:

    lib-demo@v1.2.0 0.2.0

A line is for the release, however it is spelled: upper and lower case count as the
same, and lib-demo@1.2 is lib-demo@v1.2.0. See release_id in signed_index.py.

Empty lines, and lines that start with #, do not count. A line can stay after its
work is done, and the next correction of the release gets a line of its own.
"""

import collections
import itertools
import pathlib
import re

from signed_index import CHANNEL, NAME, ChannelError, parse_json, release_id

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = re.compile(r"\.github/workflows/[A-Za-z0-9_-][A-Za-z0-9._-]*\.ya?ml")
RELEASE = rf"({NAME.pattern})@({NAME.pattern})"
WITHDRAWN = re.compile(rf"{RELEASE}\s+({NAME.pattern})\s+(\S.*)")
REPLACE = re.compile(rf"{RELEASE}\s+({NAME.pattern})")


class Source(collections.namedtuple("Source", "name repository_id workflow artifact files channel prefixes ids")):
    def may_bring(self, pack_id):
        return pack_id in self.ids or pack_id.startswith(self.prefixes) and pack_id not in self.prefixes


def read_source(name, entry):
    def need(condition, wanted):
        if not condition:
            raise ChannelError(f"source {name!r}: {wanted}")

    def matches(pattern, value):
        return isinstance(value, str) and pattern.fullmatch(value)

    need(matches(NAME, name), "the name must be letters, digits and . _ + ~ -")
    need(isinstance(entry, dict), "must be an object")
    fields = set(Source._fields) - {"name"}
    need(entry.keys() == fields, f"must have the fields {', '.join(sorted(fields))} and no other")
    need(type(entry["repository_id"]) is int and entry["repository_id"] > 0, "repository_id must be a number above 0")
    need(matches(WORKFLOW, entry["workflow"]), "workflow must be the path of a file in .github/workflows/")
    need(matches(NAME, entry["artifact"]), "artifact must be letters, digits and . _ + ~ -")
    need(matches(CHANNEL, entry["channel"]), "channel must be a path of names, without an empty part, . or ..")
    lists = {}
    for field in ("files", "prefixes", "ids"):
        need(isinstance(entry[field], list) and all(matches(NAME, one) for one in entry[field]),
             f"{field} must be a list of names")
        lists[field] = tuple(entry[field])
    need(entry["prefixes"] or entry["ids"], "prefixes and ids are both empty")
    return Source(**{**entry, **lists, "name": name})


def overlap(one, other):
    """A prefix or an id of one source that the other may bring too, or None."""
    for a, b in ((one, other), (other, one)):
        prefixes, ids = [tuple(text.lower() for text in texts) for texts in (b.prefixes, b.ids)]
        for text in a.prefixes + a.ids:
            if text.lower() in ids or text.lower().startswith(prefixes):
                return text
    return None


def nested(one, other):
    """Whether two different channels are one folder, or one is inside the other."""
    short, long = sorted((one.lower() + "/", other.lower() + "/"), key=len)
    return one != other and long.startswith(short)


def read_channels(path=ROOT / "channels.json"):
    """The sources of the file, by name."""
    found = parse_json(pathlib.Path(path).read_bytes(), str(path))
    if not isinstance(found, dict):
        raise ChannelError(f"{path} must be an object")
    sources = {name: read_source(name, entry) for name, entry in found.items()}
    for one, other in itertools.combinations(sources.values(), 2):
        if (one.repository_id, one.workflow, one.artifact) == (other.repository_id, other.workflow, other.artifact):
            raise ChannelError(f"{one.name} and {other.name} are the same artifact")
        if nested(one.channel, other.channel):
            raise ChannelError(f"the channels {one.channel} and {other.channel} are one folder, or one is inside the other")
        shared = overlap(one, other) if one.channel == other.channel else None
        if shared:
            raise ChannelError(f"{one.name} and {other.name} may both bring {shared} into {one.channel}")
    return sources


def find_source(name):
    sources = read_channels()
    if name not in sources:
        raise ChannelError(f"channels.json has no source {name!r}, only {', '.join(sources)}")
    return sources[name]


def read_list(folder, pattern, channel, sources, versions):
    """The lines of folder/{channel}.txt: release_id, and pack_version too when versions
    is true -> the parts of the line. No two lines may have the same."""
    names = {f"{source.channel}.txt" for source in sources.values()}
    for path in sorted(folder.rglob("*")):
        # A list under a misspelled name would be a withdrawal that nobody misses.
        if path.is_file() and not path.name.startswith(".") and path.relative_to(folder).as_posix() not in names:
            raise ChannelError(f"{path} belongs to no channel; its path must be {folder.name}/CHANNEL.txt")
    path = folder / f"{channel}.txt"
    found = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines() if path.is_file() else (), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        where = f"{folder.name}/{channel}.txt line {number}"
        match = pattern.fullmatch(line)
        if not match:
            raise ChannelError(f"{where} does not have the form that channels.py describes")
        pack_id, release, version = match.groups()[:3]
        if not any(source.channel == channel and source.may_bring(pack_id) for source in sources.values()):
            raise ChannelError(f"{where}: no source of this channel may bring {pack_id}")
        key = (release_id(pack_id, release), version) if versions else release_id(pack_id, release)
        if key in found:
            raise ChannelError(f"{where}: {pack_id}@{release} is there twice")
        found[key] = match.groups()
    return found


def read_withdrawn(channel):
    """release_id -> (pack id, release, the highest pack_version that is withdrawn, the reason)"""
    return read_list(ROOT / "withdrawn", WITHDRAWN, channel, read_channels(), False)


def read_replace(channel):
    """(release_id, pack_version) -> (pack id, release, pack_version) of what may take the
    place of another archive"""
    return read_list(ROOT / "replace", REPLACE, channel, read_channels(), True)

#!/usr/bin/env python3
"""Plans the next index of a channel, and checks a channel that is live.

    channel_index.py plan --source NAME --packs DIR --commit SHA --base-url URL
                          --issued-at TIME --out OUT [--bootstrap]
    channel_index.py plan --source NAME --withdraw-only --base-url URL
                          --issued-at TIME --out OUT
    channel_index.py verify --channel C --base-url URL [--archives ID@RELEASE ...]

plan reads the live index of the source's channel, adds the packs in DIR to it
and writes everything that is left to sign and to upload into the new folder OUT:

    changed        yes, or no when the live channel has all of this already
    index.json     the bytes to sign
    archives/      the new archives, each under its address in the bucket
    live           sha256 of the live index.signed.json, or none
    summary.md     for the person who approves
    hashes         sha256 of every other file in OUT, for sha256sum -c

Without a change there is no index.json, no live and no archives. On stdout plan
prints lines for $GITHUB_OUTPUT: changed, hashes_sha256, and with a change also
sequence and index_sha256.

A published release does not change, unless replace/{channel}.txt names it with
the pack_version of the new pack, and that is higher. The old archive stays in the bucket for
clients that still have the old index. What withdrawn/{channel}.txt names leaves
the index, and --withdraw-only does that without a build. channels.py describes
both lists. Fields of the index that are not
known here stay as they are.

verify is for everybody: it reads the channel as a client does. --archives also
downloads the archives of these releases and compares their sha256.

Exit codes: 0 done, 1 refused or failed, 2 wrong arguments.

Both need cosign 3. plan also needs Python 3.14 and the packages in
requirements.txt.
"""

import argparse
import collections
import copy
import datetime
import json
import os
import pathlib
import re
import shutil
import sys
import tarfile
import tempfile

from channels import find_source, read_replace, read_withdrawn
from signed_index import (
    CHANNEL, COMMIT, MAX_INDEX, NAME, ChannelError, download, is_higher, one_line, parse_index, parse_json,
    read_live, releases, sha256, utc_time, version_key,
)

ARCHIVE_SUFFIX = ".tar.zst"
MAX_UNPACKED = 1 << 30  # bytes of one pack
MAX_MEMBERS = 100_000  # files and folders of one pack
MAX_TEXT = 256 << 20  # bytes of the values in the tables of one pack
MAX_VALUE = 500  # characters of a text that goes into the index
# Taken from the manifest into the entry as they are, when it has them.
MANIFEST_FIELDS = ("language", "license", "package_version", "producer_version", "source_sha256", "version_match")
# What this tool writes into an entry. On a replacement no old value of these stays.
ENTRY_FIELDS = {
    "key", "key_immutable", "language_version", "pack_version", "sha256", "size", "source_commit",
    "source_package", "symbol_count", *MANIFEST_FIELDS,
}

# old: the entry this pack replaces, or None
Pack = collections.namedtuple("Pack", "id release entry path old")


def archive_key(channel, pack_id, release, digest):
    return f"{channel}/{pack_id}/{release}/{pack_id}-{release}-{digest[:12]}{ARCHIVE_SUFFIX}"


def decompress(path, out):
    """Writes what is in an archive to out, as a client reads it: one frame of zstd,
    with a window that every decoder has room for."""
    from compression.zstd import DecompressionParameter, ZstdDecompressor, ZstdError  # Python 3.14

    frame, left = ZstdDecompressor(options={DecompressionParameter.window_log_max: 26}), MAX_UNPACKED
    try:
        with open(path, "rb") as packed:
            while not frame.eof:
                block = packed.read(1 << 20) if frame.needs_input else b""
                if frame.needs_input and not block:
                    raise ValueError("it ends too early")
                data = frame.decompress(block, 1 << 20)
                left -= len(data)
                if left < 0:
                    raise ValueError(f"more than {MAX_UNPACKED} bytes")
                out.write(data)
            if frame.unused_data or packed.read(1):
                raise ValueError("something follows its first frame, and clients stop there")
    except ZstdError as error:
        raise ValueError(error) from None


def unpack(path, folder):
    """Unpacks an archive that a client can install into folder and returns its root."""
    def bad(reason):
        return ChannelError(f"{path.name}: {reason}; build the pack again")

    root, seen, size, end = None, set(), 0, 0
    try:
        with tempfile.TemporaryFile() as plain:
            decompress(path, plain)
            plain.seek(0)
            with tarfile.open(fileobj=plain, mode="r:") as tar:
                for member in tar:
                    parts = member.name.split("/")
                    root = root or parts[0]
                    if parts[0] != root or {"", ".", ".."} & set(parts):
                        raise bad(f"{member.name!r} is not inside the one root folder {root!r}")
                    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE) or member.issparse():
                        raise bad(f"{member.name!r} is neither a file nor a folder")
                    # Windows reads "a:b", "a." and "a " as names of the file a.
                    if any(not char.isprintable() or char in ":\\" for char in member.name) \
                            or any(part[-1] in ". " for part in parts):
                        raise bad(f"{member.name!r} is no name that every system can write")
                    if parts[-1].startswith("._"):
                        raise bad(f"{member.name!r} is macOS metadata (set COPYFILE_DISABLE=1 for tar)")
                    if [part.lower() for part in parts[1:]] == ["index.json"]:
                        raise bad(f"{member.name!r} makes readers take the pack for another format")
                    if member.name.casefold() in seen:
                        raise bad(f"{member.name!r} is there twice")
                    seen.add(member.name.casefold())
                    size += member.size
                    if size > MAX_UNPACKED or len(seen) > MAX_MEMBERS:
                        raise bad(f"more than {MAX_UNPACKED} bytes or {MAX_MEMBERS} files")
                    tar.extract(member, folder, filter="data")
                    end = member.offset_data + (member.size + 511) // 512 * 512
            # tarfile stops at a damaged header without a word, and other readers go on.
            plain.seek(end)
            while block := plain.read(1 << 20):
                if block.strip(b"\0"):
                    raise bad("something follows its last file")
    except (tarfile.TarError, EOFError, OSError, ValueError) as error:
        raise bad(f"not a readable {ARCHIVE_SUFFIX} ({error})") from None
    if root is None:
        raise bad("it is empty")
    return pathlib.Path(folder, root)


def problems_of(folder):
    """What is wrong with the tables of an unpacked pack."""
    import pyarrow as pa  # verify does without
    from validate_pack import Checker

    try:
        # First, because the checker loads all rows, and the same long text in each of
        # them takes no room in the file.
        if text_size(folder) > MAX_TEXT:
            return [f"its tables have more than {MAX_TEXT} bytes of text"]
        return Checker(folder).run()
    except (OSError, pa.ArrowException) as error:
        return [f"a table cannot be read as Parquet: {error}"]
    except (ArithmeticError, AttributeError, LookupError, RecursionError, TypeError, ValueError) as error:
        return [f"a field has a type that cannot be checked: {error!r}"]


def text_size(folder):
    """How many bytes the values in the tables of a pack have. It stops above MAX_TEXT."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    size = 0
    for path in sorted(folder.glob("*.parquet")):
        schema = pq.read_schema(path)
        texts = [field.name for field in schema if field.type == pa.string()]
        if any(field.type not in (pa.string(), pa.int64()) for field in schema):
            raise TypeError(f"a column in {path.name} is neither text nor a number")
        # As a dictionary, a text that is there often is in memory only once.
        with pq.ParquetFile(path, read_dictionary=texts) as table:
            for batch in table.iter_batches():
                size += batch.num_rows * batch.num_columns * 8
                for column in batch.columns:
                    if pa.types.is_dictionary(column.type):
                        size += pc.sum(pc.binary_length(column.dictionary).take(column.indices)).as_py() or 0
                if size > MAX_TEXT:
                    return size
    return size


def read_pack(path, source, commit):
    """The pack in an archive, with the entry the index gets for it."""
    with tempfile.TemporaryDirectory() as scratch:
        folder = unpack(path, scratch)
        problems = problems_of(folder)
        if problems:
            # Text of the pack is in there, so nothing of it may start a line.
            raise ChannelError(f"{path.name} is no good pack: {ascii('; '.join(problems))}; build it again")
        manifest = parse_json((folder / "MANIFEST.json").read_bytes(), f"MANIFEST.json of {path.name}")

    def need(field, valid, wanted):
        value = manifest.get(field)
        if not valid(value):
            raise ChannelError(f"{path.name}: {field} in MANIFEST.json must be {wanted}, not {value!r}; "
                               "build the pack again")
        return value

    def is_name(value):
        return isinstance(value, str) and NAME.fullmatch(value)

    def is_text(value):
        return isinstance(value, str) and 0 < len(value) <= MAX_VALUE

    a_text = f"a text of 1 to {MAX_VALUE} characters"
    a_name = "a name of letters, digits and . _ + ~ -"
    pack_id = need("dependency_index_id", is_name, a_name)
    release = need("dependency_index_release", is_name, a_name)
    if not source.may_bring(pack_id):
        raise ChannelError(f"{path.name}: the source {source.name} may not bring {pack_id}; see channels.json")
    data = path.read_bytes()
    key = archive_key(source.channel, pack_id, release, sha256(data))
    entry = {
        "key": key,
        "key_immutable": key,
        "language_version": need("language_version", is_text, a_text),
        "pack_version": need("pack_version", is_name, a_name),
        "sha256": sha256(data),
        "size": len(data),
        "source_commit": commit,
        "symbol_count": need("symbol_count", lambda value: type(value) is int and value > 0,
                             "a number above 0 (leave a pack without symbols out)"),
    }
    for field in MANIFEST_FIELDS:
        if field in manifest:
            entry[field] = need(field, is_text, a_text)
    # Pack writers know it under either name.
    package = "source_package" if "source_package" in manifest else "package"
    if manifest.get(package):
        entry["source_package"] = need(package, is_text, a_text)
    return Pack(pack_id, release, entry, path, None)


def check_sidecar(path):
    """The .sha256 beside an archive: the hash, alone or as shasum writes it."""
    sidecar = path.with_name(path.name + ".sha256")
    if not sidecar.is_file():
        raise ChannelError(f"{sidecar.name} is missing; build the pack again")
    if sidecar.read_bytes().split()[:1] != [sha256(path.read_bytes()).encode()]:
        raise ChannelError(f"{sidecar.name} does not hold the sha256 of its archive; one of the two is from "
                           "another build, so build the pack again")


def find_packs(folder, source, commit):
    if not folder.is_dir():
        raise ChannelError(f"there is no pack folder {folder}")
    packs = {}
    for path in sorted(folder.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        archive = path.with_name(path.name.removesuffix(".sha256"))
        if path.is_symlink() or not archive.name.endswith(ARCHIVE_SUFFIX) or not archive.is_file():
            raise ChannelError(f"{str(path.relative_to(folder))!r} belongs to no pack; the folder may only have "
                               f"{ARCHIVE_SUFFIX} files with their .sha256")
        if path != archive:
            continue
        check_sidecar(path)
        pack = read_pack(path, source, commit)
        twin = packs.setdefault((pack.id, pack.release), pack)
        if twin is not pack:
            raise ChannelError(f"{twin.path.name} and {path.name} are both {pack.id} {pack.release}")
    return [packs[key] for key in sorted(packs)]


class Merge:
    """What the packs and the two lists of the channel do to its live index."""

    def __init__(self, base, packs, withdrawn, replace):
        self.index = copy.deepcopy(base)
        self.added, self.held, self.unused = [], [], []
        known = releases(base)
        for key, (version, _) in withdrawn.items():
            if key in known and not is_higher(known[key]["pack_version"], version):
                del self.index["dependency_indexes"][key[0]]["versions"][key[1]]
        for pack in packs:
            key = pack.id, pack.release
            name, version = f"{pack.id}@{pack.release}", pack.entry["pack_version"]
            old = known.get(key)
            if key in withdrawn and not is_higher(version, withdrawn[key][0]):
                self.held.append(pack)
                continue
            if old is not None and old["sha256"] == pack.entry["sha256"]:
                continue
            if (*key, version) not in replace and (old is not None or key in withdrawn):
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
        self.removed = [(*key, known[key], withdrawn[key][1]) for key in sorted(known.keys() - listed.keys())]
        # Lines that did nothing here: (pack id, release, pack_version of the line, the
        # published one or None, and for withdrawn/ the reason).
        now = {key: entry["pack_version"] for key, entry in listed.items()}
        gone = {key[:2] for key in self.removed} | {(pack.id, pack.release) for pack in self.held}
        self.idle = [(*key, version, now.get(key), reason) for key, (version, reason) in sorted(withdrawn.items())
                     if key not in gone]
        self.unused = [(*key, version, now.get(tuple(key))) for *key, version in sorted(replace)
                       if tuple(key) not in now or is_higher(version, now[tuple(key)])]
        for pack_id in {pack.id for pack in self.added} | {key[0] for key in self.removed}:
            pack = self.index["dependency_indexes"][pack_id]
            if pack["versions"]:
                pack["latest"] = max(pack["versions"], key=version_key)
            else:
                del self.index["dependency_indexes"][pack_id]

        # A client installs a pack into this folder, and a second one would push it out.
        folders = {}
        for name in listed:
            twin = folders.setdefault("-".join(name).lower(), name)
            if twin != name:
                raise ChannelError(f"{'@'.join(twin)} and {'@'.join(name)} would share the folder {'-'.join(name)} "
                                   "at a client; name one of them differently")


def write_out(out, files, archives):
    """Makes the folder in one step, so that a failure leaves no half of it."""
    out.parent.mkdir(parents=True, exist_ok=True)
    scratch = pathlib.Path(tempfile.mkdtemp(prefix=".plan-", dir=out.parent))
    try:
        for name, data in files.items():
            (scratch / name).write_bytes(data)
        for key, path in archives.items():
            target = scratch / "archives" / key
            target.parent.mkdir(parents=True)
            shutil.copyfile(path, target)
        written = sorted(path for path in scratch.rglob("*") if path.is_file())
        hashes = "".join(f"{sha256(path.read_bytes())}  {path.relative_to(scratch).as_posix()}\n" for path in written)
        (scratch / "hashes").write_text(hashes, encoding="ascii")
        scratch.chmod(0o755)
        scratch.rename(out)
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return sha256(hashes.encode())


def plan(args):
    import plan_summary  # needs pyarrow, which verify does without

    if args.withdraw_only and (args.packs or args.commit or args.bootstrap):
        raise ChannelError("--withdraw-only stands in place of --packs and --commit, and goes with no --bootstrap")
    if not args.withdraw_only and not (args.packs and args.commit):
        raise ChannelError("--packs and --commit are missing, or --withdraw-only in their place")
    if args.commit and not COMMIT.fullmatch(args.commit):
        raise ChannelError("--commit must be the 40 digits of a commit")
    issued_at, now = utc_time(args.issued_at), datetime.datetime.now(datetime.timezone.utc)
    if issued_at is None or issued_at > now + datetime.timedelta(minutes=5):
        raise ChannelError("--issued-at must be a time like 2026-01-31T12:00:00Z, and not in the future")
    if args.out.exists():
        raise ChannelError(f"{args.out} exists; give a new folder")
    source = find_source(args.source)
    channel = source.channel
    live = read_live(args.base_url, channel, fresh=True)
    if live is None and not args.bootstrap:
        raise ChannelError(f"{channel} has no index at --base-url. When it is a new channel, add --bootstrap")
    if live is not None and args.bootstrap:
        raise ChannelError(f"{channel} has an index, so --bootstrap is refused: it would start the channel again")
    base = live.index if live else {"dependency_indexes": {}, "sequence": 0, "sources": {}}
    if live is not None and issued_at < utc_time(base["issued_at"]):
        raise ChannelError(f"--issued-at is before the {base['issued_at']} of the live index")

    packs = [] if args.withdraw_only else find_packs(args.packs, source, args.commit)
    merge = Merge(base, packs, read_withdrawn(channel), read_replace(channel))
    changed = bool(merge.added or merge.removed)
    if live is None and not merge.added:
        raise ChannelError("there is no pack to publish, and a new channel does not start empty")
    if args.withdraw_only and not merge.removed:
        lines = "; ".join(f"{pack_id}@{release} up to {version}, but {f'{live} is published' if live else 'it is not there'}"
                          for pack_id, release, version, live, _ in merge.idle)
        raise ChannelError(f"withdrawn/{channel}.txt takes nothing out of the live index: {lines or 'it has no line'}")

    files, outputs = {"changed": b"yes\n" if changed else b"no\n"}, {"changed": "yes" if changed else "no"}
    if changed:
        merge.index.update(channel=channel, sequence=base["sequence"] + 1, issued_at=args.issued_at,
                           sources=base["sources"] if args.withdraw_only else {**base["sources"], source.name: args.commit})
        data = (json.dumps(merge.index, indent=2, sort_keys=True) + "\n").encode("utf-8")
        parse_index(data, channel)
        # In base64 and with its bundle it has to be readable for the next plan.
        if len(data) * 4 // 3 + (1 << 20) > MAX_INDEX:
            raise ChannelError(f"the index would have {len(data)} bytes, and signed that is more than a client reads")
        files["index.json"] = data
        files["live"] = f"{live.digest if live else 'none'}\n".encode()
        outputs.update(sequence=merge.index["sequence"], index_sha256=sha256(data))
    with tempfile.TemporaryDirectory() as scratch:
        differences = {(pack.id, pack.release): difference(args.base_url, pack, pathlib.Path(scratch))
                       for pack in merge.added if pack.old is not None}
    files["summary.md"] = plan_summary.render(source, args, base, merge, outputs, differences).encode("utf-8")
    outputs["hashes_sha256"] = write_out(args.out, files, {pack.entry["key"]: pack.path for pack in merge.added})
    for name, value in outputs.items():
        print(f"{name}={value}")


def difference(base_url, pack, scratch):
    """The declarations that a replacement changes, or why nobody can tell, as lines of text."""
    import plan_summary

    data = download(base_url, pack.old["key"], pack.old["size"])
    if data is None or sha256(data) != pack.old["sha256"]:
        return ["The published archive is missing or has other bytes than its index says, so nothing can be compared."]
    scratch = scratch / f"{pack.id}@{pack.release}"
    for name in ("old", "new"):
        (scratch / name).mkdir(parents=True)
    path = scratch / f"old{ARCHIVE_SUFFIX}"
    path.write_bytes(data)
    try:
        old = plan_summary.declarations(unpack(path, scratch / "old"))
    except (ChannelError, plan_summary.Unreadable) as error:
        # To correct a pack that breaks today's rules is what a replacement is for.
        return [f"The published archive cannot be read, so nothing can be compared: {plan_summary.shown(error, 200)}"]
    new = plan_summary.declarations(unpack(pack.path, scratch / "new"))
    return plan_summary.compare(old, new, *(plan_summary.other_files(next((scratch / name).iterdir())) for name in ("old", "new")))


def verify(args):
    if not CHANNEL.fullmatch(args.channel):
        raise ChannelError("--channel must be a path like demo/dependency-indexes, without a slash at either end")
    live = read_live(args.base_url, args.channel)
    if live is None:
        raise ChannelError(f"{args.channel} has no index.signed.json at --base-url")
    listed = releases(live.index)
    for name in args.archives:
        entry = listed.get(tuple(name.split("@", 1)))
        if entry is None:
            raise ChannelError(f"the index has no release {name!r}; give it as ID@RELEASE")
        data = download(args.base_url, entry["key"], entry["size"])
        if data is None or sha256(data) != entry["sha256"]:
            raise ChannelError(f"{entry['key']} {'is missing' if data is None else 'has other bytes than the index says'}")
        print(f"good: {name}, sha256 {entry['sha256']}")
    print(f"good: {args.channel}, sequence {live.index['sequence']}, issued at {live.index['issued_at']}, "
          f"{len(live.index['dependency_indexes'])} packs with {len(listed)} releases")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(function, text):
        one = commands.add_parser(function.__name__, help=text, description=text, allow_abbrev=False)
        one.set_defaults(function=function)
        one.add_argument("--base-url", required=True, metavar="URL", help="the public address the channels are below")
        return one

    one = command(plan, "write the next index of a channel and all that belongs to it into a folder")
    one.add_argument("--source", required=True, metavar="NAME", help="a source in channels.json")
    one.add_argument("--packs", type=pathlib.Path, metavar="DIR", help="the packs of its build")
    one.add_argument("--commit", metavar="SHA", help="the commit they were built from")
    one.add_argument("--withdraw-only", action="store_true",
                     help="in place of --packs and --commit: only take out what withdrawn/ names")
    one.add_argument("--issued-at", required=True, metavar="TIME", help="now, in UTC, as 2026-01-31T12:00:00Z")
    one.add_argument("--out", required=True, type=pathlib.Path, metavar="OUT", help="a folder that does not exist yet")
    one.add_argument("--bootstrap", action="store_true", help="start a channel that has no index yet")
    one = command(verify, "check a live channel as a client does")
    one.add_argument("--channel", required=True, metavar="C", help="for example demo/dependency-indexes")
    one.add_argument("--archives", nargs="+", default=[], metavar="ID@RELEASE", help="download these too")

    args = parser.parse_args()
    try:
        args.function(args)
    except (ChannelError, OSError) as error:
        sys.exit(f"{args.command}: {one_line(error)}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Plans the next index of a channel, and checks a channel that is live.

    channel_index.py plan --source NAME --packs DIR --commit SHA --published SHA|none
                          --base-url URL --issued-at TIME --out OUT [--bootstrap]
    channel_index.py plan --source NAME --withdraw-only --base-url URL
                          --issued-at TIME --out OUT
    channel_index.py verify --channel C --base-url URL [--archives ID@RELEASE ...]

plan reads the live index of the source's channel, adds the packs in DIR to it
and writes into the new folder OUT:

    index.json     the bytes to sign
    archives/      the new archives, each under its address in the bucket
    summary.md     what it found in the packs

Without a change there is only summary.md. On stdout plan says what it did: changed
(yes or no), and with a change also sequence and index_sha256.

plan opens files that strangers made, so nothing goes on from its word alone:
check_plan.py goes over index.json in another job, also when there is none, and what
it writes is for the person who approves.

--published is the commit that fetch_build.py compared the build with, or none. When
the live index has another one by now, plan refuses.

A published release does not change, unless replace/{channel}.txt names it with
the pack_version of the new pack, and that is higher. The old archive stays in the
bucket for clients that still have the old index. What withdrawn/{channel}.txt names
leaves the index, and --withdraw-only does that without a build. channels.py describes
both lists. Fields of the index that are not known here stay as they are.

verify is for everybody: it reads the channel as a client does. --archives also
downloads the archives of these releases and compares their sha256.

Exit codes: 0 done, 1 refused or failed, 2 wrong arguments.

Both need cosign 3. plan also needs Python 3.14 and the packages in
requirements.txt.
"""

import argparse
import json
import os
import pathlib
import re
import shutil
import sys
import tarfile
import tempfile

from channels import find_source, read_replace, read_withdrawn
from next_index import (
    ARCHIVE_SUFFIX, MANIFEST_FIELDS, PACK_VERSION, MAX_VALUE, Merge, Pack, archive_key, check_arguments, is_reserved, is_text, next_index,
    read_base,
)
from signed_index import (
    CHANNEL, NAME, ChannelError, download, one_line, parse_json, read_live, releases, sha256,
)

MAX_UNPACKED = 1 << 30  # bytes of one pack
MAX_MEMBERS = 100_000  # files and folders of one pack
MAX_TEXT = 256 << 20  # bytes of the values in the tables of one pack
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
                    if member.isdir() and member.size:
                        # tarfile takes what follows for the next header, not for its content.
                        raise bad(f"{member.name!r} is a folder with a size")
                    # Windows reads "a:b", "a." and "a " as names of the file a, and writes no name with <>"|?*.
                    if any(not char.isprintable() or char in ':\\<>"|?*' for char in member.name) \
                            or any(part[-1] in ". " or is_reserved(part) for part in parts):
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
        if path.name != folder.name + ARCHIVE_SUFFIX:
            raise ChannelError(f"{path.name}: an archive has to be named after its folder, {folder.name}")
        manifest = parse_json((folder / "MANIFEST.json").read_bytes(), f"MANIFEST.json of {path.name}")

    def need(field, valid, wanted):
        value = manifest.get(field)
        if not valid(value):
            raise ChannelError(f"{path.name}: {field} in MANIFEST.json must be {wanted}, not {value!r}; "
                               "build the pack again")
        return value

    def is_name(value):
        return isinstance(value, str) and NAME.fullmatch(value)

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
        "pack_version": need("pack_version", lambda value: isinstance(value, str) and PACK_VERSION.fullmatch(value),
                             "a name of letters, digits and . _ + ~, without a -"),
        "sha256": sha256(data),
        "size": len(data),
        "source_commit": commit,
        "symbol_count": need("symbol_count", lambda value: type(value) is int and value > 0,
                             "a number above 0 (leave a pack without symbols out)"),
    }
    for field, other in MANIFEST_FIELDS.items():
        # Pack writers know some of them under another name.
        names = [name for name in (field, other) if name in manifest]
        if len(names) == 2 and manifest[field] != manifest[other]:
            raise ChannelError(f"{path.name}: {field} and {other} in MANIFEST.json are two names for one thing, and "
                               "differ; build the pack again")
        if names:
            entry[field] = need(names[0], is_text, a_text)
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
        scratch.chmod(0o755)
        scratch.rename(out)
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise


def plan(args):
    import plan_summary

    check_arguments(args, "packs", "commit", "published")
    if args.out.exists():
        raise ChannelError(f"{args.out} exists; give a new folder")
    source = find_source(args.source)
    live, base = read_base(args, source, args.issued_at)
    packs = [] if args.withdraw_only else find_packs(args.packs, source, args.commit)
    merge = Merge(base, packs, read_withdrawn(source.channel), read_replace(source.channel))
    changed = bool(merge.added or merge.removed)
    if live is None and not merge.added:
        raise ChannelError("there is no pack to publish, and a new channel does not start empty")
    if args.withdraw_only and not merge.removed:
        lines = "; ".join(f"{pack_id}@{release} up to {version}, but {f'{now} is published' if now else 'it is not there'}"
                          for pack_id, release, version, now, _ in merge.idle)
        raise ChannelError(f"withdrawn/{source.channel}.txt takes nothing out of the live index: {lines or 'it has no line'}")

    files, outputs = {}, {"changed": "yes" if changed else "no"}
    if changed:
        files["index.json"] = next_index(source, args, args.issued_at, base, merge)
        outputs.update(sequence=base["sequence"] + 1, index_sha256=sha256(files["index.json"]))
    with tempfile.TemporaryDirectory() as scratch:
        differences = {(pack.id, pack.release): difference(args.base_url, pack, pathlib.Path(scratch))
                       for pack in merge.added if pack.old is not None}
    files["summary.md"] = plan_summary.findings(source, merge, outputs.get("index_sha256"), len(packs),
                                                differences).encode("utf-8")
    write_out(args.out, files, {pack.entry["key"]: pack.path for pack in merge.added})
    for name, value in outputs.items():
        print(f"{name}={value}")


def difference(base_url, pack, scratch):
    """The declarations that a replacement changes, or why nobody can tell, as lines of text."""
    import pack_differences  # needs pyarrow, which verify does without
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
        old = pack_differences.declarations(unpack(path, scratch / "old"))
    except (ChannelError, pack_differences.Unreadable) as error:
        # To correct a pack that breaks today's rules is what a replacement is for.
        return [f"The published archive cannot be read, so nothing can be compared: {plan_summary.shown(error, 200)}"]
    new = pack_differences.declarations(unpack(pack.path, scratch / "new"))
    return pack_differences.compare(old, new, *(pack_differences.other_files(next((scratch / name).iterdir())) for name in ("old", "new")))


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
    one.add_argument("--published", metavar="SHA", help="the commit fetch_build.py compared with, or none")
    one.add_argument("--withdraw-only", action="store_true",
                     help="in place of these three: only take out what withdrawn/ names")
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

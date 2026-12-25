#!/usr/bin/env python3
"""Adds dependency packs to a channel's signed index and publishes both.

A channel is a folder in a bucket, for example "demo/dependency-indexes":

    {channel}/index.json                 every pack and release, with size and sha256
    {channel}/index.json.cosign.bundle   its signature
    {channel}/{id}/{release}/{id}-{release}-{hash}.tar.zst, and .sha256 beside it

{hash} is the first 12 digits of the archive's sha256, so no key ever stands for
other bytes and no cache can serve an old archive under it. The index names this
key as "key" and "key_immutable".

One publish is five commands over one work folder:

    channel_index.py merge   --channel C --bucket B --endpoint E --public-key PUB --packs DIR --work W
    channel_index.py check   --work W
    channel_index.py sign    --work W --public-key PUB --key-env NAME       (or --key-file FILE)
    channel_index.py publish --work W --bucket B --endpoint E --public-key PUB [--confirm-live]
    channel_index.py verify  --work W --public-base-url URL --public-key PUB

merge makes the work folder and only publish --confirm-live writes to the
bucket. Every write there is conditional, so nothing another writer put there is
ever overwritten. When publish stops halfway, run it again with the same work
folder: it continues with what is missing. A job therefore has to keep the work
folder until publish has passed.

A published release does not change, with one exception: merge --replace
ID@RELEASE gives exactly that release the archive in the pack folder, if its
pack_version is higher. The old archive stays in the bucket for clients that
still have the old index.

Exit codes: 0 done, 1 refused or failed, 2 wrong arguments, 3 (verify only) all is
well in the bucket, but the plain URLs that clients use still give an older pair.

It needs Python 3.9, cosign 3, zstd, and aws for a bucket. aws takes its
credentials from its usual places, cosign the key's password from
COSIGN_PASSWORD.

Order of versions ("latest" of a pack is its highest release):
  - a leading "v" and everything from "+" on do not count
  - the numbers decide first, as numbers, however many there are; 1.2 equals
    1.2.0. A calendar version is no exception, and 2026-01-31 reads as 2026.01.31
  - a suffix makes a pre-release, below its own release and above every lower
    one: 1.9.0 < 2.0.0-rc.1 = 2.0.0rc1 < 2.0.0
  - suffixes compare part by part, numbers as numbers and words by alphabet,
    except that "dev" is the lowest: 1.0.dev1 < 1.0a1 < 1.0b1 < 1.0rc1
  - post, patch, p, pl, sp, r and rev come after the release: 1.0 < 1.0.post1
  - a release that does not start with a number is below all that do
  - what is still equal is ordered as text

Recovery, for when merge or verify says that the index and its bundle do not
belong together, no publish is running, and the work folder of the last publish
is gone. (With the work folder, run publish again instead.) Clients refuse the
channel until this is done. Every step can be repeated; start in an empty folder.

PUB has to be the cosign.pub that the clients have, so check that first. With
another file step 0 fails on a healthy channel too, and nothing may be written:
a bundle made with another key pair makes every client refuse the channel.

For a channel signed with --no-tlog, add --insecure-ignore-tlog=true to every
cosign verify-blob, and --use-signing-config=false --tlog-upload=false to
cosign sign-blob.

  0. Download both. When cosign accepts them, stop: nothing is broken.

    aws s3api get-object --bucket "$BUCKET" --endpoint-url "$ENDPOINT" --key "$CHANNEL/index.json" index.json
    ETAG=$(aws s3api get-object --bucket "$BUCKET" --endpoint-url "$ENDPOINT" --key "$CHANNEL/index.json.cosign.bundle" --query ETag --output text old.bundle)
    cosign verify-blob --key "$PUB" --bundle old.bundle index.json

  1. Read index.json and compare it with what the last publish should have
     written: every older entry, and the new ones with the sha256 of their
     archives. Of the older ones only the releases named with --replace differ,
     and they have the sha256 of the new archive. The next step makes clients trust it. If it is not that, stop here
     and find out who wrote it.
  2. Sign it. KEY is the variable that holds the private key.

    cosign sign-blob --yes --key env://KEY --bundle new.bundle index.json
    cosign verify-blob --key "$PUB" --bundle new.bundle index.json

  3. Put the bundle in place of the one from step 0, or, when there was none, use
     the second command. If aws answers PreconditionFailed, another writer was
     faster and nothing was changed.

    aws s3api put-object --bucket "$BUCKET" --endpoint-url "$ENDPOINT" --key "$CHANNEL/index.json.cosign.bundle" --body new.bundle --content-type application/octet-stream --if-match "$ETAG"
    aws s3api put-object --bucket "$BUCKET" --endpoint-url "$ENDPOINT" --key "$CHANNEL/index.json.cosign.bundle" --body new.bundle --content-type application/octet-stream --if-none-match "*"

  4. Do step 0 again. Once cosign accepts the pair, merge works again.
"""
import argparse
import collections
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

COSIGN_MAJOR = 3
# The bundle format of cosign 3, which clients read.
BUNDLE_TYPE = "application/vnd.dev.sigstore.bundle.v0.3+json"
BUNDLE_SUFFIX = ".cosign.bundle"
ARCHIVE_SUFFIX = ".tar.zst"
ATTEMPTS = 3
TIMEOUT = 600  # seconds for one call of aws or cosign
SECRET_VARIABLES = {
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "COSIGN_PASSWORD", "COSIGN_PRIVATE_KEY",
}
# Becomes a folder name at the client and a part of a URL.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*")
CHANNEL = re.compile(r"%s(/%s)*" % (NAME.pattern, NAME.pattern))
SHA256 = re.compile(r"[0-9a-f]{64}")
REPLACE = re.compile(r"(%s)@(%s)" % (NAME.pattern, NAME.pattern))
TEXT_OR_NULL = (str, type(None))
STATE_FIELDS = {
    "channel": str, "bucket": TEXT_OR_NULL, "endpoint": TEXT_OR_NULL, "bootstrap": bool,
    "index_etag": TEXT_OR_NULL, "bundle_etag": TEXT_OR_NULL, "public_key_sha256": str, "replaced": dict,
}
AFTER_RELEASE = {"post", "patch", "p", "pl", "sp", "r", "rev"}

Live = collections.namedtuple("Live", "data etag")
# old: the entry this pack replaces, or None
Pack = collections.namedtuple("Pack", "id release entry path old")


class ChannelError(Exception):
    """Something was refused; the message says what happened and what to do."""


class StaleCache(ChannelError):
    """The bucket is right, but clients do not see it yet."""


class AwsError(ChannelError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class ForeignWrite(ChannelError):
    """The bucket holds an object that neither merge read nor this run wrote."""


# ----------------------------------------------------------------- versions


def version_key(release):
    """Sorts releases; the rule is in the module's docstring."""
    text = re.sub(r"^v(?=\d)", "", release.lower()).split("+", 1)[0]
    text = re.sub(r"^(\d{4})-(\d\d)-(\d\d)(?!\d)", r"\1.\2.\3", text)
    found = re.match(r"\d+(\.\d+)*", text)
    if not found:
        return ((), 0, (), release)
    numbers = [int(part) for part in found.group().split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    suffix = re.findall(r"\d+|[a-z]+", text[found.end():])
    if not suffix:
        stage = 2
    else:
        stage = 3 if suffix[0] in AFTER_RELEASE else 1
    parts = []
    for part in suffix:
        if part == "dev":
            parts.append((0, 0, ""))
        elif part.isdigit():
            parts.append((2, int(part), ""))
        else:
            parts.append((3, 0, part))
    parts.append((1, 0, ""))  # the end: above "dev", below any other part
    return (tuple(numbers), stage, tuple(parts), release)


def is_higher(new, old):
    """Whether new comes after old by more than its spelling."""
    return version_key(new)[:3] > version_key(old)[:3]


# -------------------------------------------------------------------- index


def parse_json(data, what):
    def refuse_constant(name):
        raise ValueError("%s is not JSON" % name)

    def refuse_double_keys(pairs):
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("an object has the same key twice")
        return found

    try:
        found = json.loads(data.decode("utf-8"), parse_constant=refuse_constant,
                           object_pairs_hook=refuse_double_keys)
        # Half a surrogate pair, "\ud800", is nothing a client can read.
        json.dumps(found, ensure_ascii=False).encode("utf-8")
        return found
    except ValueError as error:
        raise ChannelError("%s is not valid JSON: %s" % (what, error))


def parse_index(data, what):
    """The index, if a client can read it: clients refuse a missing or mistyped
    field for the whole channel, and ignore fields they do not know."""
    index = parse_json(data, what)

    def need(condition, where, wanted):
        if not condition:
            raise ChannelError("%s: %s must be %s; clients refuse the whole index otherwise"
                               % (what, where, wanted))

    need(isinstance(index, dict), "the top level", "an object")
    packs = index.get("dependency_indexes")
    need(isinstance(packs, dict), "dependency_indexes", "an object")
    for pack_id, pack in packs.items():
        need(isinstance(pack, dict), pack_id, "an object")
        need(isinstance(pack.get("latest", ""), str), pack_id + ".latest", "a string")
        need(isinstance(pack.get("versions"), dict), pack_id + ".versions", "an object")
        for release, entry in pack["versions"].items():
            where = "%s %s" % (pack_id, release)
            need(isinstance(entry, dict), where, "an object")
            for field in ("key", "language_version", "sha256"):
                need(isinstance(entry.get(field), str), "%s: %s" % (where, field), "a string")
            need(isinstance(entry.get("key_immutable"), (str, type(None))), where + ": key_immutable", "a string")
            size = entry.get("size")
            need(type(size) is int and 0 <= size < 2 ** 64, where + ": size", "a whole number")
    return index


def serialize(index):
    return (json.dumps(index, indent=2, sort_keys=True) + "\n").encode("utf-8")


def releases(index):
    """(pack id, release) -> entry"""
    return {(pack_id, release): entry
            for pack_id, pack in index["dependency_indexes"].items()
            for release, entry in pack["versions"].items()}


def count(index):
    return "%d packs with %d releases" % (len(index["dependency_indexes"]), len(releases(index)))


def lost_or_changed(old, new):
    """The releases of old that new does not have, or has with other values."""
    kept = releases(new)
    return [key for key, entry in sorted(releases(old).items()) if kept.get(key) != entry]


def names(keys):
    return ", ".join("%s %s" % key for key in keys)


def besides_releases(index, pack_ids, grown):
    """What an index holds next to the releases of pack_ids, without the latest
    of the packs in grown, which got new releases."""
    found = {key: value for key, value in index.items() if key != "dependency_indexes"}
    for pack_id in pack_ids:
        found["pack " + pack_id] = {
            key: value for key, value in index["dependency_indexes"].get(pack_id, {}).items()
            if key != "versions" and not (key == "latest" and pack_id in grown)}
    return found


# -------------------------------------------------------------------- packs


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def archive_key(channel, pack_id, release, digest):
    return "%s/%s/%s/%s-%s-%s%s" % (channel, pack_id, release, pack_id, release, digest[:12], ARCHIVE_SUFFIX)


def read_archive(path):
    """(name of the root folder, MANIFEST.json) of a pack a client can install."""
    def bad(reason):
        return ChannelError("%s: %s; build the pack again" % (path, reason))

    try:
        zstd = subprocess.Popen(["zstd", "-dcq", "--", str(path)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        raise ChannelError("zstd is not installed, and without it no pack can be read; install it")
    root, manifest, tables = None, None, 0
    try:
        with tarfile.open(fileobj=zstd.stdout, mode="r|") as tar:
            for member in tar:
                parts = member.name.split("/")
                if root is None:
                    root = parts[0]
                if parts[0] != root or {"", ".", ".."} & set(parts):
                    raise bad("%r is not inside the one root folder %r" % (member.name, root))
                if not (member.isfile() or member.isdir()):
                    raise bad("%r is neither a file nor a folder" % member.name)
                if parts[-1].startswith("._"):
                    raise bad("%r is macOS metadata (set COPYFILE_DISABLE=1 for tar)" % member.name)
                if [part.lower() for part in parts[1:]] == ["index.json"]:
                    raise bad("%r makes readers take the pack for another format" % member.name)
                if len(parts) == 2 and member.isfile():
                    tables += parts[1].endswith(".parquet")
                    if parts[1] == "MANIFEST.json":
                        manifest = tar.extractfile(member).read()
        while zstd.stdout.read(1 << 20):
            pass
    except (tarfile.TarError, EOFError) as error:
        raise bad("not a readable .tar.zst (%s)" % error)
    finally:
        zstd.stdout.close()
        status = zstd.wait()
    if status != 0:
        raise bad("zstd cannot unpack it completely")
    if manifest is None:
        raise bad("no MANIFEST.json in the root folder")
    if not tables:
        raise bad("no .parquet file in the root folder")
    manifest = parse_json(manifest, "MANIFEST.json of %s" % path)
    if not isinstance(manifest, dict):
        raise bad("MANIFEST.json is not an object")
    return root, manifest


def read_pack(path, channel):
    """The pack in an archive, with the entry the index gets for it."""
    root, manifest = read_archive(path)

    def need(field, valid, wanted):
        value = manifest.get(field)
        if not valid(value):
            raise ChannelError("%s: %s in MANIFEST.json must be %s, not %r; build the pack again"
                               % (path, field, wanted, value))
        return value

    def is_name(value):
        return isinstance(value, str) and NAME.fullmatch(value)

    def is_text(value):
        return isinstance(value, str) and value

    pack_id = need("dependency_index_id", is_name, "a name of letters, digits and . _ + ~ -")
    release = need("dependency_index_release", is_name, "a name of letters, digits and . _ + ~ -")
    name = "%s-%s" % (pack_id, release)
    if root != name and not root.startswith(name + "-"):
        raise ChannelError("%s: the root folder is %r, but MANIFEST.json says %s, and clients want "
                           "the folder %s or %s-{producer version}; build the pack again"
                           % (path, root, name, name, name))
    data = path.read_bytes()
    key = archive_key(channel, pack_id, release, sha256(data))
    entry = {
        "key": key,
        "key_immutable": key,
        "language_version": need("language_version", is_text, "a string"),
        # For --replace; clients do not read it.
        "pack_version": need("pack_version", is_text, "a string"),
        "sha256": sha256(data),
        "size": len(data),
        "symbol_count": need("symbol_count", lambda v: type(v) is int and v > 0,
                             "a number above 0 (leave a pack without symbols out)"),
    }
    # Clients do not read it. Pack writers know it under either name.
    source = manifest.get("source_package", manifest.get("package"))
    if isinstance(source, str) and source:
        entry["source_package"] = source
    return Pack(pack_id, release, entry, path, None)


def old_pack_version(data):
    """The pack_version in a published archive, or None. The rules for new packs
    do not count here: to correct a pack that breaks one is what --replace is for."""
    tar = subprocess.run(["zstd", "-dcq"], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    try:
        with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as members:
            for member in members:
                if member.isfile() and re.fullmatch(r"[^/]+/MANIFEST\.json", member.name):
                    version = json.loads(members.extractfile(member).read().decode("utf-8")).get("pack_version")
                    return version if isinstance(version, str) and version else None
    except (tarfile.TarError, EOFError, ValueError, AttributeError):
        pass
    return None


def check_sidecar(path, digest):
    """The .sha256 beside an archive: the hash, alone or as shasum writes it."""
    sidecar = pathlib.Path(str(path) + ".sha256")
    if not sidecar.is_file():
        raise ChannelError("%s is missing; build the pack again" % sidecar)
    if sidecar.read_bytes().split()[:1] != [digest.encode()]:
        raise ChannelError("%s does not hold the sha256 of its archive, %s; one of the two is from "
                           "another build, so build the pack again" % (sidecar, digest))


def find_packs(folder, channel):
    if not folder.is_dir():
        raise ChannelError("there is no pack folder %s; give the folder that holds the archives" % folder)
    for sidecar in sorted(folder.rglob("*%s.sha256" % ARCHIVE_SUFFIX)):
        if not sidecar.with_suffix("").is_file():
            raise ChannelError("%s has no archive beside it; build the pack again" % sidecar)
    packs = {}
    for path in sorted(folder.rglob("*" + ARCHIVE_SUFFIX)):
        pack = read_pack(path, channel)
        check_sidecar(path, pack.entry["sha256"])
        twin = packs.setdefault((pack.id, pack.release), pack)
        if twin is not pack:
            raise ChannelError("%s and %s are both %s %s; leave one of them in the folder"
                               % (twin.path, path, pack.id, pack.release))
    return [packs[key] for key in sorted(packs)]


# ---------------------------------------------------------------- processes


def redact(text):
    """text without the values of secret variables, whole or line by line."""
    values = set()
    for name in SECRET_VARIABLES:
        value = os.environ.get(name, "")
        values.update([value, value.strip()], (line.strip() for line in value.splitlines()))
    for value in sorted(values - {""}, key=len, reverse=True):
        text = text.replace(value, "[secret]")
    return text


def run(argv, env=None):
    """(exit code, stdout, stderr) of a command that cannot ask anything."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, timeout=TIMEOUT)
    except FileNotFoundError:
        raise ChannelError("%s is not installed or not on PATH; install it" % argv[0])
    except subprocess.TimeoutExpired:
        return None, "", "no answer from %s in %d seconds" % (argv[0], TIMEOUT)
    return (done.returncode, done.stdout.decode("utf-8", "replace"),
            redact(done.stderr.decode("utf-8", "replace")).strip())


class Cosign:
    def __init__(self, public_key, no_tlog):
        if not public_key.is_file():
            raise ChannelError("--public-key names no file; give the path of cosign.pub")
        self.public_key = public_key
        self.no_tlog = no_tlog
        status, out, err = run(["cosign", "version"])
        version = re.search(r"^GitVersion:\s*v?((\d+)\.\S+)", out, re.M)
        if status != 0 or not version:
            raise ChannelError("cosign version gives no version number: %s" % (err or out.strip()))
        if int(version.group(2)) != COSIGN_MAJOR:
            raise ChannelError("cosign is %s, but this needs major version %d: another one writes "
                               "another bundle format; install cosign %d"
                               % (version.group(1), COSIGN_MAJOR, COSIGN_MAJOR))

    def verify(self, index, bundle):
        """None when bundle is a good signature of index, else the reason."""
        try:
            content = parse_json(bundle.read_bytes(), "the bundle")
            kind = content.get("mediaType") if isinstance(content, dict) else None
        except ChannelError as error:
            return str(error)
        if kind != BUNDLE_TYPE:
            return "the bundle is of type %r, not %r" % (kind, BUNDLE_TYPE)
        argv = ["cosign", "verify-blob", "--key", str(self.public_key), "--bundle", str(bundle)]
        if self.no_tlog:
            argv.append("--insecure-ignore-tlog=true")
        status, _, err = run(argv + [str(index)])
        return None if status == 0 else err or "cosign verify-blob failed"

    def verify_bytes(self, index, bundle):
        with tempfile.TemporaryDirectory() as folder:
            paths = pathlib.Path(folder, "index.json"), pathlib.Path(folder, "bundle")
            paths[0].write_bytes(index)
            paths[1].write_bytes(bundle)
            return self.verify(*paths)

    def sign(self, index, bundle, key):
        argv = ["cosign", "sign-blob", "--yes", "--key", key, "--bundle", str(bundle)]
        if self.no_tlog:
            argv += ["--use-signing-config=false", "--tlog-upload=false"]
        status, _, err = run(argv + [str(index)])
        if status != 0:
            raise ChannelError("cosign could not sign, and nothing was kept; check the key and "
                               "COSIGN_PASSWORD, then run sign again. cosign says: %s" % err)


class Bucket:
    def __init__(self, name, endpoint):
        self.name = name
        self.endpoint = endpoint
        self.env = dict(os.environ, AWS_PAGER="")
        if not {"AWS_REGION", "AWS_DEFAULT_REGION"} & set(self.env):
            self.env["AWS_DEFAULT_REGION"] = "auto"

    def check_program(self):
        """Refuses an aws that is too old for conditional writes. Asks no server."""
        status, out, err = run(["aws", "s3api", "put-object", "--generate-cli-skeleton", "input"], self.env)
        if status != 0 or '"IfMatch"' not in out or '"IfNoneMatch"' not in out:
            raise ChannelError("this aws has no put-object with --if-match and --if-none-match, and without "
                               "them no write is safe; nothing was written, so install a newer aws and run "
                               "publish again. %s" % err)

    def call(self, argv):
        status, out, err = run(argv, self.env)
        if status != 0:
            code = re.search(r"An error occurred \((\w+)\)", err)
            raise AwsError("aws %s failed; if this stays, check the credentials, --bucket and "
                           "--endpoint. aws says: %s" % (argv[2], err), code.group(1) if code else "")
        return out

    def get(self, key):
        """The object and its ETag, or None when the bucket has no such key."""
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder, "object")
            try:
                out = self.call(["aws", "s3api", "get-object", "--bucket", self.name, "--key", key,
                                 "--endpoint-url", self.endpoint, "--output", "json", str(path)])
            except AwsError as error:
                # Only this code: a missing bucket is a 404 too.
                if error.code == "NoSuchKey":
                    return None
                raise
            etag = parse_json(out.encode("utf-8"), "the answer of aws get-object").get("ETag")
            if not etag:
                raise ChannelError("the bucket gives no ETag for %s, and without one no write is safe; "
                                   "check --endpoint" % key)
            return Live(path.read_bytes(), etag)

    def put_command(self, key, path, etag):
        """Writes only over the object with this ETag; None: only when there is none."""
        kind = "application/json" if key.endswith(".json") else "application/octet-stream"
        condition = ["--if-match", etag] if etag else ["--if-none-match", "*"]
        return ["aws", "s3api", "put-object", "--bucket", self.name, "--key", key, "--body", str(path),
                "--content-type", kind, "--endpoint-url", self.endpoint, "--output", "json"] + condition

    def put(self, key, path, etag):
        self.call(self.put_command(key, path, etag))


def download(base, key, limit=None, fresh=False):
    """The object at a public URL, or None on 404. fresh goes past a cache."""
    url = "%s/%s" % (base.rstrip("/"), key)
    if fresh:
        url += "?cb=%d" % time.time_ns()
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "channel-index/1"})
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.read() if limit is None else answer.read(limit)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise ChannelError("%s answers %s; check --public-base-url, or try again later" % (url, error))
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise ChannelError("%s cannot be read: %s; check --public-base-url and the network" % (url, error))


# -------------------------------------------------------------- work folder


class Work:
    """What merge leaves for the other commands:

    state.json      where the live pair was read, its ETags, the public key that
                    vouched for it, and which releases are replaced, with the
                    pack_version they had
    base/           the live pair, absent for a new channel
    dist/{channel}  what publish uploads, under the keys of the bucket
    """

    def __init__(self, folder):
        self.folder = folder
        try:
            state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
            self.state = {field: state[field] for field in STATE_FIELDS}
            for field, kind in STATE_FIELDS.items():
                if not isinstance(state[field], kind):
                    raise TypeError("%s has the wrong type" % field)
            for name, version in state["replaced"].items():
                if not REPLACE.fullmatch(name) or not isinstance(version, str):
                    raise ValueError("replaced holds something else than releases")
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ChannelError("%s is no work folder of this version's merge (%r); run merge first, into a "
                               "new work folder" % (folder, error))
        self.index_key = self.state["channel"] + "/index.json"
        self.bundle_key = self.index_key + BUNDLE_SUFFIX
        self.index_path = self.path(self.index_key)
        self.bundle_path = self.path(self.bundle_key)

    def path(self, key):
        return self.folder.joinpath("dist", *key.split("/"))

    def is_unchanged(self):
        base = self.folder / "base" / "index.json"
        return base.is_file() and base.read_bytes() == self.index_path.read_bytes()

    def check_key(self, cosign):
        """Refuses another key than merge had."""
        if sha256(cosign.public_key.read_bytes()) != self.state["public_key_sha256"]:
            raise ChannelError("--public-key is not the file merge checked the channel with, and clients "
                               "refuse an index signed with another key; give the channel's own key")

    def trust(self, cosign):
        """Refuses another key than merge had, and a base/ this key did not sign."""
        self.check_key(cosign)
        if not self.state["bootstrap"]:
            base = self.folder / "base" / "index.json"
            reason = cosign.verify(base, base.with_name("index.json" + BUNDLE_SUFFIX))
            if reason:
                raise ChannelError("base/ in the work folder is no longer the signed live index; run merge "
                                   "again, into a new work folder. Reason: %s" % reason)

    def check(self):
        """The packs this run adds or replaces, after every check that needs no network."""
        again = "; run merge again, into a new work folder"
        try:
            index = parse_index(self.index_path.read_bytes(), "the merged index")
            base = {"dependency_indexes": {}}
            if not self.state["bootstrap"]:
                base = parse_index((self.folder / "base" / "index.json").read_bytes(), "the old index")
        except OSError as error:
            raise ChannelError("the work folder is incomplete (%s)%s" % (error, again))
        known, listed = releases(base), releases(index)
        changed = lost_or_changed(base, index)
        replaced = {REPLACE.fullmatch(name).groups(): version for name, version in self.state["replaced"].items()}
        lost = [key for key in changed if key not in replaced or key not in listed]
        if lost:
            raise ChannelError("the merged index lost or changed %s, which the live index has%s"
                               % (names(lost), again))
        if set(changed) != set(replaced):
            raise ChannelError("the merged index still has the old %s, which was to be replaced%s"
                               % (names(sorted(set(replaced) - set(changed))), again))
        added = sorted(set(listed) - set(known))
        grown = {pack_id for pack_id, _ in added}
        old_packs = base["dependency_indexes"]
        if besides_releases(base, old_packs, grown) != besides_releases(index, old_packs, grown):
            raise ChannelError("the merged index lost or changed something the live index has besides its "
                               "releases%s" % again)
        packs = []
        for pack_id, release in sorted(added + changed):
            entry, old = listed[pack_id, release], known.get((pack_id, release))
            path = self.path(archive_key(self.state["channel"], pack_id, release, entry["sha256"]))
            if not path.is_file():
                raise ChannelError("the index lists %s %s, but %s is missing%s"
                                   % (pack_id, release, path, again))
            pack = read_pack(path, self.state["channel"])
            if (pack.id, pack.release) != (pack_id, release):
                raise ChannelError("%s holds %s %s, not %s %s%s"
                                   % (path, pack.id, pack.release, pack_id, release, again))
            wanted = dict(old or {}, **pack.entry)
            for field in sorted(set(entry) | set(wanted)):
                if entry.get(field) != wanted.get(field):
                    raise ChannelError("the index gives %s %s the %s %r, but its archive has %r%s"
                                       % (pack_id, release, field, entry.get(field), wanted.get(field), again))
            check_sidecar(path, entry["sha256"])
            if old is not None and not is_higher(pack.entry["pack_version"], replaced[pack_id, release]):
                raise ChannelError("%s %s has the pack_version %s, which is not higher than the %s it replaces%s"
                                   % (pack_id, release, pack.entry["pack_version"],
                                      replaced[pack_id, release], again))
            packs.append(pack._replace(old=old))
        for pack_id in sorted(grown):
            versions = index["dependency_indexes"][pack_id]
            highest = max(versions["versions"], key=version_key)
            if versions.get("latest") != highest:
                raise ChannelError("latest of %s is %r, but its highest release is %s%s"
                                   % (pack_id, versions.get("latest"), highest, again))
        paths = {pack.path for pack in packs}
        for path in sorted(self.folder.joinpath("dist").rglob("*" + ARCHIVE_SUFFIX)):
            if path not in paths:
                raise ChannelError("%s is not in the merged index%s" % (path, again))
        return packs


# ----------------------------------------------------------------- commands


def live_reader(args):
    """A function that gives the live object at a key, as a Live or None."""
    if args.bucket:
        return Bucket(args.bucket, args.endpoint).get

    def read(key):
        data = download(args.public_base_url, key, fresh=True)
        return None if data is None else Live(data, None)
    return read


def live_pack_version(read, name, entry):
    """The pack_version of a published release; older entries do not record it."""
    if isinstance(entry.get("pack_version"), str):
        return entry["pack_version"]
    key = entry.get("key_immutable") or entry["key"]
    live = read(key)
    if live is None or sha256(live.data) != entry["sha256"]:
        raise ChannelError("the index records no pack_version for %s, and the archive %s is missing or has "
                           "other bytes than the index says, so it cannot be told whether the new pack is "
                           "newer; put the right archive back first" % (name, key))
    version = old_pack_version(live.data)
    if version is None:
        raise ChannelError("neither the index nor the live archive of %s has a pack_version, so it cannot be "
                           "told whether the new pack is newer; build a new release instead" % name)
    return version


def print_replaced(packs):
    for pack in packs:
        if pack.old is not None:
            print("replaced: %s@%s, sha256 %s by %s"
                  % (pack.id, pack.release, pack.old["sha256"], pack.entry["sha256"]))


def merge(args):
    if not CHANNEL.fullmatch(args.channel):
        raise ChannelError("--channel must be a path like demo/dependency-indexes, without a slash "
                           "at either end")
    if bool(args.bucket) != bool(args.endpoint) or bool(args.bucket) == bool(args.public_base_url):
        raise ChannelError("give --bucket and --endpoint, or --public-base-url for a merge that "
                           "cannot be published")
    if args.work.exists() and (not args.work.is_dir() or any(args.work.iterdir())):
        raise ChannelError("%s is not empty, and it may be needed to finish an earlier publish; "
                           "give a new --work folder" % args.work)
    for name in args.replace:
        if not REPLACE.fullmatch(name):
            raise ChannelError("--replace takes one release as ID@RELEASE, without wildcards, not %r" % name)
    cosign = Cosign(args.public_key, args.no_tlog)
    where = "%s/index.json" % args.channel
    read = live_reader(args)
    index, bundle = read(where), read(where + BUNDLE_SUFFIX)
    if index is None and bundle is not None:
        raise ChannelError("%s is gone but its bundle is still there, so this is no new channel; "
                           "find out who removed the index and put it back" % where)
    if index is None and not args.bootstrap:
        raise ChannelError("%s does not exist; check --channel, and only for a channel that was never "
                           "published add --bootstrap" % where)
    if index is not None and args.bootstrap:
        raise ChannelError("%s exists, so --bootstrap is refused; run merge without it" % where)

    base = {"dependency_indexes": {}}
    if index is not None:
        if not index.data.strip():
            raise ChannelError("%s is empty; a good index has to be put back before anything is added"
                               % where)
        if bundle is None:
            raise ChannelError("%s has no bundle, so nobody vouches for it and clients refuse it. Its last "
                               "writer has to run publish again with its work folder; if that is gone, "
                               "follow Recovery in channel_index.py --help" % where)
        reason = cosign.verify_bytes(index.data, bundle.data)
        if reason:
            raise ChannelError("the signature of %s does not hold, so it is not used. Is --public-key "
                               "the channel's key? If a publish is running, wait for it and run merge "
                               "again. If one died, run it again with its work folder; if that is gone, "
                               "follow Recovery in channel_index.py --help. Reason: %s" % (where, reason))
        base = parse_index(index.data, where)
        if not base["dependency_indexes"]:
            raise ChannelError("%s lists no packs, although it is signed; a good index has to be put "
                               "back before anything is added" % where)

    merged = json.loads(json.dumps(base))
    added, replaced, known = [], {}, releases(base)
    found = find_packs(args.packs, args.channel)
    for name in args.replace:
        key = REPLACE.fullmatch(name).groups()
        if key not in known:
            raise ChannelError("--replace %s: this release is not published, so there is nothing to replace; "
                               "leave the option out to add it" % name)
        if key not in [(pack.id, pack.release) for pack in found]:
            raise ChannelError("--replace %s: there is no such pack in %s; build it, or leave the option out"
                               % (name, args.packs))
    for pack in found:
        name = "%s@%s" % (pack.id, pack.release)
        old = known.get((pack.id, pack.release))
        if old is None:
            added.append(pack)
            versions = merged["dependency_indexes"].setdefault(pack.id, {"versions": {}})
            versions["versions"][pack.release] = pack.entry
            versions["latest"] = max(versions["versions"], key=version_key)
        elif old["sha256"] == pack.entry["sha256"]:
            if name in args.replace:
                raise ChannelError("--replace %s: the published archive has the same sha256, so there is "
                                   "nothing to replace; leave the option out" % name)
            print("already listed: %s %s" % (pack.id, pack.release))
        elif name in args.replace:
            version = live_pack_version(read, name, old)
            if not is_higher(pack.entry["pack_version"], version):
                raise ChannelError("--replace %s: the new pack has the pack_version %s, which is not higher "
                                   "than the published %s; build it with a newer pack writer"
                                   % (name, pack.entry["pack_version"], version))
            if pack.entry["key"] in (old["key"], old.get("key_immutable")):
                raise ChannelError("--replace %s: the new archive would get the key of the published one, %s, "
                                   "because both sha256 start alike; build the pack again with another "
                                   "pack_version" % (name, pack.entry["key"]))
            replaced[name] = version
            added.append(pack._replace(old=old))
            # Fields this tool does not know stay.
            merged["dependency_indexes"][pack.id]["versions"][pack.release] = dict(old, **pack.entry)
        else:
            raise ChannelError("%s %s is published with the sha256 %s, and %s has %s; a published release "
                               "does not change by itself, so build a new release, or correct this one with "
                               "--replace %s" % (pack.id, pack.release, old["sha256"], pack.path,
                                                 pack.entry["sha256"], name))
    if index is None and not added:
        raise ChannelError("there are no packs in %s, and a new channel does not start empty; build "
                           "the packs first" % args.packs)

    # Made aside and renamed, so that a failure leaves no half a work folder.
    args.work.parent.mkdir(parents=True, exist_ok=True)
    scratch = pathlib.Path(tempfile.mkdtemp(prefix=".merge-", dir=str(args.work.parent)))
    try:
        state = {
            "channel": args.channel, "bucket": args.bucket, "endpoint": args.endpoint,
            "bootstrap": index is None,
            "index_etag": index.etag if index else None,
            "bundle_etag": bundle.etag if bundle else None,
            "public_key_sha256": sha256(args.public_key.read_bytes()),
            "replaced": replaced,
        }
        (scratch / "state.json").write_bytes(serialize(state))
        work = Work(scratch)
        work.index_path.parent.mkdir(parents=True)
        if index is not None:
            (scratch / "base").mkdir()
            (scratch / "base" / "index.json").write_bytes(index.data)
            (scratch / "base" / ("index.json" + BUNDLE_SUFFIX)).write_bytes(bundle.data)
        if added:
            work.index_path.write_bytes(serialize(merged))
        else:
            work.index_path.write_bytes(index.data)
            work.bundle_path.write_bytes(bundle.data)
        for pack in added:
            path = work.path(pack.entry["key"])
            path.parent.mkdir(parents=True)
            shutil.copyfile(str(pack.path), str(path))
            # The form of the published ones: the hash alone.
            pathlib.Path(str(path) + ".sha256").write_text(pack.entry["sha256"] + "\n", encoding="ascii")
        work.check()
        os.chmod(str(scratch), 0o755)
        os.replace(str(scratch), str(args.work))
    except BaseException:
        shutil.rmtree(str(scratch), ignore_errors=True)
        raise
    print("live: %s" % ("a new channel" if index is None else count(base)))
    for pack in added:
        if pack.old is None:
            print("added: %s %s%s" % (pack.id, pack.release, "" if "source_package" in pack.entry
                                      else " (its manifest names no source_package)"))
    print_replaced(added)
    print("merged: %s, %s, in %s" % (count(merged), new_and_replaced(added), args.work))


def new_and_replaced(packs):
    replaced = sum(pack.old is not None for pack in packs)
    return "%d new, %d replaced" % (len(packs) - replaced, replaced)


def check(args):
    work = Work(args.work)
    packs = work.check()
    index = parse_index(work.index_path.read_bytes(), "the merged index")
    for pack in packs:
        print("good: %s %s, %d bytes, sha256 %s"
              % (pack.id, pack.release, pack.entry["size"], pack.entry["sha256"]))
    print_replaced(packs)
    print("checked: %s, %s, every other entry kept" % (count(index), new_and_replaced(packs)))


def sign(args):
    # The messages do not repeat what was given: it could be the key itself.
    if args.key_env is not None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.key_env) or not os.environ.get(args.key_env):
            raise ChannelError("--key-env takes the name of an environment variable that holds the key, "
                               "and there is none of that name")
        SECRET_VARIABLES.add(args.key_env)
        key = "env://" + args.key_env
    else:
        if not args.key_file.is_file():
            raise ChannelError("--key-file takes the path of the key, and there is no such file")
        key = str(args.key_file)
    work = Work(args.work)
    work.check()
    if work.is_unchanged():
        print("nothing to sign: the index is the live one, with its signature")
        return
    if "COSIGN_PASSWORD" not in os.environ:
        raise ChannelError("COSIGN_PASSWORD is not set; set it to the key's password, empty if it has none")
    cosign = Cosign(args.public_key, args.no_tlog)
    work.trust(cosign)
    fresh = work.bundle_path.with_name(".new" + BUNDLE_SUFFIX)
    try:
        cosign.sign(work.index_path, fresh, key)
        reason = cosign.verify(work.index_path, fresh)
        if reason:
            raise ChannelError("the new signature does not hold and was not kept; does --public-key "
                               "belong to the signing key? Reason: %s" % reason)
        os.replace(str(fresh), str(work.bundle_path))
    finally:
        if fresh.exists():
            fresh.unlink()
    print("signed and verified: %s" % work.bundle_path)


def upload_once(bucket, key, path, wait):
    """Leaves path at key. An object that is there stays, and must be equal."""
    data = path.read_bytes()
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(wait)
        try:
            bucket.put(key, path, None)
            return "uploaded"
        except AwsError as error:
            problem = error
        # Refused, or written with the answer lost: the bytes tell.
        try:
            live = bucket.get(key)
        except AwsError as error:
            problem = error
            continue
        if live is not None and live.data == data:
            return "already there"
        if live is not None:
            raise ChannelError("%s exists with other bytes (sha256 %s, not %s) and was not overwritten; "
                               "the key is made from the sha256, so that object is damaged or not a pack; "
                               "delete it by hand, then run publish again with the same work folder"
                               % (key, sha256(live.data), sha256(data)))
    raise ChannelError("%s is not uploaded after %d attempts; run publish again with the same work "
                       "folder. %s" % (key, ATTEMPTS, problem))


class Pair:
    """The index and its bundle: two objects that only count together."""

    def __init__(self, work, bucket, cosign):
        self.bucket = bucket
        self.cosign = cosign
        self.objects = [(work.index_key, work.index_path, work.state["index_etag"]),
                        (work.bundle_key, work.bundle_path, work.state["bundle_etag"])]

    def owner(self, live, path, etag):
        if live is not None and live.data == path.read_bytes():
            return "this run's"
        if (live.etag if live else None) == etag:
            return "the one merge read" if live else "absent, as when merge ran"
        return "another writer's" if live else "deleted since merge ran"

    def write(self, key, path, etag):
        live = self.bucket.get(key)
        owner = self.owner(live, path, etag)
        if owner == "this run's":
            return
        if owner in ("another writer's", "deleted since merge ran"):
            raise ForeignWrite("%s is %s" % (key, owner))
        # The condition, not the read above, is what protects another writer.
        self.bucket.put(key, path, etag)

    def publish(self, wait):
        problem = None
        for attempt in range(ATTEMPTS):
            if attempt:
                print("attempt %d failed (%s); looking again" % (attempt, problem))
                time.sleep(wait)
            try:
                for one in self.objects:
                    self.write(*one)
                if self.is_live():
                    return
                problem = "the bucket does not hold the pair that was written"
            except ForeignWrite as error:
                problem = error
                break
            except AwsError as error:
                problem = error
        self.explain(problem)

    def is_live(self):
        """Whether the bucket holds this run's index with a good signature. The
        bundle may be another signature of the same index."""
        index, bundle = [self.bucket.get(key) for key, _, _ in self.objects]
        return (index is not None and bundle is not None
                and index.data == self.objects[0][1].read_bytes()
                and self.cosign.verify_bytes(index.data, bundle.data) is None)

    def is_free(self):
        """Whether nobody else wrote since merge."""
        return all(self.owner(self.bucket.get(key), path, etag)
                   not in ("another writer's", "deleted since merge ran")
                   for key, path, etag in self.objects)

    def explain(self, problem):
        """Returns when the pair is live after all; else says what the bucket holds."""
        same = "run publish again with the same work folder"
        try:
            live = [self.bucket.get(key) for key, _, _ in self.objects]
        except AwsError as error:
            raise ChannelError("the bucket cannot be read, so it is not known whether the index or its "
                               "bundle was written; %s. %s" % (same, error))
        owners = [self.owner(one, path, etag) for one, (_, path, etag) in zip(live, self.objects)]
        reason = "one of the two is missing"
        if None not in live:
            reason = self.cosign.verify_bytes(live[0].data, live[1].data)
        good = reason is None
        if good and owners[0] == "this run's":
            return
        if owners == ["this run's", "this run's"]:
            raise ChannelError("the index and its bundle are written, but cosign did not confirm them; %s. "
                               "Reason: %s" % (same, reason))
        holds = "; ".join("%s is %s" % (key, owner) for (key, _, _), owner in zip(self.objects, owners))
        foreign = [owner in ("another writer's", "deleted since merge ran") for owner in owners]
        if not any(foreign):
            if "this run's" in owners:
                raise ChannelError("only half of the pair was written, and clients refuse the channel "
                                   "until the other half is there; %s now. State: %s. Last error: %s"
                                   % (same, holds, problem))
            raise ChannelError("neither the index nor its bundle was written, and the channel is as "
                               "merge found it; %s. Last error: %s" % (same, problem))
        if good:
            raise ChannelError("another writer published since merge ran. Its index and bundle are "
                               "whole and were not overwritten; run merge again, into a new work folder, "
                               "then sign and publish")
        if "this run's" not in owners:
            raise ChannelError("another writer changed the channel since merge ran, and its index and "
                               "bundle do not belong together (yet). Nothing of it was overwritten. Wait "
                               "for that writer, or have it run its publish again; then run merge again, "
                               "into a new work folder. State: %s" % holds)
        commands = [" ".join(map(shlex.quote, self.bucket.put_command(key, path, one.etag if one else None)))
                    for one, other, (key, path, _) in zip(live, foreign, self.objects) if other]
        raise ChannelError("the index and its bundle in the bucket do not belong together, and clients "
                           "refuse the channel until they do: another writer wrote at the same time. "
                           "Nothing of it was overwritten. State: %s.\n"
                           "If that writer is still running, let it finish and run merge again, into a new "
                           "work folder. If not, put this run's copy in place, %s, and have the other "
                           "writer merge again:\n  %s" % (holds, same, "\n  ".join(commands)))


def publish(args):
    work = Work(args.work)
    packs = work.check()
    if work.is_unchanged():
        print("nothing to publish: the index is the live one")
        return
    cosign = Cosign(args.public_key, args.no_tlog)
    work.trust(cosign)
    if not work.bundle_path.is_file():
        raise ChannelError("the merged index is not signed; run sign first")
    reason = cosign.verify(work.index_path, work.bundle_path)
    if reason:
        raise ChannelError("the signature of the merged index does not hold; run sign again. Reason: %s"
                           % reason)
    files = []
    for pack in packs:
        key = pack.entry["key"]
        files += [(key, pack.path), (key + ".sha256", work.path(key + ".sha256"))]
    readable = args.bucket == work.state["bucket"] and args.endpoint == work.state["endpoint"]
    print_replaced(packs)

    if not args.confirm_live:
        print("plan for the bucket %s:" % args.bucket)
        for key, path in files:
            print("  write once: %s, %d bytes" % (key, path.stat().st_size))
        for key, etag in ((work.index_key, work.state["index_etag"]),
                          (work.bundle_key, work.state["bundle_etag"])):
            print("  replace: %s, if its ETag is still %s" % (key, etag) if etag else
                  "  write: %s, if there is none" % key)
        if not readable:
            print("  --confirm-live will refuse this: merge did not read the live index from this bucket")
        print("nothing was written, and the bucket was not asked; add --confirm-live to publish")
        return

    if not readable:
        raise ChannelError("merge did not read the live index from this bucket and endpoint, so nothing "
                           "here can tell whether it changed; run merge with the same --bucket and "
                           "--endpoint, into a new work folder")
    bucket = Bucket(args.bucket, args.endpoint)
    bucket.check_program()
    pair = Pair(work, bucket, cosign)
    if not pair.is_free():
        pair.explain("the channel changed since merge ran")
    done = []
    try:
        for key, path in files:
            print("%s: %s" % (upload_once(bucket, key, path, args.retry_wait), key))
            done.append(key)
        pair.publish(args.retry_wait)
    except ChannelError as error:
        if not done:
            raise
        raise ChannelError("%s\nIn the bucket from this run, harmless while no index lists them, and "
                           "accepted by the next publish: %s" % (error, ", ".join(done)))
    print("published and read back: %s and its bundle, %s" % (work.index_key, new_and_replaced(packs)))
    print("now run verify")


def verify(args):
    work = Work(args.work)
    packs = work.check()
    cosign = Cosign(args.public_key, args.no_tlog)
    # Before the signature: a wrong file would look like a broken channel.
    work.check_key(cosign)
    index, bundle = [download(args.public_base_url, key, fresh=True)
                     for key in (work.index_key, work.bundle_key)]
    if index is None or bundle is None:
        raise ChannelError("%s is not at the public URL; check --public-base-url and whether publish "
                           "ran with --confirm-live"
                           % (work.index_key if index is None else work.bundle_key))
    reason = cosign.verify_bytes(index, bundle)
    if reason:
        raise ChannelError("the public index and bundle do not belong together. If a publish is running, "
                           "wait a minute and run verify again; if not, run publish again with the same "
                           "work folder, or, if that is gone, follow Recovery in channel_index.py --help. "
                           "Reason: %s" % reason)
    public = parse_index(index, "the public index")
    lost = lost_or_changed(parse_index(work.index_path.read_bytes(), "the merged index"), public)
    if lost:
        raise ChannelError("the public index lacks %s, or has other values there. This is the index of the "
                           "bucket, unless a cache ignores the query string: check that publish ran with "
                           "--confirm-live and that no later publish replaced these, and check "
                           "--public-base-url" % names(lost))
    for pack in packs:
        # The plain URL, as clients ask for it.
        data = download(args.public_base_url, pack.entry["key"], limit=pack.entry["size"] + 1)
        if data is None or sha256(data) != pack.entry["sha256"]:
            raise ChannelError("%s %s at the public URL; clients cannot install %s %s. Run verify again in "
                               "some minutes, and if it stays, compare the object in the bucket"
                               % (pack.entry["key"], "is missing" if data is None else "has other bytes",
                                  pack.id, pack.release))
        print("good: %s" % pack.entry["key"])
    if index != work.index_path.read_bytes():
        print("a later publish is live, and it has everything of this one")
    print("verified: signature, %s, %d archives of this run" % (count(public), len(packs)))

    # What clients get: the same pair, without going past a cache.
    plain = [download(args.public_base_url, key) for key in (work.index_key, work.bundle_key)]
    if plain != [index, bundle]:
        whole = None not in plain and cosign.verify_bytes(*plain) is None
        raise StaleCache("the bucket is right, but the plain URLs still give another index or bundle, from a "
                         "cache or because someone publishes right now. %s. Wait until the cache expires, or "
                         "purge %s and %s there, then run verify again"
                         % ("Clients accept that pair, but do not see this publish yet" if whole else
                            "That pair does not belong together, so clients refuse the channel until then",
                            work.index_key, work.bundle_key))


# ------------------------------------------------------------- command line


class Parser(argparse.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        found, unknown = self.parse_known_args(args, namespace)
        if unknown:
            # Not repeated: it could be a key given in the wrong place.
            self.error("%d arguments are not understood; see --help" % len(unknown))
        return found


def main():
    parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                    allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)

    def command(function, text):
        one = commands.add_parser(function.__name__, help=text, description=text, allow_abbrev=False)
        one.set_defaults(function=function)
        one.add_argument("--work", required=True, type=pathlib.Path, help="the work folder")
        return one

    def cosign_options(one):
        one.add_argument("--public-key", required=True, type=pathlib.Path, help="cosign.pub of the channel")
        one.add_argument("--no-tlog", action="store_true",
                         help="no public transparency log: neither write to it nor ask for it")

    one = command(merge, "read the live index, check its signature, add the packs of a folder")
    one.add_argument("--channel", required=True, help="for example demo/dependency-indexes")
    one.add_argument("--packs", required=True, type=pathlib.Path,
                     help="folder with .tar.zst packs and their .sha256, at any depth")
    one.add_argument("--bucket", help="read the live index from this bucket")
    one.add_argument("--endpoint", help="S3 endpoint URL of the bucket")
    one.add_argument("--public-base-url", help="read it from here instead; publish then refuses")
    one.add_argument("--bootstrap", action="store_true", help="start a channel that has no index yet")
    one.add_argument("--replace", action="append", default=[], metavar="ID@RELEASE",
                     help="give this published release the archive in the pack folder, if its pack_version "
                          "is higher; repeat for more releases")
    cosign_options(one)

    command(check, "check the merged index and its new archives")

    one = command(sign, "sign the merged index and check the signature")
    cosign_options(one)
    key = one.add_mutually_exclusive_group(required=True)
    key.add_argument("--key-file", type=pathlib.Path, help="path of the private key")
    key.add_argument("--key-env", metavar="NAME", help="name of the variable that holds the private key")

    one = command(publish, "upload the archives, then the index and its bundle")
    one.add_argument("--bucket", required=True)
    one.add_argument("--endpoint", required=True, help="S3 endpoint URL of the bucket")
    one.add_argument("--confirm-live", action="store_true", help="write; without it only the plan is shown")
    one.add_argument("--retry-wait", type=float, default=10, metavar="SECONDS",
                     help="pause before another attempt (default 10)")
    cosign_options(one)

    one = command(verify, "download what was published and check it")
    one.add_argument("--public-base-url", required=True, help="the URL the keys are appended to")
    cosign_options(one)

    args = parser.parse_args()
    try:
        args.function(args)
    except StaleCache as error:
        print("%s: %s" % (args.command, error), file=sys.stderr)
        sys.exit(3)
    except (ChannelError, OSError) as error:
        sys.exit("%s: %s" % (args.command, error))


if __name__ == "__main__":
    main()

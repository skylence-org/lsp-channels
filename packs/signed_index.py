"""Reads the signed index of a channel, with the checks a client makes.

A channel is a folder at a public address, for example demo/dependency-indexes:

    {channel}/index.signed.json   {"index": the index in base64, "bundle": its Sigstore bundle}
    {channel}/index.json          the same index, plain, for people; nothing here reads it
    {channel}/{id}/{release}/{id}-{release}-{hash}.tar.zst

{hash} is the first 12 digits of the archive's sha256, so no address ever stands
for other bytes. The signature is keyless: it is good when it was made by the
workflow in IDENTITY, and that is compared as a whole.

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

It needs cosign 3, and nothing but the standard library of Python.
"""

import base64
import collections
import datetime
import hashlib
import http.client
import json
import os
import pathlib
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

ISSUER = "https://token.actions.githubusercontent.com"
IDENTITY = "https://github.com/skylence-org/lsp-channels/.github/workflows/publish.yml@refs/heads/main"
COSIGN_MAJOR = 3
BUNDLE_TYPE = "application/vnd.dev.sigstore.bundle.v0.3+json"
TIMEOUT = 600  # seconds for one call of cosign
MAX_INDEX = 64 << 20  # bytes of index.signed.json
# Becomes a folder name at the client and a part of a URL.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*")
CHANNEL = re.compile(rf"{NAME.pattern}(/{NAME.pattern})*")
COMMIT = re.compile(r"[0-9a-f]{40}")
AFTER_RELEASE = {"post", "patch", "p", "pl", "sp", "r", "rev"}

# index: the parsed index; digest: the sha256 of index.signed.json as it was read
Live = collections.namedtuple("Live", "index digest")


class ChannelError(Exception):
    """Something was refused; the message says what happened and what to do."""


def one_line(error):
    """A message for the log. Text of strangers can be in it, and a runner of GitHub
    takes a line that starts with :: for a command, and one with ##[ anywhere."""
    text = " ".join(str(error).split())
    if len(text) > 1000:
        text = f"{text[:700]} [cut, {len(text) - 1000} more] {text[-300:]}"
    return text.replace("##[", "# #[")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def utc_time(text):
    """The time that a text like 2026-01-31T12:00:00Z stands for, or None."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", text, re.ASCII):
        return None
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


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


def release_id(pack_id, release):
    """The same for two spellings of one release: 1.0 and v1.0.0, lib-a and Lib-A."""
    key = version_key(release)
    return pack_id.lower(), key[:3] if key[1] else release.lower()


def parse_json(data, what):
    def refuse_constant(name):
        raise ValueError(f"{name} is not JSON")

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
    except (ValueError, RecursionError) as error:
        raise ChannelError(f"{what} is not valid JSON: {error}") from None


def parse_index(data, channel):
    """The index, if it is one of this channel that a client can read. Fields that
    are not known here are allowed."""
    index = parse_json(data, f"the index of {channel}")

    def need(condition, where, wanted):
        if not condition:
            raise ChannelError(f"the index of {channel}: {where} must be {wanted}")

    need(isinstance(index, dict), "the top level", "an object")
    need(index.get("channel") == channel, "channel", f"{channel}, or it is the index of another channel")
    need(type(index.get("sequence")) is int and index["sequence"] > 0, "sequence", "a number above 0")
    need(utc_time(index.get("issued_at")), "issued_at", "a time like 2026-01-31T12:00:00Z")
    sources = index.get("sources")
    need(isinstance(sources, dict) and all(isinstance(one, str) and COMMIT.fullmatch(one) for one in sources.values()),
         "sources", "an object with the last commit of each source")
    packs = index.get("dependency_indexes")
    need(isinstance(packs, dict), "dependency_indexes", "an object")
    for pack_id, pack in packs.items():
        need(isinstance(pack, dict), pack_id, "an object")
        need(isinstance(pack.get("versions"), dict) and pack["versions"], f"{pack_id}.versions", "an object with releases")
        need(isinstance(pack.get("latest"), str) and pack["latest"] in pack["versions"], f"{pack_id}.latest",
             "one of its releases")
        for release, entry in pack["versions"].items():
            where = f"{pack_id} {release}"
            need(isinstance(entry, dict), where, "an object")
            for field in ("key", "language_version", "pack_version", "sha256"):
                need(isinstance(entry.get(field), str), f"{where}: {field}", "a string")
            for field in ("size", "symbol_count"):
                need(type(entry.get(field)) is int and 0 <= entry[field] < 2 ** 64, f"{where}: {field}", "a whole number")
    return index


def releases(index):
    """(pack id, release) -> entry"""
    return {(pack_id, release): entry
            for pack_id, pack in index["dependency_indexes"].items()
            for release, entry in pack["versions"].items()}


def run(argv):
    """(exit code, stdout, stderr) of a command that cannot ask anything, and gets no
    token and no key of ours."""
    env = {name: value for name, value in os.environ.items()
           if name not in ("GH_TOKEN", "GITHUB_TOKEN") and not name.startswith(("AWS_", "R2_"))}
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT, env=env)
    except FileNotFoundError:
        raise ChannelError(f"{argv[0]} is not installed or not on PATH; install it") from None
    except subprocess.TimeoutExpired:
        return None, "", f"no answer from {argv[0]} in {TIMEOUT} seconds"
    return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace").strip()


def signature_problem(data, bundle, identity=IDENTITY, issuer=ISSUER, trusted_root=None):
    """None when bundle, a parsed Sigstore bundle, is a signature of data by this
    identity, else the reason. trusted_root is a file that takes the place of the
    current keys of Sigstore, which cosign fetches otherwise."""
    status, out, err = run(["cosign", "version"])
    version = re.search(r"^GitVersion:\s*v?((\d+)\.\S+)", out, re.M)
    if status != 0 or not version:
        raise ChannelError(f"cosign version gives no version number: {err or out.strip()}")
    if int(version.group(2)) != COSIGN_MAJOR:
        raise ChannelError(f"cosign is {version.group(1)}, but this needs major version {COSIGN_MAJOR}")
    if bundle.get("mediaType") != BUNDLE_TYPE:
        return f"the bundle is of type {bundle.get('mediaType')!r}, not {BUNDLE_TYPE!r}"
    with tempfile.TemporaryDirectory() as folder:
        paths = pathlib.Path(folder, "data"), pathlib.Path(folder, "bundle")
        paths[0].write_bytes(data)
        paths[1].write_text(json.dumps(bundle), encoding="utf-8")
        argv = ["cosign", "verify-blob", "--bundle", str(paths[1]),
                "--certificate-oidc-issuer", issuer, "--certificate-identity", identity]
        if trusted_root:
            argv += ["--trusted-root", str(trusted_root)]
        status, _, err = run([*argv, str(paths[0])])
    return None if status == 0 else err or "cosign verify-blob failed"


def download(base_url, key, limit, fresh=False):
    """The object at a public address, or None on 404. Of one that is longer than limit
    only one byte more is read. fresh goes past a cache."""
    url = f"{base_url.rstrip('/')}/{key}"
    if fresh:
        url += f"?cb={time.time_ns()}"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "lsp-channels/1"})
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.read(limit + 1)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            return None
        raise ChannelError(f"{url} answers {error.code}; check --base-url, or try again later") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise ChannelError(f"{url} cannot be read: {error}; check --base-url and the network") from None


def read_live(base_url, channel, fresh=False):
    """The live index of a channel as a Live, or None when the channel has none.
    One that does not pass every check is an error and never an answer."""
    what = f"{channel}/index.signed.json"
    data = download(base_url, what, MAX_INDEX, fresh)
    if data is None:
        return None
    if len(data) > MAX_INDEX:
        raise ChannelError(f"{what} has more than {MAX_INDEX} bytes")
    signed = parse_json(data, what)
    if not (isinstance(signed, dict) and isinstance(signed.get("index"), str) and isinstance(signed.get("bundle"), dict)):
        raise ChannelError(f"{what} must be an object with the text index and the object bundle")
    try:
        index = base64.b64decode(signed["index"], validate=True)
    except ValueError as error:
        raise ChannelError(f"{what}: index is not base64: {error}") from None
    problem = signature_problem(index, signed["bundle"])
    if problem:
        raise ChannelError(f"the signature of {what} does not hold, so it is not used: {problem}")
    return Live(parse_index(index, channel), sha256(data))

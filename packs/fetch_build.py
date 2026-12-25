#!/usr/bin/env python3
"""Fetches the packs of a build, if that build may be published.

    fetch_build.py --source NAME --run-id N --base-url URL --to DIR

A run of a source in channels.json counts when
  - it ran in the repository of the source and for a commit of that repository,
    not of a fork; both by number
  - it ran the listed workflow, was started by hand or by a push, and succeeded
  - its commit is on main there now
  - its commit is not older than the last one of this source that was published.
    The live index at --base-url says which one that is

Its artifact is untrusted. It has to have the sha256 that GitHub names, be flat,
and have nothing but packs, their .sha256 and the further files that channels.json
allows. The packs and their .sha256 go into DIR, which must not exist yet. Nothing
of it is run, and what is in the packs is for channel_index.py plan to check.

It prints the commit, and nothing else, on stdout. The token comes from GH_TOKEN
and needs to read actions and contents of the source's repository. GITHUB_API_URL
is the address of the API, https://api.github.com without it.

It needs cosign 3, and nothing but the standard library of Python.
"""

import argparse
import hashlib
import http.client
import json
import os
import pathlib
import re
import shutil
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

from channels import find_source
from signed_index import COMMIT, NAME, ChannelError, one_line, read_live

EVENTS = ("workflow_dispatch", "push")
MAX_ANSWER = 16 << 20  # bytes of one answer of the API
MAX_BYTES = 2 << 30  # of the artifact, and of the files in it
MAX_FILES = 20_000
PACK_FILE = re.compile(rf"{NAME.pattern}\.tar\.zst(\.sha256)?")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, *args):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class Api:
    """GitHub's API. The token goes to its address and never along a redirect."""

    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token
        self.opener = urllib.request.build_opener(NoRedirect)

    def open(self, path):
        request = urllib.request.Request(f"{self.url}/{path}", headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
            "User-Agent": "lsp-channels/1", "X-GitHub-Api-Version": "2022-11-28"})
        return self.opener.open(request, timeout=60)

    def get(self, path, missing_ok=False):
        """The object at path. With missing_ok a 404 is an answer too: None."""
        try:
            with self.open(path) as answer:
                found = json.loads(answer.read(MAX_ANSWER))
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 404 and missing_ok:
                return None
            raise ChannelError(f"GitHub answers {error.code} for {path}; is the number right, and may the token "
                               "read this repository?") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise ChannelError(f"no good answer from GitHub for {path}: {error}") from None
        if not isinstance(found, dict):
            raise ChannelError(f"the answer of GitHub for {path} is no object")
        return found

    def location(self, path):
        """Where a redirect leads."""
        try:
            with self.open(path):
                raise ChannelError(f"GitHub answers {path} without a redirect")
        except urllib.error.HTTPError as error:
            error.close()
            target = error.headers.get("Location", "")
            try:
                good = urllib.parse.urlsplit(target).scheme == urllib.parse.urlsplit(self.url).scheme
            except ValueError:
                good = False
            if error.code != 302 or not good:
                raise ChannelError(f"GitHub answers {error.code} for {path}, and no redirect to a file") from None
            return target
        except (OSError, http.client.HTTPException) as error:
            raise ChannelError(f"no good answer from GitHub for {path}: {error}") from None


def dig(found, *path):
    """A value deep in an answer, or None."""
    for part in path:
        found = found.get(part) if isinstance(found, dict) else None
    return found


def contains(api, repository, newer, older):
    """Whether the history of the commit newer has the commit older in it."""
    found = api.get(f"{repository}/compare/{older}...{newer}?per_page=1")
    return found.get("status") in ("ahead", "identical")


def check_run(api, source, run_id, published, lost):
    """The commit of a run that counts. published is the last one, or None. It may be
    missing in the history when it is lost, the one that a maintainer named."""
    repository = f"repositories/{source.repository_id}"
    run = api.get(f"{repository}/actions/runs/{run_id}")
    for what, found, wanted in (
        ("event", run.get("event"), EVENTS),
        ("repository", dig(run, "repository", "id"), (source.repository_id,)),
        ("head repository", dig(run, "head_repository", "id"), (source.repository_id,)),
        ("workflow", run.get("path"), (source.workflow,)),
        ("status", run.get("status"), ("completed",)),
        ("conclusion", run.get("conclusion"), ("success",)),
    ):
        if found not in wanted:
            raise ChannelError(f"run {run_id} does not count: its {what} is {found!r}, not {' or '.join(map(str, wanted))}")
    commit, main = run.get("head_sha"), dig(api.get(f"{repository}/git/ref/heads/main"), "object", "sha")
    for one in (commit, main):
        if not isinstance(one, str) or not COMMIT.fullmatch(one):
            raise ChannelError(f"GitHub gives {one!r} for a commit")
    if not contains(api, repository, main, commit):
        raise ChannelError(f"run {run_id} does not count: its commit {commit} is not on main")
    if lost is not None:
        if lost != published:
            raise ChannelError(f"--after-force-push names {lost}, but the published commit is {published}")
        # After a while GitHub no longer has the commit at all.
        found = api.get(f"{repository}/compare/{lost}...{main}?per_page=1", missing_ok=True)
        if found is not None and found.get("status") != "diverged":
            raise ChannelError(f"--after-force-push names {lost}, but GitHub answers {found.get('status')!r} for main "
                               "compared with it, and only 'diverged' means that it is lost")
    if published is not None and lost is None and not contains(api, repository, commit, published):
        raise ChannelError(f"run {run_id} does not count: its commit {commit} does not come after {published}, "
                           "which is published")
    return commit


def find_artifact(api, source, run_id):
    """(id, sha256) of the artifact of the run."""
    path = f"repositories/{source.repository_id}/actions/runs/{run_id}/artifacts?name={source.artifact}&per_page=100"
    found = api.get(path).get("artifacts")
    named = [one for one in found if dig(one, "name") == source.artifact] if isinstance(found, list) else []
    if len(named) != 1:
        raise ChannelError(f"run {run_id} has {len(named)} artifacts named {source.artifact}, not one")
    artifact = named[0]
    if artifact.get("expired") is not False:
        raise ChannelError(f"the artifact of run {run_id} has expired; build again")
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(artifact.get("digest")))
    if type(artifact.get("id")) is not int or not digest:
        raise ChannelError(f"GitHub names no sha256 for the artifact of run {run_id}, so it is not used")
    return artifact["id"], digest.group(1)


def download(url, target):
    """Writes the file at url, without the token, and returns its sha256."""
    digest, size = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(url, timeout=60) as answer, open(target, "wb") as out:
            while block := answer.read(1 << 20):
                size += len(block)
                if size > MAX_BYTES:
                    raise ChannelError(f"the artifact has more than {MAX_BYTES} bytes")
                digest.update(block)
                out.write(block)
    except (OSError, ValueError, http.client.HTTPException) as error:
        # The address has a signature in it that gives access.
        raise ChannelError(f"the artifact cannot be downloaded: {type(error).__name__}") from None
    return digest.hexdigest()


def unzip(path, source, folder):
    """Writes the packs in the artifact into folder and returns how many files that are."""
    def bad(reason):
        return ChannelError(f"the artifact is refused: {reason}")

    left, seen, written = MAX_BYTES, set(), 0
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES:
                raise bad(f"it has more than {MAX_FILES} files")
            for entry in entries:
                name = entry.orig_filename
                if not PACK_FILE.fullmatch(name) and name not in source.files:
                    raise bad(f"{name!r} is neither a pack nor a file that channels.json allows")
                if name.casefold() in seen:
                    raise bad(f"{name!r} is there twice")
                seen.add(name.casefold())
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in (0, stat.S_IFREG):
                    raise bad(f"{name!r} is no plain file")
                if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise bad(f"{name!r} is packed in an unusual way")
                if name in source.files:
                    continue
                with archive.open(entry) as content, open(folder / name, "xb") as out:
                    # Counted here: the size that the archive names is only a claim.
                    while block := content.read(1 << 20):
                        left -= len(block)
                        if left < 0:
                            raise bad(f"its files have more than {MAX_BYTES} bytes")
                        out.write(block)
                written += 1
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError) as error:
        raise bad(f"it is no good zip ({error})") from None
    return written


def fetch(args):
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise ChannelError("GH_TOKEN has no token")
    if not re.fullmatch(r"[!-~]+", token):
        # Else http.client would refuse it, with the token in its message.
        raise ChannelError("GH_TOKEN has a space, a line break or another sign that no token has")
    if args.to.exists():
        raise ChannelError(f"{args.to} exists; give a new folder")
    source = find_source(args.source)
    live = read_live(args.base_url, source.channel, fresh=True)
    published = live.index["sources"].get(source.name) if live else None
    api = Api(os.environ.get("GITHUB_API_URL") or "https://api.github.com", token)
    commit = check_run(api, source, args.run_id, published, args.after_force_push)
    number, digest = find_artifact(api, source, args.run_id)
    args.to.parent.mkdir(parents=True, exist_ok=True)
    scratch = pathlib.Path(tempfile.mkdtemp(prefix=".fetch-", dir=args.to.parent))
    try:
        found = download(api.location(f"repositories/{source.repository_id}/actions/artifacts/{number}/zip"),
                         scratch / "artifact.zip")
        if found != digest:
            raise ChannelError(f"the artifact has the sha256 {found}, but GitHub names {digest}")
        packs = scratch / "packs"
        packs.mkdir()
        written = unzip(scratch / "artifact.zip", source, packs)
        packs.rename(args.to)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(f"{written} files in {args.to}", file=sys.stderr)
    print(commit)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--source", required=True, metavar="NAME", help="a source in channels.json")
    parser.add_argument("--run-id", required=True, type=int, metavar="N", help="the run of its build workflow")
    parser.add_argument("--base-url", required=True, metavar="URL", help="the public address the channels are below")
    parser.add_argument("--to", required=True, type=pathlib.Path, metavar="DIR", help="a folder that does not exist yet")
    parser.add_argument("--after-force-push", metavar="COMMIT",
                        help="the published commit, when a force push took it out of the history")
    args = parser.parse_args()
    try:
        fetch(args)
    except (ChannelError, OSError) as error:
        sys.exit(f"fetch_build: {one_line(error)}")


if __name__ == "__main__":
    main()

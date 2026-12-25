#!/usr/bin/env python3
"""Tests of channel_index.py. They stay on this machine: aws is a fake with ETags
and conditional writes, the public URL is a server on localhost, and cosign is the
real one with a key pair made here and no transparency log.

    /usr/bin/python3 -I packs/test_channel_index.py
"""
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest

TOOL = pathlib.Path(__file__).resolve().with_name("channel_index.py")
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("channel_index", str(TOOL))
channel_index = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(channel_index)

CHANNEL = "demo/dependency-indexes"
INDEX = CHANNEL + "/index.json"
BUNDLE = INDEX + ".cosign.bundle"
BUCKET = ["--bucket", "demo-bucket", "--endpoint", "https://storage.invalid"]
PASSWORD = "throwaway-password"
AWS_SECRET = "aws-secret-for-tests"
MISSING = [tool for tool in ("cosign", "zstd") if shutil.which(tool) is None]

FAKE_AWS = r'''#!%s -I
import hashlib, json, os, pathlib, sys

store = pathlib.Path(os.environ["FAKE_AWS"])
operation, rest = sys.argv[2], sys.argv[3:]
if rest[0] == "--generate-cli-skeleton":
    print(os.environ.get("FAKE_SKELETON", '{"IfMatch": "", "IfNoneMatch": ""}'))
    sys.exit()
options = {}
while rest and rest[0].startswith("--"):
    options[rest[0]] = rest[1]
    rest = rest[2:]
key = options["--key"]
path = store / "objects" / key
with open(store / "log", "a") as log:
    log.write(json.dumps([operation, key, options.get("--if-match"), options.get("--if-none-match")]) + "\n")
(store / "region").write_text(os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "")

def write(target, text):
    target = store / "objects" / target
    if text is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

def fail(code):
    if code == "timeout":
        sys.exit("Connection was closed before we received a valid response")
    sys.exit("An error occurred (%%s) when calling the operation: for %%s"
             %% (code, os.environ["AWS_SECRET_ACCESS_KEY"]))

def etag():
    return '"%%s"' %% hashlib.md5(path.read_bytes()).hexdigest() if path.is_file() else None

faults = json.loads((store / "faults").read_text())
fault = next((f for f in faults if f["on"] == operation and key.endswith(f["key"])), {})
if fault:
    faults.remove(fault)
    faults += fault.get("then", [])
    (store / "faults").write_text(json.dumps(faults))
for target, text in fault.get("others_write", {}).items():
    write(target, text)
if "fail" in fault:
    fail(fault["fail"])
if options["--bucket"] != "demo-bucket":
    fail("NoSuchBucket")
if operation == "get-object":
    if not path.is_file():
        fail("NoSuchKey")
    pathlib.Path(rest[0]).write_bytes(path.read_bytes())
elif operation == "put-object":
    if "--if-match" in options and options["--if-match"] != etag():
        fail("PreconditionFailed")
    if "--if-none-match" in options and path.is_file():
        fail("PreconditionFailed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pathlib.Path(options["--body"]).read_bytes())
    if "lose_answer" in fault:
        fail(fault["lose_answer"])
else:
    sys.exit("unexpected operation " + operation)
if options.get("--query") == "ETag" and options.get("--output") == "text":
    print(etag())
else:
    print(json.dumps({} if "no_etag" in fault else {"ETag": etag()}))
''' % sys.executable


def recovery_commands():
    """The commands of the recovery, as an operator copies them from the help."""
    text = channel_index.__doc__.split("\nRecovery", 1)[1]
    return [line.strip() for line in text.splitlines() if re.match(r"    (aws|cosign|ETAG=)", line)]


def sign_file(keys, path):
    env = dict(os.environ, COSIGN_PASSWORD=PASSWORD)
    subprocess.run(["cosign", "sign-blob", "--yes", "--key", str(keys / "cosign.key"),
                    "--use-signing-config=false", "--tlog-upload=false",
                    "--bundle", str(path) + ".cosign.bundle", str(path)],
                   env=env, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class PublicServer(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        path = path.lstrip("/")
        cached = self.server.cache.get(path)
        if cached is not None and not query:
            data = cached
        else:
            source = self.server.objects / path
            data = source.read_bytes() if source.is_file() else None
        self.send_response(404 if data is None else 200)
        self.end_headers()
        self.wfile.write(data or b"")

    def log_message(self, *args):
        pass


class VersionTest(unittest.TestCase):
    def test_order(self):
        for ordered in (
            ["v1.9.0", "v1.10.0", "2.0.0"],
            ["1.9.0", "2.0.0-alpha", "2.0.0-alpha.1", "2.0.0-beta", "2.0.0-rc.2", "2.0.0-rc.10", "2.0.0", "2.0.1"],
            ["1.0.dev1", "1.0a1", "1.0b1", "1.0rc1", "1.0", "1.0.post1", "1.0.1"],
            ["7.1.3", "7.1.3.4", "7.1.4.pre", "7.1.4"],
            ["2.31.0", "2024.8.30", "2026-01-31", "2026.02.01"],
            ["main", "v0.0.0", "v0.0.1"],
            ["v1", "v2", "v10"],
        ):
            self.assertEqual(sorted(reversed(ordered), key=channel_index.version_key), ordered)

    def test_higher_means_more_than_another_spelling(self):
        self.assertTrue(channel_index.is_higher("0.10.0", "0.9.0"))
        for new, old in (("0.9.0", "0.10.0"), ("0.9.0", "0.9.0"), ("v0.9.0", "0.9.0"), ("0.9.0-rc.1", "0.9.0")):
            self.assertFalse(channel_index.is_higher(new, old))

    def test_what_does_not_count(self):
        for one, other in (("v1.2.0", "1.2.0"), ("1.2", "1.2.0"), ("1.2.0+a", "1.2.0"), ("2.0.0-rc.1", "2.0.0rc1")):
            self.assertEqual(channel_index.version_key(one)[:3], channel_index.version_key(other)[:3])


class ToolCase(unittest.TestCase):
    """Runs the command line in a folder of its own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": os.environ.get("HOME", "/"),
                    "FAKE_AWS": str(self.tmp / "store"), "AWS_SECRET_ACCESS_KEY": AWS_SECRET,
                    "COSIGN_PASSWORD": PASSWORD}
        self.outputs = []

    def program(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run_tool(self, *args):
        done = subprocess.run([sys.executable, "-I", str(TOOL)] + [str(arg) for arg in args], env=self.env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = done.stdout.decode()
        self.outputs.append(output)
        self.assertNotIn("Traceback", output)
        return done.returncode, output

    def passes(self, *args):
        status, output = self.run_tool(*args)
        self.assertEqual(status, 0, output)
        return output

    def refuses(self, message, *args, code=1):
        status, output = self.run_tool(*args)
        self.assertEqual(status, code, output)
        self.assertRegex(output, message)
        return output


class CommandLineTest(ToolCase):
    def test_other_cosign_major_is_refused(self):
        (self.tmp / "cosign.pub").write_text("")
        self.program("cosign", "#!/bin/sh\necho 'GitVersion:    v2.6.1'\n")
        self.refuses("cosign is 2.6.1, but this needs major version 3", "merge", "--channel", CHANNEL, *BUCKET,
                     "--public-key", self.tmp / "cosign.pub", "--packs", self.tmp, "--work", self.tmp / "work")

    def test_arguments_are_not_repeated(self):
        for args in (["sign", "--work", "w", "--public-key", "p", "--key-env", "SECRET-KEY-VALUE"],
                     ["sign", "--work", "w", "--public-key", "p", "--key-file", "SECRET-KEY-VALUE"],
                     ["sign", "--work", "w", "--public-key", "p", "--key-env", "A", "--key", "SECRET-KEY-VALUE"]):
            self.assertNotIn("SECRET", self.refuses("--key-|not understood", *args, code=2 if "--key" in args else 1))

    def test_folder_that_merge_did_not_make(self):
        good = {"channel": "a/b", "bucket": None, "endpoint": None, "bootstrap": True, "index_etag": None,
                "bundle_etag": None, "public_key_sha256": "0", "replaced": {}}
        for state in ({}, [], {"channel": "a/b"}, dict(good, channel=None), dict(good, bucket=1),
                      dict(good, bootstrap="no"), dict(good, replaced=[]), dict(good, replaced={"lib-b": "1"}),
                      dict(good, replaced={"lib-b@v1": 1})):
            (self.tmp / "state.json").write_text(json.dumps(state))
            self.refuses("is no work folder of this version's merge", "check", "--work", self.tmp)
        (self.tmp / "state.json").write_text("no JSON")
        self.refuses("is no work folder of this version's merge", "check", "--work", self.tmp)
        (self.tmp / "state.json").write_text(json.dumps(good))
        self.refuses("the work folder is incomplete", "check", "--work", self.tmp)


@unittest.skipIf(MISSING, "not installed: " + ", ".join(MISSING))
class ChannelTest(ToolCase):
    """Every test starts with a live channel that has lib-a v1.0.0."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.keys = pathlib.Path(folder.name)
        for name in (".", "other"):
            (cls.keys / name).mkdir(exist_ok=True)
            subprocess.run(["cosign", "generate-key-pair"], cwd=str(cls.keys / name), check=True,
                           env=dict(os.environ, COSIGN_PASSWORD=PASSWORD), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        cls.secrets = [PASSWORD, AWS_SECRET] + (cls.keys / "cosign.key").read_text().split("\n")[1:-2]
        # Signing is slow, so the first channel is made once and copied.
        cls.first = cls.keys / "first"
        index = {"dependency_indexes": {"lib-a": {"latest": "v1.0.0", "versions": {"v1.0.0": {
            "key": CHANNEL + "/lib-a/v1.0.0/lib-a-v1.0.0.tar.zst", "language_version": "3", "sha256": "a" * 64,
            "size": 1, "symbol_count": 1, "source_package": "a"}}}}}
        path = cls.first / INDEX
        path.parent.mkdir(parents=True)
        path.write_bytes(channel_index.serialize(index))
        sign_file(cls.keys, path)

    def setUp(self):
        super().setUp()
        self.store = self.tmp / "store"
        self.objects = self.store / "objects"
        shutil.copytree(str(self.first), str(self.objects))
        self.faults()
        (self.store / "log").write_text("")
        self.program("aws", FAKE_AWS)
        self.packs = self.tmp / "packs"
        self.packs.mkdir()
        self.work = self.tmp / "work"
        self.public_key = ["--public-key", self.keys / "cosign.pub", "--no-tlog"]
        self.env["SIGNING_KEY"] = (self.keys / "cosign.key").read_text()

    def tearDown(self):
        for output in self.outputs:
            for secret in self.secrets:
                self.assertNotIn(secret, output)

    # ---- helpers

    def pack(self, pack_id="lib-b", release="v1.0.0", root=None, members=None, folder=None, content=b"PAR1", **fields):
        manifest = {"dependency_index_id": pack_id, "dependency_index_release": release, "language_version": "3",
                    "pack_version": "0.9.0", "symbol_count": 7, "source_package": pack_id[4:]}
        manifest.update(fields)
        root = root or "%s-%s-%s" % (pack_id, release, manifest["pack_version"])
        if members is None:
            members = {root + "/MANIFEST.json": json.dumps(manifest).encode(), root + "/Class.parquet": content}
        path = (folder or self.packs) / ("%s-%s.tar" % (pack_id, release))
        path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(str(path), "w") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                if data is None:
                    info.type, info.linkname = tarfile.SYMTYPE, "/etc/hosts"
                    tar.addfile(info)
                else:
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        archive = pathlib.Path(str(path) + ".zst")
        subprocess.run(["zstd", "-qf", "--rm", str(path), "-o", str(archive)], check=True)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        pathlib.Path(str(archive) + ".sha256").write_text("%s  %s\n" % (digest, archive.name))
        return archive

    def merge(self, *more, work=None):
        return ["merge", "--channel", CHANNEL, *BUCKET, *self.public_key, "--packs", self.packs,
                "--work", work or self.work, *more]

    def sign(self, work=None):
        return ["sign", "--work", work or self.work, *self.public_key, "--key-env", "SIGNING_KEY"]

    def publish(self, *more, work=None):
        return ["publish", "--work", work or self.work, *BUCKET, *self.public_key, "--retry-wait", "0", *more]

    def verify(self, url):
        return ["verify", "--work", self.work, "--public-base-url", url, *self.public_key]

    def ready(self):
        """lib-b v1.0.0 merged and signed"""
        archive = self.pack()
        self.passes(*self.merge())
        self.passes(*self.sign())
        return self.key(archive)

    def another_pair(self):
        """What another writer publishes: lib-a and lib-z, signed."""
        path = self.tmp / "another" / "index.json"
        path.parent.mkdir()
        index = json.loads((self.first / INDEX).read_text())
        index["dependency_indexes"]["lib-z"] = index["dependency_indexes"]["lib-a"]
        path.write_bytes(channel_index.serialize(index))
        sign_file(self.keys, path)
        return path.read_text(), pathlib.Path(str(path) + ".cosign.bundle").read_text()

    def put_signed(self, data):
        (self.objects / INDEX).write_bytes(data)
        sign_file(self.keys, self.objects / INDEX)

    def faults(self, *faults):
        (self.store / "faults").write_text(json.dumps(faults))

    def bucket(self):
        return {str(path.relative_to(self.objects)): path.read_bytes()
                for path in self.objects.rglob("*") if path.is_file()}

    def writes(self):
        calls = [json.loads(line) for line in (self.store / "log").read_text().splitlines()]
        return [call[1:] for call in calls if call[0] == "put-object"]

    def merged(self, work=None):
        return json.loads(((work or self.work) / "dist" / INDEX).read_text())["dependency_indexes"]

    def key(self, archive, pack_id="lib-b", release="v1.0.0"):
        return "%s/%s/%s/%s-%s-%s.tar.zst" % (CHANNEL, pack_id, release, pack_id, release,
                                              hashlib.sha256(archive.read_bytes()).hexdigest()[:12])

    def live(self):
        return json.loads((self.objects / INDEX).read_text())["dependency_indexes"]

    def is_published(self):
        for key in (INDEX, BUNDLE):
            self.assertEqual((self.objects / key).read_bytes(), (self.work / "dist" / key).read_bytes())

    def server(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PublicServer)
        server.objects, server.cache = self.objects, {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, "http://127.0.0.1:%d" % server.server_address[1]

    # ---- merge

    def test_merge_adds_and_keeps(self):
        archive = self.pack()
        before = self.bucket()
        self.passes(*self.merge())
        merged = self.merged()
        self.assertEqual(merged["lib-a"], json.loads((self.first / INDEX).read_text())["dependency_indexes"]["lib-a"])
        self.assertEqual(merged["lib-b"], {"latest": "v1.0.0", "versions": {"v1.0.0": {
            "key": self.key(archive), "key_immutable": self.key(archive),
            "language_version": "3", "pack_version": "0.9.0",
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "size": archive.stat().st_size,
            "symbol_count": 7, "source_package": "b"}}})
        self.passes("check", "--work", self.work)
        self.assertEqual(self.bucket(), before)

    def test_merge_without_packs_gives_the_live_index(self):
        self.passes(*self.merge())
        self.assertEqual((self.work / "dist" / INDEX).read_bytes(), (self.first / INDEX).read_bytes())
        self.assertIn("nothing to sign", self.passes(*self.sign()))
        self.assertIn("nothing to publish", self.passes(*self.publish("--confirm-live")))
        self.assertEqual(self.writes(), [])

    def test_older_release_does_not_become_latest(self):
        for release in ("v0.9.0", "v1.0.0-rc.1"):
            self.pack("lib-a", release)
        self.passes(*self.merge())
        self.assertEqual(self.merged()["lib-a"]["latest"], "v1.0.0")
        self.pack("lib-a", "v1.10.0")
        self.pack("lib-a", "v1.9.0")
        self.passes(*self.merge(work=self.tmp / "second"))
        self.work = self.tmp / "second"
        self.assertEqual(self.merged()["lib-a"]["latest"], "v1.10.0")

    def test_merge_keeps_what_it_does_not_know(self):
        index = json.loads((self.first / INDEX).read_text())
        index["yanked"] = {"lib-a": ["v0.1.0"]}
        index["dependency_indexes"]["lib-a"]["note"] = "kept"
        self.put_signed(channel_index.serialize(index))
        self.pack("lib-a", "v2.0.0")
        self.passes(*self.merge())
        path = self.work / "dist" / INDEX
        merged = json.loads(path.read_text())
        self.assertEqual(merged["yanked"], index["yanked"])
        self.assertEqual(merged["dependency_indexes"]["lib-a"]["note"], "kept")
        for lose in (lambda found: found.pop("yanked"), lambda found: found["dependency_indexes"]["lib-a"].pop("note")):
            changed = json.loads(json.dumps(merged))
            lose(changed)
            path.write_text(json.dumps(changed))
            self.refuses("lost or changed something the live index has besides", "check", "--work", self.work)

    def test_published_release_does_not_change_by_itself(self):
        self.ready()
        self.passes(*self.publish("--confirm-live"))
        self.assertIn("already listed: lib-b v1.0.0", self.passes(*self.merge(work=self.tmp / "same")))
        self.pack(content=b"PAR1 other", pack_version="0.10.0")
        self.refuses("does not change by itself.*--replace lib-b@v1.0.0", *self.merge(work=self.tmp / "other"))

    # ---- replace

    def published(self):
        """lib-b v1.0.0 and v1.1.0 are live, both of pack_version 0.9.0."""
        self.pack(release="v1.1.0", content=b"PAR1 of v1.1.0")
        key = self.ready()
        self.passes(*self.publish("--confirm-live"))
        return key

    def test_replace(self):
        old_key = self.published()
        before, old = self.bucket(), self.live()
        archive = self.pack(content=b"PAR1 better", pack_version="0.10.0")
        new_key = self.key(archive)
        old_hash = old["lib-b"]["versions"]["v1.0.0"]["sha256"]
        new_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
        work, said = self.tmp / "replace", "replaced: lib-b@v1.0.0, sha256 %s by %s" % (old_hash, new_hash)
        self.assertIn(said, self.passes(*self.merge("--replace", "lib-b@v1.0.0", work=work)))
        self.assertIn(said, self.passes("check", "--work", work))
        self.passes(*self.sign(work=work))
        self.assertIn(said, self.passes(*self.publish(work=work)))
        self.assertIn(said, self.passes(*self.publish("--confirm-live", work=work)))

        # Only the named release is another one, and latest is still right.
        new = self.live()
        entry = new["lib-b"]["versions"]["v1.0.0"]
        self.assertEqual((entry["key"], entry["key_immutable"], entry["sha256"], entry["pack_version"]),
                         (new_key, new_key, new_hash, "0.10.0"))
        self.assertEqual(new["lib-b"]["latest"], "v1.1.0")
        new["lib-b"]["versions"]["v1.0.0"] = old["lib-b"]["versions"]["v1.0.0"]
        self.assertEqual(new, old)
        # The old archive stays, for clients that have the old index.
        after = self.bucket()
        self.assertNotEqual(new_key, old_key)
        self.assertEqual({key: after[key] for key in before if key not in (INDEX, BUNDLE)},
                         {key: data for key, data in before.items() if key not in (INDEX, BUNDLE)})
        self.assertEqual(after[new_key], archive.read_bytes())
        self.work = work
        self.passes(*self.verify(self.server()[1]))

    def test_replace_is_refused(self):
        self.published()

        def refused(message, name):
            self.refuses(message, *self.merge("--replace", name, work=self.tmp / "replace"))
            self.assertFalse((self.tmp / "replace").exists())

        for name in ("lib-b", "lib-b@", "lib-*@v1.0.0", "lib-b@*"):
            refused("takes one release as ID@RELEASE", name)
        refused("has the same sha256", "lib-b@v1.0.0")
        refused("is not published", "lib-b@v3.0.0")
        refused("there is no such pack in", "lib-a@v1.0.0")
        for version in ("0.9.0", "0.8.12", "0.9.0-rc.1"):
            self.pack(content=b"PAR1 better", pack_version=version)
            refused("the pack_version %s, which is not higher than the published 0.9.0" % re.escape(version),
                    "lib-b@v1.0.0")

    def test_replace_changes_nothing_but_the_named_release(self):
        self.published()
        self.pack(content=b"PAR1 better", pack_version="0.10.0")
        self.pack(release="v1.1.0", content=b"PAR1 better too", pack_version="0.10.0")
        self.refuses("lib-b v1.1.0 is published with the sha256",
                     *self.merge("--replace", "lib-b@v1.0.0", work=self.tmp / "one"))
        work = self.tmp / "both"
        self.passes(*self.merge("--replace", "lib-b@v1.0.0", "--replace", "lib-b@v1.1.0", work=work))
        # The work folder says which ones, and check holds it to that.
        good = json.loads((work / "state.json").read_text())
        self.assertEqual(good["replaced"], {"lib-b@v1.0.0": "0.9.0", "lib-b@v1.1.0": "0.9.0"})
        for message, replaced in (
            ("lost or changed lib-b v1.1.0,", {"lib-b@v1.0.0": "0.9.0"}),
            ("still has the old lib-a v1.0.0", dict(good["replaced"], **{"lib-a@v1.0.0": "0.1"})),
            ("0.10.0, which is not higher than the 0.11.0", {"lib-b@v1.0.0": "0.11.0", "lib-b@v1.1.0": "0.9.0"}),
        ):
            (work / "state.json").write_text(json.dumps(dict(good, replaced=replaced)))
            self.refuses(message, "check", "--work", work)

    def test_replace_an_entry_without_pack_version(self):
        key = self.published()
        index = json.loads((self.objects / INDEX).read_text())
        entry = index["dependency_indexes"]["lib-b"]["versions"]["v1.0.0"]
        for field in ("pack_version", "key_immutable"):
            del entry[field]
        entry["key"], entry["note"] = CHANNEL + "/lib-b/v1.0.0/lib-b-v1.0.0.tar.zst", "kept"
        (self.objects / key).rename(self.objects / entry["key"])
        self.put_signed(channel_index.serialize(index))
        args = self.merge("--replace", "lib-b@v1.0.0", work=self.tmp / "replace")
        self.pack(content=b"PAR1 better", pack_version="0.9.0")
        self.refuses("not higher than the published 0.9.0", *args)
        self.pack(content=b"PAR1 better", pack_version="0.10.0")
        good = (self.objects / entry["key"]).read_bytes()
        (self.objects / entry["key"]).write_bytes(good + b"more")
        self.refuses("is missing or has other bytes", *args)
        (self.objects / entry["key"]).unlink()
        self.refuses("is missing or has other bytes", *args)
        (self.objects / entry["key"]).write_bytes(good)
        self.passes(*args)
        self.assertEqual(self.merged(self.tmp / "replace")["lib-b"]["versions"]["v1.0.0"]["note"], "kept")

    def test_absent_index_needs_bootstrap(self):
        self.pack()
        shutil.rmtree(str(self.objects / CHANNEL))
        self.refuses("does not exist.*--bootstrap", *self.merge())
        self.passes(*self.merge("--bootstrap"))
        self.passes(*self.sign())
        self.passes(*self.publish("--confirm-live"))
        self.is_published()
        self.assertEqual([write[2] for write in self.writes()], ["*"] * 4)

    def test_bootstrap_is_refused(self):
        self.refuses("exists, so --bootstrap is refused", *self.merge("--bootstrap"))
        (self.objects / INDEX).unlink()
        self.refuses("its bundle is still there", *self.merge("--bootstrap"))
        (self.objects / BUNDLE).unlink()
        self.refuses("does not start empty", *self.merge("--bootstrap"))
        wrong = self.merge("--bootstrap")
        wrong[wrong.index("demo-bucket")] = "wrong-bucket"
        self.refuses("NoSuchBucket", *wrong)
        self.assertFalse(self.work.exists())

    def test_two_bootstraps_at_once(self):
        shutil.rmtree(str(self.objects / CHANNEL))
        self.pack()
        self.passes(*self.merge("--bootstrap"))
        self.passes(*self.sign())
        index, bundle = self.another_pair()
        self.faults({"on": "put-object", "key": INDEX, "others_write": {INDEX: index, BUNDLE: bundle}})
        self.refuses("another writer published", *self.publish("--confirm-live"))
        self.assertEqual((self.objects / INDEX).read_text(), index)

    def test_live_index_is_not_trusted(self):
        def refused(message, *more):
            self.refuses(message, *self.merge(*more))
            self.assertFalse(self.work.exists())

        self.faults({"on": "get-object", "key": INDEX, "fail": "AccessDenied"})
        refused("AccessDenied")
        good = (self.objects / INDEX).read_bytes()
        (self.objects / INDEX).write_bytes(good + b"\n")
        refused("signature of .* does not hold")
        (self.objects / INDEX).write_bytes(b"")
        refused("is empty")
        (self.objects / INDEX).write_bytes(good)
        (self.objects / BUNDLE).write_text('{"base64Signature": "AAAA"}')
        refused("the bundle is of type None")
        (self.objects / BUNDLE).unlink()
        refused("has no bundle")
        self.put_signed(b'{"dependency_indexes": {}}')
        refused("lists no packs")
        self.put_signed(good.replace(b'"size": 1', b'"size": "1"'))
        refused("size must be a whole number")
        self.put_signed(good.replace(b'"size": 1', b'"size": 1, "key_immutable": 1'))
        refused("key_immutable must be a string")
        self.put_signed(good.replace(b'"size": 1', b'"size": 2, "size": 1'))
        refused("same key twice")
        self.put_signed(good.replace(b'"language_version": "3"', b'"language_version": "\\ud800"'))
        refused("surrogates not allowed")
        self.put_signed(good)
        self.faults({"on": "get-object", "key": INDEX, "no_etag": True})
        refused("gives no ETag")
        self.put_signed(good)
        self.public_key[1] = self.keys / "other" / "cosign.pub"
        refused("signature of .* does not hold")

    def test_region(self):
        self.passes(*self.merge())
        self.assertEqual((self.store / "region").read_text(), "auto")
        self.env["AWS_REGION"] = "eu-west-1"
        self.passes(*self.merge(work=self.tmp / "second"))
        self.assertEqual((self.store / "region").read_text(), "eu-west-1")

    def test_work_folder_is_not_reused(self):
        self.passes(*self.merge())
        self.refuses("is not empty", *self.merge())

    def test_public_read_goes_past_the_cache(self):
        self.pack()
        server, url = self.server()
        server.cache[INDEX] = b"an old index"
        args = self.merge("--public-base-url", url)
        del args[args.index("--bucket"):args.index("--bucket") + 4]
        self.passes(*args)
        self.passes(*self.sign())
        self.assertIn("--confirm-live will refuse", self.passes(*self.publish()))
        self.refuses("did not read the live index from this bucket", *self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [])

    def test_bad_packs(self):
        name = "lib-b-v1.0.0"
        manifest = json.dumps({"dependency_index_id": "lib-b", "dependency_index_release": "v1.0.0",
                               "language_version": "3", "pack_version": "1", "symbol_count": 7}).encode()
        for message, options in (
            ("the root folder is 'lib-c-v1.0.0'", {"root": "lib-c-v1.0.0"}),
            ("the root folder is 'lib-b-v1.0.01'", {"root": "lib-b-v1.0.01"}),
            ("not inside the one root folder", {"members": {name + "/MANIFEST.json": manifest, "b/A.parquet": b""}}),
            ("not inside the one root folder", {"members": {name + "/../A.parquet": b""}}),
            ("not inside the one root folder", {"members": {"/" + name + "/A.parquet": b"", name + "/B": b""}}),
            ("neither a file nor a folder", {"members": {name + "/MANIFEST.json": None}}),
            ("macOS metadata", {"members": {name + "/._A.parquet": b""}}),
            ("makes readers take the pack for another format",
             {"members": {name + "/MANIFEST.json": manifest, name + "/A.parquet": b"", name + "/index.json": b"{}"}}),
            ("no MANIFEST.json", {"members": {name + "/A.parquet": b""}}),
            ("no .parquet", {"members": {name + "/MANIFEST.json": manifest}}),
            ("no MANIFEST.json", {"members": {}}),
            ("the root folder is", {"dependency_index_release": "v2.0.0"}),
            ("dependency_index_id in MANIFEST.json must be", {"dependency_index_id": "../b"}),
            ("language_version in MANIFEST.json must be", {"language_version": None}),
            ("surrogates not allowed", {"language_version": "\ud800"}),
            ("pack_version in MANIFEST.json must be", {"root": name, "pack_version": None}),
            ("symbol_count in MANIFEST.json must be", {"symbol_count": 0}),
        ):
            with self.subTest(message=message, options=options):
                self.pack(**options)
                self.refuses(re.escape(message), *self.merge())
                self.assertFalse(self.work.exists())

    def test_damaged_pack_files(self):
        archive = self.pack(content=os.urandom(5000))
        sidecar = pathlib.Path(str(archive) + ".sha256")
        good = archive.read_bytes()
        archive.write_bytes(good[:-900])
        self.refuses("not a readable|cannot unpack", *self.merge())
        archive.write_bytes(good)
        sidecar.write_text("0" * 64 + "\n")
        self.refuses("does not hold the sha256", *self.merge())
        sidecar.unlink()
        self.refuses("sha256 is missing", *self.merge())
        archive.unlink()
        sidecar.write_text("")
        self.refuses("has no archive beside it", *self.merge())
        sidecar.unlink()
        self.pack()
        self.pack(folder=self.packs / "deeper")
        self.refuses("are both lib-b v1.0.0", *self.merge())

    def old_entry(self, archive, **fields):
        """Makes archive the live lib-b v1.0.0, in an entry like those from before pack_version."""
        index = json.loads((self.first / INDEX).read_text())
        data = archive.read_bytes()
        entry = {"key": CHANNEL + "/lib-b/v1.0.0/lib-b-v1.0.0.tar.zst", "language_version": "3",
                 "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        entry.update(fields)
        index["dependency_indexes"]["lib-b"] = {"latest": "v1.0.0", "versions": {"v1.0.0": entry}}
        path = self.objects / entry.get("key_immutable", entry["key"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.put_signed(channel_index.serialize(index))

    def test_replace_a_pack_that_breaks_todays_rules(self):
        root = "lib-b-v1.0.0-0.9.0"
        manifest = b'{"pack_version": "0.9.0", "dependency_index_id": 1, "same": 1, "same": 2}'
        for number, extra in enumerate(({root + "/index.json": b"{}"}, {root + "/._A.parquet": b""},
                                        {"._" + root: b""}, {root + "/link": None}, {})):
            with self.subTest(extra=extra):
                self.old_entry(self.pack(members=dict(extra, **{root + "/MANIFEST.json": manifest})))
                self.pack(content=b"PAR1 better", pack_version="0.9.0")
                args = self.merge("--replace", "lib-b@v1.0.0", work=self.tmp / ("replace%d" % number))
                self.refuses("not higher than the published 0.9.0", *args)
                self.pack(content=b"PAR1 better", pack_version="0.10.0")
                self.passes(*args)

    def test_replace_needs_a_pack_version_to_compare(self):
        for members in ({"lib-b-v1.0.0/MANIFEST.json": b"{}"}, {"lib-b-v1.0.0/MANIFEST.json": b"[]"},
                        {"lib-b-v1.0.0/MANIFEST.json": b'{"pack_version": 1}'}, {"lib-b-v1.0.0/A.parquet": b""}):
            with self.subTest(members=members):
                self.old_entry(self.pack(members=members))
                self.pack(content=b"PAR1 better", pack_version="0.10.0")
                self.refuses("neither the index nor the live archive of lib-b@v1.0.0 has a pack_version",
                             *self.merge("--replace", "lib-b@v1.0.0"))
                self.assertFalse(self.work.exists())

    def test_replace_reads_the_archive_clients_get(self):
        key = CHANNEL + "/lib-b/v1.0.0/lib-b-v1.0.0.tar.zst"
        self.old_entry(self.pack(), key_immutable=CHANNEL + "/lib-b/v1.0.0/immutable.tar.zst")
        (self.objects / key).write_bytes(b"an older archive")
        self.pack(content=b"PAR1 better", pack_version="0.10.0")
        self.passes(*self.merge("--replace", "lib-b@v1.0.0"))

    def test_replace_never_gets_the_key_of_the_old_archive(self):
        old = self.pack().rename(self.tmp / "old")
        key = self.key(self.pack(content=b"PAR1 better", pack_version="0.10.0"))
        # As if both sha256 started with the same 12 digits.
        for fields in ({"key": key}, {"key_immutable": key}):
            with self.subTest(fields=fields):
                self.old_entry(old, **fields)
                self.refuses("would get the key of the published one", *self.merge("--replace", "lib-b@v1.0.0"))
                self.assertFalse(self.work.exists())

    # ---- check

    def test_check_finds_changes_in_the_work_folder(self):
        self.pack()
        self.passes(*self.merge())
        index = self.work / "dist" / INDEX
        archive = self.work / "dist" / self.merged()["lib-b"]["versions"]["v1.0.0"]["key"]
        good, bytes_ = json.loads(index.read_text()), archive.read_bytes()

        def refused(message, change):
            changed = json.loads(json.dumps(good))
            change(changed["dependency_indexes"])
            index.write_text(json.dumps(changed))
            self.refuses(message, "check", "--work", self.work)
            index.write_text(json.dumps(good))

        refused("lost or changed lib-a v1.0.0", lambda packs: packs.pop("lib-a"))
        refused("lost or changed lib-a v1.0.0", lambda packs: packs["lib-a"]["versions"]["v1.0.0"].update(size=2))
        refused("the size 1, but its archive has", lambda packs: packs["lib-b"]["versions"]["v1.0.0"].update(size=1))
        refused("lists lib-b v1.0.0, but .* is missing",
                lambda packs: packs["lib-b"]["versions"]["v1.0.0"].update(sha256="x"))
        refused("the key 'x', but", lambda packs: packs["lib-b"]["versions"]["v1.0.0"].update(key="x"))
        refused("latest of lib-b is 'v0'", lambda packs: packs["lib-b"].update(latest="v0"))
        refused("clients refuse", lambda packs: packs["lib-b"]["versions"]["v1.0.0"].pop("language_version"))
        refused("is not in the merged index", lambda packs: packs.pop("lib-b"))
        shutil.copyfile(str(self.pack(content=b"PAR1 other")), str(archive))
        self.refuses("the key .* but its archive has", "check", "--work", self.work)
        archive.unlink()
        self.refuses("is missing", "check", "--work", self.work)
        archive.write_bytes(bytes_)
        self.passes("check", "--work", self.work)

    # ---- sign

    def test_sign_with_a_key_file(self):
        self.pack()
        self.passes(*self.merge())
        self.passes("sign", "--work", self.work, *self.public_key, "--key-file", self.keys / "cosign.key")

    def test_bad_signature_is_not_kept(self):
        self.pack()
        self.passes(*self.merge())
        self.env["SIGNING_KEY"] = (self.keys / "other" / "cosign.key").read_text()
        self.refuses("does not hold and was not kept", *self.sign())
        self.env["COSIGN_PASSWORD"] = "wrong"
        self.refuses("cosign could not sign", *self.sign())
        del self.env["COSIGN_PASSWORD"]
        self.refuses("COSIGN_PASSWORD is not set", *self.sign())
        self.assertEqual([path.name for path in (self.work / "dist" / CHANNEL).glob("*bundle")], [])
        self.refuses("is not signed", *self.publish("--confirm-live"))

    def test_another_key_pair_is_refused(self):
        good = list(self.public_key)
        for bootstrap in ([], ["--bootstrap"]):
            with self.subTest(bootstrap=bootstrap):
                self.pack()
                self.passes(*self.merge(*bootstrap))
                self.public_key[1] = self.keys / "other" / "cosign.pub"
                key = self.env["SIGNING_KEY"]
                self.env["SIGNING_KEY"] = (self.keys / "other" / "cosign.key").read_text()
                self.refuses("not the file merge checked the channel with", *self.sign())
                self.env["SIGNING_KEY"], self.public_key = key, list(good)
                self.passes(*self.sign())
                self.public_key[1] = self.keys / "other" / "cosign.pub"
                self.refuses("not the file merge checked the channel with", *self.publish("--confirm-live"))
                self.assertEqual(self.writes(), [])
                self.public_key = list(good)
                shutil.rmtree(str(self.work))
                shutil.rmtree(str(self.objects / CHANNEL), ignore_errors=True)

    def test_changed_base_is_noticed(self):
        self.ready()
        for path in (self.work / "base" / "index.json", self.work / "dist" / INDEX):
            path.write_text(path.read_text().replace("a" * 64, "b" * 64))
        self.passes("check", "--work", self.work)
        self.refuses("no longer the signed live index", *self.sign())
        # As if it had been changed before it was signed.
        sign_file(self.keys, self.work / "dist" / INDEX)
        self.refuses("no longer the signed live index", *self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [])

    def test_secrets_of_a_failing_cosign_are_hidden(self):
        self.pack()
        self.passes(*self.merge())
        self.program("cosign", "#!/bin/sh\n[ $1 = version ] && echo 'GitVersion: v3.0.0' && exit\n"
                               "[ $1 = verify-blob ] && exit\n"
                               "echo \"$SIGNING_KEY $COSIGN_PASSWORD\" >&2\nexit 1\n")
        self.assertIn("[secret]", self.refuses("could not sign", *self.sign()))

    # ---- publish

    def test_dry_run_writes_nothing(self):
        archive = self.ready()
        before = self.bucket()
        (self.store / "log").write_text("")
        plan = self.passes(*self.publish())
        for key in (INDEX, BUNDLE, archive):
            self.assertIn(key, plan)
        self.assertEqual((self.store / "log").read_text(), "")
        self.assertEqual(self.bucket(), before)

    def test_publish_order_and_conditions(self):
        archive = self.ready()
        tags = ['"%s"' % hashlib.md5((self.objects / key).read_bytes()).hexdigest() for key in (INDEX, BUNDLE)]
        self.passes(*self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [[archive, None, "*"], [archive + ".sha256", None, "*"],
                                         [INDEX, tags[0], None], [BUNDLE, tags[1], None]])
        self.is_published()
        self.assertEqual(self.bucket()[archive + ".sha256"].decode(),
                         hashlib.sha256(self.bucket()[archive]).hexdigest() + "\n")
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_changed_index_is_not_published(self):
        self.ready()
        with open(str(self.work / "dist" / INDEX), "a") as index:
            index.write("\n")
        self.refuses("signature of the merged index does not hold", *self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [])

    def test_aws_without_conditional_writes(self):
        self.ready()
        self.env["FAKE_SKELETON"] = '{"Bucket": "", "IfNoneMatch": ""}'
        self.refuses("nothing was written, so install a newer aws", *self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [])

    def test_recovery_from_the_help(self):
        # The work folder is gone after a publish that died before its bundle.
        load, get_bundle, check, sign, check_new, put, put_first = recovery_commands()
        no_tlog = re.search(r"--no-tlog, add (\S+) to every\s+cosign verify-blob, and (\S+ \S+) to\s+cosign sign-blob",
                            channel_index.__doc__).groups()
        for bundle in ("old", "absent"):
            with self.subTest(bundle=bundle):
                for folder in ("work", "recovery", "store/objects"):
                    shutil.rmtree(str(self.tmp / folder), ignore_errors=True)
                shutil.copytree(str(self.first), str(self.objects))
                self.ready()
                self.faults(*[{"on": "put-object", "key": BUNDLE, "fail": "InternalError"}] * 3)
                self.refuses("only half of the pair was written", *self.publish("--confirm-live"))
                shutil.rmtree(str(self.work))
                if bundle == "absent":
                    (self.objects / BUNDLE).unlink()
                self.refuses("follow Recovery", *self.merge())

                self.faults()
                (self.tmp / "recovery").mkdir()
                # cosign with the options the help gives for a channel without a log.
                self.program("cosign", '#!/bin/sh\ncase $1 in\nverify-blob) set -- "$@" %s;;\nsign-blob) set -- "$@" '
                                       '%s;;\nesac\nexec %s "$@"\n' % (no_tlog + (shutil.which("cosign"),)))
                env = dict(self.env, BUCKET="demo-bucket", ENDPOINT="https://storage.invalid", CHANNEL=CHANNEL,
                           PUB=str(self.keys / "cosign.pub"), KEY=self.env["SIGNING_KEY"])

                def shell(*commands):
                    return subprocess.run(["/bin/sh", "-c", "\n".join(commands)], env=env, stdin=subprocess.DEVNULL,
                                          cwd=str(self.tmp / "recovery"), stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT).returncode

                self.assertNotEqual(shell(load, get_bundle, check), 0)
                write = put if bundle == "old" else put_first
                self.assertEqual(shell("set -e", get_bundle + " || true", sign, check_new, write), 0)
                self.assertEqual(shell(load, get_bundle, check), 0)
                # Once more, as after a lost answer: refused, and nothing changes.
                before = self.bucket()
                stale = "ETAG='\"%s\"'" % hashlib.md5((self.first / BUNDLE).read_bytes()).hexdigest()
                self.assertNotEqual(shell(stale, write), 0)
                self.assertEqual(self.bucket(), before)
                (self.bin / "cosign").unlink()
                self.assertIn("already listed: lib-b v1.0.0", self.passes(*self.merge()))

    def test_other_bucket_is_refused(self):
        self.ready()
        args = self.publish("--confirm-live")
        args[args.index("https://storage.invalid")] = "https://elsewhere.invalid"
        self.refuses("did not read the live index from this bucket", *args)

    def test_writer_between_merge_and_publish(self):
        self.ready()
        index, bundle = self.another_pair()
        (self.objects / INDEX).write_text(index)
        self.refuses(r"do not belong together \(yet\)", *self.publish("--confirm-live"))
        (self.objects / BUNDLE).write_text(bundle)
        self.refuses("another writer published since merge ran", *self.publish("--confirm-live"))
        self.assertEqual(self.writes(), [])
        self.assertEqual((self.objects / INDEX).read_text(), index)

    def test_writer_just_before_the_index_is_written(self):
        self.ready()
        index, bundle = self.another_pair()
        self.faults({"on": "put-object", "key": INDEX, "others_write": {INDEX: index, BUNDLE: bundle}})
        output = self.refuses("another writer published since merge ran", *self.publish("--confirm-live"))
        self.assertIn("harmless while no index lists them", output)
        self.assertEqual((self.objects / INDEX).read_text(), index)
        self.assertEqual((self.objects / BUNDLE).read_text(), bundle)
        # What the message says to do works.
        self.passes(*self.merge(work=self.tmp / "again"))
        self.passes(*self.sign(work=self.tmp / "again"))
        self.assertIn("already there", self.passes(*self.publish("--confirm-live", work=self.tmp / "again")))
        self.assertEqual(sorted(json.loads((self.objects / INDEX).read_text())["dependency_indexes"]),
                         ["lib-a", "lib-b", "lib-z"])

    def test_mismatched_pair_is_named_and_repaired(self):
        # Another writer gets in between this run's index and its bundle.
        for others in ({BUNDLE: 1}, {INDEX: 0}, {INDEX: None}):
            with self.subTest(others=others):
                for folder in ("work", "another", "store/objects"):
                    shutil.rmtree(str(self.tmp / folder), ignore_errors=True)
                shutil.copytree(str(self.first), str(self.objects))
                self.ready()
                pair = self.another_pair()
                others = {key: None if which is None else pair[which] for key, which in others.items()}
                self.faults({"on": "put-object", "key": BUNDLE, "others_write": others})
                output = self.refuses("do not belong together, and clients refuse", *self.publish("--confirm-live"))
                for key, text in others.items():
                    if text is None:
                        self.assertFalse((self.objects / key).exists())
                    else:
                        self.assertEqual((self.objects / key).read_text(), text)
                command = re.search(r"^  (aws s3api put-object .*)$", output, re.M).group(1)
                subprocess.run(command, shell=True, env=self.env, check=True, stdout=subprocess.PIPE)
                self.passes(*self.publish("--confirm-live"))
                self.is_published()

    def test_lost_answers(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": key, "lose_answer": code} for key, code in (
            (".tar.zst", "PreconditionFailed"), (".sha256", "timeout"),
            (INDEX, "PreconditionFailed"), (BUNDLE, "timeout"))])
        self.passes(*self.publish("--confirm-live"))
        self.is_published()
        self.assertEqual(len(self.writes()), 4)

    def test_lost_answer_on_the_last_attempt(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": BUNDLE, "fail": "InternalError"}] * 2,
                    {"on": "put-object", "key": BUNDLE, "lose_answer": "timeout"})
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_conflict_that_passes(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": key, "fail": "ConditionalRequestConflict"}
                      for key in (".tar.zst", INDEX, BUNDLE)])
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_nothing_written(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": INDEX, "fail": "InternalError"}] * 3)
        self.refuses("neither the index nor its bundle was written", *self.publish("--confirm-live"))
        self.assertEqual((self.objects / INDEX).read_bytes(), (self.first / INDEX).read_bytes())
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_half_a_pair_is_named_and_finished(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": BUNDLE, "fail": "InternalError"}] * 3)
        self.refuses("only half of the pair was written", *self.publish("--confirm-live"))
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_unreadable_after_a_write(self):
        self.ready()
        self.faults({"on": "put-object", "key": INDEX, "lose_answer": "timeout",
                     "then": [{"on": "get-object", "key": INDEX, "fail": "InternalError"}] * 3})
        self.refuses("not known whether the index or its bundle was written", *self.publish("--confirm-live"))
        self.passes(*self.publish("--confirm-live"))
        self.is_published()

    def test_archive_with_other_bytes(self):
        key = self.ready()
        (self.objects / key).parent.mkdir(parents=True)
        (self.objects / key).write_text("other bytes")
        self.refuses("exists with other bytes .* was not overwritten", *self.publish("--confirm-live"))
        self.assertEqual((self.objects / key).read_text(), "other bytes")
        self.assertEqual((self.objects / INDEX).read_bytes(), (self.first / INDEX).read_bytes())

    def test_archive_that_is_already_there(self):
        key = self.ready()
        (self.objects / key).parent.mkdir(parents=True)
        shutil.copyfile(str(self.work / "dist" / key), str(self.objects / key))
        self.assertIn("already there: " + key, self.passes(*self.publish("--confirm-live")))
        self.is_published()

    def test_archive_that_cannot_be_written(self):
        self.ready()
        self.faults(*[{"on": "put-object", "key": ".sha256", "fail": "AccessDenied"}] * 3)
        output = self.refuses("is not uploaded after 3 attempts", *self.publish("--confirm-live"))
        self.assertRegex(output, r"In the bucket from this run.*lib-b-v1\.0\.0-[0-9a-f]{12}\.tar\.zst")
        self.assertIn("[secret]", output)
        self.assertEqual((self.objects / INDEX).read_bytes(), (self.first / INDEX).read_bytes())

    # ---- verify

    def test_verify(self):
        key = self.ready()
        server, url = self.server()
        self.refuses("the public index lacks lib-b v1.0.0.*unless a cache ignores the query string", *self.verify(url))
        self.passes(*self.publish("--confirm-live"))
        self.passes(*self.verify(url))

        good = (self.objects / key).read_bytes()
        (self.objects / key).write_bytes(good + b"more")
        self.refuses("has other bytes at the public URL", *self.verify(url))
        (self.objects / key).unlink()
        self.refuses("is missing at the public URL", *self.verify(url))
        (self.objects / key).write_bytes(good)

        self.pack("lib-c")
        later = self.tmp / "later"
        self.passes(*self.merge(work=later))
        self.passes(*self.sign(work=later))
        self.passes(*self.publish("--confirm-live", work=later))
        self.assertIn("a later publish is live", self.passes(*self.verify(url)))

        (self.objects / BUNDLE).write_bytes((self.first / BUNDLE).read_bytes())
        self.refuses("do not belong together", *self.verify(url))
        (self.objects / BUNDLE).unlink()
        self.refuses("cosign.bundle is not at the public URL", *self.verify(url))
        server.objects = self.tmp / "nowhere"
        self.refuses("index.json is not at the public URL", *self.verify(url))


    def test_verify_sees_what_clients_see(self):
        self.ready()
        self.passes(*self.publish("--confirm-live"))
        server, url = self.server()
        server.cache[INDEX] = (self.first / INDEX).read_bytes()
        self.assertIn("verified:", self.refuses("clients refuse the channel until then", *self.verify(url), code=3))
        server.cache[BUNDLE] = (self.first / BUNDLE).read_bytes()
        self.refuses("Clients accept that pair, but do not see this publish yet", *self.verify(url), code=3)
        del server.cache[INDEX]
        self.refuses("clients refuse the channel until then", *self.verify(url), code=3)
        server.cache.clear()
        self.passes(*self.verify(url))

    def test_verify_with_another_key_does_not_blame_the_channel(self):
        self.ready()
        self.public_key[1] = self.keys / "other" / "cosign.pub"
        # Nothing listens there: the key is compared before anything is downloaded.
        output = self.refuses("not the file merge checked the channel with", *self.verify("http://127.0.0.1:1"))
        self.assertNotIn("Recovery", output)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    if result.skipped:
        print("%d of %d tests were SKIPPED, not installed: %s"
              % (len(result.skipped), result.testsRun, ", ".join(MISSING)))
    # In CI a skipped test must not look like a passed one.
    sys.exit(not result.wasSuccessful() or bool(result.skipped and os.environ.get("CI")))

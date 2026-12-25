"""What the tests of the channel tools share: a copy of the tools with a channels.json
of its own, a public address and an API on localhost, and a cosign that only looks
at a hash. test_signed_index.py has the real one."""

import base64
import hashlib
import http.server
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest

PACKS = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKS))
import signed_index  # noqa: E402
from write_pack import write_pack  # noqa: E402

CHANNEL = "demo/dependency-indexes"
SIGNED = f"{CHANNEL}/index.signed.json"
SOURCE = {"repository_id": 7, "workflow": ".github/workflows/build.yml", "artifact": "demo-packs",
          "files": ["COMMIT"], "channel": CHANNEL, "prefixes": ["lib-"], "ids": []}
CHANNELS = {"demo": SOURCE, "second": {**SOURCE, "repository_id": 8, "artifact": "second-packs", "prefixes": [], "ids": ["demo-std", "aux.demo"]}}
ONE, TWO, THREE = "1" * 40, "2" * 40, "3" * 40
TIME, LATER = "2026-01-31T12:00:00Z", "2026-02-01T12:00:00Z"

COSIGN = f"""#!{sys.executable} -IS
import hashlib, json, os, sys
if any(name in os.environ for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "R2_SECRET_ACCESS_KEY")):
    sys.exit("cosign got a secret")
if sys.argv[1] == "version":
    sys.exit(print("GitVersion:    v3.9.9"))
if sys.argv[1] == "sign-blob":
    assert sys.argv[2:4] == ["--yes", "--bundle"] and len(sys.argv) == 6, sys.argv
    bundle = {{"mediaType": {signed_index.BUNDLE_TYPE!r}, "issuer": {signed_index.ISSUER!r},
              "identity": os.environ.get("FAKE_IDENTITY", {signed_index.IDENTITY!r}),
              "sha256": hashlib.sha256(open(sys.argv[5], "rb").read()).hexdigest(), "nonce": os.urandom(8).hex(),
              "verificationMaterial": {{"tlogEntries": [{{"logIndex": "4711"}}]}}}}
    sys.exit(json.dump(bundle, open(sys.argv[4], "w")))
assert sys.argv[1] == "verify-blob", sys.argv
options, data = dict(zip(sys.argv[2:-1:2], sys.argv[3:-1:2])), sys.argv[-1]
bundle = json.load(open(options.pop("--bundle")))
wanted = {{"--certificate-oidc-issuer": bundle["issuer"], "--certificate-identity": bundle["identity"]}}
if options != wanted:
    sys.exit("no matching CertificateIdentity found")
if hashlib.sha256(open(data, "rb").read()).hexdigest() != bundle["sha256"]:
    sys.exit("invalid signature")
"""


def sign(data, **changes):
    """index.signed.json, as the cosign above accepts it"""
    bundle = {"mediaType": signed_index.BUNDLE_TYPE, "issuer": signed_index.ISSUER, "identity": signed_index.IDENTITY,
              "sha256": hashlib.sha256(data).hexdigest(), **changes}
    return json.dumps({"index": base64.b64encode(data).decode(), "bundle": bundle}).encode()


def symbol(name="Box", **fields):
    return {"type": "symbol", "kind": "Class", "name": name, "filePath": "src/box", "startLine": 1, "endLine": 3,
            "fqn": name, **fields}


class Server(http.server.BaseHTTPRequestHandler):
    """Answers with what server.answers has for a path: bytes, an object for JSON, or a function."""

    def do_GET(self):
        path, _, query = self.path.partition("?")
        self.server.requests.append((self.path, dict(self.headers)))
        answer = self.server.answers.get(path.lstrip("/"))
        if callable(answer):
            answer = answer(query)
        status, headers, body = answer if isinstance(answer, tuple) else (404 if answer is None else 200, {}, answer)
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {**headers, "Content-Length": len(body)}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ToolCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)
        self.repository = self.tmp / "repository"
        shutil.copytree(PACKS, self.repository / "packs", ignore=shutil.ignore_patterns("test", "__pycache__"))
        (self.repository / "channels.json").write_text(json.dumps(CHANNELS))
        (self.tmp / "bin").mkdir()
        self.program("cosign", COSIGN)
        self.env = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "PYTHONDONTWRITEBYTECODE": "1",
                    "GH_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x", "R2_SECRET_ACCESS_KEY": "x"}
        self.server, self.url = self.serve()
        self.live = self.server.answers

    def program(self, name, text):
        (self.tmp / "bin" / name).write_text(text)
        (self.tmp / "bin" / name).chmod(0o755)

    def serve(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        server.answers, server.requests = {}, []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def run_tool(self, name, *args):
        # What reads the work of plan does it without the packages that plan needs.
        options = ["-S"] if name == "check_plan.py" else []
        done = subprocess.run([sys.executable, *options, self.repository / "packs" / name, *map(str, args)], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertNotIn("Traceback", done.stderr)
        return done

    def passes(self, *args):
        done = self.run_tool(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def refuses(self, message, *args):
        done = self.run_tool(*args)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertRegex(done.stderr, message)
        self.assertEqual(done.stderr.count("\n"), 1, "a message is one line")
        return done.stderr

    def list(self, kind, *lines, channel=CHANNEL):
        path = self.repository / kind / f"{channel}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# a comment\n\n" + "".join(f"{line}\n" for line in lines))

    def pack(self, pack_id="lib-a", release="v1.0.0", version="0.1.0", symbols=None, folder="packs", **extra):
        """Writes a good pack into a folder and returns its archive."""
        manifest = {"type": "manifest", "id": pack_id, "release": release, "language": "demo", "language_version": "3",
                    "producer_version": version, "corpus": "demo", "generator": "demo",
                    "built_at": "2026-01-02T03:04:05Z", "extra": extra}
        lines = "\n".join(map(json.dumps, [manifest, *(symbols or [symbol()])]))
        root = write_pack(io.BytesIO(lines.encode()), self.tmp / "written")
        (self.tmp / folder).mkdir(exist_ok=True)
        archive = self.tmp / folder / f"{root.name}.tar.zst"
        for suffix in ("", ".sha256"):
            shutil.copy(root.with_name(archive.name + suffix), f"{archive}{suffix}")
        return archive

    def damage(self, archive, change):
        """Packs an archive again after change(entries) on its list of (TarInfo, bytes)."""
        data = subprocess.run(["zstd", "-dcq", archive], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            entries = [(member, tar.extractfile(member).read() if member.isfile() else b"") for member in tar]
        change(entries)
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for member, content in entries:
                member.size = len(content)
                tar.addfile(member, io.BytesIO(content))
        self.archive(archive, packed.getvalue())

    def archive(self, path, tar):
        path.write_bytes(subprocess.run(["zstd", "-qc"], input=tar, capture_output=True, check=True).stdout)
        pathlib.Path(f"{path}.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")


class PlanCase(ToolCase):
    def setUp(self):
        super().setUp()
        self.out, self.checked = self.tmp / "out", self.tmp / "checked"

    def last_published(self, source):
        """The commit that fetch_build.py would hand on."""
        try:
            return json.loads(base64.b64decode(json.loads(self.live.get(SIGNED))["index"]))["sources"].get(source, "none")
        except (KeyError, TypeError):
            return "none"

    def plan(self, *more, commit=ONE, source="demo", folder="packs", issued_at=TIME, published=None):
        return ["channel_index.py", "plan", "--source", source, "--packs", self.tmp / folder, "--commit", commit,
                "--published", published or self.last_published(source), "--base-url", self.url, "--issued-at", issued_at,
                "--out", self.out, *more]

    def check(self, *more, commit=ONE, source="demo", folder="packs", published=None, index=None):
        return ["check_plan.py", "--source", source, "--index", index or self.out / "index.json",
                "--build", self.tmp / folder, "--commit", commit,
                "--published", published or self.last_published(source), "--run-id", 5,
                "--base-url", self.url, "--out", self.checked, *more]

    def only(self, args):
        """The arguments without those that name a build."""
        named = [args.index(name) for name in ("--packs", "--build", "--commit", "--published", "--run-id") if name in args]
        return [one for at, one in enumerate(args) if at not in named and at - 1 not in named]

    def planned(self, *more, **options):
        """What plan and check_plan.py print, as an object."""
        shutil.rmtree(self.out, ignore_errors=True)
        shutil.rmtree(self.checked, ignore_errors=True)
        outputs = dict(line.split("=") for line in self.passes(*self.plan(*more, **options)).splitlines())
        options = {name: value for name, value in options.items() if name != "issued_at"}
        checked = dict(line.split("=") for line in self.passes(*self.check(*more, **options)).splitlines())
        self.assertEqual(checked["changed"], outputs["changed"])
        if outputs["changed"] == "no":
            self.assertEqual([path.name for path in self.checked.iterdir()], ["summary.md"])
            return checked
        self.assertEqual((checked["channel"], checked["index_sha256"]), (CHANNEL, outputs["index_sha256"]))
        self.assertEqual(sorted(path.name for path in self.checked.iterdir()), ["archives", "index.json", "summary.md"])
        self.assertEqual((self.checked / "index.json").read_bytes(), (self.out / "index.json").read_bytes())
        archives = (self.checked / "archives").read_bytes()
        self.assertEqual(checked["archives_sha256"], hashlib.sha256(archives).hexdigest())
        self.assertEqual(dict(reversed(line.split("  ")) for line in archives.decode().splitlines()),
                         {str(path.relative_to(self.out)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in (self.out / "archives").rglob("*") if path.is_file()})
        return {**outputs, **checked}

    def index(self):
        return json.loads((self.out / "index.json").read_text())

    def entry(self, pack_id="lib-a", release="v1.0.0"):
        return self.index()["dependency_indexes"][pack_id]["versions"][release]

    def summary(self):
        """What the person who approves sees: that of check_plan.py, and that of plan."""
        return "".join(path.read_text() for path in (self.checked / "summary.md", self.out / "summary.md") if path.exists())

    def upload(self):
        """Puts OUT live, as the jobs sign and upload do."""
        for path in (self.out / "archives").rglob("*"):
            if path.is_file():
                self.live[str(path.relative_to(self.out / "archives"))] = path.read_bytes()
        self.live[SIGNED] = sign((self.out / "index.json").read_bytes())

    def publish(self, *more, **options):
        self.planned(*more, **options)
        self.upload()

    def put(self, change):
        """Makes the live index another one, signed again."""
        index = self.index()
        change(index)
        self.live[SIGNED] = sign(json.dumps(index).encode())

    def empty(self, folder="packs"):
        shutil.rmtree(self.tmp / folder, ignore_errors=True)
        (self.tmp / folder).mkdir()

    def refused(self, message, *more, **options):
        said = self.refuses(message, *self.plan(*more, **options))
        self.assertFalse(self.out.exists())
        self.assertEqual([path.name for path in self.tmp.glob(".plan-*")], [])
        return said

"""Tests of fetch_build.py against an API on localhost that answers like GitHub's."""

import hashlib
import io
import json
import stat
import subprocess
import sys
import unittest
import warnings
import zipfile

from support import CHANNEL, ONE, SIGNED, SOURCE, THREE, TWO, ToolCase, sign

TOKEN = "token-of-the-tests"
RUN = {"event": "workflow_dispatch", "path": SOURCE["workflow"], "status": "completed", "conclusion": "success",
       "head_sha": TWO, "head_branch": "main", "repository": {"id": 7}, "head_repository": {"id": 7}}
PACK = "lib-a-v1.0.0-0.1.0.tar.zst"


def zipped(*files):
    """A zip of (name or ZipInfo, bytes)."""
    data = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # of a name that is there twice
        with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in files:
                archive.writestr(name, content)
    return data.getvalue()


GOOD = [(PACK, b"archive"), (f"{PACK}.sha256", b"hash"), ("COMMIT", TWO.encode())]


class FetchTest(ToolCase):
    def setUp(self):
        super().setUp()
        self.api, self.env["GITHUB_API_URL"] = self.serve()
        self.files, storage = self.serve()
        self.env["GH_TOKEN"] = TOKEN
        self.to = self.tmp / "build"
        self.history = [ONE, TWO, THREE]  # of main
        self.answers = self.api.answers
        self.answers["repositories/7/actions/runs/5"] = RUN
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": THREE}}
        for older in "123456":
            for newer in "123456":
                self.answers[f"repositories/7/compare/{older * 40}...{newer * 40}"] = \
                    lambda query, pair=(older * 40, newer * 40): self.compare(*pair)
        self.answers["repositories/7/actions/artifacts/9/zip"] = (302, {"Location": f"{storage}/blob?sig=secret"}, b"")
        self.artifact(zipped(*GOOD))

    def compare(self, older, newer):
        places = [self.history.index(one) if one in self.history else None for one in (older, newer)]
        if None in places:
            return {"status": "diverged"}
        return {"status": "identical" if older == newer else "ahead" if places[0] < places[1] else "behind"}

    def artifact(self, data, **fields):
        self.files.answers["blob"] = data
        one = {"id": 9, "name": "demo-packs", "expired": False, "digest": f"sha256:{hashlib.sha256(data).hexdigest()}"}
        self.answers["repositories/7/actions/runs/5/artifacts"] = {"total_count": 1, "artifacts": [{**one, **fields}]}

    def published(self, commit):
        index = {"channel": CHANNEL, "sequence": 1, "issued_at": "2026-01-01T00:00:00Z", "sources": {"demo": commit},
                 "dependency_indexes": {}}
        self.live[SIGNED] = sign(json.dumps(index).encode())

    def args(self):
        return ["fetch_build.py", "--source", "demo", "--run-id", "5", "--base-url", self.url, "--to", self.to]

    def refused(self, message):
        said = self.refuses(message, *self.args())
        self.assertFalse(self.to.exists())
        self.assertEqual(list(self.tmp.glob(".fetch-*")), [])
        for secret in (TOKEN, "sig=secret"):
            self.assertNotIn(secret, said)

    def test_good(self):
        self.assertEqual(self.passes(*self.args()), f"{TWO}\n")
        self.assertEqual({path.name: path.read_bytes() for path in self.to.iterdir()},
                         {PACK: b"archive", f"{PACK}.sha256": b"hash"})
        self.assertIn("name=demo-packs", " ".join(path for path, _ in self.api.requests))

    def test_the_token_stays_with_the_api(self):
        self.passes(*self.args())
        self.assertEqual({headers.get("Authorization") for _, headers in self.api.requests}, {f"Bearer {TOKEN}"})
        self.assertEqual(len(self.files.requests), 1)
        for _, headers in self.files.requests + self.server.requests:
            self.assertNotIn(TOKEN, str(headers))

    def test_runs_that_do_not_count(self):
        for message, fields in (
            ("event is 'pull_request'", {"event": "pull_request"}),
            ("event is 'pull_request_target'", {"event": "pull_request_target"}),
            ("event is None", {"event": None}),
            ("repository is 8", {"repository": {"id": 8}}),
            ("head repository is 8", {"head_repository": {"id": 8}}),
            ("head repository is None", {"head_repository": None}),
            ("workflow is", {"path": ".github/workflows/other.yml"}),
            ("workflow is", {"path": f"{SOURCE['workflow']}@refs/heads/x"}),
            ("status is 'in_progress'", {"status": "in_progress"}),
            ("conclusion is 'failure'", {"conclusion": "failure"}),
            ("conclusion is None", {"conclusion": None}),
            ("gives 'main' for a commit", {"head_sha": "main"}),
            ("4444 is not on main", {"head_sha": "4" * 40}),
        ):
            with self.subTest(fields=fields):
                self.answers["repositories/7/actions/runs/5"] = {**RUN, **fields}
                self.refused(message)

    def test_main_is_asked_now(self):
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": ONE}}
        self.refused("its commit 2+ is not on main")
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": TWO}}
        self.passes(*self.args())

    def test_not_older_than_the_published_commit(self):
        self.published(THREE)
        self.refused("does not come after 3+, which is published")
        self.published("4" * 40)
        self.refused("does not come after 4+")
        for commit in (TWO, ONE):
            self.published(commit)
            self.assertEqual(self.passes(*self.args()), f"{TWO}\n")
            for path in self.to.iterdir():
                path.unlink()
            self.to.rmdir()

    def test_a_cache_with_an_old_index_is_passed(self):
        self.published(ONE)
        old = self.live[SIGNED]
        self.published(THREE)
        new = self.live[SIGNED]
        self.live[SIGNED] = lambda query: new if query else old
        self.refused("does not come after 3+")

    def test_after_a_force_push(self):
        lost = "4" * 40
        self.published(lost)
        self.refused("does not come after 4+")
        self.assertEqual(self.passes(*self.args(), "--after-force-push", lost), f"{TWO}\n")
        for path in self.to.iterdir():
            path.unlink()
        self.to.rmdir()
        for named in (THREE, lost[:7]):
            self.refuses("--after-force-push names .*, but the published commit is 4+", *self.args()[:-1], self.tmp / "other",
                         "--after-force-push", named)
        # On main it is not lost, and naming it would let an older build pass.
        self.published(THREE)
        self.refuses("answers 'identical' for main", *self.args(), "--after-force-push", THREE)
        self.history = [TWO, THREE, ONE]
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": ONE}}
        self.refuses("answers 'ahead' for main", *self.args(), "--after-force-push", THREE)
        # Taken back to an older commit, main has nothing new to publish.
        self.history = [ONE, TWO, THREE]
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": TWO}}
        self.refuses("answers 'behind' for main", *self.args(), "--after-force-push", THREE)
        self.history = [TWO, THREE, ONE]
        self.answers["repositories/7/git/ref/heads/main"] = {"object": {"sha": ONE}}
        # GitHub has thrown it away, or has no answer.
        self.answers[f"repositories/7/compare/{THREE}...{ONE}"] = (500, {}, b"")
        self.refuses("GitHub answers 500", *self.args(), "--after-force-push", THREE)
        self.answers[f"repositories/7/compare/{THREE}...{ONE}"] = {}
        self.refuses("answers None for main", *self.args(), "--after-force-push", THREE)
        self.assertFalse(self.to.exists())
        del self.answers[f"repositories/7/compare/{THREE}...{ONE}"]
        self.assertEqual(self.passes(*self.args(), "--after-force-push", THREE), f"{TWO}\n")
        self.live[SIGNED] = None
        self.refuses("the published commit is None", *self.args()[:-1], self.tmp / "other", "--after-force-push", lost)

    def test_a_token_that_is_none(self):
        for token in (f"{TOKEN}\n", f"{TOKEN} x", f"{TOKEN}\xe4"):
            self.env["GH_TOKEN"] = token
            self.refused("GH_TOKEN has a space")

    def test_a_live_index_that_is_not_good(self):
        self.live[SIGNED] = sign(b"{}", identity="someone")
        self.refused("does not hold")

    def test_answers_of_the_api(self):
        for answer in ((404, {}, b""), (301, {"Location": f"{self.url}/x"}, b""), b"no JSON", b"[]"):
            self.answers["repositories/7/actions/runs/5"] = answer
            with self.subTest(answer=answer):
                self.refused("GitHub answers|no good answer|is no object")

    def test_artifact(self):
        good = zipped(*GOOD)
        for message, fields in (
            ("0 artifacts named demo-packs", {"name": "demo-packs-2"}),
            ("has expired", {"expired": True}),
            ("has expired", {"expired": None}),
            ("names no sha256", {"digest": None}),
            ("names no sha256", {"digest": "sha1:" + "0" * 40}),
            ("but GitHub names 0+", {"digest": "sha256:" + "0" * 64}),
        ):
            with self.subTest(fields=fields):
                self.artifact(good, **fields)
                self.refused(message)
        self.artifact(good)
        listed = self.answers["repositories/7/actions/runs/5/artifacts"]
        listed["artifacts"] *= 2
        self.refused("2 artifacts named demo-packs")
        for answer in (5, {"a": 1}, None, [None, 3]):
            listed["artifacts"] = answer
            self.refused("0 artifacts named demo-packs")

    def test_download(self):
        path = "repositories/7/actions/artifacts/9/zip"
        for answer in ((200, {}, b"zip"), (302, {}, b""), (302, {"Location": "file:///etc/hosts"}, b""), (302, {"Location": "http://["}, b""), (410, {}, b"")):
            self.answers[path] = answer
            with self.subTest(answer=answer):
                self.refused("without a redirect|no redirect to a file")
        self.answers[path] = (302, {"Location": f"{self.url}/gone?sig=secret"}, b"")
        self.refused("cannot be downloaded: HTTPError")

    def test_files_in_the_zip(self):
        def info(name, mode):
            one = zipfile.ZipInfo(name)
            one.create_system, one.external_attr = 3, mode << 16
            return one

        unusual = info(PACK, stat.S_IFREG | 0o644)
        unusual.compress_type = zipfile.ZIP_BZIP2
        for message, files in (
            ("'notes.txt' is neither a pack", [("notes.txt", b"")]),
            ("neither a pack", [("commit", b"")]),
            ("'# #.add-mask.a' is neither a pack", [("##[add-mask]a", b"")]),
            ("neither a pack", [(f"packs/{PACK}", b"")]),
            ("neither a pack", [(f"../{PACK}", b"")]),
            ("neither a pack", [(f"/{PACK}", b"")]),
            ("neither a pack", [("..\\" + PACK, b"")]),
            ("neither a pack", [("packs/", b"")]),
            ("neither a pack", [(".tar.zst", b"")]),
            ("neither a pack", [(f"{PACK}\n", b"")]),
            ("is there twice", [(PACK, b"1"), (PACK, b"2")]),
            ("is there twice", [(PACK, b"1"), (PACK.replace("lib-a", "LIB-A"), b"2")]),
            ("is no plain file", [(info(PACK, stat.S_IFLNK | 0o777), b"/etc/hosts")]),
            ("is no plain file", [(info("COMMIT", stat.S_IFLNK | 0o777), b"/etc/hosts")]),
            ("is no plain file", [(info(PACK, stat.S_IFIFO | 0o644), b"")]),
            ("packed in an unusual way", [(unusual, b"")]),
        ):
            with self.subTest(message=message, name=str(files[-1][0])):
                self.artifact(zipped(*files))
                self.refused(message)

    def test_a_name_with_a_zero_byte(self):
        self.artifact(zipped((f"{PACK}Xzz", b"")).replace(b"Xzz", b"\0zz"))
        self.refused("neither a pack")

    def test_damaged_zips(self):
        good = zipped((PACK, b"archive" * 100))
        for data in (b"", b"no zip", good[:-30], good.replace(good[60:70], bytes(10))):
            with self.subTest(size=len(data)):
                self.artifact(data)
                self.refused("it is no good zip|neither a pack")

    def test_limits(self):
        path = self.repository / "packs" / "fetch_build.py"
        text = path.read_text()
        for message, old, new, files in (
            ("has more than 2 files", "MAX_FILES = 20_000", "MAX_FILES = 2", GOOD),
            ("the artifact has more than 50 bytes", "MAX_BYTES = 2 << 30", "MAX_BYTES = 50", GOOD),
            ("its files have more than 1000 bytes", "MAX_BYTES = 2 << 30", "MAX_BYTES = 1000", [(PACK, bytes(100_000))]),
        ):
            with self.subTest(message):
                self.assertIn(old, text)
                path.write_text(text.replace(old, new))
                self.artifact(zipped(*files))
                self.refused(message)

    def test_arguments(self):
        self.to.mkdir()
        self.refuses("build exists", *self.args())
        self.to.rmdir()
        del self.env["GH_TOKEN"]
        self.refused("GH_TOKEN has no token")

    def test_it_needs_no_packages(self):
        script = self.repository / "packs" / "fetch_build.py"
        code = f"import runpy, sys; sys.path.insert(0, {str(script.parent)!r}); runpy.run_path({str(script)!r}, run_name='__main__')"
        done = subprocess.run([sys.executable, "-S", "-c", code, *map(str, self.args()[1:])], env=self.env,
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, f"{TWO}\n"), done.stderr)


if __name__ == "__main__":
    unittest.main()

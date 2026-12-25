"""Tests of signed_index.py. One of them runs the real cosign on a real keyless
signature: keyless/ has the list of checksums of GoReleaser 2.20.7 with the bundle
that its release workflow made, both from its release page, and the public keys of
Sigstore of December 2026. With these keys at hand cosign asks no server."""

import base64
import json
import os
import pathlib
import unittest
from unittest import mock

from support import CHANNEL, SIGNED, ToolCase, sign, signed_index

KEYLESS = pathlib.Path(__file__).resolve().with_name("keyless")
WORKFLOW = "https://github.com/goreleaser/goreleaser/.github/workflows/release.yml"
ENTRY = {"key": "k", "language_version": "3", "pack_version": "0.1.0", "sha256": "a" * 64, "size": 1, "symbol_count": 1}
INDEX = {"channel": CHANNEL, "sequence": 4, "issued_at": "2026-01-02T03:04:05Z", "sources": {"demo": "1" * 40},
         "dependency_indexes": {"lib-a": {"latest": "v1", "versions": {"v1": ENTRY}}}}


class RealSignatureTest(unittest.TestCase):
    def problem(self, data=None, identity=f"{WORKFLOW}@refs/tags/v2.20.7", issuer=signed_index.ISSUER):
        bundle = json.loads((KEYLESS / "checksums.txt.sigstore.json").read_text())
        # Nothing listens there, so a cosign that asks a server fails.
        nowhere = {"HTTPS_PROXY": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}
        with mock.patch.dict(os.environ, nowhere):
            return signed_index.signature_problem(data or (KEYLESS / "checksums.txt").read_bytes(), bundle,
                                                  identity, issuer, KEYLESS / "trusted_root.json")

    def test_good(self):
        self.assertIsNone(self.problem())

    def test_changed_bytes(self):
        self.assertIn("invalid signature", self.problem((KEYLESS / "checksums.txt").read_bytes() + b"\n"))

    def test_other_identities(self):
        for identity in (
            f"{WORKFLOW}@refs/heads/main",
            f"{WORKFLOW}@refs/tags/v2.20.70",
            f"{WORKFLOW}@refs/tags/v2.20.",
            f"{WORKFLOW}@refs/tags/.*",
            WORKFLOW,
            WORKFLOW.replace("release.yml", "test.yml") + "@refs/tags/v2.20.7",
            signed_index.IDENTITY,
        ):
            with self.subTest(identity):
                self.assertIn("no matching CertificateIdentity", self.problem(identity=identity))

    def test_other_issuer(self):
        self.assertIn("no matching CertificateIdentity", self.problem(issuer="https://accounts.google.com"))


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
            self.assertEqual(sorted(reversed(ordered), key=signed_index.version_key), ordered)

    def test_higher_means_more_than_another_spelling(self):
        self.assertTrue(signed_index.is_higher("0.10.0", "0.9.0"))
        for new, old in (("0.9.0", "0.10.0"), ("0.9.0", "0.9.0"), ("v0.9.0", "0.9.0"), ("0.9.0-rc.1", "0.9.0")):
            self.assertFalse(signed_index.is_higher(new, old))

    def test_two_spellings_of_one_release(self):
        same = signed_index.release_id
        for one, other in ((("lib-a", "v1.0.0"), ("Lib-A", "1")), (("a", "1.0-rc.1"), ("a", "V1.0.0rc1")), (("a", "Main"), ("a", "main"))):
            self.assertEqual(same(*one), same(*other))
        for one, other in ((("a", "main"), ("a", "nightly")), (("a", "1.0"), ("a", "1.0.post1")), (("a", "1"), ("b", "1"))):
            self.assertNotEqual(same(*one), same(*other))

    def test_what_does_not_count(self):
        for one, other in (("v1.2.0", "1.2.0"), ("1.2", "1.2.0"), ("1.2.0+a", "1.2.0"), ("2.0.0-rc.1", "2.0.0rc1")):
            self.assertEqual(signed_index.version_key(one)[:3], signed_index.version_key(other)[:3])


class ReadLiveTest(ToolCase):
    def setUp(self):
        super().setUp()
        path = mock.patch.dict(os.environ, {"PATH": self.env["PATH"]})
        path.start()
        self.addCleanup(path.stop)

    def read(self, answer, **options):
        self.live[SIGNED] = answer
        return signed_index.read_live(self.url, CHANNEL, **options)

    def refused(self, message, answer):
        with self.assertRaisesRegex(signed_index.ChannelError, message):
            self.read(answer)

    def changed(self, **fields):
        index = {**INDEX, **fields}
        return sign(json.dumps({key: value for key, value in index.items() if value is not None}).encode())

    def test_good(self):
        answer = sign(json.dumps({**INDEX, "note": "unknown fields pass"}).encode())
        live = self.read(answer)
        self.assertEqual((live.index["sequence"], live.index["note"]), (4, "unknown fields pass"))
        self.assertEqual(live.digest, signed_index.sha256(answer))
        self.assertIsNone(self.read(None))

    def test_a_cache_is_passed_when_asked(self):
        self.live[SIGNED] = lambda query: self.changed(sequence=5 if query else 4)
        self.assertEqual(signed_index.read_live(self.url, CHANNEL).index["sequence"], 4)
        self.assertEqual(signed_index.read_live(self.url, CHANNEL, fresh=True).index["sequence"], 5)

    def test_signature(self):
        good = json.loads(self.changed())
        other = {**good, "index": base64.b64encode(json.dumps({**INDEX, "sequence": 9}).encode()).decode()}
        self.refused("signature of .* does not hold.*invalid signature", json.dumps(other).encode())
        data = json.dumps(INDEX).encode()
        branch = signed_index.IDENTITY.replace("refs/heads/main", "refs/heads/other")
        for changes in ({"identity": branch}, {"identity": signed_index.IDENTITY.replace("publish", "test")}, {"issuer": "x"}):
            self.refused("does not hold.*CertificateIdentity", sign(data, **changes))
        self.refused("the bundle is of type 'old'", sign(data, mediaType="old"))

    def test_form_of_the_object(self):
        good = json.loads(self.changed())
        for answer in (b"[]", b"{}", json.dumps({**good, "index": 1}).encode(), json.dumps({**good, "bundle": "x"}).encode()):
            self.refused("must be an object with the text index", answer)
        self.refused("not valid JSON", b"")
        self.refused("same key twice", b'{"index": "", "index": ""}')
        self.refused("is not base64", json.dumps({**good, "index": "!" + good["index"]}).encode())
        self.refused("answers 500", (500, {}, b""))
        with mock.patch.object(signed_index, "MAX_INDEX", 10):
            self.refused("has more than 10 bytes", self.changed())

    def test_fields_of_the_index(self):
        for message, fields in (
            ("channel must be .* index of another channel", {"channel": "other/dependency-indexes"}),
            ("channel must be", {"channel": None}),
            ("sequence must be", {"sequence": None}),
            ("sequence must be", {"sequence": 0}),
            ("sequence must be", {"sequence": True}),
            ("sequence must be", {"sequence": "4"}),
            ("issued_at must be", {"issued_at": "yesterday"}),
            ("issued_at must be", {"issued_at": None}),
            ("sources must be", {"sources": {"demo": "main"}}),
            ("sources must be", {"sources": None}),
            ("dependency_indexes must be", {"dependency_indexes": None}),
        ):
            with self.subTest(fields=fields):
                self.refused(message, self.changed(**fields))
        for message, pack in (
            ("versions must be", {"latest": "v1", "versions": {}}),
            ("latest must be", {"latest": "v2", "versions": {"v1": ENTRY}}),
            *((f"{field} must be", {"latest": "v1", "versions": {"v1": {**ENTRY, field: None}}}) for field in ENTRY),
            ("size must be", {"latest": "v1", "versions": {"v1": {**ENTRY, "size": -1}}}),
        ):
            with self.subTest(pack=pack):
                self.refused(message, self.changed(dependency_indexes={"lib-a": pack}))

    def test_another_cosign_is_refused(self):
        self.program("cosign", "#!/bin/sh\necho 'GitVersion:    v2.6.1'\n")
        self.refused("cosign is 2.6.1, but this needs major version 3", self.changed())


if __name__ == "__main__":
    unittest.main()

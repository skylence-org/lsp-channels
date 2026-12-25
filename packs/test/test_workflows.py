"""Tests of the workflows: what publish.yml may do, and its shell, taken out of the
file and run with a cosign, an aws and a git that stand in for the real ones."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

import yaml

import test_signed_index
from support import CHANNEL, PACKS, SIGNED, TWO, PlanCase, sign, signed_index
from test_fetch_build import TOKEN, FetchCase, zipped

WORKFLOWS = {path.name: yaml.safe_load(path.read_text()) for path in (PACKS.parent / ".github" / "workflows").iterdir()}
PUBLISH = WORKFLOWS["publish.yml"]
JOBS = PUBLISH["jobs"]
PLAIN = f"{CHANNEL}/index.json"
OTHER = sign(b'{"another": "index"}')
MAIN = "a" * 40  # the commit of the run

# A bucket in a folder. FAKE_FAULT makes one call fail before or after it did its
# work, or lets another writer in when it is done.
AWS = f"""#!{sys.executable} -IS
import hashlib, json, os, pathlib, shutil, sys
service, operation, *rest = sys.argv[1:]
options, plain = {{}}, []
while rest:
    one = rest.pop(0)
    if one.startswith("--"):
        options[one] = rest.pop(0)
    else:
        plain.append(one)
assert (service, options.pop("--endpoint-url"), options.pop("--bucket")) == ("s3api", "https://r2.test", "packs")
assert (os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"]) == ("key", "secret")
root = pathlib.Path(os.environ["FAKE_BUCKET"])
key = options.pop("--prefix" if operation == "list-objects-v2" else "--key")
path = root / "objects" / key
with open(root / "calls", "a") as calls:
    calls.write(json.dumps([operation, key, options.get("--if-match") or options.get("--if-none-match")]) + "\\n")
fault = json.loads(os.environ.get("FAKE_FAULT", "{{}}"))
now = fault.get("call") == len((root / "calls").read_text().splitlines())

def fail(code):
    sys.exit(f"An error occurred ({{code}}) when calling the operation: a text")

def etag(path=path):
    return '"' + hashlib.md5(path.read_bytes()).hexdigest() + '"' if path.is_file() else None

def finish():
    if now and fault.get("dies") == "after":
        fail("InternalError")
    if now and "writes" in fault:
        (root / "objects" / fault["writes"]).write_bytes(os.environ["FAKE_OTHER"].encode())

if now and fault.get("dies") == "before":
    fail("InternalError")
if operation == "list-objects-v2":
    assert not plain and options == {{"--query": "Contents[].[ETag,Key]", "--output": "text"}}, options
    found = [] if now and "misses" in fault else sorted(one for one in path.rglob("*") if one.is_file())
    print("\\n".join(f"{{etag(one)}}\\t{{one.relative_to(root / 'objects')}}" for one in found) or "None")
elif operation == "get-object":
    if not path.is_file():
        finish()
        fail("NoSuchKey")
    shutil.copyfile(path, *plain)
    assert options in ({{}}, {{"--query": "ETag", "--output": "text"}}), options
    print(etag() if options else json.dumps({{"ETag": etag()}}))
elif operation == "put-object":
    kind, cache = ("application/zstd", None) if key.endswith(".zst") else ("application/json", "no-cache")
    assert not plain and (options["--content-type"], options.get("--cache-control")) == (kind, cache), sys.argv
    assert os.environ["AWS_REQUEST_CHECKSUM_CALCULATION"] == "when_required"
    if "--if-match" in options and options["--if-match"] != etag():
        fail("PreconditionFailed" if etag() else "NoSuchKey")
    if options.get("--if-none-match") == "*" and etag():
        fail("PreconditionFailed")
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(options["--body"], path)
else:
    sys.exit(f"no such operation: {{operation}}")
finish()
"""


class Objects(dict):
    """What the public address gives: the bucket, unless a test put something in its way."""

    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    def get(self, key):
        path = self.folder / key
        return super().get(key) or (path.read_bytes() if path.is_file() else None)

    def everything(self):
        return {str(path.relative_to(self.folder)): path.read_bytes() for path in self.folder.rglob("*") if path.is_file()}


def step(workflow, job, name):
    return next(one for one in WORKFLOWS[workflow]["jobs"][job]["steps"] if one.get("name") == name)


class RulesTest(unittest.TestCase):
    def test_who_starts_it(self):
        # yaml.safe_load reads the key "on" as true.
        self.assertEqual(list(PUBLISH[True]), ["workflow_dispatch"])
        inputs = PUBLISH[True]["workflow_dispatch"]["inputs"]
        self.assertEqual(list(inputs), ["source", "run_id", "mode", "lost_commit"])
        self.assertEqual(inputs["source"]["options"], list(json.loads((PACKS.parent / "channels.json").read_text())))
        self.assertEqual(inputs["mode"]["options"], ["plan", "publish", "bootstrap", "withdraw"])
        for name in ("source", "mode"):
            self.assertEqual((inputs[name]["type"], inputs[name]["required"]), ("choice", True))

    def test_powers_of_the_jobs(self):
        self.assertEqual(set(PUBLISH), {"name", "run-name", True, "permissions", "env", "defaults", "jobs"})
        self.assertEqual(PUBLISH["permissions"], {})
        self.assertEqual(list(PUBLISH["env"]), ["BASE_URL", "R2_BUCKET"])
        self.assertRegex(PUBLISH["env"]["BASE_URL"], r"\Ahttps://[a-z0-9./-]*[a-z0-9]\Z")
        self.assertRegex(PUBLISH["env"]["R2_BUCKET"], r"\A[a-z0-9][a-z0-9-]*[a-z0-9]\Z")
        self.assertIn(f"\nBASE_URL={PUBLISH['env']['BASE_URL']}\n", (PACKS.parent / "docs/verify.md").read_text())
        self.assertEqual({name: (job.get("environment"), job["permissions"], job["runs-on"]) for name, job in JOBS.items()}, {
            "fetch": ("fetch", {"contents": "read"}, "ubuntu-24.04"),
            "plan": (None, {"contents": "read"}, "ubuntu-24.04"),
            "check": (None, {"contents": "read"}, "ubuntu-24.04"),
            "sign": ("publish", {"id-token": "write"}, "ubuntu-24.04"),
            "upload": ("upload", {}, "ubuntu-24.04")})
        for name, job in JOBS.items():
            # No container, no service, no other workflow, nothing that goes on after an error.
            self.assertLessEqual(set(job), {"name", "needs", "if", "environment", "permissions", "concurrency", "runs-on",
                                            "timeout-minutes", "outputs", "env", "steps"}, name)
            for one in job["steps"]:
                self.assertLessEqual(set(one), {"name", "id", "if", "uses", "with", "env", "run"}, name)
        self.assertEqual([one for job in JOBS.values() for one in job["steps"] if "if" in one],
                         [{**one, "if": "inputs.mode != 'withdraw'"} for name in ("plan", "check") for one in JOBS[name]["steps"]
                          if one.get("with", {}).get("name") == "build"])
        self.assertEqual({name: job["env"] for name, job in JOBS.items() if "env" in job},
                         {"plan": {"UV_NO_CONFIG": "1", "UV_PYTHON_PREFERENCE": "only-managed"}})

    def test_what_every_step_gets(self):
        """All that a step is given, as a whole: a secret, a power or an option more shows here."""
        found = {name: [(one["uses"].split("@")[0] if "uses" in one else one["name"], one.get("with", one.get("env")))
                        for one in job["steps"] if "with" in one or "env" in one] for name, job in JOBS.items()}
        checkout = ("actions/checkout", {"persist-credentials": False})
        temp = "${{ runner.temp }}"
        kept = {"if-no-files-found": "error", "overwrite": True}
        self.assertEqual(found, {
            "fetch": [
                checkout,
                ("actions/create-github-app-token", {
                    "client-id": "${{ vars.APP_CLIENT_ID }}", "private-key": "${{ secrets.APP_PRIVATE_KEY }}",
                    "owner": "${{ github.repository_owner }}", "permission-actions": "read", "permission-contents": "read"}),
                ("Fetch the build", {
                    "GH_TOKEN": "${{ steps.app.outputs.token }}", "SOURCE": "${{ inputs.source }}",
                    "RUN_ID": "${{ inputs.run_id }}", "LOST_COMMIT": "${{ inputs.lost_commit }}"}),
                ("actions/upload-artifact", {"name": "build", "path": f"{temp}/build", **kept, "retention-days": 1})],
            "plan": [
                checkout,
                ("actions/download-artifact", {"name": "build", "path": f"{temp}/build"}),
                ("Plan", {
                    "SOURCE": "${{ inputs.source }}", "MODE": "${{ inputs.mode }}", "RUN_ID": "${{ inputs.run_id }}",
                    "LOST_COMMIT": "${{ inputs.lost_commit }}", "COMMIT": "${{ needs.fetch.outputs.commit }}",
                    "PUBLISHED": "${{ needs.fetch.outputs.published }}",
                    "BUILD_SHA256": "${{ needs.fetch.outputs.build_sha256 }}"}),
                ("actions/upload-artifact", {"name": "plan", "path": f"{temp}/plan", **kept})],
            "check": [
                ("actions/download-artifact", {"name": "plan", "path": f"{temp}/plan"}),
                ("actions/download-artifact", {"name": "build", "path": f"{temp}/build"}),
                checkout,
                ("Check the plan", {
                    "SOURCE": "${{ inputs.source }}", "MODE": "${{ inputs.mode }}", "RUN_ID": "${{ inputs.run_id }}",
                    "LOST_COMMIT": "${{ inputs.lost_commit }}", "COMMIT": "${{ needs.fetch.outputs.commit }}",
                    "PUBLISHED": "${{ needs.fetch.outputs.published }}",
                    "BUILD_SHA256": "${{ needs.fetch.outputs.build_sha256 }}"}),
                ("actions/upload-artifact", {"name": "checked", "path": f"{temp}/checked", **kept})],
            "sign": [
                ("actions/download-artifact", {"name": "checked", "path": "checked"}),
                ("Sign the index", {"INDEX_SHA256": "${{ needs.check.outputs.index_sha256 }}"}),
                ("actions/upload-artifact", {"name": "signed", "path": "signed", **kept})],
            "upload": [
                ("actions/download-artifact", {"name": "plan", "path": "plan"}),
                ("actions/download-artifact", {"name": "checked", "path": "checked"}),
                ("actions/download-artifact", {"name": "signed", "path": "signed"}),
                ("Compare the hashes", {"INDEX_SHA256": "${{ needs.check.outputs.index_sha256 }}",
                                        "ARCHIVES_SHA256": "${{ needs.check.outputs.archives_sha256 }}",
                                        "SIGNED_SHA256": "${{ needs.sign.outputs.signed_sha256 }}"}),
                ("Upload", {
                    "INDEX_SHA256": "${{ needs.check.outputs.index_sha256 }}", "LIVE": "${{ needs.check.outputs.live }}",
                    "ENDPOINT": "${{ secrets.R2_ENDPOINT }}", "AWS_ACCESS_KEY_ID": "${{ secrets.R2_ACCESS_KEY_ID }}",
                    "AWS_SECRET_ACCESS_KEY": "${{ secrets.R2_SECRET_ACCESS_KEY }}", "AWS_DEFAULT_REGION": "auto",
                    "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
                    "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required"})]})
        self.assertNotIn("github.token", json.dumps(JOBS))

    def test_actions(self):
        for path in (PACKS.parent / ".github" / "workflows").iterdir():
            for line in re.findall(r"uses:.*", path.read_text()):
                self.assertRegex(line, r"^uses: actions/[a-z-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$", path.name)

    def test_order_and_waiting(self):
        self.assertEqual({name: job.get("needs") for name, job in JOBS.items()},
                         {"fetch": None, "plan": "fetch", "check": ["fetch", "plan"], "sign": "check", "upload": ["check", "sign"]})
        self.assertEqual({name: job["concurrency"] for name, job in JOBS.items() if "concurrency" in job},
                         {"upload": {"group": "upload-${{ needs.check.outputs.channel }}", "queue": "max"}})
        for job, names in (("fetch", ["commit", "published", "build_sha256"]), ("sign", ["signed_sha256"]),
                           ("check", ["changed", "channel", "live", "index_sha256", "archives_sha256"])):
            self.assertEqual(JOBS[job]["outputs"], {name: f"${{{{ steps.{job}.outputs.{name} }}}}" for name in names})
        # plan opens what strangers wrote, so no other job goes by what it says.
        self.assertFalse([name for name in ("plan", "upload") if "outputs" in JOBS[name]])
        self.assertNotIn("needs.plan.outputs", json.dumps(JOBS))

    def test_what_comes_from_other_jobs_comes_first(self):
        for job in ("check", "sign", "upload"):
            kinds = ["download-artifact" in one.get("uses", "") for one in JOBS[job]["steps"]]
            self.assertEqual(kinds, sorted(kinds, reverse=True), job)

    def runs(self, mode, changed="yes", cancelled=False, **ends):
        """The jobs that run, by their if, when those in ends do not end well."""
        results = {}
        for name, job in JOBS.items():
            text = job["if"].removeprefix("${{ ").removesuffix(" }}")
            # Without a function like cancelled() GitHub adds success(), for all jobs before it.
            go = "cancelled()" in text or set(results.values()) <= {"success"}
            text = re.sub(r"needs\.(\w+)\.result", lambda found: repr(results[found[1]]), text)
            for old, new in (("needs.check.outputs.changed", repr(changed)), ("inputs.mode", repr(mode)),
                             ("!cancelled()", repr(not cancelled)), ("&&", "and"), ("||", "or")):
                text = text.replace(old, new)
            results[name] = ends.get(name, "success") if go and eval(text, {"__builtins__": {}}) else "skipped"
        return [name for name, result in results.items() if result != "skipped"]

    def test_which_jobs_run(self):
        for mode in ("publish", "bootstrap"):
            self.assertEqual(self.runs(mode), ["fetch", "plan", "check", "sign", "upload"])
            self.assertEqual(self.runs(mode, changed="no"), ["fetch", "plan", "check"])
            for number, name in enumerate(JOBS, 1):
                for end in ("failure", "cancelled"):
                    self.assertEqual(self.runs(mode, **{name: end}), list(JOBS)[:number])
        self.assertEqual(self.runs("plan"), ["fetch", "plan", "check"])
        self.assertEqual(self.runs("withdraw", changed="no"), ["plan", "check"])
        self.assertEqual(self.runs("withdraw"), ["plan", "check", "sign", "upload"])
        self.assertEqual(self.runs("withdraw", check="failure"), ["plan", "check"])
        self.assertEqual(self.runs("withdraw", plan="failure"), ["plan"])
        self.assertEqual(self.runs("withdraw", sign="failure"), ["plan", "check", "sign"])
        self.assertEqual(self.runs("withdraw", cancelled=True), [])

    def test_what_check_runs(self):
        """No package of others: only the Python of the runner, cosign, and one program of ours."""
        runs = [one["run"] for one in JOBS["check"]["steps"] if "run" in one]
        self.assertEqual(len(runs), 2)
        self.assertEqual(re.findall(r"\S*python\S*.*", runs[1]), [
            'python3 -B packs/check_plan.py --source "$SOURCE" --index "$RUNNER_TEMP/plan/index.json" "${build[@]}" \\'])
        self.assertNotRegex(" ".join(runs), r"pip|uv |venv|requirements|zstd|tar |plan/archives")

    def test_no_text_becomes_code(self):
        for path in (PACKS.parent / ".github" / "workflows").iterdir():
            for name, job in WORKFLOWS[path.name]["jobs"].items():
                self.assertEqual(WORKFLOWS[path.name]["defaults"], {"run": {"shell": "bash"}})
                for one in job["steps"]:
                    self.assertNotIn("${{", one.get("run", ""), f"{path.name}, {name}")

    def test_the_other_workflows(self):
        self.assertEqual(set(WORKFLOWS), {"publish.yml", "keyless-test.yml", "test.yml"})
        test, keyless = WORKFLOWS["test.yml"], WORKFLOWS["keyless-test.yml"]
        self.assertEqual((set(test[True]), test["permissions"]), ({"pull_request", "push"}, {"contents": "read"}))
        self.assertEqual((set(keyless[True]), keyless["permissions"]), ({"workflow_dispatch"}, {}))
        self.assertEqual(keyless["jobs"]["sign"]["permissions"], {"id-token": "write"})
        for one in (test, keyless):
            self.assertNotRegex(json.dumps(one["jobs"]), r"secrets|environment|vars\.")
        self.assertNotIn("permissions", test["jobs"]["test"])

    def test_the_same_programs_everywhere(self):
        def words(text):
            return text.replace("-r packs/test/requirements.txt", "").replace("\\\n", "").split()

        name = "Python with the pinned packages"
        self.assertEqual(words(step("publish.yml", "plan", name)["run"]), words(step("test.yml", "test", name)["run"]))
        mine = step("publish.yml", "plan", "cosign and uv")["run"].splitlines()
        self.assertLessEqual(set(mine), set(step("test.yml", "test", "cosign, zstd and uv")["run"].splitlines()))
        for job in ("fetch", "check", "sign"):
            self.assertEqual(step("publish.yml", job, "cosign"), step("keyless-test.yml", "sign", "cosign"))
        for pin in re.findall(r"cosign/releases/\S+|[0-9a-f]{64}", step("publish.yml", "sign", "cosign")["run"]):
            self.assertIn(pin, step("test.yml", "test", "cosign, zstd and uv")["run"])

    def test_identity(self):
        run = " ".join(step("publish.yml", "sign", "Sign the index")["run"].split())
        self.assertIn(f"--certificate-oidc-issuer {signed_index.ISSUER} \\ --certificate-identity {signed_index.IDENTITY} \\", run)
        self.assertIn(f"if verify {signed_index.IDENTITY} 2> error", step("keyless-test.yml", "sign", "Sign and verify")["run"])


class ShellCase(PlanCase, FetchCase):
    def setUp(self):
        super().setUp()
        self.store = self.tmp / "store"
        (self.store / "objects").mkdir(parents=True)
        self.server.answers = self.live = Objects(self.store / "objects")
        self.program("aws", AWS)
        self.program("sleep", "#!/bin/sh\n")
        self.main_is(MAIN)
        self.temp = self.tmp / "runner"
        (self.temp / "venv" / "bin").mkdir(parents=True)
        python = self.temp / "venv" / "bin" / "python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
        self.outputs = {}
        self.attempt = 0
        self.values = {
            "BASE_URL": self.url, "secrets.R2_ENDPOINT": "https://r2.test",
            "secrets.R2_ACCESS_KEY_ID": "key", "secrets.R2_SECRET_ACCESS_KEY": "secret",
            "steps.app.outputs.token": TOKEN, "inputs.source": "demo", "inputs.run_id": "5", "inputs.mode": "publish",
            "inputs.lost_commit": "", "needs.fetch.outputs.commit": "", "needs.fetch.outputs.published": "",
            "needs.fetch.outputs.build_sha256": ""}

    def main_is(self, commit):
        """What GitHub answers for main: also a branch whose name ends like it. No answer for None."""
        answer = f"printf '%s\\t%s\\n' {'b' * 40} refs/heads/x/refs/heads/main {commit} refs/heads/main"
        self.program("git", f"""#!/bin/sh
[ "$*" = "ls-remote https://github.com/owner/name refs/heads/main" ] || exit 2
{answer if commit is not None else "echo 'fatal: unable to access' >&2; exit 128"}
""")

    def shell(self, job, name, workflow="publish.yml", cwd=None, **more):
        """Runs one step as the runner does, and keeps its outputs."""
        one = step(workflow, job, name)
        environment = {key: value if "${{" not in value else self.values[value[3:-2].strip()]
                       for key, value in one.get("env", {}).items()}
        cwd = cwd or self.tmp / job
        cwd.mkdir(exist_ok=True)
        script, output, self.shown = self.tmp / "script", self.tmp / "output", self.tmp / "shown"
        script.write_text(one["run"])
        output.write_text("")
        self.shown.write_text("")
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", script], cwd=cwd, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
            env={**{key: value for key, value in self.env.items() if key != "GH_TOKEN" and not key.startswith(("AWS_", "R2_"))},
                 "BASE_URL": self.values["BASE_URL"], "R2_BUCKET": "packs",
                 "GITHUB_SHA": MAIN, "GITHUB_REPOSITORY": "owner/name", "RUNNER_TEMP": str(self.temp), "GITHUB_OUTPUT": str(output), "FAKE_BUCKET": str(self.store),
                 "GITHUB_STEP_SUMMARY": str(self.shown), "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": str(self.attempt),
                 **environment, **more})
        if done.returncode == 0:
            for line in output.read_text().splitlines():
                key, value = line.split("=", 1)
                self.values.update({f"needs.{job}.outputs.{key}": value, f"steps.{one.get('id')}.outputs.{key}": value})
        return done

    def good(self, *args, **more):
        done = self.shell(*args, **more)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def bad(self, message, *args, **more):
        done = self.shell(*args, **more)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertRegex(done.stdout + done.stderr, message)

    def give(self, job, **folders):
        """Starts a job with an empty folder and the artifacts of earlier ones."""
        shutil.rmtree(self.tmp / job, ignore_errors=True)
        (self.tmp / job).mkdir()
        for name, folder in folders.items():
            shutil.copytree(folder, self.tmp / job / name)

    def planned_job(self, *more, **options):
        """The plan and its check by the tools, without the fetching, as the outputs of the job check."""
        self.values.update({f"needs.{job}.outputs.{name}": value for name, value in self.planned(*more, **options).items()
                            for job in ("check",) if name in JOBS[job]["outputs"]})

    def sign_job(self, **more):
        self.give("sign", checked=self.checked)
        return self.shell("sign", "Sign the index", **more)

    def signed(self):
        done = self.sign_job()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def upload_job(self, **more):
        self.attempt += 1
        self.give("upload", plan=self.out, checked=self.checked, signed=self.tmp / "sign" / "signed")
        (self.store / "calls").write_text("")
        done = self.shell("upload", "Compare the hashes")
        return done if done.returncode else self.shell("upload", "Upload", **more)

    def uploaded(self, **more):
        done = self.upload_job(**more)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def stops(self, message, **more):
        done = self.upload_job(**more)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertRegex(done.stdout + done.stderr, message)

    def calls(self):
        return [json.loads(line) for line in (self.store / "calls").read_text().splitlines()]

    def wanted(self):
        """What the bucket has to have after the upload, beside what it had."""
        archives = self.out / "archives"
        return {**{str(path.relative_to(archives)): path.read_bytes() for path in archives.rglob("*") if path.is_file()},
                PLAIN: (self.checked / "index.json").read_bytes(),
                SIGNED: (self.tmp / "sign" / "signed" / "index.signed.json").read_bytes()}

    def empty_bucket(self):
        shutil.rmtree(self.store / "objects")
        (self.store / "objects").mkdir()

    def first(self):
        """A new channel with two packs, planned and signed."""
        self.pack()
        self.pack("lib-b")
        self.planned_job("--bootstrap")
        self.signed()

    def second(self):
        """The first one live, and then a third pack, planned and signed."""
        self.first()
        self.uploaded()
        self.pack("lib-c")
        self.planned_job()
        self.signed()


class PlanJobTest(ShellCase):
    def build(self):
        folder = self.tmp / "packs"
        self.artifact(zipped(*((path.name, path.read_bytes()) for path in sorted(folder.iterdir())), ("COMMIT", TWO.encode())))

    def plan_job(self):
        for name in ("build", "plan", "checked"):
            shutil.rmtree(self.temp / name, ignore_errors=True)
        if self.values["inputs.mode"] != "withdraw":
            self.good("fetch", "Fetch the build", cwd=self.repository)
        self.good("plan", "Plan", cwd=self.repository)
        self.out, self.checked = self.temp / "plan", self.temp / "checked"
        self.assertEqual(self.shown.read_text(), (self.out / "summary.md").read_text())
        self.good("check", "Check the plan", cwd=self.repository)
        self.assertEqual(self.shown.read_text(), (self.checked / "summary.md").read_text() +
                         f"\nChecked with the rules of commit {MAIN} of this repository.\n")

    def test_all_jobs(self):
        self.pack()
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        self.assertEqual({name: self.values[f"needs.{name}"] for name in ("check.outputs.changed", "check.outputs.channel",
                                                                          "check.outputs.live")},
                         {"check.outputs.changed": "yes", "check.outputs.channel": CHANNEL, "check.outputs.live": "none"})
        self.signed()
        self.uploaded()
        self.assertEqual(self.live.everything(), self.wanted())
        verify = ("channel_index.py", "verify", "--channel", CHANNEL, "--base-url", self.url, "--archives")
        self.assertIn("sequence 1", self.passes(*verify, "lib-a@v1.0.0"))
        self.values["inputs.mode"] = "publish"
        self.plan_job()
        self.assertEqual(self.values["needs.check.outputs.changed"], "no")
        self.pack("lib-b")
        self.build()
        self.plan_job()
        self.signed()
        self.uploaded()
        self.assertIn("sequence 2", self.passes(*verify, "lib-a@v1.0.0", "lib-b@v1.0.0"))

    def test_withdraw(self):
        self.pack()
        self.pack("lib-b")
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        self.signed()
        self.uploaded()
        # The build and its token are gone.
        self.values.update({"inputs.mode": "withdraw", "inputs.run_id": "", "steps.app.outputs.token": "",
                            "needs.fetch.outputs.commit": "", "needs.fetch.outputs.published": "",
                            "needs.fetch.outputs.build_sha256": ""})
        shutil.rmtree(self.temp / "build")
        shutil.rmtree(self.temp / "plan")
        self.bad("takes nothing out", "plan", "Plan", cwd=self.repository)
        self.list("withdrawn", "lib-b@v1.0.0 0.1.0 wrong licence")
        for name, value in (("run_id", "9 (approved by the owner)"), ("lost_commit", TWO)):
            self.values[f"inputs.{name}"] = value
            self.bad("withdraw takes no run_id and no lost_commit", "plan", "Plan", cwd=self.repository)
            self.assertFalse((self.temp / "plan").exists())
            self.values[f"inputs.{name}"] = ""
        self.plan_job()
        self.assertIn("wrong licence", self.shown.read_text())
        self.signed()
        self.uploaded()
        said = self.passes("channel_index.py", "verify", "--channel", CHANNEL, "--base-url", self.url)
        self.assertIn("sequence 2", said)
        self.assertIn("1 packs with 1 releases", said)

    def test_after_a_force_push(self):
        lost = "4" * 40
        self.pack()
        self.build()
        self.published(lost)
        self.bad("does not come after 4+", "fetch", "Fetch the build", cwd=self.repository)
        for value in ("--help", TWO, f"{lost} --to /"):
            self.values["inputs.lost_commit"] = value
            self.bad("expected one argument|but the published commit is", "fetch", "Fetch the build", cwd=self.repository)
        self.values["inputs.lost_commit"] = lost
        self.good("fetch", "Fetch the build", cwd=self.repository)
        self.assertEqual(self.values["needs.fetch.outputs.commit"], TWO)
        self.assertEqual(self.values["needs.fetch.outputs.published"], lost)
        shutil.rmtree(self.temp / "build")
        self.plan_job()
        self.assertRegex(self.shown.read_text(), rf"^\*\*lost_commit was given, `{lost}`: .* if you know of the force push\.\*\*\n")

    def test_another_build_was_published_in_between(self):
        self.pack()
        self.build()
        self.published("1" * 40)
        self.good("fetch", "Fetch the build", cwd=self.repository)
        self.assertEqual(self.values["needs.fetch.outputs.published"], "1" * 40)
        self.published("3" * 40)
        self.bad("compared the build with 1+ as .* has 3+", "plan", "Plan", cwd=self.repository)
        # fetch got a 404, for an index that was there all the time.
        self.values["needs.fetch.outputs.published"] = "none"
        self.bad("compared the build with none as .* has 3+", "plan", "Plan", cwd=self.repository)

    def taken_over(self):
        """What a plan can leave that somebody took over: other bytes for lib-a, a pack that nobody
        built, and no word of a third one."""
        self.pack()
        self.pack("lib-gone")
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        index = self.index()
        packs = index["dependency_indexes"]
        evil = b"this is no pack, but some other bytes"
        shutil.rmtree(self.out / "archives")
        del packs["lib-gone"]
        for name, more in (("lib-a", {}), ("lib-evil", {"size": 7, "symbol_count": 4000, "license": "MIT"})):
            digest = hashlib.sha256(evil).hexdigest()
            key = f"{CHANNEL}/{name}/v1.0.0/{name}-v1.0.0-{digest[:12]}.tar.zst"
            entry = {**packs["lib-a"]["versions"]["v1.0.0"], "sha256": digest, "size": len(evil), "key": key,
                     "key_immutable": key, **more}
            packs[name] = {"latest": "v1.0.0", "versions": {"v1.0.0": entry}}
            path = self.out / "archives" / key
            path.parent.mkdir(parents=True)
            path.write_bytes(evil)
        (self.out / "index.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
        (self.out / "summary.md").write_text((self.checked / "summary.md").read_text())
        shutil.rmtree(self.checked)
        return evil

    def test_a_plan_that_was_taken_over(self):
        self.taken_over()
        self.bad(r"the plan has an entry for lib-a@v1\.0\.0, and the build has no lib-a-v1\.0\.0-0\.1\.0\.tar\.zst with its "
                 "size and its sha256", "check", "Check the plan", cwd=self.repository)
        self.assertFalse(self.checked.exists())
        # The rest of it, when lib-a is as it was built: a pack that nobody built, and one left out.
        shutil.rmtree(self.out)
        self.good("plan", "Plan", cwd=self.repository)
        index = self.index()
        packs = index["dependency_indexes"]
        gone = packs.pop("lib-gone")
        (self.out / "index.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
        said = self.shell("check", "Check the plan", cwd=self.repository)
        self.assertEqual((said.returncode, said.stderr), (0, "new: lib-a v1.0.0 0.1.0\n"
                                                          "1 new, 0 replaced, 0 withdrawn, 1 of the build left out, 0 live "
                                                          "packs not built any more, 0 older releases of the others. To sign: "
                                                          f"index.json with the sha256 {self.values['needs.check.outputs.index_sha256']}\n"))
        self.assertIn("| **`lib-gone-v1.0.0-0.1.0.tar.zst`** | **nobody says why** |", self.shown.read_text())
        shutil.rmtree(self.checked)
        entry = gone["versions"]["v1.0.0"]
        key = entry["key"].replace("lib-gone", "lib-evil")
        packs["lib-evil"] = {**gone, "versions": {"v1.0.0": {**entry, "key": key, "key_immutable": key}}}
        (self.out / "index.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
        self.bad("the build has no lib-evil-v1.0.0-0.1.0.tar.zst with its size", "check", "Check the plan", cwd=self.repository)

    def test_a_plan_that_calls_an_archive_something_else(self):
        """The two archives are of the build, to the byte, and only their names are invented."""
        self.pack()
        withdrawn, early = self.pack("lib-foo-bar", release="v2.0.0"), self.pack("lib-b", release="v1.0.0-rc.1")
        self.list("withdrawn", "lib-foo-bar@v2.0.0 0.1.0 steals keys")
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        good = (self.out / "index.json").read_text()
        for archive, pack_id, release, version, message in (
            (withdrawn, "lib-foo", "bar-v2.0.0", "0.1.0", "entry for lib-foo@bar-v2.0.0, and withdrawn/ names lib-foo-bar-v2.0.0-0.1.0"),
            (early, "lib-b", "v1.0.0", "rc.1-0.1.0", "its pack_version is not made of letters, digits and"),
        ):
            index = json.loads(good)
            packs, data = index["dependency_indexes"], archive.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            key = f"{CHANNEL}/{pack_id}/{release}/{pack_id}-{release}-{digest[:12]}.tar.zst"
            entry = {**packs["lib-a"]["versions"]["v1.0.0"], "sha256": digest, "size": len(data), "key": key,
                     "key_immutable": key, "pack_version": version}
            packs[pack_id] = {"latest": release, "versions": {release: entry}}
            (self.out / "archives" / key).parent.mkdir(parents=True, exist_ok=True)
            (self.out / "archives" / key).write_bytes(data)
            (self.out / "index.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
            shutil.rmtree(self.checked, ignore_errors=True)
            with self.subTest(pack_id):
                self.bad(message, "check", "Check the plan", cwd=self.repository)
                self.assertFalse(self.checked.exists())

    def test_a_plan_that_writes_over_the_build_too(self):
        evil = self.taken_over()
        shutil.rmtree(self.temp / "build")
        (self.temp / "build").mkdir()
        for name in ("lib-a", "lib-evil"):
            (self.temp / "build" / f"{name}-v1.0.0-0.1.0.tar.zst").write_bytes(evil)
        self.bad("these are not the files that fetch left", "check", "Check the plan", cwd=self.repository)
        self.assertFalse(self.checked.exists())
        self.values["needs.fetch.outputs.build_sha256"] = ""
        self.bad("these are not the files that fetch left", "check", "Check the plan", cwd=self.repository)

    def test_a_link_beside_the_build(self):
        """find -type f does not see it, so the sha256 of the build is the same."""
        self.taken_over()
        (self.temp / "build" / "lib-evil-v1.0.0-0.1.0.tar.zst").symlink_to(next(self.out.glob("archives/**/lib-evil*.zst")))
        self.bad("lib-evil-v1.0.0-0.1.0.tar.zst' is no plain file", "check", "Check the plan", cwd=self.repository)

    def test_a_plan_that_says_nothing_changes(self):
        self.pack()
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        self.signed()
        self.uploaded()
        self.values["inputs.mode"] = "publish"
        self.pack("lib-b")
        self.build()
        self.plan_job()
        shutil.rmtree(self.checked)
        (self.out / "index.json").unlink()
        self.bad("nothing changes, and that is wrong: lib-b-v1.0.0-0.1.0.tar.zst is not live", "check", "Check the plan",
                 cwd=self.repository)
        self.list("withdrawn", "lib-a@v1.0.0 0.1.0 wrong")
        self.values["inputs.mode"] = "withdraw"
        self.bad("nothing changes, and that is wrong: lib-a@v1.0.0 is withdrawn", "check", "Check the plan", cwd=self.repository)

    def test_a_plan_that_somebody_tampered_with(self):
        """What the job Plan leaves goes to nobody, when check does not make the same index."""
        self.pack()
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        path = self.out / "index.json"
        good = path.read_bytes()
        for before, after in ((b'"sequence": 1', b'"sequence": 2'), (b'"lib-a"', b'"app-a"'), (TWO.encode(), b"3" * 40)):
            self.assertIn(before, good)
            path.write_bytes(good.replace(before, after))
            shutil.rmtree(self.checked, ignore_errors=True)
            with self.subTest(before):
                self.bad("check_plan: ", "check", "Check the plan", cwd=self.repository)
                self.assertFalse(self.checked.exists())
        path.write_bytes(good)
        self.values["inputs.mode"] = "publish"
        self.bad("add --bootstrap", "check", "Check the plan", cwd=self.repository)
        self.values["inputs.mode"] = "publish --bootstrap"
        self.bad("there is no such mode", "check", "Check the plan", cwd=self.repository)
        self.values.update({"inputs.mode": "bootstrap", "inputs.lost_commit": TWO})
        self.bad("--lost-commit names 2+, but the published commit is none", "check", "Check the plan", cwd=self.repository)

    def test_the_build_that_fetch_left(self):
        self.pack()
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.good("fetch", "Fetch the build", cwd=self.repository)
        pack = next((self.temp / "build").iterdir())
        before = pack.read_bytes()
        other = pack.with_name("lib-z-v1.0.0-0.1.0.tar.zst")
        for change, back in ((lambda: pack.write_bytes(before + b"\0"), lambda: pack.write_bytes(before)),
                             (lambda: pack.rename(other), lambda: other.rename(pack)),
                             (lambda: other.write_bytes(before), other.unlink)):
            change()
            self.bad("not the files that fetch left", "plan", "Plan", cwd=self.repository)
            back()
        self.good("plan", "Plan", cwd=self.repository)

    def test_outputs_that_jobs_ask_for(self):
        self.pack()
        self.build()
        self.values["inputs.mode"] = "bootstrap"
        self.plan_job()
        for job in ("fetch", "check"):
            for name in JOBS[job]["outputs"]:
                self.assertIn(f"steps.{job}.outputs.{name}", self.values)

    def test_inputs(self):
        for run_id in ("", "x", "5 --to /", "-5", "5\n6", "05", "$(id)"):
            self.values["inputs.run_id"] = run_id
            with self.subTest(run_id):
                self.bad("run_id is no number", "fetch", "Fetch the build", cwd=self.repository)
        self.values.update({"inputs.run_id": "5", "inputs.source": "$(id)"})
        self.bad("fetch_build: ", "fetch", "Fetch the build", cwd=self.repository)
        self.values.update({"inputs.mode": "publish --bootstrap", "needs.fetch.outputs.commit": TWO,
                            "needs.fetch.outputs.published": "none"})
        self.bad("there is no such mode", "plan", "Plan", cwd=self.repository)

    def test_a_new_channel_needs_its_mode(self):
        self.pack()
        self.build()
        self.good("fetch", "Fetch the build", cwd=self.repository)
        for mode in ("plan", "publish"):
            self.values["inputs.mode"] = mode
            self.bad("add --bootstrap", "plan", "Plan", cwd=self.repository)


class SignJobTest(ShellCase):
    def test_good(self):
        self.first()
        folder = self.tmp / "sign" / "signed"
        self.assertEqual([path.name for path in folder.iterdir()], ["index.signed.json"])
        data = (folder / "index.signed.json").read_bytes()
        self.assertEqual(self.values["needs.sign.outputs.signed_sha256"], hashlib.sha256(data).hexdigest())
        for text in ("entry 4711 ", self.values["needs.check.outputs.index_sha256"], hashlib.sha256(data).hexdigest()):
            self.assertIn(text, self.shown.read_text())

    def test_another_index_or_another_hash(self):
        self.first()
        path, name = self.checked / "index.json", "needs.check.outputs.index_sha256"
        good, value = path.read_bytes(), self.values[name]
        for data, wanted in ((good + b"\n", value), (b"", value), (None, value), (None, ""), (good, ""), (good, "0" * 64)):
            path.unlink() if data is None else path.write_bytes(data)
            self.values[name] = wanted
            with self.subTest(gone=data is None, wanted=wanted):
                self.assertNotEqual(self.sign_job().returncode, 0)
                self.assertFalse((self.tmp / "sign" / "bundle.json").exists())
            path.write_bytes(good)

    def test_main_has_changed(self):
        self.first()
        for commit, message in (("c" * 40, "main has changed since this plan: plan again"), (None, "main cannot be read"),
                                ("", "main has changed")):
            self.main_is(commit)
            done = self.sign_job()
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(message, done.stdout)
            self.assertFalse((self.tmp / "sign" / "bundle.json").exists())

    def test_an_object_that_is_not_made_right(self):
        self.first()
        base64 = shutil.which("base64")
        self.program("base64", f"""#!/bin/sh
if [ "$1" = -d ]; then exec {base64} -d; fi
head -c 30 | {base64}
""")
        self.assertNotEqual(self.sign_job().returncode, 0)
        self.assertEqual((self.tmp / "output").read_text(), "")

    def test_the_cosign_that_is_downloaded(self):
        # It gets the power to sign, so other bytes than the pinned ones must not come through.
        self.program("curl", """#!/bin/sh
echo "$*" > asked
echo "another program" > cosign
""")
        self.bad("FAILED", "sign", "cosign")
        self.assertRegex((self.tmp / "sign" / "asked").read_text(),
                         r"^-fsSL --proto =https --proto-redir =https --retry 3 -o cosign https://github\.com/sigstore/cosign/\S+\n$")
        self.assertFalse((self.temp / "bin").exists())

    def test_another_identity(self):
        self.first()
        for identity in (signed_index.IDENTITY.replace("main", "main2"), signed_index.IDENTITY.replace("publish", "test")):
            self.assertNotEqual(self.sign_job(FAKE_IDENTITY=identity).returncode, 0)
            self.assertFalse((self.tmp / "sign" / "signed").exists())


class UploadJobTest(ShellCase):
    def test_new_channel(self):
        self.first()
        self.uploaded()
        self.assertEqual(self.live.everything(), self.wanted())
        archives = sorted(key for key in self.wanted() if key.endswith(".zst"))
        self.assertEqual(self.calls(), [["list-objects-v2", CHANNEL + "/", None],
                                        *(["put-object", key, "*"] for key in archives), ["get-object", SIGNED, None],
                                        ["put-object", SIGNED, "*"], ["put-object", PLAIN, None]])
        self.assertIn("2 archives", self.shown.read_text())

    def test_next_index(self):
        self.second()
        before = self.live.everything()
        etag = f'"{hashlib.md5(before[SIGNED]).hexdigest()}"'
        self.uploaded()
        self.assertEqual(self.live.everything(), {**before, **self.wanted()})
        self.assertIn(["put-object", SIGNED, etag], self.calls())

    def test_a_plan_without_archives(self):
        self.first()
        self.uploaded()
        self.list("withdrawn", "lib-b@v1.0.0 0.1.0 a test")
        self.planned_job()
        self.assertFalse((self.out / "archives").exists())
        self.signed()
        self.uploaded()
        self.assertIn("0 archives", self.shown.read_text())

    def test_a_changed_byte_in_every_file(self):
        self.first()
        signed = self.tmp / "sign" / "signed" / "index.signed.json"
        archives = sorted((self.out / "archives").rglob("*.zst"))
        self.assertEqual(len(archives), 2)
        for path in [signed, self.checked / "index.json", self.checked / "archives", *archives]:
            before = path.read_bytes()
            for data in (before + b"\n", None):
                path.unlink() if data is None else path.write_bytes(data)
                with self.subTest(path.name, gone=data is None):
                    self.assertNotEqual(self.upload_job().returncode, 0)
                    self.assertEqual(self.calls(), [])
                path.write_bytes(before)
        for name in ("check.outputs.index_sha256", "check.outputs.archives_sha256", "sign.outputs.signed_sha256"):
            before = self.values[f"needs.{name}"]
            self.values[f"needs.{name}"] = ""
            self.assertNotEqual(self.upload_job().returncode, 0)
            self.assertEqual(self.calls(), [])
            self.values[f"needs.{name}"] = before

    def test_only_what_the_index_names_is_written(self):
        self.first()
        wanted = self.wanted()
        for name in ("archives/other.tar.zst", f"archives/{CHANNEL}/lib-a/v1.0.0/x.tar.zst", f"archives/{SIGNED}", "index.json"):
            path = self.out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"of the plan alone")
        self.uploaded()
        self.assertEqual(self.live.everything(), wanted)

    def test_a_secret_that_is_not_set(self):
        self.first()
        self.values["secrets.R2_ENDPOINT"] = ""
        self.stops("null or not set")
        self.assertEqual(self.calls(), [])

    def test_the_live_index_changed(self):
        self.second()
        path = self.store / "objects" / SIGNED
        for data in (OTHER, b"no JSON", b"", None):
            path.unlink() if data is None else path.write_bytes(data)
            plain = self.live.everything()[PLAIN]
            with self.subTest(data=data):
                self.stops("plan again")
                self.assertEqual(self.live.everything().get(SIGNED), data)
                self.assertEqual(self.live.everything()[PLAIN], plain)

    def test_a_new_channel_that_is_there(self):
        self.first()
        (self.store / "objects" / SIGNED).parent.mkdir(parents=True)
        (self.store / "objects" / SIGNED).write_bytes(OTHER)
        self.stops("plan again")
        self.assertEqual(self.live.everything()[SIGNED], OTHER)

    def test_a_second_writer_between_read_and_write(self):
        for start in (self.first, self.second):
            shutil.rmtree(self.tmp / "packs", ignore_errors=True)
            self.empty_bucket()
            start()
            call = 2 + len(list((self.out / "archives").rglob("*.zst")))  # the read of the live index
            if start == self.first:
                (self.store / "objects" / CHANNEL).mkdir(parents=True)
            with self.subTest(start.__name__):
                self.stops("was not written", FAKE_FAULT=json.dumps({"call": call, "writes": SIGNED}),
                           FAKE_OTHER=OTHER.decode())
                self.assertEqual(self.calls()[-2][:2], ["get-object", SIGNED])
                self.assertEqual(self.live.everything()[SIGNED], OTHER)
                self.stops("plan again")
                self.assertEqual(self.live.everything()[SIGNED], OTHER)

    def test_died_at_every_call_and_run_again(self):
        for start, calls in ((self.first, 6), (self.second, 5)):
            shutil.rmtree(self.tmp / "packs", ignore_errors=True)
            self.empty_bucket()
            start()
            old = self.live.everything()
            for call in range(1, calls + 1):
                for dies in ("before", "after"):
                    self.empty_bucket()
                    for key, data in old.items():
                        (self.store / "objects" / key).parent.mkdir(parents=True, exist_ok=True)
                        (self.store / "objects" / key).write_bytes(data)
                    with self.subTest(start.__name__, call=call, dies=dies):
                        self.stops("InternalError", FAKE_FAULT=json.dumps({"call": call, "dies": dies}))
                        self.assertEqual(len(self.calls()), call)
                        now = self.live.everything()
                        self.assertIn(now.get(SIGNED), (old.get(SIGNED), self.wanted()[SIGNED]))
                        if now.get(SIGNED) != old.get(SIGNED):
                            for key in self.wanted():
                                self.assertTrue(key == PLAIN or key in now, key)
                        self.uploaded()
                        self.assertEqual(self.live.everything(), {**old, **self.wanted()})
                        self.uploaded()

    def test_main_has_changed(self):
        for start in (self.first, self.second):
            shutil.rmtree(self.tmp / "packs", ignore_errors=True)
            self.empty_bucket()
            self.main_is(MAIN)
            start()
            before = self.live.everything()
            for commit, message in (("c" * 40, "main has changed since this plan: plan again"), (None, "main cannot be read"),
                                    ("", "main has changed")):
                self.main_is(commit)
                with self.subTest(start.__name__, commit=commit):
                    self.stops(message)
                    now = self.live.everything()
                    self.assertEqual([now.get(key) for key in (SIGNED, PLAIN)], [before.get(key) for key in (SIGNED, PLAIN)])

    def test_died_after_the_index_and_main_has_changed(self):
        self.second()
        for call, dies in ((5, "before"), (3, "after")):  # the archive is there the second time
            self.stops("InternalError", FAKE_FAULT=json.dumps({"call": call, "dies": dies}))
        self.assertNotEqual(self.live.everything()[PLAIN], self.wanted()[PLAIN])
        self.assertEqual(self.live.everything()[SIGNED], self.wanted()[SIGNED])
        for commit in ("c" * 40, None):
            self.main_is(commit)
            self.uploaded()
        self.assertEqual(self.live.everything()[PLAIN], self.wanted()[PLAIN])

    def test_signed_twice(self):
        self.second()
        self.stops("InternalError", FAKE_FAULT='{"call": 5, "dies": "before"}')
        written = self.live.everything()[SIGNED]
        self.signed()
        self.assertNotEqual(self.wanted()[SIGNED], written)
        self.uploaded()
        self.assertEqual(self.live.everything()[SIGNED], self.wanted()[SIGNED])

    def test_two_plans_that_waited(self):
        self.first()
        self.uploaded()
        self.pack("lib-c")
        self.planned_job()
        self.signed()
        shutil.copytree(self.out, self.tmp / "out-c")
        shutil.copytree(self.checked, self.tmp / "checked-c")
        shutil.copytree(self.tmp / "sign" / "signed", self.tmp / "signed-c")
        values = dict(self.values)
        self.pack("lib-d")
        self.planned_job()
        self.signed()
        self.uploaded()
        after = self.live.everything()
        self.values, self.out, self.checked = values, self.tmp / "out-c", self.tmp / "checked-c"
        shutil.rmtree(self.tmp / "sign" / "signed")
        shutil.copytree(self.tmp / "signed-c", self.tmp / "sign" / "signed")
        self.stops("plan again")
        self.assertEqual(self.live.everything(), after)

    def test_an_archive_that_is_there(self):
        self.second()
        key = next(key for key in self.wanted() if "lib-c" in key)
        path = self.store / "objects" / key
        path.parent.mkdir(parents=True)
        path.write_bytes(b"other bytes")
        before = self.live.everything()
        self.stops("in the bucket already, with other bytes")
        self.assertEqual(self.live.everything(), before)
        path.write_bytes(self.wanted()[key])
        # Written by somebody after the list was made, and then in the list.
        self.uploaded(FAKE_FAULT='{"call": 1, "misses": true}')
        self.assertEqual([call[0] for call in self.calls() if call[1] == key], ["put-object", "get-object"])
        self.uploaded()
        self.assertEqual([call[:2] for call in self.calls() if call[1] in (key, CHANNEL + "/")],
                         [["list-objects-v2", CHANNEL + "/"]])

    def test_what_the_public_address_gives(self):
        self.first()
        for key in self.wanted():
            self.live[key] = b"other bytes"
            with self.subTest(key):
                self.stops(f"{re.escape(key)} is written, but the public address does not give it")
            del self.live[key]
            self.uploaded()

    def test_a_cache_with_an_old_answer_is_passed(self):
        self.first()
        self.live[PLAIN] = lambda query: (self.store / "objects" / PLAIN).read_bytes() if query else b"old"
        self.uploaded()

    def test_a_public_address_that_is_slow(self):
        self.first()
        answers = [b"old", b"old"]
        self.live[SIGNED] = lambda query: answers.pop() if answers else (self.store / "objects" / SIGNED).read_bytes()
        self.uploaded()


class KeylessTest(ShellCase):
    def test_the_refusal_has_to_be_for_the_identity(self):
        own = "skylence-org/lsp-channels/.github/workflows/keyless-test.yml@refs/heads/x"
        cosign = (self.tmp / "bin" / "cosign").read_text()
        job = ("sign", "Sign and verify", "keyless-test.yml")
        self.good(*job, GITHUB_WORKFLOW_REF=own, FAKE_IDENTITY=f"https://github.com/{own}")
        self.bad("no matching CertificateIdentity", *job, GITHUB_WORKFLOW_REF="x/y", FAKE_IDENTITY=f"https://github.com/{own}")
        self.program("cosign", cosign.replace("no matching CertificateIdentity found", "no network"))
        self.bad("no network", *job, GITHUB_WORKFLOW_REF=own, FAKE_IDENTITY=f"https://github.com/{own}")
        self.program("cosign", cosign.replace('if options != wanted:', 'if False:'))
        self.bad("good for publish.yml too", *job, GITHUB_WORKFLOW_REF=own, FAKE_IDENTITY=f"https://github.com/{own}")

    def test_the_text_of_the_real_cosign(self):
        text = re.search(r"grep -qF '(.*)' error", step("keyless-test.yml", "sign", "Sign and verify")["run"])[1]
        self.assertIn(text, test_signed_index.RealSignatureTest().problem(identity=signed_index.IDENTITY))

    def test_what_a_real_certificate_says(self):
        folder = self.tmp / "sign"
        folder.mkdir()
        shutil.copy(PACKS / "test" / "keyless" / "checksums.txt.sigstore.json", folder / "bundle.json")
        said = self.good("sign", "What the certificate says", "keyless-test.yml", GITHUB_WORKFLOW_REF="w",
                         RUNNER_ENVIRONMENT="r", GITHUB_REPOSITORY_ID="1", GITHUB_REPOSITORY_OWNER_ID="2")
        self.assertRegex(said, r"\| \.1\.9 workflow \| https://github\.com/goreleaser/\S+@refs/tags/v2\.20\.7 \| https://github\.com/w \|")
        self.assertRegex(said, r"\| \.1\.11 runner \| github-hosted \| r \|")
        self.assertRegex(said, r"\| \.1\.15 repository \| \d+ \| 1 \|")
        self.assertRegex(said, r"\| \.1\.17 owner \| \d+ \| 2 \|")


if __name__ == "__main__":
    unittest.main()

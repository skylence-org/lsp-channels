# Publishing

For the person who starts a publication or approves one. Everything is done by the workflow [Publish](../.github/workflows/publish.yml).

- A **source** is one build in one repository, which is not public. [channels.json](../channels.json) says which source may bring which packs into which channel.
- The **live index** is the one that clients download now.
- A **plan** is the next index of a channel with all that belongs to it. Everything is decided in it, before anybody approves.

The workflow has five jobs: Fetch, Plan, Check, Sign and Upload.

## Start a run

Run the workflow Publish on `main` with a source, the id of the run that built its packs (the long number in its address, not the `#12` in the list), and a mode:

| mode | does |
|---|---|
| `plan` | writes the plan, checks it, and ends with their two summaries |
| `publish` | the same, waits for the approval, signs and uploads |
| `bootstrap` | the same for a channel that has no index yet |
| `withdraw` | takes out what `withdrawn/` names, without a build and its `run_id` |

When the plan of a build changes nothing, the run ends well after the job Check, which looks whether that is true. A build that brings nothing new is not enough for that: its plan can still take out what `withdrawn/` names, and in the mode `publish` it then waits for the approval. A `withdraw` that takes nothing out fails, and so does a `bootstrap` without a pack to publish.

The build has to be a run of `main` that ran on runners of GitHub in every attempt. Once the source has published, its commit has to be the last published one or come after it, and any other is refused.

### Correct a release

A published release does not change by itself. Build it with a higher `pack_version` and add a line to the list of its channel in `replace/`, for example `replace/ruby/dependency-indexes.txt`. The line names the release and this `pack_version`. Then publish that build.

### Take a release out

Add its line to the list of its channel in `withdrawn/`, for example `withdrawn/ruby/dependency-indexes.txt`, and run the mode `withdraw`. It stays out until a corrected pack comes.

`withdrawn/` does not exist yet. A list is named after the whole path of its channel, as in [channels.json](../channels.json). A file with another name, such as `withdrawn/ruby.txt`, stops the plans of every source. [channels.py](../packs/channels.py) describes the lines of both. They are for a release however it is spelled: `lib-demo@1.2` is `lib-demo@v1.2.0`, and two published releases may not be equal that way.

### After a force push

When a force push took the last published commit out of the history of its repository, nothing passes any more. Look at what the force push changed. Then name the lost commit as `lost_commit` in the workflow, or with `--after-force-push COMMIT` for fetch_build.py.

This is refused while the commit is still on `main` there, and so is a build that does not come after the place where `main` went another way. When GitHub no longer has the lost commit, nobody can compare. The summary says in bold that it was given.

## Approve a run

There are two summaries to read:

- **Check** says what will be signed: the sha256 of the index, all that is new, replaced and withdrawn, which files of the build are not in it, and which live packs are not built any more. Those stay published until `withdrawn/` takes them out.
- **Plan** says how each replaced pack differs, and that all of them passed the checks. Nobody checks its word for that.

Then open the job Check itself, and compare what its step "Check the plan" printed with the summary: each new, replaced and withdrawn release, the numbers and the sha256. No other job can write that log. A hostile pack could make the job Plan write a summary that looks like that of Check.

### When not to approve

- You know a later live index than the one the summary names, by its sequence or its time. Then somebody put an old one back.
- The summary says that the channel is new, and you know that it is not.
- The comparison shows that the commit of the build is older than the last published one.
- A table is cut. What it does not show is signed all the same.
- A line in `withdrawn/` "stays published", and it was meant to go.
- A pack that was withdrawn before is under New, and nobody corrected it.
- `lost_commit` was given, which the summary says at its top, and you know of no force push.
- The log of the job Check does not name the same sha256, numbers and releases as the summary.
- A file of the build is left out, and nobody says why.
- A pack that is not built any more was meant to go. Withdraw it first.
- The run is at another attempt than the one you read.
- Another plan of this channel is approved already.

Something merged here since the plan needs no look: the job Sign stops by itself.

## When it stops

- **The upload failed.** Choose "Re-run failed jobs". It goes on from where it stopped, or says why not. Not "Re-run all jobs": that makes a new plan, for a new approval.
- **"plan again".** The live index changed after the plan was made, or something was merged here since. A plan follows the rules of its commit, and a new line in `withdrawn/` would not be in it. Start the workflow anew.
- **Two plans of one channel wait at the same time.** Approve one and reject the other. When both are approved, only the first one uploaded is published, but the other one has a good signature that everybody can download.

## What has to be set up

Three environments, all for the branch `main` only. No secret belongs to the repository or the organisation, and no signing key is kept anywhere: the index is signed with the identity of the workflow.

| environment | variables | secrets | rule |
|---|---|---|---|
| `fetch` | `APP_CLIENT_ID` | `APP_PRIVATE_KEY` | |
| `publish` | | | an approval, administrators cannot pass it by |
| `upload` | | `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | |

- `R2_ENDPOINT` is the S3 address of the account at R2, the file storage of Cloudflare: `https://ACCOUNT_ID.r2.cloudflarestorage.com`. It is a secret only because the id of the account is in it, and everybody can read the logs.
- The key for R2 has "Object Read & Write" for the bucket that [publish.yml](../.github/workflows/publish.yml) names at its top, beside its public address, and for no other.
- The GitHub App has the repository permissions Actions: read and Contents: read, nothing else. It is installed in the repositories of the sources, and may be in others that will become one. Its token is good for all of them, and [channels.json](../channels.json) alone says which build may publish.

[Keyless test](../.github/workflows/keyless-test.yml), another workflow, signs a file with an identity of its own and shows what the certificate says. It publishes nothing.

## Tests

They need cosign 3, zstd, jq and any `python3` from 3.9 on the `PATH`, and [uv](https://docs.astral.sh/uv/) for the Python packages. The network is needed for the installation only: the tests talk to servers on localhost.

```sh
uv venv --python 3.14 ~/.cache/lsp-packs/venv        # outside the repository
uv pip install --python ~/.cache/lsp-packs/venv/bin/python --require-hashes -r packs/requirements.txt -r packs/test/requirements.txt

~/.cache/lsp-packs/venv/bin/python -B -m unittest discover -s packs/test
```

[test.yml](../.github/workflows/test.yml) runs them for every pull request, with pinned versions of everything.

In most tests a small program takes the place of cosign, because nobody can make a keyless signature offline. The real cosign runs on a real one, the signed checksums of a GoReleaser release in [packs/test/keyless](../packs/test/keyless).

## From a build to a plan by hand

This is what the first three jobs of the workflow do. The token has to be able to read Actions and Contents of the repository of the source, and `BASE_URL` is at the top of publish.yml:

```sh
# needs cosign 3 and Python 3.14
GH_TOKEN=... python packs/fetch_build.py --source ruby --run-id N --base-url "$BASE_URL" --to build > fetched
. ./fetched    # commit=... and published=...
python packs/channel_index.py plan --source ruby --packs build --commit "$commit" --published "$published" \
  --base-url "$BASE_URL" --issued-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --out plan
python packs/check_plan.py --source ruby --index plan/index.json --commit "$commit" --published "$published" \
  --run-id N --build build --base-url "$BASE_URL" --out checked
```

`published` is the last published commit, with which fetch_build.py compared the build. When the live index names another one by the time of the plan, the plan is refused. To withdraw without a build, `plan --withdraw-only` takes the place of `--packs`, `--commit` and `--published`. Take `build` from fetch_build.py and not from the plan.

`checked/` then has the exact bytes to sign, a sha256 of each new archive, and `summary.md`, the summary of Check. The `--help` of each program lists its files.

## Which file does what

- [publish.yml](../.github/workflows/publish.yml) publishes the packs of one build. It is the only workflow whose signatures count.
- [channels.json](../channels.json) lists the sources. [channels.py](../packs/channels.py) reads it and describes the fields.
- [write_pack.py](../packs/write_pack.py) and [validate_pack.py](../packs/validate_pack.py) write a pack and check one. [packs.md](packs.md) has the format.
- [fetch_build.py](../packs/fetch_build.py) fetches the packs of a build, if the build may be published at all.
- [channel_index.py](../packs/channel_index.py) plans the next index of a channel, and checks a channel that is live. [signed_index.py](../packs/signed_index.py) has the checks of a signed index.
- [check_plan.py](../packs/check_plan.py) goes over a plan without opening a pack. [next_index.py](../packs/next_index.py) has the rules that it shares with the plan, and [plan_summary.py](../packs/plan_summary.py) writes what the approver reads.

The packs are made for the skylence language servers, and this repository is the home of these tools. The repositories that build packs copy them from here. No pack is built here, and nothing that a build hands over is run. No language server is here either, and no program for one.

## Why it is built this way

The job Plan opens the packs, and strangers wrote what is in them. So its word alone is not enough for a signature.

The job Check takes the index of the plan as text of a stranger. It reads the live one itself, and makes the next one again from that, the new entries, `withdrawn/` and `replace/`. Unless both are equal to the byte, it refuses. It also refuses an entry that this source may not bring, and a new one whose archive is not in the build with the same size and sha256. It hashes the archives, opens none, and needs nothing but Python and cosign.

Code that got into the job Plan through a pack could write anything into its summary. It could not sign, bring in other bytes than those of the build, or change a pack of another source. [SECURITY.md](../SECURITY.md) lists what stays the word of this job.

The last two jobs decide nothing any more: they compare hashes, one signs, the other uploads. Sign takes the hash from Check and from nowhere else.

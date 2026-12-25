# lsp-channels

Publishes the dependency packs of the skylence language servers. A pack holds the declarations of one published open source package: names, places, signatures and comments. A language server that has the pack can answer for a dependency it never indexed. The format is in [docs/packs.md](docs/packs.md).

**Work in progress: nothing is published from here yet.**

## What this is

Each language has a channel, a folder at a public address with an index and the packs. The packs are built in other repositories, which are not public. This one takes a finished pack from a build, checks it, puts it into the index of its channel, signs the index and uploads both.

- [publish.yml](.github/workflows/publish.yml) publishes the packs of one build. It is the only workflow whose signatures count.
- [channels.json](channels.json) says which build may bring which packs into which channel. [packs/channels.py](packs/channels.py) reads it and describes the fields.
- [packs/write_pack.py](packs/write_pack.py) and [packs/validate_pack.py](packs/validate_pack.py) write a pack and check one.
- [packs/fetch_build.py](packs/fetch_build.py) fetches the packs of a build, if the build may be published at all.
- [packs/channel_index.py](packs/channel_index.py) plans the next index of a channel, and checks a channel that is live. [packs/signed_index.py](packs/signed_index.py) has the checks of a signed index.
- [packs/check_plan.py](packs/check_plan.py) goes over a plan without opening a pack. [packs/next_index.py](packs/next_index.py) has the rules that it shares with the plan, and [packs/plan_summary.py](packs/plan_summary.py) writes what the approver reads.
- `withdrawn/{channel}.txt` names releases that leave a channel, `replace/{channel}.txt` those that may get a corrected pack. Neither exists yet. [packs/channels.py](packs/channels.py) describes their lines.

This repository is the home of these tools. The repositories that build packs copy them from here.

### From a build to a plan

Everything is decided before anybody approves, and written down in one folder:

```sh
# needs cosign 3 and Python 3.14
GH_TOKEN=... python packs/fetch_build.py --source ruby --run-id N --base-url "$BASE_URL" --to build > fetched
. ./fetched    # commit=... and published=...
python packs/channel_index.py plan --source ruby --packs build --commit "$commit" --published "$published" \
  --base-url "$BASE_URL" --issued-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --out plan
python packs/check_plan.py --source ruby --index plan/index.json --commit "$commit" --published "$published" \
  --run-id N --build build --base-url "$BASE_URL" --out checked
```

This is what the first three jobs of publish.yml do. `published` is the commit that the build was compared with. When the live index names another one by the time of the plan, the plan is refused.

The plan opens the packs, and strangers wrote what is in them. So its word alone is not enough for a signature. check_plan.py takes the index of the plan as text of a stranger, reads the live one itself, and makes the next one again from that, the new entries and the two lists. Unless both are equal to the byte, it refuses. It also refuses a new entry whose archive is not in the build with the same size and sha256, so take `build` from fetch_build.py and not from the plan. It hashes the archives, opens none, and needs nothing but Python and cosign.

`checked/` then has the exact bytes to sign, a sha256 of each new archive, and `summary.md` with all that is new, replaced, withdrawn and left out of the build. It also names the live packs that the build brings no release of: they stay published until `withdrawn/` takes them out. What only the plan can say is in [SECURITY.md](SECURITY.md). The last two jobs decide nothing any more: they compare hashes, one signs, the other uploads. The `--help` of each program lists its files.

A published release does not change by itself. To correct one, build it with a higher `pack_version` and add a line to `replace/` that names both. The lines are for a release however it is spelled: `lib-demo@1.2` is `lib-demo@v1.2.0`, and two published releases may not be equal that way. To take one out, add its line to `withdrawn/`, and it stays out until a corrected pack comes. That needs no build: `plan --withdraw-only` takes the place of `--packs`, `--commit` and `--published`.

fetch_build.py takes a run of `main` that ran on runners of GitHub in every attempt, and refuses a commit that does not come after the last published one. When a force push took that one out of the history of its repository, nothing passes any more. Then a maintainer looks at what the force push changed, and names the lost commit with `--after-force-push COMMIT`, or as `lost_commit` in the workflow. While the commit is still on `main` there, this is refused, and so is a build that does not come after the place where `main` went another way. When GitHub no longer has the lost commit, nobody can compare. The summary says in bold that it was given.

### Publish

Run the workflow Publish on `main` with a source, the id of the run that built its packs (the long number in its address, not the `#12` in the list), and a mode:

| mode | does |
|---|---|
| `plan` | writes the plan, checks it, and ends with their two summaries |
| `publish` | the same, waits for the approval, signs and uploads |
| `bootstrap` | the same for a channel that has no index yet |
| `withdraw` | takes out what `withdrawn/` names, without a build and its `run_id` |

A plan that changes nothing ends well after the job Check, which looks whether that is true. The approver reads two summaries, and the next section:

- **Check** says what will be signed: the sha256 of the index, all that is new, replaced and withdrawn, which files of the build are not in it, and which live packs are not built any more. This job read the live index itself, opened no pack, and refuses an index that does not follow from the two lists and the entries of this source, or an archive that the job Fetch did not take from the build. The job Sign takes the hash from here and from nowhere else.
- **Plan** says how each replaced pack differs, and that all of them passed the checks. This is the only job that opens packs, so nobody checks its word for that. Code that got in through a pack could write anything into this summary, also one that looks like that of Check. It could not sign, bring in other bytes than those of the build, or change a pack of another source. [SECURITY.md](SECURITY.md) lists what stays its word.

So open the job Check itself, and compare what its step "Check the plan" printed with the summary: each new, replaced and withdrawn release, the numbers and the sha256. No other job can write that log.

When an upload fails or the run stops:

- **The upload failed.** Choose "Re-run failed jobs". It goes on from where it stopped, or says why not. Not "Re-run all jobs": that makes a new plan, for a new approval.
- **"plan again".** The live index changed after the plan was made, or something was merged here since. A plan follows the rules of its commit, and a new line in `withdrawn/` would not be in it. Start the workflow anew.
- **Two plans of one channel wait at the same time.** Approve one and reject the other. When both are approved, only the first one uploaded is published, but the other one has a good signature that everybody can download.

Keyless test, the workflow beside it, signs a file with an identity of its own and shows what the certificate says. It publishes nothing.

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

### What has to be set up

Three environments, all for the branch `main` only. No secret belongs to the repository or the organisation.

| environment | variables | secrets | rule |
|---|---|---|---|
| `fetch` | `APP_CLIENT_ID` | `APP_PRIVATE_KEY` | |
| `publish` | | | an approval, administrators cannot pass it by |
| `upload` | | `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | |

- `R2_ENDPOINT` is the S3 address of the account, `https://ACCOUNT_ID.r2.cloudflarestorage.com`. It is a secret only because the id of the account is in it, and everybody can read the logs.
- The key for R2 has "Object Read & Write" for the bucket that [publish.yml](.github/workflows/publish.yml) names at its top, beside its public address, and for no other.
- The GitHub App has the repository permissions Actions: read and Contents: read, nothing else, and is installed only in the repositories of the sources. Its token is good for all of them.

## What this is not

- No language server is here, and no program for one. Only packs come from here.
- No pack is built here, and nothing that a build hands over is run.
- There is no signing key, here or in the settings of the repository. An index will be signed with the identity of the publishing workflow ([Sigstore](https://docs.sigstore.dev), "keyless").

The packs carry the licences of the packages they were made from. [LICENSE](LICENSE) is for what is in this repository.

## Check a channel yourself

*Valid from the first publication on. Before that there is nothing to download.*

A channel has one signed object, `index.signed.json`, with the index in base64 and its Sigstore bundle. With curl, jq and [cosign](https://github.com/sigstore/cosign) 3:

```sh
BASE_URL=https://packs.skylence.be
CHANNEL=ruby/dependency-indexes

rm -f index.json &&
curl -fsSo index.signed.json "$BASE_URL/$CHANNEL/index.signed.json" &&
jq -r .index index.signed.json | base64 -d > index.unchecked &&
jq .bundle index.signed.json > index.bundle &&
cosign verify-blob --bundle index.bundle \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/skylence-org/lsp-channels/.github/workflows/publish.yml@refs/heads/main \
  index.unchecked &&
jq -e --arg channel "$CHANNEL" '.channel == $channel' index.unchecked &&
mv index.unchecked index.json &&
jq '{sequence, issued_at}' index.json
```

Use `index.json` only when all of this went through: the commands stop at the first one that fails, and then there is no such file. Give the identity as a whole and never as a pattern, because another workflow or another branch of this repository is not to be trusted. The comparison of `channel` refuses the signed index of another channel.

An old index keeps its good signature, so somebody could give you one from before a pack was withdrawn. Two fields help against that:

- `sequence` grows by one with each new index of a channel. Remember the last one you accepted, and refuse a lower one, and the same one with other content.
- `issued_at` is the time of the plan, in UTC. When it is old, ask whether the channel is still kept up or somebody holds newer ones back.

The same checks as a program, which needs Python 3.9 and cosign, and can fetch and compare packs too. It does not remember the last `sequence` for you:

```sh
python3 packs/channel_index.py verify --channel ruby/dependency-indexes --base-url "$BASE_URL" --archives gem-rack@v3.2.9
```

The index has the sha256 of every pack, so compare that with the archive you downloaded. What a good signature means, and what it does not, is in [SECURITY.md](SECURITY.md).

## Tests

They need cosign 3, zstd, jq and any `python3` from 3.9 on the `PATH`, and [uv](https://docs.astral.sh/uv/) for the Python packages. The network is needed for the installation only: the tests talk to servers on localhost.

```sh
uv venv --python 3.14 ~/.cache/lsp-packs/venv        # outside the repository
uv pip install --python ~/.cache/lsp-packs/venv/bin/python --require-hashes -r packs/requirements.txt -r packs/test/requirements.txt

~/.cache/lsp-packs/venv/bin/python -B -m unittest discover -s packs/test
```

[test.yml](.github/workflows/test.yml) runs them for every pull request, with pinned versions of everything.

In most tests a small program takes the place of cosign, because nobody can make a keyless signature offline. The real cosign runs on a real one, the signed checksums of a GoReleaser release in [packs/test/keyless](packs/test/keyless).

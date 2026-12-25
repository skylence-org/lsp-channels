# lsp-channels

Publishes the dependency packs of the skylence language servers. A pack holds the declarations of one published open source package: names, places, signatures and comments. A language server that has the pack can answer for a dependency it never indexed. The format is in [docs/packs.md](docs/packs.md).

**Work in progress: nothing is published from here yet.** The workflow that will do it, `.github/workflows/publish.yml`, is not here so far.

## What this is

Each language has a channel, a folder at a public address with an index and the packs. The packs are built in other repositories, which are not public. This one takes a finished pack from a build, checks it, puts it into the index of its channel, signs the index and uploads both.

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
# needs Python 3.14
GH_TOKEN=... python packs/fetch_build.py --source ruby --run-id N --base-url "$BASE_URL" --to build > fetched
. ./fetched    # commit=... and published=...
python packs/channel_index.py plan --source ruby --packs build --commit "$commit" --published "$published" \
  --base-url "$BASE_URL" --issued-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --out plan
python packs/check_plan.py --source ruby --index plan/index.json --commit "$commit" --published "$published" \
  --run-id N --build build --base-url "$BASE_URL" --out checked
```

`published` is the commit that the build was compared with. When the live index names another one by the time of the plan, the plan is refused.

The plan opens the packs, and strangers wrote what is in them. So its word alone is not enough for a signature. check_plan.py takes the index of the plan as text of a stranger, reads the live one itself, and makes the next one again from that, the new entries and the two lists. Unless both are equal to the byte, it refuses. It also refuses a new entry whose archive is not in the build with the same size and sha256, so take `build` from fetch_build.py and not from the plan. It hashes the archives, opens none, and needs nothing but Python and cosign.

`checked/` then has the exact bytes to sign, a sha256 of each new archive, and `summary.md` with all that is new, replaced, withdrawn and left out of the build. It also names the live packs that the build brings no release of: they stay published until `withdrawn/` takes them out. What only the plan can say is in [SECURITY.md](SECURITY.md). What signs and what uploads decides nothing any more: it compares hashes. The `--help` of each program lists its files.

A published release does not change by itself. To correct one, build it with a higher `pack_version` and add a line to `replace/` that names both. The lines are for a release however it is spelled: `lib-demo@1.2` is `lib-demo@v1.2.0`, and two published releases may not be equal that way. To take one out, add its line to `withdrawn/`, and it stays out until a corrected pack comes. That needs no build: `plan --withdraw-only` takes the place of `--packs`, `--commit` and `--published`.

fetch_build.py takes a run of `main` that ran on runners of GitHub in every attempt, and refuses a commit that does not come after the last published one. When a force push took that one out of the history of its repository, nothing passes any more. Then a maintainer looks at what the force push changed, and names the lost commit with `--after-force-push COMMIT`. While the commit is still on `main` there, this is refused, and so is a build that does not come after the place where `main` went another way. When GitHub no longer has the lost commit, nobody can compare. The summary says in bold that it was given.

## What this is not

- No language server is here, and no program for one. Only packs come from here.
- No pack is built here, and nothing that a build hands over is run.
- There is no signing key, here or in the settings of the repository. An index will be signed with the identity of the publishing workflow ([Sigstore](https://docs.sigstore.dev), "keyless").

The packs carry the licences of the packages they were made from. [LICENSE](LICENSE) is for what is in this repository.

## Check a channel yourself

*Valid from the first publication on. Before that there is nothing to download.*

A channel has one signed object, `index.signed.json`, with the index in base64 and its Sigstore bundle. With curl, jq and [cosign](https://github.com/sigstore/cosign) 3:

```sh
BASE_URL=...    # the address will be named here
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

They need cosign 3 and zstd on the `PATH`, and [uv](https://docs.astral.sh/uv/) for the Python packages. The network is needed for the installation only: the tests talk to servers on localhost.

```sh
uv venv --python 3.14 ~/.cache/lsp-packs/venv        # outside the repository
uv pip install --python ~/.cache/lsp-packs/venv/bin/python --require-hashes -r packs/requirements.txt

~/.cache/lsp-packs/venv/bin/python -B -m unittest discover -s packs/test
```

[test.yml](.github/workflows/test.yml) runs them for every pull request, with pinned versions of everything.

In most tests a small program takes the place of cosign, because nobody can make a keyless signature offline. The real cosign runs on a real one, the signed checksums of a GoReleaser release in [packs/test/keyless](packs/test/keyless).

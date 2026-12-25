# lsp-channels

Publishes the dependency packs of the skylence language servers. A pack holds the declarations of one published open source package: names, places, signatures and comments. A language server that has the pack can answer for a dependency it never indexed. The format is in [docs/packs.md](docs/packs.md).

**Work in progress: nothing is published from here yet.** The workflow that will do it, `.github/workflows/publish.yml`, is not here so far.

## What this is

Each language has a channel, a folder at a public address with an index and the packs. The packs are built in other repositories, which are not public. This one takes a finished pack from a build, checks it, puts it into the index of its channel, signs the index and uploads both.

- [channels.json](channels.json) says which build may bring which packs into which channel. [packs/channels.py](packs/channels.py) reads it and describes the fields.
- [packs/write_pack.py](packs/write_pack.py) and [packs/validate_pack.py](packs/validate_pack.py) write a pack and check one.
- [packs/channel_index.py](packs/channel_index.py) keeps the index of a channel. It still signs with a key file. That will change before the first publication, see below.

This repository is the home of these tools. The repositories that build packs copy them from here.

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

The index has the sha256 of every pack, so compare that with the archive you downloaded. What a good signature means, and what it does not, is in [SECURITY.md](SECURITY.md).

## Tests

They need cosign 3 and zstd on the `PATH`, and [uv](https://docs.astral.sh/uv/) for the Python packages. They use the network for nothing but the installation, and no bucket.

```sh
uv venv --python 3.14 ~/.cache/lsp-packs/venv        # outside the repository
uv pip install --python ~/.cache/lsp-packs/venv/bin/python --require-hashes -r packs/requirements.txt

~/.cache/lsp-packs/venv/bin/python -B -m unittest discover -s packs/test    # writer, validator, channels.json
~/.cache/lsp-packs/venv/bin/python -I packs/test_channel_index.py           # the index, takes minutes
```

Without cosign or zstd the second command leaves most of its tests out and still ends well, so look for `skipped` in its last line. [test.yml](.github/workflows/test.yml) runs both for every pull request, with pinned versions of everything.

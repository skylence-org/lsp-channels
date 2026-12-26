# lsp-channels

A dependency pack is a file that describes one published library: what is declared in it, where, with which parameters, and the comment that stands there. An editor or an AI coding agent that has the pack can answer questions about the library at once. Without it, it first has to read all the source code of the library. An example is the Python library requests: a pack of it says that `requests.get` is declared in `api.py`, that it takes `url`, `params` and further named arguments, and that it "Sends a GET request".

This repository checks such packs, signs them and publishes them.

## Who uses it

[skyline](https://www.npmjs.com/package/@skylence-ai/skyline) is a program on your own machine that reads, searches and edits code for AI coding agents. From one of its next releases on, it will download packs from packs.skylence.be and check the signature before it uses them. No released version does that yet.

## What is published

There are seven channels. A channel is a folder at a public address, with packs and one index, the signed list of these packs.

| channel | packs of | index | state |
|---|---|---|---|
| ruby | gems from RubyGems | https://packs.skylence.be/ruby/dependency-indexes/index.signed.json | live |
| python | packages from PyPI, and the standard library of Python | https://packs.skylence.be/python/dependency-indexes/index.signed.json | live |
| typescript | packages from npm | https://packs.skylence.be/typescript/dependency-indexes/index.signed.json | live |
| jvm | Java packages from Maven | https://packs.skylence.be/jvm/dependency-indexes/index.signed.json | live |
| php | packages from Packagist, and the functions and classes of PHP itself | https://packs.skylence.be/php/dependency-indexes/index.signed.json | live |
| rust | crates from crates.io | https://packs.skylence.be/rust/dependency-indexes/index.signed.json | live |
| go | the standard library of Go | https://packs.skylence.be/go/dependency-indexes/index.signed.json | live |

**live** means that you can download it.

## How a pack gets there

1. **Built.** Another repository, which is not public, reads a library and writes its pack.
2. **Fetched.** A workflow here, a script that GitHub runs, takes the packs of that build.
3. **Planned and checked.** It checks the packs and writes the next index of the channel. A second job, which opens no pack, makes the same index again and compares.
4. **Approved.** The owner of this repository reads what is new, replaced or taken out, and approves that one index or rejects it.
5. **Signed and uploaded.** The workflow signs the index and uploads it with its packs.

## Whom to trust

The index has the sha256, a fingerprint, of every pack, and [publish.yml](.github/workflows/publish.yml) on the branch `main` of this repository signs it with keyless [Sigstore](https://docs.sigstore.dev): no signing key is kept anywhere, a public service certifies which workflow signed. Nobody else's signature counts, and [SECURITY.md](SECURITY.md) says what this one promises and what it does not.

You can check a channel yourself, with the commands in [docs/verify.md](docs/verify.md).

## Licences

A pack carries the licences of the package it was made from. [LICENSE](LICENSE) is for what is in this repository.

## For maintainers

- [Start, approve or repair a publication](docs/publishing.md)
- [After a force push](docs/publishing.md#after-a-force-push), for the input `lost_commit` of the workflow
- [The format of a pack](docs/packs.md), and the programs that write one and check one
- [Run the tests](docs/publishing.md#tests)

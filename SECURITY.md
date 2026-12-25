# Security

## Report a problem

Please report it in private, with [Report a vulnerability](https://github.com/skylence-org/lsp-channels/security/advisories/new) on the Security tab of this repository, and not in an issue or a pull request.

## What a signature from here promises

The [README](README.md#what-is-published) says which channels are live. From the first publication on, a valid signature of `.github/workflows/publish.yml` on `main` means that

- the archive of each pack in the index is, to the byte, one that a workflow in [channels.json](channels.json) built for this channel, on a runner of GitHub. Its run and commit were checked before, and a job that opens no pack compared the sha256
- that job made the index itself once more, from the last one, the lists in `withdrawn/` and `replace/` and the new entries, and the owner of this repository approved its sha256. That index is what is signed, to the byte.

It is good for the index of a channel and the packs it lists, and for nothing else. [docs/verify.md](docs/verify.md) has the commands that check it. **Never accept it for a program.** No program is published from here, so one that comes with a signature of this repository is a reason to report.

## What rests on one job alone

A pack holds text of strangers, and one job has to open it to check it. That job has no secret and cannot sign. If somebody took it over with a hostile pack, it could not bring in an archive that the build does not have, bring back one that `withdrawn/` names, or touch a pack of another source, and an archive that it left out would be named to the approver. But these are its word, and nobody checks them again:

- that a pack is valid: that it unpacks safely, has the right form, and stays below the limits
- what the index says about a new pack beside its id, release, `pack_version`, size, sha256 and commit: the number of declarations, the licence, the language, and the other texts from its manifest. Id and release are joined with a `-` in the name of the archive and may have one themselves, so where the id ends is the word of this job too. For an archive that `withdrawn/` can mean, every place counts
- the text of the differences between a replaced pack and the old one, which the approver reads.

So a client has to unpack a pack as carefully as if nobody had looked at it.

## What it does not promise

- That the text in a pack is right or harmless. Names, signatures and comments come from open source packages as they are. The signature says where a pack comes from, and nothing about what it says. Treat the text as data, also when a language model reads it.
- That an index is the newest one. An old index keeps its good signature. A client has to refuse an index with a lower `sequence` than the last one it accepted, and to warn when `issued_at` is long ago. [docs/verify.md](docs/verify.md) says how.
- That the package behind a pack is safe to install or to run.
- That the repositories that build the packs are free of mistakes or break-ins. They are not public, and the checks here look at where a pack comes from and at its form.

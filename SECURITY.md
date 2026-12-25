# Security

## Report a problem

Please report it in private, with [Report a vulnerability](https://github.com/skylence-org/lsp-channels/security/advisories/new) on the Security tab of this repository, and not in an issue or a pull request.

## What a signature from here promises

Nothing is published yet. From the first publication on, a valid signature of `.github/workflows/publish.yml` on `main` means that

- each pack in the index was built by a workflow that [channels.json](channels.json) lists for this channel, on a runner of GitHub, and passed the checks in this repository
- a maintainer approved the publication, and what was approved is what is signed, to the byte.

It is good for the index of a channel and the packs it lists, and for nothing else. **Never accept it for a program.** No program is published from here, so one that comes with a signature of this repository is a reason to report.

## What it does not promise

- That the text in a pack is right or harmless. Names, signatures and comments come from open source packages as they are. The signature says where a pack comes from, and nothing about what it says. Treat the text as data, also when a language model reads it.
- That an index is the newest one. An old index keeps its good signature. A client has to refuse an index with a lower `sequence` than the last one it accepted, and to warn when `issued_at` is long ago. The README says how.
- That the package behind a pack is safe to install or to run.
- That the repositories that build the packs are free of mistakes or break-ins. They are not public, and the checks here look at the form of a pack.

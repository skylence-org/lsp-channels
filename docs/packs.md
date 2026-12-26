# Dependency packs

A dependency pack holds the declarations of one published package: names, places, signatures and comments. A language server mounts it and can answer for a dependency it never indexed.

## The writer

[packs/write_pack.py](../packs/write_pack.py) turns JSON Lines into a pack. It knows no programming language, so the producers of several servers share it.

```sh
uv venv --python 3.14 ~/.cache/lsp-packs/venv        # outside the repository
uv pip install --python ~/.cache/lsp-packs/venv/bin/python --require-hashes -r packs/requirements.txt

~/.cache/lsp-packs/venv/bin/python packs/write_pack.py --out OUT [--extra-files DIR] [INPUT.jsonl]
```

Without a file name it reads stdin. It prints the path of the pack and makes three things in `OUT`:

- the directory `{id}-{release}-{producer_version}`, with one Parquet file per kind, `CodeRelation.parquet` when there are relations, and `MANIFEST.json`
- the same as `.tar.zst`, with that directory as its only root
- `.tar.zst.sha256`, in the format of `shasum -a 256 -c`

The same input in any order gives the same bytes, archive included: rows are sorted, and no clock, owner or file mode of the machine gets in. That holds for one version of pyarrow, which the requirements file pins.

A pack of the same name is replaced. After an error or Ctrl-C nothing has changed in `OUT`: the three things are moved there last, and when one of the moves fails, the earlier ones are undone. A process that is killed during these moves can leave a mix of old and new and a hidden folder `.old-*` with the replaced files. `shasum -c` finds an archive that does not belong to its checksum. Let one program at a time write into an `OUT`: there is no lock, and two that write the same pack at the same moment can leave such a mix.

### Input

UTF-8, one JSON object per line. An unknown type or field is an error with the line number, and so are an empty line at the end and a `null` in an optional field.

**The first line, and no other, is the manifest.** All fields but `extra` are required and not empty.

```json
{"type": "manifest", "id": "lib-demo", "release": "v1.2.0", "language": "demo", "language_version": "any", "producer_version": "0.1.0", "corpus": "demo-registry", "generator": "demo-packs 0.1.0", "built_at": "2026-01-02T03:04:05Z", "extra": {"package": "demo", "version": "1.2.0"}}
```

- `id`, `release` and `producer_version` become the directory name: letters, digits and `. _ + ~ -`, starting with a letter or digit. A scoped name such as `@scope/name` has to be rewritten by the producer. `producer_version` becomes the `pack_version` of the pack, and for a channel it may have no `-`: write `0.3.0` or `0.3.0rc1`, and not `0.3.0-rc.1`.
- `built_at` is the time the package was published, RFC 3339 in UTC. The manifest gets it in whole seconds, and every file in the archive has it as its time.
- `extra` holds further manifest fields. It cannot replace one the writer sets, and the validator wants names of letters, digits and `_`, at every depth. The index of a channel takes these from the manifest, when they are there, and then each must be a text of 1 to 500 characters: `language`, `license`, `package_version`, `producer_version`, `source_package`, `source_sha256`, `version_match`. Three of them may have another name in the manifest: `licence` for `license`, `version` for `package_version`, `package` for `source_package`. A manifest with both names and two different texts is refused.

**A symbol** is one declaration at one place. A name declared in three places is three lines.

```json
{"type": "symbol", "kind": "Method", "name": "open", "filePath": "src/box.x", "startLine": 12, "endLine": 14, "fqn": "Box#open", "parent": "Box", "signature": "", "docblock": "", "attributes": "", "conditional": "", "aliasOf": "", "receiver": ""}
```

- Required: `kind`, `name`, `filePath`, `startLine`, `endLine`. The other fields are text, and a missing one becomes empty. The writer accepts an empty `fqn`; the validator does not.
- `filePath`, and `fromFile` of a relation, is a plain path inside the package with `/` between its parts. The writer refuses one that is absolute, starts with a drive letter (`C:`), has a backslash or a NUL, or has an empty, `.` or `..` part, because a server joins it to a folder on the user's machine.
- `kind` is one of Namespace, Class, Interface, Trait, Enum, Const, Function, Method, Property, Struct, Module, TypeAlias, Static, Macro.
- The writer makes the `id`: `{kind}:{filePath}:{startLine}:{name}`. When several symbols of a pack get the same one, the second in sorted order ends in `:2`, the third in `:3`. A number that gives the id of another symbol, one named `x:2` for instance, is skipped.
- `receiver` is the type a function is called on when that type does not own it. It is a 13th column, in every table of a pack that uses it and in no table of a pack that does not.

**A relation** is an edge between two types.

```json
{"type": "relation", "fromName": "Box", "fromFile": "src/box.x", "fromLine": 3, "toName": "Base", "relType": "EXTENDS", "reason": "", "fromFqn": "Box", "toFqn": ""}
```

- Required: `fromName`, `fromFile`, `fromLine`, `toName`, `relType`. `relType` is EXTENDS, IMPLEMENTS or USES_TRAIT.
- `reason`, `fromFqn` and `toFqn` are text and may be missing.

### Extra files

`--extra-files DIR` copies a folder into the pack, for licences and notices. The writer refuses `index.json` (it makes a reader take the pack for another format), `MANIFEST.json`, `*.parquet` and symbolic links. Names that Windows cannot write, such as `aux.txt`, `a:b` or one with a dot at its end, are refused before a pack gets into a channel.

Clients allow such files. They want one root folder named after the pack, only plain relative paths, a `MANIFEST.json` that parses and at least one `*.parquet` beside it. Folders below the root and files of other names pass.

## What a channel asks for on top

[channel_index.py](../packs/channel_index.py) refuses an archive that some reader could take for something else, or that costs more than it looks like. The writer never makes one of these:

- The archive is one zstd frame with a window of at most 64 MiB, and nothing but zeros follows its last file.
- It has only plain files and folders. A name has no control character, no `:` and no backslash, no part of it ends in a dot or a space, and none is there twice, also not in another case.
- It unpacks to at most 1 GiB, and the values in its tables have at most 256 MiB together.
- `pack_version` has no `-`. The archive is named `{id}-{release}-{pack_version}`, and the first two may have one, so its last part would not be clear.
- `{id}-{release}`, the folder of the pack at a client, is there once in a channel, whatever the case.
- Two ids that differ only in upper and lower case are not both in a channel, whatever their releases. And an id that is only the prefix its source may use, such as `lib-`, is refused unless channels.json names it in `ids`.

## The validator

```sh
python packs/validate_pack.py PACK [--source DIR] [--move-to OUT] [--require KIND ...]
```

It compares a finished pack with everything above: columns and types, contents, counts and hashes of the manifest, unique ids, names and paths. It also refuses a `signature` of more than 8192 bytes in UTF-8, because one that long has more in it than a declaration, for example a whole text as a default value. With `--source`, the unpacked package, it also checks that each file exists and has that many lines. `--require` names kinds that must have rows. It prints every problem and exits with 1. With `--move-to` a pack without problems is moved into `OUT` with its archive and checksum, so a producer can write into a temporary folder and nothing unchecked gets out. The temporary folder has to be on the same disk as `OUT`.

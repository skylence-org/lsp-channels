# Check a channel yourself

*Valid from the first publication on. Before that there is nothing to download.* The [README](../README.md#what-is-published) says which channels are live.

A channel has one signed object, `index.signed.json`. In it are the index, in base64, and its Sigstore bundle, which is the signature and the certificate that says who signed. With curl, jq and [cosign](https://github.com/sigstore/cosign) 3, the program of Sigstore that checks signatures:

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

The index has the sha256 of every pack, so compare that with the archive you downloaded.

## Is it the newest index?

An old index keeps its good signature, so somebody could give you one from before a pack was withdrawn. Two fields help against that:

- `sequence` grows by one with each new index of a channel. Remember the last one you accepted, and refuse a lower one, and the same one with other content.
- `issued_at` is the time of the plan, in UTC. When it is old, ask whether the channel is still kept up or somebody holds newer ones back.

## With a program

[channel_index.py](../packs/channel_index.py) in this repository does the same checks. It needs Python 3.9 and cosign, and can fetch and compare packs too, here the one of the gem rack 3.2.9. It does not remember the last `sequence` for you:

```sh
python3 packs/channel_index.py verify --channel ruby/dependency-indexes --base-url "$BASE_URL" --archives gem-rack@v3.2.9
```

What a good signature means, and what it does not, is in [SECURITY.md](../SECURITY.md).

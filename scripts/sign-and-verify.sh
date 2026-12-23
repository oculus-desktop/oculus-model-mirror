#!/bin/bash
# Signs every published model that has no signature yet, then checks each one the way an installed system does.
# Signatures are sigstore ones in the registry (the "sha256-<digest>.sig" tag), made with skopeo. Needs SIGNING_KEY and
# SIGNING_PASSPHRASE in the environment and skopeo. usage: sign-and-verify.sh [model-id ...]   (default: all published)
set -eu
here="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
registry="${MODELS_REGISTRY:-ghcr.io/oculus-desktop/models}"
printf '%s' "$SIGNING_KEY" > "$tmp/key"; printf '%s' "$SIGNING_PASSPHRASE" > "$tmp/pass"
creds="${GITHUB_ACTOR:-x}:${GITHUB_TOKEN:-}"
# REGISTRY_TLS=false for a local test registry
tls=(); [ "${REGISTRY_TLS:-}" != false ] || tls=(--src-tls-verify=false --dest-tls-verify=false)
itls=(); [ "${REGISTRY_TLS:-}" != false ] || itls=(--tls-verify=false)

# what a system with the image's policy would do: only an image signed by the models key may be copied
mkdir "$tmp/registries.d"
printf 'docker:\n  %s:\n    use-sigstore-attachments: true\n' "$registry" > "$tmp/registries.d/models.yaml"
jq -n --arg key "$here/keys/oculus-models.pub" --arg scope "$registry" '{
  default: [{type: "reject"}],
  transports: {docker: {"": [{type: "insecureAcceptAnything"}],
    ($scope): [{type: "sigstoreSigned", keyPath: $key, signedIdentity: {type: "matchRepository"}}]}}}' > "$tmp/policy.json"

ids=("$@"); [ ${#ids[@]} -gt 0 ] || mapfile -t ids < <(jq -r '.models[] | select(.published) | .id' "$here/models.json")
bad=0
for id in "${ids[@]}"; do
    digest="$(jq -r --arg id "$id" '.models[] | select(.id == $id) | .published.manifest_digest // empty' "$here/models.json")"
    [ -n "$digest" ] || { echo "$id: not published"; continue; }
    ref="docker://$registry/$id"
    sigtag="${digest/:/-}.sig"
    if ! skopeo inspect --raw --creds "$creds" "${itls[@]}" "$ref:$sigtag" >/dev/null 2>&1; then
        echo "$id: signing $digest"
        skopeo --registries.d "$tmp/registries.d" copy "${tls[@]}" --src-creds "$creds" --dest-creds "$creds" \
            --sign-by-sigstore-private-key "$tmp/key" --sign-passphrase-file "$tmp/pass" "$ref@$digest" "$ref:stable"
    fi
    # The policy is checked before any layer is read: a rejected image fails at once, an accepted one starts downloading and
    # is stopped here.
    set +e
    out="$(timeout 25 skopeo --policy "$tmp/policy.json" --registries.d "$tmp/registries.d" copy "${tls[@]}" --src-creds "$creds" "$ref@$digest" "dir:$tmp/check-$id" 2>&1)"
    rc=$?
    set -e
    rm -rf "$tmp/check-$id"
    # a small model can finish copying inside the time limit: that is accepted too
    if [ $rc -eq 0 ] && grep -q "Storing signatures" <<<"$out"; then
        echo "$id: signature accepted ($digest)"
    elif [ $rc -eq 124 ] && ! grep -qi "rejected\|invalid\|no signature\|policy" <<<"$out" && grep -q "Getting image source signatures" <<<"$out"; then
        echo "$id: signature accepted ($digest)"
    else
        echo "$id: NOT accepted by the signature policy (exit $rc): $out" >&2
        bad=1
    fi
done
exit $bad

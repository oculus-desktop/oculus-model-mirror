# oculus-model-mirror

Mirrors the open models Oculus Desktop offers (ADR 0041) to `ghcr.io/oculus-desktop/models/<id>:stable` as OCI
artifacts that `oculus-models` installs with `skopeo`. Each artifact holds the weights file unchanged, the upstream
licence text and a `SOURCES.json` saying where it came from and at which commit.

- `models.json` pins, per model, the upstream repo, commit and SHA-256 of the file, plus the licence terms that were
  read. Nothing is built from an unpinned file; a download that does not match its checksum stops the build.
- A daily workflow follows the upstream. When it has a newer file **and the licence is unchanged** (the base model's
  licence tag, the source repo's licence tag, and the hash of the base repo's licence file where one exists), the new
  file is published by itself and the pin moves. If the licence changed or the file vanished, an issue is opened and
  nothing is published. If a newer commit carries a byte-identical file, only the pin moves.
- `tests/test.py` runs the whole tool against a stand-in for Hugging Face.

Some models need more than one file or layer:
- `"cut": true` pushes a file larger than 9 GB as several layers (ghcr documents a 10 GB limit), cut as it downloads;
  each is annotated with its place and the whole file's SHA-256, and `oculus-models` joins them after installing.
- A split GGUF lists its other parts in `extra` with `"part": true`. The parts belong together, so a change to any of
  them is never followed on its own: an issue is opened.
- `notices` are other terms that travel with the weights, such as a usage policy: pinned by checksum, shipped as
  layers, and a change stops the model as a licence change does.

Licence evidence for each model is recorded in `oculus-models/docs-licences.md`. A model enters `models.json` only
after its licence was read. A picture or video model is several files (diffusion model, text encoder, VAE): the main one is
`source` (followed upstream) and the others are `extra`, pinned and checked for a licence change like the main one; each
layer carries its slot (`org.oculusdesktop.model.slot`) so the service knows what it is. Not mirrored yet: the NPU model (none chosen).

GHCR packages created by a workflow start private: after the first publish, set each `models/<id>` package to public
in the organisation's package settings (GitHub has no API for that), then check with
`skopeo inspect docker://ghcr.io/oculus-desktop/models/<id>:stable` without logging in.

## Signatures
Every published artifact is signed with sigstore signatures (a `sha256-<digest>.sig` tag next to it in ghcr, made by
`skopeo`, the format `containers` verify) using a key made for the models only: the public key is `keys/oculus-models.pub`,
the private key and its passphrase are the repository secrets `SIGNING_KEY` and `SIGNING_PASSPHRASE`. The workflow signs on
publish and every day signs anything without a signature, then checks each model against the policy an installed system
uses (`scripts/sign-and-verify.sh`). Rotate by making a new pair, signing with it, and shipping both public keys.

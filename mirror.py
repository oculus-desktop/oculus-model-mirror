#!/usr/bin/python3 -I
"""Mirrors open models to ghcr.io/oculus-desktop/models as OCI artifacts (ADR 0041) and follows their upstreams.

  mirror.py check              what each upstream did since the pinned commit, as JSON (see below)
  mirror.py plan               what the daily job does: publish, move a pin, or raise an issue
  mirror.py build ID OUTDIR    download the pinned files, verify them, write an OCI layout (tag "stable") to OUTDIR
  mirror.py pin ID REVISION    move the pin to a newer upstream commit whose file is identical
  mirror.py record ID REVISION SHA256 DIGEST   write a published artifact into models.json (CI does this)

`check` answers, per model, one of:
  current        nothing new upstream
  follow         upstream has a newer commit with changed weights and the licence is unchanged: publish it
  moved          upstream has a newer commit but our file is byte-identical: only the pin moves, nothing to publish
  licence        the licence changed (card tag, or the licence file's hash): never published automatically
  review         the pinned file is gone or something else needs a person (an issue is opened)

The licence check compares the base model's licence tag, the source repo's licence tag, and (where the base repo has
one) the hash of its licence file with what models.json holds. Anything different stops the model. HF_BASE overrides
https://huggingface.co for tests."""
import hashlib, json, os, sys, urllib.request, urllib.error

HF = os.environ.get("HF_BASE", "https://huggingface.co")
HERE = os.path.dirname(os.path.abspath(__file__))
MANIFEST = os.environ.get("MIRROR_MODELS", os.path.join(HERE, "models.json"))
WEIGHTS = "application/vnd.oculus.model.weights.v1"
LICENCE = "application/vnd.oculus.model.licence.v1"
CHUNK = 1 << 20
# The largest layer a model with "cut": true is pushed as. ghcr documents 10 GB a layer; a larger file is cut into pieces
# that oculus-models joins again after the download (MIRROR_PIECE overrides it for tests).
PIECE = int(os.environ.get("MIRROR_PIECE", 9_000_000_000))


def get(url, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": "oculus-model-mirror"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    return data if binary else data.decode()


def api(repo):
    return json.loads(get(f"{HF}/api/models/{repo}?blobs=true"))


def card_licence(info):
    return (info.get("cardData") or {}).get("license")


def load():
    with open(MANIFEST) as f:
        return json.load(f)


def save(data):
    with open(MANIFEST, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def check_one(m):
    base = api(m["base"]["repo"])
    if card_licence(base) != m["base"]["license"]:
        return "licence", "base model licence is now %r, was %r" % (card_licence(base), m["base"]["license"])
    lf = m.get("licence_file")
    if lf:
        try:
            now = sha256_bytes(get(f"{HF}/{lf['repo']}/raw/main/{lf['path']}", True))
        except urllib.error.HTTPError:
            return "licence", "the licence file %s is gone from %s" % (lf["path"], lf["repo"])
        if now != lf["sha256"]:
            return "licence", "the licence file %s in %s changed" % (lf["path"], lf["repo"])
    for n in m.get("notices", []):
        try:
            now = sha256_bytes(get(f"{HF}/{n['repo']}/raw/main/{n['path']}", True))
        except urllib.error.HTTPError:
            return "licence", "%s is gone from %s" % (n["path"], n["repo"])
        if now != n["sha256"]:
            return "licence", "%s in %s changed" % (n["path"], n["repo"])
    for x in m.get("extra", []):
        if card_licence(api(x["repo"])) != x["license"]:
            return "licence", "licence of %s (%s) is now %r, was %r" % (x["file"], x["repo"], card_licence(api(x["repo"])), x["license"])
    src = api(m["source"]["repo"])
    if card_licence(src) != m["source"]["license"]:
        return "licence", "source repo licence is now %r, was %r" % (card_licence(src), m["source"]["license"])
    if src["sha"] == m["source"]["revision"]:
        return "current", ""
    name = m["source"]["file"]
    files = {f["rfilename"]: f for f in src.get("siblings", [])}
    if name not in files:
        return "review", "%s is no longer in %s" % (name, m["source"]["repo"])
    new = (files[name].get("lfs") or {}).get("sha256")
    if not new:
        return "review", "%s has no checksum upstream" % name
    split = [x for x in m.get("extra", []) if x.get("part")]
    for x in split:  # the parts of a split GGUF belong together: never move one without the others
        if (files.get(x["file"], {}).get("lfs") or {}).get("sha256") != x["sha256"]:
            return "review", "the parts of the split file in %s changed" % m["source"]["repo"]
    if new == m["source"]["sha256"]:
        return "moved", src["sha"]
    if split:
        return "review", "the first part of the split file in %s changed" % m["source"]["repo"]
    return "follow", json.dumps({"revision": src["sha"], "sha256": new, "size": files[name].get("size")})


def cmd_check():
    out = []
    for m in load()["models"]:
        try:
            state, detail = check_one(m)
        except Exception as e:  # network trouble: do nothing, say so
            state, detail = "review", "could not check: %s" % e
        item = {"id": m["id"], "state": state, "detail": detail}
        if state == "follow":
            item.update(json.loads(detail))
        if state == "moved":
            item["revision"] = detail
        out.append(item)
    print(json.dumps(out, indent=1))


def cmd_plan():
    """What the daily job should do: publish (a model with no published artifact yet, or one whose weights changed with the
    licence unchanged), move a pin, or raise an issue (licence changed, or a person is needed)."""
    checks = {}
    for m in load()["models"]:
        try:
            checks[m["id"]] = check_one(m)
        except Exception as e:
            checks[m["id"]] = ("review", "could not check: %s" % e)
    plan = {"publish": [], "moved": [], "issues": []}
    for m in load()["models"]:
        state, detail = checks[m["id"]]
        if state in ("licence", "review"):
            plan["issues"].append({"id": m["id"], "state": state, "detail": detail})
        elif state == "follow":
            plan["publish"].append(dict(json.loads(detail), id=m["id"]))
        elif "published" not in m:  # never published, upstream unchanged (or only moved): publish what is pinned
            plan["publish"].append({"id": m["id"], "revision": m["source"]["revision"], "sha256": m["source"]["sha256"]})
        elif state == "moved":
            plan["moved"].append({"id": m["id"], "revision": detail})
    print(json.dumps(plan, indent=1))


def download(url, dest, want_sha):
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "oculus-model-mirror"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != want_sha:
        os.unlink(dest)
        raise SystemExit("checksum mismatch for %s: got %s, expected %s" % (url, h.hexdigest(), want_sha))


def download_cut(url, blobs, want_sha, piece):
    """Downloads into the blob store as pieces of at most `piece` bytes, so no second copy of the file is ever on disk.
    Returns [(sha256, size)] in order. A file that fits one piece comes back as itself."""
    whole, pieces = hashlib.sha256(), []
    req = urllib.request.Request(url, headers={"User-Agent": "oculus-model-mirror"})
    tmp = os.path.join(blobs, "piece.tmp")
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read(min(CHUNK, piece))
        while data:
            h, size = hashlib.sha256(), 0
            with open(tmp, "wb") as f:
                while data and size < piece:
                    take = data[:piece - size]
                    f.write(take)
                    h.update(take)
                    whole.update(take)
                    size += len(take)
                    data = data[len(take):] or r.read(CHUNK)
            os.replace(tmp, os.path.join(blobs, h.hexdigest()))
            pieces.append((h.hexdigest(), size))
    if whole.hexdigest() != want_sha:
        for d, _ in pieces:
            if os.path.exists(os.path.join(blobs, d)):
                os.unlink(os.path.join(blobs, d))
        raise SystemExit("checksum mismatch for %s: got %s, expected %s" % (url, whole.hexdigest(), want_sha))
    return pieces


def cmd_build(model_id, out, tag="stable"):
    m = next((x for x in load()["models"] if x["id"] == model_id), None)
    if m is None:
        raise SystemExit("unknown model " + model_id)
    blobs = os.path.join(out, "blobs", "sha256")
    os.makedirs(blobs, exist_ok=True)
    src = m["source"]

    def add_bytes(data, media, ann=None):
        d = sha256_bytes(data)
        with open(os.path.join(blobs, d), "wb") as f:
            f.write(data)
        r = {"mediaType": media, "digest": "sha256:" + d, "size": len(data)}
        if ann:
            r["annotations"] = ann
        return r

    # the weights: downloaded straight into the blob store, then named by their checksum. A model made of several files (a
    # picture model: diffusion model, text encoder, VAE) has the main file in "source" and the others pinned in "extra";
    # every layer names its slot so the service knows what each file is.
    def weights_layers(c):
        url = f"{HF}/{c['repo']}/resolve/{c['revision']}/{c['file']}"
        ann = {"org.opencontainers.image.title": os.path.basename(c["file"])}
        if c.get("slot"):
            ann["org.oculusdesktop.model.slot"] = c["slot"]
        part = os.path.join(blobs, c["sha256"])
        if m.get("cut") and not os.path.exists(part):
            pieces = download_cut(url, blobs, c["sha256"], PIECE)
        else:
            if not os.path.exists(part):
                download(url, part, c["sha256"])
            pieces = [(c["sha256"], os.path.getsize(part))]
        layers = []
        for i, (d, size) in enumerate(pieces):
            a = dict(ann)
            if len(pieces) > 1:
                a["org.oculusdesktop.model.part"] = "%d/%d" % (i + 1, len(pieces))
                a["org.oculusdesktop.model.file.sha256"] = c["sha256"]
            layers.append({"mediaType": WEIGHTS, "digest": "sha256:" + d, "size": size, "annotations": a})
        return layers

    weights = [layer for c in [src] + m.get("extra", []) for layer in weights_layers(c)]

    lic = m["licence_file"]
    if lic:
        text = get(f"{HF}/{lic['repo']}/raw/main/{lic['path']}", True)
        if sha256_bytes(text) != lic["sha256"]:
            raise SystemExit("the licence file changed since it was read: not building")
    else:
        text = open(os.path.join(HERE, "licences", m["base"]["license"] + ".txt"), "rb").read()
    licence = add_bytes(text, LICENCE, {"org.opencontainers.image.title": "LICENSE"})
    # Other terms that travel with the weights, such as a usage policy
    notices = []
    for n in m.get("notices", []):
        data = get(f"{HF}/{n['repo']}/raw/main/{n['path']}", True)
        if sha256_bytes(data) != n["sha256"]:
            raise SystemExit("%s changed since it was read: not building" % n["path"])
        notices.append(add_bytes(data, LICENCE, {"org.opencontainers.image.title": os.path.basename(n["path"])}))
    info = {"model": m["id"], "name": m["name"], "base": m["base"], "source": src, "extra": m.get("extra", []),
            "note": "Mirrored unchanged from the upstream file above; the licence text is the upstream one."}
    sources = add_bytes(json.dumps(info, indent=2).encode(), "application/json", {"org.opencontainers.image.title": "SOURCES.json"})

    manifest = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "artifactType": "application/vnd.oculus.model.v1",
                "config": add_bytes(b"{}", "application/vnd.oci.empty.v1+json"),
                "layers": weights + [licence] + notices + [sources],
                "annotations": {
                    "org.opencontainers.image.source": "https://github.com/oculus-desktop/oculus-model-mirror",
                    "org.opencontainers.image.licenses": m["base"]["license"],
                    "org.opencontainers.image.description": "%s, mirrored from %s at %s" % (m["name"], src["repo"], src["revision"][:12]),
                    "org.oculusdesktop.model.upstream": src["repo"],
                    "org.oculusdesktop.model.revision": src["revision"]}}
    entry = add_bytes(json.dumps(manifest).encode(), "application/vnd.oci.image.manifest.v1+json")
    entry["annotations"] = {"org.opencontainers.image.ref.name": tag}
    with open(os.path.join(out, "oci-layout"), "w") as f:
        json.dump({"imageLayoutVersion": "1.0.0"}, f)
    with open(os.path.join(out, "index.json"), "w") as f:
        json.dump({"schemaVersion": 2, "manifests": [entry]}, f)
    print(entry["digest"])


def cmd_record(model_id, revision, sha, digest):
    data = load()
    for m in data["models"]:
        if m["id"] == model_id:
            m["source"]["revision"] = revision
            if sha:
                m["source"]["sha256"] = sha
            m["published"] = {"manifest_digest": digest}
    save(data)


def cmd_pin(model_id, revision):
    data = load()
    for m in data["models"]:
        if m["id"] == model_id:
            m["source"]["revision"] = revision
    save(data)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["check"]:
        cmd_check()
    elif a[:1] == ["plan"]:
        cmd_plan()
    elif a[:1] == ["build"] and len(a) == 3:
        cmd_build(a[1], a[2])
    elif a[:1] == ["pin"] and len(a) == 3:
        cmd_pin(a[1], a[2])
    elif a[:1] == ["record"] and len(a) == 5:
        cmd_record(*a[1:])
    else:
        print(__doc__)
        sys.exit(2)

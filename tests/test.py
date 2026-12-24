#!/usr/bin/python3 -I
"""Runs mirror.py against a stand-in for Hugging Face: every outcome of `check`, and `build` with its checks."""
import hashlib, http.server, json, os, shutil, subprocess, sys, tempfile, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEIGHTS_V1 = b"weights version one\n" * 50
WEIGHTS_V2 = b"weights version two\n" * 50
LICENCE = b"Apache License fake text\n"
sha = lambda b: hashlib.sha256(b).hexdigest()

# the "upstream": repo -> state, changed by the tests
state = {
    "base": {"sha": "b" * 40, "license": "apache-2.0", "files": {"LICENSE": LICENCE}},
    "gguf": {"sha": "1" * 40, "license": "apache-2.0", "files": {"m.gguf": WEIGHTS_V1}},
}
revisions = {("gguf", "1" * 40): {"m.gguf": WEIGHTS_V1}, ("gguf", "2" * 40): {"m.gguf": WEIGHTS_V2}}

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, body, ctype="application/json"):
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.send_header("Content-Type", ctype); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        p = self.path.split("?")[0].split("/")
        if p[1] == "api":  # /api/models/<org>/<name>
            r = state.get(p[4])
            if not r: return self.send(404, b"{}")
            sib = [{"rfilename": n, "size": len(b), "lfs": {"sha256": sha(b)}} for n, b in r["files"].items()]
            return self.send(200, json.dumps({"sha": r["sha"], "cardData": {"license": r["license"]}, "siblings": sib}).encode())
        if p[3] == "raw":  # /<org>/<name>/raw/main/<file>
            r = state.get(p[2]); f = p[5]
            return self.send(200, r["files"][f], "text/plain") if r and f in r["files"] else self.send(404, b"")
        if p[3] == "resolve":  # /<org>/<name>/resolve/<rev>/<file>
            f = revisions.get((p[2], p[4]), {}).get(p[5])
            return self.send(200, f, "application/octet-stream") if f else self.send(404, b"")
        self.send(404, b"")

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
work = tempfile.mkdtemp()
env = dict(os.environ, HF_BASE="http://127.0.0.1:%d" % srv.server_address[1], MIRROR_MODELS=os.path.join(work, "models.json"))
manifest = {"registry": "x", "models": [{
    "id": "t", "name": "Test", "base": {"repo": "o/base", "license": "apache-2.0"},
    "licence_file": {"repo": "o/base", "path": "LICENSE", "sha256": sha(LICENCE)},
    "source": {"repo": "o/gguf", "license": "apache-2.0", "revision": "1" * 40, "file": "m.gguf", "sha256": sha(WEIGHTS_V1)}}]}
json.dump(manifest, open(env["MIRROR_MODELS"], "w"))
fails = []

def run(*a, ok=True):
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "mirror.py"), *a], env=env, capture_output=True, text=True)
    if (r.returncode == 0) != ok:
        fails.append("%s: exit %d %s" % (a, r.returncode, r.stderr[-300:]))
    return r.stdout

def check():
    c = json.loads(run("check"))[0]
    if c["state"] == "review": print("review:", c["detail"])
    return c

def expect(what, got, want):
    if got != want:
        fails.append("%s: got %r, wanted %r" % (what, got, want))

expect("nothing new", check()["state"], "current")

state["gguf"]["sha"] = "2" * 40  # a new commit, same file
expect("new commit, same file", check()["state"], "moved")

state["gguf"]["files"] = {"m.gguf": WEIGHTS_V2}  # changed weights, licence the same
c = check()
expect("changed weights", c["state"], "follow")
expect("follow revision", c.get("revision"), "2" * 40)
expect("follow checksum", c.get("sha256"), sha(WEIGHTS_V2))

state["gguf"]["license"] = "other"
expect("source licence changed", check()["state"], "licence")
state["gguf"]["license"] = "apache-2.0"
state["base"]["license"] = "mit"
expect("base licence changed", check()["state"], "licence")
state["base"]["license"] = "apache-2.0"
state["base"]["files"]["LICENSE"] = LICENCE + b"extra clause\n"
expect("licence file changed", check()["state"], "licence")
state["base"]["files"]["LICENSE"] = LICENCE
state["gguf"]["files"] = {}
expect("file gone", check()["state"], "review")
state["gguf"]["files"] = {"m.gguf": WEIGHTS_V2}
expect("back to follow", check()["state"], "follow")

def plan():
    return json.loads(run("plan"))

p = plan()
expect("plan publishes the follow", [x["id"] for x in p["publish"]], ["t"])
expect("plan revision", p["publish"][0]["revision"], "2" * 40)
state["base"]["license"] = "mit"
p = plan()
expect("a licence change is an issue, never a publish", (p["publish"], [i["state"] for i in p["issues"]]), ([], ["licence"]))
state["base"]["license"] = "apache-2.0"

# build the new revision and look at the artifact
run("record", "t", "2" * 40, sha(WEIGHTS_V2), "sha256:" + "0" * 64)
out = os.path.join(work, "oci")
digest = run("build", "t", out).strip()
idx = json.load(open(os.path.join(out, "index.json")))
if idx["manifests"][0]["digest"] != digest:
    fails.append("digest not in index")
mf = json.load(open(os.path.join(out, "blobs", "sha256", digest.split(":")[1])))
expect("layer count", len(mf["layers"]), 3)
expect("first layer is the weights", mf["layers"][0]["mediaType"], "application/vnd.oculus.model.weights.v1")
expect("weights digest", mf["layers"][0]["digest"], "sha256:" + sha(WEIGHTS_V2))
expect("licence shipped", open(os.path.join(out, "blobs", "sha256", mf["layers"][1]["digest"].split(":")[1]), "rb").read(), LICENCE)
expect("recorded", json.load(open(env["MIRROR_MODELS"]))["models"][0]["published"]["manifest_digest"], "sha256:" + "0" * 64)
if shutil.which("skopeo"):
    chk = os.path.join(work, "dir")
    r = subprocess.run(["skopeo", "copy", "oci:%s:stable" % out, "dir:" + chk], capture_output=True, text=True)
    if r.returncode != 0:
        fails.append("skopeo cannot read the layout: " + r.stderr[-300:])

# after publishing, an unchanged upstream needs nothing; a moved one only moves the pin
expect("published and current", plan(), {"publish": [], "moved": [], "issues": []})
state["gguf"]["sha"] = "3" * 40
expect("moved pin", plan()["moved"], [{"id": "t", "revision": "3" * 40}])

# a file that does not match its pinned checksum is never packaged
state["gguf"]["files"] = {"m.gguf": WEIGHTS_V2}
revisions[("gguf", "2" * 40)] = {"m.gguf": WEIGHTS_V2 + b"tampered"}
run("build", "t", os.path.join(work, "bad"), ok=False)
# a licence file that changed since it was read stops the build
revisions[("gguf", "2" * 40)] = {"m.gguf": WEIGHTS_V2}
state["base"]["files"]["LICENSE"] = LICENCE + b"x"
run("build", "t", os.path.join(work, "bad2"), ok=False)

# a picture model: main file plus pinned extras, every layer names its slot; an extra's licence change stops it
ENC, VAE = b"text encoder bytes", b"vae bytes"
state["enc"] = {"sha": "4" * 40, "license": "apache-2.0", "files": {"enc.gguf": ENC}}
state["vae"] = {"sha": "5" * 40, "license": "apache-2.0", "files": {"vae.safetensors": VAE}}
revisions[("enc", "4" * 40)] = {"enc.gguf": ENC}
revisions[("vae", "5" * 40)] = {"vae.safetensors": VAE}
state["gguf"]["files"] = {"m.gguf": WEIGHTS_V2}
revisions[("gguf", "2" * 40)] = {"m.gguf": WEIGHTS_V2}
state["base"]["files"]["LICENSE"] = LICENCE
m = json.load(open(env["MIRROR_MODELS"]))
pic = dict(m["models"][0], id="pic", name="Pic")
pic.pop("published", None)
pic["source"] = dict(pic["source"], revision="2" * 40, sha256=sha(WEIGHTS_V2), slot="diffusion_model")
pic["extra"] = [
    {"slot": "llm", "repo": "o/enc", "license": "apache-2.0", "revision": "4" * 40, "file": "enc.gguf", "sha256": sha(ENC)},
    {"slot": "vae", "repo": "o/vae", "license": "apache-2.0", "revision": "5" * 40, "file": "vae.safetensors", "sha256": sha(VAE)}]
m["models"].append(pic)
json.dump(m, open(env["MIRROR_MODELS"], "w"))
out2 = os.path.join(work, "oci-pic")
d2 = run("build", "pic", out2).strip()
mf2 = json.load(open(os.path.join(out2, "blobs", "sha256", d2.split(":")[1])))
expect("picture layers", [(l.get("annotations", {}).get("org.opencontainers.image.title"), l.get("annotations", {}).get("org.oculusdesktop.model.slot")) for l in mf2["layers"]],
       [("m.gguf", "diffusion_model"), ("enc.gguf", "llm"), ("vae.safetensors", "vae"), ("LICENSE", None), ("SOURCES.json", None)])
state["vae"]["license"] = "cc-by-nc-4.0"
c = [x for x in json.loads(run("check")) if x["id"] == "pic"][0]
expect("an extra's licence change is caught", c["state"], "licence")

# a large file is cut into pieces that join back to it, a split GGUF never moves one part alone, and a usage policy is shipped
P1, P2, POLICY = bytes(range(256)) * 10, b"part two" * 20, b"be nice\n"
state["split"] = {"sha": "6" * 40, "license": "apache-2.0", "files": {"s-00001-of-00002.gguf": P1, "s-00002-of-00002.gguf": P2}}
revisions[("split", "6" * 40)] = dict(state["split"]["files"])
state["base"]["files"]["POLICY"] = POLICY
big = dict(m["models"][0], id="big", name="Big", cut=True)
big.pop("published", None)
big["source"] = {"repo": "o/split", "license": "apache-2.0", "revision": "6" * 40, "file": "s-00001-of-00002.gguf", "sha256": sha(P1)}
big["extra"] = [{"part": True, "repo": "o/split", "license": "apache-2.0", "revision": "6" * 40, "file": "s-00002-of-00002.gguf", "sha256": sha(P2)}]
big["notices"] = [{"repo": "o/base", "path": "POLICY", "sha256": sha(POLICY)}]
m["models"] = [big]
json.dump(m, open(env["MIRROR_MODELS"], "w"))
env["MIRROR_PIECE"] = "1000"
out3 = os.path.join(work, "oci-big")
d3 = run("build", "big", out3).strip()
mf3 = json.load(open(os.path.join(out3, "blobs", "sha256", d3.split(":")[1])))
blob3 = lambda l: open(os.path.join(out3, "blobs", "sha256", l["digest"].split(":")[1]), "rb").read()
first = [l for l in mf3["layers"] if l["annotations"]["org.opencontainers.image.title"] == "s-00001-of-00002.gguf"]
expect("pieces", [l["annotations"]["org.oculusdesktop.model.part"] for l in first], ["1/3", "2/3", "3/3"])
expect("pieces join to the file", b"".join(blob3(l) for l in first), P1)
expect("whole checksum", {l["annotations"]["org.oculusdesktop.model.file.sha256"] for l in first}, {sha(P1)})
expect("layer titles", [l["annotations"]["org.opencontainers.image.title"] for l in mf3["layers"][3:]],
       ["s-00002-of-00002.gguf", "LICENSE", "POLICY", "SOURCES.json"])
expect("no temporary file left", os.path.exists(os.path.join(out3, "blobs", "sha256", "piece.tmp")), False)
expect("current", json.loads(run("check"))[0]["state"], "current")
state["split"]["sha"] = "7" * 40
state["split"]["files"] = {"s-00001-of-00002.gguf": P1 + b"x", "s-00002-of-00002.gguf": P2}
expect("a changed split file needs a person", json.loads(run("check"))[0]["state"], "review")
state["base"]["files"]["POLICY"] = POLICY + b"new rule\n"
expect("a changed usage policy is a licence change", json.loads(run("check"))[0]["state"], "licence")
run("build", "big", os.path.join(work, "bad3"), ok=False)

shutil.rmtree(work)
if fails:
    print("\n".join("FAIL: " + f for f in fails)); sys.exit(1)
print("ok")

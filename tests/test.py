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

shutil.rmtree(work)
if fails:
    print("\n".join("FAIL: " + f for f in fails)); sys.exit(1)
print("ok")

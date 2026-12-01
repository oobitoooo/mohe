"""通用：拉 ollama registry 的 manifest + config blob，不碰权重。用法: probe-model.py <name> <tag>"""
import json
import os
ROOT = os.path.dirname(os.path.abspath(__file__))
import sys
import urllib.request

REG = "https://registry.ollama.ai"
BLOBS = os.path.join(ROOT, "models", "blobs")
MANI = os.path.join(ROOT, "models", "manifests-v2", "ollama.com", "library")

name = sys.argv[1]
tag = sys.argv[2]


def get(url):
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.docker.distribution.manifest.v2+json")
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read()


body = get(f"{REG}/v2/library/{name}/manifests/{tag}")
m = json.loads(body)
cfg = m["config"]
print("manifest:", len(body), "B")
print("config:", cfg["digest"][:20], cfg["size"], "B")
total = cfg["size"]
for i, l in enumerate(m.get("layers", [])):
    kind = l["mediaType"].split(".")[-2] if "." in l["mediaType"] else "?"
    total += l["size"]
    print(f"  layer[{i}] {l['mediaType'].split('/')[-1]:12s} {l['size']:>14,} B")
print(f"TOTAL: {total:,} B = {total/1024/1024/1024:.2f} GiB")

dhex = cfg["digest"].replace("sha256:", "")
dst = os.path.join(BLOBS, "sha256-" + dhex)
if os.path.exists(dst) and os.path.getsize(dst) == cfg["size"]:
    print("config already present")
else:
    data = get(f"{REG}/v2/library/{name}/blobs/{cfg['digest']}")
    with open(dst, "wb") as f:
        f.write(data)
    print("config ->", len(data), "B")

tdir = os.path.join(MANI, name)
os.makedirs(tdir, exist_ok=True)
mpath = os.path.join(tdir, tag)
with open(mpath, "wb") as f:
    f.write(body)
print("manifest ->", mpath)
print("\n--- config ---")
print(open(dst, encoding="utf-8").read())

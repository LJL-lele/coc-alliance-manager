#!/usr/bin/env python3
"""Download ClashKing icons for all GD ids into /opt/coc-league/icons/."""
import json, os, re, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "https://assets.clashk.ing"
OUT = "/opt/coc-league/icons"
os.makedirs(OUT, exist_ok=True)
gd = json.load(open("/tmp/gd.json"))

def clean(name):
    s = name.lower().replace(" ", "_")
    for ch in [".", "?", "'", "’"]:
        s = s.replace(ch, "")
    return s

def candidates(gid, en, maxlvl, village):
    c = clean(en)
    vb = "builder-base" if village == "builderBase" else "home-village"
    p = gid[:3]
    if p == "100":
        return [(f"{BASE}/buildings/{vb}/{c}/level_{lv}.webp", f"{gid}_{lv}.webp")
                for lv in range(1, maxlvl + 1)]
    if p == "120":
        return [(f"{BASE}/traps/{vb}/{c}/level_{lv}.webp", f"{gid}_{lv}.webp")
                for lv in range(1, maxlvl + 1)]
    if p == "400":
        return [(f"{BASE}/troops/{c}/icon.webp", f"{gid}.webp")]
    if p == "260":
        return [(f"{BASE}/spells/{c}.webp", f"{gid}.webp")]
    if p == "280":
        return [(f"{BASE}/heroes/{c}/icon.webp", f"{gid}.webp")]
    if p == "730":
        return [(f"{BASE}/pets/{c}/icon.webp", f"{gid}.webp")]
    if p == "106":
        return [(f"{BASE}/equipment/{c}.webp", f"{gid}.webp")]
    if p == "161":
        return [(f"{BASE}/guardians/{c}/icon.webp", f"{gid}.webp")]
    if p == "124":
        return [(f"{BASE}/helpers/{c}/icon.webp", f"{gid}.webp"),
                (f"{BASE}/helpers/{c}.webp", f"{gid}.webp"),
                (f"{BASE}/troops/{c}/icon.webp", f"{gid}.webp")]
    return []

jobs = []          # (url, filename, gid)
for gid, v in gd.items():
    for url, fn in candidates(gid, v[1], v[2], v[4]):
        jobs.append((url, fn, gid))

def fetch(job):
    url, fn, gid = job
    path = os.path.join(OUT, fn)
    if os.path.exists(path) and os.path.getsize(path) > 500:
        return (gid, fn, True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "coc-league/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        if len(data) < 500:
            return (gid, fn, False)
        with open(path, "wb") as f:
            f.write(data)
        return (gid, fn, True)
    except Exception:
        return (gid, fn, False)

ok_ids, fail = set(), []
with ThreadPoolExecutor(max_workers=16) as ex:
    for gid, fn, ok in ex.map(fetch, jobs):
        if ok:
            ok_ids.add(gid)
        else:
            fail.append(fn)

# fallback {id}.webp = highest level file present, for buildings/traps
for gid, v in gd.items():
    dst = os.path.join(OUT, f"{gid}.webp")
    if not os.path.exists(dst):
        for lv in range(v[2], 0, -1):
            src = os.path.join(OUT, f"{gid}_{lv}.webp")
            if os.path.exists(src):
                import shutil; shutil.copy(src, dst)
                ok_ids.add(gid)
                break

missing = [f"{gid} {gd[gid][1]}" for gid in gd if gid not in ok_ids]
total = sum(os.path.getsize(os.path.join(OUT, f)) for f in os.listdir(OUT))
print(f"ids with icon: {len(ok_ids)}/{len(gd)}")
print(f"files: {len(os.listdir(OUT))} total {total/1048576:.1f} MB")
print("missing:", missing)
json.dump(sorted(ok_ids), open(os.path.join(OUT, "index.json"), "w"))

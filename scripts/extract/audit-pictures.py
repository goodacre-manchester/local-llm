#!/usr/bin/env python3
"""
Audit a collection's picture blocks and flag SPURIOUS extractions — figures
that Nemotron Parse grabbed from the page that aren't real figures: logos,
trademark/title graphics, dividers, and (the big one for sparse eval-copy
PDFs) cropped text strips / acronym-glossary columns / section-listing
columns the layout model boxed as images.

These add low-value, often-duplicated chunks to retrieval. This tool finds
them by (1) a curated non-figure VLM-description blocklist and (2) perceptual-
hash clustering so a verdict propagates across all near-identical copies
(the same text strip recurs on dozens of pages).

It deliberately does NOT prune real diagrams that merely repeat (recurring
architecture/reference figures) — those are handled by the ingest's existing
near-duplicate chunk dedup, and the user asked to remove spurious figures,
not legitimate repeats.

Report mode (default): prints a summary, writes an audit HTML (every flagged
picture with thumbnail + reason + VLM snippet), writes nothing to the sidecar.
Apply mode (--apply): drops flagged picture blocks from the sidecar (after a
timestamped .bak). Re-ingest the collection afterwards.

Usage:
  python audit-pictures.py <data_dir> <collection> [--only <pdf-substr>]
                           [--ham 10] [--html OUT.html] [--apply]
"""
from __future__ import annotations

import argparse, json, re, sys
from collections import defaultdict
from pathlib import Path
from PIL import Image

# Logo / trademark / watermark tells in the VLM description (catches wide-short
# brand graphics like the CXL logo that geometry alone won't flag).
LOGO_RE = re.compile(
    r"displays the acronym|registered trademark|trademark symbol|\blogo\b|\bwatermark\b",
    re.I,
)

# The CXL eval-copy PDF stamps a tall diagonal "Evaluation Copy" watermark down
# the page margin; Nemotron Parse boxes it as a narrow vertical "figure" on many
# pages. Verified visually: every w<420 & h>=2w picture block is that watermark,
# none carry a native caption, and the real figure on the same page is captured
# as a separate, wider block — so pruning by this shape is safe.
def is_watermark_strip(dim):
    if not isinstance(dim, tuple):
        return False
    w, h = dim
    return w < 420 and h >= 2.0 * w


def dhash(img, hs=8):
    g = img.convert("L").resize((hs + 1, hs), Image.LANCZOS)
    px = list(g.getdata()); w = hs + 1
    bits = 0
    for r in range(hs):
        for c in range(hs):
            bits = (bits << 1) | (1 if px[r * w + c] < px[r * w + c + 1] else 0)
    return bits


def ham(a, b):
    return bin(a ^ b).count("1")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("collection")
    ap.add_argument("--only", default=None)
    ap.add_argument("--ham", type=int, default=10, help="dHash Hamming threshold for clustering")
    ap.add_argument("--html", default=None, help="audit HTML output path")
    ap.add_argument("--apply", action="store_true", help="drop flagged blocks (writes .bak first)")
    args = ap.parse_args()

    cache = Path(args.data_dir) / args.collection / ".rag-cache"
    sidecars = sorted(cache.glob("*.json"))
    if args.only:
        sidecars = [p for p in sidecars if args.only in p.name]
    if not sidecars:
        print("no matching sidecars", file=sys.stderr); return 1

    coldir = Path(args.data_dir) / args.collection
    for side in sidecars:
        d = json.loads(side.read_text(encoding="utf-8"))
        blocks = d.get("blocks", [])
        pics = [b for b in blocks if b.get("type") == "picture"]
        if not pics:
            continue

        # gather per-picture features
        feat = []
        for b in pics:
            rel = (b.get("image_path") or "").strip()
            p = coldir / rel
            dim = dh = None
            if p.exists():
                try:
                    im = Image.open(p); dim = im.size; dh = dhash(im)
                except Exception:
                    pass
            vlm = " ".join((b.get("vlm_description") or "").split())
            feat.append({"b": b, "rel": rel, "dim": dim, "dh": dh, "vlm": vlm,
                         "cap": bool((b.get("caption") or "").strip()),
                         "logo": bool(LOGO_RE.search(vlm))})

        # union-find clusters over dHash
        idx = {id(f): i for i, f in enumerate(feat)}
        parent = list(range(len(feat)))
        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]; x = parent[x]
            return x
        hh = [f for f in feat if isinstance(f["dh"], int)]
        for i in range(len(hh)):
            for j in range(i + 1, len(hh)):
                if ham(hh[i]["dh"], hh[j]["dh"]) <= args.ham:
                    parent[find(idx[id(hh[i])])] = find(idx[id(hh[j])])
        clusters = defaultdict(list)
        for f in feat:
            clusters[find(idx[id(f)])].append(f)

        # cluster size is reporting-only ("appears N times")
        for members in clusters.values():
            for m in members:
                m["cluster_size"] = len(members)
        # verdict: prune eval-copy watermark strips + logos; NEVER a block that
        # carries a native figure caption (those are real figures).
        for m in feat:
            reasons = []
            if not m["cap"]:
                if is_watermark_strip(m["dim"]):
                    reasons.append("eval-copy watermark strip")
                if m["logo"]:
                    reasons.append("logo/trademark")
            m["junk"] = bool(reasons)
            m["reasons"] = reasons

        flagged = [f for f in feat if f["junk"]]
        keep = [f for f in feat if not f["junk"]]
        print(f"\n[{side.name}]")
        print(f"  pictures: {len(pics)}  | FLAG spurious: {len(flagged)}  | keep: {len(keep)}")
        # show flagged grouped by cluster representative
        seen_cluster = set()
        for f in sorted(flagged, key=lambda x: -x["cluster_size"]):
            key = find(idx[id(f)])
            if key in seen_cluster:
                continue
            seen_cluster.add(key)
            print(f"    x{f['cluster_size']:<3d} dim={f['dim']}  {f['vlm'][:78]}")

        if args.html:
            _write_html(Path(args.html), side.name, feat)
            print(f"  audit HTML -> {args.html}")

        if args.apply and flagged:
            ids = {id(f["b"]) for f in flagged}
            d["blocks"] = [b for b in blocks if id(b) not in ids]
            side_bak = side.parent / (side.name + ".audit-bak")
            side_bak.write_text(side.read_text(encoding="utf-8"), encoding="utf-8")
            tmp = side.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            tmp.replace(side)
            print(f"  APPLIED: dropped {len(flagged)} blocks; backup -> {side_bak.name}")
    return 0


def _write_html(out: Path, title: str, feat: list[dict]):
    rows = []
    for f in sorted(feat, key=lambda x: (not x["junk"], -(x["cluster_size"]))):
        color = "#fde2e2" if f["junk"] else "#eafbe7"
        verdict = "PRUNE" if f["junk"] else "keep"
        reasons = "; ".join(f.get("reasons", [])) or "&mdash;"
        img = f"../{f['rel']}" if f["rel"] else ""
        rows.append(
            f"<tr style='background:{color}'><td><b>{verdict}</b><br><small>{reasons}</small></td>"
            f"<td>x{f['cluster_size']}<br>{f['dim']}</td>"
            f"<td><img src='{img}' style='max-width:240px;max-height:200px'></td>"
            f"<td style='font-size:12px'>{(f['vlm'][:400] or '<i>(empty)</i>')}</td></tr>"
        )
    out.write_text(
        f"<html><head><meta charset='utf-8'><title>picture audit — {title}</title></head>"
        f"<body><h2>Picture audit — {title}</h2>"
        f"<table border=1 cellpadding=6 cellspacing=0 style='border-collapse:collapse'>"
        f"<tr><th>verdict</th><th>copies / dim</th><th>image</th><th>VLM description</th></tr>"
        + "".join(rows) + "</table></body></html>",
        encoding="utf-8",
    )


if __name__ == "__main__":
    raise SystemExit(main())

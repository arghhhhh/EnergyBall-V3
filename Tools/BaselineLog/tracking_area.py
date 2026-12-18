#!/usr/bin/env python3
"""Map where the Kinect really tracks people, from baseline logs (BaselineLogger.cs).

Usage:
    python tracking_area.py                       # the default BaselineLogs folder
    python tracking_area.py LOG.jsonl [MORE ...]  # files or folders, like summarize_baseline.py
    python tracking_area.py --out area.svg --cell 0.25

Every depth sample ('s' line) holds the SpineShoulder and both hands in Kinect camera space
(x = left / right of the sensor's axis, + to the sensor's left = a player's right when facing
it; z = meters from the sensor). This tool pools them on a top-down grid and reports, per cell:
  - how often the body was there (tracked SpineShoulder),
  - the share of those samples with both hands Tracked (not Inferred): where play works,
plus where bodies were lost (last tracked position) and where new bodies were first found.

Output: a text table (per depth band: the x range where the body and both hands were tracked)
and an SVG map (open it in a browser) with the sensor's nominal field of view (70.6 deg wide,
0.5 to 4.5 m) drawn for reference.

To map a room: log a session with nobody else in view and walk it slowly. See
Docs/BaselineLog.md ("Mapping the tracking area").
Standard library only.
"""

import argparse
import math
import os
import sys
from collections import defaultdict

sys.dont_write_bytecode = True  # no __pycache__ in the repo from importing the summary script
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from summarize_baseline import (  # noqa: E402
    DEFAULT_LOG_DIR,
    TRACKED,
    collect_files,
    find_losses,
    read_events,
)

FOV_DEG = 70.6  # Kinect v2 depth camera, horizontal
NEAR, FAR = 0.5, 4.5  # Kinect v2 body tracking range, m
HANDS_OK = 0.8  # share of samples with both hands Tracked to call a cell playable
MIN_SAMPLES = 3  # samples a cell needs before it counts


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("paths", nargs="*", help=f"log files or folders (default: {DEFAULT_LOG_DIR})")
    ap.add_argument("--out", default="tracking_area.svg", help="SVG map to write")
    ap.add_argument("--cell", type=float, default=0.25, help="grid cell size, m (default 0.25)")
    ap.add_argument("--include-dummies", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    files = collect_files(args.paths or [DEFAULT_LOG_DIR])
    cell = args.cell
    body = defaultdict(int)  # (ix, iz) -> samples with the body tracked there
    hands = defaultdict(int)  # (ix, iz) -> of those, both hands Tracked
    points = []  # (x, z, hands_ok)
    losses = []
    founds = []
    for fi, path in enumerate(files):
        events, _ = read_events(path)
        dummy = {}
        seen = set()
        for e in events:
            ev = e.get("ev")
            if ev == "player_add":
                dummy[e.get("p")] = bool(e.get("dummy"))
                continue
            if ev != "s" or dummy.get(e.get("p")) or e.get("lost"):
                continue
            if e.get("st") != TRACKED or "sz" not in e:
                continue
            x, z = e["sx"], e["sz"]
            ok = e.get("lt") == TRACKED and e.get("rt") == TRACKED
            key = (math.floor(x / cell), math.floor(z / cell))
            body[key] += 1
            hands[key] += ok
            points.append((x, z, ok))
            p = e.get("p")
            if p not in seen:
                seen.add(p)
                founds.append((x, z))
        losses += [l for l in find_losses(events, False, fi + 1) if l["pos"] is not None]

    if not points:
        sys.exit("No tracked Kinect samples in these logs.")

    report(points, body, hands, losses, founds, cell)
    write_svg(args.out, points, body, hands, losses, founds, cell)
    print(f"\nMap written to {os.path.abspath(args.out)}")


def report(points, body, hands, losses, founds, cell):
    zs = sorted(p[1] for p in points)
    print(f"Tracked body samples: {len(points)}  (one per 0.25 s per player by default)")
    print(f"Depth seen: nearest {zs[0]:.2f} m, farthest {zs[-1]:.2f} m")
    print()
    print("Per depth band: x range (left/right of the sensor's axis, m) where the body was")
    print("tracked, and where both hands were Tracked too (the playable width). x + = the")
    print("sensor's left = a player's RIGHT when facing it; x - = a player's LEFT.")
    print("     depth m    samples   body x range         width   hands-ok x range     width")
    bands = defaultdict(list)
    for x, z, ok in points:
        bands[math.floor(z / cell)].append((x, ok))
    for iz in sorted(bands):
        xs = sorted(x for x, _ in bands[iz])
        oks = sorted(x for x, ok in bands[iz] if ok)
        body_rng = f"{xs[0]:+.2f} .. {xs[-1]:+.2f}"
        ok_rng = f"{oks[0]:+.2f} .. {oks[-1]:+.2f}" if oks else "-"
        ok_w = f"{oks[-1] - oks[0]:.2f}" if oks else "-"
        half = math.tan(math.radians(FOV_DEG / 2)) * (iz + 0.5) * cell
        print(f"  {iz * cell:4.2f}-{(iz + 1) * cell:4.2f}  {len(xs):9d}   {body_rng:<18} "
              f"{xs[-1] - xs[0]:5.2f}   {ok_rng:<18} {ok_w:>5}   (nominal view +-{half:.2f})")
    if losses:
        print()
        print("Bodies lost at (x, z), m:")
        for l in sorted(losses, key=lambda l: (l["pos"][2], l["pos"][0])):
            print(f"  {l['pos'][0]:+.2f}, {l['pos'][2]:.2f}   ({l['outcome']})")
    if founds:
        print()
        print("New bodies first found at (x, z), m:")
        for x, z in sorted(founds, key=lambda f: (f[1], f[0])):
            print(f"  {x:+.2f}, {z:.2f}")


def write_svg(path, points, body, hands, losses, founds, cell):
    # Top-down, sensor at the bottom centre, depth going up, drawn as seen from behind the
    # sensor looking into the room: the sensor's left (+x, a player's right) is on the left.
    scale = 120  # px per m
    xmax = max(2.5, max(abs(p[0]) for p in points) + 0.5)
    zmax = max(FAR, max(p[1] for p in points) + 0.5)
    margin = 50
    width = int(2 * xmax * scale + 2 * margin)
    height = int(zmax * scale + 2 * margin)

    def sx(x):
        return margin + (xmax - x) * scale

    def sz(z):
        return height - margin - z * scale

    out = []
    a = out.append
    a(f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height + 130}" '
      f'font-family="sans-serif" font-size="12">')
    a(f'<rect width="100%" height="100%" fill="#ffffff"/>')
    # Grid every 0.5 m.
    for i in range(int(-xmax * 2), int(xmax * 2) + 1):
        x = i / 2
        a(f'<line x1="{sx(x):.1f}" y1="{sz(0):.1f}" x2="{sx(x):.1f}" y2="{sz(zmax):.1f}" '
          f'stroke="{"#cccccc" if i % 2 == 0 else "#eeeeee"}"/>')
        if i % 2 == 0:
            a(f'<text x="{sx(x):.1f}" y="{sz(0) + 16:.1f}" text-anchor="middle" fill="#666">{x:+.0f}</text>')
    for i in range(0, int(zmax * 2) + 1):
        z = i / 2
        a(f'<line x1="{sx(-xmax):.1f}" y1="{sz(z):.1f}" x2="{sx(xmax):.1f}" y2="{sz(z):.1f}" '
          f'stroke="{"#cccccc" if i % 2 == 0 else "#eeeeee"}"/>')
        a(f'<text x="{sx(-xmax) - 6:.1f}" y="{sz(z) + 4:.1f}" text-anchor="end" fill="#666">{z:.1f}</text>')
    # Nominal field of view.
    t = math.tan(math.radians(FOV_DEG / 2))
    poly = [(-t * NEAR, NEAR), (-t * FAR, FAR), (t * FAR, FAR), (t * NEAR, NEAR)]
    a('<polygon points="' + " ".join(f"{sx(x):.1f},{sz(z):.1f}" for x, z in poly)
      + '" fill="none" stroke="#888" stroke-dasharray="6,4"/>')
    # Cells: shade by hands-ok share, opacity by sample count. +x runs right to left, so a
    # cell's left edge on screen is its larger x.
    top = max(body.values())
    for (ix, iz), n in body.items():
        if n < MIN_SAMPLES:
            continue
        share = hands[(ix, iz)] / n
        color = "#2e9e4f" if share >= HANDS_OK else "#e0a526" if share >= 0.4 else "#d9534f"
        op = 0.35 + 0.65 * min(1.0, n / max(10, top * 0.3))
        a(f'<rect x="{sx((ix + 1) * cell):.1f}" y="{sz((iz + 1) * cell):.1f}" width="{cell * scale:.1f}" '
          f'height="{cell * scale:.1f}" fill="{color}" fill-opacity="{op:.2f}" stroke="#fff" stroke-width="0.5">'
          f'<title>x {ix * cell:+.2f}..{(ix + 1) * cell:+.2f}, z {iz * cell:.2f}..{(iz + 1) * cell:.2f}: '
          f'{n} samples, both hands tracked {100 * share:.0f}%</title></rect>')
    # Losses and first-found points.
    for l in losses:
        x, z = l["pos"][0], l["pos"][2]
        a(f'<g stroke="#000" stroke-width="2.5"><line x1="{sx(x) - 6:.1f}" y1="{sz(z) - 6:.1f}" '
          f'x2="{sx(x) + 6:.1f}" y2="{sz(z) + 6:.1f}"/><line x1="{sx(x) - 6:.1f}" y1="{sz(z) + 6:.1f}" '
          f'x2="{sx(x) + 6:.1f}" y2="{sz(z) - 6:.1f}"/><title>lost at {x:+.2f}, {z:.2f} ({l["outcome"]})</title></g>')
    for x, z in founds:
        a(f'<circle cx="{sx(x):.1f}" cy="{sz(z):.1f}" r="6" fill="none" stroke="#1f5fbf" stroke-width="2.5">'
          f'<title>first found at {x:+.2f}, {z:.2f}</title></circle>')
    # Sensor.
    a(f'<rect x="{sx(0) - 18:.1f}" y="{sz(0) - 6:.1f}" width="36" height="12" fill="#333"/>')
    a(f'<text x="{margin}" y="{margin - 18}" fill="#333">&#8592; sensor\'s left (a player\'s RIGHT '
      f'when facing it)</text>')
    a(f'<text x="{width - margin}" y="{margin - 18}" text-anchor="end" fill="#333">sensor\'s right '
      f'(a player\'s LEFT when facing it) &#8594;</text>')
    a(f'<text x="{sx(0):.1f}" y="{sz(0) + 32:.1f}" text-anchor="middle" font-weight="bold">KINECT</text>')
    # Legend.
    ly = height + 10
    items = (
        ("#2e9e4f", f"body + both hands tracked in &gt;= {HANDS_OK:.0%} of samples"),
        ("#e0a526", "hands often inferred (40-80%)"),
        ("#d9534f", "body only, hands mostly inferred (&lt; 40%)"),
    )
    lines = [(c, t) for c, t in items] + [
        (None, "X = body lost there     O = new body first found there"),
        (None, f"dashed = nominal view, {FOV_DEG} deg wide, {NEAR}-{FAR} m"),
        (None, "axes in m, drawn as the sensor sees the room; darker cells = more samples "
               "(hover a cell for counts)"),
    ]
    for i, (c, text) in enumerate(lines):
        y = ly + i * 18
        if c:
            a(f'<rect x="{margin}" y="{y}" width="14" height="14" fill="{c}"/>')
        a(f'<text x="{margin + 20}" y="{y + 12}">{text}</text>')
    a("</svg>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))


if __name__ == "__main__":
    main()

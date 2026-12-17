#!/usr/bin/env python3
"""Summarise EnergyBall V3 baseline logs (BaselineLogger.cs, Debug > Baseline Log).

Usage:
    python summarize_baseline.py                       # the default BaselineLogs folder
    python summarize_baseline.py LOG.jsonl [MORE.jsonl ...]
    python summarize_baseline.py LOG_FOLDER            # every *.jsonl in it

Logs live in Application.persistentDataPath/BaselineLogs, on Windows:
    %USERPROFILE%\\AppData\\LocalLow\\<company>\\<product>\\BaselineLogs

Several files are pooled (e.g. every session of a show). A file cut short by a crash is read up
to its last complete line. Standard library only.

Reports:
 1. Where players stand: Kinect torso depth (SpineShoulder z, meters from the sensor) and hand
    depth, and how far hands reach in front of the torso (torso z - hand z).
 2. Pushes (both hands Closed once the ball has started), split by why each hand was Closed:
    real Closed readings vs the hand-state filter's hold timeout vs the Max Player Distance
    override. Time for new players to get both hands read Open. Flicker of the filtered
    (gameplay) states and the raw Kinect states, per minute.
 3. Losing and finding bodies: how long the Kinect takes to find a lost body again and how far
    from where it was lost, and which Body Loss Grace / Reacquire Distance would have kept it.
"""

import argparse
import glob
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict

PERCENTILES = (5, 10, 25, 50, 75, 90, 95, 99)
RAW_NAMES = ("unknown", "not_tracked", "open", "closed", "lasso")
TRACKED = 2  # Kinect TrackingState.Tracked
SHORT_PUSH = 0.5
RAPID_FLIP = 0.5


def percentile(sorted_values, p):
    if not sorted_values:
        return float("nan")
    k = (len(sorted_values) - 1) * p / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return sorted_values[lo]
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def fmt(x, digits=2):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    return f"{x:.{digits}f}"


def describe(values, digits=2, unit=""):
    v = sorted(x for x in values if x is not None)
    if not v:
        return "no data"
    parts = [f"n={len(v)}"]
    parts += [f"p{p}={fmt(percentile(v, p), digits)}{unit}" for p in PERCENTILES]
    parts.append(f"min={fmt(v[0], digits)}{unit}")
    parts.append(f"max={fmt(v[-1], digits)}{unit}")
    return "  ".join(parts)


def histogram(values, start, stop, step, width=40):
    v = [x for x in values if x is not None]
    if not v:
        return []
    bins = Counter()
    nbins = int(round((stop - start) / step))
    for x in v:
        i = int(math.floor((x - start) / step))
        bins[max(-1, min(nbins, i))] += 1
    top = max(bins.values())
    used = [i for i, n in bins.items() if n]
    lines = []
    for i in range(min(used), max(used) + 1):
        n = bins.get(i, 0)
        if i == -1:
            label = f"   < {start:.2f}"
        elif i == nbins:
            label = f"  >= {stop:.2f}"
        else:
            label = f"{start + i * step:.2f}-{start + (i + 1) * step:.2f}"
        bar = "#" * int(round(width * n / top)) if top else ""
        lines.append(f"    {label:>11}  {n:7d}  {100.0 * n / len(v):5.1f}%  {bar}")
    return lines


def read_events(path):
    events = []
    bad = 0
    with open(path, encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                events.append(json.loads(raw))
            except json.JSONDecodeError:
                bad += 1  # a line cut off by a crash
    return events, bad


# Application.persistentDataPath/BaselineLogs for this project (ProjectSettings: company
# DefaultCompany, product "Energy Ball VFX").
DEFAULT_LOG_DIR = os.path.join(
    os.path.expanduser("~"),
    "AppData",
    "LocalLow",
    "DefaultCompany",
    "Energy Ball VFX",
    "BaselineLogs",
)


def expand(p):
    # Accept cmd-style %VAR%, PowerShell-style $env:VAR and ~ whatever shell passed them through.
    p = re.sub(r"\$env:(\w+)", lambda m: os.environ.get(m.group(1), m.group(0)), p)
    return os.path.expanduser(os.path.expandvars(p))


def collect_files(paths):
    files = []
    missing = []
    for raw in paths:
        p = expand(raw)
        if os.path.isdir(p):
            found = sorted(glob.glob(os.path.join(p, "*.jsonl")))
            if not found:
                missing.append(f"{raw} (folder has no .jsonl files)")
            files += found
        else:
            found = sorted(glob.glob(p))
            if found:
                files += found
            else:
                missing.append(raw if raw == p else f"{raw} -> {p}")
    if missing:
        sys.exit("Not found:\n  " + "\n  ".join(missing))
    return files


RETURN_WINDOW = 15.0  # s: a new body later than this after a loss counts as someone else
RETURN_DISTANCE = 2.0  # m: a new body farther than this from the loss counts as someone else
GRACE_STEPS = (1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0)
REACQUIRE_STEPS = (0.3, 0.5, 0.75, 1.0, 1.5)


def tracked_position(e):
    """SpineShoulder in Kinect camera space from a sample, if tracked and the body not lost."""
    if e.get("ev") != "s" or e.get("st") != TRACKED or e.get("lost") or "sz" not in e:
        return None
    return (e["sx"], e.get("sy", 0.0), e["sz"])


def find_losses(events, keep_dummies, file_index=0):
    """
    Every loss of a Kinect body in one session and what came back: the same body under its
    id ('found'), a new id taken over by distance ('reacquire'), or the player removed after
    the grace period and a new body appearing later ('new_body': the first new body within
    RETURN_WINDOW s and RETURN_DISTANCE m of the loss, each new body used once). 'gone' = removed and nobody new in time;
    'session_end' = the session ended during the grace period.
    gap = s from the loss to the body being back; dist = m between the last tracked
    SpineShoulder before the loss and the first one after.
    """
    dummy = {}
    last_pos = {}
    first_pos = {}
    added = []  # (t, p)
    open_loss = {}
    losses = []
    awaiting_pos = {}  # p -> loss waiting for the next tracked position of p
    for e in events:
        ev = e.get("ev")
        p = e.get("p")
        t = e.get("t")
        if ev == "player_add":
            dummy[p] = bool(e.get("dummy"))
            added.append((t, p))
            continue
        if p is None or (dummy.get(p) and not keep_dummies):
            continue
        pos = tracked_position(e)
        if pos is not None:
            last_pos[p] = pos
            first_pos.setdefault(p, pos)
            loss = awaiting_pos.pop(p, None)
            if loss is not None:
                loss["back_pos"] = pos
        if ev == "lost":
            loss = {"file": file_index, "p": p, "t": t, "pos": last_pos.get(p),
                    "outcome": None, "gap": None,
                    "back_pos": None, "end_t": None}
            open_loss[p] = loss
            losses.append(loss)
        elif ev in ("found", "reacquire") and p in open_loss:
            loss = open_loss.pop(p)
            loss["outcome"] = "found" if ev == "found" else "reacquire"
            loss["gap"] = t - loss["t"]
            awaiting_pos[p] = loss
        elif ev == "player_end" and p in open_loss:
            loss = open_loss.pop(p)
            loss["outcome"] = "removed" if e.get("reason") == "removed" else "session_end"
            loss["end_t"] = t

    used = set()
    for loss in losses:
        if loss["outcome"] != "removed":
            continue
        best = None
        for t_add, q in added:
            if q in used or q == loss["p"] or (dummy.get(q) and not keep_dummies):
                continue
            if not (loss["t"] < t_add <= loss["t"] + RETURN_WINDOW):
                continue
            if loss["pos"] is not None and q in first_pos:
                if math.dist(loss["pos"], first_pos[q]) > RETURN_DISTANCE:
                    continue
            if best is None or t_add < best[1]:
                best = (None, t_add, q)
        if best is None:
            loss["outcome"] = "gone"
            continue
        used.add(best[2])
        loss["outcome"] = "new_body"
        loss["gap"] = best[1] - loss["t"]
        loss["back_pos"] = first_pos.get(best[2])
    for loss in losses:
        loss["dist"] = (math.dist(loss["pos"], loss["back_pos"])
                        if loss["pos"] is not None and loss["back_pos"] is not None else None)
    return losses


class Player:
    def __init__(self, key, add_event):
        self.key = key
        self.dummy = bool(add_event.get("dummy"))
        self.late = bool(add_event.get("late"))
        self.add_t = add_event["t"]
        self.last_t = add_event["t"]
        self.end = None
        self.start = None
        self.hand_events = []


def report_losses(w, losses, settings_seen):
    w("")
    w("=" * 78)
    w("3. LOSING AND FINDING BODIES (Kinect camera space)")
    w("=" * 78)
    if not losses:
        w("No bodies lost.")
        return
    graces = sorted({s.get("grace") for s in settings_seen if s.get("grace") is not None})
    dists = sorted({s.get("reacquire_distance_base") for s in settings_seen
                    if s.get("reacquire_distance_base") is not None})
    if graces:
        w(f"Body Loss Grace in these logs: {', '.join(fmt(g, 1) + ' s' for g in graces)}; "
          f"Reacquire Distance (1x): {', '.join(fmt(d) + ' m' for d in dists)}")
    outcomes = Counter(l["outcome"] for l in losses)
    w(f"Bodies lost: {len(losses)}")
    labels = (
        ("found", "back under the same id within the grace period"),
        ("reacquire", "back under a new id within the grace period, near enough: kept"),
        ("new_body", f"removed, then a new body appeared within {RETURN_WINDOW:.0f} s and "
                     f"{RETURN_DISTANCE:.0f} m (the first one)"),
        ("gone", f"removed, no new body within {RETURN_WINDOW:.0f} s and {RETURN_DISTANCE:.0f} m "
                 "(left for good)"),
        ("session_end", "session ended during the grace period"),
    )
    for key, text in labels:
        if outcomes.get(key):
            w(f"  {key:<12} {outcomes[key]:4d}  {text}")
    back = [l for l in losses if l["outcome"] in ("found", "reacquire", "new_body")]
    if not back:
        return
    w("")
    w("Time from losing a body to a body being back there, s (found + reacquire + new body):")
    w("  " + describe([l["gap"] for l in back]))
    w("Distance from where it was lost to where it was back, m (SpineShoulder):")
    w("  " + describe([l["dist"] for l in back]))
    w("Each loss (x = left/right of the sensor's axis, z = depth; positions where lost / back):")
    w("  file   t (s)   outcome     gap s  dist m   lost at x,z     back at x,z")
    for l in losses[:40]:
        lost_at = f"{l['pos'][0]:+.2f},{l['pos'][2]:.2f}" if l["pos"] else "-"
        back_at = f"{l['back_pos'][0]:+.2f},{l['back_pos'][2]:.2f}" if l["back_pos"] else "-"
        w(f"  {l['file']:>4} {l['t']:7.1f}   {l['outcome']:<10} {fmt(l['gap']):>6} {fmt(l['dist']):>7}   "
          f"{lost_at:>12}   {back_at:>12}")
    if len(losses) > 40:
        w(f"  ... {len(losses) - 40} more")
    w("")
    w("Returns that would have kept their player (ball, activation) for a grace period and")
    w("reacquire distance: share of the returns above. A same-id return needs no distance.")
    w("Wider settings also hand a ball to someone else who steps into that spot in time.")
    w("  grace \\ dist " + "".join(f"{d:>8.2f}" for d in REACQUIRE_STEPS))
    for g in GRACE_STEPS:
        row = []
        for d in REACQUIRE_STEPS:
            kept = sum(1 for l in back if l["gap"] <= g and (
                l["outcome"] == "found" or (l["dist"] is not None and l["dist"] <= d)))
            row.append(f"{100.0 * kept / len(back):7.0f}%")
        w(f"  {g:>5.1f} s     " + "".join(row))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "paths",
        nargs="*",
        help=f"log files or folders (default: {DEFAULT_LOG_DIR})",
    )
    ap.add_argument(
        "--include-dummies",
        action="store_true",
        help="count dummy players too (default: Kinect players only)",
    )
    args = ap.parse_args()

    files = collect_files(args.paths or [DEFAULT_LOG_DIR])
    if not files:
        sys.exit("No log files found.")

    players = {}
    samples = []
    pushes = []
    releases = []
    sessions = []
    settings_seen = []
    summaries = []
    bad_lines = 0
    session_minutes = 0.0

    losses = []
    for fi, path in enumerate(files):
        events, bad = read_events(path)
        dummy_only = False
        bad_lines += bad
        if not events:
            continue
        losses += find_losses(events, args.include_dummies, fi + 1)
        ts = [e["t"] for e in events if isinstance(e.get("t"), (int, float))]
        session_minutes += (max(ts) - min(ts)) / 60.0 if ts else 0.0
        for e in events:
            ev = e.get("ev")
            p = e.get("p")
            key = (fi, p)
            if ev == "session":
                sessions.append((path, e))
                dummy_only = bool(e.get("dummy_only"))
            elif ev == "settings":
                settings_seen.append(e)
            elif ev == "summary":
                # A dummy-only session's line counts only dummies: left out like they are.
                if args.include_dummies or not dummy_only:
                    summaries.append((path, e))
            elif ev == "player_add":
                players[key] = Player(key, e)
            if p is None or key not in players:
                continue
            pl = players[key]
            pl.last_t = max(pl.last_t, e["t"])
            if ev == "s":
                e["_player"] = pl
                samples.append(e)
            elif ev == "hand":
                pl.hand_events.append(e)
            elif ev == "push":
                e["_player"] = pl
                pushes.append(e)
            elif ev == "release":
                e["_player"] = pl
                releases.append(e)
            elif ev == "start":
                pl.start = e
            elif ev == "player_end":
                pl.end = e

    def keep(pl):
        return args.include_dummies or not pl.dummy

    kept = [pl for pl in players.values() if keep(pl)]
    out = []
    w = out.append

    w(f"Files: {len(files)}   sessions: {len(sessions)}   log time: {session_minutes:.1f} min")
    if bad_lines:
        w(f"  ({bad_lines} unreadable line(s) skipped, e.g. a line cut off by a crash)")
    for path, s in sessions:
        w(
            f"  {os.path.basename(path)}: {s.get('wall_clock')}  scene={s.get('scene')}  "
            f"dummy_only={s.get('dummy_only')}"
        )
    if settings_seen:
        distinct = []
        for s in settings_seen:
            row = (
                s.get("debounce_frames"),
                s.get("hold_time"),
                s.get("high_confidence_only"),
                s.get("max_distance_base"),
                s.get("body_scale"),
            )
            if row not in distinct:
                distinct.append(row)
        w("  hand-state settings seen (debounce frames, hold time s, high-conf only, "
          "max player distance at 1x, body scale):")
        for row in distinct:
            w(f"    {row}")
    n_kinect = sum(1 for pl in players.values() if not pl.dummy)
    n_dummy = sum(1 for pl in players.values() if pl.dummy)
    w(f"Players: {n_kinect} Kinect, {n_dummy} dummy"
      + ("" if args.include_dummies else "  (dummies excluded; --include-dummies to count them)"))

    # Presence minutes per player (excluding time the body was lost).
    # Logs written before the end-of-session clock fix stamped players ended at play-mode
    # exit at t ~ 0 (negative life): fall back to the last time the player was seen.
    def lost_s(pl):
        return max(0.0, pl.end.get("lost_s", 0.0)) if pl.end is not None else 0.0

    def presence(pl):
        if pl.end is not None and pl.end.get("life", -1) >= 0:
            return max(0.0, pl.end["life"] - lost_s(pl))
        return max(0.0, pl.last_t - pl.add_t - lost_s(pl))

    def started_minutes(pl):
        if pl.start is None:
            return 0.0
        end_t = max(pl.end["t"], pl.last_t) if pl.end is not None else pl.last_t
        return max(0.0, end_t - pl.start["t"] - lost_s(pl)) / 60.0

    total_presence_min = sum(presence(pl) for pl in kept) / 60.0
    total_started_min = sum(started_minutes(pl) for pl in kept)
    w(f"Player time: {total_presence_min:.1f} player-min tracked, "
      f"{total_started_min:.1f} player-min with the ball started")

    # ------------------------------------------------------------------ 1. distances
    w("")
    w("=" * 78)
    w("1. WHERE PLAYERS STAND (Kinect camera space, meters from the sensor)")
    w("=" * 78)
    ks = [s for s in samples if "sz" in s and not s.get("lost") and keep(s["_player"])]
    if not ks:
        w("No Kinect samples (dummy players only have world positions: see wsz / wlz / wrz).")
    else:
        torso = [s["sz"] for s in ks if s.get("st") == TRACKED]
        torso_started = [s["sz"] for s in ks if s.get("st") == TRACKED and s.get("started")]
        w(f"Samples: {len(ks)} (every {settings_seen[-1].get('sample_interval') if settings_seen else '?'} s "
          f"per player, lost bodies excluded); SpineShoulder tracked in {len(torso)}")
        w("")
        w("Torso depth (SpineShoulder z), all tracked samples:")
        w("  " + describe(torso))
        w("Torso depth, only while the ball is started (people actually playing):")
        w("  " + describe(torso_started))
        for limit in (2.5, 2.6, 2.9, 3.0, 3.5, 4.0):
            if torso:
                frac = sum(1 for z in torso if z > limit) / len(torso)
                w(f"  beyond {limit:.1f} m: {100 * frac:5.1f}% of samples")
        w("Histogram (all tracked samples):")
        out.extend(histogram(torso, 0.5, 4.5, 0.25))

        per_player = defaultdict(list)
        for s in ks:
            if s.get("st") == TRACKED:
                per_player[s["_player"].key].append(s["sz"])
        med = [percentile(sorted(v), 50) for v in per_player.values() if v]
        far = [max(v) for v in per_player.values() if v]
        w("")
        w(f"Per player ({len(med)} players), median torso depth of each player:")
        w("  " + describe(med))
        w("Per player, farthest torso depth each player reached:")
        w("  " + describe(far))

        def hand_rows(prefix_z, prefix_t, state_key):
            rows = []
            for s in ks:
                if s.get(prefix_t) == TRACKED and s.get("st") == TRACKED:
                    rows.append((s[prefix_z], s["sz"] - s[prefix_z], s.get(state_key), s["sz"]))
            return rows

        hands = hand_rows("lz", "lt", "l") + hand_rows("rz", "rt", "r")
        w("")
        w(f"Hand depth (both hands, joint Tracked, {len(hands)} hand samples):")
        w("  " + describe([h[0] for h in hands]))
        w("Reach: torso z - hand z (positive = hand in front of the torso), meters:")
        w("  all:          " + describe([h[1] for h in hands]))
        w("  hand Open:    " + describe([h[1] for h in hands if h[2] == "O"]))
        w("  hand Closed:  " + describe([h[1] for h in hands if h[2] == "C"]))
        for lo, hi in ((0, 1.5), (1.5, 2.0), (2.0, 2.5), (2.5, 3.0), (3.0, 9.9)):
            band = [h[1] for h in hands if lo <= h[3] < hi]
            if band:
                v = sorted(band)
                w(f"  torso {lo:.1f}-{hi:.1f} m: n={len(v):6d}  p50={fmt(percentile(v, 50))}  "
                  f"p90={fmt(percentile(v, 90))}  p99={fmt(percentile(v, 99))}  max={fmt(v[-1])}")
        inferred = sum(1 for s in ks for t in ("lt", "rt") if s.get(t) == 1)
        w(f"  (hand joint Inferred in {inferred} of {2 * len(ks)} hand samples, left out above)")
        far_samples = sum(1 for s in ks if s.get("far"))
        w(f"Max Player Distance override active in {far_samples} samples "
          f"({100.0 * far_samples / len(ks):.1f}%): both hands forced Closed, hidden")

    # ------------------------------------------------------------------ 2. pushes etc.
    w("")
    w("=" * 78)
    w("2. PUSHES, START-UP, FLICKER")
    w("=" * 78)

    kp = [e for e in pushes if keep(e["_player"])]
    kr = [e for e in releases if keep(e["_player"])]
    # Pair each push with the player's next release.
    rel_by_player = defaultdict(list)
    for r in kr:
        rel_by_player[r["_player"].key].append(r)
    for lst in rel_by_player.values():
        lst.sort(key=lambda r: r["t"])
    for e in kp:
        lst = rel_by_player[e["_player"].key]
        e["_release"] = next((r for r in lst if r["t"] >= e["t"]), None)

    w(f"Pushes: {len(kp)}"
      + (f"  ({60.0 * len(kp) / total_started_min:.1f} per player-hour of play)"
         if total_started_min > 0 else ""))
    w("A push = both gameplay hand states Closed once the ball has started (HandForce sets")
    w("pushParticles; drag drops to 0 and, if activated, one final force toward the target).")
    w("Class: 'reading' = both hands closed by debounced Closed readings; 'hold_timeout' = at")
    w("least one hand turned Closed by the filter after Hold Time without a reading; 'far_hand' =")
    w("Max Player Distance forced both Closed; 'far_release' = hands came back from that override")
    w("still Closed in the filter.")
    by_class = defaultdict(list)
    for e in kp:
        by_class[e.get("class", "?")].append(e)
    w("")
    w(f"  {'class':<13} {'count':>6} {'share':>6} {'/h play':>8} {'<0.5s':>6} {'<1s':>6} "
      f"{'p50 dur':>8} {'p90 dur':>8}")
    for cls in ("reading", "hold_timeout", "far_hand", "far_release", "dummy", "other"):
        lst = by_class.get(cls, [])
        if not lst:
            continue
        durs = sorted(e["_release"]["duration"] for e in lst if e.get("_release"))
        short = sum(1 for d in durs if d < SHORT_PUSH)
        sec = sum(1 for d in durs if d < 1.0)
        rate = 60.0 * len(lst) / total_started_min if total_started_min > 0 else float("nan")
        w(f"  {cls:<13} {len(lst):6d} {100.0 * len(lst) / len(kp):5.1f}% {fmt(rate, 1):>8} "
          f"{short:6d} {sec:6d} {fmt(percentile(durs, 50)):>8} {fmt(percentile(durs, 90)):>8}")

    trig = Counter(e.get("trigger_cause") for e in kp)
    if kp:
        w("")
        w("By the cause of the hand that closed last (the one that set the push off):")
        for k, n in trig.most_common():
            w(f"  {k:<13} {n:6d}  {100.0 * n / len(kp):5.1f}%")
        filt = [e for e in kp
                if "hold_timeout" in (e.get("cause_l"), e.get("cause_r"))]
        w(f"Pushes with any hand closed by the hold timeout: {len(filt)}; "
          f"of those, set off by the timeout itself: "
          f"{sum(1 for e in filt if e.get('trigger_cause') == 'hold_timeout')}")
        reading = by_class.get("reading", [])
        quick = [e for e in reading if e.get("_release") and e["_release"]["duration"] < SHORT_PUSH
                 and e["_release"].get("cause") == "reading"]
        w(f"Reading pushes undone by an Open reading within {SHORT_PUSH}s "
          f"(likely misread Closed frames): {len(quick)}")
        not_act = sum(1 for e in kp if not e.get("activated"))
        oob = sum(1 for e in kp if not e.get("in_bounds"))
        lost = sum(1 for e in kp if e.get("lost"))
        w(f"Pushes while not activated (no final force, drag still 0): {not_act}; "
          f"ball out of bounds: {oob}; body lost (frozen states): {lost}")
        sr = [e.get(k) for e in kp for k in ("since_reading_l", "since_reading_r")
              if e.get(k) is not None]
        if sr:
            w("Seconds since each hand's last accepted Open/Closed reading at push start:")
            w("  " + describe(sr))

    # Start-up
    w("")
    starts = [pl.start for pl in kept if pl.start is not None and not pl.late]
    dts = [s["dt"] for s in starts]
    w("Time from a new player appearing to both hands reading Open (the ball starts), s:")
    w("  " + describe(dts))
    for limit in (1, 2, 3, 5, 10):
        if dts:
            w(f"  within {limit:>2d} s: {100.0 * sum(1 for d in dts if d <= limit) / len(dts):5.1f}%")
    ol = [s.get("open_l") for s in starts if s.get("open_l") is not None and s.get("open_l") >= 0]
    orr = [s.get("open_r") for s in starts if s.get("open_r") is not None and s.get("open_r") >= 0]
    w("  started players, first Open, left hand, s:  " + describe(ol))
    w("  started players, first Open, right hand, s: " + describe(orr))
    never = [pl for pl in kept if pl.start is None and not pl.late and pl.end is not None]
    w(f"Players who left without ever starting: {len(never)} of "
      f"{sum(1 for pl in kept if not pl.late and pl.end is not None)} finished players")
    if never:
        w("  their time tracked, s: " + describe([presence(pl) for pl in never], 1))

    # Flicker
    w("")
    hand_events = [h for pl in kept for h in pl.hand_events]
    cause_count = Counter(h.get("cause") for h in hand_events)
    w(f"Gameplay hand-state changes: {len(hand_events)}"
      + (f"  = {len(hand_events) / total_presence_min / 2:.2f} per hand per minute tracked"
         if total_presence_min > 0 else ""))
    for k, n in cause_count.most_common():
        rate = n / total_presence_min / 2 if total_presence_min > 0 else float("nan")
        w(f"  {k:<13} {n:7d}  {fmt(rate, 2)} /hand/min")
    started_changes = [h for h in hand_events if h.get("started")]
    if total_started_min > 0:
        oc = [h for h in started_changes if {h.get("from"), h.get("to")} == {"open", "closed"}]
        w(f"While started: {len(started_changes)} changes, "
          f"{len(oc) / total_started_min / 2:.2f} Open<->Closed flips per hand per minute")
    rapid = 0
    for pl in kept:
        by_hand = defaultdict(list)
        for h in pl.hand_events:
            by_hand[h["hand"]].append(h)
        for lst in by_hand.values():
            for a, b in zip(lst, lst[1:]):
                if b["t"] - a["t"] < RAPID_FLIP and b.get("to") == a.get("from"):
                    rapid += 1
    w(f"Rapid flips (a hand back to its previous state within {RAPID_FLIP}s): {rapid}")

    ends = [pl.end for pl in kept if pl.end is not None and pl.end.get("frames")]
    if ends:
        frames = sum(e["frames"] for e in ends)
        raw_changes = sum(e.get("raw_changes_l", 0) + e.get("raw_changes_r", 0) for e in ends)
        filt_changes = sum(e.get("changes_l", 0) + e.get("changes_r", 0) for e in ends)
        minutes = frames / 30.0 / 60.0
        w(f"Raw Kinect hand state (finished players, {frames} body frames ~ {minutes:.1f} min):")
        w(f"  raw changes {raw_changes / minutes / 2:.1f} per hand per minute vs "
          f"gameplay changes {filt_changes / minutes / 2:.2f}")
        counts = [0] * 5
        for e in ends:
            for side in ("raw_l", "raw_r"):
                for i, n in enumerate(e.get(side, [])[:5]):
                    counts[i] += n
        total = sum(counts) or 1
        w("  raw state share: " + "  ".join(
            f"{RAW_NAMES[i]}={100.0 * counts[i] / total:.1f}%" for i in range(5)))
        low = sum(e.get("low_conf_l", 0) + e.get("low_conf_r", 0) for e in ends)
        readings = counts[2] + counts[3]
        if readings:
            w(f"  low-confidence Open/Closed readings: {100.0 * low / readings:.1f}%")

    report_losses(w, losses, settings_seen)

    if summaries:
        w("")
        w("In-game summary line(s) (sessions that ended cleanly):")
        for path, s in summaries:
            w(f"  {os.path.basename(path)}: {s.get('reason')}: {s.get('duration')} s, pushes={s.get('pushes')} "
              f"(reading {s.get('pushes_reading')}, hold {s.get('pushes_hold_timeout')}, "
              f"far {s.get('pushes_far_hand')}), started {s.get('players_started')}, "
              f"never started {s.get('players_never_started')}")

    print("\n".join(out))


if __name__ == "__main__":
    main()

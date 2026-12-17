# Baseline Log

A record of how the Kinect v2 build behaves at real shows, used as the baseline for judging new
hand open / closed detection (Femto Bolt, ZED 2i). `BaselineLogger.cs`, driven by
`SceneController`. Off by default.

## Turning it on

Settings menu (or SceneController inspector): **Debug > Baseline Log > Log Baseline**. The
setting is kept by the working set, so it stays on across runs. Scene profiles don't store it, so
loading a profile mid-show doesn't turn it off. **Sample Interval** (default 0.25 s) sets how
often each player's depths are sampled. Events are logged as they happen.

A session starts when the setting turns on (or a scene loads with it on). It ends when the
setting turns off or the scene unloads (quit, or right-click reload, which starts a new file). Each
session is one file:

```
%USERPROFILE%\AppData\LocalLow\<company>\<product>\BaselineLogs\baseline_<yyyyMMdd_HHmmss>_<scene>.jsonl
```

The path is printed to the console when logging starts. The file is flushed every 5 s, so a crash
loses at most the last 5 s. A clean end adds a `summary` line and a console summary.

## Summarising

```
python Tools/BaselineLog/summarize_baseline.py <file or folder> [more ...]
```

Standard library only. Pass a folder to pool every session of a show. Dummy players are left
out unless you pass `--include-dummies`. With no arguments it reads the default log folder.

Sections: 1. where players stand, 2. pushes, start-up and flicker, 3. losing and finding
bodies. Section 3 pairs each `lost` with what came back: the same body (`found`), a new id
taken over (`reacquire`), or, once the player was removed, the first new body within 15 s and
2 m of where it was lost (`new_body`), else `gone`. It lists the time and distance of each
return, and a table of the share of returns a given Body Loss Grace and Reacquire Distance
would have kept (a wider setting also hands a ball to someone else stepping into that spot).

## Mapping the tracking area

```
python Tools/BaselineLog/tracking_area.py [<file or folder> ...] [--out tracking_area.svg] [--cell 0.25]
```

Pools the tracked SpineShoulder positions of every sample onto a top-down grid (Kinect camera
space: x left / right of the sensor's axis, z meters from it) and prints, per depth band, the x
range where the body was tracked and where both hands were Tracked too (the playable width),
plus where bodies were lost and where new bodies were first found. The SVG map (open it in a
browser) colors each cell by the share of samples with both hands Tracked and draws the
sensor's nominal field of view (70.6 degrees, 0.5 to 4.5 m), as the sensor sees the room: the
sensor's left (+x, a player's right when facing it) is on the left.

To map a room, log a session of its own (Log Baseline on, nobody else in view; Sample
Interval 0.1 gives a denser map) and walk it slowly with your hands out in a play pose:

1. Start centred about 1.5 m from the sensor and get the ball started.
2. Side-step slowly to one side until the body is lost (skeleton and ball freeze). Step back in
   and wait for it to find you again (a few seconds), then do the other side.
3. Step back 0.5 m and repeat, at 1.5, 2.0, 2.5, 3.0, 3.5 m and on until you're lost at the back.
4. Walk straight toward the sensor until you're lost up close, then back out.
5. Stop play and run the tool on that one file.

Tape marks on the floor every 0.5 m make the sweep even. Where the losses sit is the edge; the
green band inside it is where people can play with both hands read.

## Where each number comes from

- **Gameplay hand state** = `PlayerConstructor.leftHandState` / `rightHandState`, the state HandForce
  reads. Every change is a `hand` line with its `cause` (`HandStateCause`):
  - `reading`: `HandStateFilter` accepted `debounceFrames` Open / Closed readings in a row.
  - `hold_timeout`: the filter turned an Open hand Closed after `holdTime` without a reading
    (the Kinect still tracked the hand but read Unknown / Lasso / low confidence).
  - `tracking_lost`: the filter returned a hand to NotTracked after `holdTime` of NotTracked.
  - `far_hand`: in `SceneController.UpdateKinectPlayerData`, a hand beyond Max Player Distance
    (world z vs `maxDistanceFromCamera`) forces **both** hands Closed.
  - `far_release`: the hands came back in range, so the filter's state applies again.
  - `dummy`: a dummy's keys.
- **Push** = `pushParticles` going true once the ball has started, i.e. both gameplay states
  Closed (`HandForce.ManageHandForce`). Drag drops to 0; if the player is activated (pray
  gesture), one final force toward the push target. `push.class` is `reading` only if both hands
  closed from readings, otherwise the forced cause (far_hand > hold_timeout > far_release).
  `trigger` / `trigger_cause` is the hand that closed last. `release` has the duration.
- **Out of bounds** (`HandEffects`) forces only the *clamped* states (`*HandStateClamped`, the
  hand animation / VFX) Closed. HandForce reads the unclamped states, so out of bounds never
  causes a push. It's logged as `bounds` events and `push.in_bounds`.
- **Start** = `beginInitialization`, set the first step both gameplay states are Open
  (`SceneController.UpdateOtherPlayerData`). `start.dt` counts from the player's creation.
  `activate` is the separate pray gesture (`initialized`).
- **Depths** (`s` samples) are Kinect camera-space meters straight from the body frame:
  `sz` SpineShoulder, `shlz`/`shrz` the shoulders, `lz`/`rz` the hands, with tracking states
  (`st`, `lt`, `rt`: 2 tracked, 1 inferred, 0 not tracked). `wsz`/`wlz`/`wrz` are world z / body
  scale: the hand values are what Max Player Distance is compared with.
- `player_end` has per-player counters: raw Kinect state counts per frame
  (`raw_l`/`raw_r`: unknown, not_tracked, open, closed, lasso), raw and gameplay change counts,
  and low-confidence readings.

The `settings` line also has `grace` (Body Loss Grace, s) and `reacquire_distance_base`
(Reacquire Distance at 1x, m).

Players are numbered `p` per session. A body re-acquired under a new tracking id keeps its
number (`reacquire`). `lost` / `found` mark the body-loss grace period (states frozen).

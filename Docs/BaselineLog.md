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
out unless you pass `--include-dummies`.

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

Players are numbered `p` per session. A body re-acquired under a new tracking id keeps its
number (`reacquire`). `lost` / `found` mark the body-loss grace period (states frozen).

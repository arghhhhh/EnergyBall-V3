using System;
using System.Collections.Generic;
using System.IO;
using UnityEngine;
using Windows.Kinect;

/// <summary>
/// Baseline log for judging hand open / closed detection (Debug > Baseline Log > Log Baseline).
/// One JSON-lines file per session (from the setting turning on, or the scene loading with it
/// on, to the setting turning off or the scene unloading) under
/// <c>Application.persistentDataPath/BaselineLogs</c>, flushed every few seconds so a crash
/// loses at most that much. Summarise it with <c>Tools/BaselineLog/summarize_baseline.py</c>.
///
/// What it records, per player (numbered <c>p</c> within the session; a Kinect body re-acquired
/// under a new tracking id keeps its number):
/// - <c>hand</c>: every change of the gameplay hand state (<see cref="PlayerConstructor.leftHandState"/>
///   / <c>rightHandState</c>, what HandForce reads) with its <see cref="HandStateCause"/>: debounced
///   readings, the filter's hold timeout, the Max Player Distance override, or dummy controls.
/// - <c>push</c> / <c>release</c>: HandForce's push (both hands Closed once the ball has started,
///   <see cref="PlayerConstructor.pushParticles"/>), with the cause of each hand's close.
/// - <c>start</c>: both hands first read Open (the ball starts); <c>activate</c>: pray gesture.
/// - <c>s</c>: periodic samples of Kinect camera-space depths (SpineShoulder, shoulders, hands,
///   meters from the sensor) and the world positions the far rule tests.
/// - <c>player_end</c> and <c>summary</c> lines with counters.
///
/// Plain class driven by SceneController (like the force classes). Lines are formatted into a
/// reused char buffer and written through a buffered StreamWriter: no per-step allocations.
/// </summary>
public class BaselineLogger
{
    const float FlushInterval = 5f;
    const float ShortPushSeconds = 0.5f;

    /// <summary>One player's record for the current session.</summary>
    public class PlayerTrack
    {
        public int session;
        public int number;
        public ulong trackingId;
        public bool dummy;
        public bool late;
        public bool ended;

        public float addTime;
        public float startTime = -1f;
        public float activateTime = -1f;
        public float firstOpenLeft = -1f;
        public float firstOpenRight = -1f;

        public HandState stateLeft = HandState.NotTracked;
        public HandState stateRight = HandState.NotTracked;
        public HandStateCause closeCauseLeft;
        public HandStateCause closeCauseRight;
        public float closeTimeLeft;
        public float closeTimeRight;

        public bool started;
        public bool activated;
        public bool inBounds = true;
        public bool lost;
        public float lostSince;
        public float lostSeconds;

        public bool pushing;
        public float pushStartTime;
        public float pushMaxSpeed;

        public float nextSampleTime;

        // Latest Kinect frame (camera space, meters).
        public bool hasKinect;
        public Vector3 spineShoulder;
        public float shoulderLeftZ;
        public float shoulderRightZ;
        public Vector3 handLeft;
        public Vector3 handRight;
        public TrackingState spineTracking;
        public TrackingState handLeftTracking;
        public TrackingState handRightTracking;

        // Raw hand states, counted once per Kinect body frame.
        public int frames;
        public readonly int[] rawCountsLeft = new int[5];
        public readonly int[] rawCountsRight = new int[5];
        public int lowConfidenceLeft;
        public int lowConfidenceRight;
        public int rawChangesLeft;
        public int rawChangesRight;
        public HandState rawLeft = HandState.NotTracked;
        public HandState rawRight = HandState.NotTracked;

        public int changesLeft;
        public int changesRight;
        public int pushes;
    }

    static readonly string[] HandStateNames =
    {
        "unknown",
        "not_tracked",
        "open",
        "closed",
        "lasso",
    };
    static readonly string[] HandStateLetters = { "U", "N", "O", "C", "L" };
    static readonly string[] CauseNames =
    {
        "none",
        "reading",
        "hold_timeout",
        "tracking_lost",
        "far_hand",
        "far_release",
        "dummy",
    };
    static readonly string[] PushClassNames =
    {
        "reading",
        "hold_timeout",
        "far_hand",
        "far_release",
        "dummy",
        "other",
    };

    readonly LineBuilder line = new();
    readonly List<PlayerTrack> tracks = new();

    StreamWriter writer;
    int session;
    int nextPlayerNumber;
    float sessionStartTime;
    float nextFlushTime;
    string filePath;
    bool openFailed;

    // Logged settings, to write a line when they change mid-session.
    int loggedDebounce;
    float loggedHoldTime;
    bool loggedHighConfidence;
    float loggedMaxDistance;
    float loggedBodyScale;
    float loggedSampleInterval;
    bool loggedPrayToActivate;
    float loggedGracePeriod;
    float loggedReacquireDistance;
    float sampleInterval = 0.25f;
    float bodyScale = 1f;

    // Session counters for the summary line.
    int playersKinect;
    int playersDummy;
    int playersStarted;
    int playersEndedNeverStarted;
    float startDelaySum;
    int startDelayCount;
    readonly int[] pushesByClass = new int[6];
    int shortPushes;
    readonly int[] changesByCause = new int[7];
    float playerSeconds;

    public bool Active => writer != null;

    float lastTime;

    /// <summary>
    /// Time.time, but never going backwards: when play mode stops, the session is closed from
    /// SceneController.OnDestroy, where Time.time has already dropped back to ~0. Ending the
    /// session at the last time seen keeps durations and lifetimes right.
    /// </summary>
    float Now()
    {
        float t = Time.time;
        if (t > lastTime)
            lastTime = t;
        return lastTime;
    }

    /// <summary>
    /// Once per physics step, first thing: opens or closes the session with the setting, logs
    /// changed settings and flushes periodically.
    /// </summary>
    public void Tick(RuntimeSceneSettings settings, bool dummyOnlyMode)
    {
        if (settings == null)
            return;
        if (!settings.baselineLogging)
        {
            openFailed = false;
            if (Active)
                EndSession("disabled");
            return;
        }
        if (openFailed)
            return;

        float now = Now();
        if (!Active && !StartSession(settings, dummyOnlyMode, now))
            return;

        if (SettingsChanged(settings))
            WriteSettings(settings, now);

        if (now >= nextFlushTime)
        {
            nextFlushTime = now + FlushInterval;
            Flush();
        }
    }

    public void OnPlayerAdded(PlayerConstructor player)
    {
        if (!Active || player == null)
            return;
        EnsureTrack(player, false);
    }

    public void OnPlayerReacquired(PlayerConstructor player, ulong newTrackingId)
    {
        if (!Active || player == null)
            return;
        var track = EnsureTrack(player, true);
        float now = Now();
        if (track.lost)
        {
            track.lost = false;
            track.lostSeconds += now - track.lostSince;
        }
        line.Begin("reacquire", now - sessionStartTime);
        line.Int("p", track.number);
        line.ULong("old_kid", track.trackingId);
        line.ULong("kid", newTrackingId);
        Write();
        track.trackingId = newTrackingId;
    }

    public void OnBodyLost(PlayerConstructor player)
    {
        if (!Active || player == null)
            return;
        var track = EnsureTrack(player, true);
        float now = Now();
        track.lost = true;
        track.lostSince = now;
        line.Begin("lost", now - sessionStartTime);
        line.Int("p", track.number);
        Write();
    }

    public void OnBodyFound(PlayerConstructor player)
    {
        if (!Active || player == null)
            return;
        var track = EnsureTrack(player, true);
        float now = Now();
        if (track.lost)
        {
            track.lost = false;
            track.lostSeconds += now - track.lostSince;
        }
        line.Begin("found", now - sessionStartTime);
        line.Int("p", track.number);
        Write();
    }

    public void OnPlayerRemoved(PlayerConstructor player)
    {
        if (!Active || player == null)
            return;
        var track = player.baselineTrack;
        if (track == null || track.session != session || track.ended)
            return;
        EndTrack(track, "removed", Now());
        player.baselineTrack = null;
    }

    /// <summary>
    /// Latest Kinect frame for a player: camera-space joint positions and the raw hand states
    /// (once per new body frame, after the hand filters ran).
    /// </summary>
    public void RecordKinectFrame(
        PlayerConstructor player,
        Dictionary<JointType, Windows.Kinect.Joint> joints
    )
    {
        if (!Active || player == null)
            return;
        var track = EnsureTrack(player, true);
        float now = Now();

        Windows.Kinect.Joint spine = joints[JointType.SpineShoulder];
        Windows.Kinect.Joint handLeft = joints[JointType.HandLeft];
        Windows.Kinect.Joint handRight = joints[JointType.HandRight];
        track.hasKinect = true;
        track.spineShoulder = ToVector(spine.Position);
        track.spineTracking = spine.TrackingState;
        track.shoulderLeftZ = joints[JointType.ShoulderLeft].Position.Z;
        track.shoulderRightZ = joints[JointType.ShoulderRight].Position.Z;
        track.handLeft = ToVector(handLeft.Position);
        track.handRight = ToVector(handRight.Position);
        track.handLeftTracking = handLeft.TrackingState;
        track.handRightTracking = handRight.TrackingState;

        track.frames++;
        CountRaw(
            player.leftHandFilter,
            track.rawCountsLeft,
            ref track.rawLeft,
            ref track.rawChangesLeft,
            ref track.lowConfidenceLeft
        );
        CountRaw(
            player.rightHandFilter,
            track.rawCountsRight,
            ref track.rawRight,
            ref track.rawChangesRight,
            ref track.lowConfidenceRight
        );
    }

    /// <summary>
    /// After a player's gameplay step (UpdateOtherPlayerData): logs hand-state changes, the
    /// ball starting, pushes and releases, leaving / entering the play volume, and samples.
    /// </summary>
    public void AfterPlayerStep(PlayerConstructor player)
    {
        if (!Active || player == null)
            return;
        var track = EnsureTrack(player, true);
        float now = Now();
        float t = now - sessionStartTime;

        // Ending a push first: a hand that opened ends it, then the change is logged.
        bool pushing = player.beginInitialization && player.pushParticles;
        if (track.pushing && !pushing)
            ReleasePush(track, player, now, "hand_opened");

        CheckHand(track, player, true, now, t);
        CheckHand(track, player, false, now, t);

        if (!track.started && player.beginInitialization)
        {
            track.started = true;
            track.startTime = now;
            playersStarted++;
            line.Begin("start", t);
            line.Int("p", track.number);
            line.Bool("late", track.late);
            line.Float("dt", now - track.addTime, 3);
            line.Float("open_l", track.firstOpenLeft, 3);
            line.Float("open_r", track.firstOpenRight, 3);
            Write();
            if (!track.late)
            {
                startDelaySum += now - track.addTime;
                startDelayCount++;
            }
        }

        if (!track.activated && player.initialized)
        {
            track.activated = true;
            track.activateTime = now;
            line.Begin("activate", t);
            line.Int("p", track.number);
            line.Float("dt", now - track.addTime, 3);
            Write();
        }

        if (!track.pushing && pushing)
        {
            StartPush(track, player, now, t);
        }
        else if (track.pushing)
        {
            float speed = player.sphere != null ? player.sphere.linearVelocity.magnitude : 0f;
            if (speed > track.pushMaxSpeed)
                track.pushMaxSpeed = speed;
        }

        // wasInBounds is HandEffects' own view (updated only once the ball has started).
        if (player.beginInitialization && player.wasInBounds != track.inBounds)
        {
            track.inBounds = player.wasInBounds;
            line.Begin("bounds", t);
            line.Int("p", track.number);
            line.Bool("in", track.inBounds);
            Write();
        }

        if (now >= track.nextSampleTime)
        {
            track.nextSampleTime = now + sampleInterval;
            WriteSample(track, player, t);
        }
    }

    /// <summary>Closes the session: ends open players, writes the summary and closes the file.</summary>
    public void EndSession(string reason)
    {
        if (!Active)
            return;
        float now = Now();
        for (int i = 0; i < tracks.Count; i++)
        {
            if (!tracks[i].ended)
                EndTrack(tracks[i], "session_end", now);
        }

        float duration = now - sessionStartTime;
        line.Begin("summary", duration);
        line.Str("reason", reason);
        line.Float("duration", duration, 1);
        line.Int("players_kinect", playersKinect);
        line.Int("players_dummy", playersDummy);
        line.Int("players_started", playersStarted);
        line.Int("players_never_started", playersEndedNeverStarted);
        line.Float(
            "mean_time_to_start",
            startDelayCount > 0 ? startDelaySum / startDelayCount : float.NaN,
            2
        );
        line.Float("player_minutes", playerSeconds / 60f, 2);
        int totalPushes = 0;
        for (int i = 0; i < pushesByClass.Length; i++)
        {
            line.Int(PushKey(i), pushesByClass[i]);
            totalPushes += pushesByClass[i];
        }
        line.Int("pushes", totalPushes);
        line.Int("pushes_short", shortPushes);
        for (int i = 1; i < changesByCause.Length; i++)
            line.Int(ChangeKey(i), changesByCause[i]);
        Write();

        string summary =
            $"[BaselineLogger] Session ended ({reason}) after {duration / 60f:F1} min: "
            + $"{playersKinect} Kinect + {playersDummy} dummy players, {playersStarted} started, "
            + $"{totalPushes} pushes ({pushesByClass[0]} from readings, "
            + $"{pushesByClass[1]} hold timeout, {pushesByClass[2]} far hand, "
            + $"{shortPushes} shorter than {ShortPushSeconds}s). Log: {filePath}";
        Debug.Log(summary);

        try
        {
            writer.Flush();
            writer.Dispose();
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[BaselineLogger] Closing {filePath} failed: {e.Message}");
        }
        writer = null;
        tracks.Clear();
    }

    // ---- Session ----

    bool StartSession(RuntimeSceneSettings settings, bool dummyOnlyMode, float now)
    {
        string scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene().name;
        DateTime wallClock = DateTime.Now;
        try
        {
            string folder = Path.Combine(Application.persistentDataPath, "BaselineLogs");
            Directory.CreateDirectory(folder);
            filePath = Path.Combine(
                folder,
                $"baseline_{wallClock:yyyyMMdd_HHmmss}_{scene.Replace(' ', '_')}.jsonl"
            );
            writer = new StreamWriter(
                new FileStream(filePath, FileMode.Create, FileAccess.Write, FileShare.Read),
                new System.Text.UTF8Encoding(false),
                64 * 1024
            );
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[BaselineLogger] Can't open the baseline log: {e.Message}");
            writer = null;
            openFailed = true; // don't retry every step; toggling the setting retries
            return false;
        }

        session++;
        nextPlayerNumber = 0;
        sessionStartTime = now;
        nextFlushTime = now + FlushInterval;
        tracks.Clear();
        playersKinect = playersDummy = playersStarted = playersEndedNeverStarted = 0;
        startDelaySum = 0f;
        startDelayCount = 0;
        Array.Clear(pushesByClass, 0, pushesByClass.Length);
        Array.Clear(changesByCause, 0, changesByCause.Length);
        shortPushes = 0;
        playerSeconds = 0f;

        line.Begin("session", 0f);
        line.Int("version", 1);
        line.Str("wall_clock", wallClock.ToString("yyyy-MM-ddTHH:mm:ss"));
        line.Str("scene", scene);
        line.Str("unity", Application.unityVersion);
        line.Bool("editor", Application.isEditor);
        line.Bool("dummy_only", dummyOnlyMode);
        Write();
        WriteSettings(settings, now);
        Debug.Log($"[BaselineLogger] Logging to {filePath}");
        return true;
    }

    bool SettingsChanged(RuntimeSceneSettings s)
    {
        return s.handStateDebounceFrames != loggedDebounce
            || s.handStateHoldTime != loggedHoldTime
            || s.handStateHighConfidenceOnly != loggedHighConfidence
            || s.maxDistanceFromCamera != loggedMaxDistance
            || s.bodyScale != loggedBodyScale
            || s.baselineSampleInterval != loggedSampleInterval
            || s.prayToActivate != loggedPrayToActivate
            || s.bodyLossGracePeriod != loggedGracePeriod
            || s.bodyReacquireDistance != loggedReacquireDistance;
    }

    void WriteSettings(RuntimeSceneSettings s, float now)
    {
        loggedDebounce = s.handStateDebounceFrames;
        loggedHoldTime = s.handStateHoldTime;
        loggedHighConfidence = s.handStateHighConfidenceOnly;
        loggedMaxDistance = s.maxDistanceFromCamera;
        loggedBodyScale = s.bodyScale;
        loggedSampleInterval = s.baselineSampleInterval;
        loggedPrayToActivate = s.prayToActivate;
        loggedGracePeriod = s.bodyLossGracePeriod;
        loggedReacquireDistance = s.bodyReacquireDistance;
        bodyScale = s.bodyScale > 0f ? s.bodyScale : 1f;
        sampleInterval = Mathf.Max(0.02f, s.baselineSampleInterval);

        line.Begin("settings", now - sessionStartTime);
        line.Int("debounce_frames", s.handStateDebounceFrames);
        line.Float("hold_time", s.handStateHoldTime, 3);
        line.Bool("high_confidence_only", s.handStateHighConfidenceOnly);
        // Effective (world) value and its 1x base, which is in Kinect meters when the render
        // camera sits at the sensor's origin.
        line.Float("max_distance", s.maxDistanceFromCamera, 3);
        line.Float("max_distance_base", s.maxDistanceFromCamera / bodyScale, 3);
        line.Float("body_scale", s.bodyScale, 3);
        line.Bool("pray_to_activate", s.prayToActivate);
        // How long a lost body is kept, and how near a new body must appear to take it over
        // (effective world value; the 1x base is in Kinect meters, like max_distance_base).
        line.Float("grace", s.bodyLossGracePeriod, 3);
        line.Float("reacquire_distance_base", s.bodyReacquireDistance / bodyScale, 3);
        line.Float("sample_interval", sampleInterval, 3);
        Write();
    }

    void Flush()
    {
        try
        {
            writer.Flush();
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[BaselineLogger] Flush failed: {e.Message}");
        }
    }

    void Write()
    {
        try
        {
            line.End(writer);
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[BaselineLogger] Write failed, logging stopped: {e.Message}");
            try
            {
                writer.Dispose();
            }
            catch { }
            writer = null;
        }
    }

    // ---- Players ----

    PlayerTrack EnsureTrack(PlayerConstructor player, bool lazily)
    {
        var track = player.baselineTrack;
        if (track != null && track.session == session && !track.ended)
            return track;

        float now = Now();
        track = new PlayerTrack
        {
            session = session,
            number = nextPlayerNumber++,
            trackingId = player.userId,
            dummy = player.isDummy,
            // Found already in play (logging turned on mid-show): its join time is unknown.
            late = lazily && now > sessionStartTime,
            addTime = now,
            nextSampleTime = now,
        };
        player.baselineTrack = track;
        tracks.Add(track);
        if (track.dummy)
            playersDummy++;
        else
            playersKinect++;

        line.Begin("player_add", now - sessionStartTime);
        line.Int("p", track.number);
        line.ULong("kid", track.trackingId);
        line.Bool("dummy", track.dummy);
        line.Bool("late", track.late);
        line.Bool("started", player.beginInitialization);
        Write();
        return track;
    }

    void EndTrack(PlayerTrack track, string reason, float now)
    {
        if (track.pushing)
            ReleasePush(track, null, now, reason);
        if (track.lost)
        {
            track.lost = false;
            track.lostSeconds += now - track.lostSince;
        }
        track.ended = true;
        float life = now - track.addTime;
        playerSeconds += life;
        if (!track.started)
            playersEndedNeverStarted++;

        line.Begin("player_end", now - sessionStartTime);
        line.Int("p", track.number);
        line.Str("reason", reason);
        line.Bool("dummy", track.dummy);
        line.Bool("late", track.late);
        line.Float("life", life, 3);
        line.Float("lost_s", track.lostSeconds, 3);
        line.Bool("started", track.started);
        line.Float("start_dt", track.started ? track.startTime - track.addTime : float.NaN, 3);
        line.Int("frames", track.frames);
        line.Int("changes_l", track.changesLeft);
        line.Int("changes_r", track.changesRight);
        line.Int("raw_changes_l", track.rawChangesLeft);
        line.Int("raw_changes_r", track.rawChangesRight);
        line.Int("low_conf_l", track.lowConfidenceLeft);
        line.Int("low_conf_r", track.lowConfidenceRight);
        line.IntArray("raw_l", track.rawCountsLeft);
        line.IntArray("raw_r", track.rawCountsRight);
        line.Int("pushes", track.pushes);
        Write();
    }

    void CheckHand(PlayerTrack track, PlayerConstructor player, bool left, float now, float t)
    {
        HandState state = left ? player.leftHandState : player.rightHandState;
        HandState previous = left ? track.stateLeft : track.stateRight;
        if (state == previous)
            return;

        HandStateCause cause = player.isDummy
            ? HandStateCause.Dummy
            : (left ? player.leftHandCause : player.rightHandCause);
        HandStateFilter filter = left ? player.leftHandFilter : player.rightHandFilter;

        if (left)
        {
            track.stateLeft = state;
            track.changesLeft++;
            if (state == HandState.Closed)
            {
                track.closeCauseLeft = cause;
                track.closeTimeLeft = now;
            }
            if (state == HandState.Open && track.firstOpenLeft < 0f)
                track.firstOpenLeft = now - track.addTime;
        }
        else
        {
            track.stateRight = state;
            track.changesRight++;
            if (state == HandState.Closed)
            {
                track.closeCauseRight = cause;
                track.closeTimeRight = now;
            }
            if (state == HandState.Open && track.firstOpenRight < 0f)
                track.firstOpenRight = now - track.addTime;
        }
        changesByCause[(int)cause]++;

        line.Begin("hand", t);
        line.Int("p", track.number);
        line.Str("hand", left ? "L" : "R");
        line.Str("from", StateName(previous));
        line.Str("to", StateName(state));
        line.Str("cause", CauseNames[(int)cause]);
        line.Bool("started", player.beginInitialization);
        line.Bool("lost", track.lost);
        if (!player.isDummy)
        {
            line.Str("raw", StateName(filter.Raw));
            line.Bool("low_conf", filter.RawConfidence == TrackingConfidence.Low);
            line.Float(
                "since_reading",
                filter.LastReadingTime > 0f ? now - filter.LastReadingTime : float.NaN,
                3
            );
            if (track.hasKinect)
            {
                line.Float("z", left ? track.handLeft.z : track.handRight.z, 3);
                line.Float("torso_z", track.spineShoulder.z, 3);
            }
        }
        Write();
    }

    void StartPush(PlayerTrack track, PlayerConstructor player, float now, float t)
    {
        track.pushing = true;
        track.pushStartTime = now;
        track.pushMaxSpeed = player.sphere != null ? player.sphere.linearVelocity.magnitude : 0f;
        track.pushes++;

        int pushClass = PushClass(track.closeCauseLeft, track.closeCauseRight);
        pushesByClass[pushClass]++;
        // The hand that closed last set it off.
        float gap = track.closeTimeLeft - track.closeTimeRight;
        string trigger =
            Mathf.Abs(gap) < 1e-4f ? "both"
            : gap > 0f ? "L"
            : "R";
        HandStateCause triggerCause = gap >= 0f ? track.closeCauseLeft : track.closeCauseRight;

        line.Begin("push", t);
        line.Int("p", track.number);
        line.Str("class", PushClassNames[pushClass]);
        line.Str("cause_l", CauseNames[(int)track.closeCauseLeft]);
        line.Str("cause_r", CauseNames[(int)track.closeCauseRight]);
        line.Str("trigger", trigger);
        line.Str("trigger_cause", CauseNames[(int)triggerCause]);
        line.Float("gap", Mathf.Abs(gap), 3);
        line.Float("closed_l_for", now - track.closeTimeLeft, 3);
        line.Float("closed_r_for", now - track.closeTimeRight, 3);
        line.Bool("activated", player.initialized);
        line.Bool("in_bounds", player.wasInBounds);
        line.Bool("lost", track.lost);
        line.Float("speed", track.pushMaxSpeed / bodyScale, 3);
        if (!player.isDummy)
        {
            line.Str("raw_l", StateName(player.leftHandFilter.Raw));
            line.Str("raw_r", StateName(player.rightHandFilter.Raw));
            line.Float("since_reading_l", SinceReading(player.leftHandFilter, now), 3);
            line.Float("since_reading_r", SinceReading(player.rightHandFilter, now), 3);
        }
        if (track.hasKinect)
        {
            line.Float("torso_z", track.spineShoulder.z, 3);
            line.Float("lz", track.handLeft.z, 3);
            line.Float("rz", track.handRight.z, 3);
        }
        Write();
    }

    // player is null when the push ends because the player or the session ended.
    void ReleasePush(PlayerTrack track, PlayerConstructor player, float now, string reason)
    {
        track.pushing = false;
        float duration = now - track.pushStartTime;
        if (duration < ShortPushSeconds)
            shortPushes++;

        line.Begin("release", now - sessionStartTime);
        line.Int("p", track.number);
        line.Str("reason", reason);
        line.Float("duration", duration, 3);
        line.Float("max_speed", track.pushMaxSpeed / bodyScale, 3);
        if (player != null)
        {
            bool leftOpened = player.leftHandState != HandState.Closed;
            bool rightOpened = player.rightHandState != HandState.Closed;
            line.Str(
                "hand",
                leftOpened && rightOpened ? "both"
                    : leftOpened ? "L"
                    : rightOpened ? "R"
                    : "none"
            );
            HandStateCause cause = player.isDummy
                ? HandStateCause.Dummy
                : (leftOpened ? player.leftHandCause : player.rightHandCause);
            line.Str("cause", CauseNames[(int)cause]);
            line.Str("to", StateName(leftOpened ? player.leftHandState : player.rightHandState));
        }
        Write();
    }

    void WriteSample(PlayerTrack track, PlayerConstructor player, float t)
    {
        line.Begin("s", t);
        line.Int("p", track.number);
        line.Bool("lost", track.lost);
        line.Bool("started", player.beginInitialization);
        line.Str("l", HandStateLetters[Index(player.leftHandState)]);
        line.Str("r", HandStateLetters[Index(player.rightHandState)]);
        if (track.hasKinect)
        {
            line.Str("rl", HandStateLetters[Index(player.leftHandFilter.Raw)]);
            line.Str("rr", HandStateLetters[Index(player.rightHandFilter.Raw)]);
            line.Float("sx", track.spineShoulder.x, 3);
            line.Float("sy", track.spineShoulder.y, 3);
            line.Float("sz", track.spineShoulder.z, 3);
            line.Int("st", (int)track.spineTracking);
            line.Float("shlz", track.shoulderLeftZ, 3);
            line.Float("shrz", track.shoulderRightZ, 3);
            line.Float("lx", track.handLeft.x, 3);
            line.Float("ly", track.handLeft.y, 3);
            line.Float("lz", track.handLeft.z, 3);
            line.Int("lt", (int)track.handLeftTracking);
            line.Float("rx", track.handRight.x, 3);
            line.Float("ry", track.handRight.y, 3);
            line.Float("rz", track.handRight.z, 3);
            line.Int("rt", (int)track.handRightTracking);
        }
        // World positions / bodyScale: the hand z here is what Max Player Distance tests.
        float inv = 1f / bodyScale;
        if (player.SpineShoulder != null)
            line.Float("wsz", player.SpineShoulder.transform.position.z * inv, 3);
        line.Float("wlz", player.HandLeft.transform.position.z * inv, 3);
        line.Float("wrz", player.HandRight.transform.position.z * inv, 3);
        line.Bool("far", player.handsForcedFar);
        if (player.sphere != null)
            line.Float("bv", player.sphere.linearVelocity.magnitude * inv, 3);
        Write();
    }

    // ---- Helpers ----

    static void CountRaw(
        HandStateFilter filter,
        int[] counts,
        ref HandState previous,
        ref int changes,
        ref int lowConfidence
    )
    {
        HandState raw = filter.Raw;
        counts[Index(raw)]++;
        if (raw != previous)
            changes++;
        previous = raw;
        if (
            (raw == HandState.Open || raw == HandState.Closed)
            && filter.RawConfidence == TrackingConfidence.Low
        )
            lowConfidence++;
    }

    static float SinceReading(HandStateFilter filter, float now) =>
        filter.LastReadingTime > 0f ? now - filter.LastReadingTime : float.NaN;

    /// <summary>
    /// Push class: a forced close on either hand wins over readings (far hand, then hold
    /// timeout, then far release); "reading" only when both hands closed from readings.
    /// </summary>
    static int PushClass(HandStateCause left, HandStateCause right)
    {
        if (left == HandStateCause.FarHand || right == HandStateCause.FarHand)
            return 2;
        if (left == HandStateCause.HoldTimeout || right == HandStateCause.HoldTimeout)
            return 1;
        if (left == HandStateCause.FarRelease || right == HandStateCause.FarRelease)
            return 3;
        if (left == HandStateCause.Reading && right == HandStateCause.Reading)
            return 0;
        if (left == HandStateCause.Dummy && right == HandStateCause.Dummy)
            return 4;
        return 5;
    }

    static readonly string[] PushKeys =
    {
        "pushes_reading",
        "pushes_hold_timeout",
        "pushes_far_hand",
        "pushes_far_release",
        "pushes_dummy",
        "pushes_other",
    };

    static string PushKey(int i) => PushKeys[i];

    static readonly string[] ChangeKeys =
    {
        "changes_none",
        "changes_reading",
        "changes_hold_timeout",
        "changes_tracking_lost",
        "changes_far_hand",
        "changes_far_release",
        "changes_dummy",
    };

    static string ChangeKey(int i) => ChangeKeys[i];

    static int Index(HandState state)
    {
        int i = (int)state;
        return i >= 0 && i < HandStateNames.Length ? i : 0;
    }

    static string StateName(HandState state) => HandStateNames[Index(state)];

    static Vector3 ToVector(CameraSpacePoint p) => new(p.X, p.Y, p.Z);

    /// <summary>
    /// Builds one JSON object per line in a reused char buffer (no boxing, no ToString()).
    /// Keys and string values must be plain ASCII without quotes or backslashes, except those
    /// written through <see cref="Str"/>, which escapes them.
    /// </summary>
    sealed class LineBuilder
    {
        char[] buffer = new char[2048];
        int length;

        public void Begin(string eventName, float t)
        {
            length = 0;
            Append("{\"ev\":\"");
            Append(eventName);
            Append("\",\"t\":");
            AppendFloat(t, 3);
        }

        public void Int(string key, long value)
        {
            Key(key);
            AppendLong(value);
        }

        public void ULong(string key, ulong value)
        {
            Key(key);
            AppendULong(value);
        }

        public void Float(string key, float value, int decimals)
        {
            Key(key);
            AppendFloat(value, decimals);
        }

        public void Bool(string key, bool value)
        {
            Key(key);
            Append(value ? "1" : "0");
        }

        public void Str(string key, string value)
        {
            Key(key);
            Append('"');
            for (int i = 0; i < value.Length; i++)
            {
                char c = value[i];
                if (c == '"' || c == '\\')
                    Append('\\');
                if (c < ' ')
                    c = ' ';
                Append(c);
            }
            Append('"');
        }

        public void IntArray(string key, int[] values)
        {
            Key(key);
            Append('[');
            for (int i = 0; i < values.Length; i++)
            {
                if (i > 0)
                    Append(',');
                AppendLong(values[i]);
            }
            Append(']');
        }

        public void End(TextWriter writer)
        {
            Append('}');
            Append('\n');
            writer.Write(buffer, 0, length);
        }

        void Key(string key)
        {
            Append(",\"");
            Append(key);
            Append("\":");
        }

        void Append(string s)
        {
            for (int i = 0; i < s.Length; i++)
                Append(s[i]);
        }

        void Append(char c)
        {
            if (length == buffer.Length)
                Array.Resize(ref buffer, buffer.Length * 2);
            buffer[length++] = c;
        }

        void AppendFloat(float value, int decimals)
        {
            if (float.IsNaN(value) || float.IsInfinity(value))
            {
                Append("null");
                return;
            }
            long scale = 1;
            for (int i = 0; i < decimals; i++)
                scale *= 10;
            double scaled = Math.Round((double)value * scale, MidpointRounding.AwayFromZero);
            if (Math.Abs(scaled) > 9e17)
            {
                Append("null");
                return;
            }
            long n = (long)scaled;
            if (n < 0)
            {
                Append('-');
                n = -n;
            }
            AppendULong((ulong)(n / scale));
            if (decimals > 0)
            {
                Append('.');
                long fraction = n % scale;
                for (long d = scale / 10; d > 0; d /= 10)
                {
                    Append((char)('0' + fraction / d));
                    fraction %= d;
                }
            }
        }

        void AppendLong(long value)
        {
            if (value < 0)
            {
                Append('-');
                AppendULong((ulong)(-value));
                return;
            }
            AppendULong((ulong)value);
        }

        void AppendULong(ulong value)
        {
            if (value == 0)
            {
                Append('0');
                return;
            }
            int start = length;
            while (value > 0)
            {
                Append((char)('0' + (int)(value % 10)));
                value /= 10;
            }
            // Digits were written least significant first.
            for (int i = start, j = length - 1; i < j; i++, j--)
                (buffer[i], buffer[j]) = (buffer[j], buffer[i]);
        }
    }
}

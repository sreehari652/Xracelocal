#!/usr/bin/env python3
"""
ws_bridge.py  —  UWB Full Racing System  (Dynamic Track + Dynamic Penalties)
=============================================================================

UDP packet format from anchor ESP32:
  "A0,AT+RANGE=tid:0,mask:0F,seq:122,range:(354,636,1157,1134,0,0,0,0),ancid:(0,1,2,3,-1,-1,-1,-1)"

  • prefix  A{anchor_id}  (ignored — ancid field in payload is used instead)
  • tid     tag index (0-based)
  • range   8 values, first 4 used, in cm
  • ancid   which anchor each slot corresponds to (-1 = unused)

All positions and distances are in CENTIMETRES internally.
Track CSV coordinates must also be in cm.

Filtering pipeline (added):
  UDP raw ranges
    → Layer 1: per-anchor spike rejection  (jump > JUMP_THRESHOLD_CM discarded)
    → Layer 2: per-anchor rolling median   (window = MEDIAN_WINDOW)
    → Trilateration → (x, y)
    → Layer 3: per-tag Kalman filter       (4-state: x, y, vx, vy)
    → tag.update_position()
"""

import asyncio, websockets, socket, json, math, time, threading, signal, sys
import urllib.request, urllib.error, re
import numpy as np
from datetime import datetime
from collections import defaultdict, deque
import statistics

# ═══════════════════════════════════════════════════════════════════════
# FILTERING CONSTANTS  (tuned to match the actual Arduino firmware timing)
# ═══════════════════════════════════════════════════════════════════════
# Hardware cadence reference (from esp32s3_at_a0.ino / esp32s3_at_t0.ino):
#   AT+SETCAP=<UWB_TAG_COUNT>,10,1  → 10ms time-slot per tag, AT+SETRPT=1
#   means each anchor completes one full ranging round (all tags) every
#   UWB_TAG_COUNT * 10ms and reports immediately (no batching). With
#   UWB_TAG_COUNT=3 that's a ~30ms cycle per anchor → ~33Hz per anchor.
#   Four anchors writing to the same UDP port independently means actual
#   packet arrival at the bridge is irregular (anywhere from <5ms to
#   ~100ms+ apart) even though the underlying hardware cadence is steady.
#   KALMAN_DT below is only a fallback/seed value — the real dt used at
#   runtime is measured per-packet (see UWBFilter._l3) so prediction
#   accuracy doesn't degrade when packets arrive irregularly.
HARDWARE_SLOT_MS  = 10.0    # AT+SETCAP slot length, must match firmware
EXPECTED_TAG_SLOTS = 3      # AT+SETCAP tag count, must match firmware
EXPECTED_CYCLE_MS  = HARDWARE_SLOT_MS * EXPECTED_TAG_SLOTS   # ~30ms/anchor

JUMP_THRESHOLD_CM = 150.0   # L1: reject per-anchor jump larger than this.
                             # Real hardware noise between consecutive
                             # readings for the same anchor is ~0-40cm
                             # (measured from field logs); genuine
                             # multipath/NLOS spikes are 300cm+. 150cm
                             # comfortably separates the two.
MEDIAN_WINDOW     = 15       # L2: rolling median window per anchor —
                             # widened from 5 → 9 (≈270ms of history at
                             # the hardware's ~30ms/anchor cycle) for
                             # heavier smoothing of per-anchor range
                             # noise before it ever reaches trilateration
                             # or the Kalman stage. Lag tradeoff accepted
                             # since flicker reduction was prioritized.
KALMAN_R          = 60.0    # L3: measurement noise covariance (cm²).
KALMAN_Q          = 0.04    # L3: process noise covariance — heavy
                             # smoothing mode. The previous Q=12 traded
                             # too much smoothness for tracking speed:
                             # frame-to-frame jumps averaged ~6cm (visible
                             # flicker) because the filter trusted raw,
                             # noisy measurements almost directly. Q=0.15
                             # with R=30 cuts frame-to-frame jumps to
                             # ~1.4cm (well under the ~6-10cm raw noise
                             # floor) at the cost of more lag while
                             # cornering — an explicit tradeoff since
                             # flicker was the priority and lag is
                             # acceptable for this use case.
KALMAN_DT         = EXPECTED_CYCLE_MS / 1000.0   # seed value only (~0.03s)
KALMAN_DT_MIN     = 0.005   # clamp: ignore implausibly tiny dt (duplicate
                             # or near-simultaneous packets) to avoid
                             # divide-by-near-zero velocity blowups
KALMAN_DT_MAX     = 0.5     # clamp: if a tag went stale and comes back
                             # after a long gap, treat it as a fresh
                             # re-seed rather than projecting velocity
                             # across the whole gap

# ── Raw position-based speed calc (TagState.update_position) ────────────
# This is a SEPARATE speed calculation from the Kalman filter above — it's
# the one used for lap top-speed tracking. It had no dt floor or plausibility
# ceiling, so a single near-duplicate packet (tiny dt) or a brief filtered-
# position glitch could produce one absurd instantaneous speed reading
# (seen in practice: laps recording 383km/h-1292km/h "top speed" while the
# car was actually moving at 0-10km/h the whole race). These two constants
# fix that: POSITION_DT_MIN avoids the divide-by-near-zero blowup, and
# MAX_PLAUSIBLE_SPEED_CMS rejects any single-sample speed above what an RC
# car on this track can realistically reach, treating it as sensor/filter
# noise instead of a real reading.
POSITION_DT_MIN         = 0.01     # seconds — samples closer together than
                                     # this are skipped for speed purposes
                                     # rather than divided into a spike
MAX_PLAUSIBLE_SPEED_CMS = 3000.0    # cm/s == 108 km/h. Adjust to match the
                                     # real top speed your cars/track can hit
                                     # — set it comfortably above genuine
                                     # top speed but well below noise-spike
                                     # territory (hundreds of km/h).

# ═══════════════════════════════════════════════════════════════════════
# NETWORK CONFIGURATION  ← edit here
# ═══════════════════════════════════════════════════════════════════════
UDP_PORT      = 4210
IMU_UDP_PORT  = 4211   # IMU data from tag on RC car
WS_PORT       = 8001
WS_BIND_HOST  = "0.0.0.0"         # binds to all interfaces (accepts localhost + LAN)
BRIDGE_LAN_IP = "192.168.29.13"   # current Wi-Fi IPv4 (displayed on startup)

# ── IMU / ZUPT constants ──────────────────────────────────────────────
# ZUPT = Zero Velocity Update: freeze position completely when stationary.
# Position only resumes when motion is confirmed — eliminates all jitter.
IMU_GYRO_DEADBAND       = 0.02   # rad/s  — gyro noise floor, ignored
STATIC_GYRO_THR         = 0.08   # rad/s  — above this = definitely rotating
STATIC_ACCEL_DELTA_THR  = 0.8    # m/s²   — change in accel magnitude = moving
STATIC_FRAMES_TO_FREEZE = 8      # consecutive static IMU frames before freeze
MOTION_FRAMES_TO_UNFREEZE = 3    # consecutive motion frames before unfreeze
# When frozen, Kalman state velocity is zeroed so no velocity artifact on restart

# ── Forward/backward (reverse) detection ────────────────────────────────
# Facing direction comes from the gyro-derived IMU heading (see CollisionEngine
# heading tracking below). Actual movement direction comes from the position
# delta between updates. If the two disagree by more than REVERSE_ANGLE_THR_DEG
# while the car is moving faster than REVERSE_MIN_SPEED_CMS, the car is
# considered to be reversing (driving backward relative to where it's facing).
REVERSE_ANGLE_THR_DEG   = 100.0  # degrees — >90° apart means moving backward
REVERSE_MIN_SPEED_CMS   = 15.0   # cm/s — ignore jitter near-standstill

# IMU data per tag — written by imu_listener thread, read by udp_receiver
# {tag_id: {heading, gz, ax, ay, az, gx, gy, ts}}
imu_store: dict = {}


class MotionGate:
    """
    Per-tag ZUPT gate with hysteresis.
    Needs STATIC_FRAMES_TO_FREEZE consecutive static readings to freeze.
    Needs only MOTION_FRAMES_TO_UNFREEZE consecutive motion readings to unfreeze.
    This prevents flickering on the static/moving boundary.
    """
    def __init__(self):
        self.frozen        = False
        self.frozen_x      = 0.0
        self.frozen_y      = 0.0
        self._static_count = 0
        self._motion_count = 0
        self._prev_accel   = None   # previous accel magnitude for delta check

    def update(self, imu: dict | None, kalman_speed_cms: float) -> bool:
        """
        Returns True if car is considered stationary (position should be frozen).
        Uses IMU as primary detector; Kalman speed as fallback.
        """
        if imu is None:
            # No IMU — fall back to Kalman speed only
            moving = kalman_speed_cms > 5.0  # >5 cm/s = moving
        else:
            gz         = abs(imu.get('gz', 0.0))
            ax         = imu.get('ax', 0.0)
            ay         = imu.get('ay', 0.0)
            az         = imu.get('az', 0.0)
            accel_mag  = math.sqrt(ax**2 + ay**2 + az**2)
            accel_delta = abs(accel_mag - self._prev_accel) if self._prev_accel is not None else 0.0
            self._prev_accel = accel_mag

            # Rotating OR accel changing = moving
            rotating       = gz > STATIC_GYRO_THR
            accel_changing = accel_delta > STATIC_ACCEL_DELTA_THR
            moving = rotating or accel_changing

        if moving:
            self._motion_count += 1
            self._static_count  = 0
            if self._motion_count >= MOTION_FRAMES_TO_UNFREEZE:
                self.frozen = False
        else:
            self._static_count += 1
            self._motion_count  = 0
            if self._static_count >= STATIC_FRAMES_TO_FREEZE:
                self.frozen = True

        return self.frozen

    def freeze(self, x: float, y: float):
        """Store freeze position and zero Kalman velocity (called externally)."""
        self.frozen_x = x
        self.frozen_y = y

    def reset(self):
        self.frozen        = False
        self.frozen_x      = self.frozen_y = 0.0
        self._static_count = self._motion_count = 0
        self._prev_accel   = None

DJANGO_API_BASE    = 'https://xraceapi.zyberspace.in'
LAP_API_URL        = f'{DJANGO_API_BASE}/api/record-lap/'

# ── Anchor physical positions in METRES (matched to 14.64 m × 4.88 m track centered at 0,0) ──
# Edit ANCHOR_POSITIONS_M in metres; auto-converted to centimetres for internal UWB math.
ANCHOR_POSITIONS_M = {
    0: (-7.32, -2.44),
    1: ( 7.32, -2.44),
    2: ( 7.32,  2.44),
    3: (-7.32,  2.44),
}
ANCHOR_POSITIONS = {
    k: (x * 100.0, y * 100.0) for k, (x, y) in ANCHOR_POSITIONS_M.items()
}

ANCHOR_COUNT = len(ANCHOR_POSITIONS)
TAG_COUNT    = 6

# Range validity limits in CENTIMETRES (diagonal of 14.64m × 4.88m is ~1543 cm)
MIN_RANGE_M = 10.0
MAX_RANGE_M = 2000.0

# ── Default race / penalty values (overridden by admin_start payload) ──
TOTAL_LAPS_DEFAULT                     = 10
TOTAL_LAPS                             = TOTAL_LAPS_DEFAULT
MIN_LAPS_TO_QUALIFY                    = 3
MIN_LAP_TIME                           = 3.0   # seconds

WALL_HIT_PENALTY_DEFAULT               = 5.0
CAR_COLLISION_ATTACKER_PENALTY_DEFAULT = 5.0
CAR_COLLISION_VICTIM_BONUS_DEFAULT     = 2.0

WALL_HIT_PENALTY               = WALL_HIT_PENALTY_DEFAULT
CAR_COLLISION_ATTACKER_PENALTY = CAR_COLLISION_ATTACKER_PENALTY_DEFAULT
CAR_COLLISION_VICTIM_BONUS     = CAR_COLLISION_VICTIM_BONUS_DEFAULT

# ── Default start/finish in CENTIMETRES (overridden by CSV) ────────────────
# The S/F gate is stored as a GENERAL two-endpoint segment — (X1,Y1) to
# (X2,Y2) — not a fixed-X / Y-range pair. A fixed-X model only works when
# the track happens to run vertically at that point; on tracks where the
# inner→outer boundary at the S/F point is mostly horizontal or diagonal
# (dx bigger than dy), collapsing it to "one X, a Y-range" throws away
# almost all of the real width. Two endpoints work for any orientation.
START_LINE_X1        = 460.00
START_LINE_Y1        = 300.00
START_LINE_X2        = 460.00
START_LINE_Y2        = 340.00
LINE_CROSS_TOLERANCE = 8.00
LINE_Y_TOLERANCE     = 30.00
SF_CROSSING_DIR      = 'left_to_right'
# Full-width S/F gate: a band running the entire length of the segment
# (X1,Y1)-(X2,Y2) — stretched at load-time to reach from the inner boundary
# to the outer boundary at the S/F point, see _stretch_sf_to_track_width —
# and SF_GATE_DEPTH_X on either side of it, measured perpendicular to the
# segment (i.e. along the direction of travel through the gate, whatever
# that direction is). Any tag anywhere inside that band counts as crossing —
# i.e. the whole width of the track at the start/finish line is "live",
# not just a narrow strip or a small circle near the centre.
SF_GATE_DEPTH_X     = 35.00   # cm — thickness of the gate along the direction
                               # of travel (perpendicular to the S/F segment).
SF_GATE_EDGE_MARGIN = 15.00   # cm — extra slack past each endpoint of the
                               # segment so a car hugging the curb still
                               # triggers, even if the nearest-boundary-point
                               # lookup is a little off.

# Minimum effective checkpoint radius (cm). Any checkpoint defined in the
# CSV with a smaller radius is still treated as at least this generous, so
# "touch any part near checkpoint" works reliably.
CP_MIN_RADIUS = 45.00

DEFAULT_CIRCULAR_CHECKPOINTS = [
    (0, 390.0, 320.0, 22.0), (1, 290.0, 325.0, 22.0), (2, 190.0, 310.0, 22.0),
    (3, 80.0, 290.0, 22.0), (4, 55.0, 240.0, 22.0), (5, 80.0, 185.0, 22.0),
    (6, 160.0, 140.0, 22.0), (7, 280.0, 100.0, 22.0), (8, 420.0, 110.0, 22.0),
    (9, 530.0, 165.0, 22.0), (10, 555.0, 235.0, 22.0), (11, 530.0, 295.0, 22.0),
]
def _default_checkpoints_as_lines(circles):
    """Convert the built-in default checkpoint circles into perpendicular
    line segments, using each checkpoint's neighbors in the list as a
    rough centerline tangent (same idea as the CSV path's center-tangent
    fallback in _stretch_checkpoints_to_track_width) — rather than
    assuming every checkpoint sits on a purely horizontal stretch of
    track, which was wrong for checkpoints on the top/bottom of the loop.
    This is only used before a real track CSV is loaded.
    """
    n = len(circles)
    lines = []
    for i, (cid, cx, cy, cr) in enumerate(circles):
        _, px, py, _ = circles[(i - 1) % n]
        _, nx_pt, ny_pt, _ = circles[(i + 1) % n]
        tx, ty = nx_pt - px, ny_pt - py
        t_len = math.hypot(tx, ty) or 1.0
        nx, ny = -ty / t_len, tx / t_len
        x1, y1 = cx + nx * cr, cy + ny * cr
        x2, y2 = cx - nx * cr, cy - ny * cr
        lines.append((cid, x1, y1, x2, y2))
    return lines


CHECKPOINTS = _default_checkpoints_as_lines(DEFAULT_CIRCULAR_CHECKPOINTS)

tag_to_gp:              dict       = {}
current_group_id:       int | None = None
current_tournament_id:  int | None = None   # set from admin_start payload

CORNER_CUT_PENALTY         = 3.0
CORNER_CUT_VOID_LAP        = False
CAR_COLLISION_DISTANCE_M   = 25.0   # fallback centre-to-centre pre-check
CAR_COLLISION_COOLDOWN     = 3.0   # seconds — min gap between same-pair collisions

# Physical car dimensions in CENTIMETRES (F1-style RC car, tag at centre).
# These are now just the FALLBACK/DEFAULT dimensions used when a car hasn't
# been assigned its own length/width (see CollisionEngine.set_car_dims /
# CAR_DIMS_DEFAULT below) — per-car dims from the tag-assignment UI take
# priority and are used to compute each car's own collision rectangle.
CAR_LENGTH_CM = 40.0   # default car length in cm (30cm)
CAR_WIDTH_CM  = 15.0    # default car width in cm (15cm)
CAR_DIMS_DEFAULT = (CAR_LENGTH_CM, CAR_WIDTH_CM)
SPEED_DIFF_THRESHOLD       = 10.0
WALL_TOLERANCE_M           = 5.0
WALL_COLLISION_COOLDOWN    = 0.5
MAX_PLAUSIBLE_SPEED_M_S    = 2800.0
SPEED_DISPLAY_UNIT         = 'km/h'

PRINT_LAP_EVENTS       = True
PRINT_COLLISION_EVENTS = True
PRINT_WALL_EVENTS      = True
PRINT_ANOMALIES        = True

TRAIL_LENGTH = 30
TAG_TIMEOUT  = 5

checkpoint_touch_history: dict = {}
checkpoint_active_lap:    dict = {}  # cp_idx -> [{car_id, car_name}], current lap only, cleared per car on lap done


# ═══════════════════════════════════════════════════════════════════════
# THREE-LAYER UWB FILTER  (one instance per tag)
# ═══════════════════════════════════════════════════════════════════════

class UWBFilter:
    """
    Layer 1 — per-anchor jump rejection
      Any anchor reading that jumps more than JUMP_THRESHOLD_CM from its
      last accepted value is treated as a spike and replaced with the
      last known good value (or 0 if none yet).

    Layer 2 — per-anchor rolling median
      A deque of the last MEDIAN_WINDOW valid readings per anchor.
      Median is used (not mean) because it is completely immune to
      remaining outliers.

    Layer 3 — Kalman filter on final (x, y)
      4-state filter: [x, y, vx, vy].  Predicts ahead then corrects
      with the trilaterated measurement.  R / Q are tuned for medium
      aggression: smooth enough to kill jitter, responsive enough to
      follow a fast RC car.
    """

    def __init__(self, tag_id: int, anchor_count: int = 4):
        self.tag_id = tag_id
        self.n      = anchor_count

        # L1
        self._last_valid: dict[int, float] = {}

        # L2
        self._buffers: dict[int, deque] = {}

        # L3
        self._kf             = self._make_kalman()
        self._kf_initialised = False
        self._last_kf_time   = None   # wall-clock time of last KF update,
                                        # used to compute real per-packet dt

        # diagnostics
        self.l1_rejects  = 0
        self.l2_smoothed = 0
        self.l3_updates  = 0

    # ── L1 ──────────────────────────────────────────────────────────────
    def _l1(self, anchor_id: int, dist: float) -> float | None:
        if dist <= 0:
            return None
        prev = self._last_valid.get(anchor_id)
        if prev is not None and abs(dist - prev) > JUMP_THRESHOLD_CM:
            self.l1_rejects += 1
            return None          # spike — caller uses last good median
        self._last_valid[anchor_id] = dist
        return dist

    # ── L2 ──────────────────────────────────────────────────────────────
    def _l2(self, anchor_id: int, dist: float) -> float:
        buf = self._buffers.setdefault(anchor_id, deque(maxlen=MEDIAN_WINDOW))
        buf.append(dist)
        self.l2_smoothed += 1
        return statistics.median(buf)

    # ── L3 ──────────────────────────────────────────────────────────────
    @staticmethod
    def _make_kalman():
        """Build the KF structure once. F/Q get overwritten per-update in
        _l3() using the real measured dt, so the dt baked in here only
        matters for the very first predict() call before any real
        timestamp has been observed."""
        from filterpy.kalman import KalmanFilter
        dt = KALMAN_DT
        kf = KalmanFilter(dim_x=4, dim_z=2)
        kf.F = np.array([
            [1, 0, dt, 0],
            [0, 1,  0, dt],
            [0, 0,  1,  0],
            [0, 0,  0,  1],
        ], dtype=float)
        kf.H = np.array([
            [1, 0, 0, 0],
            [0, 1, 0, 0],
        ], dtype=float)
        kf.R = np.eye(2) * KALMAN_R
        kf.Q = np.eye(4) * KALMAN_Q
        kf.P = np.eye(4) * 20.0
        kf.x = np.zeros((4, 1))
        return kf

    @staticmethod
    def _f_for_dt(dt: float) -> np.ndarray:
        return np.array([
            [1, 0, dt, 0],
            [0, 1,  0, dt],
            [0, 0,  1,  0],
            [0, 0,  0,  1],
        ], dtype=float)

    @staticmethod
    def _q_for_dt(dt: float) -> np.ndarray:
        # Scale process noise with dt so longer gaps between packets
        # widen the uncertainty proportionally instead of using a fixed
        # value tuned for one specific (and often wrong) interval.
        return np.eye(4) * (KALMAN_Q * dt / KALMAN_DT)

    def _l3(self, x: float, y: float, now: float | None = None) -> tuple[float, float]:
        if not self._kf_initialised:
            self._kf.x[:] = [[x], [y], [0.0], [0.0]]
            self._kf_initialised = True
            self._last_kf_time = now
            return x, y

        # Compute real elapsed time since the last update. Falls back to
        # the seed KALMAN_DT if no timestamp was supplied (keeps the
        # filter usable even if a caller forgets to pass `now`).
        if now is not None and self._last_kf_time is not None:
            dt = now - self._last_kf_time
        else:
            dt = KALMAN_DT

        if dt > KALMAN_DT_MAX:
            # Tag was stale for a while (e.g. went out of range and came
            # back) — re-seed instead of projecting velocity across a
            # huge gap, which would fling the predicted position far
            # from reality.
            self._kf.x[:] = [[x], [y], [0.0], [0.0]]
            self._kf.P = np.eye(4) * 20.0
            self._last_kf_time = now
            return x, y

        dt = max(dt, KALMAN_DT_MIN)   # avoid divide-by-near-zero velocity blowups

        self._kf.F = self._f_for_dt(dt)
        self._kf.Q = self._q_for_dt(dt)
        self._kf.predict()
        self._kf.update(np.array([[x], [y]]))
        self._last_kf_time = now
        self.l3_updates += 1
        return float(self._kf.x[0, 0]), float(self._kf.x[1, 0])

    # ── Public API ───────────────────────────────────────────────────────
    def filter_ranges(self, raw: list[float]) -> list[float]:
        """Apply L1 + L2 to anchor ranges. Returns cleaned list (same length)."""
        out = []
        for i, r in enumerate(raw):
            if r <= 0:
                # Keep last smoothed value for this anchor if any
                buf = self._buffers.get(i)
                out.append(statistics.median(buf) if buf else 0.0)
                continue
            r1 = self._l1(i, r)
            if r1 is None:
                # Spike: use current median (don't update buffer)
                buf = self._buffers.get(i)
                out.append(statistics.median(buf) if buf else 0.0)
            else:
                out.append(self._l2(i, r1))
        return out

    def filter_position(self, x: float, y: float, now: float | None = None) -> tuple[float, float]:
        """Apply L3 Kalman to trilaterated (x, y). Pass `now` (time.time())
        so the filter can compute real elapsed-time dt instead of assuming
        a fixed interval — needed because UDP packet arrival from the
        anchors is irregular even though the underlying hardware ranging
        cycle (~30ms, from AT+SETCAP=3,10,1) is steady."""
        return self._l3(x, y, now)

    def reset(self):
        self._last_valid.clear()
        self._buffers.clear()
        self._kf             = self._make_kalman()
        self._kf_initialised = False
        self._last_kf_time   = None
        self.l1_rejects = self.l2_smoothed = self.l3_updates = 0


# ═══════════════════════════════════════════════════════════════════════
# UDP PACKET PARSER  — AT+RANGE string format
# ═══════════════════════════════════════════════════════════════════════

_RE_RANGE = re.compile(
    r'tid:(\d+).*?range:\(([^)]+)\)(?:.*?ancid:\(([^)]+)\))?',
    re.IGNORECASE
)

def parse_at_range(raw_bytes: bytes):
    text = raw_bytes.decode('utf-8', errors='ignore').strip()
    m = _RE_RANGE.search(text)
    if not m:
        raise ValueError(f"No AT+RANGE pattern in: {text!r}")

    tag_id    = int(m.group(1))
    range_raw = [float(x.strip()) for x in m.group(2).split(',')]
    ancid_raw = ([int(x.strip()) for x in m.group(3).split(',')]
                 if m.group(3) else [])
    ranges_m  = range_raw   # hardware already in cm
    return tag_id, ranges_m, ancid_raw


# ═══════════════════════════════════════════════════════════════════════
# TRACK CSV PARSER
# ═══════════════════════════════════════════════════════════════════════

def _nearest_point(points: list, x: float, y: float):
    """Nearest (px, py) in a polyline list to (x, y). Returns None if points is empty."""
    if not points:
        return None
    best, best_d2 = None, float('inf')
    for px, py in points:
        d2 = (px - x) ** 2 + (py - y) ** 2
        if d2 < best_d2:
            best_d2, best = d2, (px, py)
    return best


def _reorder_checkpoints_by_track_path(td: 'TrackData', cp_dict: dict):
    """Determine the TRUE physical lap order of checkpoints and return them
    sorted that way — index 0 = the checkpoint the car reaches first after
    leaving the S/F line, index -1 = the checkpoint reached last before
    re-crossing S/F. This does NOT assume the numeric CHECKPOINT id in the
    CSV reflects lap order — a track designer can number checkpoints in any
    order they like (e.g. by placement order while editing), and sorting by
    id can silently put the "first" and "last" checkpoints in the wrong
    slots. Instead this walks the track's own CENTER path (already ordered
    the way the car actually drives it) and measures each checkpoint's
    distance along that path, starting just after the S/F line.

    Falls back to id-ascending order (the previous behaviour) whenever the
    CSV doesn't include a CENTER path or there's nothing useful to compute
    from (0 or 1 checkpoints, degenerate S/F segment, etc.) — so tracks
    without path data behave exactly as before.
    """
    ids_sorted = sorted(cp_dict.keys())
    fallback = [(k, cp_dict[k][0], cp_dict[k][1], cp_dict[k][2]) for k in ids_sorted]

    n = len(td.center)
    if n < 3 or len(cp_dict) < 2:
        return fallback

    def nearest_center_idx(x, y):
        best_i, best_d = 0, None
        for i, (cx, cy) in enumerate(td.center):
            d = (cx - x) ** 2 + (cy - y) ** 2
            if best_d is None or d < best_d:
                best_d, best_i = d, i
        return best_i

    # Where the S/F line sits along the CENTER path (use the raw CSV
    # endpoints — this runs before _stretch_sf_to_track_width, so these are
    # still meaningful points near the track's centre).
    sf_mid_x = (td.sf_x1 + td.sf_x2) / 2.0
    sf_mid_y = (td.sf_y1 + td.sf_y2) / 2.0
    sf_idx = nearest_center_idx(sf_mid_x, sf_mid_y)

    # Figure out which indexing direction (increasing or decreasing) matches
    # the actual direction of travel through the S/F gate, using the same
    # normal-vector convention as _check_sf_line / _stretch_sf_to_track_width.
    seg_dx = td.sf_x2 - td.sf_x1
    seg_dy = td.sf_y2 - td.sf_y1
    seg_len = math.hypot(seg_dx, seg_dy) or 1.0
    nx, ny = -seg_dy / seg_len, seg_dx / seg_len   # unit normal to the S/F segment
    dsign = 1.0 if td.sf_dir == 'left_to_right' else -1.0
    travel_x, travel_y = nx * dsign, ny * dsign

    i_next = (sf_idx + 1) % n
    i_prev = (sf_idx - 1) % n
    tan_x = td.center[i_next][0] - td.center[i_prev][0]
    tan_y = td.center[i_next][1] - td.center[i_prev][1]
    forward_is_increasing = (tan_x * travel_x + tan_y * travel_y) >= 0.0

    def arc_forward(idx):
        return (idx - sf_idx) % n if forward_is_increasing else (sf_idx - idx) % n

    ranked = []
    for cid in ids_sorted:
        x, y, r = cp_dict[cid]
        idx = nearest_center_idx(x, y)
        ranked.append((arc_forward(idx), cid))
    ranked.sort(key=lambda t: t[0])

    ordered = [(cid, cp_dict[cid][0], cp_dict[cid][1], cp_dict[cid][2]) for _, cid in ranked]
    order_str = ' → '.join(str(cid) for _, cid in ranked)
    print(f"[TRACK] Checkpoint lap order resolved from track path: id {order_str} "
          f"(was id order {','.join(str(i) for i in ids_sorted)})")
    return ordered


def _stretch_sf_to_track_width(td: 'TrackData'):
    """Widen the S/F gate so it spans the FULL width of the track at that
    point — from the inner boundary to the outer boundary — instead of
    whatever narrow span happened to be given for the two S/F endpoints.
    This is what makes "the car can cross anywhere across the track" work:
    the gate band is only as wide as what we tell it the track is, so if
    the raw CSV endpoints are narrower than the physical track, cars near
    either edge would never trigger a start/finish crossing.

    The new inner/outer points become the gate's two endpoints DIRECTLY
    (no collapsing to "one X, a Y-range"). That matters whenever the local
    inner→outer direction isn't purely vertical — e.g. a track that runs
    mostly left-right at the S/F point has an inner/outer pair that differs
    mostly in X, not Y. The old code always kept the average X and only the
    Y-span, which on a mostly-horizontal segment threw away almost the
    entire real width (e.g. 120cm of true width collapsed to ~34cm).
    Storing both endpoints as-is works for any orientation.

    Requires both INNER and OUTER polylines to be loaded; if either is
    missing (e.g. a CENTER-only track), the original CSV/default S/F span
    is left untouched since there's no boundary geometry to stretch to.
    """
    mx = (td.sf_x1 + td.sf_x2) / 2.0
    my = (td.sf_y1 + td.sf_y2) / 2.0
    inner_pt = _nearest_point(td.inner, mx, my)
    outer_pt = _nearest_point(td.outer, mx, my)
    if inner_pt is None or outer_pt is None:
        return
    ix, iy = inner_pt
    ox, oy = outer_pt
    td.sf_x1, td.sf_y1 = ix, iy
    td.sf_x2, td.sf_y2 = ox, oy
    width = math.hypot(ox - ix, oy - iy)
    print(f"[TRACK] S/F stretched to full track width: "
          f"inner=({ix:.1f},{iy:.1f}) outer=({ox:.1f},{oy:.1f}) "
          f"→ width={width:.1f}cm")


def _stretch_checkpoints_to_track_width(td: 'TrackData'):
    """Widen each checkpoint to the full width of the track,
    similar to stretching S/F. Stretches from inner to outer boundary,
    or falls back to center-tangent perpendicular line segment.
    """
    new_cps = []
    for cp in td.checkpoints:
        cid, cx, cy, cr = cp
        inner_pt = _nearest_point(td.inner, cx, cy)
        outer_pt = _nearest_point(td.outer, cx, cy)
        if inner_pt is not None and outer_pt is not None:
            x1, y1 = inner_pt
            x2, y2 = outer_pt
            width = math.hypot(x2 - x1, y2 - y1)
            print(f"[TRACK] CP{cid} stretched to full track width: ({x1:.1f},{y1:.1f}) -> ({x2:.1f},{y2:.1f}) width={width:.1f}cm")
        elif len(td.center) >= 2:
            best_i, best_d = 0, None
            for i, (ccx, ccy) in enumerate(td.center):
                d = (ccx - cx) ** 2 + (ccy - cy) ** 2
                if best_d is None or d < best_d:
                    best_d, best_i = d, i
            n_c = len(td.center)
            i_next = (best_i + 1) % n_c
            i_prev = (best_i - 1) % n_c
            tx = td.center[i_next][0] - td.center[i_prev][0]
            ty = td.center[i_next][1] - td.center[i_prev][1]
            t_len = math.hypot(tx, ty) or 1.0
            nx, ny = -ty / t_len, tx / t_len
            x1, y1 = cx + nx * cr, cy + ny * cr
            x2, y2 = cx - nx * cr, cy - ny * cr
            print(f"[TRACK] CP{cid} projected perpendicular: ({x1:.1f},{y1:.1f}) -> ({x2:.1f},{y2:.1f}) length={2*cr:.1f}cm")
        else:
            x1, y1 = cx - cr, cy
            x2, y2 = cx + cr, cy
            print(f"[TRACK] CP{cid} horizontal fallback: ({x1:.1f},{y1:.1f}) -> ({x2:.1f},{y2:.1f})")
        new_cps.append((cid, x1, y1, x2, y2))
    td.checkpoints = new_cps


class TrackData:
    def __init__(self):
        self.center:      list = []
        self.inner:       list = []
        self.outer:       list = []
        self.checkpoints: list = []
        # S/F gate stored as a general two-endpoint segment (X1,Y1)-(X2,Y2),
        # not a fixed-X / Y-range pair — see START_LINE_* comment above.
        self.sf_x1:  float = START_LINE_X1
        self.sf_y1:  float = START_LINE_Y1
        self.sf_x2:  float = START_LINE_X2
        self.sf_y2:  float = START_LINE_Y2
        self.sf_dir: str   = SF_CROSSING_DIR

    def is_loaded(self) -> bool:
        return bool(self.center)

    def to_dict(self) -> dict:
        return dict(
            center=self.center,
            inner=self.inner,
            outer=self.outer,
            checkpoints=[
                {"id": cp[0], "x1": cp[1], "y1": cp[2], "x2": cp[3], "y2": cp[4]}
                for cp in self.checkpoints
            ],
            start_finish=dict(
                x1=self.sf_x1, y1=self.sf_y1,
                x2=self.sf_x2, y2=self.sf_y2, dir=self.sf_dir),
        )


def parse_track_csv(csv_text: str) -> TrackData:
    """CSV coordinates are stored in METRES. Tag positions used throughout the
    rest of this module (CHECKPOINTS, START_LINE_*, live x/y from hardware)
    are in CENTIMETRES — matching the frontend, which does the same *100
    conversion (see parseCsvIntoLiveTrack / applyLiveTrack in tag_manager.html).
    """
    M_TO_CM = 100.0
    td = TrackData()
    cp_dict: dict = {}

    for raw in csv_text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = [p.strip() for p in line.split(',')]
        if len(parts) < 2:
            continue
        kind = parts[0].upper()
        try:
            if kind == 'CENTER' and len(parts) >= 3:
                td.center.append((float(parts[1]) * M_TO_CM, float(parts[2]) * M_TO_CM))
            elif kind == 'INNER' and len(parts) >= 3:
                td.inner.append((float(parts[1]) * M_TO_CM, float(parts[2]) * M_TO_CM))
            elif kind == 'OUTER' and len(parts) >= 3:
                td.outer.append((float(parts[1]) * M_TO_CM, float(parts[2]) * M_TO_CM))
            elif kind == 'START_FINISH' and len(parts) >= 5:
                # Keep the two raw endpoints AS-IS (no collapsing to an
                # avg-X / min-max-Y box) — _stretch_sf_to_track_width will
                # replace them with the real inner/outer boundary points,
                # and preserving the true segment here means that stretch
                # step has a correct midpoint to search from regardless of
                # whether this segment is vertical, horizontal, or diagonal.
                td.sf_x1 = float(parts[1]) * M_TO_CM
                td.sf_y1 = float(parts[2]) * M_TO_CM
                td.sf_x2 = float(parts[3]) * M_TO_CM
                td.sf_y2 = float(parts[4]) * M_TO_CM
                if len(parts) >= 6:
                    td.sf_dir = parts[5].lower().strip()
            elif kind == 'CHECKPOINT' and len(parts) >= 5:
                cp_id = int(parts[1])
                x, y, r = float(parts[2]) * M_TO_CM, float(parts[3]) * M_TO_CM, float(parts[4]) * M_TO_CM
                cp_dict[cp_id] = (x, y, r)
        except (ValueError, IndexError) as e:
            print(f"[CSV] Parse warning on '{line}': {e}")
            continue

    if cp_dict:
        td.checkpoints = _reorder_checkpoints_by_track_path(td, cp_dict)

    _stretch_sf_to_track_width(td)
    _stretch_checkpoints_to_track_width(td)

    return td


def apply_track_data(td: TrackData):
    global CHECKPOINTS, START_LINE_X1, START_LINE_Y1, START_LINE_X2, START_LINE_Y2
    global SF_CROSSING_DIR

    if td.checkpoints:
        CHECKPOINTS = list(td.checkpoints)
        print(f"[TRACK] {len(CHECKPOINTS)} checkpoints loaded from CSV")
    else:
        print("[TRACK] No checkpoints in CSV — keeping previous")

    START_LINE_X1   = td.sf_x1
    START_LINE_Y1   = td.sf_y1
    START_LINE_X2   = td.sf_x2
    START_LINE_Y2   = td.sf_y2
    SF_CROSSING_DIR = td.sf_dir
    gate_width = math.hypot(START_LINE_X2 - START_LINE_X1, START_LINE_Y2 - START_LINE_Y1)
    print(f"[TRACK] S/F  ({START_LINE_X1:.3f},{START_LINE_Y1:.3f}) → "
          f"({START_LINE_X2:.3f},{START_LINE_Y2:.3f})cm  dir={SF_CROSSING_DIR}")
    print(f"[TRACK] S/F gate = full track width band  width={gate_width:.1f}cm  "
          f"depth=±{SF_GATE_DEPTH_X:.0f}cm  edge_margin=±{SF_GATE_EDGE_MARGIN:.0f}cm")

    for eng in race_mgr._engines.values():
        eng.reset()
    print("[TRACK] All lap engines reset with new track data")


current_track = TrackData()
current_track_glb_url: str = ""
current_track_name:    str = ""


# ═══════════════════════════════════════════════════════════════════════
# ANCID-AWARE RANGE REORDERING
# ═══════════════════════════════════════════════════════════════════════

def reorder_by_ancid(slot_ranges, ancid, n=ANCHOR_COUNT):
    has_ancid = bool(ancid) and any(a >= 0 for a in ancid)
    if not has_ancid:
        return [float(r) for r in slot_ranges[:n]]
    out = [0.0] * n
    for slot, anc in enumerate(ancid):
        if 0 <= anc < n and slot < len(slot_ranges):
            out[anc] = float(slot_ranges[slot])
    return out


# ═══════════════════════════════════════════════════════════════════════
# DYNAMIC CONFIG
# ═══════════════════════════════════════════════════════════════════════

def apply_race_config(cfg: dict, new_laps):
    global TOTAL_LAPS, WALL_HIT_PENALTY, CAR_COLLISION_ATTACKER_PENALTY, CAR_COLLISION_VICTIM_BONUS

    TOTAL_LAPS = new_laps if isinstance(new_laps, int) and new_laps > 0 else TOTAL_LAPS_DEFAULT

    w = cfg.get('object_collision_time')
    WALL_HIT_PENALTY = float(w) if w and float(w) > 0 else WALL_HIT_PENALTY_DEFAULT

    a = cfg.get('collision_creating_time')
    CAR_COLLISION_ATTACKER_PENALTY = float(a) if a and float(a) > 0 else CAR_COLLISION_ATTACKER_PENALTY_DEFAULT

    v = cfg.get('collision_absorbing_time')
    CAR_COLLISION_VICTIM_BONUS = float(v) if v and float(v) > 0 else CAR_COLLISION_VICTIM_BONUS_DEFAULT

    print(f"[CONFIG] laps={TOTAL_LAPS}  "
          f"wall={WALL_HIT_PENALTY}s  "
          f"attacker={CAR_COLLISION_ATTACKER_PENALTY}s  "
          f"victim_bonus={CAR_COLLISION_VICTIM_BONUS}s")


def reset_race_config():
    global TOTAL_LAPS, WALL_HIT_PENALTY, CAR_COLLISION_ATTACKER_PENALTY, CAR_COLLISION_VICTIM_BONUS
    TOTAL_LAPS                     = TOTAL_LAPS_DEFAULT
    WALL_HIT_PENALTY               = WALL_HIT_PENALTY_DEFAULT
    CAR_COLLISION_ATTACKER_PENALTY = CAR_COLLISION_ATTACKER_PENALTY_DEFAULT
    CAR_COLLISION_VICTIM_BONUS     = CAR_COLLISION_VICTIM_BONUS_DEFAULT


# ═══════════════════════════════════════════════════════════════════════
# API POSTER
# ═══════════════════════════════════════════════════════════════════════

def post_lap_to_api(tag_id: int, lap):
    gp = tag_to_gp.get(int(tag_id)) or tag_to_gp.get(str(tag_id))
    if not gp:
        print(f"[API] SKIP tag={tag_id} — not in tag_to_gp map ({tag_to_gp})")
        return

    body = json.dumps({
        "gp_id":          gp,
        "lap_number":     lap.lap_number,
        "raw_time":       round(lap.raw_time, 3),
        "elp_time":       round(lap.elp, 3),
        "penalty":        round(lap._pen, 3),
        "bonus":          round(lap._bon, 3),
        "wall_hits":      lap.wall_hits,
        "atk_hits":       lap.atk_hits,
        "vic_hits":       lap.vic_hits,
        "corner_cuts":    lap.corner_cuts,
        "voided":         lap.voided,
        "top_speed_kmh":  round(lap.top_speed_kmh, 2),
    }).encode()

    def _go():
        try:
            req = urllib.request.Request(
                LAP_API_URL, data=body,
                headers={'Content-Type': 'application/json'},
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                resp_body = r.read().decode('utf-8', errors='replace')
                print(f"[API] ✓ tag={tag_id} gp={gp} lap={lap.lap_number} "
                      f"raw={lap.raw_time:.2f}s elp={lap.elp:.2f}s  resp={resp_body[:80]}")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode('utf-8', errors='replace')
            print(f"[API] ✗ HTTP {e.code} tag={tag_id} lap={lap.lap_number}: {err_body[:200]}")
        except Exception as e:
            print(f"[API] ✗ error tag={tag_id} lap={lap.lap_number}: {e}")

    threading.Thread(target=_go, daemon=True).start()


# ═══════════════════════════════════════════════════════════════════════

class Positioning:
    @staticmethod
    def valid_anchors(ranges, ap):
        out = []
        for i, r in enumerate(ranges):
            if r <= 0 or i not in ap:
                continue
            if r < MIN_RANGE_M or r > MAX_RANGE_M:
                continue
            out.append({'id': i, 'range': r, 'x': ap[i][0], 'y': ap[i][1]})
        return out

    @staticmethod
    def tri3(a1, a2, a3):
        x1,y1,r1 = a1['x'],a1['y'],a1['range']
        x2,y2,r2 = a2['x'],a2['y'],a2['range']
        x3,y3,r3 = a3['x'],a3['y'],a3['range']
        A=2*(x2-x1); B=2*(y2-y1)
        C=r1**2-r2**2-x1**2+x2**2-y1**2+y2**2
        D=2*(x3-x2); E=2*(y3-y2)
        F=r2**2-r3**2-x2**2+x3**2-y2**2+y3**2
        den = A*E - B*D
        if abs(den) < 0.0001:
            d = math.hypot(x2-x1, y2-y1)
            ratio = r1/(r1+r2) if (r1+r2) > 0 else 0.5
            return x1+(x2-x1)*ratio, y1+(y2-y1)*ratio
        return (C*E-F*B)/den, (A*F-C*D)/den

    @staticmethod
    def multilat(va):
        if len(va) < 3:
            return None
        combos = []
        for i in range(len(va)):
            for j in range(i+1, len(va)):
                for k in range(j+1, len(va)):
                    px, py = Positioning.tri3(va[i], va[j], va[k])
                    combos.append((px, py))
        if not combos:
            return None
        return sum(c[0] for c in combos)/len(combos), sum(c[1] for c in combos)/len(combos)

    @staticmethod
    def calculate(ranges, ap):
        va = Positioning.valid_anchors(ranges, ap)
        nv = len(va)
        if nv >= 4:
            pos = Positioning.multilat(va); q = 'excellent'
        elif nv == 3:
            pos = Positioning.tri3(*va[:3]); q = 'good'
        elif nv == 2:
            a1, a2 = va[0], va[1]
            ratio = a1['range']/(a1['range']+a2['range']) if (a1['range']+a2['range']) > 0 else 0.5
            pos = (a1['x']+(a2['x']-a1['x'])*ratio, a1['y']+(a2['y']-a1['y'])*ratio)
            q = 'fair'
        else:
            return None, 'poor', nv
        if pos is None:
            return None, q, nv
        return (pos[0], pos[1]), q, nv


# ═══════════════════════════════════════════════════════════════════════
# TAG STATE  (positions in cm, speed in cm/s internally)
# ═══════════════════════════════════════════════════════════════════════

class TagState:
    def __init__(self, tid):
        self.id = tid; self.name = f"Car{tid}"
        self.x = self.y = 0.0
        self.status = False; self.last_update = 0.0
        self.quality = 'unknown'; self.anchor_count = 0
        self.history = deque(maxlen=TRAIL_LENGTH)
        self.update_count = 0
        self._prev_x = self._prev_y = self._prev_t = None
        self.speed_ms = self.max_speed_ms = 0.0
        self.pkt_total = self.pkt_accepted = self.pkt_rejected = 0
        self.last_ranges = [0.0]*ANCHOR_COUNT

        # ── THREE-LAYER FILTER (one per tag) ─────────────────────────
        self._filter = UWBFilter(tid, ANCHOR_COUNT)

        # ── ZUPT motion gate ──────────────────────────────────────────
        self._gate   = MotionGate()
        self.heading = 0.0   # degrees, from IMU

    def update_position(self, rx, ry, quality, anc, now):
        if self._prev_t is not None:
            dt = now - self._prev_t
            # Skip the speed update entirely on a near-duplicate/near-zero
            # dt — dividing a small position jitter by a tiny dt is what
            # produces artificial multi-hundred-km/h spikes.
            if dt >= POSITION_DT_MIN:
                instantaneous_speed = math.hypot(rx - self._prev_x, ry - self._prev_y) / dt
                if instantaneous_speed <= MAX_PLAUSIBLE_SPEED_CMS:
                    self.speed_ms = instantaneous_speed
                    self.max_speed_ms = max(self.max_speed_ms, self.speed_ms)
                else:
                    # Sensor/filter noise, not a real reading — log it but
                    # don't let it corrupt speed_ms or the lap's top speed.
                    print(f"⚠️ SPEED SPIKE REJECTED | Tag{self.id} computed "
                          f"{instantaneous_speed*0.036:.1f}km/h over dt={dt:.4f}s "
                          f"— discarded as noise, speed unchanged.")
        self._prev_x, self._prev_y, self._prev_t = rx, ry, now
        self.x, self.y = rx, ry
        self.quality = quality; self.anchor_count = anc
        self.status = True; self.last_update = now
        self.history.append((self.x, self.y, now))
        self.update_count += 1; self.pkt_accepted += 1

    def speed_display(self):
        if SPEED_DISPLAY_UNIT == 'km/h':
            return self.speed_ms * 0.036   # cm/s → km/h
        if SPEED_DISPLAY_UNIT == 'm/s':
            return self.speed_ms / 100.0
        return self.speed_ms

    def is_active(self):
        return self.status and (time.time() - self.last_update) < TAG_TIMEOUT

    def reset(self):
        self.history.clear()
        self._prev_x = self._prev_y = self._prev_t = None
        self.speed_ms = self.max_speed_ms = 0.0
        self.status = False
        self.update_count = self.pkt_total = self.pkt_accepted = self.pkt_rejected = 0
        self.last_ranges = [0.0]*ANCHOR_COUNT
        self._filter.reset()   # ← reset all three filter layers
        self._gate.reset()
        self.heading = 0.0


# ═══════════════════════════════════════════════════════════════════════
# SCORING
# ═══════════════════════════════════════════════════════════════════════

class LapScore:
    def __init__(self, car_id, car_name, lap_number):
        self.car_id = car_id; self.car_name = car_name; self.lap_number = lap_number
        self.raw_time = 0.0; self.closed_at = None
        self.wall_hits = self.atk_hits = self.vic_hits = self.corner_cuts = 0
        self.overspeed = self.voided = False; self._pen = self._bon = 0.0
        self.top_speed_kmh = 0.0   # max tag speed recorded during this lap

    def add_wall_hit(self):
        self._pen += WALL_HIT_PENALTY; self.wall_hits += 1
        if PRINT_WALL_EVENTS:
            print(f"  🚧 WALL  | {self.car_name} Lap {self.lap_number}  +{WALL_HIT_PENALTY}s")

    def add_attacker_penalty(self):
        self._pen += CAR_COLLISION_ATTACKER_PENALTY; self.atk_hits += 1
        if PRINT_COLLISION_EVENTS:
            print(f"  🔴 ATK   | {self.car_name} Lap {self.lap_number}  +{CAR_COLLISION_ATTACKER_PENALTY}s")

    def add_victim_bonus(self):
        self._bon += CAR_COLLISION_VICTIM_BONUS; self.vic_hits += 1
        if PRINT_COLLISION_EVENTS:
            print(f"  🟢 VIC   | {self.car_name} Lap {self.lap_number}  -{CAR_COLLISION_VICTIM_BONUS}s")

    def add_corner_cut(self):
        self.corner_cuts += 1
        if CORNER_CUT_VOID_LAP:
            self.voided = True
        else:
            self._pen += CORNER_CUT_PENALTY

    @property
    def elp(self):
        return float('inf') if self.voided else max(0.0, self.raw_time + self._pen - self._bon)

    def to_dict(self):
        return dict(car_id=self.car_id, car_name=self.car_name, lap=self.lap_number,
                    raw=round(self.raw_time, 3), penalty=round(self._pen, 3),
                    bonus=round(self._bon, 3), elp=round(self.elp, 3), voided=self.voided)


class ScoringEngine:
    def __init__(self):
        self._history = defaultdict(list); self._open = {}; self._names = {}; self._feed = []

    def register(self, cid, name): self._names[cid] = name
    def open_lap(self, cid, n): self._open[cid] = LapScore(cid, self._names.get(cid, f"Car{cid}"), n)

    def close_lap(self, cid, raw, top_speed_kmh=0.0):
        lap = self._open.pop(cid, None) or LapScore(cid, self._names.get(cid, f"Car{cid}"), 0)
        lap.raw_time = raw; lap.closed_at = time.time()
        lap.top_speed_kmh = round(float(top_speed_kmh), 2)
        self._history[cid].append(lap)
        msg = f"📊 LAP | {lap.car_name} Lap {lap.lap_number} raw={raw:.2f}s ELP={lap.elp:.2f}s  top={lap.top_speed_kmh:.1f}km/h"
        if PRINT_LAP_EVENTS: print(msg)
        self._feed.append(msg)
        post_lap_to_api(cid, lap)
        return lap

    def laps_done(self, cid): return len(self._history.get(cid, []))
    def qualifies(self, cid): return self.laps_done(cid) >= MIN_LAPS_TO_QUALIFY
    def best_elp(self, cid):
        v = [l.elp for l in self._history.get(cid, []) if not l.voided]
        return min(v) if v else float('inf')

    def wall_hit(self, cid):
        l = self._open.get(cid)
        if l: l.add_wall_hit(); self._feed.append(f"🚧 WALL {self._names.get(cid,'?')}")

    def car_collision(self, atk, vic):
        a = self._open.get(atk); v = self._open.get(vic)
        if a: a.add_attacker_penalty()
        if v: v.add_victim_bonus()
        self._feed.append(f"💥 {self._names.get(atk,'?')}>{self._names.get(vic,'?')}")

    def corner_cut(self, cid):
        l = self._open.get(cid)
        if l: l.add_corner_cut()

    def get_leaderboard(self):
        rows = []
        for cid, laps in self._history.items():
            valid = [l for l in laps if not l.voided]
            if not valid: continue
            best = min(valid, key=lambda l: (l.elp, l.closed_at or 0))
            rows.append(dict(car_id=cid, car_name=self._names.get(cid, f"Car{cid}"),
                             best_elp=round(best.elp, 3), best_raw=round(best.raw_time, 3),
                             best_lap=best.lap_number, laps_done=len(laps),
                             qualifies=self.qualifies(cid),
                             penalty_total=round(sum(l._pen for l in laps), 2),
                             bonus_total=round(sum(l._bon for l in laps), 2)))
        rows.sort(key=lambda r: (r['best_elp'], r['best_lap']))
        return rows

    def get_car_summary(self, cid):
        laps = self._history.get(cid, []); op = self._open.get(cid)
        return dict(car_id=cid, car_name=self._names.get(cid, f"Car{cid}"),
                    laps_done=len(laps), best_elp=self.best_elp(cid),
                    qualifies=self.qualifies(cid),
                    open_lap=op.to_dict() if op else None,
                    history=[l.to_dict() for l in laps])

    def get_feed(self, n=8): return self._feed[-n:]

    def reset(self):
        self._history.clear(); self._open.clear(); self._feed.clear()
        print("📊 Scoring reset")


# ═══════════════════════════════════════════════════════════════════════
# TRACK / COLLISION GEOMETRY
# ═══════════════════════════════════════════════════════════════════════

class Track:
    def __init__(self, outer, inner=None):
        self.outer = outer; self.inner = inner or []

    def has_width(self): return len(self.inner) > 0
    def get_outer_points(self): return self.outer
    def get_inner_points(self): return self.inner


def create_track_from_data(td: TrackData) -> Track:
    if td.inner and td.outer:
        return Track(td.outer, td.inner)
    return create_oval_track()


def create_oval_track(cx=305.0, cy=220.0, ow=260.0, oh=190.0, tw=30.0, n=40):
    o, i = [], []
    for k in range(n):
        a = 2*math.pi*k/n
        o.append((cx + ow*math.cos(a), cy + oh*math.sin(a)))
        i.append((cx + (ow-tw)*math.cos(a), cy + (oh-tw)*math.sin(a)))
    return Track(o, i)


def dist_to_boundary(px, py, pts):
    if not pts or len(pts) < 2:
        return float('inf')
    best = float('inf'); n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]; x2, y2 = pts[(i+1)%n]
        dx, dy = x2-x1, y2-y1; den = dx*dx + dy*dy
        if den == 0:
            d = math.hypot(px-x1, py-y1)
        else:
            t = max(0, min(1, ((px-x1)*dx + (py-y1)*dy) / den))
            d = math.hypot(px-x1-t*dx, py-y1-t*dy)
        best = min(best, d)
    return best


# ═══════════════════════════════════════════════════════════════════════
# LAP ENGINE
# ═══════════════════════════════════════════════════════════════════════

class LapEngine:
    def __init__(self, cid, name, sc):
        self.car_id = cid; self.car_name = name; self.scoring = sc
        self.current_lap = 0; self.laps_done = 0
        self.is_racing = False; self.race_finished = False; self.admin_armed = False
        self._lap_start = None; self._last_cross = 0.0; self._lap_times = []
        # 3-gate checkpoint state machine, evaluated in this order each lap:
        #   1) FIRST checkpoint (CHECKPOINTS[0], immediately after S/F) must
        #      trigger before anything else counts.
        #   2) INTERMEDIATE checkpoints (everything between first and last)
        #      may then be touched in any order, but every one of them must
        #      be visited at least once.
        #   3) FINAL checkpoint (CHECKPOINTS[-1], immediately before S/F)
        #      stays inactive — touches on it are ignored — until every
        #      intermediate checkpoint has been visited. Only then does it
        #      arm, and touching it is what makes the next S/F crossing
        #      valid.
        # _cp_touched_this_lap holds only the INTERMEDIATE indices touched
        # so far this lap (order-independent amongst themselves).
        self._cp_touched_this_lap: set = set()
        self._first_cp_done: bool = False
        self._final_cp_done: bool = False
        # Proximity-gate state: True while the tag is currently inside the
        # S/F radius. A crossing event fires only on the rising edge
        # (outside → inside), so sitting in the zone doesn't re-trigger.
        self._in_sf_zone = False
        self.current_lap_cp_hits: list = []
        self._in_cp_zones = {}

    def arm(self):
        self.admin_armed = True
        print(f"🟢 ARM | {self.car_name}")

    def update(self, x, y, speed, now):
        if self.race_finished:
            return []
        evs = []
        cp_ev = self._check_checkpoints(x, y, now) if self.is_racing else None
        if cp_ev:
            evs.append(cp_ev)
        sf_ev = self._check_sf_line(x, y, now)
        if sf_ev:
            evs.append(sf_ev)
        return evs

    def _check_sf_line(self, x, y, now):
        # Full-width band gate: an oriented rectangle running the entire
        # length of the S/F segment (START_LINE_X1,Y1)-(X2,Y2) — stretched
        # to the inner/outer track boundary at load time, see
        # _stretch_sf_to_track_width — and SF_GATE_DEPTH_X deep on either
        # side, measured perpendicular to that segment (i.e. along the
        # direction of travel through the gate, whatever that direction
        # actually is). This works for a vertical, horizontal, or diagonal
        # S/F line alike — a tag counts as at the start/finish if it's
        # anywhere across the full width, not just near the centre.
        seg_dx = START_LINE_X2 - START_LINE_X1
        seg_dy = START_LINE_Y2 - START_LINE_Y1
        seg_len = math.hypot(seg_dx, seg_dy) or 1.0
        ux, uy = seg_dx / seg_len, seg_dy / seg_len   # unit vector along gate width
        nx, ny = -uy, ux                                # unit normal (direction of travel)

        vx, vy = x - START_LINE_X1, y - START_LINE_Y1
        along  = vx * ux + vy * uy   # position along the width axis (0..seg_len)
        across = vx * nx + vy * ny   # position along the travel/depth axis

        in_width_band = -SF_GATE_EDGE_MARGIN <= along <= (seg_len + SF_GATE_EDGE_MARGIN)
        in_depth_band = abs(across) <= SF_GATE_DEPTH_X
        currently_in = in_width_band and in_depth_band

        if currently_in and not self._in_sf_zone:
            # Rising edge: just entered the zone — this is the crossing.
            self._in_sf_zone = True
            if now - self._last_cross < MIN_LAP_TIME:
                print(f"[SF] {self.car_name} debounce — ignored (x={x:.1f}cm y={y:.1f}cm)")
                return None
            print(f"[SF] ✓ {self.car_name} entered S/F zone  "
                  f"x={x:.3f}cm y={y:.3f}cm  "
                  f"(along={along:.0f}cm of {seg_len:.0f}cm width, across={across:.0f}cm)")
            self._last_cross = now
            return self._process_crossing(now)

        if not currently_in and self._in_sf_zone:
            self._in_sf_zone = False   # left the zone, ready to re-trigger next time
        return None

    def _clear_active_lap(self):
        """Remove this car's dots from all checkpoint active-lap entries and touch history."""
        self._in_cp_zones.clear()
        for cp_list in checkpoint_active_lap.values():
            cp_list[:] = [t for t in cp_list if t['car_id'] != self.car_id]
        for cp_list in checkpoint_touch_history.values():
            cp_list[:] = [t for t in cp_list if t['car_id'] != self.car_id]

    def _process_crossing(self, now):
        if self.race_finished:
            return None
        if not self.is_racing:
            if not self.admin_armed:
                return None
            self.is_racing = True; self.current_lap = 1
            self._lap_start = now; self._cp_touched_this_lap = set()
            self._first_cp_done = False; self._final_cp_done = False
            self.current_lap_cp_hits = []
            self._clear_active_lap()
            # Zero out any speed accumulated before the race actually started
            # (car handling/positioning while armed but not yet racing, or
            # leftover motion from a previous race) so Lap 1's top speed only
            # reflects genuine on-track motion — mirrors the reset close_lap()
            # already applies at the start of every subsequent lap.
            tag_state = tags.get(self.car_id)
            if tag_state:
                tag_state.max_speed_ms = 0.0
            self.scoring.open_lap(self.car_id, 1)
            print(f"🏁 START | {self.car_name} Lap 1/{TOTAL_LAPS}")
            return dict(type='race_start', car_id=self.car_id, car_name=self.car_name, lap=1, time=now)

        # Lap is only valid once the FINAL checkpoint gate fired — and, by
        # construction (see _check_checkpoints), that gate can only fire
        # after the first checkpoint and every intermediate checkpoint have
        # already been visited. So a single flag captures the whole chain:
        # missing first CP, missing any intermediate CP, or reaching the
        # final CP too early (while it was still inactive) all show up here
        # as "final not done". A track with 0 checkpoints is trivially valid.
        cp_requirements_met = (len(CHECKPOINTS) == 0) or self._final_cp_done
        if not cp_requirements_met:
            n = len(CHECKPOINTS)
            if not self._first_cp_done:
                reason = "first checkpoint (CP0) never triggered"
            else:
                intermediate_total = max(0, n - 2)
                missing_idx = [i for i in range(1, n - 1) if i not in self._cp_touched_this_lap]
                reason = (f"{len(missing_idx)}/{intermediate_total} intermediate CP(s) not hit "
                          f"(missing: {missing_idx}); final CP never armed/triggered")
            print(f"⚠ LAP VOID | {self.car_name} — {reason}")
            return dict(type='lap_void', car_id=self.car_id, car_name=self.car_name, lap=self.current_lap, time=now)

        raw = now - self._lap_start

        # Pull the tag's per-lap max speed (cm/s → km/h) then reset so
        # the next lap accumulates from zero.
        tag_state = tags.get(self.car_id)
        top_kmh = round((tag_state.max_speed_ms * 0.036), 2) if tag_state else 0.0
        if tag_state:
            tag_state.max_speed_ms = 0.0

        ls  = self.scoring.close_lap(self.car_id, raw, top_speed_kmh=top_kmh)
        self._lap_times.append(raw); self.laps_done += 1
        self._cp_touched_this_lap = set()
        self._first_cp_done = False; self._final_cp_done = False
        self.current_lap_cp_hits = []
        if self.laps_done < TOTAL_LAPS:
            self._clear_active_lap()
        ev = dict(type='lap_done', car_id=self.car_id, car_name=self.car_name,
                  lap=self.current_lap, raw_time=raw, elp=ls.elp, time=now)

        if self.laps_done >= TOTAL_LAPS:
            self.is_racing = False; self.race_finished = True
            if PRINT_LAP_EVENTS:
                print(f"🏆 FINISH | {self.car_name} ({self.laps_done} laps)")
            ev['type'] = 'race_finish'
            return ev

        self.current_lap += 1; self._lap_start = now
        self.scoring.open_lap(self.car_id, self.current_lap)
        if PRINT_LAP_EVENTS:
            print(f"🔄 LAP | {self.car_name} Lap {self.current_lap}/{TOTAL_LAPS} "
                  f"raw={raw:.2f}s ELP={ls.elp:.2f}s")
        return ev

    def _check_checkpoints(self, x, y, now):
        n = len(CHECKPOINTS)
        if n == 0:
            return None
        first_idx = 0
        last_idx  = n - 1
        intermediate_total = max(0, n - 2)

        for idx, (cid, x1, y1, x2, y2) in enumerate(CHECKPOINTS):
            seg_dx = x2 - x1
            seg_dy = y2 - y1
            seg_len = math.hypot(seg_dx, seg_dy) or 1.0
            ux, uy = seg_dx / seg_len, seg_dy / seg_len
            nx, ny = -uy, ux

            vx, vy = x - x1, y - y1
            along = vx * ux + vy * uy
            across = vx * nx + vy * ny

            in_width_band = -20.0 <= along <= (seg_len + 20.0)
            in_depth_band = abs(across) <= 40.0
            currently_in = in_width_band and in_depth_band

            if currently_in:
                if not self._in_cp_zones.get(cid, False):
                    self._in_cp_zones[cid] = True
                else:
                    continue
            else:
                self._in_cp_zones[cid] = False
                continue

            if n == 1:
                if self._first_cp_done:
                    continue
                self._first_cp_done = True
                self._final_cp_done = True
                hit_kind = 'first+final'

            elif idx == first_idx:
                if self._first_cp_done:
                    continue
                self._first_cp_done = True
                hit_kind = 'first'

            elif idx == last_idx:
                if not self._first_cp_done or len(self._cp_touched_this_lap) < intermediate_total:
                    continue
                if self._final_cp_done:
                    continue
                self._final_cp_done = True
                hit_kind = 'final'

            else:
                if not self._first_cp_done:
                    continue
                if idx in self._cp_touched_this_lap:
                    continue
                self._cp_touched_this_lap.add(idx)
                hit_kind = 'intermediate'

            self.current_lap_cp_hits.append(idx)
            progress = 1 + len(self._cp_touched_this_lap) + (1 if self._final_cp_done else 0)
            print(f"  ✔ CP{cid} ({hit_kind}) | {self.car_name} @ ({x:.3f},{y:.3f})cm "
                  f"across={across:.1f}cm "
                  f"[{progress}/{n}]")

            # All-time history (sidebar panel)
            if cid not in checkpoint_touch_history:
                checkpoint_touch_history[cid] = []
            if not any(t['car_id'] == self.car_id for t in checkpoint_touch_history[cid]):
                checkpoint_touch_history[cid].append({
                    "car_id": self.car_id, "car_name": self.car_name,
                    "lap": self.current_lap, "time": now,
                })

            # Active-lap tracking (canvas dots — resets per car per lap)
            if cid not in checkpoint_active_lap:
                checkpoint_active_lap[cid] = []
            checkpoint_active_lap[cid] = [
                t for t in checkpoint_active_lap[cid] if t['car_id'] != self.car_id
            ]
            checkpoint_active_lap[cid].append({
                "car_id": self.car_id, "car_name": self.car_name,
            })

            return dict(type='checkpoint', car_id=self.car_id, car_name=self.car_name,
                        cp_index=cid, total=n,
                        cp_touches=checkpoint_touch_history.get(cid, []),
                        cp_active=checkpoint_active_lap.get(cid, []))
        return None
        return None

    def elapsed(self, now):
        return (now - self._lap_start) if self._lap_start else 0.0

    def best_raw(self):
        return min(self._lap_times) if self._lap_times else 0.0

    def _checkpoints_hit_count(self):
        n = len(CHECKPOINTS)
        if n <= 1:
            return 1 if self._first_cp_done else 0
        return (1 if self._first_cp_done else 0) \
             + len(self._cp_touched_this_lap) \
             + (1 if self._final_cp_done else 0)

    def get_info(self, now=None):
        return dict(car_id=self.car_id, car_name=self.car_name,
                    current_lap=self.current_lap, total_laps=TOTAL_LAPS,
                    laps_done=self.laps_done, is_racing=self.is_racing,
                    race_finished=self.race_finished,
                    current_lap_elapsed=self.elapsed(now or time.time()),
                    best_raw=self.best_raw(), lap_times=list(self._lap_times),
                    checkpoints_hit=self._checkpoints_hit_count(), checkpoints_total=len(CHECKPOINTS),
                    cp_hits_this_lap=list(self.current_lap_cp_hits))

    def reset(self):
        self.current_lap = 0; self.laps_done = 0
        self.is_racing = False; self.race_finished = False; self.admin_armed = False
        self._in_sf_zone = False; self._lap_start = None; self._last_cross = 0.0
        self._lap_times.clear(); self._cp_touched_this_lap = set()
        self._first_cp_done = False; self._final_cp_done = False
        self.current_lap_cp_hits = []
        self._in_cp_zones.clear()


# ═══════════════════════════════════════════════════════════════════════
# RACE MANAGER
# ═══════════════════════════════════════════════════════════════════════

class RaceManager:
    def __init__(self, sc):
        self.scoring = sc; self._engines = {}
        self.race_active = False; self.race_start_time = self.race_end_time = None

    def register(self, cid, name):
        self.scoring.register(cid, name)
        self._engines[cid] = LapEngine(cid, name, self.scoring)

    def admin_start(self):
        for e in self._engines.values():
            e.arm()
        print(f"🟢 RACE ARMED – {TOTAL_LAPS} laps")

    def update(self, cid, x, y, speed, now):
        eng = self._engines.get(cid)
        if not eng: return []
        evs = eng.update(x, y, speed, now)
        for ev in evs:
            if ev['type'] == 'race_start' and not self.race_active:
                self.race_active = True; self.race_start_time = now
                print("🏁 RACE IN PROGRESS")
            if ev['type'] == 'race_finish' and all(e.race_finished for e in self._engines.values()):
                self.race_active = False; self.race_end_time = now
                print("🏆 ALL FINISHED")
        return evs

    def get_info(self, cid, now=None):
        e = self._engines.get(cid)
        return e.get_info(now) if e else None

    def get_leaderboard(self):
        return self.scoring.get_leaderboard()

    def reset(self):
        for e in self._engines.values():
            e.reset()
        self.scoring.reset(); self.race_active = False
        self.race_start_time = self.race_end_time = None
        print("🔄 Race reset")


# ═══════════════════════════════════════════════════════════════════════
# COLLISION ENGINE
# ═══════════════════════════════════════════════════════════════════════

def _car_corners(x, y, heading, length=CAR_LENGTH_CM, width=CAR_WIDTH_CM):
    """Return 4 corners of the car rectangle in track-space (cm),
    given tag position (x,y) as the rectangle centre and heading in radians.
    length/width default to the global fallback dims but callers pass the
    car's own configured dimensions when known (see CollisionEngine)."""
    hl = length / 2
    hw = width  / 2
    cos_h, sin_h = math.cos(heading), math.sin(heading)
    # local corners: (±hl, ±hw), rotated by heading
    offsets = [( hl,  hw), ( hl, -hw), (-hl, -hw), (-hl,  hw)]
    return [(x + cos_h*dx - sin_h*dy, y + sin_h*dx + cos_h*dy)
            for dx, dy in offsets]


# Minimum penetration depth (cm) required to register a car-to-car collision.
# Two OBBs must overlap by at least this much on ALL SAT axes.
# Lowered to 1.0cm so small 20x7cm cars trigger on any real contact.
# UWB noise is handled by the cooldown + bounding-circle pre-check.
CAR_COLLISION_MIN_OVERLAP_CM = 1.0


def _obb_penetration(cx1, cy1, h1, cx2, cy2, h2,
                     dims1=CAR_DIMS_DEFAULT, dims2=CAR_DIMS_DEFAULT) -> float:
    """
    Separating Axis Theorem — returns the minimum penetration depth (cm)
    across all 4 SAT axes, or -1.0 if the rectangles are NOT overlapping.

    Positive return value = how deeply the two OBBs are overlapping.
    The caller compares this against CAR_COLLISION_MIN_OVERLAP_CM to decide
    whether the overlap is deep enough to count as a real collision.

    Using penetration depth instead of a binary True/False means:
      - UWB position noise (±5cm) causing phantom 2-3cm overlaps → ignored
      - Only meaningful physical contact (cars actually into each other) fires
      - No dependency on exact sensor_offset calibration for collision tuning
    """
    def axes(h):
        return [(math.cos(h), math.sin(h)), (-math.sin(h), math.cos(h))]

    def project(corners, ax):
        dots = [ax[0]*c[0] + ax[1]*c[1] for c in corners]
        return min(dots), max(dots)

    c1 = _car_corners(cx1, cy1, h1, dims1[0], dims1[1])
    c2 = _car_corners(cx2, cy2, h2, dims2[0], dims2[1])

    min_overlap = float('inf')
    for ax in axes(h1) + axes(h2):
        lo1, hi1 = project(c1, ax)
        lo2, hi2 = project(c2, ax)
        # Overlap on this axis
        overlap = min(hi1, hi2) - max(lo1, lo2)
        if overlap <= 0:
            return -1.0          # separating axis found — no collision at all
        min_overlap = min(min_overlap, overlap)

    return min_overlap           # minimum penetration depth across all axes


class CollisionEngine:
    def __init__(self, sc, trk):
        self.scoring = sc; self.track = trk
        self._names = {}; self._pos = {}; self._speeds = {}
        self._laps = {}; self._racing = {}
        self._car_cd        = {}   # frozenset(a,b) → timestamp of last collision
        self._wall_cd       = {}   # cid -> timestamp of last wall hit
        self._car_separated = {}   # frozenset(a,b) → True once cars have moved apart
        self._heading = {}   # last known heading per car (radians)
        self._dims = {}      # cid -> (length_cm, width_cm), per-car collision size
        self._reversing = {} # cid -> bool, True while driving backward
        self.events = []; self.anomalies = []

    def register(self, cid, name): self._names[cid] = name
    def set_track(self, trk): self.track = trk

    def get_car_dims(self, cid):
        return self._dims.get(cid, CAR_DIMS_DEFAULT)

    def set_car_dims(self, dims_map):
        """Update per-car collision dimensions.
        dims_map: {cid: (length_cm, width_cm)} or {cid: {"length":.., "width":..}},
        cid keys may be int or str. Values <= 0 or missing fall back to the
        global default so a bad/partial entry never zeroes out a car's size."""
        for k, v in (dims_map or {}).items():
            try:
                cid = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, dict):
                length = v.get('length'); width = v.get('width')
            elif isinstance(v, (list, tuple)) and len(v) >= 2:
                length, width = v[0], v[1]
            else:
                continue
            try:
                length = float(length) if length else CAR_DIMS_DEFAULT[0]
                width  = float(width)  if width  else CAR_DIMS_DEFAULT[1]
            except (TypeError, ValueError):
                length, width = CAR_DIMS_DEFAULT
            if length <= 0: length = CAR_DIMS_DEFAULT[0]
            if width  <= 0: width  = CAR_DIMS_DEFAULT[1]
            self._dims[cid] = (length, width)
        if dims_map:
            print(f"[DIMS] car_dims = { {c: self._dims[c] for c in self._dims} }")

    def is_reversing(self, cid):
        return self._reversing.get(cid, False)

    def update(self, cars, now):
        evts = []
        for cid, d in cars.items():
            px, py = d['x'], d['y']
            prev = self._pos.get(cid)   # position before this update, used below too
            # Use IMU heading if available (more accurate than position delta)
            imu = imu_store.get(cid)
            if imu and abs(imu.get('gz', 0)) > IMU_GYRO_DEADBAND:
                self._heading[cid] = math.radians(imu['heading'])
            else:
                if prev:
                    dx, dy = px - prev[0], py - prev[1]
                    if math.hypot(dx, dy) > 0.3:
                        self._heading[cid] = math.atan2(dy, dx)

            # ── Forward/backward detection ──────────────────────────────
            # Facing direction = gyro-derived heading above. Actual movement
            # direction = position delta. If they point opposite ways while
            # the car has real speed, the car is reversing. Stale/near-zero
            # movement frames keep the last known reversing state instead of
            # resetting it, so a single noisy frame can't flicker the flag.
            spd = d.get('speed', 0.0)
            if prev and spd > REVERSE_MIN_SPEED_CMS:
                dx, dy = px - prev[0], py - prev[1]
                if math.hypot(dx, dy) > 0.3:
                    move_dir = math.atan2(dy, dx)
                    facing = self._heading.get(cid, move_dir)
                    diff = math.degrees(abs(math.atan2(
                        math.sin(move_dir - facing), math.cos(move_dir - facing))))
                    self._reversing[cid] = diff > REVERSE_ANGLE_THR_DEG
            elif spd <= REVERSE_MIN_SPEED_CMS:
                self._reversing[cid] = False   # stopped/slow — not reversing

            self._pos[cid] = (px, py, now)
            self._speeds[cid] = spd
            self._laps[cid] = d.get('lap', 0)
            self._racing[cid] = d.get('racing', False)
            spd = self._speeds[cid]
            if spd > MAX_PLAUSIBLE_SPEED_M_S:
                self._anomaly(cid, spd, now)

        racing = [c for c, d in cars.items() if d.get('racing', False)]
        for i in range(len(racing)):
            for j in range(i+1, len(racing)):
                e = self._car(racing[i], racing[j], now)
                if e: evts.append(e)
        for cid, d in cars.items():
            if not d.get('racing', False): continue
            e = self._wall(cid, d['x'], d['y'], d.get('lap', 0), now)
            if e: evts.append(e)
        self.events.extend(evts)
        return evts

    def _car(self, a, b, now):
        pa = self._pos.get(a); pb = self._pos.get(b)
        if not pa or not pb: return None
        dims_a = self._dims.get(a, CAR_DIMS_DEFAULT); dims_b = self._dims.get(b, CAR_DIMS_DEFAULT)
        dist = math.hypot(pa[0]-pb[0], pa[1]-pb[1])
        # Bounding-circle pre-check: half-diagonal of each car's bounding box.
        # This is the tightest possible pre-reject — if centres are farther apart
        # than the sum of half-diagonals the OBBs cannot possibly be touching.
        # For 20x7 cars: half-diag = sqrt(10²+3.5²)/2 ≈ 10.6cm, sum ≈ 21cm.
        rad_a = math.hypot(dims_a[0], dims_a[1]) / 2
        rad_b = math.hypot(dims_b[0], dims_b[1]) / 2
        if dist > rad_a + rad_b + 5:   # +5cm generous fudge for UWB noise
            return None
        key = frozenset([a, b])

        # ── SEPARATION + COOLDOWN GATE ────────────────────────────────
        # Two conditions BOTH must be true before a new collision fires:
        #   1. At least CAR_COLLISION_COOLDOWN seconds since last collision
        #   2. Cars must have physically separated (not overlapping) at least
        #      once since the last collision — prevents rapid-fire hits while
        #      two cars stay in contact at the same point.
        last_hit = self._car_cd.get(key, 0)
        cooldown_ok   = (now - last_hit) >= CAR_COLLISION_COOLDOWN
        separated_ok  = self._car_separated.get(key, True)  # True = never collided yet

        # Full OBB penetration test via Separating Axis Theorem.
        ha = self._heading.get(a, 0); hb = self._heading.get(b, 0)
        penetration = _obb_penetration(pa[0], pa[1], ha, pb[0], pb[1], hb, dims_a, dims_b)
        # Radius-based fallback: if heading is unknown (both zero) the OBB may
        # produce false negatives.  If centre-to-centre <= sum of half-diagonals
        # treat it as a confirmed contact regardless of the OBB result.
        currently_overlapping = penetration >= CAR_COLLISION_MIN_OVERLAP_CM
        if not currently_overlapping:
            if dist <= rad_a + rad_b:
                penetration = (rad_a + rad_b) - dist
                currently_overlapping = penetration >= CAR_COLLISION_MIN_OVERLAP_CM
            else:
                currently_overlapping = False

        if not currently_overlapping:
            # Cars are apart — mark this pair as separated so the next
            # overlap after cooldown can fire a new collision.
            if key in self._car_separated:
                self._car_separated[key] = True
            return None

        # Cars ARE overlapping — check if we should fire a collision event
        if not (cooldown_ok and separated_ok):
            # Still in cooldown OR cars never separated — suppress
            return None

        # Fire collision — record timestamp and require separation before next
        self._car_cd[key]        = now
        self._car_separated[key] = False   # must separate before next hit

        # ── Aggressor determination ─────────────────────────────────────
        # A reversing car is ALWAYS the aggressor, regardless of speed, and
        # only that car takes the penalty. This check happens before — and
        # overrides — the normal speed-based forward-collision logic, which
        # is otherwise left completely unchanged.
        rev_a = self._reversing.get(a, False); rev_b = self._reversing.get(b, False)
        if rev_a and not rev_b:
            atk, vic = a, b
        elif rev_b and not rev_a:
            atk, vic = b, a
        else:
            # Existing forward-collision logic (unchanged): also used as the
            # fallback when neither car is reversing, or both are.
            sa = self._speeds.get(a, 0); sb = self._speeds.get(b, 0)
            atk, vic = ((a, b) if abs(sa-sb) >= SPEED_DIFF_THRESHOLD and sa >= sb
                        else ((b, a) if abs(sa-sb) >= SPEED_DIFF_THRESHOLD else (a, b)))

        self.scoring.car_collision(atk, vic)
        an = self._names.get(atk, f"Car{atk}"); vn = self._names.get(vic, f"Car{vic}")
        if PRINT_COLLISION_EVENTS:
            tag = " [REVERSE]" if self._reversing.get(atk, False) else ""
            print(f"💥 CAR | {an}→{vn} dist={dist:.1f}cm overlap={penetration:.1f}cm{tag}  "
                  f"atk+{CAR_COLLISION_ATTACKER_PENALTY}s / vic-{CAR_COLLISION_VICTIM_BONUS}s")
        return dict(type='car', attacker=atk, victim=vic,
                    attacker_name=an, victim_name=vn, dist=round(dist, 3),
                    overlap_cm=round(penetration, 1),
                    severity='heavy' if penetration > 15 else 'light',
                    lap=self._laps.get(atk, 0), time=now)

    def _wall(self, cid, x, y, lap, now):
        if not self.track or not self.track.has_width(): return None
        if now - self._wall_cd.get(cid, 0) < WALL_COLLISION_COOLDOWN: return None
        heading = self._heading.get(cid, 0)
        dims = self._dims.get(cid, CAR_DIMS_DEFAULT)
        corners = _car_corners(x, y, heading, dims[0], dims[1])
        # Check if ANY corner of the car rectangle is outside the track boundary
        outer_pts = self.track.get_outer_points()
        inner_pts = self.track.get_inner_points()
        wall = None
        for cx, cy in corners:
            od = dist_to_boundary(cx, cy, outer_pts)
            id_ = dist_to_boundary(cx, cy, inner_pts)
            if od <= WALL_TOLERANCE_M:
                wall = 'outer'; break
            if id_ <= WALL_TOLERANCE_M:
                wall = 'inner'; break
        if not wall: return None
        self._wall_cd[cid] = now
        self.scoring.wall_hit(cid)
        name = self._names.get(cid, f"Car{cid}")
        if PRINT_WALL_EVENTS:
            print(f"🚧 WALL | {name} {wall} Lap{lap}  +{WALL_HIT_PENALTY}s")
        return dict(type='wall', car_id=cid, car_name=name, wall=wall, lap=lap, time=now)

    def _anomaly(self, cid, spd, now):
        n = self._names.get(cid, f"Car{cid}")
        self.anomalies.append(dict(car_id=cid, name=n, speed=spd, time=now))
        if PRINT_ANOMALIES:
            print(f"⚠️ ANOMALY | {n} speed={spd:.2f}cm/s ({spd*0.036:.1f}km/h)")

    def wall_hits(self, cid):
        return [e for e in self.events if e['type']=='wall' and e['car_id']==cid]

    def car_events(self, cid):
        return [e for e in self.events if e['type']=='car' and
                (e['attacker']==cid or e['victim']==cid)]

    def reset(self):
        self.events.clear(); self.anomalies.clear()
        self._car_cd.clear(); self._wall_cd.clear(); self._car_separated.clear()
        print("✓ Collision reset")


# ═══════════════════════════════════════════════════════════════════════
# GLOBAL STATE
# ═══════════════════════════════════════════════════════════════════════
tags     = {i: TagState(i) for i in range(TAG_COUNT)}
scoring  = ScoringEngine()
race_mgr = RaceManager(scoring)
track    = create_oval_track()
col_eng  = CollisionEngine(scoring, track)

for tid, tag in tags.items():
    race_mgr.register(tid, tag.name)
    col_eng.register(tid, tag.name)

connected_clients = set()
event_loop        = None
running           = True
race_armed        = False
draw_mode         = False   # when True, ZUPT freeze is bypassed system-wide so the
                             # live (Kalman-filtered, non-frozen) position is always
                             # shown — used while walking the tag around to chalk-mark
                             # the track, so a bad freeze-lock can't trap you on a
                             # wrong point. Toggle back off for normal racing.

stats = {'udp_total':0,'udp_valid':0,'udp_invalid':0,'ws_sent':0,'ws_clients':0,
         'tags_seen':set(),'start':datetime.now()}


# ═══════════════════════════════════════════════════════════════════════
# RACE UPDATE HELPERS
# ═══════════════════════════════════════════════════════════════════════

def process_race_update(tid, now):
    tag = tags.get(tid)
    if not tag or not tag.is_active(): return []
    evts = []
    evs = race_mgr.update(tid, tag.x, tag.y, tag.speed_ms, now)
    if evs: evts.extend(evs)
    cars = {}
    for t_id, t in tags.items():
        if t.is_active():
            li = race_mgr.get_info(t_id, now)
            cars[t_id] = dict(x=t.x, y=t.y, speed=t.speed_ms,
                               lap=li['current_lap'] if li else 0,
                               racing=li['is_racing'] if li else False)
    if cars: evts.extend(col_eng.update(cars, now))
    return evts


def build_state(now):
    cars = []
    for tid, tag in tags.items():
        if not tag.is_active(): continue
        li = race_mgr.get_info(tid, now); sc = scoring.get_car_summary(tid)
        cars.append(dict(
            tag_id=tid, name=tag.name,
            x=round(tag.x, 4), y=round(tag.y, 4),
            speed=round(tag.speed_display(), 2), speed_unit=SPEED_DISPLAY_UNIT,
            speed_ms=round(tag.speed_ms, 3),
            quality=tag.quality, anchor_count=tag.anchor_count,
            last_ranges=tag.last_ranges,
            trail=[(round(h[0],4), round(h[1],4)) for h in tag.history],
            lap_info=li,
            scoring=dict(best_elp=sc['best_elp'] if sc['best_elp']<float('inf') else None,
                         laps_done=sc['laps_done'], qualifies=sc['qualifies'],
                         history=sc['history']),
            wall_hits=len(col_eng.wall_hits(tid)),
            car_collisions=len(col_eng.car_events(tid)),
            pkt_accepted=tag.pkt_accepted, pkt_rejected=tag.pkt_rejected))
    return json.dumps(dict(
        type="state_update", timestamp=now,
        race_active=race_mgr.race_active, race_armed=race_armed,
        draw_mode=draw_mode,
        total_laps=TOTAL_LAPS, group_id=current_group_id,
        race_config=dict(wall_hit_penalty=WALL_HIT_PENALTY,
                         attacker_penalty=CAR_COLLISION_ATTACKER_PENALTY,
                         victim_bonus=CAR_COLLISION_VICTIM_BONUS),
        track=current_track.to_dict(),
        track_glb_url=current_track_glb_url,
        track_name=current_track_name,
        cars=cars, leaderboard=race_mgr.get_leaderboard(),
        feed=scoring.get_feed(10),
        checkpoint_touches=_serialize_cp_touches(), cp_active_lap=_serialize_cp_active()))


def _serialize_cp_touches() -> dict:
    result = {}
    for cp_id, touches in checkpoint_touch_history.items():
        result[str(cp_id)] = [
            {"car_id": t["car_id"], "car_name": t["car_name"], "lap": t["lap"]}
            for t in touches
        ]
    return result


def _serialize_cp_active() -> dict:
    """Per-lap active touches: only cars that touched this CP this lap.
    Resets per car when their lap completes. Used by canvas dot coloring."""
    result = {}
    for cp_id, touches in checkpoint_active_lap.items():
        if touches:
            result[str(cp_id)] = [
                {"car_id": t["car_id"], "car_name": t["car_name"]}
                for t in touches
            ]
    return result


# ═══════════════════════════════════════════════════════════════════════
# UDP RECEIVER  — AT+RANGE parser with full three-layer filtering
# ═══════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════
# IMU UDP LISTENER  — T0,IMU,heading,gz,ax,ay,az,gx,gy,ts
# ═══════════════════════════════════════════════════════════════════════

def imu_listener():
    """
    Receives IMU UDP packets from the tag on port 4211.
    Format: T0,IMU,293.54,0.0903,16.856,7.353,7.377,0.0314,-0.0887,105585
    Fields: T{id},IMU,heading_deg,gz,ax,ay,az,gx,gy,timestamp_ms
    Writes to imu_store[tag_id] — dict assignment is GIL-safe in CPython.
    """
    global running
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('', IMU_UDP_PORT))
    sock.settimeout(0.1)
    print(f"[IMU] Listening on port {IMU_UDP_PORT}")
    while running:
        try:
            data, _ = sock.recvfrom(512)
            line    = data.decode('utf-8', errors='ignore').strip()
            parts   = line.split(',')
            if len(parts) < 10 or parts[1] != 'IMU':
                continue
            tid = int(parts[0][1:])   # 'T0' → 0
            imu_store[tid] = {
                'heading': float(parts[2]),
                'gz':      float(parts[3]),
                'ax':      float(parts[4]),
                'ay':      float(parts[5]),
                'az':      float(parts[6]),
                'gx':      float(parts[7]),
                'gy':      float(parts[8]),
                'ts':      int(parts[9]),
            }
            # Update tag heading immediately (doesn't wait for UWB packet)
            if tid in tags:
                tags[tid].heading = float(parts[2])
        except socket.timeout:
            continue
        except Exception as e:
            if running:
                print(f"[IMU] Error: {e}")
    sock.close()
    print("[IMU] Stopped")


def udp_receiver():
    global running
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('', UDP_PORT))
    sock.settimeout(0.1)
    print(f"[UDP] Listening on port {UDP_PORT}")
    print(f"[UDP] Filtering: L1 jump>{JUMP_THRESHOLD_CM}cm | L2 median(w={MEDIAN_WINDOW}) | L3 Kalman(R={KALMAN_R},Q={KALMAN_Q})")
    while running:
        try:
            data, addr = sock.recvfrom(2048)
            try:
                sock.sendto(data, ('192.168.29.27', UDP_PORT))
                # print(f"[FWD] Forwarded {len(data)}B to 192.168.29.27:{UDP_PORT}")  # uncomment to debug
            except Exception as fwd_err:
                if stats['udp_total'] % 50 == 1:
                    print(f"[FWD] Forward to 192.168.29.27:{UDP_PORT} failed: {fwd_err}")
            stats['udp_total'] += 1
            # ── Parse AT+RANGE format ──────────────────────────────────
            try:
                tid, ranges_m, ancid = parse_at_range(data)
            except ValueError as e:
                stats['udp_invalid'] += 1
                if stats['udp_total'] % 50 == 1:
                    print(f"[UDP] Parse fail from {addr}: {e}")
                continue
            if tid not in tags:
                stats['udp_invalid'] += 1
                continue
            # Reorder by ancid so index matches ANCHOR_POSITIONS
            raw_ranges = reorder_by_ancid(ranges_m, ancid, ANCHOR_COUNT)
            now = time.time()
            tag = tags[tid]; tag.pkt_total += 1
            # ── LAYER 1 + 2: filter per-anchor ranges ─────────────────
            filtered_ranges = tag._filter.filter_ranges(raw_ranges)
            # ── Trilaterate on filtered ranges ─────────────────────────
            pos, quality, anc_count = Positioning.calculate(filtered_ranges, ANCHOR_POSITIONS)
            if pos is None:
                tag.pkt_rejected += 1; stats['udp_invalid'] += 1
                continue
            # ── LAYER 3: Kalman on (x, y) ─────────────────────────────
            rx, ry = tag._filter.filter_position(pos[0], pos[1], now)

            # ── CLAMP POSITION TO ANCHOR BOUNDING BOX ─────────────────
            # rx = max(0.0, min(rx, 655.0))
            # ry = max(0.0, min(ry, 920.0))

            # ── LAYER 4: ZUPT — freeze when stationary ─────────────────
            # Kalman speed in cm/s for fallback detection
            kalman_speed = tag.speed_ms   # last known speed
            imu          = imu_store.get(tid)

            if draw_mode:
                # DRAW MODE: never freeze. Keep the gate's anchor point
                # updated so it doesn't fire a stale freeze the moment
                # draw mode is switched back off, but always report the
                # live filtered position — this is what lets you nudge
                # the tag to correct a bad reading while marking chalk
                # points, instead of being locked onto a frozen value.
                tag._gate.freeze(rx, ry)
                is_frozen = False
            else:
                is_frozen = tag._gate.update(imu, kalman_speed)

            if is_frozen:
                # Store freeze position on first freeze frame
                if not tag._gate.frozen_x and not tag._gate.frozen_y:
                    tag._gate.freeze(rx, ry)
                # Zero Kalman velocity so no burst on restart
                tag._filter._kf.x[2, 0] = 0.0
                tag._filter._kf.x[3, 0] = 0.0
                rx, ry = tag._gate.frozen_x, tag._gate.frozen_y
                is_static = True
            else:
                # Update freeze anchor to current position while moving
                # (ready for next freeze event)
                tag._gate.freeze(rx, ry)
                is_static = False

            tag.update_position(rx, ry, quality, anc_count, now)
            # Store filtered ranges for display (raw would be misleading)
            tag.last_ranges = [round(r, 1) for r in filtered_ranges]
            stats['udp_valid'] += 1; stats['tags_seen'].add(tid)
            print(f"[UWB] Tag{tid}  pos=({rx:.1f},{ry:.1f})cm  "
                  f"raw=[{','.join(f'{r:.0f}' for r in raw_ranges)}]  "
                  f"flt=[{','.join(f'{r:.0f}' for r in filtered_ranges)}]  "
                  f"{quality}  {tag.speed_display():.1f}{SPEED_DISPLAY_UNIT}  "
                  f"L1rej={tag._filter.l1_rejects}")
            game_evts = process_race_update(tid, now)
            if connected_clients and event_loop:
                li = race_mgr.get_info(tid, now)
                open_lap = scoring._open.get(tid)
                imu = imu_store.get(tid)
                msg = json.dumps(dict(
                    type="tag_position", tag_id=tid,
                    x=round(rx, 4), y=round(ry, 4),
                    heading=round(tag.heading, 2),
                    is_static=is_static, draw_mode=draw_mode,
                    range=tag.last_ranges,
                    speed=round(0.0 if is_static else tag.speed_display(), 2),
                    speed_ms=round(0.0 if is_static else tag.speed_ms, 3),
                    speed_unit=SPEED_DISPLAY_UNIT,
                    quality=quality, anchor_count=anc_count,
                    timestamp=now, game_events=game_evts,
                    wall_hits=len(col_eng.wall_hits(tid)),
                    car_collisions=len(col_eng.car_events(tid)),
                    current_penalty=round(open_lap._pen,2) if open_lap else 0.0,
                    current_bonus=round(open_lap._bon,2) if open_lap else 0.0,
                    lap_info=li,
                    imu=dict(
                        gz=round(imu.get('gz', 0.0), 4),
                        ax=round(imu.get('ax', 0.0), 3),
                        ay=round(imu.get('ay', 0.0), 3),
                        heading=round(imu.get('heading', 0.0), 2),
                        static=is_static,
                    ) if imu else None,
                    checkpoint_touches=_serialize_cp_touches(), cp_active_lap=_serialize_cp_active()))
                asyncio.run_coroutine_threadsafe(broadcast(msg), event_loop)
            if game_evts:
                asyncio.run_coroutine_threadsafe(broadcast(build_state(now)), event_loop)
        except socket.timeout:
            continue
        except Exception as e:
            if running:
                print(f"[UDP] Error: {e}")
    sock.close()
    print("[UDP] Stopped")

# ═══════════════════════════════════════════════════════════════════════
# WEBSOCKET
# ═══════════════════════════════════════════════════════════════════════

async def broadcast(msg):
    if not connected_clients: return
    stats['ws_sent'] += 1; dead = set()
    for c in connected_clients:
        try: await c.send(msg)
        except: dead.add(c)
    connected_clients.difference_update(dead)


async def handle_client(ws):
    global race_armed, TOTAL_LAPS, tag_to_gp, current_group_id, current_track, track, draw_mode, current_track_glb_url, current_track_name
    cid = f"{ws.remote_address[0]}:{ws.remote_address[1]}"
    print(f"[WS] Connected: {cid}")
    connected_clients.add(ws); stats['ws_clients'] += 1

    try:
        now = time.time()
        await ws.send(json.dumps(dict(
            type="connection", status="connected",
            message="UWB Racing — AT+RANGE format, centimetres, 3-layer filter active",
            timestamp=now,
            server_info=dict(
                udp_port=UDP_PORT, ws_port=WS_PORT,
                anchor_count=ANCHOR_COUNT, tag_count=TAG_COUNT,
                total_laps=TOTAL_LAPS,
                units='centimetres',
                filter=dict(
                    l1_jump_threshold_cm=JUMP_THRESHOLD_CM,
                    l2_median_window=MEDIAN_WINDOW,
                    l3_kalman_R=KALMAN_R,
                    l3_kalman_Q=KALMAN_Q,
                ),
                uptime_seconds=(datetime.now()-stats['start']).total_seconds()),
            draw_mode=draw_mode,
            anchors={str(k):{"x":v[0],"y":v[1]} for k,v in ANCHOR_POSITIONS.items()},
            track=current_track.to_dict(),
            track_glb_url=current_track_glb_url,
            track_name=current_track_name,
            stats=dict(packets_received=stats['udp_valid'],
                       tags_seen=sorted(list(stats['tags_seen']))))))
        await ws.send(build_state(now))

        async for message in ws:
            try:
                d = json.loads(message); mt = d.get('type')

                if mt == 'ping':
                    await ws.send(json.dumps({"type":"pong","timestamp":time.time()}))

                elif mt == 'load_track':
                    new_glb = (d.get('track_glb_url') or d.get('track_url') or '').strip()
                    new_name = (d.get('track_name') or '').strip()
                    if new_glb:
                        current_track_glb_url = new_glb
                        current_track_name = new_name
                        print(f"[TRACK-3D] Broadcasting track_changed: {current_track_name or current_track_glb_url}")
                        await broadcast(json.dumps(dict(
                            type="track_changed",
                            track_glb_url=current_track_glb_url,
                            track_name=current_track_name,
                            tournament_id=d.get('tournament_id'),
                            timestamp=time.time())))

                elif mt == 'admin_start':
                    apply_race_config(d.get('race_config', {}), d.get('total_laps'))

                    nm = d.get('tag_map', {})
                    if nm:
                        tag_to_gp = {}
                        for k, v in nm.items():
                            tag_to_gp[int(k)] = int(v)
                            tag_to_gp[str(k)] = int(v)
                        print(f"[MAP] tag_to_gp = {tag_to_gp}")
                    current_group_id      = d.get('group_id')
                    current_tournament_id = d.get('tournament_id')

                    car_dims = d.get('car_dims', {})
                    if car_dims:
                        col_eng.set_car_dims(car_dims)

                    track_csv = d.get('track_csv', '')
                    if d.get('track_glb_url'):
                        current_track_glb_url = d.get('track_glb_url', '').strip()
                        current_track_name = (d.get('track_name') or '').strip()
                        print(f"[TRACK-3D] Armed with GLB: {current_track_name or current_track_glb_url}")
                    if track_csv:
                        td = parse_track_csv(track_csv)
                        if td.is_loaded():
                            current_track = td
                            track = create_track_from_data(td)
                            col_eng.set_track(track)
                            apply_track_data(td)
                            print(f"[TRACK] ✓ center={len(td.center)} inner={len(td.inner)} "
                                  f"outer={len(td.outer)} cp={len(td.checkpoints)}")
                        else:
                            print("[TRACK] CSV parsed but no CENTER points — using defaults")
                    else:
                        print("[TRACK] No track_csv — using current/default track")

                    checkpoint_touch_history.clear(); checkpoint_active_lap.clear()
                    race_mgr.reset(); race_mgr.admin_start(); race_armed = True

                    await broadcast(json.dumps(dict(
                        type="admin_event", event="race_armed",
                        message=f"Race armed – {TOTAL_LAPS} laps",
                        total_laps=TOTAL_LAPS, group_id=current_group_id,
                        track=current_track.to_dict(),
                        race_config=dict(wall_hit_penalty=WALL_HIT_PENALTY,
                                         attacker_penalty=CAR_COLLISION_ATTACKER_PENALTY,
                                         victim_bonus=CAR_COLLISION_VICTIM_BONUS),
                        timestamp=time.time())))
                    await broadcast(build_state(time.time()))
                    print(f"[CMD] Start  group={current_group_id}  laps={TOTAL_LAPS}  "
                          f"wall={WALL_HIT_PENALTY}s  atk={CAR_COLLISION_ATTACKER_PENALTY}s  "
                          f"vic_bonus={CAR_COLLISION_VICTIM_BONUS}s")

                elif mt == 'set_draw_mode':
                    draw_mode = bool(d.get('enabled', False))
                    # Clear every tag's freeze state so toggling never leaves
                    # a stale lock behind in either direction.
                    for t in tags.values():
                        t._gate.reset()
                    await broadcast(json.dumps(dict(
                        type="admin_event", event="draw_mode",
                        draw_mode=draw_mode,
                        message=f"Draw mode {'ON — ZUPT freeze disabled' if draw_mode else 'OFF — normal ZUPT active'}",
                        timestamp=time.time())))
                    print(f"[CMD] Draw mode = {draw_mode}")

                elif mt == 'update_car_dims':
                    # Live per-car length/width update (e.g. edited from a
                    # player's tag row) — takes effect immediately without
                    # needing a full admin_start/race restart.
                    col_eng.set_car_dims(d.get('dims', {}))

                elif mt == 'reset':
                    race_mgr.reset(); col_eng.reset(); race_armed = False
                    tag_to_gp = {}; current_group_id = None; current_tournament_id = None
                    checkpoint_touch_history.clear(); checkpoint_active_lap.clear()
                    for t in tags.values(): t.reset()
                    reset_race_config()
                    await broadcast(json.dumps(dict(type="admin_event", event="race_reset",
                        message="Race reset", timestamp=time.time())))
                    await broadcast(build_state(time.time()))
                    print("[CMD] Reset")

                elif mt == 'get_stats':
                    uptime = (datetime.now()-stats['start']).total_seconds()
                    ts = {t_id: dict(
                              total=t.pkt_total, accepted=t.pkt_accepted,
                              rejected=t.pkt_rejected,
                              accept_pct=round(t.pkt_accepted/t.pkt_total*100,1),
                              last_ranges=t.last_ranges,
                              filter=dict(
                                  l1_rejects=t._filter.l1_rejects,
                                  l2_smoothed=t._filter.l2_smoothed,
                                  l3_updates=t._filter.l3_updates,
                              ))
                          for t_id, t in tags.items() if t.pkt_total > 0}
                    await ws.send(json.dumps(dict(
                        type="stats", udp_total=stats['udp_total'],
                        udp_valid=stats['udp_valid'], udp_invalid=stats['udp_invalid'],
                        ws_sent=stats['ws_sent'], ws_clients=len(connected_clients),
                        tags_seen=sorted(list(stats['tags_seen'])), tag_stats=ts,
                        uptime_seconds=uptime, total_laps=TOTAL_LAPS,
                        group_id=current_group_id, tag_to_gp=tag_to_gp,
                        race_config=dict(wall_hit_penalty=WALL_HIT_PENALTY,
                                         attacker_penalty=CAR_COLLISION_ATTACKER_PENALTY,
                                         victim_bonus=CAR_COLLISION_VICTIM_BONUS),
                        leaderboard=race_mgr.get_leaderboard(),
                        feed=scoring.get_feed(20), timestamp=time.time())))

                elif mt == 'get_state':
                    await ws.send(build_state(time.time()))

                else:
                    print(f"[WS] Unknown cmd '{mt}' from {cid}")

            except json.JSONDecodeError:
                print(f"[WS] Bad JSON from {cid}")
            except Exception as e:
                print(f"[WS] Handler error: {e}")

    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        print(f"[WS] Client error: {e}")
    finally:
        connected_clients.discard(ws)
        print(f"[WS] Disconnected: {cid} | active={len(connected_clients)}")


async def stats_reporter():
    while running:
        await asyncio.sleep(60)
        if not running: break
        up = (datetime.now()-stats['start']).total_seconds()
        tot = stats['udp_total']; val = stats['udp_valid']
        print(f"\n{'═'*60}\nSTATS  uptime={up:.0f}s  "
              f"UDP {val}/{tot} ({val/tot*100 if tot else 0:.0f}%)")
        for tid, t in tags.items():
            if t.pkt_total > 0:
                print(f"  Tag{tid}: {t.pkt_accepted}/{t.pkt_total} "
                      f"({t.pkt_accepted/t.pkt_total*100:.0f}%)  "
                      f"L1rej={t._filter.l1_rejects}  "
                      f"L3upd={t._filter.l3_updates}")
        for i, r in enumerate(race_mgr.get_leaderboard()):
            elp = f"{r['best_elp']:.2f}s" if r['best_elp'] < float('inf') else "—"
            print(f"  {i+1}. {r['car_name']:<8} ELP={elp} Laps={r['laps_done']}")
        print(f"{'═'*60}\n")


async def main():
    global event_loop, running
    event_loop = asyncio.get_event_loop()

    ax = [v[0] for v in ANCHOR_POSITIONS.values()]
    ay = [v[1] for v in ANCHOR_POSITIONS.values()]

    print(f"\n{'═'*60}")
    print(f"  UWB RACING — AT+RANGE parser  |  all units: CENTIMETRES")
    print(f"  UDP={UDP_PORT}  IMU={IMU_UDP_PORT}  WS={WS_PORT}")
    print(f"  Anchors: {dict(ANCHOR_POSITIONS)}")
    print(f"  Field: {max(ax)-min(ax):.2f}cm × {max(ay)-min(ay):.2f}cm")
    print(f"  Filtering pipeline:")
    print(f"    L1 spike rejection  : jump_threshold={JUMP_THRESHOLD_CM}cm")
    print(f"    L2 rolling median   : window={MEDIAN_WINDOW} packets/anchor")
    print(f"    L3 Kalman (x,y)     : R={KALMAN_R}  Q={KALMAN_Q}  dt={KALMAN_DT}s")
    print(f"{'═'*60}\n")

    threading.Thread(target=udp_receiver, daemon=True, name="UDP").start()
    threading.Thread(target=imu_listener, daemon=True, name="IMU").start()
    asyncio.create_task(stats_reporter())
    try:
        async with websockets.serve(handle_client, WS_BIND_HOST, WS_PORT):
            print(f"[WS] ws://{BRIDGE_LAN_IP}:{WS_PORT}/  (listening on {WS_BIND_HOST}:{WS_PORT})\n✓ READY\n")
            await asyncio.Future()
    except OSError as e:
        print(f"✗ Port error: {e}"); running = False


def signal_handler(sig, frame):
    global running; running = False
    up = (datetime.now()-stats['start']).total_seconds()
    tot = stats['udp_total']; val = stats['udp_valid']
    print(f"\n{'═'*60}\nSHUTDOWN  uptime={up:.0f}s"
          + (f"  UDP {val}/{tot} ({val/tot*100:.0f}%)" if tot else ""))
    for i, r in enumerate(race_mgr.get_leaderboard()):
        elp = f"{r['best_elp']:.2f}s" if r['best_elp'] < float('inf') else "—"
        print(f"  {i+1}. {r['car_name']}  ELP={elp}  Laps={r['laps_done']}")
    print(f"{'═'*60}\n")
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        signal_handler(None, None)
    except Exception as e:
        print(f"\n✗ FATAL: {e}")
        import traceback; traceback.print_exc()
#!/usr/bin/env python3
"""
Live radar + IMU terminal monitor for threshold calibration.
Subscribes to MQTT topics published by the running lantern service.

Run on the Pi while holding / setting down the device:
    python3 tools/live_sensors.py

Press Ctrl-C or q to exit.

Key controls (while running):
  g / G   gyro set-down threshold   -10 / +10
  h / H   gyro held threshold       -10 / +10
  a / A   accel net-motion threshold  -1 /  +1  (in same raw units as accel)
  n / N   radar near threshold        -5 /  +5 cm
  f / F   radar far threshold         -5 /  +5 cm
  q       quit

Acceleration note:
  The accelerometer always reads ~1g (gravity) when stationary, regardless of
  orientation.  "Net motion" = deviation of |accel| from baseline gravity.
  This catches linear jostling that a still gyro misses and is
  orientation-independent, unlike looking at a single axis.

Override starting thresholds:
    python3 tools/live_sensors.py --gyro-setdown 150 --accel-motion 500
"""
import argparse, json, math, select, sys, termios, time, threading, tty
from collections import deque

# ── configurable thresholds ────────────────────────────────────────────────
GYRO_SET_DOWN  = 200    # gyro magnitude below this -> likely set down
GYRO_HELD      = 500    # gyro magnitude above this -> clearly held / handling
ACCEL_MOTION   = 300    # |accel| deviation from gravity baseline -> moving
RADAR_NEAR     = 40     # cm below -> probably held against body
RADAR_FAR      = 80     # cm above -> probably set on table / away

HISTORY_S  = 30
BAR_WIDTH  = 60
# ──────────────────────────────────────────────────────────────────────────

SPARK = " ▁▂▃▄▅▆▇█"
RESET = "\033[0m"
BOLD  = "\033[1m"
CLEAR = "\033[2J\033[H"

_lock         = threading.Lock()
_g_hist       = deque(maxlen=HISTORY_S * 50)
_a_hist       = deque(maxlen=HISTORY_S * 50)   # accel net-motion history
_r_hist       = deque(maxlen=HISTORY_S * 10)
_g_now        = 0.0
_ax_now       = 0.0
_ay_now       = 0.0
_az_now       = 0.0
_a_mag_now    = 0.0   # raw accel magnitude
_a_net_now    = 0.0   # deviation from gravity baseline
_a_gravity    = None  # estimated gravity magnitude (calibrated from still periods)
_r_dist       = 0
_r_pres       = False
_last_imu_s   = 0.0
_last_radar_s = 0.0
_quit         = threading.Event()


# ── MQTT ──────────────────────────────────────────────────────────────────
def _on_message(client, userdata, msg):
    global _g_now, _ax_now, _ay_now, _az_now, _a_mag_now, _a_net_now
    global _a_gravity, _r_dist, _r_pres, _last_imu_s, _last_radar_s

    try:
        payload = json.loads(msg.payload)
    except Exception:
        return

    if msg.topic == "lantern/sensor/imu":
        gx = payload.get("gx", 0)
        gy = payload.get("gy", 0)
        gz = payload.get("gz", 0)
        ax = payload.get("ax", 0)
        ay = payload.get("ay", 0)
        az = payload.get("az", 0)
        g_mag = math.sqrt(gx**2 + gy**2 + gz**2)
        a_mag = math.sqrt(ax**2 + ay**2 + az**2)

        with _lock:
            _g_now = g_mag
            _ax_now, _ay_now, _az_now = ax, ay, az
            _a_mag_now = a_mag

            # running gravity estimate: slow exponential average of magnitude
            # when gyro is low (device likely still), update gravity baseline
            if _a_gravity is None:
                _a_gravity = a_mag
            elif g_mag < GYRO_SET_DOWN:
                # device appears still -- blend this reading into baseline
                _a_gravity = 0.99 * _a_gravity + 0.01 * a_mag

            a_net = abs(a_mag - _a_gravity)
            _a_net_now = a_net

            _g_hist.append(g_mag)
            _a_hist.append(a_net)
            _last_imu_s = time.time()

    elif msg.topic == "lantern/sensor/radar":
        with _lock:
            _r_pres = payload.get("presence", False)
            _r_dist = int(payload.get("distance", 0))
            _r_hist.append(_r_dist if _r_pres else 0)
            _last_radar_s = time.time()


def _start_mqtt(host, port):
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        sys.exit("paho-mqtt not installed.  Run: pip install paho-mqtt")
    client = mqtt.Client()
    client.on_message = _on_message
    client.on_connect = lambda c, u, f, rc: (
        c.subscribe("lantern/sensor/imu"),
        c.subscribe("lantern/sensor/radar"),
    ) if rc == 0 else None
    client.connect(host, port, keepalive=60)
    threading.Thread(target=client.loop_forever, daemon=True).start()


# ── keyboard ──────────────────────────────────────────────────────────────
GYRO_STEP  = 10
ACCEL_STEP = 1
RADAR_STEP = 5

def _handle_key(ch):
    global GYRO_SET_DOWN, GYRO_HELD, ACCEL_MOTION, RADAR_NEAR, RADAR_FAR
    if ch in ('q', '\x03'):
        _quit.set()
    elif ch == 'g': GYRO_SET_DOWN = max(0, GYRO_SET_DOWN - GYRO_STEP)
    elif ch == 'G': GYRO_SET_DOWN =        GYRO_SET_DOWN + GYRO_STEP
    elif ch == 'h': GYRO_HELD     = max(0, GYRO_HELD     - GYRO_STEP)
    elif ch == 'H': GYRO_HELD     =        GYRO_HELD     + GYRO_STEP
    elif ch == 'a': ACCEL_MOTION  = max(0, ACCEL_MOTION  - ACCEL_STEP)
    elif ch == 'A': ACCEL_MOTION  =        ACCEL_MOTION  + ACCEL_STEP
    elif ch == 'n': RADAR_NEAR    = max(0, RADAR_NEAR    - RADAR_STEP)
    elif ch == 'N': RADAR_NEAR    =        RADAR_NEAR    + RADAR_STEP
    elif ch == 'f': RADAR_FAR     = max(0, RADAR_FAR     - RADAR_STEP)
    elif ch == 'F': RADAR_FAR     =        RADAR_FAR     + RADAR_STEP


def _keyboard_thread():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while not _quit.is_set():
            if select.select([sys.stdin], [], [], 0.05)[0]:
                _handle_key(sys.stdin.read(1))
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# ── display helpers ───────────────────────────────────────────────────────
def _spark(vals, lo, hi):
    if not vals:
        return " " * BAR_WIDTH
    span = hi - lo or 1
    step = max(1, len(vals) // BAR_WIDTH)
    buckets = [vals[i] for i in range(0, len(vals), step)][-BAR_WIDTH:]
    out = []
    for v in buckets:
        idx = int((max(lo, min(hi, v)) - lo) / span * (len(SPARK) - 1))
        out.append(SPARK[idx])
    return "".join(out).ljust(BAR_WIDTH)


def _color(val, lo_thresh, hi_thresh):
    if val < lo_thresh:  return "\033[32m"   # green
    if val < hi_thresh:  return "\033[33m"   # yellow
    return "\033[31m"                         # red


def _label_gyro(g):
    if g < GYRO_SET_DOWN: return "SET DOWN / resting"
    if g < GYRO_HELD:     return "ambiguous"
    return "HELD / handling"


def _label_accel(a_net):
    if a_net < ACCEL_MOTION: return "still"
    return "MOVING"


def _label_radar(d, pres):
    if not pres:       return "no presence"
    if d < RADAR_NEAR: return "NEAR (held?)"
    if d < RADAR_FAR:  return "mid-range"
    return "FAR (set down?)"


# ── main display loop ─────────────────────────────────────────────────────
def run():
    while not _quit.is_set():
        t0 = time.time()

        with _lock:
            g_now    = _g_now
            a_net    = _a_net_now
            a_mag    = _a_mag_now
            grav     = _a_gravity or 0
            ax, ay, az = _ax_now, _ay_now, _az_now
            r_dist   = _r_dist
            r_pres   = _r_pres
            g_hist   = list(_g_hist)
            a_hist   = list(_a_hist)
            r_hist   = list(_r_hist)
            imu_age  = time.time() - _last_imu_s   if _last_imu_s   else 999
            rad_age  = time.time() - _last_radar_s if _last_radar_s else 999

        gc = _color(g_now, GYRO_SET_DOWN, GYRO_HELD)
        ac = _color(a_net, 0, ACCEL_MOTION)   # green=still, red=moving
        rc = _color(r_dist if r_pres else 999, RADAR_FAR, 999)

        g_spark = _spark(g_hist, 0, max(GYRO_HELD * 2, g_now * 1.1, 1))
        a_spark = _spark(a_hist, 0, max(ACCEL_MOTION * 4, a_net * 1.1, 1))
        r_spark = _spark(r_hist, 0, 200)

        imu_tag  = "  [STALE]" if imu_age > 3 else f"  ({imu_age:.1f}s ago)"
        rad_tag  = "  [STALE]" if rad_age > 3 else f"  ({rad_age:.1f}s ago)"

        g_class = "set_down" if g_now < GYRO_SET_DOWN else ("held" if g_now > GYRO_HELD else "?")
        a_class = "still"    if a_net < ACCEL_MOTION  else "moving"
        r_class = "set_down" if (r_pres and r_dist > RADAR_FAR)  else \
                  ("held"     if (r_pres and r_dist < RADAR_NEAR) else "?")
        agree = g_class == r_class and g_class != "?"

        sys.stdout.write(CLEAR)
        sys.stdout.write(
            f"{BOLD}Lantern live sensor monitor{RESET}   (q to quit)\n"
            f"{'─'*72}\n\n"

            # Gyro
            f"  {BOLD}GYRO magnitude{RESET}  {gc}{g_now:>8.1f}{RESET}"
            f"  ->  {gc}{_label_gyro(g_now)}{RESET}{imu_tag}\n"
            f"  [{g_spark}]\n"
            f"  {' '*(BAR_WIDTH//5)}^ set-down ({GYRO_SET_DOWN})"
            f"    ^ held ({GYRO_HELD})\n\n"

            # Accel
            f"  {BOLD}ACCEL{RESET}  mag={a_mag:>8.1f}  gravity~{grav:.1f}"
            f"  net={ac}{a_net:>7.1f}{RESET}"
            f"  ->  {ac}{_label_accel(a_net)}{RESET}\n"
            f"  ax={ax:>7.1f}  ay={ay:>7.1f}  az={az:>7.1f}\n"
            f"  [{a_spark}]\n"
            f"  {' '*(BAR_WIDTH//4)}^ motion ({ACCEL_MOTION})\n\n"

            # Radar
            f"  {BOLD}RADAR{RESET}  presence={'YES' if r_pres else 'no '}"
            f"  dist={rc}{r_dist:>4d}cm{RESET}"
            f"  ->  {rc}{_label_radar(r_dist, r_pres)}{RESET}{rad_tag}\n"
            f"  [{r_spark}]\n"
            f"  {' '*(BAR_WIDTH//6)}^ near ({RADAR_NEAR}cm)"
            f"    ^ far ({RADAR_FAR}cm)\n\n"

            # Combined
            f"  Combined: gyro={g_class}  accel={a_class}  radar={r_class}  "
            f"{'[AGREE]' if agree else '[DISAGREE]'}\n\n"

            # Key help
            f"  {BOLD}Keys{RESET} (lower=-  upper=+):  "
            f"g/G gyro-setdown({GYRO_SET_DOWN})  "
            f"h/H gyro-held({GYRO_HELD})  "
            f"a/A accel-motion({ACCEL_MOTION})  "
            f"n/N near({RADAR_NEAR}cm)  "
            f"f/F far({RADAR_FAR}cm)\n"
        )
        sys.stdout.flush()

        elapsed = time.time() - t0
        time.sleep(max(0, 0.25 - elapsed))


# ── entry point ───────────────────────────────────────────────────────────
def main():
    global GYRO_SET_DOWN, GYRO_HELD, ACCEL_MOTION, RADAR_NEAR, RADAR_FAR
    p = argparse.ArgumentParser(description="Live radar + IMU monitor via MQTT")
    p.add_argument("--host",          default="localhost")
    p.add_argument("--port",          type=int, default=1883)
    p.add_argument("--gyro-setdown",  type=float, default=GYRO_SET_DOWN)
    p.add_argument("--gyro-held",     type=float, default=GYRO_HELD)
    p.add_argument("--accel-motion",  type=float, default=ACCEL_MOTION,
                   help="Accel net-motion threshold (deviation from gravity baseline)")
    p.add_argument("--radar-near",    type=float, default=RADAR_NEAR)
    p.add_argument("--radar-far",     type=float, default=RADAR_FAR)
    args = p.parse_args()

    GYRO_SET_DOWN = args.gyro_setdown
    GYRO_HELD     = args.gyro_held
    ACCEL_MOTION  = args.accel_motion
    RADAR_NEAR    = args.radar_near
    RADAR_FAR     = args.radar_far

    _start_mqtt(args.host, args.port)
    print(f"Connecting to MQTT at {args.host}:{args.port} ...")
    time.sleep(1.0)

    threading.Thread(target=_keyboard_thread, daemon=True).start()

    try:
        run()
    except KeyboardInterrupt:
        _quit.set()
    finally:
        sys.stdout.write("\n\nExiting.\n")


if __name__ == "__main__":
    main()

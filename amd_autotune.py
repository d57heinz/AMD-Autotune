#!/usr/bin/env python3
"""
amd_autotune.py - unattended clock/voltage tuner for AMD RDNA1 (Navi 10: RX 5700 /
5700 XT / 5600 XT) mining GPUs on HiveOS, companion to autotune.py (NVIDIA).

AMD cards have no clock offset to raise. What matters on Navi is the core clock and
the core voltage the card runs it at, so the search is:

  For every core clock level (default 1350..1800 MHz in 50 MHz steps, lowest first):
    lower the core voltage 10 mV per test until a voltage crashes twice in a row
    (one retry rules out flukes) or the floor is reached. The level's result is the
    lowest stable voltage that stays MARGIN mV (default 20) above the crash.
    The next level starts BUMP mV (default 30) above this level's result.
  Climbing stops when a level has no stable voltage at all, the voltage needed
  passes --volt-max, the card can't hold the clock (power/thermal limit), or the
  junction temperature passes --max-temp.

  Optional soak (default 20 min): the chosen setting runs once more for a long
  test; if it fails the voltage goes up 10 mV and it repeats (up to 3 times).

Every test: warm-up + sample (default 30 s + 180 s, 120 s warm-up after any restart).
A test fails on an amdgpu error for this card in the kernel log (ring timeout, page
fault, GPU reset), the miner losing the card's hashrate, more than 2 rejected
shares, or no accepted share at all.

Cards are tuned one after another; the rest of the rig keeps mining. Each card is
remembered by PCI slot. After a crash the card goes back to the settings it had
when tuning started and the miner is restarted; if that fails the rig reboots and
a systemd service carries on (HiveOS re-applies its own OC at boot first).

Knobs used (sysfs, Linux amdgpu, root):
  /sys/class/drm/cardN/device/pp_od_clk_voltage   "s 1 <MHz>", "vc 2 <MHz> <mV>", "c"
  hwmon power1_average (same chip power HiveOS shows), freq1_input, in0_input, temp2_input
Memory clocks, fans and power caps are never changed.

Miner: SRBMiner-Multi through its API (`--api-enable`, default port 21550).

Commands
  probe                     list AMD cards, their overdrive tables and what the miner API reports
  start [options]           check everything, then tune in the background (systemd)
  status / report           progress / per-level table for every card
  stop                      stop, put the current card back on its starting settings
  resume                    carry on a stopped/aborted run
  apply [--pick P] [--watch]   apply amd-best.json (eff|speed|profit)
  install-apply [--pick P]  apply amd-best.json 2 minutes after every boot and keep it applied
  uninstall                 remove this tool's services
"""
import argparse
import csv
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

_TOOL_DIRS = ["/hive/bin", "/hive/sbin", "/usr/local/sbin", "/usr/local/bin",
              "/usr/sbin", "/usr/bin", "/sbin", "/bin"]


def load_env_file(path="/etc/environment"):
    """HiveOS keeps WALLET_CONF, RIG_CONF... in /etc/environment; a systemd service
    doesn't get them, and `miner start` then finds no flight sheet."""
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (s.strip() for s in line.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k and k != "PATH" and k not in os.environ:
            os.environ[k] = v


load_env_file()
_path = [d for d in os.environ.get("PATH", "").split(":") if d]
os.environ["PATH"] = ":".join(_path + [d for d in _TOOL_DIRS if d not in _path])

BASE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.abspath(__file__)
STATE = os.path.join(BASE, "amd-state.json")
BEST = os.path.join(BASE, "amd-best.json")
CSV_FILE = os.path.join(BASE, "amd-results.csv")
LOG = os.path.join(BASE, "amd-autotune.log")
SUMMARY = os.path.join(BASE, "amd-summary.txt")
UNIT_DIR = os.environ.get("AMD_AT_UNIT_DIR", "/etc/systemd/system")
RUN_UNIT = "amd-autotune.service"
APPLY_UNIT = "amd-autotune-apply.service"

# test hooks (all default to the real system)
SYSFS = os.environ.get("AMD_AT_SYSFS", "")              # prefix for /sys
DMESG_FILE = os.environ.get("AMD_AT_DMESG")             # read this file instead of `dmesg`
REBOOT_WAIT = int(os.environ.get("AMD_AT_REBOOT_WAIT", "900"))
API_PORTS = [21550, 21555, 21551, 21500]


# ---------------------------------------------------------------- utilities
def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass


def load_state():
    if os.path.exists(STATE):
        with open(STATE) as f:
            return json.load(f)
    return None


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE)


def sh(cmd, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log(f"command failed {cmd}: {e}")
        return None


def systemctl(*a):
    if shutil.which("systemctl") and not os.environ.get("AMD_AT_NO_SYSTEMD"):
        sh(["systemctl", *a])


def hive_miner(action, timeout=120):
    """HiveOS `miner stop|start|restart`, output to a file (screen keeps pipes open)."""
    env = dict(os.environ)
    for k, v in (("HOME", "/root"), ("USER", "root"), ("TERM", "xterm")):
        env.setdefault(k, v)
    out_path = os.path.join(BASE, ".amd-miner-cmd.out")
    rc, note = None, ""
    try:
        with open(out_path, "w") as out:
            rc = subprocess.run(["miner", action], stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, timeout=timeout, env=env,
                                start_new_session=True).returncode
    except subprocess.TimeoutExpired:
        note = f"did not return within {timeout}s"
    except Exception as e:  # noqa: BLE001
        note = str(e)
    log(f"  miner {action}: " + (note or f"exit {rc}"))
    return rc == 0


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def write_sysfs(path, text):
    """One command per write() - amdgpu parses a single command per store."""
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, (text.strip() + "\n").encode())
    finally:
        os.close(fd)


# ---------------------------------------------------------------- AMD card (sysfs)
OD_LINE = re.compile(r"^\s*(\d+):\s*(\d+)\s*MHz(?:\s+(\d+)\s*mV)?", re.I)
RANGE_LINE = re.compile(r"^\s*([A-Z_]+(?:\[\d\])?):\s*(\d+)\s*(?:MHz|mV)\s+(\d+)\s*(?:MHz|mV)", re.I)


def parse_od(text):
    """Parse pp_od_clk_voltage (Navi 10 format) into a dict."""
    od = {"sclk": {}, "mclk": {}, "curve": {}, "range": {}}
    sect = None
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.endswith(":") and s[:-1].isupper():
            sect = {"OD_SCLK": "sclk", "OD_MCLK": "mclk", "OD_VDDC_CURVE": "curve",
                    "OD_RANGE": "range"}.get(s[:-1], s[:-1])
            continue
        if sect == "range":
            m = RANGE_LINE.match(s)
            if m:
                od["range"][m.group(1).upper()] = (int(m.group(2)), int(m.group(3)))
            continue
        m = OD_LINE.match(s)
        if m and sect in ("sclk", "mclk"):
            od[sect][int(m.group(1))] = int(m.group(2))
        elif m and sect == "curve" and m.group(3):
            od["curve"][int(m.group(1))] = [int(m.group(2)), int(m.group(3))]
        elif sect and s.upper().startswith("OD_VDDGFX_OFFSET"):
            od["offset_mode"] = True
    if "OD_VDDGFX_OFFSET" in (text or ""):
        od["offset_mode"] = True
    return od


class Card:
    def __init__(self, bus):
        self.bus = bus                                  # 0000:03:00.0
        self.dev = None
        for d in glob.glob(f"{SYSFS}/sys/class/drm/card*/device"):
            name = os.path.basename(os.path.dirname(d))
            if "-" in name:
                continue
            if os.path.basename(os.path.realpath(d)) == bus or read(os.path.join(d, "uevent"), "").find(f"PCI_SLOT_NAME={bus}") >= 0:
                self.dev = d
                break
        if not self.dev:
            raise RuntimeError(f"no amdgpu card at {bus}")
        hw = glob.glob(os.path.join(self.dev, "hwmon", "hwmon*"))
        self.hwmon = hw[0] if hw else None
        self.short_bus = bus[5:] if bus.count(":") == 2 else bus   # 03:00.0
        did = (read(os.path.join(self.dev, "device"), "") or "").strip()
        self.name = {"0x731f": "Navi 10 (RX 5700/5700 XT/5600 XT)",
                     "0x7340": "Navi 14 (RX 5500)"}.get(did, f"AMD {did}")
        self.vbios = (read(os.path.join(self.dev, "vbios_version"), "") or "").strip()

    # -- overdrive table
    def od(self):
        return parse_od(read(os.path.join(self.dev, "pp_od_clk_voltage"), ""))

    def od_write(self, *cmds):
        p = os.path.join(self.dev, "pp_od_clk_voltage")
        for c in cmds:
            write_sysfs(p, c)
        write_sysfs(p, "c")

    def perf_level(self):
        return (read(os.path.join(self.dev, "power_dpm_force_performance_level"), "") or "").strip()

    def mclk_level(self):
        """Index of the active memory DPM state (the line with '*')."""
        for line in (read(os.path.join(self.dev, "pp_dpm_mclk"), "") or "").splitlines():
            if "*" in line:
                return int(line.split(":")[0])
        return None

    def set_mclk_level(self, idx):
        if idx is not None and self.perf_level() == "manual" and self.mclk_level() != idx:
            write_sysfs(os.path.join(self.dev, "pp_dpm_mclk"), str(idx))

    def snapshot(self):
        """Everything we may change, so it can be put back exactly."""
        od = self.od()
        return {"sclk_max": od["sclk"].get(1), "curve": od["curve"], "mclk_level": self.mclk_level()}

    def limits(self):
        od = self.od()
        r = od["range"]
        sclk = r.get("SCLK") or r.get("VDDC_CURVE_SCLK[2]") or (800, 2150)
        volt = r.get("VDDC_CURVE_VOLT[2]") or (750, 1200)
        return {"sclk": sclk, "volt": volt}

    def apply(self, clock, volt, keep_mclk=None):
        """Lock the curve top to (clock, volt). The lower points are kept at or below it
        so the curve stays monotonic; nothing is raised. The memory state is put back
        if the commit moved it."""
        od = self.od()
        cur = od["curve"]
        if not cur or 2 not in cur:
            raise RuntimeError("this card has no OD_VDDC_CURVE (not RDNA1 / overdrive disabled)")
        lim = self.limits()
        v = max(lim["volt"][0], min(lim["volt"][1], int(volt)))
        c = max(lim["sclk"][0], min(lim["sclk"][1], int(clock)))
        p0c, p0v = cur[0]
        p0v = min(p0v, v)
        p1c = max(p0c + 50, min(cur[1][0], (p0c + c) // 2))
        p1v = max(p0v, min(cur[1][1], v))
        cmds = []
        if c < (od["sclk"].get(1) or c):        # going down: lower the curve before the clock
            cmds += [f"s 1 {c}", f"vc 2 {c} {v}"]
        else:
            cmds += [f"vc 2 {c} {v}", f"s 1 {c}"]
        cmds += [f"vc 1 {p1c} {p1v}", f"vc 0 {p0c} {p0v}"]
        self.od_write(*cmds)
        time.sleep(1)
        self.set_mclk_level(keep_mclk)
        return c, v

    def restore(self, snap):
        if not snap or not snap.get("curve") or not snap.get("sclk_max"):
            return
        cur = {int(k): v for k, v in snap["curve"].items()}
        cmds = [f"vc 0 {cur[0][0]} {cur[0][1]}", f"vc 1 {cur[1][0]} {cur[1][1]}",
                f"vc 2 {cur[2][0]} {cur[2][1]}", f"s 1 {snap['sclk_max']}"]
        # lower first if the current setting is above the snapshot
        if (self.od()["sclk"].get(1) or 0) > snap["sclk_max"]:
            cmds = [f"s 1 {snap['sclk_max']}"] + cmds[:3]
        self.od_write(*cmds)
        time.sleep(1)
        self.set_mclk_level(snap.get("mclk_level"))

    def current(self):
        od = self.od()
        top = od["curve"].get(2)
        return (od["sclk"].get(1), top[1] if top else None)

    # -- sensors
    def _hw(self, name, scale):
        if not self.hwmon:
            return None
        v = read(os.path.join(self.hwmon, name))
        try:
            return float(v) / scale
        except (TypeError, ValueError):
            return None

    def power(self):
        p = self._hw("power1_average", 1e6)
        return p if p is not None else self._hw("power1_input", 1e6)

    def clock(self):
        f = self._hw("freq1_input", 1e6)
        if f is not None:
            return round(f)
        for line in (read(os.path.join(self.dev, "pp_dpm_sclk"), "") or "").splitlines():
            if "*" in line:
                m = re.search(r"(\d+)\s*Mhz", line, re.I)
                return int(m.group(1)) if m else None
        return None

    def volt(self):
        v = self._hw("in0_input", 1)
        return round(v) if v is not None else None

    def temp(self):
        return self._hw("temp1_input", 1000)

    def junction(self):
        t = self._hw("temp2_input", 1000)
        return t if t is not None else self.temp()

    def bus_number(self):
        return int(self.bus.split(":")[-2], 16)


def list_cards():
    out = []
    for d in sorted(glob.glob(f"{SYSFS}/sys/class/drm/card*/device")):
        if "-" in os.path.basename(os.path.dirname(d)):
            continue
        if (read(os.path.join(d, "vendor"), "") or "").strip() != "0x1002":
            continue
        bus = os.path.basename(os.path.realpath(d))
        if not re.match(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d", bus):
            m = re.search(r"PCI_SLOT_NAME=(\S+)", read(os.path.join(d, "uevent"), "") or "")
            bus = m.group(1) if m else bus
        try:
            out.append(Card(bus))
        except RuntimeError:
            pass
    out.sort(key=lambda c: c.bus)      # HiveOS numbers AMD cards in PCI order
    return out


# ---------------------------------------------------------------- kernel log
ERR_WORDS = ("timeout", "page fault", "protection_fault", "gpu reset", "gpu recovery",
             "hang", "failed to", "ring gfx", "ring comp", "smu", "fatal")


def kernel_errors(short_bus):
    """Number of amdgpu error lines for this card, plus rig-wide GPU reset lines."""
    if DMESG_FILE:
        text = read(DMESG_FILE, "") or ""
    else:
        r = sh(["dmesg"], timeout=15)
        text = r.stdout if r else ""
    n = 0
    for l in text.splitlines():
        low = l.lower()
        if "amdgpu" not in low and "[drm" not in low:
            continue
        if short_bus.lower() in low and any(w in low for w in ERR_WORDS):
            n += 1
        elif "gpu reset begin" in low or "gpu recovery" in low:
            n += 1
    return n


# ---------------------------------------------------------------- miner (SRBMiner API)
def fetch_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def flatten(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from flatten(v, f"{prefix}{k}.")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from flatten(v, f"{prefix}{i}.")
    else:
        yield prefix[:-1], obj


def get_path(obj, path):
    cur = obj
    for part in path.split("."):
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return float(cur)


def find_api():
    for p in API_PORTS:
        url = f"http://127.0.0.1:{p}"
        try:
            d = fetch_json(url, timeout=3)
            if isinstance(d, dict):
                return url, d
        except Exception:  # noqa: BLE001
            continue
    return None, None


def srb_gpu_id(data, bus_number):
    """SRBMiner's id for the card in PCI bus `bus_number` (gpu_devices[].bus_id)."""
    for d in data.get("gpu_devices") or []:
        if int(d.get("bus_id", -1)) == bus_number:
            for k in ("device_id", "id"):
                if k in d:
                    return int(d[k])
            m = re.search(r"(\d+)$", str(d.get("device", "")))
            if m:
                return int(m.group(1))
    return None


class Miner:
    """Reads one card's hashrate and the rig's share counters from SRBMiner."""

    def __init__(self, cfg, bus_number):
        self.url = cfg["api_url"]
        self.algo = cfg.get("algo_index", 0)
        self.bus_number = bus_number
        self.hr_path = cfg.get("hr_path")          # e.g. algorithms.0.hashrate.gpu.gpu{gpu}

    def _data(self):
        return fetch_json(self.url)

    def hashrate(self):
        try:
            d = self._data()
            gid = srb_gpu_id(d, self.bus_number)
            if gid is None:
                return 0.0                          # card missing from the miner = not hashing
            if self.hr_path:
                return get_path(d, self.hr_path.format(gpu=gid))
            hr = d["algorithms"][self.algo]["hashrate"]["gpu"]
            return float(hr.get(f"gpu{gid}", 0) or 0)
        except Exception:  # noqa: BLE001
            return None

    def shares(self):
        """(accepted, rejected) for the rig, or (None, None)."""
        try:
            s = self._data()["algorithms"][self.algo]["shares"]
            return float(s.get("accepted", 0)), float(s.get("rejected", 0))
        except Exception:  # noqa: BLE001
            return None, None


def wait_hashing(miner, secs):
    end = time.time() + secs
    while time.time() < end:
        hr = miner.hashrate()
        if hr and hr > 0:
            return True
        time.sleep(min(10, max(1, secs / 30)))
    return False


# ---------------------------------------------------------------- formatting
def fmt_hr(h):
    for u, d in (("GH/s", 1e9), ("MH/s", 1e6), ("KH/s", 1e3)):
        if h >= d:
            return f"{h / d:.2f} {u}"
    return f"{h:.2f} H/s"


def fmt_eff(e):
    for u, d in (("GH/W", 1e9), ("MH/W", 1e6), ("KH/W", 1e3)):
        if e >= d:
            return f"{e / d:.3f} {u}"
    return f"{e:.3f} H/W"


def profit_day(cfg, r):
    """USD/day at the wall, if --kwh-price and --rev-per-mh-day were given."""
    if not (cfg.get("kwh_price") is not None and cfg.get("rev_per_mh_day")):
        return None
    watts = r["power"] + cfg.get("wall_overhead", 0)
    return r["hashrate"] / 1e6 * cfg["rev_per_mh_day"] - watts * 24 / 1000 * cfg["kwh_price"]


# ---------------------------------------------------------------- one test
def run_test(card, miner, cfg, st, cs, clock, volt, phase="search", sample=None):
    sample = sample or cfg["sample"]
    warm = cfg["first_warmup"] if st.get("fresh", True) else cfg["warmup"]
    st["in_progress"] = {"bus": card.bus, "clock": clock, "volt": volt, "phase": phase,
                         "started": time.time(), "warm": warm, "sample": sample}
    save_state(st)
    log(f"TEST {card.short_bus}  {clock} MHz @ {volt} mV  [{phase}]  ({warm}s warm-up + {sample}s sample)")

    def fail(reason):
        log(f"  UNSTABLE: {reason}")
        st["fresh"] = True
        return {"bus": card.bus, "phase": phase, "clock": clock, "volt": volt,
                "stable": False, "reason": reason}

    err0 = kernel_errors(card.short_bus)         # BEFORE applying: a crash can be instant
    try:
        c, v = card.apply(clock, volt, cs["orig"].get("mclk_level"))
        log(f"  applied: curve top now {card.current()[0]} MHz @ {card.current()[1]} mV")
    except Exception as e:  # noqa: BLE001
        # the driver refused the values: a setup problem, not a stability result
        return {"apply_error": str(e)}

    acc0, rej0 = miner.shares()
    samples, dead_since, t0 = [], None, time.time()
    limit = warm + sample
    grace = False
    while True:
        el = time.time() - t0
        if el >= limit:
            acc, _ = miner.shares()
            if grace or acc0 is None or acc is None or acc > acc0 or not cfg["share_grace"]:
                break
            grace, limit = True, limit + cfg["share_grace"]
            log(f"  no accepted share yet - waiting up to {cfg['share_grace']}s more")
        time.sleep(cfg["tick"])
        try:
            if card.current() != (c, v):        # HiveOS / something reset the OD table
                card.apply(c, v, cs["orig"].get("mclk_level"))
                log("  settings were reset by something else - re-applied")
        except Exception as e:  # noqa: BLE001
            return fail(f"GPU stopped responding: {e}")
        if kernel_errors(card.short_bus) > err0:
            return fail("amdgpu error in kernel log")
        acc, rej = miner.shares()
        if rej0 is not None and rej is not None and rej - rej0 > cfg["max_rejects"]:
            return fail(f"too many rejected shares: {int(rej - rej0)}")
        hr = miner.hashrate()
        if not hr or hr <= 0:
            dead_since = dead_since or time.time()
            if time.time() - dead_since > cfg["dead_secs"]:
                return fail("miner lost this card's hashrate")
            continue
        dead_since = None
        if time.time() - t0 >= warm:
            if not samples:
                log(f"  warm-up done - sampling for {sample}s")
            pw_now = card.power()
            if pw_now:                          # skip a sample with no power reading
                samples.append((hr, pw_now, card.clock() or 0, card.junction() or 0,
                                card.volt() or 0))
    acc, rej = miner.shares()
    if acc0 is not None and acc is not None and acc <= acc0:
        return fail("no accepted shares during the test")
    if len(samples) < 3:
        return fail("not enough samples")
    n = len(samples)
    hr = sum(s[0] for s in samples) / n
    pw = sum(s[1] for s in samples) / n
    if pw <= 0:
        return fail("no power reading")
    st["fresh"] = False
    def med(i):                                 # sensors can miss a read: median of real values
        vals = sorted(s[i] for s in samples if s[i])
        return vals[len(vals) // 2] if vals else None

    res = {"bus": card.bus, "phase": phase, "clock": clock, "volt": volt, "stable": True,
           "hashrate": hr, "power": round(pw, 1), "eff": hr / pw,
           "real_clock": round(med(2) or 0) or None,
           "junction": round(max((s[3] for s in samples if s[3]), default=0)) or None,
           "real_volt": round(med(4) or 0) or None,
           "rejects": None if rej0 is None or rej is None else int(rej - rej0)}
    log(f"  OK  {fmt_hr(hr)}  {pw:.1f} W  eff {fmt_eff(hr / pw)}  clk {res['real_clock']} MHz"
        f"  {res['real_volt'] or '?'} mV  junction {res['junction']}C"
        + (f"  shares +{int(acc - acc0)}" if acc0 is not None and acc is not None else ""))
    return res


def record(st, cs, res):
    cs["results"].append(res)
    st["in_progress"] = None
    save_state(st)
    new = not os.path.exists(CSV_FILE)
    with open(CSV_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "bus", "phase", "clock_mhz", "volt_mv", "stable", "hashrate",
                        "power_w", "eff_per_w", "real_clock_mhz", "real_volt_mv",
                        "junction_c", "rejects", "reason"])
        w.writerow([datetime.datetime.now().isoformat(timespec="seconds"), res["bus"],
                    res["phase"], res["clock"], res["volt"], res["stable"],
                    res.get("hashrate", ""), res.get("power", ""), res.get("eff", ""),
                    res.get("real_clock", ""), res.get("real_volt", ""),
                    res.get("junction", ""), res.get("rejects", ""), res.get("reason", "")])


# ---------------------------------------------------------------- search plan
def level_results(cs, clock):
    return [r for r in cs["results"] if r["phase"] == "search" and r["clock"] == clock]


def fails_at(results, volt):
    return sum(1 for r in results if r["volt"] == volt and not r["stable"])


def close_level(cs, cfg, clock, why, crash_v=None):
    res = level_results(cs, clock)
    stable = [r for r in res if r["stable"]]
    flukes = {r["volt"] for r in res if not r["stable"]}
    entry = {"clock": clock, "note": why, "crash_v": crash_v}
    if stable:
        lowest = min(r["volt"] for r in stable)
        floor = (crash_v + cfg["margin"]) if crash_v is not None else lowest
        ok = [r for r in stable if r["volt"] >= floor and r["volt"] not in flukes] or \
             [r for r in stable if r["volt"] >= floor] or stable
        pick = min(ok, key=lambda r: r["volt"])
        entry.update(safe_v=pick["volt"], lowest_v=lowest, result=pick)
        log(f"LEVEL {clock} MHz DONE ({why}): lowest stable {lowest} mV"
            + (f", crashes at {crash_v} mV" if crash_v is not None else "")
            + f" -> {pick['volt']} mV: {fmt_hr(pick['hashrate'])} @ {pick['power']} W"
              f" = {fmt_eff(pick['eff'])}")
    else:
        entry.update(safe_v=None, result=None)
        log(f"LEVEL {clock} MHz: no stable voltage ({why})")
    cs["levels"].append(entry)
    cs["cur"] = None
    return entry


def stop_climbing(cs, cfg, entry):
    """Reason to stop raising the clock after this level, or None."""
    r = entry.get("result")
    if not r:
        return "no stable voltage at this clock"
    if r["real_clock"] and r["real_clock"] < entry["clock"] - cfg["throttle_mhz"]:
        return (f"card only held {r['real_clock']} MHz of {entry['clock']} "
                f"(power or thermal limit)")
    if r["junction"] and r["junction"] >= cfg["max_temp"]:
        return f"junction {r['junction']}C reached --max-temp {cfg['max_temp']}C"
    if entry["safe_v"] >= cfg["volt_max"]:
        return f"needed {entry['safe_v']} mV, at --volt-max {cfg['volt_max']} mV"
    return None


def next_search(st, cs, cfg):
    """(clock, volt) for the next search test on this card, or None when climbing is done."""
    clocks = cfg["clocks"]
    vmin, vmax, step = cs["vmin"], cfg["volt_max"], cfg["volt_step"]
    while True:
        if cs.get("climb_done") or cs["level_i"] >= len(clocks):
            return None
        clock = clocks[cs["level_i"]]
        if cs.get("cur") is None:
            prev = next((e for e in reversed(cs["levels"]) if e.get("safe_v")), None)
            v0 = cfg["volt_start"] if prev is None else prev["safe_v"] + cfg["volt_bump"]
            cs["cur"] = {"clock": clock, "vstart": min(vmax, max(vmin, v0)), "bumps": 0}
        cur = cs["cur"]
        res = level_results(cs, clock)
        if not res:
            return clock, cur["vstart"]
        last = res[-1]
        if not last["stable"]:
            if fails_at(res, last["volt"]) <= cfg["crash_retries"]:
                log(f"Retrying {clock} MHz @ {last['volt']} mV once to rule out a fluke")
                return clock, last["volt"]
            if any(r["stable"] for r in res):
                entry = close_level(cs, cfg, clock, f"{last['volt']} mV keeps crashing",
                                    crash_v=last["volt"])
            elif cur["bumps"] < 2 and cur["vstart"] + 3 * step <= vmax:
                cur["vstart"] += 3 * step
                cur["bumps"] += 1
                log(f"{clock} MHz crashes at its starting voltage - starting again at "
                    f"{cur['vstart']} mV")
                return clock, cur["vstart"]
            else:
                entry = close_level(cs, cfg, clock, "crashes even at the highest start voltage")
        else:
            nxt = last["volt"] - step
            if nxt < vmin:
                entry = close_level(cs, cfg, clock, f"reached the voltage floor {vmin} mV")
            else:
                return clock, nxt
        why = stop_climbing(cs, cfg, entry)
        cs["level_i"] += 1
        if why:
            log(f"Stopping the clock climb: {why}")
            cs["climb_done"] = True
        write_summary(st, cfg)


def pick_result(cs, cfg, how):
    good = [e["result"] for e in cs["levels"] if e.get("result")]
    if not good:
        return None
    if how == "speed":
        return max(good, key=lambda r: r["hashrate"])
    if how == "profit":
        if profit_day(cfg, good[0]) is None:
            how = "eff"
        else:
            return max(good, key=lambda r: profit_day(cfg, r))
    floor = cfg.get("min_hr", 0) or 0
    return max([r for r in good if r["hashrate"] >= floor] or good, key=lambda r: r["eff"])


def next_soak(cs, cfg):
    """(clock, volt) for the soak, or None when it passed / is off."""
    if not cfg["soak_mins"]:
        return None
    sk = cs.setdefault("soak", {"state": "pending", "tries": 0})
    if sk["state"] in ("passed", "failed"):
        return None
    soaks = [r for r in cs["results"] if r["phase"] == "soak"]
    if not soaks:
        p = pick_result(cs, cfg, cfg["pick"])
        if not p:
            sk["state"] = "failed"
            return None
        sk.update(clock=p["clock"], volt=p["volt"])
        log(f"SOAK {cfg['soak_mins']} min at {p['clock']} MHz @ {p['volt']} mV")
        return sk["clock"], sk["volt"]
    last = soaks[-1]
    if last["stable"]:
        sk["state"] = "passed"
        sk["result"] = last
        log(f"Soak passed: {last['clock']} MHz @ {last['volt']} mV")
        return None
    sk["tries"] += 1
    if sk["tries"] > cfg["soak_stepups"]:
        sk["state"] = "failed"
        log("Soak kept failing - keeping the search result but flag it as marginal")
        return None
    sk["volt"] += cfg["volt_step"]
    log(f"Soak failed - raising to {sk['volt']} mV and soaking again")
    return sk["clock"], sk["volt"]


# ---------------------------------------------------------------- recovery
def recover(card, miner, st, cs, cfg):
    log("Recovering: restoring this card's starting settings and restarting the miner")
    try:
        card.restore(cs["orig"])
    except Exception as e:  # noqa: BLE001
        log(f"  could not restore the card ({e})")
    if shutil.which("miner"):
        hive_miner("restart")
    if wait_hashing(miner, cfg["recover_secs"]):
        log("  miner is hashing on this card again")
        return
    reboot(st, cfg, "miner did not recover (amdgpu usually needs a reboot after a hang)")


def reboot(st, cfg, why):
    st["reboots"] = st.get("reboots", 0) + 1
    save_state(st)
    if st["reboots"] > cfg["max_reboots"]:
        abort(st, cfg, f"more than {cfg['max_reboots']} reboots in a row")
        sys.exit(1)
    log(f"Rebooting ({why}); tuning resumes after boot [{st['reboots']}/{cfg['max_reboots']}]")
    sh(["sync"])
    sh(["sreboot"] if shutil.which("sreboot") else ["reboot"], timeout=30)
    time.sleep(REBOOT_WAIT)
    sys.exit(0)


def abort(st, cfg, why):
    log(f"ABORTED: {why}")
    st["abort"], st["phase"] = why, "done"
    save_state(st)
    cs = current_card(st)
    if cs:
        try:
            Card(cs["bus"]).restore(cs["orig"])
        except Exception:  # noqa: BLE001
            pass
    write_summary(st, cfg)
    systemctl("disable", RUN_UNIT)


# ---------------------------------------------------------------- results
def current_card(st):
    i = st.get("ci", 0)
    return st["cards"][i] if i < len(st["cards"]) else None


def card_best(cs, cfg):
    out = {}
    for how in ("eff", "speed", "profit"):
        r = pick_result(cs, cfg, how)
        if r and (how != "profit" or profit_day(cfg, r) is not None):
            out[how] = {"clock": r["clock"], "volt": r["volt"], "hashrate": r["hashrate"],
                        "power_w": r["power"], "eff": r["eff"],
                        "profit_day": profit_day(cfg, r)}
    sk = cs.get("soak") or {}
    if sk.get("state") == "passed":
        r = sk["result"]
        out[cfg["pick"]] = {"clock": r["clock"], "volt": r["volt"], "hashrate": r["hashrate"],
                            "power_w": r["power"], "eff": r["eff"],
                            "profit_day": profit_day(cfg, r), "soaked": cfg["soak_mins"]}
    elif sk.get("state") == "failed":
        out["soak_warning"] = "soak failed - consider +10 mV"
    out["chosen"] = cfg["pick"] if cfg["pick"] in out else "eff"
    return out


def write_best(st, cfg):
    best = {}
    if os.path.exists(BEST):
        try:
            best = json.load(open(BEST))
        except Exception:  # noqa: BLE001
            best = {}
    for cs in st["cards"]:
        if cs["levels"]:
            b = card_best(cs, cfg)
            b.update(name=cs.get("name"), orig=cs["orig"])
            best[cs["bus"]] = b
    with open(BEST, "w") as f:
        json.dump(best, f, indent=2)


def summary_text(st, cfg):
    out = []
    for cs in st["cards"]:
        out.append(f"=== {cs['bus']}  {cs.get('name', '')}  [{cs['status']}]")
        if not cs["levels"]:
            out.append("   (no finished levels yet)")
            continue
        out.append(f"   {'clock':>6} {'volt':>5} {'hashrate':>12} {'power':>7} {'eff':>12}"
                   f" {'junct':>6}" + ("  $/day" if cfg.get("kwh_price") is not None
                                       and cfg.get("rev_per_mh_day") else "") + "  note")
        for e in cs["levels"]:
            r = e.get("result")
            if not r:
                out.append(f"   {e['clock']:>6}  ---  {e['note']}")
                continue
            p = profit_day(cfg, r)
            out.append(f"   {e['clock']:>6} {e['safe_v']:>5} {fmt_hr(r['hashrate']):>12} "
                       f"{r['power']:>6}W {fmt_eff(r['eff']):>12} {r['junction']:>5}C"
                       + (f"  {p:6.2f}" if p is not None else "")
                       + (f"  crash {e['crash_v']} mV" if e.get("crash_v") else f"  {e['note']}"))
        b = card_best(cs, cfg)
        for k in ("eff", "speed", "profit"):
            if k in b:
                x = b[k]
                out.append(f"   best {k:<6}: {x['clock']} MHz @ {x['volt']} mV -> "
                           f"{fmt_hr(x['hashrate'])} @ {x['power_w']} W = {fmt_eff(x['eff'])}"
                           + (f" (soaked {x['soaked']} min)" if x.get("soaked") else ""))
        if b.get("soak_warning"):
            out.append(f"   NOTE: {b['soak_warning']}")
    out.append("")
    out.append("EVERY TEST")
    for cs in st["cards"]:
        for r in cs["results"]:
            out.append(f"   {r['bus']} {r['phase']:<6} {r['clock']} MHz @ {r['volt']} mV  "
                       + (f"{fmt_hr(r['hashrate'])} {r['power']} W {fmt_eff(r['eff'])}"
                          if r["stable"] else f"FAIL: {r.get('reason')}"))
    return "\n".join(out)


def write_summary(st, cfg):
    try:
        with open(SUMMARY, "w") as f:
            f.write(summary_text(st, cfg) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- main loop
def cmd_run(a):
    if getattr(a, "delay", 0):
        time.sleep(a.delay)          # let HiveOS apply its OC and start the miner first
    st = load_state()
    if not st or st.get("phase") == "done":
        log("Nothing to do (no active run).")
        systemctl("disable", RUN_UNIT)
        return
    cfg = st["cfg"]
    while True:
        cs = current_card(st)
        if cs is None:
            finish(st, cfg)
            return
        if cs["status"] == "pending":
            cs["status"] = "running"
            save_state(st)
        card = Card(cs["bus"])
        miner = Miner(cfg, card.bus_number())
        if not cs.get("orig"):
            cs["orig"] = card.snapshot()
            lim = card.limits()
            cs["vmin"] = max(cfg["volt_min"], lim["volt"][0])
            log(f"CARD {card.bus} {card.name} {card.vbios}: starting curve top "
                f"{card.current()[0]} MHz @ {card.current()[1]} mV, memory state "
                f"{cs['orig'].get('mclk_level')}; voltage floor {cs['vmin']} mV "
                f"(driver range {lim['volt'][0]}-{lim['volt'][1]} mV)")
            save_state(st)
        if st.get("in_progress"):
            ip = st["in_progress"]
            log(f"Resumed after an interruption during {ip['clock']} MHz @ {ip['volt']} mV "
                f"- counting it as unstable")
            record(st, cs, {"bus": ip["bus"], "phase": ip["phase"], "clock": ip["clock"],
                            "volt": ip["volt"], "stable": False,
                            "reason": "crash/reboot during test"})
        st["fresh"] = True
        save_state(st)
        log("Waiting for the miner to report this card's hashrate...")
        if not wait_hashing(miner, cfg["recover_secs"] + 60):
            reboot(st, cfg, "miner never started hashing on this card")

        while True:
            p = next_search(st, cs, cfg)
            phase = "search"
            if p is None:
                p = next_soak(cs, cfg)
                phase = "soak"
            save_state(st)
            if p is None:
                break
            res = run_test(card, miner, cfg, st, cs, p[0], p[1], phase,
                           sample=int(cfg["soak_mins"] * 60) if phase == "soak" else None)
            if res.get("apply_error"):
                st["in_progress"] = None
                abort(st, cfg, f"the driver refused {p[0]} MHz @ {p[1]} mV on {card.bus}: "
                               f"{res['apply_error']} (check `probe` for the allowed range)")
                return
            record(st, cs, res)
            if res["stable"]:
                st["reboots"] = 0
                save_state(st)
            else:
                recover(card, miner, st, cs, cfg)
                card = Card(cs["bus"])
        # card finished: leave it on its chosen result (keeps mining well) and move on
        cs["status"] = "done"
        b = card_best(cs, cfg)
        ch = b.get(b["chosen"])
        if ch:
            try:
                card.apply(ch["clock"], ch["volt"], cs["orig"].get("mclk_level"))
                log(f"CARD {card.bus} DONE - left on {ch['clock']} MHz @ {ch['volt']} mV "
                    f"({b['chosen']})")
            except Exception as e:  # noqa: BLE001
                log(f"CARD {card.bus} DONE - could not apply its result: {e}")
        else:
            card.restore(cs["orig"])
            log(f"CARD {card.bus} DONE - no result, starting settings restored")
        st["ci"] = st.get("ci", 0) + 1
        save_state(st)
        write_best(st, cfg)
        write_summary(st, cfg)


def finish(st, cfg):
    st["phase"] = "done"
    save_state(st)
    write_best(st, cfg)
    write_summary(st, cfg)
    systemctl("disable", RUN_UNIT)
    log("=" * 70)
    log("FINISHED")
    for line in summary_text(st, cfg).split("EVERY TEST")[0].splitlines():
        if line.strip():
            log("  " + line)
    log(f"Saved to {BEST}; table in {SUMMARY}. Every card is on its chosen result until the "
        f"next reboot. `install-apply` keeps it, or copy clock/voltage into HiveOS.")
    log("=" * 70)


# ---------------------------------------------------------------- commands
def parse_cards(spec, cards):
    if spec in (None, "", "all"):
        return cards
    out = []
    for tok in spec.split(","):
        tok = tok.strip()
        if re.match(r"^\d+$", tok):
            out.append(cards[int(tok)])
        else:
            out.append(next(c for c in cards if c.bus.endswith(tok)))
    return out


def cmd_probe(a):
    cards = list_cards()
    if not cards:
        print("No amdgpu cards found.")
    for i, c in enumerate(cards):
        od = c.od()
        lim = c.limits()
        print(f"GPU {i}  {c.bus}  {c.name}  {c.vbios}")
        print(f"   perf level {c.perf_level() or '?'}, memory state {c.mclk_level()}, "
              f"curve {od['curve'] or 'NONE'}")
        print(f"   driver range: clock {lim['sclk'][0]}-{lim['sclk'][1]} MHz, "
              f"voltage {lim['volt'][0]}-{lim['volt'][1]} mV"
              + ("   [offset mode - RDNA2+, not supported]" if od.get("offset_mode") else ""))
        print(f"   now: {c.clock()} MHz, {c.volt()} mV, {c.power()} W, junction {c.junction()} C")
    url, data = find_api() if not a.api_url else (a.api_url, None)
    if url and data is None:
        try:
            data = fetch_json(url)
        except Exception as e:  # noqa: BLE001
            print(f"\nMiner API {url}: {e}")
    if not data:
        print("\nNo SRBMiner API found on ports", API_PORTS,
              "- add `--api-enable` to the flight sheet's user config (or pass --api-url).")
        return
    print(f"\nMiner API: {url}")
    for c in cards:
        gid = srb_gpu_id(data, c.bus_number())
        print(f"   {c.bus} -> SRBMiner gpu{gid if gid is not None else ' NOT FOUND'}")
    if a.verbose:
        for k, v in flatten(data):
            print(f"   {k} = {v}")
    else:
        print("   (`probe -v` prints every field the API reports)")


def cmd_start(a):
    if os.geteuid() != 0 and not os.environ.get("AMD_AT_SYSFS"):
        sys.exit("Run as root.")
    st = load_state()
    if st and st.get("phase") != "done" and not a.force:
        sys.exit("A run is already active here. `status`, `stop`, or start with --force.")
    cards = list_cards()
    if not cards:
        sys.exit("No amdgpu cards found.")
    chosen = parse_cards(a.cards, cards)
    for c in chosen:
        od = c.od()
        if od.get("offset_mode") or 2 not in od["curve"]:
            sys.exit(f"{c.bus}: no RDNA1 voltage curve in pp_od_clk_voltage "
                     f"(overdrive disabled, or not a Navi 10 card).")
    url = a.api_url
    if not url:
        url, data = find_api()
        if not url:
            sys.exit("SRBMiner API not found. Add `--api-enable` to the flight sheet user config "
                     "and restart the miner, or pass --api-url.")
    else:
        data = fetch_json(url)
    missing = [c.bus for c in chosen if srb_gpu_id(data, c.bus_number()) is None]
    if missing and not a.hr_path:
        sys.exit(f"SRBMiner API doesn't list {missing} in gpu_devices[].bus_id - run `probe -v`.")
    clocks = list(range(a.clock_min, a.clock_max + 1, a.clock_step))
    cur_v = chosen[0].current()[1]
    cfg = {"clocks": clocks, "volt_start": a.volt_start or (cur_v or 800) + a.volt_bump,
           "volt_min": a.volt_min, "volt_max": a.volt_max, "volt_step": a.volt_step,
           "volt_bump": a.volt_bump, "margin": a.margin, "crash_retries": a.crash_retries,
           "max_temp": a.max_temp, "throttle_mhz": 60,
           "warmup": a.warmup, "first_warmup": a.first_warmup, "sample": a.sample,
           "tick": a.tick, "dead_secs": a.dead_secs, "share_grace": a.share_grace,
           "max_rejects": a.max_rejects, "recover_secs": a.recover_secs,
           "max_reboots": a.max_reboots, "soak_mins": a.soak_mins, "soak_stepups": 3,
           "pick": a.pick, "min_hr": (a.min_mh or 0) * 1e6,
           "kwh_price": a.kwh_price, "rev_per_mh_day": a.rev_per_mh_day,
           "wall_overhead": a.wall_overhead, "api_url": url, "hr_path": a.hr_path}
    st = {"cfg": cfg, "ci": 0, "phase": "run", "reboots": 0, "fresh": True,
          "started": datetime.datetime.now().isoformat(timespec="seconds"),
          "cards": [{"bus": c.bus, "name": f"{c.name} {c.vbios}".strip(), "status": "pending",
                     "results": [], "levels": [], "level_i": 0, "orig": None, "cur": None}
                    for c in chosen]}
    print(f"Cards (in order): {', '.join(c.bus for c in chosen)}")
    print(f"Clock levels: {clocks[0]}..{clocks[-1]} MHz step {a.clock_step}; first level starts "
          f"at {cfg['volt_start']} mV and goes down {a.volt_step} mV per test")
    print(f"Per test: {a.warmup}s warm-up + {a.sample}s sample; soak {a.soak_mins} min; "
          f"pick = {a.pick}")
    if not a.yes and input("Start tuning now? [y/N] ").strip().lower() != "y":
        return
    for p in (STATE, BEST, CSV_FILE, SUMMARY):
        if os.path.exists(p) and a.force:
            os.replace(p, p + ".old")
    save_state(st)
    systemctl("disable", "--now", APPLY_UNIT)      # an apply service would fight the run
    if a.foreground:
        cmd_run(argparse.Namespace(delay=0))
        return
    start_service()
    print(f"Started. Follow it with:  tail -f {LOG}")


def install_unit(unit, desc, cmd, delay):
    path = os.path.join(UNIT_DIR, unit)
    with open(path, "w") as f:
        f.write(f"""[Unit]
Description={desc}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=-/etc/environment
Environment=PATH=/hive/bin:/hive/sbin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart={cmd} --delay {delay}
TimeoutStartSec=infinity
Restart=no
KillMode=process

[Install]
WantedBy=multi-user.target
""")
    systemctl("daemon-reload")


def cmd_status(_a):
    st = load_state()
    if not st:
        sys.exit("No run here.")
    cs = current_card(st)
    print(f"Run phase: {st.get('phase')}" + (f"  ({st['abort']})" if st.get("abort") else ""))
    for c in st["cards"]:
        print(f"  {c['bus']}  {c['status']:<8} levels {len(c['levels'])}  tests {len(c['results'])}")
    ip = st.get("in_progress")
    if ip:
        el = int(time.time() - ip["started"])
        print(f"Testing now: {ip['bus']} {ip['clock']} MHz @ {ip['volt']} mV "
              f"({el}s of {ip['warm'] + ip['sample']}s)")
    if cs:
        for r in cs["results"][-8:]:
            print("   " + (f"{r['clock']} @ {r['volt']}: {fmt_hr(r['hashrate'])} "
                          f"{r['power']} W {fmt_eff(r['eff'])}" if r["stable"]
                          else f"{r['clock']} @ {r['volt']}: FAIL {r.get('reason')}"))


def cmd_report(_a):
    st = load_state()
    if not st:
        sys.exit("No run here.")
    print(summary_text(st, st["cfg"]))


def cmd_stop(_a):
    st = load_state()
    if not st:
        sys.exit("No run here.")
    systemctl("stop", RUN_UNIT)
    systemctl("stop", "amd-autotune-first")
    systemctl("disable", RUN_UNIT)
    cs = current_card(st)
    if cs and cs.get("orig"):
        try:
            Card(cs["bus"]).restore(cs["orig"])
            log(f"Stopped. {cs['bus']} is back on its starting settings.")
        except Exception as e:  # noqa: BLE001
            log(f"Stopped, but could not restore {cs['bus']}: {e}")
    st["in_progress"] = None
    st["phase"], st["abort"] = "done", st.get("abort") or "stopped by user"
    save_state(st)
    write_best(st, st["cfg"])
    write_summary(st, st["cfg"])


def start_service():
    install_unit(RUN_UNIT, "AMD GPU autotune (resumes after reboot)",
                 f"{sys.executable} {SCRIPT} run", delay=120)
    systemctl("enable", RUN_UNIT)
    if not os.environ.get("AMD_AT_NO_SYSTEMD"):
        # first start right away; the 120 s delay is only for starts after a reboot
        sh(["systemd-run", "--unit", "amd-autotune-first", "--collect",
            sys.executable, SCRIPT, "run"], timeout=30)


def cmd_resume(_a):
    st = load_state()
    if not st:
        sys.exit("No run here.")
    if current_card(st) is None:
        sys.exit("Every card in this run is finished - nothing to resume. "
                 "Use `start --force` for a new run.")
    cs = current_card(st)
    if cs.get("status") == "done":
        st["ci"] = st.get("ci", 0) + 1
    st["phase"], st["abort"], st["reboots"] = "run", None, 0
    save_state(st)
    start_service()
    print(f"Resumed. tail -f {LOG}")


def apply_best(pick):
    best = json.load(open(BEST))
    done = []
    for bus, b in best.items():
        key = pick or b.get("chosen", "eff")
        r = b.get(key) or b.get("eff")
        if not r:
            continue
        card = Card(bus)
        card.apply(r["clock"], r["volt"], (b.get("orig") or {}).get("mclk_level"))
        done.append((card, r, b))
        log(f"Applied {bus}: {r['clock']} MHz @ {r['volt']} mV ({key})")
    return done


def cmd_apply(a):
    if getattr(a, "delay", 0):
        time.sleep(a.delay)
    if not os.path.exists(BEST):
        sys.exit("No amd-best.json yet.")
    done = apply_best(a.pick)
    while a.watch:
        time.sleep(30)
        for card, r, b in done:
            try:
                if card.current() != (r["clock"], r["volt"]):
                    card.apply(r["clock"], r["volt"], (b.get("orig") or {}).get("mclk_level"))
                    log(f"{card.bus} was changed by something else - re-applied")
            except Exception as e:  # noqa: BLE001
                log(f"apply watch error on {card.bus}: {e}")


def cmd_install_apply(a):
    if not os.path.exists(BEST):
        sys.exit("No amd-best.json yet - finish a run first.")
    pick = f" --pick {a.pick}" if a.pick else ""
    install_unit(APPLY_UNIT, "Apply AMD autotune results",
                 f"{sys.executable} {SCRIPT} apply --watch{pick}", delay=120)
    systemctl("enable", APPLY_UNIT)
    systemctl("start", "--no-block", APPLY_UNIT)
    print(f"Installed {APPLY_UNIT}: amd-best.json is applied 2 minutes after every boot "
          f"and kept applied.")


def cmd_uninstall(_a):
    for u in (RUN_UNIT, APPLY_UNIT):
        systemctl("disable", "--now", u)
        try:
            os.remove(os.path.join(UNIT_DIR, u))
        except OSError:
            pass
    systemctl("daemon-reload")
    print("Removed amd-autotune services.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("probe")
    pr.add_argument("-v", "--verbose", action="store_true")
    pr.add_argument("--api-url")
    s = sub.add_parser("start")
    s.add_argument("--cards", default="all", help="all, or HiveOS GPU numbers 0,1,2 / bus 03:00.0")
    s.add_argument("--clock-min", type=int, default=1350)
    s.add_argument("--clock-max", type=int, default=1800)
    s.add_argument("--clock-step", type=int, default=50)
    s.add_argument("--volt-start", type=int, help="first level's start mV (default: current + bump)")
    s.add_argument("--volt-min", type=int, default=650, help="never go below (driver floor also applies)")
    s.add_argument("--volt-max", type=int, default=950)
    s.add_argument("--volt-step", type=int, default=10)
    s.add_argument("--volt-bump", type=int, default=30, help="mV added when moving up one clock level")
    s.add_argument("--margin", type=int, default=20, help="mV kept above a voltage that kept crashing")
    s.add_argument("--crash-retries", type=int, default=1)
    s.add_argument("--max-temp", type=int, default=95, help="junction C that stops the climb")
    s.add_argument("--warmup", type=int, default=30)
    s.add_argument("--first-warmup", type=int, default=120)
    s.add_argument("--sample", type=int, default=180)
    s.add_argument("--tick", type=float, default=5)
    s.add_argument("--dead-secs", type=int, default=45)
    s.add_argument("--share-grace", type=int, default=120)
    s.add_argument("--max-rejects", type=int, default=2)
    s.add_argument("--recover-secs", type=int, default=240)
    s.add_argument("--max-reboots", type=int, default=3)
    s.add_argument("--soak-mins", type=float, default=20, help="0 = no soak")
    s.add_argument("--pick", choices=["eff", "speed", "profit"], default="eff")
    s.add_argument("--min-mh", type=float, help="with --pick eff: ignore results below this MH/s")
    s.add_argument("--kwh-price", type=float, help="USD per kWh (enables profit pick)")
    s.add_argument("--rev-per-mh-day", type=float, help="USD per MH/s per day (enables profit pick)")
    s.add_argument("--wall-overhead", type=float, default=20, help="W per card on top of sensor power")
    s.add_argument("--api-url")
    s.add_argument("--hr-path", help="override, e.g. algorithms.0.hashrate.gpu.gpu{gpu}")
    s.add_argument("--foreground", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--delay", type=int, default=0)
    sub.add_parser("status")
    sub.add_parser("report")
    sub.add_parser("stop")
    sub.add_parser("resume")
    ap = sub.add_parser("apply")
    ap.add_argument("--pick", choices=["eff", "speed", "profit"])
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--delay", type=int, default=0)
    ia = sub.add_parser("install-apply")
    ia.add_argument("--pick", choices=["eff", "speed", "profit"])
    sub.add_parser("uninstall")
    a = p.parse_args()
    {"probe": cmd_probe, "start": cmd_start, "run": cmd_run, "status": cmd_status,
     "report": cmd_report, "stop": cmd_stop, "resume": cmd_resume, "apply": cmd_apply,
     "install-apply": cmd_install_apply, "uninstall": cmd_uninstall}[a.cmd](a)


if __name__ == "__main__":
    main()

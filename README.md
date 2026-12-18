# AMD-Autotune: RX 5700 / 5700 XT / 5600 XT (RDNA1) on HiveOS

`amd_autotune.py` is the AMD companion to
[hiveos-gpu-autotune](https://github.com/d57heinz/hiveos-gpu-autotune) (NVIDIA).
It uses the same approach:
one card at a time while the rest of the rig keeps mining, retry a crash once
before believing it, recover by itself, carry on after reboots, and finish with a
table and a best file. The knobs are different, though. Navi cards have no clock
offset to raise. On a Navi card, efficiency comes from the **core clock** and the
**voltage** the card runs that clock at.

Developed for SRBMiner-Multi (Quantus) on RX 5700 XT. Tested against a simulated
rig (fake amdgpu sysfs, SRBMiner API and kernel log). **Not yet run on real
cards.** Run `probe` first and watch the first few tests.

> **Use at your own risk.** It deliberately undervolts cards until they crash and
> can reboot the rig by itself.

## What it does

For every core clock level (default **1350 → 1800 MHz in 50 MHz steps**, lowest
first):

1. Lock the card's clock at that level.
2. Start the voltage high and lower it **10 mV per test** until a voltage **crashes
   twice in a row** (one retry rules out flukes) or the floor is reached.
3. The level's result is the lowest stable voltage that stays **20 mV above** the
   voltage that kept crashing.
4. The next level starts **30 mV above** this level's result and searches down
   again.

The climb stops early when a clock has no stable voltage, needs more than
`--volt-max` (950 mV), the card can't hold the clock (power or thermal limit), or
the junction temperature reaches `--max-temp` (95 °C).

**Soak.** The chosen setting then runs for 20 minutes. If it fails, the voltage
goes up 10 mV and the soak repeats, up to 3 times.

**Each test** is a 30 s warm-up plus a 180 s sample (120 s warm-up after any
restart). A test **fails** if:

- the kernel logs an amdgpu error for that card (ring timeout, page fault, GPU reset)
- SRBMiner loses the card's hashrate
- there are more than 2 rejected shares
- no share is accepted

**Picks.** Every card gets three picks, all stored in `amd-best.json`:

- **eff**: best MH/W
- **speed**: highest MH/s
- **profit**: best $/day at the wall. Only with `--kwh-price` and `--rev-per-mh-day`.
  `--wall-overhead` (default 20 W) is added to the sensor power, because the
  5700 XT sensor reads chip power only.

`--pick` chooses which one is applied and soaked.

## What it touches

Only `pp_od_clk_voltage` of the card being tuned:

- `s 1 <MHz>`: the top core clock
- `vc 2 <MHz> <mV>`: the top voltage curve point. The lower curve points are kept
  at or below it.
- `c`: commit

If a commit moves the card's memory DPM state, the tool sets it back to the state
HiveOS gave the card. Memory clocks, fans and power caps are never changed. Power
is read from hwmon `power1_average`, the same number HiveOS shows.

When a card finishes, it is left on its chosen result and the next card starts.
After a crash, the card goes back to exactly the overdrive table it had at the
start (your HiveOS settings) and the miner is restarted. A Navi hang usually
needs a reboot: the rig reboots, HiveOS applies its own OC at boot, and the
service continues 2 minutes later.

## Setup

1. **SRBMiner API.** HiveOS already reads it to show hashrates, so it's usually on.
   `probe` will tell you. If it isn't, add `--api-enable` to the flight sheet's User
   Config.
2. **Keep your HiveOS OC** (e.g. 1400 / 750, memory state 1) as the safe starting
   point. The tool works on top of it and goes back to it after every crash.
3. **Voltage floor.** The driver only accepts voltages inside the card's overdrive
   range. On a stock power table that is often 750 mV or more. `probe` shows the
   range. To search lower, enable HiveOS's **aggressive undervolting** for these
   cards first, so the lower range shows up in `probe`.

```bash
git clone https://github.com/d57heinz/AMD-Autotune.git /home/user/amd-autotune
cd /home/user/amd-autotune
python3 amd_autotune.py probe            # cards, overdrive ranges, SRBMiner mapping
python3 amd_autotune.py start --cards 0  # one card first, watch it
tail -f amd-autotune.log
```

Then the whole rig:

```bash
python3 amd_autotune.py start --force             # all cards in PCI order (= HiveOS GPU 0..N)
python3 amd_autotune.py start --cards 1,2,5 --force
```

**Time.** About 4–6 tests per clock level × 3.5 min each, so roughly **3 hours per
card** at default settings, plus the soak. To go faster, shorten the range or
take bigger steps: `--clock-max 1700 --clock-step 100`.

## Checking on it and using the result

```bash
python3 amd_autotune.py status          # cards, test count, test running now
python3 amd_autotune.py report          # per-level table and best picks per card
python3 amd_autotune.py stop            # stop; current card back to its starting settings
python3 amd_autotune.py resume
python3 amd_autotune.py apply --pick speed      # switch every card to its fastest result
python3 amd_autotune.py install-apply --pick eff  # apply at every boot and keep it applied
python3 amd_autotune.py uninstall
```

To use a result in HiveOS directly instead, enter its clock as **Core Clock** and
its voltage as **Core Voltage**. Then check with
`cat /sys/class/drm/card*/device/pp_od_clk_voltage` that HiveOS produced the same
top curve point. HiveOS's VDD field and the curve point may not map one-to-one on
every BIOS.

## Options

| Option | Default | What it does |
|---|---|---|
| `--cards` | all | HiveOS GPU numbers (`0,1,2`) or bus (`03:00.0`) |
| `--clock-min/max/step` | 1350 / 1800 / 50 | Clock levels to test |
| `--volt-start` | current + 30 | First level's start voltage |
| `--volt-min` / `--volt-max` | 650 / 950 | Search limits (the driver range also applies) |
| `--volt-step` / `--volt-bump` / `--margin` | 10 / 30 / 20 | mV per step / added per clock level / kept above a crash |
| `--max-temp` | 95 | Junction °C that stops the climb |
| `--warmup / --first-warmup / --sample` | 30 / 120 / 180 | Test timing (s) |
| `--soak-mins` | 20 | Soak length; 0 = no soak |
| `--pick` | eff | eff, speed or profit |
| `--min-mh` | – | With `eff`: ignore results below this MH/s |
| `--kwh-price`, `--rev-per-mh-day`, `--wall-overhead` | –, –, 20 | Profit pick |
| `--api-url`, `--hr-path` | auto | Miner API overrides (`probe -v` lists every field) |
| `--foreground` | off | Run in the terminal instead of as a service |

## Files

| File | Contents |
|---|---|
| `amd-state.json` | The run: every card, its starting overdrive table and every result |
| `amd-autotune.log` | Everything it did |
| `amd-results.csv` | Every test |
| `amd-summary.txt` | Per-level table per card |
| `amd-best.json` | eff / speed / profit pick per card, plus each card's starting table |

These don't overlap with the NVIDIA tool's files, so both tools can share a folder.

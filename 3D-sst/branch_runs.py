#!/usr/bin/env python3
"""
branch_runs.py -- start SST runs from a finished ramp run.

A ramp run (run_transient.py --deck sst, heater off) ends at t = Tramp with the
tape in its ramp-end state. A branch copies that run directory to a new label
and continues it with run_transient.py --resume plus new flags, so every branch
reuses the same, already computed ramp. The ramp's own inputs (ratio, ramp
rate, ramp start, ramp dt, t0, dt scale) are read from its status.json and
passed again unchanged, so the step script rebuilds the same ramp schedule.

Modes
  edge  quench-edge search for a heater pulse at one ramp: heater power is
        doubled/halved until one run quenches and one recovers, then bisected
        geometrically, up to --max-runs runs. Prints and writes the bracket.
  one   one branch with whatever extra run_transient.py flags follow "--"
        (e.g. a cooling-loss run). --trigger-after sets the trigger time.

Outcome of a branch, from status.json and transient_sst.csv:
  quench     status "runaway" (Tmax passed --runaway-tmax).
  recover    reached tEnd with Tmax below Tcs, the current-sharing temperature
             at this current (Ic(Tcs) = ratio * Ic(t0), from
             data/sst_icw_robinson.txt). Below Tcs nothing is resistive any
             more, so the tape can only cool from there.
  undecided  reached tEnd with Tmax still at or above Tcs. In edge mode such a
             run is extended once by --extend s (resumed with a longer hold).
             Still undecided after that: counted as quench for the bisection
             (the edge is at or below that power) and flagged in the output.
  failed     any other status (crashed, init_failed, ...). Stops the search.

Run from anywhere; paths are relative to this file. Example (0.9 Ic ramp):
  python3 branch_runs.py edge --ramp-dir runs_ramp/ramp_r0p9 \
      --base-dir runs_pilot --prefix edge_r0p9 --p0 1.0
  python3 branch_runs.py one --ramp-dir runs_ramp/ramp_r0p9 \
      --base-dir runs_cool --label cool_r0p9_rise1 --trigger-after 0.5 \
      --hold-time 20 -- --cool-rise 1 --cool-tau 2 --hold-dt-frac 0.05 \
      --hold-dt-max 0.5
"""
import argparse
import csv
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

SST_DIR = Path(__file__).resolve().parent
RUN_TRANSIENT = SST_DIR.parent / "3D-slit" / "electrothermal" / "run_transient.py"
ICW_TABLE = SST_DIR / "data" / "sst_icw_robinson.txt"
CKPT = "ckpt_sst.txt"
CSV_NAME = "transient_sst.csv"
# ramp inputs that must be passed again unchanged on every resume
RAMP_KEYS = [("ratio", "--ratio"), ("ramp_rate", "--ramp-rate"),
             ("ramp_start_frac", "--ramp-start-frac"), ("ramp_dt", "--ramp-dt"),
             ("t0", "--t0"), ("dt_scale", "--dt-scale")]


def load_icw():
    rows = []
    for line in ICW_TABLE.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.lstrip().startswith("#"):
            rows.append((float(parts[0]), float(parts[1])))
    return rows


def interp(xs, ys, x):
    if x <= xs[0]:
        return ys[0]
    for i in range(1, len(xs)):
        if x <= xs[i]:
            f = (x - xs[i - 1]) / (xs[i] - xs[i - 1])
            return ys[i - 1] + f * (ys[i] - ys[i - 1])
    return ys[-1]


def tcs(ratio, t0):
    """Current-sharing temperature: Ic(Tcs) = ratio * Ic(t0), IcW(T) linear
    between table points, same table and interpolation as sst_materials.idp."""
    tab = load_icw()
    ts_, ic = [r[0] for r in tab], [r[1] for r in tab]
    target = ratio * interp(ts_, ic, t0)
    lo, hi = t0, ts_[-1]
    if interp(ts_, ic, lo) <= target:
        return t0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if interp(ts_, ic, mid) > target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def ramp_info(ramp_dir: Path, overrides):
    st = ramp_dir / "status.json"
    inputs = json.loads(st.read_text()).get("inputs", {}) if st.exists() else {}
    if inputs.get("deck", "sst") != "sst":
        sys.exit(f"{ramp_dir}: not an sst run (deck={inputs.get('deck')})")
    info = {}
    for key, _ in RAMP_KEYS:
        val = overrides.get(key)
        if val is None:
            val = inputs.get(key)
        if val is None:
            sys.exit(f"{ramp_dir}: no '{key}' in status.json inputs; pass --{key.replace('_', '-')}")
        info[key] = float(val)
    with (ramp_dir / CKPT).open() as f:
        info["t_ckpt"] = float(f.readline())
    return info


def read_rows(csv_path: Path):
    rows = {}
    with csv_path.open() as f:
        for r in csv.DictReader(f):
            rows[float(r["t"])] = float(r["Tmax"])  # duplicate t: keep the last
    return sorted(rows.items())


def branch(args, info, label, flags, hold_time, log):
    """Copy the ramp to <base-dir>/<label> (once) and resume it with flags."""
    dest = SST_DIR / args.base_dir / label
    if dest.exists() and not (dest / "branch.json").exists():
        sys.exit(f"{dest} exists but is not a branch run -- refusing to touch it")
    if not dest.exists():
        shutil.copytree(args.ramp_dir, dest)
        (dest / "status.json").unlink(missing_ok=True)
        (dest / "branch.json").write_text(json.dumps(
            {"parent": str(args.ramp_dir.resolve()), "parent_t": info["t_ckpt"],
             "flags": flags}, indent=2))
    cmd = [sys.executable, str(RUN_TRANSIENT), "--deck", "sst", "--label", label,
           "--base-dir", args.base_dir, "--resume", "--hold-time", str(hold_time),
           "--runaway-tmax", str(args.runaway_tmax)]
    for key, flag in RAMP_KEYS:
        cmd += [flag, repr(info[key])]
    if args.freefem_bin:
        cmd += ["--freefem-bin", args.freefem_bin]
    cmd += flags
    log(f"$ {' '.join(cmd)}")
    with (dest / "driver_stdout.log").open("a") as out:
        rc = subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT).returncode
    status = json.loads((dest / "status.json").read_text()) if (dest / "status.json").exists() else {}
    return dest, rc, status


def judge(dest, status, t_trigger, t_cs):
    s = status.get("status", "missing")
    rows = read_rows(dest / CSV_NAME)
    pre = [T for t, T in rows if t <= t_trigger + 1e-9]
    post = [(t, T) for t, T in rows if t > t_trigger + 1e-9]
    t_pre = pre[-1] if pre else rows[0][1]
    peak_t, peak = max(post, key=lambda r: r[1]) if post else (None, None)
    t_end, T_end = rows[-1]
    if s in ("runaway", "runaway_before_pulse"):
        verdict = "quench"
    elif s.startswith("reached_end") or s in ("max_steps_exceeded", "wall_budget_exceeded"):
        verdict = "recover" if T_end < t_cs else "undecided"
    else:
        verdict = "failed"
    return {"verdict": verdict, "status": s, "Tmax_pre": t_pre, "Tmax_peak": peak,
            "t_peak_after_trigger": None if peak_t is None else peak_t - t_trigger,
            "t_end": t_end, "Tmax_end": T_end, "Tcs": t_cs}


def plabel(prefix, p):
    return f"{prefix}_P{p:.4g}".replace(".", "p").replace("-", "m")


def mode_edge(args, info, log):
    t_cs = tcs(info["ratio"], info["t0"])
    t_on = info["t_ckpt"] + args.trigger_after
    log(f"ratio={info['ratio']} t_ckpt={info['t_ckpt']} Tcs={t_cs:.3f} K heater at t={t_on}")
    lo = hi = None
    p = args.p0
    results = []
    for _ in range(args.max_runs):
        if not (args.p_min <= p <= args.p_max):
            log(f"power {p} W outside [{args.p_min}, {args.p_max}] -- stopping")
            break
        label = plabel(args.prefix, p)
        flags = ["--heater-power", repr(p), "--heater-t", repr(t_on),
                 "--heater-dur", repr(args.heater_dur), "--heater-x", repr(args.heater_x),
                 "--heater-z", repr(args.heater_z), "--heater-size", repr(args.heater_size)]
        dest, rc, st = branch(args, info, label, flags, args.hold_time, log)
        res = judge(dest, st, t_on, t_cs)
        if res["verdict"] == "undecided" and args.extend > 0:
            log(f"{label}: undecided (Tmax_end={res['Tmax_end']:.3f} >= Tcs) -- extending {args.extend} s")
            dest, rc, st = branch(args, info, label, flags, args.hold_time + args.extend, log)
            res = judge(dest, st, t_on, t_cs)
            res["extended"] = True
        res.update({"label": label, "P": p, "E": p * args.heater_dur})
        results.append(res)
        log(f"{label}: P={p:.4g} W E={1e3 * p * args.heater_dur:.4g} mJ -> {res['verdict']} "
            f"(status={res['status']}, peak={res['Tmax_peak']}, end={res['Tmax_end']:.3f})")
        if res["verdict"] == "failed":
            log("run failed -- stopping this search; look at its run.log")
            break
        if res["verdict"] in ("quench", "undecided"):
            hi = p if hi is None else min(hi, p)
        else:
            lo = p if lo is None else max(lo, p)
        if lo is None:
            p = hi / 2.0
        elif hi is None:
            p = lo * 2.0
        elif hi / lo <= args.tol:
            break
        else:
            p = math.sqrt(lo * hi)
    summary = {"ratio": info["ratio"], "t0": info["t0"], "Tcs": t_cs,
               "heater": {"t_after_ramp": args.trigger_after, "dur": args.heater_dur,
                          "x": args.heater_x, "z": args.heater_z, "size": args.heater_size},
               "P_recover_max": lo, "P_quench_min": hi,
               "E_edge_mJ": None if (lo is None or hi is None)
               else 1e3 * math.sqrt(lo * hi) * args.heater_dur,
               "runs": results}
    out = SST_DIR / args.base_dir / f"{args.prefix}_edge.json"
    out.write_text(json.dumps(summary, indent=2))
    log(f"bracket: recover <= {lo} W, quench >= {hi} W -> {out}")


def mode_one(args, info, log, extra):
    t_cs = tcs(info["ratio"], info["t0"])
    t_on = info["t_ckpt"] + args.trigger_after
    flags = [f.replace("{TRIGGER}", repr(t_on)) for f in extra]
    if "--cool-rise" in flags and "--cool-t" not in flags:
        flags += ["--cool-t", repr(t_on)]
    dest, rc, st = branch(args, info, args.label, flags, args.hold_time, log)
    res = judge(dest, st, t_on, t_cs)
    res.update({"label": args.label, "flags": flags, "trigger_t": t_on})
    (dest / "branch_result.json").write_text(json.dumps(res, indent=2))
    log(f"{args.label}: {res['verdict']} (status={res['status']}, Tcs={t_cs:.3f}, "
        f"peak={res['Tmax_peak']}, end={res['Tmax_end']:.3f})")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mode", choices=["edge", "one"])
    p.add_argument("--ramp-dir", type=Path, required=True,
                   help="finished sst ramp run directory (has ckpt_sst.txt, status.json)")
    p.add_argument("--base-dir", required=True,
                   help="where branches go, relative to 3D-sst/ (run_transient --base-dir)")
    p.add_argument("--freefem-bin", default=None)
    p.add_argument("--hold-time", type=float, default=1.5,
                   help="run_transient --hold-time, s after the trigger window (default 1.5)")
    p.add_argument("--runaway-tmax", type=float, default=900.0)
    p.add_argument("--trigger-after", type=float, default=0.05,
                   help="trigger time in s after the ramp checkpoint (default 0.05)")
    for key, _ in RAMP_KEYS:
        p.add_argument("--" + key.replace("_", "-"), type=float, default=None,
                       help="override the ramp's own status.json value (normally leave unset)")
    # edge mode
    p.add_argument("--prefix", default=None, help="edge: label prefix, e.g. edge_r0p9")
    p.add_argument("--p0", type=float, default=1.0, help="edge: first heater power, W")
    p.add_argument("--max-runs", type=int, default=6)
    p.add_argument("--tol", type=float, default=1.1, help="edge: stop when P_hi/P_lo <= tol")
    p.add_argument("--p-min", type=float, default=1e-3)
    p.add_argument("--p-max", type=float, default=100.0)
    p.add_argument("--extend", type=float, default=3.0,
                   help="edge: extra hold in s for an undecided run, once (0 = off)")
    p.add_argument("--heater-dur", type=float, default=0.01)
    p.add_argument("--heater-x", type=float, default=0.1)
    p.add_argument("--heater-z", type=float, default=0.002)
    p.add_argument("--heater-size", type=float, default=2e-3)
    # one mode
    p.add_argument("--label", default=None, help="one: branch label")
    argv = sys.argv[1:]
    extra = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    args = p.parse_args(argv)
    if not args.ramp_dir.is_absolute():
        args.ramp_dir = (Path.cwd() / args.ramp_dir).resolve()
    overrides = {key: getattr(args, key) for key, _ in RAMP_KEYS}
    info = ramp_info(args.ramp_dir, overrides)

    def log(msg):
        print(msg, flush=True)

    if args.mode == "edge":
        if not args.prefix:
            p.error("edge needs --prefix")
        if extra:
            p.error("edge takes no extra flags after --")
        mode_edge(args, info, log)
    else:
        if not args.label:
            p.error("one needs --label")
        mode_one(args, info, log, extra)


if __name__ == "__main__":
    main()

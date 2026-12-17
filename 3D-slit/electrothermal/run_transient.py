#!/usr/bin/env python3
"""
run_transient.py -- drives step_3d_slit_transient_diag.edp through a full
transient run at a given transport-current ratio: reinitializes the
checkpoint/CSV outputs, repeatedly re-invokes FreeFem++ (one timestep per
invocation, matching maxStepsThisRun=1 in the .edp), and stops
automatically once the current split has settled back near 50/50, a
runaway/divergence signal appears, or the script's own tEnd is reached --
instead of a human eyeballing transient_3d_slit.csv and deciding by hand.

The stop-condition thresholds below are first-pass placeholders with no
real run data to calibrate against yet -- see 3D-slit/electrothermal/CLAUDE.md.

Usage:
  python3 run_transient.py --ratio 0.70
  python3 run_transient.py --ratio 0.85 --label r0p85 --max-steps 5
"""
import argparse
import csv
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
INIT_SCRIPT = "init_3d_slit_transient_checkpoint.edp"
STEP_SCRIPT = "step_3d_slit_transient_diag.edp"
# --deck: which FreeFEM deck to drive. Each entry is (working directory,
# init script, step script, transient CSV, checkpoint). Run directories live
# under the deck's own directory. "sst" is the 4 mm SST tape without a slit
# (3D-sst/README.md at the repo root).
DECKS = {
    "slit": (SCRIPT_DIR, INIT_SCRIPT, STEP_SCRIPT,
             "transient_3d_slit.csv", "ckpt_3d_slit_transient.txt"),
    "sst": (SCRIPT_DIR.parent.parent / "3D-sst", "init_sst_checkpoint.edp",
            "step_sst_transient.edp", "transient_sst.csv", "ckpt_sst.txt"),
}
TRANSIENT_CSV = "transient_3d_slit.csv"

# Same set analyze_sweep_hdf5.py already uses to exclude a run's physics
# from cross-ratio plots -- these are the statuses with no trustworthy
# result at all (crashed, never started, garbage numbers), as opposed to
# a legitimate-if-unwanted terminal outcome (settled/runaway/reached_end_*/
# plateaued_off_parity/max_steps_exceeded). Kept in sync manually since
# they're separate files with separate purposes (plotting vs. process
# exit code) -- update both if this list ever changes.
RETRY_WORTHY_STATUSES = {"crashed", "init_failed", "numerical_divergence", "no_data"}

DEFAULT_RUNAWAY_TMAX = 900.0
DEFAULT_DEVIATION_EPS = 0.01
DEFAULT_RECOVER_EPS = 0.002
DEFAULT_RECOVER_HOLD_TIME = 0.1
# Real bug caught by inspecting a "settled" result's own Tmax (ratio=0.91,
# 20A/s ramp sweep): fracLeft can return to ~0.5 not because the quench
# recovered, but because BOTH sides have gone symmetrically resistive in a
# full-tape thermal runaway -- Tmax was 870K (climbing ~650K/s, nowhere
# near turning over) when the deviation-only check declared "settled".
# 90.0 = Tc (matches plot_slit_transient.py's --tc default and the REBCO
# Tc used throughout this repo) -- every genuine recovery seen in real
# data so far has stayed under ~85K; anything at/above Tc is definitely
# non-superconducting and not a safe "settled" state regardless of how
# symmetric the current split looks.
DEFAULT_SETTLE_TMAX_MAX = 90.0
DEFAULT_MAX_STEPS = 500
# Calibrated against a real run (ratio=0.70): deviation relaxed smoothly
# from a peak of ~0.474 to ~0.016 with a decay time constant of ~0.75s,
# still clearly converging (slope ~0.013/s) at tEnd -- nowhere near flat.
# trend-eps is set well below that so a genuinely-still-converging run
# like that one is never misclassified as plateaued.
DEFAULT_TREND_WINDOW = 0.3
DEFAULT_TREND_EPS = 0.001
# First-pass value, not yet calibrated against real mesh-build-vs-solve
# profiling data (see CLAUDE.md) -- amortizes the mesh-rebuild-per-invocation
# cost (the mesh is rebuilt from scratch on every FreeFEM process launch)
# across this many physical timesteps per invocation instead of just 1.
# Safe regardless of the exact value: the .edp now checkpoints after every
# physical step, not once per invocation, so crash-safety/--resume behavior
# is unaffected by raising this.
DEFAULT_STEPS_PER_INVOCATION = 20
# 0.0 is a sentinel meaning "use the .edp's original fixed 0.5s ramp
# duration" -- set >0 (target A/s) to derive Tramp = I0Target/ramp_rate
# instead, for the collaborator-requested slow-ramp scenario.
DEFAULT_RAMP_RATE = 0.0
DEFAULT_RAMP_DT = 0.05
# dt used for whatever portion of the ramp already has I0(t) above Ic --
# see step_3d_slit_transient_diag.edp's rampDtAboveIc comment. Only
# matters once currentRatio>1 (I0(t) crosses Ic during the ramp itself);
# for ratio<=1 this has no effect regardless of its value. 0.002 matches
# the .edp's own default and the pulse phase's resolution.
DEFAULT_RAMP_DT_ABOVE_IC = 0.002
DEFAULT_MAX_STEP_RISE = 500.0
DEFAULT_MAX_BISECTIONS = 10
DEFAULT_MAX_JC_FRAC_CHANGE = 0.05
# 13.0 matches the .edp's own default (the original heater-pulse scenario);
# 0.0 disables the heater pulse entirely for a pure-ramp sweep -- see
# step_3d_slit_transient_diag.edp's heaterPower comment / CLAUDE.md.
DEFAULT_HEATER_POWER = 13.0
# K. Bath / cold-end temperature, forwarded as -tzero to BOTH the init and
# step scripts (they must agree; the step script asserts it at t=0). Ic --
# and therefore what --ratio means -- is evaluated at this temperature.
# Ported from Bfield/run_bfield_transient.py for the I* surrogate sweep.
DEFAULT_T0 = 77.0
# None = no limit (prior behavior). Ported from Bfield/run_bfield_transient.py:
# a run past this wall-clock budget stops cleanly with the non-retry-worthy
# status "wall_budget_exceeded" (exit 0) instead of being killed by the
# pool's own ~20h cap and then blindly retried by sweep.sub's hold/release
# policy -- see Bfield/CLAUDE.md's 2026-10-07 incident.
DEFAULT_MAX_WALL_SECONDS = None
# Post-ramp hold, forwarded as -holdtime/-holddtfrac/-holddtmax/-holdmaxrise.
# Defaults reproduce the .edp's original fixed 1.5 s hold at dt=0.02 (the
# hold controller is off when hold_dt_frac=0) -- see the .edp's holdTime
# comment. For long holds: e.g. --hold-time 30 --hold-dt-frac 0.05
# --hold-dt-max 1.0 (log-spaced steps, ~100 hold steps instead of ~1500).
DEFAULT_HOLD_TIME = 1.5
DEFAULT_HOLD_DT_FRAC = 0.0
DEFAULT_HOLD_DT_MAX = 0.02
DEFAULT_HOLD_MAX_RISE = 5.0
# Ramp start current as a fraction of Ic(T0), forwarded as -rampstartfrac.
# 0 = original ramp from 0 A. With e.g. 0.5 plus a real --ramp-dt (not the
# 999 "collapse the below-Ic ramp" trick), the 0.5..1.0 Ic stretch is
# actually stepped and recorded -- see the .edp's rampStartFrac comment.
DEFAULT_RAMP_START_FRAC = 0.0
# Multiplies the step script's fixed pulse/hold dt (forwarded as -dtscale); 1 = original.
DEFAULT_DT_SCALE = 1.0


def ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_label(ratio):
    # "0.70" -> "r0p70"; avoids dots, which are awkward in tar/rsync/glob
    # patterns for the eventual colleague handoff.
    s = f"{ratio:.4f}".rstrip("0").rstrip(".")
    return "r" + s.replace(".", "p").replace("-", "neg")


def freefem_binary(freefem_bin=None):
    # Resolution order: explicit --freefem-bin flag, then FREEFEM_BIN env var
    # (handy to export once rather than pass every invocation), then PATH.
    # Needed because FreeFEM installs are commonly a from-source/home-directory
    # build on remote/cluster machines, not something on $PATH.
    candidate = freefem_bin or os.environ.get("FREEFEM_BIN") or shutil.which("FreeFem++")
    if candidate is None:
        sys.exit("FreeFem++ not found -- pass --freefem-bin /path/to/FreeFem++, "
                 "set FREEFEM_BIN, or add it to PATH.")
    return candidate


def reinit_run_dir(run_dir: Path, force: bool):
    if run_dir.exists():
        if force:
            shutil.rmtree(run_dir)
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = run_dir.parent / f"{run_dir.name}.bak.{stamp}"
            run_dir.rename(backup)
            print(f"[run_transient] existing {run_dir} moved aside to {backup}")
    run_dir.mkdir(parents=True, exist_ok=True)


def run_freefem(script_name, extra_args, log_fh, freefem_bin=None, work_dir=SCRIPT_DIR):
    exe = freefem_binary(freefem_bin)
    cmd = [exe, "-nw", script_name] + extra_args
    header = f"{ts()} $ {' '.join(cmd)}\n"
    print(header, end="", flush=True)
    log_fh.write(header)
    log_fh.flush()
    # Stream output live (mesh build + a single timestep solve costs minutes
    # here, not seconds) instead of buffering it all until the process exits
    # -- a silent multi-minute wait is indistinguishable from a real hang.
    proc = subprocess.Popen(cmd, cwd=work_dir, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
    for line in proc.stdout:
        print(line, end="", flush=True)
        log_fh.write(line)
        log_fh.flush()
    proc.wait()
    return proc.returncode


def read_last_row(csv_path: Path):
    if not csv_path.exists():
        return None
    with csv_path.open() as f:
        rows = list(csv.reader(f))
    if len(rows) < 2:
        return None
    header, last = rows[0], rows[-1]
    return dict(zip(header, last))


def classify_trend(trend_buffer, trend_eps):
    # trend_buffer holds (t, deviation) pairs spanning the last
    # trend-window seconds. Slope of deviation (not fracLeft directly) so
    # sign is unambiguous regardless of which side the split leans toward.
    if len(trend_buffer) < 2:
        return None
    t0, d0 = trend_buffer[0]
    t1, d1 = trend_buffer[-1]
    if t1 - t0 <= 0:
        return None
    slope = (d1 - d0) / (t1 - t0)
    if abs(slope) < trend_eps:
        return "plateaued"
    return "diverging" if slope > 0 else "converging"


def finalize(status_path, log_fh, label, ratio, status, row, n_steps, start_time,
             trend=None, meta=None):
    elapsed = time.monotonic() - start_time
    summary = {
        "label": label,
        "ratio": ratio,
        "status": status,
        "n_steps": n_steps,
        "wall_clock_seconds": round(elapsed, 1),
        "final_t": float(row["t"]) if row else None,
        "final_Tmax": float(row["Tmax"]) if row else None,
        "final_fracLeft": float(row["fracLeft"]) if row else None,
        "trend": trend,
    }
    # Run inputs (t0, ramp_rate, heater_power, ...) so every status.json is
    # a self-describing training row for the I* surrogate dataset.
    if meta:
        summary["inputs"] = meta
    log_fh.write(f"{ts()} FINISHED status={status} n_steps={n_steps} elapsed={elapsed:.1f}s\n")
    status_path.write_text(json.dumps(summary, indent=2))
    print(f"[run_transient] label={label} ratio={ratio} -> {status} "
          f"({n_steps} steps, {elapsed:.1f}s)")
    return summary


def load_resume_state(csv_path, deviation_eps, trend_window):
    # Reconstructs what an interrupted run_one() would have been tracking
    # in memory, from the CSV rows a prior (killed) invocation already
    # wrote. recover_since is deliberately NOT reconstructed -- if the
    # split was already within recover-eps right when the process died,
    # resuming just requires observing that closeness continue for
    # recover-hold-time again, rather than trusting a state we have no
    # persisted record of. Slightly conservative, never a false positive.
    rows = []
    with csv_path.open() as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return 0, None, False, deque()
    prev_t = float(rows[-1]["t"])
    has_deviated = any(abs(float(r["fracLeft"]) - 0.5) > deviation_eps for r in rows)
    trend_buffer = deque((float(r["t"]), abs(float(r["fracLeft"]) - 0.5)) for r in rows)
    while trend_buffer and prev_t - trend_buffer[0][0] > trend_window:
        trend_buffer.popleft()
    return len(rows), prev_t, has_deviated, trend_buffer


def run_one(ratio, label, base_dir="runs", runaway_tmax=DEFAULT_RUNAWAY_TMAX,
            deviation_eps=DEFAULT_DEVIATION_EPS, recover_eps=DEFAULT_RECOVER_EPS,
            recover_hold_time=DEFAULT_RECOVER_HOLD_TIME, max_steps=DEFAULT_MAX_STEPS,
            force=False, freefem_bin=None, trend_window=DEFAULT_TREND_WINDOW,
            trend_eps=DEFAULT_TREND_EPS, resume=False,
            steps_per_invocation=DEFAULT_STEPS_PER_INVOCATION,
            ramp_rate=DEFAULT_RAMP_RATE, ramp_dt=DEFAULT_RAMP_DT,
            ramp_dt_above_ic=DEFAULT_RAMP_DT_ABOVE_IC,
            settle_tmax_max=DEFAULT_SETTLE_TMAX_MAX,
            max_step_rise=DEFAULT_MAX_STEP_RISE,
            max_bisections=DEFAULT_MAX_BISECTIONS,
            max_jc_frac_change=DEFAULT_MAX_JC_FRAC_CHANGE,
            heater_power=DEFAULT_HEATER_POWER,
            t0=DEFAULT_T0, max_wall_seconds=DEFAULT_MAX_WALL_SECONDS,
            hold_time=DEFAULT_HOLD_TIME, hold_dt_frac=DEFAULT_HOLD_DT_FRAC,
            hold_dt_max=DEFAULT_HOLD_DT_MAX, hold_max_rise=DEFAULT_HOLD_MAX_RISE,
            ramp_start_frac=DEFAULT_RAMP_START_FRAC, dt_scale=DEFAULT_DT_SCALE,
            deck="slit", heater_args=None):
    work_dir, init_script, step_script, transient_csv, ckpt_name = DECKS[deck]
    heater_args = heater_args or {}
    meta = {"deck": deck, **heater_args, "t0": t0, "ratio": ratio, "ramp_rate": ramp_rate,
            "heater_power": heater_power, "runaway_tmax": runaway_tmax,
            "settle_tmax_max": settle_tmax_max, "hold_time": hold_time,
            "hold_dt_frac": hold_dt_frac, "hold_dt_max": hold_dt_max,
            "hold_max_rise": hold_max_rise, "ramp_start_frac": ramp_start_frac,
            "ramp_dt": ramp_dt, "dt_scale": dt_scale}

    def fin(*a, **k):
        return finalize(*a, meta=meta, **k)

    run_dir = work_dir / base_dir / label
    # Forward slashes: this is a string handed to FreeFEM's ofstream/ifstream,
    # not a Python path, and this repo's target machine is Linux/remote.
    out_prefix = f"{base_dir}/{label}/"

    log_path = run_dir / "run.log"
    status_path = run_dir / "status.json"
    csv_path = run_dir / transient_csv

    if resume:
        ckpt_path = run_dir / ckpt_name
        if not ckpt_path.exists():
            sys.exit(f"--resume given but no checkpoint found at {ckpt_path} -- "
                     f"nothing to resume. Omit --resume to start fresh (this "
                     f"will move aside/delete {run_dir} as usual).")
        n_steps, prev_t, has_deviated, trend_buffer = load_resume_state(
            csv_path, deviation_eps, trend_window)
        print(f"[run_transient] resuming label={label} from t={prev_t}, "
              f"{n_steps} step(s) already recorded")
        log_mode = "a"
    else:
        reinit_run_dir(run_dir, force)
        n_steps, prev_t, has_deviated, trend_buffer = 0, None, False, deque()
        log_mode = "w"
    recover_since = None

    start_time = time.monotonic()
    with log_path.open(log_mode) as log_fh:
        log_fh.write(f"{ts()} {'resuming' if resume else 'starting'} "
                      f"ratio={ratio} label={label}\n")

        if not resume:
            rc = run_freefem(init_script, ["-outprefix", out_prefix, "-tzero", str(t0)],
                             log_fh, freefem_bin, work_dir)
            if rc != 0:
                return fin(status_path, log_fh, label, ratio, "init_failed",
                                 None, 0, start_time)

        while True:
            # Checked BEFORE starting another invocation (one invocation can
            # itself take steps_per_invocation x ~116s) -- same placement and
            # reasoning as Bfield/run_bfield_transient.py.
            if max_wall_seconds is not None and (time.monotonic() - start_time) > max_wall_seconds:
                row = read_last_row(csv_path)
                return fin(status_path, log_fh, label, ratio, "wall_budget_exceeded",
                           row, n_steps, start_time)

            rc = run_freefem(step_script, ["-ratio", str(ratio), "-outprefix", out_prefix,
                                            "-steps-per-invocation", str(steps_per_invocation),
                                            "-ramprate", str(ramp_rate), "-rampdt", str(ramp_dt),
                                            "-rampdt-aboveic", str(ramp_dt_above_ic),
                                            "-tmaxcutoff", str(runaway_tmax),
                                            "-maxsteprise", str(max_step_rise),
                                            "-maxbisections", str(max_bisections),
                                            "-maxjcfracchange", str(max_jc_frac_change),
                                            "-heaterpower", str(heater_power),
                                            "-tzero", str(t0),
                                            "-holdtime", str(hold_time),
                                            "-holddtfrac", str(hold_dt_frac),
                                            "-holddtmax", str(hold_dt_max),
                                            "-holdmaxrise", str(hold_max_rise),
                                            "-rampstartfrac", str(ramp_start_frac),
                                            "-dtscale", str(dt_scale)]
                                           + [a for k, v in heater_args.items()
                                              for a in ("-" + k, str(v))],
                              log_fh, freefem_bin, work_dir)
            # NOTE: n_steps counts FreeFEM invocations, not physical timesteps,
            # once steps_per_invocation > 1 -- each invocation now advances up
            # to `steps_per_invocation` real timesteps internally (see
            # CLAUDE.md). transient_3d_slit.csv still has one row per physical
            # timestep regardless; only this counter's meaning changes.
            n_steps += 1
            if rc != 0:
                return fin(status_path, log_fh, label, ratio, "crashed",
                                 None, n_steps, start_time)

            row = read_last_row(csv_path)
            if row is None:
                return fin(status_path, log_fh, label, ratio, "no_data",
                                 None, n_steps, start_time)

            t = float(row["t"])
            tmax = float(row["Tmax"])
            frac_left = float(row["fracLeft"])
            log_fh.write(f"{ts()} step={n_steps} t={t:.6f} Tmax={tmax:.3f} "
                          f"fracLeft={frac_left:.6f}\n")
            log_fh.flush()

            # Checked BEFORE the runaway threshold: NaN/Inf comparisons against
            # a finite threshold are false in Python (and nearly everywhere
            # else), so a diverged-to-NaN run would otherwise never trip the
            # runaway check and would just spin to max_steps writing garbage.
            if any(math.isnan(v) or math.isinf(v) for v in (tmax, frac_left)):
                return fin(status_path, log_fh, label, ratio,
                                 "numerical_divergence", row, n_steps, start_time)

            if tmax > runaway_tmax:
                # prePulse (added to transient_3d_slit.csv alongside the I0
                # fix -- see CLAUDE.md) distinguishes a pure overcurrent/
                # ramp-driven runaway, where the heater never fires at all,
                # from the heater-triggered runaways this model was
                # originally built around -- seen live at ratio=1.404.
                # .get() default keeps this from KeyError-ing on a CSV
                # written before this column existed (e.g. a --resume of an
                # old run); such a row is treated as NOT pre-pulse, matching
                # this status's pre-existing (undifferentiated) behavior.
                pre_pulse = float(row.get("prePulse", 0.0)) >= 0.5
                status = "runaway_before_pulse" if pre_pulse else "runaway"
                return fin(status_path, log_fh, label, ratio, status,
                                 row, n_steps, start_time)

            deviation = abs(frac_left - 0.5)
            if deviation > deviation_eps:
                has_deviated = True

            # Both deviation AND tmax must be satisfied -- deviation alone
            # is not sufficient (see DEFAULT_SETTLE_TMAX_MAX above): a
            # symmetric full-tape runaway can pass the deviation check
            # while very much not being safe.
            if has_deviated and deviation < recover_eps and tmax < settle_tmax_max:
                if recover_since is None:
                    recover_since = t
                elif t - recover_since >= recover_hold_time:
                    return fin(status_path, log_fh, label, ratio, "settled",
                                     row, n_steps, start_time)
            else:
                recover_since = None

            # Trend of the deviation magnitude over the trailing trend-window
            # of simulated time -- used to tell "still relaxing toward parity,
            # just needs more time than tEnd allows" apart from "genuinely
            # stuck at a new, off-center equilibrium" apart from "still
            # getting worse." Deliberately separate from the strict settled
            # check above: settled needs to actually BE close to 0.5, this
            # only asks whether it's still MOVING.
            trend_buffer.append((t, deviation))
            while trend_buffer and t - trend_buffer[0][0] > trend_window:
                trend_buffer.popleft()
            trend = classify_trend(trend_buffer, trend_eps) if has_deviated else None

            # Early exit: no strict-tolerance recovery, but the trend has
            # genuinely flattened (not just slowed) -- further steps are
            # unlikely to add new information, so don't burn more wall-clock
            # time grinding out to tEnd. A still-converging run (trend==
            # "converging") never hits this; it keeps running.
            if (has_deviated and deviation >= recover_eps and trend == "plateaued"
                    and t - trend_buffer[0][0] >= trend_window):
                return fin(status_path, log_fh, label, ratio,
                                 "plateaued_off_parity", row, n_steps, start_time, trend)

            if prev_t is not None and t <= prev_t + 1e-12:
                status = "reached_end_deviated" if has_deviated else "reached_end_no_deviation"
                return fin(status_path, log_fh, label, ratio, status,
                                 row, n_steps, start_time, trend)
            prev_t = t

            if n_steps >= max_steps:
                return fin(status_path, log_fh, label, ratio,
                                 "max_steps_exceeded", row, n_steps, start_time, trend)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ratio", type=float, required=True,
                   help="Transport current ratio (I0Target = ratio * Ic)")
    p.add_argument("--label", default=None,
                   help="Run label / subdirectory name under --base-dir "
                        "(default: derived from ratio, e.g. r0p70)")
    p.add_argument("--base-dir", default="runs",
                   help="Directory (relative to this script) holding per-run "
                        "subdirectories (default: runs)")
    p.add_argument("--runaway-tmax", type=float, default=DEFAULT_RUNAWAY_TMAX,
                   help=f"Tmax (K) above which the run is declared runaway "
                        f"(default: {DEFAULT_RUNAWAY_TMAX})")
    p.add_argument("--deviation-eps", type=float, default=DEFAULT_DEVIATION_EPS,
                   help=f"|fracLeft-0.5| beyond which the split counts as "
                        f"having deviated (default: {DEFAULT_DEVIATION_EPS})")
    p.add_argument("--recover-eps", type=float, default=DEFAULT_RECOVER_EPS,
                   help=f"|fracLeft-0.5| below which the split counts as "
                        f"recovered (default: {DEFAULT_RECOVER_EPS})")
    p.add_argument("--recover-hold-time", type=float, default=DEFAULT_RECOVER_HOLD_TIME,
                   help=f"Simulated seconds the split must stay recovered "
                        f"before declaring settled (default: {DEFAULT_RECOVER_HOLD_TIME})")
    p.add_argument("--settle-tmax-max", type=float, default=DEFAULT_SETTLE_TMAX_MAX,
                   help=f"Tmax (K) must ALSO be below this for a run to be "
                        f"declared settled, not just a recovered current split "
                        f"-- a symmetric full-tape runaway can otherwise pass the "
                        f"deviation-only check (default: {DEFAULT_SETTLE_TMAX_MAX}, "
                        f"i.e. Tc)")
    p.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS,
                   help=f"Safety cap on invocations for this ratio "
                        f"(default: {DEFAULT_MAX_STEPS})")
    p.add_argument("--trend-window", type=float, default=DEFAULT_TREND_WINDOW,
                   help=f"Simulated seconds of trailing history used to classify "
                        f"a still-deviated run as converging/plateaued/diverging "
                        f"(default: {DEFAULT_TREND_WINDOW})")
    p.add_argument("--trend-eps", type=float, default=DEFAULT_TREND_EPS,
                   help=f"|d(deviation)/dt| below which the trend counts as "
                        f"plateaued rather than still converging/diverging "
                        f"(default: {DEFAULT_TREND_EPS})")
    p.add_argument("--force", action="store_true",
                   help="Delete any existing run directory for this label "
                        "instead of moving it aside")
    p.add_argument("--resume", action="store_true",
                   help="Continue an existing, interrupted run for this label in "
                        "place (e.g. after a machine reboot/maintenance killed a "
                        "prior invocation) instead of reinitializing. Requires the "
                        "run directory's checkpoint to already exist; skips the "
                        "init script and reconstructs deviation/trend state from "
                        "the existing CSV. wall_clock_seconds in status.json then "
                        "reflects only time since this resume, not the full run.")
    p.add_argument("--freefem-bin", default=None,
                   help="Path to the FreeFem++ executable (default: $FREEFEM_BIN "
                        "env var, else whatever 'FreeFem++' resolves to on PATH). "
                        "Needed when FreeFEM isn't on PATH, e.g. a from-source "
                        "build under your home directory on a remote machine.")
    p.add_argument("--steps-per-invocation", type=int, default=DEFAULT_STEPS_PER_INVOCATION,
                   help=f"Physical timesteps advanced per FreeFEM invocation, "
                        f"amortizing the mesh-rebuild cost paid on every process "
                        f"launch across this many steps (default: "
                        f"{DEFAULT_STEPS_PER_INVOCATION}). Not the same as "
                        f"--max-steps, which caps total invocations for this "
                        f"ratio as a safety net. See CLAUDE.md for the "
                        f"mesh-vs-solve profiling this should be tuned against.")
    p.add_argument("--ramp-rate", type=float, default=DEFAULT_RAMP_RATE,
                   help="Target current ramp rate in A/s (default: "
                        f"{DEFAULT_RAMP_RATE}, meaning use the .edp's original "
                        "fixed 0.5s ramp duration). >0 derives the ramp "
                        "duration as I0Target/ramp-rate instead.")
    p.add_argument("--ramp-dt", type=float, default=DEFAULT_RAMP_DT,
                   help=f"Timestep used during the ramp phase specifically "
                        f"(default: {DEFAULT_RAMP_DT}, today's exact value). "
                        f"See CLAUDE.md before coarsening this for real data.")
    p.add_argument("--ramp-dt-above-ic", type=float, default=DEFAULT_RAMP_DT_ABOVE_IC,
                   help=f"Timestep used for whatever portion of the ramp already has I0(t) "
                        f"above Ic (default: {DEFAULT_RAMP_DT_ABOVE_IC}) -- only matters "
                        f"once --ratio>1. See CLAUDE.md / step_3d_slit_transient_diag.edp's "
                        f"rampDtAboveIc comment: --ramp-dt alone is unsafe there.")
    p.add_argument("--max-step-rise", type=float, default=DEFAULT_MAX_STEP_RISE,
                   help=f"Max K a single heatStep solve may move Tmax/Tmin from "
                        f"Told before it's treated as numerical garbage and the step "
                        f"is retried at half dt (default: {DEFAULT_MAX_STEP_RISE}). "
                        f"See CLAUDE.md's adaptive-bisection section.")
    p.add_argument("--max-bisections", type=int, default=DEFAULT_MAX_BISECTIONS,
                   help=f"Max halvings of a step's dt before giving up and failing "
                        f"hard rather than retrying forever (default: {DEFAULT_MAX_BISECTIONS}).")
    p.add_argument("--max-jc-frac-change", type=float, default=DEFAULT_MAX_JC_FRAC_CHANGE,
                   help=f"Above-Ic adaptive controller's accuracy band: max fractional "
                        f"change in JcT(Tmax) allowed per step before halving dt instead "
                        f"of accepting it (default: {DEFAULT_MAX_JC_FRAC_CHANGE}). See "
                        f"CLAUDE.md's adaptive-bisection section.")
    p.add_argument("--deck", choices=sorted(DECKS), default="slit",
                   help="FreeFEM deck: 'slit' (3D-slit electrothermal, default) or "
                        "'sst' (4 mm SST tape, no slit, 3D-sst/). Run directories go "
                        "under the deck's own directory.")
    p.add_argument("--heater-t", type=float, default=None,
                   help="sst deck only: heater pulse start time in s (default: ramp end)")
    p.add_argument("--heater-dur", type=float, default=None,
                   help="sst deck only: heater pulse length in s (default: 0.01)")
    p.add_argument("--heater-x", type=float, default=None,
                   help="sst deck only: heater centre x in m (default: Lx/2)")
    p.add_argument("--heater-z", type=float, default=None,
                   help="sst deck only: heater centre z in m (default: width/2)")
    p.add_argument("--heater-size", type=float, default=None,
                   help="sst deck only: heater square side in m (default: 2e-3)")
    p.add_argument("--cool-t", type=float, default=None,
                   help="sst deck only: cooling-loss start time in s. From then on the two "
                        "cooled end faces follow t0 + rise*(1-exp(-(t-cool_t)/tau)). "
                        "Default: off (ends stay at --t0). Use with --hold-dt-frac > 0.")
    p.add_argument("--cool-rise", type=float, default=None,
                   help="sst deck only: final end-face temperature rise in K (default: 0)")
    p.add_argument("--cool-tau", type=float, default=None,
                   help="sst deck only: end-face warm-up time constant in s (default: 1)")
    p.add_argument("--heater-power", type=float, default=None,
                   help=f"Heater pulse power in W (default: {DEFAULT_HEATER_POWER} for "
                        f"--deck slit, 0 for --deck sst). 0 "
                        f"disables the heater pulse entirely -- a pure-ramp run with no "
                        f"localized perturbation at all. See CLAUDE.md.")
    p.add_argument("--t0", type=float, default=DEFAULT_T0,
                   help=f"Bath/cold-end temperature in K, forwarded as -tzero to both "
                        f"the init and step scripts; --ratio is relative to Ic(t0) "
                        f"(default: {DEFAULT_T0}). With --resume, pass the SAME value "
                        f"the run started with -- the .edp's mismatch check only "
                        f"fires at t=0.")
    p.add_argument("--max-wall-seconds", type=float, default=DEFAULT_MAX_WALL_SECONDS,
                   help="Stop cleanly (status 'wall_budget_exceeded', exit 0, NOT "
                        "retry-worthy) once this many seconds of wall-clock have "
                        "elapsed, rather than starting another invocation. Set this "
                        "below your Condor pool's own walltime cap. Default: no limit.")
    p.add_argument("--hold-time", type=float, default=DEFAULT_HOLD_TIME,
                   help=f"Post-ramp hold length in s after the (possibly disabled) "
                        f"heater-pulse window (default: {DEFAULT_HOLD_TIME}).")
    p.add_argument("--hold-dt-frac", type=float, default=DEFAULT_HOLD_DT_FRAC,
                   help=f"Hold dt = this x time since ramp end, past the first 0.2 s "
                        f"(default: {DEFAULT_HOLD_DT_FRAC} = fixed 0.02 s, original "
                        f"behavior). >0 also enables the hold accuracy controller.")
    p.add_argument("--dt-scale", type=float, default=DEFAULT_DT_SCALE,
                   help=f"Multiply the fixed pulse/hold step sizes (0.002/0.01/0.02 s) by this "
                        f"(default: {DEFAULT_DT_SCALE}); for time-step convergence checks.")
    p.add_argument("--hold-dt-max", type=float, default=DEFAULT_HOLD_DT_MAX,
                   help=f"Cap on the growing hold dt in s (default: {DEFAULT_HOLD_DT_MAX}).")
    p.add_argument("--hold-max-rise", type=float, default=DEFAULT_HOLD_MAX_RISE,
                   help=f"Hold steps moving Tmax more than this (K) are bisected "
                        f"(default: {DEFAULT_HOLD_MAX_RISE}); only with --hold-dt-frac>0.")
    p.add_argument("--ramp-start-frac", type=float, default=DEFAULT_RAMP_START_FRAC,
                   help=f"Start the ramp at this fraction of Ic(T0) instead of 0 A "
                        f"(default: {DEFAULT_RAMP_START_FRAC}). Pair with a real "
                        f"--ramp-dt (e.g. 0.25) to record below-Ic diagnostics.")
    args = p.parse_args()

    label = args.label or sanitize_label(args.ratio)
    if args.heater_power is None:
        args.heater_power = 0.0 if args.deck == "sst" else DEFAULT_HEATER_POWER
    heater_flags = {"heatert": args.heater_t, "heaterdur": args.heater_dur,
                    "heaterx": args.heater_x, "heaterz": args.heater_z,
                    "heatersize": args.heater_size,
                    "coolt": args.cool_t, "coolrise": args.cool_rise,
                    "cooltau": args.cool_tau}
    heater_args = {k: v for k, v in heater_flags.items() if v is not None}
    if heater_args and args.deck != "sst":
        p.error("--heater-t/--heater-dur/--heater-x/--heater-z/--heater-size and "
                "--cool-t/--cool-rise/--cool-tau need --deck sst")
    summary = run_one(args.ratio, label, args.base_dir, args.runaway_tmax, args.deviation_eps,
            args.recover_eps, args.recover_hold_time, args.max_steps, args.force,
            args.freefem_bin, args.trend_window, args.trend_eps, args.resume,
            args.steps_per_invocation, args.ramp_rate, args.ramp_dt,
            args.ramp_dt_above_ic, args.settle_tmax_max,
            args.max_step_rise, args.max_bisections, args.max_jc_frac_change,
            args.heater_power, args.t0, args.max_wall_seconds,
            args.hold_time, args.hold_dt_frac, args.hold_dt_max, args.hold_max_rise,
            args.ramp_start_frac, args.dt_scale, args.deck, heater_args)
    # Exit code drives Condor's on_exit_hold/periodic_release retry policy
    # (see condor/sweep.sub) -- without this, the process always exited 0
    # regardless of status, so no exit-code-based retry could ever have
    # worked. A RETRY_WORTHY status is exactly the kind of failure the
    # node-heterogeneity investigation found (see CLAUDE.md) -- plausibly
    # just needs a different execute node, not a real fix.
    if summary["status"] in RETRY_WORTHY_STATUSES:
        sys.exit(1)


if __name__ == "__main__":
    main()

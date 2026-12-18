#!/usr/bin/env python3
"""
export_dataset.py -- turn finished SST branch runs into ML-ready time series.

For every finished run directory under --runs-dir (one made by branch_runs.py:
it has branch.json and status.json):
  1. read diagnostics_sst.csv, keep the last row for a repeated t, and drop the
     ramp rows that a branch copied from its parent (t <= parent_t). Runs made
     after the "don't output the ramps" change have none; older runs do.
  2. time = seconds since the ramp checkpoint (t - parent_t). Absolute solver
     time is not kept.
  3. resample every channel onto one even grid (--rate, default 1000 Hz) with
     linear interpolation, so the solver's uneven steps (2 ms in a pulse, 10 ms
     after it, 20 ms in a hold, 20-200 ms in cooling runs) carry no information.
  4. full run length is kept (no windowing here).
Writes <out>/runs/<run>.npz and one row per run in <out>/labels.csv.

npz contents
  t       float64 [n]     s since ramp end (a reference axis, not a feature)
  X       float32 [n, F]  sensor channels, names in feature_names
  truth   float32 [n, 1]  Tmax (simulation truth, not a sensor)
  feature_names, truth_names, run (str), labels (json str, same as labels.csv)
Features: I0, V_CL_minus (end to end), V1_1..V1_10 (taps), RTD1_*, RTD2_*.
Dropped: fracLeft (always 0.5), V_CL_plus (always 0), H1/H2 (-999 sentinel),
and V2_* when it equals V1_* (true for the SST deck: no left/right split).

labels.csv (one row per run)
  run, split (train/val/test 8:1:1 from a hash of the run name, so it never
  changes when runs are added), run_type (heat/cool/normal, from the run's own
  inputs), verdict (quench/recover/undecided: branch_result.json, or the same
  rule as branch_runs.judge if that file is missing; "stable" for a normal run
  that did not quench), quench (1/0, empty when undecided), status, ratio, t0, Tcs, trigger_t (s after
  ramp end; empty for normal), heater power/dur/x/z/size, E_J, E_over_edge
  (heater energy / pilot quench-edge energy at this ratio, centre heater, 10 ms),
  cool_rise, cool_tau, rise_over_margin (rise / (Tcs - t0)), nxs (electrical
  x-samples: status.json inputs "nxs", else manifest column nxs, else 60; the
  edge used for E_over_edge is the one found at the same nxs), Tmax_peak,
  t_300K (first time Tmax >= 300 K, s after ramp end; empty if never),
  Tmax_end, dTdt_end (K/s, line fit of Tmax over the last 2 s or last half of
  the run), Tbc_end (cooled-end temperature at the end, cool runs; if it is
  above Tcs the tape cannot get back below Tcs), t_end, n_samples, and any
  --manifest columns as m_<name>.

Needs numpy. Run from anywhere, e.g. in 3D-sst/:
  python3 export_dataset.py --runs-dir runs_data --out export_v1
  python3 export_dataset.py --runs-dir runs_data --out export_v1 --manifest ../../dataset/manifest.csv
  python3 export_dataset.py ... --pilot-dir 60=runs_pilot --pilot-dir 200=runs_pilot200
Edges: --pilot-dir [NXS=]DIR, repeatable (no NXS= means 60). With no edge files
for nxs 60, the 2026-12-17 pilot table below is used; other nxs get no
E_over_edge unless their edge files are given.
Already exported runs are skipped unless --force.
"""
import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np

SST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SST_DIR))
from branch_runs import tcs  # same Ic table and interpolation as the deck

DIAG = "diagnostics_sst.csv"
QUENCH_STATUSES = {"runaway", "runaway_before_pulse"}
FAILED_STATUSES = {"crashed", "init_failed", "numerical_divergence", "no_data"}
# pilot quench edge, centre heater, 10 ms pulse, 2 mm (runs_pilot/edge_*_edge.json,
# 2026-12-17): ratio -> (P_recover_max, P_quench_min) in W. Used if --pilot-dir
# has no edge files.
PILOT_EDGE_W = {0.6: (0.7071, 0.8409), 0.7: (0.5303, 0.6307), 0.8: (0.5, 0.5453),
                0.9: (0.3856, 0.4204), 0.95: (0.3242, 0.3536)}
PILOT_EDGE_DUR = 0.01


def load_edges(pilot_dir, nxs):
    edges = {}
    if pilot_dir and pilot_dir.is_dir():
        for f in sorted(pilot_dir.glob("*_edge.json")):
            d = json.loads(f.read_text())
            lo, hi = d.get("P_recover_max"), d.get("P_quench_min")
            if lo and hi:
                dur = d.get("heater", {}).get("dur", PILOT_EDGE_DUR)
                edges[round(float(d["ratio"]), 4)] = math.sqrt(lo * hi) * dur
    if not edges and nxs == 60:
        edges = {r: math.sqrt(lo * hi) * PILOT_EDGE_DUR for r, (lo, hi) in PILOT_EDGE_W.items()}
    return edges


def parse_pilot_dirs(specs):
    """'DIR' or 'NXS=DIR' -> {nxs: {ratio: E_edge_J}}; nxs 60 always present."""
    out = {}
    for spec in specs or [str(SST_DIR / "runs_pilot")]:
        nxs, _, d = spec.partition("=")
        if not (d and nxs.isdigit()):
            nxs, d = "60", spec
        d = Path(d) if Path(d).is_absolute() else SST_DIR / d
        out[int(nxs)] = load_edges(d, int(nxs))
    if 60 not in out:
        out[60] = load_edges(None, 60)
    return out


def split_of(run):
    h = int(hashlib.sha1(run.encode()).hexdigest(), 16) % 10
    return "train" if h < 8 else ("val" if h == 8 else "test")


def read_diag(path):
    with path.open() as f:
        rows = list(csv.reader(f))
    header, body = rows[0], [r for r in rows[1:] if r]
    data = np.array([[float(v) for v in r] for r in body], dtype=float)
    # keep the last row for a repeated t, then sort
    t = data[:, header.index("t")]
    _, last = np.unique(t[::-1], return_index=True)
    keep = np.sort(len(t) - 1 - last)
    data = data[keep]
    data = data[np.argsort(data[:, header.index("t")], kind="stable")]
    return header, data


def pick_features(header, data):
    col = {n: i for i, n in enumerate(header)}
    taps1 = [n for n in header if n.startswith("V1_")]
    taps2 = [n for n in header if n.startswith("V2_")]
    rtds = [n for n in header if n.startswith("RTD1_")] + [n for n in header if n.startswith("RTD2_")]
    feats = ["I0", "V_CL_minus"] + taps1
    if taps2:
        v1 = data[:, [col[n] for n in taps1]]
        v2 = data[:, [col[n] for n in taps2]]
        scale = max(float(np.abs(v1).max()), 1e-300)
        if not np.allclose(v1, v2, rtol=0.0, atol=1e-9 * scale):
            feats += taps2
    feats += rtds
    return feats


def resample(t_rel, data, rate):
    k0 = math.ceil(t_rel[0] * rate - 1e-9)
    k1 = math.floor(t_rel[-1] * rate + 1e-9)
    if k1 < k0:
        return None, None
    grid = np.arange(k0, k1 + 1, dtype=float) / rate
    out = np.empty((grid.size, data.shape[1]), dtype=float)
    for j in range(data.shape[1]):
        out[:, j] = np.interp(grid, t_rel, data[:, j])
    return grid, out


def fnum(x):
    return "" if x is None else repr(float(x))


def export_run(rdir, out_dir, rate, edges_by_nxs, force, mrow):
    run = rdir.name
    npz_path = out_dir / "runs" / f"{run}.npz"
    st_path, br_path = rdir / "status.json", rdir / "branch.json"
    if not br_path.exists():
        return None, "not_a_branch"
    if not st_path.exists():
        return None, "running"
    status = json.loads(st_path.read_text())
    s = status.get("status", "")
    if s in FAILED_STATUSES:
        return None, f"failed:{s}"
    inp = status.get("inputs", {})
    parent_t = float(json.loads(br_path.read_text())["parent_t"])
    res_path = rdir / "branch_result.json"
    verdict = json.loads(res_path.read_text()).get("verdict") if res_path.exists() else None
    if verdict == "failed":
        return None, f"failed:{s}"

    header, data = read_diag(rdir / DIAG)
    tcol = header.index("t")
    data = data[data[:, tcol] > parent_t + 1e-9]          # drop copied ramp rows
    if data.shape[0] < 2:
        return None, "too_few_rows"
    t_rel = data[:, tcol] - parent_t

    feats = pick_features(header, data)
    cols = [header.index(n) for n in feats] + [header.index("Tmax")]
    grid, res = resample(t_rel, data[:, cols], rate)
    if grid is None:
        return None, "too_short"
    X, truth = res[:, :-1].astype(np.float32), res[:, -1:].astype(np.float32)

    ratio, t0 = float(inp["ratio"]), float(inp.get("t0", 77.0))
    t_cs = tcs(ratio, t0)
    p_heat = float(inp.get("heater_power", 0.0) or 0.0)
    cool_t = inp.get("coolt")
    cool_rise = float(inp.get("coolrise", 0.0) or 0.0)
    if p_heat > 0:
        run_type = "heat"
        trig = float(inp.get("heatert", -1.0))
        trig = None if trig < 0 else trig - parent_t
    elif cool_t is not None and float(cool_t) >= 0 and cool_rise != 0:
        run_type = "cool"
        trig = float(cool_t) - parent_t
    else:
        run_type, trig = "normal", None
    dur = float(inp.get("heaterdur", 0.01)) if run_type == "heat" else None
    e_j = p_heat * dur if run_type == "heat" else None
    nxs_raw = inp.get("nxs", mrow.get("m_nxs"))
    nxs = int(float(nxs_raw)) if nxs_raw not in (None, "") else 60
    e_edge = edges_by_nxs.get(nxs, {}).get(round(ratio, 4))
    tmax_raw = data[:, header.index("Tmax")]
    hot = np.nonzero(tmax_raw >= 300.0)[0]
    tail = t_rel >= t_rel[-1] - min(2.0, 0.5 * (t_rel[-1] - t_rel[0]))
    dtdt_end = float(np.polyfit(t_rel[tail], tmax_raw[tail], 1)[0]) if tail.sum() >= 2 else None
    if verdict is None:  # same rule as branch_runs.judge
        if s in QUENCH_STATUSES:
            verdict = "quench"
        elif s.startswith("reached_end") or s in ("max_steps_exceeded", "wall_budget_exceeded"):
            verdict = "recover" if tmax_raw[-1] < t_cs else "undecided"
        else:
            return None, f"failed:{s}"
    if run_type == "normal" and verdict == "recover":
        verdict = "stable"  # nothing was triggered, so nothing to recover from
    tbc_end = None
    if run_type == "cool":
        tau = float(inp.get("cooltau", 1.0) or 1.0)
        tbc_end = t0 + cool_rise * (1.0 - math.exp(-max(0.0, t_rel[-1] - trig) / tau))
    lab = {
        "run": run, "split": split_of(run), "run_type": run_type, "verdict": verdict,
        "quench": {"quench": 1, "recover": 0, "stable": 0}.get(verdict), "status": s,
        "ratio": ratio, "t0": t0, "Tcs": t_cs, "nxs": nxs,
        "trigger_t": None if trig is None else round(trig, 9),
        "heater_P": p_heat if run_type == "heat" else None, "heater_dur": dur,
        "heater_x": inp.get("heaterx") if run_type == "heat" else None,
        "heater_z": inp.get("heaterz") if run_type == "heat" else None,
        "heater_size": inp.get("heatersize") if run_type == "heat" else None,
        "E_J": e_j,
        "E_over_edge": (e_j / e_edge) if (e_j is not None and e_edge) else None,
        "cool_rise": cool_rise if run_type == "cool" else None,
        "cool_tau": inp.get("cooltau") if run_type == "cool" else None,
        "rise_over_margin": (cool_rise / (t_cs - t0)) if (run_type == "cool" and t_cs > t0) else None,
        "Tmax_peak": float(tmax_raw.max()),
        "t_300K": float(t_rel[hot[0]]) if hot.size else None,
        "Tmax_end": float(tmax_raw[-1]), "dTdt_end": dtdt_end, "Tbc_end": tbc_end,
        "t_end": round(float(t_rel[-1]), 9), "n_samples": int(grid.size), "rate_hz": rate,
    }
    if force or not npz_path.exists():
        np.savez_compressed(npz_path, t=grid, X=X, truth=truth,
                            feature_names=np.array(feats), truth_names=np.array(["Tmax"]),
                            run=np.array(run), labels=np.array(json.dumps(lab)))
    return lab, "ok"


def load_manifest(path, runs):
    if not path:
        return {}
    with Path(path).open() as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return {}
    names = set(runs)
    for key in rows[0].keys():
        if sum(1 for r in rows if r.get(key) in names) > 0:
            return {r[key]: {f"m_{k}": v for k, v in r.items()} for r in rows}
    print(f"[export] manifest {path}: no column matches run names; not joined", file=sys.stderr)
    return {}


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runs-dir", required=True, type=Path,
                   help="directory of branch runs (relative paths are from 3D-sst/)")
    p.add_argument("--out", required=True, type=Path, help="output directory")
    p.add_argument("--rate", type=float, default=1000.0, help="even grid rate in Hz (default 1000)")
    p.add_argument("--pilot-dir", action="append", default=None,
                   help="[NXS=]DIR with *_edge.json from branch_runs edge at that nxs; "
                        "repeatable; no NXS= means 60 (default 60=3D-sst/runs_pilot)")
    p.add_argument("--manifest", default=None, help="optional manifest.csv to join as m_* columns")
    p.add_argument("--force", action="store_true", help="rewrite npz files that already exist")
    a = p.parse_args()
    runs_dir = a.runs_dir if a.runs_dir.is_absolute() else SST_DIR / a.runs_dir
    (a.out / "runs").mkdir(parents=True, exist_ok=True)
    edges = parse_pilot_dirs(a.pilot_dir)
    if not runs_dir.is_dir():
        sys.exit(f"[export] no such runs dir: {runs_dir}")
    rdirs = sorted(d for d in runs_dir.iterdir() if d.is_dir())
    manifest = load_manifest(a.manifest, [d.name for d in rdirs])

    labels, skipped, feat_sets = [], [], set()
    for d in rdirs:
        lab, why = export_run(d, a.out, a.rate, edges, a.force, manifest.get(d.name, {}))
        if lab is None:
            skipped.append((d.name, why))
            continue
        lab.update(manifest.get(d.name, {}))
        labels.append(lab)
        with np.load(a.out / "runs" / f"{d.name}.npz") as z:
            feat_sets.add(tuple(z["feature_names"].tolist()))

    keys = []
    for lab in labels:
        keys += [k for k in lab if k not in keys]
    with (a.out / "labels.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for lab in labels:
            w.writerow({k: ("" if lab.get(k) is None else lab.get(k)) for k in keys})
    with (a.out / "skipped.csv").open("w", newline="") as f:
        csv.writer(f).writerows([("run", "reason")] + skipped)
    (a.out / "export_info.json").write_text(json.dumps(
        {"rate_hz": a.rate, "runs_dir": str(runs_dir), "n_exported": len(labels),
         "n_skipped": len(skipped), "feature_sets": [list(s) for s in feat_sets],
         "pilot_edges_J": {str(n): {str(k): v for k, v in e.items()} for n, e in edges.items()}},
        indent=2))
    n_q = sum(1 for l in labels if l["quench"] == 1)
    by_type = {}
    for l in labels:
        by_type[l["run_type"]] = by_type.get(l["run_type"], 0) + 1
    print(f"[export] {len(labels)} runs exported ({n_q} quench), {len(skipped)} skipped; "
          f"types {by_type}; feature sets: {len(feat_sets)} -> {a.out}")


if __name__ == "__main__":
    main()

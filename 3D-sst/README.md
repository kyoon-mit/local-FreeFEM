# 3D-sst/ -- 4 mm Shanghai Superconductor (SST) tape, no slit

Electrothermal deck (no B-field), same physics and CSV columns as
`../3D-slit/electrothermal/step_3d_slit_transient_diag.edp`, with measured
SST geometry and Jc(T). Run every script from this directory. It reads the
material tables in `../3D-slit/shared/data/` and the tap/RTD layout in
`../3D-slit/shared/diagnostics_3d_slit.idp`.

## Geometry (`sst_mesh.idp`)

| Layer | Thickness | Source |
|---|---|---|
| Cu, top / bottom / side walls | 4.08 um | Xu et al. 2026, SuST 39 075004, Table 1 (avg of 7 spools; range 2.60-6.16) |
| Ag, top / bottom | 1.96 um | Xu et al. 2026, Table 1 |
| REBCO (EuBCO + BaHfO3) | 2.26 um | Xu et al. 2026, Table 1 |
| buffer | 0.2 um | **not measured**; same as 3D-slit model; electrically excluded |
| Hastelloy C-276 | 30 um | Lee et al. 2026, IEEE TAS 36 4606908 (LBC6 spec) |
| width / length | 4 mm / 0.20 m | Lee et al. 2026 / same length as 3D-slit |

Total thickness 44.54 um. No Ag on the edges: laser-slit SST edges have none
(Bradford et al. 2024, IOP CS MSE 1302 012011, Fig. 2). Mesh: 100 x 13 x 16
cells, 24,038 P1 DOF (3D-slit: 87,870).

## Critical current (`sst_materials.idp`)

Jc(T) = 2.04e10 A/m^2 x IcW(T)/IcW(77 K); n(T) from the same table.
- 2.04e10 A/m^2: Xu et al. 2026 transport Jc(77 K, sf). Gives Ic(77 K) = 184 A
  for this cross section (Xu measured 183 A average).
- IcW(T), n(T): `data/sst_icw_robinson.txt` (figshare 5331145 v3), 12.49-95.02 K.
- Above 95.02 K: Jc floor 1 A/m^2. Below 12.49 K: clamped (no data).
- Self-field only. Tc is where the table ends (~93-95 K), not the 90 K of
  the 3D-slit model (its JcT/nT/sigmaSc are not used here).

## Electrical model

Per x-slice, one E for the whole cross section; the current is summed over
4 strips across the width, each with its own layer temperatures. No
left/right split, so `fracLeft` = 0.5 and `V1_*` = `V2_*` in the CSVs.

## Heater (trigger)

`-heaterpower` (W, default 0 = off), `-heatert` (s, default <0 = ramp end),
`-heaterdur` (0.01 s), `-heaterx` (Lx/2), `-heaterz` (width/2),
`-heatersize` (2 mm square on the top face). A pulse after ramp end is
preceded by steps of `-predt` (0.02 s).

## Cooling loss (trigger)

The tape is cooled only through its two x-end faces (held at `-tzero`); all
other faces are adiabatic. `-coolt` (s, default <0 = off), `-coolrise` (K) and
`-cooltau` (s) make the end faces warm up as
`Tbc(t) = tzero + coolrise*(1 - exp(-(t-coolt)/cooltau))` after `-coolt`. Ic
and `-ratio` stay referenced to `-tzero`. Use with the hold controller
(`--hold-dt-frac > 0`), whose Jc-swing check also limits the end-face rise per
step. Driver flags: `--cool-t --cool-rise --cool-tau`. Margin to the
current-sharing temperature Tcs at 77 K: 0.6 Ic 5.88 K, 0.7 Ic 4.37 K,
0.8 Ic 2.87 K, 0.9 Ic 1.44 K, 0.95 Ic 0.72 K.
Pilot, 0.9 Ic, cooltau 2 s, hold 20 s: rise 1 K holds (Tmax 78.00 K, 0.44 K
under Tcs); rise 3 K runs away 10.7 s after the start. A runaway from the
ends heats at thousands of K/s, so cooling runs need `--max-bisections 20
--hold-dt-max 0.2` (the 3 K run needed 11 halvings; the default 10 from
dt 0.5 crashed at 90 K).

## Branch runs from a ramp (`branch_runs.py`)

Copies a finished ramp run to a new label and resumes it with new flags, so
heater and cooling-loss runs reuse one ramp. The ramp's inputs are read from its
`status.json` and passed again unchanged. `edge` mode brackets the heater power
that just quenches (x2 steps, then geometric bisection, `--max-runs`);
`one` mode runs one branch with any extra `run_transient.py` flags after `--`.
Verdict per run: quench (runaway), recover (ends below Tcs), undecided (ends at
or above Tcs; edge mode extends it once by `--extend` s). See the script header.

## Running

    FreeFem++ -nw check_sst_deck.edp            # static checks, no time stepping
    cd ../3D-slit/electrothermal
    python3 run_transient.py --deck sst --ratio 0.9 --ramp-rate 0.05 \
        --ramp-start-frac 0.5 --ramp-dt 0.25 --heater-power 2 --heater-t 2000

Run directories go to `3D-sst/runs/<label>/`. Outputs: `ckpt_sst.txt`,
`transient_sst.csv`, `diagnostics_sst.csv`, `diagnostics_positions_sst.csv`
(same columns as the 3D-slit files, so the plot scripts read them).

## Checked

- `check_sst_deck.edp` (FreeFEM 4.12, freefem-env.sif): region volumes match
  the layer table to 3e-12; Ic(77 K) = 184.04 A; E = E0 at I = Ic.
- init + step parse and run with 0 time steps; CSV headers written.
- `run_transient.py --deck sst` with a stub binary: cwd and flags forwarded.
- NOT yet run through a real transient.

## Not modelled / open

- buffer thickness (unpublished); per-spool layers of the LBC6 tapes
  (ST2210-137/-129) -- Xu's spools are the same vendor/spec, not the same tape.
- field dependence of Jc (self-field only), joints, NI turn-to-turn paths.
- `run_transient.py --settle-tmax-max` still defaults to 90 K.
- Below about 0.6 Ic at 77 K the power-law E drops under the 1e-10 V/m
  numerical floor (`Einit`), so E there is the floor, not physics.

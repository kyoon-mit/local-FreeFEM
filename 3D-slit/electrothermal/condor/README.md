# Condor sweep (electrothermal, CPU-only)

Ratio-level parallelism: one Condor job per current ratio, each running
`run_transient.py` to completion inside a container. This pool's execute
nodes are sandboxed (no shared filesystem with the submit node), so
every job's inputs and outputs are transferred explicitly rather than
assumed reachable via a shared path -- unlike the single-machine
workflow in `../README.md`, this can't just reference repo paths
directly.

**Container + code validated locally (on a Mac, under x86_64 emulation
via Colima); Condor submission itself is not.** I can't run Condor
myself, so `sweep.sub`'s actual submission to a real pool is still
unverified -- but the image and payload have been:
- `Dockerfile`'s first two approaches both failed and were caught before
  being handed off: apt's `libfreefem++`/`libfreefem0` on `ubuntu:22.04`
  turned out to be library-only packages with no actual `FreeFem++`
  binary, and `freefem` doesn't exist as a conda-forge package either.
  Settled on building a thin layer (just `+python3`) on top of the
  **official** `freefem/freefem` Docker Hub image instead.
- Ran the real `mesh_report_3d_slit.edp` inside the built image -- built
  the identical mesh (`nv=87870 nt=487200 nbe=26048`, matching this
  project's real remote box exactly) and exited cleanly.
- Ran `spike_test_getargv.edp` inside the built image -- `getARGV` works
  identically on this image's FreeFEM v4.12.
- Ran the *actual* `make_payload.sh` tarball through `run_transient.py`
  inside the container against `step_3d_slit_transient_diag.edp` for two
  real physics steps -- `t=0.05s I0=21.7672 ... fracLeft=0.5` exactly
  matches real remote-box data from the same ratio/step. Mesh build,
  materials loading, and the `-ramprate`/`-rampdt` params all ran
  without error.
- **Not validated locally**: a full run to completion (would take hours
  even on real hardware, let alone under this Mac's ~14x emulation
  penalty -- stopped intentionally once correctness was established,
  not left to finish), and the actual `condor_submit`/pool-specific
  syntax in `sweep.sub`, which only your pool can validate.

**If you smoke-test on a non-x86_64 Mac like this one again**: pass
`--steps-per-invocation 1` explicitly. The production default is 20
(amortizes the mesh-rebuild cost -- see `../CLAUDE.md`), which is fine
on real hardware but means one `run_transient.py` invocation silently
runs up to 20 physical steps before returning -- at this Mac's ~14x
emulation penalty (~1500-1600s/step instead of ~116.5s), that's hours
for what's meant to be a quick sanity check.

## One-time setup

1. **Build and publish the FreeFEM container image** to GitHub Container
   Registry, tied to this repo (`rosepowers29/local-FreeFEM`).
   ```bash
   # one-time: create a classic PAT with write:packages scope at
   # github.com -> Settings -> Developer settings -> Personal access tokens,
   # then log in (--password-stdin keeps the token out of shell history)
   echo <your-token> | docker login ghcr.io -u rosepowers29 --password-stdin

   docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
       -t ghcr.io/rosepowers29/local-freefem-electrothermal:latest --push .
   # or, if your pool wants a .sif instead of a Docker reference:
   apptainer build image.sif docker://ghcr.io/rosepowers29/local-freefem-electrothermal:latest
   ```
   **`--platform linux/amd64` is required if you build on anything other
   than an x86_64 machine (e.g. an Apple Silicon Mac).** Without it,
   `docker build` defaults to the *host* architecture regardless of what
   the base image supports -- this bit us once already: building on an
   ARM64 Mac silently produced and pushed an `arm64` image even though
   `freefem/freefem` is amd64-only, which Condor's Apptainer/Singularity
   execute nodes then rejected with `FATAL: ... no child with platform
   linux/amd64 in index ...` (a real error, not a fluke -- verified with
   `docker buildx imagetools inspect` before and after the fix). Condor
   execute nodes are essentially always x86_64, so `--platform
   linux/amd64` is what you want regardless of your own machine's
   architecture. `--provenance=false --sbom=false` additionally avoids
   embedding build-attestation manifests in the pushed image index --
   a separate, known compatibility issue for some Apptainer/Singularity
   versions' manifest-list parsing, worth avoiding defensively even
   though the platform fix above was this session's actual root cause.
   After the first push, go to the package's GitHub page (Package
   settings -> Change visibility) and make it **public** -- new GHCR
   packages default to private, and Condor execute nodes have no
   registry credentials configured for anonymous pulls. The image itself
   contains only FreeFEM + Ubuntu + Python (no project code or data --
   that's transferred separately via `payload.tar.gz`), so there's no
   real exposure from making it public.
2. **Ask your pool admins** (this is a generic HTCondor design -- I have
   no information about this specific pool's configuration):
   - Which container syntax `sweep.sub` should use -- `universe =
     container` + `container_image =` (current top block), vs `universe
     = docker`, vs vanilla universe + `+SingularityImage`/
     `+SingularityBind`. Swap the top block of `sweep.sub` accordingly.
   - Realistic `request_memory`/`request_disk` for an ~88K-DOF FEM solve
     -- the values in `sweep.sub` are unverified first-pass guesses, not
     measured on this pool.
   - Typical/maximum job walltime. Each ratio takes on the order of
     hours (~90-100 steps x ~116.5s/step PDE solve floor, see
     `../CLAUDE.md`'s profiling section) -- some pools require special
     queueing/walltime flags for jobs this long.
3. `sweep.sub` pins the image to the specific digest validated in this
   session (`@sha256:8b39db74c15...`), not the mutable `:latest` tag --
   deliberate, so a big batch sitting in queue for hours can't silently
   end up split across two different image versions if the image gets
   rebuilt mid-sweep. **If you rebuild and push a new image**, get the
   new digest with `docker buildx imagetools inspect
   ghcr.io/rosepowers29/local-freefem-electrothermal:latest` and update
   `container_image` in `sweep.sub` to match -- don't just leave the old
   digest pinned by accident.

## Per-sweep steps

```bash
cd 3D-slit/electrothermal/condor
./make_payload.sh                                     # packages payload.tar.gz
python3 make_ratios_list.py 0.9 0.925 0.95 > ratios.txt        # explicit list
python3 make_ratios_list.py --range 0.90 0.95 0.005 > ratios.txt  # or a range (inclusive stop)
mkdir -p logs
condor_submit sweep.sub
condor_q                                               # watch progress
```

Once every job finishes (`condor_q` shows none running/idle for this
sweep), collect results into the normal `runs/` tree. This is a manual
step, not a Condor `transfer_output_remaps`, because I couldn't verify
that syntax against this pool's actual HTCondor version -- safer to keep
this transparent and debuggable than to gamble on it silently
misplacing output:
```bash
cd ..                                                  # back to electrothermal/
for d in condor/work/runs/*/; do mv "$d" runs/; done
python3 export_sweep_hdf5.py
python3 analyze_sweep_hdf5.py
```

## Auto-retry on RETRY_WORTHY failures (implemented)

`sweep.sub` now holds and auto-releases a job whose exit code indicates
`run_transient.py` reported `crashed`/`init_failed`/`numerical_divergence`/
`no_data` (`on_exit_hold`/`periodic_release`, capped at 3 automatic
retries). This exists because the node-heterogeneity investigation
(`../CLAUDE.md`) found the original `r1p36`/`r1p83` crashes did NOT
reproduce when rerun on different execute hosts across this pool
(Colgate -> Clemson/Montana State/hellbender) -- a RETRY_WORTHY failure
is plausibly just an unlucky execute-node draw, not a real bug, so
requeuing it is a reasonable default response. This REQUIRED a prerequisite
fix: `run_transient.py`'s `main()` previously always exited 0 regardless
of the run's actual status, so no exit-code-based Condor policy could
ever have fired -- it now exits 1 for exactly the statuses above.
Not yet measured against a real job on this pool -- same caveat as the
resource-request numbers below.

## Known limitations (v1, deliberately simple)

- **No resume-on-preemption.** With `should_transfer_files=YES` and
  `when_to_transfer_output=ON_EXIT`, an evicted job's sandbox (and all
  its progress) is discarded -- Condor restarts it in a fresh sandbox
  with no checkpoint to resume from, wasting whatever compute happened
  before eviction. If preemption turns out to be common on this pool and
  this becomes a real practical cost, the next step would be Condor's
  `ON_EXIT_OR_EVICT` output transfer combined with wiring
  `run_transient.py`'s existing `--resume` support to the evicted
  checkpoint. Not built here -- it adds real complexity and there's no
  evidence yet it's needed for this pool.
- **CPU-only**, per your call: GPU would need a PETSc+CUDA-enabled
  FreeFEM build (unconfirmed whether one exists for this pool) plus more
  solver work with uncertain payoff -- see `../CLAUDE.md`'s `solver=CG`
  results, which didn't beat the CPU default.
- `request_memory`/`request_disk`/the container syntax block are all
  first-pass guesses pending this pool's actual constraints -- see
  setup step 2 above.
- The `--ramp-rate 20 --ramp-dt 999` in `sweep.sub`'s `arguments` line
  is hardcoded for the whole sweep (every job uses the same ramp
  settings) -- edit that line directly if a given sweep needs different
  values; not built as a per-job-configurable field since every sweep so
  far has used one ramp scenario at a time.

## Pure-ramp (no-heater) sweep

`sweep_noheater_smoketest.sub` + `ratios_noheater_smoketest.txt` -- same
payload, same pool, `--heater-power 0` disables the heater pulse
entirely and `--base-dir runs_noheater` keeps its output from colliding
with the heater dataset's identically-labeled `runs/<label>` directories.
See `../CLAUDE.md`'s "Pure-ramp (no-heater) sweep" section for the full
rationale and what's expected to change in the output.

Smoketest came back clean -- unchanged observation window is long
enough, no sign any boundary ratio was still trending toward runaway at
cutoff (see CLAUDE.md for the per-ratio dTmax/dt numbers). Full batch is
`sweep_noheater.sub`, same `ratios.txt` as the heater sweep.

## Extended-hold no-heater sweep (`sweep_noheater_hold.sub`)

Same 801 ratios (`ratios.txt`) as `sweep_noheater.sub`, post-ramp hold 30 s
with log-growing dt (see `../CLAUDE.md`, "Extended post-ramp hold").
Uses its own tarball so it can be built while other sweeps are queued:

```bash
./make_payload.sh payload_hold.tar.gz
mkdir -p logs
condor_submit sweep_noheater_hold.sub
```
Outputs land in this directory as `hold30_<label>/` (Condor keeps only the
last path component) -- `mkdir -p ../runs_hold30 && mv hold30_*/ ../runs_hold30/`.
For a 60 s hold, set `hold_time = 60` and `tag = hold60` in the .sub
(~30 more steps/job).

### Ramp-rate subset (`sweep_noheater_hold_ramps.sub`)

40 jobs: ratios 1.065/1.075/1.165/1.175/1.265/1.275/1.365/1.375/1.465/1.475 x
ramps 5/10/40/80 A/s, same 30 s hold and `payload_hold.tar.gz`. Queue file
`ratios_hold_ramps.txt` (`ratio,label,runaway_tmax,ramp_rate`; labels
`r1p065-ramp5` etc., prefixed `hold30_` by the .sub).
`condor_submit sweep_noheater_hold_ramps.sub`; outputs land as `hold30_*-ramp*/`.

## Below-Ic ramp sweep (`sweep_noheater_ramp05.sub`)

401 ratios (`ratios_coarse.txt`: 0.700-1.500 in 0.002 steps, runaway_tmax
900 up to 1.0 and 250 above) with the 60 s hold, 20 A/s, heater off, but the
ramp **starts at 0.5*Ic** (`--ramp-start-frac 0.5`) and is stepped at
`--ramp-dt 0.25` below Ic instead of collapsed (`--ramp-dt 999`), so the
diagnostics carry real pre-Ic samples (32 rows from 0.5 Ic up to Ic). t=0 is at
0.5*Ic: add 7.77 s to compare times with `runs_hold60`.
```bash
./make_payload.sh payload_ramp05.tar.gz
mkdir -p logs && condor_submit sweep_noheater_ramp05.sub
# when they land:
mkdir -p ../runs_hold60s05 && mv hold60s05_*/ ../runs_hold60s05/
```

### Ramp-rate subset with pre-Ic ramp (`sweep_noheater_hold_ramps_s05.sub`)

Same 40 jobs as `sweep_noheater_hold_ramps.sub` (10 ratios x 5/10/40/80 A/s,
30 s hold), with `--ramp-start-frac 0.5` and a per-job `ramp_dt = 5 A / ramp_rate`
(1.0 / 0.5 / 0.125 / 0.0625 s), so every job records the same 32 below-Ic rows
at the same currents. Queue file `ratios_hold_ramps_s05.txt`
(`ratio,label,runaway_tmax,ramp_rate,ramp_dt`). Uses `payload_ramp05.tar.gz`.
```bash
mkdir -p logs && condor_submit sweep_noheater_hold_ramps_s05.sub
# when they land:
mkdir -p ../runs_hold30s05 && mv hold30s05_*/ ../runs_hold30s05/
```

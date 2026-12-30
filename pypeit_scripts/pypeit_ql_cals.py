"""
Build the calibrations used by the PypeIt quicklook GUI.

1. Run PypeIt setup on the night's raw files (PypeItSetup object, no CLI).
2. Write one quicklook calibration .pypeit file per instrument setup, using the
   same routine ``pypeit_ql --calibs_only`` uses, so the output layout is the
   one the quicklook viewer (qlview) and ``pypeit_ql`` expect:

       <output>/pypeit_ql_cals/<spectrograph>/<utdate>/      <- viewer cal root
           <spectrograph>_<setup>/
               <spectrograph>_calib_<setup>.pypeit
               Calibrations/

   The .pypeit files are left exactly as PypeIt writes them.  Don't read and
   re-write them with PypeItFile: in PypeIt 3.0.1 that flattens the setup
   block, and the viewer can then no longer read the setup configuration.
3. Drop known-dead detectors (DEIMOS det 5) when calibrating, keeping any
   configuration-specific detector selection PypeIt makes (e.g. DEIMOS
   LVM/SINGLE:A data only reduce (3,7)).
4. Calibrate the setups concurrently.  Within each setup, PypeIt's own
   detector parallelism (pypeit.parallel, PypeIt >= 3.0) builds the
   detectors/mosaics concurrently.

NOTE: ``run_pypeit -c`` (PypeIt.calib_all) is still serial over detectors as of
PypeIt 3.0.1, even with --ncpu.  So this script drives the per-detector
calibration step (pypeit_steps.calib_status_one) through
parallel.map_over_detectors itself, the same way exposure.reduce_exposure does.
These are PypeIt internals; if calib_all is parallelized upstream, replace
calibrate_setup() with PypeIt(...).calib_all().
"""

import argparse
import datetime as dt
import logging
import multiprocessing as mp
import os
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from socket import gethostname

# Detectors that must never be reduced, per spectrograph.  Mosaics containing a
# dead detector are reduced with the remaining detector(s) instead.
DEAD_DETECTORS = {
    'keck_deimos': [5],
}


def get_parsed_args():
    utdate = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")

    # The default output directory if a drpserver
    hostname = gethostname()
    output_default = "."
    if hostname in ["k1drpserver", "k2drpserver", "hqdrpserver"]:
        output_default = f"/{hostname[:2]}drpdata"

    parser = argparse.ArgumentParser(
        description="Run PypeIt on the calibration files for quicklook purposes.")
    parser.add_argument("spectrograph", type=str,
                        help="The PypeIt spectrograph name, e.g. 'keck_deimos'")
    parser.add_argument("--file_root", type=str, default=None,
                        help="Location of the calibration files (default /koadata)")
    parser.add_argument("--output", type=str, default=output_default,
                        help="Output directory for reduced files (default /drpdata)")
    parser.add_argument("--utdate", type=str, default=utdate,
                        help="UT date to use (YYYYMMDD, default today)")
    parser.add_argument("--ncpu", type=int, default=4,
                        help="Worker processes per setup, one per detector/mosaic "
                             "(default 4; PypeIt caps this at the number of detectors)")
    parser.add_argument("--nsetups", type=int, default=None,
                        help="Number of setups to calibrate at once (default: as many as "
                             "fit in the available CPUs at --ncpu each)")
    parser.add_argument("--overwrite", action="store_true", default=False,
                        help="Rebuild calibrations even if they already exist")
    return parser.parse_args()


def remove_dead_detectors(detectors, dead, allowed_mosaics):
    """
    Remove dead detectors from a list of detectors/mosaics.

    A mosaic containing a dead detector is replaced by the remaining detector
    if only one is left, or by the reduced mosaic if PypeIt allows it.
    """
    out = []
    for det in detectors:
        if isinstance(det, tuple):
            keep = tuple(d for d in det if d not in dead)
            if len(keep) == 0:
                continue
            if len(keep) == 1:
                out.append(keep[0])
            elif keep == det or keep in allowed_mosaics:
                out.append(keep)
            else:
                raise ValueError(f'Removing dead detectors from mosaic {det} leaves {keep}, '
                                 'which is not an allowed mosaic.')
        elif det not in dead:
            out.append(det)
    return out


def calibrate_setup(pypeit_file, ncpu, reuse_calibs, dead):
    """
    Build all calibrations in one .pypeit file, detectors in parallel.

    Runs in its own process.  The full PypeIt log goes to <pypeit_file>.log;
    only warnings and errors reach the console.

    Returns
    -------
    tuple
        (pypeit_file, list of failed "calib_ID/detector: step" strings,
        traceback string or None)
    """
    from pypeit import log, pypeit, parallel, pypeit_steps, qaWriter

    pypeit_file = Path(pypeit_file)
    log.init(level=logging.WARNING, log_file=pypeit_file.with_suffix('.log'),
             log_file_level=logging.INFO)
    try:
        pypeIt = pypeit.PypeIt(str(pypeit_file), redux_path=str(pypeit_file.parent),
                               calib_only=True, reuse_calibs=reuse_calibs, overwrite=True,
                               ncpu=ncpu)
        par = pypeIt.par
        spec = pypeIt.spectrograph
        # par holds the instrument defaults + configuration-specific values +
        # the file's parameters, so configuration-specific detector selections
        # are kept; only the dead detectors are removed.
        detectors = remove_dead_detectors(spec.select_detectors(subset=par['rdx']['detnum']),
                                          dead, getattr(spec, 'allowed_mosaics', []))
        if len(detectors) == 0:
            raise ValueError(f'No working detectors left for {pypeit_file}')
        par['rdx']['detnum'] = detectors
        log.info(f'Calibrating detectors: {detectors}')

        # Create the Calibrations directory up front.  In PypeIt 3.0.1,
        # Calibrations.__init__ does "if not exists: mkdir()", which races when
        # several detector workers start at once on a fresh directory.
        Path(pypeIt.calibrations_path).mkdir(parents=True, exist_ok=True)

        failed = []
        for calib_ID in pypeIt.fitstbl.calib_groups:
            if not any(pypeIt.fitstbl.find_calib_group(calib_ID)):
                continue
            status = parallel.map_over_detectors(
                pypeit_steps.calib_status_one, detectors,
                ncpu=par['rdx']['ncpu'],
                args=(pypeIt.spectrograph, pypeIt.fitstbl, par, calib_ID,
                      pypeIt.calibrations_path),
                kwargs=dict(reuse_calibs=reuse_calibs, run_state=pypeIt.run_state),
                label='detector')
            failed += [f'{calib_ID}/{det}: {step}'
                       for det, (success, step) in status.items() if not success]

        qaWriter.flush()
        pypeIt.build_qa()
        return str(pypeit_file), failed, None
    except Exception:
        return str(pypeit_file), [], traceback.format_exc()


def main():
    args = get_parsed_args()

    from pypeit.pypeitsetup import PypeItSetup
    from pypeit.scripts.ql import calib_manifest, match_to_calibs, merge_setups

    spectrograph = args.spectrograph
    output = (Path(args.output) / "pypeit_ql_cals" / spectrograph / args.utdate).absolute()
    output.mkdir(parents=True, exist_ok=True)
    os.chdir(output)

    file_root = args.file_root
    if file_root is None:
        instrument = spectrograph.split("_")[1].upper()
        file_root = f"/koadata/{instrument}/{args.utdate}/lev0"

    print("Spectrograph:", spectrograph)
    print("File root:", file_root)
    print("Output directory:", output)

    # Setup: identify frame types, configurations and calibration groups
    ps = PypeItSetup.from_file_root(file_root, spectrograph)
    ps.run(setup_only=True)

    # If this night was already (partly) calibrated, keep the existing setup
    # letters so new pypeit files line up with the existing Calibrations dirs.
    calibrated_setups = calib_manifest(output, spectrograph)
    if calibrated_setups is not None:
        calib_match = match_to_calibs(ps, output, calibrated_setups=calibrated_setups)
        ps.fitstbl['setup'] = merge_setups(list(calibrated_setups.keys()), calib_match,
                                           ps.fitstbl['setup'])
        ps.fitstbl.unique_configurations(force=True)

    # One quicklook calibration pypeit file per setup:
    #   <output>/<spectrograph>_<setup>/<spectrograph>_calib_<setup>.pypeit
    pypeit_files = ps.generate_ql_calib_pypeit_files(str(output), configs='all',
                                                     overwrite=True)

    dead = DEAD_DETECTORS.get(spectrograph, [])
    for pypeit_file in pypeit_files:
        print(f"Wrote {pypeit_file}")
    if dead:
        print(f"Skipping dead detector(s) {dead}")

    # Setups in parallel (PypeIt has no cross-setup parallelism); detectors
    # within a setup in parallel via PypeIt.  Keep setups x ncpu within the CPUs.
    ncpu = max(1, args.ncpu)
    nsetups = args.nsetups
    if nsetups is None:
        nsetups = max(1, ((os.cpu_count() or 2) - 1) // ncpu)
    nsetups = max(1, min(nsetups, len(pypeit_files)))
    print(f"Calibrating {len(pypeit_files)} setup(s), {nsetups} at a time, "
          f"up to {ncpu} detector processes each")

    # Outer pool workers are not daemonic, so each can start PypeIt's own
    # detector pool.  Use the same start method PypeIt uses (no plain fork).
    method = 'forkserver' if 'forkserver' in mp.get_all_start_methods() else 'spawn'
    nfail = 0
    with ProcessPoolExecutor(max_workers=nsetups, mp_context=mp.get_context(method)) as ex:
        futures = [ex.submit(calibrate_setup, f, ncpu, not args.overwrite, dead)
                   for f in pypeit_files]
        for fut in as_completed(futures):
            try:
                pypeit_file, failed, tb = fut.result()
            except Exception:
                # The worker process itself died (e.g. killed)
                nfail += 1
                print(f"Calibration worker crashed:\n{traceback.format_exc()}")
                continue
            log_file = Path(pypeit_file).with_suffix('.log')
            if tb is not None:
                nfail += 1
                print(f"Error calibrating {pypeit_file} (log: {log_file}):\n{tb}")
            elif failed:
                nfail += 1
                print(f"Calibrated {pypeit_file} with failures (log: {log_file}): "
                      + '; '.join(failed))
            else:
                print(f"Calibrated {pypeit_file}")

    return 1 if nfail else 0


if __name__ == "__main__":
    sys.exit(main())

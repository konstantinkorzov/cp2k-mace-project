#!/usr/bin/env python3
"""
Module that packs project artifacts into a ZIP.

Public function:
  make_artifacts_archive(cfg) -> str | None

What is packed:
  - mace_output/  in full (checkpoints, models, logs) under the "mace_output/"
    prefix;
  - from results/ only coordinate/force files (*.xyz) under the "results/"
    prefix.

What is NOT packed from results/:
  - intermediate CP2K files: *.inp, *.out, *.forces;
  - service files: failed_ids.txt, *_isolated_atom_energy.txt;
  - optimization log: opt.log;
  - web panel service files: main.log, main.pid, main.status.json;
  - the archive itself and its .tmp;
  - any other file not ending with ".xyz".
"""

import os
import zipfile


# File extensions from results/ that go into the archive.
# Currently only .xyz (coordinates + forces + energies).
RESULTS_ALLOWED_EXTS = {".xyz"}


def _iter_files(root_dir: str):
    """Generator of (full_path, rel_path) for every file under root_dir."""
    for dirpath, _dirnames, filenames in os.walk(root_dir):
        rel_dir = os.path.relpath(dirpath, root_dir)
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = fn if rel_dir == "." else os.path.join(rel_dir, fn)
            yield full, rel


def make_artifacts_archive(cfg: dict):
    """
    Create a ZIP with mace_output/ and the xyz files from results/.

    :param cfg: config dict; the keys used are:
        - "output_dir"   : the results/ directory
        - "mace_base_dir": the mace_output/ directory
        - "archive_file" : path of the resulting ZIP
    :return: path of the created archive, or None on error.
    """
    archive_file = cfg.get("archive_file")
    if not archive_file:
        print("[archive] cfg['archive_file'] is not set - skipping packing.")
        return None

    output_dir = cfg.get("output_dir")
    mace_base_dir = cfg.get("mace_base_dir")

    archive_abs = os.path.abspath(archive_file)
    archive_dir = os.path.dirname(archive_abs)
    if archive_dir:
        os.makedirs(archive_dir, exist_ok=True)

    print(f"\n[archive] Packing artifacts into {archive_abs} ...")

    tmp_path = archive_abs + ".tmp"
    added_results = []
    added_mace = 0

    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # --- results/: only .xyz ---
            if output_dir and os.path.isdir(output_dir):
                for full, rel in _iter_files(output_dir):
                    ext = os.path.splitext(full)[1].lower()
                    if ext not in RESULTS_ALLOWED_EXTS:
                        continue
                    # just in case the .xyz ends up under another name
                    if os.path.abspath(full) == archive_abs:
                        continue

                    element = cfg.get("element", "unknown")
                    arcname = os.path.join("results", element, rel)
                    zf.write(full, arcname)
                    added_results.append(arcname)

            # --- mace_output/: in full ---
            if mace_base_dir and os.path.isdir(mace_base_dir):
                for full, rel in _iter_files(mace_base_dir):
                    arcname = os.path.join("mace_output", rel)
                    zf.write(full, arcname)
                    added_mace += 1

        os.replace(tmp_path, archive_abs)
        size_mb = os.path.getsize(archive_abs) / (1024 * 1024)

        print(f"[archive]   results/:  {len(added_results)} file(s)")
        for name in added_results:
            print(f"[archive]     + {name}")
        print(f"[archive]   mace_output/: {added_mace} file(s)")

        print(f"[archive] OK: {archive_abs} ({size_mb:.2f} MB)")
        return archive_abs
    except Exception as e:
        print(f"[archive] FAILED to create the archive: {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return None

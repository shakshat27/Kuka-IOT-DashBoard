"""Rebuild krc_twin/data/mead_friction.* from the public ME-AD data set.

    pip install scipy
    python tools/build_mead_friction.py ME-AD.zip                 # all operations, about 5 minutes
    python tools/build_mead_friction.py ME-AD.zip --only 1051 --compare

Download ME-AD.zip (10.8 GB) from https://doi.org/10.5281/zenodo.20817530. Only its CSV files are read.
The healthy arm is identified once, on cycles 300 to 20,000 of operation 1053, and used for every operation.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import sys
import zipfile
from pathlib import Path

import numpy as np
from scipy.signal import butter, filtfilt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from krc_twin.dynamics import ArmGeometry  # noqa: E402
from krc_twin.wear import DATA, Trace, friction  # noqa: E402

DT = 0.003555  # s per sample
B, A = butter(3, 20 * 2 * DT)
# Approximate lengths; errors here are absorbed by the identified parameters.
GEO = ArmGeometry(np.array([[0, 0, 1], [0, 1, 0], [0, 1, 0], [0, 0, 1], [0, 1, 0], [0, 0, 1.0]]),
                  np.array([[0, 0, 0], [0, 0, .4], [0, 0, .74], [0, 0, .74], [0, 0, 1.11], [0, 0, 1.195]]),
                  np.array([1, 1, -1, -1, 1, 1.0]), np.zeros(6))


def trace(raw: bytes) -> Trace:
    """Columns: q, dq, ddq (6 each), then motor torque (6). Speeds are recomputed; samples near spikes are dropped."""
    a = np.loadtxt(io.BytesIO(raw), delimiter=",", ndmin=2)
    q, tau = filtfilt(B, A, a[:, :6], axis=0), filtfilt(B, A, a[:, 18:24], axis=0)
    dq = np.gradient(q, DT, axis=0)
    ddq = np.gradient(dq, DT, axis=0)
    good = np.convolve((np.abs(a[:, 12:18]) > 200).any(axis=1), np.ones(101), "same") == 0
    good[:25] = good[-25:] = False
    return Trace(*(x[good][::4] for x in (q, dq, ddq, tau)))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("zip")
    p.add_argument("--only", help="one operation, for a quick check")
    p.add_argument("--compare", action="store_true", help="compare with the shipped file and write nothing")
    args = p.parse_args()
    model = np.array(json.loads((DATA / "mead_friction.json").read_text(encoding="utf-8"))["healthy_model"])
    rows = []
    with zipfile.ZipFile(args.zip) as z:
        for name in z.namelist():
            m = re.search(r"/(\d{4})_CSV/.*\((\d+)-(\d+)\)\.csv$", name)
            if not m or (args.only and m[1] != args.only):
                continue
            x = trace(z.read(name))
            f = friction(GEO, model, x) if len(x.q) > 40 else [np.nan]
            if np.isfinite(f).all():
                rows.append((int(m[1]), int(m[2]), *f))
    rows.sort()
    if args.compare:
        with gzip.open(DATA / "mead_friction.csv.gz", "rt", encoding="utf-8") as g:
            shipped = {tuple(r[:2].astype(int)): r[2:] for r in np.loadtxt(g, delimiter=",", skiprows=1)}
        gaps = [np.abs(shipped[r[:2]] - r[2:]).max() for r in rows if r[:2] in shipped]
        print(f"{len(rows)} recordings, {len(gaps)} also in the shipped file, largest difference {max(gaps):.4f} Nm")
        return
    with gzip.GzipFile(DATA / "mead_friction.csv.gz", "wb", mtime=0) as g:
        g.write(b"operation,cycle,j1,j2,j3,j4,j5,j6\n")
        for r in rows:
            g.write((f"{r[0]},{r[1]}," + ",".join(f"{v:.3f}" for v in r[2:]) + "\n").encode())
    print(f"{len(rows)} recordings written")


if __name__ == "__main__":
    main()

__author__ = "Jianfeng Sun"
__version__ = "v1.0"
__copyright__ = "Copyright 2027"
__license__ = "GPL v3.0"
__email__ = "jianfeng.sunmt@gmail.com"
__maintainer__ = "Jianfeng Sun"

from pathlib import Path
import csv
import shutil
from urllib.request import urlopen

import numpy as np
from mdtraj.formats import XTCTrajectoryFile
from scipy.spatial import cKDTree


class MembraneContactProbability:
    def __init__(self, pdb_id, work_dir, cutoff_A, example_chain, example_resseq):
        self.pdb = pdb_id.lower()
        self.project, self.n_atoms, self.first, self.last = CASES[self.pdb]
        self.root = Path(work_dir)
        self.data = self.root / "inputs" / self.pdb
        self.data.mkdir(parents=True, exist_ok=True)
        self.cutoff_A = float(cutoff_A)
        self.example = (example_chain, int(example_resseq))
        if not np.isfinite(self.cutoff_A) or self.cutoff_A <= 0:
            raise ValueError("The distance cutoff must be a finite, positive value in angstroms.")

    def prepare(self):
        """Download missing trajectory, structure, and reference files.

        The XTC file contains coordinates. The MemProtMD CSV provides the
        original residue numbers and reference contact probabilities.
        """
        ox = ("https://memprotmd.bioch.ox.ac.uk/data/memprotmd/simulations/"
              f"{self.pdb}_default_dppc/files")
        md = f"https://oxford.mddbr.eu/api/rest/v1/projects/{self.project}/files"
        links = [f"{ox}/contacts/by_resid_postprocess.csv",
                 f"{ox}/structures/group_tail.contacts.pdb",
                 f"{md}/structure.pdb", f"{md}/trajectory.xtc"]
        for url in links:
            path = self.data / url.rsplit("/", 1)[-1]
            if path.is_file() and path.stat().st_size:
                continue
            print("Downloading", url, flush=True)
            tmp = path.with_suffix(path.suffix + ".part")
            with urlopen(url, timeout=120) as response, tmp.open("wb") as out:
                shutil.copyfileobj(response, out)
                length = response.headers.get("Content-Length")
            if not tmp.stat().st_size or (length and tmp.stat().st_size != int(length)):
                raise IOError(f"Download incomplete. Rerun the script to download {path.name}")
            tmp.replace(path)

    def read_mapping(self):
        """Map one-based coarse-grained residue indices to original PDB numbers.

        Verify the chain IDs, residue order, and residue names against the CSV.
        """
        with (self.data / "by_resid_postprocess.csv").open(encoding="utf-8-sig") as f:
            self.rows = list(csv.DictReader(f))
        self.ids = [(r["chainID"], int(r["resSeq"])) for r in self.rows]
        expected = [(c, i) for c in "AB" for i in range(self.first, self.last + 1)]
        if self.ids != expected or self.example not in self.ids:
            raise ValueError("The chain ID or residue number does not match the selected structure.")
        self.official = np.array([float(r["group=Tail"]) for r in self.rows])
        if not np.all((self.official >= 0) & (self.official <= 1)):
            raise ValueError("MemProtMD contact probabilities must be between 0 and 1.")

        atoms = [s for s in (self.data / "structure.pdb").read_text().splitlines()
                 if s.startswith(("ATOM  ", "HETATM"))]
        prot, tail, residue_index = [], [], []
        for k, line in enumerate(atoms):
            atom, res = line[12:16].strip(), line[17:21].strip()
            if res == "DPPC":
                if atom in TAIL_NAMES:
                    tail.append(k)
                continue
            i = int(line[22:26]) - 1
            if not (0 <= i < len(self.rows)) or (line[21], res) != (
                    self.rows[i]["chainID"], self.rows[i]["resName"]):
                raise ValueError(f"Coarse-grained bead {k+1} does not match the MemProtMD residue record.")
            prot.append(k)
            residue_index.append(i)
        n_lipids = sum(s[17:21] == "DPPC" and s[12:16].strip() == "PO4" for s in atoms)
        if (len(atoms) != self.n_atoms or not n_lipids or len(tail) != 8 * n_lipids
                or set(residue_index) != set(range(len(self.rows)))):
            raise ValueError("The structure has missing residues or an unexpected bead count.")
        self.prot = np.array(prot)
        self.tail = np.array(tail)
        self.residue_index = np.array(residue_index)
        # In the tail-contact PDB, each C-alpha B-factor stores the residue's
        # lipid-tail contact probability rounded to two decimal places.
        ca = [s for s in (self.data / "group_tail.contacts.pdb").read_text().splitlines()
              if s.startswith("ATOM  ") and s[12:16].strip() == "CA"]
        if [s[17:20] for s in ca] != [r["resName"] for r in self.rows]:
            raise ValueError("The residue order differs between the tail-contact PDB and the CSV file.")
        self.ca_tail = np.array([float(s[60:66]) for s in ca])
        if np.max(abs(self.ca_tail - self.official)) > 0.005001:
            raise ValueError("The PDB and CSV contact probabilities differ by more than the two-decimal rounding tolerance.")

    def distances_A(self, xyz, box):
        """Return each residue's minimum distance to a DPPC tail bead in angstroms.

        Consider all beads in each residue and apply periodic boundaries.
        """
        lengths = np.diag(box).astype(float)
        if np.any(lengths <= 0) or not np.allclose(box, np.diag(lengths)):
            raise ValueError("This example requires an orthorhombic periodic box with positive side lengths.")
        # Wrap coordinates into the box. The boxsize argument enables periodic searches.
        tree = cKDTree(xyz[self.tail] % lengths, boxsize=lengths)
        nearest_nm = tree.query(xyz[self.prot] % lengths, k=1)[0]
        dmin_nm = np.full(len(self.rows), np.inf)
        np.minimum.at(dmin_nm, self.residue_index, nearest_nm)
        return 10.0 * dmin_nm  # Convert MDTraj distances from nm to angstroms.

    def calculate(self):
        """Use all frames in each XTC file, which already spans the 800 ns analysis window."""
        with XTCTrajectoryFile(str(self.data / "trajectory.xtc"), "r") as xtc:
            xyz, ps, _, boxes = xtc.read()
        if (xyz.shape != (4001, self.n_atoms, 3) or boxes is None
                or not np.allclose(np.diff(ps), 200.0)):
            raise ValueError("Check the frame count, bead count, periodic box, and sampling interval in the XTC file.")
        self.time_ns = ps.astype(float) / 1000
        self.dmin = np.array([self.distances_A(x, b) for x, b in zip(xyz, boxes)])
        # Count at most one contact per residue per frame, then average over frames.
        self.hit = self.dmin < self.cutoff_A
        self.n_hit = self.hit.sum(axis=0)
        self.mcp = self.hit.mean(axis=0)

    def save_results(self):
        prefix = self.pdb.upper()
        table = self.root / f"{prefix}_MCP.csv"
        with table.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["PDB", "chain", "resSeq", "resName", "cutoff_A", "n_contact",
                        "n_frames", "MCP_XTC", "MCP_MemProtMD", "abs_difference",
                        "tail_PDB_CA_Bfactor"])
            for i, r in enumerate(self.rows):
                w.writerow([prefix, *self.ids[i], r["resName"], self.cutoff_A,
                            self.n_hit[i], len(self.hit), f"{self.mcp[i]:.9f}",
                            f"{self.official[i]:.5f}", f"{abs(self.mcp[i]-self.official[i]):.9f}",
                            f"{self.ca_tail[i]:.2f}"])
        j = self.ids.index(self.example)
        chain, number = self.example
        label = f"{chain}_{self.rows[j]['resName']}{number}"
        with (self.root / f"{prefix}_{label}_frames.csv").open(
                "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["frame_0based", "xtc_time_ns", "elapsed_ns", "min_distance_A",
                        "cutoff_A", "contact"])
            for k, t in enumerate(self.time_ns):
                w.writerow([k, f"{t:.1f}", f"{t-self.time_ns[0]:.1f}",
                            f"{self.dmin[k,j]:.9f}", self.cutoff_A, int(self.hit[k,j])])
        print(f"{prefix} {label}: {self.n_hit[j]}/{len(self.hit)} = {self.mcp[j]:.8f}")
        print(f"MemProtMD group=Tail (6 angstroms): {self.official[j]:.5f}")
        if self.cutoff_A == 6.0:
            error = abs(self.mcp - self.official)
            print(f"Residues: {len(error)} | MAE: {error.mean():.8f} | max: {error.max():.8f}")
        else:
            print("MemProtMD uses a 6-angstrom cutoff. Differences at other cutoffs do not measure reproducibility.")
        print("Saved:", table)

    def run(self):
        self.prepare()
        self.read_mapping()
        self.calculate()
        self.save_results()


if __name__ == "__main__":
    # Adjust these settings for either of the two supported glycophorin A systems.
    # Each tuple gives the MDDB accession, total bead count, and first and last PDB residue numbers per chain.
    CASES = {"2kpe": ("A04ZV", 2278, 70, 98), "1afo": ("A04JR", 2576, 62, 101)}
    TAIL_NAMES = {f"C{i}{side}" for i in range(1, 5) for side in "AB"}

    pdb_id = "2kpe"          # Use "1afo" for the other case. Its first run requires internet access.
    work_dir = Path(__file__).resolve().parent
    cutoff_A = 6.0
    example_chain = "A"
    example_resseq = 75
    job = MembraneContactProbability(pdb_id, work_dir, cutoff_A, example_chain, example_resseq)
    job.run()

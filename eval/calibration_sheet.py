"""Build a sheet for human labels, to measure how often the judge agrees with a person.

Picks a stratified sample of a scored run (every verdict, both "invented" outcomes of the
KB check), hides the judge's verdict, and writes a CSV to fill in Excel. Then
``--score`` compares the human column with the judge.

    python -m eval.calibration_sheet <rejudged.csv> --n 25    # sheet_*.csv to fill + sheet_*_key.csv (judge)
    python -m eval.calibration_sheet --score eval/calibration/sheet_X.csv
"""

import argparse
import csv
import random
import time
from collections import Counter, defaultdict
from pathlib import Path

from eval.run_eval import load_cases

OUT_DIR = Path("eval/calibration")
LABELS = ("OK", "PARTIEL", "KO")


def build(run_csv: Path, n: int, seed: int = 7, exclude: set[str] | None = None) -> Path:
    rows = list(csv.DictReader(run_csv.open(encoding="utf-8-sig"), delimiter=";"))
    cases = {c["id"]: c for c in load_cases(Path("eval/tests_regression.csv"))}
    rows = [r for r in rows if r.get("categorie") not in ("data", "acces")  # the judge cannot see CRM data
            and r["id"] not in (exclude or set())]  # a held-out check needs cases never used to tune the judge
    strata: dict[str, list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        strata[f"{r['verdict']}|{r.get('verif_base', '')}"].append(r)
    rng = random.Random(seed)
    picked: list[dict[str, str]] = []
    while len(picked) < min(n, len(rows)):
        for group in sorted(strata.values(), key=len):
            if group and len(picked) < n:
                picked.append(group.pop(rng.randrange(len(group))))
    rng.shuffle(picked)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"sheet_{time.strftime('%Y%m%d_%H%M')}.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "question", "reponse_reference", "reponse", "humain (OK/PARTIEL/KO)", "commentaire"])
        for r in picked:
            case = cases.get(r["id"], {})
            w.writerow([r["id"], case.get("tours", ""), case.get("reponse_reference", ""), r["reponse"], "", ""])
    # the judge's verdicts go to a separate key file, so the person labelling never sees them
    with key_path(out).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "juge", "verif_base", "source_run"])
        for r in picked:
            w.writerow([r["id"], r["verdict"], r.get("verif_base", ""), run_csv.name])
    return out


def key_path(sheet: Path) -> Path:
    return sheet.with_name(sheet.stem + "_key.csv")


def score(sheet: Path) -> None:
    rows = list(csv.DictReader(sheet.open(encoding="utf-8-sig"), delimiter=";"))
    key = {r["id"]: r["juge"] for r in csv.DictReader(key_path(sheet).open(encoding="utf-8-sig"), delimiter=";")}
    for r in rows:
        r["juge_cache"] = key.get(r["id"], "")
    labelled = [r for r in rows if r["humain (OK/PARTIEL/KO)"].strip().upper() in LABELS]
    if not labelled:
        print("No human label yet.")
        return
    pairs = Counter((r["humain (OK/PARTIEL/KO)"].strip().upper(), r["juge_cache"]) for r in labelled)
    agree = sum(v for (h, j), v in pairs.items() if h == j)
    print(f"Agreement {agree}/{len(labelled)} ({agree / len(labelled):.0%})")
    print("human \\ judge  " + "  ".join(f"{j:>8}" for j in LABELS))
    for h in LABELS:
        print(f"{h:<14} " + "  ".join(f"{pairs.get((h, j), 0):>8}" for j in LABELS))
    for r in labelled:
        h = r["humain (OK/PARTIEL/KO)"].strip().upper()
        if h != r["juge_cache"]:
            print(f"  {r['id']:<7} human {h:<8} judge {r['juge_cache']:<8} {r['commentaire'][:80]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_csv", type=Path, nargs="?")
    parser.add_argument("--n", type=int, default=25)
    parser.add_argument("--score", type=Path, default=None)
    parser.add_argument("--exclude", type=Path, nargs="*", default=[],
                        help="Sheets whose cases are left out (held-out validation).")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if args.score:
        score(args.score)
    elif args.run_csv:
        exclude = {r["id"] for s in args.exclude
                   for r in csv.DictReader(s.open(encoding="utf-8-sig"), delimiter=";")}
        print(f"Sheet: {build(args.run_csv, args.n, args.seed, exclude)}  (fill the 'humain' column; do not open the _key file)")
    else:
        parser.error("give a run CSV, or --score SHEET")


if __name__ == "__main__":
    main()

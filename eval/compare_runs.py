"""Compare two runs case by case: what improved, what regressed.

    python -m eval.compare_runs eval/reports/code_run_A.csv eval/reports/code_run_B.csv

Only cases present in both runs are compared, so a smoke or failed-only run can
be compared with a full baseline.
"""

import argparse
import csv
from pathlib import Path

from eval.scoring import VERDICT_RANK

# Higher is better.
SCORE = {"OK": 3, "PARTIEL": 2, "A_REVOIR": 1, "KO": 0}


def load(path: Path) -> dict[str, dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {r["id"]: r for r in csv.DictReader(f, delimiter=";")}


def compare(before: dict[str, dict[str, str]], after: dict[str, dict[str, str]]) -> dict[str, list]:
    common = [i for i in after if i in before]
    result: dict[str, list] = {"improved": [], "regressed": [], "unchanged": []}
    for case_id in common:
        a, b = before[case_id]["verdict"], after[case_id]["verdict"]
        delta = SCORE.get(b, 0) - SCORE.get(a, 0)
        bucket = "improved" if delta > 0 else "regressed" if delta < 0 else "unchanged"
        result[bucket].append((case_id, a, b, after[case_id].get("juge_raison", "")))
    return result


def counts(rows: list[dict[str, str]]) -> str:
    return " / ".join(f"{v} {sum(r['verdict'] == v for r in rows)}" for v in VERDICT_RANK)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()

    before, after = load(args.before), load(args.after)
    result = compare(before, after)
    common = [i for i in after if i in before]
    print(f"{len(common)} case(s) in both runs")
    print(f"  before: {counts([before[i] for i in common])}")
    print(f"  after:  {counts([after[i] for i in common])}")
    for bucket in ("regressed", "improved"):
        print(f"\n{bucket.upper()} ({len(result[bucket])})")
        for case_id, a, b, reason in result[bucket]:
            critical = " [critique]" if after[case_id].get("critique") == "oui" else ""
            print(f"  {case_id:<7} {a:<8} -> {b:<8}{critical} {reason[:110]}")
    print(f"\nunchanged: {len(result['unchanged'])}")


if __name__ == "__main__":
    main()

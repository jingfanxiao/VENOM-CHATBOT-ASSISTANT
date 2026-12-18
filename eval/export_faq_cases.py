"""Write the regression cases of the approved back-office answers (P9).

    python -m eval.export_faq_cases                  # -> eval/tests_faq_bo.csv
    python -m eval.run_eval --csv eval/tests_faq_bo.csv --label "FAQ back-office"

Same columns as tests_regression.csv; ids KBF-<ticket>-<n>. Kept apart from the 89 cases so
the report shows them separately.
"""

import argparse
import csv
from pathlib import Path

from app.escalation.knowledge import REGRESSION_COLUMNS, regression_cases
from app.escalation.store import get_ticket_store


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("eval/tests_faq_bo.csv"))
    args = parser.parse_args()
    cases = regression_cases(get_ticket_store().candidates(status="APPROVED", limit=10_000))
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=REGRESSION_COLUMNS, delimiter=";")
        writer.writeheader()
        writer.writerows(cases)
    print(f"{len(cases)} cases written to {args.out}")


if __name__ == "__main__":
    main()

"""Check whether the judge's "invente" flags are real hallucinations.

The judge only compares the answer with the reference answer, so any detail that
comes from the knowledge base but is missing from the reference counts as
"invented". This script re-retrieves the passages for each flagged case, lists
the answer's claims that are not in the reference, and checks each one against
the passages.

    python -m eval.check_inventions eval/reports/code_run_20261211_1633.csv
    python -m eval.check_inventions <run.csv> --ids FAQ01,FAQ03
"""

import argparse
import csv
import json
import re
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mistralai.client import Mistral

from app.config import get_settings
from app.llm import message_text
from app.rag.retrieve import HybridRetriever

CHECK_PROMPT = """Tu vérifies la fidélité d'une réponse d'assistant à ses sources.

Réponse de référence (validée par le métier) :
{reference}

Réponse de l'assistant :
{answer}

Extraits de la base de connaissances que l'assistant avait sous les yeux :
{passages}

Tâche :
1. Liste chaque affirmation factuelle de la réponse de l'assistant qui N'EST PAS dans la réponse de référence
   (délais, chiffres, statuts, étapes, interlocuteurs, outils, conditions). Ignore la mise en forme et les reformulations
   d'une idée déjà présente dans la référence.
2. Pour chacune, donne un statut :
   - "soutenu" : l'information figure explicitement dans les extraits (cite un court passage en preuve) ;
   - "non_soutenu" : absente des extraits, ou contredite par eux ;
   - "citation" : simple mention de source ou de document (nom de fichier, "Document 3"), pas un fait métier.

Réponds uniquement en JSON :
{{"affirmations": [{{"affirmation": "...", "statut": "soutenu|non_soutenu|citation", "preuve": "..."}}]}}
"""

STATUSES = ("soutenu", "non_soutenu", "citation")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def evidence_found(preuve: str, passages: str) -> bool:
    """True if a quoted part of the evidence (>= 20 chars) appears verbatim in the passages."""
    haystack = _norm(passages)
    parts = re.findall(r"[«'\"“]([^»'\"”]{20,})[»'\"”]", preuve) or [preuve]
    for part in parts:
        needle = _norm(re.sub(r"^\s*extrait\s*\d+\s*:", "", part, flags=re.IGNORECASE))
        if len(needle) >= 20 and needle in haystack:
            return True
    return False


def classify(claims: list[dict[str, str]]) -> str:
    counts = Counter(c["statut"] for c in claims)
    if counts["non_soutenu"]:
        return "invention_reelle"
    if counts["soutenu"]:
        return "ajout_soutenu"  # judge too strict: extra details come from the sources
    if counts["citation"]:
        return "citation_seule"
    return "aucun_ajout"


def check_case(client: Mistral, model: str, retriever: HybridRetriever, row: dict[str, str],
               reference: str, top_k: int, max_attempts: int = 4) -> dict[str, Any]:
    query = row.get("standalone_query") or row.get("question") or ""
    docs = retriever.retrieve(query=query, top_k=top_k)
    passages = "\n\n---\n\n".join(f"[{d.source_file}]\n{d.content}" for d in docs)
    prompt = CHECK_PROMPT.format(reference=reference or "(aucune)", answer=row["reponse"], passages=passages)
    wait = 5.0
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.chat.complete(
                model=model,
                temperature=0,
                response_format={"type": "json_object"},
                messages=[{"role": "user", "content": prompt}],
            )
            text = message_text(response.choices[0].message)
            match = re.search(r"\{.*\}", text, re.DOTALL)
            data = json.loads(match.group(0) if match else text)
            claims = [
                {"affirmation": str(c.get("affirmation", "")), "statut": c.get("statut", "non_soutenu"),
                 "preuve": str(c.get("preuve", ""))[:200]}
                for c in data.get("affirmations", [])
            ]
            for c in claims:
                if c["statut"] not in STATUSES:
                    c["statut"] = "non_soutenu"
                c["preuve_ok"] = c["statut"] != "soutenu" or evidence_found(c["preuve"], passages)
            return {"claims": claims, "classe": classify(claims), "erreur": ""}
        except Exception as exc:
            if attempt == max_attempts:
                return {"claims": [], "classe": "erreur", "erreur": str(exc)[:200]}
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_csv", type=Path)
    parser.add_argument("--csv", type=Path, default=Path("eval/tests_regression.csv"))
    parser.add_argument("--ids", default="")
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument("--model", default=None, help="Default: JUDGE_MODEL (mistral-large-latest).")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    settings = get_settings()
    model = args.model or settings.judge_model
    with args.csv.open(encoding="utf-8-sig", newline="") as f:
        references = {c["id"]: c.get("reponse_reference", "") for c in csv.DictReader(f, delimiter=";")}
    with args.run_csv.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    ids = {i.strip() for i in args.ids.split(",") if i.strip()}
    rows = [r for r in rows if r["id"] in ids] if ids else [r for r in rows if r.get("juge_invente") == "True"]
    print(f"{len(rows)} case(s) to check with {model}")

    client = Mistral(api_key=settings.mistral_api_key)
    retriever = HybridRetriever()

    def work(row: dict[str, str]) -> dict[str, Any]:
        res = check_case(client, model, retriever, row, references.get(row["id"], ""), args.top_k)
        counts = Counter(c["statut"] for c in res["claims"])
        print(f"{row['id']:<7} {res['classe']:<17} soutenu={counts['soutenu']} non_soutenu={counts['non_soutenu']} "
              f"citation={counts['citation']} preuve_introuvable={sum(not c['preuve_ok'] for c in res['claims'])} {res['erreur']}")
        return {
            "id": row["id"],
            "verdict": row.get("verdict", ""),
            "juge_correct": row.get("juge_correct", ""),
            "hit": row.get("hit", ""),
            "classe": res["classe"],
            "n_soutenu": counts["soutenu"],
            "n_non_soutenu": counts["non_soutenu"],
            "n_citation": counts["citation"],
            "n_preuve_introuvable": sum(not c["preuve_ok"] for c in res["claims"]),
            "non_soutenu": " | ".join(c["affirmation"] for c in res["claims"] if c["statut"] == "non_soutenu"),
            "soutenu": " | ".join(f"{c['affirmation']} <= « {c['preuve']} »" for c in res["claims"]
                                  if c["statut"] == "soutenu"),
            "juge_raison": row.get("juge_raison", ""),
            "erreur": res["erreur"],
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        out = list(pool.map(work, rows))
    out.sort(key=lambda r: r["id"])

    out_csv = args.run_csv.with_name(f"{args.run_csv.stem}__inventions_{time.strftime('%Y%m%d_%H%M')}.csv")
    if out:
        with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(out[0].keys()), delimiter=";")
            writer.writeheader()
            writer.writerows(out)
    by_class = Counter(r["classe"] for r in out)
    by_class_correct = Counter((r["classe"], r["juge_correct"]) for r in out)
    print(f"\n{dict(by_class)}\nby (classe, juge_correct): {dict(by_class_correct)}\nDetails: {out_csv}")


if __name__ == "__main__":
    main()

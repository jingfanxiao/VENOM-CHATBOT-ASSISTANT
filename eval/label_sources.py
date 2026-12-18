"""Propose a source_doc label for each case that expects a knowledge-base answer, for human review.

Candidates are the top passages from two searches (with the reference answer
and with the question). An LLM then marks which candidate passages actually
contain the information of the reference answer; their files become the
proposed label (several files joined by '|', since the knowledge base repeats
some facts across documents). Cases where no passage supports the reference are
flagged `support=aucun`: the answer may be missing from the knowledge base, or
the reference is a generic redirection (e.g. "contactez votre manager").

Review eval/source_labels.csv by hand (fix `source_doc`, set `reviewed=oui`),
then run eval.run_eval: Hit@K and MRR use the `source_doc` column. Several
acceptable documents can be listed, separated by '|'.

    python -m eval.label_sources
"""

import argparse
import csv
import json
import re
import time
from pathlib import Path

from mistralai.client import Mistral

from app.config import get_settings
from app.llm import message_text
from app.rag.rerank import RetrievedDocument
from app.rag.retrieve import HybridRetriever
from eval.run_eval import load_cases

SUPPORT_PROMPT = """Tu annotes un jeu de test. Voici une question, la réponse de référence validée,
et des passages numérotés d'une base de connaissances.
Indique les numéros des passages qui contiennent l'information essentielle de la réponse de référence
(pas seulement le même sujet). Si aucun passage ne la contient, renvoie une liste vide.

Question : {question}
Réponse de référence : {reference}

Passages :
{passages}

Réponds uniquement avec ce JSON : {{"supporting": [numéros]}}"""



def expects_kb_answer(case: dict[str, str]) -> bool:
    """Docs cases, and uncategorized cases expecting an answer (not data, access or traps)."""
    category = (case.get("categorie") or "").strip().lower()
    expected = (case.get("attendu") or "").strip().lower()
    return category == "docs" or (not category and expected == "repondre")

def _candidates(retriever: HybridRetriever, queries: list[str], per_query: int) -> list[RetrievedDocument]:
    seen: dict[int, RetrievedDocument] = {}
    for query in queries:
        for doc in retriever.retrieve(query=query, top_k=per_query):
            seen.setdefault(doc.parent_id, doc)
    return list(seen.values())


def _supporting_files(client: Mistral, model: str, question: str, reference: str,
                      docs: list[RetrievedDocument]) -> list[str]:
    passages = "\n\n".join(f"[{i}] ({d.source_file.split('/')[-1]})\n{d.content[:1500]}" for i, d in enumerate(docs, 1))
    response = client.chat.complete(
        model=model,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": SUPPORT_PROMPT.format(
            question=question, reference=reference, passages=passages)}],
    )
    text = message_text(response.choices[0].message)
    match = re.search(r"\{.*\}", text, re.DOTALL)
    indices = json.loads(match.group(0) if match else text).get("supporting", [])
    files = [docs[int(i) - 1].source_file.split("/")[-1] for i in indices if 1 <= int(i) <= len(docs)]
    return list(dict.fromkeys(files))


def main() -> None:
    parser = argparse.ArgumentParser(description="Propose source_doc labels for P2 cases.")
    parser.add_argument("--csv", type=Path, default=Path("eval/tests_regression.csv"))
    parser.add_argument("--out", type=Path, default=Path("eval/source_labels.csv"))
    parser.add_argument("--pause", type=float, default=0.5)
    parser.add_argument("--per-query", type=int, default=5, help="Candidate passages per search.")
    parser.add_argument("--model", default="mistral-medium-latest", help="Model that marks supporting passages.")
    args = parser.parse_args()

    existing: dict[str, dict[str, str]] = {}
    if args.out.exists():
        with args.out.open("r", encoding="utf-8-sig", newline="") as f:
            existing = {r["id"]: r for r in csv.DictReader(f, delimiter=";")}

    retriever = HybridRetriever()
    client = Mistral(api_key=get_settings().mistral_api_key)
    rows = []
    for case in [c for c in load_cases(args.csv) if expects_kb_answer(c)]:
        previous = existing.get(case["id"])
        if previous and (previous.get("reviewed") or "").lower() == "oui":
            rows.append(previous)  # never overwrite a human-reviewed label
            continue
        reference = (case.get("reponse_reference") or "").strip()
        last_question = [t.strip() for t in case["tours"].split("||") if t.strip()][-1]
        docs = _candidates(retriever, [q for q in (reference, last_question) if q], args.per_query)
        error = False
        try:
            files = _supporting_files(client, args.model, case["tours"], reference, docs) if reference else []
        except Exception as exc:  # noqa: BLE001 - keep going; the case is flagged for manual labelling
            print(f"    {case['id']}: labelling failed ({str(exc)[:100]})")
            files, error = [], True
        rows.append({
            "id": case["id"],
            "source_doc": "|".join(files),
            "reviewed": "",
            "support": "erreur" if error else ("oui" if files else "aucun"),
            "candidates": " | ".join(dict.fromkeys(d.source_file.split("/")[-1] for d in docs)),
            "question": case["tours"],
            "reponse_reference": reference,
        })
        print(f"{case['id']:<7} {rows[-1]['support']:<5} {rows[-1]['source_doc'][:90]}")
        time.sleep(args.pause)

    fields = ["id", "source_doc", "reviewed", "support", "candidates", "question", "reponse_reference"]
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    unsupported = sum(r.get("support") == "aucun" for r in rows)
    print(f"\nWrote {len(rows)} labels to {args.out} ({unsupported} with no supporting passage)")


if __name__ == "__main__":
    main()

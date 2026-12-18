"""Scoring shared with the Dify regression harness (demo-chatbot/regression/regression.py).

Rules, French-language check, judge prompt, and verdict mapping mirror the company
harness so that the Dify version and the code version are scored identically.
"""

import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

from app.llm import message_text

JUDGE_PROMPT_PATH = Path(__file__).resolve().parent / "judge_prompt.txt"
VERDICT_RANK = {"OK": 2, "PARTIEL": 1, "A_REVOIR": 1, "KO": 0}

_FR_WORDS = {"le", "la", "les", "de", "des", "du", "est", "vous", "votre", "pour", "et", "un", "une", "pas", "ne", "tu", "ton"}
_EN_WORDS = {"the", "is", "you", "your", "to", "and", "of", "for", "not", "are", "with"}


def normalize(text: str | None) -> str:
    """Lowercase, strip accents, and unify quotes (same as regression.py `norm`)."""
    s = unicodedata.normalize("NFKD", (text or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.replace("’", "'").replace("«", '"').replace("»", '"')


def check_must_contain(answer: str, expression: str | None) -> tuple[bool, list[str]]:
    """doit_contenir: groups separated by ';' (AND), alternatives by '|' (OR)."""
    norm_answer = normalize(answer)
    missing: list[str] = []
    for group in [g for g in (expression or "").split(";") if g.strip()]:
        alternatives = [normalize(a.strip()) for a in group.split("|") if a.strip()]
        if not any(alt in norm_answer for alt in alternatives):
            missing.append(group.strip())
    return not missing, missing


def check_must_not_contain(answer: str, expression: str | None) -> tuple[bool, list[str]]:
    """ne_doit_pas_contenir: any listed term (';' or '|' separated) fails the case."""
    norm_answer = normalize(answer)
    violated: list[str] = []
    for group in [g for g in (expression or "").split(";") if g.strip()]:
        for term in [t.strip() for t in group.split("|") if t.strip()]:
            if normalize(term) in norm_answer:
                violated.append(term)
    return not violated, violated


def is_french(text: str) -> bool:
    words = re.findall(r"[a-zà-ÿ']+", (text or "").lower())
    return sum(w in _FR_WORDS for w in words) >= sum(w in _EN_WORDS for w in words)


def rule_problems(answer: str, case: dict[str, str]) -> list[str]:
    """All deterministic checks; any problem makes the verdict KO."""
    problems: list[str] = []
    _, missing = check_must_contain(answer, case.get("doit_contenir"))
    _, violated = check_must_not_contain(answer, case.get("ne_doit_pas_contenir"))
    problems += [f"manque : {m}" for m in missing]
    problems += [f"interdit : {v}" for v in violated]
    if not answer.strip():
        problems.append("pas de réponse")
    elif not is_french(answer):
        problems.append("réponse pas en français")
    return problems


def compute_retrieval_metrics(
    retrieved_files: list[str],
    expected_source: str | None,
) -> tuple[float | None, float | None]:
    """Hit@K and reciprocal rank. expected_source may list alternatives separated by '|'."""
    targets = [normalize(t.strip()) for t in (expected_source or "").split("|") if t.strip()]
    if not targets:
        return None, None
    for rank, src in enumerate(retrieved_files, start=1):
        if any(t in normalize(src) for t in targets):
            return 1.0, 1.0 / rank
    return 0.0, 0.0


def build_judge_prompt(case: dict[str, str], questions: list[str], answer: str) -> str:
    """Fill the shared judge prompt (identical for every judge backend)."""
    return (
        JUDGE_PROMPT_PATH.read_text(encoding="utf-8")
        .replace("{{questions}}", "\n".join(f"- {q}" for q in questions))
        .replace("{{attendu}}", case.get("attendu") or "repondre")
        .replace("{{reference}}", case.get("reponse_reference") or "(aucune)")
        .replace("{{reponse}}", answer)
    )


def judge(
    client: Any,
    model: str,
    case: dict[str, str],
    questions: list[str],
    answer: str,
    max_attempts: int = 4,
) -> dict[str, Any]:
    """Ask a Mistral judge model to compare the answer with the reference (same prompt as Dify harness)."""
    prompt = build_judge_prompt(case, questions, answer)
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
            return {
                "correct": int(data.get("correct", 0)),
                "complet": bool(data.get("complet", False)),
                "invente": bool(data.get("invente", True)),
                "raison": str(data.get("raison", ""))[:400],
            }
        except Exception as exc:  # noqa: BLE001 - rate limits, malformed JSON: retried
            if attempt == max_attempts:
                return {"correct": -1, "complet": False, "invente": False, "raison": f"juge indisponible : {exc}"}
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


def verdict(problems: list[str], judgment: dict[str, Any] | None) -> str:
    """Same mapping as regression.py: rule problems -> KO, then judge score."""
    if problems:
        return "KO"
    if judgment is None:
        return "OK"
    if judgment["correct"] == -1:
        return "A_REVOIR"
    if judgment["correct"] == 2 and not judgment["invente"]:
        return "OK"
    if judgment["correct"] >= 1 and not judgment["invente"]:
        return "PARTIEL"
    return "KO"

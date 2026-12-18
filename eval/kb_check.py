"""Second stage of the judge: are the "invented" details in the knowledge base?

The reference-based judge only sees the business reference answer, so a detail that is
correct and comes from the knowledge base, but is missing from the short reference, is
flagged as invented. ``GroundedJudge`` keeps the judge's verdict and, only when it flags
an invention, asks a checker to list the extra claims and quote their evidence.

Version-neutral by design: passages are retrieved from the shared knowledge base with the
question and with the answer itself, never taken from the system under test. A Dify
answer and a code answer are therefore checked against the same material.

Code decides (same rule as the answerability gate): a claim counts as supported only if
its quoted evidence is found verbatim in a passage. A claim the model calls supported but
whose quote cannot be found counts as unsupported.
"""

import hashlib
import json
import re
import threading
import time
from collections import Counter
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.llm import message_text
from app.rag.grounding import ELLIPSIS, MIN_QUOTE_CHARS, normalize, quote_in_passage

CACHE_PATH = Path(__file__).resolve().parent / ".cache" / "kb_checks.jsonl"

CHECK_PROMPT = """Tu vérifies si les ajouts d'une réponse d'assistant sont présents dans la base de connaissances.

Question du vendeur :
{questions}

Réponse de référence (validée par le métier) :
{reference}

Réponse de l'assistant :
{answer}

Extraits de la base de connaissances :
{passages}

Tâche :
1. Liste chaque affirmation factuelle de la réponse de l'assistant qui N'EST PAS dans la réponse de référence
   (délais, chiffres, statuts, étapes, interlocuteurs, outils, conditions, adresses, numéros).
   Ignore la mise en forme, les formules de politesse et les reformulations d'une idée déjà dans la référence.
   Ignore aussi ce que l'assistant dit de sa propre recherche (« je n'ai pas trouvé… », « la base ne précise
   pas… ») et le simple renvoi vers le manager ou le back-office : ce ne sont pas des faits métier.
2. Pour chacune, donne un statut :
   - "soutenu" : l'information figure explicitement dans un extrait ;
   - "non_soutenu" : absente des extraits, ou contredite par eux ;
   - "citation" : simple mention de source ou de document, pas un fait métier.
3. Pour "soutenu", "preuve" est une COPIE EXACTE d'un passage d'extrait (au moins 6 mots), sans nom de
   document ni commentaire. Pour relier deux morceaux éloignés, sépare-les par [...].

Réponds uniquement en JSON :
{{"affirmations": [{{"affirmation": "...", "statut": "soutenu|non_soutenu|citation", "preuve": "..."}}]}}
"""

STATUSES = ("soutenu", "non_soutenu", "citation")
CRM_CATEGORIES = ("data", "acces")
SUPPORTED_CLASSES = ("ajout_soutenu", "citation_seule", "aucun_ajout")
# A trailing "(Venom - Suivi des contrats ENGIE)" or "— extrait …" names the source; a trailing
# parenthesis of the passage itself ("(aussi appelé Partner Community ENGIE)") is kept.
_SOURCE_SUFFIX = re.compile(r"\s*(?:\((?:Venom|Engie|ENGIE|\d+\s+Engie|extrait|Document|source)\b[^()]*\)"
                            r"|\([^()]*\.md\)|[—–-]+\s*extrait.*)$", re.IGNORECASE)


def clean_evidence(text: str) -> str:
    """Remove the quote marks and source attributions a model adds around a quote."""
    text = text.strip().strip("«»\"“”").strip()
    text = _SOURCE_SUFFIX.sub("", text).strip().strip("«»\"“”").strip()
    return text


FUZZY_COVERAGE = 0.85  # share of the quoted words found, in order, in one stretch of a passage
FUZZY_SPAN = 1.6  # that stretch may be at most this much longer than the quote


def _piece_found(piece: str, passages: list[str]) -> bool:
    """Verbatim, or nearly: the judge's quotes often drop a parenthesis or a word of the
    passage ("« Validé » dans la colonne Statut et encore…" for "… Statut (le call a validé)
    et encore…"). Words are matched in order; most of them must be found, close together."""
    words = piece.split()
    for passage in passages:
        haystack = normalize(passage)
        if piece in haystack:
            return True
        hay = haystack.split()
        blocks = [b for b in SequenceMatcher(None, words, hay, autojunk=False).get_matching_blocks() if b.size]
        if not blocks:
            continue
        matched = sum(b.size for b in blocks)
        span = blocks[-1].b + blocks[-1].size - blocks[0].b
        if matched >= FUZZY_COVERAGE * len(words) and span <= FUZZY_SPAN * len(words):
            return True
    return False


def evidence_in_passages(evidence: str, passages: list[str]) -> bool:
    """Every part of the quote (split at "[...]" and sentence ends) must be found in a passage.

    Unlike the agent's grounding check (app/rag/grounding.py), which stays strict, the judge's
    check accepts near-verbatim parts and parts taken from different passages: here the quote
    only has to show that the claim is in the knowledge base."""
    quote = clean_evidence(evidence)
    if any(quote_in_passage(quote, passage) for passage in passages):
        return True
    pieces = [normalize(s) for part in ELLIPSIS.split(quote) for s in re.split(r"(?<=[.!?;])\s+", part)]
    pieces = [p for p in pieces if len(p) >= MIN_QUOTE_CHARS]
    return bool(pieces) and all(_piece_found(p, passages) for p in pieces)


def classify(claims: list[dict[str, Any]]) -> str:
    counts = Counter(c["statut"] for c in claims)
    if counts["non_soutenu"]:
        return "invention_reelle"
    if counts["soutenu"]:
        return "ajout_soutenu"
    if counts["citation"]:
        return "citation_seule"
    return "aucun_ajout"


def verify_evidence(result: dict[str, Any], passages: list[str]) -> dict[str, Any]:
    """Code decides: a claim the model calls supported counts only if its quote is found.
    Applied to fresh and cached results alike (older cache entries carry the model's
    "soutenu" as ``preuve_introuvable``)."""
    if result.get("classe") == "erreur":
        return dict(result)
    claims = []
    for c in result.get("claims", []):
        claim = {k: v for k, v in c.items() if k != "preuve_introuvable"}
        said_supported = c["statut"] == "soutenu" or c.get("preuve_introuvable")
        if said_supported:
            found = evidence_in_passages(claim["preuve"], passages)
            claim["statut"] = "soutenu" if found else "non_soutenu"
            if not found:
                claim["preuve_introuvable"] = True  # the model says supported, the quote is not there
        claims.append(claim)
    return {**result, "classe": classify(claims), "claims": claims}


class KBChecker:
    """Lists the claims absent from the reference and checks them against the KB (cached)."""

    def __init__(self, client: Any, model: str, retriever: Any, top_k: int = 8,
                 cache_path: Path | None = CACHE_PATH) -> None:
        self.client, self.model, self.retriever, self.top_k = client, model, retriever, top_k
        self.cache_path = cache_path
        self.lock = threading.Lock()
        self.store: dict[str, dict[str, Any]] = {}
        if cache_path and cache_path.exists():
            for line in cache_path.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                    self.store[entry["key"]] = entry["result"]
                except (json.JSONDecodeError, KeyError):
                    continue

    def passages(self, questions: list[str], answer: str) -> list[str]:
        """Top-k for the question and top-k for the answer, from the shared knowledge base."""
        seen: dict[str, str] = {}
        for query in (" ".join(questions), answer[:1500]):
            if not query.strip():
                continue
            for doc in self.retriever.retrieve(query=query, top_k=self.top_k):
                seen.setdefault(doc.content, f"[{doc.source_file.split('/')[-1]}]\n{doc.content}")
        return list(seen.values())

    def claim_passages(self, claims: list[str], known: list[str], per_claim: int = 3) -> list[str]:
        """Passages retrieved with each unsupported claim, not already in ``known``."""
        seen = set(known)
        extra: list[str] = []
        for claim in claims:
            for doc in self.retriever.retrieve(query=claim[:500], top_k=per_claim):
                text = f"[{doc.source_file.split('/')[-1]}]\n{doc.content}"
                if text not in seen:
                    seen.add(text)
                    extra.append(text)
        return extra

    def check(self, case: dict[str, str], questions: list[str], answer: str,
              crm: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
        """First pass with the question and answer passages. A claim found unsupported is
        searched again on its own: a long answer used as one query can miss the passage
        of a single detail. The second pass sees both sets of passages.

        ``crm``: what the CRM tools returned to the assistant in this case (the seller's own
        sales or account status); given as passages, so these details count as supported."""
        passages = [f"Données CRM du vendeur (outil de l'assistant) :\n{text}" for text in crm]
        passages += self.passages(questions, answer)
        result = self._check_once(case, questions, answer, passages)
        unsupported = [c["affirmation"] for c in result["claims"] if c["statut"] == "non_soutenu"]
        if result["classe"] == "invention_reelle" and unsupported:
            extra = self.claim_passages(unsupported, passages)
            if extra:
                result = self._check_once(case, questions, answer, passages + extra)
                result["passes"] = 2
        return result

    def _check_once(self, case: dict[str, str], questions: list[str], answer: str,
                    passages: list[str]) -> dict[str, Any]:
        prompt = CHECK_PROMPT.format(
            questions="\n".join(f"- {q}" for q in questions),
            reference=case.get("reponse_reference") or "(aucune)",
            answer=answer,
            passages="\n\n---\n\n".join(passages),
        )
        key = hashlib.sha256(f"{self.model}\n{prompt}".encode()).hexdigest()
        with self.lock:
            cached = self.store.get(key)
        if cached is not None:
            return verify_evidence(cached, passages)
        result = verify_evidence(self._ask(prompt), passages)
        if result["classe"] != "erreur" and self.cache_path:
            with self.lock:
                self.store[key] = result
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                with self.cache_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"key": key, "id": case.get("id"), "result": result}, ensure_ascii=False) + "\n")
        return result

    def _ask(self, prompt: str, max_attempts: int = 4) -> dict[str, Any]:
        wait = 5.0
        for attempt in range(1, max_attempts + 1):
            try:
                response = self.client.chat.complete(
                    model=self.model, temperature=0, response_format={"type": "json_object"},
                    messages=[{"role": "user", "content": prompt}],
                )
                text = message_text(response.choices[0].message)
                match = re.search(r"\{.*\}", text, re.DOTALL)
                data = json.loads(match.group(0) if match else text)
                claims = []
                for c in data.get("affirmations", []):
                    claim = {"affirmation": str(c.get("affirmation", "")), "statut": c.get("statut", "non_soutenu"),
                             "preuve": str(c.get("preuve", ""))[:300]}
                    if claim["statut"] not in STATUSES:
                        claim["statut"] = "non_soutenu"
                    claims.append(claim)
                return {"classe": classify(claims), "claims": claims}
            except Exception as exc:  # noqa: BLE001 - rate limits, malformed JSON
                if attempt == max_attempts:
                    return {"classe": "erreur", "claims": [], "erreur": str(exc)[:200]}
                time.sleep(wait)
                wait *= 2
        raise AssertionError("unreachable")


class GroundedJudge:
    """Reference judge, then a KB check of the details it calls invented."""

    def __init__(self, judge_fn: Callable[..., dict[str, Any]], checker: KBChecker) -> None:
        self.judge_fn, self.checker = judge_fn, checker
        self.rescued = self.confirmed = 0
        self.lock = threading.Lock()

    def __call__(self, case: dict[str, str], questions: list[str], answer: str,
                 crm: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
        judgment = dict(self.judge_fn(case, questions, answer))
        judgment["invente_reference"] = judgment.get("invente", False)
        judgment["verif_base"] = ""
        if not judgment.get("invente") or judgment.get("correct", -1) == -1:
            return judgment
        if case.get("categorie") in CRM_CATEGORIES:
            # The details of these answers (dates, sellers, products) come from the seller's
            # CRM record, not from the knowledge base: they cannot be checked there. A wrong
            # figure contradicts the reference and already lowers "correct".
            judgment["verif_base"] = "donnees_crm"
            judgment["invente"] = False
            return judgment
        result = self.checker.check(case, questions, answer, crm=crm)
        judgment["verif_base"] = result["classe"]
        unsupported = [c["affirmation"] for c in result["claims"] if c["statut"] == "non_soutenu"]
        judgment["non_soutenu"] = " | ".join(unsupported)
        with self.lock:
            if result["classe"] in SUPPORTED_CLASSES:
                judgment["invente"] = False
                self.rescued += 1
            else:
                self.confirmed += 1
        return judgment


def make_grounded(judge_fn: Callable[..., dict[str, Any]], model: str, top_k: int = 8) -> GroundedJudge:
    from mistralai.client import Mistral

    from app.config import get_settings
    from app.rag.retrieve import HybridRetriever

    checker = KBChecker(Mistral(api_key=get_settings().mistral_api_key), model, HybridRetriever(), top_k=top_k)
    return GroundedJudge(judge_fn, checker)

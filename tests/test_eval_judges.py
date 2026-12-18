import json
from types import SimpleNamespace

from eval.judges import ClaudeJudge
from eval.rejudge import rejudge

CASE = {
    "id": "FAQ01", "categorie": "", "attendu": "repondre", "critique": "", "cachee": "",
    "tours": "Comment savoir si je suis accrédité ?", "reponse_reference": "Via l'attestation.",
    "doit_contenir": "", "ne_doit_pas_contenir": "",
}


class FakeMessages:
    def __init__(self, response=None, exc=None):
        self.response, self.exc, self.calls = response, exc, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc:
            raise self.exc
        return self.response


def _client(text=None, stop_reason="end_turn", exc=None):
    content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text or "")]
    messages = FakeMessages(SimpleNamespace(stop_reason=stop_reason, content=content), exc)
    return SimpleNamespace(beta=SimpleNamespace(messages=messages)), messages


def test_claude_judge_parses_structured_output_and_sends_schema():
    payload = {"correct": 2, "complet": True, "invente": False, "raison": "ok"}
    client, messages = _client(json.dumps(payload))
    result = ClaudeJudge(client=client)(CASE, ["Q ?"], "Réponse")
    assert result == payload
    sent = messages.calls[0]
    assert sent["model"] == "claude-opus-5-5"
    assert sent["output_config"]["format"]["type"] == "json_schema"
    assert sent["fallbacks"] == "default"
    assert "Réponse" in sent["messages"][0]["content"]


def test_claude_judge_refusal_and_errors_become_a_revoir():
    client, _ = _client(stop_reason="refusal")
    assert ClaudeJudge(client=client)(CASE, ["Q"], "R")["correct"] == -1
    client, _ = _client(exc=RuntimeError("boom"))
    assert ClaudeJudge(client=client)(CASE, ["Q"], "R")["correct"] == -1


def test_rejudge_recomputes_verdict_with_new_judge():
    run = [{"id": "FAQ01", "verdict": "KO", "regles": "", "hit": "1.0", "rr": "1.0",
            "latency_s": "2.4", "reponse": "Vous recevez une attestation."}]
    seen = []

    def fake_judge(case, questions, answer):
        seen.append(questions)
        return {"correct": 2, "complet": True, "invente": False, "raison": "ok"}

    rows = rejudge(run, {"FAQ01": CASE}, fake_judge)
    assert rows[0]["verdict_avant"] == "KO" and rows[0]["verdict"] == "OK"
    assert seen == [["Comment savoir si je suis accrédité ?"]]
    assert rows[0]["hit"] == 1.0


def test_invention_classes_and_evidence_check():
    from eval.kb_check import classify, evidence_in_passages

    assert classify([{"statut": "soutenu"}, {"statut": "citation"}]) == "ajout_soutenu"
    assert classify([{"statut": "soutenu"}, {"statut": "non_soutenu"}]) == "invention_reelle"
    assert classify([{"statut": "citation"}]) == "citation_seule"
    passage = "Un vendeur est accrédité à partir du moment où il reçoit son attestation provisoire."
    assert evidence_in_passages("« Un vendeur est accredite a partir du moment ou il recoit »", [passage])
    assert not evidence_in_passages("« le délai est de quarante-cinq jours ouvrés »", [passage])


def test_cached_judge_reuses_identical_prompts_and_skips_failures(tmp_path):
    from eval.judges import CachedJudge

    calls = []

    def fake(case, questions, answer):
        calls.append(answer)
        return {"correct": -1 if answer == "fail" else 2, "complet": True, "invente": False, "raison": ""}

    path = tmp_path / "cache.jsonl"
    judge = CachedJudge(fake, "mistral:test", path)
    judge(CASE, ["Q"], "A")
    judge(CASE, ["Q"], "A")
    judge(CASE, ["Q"], "fail")
    judge(CASE, ["Q"], "fail")
    assert calls == ["A", "fail", "fail"]
    # persisted across instances, but keyed by judge label
    assert CachedJudge(fake, "mistral:test", path).store
    CachedJudge(fake, "claude:other", path)(CASE, ["Q"], "A")
    assert calls[-1] == "A" and len(calls) == 4


def test_compare_runs_buckets_and_failed_ids(tmp_path):
    from eval.compare_runs import compare
    from eval.run_eval import failed_ids

    before = {"A": {"verdict": "KO"}, "B": {"verdict": "OK"}, "C": {"verdict": "PARTIEL"}}
    after = {"A": {"verdict": "OK"}, "B": {"verdict": "PARTIEL"}, "C": {"verdict": "PARTIEL"}, "D": {"verdict": "OK"}}
    result = compare(before, after)
    assert [r[0] for r in result["improved"]] == ["A"]
    assert [r[0] for r in result["regressed"]] == ["B"]
    assert [r[0] for r in result["unchanged"]] == ["C"]

    run = tmp_path / "run.csv"
    run.write_text("id;verdict\nA;OK\nB;KO\nC;PARTIEL\n", encoding="utf-8")
    assert failed_ids(run) == {"B", "C"}


def test_aggregate_votes_majority_and_median():
    from eval.judges import aggregate_votes

    j = lambda c, i: {"correct": c, "complet": True, "invente": i, "raison": f"{c}{i}"}
    out = aggregate_votes([j(2, False), j(2, True), j(2, False)])
    assert out["correct"] == 2 and out["invente"] is False and out["votes"] == "2,2i,2"
    out = aggregate_votes([j(1, True), j(2, True), {"correct": -1, "complet": False, "invente": False, "raison": "x"}])
    assert out["correct"] == 1 and out["invente"] is True  # failed vote ignored, median_low of [1, 2]
    failed = {"correct": -1, "complet": False, "invente": False, "raison": "down"}
    assert aggregate_votes([failed, failed])["correct"] == -1


def test_voting_judge_calls_n_times():
    from eval.judges import VotingJudge

    calls = []

    def fake(case, questions, answer):
        calls.append(1)
        return {"correct": 2, "complet": True, "invente": len(calls) == 1, "raison": ""}

    assert VotingJudge(fake, 3)(CASE, ["Q"], "A")["invente"] is False
    assert len(calls) == 3

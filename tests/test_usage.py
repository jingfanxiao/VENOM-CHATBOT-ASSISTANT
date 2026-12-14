"""Token meter: usage is attributed to the model, the calling module and the case."""

from types import SimpleNamespace

from app import usage


def test_meter_attributes_usage_and_prices_by_requested_model() -> None:
    meter = usage.UsageMeter()
    token = usage.current_case.set("FAQ01")
    meter.add("mistral-large-latest=mistral-large-2610", "judges", 1_000_000, 100_000)
    meter.add("mistral-embed", "retrieve", 500_000, 0)
    usage.current_case.reset(token)
    report = meter.report({"mistral-large-latest": {"input": 0.7, "output": 2.1},
                           "mistral-embed": {"input": 0.1, "output": 0}})
    assert report["by_model"]["mistral-large-latest=mistral-large-2610"]["cost"] == 0.91
    assert report["by_stage"]["retrieve:mistral-embed"]["cost"] == 0.05
    assert report["total_cost"] == 0.96 and report["cases"] == 1


def test_unknown_price_is_reported_as_unknown_not_zero() -> None:
    meter = usage.UsageMeter()
    meter.add("mistral-medium-latest=x", "answer_docs", 10, 10)
    report = meter.report({})
    assert report["by_model"]["mistral-medium-latest=x"]["cost"] is None
    assert report["total_cost"] is None


def test_record_keeps_the_served_model_of_an_alias() -> None:
    from mistralai.client.chat import Chat

    usage.install()
    wrapped = Chat.complete
    usage.install()
    assert Chat.complete is wrapped  # installed once only
    usage.meter.reset()
    fake = SimpleNamespace(model="mistral-small-2603", usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3))
    usage._record(fake, "mistral-small-latest", "route")
    assert usage.meter.by_stage["route:mistral-small-latest=mistral-small-2603"]["prompt_tokens"] == 12
    usage.meter.reset()

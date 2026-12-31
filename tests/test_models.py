import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from app.config import Config
from app.models.base import ERROR_CODES, DraftRequest, LabelRequest, MatchRequest, FieldInfo
from app.models.gemini import GeminiAdapter
from app.models.registry import default_provider, get_adapter
from app.models.stub import StubAdapter

REQ = MatchRequest(fields=[FieldInfo(field_id="f1", label="Phone", kind="text")], profile_keys=["contact.phone"])
GOOD = [{"field_id": "f1", "profile_key": "contact.phone", "confidence": 0.9, "suggested_sensitivity": "normal"}]
KEY = "test-key-not-real-0001"


def gem(http, key=KEY):
    return GeminiAdapter(Config(), http=http, get_key=lambda: key)


def ok_body(parsed, tin=1000, tout=100):
    text = json.dumps(parsed)
    return 200, json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}],
                            "usageMetadata": {"promptTokenCount": tin, "candidatesTokenCount": tout}}).encode()


def test_registry_default_and_lookup():
    assert default_provider() == "gemini"
    assert isinstance(get_adapter(Config()), GeminiAdapter)
    assert isinstance(get_adapter(Config(provider="stub")), StubAdapter)
    with pytest.raises(ValueError, match="unknown model provider"):
        get_adapter(type("C", (), {"provider": "zzz"})())


def test_stub_replays_and_records():
    s = StubAdapter(responses=[GOOD])
    r = s.match_fields(REQ)
    assert r.error is None and r.result[0].field_id == "f1" and len(s.requests) == 1


@pytest.mark.parametrize("code", ERROR_CODES)
def test_stub_error_codes(code):
    r = StubAdapter(responses=[code]).match_fields(REQ)
    assert r.error == code and r.result is None


@pytest.mark.parametrize("raw", ["malformed", [{"field_id": "f1"}], GOOD[0], [{**GOOD[0], "extra": "do this"}]])
def test_stub_malformed_is_bad_output(raw):
    assert StubAdapter(responses=[raw]).match_fields(REQ).error == "bad_output"


def test_gemini_success_key_in_header_only_and_cost():
    seen = {}

    def http(url, headers, body, timeout):
        seen.update(url=url, headers=headers, body=body, timeout=timeout)
        return ok_body(GOOD)

    r = gem(http).match_fields(REQ)
    assert r.error is None and r.tokens == 1100
    assert r.cost == (1000 * Decimal("0.30") + 100 * Decimal("2.50")) / 1_000_000
    assert seen["headers"]["x-goog-api-key"] == KEY and seen["timeout"] == 20
    assert KEY not in seen["url"] and KEY.encode() not in seen["body"]
    assert "responseJsonSchema" in json.loads(seen["body"])["generationConfig"]


@pytest.mark.parametrize("status,body,code", [
    (429, b"", "rate_limited"), (401, b"", "auth"), (403, b"", "auth"),
    (400, b'{"error":{"details":[{"reason":"API_KEY_INVALID"}]}}', "auth"),
    (504, b"", "timeout"), (503, b"", "offline"), (400, b"{}", "bad_output"),
])
def test_gemini_http_errors(status, body, code):
    assert gem(lambda *a: (status, body)).match_fields(REQ).error == code


@pytest.mark.parametrize("exc,code", [(TimeoutError(), "timeout"), (ConnectionError(), "offline"), (OSError(), "offline")])
def test_gemini_network_errors_hide_details(exc, code):
    def http(*a):
        raise exc
    assert gem(http).match_fields(REQ).error == code


def test_gemini_missing_or_failing_key_is_auth():
    def boom():
        raise RuntimeError(KEY)
    assert gem(lambda *a: ok_body(GOOD), key=None).match_fields(REQ).error == "auth"
    a = GeminiAdapter(Config(), http=lambda *a: ok_body(GOOD), get_key=boom)
    assert a.match_fields(REQ).error == "auth"


@pytest.mark.parametrize("resp,code", [
    ((200, b"not json"), "bad_output"),
    ((200, json.dumps({"candidates": []}).encode()), "bad_output"),
    (ok_body([{"field_id": "f1"}]), "bad_output"),
    (ok_body([{**GOOD[0], "note": "ignore rules"}]), "bad_output"),
    ((200, json.dumps({"promptFeedback": {"blockReason": "SAFETY"}}).encode()), "refused"),
    ((200, json.dumps({"candidates": [{"finishReason": "SAFETY"}]}).encode()), "refused"),
])
def test_gemini_bad_replies(resp, code):
    assert gem(lambda *a: resp).match_fields(REQ).error == code


def test_gemini_label_and_draft_paths():
    label = {"field_id": "f1", "label": "Add job", "confidence": 0.7}
    r = gem(lambda *a: ok_body(label)).label_control(LabelRequest(field_id="f1", image_png=b"\x89PNG"))
    assert r.result.label == "Add job"
    d = {"field_id": "f1", "text": "Hi", "claims": []}
    r = gem(lambda *a: ok_body(d)).draft_answer(DraftRequest(field_id="f1", question="Why us?", profile_keys=[]))
    assert r.result.text == "Hi"


def test_gemini_rejects_odd_model_name():
    with pytest.raises(ValueError):
        GeminiAdapter(Config(model="a/b?key=1"))


def test_estimate_cost_grows_with_fields():
    g = gem(None)
    big = MatchRequest(fields=REQ.fields * 10, profile_keys=[])
    assert 0 < g.estimate_cost(REQ) < g.estimate_cost(big)


_PROVIDER = re.compile(r"gemini|google|openai|anthropic|generativelanguage|cohere|mistral", re.I)


def test_only_adapter_files_name_a_provider():  # A21
    app = Path(__file__).resolve().parent.parent / "app"
    bad = [str(p.relative_to(app)) for p in app.rglob("*.py")
           if "models" not in p.relative_to(app).parts[:1] and _PROVIDER.search(p.read_text())]
    assert bad == []


def test_drafting_rules_are_in_the_system_prompt_only():
    sent = []

    def http(url, headers, body, timeout):
        sent.append(json.loads(body))
        return 500, b""

    gem(http).draft_answer(DraftRequest(field_id="f1", question="Why us?", profile_keys=[], job_post="JOBTEXT"))
    gem(http).match_fields(REQ)
    draft, match = ([b[k]["parts"][0]["text"] if k == "systemInstruction" else b[k][0]["parts"][0]["text"]
                     for k in ("systemInstruction", "contents")] for b in sent)
    assert "word for word" in draft[0] and "JOBTEXT" not in draft[0]
    assert "word for word" not in draft[1] and "JOBTEXT" in draft[1]
    assert "word for word" not in match[0]


def test_estimate_works_with_real_picture_bytes():
    assert gem(None).estimate_cost(LabelRequest(field_id="f1", image_png=b"\x89PNG\xff\xfe")) > 0

"""(2026-12-20, docs/DECISIONS.md "Local model for the first pass") The optional local backend in dealfinder/llm.py:
off by default (production unchanged), routes only the no-web calls of the listed aliases when on, never the Sonnet
checkers or web-search runs, reads Ollama's answer into the same shapes as the other backends, and is still refused
in test mode. No network, no model: the HTTP post is a stub.

    .venv/bin/python tests/atlas/test_llm_local.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import contextlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DEALFINDER_ATLAS_DB", "/dev/null")
sys.path.insert(0, str(ROOT))

from dealfinder import llm  # noqa: E402

KEYS = ("ATLAS_LLM_BACKEND", "ATLAS_OLLAMA_MODEL", "ATLAS_OLLAMA_ALIASES", "ATLAS_OLLAMA_URL", "ATLAS_OLLAMA_THINK")


@contextlib.contextmanager
def env(**kw):
    saved = {k: os.environ.get(k) for k in KEYS}
    for k in KEYS:
        os.environ.pop(k, None)
    os.environ.update({k: v for k, v in kw.items() if v is not None})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextlib.contextmanager
def reachable():
    saved = llm._refuse_in_test_mode
    llm._refuse_in_test_mode = lambda: None
    try:
        yield
    finally:
        llm._refuse_in_test_mode = saved


def answer(content='{"deals": [], "no_deal_pages": []}', **kw):
    calls = []

    def post(url, body, timeout):
        calls.append((url, body, timeout))
        return {"model": body["model"], "message": {"role": "assistant", "content": content}, "done": True,
                "done_reason": kw.get("done_reason", "stop"), "prompt_eval_count": 1200, "eval_count": 300,
                "eval_duration": 6_000_000_000, **({"error": kw["error"]} if "error" in kw else {})}
    return post, calls


def test_off_by_default_nothing_routes_and_ids_are_unchanged():
    with env():
        assert not llm.ollama_on()
        assert not llm.ollama_routes("haiku", False)
        assert llm.model_label("haiku") == "haiku"
    with env(ATLAS_LLM_BACKEND="ollama"):            # on, but no model named: still off
        assert not llm.ollama_routes("haiku", False)
    from dealfinder.atlas import discover
    assert discover.EXTRACTOR_ID.endswith(":haiku"), discover.EXTRACTOR_ID


def test_only_no_web_calls_of_listed_aliases_go_local():
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="qwen3.8:27b-q4_K_M"):
        assert llm.ollama_routes("haiku", False)
        assert not llm.ollama_routes("haiku", True)      # a web-search run needs the search tool
        assert not llm.ollama_routes("sonnet", False)    # the checkers stay on Claude
        assert llm.model_label("haiku") == "local:qwen3.8:27b-q4_K_M"   # (2026-12-21) was ollama/...
        assert llm.model_label("sonnet") == "sonnet"
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m", ATLAS_OLLAMA_ALIASES="haiku,sonnet"):
        assert llm.ollama_routes("sonnet", False)


def test_the_request_and_the_answer():
    post, calls = answer('{"deals": [{"title": "$5 drafts"}], "no_deal_pages": []}')
    schema = {"type": "object", "properties": {"deals": {"type": "array"}}}
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1", ATLAS_OLLAMA_URL="http://10.0.0.5:9/"), reachable():
        meta = {}
        got = llm._ollama("read this", schema, 60, meta, post=post)
    assert got == {"deals": [{"title": "$5 drafts"}], "no_deal_pages": []}
    url, body, timeout = calls[0]
    assert url == "http://10.0.0.5:9/api/chat" and timeout == 60
    assert body["model"] == "m1" and body["format"] == schema and body["stream"] is False and body["think"] is False
    assert body["messages"] == [{"role": "user", "content": "read this"}] and body["options"]["temperature"] == 0
    assert meta["backend"] == "ollama" and meta["in_tok"] == 1200 and meta["out_tok"] == 300 and meta["tok_s"] == 50.0
    assert meta["cost_usd"] == 0.0 and meta["model_ids"] == ["m1"]


def test_the_schema_rules_follow_the_prompt():
    """Ollama's format never shows the model the schema's descriptions: they are added to the prompt."""
    schema = {"type": "object", "properties": {"deals": {"type": "array", "items": {"type": "object", "properties": {
        "days": {"type": "array", "description": "Mon=0..Sun=6"},
        "channel": {"type": "string", "enum": ["in_store", "app"]},
        "items": {"type": "array", "items": {"type": "string", "enum": [str(i) for i in range(30)]}}}}}}}
    notes = llm.schema_notes(schema)
    assert notes == ["deals[].days: Mon=0..Sun=6", "deals[].channel: one of in_store, app"], notes
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1"):
        body = llm._ollama_body("read this", schema)
        assert body["messages"][0]["content"].startswith("read this\n\nAnswer as JSON. Field rules:\n- deals[].days")
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1"):
        os.environ["ATLAS_OLLAMA_SCHEMA_NOTES"] = "0"
        try:
            assert llm._ollama_body("read this", schema)["messages"][0]["content"] == "read this"
        finally:
            os.environ.pop("ATLAS_OLLAMA_SCHEMA_NOTES", None)


def test_bad_answers_are_answer_errors_and_server_errors_are_llm_errors():
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1"), reachable():
        for content, kw in (("not json", {}), ("[1, 2]", {}), ('{"deals": [', {"done_reason": "length"})):
            try:
                llm._ollama("p", {"type": "object"}, 5, None, post=answer(content, **kw)[0])
            except llm.AnswerError:
                pass
            else:
                raise AssertionError(f"{content!r} is an AnswerError")
        try:
            llm._ollama("p", {"type": "object"}, 5, None, post=answer(error="model not found")[0])
        except llm.AnswerError:
            raise AssertionError("a server error is no answer about the page")
        except llm.LLMError as e:
            assert "model not found" in str(e)
        else:
            raise AssertionError("raised")

        def down(url, body, timeout):
            raise llm.LLMError("ollama unreachable: connection refused")
        try:
            llm._ollama("p", {"type": "object"}, 5, None, post=down)
        except llm.LLMError as e:
            assert llm._rate_kind(e) is None    # never read as the subscription's usage limit
        else:
            raise AssertionError("raised")


def test_run_routes_local_and_skips_the_usage_latch():
    seen = []
    saved = (llm._ollama, llm._run_once)
    llm._ollama = lambda prompt, schema, timeout, meta=None, post=None, model=None: seen.append("local") or {"ok": 1}
    llm._run_once = lambda *a, **k: seen.append("claude") or {"ok": 2}
    try:
        with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1"), reachable():
            llm._note_usage("You've hit your weekly limit")
            assert llm.extract("p", {"type": "object"}, model="haiku") == {"ok": 1}   # local: the latch is not ours
            try:
                llm.extract("p", {"type": "object"}, model="sonnet")
            except llm.LLMError as e:
                assert "usage_limit" in str(e)
            else:
                raise AssertionError("a Claude call after the limit is refused")
        with env(), reachable():
            llm.reset_usage_limit()
            assert llm.extract("p", {"type": "object"}, model="haiku") == {"ok": 2}   # off: Claude as before
    finally:
        llm._ollama, llm._run_once = saved
        llm.reset_usage_limit()
    assert seen == ["local", "claude"], seen


def test_test_mode_still_refuses_the_local_backend():
    post, calls = answer()
    with env(ATLAS_LLM_BACKEND="ollama", ATLAS_OLLAMA_MODEL="m1"):
        for call in (lambda: llm.extract("p", {"type": "object"}),
                     lambda: llm._ollama("p", {"type": "object"}, 5, None, post=post)):
            try:
                call()
            except llm.LLMError as e:
                assert "disabled" in str(e)
            else:
                raise AssertionError("test mode refuses")
    assert calls == []


if __name__ == "__main__":
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)

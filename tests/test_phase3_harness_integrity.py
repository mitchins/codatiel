"""Phase 3 regression tests for local-adapter finalization integrity.

These tests reproduce the Phase 2 H1/H2 defects with deterministic models:
- prebuilt adapters must make all calls on one coherent asyncio loop;
- finalization gets real evidence/history and bounded context, not IDs only;
- finalization failures are not swallowed and all calls are accounted;
- outcome classes distinguish length, budget, invalid output and infra errors.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest

agents = pytest.importorskip("agents")

from codatiel_i2 import runtime_sdk, service as S  # noqa: E402


def _repo(tmp_path: Path) -> dict:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "a.py").write_text("def timeout():\n    return 30\n")
    (root / "big.txt").write_text("".join(f"line-{i:04d} {'x' * 30}\n" for i in range(300)))
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True, capture_output=True)
    base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (root / "a.py").write_text("def timeout():\n    return 60\n")
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "head"], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return {"root": root, "base": base, "head": head}


def _usage(requests=1, input_tokens=10, output_tokens=5):
    from agents.usage import Usage
    return Usage(requests=requests, input_tokens=input_tokens,
                 output_tokens=output_tokens,
                 total_tokens=input_tokens + output_tokens)


def _tool_response(call_id="c1", name="read_file", args=None, response_id="r1", usage=None):
    from agents.items import ModelResponse
    from openai.types.responses import ResponseFunctionToolCall
    if args is None:
        args = {"path": "a.py", "revision": "head", "start_line": 1, "end_line": 2}
    return ModelResponse(
        output=[ResponseFunctionToolCall(id=call_id, call_id=call_id, name=name,
                                         arguments=json.dumps(args), type="function_call")],
        usage=usage or _usage(), response_id=response_id)


def _final_response(text, response_id="r2", usage=None):
    from agents.items import ModelResponse
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText
    return ModelResponse(
        output=[ResponseOutputMessage(id=f"m_{response_id}", status="completed",
                                      role="assistant",
                                      content=[ResponseOutputText(text=text, type="output_text",
                                                                  annotations=[])],
                                      type="message")],
        usage=usage or _usage(), response_id=response_id)


def _openai_json(status="silence", findings=None, summary="checked"):
    return json.dumps({"status": status, "summary": summary,
                       "findings": findings or []})


def _flatten(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(_flatten(v) for v in value)
    if isinstance(value, dict):
        return "\n".join(f"{k}={_flatten(v)}" for k, v in value.items())
    return str(value)


class LoopBoundModel:
    """Prebuilt-adapter analogue: fails if called on a different event loop."""

    is_scripted = True

    def __init__(self, script):
        self.script = list(script)
        self.loop_ids: list[int] = []
        self.inputs: list[str] = []
        self.tools_seen: list[int] = []
        self.settings_seen: list[object] = []
        self.calls = 0

    async def get_response(self, system_instructions, input, model_settings,
                           tools, output_schema, handoffs, tracing, *args, **kwargs):
        loop = asyncio.get_running_loop()
        self.loop_ids.append(id(loop))
        if len(set(self.loop_ids)) > 1:
            raise RuntimeError("Event loop is closed / changed between calls")
        self.calls += 1
        self.inputs.append(_flatten(input))
        self.tools_seen.append(len(tools or []))
        self.settings_seen.append(model_settings)
        item = self.script.pop(0)
        if callable(item):
            item = item(self.inputs[-1], self)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        return None


def _run(repo, model, tmp_path, **kw):
    return S.review_local(
        repo["root"], repo["base"], repo["head"], model=model,
        model_name="scripted:phase3", runs_root=tmp_path / "runs",
        work_root=tmp_path / "work", rate={"input": 0.0, "output": 0.0},
        rate_status="local_zero_cost", **kw)


def test_h1_finalization_uses_same_event_loop_and_tools_disabled(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([_tool_response(), _final_response(_openai_json(summary="ok"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete", out
    assert len(model.loop_ids) == 2
    assert len(set(model.loop_ids)) == 1
    assert model.tools_seen[0] > 0
    assert model.tools_seen[1] == 0
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    fin = metrics["finalization"]
    assert fin["attempted"] is True and fin["reserved"] is True
    assert fin["tools_enabled"] is False and fin["validation_ok"] is True
    assert "finish_reasons" in fin and "finish_reason" in fin
    assert fin["usage_delta"]["requests"] == 1


def test_h2_finalization_gets_actual_evidence_history_and_task(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([_tool_response(), _final_response(_openai_json(summary="ok"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete"
    fin_prompt = model.inputs[-1]
    assert "Original review task" in fin_prompt
    assert "Investigation tool-call history" in fin_prompt
    assert "read_file" in fin_prompt
    assert "return 60" in fin_prompt          # actual HEAD content, not just an ID
    assert re.search(r"ev_[0-9a-f]{16}", fin_prompt)
    # Evidence IDs are retained alongside their content.
    artifact = json.loads((Path(out["run_dir"]) / "finalization.json").read_text())
    assert artifact["context"]["evidence_retained"] >= 1
    assert artifact["context"]["retained_ids"]
    assert artifact["prompt"] and artifact["prompt"] in fin_prompt


def test_structured_finding_finalization_accepts_real_evidence(tmp_path):
    repo = _repo(tmp_path)

    def decision(prompt, _model):
        eid = re.search(r"ev_[0-9a-f]{16}", prompt).group(0)
        return _final_response(_openai_json(
            status="finding",
            findings=[{
                "detector": "contracts", "title": "timeout changed",
                "path": "a.py", "revision": "head", "line_start": 1,
                "line_end": 2, "claim": "timeout changed 30 to 60",
                "evidence_ids": [eid],
            }], summary="found timeout change"))

    model = LoopBoundModel([_tool_response(), decision])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete", out
    assert out["findings"] >= 1
    raw = [json.loads(l) for l in (Path(out["run_dir"]) / "model_findings_raw.jsonl").read_text().splitlines() if l.strip()]
    assert raw and raw[0]["evidence_ids"]


def test_finalization_context_capacity_truncates_deterministically(tmp_path):
    repo = _repo(tmp_path)
    args = {"path": "big.txt", "revision": "head", "start_line": 1, "end_line": 300}
    model = LoopBoundModel([_tool_response(args=args),
                            _final_response(_openai_json(summary="ok"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True,
               finalization_context_chars=2200)
    assert out["status"] == "complete"
    artifact = json.loads((Path(out["run_dir"]) / "finalization.json").read_text())
    ctx = artifact["context"]
    assert ctx["context_budget_chars"] == 2200
    assert ctx["truncated"] is True
    assert ctx["prompt_chars"] <= 2200
    assert len(artifact["prompt"]) <= 2200
    assert ctx["truncated_evidence_ids"] or ctx["omitted_evidence_ids"]


def test_finalization_exception_is_not_swallowed(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([
        _tool_response(),
        RuntimeError("finalize adapter exploded"),
    ])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "failed"
    assert out["stage"] == "finalization_error"
    assert out["outcome_class"] == "infrastructure_error"
    assert "finalize adapter exploded" in out["error"]
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    assert metrics["finalization"]["error"] == "RuntimeError: finalize adapter exploded"
    assert metrics["error_class"] == "infrastructure_error"
    assert (Path(out["run_dir"]) / "finalization.json").exists()


def test_finalization_accounting_includes_all_requests(tmp_path):
    repo = _repo(tmp_path)
    usage = _usage(requests=1, input_tokens=10, output_tokens=5)
    model = LoopBoundModel([
        _tool_response(usage=usage, response_id="r1"),
        _final_response(_openai_json(summary="ok"), usage=usage, response_id="r2"),
    ])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete"
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    assert metrics["spend"]["usage"]["requests"] == 2
    assert metrics["finalization"]["usage_delta"]["requests"] == 1
    mc = json.loads((Path(out["run_dir"]) / "model_calls.jsonl").read_text().splitlines()[0])
    assert mc["usage"]["requests"] == 2
    assert mc["finalization"]["usage_delta"]["requests"] == 1


def test_output_length_exhaustion_has_distinct_outcome(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([
        RuntimeError("Chat Completions response terminated with finish_reason='length'"),
    ])
    out = _run(repo, model, tmp_path, max_turns=5)
    assert out["status"] == "incomplete_output_length"
    assert out["stage"] == "output_length_exhausted"
    assert out["outcome_class"] == "output_length_exhausted"
    assert out["error_class"] == "output_length_exhausted"
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    assert metrics["outcome_class"] == "output_length_exhausted"


def test_invalid_output_has_distinct_outcome(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([
        _tool_response(),
        _final_response("not json at all"),
    ])
    out = _run(repo, model, tmp_path, max_turns=5)
    assert out["status"] == "unresolved_unparseable"
    assert out["outcome_class"] == "invalid_output"


def test_explicit_budget_prompt_and_model_settings_propagated(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([
        _tool_response(),
        _final_response(_openai_json(summary="ok")),
    ])
    from agents.model_settings import ModelSettings
    out = _run(repo, model, tmp_path, max_turns=4, tool_budget=7,
               enable_final=True, model_settings=ModelSettings(max_tokens=123))
    assert out["status"] == "complete"
    # enable_final reserves one turn and one tool: declared budgets are actual.
    assert "at most 3 assistant turns" in model.inputs[0]
    assert "at most 6 tool calls" in model.inputs[0]
    assert "reserves one final generation with tools disabled" in model.inputs[0]
    assert all(getattr(s, "max_tokens", None) == 123 for s in model.settings_seen)


def test_finding_status_with_empty_findings_is_invalid_output(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([
        _tool_response(),
        _final_response(_openai_json(status="finding", findings=[])),
    ])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "unresolved_unparseable"
    assert out["outcome_class"] == "invalid_output"
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    assert metrics["finalization"]["validation_ok"] is False
    assert metrics["parse_errors"]
    assert any("empty findings" in str(e) or "invalid_status" in str(e) for e in metrics["parse_errors"])


class ClosingLoopModel(LoopBoundModel):
    def __init__(self, script):
        super().__init__(script)
        self.closed = False
        self.close_calls = []

    async def close(self) -> None:
        self.closed = True
        self.close_calls.append((id(asyncio.get_running_loop()),
                                 asyncio.get_running_loop().is_running()))


def test_review_closes_adapter_client_on_same_loop_before_close(tmp_path):
    repo = _repo(tmp_path)
    model = ClosingLoopModel([_tool_response(), _final_response(_openai_json(summary="ok"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete"
    assert model.closed is True
    assert len(model.close_calls) == 1
    close_loop, was_running = model.close_calls[0]
    assert close_loop == model.loop_ids[0]
    assert was_running is True
    assert len(set(model.loop_ids)) == 1


def test_review_closes_real_async_openai_client(tmp_path):
    openai = pytest.importorskip("openai")
    repo = _repo(tmp_path)

    class OwnedClientModel(LoopBoundModel):
        def __init__(self, script):
            super().__init__(script)
            self.client = openai.AsyncOpenAI(base_url="http://127.0.0.1:9/v1",
                                              api_key="test-key", max_retries=0)

        async def close(self) -> None:
            await self.client.close()

    model = OwnedClientModel([_tool_response(), _final_response(_openai_json(summary="ok"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "complete"
    assert model.client.is_closed() is True
    assert model.client._client.is_closed is True


def test_review_event_loop_cancels_dangling_tasks_before_close():
    task = None
    with runtime_sdk.review_event_loop() as loop:
        task = loop.create_task(asyncio.sleep(60))
    assert task is not None
    assert task.done() is True
    assert task.cancelled() is True


def test_lenient_control_character_json_is_disclosed_not_silent():
    from codatiel_i2.service import _parse_model_output
    raw = '{"status":"silence","summary":"line one\nline two","findings":[]}'
    parsed, errors = _parse_model_output(raw)
    assert parsed["status"] == "silence"
    assert any("lenient_control_chars" in e for e in errors)
    bad = '{"status":"silence","summary":"unescaped " quote","findings":[]}'
    parsed_bad, errors_bad = _parse_model_output(bad)
    assert parsed_bad["status"] == "unresolved"
    assert any("unparseable" in e for e in errors_bad)


def test_provider_performance_summary_includes_reasoning_tokens():
    rows = [
        {"prompt_tokens": 100, "completion_tokens": 20, "reasoning_tokens": 7,
         "prefill_tps": 1000.0, "decode_tps": 50.0,
         "draft_tokens": 10, "draft_tokens_accepted": 5},
        {"prompt_tokens": 200, "completion_tokens": 30, "reasoning_tokens": 11,
         "prefill_tps": 500.0, "decode_tps": 100.0,
         "draft_tokens": 20, "draft_tokens_accepted": 12},
    ]
    summary = runtime_sdk.summarize_provider_performance(rows)
    assert summary["reasoning_tokens_total"] == 18
    assert summary["prefill_tps_weighted"] == 666.67
    assert summary["decode_tps_weighted"] == 80.0


def test_lenient_parse_repair_is_identifiable_in_service_metrics(tmp_path):
    repo = _repo(tmp_path)
    raw = '{"status":"silence","summary":"line one\nline two","findings":[]}'
    model = LoopBoundModel([_tool_response(), _final_response(raw)])
    out = _run(repo, model, tmp_path, max_turns=5)
    assert out["status"] == "complete"
    metrics = json.loads((Path(out["run_dir"]) / "metrics.json").read_text())
    assert metrics["parser_repaired"] is True
    assert any("lenient_control_chars" in e for e in metrics["parse_transformations"])
    mo = json.loads((Path(out["run_dir"]) / "model_output.json").read_text())
    assert mo["parser_repaired"] is True


def test_recording_chat_model_close_closes_owned_async_openai_client():
    model = runtime_sdk.gemma_model(model="test-model",
                                    base_url="http://127.0.0.1:9/v1",
                                    api_key="test-key")
    assert model._client.is_closed() is False
    with runtime_sdk.review_event_loop() as loop:
        err = runtime_sdk.close_model_on_loop(model, loop)
    assert err is None
    assert model._client.is_closed() is True


def test_zero_tool_finalization_cannot_become_complete(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([_final_response(_openai_json(summary="no tools"))])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "incomplete_no_tool_use"
    assert out["outcome_class"] == "incomplete_no_tool_use"
    assert out.get("finalization") is None or not out["finalization"].get("attempted")


def test_rejected_finalization_findings_are_not_model_output_findings(tmp_path):
    # Finalization cites an unavailable evidence id -> invalid finalization.
    repo = _repo(tmp_path)
    bad_final = _openai_json(status="finding", findings=[{
        "detector": "contracts", "title": "t", "path": "a.py",
        "revision": "head", "line_start": 1, "line_end": 1,
        "claim": "c", "evidence_ids": ["ev_" + "f" * 16],
    }], summary="bad evidence")
    model = LoopBoundModel([_tool_response(), _final_response(bad_final)])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "unresolved_unparseable"
    assert out["outcome_class"] == "invalid_output"
    mo = json.loads((Path(out["run_dir"]) / "model_output.json").read_text())
    assert mo["parsed"]["status"] == "unresolved"
    assert mo["parsed"]["findings"] == []


def test_finalization_budget_never_truncates_required_footer():
    from codatiel_i2.final import build_final_prompt
    evidence = [{"evidence_id": f"ev_{i:016x}", "kind": "source_excerpt",
                 "tool": "read_file", "path": "big.py",
                 "revision": "head", "line_start": 1, "line_end": 10,
                 "excerpt": "x" * 10000} for i in range(5)]
    prompt, meta = build_final_prompt(evidence, char_budget=2200,
                                      original_task="task " * 300)
    assert "## Final output required" in prompt
    assert '"status":"finding"|"silence"|"inconclusive"' in prompt
    assert len(prompt) <= 2200
    assert meta["budget_insufficient"] is False


def test_finalization_finding_without_evidence_is_rejected(tmp_path):
    repo = _repo(tmp_path)
    bad_final = _openai_json(status="finding", findings=[{
        "detector": "contracts", "title": "t", "path": "a.py",
        "revision": "head", "line_start": 1, "line_end": 1,
        "claim": "c", "evidence_ids": [],
    }], summary="no evidence ids")
    model = LoopBoundModel([_tool_response(), _final_response(bad_final)])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] == "unresolved_unparseable"
    assert out["outcome_class"] == "invalid_output"


def test_silence_with_findings_is_invalid_output(tmp_path):
    repo = _repo(tmp_path)
    bad = _openai_json(status="silence", findings=[{
        "detector": "contracts", "title": "t", "path": "a.py",
        "revision": "head", "line_start": 1, "line_end": 1,
        "claim": "c", "evidence_ids": [],
    }], summary="contradiction")
    model = LoopBoundModel([_tool_response(), _final_response(bad)])
    out = _run(repo, model, tmp_path, max_turns=5)
    assert out["status"] == "unresolved_unparseable"
    assert out["outcome_class"] == "invalid_output"


def test_zero_tool_unparseable_cannot_finalize_to_complete(tmp_path):
    repo = _repo(tmp_path)
    model = LoopBoundModel([_final_response("not json at all")])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["status"] != "complete"
    assert out["outcome_class"] == "invalid_output"
    assert out.get("finalization") is None or not out["finalization"].get("attempted")


def test_finalization_spending_limit_stop_is_budget_not_infra(tmp_path):
    from codatiel_i2.core.spend import SpendCeilingExceeded
    repo = _repo(tmp_path)
    model = LoopBoundModel([_tool_response(), SpendCeilingExceeded("finalization spend ceiling exceeded")])
    out = _run(repo, model, tmp_path, max_turns=2, enable_final=True)
    assert out["outcome_class"] == "budget_ceiling"
    assert out["error_class"] == "budget_ceiling"
    assert out["status"] == "incomplete_budget_ceiling"
    assert out["stage"] == "finalization_budget_ceiling"

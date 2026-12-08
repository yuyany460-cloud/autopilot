# -*- coding: utf-8 -*-
"""写入校验与模型截断的回归测试（纯逻辑，不联网、不碰浏览器）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from autopilot.llm import LLMConfig, LLMResponse

ROOT = Path(__file__).resolve().parent.parent


def _load_pta():
    spec = importlib.util.spec_from_file_location(
        "pta_auto", ROOT / "examples" / "pta-auto.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------
# _text_written：严格失败后允许"编辑器自动补全"，但必须留痕
# --------------------------------------------------------------------------


def test_text_written_accepts_auto_completion_loosely() -> None:
    from autopilot.actions import _text_written, _text_written_detail

    assert _text_written("a=1;", "a=1"), "编辑器补了行尾分号，应宽松通过"
    assert _text_written_detail("a=1;", "a=1") == (True, True), "必须标出走了宽松档"
    assert _text_written_detail("x=()", "x=(") == (True, True), "自动补括号"


def test_text_written_rejects_unrelated_and_truncated() -> None:
    from autopilot.actions import _text_written

    assert not _text_written("完全不相干", "a=1")
    # 写了一半绝不能算成功：宽松档要求长度不缩水
    assert not _text_written("x" * 50, "x" * 100)


# --------------------------------------------------------------------------
# _chat_with_retry：finish_reason=length 是截断，不能当成功
# --------------------------------------------------------------------------


def _fake_client(responses: list[LLMResponse], calls: list[int]):
    class FakeClient:
        def __init__(self, cfg, workspace=None) -> None:
            pass

        def chat(self, messages, temperature=0.0, max_tokens=0) -> LLMResponse:
            calls.append(max_tokens)
            return responses[min(len(calls) - 1, len(responses) - 1)]

    return FakeClient


def _truncated() -> LLMResponse:
    return LLMResponse(content='{"answers": [', finish_reason="length",
                       usage={"completion_tokens": 8192})


def _complete() -> LLMResponse:
    return LLMResponse(content='{"answers": []}', finish_reason="stop")


def test_truncation_retries_then_raises(monkeypatch) -> None:
    import autopilot.llm as llm_module

    pta = _load_pta()
    calls: list[int] = []
    monkeypatch.setattr(llm_module, "LLMClient",
                        _fake_client([_truncated(), _truncated()], calls))
    cfg = LLMConfig(api_key="test", model="fake")

    with pytest.raises(RuntimeError) as info:
        pta._chat_with_retry(cfg, [{"role": "user", "content": "x"}], max_tokens=100)

    assert len(calls) == 2, "截断必须关掉思考重试一次"
    message = str(info.value)
    for keyword in ("截断", "length", "usage"):
        assert keyword in message, f"报错里要说清楚原因，缺少 {keyword!r}"


def test_truncation_retry_can_succeed(monkeypatch) -> None:
    import autopilot.llm as llm_module

    pta = _load_pta()
    calls: list[int] = []
    monkeypatch.setattr(llm_module, "LLMClient",
                        _fake_client([_truncated(), _complete()], calls))
    cfg = LLMConfig(api_key="test", model="fake")

    response = pta._chat_with_retry(
        cfg, [{"role": "user", "content": "x"}], max_tokens=100)
    assert response.finish_reason == "stop" and len(calls) == 2


def test_complete_reply_is_not_retried(monkeypatch) -> None:
    import autopilot.llm as llm_module

    pta = _load_pta()
    calls: list[int] = []
    monkeypatch.setattr(llm_module, "LLMClient",
                        _fake_client([_complete()], calls))
    cfg = LLMConfig(api_key="test", model="fake")

    pta._chat_with_retry(cfg, [{"role": "user", "content": "x"}], max_tokens=100)
    assert len(calls) == 1

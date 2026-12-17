# -*- coding: utf-8 -*-
"""_eval_script 的零回归验证：合法脚本必须只执行一次、语义不变。"""
from __future__ import annotations

from autopilot.actions import _eval_script


def test_legal_script_runs_exactly_once() -> None:
    calls = []

    def call(script):
        calls.append(script)
        return "ok"

    legal = "const xs = [1,2]; const o = {return: 1}; `a\nreturn b`; xs.length"
    assert _eval_script(call, legal) == "ok"
    assert calls == [legal], "合法脚本被多跑了一次"


def test_global_const_survives() -> None:
    calls = []
    script = "const y = (n) => { return n + 1; }; y(1)"
    _eval_script(lambda s: calls.append(s) or 2, script)
    assert calls == [script], "合法脚本被包进 IIFE，全局声明会变成局部"


def test_top_level_return_is_wrapped_once() -> None:
    calls = []

    def call(script):
        calls.append(script)
        if script == "return 1":
            raise RuntimeError("SyntaxError: Illegal return statement")
        return 1

    assert _eval_script(call, "return 1") == 1
    assert len(calls) == 2 and calls[1].startswith("(() => {")


def test_same_line_and_block_return_also_work() -> None:
    for script in ("const a = 1; return a", "if (a) { return 1; }"):
        calls = []

        def call(s, _src=script):
            calls.append(s)
            if s == _src:
                raise RuntimeError("SyntaxError: Illegal return statement")
            return "v"

        assert _eval_script(call, script) == "v"
        assert len(calls) == 2


def test_await_plus_return_falls_back_to_async() -> None:
    calls = []

    def call(script):
        calls.append(script)
        if "async" not in script:
            raise RuntimeError("SyntaxError: await is only valid in async functions")
        return 7

    assert _eval_script(call, "await foo(); return 7") == 7
    assert calls[-1].startswith("(async () => {")


def test_unrelated_error_is_not_retried() -> None:
    calls = []

    def call(script):
        calls.append(script)
        raise RuntimeError("ReferenceError: nope is not defined")

    try:
        _eval_script(call, "nope()")
    except RuntimeError as exc:
        assert "ReferenceError" in str(exc)
    assert len(calls) == 1, "非顶层 return 的错不该重试"


def test_original_error_is_kept_when_wrapping_also_fails() -> None:
    def call(script):
        if script.startswith("(() =>") or script.startswith("(async"):
            raise RuntimeError("SyntaxError: Unexpected token '}'")
        raise RuntimeError("SyntaxError: Illegal return statement")

    try:
        _eval_script(call, "return }")
    except RuntimeError as exc:
        assert "Illegal return" in str(exc), "不能用新错误盖住最初的错误"

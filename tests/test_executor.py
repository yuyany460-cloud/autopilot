# -*- coding: utf-8 -*-
"""执行器测试：护栏拦截、演练模式、审计落盘、自动重新感知。

这几个行为共同决定了"模型的输出如何安全地变成真实操作"，
所以每一个都要有测试兜底。
"""

from __future__ import annotations

import json

from autopilot.executor import AuditLog, Executor
from autopilot.registry import Action, Danger, Param, Registry


def _build(ctx, auto_observe: str = "none") -> Executor:
    reg = Registry()
    calls: list[dict] = []

    def ok_action(value: str = "v") -> str:
        calls.append({"value": value})
        return f"做了 {value}"

    def boom() -> str:
        raise RuntimeError("故意的失败")

    reg.register(Action("ok_action", "正常动作", [Param("value", default="v")],
                        ok_action, Danger.LOW))
    reg.register(Action("boom", "会失败", [], boom, Danger.LOW))
    reg.register(Action("dangerous", "危险动作", [], lambda: "不该执行", Danger.HIGH))
    reg.register(Action("readonly_thing", "只读", [], lambda: "读了", Danger.SAFE,
                        mutates=False))
    reg.register(Action("no_reobserve", "改状态但不重新感知", [], lambda: "改了", Danger.LOW,
                        observe="none"))
    ex = Executor(reg, ctx, audit=AuditLog(ctx.workspace / "var" / "logs"),
                  auto_observe=auto_observe, log=lambda l, m: None)
    ex.calls = calls  # type: ignore[attr-defined]
    return ex


def test_unknown_action_returns_error(ctx) -> None:
    ex = _build(ctx)
    result = ex.run("根本没有这个动作", {})
    assert not result.ok
    assert "未知动作" in result.error


def test_successful_action(ctx) -> None:
    ex = _build(ctx)
    result = ex.run("ok_action", {"value": "hi"})
    assert result.ok and result.output == "做了 hi"
    assert ex.steps == 1


def test_action_exception_is_captured_not_raised(ctx) -> None:
    ex = _build(ctx)
    result = ex.run("boom", {})
    assert not result.ok
    assert "故意的失败" in result.error
    assert "boom" in result.to_text()


def test_long_output_is_cut_with_a_visible_marker() -> None:
    """超长结果必须留下截断痕迹。

    静默截断会让模型以为"页面就这么长"，于是反复重读、写更复杂的脚本去取
    剩下的部分——这是实测里最贵的一类空转。把真实长度写出来，它才知道
    该按字段精确取。
    """
    from autopilot.executor import ActionResult

    result = ActionResult(action="read", output="字" * 5000)
    text = result.to_text(max_output=3000)
    assert "已截断" in text
    assert "5000" in text, "必须写出原文总长度"


def test_observation_is_not_clipped_by_the_output_limit() -> None:
    """``observation`` 是重新感知到的界面，没法分段续读，不能被 output 的
    3000 上限顺手砍掉——那样会凭空少看 2000 字界面信息。"""
    from autopilot.executor import ActionResult

    result = ActionResult(action="click", observation="元素" * 2500)   # 5000 字符
    text = result.to_text(max_output=3000)
    assert text.count("元素") == 2500, "observation 一个字符都不该少"


def test_high_danger_denied_by_default(ctx) -> None:
    ex = _build(ctx)
    result = ex.run("dangerous", {})
    assert result.denied and not result.ok
    assert "危险动作" in result.reason
    assert not ex.calls, "被拒绝的动作绝不能被执行"


def test_high_danger_runs_when_allowed(ctx) -> None:
    ctx.guard.policy.allow_danger = True
    ex = _build(ctx)
    assert ex.run("dangerous", {}).ok


def test_dry_run_blocks_execution(ctx) -> None:
    ctx.guard.policy.dry_run = True
    ex = _build(ctx)
    result = ex.run("ok_action", {"value": "x"})
    assert result.dry_run and result.ok
    assert not ex.calls, "演练模式不能真的执行"


def test_readonly_mode(ctx) -> None:
    ctx.guard.policy.mode = "readonly"
    ex = _build(ctx)
    assert not ex.run("ok_action", {}).ok
    assert ex.run("readonly_thing", {}).ok


def test_audit_log_written(ctx) -> None:
    ex = _build(ctx)
    ex.run("ok_action", {"value": "审计"})
    ex.run("dangerous", {})
    rows = ex.audit.tail(10)
    assert len(rows) == 2
    assert rows[0]["action"] == "ok_action" and rows[0]["ok"] is True
    assert rows[1]["denied"] is True
    # 必须是合法 JSONL
    for line in ex.audit.path.read_text(encoding="utf-8").splitlines():
        json.loads(line)


def test_kill_switch_blocks_execution(ctx) -> None:
    ctx.killswitch.trigger("测试")
    ex = _build(ctx)
    result = ex.run("ok_action", {})
    assert result.denied and "急停" in result.error
    assert not ex.calls


def test_confirm_callback_can_reject(ctx) -> None:
    ctx.guard.policy.mode = "confirm"
    ctx.confirm = lambda name, params: False
    ex = _build(ctx)
    result = ex.run("ok_action", {})
    assert result.denied and not ex.calls


def test_confirm_callback_can_approve(ctx) -> None:
    ctx.guard.policy.mode = "confirm"
    ctx.confirm = lambda name, params: True
    ex = _build(ctx)
    assert ex.run("ok_action", {}).ok
    assert ex.calls


def test_run_steps_stops_on_error(ctx) -> None:
    ex = _build(ctx)
    results = ex.run_steps([
        {"action": "ok_action", "params": {"value": "1"}},
        {"action": "boom"},
        {"action": "ok_action", "params": {"value": "3"}},
    ])
    assert len(results) == 2
    assert results[0].ok and not results[1].ok


def test_run_steps_keep_going(ctx) -> None:
    ex = _build(ctx)
    results = ex.run_steps([
        {"action": "boom"},
        {"action": "ok_action", "params": {"value": "2"}},
    ], stop_on_error=False)
    assert len(results) == 2 and results[1].ok


def test_step_shorthand_without_params_key(ctx) -> None:
    ex = _build(ctx)
    results = ex.run_steps([{"action": "ok_action", "value": "简写"}])
    assert results[0].ok and ex.calls == [{"value": "简写"}]


def test_result_to_text_is_readable(ctx) -> None:
    ex = _build(ctx)
    assert "✅" in ex.run("ok_action", {}).to_text()
    assert "❌" in ex.run("boom", {}).to_text()
    assert "被安全策略拒绝" in ex.run("dangerous", {}).to_text()


# --------------------------------------------------------------------------
# 自动重新感知：一步省 0.45~1.28 秒的地方
#
# 一次全屏感知实测 1.28s（UIA 0.45 + 系统 OCR 0.75 + 存图 0.10），
# 而默认 auto_observe="full" 意味着**每一个**改状态的动作后面都跟着一次。
# 动作可以用 observe="none" 声明跳过——浏览器动作全靠这个。
# --------------------------------------------------------------------------


def _tiny_snapshot():
    import time

    from autopilot.perceive import Snapshot

    return Snapshot(ts=time.time(), screen_size=(1, 1), cursor=(0, 0), scale=1.0,
                    foreground=None, window_list=[], elements=[])


def test_mutating_action_reobserves_by_default(ctx) -> None:
    ex = _build(ctx, auto_observe="full")
    hits: list[int] = []
    ex._observe = lambda: (hits.append(1), _tiny_snapshot())[1]
    ex.run("ok_action", {})
    assert hits, "改了系统状态就该重新看一眼"


def test_action_can_opt_out_of_reobservation(ctx) -> None:
    ex = _build(ctx, auto_observe="full")
    hits: list[int] = []
    ex._observe = lambda: (hits.append(1), _tiny_snapshot())[1]
    result = ex.run("no_reobserve", {})
    assert result.ok
    assert not hits, "声明 observe='none' 的动作不该再跑一次全屏感知"


def test_browser_actions_skip_desktop_observation(ctx) -> None:
    """浏览器动作必须声明 observe="none"。

    网页内容不在桌面元素树里，跑一次 UIA+OCR 既贵又没用；
    实测 browser_eval 求一个 JS 表达式：带感知 455ms，不带 2ms。
    """
    from autopilot.actions import build_registry

    reg = build_registry(ctx)
    for name in ("browser_debug", "browser_goto", "browser_click", "browser_fill",
                 "browser_press", "browser_type", "browser_eval"):
        act = reg.get(name)
        assert act is not None, f"缺少动作 {name}"
        assert act.observe == "none", f"{name} 每步会白跑一次全屏感知"

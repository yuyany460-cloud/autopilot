# -*- coding: utf-8 -*-
"""自主 Agent 循环：观察 → 决策 → 执行 → 再观察。

循环的每一步：

1. 取一份屏幕快照（文本形式：窗口 + 元素树 + OCR）
2. 把快照和历史发给 LLM，附带全部可用动作的 function-calling schema
3. LLM 选择**一个**动作并给出参数
4. 执行器做安全审查后真正执行，并自动采集新快照
5. 把结果和新快照回灌给 LLM，进入下一轮

直到模型调用 ``finish``、步数用尽、或急停被触发。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from . import prompts
from .context import ActionContext
from .executor import ActionResult, Executor, clip_text
from .llm import LLMClient, LLMError, LLMResponse
from .perceive import Snapshot

# 同一个动作 + 同样的参数，连续重复到这个次数就直接熔断不执行。
# 取 3 是权衡：给正常的"重试一次"留余地，又不至于让它把步数烧光。
MAX_IDENTICAL_REPEAT = 3

# 连续多少步"界面读不出任何元素"就警告 / 直接禁止点击。
# 真实教训：UU加速器这类自绘界面没有 UIA 元素、OCR 也读不出字，
# 模型就按坐标瞎点，37 步全部 ok 但零进展。软提示没用，必须硬拦。
BLIND_WARN_STEPS = 4
BLIND_BLOCK_STEPS = 8

# "空转"的硬上界。空转不是模型坏，是它在等一个它永远等不到的信息：
# 参数被截断、结果被截断、或者读到的永远是同一份内容。软提示对它无效，
# 所以这里给两条**本地**的止损线——不额外问模型，一个 token 都不多花：
#
#   连续 N 轮"没给出任何可执行动作"（纯说话 / 参数被截断）→ 直接停。
#   连续 N 轮"只读动作拿回的内容和上一次一模一样"→ 先提醒，再停。
#
# 上界存在的意义：最坏情况下空转也只烧 6 步，而不是把 87 步预算全烧在同一个死循环里。
MAX_EMPTY_REPLIES = 4
STALL_WARN_STEPS = 2
STALL_STOP_STEPS = 6

# 这些动作是"按坐标/元素点"，在瞎点状态下最该被拦住
CLICK_ACTIONS = {"click", "double_click", "right_click", "drag", "scroll",
                 "move_mouse", "browser_click"}

# 对话历史的大小上限（按字符粗略折算，中英混排约 1.9 字符 = 1 token）。
#
# 为什么值得这么较真：DeepSeek 的输入计费是
#     缓存命中 0.04 元/百万 token   vs   未命中 2 元/百万 token   （高峰时段）
# 差 **50 倍**。也就是说 1 个未命中 token 顶 50 个命中 token。
# 一次裁剪会瞬间让整段历史变成未命中，所以裁剪必须"攒够了再一次丢到位"。
#
# 取值依据（按上面单价做的优化）：设每次裁剪后上下文为 C0、每步新增 r，
# 一个周期 K 步的总成本 ≈ 0.04·K·(C0 + Kr/2) + 2·(C0 - 9.5k)，
# 对 K 求极小得 K = √(100·(C0-9.5k)/r)。C0 越小越省，但太小会丢掉任务上下文，
# 所以取"预算的 30%"作为落点，实际大约每 30~40 步裁一次。
#
# 顺带一提：模型上下文有 1M，这里卡住不是为了不超限，纯粹是为了省钱和提速。
CONTEXT_CHAR_BUDGET = 90_000
CONTEXT_TRIM_TARGET = 0.30

# --------------------------------------------------------------------------
# 工具 schema 按阶段裁剪
#
# 全量 71 个动作的 schema ≈ 29k 字符（≈14.7k token），而一次任务通常只用得到
# 其中一个领域。答题/网页类任务只发"感知 + 浏览器 + 收尾"就够，省下的输入
# 既少花钱也少给模型干扰项。判据只看目标文本，不猜页面。
# --------------------------------------------------------------------------
TOOL_PROFILES: dict[str, set[str] | None] = {
    "all": None,
    # browser/quiz 都带上「鼠标」「键盘」：OS 级 click/press_key/hotkey 是
    # CDP 到不了的地方（canvas 验证码、系统对话框、浏览器 UI、抢焦点）唯一的出路。
    "browser": {"感知", "浏览器", "控制", "鼠标", "键盘", "窗口"},
    "quiz": {"感知", "浏览器", "控制", "鼠标", "键盘"},
    "files": {"感知", "文件", "系统", "控制", "剪贴板"},
}

# 任何子集都必须保留的动作：少了它们，模型会退化成瞎点或无法求助/收尾。
CORE_TOOL_NAMES = {"ask_human", "browser_eval", "browser_get_text",
                   "read_screen", "browser_screenshot", "finish",
                   # 窗口被抢焦点时没有它就全是废动作，任何子集都得带着
                   "activate_window"}

# 目标里出现这些词，说明是"网页答题"一类任务，走 quiz 子集
QUIZ_GOAL_HINTS = ("网页", "作业", "考试", "题", "提交",
                   "quiz", "exam", "homework", "submit")


def _tool_names(registry: Any, profile: str, goal: str) -> set[str] | None:
    """按配置算出要发的动作名；``None`` 表示全量。

    测试替身/自定义注册表没有 ``all()`` 时返回 ``None``，保持原来的全量行为，
    不让裁剪逻辑影响它们。
    """
    name = str(profile or "auto").strip().lower()
    if name in ("", "auto"):
        text = str(goal or "").lower()
        name = "quiz" if any(hint in text for hint in QUIZ_GOAL_HINTS) else "all"
    categories = TOOL_PROFILES.get(name)
    if categories is None:
        return None
    actions = getattr(registry, "all", None)
    if not callable(actions):
        return None
    items = list(actions())
    names = {item.name for item in items
             if getattr(item, "category", "") in categories}
    names |= CORE_TOOL_NAMES & {item.name for item in items}
    return names


def _history_chars(messages: list[dict[str, Any]]) -> int:
    """粗略估算一段对话的字符数，用来判断要不要裁剪。"""
    total = 0
    for msg in messages:
        content = msg.get("content")
        total += len(content) if isinstance(content, str) else 0
        calls = msg.get("tool_calls")
        if calls:
            total += len(json.dumps(calls, ensure_ascii=False))
    return total


def _flatten(rounds: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [msg for group in rounds for msg in group]


def _screen_signature(snapshot: Snapshot | None) -> str:
    """给"界面到底有没有变"算一个指纹，用来判断这一步是不是白做。

    不能直接拿 ``render()`` 来比：它第一行就是时间戳，每秒都不一样，
    结果会永远判"界面变了"，空转检测永远不触发。这里只取真正会变的
    语义内容（前台窗口、窗口标题、元素名），时间戳和光标坐标都不算。
    """
    if snapshot is None:
        return ""
    parts: list[str] = []
    fg = getattr(snapshot, "foreground", None)
    if fg is not None:
        parts.append(f"F:{getattr(fg, 'title', '')}|{getattr(fg, 'process', '')}")
    for win in getattr(snapshot, "window_list", None) or []:
        parts.append(f"W:{getattr(win, 'title', '')}")
    for el in getattr(snapshot, "elements", None) or []:
        parts.append(f"E:{getattr(el, 'name', '')}|{getattr(el, 'control_type', '')}")
    return hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest()


@dataclass
class AgentConfig:
    """Agent 运行参数。"""

    goal: str = ""
    max_steps: int = 100
    allow_danger: bool = False
    temperature: float = 0.0
    observe_every_step: bool = True
    include_screenshot: bool = False   # 每步附上截图（deepseek-flash 支持看图）
    extra_rules: str = ""
    max_observation_chars: int = 5000
    keep_recent_observations: int = 5
    save_initial_screenshot: bool = True
    step_pause: float = 0.0            # 每步之间的强制停顿，便于人观察
    system_prompt: str = prompts.SYSTEM_PROMPT
    # 工具 schema 子集：auto|browser|quiz|files|all。auto 按目标文本自动选。
    # 默认全量：裁剪省的是上下文压力，但缓存命中率 98% 时真实账单几乎不变，
    # 而剪掉 OS 级 click/press_key/hotkey/activate_window 会在验证码、交卷弹窗、
    # 系统对话框这些"CDP 到不了"的场景直接硬失败（2026-12-08 自动交卷就是代价）。
    # 想要裁剪时显式传 --tools-profile quiz|browser|files。
    tools_profile: str = "all"


@dataclass
class AgentRun:
    """一次任务的完整结果。"""

    goal: str
    ok: bool = False
    success: bool = False
    summary: str = ""
    steps: int = 0
    stopped_reason: str = ""
    needs_human: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    transcript: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal, "ok": self.ok, "success": self.success,
            "summary": self.summary, "steps": self.steps,
            "stopped_reason": self.stopped_reason, "needs_human": self.needs_human,
            "duration_s": round(self.finished_at - self.started_at, 1),
            "actions": self.actions, "usage": self.usage,
        }


class Agent:
    """把 LLM、执行器和感知层串起来的主循环。"""

    def __init__(self, llm: LLMClient, executor: Executor, ctx: ActionContext,
                 config: AgentConfig,
                 log: Callable[[str, str], None] | None = None) -> None:
        self.llm = llm
        self.executor = executor
        self.ctx = ctx
        self.config = config
        self._log = log or ctx.log

    # -- 事件流 ----------------------------------------------------------
    def stream(self) -> Iterator[dict[str, Any]]:
        """执行任务并逐步 ``yield`` 事件（CLI 和 Web 都用它做实时输出）。

        这是一个真正的生成器：每产生一个事件就 ``yield`` 一次，
        调用方逐步消费即可实时看到 Agent 的思考和动作。
        订阅者（``subscribe``）仍然会在事件产生的**当下**收到通知，
        不受消费速度影响。
        """
        cfg = self.config
        run = AgentRun(goal=cfg.goal, started_at=time.time())
        yield self._emit("start", goal=cfg.goal, max_steps=cfg.max_steps,
                         model=self.llm.config.model)

        # ---- 初始观察 ----
        try:
            snapshot = self.ctx.take_snapshot(
                include_uia=True, include_ocr=True,
                save_image=cfg.save_initial_screenshot)
        except Exception as exc:
            self._log("warn", f"初始感知失败：{exc}")
            snapshot = None

        from .perceive import quick_context
        try:
            context = quick_context()
        except Exception:
            context = ""

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": cfg.system_prompt},
            {"role": "user", "content": prompts.build_goal_message(
                cfg.goal, snapshot, context, cfg.extra_rules)},
        ]
        if snapshot is not None:
            yield self._emit("observation", text=snapshot.render(), step=0,
                             snapshot=snapshot.as_dict())

        only = _tool_names(self.executor.registry, cfg.tools_profile, cfg.goal)
        tools = self.executor.registry.openai_tools(allow_danger=cfg.allow_danger, only=only)
        yield self._emit("tools", count=len(tools),
                         names=[t["function"]["name"] for t in tools])

        last_error = ""
        finish_info: dict[str, Any] | None = None
        stopped = ""
        # 重复动作熔断用的状态（每次 run 重置）
        self._last_signature: tuple[str, str] | None = None
        self._repeat_run = 0
        # "瞎点"计数：连续多少步界面读不出任何元素
        self._blind_run = 0
        # 空转检测用的状态（每次 run 重置）
        self._empty_replies = 0        # 连续多少轮没给出可执行动作
        self._stall = 0                # 连续多少轮只读动作拿到完全相同的内容
        self._last_read_fp: dict[str, str] = {}
        self._last_screen = ""
        if snapshot is not None and not snapshot.elements:
            self._blind_run = 1

        for step in range(1, cfg.max_steps + 1):
            if self.ctx.killswitch.triggered:
                stopped = f"急停：{self.ctx.killswitch.reason}"
                yield self._emit("stopped", reason=stopped)
                break

            remaining = cfg.max_steps - step
            blind = self._blind_run
            if blind >= BLIND_WARN_STEPS:
                self._log("warn", f"👁 连续 {blind} 步读不到界面元素，已提醒模型换打法")
                yield self._emit("blind", step=step, count=blind)
            messages = self._trim_history(messages, cfg.keep_recent_observations)
            messages.append({"role": "user",
                             "content": prompts.build_step_hint(
                                 step, cfg.max_steps, remaining, last_error, blind)})
            last_error = ""

            # ---- 问模型 ----
            yield self._emit("thinking", step=step)
            try:
                response = self._ask(messages, tools, snapshot)
            except LLMError as exc:
                stopped = f"调用模型失败：{exc}"
                yield self._emit("error", message=str(exc))
                break

            # 累计 token 用量。前缀缓存命中与否直接决定实际花费，
            # 所以把 命中/未命中 也分开记下来——不然只看 prompt_tokens
            # 会严重高估成本（系统提示词 + 工具 schema 每次都一样，是最容易被缓存的）。
            for key in ("prompt_tokens", "completion_tokens",
                        "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"):
                value = int(response.usage.get(key) or 0)
                if value:
                    run.usage[key] = run.usage.get(key, 0) + value
            yield self._emit("llm", step=step, content=response.content,
                             reasoning=response.reasoning[:600],
                             tool_calls=[{"name": c.name, "arguments": c.arguments}
                                         for c in response.tool_calls],
                             ms=response.elapsed_ms)

            # ---- 模型没给动作（纯说话，或参数被截断）----
            if not response.tool_calls:
                text = (response.content or "").strip()
                if step >= cfg.max_steps or remaining <= 0:
                    run.summary = text or "达到最大步数，任务未确认完成"
                    stopped = "达到最大步数"
                    break
                self._empty_replies += 1
                messages.append({"role": "assistant", "content": text or "(空)"})
                yield self._emit("narration", text=text)
                if response.bad_tool_args or response.finish_reason == "length":
                    # 参数被截断：这不是"模型偷懒"，是输出长度不够。以前会把半截参数
                    # 当动作发出去，执行器报"缺少必填参数"，模型再原样重发一遍。
                    # 现在明确告诉它"被截断了，写短点"，它才有可能真的改写法。
                    last_error = ("你上一轮的动作参数不是完整 JSON（输出被截断），所以没有执行。"
                                  "请把脚本/参数写短，或拆成几次调用；不要再发同样长度的长内容。")
                else:
                    last_error = ("你上一轮没有调用任何动作。请调用一个动作来推进任务，"
                                  "完成后调用 finish。")
                if self._empty_replies >= MAX_EMPTY_REPLIES:
                    run.summary = text or (f"连续 {self._empty_replies} 轮没有给出可执行的动作，"
                                                   f"已停止以免继续空转")
                    stopped = f"连续 {self._empty_replies} 轮未给出动作"
                    yield self._emit("error", message=run.summary)
                    break
                continue

            self._empty_replies = 0

            # ---- 执行动作（只执行第一个，保证状态推演可控）----
            messages.append({
                "role": "assistant",
                "content": response.content or None,
                "tool_calls": [c.as_message_part() for c in response.tool_calls],
            })

            primary = response.tool_calls[0]
            yield self._emit("action", step=step, name=primary.name,
                             params=primary.arguments)

            # ---- 重复动作熔断 ----
            # 提示词里已经写了"不要重复调用同一个失败的动作"，但那是软约束。
            # 真实教训：读一张公式图片反复折腾，把 30 步预算烧掉一大半。
            # 这里做硬拦截：同一个动作 + 同样的参数连续第 4 次就直接不执行。
            signature = (primary.name,
                         json.dumps(primary.arguments, sort_keys=True, ensure_ascii=False))
            if signature == self._last_signature:
                self._repeat_run += 1
            else:
                self._last_signature, self._repeat_run = signature, 1

            if self._repeat_run > MAX_IDENTICAL_REPEAT:
                result = ActionResult(
                    action=primary.name, params=primary.arguments, ok=False,
                    denied=True, reason="重复动作熔断",
                    error=(f"动作 {primary.name} 用完全相同的参数已经连续执行了 "
                           f"{MAX_IDENTICAL_REPEAT} 次仍未推进任务，已阻止继续重复。"
                           f"必须换一个动作、换参数、或改用别的方法；"
                           f"实在做不下去就调用 finish 说明卡在哪里。"))
                self._log("warn", f"⛔ 熔断：{primary.name} 连续重复 {self._repeat_run} 次")
                yield self._emit("circuit_break", step=step, name=primary.name,
                                 count=self._repeat_run)
            elif blind >= BLIND_BLOCK_STEPS and primary.name in CLICK_ACTIONS:
                # 界面连续多步读不出任何元素，还在一门心思按坐标点——直接不执行。
                # 真实教训：UU加速器自绘界面，37 步全 ok、零进展，步数全烧在瞎点上。
                result = ActionResult(
                    action=primary.name, params=primary.arguments, ok=False,
                    denied=True, reason="界面读不出元素，禁止继续盲点",
                    error=(f"已经连续 {blind} 步读不到任何界面元素（这个窗口多半是自绘界面），"
                           f"再按坐标点下去只是浪费步数，已阻止 {primary.name}。\n"
                           f"必须换一种打法，任选其一：\n"
                           f"  1) 用键盘：press_key / hotkey（如 Tab 切焦点、Enter 确认、"
                           f"Ctrl+F 搜索），比坐标可靠；\n"
                           f"  2) 用程序的命令行/配置文件等确定性入口，绕开界面；\n"
                           f"  3) 换目标窗口，或先 screenshot 看一眼真实布局再决定；\n"
                           f"  4) 确实需要人看一眼时调用 ask_human 问清楚；\n"
                           f"  5) 判断这任务做不了就调用 finish 说明卡在哪。"))
                self._log("warn", f"🚫 已阻止 {primary.name}：连续 {blind} 步读不到界面元素")
                yield self._emit("circuit_break", step=step, name=primary.name,
                                 count=blind, reason="blind")
            else:
                result = self.executor.run(primary.name, primary.arguments)

            run.steps = step
            run.actions.append(result.as_dict())
            yield self._emit("result", step=step, result=result.as_dict())

            rendered = result.to_text()
            messages.append({
                "role": "tool", "tool_call_id": primary.id,
                "content": clip_text(rendered, cfg.max_observation_chars),
            })
            for extra in response.tool_calls[1:]:
                messages.append({
                    "role": "tool", "tool_call_id": extra.id,
                    "content": "（本系统每轮只执行一个动作，此调用被忽略，请下一轮重新决定）",
                })
                yield self._emit("skipped", name=extra.name)

            if result.snapshot is not None:
                snapshot = result.snapshot
                # 界面读不出元素就累计"瞎点"步数；一旦读出元素立刻清零
                self._blind_run = 0 if snapshot.elements else self._blind_run + 1
                yield self._emit("observation", step=step, text=snapshot.render(),
                                 snapshot=snapshot.as_dict())

            if result.action == "ask_human":
                run.needs_human = str(result.output)
                stopped = "需要人工介入"
                run.summary = str(result.output)
                break

            if result.finished:
                finish_info = result.output if isinstance(result.output, dict) else {}
                run.summary = str(finish_info.get("summary") or result.observation)[:4000]
                run.success = bool(finish_info.get("success", True))
                run.ok = True
                stopped = "任务完成"
                yield self._emit("finished", summary=run.summary, success=run.success)
                break

            if not result.ok:
                last_error = result.error or result.reason or "未知错误"
                if result.denied:
                    last_error += "（该动作被安全策略拒绝，请换一个合法做法）"

            # ---- 无进展检测（纯本地，不额外调用模型，零 token）----
            # 判据只用在**只读动作**上：写动作（click / type / …）即使回同一句话，
            # 真实界面也可能已经变了，不能因为回显一样就判它没进展。
            # 只读动作反复读到一模一样的内容，就是标准的空转。
            action_def = None
            try:
                action_def = self.executor.registry.get(primary.name)
            except Exception:
                action_def = None
            readonly = action_def is not None and not action_def.mutates

            screen_now = _screen_signature(snapshot)
            moved = screen_now != self._last_screen
            self._last_screen = screen_now

            if not readonly or moved:
                self._stall = 0
            elif not result.ok and not result.denied:
                # 真的报错了（不是被拦下），说明状态确实变了，重新计数
                self._stall = 0
            else:
                fingerprint = hashlib.sha1(
                    rendered.encode("utf-8", "replace")).hexdigest()
                if self._last_read_fp.get(primary.name) == fingerprint:
                    self._stall += 1
                else:
                    self._stall = 0
                self._last_read_fp[primary.name] = fingerprint

            if self._stall >= STALL_STOP_STEPS:
                run.summary = (f"连续 {self._stall} 轮用同样的方式读到的内容和之前完全一样，"
                               f"没有任何新信息，已停止以免继续空转。卡在动作 {primary.name}。")
                stopped = "无进展止损"
                yield self._emit("error", message=run.summary)
                break
            if self._stall >= STALL_WARN_STEPS:
                last_error = (f"你已经连续 {self._stall} 轮拿到完全相同的内容，"
                              f"说明这样读不到新信息。立刻换一种做法：换动作、换参数，"
                              f"或直接 finish 说明卡在哪。")
                yield self._emit("stalled", step=step, count=self._stall)

            if cfg.step_pause > 0:
                time.sleep(cfg.step_pause)
        else:
            stopped = "达到最大步数"

        run.stopped_reason = stopped or "结束"
        run.finished_at = time.time()
        if not run.summary:
            run.summary = f"任务未完成（{run.stopped_reason}）"
        self._last_run = run
        yield self._emit("done", run=run.as_dict())

    # -- 内部 ------------------------------------------------------------
    def _ask(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
             snapshot: Snapshot | None) -> LLMResponse:
        if self.config.include_screenshot and snapshot and snapshot.image is not None:
            return self._ask_with_image(messages, tools, snapshot)
        return self.llm.chat(messages, tools=tools,
                             temperature=self.config.temperature)

    def _ask_with_image(self, messages: list[dict[str, Any]],
                        tools: list[dict[str, Any]],
                        snapshot: Snapshot) -> LLMResponse:
        """把截图作为图像内容附在最后一条 user 消息上。

        注意用 **PNG** 而不是 JPEG：JPEG 的块效应会把小字号代码和公式糊掉，
        而模型这边是按"最多 1024 token/图"计费的，压不压缩几乎不影响成本。
        ``detail=original`` 保留原图，否则会被缩到 512x512 直接读不清。
        """
        import base64

        shot = snapshot.image.scaled(1600, 1000)
        data = base64.b64encode(shot.to_bytes("png")).decode("ascii")
        msgs = [dict(m) for m in messages]
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                original = msgs[i].get("content")
                if isinstance(original, str):
                    msgs[i]["content"] = [
                        {"type": "text", "text": original},
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/png;base64,{data}",
                                       "detail": "original"}},
                    ]
                break
        return self.llm.chat(msgs, tools=tools, temperature=self.config.temperature)

    @staticmethod
    def _trim_history(messages: list[dict[str, Any]], keep_recent: int) -> list[dict[str, Any]]:
        """上下文超预算时，**从最前面整批丢掉最老的几轮对话**。

        踩过的坑（实测）：早期版本会把"过期的工具结果"**原地改写成占位符**。
        看着很合理——上下文确实变短了——但改的位置在对话靠前处，前缀缓存
        从被改的那一条起整段失效。10 步模拟：

            步 1~6   纯追加      命中率 85→90%，每步未命中 ~1714 token
            步 7     开始改写    命中率掉到 53.9%，未命中 8322 token
            步 8                单步耗时从 1.6s 涨到 7.6s

        未命中 token 是要真花钱的，也是要真等的。所以现在：
          · 只**整条丢弃**，绝不改写任何已有消息的内容；
          · 攒到超预算才丢，而且一次丢够（丢到预算的 70%），
            这样两次丢弃之间全是纯追加，前缀缓存全中。

        ``keep_recent`` 现在的作用是"至少保留多少轮"，防止一次丢太狠。
        """
        if _history_chars(messages) <= CONTEXT_CHAR_BUDGET:
            return messages

        head, rest = messages[:2], messages[2:]      # 保住 system + 目标
        rounds: list[list[dict[str, Any]]] = []
        for msg in rest:
            if msg.get("role") == "user" or not rounds:
                rounds.append([msg])
            else:
                rounds[-1].append(msg)

        floor = max(1, int(keep_recent))
        target = int(CONTEXT_CHAR_BUDGET * CONTEXT_TRIM_TARGET)
        while len(rounds) > floor and _history_chars(head + _flatten(rounds)) > target:
            rounds.pop(0)
        return head + _flatten(rounds)

    def _emit(self, kind: str, **payload: Any) -> dict[str, Any]:
        """广播一个事件，并返回它（便于 ``yield self._emit(...)``）。"""
        event = {"kind": kind, "ts": time.time(), **payload}
        self.ctx.emit(kind, **payload)
        self._events = getattr(self, "_events", [])
        self._events.append(event)
        self._on_event(event)
        return event

    def _on_event(self, event: dict[str, Any]) -> None:
        listeners = getattr(self, "_listeners", None)
        if listeners:
            for fn in list(listeners):
                try:
                    fn(event)
                except Exception:
                    pass

    def subscribe(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners = getattr(self, "_listeners", [])
        self._listeners.append(fn)

    # -- 同步接口 --------------------------------------------------------
    def run(self, on_event: Callable[[dict[str, Any]], None] | None = None) -> AgentRun:
        """跑到结束，返回结果。

        ``on_event`` 会以订阅者身份收到每一个事件（``stream()`` 已经负责产出，
        这里不再重复推送）。
        """
        if on_event:
            self.subscribe(on_event)
        for _ in self.stream():
            pass
        return getattr(self, "_last_run", AgentRun(goal=self.config.goal))

# -*- coding: utf-8 -*-
"""LLM 客户端：OpenAI 兼容的 Chat Completions + Function Calling。

只用标准库 ``urllib``，不引入任何 HTTP 依赖。

密钥解析顺序（先找到先用）：
    1. 显式传入
    2. 环境变量 ``AUTOPILOT_API_KEY`` / ``DEEPSEEK_API_KEY`` / ``OPENAI_API_KEY``
    3. 本项目的 ``var/config.json``
    4. DSH 的凭据库 ``~/.dsh/.credentials.yaml``
    5. ``.env`` 文件

这样在本机可以直接复用已有的 DeepSeek 密钥，不用重复配置。
"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

_ENV_KEYS = ("AUTOPILOT_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY")
_ENV_BASE = ("AUTOPILOT_BASE_URL", "DEEPSEEK_BASE_URL", "OPENAI_BASE_URL")
_ENV_MODEL = ("AUTOPILOT_MODEL", "DEEPSEEK_MODEL", "OPENAI_MODEL")

# 输出被截断时，本地重试能放大到的上限。再大就会撞模型侧的硬限制。
MAX_OUTPUT_CEILING = 16384

# max_tokens 被服务端 400 拒绝时，按这个阶梯逐级往下退。
# 为什么要多档：各家模型的输出上限差得很远（DeepSeek 8192，Qwen 主流 8192，
# 但老的开源模型可能只有 1500~2000）。只退一档到 4096 的话，上限 2000 的模型
# 会连着 400 两次，整个任务直接挂。
OUTPUT_BUDGET_STEPS = (8192, 4096, 2048, 1024)


class LLMError(RuntimeError):
    """LLM 调用失败。"""


def _sum_usage(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """把两次请求的 usage 相加（"截断 + 重试"的两次都要算钱）。"""
    out = dict(a)
    for key, value in (b or {}).items():
        if isinstance(value, (int, float)) and isinstance(out.get(key, 0), (int, float)):
            out[key] = out.get(key, 0) + value
        else:
            out[key] = value
    return out


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def as_message_part(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function",
                "function": {"name": self.name,
                             "arguments": json.dumps(self.arguments, ensure_ascii=False)}}


@dataclass
class LLMResponse:
    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    # 这一轮的工具参数不是合法 JSON（几乎都是被 max_tokens 截断）。
    # 单独标出来，好让上层"不执行、直接提示缩短"，而不是把半截动作丢给执行器。
    bad_tool_args: bool = False
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMConfig:
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_MODEL
    temperature: float = 0.0
    # 输出上限，不是输出量：模型不需要就不会写。4096 对"带一大段 JS 的 browser_eval"
    # 明显偏小，参数一被截断就变成半截 JSON → 执行失败 → 模型原样重发 → 再截断，
    # 这是最典型的空转。8192 只是把天花板抬高，正常轮次的 completion 长度一点不变。
    max_tokens: int = 8192
    timeout: float = 180.0
    retries: int = 3
    extra_body: dict[str, Any] = field(default_factory=dict)

    def resolved(self) -> "LLMConfig":
        cfg = LLMConfig(**{**self.__dict__})
        cfg.api_key = cfg.api_key or resolve_api_key()
        cfg.base_url = (cfg.base_url or DEFAULT_BASE_URL).rstrip("/")
        cfg.model = cfg.model or DEFAULT_MODEL
        return cfg


# --------------------------------------------------------------------------
# 配置发现
# --------------------------------------------------------------------------


def _read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _read_dsh_credentials() -> dict[str, str]:
    """读取 DSH 的凭据库（只取需要的键，不修改原文件）。"""
    path = Path.home() / ".dsh" / ".credentials.yaml"
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        match = re.search(rf"(?m)^\s*{key}:\s*(\S+)\s*$", text)
        if match:
            out[key] = match.group(1)
    return out


def load_project_config(workspace: str | Path | None = None) -> dict[str, Any]:
    """读取 ``var/config.json``（可选）。"""
    base = Path(workspace) if workspace else Path.cwd()
    for candidate in (base / "var" / "config.json", base / "config.json"):
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
    return {}


def resolve_api_key(workspace: str | Path | None = None) -> str:
    for key in _ENV_KEYS:
        if os.environ.get(key):
            return str(os.environ[key])
    cfg = load_project_config(workspace)
    for key in _ENV_KEYS + ("api_key", "apiKey"):
        if cfg.get(key):
            return str(cfg[key])
    dotenv = _read_dotenv((Path(workspace) if workspace else Path.cwd()) / ".env")
    for key in _ENV_KEYS:
        if dotenv.get(key):
            return dotenv[key]
    dsh = _read_dsh_credentials()
    for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        if dsh.get(key):
            return dsh[key]
    return ""


def resolve_base_url(workspace: str | Path | None = None) -> str:
    for key in _ENV_BASE:
        if os.environ.get(key):
            return str(os.environ[key])
    cfg = load_project_config(workspace)
    if cfg.get("base_url"):
        return str(cfg["base_url"])
    dotenv = _read_dotenv((Path(workspace) if workspace else Path.cwd()) / ".env")
    for key in _ENV_BASE:
        if dotenv.get(key):
            return dotenv[key]
    return DEFAULT_BASE_URL


def resolve_model(workspace: str | Path | None = None) -> str:
    for key in _ENV_MODEL:
        if os.environ.get(key):
            return str(os.environ[key])
    cfg = load_project_config(workspace)
    if cfg.get("model"):
        return str(cfg["model"])
    dotenv = _read_dotenv((Path(workspace) if workspace else Path.cwd()) / ".env")
    for key in _ENV_MODEL:
        if dotenv.get(key):
            return dotenv[key]
    return DEFAULT_MODEL


# 复核用的模型：比 flash 强一档，专门用来独立重做一遍关键判断。
# 一次复核大约 2000 输入 + 500 输出 token，空闲时段约 0.016 元——
# 用在"提交不可逆"和"拿不准"的场合非常划算。
REVIEW_MODEL = "deepseek-v4-pro"


def review(question: str, my_answer: str = "", context: str = "",
           workspace: str | Path | None = None,
           model: str = REVIEW_MODEL, max_tokens: int = 8000) -> LLMResponse:
    """让更强的模型**先独立作答**，再和 ``my_answer`` 对比。

    关键是顺序：必须让它先自己判断，再比对。反过来问"这个答案对吗"，
    它会顺着你的答案说"对"——那就白复核了。

    ``max_tokens`` 要给足：pro 默认开思考模式，思维链按 completion token 计费。
    实测给 1600 时，光推理就把额度用光、``content`` 直接返回空
    （usage 里 completion=1600 而 reasoning=1600，一个字答案都没有）。
    """
    prompt = (
        "你是一位严谨的阅卷老师，正在独立复核一道题。\n"
        "**必须按下面的顺序，不要跳步：**\n"
        "1. 先完全独立地解题，不要参考任何人给出的答案。把你的推理过程写清楚，"
        "每一步都要有依据（定义、定理、极限计算…）。\n"
        "2. 得出你自己的答案。\n"
        "3. 最后才和下面的「待复核答案」对比，明确写出是否一致；"
        "如果不一致，指出对方错在哪一步。\n\n"
        f"# 题目\n{question}\n"
    )
    if context:
        prompt += f"\n# 补充信息\n{context}\n"
    if my_answer:
        prompt += (f"\n# 待复核答案（第 3 步之前不要看它）\n{my_answer}\n"
                   f"\n最后一行必须严格用这个格式：`结论：一致` 或 `结论：不一致（正确答案是 X）`")
    else:
        prompt += "\n最后一行必须严格用这个格式：`结论：正确答案是 X`"

    cfg = LLMConfig(
        model=model or REVIEW_MODEL,
        base_url=resolve_base_url(workspace),
        api_key=resolve_api_key(workspace),
        max_tokens=max_tokens,
        # 复核需要思考（要真算一遍），但不需要 high。实测同一道题：
        #   effort=high  23.0s / 1778 推理 token
        #   effort=low   12.0s /  879 推理 token   ← 结论一样且正确
        extra_body={"reasoning_effort": "low"},
    ).resolved()
    if not cfg.api_key:
        raise LLMError("没有配置 API 密钥，无法复核")
    try:
        out = LLMClient(cfg, workspace=workspace).chat(
            [{"role": "user", "content": prompt}], temperature=0.0)
    except LLMError:
        if cfg.model == resolve_model(workspace):
            raise
        # 拿不到更强的模型就退回默认模型：复核弱一点，总比不复核强
        cfg.model = resolve_model(workspace)
        out = LLMClient(cfg, workspace=workspace).chat(
            [{"role": "user", "content": prompt}], temperature=0.0)
    if not (out.content or "").strip():
        # pro 的思考模式能把输出额度整个吃干净、content 返回空——实测给到 8000
        # 仍然 completion=8000 / reasoning=8000，一个字答案都没有（2026-10-19 22:10 两次都这样）。
        # 复核要的是**结论**不是推理过程：关掉思考再问一次，基本一定拿得到答案。
        # 这一步很关键：复核失败会卡住"提交前必须复核"的强制流程，整个任务就交不上去了。
        cfg.extra_body = {"thinking": {"type": "disabled"}}
        out = LLMClient(cfg, workspace=workspace).chat(
            [{"role": "user", "content": prompt}], temperature=0.0)
        if not (out.content or "").strip():
            raise LLMError(
                f"复核模型关掉思考后仍未给出答案（completion="
                f"{out.usage.get('completion_tokens')}）。换个模型或稍后重试。")
    return out


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------


class LLMClient:
    """OpenAI 兼容接口的最小实现。"""

    def __init__(self, config: LLMConfig | None = None,
                 workspace: str | Path | None = None,
                 log: Callable[[str, str], None] | None = None) -> None:
        self.workspace = workspace
        base = config or LLMConfig()
        if not base.api_key:
            base.api_key = resolve_api_key(workspace)
        if base.base_url == DEFAULT_BASE_URL:
            base.base_url = resolve_base_url(workspace)
        if base.model == DEFAULT_MODEL:
            base.model = resolve_model(workspace)
        self.config = base
        self._log = log or (lambda level, msg: None)
        self._ctx = ssl.create_default_context()
        self.calls = 0
        self.total_ms = 0.0

    # -- 底层请求 --------------------------------------------------------
    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.config.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "Accept": "application/json",
        }
        last_error: Exception | None = None
        for attempt in range(1, max(1, self.config.retries) + 1):
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.config.timeout,
                                            context=self._ctx) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                last_error = LLMError(f"HTTP {exc.code} {exc.reason} {body}")
                if exc.code in (400, 401, 403, 404, 422):
                    raise last_error from exc
                if attempt < self.config.retries:
                    time.sleep(min(2 ** attempt, 8))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = LLMError(f"网络错误：{exc}")
                if attempt < self.config.retries:
                    time.sleep(min(2 ** attempt, 8))
        raise last_error or LLMError("请求失败")

    def _get(self, path: str) -> dict[str, Any]:
        url = f"{self.config.base_url}{path}"
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.config.api_key}"})
        with urllib.request.urlopen(request, timeout=self.config.timeout,
                                    context=self._ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # -- 公开接口 --------------------------------------------------------
    def chat(self, messages: list[dict[str, Any]],
             tools: list[dict[str, Any]] | None = None,
             tool_choice: str | dict[str, Any] | None = "auto",
             temperature: float | None = None,
             max_tokens: int | None = None) -> LLMResponse:
        """发一轮对话，返回文本和/或工具调用。"""
        if not self.config.api_key:
            raise LLMError(
                "没有找到 API 密钥。请任选一种方式配置：\n"
                "  1) set AUTOPILOT_API_KEY=sk-xxx\n"
                "  2) 在 var/config.json 里写 {\"api_key\": \"sk-xxx\"}\n"
                "  3) 在项目根目录建 .env 写入 AUTOPILOT_API_KEY=sk-xxx")

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        payload.update(self.config.extra_body)

        budget = int(payload.get("max_tokens") or 0)
        while True:
            try:
                response = self._complete(payload)
                break
            except LLMError as exc:
                # 400 = 请求本身不合法，这里最常见的就是 max_tokens 超过模型上限。
                # 一级一级往下退，直到能跑；退到底还不行就把错误原样抛出去。
                smaller = next((v for v in OUTPUT_BUDGET_STEPS if v < budget), 0)
                if "400" in str(exc) and smaller:
                    self._log("warn",
                              f"⚠ 模型不接受 max_tokens={budget}，降到 {smaller} 重试")
                    budget = smaller
                    payload = {**payload, "max_tokens": budget}
                    continue
                raise

        # 输出撞到 max_tokens（finish_reason=length）：动作参数十有八九是半截 JSON，
        # 拿去执行只会得到"缺少必填参数"，模型看不出是被截断，就原样重发、再被截断。
        # 与其让它空转好几轮（每轮都是几万输入 token），不如本地放大预算重试一次。
        if response.finish_reason == "length" and 0 < budget < MAX_OUTPUT_CEILING:
            bigger = min(budget * 2, MAX_OUTPUT_CEILING)
            try:
                retried = self._complete({**payload, "max_tokens": bigger})
            except LLMError as exc:
                # 有的模型侧不接受更大的 max_tokens（直接 400）。宁可沿用截断结果，
                # 也不能因为"想修截断"反而把整个任务搞挂。
                self._log("warn", f"⚠ 放大 max_tokens 重试失败（{exc}），沿用截断结果")
            else:
                self._log("warn", f"⚠ 输出被 max_tokens={budget} 截断，已按 {bigger} 重试一次")
                # 两次请求的 token 都要算进账单，否则统计会严重低估真实花费
                retried.usage = _sum_usage(response.usage, retried.usage)
                response = retried
        return response

    def _complete(self, payload: dict[str, Any]) -> LLMResponse:
        """真正发一次请求并解析；重试策略由 ``chat`` 负责。"""
        started = time.perf_counter()
        raw = self._post("/chat/completions", payload)
        elapsed = (time.perf_counter() - started) * 1000
        self.calls += 1
        self.total_ms += elapsed

        choices = raw.get("choices") or []
        if not choices:
            raise LLMError(f"响应里没有 choices：{str(raw)[:300]}")
        choice = choices[0]
        message = choice.get("message") or {}

        calls: list[ToolCall] = []
        broken = False
        for item in message.get("tool_calls") or []:
            fn = item.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError, ValueError):
                # 参数不是完整 JSON（基本都是被截断）。**绝不**把它当动作发出去：
                # 以前塞成 {"_raw": ...}，执行器只会报"缺少必填参数：script"，
                # 模型看不到"我被截断了"这个事实，于是一路原样重发。
                broken = True
                continue
            calls.append(ToolCall(id=str(item.get("id") or f"call_{len(calls)}"),
                                  name=str(fn.get("name") or ""), arguments=args))
        if broken and choice.get("finish_reason") == "length":
            # 整体被截断时，合法的那几条也未必完整，整批作废更安全；
            # 否则只丢掉坏的那一条，别把同一轮里合法的调用一起废掉（那是白丢一轮）。
            calls = []

        return LLMResponse(
            content=str(message.get("content") or ""),
            reasoning=str(message.get("reasoning_content") or ""),
            tool_calls=calls,
            bad_tool_args=broken,
            finish_reason=str(choice.get("finish_reason") or ""),
            usage=raw.get("usage") or {},
            elapsed_ms=round(elapsed, 1),
            raw=raw,
        )

    def list_models(self) -> list[str]:
        try:
            data = self._get("/models")
            return [str(m.get("id")) for m in (data.get("data") or [])]
        except Exception as exc:
            self._log("warn", f"获取模型列表失败：{exc}")
            return []

    def ping(self) -> dict[str, Any]:
        """连通性自检。"""
        started = time.perf_counter()
        try:
            resp = self.chat([{"role": "user", "content": "回复两个字：正常"}], max_tokens=512)
            return {
                "ok": True,
                "model": self.config.model,
                "reply": (resp.content or "").strip()[:60],
                "ms": round((time.perf_counter() - started) * 1000, 1),
                "usage": resp.usage,
            }
        except Exception as exc:
            return {"ok": False, "model": self.config.model, "error": str(exc)}

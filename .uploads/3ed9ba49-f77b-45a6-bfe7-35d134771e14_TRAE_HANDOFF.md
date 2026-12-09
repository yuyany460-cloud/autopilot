# 交给 Trae 的改动清单（AutoPilot）

> 目标：只修"会影响答题正确率 / 会让任务卡住 / 会白烧 token"的问题。**不要顺手重构**。
> 目录：`D:\code\autopilot`（Windows，解释器 `D:\code\python\python.exe`）

## 红线（先看这个）

1. **不要动已修好的两处**：`autopilot/screen.py:190` 的 `diff_ratio` 已改为三通道比较（含 R 通道）；`autopilot/fastread.py` 的 `OCRDaemon._readline` 已改为 `queue.get(timeout)`。清单里说"diff_ratio 只比 B/G""OCR 没超时"的都是旧信息。
2. **不要跑全量 pytest 当习惯动作**：全量 451 条约 50 秒。改一处只跑相关文件，最后跑一次全量。
3. **改前先 `Copy-Item x.py x.py.bakN -Force`**。
4. **不联网装依赖、不动 `extensions/`、不重启 Edge**（扩展正连着用户真实浏览器）。
5. `examples/pta-auto.py:593` 的 `build_program_prompt` 是死代码（后被 1049 行覆盖），**不在范围内**，别删。

## 证据强度（先看清"确定是提升"还是"防御性"）

| 项 | 代码缺陷 | 对 Auto 的实际收益 | 结论 |
|---|---|---|---|
| 5 工具子集 | 成立（`agent.py:170` 无 `only=`） | **确定且可量化**：每步 71 个 schema ≈ 29,396 字符 | 最优先 |
| 4 前台窗口 | 成立（`get_foreground` 不排除自身） | 确定：首步快照会落在自己终端上 | 做 |
| 1 公式误判 | 成立（`quizread.py:61`、`:339`） | **未证实**：没有日志证明 PTA 的 `alt` 真是文件名 | 做，但先加计数验证 |
| 2 截断 | 成立（`pta-auto.py:1191` 只看空内容） | 条件性：只有超长卷才触发（上次整卷 50 题是成功的） | 做，中等优先 |
| 3 宽松校验 | 成立（`actions.py:2432` 严格等值） | 未证实：`_text_written` 已忽略空白，真正的触发点只有"自动补括号" | 做，但必须留痕 |
| 6 多选/填空 | 成立（`pta-auto.py:81-83` 只收 radio） | 真实（PTA 确有多选/填空），但要先探测页面 DOM | 最后做 |

---

## 改动 A（最优先）：工具 schema 按阶段裁剪

- 位置：`autopilot/agent.py:170`
- 现状：`self.executor.registry.openai_tools(allow_danger=cfg.allow_danger)` 全量发送；`registry.openai_tools(allow_danger, only=...)`（`registry.py:256`）早就支持子集。
- 改法：新增配置 `tools_profile`（`auto|browser|quiz|files|all`，默认 `auto`）。`auto` 判据：目标文本含"网页/作业/考试/题/提交"→ 浏览器 + 答题 + 通用感知；否则全量。
- **硬性要求**：以下动作在任何子集里都必须存在，否则模型会退化成瞎点：`ask_human`、`browser_eval`、`browser_get_text`、`read_screen`、`browser_screenshot`、`done`。
- 必测：`tests/test_agent.py` 加一条——`auto` 模式下请求体 `tools` 数量 < 全量，且包含上述 6 个名字。
- 验收：`pytest -q tests/test_agent.py` 通过；`python -m autopilot do --no-log browser_status` 仍正常（确认注册表没被改坏）。

## 改动 B：前台窗口可能是自己

- 位置：`autopilot/windows.py` 的 `get_foreground()`
- 现状：`list_windows()` 排除了自身控制台，`get_foreground()` 没有 → 初始快照的"前台窗口/UIA/OCR 区域"落在自己终端上。
- 改法：命中自身进程（`os.getpid()` 所属进程名 + `ConsoleWindowClass`）时，退到 `list_windows()` 里第一个非自身、可见、未最小化的窗口；找不到再返回 `None`。
- 已核实安全：`perceive.Snapshot.render()`（`perceive.py:186`）有 `if self.foreground:` 保护；`_collect_ocr`（`:406`）有 `and fg` 保护；`_collect_uia`（`:390`）用 `fg.hwnd if fg else 0`。返回 `None` 不会炸。
- 必测：`tests/test_perceive.py` 加一条，mock `winapi.get_foreground_window` 返回自身 PID 的 hwnd，断言 `get_foreground()` 不等于自身窗口。

## 改动 C：quizread 把文件名当公式（防御性，先加计数）

- 位置：`autopilot/quizread.py:55-70`（`texOf`）、`:337-346`（`prepare_images` 无条件信任 `alt`）
- 缺陷：`texOf` 判据 `/[\\^_√∫∑π≤≥]|[A-Za-z]\s*[=<>]|\d\s*\/\s*\d/` 里含 `_`，`alt="equation_1.png"` 直接命中；`prepare_images` 拿到 `alt` 就写进题干并 `continue`，跳过视觉识别。
- 改法：
  1. 复用 `autopilot/actions.py` 的 `_formula_from_dom` 判据：**正向数学证据**（`^`、`\`、`√`、`∫`、`∑`、`π`、`≤`、`≥`、`\frac`、`\sqrt`、`\left`）**且排除**文件名/URL（`.png|.jpg|.jpeg|.gif|.svg|.webp` 结尾、`http` 开头、`^[\w-]+\.\w{2,4}$`）。
  2. **必须加计数**：`prepare_images` 的 `stats` 里新增 `alt_rejected`，把被判成文件名的 `alt` 数量、前 3 个原值记进结果。这样下次真跑一次就知道这问题到底有没有发生——不要凭猜。
- 必测：`tests/test_quizread.py` 加 3 条：`equation_1.png` 不通过、`a<b.png` 不通过、`\frac{1}{2}` 通过；再断言 `stats["alt_rejected"] == 2`。

## 改动 D：LLM 输出被截断却当成功

- 位置：`examples/pta-auto.py:1176-1196`（`_chat_with_retry`）
- 已核实：`LLMResponse.finish_reason` 存在（`autopilot/llm.py:58`，由 `:368` 填充），**不需要改 llm.py**。
- 改法：`finish_reason in ("length", "max_tokens")` → 视为截断，关思考重试一次；仍截断则抛异常，文案含 `finish_reason`、`usage`、已收字符数。调用点按题量分批（单选 ≤8 题/批、编程 ≤3 题/批），单批失败不影响已成功批次；单选批 `max_tokens` 4096 → 8192。
- 必测：不联网，用假 client 造 `finish_reason="length"` 的响应，断言发生重试、最终报错文案含"截断"。

## 改动 E：写入校验过严（必须留痕）

- 位置：`autopilot/actions.py:2428-2432`（`_text_written`）
- 已核实：它已经 `re.sub(r"\s+", "")`，所以"多插空行"这类差异**不会**误判（`pta-auto.py:709` 的注释里 188→189 那种情况已覆盖）。真正会误判的是**编辑器自动补括号/自动闭合引号**（`(` → `()`）。
- 改法：严格比较失败后，用 `pta-auto.py:724` `_same_code_loose` 的同款逻辑（去全部空白 + 去行尾 `;` + 前缀相似度 ≥60%）再判一次；**宽松通过时返回文案必须写明**"（宽松校验通过：编辑器自动补全）"，不许静默当成功。宽松也不通过 → 仍按原逻辑抛 `WRITE_FAILED_HINT`。
- 必测：`tests/test_gain_fixes.py` 加 2 条：`_text_written("a=1;", "a=1")` 严格失败、宽松通过；`_text_written("完全不相干", "a=1")` 两档都失败。

## 改动 F（最后）：多选 / 填空 / 纯文本题

- 位置：`examples/pta-auto.py:81-83`（`FILL_JS` 只收 `input[type=radio]`，无 `name` 全落 `groups[""]`）、`EXTRACT_JS` 同源
- **改之前先探测**：在真实 PTA 作业页执行一次
  ```js
  JSON.stringify({radio: document.querySelectorAll('input[type=radio]').length,
                  check: document.querySelectorAll('input[type=checkbox]').length,
                  text: document.querySelectorAll('input[type=text],textarea').length})
  ```
  只有 `check>0` 或 `text>0` 才动手，否则这项对 Auto 没有收益，直接跳过。
- 改法：checkbox 按 `name` 分组 → `type:"multi"`（答案是下标数组）；text/textarea → `type:"fill"`（答案字符串数组）；识别不了的题型收进 `unknown[]` 并**显式报警**，不许静默丢题。
- 必测：新建 `tests/test_pta_extract.py`，用三段 HTML 片段断言分组与题型标记。

## 交付要求

- 每完成一项，往 `D:\code\autopilot\var\trae_fix_log.md` 写一行：改了哪个文件、跑了哪条测试、结果。
- 全部完成后跑一次全量 `python -m pytest -q`，把最后一行贴进日志（基线：**451 passed**）。
- 不要 git 提交（目录里没有 git），不要动 Edge 进程。
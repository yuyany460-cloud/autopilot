# -*- coding: utf-8 -*-
"""多选题（checkbox）填充测试。

PTA 的题库里以前只出现过单选 radio + 程序填空题，所以 ``FILL_JS`` 一度只认 radio。
这里用本地 fixture 把多选题的真实结构复现出来（同名一组、可勾多个、可能带着
平台预置的错误勾选），验证三件事：

1. ``texts=["A","C"]`` 能精确勾上 A 和 C；
2. 平台预置勾错的 B 会被**取消**（幂等设置，而不是"点一下就算了"）；
3. 单选那条路没有被改坏。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# 结构照抄 PTA：题干在容器里，选项用 label 包着 input；
# 多选那题故意预置一个错误勾选（B），用来验证"该清掉的会被清掉"。
PAGE = """<!doctype html><html><head><meta charset="utf-8"></head><body>
<div id="1001">
  <div>1-1 下面哪个是质数？</div>
  <label><input type="radio" name="q1"> A. 4</label>
  <label><input type="radio" name="q1"> B. 7</label>
  <label><input type="radio" name="q1"> C. 9</label>
</div>
<div id="1002">
  <div>1-2 下面哪些是质数？（多选）</div>
  <label><input type="checkbox" name="q2" checked> A. 2</label>
  <label><input type="checkbox" name="q2"> B. 15</label>
  <label><input type="checkbox" name="q2"> C. 11</label>
  <label><input type="checkbox" name="q2"> D. 21</label>
</div>
</body></html>"""


def _load_pta():
    spec = importlib.util.spec_from_file_location("pta_auto", ROOT / "examples" / "pta-auto.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            b = pw.chromium.launch(channel="msedge", headless=True)
        except Exception as exc:      # pragma: no cover
            pytest.skip(f"启动 Edge 失败：{exc}")
        yield b
        b.close()


def _open(browser, tmp_path):
    path = tmp_path / "page.html"
    path.write_text(PAGE, encoding="utf-8")
    page = browser.new_page()
    page.goto(path.as_uri())
    return page


def _state(page) -> dict:
    return page.evaluate("""() => ({
      radio: Array.from(document.querySelectorAll('input[type=radio]'))
                  .map(r => r.checked),
      check: Array.from(document.querySelectorAll('input[type=checkbox]'))
                  .map(r => r.checked),
    })""")


def test_multi_choice_checks_all_letters_and_clears_wrong(browser, tmp_path) -> None:
    pta = _load_pta()
    page = _open(browser, tmp_path)
    out = page.evaluate(pta.FILL_JS, {"dry": False, "items": [
        {"label": "1-1", "index": 1},
        {"label": "1-2", "texts": ["A", "C"]},
    ]})
    assert not out["missed"], out["missed"]
    state = _state(page)
    assert state["radio"] == [False, True, False], state
    # A 本来就勾着（保持），B 是预置的错误勾选（必须取消），C 新勾上，D 不勾
    assert state["check"] == [True, False, True, False], state
    page.close()


def test_multi_choice_accepts_concatenated_letters(browser, tmp_path) -> None:
    """"AC" 这种连写也要认（题库里两种写法都见过）。"""
    pta = _load_pta()
    page = _open(browser, tmp_path)
    out = page.evaluate(pta.FILL_JS, {"dry": False, "items": [
        {"label": "1-2", "texts": ["AC"]},
    ]})
    assert not out["missed"], out["missed"]
    assert _state(page)["check"] == [True, False, True, False]
    page.close()


def test_multi_choice_dry_run_touches_nothing(browser, tmp_path) -> None:
    pta = _load_pta()
    page = _open(browser, tmp_path)
    out = page.evaluate(pta.FILL_JS, {"dry": True, "items": [
        {"label": "1-2", "texts": ["A", "C"]},
    ]})
    assert out["done"] and out["done"][0]["multi"], out
    assert _state(page)["check"] == [True, False, False, False], "演练模式不该动页面"
    page.close()


def test_single_choice_still_works(browser, tmp_path) -> None:
    pta = _load_pta()
    page = _open(browser, tmp_path)
    out = page.evaluate(pta.FILL_JS, {"dry": False, "items": [
        {"label": "1-1", "text": "B. 7"},
    ]})
    assert not out["missed"], out["missed"]
    assert _state(page)["radio"] == [False, True, False]
    page.close()
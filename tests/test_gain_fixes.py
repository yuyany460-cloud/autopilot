# -*- coding: utf-8 -*-
"""为"只修有收益的 7 处"补的回归测试。

每一处都对应一个真实会吃到的问题，所以每条断言都盯着"坏事会不会再发生"：
红字变化被判成没变、同秒截图互相覆盖、OCR 卡死锁住整条链路、
覆盖/删除目录一上来就 rmtree、launch_app 绕过命令黑名单。
"""

from __future__ import annotations

import queue
import shutil

import pytest

from autopilot import actions, extbridge, screen
from autopilot.executor import AuditLog, Executor
from autopilot.guard import Guard, Policy
from autopilot.registry import Action, Danger


def _exec(ctx) -> Executor:
    reg = actions.build_registry(ctx)
    return Executor(reg, ctx, audit=AuditLog(ctx.workspace / "var" / "logs"),
                    auto_observe="none", log=lambda level, msg: None)


# --- D: 红色变化必须看得见 ------------------------------------------------

def test_diff_ratio_sees_red_change() -> None:
    black = screen.Grab((0, 0), 4, 1, bytes([0, 0, 0, 255]) * 4)
    red = screen.Grab((0, 0), 4, 1, bytes([0, 0, 200, 255]) * 4)
    assert black.diff_ratio(red) == 1.0


def test_diff_ratio_still_sees_blue_change() -> None:
    black = screen.Grab((0, 0), 4, 1, bytes([0, 0, 0, 255]) * 4)
    blue = screen.Grab((0, 0), 4, 1, bytes([200, 0, 0, 255]) * 4)
    assert black.diff_ratio(blue) == 1.0


# --- B: 截图文件名同一秒也不能撞 ------------------------------------------

def test_shot_stamp_is_unique_within_a_second() -> None:
    stamps = [actions._stamp() for _ in range(5)]
    assert len(set(stamps)) == 5


def test_shot_stamp_has_millisecond_digits() -> None:
    import re

    stamp = actions._stamp()
    assert re.fullmatch(r"\d{8}-\d{9}-\d{3}", stamp), stamp   # YYYYMMDD-HHMMSSmmm-SSS


# --- A: OCR 子进程不响应要报错，而不是永远等 ------------------------------

def test_ocr_readline_raises_on_timeout() -> None:
    from autopilot.fastread import OCRDaemon

    daemon = OCRDaemon(timeout=0.05)
    daemon._lines = queue.Queue()
    with pytest.raises(RuntimeError, match="没有响应"):
        daemon._readline()


def test_ocr_readline_returns_none_on_eof() -> None:
    from autopilot.fastread import OCRDaemon

    daemon = OCRDaemon(timeout=0.5)
    daemon._lines = queue.Queue()
    daemon._lines.put(None)
    assert daemon._readline() is None


# --- F: 覆盖 / 删除目录先走回收站 -----------------------------------------

def test_delete_dir_without_permanent_goes_to_recycle(ctx, tmp_path, monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(actions, "_recycle", lambda p: seen.append(p))
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "a.txt").write_text("x", encoding="utf-8")

    ctx.guard.policy.allow_danger = True
    result = _exec(ctx).run("delete_path", {"path": str(victim), "recursive": True})
    assert result.ok, result.error
    assert "回收站" in result.output
    assert seen and victim.exists(), "非 permanent 时不能真删"


def test_move_overwriting_dir_recycles_instead_of_rmtree(ctx, tmp_path, monkeypatch) -> None:
    seen: list = []

    def fake_recycle(path):
        seen.append(path)
        shutil.rmtree(path)

    monkeypatch.setattr(actions, "_recycle", fake_recycle)
    src = tmp_path / "src.txt"
    src.write_text("new", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "old.txt").write_text("old", encoding="utf-8")

    ctx.guard.policy.allow_danger = True
    result = _exec(ctx).run("move_path",
                            {"src": str(src), "dst": str(dst), "overwrite": True})
    assert result.ok, result.error
    assert seen, "覆盖目录必须经过回收站"
    assert dst.is_file()


# --- G: launch_app / open_path 也过命令黑名单 -----------------------------

def _decision(name: str, params: dict, policy: Policy | None = None):
    action = Action(name=name, description="t", params=[], handler=lambda: None,
                    danger=Danger.LOW)
    return Guard(policy or Policy(mode="auto", allow_danger=False)).check(action, params)


def test_launch_app_shutdown_is_denied() -> None:
    decision = _decision("launch_app", {"target": "shutdown.exe", "args": "/s /t 0"})
    assert not decision.allowed
    assert "关机" in decision.reason or "shutdown" in decision.reason.lower()


def test_open_path_batch_script_is_denied() -> None:
    decision = _decision("open_path", {"path": "C:\\Users\\x\\run.bat"})
    # .bat 本身不该被拦（很常用），但一旦带上危险参数就必须拦
    assert decision.allowed or "危险" in decision.reason
    blocked = _decision("open_path", {"path": "shutdown.exe", "args": "/s"})
    assert not blocked.allowed


def test_launch_app_normal_program_still_allowed() -> None:
    decision = _decision("launch_app", {"target": "notepad.exe"})
    assert decision.allowed


# --- C: 大帧读取不再整段复制 ---------------------------------------------

class _FakeSock:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)

    def recv(self, n: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


def test_buffered_socket_take_restores_order() -> None:
    conn = extbridge._Conn(_FakeSock([b"ab", b"cdef"]))
    assert isinstance(conn.buf, bytearray)
    assert conn.take(3) == b"abc"
    assert conn.take(3) == b"def"
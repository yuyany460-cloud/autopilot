"""历史位图释放与关窗白名单的行为约束（都只用假对象，不碰真浏览器/真窗口）。"""

from __future__ import annotations

import types

from autopilot import executor, windows


def _result_with_image(size: int = 1024) -> types.SimpleNamespace:
    snap = types.SimpleNamespace(image=types.SimpleNamespace(bgra=bytearray(size)))
    return types.SimpleNamespace(snapshot=snap)


def test_history_drops_old_snapshot_images() -> None:
    holder = types.SimpleNamespace(history=[_result_with_image() for _ in range(10)])
    executor.Executor._retain_history(holder)
    images = [bool(r.snapshot.image is not None) for r in holder.history]
    assert images[-executor.KEEP_SNAPSHOT_IMAGES:] == [True] * executor.KEEP_SNAPSHOT_IMAGES
    assert not any(images[: -executor.KEEP_SNAPSHOT_IMAGES])


def test_history_is_capped() -> None:
    total = executor.HISTORY_LIMIT + 37
    holder = types.SimpleNamespace(history=[_result_with_image() for _ in range(total)])
    executor.Executor._retain_history(holder)
    assert len(holder.history) == executor.HISTORY_LIMIT


def test_retain_history_tolerates_result_without_snapshot() -> None:
    holder = types.SimpleNamespace(history=[types.SimpleNamespace(snapshot=None)] * 5)
    executor.Executor._retain_history(holder)
    assert len(holder.history) == 5


def test_close_window_refuses_shell_processes(monkeypatch) -> None:
    killed: list[int] = []
    monkeypatch.setattr(windows, "kill_process", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(windows.winapi, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(windows.winapi, "process_name", lambda pid: "explorer.exe")

    assert windows.close_window(1, force=True, wait=0.05) is False
    assert killed == []


def test_close_window_escalates_only_for_normal_apps(monkeypatch) -> None:
    killed: list[int] = []
    monkeypatch.setattr(windows, "kill_process", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(windows.winapi, "get_window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(windows.winapi, "process_name", lambda pid: "notepad.exe")
    # 假装进程一直活着，逼它走到 TerminateProcess 那一步
    monkeypatch.setattr(windows, "_pid_alive", lambda pid: True)

    assert windows.close_window(1, force=True, wait=0.05) is True
    assert killed == [4242]
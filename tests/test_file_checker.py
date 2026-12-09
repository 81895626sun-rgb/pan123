"""file_checker 0 字节判定 + 防抖无进度兜底测试。

Bug B1: file_checker.py:48 原条件 `size == size and size > 0` 使合法空文件
永远返回 GROWING → 防抖无限回炉、永不上传。
修复 A: 0 字节文件改用 mtime 静默时长判定就绪（empty_idle_seconds）。
修复 B: 防抖回炉连续 DEBOUNCE_STALL_LIMIT 次采样无增长 → 报错丢弃，不再无限循环。
零网络依赖。
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

import tempfile
import threading
import time
from pathlib import Path

import pytest

from file_checker import FileGrowthChecker, FileState


# ══════════════════════════════════════════════════════════════════════════════
# 修复 A: 0 字节文件 mtime 静默判定
# ══════════════════════════════════════════════════════════════════════════════

def test_zero_byte_fresh_mtime_is_growing():
    """刚创建的 0 字节文件（mtime 新鲜）应判 GROWING，防止写入方还没动手就放行。"""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "empty.txt"
        p.write_bytes(b"")
        state, size = FileGrowthChecker.check_growth(str(p))
        assert state == FileState.GROWING, "mtime 新鲜的 0 字节文件应继续等待"
        assert size == 0


def test_zero_byte_idle_file_is_ready():
    """0 字节文件 mtime 静默超过 empty_idle_seconds 应判 READY（原 bug：永远 GROWING）。"""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "empty.txt"
        p.write_bytes(b"")
        idle = FileGrowthChecker.empty_idle_seconds + 5
        os.utime(p, (time.time() - idle, time.time() - idle))
        state, size = FileGrowthChecker.check_growth(str(p))
        assert state == FileState.READY, "静默的合法空文件应就绪（原条件永远 GROWING）"
        assert size == 0


def test_nonempty_stable_file_ready():
    """非空稳定文件仍判 READY（回归：原有行为不变）。"""
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "full.bin"
        p.write_bytes(b"x" * 4096)
        state, size = FileGrowthChecker.check_growth(str(p))
        assert state == FileState.READY
        assert size == 4096


def test_growing_file_is_growing(monkeypatch):
    """采样间隔内文件增长 → GROWING（回归：大小变化优先于 mtime 规则）。"""
    monkeypatch.setattr(FileGrowthChecker, "sample_interval", 0.8)
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "copy.bin"
        p.write_bytes(b"x" * 100)
        # 采样 sleep 期间追加内容，制造 size_before != size_after
        timer = threading.Timer(0.3, lambda: p.open("ab").write(b"y" * 100))
        timer.start()
        try:
            state, size = FileGrowthChecker.check_growth(str(p))
        finally:
            timer.join()
        assert state == FileState.GROWING
        assert size == 200


def test_missing_file_is_not_found():
    state, _ = FileGrowthChecker.check_growth("/nonexistent/definitely_missing.bin")
    assert state == FileState.NOT_FOUND


# ══════════════════════════════════════════════════════════════════════════════
# 修复 B: 防抖无进度兜底（不再无限回炉）
# ══════════════════════════════════════════════════════════════════════════════

class _StubChecker:
    """恒返回 GROWING、大小不变的 check_growth 替身，模拟被锁文件（OSError 恒 0）。"""
    @staticmethod
    def check_growth(filepath):
        return (FileState.GROWING, 0)


def test_debounce_stall_drops_stuck_path(monkeypatch):
    """修复 B：连续无增长达到上限后，路径被报错丢弃，不再无限回炉。"""
    import monitor as monitor_mod

    monkeypatch.setattr(monitor_mod, "FileGrowthChecker", _StubChecker)
    monkeypatch.setattr(monitor_mod, "DEBOUNCE_STALL_LIMIT", 3)

    m = monitor_mod.SimpleFileMonitor(path="/tmp", providers={}, config=None)
    stuck = os.path.join(tempfile.gettempdir(), "stuck_locked.bin")
    m.pending_tasks.add(stuck)
    m.pending_queue.put(stuck)  # unfinished_tasks = 1

    t = threading.Thread(
        target=monitor_mod.debounce_worker_thread, args=(m,), daemon=True
    )
    t.start()

    deadline = time.time() + 10
    while time.time() < deadline and stuck in m.pending_tasks:
        time.sleep(0.1)

    assert stuck not in m.pending_tasks, "达上限后应从 pending_tasks 丢弃"
    assert stuck not in m.debounce_stall, "丢弃时应清理 stall 计数"
    assert m.priority_queue.empty(), "无法收敛的路径不应进入优先级队列"
    assert m.pending_queue.unfinished_tasks == 0, "task_done 应配对，不泄漏计数"


def test_debounce_ready_path_dispatches_and_cleans(monkeypatch):
    """修复 A 集成：静默 0 字节文件经真实 check_growth 判 READY，
    进入优先级队列，且 stall 计数被清理。"""
    import monitor as monitor_mod

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "empty_ok.txt"
        p.write_bytes(b"")
        idle = FileGrowthChecker.empty_idle_seconds + 5
        os.utime(p, (time.time() - idle, time.time() - idle))

        m = monitor_mod.SimpleFileMonitor(path=tmp, providers={}, config=None)
        m.pending_tasks.add(str(p))
        m.pending_queue.put(str(p))

        t = threading.Thread(
            target=monitor_mod.debounce_worker_thread, args=(m,), daemon=True
        )
        t.start()

        deadline = time.time() + 15
        while time.time() < deadline and m.priority_queue.empty():
            time.sleep(0.1)

        assert not m.priority_queue.empty(), "静默空文件应进入优先级队列"
        item = m.priority_queue.get()
        assert item.filepath == str(p)
        assert str(p) not in m.pending_tasks, "READY 后应移出防抖集合"
        assert str(p) not in m.debounce_stall, "READY 后应清理 stall 计数"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

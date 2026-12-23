from __future__ import annotations

import os
from datetime import datetime, timedelta

from src.failure_guard import FailureGuard, account_guard_key


def test_failure_guard_opens_circuit_after_threshold_and_rate_limits(tmp_path):
    guard_path = tmp_path / "guard.json"
    cookie_path = tmp_path / "xianyu_state.json"
    cookie_path.write_text("{}", encoding="utf-8")

    guard = FailureGuard(
        path=str(guard_path),
        threshold=3,
        pause_seconds=3 * 24 * 60 * 60,
        tz_name="Asia/Shanghai",
    )

    base = datetime(2026, 3, 4, 12, 0, 0)

    r1 = guard.record_failure("task-a", "err-1", cookie_path=str(cookie_path), now=base)
    assert r1["should_notify"] is False
    assert r1["opened_circuit"] is False

    r2 = guard.record_failure("task-a", "err-2", cookie_path=str(cookie_path), now=base)
    assert r2["should_notify"] is False
    assert r2["opened_circuit"] is False

    r3 = guard.record_failure("task-a", "err-3", cookie_path=str(cookie_path), now=base)
    assert r3["should_notify"] is True
    assert r3["opened_circuit"] is True
    assert r3["paused_until"] is not None

    d0 = guard.should_skip_start("task-a", cookie_path=str(cookie_path), now=base)
    assert d0.skip is True
    assert d0.should_notify is False

    next_day = base + timedelta(days=1, minutes=1)
    d1 = guard.should_skip_start("task-a", cookie_path=str(cookie_path), now=next_day)
    assert d1.skip is True
    assert d1.should_notify is True

    d1b = guard.should_skip_start("task-a", cookie_path=str(cookie_path), now=next_day)
    assert d1b.skip is True
    assert d1b.should_notify is False


def test_failure_guard_auto_recovers_on_cookie_change(tmp_path):
    guard_path = tmp_path / "guard.json"
    cookie_path = tmp_path / "xianyu_state.json"
    cookie_path.write_text("{}", encoding="utf-8")

    guard = FailureGuard(
        path=str(guard_path),
        threshold=2,
        pause_seconds=3 * 24 * 60 * 60,
        tz_name="Asia/Shanghai",
    )

    base = datetime(2026, 3, 4, 12, 0, 0)

    guard.record_failure("task-a", "err-1", cookie_path=str(cookie_path), now=base)
    guard.record_failure("task-a", "err-2", cookie_path=str(cookie_path), now=base)

    paused = guard.should_skip_start("task-a", cookie_path=str(cookie_path), now=base)
    assert paused.skip is True

    cookie_path.write_text('{"updated": true}', encoding="utf-8")
    os.utime(cookie_path, (cookie_path.stat().st_atime + 2, cookie_path.stat().st_mtime + 2))

    recovered = guard.should_skip_start(
        "task-a",
        cookie_path=str(cookie_path),
        now=base + timedelta(minutes=1),
    )
    assert recovered.skip is False


def test_failure_guard_risk_control_pauses_immediately_across_same_account_and_recovers(tmp_path):
    guard_path = tmp_path / "guard.json"
    acc1 = tmp_path / "yaoyao.json"
    acc2 = tmp_path / "account_2.json"
    acc1.write_text('{"cookies": []}', encoding="utf-8")
    acc2.write_text('{"cookies": []}', encoding="utf-8")

    assert account_guard_key(str(acc1)) == "account:yaoyao.json"
    assert account_guard_key("") is None

    guard = FailureGuard(
        path=str(guard_path),
        threshold=3,
        pause_seconds=24 * 60 * 60,
        tz_name="Asia/Shanghai",
    )
    base = datetime(2026, 12, 23, 21, 0, 0)

    # 1. 任务 A 撞风控 1 次即熔断，无需累计到 3 次
    res = guard.record_failure(
        "task-a",
        "FAIL_SYS_USER_VALIDATE",
        cookie_path=str(acc1),
        is_risk_control=True,
        now=base,
    )
    assert res["opened_circuit"] is True
    assert res["should_notify"] is True
    assert res["paused_until"] is not None

    # 2. 任务 A 被跳过
    d_a = guard.should_skip_start("task-a", cookie_path=str(acc1), now=base + timedelta(minutes=5))
    assert d_a.skip is True

    # 3. 同账号下的任务 B 也被联动跳过，防止继续撞风控
    d_b = guard.should_skip_start("task-b", cookie_path=str(acc1), now=base + timedelta(minutes=5))
    assert d_b.skip is True
    assert "同账号触发风控" in d_b.reason

    # 4. 使用另一个账号 acc2 的任务 C 不受影响
    d_c = guard.should_skip_start("task-c", cookie_path=str(acc2), now=base + timedelta(minutes=5))
    assert d_c.skip is False

    # 5. 更新 acc1 登录态文件后，任务 A 与任务 B 均自动恢复
    acc1.write_text('{"cookies": [{"name": "fresh"}]}', encoding="utf-8")
    os.utime(acc1, (acc1.stat().st_atime + 2, acc1.stat().st_mtime + 2))

    rec_b = guard.should_skip_start("task-b", cookie_path=str(acc1), now=base + timedelta(minutes=10))
    assert rec_b.skip is False
    rec_a = guard.should_skip_start("task-a", cookie_path=str(acc1), now=base + timedelta(minutes=10))
    assert rec_a.skip is False

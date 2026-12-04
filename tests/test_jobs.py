import threading
from datetime import UTC, datetime, timedelta

import pytest

from icloud_photo_vault.db import utcnow
from icloud_photo_vault.jobs import CYCLE_RETRY, Jobs, Scheduler, Task, next_cycle_at
from icloud_photo_vault.source import FakeBackend


@pytest.fixture
def jobs(cfg, db):
    jobs = Jobs(db, cfg, FakeBackend(cfg.state_dir))
    yield jobs
    jobs.wait(10)


class Gate:
    """可以卡住的任务，记录开始顺序。"""

    def __init__(self):
        self.started: list[str] = []
        self.events: dict[str, threading.Event] = {}

    def task(self, label: str):
        self.events[label] = threading.Event()

        def run(_task):
            self.started.append(label)
            self.events[label].wait(10)
            return label

        return run

    def release(self, label: str) -> None:
        self.events[label].set()


def states(jobs):
    running, queued, _ = jobs.snapshot()
    return [t.name for t in running], [t.name for t in queued]


def wait_until(predicate):
    for _ in range(500):
        if predicate():
            return
        threading.Event().wait(0.01)
    raise AssertionError("等待超时")


def test_heavy_tasks_run_one_at_a_time_in_order(jobs):
    gate = Gate()
    assert jobs.submit("A", gate.task("A"), accounts=frozenset({1})).outcome == "started"
    sub = jobs.submit("B", gate.task("B"), accounts=frozenset({2}))
    assert (sub.outcome, sub.position) == ("queued", 1)
    assert jobs.submit("C", gate.task("C")).position == 2
    assert states(jobs) == (["A"], ["B", "C"])
    gate.release("A")
    wait_until(lambda: gate.started == ["A", "B"])
    gate.release("B")
    gate.release("C")
    assert jobs.wait(10)
    assert gate.started == ["A", "B", "C"]
    assert [t.name for t in jobs.history] == ["C", "B", "A"]


def test_light_task_runs_beside_other_account(jobs):
    gate = Gate()
    jobs.submit("sync 1", gate.task("sync 1"), accounts=frozenset({1}))
    sub = jobs.submit("delete 2", gate.task("delete 2"), accounts=frozenset({2}), heavy=False)
    assert sub.outcome == "started"
    # 同一个账号的轻任务要等
    assert jobs.submit("delete 1", gate.task("delete 1"), accounts=frozenset({1}), heavy=False).outcome == "queued"
    # 用到所有账号的任务和谁都冲突
    assert jobs.submit("rename", lambda t: "", accounts=None, heavy=False, queue=False).outcome == "busy"
    gate.release("delete 2")
    wait_until(lambda: states(jobs) == (["sync 1"], ["delete 1"]))
    gate.release("sync 1")
    wait_until(lambda: "delete 1" in gate.started)
    gate.release("delete 1")
    assert jobs.wait(10)


def test_later_task_does_not_overtake_conflicting_queued_task(jobs):
    gate = Gate()
    jobs.submit("sync 1", gate.task("sync 1"), accounts=frozenset({1}))
    jobs.submit("sync 2", gate.task("sync 2"), accounts=frozenset({2}))
    # 账号 2 现在没有任务在运行，但排在前面的同步 2 会用到它
    assert jobs.submit("delete 2", gate.task("delete 2"), accounts=frozenset({2}), heavy=False).outcome == "queued"
    # 和前面的任务都不冲突的轻任务马上运行
    assert jobs.submit("delete 3", gate.task("delete 3"), accounts=frozenset({3}), heavy=False).outcome == "started"
    # 不能排队的任务遇到排队中的冲突也拒绝
    assert jobs.submit("rename 2", lambda t: "", accounts=frozenset({2}), heavy=False, queue=False).outcome == "busy"
    for label in ("delete 3", "sync 1"):
        gate.release(label)
    wait_until(lambda: "sync 2" in gate.started)
    assert "delete 2" not in gate.started
    gate.release("sync 2")
    gate.release("delete 2")
    assert jobs.wait(10)
    assert gate.started.index("delete 2") > gate.started.index("sync 2")


def test_same_key_is_not_added_twice(jobs):
    gate = Gate()
    first = jobs.submit("cycle", gate.task("cycle"), key="cycle")
    again = jobs.submit("cycle", gate.task("again"), key="cycle")
    assert again.outcome == "duplicate" and again.task is first.task
    gate.release("cycle")
    assert jobs.wait(10)
    # 结束后可以再次提交
    assert jobs.submit("cycle", lambda t: "", key="cycle").outcome == "started"


def test_cancel_queued_task_unblocks_the_next(jobs):
    gate = Gate()
    jobs.submit("sync 1", gate.task("sync 1"), accounts=frozenset({1}))
    blocker = jobs.submit("sync 2", gate.task("sync 2"), accounts=frozenset({2})).task
    jobs.submit("delete 2", gate.task("delete 2"), accounts=frozenset({2}), heavy=False)
    running = jobs.snapshot()[0][0]
    assert jobs.cancel(running.id) is None
    cancelled = jobs.cancel(blocker.id)
    assert cancelled.state == "cancelled" and cancelled.finished.is_set()
    # 挡在前面的任务取消后，删除马上开始
    wait_until(lambda: "delete 2" in gate.started)
    for label in ("sync 1", "delete 2"):
        gate.release(label)
    assert jobs.wait(10)
    assert "sync 2" not in gate.started
    assert jobs.finished_count == 3


def test_failed_task_is_recorded_and_queue_continues(jobs):
    jobs.submit("bad", lambda t: 1 / 0)
    jobs.submit("good", lambda t: "fine")
    assert jobs.wait(10)
    good, bad = jobs.history
    assert (bad.state, bad.ok) == ("failed", False) and "division by zero" in bad.summary
    assert (good.state, good.summary) == ("done", "fine")


def test_full_sync_due_after_thirty_days():
    now = datetime(2026, 11, 20, tzinfo=UTC)
    assert Jobs.full_sync_due({"full_sync_at": None}, now)
    assert not Jobs.full_sync_due({"full_sync_at": (now - timedelta(days=29)).isoformat()}, now)
    assert Jobs.full_sync_due({"full_sync_at": (now - timedelta(days=30)).isoformat()}, now)


class BrokenBackend(FakeBackend):
    """打开账号 1 时抛出意料之外的异常，例如 pyicloud_ipd 在会话过期时的 KeyError。"""

    def open_source(self, account_id, domain, apple_id):
        if account_id == 1:
            raise KeyError("dsInfo")
        return super().open_source(account_id, domain, apple_id)


def test_sync_skips_account_that_fails_to_open(cfg, db):
    backend = BrokenBackend(cfg.state_dir, count=3)
    with db.connect() as conn:
        for name in ("a", "b"):
            conn.execute(
                "INSERT INTO accounts (name, apple_id, domain, auth_state, created_at) VALUES (?, ?, 'cn', 'ok', ?)",
                (name, f"{name}@example.com", utcnow()),
            )
    backend.library(2, "b@example.com").logged_in = True
    jobs = Jobs(db, cfg, backend)

    lines, sources = jobs.sync(Task(1, "同步", lambda t: "", None, None, True, utcnow()))

    assert lines[0] == "a：连接 iCloud 失败，已跳过：KeyError('dsInfo')"
    assert lines[1].startswith("b：全量同步，检查 3 张") and list(sources) == [2]
    with db.connect() as conn:
        errors = dict(conn.execute("SELECT name, last_sync_error FROM accounts").fetchall())
    assert errors == {"a": "连接 iCloud 失败：KeyError('dsInfo')", "b": None}


def test_failed_cycle_retries_after_an_hour(jobs, db, monkeypatch):
    now = datetime.now(UTC)
    db.set_setting("last_cycle_at", (now - timedelta(days=2)).isoformat(timespec="seconds"))
    scheduler = Scheduler(jobs)
    assert scheduler.due(now)

    monkeypatch.setattr(jobs, "archive", lambda progress: 1 / 0)
    jobs.submit_cycle("定时运行")
    assert jobs.wait(10)
    assert jobs.history[0].state == "failed"

    failed_at = datetime.fromisoformat(db.get_setting("cycle_failed_at"))
    assert next_cycle_at(db) == failed_at + CYCLE_RETRY
    assert not scheduler.due(failed_at + CYCLE_RETRY - timedelta(minutes=1))
    assert scheduler.due(failed_at + CYCLE_RETRY)

    # 成功一轮之后恢复按间隔运行
    monkeypatch.undo()
    jobs.submit_cycle("定时运行")
    assert jobs.wait(10)
    last = datetime.fromisoformat(db.get_setting("last_cycle_at"))
    assert next_cycle_at(db) == last + timedelta(hours=db.get_int("sync_interval_hours"))


def test_retry_never_comes_before_the_regular_interval(db):
    now = datetime(2026, 12, 4, 8, 0, tzinfo=UTC)
    assert next_cycle_at(db) is None
    db.set_setting("cycle_failed_at", now.isoformat())
    assert next_cycle_at(db) == now + CYCLE_RETRY
    # 上一轮成功后不久，手动运行失败了，下一轮还是按间隔
    db.set_setting("last_cycle_at", (now - timedelta(minutes=5)).isoformat())
    assert next_cycle_at(db) == now - timedelta(minutes=5) + timedelta(hours=24)

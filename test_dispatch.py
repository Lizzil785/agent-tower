#!/usr/bin/env python3
"""塔台 v0.4 自测：dispatch / run-queue / adapters.py。

运行：python test_dispatch.py
- 所有塔台数据写在系统临时目录，不污染真实 data/。
- 不联网、不读取/输出任何 API key、不真实调用任何 agent。
- tower 层用 mock 替换 adapters.dispatch；adapter 层用 mock 替换 subprocess.run
  与 shutil.which，测试过程中不会启动真实子进程。

覆盖任务书自测 8 项 + 高价值边界：
  1. dispatch 成功：todo→doing→awaiting_decision、认领/lease、history、会议室前 500 字符、验收门
  2. dispatch 失败：回 todo、reclaim_count 不变、失败原因、通知
  3. run-queue：gate 跳过、created 排序、--max、串行、失败不重复派
  4. done/blocked/awaiting_decision 不可派，doing 可重派，未知任务报错
  5. 超时：adapter 层 TimeoutExpired → error=timeout；tower 层回 todo
  6. workdir 路径穿越/非法路径拒绝，且不启动子进程
  7. 工具不可用/--help 失败 → ok=False 说明原因，不崩
  8. shell 注入：列表传参、brief 单独元素、shell=False、不执行真实命令
  另含：Vibe 前导 "-" brief 的选项注入防护、尾截断 2000、opencode 默认 plus / ecnu-max、自动 heartbeat、租约语义、
        Codex MSIX 动态定位、参数校验、适配器异常兜底。
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import tempfile
import threading
import time
import traceback
from datetime import timedelta
from pathlib import Path
from unittest import mock

import adapters
import tower

TESTS = []


def case(fn):
    TESTS.append(fn)
    return fn


def short(value, limit=500):
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "...<已截断>"


def expect(condition, label, expected, actual):
    if not condition:
        raise AssertionError(f"{label}：期望 {short(expected)}，实际 {short(actual)}")


def expect_equal(actual, expected, label):
    expect(actual == expected, label, expected, actual)


def expect_in(needle, haystack, label):
    expect(needle in haystack, label, f"包含 {needle!r}", haystack)


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            tower.main(list(argv))
        except SystemExit as exc:
            if isinstance(exc.code, str):
                code = 1
                err.write(str(exc.code) + "\n")
            else:
                code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


class Sandbox:
    """把塔台所有读写路径切到临时目录，并禁止真实子进程（防止测试误调外部工具）。"""

    FIELDS = ("DATA", "MESSAGES", "TASKS", "NEWS", "NEWS_ERRORS", "BOARD")

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tower-v04-test-")
        self.saved = {name: getattr(tower, name) for name in self.FIELDS}
        root = Path(self.tmp.name)
        data = root / "data"
        tower.DATA = data
        tower.MESSAGES = data / "messages.jsonl"
        tower.TASKS = data / "tasks.json"
        tower.NEWS = data / "news.jsonl"
        tower.NEWS_ERRORS = data / "news_errors.jsonl"
        tower.BOARD = root / "board.html"
        tower.ensure()
        # 兜底：tower 测试只允许 mock 的 adapters.dispatch，绝不允许真正启动子进程。
        self.run_guard = mock.patch.object(
            subprocess,
            "run",
            side_effect=AssertionError("塔台测试不应启动真实子进程；请 mock adapters.dispatch"),
        )
        self.run_guard.start()
        return self

    def __exit__(self, *_exc):
        self.run_guard.stop()
        for name, value in self.saved.items():
            setattr(tower, name, value)
        self.tmp.cleanup()


def add_task(title="测试任务", owner="codex", brief="验证 dispatch 行为", gate=""):
    argv = ["task-add", title, "--owner", owner, "--brief", brief]
    if gate:
        argv += ["--gate", gate]
    code, out, err = run_cli(*argv)
    expect_equal(code, 0, f"创建任务 {title!r} 的退出码")
    return tower.load_tasks()[-1]["id"]


def write_tasks(entries):
    """直接写 tasks.json，便于精确控制 created 顺序与 gate。

    entries: (id, title, owner, brief, gate, created, status) 的列表。
    """
    tasks = []
    for task_id, title, owner, brief, gate, created, status in entries:
        tasks.append({
            "id": task_id,
            "title": title,
            "owner": owner,
            "brief": brief,
            "gate": gate,
            "status": status,
            "claimed_by": "",
            "claimed_at": "",
            "lease_expires_at": "",
            "reclaim_count": 0,
            "created": created,
            "updated": created,
            "history": [{"time": created, "by": "amani", "note": "任务创建"}],
        })
    tower.TASKS.write_text(json.dumps(tasks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def get_task(task_id):
    for task in tower.load_tasks():
        if task["id"] == task_id:
            return task
    raise AssertionError(f"找不到任务 {task_id}")


def messages():
    return tower.load_messages()


def adapter_result(*, ok, seat="codex", exit_code=0, stdout_tail="", stderr_tail="", duration_s=1.0, error=""):
    return {
        "ok": ok,
        "seat": seat,
        "exit_code": exit_code,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "duration_s": duration_s,
        "error": error,
    }


def lease_from_note(note):
    match = re.search(r"lease 至 (\S+)", str(note))
    if not match:
        raise AssertionError(f"history 记录里没有 lease 至 时间：{note!r}")
    return match.group(1)


# ---------------------------------------------------------------------------
# 一、tower 层：dispatch / run-queue（mock adapters.dispatch）
# ---------------------------------------------------------------------------

@case
def test_dispatch_success_claim_result_and_acceptance_gate():
    """任务书 8.1：todo→doing→awaiting_decision；认领/lease/history/会议室/验收门。"""
    with Sandbox():
        brief = "补全 README 安装小节，允许使用 ecnu-max"
        task_id = add_task("补全 README", owner="opencode", brief=brief)
        before = get_task(task_id)
        stdout_text = "开头" + "甲" * 600 + "TAILMARKER" + "乙" * 100
        result = adapter_result(
            ok=True, seat="opencode", exit_code=0,
            stdout_tail=stdout_text, stderr_tail="无错误", duration_s=2.5,
        )
        calls = []
        inflight = {}

        def fake_dispatch(seat, brief_arg, workdir, timeout_s):
            calls.append((seat, brief_arg, workdir, timeout_s))
            inflight.update(get_task(task_id))
            return result

        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch) as fake:
            code, out, err = run_cli("dispatch", task_id, "--timeout", "45")

        expect_equal(code, 0, "dispatch 成功退出码")
        expect_in("awaiting_decision", out, "dispatch 成功应打印转入 awaiting_decision")
        expect_in("Amani", out, "dispatch 成功应提示等待 Amani 验收")
        expect_equal(fake.call_count, 1, "dispatch 应恰好调用一次 adapters.dispatch")
        expect_equal(calls[0][:2], ("opencode", brief), "adapter 收到的施工席与 brief")
        expect_equal(calls[0][3], 45, "adapter 收到的 timeout_s")
        expect_equal(Path(calls[0][2]).resolve(), tower.ROOT.resolve(), "adapter 收到的 workdir 应为塔台目录")

        # 认领字段与租约：dispatch 期间必须是 doing + owner + timeout+5 分钟
        expect_equal(inflight["status"], "doing", "适配器执行期间任务状态应为 doing")
        expect_equal(inflight["claimed_by"], "opencode", "适配器执行期间 claimed_by 应为任务 owner")
        expect(inflight["claimed_at"] != "", "适配器执行期间应写入 claimed_at", "非空 ISO 时间", inflight["claimed_at"])
        inflight_lease = (
            tower.parse_time(inflight["lease_expires_at"]) - tower.parse_time(inflight["claimed_at"])
        ).total_seconds()
        expect_equal(inflight_lease, 45 + 300, "dispatch lease 时长应为 timeout 秒 + 5 分钟（45 秒 + 300 秒）")

        # 结束状态：等验收，不是 done；认领已清空
        task = get_task(task_id)
        expect_equal(task["status"], "awaiting_decision", "dispatch 成功后状态")
        expect(task["status"] != "done", "dispatch 不能直接把任务标 done", "非 done", task["status"])
        expect_equal(task["claimed_by"], "", "dispatch 结束后应清空 claimed_by")
        expect_equal(task["claimed_at"], "", "dispatch 结束后应清空 claimed_at")
        expect_equal(task["lease_expires_at"], "", "dispatch 结束后应清空 lease")
        expect_equal(task["reclaim_count"], 0, "成功 dispatch 不应改变 reclaim_count")

        # history：自动认领 + 成功摘要
        new_history = task["history"][len(before["history"]):]
        expect(
            any("自动认领" in entry["note"] for entry in new_history),
            "history 应记自动认领",
            "含 自动认领",
            new_history,
        )
        expect(
            any("dispatch 成功" in entry["note"] and "等待 Amani 验收" in entry["note"] for entry in new_history),
            "history 应记成功摘要并注明等待验收",
            "含 dispatch 成功 与 等待 Amani 验收",
            new_history,
        )

        # 会议室消息：type=status，含 stdout_tail 前 500 字符，且不泄露第 500 字符之后的内容
        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 1, "dispatch 成功应只发一条会议室通知")
        msg = new_messages[0]
        expect_equal(msg["from"], "tower", "成功通知发送者")
        expect_equal(msg["to"], "amani", "成功通知应给 Amani 验收")
        expect_equal(msg["type"], "status", "成功通知 type")
        expect_equal(msg["task_id"], task_id, "成功通知 task_id")
        expect_in(stdout_text[:500], msg["text"], "成功通知应包含 stdout_tail 前 500 字符")
        expect("TAILMARKER" not in msg["text"], "成功通知不应包含第 500 字符之后的内容", "不含 TAILMARKER", msg["text"][-200:])
        expect_in("验收", msg["text"], "成功通知应说明等待验收")


@case
def test_dispatch_failure_returns_todo_keeps_reclaim_count_and_notifies():
    """任务书 8.2：adapter ok=False → 回 todo；reclaim_count 不变；history/通知。"""
    with Sandbox():
        task_id = add_task("会失败的任务", owner="vibe", brief="跑一个会失败的任务")
        tasks = tower.load_tasks()
        target = next(t for t in tasks if t["id"] == task_id)
        target["reclaim_count"] = 2
        target["history"].append({"time": tower.now(), "by": "tower", "note": "预置历史：之前被回收过两次"})
        tower.save_tasks(tasks)
        before = get_task(task_id)
        error_text = "子进程退出码 3"
        result = adapter_result(
            ok=False, seat="vibe", exit_code=3, stdout_tail="部分输出",
            stderr_tail="权限被拒\n详情行", duration_s=1.25, error=error_text,
        )
        inflight = {}

        def fake_dispatch(seat, brief_arg, workdir, timeout_s):
            inflight.update(get_task(task_id))
            return result

        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch) as fake:
            code, out, err = run_cli("dispatch", task_id, "--timeout", "20")

        expect_equal(code, 0, "adapter 失败时 dispatch 命令正常结束（失败体现在任务状态与输出）")
        expect_equal(fake.call_count, 1, "失败也应只调用一次 adapter")
        expect_equal(inflight["status"], "doing", "执行期间仍应认领为 doing")
        expect_equal(inflight["claimed_by"], "vibe", "执行期间 claimed_by")

        task = get_task(task_id)
        expect_equal(task["status"], "todo", "dispatch 失败后任务回 todo")
        expect_equal(task["reclaim_count"], 2, "dispatch 失败不应增加 reclaim_count")
        expect_equal(task["claimed_by"], "", "失败后应清空 claimed_by")
        expect_equal(task["claimed_at"], "", "失败后应清空 claimed_at")
        expect_equal(task["lease_expires_at"], "", "失败后应清空 lease")

        new_history = task["history"][len(before["history"]):]
        expect(any("dispatch 失败" in e["note"] for e in new_history), "history 应记 dispatch 失败", "含 dispatch 失败", new_history)
        expect(any(error_text in e["note"] for e in new_history), "history 应包含失败原因", f"含 {error_text!r}", new_history)
        expect(any("权限被拒" in e["note"] for e in new_history), "history 应包含 stderr 输出摘要", "含 权限被拒", new_history)

        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 1, "dispatch 失败应发一条会议室通知")
        msg = new_messages[0]
        expect_equal(msg["from"], "tower", "失败通知发送者")
        expect_equal(msg["to"], "all", "失败通知接收者")
        expect_equal(msg["type"], "status", "失败通知 type")
        expect_equal(msg["task_id"], task_id, "失败通知 task_id")
        expect_in(error_text, msg["text"], "失败通知应包含失败原因")
        expect_in("退回 todo", msg["text"], "失败通知应说明退回 todo")
        expect_in("权限被拒", msg["text"], "失败通知应包含 stderr 摘要")
        expect_in("派活失败", out, "CLI 应打印派活失败")
        expect_in(error_text, out, "CLI 应打印失败原因")


@case
def test_dispatch_rejects_finished_or_gated_statuses_and_allows_doing():
    """任务书 8.4：done/blocked/awaiting_decision 报错退出且不派；doing 可重派。"""
    with Sandbox():
        for status in ("done", "blocked", "awaiting_decision"):
            task_id = add_task(f"状态 {status} 的任务", owner="codex", brief="不应被派活")
            code, out, err = run_cli("task-move", task_id, status, "--by", "amani")
            expect_equal(code, 0, f"准备 {status} 状态退出码")
            before_task = get_task(task_id)
            before_messages = len(messages())
            with mock.patch.object(adapters, "dispatch", side_effect=AssertionError("不可派活的状态不应调用 adapter")) as fake:
                code, out, err = run_cli("dispatch", task_id)
            expect(code != 0, f"{status} 任务 dispatch 应非 0 退出", "非 0", code)
            expect_in(status, err, f"{status} 的报错应包含当前状态")
            expect_in("todo", err, f"{status} 的报错应说明允许 todo/doing")
            expect_in("doing", err, f"{status} 的报错应说明允许 todo/doing")
            expect_equal(fake.called, False, f"{status} 任务不应调用 adapter")
            after = get_task(task_id)
            expect_equal(after["status"], status, f"{status} 状态不应被改动")
            expect_equal(after["history"], before_task["history"], f"{status} 任务 history 不应被改动")
            expect_equal(len(messages()), before_messages, f"{status} 任务不应新增会议室消息")

        # doing 也可被 dispatch 重派（先认领再调 adapter）
        task_id = add_task("doing 任务", owner="opencode", brief="重新派活")
        code, out, err = run_cli("task-move", task_id, "doing", "--by", "opencode")
        expect_equal(code, 0, "预置 doing 退出码")
        before_messages = len(messages())
        ok_result = adapter_result(ok=True, seat="opencode", exit_code=0, stdout_tail="ok", duration_s=0.1)
        with mock.patch.object(adapters, "dispatch", return_value=ok_result) as fake:
            code, out, err = run_cli("dispatch", task_id)
        expect_equal(code, 0, "doing 任务 dispatch 应成功")
        expect_equal(fake.call_count, 1, "doing 任务应调用 adapter")
        expect_equal(get_task(task_id)["status"], "awaiting_decision", "doing 任务派活成功后状态")
        expect_equal(len(messages()), before_messages + 1, "doing 任务派活成功应发一条通知")


@case
def test_dispatch_unknown_task_id_fails():
    with Sandbox():
        with mock.patch.object(adapters, "dispatch", side_effect=AssertionError("找不到任务不应调用 adapter")) as fake:
            code, out, err = run_cli("dispatch", "Tnotexist")
        expect(code != 0, "未知任务 dispatch 应非 0 退出", "非 0", code)
        expect_in("找不到任务", err, "未知任务的报错")
        expect_in("Tnotexist", err, "报错应带任务编号")
        expect_equal(fake.called, False, "未知任务不应调用 adapter")
        expect_equal(len(messages()), 0, "未知任务不应发消息")


@case
def test_dispatch_timeout_returns_todo():
    """任务书 8.5（tower 层）：adapter 返回 timeout → 任务回 todo；异常超时也不崩。"""
    with Sandbox():
        task_id = add_task("超时任务", owner="codex", brief="跑很久")
        before = get_task(task_id)
        timeout_result = adapter_result(
            ok=False, seat="codex", exit_code=None, stdout_tail="超时前的输出",
            stderr_tail="", duration_s=20.0, error="timeout",
        )
        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", return_value=timeout_result):
            code, out, err = run_cli("dispatch", task_id, "--timeout", "20")
        expect_equal(code, 0, "adapter 返回 timeout 时命令正常结束")
        task = get_task(task_id)
        expect_equal(task["status"], "todo", "超时后任务应回 todo")
        expect_equal(task["reclaim_count"], 0, "超时失败不应增加 reclaim_count")
        expect_equal(task["claimed_by"], "", "超时后应清空 claimed_by")
        expect_equal(task["claimed_at"], "", "超时后应清空 claimed_at")
        expect_equal(task["lease_expires_at"], "", "超时后应清空 lease")
        new_history = task["history"][len(before["history"]):]
        expect(
            any("dispatch 失败" in e["note"] and "timeout" in e["note"] for e in new_history),
            "history 应记录 timeout 失败原因",
            "含 dispatch 失败 与 timeout",
            new_history,
        )
        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 1, "超时也应发一条失败通知")
        expect_in("timeout", new_messages[0]["text"], "超时通知应包含 timeout")
        expect_in("退回 todo", new_messages[0]["text"], "超时通知应说明退回 todo")
        expect_in("派活失败", out, "CLI 应打印派活失败")

        # 适配器意外抛 subprocess.TimeoutExpired 时，tower 也应兜底为 timeout + 回 todo
        task2 = add_task("异常超时任务", owner="codex", brief="抛 TimeoutExpired")
        before_messages2 = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=subprocess.TimeoutExpired(["mock-agent"], 5)):
            code, out, err = run_cli("dispatch", task2, "--timeout", "5")
        expect_equal(code, 0, "adapter 抛 TimeoutExpired 时命令不应崩")
        task2_after = get_task(task2)
        expect_equal(task2_after["status"], "todo", "TimeoutExpired 异常后任务应回 todo")
        expect(
            any("timeout" in e["note"] for e in task2_after["history"][1:]),
            "history 应记录 timeout",
            "含 timeout",
            task2_after["history"],
        )
        new_messages2 = messages()[before_messages2:]
        expect_equal(len(new_messages2), 1, "异常超时也应发一条通知")
        expect_in("timeout", new_messages2[0]["text"], "异常超时通知应包含 timeout")


@case
def test_run_queue_orders_by_created_skips_gate_and_honors_max():
    """任务书 8.3：按 created 排序、跳过 gate、--max 生效、串行执行。"""
    with Sandbox():
        write_tasks([
            ("TqE", "任务E", "codex", "brief-E", "", "2026-12-30T05:00:00+08:00", "todo"),
            ("TqC", "任务C", "opencode", "brief-C", "", "2026-12-30T03:00:00+08:00", "todo"),
            ("TqB", "任务B有决策门", "codex", "brief-B", "等 lizzil 拍板", "2026-12-30T02:00:00+08:00", "todo"),
            ("TqA", "任务A", "codex", "brief-A", "", "2026-12-30T01:00:00+08:00", "todo"),
            ("TqD", "任务D", "vibe", "brief-D", "", "2026-12-30T04:00:00+08:00", "todo"),
        ])
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}
        calls = []

        def fake_dispatch(seat, brief, workdir, timeout_s):
            calls.append({"seat": seat, "brief": brief, "workdir": workdir, "timeout_s": timeout_s})
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.03)
            with lock:
                state["active"] -= 1
            return adapter_result(ok=True, seat=seat, exit_code=0, stdout_tail=f"输出-{brief}", duration_s=0.03)

        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch):
            code, out, err = run_cli("run-queue", "--max", "2", "--timeout", "7")
        expect_equal(code, 0, "run-queue 退出码")
        expect_equal([c["brief"] for c in calls], ["brief-A", "brief-C"], "应按 created 升序取前 2 个，跳过 gate 任务")
        expect_equal(state["peak"], 1, "run-queue 必须串行执行，不并发")
        expect_equal([c["timeout_s"] for c in calls], [7, 7], "run-queue 应把 --timeout 传给每个任务")
        expect(
            all(Path(c["workdir"]).resolve() == tower.ROOT.resolve() for c in calls),
            "run-queue 的 workdir 应为塔台目录",
            "均为塔台目录",
            [c["workdir"] for c in calls],
        )
        tasks_by_id = {t["id"]: t for t in tower.load_tasks()}
        for tid in ("TqA", "TqC"):
            expect_equal(tasks_by_id[tid]["status"], "awaiting_decision", f"{tid} 派发成功后状态")
            expect_equal(tasks_by_id[tid]["claimed_by"], "", f"{tid} 派发成功后认领应清空")
        for tid in ("TqB", "TqD", "TqE"):
            expect_equal(tasks_by_id[tid]["status"], "todo", f"{tid} 应保持 todo")
            expect_equal(len(tasks_by_id[tid]["history"]), 1, f"{tid} 不应被派发（history 不变）")
        expect_equal(tasks_by_id["TqB"]["gate"], "等 lizzil 拍板", "gate 任务 gate 字段保留")
        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 2, "run-queue 应发出 2 条成功通知")
        expect_equal({m["task_id"] for m in new_messages}, {"TqA", "TqC"}, "通知对应的任务")
        expect_equal({m["to"] for m in new_messages}, {"amani"}, "成功通知收件人")
        expect_in("候选 4 个，本次派发 2 个", out, "run-queue 开头汇总")
        expect_in("跳过有 gate 的 todo 任务 1 个", out, "run-queue 开头应报告 gate 跳过数")
        expect_in("TqA 任务A：成功（awaiting_decision", out, "每个任务一行成功汇总 A")
        expect_in("TqC 任务C：成功（awaiting_decision", out, "每个任务一行成功汇总 C")
        expect_in("run-queue 汇总：派发 2 个，成功 2 个，失败 0 个；因 gate 跳过 1 个。", out, "run-queue 总汇总")
        expect("TqB" not in out, "被 gate 跳过的任务不应出现在派发结果里", "不出现 TqB", out)


@case
def test_run_queue_default_max_three_and_default_timeout_lease():
    """run-queue 默认 --max 3、--timeout 600；lease=600+300 秒。"""
    with Sandbox():
        write_tasks([
            (f"Tq{i}", f"任务{i}", "codex", f"brief-{i}", "", f"2026-12-30T0{i}:00:00+08:00", "todo")
            for i in range(1, 6)
        ])
        calls = []
        lease_seconds = []

        def fake_dispatch(seat, brief, workdir, timeout_s):
            calls.append((brief, timeout_s))
            task = next(t for t in tower.load_tasks() if t["brief"] == brief)
            lease_seconds.append(
                (tower.parse_time(task["lease_expires_at"]) - tower.parse_time(task["claimed_at"])).total_seconds()
            )
            return adapter_result(ok=True, seat=seat, stdout_tail=f"输出-{brief}", duration_s=0.01)

        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch):
            code, out, err = run_cli("run-queue")
        expect_equal(code, 0, "run-queue 默认参数退出码")
        expect_equal(
            calls,
            [("brief-1", 600), ("brief-2", 600), ("brief-3", 600)],
            "默认 --max 3、--timeout 600，按 created 顺序",
        )
        expect_equal(lease_seconds, [900, 900, 900], "dispatch lease 应为默认 timeout 600 秒 + 5 分钟")
        tasks_by_id = {t["id"]: t for t in tower.load_tasks()}
        for i in range(1, 4):
            expect_equal(tasks_by_id[f"Tq{i}"]["status"], "awaiting_decision", f"Tq{i} 状态")
        for i in range(4, 6):
            expect_equal(tasks_by_id[f"Tq{i}"]["status"], "todo", f"Tq{i} 未被 --max 选中应保持 todo")
        expect_in("run-queue 汇总：派发 3 个，成功 3 个，失败 0 个；因 gate 跳过 0 个。", out, "默认 run-queue 汇总")


@case
def test_run_queue_failure_continues_and_is_not_retried_in_same_run():
    """失败任务回 todo、继续派下一个；同一轮不重复派；下一轮可重试。"""
    with Sandbox():
        write_tasks([
            ("TqA", "任务A", "codex", "brief-A", "", "2026-12-30T01:00:00+08:00", "todo"),
            ("TqC", "任务C", "opencode", "brief-C", "", "2026-12-30T02:00:00+08:00", "todo"),
        ])
        calls = []
        attempts = {"brief-A": 0}

        def fake_dispatch(seat, brief, workdir, timeout_s):
            calls.append(brief)
            if brief == "brief-A":
                attempts["brief-A"] += 1
                if attempts["brief-A"] == 1:
                    return adapter_result(
                        ok=False, seat=seat, exit_code=1, stdout_tail="",
                        stderr_tail="失败详情", duration_s=0.05, error="mock 失败原因",
                    )
            return adapter_result(ok=True, seat=seat, exit_code=0, stdout_tail=f"输出-{brief}", duration_s=0.05)

        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch):
            code, out, err = run_cli("run-queue", "--max", "3")
        expect_equal(code, 0, "run-queue 有失败任务时仍应正常结束")
        expect_equal(calls, ["brief-A", "brief-C"], "失败后应继续派下一个，且本次运行不重复派 A")
        tasks_by_id = {t["id"]: t for t in tower.load_tasks()}
        a_task = tasks_by_id["TqA"]
        expect_equal(a_task["status"], "todo", "失败的 A 应回 todo")
        expect_equal(a_task["reclaim_count"], 0, "失败的 A 不应增加 reclaim_count")
        expect(
            any("dispatch 失败" in e["note"] and "mock 失败原因" in e["note"] for e in a_task["history"]),
            "A 的 history 应记失败原因",
            "含 dispatch 失败 与 mock 失败原因",
            a_task["history"],
        )
        expect_equal(tasks_by_id["TqC"]["status"], "awaiting_decision", "C 应成功")
        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 2, "一次失败一次成功应发两条通知")
        by_task = {m["task_id"]: m for m in new_messages}
        expect_in("mock 失败原因", by_task["TqA"]["text"], "A 失败通知应带原因")
        expect_equal(by_task["TqA"]["to"], "all", "失败通知接收者")
        expect_equal(by_task["TqC"]["to"], "amani", "成功通知接收者")
        expect_in("TqA 任务A：失败（mock 失败原因，已回 todo", out, "A 的失败汇总行")
        expect_in("TqC 任务C：成功（awaiting_decision", out, "C 的成功汇总行")
        expect_in("run-queue 汇总：派发 2 个，成功 1 个，失败 1 个；因 gate 跳过 0 个。", out, "失败继续后的总汇总")

        # 下一轮 run-queue：只应重派仍为 todo 的 A，不能重复派已经是 awaiting_decision 的 C
        before_messages2 = len(messages())
        calls.clear()
        with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch):
            code, out, err = run_cli("run-queue", "--max", "3")
        expect_equal(code, 0, "第二轮 run-queue 退出码")
        expect_equal(calls, ["brief-A"], "第二轮只应重派失败的 A，不重复派 C")
        tasks_by_id = {t["id"]: t for t in tower.load_tasks()}
        expect_equal(tasks_by_id["TqA"]["status"], "awaiting_decision", "A 第二轮成功后状态")
        expect_equal(tasks_by_id["TqC"]["status"], "awaiting_decision", "C 仍为 awaiting_decision")
        expect_equal(len(messages()), before_messages2 + 1, "第二轮只应新增 A 的一条成功通知")


@case
def test_run_queue_with_no_candidates_reports_and_exits_zero():
    with Sandbox():
        write_tasks([
            ("TqG", "等拍板的任务", "codex", "brief-G", "等 lizzil 拍板", "2026-12-30T01:00:00+08:00", "todo"),
            ("TqD", "已验收任务", "codex", "brief-D", "", "2026-12-30T02:00:00+08:00", "done"),
        ])
        with mock.patch.object(adapters, "dispatch", side_effect=AssertionError("没有候选不应调用 adapter")) as fake:
            code, out, err = run_cli("run-queue")
        expect_equal(code, 0, "无候选时 run-queue 退出码")
        expect_equal(fake.called, False, "无候选时不应调用 adapter")
        expect_in("候选 0 个，本次派发 0 个", out, "无候选时的开头汇总")
        expect_in("跳过有 gate 的 todo 任务 1 个", out, "应报告 gate 跳过数")
        expect_in("run-queue 汇总：派发 0 个，成功 0 个，失败 0 个；因 gate 跳过 1 个。", out, "无候选时的总汇总")


@case
def test_dispatch_and_run_queue_reject_non_positive_numbers():
    """--max/--timeout 必须是正整数；非法值不派活。"""
    with Sandbox():
        task_id = add_task("参数校验任务", owner="codex", brief="不应被派活")
        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=AssertionError("非法参数不应调用 adapter")) as fake:
            for argv in (
                ("run-queue", "--max", "0"),
                ("run-queue", "--max=-1"),
                ("run-queue", "--timeout", "0"),
                ("dispatch", task_id, "--timeout=0"),
                ("dispatch", task_id, "--timeout", "-5"),
            ):
                code, out, err = run_cli(*argv)
                expect(code != 0, f"{argv} 应非 0 退出", "非 0", code)
                expect_in("必须是正整数", err, f"{argv} 的报错应说明正整数")
            expect_equal(fake.called, False, "非法参数不应调用 adapter")
        expect_equal(get_task(task_id)["status"], "todo", "非法参数不应改变任务状态")
        expect_equal(len(messages()), before_messages, "非法参数不应发消息")


@case
def test_dispatch_auto_heartbeat_during_long_adapter_call():
    """dispatch 期间每 60 秒自动 heartbeat 续租（用可调间隔 + 推进时钟验证真实续租）。"""
    with Sandbox():
        task_id = add_task("长任务", owner="codex", brief="跑一会儿")
        base = tower.parse_time(tower.now())
        ticks = {"n": 0}

        def fake_now():
            ticks["n"] += 1
            return (base + timedelta(seconds=10 * ticks["n"])).isoformat(timespec="seconds")

        def fake_dispatch(seat, brief, workdir, timeout_s):
            time.sleep(0.32)
            return adapter_result(ok=True, seat=seat, exit_code=0, stdout_tail="长任务完成", duration_s=0.32)

        with mock.patch.object(tower, "now", side_effect=fake_now):
            with mock.patch.object(tower, "DISPATCH_HEARTBEAT_SECONDS", 0.05):
                with mock.patch.object(adapters, "dispatch", side_effect=fake_dispatch):
                    code, out, err = run_cli("dispatch", task_id, "--timeout", "10")

        expect_equal(code, 0, "长任务 dispatch 退出码")
        task = get_task(task_id)
        expect_equal(task["status"], "awaiting_decision", "长任务完成后状态")
        expect_equal(task["reclaim_count"], 0, "自动续租期间不应被 sweep 回收")
        heartbeats = [e for e in task["history"] if "自动 heartbeat" in e["note"]]
        expect(len(heartbeats) >= 2, "长任务期间应自动 heartbeat 续租（至少 2 次）", ">= 2 条", heartbeats)
        expect(all(e["by"] == "tower" for e in heartbeats), "heartbeat 历史应由 tower 记录", "by=tower", heartbeats)
        expect(all("lease 至" in e["note"] for e in heartbeats), "heartbeat 历史应记录 lease 到期时间", "含 lease 至", heartbeats)
        claim_entry = next(e for e in task["history"] if "自动认领" in e["note"])
        first_lease = tower.parse_time(lease_from_note(claim_entry["note"]))
        last_lease = tower.parse_time(lease_from_note(heartbeats[-1]["note"]))
        expect(last_lease > first_lease, "自动 heartbeat 应真正把 lease 往后延", f"> {first_lease}", last_lease)
        expect(
            "dispatch 成功" in task["history"][-1]["note"],
            "最后一条 history 应为成功摘要",
            "含 dispatch 成功",
            task["history"][-1]["note"],
        )


@case
def test_dispatch_survives_adapter_exception_and_malformed_result():
    """适配器抛异常/返回非字典时，塔台不能崩，任务回 todo 并留痕。"""
    with Sandbox():
        task_id = add_task("适配器异常任务", owner="codex", brief="异常")
        before = get_task(task_id)
        before_messages = len(messages())
        with mock.patch.object(adapters, "dispatch", side_effect=RuntimeError("mock 内部异常")):
            code, out, err = run_cli("dispatch", task_id)
        expect_equal(code, 0, "adapter 抛异常时 dispatch 命令不应崩（任务回 todo）")
        task = get_task(task_id)
        expect_equal(task["status"], "todo", "adapter 抛异常后任务应回 todo")
        expect_equal(task["reclaim_count"], 0, "adapter 抛异常不应增加 reclaim_count")
        expect(
            any("dispatch 失败" in e["note"] and "RuntimeError" in e["note"] for e in task["history"][len(before["history"]):]),
            "history 应记录适配器异常类型",
            "含 dispatch 失败 与 RuntimeError",
            task["history"],
        )
        expect_equal(len(messages()), before_messages + 1, "adapter 异常也应发一条失败通知")

        task2 = add_task("适配器返回错误类型任务", owner="codex", brief="错误返回值")
        with mock.patch.object(adapters, "dispatch", return_value=None):
            code, out, err = run_cli("dispatch", task2)
        expect_equal(code, 0, "adapter 返回非字典时 dispatch 命令不应崩")
        task2_after = get_task(task2)
        expect_equal(task2_after["status"], "todo", "adapter 返回非字典后任务应回 todo")
        expect(
            any("dispatch 失败" in e["note"] for e in task2_after["history"][1:]),
            "history 应记录失败",
            "含 dispatch 失败",
            task2_after["history"],
        )


# ---------------------------------------------------------------------------
# 二、adapter 层：adapters.dispatch（mock subprocess.run / shutil.which）
# ---------------------------------------------------------------------------

class FakeProcess:
    """subprocess.run 的测试替身：记录 argv/kwargs，--help 探测可控，绝不启动真实进程。"""

    def __init__(self, *, returncode=0, stdout="", stderr="", help_returncode=0, help_timeout=False, timeout_on_run=False):
        self.calls = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.help_returncode = help_returncode
        self.help_timeout = help_timeout
        self.timeout_on_run = timeout_on_run

    @staticmethod
    def _is_help(argv):
        return "--help" in [str(part) for part in argv]

    def __call__(self, argv, **kwargs):
        if not isinstance(argv, (list, tuple)):
            raise AssertionError(f"subprocess.run 必须接收列表参数，实际收到 {type(argv).__name__}：{argv!r}")
        self.calls.append((list(argv), dict(kwargs)))
        if self._is_help(argv):
            if self.help_timeout:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            return subprocess.CompletedProcess(
                argv, self.help_returncode, "帮助信息", "" if self.help_returncode == 0 else "帮助核实失败"
            )
        if self.timeout_on_run:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"), output=b"partial-out", stderr=b"partial-err")
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)

    def run_calls(self):
        return [(argv, kwargs) for argv, kwargs in self.calls if not self._is_help(argv)]


@contextlib.contextmanager
def fake_seat(seat, fake_process, executable=None):
    """mock 掉某施工席的可执行文件定位与全部 subprocess.run 调用。"""
    wanted = adapters.SEAT_SPECS[seat]["exe"]
    exe = executable or f"C:\\fake\\bin\\{wanted}.exe"

    def fake_which(name):
        return exe if name == wanted else None

    with mock.patch.object(adapters.shutil, "which", side_effect=fake_which):
        with mock.patch.object(adapters.subprocess, "run", new=fake_process):
            yield exe


@case
def test_adapter_success_returns_tail_and_fixed_keys():
    """成功：固定返回键、stdout/stderr 最后 2000 字符、cwd/timeout/shell 参数。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        stdout = "甲" * 2500 + "OUT-TAIL"
        stderr = "乙" * 2100 + "ERR-TAIL"
        fake = FakeProcess(returncode=0, stdout=stdout, stderr=stderr)
        with fake_seat("opencode", fake):
            result = adapters.dispatch("opencode", "普通任务", workdir, 30)
        expect_equal(
            set(result.keys()),
            {"ok", "seat", "exit_code", "stdout_tail", "stderr_tail", "duration_s", "error"},
            "适配器返回键集合应固定",
        )
        expect_equal(result["ok"], True, "退出码 0 时 ok")
        expect_equal(result["seat"], "opencode", "返回 seat")
        expect_equal(result["exit_code"], 0, "返回 exit_code")
        expect_equal(result["error"], "", "成功时 error 为空")
        expect_equal(result["stdout_tail"], stdout[-2000:], "stdout_tail 应为最后 2000 字符")
        expect_equal(len(result["stdout_tail"]), 2000, "stdout_tail 长度应为 2000")
        expect(result["stdout_tail"].endswith("OUT-TAIL"), "stdout_tail 应保留末尾", "以 OUT-TAIL 结尾", result["stdout_tail"][-30:])
        expect_equal(result["stderr_tail"], stderr[-2000:], "stderr_tail 应为最后 2000 字符")
        expect_equal(len(result["stderr_tail"]), 2000, "stderr_tail 长度应为 2000")
        expect(isinstance(result["duration_s"], float), "duration_s 应为浮点数", "float", type(result["duration_s"]))
        expect(result["duration_s"] >= 0, "duration_s 应非负", ">= 0", result["duration_s"])

        expect_equal(len(fake.calls), 2, "一次成功 dispatch 应有 1 次 --help 探测 + 1 次真实调用")
        expect_equal(
            fake.calls[0][0],
            [r"C:\fake\bin\opencode.exe", "run", "--help"],
            "opencode 的 --help 探测命令",
        )
        run_calls = fake.run_calls()
        expect_equal(len(run_calls), 1, "除 --help 探测外应只启动一次真实命令")
        argv, kwargs = run_calls[0]
        expect_equal(argv[0], r"C:\fake\bin\opencode.exe", "argv[0] 应为解析到的可执行文件")
        expect_in("run", argv, "opencode 应使用 run 子命令")
        expect_equal(argv[-1], "普通任务", "brief 应作为单独 argv 元素")
        expect_equal(kwargs.get("cwd"), str(Path(workdir).resolve()), "应把工作目录传给 cwd")
        expect_equal(kwargs.get("shell"), False, "禁止 shell=True")
        expect_equal(kwargs.get("timeout"), 30, "应把 timeout 传给 subprocess.run")
        expect_equal(kwargs.get("encoding"), "utf-8", "子进程输出按 UTF-8 解码")
        expect_equal(kwargs.get("errors"), "replace", "解码异常应替换而不是崩溃")
        expect_equal(kwargs.get("stdin"), subprocess.DEVNULL, "非交互调用应关闭 stdin")


@case
def test_adapter_nonzero_exit_reports_failure():
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        fake = FakeProcess(returncode=2, stdout="部分输出", stderr="权限不足")
        with fake_seat("vibe", fake):
            result = adapters.dispatch("vibe", "会失败的任务", workdir, 10)
        expect_equal(result["ok"], False, "非零退出时 ok=False")
        expect_equal(result["exit_code"], 2, "应返回子进程退出码")
        expect_in("退出码", result["error"], "error 应说明退出码")
        expect_in("2", result["error"], "error 应包含退出码数字")
        expect_equal(result["stdout_tail"], "部分输出", "短输出应完整保留")
        expect_equal(result["stderr_tail"], "权限不足", "stderr 应完整保留")
        expect_equal(result["seat"], "vibe", "返回 seat")


@case
def test_adapter_timeout_returns_ok_false_error_timeout():
    """任务书 8.5（adapter 层）：subprocess.run 抛 TimeoutExpired → error=timeout。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        fake = FakeProcess(timeout_on_run=True)
        with fake_seat("opencode", fake):
            result = adapters.dispatch("opencode", "跑很久", workdir, 5)
        expect_equal(result["ok"], False, "超时 ok=False")
        expect_equal(result["error"], "timeout", "超时应返回 error=timeout")
        expect_equal(result["exit_code"], None, "超时 exit_code 应为 None")
        expect_equal(result["stdout_tail"], "partial-out", "超时应保留已产生的 stdout 尾部")
        expect_equal(result["stderr_tail"], "partial-err", "超时应保留已产生的 stderr 尾部")
        run_calls = fake.run_calls()
        expect_equal(len(run_calls), 1, "超时测试应有且仅有一次真实调用")
        argv, kwargs = run_calls[0]
        expect_equal(kwargs.get("timeout"), 5, "subprocess.run 应收到 timeout")
        expect_equal(kwargs.get("shell"), False, "超时调用同样不得 shell=True")
        expect_equal(str(argv[0]), r"C:\fake\bin\opencode.exe", "应调用解析到的可执行文件")


@case
def test_adapter_rejects_workdir_traversal_and_bad_paths():
    """任务书 8.6：workdir 含 .. 逃逸/不存在/不是目录等一律拒绝，且不启动子进程。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as base:
        outer = Path(base) / "outer"
        inner = Path(base) / "inner"
        outer.mkdir()
        inner.mkdir()
        not_a_dir = Path(base) / "file.txt"
        not_a_dir.write_text("x", encoding="utf-8")
        bad_workdirs = [
            ("../outside", "穿越"),
            ("..\\outside", "穿越"),
            ("sub/../../outside", "穿越"),
            (str(outer / ".." / "inner"), "穿越"),
            ("C:relative", "盘符"),
            (str(Path(base) / "missing-dir"), "不存在"),
            (str(not_a_dir), "不是目录"),
            ("", "不能为空"),
        ]
        fake = FakeProcess()
        for bad, fragment in bad_workdirs:
            with fake_seat("opencode", fake):
                result = adapters.dispatch("opencode", "不该执行", bad, 5)
            expect_equal(result["ok"], False, f"非法 workdir {bad!r} 应返回 ok=False")
            expect_in(fragment, result["error"], f"非法 workdir {bad!r} 的错误应说明 {fragment}")
            expect(result["error"] != "", f"非法 workdir {bad!r} 应有说明原因的 error", "非空", result["error"])
        expect_equal(fake.calls, [], "非法 workdir 不应启动任何子进程（包括 --help 探测）")

        try:
            adapters.resolve_workdir("../outside")
        except adapters.WorkdirError as exc:
            expect_in("穿越", str(exc), "resolve_workdir 直接调用也应拒绝并说明穿越")
        else:
            raise AssertionError("resolve_workdir 应拒绝包含 .. 的 workdir")


@case
def test_adapter_workdir_rules_accept_absolute_project_and_tower_relative():
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        fake = FakeProcess(returncode=0, stdout="ok", stderr="")
        with fake_seat("opencode", fake):
            result = adapters.dispatch("opencode", "在临时项目目录执行", workdir, 15)
        expect_equal(result["ok"], True, "存在的绝对项目目录应被接受")
        run_calls = fake.run_calls()
        expect_equal(len(run_calls), 1, "应实际启动一次命令")
        _argv, kwargs = run_calls[0]
        expect_equal(kwargs.get("cwd"), str(Path(workdir).resolve()), "绝对 workdir 应传给 cwd")

        # 相对路径只能落在塔台目录内；"." 应解析到塔台根目录
        fake2 = FakeProcess(returncode=0, stdout="ok", stderr="")
        with fake_seat("vibe", fake2):
            result = adapters.dispatch("vibe", "在塔台目录执行", ".", 15)
        expect_equal(result["ok"], True, "相对 workdir '.' 应解析为塔台目录")
        argv2, kwargs2 = fake2.run_calls()[0]
        expect_equal(kwargs2.get("cwd"), str(adapters.ROOT.resolve()), "相对 workdir 应解析到塔台根目录")
        expect_in(str(adapters.ROOT.resolve()), argv2, "vibe 的 --workdir 参数也应是解析后的目录")


@case
def test_adapter_unavailable_tool_and_help_probe_failure():
    """任务书 8.7：命令不存在/--help 探测失败/超时 → ok=False 说明原因，不崩。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        # 命令不存在：opencode
        fake = FakeProcess()
        with mock.patch.object(adapters.shutil, "which", return_value=None):
            with mock.patch.object(adapters.subprocess, "run", new=fake):
                result = adapters.dispatch("opencode", "任务", workdir, 5)
        expect_equal(result["ok"], False, "命令不存在时 ok=False")
        expect_in("不可用", result["error"], "应说明工具不可用")
        expect_in("opencode", result["error"], "应点名缺失的命令")
        expect_equal(fake.calls, [], "命令不存在时不应启动子进程")

        # codex 不在 PATH 且无法从 MSIX 定位（PowerShell 也找不到）
        fake = FakeProcess()
        with mock.patch.object(adapters.shutil, "which", return_value=None):
            with mock.patch.object(adapters.subprocess, "run", new=fake):
                result = adapters.dispatch("codex", "任务", workdir, 5)
        expect_equal(result["ok"], False, "Codex 不存在时 ok=False")
        expect_in("Codex 不可用", result["error"], "应说明 Codex 不可用")
        expect_in("MSIX", result["error"], "应说明 MSIX 定位失败")
        expect_equal(fake.calls, [], "Codex 不可用且无 PowerShell 时不应启动子进程")

        # 命令在，但 --help 探测非零
        fake = FakeProcess(help_returncode=1)
        with fake_seat("opencode", fake):
            result = adapters.dispatch("opencode", "任务", workdir, 5)
        expect_equal(result["ok"], False, "--help 失败时 ok=False")
        expect_in("OpenCode 不可用", result["error"], "应说明 OpenCode 不可用")
        expect_in("--help 核实失败", result["error"], "应说明 --help 核实失败")
        expect_in("退出码 1", result["error"], "应带 --help 退出码")
        expect_equal(fake.run_calls(), [], "help 探测失败后不应再启动真实命令")
        expect_equal(len(fake.calls), 1, "help 探测失败时应只有一次 --help 调用")

        # --help 探测超时
        fake = FakeProcess(help_timeout=True)
        with fake_seat("vibe", fake):
            result = adapters.dispatch("vibe", "任务", workdir, 5)
        expect_equal(result["ok"], False, "--help 超时 ok=False")
        expect_in("Mistral Vibe 不可用", result["error"], "应说明施工席不可用")
        expect_in("--help 核实超时", result["error"], "应说明 --help 核实超时")
        expect_equal(fake.run_calls(), [], "--help 超时后不应再启动真实命令")


@case
def test_adapter_shell_injection_brief_is_single_argv_without_shell():
    """任务书 8.8：brief 含 shell 元字符时只作为单独 argv 传递，不经过 shell。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        marker = Path(workdir) / "pwned.txt"
        injection = f'修 bug; rm -rf /tmp/tower-v04-should-not-exist && echo PWNED > "{marker}" | cat /etc/passwd $(whoami) `id`'
        for seat in ("opencode", "vibe", "codex"):
            fake = FakeProcess(returncode=0, stdout="ok", stderr="")
            with fake_seat(seat, fake):
                result = adapters.dispatch(seat, injection, workdir, 8)
            expect_equal(result["ok"], True, f"{seat} 对含 shell 元字符的 brief 应正常返回成功")
            run_calls = fake.run_calls()
            expect_equal(len(run_calls), 1, f"{seat} 应只启动一次真实命令")
            argv, kwargs = run_calls[0]
            expect(isinstance(argv, list), f"{seat} 的 argv 应为列表", "list", type(argv))
            expect_equal(argv.count(injection), 1, f"{seat} 的 brief 应作为单独一个 argv 元素出现一次")
            expect_equal(kwargs.get("shell"), False, f"{seat} 不得使用 shell=True")
            expect(
                not any(str(part).lower() in ("cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "sh", "bash") for part in argv),
                f"{seat} 不应通过 shell 包装器执行",
                "无 shell 包装器",
                argv,
            )
            if seat == "opencode":
                expect_equal(argv[-2:], ["--", injection], "opencode 的 brief 应位于 -- 之后")
            elif seat == "codex":
                expect_equal(argv[-2:], ["--", injection], "codex 的 brief 应位于 -- 之后")
            else:
                expect_equal(argv[1:3], ["-p", injection], "vibe 应以 -p 传 brief")
            expect(not marker.exists(), f"{seat} 的 brief 未被真实执行（无 PWNED 文件）", "不存在", marker.exists())
        expect(not marker.exists(), "所有 seat 调用后 brief 都未被真实执行", "不存在", marker.exists())


@case
def test_adapter_opencode_model_defaults_plus_and_switches_to_max_when_brief_allows():
    """opencode 默认显式 chatecnu/ecnu-plus；brief 明确允许 ecnu-max 才升档，否定句不升。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        cases = [
            ("整理资料，普通任务，用 ecnu-plus 即可", "chatecnu/ecnu-plus", "brief 未提 ecnu-max 时默认 plus"),
            ("这个任务允许使用 ecnu-max", "chatecnu/ecnu-max", "brief 明确提 ecnu-max 时升档"),
            ("ECNU-MAX 可以用", "chatecnu/ecnu-max", "大小写不敏感识别 ecnu-max"),
            ("不要使用 ecnu-max", "chatecnu/ecnu-plus", "明确否定 ecnu-max 时不应升档"),
            ("默认 plus，暂不启用 ecnu-max", "chatecnu/ecnu-plus", "暂不启用 ecnu-max 时不应升档"),
            ("ecnu-max 已禁用", "chatecnu/ecnu-plus", "后置否定 ecnu-max 时不应升档"),
            ("禁止用于客户文件，可用 ecnu-max", "chatecnu/ecnu-max", "同一 brief 里只否定其他事项时应升档"),
            ("允许使用 ecnu-max，不要用 plus", "chatecnu/ecnu-max", "只否定 plus 时仍应升档"),
        ]
        for brief, expected_model, label in cases:
            fake = FakeProcess(returncode=0, stdout="ok", stderr="")
            with fake_seat("opencode", fake):
                result = adapters.dispatch("opencode", brief, workdir, 10)
            expect_equal(result["ok"], True, f"{label}：dispatch 应成功")
            argv, _kwargs = fake.run_calls()[0]
            expect_in(expected_model, argv, f"{label}：argv 应使用 {expected_model}")
            other = "chatecnu/ecnu-max" if expected_model.endswith("plus") else "chatecnu/ecnu-plus"
            expect(other not in argv, f"{label}：不应出现另一个模型", f"不含 {other}", argv)
            expect_in("--model", argv, f"{label}：应显式传 --model")
            expect_in("--auto", argv, f"{label}：无人值守应带 --auto")
        expect_equal(adapters._opencode_model("只有 plus"), "chatecnu/ecnu-plus", "_opencode_model 默认 plus")
        expect_equal(adapters._opencode_model("允许 ecnu-max"), "chatecnu/ecnu-max", "_opencode_model 识别 max")
        expect_equal(adapters._opencode_model("不要用 ecnu-max"), "chatecnu/ecnu-plus", "_opencode_model 不识别否定句")


@case
def test_adapter_vibe_and_codex_argv_use_verified_headless_commands():
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        resolved = str(Path(workdir).resolve())

        vibe_argv = adapters.build_command("vibe", "完成任务", resolved, "C:\\fake\\vibe.exe")
        expect_equal(vibe_argv[0], "C:\\fake\\vibe.exe", "vibe 可执行文件")
        expect_equal(vibe_argv[1:3], ["-p", "完成任务"], "vibe 应使用 -p 传 prompt")
        expect_in("--output", vibe_argv, "vibe 应显式指定 --output")
        expect_equal(vibe_argv[vibe_argv.index("--output") + 1], "text", "vibe 输出格式应为 text")
        expect_equal(vibe_argv[vibe_argv.index("--workdir") + 1], resolved, "vibe --workdir")
        expect_in("--trust", vibe_argv, "vibe 应信任本次工作目录，避免无 TTY 卡住")
        expect_equal(vibe_argv[vibe_argv.index("--approval-policy") + 1], "auto-approve", "vibe 审批策略")
        expect("run" not in vibe_argv, "vibe 不应使用不存在的 run 子命令", "无 run", vibe_argv)

        # 前导 "-" 的 brief 若仍用 -p 传递，可能被 Vibe 当作新选项（选项注入）。
        dash_brief = "--help; rm -rf pwned"
        dash_argv = adapters.build_command("vibe", dash_brief, resolved, "C:\\fake\\vibe.exe")
        expect("-p" not in dash_argv, "前导 - 的 vibe brief 不应继续使用 -p", "不含 -p", dash_argv)
        expect_in(f"--prompt={dash_brief}", dash_argv, "前导 - 的 vibe brief 应合并进 --prompt= 单个参数")
        expect(
            dash_brief not in dash_argv,
            "前导 - 的 vibe brief 不应作为独立 token 被解析成选项",
            "不包含独立 brief token",
            dash_argv,
        )
        dash_fake = FakeProcess(returncode=0, stdout="选项注入防护通过")
        with fake_seat("vibe", dash_fake):
            dash_result = adapters.dispatch("vibe", dash_brief, resolved, 30)
        expect_equal(dash_result["ok"], True, "前导 - 的 brief 仍可由 vibe 正常执行")
        dash_run_argv = dash_fake.run_calls()[0][0]
        expect_in(f"--prompt={dash_brief}", dash_run_argv, "实际执行的 vibe argv 应使用 --prompt=<brief>")
        expect("-p" not in dash_run_argv, "前导 - 的 brief 实际执行时不应使用 -p", "不含 -p", dash_run_argv)

        codex_argv = adapters.build_command("codex", "完成任务", resolved, "C:\\fake\\codex.exe")
        expect_equal(codex_argv[0], "C:\\fake\\codex.exe", "codex 可执行文件")
        expect_equal(codex_argv[1], "exec", "codex 应使用 exec 子命令")
        expect_in("--skip-git-repo-check", codex_argv, "codex 应允许非 git 目录")
        expect_equal(codex_argv[codex_argv.index("--sandbox") + 1], "workspace-write", "codex sandbox 策略")
        expect_in("--approve-for-me", codex_argv, "codex 无 TTY 自动批准参数")
        expect_equal(codex_argv[codex_argv.index("-C") + 1], resolved, "codex -C 工作目录")
        expect_equal(codex_argv[-2:], ["--", "完成任务"], "codex brief 位于 -- 之后")
        expect("--dangerously-bypass-approvals-and-sandbox" not in codex_argv, "不得使用危险的 bypass 参数", "不出现", codex_argv)


@case
def test_adapter_codex_resolves_msix_package_dynamically():
    """codex 不在 PATH 时，用系统 PowerShell 动态查询 MSIX 安装位置（路径随版本变化）。"""
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as base:
        workdir = Path(base) / "work"
        workdir.mkdir()
        pkg = Path(base) / "OpenAI.Codex_26.1218.14179.0_x64__2p2nqsd0c76g0"
        codex_exe = pkg / "app" / "resources" / "codex.exe"
        codex_exe.parent.mkdir(parents=True)
        codex_exe.write_text("fake", encoding="utf-8")
        shell = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
        calls = []

        def fake_which(name):
            if name == "codex":
                return None  # 不在 PATH，迫使走 MSIX 定位
            if name in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
                return shell
            return None

        def fake_run(argv, **kwargs):
            if not isinstance(argv, (list, tuple)):
                raise AssertionError(f"subprocess.run 必须接收列表参数：{argv!r}")
            calls.append((list(argv), dict(kwargs)))
            if argv[0] == shell:
                return subprocess.CompletedProcess(argv, 0, str(pkg), "")
            if "--help" in argv:
                return subprocess.CompletedProcess(argv, 0, "帮助", "")
            return subprocess.CompletedProcess(argv, 0, "done", "")

        with mock.patch.object(adapters.shutil, "which", side_effect=fake_which):
            with mock.patch.object(adapters.subprocess, "run", side_effect=fake_run):
                result = adapters.dispatch("codex", "执行任务", str(workdir), 9)
        expect_equal(result["ok"], True, "MSIX 定位成功时 dispatch 应成功")
        real = [argv for argv, _ in calls if str(argv[0]) == str(codex_exe) and "--help" not in argv]
        expect_equal(len(real), 1, "应使用从 MSIX 动态解析出的 codex.exe 启动一次真实命令（--help 除外）")
        expect_equal(real[0][:2], [str(codex_exe), "exec"], "MSIX 解析后的 argv 前缀")
        help_calls = [argv for argv, _ in calls if "--help" in argv]
        expect_equal(len(help_calls), 1, "应只做一次 --help 核实")
        expect_equal(help_calls[0][:3], [str(codex_exe), "exec", "--help"], "codex 的 help 核实命令")
        pwsh_calls = [argv for argv, _ in calls if argv[0] == shell]
        expect_equal(len(pwsh_calls), 1, "应通过系统 PowerShell 查询一次 MSIX 安装位置")


@case
def test_adapter_rejects_unknown_seat_and_invalid_arguments():
    with tempfile.TemporaryDirectory(prefix="tower-adapters-test-") as workdir:
        fake = FakeProcess()
        with mock.patch.object(adapters.subprocess, "run", new=fake):
            unknown = adapters.dispatch("amani", "任务", workdir, 5)
            none_seat = adapters.dispatch(None, "任务", workdir, 5)
            empty_brief = adapters.dispatch("opencode", "   ", workdir, 5)
            bad_timeout = adapters.dispatch("opencode", "任务", workdir, 0)
            bool_timeout = adapters.dispatch("opencode", "任务", workdir, True)
            bad_brief_type = adapters.dispatch("opencode", None, workdir, 5)
        expect_equal(unknown["ok"], False, "未知施工席 ok=False")
        expect_in("未知施工席", unknown["error"], "未知施工席错误说明")
        expect_in("amani", unknown["error"], "错误应点名未知施工席")
        expect_equal(none_seat["ok"], False, "seat=None ok=False")
        expect_equal(empty_brief["ok"], False, "空白 brief ok=False")
        expect_in("brief", empty_brief["error"], "空白 brief 错误说明")
        expect_equal(bad_timeout["ok"], False, "timeout_s=0 ok=False")
        expect_in("timeout_s", bad_timeout["error"], "非法 timeout_s 错误说明")
        expect_equal(bool_timeout["ok"], False, "timeout_s=True 应拒绝（bool 不是正数秒）")
        expect_equal(bad_brief_type["ok"], False, "brief 非字符串 ok=False")
        expect_in("brief", bad_brief_type["error"], "非字符串 brief 错误说明")
        expect_equal(fake.calls, [], "非法入参不应启动任何子进程")
        for result in (unknown, none_seat, empty_brief, bad_timeout, bool_timeout, bad_brief_type):
            expect_equal(
                set(result.keys()),
                {"ok", "seat", "exit_code", "stdout_tail", "stderr_tail", "duration_s", "error"},
                "失败结果键集合仍应固定",
            )


# ---------------------------------------------------------------------------
# 三、tower → adapters 真实接缝（只 mock 最底层 subprocess.run / which）
# ---------------------------------------------------------------------------

@case
def test_tower_dispatch_with_real_adapter_and_mocked_subprocess():
    """真实 adapters + 真实 tower：只 mock 子进程，验证两层的 workdir/argv/状态接缝。"""
    with Sandbox():
        task_id = add_task("端到端任务", owner="opencode", brief="普通任务，不用 max")
        fake = FakeProcess(returncode=0, stdout="mock 输出：端到端成功", stderr="")

        def fake_which(name):
            return r"C:\fake\bin\opencode.exe" if name == "opencode" else None

        # 这个 patch 覆盖 Sandbox 里的 subprocess.run 守卫，仅限本用例。
        with mock.patch.object(adapters.shutil, "which", side_effect=fake_which):
            with mock.patch.object(subprocess, "run", new=fake):
                code, out, err = run_cli("dispatch", task_id, "--timeout", "9")

        expect_equal(code, 0, "端到端 dispatch 退出码")
        task = get_task(task_id)
        expect_equal(task["status"], "awaiting_decision", "端到端 dispatch 后状态")
        run_calls = fake.run_calls()
        expect_equal(len(run_calls), 1, "真实 adapter 应只启动一次命令（help 探测除外）")
        argv, kwargs = run_calls[0]
        expect_equal(argv[-1], "普通任务，不用 max", "brief 应原样作为单独 argv 元素传到 adapter")
        expect_equal(kwargs.get("cwd"), str(tower.ROOT.resolve()), "tower 传入的 workdir 应被 adapter 解析为塔台目录")
        expect_equal(kwargs.get("shell"), False, "adapter 不得使用 shell=True")
        new_messages = messages()[-1:]
        expect_equal(len(new_messages), 1, "端到端成功应发一条通知")
        expect_in("mock 输出：端到端成功", new_messages[0]["text"], "通知应包含 mock 的 stdout")
        expect_in("awaiting_decision", out, "CLI 输出应说明等待验收")


def main():
    passed = 0
    failed = []
    for fn in TESTS:
        try:
            fn()
        except AssertionError as exc:
            failed.append(fn.__name__)
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # 未预期异常也打印完整堆栈，便于定位
            failed.append(fn.__name__)
            traceback.print_exc()
            print(f"FAIL {fn.__name__}: 未预期异常 {exc}")
        else:
            passed += 1
            print(f"PASS {fn.__name__}")
    print(f"\n{passed}/{len(TESTS)} 个用例通过")
    if failed:
        print(f"FAIL: {len(failed)} 个用例失败：{', '.join(failed)}")
        return 1
    print(f"PASS: {passed} 个用例全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

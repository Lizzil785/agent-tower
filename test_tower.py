#!/usr/bin/env python3
"""塔台 v0.3 自测。

运行：python test_tower.py
所有数据写在系统临时目录，不污染真实 data/，不联网，不需要真实 token。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import traceback
from datetime import timedelta
from pathlib import Path
from unittest import mock

import diffbot_extract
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


def expect_match(pattern, text, label):
    expect(re.search(pattern, text) is not None, label, f"匹配 /{pattern}/", text)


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
    """把塔台的所有读写路径切到临时目录，并清掉环境里的 DIFFBOT_TOKEN。"""

    FIELDS = ("DATA", "MESSAGES", "TASKS", "NEWS", "NEWS_ERRORS", "BOARD")

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tower-v03-test-")
        self.saved = {name: getattr(tower, name) for name in self.FIELDS}
        self.old_token = os.environ.pop("DIFFBOT_TOKEN", None)
        root = Path(self.tmp.name)
        data = root / "data"
        tower.DATA = data
        tower.MESSAGES = data / "messages.jsonl"
        tower.TASKS = data / "tasks.json"
        tower.NEWS = data / "news.jsonl"
        tower.NEWS_ERRORS = data / "news_errors.jsonl"
        tower.BOARD = root / "board.html"
        tower.ensure()
        return self

    def __exit__(self, *_exc):
        for name, value in self.saved.items():
            setattr(tower, name, value)
        if self.old_token is not None:
            os.environ["DIFFBOT_TOKEN"] = self.old_token
        self.tmp.cleanup()


def add_task(title="测试任务", owner="codex", brief="验证 lease 行为"):
    code, out, err = run_cli("task-add", title, "--owner", owner, "--brief", brief)
    expect_equal(code, 0, f"创建任务 {title!r} 的退出码")
    return tower.load_tasks()[-1]["id"]


def get_task(task_id):
    for task in tower.load_tasks():
        if task["id"] == task_id:
            return task
    raise AssertionError(f"找不到任务 {task_id}")


def set_lease_past(task_id, minutes=5):
    tasks = tower.load_tasks()
    task = next(t for t in tasks if t["id"] == task_id)
    task["lease_expires_at"] = (
        tower.parse_time(tower.now()) - timedelta(minutes=minutes)
    ).isoformat(timespec="seconds")
    tower.save_tasks(tasks)


def messages():
    return tower.load_messages()


def read_jsonl(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def demo_record(url, title):
    record = diffbot_extract.normalize(diffbot_extract.DEMO_PAYLOAD, url)
    record["source_url"] = url
    record["title"] = title
    return record


def write_news(records):
    tower.ensure()
    tower.NEWS.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


@case
def test_claim_fields_and_release():
    with Sandbox():
        task_id = add_task()
        task = get_task(task_id)
        expect_equal(task["claimed_by"], "", "新任务 claimed_by 默认值")
        expect_equal(task["claimed_at"], "", "新任务 claimed_at 默认值")
        expect_equal(task["lease_expires_at"], "", "新任务 lease_expires_at 默认值")
        expect_equal(task["reclaim_count"], 0, "新任务 reclaim_count 默认值")

        code, out, err = run_cli(
            "task-move", task_id, "doing", "--by", "codex", "--lease-minutes", "7"
        )
        expect_equal(code, 0, "认领任务退出码")
        task = get_task(task_id)
        expect_equal(task["status"], "doing", "认领后状态")
        expect_equal(task["claimed_by"], "codex", "认领后 claimed_by")
        expect_equal(task["reclaim_count"], 0, "首次认领 reclaim_count")
        expect(task["claimed_at"], "认领后应写入 claimed_at", "非空 ISO 时间", task["claimed_at"])
        lease_seconds = (
            tower.parse_time(task["lease_expires_at"]) - tower.parse_time(task["claimed_at"])
        ).total_seconds()
        expect_equal(lease_seconds, 7 * 60, "7 分钟自定义 lease 时长")

        default_id = add_task("默认租约任务")
        code, out, err = run_cli("task-move", default_id, "doing", "--by", "codex")
        expect_equal(code, 0, "默认 lease 认领退出码")
        default_task = get_task(default_id)
        default_seconds = (
            tower.parse_time(default_task["lease_expires_at"])
            - tower.parse_time(default_task["claimed_at"])
        ).total_seconds()
        expect_equal(default_seconds, 30 * 60, "默认 lease 时长应为 30 分钟")

        for status in ("todo", "done", "blocked", "awaiting_decision"):
            code, out, err = run_cli("task-move", task_id, "doing", "--by", "codex")
            expect_equal(code, 0, f"重新认领到 doing（准备转 {status}）")
            code, out, err = run_cli("task-move", task_id, status, "--by", "codex")
            expect_equal(code, 0, f"task-move 到 {status} 退出码")
            task = get_task(task_id)
            expect_equal(task["status"], status, f"task-move 到 {status} 后的状态")
            expect_equal(task["claimed_by"], "", f"转到 {status} 后 claimed_by 应清空")
            expect_equal(task["claimed_at"], "", f"转到 {status} 后 claimed_at 应清空")
            expect_equal(task["lease_expires_at"], "", f"转到 {status} 后 lease 应清空")

        # decide 改变状态时也应清空认领，避免 doing 认领信息残留
        code, out, err = run_cli("decide", default_id, "reject", "--note", "测试拍板")
        expect_equal(code, 0, "decide 退出码")
        decided = get_task(default_id)
        expect_equal(decided["status"], "blocked", "decide reject 后的状态")
        expect_equal(decided["claimed_by"], "", "decide 后 claimed_by 应清空")
        expect_equal(decided["claimed_at"], "", "decide 后 claimed_at 应清空")
        expect_equal(decided["lease_expires_at"], "", "decide 后 lease 应清空")


@case
def test_heartbeat_owner_only():
    with Sandbox():
        task_id = add_task("续租任务")
        code, out, err = run_cli("task-move", task_id, "doing", "--by", "codex", "--lease-minutes", "5")
        expect_equal(code, 0, "认领退出码")
        original = get_task(task_id)
        before = tower.parse_time(tower.now())
        code, out, err = run_cli("heartbeat", task_id, "--by", "codex", "--lease-minutes", "40")
        after = tower.parse_time(tower.now())
        expect_equal(code, 0, "本人续租退出码")
        task = get_task(task_id)
        expires = tower.parse_time(task["lease_expires_at"])
        expect(
            before + timedelta(minutes=40) <= expires <= after + timedelta(minutes=40, seconds=1),
            "续租后 lease 到期时间应约为 now + 40 分钟",
            f"{before + timedelta(minutes=40)} ~ {after + timedelta(minutes=40, seconds=1)}",
            expires,
        )
        expect(expires > tower.parse_time(original["lease_expires_at"]), "续租应延长 lease", "更晚", expires)
        expect_equal(task["claimed_by"], "codex", "续租后 claimed_by")
        expect_equal(task["claimed_at"], original["claimed_at"], "续租不应改变 claimed_at")
        expect_equal(task["reclaim_count"], 0, "续租不应改变 reclaim_count")
        expect(
            any("heartbeat" in entry["note"] and entry["by"] == "codex" for entry in task["history"]),
            "续租应在 history 记一条",
            "包含 heartbeat 且 by=codex",
            task["history"],
        )

        lease_before = task["lease_expires_at"]
        code, out, err = run_cli("heartbeat", task_id, "--by", "amani", "--lease-minutes", "60")
        expect(code != 0, "他人续租应非 0 退出", "非 0", code)
        expect_in("codex", err, "他人续租的报错应说明当前持有人")
        expect_in("持有", err, "他人续租的报错应说明持有关系")
        expect_equal(get_task(task_id)["lease_expires_at"], lease_before, "他人续租不应改动 lease")

        unclaimed_id = add_task("未认领任务")
        code, out, err = run_cli("heartbeat", unclaimed_id, "--by", "codex")
        expect(code != 0, "未认领任务 heartbeat 应非 0 退出", "非 0", code)
        expect_in("未被认领", err, "未认领任务的报错")


@case
def test_sweep_reclaims_expired_task():
    with Sandbox():
        task_id = add_task("过期回收任务")
        code, out, err = run_cli("task-move", task_id, "doing", "--by", "codex")
        expect_equal(code, 0, "认领退出码")
        set_lease_past(task_id)
        before_messages = len(messages())

        code, out, err = run_cli("sweep")
        expect_equal(code, 0, "sweep 退出码")
        expect_in(task_id, out, "sweep 应打印被回收的任务")
        expect_in("已回收 1 个过期任务", out, "sweep 汇总")
        task = get_task(task_id)
        expect_equal(task["status"], "todo", "过期少于 3 次应退回 todo")
        expect_equal(task["reclaim_count"], 1, "reclaim_count 应加 1")
        expect_equal(task["claimed_by"], "", "回收后 claimed_by 应清空")
        expect_equal(task["lease_expires_at"], "", "回收后 lease 应清空")
        expect_equal(
            task["history"][-1]["note"],
            "lease 过期自动退回（第 1 次），原认领者 codex",
            "回收 history 文案",
        )
        expect_equal(task["history"][-1]["by"], "tower", "自动回收 history 的 by")
        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 1, "一次回收应发一条会议室消息")
        msg = new_messages[0]
        expect_equal(msg["type"], "status", "回收消息 type")
        expect_equal(msg["to"], "all", "回收消息接收者")
        expect_equal(msg["task_id"], task_id, "回收消息 task_id")
        expect_in("自动退回", msg["text"], "回收消息内容")
        expect_in("codex", msg["text"], "回收消息应带原认领者")

        before_second = len(messages())
        code, out, err = run_cli("sweep")
        expect_equal(code, 0, "第二次 sweep 退出码")
        expect_in("无过期任务", out, "无过期任务提示")
        expect_equal(len(messages()), before_second, "无过期任务时不应再发消息")
        expect_equal(get_task(task_id)["reclaim_count"], 1, "无过期任务时不应增加回收次数")


@case
def test_third_reclaim_blocks_and_alerts_lizzil():
    with Sandbox():
        task_id = add_task("反复失败的任务")
        for attempt in (1, 2, 3):
            code, out, err = run_cli("task-move", task_id, "doing", "--by", "codex")
            expect_equal(code, 0, f"第 {attempt} 次认领退码")
            set_lease_past(task_id)
            before_messages = len(messages())
            code, out, err = run_cli("sweep")
            expect_equal(code, 0, f"第 {attempt} 次 sweep 退码")
            task = get_task(task_id)
            expect_equal(task["reclaim_count"], attempt, f"第 {attempt} 次回收后的 reclaim_count")
            new_messages = messages()[before_messages:]
            expect_equal(len(new_messages), 1, f"第 {attempt} 次 sweep 应只发一条消息")
            msg = new_messages[0]
            if attempt < 3:
                expect_equal(task["status"], "todo", f"第 {attempt} 次回收后状态")
                expect_equal(
                    task["history"][-1]["note"],
                    f"lease 过期自动退回（第 {attempt} 次），原认领者 codex",
                    f"第 {attempt} 次回收 history",
                )
                expect_equal(msg["type"], "status", f"第 {attempt} 条消息 type")
                expect_equal(msg["to"], "all", f"第 {attempt} 条消息接收者")
            else:
                expect_equal(task["status"], "blocked", "第 3 次回收后状态")
                expect_equal(
                    task["history"][-1]["note"],
                    "退回 3 次仍无人完成，标记 blocked 等人工处理",
                    "第 3 次回收 history 文案",
                )
                expect_equal(task["claimed_by"], "", "blocked 后应清空 claimed_by")
                expect_equal(task["lease_expires_at"], "", "blocked 后应清空 lease")
                expect_equal(msg["type"], "alert", "第 3 次回收消息 type")
                expect_equal(msg["to"], "lizzil", "第 3 次回收消息应发给 lizzil")
                expect(msg["text"].startswith("@lizzil"), "第 3 次回收消息应以 @lizzil 开头", "@lizzil 开头", msg["text"])
                expect_in("blocked", msg["text"], "第 3 次回收消息应说明 blocked")

        code, out, err = run_cli("sweep")
        expect_in("无过期任务", out, "blocked 后 sweep 不应重复回收")
        expect_equal(get_task(task_id)["reclaim_count"], 3, "blocked 后 reclaim_count 不应再增加")
        expect_equal(get_task(task_id)["status"], "blocked", "blocked 后状态保持不变")


@case
def test_unexpired_lease_not_reclaimed_and_sweep_function_contract():
    with Sandbox():
        task_id = add_task("未过期任务")
        code, out, err = run_cli("task-move", task_id, "doing", "--by", "codex", "--lease-minutes", "30")
        expect_equal(code, 0, "认领退出码")
        before = get_task(task_id)
        before_messages = len(messages())
        code, out, err = run_cli("sweep")
        expect_equal(code, 0, "sweep 退出码")
        expect_in("无过期任务", out, "未过期任务不应被回收")
        after = get_task(task_id)
        expect_equal(after["status"], "doing", "未过期任务状态不变")
        expect_equal(after["claimed_by"], "codex", "未过期任务认领者不变")
        expect_equal(after["lease_expires_at"], before["lease_expires_at"], "未过期任务 lease 不变")
        expect_equal(after["reclaim_count"], 0, "未过期任务 reclaim_count 不变")
        expect_equal(len(messages()), before_messages, "未过期任务不应产生回收消息")

        expired_id = add_task("只用于函数契约的过期任务")
        code, out, err = run_cli("task-move", expired_id, "doing", "--by", "amani")
        expect_equal(code, 0, "第二个任务认领退出码")
        set_lease_past(expired_id)
        tasks = tower.load_tasks()
        reclaimed = tower.sweep_expired(tasks)
        expect_equal([task["id"] for task in reclaimed], [expired_id], "sweep_expired 返回本次回收列表")
        expect(reclaimed[0] is next(t for t in tasks if t["id"] == expired_id), "sweep_expired 应原地修改任务", "同一对象", reclaimed[0])
        expect_equal(reclaimed[0]["status"], "todo", "sweep_expired 直接调用后的状态")
        expect_equal(reclaimed[0]["reclaim_count"], 1, "sweep_expired 直接调用后的次数")
        live = next(t for t in tasks if t["id"] == task_id)
        expect_equal(live["status"], "doing", "sweep_expired 不应改未过期任务")


@case
def test_legacy_task_file_compatibility():
    with Sandbox():
        legacy = [
            {
                "id": "Tlegacy1",
                "title": "旧待领任务",
                "owner": "codex",
                "brief": "没有 lease 字段",
                "gate": "",
                "status": "todo",
                "created": "2026-12-20T10:00:00+08:00",
                "updated": "2026-12-20T10:00:00+08:00",
                "history": [{"time": "2026-12-20T10:00:00+08:00", "by": "amani", "note": "任务创建"}],
            },
            {
                "id": "Tlegacy2",
                "title": "旧施工任务",
                "owner": "opencode",
                "brief": "doing 但没有 lease",
                "gate": "",
                "status": "doing",
                "created": "2026-12-20T10:00:00+08:00",
                "updated": "2026-12-20T10:00:00+08:00",
                "history": [{"time": "2026-12-20T10:00:00+08:00", "by": "opencode", "note": "旧数据"}],
            },
        ]
        tower.TASKS.write_text(json.dumps(legacy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        code, out, err = run_cli("patrol")
        expect_equal(code, 0, "旧数据 patrol 退出码")
        expect_in("Tlegacy1", out, "旧数据 patrol 应列出旧任务")
        expect_in("Tlegacy2", out, "旧数据 patrol 应列出 doing 旧任务")
        expect_in("未认领（无 lease）", out, "旧 doing 任务的 lease 展示")

        code, out, err = run_cli("sweep")
        expect_equal(code, 0, "旧数据 sweep 退出码")
        expect_in("无过期任务", out, "旧数据没有 lease 不应被回收")

        code, out, err = run_cli("board")
        expect_equal(code, 0, "旧数据 board 退出码")
        board_text = tower.BOARD.read_text(encoding="utf-8")
        expect_in("Tlegacy1", board_text, "旧数据 board 应包含旧任务")
        expect_in("Tlegacy2", board_text, "旧数据 board 应包含 doing 旧任务")

        tasks = tower.load_tasks()
        expect_equal(len(tasks), 2, "旧 tasks.json 不应丢任务")
        for task in tasks:
            expect_equal(task["claimed_by"], "", f"{task['id']} 缺省 claimed_by")
            expect_equal(task["claimed_at"], "", f"{task['id']} 缺省 claimed_at")
            expect_equal(task["lease_expires_at"], "", f"{task['id']} 缺省 lease")
            expect_equal(task["reclaim_count"], 0, f"{task['id']} 缺省 reclaim_count")


@case
def test_fetch_dedupe_failure_isolation():
    with Sandbox():
        existing = demo_record("https://example.com/keep", "已有文章")
        write_news([existing])
        good_one = "https://example.com/a"
        bad = "https://example.com/b"
        good_two = "https://example.com/c"
        titles = {good_one: "新文章甲", good_two: "新文章乙"}
        calls = []

        def fake_extract(url, token):
            calls.append((url, token))
            if url == bad:
                raise TimeoutError("模拟单篇超时")
            return demo_record(url, titles[url])

        before_messages = len(messages())
        with mock.patch.dict(os.environ, {"DIFFBOT_TOKEN": "fake-token-for-test"}):
            with mock.patch.object(tower, "extract_article", side_effect=fake_extract):
                code, out, err = run_cli(
                    "fetch", existing["source_url"], good_one, bad, good_two, "--by", "codex"
                )
        expect_equal(code, 0, "单篇失败时 fetch 仍应正常结束")
        expect_equal([url for url, _token in calls], [good_one, bad, good_two], "重复 URL 不应交给 extract_article")
        expect(all(token == "fake-token-for-test" for _url, token in calls), "fetch 应把环境变量里的 token 传给 extract_article", True, calls)

        news = tower.load_news()
        expect_equal([record["source_url"] for record in news], [existing["source_url"], good_one, good_two], "news.jsonl 应保留旧文并追加新文")
        expect_equal([record["title"] for record in news[1:]], ["新文章甲", "新文章乙"], "news.jsonl 新文标题")

        errors = read_jsonl(tower.NEWS_ERRORS)
        expect_equal(len(errors), 1, "news_errors.jsonl 应有 1 条失败记录")
        expect_equal(errors[0]["url"], bad, "失败记录 URL")
        expect_in("模拟单篇超时", errors[0]["reason"], "失败记录原因")
        expect_equal(errors[0]["by"], "codex", "失败记录记录的 by")

        new_messages = messages()[before_messages:]
        expect_equal(len(new_messages), 1, "fetch 成功应只 post 一条汇总消息")
        msg = new_messages[0]
        expect_equal(msg["from"], "codex", "fetch 汇总消息发送者")
        expect_equal(msg["to"], "all", "fetch 汇总消息接收者")
        expect_equal(msg["type"], "status", "fetch 汇总消息 type")
        expect_in("抓了 2 篇", msg["text"], "fetch 汇总消息篇数")
        expect_in("新文章甲", msg["text"], "fetch 汇总消息标题列表甲")
        expect_in("新文章乙", msg["text"], "fetch 汇总消息标题列表乙")
        expect_in("跳过重复 URL", out, "重复 URL 提示")
        expect_in("成功 2 篇", out, "fetch 成功汇总")
        expect_in("失败 1 篇", out, "fetch 失败汇总")
        expect_in("跳过重复 1 篇", out, "fetch 跳过汇总")
        expect_in("模拟单篇超时", err, "单篇失败原因输出")

        all_text = out + err + tower.NEWS.read_text(encoding="utf-8") + tower.NEWS_ERRORS.read_text(encoding="utf-8")
        expect("fake-token-for-test" not in all_text, "token 不应出现在输出或日志", "不出现 token", "发现 token")


@case
def test_fetch_requires_env_token():
    with Sandbox():
        with mock.patch.object(tower, "extract_article", side_effect=AssertionError("不应联网")) as fake:
            code, out, err = run_cli("fetch", "https://example.com/a")
        expect(code != 0, "缺少 DIFFBOT_TOKEN 应非 0 退出", "非 0", code)
        expect_in("DIFFBOT_TOKEN", err, "缺少 token 的报错应点名环境变量")
        expect_in("环境变量", err, "缺少 token 的报错应说明环境变量")
        expect_in("$env:DIFFBOT_TOKEN", err, "缺少 token 的报错应给出设置命令")
        expect_equal(fake.called, False, "缺少 token 时不应调用 extract_article")
        expect(not tower.NEWS.exists(), "缺少 token 时不应创建 news.jsonl", "不存在", tower.NEWS.exists())


@case
def test_fetch_redacts_token_in_errors():
    with Sandbox():
        secret = "not-a-real-secret-token-123"
        bad = "https://example.com/secret"

        def leaky_extract(url, token):
            raise RuntimeError(
                f"GET https://api.diffbot.com/v3/article?token={token}&url={url} failed"
            )

        with mock.patch.dict(os.environ, {"DIFFBOT_TOKEN": secret}):
            with mock.patch.object(tower, "extract_article", side_effect=leaky_extract):
                code, out, err = run_cli("fetch", bad)
        expect_equal(code, 0, "全部失败时 fetch 应汇总而不是崩溃")
        errors = read_jsonl(tower.NEWS_ERRORS)
        expect_equal(len(errors), 1, "失败记录条数")
        expect_equal(errors[0]["url"], bad, "失败记录 URL")
        expect_in("[已隐藏]", errors[0]["reason"], "失败原因应打码 token")
        combined = out + err + tower.NEWS_ERRORS.read_text(encoding="utf-8")
        expect(secret not in combined, "报错和错误日志不应泄露 token", "不出现 token", "发现 token")
        expect_in("失败 1 篇", out, "全失败汇总")


@case
def test_patrol_shows_lease_reclaim_and_news():
    with Sandbox():
        live_id = add_task("正在施工的任务", owner="codex")
        code, out, err = run_cli("task-move", live_id, "doing", "--by", "codex", "--lease-minutes", "45")
        expect_equal(code, 0, "认领 live 任务")
        expired_id = add_task("即将过期的任务", owner="opencode")
        code, out, err = run_cli("task-move", expired_id, "doing", "--by", "opencode")
        expect_equal(code, 0, "认领 expired 任务")
        set_lease_past(expired_id)
        write_news([
            demo_record("https://example.com/news1", "新闻一"),
            demo_record("https://example.com/news2", "新闻二"),
            demo_record("https://example.com/news3", "新闻三"),
            demo_record("https://example.com/news4", "新闻四"),
        ])

        code, out, err = run_cli("patrol")
        expect_equal(code, 0, "patrol 退出码")
        expect_in("【本次自动回收】", out, "patrol 开头应单列本次回收")
        expect(out.index("【本次自动回收】") < out.index("[todo]"), "回收段落应位于状态列表之前", "在 [todo] 前", out)
        expect_in("lease 过期自动退回（第 1 次），原认领者 opencode", out, "patrol 显示回收原因")
        expect_match(r"codex 持有，lease 剩 \d+ 分钟", out, "patrol 显示认领者与剩余分钟")
        expect_in("[新闻池] 共 4 篇。最近 3 篇：", out, "patrol 显示新闻池总数")
        for title in ("新闻二", "新闻三", "新闻四"):
            expect_in(title, out, f"patrol 显示最近 3 篇标题 {title}")
        expect("新闻一" not in out, "patrol 新闻摘要只列最近 3 篇", "不出现新闻一", out)
        expect_equal(get_task(expired_id)["status"], "todo", "patrol 前应自动 sweep")
        expect_equal(get_task(live_id)["status"], "doing", "patrol 不应回收未过期任务")


@case
def test_board_shows_lease_badge_news_and_sweeps():
    with Sandbox():
        live_id = add_task("正在施工的任务", owner="codex")
        code, out, err = run_cli("task-move", live_id, "doing", "--by", "codex", "--lease-minutes", "45")
        expect_equal(code, 0, "认领 live 任务")
        live_lease = get_task(live_id)["lease_expires_at"]
        expired_id = add_task("被退回的任务", owner="opencode")
        code, out, err = run_cli("task-move", expired_id, "doing", "--by", "opencode")
        expect_equal(code, 0, "认领 expired 任务")
        set_lease_past(expired_id)

        records = []
        for index in range(1, 12):
            record = demo_record(f"https://example.com/news{index:02d}", f"新闻{index:02d}")
            record["fetched_at"] = f"2026-12-30T01:{index:02d}:00-08:00"
            records.append(record)
        write_news(records)

        code, out, err = run_cli("board")
        expect_equal(code, 0, "board 退出码")
        board_text = tower.BOARD.read_text(encoding="utf-8")
        expect_in("认领者 codex", board_text, "doing 卡片显示认领者")
        expect_in(f"lease 到期 {live_lease}", board_text, "doing 卡片显示 lease 到期时间")
        expect_in("已退回 1 次", board_text, "reclaim_count > 0 显示退回徽标")
        expect_in("新闻池", board_text, "看板底部新闻池区块")
        expect(board_text.index('class="news"') > board_text.index('class="room"'), "新闻池应在会议室区块之后", "位于底部", board_text)
        for index in range(2, 12):
            expect_in(f"新闻{index:02d}", board_text, f"新闻池显示最近 10 篇中的新闻{index:02d}")
        expect("新闻01" not in board_text, "新闻池只显示最近 10 篇", "不出现新闻01", board_text)
        expect_in("Example", board_text, "新闻池显示来源站")
        expect_in("2026-12-30T01:11:00-08:00", board_text, "新闻池显示抓取时间")
        expect_equal(get_task(expired_id)["status"], "todo", "board 前应自动 sweep")
        expect_equal(get_task(expired_id)["reclaim_count"], 1, "board 自动 sweep 后的回收次数")
        todo_pos = board_text.index("<h2>待领</h2>")
        expired_pos = board_text.index("被退回的任务")
        doing_pos = board_text.index("<h2>施工中</h2>")
        expect(todo_pos < expired_pos < doing_pos, "过期任务应出现在待领栏", "待领栏内", board_text[todo_pos:doing_pos])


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

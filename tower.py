#!/usr/bin/env python3
"""Tower v0.4 - a local meeting room + task board + dispatcher for agents.

Pure Python standard library. No API keys are stored here: each agent keeps
its own login/key in its own tool. This program only coordinates messages,
tasks, leases and decision gates through files in ./data next to this script.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import adapters
import diffbot_extract

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MESSAGES = DATA / "messages.jsonl"
TASKS = DATA / "tasks.json"
NEWS = DATA / "news.jsonl"
NEWS_ERRORS = DATA / "news_errors.jsonl"
BOARD = ROOT / "board.html"

DEFAULT_LEASE_MINUTES = 30
MAX_RECLAIMS = 3
DISPATCH_HEARTBEAT_SECONDS = 60
DISPATCH_EXTRA_LEASE_SECONDS = 5 * 60
TASK_DEFAULTS = {
    "claimed_by": "",
    "claimed_at": "",
    "lease_expires_at": "",
    "reclaim_count": 0,
}

SEATS = [
    ("lizzil", "拍板席", "只在关键节点决定"),
    ("amani", "塔台席", "拆任务、巡场、验收"),
    ("codex", "施工席", "主力编码与改稿"),
    ("opencode", "施工席", "OpenCode + ChatECNU / 国产模型"),
    ("devin", "云端施工席（待命）", "云端异步干活、交 PR；1月2日兑换30天额度后启用"),
    ("vibe", "施工席", "Mistral Vibe 本地 CLI，Free 套餐"),
    ("eduwork", "旁听席", "GUI 应用，暂由人工转达"),
]
STATUSES = ["todo", "doing", "blocked", "awaiting_decision", "done"]


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_time(value: str) -> datetime:
    """把 ISO 时间解析成带时区的 datetime；旧数据若是 naive 时间按本机时区补齐。"""
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def lease_deadline(minutes: int, start: str | None = None) -> str:
    base = parse_time(start or now())
    return (base + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def lease_deadline_seconds(seconds: int, start: str | None = None) -> str:
    base = parse_time(start or now())
    return (base + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def fill_task_defaults(task: dict) -> dict:
    """兼容旧 tasks.json：缺 lease 字段时按默认值补齐。"""
    for key, default in TASK_DEFAULTS.items():
        if task.get(key) is None:
            task[key] = default
    if not isinstance(task.get("reclaim_count"), int):
        try:
            task["reclaim_count"] = int(task["reclaim_count"])
        except (TypeError, ValueError):
            task["reclaim_count"] = 0
    if not isinstance(task.get("history"), list):
        task["history"] = []
    return task


def clear_claim(task: dict) -> None:
    task["claimed_by"] = ""
    task["claimed_at"] = ""
    task["lease_expires_at"] = ""


def claim_task(task: dict, who: str, lease_minutes: int, stamp: str) -> None:
    task["claimed_by"] = who
    task["claimed_at"] = stamp
    task["lease_expires_at"] = lease_deadline(lease_minutes, stamp)


def create_text_file(path: Path, text: str) -> None:
    """原子创建初始文件：先写临时文件，再用 os.replace 落位。"""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def ensure() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if not MESSAGES.exists():
        create_text_file(MESSAGES, "")
    if not TASKS.exists():
        create_text_file(TASKS, "[]\n")


def load_tasks() -> list[dict]:
    ensure()
    tasks = json.loads(TASKS.read_text(encoding="utf-8"))
    for task in tasks:
        fill_task_defaults(task)
    return tasks


def save_tasks(tasks: list[dict]) -> None:
    ensure()
    for task in tasks:
        fill_task_defaults(task)
    tmp = TASKS.with_suffix(".tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, TASKS)


def load_messages() -> list[dict]:
    ensure()
    out = []
    for line in MESSAGES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def load_news() -> list[dict]:
    """读取新闻池；坏行跳过，避免一条记录损坏拖垮 patrol/board。"""
    ensure()
    if not NEWS.exists():
        return []
    out = []
    for line in NEWS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def append_jsonl(path: Path, record: dict) -> None:
    ensure()
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def extract_article(url: str, token: str) -> dict:
    """薄封装 Diffbot 抓取，便于测试替换；token 只传给底层模块。"""
    return diffbot_extract.extract_article(url, token)


def post(sender: str, to: str, kind: str, text: str, task_id: str = "") -> dict:
    ensure()
    msg = {
        "id": uuid.uuid4().hex[:8],
        "time": now(),
        "from": sender,
        "to": to,
        "type": kind,
        "task_id": task_id,
        "text": text,
    }
    with MESSAGES.open("a", encoding="utf-8") as f:
        f.write(json.dumps(msg, ensure_ascii=False) + "\n")
    return msg


def find_task(tasks: list[dict], task_id: str) -> dict:
    for t in tasks:
        if t["id"] == task_id:
            return t
    raise SystemExit(f"找不到任务 {task_id}，先跑 patrol 看现有编号。")


def cmd_init(_args) -> None:
    ensure()
    print(f"塔台数据目录已就绪：{DATA}")


def cmd_post(args) -> None:
    msg = post(args.sender, args.to, args.type, args.text, args.task or "")
    print(f"已发到会议室 [{msg['id']}] {args.sender} -> {args.to}: {args.text}")


def cmd_task_add(args) -> None:
    tasks = load_tasks()
    task = {
        "id": "T" + uuid.uuid4().hex[:6],
        "title": args.title,
        "owner": args.owner,
        "brief": args.brief,
        "gate": args.gate or "",
        "status": "todo",
        "claimed_by": "",
        "claimed_at": "",
        "lease_expires_at": "",
        "reclaim_count": 0,
        "created": now(),
        "updated": now(),
        "history": [{"time": now(), "by": args.by, "note": "任务创建"}],
    }
    tasks.append(task)
    save_tasks(tasks)
    post(args.by, args.owner, "task", f"新任务 {task['id']}：{args.title}。{args.brief}", task["id"])
    print(f"已创建 {task['id']}：{args.title}（负责人 {args.owner}）")


def cmd_task_move(args) -> None:
    tasks = load_tasks()
    task = find_task(tasks, args.id)
    stamp = now()
    task["status"] = args.status
    task["updated"] = stamp
    if args.status == "doing":
        claim_task(task, args.by, args.lease_minutes, stamp)
    else:
        clear_claim(task)
    task["history"].append({"time": stamp, "by": args.by, "note": args.note or args.status})
    save_tasks(tasks)
    post(args.by, "all", "status", f"{args.id} -> {args.status}。{args.note or ''}".strip(), args.id)
    print(f"{args.id} 已更新为 {args.status}")


def cmd_decide(args) -> None:
    tasks = load_tasks()
    task = find_task(tasks, args.id)
    task["status"] = "todo" if args.decision == "approve" else "blocked"
    if task["status"] != "doing":
        clear_claim(task)
    task["updated"] = now()
    note = f"拍板：{args.decision}。{args.note or ''}".strip()
    task["history"].append({"time": now(), "by": args.by, "note": note})
    save_tasks(tasks)
    post(args.by, task["owner"], "decision", f"{args.id} {note}", args.id)
    print(f"{args.id} 已拍板：{args.decision}，状态 {task['status']}")


def cmd_heartbeat(args) -> None:
    tasks = load_tasks()
    task = find_task(tasks, args.id)
    holder = str(task.get("claimed_by") or "")
    if task.get("status") != "doing" or not holder:
        raise SystemExit(f"任务 {args.id} 当前未被认领（状态 {task.get('status')}），无法续租。")
    if holder != args.by:
        raise SystemExit(f"任务 {args.id} 当前由 {holder} 持有，{args.by} 不能续租。")
    stamp = now()
    task["lease_expires_at"] = lease_deadline(args.lease_minutes, stamp)
    task["updated"] = stamp
    task["history"].append({
        "time": stamp,
        "by": args.by,
        "note": f"heartbeat 续租 {args.lease_minutes} 分钟，lease 至 {task['lease_expires_at']}",
    })
    save_tasks(tasks)
    print(f"{args.id} 已续租 {args.lease_minutes} 分钟，lease 至 {task['lease_expires_at']}")


def sweep_expired(tasks: list[dict]) -> list[dict]:
    """回收 lease 过期的 doing 任务，原地修改 tasks 并返回本次被回收的任务。"""
    reclaimed = []
    current = parse_time(now())
    for task in tasks:
        fill_task_defaults(task)
        if task.get("status") != "doing":
            continue
        lease = task.get("lease_expires_at") or ""
        if not lease:
            continue
        try:
            expires = parse_time(lease)
        except (TypeError, ValueError):
            continue
        if expires > current:
            continue
        holder = str(task.get("claimed_by") or "").strip() or "未知认领者"
        task["reclaim_count"] = int(task.get("reclaim_count") or 0) + 1
        count = task["reclaim_count"]
        stamp = now()
        task["updated"] = stamp
        clear_claim(task)
        if count < MAX_RECLAIMS:
            task["status"] = "todo"
            task["history"].append({
                "time": stamp,
                "by": "tower",
                "note": f"lease 过期自动退回（第 {count} 次），原认领者 {holder}",
            })
            post(
                "tower",
                "all",
                "status",
                f"任务 {task['id']}「{task['title']}」lease 过期，已自动退回 todo（第 {count} 次），原认领者 {holder}。",
                task["id"],
            )
        else:
            task["status"] = "blocked"
            task["history"].append({
                "time": stamp,
                "by": "tower",
                "note": "退回 3 次仍无人完成，标记 blocked 等人工处理",
            })
            post(
                "tower",
                "lizzil",
                "alert",
                f"@lizzil 任务 {task['id']}「{task['title']}」退回 3 次仍无人完成（最后认领者 {holder}），已标记 blocked，请人工处理。",
                task["id"],
            )
        reclaimed.append(task)
    return reclaimed


def cmd_sweep(_args) -> None:
    tasks = load_tasks()
    reclaimed = sweep_expired(tasks)
    if not reclaimed:
        print("无过期任务")
        return
    save_tasks(tasks)
    print(f"已回收 {len(reclaimed)} 个过期任务：")
    for task in reclaimed:
        if task["status"] == "blocked":
            print(f"  {task['id']} {task['title']} -> blocked（已退回 {task['reclaim_count']} 次，等人工处理）")
        else:
            print(f"  {task['id']} {task['title']} -> todo（第 {task['reclaim_count']} 次）")


def lease_remaining_minutes(task: dict) -> int | None:
    lease = task.get("lease_expires_at") or ""
    if not lease:
        return None
    try:
        expires = parse_time(lease)
    except (TypeError, ValueError):
        return None
    seconds = (expires - parse_time(now())).total_seconds()
    return max(0, math.ceil(seconds / 60))


def cmd_patrol(_args) -> None:
    tasks = load_tasks()
    reclaimed = sweep_expired(tasks)
    if reclaimed:
        save_tasks(tasks)
    msgs = load_messages()
    print("=== Amani 巡场简报 ===")
    if reclaimed:
        print("\n【本次自动回收】")
        for task in reclaimed:
            note = task["history"][-1]["note"] if task.get("history") else ""
            print(f"  {task['id']} {task['title']}：{note}")
    for status in STATUSES:
        items = [t for t in tasks if t["status"] == status]
        print(f"\n[{status}] {len(items)}")
        for t in items:
            gate = f" | 决策门：{t['gate']}" if t.get("gate") else ""
            lease_info = ""
            if status == "doing":
                holder = str(t.get("claimed_by") or "").strip()
                lease = t.get("lease_expires_at") or ""
                remaining = lease_remaining_minutes(t)
                if holder and lease and remaining is not None:
                    lease_info = f" | {holder} 持有，lease 剩 {remaining} 分钟"
                elif lease and remaining is not None:
                    lease_info = f" | 未认领，lease 剩 {remaining} 分钟"
                elif holder:
                    lease_info = f" | {holder} 持有，lease 未设置"
                else:
                    lease_info = " | 未认领（无 lease）"
            print(f"  {t['id']} {t['title']}（{t['owner']}）{gate}{lease_info}")
    mine = [m for m in msgs if m["to"] in ("amani", "all")][-8:]
    print("\n[最近发给塔台/全体的消息]")
    for m in mine:
        print(f"  {m['time']} {m['from']} -> {m['to']}: {m['text']}")
    news = load_news()
    print(f"\n[新闻池] 共 {len(news)} 篇。最近 3 篇：")
    if news:
        for record in news[-3:]:
            print(f"  - {record.get('title') or '（无标题）'}")
    else:
        print("  （暂无）")


def esc(x: object) -> str:
    return html.escape(str(x), quote=True)


def news_site(record: dict) -> str:
    site = str(record.get("site") or "").strip()
    if site:
        return site
    try:
        host = urllib.parse.urlparse(str(record.get("source_url") or "")).netloc
    except ValueError:
        host = ""
    return host or "未知来源"


def cmd_board(_args) -> None:
    tasks = load_tasks()
    reclaimed = sweep_expired(tasks)
    if reclaimed:
        save_tasks(tasks)
    msgs = load_messages()[-40:]
    news = load_news()
    seats = "".join(
        f'<div class="seat"><b>{esc(name)}</b><span>{esc(role)}</span><small>{esc(note)}</small></div>'
        for name, role, note in SEATS
    )
    cols = ""
    labels = {"todo": "待领", "doing": "施工中", "blocked": "卡住", "awaiting_decision": "等拍板", "done": "验收完"}
    for status in STATUSES:
        cards = ""
        for t in [x for x in tasks if x["status"] == status]:
            gate = f'<p class="gate">决策门：{esc(t["gate"])}</p>' if t.get("gate") else ""
            lease_card = ""
            if status == "doing":
                holder = str(t.get("claimed_by") or "").strip() or "未认领"
                lease_at = t.get("lease_expires_at") or "未设置"
                lease_card = f'<p class="lease">认领者 {esc(holder)} · lease 到期 {esc(lease_at)}</p>'
            reclaims = int(t.get("reclaim_count") or 0)
            badge = f'<span class="badge">已退回 {reclaims} 次</span>' if reclaims > 0 else ""
            cards += (
                f'<article><code>{esc(t["id"])}</code>{badge}<h3>{esc(t["title"])}</h3>'
                f'<p>{esc(t["brief"])}</p>{gate}{lease_card}<small>负责人 {esc(t["owner"])}</small></article>'
            )
        cols += f'<section class="col"><h2>{labels[status]}</h2>{cards or "<p class=empty>空</p>"}</section>'
    stream = "".join(
        f'<li><time>{esc(m["time"][11:19])}</time><b>{esc(m["from"])}</b> → {esc(m["to"])}'
        f'<em>{esc(m["type"])}</em><p>{esc(m["text"])}</p></li>'
        for m in reversed(msgs)
    )
    news_rows = "".join(
        f'<li><b>{esc(n.get("title") or "（无标题）")}</b>'
        f'<span>{esc(news_site(n))}</span><time>{esc(n.get("fetched_at") or "")}</time></li>'
        for n in reversed(news[-10:])
    )
    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>塔台 · 多 Agent 会议室</title>
<style>
body{{margin:0;background:#10131a;color:#edf0f7;font-family:system-ui,'Microsoft YaHei',sans-serif}}
header{{padding:28px 32px 10px}} h1{{margin:0;font-size:30px}} header p{{color:#9aa6bd}}
.seats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;padding:16px 32px}}
.seat{{background:#1a2030;border:1px solid #2b3550;border-radius:14px;padding:14px}}
.seat b{{display:block;font-size:18px}} .seat span{{color:#8fd0ff}} .seat small{{display:block;color:#9aa6bd;margin-top:6px}}
.board{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;padding:10px 32px}}
.col{{background:#151a27;border-radius:14px;padding:12px;min-height:130px}} .col h2{{font-size:15px;color:#c7d2ea}}
article{{background:#20283c;border-radius:10px;padding:11px;margin:10px 0}} article h3{{margin:5px 0;font-size:16px}}
article p{{color:#c7d2ea;font-size:13px;line-height:1.55}} code{{color:#ffd479}} .gate{{color:#ffb3b3!important}}
.lease{{color:#8fd0ff!important;font-size:12px}} .badge{{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:999px;background:#49314a;color:#ffb3d9;font-size:11px;vertical-align:middle}}
.empty{{color:#66738d}} .room{{padding:10px 32px 34px}} ul{{list-style:none;padding:0}}
li{{border-left:3px solid #35507e;background:#151a27;margin:8px 0;padding:10px 14px;border-radius:0 10px 10px 0}}
time,em{{color:#8b98b3;font-style:normal;margin-right:8px}} li p{{margin:5px 0 0;color:#dbe4f5}}
.news{{padding:0 32px 34px}} .news h2{{font-size:20px}} .news li b{{display:block}}
.news li span{{color:#8fd0ff;font-size:12px;margin-right:10px}} .news li time{{font-size:12px}}
</style></head><body>
<header><h1>塔台 · 多 Agent 会议室</h1><p>Amani 坐塔台席巡场验收；各 agent 在施工席干活；lizzil 只在决策门拍板。更新于 {esc(now())}</p></header>
<div class="seats">{seats}</div><main class="board">{cols}</main>
<section class="room"><h2>会议室</h2><ul>{stream or '<li>还没有消息</li>'}</ul></section>
<section class="news"><h2>新闻池</h2><ul>{news_rows or '<li class=empty>暂无新闻</li>'}</ul></section>
</body></html>"""
    BOARD.parent.mkdir(parents=True, exist_ok=True)
    tmp = BOARD.with_suffix(".tmp")
    tmp.write_text(doc, encoding="utf-8")
    os.replace(tmp, BOARD)
    print(f"看板已生成：{BOARD}")


def cmd_demo(_args) -> None:
    ensure()
    if load_tasks() or load_messages():
        print("已有数据，demo 不覆盖。想重演请先备份再清空 data/。")
        return
    post("amani", "all", "meeting", "【演示】塔台开会：今天只验证消息、任务和决策门三条通道。")
    tasks = load_tasks()
    demo = [
        ("核对 PPT 样稿第 2 页", "codex", "只查文字重叠与溢出，结论带页码回会议室。", ""),
        ("整理 ChatECNU 配额用法", "opencode", "用 ecnu-plus 跑小活，max 留给硬任务；不把 key 写进塔台。", ""),
        ("决定首个真实试验任务", "amani", "从 PPT 单流程里挑一个低风险环节试跑。", "lizzil 选 PPT 质检还是资料整理"),
    ]
    ids = []
    for title, owner, brief, gate in demo:
        t = {"id": "T" + uuid.uuid4().hex[:6], "title": title, "owner": owner, "brief": brief,
             "gate": gate, "status": "awaiting_decision" if gate else "todo",
             "claimed_by": "", "claimed_at": "", "lease_expires_at": "", "reclaim_count": 0,
             "created": now(), "updated": now(),
             "history": [{"time": now(), "by": "amani", "note": "演示任务"}]}
        tasks.append(t); ids.append(t["id"])
    save_tasks(tasks)
    post("codex", "amani", "status", "【演示】收到，我先领质检任务，跑完把证据发回。", ids[0])
    post("opencode", "amani", "status", "【演示】收到，学校模型这边我用 plus 档。", ids[1])
    post("amani", "lizzil", "decision", f"【演示】{ids[2]} 需要你拍板，其余不用你转交。", ids[2])
    cmd_board(_args)
    print("演示数据已写入（全部标注【演示】），打开 board.html 看效果。")


def safe_fetch_reason(exc: Exception, token: str) -> str:
    """生成可写入错误日志的失败原因，确保 token 不会出现在任何输出里。"""
    text = str(exc).strip() or exc.__class__.__name__
    if token:
        variants = {
            token,
            urllib.parse.quote(token, safe=""),
            urllib.parse.quote_plus(token),
        }
        for variant in sorted(variants, key=len, reverse=True):
            if variant:
                text = text.replace(variant, "[已隐藏]")
    text = re.sub(r"(?i)(token=)[^&\s]+", r"\1[已隐藏]", text)
    return " ".join(text.split())[:500]


def cmd_fetch(args) -> None:
    token = os.environ.get("DIFFBOT_TOKEN", "").strip()
    if not token:
        print("未设置环境变量 DIFFBOT_TOKEN，无法抓取。请先在终端设置后再运行 fetch：", file=sys.stderr)
        print('  PowerShell: $env:DIFFBOT_TOKEN = "你的Diffbot令牌"', file=sys.stderr)
        print("请勿把 token 贴进聊天或代码，也不要写入塔台文件。", file=sys.stderr)
        raise SystemExit(2)

    known = {str(record.get("source_url")) for record in load_news() if record.get("source_url")}
    fetched = []
    failed = 0
    skipped = 0
    for url in args.urls:
        if url in known:
            skipped += 1
            print(f"跳过重复 URL：{url}（news.jsonl 已有相同 source_url）")
            continue
        try:
            record = extract_article(url, token)
            if not isinstance(record, dict):
                raise ValueError("extract_article 返回结果不是 JSON 对象")
            if not record.get("source_url"):
                record["source_url"] = url
            source_url = str(record["source_url"])
            if source_url in known:
                skipped += 1
                print(f"跳过重复 URL：{url}（归一化后的 source_url 已存在）")
                continue
            append_jsonl(NEWS, record)
            known.add(source_url)
            fetched.append(record)
            print(f"已抓取：{record.get('title') or '（无标题）'}（{source_url}）")
        except Exception as exc:
            failed += 1
            reason = safe_fetch_reason(exc, token)
            append_jsonl(NEWS_ERRORS, {
                "time": now(),
                "url": url,
                "reason": reason,
                "by": args.by,
            })
            print(f"抓取失败：{url}；原因：{reason}", file=sys.stderr)

    if fetched:
        titles = "；".join(str(record.get("title") or "（无标题）") for record in fetched)
        post(args.by, "all", "status", f"抓取完成：抓了 {len(fetched)} 篇。标题：{titles}", "")
    print(f"fetch 汇总：成功 {len(fetched)} 篇，失败 {failed} 篇，跳过重复 {skipped} 篇。")


def _clip_tail(value: object, limit: int = 2000) -> str:
    text = str(value or "")
    return text[-limit:] if limit else ""


def _one_line(value: object, limit: int = 300) -> str:
    return " ".join(str(value or "").split()).strip()[:limit]


def _adapter_failure(seat: str, error: str) -> dict:
    return {
        "ok": False,
        "seat": seat,
        "exit_code": None,
        "stdout_tail": "",
        "stderr_tail": "",
        "duration_s": 0.0,
        "error": error,
    }


def _normalise_adapter_result(seat: str, raw: object) -> dict:
    """把适配器返回统一成固定字段，避免测试替身/异常返回值把命令打崩。"""
    if not isinstance(raw, dict):
        return _adapter_failure(seat, "dispatch 适配器没有返回结果字典")
    try:
        duration_s = float(raw.get("duration_s") or 0.0)
    except (TypeError, ValueError):
        duration_s = 0.0
    return {
        "ok": bool(raw.get("ok")),
        "seat": str(raw.get("seat") or seat),
        "exit_code": raw.get("exit_code"),
        "stdout_tail": _clip_tail(raw.get("stdout_tail")),
        "stderr_tail": _clip_tail(raw.get("stderr_tail")),
        "duration_s": duration_s,
        "error": str(raw.get("error") or ""),
    }


def _auto_dispatch_heartbeat(task_id: str, holder: str, lease_seconds: int) -> bool:
    """派活线程运行期间自动续租；任务已被改动时安静退出。"""
    try:
        tasks = load_tasks()
        task = next((t for t in tasks if t.get("id") == task_id), None)
        if task is None or task.get("status") != "doing":
            return False
        if str(task.get("claimed_by") or "") != holder:
            return False
        stamp = now()
        task["lease_expires_at"] = lease_deadline_seconds(lease_seconds, stamp)
        task["updated"] = stamp
        task["history"].append({
            "time": stamp,
            "by": "tower",
            "note": f"dispatch 自动 heartbeat 续租，lease 至 {task['lease_expires_at']}",
        })
        save_tasks(tasks)
        return True
    except Exception:
        return False


def _run_adapter_with_heartbeat(
    task_id: str,
    seat: str,
    brief: str,
    workdir: str,
    timeout_s: int,
    lease_seconds: int,
) -> dict:
    """在后台线程跑外部适配器，主线程分段等并每 60 秒续租。"""
    holder: dict = {}

    def invoke() -> None:
        try:
            holder["result"] = adapters.dispatch(seat, brief, workdir, timeout_s)
        except BaseException as exc:  # 子代理绝不能让塔台进程崩掉
            holder["exc"] = exc

    worker = threading.Thread(
        target=invoke,
        name=f"tower-dispatch-{task_id}",
        daemon=True,
    )
    worker.start()
    while worker.is_alive():
        worker.join(DISPATCH_HEARTBEAT_SECONDS)
        if worker.is_alive():
            _auto_dispatch_heartbeat(task_id, seat, lease_seconds)
    worker.join()

    if "exc" in holder:
        exc = holder["exc"]
        if isinstance(exc, subprocess.TimeoutExpired):
            return _adapter_failure(seat, "timeout")
        return _adapter_failure(seat, f"dispatch 适配器异常：{exc.__class__.__name__}: {exc}")
    return _normalise_adapter_result(seat, holder.get("result"))


def run_dispatch_for_task(task_id: str, timeout_s: int) -> dict:
    """认领并执行一个任务，返回结果；状态校验失败抛 SystemExit。"""
    tasks = load_tasks()
    task = find_task(tasks, task_id)
    if task.get("status") not in ("todo", "doing"):
        raise SystemExit(
            f"任务 {task_id} 当前状态 {task.get('status')}，只有 todo/doing 可以派活。"
        )
    owner = str(task.get("owner") or "")
    brief = str(task.get("brief") or "")
    title = str(task.get("title") or "")
    lease_seconds = int(timeout_s) + DISPATCH_EXTRA_LEASE_SECONDS
    stamp = now()
    task["status"] = "doing"
    task["claimed_by"] = owner
    task["claimed_at"] = stamp
    task["lease_expires_at"] = lease_deadline_seconds(lease_seconds, stamp)
    task["updated"] = stamp
    task["history"].append({
        "time": stamp,
        "by": "tower",
        "note": f"dispatch 自动认领，lease 至 {task['lease_expires_at']}",
    })
    save_tasks(tasks)

    result = _run_adapter_with_heartbeat(
        task_id,
        owner,
        brief,
        str(ROOT),
        timeout_s,
        lease_seconds,
    )
    ok = bool(result["ok"])
    error = str(result["error"] or "")
    stdout_tail = result["stdout_tail"]
    stderr_tail = result["stderr_tail"]
    exit_code = result["exit_code"]
    duration_s = float(result["duration_s"])
    reason = error or "未知错误"

    tasks = load_tasks()
    task = find_task(tasks, task_id)
    stamp = now()
    task["updated"] = stamp
    clear_claim(task)

    if ok:
        task["status"] = "awaiting_decision"
        summary = _one_line(stdout_tail, 300) or "（无输出）"
        task["history"].append({
            "time": stamp,
            "by": "tower",
            "note": (
                f"dispatch 成功：{owner} exit={exit_code}，耗时 {duration_s:.2f}s。"
                f"结果摘要：{summary}；等待 Amani 验收"
            ),
        })
        save_tasks(tasks)
        output = stdout_tail[:500] or "（无输出）"
        post(
            "tower",
            "amani",
            "status",
            (
                f"任务 {task_id}「{title}」已由 {owner} 跑完（exit {exit_code}，"
                f"耗时 {duration_s:.2f}s），请 Amani 验收。\n输出前 500 字符：\n{output}"
            ),
            task_id,
        )
    else:
        task["status"] = "todo"
        detail = _one_line(stderr_tail or stdout_tail, 300)
        note = f"dispatch 失败：{reason}"
        if detail:
            note += f"。输出摘要：{detail}"
        task["history"].append({"time": stamp, "by": "tower", "note": note})
        save_tasks(tasks)
        text = f"任务 {task_id}「{title}」派给 {owner} 失败：{reason}，已退回 todo，等待重试。"
        if detail:
            text += f"\n输出摘要：{detail}"
        post("tower", "all", "status", text, task_id)

    return {
        "task_id": task_id,
        "ok": ok,
        "status": task["status"],
        "title": title,
        "owner": owner,
        "error": "" if ok else reason,
        "exit_code": exit_code,
        "duration_s": duration_s,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }


def _created_key(task: dict) -> float:
    """run-queue 排序键：真实解析 created；缺失/坏值放最后。"""
    try:
        return parse_time(str(task.get("created") or "")).timestamp()
    except (TypeError, ValueError):
        return float("inf")


def cmd_dispatch(args) -> None:
    outcome = run_dispatch_for_task(args.id, args.timeout)
    if outcome["ok"]:
        print(
            f"{args.id} 派活成功：{outcome['owner']} 已跑完，"
            "转 awaiting_decision，等待 Amani 验收。"
        )
    else:
        print(f"{args.id} 派活失败：{outcome['error'] or '未知错误'}，已退回 todo。")


def cmd_run_queue(args) -> None:
    tasks = load_tasks()
    gated = [
        t for t in tasks
        if t.get("status") == "todo" and str(t.get("gate") or "").strip()
    ]
    candidates = [
        t for t in tasks
        if t.get("status") == "todo" and not str(t.get("gate") or "").strip()
    ]
    candidates.sort(key=_created_key)
    selected = candidates[: args.max]
    print(
        f"run-queue：候选 {len(candidates)} 个，本次派发 {len(selected)} 个；"
        f"跳过有 gate 的 todo 任务 {len(gated)} 个。"
    )
    passed = 0
    failed = 0
    for task in selected:
        task_id = task["id"]
        title = _one_line(task.get("title"), 200)
        try:
            outcome = run_dispatch_for_task(task_id, args.timeout)
        except SystemExit as exc:
            failed += 1
            print(f"  {task_id} {title}：失败（{_one_line(exc, 200)}）")
            continue
        duration_s = float(outcome["duration_s"])
        if outcome["ok"]:
            passed += 1
            print(f"  {task_id} {title}：成功（awaiting_decision，{duration_s:.2f}s）")
        else:
            failed += 1
            reason = _one_line(outcome["error"] or "未知错误", 200)
            print(f"  {task_id} {title}：失败（{reason}，已回 todo，{duration_s:.2f}s）")
    print(
        f"run-queue 汇总：派发 {len(selected)} 个，成功 {passed} 个，失败 {failed} 个；"
        f"因 gate 跳过 {len(gated)} 个。"
    )


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是正整数") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="塔台：多 agent 会议室与任务板")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    q = sub.add_parser("post"); q.add_argument("--from", dest="sender", required=True)
    q.add_argument("--to", default="all"); q.add_argument("--type", default="chat")
    q.add_argument("--task", default=""); q.add_argument("text"); q.set_defaults(fn=cmd_post)
    q = sub.add_parser("task-add"); q.add_argument("title"); q.add_argument("--owner", required=True)
    q.add_argument("--brief", required=True); q.add_argument("--gate", default="")
    q.add_argument("--by", default="amani"); q.set_defaults(fn=cmd_task_add)
    q = sub.add_parser("task-move"); q.add_argument("id"); q.add_argument("status", choices=STATUSES)
    q.add_argument("--by", required=True); q.add_argument("--note", default="")
    q.add_argument("--lease-minutes", type=positive_int, default=DEFAULT_LEASE_MINUTES)
    q.set_defaults(fn=cmd_task_move)
    q = sub.add_parser("heartbeat"); q.add_argument("id"); q.add_argument("--by", required=True)
    q.add_argument("--lease-minutes", type=positive_int, default=DEFAULT_LEASE_MINUTES)
    q.set_defaults(fn=cmd_heartbeat)
    q = sub.add_parser("decide"); q.add_argument("id"); q.add_argument("decision", choices=["approve", "reject"])
    q.add_argument("--by", default="lizzil"); q.add_argument("--note", default=""); q.set_defaults(fn=cmd_decide)
    sub.add_parser("sweep").set_defaults(fn=cmd_sweep)
    sub.add_parser("patrol").set_defaults(fn=cmd_patrol)
    sub.add_parser("board").set_defaults(fn=cmd_board)
    q = sub.add_parser("fetch"); q.add_argument("urls", nargs="+")
    q.add_argument("--by", default="amani"); q.set_defaults(fn=cmd_fetch)
    q = sub.add_parser("dispatch"); q.add_argument("id")
    q.add_argument("--timeout", type=positive_int, default=600)
    q.set_defaults(fn=cmd_dispatch)
    q = sub.add_parser("run-queue")
    q.add_argument("--max", type=positive_int, default=3)
    q.add_argument("--timeout", type=positive_int, default=600)
    q.set_defaults(fn=cmd_run_queue)
    sub.add_parser("demo").set_defaults(fn=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.fn(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Tower MVP v0.2 - a local meeting room + task board for multiple agents.

Pure Python standard library. No API keys are stored here: each agent keeps
its own login/key in its own tool. This program only coordinates messages,
tasks and decision gates through files in ./data next to this script.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MESSAGES = DATA / "messages.jsonl"
TASKS = DATA / "tasks.json"
BOARD = ROOT / "board.html"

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


def ensure() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if not MESSAGES.exists():
        MESSAGES.write_text("", encoding="utf-8")
    if not TASKS.exists():
        TASKS.write_text("[]\n", encoding="utf-8")


def load_tasks() -> list[dict]:
    ensure()
    return json.loads(TASKS.read_text(encoding="utf-8"))


def save_tasks(tasks: list[dict]) -> None:
    ensure()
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
    task["status"] = args.status
    task["updated"] = now()
    task["history"].append({"time": now(), "by": args.by, "note": args.note or args.status})
    save_tasks(tasks)
    post(args.by, "all", "status", f"{args.id} -> {args.status}。{args.note or ''}".strip(), args.id)
    print(f"{args.id} 已更新为 {args.status}")


def cmd_decide(args) -> None:
    tasks = load_tasks()
    task = find_task(tasks, args.id)
    task["status"] = "todo" if args.decision == "approve" else "blocked"
    task["updated"] = now()
    note = f"拍板：{args.decision}。{args.note or ''}".strip()
    task["history"].append({"time": now(), "by": args.by, "note": note})
    save_tasks(tasks)
    post(args.by, task["owner"], "decision", f"{args.id} {note}", args.id)
    print(f"{args.id} 已拍板：{args.decision}，状态 {task['status']}")


def cmd_patrol(_args) -> None:
    tasks = load_tasks()
    msgs = load_messages()
    print("=== Amani 巡场简报 ===")
    for status in STATUSES:
        items = [t for t in tasks if t["status"] == status]
        print(f"\n[{status}] {len(items)}")
        for t in items:
            gate = f" | 决策门：{t['gate']}" if t.get("gate") else ""
            print(f"  {t['id']} {t['title']}（{t['owner']}）{gate}")
    mine = [m for m in msgs if m["to"] in ("amani", "all")][-8:]
    print("\n[最近发给塔台/全体的消息]")
    for m in mine:
        print(f"  {m['time']} {m['from']} -> {m['to']}: {m['text']}")


def esc(x: object) -> str:
    return html.escape(str(x), quote=True)


def cmd_board(_args) -> None:
    tasks = load_tasks()
    msgs = load_messages()[-40:]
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
            cards += (
                f'<article><code>{esc(t["id"])}</code><h3>{esc(t["title"])}</h3>'
                f'<p>{esc(t["brief"])}</p>{gate}<small>负责人 {esc(t["owner"])}</small></article>'
            )
        cols += f'<section class="col"><h2>{labels[status]}</h2>{cards or "<p class=empty>空</p>"}</section>'
    stream = "".join(
        f'<li><time>{esc(m["time"][11:19])}</time><b>{esc(m["from"])}</b> → {esc(m["to"])}'
        f'<em>{esc(m["type"])}</em><p>{esc(m["text"])}</p></li>'
        for m in reversed(msgs)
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
.empty{{color:#66738d}} .room{{padding:10px 32px 34px}} ul{{list-style:none;padding:0}}
li{{border-left:3px solid #35507e;background:#151a27;margin:8px 0;padding:10px 14px;border-radius:0 10px 10px 0}}
time,em{{color:#8b98b3;font-style:normal;margin-right:8px}} li p{{margin:5px 0 0;color:#dbe4f5}}
</style></head><body>
<header><h1>塔台 · 多 Agent 会议室</h1><p>Amani 坐塔台席巡场验收；各 agent 在施工席干活；lizzil 只在决策门拍板。更新于 {esc(now())}</p></header>
<div class="seats">{seats}</div><main class="board">{cols}</main>
<section class="room"><h2>会议室</h2><ul>{stream or '<li>还没有消息</li>'}</ul></section>
</body></html>"""
    BOARD.write_text(doc, encoding="utf-8")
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
             "created": now(), "updated": now(),
             "history": [{"time": now(), "by": "amani", "note": "演示任务"}]}
        tasks.append(t); ids.append(t["id"])
    save_tasks(tasks)
    post("codex", "amani", "status", "【演示】收到，我先领质检任务，跑完把证据发回。", ids[0])
    post("opencode", "amani", "status", "【演示】收到，学校模型这边我用 plus 档。", ids[1])
    post("amani", "lizzil", "decision", f"【演示】{ids[2]} 需要你拍板，其余不用你转交。", ids[2])
    cmd_board(_args)
    print("演示数据已写入（全部标注【演示】），打开 board.html 看效果。")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="塔台 MVP：多 agent 会议室与任务板")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    q = sub.add_parser("post"); q.add_argument("--from", dest="sender", required=True)
    q.add_argument("--to", default="all"); q.add_argument("--type", default="chat")
    q.add_argument("--task", default=""); q.add_argument("text"); q.set_defaults(fn=cmd_post)
    q = sub.add_parser("task-add"); q.add_argument("title"); q.add_argument("--owner", required=True)
    q.add_argument("--brief", required=True); q.add_argument("--gate", default="")
    q.add_argument("--by", default="amani"); q.set_defaults(fn=cmd_task_add)
    q = sub.add_parser("task-move"); q.add_argument("id"); q.add_argument("status", choices=STATUSES)
    q.add_argument("--by", required=True); q.add_argument("--note", default=""); q.set_defaults(fn=cmd_task_move)
    q = sub.add_parser("decide"); q.add_argument("id"); q.add_argument("decision", choices=["approve", "reject"])
    q.add_argument("--by", default="lizzil"); q.add_argument("--note", default=""); q.set_defaults(fn=cmd_decide)
    sub.add_parser("patrol").set_defaults(fn=cmd_patrol)
    sub.add_parser("board").set_defaults(fn=cmd_board)
    sub.add_parser("demo").set_defaults(fn=cmd_demo)
    return p


if __name__ == "__main__":
    args = build_parser().parse_args()
    args.fn(args)

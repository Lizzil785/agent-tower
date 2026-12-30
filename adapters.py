#!/usr/bin/env python3
"""Tower v0.4 施工席适配器。

本模块只做一件事：把任务 brief 交给本机某个施工席 CLI 非交互执行，收回尾部输出。
设计约束：
- 纯标准库；子进程一律列表传参，禁止 shell=True，brief 永远只是 argv 里的一个元素。
- 不读取、不传递任何 API key；子进程继承当前环境，由各 CLI 自己管理登录。
- 命令不存在或 --help 核实失败时返回 ok=False 并说明原因，不抛异常、不假装成功。
- 超时强制结束子进程并返回 ok=False、error="timeout"。
- 中文错误信息，风格与 tower.py 一致。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

# 塔台根目录（本文件所在目录），相对 workdir 只能落在这里面。
ROOT = Path(__file__).resolve().parent

TAIL_CHARS = 2000          # stdout_tail / stderr_tail 保留的字符数
DEFAULT_TIMEOUT_S = 600    # dispatch 未传 timeout_s 时的默认值（秒）
HELP_TIMEOUT_S = 20        # --help 核实与定位 CLI 的短超时（秒）
OPENCODE_DEFAULT_MODEL = "chatecnu/ecnu-plus"
OPENCODE_MAX_MODEL = "chatecnu/ecnu-max"
_ECNU_MAX_RE = re.compile(r"ecnu[-\s]?max", re.IGNORECASE)
_ECNU_MAX_NEGATION = re.compile(
    r"(?:不要|不得|不能|不可|不许|不准|禁止|禁用|勿用|别用|不用|不使用|不启用|"
    r"暂不|暂缓|无需|不需要|不建议|不推荐|不必|避免|拒绝|"
    r"\bno\b|\bnot\b|don't|do not|disable|forbid|avoid)",
    re.IGNORECASE,
)


class WorkdirError(ValueError):
    """工作目录不合规（路径穿越、不在塔台内、不存在或不是目录）。"""


def _tail(text: object) -> str:
    """只取最后 TAIL_CHARS 个字符；不足则原样返回。"""
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    return str(text)[-TAIL_CHARS:]


def _text(value: object) -> str:
    """把 subprocess 的 str/bytes/None 统一成字符串，解码异常时替换。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def resolve_workdir(workdir: str) -> Path:
    """校验 workdir 并返回解析符号链接后的绝对路径。

    规则（对应任务书安全约束）：
    - 任何一段路径是 ".." 就拒绝，兼容 "/"、"\\" 及混合分隔符；
    - 相对路径必须落在塔台目录内，解析符号链接后再判断包含关系；
    - 绝对路径视为调用方明确指定的项目目录，但必须存在且是目录；
    - 最终路径必须存在且是目录。
    """
    if workdir is None:
        raise WorkdirError("工作目录不能为空")
    try:
        raw = os.fspath(workdir)
    except TypeError:
        raise WorkdirError("工作目录必须是字符串路径") from None
    if not isinstance(raw, str):
        raise WorkdirError("工作目录必须是字符串路径")
    text = raw.strip()
    if not text:
        raise WorkdirError("工作目录不能为空")
    if "\x00" in text:
        raise WorkdirError("工作目录包含非法字符（NUL）")

    # 先做纯文本检查：混合正反斜杠也能拆出 ".." 段。
    if any(part == ".." for part in re.split(r"[\\/]+", text)):
        raise WorkdirError(f"工作目录不允许包含 .. 路径段（防止路径穿越）：{text}")

    candidate = Path(text)
    is_absolute = candidate.is_absolute()
    # Windows 的盘符相对路径（如 C:foo）既不是绝对路径，也不该按塔台相对路径处理。
    if not is_absolute and re.match(r"^[A-Za-z]:", text):
        raise WorkdirError(f"工作目录路径不完整（盘符后缺少分隔符）：{text}")

    if not is_absolute:
        candidate = ROOT / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise WorkdirError(f"工作目录不存在：{text}") from None
    except (OSError, RuntimeError) as exc:
        raise WorkdirError(f"无法解析工作目录 {text}：{exc}") from None

    if not resolved.is_dir():
        raise WorkdirError(f"工作目录不是目录：{text}")

    if not is_absolute:
        try:
            resolved.relative_to(ROOT)
        except ValueError:
            raise WorkdirError(f"相对工作目录必须位于塔台目录 {ROOT} 内：{text}") from None
    return resolved


def _opencode_model(brief: str) -> str:
    """OpenCode 模型选择：默认 ecnu-plus；只有 brief 明确允许 ecnu-max 才升档。

    本机全局配置默认是 chatecnu/ecnu-max，所以必须显式传 --model，
    否则会悄悄用掉更贵的 max。规则由任务字段（写进 brief）决定。
    匹配不区分大小写；同一句里带“不要/禁用/不用”等否定词的 ecnu-max 不算
    允许，避免“不要用 ecnu-max”反而误升档。
    """
    text = brief.lower()
    for match in _ECNU_MAX_RE.finditer(text):
        left = text[max(0, match.start() - 24):match.start()]
        left = re.split(r"[\n。；;！？!?，,]", left)[-1]
        right = text[match.end():match.end() + 12]
        right = re.split(r"[\n。；;！？!?，,]", right)[0]
        if _ECNU_MAX_NEGATION.search(left) or _ECNU_MAX_NEGATION.search(right):
            continue
        return OPENCODE_MAX_MODEL
    return OPENCODE_DEFAULT_MODEL


def _build_opencode_argv(brief: str, workdir: str, exe: str) -> list[str]:
    """opencode run 的非交互 argv。

    - --model：必须显式给，默认 chatecnu/ecnu-plus（本机全局配置是 max）。
    - --auto：自动批准“未被显式拒绝”的权限；无头运行时避免卡在批准询问。
      风险是模型可不经人工确认执行命令，显式拒绝项仍被拒绝。
    - --format 未指定时用默认的可读文本输出；工作目录由 subprocess 的 cwd 控制。
    - "--" 之后是消息本体，避免以 "-" 开头的 brief 被当成参数。
    """
    model = _opencode_model(brief)
    return [exe, "run", "--model", model, "--auto", "--", brief]


def _build_vibe_argv(brief: str, workdir: str, exe: str) -> list[str]:
    """Mistral Vibe 的 headless argv。

    - -p/--prompt：无 TTY 时进入 headless，发 prompt、输出、退出；没有 vibe run。
    - brief 以 "-" 开头时改用单个 --prompt=<brief> 参数，避免被当成新选项
      （-p 的值是可选参数，单独一个 "-xxx" token 会进入选项解析）。
    - --output text：取可读文本结果；--workdir：显式切到项目目录。
    - --trust：仅本次调用信任工作目录，避免首次目录信任询问。
    - --approval-policy auto-approve：本次调用自动批准工具调用，避免无 TTY 卡询问。
      不用 --auto-approve/--yolo，因为它会把 auto-approve 策略写进后续会话。
    - 不用 --time-limit：超时统一由 Python 的 subprocess.run(timeout=...) 控制，
      保证返回 error="timeout"。
    """
    prompt_args = [f"--prompt={brief}"] if brief.startswith("-") else ["-p", brief]
    return [
        exe,
        *prompt_args,
        "--output",
        "text",
        "--workdir",
        workdir,
        "--trust",
        "--approval-policy",
        "auto-approve",
    ]


def _build_codex_argv(brief: str, workdir: str, exe: str) -> list[str]:
    """Codex exec 的非交互 argv。

    - exec：非交互子命令；--skip-git-repo-check：允许在非 git 的塔台/项目目录运行。
    - --sandbox workspace-write：只允许写工作区，不放开全盘。
    - --approve-for-me：批准请求走自动审查（workspace-write 沙箱），无 TTY 不询问。
    - 不使用 --dangerously-bypass-approvals-and-sandbox。
    - -C 指定工作根目录，与 subprocess 的 cwd 一致；"--" 之后是 prompt。
    """
    return [
        exe,
        "exec",
        "--skip-git-repo-check",
        "--sandbox",
        "workspace-write",
        "--approve-for-me",
        "-C",
        workdir,
        "--",
        brief,
    ]


def _adapt_opencode(executable: str, brief: str, cwd: Path, timeout_s: float) -> dict:
    """OpenCode 适配函数：opencode run，内部经 _run 调 subprocess.run。"""
    return _run(_build_opencode_argv(brief, str(cwd), executable), cwd, timeout_s)


def _adapt_vibe(executable: str, brief: str, cwd: Path, timeout_s: float) -> dict:
    """Mistral Vibe 适配函数：-p headless，内部经 _run 调 subprocess.run。"""
    return _run(_build_vibe_argv(brief, str(cwd), executable), cwd, timeout_s)


def _adapt_codex(executable: str, brief: str, cwd: Path, timeout_s: float) -> dict:
    """Codex 适配函数：exec 非交互，内部经 _run 调 subprocess.run。"""
    return _run(_build_codex_argv(brief, str(cwd), executable), cwd, timeout_s)


# 施工席规格：exe 用于 PATH 查找，help_args 用于可用性核实，build 拼 argv，run 执行。
SEAT_SPECS: dict[str, dict] = {
    "opencode": {
        "label": "OpenCode",
        "exe": "opencode",
        "help_args": ["run", "--help"],
        "build": _build_opencode_argv,
        "run": _adapt_opencode,
    },
    "vibe": {
        "label": "Mistral Vibe",
        "exe": "vibe",
        "help_args": ["--help"],
        "build": _build_vibe_argv,
        "run": _adapt_vibe,
    },
    "codex": {
        "label": "Codex",
        "exe": "codex",
        "help_args": ["exec", "--help"],
        "build": _build_codex_argv,
        "run": _adapt_codex,
    },
}


def build_command(seat: str, brief: str, workdir: str, executable: str | None = None) -> list[str]:
    """构造某个施工席的 argv（不执行）。brief 始终单独占一个 argv 元素。"""
    if not isinstance(seat, str) or seat not in SEAT_SPECS:
        raise ValueError(f"未知施工席：{seat}")
    exe = executable or SEAT_SPECS[seat]["exe"]
    return SEAT_SPECS[seat]["build"](brief, str(workdir), exe)


def _find_codex_in_msix() -> str | None:
    """从 MSIX 包 OpenAI.Codex 动态定位 codex.exe。

    codex 可能不在 PATH；WindowsApps 目录列举受限，glob 取不到，所以用系统
    PowerShell 的 Get-AppxPackage 只读取安装位置。包路径随版本变化，故每次动态查，
    不硬编码版本号。只做本地定位，不联网、不读任何凭据。
    """
    shell = (
        shutil.which("powershell.exe")
        or shutil.which("powershell")
        or shutil.which("pwsh.exe")
        or shutil.which("pwsh")
    )
    if not shell:
        return None
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$p = Get-AppxPackage -Name 'OpenAI.Codex' | Sort-Object Version -Descending | Select-Object -First 1;"
        "if ($p) { $p.InstallLocation }"
    )
    try:
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=HELP_TIMEOUT_S,
            shell=False,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        install = line.strip()
        if not install:
            continue
        for rel in (
            Path("app") / "resources" / "codex.exe",
            Path("app") / "codex.exe",
            Path("codex.exe"),
        ):
            candidate = Path(install) / rel
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
    return None


def find_executable(seat: str) -> str | None:
    """定位施工席可执行文件；找不到返回 None。"""
    if not isinstance(seat, str):
        return None
    spec = SEAT_SPECS.get(seat)
    if spec is None:
        return None
    found = shutil.which(spec["exe"])
    if found:
        return found
    if seat == "codex":
        return _find_codex_in_msix()
    return None


def verify_help(seat: str, executable: str) -> tuple[bool, str]:
    """用 --help 核实 CLI 能跑（子命令存在）。返回 (是否可用, 不可用原因)。"""
    spec = SEAT_SPECS[seat]
    probe = _run([executable, *spec["help_args"]], None, HELP_TIMEOUT_S)
    if probe["error"] == "timeout":
        return False, f"--help 核实超时（{HELP_TIMEOUT_S} 秒）"
    if probe["error"]:
        return False, f"--help 核实失败：{probe['error']}"
    if probe["returncode"] != 0:
        return False, f"--help 核实失败（退出码 {probe['returncode']}）"
    return True, ""


def probe_seat(seat: str) -> dict:
    """探测施工席是否可用。

    每次 dispatch 都实际探测（--help），不做跨调用缓存，保证测试可重复。
    返回 {"available": bool, "executable": str, "reason": str}。
    """
    if not isinstance(seat, str) or seat not in SEAT_SPECS:
        return {
            "available": False,
            "executable": "",
            "reason": f"未知施工席：{seat}（可选：opencode、vibe、codex）",
        }
    spec = SEAT_SPECS[seat]
    executable = find_executable(seat)
    if not executable:
        if seat == "codex":
            reason = (
                "Codex 不可用：未在 PATH 找到 codex，且未能从 MSIX 包 "
                "OpenAI.Codex 定位到 codex.exe"
            )
        else:
            reason = f"{spec['label']} 不可用：未在 PATH 找到 {spec['exe']} 命令"
        return {"available": False, "executable": "", "reason": reason}
    ok, why = verify_help(seat, executable)
    if not ok:
        return {
            "available": False,
            "executable": executable,
            "reason": f"{spec['label']} 不可用：{why}",
        }
    return {"available": True, "executable": executable, "reason": ""}


def _run(argv: list[str], cwd: Path | None, timeout_s: float) -> dict:
    """执行一条命令，永不抛异常；返回 returncode/stdout/stderr/duration/error。

    - 列表传参、shell=False、stdin=DEVNULL，子进程继承环境（不读/不传 key）。
    - 输出按 UTF-8 解码（errors=replace）。
    - 超时由 subprocess.run 结束子进程，error 固定为 "timeout"。
    """
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
            shell=False,
            encoding="utf-8",
            errors="replace",
        )
        return {
            "returncode": proc.returncode,
            "stdout": _text(proc.stdout),
            "stderr": _text(proc.stderr),
            "duration": time.monotonic() - start,
            "error": "",
        }
    except subprocess.TimeoutExpired as exc:
        # 超时后 Python 会杀掉子进程；把已经产生的部分输出带回来便于排查。
        return {
            "returncode": None,
            "stdout": _text(exc.stdout),
            "stderr": _text(exc.stderr),
            "duration": time.monotonic() - start,
            "error": "timeout",
        }
    except FileNotFoundError:
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "duration": time.monotonic() - start,
            "error": f"找不到可执行文件：{argv[0]}",
        }
    except OSError as exc:
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "duration": time.monotonic() - start,
            "error": f"无法启动子进程：{exc}",
        }
    except Exception as exc:  # 兜底：适配器任何内部异常都不许把塔台带崩
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "duration": time.monotonic() - start,
            "error": f"子进程调用异常：{type(exc).__name__}: {exc}",
        }


def _result(
    seat: str,
    *,
    ok: bool,
    exit_code: int | None,
    stdout: object,
    stderr: object,
    duration_s: float,
    error: str,
) -> dict:
    """统一返回结构：键固定为 ok/seat/exit_code/stdout_tail/stderr_tail/duration_s/error。"""
    return {
        "ok": bool(ok),
        "seat": seat,
        "exit_code": exit_code,
        "stdout_tail": _tail(stdout),
        "stderr_tail": _tail(stderr),
        "duration_s": round(float(duration_s), 3),
        "error": error,
    }


def dispatch(seat: str, brief: str, workdir: str, timeout_s: int = DEFAULT_TIMEOUT_S) -> dict:
    """把一个 brief 派给指定施工席，同步等待结果。

    返回 {ok, seat, exit_code, stdout_tail, stderr_tail, duration_s, error}。
    任何失败都通过 ok=False + error 说明，不抛异常：
    - 未知 seat、workdir 非法、工具不可用/--help 失败：不启动子进程；
    - 非零退出：ok=False，error 给出退出码；
    - 超时：ok=False，error="timeout"。
    """
    start = time.monotonic()
    seat_text = str(seat) if seat is not None else ""

    if not isinstance(seat, str) or seat not in SEAT_SPECS:
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error=f"未知施工席：{seat_text}（可选：opencode、vibe、codex）",
        )

    if not isinstance(brief, str):
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error="brief 必须是字符串",
        )
    if not brief.strip():
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error="brief 不能为空",
        )
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error="timeout_s 必须是正数（秒）",
        )

    try:
        cwd = resolve_workdir(workdir)
    except WorkdirError as exc:
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error=str(exc),
        )

    probe = probe_seat(seat)
    if not probe["available"]:
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout="",
            stderr="",
            duration_s=time.monotonic() - start,
            error=probe["reason"],
        )

    executable = probe["executable"]
    outcome = SEAT_SPECS[seat]["run"](executable, brief, cwd, timeout_s)

    if outcome["error"] == "timeout":
        return _result(
            seat_text,
            ok=False,
            exit_code=None,
            stdout=outcome["stdout"],
            stderr=outcome["stderr"],
            duration_s=time.monotonic() - start,
            error="timeout",
        )
    if outcome["error"]:
        return _result(
            seat_text,
            ok=False,
            exit_code=outcome["returncode"],
            stdout=outcome["stdout"],
            stderr=outcome["stderr"],
            duration_s=time.monotonic() - start,
            error=outcome["error"],
        )

    code = outcome["returncode"]
    ok = code == 0
    error = "" if ok else f"子进程退出码 {code}"
    return _result(
        seat_text,
        ok=ok,
        exit_code=code,
        stdout=outcome["stdout"],
        stderr=outcome["stderr"],
        duration_s=time.monotonic() - start,
        error=error,
    )

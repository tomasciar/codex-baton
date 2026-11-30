"""Project public conversation and execution evidence from typed history items."""

import re
import shlex
import unicodedata

from .app_server import ProtocolError

TEXT_BYTES = 2048
# Drop the whole field, before excerpting it. In particular, a multiline key
# or a value on the following line must not survive a prefix-only redaction.
SENSITIVE = re.compile(
    r"-----BEGIN [^-\n]*(?:PRIVATE KEY|PGP)|\b(?:Bearer|Basic)\s+\S+|"
    r"\b(?:[a-z0-9_.-]{0,80}(?:token|secret|passw(?:or)?d|credential|api[_-]?key|"
    r"access[_-]?key|authorization|cookie)|AWS_[A-Z_]*KEY[A-Z_]*)[\"']?\s*[:=]|"
    r"--(?:password|token|api-key|secret|header|cookie)\b|"
    r"\b(?:password|passphrase|api[ _-]?key|access[ _-]?token|secret)\s+(?:is\s+|was\s+)?\S+|"
    r"\b(?:sk[-_]|rk_live_|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AKIA|ASIA|AIza|hf_|ya29\.|eyJ)"
    r"[A-Za-z0-9_./+=-]{8,}|[a-z][a-z0-9+.-]{0,20}://[^\s/]+@|"
    r"(?:^|[/\\~])\.codex[/\\](?:sessions|archived_sessions|auth)|"
    r"<(?:think|analysis|reasoning)(?:\s|>)|[A-Za-z0-9_+/=-]{48,}",
    re.IGNORECASE,
)
STATUS = {"inProgress", "completed", "failed", "declined", "interrupted"}
ERROR_KINDS = {
    "contextWindowExceeded", "usageLimitExceeded", "rateLimitExceeded", "serverOverloaded",
    "modelNotFound", "internalServerError", "unauthorized", "badRequest", "sandboxError",
    "httpConnectionFailed", "responseStreamConnectionFailed", "sessionBudgetExceeded",
}


def object_value(value) -> dict:
    if not isinstance(value, dict):
        raise ProtocolError()
    return value


def string(value) -> str:
    if not isinstance(value, str):
        raise ProtocolError()
    return value


def identifier(value) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", string(value)):
        raise ProtocolError()
    return value


def number(value) -> int | None:
    if value is not None and (type(value) is not int or abs(value) >= 2**63):
        raise ProtocolError()
    return value


def excerpt(value: str) -> str:
    if len(string(value)) > 32_768:
        return "[withheld: long text]"
    if SENSITIVE.search(unicodedata.normalize("NFKC", value)) or any(
        unicodedata.category(c).startswith("C") for c in value if c not in "\n\t\r"
    ):
        return "[withheld]"
    data = value.encode()
    if len(data) <= TEXT_BYTES:
        return value
    return data[:TEXT_BYTES - 3].decode("utf-8", "ignore") + "…"


def turn_summary(turn: dict) -> dict:
    status = string(turn.get("status"))
    if status not in {"completed", "failed", "interrupted", "inProgress"}:
        raise ProtocolError()
    result = {"turn_id": identifier(turn.get("id")), "recorded_status": status,
              "started_at": number(turn.get("startedAt")), "completed_at": number(turn.get("completedAt"))}
    if turn.get("error") is not None:
        info = object_value(turn["error"]).get("codexErrorInfo")
        kind = next(iter(info), None) if isinstance(info, dict) else info
        result["error"] = kind if isinstance(kind, str) and kind in ERROR_KINDS else "recorded error"
        if kind in ("httpConnectionFailed", "responseStreamConnectionFailed") and isinstance(info, dict):
            code = object_value(info[kind]).get("httpStatusCode")
            if type(code) is int and 100 <= code <= 599:
                result["http_status"] = code
    return result


def message(item: dict) -> dict | None:
    kind = string(item.get("type"))
    if kind == "agentMessage":
        if item.get("moderation") not in (None, "display") or item.get("phase") not in (
                None, "commentary", "final_answer", "partial_answer"):
            return None
        return {"role": "assistant", "text": excerpt(item.get("text"))}
    if kind == "userMessage":
        blocks = item.get("content")
        if not isinstance(blocks, list):
            raise ProtocolError()
        text = [string(b.get("text")) for b in blocks if object_value(b).get("type") == "text"]
        if text:
            return {"role": "user", "text": excerpt("\n".join(text))}
    return None


def command_summary(command: str) -> tuple[str, str | None]:
    """Classify a stored command. Emit only fixed labels, never its arguments."""
    if len(command) > 4096:
        return "shell command", None
    try:
        words = shlex.split(command)
        if len(words) == 3 and words[0].rsplit("/", 1)[-1] in {"bash", "zsh", "sh"} and words[1] in {"-lc", "-c"}:
            command = words[2]
            words = shlex.split(command)
    except ValueError:
        return "shell command", None
    if not words or re.search(r"[;&|<>$`\n]", command):
        return "shell command", None
    exe = words[0].rsplit("/", 1)[-1]
    args = words[1:]
    if exe == "uv" and args[:1] == ["run"]:
        args = args[1:]
        while args and args[0] in {"--locked", "--offline", "--frozen"}:
            args = args[1:]
        if args:
            exe, args = args[0].rsplit("/", 1)[-1], args[1:]
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe) and args[:1] == ["-m"] and len(args) >= 2:
        if args[1] in {"unittest", "pytest"}:
            return "python -m " + args[1], args[1]
    if exe in {"pytest", "jest", "vitest"}:
        return exe, exe
    if exe == "node" and args[:1] == ["--test"]:
        return "node --test", "node"
    if exe == "npm" and args[:2] == ["run", "test"]:
        return "npm run test", "npm"
    if exe in {"npm", "pnpm", "yarn", "cargo", "go"} and args[:1] == ["test"]:
        return exe + " test", exe
    if exe == "git" and args and args[0] in {"status", "diff", "log", "show", "add", "commit"}:
        return "git " + args[0], None
    if exe in {"git", "python", "python3", "node", "npm", "rg", "ls", "cat", "uv", "cargo", "go"}:
        return exe, None
    return "shell command", None


def test_counts(runner, output) -> dict:
    if runner is None or not isinstance(output, str):
        return {}
    tail = output[-8192:]
    if runner == "unittest":
        match = re.search(r"(?m)^Ran (\d{1,8}) tests? in [\d.]+s\s*\n\s*(OK|FAILED)\b", tail)
        if match:
            return {"tests_run": int(match[1]), "reported_result": match[2]}
    elif runner == "pytest":
        for line in reversed(tail.splitlines()):
            match = re.fullmatch(r"(?:=+ )?((?:\d{1,8} (?:passed|failed|skipped|errors?|xfailed|xpassed)"
                                 r"(?:, )?)+) in [\d.]+s(?: =+)?", line.strip())
            if match:
                return {key: int(n) for n, key in re.findall(r"(\d+) (\w+)", match[1])}
    elif runner in {"node", "npm", "pnpm", "yarn"}:
        totals = re.findall(r"(?m)^(?:#|ℹ) (tests|pass|fail|skipped|cancelled|todo) (\d{1,8})$", tail)
        counts = {key: int(n) for key, n in totals}
        if {"tests", "pass", "fail"} <= counts.keys():
            return counts
    elif runner == "cargo":
        match = re.search(r"(?m)^test result: (?:ok|FAILED)\. (\d{1,8}) passed; (\d{1,8}) failed;", tail)
        if match:
            return {"passed": int(match[1]), "failed": int(match[2])}
    return {}


def execution(item: dict, workspace) -> dict | None:
    kind = string(item.get("type"))
    if kind == "functionCallOutput" and item.get("namespace") == "functions":
        labels = {"exec": "code-mode tool result", "exec_command": "shell tool result",
                  "write_stdin": "process I/O result"}
        label = labels.get(string(item.get("name")))
        if label:
            return {"kind": kind, "recorded_status": "outputRecorded", "summary": label}
    if kind not in {"commandExecution", "mcpToolCall", "dynamicToolCall", "fileChange", "collabAgentToolCall"}:
        return None
    status = string(item.get("status"))
    if status not in STATUS:
        raise ProtocolError()
    result = {"kind": kind, "recorded_status": status}
    if kind == "commandExecution":
        if not workspace.owns_directory(string(item.get("cwd"))):
            return None
        summary, runner = command_summary(string(item.get("command")))
        result.update(summary=summary, exit_code=number(item.get("exitCode")),
                      duration_ms=number(item.get("durationMs")))
        counts = test_counts(runner, item.get("aggregatedOutput"))
        if counts:
            result["test_results"] = counts
    if item.get("error") is not None or status == "failed":
        result["error"] = "recorded failure"
    return result

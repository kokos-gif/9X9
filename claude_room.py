"""On-demand Claude Code session for one 9x9 room (Windows)."""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from uuid import UUID, uuid4

from model_choices import validate_choice


ROOMS = tuple(f"{letter}{number}_01" for number, letter in enumerate("ABCDEFGHI", 1))
FILE_TOOLS = ("Read", "Glob", "Grep", "Edit", "Write")


def claude_executable():
    """Resolve installed locations, excluding the prompt's current directory and shell shims."""
    where = os.pathsep.join(
        entry for entry in os.get_exec_path()
        if Path(entry).is_absolute()
    )
    candidates = [
        Path.home() / ".local/bin/claude.exe",
        Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
        / "npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
    ]
    for entry in where.split(os.pathsep):
        if entry:
            candidates.append(Path(entry) / "claude.exe")
            candidates.append(Path(entry) / "node_modules/@anthropic-ai/claude-code/bin/claude.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise RuntimeError("설치된 Claude Code 실행 파일(claude.exe)을 찾을 수 없습니다.")


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicJobLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ProcessJob:
    """Own the CLI and its helpers even if the GUI exits unexpectedly."""

    def __init__(self):
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, result, args in (
            ("CreateJobObjectW", wintypes.HANDLE, [wintypes.LPVOID, wintypes.LPCWSTR]),
            ("SetInformationJobObject", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]),
            ("AssignProcessToJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]),
            ("CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
        ):
            fn = getattr(self.api, name)
            fn.restype, fn.argtypes = result, args
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedJobLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def attach(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


@contextmanager
def _session_lock(directory):
    with (directory / "channel.lock").open("a+b") as guard:
        guard.seek(0)
        try:
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("이 방의 Claude가 다른 창에서 요청을 처리 중입니다.") from exc
        yield


class ClaudeRoom:
    def __init__(self, root: Path, name: str):
        if name not in ROOMS:
            raise ValueError("잘못된 9x9 방 이름입니다.")
        self.root = Path(root).resolve(strict=True)
        self.name = name
        self.folder = self.root / name / "CLD"
        self.directory = self.root / ".claude-routing" / name
        self.record = self.directory / "session.json"
        self._job = None
        self._closed = False
        self._guard = threading.Lock()
        self._validate_paths()
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.record.exists():
            with _session_lock(self.directory):
                if not self.record.exists():
                    self._save({"room": name, "cwd": str(self.folder), "session_id": str(uuid4()), "submitted": False})
        self.session_id = self._load()["session_id"]

    def _validate_paths(self):
        if self.folder.resolve(strict=True) != self.folder or not self.folder.is_dir():
            raise ValueError(f"담당 CLD 폴더를 확인하세요. {self.folder}")
        if self.directory.resolve() != self.directory or self.record.resolve() != self.record:
            raise ValueError("Claude 세션 정보 경로가 다른 위치로 연결되어 있습니다.")

    def _load(self):
        data = json.loads(self.record.read_text(encoding="utf-8"))
        if (data.get("room") != self.name or Path(data.get("cwd", "")) != self.folder
                or type(data.get("submitted")) is not bool
                or str(UUID(data["session_id"])) != data["session_id"]):
            raise ValueError(f"{self.name}의 Claude 세션 정보가 잘못되었습니다.")
        return data

    def _save(self, data):
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                tmp.close()
                path.unlink(missing_ok=True)
                raise
        try:
            os.replace(path, self.record)
        finally:
            path.unlink(missing_ok=True)

    def _command(self, data, model, effort):
        session = ["--resume", self.session_id] if data["submitted"] else ["--session-id", self.session_id, "--name", self.name]
        return [
            str(claude_executable()), "--print", "--input-format", "text", "--output-format", "json",
            "--model", model, "--effort", effort,
            "--restricted", "--safe-mode", "--no-chrome", "--strict-mcp-config", "--disable-slash-commands",
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--tools", ",".join(FILE_TOOLS),
            "--append-system-prompt", f"9x9 {self.name} 방의 Claude Code입니다. 담당 작업 폴더는 {self.folder}입니다.",
            *session,
        ]

    def _failure(self, detail, previous):
        detail = str(detail).strip()
        # A completed preflight reporting this exact missing UUID authorizes a fresh
        # start on the NEXT manual send. Never replay the current prompt.
        missing = re.search(
            rf"^(?:Error:\s*)?(?:No (?:conversation|session) found(?: with (?:session )?ID)?|Session not found)"
            rf"\s*[:=]?\s*{re.escape(self.session_id)}\.?\s*$", detail, re.IGNORECASE | re.MULTILINE,
        )
        if previous["submitted"] and missing:
            self._save({**previous, "submitted": False})
            return RuntimeError("Claude CLI에 이 ID의 기존 기록이 없습니다. 다음 전송은 같은 ID로 대화를 시작합니다.")
        return RuntimeError(f"Claude CLI: {detail[:1100]}")

    def run(self, prompt: str, *, model=None, effort=None) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("빈 메시지는 보낼 수 없습니다.")
        model, effort = validate_choice("Claude", model, effort)
        self._validate_paths()
        with _session_lock(self.directory):
            data = self._load()
            if data["session_id"] != self.session_id:
                raise RuntimeError("Claude 세션 정보가 변경되었습니다. 앱을 다시 여세요.")
            command = self._command(data, model, effort)
            with self._guard:
                if self._closed:
                    raise RuntimeError("Claude 연결이 종료되었습니다.")
                job = _ProcessJob()
                process = None
                try:
                    process = subprocess.Popen(
                        command, cwd=self.folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    job.attach(process)
                    if not data["submitted"]:
                        # Save before sending input. On interruption only the same ID may resume.
                        self._save({**data, "submitted": True})
                    self._job = job
                except BaseException:
                    if process is not None:
                        process.kill()
                        process.communicate()
                    job.close()
                    raise
            try:
                stdout, stderr = process.communicate(prompt.encode("utf-8"))
            finally:
                with self._guard:
                    self._job = None
                    job.close()
            if self._closed:
                raise RuntimeError("Claude 요청이 중단되었습니다. 이 메시지는 자동으로 재전송되지 않습니다.")
            try:
                result = json.loads(stdout)
                if not isinstance(result, dict):
                    raise ValueError("Expected Claude result object")
            except ValueError:
                detail = (stderr or stdout).decode("utf-8", errors="replace").strip()
                raise self._failure(detail or f"응답 JSON을 반환하지 않았습니다 (종료 코드 {process.returncode}).", data) from None
            if result.get("session_id") and result["session_id"] != self.session_id:
                raise RuntimeError("Claude가 다른 방의 세션 ID를 반환했습니다.")
            if process.returncode or result.get("is_error") or result.get("subtype") != "success":
                detail = result.get("result") or result.get("errors") or result.get("subtype") or "실행 오류"
                raise self._failure(detail, data)
            if result.get("session_id") != self.session_id:
                raise RuntimeError("Claude 응답에서 담당 세션을 확인할 수 없습니다.")
            reply = result.get("result")
            denied = sorted({str(item.get("tool_name", "")) for item in result.get("permission_denials", []) if isinstance(item, dict)})
            if denied:
                note = "권한으로 실행되지 않은 도구: " + ", ".join(name for name in denied if name)
                reply = f"{reply or ''}\n\n{note}".strip()
            if not isinstance(reply, str) or not reply.strip():
                raise RuntimeError("Claude가 표시할 메시지를 반환하지 않았습니다.")
            actual = result.get("model")
            if isinstance(actual, str) and actual != model:
                reply += f"\n\nClaude CLI 응답 모델: {actual} (요청 모델: {model})"
            elif actual is None:
                # Usage can include helper models and is not a primary-model identifier.
                usage = result.get("modelUsage")
                if isinstance(usage, dict) and usage and model not in usage:
                    reply += "\n\nClaude CLI 사용량에 기록된 모델: " + ", ".join(usage)
            return reply

    def close(self):
        with self._guard:
            self._closed = True
            if self._job is not None:
                self._job.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="9x9 방의 Claude 세션에 메시지를 보냅니다.")
    parser.add_argument("room", choices=ROOMS)
    parser.add_argument("prompt", nargs="?", help="메시지 또는 UTF-8 표준 입력을 읽는 -")
    args = parser.parse_args(argv)
    room = ClaudeRoom(Path(__file__).resolve().parent, args.room)
    try:
        if args.prompt is not None or not sys.stdin.isatty():
            text = args.prompt
            if text in (None, "-"):
                text = sys.stdin.buffer.read().decode("utf-8-sig")
            print(room.run(text), flush=True)
            return 0
        print(f"{args.room} · Claude | {room.folder}\n메시지를 입력하세요. /exit로 종료합니다.", file=sys.stderr)
        while True:
            try:
                prompt = input()
            except EOFError:
                return 0
            if prompt.strip() == "/exit":
                return 0
            if prompt.strip():
                try:
                    print(room.run(prompt), flush=True)
                except (OSError, RuntimeError, ValueError) as exc:
                    print(exc, file=sys.stderr, flush=True)
    finally:
        room.close()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)

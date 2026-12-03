"""A single routed Codex CLI agent, using the app-server JSONL protocol."""

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from uuid import UUID

from model_choices import validate_choice


class AgentBackend:
    def __init__(self, name: str, folder: Path):
        self.folder = Path(folder).resolve(strict=True)
        if self.folder.name != "GPT" or self.folder.parent.name != name:
            raise ValueError(f"담당 GPT 폴더와 세션 이름이 다릅니다: {name}, {folder}")
        state = self.folder.parents[1] / ".gpt-routing" / name / "agent.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        saved_id = None
        if state.exists():
            saved = json.loads(state.read_text(encoding="utf-8"))
            saved_id = str(UUID(saved["thread_id"]))
            if saved["name"] != name or Path(saved["cwd"]) != self.folder:
                raise ValueError(f"CLI 세션의 저장된 작업 경로를 확인하세요: {state}")

        executable = os.environ.get("GPT_CODEX_BIN") or shutil.which("codex")
        if not executable:
            raise FileNotFoundError("Codex CLI를 찾을 수 없습니다.")
        env = os.environ.copy()
        env.pop("CODEX_THREAD_ID", None)
        self._events = queue.Queue()
        self._stderr = deque(maxlen=4)
        self._sequence = 0
        self._approval_note = ""
        self.on_approval = None
        self._file_changes = {}
        self._process = subprocess.Popen(
            [executable, "-c", "windows.sandbox=mxc", "app-server", "--stdio"], cwd=self.folder, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        try:
            self._request("initialize", {"clientInfo": {"name": "gpt_9x9", "version": "1.0"}})
            self._write({"method": "initialized"})
            params = {
                "cwd": str(self.folder), "sandbox": "workspace-write",
                "developerInstructions": (
                    f"9x9 프로젝트의 {name} 세션에 연결된 CLI 에이전트입니다. "
                    f"요청을 이 작업 폴더에서 직접 수행하세요: {self.folder}. "
                    "받은 요청을 채팅이나 다른 라우터에 다시 전달하지 마세요."
                ),
            }
            if saved_id:
                reply = self._request("thread/resume", {**params, "threadId": saved_id, "excludeTurns": True})
            else:
                reply = self._request("thread/start", {**params, "ephemeral": False})
            self.thread_id = str(UUID(reply["thread"]["id"]))
            if Path(reply["cwd"]).resolve() != self.folder or (saved_id and self.thread_id != saved_id):
                raise RuntimeError("CLI가 요청한 세션 또는 작업 폴더와 다른 연결을 반환했습니다.")
            if not saved_id:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=state.parent, delete=False,
                ) as out:
                    temp_path = Path(out.name)
                    try:
                        json.dump({"thread_id": self.thread_id, "name": name, "cwd": str(self.folder)}, out,
                                  ensure_ascii=False, indent=2)
                        out.flush()
                        os.fsync(out.fileno())
                    except BaseException:
                        out.close()
                        temp_path.unlink(missing_ok=True)
                        raise
                try:
                    # Publish once. A second launcher must never overwrite the winner's ID.
                    if os.name == "nt":
                        os.rename(temp_path, state)
                    else:
                        os.link(temp_path, state)
                finally:
                    temp_path.unlink(missing_ok=True)
        except BaseException:
            self.close()
            raise

    def _read_stdout(self):
        try:
            for line in self._process.stdout:
                event = json.loads(line)
                method = event.get("method")
                if method in ("item/started", "item/completed"):
                    params = event.get("params", {})
                    item = params.get("item", {})
                    if item.get("type") == "fileChange":
                        key = (params.get("threadId"), params.get("turnId"), item.get("id"))
                        if method == "item/started":
                            self._file_changes[key] = [
                                change["path"] for change in item.get("changes", []) if change.get("path")
                            ]
                        else:
                            self._file_changes.pop(key, None)
                if "id" in event or method in (
                    "item/completed", "item/agentMessage/delta", "turn/completed", "model/rerouted",
                ):
                    self._events.put(event)
        except (ValueError, OSError) as exc:
            self._events.put(RuntimeError(f"Codex CLI 통신 오류: {exc}"))
        finally:
            self._events.put(None)

    def _read_stderr(self):
        for line in self._process.stderr:
            self._stderr.append(line.strip()[-500:])

    def _write(self, message):
        self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self._process.stdin.flush()

    def _receive(self, deadline=None):
        try:
            wait = None if deadline is None else max(0, deadline - time.monotonic())
            message = self._events.get(timeout=wait)
        except queue.Empty as exc:
            raise TimeoutError("Codex CLI 응답 시간이 초과되었습니다.") from exc
        if message is None:
            raise RuntimeError("Codex CLI 연결이 종료되었습니다. " + " ".join(self._stderr))
        if isinstance(message, Exception):
            raise message
        if "id" in message and "method" in message:
            method = message["method"]
            if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                params = message.get("params", {})
                if method == "item/fileChange/requestApproval":
                    key = (params.get("threadId"), params.get("turnId"), params.get("itemId"))
                    paths = self._file_changes.get(key)
                    if paths:
                        params = {**params, "paths": paths}
                allowed = params.get("availableDecisions")
                if allowed is None:
                    allowed = ("accept", "decline", "cancel")
                approved = False
                if "accept" in allowed and self.on_approval is not None:
                    try:
                        approved = self.on_approval(method, params) is True
                    except Exception as exc:
                        self._approval_note = f"터미널에서 승인을 확인할 수 없습니다: {exc}"
                if approved:
                    result = {"result": {"decision": "accept"}}
                else:
                    if not self._approval_note:
                        reason = params.get("reason") or params.get("command") or method
                        self._approval_note = f"이번 작업의 일회성 승인을 받지 못했습니다. 담당 GPT 터미널에서 요청을 확인하세요. ({reason})"
                    decision = next((item for item in ("decline", "cancel") if item in allowed), None)
                    if decision:
                        result = {"result": {"decision": decision}}
                    else:
                        result = {"error": {"code": -32000, "message": "No supported one-time approval decision."}}
                self._write({"id": message["id"], **result})
                return {}
            replies = {
                "item/permissions/requestApproval": {"permissions": {}},
                "applyPatchApproval": {"decision": "denied"},
                "execCommandApproval": {"decision": "denied"},
                "mcpServer/elicitation/request": {"action": "decline", "content": None},
                "item/tool/requestUserInput": {"answers": {}},
            }
            if method in replies:
                self._approval_note = f"추가 확인이 필요합니다 ({method}). 요청 범위나 필요한 입력을 채팅에 알려 주세요."
                self._write({"id": message["id"], "result": replies[method]})
            else:
                self._write({"id": message["id"], "error": {"code": -32601, "message": f"Unsupported client method: {method}"}})
            return {}
        return message

    def _request(self, method, params, notifications=None):
        self._sequence += 1
        self._write({"id": self._sequence, "method": method, "params": params})
        deadline = time.monotonic() + 120
        while True:
            reply = self._receive(deadline)
            if reply.get("id") == self._sequence:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error'].get('message', reply['error'])}")
                return reply["result"]
            if notifications is not None and "method" in reply:
                notifications.append(reply)

    def run(self, prompt: str, *, model=None, effort=None) -> str:
        model, effort = validate_choice("GPT", model, effort)
        self._approval_note = ""
        pending = deque()
        started = self._request("turn/start", {
            "threadId": self.thread_id,
            "cwd": str(self.folder),
            "model": model, "effort": effort,
            "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": [str(self.folder)]},
            "input": [{"type": "text", "text": prompt}],
        }, pending)
        turn_id = started["turn"]["id"]
        messages = {}
        deltas = {}
        routed_model = None
        while True:
            event = pending.popleft() if pending else self._receive()
            data = event.get("params", {})
            if data.get("threadId") != self.thread_id:
                continue
            method = event.get("method")
            if method == "turn/completed" and data["turn"]["id"] == turn_id:
                turn = data["turn"]
                if turn["status"] != "completed":
                    detail = (turn.get("error") or {}).get("message", turn["status"])
                    raise RuntimeError(self._approval_note or detail)
                for item in turn.get("items", []):
                    if item["type"] == "agentMessage":
                        messages[item["id"]] = item
                final = [item["text"] for item in messages.values() if item.get("phase") == "final_answer"]
                text = "\n\n".join(final or [item["text"] for item in messages.values()]
                                   or ["".join(parts) for parts in deltas.values()])
                if self._approval_note:
                    text = (text + "\n\n" + self._approval_note).strip()
                if routed_model and routed_model != model:
                    text = (text + f"\n\nCodex가 응답 모델을 {model} → {routed_model}로 변경했습니다.").strip()
                return text or "(CLI 작업이 완료되었습니다.)"
            if data.get("turnId") != turn_id:
                continue
            if method == "model/rerouted":
                routed_model = data["toModel"]
            elif method == "item/completed" and data["item"]["type"] == "agentMessage":
                item = data["item"]
                messages[item["id"]] = item
            elif method == "item/agentMessage/delta":
                deltas.setdefault(data["itemId"], []).append(data["delta"])

    def poll(self):
        return self._process.poll()

    def close(self):
        process = self._process
        if process.poll() is None:
            try:
                process.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

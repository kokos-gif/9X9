"""Connect the nine desktop chat rooms to their existing CLI identities."""

from collections import deque
from pathlib import Path
import json
import os
import sqlite3
import subprocess
import threading
import time
import uuid

import gpt_channel as gpt
from claude_room import ClaudeRoom
from model_choices import DEFAULTS, validate_choice


PROVIDERS = ("GPT", "Claude")
MAX_ACTIVE = 2
MAX_PENDING = 36
MESSAGE_VIEW = """SELECT m.*, s.model, s.effort FROM messages m
                  LEFT JOIN request_models s ON s.message_id=m.id"""


class RoomService:
    def __init__(self, on_event, root=gpt.ROOT):
        self.root = Path(root).resolve(strict=True)
        self.on_event = on_event
        self.guard = threading.RLock()
        self.waiting = deque()
        self.active = set()
        self.closing = False
        self.finished = False
        self.claude = {}
        storage = self.root / ".room-chat"
        storage.mkdir(exist_ok=True)
        if storage.resolve() != storage:
            raise ValueError("채팅 저장 경로가 프로젝트 외부를 가리킵니다.")
        for filename in ("app.lock", "chat.sqlite3", "chat.sqlite3-journal",
                         "chat.sqlite3-wal", "chat.sqlite3-shm"):
            path = storage / filename
            if path.resolve() != path:
                raise ValueError(f"채팅 저장 파일이 다른 경로에 연결되어 있습니다. {filename}")
        self.instance = (storage / "app.lock").open("a+b")
        if not gpt.try_lock(self.instance):
            self.instance.close()
            raise RuntimeError("이 프로젝트의 채팅 앱이 이미 열려 있습니다.")
        try:
            for room in gpt.NAMES:
                for side in ("CLD", "GPT"):
                    folder = self.root / room / side
                    if not folder.is_dir() or folder.resolve() != folder:
                        raise ValueError(f"담당 폴더를 확인하세요. {folder}")
                self.claude[room] = ClaudeRoom(self.root, room)
            self.db = sqlite3.connect(storage / "chat.sqlite3", check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("""CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, room TEXT NOT NULL, role TEXT NOT NULL,
                text TEXT NOT NULL, targets TEXT NOT NULL, timestamp REAL NOT NULL,
                state TEXT NOT NULL, parent TEXT, request_id TEXT)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS room_time ON messages(room,timestamp)")
            self.db.execute("""CREATE TABLE IF NOT EXISTS room_models (
                room TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
                PRIMARY KEY(room, provider))""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS request_models (
                message_id TEXT PRIMARY KEY, model TEXT NOT NULL, effort TEXT NOT NULL)""")
            self.db.commit()
            with self.guard:
                self._recover()
                self._schedule()
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.instance.close()
            raise

    @staticmethod
    def _message(row):
        return dict(id=row["id"], room=row["room"], role=row["role"], text=row["text"],
                    targets=json.loads(row["targets"]), timestamp=row["timestamp"],
                    state=row["state"], error=row["state"] == "error",
                    model=row["model"], effort=row["effort"])

    def preferences(self, room):
        if room not in gpt.NAMES:
            raise ValueError("알 수 없는 방입니다.")
        result = DEFAULTS.copy()
        with self.guard:
            saved = self.db.execute(
                "SELECT provider, model, effort FROM room_models WHERE room=?", (room,)).fetchall()
            for provider, model, effort in saved:
                if provider not in DEFAULTS:
                    continue
                try:
                    result[provider] = validate_choice(provider, model, effort)
                except ValueError:
                    self.set_preference(room, provider, *DEFAULTS[provider])
                    replacement, level = DEFAULTS[provider]
                    self.on_event(dict(type="status", room=room, target="models",
                                       text=f"{provider}의 이전 선택({model}, {effort})을 사용할 수 없어 "
                                            f"{replacement} / {level} 기본값으로 복구했습니다."))
        return result

    def set_preference(self, room, provider, model, effort):
        if room not in gpt.NAMES:
            raise ValueError("알 수 없는 방입니다.")
        model, effort = validate_choice(provider, model, effort)
        with self.guard, self.db:
            self.db.execute("""INSERT INTO room_models(room,provider,model,effort) VALUES (?,?,?,?)
                ON CONFLICT(room,provider) DO UPDATE SET model=excluded.model, effort=excluded.effort""",
                            (room, provider, model, effort))

    def history(self, room):
        if room not in gpt.NAMES:
            raise ValueError("알 수 없는 방입니다.")
        with self.guard:
            rows = self.db.execute(
                MESSAGE_VIEW + " WHERE m.room=? ORDER BY m.rowid", (room,))
            return [self._message(row) for row in rows]

    def history_page(self, room, before_id=None, limit=80):
        if room not in gpt.NAMES or not 1 <= limit <= 250:
            raise ValueError("대화 기록 범위를 확인하세요.")
        with self.guard:
            before = ""
            args = [room]
            if before_id is not None:
                before = " AND m.rowid < (SELECT rowid FROM messages WHERE room=? AND id=?)"
                args.extend((room, before_id))
            rows = self.db.execute(
                MESSAGE_VIEW + " WHERE m.room=?" + before + " ORDER BY m.rowid DESC LIMIT ?",
                [*args, limit]).fetchall()
            return [self._message(row) for row in reversed(rows)]

    def pending_count(self):
        with self.guard:
            return len(self.waiting) + len(self.active)

    def _insert(self, room, role, text, targets, state, parent=None, request_id=None):
        key = uuid.uuid4().hex
        self.db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, room, role, text, json.dumps(targets), time.time(), state, parent, request_id))
        return key

    def _row(self, key):
        return self.db.execute(MESSAGE_VIEW + " WHERE m.id=?", (key,)).fetchone()

    def send(self, room, targets, text, *, choices=None):
        if room not in gpt.NAMES or not targets or any(t not in PROVIDERS for t in targets):
            raise ValueError("방과 수신자를 선택하세요.")
        targets = list(dict.fromkeys(targets))
        if not isinstance(text, str) or not text.strip() or len(text) > 64000:
            raise ValueError("메시지는 1~64,000자로 입력하세요.")
        with self.guard:
            if self.closing:
                raise RuntimeError("앱을 종료하고 있습니다.")
            if self.pending_count() + len(targets) > MAX_PENDING:
                raise RuntimeError("대기열이 가득 찼습니다. 진행 중인 답변이 도착한 후 보내세요.")
            if choices is None:
                choices = self.preferences(room)
            elif set(choices) != set(targets):
                raise ValueError("수신자별 모델과 추론 강도를 확인하세요.")
            selected = {}
            for target in targets:
                pair = choices[target]
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise ValueError(f"{target} 모델과 추론 강도를 선택하세요.")
                selected[target] = validate_choice(target, *pair)
            jobs = []
            with self.db:
                parent = self._insert(room, "user", text, targets, "done")
                for target in targets:
                    req = gpt.new_request_id() if target == "GPT" else None
                    key = self._insert(room, target, "전송 대기 중…", [], "queued", parent, req)
                    self.db.execute("INSERT INTO request_models(message_id,model,effort) VALUES (?,?,?)",
                                    (key, *selected[target]))
                    jobs.append((room, target, key, False))
            self.on_event(self._message(self._row(parent)))
            for job in jobs:
                self.on_event(self._message(self._row(job[2])))
            self.waiting.extend(jobs)
            self._schedule()

    def _recover(self):
        rows = self.db.execute(
            "SELECT * FROM messages WHERE state IN ('queued','running') ORDER BY rowid").fetchall()
        for row in rows:
            if row["role"] == "GPT" and row["state"] == "running":
                directory = self.root / ".gpt-routing" / row["room"]
                request_id = row["request_id"] or ""
                if gpt.REQUEST_ID.fullmatch(request_id) and any(directory.glob(request_id + ".*")):
                    self.waiting.append((row["room"], "GPT", row["id"], True))
                    continue
            text = ("앱이 전송 전에 종료되었습니다." if row["state"] == "queued" else
                    "앱이 종료되어 결과를 확인할 수 없습니다. 같은 요청은 자동으로 다시 보내지 않았습니다.")
            self._update(row["id"], "error", text)

    def _update(self, key, state, text):
        with self.db:
            self.db.execute("UPDATE messages SET state=?, text=? WHERE id=?", (state, text, key))
        self.on_event(self._message(self._row(key)))

    def _schedule(self):
        for job in tuple(self.waiting):
            if len(self.active) >= MAX_ACTIVE:
                break
            lane = job[:2]
            if lane in self.active:
                continue
            self.waiting.remove(job)
            self.active.add(lane)
            threading.Thread(target=self._run, args=job, daemon=True).start()

    def _run(self, room, target, key, recovering):
        done_file = None
        try:
            with self.guard:
                row = self._row(key)
                prompt = self._row(row["parent"])["text"]
                self._update(key, "running", "기존 응답 확인 중…" if recovering else "CLI 응답 대기 중…")
            if target == "Claude":
                answer = self.claude[room].run(prompt, model=row["model"], effort=row["effort"])
            else:
                result, done_file = self._gpt(room, prompt, row["request_id"], recovering,
                                              row["model"], row["effort"])
                if "error" in result:
                    raise RuntimeError(result["error"])
                answer = result["response"]
                if row["model"] and (result.get("model"), result.get("effort")) != (row["model"], row["effort"]):
                    answer = "CLI가 요청한 모델·강도를 확인하지 못했습니다. 받은 응답입니다.\n\n" + answer
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError("CLI가 빈 응답을 반환했습니다.")
            state = "done"
        except Exception as exc:
            state, answer = "error", str(exc) or type(exc).__name__
        with self.guard:
            try:
                self._update(key, state, answer)
                if done_file:
                    done_file.unlink(missing_ok=True)
            finally:
                self.active.discard((room, target))
                self._schedule()
                if self.closing and not self.pending_count():
                    self._finish()

    def _ensure_gpt(self, room, directory, require_model):
        info = gpt.channel_status(directory)
        process = None
        if info["status"] == "offline":
            shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            process = subprocess.Popen(
                [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
                 str(self.root / "Open-GptTerminals.ps1"), "-Session", room, "-Serve", "-IdleSeconds", "60"],
                cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            if info["status"] == "ready":
                if require_model and info.get("model_routing") != 1:
                    raise RuntimeError(f"{room}에 이전 GPT 라우터가 열려 있습니다. 해당 탭을 다시 연 후 보내세요.")
                return
            time.sleep(0.25)
            info = gpt.channel_status(directory)
            if process is not None and process.poll() is not None and info["status"] == "offline":
                raise RuntimeError(info.get("error") or f"{room} GPT CLI 시작 실패 (코드 {process.returncode}).")
        raise RuntimeError(f"{room} GPT CLI가 시작 시간 안에 준비되지 않았습니다.")

    def _gpt(self, room, prompt, request_id, recovering, model, effort):
        directory = self.root / ".gpt-routing" / room
        if directory.resolve() != directory:
            raise ValueError(f"{room} GPT 라우팅 경로를 확인하세요.")
        directory.mkdir(parents=True, exist_ok=True)
        done = directory / f"{request_id}.done"
        if not done.exists():
            self._ensure_gpt(room, directory, require_model=model is not None)
            if not recovering:
                gpt.submit(directory, "chat-app", prompt, request_id, model=model, effort=effort)
        # A worker may exit on idle exactly as a request is published.
        # Resume that spool entry once without re-submitting the prompt.
        restarted = False
        while True:
            try:
                return gpt.read_json(done), done
            except FileNotFoundError:
                if not any((directory / f"{request_id}.{suffix}").exists()
                           for suffix in ("queued", "running", "done")):
                    raise RuntimeError(f"GPT 요청 기록을 찾을 수 없습니다. 자동 재전송 없이 중단했습니다. ID {request_id}")
                if gpt.channel_status(directory)["status"] == "offline":
                    if restarted:
                        raise RuntimeError(f"GPT 연결 중단. 요청 ID {request_id}")
                    self._ensure_gpt(room, directory, require_model=model is not None)
                    restarted = True
                time.sleep(0.25)

    def close(self):
        with self.guard:
            self.closing = True
            if not self.pending_count():
                self._finish()

    def _finish(self):
        if not self.finished:
            self.finished = True
            for client in self.claude.values():
                client.close()
            self.db.close()
            self.instance.close()

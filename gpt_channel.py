"""Route desktop and terminal input to one Codex CLI agent per 9x9 folder."""

import argparse
import errno
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

from model_choices import validate_choice


ROOT = Path(__file__).resolve().parent
NAMES = tuple(f"{letter}{n}_01" for n, letter in enumerate("ABCDEFGHI", 1))
WAIT_SECONDS = 180
POLL_SECONDS = 0.25
REQUEST_ID = re.compile(r"[0-9]{19}-[a-f0-9]{32}")


def write_json(path, value):
    # Readers see either a complete record or no record.
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        # A Windows reader can temporarily hold the old file without delete sharing.
        deadline = time.monotonic() + 0.5
        while True:
            try:
                os.replace(temp, path)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def try_lock(stream):
    stream.seek(0)
    try:
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def channel_status(directory):
    offline = {"status": "offline"}
    try:
        with (directory / "owner.lock").open("r+b") as stream:
            live = not try_lock(stream)
            try:
                owner = read_json(directory / "owner.json")
            except FileNotFoundError:
                return {"status": "starting"} if live else offline
            return owner if live or owner["status"] == "offline" else offline
    except FileNotFoundError:
        return offline


def new_request_id():
    return f"{time.time_ns():019d}-{uuid.uuid4().hex}"


def submit(directory, source, prompt, request_id=None, *, model=None, effort=None):
    if not prompt.strip():
        raise ValueError("빈 메시지는 보낼 수 없습니다.")
    request_id = request_id or new_request_id()
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError("요청 ID 형식이 올바르지 않습니다.")
    model, effort = validate_choice("GPT", model, effort)
    write_json(directory / f"{request_id}.queued", {
        "source": source, "prompt": prompt, "model": model, "effort": effort,
    })
    return request_id


class ConsoleApproval:
    def __init__(self):
        self.condition = threading.Condition()
        self.available = True
        self.token = None
        self.accepted = False

    def set_available(self, available):
        with self.condition:
            self.available = available
            if not available:
                self.token = None
                self.condition.notify_all()

    def ask(self, method, details):
        actions = {
            "item/commandExecution/requestApproval": ("command", "commandActions"),
            "item/fileChange/requestApproval": ("grantRoot", "changes", "paths", "files", "path"),
        }
        if not any(details.get(key) for key in actions.get(method, ())):
            print("[CLI 승인] 명령 또는 파일 범위를 확인할 수 없어 거절했습니다.", flush=True)
            return False
        hidden = {"threadId", "turnId", "itemId", "approvalId", "availableDecisions"}
        info = json.dumps({k: v for k, v in details.items() if k not in hidden}, ensure_ascii=False)
        info = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in info)
        if len(info) > 3500:
            print("[CLI 승인] 작업 내용을 화면에 전부 표시할 수 없어 거절했습니다.", flush=True)
            return False
        with self.condition:
            if not self.available or self.token:
                return False
            token = uuid.uuid4().hex[:10]
            self.token, self.accepted = token, False
            print(f"\n[CLI 승인 요청] {method}\n{info}\n"
                  f"120초 안에 /approve {token} 또는 /deny {token} 입력", flush=True)
            self.condition.wait_for(lambda: self.token != token, timeout=120)
            if self.token == token:
                self.token = None
                print("[CLI 승인] 시간이 만료되어 거절했습니다.", flush=True)
            return self.accepted

    def decide(self, line):
        action, *args = line.split()
        with self.condition:
            if len(args) != 1 or self.token is None or args[0] != self.token:
                print("[CLI 승인] 대기 중인 요청 번호를 확인하세요.", flush=True)
                return
            self.accepted = action == "/approve"
            self.token = None
            self.condition.notify_all()


def console_input(directory, folder, stop, approval):
    while not stop.is_set():
        try:
            line = input().strip()
            if line == "/exit":
                approval.set_available(False)
                stop.set()
                return
            if line == "/shell":
                approval.set_available(False)
                try:
                    subprocess.run(["powershell.exe", "-NoLogo"], cwd=folder, check=False)
                finally:
                    approval.set_available(True)
            elif line.split()[:1] in (["/approve"], ["/deny"]):
                approval.decide(line)
            elif line:
                submit(directory, "terminal", line)
        except EOFError:
            approval.set_available(False)
            return
        except (OSError, ValueError) as exc:
            print(f"입력 오류: {exc}", file=sys.stderr, flush=True)


def finish(directory, running, source, result):
    if source != "terminal":
        write_json(directory / f"{running.stem}.done", result)
    running.unlink()


def recover_interrupted(directory):
    for running in directory.glob("*.running"):
        # A previous owner may have written its response just before exiting.
        if running.with_suffix(".done").exists():
            running.unlink()
            continue
        try:
            source = read_json(running)["source"]
        except (ValueError, KeyError, TypeError):
            source = "desktop"
        message = "이전 터미널이 처리 중 종료되어 요청 결과를 확인할 수 없습니다."
        print(f"[{running.stem}] {message}", flush=True)
        finish(directory, running, source, {"error": message})


def process_request(backend, queued):
    running = queued.with_suffix(".running")
    queued.rename(running)
    source = "desktop"
    try:
        request = read_json(running)
        source, prompt = request["source"], request["prompt"]
        print(f"\n[{source}] {prompt}", flush=True)
        model, effort = validate_choice("GPT", request.get("model"), request.get("effort"))
        answer = backend.run(prompt, model=model, effort=effort)
        result = {"response": answer, "model": model, "effort": effort}
    except Exception as exc:
        result = {"error": str(exc)}
    print(f"[GPT] {result.get('response', result.get('error'))}\n", flush=True)
    finish(running.parent, running, source, result)


def serve(name, folder, directory, idle_seconds=None):
    from gpt_backend import AgentBackend

    if not folder.is_dir():
        raise FileNotFoundError(folder)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "owner.lock").open("a+b") as lock:
        if not try_lock(lock):
            raise RuntimeError(f"{name} 터미널이 이미 실행 중입니다.")
        owner = {"pid": os.getpid(), "name": name, "folder": str(folder),
                 "status": "starting", "model_routing": 1}
        desktop_thread_id = os.environ.get("GPT_DESKTOP_THREAD")
        if desktop_thread_id:
            owner["desktop_thread_id"] = desktop_thread_id
        owner_path = directory / "owner.json"
        write_json(owner_path, owner)
        stop = threading.Event()
        backend = None
        try:
            recover_interrupted(directory)
            backend = AgentBackend(name, folder)
            owner.update(status="ready", thread_id=backend.thread_id)
            write_json(owner_path, owner)
            print(f"{name} GPT | {folder}\n에이전트 {backend.thread_id}\n메시지를 입력하세요. /shell 작업 셸 열기 · /exit 종료", flush=True)
            if sys.stdin.isatty() and sys.stdout.isatty():
                approval = ConsoleApproval()
                backend.on_approval = approval.ask
                threading.Thread(target=console_input, args=(directory, folder, stop, approval), daemon=True).start()
            last_work = time.monotonic()
            while not stop.is_set():
                exit_code = backend.poll()
                if exit_code is not None:
                    raise RuntimeError(f"Codex CLI 프로세스가 종료되었습니다 (종료 코드 {exit_code}).")
                for queued in sorted(directory.glob("*.queued")):
                    if stop.is_set():
                        break
                    process_request(backend, queued)
                    last_work = time.monotonic()
                if idle_seconds and time.monotonic() - last_work >= idle_seconds:
                    break
                stop.wait(POLL_SECONDS)
        except Exception as exc:
            owner.update(status="offline", error=str(exc))
            write_json(owner_path, owner)
            raise
        finally:
            stop.set()
            try:
                if backend is not None:
                    backend.close()
            finally:
                if owner["status"] != "offline":
                    owner_path.unlink(missing_ok=True)
    return 0


def collect(name, directory, request_id):
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError("요청 ID 형식이 올바르지 않습니다.")
    done = directory / f"{request_id}.done"
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            result = read_json(done)
        except FileNotFoundError:
            if not any(directory.glob(f"{request_id}.*")):
                raise ValueError(f"대기 중인 요청을 찾을 수 없습니다: {request_id}")
            if time.monotonic() >= deadline or channel_status(directory)["status"] == "offline":
                print(f"결과 대기 중: {request_id}\npython gpt_channel.py result {name} {request_id}", file=sys.stderr)
                return 2
            time.sleep(POLL_SECONDS)
            continue
        failed = "error" in result
        print(result["error" if failed else "response"], file=sys.stderr if failed else sys.stdout, flush=True)
        done.unlink(missing_ok=True)
        return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("serve", "send", "result", "status"):
        command = commands.add_parser(action)
        command.add_argument("name", choices=NAMES)
        if action == "serve":
            command.add_argument("--idle-seconds", type=int, choices=range(15, 3601), metavar="SECONDS")
        if action == "send":
            command.add_argument("prompt", nargs="+", help="메시지 또는 UTF-8 표준입력을 사용할 때 -")
        if action == "result":
            command.add_argument("request_id")
    args = parser.parse_args()
    directory = ROOT / ".gpt-routing" / args.name
    folder = ROOT / args.name / "GPT"
    if args.action == "serve":
        return serve(args.name, folder, directory, args.idle_seconds)
    if args.action == "result":
        return collect(args.name, directory, args.request_id)
    status = channel_status(directory)
    if args.action == "status":
        print(json.dumps(status, ensure_ascii=False))
        return 0
    if status["status"] != "ready":
        raise RuntimeError(f"{args.name} GPT 터미널 상태: {status['status']}")
    if status.get("model_routing") != 1:
        raise RuntimeError(f"{args.name}의 GPT 터미널을 다시 열어 모델 선택을 적용하세요.")
    prompt = sys.stdin.buffer.read().decode("utf-8-sig") if args.prompt == ["-"] else " ".join(args.prompt)
    request_id = submit(directory, "desktop", prompt)
    print(f"[{args.name}] 요청 ID {request_id}", file=sys.stderr, flush=True)
    return collect(args.name, directory, request_id)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)

"""The local desktop window for the nine project chat rooms."""

from collections import deque
from datetime import datetime
from queue import Empty, Queue
import tkinter as tk
from tkinter import messagebox, ttk

from model_choices import DEFAULTS, MODELS, validate_choice


ROOMS = tuple(f"{letter}{i}_01" for i, letter in enumerate("ABCDEFGHI", 1))
PAGE_SIZE = 80
TARGETS = {"GPT": ("GPT",), "Claude": ("Claude",), "둘 다": ("GPT", "Claude")}
BG = "#f4f6fa"
INK = "#1c283f"
MUTED = "#596a81"
NAV = "#17243a"
BLUE = "#2858bf"
LINE = "#cbd5e1"
WHITE = "#ffffff"
FONT = "맑은 고딕"
MONO = "Cascadia Mono"


def flat_button(parent, caption, command, **style):
    options = dict(text=caption, command=command, font=(FONT, 10), relief="flat",
                   bd=0, highlightthickness=0, cursor="hand2", takefocus=True)
    options.update(style)
    return tk.Button(parent, **options)


def clock_label(value):
    if value is None:
        return ""
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone().strftime("%m.%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


class ChatWindow:
    def __init__(self, root, service_factory):
        self.root = root
        self.events = Queue()
        self.service = service_factory(self.events.put)
        self.active = None
        self.messages = {}
        self.recent_done = {room: deque(maxlen=PAGE_SIZE * 2) for room in ROOMS}
        self.loaded_older = False
        self.drafts = {}
        self.recipients = {room: "GPT" for room in ROOMS}
        self.unread = {room: 0 for room in ROOMS}
        self.status = {room: {} for room in ROOMS}
        self.close_when_idle = False
        self.nav_buttons = {}
        self.target_buttons = {}
        self.model_pickers = {}
        self.effort_pickers = {}
        self.choices = {}

        root.title("9×9 채팅")
        root.geometry("990x715")
        root.minsize(690, 560)
        root.configure(bg=BG)
        root.rowconfigure(0, weight=1)
        root.columnconfigure(1, weight=1)
        self.make_sidebar()
        self.make_room()
        self.show_room(ROOMS[0])
        self.timer = root.after(100, self.drain_events)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def make_sidebar(self):
        side = tk.Frame(self.root, bg=NAV, width=175)
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        tk.Label(side, text="9×9", font=("Nunito", 24, "bold"), fg=WHITE, bg=NAV,
                 anchor="w").grid(row=0, column=0, sticky="ew", padx=22, pady=(20, 18))
        tk.Label(side, text="채팅방", font=(FONT, 10), fg="#b1bfd3", bg=NAV,
                 anchor="w").grid(row=1, column=0, sticky="ew", padx=24, pady=(0, 8))
        for i, room in enumerate(ROOMS, 2):
            button = flat_button(side, room, lambda r=room: self.show_room(r),
                                 anchor="w", padx=13, pady=5, font=(MONO, 12),
                                 activebackground="#35516f", activeforeground=WHITE)
            button.grid(row=i, column=0, sticky="ew", padx=11, pady=1)
            self.nav_buttons[room] = button

    def make_room(self):
        room = tk.Frame(self.root, bg=BG)
        room.grid(row=0, column=1, sticky="nsew")
        room.columnconfigure(0, weight=1)
        room.rowconfigure(1, weight=1)

        header = tk.Frame(room, bg=BG)
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 12))
        header.columnconfigure(0, weight=1)
        self.room_name = tk.Label(header, font=(MONO, 22, "bold"), fg=INK, bg=BG, anchor="w")
        self.room_name.grid(row=0, column=0, sticky="ew")
        self.previous = flat_button(header, "이전 대화", self.load_older, padx=9, pady=2,
                                    fg=BLUE, bg="#e4eaf2", activebackground="#d9e4fa")
        self.previous.grid(row=0, column=1, padx=(4, 10))
        tk.Label(header, text="참여자", fg=MUTED, bg=BG, font=(FONT, 9)).grid(row=0, column=2, padx=(0, 4))
        for col, (name, color, backdrop) in enumerate(
                [("GPT", "#146a55", "#e0f2ec"), ("Claude", "#9a4428", "#fbe9df")], 3):
            tk.Label(header, text=name, font=("Nunito", 11, "bold"), fg=color, bg=backdrop,
                     padx=7, pady=2).grid(row=0, column=col, padx=(4, 0))

        history_box = tk.Frame(room, bg=WHITE, highlightbackground=LINE, highlightthickness=1)
        history_box.grid(row=1, column=0, sticky="nsew", padx=20)
        history_box.rowconfigure(0, weight=1)
        history_box.columnconfigure(0, weight=1)
        self.log = tk.Text(history_box, width=1, height=1, wrap="word", relief="flat", bd=0,
                           padx=17, pady=12, bg=WHITE, fg=INK, font=(FONT, 11),
                           selectbackground="#cadffb", state="disabled", cursor="arrow")
        self.log.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(history_box, orient="vertical", command=self.log.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=scroll.set)
        for role, color in (("user", BLUE), ("GPT", "#146a55"),
                            ("Claude", "#9a4428"), ("system", "#a23d31")):
            self.log.tag_configure(role, foreground=color, font=(FONT, 10, "bold"), spacing1=5)
        self.log.tag_configure("meta", foreground=MUTED, font=(FONT, 9))
        self.log.tag_configure("body", foreground=INK, spacing2=3, spacing3=8)
        self.log.tag_configure("problem", foreground="#a23d31", spacing2=3, spacing3=8)
        self.log.tag_configure("empty", foreground=MUTED, font=(FONT, 10), spacing1=5)

        composer = tk.Frame(room, bg=BG)
        composer.grid(row=2, column=0, padx=20, pady=(10, 15), sticky="ew")
        composer.columnconfigure(0, weight=1)
        top = tk.Frame(composer, bg=BG)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        tk.Label(top, text="받는 사람", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, 7))
        for name in TARGETS:
            button = flat_button(top, name, lambda n=name: self.select_target(n), padx=10, pady=1,
                                 activebackground="#d9e4fa", activeforeground=INK)
            button.pack(side="left", padx=(0, 4))
            self.target_buttons[name] = button
        note = tk.Label(top, text="선택한 상대에게 지금 입력한 메시지만 보냅니다.", bg=BG, fg=MUTED,
                        font=(FONT, 9), anchor="e", justify="right")
        note.pack(side="right", padx=(5, 0))
        controls_width = sum(w.winfo_reqwidth() + 5 for w in top.winfo_children() if w is not note)
        top.bind("<Configure>", lambda event: note.configure(wraplength=max(90, event.width - controls_width - 10)))
        selectors = tk.Frame(composer, bg=BG)
        selectors.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        selectors.columnconfigure(1, weight=1)
        for row, provider in enumerate(MODELS):
            tk.Label(selectors, text=f"{provider} 모델", bg=BG, fg=INK, font=(FONT, 9),
                     anchor="w").grid(row=row, column=0, sticky="w", padx=(0, 8))
            model = ttk.Combobox(selectors, state="readonly", width=13,
                                 values=[label for label, _ in MODELS[provider].values()])
            model.grid(row=row, column=1, sticky="ew", pady=2)
            tk.Label(selectors, text="추론 강도", bg=BG, fg=MUTED,
                     font=(FONT, 9)).grid(row=row, column=2, padx=(12, 5))
            effort = ttk.Combobox(selectors, state="readonly", width=8)
            effort.grid(row=row, column=3)
            for picker in (model, effort):
                picker.bind("<<ComboboxSelected>>", lambda event, p=provider: self.change_choice(p))
            self.model_pickers[provider] = model
            self.effort_pickers[provider] = effort
        self.composer = tk.Text(composer, height=3, width=8, wrap="word", font=(FONT, 11),
                                fg=INK, bg=WHITE, insertbackground=INK, padx=9, pady=6,
                                bd=0, highlightthickness=1, highlightbackground=LINE,
                                highlightcolor=BLUE, undo=True)
        self.composer.grid(row=2, column=0, sticky="ew")
        for key in ("<Return>", "<KP_Enter>"):
            self.composer.bind(key, self.enter)
        self.composer.bind("<Control-a>", self.select_composer_text)
        foot = tk.Frame(composer, bg=BG)
        foot.grid(row=3, column=0, sticky="ew", pady=(7, 0))
        foot.columnconfigure(0, weight=1)
        self.notice = tk.Label(foot, text="", font=(FONT, 9), fg=MUTED, bg=BG,
                               anchor="w", justify="left", wraplength=350)
        self.notice.grid(row=0, column=0, sticky="ew")
        tk.Label(foot, text="Shift+Enter 줄바꿈", bg=BG, fg=MUTED, font=(FONT, 9)).grid(row=0, column=1, padx=7)
        self.submit = flat_button(foot, "보내기", self.send, bg=BLUE, fg=WHITE,
                                  activebackground="#204899", activeforeground=WHITE,
                                  padx=16, pady=4, font=(FONT, 10, "bold"))
        self.submit.grid(row=0, column=2)

    def select_composer_text(self, event):
        self.composer.tag_add("sel", "1.0", "end-1c")
        return "break"

    def enter(self, event):
        if event.state & 1:
            return None  # The Text class binding inserts a normal newline.
        self.send()
        return "break"

    def draw_navigation(self):
        for room, button in self.nav_buttons.items():
            count = self.unread[room]
            caption = room + (f"   · {count}" if count else "")
            button.configure(text=caption, fg=WHITE if room == self.active else "#c1cedc",
                             bg="#315170" if room == self.active else NAV)

    def select_target(self, name):
        self.recipients[self.active] = name
        for label, button in self.target_buttons.items():
            selected = label == name
            button.configure(fg=WHITE if selected else MUTED, bg=BLUE if selected else "#e4eaf2")

    def draw_choice(self, provider):
        model, effort = self.choices[provider]
        label, efforts = MODELS[provider][model]
        self.model_pickers[provider].configure(state="readonly")
        self.model_pickers[provider].set(label)
        self.effort_pickers[provider].configure(values=efforts, state="readonly")
        self.effort_pickers[provider].set(effort)

    def load_choices(self):
        self.choices = {}
        try:
            saved = self.service.preferences(self.active)
            self.choices = {
                provider: validate_choice(provider, *saved[provider]) for provider in MODELS
            }
        except Exception as error:
            for picker in (*self.model_pickers.values(), *self.effort_pickers.values()):
                picker.set("")
                picker.configure(state="disabled")
            self.status[self.active]["models"] = f"모델 설정을 열 수 없습니다. {error}"
        else:
            for provider in MODELS:
                self.draw_choice(provider)
            self.status[self.active].pop("models", None)

    def change_choice(self, provider):
        if provider not in self.choices:
            return
        try:
            index = self.model_pickers[provider].current()
            if index < 0:
                raise ValueError("목록에서 모델을 선택하세요.")
            model = tuple(MODELS[provider])[index]
            efforts = MODELS[provider][model][1]
            effort = self.effort_pickers[provider].get()
            if effort not in efforts:
                default_effort = DEFAULTS[provider][1]
                effort = default_effort if default_effort in efforts else efforts[0]
            validate_choice(provider, model, effort)
            if (model, effort) != self.choices[provider]:
                self.service.set_preference(self.active, provider, model, effort)
                self.choices[provider] = (model, effort)
            self.status[self.active].pop("models", None)
        except Exception as error:
            self.status[self.active]["models"] = f"모델 선택을 저장하지 못했습니다. {error}"
        self.draw_choice(provider)
        self.draw_status()

    def show_room(self, name):
        if self.active == name:
            if not self.choices:
                self.load_choices()
                self.draw_status()
            return
        if self.active:
            self.drafts[self.active] = self.composer.get("1.0", "end-1c")
        self.active = name
        self.room_name.configure(text=name)
        self.unread[name] = 0
        self.draw_navigation()
        self.select_target(self.recipients[name])
        self.load_choices()
        self.loaded_older = False
        self.messages = self.fetch_page()
        self.recent_done[name].extend(key for key, msg in self.messages.items()
                                      if msg.get("state") in (None, "done", "error"))
        self.draw_messages()
        self.composer.delete("1.0", "end")
        self.composer.insert("1.0", self.drafts.get(name, ""))
        self.composer.edit_reset()
        self.draw_status()
        self.composer.focus_set()

    def fetch_page(self, before=None):
        try:
            batch = self.service.history_page(self.active, before_id=before, limit=PAGE_SIZE + 1)
        except Exception as error:
            self.status[self.active]["error"] = f"대화 기록 읽기 실패 · {error}"
            self.draw_status()
            if before is None:
                self.previous.grid_remove()
            return {}
        if len(batch) > PAGE_SIZE:
            self.previous.grid()
        else:
            self.previous.grid_remove()
        return {str(m["id"]): m for m in batch[-PAGE_SIZE:]}

    def load_older(self):
        if not self.messages:
            return
        batch = self.fetch_page(before=next(iter(self.messages)))
        if not batch:
            return
        self.loaded_older = True
        self.messages = {**batch, **self.messages}
        self.log.mark_set("reading_position", self.log.index("@0,0"))
        self.log.mark_gravity("reading_position", "right")
        old_line = self.log.dlineinfo("reading_position")
        self.log.mark_set("insert_page", "1.0")
        self.log.mark_gravity("insert_page", "right")
        self.log.configure(state="normal")
        for message in batch.values():
            self.insert_message(message, position="insert_page")
        self.log.configure(state="disabled")
        self.log.yview("reading_position")
        if old_line:
            new_line = self.log.dlineinfo("reading_position")
            if new_line:
                self.log.yview_scroll(new_line[1] - old_line[1], "pixels")
        self.log.mark_unset("reading_position", "insert_page")

    def insert_message(self, message, position="end"):
        role = message["role"]
        sender = {"user": "나", "system": "알림"}.get(role, role)
        recipients = message.get("targets")
        if role == "user" and isinstance(recipients, (list, tuple)) and recipients:
            sender += " → " + " + ".join(recipients)
        self.log.insert(position, sender, role)
        model = message.get("model")
        if model:
            label = MODELS.get(role, {}).get(model, (model, ()))[0]
            setting = " · ".join(filter(None, (label, message.get("effort"))))
            self.log.insert(position, "    요청 모델 " + setting, "meta")
        state = message.get("state")
        stage = {"queued": "대기 중", "running": "응답 중", "error": "실패"}.get(state)
        if stage and (state == "error" or not message["text"]):
            self.log.insert(position, "    " + stage, "meta")
        when = clock_label(message.get("timestamp", message.get("created_at")))
        if when:
            self.log.insert(position, "    " + when, "meta")
        self.log.insert(position, "\n")
        style = "problem" if role == "system" or state == "error" or message.get("error") else "body"
        if message["text"]:
            self.log.insert(position, str(message["text"]) + "\n", style)

    def draw_messages(self, scroll_to_end=True):
        position = self.log.yview()[0]
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        for message in self.messages.values():
            self.insert_message(message)
        if not self.messages:
            self.log.insert("end", "아직 메시지가 없습니다.", "empty")
        self.log.configure(state="disabled")
        if scroll_to_end:
            self.log.see("end")
        else:
            self.log.yview_moveto(position)

    def draw_status(self):
        status = self.status[self.active]
        self.notice.configure(text="  ·  ".join(str(s) for s in status.values() if s),
                              fg="#a23d31" if "error" in status or "models" in status else MUTED)

    def send(self):
        if self.close_when_idle:
            return
        text = self.composer.get("1.0", "end-1c")
        if not text.strip():
            self.composer.focus_set()
            return
        room = self.active
        targets = list(TARGETS[self.recipients[room]])
        if not self.choices:
            self.load_choices()
            if not self.choices:
                self.draw_status()
                return
        try:
            self.service.send(room, targets, text, choices={t: self.choices[t] for t in targets})
        except Exception as error:
            self.status[room]["error"] = str(error)
        else:
            self.status[room].pop("error", None)
            self.composer.delete("1.0", "end")
            self.composer.edit_reset()
            self.drafts.pop(room, None)
        self.draw_status()
        self.composer.focus_set()

    def handle_event(self, event):
        room = event.get("room")
        if room not in self.unread:
            return
        if event.get("type") == "status":
            key = event.get("target", "")
            if event.get("text"):
                self.status[room][key] = event["text"]
            else:
                self.status[room].pop(key, None)
            if room == self.active:
                self.draw_status()
            return
        if not all(k in event for k in ("id", "role", "text")):
            return
        key = str(event["id"])
        finished = event.get("state") in (None, "done", "error")
        if finished and key not in self.recent_done[room]:
            self.recent_done[room].append(key)
            if event["role"] != "user" and room != self.active:
                self.unread[room] += 1
                self.draw_navigation()
        if room != self.active:
            return
        records = self.messages
        old = records.get(key)
        if old == event or (old and old.get("state") in ("done", "error") and not finished):
            return
        if old is None and records:
            oldest = next(iter(records.values()))
            if event.get("timestamp", 0) < oldest.get("timestamp", 0):
                return  # An update to a row in an earlier page.
        records[key] = event
        follow = self.log.yview()[1] >= 0.99
        if not self.loaded_older and follow and len(records) > PAGE_SIZE * 2:
            self.messages = dict(list(records.items())[-PAGE_SIZE:])
            self.previous.grid()
            self.draw_messages()
        elif old is not None or len(records) == 1:
            self.draw_messages(scroll_to_end=follow)
        else:
            self.log.configure(state="normal")
            self.insert_message(event)
            self.log.configure(state="disabled")
            if follow:
                self.log.see("end")

    def drain_events(self):
        for _ in range(100):
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            self.handle_event(event)
        if self.close_when_idle and self.service.pending_count() == 0:
            self.finish_close()
            return
        self.timer = self.root.after(100, self.drain_events)

    def close(self):
        pending = self.service.pending_count()
        if pending == 0:
            self.finish_close()
            return
        if self.close_when_idle:
            return
        if messagebox.askyesno("9×9 채팅", f"응답을 기다리는 요청이 {pending}개 있습니다.\n"
                               "응답을 모두 저장한 후 창을 닫을까요?", default=messagebox.NO, parent=self.root):
            self.close_when_idle = True
            self.root.title("9×9 채팅 · 작업 완료 후 닫기")
            self.submit.configure(text="자동 닫기 취소", command=self.cancel_scheduled_close)

    def cancel_scheduled_close(self):
        self.close_when_idle = False
        self.root.title("9×9 채팅")
        self.submit.configure(text="보내기", command=self.send)

    def finish_close(self):
        self.root.after_cancel(self.timer)
        try:
            self.service.close()
        finally:
            self.root.destroy()


def main():
    from room_service import RoomService

    root = tk.Tk()
    try:
        ChatWindow(root, RoomService)
    except Exception as error:
        root.withdraw()
        messagebox.showerror("9×9 채팅", f"채팅을 열 수 없습니다.\n\n{error}", parent=root)
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()

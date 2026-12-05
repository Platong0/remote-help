"""Агент для ПК Миши (Windows).

Показывает код подключения, после согласия Миши отправляет картинку экрана,
принимает клики/клавиши по очереди (с возвратом его курсора) и рисует поверх экрана
призрачный курсор и линии, не мешая ему работать.

Запуск:  python agent.py --relay ws://адрес:8765
Для проверки без окон:  python agent.py --headless
"""
import argparse
import asyncio
import concurrent.futures
import hashlib
import io
import json
import queue
import secrets
import sys
import threading
import time

import mss

MSS = getattr(mss, "MSS", None) or mss.mss
from PIL import Image
from websockets.asyncio.client import connect

IS_WIN = sys.platform == "win32"

# ---- настройки ---------------------------------------------------------------
FPS = 8                 # кадров в секунду
MAX_W = 1280            # ширина картинки, которую шлём
JPEG_Q = 55
PAUSE_AFTER_USER = 1.2  # сек. тишины для зрителя после действий Миши
STROKE_TTL = 5.0        # сек. жизни линий на экране
GHOST_COLOR = "#ff5a00"
KEY_COLOR = "#010203"   # цвет, который в оверлее становится прозрачным
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
DEFAULT_RELAY = "wss://remote-help-relay.onrender.com"  # адрес реле на Render


# ---- ввод ---------------------------------------------------------------------
class FakeInput:
    """Для не-Windows: только печатает, что сделал бы."""

    def cursor_pos(self):
        return (0, 0)

    def set_cursor(self, x, y):
        print(f"  [input] курсор -> {x},{y}")

    def mouse_button(self, b, down):
        print(f"  [input] кнопка {b} {'вниз' if down else 'вверх'}")

    def wheel(self, delta):
        print(f"  [input] колесо {delta}")

    def key_vk(self, vk, down, ext=False):
        print(f"  [input] VK {vk:#x} {'вниз' if down else 'вверх'}")

    def key_char(self, ch, down):
        print(f"  [input] символ {ch!r} {'вниз' if down else 'вверх'}")

    def tick(self):
        return 0


if IS_WIN:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    ULONG_PTR = ctypes.c_size_t

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    MOUSE_FLAGS = {  # кнопка -> (вниз, вверх); 0 лев., 1 средняя, 2 прав. (как в браузере)
        0: (0x0002, 0x0004),
        1: (0x0020, 0x0040),
        2: (0x0008, 0x0010),
    }

    class WinInput:
        def _send(self, inp):
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

        def cursor_pos(self):
            p = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(p))
            return (p.x, p.y)

        def set_cursor(self, x, y):
            user32.SetCursorPos(int(x), int(y))

        def mouse_button(self, b, down):
            flags = MOUSE_FLAGS.get(b, MOUSE_FLAGS[0])[0 if down else 1]
            inp = INPUT(type=0)
            inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, 0)
            self._send(inp)

        def wheel(self, delta):
            inp = INPUT(type=0)
            inp.mi = MOUSEINPUT(0, 0, ctypes.c_ulong(delta & 0xFFFFFFFF).value, 0x0800, 0, 0)
            self._send(inp)

        def key_vk(self, vk, down, ext=False):
            flags = (0 if down else 0x0002) | (0x0001 if ext else 0)
            inp = INPUT(type=1)
            inp.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
            self._send(inp)

        def key_char(self, ch, down):
            code = ord(ch)
            if code > 0xFFFF:
                return
            flags = 0x0004 | (0 if down else 0x0002)
            inp = INPUT(type=1)
            inp.ki = KEYBDINPUT(0, code, flags, 0, 0)
            self._send(inp)

        def tick(self):
            """Время последнего ввода в системе (включая наш собственный)."""
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            user32.GetLastInputInfo(ctypes.byref(lii))
            return lii.dwTime


# Коды клавиш браузера -> (VK, расширенная)
VK_MAP = {
    "Enter": (0x0D, False), "NumpadEnter": (0x0D, True), "Backspace": (0x08, False),
    "Tab": (0x09, False), "Escape": (0x1B, False), "CapsLock": (0x14, False),
    "ArrowLeft": (0x25, True), "ArrowUp": (0x26, True), "ArrowRight": (0x27, True),
    "ArrowDown": (0x28, True), "Delete": (0x2E, True), "Insert": (0x2D, True),
    "Home": (0x24, True), "End": (0x23, True), "PageUp": (0x21, True), "PageDown": (0x22, True),
    "ShiftLeft": (0xA0, False), "ShiftRight": (0xA1, False),
    "ControlLeft": (0xA2, False), "ControlRight": (0xA3, True),
    "AltLeft": (0xA4, False), "AltRight": (0xA5, True),
}
for _i in range(1, 13):
    VK_MAP[f"F{_i}"] = (0x6F + _i, False)


# ---- интерфейс -----------------------------------------------------------------
class HeadlessUI:
    def post(self, fn): fn()
    def status(self, text, color=None): print(f"[ui] {text}")
    def set_code(self, code): print(f"[ui] КОД: {code}")
    def ask_consent(self, name):
        f = concurrent.futures.Future()
        print(f"[ui] {name} хочет подключиться -> разрешаем (headless)")
        f.set_result(True)
        return f
    def overlay_show(self, name): pass
    def overlay_hide(self): pass
    def ghost(self, nx, ny): pass
    def draw(self, pts, color): print(f"[ui] линия {len(pts)} т. {color}")
    def clear(self): print("[ui] стереть")
    def run(self): pass
    def quit(self): pass


class TkUI:
    def __init__(self, mon, on_stop):
        import tkinter as tk
        from tkinter import messagebox
        self.tk, self.messagebox = tk, messagebox
        self.mon = mon
        self.on_stop = on_stop
        self.q = queue.Queue()

        self.root = tk.Tk()
        self.root.title("Помощь на расстоянии")
        self.root.geometry("360x230")
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._stop)
        tk.Label(self.root, text="Назови этот код Платону:", font=("Segoe UI", 12)).pack(pady=(14, 0))
        self.code_lbl = tk.Label(self.root, text="...", font=("Consolas", 30, "bold"))
        self.code_lbl.pack()
        self.status_lbl = tk.Label(self.root, text="Подключаемся...", font=("Segoe UI", 11), wraplength=330)
        self.status_lbl.pack(pady=8)
        tk.Button(self.root, text="Остановить и выйти", font=("Segoe UI", 11), bg="#c0392b", fg="white",
                  command=self._stop).pack(pady=6, ipadx=10, ipady=4)

        self.overlay = None
        self.canvas = None
        self.ghost_items = []
        self.strokes = []  # (время, id)
        self.label = ""
        if IS_WIN:
            self._build_overlay()
        self.root.after(15, self._pump)
        self.root.after(250, self._expire)

    # -- оверлей: прозрачное окно, пропускающее клики
    def _build_overlay(self):
        tk = self.tk
        m = self.mon
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.geometry(f"{m['width']}x{m['height']}+{m['left']}+{m['top']}")
        w.attributes("-topmost", True)
        w.attributes("-transparentcolor", KEY_COLOR)
        c = tk.Canvas(w, bg=KEY_COLOR, highlightthickness=0, bd=0)
        c.pack(fill="both", expand=True)
        w.update_idletasks()
        hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
        GWL_EXSTYLE = -20
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        # LAYERED | TRANSPARENT (клики насквозь) | TOOLWINDOW | NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | 0x80000 | 0x20 | 0x80 | 0x08000000)
        arrow = c.create_polygon(0, 0, 0, 17, 4, 13, 8, 21, 11, 20, 7, 12, 12, 12,
                                 fill=GHOST_COLOR, outline="white", width=1, state="hidden")
        text = c.create_text(0, 0, text="", fill=GHOST_COLOR, anchor="nw",
                             font=("Segoe UI", 10, "bold"), state="hidden")
        self.ghost_items = [arrow, text]
        self.overlay, self.canvas = w, c

    def post(self, fn):
        self.q.put(fn)

    def _pump(self):
        try:
            while True:
                self.q.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(15, self._pump)

    def _expire(self):
        if self.canvas:
            now = time.time()
            keep = []
            for t, i in self.strokes:
                if now - t > STROKE_TTL:
                    self.canvas.delete(i)
                else:
                    keep.append((t, i))
            self.strokes = keep
        self.root.after(250, self._expire)

    def _stop(self):
        self.on_stop()
        self.root.destroy()

    # -- API для агента (вызывать через post)
    def status(self, text, color=None):
        self.post(lambda: self.status_lbl.config(text=text, fg=color or "black"))

    def set_code(self, code):
        self.post(lambda: self.code_lbl.config(text=f"{code[:4]}-{code[4:]}"))

    def ask_consent(self, name):
        fut = concurrent.futures.Future()

        def ask():
            self.root.deiconify()
            self.root.lift()
            ok = self.messagebox.askyesno(
                "Запрос на подключение",
                f"{name} хочет видеть твой экран и помогать с управлением.\n\n"
                "Ты в любой момент можешь нажать «Остановить и выйти».\n\nРазрешить?",
                parent=self.root)
            fut.set_result(bool(ok))
        self.post(ask)
        return fut

    def overlay_show(self, name):
        self.label = name

        def f():
            if self.canvas:
                self.canvas.itemconfigure(self.ghost_items[1], text=name)
        self.post(f)

    def overlay_hide(self):
        def f():
            if self.canvas:
                for i in self.ghost_items:
                    self.canvas.itemconfigure(i, state="hidden")
        self.post(f)

    def ghost(self, nx, ny):
        def f():
            if not self.canvas:
                return
            x = nx * self.mon["width"]
            y = ny * self.mon["height"]
            c = self.canvas
            base = [0, 0, 0, 17, 4, 13, 8, 21, 11, 20, 7, 12, 12, 12]
            c.coords(self.ghost_items[0], *[(x + v) if k % 2 == 0 else (y + v) for k, v in enumerate(base)])
            c.coords(self.ghost_items[1], x + 14, y + 22)
            for i in self.ghost_items:
                c.itemconfigure(i, state="normal")
                c.tag_raise(i)
        self.post(f)

    def draw(self, pts, color):
        def f():
            if not self.canvas or len(pts) < 1:
                return
            m = self.mon
            xy = [(p[0] * m["width"], p[1] * m["height"]) for p in pts]
            if len(xy) == 1:
                xy.append((xy[0][0] + 0.1, xy[0][1]))
            flat = [v for p in xy for v in p]
            i = self.canvas.create_line(*flat, fill=color, width=5, capstyle="round", joinstyle="round")
            self.strokes.append((time.time(), i))
            for g in self.ghost_items:
                self.canvas.tag_raise(g)
        self.post(f)

    def clear(self):
        def f():
            if self.canvas:
                for _, i in self.strokes:
                    self.canvas.delete(i)
                self.strokes = []
        self.post(f)

    def run(self):
        self.root.mainloop()

    def quit(self):
        self.post(lambda: self.root.destroy())


# ---- ядро ----------------------------------------------------------------------
class Agent:
    def __init__(self, relay, ui, inp, mon, code=None):
        self.relay = relay.rstrip("/")
        self.ui = ui
        self.inp = inp
        self.mon = mon
        self.code = code or "".join(secrets.choice(ALPHABET) for _ in range(8))
        self.running = True
        self.ws = None
        self.loop = None
        self.accepted = False
        self.name = ""
        self.held_vk = set()
        self.held_chars = set()
        self.drag_restore = None     # где был курсор Миши до нашего зажатия кнопки
        self.mark = self.inp.tick()  # метка «последний ввод — наш»
        self.paused_until = 0.0
        self.paused_sent = False
        self.injecting = False

    # -- арбитраж: кто сейчас «за рулём»
    def user_active(self):
        t = self.inp.tick()
        if t != self.mark:
            self.mark = t
            self.paused_until = time.time() + PAUSE_AFTER_USER
            if self.drag_restore is not None:
                self._release_drag()
        return time.time() < self.paused_until

    def _mark(self):
        self.mark = self.inp.tick()

    def _px(self, nx, ny):
        m = self.mon
        nx = min(max(nx, 0.0), 1.0)
        ny = min(max(ny, 0.0), 1.0)
        return (m["left"] + int(nx * (m["width"] - 1)), m["top"] + int(ny * (m["height"] - 1)))

    def _release_drag(self):
        if self.drag_restore is not None:
            self.inp.mouse_button(0, False)
            self.inp.set_cursor(*self.drag_restore)
            self.drag_restore = None
            self._mark()

    # -- события зрителя
    async def on_event(self, d):
        t = d.get("t")
        if t == "move":
            self.ui.ghost(d["x"], d["y"])
            if self.drag_restore is not None and not self.user_active():
                self.inp.set_cursor(*self._px(d["x"], d["y"]))
            return
        if t == "draw":
            self.ui.draw(d.get("pts", []), d.get("c", "#ff3b30"))
            return
        if t == "clear":
            self.ui.clear()
            return

        active = self.user_active()
        await self._report_pause(active)

        if t == "down":
            if active:
                return
            self.injecting = True
            b = d.get("b", 0)
            restore = self.inp.cursor_pos()
            self.inp.set_cursor(*self._px(d["x"], d["y"]))
            self.inp.mouse_button(b, True)
            self._mark()
            if b == 0:
                self.drag_restore = restore  # левая кнопка может тащить, вернём на up
            else:
                self.inp.mouse_button(b, False)  # правую/среднюю сразу отпускаем
                self.inp.set_cursor(*restore)
                self._mark()
            self.injecting = False
        elif t == "up":
            b = d.get("b", 0)
            if b == 0 and self.drag_restore is not None:
                self.inp.set_cursor(*self._px(d["x"], d["y"]))
                self._release_drag()
        elif t == "wheel":
            if active:
                return
            restore = self.inp.cursor_pos()
            self.inp.set_cursor(*self._px(d["x"], d["y"]))
            self.inp.wheel(int(-d.get("dy", 0) * 3))
            self.inp.set_cursor(*restore)
            self._mark()
        elif t == "key":
            self._key(d, active)

    def _key(self, d, active):
        down = bool(d.get("down"))
        if down and active:
            return  # отпускания пропускаем всегда, чтобы не залипали клавиши
        code = d.get("code", "")
        key = d.get("key", "")
        mod = d.get("ctrl") or d.get("alt")
        vk = None
        if code in VK_MAP:
            vk = VK_MAP[code]
        elif mod and code.startswith("Key") and len(code) == 4:
            vk = (ord(code[3]), False)
        elif mod and code.startswith("Digit") and len(code) == 6:
            vk = (ord(code[5]), False)
        if vk:
            if down:
                self.held_vk.add(vk)
            else:
                self.held_vk.discard(vk)
            self.inp.key_vk(vk[0], down, vk[1])
        elif len(key) == 1:
            if down:
                self.held_chars.add(key)
            else:
                self.held_chars.discard(key)
            self.inp.key_char(key, down)
        self._mark()

    def _release_all(self):
        for vk in list(self.held_vk):
            self.inp.key_vk(vk[0], False, vk[1])
        for ch in list(self.held_chars):
            self.inp.key_char(ch, False)
        self.held_vk.clear()
        self.held_chars.clear()
        self._release_drag()
        self._mark()

    async def _report_pause(self, active):
        if active != self.paused_sent:
            self.paused_sent = active
            await self._send({"t": "paused", "on": active})

    async def _send(self, obj):
        try:
            if self.ws:
                await self.ws.send(json.dumps(obj))
        except Exception:
            pass

    # -- сообщения от реле
    async def on_msg(self, msg):
        if isinstance(msg, bytes):
            return
        d = json.loads(msg)
        t = d.get("t")
        if t == "viewer_joined":
            self.accepted = False
            self.ui.status("Кто-то вводит твой код...", "#b9770e")
        elif t == "hello":
            self.name = str(d.get("name") or "Помощник")[:30]
            ok = await asyncio.wrap_future(self.ui.ask_consent(self.name))
            if ok:
                self.accepted = True
                await self._send({"t": "accepted", "w": self.mon["width"], "h": self.mon["height"]})
                self.ui.status(f"Подключён: {self.name}. Видит экран и помогает.", "#1e8449")
                self.ui.overlay_show(self.name)
            else:
                await self._send({"t": "denied"})
                self.ui.status("Подключение отклонено.", "#c0392b")
        elif t == "peer_left":
            self._end_session()
        elif self.accepted:
            await self.on_event(d)

    def _end_session(self):
        self.accepted = False
        self._release_all()
        self.ui.overlay_hide()
        self.ui.clear()
        self.ui.status("Ждём подключения. Назови код.", None)

    # -- циклы
    async def cursor_loop(self):
        last = None
        while self.running:
            await asyncio.sleep(0.05)
            if not self.accepted or self.drag_restore is not None:
                continue
            x, y = self.inp.cursor_pos()
            if (x, y) != last:
                last = (x, y)
                m = self.mon
                await self._send({"t": "cur", "x": (x - m["left"]) / m["width"], "y": (y - m["top"]) / m["height"]})

    def capture_thread(self):
        last_hash = None
        with MSS() as sct:
            while self.running:
                t0 = time.time()
                if not self.accepted or not self.ws:
                    time.sleep(0.1)
                    last_hash = None
                    continue
                shot = sct.grab(self.mon)
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                if img.width > MAX_W:
                    img = img.resize((MAX_W, int(img.height * MAX_W / img.width)), Image.BILINEAR)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=JPEG_Q)
                data = buf.getvalue()
                h = hashlib.md5(data).digest()
                if h != last_hash:
                    last_hash = h
                    try:
                        asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop).result(timeout=5)
                    except Exception:
                        pass
                time.sleep(max(0.0, 1.0 / FPS - (time.time() - t0)))

    async def main(self):
        self.loop = asyncio.get_running_loop()
        threading.Thread(target=self.capture_thread, daemon=True).start()
        asyncio.create_task(self.cursor_loop())
        self.ui.set_code(self.code)
        url = f"{self.relay}/?role=agent&code={self.code}"
        while self.running:
            try:
                async with connect(url, max_size=8 * 1024 * 1024) as ws:
                    self.ws = ws
                    self.ui.status("Ждём подключения. Назови код.")
                    async for msg in ws:
                        await self.on_msg(msg)
            except Exception as e:
                self.ui.status(f"Нет связи с сервером, пробуем снова... ({type(e).__name__})", "#c0392b")
            finally:
                self.ws = None
                if self.accepted:
                    self._end_session()
            if self.running:
                await asyncio.sleep(2)

    def stop(self):
        self.running = False
        self._release_all()
        if self.loop and self.ws:
            asyncio.run_coroutine_threadsafe(self.ws.close(), self.loop)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--relay", default=DEFAULT_RELAY)
    ap.add_argument("--headless", action="store_true", help="без окон, сразу соглашается (для проверки)")
    ap.add_argument("--code", default=None)
    args = ap.parse_args()

    if IS_WIN:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            user32.SetProcessDPIAware()

    with MSS() as sct:
        mon = dict(sct.monitors[1])  # основной монитор

    inp = WinInput() if IS_WIN else FakeInput()
    holder = {}
    ui = HeadlessUI() if args.headless else TkUI(mon, on_stop=lambda: holder["agent"].stop())
    agent = Agent(args.relay, ui, inp, mon, args.code)
    holder["agent"] = agent

    t = threading.Thread(target=lambda: asyncio.run(agent.main()), daemon=True)
    t.start()
    try:
        ui.run()
        if args.headless:
            while t.is_alive():
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        agent.stop()


if __name__ == "__main__":
    main()

"""Preferences shared by the map overlay and its Windows settings dialog."""
import ctypes
import json
import os
from pathlib import Path
import string
import tkinter as tk
from tkinter import ttk

DATA_DIR = Path(os.environ["USERPROFILE"]) / ".teyvat-overlay"
FILE = DATA_DIR / "settings.json"


def legacy_profiles():
    local = Path(os.environ["LOCALAPPDATA"])
    yield local / "GenshinChestHUD"
    for package in (local / "Packages").glob("OpenAI.Codex_*"):
        yield package / "LocalCache" / "Local" / "GenshinChestHUD"


def migrate_settings():
    if FILE.exists():
        return
    for folder in legacy_profiles():
        try:
            source = (folder / "settings.json").read_bytes()
            json.loads(source)
            FILE.parent.mkdir(parents=True, exist_ok=True)
            with FILE.open("xb") as target:
                target.write(source)
            return
        except (OSError, ValueError):
            continue
GROUPS = {"chests": "Сундуки", "oculi": "Окулы", "seelies": "Феи и маниту",
          "challenges": "Испытания", "puzzles": "Загадки и механизмы"}
PALETTE = {"oculi": "#70dcff", "seelies": "#75efcc", "challenges": "#ff8984", "puzzles": "#d6a1ff"}
ACTIONS = {
    "mark": ("Отметить под курсором", "Ctrl+Shift+J"),
    "nearest": ("Снять ближайшую метку", "Ctrl+Shift+H"),
    "dialog_skip": ("Автоповтор F для диалогов", "Ctrl+Shift+F12"),
    "undo": ("Отменить отметку", "Ctrl+Shift+K"),
    "undo_alt": ("Отмена · запасная", "Ctrl+Alt+Backspace"),
    "debug": ("Записать отладку", "Ctrl+Shift+F10"),
    "debug_alt": ("Отладка · запасная", "Ctrl+Shift+L"),
    "settings": ("Открыть настройки", "Ctrl+Shift+F11"),
    "quit": ("Закрыть оверлей", "Ctrl+Alt+End"),
    "map": ("Карта в игре", "M"),
    "interact": ("Взаимодействие в игре", "F"),
}
KEYS = {c: ord(c) for c in string.ascii_uppercase + string.digits}
KEYS.update({f"F{i}": 111+i for i in range(1,25)})
KEYS.update(Backspace=8, Tab=9, Space=32, End=35, Home=36, Insert=45, Delete=46)
MODS = {"Ctrl": (2,17), "Shift": (4,16), "Alt": (1,18)}
DEFAULT_KEYS = {action: value for action, (_,value) in ACTIONS.items()}


def parse(binding):
    *mods, key = binding.split("+")
    return sum(MODS[name][0] for name in mods), KEYS[key]


def load():
    migrate_settings()
    try:
        raw = json.loads(FILE.read_text("utf-8"))
        groups = [g for g in raw["groups"] if g in GROUPS]
        keys = {**DEFAULT_KEYS, **{k:v for k,v in raw["keys"].items() if k in ACTIONS}}
        for action in ("nearest", "dialog_skip"):
            if action not in raw["keys"]:
                used = {parse(value) for key, value in keys.items() if key != action}
                keys[action] = next(value for value in (DEFAULT_KEYS[action],
                                    *(f"Ctrl+Shift+F{i}" for i in range(1, 25)))
                                    if parse(value) not in used)
        if len({parse(v) for v in keys.values()}) != len(keys):
            raise ValueError("duplicate shortcuts")
        resolution = raw.get("resolution")
        if not (isinstance(resolution, list) and len(resolution) == 2
                and all(type(n) is int for n in resolution)
                and 480 <= resolution[0] <= 16384 and 320 <= resolution[1] <= 16384):
            resolution = None
        return groups, keys, resolution
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return list(GROUPS), DEFAULT_KEYS.copy(), None


def show(window):
    groups, keys, resolution = load()
    window.title("Настройки карты Тейвата")
    window.resizable(False, False)
    outer = ttk.Frame(window, padding=18)
    outer.pack(fill="both", expand=True)
    tabs = ttk.Notebook(outer)
    tabs.pack(fill="both", expand=True)
    layers = ttk.Frame(tabs, padding=14)
    keyboard = ttk.Frame(tabs, padding=14)
    tabs.add(layers, text="  Метки карты  ")
    tabs.add(keyboard, text="  Клавиши  ")
    display = ttk.Frame(tabs, padding=14)
    tabs.add(display, text="  Экран  ")
    automatic = tk.BooleanVar(window, resolution is None)
    width, height = (tk.StringVar(window, str(n)) for n in (resolution or (1920, 1080)))
    ttk.Checkbutton(display, text="Определять по окну игры", variable=automatic).grid(
        row=0, columnspan=2, sticky="w", pady=(0, 12))
    for row, label, value in ((1, "Ширина, px", width), (2, "Высота, px", height)):
        ttk.Label(display, text=label).grid(row=row, column=0, sticky="w", pady=5)
        ttk.Entry(display, textvariable=value, width=12).grid(row=row, column=1, padx=12)
    ttk.Label(display, text="Для ручной настройки сними галочку и укажи разрешение из настроек Genshin Impact.",
              wraplength=310).grid(row=3, columnspan=2, sticky="w", pady=10)
    ttk.Label(layers, text="Показывать на большой карте и мини-карте").grid(row=0,column=0,columnspan=2,pady=(0,10),sticky="w")
    checks = {g:tk.BooleanVar(window, g in groups) for g in GROUPS}
    def select(only):
        for g, var in checks.items():
            var.set(only is None or g == only)
    for row, (g, label) in enumerate(GROUPS.items(),1):
        ttk.Checkbutton(layers,text=label,variable=checks[g]).grid(row=row,column=0,sticky="w",pady=5)
        ttk.Button(layers,text="Только эти",command=lambda g=g:select(g)).grid(row=row,column=1,padx=(14,0))
    ttk.Button(layers,text="Включить все",command=lambda:select(None)).grid(row=7,column=0,sticky="w",pady=12)
    msg=tk.StringVar(window)
    active=None
    buttons={}
    def capture(action):
        nonlocal active
        if active:
            buttons[active].configure(text=keys[active])
        active=action
        window.focus_set()
        buttons[action].configure(text="Нажми сочетание…")
        msg.set("Esc — отменить ввод")
    def keypress(event):
        nonlocal active
        if active is None:
            return
        if event.keycode == 27:
            buttons[active].configure(text=keys[active]);active=None;msg.set("")
            return "break"
        key=next((k for k,v in KEYS.items() if v==event.keycode),None)
        if key is None:
            return "break"
        mods=[name for name,(_,vk) in MODS.items() if ctypes.windll.user32.GetKeyState(vk)&0x8000]
        binding="+".join([*mods,key])
        if any(v==binding for k,v in keys.items() if k!=active):
            msg.set("Это сочетание уже назначено другому действию")
            return "break"
        keys[active]=binding
        buttons[active].configure(text=binding);active=None;msg.set("")
        return "break"
    window.bind("<KeyPress>",keypress)
    for row,(act,(label,_)) in enumerate(ACTIONS.items()):
        ttk.Label(keyboard,text=label).grid(row=row,column=0,sticky="w",padx=(0,18),pady=2)
        buttons[act]=ttk.Button(keyboard,text=keys[act],width=23,command=lambda act=act:capture(act))
        buttons[act].grid(row=row,column=1)
    ttk.Label(keyboard,text="Для карты и взаимодействия укажи клавиши из настроек игры.",wraplength=340).grid(row=len(ACTIONS),columnspan=2,sticky="w",pady=8)
    ttk.Label(outer,textvariable=msg,wraplength=345).pack(anchor="w",pady=5)
    def save():
        if active:
            msg.set("Заверши ввод сочетания или нажми Esc")
            return
        resolution = None
        if not automatic.get():
            try:
                w, h = int(width.get()), int(height.get())
                if not (480 <= w <= 16384 and 320 <= h <= 16384):
                    raise ValueError
                resolution = [w, h]
            except ValueError:
                msg.set("Введи целые числа. Ширина 480–16384, высота 320–16384.")
                return
        try:
            FILE.parent.mkdir(exist_ok=True,parents=True)
            temp=FILE.with_suffix(f".{os.getpid()}.tmp")
            temp.write_text(json.dumps({"groups":[g for g,v in checks.items() if v.get()],
                                        "keys":keys, "resolution":resolution},ensure_ascii=False),encoding="utf-8")
            temp.replace(FILE)
        except OSError as error:
            msg.set(str(error));return
        window.destroy()
    ttk.Button(outer,text="Сохранить",command=save).pack(side="right")
    ttk.Button(outer,text="Отмена",command=window.destroy).pack(side="right",padx=6)
    window.lift()


if __name__=="__main__":
    root=tk.Tk()
    show(root)
    root.mainloop()

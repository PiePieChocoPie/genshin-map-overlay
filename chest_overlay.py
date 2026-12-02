"""Chest-only HUD for the Windows edition of Genshin Impact."""
import asyncio
from collections import deque
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime
import json
import logging
import os
import re
import sys
from pathlib import Path
import threading
import time
import tkinter as tk
import overlay_settings as prefs

import cv2
import mss
import numpy as np
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter

BASE = Path(__file__).resolve().parent
STATE = prefs.DATA_DIR
STATE.mkdir(exist_ok=True)
user = ct.windll.user32
user.GetAncestor.restype = wt.HWND
user.GetForegroundWindow.restype = wt.HWND
cv2.setNumThreads(1)
COLORS = {"common": "#f7dfac", "exquisite": "#81dfac", "precious": "#8abfff",
          "luxurious": "#e4aaff", "remarkable": "#ffd35e", "puzzle": "#92ddea"}
WORDS = {"common": ("обычный", "common"), "exquisite": ("богатый", "exquisite"),
         "precious": ("драгоценный", "precious"), "luxurious": ("роскошный", "luxurious"),
         "remarkable": ("удивительный", "remarkable")}
REWARDS = ("опыт приключений", "камень истока", "печать анемо", "печать гидро",
           "печать луны", "adventure exp", "primogem", "hydro sigil", "lunar sigil")
CHEST_REWARD_WINDOW = 5
OCULUS_NAMES = {
    "o5": ("анемокул", "anemoculus"), "o6": ("геокул", "geoculus"),
    "o194": ("электрокул", "electroculus"), "o403": ("дендрокул", "dendroculus"),
    "o508": ("гидрокул", "hydroculus"), "o626": ("пирокул", "pyroculus"),
    "o694": ("лунокул", "lunoculus"), "o833": ("криокул", "cryoculus"),
}


class TerrainMatcher:
    """North-up open-world minimap fallback for terrain with few distinctive landmarks."""
    def __init__(self):
        with np.load(BASE / "chest_data/overview.npz") as data:
            self.map = data["gray"].astype(np.float32)
            self.origin = data["origin"]
        self.side = 38
        mask = np.zeros((self.side, self.side), np.float32)
        cv2.circle(mask, (19, 19), 17, 1, -1)
        cv2.circle(mask, (19, 19), 4, 0, -1)
        self.mask = mask
        area = mask.sum()
        sums = cv2.matchTemplate(self.map, mask, cv2.TM_CCORR)
        squares = cv2.matchTemplate(self.map**2, mask, cv2.TM_CCORR)
        self.norm = np.sqrt(np.maximum(squares - sums*sums/area, area*16))
        self.last = None
        self.next_search = 0

    def search(self, query, norm, x, y, width, height):
        region = self.map[y:y+height+self.side-1, x:x+width+self.side-1]
        scores = cv2.matchTemplate(region, query, cv2.TM_CCORR)
        scores /= self.norm[y:y+height, x:x+width] * norm
        _, best, _, (u, v) = cv2.minMaxLoc(scores)
        if best < .70:
            return
        scores[max(0,v-4):v+5, max(0,u-4):u+5] = -1
        if best - scores.max() < .055:
            return
        return x+u, y+v

    def locate(self, gray):
        query = cv2.resize(gray, (self.side, self.side), interpolation=cv2.INTER_AREA).astype(np.float32)
        query = (query - (query*self.mask).sum()/self.mask.sum()) * self.mask
        norm = np.linalg.norm(query)
        if norm < 90:
            return
        height, width = self.norm.shape
        hit = None
        if self.last:
            u,v = self.last
            x,y = max(0,u-16), max(0,v-16)
            hit = self.search(query, norm, x, y, min(width-x,33), min(height-y,33))
        if hit is None and time.monotonic() >= self.next_search:
            self.next_search = time.monotonic()+1.5
            hit = self.search(query, norm, 0, 0, width, height)
        if hit is None:
            return
        self.last = hit
        x,y = self.origin + 4*np.array(hit)
        scale = self.side*4/184
        return np.float64([[scale, 0, x], [0, scale, y]])


class Matcher:
    def __init__(self):
        with np.load(BASE / "chest_data/surface.npz") as ref:
            self.xy = ref["xy"]
            self.index = cv2.FlannBasedMatcher(dict(algorithm=1, trees=3), dict(checks=42))
            self.index.add([ref["desc"].astype(np.float32)])
        self.index.train()
        with np.load(BASE / "chest_data/pyramid.npz") as ref:
            self.pyramid_xy = ref["xy"]
            self.pyramid_desc = ref["desc"].astype(np.float32)
        with np.load(BASE / "chest_data/eastern-coast.npz") as ref:
            self.coast_reference = ref["xy"], ref["desc"].astype(np.float32)
        self.detail_matcher = cv2.BFMatcher()
        self.sift = cv2.SIFT_create(nfeatures=160, contrastThreshold=0.014)
        self.map_sift = cv2.SIFT_create(nfeatures=1100, contrastThreshold=0.012)
        self.mask = np.zeros((184, 184), np.uint8)
        cv2.circle(self.mask, (92, 92), 88, 255, -1)
        cv2.circle(self.mask, (92, 92), 14, 0, -1)
        self.terrain = TerrainMatcher()
        self.map_anchor = None
        self.visible_layer = None

    def remember_visible_layer(self, image, transform):
        # The game draws the selected floor over the surface map. Store
        # landmarks from that floor in the common world coordinate system.
        height, width = image.shape[:2]
        x, y = width//4, height//5
        patch = image[y:height-y, x:width-x]
        gray = self.map_gray(patch, (patch.shape[1], patch.shape[0]), max(3, round(height/240)))
        keys, desc = self.map_sift.detectAndCompute(gray, None)
        if desc is not None and len(desc) >= 20:
            pixels = np.float32([(k.pt[0]+x, k.pt[1]+y) for k in keys])
            self.visible_layer = (pixels @ transform[:, :2].T + transform[:, 2], desc)

    @staticmethod
    def map_gray(image, size, marker_radius):
        # The shared desktop includes our chest icons. Remove their dark outline
        # and interior only from the working copy used to register the map.
        gray = cv2.cvtColor(image, cv2.COLOR_BGRA2GRAY)
        low, high = (24, 37, 48), (24, 37, 48)  # Tk outline #302518 in BGR
        if image.shape[2] == 4:
            low, high = (*low, 0), (*high, 255)
        outline = cv2.inRange(image, low, high)
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
        if cv2.countNonZero(outline):
            mask = cv2.dilate(outline, np.ones((2*marker_radius+1,)*2, np.uint8))
            mask = cv2.resize(mask, size, interpolation=cv2.INTER_AREA)
            gray = cv2.inpaint(gray, mask, 3, cv2.INPAINT_NS)
        return gray

    def locate(self, image):
        gray = self.map_gray(image, (184, 184), 4)
        keys, desc = self.sift.detectAndCompute(gray, self.mask)
        matrix = self.fit(keys, desc, 6, 260, .16, 1.6)
        if matrix is None:
            matrix = self.fit(keys, desc, 9, 430, .23, .34,
                              reference=(self.pyramid_xy, self.pyramid_desc))
        if matrix is not None and matrix[0, 0] > 0 and abs(matrix[1, 0]) < .075*matrix[0, 0]:
            return matrix
        matrix = self.fit(keys, desc, 8, 330, .65, 1.05, reference=self.coast_reference)
        if matrix is not None and matrix[0, 0] > 0 and abs(matrix[1, 0]) < .055*matrix[0, 0]:
            return matrix
        if self.visible_layer is not None:
            matrix = self.fit(keys, desc, 12, 600, .15, 1.65, reference=self.visible_layer)
            if matrix is not None and matrix[0, 0] > 0 and abs(matrix[1, 0]) < .055*matrix[0, 0]:
                return matrix
        terrain = self.terrain.locate(gray)
        if terrain is not None:
            return terrain
        # City zoom changes the size of map features, independently of display resolution.
        for side in (124, 248):
            scale = side / 184
            query = cv2.resize(gray, (side, side), interpolation=cv2.INTER_LINEAR)
            mask = cv2.resize(self.mask, (side, side), interpolation=cv2.INTER_NEAREST)
            keys, desc = self.sift.detectAndCompute(query, mask)
            for reference in (None, (self.pyramid_xy, self.pyramid_desc)):
                alternate = self.fit(keys, desc, 10, 480*scale**2, .15/scale, 1.65/scale,
                                     reference=reference)
                if (alternate is not None and alternate[0, 0] > 0
                        and abs(alternate[1, 0]) < .055*alternate[0, 0]):
                    alternate[:, :2] *= scale
                    return alternate

    def world_map(self, image):
        height, width = image.shape[:2]
        # Keep HUD controls and the circular minimap outside the search area.
        left, top = int(.13*width), int(.11*height)
        crop = image[top:int(.89*height), left:int(.87*width)]
        ratio = min(1., 640/crop.shape[1])
        size = (round(crop.shape[1]*ratio), round(crop.shape[0]*ratio))
        gray = self.map_gray(crop, size, max(3, round(height/240)))
        if self.map_anchor is not None:
            previous, points, anchor_matrix = self.map_anchor
            if previous.shape == gray.shape:
                delta = self.map_motion(previous, gray, points)
                if delta is not None:
                    matrix = (np.vstack((anchor_matrix, [0,0,1])) @
                              np.vstack((cv2.invertAffineTransform(delta), [0,0,1])))[:2]
                    return self.screen_transform(matrix, ratio, left, top)
            self.map_anchor = None
        keys, desc = self.map_sift.detectAndCompute(gray, None)
        matrix = self.fit(keys, desc, 10, .045*gray.size, .06, 20)
        if matrix is None or matrix[0, 0] <= 0 or abs(matrix[1, 0]) > .025*matrix[0, 0]:
            return
        points = cv2.goodFeaturesToTrack(gray, 120, .012, 13)
        if points is not None and len(points) >= 12:
            self.map_anchor = gray, points, matrix
        return self.screen_transform(matrix, ratio, left, top)

    @staticmethod
    def map_motion(previous, gray, points):
        if cv2.mean(cv2.absdiff(previous, gray))[0] < .6:
            return np.eye(2, 3)
        moved, status, error = cv2.calcOpticalFlowPyrLK(previous, gray, points, None,
                                                        winSize=(21,21), maxLevel=3)
        keep = (status.ravel() == 1) & (error.ravel() < 13)
        if keep.sum() < 12:
            return
        src, dst = points[keep], moved[keep]
        delta, valid = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC,
                                                   ransacReprojThreshold=1.4)
        if delta is None or valid.sum() < max(12, .65*len(src)):
            return
        anchors = dst[valid.ravel().astype(bool)]
        if cv2.contourArea(cv2.convexHull(anchors)) < .12*gray.size:
            return
        if .65 < delta[0,0] < 1.5 and abs(delta[1,0]) < .008:
            return delta

    @staticmethod
    def screen_transform(matrix, ratio, left, top):
        matrix = matrix.copy()
        matrix[:, :2] *= ratio
        matrix[:, 2] -= matrix[:, :2] @ [left, top]
        return matrix

    def fit(self, keys, desc, minimum, area, min_scale, max_scale, reference=None):
        if desc is None or len(keys) < minimum:
            return
        if reference is None:
            xy, pairs, ratio = self.xy, self.index.knnMatch(desc, k=2), .78
        else:
            xy, descriptors = reference
            pairs, ratio = self.detail_matcher.knnMatch(desc, descriptors, k=2), .83
        good = [a for a, b in pairs if a.distance < ratio * b.distance]
        if len(good) < minimum:
            return
        screen = np.float32([keys[m.queryIdx].pt for m in good])
        world = xy[[m.trainIdx for m in good]]
        matrix, valid = cv2.estimateAffinePartial2D(screen, world, method=cv2.RANSAC,
                                                    ransacReprojThreshold=2.2)
        if matrix is None or valid.sum() < minimum:
            return
        anchors = screen[valid.ravel().astype(bool)]
        if cv2.contourArea(cv2.convexHull(anchors)) < area:
            return
        scale = np.linalg.norm(matrix[0, :2])
        if min_scale < scale < max_scale:
            return matrix


def game_rect():
    hwnd = user.GetForegroundWindow()
    title = ct.create_unicode_buffer(192)
    user.GetWindowTextW(hwnd, title, len(title))
    if title.value not in ("Genshin Impact", "原神"):
        return
    rect, origin = wt.RECT(), wt.POINT()
    user.GetClientRect(hwnd, ct.byref(rect))
    user.ClientToScreen(hwnd, ct.byref(origin))
    if rect.bottom > 300:
        return origin.x, origin.y, rect.right, rect.bottom


def game_viewport(rect, resolution):
    if resolution is None:
        return rect
    x, y, width, height = rect
    ref_width, ref_height = resolution
    scale = min(width / ref_width, height / ref_height)
    view_width, view_height = round(ref_width * scale), round(ref_height * scale)
    return x + (width-view_width)//2, y + (height-view_height)//2, view_width, view_height


def read_state():
    path = STATE / "found.json"
    if path.exists():
        return json.loads(path.read_text())
    combined = {}
    for folder in prefs.legacy_profiles():
        source = folder / "found.json"
        try:
            items = json.loads(source.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(items, list) and all(type(item) is int for item in items):
            combined.update(dict.fromkeys(items))
    if combined:
        save_state(list(combined))
    return list(combined)


def save_state(items):
    temp = STATE / "found.tmp"
    temp.write_text(json.dumps(items))
    temp.replace(STATE / "found.json")


async def recognize(engine, image):
    height, width = image.shape[:2]
    writer = DataWriter()
    writer.write_bytes(image.tobytes())
    bitmap = SoftwareBitmap.create_copy_from_buffer(writer.detach_buffer(),
            BitmapPixelFormat.BGRA8, width, height, BitmapAlphaMode.IGNORE)
    try:
        result = await engine.recognize_async(bitmap)
        return result.text.lower()
    finally:
        bitmap.close()
        writer.close()


class DebugCapture:
    duration = 15
    interval = .25

    def __init__(self):
        self.lock = threading.Lock()
        self.journal = None
        self.started = 0
        self.finished = 0
        self.result = ""

    def start(self):
        if self.journal is not None:
            return
        folder = STATE / "debug" / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        try:
            folder.mkdir(parents=True)
            with self.lock:
                self.started = time.monotonic()
                self.journal = (folder / "events.jsonl").open("x", encoding="utf-8", buffering=1)
            self.event("start", duration=self.duration, interval=self.interval)
            logging.info("debug recording started: %s", folder)
            threading.Thread(target=self.capture, args=(folder,), daemon=True).start()
        except OSError:
            self.finish("Ошибка записи отладки")
            logging.exception("debug capture could not start")

    def event(self, name, **fields):
        with self.lock:
            if self.journal is not None:
                try:
                    row = dict(t=round(time.monotonic()-self.started, 3), event=name, **fields)
                    self.journal.write(json.dumps(row, ensure_ascii=False) + "\n")
                except OSError:
                    logging.exception("debug journal write failed")

    def minimap_miss(self, crop, rect, window, resolution, interact):
        with self.lock:
            if self.journal is None:
                return
            stamp = round((time.monotonic()-self.started)*1000)
            path = Path(self.journal.name).with_name(f"minimap-{stamp:05d}ms.png")
        try:
            ok, png = cv2.imencode(".png", crop)
            if ok:
                path.write_bytes(png.tobytes())
            self.event("minimap_unmatched", interact=interact, crop=path.name if ok else None,
                       rect=rect, window=window, resolution=resolution)
        except OSError:
            logging.exception("debug minimap write failed")

    def finish(self, result):
        with self.lock:
            if self.journal is not None:
                self.journal.close()
            self.result = result
            self.finished = time.monotonic()
            self.journal = None

    def status(self):
        now = time.monotonic()
        if self.journal is not None:
            return f"Отладка · {max(0, self.duration-int(now-self.started))} с"
        return self.result if now-self.finished < 3 else ""

    def capture(self, folder):
        count = 0
        reason = "timeout"
        try:
            with mss.MSS() as grabber:
                while time.monotonic()-self.started < self.duration:
                    tick = time.monotonic()
                    rect = game_rect()
                    if not rect:
                        reason = "game lost focus"
                        break
                    x, y, w, h = rect
                    shot = np.asarray(grabber.grab(dict(left=x, top=y, width=w, height=h)))
                    if game_rect() != rect:
                        reason = "window changed"
                        break
                    stamp = round((tick-self.started)*1000)
                    name = f"{stamp:05d}ms.jpg"
                    ok, jpeg = cv2.imencode(".jpg", shot, [cv2.IMWRITE_JPEG_QUALITY, 88])
                    if not ok:
                        raise OSError("JPEG encoding failed")
                    (folder / name).write_bytes(jpeg.tobytes())
                    count += 1
                    self.event("frame", file=name, captured_ms=stamp, rect=rect)
                    time.sleep(max(0, tick+self.interval-time.monotonic()))
        except Exception:
            reason = "capture error"
            logging.exception("debug capture failed")
        finally:
            self.event("end", frames=count, reason=reason)
            self.finish(f"Отладка · кадров: {count}" if reason != "capture error" else "Ошибка записи отладки")


class MinimapContinuity:
    def __init__(self):
        self.anchor = None

    def update(self, crop, transform, now, geometry):
        if transform is None and self.anchor is None:
            return None
        gray = cv2.resize(cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY), (184, 184))
        if transform is not None:
            self.anchor = gray, transform, now, geometry
            return transform
        previous, matrix, confirmed_at, previous_geometry = self.anchor
        if geometry != previous_geometry or now-confirmed_at > 2:
            self.anchor = None
            return None
        mask = np.zeros_like(gray)
        cv2.circle(mask, (92, 92), 76, 255, -1)
        cv2.circle(mask, (92, 92), 18, 0, -1)
        points = cv2.goodFeaturesToTrack(previous, 85, .015, 8, mask=mask)
        if points is None or len(points) < 12:
            return None
        motion = Matcher.map_motion(previous, gray, points)
        if motion is None or abs(motion[0, 0]-1) > .08:
            return None
        inverse = cv2.invertAffineTransform(motion)
        tracked = matrix @ np.vstack((inverse, [0, 0, 1]))
        self.anchor = gray, tracked, confirmed_at, geometry
        return tracked


class KeyboardInput(ct.Structure):
    _fields_ = [("vk", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("extra", ct.c_size_t)]


class MouseInput(ct.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG), ("data", wt.DWORD),
                ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ct.c_size_t)]


class InputData(ct.Union):
    _fields_ = [("keyboard", KeyboardInput), ("mouse", MouseInput)]


class WindowsInput(ct.Structure):
    _fields_ = [("type", wt.DWORD), ("data", InputData)]


def send_dialogue_key(release):
    stroke = WindowsInput(1, InputData(keyboard=KeyboardInput(0, 0x21, 0x0A if release else 0x08)))
    return user.SendInput(1, ct.byref(stroke), ct.sizeof(stroke)) == 1


class DialogueRepeat:
    def __init__(self):
        self.enabled = False
        self.pressed = False
        self.deadline = 0

    def release(self):
        if self.pressed:
            self.pressed = not send_dialogue_key(True)

    def tick(self, now, allowed):
        if not self.enabled or not allowed:
            self.release()
        elif now >= self.deadline:
            if self.pressed:
                self.release()
                self.deadline = now + .12
            elif not user.GetAsyncKeyState(ord("F")) & 0x8000:
                if not send_dialogue_key(False):
                    self.enabled = False
                    logging.warning("Windows refused to send dialogue key F")
                    return False
                self.pressed = True
                self.deadline = now + .045


class HUD:
    def __init__(self, root):
        self.root = root
        self.canvas = tk.Canvas(root, bg="#010203", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        root.overrideredirect(True)
        root.attributes("-topmost", True, "-transparentcolor", "#010203")
        root.update_idletasks()
        hwnd = user.GetAncestor(root.winfo_id(), 2)
        flags = user.GetWindowLongW(hwnd, -20)
        user.SetWindowLongW(hwnd, -20, flags | 0x20 | 0x80000 | 0x08000000 | 0x80)
        root.withdraw()
        self.matcher = Matcher()
        self.minimap_continuity = MinimapContinuity()
        self.chests = json.loads((BASE / "chest_data/chests.json").read_bytes())
        extra = json.loads((BASE / "chest_data/exploration.json").read_bytes())
        self.catalog = extra["types"]
        assets = BASE / "chest_data"
        self.tips = json.loads((assets / "tips.json").read_bytes())
        self.tip_directions = json.loads((assets / "tip_directions.json").read_bytes())
        icon_types = json.loads((assets / "marker_icons.json").read_bytes())
        self.icon_indices = {code: i for i, code in enumerate(icon_types)}
        self.icon_atlas = cv2.imdecode(np.frombuffer((assets / "marker_icons.png").read_bytes(),
                                                    np.uint8), cv2.IMREAD_UNCHANGED)
        self.icons = {}
        self.points = self.chests + extra["points"]
        self.xy = np.array([row[1:3] for row in self.points])
        self.groups = np.array([self.catalog[r[3]][0] if r[3] in self.catalog else "chests" for r in self.points])
        self.oculi = np.flatnonzero(self.groups == "oculi")
        self.oculus_seen = {}
        titles = {"common":"Обычный сундук","exquisite":"Богатый сундук","precious":"Драгоценный сундук",
                  "luxurious":"Роскошный сундук","remarkable":"Удивительный сундук","puzzle":"Сундук механизма"}
        self.labels = {item:(self.catalog[k][1] if k in self.catalog else titles[k]) for item,_,_,k in self.points}
        self.settings_window = None
        self.settings_event = threading.Event()
        self.nearest_event = threading.Event()
        self.dialog_repeat = DialogueRepeat()
        self.quit_event = threading.Event()
        self.settings_stamp = None
        self.next_settings_check = 0
        self.found = read_state()
        self.capture = mss.MSS()
        languages = [l.language_tag for l in OcrEngine.available_recognizer_languages]
        lang = next((l for l in languages if l.startswith("ru")), None)
        self.ocr = (OcrEngine.try_create_from_language(Language(lang)) if lang
                    else OcrEngine.try_create_from_user_profile_languages())
        self.pending = None
        self.loop = asyncio.new_event_loop()
        self.reward_visible = False
        self.notice = ""
        self.notice_until = 0
        self.geometry = None
        self.on_world_map = False
        self.next_map_check = 0
        self.map_hint_until = 0
        self.map_key = threading.Event()
        self.interact_key = threading.Event()
        self.escape_key = threading.Event()
        self.tick_timer = None
        self.drawn_world = None
        self.map_targets = ()
        self.hovered = None
        self.load_preferences()
        self.actions = deque()
        self.debug = DebugCapture()
        logging.info("ready, OCR languages %s, desktop capture enabled", languages)

    def grab(self, x, y, w, h):
        return np.asarray(self.capture.grab(dict(left=x, top=y, width=w, height=h)))

    def text(self, x, y, w, h):
        return self.loop.run_until_complete(recognize(self.ocr, self.grab(x, y, w, h)))

    def reward_text(self, rect):
        x, y, w, h = rect
        return self.text(x+int(w*.015), y+int(h*.36), int(w*.32), int(h*.44))

    def check_oculus(self, nearby, distances, rewards, now):
        text = rewards.casefold()
        for kind, names in OCULUS_NAMES.items():
            received = "получено" in text or "obtained" in text
            suffix = r"\b" if received else r"\b\s*[xх×]\s*1\b"
            if not any(re.search(rf"\b{name}{suffix}", text) for name in names):
                continue
            last = self.oculus_seen.get(kind, float("-inf"))
            self.oculus_seen[kind] = now
            if now - last < 2:
                continue
            eligible = [i for i in nearby if self.points[i][3] == kind]
            self.debug.event("oculus_reward", text=rewards, kind=kind,
                             matches=[self.points[i][0] for i in eligible])
            if len(eligible) != 1:
                continue
            item = self.points[eligible[0]][0]
            if item in self.found:
                continue
            updated = self.found + [item]
            save_state(updated)
            self.found = updated
            logging.info("confirmed oculus %d at distance %.1f", item, distances[eligible[0]])
            self.debug.event("saved_oculus", id=item)

    def check_opening(self, candidates, rect, now, distances=None, rewards=None):
        if not self.ocr:
            self.debug.event("ocr_unavailable")
            return
        x, y, w, h = rect
        def region(left, top, width, height):
            return self.text(x+int(w*left), y+int(h*top), int(w*width), int(h*height))
        raw_prompt = region(.53, .37, .28, .30)
        prompt = re.sub(r"[\W_]+", "", raw_prompt.casefold())
        if len(candidates) and "сундук" not in prompt and "chest" not in prompt:
            # White interaction text can disappear in OCR against a bright scene.
            crop = self.grab(x+int(w*.53), y+int(h*.37), int(w*.28), int(h*.30))
            gray = cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY)
            _, contrast = cv2.threshold(gray, 185, 255, cv2.THRESH_BINARY)
            result = self.loop.run_until_complete(
                recognize(self.ocr, cv2.cvtColor(contrast, cv2.COLOR_GRAY2BGRA)))
            cleaned = re.sub(r"[\W_]+", "", result.casefold())
            if "сундук" in cleaned or "chest" in cleaned:
                raw_prompt, prompt = result, cleaned
        # The adjective alone is insufficient: artifacts can also be called precious.
        has_chest = "сундук" in prompt or "chest" in prompt
        kind = next((k for k, words in WORDS.items() if any(word in prompt for word in words)), None)
        if has_chest and "драгоцен" in prompt:
            kind = "precious"
        close = []
        for idx in candidates:
            marker_kind = self.chests[idx][3]
            if distances is not None and distances[idx] >= 12 and marker_kind != kind:
                continue
            if kind is None or marker_kind in (kind, "puzzle"):
                close.append(idx)
        if kind and distances is not None and len(close) > 1:
            nearest, runner_up = sorted(close, key=distances.__getitem__)[:2]
            if distances[nearest] < 3 and distances[runner_up] - distances[nearest] > 5:
                close = [nearest]
        if rewards is None:
            rewards = self.reward_text(rect)
        reward = any(word in rewards for word in REWARDS)
        if self.debug.journal is not None:
            self.debug.event("detection", prompt=raw_prompt, rewards=rewards, kind=kind,
                             has_chest=has_chest, reward=reward, previous_reward=self.reward_visible,
                             matches=[self.chests[i][0] for i in close],
                             pending=self.chests[self.pending[0]][0] if self.pending else None)
        if has_chest and len(close) == 1 and self.chests[close[0]][0] not in self.found:
            if self.pending is None or self.pending[0] != close[0]:
                logging.info("chest prompt near %d, OCR type=%s", self.chests[close[0]][0], kind)
            self.pending = (int(close[0]), now)
        elif self.pending:
            idx, last = self.pending
            if now - last > CHEST_REWARD_WINDOW or idx not in candidates or has_chest:
                self.pending = None
            elif not has_chest and reward and not self.reward_visible:
                item = self.chests[idx][0]
                updated = self.found + [item]
                save_state(updated)
                self.found = updated
                self.pending = None
                logging.info("confirmed chest %d", item)
                self.debug.event("saved", chest=item)
        self.reward_visible = reward

    def place_canvas(self, width, height, x, y):
        pos = f"{width}x{height}{x:+d}{y:+d}"
        if pos != self.geometry:
            self.root.geometry(pos)
            self.geometry = pos
        self.root.deiconify()

    def draw_symbol(self, x, y, r, kind, item):
        code = {"common": "o17", "exquisite": "o44", "precious": "o45",
                "luxurious": "o46", "remarkable": "o269", "puzzle": "o499"}.get(kind, kind)
        key = (code, r)
        if key not in self.icons:
            row, col = divmod(self.icon_indices[code], 16)
            tile = self.icon_atlas[row*64:(row+1)*64, col*64:(col+1)*64]
            pixels = cv2.resize(tile, (2*r+1, 2*r+1), interpolation=cv2.INTER_AREA)
            pixels[:, :, 3] = np.where(pixels[:, :, 3] >= 128, 255, 0)
            self.icons[key] = tk.PhotoImage(master=self.root, data=cv2.imencode(".png", pixels)[1].tobytes())
        self.canvas.create_image(x, y, image=self.icons[key], tags=(f"chest{item}",))

    def show_map_tip(self, item, width, height, origin_x, origin_y):
        self.canvas.delete("map_tip")
        self.hovered = item
        if item is None:
            return
        _, sx, sy, radius = next(t for t in self.map_targets if t[0] == item)
        x, y = sx-origin_x, sy-origin_y
        self.canvas.create_oval(x-radius-2, y-radius-2, x+radius+2, y+radius+2,
                                outline="#ffe9ad", width=2, tags="map_tip")
        body = self.tips.get(str(item))
        if not body:
            directions = ("северу", "северо-востоку", "востоку", "юго-востоку",
                          "югу", "юго-западу", "западу", "северо-западу")
            direction = directions[self.tip_directions[str(item)]]
            body = f"На карте объект к {direction} от ближайшей точки телепортации."
        title = self.canvas.create_text(0, 0, text=self.labels[item], anchor="nw",
                                        fill="#ffe1a3", font=("Segoe UI", 11, "bold"), tags="tip_text")
        title_box = self.canvas.bbox(title)
        self.canvas.create_text(0, title_box[3]+3, text=body, anchor="nw",
                                width=min(width-48, 350), fill="#f3f5fa", font=("Segoe UI", 10),
                                tags="tip_text")
        left, top, right, bottom = self.canvas.bbox("tip_text")
        tw, th = right-left+20, bottom-top+16
        bx = x+radius+8 if x+radius+8+tw <= width-4 else max(4, x-radius-8-tw)
        by = max(4, min(y-radius, height-th-4))
        panel = self.canvas.create_rectangle(bx, by, bx+tw, by+th, fill="#192332",
                                             outline="#9c8965", tags="map_tip")
        self.canvas.move("tip_text", bx+10-left, by+8-top)
        self.canvas.tag_lower(panel, "tip_text")
        self.canvas.addtag_withtag("map_tip", "tip_text")

    def draw_world(self, matrix, rect):
        x, y, width, height = rect
        self.place_canvas(width, height, x, y)
        inverse = cv2.invertAffineTransform(matrix)
        pixels = self.xy @ inverse[:, :2].T + inverse[:, 2]
        px, py = pixels.T
        visible = (px > 12) & (px < width-12) & (py > .075*height) & (py < .945*height)
        found = set(self.found)
        radius = max(7, round(height/120))
        targets = []
        for idx in np.flatnonzero(visible & self.enabled):
            item, _, _, kind = self.points[idx]
            if item in found:
                continue
            u, v = pixels[idx]
            self.draw_symbol(u, v, radius, kind, item)
            targets.append((item, x+u, y+v, radius))
        self.map_targets = tuple(targets)
        self.hovered = None
        self.canvas.create_text(width//2, height-18, tags=("shortcut",), text=f"{self.mark_shortcut} — отметить объект под курсором",
                                fill="#fff1c8", font=("Segoe UI", 10, "bold"))

    def target_at(self, x, y):
        # Later markers are drawn above earlier ones when their centers coincide.
        hits = [(abs(x-u)**2 + abs(y-v)**2, -order, item)
                for order, (item, u, v, r) in enumerate(self.map_targets)
                if abs(x-u) <= r+7 and abs(y-v) <= r+7]
        return min(hits)[2] if hits else None

    def load_preferences(self):
        groups, self.bindings, resolution = prefs.load()
        if resolution != getattr(self, "resolution", None):
            self.minimap_continuity.anchor = None
            self.matcher.map_anchor = None
            self.matcher.terrain.last = None
            self.next_map_check = 0
            self.pending = None
            self.reward_visible = False
        self.resolution = resolution
        self.key_codes = {k: prefs.parse(v) for k,v in self.bindings.items()}
        self.enabled = np.isin(self.groups, groups)
        # The known Pneumousia chest belongs to both chest and puzzle filters.
        if "puzzles" in groups:
            self.enabled[:len(self.chests)] |= [r[3] == "puzzle" for r in self.chests]
        self.drawn_world = None
        self.mark_shortcut = self.bindings["mark"]

    def open_settings(self):
        if self.settings_window is None or not self.settings_window.winfo_exists():
            self.settings_window = tk.Toplevel(self.root)
            prefs.show(self.settings_window)
        self.settings_window.deiconify()
        self.settings_window.lift()
        self.settings_window.focus_force()

    def key_action(self, action, cursor=None):
        if action == "mark":
            if cursor is None:
                cursor = wt.POINT()
                if not user.GetCursorPos(ct.byref(cursor)):
                    return
            self.queue_mark(cursor.x, cursor.y)
        elif action.startswith("undo"):
            self.actions.append(("undo",))
        elif action == "nearest":
            self.nearest_event.set()
        elif action == "dialog_skip":
            self.dialog_repeat.enabled = not self.dialog_repeat.enabled
            self.notice = ("Автоповтор F включён" if self.dialog_repeat.enabled
                           else "Автоповтор F выключен")
            self.notice_until = time.monotonic() + 2
        elif action.startswith("debug"):
            self.debug.start()
        elif action == "settings":
            self.settings_event.set()
        elif action == "quit":
            self.quit_event.set()
        elif action == "map":
            self.map_key.set()
        elif action == "interact":
            self.interact_key.set()

    def listen_map_keys(self):
        ids = {action:i for i,action in enumerate(prefs.ACTIONS,1)}
        previous = set()
        registered = {}
        held = set()
        message = wt.MSG()
        while True:
            focused = bool(game_rect())
            codes = self.key_codes
            active = {(action,mods,key) for action,(mods,key) in codes.items()
                      if focused and (action != "mark" or self.on_world_map)
                      and (action != "nearest" or not self.on_world_map)}
            for action,mods,key in previous - active:
                if registered.pop(action, False):
                    user.UnregisterHotKey(None, ids[action])
                held.discard(action)
            for action,mods,key in active - previous:
                if action not in ("map", "interact"):
                    registered[action] = bool(user.RegisterHotKey(None, ids[action], 0x4000|mods, key))
                    logging.info("shortcut %s %s: %s", action, self.bindings[action],
                                 "registered" if registered[action] else "polling fallback")
            previous = active
            while user.PeekMessageW(ct.byref(message), None, 0x312, 0x312, 1):
                if not focused:
                    continue
                for action,mods,key in active:
                    if (message.wParam == ids[action] and registered.get(action)
                            and (message.lParam >> 16) == key and (message.lParam & 15) == mods):
                        self.key_action(action, message.pt)
                        break
            modifiers = sum(bit for bit,vk in prefs.MODS.values() if user.GetAsyncKeyState(vk)&0x8000)
            down = {action for action,mods,key in active if not registered.get(action)
                    and mods == modifiers and user.GetAsyncKeyState(key)&0x8000}
            if focused and self.on_world_map and user.GetAsyncKeyState(0x1B)&0x8000:
                down.add("escape")
            for action in down - held:
                if action == "escape":
                    self.escape_key.set()
                else:
                    self.key_action(action)
            held = down
            if self.dialog_repeat.tick(time.monotonic(), focused and not self.on_world_map and not modifiers) is False:
                self.notice = "Windows заблокировала F. Проверь права запуска."
                self.notice_until = time.monotonic() + 5
            time.sleep(.016)

    def queue_mark(self, x, y):
        item = self.target_at(x, y)
        logging.info("map shortcut pressed at %d,%d target=%s", x, y, item)
        if item is not None:
            self.actions.append(("mark", time.monotonic(), item, x, y))

    def nearest_marker(self, distances, transform):
        found = set(self.found)
        radius = min(160, 87*np.linalg.norm(transform[0, :2]))
        candidates = [idx for idx in np.flatnonzero(self.enabled & (distances < radius))
                      if self.points[idx][0] not in found]
        return min(candidates, key=distances.__getitem__, default=None)

    def mark_nearest(self, idx):
        if idx is not None:
            item = self.points[idx][0]
            updated = self.found + [item]
            save_state(updated)
            self.found = updated
            self.drawn_world = None
            if self.pending and self.chests[self.pending[0]][0] == item:
                self.pending = None
            self.notice = f"Отмечено: {self.labels[item]}"
            logging.info("manually marked nearest object %d", item)
        else:
            self.notice = "На мини-карте нет доступных меток"
        self.notice_until = time.monotonic() + 2

    def apply_actions(self, world_map):
        while self.actions:
            action = self.actions.popleft()
            if action[0] == "undo":
                if self.found:
                    restored = self.found[-1]
                    updated = self.found[:-1]
                    save_state(updated)
                    self.found = updated
                    self.drawn_world = None
                    self.notice = "Последняя отметка отменена"
                    logging.info("restored chest %d", restored)
                else:
                    self.notice = "Нет отметок для отмены"
                self.notice_until = time.monotonic() + 2
            elif world_map:
                _, at, item, u, v = action
                if (time.monotonic()-at < .8 and item not in self.found
                        and self.target_at(u, v) == item):
                    updated = self.found + [item]
                    save_state(updated)
                    self.found = updated
                    self.drawn_world = None
                    logging.info("manually marked chest %d", item)

    def watch_map_keys(self):
        if self.quit_event.is_set():
            self.root.destroy()
            return
        if self.settings_event.is_set():
            self.settings_event.clear()
            self.open_settings()
        if time.monotonic() >= self.next_settings_check:
            self.next_settings_check = time.monotonic()+.5
            try:
                stamp = prefs.FILE.stat().st_mtime_ns
            except FileNotFoundError:
                stamp = 0
            if stamp != self.settings_stamp:
                self.load_preferences()
                self.settings_stamp = stamp
        pressed, escaped = self.map_key.is_set(), self.escape_key.is_set()
        if pressed:
            self.map_key.clear()
        if escaped:
            self.escape_key.clear()
        if (pressed or (escaped and self.on_world_map)) and game_rect():
            self.map_hint_until = time.monotonic() + 1.2
            self.next_map_check = 0
            if self.tick_timer is not None:
                self.root.after_cancel(self.tick_timer)
            self.tick_timer = self.root.after(20, self.tick)
        self.root.after(20, self.watch_map_keys)

    def tick(self):
        self.tick_timer = None
        delay = 500
        try:
            window_rect = game_rect()
            rect = game_viewport(window_rect, self.resolution) if window_rect else None
            if not rect:
                self.minimap_continuity.anchor = None
                self.map_targets = ()
                self.actions.clear()
                self.nearest_event.clear()
                self.root.withdraw()
                self.next_map_check = 0
                self.on_world_map = False
                self.matcher.map_anchor = None
                self.drawn_world = None
                self.pending = None
                self.reward_visible = False
                return
            x, y, w, h = rect
            s = min(h / 1080, w / 1920)
            size = round(184*s)
            left, top = x+round(76*s), y+round(33*s)
            now = time.monotonic()
            transition = now < self.map_hint_until
            if self.on_world_map or transition or now >= self.next_map_check:
                was_on_map = self.on_world_map
                map_frame = self.grab(x, y, w, h)
                matrix = self.matcher.world_map(map_frame)
                self.on_world_map = matrix is not None
                self.next_map_check = now + 4
                if self.on_world_map:
                    self.minimap_continuity.anchor = None
                    self.nearest_event.clear()
                    if not was_on_map:
                        self.matcher.remember_visible_layer(map_frame, matrix)
                    # Reuse the canvas while the map, window and collection are stationary.
                    signature = (rect, len(self.found))
                    redraw = self.drawn_world is None or self.drawn_world[0] != signature
                    if not redraw:
                        corners = np.array([[0,w,0,w], [0,0,h,h], [1,1,1,1]])
                        drift = (matrix - self.drawn_world[1]) @ corners
                        redraw = np.max(np.abs(drift)) > .65 * matrix[0,0]
                    if redraw:
                        self.canvas.delete("all")
                        self.draw_world(matrix, rect)
                        self.drawn_world = signature, matrix
                    selected = None
                    cursor = wt.POINT()
                    if user.GetCursorPos(ct.byref(cursor)):
                        selected = self.target_at(cursor.x, cursor.y)
                    if selected != self.hovered:
                        self.show_map_tip(selected, w, h, x, y)
                    self.apply_actions(True)
                    hint = (f"{self.mark_shortcut} — отметить   ·   {self.bindings['undo']} — отменить"
                            f"   ·   {self.bindings['settings']} — настройки")
                    if selected is not None:
                        hint = self.labels[selected] + "   ·   " + hint
                    self.canvas.itemconfigure("shortcut", text=self.debug.status() or
                                              (self.notice if now < self.notice_until else hint))
                    if self.debug.journal is not None:
                        self.debug.event("world_map")
                    self.pending = None
                    self.reward_visible = False
                    delay = 40
                    return
            self.drawn_world = None
            self.map_targets = ()
            self.apply_actions(False)
            self.canvas.delete("all")
            if transition:
                self.minimap_continuity.anchor = None
                delay = 55
                return
            crop = self.grab(left, top, size, size)
            transform = self.matcher.locate(crop)
            if transform is None:
                if self.nearest_event.is_set():
                    self.nearest_event.clear()
                    self.notice = "Для отметки нужна позиция · M — карта"
                    self.notice_until = time.monotonic() + 2
                # Use the same client-area capture as diagnostic screenshots.
                wx, wy, ww, wh = window_rect
                screen = self.grab(wx, wy, ww, wh)
                scale = min(wh / 1080, ww / 1920)
                u, v, side = (round(value*scale) for value in (76, 33, 184))
                fallback = self.matcher.locate(screen[v:v+side, u:u+side])
                if fallback is not None:
                    transform = fallback
                    crop = screen[v:v+side, u:u+side]
                    rect = window_rect
                    left, top, size, s = wx+u, wy+v, side, scale
            interacted = self.interact_key.is_set()
            if interacted:
                self.interact_key.clear()
            label_height = max(80, round(80*s))
            self.place_canvas(size, size+label_height, left, top)
            confirmed = transform is not None
            transform = self.minimap_continuity.update(crop, transform, now, (left, top, size))
            if not confirmed:
                if self.nearest_event.is_set():
                    self.nearest_event.clear()
                    self.notice = "Для отметки нужна подтверждённая позиция"
                    self.notice_until = time.monotonic() + 2
                self.debug.minimap_miss(crop, (left, top, size, size), window_rect,
                                         self.resolution, interacted)
                if interacted:
                    logging.info("interaction: minimap position unavailable")
                self.next_map_check = min(self.next_map_check, now + .5)
                if self.pending and time.monotonic() - self.pending[1] > CHEST_REWARD_WINDOW:
                    self.pending = None
                    self.reward_visible = False
                status = "Позиция не найдена · M — карта"
            if transform is not None:
                center = transform @ np.array([92, 92, 1])
                dist = np.linalg.norm(self.xy - center, axis=1)
                if confirmed and self.nearest_event.is_set():
                    self.nearest_event.clear()
                    self.mark_nearest(self.nearest_marker(dist, transform))
                if interacted:
                    nearest = int(np.argmin(dist[:len(self.chests)]))
                    logging.info("interaction at %.1f,%.1f: nearest chest %d (%s), distance %.1f",
                                 *center, self.chests[nearest][0], self.chests[nearest][3], dist[nearest])
                inverse = cv2.invertAffineTransform(transform)
                chest_dist = dist[:len(self.chests)]
                close = np.flatnonzero(chest_dist < 20)
                nearby_oculi = self.oculi[dist[self.oculi] < 9]
                if self.debug.journal is not None:
                    self.debug.event("position", center=center.tolist(), interact=interacted,
                                     nearby=[dict(id=self.chests[i][0], kind=self.chests[i][3],
                                                  distance=round(float(dist[i]), 2),
                                                  found=self.chests[i][0] in self.found)
                                             for i in np.argsort(chest_dist)[:5]])
                for idx in np.flatnonzero((dist < 160) & self.enabled):
                    item, wx, wy, kind = self.points[idx]
                    if item in self.found:
                        continue
                    px, py = inverse @ [wx, wy, 1]
                    if np.hypot(px-92, py-92) > 87:
                        continue
                    px, py = px*s, py*s
                    self.draw_symbol(px, py, max(5, round(6*s)), kind, item)
                if confirmed and (len(close) or self.pending or len(nearby_oculi)):
                    sample_time = time.monotonic()
                    rewards = self.reward_text(rect) if self.ocr else ""
                    if rewards:
                        self.check_oculus(nearby_oculi, dist, rewards, sample_time)
                    if len(close) or self.pending:
                        self.check_opening(close, rect, sample_time, dist, rewards)
                    else:
                        self.reward_visible = False
                    delay = 150
                elif confirmed:
                    self.reward_visible = False
                status = f"Собрано: {len(self.found)}"
                if not self.ocr:
                    status += " · OCR недоступен"
                target = self.nearest_marker(dist, transform) if confirmed else None
                if target is not None:
                    item = self.points[target][0]
                    status = f"{self.labels[item]}\n{self.bindings['nearest']} — отметить\n{status}"
            status = self.debug.status() or (self.notice if now < self.notice_until else status)
            if self.dialog_repeat.enabled:
                status += f"\nАвто F · {self.bindings['dialog_skip']}"
            self.canvas.create_text(size/2, size+6, text=status, fill="#fff1c8",
                                    anchor="n", justify="center", width=size-8,
                                    font=("Segoe UI", 9, "bold"))
        except Exception:
            self.minimap_continuity.anchor = None
            self.debug.event("tick_error")
            logging.exception("capture or recognition failed")
            self.pending = None
            self.root.withdraw()
            delay = 2000
        finally:
            self.tick_timer = self.root.after(delay, self.tick)


if __name__ == "__main__":
    if "--settings" in sys.argv[1:]:
        settings = tk.Tk()
        prefs.show(settings)
        settings.mainloop()
        sys.exit(0)
    logging.basicConfig(filename=STATE/"overlay.log", level=logging.INFO,
                        format="%(asctime)s %(message)s", encoding="utf8")
    mutex = ct.windll.kernel32.CreateMutexW(None, False, "Local\\GenshinChestHUD")
    if ct.windll.kernel32.GetLastError() != 183:
        try:
            user.SetProcessDPIAware()
            window = tk.Tk()
            app = HUD(window)
            threading.Thread(target=app.listen_map_keys, daemon=True).start()
            app.tick_timer = window.after(10, app.tick)
            window.after(0, app.watch_map_keys)
            try:
                window.mainloop()
            finally:
                app.dialog_repeat.enabled = False
                app.dialog_repeat.release()
        except Exception:
            logging.exception("startup failed")
            raise

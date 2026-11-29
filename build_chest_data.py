"""Build the surface-map landmark index and chest list from cached AppSample data."""
import json
import math
import os
from pathlib import Path

import cv2
import numpy as np

ASSETS = Path(__file__).parent / "chest_data"
CACHE = Path(os.environ["APPDATA"]) / "Genshin Map Overlay/Cache"
TYPES = {"o17": "common", "o44": "exquisite", "o45": "precious",
         "o46": "luxurious", "o269": "remarkable"}


# AppSample lists this confirmed chest under its unlocking mechanism.
PUZZLE_CHESTS = {(51841, "o499"): "puzzle"}


def build_chests():
    ASSETS.mkdir(exist_ok=True)
    manifest = json.loads((CACHE / "server/manifest.json").read_bytes())
    source = CACHE / "server" / manifest["markers"]
    payload = json.loads(source.read_bytes())
    columns = payload["data"]
    spec = json.loads((ASSETS / "exploration_types.json").read_text("utf-8-sig"))
    groups = {code: group for group, codes in spec.items() for code in codes}
    names = json.loads((CACHE / "server" / manifest["names"]).read_bytes())
    extras = []
    catalog = {}
    running = 0
    chests = []
    for i, value in enumerate(columns["id"]):
        running = running + value if "id" in payload["encoding"]["delta"] else value
        marker_type = columns["type"][i]
        kind = TYPES.get(marker_type) or PUZZLE_CHESTS.get((running, marker_type))
        group = groups.get(marker_type)
        if (kind or group) and columns["mid"][i] == 2:
            x = columns["lng"][i] * (256 * 8192 / 360)
            lat = math.radians(columns["lat"][i])
            y = -math.asinh(math.tan(lat)) * (256 * 8192 / (2 * math.pi))
            if kind:
                chests.append([running, round(x, 2), round(y, 2), kind])
            else:
                extras.append([running, round(x, 2), round(y, 2), marker_type])
                catalog[marker_type] = [group, names["ru"].get(marker_type) or names["en"][marker_type]]
    assert chests and len({c[0] for c in chests}) == len(chests)
    (ASSETS / "chests.json").write_text(json.dumps(chests, separators=(",", ":")))
    (ASSETS / "exploration.json").write_text(json.dumps({"types": catalog, "points": extras},
        separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return len(chests)


def build_detail(name, x_range, y_range):
    sift = cv2.SIFT_create(nfeatures=350, contrastThreshold=.012)
    points, descriptors = [], []
    for tile in sorted((CACHE / "tiles/v72-rc1/14").glob("*.jpg")):
        x, y = map(int, tile.stem.split("_"))
        if x not in x_range or y not in y_range:
            continue
        gray = cv2.imdecode(np.frombuffer(tile.read_bytes(), np.uint8), 0)
        if gray is None:
            continue
        keys, desc = sift.detectAndCompute(gray, None)
        if desc is not None:
            points.extend((x*128 + k.pt[0]/2, (-y-1)*128 + k.pt[1]/2) for k in keys)
            descriptors.append(desc.astype(np.uint8))
    if not descriptors:
        raise RuntimeError(f"No detail tiles in the cache for {name}")
    np.savez_compressed(ASSETS / f"{name}.npz", xy=np.float32(points), desc=np.vstack(descriptors))


def build():
    count = build_chests()
    build_detail("pyramid", range(-18, -13), range(18, 22))
    build_detail("eastern-coast", range(23, 29), range(7, 13))
    sift = cv2.SIFT_create(nfeatures=160, contrastThreshold=0.014)
    points, descriptors = [], []
    tiles = sorted((CACHE / "tiles/v72-rc1/13").glob("*.jpg"))
    positions = [tuple(map(int, tile.stem.split("_"))) for tile in tiles]
    xs, ys = zip(*positions)
    xmin, ymax = min(xs), max(ys)
    overview = np.zeros(((ymax-min(ys)+1)*64, (max(xs)-xmin+1)*64), np.uint8)
    for tile in tiles:
        x, y = map(int, tile.stem.split("_"))
        gray = cv2.imdecode(np.frombuffer(tile.read_bytes(), np.uint8), 0)
        if gray is None:
            continue
        row, col = (ymax-y)*64, (x-xmin)*64
        overview[row:row+64, col:col+64] = cv2.resize(gray, (64, 64), interpolation=cv2.INTER_AREA)
        keys, desc = sift.detectAndCompute(gray, None)
        if keys:
            points.extend((x * 256 + k.pt[0], (-y - 1) * 256 + k.pt[1]) for k in keys)
            descriptors.append(desc.astype(np.uint8))
    if not descriptors:
        raise RuntimeError("No map tiles in the cache")
    np.savez_compressed(ASSETS / "surface.npz", xy=np.float32(points), desc=np.vstack(descriptors))
    np.savez_compressed(ASSETS / "overview.npz", gray=overview, origin=[xmin*256, (-1-ymax)*256])
    print(count, "chests,", len(points), "landmarks")


if __name__ == "__main__":
    build()

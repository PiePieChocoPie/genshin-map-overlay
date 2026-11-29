"""Скрывает найденные объекты в копии локальной GeoJSON-карты."""

import argparse
import json
from pathlib import Path


def marker_id(value):
    if type(value) in (str, int) and str(value).strip():
        return str(value).strip()
    raise ValueError("ID точки должен быть непустой строкой или целым числом")


def remaining_points(data, collected):
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        raise ValueError("Ожидается карта GeoJSON типа FeatureCollection")
    if not isinstance(data.get("features"), list):
        raise ValueError("В карте отсутствует список features")
    seen = set()
    remaining = []
    for index, point in enumerate(data["features"], 1):
        if not isinstance(point, dict) or point.get("type") != "Feature":
            raise ValueError(f"Некорректный объект карты под номером {index}")
        properties = point.get("properties") or {}
        key = point.get("id")
        if key is None and isinstance(properties, dict):
            key = properties.get("id")
        if key is None:
            remaining.append(point)
            continue
        key = marker_id(key)
        if key in seen:
            raise ValueError(f"ID {key} встречается несколько раз. Нужны уникальные ID.")
        seen.add(key)
        if key not in collected:
            remaining.append(point)
    return {**data, "features": remaining}, collected - seen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("map", type=Path, help="полная карта GeoJSON")
    parser.add_argument("collected", type=Path, help="текстовый файл, один ID на строку")
    parser.add_argument("output", type=Path, help="новый файл карты GeoJSON")
    args = parser.parse_args()
    try:
        if args.output.resolve() in (args.map.resolve(), args.collected.resolve()):
            raise ValueError("Для результата укажи отдельный файл")
        data = json.loads(args.map.read_text(encoding="utf-8-sig"))
        ids = {line.strip() for line in args.collected.read_text(encoding="utf-8-sig").splitlines() if line.strip()}
        result, unknown = remaining_points(data, ids)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False)
        print(f"Скрыто: {len(ids - unknown)}. Осталось объектов: {len(result['features'])}.")
        if unknown:
            print("ID, которых нет на карте:", ", ".join(sorted(unknown)))
    except (ValueError, OSError) as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""러닝화 목록(docs/shoes/catalog.json)을 다룬다.

FitBoost 앱은 러닝화 화면을 열 때 이 파일을 받아 목록을 바꾼다. 여기에 모델을 더해
게시하면 앱을 새로 내지 않아도 보인다.

    python3 tools/shoes.py add --brand Nike --model "Pegasus 43" \\
        --category daily --korean "페가수스 43" --released 2027-06 \\
        --source https://...
    python3 tools/shoes.py check     잘못 적은 것을 찾는다(게시 때 자동으로도 돈다)
    python3 tools/shoes.py format    순서와 모양을 맞춘다
    python3 tools/shoes.py export    앱 저장소의 사본을 새로 쓴다(앱을 낼 때)

파일을 손으로 고쳐도 된다. 한 줄이 한 모델이고 자리는 상관없다(앱이 최신순으로 놓는다).
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "docs/shoes/catalog.json"
APP = Path(os.environ.get("FITBOOST_APP", ROOT.parent / "FitBoost"))
APP_COPY = APP / "assets/fitboost/data/running-shoes.json"

CATEGORIES = ("daily", "tempo", "race", "trail")
# 앱의 RunningShoe.validSilhouettes와 같다. 종류별 기본 모양은 effectiveSilhouette.
SILHOUETTES = {
    "daily": "daily_trainer",
    "tempo": "tempo_racer",
    "race": "carbon_racer",
    "trail": "trail_lug",
}
ALL_SILHOUETTES = {*SILHOUETTES.values(), "super_trainer", "max_cushion"}
PLATES = ("carbon", "nylon", "other", "none")
KEYS = (
    "id", "brand", "model", "korean", "category", "silhouette", "maxKm",
    "stackMm", "plate", "palette", "releasedOn", "seenOn", "source",
)
HANGUL = re.compile("[ㄱ-ㆎ가-힣]")
DATE = re.compile(r"20\d\d(-(0[1-9]|1[0-2]))?")
NUMBER = re.compile(r"\s*v?\d+(\.\d+)?$", re.I)


def load():
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def ordered(data):
    """브랜드는 파일에 처음 나온 순, 브랜드 안에서는 최신 먼저."""
    groups = {}
    for shoe in data["shoes"]:
        groups.setdefault(shoe["brand"], []).append(shoe)
    return [
        shoe
        for group in groups.values()
        for shoe in sorted(
            group,
            key=lambda s: s.get("releasedOn") or s.get("seenOn") or "",
            reverse=True,
        )
    ]


def dump(data):
    def line(value):
        return json.dumps(value, ensure_ascii=False)

    shoes = [
        {key: shoe[key] for key in KEYS if shoe.get(key) is not None}
        for shoe in ordered(data)
    ]
    blocks = [
        '"schema": %d' % data["schema"],
        '"revision": %d' % data["revision"],
        '"aliases": ' + line(dict(sorted(data.get("aliases", {}).items()))),
        '"palettes": {\n    '
        + ",\n    ".join(
            f"{line(name)}: {line(colors)}"
            for name, colors in data["palettes"].items()
        )
        + "\n  }",
        '"shoes": [\n    ' + ",\n    ".join(map(line, shoes)) + "\n  ]",
    ]
    return "{\n  " + ",\n  ".join(blocks) + "\n}\n"


def name_key(shoe):
    name = f"{shoe['brand']} {shoe['model']}".lower().replace("+", " plus")
    return re.sub(r"[\W_]+", "", name)


def problems(data):
    found = []
    if data.get("schema") != 1:
        found.append("schema는 1이어야 한다")
    if not isinstance(data.get("revision"), int):
        found.append("revision은 정수여야 한다")
    palettes = data.get("palettes", {})
    if "neutral" not in palettes:
        found.append("palettes에 neutral이 있어야 한다")
    for name, colors in palettes.items():
        for item in colors:
            if (
                len(item) != 3
                or HANGUL.search(item[0])
                or not all(re.fullmatch("#[0-9A-Fa-f]{6}", c) for c in item[1:])
            ):
                found.append(f"색 {name}: {item}")
    ids, names = set(), set()
    for shoe in data.get("shoes", []):
        where = shoe.get("id") or json.dumps(shoe, ensure_ascii=False)[:60]

        def bad(message):
            found.append(f"{where}: {message}")

        for key in set(shoe) - set(KEYS):
            bad(f"모르는 항목 {key}")
        if not re.fullmatch("[a-z0-9][a-z0-9_]{1,79}", str(shoe.get("id"))):
            bad("id는 영문 소문자·숫자·밑줄만 쓴다")
        if shoe.get("id") in ids:
            bad("id가 겹친다")
        ids.add(shoe.get("id"))
        labels = [shoe.get("brand"), shoe.get("model")]
        if not all(
            isinstance(v, str) and v.strip() == v and 0 < len(v) <= 60
            and not HANGUL.search(v)
            for v in labels
        ):
            bad("brand·model은 한글 없이 60자 안으로 적는다(한글은 korean에)")
            continue
        if name_key(shoe) in names:
            bad("같은 모델이 이미 있다")
        names.add(name_key(shoe))
        korean = shoe.get("korean", [])
        if not isinstance(korean, list) or not all(
            isinstance(t, str) and t.strip() for t in korean
        ):
            bad("korean은 글 목록이다")
        if shoe.get("category") not in CATEGORIES:
            bad(f"category는 {', '.join(CATEGORIES)} 가운데 하나")
        if shoe.get("silhouette") not in {None, *ALL_SILHOUETTES}:
            bad("모르는 silhouette")
        if shoe.get("plate") not in {None, *PLATES}:
            bad(f"plate는 {', '.join(PLATES)} 가운데 하나")
        if shoe.get("palette") is not None and shoe["palette"] not in palettes:
            bad("palettes에 없는 palette")
        for key, low, high in (("stackMm", 5, 80), ("maxKm", 100, 2000)):
            value = shoe.get(key)
            if value is not None and not (
                isinstance(value, (int, float)) and low <= value <= high
            ):
                bad(f"{key}는 {low}~{high}")
        for key in ("releasedOn", "seenOn"):
            if shoe.get(key) is not None and not DATE.fullmatch(str(shoe[key])):
                bad(f"{key}은 2026-04 또는 2026처럼 적는다")
        source = shoe.get("source")
        if source is not None and not str(source).startswith("https://"):
            bad("source는 https 주소")
    for old, new in data.get("aliases", {}).items():
        if old in ids or new not in ids:
            found.append(f"aliases {old} → {new}: 옛 id는 없고 새 id는 있어야 한다")
    return found


def series(model):
    return NUMBER.sub("", model).strip().lower()


def number(model):
    match = NUMBER.search(model)
    return float(re.sub("[^0-9.]", "", match.group())) if match else -1


def make_id(brand, model):
    text = unicodedata.normalize("NFKD", f"{brand} {model}")
    text = text.encode("ascii", "ignore").decode().lower().replace("+", " plus")
    return re.sub("[^a-z0-9]+", "_", text).strip("_")


def add(data, args):
    brand = args.brand.strip()
    for shoe in data["shoes"]:
        if shoe["brand"].lower() == brand.lower():
            brand = shoe["brand"]
    model = args.model.strip()
    shoe = {
        "id": make_id(brand, model),
        "brand": brand,
        "model": model,
        "korean": [t.strip() for t in args.korean.split(",") if t.strip()],
        "category": args.category,
    }
    # 같은 시리즈 이전 모델이 있으면 모양·색·교체 거리를 이어받는다.
    family = [
        s for s in data["shoes"]
        if s["brand"] == brand and s["category"] == args.category
    ]
    same = [s for s in family if series(s["model"]) == series(model)]
    previous = max(same, key=lambda s: number(s["model"]), default=None)
    shoe["silhouette"] = (previous or {}).get(
        "silhouette", SILHOUETTES[args.category]
    )
    shoe["palette"] = next(
        (s["palette"] for s in (previous, *family) if s and s.get("palette")),
        "neutral",
    )
    if previous and previous.get("maxKm"):
        shoe["maxKm"] = previous["maxKm"]
    if args.stack:
        shoe["stackMm"] = round(float(args.stack))
    if args.plate and args.plate != "unknown":
        shoe["plate"] = args.plate
    if args.released:
        shoe["releasedOn"] = args.released.strip()
    else:  # 출시 시점을 모르면 더한 달을 적어 목록 위쪽에 보이게 한다.
        shoe["seenOn"] = date.today().strftime("%Y-%m")
    if args.source:
        shoe["source"] = args.source.strip()
    data["shoes"].append(shoe)
    data["revision"] += 1
    return shoe


def save(data):
    found = problems(data)
    if found:
        sys.exit("저장하지 않았다.\n" + "\n".join(found))
    CATALOG.write_text(dump(data), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "format", "export"):
        commands.add_parser(name)
    new = commands.add_parser("add")
    new.add_argument("--brand", required=True)
    new.add_argument("--model", required=True)
    new.add_argument("--category", required=True, choices=CATEGORIES)
    new.add_argument("--korean", default="", help="쉼표로 여러 개")
    new.add_argument("--stack", default="", help="뒤꿈치 밑창 두께 mm")
    new.add_argument("--plate", default="", choices=("", "unknown", *PLATES))
    new.add_argument("--released", default="", help="2026-04 또는 2026")
    new.add_argument("--source", default="", help="근거 주소")
    args = parser.parse_args()

    data = load()
    if args.command == "add":
        shoe = add(data, args)
        save(data)
        print(json.dumps(shoe, ensure_ascii=False))
        return
    if args.command == "format":
        save(data)
        return
    found = problems(data)
    if found:
        sys.exit("\n".join(found))
    if args.command == "export":
        # 앱이 쓰지 않는 출처는 빼고 넣는다.
        for shoe in data["shoes"]:
            shoe.pop("source", None)
        APP_COPY.write_text(dump(data), encoding="utf-8")
    print(f"{len(data['shoes'])}종, 번호 {data['revision']}")


if __name__ == "__main__":
    main()

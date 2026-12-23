#!/usr/bin/env python3
"""헬스장 머신 브랜드·모델 카탈로그(docs/machines/catalog.json) 검사 및 앱 사본 동기화 도구.

    python3 tools/machines.py sync-from-app   앱 사본(gym-machines.json)으로 사이트 원본을 맞춘다
    python3 tools/machines.py export          사이트 원본을 앱 사본으로 내보낸다
    python3 tools/machines.py check           형식·한글 누수·스테이션 ID를 검사한다
"""

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "docs/machines/catalog.json"
APP = Path(os.environ.get("FITBOOST_APP", ROOT.parent / "FitBoost"))
APP_COPY = APP / "assets/fitboost/data/gym-machines.json"

HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
BRAND_ID = re.compile(r"^[a-z0-9][a-z0-9_]{1,31}$")
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9_]{1,79}$")
VALID_STATIONS = {
    "smith_machine", "power_rack", "bench_press", "adjustable_bench",
    "pull_up_bar", "landmine", "rings_dip_bar", "cable_crossover",
    "lat_pulldown", "seated_cable_row", "chest_press_machine",
    "pec_deck_fly", "shoulder_press_machine", "lateral_raise_machine",
    "rear_delt_machine", "assisted_pull_dip", "t_bar_row",
    "pullover_machine", "high_low_row", "leg_press", "hack_squat",
    "v_pendulum_squat", "belt_squat", "leg_extension", "leg_curl",
    "seated_leg_curl", "hip_thrust_machine", "hip_abductor_adductor",
    "calf_raise_machine", "preacher_curl_machine", "triceps_dip_machine",
    "ab_crunch_machine", "hyperextension_bench", "kettlebell_set",
    "stepmill", "incline_treadmill", "rowing_machine", "air_bike",
}
LOAD_TYPES = {
    "selectorized", "plate_loaded", "cable", "smith",
    "free_weight", "bodyweight_assisted", "cardio_erg",
}


def problems(data: dict) -> list[str]:
    errs: list[str] = []
    if data.get("schema") != 1:
        errs.append("schema는 1이어야 한다")
    if not isinstance(data.get("revision"), int) or data["revision"] < 1:
        errs.append("revision은 1 이상의 정수여야 한다")

    brands = data.get("brands", [])
    brand_ids: set[str] = set()
    for b in brands:
        bid = str(b.get("id", ""))
        if not BRAND_ID.match(bid):
            errs.append(f"잘못된 브랜드 id: {bid}")
        if bid in brand_ids:
            errs.append(f"중복 브랜드 id: {bid}")
        brand_ids.add(bid)
        name = str(b.get("name", ""))
        if not name or HANGUL.search(name):
            errs.append(f"브랜드 {bid} 영문 name에 한글이 있거나 비어 있음: {name}")

    models = data.get("models", [])
    if len(models) < 100:
        errs.append(f"모델 수가 너무 적음: {len(models)}")
    model_ids: set[str] = set()
    for m in models:
        mid = str(m.get("id", ""))
        if not MODEL_ID.match(mid):
            errs.append(f"잘못된 모델 id: {mid}")
        if mid in model_ids:
            errs.append(f"중복 모델 id: {mid}")
        model_ids.add(mid)
        if m.get("brand") not in brand_ids:
            errs.append(f"{mid}: 등록되지 않은 브랜드 {m.get('brand')}")
        if m.get("stationId") not in VALID_STATIONS:
            errs.append(f"{mid}: 알 수 없는 stationId {m.get('stationId')}")
        if m.get("loadType") not in LOAD_TYPES:
            errs.append(f"{mid}: 알 수 없는 loadType {m.get('loadType')}")
        for field in ("model", "line"):
            val = str(m.get(field, ""))
            if HANGUL.search(val):
                errs.append(f"{mid}: {field}에 한글이 포함됨 ({val})")
    return errs


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "sync-from-app":
        data = json.loads(APP_COPY.read_text(encoding="utf-8"))
        errs = problems(data)
        if errs:
            for e in errs:
                print(e, file=sys.stderr)
            return 1
        CATALOG.parent.mkdir(parents=True, exist_ok=True)
        CATALOG.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"동기화 완료: {CATALOG} (브랜드 {len(data['brands'])}개, 모델 {len(data['models'])}개)")
        return 0
    if cmd == "export":
        data = json.loads(CATALOG.read_text(encoding="utf-8"))
        errs = problems(data)
        if errs:
            for e in errs:
                print(e, file=sys.stderr)
            return 1
        APP_COPY.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"앱 사본 내보내기 완료: {APP_COPY}")
        return 0
    if cmd == "check":
        data = json.loads(CATALOG.read_text(encoding="utf-8"))
        errs = problems(data)
        if errs:
            for e in errs:
                print(e, file=sys.stderr)
            return 1
        print(f"검사 통과: 브랜드 {len(data['brands'])}개, 모델 {len(data['models'])}개")
        return 0
    print(f"알 수 없는 명령: {cmd}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

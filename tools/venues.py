#!/usr/bin/env python3
"""HYROX 대회장 클라우드 카탈로그(docs/venues/hyrox-catalog.json, Schema v2)를 검사·내보낸다.

FitBoost 앱은 대회 탭과 아레나 시뮬레이터를 열 때 이 파일이 바뀌었는지(`If-None-Match`
`ETag`) 확인하고, 새 `revision`이 있으면 앱 업데이트 없이 즉시 반영한다.

    python3 tools/venues.py check     Schema v2·기하 무결성·별칭·언어 규칙을 검사한다(CI 자동 실행)
    python3 tools/venues.py export    앱 저장소(assets/fitboost/data/race-venues-hyrox.json)로 복사한다
"""

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "docs/venues/hyrox-catalog.json"
APP = Path(os.environ.get("FITBOOST_APP", ROOT.parent / "FitBoost"))
APP_COPY = APP / "assets/fitboost/data/race-venues-hyrox.json"

HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
VALID_SOURCES = {"officialMeasured", "pendingOfficialMap"}
EXPECTED_STATIONS = [
    "ski_erg",
    "sled_push",
    "sled_pull",
    "burpee_broad_jump",
    "row",
    "farmers_carry",
    "sandbag_lunge",
    "wall_ball",
]


def _poly_len(pts):
    ring = pts + [pts[0]]
    return sum(math.dist(a, b) for a, b in zip(ring, ring[1:]))


def check_catalog(path: Path = CATALOG) -> list[str]:
    errors: list[str] = []
    if not path.exists():
        return [f"카탈로그 파일이 없습니다: {path}"]

    raw = path.read_bytes()
    if len(raw) > 4 * 1024 * 1024:
        errors.append(f"파일 크기가 4MB 상한을 넘습니다: {len(raw)} bytes")

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"JSON 파싱 실패: {exc}"]

    if data.get("schemaVersion") != 2:
        errors.append(f"schemaVersion은 2여야 합니다: {data.get('schemaVersion')}")
    rev = data.get("revision")
    if not isinstance(rev, int) or rev < 1:
        errors.append(f"revision은 1 이상의 정수여야 합니다: {rev}")
    if data.get("hallStandardCount", 0) != 0:
        errors.append("가상 도면(hallStandard)은 허용되지 않습니다(hallStandardCount != 0)")

    venues = data.get("venues")
    if not isinstance(venues, list) or len(venues) < 50:
        errors.append(f"venues 목록이 비정상입니다(개수: {len(venues) if isinstance(venues, list) else 'invalid'})")
        return errors

    aliases = data.get("aliases") or {}
    tombstones = data.get("tombstones") or {}
    seen_ids: set[str] = set()

    for idx, v in enumerate(venues):
        vid = v.get("venueId", f"#index-{idx}")
        if not isinstance(vid, str) or not vid.strip():
            errors.append(f"[{idx}] venueId가 비어 있습니다")
            continue
        if vid in seen_ids:
            errors.append(f"{vid}: 중복된 venueId입니다")
        seen_ids.add(vid)

        kind = v.get("sourceKind")
        if kind not in VALID_SOURCES:
            errors.append(f"{vid}: 허용되지 않는 sourceKind={kind} (hallStandard 금지)")

        names = v.get("names") or {}
        for req_lang in ("ko", "en", "ja", "zh", "zh_Hant", "es"):
            val = names.get(req_lang, "")
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{vid}: names.{req_lang} 누락")
            elif req_lang != "ko" and HANGUL.search(val):
                errors.append(f"{vid}: 비한국어 names.{req_lang}에 한글 혼입 ({val})")

        if kind == "pendingOfficialMap":
            for forbidden in ("trackLoop", "hallFootprint", "transitionZone"):
                if v.get(forbidden) is not None:
                    errors.append(f"{vid}: pendingOfficialMap은 {forbidden} 좌표를 가질 수 없습니다")
            if v.get("stationBays"):
                errors.append(f"{vid}: pendingOfficialMap은 stationBays를 가질 수 없습니다")
            basis = v.get("courseBasis") or {}
            gates = basis.get("inArchSightings")
            if gates is not None and (len(gates) != 8 or any(not isinstance(g, int) or g < 1 for g in gates)):
                errors.append(f"{vid}: courseBasis.inArchSightings는 길이 8의 양의 정수 배열이어야 합니다")
        elif kind == "officialMeasured":
            loop = v.get("trackLoop")
            bays = v.get("stationBays") or []
            if not isinstance(loop, dict):
                errors.append(f"{vid}: officialMeasured에 trackLoop가 없습니다")
            else:
                pts = loop.get("polyline") or []
                lap_m = loop.get("lapMeters") or 0
                if len(pts) < 4 or lap_m <= 50:
                    errors.append(f"{vid}: trackLoop 좌표 또는 lapMeters가 비정상입니다")
                else:
                    perim = _poly_len(pts)
                    if abs(perim - lap_m) / lap_m > 0.03:
                        errors.append(
                            f"{vid}: trackLoop 둘레({perim:.1f}m)와 lapMeters({lap_m:.1f}m)가 3% 넘게 어긋납니다"
                        )
                gates = loop.get("inArchSightings")
                if gates is not None and (len(gates) != 8 or any(not isinstance(g, int) or g < 1 for g in gates)):
                    errors.append(f"{vid}: trackLoop.inArchSightings가 비정상입니다")
            st_ids = [b.get("stationId") for b in bays]
            if st_ids != EXPECTED_STATIONS:
                errors.append(f"{vid}: stationBays 8개 종목 순서 불일치: {st_ids}")

    for old_id, target_id in aliases.items():
        if old_id in seen_ids:
            errors.append(f"aliases.{old_id}: 활성 venues에 이미 존재하는 ID입니다")
        if target_id not in seen_ids:
            errors.append(f"aliases.{old_id} -> {target_id}: 대상 venueId가 venues에 없습니다")
        if old_id in tombstones:
            errors.append(f"{old_id}: aliases와 tombstones에 동시에 들어갈 수 없습니다")

    for dead_id in tombstones:
        if dead_id in seen_ids:
            errors.append(f"tombstones.{dead_id}: 활성 venues에 여전히 남아 있습니다")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="Schema v2 무결성 검사")
    sub.add_parser("export", help="검사 후 FitBoost 앱 번들 시드로 복사")
    args = parser.parse_args()

    errs = check_catalog(CATALOG)
    if errs:
        for e in errs:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    print(
        f"OK: schemaVersion={data['schemaVersion']} revision={data['revision']} "
        f"venues={len(data['venues'])} "
        f"(officialMeasured={data.get('officialMeasuredCount')}, "
        f"pendingOfficialMap={data.get('pendingOfficialMapCount')}, "
        f"hallStandard={data.get('hallStandardCount')})"
    )

    if args.cmd == "export":
        if not APP_COPY.parent.exists():
            print(f"ERROR: 앱 저장소 경로를 찾을 수 없습니다: {APP_COPY}", file=sys.stderr)
            sys.exit(1)
        APP_COPY.write_bytes(CATALOG.read_bytes())
        print(f"Exported -> {APP_COPY}")


if __name__ == "__main__":
    main()

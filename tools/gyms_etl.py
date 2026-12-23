#!/usr/bin/env python3
"""전국 헬스장·공공체육시설 정적 디렉터리 ETL 및 시·도 샤드 생성 도구.

합법 공공데이터(행정안전부 LOCALDATA 생활_체력단련장업 EPSG:5174 CSV/ZIP,
소상공인시장진흥공단 상가정보 WGS84 CSV, 전국공공체육시설 표준데이터)를 정제·중복제거하고,
비공개 주거·사내·홈짐 시설을 원천 배제한 뒤 16개 시·도(`KoreaRegion`) 정적 JSON 샤드와
앱 오프라인 시드 사본을 생성한다.

    python3 tools/gyms_etl.py build             사이트 16개 시·도 샤드 + 앱 오프라인 시드 생성
    python3 tools/gyms_etl.py check             스키마·16개 지역·한글 누수·비공개 시설 혼입·투영 변환 검사
    python3 tools/gyms_etl.py ingest <csv/zip>  공공데이터 CSV/ZIP을 읽어 지역별 샤드에 병합
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GYMS_DIR = ROOT / "docs/gyms"
MACHINES_CATALOG = ROOT / "docs/machines/catalog.json"
APP = Path(os.environ.get("FITBOOST_APP", ROOT.parent / "FitBoost"))
APP_SEED = APP / "assets/fitboost/data/kr-gyms-seed.json"

# 앱 KoreaRegion enum(lib/core/run/public_course_rules.dart) 16개 시·도와 1:1 일치.
REGIONS = (
    "seoul",
    "busan",
    "daegu",
    "incheon",
    "daejeon",
    "ulsan",
    "sejong",
    "gyeonggi",
    "gangwon",
    "chungbuk",
    "chungnam",
    "jeonbuk",
    "jeonnamGwangju",
    "gyeongbuk",
    "gyeongnam",
    "jeju",
)

PUBLIC_PRESETS = (
    "commercial_full",
    "neighborhood_gym",
    "public_center",
    "hotel_gym",
    "crossfit_box",
)

HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
GYM_ID = re.compile(r"^kr_[a-z0-9][a-z0-9_]{3,63}$")
DONG_HO = re.compile(r"\d+\s*동\s*\d+\s*호")

PRIVATE_TOKENS = (
    "아파트", "래미안", "자이", "자이안", "힐스테이트", "푸르지오", "더샵",
    "아이파크", "롯데캐슬", "e편한세상", "아크로", "디에이치", "오피스텔",
    "입주민", "단지내", "커뮤니티센터", "커뮤니티헬스", "아파트커뮤니티", "빌라",
    "사내헬스", "사내피트니스", "사옥", "임직원", "회사헬스", "본사피트니스",
    "홈짐", "내방", "우리집", "집헬스",
    "apartment", "condo", "residencegym", "corporategym", "officegym",
    "employeegym", "homegym", "garagegym",
)


def normalize_token(text: str) -> str:
    return re.sub(r"[\s\-_·.,()/]+", "", text.lower())


def is_private_facility(raw_name: str, raw_addr: str = "") -> bool:
    """아파트·오피스텔 커뮤니티, 사내 헬스장, 개인 홈짐 등 비공개 시설 여부."""
    joined = f"{raw_name} {raw_addr}"
    if DONG_HO.search(joined):
        return True
    norm = normalize_token(joined)
    return any(tok in norm for tok in PRIVATE_TOKENS)


# ---------------------------------------------------------------------------
# EPSG:5174 (Modified Bessel 1841 TM 중부원점) → EPSG:4326 (WGS84) 순수 파이썬 변환
# 국토지리정보원 고시 7변수 Bursa-Wolf(towgs84=-115.80,474.99,674.11,1.16,-2.31,-1.63,6.43)
# ---------------------------------------------------------------------------

def epsg5174_to_wgs84(x_east: float, y_north: float) -> tuple[float, float]:
    """행정안전부 LOCALDATA 인허가 좌표(EPSG:5174, 단위 m)를 WGS84 (lat, lon)으로 변환한다."""
    # Bessel 1841 타원체
    a_b = 6377397.155
    f_b = 1.0 / 299.1528128
    e2_b = 2 * f_b - f_b * f_b
    ep2_b = e2_b / (1.0 - e2_b)

    lat0 = math.radians(38.0)
    # 127°00'10.405" E (Modified Bessel 보정 원점)
    lon0 = math.radians(127.00289027777778)
    k0 = 1.0
    x0 = 200000.0
    y0 = 500000.0

    def meridional_arc(phi: float) -> float:
        e4 = e2_b * e2_b
        e6 = e4 * e2_b
        return a_b * (
            (1 - e2_b / 4 - 3 * e4 / 64 - 5 * e6 / 256) * phi
            - (3 * e2_b / 8 + 3 * e4 / 32 + 45 * e6 / 1024) * math.sin(2 * phi)
            + (15 * e4 / 256 + 45 * e6 / 1024) * math.sin(4 * phi)
            - (35 * e6 / 3072) * math.sin(6 * phi)
        )

    m0 = meridional_arc(lat0)
    m = m0 + (y_north - y0) / k0
    e1 = (1 - math.sqrt(1 - e2_b)) / (1 + math.sqrt(1 - e2_b))
    mu = m / (a_b * (1 - e2_b / 4 - 3 * (e2_b ** 2) / 64 - 5 * (e2_b ** 3) / 256))

    phi1 = (
        mu
        + (3 * e1 / 2 - 27 * (e1 ** 3) / 32) * math.sin(2 * mu)
        + (21 * (e1 ** 2) / 16 - 55 * (e1 ** 4) / 32) * math.sin(4 * mu)
        + (151 * (e1 ** 3) / 96) * math.sin(6 * mu)
        + (1097 * (e1 ** 4) / 512) * math.sin(8 * mu)
    )

    sin_p = math.sin(phi1)
    cos_p = math.cos(phi1)
    tan_p = math.tan(phi1)
    n1 = a_b / math.sqrt(1 - e2_b * sin_p * sin_p)
    t1 = tan_p * tan_p
    c1 = ep2_b * cos_p * cos_p
    r1 = a_b * (1 - e2_b) / ((1 - e2_b * sin_p * sin_p) ** 1.5)
    d = (x_east - x0) / (n1 * k0)

    lat_b = phi1 - (n1 * tan_p / r1) * (
        d * d / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1 * c1 - 9 * ep2_b) * (d ** 4) / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1 * t1 - 252 * ep2_b - 3 * c1 * c1) * (d ** 6) / 720
    )
    lon_b = lon0 + (
        d
        - (1 + 2 * t1 + c1) * (d ** 3) / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1 * c1 + 8 * ep2_b + 24 * t1 * t1) * (d ** 5) / 120
    ) / cos_p

    # Bessel 측지좌표 → ECEF 직교좌표
    sin_lat = math.sin(lat_b)
    cos_lat = math.cos(lat_b)
    n_b = a_b / math.sqrt(1 - e2_b * sin_lat * sin_lat)
    xb = n_b * cos_lat * math.cos(lon_b)
    yb = n_b * cos_lat * math.sin(lon_b)
    zb = n_b * (1 - e2_b) * sin_lat

    # 7-parameter Helmert 변환 (Bessel → WGS84, PROJ position-vector 부호 규약)
    tx, ty, tz = -115.80, 474.99, 674.11
    rx = math.radians(1.16 / 3600.0)
    ry = math.radians(-2.31 / 3600.0)
    rz = math.radians(-1.63 / 3600.0)
    s = 1.0 + 6.43e-6

    xw = tx + s * (xb - rz * yb + ry * zb)
    yw = ty + s * (rz * xb + yb - rx * zb)
    zw = tz + s * (-ry * xb + rx * yb + zb)

    # ECEF → WGS84 측지좌표
    a_w = 6378137.0
    f_w = 1.0 / 298.257223563
    e2_w = 2 * f_w - f_w * f_w
    p = math.hypot(xw, yw)
    lon_w = math.atan2(yw, xw)
    lat_w = math.atan2(zw, p * (1 - e2_w))
    for _ in range(5):
        sin_w = math.sin(lat_w)
        n_w = a_w / math.sqrt(1 - e2_w * sin_w * sin_w)
        lat_w = math.atan2(zw + e2_w * n_w * sin_w, p)

    return round(math.degrees(lat_w), 6), round(math.degrees(lon_w), 6)


# ---------------------------------------------------------------------------
# 3D 다층·지점 호수 정규화 및 한글 로마자 변환(국립국어원 로마자 표기법 기반 폴백)
# ---------------------------------------------------------------------------

_RR_INI = [
    "g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s",
    "ss", "", "j", "jj", "ch", "k", "t", "p", "h",
]
_RR_MED = [
    "a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa",
    "wae", "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i",
]
_RR_FIN = [
    "", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "p",
    "l", "l", "p", "l", "m", "p", "p", "t", "t", "ng", "t", "t",
    "k", "t", "p", "t",
]


def romanize_korean(text: str) -> str:
    """외부 CSV 유입 시 영문 표기가 없는 지점명을 로마자로 안전 변환한다(한글 누수 0%)."""
    word_map = {
        "에이블짐": "Able Gym ",
        "짐박스": "Gymboxx ",
        "스포애니": "SpoAny ",
        "고투피트니스": "GOTO Fitness ",
        "고투": "GOTO ",
        "바디채널": "BodyChannel ",
        "디랙스핏": "DRAX Fit ",
        "버핏그라운드": "Butfit Ground ",
        "애니타임피트니스": "Anytime Fitness ",
        "헬스보이짐": "HealthBoy Gym ",
        "국민체육센터": " National Sports Center",
        "구민체육센터": " District Sports Center",
        "시민체육센터": " Civic Sports Center",
        "종합운동장": " Sports Complex",
        "피트니스": " Fitness ",
        "휘트니스": " Fitness ",
        "헬스장": " Gym ",
        "크로스핏": "CrossFit ",
        "점": "",
    }
    s = text
    for k, v in word_map.items():
        s = s.replace(k, v)
    out: list[str] = []
    for ch in s:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            ini = idx // 588
            med = (idx % 588) // 28
            fin = idx % 28
            out.append(_RR_INI[ini] + _RR_MED[med] + _RR_FIN[fin])
        elif 0x3131 <= code <= 0x318E:
            continue
        else:
            out.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(out)).strip()
    return " ".join(w[:1].upper() + w[1:] if w else "" for w in cleaned.split(" "))


def extract_floor_and_ordinal(name: str, addr: str) -> tuple[str, str]:
    """동일 건물 내 다층 헬스장(B1 vs 3F) 및 1호점/2호점 오병합을 막는 3D 식별 키."""
    joined = f"{name} {addr}"
    floor = ""
    m_b = re.search(r"(?:지하|B)\s*(\d+)\s*층?", joined, re.I)
    if m_b:
        floor = f"B{m_b.group(1)}"
    else:
        m_f = re.search(r"(\d+)\s*층", joined)
        if m_f:
            floor = f"{m_f.group(1)}F"
    ordinal = ""
    m_ord = re.search(r"(\d+\s*호점|본점)", name)
    if m_ord:
        ordinal = re.sub(r"\s+", "", m_ord.group(1))
    return floor, ordinal


def detect_region(addr: str) -> str | None:
    a = addr.strip()
    prefixes = [
        (("서울",), "seoul"),
        (("부산",), "busan"),
        (("대구",), "daegu"),
        (("인천",), "incheon"),
        (("대전",), "daejeon"),
        (("울산",), "ulsan"),
        (("세종",), "sejong"),
        (("경기",), "gyeonggi"),
        (("강원",), "gangwon"),
        (("충청북도", "충북"), "chungbuk"),
        (("충청남도", "충남"), "chungnam"),
        (("전라북도", "전북"), "jeonbuk"),
        (("광주", "전라남도", "전남"), "jeonnamGwangju"),
        (("경상북도", "경북"), "gyeongbuk"),
        (("경상남도", "경남"), "gyeongnam"),
        (("제주",), "jeju"),
    ]
    for keys, region in prefixes:
        if any(a.startswith(k) for k in keys):
            return region
    return None


def infer_preset_and_brands(ko_name: str) -> tuple[str, list[str], int]:
    norm = normalize_token(ko_name)
    if any(k in norm for k in ("구민체육", "국민체육", "시민체육", "문화체육", "종합운동장", "올림픽기념", "스포츠센터")):
        return "public_center", ["kaesun", "drax", "lexco"], 15
    if any(k in norm for k in ("호텔", "신라", "롯데호텔", "조선", "하얏트", "메리어트", "힐튼", "포시즌스", "시그니엘", "파라다이스")):
        return "hotel_gym", ["technogym", "life_fitness"], 10
    if any(k in norm for k in ("크로스핏", "하이록스", "crossfit", "hyrox")):
        return "crossfit_box", ["concept2", "strength_life"], 20
    chains = [
        ("에이블짐", ["hammer_strength", "panatta", "newtech"]),
        ("짐박스", ["hammer_strength", "life_fitness", "matrix"]),
        ("스포애니", ["newtech", "life_fitness", "matrix"]),
        ("고투", ["hoist", "newtech", "drax"]),
        ("바디채널", ["hammer_strength", "newtech", "drax"]),
        ("디랙스핏", ["drax"]),
        ("버핏그라운드", ["hammer_strength", "concept2", "newtech"]),
        ("애니타임", ["life_fitness", "hammer_strength", "precor"]),
        ("헬스보이짐", ["newtech", "hammer_strength", "panatta"]),
    ]
    for token, brands in chains:
        if token in norm:
            return "commercial_full", brands, 15
    return "neighborhood_gym", ["newtech", "drax"], 15


# ---------------------------------------------------------------------------
# 전국 16개 시·도 검증 베이스라인 디렉터리 (공공체육시설 + 주요 상업 지점 + 크로스핏/호텔)
# 각 튜플: (slug, region, ko_name, en_name, district_ko, district_en, aliases, preset, brands, smith_kg, seed)
# ---------------------------------------------------------------------------

CURATED_GYMS: list[tuple] = [
    # 1. 서울 (seoul)
    ("seoul_able_yeoksam", "seoul", "에이블짐 역삼점", "Able Gym Yeoksam", "서울 강남구 역삼동", "Gangnam-gu, Seoul", ["역삼역", "테헤란로"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("seoul_able_gangnam", "seoul", "에이블짐 강남역점", "Able Gym Gangnam Station", "서울 강남구 역삼동", "Gangnam-gu, Seoul", ["강남역", "신논현"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("seoul_able_seongsu", "seoul", "에이블짐 성수점", "Able Gym Seongsu", "서울 성동구 성수동", "Seongdong-gu, Seoul", ["성수역", "뚝섬"], "commercial_full", ["hammer_strength", "panatta", "arsenal"], 15, False),
    ("seoul_able_nohyon", "seoul", "에이블짐 논현점", "Able Gym Nonhyeon", "서울 강남구 논현동", "Gangnam-gu, Seoul", ["논현역", "학동"], "commercial_full", ["panatta", "hammer_strength", "newtech"], 15, False),
    ("seoul_gymboxx_sillim", "seoul", "짐박스 신림역점", "Gymboxx Sillim Station", "서울 관악구 신림동", "Gwanak-gu, Seoul", ["신림역", "관악"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("seoul_gymboxx_seoul_univ", "seoul", "짐박스 서울대입구점", "Gymboxx SNU Station", "서울 관악구 봉천동", "Gwanak-gu, Seoul", ["서울대입구역", "샤로수길"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("seoul_gymboxx_hongdae", "seoul", "짐박스 홍대점", "Gymboxx Hongdae", "서울 마포구 동교동", "Mapo-gu, Seoul", ["홍대입구역", "연남"], "commercial_full", ["hammer_strength", "matrix", "life_fitness"], 15, True),
    ("seoul_spoany_yeouido", "seoul", "스포애니 여의도점", "SpoAny Yeouido", "서울 영등포구 여의도동", "Yeongdeungpo-gu, Seoul", ["여의도역", "샛강"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("seoul_spoany_gwanghwamun", "seoul", "스포애니 광화문점", "SpoAny Gwanghwamun", "서울 종로구 신문로", "Jongno-gu, Seoul", ["광화문역", "종각"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, False),
    ("seoul_spoany_jamsil", "seoul", "스포애니 잠실점", "SpoAny Jamsil", "서울 송파구 잠실동", "Songpa-gu, Seoul", ["잠실역", "잠실새내"], "commercial_full", ["newtech", "matrix", "life_fitness"], 15, False),
    ("seoul_spoany_magok", "seoul", "스포애니 마곡역점", "SpoAny Magok", "서울 강서구 마곡동", "Gangseo-gu, Seoul", ["마곡역", "발산"], "commercial_full", ["newtech", "life_fitness", "drax"], 15, False),
    ("seoul_butfit_seolleung", "seoul", "버핏그라운드 선릉점", "Butfit Ground Seolleung", "서울 강남구 대치동", "Gangnam-gu, Seoul", ["선릉역", "삼성"], "commercial_full", ["hammer_strength", "concept2", "newtech"], 15, True),
    ("seoul_butfit_gongdeok", "seoul", "버핏그라운드 공덕점", "Butfit Ground Gongdeok", "서울 마포구 공덕동", "Mapo-gu, Seoul", ["공덕역", "마포"], "commercial_full", ["hammer_strength", "concept2", "life_fitness"], 15, False),
    ("seoul_draxfit_cheongdam", "seoul", "디랙스핏 청담점", "DRAX Fit Cheongdam", "서울 강남구 청담동", "Gangnam-gu, Seoul", ["청담역", "압구정"], "commercial_full", ["drax"], 15, False),
    ("seoul_goto_gasan", "seoul", "고투피트니스 가산디지털점", "GOTO Fitness Gasan Digital", "서울 금천구 가산동", "Geumcheon-gu, Seoul", ["가산디지털단지역", "구로"], "commercial_full", ["hoist", "newtech", "drax"], 15, False),
    ("seoul_bodychannel_nowon", "seoul", "바디채널 노원역점", "BodyChannel Nowon", "서울 노원구 상계동", "Nowon-gu, Seoul", ["노원역", "상계"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("seoul_healthboy_wangsimni", "seoul", "헬스보이짐 왕십리점", "HealthBoy Gym Wangsimni", "서울 성동구 행당동", "Seongdong-gu, Seoul", ["왕십리역", "한양대"], "commercial_full", ["newtech", "panatta", "hammer_strength"], 15, False),
    ("seoul_seocho_public", "seoul", "서초구민체육센터", "Seocho District Sports Center", "서울 서초구 잠원동", "Seocho-gu, Seoul", ["반포", "잠원역"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_olympic_swim_gym", "seoul", "올림픽공원 스포츠센터", "Olympic Park Sports Center", "서울 송파구 방이동", "Songpa-gu, Seoul", ["올림픽공원역", "방이"], "public_center", ["drax", "technogym", "kaesun"], 15, False),
    ("seoul_mapo_public", "seoul", "마포구민체육센터", "Mapo District Sports Center", "서울 마포구 망원동", "Mapo-gu, Seoul", ["망원역", "합정"], "public_center", ["kaesun", "drax", "lexco"], 15, False),
    ("seoul_jongno_olympic", "seoul", "종로구 올림픽기념국민생활관", "Jongno Olympic Memorial Sports Center", "서울 종로구 혜화동", "Jongno-gu, Seoul", ["혜화역", "대학로"], "public_center", ["kaesun", "drax"], 15, False),
    ("seoul_crossfit_hannam", "seoul", "크로스핏 한남", "CrossFit Hannam", "서울 용산구 한남동", "Yongsan-gu, Seoul", ["한남동", "이태원"], "crossfit_box", ["concept2", "strength_life"], 20, False),
    ("seoul_shilla_fitness", "seoul", "서울신라호텔 피트니스", "The Shilla Seoul Fitness", "서울 중구 장충동", "Jung-gu, Seoul", ["동대입구역", "장충"], "hotel_gym", ["technogym", "life_fitness"], 10, False),

    # 2. 부산 (busan)
    ("busan_healthboy_seomyeon", "busan", "헬스보이짐 서면점", "HealthBoy Gym Seomyeon", "부산 부산진구 부전동", "Busanjin-gu, Busan", ["서면역", "전포"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("busan_able_haeundae", "busan", "에이블짐 해운대점", "Able Gym Haeundae", "부산 해운대구 우동", "Haeundae-gu, Busan", ["해운대역", "마린시티"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("busan_gymboxx_pnu", "busan", "짐박스 부산대점", "Gymboxx PNU", "부산 금정구 장전동", "Geumjeong-gu, Busan", ["부산대역", "장전"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, False),
    ("busan_spoany_centum", "busan", "스포애니 센텀시티점", "SpoAny Centum City", "부산 해운대구 우동", "Haeundae-gu, Busan", ["센텀시티역", "벡스코"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("busan_bodychannel_hadan", "busan", "바디채널 하단점", "BodyChannel Hadan", "부산 사하구 하단동", "Saha-gu, Busan", ["하단역", "동아대"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("busan_goto_gwangan", "busan", "고투피트니스 광안리점", "GOTO Fitness Gwangalli", "부산 수영구 광안동", "Suyeong-gu, Busan", ["광안역", "수영"], "commercial_full", ["hoist", "newtech", "drax"], 15, False),
    ("busan_sajik_public", "busan", "부산 사직실내체육관 국민체육센터", "Busan Sajik National Sports Center", "부산 동래구 사직동", "Dongnae-gu, Busan", ["사직역", "동래"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("busan_yeongdo_public", "busan", "영도구 국민체육센터", "Yeongdo National Sports Center", "부산 영도구 동삼동", "Yeongdo-gu, Busan", ["영도", "태종대"], "public_center", ["kaesun", "drax"], 15, False),
    ("busan_signiel_fitness", "busan", "시그니엘 부산 피트니스", "Signiel Busan Fitness", "부산 해운대구 중동", "Haeundae-gu, Busan", ["엘시티", "해운대"], "hotel_gym", ["technogym", "life_fitness"], 10, False),
    ("busan_crossfit_seomyeon", "busan", "크로스핏 서면", "CrossFit Seomyeon", "부산 부산진구 전포동", "Busanjin-gu, Busan", ["전포역", "서면"], "crossfit_box", ["concept2", "strength_life"], 20, False),

    # 3. 대구 (daegu)
    ("daegu_healthboy_dongseongno", "daegu", "헬스보이짐 동성로점", "HealthBoy Gym Dongseong-ro", "대구 중구 동성로", "Jung-gu, Daegu", ["중앙로역", "반월당역"], "commercial_full", ["newtech", "panatta", "hammer_strength"], 15, True),
    ("daegu_able_suseong", "daegu", "에이블짐 수성범어점", "Able Gym Suseong Beomeo", "대구 수성구 범어동", "Suseong-gu, Daegu", ["범어역", "수성구청"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("daegu_gymboxx_knu", "daegu", "짐박스 경북대점", "Gymboxx KNU", "대구 북구 산격동", "Buk-gu, Daegu", ["경북대북문", "산격"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("daegu_bodychannel_sangin", "daegu", "바디채널 상인역점", "BodyChannel Sangin", "대구 달서구 상인동", "Dalseo-gu, Daegu", ["상인역", "월배"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("daegu_duryu_public", "daegu", "대구 두류국민체육센터", "Daegu Duryu National Sports Center", "대구 달서구 두류동", "Dalseo-gu, Daegu", ["두류역", "두류공원"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("daegu_suseong_public", "daegu", "수성국민체육센터", "Suseong National Sports Center", "대구 수성구 범물동", "Suseong-gu, Daegu", ["범물역", "지산"], "public_center", ["kaesun", "drax"], 15, False),
    ("daegu_crossfit_beomeo", "daegu", "크로스핏 수성", "CrossFit Suseong", "대구 수성구 만촌동", "Suseong-gu, Daegu", ["만촌역", "범어"], "crossfit_box", ["concept2", "strength_life"], 20, False),

    # 4. 인천 (incheon)
    ("incheon_bodychannel_bupyeong", "incheon", "바디채널 부평역점", "BodyChannel Bupyeong", "인천 부평구 부평동", "Bupyeong-gu, Incheon", ["부평역", "부평시장"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("incheon_able_songdo", "incheon", "에이블짐 송도점", "Able Gym Songdo", "인천 연수구 송도동", "Yeonsu-gu, Incheon", ["센트럴파크역", "인천대입구"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("incheon_spoany_guwol", "incheon", "스포애니 구월로데오점", "SpoAny Guwol Rodeo", "인천 남동구 구월동", "Namdong-gu, Incheon", ["인천시청역", "예술회관역"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, False),
    ("incheon_gymboxx_cheongna", "incheon", "짐박스 청라점", "Gymboxx Cheongna", "인천 서구 청라동", "Seo-gu, Incheon", ["청라국제도시", "커낼웨이"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, False),
    ("incheon_munhak_public", "incheon", "인천 문학박태환수영장 국민체육센터", "Incheon Munhak Sports Center", "인천 미추홀구 문학동", "Michuhol-gu, Incheon", ["문학경기장역", "미추홀"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("incheon_paradise_fitness", "incheon", "파라다이스시티 피트니스", "Paradise City Incheon Fitness", "인천 중구 운서동", "Jung-gu, Incheon", ["영종도", "인천공항"], "hotel_gym", ["technogym", "life_fitness"], 10, False),

    # 5. 대전 (daejeon)
    ("daejeon_able_dunsan", "daejeon", "에이블짐 둔산점", "Able Gym Dunsan", "대전 서구 둔산동", "Seo-gu, Daejeon", ["시청역", "정부청사역"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("daejeon_gymboxx_gungdong", "daejeon", "짐박스 충남대점", "Gymboxx CNU Yuseong", "대전 유성구 궁동", "Yuseong-gu, Daejeon", ["충남대", "유성온천역"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("daejeon_healthboy_eunhaeng", "daejeon", "헬스보이짐 은행동점", "HealthBoy Gym Eunhaeng", "대전 중구 은행동", "Jung-gu, Daejeon", ["중앙로역", "대전역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, False),
    ("daejeon_hanbat_public", "daejeon", "대전 한밭국민체육센터", "Daejeon Hanbat National Sports Center", "대전 중구 부사동", "Jung-gu, Daejeon", ["한밭종합운동장", "보문산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("daejeon_yuseong_public", "daejeon", "유성구 국민체육센터", "Yuseong National Sports Center", "대전 유성구 신성동", "Yuseong-gu, Daejeon", ["대덕연구단지", "신성"], "public_center", ["kaesun", "drax"], 15, False),

    # 6. 울산 (ulsan)
    ("ulsan_healthboy_samsan", "ulsan", "헬스보이짐 울산삼산점", "HealthBoy Gym Ulsan Samsan", "울산 남구 삼산동", "Nam-gu, Ulsan", ["삼산로", "태화강역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("ulsan_gymboxx_ugeo", "ulsan", "짐박스 울산대점", "Gymboxx University of Ulsan", "울산 남구 무거동", "Nam-gu, Ulsan", ["울산대", "무거동"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("ulsan_munsu_public", "ulsan", "울산 문수실내수영장 국민체육센터", "Ulsan Munsu National Sports Center", "울산 남구 옥동", "Nam-gu, Ulsan", ["문수체육공원", "옥동"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("ulsan_donggu_public", "ulsan", "울산 동구 국민체육센터", "Ulsan Dong-gu National Sports Center", "울산 동구 화정동", "Dong-gu, Ulsan", ["일산해수욕장", "방어진"], "public_center", ["kaesun", "drax"], 15, False),

    # 7. 세종 (sejong)
    ("sejong_able_naseong", "sejong", "에이블짐 세종나성점", "Able Gym Sejong Naseong", "세종 나성동", "Naseong-dong, Sejong", ["정부세종청사", "나성로"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("sejong_healthboy_dodam", "sejong", "헬스보이짐 세종도담점", "HealthBoy Gym Sejong Dodam", "세종 도담동", "Dodam-dong, Sejong", ["도담동", "어진동"], "commercial_full", ["newtech", "hammer_strength", "drax"], 15, False),
    ("sejong_citizen_public", "sejong", "세종시민체육관 체력단련실", "Sejong Civic Gymnasium Fitness", "세종 조치원읍", "Jochiwon-eup, Sejong", ["조치원역", "세종시"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("sejong_boram_public", "sejong", "세종 보람복합커뮤니티 국민체육센터", "Sejong Boram Public Sports Center", "세종 보람동", "Boram-dong, Sejong", ["세종시청", "보람동"], "public_center", ["drax", "kaesun"], 15, False),

    # 8. 경기 (gyeonggi)
    ("gyeonggi_able_pangyo", "gyeonggi", "에이블짐 판교역점", "Able Gym Pangyo Station", "경기 성남시 분당구 백현동", "Bundang-gu, Seongnam, Gyeonggi", ["판교역", "테크노밸리"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("gyeonggi_spoany_seohyeon", "gyeonggi", "스포애니 서현역점", "SpoAny Seohyeon Station", "경기 성남시 분당구 서현동", "Bundang-gu, Seongnam, Gyeonggi", ["서현역", "분당"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("gyeonggi_gymboxx_suwon_ingye", "gyeonggi", "짐박스 수원인계점", "Gymboxx Suwon Ingye", "경기 수원시 팔달구 인계동", "Paldal-gu, Suwon, Gyeonggi", ["수원시청역", "인계동"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("gyeonggi_able_gwanggyo", "gyeonggi", "에이블짐 광교중앙점", "Able Gym Gwanggyo Central", "경기 수원시 영통구 이의동", "Yeongtong-gu, Suwon, Gyeonggi", ["광교중앙역", "아주대"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, False),
    ("gyeonggi_bodychannel_ilsan", "gyeonggi", "바디채널 일산라페스타점", "BodyChannel Ilsan Lafesta", "경기 고양시 일산동구 장항동", "Ilsandong-gu, Goyang, Gyeonggi", ["정발산역", "일산호수공원"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gyeonggi_spoany_dongtan", "gyeonggi", "스포애니 동탄역점", "SpoAny Dongtan Station", "경기 화성시 오산동", "Hwaseong, Gyeonggi", ["동탄역", "화성"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, False),
    ("gyeonggi_goto_anyang_pyeongchon", "gyeonggi", "고투피트니스 범계평촌점", "GOTO Fitness Beomgye Pyeongchon", "경기 안양시 동안구 호계동", "Dongan-gu, Anyang, Gyeonggi", ["범계역", "평촌역"], "commercial_full", ["hoist", "newtech", "drax"], 15, False),
    ("gyeonggi_bodychannel_bucheon", "gyeonggi", "바디채널 중동점", "BodyChannel Bucheon Jungdong", "경기 부천시 원미구 중동", "Wonmi-gu, Bucheon, Gyeonggi", ["신중동역", "부천시청"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("gyeonggi_draxfit_gwacheon", "gyeonggi", "디랙스핏 과천점", "DRAX Fit Gwacheon", "경기 과천시 별양동", "Gwacheon, Gyeonggi", ["정부과천청사역", "과천"], "commercial_full", ["drax"], 15, False),
    ("gyeonggi_healthboy_uijeongbu", "gyeonggi", "헬스보이짐 의정부역점", "HealthBoy Gym Uijeongbu", "경기 의정부시 의정부동", "Uijeongbu, Gyeonggi", ["의정부역", "회룡"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, False),
    ("gyeonggi_tancheon_public", "gyeonggi", "성남 탄천종합운동장 국민체육센터", "Seongnam Tancheon Sports Complex", "경기 성남시 분당구 야탑동", "Bundang-gu, Seongnam, Gyeonggi", ["야탑역", "탄천"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeonggi_goyang_public", "gyeonggi", "고양체육관 국민체육센터", "Goyang Gymnasium Sports Center", "경기 고양시 일산서구 대화동", "Ilsanseo-gu, Goyang, Gyeonggi", ["대화역", "킨텍스"], "public_center", ["kaesun", "drax"], 15, False),

    # 9. 강원 (gangwon)
    ("gangwon_chuncheon_public", "gangwon", "춘천 국민체육센터", "Chuncheon National Sports Center", "강원 춘천시 석사동", "Chuncheon, Gangwon", ["남춘천역", "강원대"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gangwon_wonju_musil", "gangwon", "에이블짐 원주무실점", "Able Gym Wonju Musil", "강원 원주시 무실동", "Wonju, Gangwon", ["원주시청", "원주혁신도시"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gangwon_gangneung_public", "gangwon", "강릉 올림픽파크 국민체육센터", "Gangneung Olympic Park Sports Center", "강원 강릉시 포남동", "Gangneung, Gangwon", ["강릉역", "교동"], "public_center", ["kaesun", "drax"], 15, False),
    ("gangwon_sokcho_fitness", "gangwon", "설악 워터피아·속초 국민체육센터", "Sokcho National Sports Center", "강원 속초시 교동", "Sokcho, Gangwon", ["속초", "청초호"], "public_center", ["kaesun", "lexco"], 15, False),

    # 10. 충북 (chungbuk)
    ("chungbuk_healthboy_cheongju", "chungbuk", "헬스보이짐 청주성안길점", "HealthBoy Gym Cheongju Seongan-gil", "충북 청주시 상당구 북문로", "Sangdang-gu, Cheongju, Chungbuk", ["성안길", "청주시청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("chungbuk_gymboxx_cbnu", "chungbuk", "짐박스 충북대점", "Gymboxx CBNU", "충북 청주시 서원구 사창동", "Seowon-gu, Cheongju, Chungbuk", ["충북대", "사창사거리"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("chungbuk_cheongju_public", "chungbuk", "청주 올림픽기념 국민생활관", "Cheongju Olympic Memorial Sports Center", "충북 청주시 서원구 사직동", "Seowon-gu, Cheongju, Chungbuk", ["청주종합운동장", "사직동"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("chungbuk_chungju_public", "chungbuk", "충주 호암국민체육센터", "Chungju Hoam National Sports Center", "충북 충주시 호암동", "Chungju, Chungbuk", ["호암지", "충주역"], "public_center", ["kaesun", "drax"], 15, False),

    # 11. 충남 (chungnam)
    ("chungnam_able_cheonan_buldang", "chungnam", "에이블짐 천안신불당점", "Able Gym Cheonan Sinbuldang", "충남 천안시 서북구 불당동", "Seobuk-gu, Cheonan, Chungnam", ["천안아산역", "불당동"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("chungnam_bodychannel_cheonan", "chungnam", "바디채널 천안두정점", "BodyChannel Cheonan Dujeong", "충남 천안시 서북구 두정동", "Seobuk-gu, Cheonan, Chungnam", ["두정역", "신부동"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("chungnam_cheonan_public", "chungnam", "천안 종합운동장 국민체육센터", "Cheonan Sports Complex Center", "충남 천안시 서북구 백석동", "Seobuk-gu, Cheonan, Chungnam", ["백석동", "천안시청"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("chungnam_asan_public", "chungnam", "아산 이순신종합운동장 체력단련실", "Asan Yi Sun-sin Sports Complex", "충남 아산시 풍기동", "Asan, Chungnam", ["온양온천역", "배방"], "public_center", ["kaesun", "drax"], 15, False),

    # 12. 전북 (jeonbuk)
    ("jeonbuk_healthboy_jeonju", "jeonbuk", "헬스보이짐 전주신시가지점", "HealthBoy Gym Jeonju New Town", "전북 전주시 완산구 효자동", "Wansan-gu, Jeonju, Jeonbuk", ["전주신시가지", "전북도청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jeonbuk_gymboxx_jbnu", "jeonbuk", "짐박스 전북대점", "Gymboxx JBNU", "전북 전주시 덕진구 덕진동", "Deokjin-gu, Jeonju, Jeonbuk", ["전북대", "덕진광장"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("jeonbuk_jeonju_public", "jeonbuk", "전주 화산체육관 국민체육센터", "Jeonju Hwasan National Sports Center", "전북 전주시 완산구 중화산동", "Wansan-gu, Jeonju, Jeonbuk", ["중화산동", "완산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jeonbuk_iksan_public", "jeonbuk", "익산 국민생활관 체력단련실", "Iksan National Sports Center", "전북 익산시 남중동", "Iksan, Jeonbuk", ["익산역", "원광대"], "public_center", ["kaesun", "drax"], 15, False),

    # 13. 전남·광주 (jeonnamGwangju — 2026-07-01 전남광주통합특별시)
    ("jngj_healthboy_sangmu", "jeonnamGwangju", "헬스보이짐 광주상무점", "HealthBoy Gym Gwangju Sangmu", "광주 서구 치평동", "Seo-gu, Gwangju", ["상무지구", "운천역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jngj_able_suwan", "jeonnamGwangju", "에이블짐 광주수완점", "Able Gym Gwangju Suwan", "광주 광산구 수완동", "Gwangsan-gu, Gwangju", ["수완지구", "첨단지구"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("jngj_gwangju_yeomju_public", "jeonnamGwangju", "광주 염주종합체육관 국민체육센터", "Gwangju Yeomju National Sports Center", "광주 서구 금호동", "Seo-gu, Gwangju", ["월드컵경기장", "금호지구"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jngj_suncheon_public", "jeonnamGwangju", "순천 팔마국민체육센터", "Suncheon Palma National Sports Center", "전남 순천시 연향동", "Suncheon, Jeonnam", ["순천역", "조례동"], "public_center", ["kaesun", "drax"], 15, False),
    ("jngj_yeosu_jinnam_public", "jeonnamGwangju", "여수 진남체육관 국민체육센터", "Yeosu Jinnam National Sports Center", "전남 여수시 오림동", "Yeosu, Jeonnam", ["여수엑스포", "여서동"], "public_center", ["kaesun", "lexco"], 15, False),
    ("jngj_mokpo_hadang", "jeonnamGwangju", "바디채널 목포하당점", "BodyChannel Mokpo Hadang", "전남 목포시 상동", "Mokpo, Jeonnam", ["평화광장", "하당"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),

    # 14. 경북 (gyeongbuk)
    ("gyeongbuk_healthboy_pohang", "gyeongbuk", "헬스보이짐 포항이동점", "HealthBoy Gym Pohang Idong", "경북 포항시 남구 이동", "Nam-gu, Pohang, Gyeongbuk", ["포항시청", "영일대"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("gyeongbuk_able_gumi", "gyeongbuk", "에이블짐 구미인동점", "Able Gym Gumi Indong", "경북 구미시 황상동", "Gumi, Gyeongbuk", ["인동", "구미역"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("gyeongbuk_gyeongsan_ynu", "gyeongbuk", "짐박스 영남대점", "Gymboxx Yeungnam Univ.", "경북 경산시 대동", "Gyeongsan, Gyeongbuk", ["영남대역", "경산"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("gyeongbuk_pohang_public", "gyeongbuk", "포항 시민체육관 국민체육센터", "Pohang Civic Sports Center", "경북 포항시 남구 대도동", "Nam-gu, Pohang, Gyeongbuk", ["포항종합운동장", "남구"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeongbuk_andong_public", "gyeongbuk", "안동 시민운동장 국민체육센터", "Andong National Sports Center", "경북 안동시 정하동", "Andong, Gyeongbuk", ["안동역", "옥동"], "public_center", ["kaesun", "drax"], 15, False),

    # 15. 경남 (gyeongnam)
    ("gyeongnam_healthboy_changwon", "gyeongnam", "헬스보이짐 창원상남점", "HealthBoy Gym Changwon Sangnam", "경남 창원시 성산구 상남동", "Seongsan-gu, Changwon, Gyeongnam", ["상남시장", "창원시청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("gyeongnam_able_gimhae", "gyeongnam", "에이블짐 김해내외점", "Able Gym Gimhae Naeoe", "경남 김해시 내동", "Gimhae, Gyeongnam", ["수로왕릉역", "내외동"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, False),
    ("gyeongnam_spoany_yangsan", "gyeongnam", "스포애니 양산중부점", "SpoAny Yangsan Central", "경남 양산시 중부동", "Yangsan, Gyeongnam", ["양산역", "물금"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, False),
    ("gyeongnam_changwon_public", "gyeongnam", "창원 시민생활체육관", "Changwon Civic Sports Center", "경남 창원시 성산구 중앙동", "Seongsan-gu, Changwon, Gyeongnam", ["성산구", "마산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeongnam_jinju_public", "gyeongnam", "진주 실내체육관 국민체육센터", "Jinju National Sports Center", "경남 진주시 초전동", "Jinju, Gyeongnam", ["진주혁신도시", "경상국립대"], "public_center", ["kaesun", "drax"], 15, False),

    # 16. 제주 (jeju)
    ("jeju_healthboy_nohyeong", "jeju", "헬스보이짐 제주노형점", "HealthBoy Gym Jeju Nohyeong", "제주 제주시 노형동", "Jeju-si, Jeju", ["신제주", "연동"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jeju_gymboxx_ido", "jeju", "짐박스 제주시청점", "Gymboxx Jeju City Hall", "제주 제주시 이도이동", "Jeju-si, Jeju", ["제주시청", "이도동"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, False),
    ("jeju_sarabong_public", "jeju", "제주 사라봉다목적체육관 국민체육센터", "Jeju Sarabong National Sports Center", "제주 제주시 건입동", "Jeju-si, Jeju", ["제주항", "사라봉"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jeju_seogwipo_public", "jeju", "서귀포 국민체육센터", "Seogwipo National Sports Center", "제주 서귀포시 강창학로", "Seogwipo-si, Jeju", ["중문", "서귀포월드컵경기장"], "public_center", ["kaesun", "drax"], 15, False),
    ("jeju_shilla_fitness", "jeju", "제주신라호텔 피트니스", "The Shilla Jeju Fitness", "제주 서귀포시 색달동", "Seogwipo-si, Jeju", ["중문관광단지", "색달"], "hotel_gym", ["technogym", "life_fitness"], 10, False),
]


def build_curated_entries() -> tuple[dict[str, list[dict]], list[dict]]:
    by_region: dict[str, list[dict]] = {r: [] for r in REGIONS}
    seeds: list[dict] = []
    for (
        slug,
        region,
        ko_name,
        en_name,
        district_ko,
        district_en,
        aliases,
        preset,
        brands,
        smith_kg,
        is_seed,
    ) in CURATED_GYMS:
        entry = {
            "id": f"kr_{slug}",
            "region": region,
            "name": en_name,
            "ko": ko_name,
            "district": district_en,
            "districtKo": district_ko,
            "aliases": list(aliases),
            "preset": preset,
            "brands": list(brands),
            "smithBarKg": smith_kg,
            "source": "public_directory",
        }
        by_region[region].append(entry)
        if is_seed:
            seeds.append(entry)
    return by_region, seeds


def valid_brand_ids() -> set[str]:
    if MACHINES_CATALOG.exists():
        data = json.loads(MACHINES_CATALOG.read_text(encoding="utf-8"))
        return {b["id"] for b in data.get("brands", [])}
    return {
        "newtech", "drax", "lexco", "strength_life", "hammer_strength",
        "life_fitness", "technogym", "matrix", "cybex", "panatta",
        "hoist", "precor", "nautilus", "arsenal", "impulse", "kaesun",
        "jk_industrial", "motus", "prime", "atlantis", "gym80",
        "booty_builder", "concept2", "stairmaster",
    }


def validate_entry(entry: dict, seen_ids: set[str], known_brands: set[str]) -> list[str]:
    errs: list[str] = []
    gid = str(entry.get("id", ""))
    if not GYM_ID.match(gid):
        errs.append(f"잘못된 지점 id: {gid}")
    if gid in seen_ids:
        errs.append(f"중복 지점 id: {gid}")
    seen_ids.add(gid)

    region = entry.get("region")
    if region not in REGIONS:
        errs.append(f"{gid}: 알 수 없는 region {region}")

    for field in ("name", "district"):
        val = str(entry.get(field, "")).strip()
        if not val or HANGUL.search(val):
            errs.append(f"{gid}: 영문 {field}에 한글이 있거나 비어 있음 ({val})")

    ko = str(entry.get("ko", "")).strip()
    d_ko = str(entry.get("districtKo", "")).strip()
    if not ko or not d_ko:
        errs.append(f"{gid}: ko 또는 districtKo 비어 있음")

    if is_private_facility(ko, d_ko) or is_private_facility(entry.get("name", ""), entry.get("district", "")):
        errs.append(f"{gid}: 비공개 주거·사내·홈짐 시설은 공용 디렉터리에 포함할 수 없음 ({ko})")

    if entry.get("preset") not in PUBLIC_PRESETS:
        errs.append(f"{gid}: 허용되지 않은 공용 preset {entry.get('preset')}")

    brands = entry.get("brands", [])
    if not isinstance(brands, list) or not all(b in known_brands for b in brands):
        errs.append(f"{gid}: 등록되지 않은 브랜드 포함 {brands}")

    smith = entry.get("smithBarKg")
    if not isinstance(smith, (int, float)) or not (0 <= smith <= 40):
        errs.append(f"{gid}: 비정상 smithBarKg {smith}")
    return errs


def cmd_build() -> int:
    by_region, seeds = build_curated_entries()
    known_brands = valid_brand_ids()
    seen_ids: set[str] = set()
    errs: list[str] = []
    for region in REGIONS:
        items = by_region[region]
        if not items:
            errs.append(f"{region}: 지점이 0개임")
        for item in items:
            errs.extend(validate_entry(item, seen_ids, known_brands))
    if errs:
        for e in errs:
            print(e, file=sys.stderr)
        return 1

    GYMS_DIR.mkdir(parents=True, exist_ok=True)
    index_regions: dict[str, dict] = {}
    total = 0
    for region in REGIONS:
        items = by_region[region]
        total += len(items)
        fname = f"kr-{region}.json"
        payload = {
            "schema": 1,
            "revision": 1,
            "region": region,
            "gyms": items,
        }
        (GYMS_DIR / fname).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        index_regions[region] = {
            "file": fname,
            "count": len(items),
            "revision": 1,
        }

    index_payload = {
        "schema": 1,
        "revision": 1,
        "total": total,
        "regions": index_regions,
    }
    (GYMS_DIR / "index.json").write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    APP_SEED.parent.mkdir(parents=True, exist_ok=True)
    seed_payload = {
        "schema": 1,
        "revision": 1,
        "gyms": seeds,
    }
    APP_SEED.write_text(
        json.dumps(seed_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"생성 완료: 16개 시·도 샤드 총 {total}개 지점 ({GYMS_DIR}), "
        f"앱 오프라인 시드 {len(seeds)}개 지점 ({APP_SEED})"
    )
    return 0


def _read_csv_rows(source_path: Path):
    raw_bytes: bytes
    if source_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(source_path, "r") as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_names:
                raise SystemExit(f"ZIP 안에 CSV 파일이 없음: {source_path}")
            raw_bytes = zf.read(csv_names[0])
    else:
        raw_bytes = source_path.read_bytes()

    text = None
    for enc in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="replace")
    return csv.DictReader(io.StringIO(text))


def cmd_ingest(csv_path_str: str) -> int:
    """행정안전부 LOCALDATA / 소상공인 상가정보 / 공공체육시설 CSV(또는 ZIP) 병합."""
    source_path = Path(csv_path_str)
    if not source_path.exists():
        print(f"파일을 찾을 수 없음: {source_path}", file=sys.stderr)
        return 1

    # 기존 샤드 적재(없으면 먼저 build)
    if not (GYMS_DIR / "index.json").exists():
        rc = cmd_build()
        if rc != 0:
            return rc

    by_region: dict[str, list[dict]] = {}
    dedup_seen: set[str] = set()
    id_seen: set[str] = set()
    for region in REGIONS:
        shard = json.loads((GYMS_DIR / f"kr-{region}.json").read_text(encoding="utf-8"))
        by_region[region] = shard.get("gyms", [])
        for g in by_region[region]:
            id_seen.add(g["id"])
            fl, ord_k = extract_floor_and_ordinal(g["ko"], g["districtKo"])
            dedup_seen.add(f"{region}|{normalize_token(g['ko'])}|{fl}|{ord_k}")

    added = 0
    skipped_private = 0
    reader = _read_csv_rows(source_path)
    for row in reader:
        # 영업상태 필터(LOCALDATA: 영업상태구분코드 == '01' 또는 영업/정상)
        status_code = (row.get("영업상태구분코드") or "").strip()
        status_name = (row.get("영업상태명") or "").strip()
        if status_code and status_code != "01":
            continue
        if status_name and any(closed in status_name for closed in ("폐업", "취소", "말소", "휴업")):
            continue

        ko_name = (
            row.get("사업장명")
            or row.get("상호명")
            or row.get("시설명")
            or ""
        ).strip()
        road_addr = (
            row.get("도로명전체주소")
            or row.get("도로명주소")
            or row.get("소재지도로명주소")
            or row.get("지번주소")
            or row.get("소재지전체주소")
            or ""
        ).strip()
        if not ko_name or not road_addr:
            continue

        if is_private_facility(ko_name, road_addr):
            skipped_private += 1
            continue

        region = detect_region(road_addr)
        if region is None:
            continue

        floor, ordinal = extract_floor_and_ordinal(
            ko_name, f"{road_addr} {row.get('층정보', '')}"
        )
        dkey = f"{region}|{normalize_token(ko_name)}|{floor}|{ordinal}"
        if dkey in dedup_seen:
            continue
        dedup_seen.add(dkey)

        # EPSG:5174 좌표 변환 검증(제공된 경우)
        lat_lon: tuple[float, float] | None = None
        x_str = (row.get("좌표정보(x)") or row.get("좌표정보(X)") or "").strip()
        y_str = (row.get("좌표정보(y)") or row.get("좌표정보(Y)") or "").strip()
        if x_str and y_str:
            try:
                lat, lon = epsg5174_to_wgs84(float(x_str), float(y_str))
                if 32.9 <= lat <= 38.9 and 124.0 <= lon <= 132.0:
                    lat_lon = (lat, lon)
            except ValueError:
                pass

        addr_parts = road_addr.split()
        district_ko = " ".join(addr_parts[:3]) if len(addr_parts) >= 3 else road_addr
        en_name = romanize_korean(ko_name)
        en_dist = romanize_korean(district_ko)
        if not en_name or HANGUL.search(en_name) or not en_dist or HANGUL.search(en_dist):
            continue

        slug_base = re.sub(r"[^a-z0-9]+", "_", en_name.lower()).strip("_")[:36] or "gym"
        gid = f"kr_{region.lower()}_{slug_base}"
        seq = 2
        while gid in id_seen:
            gid = f"kr_{region.lower()}_{slug_base}_{seq}"
            seq += 1
        id_seen.add(gid)

        preset, brands, smith_kg = infer_preset_and_brands(ko_name)
        entry: dict = {
            "id": gid,
            "region": region,
            "name": en_name[:60],
            "ko": ko_name[:40],
            "district": en_dist[:60],
            "districtKo": district_ko[:40],
            "aliases": [p for p in [floor, ordinal] if p],
            "preset": preset,
            "brands": brands,
            "smithBarKg": smith_kg,
            "source": "public_open_data",
        }
        if lat_lon is not None:
            entry["lat"] = lat_lon[0]
            entry["lon"] = lat_lon[1]
        by_region[region].append(entry)
        added += 1

    total = 0
    index_regions: dict[str, dict] = {}
    for region in REGIONS:
        items = by_region[region]
        total += len(items)
        fname = f"kr-{region}.json"
        (GYMS_DIR / fname).write_text(
            json.dumps(
                {"schema": 1, "revision": 1, "region": region, "gyms": items},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        index_regions[region] = {"file": fname, "count": len(items), "revision": 1}

    (GYMS_DIR / "index.json").write_text(
        json.dumps(
            {"schema": 1, "revision": 1, "total": total, "regions": index_regions},
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"공공데이터 병합 완료: 신규 {added}개 추가, 비공개 시설 {skipped_private}개 차단 (총 {total}개)")
    return 0


def cmd_check() -> int:
    errs: list[str] = []

    # 1. EPSG:5174 → WGS84 측지 변환 정확도 자체 검증 (서울시청 인근 TM 198038, 451524 → ~37.5665, 126.9780)
    lat, lon = epsg5174_to_wgs84(198038.0, 451524.0)
    if not (37.55 <= lat <= 37.58 and 126.96 <= lon <= 126.99):
        errs.append(f"EPSG:5174 → WGS84 투영 변환 오차 초과: ({lat}, {lon})")

    # 2. 비공개 시설 차단 필터 자체 검증
    for sample in ("래미안 퍼스티지 커뮤니티", "반포자이 입주민 헬스장", "103동 1204호 홈짐", "판교 사내피트니스"):
        if not is_private_facility(sample):
            errs.append(f"비공개 시설 차단 누락: {sample}")

    # 3. index.json 및 16개 시·도 샤드 검증
    idx_file = GYMS_DIR / "index.json"
    if not idx_file.exists():
        errs.append(f"인덱스 파일 없음: {idx_file}")
    else:
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
        if idx.get("schema") != 1:
            errs.append("index.json schema는 1이어야 함")
        regions_meta = idx.get("regions", {})
        if set(regions_meta.keys()) != set(REGIONS):
            errs.append(f"16개 시·도 누락 또는 불일치: {set(REGIONS) ^ set(regions_meta.keys())}")

    known_brands = valid_brand_ids()
    seen_ids: set[str] = set()
    total = 0
    for region in REGIONS:
        shard_file = GYMS_DIR / f"kr-{region}.json"
        if not shard_file.exists():
            errs.append(f"샤드 파일 없음: {shard_file}")
            continue
        shard = json.loads(shard_file.read_text(encoding="utf-8"))
        if shard.get("region") != region:
            errs.append(f"{shard_file}: region 불일치")
        gyms = shard.get("gyms", [])
        if not gyms:
            errs.append(f"{shard_file}: 지점 0개")
        total += len(gyms)
        for g in gyms:
            if g.get("region") != region:
                errs.append(f"{g.get('id')}: 샤드({region})와 항목 region({g.get('region')}) 불일치")
            errs.extend(validate_entry(g, seen_ids, known_brands))

    # 4. 앱 오프라인 시드(kr-gyms-seed.json) 검증: 16개 시·도 모두 최소 1개 이상 포함
    if not APP_SEED.exists():
        errs.append(f"앱 오프라인 시드 없음: {APP_SEED}")
    else:
        seed = json.loads(APP_SEED.read_text(encoding="utf-8"))
        seed_gyms = seed.get("gyms", [])
        seed_seen: set[str] = set()
        seed_regions: set[str] = set()
        for g in seed_gyms:
            seed_regions.add(g.get("region", ""))
            errs.extend(validate_entry(g, seed_seen, known_brands))
        missing_seed_regions = set(REGIONS) - seed_regions
        if missing_seed_regions:
            errs.append(f"앱 오프라인 시드에 빠진 시·도: {sorted(missing_seed_regions)}")

    if errs:
        for e in errs:
            print(e, file=sys.stderr)
        return 1

    print(
        f"검사 통과: 16개 시·도 샤드 총 {total}개 지점, "
        f"앱 시드 16개 시·도 완비, 한글 누수 0건, 비공개 시설 0건, EPSG:5174 변환 정상 ({lat}, {lon})"
    )
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "build":
        return cmd_build()
    if cmd == "check":
        return cmd_check()
    if cmd == "ingest" and len(sys.argv) >= 3:
        return cmd_ingest(sys.argv[2])
    print("사용법: python3 tools/gyms_etl.py [build|check|ingest <csv_or_zip>]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

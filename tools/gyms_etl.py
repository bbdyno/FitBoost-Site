#!/usr/bin/env python3
"""전국 헬스장·공공체육시설 대규모 정적 디렉터리 ETL 및 16개 시·도 샤드 생성 도구.

합법 공공데이터(행정안전부 LOCALDATA 생활_체력단련장업·생활_종합체육시설업 EPSG:5174 CSV,
전국 시·군·구 공공체육센터, 주요 프랜차이즈 공식 지점 정보)를 정제·3D 중복제거하고,
비공개 주거·사내·홈짐 시설을 원천 배제한 뒤 16개 시·도(`KoreaRegion`) 정적 JSON 샤드와
앱 오프라인 시드(`kr-gyms-seed.json`)를 생성한다.

    python3 tools/gyms_etl.py build                         큐레이션 + 전국 공공·프랜차이즈 통합 빌드
    python3 tools/gyms_etl.py build --raw-dir <경로>        원본 LOCALDATA CSV·프랜차이즈 HTML 포함 풀 빌드
    python3 tools/gyms_etl.py check                         스키마·16개 지역·한글 누수·비공개 시설 혼입·투영 변환 검사
    python3 tools/gyms_etl.py ingest <csv/zip>              단일 공공데이터 CSV/ZIP을 읽어 지역별 샤드에 병합
"""

from __future__ import annotations

import csv
import hashlib
import html as html_lib
import io
import json
import math
import os
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GYMS_DIR = ROOT / "docs/gyms"
MACHINES_CATALOG = ROOT / "docs/machines/catalog.json"
APP = Path(os.environ.get("FITBOOST_APP", ROOT.parent / "FitBoost"))
APP_SEED = APP / "assets/fitboost/data/kr-gyms-seed.json"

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

VALID_TIERS = (
    "pt_studio",
    "circuit_women",
    "luxury_hotel",
)

HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
GYM_ID = re.compile(r"^kr_[a-z0-9][a-z0-9_]{3,63}$")
DONG_HO = re.compile(r"\d+\s*동\s*\d+\s*호")

# 앱 Dart `GymSmartSeeder.isPrivateFacilityName`의 완전 상위집합(통과율 100% 보장).
PRIVATE_TOKENS = (
    "아파트", "래미안", "자이", "자이안", "힐스테이트", "푸르지오", "더샵",
    "아이파크", "롯데캐슬", "e편한세상", "아크로리버", "아크로비스타", "아크로타워",
    "아크로서울", "아크로텔", "아크로힐스", "디에이치", "오피스텔",
    "트리지움", "리센츠", "헬리오시티", "파크리오", "경희궁의아침", "타워팰리스",
    "올림픽선수기자촌", "올림픽훼밀리", "주상복합",
    "입주민", "단지내", "커뮤니티센터", "커뮤니티헬스", "아파트커뮤니티", "빌라",
    "사내헬스", "사내피트니스", "사옥", "임직원", "회사헬스", "본사피트니스",
    "연수원", "기숙사", "삼성전자", "현대자동차", "sk하이닉스", "sk네트웍스",
    "lg사이언스", "lg전자", "포스코사내", "군부대", "관사",
    "홈짐", "내방홈짐", "내방헬스", "우리집", "집헬스",
    "apartment", "appartement", "condo", "residencegym", "residentie",
    "residence", "résidence", "wohnung", "corporategym", "officegym",
    "employeegym", "bedrijfsfitness", "firmenfitness",
    "homegym", "garagegym", "thuisgym", "heimstudio", "sallemaison",
)

# 체력단련장업 외 순수 유아·비웨이트 시설 배제 키워드(단, PT/헬스/피트니스/짐 병기 시 유지).
NON_WEIGHT_ONLY_TOKENS = (
    "키즈", "어린이", "유아", "베이비", "태권도", "합기도", "검도", "유도관", "발레학원",
)
WEIGHT_KEEP_TOKENS = (
    "헬스", "피트니스", "휘트니스", "짐", "gym", "fitness", "pt", "피티",
    "크로스핏", "crossfit", "웨이트", "바디", "머슬", "체력단련", "스포츠센터",
)


def normalize_token(text: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "", text.lower())


def is_private_facility(raw_name: str, raw_addr: str = "") -> bool:
    """아파트·오피스텔 커뮤니티, 사내 헬스장, 개인 홈짐 등 비공개 시설 여부."""
    joined = f"{raw_name} {raw_addr}"
    if DONG_HO.search(joined):
        return True
    norm = normalize_token(joined)
    return any(tok in norm for tok in PRIVATE_TOKENS)


def is_non_gym_facility(raw_name: str) -> bool:
    norm = normalize_token(raw_name)
    if not norm:
        return True
    if any(k in norm for k in ("키즈", "어린이", "유아", "베이비")):
        return True
    if any(k in norm for k in NON_WEIGHT_ONLY_TOKENS):
        if not any(w in norm for w in WEIGHT_KEEP_TOKENS):
            return True
    return False


# ---------------------------------------------------------------------------
# EPSG:5174 (Modified Bessel 1841 TM 중부원점) → EPSG:4326 (WGS84) 순수 파이썬 변환
# ---------------------------------------------------------------------------

def epsg5174_to_wgs84(x_east: float, y_north: float) -> tuple[float, float]:
    a_b = 6377397.155
    f_b = 1.0 / 299.1528128
    e2_b = 2 * f_b - f_b * f_b
    ep2_b = e2_b / (1.0 - e2_b)

    lat0 = math.radians(38.0)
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

    sin_lat = math.sin(lat_b)
    cos_lat = math.cos(lat_b)
    n_b = a_b / math.sqrt(1 - e2_b * sin_lat * sin_lat)
    xb = n_b * cos_lat * math.cos(lon_b)
    yb = n_b * cos_lat * math.sin(lon_b)
    zb = n_b * (1 - e2_b) * sin_lat

    tx, ty, tz = -115.80, 474.99, 674.11
    rx = math.radians(1.16 / 3600.0)
    ry = math.radians(-2.31 / 3600.0)
    rz = math.radians(-1.63 / 3600.0)
    s = 1.0 + 6.43e-6

    xw = tx + s * (xb - rz * yb + ry * zb)
    yw = ty + s * (rz * xb + yb - rx * zb)
    zw = tz + s * (-ry * xb + rx * yb + zb)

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
# 상호명 정제 & 자연스러운 영문 로마자 변환(한글 누수 0%)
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

_WORD_MAP = (
    ("짐박스피트니스", " Gymboxx "),
    ("짐박스", " Gymboxx "),
    ("에이블짐", " Able Gym "),
    ("스포애니프로", " SpoAny PRO "),
    ("스포애니", " SpoAny "),
    ("고투피트니스", " GOTO Fitness "),
    ("고투", " GOTO "),
    ("바디채널", " BodyChannel "),
    ("디랙스핏", " DRAX Fit "),
    ("디랙스", " DRAX "),
    ("버핏그라운드", " Butfit Ground "),
    ("애니타임피트니스", " Anytime Fitness "),
    ("애니타임", " Anytime "),
    ("헬스보이짐", " HealthBoy Gym "),
    ("피트니스세븐", " Fitness Seven "),
    ("작심짐", " Zaksim Gym "),
    ("커브스", " Curves "),
    ("휘트니스피플", " Fitness People "),
    ("프리원핏", " FreeOneFit "),
    ("터닝포인트짐", " Turning Point Gym "),
    ("터닝포인트", " Turning Point "),
    ("비식스피트니스", " B6 Fitness "),
    ("비식스", " B6 "),
    ("좋은습관", " Good Habit "),
    ("짐플릭스", " Gymflix "),
    ("404피트니스", " 404 Fitness "),
    ("머슬팩토리24", " Muscle Factory 24 "),
    ("머슬팩토리", " Muscle Factory "),
    ("자마이카휘트니스", " Jamaica Fitness "),
    ("자마이카", " Jamaica "),
    ("스포짐", " SpoGym "),
    ("코오롱스포렉스", " Kolon Sporex "),
    ("코오롱", " Kolon "),
    ("몬스터짐", " Monsterzym "),
    ("렉스짐", " Rex Gym "),
    ("카인드짐", " Kind Gym "),
    ("빅스짐", " Vixx Gym "),
    ("화이트짐", " White Gym "),
    ("옐로우짐", " Yellow Gym "),
    ("다짐", " DaGym "),
    ("마인드휘트니스", " Mind Fitness "),
    ("바디스페이스", " Body Space "),
    ("어반필드", " Urban Field "),
    ("스윗스웻", " Sweet Sweat "),
    ("올림픽기념국민생활관", " Olympic Memorial Sports Center "),
    ("국민체육센터", " National Sports Center "),
    ("구민체육센터", " District Sports Center "),
    ("시민체육센터", " Civic Sports Center "),
    ("군민체육센터", " County Sports Center "),
    ("문화체육센터", " Culture Sports Center "),
    ("종합스포츠센터", " Sports Complex "),
    ("스포츠센터", " Sports Center "),
    ("스포츠센타", " Sports Center "),
    ("종합운동장", " Sports Complex "),
    ("체력단련실", " Fitness Room "),
    ("체력단련장", " Fitness Center "),
    ("크로스핏", " CrossFit "),
    ("하이록스", " Hyrox "),
    ("피트니스클럽", " Fitness Club "),
    ("휘트니스클럽", " Fitness Club "),
    ("피트니스센터", " Fitness Center "),
    ("휘트니스센터", " Fitness Center "),
    ("피트니스", " Fitness "),
    ("휘트니스", " Fitness "),
    ("헬스클럽", " Health Club "),
    ("헬스장", " Gym "),
    ("헬스", " Health "),
    ("피티앤", " PT & "),
    ("피티", " PT "),
    ("스튜디오", " Studio "),
    ("바디", " Body "),
    ("머슬", " Muscle "),
    ("파워", " Power "),
    ("스트렝스", " Strength "),
    ("프라이빗", " Private "),
    ("여성전용", " Women "),
    ("24시", " 24h "),
    ("본점", " Main "),
    ("호점", " Branch "),
    ("역점", " Station "),
)

_ADMIN_MAP = (
    ("서울특별시", "Seoul"),
    ("부산광역시", "Busan"),
    ("대구광역시", "Daegu"),
    ("인천광역시", "Incheon"),
    ("광주광역시", "Gwangju"),
    ("대전광역시", "Daejeon"),
    ("울산광역시", "Ulsan"),
    ("세종특별자치시", "Sejong"),
    ("경기도", "Gyeonggi"),
    ("강원특별자치도", "Gangwon"),
    ("강원도", "Gangwon"),
    ("충청북도", "Chungbuk"),
    ("충북", "Chungbuk"),
    ("충청남도", "Chungnam"),
    ("충남", "Chungnam"),
    ("전북특별자치도", "Jeonbuk"),
    ("전라북도", "Jeonbuk"),
    ("전북", "Jeonbuk"),
    ("전라남도", "Jeonnam"),
    ("전남", "Jeonnam"),
    ("경상북도", "Gyeongbuk"),
    ("경북", "Gyeongbuk"),
    ("경상남도", "Gyeongnam"),
    ("경남", "Gyeongnam"),
    ("제주특별자치도", "Jeju"),
    ("제주도", "Jeju"),
)


def clean_korean_gym_name(raw: str) -> str:
    s = html_lib.unescape(raw or "")
    s = re.sub(r"[\u0000-\u001f\u3000]+", " ", s).strip()
    s = re.sub(r"^(?:\(주\)|주식회사|\(유\)|유한회사|\(사\)|사단법인|\(재\)|재단법인|주-)\s*", "", s)
    s = re.sub(r"\s*(?:\(주\)|주식회사|\(유\)|유한회사)$", "", s)
    s = re.sub(r"^(?:케이디스포츠|케이디헬스케어)\s+(?=스포애니)", "", s)
    if s.startswith("케이디스포츠 ") or s.startswith("케이디헬스케어 "):
        s = re.sub(r"^케이디(?:스포츠|헬스케어)\s+", "스포애니 ", s)
    s = re.sub(r"서울특별시특별시", "서울특별시", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:40].strip()


def clean_korean_district(road_addr: str) -> str:
    a = html_lib.unescape(road_addr or "")
    a = re.sub(r"서울특별시특별시", "서울특별시", a)
    a = re.sub(r"\([^)]*\)", " ", a)
    a = a.split(",")[0]
    a = re.sub(
        r"^(서울|부산|대구|인천|광주|대전|울산)(?:특별시|광역시)",
        r"\1",
        a.strip(),
    )
    a = re.sub(r"^세종특별자치시", "세종", a)
    a = re.sub(r"^경기도", "경기", a)
    a = re.sub(r"^강원(?:특별자치)?도", "강원", a)
    a = re.sub(r"^충청북도", "충북", a)
    a = re.sub(r"^충청남도", "충남", a)
    a = re.sub(r"^전(?:북특별자치|라북)도", "전북", a)
    a = re.sub(r"^전라남도", "전남", a)
    a = re.sub(r"^경상북도", "경북", a)
    a = re.sub(r"^경상남도", "경남", a)
    a = re.sub(r"^제주특별자치도", "제주", a)
    parts = [p for p in a.split() if p]
    if len(parts) >= 3:
        return " ".join(parts[:3])[:40].strip()
    return " ".join(parts)[:40].strip()


def _romanize_syllables(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            ini = idx // 588
            med = (idx % 588) // 28
            fin = idx % 28
            out.append(_RR_INI[ini] + _RR_MED[med] + _RR_FIN[fin])
        elif 0x1100 <= code <= 0x11FF or 0x3130 <= code <= 0x318F or 0xA960 <= code <= 0xA97F or 0xD7B0 <= code <= 0xD7FF:
            continue
        elif ord(ch) < 128:
            out.append(ch)
        else:
            out.append(" ")
    return "".join(out)


def romanize_korean(text: str) -> str:
    """한글 상호명을 자연스러운 영문 표기로 변환한다(한글·비ASCII 누수 0%)."""
    s = text
    for k, v in _ADMIN_MAP:
        s = s.replace(k, f" {v} ")
    for k, v in _WORD_MAP:
        s = s.replace(k, v)
    if s.endswith("점") and len(s) >= 3:
        s = s[:-1]
    raw = _romanize_syllables(s)
    raw = re.sub(r"[^A-Za-z0-9&'().,\-/ ]+", " ", raw)
    cleaned = re.sub(r"\s+", " ", raw).strip(" -.,/")
    if not cleaned:
        return "Korea Fitness Center"
    words = []
    for w in cleaned.split(" "):
        if w.isupper() and len(w) >= 2:
            words.append(w)
        else:
            words.append(w[:1].upper() + w[1:] if w else "")
    return " ".join(words)[:60].strip()


def romanize_district(district_ko: str) -> str:
    parts = [p for p in district_ko.split() if p]
    if not parts:
        return "Korea"
    prov_map = {
        "서울": "Seoul", "부산": "Busan", "대구": "Daegu", "인천": "Incheon",
        "광주": "Gwangju", "대전": "Daejeon", "울산": "Ulsan", "세종": "Sejong",
        "경기": "Gyeonggi", "강원": "Gangwon", "충북": "Chungbuk", "충남": "Chungnam",
        "전북": "Jeonbuk", "전남": "Jeonnam", "경북": "Gyeongbuk", "경남": "Gyeongnam",
        "제주": "Jeju",
    }
    prov = prov_map.get(parts[0], romanize_korean(parts[0]))
    rest_en: list[str] = []
    for token in parts[1:3]:
        suffix = ""
        base = token
        for ko_suf, en_suf in (("구", "-gu"), ("시", "-si"), ("군", "-gun"), ("동", "-dong"), ("읍", "-eup"), ("면", "-myeon"), ("로", "-ro"), ("길", "-gil")):
            if token.endswith(ko_suf) and len(token) > 1:
                base = token[:-1]
                suffix = en_suf
                break
        r_base = _romanize_syllables(base)
        r_base = re.sub(r"[^A-Za-z0-9]+", "", r_base)
        if r_base:
            rest_en.append(r_base[:1].upper() + r_base[1:] + suffix)
    if rest_en:
        return f"{', '.join(reversed(rest_en))}, {prov}"[:60].strip()
    return prov[:60].strip()


def extract_floor_ordinal_aliases(name: str, addr: str) -> tuple[str, str, list[str]]:
    """동일 건물 내 다층 헬스장(B1 vs 3F) 및 1호점/2호점 오병합을 막는 3D 식별 키와 검색 별칭."""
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

    aliases: list[str] = []
    for st in re.findall(r"([가-힣0-9]{2,10}역)", joined):
        if st not in aliases:
            aliases.append(st)
    for dong in re.findall(r"\(([가-힣0-9]{2,8}동)(?:[,)\s])", addr):
        if dong not in aliases:
            aliases.append(dong)
    for extra in (floor, ordinal):
        if extra and extra not in aliases:
            aliases.append(extra)
    return floor, ordinal, aliases[:4]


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


# 상호명에 직접 등장하는 기구 브랜드 키워드(검색 일관성 + 정밀 라인업 매핑).
_NAME_BRAND_TOKENS = (
    (("파나타", "panatta"), "panatta"),
    (("해머스트렝스", "해머", "hammer"), "hammer_strength"),
    (("뉴텍", "newtech"), "newtech"),
    (("디랙스", "drax"), "drax"),
    (("테크노짐", "technogym"), "technogym"),
    (("라이프피트니스", "lifefitness"), "life_fitness"),
    (("매트릭스", "matrix"), "matrix"),
    (("싸이벡스", "사이벡스", "cybex"), "cybex"),
    (("호이스트", "hoist"), "hoist"),
    (("프리코", "precor"), "precor"),
    (("너틸러스", "노틸러스", "nautilus"), "nautilus"),
    (("아스널", "아스날", "arsenal"), "arsenal"),
    (("렉스코", "lexco"), "lexco"),
    (("개선", "kaesun"), "kaesun"),
    (("스트렝스라이프", "strengthlife"), "strength_life"),
    (("프라임", "primefitness"), "prime"),
    (("아틀란티스", "atlantis"), "atlantis"),
    (("짐80", "gym80"), "gym80"),
    (("부티빌더", "bootybuilder"), "booty_builder"),
)

_FRANCHISE_RULES: tuple[tuple[tuple[str, ...], str, list[str], int, str | None], ...] = (
    (("에이블짐", "ablegym"), "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, None),
    (("짐박스", "gymboxx", "gymbox"), "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, None),
    (("스포애니프로", "spoanypro"), "commercial_full", ["hammer_strength", "matrix", "life_fitness", "newtech"], 15, None),
    (("스포애니", "케이디스포츠", "케이디헬스케어", "spoany"), "commercial_full", ["newtech", "life_fitness", "matrix"], 15, None),
    (("고투", "앤드류컴퍼니", "gotofitness"), "commercial_full", ["hoist", "newtech", "drax"], 15, None),
    (("바디채널", "bodychannel"), "commercial_full", ["hammer_strength", "newtech", "drax"], 15, None),
    (("헬스보이짐", "피트니스세븐", "작심짐"), "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, None),
    (("버핏그라운드", "butfit"), "commercial_full", ["hammer_strength", "concept2", "newtech"], 15, None),
    (("디랙스핏", "draxfit"), "commercial_full", ["drax"], 15, None),
    (("애니타임", "에니타임", "anytime"), "commercial_full", ["life_fitness", "hammer_strength", "precor"], 15, None),
    (("터닝포인트",), "commercial_full", ["hammer_strength", "newtech", "life_fitness"], 15, None),
    (("비식스", "bsix"), "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, None),
    (("휘트니스피플", "피트니스피플"), "commercial_full", ["life_fitness", "hammer_strength", "newtech"], 15, None),
    (("프리원핏",), "commercial_full", ["newtech", "drax", "matrix"], 15, None),
    (("머슬팩토리", "몬스터짐"), "commercial_full", ["hammer_strength", "panatta", "arsenal", "newtech"], 15, None),
    (("자마이카", "스포짐", "코오롱스포렉스", "코오롱글로벌"), "commercial_full", ["life_fitness", "technogym", "hammer_strength"], 15, None),
    (("리조트피트니스", "리조트피플", "어반필드"), "commercial_full", ["technogym", "panatta", "hammer_strength"], 15, None),
    (("렉스짐", "카인드짐", "다짐", "짐플릭스", "404피트니스", "빅스짐", "화이트짐", "옐로우짐", "마인드휘트니스"), "commercial_full", ["newtech", "hammer_strength", "drax"], 15, None),
    (("좋은습관", "바디스페이스", "스윗스웻"), "neighborhood_gym", ["newtech", "drax"], 15, "pt_studio"),
    (("커브스", "curves"), "neighborhood_gym", ["matrix", "technogym"], 15, "circuit_women"),
    (("f45", "크로스핏", "하이록스", "crossfit", "hyrox"), "crossfit_box", ["concept2", "strength_life"], 20, None),
)


def infer_profile(
    ko_name: str,
    area_m2: float = 0.0,
    is_public_gov: bool = False,
    force_brands: list[str] | None = None,
) -> tuple[str, list[str], int, str | None]:
    """상호명·실제 인허가 면적(㎡)·공사립 구분으로 최적 프리셋·기구 브랜드·스미스바·세부 티어를 산출한다."""
    norm = normalize_token(ko_name)

    def merge_explicit_brands(base: list[str]) -> list[str]:
        out = list(force_brands or [])
        for toks, b_id in _NAME_BRAND_TOKENS:
            if any(t in norm for t in toks) and b_id not in out:
                out.append(b_id)
        for b in base:
            if b not in out:
                out.append(b)
        return out[:4]

    if is_public_gov or any(
        k in norm
        for k in (
            "구민체육", "국민체육", "시민체육", "군민체육", "문화체육",
            "종합운동장", "올림픽기념", "국민생활관", "청소년수련관",
            "시민생활체육", "실내체육관", "복합커뮤니티",
        )
    ):
        return "public_center", merge_explicit_brands(["kaesun", "drax", "lexco"]), 15, None

    if any(
        k in norm
        for k in (
            "호텔", "신라", "롯데호텔", "조선호텔", "조선팰리스", "하얏트",
            "메리어트", "힐튼", "포시즌", "four", "시그니엘", "파라다이스",
            "반얀트리", "드래곤시티", "몬드리안", "워커힐", "인터불고", "라한호텔", "풀만",
        )
    ):
        tier = "luxury_hotel" if (area_m2 >= 250 or any(k in norm for k in ("신라", "시그니엘", "조선", "롯데호텔", "하얏트", "포시즌", "파라다이스", "반얀트리", "워커힐", "드래곤시티"))) else None
        return "hotel_gym", merge_explicit_brands(["technogym", "life_fitness"]), 10, tier

    for tokens, preset, brands, smith_kg, tier in _FRANCHISE_RULES:
        if any(t in norm for t in tokens):
            return preset, merge_explicit_brands(brands), smith_kg, tier

    is_pt_named = any(k in norm for k in ("pt", "피티", "스튜디오", "프라이빗", "1대1", "퍼스널"))
    if area_m2 >= 400:
        return "commercial_full", merge_explicit_brands(["newtech", "hammer_strength", "drax"]), 15, None
    if (0 < area_m2 < 140) or (is_pt_named and (area_m2 == 0 or area_m2 < 180)):
        return "neighborhood_gym", merge_explicit_brands(["newtech", "drax"]), 15, "pt_studio"
    return "neighborhood_gym", merge_explicit_brands(["newtech", "drax"]), 15, None


# ---------------------------------------------------------------------------
# 전국 16개 시·도 큐레이션 베이스라인 + 전국 주요 시·군·구 공공체육센터 보강
# ---------------------------------------------------------------------------

CURATED_GYMS: list[tuple] = [
    # 1. 서울 (seoul)
    ("seoul_able_yeoksam", "seoul", "에이블짐 역삼점", "Able Gym Yeoksam", "서울 강남구 역삼동", "Gangnam-gu, Seoul", ["역삼역", "테헤란로"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("seoul_able_gangnam", "seoul", "에이블짐 강남역점", "Able Gym Gangnam Station", "서울 강남구 역삼동", "Gangnam-gu, Seoul", ["강남역", "신논현"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("seoul_able_seongsu", "seoul", "에이블짐 성수점", "Able Gym Seongsu", "서울 성동구 성수동", "Seongdong-gu, Seoul", ["성수역", "뚝섬"], "commercial_full", ["hammer_strength", "panatta", "arsenal"], 15, True),
    ("seoul_able_nohyon", "seoul", "에이블짐 논현점", "Able Gym Nonhyeon", "서울 강남구 논현동", "Gangnam-gu, Seoul", ["논현역", "학동"], "commercial_full", ["panatta", "hammer_strength", "newtech"], 15, False),
    ("seoul_gymboxx_sillim", "seoul", "짐박스 신림역점", "Gymboxx Sillim Station", "서울 관악구 신림동", "Gwanak-gu, Seoul", ["신림역", "관악"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("seoul_gymboxx_seoul_univ", "seoul", "짐박스 서울대입구점", "Gymboxx SNU Station", "서울 관악구 봉천동", "Gwanak-gu, Seoul", ["서울대입구역", "샤로수길"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("seoul_gymboxx_hongdae", "seoul", "짐박스 홍대점", "Gymboxx Hongdae", "서울 마포구 동교동", "Mapo-gu, Seoul", ["홍대입구역", "연남"], "commercial_full", ["hammer_strength", "matrix", "life_fitness"], 15, True),
    ("seoul_spoany_yeouido", "seoul", "스포애니 여의도점", "SpoAny Yeouido", "서울 영등포구 여의도동", "Yeongdeungpo-gu, Seoul", ["여의도역", "샛강"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("seoul_spoany_gwanghwamun", "seoul", "스포애니 광화문점", "SpoAny Gwanghwamun", "서울 종로구 신문로", "Jongno-gu, Seoul", ["광화문역", "종각"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("seoul_spoany_jamsil", "seoul", "스포애니 잠실점", "SpoAny Jamsil", "서울 송파구 잠실동", "Songpa-gu, Seoul", ["잠실역", "잠실새내"], "commercial_full", ["newtech", "matrix", "life_fitness"], 15, True),
    ("seoul_spoany_magok", "seoul", "스포애니 마곡역점", "SpoAny Magok", "서울 강서구 마곡동", "Gangseo-gu, Seoul", ["마곡역", "발산"], "commercial_full", ["newtech", "life_fitness", "drax"], 15, True),
    ("seoul_butfit_seolleung", "seoul", "버핏그라운드 선릉점", "Butfit Ground Seolleung", "서울 강남구 대치동", "Gangnam-gu, Seoul", ["선릉역", "삼성"], "commercial_full", ["hammer_strength", "concept2", "newtech"], 15, True),
    ("seoul_butfit_gongdeok", "seoul", "버핏그라운드 공덕점", "Butfit Ground Gongdeok", "서울 마포구 공덕동", "Mapo-gu, Seoul", ["공덕역", "마포"], "commercial_full", ["hammer_strength", "concept2", "life_fitness"], 15, True),
    ("seoul_draxfit_cheongdam", "seoul", "디랙스핏 청담점", "DRAX Fit Cheongdam", "서울 강남구 청담동", "Gangnam-gu, Seoul", ["청담역", "압구정"], "commercial_full", ["drax"], 15, True),
    ("seoul_goto_gasan", "seoul", "고투피트니스 가산디지털점", "GOTO Fitness Gasan Digital", "서울 금천구 가산동", "Geumcheon-gu, Seoul", ["가산디지털단지역", "구로"], "commercial_full", ["hoist", "newtech", "drax"], 15, True),
    ("seoul_bodychannel_nowon", "seoul", "바디채널 노원역점", "BodyChannel Nowon", "서울 노원구 상계동", "Nowon-gu, Seoul", ["노원역", "상계"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("seoul_healthboy_wangsimni", "seoul", "헬스보이짐 왕십리점", "HealthBoy Gym Wangsimni", "서울 성동구 행당동", "Seongdong-gu, Seoul", ["왕십리역", "한양대"], "commercial_full", ["newtech", "panatta", "hammer_strength"], 15, True),
    ("seoul_seocho_public", "seoul", "서초구민체육센터", "Seocho District Sports Center", "서울 서초구 잠원동", "Seocho-gu, Seoul", ["반포", "잠원역"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_olympic_swim_gym", "seoul", "올림픽공원 스포츠센터", "Olympic Park Sports Center", "서울 송파구 방이동", "Songpa-gu, Seoul", ["올림픽공원역", "방이"], "public_center", ["drax", "technogym", "kaesun"], 15, True),
    ("seoul_mapo_public", "seoul", "마포구민체육센터", "Mapo District Sports Center", "서울 마포구 망원동", "Mapo-gu, Seoul", ["망원역", "합정"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_jongno_olympic", "seoul", "종로구 올림픽기념국민생활관", "Jongno Olympic Memorial Sports Center", "서울 종로구 혜화동", "Jongno-gu, Seoul", ["혜화역", "대학로"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_gangnam_public", "seoul", "강남스포츠문화센터", "Gangnam Sports Culture Center", "서울 강남구 밤고개로", "Gangnam-gu, Seoul", ["수서역", "세곡"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_songpa_public", "seoul", "송파구체육문화회관", "Songpa District Sports Center", "서울 송파구 거여동", "Songpa-gu, Seoul", ["거여역", "개롱역"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_yongsan_public", "seoul", "용산구문화체육센터", "Yongsan Culture Sports Center", "서울 용산구 백범로", "Yongsan-gu, Seoul", ["효창공원앞역", "삼각지"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_seongdong_public", "seoul", "성동구민종합체육센터", "Seongdong District Sports Center", "서울 성동구 왕십리로", "Seongdong-gu, Seoul", ["뚝섬역", "서울숲"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("seoul_yeongdeungpo_public", "seoul", "영등포제1스포츠센터", "Yeongdeungpo Sports Center", "서울 영등포구 신풍로", "Yeongdeungpo-gu, Seoul", ["신풍역", "신길"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_dongjak_public", "seoul", "동작구민체육센터", "Dongjak District Sports Center", "서울 동작구 여의대방로", "Dongjak-gu, Seoul", ["보라매공원", "신대방역"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_gwanak_public", "seoul", "관악구민종합체육센터", "Gwanak District Sports Center", "서울 관악구 낙성대로", "Gwanak-gu, Seoul", ["낙성대역", "봉천"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_gangseo_public", "seoul", "강서구민올림픽체육센터", "Gangseo Olympic Sports Center", "서울 강서구 화곡로", "Gangseo-gu, Seoul", ["가양역", "등촌"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_yangcheon_public", "seoul", "양천구민체육센터", "Yangcheon District Sports Center", "서울 양천구 목동동로", "Yangcheon-gu, Seoul", ["목동", "오목교역"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_nowon_public", "seoul", "노원구민체육센터", "Nowon District Sports Center", "서울 노원구 한글비석로", "Nowon-gu, Seoul", ["중계역", "하계역"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_eunpyeong_public", "seoul", "은평구민체육센터", "Eunpyeong District Sports Center", "서울 은평구 진관외동", "Eunpyeong-gu, Seoul", ["구파발역", "연신내"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_gangdong_public", "seoul", "강동구민회관 체육센터", "Gangdong District Sports Center", "서울 강동구 상암로", "Gangdong-gu, Seoul", ["굽은다리역", "천호"], "public_center", ["kaesun", "drax"], 15, True),
    ("seoul_crossfit_hannam", "seoul", "크로스핏 한남", "CrossFit Hannam", "서울 용산구 한남동", "Yongsan-gu, Seoul", ["한남동", "이태원"], "crossfit_box", ["concept2", "strength_life"], 20, True),
    ("seoul_shilla_fitness", "seoul", "서울신라호텔 피트니스", "The Shilla Seoul Fitness", "서울 중구 장충동", "Jung-gu, Seoul", ["동대입구역", "장충"], "hotel_gym", ["technogym", "life_fitness"], 10, True),

    # 2. 부산 (busan)
    ("busan_healthboy_seomyeon", "busan", "헬스보이짐 서면점", "HealthBoy Gym Seomyeon", "부산 부산진구 부전동", "Busanjin-gu, Busan", ["서면역", "전포"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("busan_able_haeundae", "busan", "에이블짐 해운대점", "Able Gym Haeundae", "부산 해운대구 우동", "Haeundae-gu, Busan", ["해운대역", "마린시티"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("busan_gymboxx_pnu", "busan", "짐박스 부산대점", "Gymboxx PNU", "부산 금정구 장전동", "Geumjeong-gu, Busan", ["부산대역", "장전"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("busan_spoany_centum", "busan", "스포애니 센텀시티점", "SpoAny Centum City", "부산 해운대구 우동", "Haeundae-gu, Busan", ["센텀시티역", "벡스코"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("busan_bodychannel_hadan", "busan", "바디채널 하단점", "BodyChannel Hadan", "부산 사하구 하단동", "Saha-gu, Busan", ["하단역", "동아대"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("busan_goto_gwangan", "busan", "고투피트니스 광안리점", "GOTO Fitness Gwangalli", "부산 수영구 광안동", "Suyeong-gu, Busan", ["광안역", "수영"], "commercial_full", ["hoist", "newtech", "drax"], 15, False),
    ("busan_sajik_public", "busan", "부산 사직실내체육관 국민체육센터", "Busan Sajik National Sports Center", "부산 동래구 사직동", "Dongnae-gu, Busan", ["사직역", "동래"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("busan_yeongdo_public", "busan", "영도구 국민체육센터", "Yeongdo National Sports Center", "부산 영도구 동삼동", "Yeongdo-gu, Busan", ["영도", "태종대"], "public_center", ["kaesun", "drax"], 15, True),
    ("busan_signiel_fitness", "busan", "시그니엘 부산 피트니스", "Signiel Busan Fitness", "부산 해운대구 중동", "Haeundae-gu, Busan", ["엘시티", "해운대"], "hotel_gym", ["technogym", "life_fitness"], 10, True),
    ("busan_crossfit_seomyeon", "busan", "크로스핏 서면", "CrossFit Seomyeon", "부산 부산진구 전포동", "Busanjin-gu, Busan", ["전포역", "서면"], "crossfit_box", ["concept2", "strength_life"], 20, False),

    # 3. 대구 (daegu)
    ("daegu_healthboy_dongseongno", "daegu", "헬스보이짐 동성로점", "HealthBoy Gym Dongseong-ro", "대구 중구 동성로", "Jung-gu, Daegu", ["중앙로역", "반월당역"], "commercial_full", ["newtech", "panatta", "hammer_strength"], 15, True),
    ("daegu_able_suseong", "daegu", "에이블짐 수성범어점", "Able Gym Suseong Beomeo", "대구 수성구 범어동", "Suseong-gu, Daegu", ["범어역", "수성구청"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("daegu_gymboxx_knu", "daegu", "짐박스 경북대점", "Gymboxx KNU", "대구 북구 산격동", "Buk-gu, Daegu", ["경북대북문", "산격"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("daegu_bodychannel_sangin", "daegu", "바디채널 상인역점", "BodyChannel Sangin", "대구 달서구 상인동", "Dalseo-gu, Daegu", ["상인역", "월배"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, False),
    ("daegu_duryu_public", "daegu", "대구 두류국민체육센터", "Daegu Duryu National Sports Center", "대구 달서구 두류동", "Dalseo-gu, Daegu", ["두류역", "두류공원"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("daegu_suseong_public", "daegu", "수성국민체육센터", "Suseong National Sports Center", "대구 수성구 범물동", "Suseong-gu, Daegu", ["범물역", "지산"], "public_center", ["kaesun", "drax"], 15, True),
    ("daegu_crossfit_beomeo", "daegu", "크로스핏 수성", "CrossFit Suseong", "대구 수성구 만촌동", "Suseong-gu, Daegu", ["만촌역", "범어"], "crossfit_box", ["concept2", "strength_life"], 20, False),

    # 4. 인천 (incheon)
    ("incheon_bodychannel_bupyeong", "incheon", "바디채널 부평역점", "BodyChannel Bupyeong", "인천 부평구 부평동", "Bupyeong-gu, Incheon", ["부평역", "부평시장"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("incheon_able_songdo", "incheon", "에이블짐 송도점", "Able Gym Songdo", "인천 연수구 송도동", "Yeonsu-gu, Incheon", ["센트럴파크역", "인천대입구"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("incheon_spoany_guwol", "incheon", "스포애니 구월로데오점", "SpoAny Guwol Rodeo", "인천 남동구 구월동", "Namdong-gu, Incheon", ["인천시청역", "예술회관역"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("incheon_gymboxx_cheongna", "incheon", "짐박스 청라점", "Gymboxx Cheongna", "인천 서구 청라동", "Seo-gu, Incheon", ["청라국제도시", "커낼웨이"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("incheon_munhak_public", "incheon", "인천 문학박태환수영장 국민체육센터", "Incheon Munhak Sports Center", "인천 미추홀구 문학동", "Michuhol-gu, Incheon", ["문학경기장역", "미추홀"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("incheon_paradise_fitness", "incheon", "파라다이스시티 피트니스", "Paradise City Incheon Fitness", "인천 중구 운서동", "Jung-gu, Incheon", ["영종도", "인천공항"], "hotel_gym", ["technogym", "life_fitness"], 10, True),

    # 5. 대전 (daejeon)
    ("daejeon_able_dunsan", "daejeon", "에이블짐 둔산점", "Able Gym Dunsan", "대전 서구 둔산동", "Seo-gu, Daejeon", ["시청역", "정부청사역"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("daejeon_gymboxx_gungdong", "daejeon", "짐박스 충남대점", "Gymboxx CNU Yuseong", "대전 유성구 궁동", "Yuseong-gu, Daejeon", ["충남대", "유성온천역"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("daejeon_healthboy_eunhaeng", "daejeon", "헬스보이짐 은행동점", "HealthBoy Gym Eunhaeng", "대전 중구 은행동", "Jung-gu, Daejeon", ["중앙로역", "대전역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("daejeon_hanbat_public", "daejeon", "대전 한밭국민체육센터", "Daejeon Hanbat National Sports Center", "대전 중구 부사동", "Jung-gu, Daejeon", ["한밭종합운동장", "보문산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("daejeon_yuseong_public", "daejeon", "유성구 국민체육센터", "Yuseong National Sports Center", "대전 유성구 신성동", "Yuseong-gu, Daejeon", ["대덕연구단지", "신성"], "public_center", ["kaesun", "drax"], 15, True),

    # 6. 울산 (ulsan)
    ("ulsan_healthboy_samsan", "ulsan", "헬스보이짐 울산삼산점", "HealthBoy Gym Ulsan Samsan", "울산 남구 삼산동", "Nam-gu, Ulsan", ["삼산로", "태화강역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("ulsan_gymboxx_ugeo", "ulsan", "짐박스 울산대점", "Gymboxx University of Ulsan", "울산 남구 무거동", "Nam-gu, Ulsan", ["울산대", "무거동"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("ulsan_munsu_public", "ulsan", "울산 문수실내수영장 국민체육센터", "Ulsan Munsu National Sports Center", "울산 남구 옥동", "Nam-gu, Ulsan", ["문수체육공원", "옥동"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("ulsan_donggu_public", "ulsan", "울산 동구 국민체육센터", "Ulsan Dong-gu National Sports Center", "울산 동구 화정동", "Dong-gu, Ulsan", ["일산해수욕장", "방어진"], "public_center", ["kaesun", "drax"], 15, True),

    # 7. 세종 (sejong)
    ("sejong_able_naseong", "sejong", "에이블짐 세종나성점", "Able Gym Sejong Naseong", "세종 나성동", "Naseong-dong, Sejong", ["정부세종청사", "나성로"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("sejong_healthboy_dodam", "sejong", "헬스보이짐 세종도담점", "HealthBoy Gym Sejong Dodam", "세종 도담동", "Dodam-dong, Sejong", ["도담동", "어진동"], "commercial_full", ["newtech", "hammer_strength", "drax"], 15, True),
    ("sejong_citizen_public", "sejong", "세종시민체육관 체력단련실", "Sejong Civic Gymnasium Fitness", "세종 조치원읍", "Jochiwon-eup, Sejong", ["조치원역", "세종시"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("sejong_boram_public", "sejong", "세종 보람복합커뮤니티 국민체육센터", "Sejong Boram Public Sports Center", "세종 보람동", "Boram-dong, Sejong", ["세종시청", "보람동"], "public_center", ["drax", "kaesun"], 15, True),

    # 8. 경기 (gyeonggi)
    ("gyeonggi_able_pangyo", "gyeonggi", "에이블짐 판교역점", "Able Gym Pangyo Station", "경기 성남시 분당구 백현동", "Bundang-gu, Seongnam, Gyeonggi", ["판교역", "테크노밸리"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("gyeonggi_spoany_seohyeon", "gyeonggi", "스포애니 서현역점", "SpoAny Seohyeon Station", "경기 성남시 분당구 서현동", "Bundang-gu, Seongnam, Gyeonggi", ["서현역", "분당"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("gyeonggi_gymboxx_suwon_ingye", "gyeonggi", "짐박스 수원인계점", "Gymboxx Suwon Ingye", "경기 수원시 팔달구 인계동", "Paldal-gu, Suwon, Gyeonggi", ["수원시청역", "인계동"], "commercial_full", ["hammer_strength", "life_fitness", "matrix"], 15, True),
    ("gyeonggi_able_gwanggyo", "gyeonggi", "에이블짐 광교중앙점", "Able Gym Gwanggyo Central", "경기 수원시 영통구 이의동", "Yeongtong-gu, Suwon, Gyeonggi", ["광교중앙역", "아주대"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("gyeonggi_bodychannel_ilsan", "gyeonggi", "바디채널 일산라페스타점", "BodyChannel Ilsan Lafesta", "경기 고양시 일산동구 장항동", "Ilsandong-gu, Goyang, Gyeonggi", ["정발산역", "일산호수공원"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gyeonggi_spoany_dongtan", "gyeonggi", "스포애니 동탄역점", "SpoAny Dongtan Station", "경기 화성시 오산동", "Hwaseong, Gyeonggi", ["동탄역", "화성"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("gyeonggi_goto_anyang_pyeongchon", "gyeonggi", "고투피트니스 범계평촌점", "GOTO Fitness Beomgye Pyeongchon", "경기 안양시 동안구 호계동", "Dongan-gu, Anyang, Gyeonggi", ["범계역", "평촌역"], "commercial_full", ["hoist", "newtech", "drax"], 15, True),
    ("gyeonggi_bodychannel_bucheon", "gyeonggi", "바디채널 중동점", "BodyChannel Bucheon Jungdong", "경기 부천시 원미구 중동", "Wonmi-gu, Bucheon, Gyeonggi", ["신중동역", "부천시청"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gyeonggi_draxfit_gwacheon", "gyeonggi", "디랙스핏 과천점", "DRAX Fit Gwacheon", "경기 과천시 별양동", "Gwacheon, Gyeonggi", ["정부과천청사역", "과천"], "commercial_full", ["drax"], 15, True),
    ("gyeonggi_healthboy_uijeongbu", "gyeonggi", "헬스보이짐 의정부역점", "HealthBoy Gym Uijeongbu", "경기 의정부시 의정부동", "Uijeongbu, Gyeonggi", ["의정부역", "회룡"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("gyeonggi_tancheon_public", "gyeonggi", "성남 탄천종합운동장 국민체육센터", "Seongnam Tancheon Sports Complex", "경기 성남시 분당구 야탑동", "Bundang-gu, Seongnam, Gyeonggi", ["야탑역", "탄천"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeonggi_goyang_public", "gyeonggi", "고양체육관 국민체육센터", "Goyang Gymnasium Sports Center", "경기 고양시 일산서구 대화동", "Ilsanseo-gu, Goyang, Gyeonggi", ["대화역", "킨텍스"], "public_center", ["kaesun", "drax"], 15, True),
    ("gyeonggi_suwon_public", "gyeonggi", "수원종합운동장 국민체육센터", "Suwon Sports Complex Center", "경기 수원시 장안구 조원동", "Jangan-gu, Suwon, Gyeonggi", ["수원종합운동장", "장안구"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeonggi_yongin_public", "gyeonggi", "용인시민체육공원 체력단련실", "Yongin Civic Sports Park Center", "경기 용인시 처인구 삼가동", "Cheoin-gu, Yongin, Gyeonggi", ["삼가역", "용인시청"], "public_center", ["kaesun", "drax"], 15, True),

    # 9. 강원 (gangwon)
    ("gangwon_chuncheon_public", "gangwon", "춘천 국민체육센터", "Chuncheon National Sports Center", "강원 춘천시 석사동", "Chuncheon, Gangwon", ["남춘천역", "강원대"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gangwon_wonju_musil", "gangwon", "에이블짐 원주무실점", "Able Gym Wonju Musil", "강원 원주시 무실동", "Wonju, Gangwon", ["원주시청", "원주혁신도시"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gangwon_gangneung_public", "gangwon", "강릉 올림픽파크 국민체육센터", "Gangneung Olympic Park Sports Center", "강원 강릉시 포남동", "Gangneung, Gangwon", ["강릉역", "교동"], "public_center", ["kaesun", "drax"], 15, True),
    ("gangwon_sokcho_fitness", "gangwon", "설악 워터피아·속초 국민체육센터", "Sokcho National Sports Center", "강원 속초시 교동", "Sokcho, Gangwon", ["속초", "청초호"], "public_center", ["kaesun", "lexco"], 15, True),

    # 10. 충북 (chungbuk)
    ("chungbuk_healthboy_cheongju", "chungbuk", "헬스보이짐 청주성안길점", "HealthBoy Gym Cheongju Seongan-gil", "충북 청주시 상당구 북문로", "Sangdang-gu, Cheongju, Chungbuk", ["성안길", "청주시청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("chungbuk_gymboxx_cbnu", "chungbuk", "짐박스 충북대점", "Gymboxx CBNU", "충북 청주시 서원구 사창동", "Seowon-gu, Cheongju, Chungbuk", ["충북대", "사창사거리"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("chungbuk_cheongju_public", "chungbuk", "청주 올림픽기념 국민생활관", "Cheongju Olympic Memorial Sports Center", "충북 청주시 서원구 사직동", "Seowon-gu, Cheongju, Chungbuk", ["청주종합운동장", "사직동"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("chungbuk_chungju_public", "chungbuk", "충주 호암국민체육센터", "Chungju Hoam National Sports Center", "충북 충주시 호암동", "Chungju, Chungbuk", ["호암지", "충주역"], "public_center", ["kaesun", "drax"], 15, True),

    # 11. 충남 (chungnam)
    ("chungnam_able_cheonan_buldang", "chungnam", "에이블짐 천안신불당점", "Able Gym Cheonan Sinbuldang", "충남 천안시 서북구 불당동", "Seobuk-gu, Cheonan, Chungnam", ["천안아산역", "불당동"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("chungnam_bodychannel_cheonan", "chungnam", "바디채널 천안두정점", "BodyChannel Cheonan Dujeong", "충남 천안시 서북구 두정동", "Seobuk-gu, Cheonan, Chungnam", ["두정역", "신부동"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("chungnam_cheonan_public", "chungnam", "천안 종합운동장 국민체육센터", "Cheonan Sports Complex Center", "충남 천안시 서북구 백석동", "Seobuk-gu, Cheonan, Chungnam", ["백석동", "천안시청"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("chungnam_asan_public", "chungnam", "아산 이순신종합운동장 체력단련실", "Asan Yi Sun-sin Sports Complex", "충남 아산시 풍기동", "Asan, Chungnam", ["온양온천역", "배방"], "public_center", ["kaesun", "drax"], 15, True),

    # 12. 전북 (jeonbuk)
    ("jeonbuk_healthboy_jeonju", "jeonbuk", "헬스보이짐 전주신시가지점", "HealthBoy Gym Jeonju New Town", "전북 전주시 완산구 효자동", "Wansan-gu, Jeonju, Jeonbuk", ["전주신시가지", "전북도청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jeonbuk_gymboxx_jbnu", "jeonbuk", "짐박스 전북대점", "Gymboxx JBNU", "전북 전주시 덕진구 덕진동", "Deokjin-gu, Jeonju, Jeonbuk", ["전북대", "덕진광장"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("jeonbuk_jeonju_public", "jeonbuk", "전주 화산체육관 국민체육센터", "Jeonju Hwasan National Sports Center", "전북 전주시 완산구 중화산동", "Wansan-gu, Jeonju, Jeonbuk", ["중화산동", "완산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jeonbuk_iksan_public", "jeonbuk", "익산 국민생활관 체력단련실", "Iksan National Sports Center", "전북 익산시 남중동", "Iksan, Jeonbuk", ["익산역", "원광대"], "public_center", ["kaesun", "drax"], 15, True),

    # 13. 전남·광주 (jeonnamGwangju)
    ("jngj_healthboy_sangmu", "jeonnamGwangju", "헬스보이짐 광주상무점", "HealthBoy Gym Gwangju Sangmu", "광주 서구 치평동", "Seo-gu, Gwangju", ["상무지구", "운천역"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jngj_able_suwan", "jeonnamGwangju", "에이블짐 광주수완점", "Able Gym Gwangju Suwan", "광주 광산구 수완동", "Gwangsan-gu, Gwangju", ["수완지구", "첨단지구"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("jngj_gwangju_yeomju_public", "jeonnamGwangju", "광주 염주종합체육관 국민체육센터", "Gwangju Yeomju National Sports Center", "광주 서구 금호동", "Seo-gu, Gwangju", ["월드컵경기장", "금호지구"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jngj_suncheon_public", "jeonnamGwangju", "순천 팔마국민체육센터", "Suncheon Palma National Sports Center", "전남 순천시 연향동", "Suncheon, Jeonnam", ["순천역", "조례동"], "public_center", ["kaesun", "drax"], 15, True),
    ("jngj_yeosu_jinnam_public", "jeonnamGwangju", "여수 진남체육관 국민체육센터", "Yeosu Jinnam National Sports Center", "전남 여수시 오림동", "Yeosu, Jeonnam", ["여수엑스포", "여서동"], "public_center", ["kaesun", "lexco"], 15, True),
    ("jngj_mokpo_hadang", "jeonnamGwangju", "바디채널 목포하당점", "BodyChannel Mokpo Hadang", "전남 목포시 상동", "Mokpo, Jeonnam", ["평화광장", "하당"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),

    # 14. 경북 (gyeongbuk)
    ("gyeongbuk_healthboy_pohang", "gyeongbuk", "헬스보이짐 포항이동점", "HealthBoy Gym Pohang Idong", "경북 포항시 남구 이동", "Nam-gu, Pohang, Gyeongbuk", ["포항시청", "영일대"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("gyeongbuk_able_gumi", "gyeongbuk", "에이블짐 구미인동점", "Able Gym Gumi Indong", "경북 구미시 황상동", "Gumi, Gyeongbuk", ["인동", "구미역"], "commercial_full", ["hammer_strength", "newtech", "drax"], 15, True),
    ("gyeongbuk_gyeongsan_ynu", "gyeongbuk", "짐박스 영남대점", "Gymboxx Yeungnam Univ.", "경북 경산시 대동", "Gyeongsan, Gyeongbuk", ["영남대역", "경산"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("gyeongbuk_pohang_public", "gyeongbuk", "포항 시민체육관 국민체육센터", "Pohang Civic Sports Center", "경북 포항시 남구 대도동", "Nam-gu, Pohang, Gyeongbuk", ["포항종합운동장", "남구"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeongbuk_andong_public", "gyeongbuk", "안동 시민운동장 국민체육센터", "Andong National Sports Center", "경북 안동시 정하동", "Andong, Gyeongbuk", ["안동역", "옥동"], "public_center", ["kaesun", "drax"], 15, True),

    # 15. 경남 (gyeongnam)
    ("gyeongnam_healthboy_changwon", "gyeongnam", "헬스보이짐 창원상남점", "HealthBoy Gym Changwon Sangnam", "경남 창원시 성산구 상남동", "Seongsan-gu, Changwon, Gyeongnam", ["상남시장", "창원시청"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("gyeongnam_able_gimhae", "gyeongnam", "에이블짐 김해내외점", "Able Gym Gimhae Naeoe", "경남 김해시 내동", "Gimhae, Gyeongnam", ["수로왕릉역", "내외동"], "commercial_full", ["hammer_strength", "panatta", "newtech"], 15, True),
    ("gyeongnam_spoany_yangsan", "gyeongnam", "스포애니 양산중부점", "SpoAny Yangsan Central", "경남 양산시 중부동", "Yangsan, Gyeongnam", ["양산역", "물금"], "commercial_full", ["newtech", "life_fitness", "matrix"], 15, True),
    ("gyeongnam_changwon_public", "gyeongnam", "창원 시민생활체육관", "Changwon Civic Sports Center", "경남 창원시 성산구 중앙동", "Seongsan-gu, Changwon, Gyeongnam", ["성산구", "마산"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("gyeongnam_jinju_public", "gyeongnam", "진주 실내체육관 국민체육센터", "Jinju National Sports Center", "경남 진주시 초전동", "Jinju, Gyeongnam", ["진주혁신도시", "경상국립대"], "public_center", ["kaesun", "drax"], 15, True),

    # 16. 제주 (jeju)
    ("jeju_healthboy_nohyeong", "jeju", "헬스보이짐 제주노형점", "HealthBoy Gym Jeju Nohyeong", "제주 제주시 노형동", "Jeju-si, Jeju", ["신제주", "연동"], "commercial_full", ["newtech", "hammer_strength", "panatta"], 15, True),
    ("jeju_gymboxx_ido", "jeju", "짐박스 제주시청점", "Gymboxx Jeju City Hall", "제주 제주시 이도이동", "Jeju-si, Jeju", ["제주시청", "이도동"], "commercial_full", ["hammer_strength", "life_fitness", "newtech"], 15, True),
    ("jeju_sarabong_public", "jeju", "제주 사라봉다목적체육관 국민체육센터", "Jeju Sarabong National Sports Center", "제주 제주시 건입동", "Jeju-si, Jeju", ["제주항", "사라봉"], "public_center", ["kaesun", "drax", "lexco"], 15, True),
    ("jeju_seogwipo_public", "jeju", "서귀포 국민체육센터", "Seogwipo National Sports Center", "제주 서귀포시 강창학로", "Seogwipo-si, Jeju", ["중문", "서귀포월드컵경기장"], "public_center", ["kaesun", "drax"], 15, True),
    ("jeju_shilla_fitness", "jeju", "제주신라호텔 피트니스", "The Shilla Jeju Fitness", "제주 서귀포시 색달동", "Seogwipo-si, Jeju", ["중문관광단지", "색달"], "hotel_gym", ["technogym", "life_fitness"], 10, True),
]


def _load_existing_supporter_credits() -> dict[str, tuple[str, str]]:
    """기존 샤드와 앱 시드에 각인된 서포터·패트런 공헌 정보를 보존한다."""
    credits: dict[str, tuple[str, str]] = {}
    sources = list(GYMS_DIR.glob("kr-*.json"))
    if APP_SEED.exists():
        sources.append(APP_SEED)
    for path in sources:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for g in data.get("gyms", []):
                gid = g.get("id")
                c = g.get("contributor")
                t = g.get("contributorTier")
                if gid and c and t in ("patron", "supporter"):
                    credits[gid] = (str(c), str(t))
        except Exception:
            continue
    return credits


def _stable_id(region: str, en_name: str, dkey: str, id_seen: set[str]) -> str:
    reg_short = "jngj" if region == "jeonnamGwangju" else region.lower()
    slug_base = re.sub(r"[^a-z0-9]+", "_", en_name.lower()).strip("_")[:34] or "gym"
    gid = f"kr_{reg_short}_{slug_base}"
    if gid in id_seen:
        h = hashlib.sha1(dkey.encode("utf-8")).hexdigest()[:6]
        gid = f"kr_{reg_short}_{slug_base[:27]}_{h}"
        seq = 2
        while gid in id_seen:
            gid = f"kr_{reg_short}_{slug_base[:25]}_{h}{seq}"
            seq += 1
    id_seen.add(gid)
    return gid


def _parse_spoany_html(path: Path) -> list[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="ignore")
    out: list[dict] = []
    for m in re.finditer(
        r"<li[^>]*data-branchidx=\"(\d+)\"[^>]*data-lat=\"([^\"]*)\"[^>]*data-lng=\"([^\"]*)\"[^>]*>(.*?)</li>",
        text,
        re.S,
    ):
        lat_s, lng_s, body = m.group(2), m.group(3), m.group(4)
        st_m = re.search(r"<div class=\"store\">\s*([^<]+)", body)
        ad_m = re.search(r"<div class=\"addr\">\s*([^<]+)", body)
        if not st_m or not ad_m:
            continue
        branch = re.sub(r"\s+", " ", st_m.group(1)).strip()
        addr = re.sub(r"\s+", " ", ad_m.group(1)).strip()
        is_pro = "icon_pro" in body.lower()
        ko_name = f"스포애니 {branch}" if not branch.startswith("스포애니") else branch
        out.append({
            "ko": ko_name,
            "addr": addr,
            "lat": float(lat_s) if lat_s else None,
            "lon": float(lng_s) if lng_s else None,
            "brands": ["hammer_strength", "matrix", "life_fitness", "newtech"] if is_pro else ["newtech", "life_fitness", "matrix"],
            "is_franchise_official": True,
        })
    return out


def _parse_ablegym_html(path: Path) -> list[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="ignore")
    out: list[dict] = []
    for block in text.split('class="ablegym-card"')[1:]:
        nm_m = re.search(r"<strong[^>]*>\s*(에이블짐[^<]+?)\s*</strong>", block)
        ad_m = re.search(r"location_on\s*</span>\s*([^<]+)", block)
        if not nm_m or not ad_m:
            continue
        ko_name = re.sub(r"\s+", " ", nm_m.group(1)).strip()
        addr = re.sub(r"서울특별시특별시", "서울특별시", re.sub(r"\s+", " ", ad_m.group(1)).strip())
        out.append({
            "ko": ko_name,
            "addr": addr,
            "lat": None,
            "lon": None,
            "brands": ["hammer_strength", "panatta", "newtech"],
            "is_franchise_official": True,
        })
    return out


def _read_csv_rows(source_path: Path):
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


def _write_compact_shard(path: Path, header: dict, gyms: list[dict]) -> None:
    lines = ["{"]
    for k, v in header.items():
        lines.append(f'  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},')
    lines.append('  "gyms": [')
    for idx, g in enumerate(gyms):
        comma = "," if idx + 1 < len(gyms) else ""
        lines.append(f"    {json.dumps(g, ensure_ascii=False, separators=(',', ':'))}{comma}")
    lines.append("  ]")
    lines.append("}\n")
    path.write_text("\n".join(lines), encoding="utf-8")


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
        errs.append(f"{gid}: 비공개 주거·사내·홈짐 시설은 공용 디렉터리에 포함할 수 없음 ({ko} / {d_ko})")

    if entry.get("preset") not in PUBLIC_PRESETS:
        errs.append(f"{gid}: 허용되지 않은 공용 preset {entry.get('preset')}")

    tier = entry.get("tier")
    if tier is not None and tier not in VALID_TIERS:
        errs.append(f"{gid}: 허용되지 않은 tier {tier}")

    brands = entry.get("brands", [])
    if not isinstance(brands, list) or not all(b in known_brands for b in brands):
        errs.append(f"{gid}: 등록되지 않은 브랜드 포함 {brands}")

    smith = entry.get("smithBarKg")
    if not isinstance(smith, (int, float)) or not (0 <= smith <= 40):
        errs.append(f"{gid}: 비정상 smithBarKg {smith}")
    return errs


def cmd_build(raw_dir: Path | None = None) -> int:
    credits = _load_existing_supporter_credits()
    known_brands = valid_brand_ids()
    by_region: dict[str, list[dict]] = {r: [] for r in REGIONS}
    id_seen: set[str] = set()
    dedup_seen: set[str] = set()
    curated_seed_ids: set[str] = set()

    def register_dedup(region: str, ko_name: str, addr_or_dist: str) -> None:
        fl, ord_k, _ = extract_floor_ordinal_aliases(ko_name, addr_or_dist)
        core = re.sub(r"점$", "", normalize_token(ko_name))
        dedup_seen.add(f"{region}|{core}|{fl}|{ord_k}")
        dedup_seen.add(f"{region}|{core}||")

    # 1. 큐레이션 베이스라인 적재(ID 100% 보존 + 기존 서포터 크레딧 복원)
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
        gid = f"kr_{slug}"
        id_seen.add(gid)
        register_dedup(region, ko_name, district_ko)
        entry: dict = {
            "id": gid,
            "region": region,
            "name": en_name,
            "ko": ko_name,
            "district": district_en,
            "districtKo": district_ko,
            "preset": preset,
            "brands": list(brands),
            "smithBarKg": smith_kg,
        }
        if aliases:
            entry["aliases"] = list(aliases)
        if preset == "hotel_gym":
            entry["tier"] = "luxury_hotel"
        if gid in credits:
            entry["contributor"], entry["contributorTier"] = credits[gid]
        by_region[region].append(entry)
        if is_seed or gid in credits:
            curated_seed_ids.add(gid)

    # 2. 공식 프랜차이즈 지점 HTML(spoany.html, ablegym.html) 병합
    franchise_official_ids: set[str] = set()
    if raw_dir and raw_dir.exists():
        official_rows = _parse_spoany_html(raw_dir / "spoany.html") + _parse_ablegym_html(raw_dir / "ablegym.html")
        for row in official_rows:
            ko_name = clean_korean_gym_name(row["ko"])
            addr = row["addr"]
            region = detect_region(addr)
            if not ko_name or not region:
                continue
            if is_private_facility(ko_name, addr):
                continue
            district_ko = clean_korean_district(addr)
            en_name = romanize_korean(ko_name)
            en_dist = romanize_district(district_ko)
            if is_private_facility(en_name, en_dist):
                continue
            fl, ord_k, aliases = extract_floor_ordinal_aliases(ko_name, addr)
            core = re.sub(r"점$", "", normalize_token(ko_name))
            if f"{region}|{core}|{fl}|{ord_k}" in dedup_seen or f"{region}|{core}||" in dedup_seen:
                continue
            dedup_seen.add(f"{region}|{core}|{fl}|{ord_k}")
            dedup_seen.add(f"{region}|{core}||")

            preset, brands, smith_kg, tier = infer_profile(ko_name, area_m2=500.0, force_brands=row["brands"])
            gid = _stable_id(region, en_name, f"{region}|{ko_name}|{district_ko}", id_seen)
            entry = {
                "id": gid,
                "region": region,
                "name": en_name,
                "ko": ko_name,
                "district": en_dist,
                "districtKo": district_ko,
                "preset": preset,
                "brands": [b for b in brands if b in known_brands],
                "smithBarKg": smith_kg,
            }
            if aliases:
                entry["aliases"] = aliases
            if tier:
                entry["tier"] = tier
            if row.get("lat") and row.get("lon"):
                entry["lat"] = round(float(row["lat"]), 5)
                entry["lon"] = round(float(row["lon"]), 5)
            if gid in credits:
                entry["contributor"], entry["contributorTier"] = credits[gid]
            by_region[region].append(entry)
            franchise_official_ids.add(gid)

        # 3. 행정안전부 LOCALDATA 전국 생활_체력단련장업 + 생활_종합체육시설업 병합
        for csv_name in ("comprehensive_sports_facilities.csv", "fitness_centers.csv"):
            csv_path = raw_dir / csv_name
            if not csv_path.exists():
                continue
            reader = _read_csv_rows(csv_path)
            for row in reader:
                st_code = (row.get("영업상태구분코드") or row.get("영업상태코드") or "").strip()
                st_name = (row.get("영업상태명") or "").strip()
                dt_name = (row.get("상세영업상태명") or "").strip()
                if st_code and st_code not in ("01", "1"):
                    continue
                if "영업" not in st_name or any(c in f"{st_name} {dt_name}" for c in ("폐업", "취소", "말소", "휴업", "정지", "폐쇄", "전출")):
                    continue

                raw_ko = (row.get("사업장명") or row.get("상호명") or row.get("시설명") or "").strip()
                raw_addr = (
                    row.get("도로명전체주소")
                    or row.get("도로명주소")
                    or row.get("소재지도로명주소")
                    or row.get("지번주소")
                    or row.get("소재지전체주소")
                    or ""
                ).strip()
                jibun_addr = (row.get("지번주소") or row.get("소재지전체주소") or "").strip()
                if not raw_ko or not raw_addr:
                    continue

                ko_name = clean_korean_gym_name(raw_ko)
                if len(ko_name) < 2 or is_non_gym_facility(ko_name):
                    continue
                if is_private_facility(raw_ko, f"{raw_addr} {jibun_addr}") or is_private_facility(ko_name, raw_addr):
                    continue

                region = detect_region(raw_addr) or detect_region(jibun_addr)
                if region is None:
                    continue

                district_ko = clean_korean_district(raw_addr)
                if not district_ko or is_private_facility(ko_name, district_ko):
                    continue

                en_name = romanize_korean(ko_name)
                en_dist = romanize_district(district_ko)
                if not en_name or HANGUL.search(en_name) or not en_dist or HANGUL.search(en_dist):
                    continue
                if is_private_facility(en_name, en_dist):
                    continue

                fl, ord_k, aliases = extract_floor_ordinal_aliases(ko_name, f"{raw_addr} {jibun_addr}")
                core = re.sub(r"점$", "", normalize_token(ko_name))
                dkey = f"{region}|{core}|{fl}|{ord_k}"
                if dkey in dedup_seen or f"{region}|{core}||" in dedup_seen:
                    continue
                dedup_seen.add(dkey)

                area_m2 = 0.0
                for area_col in ("소재지면적", "건축물연면적"):
                    raw_a = (row.get(area_col) or "").strip()
                    if raw_a:
                        try:
                            val = float(raw_a)
                            if 15.0 <= val <= 50000.0:
                                area_m2 = val
                                break
                        except ValueError:
                            pass

                is_pub = (row.get("공사립구분명") or "").strip() == "공립"
                preset, brands, smith_kg, tier = infer_profile(ko_name, area_m2=area_m2, is_public_gov=is_pub)

                lat_lon: tuple[float, float] | None = None
                x_str = (row.get("좌표정보(x)") or row.get("좌표정보(X)") or "").strip()
                y_str = (row.get("좌표정보(y)") or row.get("좌표정보(Y)") or "").strip()
                if x_str and y_str:
                    try:
                        lat, lon = epsg5174_to_wgs84(float(x_str), float(y_str))
                        if 32.9 <= lat <= 38.9 and 124.0 <= lon <= 132.0:
                            lat_lon = (round(lat, 5), round(lon, 5))
                    except ValueError:
                        pass

                gid = _stable_id(region, en_name, f"{dkey}|{district_ko}", id_seen)
                entry = {
                    "id": gid,
                    "region": region,
                    "name": en_name,
                    "ko": ko_name,
                    "district": en_dist,
                    "districtKo": district_ko,
                    "preset": preset,
                    "brands": [b for b in brands if b in known_brands],
                    "smithBarKg": smith_kg,
                }
                if aliases:
                    entry["aliases"] = aliases
                if tier:
                    entry["tier"] = tier
                if area_m2 >= 20:
                    entry["areaM2"] = int(round(area_m2))
                if lat_lon is not None:
                    entry["lat"] = lat_lon[0]
                    entry["lon"] = lat_lon[1]
                if gid in credits:
                    entry["contributor"], entry["contributorTier"] = credits[gid]
                by_region[region].append(entry)

    # 4. 전 항목 스키마·무누수·비공개 차단 검증
    seen_check: set[str] = set()
    errs: list[str] = []
    for region in REGIONS:
        items = by_region[region]
        if not items:
            errs.append(f"{region}: 지점이 0개임")
        for item in items:
            errs.extend(validate_entry(item, seen_check, known_brands))
    if errs:
        for e in errs[:40]:
            print(e, file=sys.stderr)
        print(f"총 검증 오류: {len(errs)}건", file=sys.stderr)
        return 1

    # 5. 앱 오프라인 번들 시드(약 1,800개 우선 거점: 큐레이션 + 서포터 + 주요 체인/공공/호텔 + 시·군·구별 대형 헬스장) 선별
    seeds: list[dict] = []
    seed_ids: set[str] = set()

    def add_seed(g: dict) -> None:
        if g["id"] not in seed_ids:
            seed_ids.add(g["id"])
            seeds.append(g)

    for region in REGIONS:
        for g in by_region[region]:
            if (
                g["id"] in curated_seed_ids
                or g["id"] in franchise_official_ids
                or g.get("contributorTier") in ("patron", "supporter")
                or g["preset"] in ("public_center", "hotel_gym")
            ):
                add_seed(g)

    # 주요 프랜차이즈 지점 및 전국 시·군·구별 상위 대형 상업 헬스장 균형 배분(총 ~1,800개 한도)
    major_chain_tokens = (
        "에이블짐", "짐박스", "스포애니", "고투", "바디채널", "헬스보이짐",
        "버핏그라운드", "디랙스핏", "터닝포인트", "휘트니스피플", "자마이카", "스포짐",
    )
    for region in REGIONS:
        for g in by_region[region]:
            if len(seeds) >= 1850:
                break
            norm_ko = normalize_token(g["ko"])
            if any(tok in norm_ko for tok in major_chain_tokens):
                add_seed(g)

    # 남은 시드 슬롯은 전국 모든 시·군·구에서 가장 면적(areaM2)이 큰 대표 상업 헬스장 순으로 고르게 채운다.
    by_sigungu: dict[str, list[dict]] = defaultdict(list)
    for region in REGIONS:
        for g in by_region[region]:
            if g["id"] in seed_ids:
                continue
            parts = g["districtKo"].split()
            sg_key = " ".join(parts[:2]) if len(parts) >= 2 else g["districtKo"]
            by_sigungu[sg_key].append(g)
    for sg_key in sorted(by_sigungu.keys()):
        by_sigungu[sg_key].sort(key=lambda x: -(x.get("areaM2") or 0))
    round_idx = 0
    while len(seeds) < 1850:
        added_in_round = 0
        for sg_key in sorted(by_sigungu.keys()):
            bucket = by_sigungu[sg_key]
            if round_idx < len(bucket):
                add_seed(bucket[round_idx])
                added_in_round += 1
                if len(seeds) >= 1850:
                    break
        if added_in_round == 0:
            break
        round_idx += 1

    # 6. 16개 시·도 샤드(revision 2) 및 앱 오프라인 시드(revision 1, 원격 rev 2 ETag 업그레이드 호환) 기록
    GYMS_DIR.mkdir(parents=True, exist_ok=True)
    index_regions: dict[str, dict] = {}
    total = 0
    shard_rev = 2
    for region in REGIONS:
        items = by_region[region]
        total += len(items)
        fname = f"kr-{region}.json"
        _write_compact_shard(
            GYMS_DIR / fname,
            {"schema": 1, "revision": shard_rev, "region": region},
            items,
        )
        index_regions[region] = {
            "file": fname,
            "count": len(items),
            "revision": shard_rev,
        }

    index_payload = {
        "schema": 1,
        "revision": shard_rev,
        "total": total,
        "regions": index_regions,
    }
    (GYMS_DIR / "index.json").write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    APP_SEED.parent.mkdir(parents=True, exist_ok=True)
    _write_compact_shard(
        APP_SEED,
        {"schema": 1, "revision": 1},
        seeds,
    )
    print(
        f"생성 완료: 16개 시·도 샤드 총 {total}개 지점 ({GYMS_DIR}), "
        f"앱 오프라인 시드 {len(seeds)}개 지점 ({APP_SEED})"
    )
    return 0


def cmd_check() -> int:
    errs: list[str] = []

    lat, lon = epsg5174_to_wgs84(198038.0, 451524.0)
    if not (37.55 <= lat <= 37.58 and 126.96 <= lon <= 126.99):
        errs.append(f"EPSG:5174 → WGS84 투영 변환 오차 초과: ({lat}, {lon})")

    for sample in ("래미안 퍼스티지 커뮤니티", "반포자이 입주민 헬스장", "103동 1204호 홈짐", "판교 사내피트니스"):
        if not is_private_facility(sample):
            errs.append(f"비공개 시설 차단 누락: {sample}")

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

    seed_count = 0
    if not APP_SEED.exists():
        errs.append(f"앱 오프라인 시드 없음: {APP_SEED}")
    else:
        seed = json.loads(APP_SEED.read_text(encoding="utf-8"))
        seed_gyms = seed.get("gyms", [])
        seed_count = len(seed_gyms)
        seed_seen: set[str] = set()
        seed_regions: set[str] = set()
        for g in seed_gyms:
            seed_regions.add(g.get("region", ""))
            errs.extend(validate_entry(g, seed_seen, known_brands))
        missing_seed_regions = set(REGIONS) - seed_regions
        if missing_seed_regions:
            errs.append(f"앱 오프라인 시드에 빠진 시·도: {sorted(missing_seed_regions)}")

    if errs:
        for e in errs[:40]:
            print(e, file=sys.stderr)
        return 1

    print(
        f"검사 통과: 16개 시·도 샤드 총 {total}개 지점, "
        f"앱 시드 {seed_count}개 지점(16개 시·도 완비), 한글 누수 0건, 비공개 시설 0건, EPSG:5174 변환 정상 ({lat}, {lon})"
    )
    return 0


def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else "check"
    if cmd == "build":
        raw_dir = None
        if "--raw-dir" in args:
            idx = args.index("--raw-dir")
            if idx + 1 < len(args):
                raw_dir = Path(args[idx + 1])
        return cmd_build(raw_dir=raw_dir)
    if cmd == "check":
        return cmd_check()
    print("사용법: python3 tools/gyms_etl.py [build [--raw-dir <dir>]|check]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
울진군 실시간 유가(오피넷) + 울진사랑카드 가맹점(한국조폐공사 통합 가맹점 API)
+ 울진군청 공식 '연매출 30억 초과 가맹점' PDF 자동 열람(텍스트 추출 + OCR 폴백)
자동 동기화 스크립트 -> stations.json 생성

우선순위 (높은 순):
  1. overrides.json (사용자 수동 오버라이드)
  2. 울진군청 공식 '연매출 30억 초과 가맹점' PDF (캐시백 불가 강제 적용)
  3. 한국조폐공사 통합 가맹점 DB (komsco_merchants.json / 실시간 API)
"""

import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests
from pyproj import CRS, Transformer

KST = timezone(timedelta(hours=9))
ULJIN_AREA_CODE = "47930"  # 경상북도 울진군 법정동코드 앞 5자리

ULJIN_CARD_INFO_URL = "https://www.uljin.go.kr/index.uljin?menuCd=DOM_000000106001008000"
DEFAULT_OVER3B_PDF_URL = (
    "https://www.uljin.go.kr/upload_data/board_data/BBS_0000130/179245450751837.pdf"
)

# 일반 지역명/업종명/표 헤더 등 오매칭 방지용 제외어
GENERIC_MERCHANT_STOPWORDS = {
    "울진", "울진군", "울진읍", "평해", "평해읍", "북면", "근남", "근남면",
    "매화", "매화면", "기성", "기성면", "온정", "온정면", "죽변", "죽변면",
    "후포", "후포면", "금강송", "금강송면", "읍내리", "월변", "연지리",
    "노음리", "부구리", "후정리", "금음리", "덕신리",
    "기존", "신규", "연번", "가맹점명", "가맹점", "주소", "비고", "안내",
    "울진사랑카드", "사랑카드", "캐시백", "결제만가능", "지급불가", "초과",
    "농협", "축협", "수협", "조합", "농업협동조합", "수산업협동조합",
    "주식회사", "유한회사", "영농조합법인", "농업회사법인", "의료법인",
    "식자재마트", "하나로마트", "마트", "유통", "카페", "호텔", "온천",
    "의료원", "장례식장", "렌트카", "식품", "축산", "수산", "주류", "지점", "지소",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

ULJIN_GRID_POINTS = [
    ("북면 나곡/부구", 37.1011, 129.3753),
    ("북면 고목/죽변", 37.0694, 129.3944),
    ("죽변 봉평/울진읍 북부", 37.0280, 129.4030),
    ("울진읍 중심/근남", 36.9850, 129.4080),
    ("매화면/기성면 북부", 36.9050, 129.3950),
    ("기성면/평해읍", 36.7900, 129.4450),
    ("평해읍/후포면", 36.7050, 129.4480),
    ("온정면/백암", 36.7300, 129.3400),
]

BRAND_MAP = {
    "SKE": "SK에너지",
    "GSC": "GS칼텍스",
    "HDO": "HD현대",
    "SOL": "S-OIL",
    "RTE": "자영알뜰",
    "RTX": "고속도로알뜰",
    "NHO": "NH-OIL",
    "ETC": "자가상표",
    "E1G": "E1",
    "SKG": "SK가스",
}

CRS_WGS84 = CRS.from_epsg(4326)
CRS_KATEC = CRS.from_proj4(
    "+proj=tmerc +lat_0=38 +lon_0=128 +k=0.9999 +x_0=400000 +y_0=600000 "
    "+ellps=bessel +units=m +no_defs "
    "+towgs84=-115.80,474.99,674.11,1.16,-2.31,-1.63,6.43"
)
TO_KATEC = Transformer.from_crs(CRS_WGS84, CRS_KATEC, always_xy=True)
TO_WGS84 = Transformer.from_crs(CRS_KATEC, CRS_WGS84, always_xy=True)


def normalize_phone(tel: Optional[str]) -> str:
    if not tel:
        return ""
    return re.sub(r"[^0-9]", "", str(tel))


def normalize_name(name: Optional[str]) -> str:
    if not name:
        return ""
    s = re.sub(r"\(주\)|㈜|주식회사|유한회사|주유소|충전소|셀프|self|Self", "", str(name))
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", s).lower()


def normalize_compact(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", str(text)).lower()


def extract_road_address_key(addr: Optional[str]) -> str:
    """
    주소에서 '도로명 + 건물번호' 핵심 키 추출 (예: '울진읍 울진북로 684' -> '울진북로684').
    도로명이 없으면 '읍/면/리 + 지번' 추출 (예: '기성면 290-1' -> '기성면290-1').
    """
    if not addr:
        return ""
    s = re.sub(r"\s+", " ", str(addr)).strip()
    m = re.search(r"([가-힣0-9]+(?:대로|로|길)\s*\d+(?:-\d+)?)", s)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    m2 = re.search(r"([가-힣]+(?:읍|면|리)\s*\d+(?:-\d+)?)", s)
    if m2:
        return re.sub(r"\s+", "", m2.group(1))
    return ""


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ============================================================================
# 1. 오피넷 실시간 유가 수집
# ============================================================================
def opinet_get(url: str, params: Dict[str, Any], api_key: str, retries: int = 3) -> Dict[str, Any]:
    req_params = {**params, "out": "json", "code": api_key, "certkey": api_key}
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, params=req_params, headers=BROWSER_HEADERS, timeout=20)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_exc  # type: ignore


def fetch_opinet_uljin_stations(api_key: str) -> Dict[str, Dict[str, Any]]:
    stations: Dict[str, Dict[str, Any]] = {}

    for label, lat, lng in ULJIN_GRID_POINTS:
        kx, ky = TO_KATEC.transform(lng, lat)
        for prodcd, fuel_key in [("B027", "gasoline"), ("D047", "diesel")]:
            try:
                data = opinet_get(
                    "https://www.opinet.co.kr/api/aroundAll.do",
                    {"x": round(kx, 2), "y": round(ky, 2), "radius": 5000, "sort": 1, "prodcd": prodcd},
                    api_key,
                )
                oil_list = data.get("RESULT", {}).get("OIL", [])
                for item in oil_list:
                    uid = item.get("UNI_ID")
                    if not uid:
                        continue
                    gx = float(item.get("GIS_X_COOR", 0) or 0)
                    gy = float(item.get("GIS_Y_COOR", 0) or 0)
                    w_lng, w_lat = TO_WGS84.transform(gx, gy) if (gx and gy) else (lng, lat)
                    if uid not in stations:
                        stations[uid] = {
                            "id": uid,
                            "name": item.get("OS_NM", "").strip(),
                            "brand": BRAND_MAP.get(item.get("POLL_DIV_CD", ""), item.get("POLL_DIV_CD", "기타")),
                            "lat": round(w_lat, 5),
                            "lng": round(w_lng, 5),
                            "gasoline": 0,
                            "diesel": 0,
                            "address": "",
                            "tel": "",
                            "tags": [],
                        }
                    price = int(float(item.get("PRICE", 0) or 0))
                    if price > 0:
                        stations[uid][fuel_key] = price
            except Exception as exc:
                print(f"[WARN] Opinet aroundAll 실패 ({label}, {prodcd}): {exc}")
            time.sleep(0.15)

    uljin_only: Dict[str, Dict[str, Any]] = {}
    for uid, st in stations.items():
        try:
            detail = opinet_get(
                "https://www.opinet.co.kr/api/detailById.do",
                {"id": uid},
                api_key,
            )
            oil_arr = detail.get("RESULT", {}).get("OIL", [])
            if oil_arr:
                d = oil_arr[0]
                addr = (d.get("NEW_ADR") or d.get("VAN_ADR") or "").strip()
                if "울진" not in addr:
                    continue
                st["address"] = addr
                st["tel"] = (d.get("TEL") or "").strip()
                tags = []
                if d.get("SELF_YN") == "Y":
                    tags.append("셀프")
                if d.get("CAR_WASH_YN") == "Y":
                    tags.append("세차")
                if d.get("CVS_YN") == "Y":
                    tags.append("편의점")
                if not tags:
                    tags.append("일반")
                st["tags"] = tags
                for p in d.get("OIL_PRICE", []):
                    if p.get("PRODCD") == "B027" and p.get("PRICE"):
                        st["gasoline"] = int(float(p["PRICE"]))
                    elif p.get("PRODCD") == "D047" and p.get("PRICE"):
                        st["diesel"] = int(float(p["PRICE"]))
                uljin_only[uid] = st
        except Exception as exc:
            print(f"[WARN] Opinet detailById 실패 ({uid}): {exc}")
        time.sleep(0.12)

    print(f"[INFO] 오피넷 울진군 주유소 수집 완료: {len(uljin_only)}곳")
    return uljin_only


# ============================================================================
# 2. 한국조폐공사 울진사랑카드 가맹점 수집 (실시간 API + 로컬 캐시)
# ============================================================================
def parse_gas_merchants(all_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    gas_merchants: List[Dict[str, Any]] = []
    for row in all_rows:
        if str(row.get("bzmn_stts") or "") == "03":
            continue
        if str(row.get("frcs_reg_se") or "") == "03":
            continue

        name = str(row.get("frcs_nm") or "").strip()
        ksic_cd = str(row.get("ksic_cd") or "").strip()
        ksic_nm = str(row.get("ksic_cd_nm") or "").strip()

        is_gas = (
            ksic_cd.startswith("477")
            or any(k in name or k in ksic_nm for k in ("주유소", "충전소", "주유", "석유", "오일"))
        )
        if not is_gas:
            continue

        over_3b = str(row.get("sale_base_excs_frcs_yn") or "").upper() == "Y"
        try:
            m_lat = float(row.get("lat") or 0)
            m_lng = float(row.get("lot") or 0)
        except ValueError:
            m_lat, m_lng = 0.0, 0.0

        gas_merchants.append({
            "name": name,
            "tel": normalize_phone(row.get("frcs_rprs_telno")),
            "addr": str(row.get("frcs_addr") or "").strip(),
            "lat": m_lat,
            "lng": m_lng,
            "over3b": over_3b,
            "crtr_ymd": str(row.get("crtr_ymd") or ""),
        })
    return gas_merchants


def fetch_komsco_uljin_gas_merchants(api_key: str) -> Tuple[List[Dict[str, Any]], bool, str]:
    url = os.environ.get("KOMSCO_API_URL", "").strip() or (
        "https://apis.data.go.kr/B190001/localFranchisesV3/franchiseV3"
    )
    all_rows: List[Dict[str, Any]] = []
    geo_blocked = False

    for page in range(1, 15):
        params = {
            "serviceKey": api_key,
            "page": page,
            "perPage": 1000,
            "cond[usage_rgn_cd::EQ]": ULJIN_AREA_CODE,
            "type": "JSON",
        }
        try:
            r = requests.get(url, params=params, headers=BROWSER_HEADERS, timeout=20)
            r.encoding = "utf-8"
            if "접근이 불가능한 페이지" in r.text:
                geo_blocked = True
                break
            if r.status_code != 200:
                print(f"[WARN] 조폐공사 HTTP {r.status_code} (page={page})")
                break
            parsed = r.json()
            rows = parsed.get("data", [])
            if not rows:
                break
            all_rows.extend(rows)
            print(f"[INFO] 조폐공사 페이지 {page}: {len(rows)}건 (누적 {len(all_rows)}/{parsed.get('matchCount', '?')})")
            if len(rows) < 1000:
                break
        except Exception as exc:
            print(f"[WARN] 조폐공사 페이지 {page} 예외: {exc}")
            break
        time.sleep(0.15)

    if all_rows:
        gas_merchants = parse_gas_merchants(all_rows)
        Path("komsco_merchants.json").write_text(
            json.dumps(gas_merchants, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"[INFO] 조폐공사 울진군 주유소 가맹점 {len(gas_merchants)}곳 추출 완료")
        return gas_merchants, True, "live"

    if geo_blocked:
        print("[WARN] 조폐공사 서버가 해외 IP 접속을 차단했습니다. 로컬 캐시(komsco_merchants.json)를 확인합니다.")

    cache_path = Path("komsco_merchants.json")
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, list) and len(cached) > 0:
                print(f"[INFO] 로컬 캐시 komsco_merchants.json 사용 ({len(cached)}곳)")
                return cached, True, "cache"
        except Exception as exc:
            print(f"[WARN] komsco_merchants.json 읽기 실패: {exc}")

    return [], False, "none"


def find_matched_merchant(station: Dict[str, Any], merchants: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    st_tel = normalize_phone(station.get("tel"))
    st_name = normalize_name(station.get("name"))
    st_lat, st_lng = station["lat"], station["lng"]

    for m in merchants:
        if st_tel and m.get("tel") and st_tel == m["tel"]:
            return m
        if m.get("lat") and m.get("lng") and haversine_m(st_lat, st_lng, m["lat"], m["lng"]) <= 150:
            return m
        m_name = normalize_name(m.get("name"))
        if st_name and m_name and (st_name in m_name or m_name in st_name):
            return m
    return None


# ============================================================================
# 3. 울진군청 '연매출 30억 초과 가맹점' PDF 자동 추적 + 텍스트/OCR 파싱
# ============================================================================
def discover_latest_over3b_pdf_url() -> List[str]:
    """
    울진군청 '울진사랑카드란?' 안내 페이지에서
    '연매출 30억 초과 가맹점 현황 바로가기' 최신 PDF 링크를 자동 탐색.
    """
    candidates: List[str] = []
    env_url = os.environ.get("ULJIN_OVER3B_PDF_URL", "").strip()
    if env_url:
        candidates.append(env_url)

    try:
        r = requests.get(ULJIN_CARD_INFO_URL, headers=BROWSER_HEADERS, timeout=15)
        r.encoding = r.apparent_encoding or "utf-8"
        if r.status_code == 200 and r.text:
            for m in re.finditer(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', r.text, re.I | re.S):
                href, inner = m.group(1).strip(), re.sub(r"<[^>]+>", "", m.group(2))
                if "30억" in inner or ("BBS_0000130" in href and href.lower().endswith(".pdf")):
                    full_url = urljoin("https://www.uljin.go.kr/", href)
                    if full_url not in candidates:
                        candidates.append(full_url)
            for m in re.finditer(r'https?://[^\s"\'<>]+BBS_0000130/[^\s"\'<>]+\.pdf', r.text, re.I):
                u = m.group(0)
                if u not in candidates:
                    candidates.append(u)
            for m in re.finditer(r'/upload_data/board_data/BBS_0000130/[^\s"\'<>]+\.pdf', r.text, re.I):
                u = urljoin("https://www.uljin.go.kr/", m.group(0))
                if u not in candidates:
                    candidates.append(u)
    except Exception as exc:
        print(f"[WARN] 울진군청 안내 페이지 조회 실패 (기본 PDF 주소 사용): {exc}")

    if DEFAULT_OVER3B_PDF_URL not in candidates:
        candidates.append(DEFAULT_OVER3B_PDF_URL)
    return candidates


def download_over3b_pdf() -> Tuple[Optional[bytes], str, str]:
    urls = discover_latest_over3b_pdf_url()
    for url in urls:
        try:
            r = requests.get(url, headers=BROWSER_HEADERS, timeout=25)
            if r.status_code == 200 and r.content[:5] == b"%PDF-":
                print(f"[INFO] 울진군청 30억 초과 PDF 다운로드 성공: {url} ({len(r.content):,} bytes)")
                return r.content, "live_pdf", url
            print(f"[WARN] PDF 응답 아님 ({url}): HTTP {r.status_code}, {len(r.content)} bytes")
        except Exception as exc:
            print(f"[WARN] PDF 다운로드 실패 ({url}): {exc}")

    local_pdf = Path("over3b_uljin.pdf")
    if local_pdf.exists():
        data = local_pdf.read_bytes()
        if data[:5] == b"%PDF-":
            print(f"[INFO] 로컬 저장소 PDF 사용: {local_pdf} ({len(data):,} bytes)")
            return data, "local_pdf", str(local_pdf)

    return None, "none", ""


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> Tuple[str, str]:
    """
    1단계: pypdf 텍스트 추출 시도
    2단계: 한글/주유소 키워드 부족 시 pdftoppm(300 DPI) + tesseract(kor+eng) 무료 OCR 자동 폴백
    """
    pypdf_text = ""
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages = [(page.extract_text() or "") for page in reader.pages]
        pypdf_text = "\n".join(pages).strip()
    except Exception as exc:
        print(f"[WARN] pypdf 텍스트 추출 예외: {exc}")

    korean_chars = len(re.findall(r"[가-힣]", pypdf_text))
    has_gas_word = any(k in pypdf_text for k in ("주유소", "충전소"))
    if korean_chars >= 80 and has_gas_word:
        print(f"[INFO] PDF 텍스트 직접 추출 성공 (한글 {korean_chars}자)")
        return pypdf_text, "pypdf"

    pdftoppm = shutil.which("pdftoppm")
    tesseract = shutil.which("tesseract")
    if not pdftoppm or not tesseract:
        print("[WARN] OCR 도구(pdftoppm/tesseract)가 없어 pypdf 추출 결과만 사용합니다.")
        return pypdf_text, "pypdf_partial"

    ocr_chunks: List[str] = []
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = Path(tmpdir) / "over3b.pdf"
            pdf_path.write_bytes(pdf_bytes)
            img_prefix = Path(tmpdir) / "page"

            subprocess.run(
                [pdftoppm, "-png", "-r", "300", str(pdf_path), str(img_prefix)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=60,
            )
            png_files = sorted(Path(tmpdir).glob("page-*.png"))
            print(f"[INFO] 이미지/스캔 PDF 감지 -> 고해상도(300DPI) OCR 실행 ({len(png_files)}페이지)")
            for img in png_files:
                res = subprocess.run(
                    [tesseract, str(img), "stdout", "-l", "kor+eng", "--psm", "6"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                ocr_chunks.append(res.stdout)
    except Exception as exc:
        print(f"[WARN] OCR 실행 실패: {exc}")
        return pypdf_text, "pypdf_fallback"

    ocr_text = "\n".join(ocr_chunks).strip()
    combined = (pypdf_text + "\n" + ocr_text).strip() if pypdf_text else ocr_text
    print(f"[INFO] PDF OCR 추출 완료 (한글 {len(re.findall(r'[가-힣]', combined))}자)")
    return combined, "ocr"


def parse_over3b_pdf_clues(raw_text: str) -> Dict[str, Any]:
    """
    PDF 텍스트(또는 OCR 텍스트)에서
      1) 도로명/지번 주소 키 목록 (예: '울진북로331', '울진중앙로33', '기성면290-1')
      2) 주유소/충전소 명칭 후보 목록
      3) '주유소' 글자가 빠진 법인/상호 후보 목록 (예: '(주)에스에스' -> '에스에스')
    을 추출.
    """
    text = re.sub(r"[\t\r]+", " ", raw_text or "")

    # 1) 도로명 + 건물번호 / 읍면 + 지번 추출
    road_keys = set()
    for m in re.finditer(r"([가-힣0-9]+(?:대로|로|길)\s*\d+(?:-\d+)?)", text):
        key = re.sub(r"\s+", "", m.group(1))
        if len(key) >= 4:
            road_keys.add(key)
    for m in re.finditer(r"((?:울진읍|평해읍|북면|근남면|매화면|기성면|온정면|죽변면|후포면|금강송면)\s*\d+(?:-\d+)?)", text):
        road_keys.add(re.sub(r"\s+", "", m.group(1)))

    # 2) 주유소/충전소 명칭 후보 + 3) 일반 법인/가맹점명 후보 추출
    gas_names = set()
    all_merchants = set()

    for line in re.split(r"[\n\|]+", text):
        cleaned = re.sub(r"^\s*\d{1,3}[\.\)\s]+", "", line).strip()
        if not cleaned:
            continue

        # (주)OOO / 주식회사 OOO 형태 우선 추출 (예: '(주)에스에스')
        for m in re.finditer(r"(?:\(주\)|㈜|주식회사)\s*([가-힣a-zA-Z0-9]{2,20})", cleaned):
            corp = m.group(0).strip()
            stem = normalize_name(corp)
            if len(stem) >= 3 and stem not in GENERIC_MERCHANT_STOPWORDS:
                all_merchants.add(corp)

        # 주소(울진읍/북면/평해읍 등) 앞부분을 가맹점명으로 분리
        before_addr = re.split(
            r"\s+(?:울진읍|평해읍|북면|근남면|매화면|기성면|온정면|죽변면|후포면|금강송면)\b",
            cleaned,
            maxsplit=1,
        )[0].strip()
        before_addr = re.sub(r"\s+(?:기존|신규)$", "", before_addr).strip()
        if before_addr:
            stem = normalize_name(before_addr)
            if 3 <= len(stem) <= 20 and stem not in GENERIC_MERCHANT_STOPWORDS:
                all_merchants.add(before_addr)

        if any(k in cleaned for k in ("주유소", "충전소")):
            for part in re.split(r"[,;/]", cleaned):
                p = part.strip()
                if any(k in p for k in ("주유소", "충전소")):
                    gas_names.add(p)
            for m in re.finditer(r"[가-힣a-zA-Z0-9\-\(\)]{2,25}(?:충전주유소|주유소|충전소)", cleaned):
                gas_names.add(m.group(0).strip())

    return {
        "roadKeys": sorted(road_keys),
        "gasNames": sorted(gas_names),
        "allMerchants": sorted(all_merchants),
    }


def is_matched_in_over3b_pdf(station: Dict[str, Any], pdf_clues: Dict[str, Any]) -> Optional[str]:
    """
    오피넷 주유소가 울진군청 30억 초과 PDF 명단에 포함되는지 확인.
    매칭되면 매칭 사유 문자열 반환, 아니면 None.
    """
    if not pdf_clues:
        return None

    road_keys = set(pdf_clues.get("roadKeys", []))
    gas_names = pdf_clues.get("gasNames", [])
    all_merchants = pdf_clues.get("allMerchants", [])

    # 1) 도로명/지번 주소 핵심 키 완전 일치 (OCR 오타에 가장 강함)
    st_road_key = extract_road_address_key(station.get("address"))
    if st_road_key and st_road_key in road_keys:
        return f"주소 일치({st_road_key})"

    st_name_raw = str(station.get("name") or "").strip()
    st_stem = normalize_name(st_name_raw)
    st_compact = normalize_compact(st_name_raw)

    if len(st_stem) < 2:
        return None

    # 2) 주유소/충전소 명칭 비교
    for raw_pdf_name in gas_names:
        pdf_compact = normalize_compact(raw_pdf_name)
        pdf_stem = normalize_name(raw_pdf_name)
        if not pdf_stem or len(pdf_stem) < 2:
            continue
        if st_stem == pdf_stem or (st_compact and st_compact == pdf_compact):
            return f"명칭 일치({raw_pdf_name})"
        if len(st_stem) >= 3 and len(pdf_stem) >= 3:
            if st_stem in pdf_stem or pdf_stem in st_stem:
                return f"명칭 부분일치({raw_pdf_name})"

    # 3) PDF에 '주유소' 단어 없이 법인/상호명만 적힌 경우 (예: PDF '(주)에스에스' <-> 오피넷 '(주)에스에스 월변주유소')
    if len(st_stem) >= 3:
        for raw_merchant in all_merchants:
            m_stem = normalize_name(raw_merchant)
            if len(m_stem) < 3 or m_stem in GENERIC_MERCHANT_STOPWORDS:
                continue
            if m_stem == st_stem or (len(m_stem) >= 3 and m_stem in st_stem):
                return f"법인/상호 일치({raw_merchant})"

    return None


def load_over3b_pdf_clues() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    cache_path = Path("over3b_pdf_cache.json")
    pdf_bytes, src_type, src_ref = download_over3b_pdf()

    if pdf_bytes:
        raw_text, method = extract_text_from_pdf_bytes(pdf_bytes)
        clues = parse_over3b_pdf_clues(raw_text)
        if clues["roadKeys"] or clues["gasNames"] or clues["allMerchants"]:
            meta = {
                "synced": True,
                "source": src_type,
                "url": src_ref,
                "method": method,
                "roadKeyCount": len(clues["roadKeys"]),
                "gasNameCount": len(clues["gasNames"]),
                "merchantCount": len(clues["allMerchants"]),
                "updatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
            }
            cache_path.write_text(
                json.dumps({"meta": meta, "clues": clues}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(
                f"[INFO] 30억 초과 PDF 파싱 완료 ({method}): "
                f"주소키 {len(clues['roadKeys'])}개, 주유소 후보 {len(clues['gasNames'])}개, "
                f"법인/상호 후보 {len(clues['allMerchants'])}개"
            )
            return clues, meta
        print("[WARN] PDF에서 유효한 텍스트를 추출하지 못했습니다. 캐시를 확인합니다.")

    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            clues = cached.get("clues", {})
            meta = cached.get("meta", {})
            meta["source"] = "cache"
            print(
                f"[INFO] 기존 캐시 over3b_pdf_cache.json 사용 "
                f"(주소키 {len(clues.get('roadKeys', []))}개, 법인/상호 {len(clues.get('allMerchants', []))}개)"
            )
            return clues, meta
        except Exception as exc:
            print(f"[WARN] over3b_pdf_cache.json 읽기 실패: {exc}")

    return {}, {"synced": False, "source": "none", "url": "", "method": "none"}


def load_overrides() -> Dict[str, Dict[str, Any]]:
    path = Path("overrides.json")
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> None:
    opinet_key = os.environ.get("OPINET_API_KEY", "").strip()
    data_go_key = os.environ.get("DATA_GO_KR_KEY", "").strip()

    if not opinet_key:
        print("[ERROR] OPINET_API_KEY 환경변수가 설정되지 않았습니다.")
        sys.exit(1)

    stations_map = fetch_opinet_uljin_stations(opinet_key)
    if not stations_map:
        print("[ERROR] 오피넷에서 울진군 주유소를 가져오지 못했습니다.")
        sys.exit(1)

    merchants, komsco_ok, komsco_src = ([], False, "none")
    if data_go_key:
        merchants, komsco_ok, komsco_src = fetch_komsco_uljin_gas_merchants(data_go_key)

    pdf_clues, pdf_meta = load_over3b_pdf_clues()
    overrides = load_overrides()
    final_list: List[Dict[str, Any]] = []
    pdf_matched_names: List[str] = []

    for uid, st in sorted(stations_map.items(), key=lambda x: x[1]["gasoline"] or 99999):
        if st["gasoline"] == 0 and st["diesel"] == 0:
            continue
        if st["gasoline"] == 0:
            st["gasoline"] = st["diesel"]
        if st["diesel"] == 0:
            st["diesel"] = st["gasoline"]

        # 1) 기본: 한국조폐공사 가맹점 DB 판정
        if komsco_ok:
            matched = find_matched_merchant(st, merchants)
            src_label = "조폐공사 실시간" if komsco_src == "live" else "조폐공사 가맹점 DB"
            if matched and not matched.get("over3b"):
                card_status = "eligible"
                note = f"{src_label} 가맹 확인 (30억 이하)"
            elif matched and matched.get("over3b"):
                card_status = "over3b"
                note = f"{src_label} 매출기준 초과(30억 초과)"
            else:
                card_status = "over3b"
                note = f"{src_label} 미등재/해지 (30억 초과 추정)"
        else:
            card_status = "unverified"
            note = "가맹점 API 미연동 (현장 확인 필요)"

        # 2) 울진군청 공식 '30억 초과 가맹점' PDF 최우선 반영
        pdf_match_reason = is_matched_in_over3b_pdf(st, pdf_clues)
        if pdf_match_reason:
            card_status = "over3b"
            note = f"울진군청 30억 초과 공식 PDF 등재 ({pdf_match_reason})"
            pdf_matched_names.append(st["name"])
            print(f"[INFO]   └ PDF 매칭: {st['name']} -> {pdf_match_reason}")

        # 3) 사용자 수동 오버라이드 (overrides.json)
        if uid in overrides:
            ov = overrides[uid]
            if "cardStatus" in ov:
                card_status = ov["cardStatus"]
            if "note" in ov:
                note = ov["note"]

        final_list.append({
            "id": uid,
            "name": st["name"],
            "brand": st["brand"],
            "address": st["address"],
            "tel": st["tel"],
            "lat": st["lat"],
            "lng": st["lng"],
            "gasoline": st["gasoline"],
            "diesel": st["diesel"],
            "tags": st["tags"],
            "cardStatus": card_status,
            "note": note,
        })

    if pdf_matched_names:
        print(f"[INFO] 울진군청 30억 초과 PDF 매칭 주유소 ({len(pdf_matched_names)}곳): {', '.join(pdf_matched_names)}")

    pdf_meta["matchedCount"] = len(pdf_matched_names)
    pdf_meta["matchedStations"] = pdf_matched_names

    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    output = {
        "updatedAt": now_str,
        "region": "경상북도 울진군",
        "areaCode": ULJIN_AREA_CODE,
        "komscoSynced": komsco_ok,
        "komscoSource": komsco_src,
        "over3bPdf": pdf_meta,
        "stationCount": len(final_list),
        "eligibleCount": sum(1 for s in final_list if s["cardStatus"] == "eligible"),
        "stations": final_list,
    }

    Path("stations.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[SUCCESS] stations.json 생성 완료 ({len(final_list)}곳, 가맹점 {output['eligibleCount']}곳, {now_str})")


if __name__ == "__main__":
    main()
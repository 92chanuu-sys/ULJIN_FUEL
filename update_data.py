#!/usr/bin/env python3
"""
울진군 실시간 유가(오피넷) + 울진사랑카드 가맹점(한국조폐공사 통합 가맹점 API)
자동 동기화 스크립트 -> stations.json 생성

수정사항:
  - 한국조폐공사 B190001 API 실제 파라미터 규격 반영:
    page, perPage, cond[usage_rgn_cd::EQ]=47930, type=JSON
  - snake_case / camelCase / 한글 응답 필드명 모두 자동 인식
  - Actions 로그에 조폐공사 API 응답 상태 및 필드 키 출력
"""

import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from pyproj import CRS, Transformer

KST = timezone(timedelta(hours=9))
ULJIN_AREA_CODE = "47930"  # 경상북도 울진군 법정동코드 앞 5자리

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
    s = re.sub(r"\(주\)|주식회사|주유소|충전소|셀프|self|Self", "", str(name))
    return re.sub(r"[^0-9a-zA-Z가-힣]", "", s).lower()


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def pick_field(row: Dict[str, Any], candidates: List[str], default: Any = "") -> Any:
    for k in candidates:
        if k in row and row[k] not in (None, ""):
            return row[k]
    # 대소문자·언더바 무시 폴백
    norm_map = {re.sub(r"[^a-z0-9가-힣]", "", str(k).lower()): v for k, v in row.items()}
    for k in candidates:
        nk = re.sub(r"[^a-z0-9가-힣]", "", k.lower())
        if nk in norm_map and norm_map[nk] not in (None, ""):
            return norm_map[nk]
    return default


def opinet_get(url: str, params: Dict[str, Any], api_key: str) -> Dict[str, Any]:
    req_params = {**params, "out": "json", "code": api_key, "certkey": api_key}
    resp = requests.get(url, params=req_params, timeout=15)
    resp.raise_for_status()
    return resp.json()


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


def extract_items_from_komsco(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("data", "items", "list", "content"):
        val = payload.get(key)
        if isinstance(val, list):
            return val
    resp = payload.get("response") or payload.get("body")
    if isinstance(resp, dict):
        body = resp.get("body", resp)
        items = body.get("items")
        if isinstance(items, list):
            return items
        if isinstance(items, dict) and isinstance(items.get("item"), list):
            return items["item"]
    return []


def fetch_komsco_uljin_gas_merchants(api_key: str) -> Tuple[List[Dict[str, Any]], bool]:
    """
    공공데이터포털 '한국조폐공사_통합_가맹점기본정보' API에서
    울진군(47930)의 활성 주유소/충전소 가맹점 목록을 수집합니다.
    """
    custom_url = os.environ.get("KOMSCO_API_URL", "").strip()
    candidate_urls = [custom_url] if custom_url else [
        "https://apis.data.go.kr/B190001/localFranchisesV3/franchiseV3",
        "https://apis.data.go.kr/B190001/cardFranchisesV4/cardV4",
    ]
    # 한국조폐공사 B190001 실제 표준 파라미터(usage_rgn_cd + type=JSON) 우선 시도
    param_variants = [
        {
            "serviceKey": api_key,
            "page": 1,
            "perPage": 1000,
            "cond[usage_rgn_cd::EQ]": ULJIN_AREA_CODE,
            "type": "JSON",
        },
        {
            "serviceKey": api_key,
            "page": 1,
            "perPage": 1000,
            "cond[usage_rgn_cd::EQ]": ULJIN_AREA_CODE,
            "returnType": "JSON",
        },
        {
            "serviceKey": api_key,
            "page": 1,
            "perPage": 1000,
            "cond[use_rgn_cd::EQ]": ULJIN_AREA_CODE,
            "type": "JSON",
        },
        {
            "serviceKey": api_key,
            "pageNo": 1,
            "numOfRows": 1000,
            "usageRgnCd": ULJIN_AREA_CODE,
            "type": "json",
        },
    ]

    active_url = None
    active_variant = None
    all_rows: List[Dict[str, Any]] = []

    for url in candidate_urls:
        if not url:
            continue
        for idx, variant in enumerate(param_variants, 1):
            try:
                r = requests.get(url, params=variant, timeout=20)
                preview = r.text[:220].replace("\n", " ")
                print(f"[DEBUG] 조폐공사 시도 {url} (패턴 {idx}) -> HTTP {r.status_code} | {preview}")
                if r.status_code != 200:
                    continue
                parsed = r.json()
                rows = extract_items_from_komsco(parsed)
                if rows:
                    active_url = url
                    active_variant = variant
                    all_rows.extend(rows)
                    print(f"[INFO] 조폐공사 API 연결 성공! 1페이지 {len(rows)}건 | 샘플 키: {list(rows[0].keys())}")
                    break
            except Exception as exc:
                print(f"[DEBUG] 조폐공사 시도 예외 ({url}, 패턴 {idx}): {exc}")
        if active_url:
            break

    if not active_url or not active_variant:
        print("[WARN] 조폐공사 API에서 울진군 데이터를 가져오지 못했습니다. 위 [DEBUG] 로그를 확인해 주세요.")
        return [], False

    # 추가 페이지 수집 (울진군 전체 가맹점 최대 15,000건까지)
    page_key = "page" if "page" in active_variant else "pageNo"
    for page in range(2, 16):
        try:
            p = {**active_variant, page_key: page}
            r = requests.get(active_url, params=p, timeout=20)
            if r.status_code != 200:
                break
            rows = extract_items_from_komsco(r.json())
            if not rows:
                break
            all_rows.extend(rows)
            if len(rows) < 1000:
                break
        except Exception as exc:
            print(f"[WARN] 조폐공사 페이지 {page} 수집 중단: {exc}")
            break
        time.sleep(0.15)

    print(f"[INFO] 조폐공사 울진군 전체 가맹점 수신: {len(all_rows)}건")

    # 주유소/충전소 업종 & 정상 영업 가맹점 필터링
    gas_merchants: List[Dict[str, Any]] = []
    for row in all_rows:
        name = str(pick_field(row, ["frcs_nm", "mrhst_nm", "mrhstNm", "frcsNm", "가맹점명"]))
        induty = str(pick_field(row, ["ksic_nm", "ksicNm", "induty_nm", "표준산업분류코드명", "업종명"]))
        ksic_cd = str(pick_field(row, ["ksic_cd", "ksicCd", "표준산업분류코드"]))
        status = str(pick_field(row, ["bzm_stts_cd", "biz_stts_cd", "bizSttsCd", "bzm_stts_nm", "사업자상태코드", "사업자상태코드명"], "01"))

        if "폐업" in status or status == "03":
            continue

        # 47711(차량용 주유소 운영업), 47712(차량용 가스 충전업) 또는 상호/업종 키워드
        is_gas = (
            ksic_cd.startswith("4771")
            or any(k in name or k in induty for k in ("주유소", "충전소", "주유", "연료", "석유", "오일"))
        )
        if not is_gas:
            continue

        lat_raw = pick_field(row, ["lat", "frcs_lat", "위도"], 0)
        lng_raw = pick_field(row, ["lot", "lon", "lng", "frcs_lot", "경도"], 0)
        try:
            m_lat = float(lat_raw or 0)
            m_lng = float(lng_raw or 0)
        except ValueError:
            m_lat, m_lng = 0.0, 0.0

        gas_merchants.append({
            "name": name,
            "tel": normalize_phone(pick_field(row, ["frcs_rprs_telno", "mrhst_telno", "mrhstTelno", "telno", "가맹점대표전화번호"])),
            "addr": str(pick_field(row, ["frcs_addr", "mrhst_addr", "mrhstAddr", "가맹점주소"])),
            "lat": m_lat,
            "lng": m_lng,
        })

    print(f"[INFO] 조폐공사 울진군 주유소 가맹점 필터링 결과: {len(gas_merchants)}곳")
    for gm in gas_merchants[:10]:
        print(f"  - 가맹점 확인: {gm['name']} | tel={gm['tel']} | ({gm['lat']}, {gm['lng']})")
    return gas_merchants, True


def is_matched_merchant(station: Dict[str, Any], merchants: List[Dict[str, Any]]) -> bool:
    st_tel = normalize_phone(station.get("tel"))
    st_name = normalize_name(station.get("name"))
    st_lat, st_lng = station["lat"], station["lng"]

    for m in merchants:
        if st_tel and m["tel"] and st_tel == m["tel"]:
            return True
        if m["lat"] and m["lng"] and haversine_m(st_lat, st_lng, m["lat"], m["lng"]) <= 150:
            return True
        m_name = normalize_name(m["name"])
        if st_name and m_name and (st_name in m_name or m_name in st_name):
            return True
    return False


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

    merchants, komsco_ok = ([], False)
    if data_go_key:
        merchants, komsco_ok = fetch_komsco_uljin_gas_merchants(data_go_key)

    overrides = load_overrides()
    final_list: List[Dict[str, Any]] = []

    for uid, st in sorted(stations_map.items(), key=lambda x: x[1]["gasoline"] or 99999):
        if st["gasoline"] == 0 and st["diesel"] == 0:
            continue
        if st["gasoline"] == 0:
            st["gasoline"] = st["diesel"]
        if st["diesel"] == 0:
            st["diesel"] = st["gasoline"]

        if komsco_ok:
            matched = is_matched_merchant(st, merchants)
            card_status = "eligible" if matched else "over3b"
            note = "조폐공사 가맹점 자동 확인 (30억 이하)" if matched else "조폐공사 가맹점 미등재 (30억 초과 추정)"
        else:
            card_status = "unverified"
            note = "가맹점 API 미연동 (현장 확인 필요)"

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

    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    output = {
        "updatedAt": now_str,
        "region": "경상북도 울진군",
        "areaCode": ULJIN_AREA_CODE,
        "komscoSynced": komsco_ok,
        "stationCount": len(final_list),
        "eligibleCount": sum(1 for s in final_list if s["cardStatus"] == "eligible"),
        "stations": final_list,
    }

    Path("stations.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[SUCCESS] stations.json 생성 완료 ({len(final_list)}곳, 가맹점 {output['eligibleCount']}곳, {now_str})")


if __name__ == "__main__":
    main()

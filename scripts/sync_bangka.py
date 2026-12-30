#!/usr/bin/env python3
"""방카 신차·중고 장기렌트 — 공개 카탈로그 동기화 스크립트

마이카세이브 장기렌터카 매물(saleTyRent=true) 전체를 불러와
  - 사라진 차량은 data/cars.json 에서 제거
  - 새로 등재된 차량은 추가 (선납금 0% 가격을 렌트계산기로 조회)
  - 기존 차량은 최신 목록 기준으로 갱신
한 뒤 data/cars.json 을 원자적으로 다시 쓴다.

가격 규칙 (미니앱 app.py 와 동일)
  - 선납금 0%(C00) 고정, 계약기간 36 → 30 → 24 → 12개월 순으로 조회해
    유효한 첫 금액을 월 대여료로 사용. 결과는 data/zero_prepay_prices.json 에
    carId -> [정상가, 할인가, 개월, 선납%] 로 캐시해 신규 carId 만 조회한다.
  - 0% 가격이 없는 차량은 [0,0,0,0] 로 표시해 다시 조회하지 않고,
    목록 기본 조건(보통 선납금 15%) 가격을 라벨과 함께 표시한다.

사용법:
  python3 scripts/sync_bangka.py            # 동기화만 (로컬 파일 갱신)
  python3 scripts/sync_bangka.py --push     # 동기화 후 변경분 커밋·푸시
  python3 scripts/sync_bangka.py --dry-run  # 파일을 쓰지 않고 결과만 출력
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

BASE_URL = "https://mycarsave.lotterentacar.net"
SOURCE = BASE_URL + "/cr/search/ajax/list"
VIEW_URL = BASE_URL + "/cr/search/view"
PRICE_URL = BASE_URL + "/rentPrice/ajax/getData"
REFERER = BASE_URL + "/cr/search/list"
IMG_BASE = "https://img-mycarsave.lotterentacar.net/uploadFile"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

KST = timezone(timedelta(hours=9))
PER_PAGE = 100
MAX_PAGES = 30
HTTP_TIMEOUT = 20
PAGE_DELAY = 0.45        # 페이지 사이 대기(초)
PRICE_DELAY = 0.15       # 렌트계산기 요청 사이 대기(초)
PERIODS = ("36", "30", "24", "12")
CODE_RE = re.compile(r"^A(\d{2})B(\d{2})C(\d{2})D(\d{2})E(\w{2})F(\w{2})$")

BRAND_ALIAS = {
    "KG모빌리티(쌍용)": "KG모빌리티",
    "쉐보레(GM대우)": "쉐보레",
    "르노코리아(삼성)": "르노코리아",
}
FUEL_ALIAS = {"전기(EV)": "전기", "전기차": "전기"}
TAG_MAP = {
    "한정특가": "한정특가",
    "가성비 특가차량": "가성비",
    "신차급 중고차": "신차급",
    "하이브리드 특가": "하이브리드 특가",
}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
CARS_PATH = os.path.join(DATA_DIR, "cars.json")
ZERO_PATH = os.path.join(DATA_DIR, "zero_prepay_prices.json")

# 공개 파일에 절대 들어가면 안 되는 표기 (이미지 주소 호스트는 예외)
BANNED_WORDS = ("롯데", "마이카", "mycarsave", "매니저")
PHONE_RE = re.compile(r"01[016789][-.\s]?\d{3,4}[-.\s]?\d{4}")


def num(value, default=0):
    if value is None:
        return default
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return default


def parse_code(code):
    m = CODE_RE.match((code or "").strip())
    return m.groups() if m else None


def compose(parts, period=None, prepay=None):
    base_period, dist, base_prepay, deposit, repair, age = parts
    return "A%sB%sC%sD%sE%sF%s" % (
        period or base_period,
        dist,
        base_prepay if prepay is None else prepay,
        deposit,
        repair,
        age,
    )


def grade_of(row):
    grade = (row.get("gradeName") or "").strip()
    sub = (row.get("subgradeName") or "").strip()
    if sub and sub not in grade:
        grade = (grade + " " + sub).strip()
    return grade


def fetch_rows():
    """목록 API 전체 페이지를 순서대로(순차 요청) 긁어온다."""
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": REFERER, "Accept": "application/json"})

    rows = []
    total = None
    page = 1
    while page <= MAX_PAGES:
        resp = session.get(
            SOURCE,
            params={"perPageNum": PER_PAGE, "page": page, "saleTyRent": "true", "orderType": "rd"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        result = (resp.json() or {}).get("result") or {}
        data = result.get("data") or []
        if total is None:
            total = num(result.get("recordsTotal"), 0)
        if not data:
            break
        rows.extend(data)
        if total and len(rows) >= total:
            break
        page += 1
        time.sleep(PAGE_DELAY)

    if not rows:
        raise RuntimeError("목록 API에서 매물을 하나도 받지 못했습니다.")
    return rows, total


# ---------- 선납금 0% 가격 캐시 ----------

def read_zero():
    try:
        with open(ZERO_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def csrf_token(session, sample_car_id):
    resp = session.get(VIEW_URL, params={"carId": sample_car_id, "saleTyRent": "true"},
                       timeout=HTTP_TIMEOUT, headers={"Referer": REFERER, "User-Agent": UA})
    resp.raise_for_status()
    m = re.search(r'id="_csrf"\s+name="_csrf"\s+content="([^"]+)"', resp.text)
    return m.group(1) if m else None


def price_of(session, csrf, car_id, code, promo):
    resp = session.post(
        PRICE_URL,
        json={"carId": car_id, "priceCd": code, "isPromotion": "Y" if promo else "N"},
        timeout=HTTP_TIMEOUT,
        headers={
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-TOKEN": csrf,
            "Referer": REFERER,
            "User-Agent": UA,
        },
    )
    resp.raise_for_status()
    return resp.json() or {}


def resolve_zero_price(session, csrf, car_id, parts, promo_flag):
    """선납금 0% 36→30→24→12개월 순 조회.
    반환: [정상가, 할인가, 개월, 0] 또는 [0,0,0,0](0% 가격 없음), 실패(통신오류)면 None."""
    for period in PERIODS:
        info = price_of(session, csrf, car_id, compose(parts, period=period, prepay="00"), promo_flag)
        rent = num(info.get("rentPrice"))
        if rent > 0:
            promo = num(info.get("promotionPrice")) or rent
            return [rent, promo, int(period), 0]
        time.sleep(PRICE_DELAY)
    return [0, 0, 0, 0]


def fill_zero_prices(zero, parsed, stats):
    """캐시에 없는 신규 carId 만 렌트계산기로 조회해 캐시에 채운다."""
    missing = [p for p in parsed if p["car_id"] not in zero and p["parts"]]
    if not missing:
        return 0
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": REFERER})
    try:
        csrf = csrf_token(session, parsed[0]["car_id"])
    except Exception as exc:  # noqa: BLE001
        print(f"  ! CSRF 토큰 실패: {exc}", file=sys.stderr)
        csrf = None
    if not csrf:
        stats["lookup_skipped"] = len(missing)
        return 0

    added = 0
    for p in missing:
        try:
            res = resolve_zero_price(session, csrf, p["car_id"], p["parts"], p["promo_flag"])
        except Exception as exc:  # noqa: BLE001
            stats["lookup_failed"] += 1
            print(f"  ! 가격 조회 실패 {p['car_id']}: {exc}", file=sys.stderr)
            time.sleep(PRICE_DELAY)
            continue
        if res is not None:
            zero[p["car_id"]] = res
            added += 1
            if res[0] > 0:
                stats["lookup_ok"] += 1
            else:
                stats["lookup_no_zero"] += 1
        time.sleep(PRICE_DELAY)
    return added


# ---------- 변환 ----------

def parse_rows(rows):
    seen = set()
    parsed = []
    for row in rows:
        car_id = str(row.get("carId") or "").strip()
        if not car_id or car_id in seen:
            continue
        seen.add(car_id)

        normal = num(row.get("returnPrice"))
        promo = num(row.get("promotionPrice"), normal) if row.get("promotionPrice") else normal
        if promo <= 0 or (normal and promo < normal * 0.5):
            promo = normal
        if not normal and not promo:
            continue

        brand = BRAND_ALIAS.get((row.get("brandName") or "").strip(),
                                (row.get("brandName") or "").strip())
        thumb = (row.get("carThumbnail") or "").strip()
        image = (row.get("carImage") or "").strip()
        if thumb:
            thumb_url = IMG_BASE + (thumb if thumb.startswith("/") else "/" + thumb)
        else:
            thumb_url = image

        tags = []
        for tag in (row.get("hashTagList") or []):
            name = (tag.get("cdNm") or "").strip()
            if name in TAG_MAP and TAG_MAP[name] not in tags:
                tags.append(TAG_MAP[name])

        parsed.append({
            "car_id": car_id,
            "parts": parse_code(row.get("returnDefaultPriceCd")),
            "promo_flag": bool(num(row.get("promotionPrice"))),
            "list_normal": normal,
            "list_promo": promo,
            "brand": brand,
            "model": (row.get("modelName") or "").strip() or (row.get("modelgroupName") or "").strip() or "차량",
            "grade": grade_of(row),
            "plate": (row.get("plateNumber") or "").strip(),
            "regYear": num(row.get("regYear")),
            "mileage": num(row.get("mileage")),
            "fuel": FUEL_ALIAS.get((row.get("fuel") or "").strip(), (row.get("fuel") or "").strip()),
            "color": (row.get("color") or "").strip(),
            "displacement": num(row.get("displacement")),
            "seatCount": num(row.get("seatCount")),
            "trans": (row.get("trans") or "").strip() or "오토",
            "tags": tags,
            "thumbnailUrl": thumb_url,
        })
    return parsed


def build_cars(parsed, zero, old_first_seen, now_iso):
    cars = []
    for p in parsed:
        res = zero.get(p["car_id"])
        has_zero = isinstance(res, list) and len(res) >= 4 and num(res[0]) > 0
        if has_zero:
            normal = num(res[0])
            promo = num(res[1]) or normal
            months = num(res[2])
            prepay = num(res[3])
            prepay_label = "선납금 0%"
        else:
            normal = p["list_normal"]
            promo = p["list_promo"]
            months = num(p["parts"][0]) if p["parts"] else 0
            prepay = num(p["parts"][2]) if p["parts"] else 0
            prepay_label = f"선납금 {prepay}% 기준"
        if promo <= 0 or (normal and promo < normal * 0.5):
            promo = normal

        car = {
            "carId": p["car_id"],
            "brand": p["brand"],
            "model": p["model"],
            "grade": p["grade"],
            "plateNumber": p["plate"],
            "regYear": p["regYear"],
            "mileage": p["mileage"],
            "fuel": p["fuel"],
            "color": p["color"],
            "displacement": p["displacement"],
            "seatCount": p["seatCount"],
            "trans": p["trans"],
            "monthlyPrice": promo,
            "regularPrice": normal,
            "prepayLabel": prepay_label,
            "contractMonths": months,
            "thumbnailUrl": p["thumbnailUrl"],
        }
        if p["tags"]:
            car["tags"] = p["tags"]
        car["firstSeenAt"] = old_first_seen.get(p["car_id"], now_iso)
        cars.append(car)
    return cars


def validate_public(cars):
    """공개 데이터에 내부 정보(다른 매니저·연락처·회사명)가 새지 않았는지 검사."""
    problems = []
    for car in cars:
        for key, val in car.items():
            if key == "thumbnailUrl":
                if val and not (val.startswith(IMG_BASE + "/") or val.startswith("https://code.autobegins.com/")):
                    problems.append(f"{car['carId']} {key}: 예상치 못한 주소 {val[:60]}")
                continue
            text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            lower = text.lower()
            for word in BANNED_WORDS:
                if word in lower:
                    problems.append(f"{car['carId']} {key}: 금지어 '{word}' -> {text[:60]}")
            m = PHONE_RE.search(text)
            if m:
                problems.append(f"{car['carId']} {key}: 전화번호 패턴 -> {m.group(0)}")
    if problems:
        raise SystemExit("공개 데이터 검사 실패:\n  " + "\n  ".join(problems[:20]))


def read_old_cars():
    try:
        with open(CARS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("cars"), list):
            return data
    except (OSError, ValueError):
        pass
    return None


def git_push(now_kst, summary):
    def run(*args):
        return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True)

    # 로컬 사용자 정보가 없으면 저장소 안에만 채워 둔다.
    if not run("config", "user.email").stdout.strip():
        run("config", "user.email", "donghwanqwer@users.noreply.github.com")
        run("config", "user.name", "방동환")
    run("add", "data/cars.json", "data/zero_prepay_prices.json")
    if run("diff", "--cached", "--quiet").returncode == 0:
        print("  git: 변경 없음 (커밋 생략)")
        return True
    msg = f"sync: {now_kst.strftime('%Y-%m-%d %H:%M KST')} · {summary}"
    r = run("commit", "-m", msg)
    if r.returncode != 0:
        print("  ! git commit 실패:", (r.stderr or r.stdout).strip()[:300], file=sys.stderr)
        return False
    r = run("push", "origin", "HEAD:main")
    if r.returncode != 0:
        print("  ! git push 실패:", (r.stderr or r.stdout).strip()[:300], file=sys.stderr)
        return False
    print("  git: 커밋·푸시 완료 ->", msg)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="동기화 후 git commit & push")
    ap.add_argument("--dry-run", action="store_true", help="파일을 쓰지 않고 결과만 출력")
    args = ap.parse_args()

    now = datetime.now(KST)
    now_iso = now.isoformat(timespec="seconds")

    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S KST')}] 마이카세이브 매물 목록 불러오는 중...")
    rows, total = fetch_rows()
    print(f"  목록 응답 {len(rows)}대 (recordsTotal={total})")

    parsed = parse_rows(rows)
    print(f"  정리된 매물 {len(parsed)}대")

    zero = read_zero()
    stats = {"lookup_ok": 0, "lookup_no_zero": 0, "lookup_failed": 0, "lookup_skipped": 0}
    cached_before = len(zero)
    missing_before = sum(1 for p in parsed if p["car_id"] not in zero)
    if missing_before:
        print(f"  캐시에 없는 신규 매물 {missing_before}대 가격 조회 중...")
        fill_zero_prices(zero, parsed, stats)
        print(f"  가격 조회 결과: 0% 확인 {stats['lookup_ok']} · 0% 없음 {stats['lookup_no_zero']}"
              f" · 실패 {stats['lookup_failed']} · 건너뜀 {stats['lookup_skipped']}")

    current_ids = {p["car_id"] for p in parsed}
    # 현재 목록에 없는 carId 는 캐시에서 정리
    zero = {k: v for k, v in zero.items() if k in current_ids}

    old = read_old_cars()
    old_ids = [c.get("carId") for c in (old or {}).get("cars", [])] if old else []
    old_first_seen = {c["carId"]: c["firstSeenAt"] for c in (old or {}).get("cars", []) if c.get("firstSeenAt")}
    old_by_id = {c["carId"]: c for c in (old or {}).get("cars", [])} if old else {}

    cars = build_cars(parsed, zero, old_first_seen, now_iso)
    validate_public(cars)

    new_ids = [c["carId"] for c in cars]
    new_set = set(new_ids)
    old_set = set(old_ids)
    added = [i for i in new_ids if i not in old_set]
    removed = [i for i in old_ids if i not in new_set]
    changed = 0
    for c in cars:
        o = old_by_id.get(c["carId"])
        if o is None:
            continue
        for key in ("monthlyPrice", "regularPrice", "prepayLabel", "contractMonths",
                    "mileage", "grade", "thumbnailUrl"):
            if o.get(key) != c.get(key):
                changed += 1
                break

    zero_count = sum(1 for c in cars if c["prepayLabel"] == "선납금 0%")
    fallback_count = len(cars) - zero_count
    fallback_labels = {}
    for c in cars:
        if c["prepayLabel"] != "선납금 0%":
            fallback_labels[c["prepayLabel"]] = fallback_labels.get(c["prepayLabel"], 0) + 1

    payload = {
        "updatedAt": now_iso,
        "count": len(cars),
        "cars": cars,
    }

    print("── 동기화 결과 ─────────────────────────────")
    print(f"  전체 {len(cars)}대  |  신규 추가 {len(added)}대  |  삭제 {len(removed)}대  |  내용 변경 {changed}대")
    print(f"  가격: 선납금 0% {zero_count}대  |  기본조건 대체 {fallback_count}대 {fallback_labels or ''}")
    if added:
        print("  + 추가:", ", ".join(added[:15]) + (" ..." if len(added) > 15 else ""))
    if removed:
        print("  - 삭제:", ", ".join(removed[:15]) + (" ..." if len(removed) > 15 else ""))
    print(f"  updatedAt {now_iso}")
    print(f"  가격 캐시 {cached_before} -> {len(zero)}건")

    if args.dry_run:
        print("  (dry-run: 파일을 쓰지 않았습니다)")
        return 0

    write_json_atomic(CARS_PATH, payload)
    write_json_atomic(ZERO_PATH, zero)
    size_kb = os.path.getsize(CARS_PATH) / 1024
    print(f"  저장: data/cars.json ({size_kb:.0f}KB), data/zero_prepay_prices.json")

    if args.push:
        summary = f"총 {len(cars)}대 (+{len(added)}/-{len(removed)})"
        ok = git_push(now, summary)
        if not ok:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

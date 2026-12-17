import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

KYIV_TZ = ZoneInfo("Europe/Kyiv")
UZ_API_BASE = "https://energy.uz.gov.ua/api/outages"
UZ_REGION_ID = 7
TOE_WORKER_URL = "https://restless-water-6e66.365mibox.workers.dev"

UZ_QUEUE_ADDRESSES = {
    "1.1": {"city": "м. Тернопіль", "street": "Богдана Хмельницького", "house": "4А"},
    "1.2": {"city": "м. Тернопіль", "street": "Гайова", "house": "31"},
    "2.1": {"city": "м. Тернопіль", "street": "Лозовецька", "house": "28"},
    "2.2": {"city": "з.п. Тустоголови", "street": "Привокзальна", "house": "1"},
    "3.1": {"city": "ст. Підвисоке", "street": "Заводська", "house": "18"},
    "3.2": {"city": "з.п. Буцнево", "street": "Залізнична", "house": "1"},
    "4.1": {"city": "м. Тернопіль", "street": "Поліська", "house": "12"},
    "4.2": {"city": "м. Тернопіль", "street": "Поліська", "house": "10Б"},
    "5.1": {"city": "м. Тернопіль", "street": "Гайова", "house": "54"},
    "5.2": {"city": "м. Тернопіль", "street": "Гайова", "house": "38"},
    "6.1": {"city": "м. Тернопіль", "street": "Бродівська", "house": "32 А"},
    "6.2": {"city": "м. Тернопіль", "street": "Бродівська", "house": "33"},
}

ALL_QUEUES = list(UZ_QUEUE_ADDRESSES.keys())
TOE_QUEUES = [f"{q}.{s}" for q in range(1, 7) for s in (1, 2)]
WEEKDAY_KEYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://energy.uz.gov.ua/outages",
}


def time_to_slot(hh: int, mm: int) -> int:
    total = hh * 60 + mm
    return 48 if total >= 1440 else (0 if total <= 0 else total // 30)


def slot_to_str(idx: int) -> str:
    return "24:00" if idx >= 48 else f"{idx // 2:02d}:{'00' if idx % 2 == 0 else '30'}"


def slots_to_ranges(arr: list[int]) -> list[str]:
    res, start = [], None
    for i in range(49):
        val = arr[i] if i < 48 else 0
        if val == 1 and start is None:
            start = i
        elif val == 0 and start is not None:
            res.append(f"{slot_to_str(start)}–{slot_to_str(i)}")
            start = None
    return res


def _parse_hhmm(raw_t: str):
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(raw_t or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh == 24 and mm == 0:
        return 24, 0
    return (hh, mm) if (0 <= hh <= 23 and 0 <= mm <= 59) else None


def _intervals_to_48_slots(intervals: list) -> list[int]:
    slots = [0] * 48
    if not isinstance(intervals, list):
        return slots
    for item in intervals:
        if not isinstance(item, str) or "-" not in item:
            continue
        left, right = item.split("-", 1)
        t1, t2 = _parse_hhmm(left), _parse_hhmm(right)
        if not t1 or not t2:
            continue
        s_idx, e_idx = time_to_slot(t1[0], t1[1]), time_to_slot(t2[0], t2[1])
        if t2 == (0, 0) and s_idx > 0:
            e_idx = 48
        for idx in range(s_idx, min(e_idx, 48)):
            if e_idx > s_idx:
                slots[idx] = 1
    return slots


def test_uz(target_date):
    print(f"\n=== УЗ ({target_date}) ===")
    day_key = WEEKDAY_KEYS[target_date.weekday()]
    session = requests.Session()
    results = {}

    def fetch_q(q_code, addr):
        params = {
            "type": "all",
            "region_id": UZ_REGION_ID,
            "city": addr["city"],
            "street": addr["street"],
            "house": addr["house"],
        }
        for attempt in range(3):
            try:
                r = session.get(f"{UZ_API_BASE}/search", params=params, headers=HEADERS, timeout=12)
                if r.status_code == 200:
                    data = r.json()
                    q_list = data.get("queues") if isinstance(data, dict) else []
                    item = next((x for x in q_list if str(x.get("number", "")).strip() == q_code), None) or (q_list[0] if q_list else None)
                    sched = item.get("schedule") if isinstance(item, dict) else None
                    slots = _intervals_to_48_slots((sched or {}).get(day_key) or [])
                    return q_code, "OK", slots
                if r.status_code not in (525, 522, 524, 502, 503, 429):
                    return q_code, f"HTTP_{r.status_code}", [0] * 48
            except Exception as e:
                if attempt == 2:
                    return q_code, f"ERR_{type(e).__name__}", [0] * 48
            time.sleep(0.5 * (attempt + 1))
        return q_code, "FAIL", [0] * 48

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(fetch_q, q, a) for q, a in UZ_QUEUE_ADDRESSES.items()]
        for fut in as_completed(futs):
            q_code, st, slots = fut.result()
            results[q_code] = (st, slots)

    ok_cnt = 0
    for q in ALL_QUEUES:
        st, slots = results[q]
        if st == "OK":
            ok_cnt += 1
        rng = ", ".join(slots_to_ranges(slots)) or "немає"
        print(f"  УЗ {q:>3}: {st:<8} | {sum(slots)*0.5:4.1f} год | {rng}")
    print(f"Підсумок УЗ: {ok_cnt}/{len(ALL_QUEUES)} OK")


def _norm_toe_q(raw_q: str):
    s = str(raw_q).strip().lower().replace("ch_", "").replace("queue_", "").replace("черг", "").replace("а", "").strip()
    m = re.search(r"([1-6])[._\-/\(\s]+([12])", s)
    return f"{m.group(1)}.{m.group(2)}" if m else None


def test_toe(now_k):
    print(f"\n=== ТОЕ ({now_k.strftime('%Y-%m-%d %H:%M')}) ===")
    after_dt = (now_k - timedelta(days=1)).strftime("%Y-%m-%dT12:00:00%%2B00:00")
    before_dt = (now_k + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00%%2B00:00")
    found = {}

    def fetch_toe_q(q):
        url = f"{TOE_WORKER_URL}/?before={before_dt}&after={after_dt}&group[]={q}"
        try:
            r = requests.get(url, timeout=11)
            if r.status_code != 200:
                return q, f"HTTP_{r.status_code}", None
            payload = json.loads(r.content.decode("utf-8-sig", errors="ignore").strip() or "{}")
            items = payload if isinstance(payload, list) else (payload.get("hydra:member") or payload.get("data") or [])
            for it in items:
                dj = it.get("dataJson")
                if isinstance(dj, str):
                    dj = json.loads(dj)
                if not isinstance(dj, dict):
                    continue
                for q_raw, q_obj in dj.items():
                    if _norm_toe_q(q_raw) != q:
                        continue
                    times_map = q_obj.get("times") if isinstance(q_obj, dict) else q_obj
                    if not isinstance(times_map, dict):
                        continue
                    slots = [0] * 48
                    for t_key, val in times_map.items():
                        mt = re.search(r"(\d{1,2})[:.-](\d{2})", str(t_key))
                        if mt:
                            idx = time_to_slot(int(mt.group(1)), int(mt.group(2)))
                            if 0 <= idx < 48 and str(val).strip() == "1":
                                slots[idx] = 1
                    return q, "OK", slots
            return q, "NO_DATA", None
        except Exception as e:
            return q, f"ERR_{type(e).__name__}", None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(fetch_toe_q, q) for q in TOE_QUEUES]
        for fut in as_completed(futs):
            q, st, slots = fut.result()
            found[q] = (st, slots)

    ok_cnt = 0
    for q in TOE_QUEUES:
        st, slots = found[q]
        if st == "OK" and slots is not None:
            ok_cnt += 1
            rng = ", ".join(slots_to_ranges(slots)) or "немає"
            print(f"  ТОЕ {q:>3}: OK       | {sum(slots)*0.5:4.1f} год | {rng}")
        else:
            print(f"  ТОЕ {q:>3}: {st}")
    print(f"Підсумок ТОЕ: {ok_cnt}/{len(TOE_QUEUES)} OK")


if __name__ == "__main__":
    now = datetime.now(KYIV_TZ)
    test_uz(now.date())
    test_toe(now)

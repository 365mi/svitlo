import io
import json
import os
import re
import ssl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

for pkg in ("pysocks", "Pillow"):
    try:
        __import__("socks" if pkg == "pysocks" else "PIL")
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", pkg], check=False)

import requests
import urllib3
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UZ_API_BASE = "https://energy.uz.gov.ua/api/outages"
UZ_REGION_ID = 7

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

WEEKDAY_KEYS = [
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/604.1",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
    "Referer": "https://energy.uz.gov.ua/outages",
}


def time_to_slot(hh: int, mm: int) -> int:
    total = hh * 60 + mm
    if total >= 1440:
        return 48
    if total <= 0:
        return 0
    return total // 30


def slot_to_str(idx: int) -> str:
    if idx >= 48:
        return "24:00"
    return f"{idx // 2:02d}:{'00' if idx % 2 == 0 else '30'}"


def slots_to_ranges(arr: list[int]) -> list[str]:
    res = []
    start = None
    for i in range(49):
        val = arr[i] if i < 48 else 0
        if val == 1 and start is None:
            start = i
        elif val == 0 and start is not None:
            res.append(f"{slot_to_str(start)}–{slot_to_str(i)}")
            start = None
    return res


def _parse_hhmm(raw_t: str) -> tuple[int, int] | None:
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(raw_t or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh == 24 and mm == 0:
        return 24, 0
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def _intervals_to_48_slots(intervals: list) -> list[int]:
    slots = [0] * 48
    if not isinstance(intervals, list):
        return slots
    for item in intervals:
        if not isinstance(item, str) or "-" not in item:
            continue
        left, right = item.split("-", 1)
        t1 = _parse_hhmm(left)
        t2 = _parse_hhmm(right)
        if not t1 or not t2:
            continue
        s_idx = time_to_slot(t1[0], t1[1])
        e_idx = time_to_slot(t2[0], t2[1])
        if t2 == (0, 0) and s_idx > 0:
            e_idx = 48
        if e_idx <= s_idx:
            continue
        for idx in range(s_idx, min(e_idx, 48)):
            slots[idx] = 1
    return slots


def _fetch_single_uz_queue(session: requests.Session, q_code: str, addr: dict, target_dt) -> tuple[str, list[int], str]:
    params = {
        "type": "all",
        "region_id": UZ_REGION_ID,
        "city": addr["city"],
        "street": addr["street"],
        "house": addr["house"],
    }
    last_err = "unknown"
    for attempt in range(3):
        try:
            r = session.get(f"{UZ_API_BASE}/search", params=params, headers=HEADERS, timeout=12)
            if r.status_code == 200:
                data = r.json()
                break
            last_err = f"http_{r.status_code}"
            if r.status_code not in (525, 522, 524, 502, 503, 429):
                return q_code, [0] * 48, last_err
        except Exception as e:
            last_err = type(e).__name__
        import time
        time.sleep(0.6 * (attempt + 1))
    else:
        return q_code, [0] * 48, last_err

    queues_list = data.get("queues") if isinstance(data, dict) else None
    if not isinstance(queues_list, list) or not queues_list:
        return q_code, [0] * 48, "no_queues"

    q_item = None
    for item in queues_list:
        if isinstance(item, dict) and str(item.get("number", "")).strip() == q_code:
            q_item = item
            break
    if q_item is None:
        q_item = queues_list[0]

    sched = q_item.get("schedule")
    if not isinstance(sched, dict):
        return q_code, [0] * 48, "no_schedule"

    day_key = WEEKDAY_KEYS[target_dt.weekday()]
    day_intervals = sched.get(day_key) or []
    return q_code, _intervals_to_48_slots(day_intervals), "ok"


def fetch_uz_all_days(now: datetime) -> tuple[list[dict], str]:
    session = requests.Session()
    days_out = []
    statuses = set()

    for offset in (0, 1):
        dt_target = (now + timedelta(days=offset)).date()
        slots_map = {q: [0] * 48 for q in ALL_QUEUES}
        ok_cnt = 0
        ok_queues = set()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {
                pool.submit(_fetch_single_uz_queue, session, q, addr, dt_target): q
                for q, addr in UZ_QUEUE_ADDRESSES.items()
            }
            for fut in as_completed(futs):
                q_code, slots_48, st = fut.result()
                slots_map[q_code] = slots_48
                statuses.add(st)
                if st == "ok":
                    ok_queues.add(q_code)
                    ok_cnt += 1

        d_label = f"{dt_target.day} {MONTHS_UA[dt_target.month - 1]}"
        days_out.append({
            "date": d_label,
            "day": dt_target.day,
            "month": dt_target.month,
            "slots_map": slots_map,
            "loaded_queues": ok_queues,
        })
            "date": d_label,
            "day": dt_target.day,
            "month": dt_target.month,
            "slots_map": slots_map,
            "loaded_queues": ok_queues,
        })

    st_summary = "/".join(sorted(statuses)) if statuses else "empty"
    return days_out, f"uz_api({len(days_out)}d,{st_summary})"


def parse_toe_json(payload) -> list[dict]:
    items = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("hydra:member") or payload.get("data") or []

    now_k = datetime.now(KYIV_TZ)
    by_date: dict[str, dict] = {}

    for it in items:
        if not isinstance(it, dict):
            continue

        data_json = it.get("dataJson")
        if isinstance(data_json, str):
            try:
                data_json = json.loads(data_json)
            except Exception:
                data_json = None

        if not isinstance(data_json, dict) or not data_json:
            continue

        raw_date = str(it.get("dateGraph") or it.get("date_graph") or it.get("date") or "").strip()
        m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw_date)
        if m_iso:
            month_num = int(m_iso.group(2))
            day_num = int(m_iso.group(3))
        else:
            month_num = now_k.month
            day_num = now_k.day

        if not (1 <= month_num <= 12 and 1 <= day_num <= 31):
            continue

        d_label = f"{day_num} {MONTHS_UA[month_num - 1]}"
        temp_slots = {q: [0] * 48 for q in TOE_QUEUES}
        loaded_q: set[str] = set()

        for q_raw, q_obj in data_json.items():
            nq = _normalize_toe_q(q_raw)
            if not nq or nq not in TOE_QUEUES:
                continue
            times_map = q_obj.get("times") if isinstance(q_obj, dict) else q_obj
            if not isinstance(times_map, dict) or not times_map:
                continue
            valid_slots = 0
            for t_key, val in times_map.items():
                m_t = re.search(r"(\d{1,2})[:.-](\d{2})", str(t_key))
                if m_t:
                    idx = time_to_slot(int(m_t.group(1)), int(m_t.group(2)))
                    if 0 <= idx < 48:
                        valid_slots += 1
                        if str(val).strip() == "1":
                            temp_slots[nq][idx] = 1
            if valid_slots > 0:
                loaded_q.add(nq)

        if not loaded_q:
            continue

        if d_label not in by_date:
            by_date[d_label] = {
                "date": d_label,
                "day": day_num,
                "month": month_num,
                "slots_map": {q: [0] * 48 for q in TOE_QUEUES},
                "loaded_queues": set(),
            }

        by_date[d_label]["loaded_queues"].update(loaded_q)
        for q in loaded_q:
            for idx in range(48):
                if temp_slots[q][idx] == 1:
                    by_date[d_label]["slots_map"][q][idx] = 1

    out = []
    for d in by_date.values():
        out.append({
            "date": d["date"],
            "day": d["day"],
            "month": d["month"],
            "slots_map": d["slots_map"],
            "loaded_queues": list(d["loaded_queues"]),
        })
    return out


def _merge_toe_days(days_list: list[dict]) -> tuple[list[dict], int]:
    merged: dict[str, dict] = {}
    all_loaded_q: set[str] = set()
    for d in days_list:
        lbl = d["date"]
        lq = set(d.get("loaded_queues") or [])
        all_loaded_q.update(lq)
        if lbl not in merged:
            merged[lbl] = {
                "date": lbl,
                "day": d["day"],
                "month": d["month"],
                "slots_map": {q: list(d["slots_map"][q]) for q in TOE_QUEUES},
                "loaded_queues": set(lq),
            }
        else:
            merged[lbl]["loaded_queues"].update(lq)
            for q in TOE_QUEUES:
                for idx in range(48):
                    if d["slots_map"][q][idx] == 1:
                        merged[lbl]["slots_map"][q][idx] = 1

    out = []
    for d in merged.values():
        out.append({
            "date": d["date"],
            "day": d["day"],
            "month": d["month"],
            "slots_map": d["slots_map"],
            "loaded_queues": list(d["loaded_queues"]),
        })
    return out, len(all_loaded_q)


def _try_toe_request(url: str, timeout: int = 11) -> tuple[list[dict], str]:
    s = requests.Session()
    try:
        r = s.get(url, timeout=timeout)
    except Exception as e:
        return [], type(e).__name__

    if r.status_code != 200:
        return [], f"http_{r.status_code}"
    raw_txt = r.content.decode("utf-8-sig", errors="ignore").strip()
    if not raw_txt:
        return [], "empty_200"
    try:
        data = json.loads(raw_txt)
    except Exception:
        return [], "non_json"
    parsed = parse_toe_json(data)
    if parsed:
        return parsed, "ok"
    return [], "members_0"


def _toe_worker_queue_url(q: str, after_dt: str, before_dt: str) -> str:
    return f"{TOE_WORKER_URL}/?before={before_dt}&after={after_dt}&group[]={q}"


def fetch_toe_all() -> tuple[list[dict], str]:
    now_k = datetime.now(KYIV_TZ)
    after_dt = (now_k - timedelta(days=1)).strftime("%Y-%m-%dT12:00:00%%2B00:00")
    before_dt = (now_k + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00%%2B00:00")

    cf_parts: list[dict] = []
    cf_last = "empty"

    ex_cf = ThreadPoolExecutor(max_workers=12)
    futs = {
        ex_cf.submit(_try_toe_request, _toe_worker_queue_url(q, after_dt, before_dt), 11): q
        for q in TOE_QUEUES
    }
    try:
        for fut in as_completed(futs, timeout=22):
            try:
                rq, info_q = fut.result()
                if rq:
                    cf_parts.extend(rq)
                elif info_q:
                    cf_last = info_q
            except Exception as e:
                cf_last = type(e).__name__
    except Exception:
        pass
    finally:
        ex_cf.shutdown(wait=False, cancel_futures=True)

    if cf_parts:
        merged, q_cnt = _merge_toe_days(cf_parts)
        return merged, f"cf_worker({len(merged)}d,{q_cnt}/12q)"

    return [], f"cf:{cf_last}"


def _load_pil_font(size: int, bold: bool = True):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def render_schedule_png(slots_48: list[int], title_line: str, date_line: str) -> bytes:
    W, H = 760, 560
    img = Image.new("RGB", (W, H), (14, 18, 26))
    draw = ImageDraw.Draw(img)

    f_title = _load_pil_font(26, bold=True)
    f_sub = _load_pil_font(20, bold=False)
    f_tile = _load_pil_font(25, bold=True)
    f_leg = _load_pil_font(17, bold=False)

    draw.text((28, 20), title_line, fill=(248, 250, 252), font=f_title)
    draw.text((28, 54), date_line, fill=(148, 163, 184), font=f_sub)

    off_slots = sum(1 for v in slots_48 if v == 1)
    on_slots = 48 - off_slots
    off_h = off_slots * 0.5
    on_h = on_slots * 0.5
    off_str = f"{int(off_h)} год" if off_h.is_integer() else f"{off_h:.1f} год"
    on_str = f"{int(on_h)} год" if on_h.is_integer() else f"{on_h:.1f} год"
    stat_txt = f"Є: {on_str}  |  Немає: {off_str}"
    bbox_s = draw.textbbox((0, 0), stat_txt, font=f_sub)
    draw.text((W - 28 - (bbox_s[2] - bbox_s[0]), 54), stat_txt, fill=(56, 189, 248), font=f_sub)

    cols, rows = 4, 6
    pad_x, top_y = 28, 96
    gap_x, gap_y = 12, 12
    tile_w = (W - pad_x * 2 - gap_x * (cols - 1)) // cols
    tile_h = 58
    r_rad = 12

    c_on = (22, 163, 74)
    c_off = (220, 38, 38)

    for h in range(24):
        col = h % cols
        row = h // cols
        x0 = pad_x + col * (tile_w + gap_x)
        y0 = top_y + row * (tile_h + gap_y)
        x1 = x0 + tile_w
        y1 = y0 + tile_h

        s1 = slots_48[h * 2] if h * 2 < len(slots_48) else 0
        s2 = slots_48[h * 2 + 1] if h * 2 + 1 < len(slots_48) else 0

        if s1 == 0 and s2 == 0:
            draw.rounded_rectangle([x0, y0, x1, y1], radius=r_rad, fill=c_on)
        elif s1 == 1 and s2 == 1:
            draw.rounded_rectangle([x0, y0, x1, y1], radius=r_rad, fill=c_off)
        else:
            mid_x = (x0 + x1) // 2
            left_col = c_off if s1 == 1 else c_on
            right_col = c_off if s2 == 1 else c_on
            draw.rounded_rectangle([x0, y0, x1, y1], radius=r_rad, fill=right_col)
            draw.rectangle([x0 + r_rad, y0, mid_x, y1], fill=left_col)
            draw.pieslice([x0, y0, x0 + r_rad * 2, y0 + r_rad * 2], 180, 270, fill=left_col)
            draw.pieslice([x0, y1 - r_rad * 2, x0 + r_rad * 2, y1], 90, 180, fill=left_col)
            draw.rectangle([x0, y0 + r_rad, x0 + r_rad, y1 - r_rad], fill=left_col)

        lbl = f"{h:02d}:00"
        tb = draw.textbbox((0, 0), lbl, font=f_tile)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        tx = x0 + (tile_w - tw) // 2
        ty = y0 + (tile_h - th) // 2 - 2
        draw.text((tx + 1, ty + 2), lbl, fill=(0, 0, 0), font=f_tile)
        draw.text((tx, ty), lbl, fill=(255, 255, 255), font=f_tile)

    leg_y = top_y + rows * (tile_h + gap_y) + 8
    items_leg = [
        (c_on, "Є світло"),
        (c_off, "Немає світла"),
    ]
    cx = 28
    for col_box, txt_l in items_leg:
        draw.rounded_rectangle([cx, leg_y + 2, cx + 18, leg_y + 20], radius=4, fill=col_box)
        draw.text((cx + 26, leg_y), txt_l, fill=(203, 213, 225), font=f_leg)
        tb_l = draw.textbbox((0, 0), txt_l, font=f_leg)
        cx += 26 + (tb_l[2] - tb_l[0]) + 28

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def get_site_url() -> str:
    return "https://365mi.github.io/svitlo/"


def _build_inline_kb(site_url: str, chat_id: str, include_browser_btn: bool = True) -> dict:
    is_gh = site_url.startswith("https://") and "github.io" in site_url
    kb = [
        [{"text": "📊 Відкрити графік", "web_app": {"url": site_url}}]
        if is_gh
        else [{"text": "📊 Відкрити графік", "url": site_url}]
    ]
    if is_gh:
        kb.append([{"text": "🌐 Відкрити сайт у браузері", "url": f"{site_url}?uid={chat_id}"}])
    return {"inline_keyboard": kb}


def _send_to_bot(token: str, chat_id: str, text: str, site_url: str, include_browser_btn: bool = False):
    if not token or not chat_id:
        return
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": _build_inline_kb(site_url, chat_id, include_browser_btn),
    }
    try:
        r = requests.post(api_url, json=payload, timeout=15)
        if r.status_code != 200:
            print(f"TG send failed ({chat_id}): {r.status_code} {r.text[:150]}")
    except Exception as e:
        print(f"TG send error ({chat_id}): {type(e).__name__}")


def _send_photo_to_bot(
    token: str,
    chat_id: str,
    png_bytes: bytes,
    caption: str,
    site_url: str,
    include_browser_btn: bool = False,
):
    if not token or not chat_id or not png_bytes:
        return
    api_url = f"https://api.telegram.org/bot{token}/sendPhoto"
    data = {
        "chat_id": chat_id,
        "caption": caption[:1020],
        "parse_mode": "HTML",
        "reply_markup": json.dumps(_build_inline_kb(site_url, chat_id, include_browser_btn)),
    }
    files = {"photo": ("schedule.png", png_bytes, "image/png")}
    try:
        r = requests.post(api_url, data=data, files=files, timeout=20)
        if r.status_code != 200:
            print(f"TG photo failed ({chat_id}): {r.status_code} {r.text[:150]}")
            _send_to_bot(token, chat_id, caption, site_url, include_browser_btn)
    except Exception as e:
        print(f"TG photo error ({chat_id}): {type(e).__name__}")
        _send_to_bot(token, chat_id, caption, site_url, include_browser_btn)


def format_ranges_column(ranges_list: list[str], prefix: str = "") -> str:
    if not ranges_list:
        return "не заплановано"
    return "\n".join(f"{prefix}{r}" for r in ranges_list)


def format_ranges_dots(ranges_list: list[str]) -> str:
    if not ranges_list:
        return "🟢 Відключень не заплановано"
    return "\n".join(f"🔴 {r}" for r in ranges_list)


def _normalize_user_tabs(u_info: dict) -> list[dict]:
    if not isinstance(u_info, dict) or not u_info:
        return []
    raw_tabs = u_info.get("tabs")
    clean_tabs = []
    if isinstance(raw_tabs, list):
        for t in raw_tabs[:3]:
            if not isinstance(t, dict):
                continue
            prov = "toe" if t.get("provider") == "toe" else "uz"
            q_list = TOE_QUEUES if prov == "toe" else ALL_QUEUES
            q = t.get("queue")
            if q not in q_list:
                continue
            name = str(t.get("name") or "").strip()[:22]
            clean_tabs.append({"provider": prov, "queue": q, "name": name})

    if not clean_tabs:
        prov = u_info.get("provider")
        if prov == "toe":
            tq = u_info.get("toe_queue")
            if tq in TOE_QUEUES:
                clean_tabs.append({"provider": "toe", "queue": tq, "name": ""})
        elif prov == "uz":
            uq = u_info.get("queue")
            if uq in ALL_QUEUES:
                clean_tabs.append({"provider": "uz", "queue": uq, "name": ""})
        else:
            uq = u_info.get("queue")
            tq = u_info.get("toe_queue")
            if uq in ALL_QUEUES:
                clean_tabs.append({"provider": "uz", "queue": uq, "name": ""})
            elif tq in TOE_QUEUES:
                clean_tabs.append({"provider": "toe", "queue": tq, "name": ""})
    return clean_tabs


def get_bot_audience(now: datetime) -> dict[str, dict]:
    now_ms = int(now.timestamp() * 1000)
    try:
        r_vip = requests.get(f"{FIREBASE_URL}/config/vip.json", timeout=8)
        vip_map = r_vip.json() if r_vip.status_code == 200 else {}
        if not isinstance(vip_map, dict):
            vip_map = {}

        r_users = requests.get(f"{FIREBASE_URL}/users.json", timeout=8)
        users_map = r_users.json() if r_users.status_code == 200 else {}
        if not isinstance(users_map, dict):
            users_map = {}

        r_subs = requests.get(f"{FIREBASE_URL}/bot_subscribers.json", timeout=8)
        subs_map = r_subs.json() if r_subs.status_code == 200 else {}
        if not isinstance(subs_map, dict):
            subs_map = {}

        all_ids = set(subs_map.keys()) | set(vip_map.keys())
        for uid, u_obj in users_map.items():
            if isinstance(u_obj, dict) and u_obj.get("source") == "telegram":
                all_ids.add(uid)

        audience = {}
        for uid in all_ids:
            uid_str = str(uid).strip()
            if not uid_str.isdigit():
                continue

            u_info = users_map.get(uid_str) or {}
            tabs = _normalize_user_tabs(u_info)
            if not tabs:
                continue

            entry = vip_map.get(uid_str)
            is_vip = False
            if entry is True:
                is_vip = True
            elif isinstance(entry, dict) and entry.get("until", 0) > now_ms:
                is_vip = True

            allowed_tabs = tabs if is_vip else tabs[:1]
            audience[uid_str] = {"is_vip": is_vip, "tabs": allowed_tabs}
        return audience
    except Exception:
        return {}


def format_tab_label(tab: dict) -> str:
    prov_lbl = "ТОЕ" if tab["provider"] == "toe" else "УЗ"
    if tab.get("name"):
        return f"{tab['name']} ({prov_lbl} {tab['queue']})"
    return f"{prov_lbl} • Черга {tab['queue']}"


def build_reminder_text(stage: str, ev_type: str, diff: int, t_str: str, tab_label: str = "") -> str:
    q_suffix = f" — <b>{tab_label}</b>" if tab_label else ""
    if stage == "1h":
        if ev_type == "off":
            return f"⏳ <b>Через {diff} хв (о {t_str})</b> заплановане відключення світла!{q_suffix}"
        return f"⏳ <b>Через {diff} хв (о {t_str})</b> має з'явитися світло згідно з графіком!{q_suffix}"
    else:
        if ev_type == "off":
            return f"🔴 <b>Через {diff} хв (о {t_str})</b> відключення світла згідно з графіком!{q_suffix}"
        return f"🟢 <b>Через {diff} хв (о {t_str})</b> має з'явитися світло згідно з графіком!{q_suffix}"


def handle_bot_starts(
    token: str,
    last_update_id: int,
    uz_day: dict | None,
    toe_day: dict | None,
    site_url: str,
    now: datetime,
) -> int:
    if not token:
        return last_update_id
    api_url = f"https://api.telegram.org/bot{token}/getUpdates"
    try:
        r = requests.get(api_url, params={"offset": last_update_id + 1, "timeout": 2}, timeout=10)
        if r.status_code != 200:
            return last_update_id
        updates = r.json().get("result", [])
    except Exception:
        return last_update_id

    max_id = last_update_id
    note_15m = "\n\n<i>⏳ Бот обробляє команди раз на 15 хв, а кнопка «Графік» зліва внизу працює миттєво.</i>"

    for upd in updates:
        uid_num = upd.get("update_id", 0)
        if uid_num > max_id:
            max_id = uid_num

        msg = upd.get("message") or {}
        txt = (msg.get("text") or "").strip()
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))

        if not chat_id or not txt:
            continue

        if txt.startswith("/start"):
            name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) or "Користувач"
            username = f"@{chat['username']}" if chat.get("username") else ""
            try:
                requests.patch(
                    f"{FIREBASE_URL}/bot_subscribers/{chat_id}.json",
                    json={
                        "id": chat_id,
                        "name": name,
                        "username": username,
                        "last_start": now.strftime("%d.%m %H:%M"),
                        "ts": int(now.timestamp() * 1000),
                    },
                    timeout=5,
                )
            except Exception:
                pass

            user_tabs = []
            try:
                ru = requests.get(f"{FIREBASE_URL}/users/{chat_id}.json", timeout=5)
                if ru.status_code == 200 and isinstance(ru.json(), dict):
                    user_tabs = _normalize_user_tabs(ru.json())
            except Exception:
                pass

            if not user_tabs:
                reply_txt = (
                    f"⚡ <b>Світло УЗ / ТОЕ • Графік відключень</b>\n\n"
                    f"👇 Натисніть кнопку нижче та оберіть свою чергу (УЗ або ТОЕ) — після цього ви автоматично отримуватимете графіки та сповіщення по ній:"
                    f"{note_15m}"
                )
                _send_to_bot(token, chat_id, reply_txt, site_url, include_browser_btn=True)
                continue

            user_tab = user_tabs[0]
            day_src = toe_day if user_tab["provider"] == "toe" else uz_day
            q_sel = user_tab["queue"]
            prov_name = "ТОЕ (Місто/Обл.)" if user_tab["provider"] == "toe" else "УЗ (Залізниця)"

            if day_src and q_sel in day_src.get("queues", {}):
                slots_cur = day_src["queues"][q_sel]["current"]
                r_dots = format_ranges_dots(slots_to_ranges(slots_cur))
                reply_txt = (
                    f"📅 <b>{day_src['date']}</b> • <b>{format_tab_label(user_tab)}</b>\n\n"
                    f"📋 <b>Актуальний графік відключень:</b>\n"
                    f"<b>{r_dots}</b>\n\n"
                    f"✅ Сповіщення для вашої черги увімкнено!\n"
                    f"👇 Відкрийте живий таймер, щоб переглянути деталі або змінити чергу:"
                    f"{note_15m}"
                )
                png = render_schedule_png(slots_cur, f"{prov_name} • Черга {q_sel}", f"Графік на {day_src['date']}")
                _send_photo_to_bot(token, chat_id, png, reply_txt, site_url, include_browser_btn=True)
            else:
                reply_txt = (
                    f"⚡ <b>Світло УЗ / ТОЕ • Графік відключень</b>\n\n"
                    f"✅ Обрана черга: <b>{format_tab_label(user_tab)}</b>.\n"
                    f"👇 Натисніть кнопку нижче, щоб відкрити таймер:"
                    f"{note_15m}"
                )
                _send_to_bot(token, chat_id, reply_txt, site_url, include_browser_btn=True)
        else:
            hint_txt = (
                f"ℹ️ Бот не розпізнає текстові повідомлення.\n\n"
                f"👇 Натисніть <b>«📊 Відкрити графік»</b> нижче, щоб обрати свою чергу (УЗ або ТОЕ) та переглянути розклад відключень:"
                f"{note_15m}"
            )
            _send_to_bot(token, chat_id, hint_txt, site_url, include_browser_btn=True)

    return max_id


KYIV_TZ = ZoneInfo("Europe/Kyiv")

def resolve_day_date(day_num: int, month_num: int, now: datetime):
    year = now.year
    if now.month == 12 and month_num == 1:
        year += 1
    elif now.month == 1 and month_num == 12:
        year -= 1
    return datetime(year, month_num, day_num, tzinfo=KYIV_TZ).date()


def is_too_old(day_num: int, month_num: int, now: datetime) -> bool:
    target = resolve_day_date(day_num, month_num, now)
    return (now.date() - target).days > MAX_ARCHIVE_DAYS


def is_past_day(day_num: int, month_num: int, now: datetime) -> bool:
    target = resolve_day_date(day_num, month_num, now)
    return target < now.date()


def _normalize_toe_q(raw_q: str) -> str | None:
    s = str(raw_q).strip().lower()
    s = s.replace("ch_", "").replace("queue_", "").replace("черг", "").replace("а", "").strip()
    m = re.search(r"([1-6])[._\-/\(\s]+([12])", s)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    return None


TOE_WORKER_URL = "https://restless-water-6e66.365mibox.workers.dev"
FIREBASE_URL = "https://svitlo-12122-default-rtdb.europe-west1.firebasedatabase.app"
ADMIN_ID = "549556547"
DATA_FILE = "data.json"
MAX_ARCHIVE_DAYS = 30

MONTHS_UA = [
    "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
]
def main():
    now = datetime.now(KYIV_TZ)
    prev_data = {"days": [], "toe_days": [], "notified": [], "last_update_id": 0, "last_update_id_2": 0}
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                prev_data = json.load(f)
        except Exception:
            pass

    prev_by_date = {d["date"]: d for d in prev_data.get("days", [])}
    prev_toe_by_date = {d["date"]: d for d in prev_data.get("toe_days", [])}
    notified = list(prev_data.get("notified", []))
    last_update_id = int(prev_data.get("last_update_id", 0) or 0)
    last_update_id_2 = int(prev_data.get("last_update_id_2", 0) or 0)

    parsed, status_info = fetch_uz_all_days(now)
    toe_parsed, toe_status = fetch_toe_all()
    toe_ok = bool(toe_parsed)

    audience = get_bot_audience(now)
    user_events: dict[str, list[dict]] = {}

    def push_user_event(uid: str, tab: dict, date_str: str, header_txt: str, slots_arr: list[int], is_change: bool = True):
        user_events.setdefault(uid, []).append({
            "tab": tab,
            "date": date_str,
            "header": header_txt,
            "slots": slots_arr,
            "is_change": is_change,
        })

    days_map = {}
    for d in prev_data.get("days", []):
        if not is_too_old(d["day"], d["month"], now):
            days_map[d["date"]] = d

    if parsed:
        for item in parsed:
            if is_too_old(item["day"], item["month"], now):
                continue
            d_label = item["date"]
            old_day = prev_by_date.get(d_label)
            old_queues = old_day.get("queues", {}) if old_day else {}
            history_log = list(old_day.get("history", [])) if old_day else []
            queues_out = {}

            loaded_q = set(item.get("loaded_queues") or [])
            for q in ALL_QUEUES:
                old_q_obj = old_queues.get(q) or {}
                old_cur = old_q_obj.get("current")
                has_old = isinstance(old_cur, list) and len(old_cur) == 48

                if q in loaded_q:
                    cur = list(item["slots_map"].get(q) or [0] * 48)
                    if sum(cur) == 0 and has_old and sum(old_cur) > 0:
                        cur = list(old_cur)
                elif has_old:
                    cur = list(old_cur)
                else:
                    cur = [0] * 48

                base = old_q_obj.get("baseline")
                if not isinstance(base, list) or len(base) != 48:
                    base = list(cur)
                queues_out[q] = {"baseline": base, "current": cur}

            new_61 = queues_out["6.1"]["current"]
            old_61 = old_queues.get("6.1", {}).get("current")
            ranges_list = slots_to_ranges(new_61)

            if old_61 is None:
                history_log.append({
                    "time": now.strftime("%H:%M"),
                    "type": "init",
                    "removed_light": [],
                    "added_light": [],
                    "ranges": ranges_list,
                })
            elif old_61 != new_61:
                rem_r = slots_to_ranges([1 if (new_61[i] == 1 and old_61[i] == 0) else 0 for i in range(48)])
                add_r = slots_to_ranges([1 if (new_61[i] == 0 and old_61[i] == 1) else 0 for i in range(48)])
                history_log.append({
                    "time": now.strftime("%H:%M"),
                    "type": "update",
                    "removed_light": rem_r,
                    "added_light": add_r,
                    "ranges": ranges_list,
                })

            if not is_past_day(item["day"], item["month"], now) and audience:
                for uid, u_info in audience.items():
                    for tab in u_info["tabs"]:
                        if tab["provider"] != "uz":
                            continue
                        q = tab["queue"]
                        new_q = queues_out[q]["current"]
                        old_q = old_queues.get(q, {}).get("current")
                        t_lbl = format_tab_label(tab)
                        q_dots = format_ranges_dots(slots_to_ranges(new_q))

                        if old_q is None:
                                    msg_h = (
                                        f"📅 <b>Новий графік на {d_label}</b> ({t_lbl})\n"
                                        f"📋 <b>Актуальний графік:</b>\n<b>{q_dots}</b>"
                                    )
                                    n_init_key = f"init_{uid}_uz_{q}_{d_label}_{q_dots}"
                                    if n_init_key not in notified:
                                        notified.append(n_init_key)
                                        push_user_event(uid, tab, d_label, msg_h, new_q, is_change=True)
                        elif old_q != new_q:
                            v_rem = slots_to_ranges([1 if (new_q[i] == 1 and old_q[i] == 0) else 0 for i in range(48)])
                            v_add = slots_to_ranges([1 if (new_q[i] == 0 and old_q[i] == 1) else 0 for i in range(48)])
                            v_blocks = []
                            if v_rem:
                                v_blocks.append(f"🔴 <b>Додали відключення:</b>\n<b>{format_ranges_column(v_rem, '-')}</b>")
                            if v_add:
                                v_blocks.append(f"🟢 <b>Скасували відключення:</b>\n<b>{format_ranges_column(v_add, '+')}</b>")
                            v_diff = "\n".join(v_blocks)
                            msg_h = (
                                f"⚠️ <b>Зміни у графіку на {d_label}</b> ({t_lbl})\n"
                                f"{v_diff}\n\n"
                                f"📋 <b>Актуальний графік:</b>\n<b>{q_dots}</b>"
                            )
                            change_sig = f"{v_rem}|{v_add}|{q_dots}"
                            n_chg_key = f"chg_{uid}_uz_{q}_{d_label}_{change_sig}"
                            if n_chg_key not in notified:
                                notified.append(n_chg_key)
                                push_user_event(uid, tab, d_label, msg_h, new_q, is_change=True)

            days_map[d_label] = {
                "date": d_label,
                "day": item["day"],
                "month": item["month"],
                "queues": queues_out,
                "history": history_log[-25:],
            }
        source_ok = True
    else:
        source_ok = False

    out_days = sorted(
        days_map.values(),
        key=lambda x: resolve_day_date(x["day"], x["month"], now),
    )

    toe_days_map = {}
    for d in prev_data.get("toe_days", []):
        if not is_too_old(d["day"], d["month"], now):
            toe_days_map[d["date"]] = d

    if toe_parsed:
        for item in toe_parsed:
            if is_too_old(item["day"], item["month"], now):
                continue
            d_label = item["date"]
            old_td = prev_toe_by_date.get(d_label)
            old_t_queues = old_td.get("queues", {}) if old_td else {}
            loaded_q = set(item.get("loaded_queues") or TOE_QUEUES)
            t_queues_out = {}
            for q in TOE_QUEUES:
                if q in loaded_q:
                    cur_s = item["slots_map"][q]
                    base_s = old_t_queues.get(q, {}).get("baseline")
                    if not base_s or len(base_s) != 48:
                        base_s = list(cur_s)
                    t_queues_out[q] = {"baseline": base_s, "current": cur_s}
                elif q in old_t_queues:
                    t_queues_out[q] = old_t_queues[q]
                else:
                    t_queues_out[q] = {"baseline": [0] * 48, "current": [0] * 48}

            if not is_past_day(item["day"], item["month"], now) and audience:
                for uid, u_info in audience.items():
                    for tab in u_info["tabs"]:
                        if tab["provider"] != "toe":
                            continue
                        q = tab["queue"]
                        if q not in loaded_q:
                            continue
                        new_q = t_queues_out[q]["current"]
                        old_q = old_t_queues.get(q, {}).get("current")
                        t_lbl = format_tab_label(tab)
                        q_dots = format_ranges_dots(slots_to_ranges(new_q))

                        if old_q is None:
                            msg_h = (
                                f"📅 <b>Новий графік на {d_label}</b> ({t_lbl})\n"
                                f"📋 <b>Актуальний графік:</b>\n<b>{q_dots}</b>"
                            )
                            n_init_key = f"init_{uid}_toe_{q}_{d_label}_{q_dots}"
                            if n_init_key not in notified:
                                notified.append(n_init_key)
                                push_user_event(uid, tab, d_label, msg_h, new_q, is_change=True)
                        elif old_q != new_q:
                            v_rem = slots_to_ranges([1 if (new_q[i] == 1 and old_q[i] == 0) else 0 for i in range(48)])
                            v_add = slots_to_ranges([1 if (new_q[i] == 0 and old_q[i] == 1) else 0 for i in range(48)])
                            v_blocks = []
                            if v_rem:
                                v_blocks.append(f"🔴 <b>Додали відключення:</b>\n<b>{format_ranges_column(v_rem, '-')}</b>")
                            if v_add:
                                v_blocks.append(f"🟢 <b>Скасували відключення:</b>\n<b>{format_ranges_column(v_add, '+')}</b>")
                            v_diff = "\n".join(v_blocks)
                            msg_h = (
                                f"⚠️ <b>Зміни у графіку на {d_label}</b> ({t_lbl})\n"
                                f"{v_diff}\n\n"
                                f"📋 <b>Актуальний графік:</b>\n<b>{q_dots}</b>"
                            )
                            change_sig = f"{v_rem}|{v_add}|{q_dots}"
                            n_chg_key = f"chg_{uid}_toe_{q}_{d_label}_{change_sig}"
                            if n_chg_key not in notified:
                                notified.append(n_chg_key)
                                push_user_event(uid, tab, d_label, msg_h, new_q, is_change=True)

            toe_days_map[d_label] = {
                "date": d_label,
                "day": item["day"],
                "month": item["month"],
                "queues": t_queues_out,
            }
        toe_ok = True
    else:
        toe_ok = False

    out_toe_days = sorted(
        toe_days_map.values(),
        key=lambda x: resolve_day_date(x["day"], x["month"], now),
    )[-3:]

    today_label = f"{now.day} {MONTHS_UA[now.month - 1]}"
    today_uz_obj = next((d for d in out_days if d["date"] == today_label), None)
    today_toe_obj = next((d for d in out_toe_days if d["date"] == today_label), None)
    now_mins = now.hour * 60 + now.minute

    for uid, u_info in audience.items():
        for tab in u_info["tabs"]:
            prov = tab["provider"]
            q = tab["queue"]
            day_obj = today_toe_obj if prov == "toe" else today_uz_obj
            if not day_obj or q not in day_obj.get("queues", {}):
                continue
            cur_q = day_obj["queues"][q]["current"]
            t_lbl = format_tab_label(tab)
            for idx in range(48):
                prev_val = cur_q[idx - 1] if idx > 0 else 0
                cur_val = cur_q[idx]
                if cur_val != prev_val:
                    event_mins = idx * 30
                    diff = event_mins - now_mins
                    t_str = slot_to_str(idx)
                    ev_type = "off" if cur_val == 1 else "on"
                    if 25 <= diff <= 30:
                        n_key = f"u_{uid}_{prov}_{q}_{today_label}_{ev_type}_{t_str}_30m"
                        if n_key not in notified:
                            notified.append(n_key)
                            push_user_event(uid, tab, today_label, build_reminder_text("30m", ev_type, diff, t_str, t_lbl), cur_q, is_change=False)

    site_url = get_site_url()
    token_main = os.environ.get("BOT_TOKEN", "").strip()
    token_test = os.environ.get("BOT_TOKEN_2", "").strip()
    active_bot_token = token_main or token_test

    png_cache: dict[str, bytes] = {}
    for uid, ev_list in user_events.items():
        if not ev_list:
            continue
        combined_text = "\n\n━━━━━━━━━━━━━━\n\n".join(ev["header"] for ev in ev_list)
        change_ev = next((ev for ev in ev_list if ev["is_change"]), None)
        if change_ev:
            t_obj = change_ev["tab"]
            c_key = f"{t_obj['provider']}_{t_obj['queue']}_{change_ev['date']}"
            if c_key not in png_cache:
                prov_full = "ТОЕ (Місто/Обл.)" if t_obj["provider"] == "toe" else "УЗ (Залізниця)"
                png_cache[c_key] = render_schedule_png(
                    change_ev["slots"],
                    f"{prov_full} • Черга {t_obj['queue']}",
                    f"Графік на {change_ev['date']}",
                )
            _send_photo_to_bot(active_bot_token, uid, png_cache[c_key], combined_text, site_url)
        else:
            _send_to_bot(active_bot_token, uid, combined_text, site_url)


    d_uz_start = today_uz_obj or (out_days[-1] if out_days else None)
    d_toe_start = today_toe_obj or (out_toe_days[-1] if out_toe_days else None)
    new_last_update_id = handle_bot_starts(token_main, last_update_id, d_uz_start, d_toe_start, site_url, now)
    new_last_update_id_2 = handle_bot_starts(token_test, last_update_id_2, d_uz_start, d_toe_start, site_url, now)

    result = {
        "updated_at": now.isoformat(timespec="seconds"),
        "updated_str": now.strftime("%d.%m %H:%M"),
        "source_ok": source_ok,
        "fetch_info": status_info,
        "toe_ok": toe_ok,
        "toe_info": toe_status,
        "last_update_id": new_last_update_id,
        "last_update_id_2": new_last_update_id_2,
        "notified": notified[-300:],
        "days": out_days,
        "toe_days": out_toe_days,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()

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

UZ_URL = "https://www.uz.gov.ua/about/activity/electropostachannia/electro_consumers/temporary_shutdown/grafikiobmezhen/622368/"
UZ_TRANSLATE_URL = "https://www-uz-gov-ua.translate.goog/about/activity/electropostachannia/electro_consumers/temporary_shutdown/grafikiobmezhen/622368/?_x_tr_sl=uk&_x_tr_tl=en&_x_tr_hl=uk&_x_tr_pto=wapp"
TOE_WORKER_URL = "https://restless-water-6e66.365mibox.workers.dev"
FIREBASE_URL = "https://svitlo-12122-default-rtdb.europe-west1.firebasedatabase.app"
ADMIN_ID = "549556547"
DATA_FILE = "data.json"
TARGET_QUEUE = "6(1)"
KYIV_TZ = ZoneInfo("Europe/Kyiv")
MAX_ARCHIVE_DAYS = 30

MONTHS_UA = [
    "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
]

MONTHS_MAP = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4,
    "травня": 5, "червня": 6, "липня": 7, "серпня": 8,
    "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

ALL_QUEUES = [f"{q}({s})" for q in range(1, 7) for s in (1, 2)]
TOE_QUEUES = [f"{q}.{s}" for q in range(1, 7) for s in (1, 2)]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
    "Referer": "https://www.uz.gov.ua/",
}


class LegacySSLAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
        except Exception:
            pass
        self.poolmanager = PoolManager(
            num_pools=connections, maxsize=maxsize, block=block, ssl_context=ctx
        )


def make_session(legacy_ssl: bool = True) -> requests.Session:
    s = requests.Session()
    if legacy_ssl:
        s.mount("https://", LegacySSLAdapter())
        s.mount("http://", LegacySSLAdapter())
    return s


def decode_html(raw: bytes) -> str:
    for enc in ("utf-8", "windows-1251", "cp1251"):
        try:
            text = raw.decode(enc)
            low = text.lower()
            if "тернопільська" in low or "ternopil" in low or "години" in low or "черга" in low:
                return text
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def is_valid_uz_content(text: str) -> bool:
    if not text or len(text) < 500:
        return False
    low = text.lower()
    has_region = ("тернопільська" in low) or ("ternopil" in low)
    has_table = ("годин" in low) or ("черг" in low) or ("hour" in low) or ("queue" in low)
    return has_region and has_table


def get_ua_proxies(saved_proxies: list[str] | None = None) -> list[str]:
    proxies = []
    seen = set()

    def add_proxy(p: str, default_scheme: str = "http"):
        p = p.strip()
        if not p or p.startswith("#"):
            return
        if "://" not in p:
            p = f"{default_scheme}://{p}"
        if p.startswith("socks5://"):
            p = "socks5h://" + p[len("socks5://"):]
        if p not in seen:
            seen.add(p)
            proxies.append(p)

    for sp in saved_proxies or []:
        add_proxy(sp)

    try:
        r = requests.get(
            "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_geolocation/all.txt",
            timeout=10,
        )
        if r.status_code == 200:
            for line in r.text.splitlines():
                if "|UA|" in line or line.endswith("|UA"):
                    m = re.search(r"((?:https?|socks[45])://\d+\.\d+\.\d+\.\d+:\d+)", line)
                    if m:
                        add_proxy(m.group(1))
    except Exception:
        pass

    try:
        r = requests.get(
            "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/UA/data.txt",
            timeout=8,
        )
        if r.status_code == 200:
            for line in r.text.splitlines():
                add_proxy(line)
    except Exception:
        pass

    for proto, scheme in [("socks4", "socks4"), ("socks5", "socks5h"), ("http", "http")]:
        try:
            r = requests.get(
                f"https://api.proxyscrape.com/v2/?request=displayproxies&protocol={proto}&timeout=10000&country=UA",
                timeout=8,
            )
            if r.status_code == 200:
                for line in r.text.splitlines():
                    add_proxy(line, scheme)
        except Exception:
            pass

    return proxies[:240]


def fetch_via_proxy(proxy_url: str) -> str:
    try:
        s = make_session(legacy_ssl=True)
        resp = s.get(
            UZ_URL,
            headers=HEADERS,
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=9,
            verify=False,
        )
        if resp.status_code == 200:
            html = decode_html(resp.content)
            if is_valid_uz_content(html):
                return html
    except Exception:
        pass
    return ""


def fetch_content(ua_proxies: list[str] | None = None) -> tuple[str, str, str | None]:
    errors = []
    session = make_session(legacy_ssl=True)

    try:
        resp = session.get(UZ_URL, headers=HEADERS, timeout=10, verify=False)
        if resp.status_code == 200:
            html = decode_html(resp.content)
            if is_valid_uz_content(html):
                return html, "direct", None
            errors.append("direct:blocked")
        else:
            errors.append(f"direct:{resp.status_code}")
    except Exception as e:
        errors.append(f"direct:{type(e).__name__}")

    if ua_proxies is None:
        ua_proxies = get_ua_proxies()
    if ua_proxies:
        sorted_proxies = sorted(ua_proxies, key=lambda p: 0 if p.startswith("socks") else 1)
        executor = ThreadPoolExecutor(max_workers=40)
        futures = {executor.submit(fetch_via_proxy, p): p for p in sorted_proxies}
        try:
            for fut in as_completed(futures, timeout=22):
                html = fut.result()
                if html:
                    p_url = futures[fut]
                    p_used = p_url.split("://")[0]
                    executor.shutdown(wait=False, cancel_futures=True)
                    return html, f"ua_{p_used}", p_url
        except Exception:
            pass
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        errors.append(f"ua_proxies({len(sorted_proxies)}):0_ok")
    else:
        errors.append("ua_proxies:empty")

    try:
        r = session.get(UZ_TRANSLATE_URL, headers=HEADERS, timeout=15)
        if r.status_code == 200:
            html = decode_html(r.content)
            if is_valid_uz_content(html):
                return html, "gtranslate", None
        errors.append(f"gt:{r.status_code}")
    except Exception as e:
        errors.append(f"gt:{type(e).__name__}")

    for name, p_url in [
        ("allorigins", f"https://api.allorigins.win/get?url={quote(UZ_URL, safe='')}"),
        ("codetabs", f"https://api.codetabs.com/v1/proxy?quest={quote(UZ_URL, safe='')}"),
        ("corsproxy", f"https://corsproxy.io/?{quote(UZ_URL, safe='')}"),
    ]:
        try:
            r = session.get(p_url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=15)
            if r.status_code == 200:
                txt = r.json().get("contents", "") if name == "allorigins" else decode_html(r.content)
                if is_valid_uz_content(txt):
                    return txt, name, None
            errors.append(f"{name}:{r.status_code}")
        except Exception as e:
            errors.append(f"{name}:{type(e).__name__}")

    reason = ", ".join(errors[:5])
    print("Fetch failed:", reason)
    return "", reason, None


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


def extract_queues(cell_text: str) -> set[str]:
    low = cell_text.lower()
    if "без гпв" in low or "without" in low:
        return set()
    found = set()
    for q_num, subs in re.findall(r"([1-6])\s*\(([^)]+)\)", cell_text):
        for s in re.split(r"[,.;\s/]+", subs.strip()):
            if s in ("1", "2"):
                found.add(f"{q_num}({s})")
    return found


def build_slots_from_cell_lists(t_texts: list[str], q_texts: list[str]) -> dict[str, list[int]]:
    cols = min(len(t_texts), len(q_texts))
    if cols < 2:
        return {}
    slots_map = {q: [0] * 48 for q in ALL_QUEUES}
    found_any_time = False
    for i in range(1, cols):
        times = re.findall(r"(\d{1,2})[-:.](\d{2})", t_texts[i])
        if len(times) < 2:
            continue
        found_any_time = True
        s_idx = time_to_slot(int(times[0][0]), int(times[0][1]))
        e_idx = time_to_slot(int(times[1][0]), int(times[1][1]))
        if e_idx <= s_idx:
            continue
        for q in extract_queues(q_texts[i]):
            for idx in range(s_idx, min(e_idx, 48)):
                slots_map[q][idx] = 1
    return slots_map if found_any_time else {}


def parse_html_table(table) -> dict[str, list[int]]:
    rows = table.find_all("tr")
    time_row = None
    queue_row = None
    for tr in rows:
        txt = tr.get_text(" ", strip=True).lower()
        if ("годин" in txt or "hour" in txt) and time_row is None:
            time_row = tr
        elif ("черг" in txt or "queue" in txt) and queue_row is None:
            queue_row = tr
    if not time_row or not queue_row:
        return {}
    t_texts = [c.get_text(" ", strip=True) for c in time_row.find_all(["td", "th"])]
    q_texts = [c.get_text(" ", strip=True) for c in queue_row.find_all(["td", "th"])]
    return build_slots_from_cell_lists(t_texts, q_texts)


def parse_ternopil_html(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    body = soup.body or soup
    in_ternopil = False
    current_date = None
    parsed_days = []
    seen_dates = set()
    months_pattern = "|".join(MONTHS_MAP.keys())

    def flush_empty_day_if_needed():
        if current_date and current_date["date"] not in seen_dates:
            seen_dates.add(current_date["date"])
            parsed_days.append({
                "date": current_date["date"],
                "day": current_date["day"],
                "month": current_date["month"],
                "slots_map": {q: [0] * 48 for q in ALL_QUEUES},
            })

    for el in body.find_all(True):
        if el.find_parent("table"):
            continue
        if el.name == "table":
            if in_ternopil and current_date:
                slots_map = parse_html_table(el)
                if slots_map and current_date["date"] not in seen_dates:
                    seen_dates.add(current_date["date"])
                    parsed_days.append({
                        "date": current_date["date"],
                        "day": current_date["day"],
                        "month": current_date["month"],
                        "slots_map": slots_map,
                    })
            continue

        txt = " ".join(el.get_text(" ", strip=True).split())
        if not txt or len(txt) > 120:
            continue
        low = txt.lower()

        if "тернопільська область" in low or "ternopil region" in low or "ternopil oblast" in low:
            in_ternopil = True
            continue

        if in_ternopil:
            if (
                "перелік адрес" in low
                or "list of addresses" in low
                or ("область" in low and "тернопільська" not in low)
                or (("region" in low or "oblast" in low) and "ternopil" not in low)
            ):
                flush_empty_day_if_needed()
                in_ternopil = False
                continue

            m = re.search(rf"\b(\d{{1,2}})\s+({months_pattern})\b", low)
            if not m:
                m2 = re.search(rf"\b({months_pattern})\s+(\d{{1,2}})\b", low)
                if m2 and len(txt) <= 45:
                    flush_empty_day_if_needed()
                    month_num = MONTHS_MAP[m2.group(1)]
                    day_num = int(m2.group(2))
                    current_date = {
                        "date": f"{day_num} {MONTHS_UA[month_num - 1]}",
                        "day": day_num,
                        "month": month_num,
                    }
            elif len(txt) <= 45:
                flush_empty_day_if_needed()
                day_num = int(m.group(1))
                month_num = MONTHS_MAP[m.group(2)]
                current_date = {
                    "date": f"{day_num} {MONTHS_UA[month_num - 1]}",
                    "day": day_num,
                    "month": month_num,
                }

    if in_ternopil:
        flush_empty_day_if_needed()

    return parsed_days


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
            if not uid_str.isdigit() or uid_str == ADMIN_ID:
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

    ua_pool = get_ua_proxies(prev_data.get("working_toe_proxies"))
    raw_content, status_info, _ = fetch_content(ua_pool)
    parsed = parse_ternopil_html(raw_content) if raw_content else []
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

            for q in ALL_QUEUES:
                cur = item["slots_map"][q]
                base = old_queues.get(q, {}).get("baseline")
                if not base or len(base) != 48:
                    base = list(cur)
                queues_out[q] = {"baseline": base, "current": cur}

            new_61 = queues_out[TARGET_QUEUE]["current"]
            old_61 = old_queues.get(TARGET_QUEUE, {}).get("current")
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
                    if 36 <= diff <= 65:
                        n_key = f"u_{uid}_{prov}_{q}_{today_label}_{ev_type}_{t_str}_1h"
                        if n_key not in notified:
                            notified.append(n_key)
                            push_user_event(uid, tab, today_label, build_reminder_text("1h", ev_type, diff, t_str, t_lbl), cur_q, is_change=False)
                    elif 3 <= diff <= 35:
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

    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        test_msg = (
            f"🧪 <b>Тест УЗ / ТОЕ виконано</b>\n"
            f"• УЗ: {'✅ ' + status_info if source_ok else '⚠️ кеш (' + status_info + ')'}\n"
            f"• ТОЕ: {'✅ ' + toe_status if toe_ok else '⚠️ кеш (' + toe_status + ')'}\n"
            f"• Активних підписників бота: <b>{len(audience)}</b>"
        )
        sample_day = today_uz_obj or (out_days[-1] if out_days else None)
        if sample_day and TARGET_QUEUE in sample_day.get("queues", {}):
            png_test = render_schedule_png(
                sample_day["queues"][TARGET_QUEUE]["current"],
                f"УЗ (Залізниця) • Черга {TARGET_QUEUE}",
                f"Графік на {sample_day['date']}",
            )
            _send_photo_to_bot(active_bot_token, ADMIN_ID, png_test, test_msg, site_url)
        else:
            _send_to_bot(active_bot_token, ADMIN_ID, test_msg, site_url)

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

#!/usr/bin/env python3
"""
香港賽馬會 (HKJC) 現存馬匹資料庫全自動爬蟲 (hkjc_active_horses_scraper.py)

功能：
1. 從 HKJC 官方中文「馬匹資料」索引頁 (SelectHorse.aspx / SelectHorsebyChar.aspx)
   自動收集所有現存現役馬匹之 HorseId 與連結。
2. 逐匹讀取官方馬匹詳細頁面 (horse?HorseId=...)，擷取：
   - 馬名、烙號、HorseId、出生地/產地、馬齡、毛色、性別、進口類別
   - 練馬師、馬主、駐紮地 (香港/從化)
   - 目前評分、季初評分
   - 父系、母系、外祖父
   - 季內獎金、總獎金、冠-亞-季-總出賽次數
   - 進口日期、馬會官方頁面連結
3. 支援增量每日更新模式（保留既有資料、優先更新新馬與已變動馬匹），亦支援 --refresh-all 全量重抓。
4. 輸出結構化 JSON 至 data/active_horses.json，供「勝慾強」網頁系統「現存馬匹」專頁直接讀取。

安裝依賴（首次執行一次）：
  pip install playwright beautifulsoup4
  playwright install chromium

執行方式：
  python3 hkjc_active_horses_scraper.py --out data/active_horses.json
  python3 hkjc_active_horses_scraper.py --refresh-all --out data/active_horses.json
  python3 hkjc_active_horses_scraper.py --limit 50 --out data/active_horses.json  # 測試前 50 匹
"""

import argparse
import datetime as dt
import json
import os
import re
import string
import sys
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, parse_qs, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

BASE_URL = "https://racing.hkjc.com"
SELECT_HORSE_URL = "https://racing.hkjc.com/zh-hk/local/information/selecthorse"
SELECT_BY_CHAR_URL = "https://racing.hkjc.com/zh-hk/local/information/selecthorsebychar?ordertype={char}"
CHINESE_BUCKETS = [
    ("未命名馬匹", "UN"),
    ("二字馬", "2"),
    ("三字馬", "3"),
    ("四字馬", "4"),
]
HORSE_PROFILE_URL = "https://racing.hkjc.com/zh-hk/local/information/horse?HorseId={horse_id}"
HORSE_PROFILE_CLASSIC_URL = "https://racing.hkjc.com/racing/information/Chinese/Horse/Horse.aspx?HorseId={horse_id}"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def now_hkt_iso() -> str:
    hkt = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(hkt).strftime("%Y-%m-%d %H:%M:%S+08:00")


def clean_text(val: Optional[str]) -> str:
    if not val:
        return ""
    return re.sub(r"\s+", " ", val.replace("\xa0", " ")).strip()


def parse_int(val: str) -> Optional[int]:
    m = re.search(r"-?\d+", (val or "").replace(",", ""))
    return int(m.group(0)) if m else None


def parse_money(val: str) -> Optional[int]:
    s = (val or "").replace("$", "").replace(",", "").replace("港元", "").strip()
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def parse_record(val: str) -> Dict[str, Optional[int]]:
    """Parse HKJC career record string like '3-2-1-12' -> {wins, seconds, thirds, starts}."""
    s = clean_text(val)
    parts = re.findall(r"\d+", s)
    if len(parts) >= 4:
        return {
            "wins": int(parts[0]),
            "seconds": int(parts[1]),
            "thirds": int(parts[2]),
            "starts": int(parts[3]),
        }
    return {"wins": 0, "seconds": 0, "thirds": 0, "starts": 0}


def extract_horse_id_from_href(href: str) -> str:
    if not href:
        return ""
    m = re.search(r"HorseId=([A-Za-z0-9_]+)", href, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    try:
        qs = parse_qs(urlparse(href).query)
        for k, v in qs.items():
            if k.lower() == "horseid" and v:
                return v[0].strip()
    except Exception:
        pass
    return ""


def collect_active_horse_index(page, delay: float = 0.8) -> List[Dict[str, str]]:
    """Collect all active HorseId + name pairs from the new HKJC zh-hk selecthorse pages."""
    found: Dict[str, Dict[str, str]] = {}

    def harvest_from_html(html: str):
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            hid = extract_horse_id_from_href(href)
            if not hid:
                continue
            name_text = clean_text(a.get_text(" ", strip=True))
            if not name_text or len(name_text) > 40:
                continue
            brand_m = re.search(r"\(([A-Z]\d{3})\)", name_text)
            brand = brand_m.group(1) if brand_m else hid.split("_")[-1]
            # Strip trailing brandNo e.g. (H365) or rating e.g. (125)
            clean_name = re.sub(r"\s*\((?:[A-Z]\d{3}|\d{1,3})\)\s*$", "", name_text).strip()
            if hid not in found:
                found[hid] = {
                    "horseId": hid,
                    "name": clean_name or name_text,
                    "brandNo": brand,
                }

    def harvest_category_links(html: str) -> List[Tuple[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        links: List[Tuple[str, str]] = []
        seen_urls = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            txt = clean_text(a.get_text(" ", strip=True))
            if "selecthorsebychar" in href.lower() and any(label in txt for label, _ in CHINESE_BUCKETS):
                full_url = urljoin(BASE_URL, href)
                if full_url not in seen_urls:
                    seen_urls.add(full_url)
                    links.append((txt, full_url))
        return links

    # Step 1: Load new zh-hk main SelectHorse index page
    print(f"[Index] 讀取索引頁: {SELECT_HORSE_URL}")
    cat_links: List[Tuple[str, str]] = []
    try:
        page.goto(SELECT_HORSE_URL, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1500)
        html = page.content()
        harvest_from_html(html)
        cat_links = harvest_category_links(html)
    except Exception as exc:
        print(f"[Index] 主索引頁讀取警告: {exc}")

    # Step 2: Visit discovered category links (or fallback to standard Chinese buckets)
    if cat_links:
        print(f"[Index] 偵測到 {len(cat_links)} 個中文馬名分類連結")
        for label, url in cat_links:
            try:
                page.goto(url, wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(int(delay * 1000))
                before = len(found)
                harvest_from_html(page.content())
                added = len(found) - before
                print(f"  [Index {label}] 新增 {added} 匹 (累計 {len(found)} 匹)")
            except PlaywrightTimeoutError:
                print(f"  [Index {label}] 逾時，略過")
            except Exception as exc:
                print(f"  [Index {label}] 錯誤: {exc}")
    else:
        print("[Index] 未偵測到分類連結，改用點擊 / ordertype 備援模式")
        for label, code in CHINESE_BUCKETS:
            added = 0
            before = len(found)
            try:
                page.goto(SELECT_HORSE_URL, wait_until="networkidle", timeout=30000)
                loc = page.get_by_text(label, exact=True).first
                if loc.count() > 0:
                    loc.click(timeout=10000)
                    page.wait_for_load_state("networkidle", timeout=20000)
                    page.wait_for_timeout(int(delay * 1000))
                    harvest_from_html(page.content())
                    added = len(found) - before
            except Exception:
                pass
            if added == 0:
                try:
                    url = SELECT_BY_CHAR_URL.format(char=code)
                    page.goto(url, wait_until="networkidle", timeout=30000)
                    page.wait_for_timeout(int(delay * 1000))
                    harvest_from_html(page.content())
                    added = len(found) - before
                except Exception as exc:
                    print(f"  [Index {label}/{code}] 錯誤: {exc}")
            print(f"  [Index {label}] 新增 {added} 匹 (累計 {len(found)} 匹)")

    # Step 3: Extra fallback - classic selecthorsebychar Chinese buckets if still 0
    if not found:
        print("[Index] 嘗試舊版中文分類網址備援...")
        for label, code in CHINESE_BUCKETS:
            url = f"https://racing.hkjc.com/racing/information/Chinese/Horse/SelectHorsebyChar.aspx?ordertype={code}"
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(int(delay * 1000))
                before = len(found)
                harvest_from_html(page.content())
                added = len(found) - before
                print(f"  [Fallback {label}/{code}] 新增 {added} 匹 (累計 {len(found)} 匹)")
            except Exception as exc:
                print(f"  [Fallback {label}/{code}] 錯誤: {exc}")

    result = sorted(found.values(), key=lambda x: (x.get("brandNo", ""), x.get("horseId", "")))
    print(f"[Index] 共收集 {len(result)} 匹現存馬匹索引")
    return result

def parse_horse_profile(html: str, horse_id: str, fallback_name: str = "", fallback_brand: str = "") -> Dict:
    """Parse HKJC Chinese horse profile HTML into structured dict."""
    soup = BeautifulSoup(html, "html.parser")

    name = fallback_name
    brand_no = fallback_brand or horse_id.split("_")[-1]

    # Title / Heading e.g. "同得寶 (H365)"
    title_span = soup.find("span", class_=re.compile(r"title_text", re.I))
    if title_span:
        raw_title = clean_text(title_span.get_text(" ", strip=True))
        m_brand = re.search(r"\(([A-Z]\d{3})\)", raw_title)
        if m_brand:
            brand_no = m_brand.group(1)
        clean_title = re.sub(r"\s*\([A-Z]\d{3}\)\s*", "", raw_title).strip()
        if clean_title:
            name = clean_title
    elif soup.title:
        t = clean_text(soup.title.get_text())
        t = t.split("-")[0].strip()
        if t and "馬匹資料" not in t:
            name = t

    # Extract key-value pairs from profile tables
    kv: Dict[str, str] = {}
    for table in soup.find_all("table"):
        cls = " ".join(table.get("class") or [])
        if "bigborder" in cls.lower():
            continue
        for tr in table.find_all("tr"):
            tds = [clean_text(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if len(tds) >= 3 and tds[1] in (":", "："):
                kv[tds[0]] = tds[2]
            elif len(tds) >= 2:
                k = tds[0].rstrip(":：").strip()
                v = tds[1].lstrip(":：").strip()
                if k and v and len(k) <= 20:
                    kv[k] = v

    def get_kv(*keys: str) -> str:
        for k in keys:
            for existing_k, existing_v in kv.items():
                if k in existing_k:
                    return existing_v
        return ""

    # Origin / Age e.g. "澳洲 / 5"
    origin_age = get_kv("出生地 / 馬齡", "出生地", "產地 / 馬齡")
    country = ""
    age: Optional[int] = None
    if "/" in origin_age:
        parts = [p.strip() for p in origin_age.split("/", 1)]
        country = parts[0]
        age = parse_int(parts[1])
    else:
        country = origin_age

    # Colour / Sex e.g. "棗 / 閹"
    colour_sex = get_kv("毛色 / 性別", "毛色")
    colour = ""
    sex = ""
    if "/" in colour_sex:
        parts = [p.strip() for p in colour_sex.split("/", 1)]
        colour = parts[0]
        sex = parts[1]
    else:
        colour = colour_sex

    import_type = get_kv("進口類別")
    season_prize_raw = get_kv("今季獎金")
    total_prize_raw = get_kv("總獎金")
    record_raw = get_kv("冠-亞-季-總出賽次數", "冠-亞-季-總出賽")
    location_raw = get_kv("現在位置", "到達日期")
    trainer = get_kv("練馬師")
    owner = get_kv("馬主")
    rating_raw = get_kv("現時評分", "目前評分")
    start_rating_raw = get_kv("季初評分")
    sire = get_kv("父系")
    dam = get_kv("母系")
    damsire = get_kv("外祖父")
    import_date = ""
    if "(" in location_raw and ")" in location_raw:
        m_date = re.search(r"(\d{2}/\d{2}/\d{4})", location_raw)
        if m_date:
            import_date = m_date.group(1)

    # Status heuristic
    status = "現役"
    page_text = soup.get_text(" ", strip=True)
    if "已退役" in page_text or "退役" in location_raw:
        status = "已退役"
    elif "取消登記" in page_text:
        status = "已取消登記"

    return {
        "horseId": horse_id,
        "name": name,
        "brandNo": brand_no,
        "country": country,
        "age": age,
        "colour": colour,
        "sex": sex,
        "importType": import_type,
        "seasonPrize": parse_money(season_prize_raw) or 0,
        "seasonPrizeText": season_prize_raw,
        "totalPrize": parse_money(total_prize_raw) or 0,
        "totalPrizeText": total_prize_raw,
        "careerRecord": parse_record(record_raw),
        "careerRecordText": record_raw,
        "location": location_raw,
        "trainer": trainer,
        "owner": owner,
        "rating": parse_int(rating_raw),
        "startSeasonRating": parse_int(start_rating_raw),
        "sire": sire,
        "dam": dam,
        "damsire": damsire,
        "importDate": import_date,
        "status": status,
        "profileUrl": HORSE_PROFILE_URL.format(horse_id=horse_id),
        "updatedAt": now_hkt_iso(),
    }


def load_existing(out_path: str) -> Dict[str, Dict]:
    if not os.path.exists(out_path):
        return {}
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        horses = payload.get("horses", [])
        return {h["horseId"]: h for h in horses if isinstance(h, dict) and h.get("horseId")}
    except Exception as exc:
        print(f"[Cache] 讀取既有檔案失敗 ({exc})，將重新建立")
        return {}


def save_output(out_path: str, horses_map: Dict[str, Dict]):
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    horses_list = sorted(
        horses_map.values(),
        key=lambda h: (-(h.get("rating") if h.get("rating") is not None else -999), h.get("brandNo") or ""),
    )
    payload = {
        "schemaVersion": "1.0",
        "source": "HKJC Official Horse Profile (racing.hkjc.com)",
        "updatedAt": now_hkt_iso(),
        "totalCount": len(horses_list),
        "horses": horses_list,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[Saved] 已寫入 {len(horses_list)} 匹馬匹資料 -> {out_path}")


def main():
    parser = argparse.ArgumentParser(description="HKJC Active Horses Scraper -> data/active_horses.json")
    parser.add_argument("--out", default="data/active_horses.json", help="Output JSON path")
    parser.add_argument("--refresh-all", action="store_true", help="Force re-fetch all horses ignoring cache")
    parser.add_argument("--max-age-hours", type=int, default=20, help="Skip horses updated within N hours")
    parser.add_argument("--delay", type=float, default=0.35, help="Delay between profile requests (seconds)")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of horses to scrape (0 = all)")
    args = parser.parse_args()

    existing_map = {} if args.refresh_all else load_existing(args.out)
    print(f"[Start] 載入既有快取 {len(existing_map)} 匹")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="zh-HK",
            timezone_id="Asia/Hong_Kong",
        )
        page = context.new_page()

        index_list = collect_active_horse_index(page, delay=max(0.4, args.delay))
        if not index_list:
            print("[Error] 未能取得馬匹索引列表，保留原有資料不覆寫。")
            browser.close()
            sys.exit(1)

        if args.limit > 0:
            index_list = index_list[: args.limit]

        # Track active horseIds to keep only current active horses
        active_ids = {item["horseId"] for item in index_list}
        result_map: Dict[str, Dict] = {}

        now_ts = time.time()
        fetched_count = 0
        skipped_count = 0

        for i, item in enumerate(index_list, 1):
            hid = item["horseId"]
            cached = existing_map.get(hid)

            # Incremental skip if recently updated
            if cached and not args.refresh_all and cached.get("updatedAt"):
                try:
                    ts_str = cached["updatedAt"].replace("+08:00", "")
                    updated_dt = dt.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                    # Compare naive HKT
                    now_hkt = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(tzinfo=None)
                    age_hours = (now_hkt - updated_dt).total_seconds() / 3600.0
                    if age_hours < args.max_age_hours and cached.get("trainer"):
                        result_map[hid] = cached
                        skipped_count += 1
                        continue
                except Exception:
                    pass

            profile_url = HORSE_PROFILE_CLASSIC_URL.format(horse_id=hid)
            success = False
            for attempt in range(2):
                try:
                    page.goto(profile_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(int(args.delay * 1000))
                    html = page.content()
                    data = parse_horse_profile(
                        html,
                        horse_id=hid,
                        fallback_name=item.get("name", ""),
                        fallback_brand=item.get("brandNo", ""),
                    )
                    result_map[hid] = data
                    fetched_count += 1
                    success = True
                    if fetched_count % 25 == 0 or i == len(index_list):
                        print(f"  [{i}/{len(index_list)}] 已更新 {fetched_count} / 略過快取 {skipped_count} — 最新: {data['name']} ({data['brandNo']}) {data['trainer']} 評分:{data['rating']}")
                    break
                except Exception as exc:
                    if attempt == 0:
                        time.sleep(1.0)
                    else:
                        print(f"  [{i}/{len(index_list)}] 失敗 {hid} ({item.get('name')}): {exc}")
                        if cached:
                            result_map[hid] = cached

            # Checkpoint save every 100 updated horses
            if success and fetched_count > 0 and fetched_count % 100 == 0:
                save_output(args.out, result_map)

        browser.close()

    # Keep only active horses from index
    final_map = {hid: data for hid, data in result_map.items() if hid in active_ids}
    save_output(args.out, final_map)
    print(f"[Done] 完成！現役馬匹總數: {len(final_map)} | 新抓取: {fetched_count} | 沿用快取: {skipped_count}")


if __name__ == "__main__":
    main()
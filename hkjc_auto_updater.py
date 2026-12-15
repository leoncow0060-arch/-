#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
香港賽馬會 (HKJC) 跨賽日排位表與21日晨操全自動更新器 (hkjc_auto_updater.py)
支援直接以 Playwright 無頭瀏覽器渲染馬會動態頁面，並輸出本系統可直接讀取之 data/race_days.json。

安裝依賴（首次執行一次）：
  pip install playwright beautifulsoup4
  playwright install chromium

執行方式：
  python3 hkjc_auto_updater.py --auto --out data/race_days.json
  python3 hkjc_auto_updater.py --date 2026/12/06 --venue ST --out data/race_days.json
"""
import argparse
import json
import os
import re
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

HKT = timezone(timedelta(hours=8))

def parse_trackwork_map(tw_html):
    soup = BeautifulSoup(tw_html or "", "html.parser")
    tw_map = {}
    for tr in soup.select("table tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if len(tds) < 4 or not re.fullmatch(r"\d{1,2}", tds[0]):
            continue
        no = int(tds[0])
        if no in tw_map:
            continue
        name_cell = re.sub(r"\s+", " ", tds[1]).strip() if len(tds) > 1 else ""
        h_name = re.sub(r"\s*\([A-Z]\d+\).*$", "", name_cell.split("·")[0]).strip()
        gallops = []
        raw_fast = tds[3] if len(tds) > 3 else ""
        for m in re.finditer(r"(\d{2}/\d{2}):\s*([^\d]+?)\s+((?:\d{2}\.\d\s*)+)\(([\d.:]+)\)\s*\(([^)]+)\)(?:\s*([^\d/]{2,14}))?", raw_fast):
            dt_s, trk, splits_s, tot_s, rider, partner = m.groups()
            splits = [float(x) for x in splits_s.strip().split() if x]
            if not splits:
                continue
            s2 = splits[-1]
            s1 = splits[-2] if len(splits) >= 2 else s2
            partner_clean = (partner or "").strip()
            is_pair = bool(partner_clean) and not partner_clean.startswith("第")
            gallops.append({
                "date": dt_s, "rawDate": dt_s, "in14d": True,
                "type": "拍跳" if is_pair else "單跳", "isPair": is_pair,
                "track": trk.strip(), "venue": trk.strip(), "partner": partner_clean if is_pair else "",
                "splits": splits, "splitsDisplay": f"{tot_s}s (" + " / ".join(f"{x:.1f}s" for x in splits) + ")",
                "sec1": s1, "sec2": s2, "fastestSingle": min(splits),
                "total2Sec": round(s1 + s2, 2) if len(splits) >= 2 else s2, "totalRaw": tot_s,
                "rider": rider.strip(), "note": f"官方{'拍跳' if is_pair else '單跳'}紀錄", "riderRole": "workRider"
            })
        tw_map[no] = gallops
        if h_name:
            tw_map[f"name:{h_name}"] = gallops
    return tw_map

def parse_racecard_html(rc_html, tw_html, race_no, date_iso):
    soup = BeautifulSoup(rc_html or "", "html.parser")
    for tag in soup.select("script, style, nav, footer"):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    m_hdr = re.search(rf"第\s*{race_no}\s*場\s*(?:[-—:：]|.{{0,40}}(?:米|班|賽))", text)
    scope = text[m_hdr.start():m_hdr.start() + 420] if m_hdr else text
    m_time = re.search(r"\b([012]?\d:[0-5]\d)\b", scope)
    m_dist = re.search(r"(1000|1200|1400|1600|1650|1800|2000|2200|2400)\s*米", scope)
    m_cls = re.search(r"(第[一二三四五]班|國際[一二三]級賽|香港[一二三]級賽|新馬賽)", scope)
    m_trk = re.search(r"(草地[^,，\s]*賽道|全天候跑道)", scope)
    post_time = m_time.group(1) if m_time else ""
    distance = f"{m_dist.group(1)}米" if m_dist else "1200米"
    class_text = m_cls.group(1) if m_cls else "讓賽"
    track = m_trk.group(1) if m_trk else "草地"
    tw_map = parse_trackwork_map(tw_html)

    horses = []
    for tbl in soup.find_all("table"):
        if tbl.find("table"):
            continue
        rows = tbl.find_all("tr")
        if len(rows) < 2:
            continue
        header_row_idx = -1
        headers = []
        for r_idx, r in enumerate(rows[:3]):
            cells = [re.sub(r"\s+", "", c.get_text(" ", strip=True)) for c in r.find_all(["th", "td"])]
            if any(k in c for c in cells for k in ["馬匹編號", "馬號"]) and any("馬名" in c for c in cells) and any("檔位" in c for c in cells):
                header_row_idx = r_idx
                headers = cells
                break
        if header_row_idx < 0:
            continue
        def col_idx(keys, excludes=()):
            for k in keys:
                for idx, h in enumerate(headers):
                    if h == k:
                        return idx
            for k in keys:
                for idx, h in enumerate(headers):
                    if k in h and not any(ex in h for ex in excludes):
                        return idx
            return -1
        i_no = col_idx(["馬匹編號", "馬號", "編號"])
        i_form = col_idx(["6次近績", "近績"])
        i_name = col_idx(["馬名"])
        i_code = col_idx(["烙號", "馬匹烙號"])
        i_wt = col_idx(["負磅", "實際負磅"])
        i_jock = col_idx(["騎師", "鞍上人"])
        i_draw = col_idx(["檔位", "排位"])
        i_tr = col_idx(["練馬師"])
        i_rt = col_idx(["評分"], ("+/-", "國際", "增減"))
        i_bw = col_idx(["排位體重", "體重"], ("+/-", "增減"))
        i_bt = col_idx(["最佳時間"])
        i_age = col_idx(["馬齡"])
        i_days = col_idx(["上賽距今日數", "距今日數"])
        i_gear = col_idx(["配備"])
        if i_no < 0 or i_name < 0 or i_draw < 0 or i_wt < 0:
            continue
        for tr in rows[header_row_idx + 1:]:
            tds = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
            if len(tds) < 6 or i_no >= len(tds) or not re.fullmatch(r"\d{1,2}", tds[i_no]):
                continue
            no = int(tds[i_no])
            if no < 1 or no > 14 or any(h["no"] == no for h in horses):
                continue
            draw_raw = tds[i_draw] if 0 <= i_draw < len(tds) else ""
            jock = tds[i_jock] if 0 <= i_jock < len(tds) else "-"
            if "退出" in draw_raw or "退出" in jock:
                continue
            draw_digits = re.sub(r"\D", "", draw_raw)
            if not draw_digits:
                continue
            draw = int(draw_digits)
            if draw < 1 or draw > 14:
                continue
            name = tds[i_name] if 0 <= i_name < len(tds) else f"馬匹{no}"
            code = tds[i_code] if 0 <= i_code < len(tds) else ""
            full_name = f"{name} ({code})" if code and code not in name and re.fullmatch(r"[A-Z]\d{3}", code) else name
            wt = int(re.sub(r"\D", "", tds[i_wt]) or 125) if 0 <= i_wt < len(tds) else 125
            rt = int(re.sub(r"\D", "", tds[i_rt]) or 50) if 0 <= i_rt < len(tds) else 50
            bw_digits = re.sub(r"\D", "", tds[i_bw]) if 0 <= i_bw < len(tds) else ""
            bw = int(bw_digits) if bw_digits else None
            age_digits = re.sub(r"\D", "", tds[i_age]) if 0 <= i_age < len(tds) else ""
            age = int(age_digits) if age_digits else 4
            tr_name = tds[i_tr] if 0 <= i_tr < len(tds) else "-"
            bt = (tds[i_bt] if 0 <= i_bt < len(tds) else "").replace(".", ":", 1)
            form = (tds[i_form] if 0 <= i_form < len(tds) else "").replace("/", "-")
            days_raw = re.sub(r"\D", "", tds[i_days]) if 0 <= i_days < len(tds) else ""
            days_since = int(days_raw) if days_raw else None
            gear = tds[i_gear] if 0 <= i_gear < len(tds) else "-"
            clean_h_name = re.sub(r"\s*\([A-Z]\d+\)\s*", "", name).strip()
            gallops = tw_map.get(f"name:{clean_h_name}") or tw_map.get(no, [])
            j_clean = re.sub(r"\([^)]*\)", "", jock).strip()
            j_fast = j_pair = t_fast = t_pair = a_fast = a_pair = 0
            for g in gallops:
                r_str = str(g.get("rider", ""))
                if "副練" in r_str:
                    g["riderRole"] = "asstTrainer"; a_fast += 1; a_pair += (1 if g.get("isPair") else 0)
                elif "練馬師" in r_str or (tr_name and tr_name != "-" and tr_name in r_str):
                    g["riderRole"] = "trainer"; t_fast += 1; t_pair += (1 if g.get("isPair") else 0)
                elif j_clean and j_clean in r_str:
                    g["riderRole"] = "jockey"; j_fast += 1; j_pair += (1 if g.get("isPair") else 0)
                elif "助手" in r_str:
                    g["riderRole"] = "assistant"
                else:
                    g["riderRole"] = "otherJockey"
            run_style = "前領" if draw <= 4 else ("居中" if draw <= 9 else "留後")
            horses.append({
                "no": no, "name": full_name, "weight": wt, "overweight": "", "draw": draw,
                "rating": rt, "ratingDiff": "", "bodyWeight": bw, "bodyWeightDiff": "",
                "bestTime": bt if ":" in bt else "", "age": age, "gear": gear or "-",
                "priorityNote": "正選", "runningStyle": run_style,
                "styleNote": f"馬會 {date_iso} 自動同步 ({tr_name}廄)",
                "recentForm": form or "-", "daysSinceLastRun": days_since, "lastRaceDate": "",
                "isQuickUnder8d": days_since is not None and days_since < 15,
                "isQuickBackup14d": days_since is not None and days_since < 15,
                "sameDistRuns": [{"date": f"同程最佳 ({distance})", "weight": wt, "time": bt}] if ":" in bt else [],
                "jockey": {"name": jock, "pairCount14d": j_pair, "fastCount14d": j_fast, "count14d": j_fast},
                "trainer": {"name": tr_name, "pairCount14d": t_pair, "fastCount14d": t_fast, "count14d": t_fast},
                "asstTrainer": {"name": f"{tr_name}副練", "pairCount14d": a_pair, "fastCount14d": a_fast, "count14d": a_fast},
                "riderSummaryNote": f"官方21日快跳{len(gallops)}課（騎師{j_fast}次 / 練馬師{t_fast}次 / 副練{a_fast}次）",
                "trotsSummary": [f"馬會 {date_iso} 官方排位：{draw}檔 ｜ 負{wt}磅 ｜ 評分{rt}分 ｜ 騎師：{jock} ｜ 練馬師：{tr_name}"],
                "gallops14d": gallops
            })
        if horses:
            break
    return {
        "raceNo": race_no, "postTime": post_time,
        "name": f"{class_text} {distance} 第{race_no}場",
        "classText": class_text, "distance": distance, "track": track, "horses": horses
    }

def main():
    parser = argparse.ArgumentParser(description="HKJC Auto Updater -> data/race_days.json")
    parser.add_argument("--auto", action="store_true", help="Auto-detect latest HKJC race day")
    parser.add_argument("--date", default="", help="Race date YYYY/MM/DD")
    parser.add_argument("--venue", default="", choices=["", "ST", "HV"], help="ST or HV")
    parser.add_argument("--out", default="data/race_days.json", help="Output JSON path")
    args = parser.parse_args()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="zh-HK", user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

        def load_racecard_html(url):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                try:
                    page.wait_for_function("() => document.body && (document.body.innerText.includes('馬匹編號') || document.body.innerText.includes('馬號'))", timeout=18000)
                    page.wait_for_timeout(1200)
                except Exception:
                    try:
                        page.wait_for_selector("table", timeout=6000)
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass
                return page.content()
            except Exception as e:
                print(f"[!] 載入頁面失敗 {url}: {e}")
                return ""

        html0 = load_racecard_html("https://racing.hkjc.com/zh-hk/local/information/racecard")
        date_str = args.date
        venue = args.venue

        if not date_str:
            m_d = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", html0)
            if m_d and ("馬匹編號" in html0 or "馬號" in html0):
                date_str = f"{m_d.group(1)}/{int(m_d.group(2)):02d}/{int(m_d.group(3)):02d}"
            else:
                # 主動探測未來 0~7 天 (HV / ST) 的已公布排位賽日
                now_hkt = datetime.now(HKT)
                for offset in range(0, 8):
                    cand_d = (now_hkt + timedelta(days=offset)).strftime("%Y/%m/%d")
                    y, m, d = cand_d.split("/")
                    date_cn_pat = rf"{y}\s*年\s*0?{int(m)}\s*月\s*0?{int(d)}\s*日"
                    for cand_v in ("HV", "ST"):
                        probe_url = f"https://racing.hkjc.com/zh-hk/local/information/racecard?racedate={cand_d}&Racecourse={cand_v}&RaceNo=1"
                        probe_html = load_racecard_html(probe_url)
                        if ("馬匹編號" in probe_html or "馬號" in probe_html) and ("檔位" in probe_html) and (cand_d in probe_html or re.search(date_cn_pat, probe_html)):
                            probe_obj = parse_racecard_html(probe_html, "", 1, cand_d.replace("/", "-"))
                            if probe_obj.get("horses"):
                                date_str = cand_d
                                if not venue:
                                    venue = cand_v
                                html0 = probe_html
                                print(f"[*] 探測到有效排位賽日：{date_str} ({venue})")
                                break
                    if date_str:
                        break
                if not date_str:
                    date_str = now_hkt.strftime("%Y/%m/%d")

        if not venue:
            soup0 = BeautifulSoup(html0, "html.parser")
            for tag in soup0.select("script, style, nav, footer"):
                tag.decompose()
            body0 = soup0.get_text(" ", strip=True)
            if re.search(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日.{0,35}跑馬地", body0):
                venue = "HV"
            elif re.search(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日.{0,35}沙田", body0):
                venue = "ST"
            else:
                m_v = re.search(r"Racecourse=(ST|HV)", page.url + " " + html0, re.I)
                venue = m_v.group(1).upper() if m_v else "ST"

        race_nums = [int(x) for x in re.findall(r"RaceNo=(\d{1,2})", html0, re.I) if 1 <= int(x) <= 14]
        max_rno = max(race_nums) if race_nums and max(race_nums) >= 8 else 12
        date_iso = date_str.replace("/", "-")
        print(f"[*] 抓取賽馬日：{date_iso} ({venue})，預計最多 {max_rno} 場")
        races = []
        for rno in range(1, max_rno + 1):
            rc_url = f"https://racing.hkjc.com/zh-hk/local/information/racecard?racedate={date_str}&Racecourse={venue}&RaceNo={rno}"
            tw_url = f"https://racing.hkjc.com/zh-hk/local/information/localtrackwork?racedate={date_str}&Racecourse={venue}&RaceNo={rno}"
            rc_html = load_racecard_html(rc_url)
            if "馬匹編號" not in rc_html and "馬號" not in rc_html:
                break
            page.goto(tw_url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector("table", timeout=12000)
                page.wait_for_timeout(800)
            except Exception:
                pass
            tw_html = page.content()
            race_obj = parse_racecard_html(rc_html, tw_html, rno, date_iso)
            if not race_obj["horses"]:
                break
            races.append(race_obj)
            print(f"  -> 第 {rno} 場完成（{len(race_obj['horses'])} 駒）")

        # 同步抓取馬會官方速勢能量 (SpeedPRO JSON API)
        speed_pro_for_day = {}
        try:
            import urllib.request as _ur
            _sp_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            _idx_req = _ur.Request("https://consvc.hkjc.com/-/media/Sites/JCRW/SpeedPro/current/sg_index", headers=_sp_headers)
            _idx_data = json.loads(_ur.urlopen(_idx_req, timeout=15).read().decode("utf-8-sig"))
            _sp_racedate = str(_idx_data.get("racedate", ""))
            _target_dmy = "/".join(reversed(date_str.split("/")))
            if _target_dmy in _sp_racedate:
                _fit_map = {"3": "極佳", "2": "佳", "1": "穩", "0": "平", "-1": "弱"}
                for race_obj in races:
                    rno = race_obj["raceNo"]
                    try:
                        _r_req = _ur.Request(f"https://consvc.hkjc.com/-/media/Sites/JCRW/SpeedPro/current/sg_race_{rno}", headers=_sp_headers)
                        _r_json = json.loads(_ur.urlopen(_r_req, timeout=15).read().decode("utf-8-sig"))
                        _zh = _r_json.get("zh-hk") or {}
                        _sp_list = _zh.get("SpeedPRO") or []
                        _h_by_no = {int(h["no"]): h for h in race_obj["horses"]}
                        sp_runners = []
                        _lead_cnt = 0
                        _prom_cnt = 0
                        for _it in _sp_list:
                            if _it.get("scratched"):
                                continue
                            _no = int(_it.get("runnernumber") or 0)
                            _h = _h_by_no.get(_no, {})
                            _zone = _h.get("runningStyle", "居中")
                            if _zone == "放頭":
                                _lead_cnt += 1
                            elif _zone == "前領":
                                _prom_cnt += 1
                            _b12 = str((_it.get("bestlast12months") or {}).get("energy") or "").strip() or "-"
                            _bdist = str((_it.get("bestatdistance") or {}).get("energy") or "").strip() or "-"
                            _fit_raw = str(_it.get("fitnessrating") or "").strip()
                            _fitness = _fit_map.get(_fit_raw, _fit_raw or "-")
                            _ev = str(_it.get("speedproenergy") or "").strip() or "-"
                            _diff = str(_it.get("speedproenergydifference") or "").strip()
                            if _diff and not _diff.startswith(("+", "-")) and _diff != "0":
                                _diff = "+" + _diff
                            elif not _diff:
                                _diff = "-"
                            _rec_parts = []
                            for _rk in ("lastrun", "lastrun_2nd", "lastrun_3rd", "lastrun_4th", "lastrun_5th"):
                                _lr = _it.get(_rk) or {}
                                _en = str(_lr.get("energy") or "").strip()
                                if _en:
                                    _vc = str(_lr.get("racecourse_chi") or _lr.get("racecourse") or "").strip()
                                    _ds = str(_lr.get("distance") or "").strip()
                                    _rec_parts.append(f"{_en}({_vc}{_ds})" if (_vc or _ds) else _en)
                            sp_runners.append({
                                "no": _no,
                                "name": str(_it.get("name_chi") or _h.get("name") or "").strip(),
                                "draw": int(_it.get("draw") or _h.get("draw") or 99),
                                "jockey": (_h.get("jockey") or {}).get("name", ""),
                                "zone": _zone,
                                "best12m": _b12,
                                "bestDist12m": _bdist,
                                "fitness": _fitness,
                                "energyEval": _ev,
                                "energyDiff": _diff,
                                "recentEnergies": " · ".join(_rec_parts) if _rec_parts else "-"
                            })
                        _fp = _lead_cnt * 2 + _prom_cnt
                        exp_pace = "中等"
                        if _lead_cnt >= 3 or _fp >= 7:
                            exp_pace = "快"
                        elif _lead_cnt >= 2 or _fp >= 5:
                            exp_pace = "中等偏快"
                        elif _lead_cnt == 0 and _prom_cnt <= 1:
                            exp_pace = "慢"
                        elif _lead_cnt == 0 and _prom_cnt <= 2:
                            exp_pace = "中等偏慢"
                        if sp_runners:
                            speed_pro_for_day[f"{date_iso}-{venue}_R{rno}"] = {
                                "source": "hkjc_live",
                                "fetchedAt": str(_idx_data.get("lastupdatetime") or datetime.now(HKT).strftime("%Y-%m-%d %H:%M")),
                                "expectedPace": exp_pace,
                                "runners": sp_runners
                            }
                    except Exception:
                        pass
                print(f"  -> SpeedPRO 速勢能量已同步 {len(speed_pro_for_day)} 場")
        except Exception as _spe:
            print(f"[!] SpeedPRO 同步略過: {_spe}")

        # 同步抓取最新賽果與派彩 (包含最新已完賽日 + 當日賽果，供賽道統計與 AI 回測使用)
        all_fetched_results = {}
        def scrape_results_for_meeting(target_date_slash, target_venue):
            res_map = {}
            detected_id = f"{target_date_slash.replace('/', '-')}-{target_venue}" if target_date_slash else ""
            try:
                base_res_url = (
                    f"https://racing.hkjc.com/zh-hk/local/information/localresults?racedate={target_date_slash}&Racecourse={target_venue}&RaceNo=1"
                    if target_date_slash else
                    "https://racing.hkjc.com/zh-hk/local/information/localresults"
                )
                page.goto(base_res_url, wait_until="domcontentloaded", timeout=20000)
                try:
                    page.wait_for_selector("table", timeout=10000)
                    page.wait_for_timeout(800)
                except Exception:
                    pass
                h_first = page.content()
                if not detected_id:
                    m_rd = re.search(r"(\d{2})/(\d{2})/(20\d{2})", h_first)
                    if m_rd:
                        target_date_slash = f"{m_rd.group(3)}/{m_rd.group(2)}/{m_rd.group(1)}"
                        target_venue = "HV" if "跑馬地" in h_first else "ST"
                        detected_id = f"{target_date_slash.replace('/', '-')}-{target_venue}"
                if not detected_id:
                    return "", {}
                r_nums = [int(x) for x in re.findall(r"RaceNo=(\d{1,2})", h_first, re.I) if 1 <= int(x) <= 14]
                max_res_r = max(r_nums) if r_nums else 11
                for rno in range(1, max_res_r + 1):
                    try:
                        if rno > 1:
                            r_u = f"https://racing.hkjc.com/zh-hk/local/information/localresults?racedate={target_date_slash}&Racecourse={target_venue}&RaceNo={rno}"
                            page.goto(r_u, wait_until="domcontentloaded", timeout=15000)
                            page.wait_for_timeout(600)
                            r_html = page.content()
                        else:
                            r_html = h_first
                        res_soup = BeautifulSoup(r_html, "html.parser")
                        top4 = []
                        for tr in res_soup.select("table.f_tac tr, table.draggable tr"):
                            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                            if len(tds) >= 3 and re.fullmatch(r"[1-4]", tds[0]) and re.fullmatch(r"\d{1,2}", tds[1]):
                                if int(tds[1]) not in top4:
                                    top4.append(int(tds[1]))
                        if len(top4) >= 3:
                            r_txt = res_soup.get_text(" ", strip=True)
                            m_win = re.search(r"獨贏\s+\d{1,2}\s+([\d,]+\.?\d*)", r_txt)
                            m_q = re.search(r"連贏\s+([\d,]+)\s+([\d,]+\.?\d*)", r_txt)
                            entry = {"top4": top4[:4]}
                            if m_win:
                                entry["winDiv"] = f"${m_win.group(1)}"
                            if m_q:
                                entry["qDiv"] = f"${m_q.group(2)} ({m_q.group(1)})"
                            res_map[str(rno)] = entry
                    except Exception:
                        pass
            except Exception:
                pass
            return detected_id, res_map

        _latest_rid, _latest_rmap = scrape_results_for_meeting("", "")
        if _latest_rid and _latest_rmap:
            all_fetched_results[_latest_rid] = _latest_rmap
            print(f"  -> 最新完賽日賽果已同步：{_latest_rid} ({len(_latest_rmap)} 場)")
        if date_iso <= datetime.now(HKT).strftime("%Y-%m-%d"):
            _cur_rid, _cur_rmap = scrape_results_for_meeting(date_str, venue)
            if _cur_rid and _cur_rmap:
                all_fetched_results[_cur_rid] = _cur_rmap
                print(f"  -> 當日賽果已同步：{_cur_rid} ({len(_cur_rmap)} 場)")
        browser.close()

    if not races:
        print("[!] 目前馬會官網尚未公佈有效排位資料，保留現有資料不覆寫。")
        return

    venue_zh = "跑馬地" if venue == "HV" else "沙田"
    day_obj = {
        "id": f"{date_iso}-{venue}",
        "dateISO": date_iso,
        "racedateParam": date_str,
        "venueCode": venue,
        "isVerifiedOfficial": True,
        "isLiveCrawled": True,
        "label": f"{date_iso} ({venue_zh}) — 官方排位與21日晨操 (全{len(races)}場 · 自動更新)",
        "venue": venue_zh,
        "going": "好地",
        "syncedAt": datetime.now(HKT).isoformat(),
        "races": races
    }

    existing_days = []
    if os.path.exists(args.out):
        try:
            prev = json.load(open(args.out, "r", encoding="utf-8"))
            existing_days = prev.get("raceDays", prev) if isinstance(prev, dict) else prev
        except Exception:
            existing_days = []

    merged = {d["id"]: d for d in existing_days if isinstance(d, dict) and d.get("id")}
    merged[day_obj["id"]] = day_obj
    out_days = sorted(merged.values(), key=lambda x: x.get("dateISO", ""), reverse=True)[:8]

    prev_sp = {}
    prev_res = {}
    if os.path.exists(args.out):
        try:
            prev_full = json.load(open(args.out, "r", encoding="utf-8"))
            if isinstance(prev_full, dict):
                prev_sp = prev_full.get("speedPro", {}) or {}
                prev_res = prev_full.get("officialResults", {}) or {}
        except Exception:
            pass
    prev_sp.update(speed_pro_for_day)
    for _rk, _rv in all_fetched_results.items():
        if _rv:
            prev_res[_rk] = _rv

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({
            "updatedAt": datetime.now(HKT).isoformat(),
            "raceDays": out_days,
            "speedPro": prev_sp,
            "officialResults": prev_res
        }, f, ensure_ascii=False, indent=2)
    print(f"[+] 已寫入 {args.out}（共 {len(races)} 場）")

if __name__ == "__main__":
    main()
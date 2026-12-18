"""蓄積された日次JSONデータと週末予測JSONから、KANTO FISHING LAB 魚探・航海計器風コックピットUI(site/index.html)を生成する。"""

from __future__ import annotations
import unicodedata

import html
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PRED_DIR = BASE_DIR / "predictions"
SITE_DIR = BASE_DIR / "site"


def _norm_size_note(s: str) -> str:
    if not s:
        return s
    t = unicodedata.normalize("NFKC", str(s))
    # 波ダッシュやハイフンの表記ゆれを整理（例: 80-112 cm / 80cm〜100cm）
    t = t.replace("cm〜", "〜").replace("cm-", "-").replace(" ", " ")
    return " ".join(t.split())

def _norm_boat_name(s: str) -> str:
    return (s or "").replace(" ", "").replace(" ", "").strip()

def load_default_methods() -> dict[str, list[str]]:
    bp = BASE_DIR / "boats.json"
    if not bp.exists():
        return {}
    try:
        raw = json.loads(bp.read_text(encoding="utf-8"))
        boats = raw if isinstance(raw, list) else raw.get("boats", [])
        res = {}
        for b in boats:
            name = b.get("boat_name") or b.get("name")
            dm = b.get("default_methods") or []
            if name and dm:
                res[_norm_boat_name(name)] = dm
        return res
    except Exception as e:
        print("load_default_methods error:", e)
        return {}

DEFAULT_METHODS_BY_NAME = load_default_methods()


# 実釣ポイント名から東京湾の代表座標（緯度・経度）へのマッピング辞書
FISHING_AREA_COORDS = [
    {"keywords": ["湾奥浅場", "湾奥"], "label": "東京湾奥エリア（木場・浦安〜羽田沖）", "lat": 35.585, "lon": 139.835},
    {"keywords": ["川崎"], "label": "川崎沖エリア", "lat": 35.505, "lon": 139.775},
    {"keywords": ["本牧", "横浜", "根岸"], "label": "横浜・本牧沖エリア", "lat": 35.425, "lon": 139.695},
    {"keywords": ["八景", "富岡", "長浜"], "label": "金沢八景・富岡沖エリア", "lat": 35.345, "lon": 139.665},
    {"keywords": ["猿島", "横須賀"], "label": "猿島・横須賀沖エリア", "lat": 35.285, "lon": 139.705},
    {"keywords": ["走水", "観音崎"], "label": "観音崎・走水沖エリア", "lat": 35.260, "lon": 139.755},
    {"keywords": ["木更津", "盤洲"], "label": "木更津・盤洲沖エリア", "lat": 35.385, "lon": 139.875},
    {"keywords": ["中ノ瀬"], "label": "中ノ瀬エリア", "lat": 35.365, "lon": 139.755},
    {"keywords": ["長浦", "袖ケ浦", "袖ヶ浦", "姉崎"], "label": "長浦・袖ケ浦沖エリア", "lat": 35.465, "lon": 139.925},
    {"keywords": ["大貫", "竹岡", "金谷"], "label": "大貫・竹岡〜金谷沖エリア", "lat": 35.235, "lon": 139.815},
    {"keywords": ["海堡", "富津"], "label": "富津・第二海堡周辺エリア", "lat": 35.310, "lon": 139.745},
    {"keywords": ["久里浜", "剣崎", "下浦"], "label": "久里浜・剣崎沖エリア", "lat": 35.185, "lon": 139.725},
]


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def esc(val: object) -> str:
    if val is None:
        return ""
    return html.escape(str(val), quote=True)


def get_latest_json(directory: Path, pattern: str) -> dict | None:
    files = sorted(directory.glob(pattern))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def badge_class_for_comfort(level: str) -> str:
    if "◎" in level:
        return "status-ok"
    if "○" in level:
        return "status-good"
    if "△" in level:
        return "status-warn"
    return "status-danger"


def area_category(departure_port: str | None) -> str:
    port = departure_port or ""
    if any(k in port for k in ("木場", "浦安", "湾奥", "川崎", "羽田", "品川", "深川", "東葛西", "長浦", "袖ケ浦")):
        return "inner"
    return "south"


def extract_max_cm(report: dict) -> int:
    if report.get("size_cm_max"):
        try:
            return int(report["size_cm_max"])
        except (ValueError, TypeError):
            pass
    note = str(report.get("size_note") or "")
    # 全角数字を半角に変換してcm表記を抽出
    normalized = note.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    nums = [int(m) for m in re.findall(r"(\d{2,3})\s*(?:cm|㎝)", normalized, re.IGNORECASE)]
    return max(nums) if nums else 0


def resolve_fishing_coords(fishing_area: str | None, departure_port: str | None) -> dict:
    target_text = f"{fishing_area or ''} {departure_port or ''}"
    for entry in FISHING_AREA_COORDS:
        if any(kw in target_text for kw in entry["keywords"]):
            return entry
    return {"label": fishing_area or "東京湾エリア", "lat": 35.420, "lon": 139.750}


def calc_tide_info(date_str: str) -> tuple[str, float]:
    """日付(YYYY-MM-DD)から月齢と日本の釣船基準の潮回り（大潮/中潮/小潮/長潮/若潮）を返す"""
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return ("-", 0.0)
    ref_days = (dt - datetime(2000, 1, 7).date()).days + 0.5
    synodic = 29.530588853
    age = ref_days % synodic
    d = int(round(age)) % 30
    if d in (29, 0, 1, 2, 14, 15, 16, 17):
        tide = "大潮"
    elif d in (3, 4, 5, 11, 12, 13, 18, 19, 20, 26, 27, 28):
        tide = "中潮"
    elif d in (6, 7, 8, 21, 22, 23):
        tide = "小潮"
    elif d in (9, 24):
        tide = "長潮"
    else:
        tide = "若潮"
    return (tide, round(age, 1))


def build_map_payload(reports: list[dict], weather_points: list[dict]) -> dict:
    grouped: dict[str, dict] = {}
    for r in reports:
        coord = resolve_fishing_coords(r.get("fishing_area"), r.get("departure_port"))
        key = coord["label"]
        if key not in grouped:
            grouped[key] = {
                "area_label": key,
                "lat": coord["lat"],
                "lon": coord["lon"],
                "max_catch": 0,
                "max_size_cm": 0,
                "reports": [],
            }
        c_max = r.get("catch_max") or 0
        s_max = extract_max_cm(r)
        if c_max > grouped[key]["max_catch"]:
            grouped[key]["max_catch"] = c_max
        if s_max > grouped[key]["max_size_cm"]:
            grouped[key]["max_size_cm"] = s_max

        grouped[key]["reports"].append({
            "boat_name": r.get("boat_name"),
            "catch_date": r.get("catch_date"),
            "fishing_area": r.get("fishing_area"),
            "methods": r.get("methods") or DEFAULT_METHODS_BY_NAME.get(_norm_boat_name(r.get("boat_name", "")), []),
            "catch_min": r.get("catch_min"),
            "catch_max": r.get("catch_max"),
            "size_note": _norm_size_note(r.get("size_note") or ""),
            "depth_m_min": r.get("depth_m_min"),
            "depth_m_max": r.get("depth_m_max"),
            "hit_pattern": r.get("hit_pattern"),
            "source_url": r.get("source_meta", {}).get("source_url", "#"),
        })

    buoys = []
    for pt in weather_points:
        hourly = pt.get("hourly_fishing_window", [])
        daily_agg: dict[str, dict] = {}
        for h in hourly:
            t_str = h.get("time", "")
            day_key = t_str.split("T")[0] if "T" in t_str else t_str[:10]
            if not day_key:
                continue
            if day_key not in daily_agg:
                daily_agg[day_key] = {"winds": [], "waves": [], "temps": []}
            if h.get("wind_speed_ms") is not None:
                daily_agg[day_key]["winds"].append(float(h["wind_speed_ms"]))
            if h.get("wave_height_m") is not None:
                daily_agg[day_key]["waves"].append(float(h["wave_height_m"]))
            if h.get("sea_temp_c") is not None:
                daily_agg[day_key]["temps"].append(float(h["sea_temp_c"]))

        daily_summary = []
        for d_key, vals in daily_agg.items():
            max_w = max(vals["winds"]) if vals["winds"] else 0.0
            max_wv = max(vals["waves"]) if vals["waves"] else 0.0
            avg_t = round(sum(vals["temps"]) / len(vals["temps"]), 1) if vals["temps"] else None
            if max_w >= 9.0:
                status = "荒天警戒"
                level = "danger"
            elif max_w >= 7.0:
                status = "やや風強"
                level = "warn"
            else:
                status = "出船目安◎"
                level = "ok"

            daily_summary.append({
                "date": d_key[5:],
                "status": status,
                "level": level,
                "max_wind_ms": round(max_w, 1),
                "max_wave_m": round(max_wv, 2),
                "avg_temp_c": avg_t,
            })

        buoys.append({
            "point_name": pt.get("point_name"),
            "lat": pt.get("lat"),
            "lon": pt.get("lon"),
            "daily_summary": daily_summary,
        })

    return {
        "catch_clusters": list(grouped.values()),
        "weather_buoys": buoys,
    }


def render_html(daily: dict, pred: dict | None) -> str:
    jst = timezone(timedelta(hours=9))
    built_at = datetime.now(jst).strftime("%Y-%m-%d %H:%M JST")
    raw_collected_date = daily.get("collected_date", "")
    collected_date = esc(raw_collected_date or "不明")
    all_reports = daily.get("catch_reports", [])

    # 基準日から7日以内を「最新釣果」、8日以上前または日付不明を「過去アーカイブ」に分離
    try:
        base_dt = datetime.strptime(raw_collected_date, "%Y-%m-%d").date()
    except ValueError:
        base_dt = datetime.now(jst).date()

    recent_reports: list[dict] = []
    archive_reports: list[dict] = []
    for r in all_reports:
        c_date_str = r.get("catch_date") or ""
        try:
            c_dt = datetime.strptime(c_date_str, "%Y-%m-%d").date()
            if (base_dt - c_dt).days <= 7:
                recent_reports.append(r)
            else:
                archive_reports.append(r)
        except ValueError:
            archive_reports.append(r)

    recent_reports.sort(key=lambda x: x.get("catch_date") or "", reverse=True)
    archive_reports.sort(key=lambda x: x.get("catch_date") or "", reverse=True)
    reports = recent_reports

    weather_points = daily.get("marine_weather", {}).get("points", [])
    map_data_json = json.dumps(build_map_payload(reports, weather_points), ensure_ascii=False)

    # 直近7日間のKPI集計（コックピット上部ステータスバー用）
    max_catch_all = max([(r.get("catch_max") or 0) for r in reports], default=0)
    max_size_all = max([extract_max_cm(r) for r in reports], default=0)
    active_boats = len({r.get("boat_name") for r in reports if r.get("boat_name")})

    # 1. 週末予測セクション
    if pred:
        headline_html = f'<div class="briefing-headline">{esc(pred.get("headline", ""))}</div>'
        trend_html = f'<p class="briefing-body">{esc(pred.get("catch_trend_analysis", ""))}</p>'
        tackle_items = []
        for tk in pred.get("tackle_recommendations", []):
            tackle_items.append(f"""
            <div class="tackle-box">
              <div class="tackle-head">
                <span class="tackle-method">TACKLE // {esc(tk.get("method_name", ""))}</span>
              </div>
              <div class="tackle-spec">{esc(tk.get("spec_summary", ""))}</div>
              <div class="tackle-note">{esc(tk.get("tactical_note", ""))}</div>
              <div class="tackle-ev">EVIDENCE: {esc(tk.get("evidence_basis", ""))}</div>
            </div>
            """)
        tackle_html = f'<div class="tackle-grid">{"".join(tackle_items)}</div>' if tackle_items else ""
        limitations_html = tackle_html + f'<div class="telemetry-alert"><span class="alert-tag">AREA &amp; MY-BOAT GUIDE // エリア動向＆マイボート視点</span> {esc(pred.get("data_limitations", ""))}</div>'

        area_cards = []
        grouped_areas: dict[str, list[dict]] = {}
        for af in pred.get("area_forecasts", []):
            aname = af.get("area_name") or "エリア未指定"
            grouped_areas.setdefault(aname, []).append(af)
        for aname, items in grouped_areas.items():
            items_sorted = sorted(items, key=lambda x: x.get("target_date") or "")
            day_blocks = []
            for idx, af in enumerate(items_sorted):
                comfort = af.get("comfort_level") or ""
                if "◎" in comfort:
                    b_style = "background:#dcfce7;color:#166534;border:1px solid #86efac;"
                elif "△" in comfort or "×" in comfort:
                    b_style = "background:#fef3c7;color:#92400e;border:1px solid #fcd34d;"
                else:
                    b_style = "background:#e0f2fe;color:#075985;border:1px solid #7dd3fc;"
                sep_style = "margin-top:14px;padding-top:14px;border-top:1px dashed #cbd5e1;" if idx > 0 else ""
                day_blocks.append(f'''
                  <div style="{sep_style}">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px;">
                      <span style="font-family:monospace;font-size:0.82rem;color:#64748b;font-weight:600;">{esc(af.get("target_date") or "")}</span>
                      <span style="{b_style}font-size:0.75rem;font-weight:700;padding:2px 9px;border-radius:999px;white-space:nowrap;">{esc(comfort)}</span>
                    </div>
                    <div class="tactical-row"><span class="row-key">SEA STATE</span>{esc(af.get("weather_summary"))}</div>
                    <div class="tactical-row"><span class="row-key">TACTICS</span>{esc(af.get("tactical_advice"))}</div>
                  </div>''')
            area_cards.append(f'''
                <div style="background:#ffffff;border:1px solid #cbd5e1;border-radius:12px;padding:18px 20px;box-shadow:0 2px 6px rgba(15,23,42,0.04);">
                  <h3 style="margin:0 0 12px 0;padding-bottom:10px;border-bottom:1px solid #e2e8f0;font-size:1.05rem;font-weight:700;color:#0f172a;">{esc(aname)}</h3>
                  {"".join(day_blocks)}
                </div>''')
        area_forecasts_html = "\n".join(area_cards)

        ev_items = []
        for src in pred.get("evidence_sources", []):
            ev_items.append(
                f'<li><a href="{esc(src.get("url"))}" target="_blank" rel="noopener noreferrer">{esc(src.get("title"))}</a></li>'
            )
        evidence_html = "\n".join(ev_items)
    else:
        headline_html = '<div class="briefing-headline">週末予測レポート未生成（predict_weekend.py 待機中）</div>'
        trend_html = ""
        limitations_html = ""
        area_forecasts_html = ""
        evidence_html = '<li><a href="https://open-meteo.com/" target="_blank" rel="noopener noreferrer">Open-Meteo Weather & Marine API</a></li>'

    # 2. 釣果テーブル生成ヘルパー（直近7日分 ＆ 過去アーカイブ共通）
    def build_cards_html(target_reports: list[dict], is_main: bool = True) -> str:
        if not target_reports:
            return '<p class="muted" style="padding:12px;">該当期間の釣果データがありません。</p>'
        rows = []
        row_cls = "catch-row main-catch-row" if is_main else "catch-row archive-catch-row"
        for r in target_reports:
            cat = area_category(r.get("departure_port"))
            methods = r.get("methods") or DEFAULT_METHODS_BY_NAME.get(_norm_boat_name(r.get("boat_name", "")), [])
            method_tags = []
            for m in methods:
                m_cls = "tag-jig" if ("ジグ" in m or "ジギ" in m) else ("tag-tenya" if "テンヤ" in m else "tag-tenbin")
                method_tags.append(f'<span class="chip {m_cls}" style="font-size:0.7rem;padding:2px 6px;">{esc(m)}</span>')
            if not method_tags:
                method_tags.append('<span class="chip chip-muted" style="font-size:0.7rem;padding:2px 6px;">未記載</span>')

            c_min = r.get("catch_min")
            c_max = r.get("catch_max")
            if c_min is not None and c_max is not None:
                catch_str = f"{c_min} - {c_max} 本"
            elif c_max is not None:
                catch_str = f"MAX {c_max} 本"
            else:
                catch_str = "N/A"

            max_cm = extract_max_cm(r)
            dragon_badge = '<span class="dragon-badge" style="margin-left:4px;font-size:0.65rem;padding:1px 5px;">110+</span>' if max_cm >= 110 else ""
            size_str = esc(_norm_size_note(r.get("size_note") or "") or (f"MAX {max_cm}cm" if max_cm else "N/A"))

            d_min = r.get("depth_m_min")
            d_max = r.get("depth_m_max")
            if d_min is not None and d_max is not None:
                depth_str = f"{d_min}m" if d_min == d_max else f"{d_min}-{d_max}m"
            elif d_min is not None:
                depth_str = f"{d_min}m"
            else:
                depth_str = "-"

            c_date = esc(r.get("catch_date") or "N/A")
            boat = esc(r.get("boat_name") or "不明")
            port = esc(r.get("departure_port") or "")
            area = esc(r.get("fishing_area") or "未記載")
            src_url = esc(r.get("source_url") or "#")

            rows.append(f"""
            <tr class="{row_cls}" data-area="{cat}">
              <td class="td-mono">{c_date}</td>
              <td class="td-boat">{boat}<span class="td-port">{port}</span></td>
              <td>{area}</td>
              <td class="td-mono">{depth_str}</td>
              <td>{" ".join(method_tags)}</td>
              <td class="td-catch">{catch_str}</td>
              <td class="td-mono">{size_str}{dragon_badge}</td>
              <td><a class="src-link" href="{src_url}" target="_blank" rel="noopener noreferrer">SOURCE ↗</a></td>
            </tr>
            """)
        return f"""
        <div class="catch-table-wrap">
          <table class="catch-table">
            <thead>
              <tr>
                <th>DATE</th>
                <th>VESSEL // 船宿</th>
                <th>POINT // 実釣エリア</th>
                <th>DEPTH</th>
                <th>METHOD // 釣法</th>
                <th>CATCH // 釣果</th>
                <th>SIZE // 型</th>
                <th>LOG</th>
              </tr>
            </thead>
            <tbody>
              {"".join(rows)}
            </tbody>
          </table>
        </div>
        """

    reports_html = build_cards_html(recent_reports, is_main=True)
    archive_html = build_cards_html(archive_reports, is_main=False)

    # 3. 海況予報（7日間日別インジケーター＋詳細テーブル）
    weather_tabs = []
    weather_panels = []
    for idx, pt in enumerate(weather_points):
        active_cls = "active" if idx == 0 else ""
        pid = esc(pt.get("point_id", f"pt_{idx}"))
        pname = esc(pt.get("point_name", "観測地点"))
        weather_tabs.append(
            f'<button class="sonar-tab weather-tab {active_cls}" data-target="{pid}">{pname}</button>'
        )

        daily_agg: dict[str, dict] = {}
        rows = []
        for h in pt.get("hourly_fishing_window", []):
            t_str = h.get("time", "")
            day_key = t_str.split("T")[0] if "T" in t_str else t_str[:10]
            wind = h.get("wind_speed_ms")
            wave = h.get("wave_height_m")
            temp = h.get("sea_temp_c")

            if day_key not in daily_agg:
                daily_agg[day_key] = {"winds": [], "waves": [], "temps": []}
            if wind is not None:
                daily_agg[day_key]["winds"].append(float(wind))
            if wave is not None:
                daily_agg[day_key]["waves"].append(float(wave))
            if temp is not None:
                daily_agg[day_key]["temps"].append(float(temp))

            wind_cls = "warn-cell" if (wind is not None and wind >= 8.0) else ""
            rows.append(f"""
            <tr>
              <td>{esc(t_str.replace("T", " "))}</td>
              <td class="{wind_cls}">{esc(wind)} m/s</td>
              <td>{esc(h.get("wind_dir_deg"))}°</td>
              <td>{esc(wave)} m</td>
              <td>{esc(temp)} ℃</td>
            </tr>
            """)

        summary_cards = []
        for d_key, vals in daily_agg.items():
            max_w = max(vals["winds"]) if vals["winds"] else 0.0
            max_wv = max(vals["waves"]) if vals["waves"] else 0.0
            avg_t = round(sum(vals["temps"]) / len(vals["temps"]), 1) if vals["temps"] else "-"
            if max_w >= 9.0:
                status_color = "#e11d48"
                status_label = "GALE // 荒天警戒"
            elif max_w >= 7.0:
                status_color = "#d97706"
                status_label = "CAUTION // やや風強"
            else:
                status_color = "#059669"
                status_label = "GO // 出船目安◎"

            tide_name, moon_age = calc_tide_info(d_key)
            wind_bar_pct = min(100, int((max_w / 14.0) * 100))
            summary_cards.append(f"""
            <div class="day-telemetry-card">
              <div class="mono-date" style="display:flex;justify-content:space-between;align-items:center;">
                <span>{esc(d_key[5:])}</span>
                <span style="padding:1px 6px;border-radius:4px;background:#e0f2fe;color:#0369a1;font-size:0.7rem;font-weight:700;" title="月齢 {moon_age}">{tide_name}</span>
              </div>
              <div class="day-status" style="color:{status_color};">{status_label}</div>
              <div class="day-wind">MAX <strong>{max_w:.1f}</strong> m/s</div>
              <div class="meter-track" style="margin:5px 0;"><div class="meter-fill" style="width:{wind_bar_pct}%;background:{status_color};"></div></div>
              <div class="day-sub">WAVE {max_wv:.2f}m / {avg_t}℃</div>
            </div>
            """)

        display_style = "block" if idx == 0 else "none"
        weather_panels.append(f"""
        <div class="weather-panel" id="panel-{pid}" style="display:{display_style};">
          <div class="day-strip">
            {"".join(summary_cards)}
          </div>
          <details class="raw-details">
            <summary>HOURLY TELEMETRY LOG（7日間 06:00-14:00 詳細テーブルを展開）</summary>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>TIME (JST)</th>
                    <th>WIND SPEED</th>
                    <th>WIND DIR</th>
                    <th>WAVE HEIGHT</th>
                    <th>SEA TEMP</th>
                  </tr>
                </thead>
                <tbody>
                  {"".join(rows)}
                </tbody>
              </table>
            </div>
          </details>
        </div>
        """)

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>KANTO FISHING LAB | 東京湾タチウオ・海況＆釣果コックピット</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="" />
  <style>
    :root {{
      --bg: #f8fafc;
      --panel: #ffffff;
      --panel-elev: #f1f5f9;
      --border: #e2e8f0;
      --border-bright: #cbd5e1;
      --text: #0f172a;
      --muted: #64748b;
      --cyan: #0284c7;
      --cyan-dim: rgba(2, 132, 199, 0.10);
      --green: #059669;
      --amber: #d97706;
      --red: #e11d48;
      --purple: #7c3aed;
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif;
      background-color: var(--bg);
      background-image:
        linear-gradient(rgba(0, 229, 255, 0.03) 1px, transparent 1px),
        linear-gradient(90deg, rgba(0, 229, 255, 0.03) 1px, transparent 1px);
      background-size: 28px 28px;
      color: var(--text);
      line-height: 1.55;
    }}
    /* コックピット・トップバー */
    .topbar {{
      background: #ffffff;
      border-bottom: 1px solid var(--border-bright);
      padding: 14px 18px;
      position: sticky;
      top: 0;
      z-index: 1000;
      backdrop-filter: blur(8px);
    }}
    .topbar-inner {{
      max-width: 1280px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }}
    .brand-group {{
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .brand-logo {{
      font-family: var(--mono);
      font-size: 1.25rem;
      font-weight: 800;
      letter-spacing: 0.12em;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .radar-dot {{
      width: 10px;
      height: 10px;
      border-radius: 50%;
      background: var(--cyan);
      box-shadow: 0 0 10px var(--cyan);
      display: inline-block;
    }}
    .target-selector {{
      font-family: var(--mono);
      font-size: 0.75rem;
      font-weight: 700;
      color: var(--cyan);
      background: var(--cyan-dim);
      border: 1px solid rgba(0, 229, 255, 0.4);
      padding: 3px 10px;
      border-radius: 4px;
      letter-spacing: 0.06em;
    }}
    .kpi-strip {{
      display: flex;
      align-items: center;
      gap: 14px;
      font-family: var(--mono);
      font-size: 0.76rem;
      color: var(--muted);
    }}
    .kpi-item strong {{
      color: var(--text);
      font-size: 0.86rem;
    }}
    .container {{
      max-width: 1280px;
      margin: 0 auto;
      padding: 18px 16px 56px;
    }}
    /* ファーストビュー2カラムコックピット */
    .cockpit-hero {{
      display: grid;
      grid-template-columns: 1.35fr 1fr;
      gap: 16px;
      align-items: stretch;
    }}
    @media (max-width: 960px) {{
      .cockpit-hero {{
        grid-template-columns: 1fr;
      }}
    }}
    .hud-panel {{
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 10px;
      position: relative;
      overflow: hidden;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
    }}
    .hud-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 10px 14px;
      background: var(--panel-elev);
      border-bottom: 1px solid var(--border);
      font-family: var(--mono);
      font-size: 0.78rem;
      font-weight: 700;
      letter-spacing: 0.08em;
      color: var(--cyan);
    }}
    .hud-sub {{
      color: var(--muted);
      font-weight: 400;
      font-size: 0.72rem;
    }}
    #tokyo-bay-map {{
      width: 100%;
      height: 460px;
      background: #060d18;
    }}
    /* 国土地理院タイルをナイトモード電子海図風に加工（ポップアップは反転させない） */
    .sonar-tiles {{
      filter: invert(92%) hue-rotate(180deg) brightness(92%) contrast(95%) saturate(130%);
    }}
    .map-legend {{
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      padding: 9px 14px;
      background: var(--panel-elev);
      border-top: 1px solid var(--border);
      font-size: 0.78rem;
      color: var(--muted);
    }}
    .legend-item {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .dot-catch {{
      width: 11px;
      height: 11px;
      border-radius: 50%;
      background: var(--cyan);
      box-shadow: 0 0 8px var(--cyan);
      border: 1.5px solid #fff;
      display: inline-block;
    }}
    .dot-buoy {{
      width: 11px;
      height: 11px;
      border-radius: 2px;
      background: var(--amber);
      box-shadow: 0 0 8px var(--amber);
      border: 1.5px solid #fff;
      display: inline-block;
    }}
    /* ブリーフィングパネル */
    .briefing-body-wrap {{
      padding: 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      height: calc(100% - 39px);
    }}
    .briefing-headline {{
      font-size: 1.02rem;
      font-weight: 700;
      color: #0f172a;
      border-left: 3px solid var(--cyan);
      padding-left: 10px;
      margin-bottom: 12px;
      line-height: 1.5;
    }}
    .briefing-body {{
      font-size: 0.88rem;
      color: #1e293b;
      margin: 0 0 14px;
    }}
    .telemetry-alert {{
      background: #fffbeb;
      border: 1px solid #fcd34d;
      border-radius: 6px;
      padding: 9px 11px;
      font-size: 0.8rem;
      color: #1e293b;
    }}
    .alert-tag {{
      font-family: var(--mono);
      font-weight: 700;
      margin-right: 4px;
    }}
    /* セクション見出し */
    .section-bar {{
      margin-top: 26px;
      margin-bottom: 12px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 8px;
    }}
    .section-title {{
      font-family: var(--mono);
      font-size: 0.96rem;
      font-weight: 700;
      letter-spacing: 0.06em;
      color: var(--cyan);
      margin: 0;
    }}
    .section-jp {{
      font-family: sans-serif;
      font-size: 0.86rem;
      color: var(--text);
      margin-left: 8px;
      font-weight: 600;
    }}
    /* 戦略グリッド */
    .grid-cards {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
      gap: 14px;
    }}
    .tactical-card, .vessel-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 10px;
      padding: 15px;
      transition: border-color 0.2s;
    }}
    .tactical-card:hover, .vessel-card:hover {{
      border-color: var(--border-bright);
    }}
    .tactical-top, .vessel-head {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
      margin-bottom: 8px;
    }}
    .mono-date {{
      font-family: var(--mono);
      font-size: 0.78rem;
      color: var(--muted);
      font-weight: 700;
    }}
    .status-pill {{
      font-size: 0.75rem;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 4px;
    }}
    .status-ok {{ background: rgba(46, 229, 157, 0.16); color: var(--green); border: 1px solid rgba(46, 229, 157, 0.4); }}
    .status-good {{ background: rgba(0, 229, 255, 0.16); color: var(--cyan); border: 1px solid rgba(0, 229, 255, 0.4); }}
    .status-warn {{ background: rgba(255, 184, 77, 0.16); color: var(--amber); border: 1px solid rgba(255, 184, 77, 0.4); }}
    .status-danger {{ background: rgba(255, 92, 124, 0.18); color: var(--red); border: 1px solid rgba(255, 92, 124, 0.45); }}
    .tactical-area {{
      margin: 0 0 10px;
      font-size: 0.98rem;
      color: #0f172a;
    }}
    .tactical-row {{
      font-size: 0.84rem;
      color: #1e293b;
      margin-top: 6px;
    }}
    .row-key {{
      font-family: var(--mono);
      font-size: 0.7rem;
      font-weight: 700;
      color: var(--cyan);
      background: var(--cyan-dim);
      padding: 1px 5px;
      border-radius: 3px;
      margin-right: 6px;
    }}
    /* フィルタータブ */
    .tab-group {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}
    .sonar-tab {{
      font-family: var(--mono);
      background: var(--panel);
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 5px 12px;
      border-radius: 5px;
      cursor: pointer;
      font-size: 0.78rem;
      font-weight: 700;
    }}
    .sonar-tab.active {{
      background: var(--cyan-dim);
      color: var(--cyan);
      border-color: var(--cyan);
      box-shadow: 0 0 10px rgba(0, 229, 255, 0.18);
    }}
    /* 船宿カード計器UI */
    .vessel-name {{
      font-weight: 700;
      font-size: 0.98rem;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }}
    .dragon-badge {{
      font-family: var(--mono);
      font-size: 0.68rem;
      font-weight: 800;
      color: #050a12;
      background: linear-gradient(90deg, #00e5ff, #2ee59d);
      padding: 1px 6px;
      border-radius: 3px;
    }}
    .vessel-port {{
      font-size: 0.78rem;
      color: var(--muted);
    }}
    .chip-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      margin-bottom: 10px;
    }}
    .chip {{
      font-size: 0.74rem;
      padding: 2px 7px;
      border-radius: 4px;
      font-weight: 600;
    }}
    .chip-point {{ background: #132238; color: #1e293b; border: 1px solid #264066; }}
    .tag-jig {{ background: rgba(0, 229, 255, 0.14); color: var(--cyan); border: 1px solid rgba(0, 229, 255, 0.35); }}
    .tag-tenya {{ background: rgba(192, 132, 252, 0.16); color: var(--purple); border: 1px solid rgba(192, 132, 252, 0.4); }}
    .tag-tenbin {{ background: rgba(255, 184, 77, 0.16); color: var(--amber); border: 1px solid rgba(255, 184, 77, 0.4); }}
    .chip-muted {{ background: #0f1929; color: #5c7694; }}
    .gauge-grid {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
      margin-bottom: 10px;
    }}
    .gauge-cell {{
      background: var(--panel-elev);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 7px 6px;
      text-align: center;
    }}
    .gauge-lbl {{
      display: block;
      font-family: var(--mono);
      font-size: 0.65rem;
      color: var(--muted);
      letter-spacing: 0.04em;
    }}
    .gauge-val {{
      display: block;
      font-family: var(--mono);
      font-size: 0.88rem;
      font-weight: 700;
      color: #0f172a;
      margin-top: 2px;
    }}
    .meter-track {{
      width: 100%;
      height: 4px;
      background: #070e1a;
      border-radius: 2px;
      overflow: hidden;
      margin-top: 5px;
    }}
    .meter-fill {{
      height: 100%;
      background: var(--cyan);
    }}
    .pattern-box {{
      font-size: 0.82rem;
      color: #1e293b;
      background: rgba(0, 229, 255, 0.04);
      border-left: 2px solid var(--cyan);
      padding: 6px 9px;
      border-radius: 0 4px 4px 0;
    }}
    .pattern-label {{
      font-family: var(--mono);
      font-size: 0.72rem;
      color: var(--cyan);
      font-weight: 700;
    }}
    .vessel-foot {{
      margin-top: 10px;
      text-align: right;
      font-family: var(--mono);
      font-size: 0.75rem;
    }}
    a {{
      color: var(--cyan);
      text-decoration: none;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    /* 7日間海況テレメトリストリップ */
    .day-strip {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }}
    .day-telemetry-card {{
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 8px;
      padding: 10px;
      text-align: center;
    }}
    .day-status {{
      font-family: var(--mono);
      font-size: 0.7rem;
      font-weight: 700;
      margin: 3px 0;
    }}
    .day-wind {{
      font-family: var(--mono);
      font-size: 0.84rem;
      color: #0f172a;
    }}
    .day-sub {{
      font-family: var(--mono);
      font-size: 0.74rem;
      color: var(--muted);
    }}
    .raw-details {{
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 8px;
      padding: 9px 14px;
    }}
    .raw-details summary {{
      cursor: pointer;
      font-family: var(--mono);
      font-size: 0.8rem;
      font-weight: 700;
      color: var(--cyan);
    }}
    .table-wrap {{
      overflow-x: auto;
      margin-top: 10px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-family: var(--mono);
      font-size: 0.8rem;
      white-space: nowrap;
    }}
    th, td {{
      padding: 8px 10px;
      border-bottom: 1px solid var(--border);
      text-align: left;
    }}
    th {{
      background: var(--panel-elev);
      color: var(--muted);
    }}
    .warn-cell {{
      color: var(--red);
      font-weight: 700;
    }}
    .source-box {{
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 8px;
      padding: 12px 18px 12px 34px;
      margin: 0;
      font-size: 0.84rem;
    }}
    .source-box li {{
      margin-bottom: 5px;
    }}
    /* Leaflet ポップアップ計器スタイル */
    .leaflet-popup-content-wrapper {{
      background: #0b1422;
      color: #0f172a;
      border: 1px solid #00e5ff;
      border-radius: 8px;
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.7);
    }}
    .leaflet-popup-tip {{
      background: #0b1422;
    }}
    .popup-title {{
      font-family: var(--mono);
      font-weight: 700;
      font-size: 0.88rem;
      color: #00e5ff;
      margin-bottom: 6px;
      border-bottom: 1px solid #1d324f;
      padding-bottom: 4px;
    }}
    .popup-item {{
      margin-bottom: 8px;
      padding-bottom: 6px;
      border-bottom: 1px dashed #1d324f;
      font-size: 0.8rem;
      line-height: 1.45;
    }}
    .popup-item:last-child {{
      border-bottom: none;
      margin-bottom: 0;
      padding-bottom: 0;
    }}
    .popup-weather-table {{
      width: 100%;
      border-collapse: collapse;
      font-family: var(--mono);
      font-size: 0.74rem;
      margin-top: 4px;
    }}
    .popup-weather-table th, .popup-weather-table td {{
      padding: 4px 5px;
      border-bottom: 1px solid #1d324f;
      text-align: center;
      white-space: nowrap;
    }}
    .popup-weather-table th {{
      background: #101d30;
      color: #7f9bb8;
    }}
    .module-nav {{
      max-width: 1280px;
      margin: 10px auto 0 auto;
      padding-top: 10px;
      border-top: 1px solid rgba(56, 189, 248, 0.16);
      display: flex;
      gap: 8px;
      overflow-x: auto;
      scrollbar-width: none;
    }}
    .module-nav::-webkit-scrollbar {{ display: none; }}
    .mod-tab {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 6px;
      font-family: var(--mono);
      font-size: 0.74rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-decoration: none;
      white-space: nowrap;
      border: 1px solid var(--border);
      background: #f8fafc;
      color: var(--muted);
      transition: all 0.15s ease;
      cursor: pointer;
    }}
    .mod-tab:hover {{
      border-color: var(--border-bright);
      color: var(--text);
      text-decoration: none;
    }}
    .mod-tab.active {{
      background: #e0f2fe;
      border-color: var(--cyan);
      color: var(--cyan);
      box-shadow: 0 0 12px rgba(56, 189, 248, 0.18);
    }}
    .mod-badge {{
      font-size: 0.62rem;
      padding: 1px 5px;
      border-radius: 3px;
      background: rgba(148, 163, 184, 0.15);
      color: #475569;
    }}
    .mod-tab.active .mod-badge {{
      background: #bae6fd;
      color: #0369a1;
    }}
    @media print {{
      .topbar {{ position: static !important; }}
      .module-nav {{ display: none !important; }}
      body {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    }}
    .site-footer {{
      margin-top: 32px;
      padding: 18px 20px;
      background: var(--panel);
      border: 1px solid var(--border);
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      border-radius: 10px;
      font-size: 0.8rem;
      color: var(--muted);
      line-height: 1.7;
    }}
    .site-footer-title {{
      font-family: var(--mono);
      font-weight: 700;
      color: var(--cyan);
      font-size: 0.78rem;
      margin-bottom: 6px;
      letter-spacing: 0.06em;
    }}
    .footer-links {{
      margin-top: 10px;
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
    }}
    .footer-btn {{
      display: inline-block;
      padding: 5px 12px;
      border-radius: 5px;
      border: 1px solid var(--border-bright);
      background: var(--panel-elev);
      color: var(--text);
      font-size: 0.78rem;
      font-weight: 600;
    }}
    .footer-btn:hover {{
      border-color: var(--cyan);
      color: var(--cyan);
      text-decoration: none;
    }}
    .tackle-grid {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      margin-top: 14px;
    }}
    @media (max-width: 820px) {{
      .tackle-grid {{ grid-template-columns: 1fr; }}
    }}
    .tackle-box {{
      background: var(--panel-elev);
      border: 1px solid var(--border-bright);
      border-radius: 8px;
      padding: 11px 13px;
    }}
    .tackle-head {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 5px;
    }}
    .tackle-method {{
      font-family: var(--mono);
      font-size: 0.78rem;
      font-weight: 700;
      color: var(--cyan);
      letter-spacing: 0.04em;
    }}
    .tackle-spec {{
      font-size: 0.92rem;
      font-weight: 700;
      color: var(--text);
      margin-bottom: 5px;
    }}
    .tackle-note {{
      font-size: 0.78rem;
      color: #334155;
      line-height: 1.55;
      margin-bottom: 6px;
    }}
    .tackle-ev {{
      font-family: var(--mono);
      font-size: 0.68rem;
      color: var(--amber);
      border-top: 1px dashed var(--border);
      padding-top: 5px;
    }}
  
    .status-ok {{ background: #d1fae5; color: #065f46; border: 1px solid #6ee7b7; }}
    .status-good {{ background: #e0f2fe; color: #075985; border: 1px solid #7dd3fc; }}
    .status-warn {{ background: #fef3c7; color: #92400e; border: 1px solid #fcd34d; }}
    .status-bad {{ background: #ffe4e6; color: #9f1239; border: 1px solid #fda4af; }}

    /* ライトテーマ用チップ・タグ視認性補正 */
    .chip {{
      background: #e2e8f0 !important;
      color: #0f172a !important;
      border: 1px solid #cbd5e1 !important;
    }}
    .chip-muted {{
      background: #f1f5f9 !important;
      color: #475569 !important;
      border: 1px solid #e2e8f0 !important;
    }}
    .tag-jig {{
      background: #fef3c7 !important;
      color: #92400e !important;
      border: 1px solid #fcd34d !important;
    }}
    .tag-tenya {{
      background: #ffe4e6 !important;
      color: #9f1239 !important;
      border: 1px solid #fda4af !important;
    }}
    .tag-tenbin {{
      background: #e0f2fe !important;
      color: #075985 !important;
      border: 1px solid #7dd3fc !important;
    }}

    /* 釣果ログ・コンパクト一覧テーブル */
    .catch-table-wrap {{
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow-x: auto;
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
    }}
    .catch-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.84rem;
      text-align: left;
    }}
    .catch-table th {{
      background: var(--panel-elev);
      color: var(--muted);
      font-family: var(--mono);
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.04em;
      padding: 10px 12px;
      border-bottom: 1px solid var(--border-bright);
      white-space: nowrap;
    }}
    .catch-table td {{
      padding: 9px 12px;
      border-bottom: 1px solid var(--border);
      color: var(--text);
      vertical-align: middle;
    }}
    .catch-table tbody tr:last-child td {{
      border-bottom: none;
    }}
    .catch-table tbody tr:hover {{
      background: #f8fafc;
    }}
    .td-mono {{
      font-family: var(--mono);
      font-size: 0.8rem;
      white-space: nowrap;
    }}
    .td-boat {{
      font-weight: 700;
      color: #0f172a;
      white-space: nowrap;
    }}
    .td-port {{
      font-size: 0.72rem;
      color: var(--muted);
      font-weight: 400;
      display: block;
    }}
    .td-catch {{
      font-family: var(--mono);
      font-weight: 700;
      color: #0284c7;
      white-space: nowrap;
    }}
    .src-link {{
      font-family: var(--mono);
      font-size: 0.74rem;
      font-weight: 700;
      color: #0284c7;
      text-decoration: none;
      white-space: nowrap;
    }}
    .src-link:hover {{
      text-decoration: underline;
    }}

    /* Leaflet 地図ポップアップの白背景（ライトテーマ）最適化 */
    .leaflet-popup-content-wrapper,
    .leaflet-popup-tip {{
      background: #ffffff !important;
      color: #0f172a !important;
      border: 1px solid #cbd5e1 !important;
      box-shadow: 0 10px 25px rgba(15, 23, 42, 0.16) !important;
    }}
    .leaflet-popup-content {{
      color: #0f172a !important;
      max-height: 280px !important;
      overflow-y: auto !important;
      padding-right: 6px !important;
      margin: 12px 14px !important;
    }}
    .leaflet-popup-content th {{
      background: #f1f5f9 !important;
      color: #475569 !important;
    }}
    .leaflet-popup-content td {{
      color: #0f172a !important;
      border-bottom: 1px solid #e2e8f0 !important;
    }}
    .leaflet-container a.leaflet-popup-close-button {{
      color: #64748b !important;
    }}
    .leaflet-container a.leaflet-popup-close-button:hover {{
      color: #0f172a !important;
    }}
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand-group">
        <div class="brand-logo"><span class="radar-dot"></span>KANTO FISHING LAB</div>
        <span class="target-selector">OFFSHORE TELEMETRY &amp; FORECAST</span>
      </div>
      <div class="kpi-strip">
        <span class="kpi-item">UPDATED: <strong>{collected_date}</strong></span>
      </div>
    </div>
    <nav class="module-nav" aria-label="ターゲット魚種切替">
      <a class="mod-tab active" href="index.html">01 // タチウオ <span class="mod-badge">ACTIVE</span></a>
      <a class="mod-tab" href="#standby" onclick="alert('MODULE 02 // マグロ・カツオ（相模湾・外房）はデータ収集パイプライン準備中です。'); return false;">02 // マグロ・カツオ <span class="mod-badge">STANDBY</span></a>
      <a class="mod-tab" href="#standby" onclick="alert('MODULE 03 // ヒラマサ（外房・南房・伊豆諸島）はデータ収集パイプライン準備中です。'); return false;">03 // ヒラマサ <span class="mod-badge">STANDBY</span></a>
      <a class="mod-tab" href="#standby" onclick="alert('MODULE 04 // サワラ・青物（東京湾）はデータ収集パイプライン準備中です。'); return false;">04 // サワラ・青物 <span class="mod-badge">STANDBY</span></a>
      <a class="mod-tab" href="#standby" onclick="alert('MODULE 05 // マダイ（東京湾・相模湾）はデータ収集パイプライン準備中です。'); return false;">05 // マダイ <span class="mod-badge">STANDBY</span></a>
    </nav>
  </header>

  <main class="container">
    <!-- ファーストビュー：左に電子海図ソナー、右に週末ブリーフィング -->
    <div class="cockpit-hero">
      <div class="hud-panel">
        <div class="hud-header">
          <span>REALTIME DATA // 東京湾リアルタイム釣果＆海況レーダー</span>
          <span class="hud-sub">マーカーをクリックして詳細表示</span>
        </div>
        <div id="tokyo-bay-map"></div>
        <div class="map-legend">
          <div class="legend-item"><span class="dot-catch"></span>実釣ポイント別釣果（円径＝竿頭本数）</div>
          <div class="legend-item"><span class="dot-buoy"></span>海況ブイ（7日間の風速・波高・水温）</div>
        </div>
      </div>

      <div class="hud-panel">
        <div class="hud-header">
          <span>WEEKEND FORECAST // 週末釣り予報</span>
          <span class="hud-sub">BUILD {esc(built_at)}</span>
        </div>
        <div class="briefing-body-wrap">
          <div>
            {headline_html}
            {trend_html}
          </div>
          {limitations_html}
        </div>
      </div>
    </div>

    <!-- エリア別戦術 -->
    <div class="section-bar">
      <h2 class="section-title">02 // AREA FORECAST <span class="section-jp">エリア・日程別の海況＆釣り方ガイド</span></h2>
    </div>
    <div class="grid-cards">
      {area_forecasts_html}
    </div>

    <!-- 船宿別釣果ログ -->
    <div class="section-bar">
      <h2 class="section-title">03 // RECENT CATCHES <span class="section-jp">直近7日間の最新釣果一覧（{len(recent_reports)} 件）</span></h2>
      <div class="tab-group">
        <button class="sonar-tab area-filter active" data-filter="all">ALL AREAS</button>
        <button class="sonar-tab area-filter" data-filter="inner">湾奥・川崎エリア</button>
        <button class="sonar-tab area-filter" data-filter="south">横浜・横須賀・走水</button>
      </div>
    </div>
    <div id="catch-list">
      {reports_html}
    </div>
    <details style="margin-top: 14px; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px;">
      <summary style="cursor: pointer; font-family: var(--mono); font-size: 0.8rem; color: var(--muted); font-weight: 700;">
        ► PAST ARCHIVE // 8日以上前の参考ログ・休止前実績（{len(archive_reports)} 件を展開）
      </summary>
      <div style="margin-top: 12px;">
        {archive_html}
      </div>
    </details>

    <!-- 7日間海況テレメトリ -->
    <div class="section-bar">
      <h2 class="section-title">04 // 7-DAY WEATHER <span class="section-jp">東京湾5地点・潮回り＆7日間海況予報（06:00-14:00）</span></h2>
      <div class="tab-group">
        {"".join(weather_tabs)}
      </div>
    </div>
    {"".join(weather_panels)}

    <!-- 一次情報ソース -->
    <div class="section-bar">
      <h2 class="section-title">05 // DATA SOURCES <span class="section-jp">根拠データ・一次情報ソース一覧</span></h2>
    </div>
    <ul class="source-box">
      {evidence_html}
    </ul>
    <!-- 運営ポリシー・掲載修正/削除依頼窓口 -->
    <footer class="site-footer">
      <div class="site-footer-title">06 // DATA POLICY &amp; OPT-OUT NOTICE（運営ポリシー・情報掲載元様へ）</div>
      <div>
        ・<strong>サーバー負荷への配慮：</strong>当サイトは各船宿様の公開釣果情報を<strong>1日1回のみ</strong>自動取得・静的キャッシュ化して配信しております。閲覧者のアクセスによって船宿様のサーバーへ直接リクエストが発生することはありません。<br>
        ・<strong>情報の正確性・免責：</strong>掲載内容は自動抽出およびAI要約に基づく参考情報です。正確な出船予定・料金・最新釣果は必ず各船宿様の公式ページをご確認ください。<br>
        ・<strong>掲載情報の修正・削除をご希望の船宿様へ：</strong>リンク掲載や釣果データの集計対象からの除外・修正をご希望の場合は、下記窓口よりご連絡いただければ速やかに除外対応いたします。
      </div>
      <div class="footer-links">
        <a class="footer-btn" href="mailto:contact@example.com?subject=%5BKANTO%20FISHING%20LAB%5D%20%E6%8E%B2%E8%BC%89%E6%83%85%E5%A0%B1%E3%81%AE%E4%BF%AE%E6%AD%A3%E3%83%BB%E5%89%8A%E9%99%A4%E4%BE%9D%E9%A0%BC&body=%E8%88%B9%E5%AE%BF%E5%90%8D%EF%BC%9A%0A%E5%AF%BE%E8%B1%A1URL%EF%BC%9A%0A%E3%81%94%E4%BE%9D%E9%A0%BC%E5%86%85%E5%AE%B9%EF%BC%88%E5%89%8A%E9%99%A4%E3%83%BB%E4%BF%AE%E6%AD%A3%E7%AD%89%EF%BC%89%EF%BC%9A">✉ 船宿様向け：掲載削除・修正依頼メール</a>
      </div>
    </footer>
  </main>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
  <script>
    const MAP_DATA = {map_data_json};

    const map = L.map('tokyo-bay-map').setView([35.41, 139.75], 10);

    // 国土地理院 淡色地図タイル＋ナイトモードソナーフィルター
    L.tileLayer('https://cyberjapandata.gsi.go.jp/xyz/pale/{{z}}/{{x}}/{{y}}.png', {{
      attribution: '<a href="https://maps.gsi.go.jp/development/ichiran.html" target="_blank">国土地理院</a>',
      maxZoom: 16,
      className: 'sonar-tiles'
    }}).addTo(map);

    function escapeHtml(str) {{
      if (str === null || str === undefined) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }}

    // 1. 実釣ポイントサークルマーカー
    MAP_DATA.catch_clusters.forEach(cluster => {{
      const radius = Math.max(14, Math.min(30, 12 + (cluster.max_catch || 5) * 1.3));
      const circle = L.circleMarker([cluster.lat, cluster.lon], {{
        radius: radius,
        fillColor: '#00e5ff',
        color: '#ffffff',
        weight: 2,
        opacity: 1,
        fillOpacity: 0.55
      }}).addTo(map);

      let itemsHtml = cluster.reports.map(r => {{
        const catchText = (r.catch_min !== null && r.catch_max !== null)
          ? `${{r.catch_min}}〜${{r.catch_max}}本`
          : (r.catch_max !== null ? `最大${{r.catch_max}}本` : '本数未記載');
        const depthText = (r.depth_m_min !== null)
          ? (r.depth_m_min === r.depth_m_max ? `${{r.depth_m_min}}m` : `${{r.depth_m_min}}〜${{r.depth_m_max}}m`)
          : '水深未記載';
        const methodsText = (r.methods && r.methods.length > 0) ? r.methods.join('・') : '釣法未記載';
        const hitLine = r.hit_pattern ? `<br>・傾向: ${{escapeHtml(r.hit_pattern)}}` : '';

        return `
          <div class="popup-item">
            <strong>${{escapeHtml(r.boat_name)}}</strong>（${{escapeHtml(r.catch_date || '日付不明')}}）<br>
            ・釣果: <strong>${{escapeHtml(catchText)}}</strong> / ${{escapeHtml(r.size_note || 'サイズ未記載')}}<br>
            ・釣法: ${{escapeHtml(methodsText)}} / 水深: ${{escapeHtml(depthText)}}${{hitLine}}<br>
            <a href="${{escapeHtml(r.source_url)}}" target="_blank" rel="noopener noreferrer">公式釣果ページを見る ↗</a>
          </div>
        `;
      }}).join('');

      const popupHtml = `
        <div class="popup-title">${{escapeHtml(cluster.area_label)}}</div>
        ${{itemsHtml}}
      `;
      circle.bindPopup(popupHtml, {{ maxWidth: 320 }});
    }});

    // 2. 海況観測ブイ（7日間サマリー表付き）
    MAP_DATA.weather_buoys.forEach(buoy => {{
      const buoyIcon = L.divIcon({{
        className: 'custom-buoy-icon',
        html: '<div style="width:14px;height:14px;background:#ffb84d;border:2px solid #fff;border-radius:3px;box-shadow:0 0 10px #ffb84d;"></div>',
        iconSize: [14, 14],
        iconAnchor: [7, 7]
      }});

      const rowsHtml = (buoy.daily_summary || []).map(d => {{
        const color = d.level === 'danger' ? '#ff5c7c' : (d.level === 'warn' ? '#ffb84d' : '#2ee59d');
        const tempStr = d.avg_temp_c !== null ? `${{d.avg_temp_c}}℃` : '-';
        return `
          <tr>
            <td><strong>${{escapeHtml(d.date)}}</strong></td>
            <td style="color:${{color}};font-weight:700;">${{escapeHtml(d.status)}}</td>
            <td>${{escapeHtml(d.max_wind_ms)}}m/s</td>
            <td>${{escapeHtml(d.max_wave_m)}}m</td>
            <td>${{escapeHtml(tempStr)}}</td>
          </tr>
        `;
      }}).join('');

      const marker = L.marker([buoy.lat, buoy.lon], {{ icon: buoyIcon }}).addTo(map);
      const popupHtml = `
        <div class="popup-title" style="color:#ffb84d;">BUOY 7-DAY // ${{escapeHtml(buoy.point_name)}}</div>
        <div style="font-size:0.72rem;color:#7f9bb8;margin-bottom:4px;">※06:00〜14:00の最大風速・最大波高・平均水温</div>
        <table class="popup-weather-table">
          <thead>
            <tr>
              <th>DATE</th>
              <th>STATUS</th>
              <th>WIND</th>
              <th>WAVE</th>
              <th>TEMP</th>
            </tr>
          </thead>
          <tbody>
            ${{rowsHtml}}
          </tbody>
        </table>
      `;
      marker.bindPopup(popupHtml, {{ maxWidth: 350 }});
    }});

    // エリアフィルター
    document.querySelectorAll('.area-filter').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('.area-filter').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const filter = btn.dataset.filter;
        document.querySelectorAll('.main-catch-row').forEach(row => {{
          row.style.display = (filter === 'all' || row.dataset.area === filter) ? 'table-row' : 'none';
        }});
      }});
    }});

    // 海況観測地点タブ
    document.querySelectorAll('.weather-tab').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('.weather-tab').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const target = btn.dataset.target;
        document.querySelectorAll('.weather-panel').forEach(p => {{
          p.style.display = (p.id === 'panel-' + target) ? 'block' : 'none';
        }});
      }});
    }});
  </script>
</body>
</html>
"""


def main() -> int:
    configure_stdio()
    daily = get_latest_json(DATA_DIR, "20??-??-??.json")
    if not daily:
        print(f"エラー: {DATA_DIR} に日次データが見つかりません。", file=sys.stderr)
        return 1

    pred = get_latest_json(PRED_DIR, "*_weekend.json")
    SITE_DIR.mkdir(exist_ok=True)
    out_html = SITE_DIR / "index.html"
    out_html.write_text(render_html(daily, pred), encoding="utf-8")

    print(f"KANTO FISHING LAB コックピットUI生成完了: {out_html}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




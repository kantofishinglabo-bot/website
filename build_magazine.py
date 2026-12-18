"""蓄積された日次JSONデータと週末予測JSONから、クリーンなマリン雑誌風Webサイト(site/magazine.html)を生成する。"""

from __future__ import annotations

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

FISHING_AREA_COORDS = [
    {"keywords": ["湾奥浅場", "湾奥"], "label": "東京湾奥エリア（木場・浦安〜羽田沖）", "lat": 35.585, "lon": 139.835},
    {"keywords": ["川崎"], "label": "川崎沖エリア", "lat": 35.505, "lon": 139.775},
    {"keywords": ["本牧", "横浜", "根岸"], "label": "横浜・本牧沖エリア", "lat": 35.425, "lon": 139.695},
    {"keywords": ["八景", "富岡", "長浜"], "label": "金沢八景・富岡沖エリア", "lat": 35.345, "lon": 139.665},
    {"keywords": ["猿島", "横須賀"], "label": "猿島・横須賀沖エリア", "lat": 35.285, "lon": 139.705},
    {"keywords": ["走水", "観音崎"], "label": "観音崎・走水沖エリア", "lat": 35.260, "lon": 139.755},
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
        return "pill-ok"
    if "○" in level:
        return "pill-good"
    if "△" in level:
        return "pill-warn"
    return "pill-danger"


def area_category(departure_port: str | None) -> str:
    port = departure_port or ""
    if any(k in port for k in ("木場", "浦安", "湾奥", "川崎", "羽田", "品川")):
        return "inner"
    return "south"


def extract_max_cm(report: dict) -> int:
    if report.get("size_cm_max"):
        try:
            return int(report["size_cm_max"])
        except (ValueError, TypeError):
            pass
    note = str(report.get("size_note") or "")
    normalized = note.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    nums = [int(m) for m in re.findall(r"(\d{2,3})\s*(?:cm|㎝)", normalized, re.IGNORECASE)]
    return max(nums) if nums else 0


def resolve_fishing_coords(fishing_area: str | None, departure_port: str | None) -> dict:
    target_text = f"{fishing_area or ''} {departure_port or ''}"
    for entry in FISHING_AREA_COORDS:
        if any(kw in target_text for kw in entry["keywords"]):
            return entry
    return {"label": fishing_area or "東京湾エリア", "lat": 35.420, "lon": 139.750}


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
            "methods": r.get("methods") or [],
            "catch_min": r.get("catch_min"),
            "catch_max": r.get("catch_max"),
            "size_note": r.get("size_note"),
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


def render_magazine_html(daily: dict, pred: dict | None) -> str:
    jst = timezone(timedelta(hours=9))
    built_at = datetime.now(jst).strftime("%Y.%m.%d %H:%M JST")
    collected_date = esc(daily.get("collected_date", "不明"))
    reports = daily.get("catch_reports", [])
    weather_points = daily.get("marine_weather", {}).get("points", [])
    map_data_json = json.dumps(build_map_payload(reports, weather_points), ensure_ascii=False)

    # 1. 特集リード記事（週末予測＆マイボート向け出船状況インサイト）
    if pred:
        headline_html = f'<h2 class="editorial-headline">{esc(pred.get("headline", ""))}</h2>'
        trend_html = f'<p class="editorial-lead">{esc(pred.get("catch_trend_analysis", ""))}</p>'
        raw_lim = pred.get("data_limitations", "")
        limitations_html = f"""
        <aside class="myboat-note">
          <div class="note-kicker">FIELD NOTE &amp; MY-BOAT INSIGHT｜未出船エリア・魚群動向の考察</div>
          <p>{esc(raw_lim)}</p>
        </aside>
        """

        area_cards = []
        for af in pred.get("area_forecasts", []):
            level = af.get("comfort_level", "")
            b_cls = badge_class_for_comfort(level)
            area_cards.append(f"""
            <div class="guide-card">
              <div class="guide-meta">
                <span class="guide-date">{esc(af.get("target_date"))}</span>
                <span class="status-pill {b_cls}">{esc(level)}</span>
              </div>
              <h3 class="guide-title">{esc(af.get("area_name"))}</h3>
              <p class="guide-text"><strong>海況見通し：</strong>{esc(af.get("weather_summary"))}</p>
              <p class="guide-text"><strong>攻略アプローチ：</strong>{esc(af.get("tactical_advice"))}</p>
            </div>
            """)
        area_forecasts_html = "\n".join(area_cards)

        ev_items = []
        for src in pred.get("evidence_sources", []):
            ev_items.append(
                f'<li><a href="{esc(src.get("url"))}" target="_blank" rel="noopener noreferrer">{esc(src.get("title"))}</a></li>'
            )
        evidence_html = "\n".join(ev_items)
    else:
        headline_html = '<h2 class="editorial-headline">週末釣行ガイドは次回データ更新後に公開されます。</h2>'
        trend_html = ""
        limitations_html = ""
        area_forecasts_html = ""
        evidence_html = '<li><a href="https://open-meteo.com/" target="_blank" rel="noopener noreferrer">Open-Meteo Weather &amp; Marine API</a></li>'

    # 2. 船宿ログカード（クリーンなエディトリアル調）
    report_cards = []
    for r in reports:
        cat = area_category(r.get("departure_port"))
        methods = r.get("methods") or []
        method_tags = "".join(f'<span class="mag-tag tag-method">{esc(m)}</span>' for m in methods)
        if not method_tags:
            method_tags = '<span class="mag-tag tag-muted">釣法未記載</span>'

        c_min = r.get("catch_min")
        c_max = r.get("catch_max")
        if c_min is not None and c_max is not None:
            catch_str = f"{c_min}〜{c_max} 本"
        elif c_max is not None:
            catch_str = f"最大 {c_max} 本"
        else:
            catch_str = "本数未記載"

        max_cm = extract_max_cm(r)
        dragon_tag = '<span class="dragon-pill">DRAGON 110cm+</span>' if max_cm >= 110 else ""
        size_str = esc(r.get("size_note") or (f"最大 {max_cm} cm" if max_cm else "サイズ未記載"))

        d_min = r.get("depth_m_min")
        d_max = r.get("depth_m_max")
        if d_min is not None and d_max is not None:
            depth_str = f"{d_min}m" if d_min == d_max else f"{d_min}〜{d_max}m"
        elif d_min is not None:
            depth_str = f"{d_min}m"
        else:
            depth_str = "水深未記載"

        hit = r.get("hit_pattern")
        hit_html = f'<div class="mag-pattern"><strong>ヒットパターン：</strong>{esc(hit)}</div>' if hit else ""
        src_url = r.get("source_meta", {}).get("source_url", "#")

        report_cards.append(f"""
        <article class="log-card" data-area="{cat}">
          <div class="log-top">
            <div>
              <span class="log-boat">{esc(r.get("boat_name"))}</span>
              <span class="log-port">{esc(r.get("departure_port"))}</span>
              {dragon_tag}
            </div>
            <time class="log-date">{esc(r.get("catch_date") or "日付未記載")}</time>
          </div>

          <div class="log-tags">
            <span class="mag-tag tag-area">実釣エリア：{esc(r.get("fishing_area") or "未記載")}</span>
            {method_tags}
          </div>

          <dl class="log-metrics">
            <div>
              <dt>釣果数</dt>
              <dd>{esc(catch_str)}</dd>
            </div>
            <div>
              <dt>サイズ</dt>
              <dd>{size_str}</dd>
            </div>
            <div>
              <dt>水深レンジ</dt>
              <dd>{esc(depth_str)}</dd>
            </div>
          </dl>

          {hit_html}

          <div class="log-link">
            <a href="{esc(src_url)}" target="_blank" rel="noopener noreferrer">船宿の公式釣果記事を読む →</a>
          </div>
        </article>
        """)
    reports_html = "\n".join(report_cards) if report_cards else "<p>表示できる釣果データがありません。</p>"

    # 3. 7日間海況予報
    weather_tabs = []
    weather_panels = []
    for idx, pt in enumerate(weather_points):
        active_cls = "active" if idx == 0 else ""
        pid = esc(pt.get("point_id", f"pt_{idx}"))
        pname = esc(pt.get("point_name", "観測地点"))
        weather_tabs.append(
            f'<button class="mag-tab weather-tab {active_cls}" data-target="{pid}">{pname}</button>'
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
                badge_cls = "w-danger"
                status_label = "荒天警戒"
            elif max_w >= 7.0:
                badge_cls = "w-warn"
                status_label = "やや風強"
            else:
                badge_cls = "w-ok"
                status_label = "出船目安◎"

            summary_cards.append(f"""
            <div class="week-card">
              <div class="week-date">{esc(d_key[5:])}</div>
              <span class="week-badge {badge_cls}">{status_label}</span>
              <div class="week-wind">最大風 <strong>{max_w:.1f}</strong> m/s</div>
              <div class="week-sub">波 {max_wv:.2f}m ・ 水温 {avg_t}℃</div>
            </div>
            """)

        display_style = "block" if idx == 0 else "none"
        weather_panels.append(f"""
        <div class="weather-panel" id="panel-{pid}" style="display:{display_style};">
          <div class="week-grid">
            {"".join(summary_cards)}
          </div>
          <details class="hourly-box">
            <summary>時間帯別の詳細気象データ（7日間・06:00〜14:00）を表示する</summary>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>日時（JST）</th>
                    <th>風速</th>
                    <th>風向</th>
                    <th>波高</th>
                    <th>海面水温</th>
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
  <title>KANTO FISHING LAB｜東京湾タチウオ 釣果＆海況ガイド</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="" />
  <style>
    :root {{
      --bg: #f7f6f2;
      --surface: #ffffff;
      --sand: #efeae0;
      --navy: #0f2942;
      --ocean: #026aa7;
      --ocean-soft: #e6f2f8;
      --text: #1e293b;
      --muted: #64748b;
      --border: #e2dfd7;
      --ok-bg: #dcfce7;
      --ok-fg: #166534;
      --warn-bg: #fef3c7;
      --warn-fg: #92400e;
      --danger-bg: #fee2e2;
      --danger-fg: #991b1b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.75;
    }}
    /* マガジンヘッダー */
    .mag-header {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 24px 20px 20px;
    }}
    .mag-header-inner {{
      max-width: 1080px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 14px;
    }}
    .mag-kicker {{
      font-size: 0.74rem;
      font-weight: 700;
      letter-spacing: 0.14em;
      color: var(--ocean);
      text-transform: uppercase;
      margin-bottom: 4px;
    }}
    .mag-title {{
      margin: 0;
      font-family: Georgia, "Yu Mincho", "Hiragino Mincho ProN", serif;
      font-size: 1.85rem;
      font-weight: 700;
      letter-spacing: 0.06em;
      color: var(--navy);
      line-height: 1.2;
    }}
    .mag-subtitle {{
      font-size: 0.86rem;
      color: var(--muted);
      margin-top: 4px;
    }}
    .issue-meta {{
      text-align: right;
      font-size: 0.8rem;
      color: var(--muted);
    }}
    .issue-pill {{
      display: inline-block;
      background: var(--sand);
      color: var(--navy);
      font-weight: 700;
      padding: 4px 12px;
      border-radius: 999px;
      margin-bottom: 4px;
    }}
    .container {{
      max-width: 1080px;
      margin: 0 auto;
      padding: 28px 20px 64px;
    }}
    /* 特集リードセクション */
    .editorial-feature {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px 30px;
      box-shadow: 0 4px 20px rgba(15, 41, 66, 0.04);
    }}
    .feature-label {{
      display: inline-block;
      font-size: 0.75rem;
      font-weight: 700;
      letter-spacing: 0.1em;
      color: var(--ocean);
      background: var(--ocean-soft);
      padding: 3px 10px;
      border-radius: 4px;
      margin-bottom: 12px;
    }}
    .editorial-headline {{
      margin: 0 0 14px;
      font-family: "Yu Mincho", "Hiragino Mincho ProN", Georgia, serif;
      font-size: 1.38rem;
      line-height: 1.5;
      color: var(--navy);
    }}
    .editorial-lead {{
      margin: 0 0 18px;
      font-size: 0.98rem;
      color: #334155;
    }}
    .myboat-note {{
      background: var(--sand);
      border-left: 4px solid var(--navy);
      border-radius: 0 10px 10px 0;
      padding: 14px 18px;
    }}
    .note-kicker {{
      font-size: 0.76rem;
      font-weight: 800;
      letter-spacing: 0.06em;
      color: var(--navy);
      margin-bottom: 4px;
    }}
    .myboat-note p {{
      margin: 0;
      font-size: 0.88rem;
      color: #334155;
    }}
    /* セクション見出し */
    .section-head {{
      margin: 40px 0 16px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 10px;
      border-bottom: 2px solid var(--navy);
      padding-bottom: 8px;
    }}
    .section-head h2 {{
      margin: 0;
      font-family: "Yu Mincho", "Hiragino Mincho ProN", Georgia, serif;
      font-size: 1.25rem;
      color: var(--navy);
    }}
    .section-en {{
      font-family: sans-serif;
      font-size: 0.75rem;
      font-weight: 700;
      letter-spacing: 0.1em;
      color: var(--ocean);
      display: block;
    }}
    /* マップフレーム */
    .map-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      overflow: hidden;
      box-shadow: 0 4px 20px rgba(15, 41, 66, 0.04);
    }}
    #tokyo-bay-map {{
      width: 100%;
      height: 450px;
    }}
    .map-caption {{
      padding: 12px 18px;
      background: var(--surface);
      border-top: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      gap: 18px;
      font-size: 0.82rem;
      color: var(--muted);
    }}
    .cap-item {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .dot-blue {{
      width: 12px;
      height: 12px;
      border-radius: 50%;
      background: #0284c7;
      border: 2px solid #fff;
      box-shadow: 0 0 0 1px #0284c7;
      display: inline-block;
    }}
    .dot-amber {{
      width: 12px;
      height: 12px;
      border-radius: 3px;
      background: #d97706;
      border: 2px solid #fff;
      box-shadow: 0 0 0 1px #d97706;
      display: inline-block;
    }}
    /* カードグリッド */
    .grid-2 {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(310px, 1fr));
      gap: 18px;
    }}
    .guide-card, .log-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      box-shadow: 0 2px 12px rgba(15, 41, 66, 0.03);
    }}
    .guide-meta, .log-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 10px;
    }}
    .guide-date, .log-date {{
      font-size: 0.82rem;
      font-weight: 700;
      color: var(--muted);
    }}
    .status-pill {{
      font-size: 0.78rem;
      font-weight: 700;
      padding: 3px 10px;
      border-radius: 999px;
    }}
    .pill-ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
    .pill-good {{ background: var(--ocean-soft); color: var(--ocean); }}
    .pill-warn {{ background: var(--warn-bg); color: var(--warn-fg); }}
    .pill-danger {{ background: var(--danger-bg); color: var(--danger-fg); }}
    .guide-title {{
      margin: 0 0 10px;
      font-size: 1.06rem;
      color: var(--navy);
    }}
    .guide-text {{
      margin: 6px 0 0;
      font-size: 0.9rem;
      color: #334155;
    }}
    /* タブボタン */
    .tab-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .mag-tab {{
      background: var(--surface);
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 6px 14px;
      border-radius: 999px;
      cursor: pointer;
      font-size: 0.83rem;
      font-weight: 700;
      transition: all 0.15s;
    }}
    .mag-tab.active {{
      background: var(--navy);
      color: #ffffff;
      border-color: var(--navy);
    }}
    /* 釣果ログカード */
    .log-boat {{
      font-weight: 800;
      font-size: 1.04rem;
      color: var(--navy);
    }}
    .log-port {{
      font-size: 0.82rem;
      color: var(--muted);
      margin-left: 4px;
    }}
    .dragon-pill {{
      display: inline-block;
      font-size: 0.7rem;
      font-weight: 800;
      background: var(--navy);
      color: #fbbf24;
      padding: 2px 8px;
      border-radius: 4px;
      margin-left: 6px;
      vertical-align: middle;
    }}
    .log-tags {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 14px;
    }}
    .mag-tag {{
      font-size: 0.78rem;
      padding: 2px 10px;
      border-radius: 6px;
      font-weight: 600;
    }}
    .tag-area {{ background: var(--sand); color: var(--navy); }}
    .tag-method {{ background: var(--ocean-soft); color: var(--ocean); }}
    .tag-muted {{ background: #f1f5f9; color: #94a3b8; }}
    .log-metrics {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      margin: 0 0 12px;
      background: var(--bg);
      border-radius: 10px;
      padding: 10px;
    }}
    .log-metrics dt {{
      font-size: 0.72rem;
      color: var(--muted);
    }}
    .log-metrics dd {{
      margin: 2px 0 0;
      font-size: 0.92rem;
      font-weight: 800;
      color: var(--navy);
    }}
    .mag-pattern {{
      font-size: 0.86rem;
      color: #334155;
      background: #f8fafc;
      border-left: 3px solid var(--ocean);
      padding: 7px 10px;
      border-radius: 0 6px 6px 0;
    }}
    .log-link {{
      margin-top: 12px;
      text-align: right;
      font-size: 0.82rem;
      font-weight: 700;
    }}
    a {{
      color: var(--ocean);
      text-decoration: none;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    /* 7日間予報カード */
    .week-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }}
    .week-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 10px;
      text-align: center;
    }}
    .week-date {{
      font-weight: 800;
      font-size: 0.86rem;
      color: var(--navy);
    }}
    .week-badge {{
      display: inline-block;
      font-size: 0.72rem;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 999px;
      margin: 5px 0;
    }}
    .w-ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
    .w-warn {{ background: var(--warn-bg); color: var(--warn-fg); }}
    .w-danger {{ background: var(--danger-bg); color: var(--danger-fg); }}
    .week-wind {{
      font-size: 0.85rem;
      color: var(--text);
    }}
    .week-sub {{
      font-size: 0.76rem;
      color: var(--muted);
      margin-top: 2px;
    }}
    .hourly-box {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 16px;
    }}
    .hourly-box summary {{
      cursor: pointer;
      font-weight: 700;
      font-size: 0.88rem;
      color: var(--navy);
    }}
    .table-wrap {{
      overflow-x: auto;
      margin-top: 12px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.84rem;
      white-space: nowrap;
    }}
    th, td {{
      padding: 8px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
    }}
    th {{
      background: var(--sand);
      color: var(--navy);
      font-weight: 700;
    }}
    .warn-cell {{
      color: var(--danger-fg);
      font-weight: 700;
    }}
    .ref-list {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 20px 16px 36px;
      margin: 0;
      font-size: 0.88rem;
    }}
    .ref-list li {{
      margin-bottom: 6px;
    }}
    /* ポップアップ（ライトテーマ最適化） */
    .leaflet-popup-content-wrapper {{
      background: #ffffff;
      color: #1e293b;
      border-radius: 12px;
      box-shadow: 0 8px 24px rgba(15, 41, 66, 0.18);
    }}
    .popup-title {{
      font-weight: 800;
      font-size: 0.94rem;
      color: #0f2942;
      margin-bottom: 6px;
      border-bottom: 2px solid #efeae0;
      padding-bottom: 4px;
    }}
    .popup-item {{
      margin-bottom: 8px;
      padding-bottom: 6px;
      border-bottom: 1px dashed #e2dfd7;
      font-size: 0.82rem;
      line-height: 1.5;
    }}
    .popup-item:last-child {{
      border-bottom: none;
      margin-bottom: 0;
      padding-bottom: 0;
    }}
    .popup-weather-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.76rem;
      margin-top: 4px;
    }}
    .popup-weather-table th, .popup-weather-table td {{
      padding: 4px 5px;
      border-bottom: 1px solid #e2dfd7;
      text-align: center;
      white-space: nowrap;
    }}
    .popup-weather-table th {{
      background: #efeae0;
      color: #0f2942;
    }}
  </style>
</head>
<body>
  <header class="mag-header">
    <div class="mag-header-inner">
      <div>
        <div class="mag-kicker">OFFSHORE DATA &amp; MARINE JOURNAL</div>
        <h1 class="mag-title">KANTO FISHING LAB</h1>
        <div class="mag-subtitle">特集：東京湾タチウオ リアルタイム海況・釣果インテリジェンス</div>
      </div>
      <div class="issue-meta">
        <div class="issue-pill">DATA ISSUE: {collected_date}</div>
        <div>Updated {esc(built_at)}</div>
      </div>
    </div>
  </header>

  <main class="container">
    <!-- 1. 特集リード（週末結論＆マイボート視点の考察） -->
    <section class="editorial-feature">
      <span class="feature-label">WEEKEND OUTLOOK // 今週末の釣行展望</span>
      {headline_html}
      {trend_html}
      {limitations_html}
    </section>

    <!-- 2. 東京湾チャート -->
    <div class="section-head">
      <h2><span class="section-en">TOKYO BAY CHART</span>東京湾リアルタイム釣果＆7日間海況マップ</h2>
    </div>
    <div class="map-card">
      <div id="tokyo-bay-map"></div>
      <div class="map-caption">
        <div class="cap-item"><span class="dot-blue"></span>実釣エリア別・最新釣果（クリックで船宿実績を表示）</div>
        <div class="cap-item"><span class="dot-amber"></span>Open-Meteo 海況観測ブイ（クリックで7日間予報を表示）</div>
      </div>
    </div>

    <!-- 3. エリア別攻略ガイド -->
    <div class="section-head">
      <h2><span class="section-en">AREA STRATEGY</span>エリア・日程別の海況と推奨タクティクス</h2>
    </div>
    <div class="grid-2">
      {area_forecasts_html}
    </div>

    <!-- 4. 船宿別最新ログ -->
    <div class="section-head">
      <h2><span class="section-en">VESSEL CATCH LOGS</span>船宿別・最新タチウオ釣果記録（全 {len(reports)} 件）</h2>
      <div class="tab-row">
        <button class="mag-tab area-filter active" data-filter="all">すべて</button>
        <button class="mag-tab area-filter" data-filter="inner">湾奥・川崎エリア</button>
        <button class="mag-tab area-filter" data-filter="south">横浜・横須賀・走水</button>
      </div>
    </div>
    <div class="grid-2" id="catch-list">
      {reports_html}
    </div>

    <!-- 5. 7日間海況予報 -->
    <div class="section-head">
      <h2><span class="section-en">7-DAY MARINE FORECAST</span>東京湾3地点・週間海況予報（06:00〜14:00）</h2>
      <div class="tab-row">
        {"".join(weather_tabs)}
      </div>
    </div>
    {"".join(weather_panels)}

    <!-- 6. 根拠ソース -->
    <div class="section-head">
      <h2><span class="section-en">PRIMARY SOURCES</span>本レポートの根拠・一次情報ソース一覧</h2>
    </div>
    <ul class="ref-list">
      {evidence_html}
    </ul>
  </main>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
  <script>
    const MAP_DATA = {map_data_json};

    const map = L.map('tokyo-bay-map').setView([35.41, 139.75], 10);

    L.tileLayer('https://cyberjapandata.gsi.go.jp/xyz/pale/{{z}}/{{x}}/{{y}}.png', {{
      attribution: '<a href="https://maps.gsi.go.jp/development/ichiran.html" target="_blank">国土地理院</a>',
      maxZoom: 16
    }}).addTo(map);

    function escapeHtml(str) {{
      if (str === null || str === undefined) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }}

    MAP_DATA.catch_clusters.forEach(cluster => {{
      const radius = Math.max(14, Math.min(30, 12 + (cluster.max_catch || 5) * 1.3));
      const circle = L.circleMarker([cluster.lat, cluster.lon], {{
        radius: radius,
        fillColor: '#0284c7',
        color: '#ffffff',
        weight: 2.5,
        opacity: 1,
        fillOpacity: 0.72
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
            <a href="${{escapeHtml(r.source_url)}}" target="_blank" rel="noopener noreferrer">公式釣果ページを見る →</a>
          </div>
        `;
      }}).join('');

      const popupHtml = `
        <div class="popup-title">${{escapeHtml(cluster.area_label)}}</div>
        ${{itemsHtml}}
      `;
      circle.bindPopup(popupHtml, {{ maxWidth: 320 }});
    }});

    MAP_DATA.weather_buoys.forEach(buoy => {{
      const buoyIcon = L.divIcon({{
        className: 'custom-buoy-icon',
        html: '<div style="width:14px;height:14px;background:#d97706;border:2px solid #fff;border-radius:3px;box-shadow:0 2px 6px rgba(0,0,0,0.35);"></div>',
        iconSize: [14, 14],
        iconAnchor: [7, 7]
      }});

      const rowsHtml = (buoy.daily_summary || []).map(d => {{
        const color = d.level === 'danger' ? '#991b1b' : (d.level === 'warn' ? '#92400e' : '#166534');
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
        <div class="popup-title">海況7日間予報：${{escapeHtml(buoy.point_name)}}</div>
        <div style="font-size:0.74rem;color:#64748b;margin-bottom:4px;">※06:00〜14:00の最大風速・最大波高・平均水温</div>
        <table class="popup-weather-table">
          <thead>
            <tr>
              <th>日付</th>
              <th>目安</th>
              <th>最大風</th>
              <th>波高</th>
              <th>水温</th>
            </tr>
          </thead>
          <tbody>
            ${{rowsHtml}}
          </tbody>
        </table>
      `;
      marker.bindPopup(popupHtml, {{ maxWidth: 350 }});
    }});

    document.querySelectorAll('.area-filter').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('.area-filter').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const filter = btn.dataset.filter;
        document.querySelectorAll('.log-card').forEach(card => {{
          card.style.display = (filter === 'all' || card.dataset.area === filter) ? 'block' : 'none';
        }});
      }});
    }});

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
    daily = get_latest_json(DATA_DIR, "*.json")
    if not daily:
        print(f"エラー: {DATA_DIR} に日次データが見つかりません。", file=sys.stderr)
        return 1

    pred = get_latest_json(PRED_DIR, "*_weekend.json")
    SITE_DIR.mkdir(exist_ok=True)
    out_html = SITE_DIR / "magazine.html"
    out_html.write_text(render_magazine_html(daily, pred), encoding="utf-8")

    print(f"KANTO FISHING LAB マリン雑誌風UI生成完了: {out_html}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
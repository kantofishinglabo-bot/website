"""東京湾タチウオ船宿の釣果データと海況予報を統合し、1日1回のAPIコールで日次JSON保存する。"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
BOATS_PATH = BASE_DIR / "boats.json"
DATA_DIR = BASE_DIR / "data"
MODELS_PRIORITY = ["gemini-3.5-flash-lite"]
TACHIUO_PATTERN = re.compile(r"タチウオ|太刀魚|タチ魚")

ENCODING_ALIASES = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "sjis": "cp932",
    "x-sjis": "cp932",
    "windows-31j": "cp932",
    "ms932": "cp932",
    "cp932": "cp932",
    "euc-jp": "euc_jp",
    "euc_jp": "euc_jp",
    "eucjp": "euc_jp",
    "x-euc-jp": "euc_jp",
}
FALLBACK_ENCODINGS = ("utf-8", "cp932", "euc_jp")

WEATHER_POINTS = [
    {"point_id": "haneda_kawasaki", "name": "羽田・川崎沖（湾奥）", "lat": 35.53, "lon": 139.83},
    {"point_id": "yokohama_honmoku", "name": "横浜・本牧沖", "lat": 35.43, "lon": 139.68},
    {"point_id": "futtsu_oki", "name": "富津・第二海堡周辺", "lat": 35.31, "lon": 139.75},
    {"point_id": "kannonzaki_hashirimizu", "name": "観音崎・走水沖", "lat": 35.26, "lon": 139.75},
    {"point_id": "kurihama_kenzaki", "name": "久里浜・剣崎沖（湾口）", "lat": 35.15, "lon": 139.70},
]


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


class BatchTachiuoCatch(BaseModel):
    source_index: int = Field(
        description="入力テキストの『=== [SOURCE_INDEX: N] ===』で指定された番号N（整数）",
    )
    catch_date: str | None = Field(
        None,
        description="その釣果の釣行日（YYYY-MM-DD形式）。本文の日付から特定できる場合のみ。無ければ null。",
    )
    fishing_area: str | None = Field(
        None,
        description="実釣ポイント（例：走水・観音崎沖、湾奥浅場、横浜沖）。本文に明記があるときだけ。無ければ null。",
    )
    methods: list[str] = Field(
        default_factory=list,
        description="釣法リスト。本文に『ジグ』『ジギング』の記載があれば『ジギング』、『テンヤ』があれば『テンヤ』、『天秤』『エサ』があれば『天秤』に正規化して格納。記載がなければ空配列。",
    )
    catch_min: int | None = Field(
        None,
        description="最低釣果数（整数）。範囲表記の最小値など本文に明記されたときだけ。無ければ null。",
    )
    catch_max: int | None = Field(
        None,
        description="竿頭釣果数（整数）。最大値が明記されたときだけ。無ければ null。",
    )
    size_cm_max: int | None = Field(
        None,
        description="最大サイズのcm（整数）。本文にcmで明記されたときだけ。指表記のみの場合は換算せず null。",
    )
    size_note: str | None = Field(
        None,
        description="サイズの原文表記（例：指4〜6本、75〜113cm）。記載が無ければ null。",
    )
    depth_m_min: int | None = Field(
        None,
        description="水深の下限m（整数）。本文に数値で明記されたときだけ。無ければ null。",
    )
    depth_m_max: int | None = Field(
        None,
        description="水深の上限m（整数）。単一値なら下限と同じ値。無ければ null。",
    )
    hit_pattern: str | None = Field(
        None,
        description="ヒットルアー・重さ（g）・カラー・エサ・タナの傾向。本文の記述があるときだけ転記。無ければ null。",
    )


class BatchTachiuoExtraction(BaseModel):
    reports: list[BatchTachiuoCatch] = Field(
        description="魚種がタチウオまたは太刀魚と明記された釣果のみ。他魚種（アジ・サワラ・カワハギ等）は除外。該当が無ければ空配列。",
    )


def normalize_encoding(name: str) -> str | None:
    key = name.strip().strip("\"'").lower().replace(" ", "")
    return ENCODING_ALIASES.get(key)


def declared_charset(content: bytes, content_type: str) -> str | None:
    header = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
    if header:
        found = normalize_encoding(header.group(1))
        if found:
            return found
    meta = re.search(br"charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", content[:8000], re.IGNORECASE)
    if meta:
        return normalize_encoding(meta.group(1).decode("ascii", "ignore"))
    return None


def decode_html(content: bytes, content_type: str) -> str:
    declared = declared_charset(content, content_type)
    candidates = [declared] if declared else []
    for enc in FALLBACK_ENCODINGS:
        if enc not in candidates:
            candidates.append(enc)

    best: tuple[int, str] | None = None
    for enc in candidates:
        try:
            text = content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        score = len(re.findall(r"[ぁ-んァ-ヶ一-龯]", text)) - text.count("\ufffd") * 10
        if best is None or score > best[0]:
            best = (score, text)
        if enc == declared and "\ufffd" not in text and score > 0:
            return text
    if best:
        return best[1]
    raise UnicodeError("文字コードを判定できませんでした。")


def fetch_html(url: str) -> tuple[str, str]:
    res = requests.get(url, timeout=25, headers={"User-Agent": "tokyo-bay-tachiuo-collector/1.0"})
    res.raise_for_status()
    html = decode_html(res.content, res.headers.get("content-type", ""))
    jst = timezone(timedelta(hours=9))
    fetched_at = datetime.now(jst).isoformat(timespec="seconds")
    return html, fetched_at


def html_to_clean_text(html: str, url: str = "") -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
        tag.decompose()
    if "fishing-v.jp" in url:
        target_node = soup.body or soup
    else:
        target_node = soup.select_one("article, .entry-content, .post-content, main") or soup.body or soup
    text = target_node.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # 釣りビジョン（fishing-v.jp）は「〇〇の釣果情報」から「〇〇の店舗情報」までを切り出す
    if "fishing-v.jp" in url:
        m_start = re.search(r"[^\n]+の釣果情報", text)
        if m_start:
            text = text[m_start.start():]
        m_end = re.search(r"[^\n]+の店舗情報", text)
        if m_end:
            text = text[:m_end.start()]
    return text.strip()


def get_article_links(list_url: str, selector: str, max_links: int = 3) -> list[str]:
    html, _ = fetch_html(list_url)
    soup = BeautifulSoup(html, "html.parser")
    base_domain = urlparse(list_url).netloc
    links: list[str] = []
    for a in soup.select(selector):
        href = a.get("href")
        if not href:
            continue
        full_url = urljoin(list_url, href)
        parsed = urlparse(full_url)
        if (
            parsed.netloc == base_domain
            and full_url != list_url
            and "/category/" not in parsed.path
            and "/tag/" not in parsed.path
            and "/page/" not in parsed.path
            and full_url not in links
        ):
            links.append(full_url)
        if len(links) >= max_links:
            break
    return links


def extract_all_sources_in_one_call(sources: list[dict], client: genai.Client) -> list[BatchTachiuoCatch]:
    if not sources:
        return []

    blocks = []
    for src in sources:
        blocks.append(
            f"=== [SOURCE_INDEX: {src['index']}] 船宿: {src['boat_name']} ===\n"
            f"{src['text'][:3500]}"
        )
    combined_text = "\n\n".join(blocks)

    prompt = (
        "以下は東京湾の複数船宿の釣果ページ本文を連結したものです。\n"
        "各セクションの『=== [SOURCE_INDEX: N] ===』ごとに、魚種が「タチウオ」または「太刀魚」と明記されている釣果だけを抽出してください。\n"
        "【厳守ルール】\n"
        "1. 抽出した各レコードには、必ず元のセクション番号 N を `source_index` に設定してください。別セクションの情報を混ぜないでください。\n"
        "2. アジ、サワラ、カワハギなど他魚種の釣果・水深・サイズは絶対に混ぜないでください。\n"
        "3. 本文に書かれていない項目は推測せず、必ず null を返してください。\n"
        "4. methods は本文中に『ジグ』『ジギング』の記載があれば『ジギング』、『テンヤ』があれば『テンヤ』、『天秤』『エサ』があれば『天秤』に正規化してリストに入れてください。\n"
        "5. 『指5本』など指表記のみのサイズは cm に換算せず、size_cm_max は null、size_note に原文を入れてください。\n"
        "6. 水深は本文に m（メートル）の数値が明記されているときだけ入れてください。\n\n"
        f"{combined_text}"
    )

    last_err: Exception | None = None
    for target_model in MODELS_PRIORITY:
        for attempt in range(2):
            try:
                print(f"  -> 一括抽出API実行中 (モデル: {target_model}, 試行 {attempt + 1}/2)...")
                response = client.models.generate_content(
                    model=target_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0,
                        response_mime_type="application/json",
                        response_schema=BatchTachiuoExtraction,
                    ),
                )
                parsed = response.parsed
                if isinstance(parsed, BatchTachiuoExtraction):
                    return parsed.reports
                if isinstance(parsed, dict):
                    return BatchTachiuoExtraction.model_validate(parsed).reports
                if response.text:
                    return BatchTachiuoExtraction.model_validate_json(response.text).reports
                return []
            except Exception as e:
                last_err = e
                err_str = str(e)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                    print(f"  -> {target_model} の日次枠上限(429)のため、即座に次のモデルへ切り替えます。")
                    break
                wait_sec = 5 * (attempt + 1)
                print(f"  -> {target_model} 一時エラーのため {wait_sec}秒待機: {e}")
                time.sleep(wait_sec)

    if last_err:
        raise last_err
    return []


def fetch_weather_forecast() -> dict:
    jst = timezone(timedelta(hours=9))
    fetched_at = datetime.now(jst).isoformat(timespec="seconds")
    points_data = []

    for pt in WEATHER_POINTS:
        w_url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={pt['lat']}&longitude={pt['lon']}"
            "&hourly=wind_speed_10m,wind_direction_10m&wind_speed_unit=ms&timezone=Asia%2FTokyo&forecast_days=7"
        )
        m_url = (
            f"https://marine-api.open-meteo.com/v1/marine?latitude={pt['lat']}&longitude={pt['lon']}"
            "&hourly=wave_height,sea_surface_temperature&timezone=Asia%2FTokyo&forecast_days=7"
        )
        w_res = requests.get(w_url, timeout=15).json()
        m_res = requests.get(m_url, timeout=15).json()

        hourly_records = []
        times = w_res.get("hourly", {}).get("time", [])
        winds = w_res.get("hourly", {}).get("wind_speed_10m", [])
        dirs = w_res.get("hourly", {}).get("wind_direction_10m", [])
        waves = m_res.get("hourly", {}).get("wave_height", [])
        temps = m_res.get("hourly", {}).get("sea_surface_temperature", [])

        for i, t in enumerate(times):
            hour = int(t.split("T")[1].split(":")[0])
            if 6 <= hour <= 14:
                hourly_records.append({
                    "time": t,
                    "wind_speed_ms": winds[i] if i < len(winds) else None,
                    "wind_dir_deg": dirs[i] if i < len(dirs) else None,
                    "wave_height_m": waves[i] if i < len(waves) else None,
                    "sea_temp_c": temps[i] if i < len(temps) else None,
                })

        points_data.append({
            "point_id": pt["point_id"],
            "point_name": pt["name"],
            "lat": pt["lat"],
            "lon": pt["lon"],
            "hourly_fishing_window": hourly_records,
        })

    return {
        "source_meta": {
            "source_name": "Open-Meteo Weather & Marine API",
            "fetched_at": fetched_at,
        },
        "points": points_data,
    }


def main() -> int:
    configure_stdio()
    load_dotenv(BASE_DIR / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("エラー: .env に GEMINI_API_KEY が設定されていません。", file=sys.stderr)
        return 1

    if not BOATS_PATH.exists():
        print(f"エラー: {BOATS_PATH} が見つかりません。", file=sys.stderr)
        return 1

    boats = json.loads(BOATS_PATH.read_text(encoding="utf-8"))
    client = genai.Client(api_key=api_key)
    jst = timezone(timedelta(hours=9))
    now_jst = datetime.now(jst)
    today_str = now_jst.strftime("%Y-%m-%d")

    candidate_sources: list[dict] = []
    source_map: dict[int, dict] = {}
    idx_counter = 1

    print(f"=== 東京湾タチウオ日次データ収集開始 ({today_str}) ===")

    for boat in boats:
        boat_id = boat["boat_id"]
        boat_name = boat["boat_name"]
        departure_port = boat["departure_port"]
        catch_url = boat["catch_url"]
        page_type = boat.get("page_type", "single_page")

        print(f"\n[{boat_name}] 取得開始: {catch_url}")
        target_urls = [catch_url]
        if page_type == "article_list" and boat.get("link_selector"):
            try:
                target_urls = get_article_links(catch_url, boat["link_selector"], max_links=5)
                print(f"  -> 最新記事リンク {len(target_urls)} 件を検出")
            except Exception as e:
                print(f"  -> 一覧リンク取得エラー: {e}")
                continue

        for url in target_urls:
            try:
                html, fetched_at = fetch_html(url)
                clean_text = html_to_clean_text(html, url)
                if not TACHIUO_PATTERN.search(clean_text):
                    print(f"  -> {url} : タチウオ記載なし（スキップ）")
                    continue

                src_info = {
                    "index": idx_counter,
                    "boat_id": boat_id,
                    "boat_name": boat_name,
                    "departure_port": departure_port,
                    "url": url,
                    "fetched_at": fetched_at,
                    "text": clean_text,
                }
                candidate_sources.append(src_info)
                source_map[idx_counter] = src_info
                print(f"  -> {url} : 抽出対象としてキューに追加 (INDEX={idx_counter})")
                idx_counter += 1
            except Exception as e:
                print(f"  -> 取得エラー ({url}): {e}")

    print(f"\n[AI一括構造化] タチウオ記載あり {len(candidate_sources)} ページを1回のAPIコールで抽出中...")
    extracted_items = extract_all_sources_in_one_call(candidate_sources, client)

    all_reports = []
    for item in extracted_items:
        src = source_map.get(item.source_index)
        if not src:
            continue
        item_dict = item.model_dump(exclude={"source_index"})
        record = {
            "boat_id": src["boat_id"],
            "boat_name": src["boat_name"],
            "departure_port": src["departure_port"],
            **item_dict,
            "source_meta": {
                "source_url": src["url"],
                "fetched_at": src["fetched_at"],
            },
        }
        all_reports.append(record)

    print("\n[海況予報] Open-Meteo から東京湾3地点の予報を取得中...")
    weather_data = fetch_weather_forecast()

    DATA_DIR.mkdir(exist_ok=True)
    output_file = DATA_DIR / f"{today_str}.json"
    daily_payload = {
        "collected_date": today_str,
        "generated_at": now_jst.isoformat(timespec="seconds"),
        "total_reports": len(all_reports),
        "catch_reports": all_reports,
        "marine_weather": weather_data,
    }

    output_file.write_text(json.dumps(daily_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== 完了！保存先: {output_file} (計 {len(all_reports)} 件の釣果を統合) ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

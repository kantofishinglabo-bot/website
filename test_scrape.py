"""船宿の釣果ページから、本文に明記されたタチウオ釣果だけをJSON抽出する。"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

SOURCE_URL = "https://www.team-yoshinoya.com/tsuri/diary"
MODEL = "gemini-3.8-flash"
OUTPUT_PATH = Path(__file__).resolve().parent / "output_test.json"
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


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


class TachiuoCatch(BaseModel):
    """本文に書かれたタチウオ釣果1件。未記載の項目は null。"""

    boat_name: str | None = Field(
        None,
        description="その釣果の船宿名。本文に明記があるときだけ。推測・サイト知識での補完は禁止。",
    )
    catch_date: str | None = Field(
        None,
        description="その釣果の釣行日。本文の日付を YYYY-MM-DD に整形したものだけ。無ければ null。",
    )
    departure_port: str | None = Field(
        None,
        description="出船港エリア。その釣果について本文に明記があるときだけ。無ければ null。",
    )
    fishing_area: str | None = Field(
        None,
        description="実釣ポイント。その釣果について本文に明記があるときだけ。無ければ null。",
    )
    methods: list[str] = Field(
        default_factory=list,
        description="本文に釣法名が明記されたものだけ。例: ジギング、テンヤ、天秤。無ければ空配列。",
    )
    catch_min: int | None = Field(
        None,
        description="最低釣果数。人数あたりの範囲など、本文に最小値が明記されたときだけ。無ければ null。",
    )
    catch_max: int | None = Field(
        None,
        description="竿頭など本文に最大釣果数が明記されたときだけ。無ければ null。",
    )
    size_cm_max: int | None = Field(
        None,
        description="最大サイズのcm。本文がcmで数値を明記したときだけ。指何本などは換算せず null。",
    )
    size_note: str | None = Field(
        None,
        description="サイズの原文表記。例: 指4〜6本、80〜125cm。サイズの記載が無ければ null。",
    )
    depth_m_min: int | None = Field(
        None,
        description="水深の下限m。本文に数値で明記されたときだけ。無ければ null。",
    )
    depth_m_max: int | None = Field(
        None,
        description="水深の上限m。本文に数値で明記されたときだけ。単一値なら下限と同じ値。無ければ null。",
    )
    hit_pattern: str | None = Field(
        None,
        description="ヒットしたルアー・カラー・エサ・タナの傾向。本文の記述があるときだけ転記。無ければ null。",
    )


class TachiuoExtraction(BaseModel):
    reports: list[TachiuoCatch] = Field(
        description="魚種がタチウオまたは太刀魚と明記された釣果だけ。1出船につき1件。該当が無ければ空配列。",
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
    head = content[:8000]
    meta = re.search(br"charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", head, re.IGNORECASE)
    if meta:
        return normalize_encoding(meta.group(1).decode("ascii", "ignore"))
    return None


def japanese_score(text: str) -> int:
    return len(re.findall(r"[ぁ-んァ-ヶ一-龯]", text))


def decode_html(content: bytes, content_type: str) -> tuple[str, str]:
    """Content-Type / meta / 文字の通りやすさから UTF-8, Shift_JIS, EUC-JP を選ぶ。"""
    declared = declared_charset(content, content_type)
    candidates: list[str] = []
    if declared:
        candidates.append(declared)
    for encoding in FALLBACK_ENCODINGS:
        if encoding not in candidates:
            candidates.append(encoding)

    best: tuple[int, str, str] | None = None
    for encoding in candidates:
        try:
            text = content.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        score = japanese_score(text)
        if "\ufffd" in text:
            score -= text.count("\ufffd") * 10
        if best is None or score > best[0]:
            best = (score, encoding, text)
        if encoding == declared and "\ufffd" not in text and score > 0:
            return text, encoding
    if best is not None:
        return best[2], best[1]
    raise UnicodeError("本文の文字コードを UTF-8 / Shift_JIS / EUC-JP として判定できませんでした。")


def fetch_page(url: str) -> tuple[str, str, str]:
    response = requests.get(
        url,
        timeout=30,
        headers={"User-Agent": "tokyo-bay-tachiuo-test/1.0"},
    )
    response.raise_for_status()
    html, encoding = decode_html(response.content, response.headers.get("content-type", ""))
    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text, encoding, fetched_at


def extract_reports(page_text: str, api_key: str) -> TachiuoExtraction:
    client = genai.Client(api_key=api_key)
    prompt = (
        "次の釣果ページ本文から、魚種が「タチウオ」または「太刀魚」と明記されている釣果だけを抽出してください。\n"
        "アジ、カワハギ、その他の魚は対象外です。\n"
        "本文に書かれていない項目は、船宿の一般知識や見出しの港名から推測して埋めず、null のままにしてください。\n"
        "タチウオの釣果が1件も無ければ reports は空配列です。サイト見出しだけを boat_name や departure_port にしないでください。\n"
        "「2026年12月12日」のような和文日付は、その釣果に紐づくと本文上わかるときだけ YYYY-MM-DD に整形してください。\n"
        "釣果数の範囲が「3-15匹」のように明記されていれば最小を catch_min、最大を catch_max にしてください。片方しか無ければもう片方は null です。\n"
        "「指5本」のようなサイズはセンチに換算せず、size_cm_max は null、原文は size_note に入れてください。\n"
        "cm が明記されているときだけ size_cm_max に最大値を入れてください。\n"
        "水深は本文にmの数値があるときだけ入れてください。\n"
        "methods は本文に釣法が書かれているときだけ入れ、無ければ空配列です。\n\n"
        "本文:\n"
        f"{page_text}"
    )
    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0,
            response_mime_type="application/json",
            response_schema=TachiuoExtraction,
        ),
    )
    parsed = response.parsed
    if isinstance(parsed, TachiuoExtraction):
        return parsed
    if isinstance(parsed, dict):
        return TachiuoExtraction.model_validate(parsed)
    if not response.text:
        raise RuntimeError("Gemini から抽出結果が返りませんでした。")
    return TachiuoExtraction.model_validate_json(response.text)


def main() -> int:
    configure_stdio()
    load_dotenv(Path(__file__).resolve().parent / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY が .env にありません。", file=sys.stderr)
        return 1

    print(f"取得: {SOURCE_URL}")
    page_text, encoding, fetched_at = fetch_page(SOURCE_URL)
    print(f"文字コード: {encoding}")
    print(f"本文文字数: {len(page_text)}")

    extraction = extract_reports(page_text, api_key)
    reports = extraction.reports
    if not TACHIUO_PATTERN.search(page_text):
        if reports:
            print(
                f"本文にタチウオの明記がないため、モデルが返した {len(reports)} 件は採用しません。"
            )
        reports = []
        print("本文にタチウオ／太刀魚の明記がないため、推測で項目を埋めず 0 件です。")

    source_meta = {"source_url": SOURCE_URL, "fetched_at": fetched_at}
    payload = {
        "source_meta": source_meta,
        "reports": [
            {**report.model_dump(), "source_meta": source_meta} for report in reports
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    OUTPUT_PATH.write_text(text + "\n", encoding="utf-8")
    print()
    print(text)
    print()
    print(f"保存: {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except requests.RequestException as exc:
        print(f"ページの取得に失敗しました: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

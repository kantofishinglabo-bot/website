"""日次収集データ（釣果＋海況予報）を分析し、根拠URL付きの週末釣行予測レポートを生成する。"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PRED_DIR = BASE_DIR / "predictions"
MODELS_PRIORITY = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


class EvidenceSource(BaseModel):
    title: str = Field(description="出典の名称（例：深川 吉野屋 2026-12-12釣果、Open-Meteo海況予報）")
    url: str = Field(description="一次情報のURL（入力データに含まれるsource_urlをそのまま記載）")


class AreaForecast(BaseModel):
    area_name: str = Field(description="エリア名（例：観音崎・走水沖、横浜・本牧沖、東京湾奥）")
    target_date: str = Field(description="対象日（YYYY-MM-DD）")
    weather_summary: str = Field(description="風向・風速・波高・海面水温の数値に基づく海況見通し")
    comfort_level: str = Field(description="出船・釣行快適度（◎好条件 / ○出船可・やや風波 / △風裏推奨 / ×荒天警戒）")
    tactical_advice: str = Field(description="そのエリアでの推奨釣法・ジグ重さ・狙い方の具体的アドバイス")


class TackleRecommendation(BaseModel):
    method_name: str = Field(description="釣法名（ジギング / テンヤ / 天秤 のいずれか）")
    spec_summary: str = Field(description="推奨の重さ・号数・ルアー特徴の端的サマリー（例：80〜120g・細身シルエット / テンヤ40号 / オモリ50〜60号）")
    tactical_note: str = Field(description="対象水深・潮流へのウェイト適応や『反応のあるタナを正確に捉える』などの実戦ポイント（1〜2文。文末は『〜がおすすめです』『〜が有効です』とし、『〜してください』は禁止）")
    evidence_basis: str = Field(description="根拠区分と出典（例：直近釣果記載あり / 蓄積データ水深25〜30m帯実績 / 蓄積初期のため実釣水深からの暫定目安）")


class WeekendPredictionReport(BaseModel):
    report_date: str = Field(description="予測生成日（YYYY-MM-DD）")
    headline: str = Field(description="今週末の東京湾タチウオ釣行の結論（1文〜2文で簡潔に。情緒的な表現は省き、狙い目エリア・水深帯・風裏選定を端的に提案すること）")
    catch_trend_analysis: str = Field(description="直近の収集釣果データから読み取れる魚群の位置・サイズ・ヒットパターンの傾向")
    area_forecasts: list[AreaForecast] = Field(description="主要エリア・日程ごとの海況および戦略予測リスト")
    tackle_recommendations: list[TackleRecommendation] = Field(
        description="ジギング・テンヤ・天秤の3釣法それぞれの推奨重さ/特徴と根拠（必ず3要素出力）"
    )
    data_limitations: str = Field(description="未取得エリアの背景考察とマイボート向けの実践アドバイス（ラベル記号や体言止めを使わず、自然な『です・ます』調の文章で記述）")
    evidence_sources: list[EvidenceSource] = Field(description="この予測の根拠として使用した一次情報源のリスト")


def get_latest_daily_file() -> Path:
    files = sorted(DATA_DIR.glob("20??-??-??.json"))
    if not files:
        raise FileNotFoundError(f"{DATA_DIR} 内に日次データファイルが見つかりません。先に collect_daily.py を実行してください。")
    return files[-1]


def aggregate_historical_tackle_clues(data_dir: Path) -> str:
    clues: list[str] = []
    seen: set[str] = set()
    for f in sorted(data_dir.glob("20??-??-??.json"))[-30:]:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for r in payload.get("catch_reports", []):
            hp = (r.get("hit_pattern") or "").strip()
            methods = "/".join(r.get("methods") or [])
            area = r.get("fishing_area") or r.get("departure_port") or ""
            d_min, d_max = r.get("depth_m_min"), r.get("depth_m_max")
            depth_str = f"{d_min}-{d_max}m" if d_min and d_max else (f"{d_min}m" if d_min else "")
            if hp:
                key = f"{r.get('boat_name')}|{r.get('catch_date')}|{hp}"
                if key not in seen:
                    seen.add(key)
                    clues.append(f"- {r.get('catch_date')} {r.get('boat_name')}({area} {depth_str} {methods}): {hp}")
    if not clues:
        return "（過去蓄積JSON内のヒットパターン・重さ明記ログはまだ0件です。蓄積初期フェーズのため、直近の実釣水深データに基づいた暫定目安を提示し、evidence_basis に『蓄積初期のため実釣水深からの暫定目安』と明記してください。）"
    return "\n".join(clues[-25:])


def get_historical_trend_summary(base_date_str: str) -> str:
    """data/history_archive.json から基準日の前後30日以内（前年以前含む）の実績を集計する"""
    archive_path = Path(__file__).resolve().parent / "data" / "history_archive.json"
    if not archive_path.exists():
        return "（過去アーカイブ未作成）"
    try:
        archive = json.loads(archive_path.read_text(encoding="utf-8"))
        reports = archive.get("reports", [])
    except Exception:
        return "（過去アーカイブ読み込みエラー）"
    if not reports:
        return "（過去アーカイブデータなし）"

    try:
        base_dt = datetime.strptime(base_date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return "（基準日不明）"

    base_doy = base_dt.timetuple().tm_yday
    matched = []
    for r in reports:
        cd = r.get("catch_date")
        if not cd or len(cd) < 10:
            continue
        try:
            rdt = datetime.strptime(cd[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        # 年を跨ぐ12月〜1月も考慮した年間通日差分
        doy = rdt.timetuple().tm_yday
        diff = abs(doy - base_doy)
        diff = min(diff, 365 - diff)
        if diff <= 30:
            matched.append(r)

    if not matched:
        return f"（基準日前後30日の該当データなし／アーカイブ総数 {len(reports)} 件）"

    from collections import Counter
    areas = Counter(r.get("fishing_area") for r in matched if r.get("fishing_area"))
    methods = Counter(m for r in matched for m in (r.get("methods") or []))
    boats = Counter(r.get("boat_name") for r in matched if r.get("boat_name"))

    max_catches = [int(r["catch_max"]) for r in matched if isinstance(r.get("catch_max"), (int, float))]
    min_catches = [int(r["catch_min"]) for r in matched if isinstance(r.get("catch_min"), (int, float))]
    years = sorted({r["catch_date"][:4] for r in matched if r.get("catch_date")})

    top_areas = ", ".join(f"{k}({v}件)" for k, v in areas.most_common(5)) or "記載なし"
    top_methods = ", ".join(f"{k}({v}件)" for k, v in methods.most_common(4)) or "記載なし"
    top_boats = ", ".join(f"{k}({v}件)" for k, v in boats.most_common(5)) or "記載なし"

    catch_info = ""
    if max_catches:
        avg_max = sum(max_catches) / len(max_catches)
        peak_max = max(max_catches)
        avg_min = sum(min_catches) / len(min_catches) if min_catches else 0.0
        catch_info = f"平均 {avg_min:.1f}〜{avg_max:.1f}本（最大 {peak_max}本）"
    else:
        catch_info = "本数記載なし"

    return (
        f"- 集計対象: {base_dt.strftime('%m/%d')} 前後30日以内のアーカイブ {len(matched)} 件"
        f"（対象年: {', '.join(years)} ／ アーカイブ総数: {len(reports)} 件）\n"
        f"- 釣果水準: {catch_info}\n"
        f"- 主な実績エリア: {top_areas}\n"
        f"- 主な釣法: {top_methods}\n"
        f"- 実績上位船宿: {top_boats}"
    )


def get_weekend_tide_summary(base_date_str: str) -> str:
    try:
        base_dt = datetime.strptime(base_date_str[:10], "%Y-%m-%d").date()
    except ValueError:
        return ""
    lines = []
    for offset in range(7):
        dt = base_dt + timedelta(days=offset)
        ref_days = (dt - datetime(2000, 1, 7).date()).days + 0.5
        age = ref_days % 29.530588853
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
        lines.append(f"- {dt.isoformat()} ({['月','火','水','木','金','土','日'][dt.weekday()]}): {tide}（月齢 {age:.1f}）")
    return "\n".join(lines)


def main() -> int:
    configure_stdio()
    load_dotenv(BASE_DIR / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("エラー: .env に GEMINI_API_KEY が設定されていません。", file=sys.stderr)
        return 1

    latest_file = get_latest_daily_file()
    print(f"分析対象データ読み込み: {latest_file}")
    daily_data = json.loads(latest_file.read_text(encoding="utf-8"))

    client = genai.Client(api_key=api_key)
    jst = timezone(timedelta(hours=9))
    now_jst = datetime.now(jst)
    today_str = now_jst.strftime("%Y-%m-%d")

    prompt = f"""
あなたは東京湾のタチウオ船釣りおよびマイボートフィッシングに精通したデータアナリスト兼フィッシングコンシェルジュです。
以下の「最新の日次収集JSONデータ（船宿釣果実績 ＋ Open-Meteo海況予報）」を根拠に、週末〜直近の釣行予測レポートを作成してください。

【厳守ルール】
1. 入力JSONに存在しない釣果数値やポイントを勝手に創作（ハルシネーション）しないでください。
2. 今回データが集まっているエリアと、データが取れていないエリア（例：観音崎・走水沖など）を明確に区別してください。
3. **【文体・トーンの統一（玄人・実戦アングラー向け）】**
   - レポート全体を通して、文末に「〜してください」「〜を行ってください」といった指示・命令調を一切使わないでください。必ず「〜がおすすめです」「〜が有効です」「〜が賢明です」といった自然な提案口調で統一してください。
   - ターゲット読者は東京湾の遊漁船常連およびマイボートアングラー（中上級者）です。「クッションゴムを介した仕掛け」のような初心者向けの仕掛け解説や、「タチウオとの出会い」「〜が楽しめます」「〜がコツです」といった情緒的表現は一切書かないでください。
   - **釣り用語の自然さ（厳守）：**
     - 東京湾オフショアでは使われないバス釣り用語の「リグ」という言葉は一切使わず、「仕掛け」「釣法」「タックル」と表現してください。
     - 船宿の出船メニューにある「ぶっ込み・ジギング」を繋げた「ぶっ込みジギング」のような存在しない釣法名・造語は絶対に書かないでください（記載する場合は「ジギング」「テンヤ」「天秤」など実際の釣法名のみを使用）。
     - 「レンジを直撃」「〜が釣果を伸ばす鍵となっています」といった定型・翻訳調のフレーズは禁止し、「反応のあるタナを正確に捉える」「タナ取りを重要視して探る」といった実際の船釣り現場の自然な日本語にしてください。
4. **【必須出力：未取得エリアの背景考察とマイボート向け知見】**
   `data_limitations` には `(a)` や `事実の明示：` といった項目ラベルを一切書かず、以下の3つの内容を自然な1つの段落（です・ます調）にまとめて記述してください：
   - 観音崎・走水沖エリアは12月上旬（鴨居五郎丸の記録）以降、遊漁船のタチウオ釣果データが途絶えていること。
   - 水温低下に伴い群れが一時的に移動し、各船宿がカワハギやアジ、マダイなど冬場の他魚種へ出船を切り替えている可能性が高いこと。
   - マイボートで出船する場合は、実績が継続している湾奥〜川崎・横浜ラインを本命に据えるのがおすすめであり、観音崎周辺を探る場合も深場（50〜70m以深）の反応を魚探で手早く確認し、反応が薄ければ早めに見切るのが賢明であること。
5. 風速（m/s）・波高（m）・海面水温（℃）の具体的な数値を引用し、北東風に強い風裏エリア（横浜・本牧沖など）と外洋寄りエリア（観音崎・走水沖など）の違いを論理的に説明してください。
6. `evidence_sources` には、入力JSON内の `source_url` に実際に含まれているURLと出典名だけを正確に出力してください（Open-Meteoは `https://open-meteo.com/` を記載）。

7. **【推奨タックル（ジギング・テンヤ・天秤）のエビデンス最優先ルール】**
   `tackle_recommendations` には必ず「ジギング」「テンヤ」「天秤」の3釣法を出力してください。根拠の優先順位は以下の通りです：
   - **第1優先（直近データ）：** 入力JSONの直近釣果に具体的な重さ（g・号数）・カラー・エサの記載があれば、それを最優先で引用してください。
   - **第2優先（蓄積データ）：** 直近データに重さ等の明記がない場合は、下記の【過去蓄積データ（ヒットパターン実績）】から同エリア・同水深帯の実績を参照してください。
   - **第3優先（蓄積初期の暫定目安）：** 直近・過去蓄積のどちらにも具体的な重さ/号数の明記がまだ無い場合は、推測で「〜が釣れている」と断定せず、実釣水深（例：20〜35mの浅場）に適応する標準レンジ（例：ジグ80〜120g、テンヤ30〜40号、オモリ40〜60号）を提示し、`evidence_basis` に「直近釣果に重さ記載なし・データ蓄積中のため実釣水深からの暫定目安」と正直に明記してください。

【過去蓄積データ（ヒットパターン・釣法実績ログ）】
{aggregate_historical_tackle_clues(DATA_DIR)}

8. **【潮回り（大潮〜若潮）の実践的考慮】**
   下記の【7日間の潮回りカレンダー】を参照し、週末の潮回り（例：大潮前後なら潮流が速いため重めのジグ・オモリ推奨、小潮〜長潮なら緩潮でタナが安定しやすい等）も戦略や推奨タックルウェイトの根拠に自然に織り込んでください。

【7日間の潮回りカレンダー】
{get_weekend_tide_summary(daily_data.get("collected_date", ""))}

11. **【文体の統一（data_limitations 等）】**
    `data_limitations`（エリア動向＆マイボート視点）を含め、すべての本文は自然な「です・ます」調で書いてください。「〜であること。」「〜していること。」のような体言止め・仕様書調の文末は禁止します。
10. **【タックル推奨（tackle_recommendations）の簡潔化（必須）】**
    `tackle_recommendations` の各項目は長文の解説を書かず、以下だけにとどめてください。
    - `spec_summary`: 種類・重さ・号数のみ（例: `鉛・タングステンジグ 80〜100g`、`テンヤ 40〜50号`、`オモリ 60号`）。※「メタル・タングステン」は表記が重複して不自然なため禁止し、必ず「鉛・タングステンジグ」または「鉛 / TGジグ」と書くこと。
    - `tactical_note`: 空文字 `""` または15文字以内の一言のみ（例: `浅場・速潮対応`、`深場の底取り重視`）。
9. **【例年今頃の傾向と現在の状況の比較（必須）】**
   下記の【過去アーカイブ同時期トレンド】の数値を必ず引用し、`catch_trend_analysis` 内で以下の構成で「例年との比較」を明確に記述してください。
   - まず直近1週間の状況（メインエリア・水深・サイズ・釣果の安定度）を述べる。
   - 続けて「例年この時期（アーカイブ○件・平均○〜○本／最大○本、主な実績エリアや釣法シェア）」と比較し、今年は例年並みか・どの点（エリア・水深・型・本数・釣法など）に違いがあるかを1〜2文で具体的に書く。

【過去アーカイブ同時期トレンド】
{get_historical_trend_summary(daily_data.get("collected_date", ""))}

【入力JSONデータ】
{json.dumps(daily_data, ensure_ascii=False)}
"""

    report: WeekendPredictionReport | None = None
    last_err: Exception | None = None

    for target_model in MODELS_PRIORITY:
        for attempt in range(2):
            try:
                print(f"モデル [{target_model}] で週末釣行予測を生成中 (試行 {attempt + 1}/2)...")
                response = client.models.generate_content(
                    model=target_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.2,
                        response_mime_type="application/json",
                        response_schema=WeekendPredictionReport,
                    ),
                )
                parsed = response.parsed
                if isinstance(parsed, WeekendPredictionReport):
                    report = parsed
                elif isinstance(parsed, dict):
                    report = WeekendPredictionReport.model_validate(parsed)
                elif response.text:
                    report = WeekendPredictionReport.model_validate_json(response.text)
                if report is not None:
                    break
            except Exception as e:
                last_err = e
                err_str = str(e)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                    print(f"  -> {target_model} の日次枠上限(429)のため、即座に次のモデルへ切り替えます。")
                    break
                wait_sec = 5 * (attempt + 1)
                print(f"  -> {target_model} 一時エラーのため {wait_sec}秒待機: {e}")
                time.sleep(wait_sec)
        if report is not None:
            break

    if report is None:
        raise RuntimeError(f"予測レポートの生成に失敗しました: {last_err}")

    PRED_DIR.mkdir(exist_ok=True)
    json_out = PRED_DIR / f"{today_str}_weekend.json"
    md_out = PRED_DIR / f"{today_str}_weekend.md"

    json_out.write_text(
        json.dumps(report.model_dump(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    md_lines = [
        f"# 東京湾タチウオ 週末釣行予測レポート（{report.report_date} 時点）",
        "",
        f"**【結論】** {report.headline}",
        "",
        "## 1. 直近の釣果トレンド分析",
        report.catch_trend_analysis,
        "",
        "## 2. エリア・日程別の海況＆釣行戦略",
    ]
    for af in report.area_forecasts:
        md_lines.extend([
            f"### {af.target_date}｜{af.area_name}（判定：{af.comfort_level}）",
            f"- **海況見通し：** {af.weather_summary}",
            f"- **推奨戦略：** {af.tactical_advice}",
            "",
        ])

    md_lines.extend([
        "## 3. 釣法別・推奨タックル＆仕掛け指針",
    ])
    for tk in report.tackle_recommendations:
        md_lines.append(f"- **{tk.method_name}：{tk.spec_summary}** — {tk.tactical_note}（根拠：{tk.evidence_basis}）")
    md_lines.extend([
        "",
        "## 4. データカバレッジに関する注記",
        report.data_limitations,
        "",
        "## 4. 根拠データ・一次情報源一覧",
    ])
    for src in report.evidence_sources:
        md_lines.append(f"- [{src.title}]({src.url})")

    md_text = "\n".join(md_lines) + "\n"
    md_out.write_text(md_text, encoding="utf-8")

    print("\n" + "=" * 50)
    print(md_text)
    print("=" * 50)
    print(f"保存完了:\n- JSON: {json_out}\n- Markdown: {md_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

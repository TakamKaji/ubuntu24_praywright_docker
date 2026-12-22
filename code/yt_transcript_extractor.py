# MENU_TITLE: YouTube字幕・間の抽出 (このメニューでは動きません。Windows側の run_yt_extract.bat を使用)
"""YouTube動画リストから日本語字幕の全文と発話間の無音秒数を抽出し、CSVに保存する。

専用コンテナから実行する:
    docker compose -f compose.yt-extract.yaml run --rm yt-extractor

終了コード: 0=最後まで処理した / 1=設定やファイルの問題 / 2=YouTubeの制限で停止 / 130=手動で中断
"""
import argparse
import csv
import io
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from xml.etree.ElementTree import ParseError

# Windowsのコンソール出力での文字化け対策
sys.stdout.reconfigure(encoding="utf-8")

try:
    import requests
    from youtube_transcript_api import (
        AgeRestricted,
        InvalidVideoId,
        RequestBlocked,
        VideoUnavailable,
        VideoUnplayable,
        YouTubeDataUnparsable,
        YouTubeRequestFailed,
        YouTubeTranscriptApi,
    )
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.exceptions import HTTPError as YtDlpHTTPError
    from yt_dlp.networking.exceptions import TransportError
except ImportError as e:
    print(f"❌ 必要なライブラリがありません: {e}")
    print("   Windows側の run_yt_extract.bat から、専用コンテナで実行してください。")
    sys.exit(1)

BASE_DIR = Path(__file__).resolve().parent.parent

LANGUAGE = "ja"
MAX_RETRIES = 3          # 初回の後に、最大3回やり直す
BACKOFF_BASE_SEC = 2.0   # 2秒 → 4秒 → 8秒
HTTP_TIMEOUT_SEC = 30
MAX_CONSECUTIVE_BLOCKS = 3

FULL_COLUMNS = [
    "video_id", "source_title", "timestamp", "sec", "duration_sec",
    "pause_before_sec", "pause_after_sec", "pause_flag", "text", "source_url",
]
ERROR_COLUMNS = ["video_id", "source_url", "error_type", "error_message"]

VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = ("youtube.com", "youtube-nocookie.com")

# 何度試しても結果が変わらないため、yt-dlp での再取得も行わないエラー
PERMANENT_ERRORS = (AgeRestricted, InvalidVideoId, VideoUnavailable, VideoUnplayable)


class FatalError(Exception):
    """処理全体を続けられない問題。"""


class NoJapaneseSubtitles(Exception):
    """日本語の字幕が見つからない。"""


class SilentLogger:
    """yt-dlp の出力を抑える (失敗は呼び出し側で扱う)。"""

    def debug(self, msg):
        pass

    info = warning = error = debug


class TimeoutSession(requests.Session):
    """応答がないまま止まり続けないよう、全リクエストに制限時間を付ける。"""

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", HTTP_TIMEOUT_SEC)
        return super().request(method, url, **kwargs)


# --- 入力 ---------------------------------------------------------------

def extract_video_id(value):
    """URLまたは11文字の video_id から video_id を返す。判別できなければ None。"""
    if VIDEO_ID_RE.fullmatch(value):
        return value

    try:
        parsed = urlparse(value if "://" in value else f"https://{value}")
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    parts = [p for p in parsed.path.split("/") if p]

    candidate = ""
    if host in ("youtu.be", "www.youtu.be"):
        candidate = parts[0] if parts else ""
    elif host in YOUTUBE_HOSTS or host.endswith(tuple(f".{h}" for h in YOUTUBE_HOSTS)):
        if parts and parts[0] in ("shorts", "embed", "live", "v"):
            candidate = parts[1] if len(parts) > 1 else ""
        else:
            candidate = parse_qs(parsed.query).get("v", [""])[0]

    return candidate if VIDEO_ID_RE.fullmatch(candidate) else None


def load_targets(path):
    """入力ファイルを読み、(重複のない video_id のリスト, 判別できなかった行のリスト) を返す。"""
    if not path.is_file():
        raise FatalError(f"入力ファイルが見つかりません: {path}")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError:
        # 古いメモ帳などで保存された Shift_JIS のファイルにも対応する
        lines = path.read_text(encoding="cp932", errors="replace").splitlines()

    video_ids, invalid = {}, {}
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        video_id = extract_video_id(value)
        if video_id:
            video_ids[video_id] = None
        else:
            invalid[value] = None
    return list(video_ids), list(invalid)


# --- 字幕の取得 ---------------------------------------------------------

def is_transient(error):
    """時間を置けば成功する可能性がある、一時的なエラーかどうか。"""
    if isinstance(error, YtDlpHTTPError):  # TransportError とは別系統
        return error.status == 408 or error.status >= 500
    if isinstance(error, YouTubeRequestFailed):
        response = getattr(error.__context__, "response", None)
        status = getattr(response, "status_code", None)
        return status is None or status == 408 or status >= 500
    # ParseError / ValueError は、応答が空または途中で切れた場合に起きる
    return isinstance(error, (
        requests.RequestException, TransportError, YouTubeDataUnparsable, ParseError, ValueError,
    ))


def is_blocked(error):
    """YouTube側からアクセスを制限された状態かどうか。"""
    if isinstance(error, YtDlpHTTPError):
        return error.status == 429
    return isinstance(error, RequestBlocked)  # IpBlocked を含む


def with_retry(func):
    """一時的なエラーのときだけ、待ち時間を倍にしながら最大3回やり直す。"""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func()
        except Exception as e:
            if attempt == MAX_RETRIES or not is_transient(e):
                raise
            wait_sec = BACKOFF_BASE_SEC * (2 ** attempt) + random.uniform(0, 1)
            print(f"   ⚠️ 一時的なエラー ({type(e).__name__})。"
                  f"{wait_sec:.1f} 秒後に再試行します ({attempt + 1}/{MAX_RETRIES})")
            time.sleep(wait_sec)


def fetch_with_api(api, video_id):
    """youtube-transcript-api で取得する。手動字幕が優先され、なければ自動生成字幕になる。"""
    transcript = api.list(video_id).find_transcript([LANGUAGE])
    fetched = transcript.fetch()
    kind = "自動生成" if fetched.is_generated else "手動"
    return [(s.start, s.duration, s.text) for s in fetched], kind


def fetch_video_info(ydl, video_id):
    """yt-dlp で動画情報を取得する。失敗しても止めず、空の辞書を返す。"""
    try:
        # process=False: 動画の形式選択をせず、タイトルと字幕の一覧だけを得る
        return ydl.extract_info(watch_url(video_id), download=False, process=False) or {}
    except Exception as e:
        print(f"   ⚠️ 動画情報を取得できませんでした: {short_message(e)}")
        return {}


def find_subtitle_url(tracks):
    """yt-dlp の字幕一覧から、日本語 (機械翻訳を除く) の json3 形式のURLを探す。"""
    for formats in (tracks or {}).values():
        for fmt in formats or []:
            url = fmt.get("url") or ""
            query = parse_qs(urlparse(url).query)
            # tlang が付くものは他言語からの機械翻訳なので使わない
            if fmt.get("ext") == "json3" and query.get("lang") == [LANGUAGE] and "tlang" not in query:
                return url
    return None


def fetch_with_ytdlp(ydl, info):
    """yt-dlp が見つけた字幕を取得する (youtube-transcript-api が失敗したときの予備)。"""
    for key, kind in (("subtitles", "手動"), ("automatic_captions", "自動生成")):
        url = find_subtitle_url(info.get(key))
        if url:
            break
    else:
        raise NoJapaneseSubtitles("日本語の字幕が見つかりません")

    def download():
        with ydl.urlopen(url) as response:
            return json.loads(response.read().decode("utf-8"))

    segments = []
    for event in with_retry(download).get("events") or []:
        text = "".join(seg.get("utf8") or "" for seg in event.get("segs") or [])
        segments.append((event.get("tStartMs", 0) / 1000, event.get("dDurationMs", 0) / 1000, text))
    return segments, f"{kind}・yt-dlp"


# --- 間の計算 -----------------------------------------------------------

def classify_pause(pause_sec):
    if pause_sec > 30:
        return "同席無言(30秒超)"
    if pause_sec >= 10:
        return "余韻の間(10-30秒)"
    if pause_sec >= 3:
        return "一拍の間(3-9秒)"
    return "連続発話(0-2秒)"


def format_timestamp(sec):
    total = int(sec)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def build_rows(video_id, title, segments):
    # 改行は空白にまとめ、文字のないセグメントは間の計算を乱すため除く
    cleaned = [(start, duration, " ".join(text.split())) for start, duration, text in segments]
    cleaned = sorted((s for s in cleaned if s[2]), key=lambda s: s[0])

    pauses = [0.0] * len(cleaned)
    for i in range(1, len(cleaned)):
        prev_start, prev_duration, _ = cleaned[i - 1]
        pauses[i] = max(0.0, round(cleaned[i][0] - (prev_start + prev_duration), 2))

    rows = []
    for i, (start, duration, text) in enumerate(cleaned):
        rows.append({
            "video_id": video_id,
            "source_title": spreadsheet_safe(title),
            "timestamp": format_timestamp(start),
            "sec": f"{start:.2f}",
            "duration_sec": f"{duration:.2f}",
            "pause_before_sec": f"{pauses[i]:.2f}",
            "pause_after_sec": f"{pauses[i + 1] if i + 1 < len(pauses) else 0.0:.2f}",
            "pause_flag": classify_pause(pauses[i]),
            "text": spreadsheet_safe(text),
            "source_url": watch_url(video_id),
        })
    return rows


# --- 出力 ---------------------------------------------------------------

def watch_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def spreadsheet_safe(text):
    """「- こんにちは」などが表計算ソフトで数式と解釈されないよう、先頭に ' を付ける。"""
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def short_message(error):
    message = getattr(error, "cause", None) or str(error) or type(error).__name__
    return " ".join(str(message).split())[:500]


class TranscriptStore:
    """字幕CSV。1動画ごとに追記し、書き込み途中で止まっても次回起動時に元へ戻す。"""

    def __init__(self, output_dir):
        self.path = output_dir / "yt_transcript_full.csv"
        # 追記前のファイルサイズを控えておく目印。追記が終わると消える
        self.marker = output_dir / ".yt_transcript_inprogress"

    def load_done_ids(self):
        self._recover()
        if not self.path.exists() or self.path.stat().st_size == 0:
            return set()
        try:
            with open(self.path, encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                if reader.fieldnames != FULL_COLUMNS:
                    raise FatalError(f"{self.path} の列が想定と違います。別の場所へ移してから再実行してください。")
                return {row["video_id"] for row in reader}
        except UnicodeDecodeError:
            raise FatalError(
                f"{self.path} がUTF-8ではありません。Excelで上書き保存した場合は、"
                "別の場所へ移してから再実行してください。") from None

    def append(self, rows):
        size = self.path.stat().st_size if self.path.exists() else 0
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=FULL_COLUMNS)
        if size == 0:
            writer.writeheader()
        writer.writerows(rows)
        # 文字化け防止のBOMは、ファイルの先頭に1回だけ付ける
        data = buffer.getvalue().encode("utf-8-sig" if size == 0 else "utf-8")

        self.marker.write_text(str(size), encoding="ascii")
        with open(self.path, "ab") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.marker.unlink()

    def _recover(self):
        """前回の追記が途中で終わっていたら、その動画の分を取り除く。"""
        if not self.marker.exists():
            return
        recorded = self.marker.read_text(encoding="ascii").strip()
        # 控えが空なら、本体への書き込みが始まる前に止まっている
        if recorded.isdigit() and self.path.exists() and self.path.stat().st_size > int(recorded):
            with open(self.path, "r+b") as f:
                f.truncate(int(recorded))
            print("ℹ️ 前回途中で止まった動画の分を取り除きました。もう一度取得します。")
        self.marker.unlink()


class ErrorStore:
    """エラーCSV。動画ごとに最新の1件だけを残し、後で取得できた動画の行は消す。"""

    def __init__(self, output_dir):
        self.path = output_dir / "yt_extract_errors.csv"
        self.rows = {}
        if self.path.exists():
            with open(self.path, encoding="utf-8-sig", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    # 入力の書き間違いは毎回調べ直すため、前回の分は引き継がない
                    if row.get("source_url") and row.get("error_type") != "InvalidInput":
                        self.rows[row["source_url"]] = {c: row.get(c) or "" for c in ERROR_COLUMNS}
        self._save()

    def record(self, video_id, source_url, error_type, message):
        self.rows[source_url] = {
            "video_id": video_id, "source_url": source_url,
            "error_type": error_type, "error_message": spreadsheet_safe(message),
        }
        self._save()

    def resolve(self, source_url):
        if self.rows.pop(source_url, None) is not None:
            self._save()

    def _save(self):
        temp = self.path.with_suffix(".csv.tmp")
        with open(temp, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=ERROR_COLUMNS)
            writer.writeheader()
            writer.writerows(self.rows.values())
        os.replace(temp, self.path)


# --- 実行 ---------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(description="YouTube日本語字幕・無音秒数の抽出スクリプト")
    parser.add_argument("--input", type=Path, default=BASE_DIR / "yt_urls.txt",
                        help="URLまたは video_id を1行ずつ書いたファイル (既定: yt_urls.txt)")
    parser.add_argument("--output-dir", type=Path, default=BASE_DIR / "result",
                        help="CSVの保存先フォルダ (既定: result)")
    parser.add_argument("--min-sleep", type=float, default=1.5, help="リクエスト間の最短待機秒数")
    parser.add_argument("--max-sleep", type=float, default=3.5, help="リクエスト間の最長待機秒数")
    args = parser.parse_args()
    if not 0 <= args.min_sleep <= args.max_sleep:
        parser.error("--min-sleep は0以上、--max-sleep は --min-sleep 以上にしてください。")
    return args


def process_video(video_id, api, ydl, pause):
    """1本分の (タイトル, セグメント, 字幕の種類) を返す。取得できなければ例外を送出する。"""
    api_error, segments, kind = None, [], ""
    try:
        segments, kind = with_retry(lambda: fetch_with_api(api, video_id))
    except PERMANENT_ERRORS:
        raise
    except Exception as e:
        api_error = e

    pause()
    info = fetch_video_info(ydl, video_id)

    if not segments:
        if api_error is not None:
            print(f"   ⚠️ yt-dlp で再取得を試します ({type(api_error).__name__})")
        try:
            segments, kind = fetch_with_ytdlp(ydl, info)
        except Exception as e:
            # 原因を追いやすいよう、最初に起きたエラーを優先して残す
            raise (api_error or e) from None

    return info.get("title") or video_id, segments, kind


def run(args):
    print("🚀 YouTube字幕抽出スクリプトを開始します...")
    video_ids, invalid_lines = load_targets(args.input)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    print(f"📂 保存先ディレクトリ: {args.output_dir}")

    store = TranscriptStore(args.output_dir)
    errors = ErrorStore(args.output_dir)
    done_ids = store.load_done_ids()

    for line in invalid_lines:
        print(f"⚠️ YouTubeのURLとして読み取れない行です: {line}")
        errors.record("", line, "InvalidInput", "URLまたは11文字の video_id として読み取れません")

    pending = [v for v in video_ids if v not in done_ids]
    print(f"📋 対象 {len(video_ids)} 本 / 取得済み {len(video_ids) - len(pending)} 本 / 今回 {len(pending)} 本")
    if not pending:
        print("ℹ️ 新しく取得する動画はありません。")
        return 0

    def pause():
        time.sleep(random.uniform(args.min_sleep, args.max_sleep))

    api = YouTubeTranscriptApi(http_client=TimeoutSession())
    ydl_options = {
        "quiet": True,
        "no_warnings": True,
        "logger": SilentLogger(),
        "skip_download": True,
        "ignore_no_formats_error": True,
        "socket_timeout": HTTP_TIMEOUT_SEC,
        "extractor_retries": MAX_RETRIES,
        "retry_sleep_functions": {"extractor": lambda n: BACKOFF_BASE_SEC * (2 ** n)},
        "cachedir": False,
    }

    succeeded = failed = consecutive_blocks = 0
    with YoutubeDL(ydl_options) as ydl:
        for index, video_id in enumerate(pending, 1):
            if index > 1:
                pause()
            print(f"\n[{index}/{len(pending)}] 🔍 処理中: {watch_url(video_id)}")

            rows, error, title, kind = [], None, "", ""
            try:
                title, segments, kind = process_video(video_id, api, ydl, pause)
                rows = build_rows(video_id, title, segments)
                if not rows:
                    raise NoJapaneseSubtitles("字幕はありますが、文字が入っていません")
            except Exception as e:
                error = e

            # ファイルへの書き込みは上の try に含めず、失敗したら全体を止める
            if error is None:
                store.append(rows)
                errors.resolve(watch_url(video_id))
                succeeded += 1
                consecutive_blocks = 0
                print(f"✅ 保存完了: {title} ({len(rows)} 行・{kind}字幕)")
                continue

            failed += 1
            errors.record(video_id, watch_url(video_id), type(error).__name__, short_message(error))
            print(f"❌ 失敗: {type(error).__name__}")
            print(f"   理由: {short_message(error)}")

            consecutive_blocks = consecutive_blocks + 1 if is_blocked(error) else 0
            if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                print(f"\n🛑 YouTubeからのアクセス制限が {consecutive_blocks} 本続いたため停止します。")
                print("   時間を置いてから再実行すると、続きから再開します。")
                print("   例: 待機を長くする場合は --min-sleep 5 --max-sleep 10 を付けてください。")
                return 2

    print(f"\n🎉 すべての処理が完了しました！ 成功 {succeeded} 本 / 失敗 {failed} 本")
    if failed or invalid_lines:
        print(f"   取得できなかった動画: {errors.path}")
    return 0


def main():
    args = parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        print("\n⏸️ 中断しました。再実行すると続きから再開します。")
        return 130
    except FatalError as e:
        print(f"❌ エラー: {e}")
        return 1
    except OSError as e:
        print(f"❌ ファイルを読み書きできません: {e}")
        print("   CSVをExcelなどで開いている場合は、閉じてから再実行してください。")
        return 1


if __name__ == "__main__":
    sys.exit(main())

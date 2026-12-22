# MENU_TITLE: YouTube字幕・間の抽出 (このメニューでは動きません。Windows側の run_yt_extract.bat を使用)
"""YouTube動画リストから日本語字幕の全文と発話間の無音秒数を抽出し、CSVに保存する。

専用コンテナから実行する:
    docker compose -f compose.yt-extract.yaml run --rm yt-extractor

cookies.txt (Netscape形式) を yt_urls.txt と同じフォルダに置くと自動で使い、yt-dlp を優先する。

終了コード: 0=最後まで処理した / 1=設定やファイルの問題 / 2=YouTubeの制限で停止 / 130=手動で中断
"""
import argparse
import csv
import io
import json
import math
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
    from yt_dlp.cookies import YoutubeDLCookieJar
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
MESSAGE_LIMIT = 400

SOURCE_API = "youtube-transcript-api"
SOURCE_YTDLP = "yt-dlp"

FULL_COLUMNS = [
    "video_id", "source_title", "timestamp", "sec", "duration_sec",
    "pause_before_sec", "pause_after_sec", "pause_flag", "text", "source_url",
]
ERROR_COLUMNS = ["video_id", "source_url", "error_type", "error_message"]

VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
YOUTUBE_HOSTS = ("youtube.com", "youtube-nocookie.com")

# 何度試しても結果が変わらないため、yt-dlp での再取得も行わないエラー
PERMANENT_ERRORS = (AgeRestricted, InvalidVideoId, VideoUnavailable, VideoUnplayable)

# yt-dlp のメッセージのうち、アクセス制限を示すもの。
# 「blocked it / blocked in your country」は動画ごとの公開制限なので含めない
BLOCK_MESSAGE_RE = re.compile(
    r"Error 429|Too Many Requests|confirm you.?re not a bot|rate.?limited|captcha"
    r"|unusual traffic|\bblocked\b(?! (?:it|in)\b)", re.IGNORECASE)
# 動画本体のダウンロードだけに関わる警告。字幕の取得には影響しない
NOISE_MESSAGE_RE = re.compile(
    r"JavaScript runtime|challenge solving|formats? (?:may|have|will) be|Only images are available",
    re.IGNORECASE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class FatalError(Exception):
    """処理全体を続けられない問題。"""


class NoJapaneseSubtitles(Exception):
    """日本語の字幕が見つからない。"""


class YtDlpError(Exception):
    """yt-dlp での取得に失敗した。メッセージに yt-dlp 側の理由が入る。"""


class FetchFailed(Exception):
    """1本分の取得に失敗した。試した取得方法ごとの理由を持つ。"""

    def __init__(self, failures):
        self.failures = failures  # [(取得方法, 例外), ...]
        super().__init__(" | ".join(self.details()))

    def details(self):
        return [f"[{source}] {type(e).__name__}: {short_message(e)}" for source, e in self.failures]

    @property
    def error_type(self):
        return " + ".join(type(e).__name__ for _, e in self.failures)


class YtDlpLog:
    """yt-dlp の警告とエラーを画面に出さずに溜め、失敗したときの理由として使う。

    yt-dlp は「bot確認」やレート制限を、例外ではなく警告として出すことがある。
    """

    def __init__(self):
        self.messages = []

    def debug(self, msg):
        pass

    info = debug

    def warning(self, msg):
        if not NOISE_MESSAGE_RE.search(msg) and msg not in self.messages:
            self.messages.append(msg)

    error = warning

    def summary(self):
        # 長さ制限で切れても原因が残るよう、アクセス制限の理由を先に並べる
        return " / ".join(sorted(self.messages, key=lambda m: not BLOCK_MESSAGE_RE.search(m)))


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
    if isinstance(error, FetchFailed):
        return any(is_blocked(e) for _, e in error.failures)
    if isinstance(error, YtDlpError):
        return bool(BLOCK_MESSAGE_RE.search(str(error)))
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
    if not len(fetched):
        raise NoJapaneseSubtitles("字幕の中身が空です")
    kind = "自動生成" if fetched.is_generated else "手動"
    return [(s.start, s.duration, s.text) for s in fetched], kind


def fetch_video_info(ydl, log, video_id):
    """yt-dlp で (動画情報, 失敗時の例外) を取得する。失敗しても例外は送出しない。"""
    log.messages.clear()
    try:
        # process=False: 動画の形式選択をせず、タイトルと字幕の一覧だけを得る
        return ydl.extract_info(watch_url(video_id), download=False, process=False) or {}, None
    except Exception as e:
        return {}, YtDlpError(short_message(e))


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


def fetch_with_ytdlp(ydl, log, info, info_error):
    """yt-dlp が見つけた字幕を取得する。"""
    if info_error is not None:
        raise info_error

    for key, kind in (("subtitles", "手動"), ("automatic_captions", "自動生成")):
        url = find_subtitle_url(info.get(key))
        if url:
            break
    else:
        # 警告が出ていれば、字幕がないのではなく取得を妨げられた可能性がある
        if log.messages:
            raise YtDlpError(f"日本語の字幕を取得できません: {log.summary()}")
        raise NoJapaneseSubtitles("日本語の字幕が見つかりません")

    def download():
        with ydl.urlopen(url) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        events = with_retry(download).get("events") or []
    except Exception as e:
        raise YtDlpError(f"字幕データを取得できません ({type(e).__name__}): {short_message(e)}") from e

    segments = []
    for event in events:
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
    return " ".join(ANSI_RE.sub("", str(message)).split())[:MESSAGE_LIMIT]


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

class ArgumentParser(argparse.ArgumentParser):
    """引数の誤りは終了コード1にする (標準の2は、アクセス制限による停止と重なるため)。"""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, f"❌ 引数または環境変数の値が正しくありません: {message}\n")


def env_default(name, default):
    """環境変数の値を返す。未設定または空なら既定値にする。"""
    return os.environ.get(name) or default


def parse_args():
    # 環境変数から来た文字列の既定値も、argparse が type で変換・検査する
    parser = ArgumentParser(description="YouTube日本語字幕・無音秒数の抽出スクリプト")
    parser.add_argument("--input", type=Path, default=BASE_DIR / "yt_urls.txt",
                        help="URLまたは video_id を1行ずつ書いたファイル (既定: yt_urls.txt)")
    parser.add_argument("--output-dir", type=Path, default=BASE_DIR / "result",
                        help="CSVの保存先フォルダ (既定: result)")
    parser.add_argument("--sleep-min", type=float, default=env_default("YT_SLEEP_MIN", "10.0"),
                        help="次の動画までの最短待機秒数 (既定: 10.0 / 環境変数 YT_SLEEP_MIN)")
    parser.add_argument("--sleep-max", type=float, default=env_default("YT_SLEEP_MAX", "20.0"),
                        help="次の動画までの最長待機秒数 (既定: 20.0 / 環境変数 YT_SLEEP_MAX)")
    parser.add_argument("--min-sleep", type=float, default=1.5,
                        help="同じ動画の中で、取得方法を切り替える前の最短待機秒数 (既定: 1.5)")
    parser.add_argument("--max-sleep", type=float, default=3.5,
                        help="同じ動画の中で、取得方法を切り替える前の最長待機秒数 (既定: 3.5)")
    parser.add_argument("--max-consecutive-blocks", type=int,
                        default=env_default("YT_MAX_CONSECUTIVE_BLOCKS", "3"),
                        help="アクセス制限がこの回数続いたら停止する "
                             "(既定: 3 / 環境変数 YT_MAX_CONSECUTIVE_BLOCKS)")
    parser.add_argument("--cookies", type=Path, default=env_default("YT_COOKIES_FILE", None),
                        help="Netscape形式の cookies.txt。未指定なら入力ファイルと同じフォルダの "
                             "cookies.txt を自動で使う (環境変数 YT_COOKIES_FILE)")
    parser.add_argument("--prefer-ytdlp", action="store_true",
                        help="cookies.txt がなくても、最初から yt-dlp で取得する")
    args = parser.parse_args()
    if not 0 <= args.sleep_min <= args.sleep_max < math.inf:
        parser.error("--sleep-min は0以上、--sleep-max は --sleep-min 以上にしてください。")
    if not 0 <= args.min_sleep <= args.max_sleep < math.inf:
        parser.error("--min-sleep は0以上、--max-sleep は --min-sleep 以上にしてください。")
    if args.max_consecutive_blocks < 1:
        parser.error("--max-consecutive-blocks は1以上にしてください。")
    return args


def find_cookies(args):
    """使用する cookies.txt のパスを返す。なければ None。"""
    explicit = args.cookies is not None
    path = args.cookies if explicit else args.input.parent / "cookies.txt"
    if not path.is_file() or path.stat().st_size == 0:
        if explicit:
            raise FatalError(f"cookies.txt が見つからないか、空です: {path}")
        return None

    try:
        jar = YoutubeDLCookieJar(str(path))
        jar.load()
    except Exception:
        # 認証情報が画面に残らないよう、ファイルの中身を含み得る詳細は表示しない
        raise FatalError(
            f"{path} を読み取れません。Netscape形式 (先頭行が # Netscape HTTP Cookie File) の "
            "テキストか確認してください。JSON形式は使えません。") from None
    if not any(cookie.domain.lstrip(".").endswith("youtube.com") for cookie in jar):
        print("⚠️ cookies.txt に youtube.com のcookieがありません。YouTubeを開いた状態で書き出してください。")
    return path


def process_video(video_id, api, ydl, log, pause, prefer_ytdlp):
    """1本分の (タイトル, セグメント, 字幕の種類) を返す。取得できなければ FetchFailed を送出する。"""
    failures = []

    def try_api():
        try:
            return with_retry(lambda: fetch_with_api(api, video_id))
        except Exception as e:
            failures.append((SOURCE_API, e))
            return None

    def try_ytdlp():
        try:
            return fetch_with_ytdlp(ydl, log, info, info_error)
        except Exception as e:
            failures.append((SOURCE_YTDLP, e))
            return None

    if prefer_ytdlp:
        info, info_error = fetch_video_info(ydl, log, video_id)
        result = try_ytdlp()
        if result is None:
            error = failures[-1][1]
            # 制限中と、字幕がないと分かった場合は、別の方法で通信を増やさない
            if is_blocked(error) or isinstance(error, NoJapaneseSubtitles):
                raise FetchFailed(failures)
            print(f"   ⚠️ {SOURCE_API} で再取得を試します ({type(error).__name__})")
            pause()
            result = try_api()
    else:
        result = try_api()
        if result is None and isinstance(failures[-1][1], PERMANENT_ERRORS):
            raise FetchFailed(failures)
        pause()
        info, info_error = fetch_video_info(ydl, log, video_id)
        if result is None:
            print(f"   ⚠️ {SOURCE_YTDLP} で再取得を試します ({type(failures[-1][1]).__name__})")
            result = try_ytdlp()
        elif info_error is not None:
            print(f"   ⚠️ [{SOURCE_YTDLP}] タイトルを取得できませんでした: {info_error}")

    if result is None:
        raise FetchFailed(failures)
    segments, kind = result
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
    already_done = len(video_ids) - len(pending)
    print(f"📋 対象 {len(video_ids)} 本 / 取得済み {already_done} 本 / 今回 {len(pending)} 本")
    if not pending:
        print("ℹ️ 新しく取得する動画はありません。")
        return 0

    cookies = find_cookies(args)
    prefer_ytdlp = args.prefer_ytdlp or cookies is not None
    if cookies is not None:
        print(f"🍪 cookies.txt を使用します: {cookies}")
    first, second = (SOURCE_YTDLP, SOURCE_API) if prefer_ytdlp else (SOURCE_API, SOURCE_YTDLP)
    print(f"🔀 取得の順番: {first} → {second}")

    def pause():
        time.sleep(random.uniform(args.min_sleep, args.max_sleep))

    api = YouTubeTranscriptApi(http_client=TimeoutSession())
    log = YtDlpLog()
    ydl_options = {
        "quiet": True,
        "logger": log,
        "skip_download": True,
        "ignore_no_formats_error": True,
        # 字幕が欠けた理由を yt-dlp に報告させる (process=False なのでファイルは保存されない)
        "writesubtitles": True,
        "writeautomaticsub": True,
        "extractor_args": {"youtube": {"skip": ["translated_subs"]}},
        "socket_timeout": HTTP_TIMEOUT_SEC,
        "extractor_retries": MAX_RETRIES,
        "retry_sleep_functions": {"extractor": lambda n: BACKOFF_BASE_SEC * (2 ** n)},
        "cachedir": False,
    }
    if cookies is not None:
        ydl_options["cookiefile"] = str(cookies)  # コマンドの --cookies <path> と同じ

    succeeded = failed = consecutive_blocks = 0
    with YoutubeDL(ydl_options) as ydl:
        for index, video_id in enumerate(pending, 1):
            print(f"\n[{index}/{len(pending)}] 🔍 処理中: {watch_url(video_id)}")

            rows, error, title, kind = [], None, "", ""
            try:
                title, segments, kind = process_video(video_id, api, ydl, log, pause, prefer_ytdlp)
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
            else:
                failed += 1
                if isinstance(error, FetchFailed):
                    error_type, details = error.error_type, error.details()
                else:
                    error_type, details = type(error).__name__, [short_message(error)]
                errors.record(video_id, watch_url(video_id), error_type, " | ".join(details))
                print(f"❌ 失敗: {error_type}")
                for detail in details:
                    print(f"   {detail}")

                # 制限以外の失敗では数え直さず、字幕を取得できたときだけ0に戻す
                if is_blocked(error):
                    consecutive_blocks += 1
                    print(f"   🚧 アクセス制限: 連続 {consecutive_blocks}/{args.max_consecutive_blocks} 回")
                if consecutive_blocks >= args.max_consecutive_blocks:
                    total_done = already_done + succeeded
                    print(f"\n🛑 YouTubeのアクセス制限が {consecutive_blocks} 回続いたため、安全のため停止しました。")
                    print(f"   今回: {index}/{len(pending)} 本まで処理 (成功 {succeeded} 本 / 失敗 {failed} 本)")
                    print(f"   全体: {total_done}/{len(video_ids)} 本を取得済み / 残り {len(video_ids) - total_done} 本")
                    print("   ここまでの結果は保存済みです。次のどれかの後に、同じ操作で再実行すると続きから再開します。")
                    print("   - 数時間から1日ほど時間を置く")
                    print("   - 回線のIPアドレスが変わる")
                    print("   - cookies.txt を yt_urls.txt と同じフォルダに置く (設定済みなら書き出し直す)")
                    return 2

            if index < len(pending):
                wait_sec = random.uniform(args.sleep_min, args.sleep_max)
                print(f"⏳ 次の動画まで {wait_sec:.1f} 秒待機...")
                time.sleep(wait_sec)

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

@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo.
echo === YouTube字幕抽出 (使い捨てコンテナ) を開始します ===
echo.

rem // 事前確認: 入力ファイルの有無
if not exist "yt_urls.txt" (
    echo X yt_urls.txt が見つかりません。
    echo   yt_urls.txt.example を yt_urls.txt という名前でコピーし、URLを記入してください。
    echo.
    pause
    exit /b 1
)

rem // cookies.txt は同じフォルダにあれば自動で使われる (フォルダ共有で読み込むため設定は不要)
if exist "cookies.txt" (
    echo   cookies.txt を検出しました。yt-dlp を優先して取得します。
) else (
    echo   cookies.txt はありません。cookieなしで取得します。
)
echo.

rem // ステップ1: 専用イメージをビルド
echo === ステップ1/2: 専用イメージを準備しています... ===
docker compose -f compose.yt-extract.yaml build
if %errorlevel% neq 0 (
    echo.
    echo X イメージのビルドに失敗しました。Docker Desktop が起動しているか確認してください。
    pause
    exit /b 1
)

rem // ステップ2: 抽出を実行 (終了するとコンテナは自動で破棄される)
echo.
echo === ステップ2/2: 字幕を抽出しています... (Ctrl+C で中断、再実行で続きから再開) ===
echo.
docker compose -f compose.yt-extract.yaml run --rm yt-extractor %*
set "YT_RESULT=%errorlevel%"

echo.
echo ----------------------------------------------------
if "%YT_RESULT%"=="0" (
    echo   処理が終了しました。
) else if "%YT_RESULT%"=="2" (
    echo   X YouTubeのアクセス制限が続いたため、安全に停止しました。取得済みの結果は保存されています。
    echo     時間を置くか、cookies.txt をこのフォルダに置いてから、もう一度実行してください。
    echo     続きから再開します。
) else (
    echo   X 途中で停止しました。上のメッセージを確認し、もう一度実行すると続きから再開します。
)
echo.
echo   出力先:
echo   - result\yt_transcript_full.csv
echo   - result\yt_extract_errors.csv  [取得できなかった動画の一覧]
echo.
echo   使い終わったら、次のコマンドで専用イメージを削除できます。結果のCSVは残ります。
echo     docker compose -f compose.yt-extract.yaml down --rmi local
echo ----------------------------------------------------
echo.
pause
exit /b %YT_RESULT%

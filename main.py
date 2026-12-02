import asyncio
import os
import shutil
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote

import pymupdf as fitz  # PyMuPDF (隨 pdf2docx 自動安裝，用於預先檢查 PDF 完整性與加密狀態)
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pdf2docx import Converter
from starlette.background import BackgroundTask

# ---------------------------------------------------------------------------
# 基本與 SEO / 營利設定（皆可透過 Railway 環境變數動態調整）
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
INDEX_HTML_PATH = TEMPLATES_DIR / "index.html"
PAGE_HTML_PATH = TEMPLATES_DIR / "page.html"

SITE_NAME = os.getenv("SITE_NAME", "快轉 PDF")
SITE_URL = os.getenv(
    "SITE_URL", "https://pdf-to-word-web-production.up.railway.app"
).rstrip("/")
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "").strip()
# 申請通過 Google AdSense 後，在 Railway 設定環境變數 ADSENSE_CLIENT=ca-pub-XXXXXXXXXXXXXXXX 即可自動啟用
ADSENSE_CLIENT = os.getenv("ADSENSE_CLIENT", "").strip()

MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "200"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "5"))
UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MB 串流寫入，降低大檔案記憶體峰值

# 限制同時轉檔數量，避免雲端容器記憶體不足（OOM）
conversion_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

# 簡易記憶體滑動視窗速率限制（依來源 IP 計算每分鐘請求次數）
_ip_request_timestamps: dict[str, deque[float]] = defaultdict(deque)
_rate_limit_lock = asyncio.Lock()

app = FastAPI(
    title=f"{SITE_NAME}｜免費 PDF 轉 Word 線上工具",
    description="高還原度 PDF 轉 Word（.docx）免費線上工具，保留表格、圖片與原始排版，免安裝軟體、轉檔後自動刪除暫存檔。",
    version="2.0.0",
)


# ---------------------------------------------------------------------------
# 工具函式
# ---------------------------------------------------------------------------
def cleanup_temp_dir(path: str) -> None:
    """刪除本次轉檔建立的暫存資料夾（包含原始 PDF 與輸出 DOCX）。"""
    shutil.rmtree(path, ignore_errors=True)


def get_client_ip(request: Request) -> str:
    """取得真實用戶端 IP（相容 Railway / Cloudflare 反向代理）。"""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def enforce_rate_limit(client_ip: str) -> None:
    """限制單一 IP 每分鐘最多轉檔次數，避免遭機器人惡意濫用。"""
    if RATE_LIMIT_PER_MINUTE <= 0:
        return
    now = time.monotonic()
    window_start = now - 60.0
    async with _rate_limit_lock:
        timestamps = _ip_request_timestamps[client_ip]
        while timestamps and timestamps[0] < window_start:
            timestamps.popleft()
        if len(timestamps) >= RATE_LIMIT_PER_MINUTE:
            raise HTTPException(
                status_code=429,
                detail=f"操作過於頻繁：每分鐘最多可轉檔 {RATE_LIMIT_PER_MINUTE} 次，請稍候約 1 分鐘後再試。",
            )
        timestamps.append(now)


def build_adsense_head_tag() -> str:
    """若有設定 ADSENSE_CLIENT，自動注入 Google AdSense 腳本。"""
    if not ADSENSE_CLIENT:
        return ""
    return (
        f'<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client={ADSENSE_CLIENT}" '
        'crossorigin="anonymous"></script>'
    )


def render_template_vars(html: str, extra: dict[str, str] | None = None) -> str:
    """替換樣板中的動態設定變數。"""
    replacements = {
        "__SITE_NAME__": SITE_NAME,
        "__SITE_URL__": SITE_URL,
        "__MAX_FILE_SIZE_MB__": str(MAX_FILE_SIZE_MB),
        "__RATE_LIMIT_PER_MINUTE__": str(RATE_LIMIT_PER_MINUTE),
        "__ADSENSE_HEAD__": build_adsense_head_tag(),
        "__ADSENSE_CLASS__": "ad-slot-active" if ADSENSE_CLIENT else "ad-slot-inactive",
        "__ADSENSE_CLIENT__": ADSENSE_CLIENT,
    }
    if extra:
        replacements.update(extra)
    for key, value in replacements.items():
        html = html.replace(key, value)
    return html


def convert_pdf_to_docx(pdf_path: str, docx_path: str) -> None:
    """
    先以 PyMuPDF 驗證 PDF 檔案完整性與加密狀態，
    再使用 pdf2docx 進行高還原度轉檔（保留表格、圖片與排版）。
    """
    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise ValueError("PDF 檔案已損毀或格式不正確，無法開啟。") from exc

    try:
        if doc.is_encrypted:
            raise ValueError(
                "此 PDF 檔案已加密（需要密碼保護），請先解除密碼後再重新上傳。"
            )
        if doc.page_count == 0:
            raise ValueError("此 PDF 檔案沒有任何頁面，無法進行轉檔。")
    finally:
        doc.close()

    cv = None
    try:
        cv = Converter(pdf_path)
        cv.convert(docx_path, start=0, end=None, multi_processing=False)
    except ValueError:
        raise
    except Exception as exc:
        raise RuntimeError(
            "轉檔過程中發生錯誤，可能是 PDF 內部結構異常或包含不支援的元素。"
        ) from exc
    finally:
        if cv is not None:
            cv.close()

    if not os.path.exists(docx_path) or os.path.getsize(docx_path) == 0:
        raise RuntimeError("轉檔未產生有效的 Word 檔案，請確認原始 PDF 內容是否正常。")


# ---------------------------------------------------------------------------
# 法定與說明頁面內容（AdSense 審核必備）
# ---------------------------------------------------------------------------
def render_info_page(title: str, description: str, path: str, body_html: str) -> HTMLResponse:
    if not PAGE_HTML_PATH.exists():
        raise HTTPException(status_code=500, detail="找不到頁面樣板 templates/page.html。")
    html = PAGE_HTML_PATH.read_text(encoding="utf-8")
    rendered = render_template_vars(
        html,
        {
            "__PAGE_TITLE__": title,
            "__PAGE_DESCRIPTION__": description,
            "__PAGE_URL__": f"{SITE_URL}{path}",
            "__PAGE_BODY__": body_html,
        },
    )
    return HTMLResponse(content=rendered)


# ---------------------------------------------------------------------------
# 路由定義
# ---------------------------------------------------------------------------
@app.get("/health")
async def health_check() -> dict[str, str]:
    """提供雲端平台健康檢查端點。"""
    return {"status": "ok"}


def serve_html_template(filename: str) -> HTMLResponse:
    """讀取並渲染指定的 HTML 樣板。"""
    file_path = TEMPLATES_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=500, detail=f"找不到前端網頁檔案 templates/{filename}。")
    html_content = file_path.read_text(encoding="utf-8")
    return HTMLResponse(content=render_template_vars(html_content))


@app.get("/", response_class=HTMLResponse)
async def serve_index() -> HTMLResponse:
    """提供 SEO 最佳化的繁體中文主頁（PDF 轉 Word）。"""
    return serve_html_template("index.html")


@app.get("/merge-pdf", response_class=HTMLResponse)
async def serve_merge_pdf() -> HTMLResponse:
    """提供純瀏覽器本機運算的 PDF 合併工具頁。"""
    return serve_html_template("merge_pdf.html")


@app.get("/split-pdf", response_class=HTMLResponse)
async def serve_split_pdf() -> HTMLResponse:
    """提供純瀏覽器本機運算的 PDF 分割工具頁。"""
    return serve_html_template("split_pdf.html")


@app.get("/image-to-pdf", response_class=HTMLResponse)
async def serve_image_to_pdf() -> HTMLResponse:
    """提供純瀏覽器本機運算的圖片轉 PDF 工具頁。"""
    return serve_html_template("image_to_pdf.html")


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page() -> HTMLResponse:
    body = f"""
    <h1>隱私權政策（Privacy Policy）</h1>
    <p class="meta">最後更新日期：2026 年 12 月</p>
    <p>歡迎使用 <strong>{SITE_NAME}</strong>（以下簡稱「本網站」）。我們非常重視您的個人資料與文件隱私，以下說明本網站如何處理您上傳的檔案與瀏覽資訊。</p>

    <h2>1. 檔案處理與自動刪除機制</h2>
    <ul>
      <li>您上傳的 PDF 檔案僅用於即時轉換為 Word（<code>.docx</code>）檔案，絕不用於人工檢視、訓練模型或任何其他用途。</li>
      <li>每次轉檔皆於伺服器獨立暫存目錄中進行；轉檔完成並傳送下載後（或發生錯誤時），系統會<strong>立即自動刪除原始 PDF 與生成的 DOCX 檔案</strong>，不在伺服器、資料庫或雲端儲存空間保留任何副本。</li>
      <li>儘管我們採取即時刪除機制，若您的文件屬於高度機密資料，仍建議優先使用本機離線軟體進行處理。</li>
    </ul>

    <h2>2. 伺服器存取日誌與防濫用保護</h2>
    <p>為維持系統穩定與防止自動化機器人濫用，本網站會於記憶體中暫時計算來源 IP 的短時間請求頻率（速率限制），伺服器平台亦可能保留標準 HTTP 連線日誌（如時間戳記與狀態碼），但絕不記錄您上傳的檔案內容。</p>

    <h2>3. Cookie 與第三方廣告服務（Google AdSense）</h2>
    <p>本網站未來或目前可能使用 Google AdSense 等第三方廣告服務以維持伺服器運作。Google 等第三方廠商會使用 Cookie，根據使用者先前造訪本網站或其他網站的紀錄放送個人化廣告。</p>
    <p>您可以隨時前往 <a href="https://adssettings.google.com/" target="_blank" rel="noopener noreferrer">Google 廣告設定</a> 選擇停用個人化廣告，或在瀏覽器設定中管理與清除 Cookie。</p>

    <h2>4. 隱私權政策修訂</h2>
    <p>本網站保留隨時修訂本政策之權利，修訂後內容將直接公佈於本頁面。</p>
    """
    return render_info_page(
        title=f"隱私權政策｜{SITE_NAME}",
        description=f"{SITE_NAME} 隱私權政策：說明 PDF 檔案轉完即刪機制、Cookie 與第三方廣告聲明。",
        path="/privacy",
        body_html=body,
    )


@app.get("/terms", response_class=HTMLResponse)
async def terms_page() -> HTMLResponse:
    body = f"""
    <h1>使用條款（Terms of Service）</h1>
    <p class="meta">最後更新日期：2026 年 12 月</p>
    <p>當您使用 <strong>{SITE_NAME}</strong> 提供之 PDF 轉 Word 線上服務時，即表示您已閱讀並同意以下條款：</p>

    <h2>1. 合法使用與著作權責任</h2>
    <ul>
      <li>您保證所上傳的 PDF 檔案為您合法擁有或已取得授權轉換之文件，且不包含違法、侵權或惡意程式碼內容。</li>
      <li>本網站不支援破解加密或受密碼保護之 PDF 文件。</li>
    </ul>

    <h2>2. 合理使用限制</h2>
    <ul>
      <li>目前單一檔案大小上限為 <strong>{MAX_FILE_SIZE_MB} MB</strong>，單一 IP 每分鐘最多可執行 <strong>{RATE_LIMIT_PER_MINUTE} 次</strong>轉檔。</li>
      <li>禁止以爬蟲、自動化腳本或壓力測試方式干擾本網站正常運作。</li>
    </ul>

    <h2>3. 免責聲明</h2>
    <p>本網站係依「現況（As-Is）」免費提供服務。我們致力於透過高還原度引擎保留表格、圖片與排版，但因 PDF 來源格式多樣（如純掃描圖檔或特殊內嵌字型），恕不保證所有檔案皆能 100% 無誤差轉換，亦不對因轉檔結果或服務中斷造成之間接損失負賠償責任。</p>
    """
    return render_info_page(
        title=f"使用條款｜{SITE_NAME}",
        description=f"{SITE_NAME} 使用條款、合理使用規範與免責聲明。",
        path="/terms",
        body_html=body,
    )


@app.get("/about", response_class=HTMLResponse)
async def about_page() -> HTMLResponse:
    contact_block = (
        f'<p>若您有任何功能建議、問題回報或合作洽詢，歡迎來信至：<a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a></p>'
        if CONTACT_EMAIL
        else "<p>若您有任何功能建議或問題回報，歡迎透過專案頁面與我們聯繫；網站管理員可於伺服器環境變數設定 <code>CONTACT_EMAIL</code> 以顯示聯絡信箱。</p>"
    )
    body = f"""
    <h1>關於 {SITE_NAME}</h1>
    <p><strong>{SITE_NAME}</strong> 是一個專注於「簡單、免費、高還原度」的繁體中文線上文件工具，幫助上班族、學生與自由工作者快速將 PDF 轉換為可編輯的 Microsoft Word（<code>.docx</code>）檔案。</p>

    <h2>我們的核心特色</h2>
    <ul>
      <li><strong>高還原度排版引擎</strong>：深度解析 PDF 文字座標、表格框線與內嵌圖片，大幅減少轉檔後跑版的困擾。</li>
      <li><strong>免註冊、免安裝</strong>：無論在電腦或手機瀏覽器，打開網頁拖曳檔案就能完成轉換。</li>
      <li><strong>重視檔案隱私</strong>：所有上傳檔案僅供當次轉換，下載完成立即自伺服器刪除，絕不留存。</li>
    </ul>

    <h2>聯絡我們</h2>
    {contact_block}
    """
    return render_info_page(
        title=f"關於我們｜{SITE_NAME}",
        description=f"認識 {SITE_NAME} 免費 PDF 轉 Word 線上工具的設計理念與聯絡方式。",
        path="/about",
        body_html=body,
    )


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt() -> PlainTextResponse:
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /health\n\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )
    return PlainTextResponse(content=content)


@app.get("/sitemap.xml")
async def sitemap_xml() -> Response:
    urls = [
        ("/", "weekly", "1.0"),
        ("/merge-pdf", "weekly", "0.9"),
        ("/split-pdf", "weekly", "0.9"),
        ("/image-to-pdf", "weekly", "0.9"),
        ("/about", "monthly", "0.6"),
        ("/privacy", "monthly", "0.5"),
        ("/terms", "monthly", "0.5"),
    ]
    items = "\n".join(
        f"  <url>\n"
        f"    <loc>{SITE_URL}{path}</loc>\n"
        f"    <changefreq>{freq}</changefreq>\n"
        f"    <priority>{priority}</priority>\n"
        f"  </url>"
        for path, freq, priority in urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{items}\n"
        "</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/ads.txt", response_class=PlainTextResponse)
async def ads_txt() -> PlainTextResponse:
    if ADSENSE_CLIENT.startswith("ca-pub-"):
        pub_id = ADSENSE_CLIENT.replace("ca-", "", 1)
        return PlainTextResponse(
            content=f"google.com, {pub_id}, DIRECT, f08c47fec0942fa0\n"
        )
    return PlainTextResponse(
        content="# AdSense not configured yet. Set ADSENSE_CLIENT=ca-pub-XXXXXXXXXXXXXXXX in environment variables.\n"
    )


@app.post("/api/convert")
async def convert_endpoint(request: Request, file: UploadFile = File(...)) -> FileResponse:
    """接收上傳的 PDF，轉換為 DOCX 並回傳下載，完成後自動刪除伺服器暫存檔。"""
    client_ip = get_client_ip(request)
    await enforce_rate_limit(client_ip)

    original_filename = file.filename or ""
    if not original_filename.lower().endswith(".pdf"):
        await file.close()
        raise HTTPException(
            status_code=400,
            detail="檔案格式錯誤：僅支援副檔名為 .pdf 的檔案。",
        )

    temp_dir = tempfile.mkdtemp(prefix="pdf2docx_")
    pdf_path = os.path.join(temp_dir, "input.pdf")
    docx_path = os.path.join(temp_dir, "output.docx")

    try:
        total_bytes = 0
        header_sample = bytearray()

        with open(pdf_path, "wb") as f:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_FILE_SIZE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"檔案大小超過上限（最大 {MAX_FILE_SIZE_MB} MB），請壓縮後再試。",
                    )
                if len(header_sample) < 1024:
                    header_sample.extend(chunk[: 1024 - len(header_sample)])
                f.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=400,
                detail="上傳的檔案是空的（0 位元組），請確認後重試。",
            )

        if b"%PDF-" not in bytes(header_sample):
            raise HTTPException(
                status_code=400,
                detail="檔案內容不是有效的 PDF 格式（可能是修改過副檔名的其他檔案）。",
            )

        async with conversion_semaphore:
            await run_in_threadpool(convert_pdf_to_docx, pdf_path, docx_path)
    except HTTPException:
        cleanup_temp_dir(temp_dir)
        raise
    except ValueError as exc:
        cleanup_temp_dir(temp_dir)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        cleanup_temp_dir(temp_dir)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        cleanup_temp_dir(temp_dir)
        raise HTTPException(
            status_code=500,
            detail=f"伺服器發生未預期的錯誤：{exc}",
        ) from exc
    finally:
        await file.close()

    output_stem = Path(original_filename).stem or "converted"
    output_filename = f"{output_stem}.docx"
    encoded_filename = quote(output_filename)

    return FileResponse(
        path=docx_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=output_filename,
        headers={"X-Output-Filename": encoded_filename},
        background=BackgroundTask(cleanup_temp_dir, temp_dir),
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)

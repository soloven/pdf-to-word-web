import asyncio
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

import pymupdf as fitz  # PyMuPDF (隨 pdf2docx 自動安裝，用於預先檢查 PDF 完整性與加密狀態)
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse
from pdf2docx import Converter
from starlette.background import BackgroundTask

# ---------------------------------------------------------------------------
# 基本設定（支援透過環境變數調整，方便雲端部署）
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = BASE_DIR / "templates" / "index.html"
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "200"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))
UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MB 串流寫入，降低大檔案記憶體峰值

# 限制同時轉檔數量，避免雲端容器記憶體不足（OOM）
conversion_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

app = FastAPI(
    title="PDF 轉 Word 線上網頁工具",
    description="使用 FastAPI 與 pdf2docx 進行高還原度 PDF 轉 DOCX 轉檔",
    version="1.2.0",
)


# ---------------------------------------------------------------------------
# 工具函式
# ---------------------------------------------------------------------------
def cleanup_temp_dir(path: str) -> None:
    """刪除本次轉檔建立的暫存資料夾（包含原始 PDF 與輸出 DOCX）。"""
    shutil.rmtree(path, ignore_errors=True)


def convert_pdf_to_docx(pdf_path: str, docx_path: str) -> None:
    """
    先以 PyMuPDF 驗證 PDF 檔案完整性與加密狀態，
    再使用 pdf2docx 進行高還原度轉檔（保留表格、圖片與排版）。
    """
    # 1. 預先檢查 PDF 是否損毀、加密或為空頁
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

    # 2. 使用 pdf2docx 執行轉檔
    cv = None
    try:
        cv = Converter(pdf_path)
        # multi_processing=False 可避免容器與跨平台環境下的多行程啟動問題與額外記憶體消耗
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

    # 3. 確認輸出檔案已成功產生
    if not os.path.exists(docx_path) or os.path.getsize(docx_path) == 0:
        raise RuntimeError("轉檔未產生有效的 Word 檔案，請確認原始 PDF 內容是否正常。")


# ---------------------------------------------------------------------------
# 路由定義
# ---------------------------------------------------------------------------
@app.get("/health")
async def health_check() -> dict[str, str]:
    """提供雲端平台（Render / Railway / Fly.io 等）健康檢查端點。"""
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def serve_index() -> HTMLResponse:
    """提供單頁式繁體中文前端網頁，並自動注入目前檔案大小上限設定。"""
    if not INDEX_HTML_PATH.exists():
        raise HTTPException(status_code=500, detail="找不到前端網頁檔案 templates/index.html。")
    html_content = INDEX_HTML_PATH.read_text(encoding="utf-8")
    html_content = html_content.replace("__MAX_FILE_SIZE_MB__", str(MAX_FILE_SIZE_MB))
    return HTMLResponse(content=html_content)


@app.post("/api/convert")
async def convert_endpoint(file: UploadFile = File(...)) -> FileResponse:
    """接收上傳的 PDF，轉換為 DOCX 並回傳下載，完成後自動刪除伺服器暫存檔。"""
    original_filename = file.filename or ""
    if not original_filename.lower().endswith(".pdf"):
        await file.close()
        raise HTTPException(
            status_code=400,
            detail="檔案格式錯誤：僅支援副檔名為 .pdf 的檔案。",
        )

    # 建立本次請求專用的暫存資料夾，採用分塊串流寫入以節省記憶體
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

        # 標準 PDF 檔案在前 1024 bytes 內必包含 %PDF- 標記
        if b"%PDF-" not in bytes(header_sample):
            raise HTTPException(
                status_code=400,
                detail="檔案內容不是有效的 PDF 格式（可能是修改過副檔名的其他檔案）。",
            )

        # 排隊進入轉檔執行緒池，避免多人同時轉檔導致雲端記憶體爆掉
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

    # 組合下載檔名（保留原檔名並將副檔名改為 .docx）
    output_stem = Path(original_filename).stem or "converted"
    output_filename = f"{output_stem}.docx"
    encoded_filename = quote(output_filename)

    # 透過 BackgroundTask 確保檔案串流下載完成後，立即刪除暫存資料夾
    return FileResponse(
        path=docx_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=output_filename,
        headers={
            "X-Output-Filename": encoded_filename,
        },
        background=BackgroundTask(cleanup_temp_dir, temp_dir),
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)

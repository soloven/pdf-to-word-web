# PDF 轉 Word 線上網頁工具

使用 **FastAPI** 與 **`pdf2docx`** 打造的高還原度 PDF 轉 Word（`.docx`）網頁工具，高度保留原始 PDF 的表格、圖片與版面結構。

## 功能特色
- 繁體中文介面，支援拖曳上傳 PDF 與轉檔中動畫。
- 轉檔完成後自動下載 `.docx` 檔案（完整保留中文檔名）。
- 轉檔完成後立即自動刪除伺服器暫存檔，不留存檔案。
- 內建防呆與錯誤檢查（非 PDF 格式、空檔、超過 200 MB、加密或損毀 PDF 皆有明確提示，上限可透過 `MAX_FILE_SIZE_MB` 調整）。
- 支援 Docker 與 Render 一鍵雲端部署。

## 專案結構
```text
.
├── Dockerfile
├── render.yaml
├── main.py
├── requirements.txt
└── templates/
    └── index.html
```

## 本機執行
```bash
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```
開啟瀏覽器前往 `http://localhost:8000` 即可使用。

## 雲端部署（Render）
1. 將本專案推送至 GitHub 倉庫。
2. 前往 [Render](https://render.com/)，點選 **New + → Blueprint**。
3. 選擇此 GitHub 倉庫並點擊 **Apply**，等待建置完成即可取得公開網址分享給他人使用。

import os
import json
import base64
import binascii
import io
import re
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from openpyxl import Workbook
from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"

load_dotenv(BASE_DIR / ".env", override=True, encoding="utf-8-sig")

UPLOAD_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)

CLAUDE_API_KEY = os.getenv("CLAUDE_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-4-6")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "evrak-files")
APP_USERNAME = os.getenv("APP_USERNAME", "")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "20")) * 1024 * 1024
MODEL_ALIASES = {
    "claude-opus-4.6": "claude-opus-4-6",
}


def normalize_model_name(value: str) -> str:
    model_name = (value or "").strip()
    if "=" in model_name:
        model_name = model_name.split("=")[-1].strip()
    return MODEL_ALIASES.get(model_name, model_name or "claude-opus-4-6")

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DATA_DIR / 'app.db'}")
engine_kwargs = {}
if DATABASE_URL.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
engine = create_engine(DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

app = FastAPI(title="Evrak AI")


def has_valid_credentials(request: Request) -> bool:
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return False
    username, separator, password = decoded.partition(b":")
    user_ok = secrets.compare_digest(username, APP_USERNAME.encode("utf-8"))
    password_ok = secrets.compare_digest(password, APP_PASSWORD.encode("utf-8"))
    return bool(separator) and user_ok and password_ok


def is_cross_site(request: Request) -> bool:
    """Tarayici baska bir siteden form gonderiyorsa True doner (CSRF korumasi)."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site not in {"same-origin", "none"}
    origin = request.headers.get("origin")
    return bool(origin) and urlsplit(origin).netloc != request.headers.get("host", "")


def check_request(request: Request) -> Response | None:
    path = request.url.path
    if path == "/health" or path.startswith("/static/"):
        return None
    if not APP_USERNAME or not APP_PASSWORD:
        return PlainTextResponse(
            "APP_USERNAME ve APP_PASSWORD tanimli degil; uygulama kilitli.", status_code=503
        )
    if not has_valid_credentials(request):
        return PlainTextResponse(
            "Giris gerekli.",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Evrak AI", charset="UTF-8"'},
        )
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if is_cross_site(request):
            return PlainTextResponse("Istek reddedildi.", status_code=403)
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            return PlainTextResponse("Content-Length gerekli.", status_code=411)
        # Form alanlari ve multipart sinirlari icin 1 MB pay birakilir.
        if int(length) > MAX_UPLOAD_BYTES + 1024 * 1024:
            return PlainTextResponse("Dosya cok buyuk.", status_code=413)
    return None


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    response = check_request(request)
    if response is None:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


jinja_env = Environment(
    loader=FileSystemLoader(str(BASE_DIR / "templates")),
    autoescape=select_autoescape(["html", "xml"]),
    cache_size=0,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class Record(Base):
    __tablename__ = "records"
    id = Column(Integer, primary_key=True, index=True)
    musteri = Column(String, default="")
    belge_tipi = Column(String, default="")
    firma = Column(String, default="")
    vergi_no = Column(String, default="")
    tarih = Column(String, default="")
    belge_no = Column(String, default="")
    matrah = Column(Float, default=0.0)
    kdv_orani = Column(String, default="")
    kdv_tutari = Column(Float, default=0.0)
    toplam = Column(Float, default=0.0)
    aciklama = Column(String, default="")
    dosya_adi = Column(String, default="")
    dosya_yolu = Column(String, default="")
    durum = Column(String, default="Kontrol")
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)


def safe_float(value) -> float:
    if value in (None, "", "-"):
        return 0.0
    try:
        text = str(value).replace("TL", "").replace("TRY", "").replace("%", "").strip()
        text = re.sub(r"[^\d,.\-]", "", text)
        if not text or text in {"-", ",", "."}:
            return 0.0

        last_dot = text.rfind(".")
        last_comma = text.rfind(",")

        if last_dot != -1 and last_comma != -1:
            if last_dot > last_comma:
                decimal_sep = "."
                thousands_sep = ","
            else:
                decimal_sep = ","
                thousands_sep = "."
            text = text.replace(thousands_sep, "")
            text = text.replace(decimal_sep, ".")
        elif last_comma != -1:
            digits_after = len(text) - last_comma - 1
            if digits_after == 3 and text.count(",") == 1:
                text = text.replace(",", "")
            else:
                text = text.replace(".", "")
                text = text.replace(",", ".")
        elif last_dot != -1:
            digits_after = len(text) - last_dot - 1
            if digits_after == 3 and text.count(".") == 1:
                text = text.replace(".", "")
            else:
                text = text.replace(",", "")

        return float(text)
    except Exception:
        return 0.0


def file_to_base64(filepath: Path) -> str:
    with open(filepath, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def get_mime_type(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".pdf"):
        return "application/pdf"
    return "application/octet-stream"


def is_supabase_storage_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_SECRET_KEY and SUPABASE_BUCKET)


def build_file_url(path: str) -> str:
    """Kayitli dosya icin giris gerektiren uygulama ici adresi dondurur."""
    if not path:
        return ""
    if path.startswith(("http://", "https://")):
        # Eski kayitlar herkese acik Supabase adresi tutuyor.
        prefix = f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/"
        if not SUPABASE_URL or not path.startswith(prefix):
            return ""
        path = unquote(path[len(prefix):])
    return f"/dosya/{quote(path, safe='')}"


def upload_to_supabase_storage(filepath: Path, object_name: str, mime_type: str) -> None:
    if not is_supabase_storage_enabled():
        return

    upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{object_name}"
    headers = {
        "apikey": SUPABASE_SECRET_KEY,
        "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
        "Content-Type": mime_type,
        "x-upsert": "true",
    }
    with open(filepath, "rb") as file_handle:
        response = requests.post(upload_url, headers=headers, data=file_handle, timeout=120)
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = response.text[:500] if response.text else "Dosya depolamaya yuklenemedi."
        raise HTTPException(status_code=502, detail=detail) from exc


def build_claude_content(filepath: Path, prompt: str) -> list[dict]:
    mime_type = get_mime_type(filepath.name)
    b64 = file_to_base64(filepath)

    if mime_type == "application/pdf":
        file_block = {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": mime_type,
                "data": b64,
            },
        }
    else:
        file_block = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": mime_type,
                "data": b64,
            },
        }

    return [
        file_block,
        {
            "type": "text",
            "text": prompt,
        },
    ]


def extract_with_claude(filepath: Path) -> dict:
    if not CLAUDE_API_KEY:
        raise HTTPException(status_code=500, detail="CLAUDE_API_KEY tanımlı değil.")
    model_name = normalize_model_name(CLAUDE_MODEL)

    prompt = """
Sen Türkiye'de çalışan deneyimli bir mali müşavir yardımcısısın.
Kullanıcının yüklediği belgeyi analiz et ve sadece aşağıdaki JSON yapısında cevap ver:
{
  "belge_tipi": "",
  "firma": "",
  "vergi_no": "",
  "tarih": "",
  "belge_no": "",
  "matrah": "",
  "kdv_orani": "",
  "kdv_tutari": "",
  "toplam": "",
  "aciklama": ""
}
Kurallar:
- Çıktıyı sadece JSON olarak ver
- Tarih formatı YYYY-MM-DD olsun
- Emin olmadığın alanları boş bırak
- Türkiye belgelerine göre yorumla
- Belge tipi şu seçeneklerden biri olsun:
  "fiş", "alış faturası", "satış faturası", "e-Arşiv", "e-Fatura", "serbest meslek makbuzu", "gider pusulası", "diğer"
- Sayısal alanlarda sadece sayı döndür
"""
    payload = {
        "model": model_name,
        "max_tokens": 1024,
        "messages": [
            {
                "role": "user",
                "content": build_claude_content(filepath, prompt),
            }
        ],
    }
    headers = {
        "x-api-key": CLAUDE_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    response = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers=headers,
        json=payload,
        timeout=120,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = response.text[:500] if response.text else "AI isteği başarısız oldu."
        raise HTTPException(status_code=502, detail=detail) from exc

    data = response.json()
    text_output = ""
    for content in data.get("content", []):
        if content.get("type") == "text":
            text_output += content.get("text", "")
    if not text_output.strip():
        raise HTTPException(status_code=500, detail="AI cevabı alınamadı.")
    try:
        parsed = json.loads(text_output)
    except json.JSONDecodeError:
        cleaned = text_output.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(cleaned)
    return {
        "belge_tipi": parsed.get("belge_tipi", ""),
        "firma": parsed.get("firma", ""),
        "vergi_no": parsed.get("vergi_no", ""),
        "tarih": parsed.get("tarih", ""),
        "belge_no": parsed.get("belge_no", ""),
        "matrah": parsed.get("matrah", ""),
        "kdv_orani": parsed.get("kdv_orani", ""),
        "kdv_tutari": parsed.get("kdv_tutari", ""),
        "toplam": parsed.get("toplam", ""),
        "aciklama": parsed.get("aciklama", ""),
    }


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    template = jinja_env.get_template("index.html")
    return HTMLResponse(template.render(request=request))


@app.post("/upload", response_class=HTMLResponse)
async def upload_document(
    request: Request,
    musteri: str = Form(...),
    file: UploadFile = File(...),
):
    if not file.filename:
        raise HTTPException(status_code=400, detail="Dosya seçilmedi.")

    mime_type = get_mime_type(file.filename)
    if mime_type == "application/octet-stream":
        raise HTTPException(status_code=400, detail="Sadece resim dosyaları ve PDF yükleyebilirsiniz.")

    if file.size is None or file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Dosya çok büyük.")

    # Diskteki ad kullanicidan gelmez: tahmin edilemez ve dizin disina cikamaz.
    original_name = re.split(r"[\\/]", file.filename)[-1]
    stored_name = f"{uuid.uuid4().hex}{Path(original_name).suffix.lower()}"
    file_path = UPLOAD_DIR / stored_name

    try:
        file_path.write_bytes(await file.read())
        upload_to_supabase_storage(file_path, stored_name, mime_type)
        ai_result = extract_with_claude(file_path)
    finally:
        if file_path.exists():
            file_path.unlink()

    context = {
        "request": request,
        "musteri": musteri,
        "dosya_adi": original_name,
        "dosya_yolu": stored_name,
        "dosya_url": build_file_url(stored_name),
        "result": ai_result,
        "is_pdf": mime_type == "application/pdf",
    }
    template = jinja_env.get_template("review.html")
    return HTMLResponse(template.render(**context))


@app.get("/dosya/{name}")
def get_file(name: str):
    mime_type = get_mime_type(name)
    if re.search(r"[\\/]", name) or name.startswith(".") or mime_type == "application/octet-stream":
        raise HTTPException(status_code=404, detail="Dosya bulunamadı.")
    if not is_supabase_storage_enabled():
        raise HTTPException(status_code=404, detail="Dosya saklanmamış.")
    response = requests.get(
        f"{SUPABASE_URL}/storage/v1/object/authenticated/{SUPABASE_BUCKET}/{quote(name, safe='')}",
        headers={"apikey": SUPABASE_SECRET_KEY, "Authorization": f"Bearer {SUPABASE_SECRET_KEY}"},
        timeout=60,
    )
    if not response.ok:
        raise HTTPException(status_code=404, detail="Dosya bulunamadı.")
    return Response(content=response.content, media_type=mime_type)


@app.post("/save")
async def save_record(
    musteri: str = Form(...),
    belge_tipi: str = Form(""),
    firma: str = Form(""),
    vergi_no: str = Form(""),
    tarih: str = Form(""),
    belge_no: str = Form(""),
    matrah: str = Form(""),
    kdv_orani: str = Form(""),
    kdv_tutari: str = Form(""),
    toplam: str = Form(""),
    aciklama: str = Form(""),
    dosya_adi: str = Form(""),
    dosya_yolu: str = Form(""),
    durum: str = Form("Onaylandı"),
):
    db = SessionLocal()
    try:
        record = Record(
            musteri=musteri,
            belge_tipi=belge_tipi,
            firma=firma,
            vergi_no=vergi_no,
            tarih=tarih,
            belge_no=belge_no,
            matrah=safe_float(matrah),
            kdv_orani=kdv_orani,
            kdv_tutari=safe_float(kdv_tutari),
            toplam=safe_float(toplam),
            aciklama=aciklama,
            dosya_adi=dosya_adi,
            dosya_yolu=dosya_yolu,
            durum=durum,
        )
        db.add(record)
        db.commit()
    finally:
        db.close()
    return RedirectResponse(url="/records", status_code=303)


@app.get("/records", response_class=HTMLResponse)
def list_records(request: Request):
    db = SessionLocal()
    try:
        records = db.query(Record).order_by(Record.created_at.desc()).all()
    finally:
        db.close()
    for record in records:
        record.preview_url = build_file_url(record.dosya_yolu or record.dosya_adi or "")
    template = jinja_env.get_template("records.html")
    return HTMLResponse(template.render(request=request, records=records))


@app.get("/export")
def export_excel():
    db = SessionLocal()
    try:
        records = db.query(Record).order_by(Record.created_at.desc()).all()
    finally:
        db.close()
    wb = Workbook()
    ws = wb.active
    ws.title = "Evraklar"
    headers = [
        "Müşteri",
        "Belge Türü",
        "Firma",
        "Vergi No",
        "Tarih",
        "Belge No",
        "Matrah",
        "KDV Oranı",
        "KDV Tutarı",
        "Toplam",
        "Açıklama",
        "Dosya Adı",
        "Durum",
        "Kayıt Tarihi",
    ]
    ws.append(headers)
    for r in records:
        ws.append(
            [
                r.musteri,
                r.belge_tipi,
                r.firma,
                r.vergi_no,
                r.tarih,
                r.belge_no,
                r.matrah,
                r.kdv_orani,
                r.kdv_tutari,
                r.toplam,
                r.aciklama,
                r.dosya_adi,
                r.durum,
                r.created_at.strftime("%Y-%m-%d %H:%M"),
            ]
        )
    # "=" ile baslayan metinler Excel'de formul olarak calismasin.
    for row in ws.iter_rows():
        for cell in row:
            if cell.data_type == "f":
                cell.data_type = "s"
    output = io.BytesIO()
    wb.save(output)
    export_name = f"evraklar_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return Response(
        content=output.getvalue(),
        headers={"Content-Disposition": f'attachment; filename="{export_name}"'},
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

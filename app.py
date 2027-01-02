from flask import Flask, render_template, request, redirect, url_for, flash, send_file, abort, session, make_response, jsonify, current_app
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from datetime import datetime, date, timedelta
from sqlalchemy import text, case, or_, inspect, func
from sqlalchemy.orm import deferred, selectinload
import os
import json
import os
from fpdf import FPDF
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import secrets
from io import BytesIO
import urllib.parse
import urllib.request
import io
import zipfile
import hashlib
from PIL import Image, ImageOps
from functools import wraps
import csv
import threading
import time
import traceback
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side
import re
import xml.etree.ElementTree as ET

import base64
import requests

import uuid
import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError
# --------- Util: compress/resize uploaded photos ---------
def process_uploaded_photo(file_storage, max_size=(1600, 1600), quality=80, thumb_max_size=(480, 480), thumb_quality=65):
    """Resize/compress an uploaded image to keep DB small and fast.

    Returns (filename, content_type, data_bytes, thumb_bytes, thumb_content_type)
    or (None, None, None, None, None) on failure.
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        return None, None, None, None, None

    try:
        raw = file_storage.read()
        if not raw:
            return None, None, None, None, None

        img = Image.open(BytesIO(raw))
        # Corrige orientação baseada no EXIF (fotos de celular)
        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass

        # garante formato compatível
        img = img.convert("RGB")

        max_side = int(os.environ.get("UPLOAD_IMAGE_MAX_SIDE", "1600"))
        jpg_quality = int(os.environ.get("UPLOAD_IMAGE_JPEG_QUALITY", "80"))
        thumb_side = int(os.environ.get("UPLOAD_THUMB_MAX_SIDE", "420"))
        thumb_quality = int(os.environ.get("UPLOAD_THUMB_JPEG_QUALITY", "70"))

        # FULL (já comprimida)
        full = img.copy()
        full.thumbnail((max_side, max_side))
        buf = BytesIO()
        full.save(buf, format="JPEG", quality=jpg_quality, optimize=True, progressive=True)
        full_bytes = buf.getvalue()

        # THUMB
        thumb = img.copy()
        thumb.thumbnail((thumb_side, thumb_side))
        buf2 = BytesIO()
        thumb.save(buf2, format="JPEG", quality=thumb_quality, optimize=True, progressive=True)
        thumb_bytes = buf2.getvalue()

        base_name, _ = os.path.splitext(file_storage.filename or "foto.jpg")
        safe_name = secure_filename(base_name) or "foto"
        filename = f"{safe_name}.jpg"

        return filename[:255], "image/jpeg", full_bytes, thumb_bytes, "image/jpeg"

    except Exception:
        # Se der qualquer erro ao processar a imagem, tenta salvar o arquivo original (sem thumb)
        try:
            try:
                file_storage.seek(0)
            except Exception:
                pass
            data = file_storage.read()
            if not data:
                return None, None, None, None, None
            filename = secure_filename(file_storage.filename) or "arquivo.bin"
            return filename[:255], (file_storage.mimetype or "application/octet-stream"), data, None, None
        except Exception:
            return None, None, None, None, None







def extract_photo_date_from_exif(raw_bytes):
    """Tenta extrair a data da foto a partir do EXIF.

    Retorna um datetime.date ou None.
    """
    if not raw_bytes:
        return None
    try:
        img = Image.open(BytesIO(raw_bytes))
        exif = getattr(img, "_getexif", lambda: None)() or {}
        # 36867 = DateTimeOriginal, 306 = DateTime
        dt_str = exif.get(36867) or exif.get(306)
        if not dt_str:
            return None
        # Formato típico: 'YYYY:MM:DD HH:MM:SS'
        parts = str(dt_str).split()
        if not parts:
            return None
        date_part = parts[0].replace(":", "-")
        try:
            dt = datetime.strptime(date_part, "%Y-%m-%d")
            return dt.date()
        except Exception:
            return None
    except Exception:
        return None



def _extract_kmz_meta(name: str | None, description: str | None):
    name = (name or '').strip()
    description = (description or '').strip()
    port_label = None
    pon_name = None
    ote_label = None
    splitter_name = None

    m = re.search(r"\b(P\d+)\b", name, re.I)
    if m:
        port_label = m.group(1).upper()

    m = re.search(r"(?:^|[;|\n\r ]+)PON\s*[:= -]*\s*(\d+)\b", description, re.I)
    if m:
        pon_name = f"PON {m.group(1)}"

    if not pon_name:
        m = re.search(r"(?:^|[;|\n\r ]+)P(\d+)\b", description, re.I)
        if m:
            pon_name = f"PON {m.group(1)}"

    m = re.search(r"(?:OTE|FIBRAS?)\s*[:= -]*\s*([0-9]+(?:\s*[-/]\s*[0-9]+)?)", description, re.I)
    if m:
        ote_label = re.sub(r"\s+", '', m.group(1))
    else:
        m = re.search(r"\b([0-9]+\s*[-/]\s*[0-9]+)\b", description)
        if m:
            ote_label = re.sub(r"\s+", '', m.group(1))

    m = re.search(r"SPLITTER\s*[:= -]*\s*([^;|\n\r]+)", description, re.I)
    if m:
        splitter_name = m.group(1).strip()

    return {
        'port_label': port_label,
        'pon_name': pon_name,
        'ote_label': ote_label,
        'splitter_name': splitter_name,
    }


def _get_syscfg():
    cfg = SystemConfig.query.first()
    if not cfg:
        cfg = SystemConfig()
        db.session.add(cfg)
        db.session.commit()
    return cfg


def geoapify_reverse_geocode(lat, lng):
    try:
        cfg = _get_syscfg()
        api_key = (getattr(cfg, 'geoapify_api_key', None) or os.environ.get('GEOAPIFY_API_KEY') or '').strip()
        if not api_key:
            return None
        params = urllib.parse.urlencode({
            'lat': f'{float(lat):.8f}',
            'lon': f'{float(lng):.8f}',
            'apiKey': api_key,
        })
        url = f'https://api.geoapify.com/v1/geocode/reverse?{params}'
        with urllib.request.urlopen(url, timeout=12) as resp:
            payload = json.loads(resp.read().decode('utf-8', errors='ignore'))
        feats = payload.get('features') or []
        if not feats:
            return None
        props = feats[0].get('properties') or {}
        return (props.get('formatted') or '').strip() or None
    except Exception:
        return None



def build_network_for_map(map_obj):
    records = Record.query.filter(Record.map == map_obj.name)
    if map_obj.company:
        records = records.filter(Record.company == map_obj.company)
    records = records.filter(Record.latitude.isnot(None), Record.longitude.isnot(None)).all()

    def dist(a, b):
        ax, ay = float(a.latitude or 0), float(a.longitude or 0)
        bx, by = float(b.latitude or 0), float(b.longitude or 0)
        return ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5

    def norm(v):
        return (v or '').strip().upper()

    updated = 0
    groups = {}
    for rec in records:
        pon = norm(getattr(rec, 'pon_name', None))
        if not pon:
            continue
        groups.setdefault(pon, []).append(rec)

    for pon, items in groups.items():
        splitters = [r for r in items if norm(r.type) == 'SPLITTER']
        devices = [r for r in items if norm(r.type or 'OTE') != 'SPLITTER']
        if not splitters or not devices:
            continue

        splitter = next((r for r in splitters if (r.device or '').strip()), splitters[0])

        # Regra correta:
        # - o splitter é sempre a raiz do PON
        # - o sinal sempre parte dele
        # - FROM/OUT são calculados pela árvore mais econômica (MST),
        #   orientada a partir do splitter
        nodes = [splitter] + devices

        # Prim MST
        connected = {splitter}
        parent = {}
        children = {n: [] for n in nodes}

        while len(connected) < len(nodes):
            best_u = None
            best_v = None
            best_d = None
            for u in list(connected):
                for v in nodes:
                    if v in connected:
                        continue
                    d = dist(u, v)
                    if best_d is None or d < best_d:
                        best_d = d
                        best_u = u
                        best_v = v
            if best_v is None:
                break
            connected.add(best_v)
            parent[best_v] = best_u
            children.setdefault(best_u, []).append(best_v)
            children.setdefault(best_v, [])

        # Ordena filhos de cada nó por proximidade para ficar consistente
        for u, childs in list(children.items()):
            childs.sort(key=lambda c: dist(u, c))

        # Grava FROM/OUT:
        # - splitter tem FROM vazio e OUT como lista das primeiras saídas
        # - cada dispositivo recebe FROM = pai
        # - OUT = filhos, quando houver; se não houver, vazio
        splitter_from = ''
        splitter_out = ', '.join([(c.device or '').strip() for c in children.get(splitter, []) if (c.device or '').strip()])
        if getattr(splitter, 'source_from', None) != (splitter_from or None):
            splitter.source_from = splitter_from or None
            updated += 1
        if getattr(splitter, 'source_out', None) != (splitter_out or None):
            splitter.source_out = splitter_out or None
            updated += 1

        for rec in devices:
            p = parent.get(rec)
            new_from = ((p.device or p.splitter_name or 'SPLITTER').strip() if p is not None else '')
            child_names = [(c.device or '').strip() for c in children.get(rec, []) if (c.device or '').strip()]
            # Se houver apenas um filho, OUT é esse próximo device.
            # Se houver bifurcação, lista todos.
            new_out = ', '.join(child_names) if child_names else ''

            if getattr(rec, 'source_from', None) != (new_from or None):
                rec.source_from = new_from or None
                updated += 1
            if getattr(rec, 'source_out', None) != (new_out or None):
                rec.source_out = new_out or None
                updated += 1

    if updated:
        db.session.commit()
    return updated



def import_kmz_for_map(company_map, file_storage):
    """Importa um arquivo KMZ e cria/atualiza Records com coordenadas
    para o mapa/projeto informado.

    Cada Placemark -> Point vira um dispositivo (Record) com latitude/longitude.
    O nome do Placemark é usado como nome do device.
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        return 0

    try:
        raw = file_storage.read()
        if not raw:
            return 0

        # KMZ é um ZIP com um ou mais arquivos .kml dentro
        with zipfile.ZipFile(BytesIO(raw)) as z:
            kml_name = None
            for name in z.namelist():
                if name.lower().endswith(".kml"):
                    kml_name = name
                    break
            if not kml_name:
                return 0
            kml_bytes = z.read(kml_name)

        root = ET.fromstring(kml_bytes)
    except Exception:
        # KMZ inválido
        return 0

    ns = {"k": "http://www.opengis.net/kml/2.2"}
    created_or_updated = 0

    from sqlalchemy import and_

    # Mapeia cada Placemark para uma seção (nome da pasta ou ExtendedData)
    placemark_sections = {}

    # 1) Folders -> seções
    for folder in root.findall(".//k:Folder", ns):
        fname_el = folder.find("k:name", ns)
        sec_name = (fname_el.text or "").strip() if fname_el is not None else None
        if not sec_name:
            continue
        for pm in folder.findall(".//k:Placemark", ns):
            placemark_sections[id(pm)] = sec_name

    # 2) percorre todos os Placemarks com Point/coordinates
    for pm in root.findall(".//k:Placemark", ns):
        # seção padrão herdada da pasta (se houver)
        section_name = placemark_sections.get(id(pm))

        # tenta sobrescrever pela ExtendedData (campo section/secao/seção/setor/sector)
        # tenta sobrescrever pela ExtendedData (seção, nome do device, observações)
        ext = pm.find("k:ExtendedData", ns)
        extra_name = None
        extra_info = None
        if ext is not None:
            for data_el in ext.findall("k:Data", ns):
                key = (data_el.get("name") or "").lower()
                val_el = data_el.find("k:value", ns)
                val_text = (val_el.text or "").strip() if val_el is not None and val_el.text else ""
                if not val_text:
                    continue
                # seção
                if key in ("section", "secao", "seção", "setor", "sector"):
                    section_name = val_text
                    continue
                # possíveis nomes de campo para o device
                if key in ("device", "nome", "name", "cto", "caixa", "equip", "equipamento"):
                    extra_name = extra_name or val_text
                    continue
                # possíveis nomes de campo para observações
                if key in ("info", "obs", "observacao", "observação", "notes", "descricao", "descrição", "description"):
                    extra_info = extra_info or val_text
                    continue

        name_el = pm.find("k:name", ns)
        name = (name_el.text or "").strip() if name_el is not None else ""
        if extra_name:
            name = extra_name

        # descrição padrão do Placemark vira observação se nada vier no ExtendedData
        desc_el = pm.find("k:description", ns)
        description_text = (desc_el.text or "").strip() if desc_el is not None and desc_el.text else ""
        device_info_val = extra_info or description_text or None
        kmz_meta = _extract_kmz_meta(name, device_info_val)
        coord_el = pm.find(".//k:Point/k:coordinates", ns)
        if coord_el is None or not coord_el.text:
            continue

        coord_text = coord_el.text.strip().split()[0]
        parts = coord_text.split(",")
        if len(parts) < 2:
            continue

        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except ValueError:
            continue

        # procura Record existente para mesma empresa+device+projeto,
        # independente do mapa antigo. Assim, ao importar o KMZ em um
        # novo mapa, reaproveitamos os lançamentos já feitos (splices, testes, fotos),
        # apenas movendo o dispositivo para o mapa atual.
        filters = [
            Record.company == company_map.company,
            Record.device == name,
            Record.map == company_map.name,
        ]
        if company_map.project_id is not None:
            filters.append(Record.project_id == company_map.project_id)

        # Agora só reaproveitamos um Record se ele já for deste mesmo mapa.
        # Se existir apenas em outro mapa, vamos criar um novo registro,
        # para não "roubar" o dispositivo de outro mapa diferente.
        rec = Record.query.filter(and_(*filters)).order_by(Record.id.desc()).first()

        if rec is None:
            rec = Record(
                company=company_map.company,
                project_id=company_map.project_id,
                map=company_map.name,
                device=name,
                type='OTE',
                splices=0,
                splicer="",
                created_date=None,
                section=section_name,
                device_info=device_info_val,
                port_label=kmz_meta.get('port_label'),
                pon_name=kmz_meta.get('pon_name'),
                ote_label=kmz_meta.get('ote_label'),
                splitter_name=kmz_meta.get('splitter_name'),
            )
            db.session.add(rec)

        if not rec:
            rec = Record(
                map=company_map.name,
                company=company_map.company,
                project_id=company_map.project_id,
                device=name or f"DEVICE-{created_or_updated+1}",
                type='OTE',
                splices=0,
                splicer="",
                created_date=None,
                section=section_name,
                device_info=device_info_val,
                port_label=kmz_meta.get('port_label'),
                pon_name=kmz_meta.get('pon_name'),
                ote_label=kmz_meta.get('ote_label'),
                splitter_name=kmz_meta.get('splitter_name'),
            )
            db.session.add(rec)

        # Atualiza seção (se veio do KMZ); não sobrescreve se já houver uma definida manualmente
        if section_name and not getattr(rec, "section", None):
            rec.section = section_name

        # Atualiza coordenadas sempre que importar
        rec.latitude = lat
        rec.longitude = lon
        if not (rec.type or '').strip():
            rec.type = 'OTE'
        if kmz_meta.get('port_label') and not getattr(rec, 'port_label', None):
            rec.port_label = kmz_meta.get('port_label')
        if kmz_meta.get('pon_name') and not getattr(rec, 'pon_name', None):
            rec.pon_name = kmz_meta.get('pon_name')
        if kmz_meta.get('ote_label') and not getattr(rec, 'ote_label', None):
            rec.ote_label = kmz_meta.get('ote_label')
        if kmz_meta.get('splitter_name') and not getattr(rec, 'splitter_name', None):
            rec.splitter_name = kmz_meta.get('splitter_name')
        if not getattr(rec, 'geo_address', None):
            rec.geo_address = geoapify_reverse_geocode(lat, lon)
        created_or_updated += 1


    if created_or_updated:
        db.session.commit()

    return created_or_updated


# --------- App & DB setup ---------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")

@app.template_filter('from_json')
def from_json_filter(value):
    """Jinja2 filter: converte JSON string para objeto Python."""
    if not value:
        return []
    try:
        return json.loads(value)
    except Exception:
        return []
# Chave de sessão: usa FLASK_SECRET_KEY ou SECRET_KEY do Render. Antes, se só SECRET_KEY
# estivesse definida, esta linha sobrescrevia com "dev-key" (qualquer um poderia forjar login).
app.config["SECRET_KEY"] = (
    os.environ.get("FLASK_SECRET_KEY")
    or os.environ.get("SECRET_KEY")
    or "dev-key"
)
app.secret_key = app.config["SECRET_KEY"]
if app.config["SECRET_KEY"] in ("dev-key", "dev-secret-key-change-me"):
    print("AVISO DE SEGURANCA: defina SECRET_KEY no Render (Environment).")

# Cookies de sessão: bloqueiam envio de formulário a partir de outro site (proteção CSRF básica).
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
app.config["REMEMBER_COOKIE_HTTPONLY"] = True
if os.environ.get("RENDER"):
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["REMEMBER_COOKIE_SECURE"] = True

# Database configuration: prefer DATABASE_URL/RENDER_DATABASE_URL (e.g. Render PostgreSQL),
# fallback to local SQLite for development.
db_url = os.environ.get("DATABASE_URL") or os.environ.get("RENDER_DATABASE_URL") or "sqlite:///data.db"
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False


db = SQLAlchemy(app)
# --- Auto-migrate SQLite schemas on startup (Render/local) ---
try:
    from auto_migrate_all_dbs import main as _auto_migrate_all_dbs_main
    _auto_migrate_all_dbs_main()
except Exception as _e:
    # Log but do not crash the app; migrations are additive and idempotent.
    print('DB auto-migration failed:', _e)

login_manager = LoginManager(app)
login_manager.login_view = "login"

# --- Performance: ensure important DB indexes exist (idempotent) ---
from sqlalchemy import text as _sql_text

def ensure_db_indexes() -> None:
    """Create indexes used by filters (company/map/device, date, etc.)."""
    with app.app_context():
        try:
            db.session.execute(_sql_text(
                "CREATE INDEX IF NOT EXISTS idx_records_company_map_device ON record (company, map, device)"
            ))
            db.session.execute(_sql_text(
                "CREATE INDEX IF NOT EXISTS idx_records_company_date ON record (company, created_date)"
            ))
            db.session.execute(_sql_text(
                "CREATE INDEX IF NOT EXISTS idx_invoices_created_at ON invoice (created_at)"
            ))
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print('ensure_db_indexes skipped:', e)

ensure_db_indexes()


def ensure_photo_index() -> None:
    """v215 — índice das fotos por caixa. Só acelera a leitura; não muda nenhum dado."""
    with app.app_context():
        try:
            if db.engine.dialect.name == "postgresql":
                db.session.execute(_sql_text("SET LOCAL lock_timeout = '5s'"))
            db.session.execute(_sql_text("CREATE INDEX IF NOT EXISTS idx_record_photo_record ON record_photo (record_id)"))
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print('ensure_photo_index skipped:', e)

ensure_photo_index()


# --------- v215: arquivos fixos (js/css) com versão automática ---------
_static_ver = {}

def _static_hash(filename):
    """Assinatura do conteúdo: muda sozinha quando o arquivo muda, então o aparelho pode guardar a cópia."""
    try:
        full = os.path.join(app.static_folder, filename)
        mt = os.path.getmtime(full)
        if not os.path.isfile(full):
            return None
        if _static_ver.get(filename, (None,))[0] != mt:
            import hashlib as _hl
            with open(full, "rb") as fh:
                _static_ver[filename] = (mt, _hl.md5(fh.read()).hexdigest()[:10])
        return _static_ver[filename][1]
    except Exception:
        return None


@app.url_defaults
def _static_com_versao(endpoint, values):
    fn = values.get("filename") or ""
    if endpoint == "static" and "h" not in values and fn.endswith((".js", ".css", ".png")) and not fn.startswith("uploads/"):
        h = _static_hash(fn)
        if h:
            values["h"] = h


@app.after_request
def _compacta(response):
    """Envia texto (telas, js, css, json) compactado: bem menos dados no celular."""
    try:
        if (response.status_code != 200 or response.headers.get("Content-Encoding") or request.method == "HEAD"
                or "gzip" not in request.headers.get("Accept-Encoding", "") or request.headers.get("Range")):
            return response
        ct = (response.content_type or "").split(";")[0]
        if not (ct in ("text/html", "text/css", "text/javascript", "application/javascript", "application/json")):
            return response
        if response.is_streamed and request.endpoint not in ("static", "pwa_service_worker"):
            return response
        response.direct_passthrough = False
        raw = response.get_data()
        if len(raw) < 1400:
            return response
        import gzip as _gz
        response.set_data(_gz.compress(raw, 5))
        response.headers["Content-Encoding"] = "gzip"
        response.vary.add("Accept-Encoding")
        et, _w = response.get_etag()
        if et:
            response.set_etag(et, weak=True)
    except Exception as e:
        print("compacta:", e)
    return response

# --------- R2 (S3-compatible) storage helpers ---------
_r2_client = None

def r2_bucket_name() -> str:
    """Bucket name for Cloudflare R2.

    The Render dashboard screenshots show env var name `R2_BUCKET_NAME`, while older versions used `R2_BUCKET`.
    We support both.
    """
    return (os.environ.get("R2_BUCKET_NAME") or os.environ.get("R2_BUCKET") or "").strip()

def r2_enabled() -> bool:
    return bool(
        os.environ.get("R2_ACCESS_KEY_ID")
        and os.environ.get("R2_SECRET_ACCESS_KEY")
        and os.environ.get("R2_ENDPOINT")
        and r2_bucket_name()
    )

def r2_client():
    global _r2_client
    if _r2_client is not None:
        return _r2_client
    if not r2_enabled():
        return None
    _r2_client = boto3.client(
        "s3",
        endpoint_url=os.environ.get("R2_ENDPOINT"),
        aws_access_key_id=os.environ.get("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY"),
        region_name=os.environ.get("R2_REGION", "auto"),
        config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    return _r2_client

def r2_bucket() -> str:
    # Backwards compatible wrapper
    return r2_bucket_name()

def r2_put_bytes(key: str, data: bytes, content_type: str | None = None) -> dict:
    c = r2_client()
    if c is None:
        raise RuntimeError("R2 is not enabled")
    extra = {}
    if content_type:
        extra["ContentType"] = content_type
    resp = c.put_object(Bucket=r2_bucket(), Key=key, Body=data, **extra)
    return resp or {}

def r2_get_bytes(key: str) -> bytes:
    c = r2_client()
    if c is None:
        raise RuntimeError("R2 is not enabled")
    obj = c.get_object(Bucket=r2_bucket(), Key=key)
    body = obj.get("Body")
    if body is None:
        return b""
    if hasattr(body, "read"):
        return body.read()
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    return str(body).encode("utf-8", errors="ignore")

def r2_key_for_record_photo(record_id: int, filename: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (filename or "photo"))
    return f"records/{record_id}/{uuid.uuid4().hex}_{safe}"


def optimize_upload_bytes(file_bytes: bytes, original_content_type: str) -> tuple[bytes, str]:
    """Reduce payload size for uploads.

    - If image: auto-rotate (EXIF), downscale, and re-encode to JPEG.
    - Otherwise: return as-is.
    """
    try:
        img = Image.open(io.BytesIO(file_bytes))
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")

        max_size = int(os.environ.get("UPLOAD_IMAGE_MAX_SIDE", "1600"))
        img.thumbnail((max_size, max_size))

        out = io.BytesIO()
        quality = int(os.environ.get("UPLOAD_IMAGE_JPEG_QUALITY", "75"))
        img.save(out, format="JPEG", quality=quality, optimize=True, progressive=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return file_bytes, (original_content_type or "application/octet-stream")


def enqueue_r2_upload(photo_id: int, key: str, data: bytes, content_type: str, thumb_key=None, thumb_bytes=None, thumb_content_type=None):
    """Upload to R2 in a background thread (NOLOSS).

    IMPORTANT:
    - On the create-photo request we may enqueue before the DB transaction commits.
      On Render/Gunicorn, the background thread uses a new DB connection, so it may not
      see the photo row immediately.
    - We retry a few times to wait for commit, then upload and update r2_key.
    - We ALWAYS log errors to Render logs (stdout) to avoid silent failures.
    """
    if not r2_enabled():
        print("[R2] Disabled (missing env vars). Skipping upload.")
        return

    def _worker():
        try:
            with app.app_context():
                # Wait a bit for the photo row to become visible (transaction commit)
                p = None
                for _ in range(int(os.environ.get("R2_DB_RETRY_ATTEMPTS", "40"))):
                    p = RecordPhoto.query.get(photo_id)
                    if p is not None:
                        break
                    time.sleep(float(os.environ.get("R2_DB_RETRY_SLEEP", "0.25")))
                if not p:
                    print(f"[R2] Photo id={photo_id} not found after retries. Skipping.")
                    return
                if p.r2_key:
                    return

                # Upload bytes to R2 (original + thumbnail)
                r2_put_bytes(key, data, content_type=content_type)

                if thumb_key and thumb_bytes:
                    # thumbnail always jpeg by default
                    r2_put_bytes(thumb_key, thumb_bytes, content_type=(thumb_content_type or "image/jpeg"))
                    p.r2_thumb_key = thumb_key

                # Mark uploaded
                p.r2_key = key
                if os.environ.get("CLEAR_DB_AFTER_R2", "0") == "1":
                    p.data = b""
                    try:
                        p.thumb_data = None
                    except Exception:
                        pass
                db.session.commit()
                if thumb_key and thumb_bytes:
                    print(f"[R2] Uploaded photo id={photo_id} -> key={key} (thumb={thumb_key})")
                else:
                    print(f"[R2] Uploaded photo id={photo_id} -> key={key}")
        except Exception as e:
            print(f"[R2] Upload failed for photo id={photo_id} key={key}: {e}")
            traceback.print_exc()
            try:
                with app.app_context():
                    db.session.rollback()
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


# --------- Models ---------
# v207 — senhas criptografadas. PBKDF2 (~103 caracteres) cabe na coluna password VARCHAR(120).
_PW_METHOD = "pbkdf2:sha256:600000"

def _pw_is_hash(value) -> bool:
    return bool(re.match(r"^pbkdf2:sha256:\d+\$[^$]+\$[0-9a-f]{64}$", value or ""))


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(120), nullable=False)  # v207: sempre criptografada (set_password)
    is_admin = db.Column(db.Boolean, default=False)
    is_master_owner = db.Column(db.Boolean, default=False, nullable=False)  # dono master: vê preços reais
    splicer_name = db.Column(db.String(120), nullable=True)  # nome que aparece como Splicer nos lançamentos
    is_company_owner = db.Column(db.Boolean, default=False, nullable=False)  # dono de empresa: vê registros da própria empresa
    company_name = db.Column(db.String(120), nullable=True)  # nome da empresa a que o usuário pertence
    # Permissões granulares
    is_active = db.Column(db.Boolean, default=True, nullable=False)  # se False, login bloqueado
    can_access_expenses = db.Column(db.Boolean, default=False, nullable=False)  # pode acessar módulo de despesas
    can_view_values = db.Column(db.Boolean, default=True, nullable=False)  # pode ver valores financeiros nos lançamentos
    # Montador: só lança caixas montadas e vê o próprio histórico (v122)
    is_montador = db.Column(db.Boolean, default=False, nullable=True)
    is_construcao = db.Column(db.Boolean, default=False, nullable=True)  # v162 — equipe de construção (marca cabo passado)
    last_login = db.Column(db.DateTime, nullable=True)  # v173 — último acesso
    # v133: splicer com acesso de VISUALIZAÇÃO à Montagem (modo montagem no mapa + rota por proximidade)
    can_montagem = db.Column(db.Boolean, default=False, nullable=True)

    # Mapas interativos aos quais o usuário (splicer) tem acesso explícito.
    maps_with_access = db.relationship(
        "CompanyMap",
        secondary="map_splicer_access",
        back_populates="allowed_splicers",
        lazy="select",
    )

    def set_password(self, raw: str) -> None:
        self.password = generate_password_hash(raw, method=_PW_METHOD)

    def check_password(self, raw: str) -> bool:
        return _pw_is_hash(self.password) and check_password_hash(self.password, raw or "")


class CompanyConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    included_splices = db.Column(db.Integer, default=1, nullable=False)  # fusões inclusas por lançamento
    invoice_address = db.Column(db.Text, nullable=True)  # nome + endereço p/ usar na invoice


class Project(db.Model):
    """Projeto dentro de uma empresa, com regras e valores próprios."""
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    # Se None, usa o valor da empresa (CompanyConfig.included_splices)
    included_splices = db.Column(db.Integer, nullable=True)
    # Prazo de pagamento em dias após a criação do payroll
    payment_days = db.Column(db.Integer, nullable=True, default=30)
    # Valor pago ao montador por caixa montada neste projeto (v122). None = projeto sem montagem.
    montador_box_price_usd = db.Column(db.Float, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('company', 'name', name='uq_project_company_name'),
    )


class SystemConfig(db.Model):
    """Configurações gerais do sistema (dados da sua empresa para sair na invoice)."""
    id = db.Column(db.Integer, primary_key=True)
    my_company_name = db.Column(db.String(200), nullable=True)
    my_company_address = db.Column(db.Text, nullable=True)
    my_company_tax_id = db.Column(db.String(120), nullable=True)
    my_company_email = db.Column(db.String(120), nullable=True)
    my_company_phone = db.Column(db.String(60), nullable=True)
    geoapify_api_key = db.Column(db.String(255), nullable=True)
    board_header = db.Column(db.String(120), nullable=True)


class Invoice(db.Model):
    """Invoices geradas para controle contábil."""
    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(50), nullable=False, unique=True)
    company = db.Column(db.String(120), nullable=False)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    total_usd = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="pending")  # pending / paid
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    pdf_filename = db.Column(db.String(255), nullable=True)
    pdf_content_type = db.Column(db.String(100), nullable=True)
    pdf_data = db.Column(db.LargeBinary, nullable=True)

    created_by_user = db.relationship('User', foreign_keys=[created_by], backref=db.backref('invoices_created', lazy=True))

class DeviceType(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    value_usd = db.Column(db.Float, default=0.0, nullable=False)
    owner_value_usd = db.Column(db.Float, nullable=True)  # preço real do owner
    owner_value_meio_usd = db.Column(db.Float, nullable=True)
    owner_value_ponta_usd = db.Column(db.Float, nullable=True)
    # Valores específicos para MEIO/PONTA (quando mid_end_enabled no mapa).
    # Se NULL, cai no value_usd padrão.
    value_meio_usd = db.Column(db.Float, nullable=True)
    value_ponta_usd = db.Column(db.Float, nullable=True)
    # Ribbon: quando True, o lancamento usa fitas (ribbon_count) em vez de fusoes.
    is_ribbon = db.Column(db.Boolean, default=False, nullable=False)
    ribbon_price_usd = db.Column(db.Float, nullable=True)  # valor fixo por fita
    # Codigos de cobranca do dispositivo
    # billing_code       = codigo padrao (quando nao ha MEIO/PONTA ou sem distincao)
    # billing_code_meio  = codigo especifico quando lancamento for MEIO
    # billing_code_ponta = codigo especifico quando lancamento for PONTA
    billing_code       = db.Column(db.String(30), nullable=True)
    billing_code_meio  = db.Column(db.String(30), nullable=True)
    billing_code_ponta = db.Column(db.String(30), nullable=True)
    company = db.Column(db.String(120), nullable=True)  # se None = valor padrao
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('device_types', lazy=True))

class SpliceTier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    min_splices = db.Column(db.Integer, nullable=False)
    max_splices = db.Column(db.Integer, nullable=True)
    price_per_splice_usd = db.Column(db.Float, default=0.0, nullable=False)
    owner_price_per_splice_usd = db.Column(db.Float, nullable=True)  # preço real do owner
    # Codigo de cobranca (opcional): codigo unico por faixa de fusoes (ex: FS01)
    code_splice = db.Column(db.String(30), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('splice_tiers', lazy=True))


class HourlyRate(db.Model):
    """Valor por hora configurado por projeto/empresa para lancamentos de horas."""
    id = db.Column(db.Integer, primary_key=True)
    rate_usd = db.Column(db.Float, default=0.0, nullable=False)
    billing_code = db.Column(db.String(30), nullable=True)
    description = db.Column(db.String(120), nullable=True)  # ex: "Reparo / Conserto"
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('hourly_rates', lazy=True))


class HourRecord(db.Model):
    """Lancamento de horas trabalhadas (conserto, reparo, etc.)."""
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('hour_records', lazy=True))
    splicer = db.Column(db.String(120), nullable=True)
    created_date = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    hours = db.Column(db.Float, nullable=False, default=0.0)
    description = db.Column(db.String(255), nullable=True)
    rate_usd = db.Column(db.Float, default=0.0)
    total_usd = db.Column(db.Float, default=0.0)
    billing_code = db.Column(db.String(30), nullable=True)
    map_name = db.Column(db.String(200), nullable=True)



class ServiceCode(db.Model):
    """Cadastro de códigos de serviço (SHH01, SHS02, OHE15, etc.)."""
    __tablename__ = "service_code"
    id            = db.Column(db.Integer, primary_key=True)
    code          = db.Column(db.String(30), nullable=False)        # ex: SHH01
    description   = db.Column(db.String(255), nullable=False)       # ex: Splicer per hour
    unit_price    = db.Column(db.Float, default=0.0, nullable=False) # preço ADM
    owner_price   = db.Column(db.Float, nullable=True)              # preço owner (só master vê)
    by_quantity   = db.Column(db.Boolean, default=True, nullable=False) # True=qty×price, False=fixo
    company       = db.Column(db.String(120), nullable=True)
    project_id    = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True, index=True)
    project       = db.relationship("Project", backref=db.backref("service_codes", lazy=True))


class ServiceEntry(db.Model):
    """Lançamento de um código de serviço (por dia)."""
    __tablename__ = "service_entry"
    id            = db.Column(db.Integer, primary_key=True)
    company       = db.Column(db.String(120), nullable=True)
    project_id    = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True, index=True)
    project       = db.relationship("Project", backref=db.backref("service_entries", lazy=True))
    map_name      = db.Column(db.String(200), nullable=True)
    splicer       = db.Column(db.String(120), nullable=True)
    entry_date    = db.Column(db.DateTime, nullable=True)           # data do serviço
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    service_code_id = db.Column(db.Integer, db.ForeignKey("service_code.id"), nullable=True)
    service_code  = db.relationship("ServiceCode")
    code          = db.Column(db.String(30), nullable=True)         # cópia do código
    description   = db.Column(db.String(255), nullable=True)        # cópia da descrição
    quantity      = db.Column(db.Float, default=1.0, nullable=False)
    unit_price    = db.Column(db.Float, default=0.0, nullable=False)
    total_usd     = db.Column(db.Float, default=0.0, nullable=False)
    notes         = db.Column(db.String(255), nullable=True)        # observação opcional

# Associação entre mapas interativos e splicers que podem acessá-los.
map_splicer_access = db.Table(
    "map_splicer_access",
    db.Column("map_id", db.Integer, db.ForeignKey("company_map.id"), primary_key=True),
    db.Column("user_id", db.Integer, db.ForeignKey("user.id"), primary_key=True),
)
class CompanyMap(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('maps', lazy=True))

    # Opcional (por mapa): habilita seleção MEIO/PONTA no lançamento.
    # Só aparece no Entry se mid_end_enabled=1.
    mid_end_enabled = db.Column(db.Boolean, nullable=False, default=False)
    included_splices_meio = db.Column(db.Integer, nullable=True)   # inclusas quando MEIO
    included_splices_ponta = db.Column(db.Integer, nullable=True)  # inclusas quando PONTA

    # Cores personalizadas por seção (JSON: { "SEC A": "#ff0000", ... })
    section_colors_json = db.Column(db.Text, nullable=True)

    # Permite criação automática de dispositivos via foto (Foto Auto)
    photo_create_enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Mapa ativo = aparece na lista principal; inativo = colapsado
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Splicers com permissão explícita para acessar esse mapa no módulo interativo.
    allowed_splicers = db.relationship(
        "User",
        secondary=map_splicer_access,
        back_populates="maps_with_access",
        lazy="select",
    )


class Record(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    map = db.Column(db.String(200))
    type = db.Column(db.String(120))
    splices = db.Column(db.Integer)
    device = db.Column(db.String(120))
    splicer = db.Column(db.String(120))
    created_date = db.Column(db.DateTime, nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('records', lazy=True))

    # Coordenadas (opcional): para mapa interativo
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)

    # Informações adicionais do dispositivo (fibra usada, porta, etc.)
    device_info = db.Column(db.String(255), nullable=True)
    ft_in = db.Column(db.String(120), nullable=True)
    ft_out = db.Column(db.String(120), nullable=True)
    can_cable_count = db.Column(db.Integer, nullable=True)
    can_cables_json = db.Column(db.Text, nullable=True)

    # Snapshot (opcional): se o mapa estiver configurado com MEIO/PONTA,
    # salvamos o tipo escolhido e quantas fusões inclusas foram aplicadas.
    map_role = db.Column(db.String(10), nullable=True)  # 'MEIO' / 'PONTA'
    included_splices_applied = db.Column(db.Integer, nullable=True)

    # Seção lógica do mapa (grupo alimentado por um splitter/ramal específico)
    section = db.Column(db.String(120), nullable=True)
    geo_address = db.Column(db.String(255), nullable=True)
    pon_name = db.Column(db.String(120), nullable=True)
    splitter_name = db.Column(db.String(120), nullable=True)
    source_from = db.Column(db.String(120), nullable=True)
    source_out = db.Column(db.String(120), nullable=True)
    ote_label = db.Column(db.String(120), nullable=True)
    port_label = db.Column(db.String(120), nullable=True)

    # Subida (placed): marcado quando o dispositivo físico foi instalado no campo
    is_placed = db.Column(db.Boolean, default=False)
    placed_by = db.Column(db.String(120), nullable=True)   # nome de quem subiu
    placed_at = db.Column(db.DateTime, nullable=True)       # quando foi subido

    price_splices_usd = db.Column(db.Float, default=0.0)
    price_device_usd = db.Column(db.Float, default=0.0)
    total_usd = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Ribbon: quando o dispositivo e do tipo ribbon, armazena a qtd de fitas
    ribbon_count = db.Column(db.Integer, nullable=True)
    # Ativo/Inativo: False = dispositivo desativado (pin vermelho no mapa)
    # NULL ou True = ativo (comportamento padrao)
    is_active = db.Column(db.Boolean, nullable=True, default=None)
    # Codigos de cobranca calculados automaticamente no lancamento
    # Armazenados como JSON: ["FS01", "FS15"] etc.
    billing_codes_json = db.Column(db.Text, nullable=True)

    # Testes (níveis por fusão, armazenados como CSV) e flag de concluído
    test_levels = db.Column(db.Text, nullable=True)
    test_done = db.Column(db.Boolean, default=False)
    test_date = db.Column(db.DateTime, nullable=True)
    # v144 — teste extra em 1577 nm (fica separado do teste 1310; nunca apaga o 1310)
    test1577_levels = db.Column(db.Text, nullable=True)
    test1577_date = db.Column(db.DateTime, nullable=True)

    # v123 — Modelo da caixa e montagem (caixa deixada pronta com o splitter pelo montador)
    box_model = db.Column(db.String(120), nullable=True)
    mont_done_at = db.Column(db.DateTime, nullable=True)     # quando o montador deixou pronta
    mont_done_by = db.Column(db.String(120), nullable=True)  # nome do montador
    mont_list_id = db.Column(db.Integer, nullable=True)      # lista de montagem em que foi confirmada
    # v138 — caixa já feita por outra empresa (nós não vamos fazer) → pin amarelo
    other_company = db.Column(db.Boolean, nullable=True, default=None)
    # v139 — montador avisa que falta splitter na caixa pedida
    missing_splitter = db.Column(db.String(200), nullable=True)
    missing_at = db.Column(db.DateTime, nullable=True)
    missing_by = db.Column(db.String(120), nullable=True)


class RecordPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer, db.ForeignKey('record.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(100))
    data = deferred(db.Column(db.LargeBinary, nullable=False))  # may be empty bytes when stored in R2
    r2_key = db.Column(db.String(512))
    r2_thumb_key = db.Column(db.String(512))
    size_bytes = db.Column(db.Integer)
    thumb_data = deferred(db.Column(db.LargeBinary))
    thumb_content_type = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_test = db.Column(db.Boolean, default=False)

    record = db.relationship('Record', backref=db.backref('photos', lazy=True))


class PhotoHash(db.Model):
    """v147 — assinatura (MD5) de cada foto salva, para ignorar foto repetida no Foto Auto.
    Tabela separada de propósito: não altera a tabela record_photo."""
    __tablename__ = "photo_hash"
    photo_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    raw_md5 = db.Column(db.String(32), index=True)   # arquivo como foi enviado
    opt_md5 = db.Column(db.String(32), index=True)   # arquivo como ficou salvo (otimizado)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class CamLink(db.Model):
    """v160 — link de câmera por usuário (celular tira foto com carimbo e manda para o dispositivo).
    Tabela nova e separada: não altera user/record."""
    __tablename__ = "cam_link"
    user_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    token = db.Column(db.String(64), unique=True, index=True, nullable=False)
    record_id = db.Column(db.Integer, nullable=True)   # dispositivo escolhido no iPad/computador
    set_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ConsAccess(db.Model):
    """v163 — o que o usuário da Construção pode ver: uma empresa inteira (map_id vazio) ou mapas escolhidos."""
    __tablename__ = "cons_access"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True, nullable=False)
    company = db.Column(db.String(120), nullable=True)
    map_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class CableSegment(db.Model):
    """v162 — trecho de cabo no mapa (rua entre duas caixas). status: pending (vermelho) / done (verde).
    Tabela nova: não altera record/user."""
    __tablename__ = "cable_segment"
    id = db.Column(db.Integer, primary_key=True)
    map_id = db.Column(db.Integer, index=True, nullable=False)
    a_record_id = db.Column(db.Integer, nullable=True)
    b_record_id = db.Column(db.Integer, nullable=True)
    cable_name = db.Column(db.String(120), nullable=True)
    coords = db.Column(db.Text, nullable=False)        # JSON [[lat,lng],...]
    length_m = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(20), default="pending", nullable=False)
    updated_by = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    created_by = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AuditLog(db.Model):
    """v173 — histórico de acesso e ações (só admin vê). Tabela nova, não altera nada existente."""
    __tablename__ = "audit_log"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True, nullable=True)
    username = db.Column(db.String(120), nullable=True)
    action = db.Column(db.String(60), index=True, nullable=True)   # rótulo curto (ex.: "Entrou", "Lançou caixa")
    detail = db.Column(db.String(300), nullable=True)              # alvo (mapa/registro)
    ip = db.Column(db.String(60), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class FiberFlag(db.Model):
    """v168 — caixa feita com fibra errada (só admin vê). Tabela nova: não altera record."""
    __tablename__ = "fiber_flag"
    id = db.Column(db.Integer, primary_key=True)
    map_id = db.Column(db.Integer, index=True, nullable=False)
    record_id = db.Column(db.Integer, index=True, nullable=False)
    note = db.Column(db.String(400), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(120), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    resolved_by = db.Column(db.String(120), nullable=True)


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("expenses", lazy=True))
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(120), nullable=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    date = db.Column(db.Date, nullable=False, default=date.today)

    paid = db.Column(db.Boolean, nullable=False, default=False)
    paid_at = db.Column(db.DateTime, nullable=True)
    paid_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)


    paid_by_user = db.relationship("User", foreign_keys=[paid_by], backref=db.backref("expenses_paid", lazy=True))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)




class Payroll(db.Model):
    """Folha de pagamento gerada pelo admin para um splicer em um período."""
    id = db.Column(db.Integer, primary_key=True)
    # Splicer que vai receber
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("payrolls", lazy=True))
    # Período coberto
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    # Projeto (opcional — pode ser global ou por projeto)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True)
    project = db.relationship("Project", backref=db.backref("payrolls", lazy=True))
    company = db.Column(db.String(120), nullable=True)
    # Totais calculados no momento da geração
    total_records = db.Column(db.Integer, default=0)
    total_splices = db.Column(db.Integer, default=0)
    total_amount_usd = db.Column(db.Float, default=0.0)
    # Prazo de pagamento em dias (copiado do projeto no momento da criação)
    payment_days = db.Column(db.Integer, default=30)
    # Data limite para pagamento
    due_date = db.Column(db.Date, nullable=True)
    # Status
    status = db.Column(db.String(20), default="pending")  # pending | paid | cancelled
    paid_at = db.Column(db.DateTime, nullable=True)
    paid_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    paid_by_user = db.relationship("User", foreign_keys=[paid_by], backref=db.backref("payrolls_paid", lazy=True))
    # Quem criou
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_by_user = db.relationship("User", foreign_keys=[created_by], backref=db.backref("payrolls_created", lazy=True))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.Column(db.Text, nullable=True)
    # Custo real pago ao splicer (calculado com a modalidade dele)
    splicer_cost_usd = db.Column(db.Float, nullable=True)
    # Modalidade de pagamento usada no fechamento
    pricing_id = db.Column(db.Integer, db.ForeignKey("splicer_pricing.id"), nullable=True)
    pricing = db.relationship("SplicerPricing", foreign_keys=[pricing_id])
    plan_name = db.Column(db.String(120), nullable=True)  # snapshot do label da tabela

class SplicerPricing(db.Model):
    """Tabela de preços compartilhada por um ou mais splicers dentro de um projeto.

    Vários splicers podem ser atribuídos à mesma tabela via SplicerPricingAssignment.
    Cada splicer só pode ter uma tabela por projeto (enforced no assignment).
    """
    __tablename__ = "splicer_pricing"
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)
    project = db.relationship("Project", backref=db.backref("splicer_pricings", lazy=True))
    # Nome/rótulo da tabela (ex: "Padrão", "Sênior", "João Silva")
    label = db.Column(db.String(120), nullable=False)
    # Fusões inclusas por lançamento (sem cobrança)
    included_splices = db.Column(db.Integer, nullable=False, default=0)
    # Preços por dispositivo: {"OTE": 5.00, "CAN": 8.00, ...}
    device_prices_json = db.Column(db.Text, nullable=True)
    # Faixas de fusão: [{"min": 1, "max": null, "price": 2.50}, ...]
    tiers_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Splicers atribuídos a esta tabela
    assignments = db.relationship("SplicerPricingAssignment", backref="pricing", lazy=True,
                                  cascade="all, delete-orphan")

    def get_tiers(self):
        try:
            return json.loads(self.tiers_json or "[]") or []
        except Exception:
            return []

    def get_device_prices(self) -> dict:
        try:
            return json.loads(self.device_prices_json or "{}") or {}
        except Exception:
            return {}

    def device_price_for(self, device_name: str) -> float:
        if not device_name:
            return 0.0
        prices = self.get_device_prices()
        key = device_name.strip().upper()
        for k, v in prices.items():
            if k.strip().upper() == key:
                return float(v or 0)
        return 0.0

    def price_for_splices(self, total_splices: int) -> float:
        included = int(self.included_splices or 0)
        charge = max(int(total_splices or 0) - included, 0)
        if charge == 0:
            return 0.0
        tiers = self.get_tiers()
        price_per = 0.0
        for t in sorted(tiers, key=lambda x: x.get("min", 0)):
            t_min = int(t.get("min", 0))
            t_max = t.get("max")
            if total_splices >= t_min and (t_max is None or total_splices <= int(t_max)):
                price_per = float(t.get("price", 0))
                break
        return charge * price_per

    def total_for_record(self, splices: int, device_name: str = "") -> float:
        return self.price_for_splices(splices) + self.device_price_for(device_name or "")


class SplicerPricingAssignment(db.Model):
    """Associa um splicer a uma tabela de preços dentro de um projeto.
    Um splicer só pode estar em UMA tabela por projeto.
    """
    __tablename__ = "splicer_pricing_assignment"
    id = db.Column(db.Integer, primary_key=True)
    pricing_id = db.Column(db.Integer, db.ForeignKey("splicer_pricing.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    user = db.relationship("User", backref=db.backref("pricing_assignments", lazy=True))
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)

    __table_args__ = (
        db.UniqueConstraint("user_id", "project_id", name="uq_spa_user_project"),
    )

class MontagemEntry(db.Model):
    """Lançamento diário de caixas montadas por um Montador (v122).

    O valor por caixa é copiado do projeto no momento do lançamento
    (unit_price_usd), então mudar o preço do projeto depois NÃO altera
    lançamentos antigos. Nome do montador, projeto e empresa também ficam
    guardados, para o histórico nunca se perder.
    user_id / project_id são inteiros simples (sem chave estrangeira no banco)
    para que excluir um projeto/empresa não apague nem trave estes registros.
    """
    __tablename__ = "montagem_entry"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    montador_name = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True, index=True)
    project_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    work_date = db.Column(db.Date, nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price_usd = db.Column(db.Float, nullable=False, default=0.0)
    total_usd = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.Integer, nullable=True)


class MontagemList(db.Model):
    """Lista de caixas para o montador (v123).

    Gerada no mapa (caixas selecionadas ainda não montadas), impressa em PDF,
    ticada à caneta e depois lida por foto com a IA. Na confirmação as caixas
    ficam marcadas como montadas e é criado um MontagemEntry para o montador.
    Só usa inteiros simples (sem chave estrangeira) para nunca travar exclusões.
    """
    __tablename__ = "montagem_list"
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), nullable=True, index=True)
    map_id = db.Column(db.Integer, nullable=True, index=True)
    map_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True)
    montador_user_id = db.Column(db.Integer, nullable=True, index=True)
    montador_name = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="aberta")  # aberta | concluida | cancelada
    record_ids_json = db.Column(db.Text, nullable=True)   # ordem das linhas do PDF
    result_json = db.Column(db.Text, nullable=True)       # última leitura da IA
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, nullable=True)
    processed_at = db.Column(db.DateTime, nullable=True)
    entry_ids_json = db.Column(db.Text, nullable=True)    # lançamentos de montagem gerados

    def record_ids(self):
        try:
            return [int(x) for x in json.loads(self.record_ids_json or "[]")]
        except Exception:
            return []

    def entry_ids(self):
        try:
            return [int(x) for x in json.loads(self.entry_ids_json or "[]")]
        except Exception:
            return []


# --------- User loader ---------
@login_manager.user_loader
def load_user(user_id: str):
    try:
        return User.query.get(int(user_id))
    except Exception:
        return None

# Garante migração antes da primeira requisição (necessário no Render/Gunicorn)
_migration_done = False

@app.before_request
def run_migration_once():
    global _migration_done
    if _migration_done:
        return
    _migration_done = True
    try:
        from sqlalchemy import inspect as sa_inspect, text as sa_text
        insp = sa_inspect(db.engine)

        def _ensure(table, col, typ):
            try:
                existing = [c["name"] for c in insp.get_columns(table)]
                if col not in existing:
                    db.session.execute(sa_text(f'ALTER TABLE "{table}" ADD COLUMN {col} {typ}'))
                    db.session.commit()
            except Exception:
                db.session.rollback()

        _ensure("user", "is_active",           "BOOLEAN DEFAULT TRUE")
        _ensure("user", "can_access_expenses",  "BOOLEAN DEFAULT FALSE")
        _ensure("user", "can_view_values",      "BOOLEAN DEFAULT TRUE")
        _ensure("project", "payment_days",      "INTEGER DEFAULT 30")

        # Preenche valores padrão para registros existentes (Postgres)
        try:
            db.session.execute(sa_text('UPDATE "user" SET is_active = TRUE WHERE is_active IS NULL'))
            db.session.execute(sa_text('UPDATE "user" SET can_access_expenses = FALSE WHERE can_access_expenses IS NULL'))
            db.session.execute(sa_text('UPDATE "user" SET can_view_values = TRUE WHERE can_view_values IS NULL'))
            db.session.commit()
        except Exception:
            db.session.rollback()
    except Exception:
        pass

def ensure_db_schema():
    """Best-effort schema updates (no destructive changes)."""
    try:
        insp = inspect(db.engine)
        cols = {c["name"] for c in insp.get_columns("record_photo")}
    except Exception:
        cols = set()

    needed = {
        "r2_key": "VARCHAR(512)",
        "r2_thumb_key": "VARCHAR(512)",
        "size_bytes": "INTEGER",
    }

    dialect = getattr(db.engine.dialect, "name", "").lower()
    for col, coltype in needed.items():
        if col in cols:
            continue
        try:
            if dialect == "postgresql":
                db.session.execute(text(f'ALTER TABLE record_photo ADD COLUMN IF NOT EXISTS {col} {coltype}'))
            else:
                # SQLite: no IF NOT EXISTS on older versions; we already checked.
                db.session.execute(text(f'ALTER TABLE record_photo ADD COLUMN {col} {coltype}'))
            db.session.commit()
        except Exception:
            db.session.rollback()

# --------- DB init & migrations simples ---------
with app.app_context():
    db.create_all()
    ensure_db_schema()

    # ── Migração crítica das colunas novas do user ──
    # DEVE rodar ANTES de qualquer User.query para evitar
    # "column does not exist" no PostgreSQL (Render/Gunicorn)
    try:
        _insp = inspect(db.engine)
        _existing_user_cols = [c["name"] for c in _insp.get_columns("user")]

        def _ensure_user_col(col, typ, default_sql):
            if col not in _existing_user_cols:
                try:
                    db.session.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} {typ}'))
                    db.session.execute(text(f'UPDATE "user" SET {col} = {default_sql} WHERE {col} IS NULL'))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        _ensure_user_col("is_active",          "BOOLEAN", "TRUE")
        _ensure_user_col("can_access_expenses", "BOOLEAN", "FALSE")
        _ensure_user_col("can_view_values",     "BOOLEAN", "TRUE")
        _ensure_user_col("is_master_owner",     "BOOLEAN", "FALSE")
        _ensure_user_col("is_montador",         "BOOLEAN", "FALSE")  # v122
        _ensure_user_col("can_montagem",        "BOOLEAN", "FALSE")  # v133
        _ensure_user_col("is_construcao",       "BOOLEAN", "FALSE")  # v162
        _ensure_user_col("last_login",         "TIMESTAMP", "NULL")  # v173
    except Exception:
        pass

    # ── v122 Montador: só ADICIONA coluna no projeto (nunca apaga/altera dados) ──
    try:
        _insp_m = inspect(db.engine)
        _proj_cols = [c["name"] for c in _insp_m.get_columns("project")]
        if "montador_box_price_usd" not in _proj_cols:
            db.session.execute(text('ALTER TABLE "project" ADD COLUMN montador_box_price_usd DOUBLE PRECISION'))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # A tabela montagem_entry é criada pelo db.create_all() (só cria se não existir).

    # garante usuário padrão
    # v207: só em banco SEM nenhum administrador, e com senha própria (nunca mais admin/admin).
    if not User.query.filter_by(is_admin=True).first() and not User.query.filter_by(username="admin").first():
        _first_pw = (os.environ.get("ADMIN_PASSWORD") or "").strip()
        if not _first_pw:
            _first_pw = secrets.token_urlsafe(9)
            print(f"[v207] primeiro administrador criado: usuario admin, senha {_first_pw}", flush=True)
        _adm = User(username="admin", is_admin=True, splicer_name="ADMIN")
        _adm.set_password(_first_pw)
        db.session.add(_adm)
        db.session.commit()

    # v207 — criptografa as senhas que ainda estão em texto puro. Tudo ou nada; as senhas continuam as mesmas.
    try:
        _plain = [u for u in User.query.all() if not _pw_is_hash(u.password)]
        for _u in _plain:
            _raw = _u.password or ""
            _u.set_password(_raw)
            if not _u.check_password(_raw):
                raise RuntimeError(f"conferencia da senha falhou (usuario id {_u.id})")
        db.session.commit()
        if _plain:
            print(f"[v207] {len(_plain)} senhas criptografadas", flush=True)
    except Exception as _epw:
        db.session.rollback()
        print("[v207] ERRO ao criptografar senhas:", repr(_epw), flush=True)

    # v200 — correção pontual idempotente: 67P porta 3 = fibra 15 (tabela 07.07.09),
    # a flag tinha "certo 14" por erro de análise. Só age se achar o valor errado.
    try:
        for _ff in FiberFlag.query.all():
            if _ff.note and "67P 3" in _ff.note and "certo 14" in _ff.note:
                _ff.note = _ff.note.replace("certo 14", "certo 15")
        db.session.commit()
    except Exception:
        db.session.rollback()

    # v205 — correção pontual dos lançamentos de 21/12/2026 do FDH_06 (LUMUS):
    # eram 10 caixas e havia 11 lançamentos (4 em dobro, 3 caixas sem lançamento).
    # Roda UMA vez: só se os 11 lançamentos e as 37 fotos estiverem exatamente como conferidos.
    # Nenhuma foto é apagada; só o lançamento repetido 2812 é removido.
    try:
        _N5 = lambda *p: " / ".join(f"OLT07_{x}_SBNGFL" for x in p)
        _plan5 = {  # id: (nome antigo, nome do projeto, fotos, coordenada nova ou None)
            2804: ("SBNG_007_FDH_006 OLT08_88P_1S", _N5("88P_1S", "88P_2S"), [6270, 6271, 6272], None),
            2806: ("SBNG_007_FDH_006_OLT08_88P_3S", _N5("88P_3S", "88P_4S"), [6273, 6274, 6275], None),
            2807: ("OLT08_88P_6S", _N5("88P_5S", "88P_6S"), [6276, 6277, 6278, 6279], None),
            2805: ("OLT 88P 1S", _N5("89P_1S"), [6280, 6281, 6282, 6283], (27.513786, -81.488597)),
            2809: ("SBNG_007_FDH_006 OLT08_88P_2S", _N5("89P_2S", "89P_3S"), [6284, 6285, 6286, 6287], None),
            2811: ("SBNG_007_FDH_006 OLT08_88P_4S", _N5("89P_4S", "89P_5S"), [6288, 6289, 6290], None),
            2808: ("SBNG_007_FDH_006 OLT08_88P_6S", _N5("89P_6S"), [6291, 6292, 6293, 6294, 6295], (27.513815, -81.487705)),
            2813: ("SBNG_007_FDH_006 OLT08_88P_7S", _N5("89P_7S", "89P_8S"), [6296, 6297, 6298, 6299], None),
            2810: ("OLT 88P 2S", _N5("90P_1S", "90P_2S"), [6300, 6301, 6302, 6303], (27.512036, -81.487649)),
            2814: ("SBNG_007_FDH_006_OLT08_90P_4S", _N5("90P_4S"), [6304, 6305, 6306], None),
        }
        _dup5 = db.session.get(Record, 2812)
        if _dup5 is not None and _dup5.device == "OLT08_88P_7S" and _dup5.map == "SBNG_007_FDH_06":
            _ids5 = list(_plan5) + [2812]
            _recs5 = {r.id: r for r in Record.query.filter(Record.id.in_(_ids5)).all()}
            _phs5 = {p.id: p for p in RecordPhoto.query.filter(RecordPhoto.record_id.in_(_ids5)).all()}
            _want5 = {pid for v in _plan5.values() for pid in v[2]}
            _ok5 = (len(_recs5) == 11 and set(_phs5) == _want5
                    and all(r.project_id == 9 and r.map == "SBNG_007_FDH_06" and r.type == "OTE"
                            and not r.test_done and float(r.total_usd or 0) == 50.0 for r in _recs5.values())
                    and all(_recs5[i].device == v[0] for i, v in _plan5.items()))
            if not _ok5:
                print("[v205] FDH_06: dados diferentes do conferido, nada foi alterado", flush=True)
            else:
                for _rid5, (_old5, _new5, _pids5, _xy5) in _plan5.items():
                    _r5 = _recs5[_rid5]
                    _r5.device = _new5
                    if _xy5:
                        _r5.latitude, _r5.longitude = _xy5
                    for _pid5 in _pids5:
                        RecordPhoto.query.filter(RecordPhoto.id == _pid5).update(
                            {RecordPhoto.record_id: _rid5}, synchronize_session=False)
                    # subida: vale o que as fotos da própria caixa mostram
                    _pl5 = [_phs5[p] for p in _pids5 if (_phs5[p].filename or "").startswith("placed__")]
                    _r5.is_placed = bool(_pl5)
                    _r5.placed_by = "JOAO" if _pl5 else None
                    _r5.placed_at = min((p.created_at for p in _pl5 if p.created_at), default=None)
                db.session.flush()
                if RecordPhoto.query.filter(RecordPhoto.record_id == 2812).count() != 0:
                    raise RuntimeError("2812 ainda tem foto")
                Record.query.filter(Record.id == 2812).delete(synchronize_session=False)
                db.session.commit()
                print("[v205] FDH_06: 10 caixas corrigidas, 37 fotos realocadas, 2812 removido", flush=True)
    except Exception as _e5:
        db.session.rollback()
        print("[v205] FDH_06 correcao ERRO:", repr(_e5), flush=True)

    # v206 — pedido do Bruno (27/12/2026): apagar os 10 lançamentos do FDH_06 de 21/12 (serão relançados)
    # e o mapa FDH_06 repetido do projeto WIRED 3 (id 37). O mapa do LUMUS (id 38) fica.
    # Travado nos IDs e nomes exatos: nunca apaga lançamento novo.
    try:
        _del6 = {2804: "88P_1S 88P_2S", 2805: "89P_1S", 2806: "88P_3S 88P_4S", 2807: "88P_5S 88P_6S",
                 2808: "89P_6S", 2809: "89P_2S 89P_3S", 2810: "90P_1S 90P_2S", 2811: "89P_4S 89P_5S",
                 2813: "89P_7S 89P_8S", 2814: "90P_4S"}
        _del6 = {k: " / ".join(f"OLT07_{x}_SBNGFL" for x in v.split()) for k, v in _del6.items()}
        _rs6 = Record.query.filter(Record.id.in_(list(_del6))).all()
        if _rs6:
            _pids6 = [p for (p,) in db.session.query(RecordPhoto.id).filter(RecordPhoto.record_id.in_(list(_del6))).all()]
            if (len(_rs6) == 10 and set(_pids6) == set(range(6270, 6307))
                    and all(r.device == _del6[r.id] and r.map == "SBNG_007_FDH_06" and r.project_id == 9 for r in _rs6)):
                PhotoHash.query.filter(PhotoHash.photo_id.in_(_pids6)).delete(synchronize_session=False)
                RecordPhoto.query.filter(RecordPhoto.id.in_(_pids6)).delete(synchronize_session=False)
                Record.query.filter(Record.id.in_(list(_del6))).delete(synchronize_session=False)
                db.session.commit()
                print("[v206] FDH_06: 10 lancamentos e 37 fotos apagados", flush=True)
            else:
                print("[v206] FDH_06: dados diferentes do conferido, nada apagado", flush=True)
        _m37 = db.session.get(CompanyMap, 37)
        _m38 = db.session.get(CompanyMap, 38)
        if (_m37 is not None and _m37.name == "SBNG_007_FDH_06" and _m37.project_id == 6
                and _m38 is not None and _m38.name == "SBNG_007_FDH_06" and _m38.project_id == 9
                and Record.query.filter(Record.map == "SBNG_007_FDH_06", Record.project_id == 6).count() == 0):
            db.session.delete(_m37)
            db.session.commit()
            print("[v206] mapa FDH_06 repetido (id 37, WIRED 3) apagado", flush=True)
    except Exception as _e206:
        db.session.rollback()
        print("[v206] ERRO:", repr(_e206), flush=True)

    # migração simples de colunas (funciona tanto em SQLite quanto em Postgres)
    def ensure(table, col, typ):
        """Garante que uma coluna exista na tabela informada."""
        inspector = inspect(db.engine)
        existing = [c["name"] for c in inspector.get_columns(table)]
        if col not in existing:
            # Em Postgres, usar aspas duplas no nome da tabela evita problemas de case
            db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {col} {typ}'))
            db.session.commit()

    ensure("record", "company", "VARCHAR(120)")
    ensure("device_type", "company", "VARCHAR(120)")
    ensure("splice_tier", "company", "VARCHAR(120)")
    ensure("record", "project_id", "INTEGER")
    ensure("record", "map_role", "VARCHAR(10)")
    ensure("record", "included_splices_applied", "INTEGER")
    ensure("record", "test_levels", "TEXT")
    ensure("record", "test_done", "BOOLEAN")
    ensure("record", "test_date", "TIMESTAMP")
    ensure("record", "test1577_levels", "TEXT")
    ensure("record", "test1577_date", "TIMESTAMP")
    ensure("record", "latitude", "DOUBLE PRECISION")
    ensure("record", "longitude", "DOUBLE PRECISION")
    ensure("record", "device_info", "VARCHAR(255)")
    ensure("record", "ft_in", "VARCHAR(120)")
    ensure("record", "ft_out", "VARCHAR(120)")
    ensure("record", "can_cable_count", "INTEGER")
    ensure("record", "can_cables_json", "TEXT")
    ensure("record", "section", "VARCHAR(120)")
    ensure("record", "geo_address", "VARCHAR(255)")
    ensure("record", "pon_name", "VARCHAR(120)")
    ensure("record", "splitter_name", "VARCHAR(120)")
    ensure("record", "source_from", "VARCHAR(120)")
    ensure("record", "source_out", "VARCHAR(120)")
    ensure("record", "ote_label", "VARCHAR(120)")
    ensure("record", "port_label", "VARCHAR(120)")
    ensure("record", "is_placed", "BOOLEAN")
    ensure("record", "placed_by", "VARCHAR(120)")
    ensure("record", "placed_at", "TIMESTAMP")
    # v123 — modelo da caixa + montagem (só ADICIONA colunas)
    ensure("record", "box_model", "VARCHAR(120)")
    ensure("record", "mont_done_at", "TIMESTAMP")
    ensure("record", "mont_done_by", "VARCHAR(120)")
    ensure("record", "mont_list_id", "INTEGER")
    # v138 — feito por outra empresa (só ADICIONA coluna)
    ensure("record", "other_company", "BOOLEAN")
    # v139 — falta splitter (só ADICIONA colunas)
    ensure("record", "missing_splitter", "VARCHAR(200)")
    ensure("record", "missing_at", "TIMESTAMP")
    ensure("record", "missing_by", "VARCHAR(120)")
    ensure("device_type", "project_id", "INTEGER")
    ensure("device_type", "value_meio_usd", "DOUBLE PRECISION")
    ensure("device_type", "value_ponta_usd", "DOUBLE PRECISION")
    ensure("device_type", "is_ribbon", "BOOLEAN")
    ensure("device_type", "ribbon_price_usd", "DOUBLE PRECISION")
    ensure("record", "ribbon_count", "INTEGER")
    ensure("record", "is_active", "BOOLEAN")
    ensure("record", "billing_codes_json", "TEXT")
    ensure("device_type", "billing_code", "VARCHAR(30)")
    ensure("device_type", "billing_code_meio", "VARCHAR(30)")
    ensure("device_type", "billing_code_ponta", "VARCHAR(30)")
    ensure("splice_tier", "code_splice", "VARCHAR(30)")
    # HourlyRate e HourRecord sao criados pelo db.create_all() automaticamente
    # mas caso as tabelas ja existam precisamos garantir as colunas
    try:
        db.create_all()
    except Exception:
        pass
    ensure("hour_record", "map_name", "VARCHAR(200)")
    # Garante FALSE como padrão para is_ribbon em registros existentes (NULL -> FALSE)
    try:
        db.session.execute(text('UPDATE device_type SET is_ribbon = FALSE WHERE is_ribbon IS NULL'))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Recalcula precos de lancamentos ribbon com total zerado
    try:
        ribbon_types = DeviceType.query.filter(DeviceType.is_ribbon == True).all()
        ribbon_names = {dt.name.lower(): dt for dt in ribbon_types}
        if ribbon_names:
            broken = Record.query.filter(Record.total_usd == 0.0).all()
            changed = False
            for rec in broken:
                rtype = (rec.type or "").lower().strip()
                dt = ribbon_names.get(rtype)
                if not dt:
                    continue
                rcount = rec.ribbon_count or (int(rec.splices or 0) if (rec.splices or 0) > 0 else None)
                if rcount and dt.ribbon_price_usd:
                    price_fitas = float(rcount) * float(dt.ribbon_price_usd)
                    price_enc = float(dt.value_usd or 0.0)
                    rec.price_splices_usd = price_fitas
                    rec.price_device_usd = price_enc
                    rec.total_usd = price_fitas + price_enc
                    rec.ribbon_count = rcount
                    rec.splices = 0
                    changed = True
            if changed:
                db.session.commit()
    except Exception:
        db.session.rollback()
    ensure("splice_tier", "project_id", "INTEGER")
    ensure("company_map", "project_id", "INTEGER")
    ensure("company_map", "mid_end_enabled", "BOOLEAN")
    ensure("company_map", "included_splices_meio", "INTEGER")
    ensure("company_map", "included_splices_ponta", "INTEGER")
    ensure("company_map", "section_colors_json", "TEXT")
    ensure("company_map", "photo_create_enabled", "BOOLEAN")
    ensure("company_map", "is_active", "BOOLEAN DEFAULT TRUE")
    # Tabelas novas — criadas pelo db.create_all() mas ensure garante colunas extras
    try:
        db.session.execute(text('''
            CREATE TABLE IF NOT EXISTS service_code (
                id SERIAL PRIMARY KEY,
                code VARCHAR(30) NOT NULL,
                description VARCHAR(255) NOT NULL,
                unit_price FLOAT DEFAULT 0.0,
                owner_price FLOAT,
                by_quantity BOOLEAN DEFAULT TRUE,
                company VARCHAR(120),
                project_id INTEGER REFERENCES project(id)
            )
        '''))
        db.session.execute(text('''
            CREATE TABLE IF NOT EXISTS service_entry (
                id SERIAL PRIMARY KEY,
                company VARCHAR(120),
                project_id INTEGER REFERENCES project(id),
                map_name VARCHAR(200),
                splicer VARCHAR(120),
                entry_date TIMESTAMP,
                created_at TIMESTAMP DEFAULT NOW(),
                service_code_id INTEGER REFERENCES service_code(id),
                code VARCHAR(30),
                description VARCHAR(255),
                quantity FLOAT DEFAULT 1.0,
                unit_price FLOAT DEFAULT 0.0,
                total_usd FLOAT DEFAULT 0.0,
                notes VARCHAR(255)
            )
        '''))
        db.session.commit()
    except Exception:
        db.session.rollback()
    ensure("user", "is_master_owner", "BOOLEAN")
    ensure("splice_tier", "owner_price_per_splice_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_meio_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_ponta_usd", "DOUBLE PRECISION")
    ensure("record_photo", "thumb_data", "BYTEA")
    ensure("record_photo", "thumb_content_type", "VARCHAR(100)")
    ensure("record_photo", "is_test", "BOOLEAN")
    ensure("project", "company", "VARCHAR(120)")
    ensure("project", "name", "VARCHAR(200)")
    ensure("project", "included_splices", "INTEGER")
    ensure("company_config", "invoice_address", "TEXT")
    ensure("system_config", "geoapify_api_key", "VARCHAR(255)")
    ensure("system_config", "board_header", "VARCHAR(120)")
    ensure("user", "is_admin", "BOOLEAN")
    ensure("user", "splicer_name", "VARCHAR(120)")
    ensure("user", "is_company_owner", "BOOLEAN")
    ensure("user", "is_active", "BOOLEAN")
    ensure("user", "can_access_expenses", "BOOLEAN")
    ensure("user", "can_view_values", "BOOLEAN")
    ensure("project", "payment_days", "INTEGER")
    ensure("expense", "paid", "BOOLEAN")
    ensure("expense", "paid_at", "TIMESTAMP")
    ensure("expense", "paid_by", "INTEGER")
    ensure("invoice", "created_by", "INTEGER")
    ensure("invoice", "pdf_filename", "VARCHAR(255)")
    ensure("invoice", "pdf_content_type", "VARCHAR(100)")
    ensure("invoice", "pdf_data", "BYTEA" if 'postgres' in db.engine.name else "BLOB")

    # ── Tabelas de preços de splicers ──
    try:
        _insp2 = inspect(db.engine)
        _tables_now = _insp2.get_table_names()
        # Garante coluna pricing_id no payroll (troca de plan_id antigo)
        if "payroll" in _tables_now:
            _pr_cols = {c["name"] for c in _insp2.get_columns("payroll")}
            for _col, _typ in [
                ("splicer_cost_usd", "DOUBLE PRECISION"),
                ("pricing_id", "INTEGER"),
                ("plan_name", "VARCHAR(120)"),
            ]:
                if _col not in _pr_cols:
                    try:
                        db.session.execute(text(f'ALTER TABLE "payroll" ADD COLUMN {_col} {_typ}'))
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
    except Exception:
        pass

    # garante valor padrão para despesas antigas
    try:
        db.session.execute(text('UPDATE "expense" SET paid = 0 WHERE paid IS NULL'))
        db.session.commit()
    except Exception:
        pass

    # garante valores padrão para novas colunas de permissão de usuários
    try:
        db.session.execute(text('UPDATE "user" SET is_active = 1 WHERE is_active IS NULL'))
        db.session.execute(text('UPDATE "user" SET can_access_expenses = 0 WHERE can_access_expenses IS NULL'))
        db.session.execute(text('UPDATE "user" SET can_view_values = 1 WHERE can_view_values IS NULL'))
        db.session.commit()
    except Exception:
        pass

# --------- v209: visual novo / antigo (escolha por aparelho, em cookie) ---------
def _ui_novo() -> bool:
    return request.cookies.get("visual") == "novo"


@app.context_processor
def _inject_visual():
    return {"ui_novo": _ui_novo(), "ui_escolha": request.cookies.get("visual") or "novo",
            "foto_lado": int(os.environ.get("UPLOAD_IMAGE_MAX_SIDE", "1600")),
            "ui_tema": "dark" if request.cookies.get("tema") == "escuro" else "light"}


def _com_visual(resp, qual):
    resp.set_cookie("visual", "antigo" if qual == "antigo" else "novo", max_age=31536000, samesite="Lax",
                    httponly=True, secure=bool(os.environ.get("RENDER")))
    return resp


@app.route("/visual/<qual>")
@login_required
def escolher_visual(qual):
    """Troca o visual só neste aparelho. Não altera nada no banco."""
    if qual not in ("novo", "antigo"):
        abort(404)
    ref = urllib.parse.urlsplit(request.referrer or "")
    dest = None
    if ref.netloc == request.host:
        dest = _safe_next(ref.path + (("?" + ref.query) if ref.query else ""))
    return _com_visual(redirect(dest or url_for("index")), qual)


_UI_TXT = {c: v for v, cs in {
    "--ink": "fff ffffff e0e0e0 ddd ccc bbb aab e6ebf3 dfe6f0",
    "--muted": "888 777 666 555 444 333 aaa 6b7280 6c757d 8b97ab aeb8c8 6f7c91",
    "--ok": "20c997 10b981 4ade80 22c55e", "--warn": "ffc107 fbbf24 f59e0b fb923c ffb74d",
    "--accent": "a78bfa 8b5cf6 60a5fa 4f8ef7 22b8cf 0dcaf0 7dd3fc 00d4ff c39bd3",
    "--bad": "ef4444 fca5a5 e05c6b"}.items() for c in cs.split()}
_UI_BG = {c: v for v, cs in {
    "--card": "1e1e2e 111a2b 0f1726 0e1626 0b1220", "--field": "12121c 0d0d18 0a0a18 0b1322 1a1a1a",
    "--hover": "2a2a3e 17223a 122037 132035 1c2638 1a1a0a 2a1840",
    "--primary": "8b5cf6 7c3aed 00d4ff 00b8e0 22b8cf 3cc9dd 4f8ef7 2563eb 1d4ed8 1a4fa0"}.items() for c in cs.split()}
_UI_LINE = "2a2a3e 1e1e2e 1f2a3d 3a3a4e 2b3a55 172136 1a1a2e 444 555".split()
_UI_DECL = re.compile(r"(--[\w-]+|[a-z-]+)(\s*:\s*)([^;{}\"]*)")
_UI_HEX = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_UI_EMOJI = re.compile(r"(<(?:button|a|h[1-6]|label|option|summary)\b[^>]*>\s*(?:<b>\s*)?)[\u2190-\u21ff\u2300-\u27bf\u2b00-\u2bff\U0001F000-\U0001FAFF\ufe0f\u200d]+\s*(?=[\w(À-ÿ])")


def _ui_bloco(css: str) -> str:
    """Troca as cores escuras fixas de um bloco de CSS pelas variáveis do visual novo."""
    bgs = [h.lower() for m in _UI_DECL.finditer(css) if m[1].startswith("background") for h in _UI_HEX.findall(m[3])]
    cheio = [h for h in bgs if h not in _UI_BG]
    prim = any(_UI_BG.get(h) == "--primary" for h in bgs)

    def decl(m):
        prop, sep, val = m[1], m[2], m[3]
        fundo = prop.startswith("background") or (prop.startswith("--") and prop.endswith(("-bg", "-card")))
        borda = prop.startswith(("border", "outline")) or (prop.startswith("--") and ("border" in prop or prop.endswith("-line")))
        texto = prop == "color" or (prop.startswith("--") and prop.endswith(("-color", "-muted", "-accent")) and not borda)

        def cor(h):
            k = h[1].lower()
            if fundo:
                v = _UI_BG.get(k)
            elif borda:
                v = "--line" if k in _UI_LINE else ("--accent" if _UI_TXT.get(k) == "--accent" else None)
            elif texto:
                v = "--on-primary" if prim else (None if cheio else _UI_TXT.get(k))
            else:
                v = None
            return f"var({v})" if v else h[0]
        return prop + sep + _UI_HEX.sub(cor, val)
    return _UI_DECL.sub(decl, css)


@app.template_filter("visual_novo")
def _visual_novo(html):
    from markupsafe import Markup
    out = []
    for i, parte in enumerate(re.split(r"(<script\b.*?</script>)", str(html), flags=re.S | re.I)):
        if i % 2 == 0:
            parte = re.sub(r"(<style\b[^>]*>)(.*?)(</style>)",
                           lambda m: m[1] + re.sub(r"\{([^{}]*)\}", lambda b: "{" + _ui_bloco(b[1]) + "}", m[2]) + m[3],
                           parte, flags=re.S | re.I)
            parte = re.sub(r'(\sstyle=")([^"]*)(")', lambda m: m[1] + _ui_bloco(m[2]) + m[3], parte)
            parte = _UI_EMOJI.sub(r"\1", parte)
        out.append(parte)
    return Markup("".join(out))


# --------- Login ---------
# v207 — limite de tentativas (memória: o Render roda 1 processo só)
_LOGIN_WINDOW = 15 * 60
_LOGIN_MAX_PAIR, _LOGIN_MAX_IP, _LOGIN_MAX_USER = 8, 40, 60
_login_fails = {}
_login_lock = threading.Lock()

def _login_keys(username):
    ip = (request.headers.get("X-Forwarded-For", "") or request.remote_addr or "").split(",")[0].strip()[:60]
    u = (username or "").lower()[:80]
    return [(("p", ip, u), _LOGIN_MAX_PAIR), (("i", ip), _LOGIN_MAX_IP), (("u", u), _LOGIN_MAX_USER)]

def _login_blocked(username) -> bool:
    now = time.time()
    with _login_lock:
        for k in [k for k, v in _login_fails.items() if not v or now - v[-1] > _LOGIN_WINDOW]:
            _login_fails.pop(k, None)
        return any(len([t for t in _login_fails.get(k, []) if now - t <= _LOGIN_WINDOW]) >= mx
                   for k, mx in _login_keys(username))

def _login_failed(username):
    now = time.time()
    with _login_lock:
        for k, _mx in _login_keys(username):
            _login_fails[k] = [t for t in _login_fails.get(k, []) if now - t <= _LOGIN_WINDOW][-99:] + [now]

def _login_ok(username):
    with _login_lock:
        _login_fails.pop(_login_keys(username)[0][0], None)

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("index"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()

        if _login_blocked(username):
            flash("Muitas tentativas erradas. Aguarde 15 minutos e tente de novo.", "danger")
            return render_template("login.html"), 429

        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            _login_ok(username)
            if not getattr(user, 'is_active', True):
                flash("Usuário desativado. Contate o administrador.", "danger")
                return render_template("login.html")
            login_user(user)
            try:
                user.last_login = datetime.utcnow()
                db.session.commit()
            except Exception:
                db.session.rollback()
            _audit("Entrou", user=user)
            vis = request.form.get("visual") or request.cookies.get("visual")
            if vis != "novo":
                flash("Login realizado com sucesso.", "success")
            resp = redirect(_safe_next(request.args.get("next")) or url_for("index", **({"source": "app"} if vis == "novo" else {})))
            return _com_visual(resp, request.form["visual"]) if request.form.get("visual") in ("novo", "antigo") else resp

        _login_failed(username)
        flash("Usuário ou senha inválidos.", "danger")

    return render_template("login.html")

# --------- Helpers de preço ---------
def included_splices_for(company: str | None, project_id: int | None = None) -> int:
    """Quantas fusões são inclusas para essa empresa/projeto."""
    # Prioridade: projeto -> empresa -> padrão antigo
    if project_id:
        pr = Project.query.get(int(project_id))
        if pr and pr.included_splices is not None:
            return int(pr.included_splices or 0)

    if company:
        cfg = CompanyConfig.query.filter_by(name=company).first()
        if cfg:
            return int(cfg.included_splices or 0)

    return 1

def _get_device_type(name: str, company: str | None, project_id: int | None = None):
    """Busca o DeviceType com prioridade: projeto > empresa > global."""
    if not name:
        return None
    q = DeviceType.query.filter(DeviceType.name.ilike(name))
    if project_id:
        q = q.filter(or_(DeviceType.project_id == project_id, DeviceType.project_id.is_(None)))
    else:
        q = q.filter(DeviceType.project_id.is_(None))
    if company:
        q = q.filter(or_(DeviceType.company == company, DeviceType.company.is_(None)))
        order_clauses = []
        if project_id:
            order_clauses.append(case((DeviceType.project_id == project_id, 0), else_=1))
        order_clauses.append(case((DeviceType.company == company, 0), else_=1))
        return q.order_by(*order_clauses).first()
    return q.first()


def device_is_ribbon(name: str, company: str | None, project_id: int | None = None) -> tuple:
    """Retorna (is_ribbon, ribbon_price_usd) para o dispositivo."""
    dt = _get_device_type(name, company, project_id)
    if dt and bool(getattr(dt, "is_ribbon", False)):
        return True, float(getattr(dt, "ribbon_price_usd", None) or 0.0)
    return False, 0.0


def device_value_for(name: str, company: str | None, project_id: int | None = None, map_role: str | None = None) -> float:
    """Retorna o valor do dispositivo considerando a regra MEIO/PONTA.

    Quando map_role for 'MEIO' ou 'PONTA' e o DeviceType tiver os campos
    value_meio_usd / value_ponta_usd preenchidos, usa esses valores.
    Caso contrario, cai no value_usd padrao.
    Dispositivos ribbon nao tem valor de dispositivo fixo (o preco e por fita).
    """
    dt = _get_device_type(name, company, project_id)
    if not dt:
        return 0.0
    # Ribbon: cobra value_usd normalmente (enclosure/caixa)
    # o valor por fita e calculado separadamente em compute_prices
    # Aplica regra MEIO/PONTA se disponivel
    role = (map_role or "").strip().upper()
    if role == "MEIO" and dt.value_meio_usd is not None:
        return float(dt.value_meio_usd)
    if role == "PONTA" and dt.value_ponta_usd is not None:
        return float(dt.value_ponta_usd)
    return float(dt.value_usd)

def tier_price_for(count: int, company: str | None, project_id: int | None = None) -> float:
    """Retorna o $/fusão da faixa respeitando prioridade:

    1. Faixa específica do PROJETO (independente da empresa).
    2. Se não houver faixa de projeto, usa faixa da EMPRESA (sem projeto).
    3. Se ainda assim não tiver, usa faixa GLOBAL (sem empresa e sem projeto).

    Em todos os casos, escolhe a faixa cujo intervalo contenha `count`:
        min_splices <= count <= max_splices (ou max_splices is NULL)
    e, dentre elas, pega a de maior `min_splices` (faixa mais específica).
    """
    from sqlalchemy import or_ as _or

    def _best_for(base_query):
        q = (
            base_query.filter(SpliceTier.min_splices <= count)
            .filter(_or(SpliceTier.max_splices == None, SpliceTier.max_splices >= count))
            .order_by(SpliceTier.min_splices.desc())
        )
        return q.first()

    # 1) Faixas específicas do PROJETO (se houver project_id)
    if project_id:
        tier_proj = _best_for(SpliceTier.query.filter(SpliceTier.project_id == project_id))
        if tier_proj:
            return float(tier_proj.price_per_splice_usd or 0.0)

    # 2) Faixas por EMPRESA (sem projeto)
    if company:
        tier_company = _best_for(
            SpliceTier.query.filter(
                SpliceTier.company == company,
                SpliceTier.project_id.is_(None),
            )
        )
        if tier_company:
            return float(tier_company.price_per_splice_usd or 0.0)

    # 3) Faixas GLOBAIS (sem empresa e sem projeto)
    tier_global = _best_for(
        SpliceTier.query.filter(
            SpliceTier.company.is_(None),
            SpliceTier.project_id.is_(None),
        )
    )
    if tier_global:
        return float(tier_global.price_per_splice_usd or 0.0)

    # Se não houver nenhuma faixa cadastrada
    return 0.0


def resolve_included_override(company: str | None, project_id: int | None, map_obj, map_val: str | None, map_role: str | None):
    """
    Resolve quantas fusões inclusas devem ser aplicadas para este lançamento,
    levando em conta configuração MEIO/PONTA do mapa.

    Retorna (included_override, included_applied, map_cfg_obj).
    """
    map_cfg = map_obj
    # tenta buscar pelo nome, garantindo que sempre encontramos o CompanyMap correto
    if not map_cfg and map_val and company:
        q = CompanyMap.query.filter_by(company=company, name=map_val)
        if project_id is not None:
            q = q.filter_by(project_id=project_id)
        map_cfg = q.first()
        if not map_cfg:
            map_cfg = CompanyMap.query.filter_by(company=company, name=map_val, project_id=None).first()

    included_override = None
    included_applied = None

    if map_cfg and bool(getattr(map_cfg, "mid_end_enabled", False)) and map_role in ("MEIO", "PONTA"):
        if map_role == "MEIO":
            included_override = int(getattr(map_cfg, "included_splices_meio", 0) or 0)
        else:
            included_override = int(getattr(map_cfg, "included_splices_ponta", 0) or 0)
        included_applied = included_override

    return included_override, included_applied, map_cfg




def parse_timestamp_block_from_text(text: str):
    """Interpreta o bloco de 4 linhas usado no Timestamp.

    Espera algo como:
        MAP: RN51E
        DEVICE: FT10 - P1
        FUSION: 12
        T: P

    Retorna dict com: map_name, device_name, splices (int), map_role ('MEIO' ou 'PONTA'),
    ou None se não conseguir interpretar.
    """
    if not text:
        return None

    # Normaliza quebras de linha
    lines = [ln.strip() for ln in str(text).replace("\r", "\n").split("\n") if ln.strip()]
    map_name = None
    device_name = None
    splices_val = None
    map_role = None

    for ln in lines:
        upper = ln.upper()
        if upper.startswith("MAP"):
            parts = ln.split(":", 1)
            if len(parts) == 2:
                map_name = parts[1].strip()
        elif upper.startswith("DEVICE") or upper.startswith("DISPOSITIVO"):
            parts = ln.split(":", 1)
            if len(parts) == 2:
                device_name = parts[1].strip()
        elif "FUS" in upper:  # FUSION / FUSÕES / FUSAO
            import re as _re
            m = _re.search(r"(\d+)", ln)
            if m:
                try:
                    splices_val = int(m.group(1))
                except Exception:
                    splices_val = None
        elif upper.startswith("T"):
            parts = ln.split(":", 1)
            if len(parts) == 2:
                val = parts[1].strip().upper()
                if val in ("P", "M"):
                    map_role = "PONTA" if val == "P" else "MEIO"

    if not (map_name and device_name and splices_val is not None and map_role):
        return None

    return {
        "map_name": map_name,
        "device_name": device_name,
        "splices": splices_val,
        "map_role": map_role,
    }


def extract_timestamp_fields_with_ai(image_bytes: bytes):
    """Usa Claude (Anthropic) para ler dados de uma foto Timemark de splice box.

    Retorna (dict, error_message). Se der certo, error_message = None e o dict contém:
    map_name, device_name, splices (int), map_role ('MEIO' ou 'PONTA'),
    ft_in (str|None), ft_out (str|None), gps (str|None), photo_datetime (str|None).

    MEIO  = tem IN e OUT (enclosure do meio da rota)
    PONTA = tem só IN (enclosure terminal / ponta da rota)
    """
    if not image_bytes:
        return None, "Imagem vazia"

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        # Fallback: tenta OpenAI se configurado
        api_key_oai = os.environ.get("OPENAI_API_KEY")
        if not api_key_oai:
            return None, "ANTHROPIC_API_KEY não configurada no servidor."
        # --- Fallback OpenAI (legado) ---
        model = os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini")
        try:
            img_b64 = base64.b64encode(image_bytes).decode("ascii")
            prompt = (
                "Você é um assistente que lê fotos de splice box (fibra óptica) com carimbo Timemark.\n"
                "Retorne APENAS JSON válido, sem explicações:\n"
                "{\"map_name\":\"...\",\"device_name\":\"...\",\"splices\":0,\"map_role\":\"PONTA\","
                "\"ft_in\":null,\"ft_out\":null,\"gps\":null,\"photo_datetime\":null}\n"
                "map_role: 'PONTA' se só tiver IN, 'MEIO' se tiver IN e OUT.\n"
                "ft_in/ft_out: números de feet visíveis na splice tray (ex: '48224'). null se não visível.\n"
                "gps: 'lat,lon' se visível no carimbo. photo_datetime: data/hora do carimbo."
            )
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                ]}],
                "max_tokens": 400, "temperature": 0.0,
            }
            headers = {"Authorization": f"Bearer {api_key_oai}", "Content-Type": "application/json"}
            resp = requests.post("https://api.openai.com/v1/chat/completions", headers=headers,
                                 data=json.dumps(payload), timeout=30)
            if resp.status_code != 200:
                return None, f"Erro HTTP {resp.status_code} ao chamar OpenAI."
            content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            if content.startswith("```"):
                content = content.strip("`\n ")
                if content.lower().startswith("json"):
                    content = content[4:].lstrip()
            parsed = json.loads(content)
        except Exception as e:
            return None, f"Erro fallback OpenAI: {e}"
    else:
        # --- Claude (Anthropic) ---
        try:
            img_b64 = base64.b64encode(image_bytes).decode("ascii")

            prompt = (
                "Você é um especialista em leitura de fotos de splice box de fibra óptica (field terminals FTTX).\n"
                "As fotos são tiradas com o app Timemark que adiciona carimbo com nome, data, endereço e GPS.\n\n"
                "=== REGRAS DE LEITURA ===\n\n"
                "DEVICE (nome do dispositivo):\n"
                "  - Leia da ETIQUETA BRANCA dentro da splice box (ex: FT33, FT102, FT62)\n"
                "  - Confirmação: o mesmo nome aparece no carimbo Timemark embaixo da foto\n"
                "  - Use SEMPRE a etiqueta dentro da box como fonte primária\n\n"
                "SPLICES (número de fusões):\n"
                "  - NÃO conte fibras físicas nem conectores\n"
                "  - Leia a ETIQUETA NUMERADA na splice tray (ex: #19-20, #1-12, #1-24)\n"
                "  - Calcule: fim - início + 1 (ex: #19-20 = 20-19+1 = 2 fusões)\n"
                "  - Se houver múltiplas etiquetas, some todas (ex: #1-12 e #13-24 = 24 fusões)\n"
                "  - Se não encontrar etiqueta numerada, conte os splices visíveis na tray\n\n"
                "MAP_ROLE (tipo do dispositivo):\n"
                "  - PONTA = só tem cabo(s) de ENTRADA. Terminal de rede, cliente final.\n"
                "  - MEIO = tem cabo de ENTRADA e cabo de SAÍDA. Passagem/repetidor de rota.\n"
                "  - Observe os cabos externos entrando na caixa para determinar\n\n"
                "FT_IN / FT_OUT:\n"
                "  - Números escritos na splice box ou nos cabos (ex: 'IN 48224', 'OUT 48224')\n"
                "  - null se não visível. ft_out sempre null se PONTA.\n\n"
                "GPS:\n"
                "  - Leia do carimbo Timemark: latitude e longitude (ex: '38.823849,-82.229083')\n"
                "  - Converta graus com símbolo N/W para decimal: W é negativo\n\n"
                "DATETIME:\n"
                "  - Data e hora do carimbo Timemark (ex: '2026-06-06 13:13')\n\n"
                "=== EXEMPLO desta foto ===\n"
                "Etiqueta dentro da box: FT33, etiqueta tray: #19-20 → splices=2\n"
                "Carimbo: FT33, 38.823849°N 82.229083°W → gps='38.823849,-82.229083'\n\n"
                "Retorne APENAS JSON válido, sem explicações, sem markdown:\n"
                "{\"device_name\":\"FT33\",\"splices\":2,\"map_role\":\"PONTA\","
                "\"ft_in\":null,\"ft_out\":null,\"gps\":\"38.823849,-82.229083\",\"photo_datetime\":\"2026-06-06 13:13\"}"
            )

            payload = {
                "model": "claude-sonnet-4-6",
                "max_tokens": 500,
                "messages": [{
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": _detect_media_type(image_bytes),
                                "data": img_b64,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }],
            }

            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }

            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers=headers,
                data=json.dumps(payload),
                timeout=40,
            )
            if resp.status_code != 200:
                return None, f"Erro HTTP {resp.status_code} ao chamar Claude."

            data = resp.json()
            content = ""
            for block in data.get("content", []):
                if block.get("type") == "text":
                    content = block.get("text", "").strip()
                    break

            if not content:
                return None, "Resposta vazia do Claude."

            # Remove possíveis marcas de bloco de código
            if content.startswith("```"):
                content = content.strip("`\n ")
                if content.lower().startswith("json"):
                    content = content[4:].lstrip()

            try:
                parsed = json.loads(content)
            except Exception as e:
                return None, f"Não consegui interpretar o JSON do Claude: {e}"

        except Exception as e:
            return None, f"Erro ao chamar Claude: {e}"

    # --- Normaliza resultado (comum OpenAI e Claude) ---
    map_name = (parsed.get("map_name") or "").strip() or None
    device_name = (parsed.get("device_name") or "").strip() or None

    splices_val = parsed.get("splices")
    try:
        splices_val = int(splices_val) if splices_val is not None else None
    except Exception:
        splices_val = None

    role_raw = (parsed.get("map_role") or "").strip().upper()
    if role_raw in ("PONTA", "P"):
        map_role = "PONTA"
    elif role_raw in ("MEIO", "M"):
        map_role = "MEIO"
    else:
        # Auto-detecta: se ft_out existe → MEIO, senão → PONTA
        ft_out_raw = (str(parsed.get("ft_out") or "")).strip()
        map_role = "MEIO" if ft_out_raw and ft_out_raw.lower() != "null" else "PONTA"

    ft_in = (str(parsed.get("ft_in") or "")).strip() or None
    if ft_in and ft_in.lower() == "null":
        ft_in = None

    ft_out = (str(parsed.get("ft_out") or "")).strip() or None
    if ft_out and ft_out.lower() == "null":
        ft_out = None
    if map_role == "PONTA":
        ft_out = None

    gps = (str(parsed.get("gps") or "")).strip() or None
    if gps and gps.lower() == "null":
        gps = None

    photo_datetime = (str(parsed.get("photo_datetime") or "")).strip() or None
    if photo_datetime and photo_datetime.lower() == "null":
        photo_datetime = None

    result = {
        "map_name": map_name,
        "device_name": device_name,
        "splices": splices_val,
        "map_role": map_role,
        "ft_in": ft_in,
        "ft_out": ft_out,
        "gps": gps,
        "photo_datetime": photo_datetime,
    }

    # map_name não é obrigatório — o GPS localiza o mapa automaticamente
    if not (result["device_name"] and result["splices"] is not None and result["map_role"]):
        return None, "Claude não retornou os campos obrigatórios (device_name, splices, map_role)."

    return result, None



def _detect_media_type(image_bytes: bytes) -> str:
    """Detecta o media_type correto da imagem pelos magic bytes."""
    if image_bytes[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if image_bytes[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if image_bytes[:4] == b'GIF8':
        return 'image/gif'
    if image_bytes[:4] == b'RIFF' and image_bytes[8:12] == b'WEBP':
        return 'image/webp'
    return 'image/jpeg'  # fallback


def read_wavelength_with_ai(image_bytes: bytes):
    """v145 — segunda leitura só do comprimento de onda do power meter (mapa 982774).
    Retorna int (ex.: 1310 / 1577) ou None. Nunca levanta exceção."""
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not image_bytes or not api_key:
        return None
    try:
        prompt = (
            "Esta é uma foto de um medidor de potência óptica (power meter). Olhe SOMENTE a PRIMEIRA linha do\n"
            "display, a que tem 'nm' ao lado (comprimento de onda). Os valores possíveis são 1310, 1490, 1550 ou 1577.\n"
            "Leia os 4 dígitos com muita atenção (1310 = um-TRÊS-um-zero; 1577 = um-CINCO-SETE-SETE).\n"
            "Se o segundo dígito for 5, NÃO é 1310. Não chute 1310 por padrão.\n"
            "Responda APENAS o número de 4 dígitos (ex.: 1577). Se não der para ler, responda 0."
        )
        payload = {
            'model': 'claude-sonnet-4-6', 'max_tokens': 10,
            'messages': [{'role': 'user', 'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': _detect_media_type(image_bytes),
                                             'data': base64.b64encode(image_bytes).decode('ascii')}},
                {'type': 'text', 'text': prompt}]}],
        }
        headers = {'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'Content-Type': 'application/json'}
        resp = requests.post('https://api.anthropic.com/v1/messages', headers=headers, data=json.dumps(payload), timeout=30)
        if resp.status_code != 200:
            return None
        txt = ''.join(b.get('text', '') for b in resp.json().get('content', []) if b.get('type') == 'text')
        m = re.search(r'(\d{4})', txt)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def read_power_with_ai(image_bytes: bytes):
    """v146 — leitura de conferência SÓ do nível (dBm) e da potência (µW) do power meter.
    Retorna dict {"dbm": float|None, "uw": float|None, "unit": "uw"|"nw"|"mw"|None}. Nunca levanta exceção."""
    out = {"dbm": None, "uw": None, "unit": None}
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not image_bytes or not api_key:
        return out
    try:
        prompt = (
            "Esta é uma foto de um medidor de potência óptica (power meter) com display de 7 segmentos.\n"
            "O display pode estar girado, de lado ou de cabeça para baixo: gire mentalmente antes de ler.\n"
            "Leia SOMENTE dois números do display:\n"
            "1) O NÍVEL em dBm: é o número GRANDE, com sinal de menos na frente e 'dBm' ao lado.\n"
            "   Formato SEMPRE: sinal, dois dígitos, ponto, dois dígitos (ex.: -20.55, -19.88, -23.83, -24.00).\n"
            "   Leia dígito por dígito, da esquerda para a direita, e confira cada segmento:\n"
            "   0 e 8 se confundem (o 8 tem o traço do meio); 1 e 7 (o 7 tem o traço de cima);\n"
            "   3, 8 e 9 se confundem; 5 e 6 se confundem; 2 e 7 se confundem.\n"
            "   Reflexo de sol pode apagar um segmento: olhe de novo antes de responder.\n"
            "   NÃO pule dígitos: '-20.55' não é '-7.55' nem '-2.55'; '-19.88' não é '-13.0' nem '-19.0'.\n"
            "2) A POTÊNCIA: a linha do meio, com a unidade ao lado (uW, nW ou mW). Ex.: 8.820 uW.\n"
            "   Alguns medidores (pretos) NÃO mostram essa linha: nesse caso use null.\n"
            "Responda APENAS JSON, sem explicação:\n"
            "{\"dbm\": \"-20.55\", \"uw\": \"8.820\", \"unit\": \"uW\"}\n"
            "Use null no que não der para ler com certeza."
        )
        payload = {
            'model': 'claude-sonnet-4-6', 'max_tokens': 60,
            'messages': [{'role': 'user', 'content': [
                {'type': 'image', 'source': {'type': 'base64', 'media_type': _detect_media_type(image_bytes),
                                             'data': base64.b64encode(image_bytes).decode('ascii')}},
                {'type': 'text', 'text': prompt}]}],
        }
        headers = {'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'Content-Type': 'application/json'}
        resp = requests.post('https://api.anthropic.com/v1/messages', headers=headers, data=json.dumps(payload), timeout=30)
        if resp.status_code != 200:
            return out
        txt = ''.join(b.get('text', '') for b in resp.json().get('content', []) if b.get('type') == 'text').strip()
        m = re.search(r'\{.*\}', txt, re.S)
        if not m:
            return out
        d = json.loads(m.group(0))
        out["dbm"] = _to_float_or_none(d.get("dbm"))
        out["uw"] = _to_float_or_none(d.get("uw"))
        u = str(d.get("unit") or "").strip().lower().replace("µ", "u").replace("μ", "u")
        out["unit"] = u if u in ("uw", "nw", "mw") else None
        return out
    except Exception:
        return out


def _to_float_or_none(v):
    """v146 — converte '−20,55' / '-20.55 dBm' / -20.55 em float; None se não der."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace("−", "-").replace("–", "-").replace(",", ".")
    m = re.search(r'-?\d+(?:\.\d+)?', t)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def _dbm_plausible(d):
    """v146 — nível de power meter em campo: negativo, entre -45 e -1 dBm."""
    return d is not None and -45.0 <= d <= -1.0


def _expected_dbm_from_power(uw, unit=None):
    """v146 — dBm que corresponde à potência lida. Sem unidade conhecida devolve as 3 hipóteses (µW, nW, mW)."""
    import math as _math
    if uw is None or uw <= 0:
        return []
    base = 10.0 * _math.log10(uw / 1000.0)  # supondo µW
    if unit == "uw":
        return [base]
    if unit == "nw":
        return [base - 30.0]
    if unit == "mw":
        return [base + 30.0]
    return [base, base - 30.0, base + 30.0]


def reconcile_power_reading(first_dbm, first_uw, second, third_reader=None):
    """v146 — decide o nível final a partir de duas leituras independentes da mesma foto.

    first_dbm / first_uw: leitura da classificação geral.
    second: dict de read_power_with_ai (leitura de conferência).
    third_reader: função sem argumentos que faz mais uma leitura (só é chamada se as duas discordarem
                  e a potência em µW não desempatar).

    Retorna (dbm_final, status): status = 'ok' (as leituras bateram), 'corrigido' (a conferência
    corrigiu a primeira leitura) ou 'conferir' (não deu para ter certeza — olhar a foto).
    """
    d1 = first_dbm if _dbm_plausible(first_dbm) else None
    d2 = (second or {}).get("dbm")
    d2 = d2 if _dbm_plausible(d2) else None
    # Sinal: o display sempre mostra negativo; leitura positiva plausível vira negativa.
    if d1 is None and first_dbm is not None and _dbm_plausible(-abs(first_dbm)):
        d1 = -abs(first_dbm)
    if d2 is None and (second or {}).get("dbm") is not None and _dbm_plausible(-abs(second["dbm"])):
        d2 = -abs(second["dbm"])

    exps = []
    exps += _expected_dbm_from_power(first_uw, None)
    exps += _expected_dbm_from_power((second or {}).get("uw"), (second or {}).get("unit"))
    exps = [e for e in exps if -46.0 <= e <= 0.0]

    def _fits(d):
        return d is not None and any(abs(d - e) <= 0.06 for e in exps)

    if d1 is None and d2 is None:
        return None, "conferir"
    if d1 is not None and d2 is not None and abs(d1 - d2) < 0.005:
        return d1, "ok"
    if d1 is None or d2 is None:
        only = d1 if d1 is not None else d2
        if not exps or _fits(only):
            return only, ("ok" if _fits(only) else "conferir")
        return only, "conferir"
    # As duas leituras discordam: a potência (µW) desempata.
    f1, f2 = _fits(d1), _fits(d2)
    if f1 and not f2:
        return d1, "ok"
    if f2 and not f1:
        return d2, "corrigido"
    both_fit = f1 and f2
    # Sem desempate pela potência: terceira leitura, vale a maioria.
    if third_reader is not None:
        try:
            d3 = (third_reader() or {}).get("dbm")
        except Exception:
            d3 = None
        if _dbm_plausible(d3):
            if abs(d3 - d1) < 0.005:
                return d1, "ok"
            if abs(d3 - d2) < 0.005:
                return d2, "corrigido"
    if both_fit:
        # As duas batem com a potência (diferença de centésimo): fica a mais próxima do valor calculado.
        _dist = lambda d: min(abs(d - e) for e in exps)
        return (d1, "ok") if _dist(d1) <= _dist(d2) else (d2, "corrigido")
    return d2, "conferir"


def _fmt_dbm(d):
    """v146 — nível sempre com 2 casas (ex.: -20.70), como aparece no display."""
    try:
        return "%.2f" % float(d)
    except Exception:
        return str(d)


def _is_1577_map(map_name) -> bool:
    """v145 — o teste extra 1577 nm só existe no mapa 982774."""
    return re.sub(r"\D", "", str(map_name or "")) == "982774" and "RB" not in str(map_name or "").upper()


def classify_photo_with_ai(image_bytes: bytes, stamp_only: bool = False):
    """Classifica o tipo de foto Timemark usando Claude.

    Retorna (tipo, dict, error):
      tipo = 'splice'   → foto de splice box (lança produção)
      tipo = 'test'     → foto de power meter / OTDR (lança teste)
      tipo = 'placed'   → foto de dispositivo instalado no poste/caixa (marca subida)
      tipo = 'unknown'  → não reconhecido

    O dict contém os campos extraídos dependendo do tipo.
    """
    if not image_bytes:
        return 'unknown', {}, 'Imagem vazia'

    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        return 'unknown', {}, 'ANTHROPIC_API_KEY não configurada.'

    try:
        img_b64 = base64.b64encode(image_bytes).decode('ascii')

        prompt = (
            "Você é um especialista em fotos de campo de instalação de fibra óptica (FTTX).\n"
            "As fotos são tiradas com o app Timemark que adiciona carimbo com nome, data, endereço e GPS.\n\n"
            "Analise a imagem e determine o TIPO da foto:\n\n"
            "TIPO 'splice': mostra o interior OU o corpo de um dispositivo de fibra óptica (splice box).\n"
            "  INCLUI: box aberta com tray visível, box com tampa parcial, box com velcro/tira de organização,\n"
            "  box com splitter PLC visível (1x8, 1x16), fibras azuis/coloridas dentro da caixa.\n"
            "  SINAL CHAVE: se a foto mostrar o INTERIOR de uma caixa plástica com fibras ópticas,\n"
            "  splitters, splice trays ou conectores — é SEMPRE splice, mesmo que parcialmente coberto,\n"
            "  mesmo que seja um CLOSE-UP mostrando só a bandeja/disco organizador de fusão isolado,\n"
            "  sem o resto da caixa visível ao redor. Qualquer bandeja de fusão (disco redondo com\n"
            "  fibras enroladas, com ou sem fusões visíveis) em close-up é SEMPRE 'splice', NUNCA 'placed'.\n"
            "  ISSO INCLUI fotos que mostram só o SLACK/sobra de fibra colorida (azul, verde, laranja etc.)\n"
            "  enrolada dentro do disco/organizador, mesmo SEM fusão, splitter ou conector visível —\n"
            "  qualquer fibra óptica colorida enrolada dentro do corpo plástico de uma caixa é 'splice'.\n"
            "  Só é 'placed' se a caixa estiver FECHADA/vista de fora, sem nenhuma fibra exposta.\n"
            "  Há dois subtipos — determine o device_type PRINCIPALMENTE pela CONTAGEM DE FUSÕES lida do\n"
            "  carimbo Timemark (o mesmo número usado no campo splices), NUNCA pelo nome do dispositivo:\n"
            "  device_type='OTE': até 24 fusões. Ex: FT33, FT90, FT102, PBC-01-47.\n"
            "  device_type='CAN': 48 fusões ou mais (48, 72, 96, 144, 288+), com muitas fileiras de\n"
            "    splice em sequência ocupando a bandeja inteira. Ex: MDC-13_02, MDC-13_03, DLS-03_02.\n"
            "  ATENÇÃO: o nome MDC no carimbo NÃO significa CAN automaticamente.\n"
            "  ATENÇÃO: o TAMANHO/ENQUADRAMENTO da foto NÃO é confiável — zoom, ângulo e distância da\n"
            "    câmera enganam. NÃO decida CAN só porque a foto mostra a caixa \"grande\" ou porque\n"
            "    aparecem DUAS caixas/bandejas na mesma foto (isso é comum em OTE com splitter conjugado).\n"
            "    Só use o aspecto visual (muitas fileiras de fusão preenchendo toda a bandeja) como\n"
            "    critério de DESEMPATE quando não houver contagem de fusões legível no carimbo.\n"
            "  Na dúvida entre OTE e CAN, prefira OTE.\n"
            "  Extraia: device_name (da etiqueta dentro da box ou carimbo), device_type ('OTE' ou 'CAN'),\n"
            "  splices (total de fusões) e splices_confirmed (true/false):\n"
            "  REGRA PRINCIPAL: leia o número de fusões do CARIMBO TIMEMARK (legenda da foto).\n"
            "    O usuário escreve na legenda: '12 F', '12 Fusions', '1 F', '8 Fusion', etc.\n"
            "    Se encontrar esse padrão (número + F ou Fusion/Fusions) → splices=esse número, splices_confirmed=true.\n"
            "    MUITO COMUM: o carimbo tem o NOME DA CAIXA numa linha e, NA LINHA LOGO ABAIXO, um NÚMERO SOZINHO\n"
            "    (ex.: 'CC13125' e embaixo '2'). Esse número sozinho abaixo do nome É a quantidade de fusões →\n"
            "    splices=esse número, splices_confirmed=true (inclusive '0' → splices=0, splices_confirmed=true).\n"
            "    Não confunda com hora, data, endereço, CEP ou coordenadas GPS (essas linhas vêm depois).\n"
            "    REGRA SECUNDÁRIA: se não tiver no carimbo, procure etiqueta NUMERADA na splice tray (#1-12, #19-20).\n"
            "    Se nenhum dos dois → splices=0, splices_confirmed=false.\n"
            "    NUNCA conte fibras físicas nem conectores para determinar fusões.\n"
            "  map_role ('PONTA' se só IN, 'MEIO' se IN e OUT), ft_in, ft_out, gps, photo_datetime\n\n"
            "TIPO 'test': mostra um equipamento de medição óptica (power meter laranja/amarelo, OTDR) com display numérico.\n"
            "  Extraia: device_name (do carimbo Timemark), wavelength_nm (ex: 1310), power_uw (ex: 30.14),\n"
            "  power_dbm (ex: -15.21), gps, photo_datetime\n"
            "  COMPRIMENTO DE ONDA (wavelength_nm) — LEIA COM MUITO CUIDADO, é MUITO importante:\n"
            "  é a PRIMEIRA linha do display, com 'nm' ao lado (ex.: '1310 nm' ou '1577 nm').\n"
            "  Os valores possíveis são 1310, 1490, 1550 ou 1577. Leia os 4 dígitos um por um:\n"
            "  1310 = um-TRÊS-um-zero; 1577 = um-CINCO-SETE-SETE. Se o segundo dígito for 5 NÃO é 1310.\n"
            "  Se a linha estiver pequena, borrada ou com reflexo, olhe de novo antes de responder;\n"
            "  nunca chute 1310 por padrão. Coloque também em wavelength_text exatamente o que está escrito.\n"
            "  ATENÇÃO na leitura do dBm: o display mostra 3 linhas (wavelength / µW / dBm).\n"
            "  O valor dBm é SEMPRE negativo, tipicamente entre -10.00 e -25.00.\n"
            "  O primeiro dígito após o sinal é SEMPRE 1 ou 2 — NUNCA 4 ou 5.\n"
            "  Se você ler -45.xx ou -55.xx, está errado — releia: provavelmente é -15.xx ou -25.xx.\n"
            "  Exemplos corretos: -15.45, -15.22, -15.18, -22.30, -24.50\n\n"
            "TIPO 'placed': qualquer foto de campo que NÃO seja splice box aberta nem power meter E que\n"
            "  NÃO mostre bandeja/disco de fusão nem fibra óptica exposta/enrolada (nem em close-up).\n"
            "  Exemplos: poste com caixa fechada, fio aéreo, rua, caixa fechada sem nada exposto,\n"
            "  dispositivo no campo visto de fora, sem fibra visível.\n"
            "  IMPORTANTE: fotos sem carimbo Timemark mas com dispositivo visível → placed.\n"
            "  Se não conseguir identificar nada → placed com device_name=null.\n"
            "  Extraia: device_name (do carimbo Timemark), gps, photo_datetime\n\n"
            "TIPO 'unknown': use SOMENTE se não houver carimbo Timemark e não der para identificar nada.\n\n"
            "REGRAS DE PRIORIDADE (siga nessa ordem):\n"
            "  1. Power meter/OTDR com display numérico dBm/µW na tela → SEMPRE 'test'\n"
            "  2. Interior de caixa com fibras, splitters, tray, bandeja de fusão ou slack de fibra\n"
            "     enrolada em close-up (mesmo parcialmente coberta, sem o resto da caixa ao redor,\n"
            "     mesmo sem fusão/splitter visível — só a fibra colorida já basta) → SEMPRE 'splice'\n"
            "  3. Qualquer outra foto COM carimbo Timemark e nome do dispositivo → 'placed'\n"
            "  4. Sem carimbo e sem contexto de fibra óptica → 'unknown'\n\n"
            "NUNCA retorne 'unknown' se a foto tiver carimbo Timemark com nome do dispositivo.\n\n"
            "Retorne APENAS JSON válido sem explicações:\n"
            "{\"photo_type\": \"splice|test|placed|unknown\", \"device_name\": \"...\", "
            "\"device_type\": \"OTE|CAN\", \"splices\": 0, \"splices_confirmed\": false, "
            "\"map_role\": null, \"ft_in\": null, \"ft_out\": null, "
            "\"wavelength_nm\": null, \"wavelength_text\": null, \"power_uw\": null, \"power_dbm\": null, "
            "\"gps\": null, \"photo_datetime\": null}"
        )
        if stamp_only:
            # v206 — neste mapa o nome vem SÓ do carimbo (a etiqueta de dentro criava lançamento em dobro)
            prompt += (
                "\n\nREGRA ESPECIAL DESTE MAPA (vale acima das outras): device_name vem SEMPRE do CARIMBO Timemark, "
                "NUNCA da etiqueta colada dentro da caixa. O nome ocupa DUAS linhas do carimbo: junte as duas com um "
                "espaço (ex.: 'SBNG_007_FDH_006' + 'OLT08_88P_1S' → 'SBNG_007_FDH_006 OLT08_88P_1S'). "
                "Copie o gps completo, com todas as casas decimais e N/W."
            )

        payload = {
            'model': 'claude-sonnet-4-6',
            'max_tokens': 400,
            'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'image', 'source': {'type': 'base64', 'media_type': _detect_media_type(image_bytes), 'data': img_b64}},
                    {'type': 'text', 'text': prompt},
                ],
            }],
        }
        headers = {'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'Content-Type': 'application/json'}
        resp = requests.post('https://api.anthropic.com/v1/messages', headers=headers,
                             data=json.dumps(payload), timeout=40)
        if resp.status_code != 200:
            # v148 — mostra o motivo real devolvido pela API (antes escondia)
            try:
                _why = (resp.json().get('error') or {}).get('message') or ''
            except Exception:
                _why = (resp.text or '')[:200]
            return 'unknown', {}, f'Erro HTTP {resp.status_code} ao chamar Claude. {str(_why)[:220]}'.strip()

        content_blocks = resp.json().get('content', [])
        raw = ''
        for block in content_blocks:
            if block.get('type') == 'text':
                raw = block.get('text', '').strip()
                break

        if raw.startswith('```'):
            raw = raw.strip('`\n ')
            if raw.lower().startswith('json'):
                raw = raw[4:].lstrip()

        parsed = json.loads(raw)
        photo_type = (parsed.get('photo_type') or 'unknown').strip().lower()
        device_name = (parsed.get('device_name') or '').strip() or None

        # Fallback: se Claude retornou 'unknown' mas tem device_name → trata como 'placed'
        if photo_type == 'unknown' and device_name:
            photo_type = 'placed'

        result = {'device_name': device_name, 'gps': (parsed.get('gps') or '').strip() or None,
                  'photo_datetime': (parsed.get('photo_datetime') or '').strip() or None}

        if photo_type == 'splice':
            result['splices'] = parsed.get('splices')
            result['splices_confirmed'] = bool(parsed.get('splices_confirmed', False))
            result['map_role'] = (parsed.get('map_role') or '').strip().upper() or None
            result['ft_in'] = (str(parsed.get('ft_in') or '')).strip() or None
            result['ft_out'] = (str(parsed.get('ft_out') or '')).strip() or None
            if result.get('map_role') == 'PONTA':
                result['ft_out'] = None
            # device_type: CAN (bandeja grande) ou OTE (field terminal pequeno)
            dt_raw = (parsed.get('device_type') or 'OTE').strip().upper()
            result['device_type'] = 'CAN' if dt_raw == 'CAN' else 'OTE'
        elif photo_type == 'test':
            try: result['wavelength_nm'] = int(parsed.get('wavelength_nm') or 0) or None
            except: result['wavelength_nm'] = None
            result['wavelength_text'] = str(parsed.get('wavelength_text') or '')[:40] or None
            try: result['power_uw'] = float(parsed.get('power_uw') or 0) or None
            except: result['power_uw'] = None
            try: result['power_dbm'] = float(parsed.get('power_dbm') or 0) or None
            except: result['power_dbm'] = None
            # v146 — conferência do nível: segunda leitura só do dBm/µW e desempate pela potência.
            try:
                _second = read_power_with_ai(image_bytes)
                _final, _status = reconcile_power_reading(
                    result.get('power_dbm'), result.get('power_uw'), _second,
                    third_reader=lambda: read_power_with_ai(image_bytes))
                result['power_dbm_first'] = result.get('power_dbm')
                if _final is not None:
                    result['power_dbm'] = _final
                result['power_check'] = _status
                if result.get('power_uw') is None and _second.get('uw') is not None and _second.get('unit') in (None, 'uw'):
                    result['power_uw'] = _second.get('uw')
            except Exception:
                result['power_check'] = 'conferir'

        return photo_type, result, None

    except Exception as e:
        return 'unknown', {}, f'Erro ao classificar foto: {e}'


def _best_tier_for(count: int, company: str | None, project_id: int | None = None):
    """Retorna o objeto SpliceTier que corresponde ao count, com prioridade projeto > empresa > global."""
    def _best(q):
        tiers = q.all()
        for t in sorted(tiers, key=lambda x: x.min_splices or 0, reverse=True):
            if (t.min_splices or 0) <= count:
                return t
        return None
    if project_id:
        t = _best(SpliceTier.query.filter(SpliceTier.project_id == project_id))
        if t:
            return t
    if company:
        t = _best(SpliceTier.query.filter(SpliceTier.company == company, SpliceTier.project_id.is_(None)))
        if t:
            return t
    return _best(SpliceTier.query.filter(SpliceTier.company.is_(None), SpliceTier.project_id.is_(None)))


def compute_billing_codes(
    splices: int,
    device_name: str,
    company: str | None,
    project_id: int | None = None,
    map_role: str | None = None,
    ribbon_count: int | None = None,
) -> list:
    """Calcula os codigos de cobranca para um lancamento.

    Retorna lista de codigos unicos (ex: ["FS01", "FS15"]).
    Lista vazia se o projeto nao usa codigos.
    """
    codes = []

    # Codigo do dispositivo (enclosure/caixa) — varia por MEIO/PONTA
    dt = _get_device_type(device_name or "", company, project_id)
    if dt:
        role = (map_role or "").strip().upper()
        dev_code = None
        if role == "MEIO" and getattr(dt, "billing_code_meio", None):
            dev_code = dt.billing_code_meio.strip()
        elif role == "PONTA" and getattr(dt, "billing_code_ponta", None):
            dev_code = dt.billing_code_ponta.strip()
        elif getattr(dt, "billing_code", None):
            dev_code = dt.billing_code.strip()
        if dev_code:
            codes.append(dev_code)

    # Codigo de fusoes (por faixa — unico, sem distincao MEIO/PONTA)
    is_rib = dt and bool(getattr(dt, "is_ribbon", False))
    total = int(ribbon_count or 0) if is_rib else int(splices or 0)
    if total > 0:
        tier = _best_tier_for(total, company, project_id)
        if tier and getattr(tier, "code_splice", None):
            code = tier.code_splice.strip()
            if code and code not in codes:
                codes.append(code)

    return codes


def compute_prices(
    splices: int,
    device_name: str,
    company: str | None,
    project_id: int | None = None,
    included_override: int | None = None,
    map_role: str | None = None,
    ribbon_count: int | None = None,
):
    """Calcula preco de fusoes e dispositivo para um lancamento manual.

    - Ribbon: se o dispositivo for ribbon, calcula ribbon_count x ribbon_price_usd.
      Fusoes e valor de dispositivo sao ignorados nesse caso.
    - MEIO/PONTA: included_override tem prioridade sobre a configuracao padrao.
    """
    # --- Ribbon ---
    # price_splices = fitas x valor_por_fita
    # price_device  = valor fixo do enclosure/caixa (value_usd do DeviceType)
    is_rib, ribbon_price = device_is_ribbon(device_name or "", company, project_id)
    if is_rib:
        count = int(ribbon_count or 0)
        price_ribbon = count * ribbon_price
        price_enclosure = device_value_for(device_name or "", company, project_id, map_role=map_role)
        return price_ribbon, price_enclosure, price_ribbon + price_enclosure

    total_splices = int(splices or 0)

    # Fusões inclusas: override do mapa (MEIO/PONTA) > projeto > empresa > padrão
    if included_override is not None:
        included = int(included_override or 0)
    else:
        included = int(included_splices_for(company, project_id) or 0)

    included = max(included, 0)

    # Só cobra o que ultrapassar as inclusas
    charge = max(total_splices - included, 0)

    # A faixa de preço é escolhida pelo TOTAL de fusões, não apenas as cobradas
    price_per_splice = tier_price_for(total_splices, company, project_id) if charge > 0 else 0.0
    price_splices = charge * price_per_splice

    # Valor do dispositivo
    price_device = device_value_for(device_name or "", company, project_id, map_role=map_role)

    return price_splices, price_device, price_splices + price_device





# --------- Decorators ---------

def admin_required(f):
    @wraps(f)
    @login_required
    def wrapper(*args, **kwargs):
        if not getattr(current_user, "is_admin", False):
            flash("Apenas o administrador pode acessar essa área.", "danger")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return wrapper

# ───────────────────────── v173: histórico de acesso e ações (só admin) ─────────────────────────
_AUDIT_LABELS = {
    "/record/<int:rid>/delete": "Apagou caixa",
    "/api/records/<int:record_id>/delete-from-map": "Apagou caixa",
    "/maps/<int:map_id>/delete": "Apagou mapa",
    "/api/records/<int:record_id>/update-from-map": "Editou caixa",
    "/api/records/<int:record_id>/set-placed": "Lançou caixa",
    "/api/records/<int:record_id>/unset-placed": "Desmarcou caixa",
    "/api/maps/<int:map_id>/add-record": "Criou caixa",
    "/record/<int:rid>/photos": "Enviou foto",
    "/record/<int:record_id>/photos": "Enviou foto",
    "/users": "Mudou usuários",
    "/users/<int:uid>/delete": "Apagou usuário",
    "/users/<int:uid>/toggle_active": "Ativou/desativou usuário",
    "/users/<int:uid>/toggle_montagem": "Mudou usuário",
    "/users/<int:uid>/construcao-acesso": "Mudou acesso construção",
    "/api/maps/<int:map_id>/fiber-flags/add": "Marcou fibra errada",
    "/api/fiber-flags/<int:fid>/resolve": "Resolveu fibra errada",
    "/api/maps/<int:map_id>/bulk-info": "Atualizou fibras",
    "/api/cables/<int:sid>/delete": "Apagou trecho de cabo",
    "/api/maps/<int:map_id>/cables/status-bulk": "Marcou cabo passado",
    "/api/maps/<int:map_id>/cables/add": "Criou trecho de cabo",
    "/invoice/<int:iid>/delete": "Apagou invoice",
    "/payroll/<int:pid>/delete": "Apagou payroll",
    "/settings/company/<int:cid>/delete": "Apagou empresa",
    "/settings/device/<int:did>/delete": "Apagou dispositivo",
}

def _audit(action, detail="", user=None):
    """Grava uma linha no histórico. Nunca lança erro (não pode quebrar a requisição)."""
    try:
        u = user if user is not None else current_user
        uid = getattr(u, "id", None)
        uname = getattr(u, "username", None)
        ip = (request.headers.get("X-Forwarded-For", "") or request.remote_addr or "").split(",")[0].strip()
        db.session.add(AuditLog(user_id=uid, username=uname, action=action[:60],
                                detail=(detail or "")[:300], ip=ip[:60]))
        db.session.commit()
    except Exception:
        try: db.session.rollback()
        except Exception: pass

def _audit_detail(view_args):
    if not view_args:
        return ""
    parts = []
    for k in ("map_id", "record_id", "rid", "sid", "fid", "uid", "iid", "pid", "cid", "did"):
        if k in view_args:
            nome = {"map_id": "mapa", "record_id": "caixa", "rid": "caixa", "sid": "trecho",
                    "fid": "flag", "uid": "usuário", "iid": "invoice", "pid": "payroll",
                    "cid": "empresa", "did": "dispositivo"}[k]
            parts.append(f"{nome} {view_args[k]}")
    return ", ".join(parts)

@app.after_request
def _audit_after(response):
    try:
        if (request.method == "POST" and getattr(current_user, "is_authenticated", False)
                and response.status_code < 400 and request.url_rule is not None):
            label = _AUDIT_LABELS.get(request.url_rule.rule)
            if label:
                _audit(label, _audit_detail(request.view_args))
    except Exception:
        pass
    # v185 — não cachear o mapa nem os JS da etiqueta (iPad pegava versão antiga)
    try:
        ct = response.content_type or ""
        path = request.path or ""
        if request.endpoint == "static" and response.status_code in (200, 304):
            # v215 — com a versão certa no endereço, o aparelho guarda a cópia; arquivo mudou = endereço novo
            fn = (request.view_args or {}).get("filename") or ""
            if fn.startswith("fonts/") or (request.args.get("h") and request.args.get("h") == _static_hash(fn)):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        elif ("text/html" in ct) or path.endswith(".js") or "/view" in path:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
    except Exception:
        pass
    return response


def _safe_next(url):
    """Aceita só redirecionamento interno (ex.: /settings/company/5). Evita redirecionar para outro site."""
    url = (url or "").strip()
    if url.startswith("/") and not url.startswith("//") and "\\" not in url:
        return url
    return None

# --------- App de celular (PWA): arquivos na raiz do site ---------
@app.route("/sw.js")
def pwa_service_worker():
    resp = make_response(send_file(os.path.join(app.static_folder, "sw.js"), mimetype="application/javascript"))
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.webmanifest")
def pwa_manifest():
    resp = make_response(send_file(os.path.join(app.static_folder, "manifest.webmanifest"),
                                   mimetype="application/manifest+json"))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def pwa_apple_icon():
    return send_file(os.path.join(app.static_folder, "icons", "apple-touch-icon.png"), mimetype="image/png")


@app.route("/favicon.ico")
def pwa_favicon():
    return send_file(os.path.join(app.static_folder, "icons", "icon-32.png"), mimetype="image/png")


# --------- v158: dono de empresa não vê quem fez a caixa ---------
def _hide_people():
    """True quando o usuário logado é dono de empresa (cliente) e não admin/master.
    Nesse caso escondemos nomes de splicer / quem subiu / quem montou."""
    try:
        if not current_user.is_authenticated:
            return False
        if getattr(current_user, "is_admin", False) or getattr(current_user, "is_master_owner", False):
            return False
        return bool(getattr(current_user, "is_company_owner", False)) or bool(getattr(current_user, "is_construcao", False))
    except Exception:
        return False


def _is_construcao_only(user=None) -> bool:
    u = user or current_user
    try:
        return bool(getattr(u, "is_authenticated", False)) and bool(getattr(u, "is_construcao", False)) \
            and not bool(getattr(u, "is_admin", False))
    except Exception:
        return False


def _cons_allowed_map_ids(user=None):
    """Mapas que o usuário da Construção pode ver (empresa inteira + mapas escolhidos)."""
    u = user or current_user
    rows = ConsAccess.query.filter_by(user_id=u.id).all()
    ids = {r.map_id for r in rows if r.map_id}
    comps = {r.company for r in rows if r.company and not r.map_id}
    if comps:
        ids |= {m.id for m in CompanyMap.query.filter(CompanyMap.company.in_(list(comps))).all()}
    return ids


_CONSTRUCAO_ALLOWED_ENDPOINTS = {
    "my_maps", "map_view", "api_map_records", "logout", "login", "static", "escolher_visual",
    "pwa_service_worker", "pwa_manifest", "pwa_apple_icon", "pwa_favicon",
    "api_map_cables", "api_cable_status", "api_cable_add", "api_cable_status_bulk",
}


@app.before_request
def _construcao_access_guard():
    try:
        if not _is_construcao_only():
            return None
    except Exception:
        return None
    ep = request.endpoint or ""
    if ep in _CONSTRUCAO_ALLOWED_ENDPOINTS:
        return None
    if request.method == "GET" and not request.path.startswith("/api/"):
        return redirect(url_for("my_maps"))
    abort(403)


@app.context_processor
def _inject_hide_people():
    return {"hide_splicer": _hide_people(), "is_cons": _is_construcao_only()}


# --------- v212: painel inicial (visual novo) ---------
def _hoje_local() -> date:
    """Data de hoje na Flórida (o servidor roda em UTC)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        return (datetime.utcnow() - timedelta(hours=5)).date()


def _producao_cond():
    """Mesmo critério da tela Produção: caixa que já virou lançamento."""
    return ((Record.splices > 0) | (Record.total_usd > 0) | (Record.price_device_usd > 0)
            | (Record.price_splices_usd > 0) | (Record.ribbon_count.isnot(None)))


@app.route("/inicio")
@login_required
def inicio():
    """Resumo do dia a dia. Somente leitura: não grava nada."""
    adm = bool(getattr(current_user, "is_admin", False))
    if not _ui_novo() or (not adm and getattr(current_user, "is_company_owner", False)):
        return redirect(url_for("index"))
    eu = getattr(current_user, "splicer_name", None) or current_user.username
    hoje = _hoje_local()
    dom = hoje - timedelta(days=(hoje.weekday() + 1) % 7)      # semana de domingo a sábado
    ini = dom - timedelta(weeks=7)
    dt = lambda d: datetime(d.year, d.month, d.day)

    # produção por semana (caixas + horas)
    semanas = [dict(ini=ini + timedelta(weeks=i), fim=ini + timedelta(weeks=i, days=6), n=0, v=0.0) for i in range(8)]
    rq = db.session.query(Record.created_date, Record.total_usd).filter(
        _producao_cond(), Record.created_date >= dt(ini), Record.created_date < dt(dom + timedelta(days=7)))
    hq = db.session.query(HourRecord.created_date, HourRecord.total_usd).filter(
        HourRecord.created_date >= dt(ini), HourRecord.created_date < dt(dom + timedelta(days=7)))
    if not adm:
        rq, hq = rq.filter(Record.splicer == eu), hq.filter(HourRecord.splicer == eu)
    for d, v in rq.all() + hq.all():
        w = semanas[(d.date() - ini).days // 7]
        w["n"] += 1
        w["v"] += float(v or 0)

    # mapas ativos: mesmas contas da tela do mapa (só caixas com coordenada)
    mq = CompanyMap.query.filter(or_(CompanyMap.is_active.is_(None), CompanyMap.is_active == True))
    if not adm:
        mq = mq.filter(or_(~CompanyMap.allowed_splicers.any(), CompanyMap.allowed_splicers.any(id=current_user.id)))
    tipo = func.upper(func.trim(func.coalesce(Record.type, "")))
    testavel = ~(tipo.in_(["S", "SPLITTER", "D", "BS"]) | tipo.like("CAN%"))
    soma = lambda c: func.sum(case((c, 1), else_=0))
    cont = {(m, c): r for m, c, *r in db.session.query(
        Record.map, Record.company, func.count(Record.id), soma(_producao_cond()), soma(Record.is_placed.is_(True)),
        soma(testavel), soma(testavel & Record.test_done.is_(True)))
        .filter(Record.latitude.isnot(None), Record.longitude.isnot(None)).group_by(Record.map, Record.company).all()}
    mapas = []
    for m in mq.order_by(CompanyMap.company, CompanyMap.name).all():
        t, f, sb, tt, td = [int(x or 0) for x in cont.get((m.name, m.company), (0, 0, 0, 0, 0))]
        if t:
            mapas.append(dict(id=m.id, nome=m.name, empresa=m.company, total=t, feitas=f, subidas=sb, testaveis=tt, testadas=td))

    ctx = dict(adm=adm, hoje=hoje, semanas=semanas, mapas=mapas,
               ver_valor=adm or bool(getattr(current_user, "can_view_values", True)))
    if adm:
        # invoices pendentes; avisa quando duas têm a mesma empresa, o mesmo total e períodos que se cruzam
        pend = Invoice.query.options(db.load_only(Invoice.number, Invoice.company, Invoice.start_date, Invoice.end_date,
                                                  Invoice.total_usd, Invoice.created_at, Invoice.status)) \
            .filter(Invoice.status != "paid").order_by(Invoice.created_at).all()
        rep = []
        for i, a in enumerate(pend):
            for b in pend[i + 1:]:
                if (_same_company(a.company, b.company) and abs((a.total_usd or 0) - (b.total_usd or 0)) < 0.005
                        and a.start_date and a.end_date and b.start_date and b.end_date
                        and a.start_date <= b.end_date and b.start_date <= a.end_date):
                    rep.append((a, b))
        # produção dos últimos 60 dias (sem a semana atual) fora do período de qualquer invoice da empresa
        coberto = {}
        for c, x, y in db.session.query(Invoice.company, Invoice.start_date, Invoice.end_date).all():
            coberto.setdefault(c, []).append((x or date.min, y or date.max))
        fora = {}
        lim = (dt(hoje - timedelta(days=60)), dt(dom))
        for c, d, v in (db.session.query(Record.company, Record.created_date, Record.total_usd)
                        .filter(Record.total_usd > 0, Record.created_date >= lim[0], Record.created_date < lim[1]).all()
                        + db.session.query(HourRecord.company, HourRecord.created_date, HourRecord.total_usd)
                        .filter(HourRecord.total_usd > 0, HourRecord.created_date >= lim[0], HourRecord.created_date < lim[1]).all()):
            dd = d.date()
            if any(x <= dd <= y for x, y in coberto.get(c, [])):
                continue
            w = dd - timedelta(days=(dd.weekday() + 1) % 7)
            k = fora.setdefault((c or "", w), dict(empresa=c or "", ini=dd, fim=dd, n=0, v=0.0))
            k["ini"], k["fim"], k["n"], k["v"] = min(k["ini"], dd), max(k["fim"], dd), k["n"] + 1, k["v"] + float(v or 0)
        pq = db.session.query(func.count(Payroll.id), func.sum(func.coalesce(Payroll.splicer_cost_usd, Payroll.total_amount_usd)),
                              func.min(Payroll.due_date)).filter(Payroll.status == "pending").one()
        flags = db.session.query(CompanyMap.id, CompanyMap.name, func.count(FiberFlag.id)).join(
            FiberFlag, FiberFlag.map_id == CompanyMap.id).filter(FiberFlag.resolved_at.is_(None)).group_by(CompanyMap.id, CompanyMap.name).all()
        ctx.update(pend=pend, pend_v=sum(float(i.total_usd or 0) for i in pend), rep=rep,
                   fora=sorted(fora.values(), key=lambda k: k["ini"], reverse=True), fora_v=sum(k["v"] for k in fora.values()),
                   pay_n=int(pq[0] or 0), pay_v=float(pq[1] or 0), pay_d=pq[2], flags=flags,
                   sem_splitter=Record.query.filter(Record.missing_splitter.isnot(None), Record.missing_splitter != "").count())
    return render_template("inicio.html", **ctx)


# --------- Rotas ---------
@app.route("/", methods=["GET", "POST"])
@login_required
def index():
    # Importar planilha foi removido do sistema; qualquer POST apenas mostra aviso.
    if request.method == "POST":
        flash("A importação de planilha foi desativada neste sistema.", "warning")
        return redirect(url_for("index"))
    # v212: o app instalado no celular abre em /?source=app
    if request.args.get("source") == "app" and len(request.args) == 1 and _ui_novo():
        return redirect(url_for("inicio"))

    # filtros vindos da URL
    company_filter = request.args.get("company") or None
    splicer_filter = request.args.get("splicer") or None
    map_filter = request.args.get("map") or None
    device_filter = request.args.get("device") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    # base da consulta
    query = Record.query

    # regras de visibilidade por tipo de usuário
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)
    enforced_splicer = None

    if is_admin:
        # Admin enxerga todos os registros, sem restrição adicional.
        pass
    elif is_owner:
        # Dono de empresa enxerga todos os registros da PRÓPRIA empresa.
        owner_company = getattr(current_user, "company_name", None)
        if owner_company:
            company_filter = owner_company
            # ignoramos qualquer empresa passada manualmente na URL
    else:
        # Splicer normal vê apenas os lançamentos feitos por ele mesmo.
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        query = query.filter(Record.splicer == enforced_splicer)
        # evita que tente filtrar manualmente outro splicer pela URL
        splicer_filter = None

    # filtros principais
    if company_filter:
        query = query.filter(Record.company == company_filter)
    if splicer_filter and (is_admin or is_owner) and not _hide_people():
        # apenas admin / dono de empresa podem filtrar por outro splicer
        query = query.filter(Record.splicer == splicer_filter)
    if map_filter:
        query = query.filter(Record.map.ilike(f"%{map_filter}%"))
    if device_filter:
        query = query.filter(Record.device.ilike(f"%{device_filter}%"))

    # filtros por data
    if start_raw:
        try:
            start_dt = datetime.fromisoformat(start_raw)
            query = query.filter(Record.created_date >= start_dt)
        except ValueError:
            pass
    if end_raw:
        try:
            end_dt = datetime.fromisoformat(end_raw)
            query = query.filter(Record.created_date < end_dt + timedelta(days=1))
        except ValueError:
            pass

    # Oculta dispositivos importados do KMZ que ainda não tiveram lançamento (splicer/splices)
    query = query.filter((Record.splices > 0) | (Record.total_usd > 0) | (Record.price_device_usd > 0) | (Record.price_splices_usd > 0) | (Record.ribbon_count.isnot(None)))

    # v215: aqui só o necessário para contar, somar e ordenar; as caixas completas vêm depois, só as da página
    leves = query.order_by(Record.created_date.desc().nullslast(), Record.id.desc()) \
        .with_entities(Record.id, Record.created_date, Record.total_usd).all()

    # Busca lançamentos de horas com os mesmos filtros e adiciona à lista
    hq = HourRecord.query
    if is_admin:
        pass
    elif is_owner:
        owner_company = getattr(current_user, "company_name", None)
        if owner_company:
            hq = hq.filter(HourRecord.company == owner_company)
    else:
        hq = hq.filter(HourRecord.splicer == enforced_splicer)
    if company_filter:
        hq = hq.filter(HourRecord.company == company_filter)
    if splicer_filter and (is_admin or is_owner):
        hq = hq.filter(HourRecord.splicer == splicer_filter)
    if map_filter:
        hq = hq.filter(HourRecord.map_name.ilike(f"%{map_filter}%"))
    if device_filter:   # v211: buscar uma caixa não traz mais todas as horas junto
        hq = hq.filter(HourRecord.description.ilike(f"%{device_filter}%"))
    if start_raw:
        try:
            hq = hq.filter(HourRecord.created_date >= datetime.fromisoformat(start_raw))
        except ValueError:
            pass
    if end_raw:
        try:
            hq = hq.filter(HourRecord.created_date < datetime.fromisoformat(end_raw) + timedelta(days=1))
        except ValueError:
            pass
    hour_records = hq.order_by(HourRecord.created_date.desc().nullslast()).all()

    # Cria objetos compatíveis com o template para os lançamentos de horas
    class HourRow:
        """Wrapper para HourRecord compatível com o template de Record."""
        is_hour_record = True
        def __init__(self, hr):
            self.id = hr.id
            self.map = hr.map_name or "-"
            self.type = "HORAS"
            self.device = f"{hr.hours}h — {hr.description or ''}"
            self.splicer = hr.splicer
            self.company = hr.company
            self.project_id = hr.project_id
            self.created_date = hr.created_date
            self.splices = None
            self.ribbon_count = None
            self.map_role = None
            self.billing_codes_json = f'["{hr.billing_code}"]' if hr.billing_code else None
            self.price_splices_usd = hr.total_usd  # exibe no campo fusões
            self.price_device_usd = 0.0
            self.total_usd = hr.total_usd
            self.photos = []
            self.can_view_values = True
            self.is_placed = False
            self.test_done = False
            self._hr = hr  # referência original

    hour_rows = [HourRow(hr) for hr in hour_records]

    # Mescla e ordena por data
    all_rows = list(leves) + hour_rows
    all_rows.sort(key=lambda r: (r.created_date or datetime.min), reverse=True)

    total_rows = len(all_rows)
    total_amount = sum((r.total_usd or 0) for r in all_rows)  # total SEMPRE de todos os registros filtrados

    # Paginação: a tela mostra 100 por vez (antes montava os 1000+ registros e fotos de uma vez).
    # Exportações (PDF/Excel/Invoice/ZIP) continuam usando TODOS os registros do filtro.
    PER_PAGE = 100
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    total_pages = max(1, (total_rows + PER_PAGE - 1) // PER_PAGE)
    page = min(page, total_pages)
    page_start = (page - 1) * PER_PAGE
    records = all_rows[page_start:page_start + PER_PAGE]
    ids_pag = [r.id for r in records if not isinstance(r, HourRow)]
    cheias = {r.id: r for r in Record.query.options(selectinload(Record.photos)).filter(Record.id.in_(ids_pag)).all()} if ids_pag else {}
    records = [r if isinstance(r, HourRow) else cheias[r.id] for r in records if isinstance(r, HourRow) or r.id in cheias]
    page_first = page_start + 1 if total_rows else 0
    page_last = page_start + len(records)

    companies = [c.name for c in CompanyConfig.query.order_by(CompanyConfig.name).all()]
    companies_from_records = {
        c for (c,) in db.session.query(Record.company).distinct().all() if c
    }
    all_companies = sorted(set(companies) | companies_from_records)

    # lista de splicers / usuários cadastrados (para o filtro)
    splicers_from_records = {
        s for (s,) in db.session.query(Record.splicer).distinct().all() if s
    }
    splicers_from_users = {
        (u.splicer_name or u.username)
        for u in User.query.all()
        if (u.splicer_name or u.username)
    }
    all_splicers = sorted(splicers_from_records | splicers_from_users)

    # Para usuários normais, o dropdown DEVE mostrar só ele mesmo.
    # Para dono de empresa, mantemos a lista completa (pode filtrar por qualquer splicer da empresa).
    if not is_admin:
        if enforced_splicer:
            all_splicers = [enforced_splicer]
            splicer_filter = enforced_splicer


    # Mapas que o usuário tem permissão para EDITAR (apenas para splicer comum).
    editable_maps = []
    if is_admin:
        # admin edita tudo; o template ignora esta lista nesse caso
        editable_maps = []
    elif not is_owner:
        try:
            editable_maps = [m.name for m in getattr(current_user, "maps_with_access", [])]
        except Exception:
            editable_maps = []
    map_options = []
    if _ui_novo():
        mq = db.session.query(Record.map).distinct().filter(Record.map.isnot(None), Record.map != "")
        if enforced_splicer:
            mq = mq.filter(Record.splicer == enforced_splicer)
        if company_filter:
            mq = mq.filter(Record.company == company_filter)
        map_options = sorted({m for (m,) in mq.all()} | ({map_filter} if map_filter else set()))
    return render_template(
        "index_novo.html" if _ui_novo() else "index.html",
        map_options=map_options,
        so_celular=bool(re.search(r"iPhone|iPod|Android.+Mobile", request.user_agent.string or "")),
        records=records,
        total_rows=total_rows,
        total_amount=total_amount,
        companies=all_companies,
        splicers=all_splicers,
        company_filter=company_filter or "",
        splicer_filter=splicer_filter or "",
        map_filter=map_filter or "",
        device_filter=device_filter or "",
        start=start_raw or "",
        end=end_raw or "",
        editable_maps=editable_maps,
        can_view_values=is_admin or getattr(current_user, 'can_view_values', True),
        page=page,
        total_pages=total_pages,
        page_first=page_first,
        page_last=page_last,
    )

def build_filtered_record_query_from_request():
    """Reaproveita os filtros da tela principal para buscar os registros."""
    company_filter = request.args.get("company") or None
    map_filter = request.args.get("map") or None
    device_filter = request.args.get("device") or None
    splicer_filter = request.args.get("splicer") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    query = Record.query

    # Restrições de visibilidade por tipo de usuário
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)

    if is_admin:
        # Admin enxerga todos os registros; os filtros são aplicados mais abaixo.
        pass
    elif is_owner:
        # Dono de empresa enxerga todos os registros da própria empresa.
        # Ignoramos o filtro de empresa vindo da URL, se houver.
        owner_company = _current_user_company_name()
        if owner_company:
            company_filter = owner_company
    else:
        # Splicer comum: sempre vê apenas os próprios registros.
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        query = query.filter(Record.splicer == enforced_splicer)
        # Evita que o splicer tente ver registros de outra pessoa via URL.
        splicer_filter = None

    # Filtros por campos principais
    if company_filter:
        query = query.filter(Record.company == company_filter)
    if map_filter:
        query = query.filter(Record.map.ilike(f"%{map_filter}%"))      # v209: igual à tela
    if device_filter:
        query = query.filter(Record.device.ilike(f"%{device_filter}%"))

    # Filtro de splicer (somente admin ou dono de empresa)
    if splicer_filter and (is_admin or is_owner) and not _hide_people():
        query = query.filter(Record.splicer == splicer_filter)

    # Filtro por datas
    # OBS: o modelo Record não possui coluna "date". A data usada no sistema é "created_date" (ou "created_at" como fallback).
    record_day = func.date(func.coalesce(Record.created_date, Record.created_at))

    if start_raw:
        try:
            start_date = datetime.strptime(start_raw, "%Y-%m-%d").date()
            query = query.filter(record_day >= start_date)
        except ValueError:
            pass

    if end_raw:
        try:
            end_date = datetime.strptime(end_raw, "%Y-%m-%d").date()
            query = query.filter(record_day <= end_date)
        except ValueError:
            pass

    # Oculta dispositivos importados do KMZ que ainda não viraram produção
    query = query.filter((Record.splices > 0) | (Record.total_usd > 0) | (Record.price_device_usd > 0) | (Record.price_splices_usd > 0) | (Record.ribbon_count.isnot(None)))

    return query


@app.route("/photo/<int:photo_id>")
@login_required
def photo_file(photo_id: int):
    """Retorna o binário de uma foto salva em RecordPhoto.

    Performance:
    - suporte a thumbnail via ?size=thumb
    - cache agressivo (as fotos são imutáveis por ID)
    - suporta fotos antigas no banco (BLOB) e novas no R2 (r2_key)
    """
    photo = RecordPhoto.query.get_or_404(photo_id)
    ensure_record_access(photo.record)

    want_thumb = (request.args.get("size") == "thumb")

    # ETag leve (não faz md5 do arquivo inteiro)
    etag = f'W/"{photo.id}-{"t" if want_thumb else "o"}-{photo.r2_thumb_key or ""}-{photo.r2_key or ""}-{photo.size_bytes or 0}"'
    if request.headers.get("If-None-Match") == etag:
        resp = make_response("", 304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return resp

    def get_original_bytes() -> tuple[bytes, str]:
        if getattr(photo, "data", None) and len(photo.data) > 0:
            return photo.data, (photo.content_type or "image/jpeg")
        if getattr(photo, "r2_key", None) and r2_enabled():
            try:
                b = r2_get_bytes(photo.r2_key)
                return b, (photo.content_type or "application/octet-stream")
            except Exception:
                pass
        return b"", (photo.content_type or "application/octet-stream")

    blob = b""
    mimetype = "application/octet-stream"

    if want_thumb:
        # 1) thumb no banco
        if getattr(photo, "thumb_data", None):
            blob = photo.thumb_data
            mimetype = photo.thumb_content_type or "image/jpeg"
        # 2) thumb no R2
        elif getattr(photo, "r2_thumb_key", None) and r2_enabled():
            try:
                blob = r2_get_bytes(photo.r2_thumb_key)
                mimetype = "image/jpeg"
            except Exception:
                blob = b""
        # 3) gerar thumb sob demanda (uma vez) e salvar
        if not blob:
            orig, _ct = get_original_bytes()
            if orig:
                try:
                    # gera thumb pequeno (rápido)
                    img = Image.open(BytesIO(orig))
                    img = ImageOps.exif_transpose(img)
                    img.thumbnail((420, 420))
                    out = BytesIO()
                    img.save(out, format="JPEG", quality=70, optimize=True, progressive=True)
                    thumb_bytes = out.getvalue()

                    if getattr(photo, "r2_key", None) and r2_enabled():
                        tkey = photo.r2_thumb_key or (photo.r2_key + ".thumb.jpg")
                        r2_put_bytes(tkey, thumb_bytes, content_type="image/jpeg")
                        photo.r2_thumb_key = tkey
                    else:
                        photo.thumb_data = thumb_bytes
                        photo.thumb_content_type = "image/jpeg"

                    db.session.commit()

                    blob = thumb_bytes
                    mimetype = "image/jpeg"
                except Exception:
                    db.session.rollback()

        if not blob:
            # fallback: retorna original
            blob, mimetype = get_original_bytes()
    else:
        blob, mimetype = get_original_bytes()

    resp = send_file(
        BytesIO(blob),
        mimetype=mimetype,
        as_attachment=False,
        download_name=photo.filename,
        conditional=True,
    )
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


    resp = send_file(
        BytesIO(blob),
        mimetype=mimetype,
        as_attachment=False,
        download_name=photo.filename,
        conditional=True,
    )
    if etag:
        resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp



@app.route("/photo_thumb/<int:pid>")
@login_required
def photo_thumb(pid: int):
    """
    Rota legada para thumbnails de foto.

    Alguns templates antigos ainda chamam url_for('photo_thumb', pid=...).
    Para manter compatibilidade e evitar BuildError, essa rota apenas
    reutiliza a lógica de `photo_file` com size=thumb.
    """
    return redirect(url_for("photo_file", photo_id=pid, size="thumb"))

@app.route("/record/<int:rid>/photos", methods=["POST"])
@login_required
def record_add_photos(rid: int):
    """Anexa fotos a um lançamento já criado.
    Usado pelo modo rápido: salva o lançamento primeiro e sobe as fotos depois.
    """
    rec = Record.query.get_or_404(rid)

    # Permissões básicas: splicer só mexe nos próprios registros (admin pode tudo)
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_owner", False))
    if not is_admin:
        # se não for admin/dono, deve ser o mesmo splicer
        current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
        if (rec.splicer or "") != current_splicer:
            abort(403)

    files = request.files.getlist("photos")
    created = []
    if files:
        for f in files[:5]:

            if not f or not f.filename:
                continue

            # Performance + NOLOSS:
            # 1) Always store *optimized* bytes in Postgres (fast + guarantees we never lose the photo).
            # 2) If R2 is configured, upload to R2 in a background thread and then set r2_key.
            filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
            if not data:
                continue

            photo = RecordPhoto(
                record_id=rec.id,
                filename=filename,
                content_type=content_type,
                data=data if data else b"",  # NOT NULL constraint
                thumb_data=thumb_data,
                thumb_content_type=thumb_ct,
                r2_key=None,
                r2_thumb_key=None,
                size_bytes=int(len(data) if data else 0),
            )

            db.session.add(photo)
            db.session.flush()

            if r2_enabled() and data:
                try:
                    key = r2_key_for_record_photo(rec.id, filename)
                    thumb_key = key + ".thumb.jpg" if thumb_data else None
                    enqueue_r2_upload(int(photo.id), key, data, content_type, thumb_key=thumb_key, thumb_bytes=thumb_data, thumb_content_type=thumb_ct)
                except Exception as e:
                    print(f"[R2] Failed to enqueue upload for photo id={getattr(photo,'id',None)}: {e}")
                    traceback.print_exc()

            created.append(int(photo.id))
        db.session.commit()

    return jsonify({"ok": True, "photo_ids": created, "record_id": int(rec.id)})

@app.route("/photos_filtered_zip")
@login_required
def photos_filtered_zip():
    """Gera um .zip com TODAS as fotos dos registros filtrados na tela principal."""

    query = build_filtered_record_query_from_request()
    records = query.all()

    if not records:
        flash("Nenhum registro encontrado para gerar o .zip de fotos.", "warning")
        return redirect(request.referrer or url_for("index"))

    record_ids = [r.id for r in records]
    photos = RecordPhoto.query.filter(RecordPhoto.record_id.in_(record_ids)).all()

    if not photos:
        flash("Nenhuma foto encontrada para os filtros selecionados.", "warning")
        return redirect(request.referrer or url_for("index"))

    mem = BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        rec_by_id = {r.id: r for r in records}
        for photo in photos:
            rec = rec_by_id.get(photo.record_id)
            company_part = (rec.company or "SEM_EMPRESA").replace("/", "-") if rec else "SEM_EMPRESA"
            map_part = (rec.map or "SEM_MAP").replace("/", "-") if rec else "SEM_MAP"
            device_part = (rec.device or f"ID-{photo.record_id}").replace("/", "-") if rec else f"ID-{photo.record_id}"
            safe_filename = photo.filename or f"foto_{photo.id}.jpg"
            zip_path = f"{company_part}/{map_part}/{device_part}/ID-{photo.record_id}_PH-{photo.id}_{safe_filename}"
            try:
                payload = None
                # Prefer DB data when present; if cleared after R2 upload, fetch from R2.
                if photo.data:
                    payload = bytes(photo.data)
                elif getattr(photo, "r2_key", None):
                    payload = r2_get_bytes(photo.r2_key)

                # Guarantee bytes
                if hasattr(payload, "read"):
                    payload = payload.read()
                if isinstance(payload, str):
                    payload = payload.encode("utf-8", errors="ignore")
                if payload is None:
                    current_app.logger.warning(
                        f"[ZIP] Missing payload for photo id={photo.id} record_id={photo.record_id} r2_key={getattr(photo,'r2_key',None)}"
                    )
                    continue
                if not isinstance(payload, (bytes, bytearray)):
                    try:
                        payload = bytes(payload)
                    except Exception:
                        payload = str(payload).encode("utf-8", errors="ignore")

                if len(payload) == 0:
                    current_app.logger.warning(
                        f"[ZIP] Empty payload for photo id={photo.id} record_id={photo.record_id} r2_key={getattr(photo,'r2_key',None)}"
                    )
                    continue

                zf.writestr(zip_path, payload)
            except Exception as e:
                current_app.logger.exception(f"[ZIP] Failed to add photo id={photo.id} to zip: {e}")
                continue
            except Exception as e:
                current_app.logger.exception(f"[ZIP] Failed to add photo id={photo.id} to zip: {e}")
                continue

    mem.seek(0)
    return send_file(
        mem,
        mimetype="application/zip",
        as_attachment=True,
        download_name="fotos_filtradas.zip",
    )




@app.route("/record/<int:rid>/photos_zip")
@login_required
def record_photos_zip(rid):
    """Gera um .zip com TODAS as fotos de um único lançamento (record).

    IMPORTANT: when CLEAR_DB_AFTER_R2=1 the binary data may have been cleared from Postgres.
    In that case, we fetch the original bytes from Cloudflare R2 using photo.r2_key.
    """
    record = Record.query.get_or_404(rid)
    ensure_record_access(record)

    photos = (
        db.session.query(RecordPhoto)
        .filter(RecordPhoto.record_id == rid)
        .order_by(RecordPhoto.created_at.asc())
        .all()
    )

    if not photos:
        flash("Este dispositivo não possui fotos para download.", "warning")
        return redirect(request.referrer or url_for("index"))

    mem = BytesIO()
    skipped = 0
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        for photo in photos:
            safe_filename = photo.filename or f"foto_{photo.id}.jpg"
            device_part = (record.device or f"ID-{record.id}").replace("/", "-")
            zip_path = f"{device_part}/ID-{record.id}_PH-{photo.id}_{safe_filename}"

            payload = b""
            try:
                if photo.data and isinstance(photo.data, (bytes, bytearray)) and len(photo.data) > 10:
                    payload = bytes(photo.data)
                elif getattr(photo, "r2_key", None):
                    payload = r2_get_bytes(photo.r2_key)
            except Exception as e:
                print(f"[ZIP] Failed to fetch photo id={photo.id} r2_key={getattr(photo,'r2_key',None)}: {e}")
                traceback.print_exc()
                payload = b""

            # Avoid writing empty/invalid files into the zip
            if not payload or len(payload) < 10:
                skipped += 1
                continue

            zf.writestr(zip_path, payload)

    mem.seek(0)
    ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    zip_name = f"fotos_dispositivo_{(record.device or record.id)}_{ts}.zip"

    if skipped and len(photos) == skipped:
        flash("Não foi possível montar o ZIP (fotos vazias). Verifique R2 e r2_key.", "danger")

    return send_file(
        mem,
        mimetype="application/zip",
        as_attachment=True,
        download_name=zip_name,
    )


def _parse_can_cables_from_form(form):
    raw_count = (form.get("can_cable_count") or "").strip()
    try:
        count = max(0, int(raw_count or 0))
    except Exception:
        count = 0

    cables = []
    for i in range(1, count + 1):
        name = (form.get(f"can_cable_{i}_name") or f"Cabo {i}").strip() or f"Cabo {i}"
        ft_in = (form.get(f"can_cable_{i}_ft_in") or "").strip()
        ft_out = (form.get(f"can_cable_{i}_ft_out") or "").strip()
        cables.append({"name": name, "ft_in": ft_in, "ft_out": ft_out})
    return count, cables


def _record_ft_lines(rec):
    lines = []
    if (rec.type or "").strip().upper().startswith("CAN"):
        try:
            cables = json.loads(rec.can_cables_json or "[]") if rec.can_cables_json else []
        except Exception:
            cables = []
        for idx, c in enumerate(cables, start=1):
            cname = (c.get("name") or f"Cabo {idx}").strip() or f"Cabo {idx}"
            cin = (c.get("ft_in") or "").strip()
            cout = (c.get("ft_out") or "").strip()
            part = f"{cname}: IN {cin or '-'} | OUT {cout or '-'}"
            lines.append(part)
    else:
        if (rec.ft_in or "").strip() or (rec.ft_out or "").strip():
            lines.append(f"FT IN: {(rec.ft_in or '-').strip() or '-'}")
            lines.append(f"FT OUT: {(rec.ft_out or '-').strip() or '-'}")
    return lines


@app.route("/entry", methods=["GET", "POST"])
@login_required
def entry():
    """Lançamento manual de produção (uma linha por vez).

    Para splicer: modo rápido (não escolhe projeto). O sistema deriva o projeto pelo mapa.
    """
    # Dono de empresa (company_owner) tem acesso apenas para visualização.
    # Ele não pode lançar produção manualmente. Se tentar acessar /entry,
    # redirecionamos para a tela principal.
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Dono de empresa só pode visualizar. Utilize um usuário splicer para lançar produção.", "danger")
        return redirect(url_for("index"))

    companies = [c.name for c in CompanyConfig.query.order_by(CompanyConfig.name).all()]

    # Modo rápido (padrão): não escolhe projeto. O sistema deriva o projeto pelo mapa.
    # Para ADMIN, se quiser o modo completo (com seleção de projeto), use /entry?full=1
    full_mode = bool(getattr(current_user, "is_admin", False)) and (request.args.get("full") == "1")
    is_splicer = not full_mode
    entry_url = url_for('entry', full='1') if full_mode else url_for('entry')

    # Permite reset do "modo rápido" (opcional)
    if request.method == "GET" and request.args.get("reset") == "1":
        for k in ("entry_company", "entry_map_id", "entry_map_role", "entry_type"):
            session.pop(k, None)

    projects_by_company = {}
    for pr in Project.query.order_by(Project.company, Project.name).all():
        projects_by_company.setdefault(pr.company, []).append({"id": pr.id, "name": pr.name})

    maps_by_project = {}
    maps_by_company = {}          # mapas SEM projeto (legado) por empresa
    maps_by_company_all = {}      # todos mapas por empresa (inclui mapas vinculados a projeto) – usado no splicer

    for m in CompanyMap.query.order_by(CompanyMap.company, CompanyMap.name).all():
        mobj = {
            "id": int(m.id),
            "name": m.name,
            "project_id": int(m.project_id) if m.project_id else None,
            "mid_end_enabled": bool(getattr(m, "mid_end_enabled", False)),
            "included_splices_meio": int(getattr(m, "included_splices_meio", 0) or 0),
            "included_splices_ponta": int(getattr(m, "included_splices_ponta", 0) or 0),
        }
        maps_by_company_all.setdefault(m.company, []).append(mobj)

        if m.project_id:
            maps_by_project.setdefault(str(m.project_id), []).append(mobj)
        else:
            maps_by_company.setdefault(m.company, []).append(mobj)

    devices_by_project = {}
    devices_by_company = {}
    for dt in DeviceType.query.order_by(DeviceType.company, DeviceType.name).all():
        dobj = {"name": dt.name, "is_ribbon": bool(getattr(dt, "is_ribbon", False))}
        if dt.project_id:
            devices_by_project.setdefault(str(dt.project_id), []).append(dobj)
        else:
            key = dt.company or "__global__"
            devices_by_company.setdefault(key, []).append(dobj)

    splicer_options = []
    if getattr(current_user, "is_admin", False):
        splicer_options = [
            (u.splicer_name or u.username)
            for u in User.query.order_by(User.username).all()
            if (u.splicer_name or u.username)
        ]

    default_splicer = getattr(current_user, "splicer_name", None) or current_user.username

    # Prefill "modo rápido" (splicer) – mantém enquanto o usuário ficar nessa tela
    pre_company = session.get("entry_company") if is_splicer else None
    pre_map_id = session.get("entry_map_id") if is_splicer else None
    pre_map_role = session.get("entry_map_role") if is_splicer else None
    pre_type = session.get("entry_type") if is_splicer else None

    if request.method == "POST":
        company = (request.form.get("company") or "").strip() or None

        # Para splicer, projeto vem do mapa; para admin pode vir do form.
        project_id_raw = (request.form.get("project_id") or "").strip()
        project_id = int(project_id_raw) if project_id_raw.isdigit() else None

        map_id_raw = (request.form.get("map_id") or "").strip()
        map_val = (request.form.get("map") or "").strip()

        map_obj = None
        if map_id_raw.isdigit():
            map_obj = CompanyMap.query.get(int(map_id_raw))
        else:
            # compatibilidade: se ainda vier pelo nome
            if company and map_val:
                q = CompanyMap.query.filter_by(company=company, name=map_val)
                map_obj = q.first()

        # Se for splicer, sempre deriva project_id pelo mapa escolhido
        if is_splicer and map_obj:
            project_id = int(map_obj.project_id) if map_obj.project_id else None
            map_val = map_obj.name

        # Garantia extra: se ainda não houver project_id mas o mapa pertence a um projeto,
        # usamos o projeto do mapa (também para admin em modo completo).
        if map_obj is not None and map_obj.project_id is not None and project_id is None:
            project_id = int(map_obj.project_id)

        type_val = (request.form.get("type") or "").strip()
        device_name = (request.form.get("device_name") or "").strip()

        device_for_price = type_val or device_name

        splices_raw = request.form.get("splices") or "0"
        ribbon_count_raw = (request.form.get("ribbon_count") or "").strip()
        created_raw = request.form.get("created") or ""
        splicer = (request.form.get("splicer") or "").strip() or default_splicer
        confirm_duplicate = (request.form.get("confirm_duplicate") == "yes")
        ft_in = (request.form.get("ft_in") or "").strip()
        ft_out = (request.form.get("ft_out") or "").strip()
        can_cable_count, can_cables = _parse_can_cables_from_form(request.form)

        # Envio com fotos (feito pelo script da tela): a resposta tem que ser JSON, inclusive nos avisos
        ajax_mode = (request.form.get("_ajax") == "1") or (request.args.get("ajax") == "1")
        existing = None
        if map_val and device_name:
            dup_query = Record.query.filter(Record.map == map_val, _dev_norm_sql(Record.device) == _dev_norm(device_name))
            if company:
                dup_query = dup_query.filter(Record.company == company)
            if project_id is not None:
                dup_query = dup_query.filter(Record.project_id == project_id)
            existing = dup_query.order_by(Record.created_date.desc().nullslast(), Record.id.desc()).first()

        is_admin = bool(getattr(current_user, "is_admin", False))
        if existing and ajax_mode and not (is_admin and confirm_duplicate):
            quando = existing.created_date.strftime("%m/%d/%y") if existing.created_date else "sem data"
            return jsonify({"ok": False, "duplicado": True, "pode_confirmar": is_admin,
                            "error": f"{device_name} já foi lançado neste mapa ({quando}, {existing.splicer or 'sem splicer'})."
                                     + ("" if is_admin else " Se houver erro, peça para o admin ajustar.")}), 409
        if existing:
            # Regra de negócio: um dispositivo só pode ser lançado uma vez neste mapa/projeto.
            # Para lançar novamente é preciso o admin decidir; usuários comuns são bloqueados.
            if not is_admin:
                flash(
                    "Este dispositivo já foi lançado neste mapa e não pode ser lançado novamente. "
                    "Se houver erro, peça para o admin excluir ou ajustar o lançamento anterior.",
                    "danger",
                )
                return redirect(entry_url)

            # Admin: ainda permite duplicar, mas exige confirmação explícita.
            if not confirm_duplicate:
                flash(
                    "Este dispositivo já foi lançado neste mapa. Data: "
                    + (existing.created_date.date().isoformat() if existing.created_date else "-")
                    + f", Splicer: {existing.splicer}. Se desejar lançar novamente, confirme o lançamento.",
                    "warning",
                )
                return render_template(
                    "entry.html",
                    splicer_options=splicer_options,
                    companies=companies,
                    projects_by_company=projects_by_company,
                    maps_by_project=maps_by_project,
                    maps_by_company=maps_by_company,
                    maps_by_company_all=maps_by_company_all,
                    devices_by_project=devices_by_project,
                    devices_by_company=devices_by_company,
                    default_splicer=default_splicer,
                    today=_hoje_local().isoformat(),
                    duplicate_record=existing,
                    form_company=company,
                    form_project_id=project_id_raw,
                    form_map=map_val,
                    form_type=type_val,
                    form_device_name=device_name,
                    form_splices=splices_raw,
                    form_created=created_raw or _hoje_local().isoformat(),
                    form_ft_in=ft_in,
                    form_ft_out=ft_out,
                    form_can_cable_count=str(can_cable_count or ""),
                    form_can_cables_json=json.dumps(can_cables, ensure_ascii=False),
                    confirm_duplicate=True,
                    is_splicer=is_splicer,
                )
        try:
            splices = int(splices_raw or 0)
        except ValueError:
            splices = 0

        try:
            ribbon_count = int(ribbon_count_raw) if ribbon_count_raw else None
        except ValueError:
            ribbon_count = None

        if created_raw:
            try:
                created_date = datetime.strptime(created_raw, "%Y-%m-%d")
            except ValueError:
                created_date = datetime.utcnow()
        else:
            today = _hoje_local()
            created_date = datetime(today.year, today.month, today.day)

        # Regra opcional por MAPA: se o mapa estiver com MEIO/PONTA habilitado,
        # o usuário precisa escolher e o sistema aplica as fusões inclusas do mapa.
        map_role = (request.form.get("map_role") or "").strip().upper() or None

        # Regras de MEIO/PONTA por mapa:
        # 1) descobre o CompanyMap correto
        map_cfg = map_obj
        if not map_cfg and map_val and company:
            q = CompanyMap.query.filter_by(company=company, name=map_val)
            if project_id is not None:
                q = q.filter_by(project_id=project_id)
            map_cfg = q.first()
            if not map_cfg:
                map_cfg = CompanyMap.query.filter_by(company=company, name=map_val, project_id=None).first()

        # Se o mapa estiver configurado para MEIO/PONTA, o campo passa a ser obrigatório
        if map_cfg and bool(getattr(map_cfg, "mid_end_enabled", False)) and map_role not in ("MEIO", "PONTA"):
            if ajax_mode:
                return jsonify({"ok": False, "error": "Este mapa exige selecionar MEIO ou PONTA."}), 400
            flash("Este mapa exige selecionar MEIO ou PONTA.", "danger")
            return redirect(entry_url)

        included_override, included_applied, map_cfg = resolve_included_override(
            company,
            project_id,
            map_cfg,
            map_val,
            map_role,
        )

        price_splices, price_device, total = compute_prices(
            splices,
            device_for_price,
            company,
            project_id,
            included_override=included_override,
            map_role=map_role,
            ribbon_count=ribbon_count,
        )

        is_rib, _ = device_is_ribbon(device_for_price or "", company, project_id)
        _bcodes = compute_billing_codes(splices, device_for_price or "", company, project_id, map_role=map_role, ribbon_count=ribbon_count)
        rec = Record(
            map=map_val,
            type=type_val,
            splices=(0 if is_rib else splices),
            device=device_name,
            splicer=splicer,
            created_date=created_date,
            company=company,
            project_id=project_id,
            map_role=map_role,
            included_splices_applied=included_applied,
            price_splices_usd=price_splices,
            price_device_usd=price_device,
            total_usd=total,
            ribbon_count=(ribbon_count if is_rib else None),
            billing_codes_json=(json.dumps(_bcodes, ensure_ascii=False) if _bcodes else None),
            ft_in=(None if type_val.strip().upper().startswith("CAN") else (ft_in or None)),
            ft_out=(None if type_val.strip().upper().startswith("CAN") else (ft_out or None)),
            can_cable_count=(can_cable_count if type_val.strip().upper().startswith("CAN") else None),
            can_cables_json=(json.dumps(can_cables, ensure_ascii=False) if type_val.strip().upper().startswith("CAN") and can_cables else None),
        )
        db.session.add(rec)
        db.session.commit()

        # Se for modo AJAX (usado quando existem fotos), responde rápido com o ID
        if ajax_mode:
            # mantém seleções do modo rápido
            if is_splicer:
                session["entry_company"] = company
                if map_obj:
                    session["entry_map_id"] = int(map_obj.id)
                session["entry_map_role"] = map_role or ""
                session["entry_type"] = type_val or ""
            return jsonify({"ok": True, "record_id": int(rec.id)})

        files = request.files.getlist("photos")
        if files:
            for f in files[:5]:
                if not f or not f.filename:
                    continue
                filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
                if not data:
                    continue

                photo = RecordPhoto(
                    record_id=rec.id,
                    filename=filename[:255],
                    content_type=content_type,
                    data=data if data else b"",
                    thumb_data=thumb_data,
                    thumb_content_type=thumb_ct,
                    r2_key=None,
                    r2_thumb_key=None,
                    size_bytes=int(len(data) if data else 0),
                )
                db.session.add(photo)
                db.session.flush()

                if r2_enabled() and data:
                    try:
                        key = r2_key_for_record_photo(rec.id, filename)
                        thumb_key = key + ".thumb.jpg" if thumb_data else None
                        enqueue_r2_upload(int(photo.id), key, data, content_type, thumb_key=thumb_key, thumb_bytes=thumb_data, thumb_content_type=thumb_ct)
                    except Exception as e:
                        print(f"[R2] Failed to enqueue upload for photo id={getattr(photo,'id',None)}: {e}")
                        traceback.print_exc()

            db.session.commit()

        # Modo rápido: memoriza última seleção (somente para splicer)
        focus_map_id = None
        if is_splicer and company and (map_cfg or map_obj):
            last_map = map_cfg or map_obj
            session["entry_company"] = company
            session["entry_map_id"] = int(last_map.id)
            session["entry_map_role"] = map_role or ""
            session["entry_type"] = type_val or ""
            focus_map_id = int(last_map.id)

        flash("Lançamento salvo.", "success")

        # Se o usuário é splicer e temos um mapa associado, volta para o mapa
        # já focando no dispositivo recém-lançado.
        if focus_map_id is not None:
            return redirect(url_for("map_view", map_id=focus_map_id, focus_record=rec.id))

        return redirect(entry_url)

    # GET
    return render_template(
        "entry.html",
        splicer_options=splicer_options,
        companies=companies,
        projects_by_company=projects_by_company,
        maps_by_project=maps_by_project,
        maps_by_company=maps_by_company,
        maps_by_company_all=maps_by_company_all,
        devices_by_project=devices_by_project,
        devices_by_company=devices_by_company,
        default_splicer=default_splicer,
        today=_hoje_local().isoformat(),
        form_company=pre_company or "",
        form_map_id=str(pre_map_id or ""),
        form_map_role=pre_map_role or "",
        form_type=pre_type or "",
        form_ft_in="",
        form_ft_out="",
        form_can_cable_count="",
        form_can_cables_json="[]",
        is_splicer=is_splicer,
    )





@app.route("/photo-entry", methods=["GET", "POST"])
@login_required
def photo_entry():
    """Lançamento de produção a partir de uma foto com carimbo (Timestamp).

    Versão beta:
      - Você pode deixar o campo de texto preenchido (4 linhas MAP/DEVICE/FUSION/T),
        ou marcar a opção de ler automaticamente com IA.
      - Se a IA estiver configurada (OPENAI_API_KEY), o sistema tenta ler os dados direto da foto.
      - Se algo falhar, cai no modo texto manual.
    """
    # Tela antiga "Lançar (foto)" removida do sistema: tudo agora é feito pelo Foto Auto.
    flash("A tela 'Lançar (foto)' foi substituída pelo Foto Auto.", "info")
    return redirect(url_for("auto_photo_page"))
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Dono de empresa só pode visualizar. Utilize um usuário splicer para lançar produção.", "danger")
        return redirect(url_for("index"))


    if request.method == "POST":
        stamp_text = (request.form.get("stamp_text") or "").strip()
        use_ai = bool(request.form.get("use_ai"))

        # Aceita várias fotos; usa a primeira como base para IA/EXIF,
        # mas anexa todas ao lançamento.
        photos = [p for p in request.files.getlist("photos") if getattr(p, "filename", None)]
        if not photos:
            flash("Envie pelo menos uma foto.", "danger")
            return redirect(url_for("photo_entry"))

        main_photo = photos[0]

        raw_bytes = None
        try:
            raw_bytes = main_photo.read()
            try:
                main_photo.seek(0)
            except Exception:
                pass
        except Exception:
            raw_bytes = None

        parsed = None
        ai_error = None

        # Primeiro tenta IA, se marcado e se houver bytes da imagem.
        if use_ai and raw_bytes:
            parsed, ai_error = extract_timestamp_fields_with_ai(raw_bytes)
            if parsed is None and ai_error:
                flash(f"Não consegui ler automaticamente os dados da foto (IA): {ai_error}", "warning")

        # Se IA não foi usada ou falhou, tenta interpretar o texto manual.
        if parsed is None:
            if not stamp_text:
                flash("Cole o texto em 4 linhas (MAP / DEVICE / FUSION / T) ou ative a leitura automática por IA.", "danger")
                return redirect(url_for("photo_entry"))
            parsed = parse_timestamp_block_from_text(stamp_text)
            if not parsed:
                flash("Não consegui entender o texto. Confirme que está no formato MAP/DEVICE/FUSION/T.", "danger")
                return redirect(url_for("photo_entry"))
        map_name = parsed["map_name"]
        device_name = parsed["device_name"]
        splices_val = parsed["splices"]
        map_role = parsed["map_role"]  # 'MEIO' ou 'PONTA'
        # ft_in/ft_out: prioriza leitura do Claude, aceita override manual do form
        ft_in_ai = (parsed.get("ft_in") or "").strip()
        ft_out_ai = (parsed.get("ft_out") or "").strip()
        ft_in_form = (request.form.get("ft_in") or "").strip()
        ft_out_form = (request.form.get("ft_out") or "").strip()
        ft_in = ft_in_form or ft_in_ai or ""
        ft_out = ft_out_form or ft_out_ai or ""
        can_cable_count, can_cables = _parse_can_cables_from_form(request.form)
        photo_is_can = bool(request.form.get("is_can"))

        # Determina empresa/projeto com base em um Record existente desse dispositivo.
        base_query = Record.query.filter(Record.map == map_name, _dev_norm_sql(Record.device) == _dev_norm(device_name))
        user_company = getattr(current_user, "company_name", None) or getattr(current_user, "default_company", None)
        if user_company:
            base_query = base_query.filter(Record.company == user_company)
        base_rec = base_query.order_by(Record.id.asc()).first()
        if not base_rec:
            flash(f"Não encontrei nenhum dispositivo '{device_name}' no mapa '{map_name}'.", "danger")
            return redirect(url_for("photo_entry"))

        company = base_rec.company
        project_id = base_rec.project_id
        # IMPORTANT: muitos dispositivos importados (ou criados) podem estar com type NULL.
        # Para manter consistência e garantir cobrança do dispositivo no lançamento por foto,
        # o padrão do sistema é OTE (o usuário pode trocar manualmente para CAN depois).
        type_val = (base_rec.type or "OTE").strip() or "OTE"
        if photo_is_can and not str(type_val).upper().startswith("CAN"):
            type_val = "CAN"
        map_val = map_name

        # Busca o objeto CompanyMap para aplicar regras de MEIO/PONTA.
        map_obj = CompanyMap.query.filter(
            CompanyMap.company == company,
            CompanyMap.name == map_name,
            CompanyMap.project_id == project_id,
        ).order_by(CompanyMap.id.asc()).first()

        included_override, included_applied, map_cfg = resolve_included_override(
            company=company,
            project_id=project_id,
            map_obj=map_obj,
            map_val=map_val,
            map_role=map_role,
        )

        device_for_price = type_val or device_name

        # Ribbon: le ribbon_count do form (lancamento por foto pode ter o campo manual)
        ribbon_count_photo_raw = (request.form.get("ribbon_count") or "").strip()
        try:
            ribbon_count_photo = int(ribbon_count_photo_raw) if ribbon_count_photo_raw else None
        except ValueError:
            ribbon_count_photo = None

        price_splices, price_device, total = compute_prices(
            splices=splices_val,
            device_name=device_for_price,
            company=company,
            project_id=project_id,
            included_override=included_override,
            map_role=map_role,
            ribbon_count=ribbon_count_photo,
        )

        is_rib_photo, _ = device_is_ribbon(device_for_price or "", company, project_id)
        _bcodes_photo = compute_billing_codes(splices_val, device_for_price or "", company, project_id, map_role=map_role, ribbon_count=ribbon_count_photo)

        rec = base_rec
        # Garante que o lançamento fique com type preenchido (default OTE).
        rec.type = type_val
        rec.splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
        rec.map_role = map_role
        rec.splices = (0 if is_rib_photo else splices_val)
        rec.ribbon_count = (ribbon_count_photo if is_rib_photo else None)
        rec.billing_codes_json = json.dumps(_bcodes_photo, ensure_ascii=False) if _bcodes_photo else None
        rec.price_splices_usd = price_splices
        rec.price_device_usd = price_device
        rec.total_usd = total
        rec.included_splices_applied = included_applied
        if str(type_val).upper().startswith("CAN"):
            rec.ft_in = None
            rec.ft_out = None
            rec.can_cable_count = can_cable_count or None
            rec.can_cables_json = json.dumps(can_cables, ensure_ascii=False) if can_cables else None
        else:
            rec.ft_in = ft_in or None
            rec.ft_out = ft_out or None
            rec.can_cable_count = None
            rec.can_cables_json = None

        # Data de criação: tenta usar a data EXIF da foto.
        photo_date = extract_photo_date_from_exif(raw_bytes) if raw_bytes else None
        if photo_date:
            rec.created_date = datetime.combine(photo_date, datetime.min.time())
        elif not rec.created_date:
            rec.created_date = datetime.utcnow()


        # Processa e anexa as fotos ao lançamento.
        for p in photos:
            try:
                filename, content_type, data_bytes, thumb_bytes, thumb_ct = process_uploaded_photo(p)
            except Exception:
                continue
            if data_bytes:
                photo_obj = RecordPhoto(
                    record_id=rec.id,
                    filename=(filename or "foto.jpg")[:255],
                    content_type=content_type,
                    data=data_bytes,
                    thumb_data=thumb_bytes,
                    thumb_content_type=thumb_ct,
                )
                db.session.add(photo_obj)

        db.session.commit()
        flash(f"Lançamento atualizado para {map_name} / {device_name} com {splices_val} fusões e {len(photos)} foto(s).", "success")
        # Depois de lançar por foto, volta para o mapa correspondente,
        # focando no dispositivo que acabou de ser atualizado.
        if map_obj and getattr(map_obj, "id", None):
            return redirect(url_for("map_view", map_id=map_obj.id, focus_record=rec.id))
        return redirect(url_for("index"))

    # GET: monta o texto padrão (MAP/DEVICE/FUSION/T) se vierem dados via querystring.
    if request.method == "GET":
        map_name_q = (request.args.get("map_name") or "").strip()
        device_name_q = (request.args.get("device_name") or "").strip()

        stamp_text = ""
        if map_name_q or device_name_q:
            # Monta o bloco em 4 linhas, deixando FUSION e T para você preencher.
            lines = []
            lines.append(f"MAP: {map_name_q}" if map_name_q else "MAP:")
            lines.append(f"DEVICE: {device_name_q}" if device_name_q else "DEVICE:")
            lines.append("FUSION: ")
            lines.append("T: ")
            stamp_text = "\n".join(lines)

        return render_template(
            "photo_entry.html",
            stamp_text=stamp_text,
            form_ft_in="",
            form_ft_out="",
            form_can_cable_count="",
            form_can_cables_json="[]",
            device_type="",
        )

    return render_template(
        "photo_entry.html",
        stamp_text="",
        form_ft_in="",
        form_ft_out="",
        form_can_cable_count="",
        form_can_cables_json="[]",
        device_type="",
    )


@app.route("/entry-focus/<int:rid>")
@login_required
def entry_focus_redirect(rid: int):
    """
    Redireciona para a tela correta conforme o tipo de usuário:
    - Admin: tela de edição completa (/record/<id>/edit)
    - Splicer / Dono de empresa: tela de visualização (/record/<id>/view)
    """
    if bool(getattr(current_user, "is_admin", False)):
        return redirect(url_for("record_edit", rid=rid))
    return redirect(url_for("record_view", rid=rid))


@app.route("/record/<int:rid>/edit", methods=["GET", "POST"])
@login_required
def record_edit(rid):
    """Editar um lançamento existente."""
    rec = Record.query.get_or_404(rid)

    # Permissões de edição:
    # - Apenas Admin pode editar lançamentos de dispositivos já criados.
    # - Dono de empresa e splicer comum não podem editar.
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    if not is_admin:
        flash("Apenas administradores podem editar lançamentos de dispositivos.", "danger")
        abort(403)

    companies = [c.name for c in CompanyConfig.query.order_by(CompanyConfig.name).all()]

    projects_by_company = {}
    for pr in Project.query.order_by(Project.company, Project.name).all():
        projects_by_company.setdefault(pr.company, []).append({"id": pr.id, "name": pr.name})

    maps_by_project = {}
    maps_by_company = {}
    maps_by_company_all = {}
    for m in CompanyMap.query.order_by(CompanyMap.company, CompanyMap.name).all():
        # Mantém o mesmo formato usado em /entry (lista de objetos),
        # para o JS funcionar também na tela de edição.
        mobj = {
            "id": int(m.id),
            "name": m.name,
            "project_id": int(m.project_id) if m.project_id else None,
            "mid_end_enabled": bool(getattr(m, "mid_end_enabled", False)),
            "included_splices_meio": int(getattr(m, "included_splices_meio", 0) or 0),
            "included_splices_ponta": int(getattr(m, "included_splices_ponta", 0) or 0),
        }
        maps_by_company_all.setdefault(m.company, []).append(mobj)

        if m.project_id:
            maps_by_project.setdefault(str(m.project_id), []).append(mobj)
        else:
            maps_by_company.setdefault(m.company, []).append(mobj)

    devices_by_project = {}
    devices_by_company = {}
    for dt in DeviceType.query.order_by(DeviceType.company, DeviceType.name).all():
        dobj = {"name": dt.name, "is_ribbon": bool(getattr(dt, "is_ribbon", False))}
        if dt.project_id:
            devices_by_project.setdefault(str(dt.project_id), []).append(dobj)
        else:
            key = dt.company or "__global__"
            devices_by_company.setdefault(key, []).append(dobj)

    splicer_options = []
    if getattr(current_user, "is_admin", False):
        splicer_options = [
            (u.splicer_name or u.username)
            for u in User.query.order_by(User.username).all()
            if (u.splicer_name or u.username)
        ]

    default_splicer = getattr(current_user, "splicer_name", None) or current_user.username

    if request.method == "POST":
        company = (request.form.get("company") or "").strip() or None
        project_id_raw = (request.form.get("project_id") or "").strip()
        project_id = int(project_id_raw) if project_id_raw.isdigit() else None
        map_val = (request.form.get("map") or "").strip()
        type_val = (request.form.get("type") or "").strip()
        device_name = (request.form.get("device_name") or "").strip()

        device_for_price = type_val or device_name

        splices_raw = request.form.get("splices") or "0"
        ribbon_count_raw = (request.form.get("ribbon_count") or "").strip()
        created_raw = request.form.get("created") or ""
        splicer = (request.form.get("splicer") or "").strip() or default_splicer
        ft_in = (request.form.get("ft_in") or "").strip()
        ft_out = (request.form.get("ft_out") or "").strip()
        can_cable_count, can_cables = _parse_can_cables_from_form(request.form)

        try:
            splices = int(splices_raw or 0)
        except ValueError:
            splices = 0

        try:
            ribbon_count = int(ribbon_count_raw) if ribbon_count_raw else None
        except ValueError:
            ribbon_count = None

        if created_raw:
            try:
                created_date = datetime.strptime(created_raw, "%Y-%m-%d")
            except ValueError:
                created_date = datetime.utcnow()
        else:
            today = date.today()
            created_date = datetime(today.year, today.month, today.day)

        # --- Regras MEIO/PONTA também na edição ---
        map_role = (request.form.get("map_role") or rec.map_role or "").strip().upper() or None

        map_cfg = None
        if map_val and company:
            q = CompanyMap.query.filter_by(company=company, name=map_val)
            if project_id is not None:
                q = q.filter_by(project_id=project_id)
            map_cfg = q.first()
            if not map_cfg:
                map_cfg = CompanyMap.query.filter_by(company=company, name=map_val, project_id=None).first()

        if map_cfg and bool(getattr(map_cfg, "mid_end_enabled", False)) and map_role not in ("MEIO", "PONTA"):
            flash("Este mapa exige selecionar MEIO ou PONTA.", "danger")
            return redirect(url_for("record_edit", rid=rec.id))

        included_override, included_applied, map_cfg = resolve_included_override(
            company,
            project_id,
            map_cfg,
            map_val,
            map_role,
        )

        price_splices, price_device, total = compute_prices(
            splices,
            device_for_price,
            company,
            project_id,
            included_override=included_override,
            map_role=map_role,
            ribbon_count=ribbon_count,
        )

        is_rib_edit, _ = device_is_ribbon(device_for_price or "", company, project_id)
        _bcodes_edit = compute_billing_codes(splices, device_for_price or "", company, project_id, map_role=map_role, ribbon_count=ribbon_count)
        rec.company = company
        rec.project_id = project_id
        rec.map = map_val
        rec.type = type_val
        rec.device = device_name
        rec.splices = (0 if is_rib_edit else splices)
        rec.ribbon_count = (ribbon_count if is_rib_edit else None)
        rec.billing_codes_json = json.dumps(_bcodes_edit, ensure_ascii=False) if _bcodes_edit else None
        rec.splicer = splicer
        rec.created_date = created_date
        rec.map_role = map_role
        rec.included_splices_applied = included_applied
        rec.price_splices_usd = price_splices
        rec.price_device_usd = price_device
        rec.total_usd = total
        if type_val.strip().upper().startswith("CAN"):
            rec.ft_in = None
            rec.ft_out = None
            rec.can_cable_count = can_cable_count
            rec.can_cables_json = json.dumps(can_cables, ensure_ascii=False) if can_cables else None
        else:
            rec.ft_in = ft_in or None
            rec.ft_out = ft_out or None
            rec.can_cable_count = None
            rec.can_cables_json = None

        db.session.commit()
        flash("Lançamento atualizado.", "success")

        # Resposta especial para AJAX (formulário com fotos)
        if request.form.get("_ajax") == "1":
            return jsonify({"ok": True, "record_id": rec.id})

        # Após salvar edição, se for splicer (não-admin), volta para o mapa
        is_admin = bool(getattr(current_user, "is_admin", False))
        if not is_admin and rec.map:
            mp_target = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
            if mp_target is not None:
                return redirect(url_for("map_view", map_id=mp_target.id, focus_record=rec.id))

        # Comportamento padrão: volta para a página de visualização do dispositivo
        return redirect(url_for("record_view", rid=rec.id))

    form_created = rec.created_date.date().isoformat() if rec.created_date else date.today().isoformat()

    # Modo de edição:
    # - Admin vê tela completa
    # - Splicer (não-admin) usa o mesmo modo rápido do /entry (projeto derivado pelo mapa)
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_splicer = not is_admin

    # Tenta resolver o mapa associado a este record para pré-selecionar no combo
    pre_map_id = None
    if rec.map:
        mp_for_rec = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp_for_rec is not None:
            pre_map_id = mp_for_rec.id

    return render_template(
        "entry.html",
        splicer_options=splicer_options,
        companies=companies,
        projects_by_company=projects_by_company,
        maps_by_project=maps_by_project,
        devices_by_project=devices_by_project,
        maps_by_company=maps_by_company,
        maps_by_company_all=maps_by_company_all,
        devices_by_company=devices_by_company,
        default_splicer=default_splicer,
        today=date.today().isoformat(),
        is_edit=True,
        record=rec,
        is_splicer=is_splicer,
        form_company=rec.company,
        form_project_id=str(rec.project_id or ""),
        form_map_id=str(pre_map_id or ""),
        form_map_role=getattr(rec, "map_role", None) or "",
        form_type=rec.type,
        form_device_name=rec.device,
        form_splices=str(rec.splices or 0),
        form_created=form_created,
        form_ft_in=rec.ft_in or "",
        form_ft_out=rec.ft_out or "",
        form_can_cable_count=str(rec.can_cable_count or ""),
        form_can_cables_json=rec.can_cables_json or "[]",
        form_ribbon_count=str(rec.ribbon_count or ""),
    )




@app.route("/record/photo/<int:photo_id>/remove", methods=["POST"])
@login_required
def photo_remove_v2(photo_id: int):
    """Exclui uma foto específica de um lançamento.

    Regras:
    - Admin pode sempre excluir;
    - Dono de empresa (company_owner) nunca pode excluir;
    - Splicer comum pode excluir se tiver acesso ao mapa do registro
      e for o splicer responsável pelo lançamento (quando preenchido).
    """

    photo = RecordPhoto.query.get_or_404(photo_id)
    rec = photo.record

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    # Dono de empresa nunca pode excluir
    if is_owner and not is_admin:
        abort(403)

    if not is_admin:
        # Garante acesso ao mapa (mesma lógica usada em outras rotas)
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp is not None:
            ensure_map_access(mp)

        # Se o lançamento tem splicer definido, precisa ser o mesmo usuário
        current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username or "").strip()
        if rec.splicer and rec.splicer.strip() and rec.splicer.strip() != current_splicer:
            abort(403)

    db.session.delete(photo)
    db.session.commit()
    flash("Foto removida.", "success")
    return redirect(request.referrer or url_for("record_view", rid=rec.id))



@app.route("/record/<int:rid>/view")
@login_required
def record_view(rid):
    """Página de detalhes de um dispositivo (registro) para ver e lançar testes.

    Regra especial:
    - Admin: pode abrir normalmente a tela completa do dispositivo;
    - Dono de empresa (cliente): é redirecionado para o mapa com foco no dispositivo;
    - Splicer: pode abrir, desde que tenha acesso ao mapa / empresa.
    """
    rec = Record.query.get_or_404(rid)

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    can_view_values = is_admin or bool(getattr(current_user, "can_view_values", True))

    # Admin => tela completa
    if is_admin:
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        map_id_for_button = mp.id if mp is not None else None
        return render_template("record_view.html", rec=rec, map_id_for_button=map_id_for_button,
                               can_view_values=can_view_values)

    # Dono de empresa (cliente) => manda para o mapa com foco no dispositivo
    if is_owner and rec.map:
        mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp is not None:
            return redirect(url_for("map_view", map_id=mp.id, focus_record=rec.id))

    # 2) Tenta resolver o mapa desse record e usar a mesma lógica de acesso de mapas
    mp = None
    if rec.map:
        mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()

    if mp is not None:
        # Usa a regra centralizada de acesso a mapas (admin/owner/splicers/sem lista => liberado)
        ensure_map_access(mp)
    else:
        # Fallback: se não tiver mapa associado, garante pelo menos que seja da mesma empresa
        if _current_user_company_name() != rec.company:
            # Também permitimos o próprio splicer do registro
            current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
            if (rec.splicer or "") != current_splicer:
                abort(403)

    map_id_for_button = mp.id if mp is not None else None
    return render_template("record_view.html", rec=rec, map_id_for_button=map_id_for_button,
                           can_view_values=can_view_values)
@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))



@app.route("/record/<int:record_id>/photos", methods=["POST"])
@login_required
def record_upload_photos(record_id):
    """
    Upload de fotos adicionais para um lançamento já existente.

    Este endpoint é usado pelo formulário de lançamento (entry.html)
    quando há fotos na fila. Ele valida o acesso ao mapa / empresa,
    processa todas as imagens recebidas e retorna JSON com o total salvo.
    """
    rec = Record.query.get_or_404(record_id)

    # Reaproveita a mesma lógica de permissão do record_view
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)

    if not is_admin:
        # Usuário normal: precisa ter acesso ao mapa ou ser o splicer do registro
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()

        if mp is not None:
            ensure_map_access(mp)
        else:
            # Se não há mapa, cai na mesma regra do splicer da company
            if _current_user_company_name() != rec.company:
                current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
                if (rec.splicer or "") != current_splicer:
                    abort(403)

    files = request.files.getlist("photos")
    if not files:
        return jsonify({"ok": True, "count": 0})

    is_test = bool(rec.is_test_for_device)
    added = 0
    for f in files:
        if not f or not getattr(f, "filename", None):
            continue
        if not f.filename.strip():
            continue

        processed = process_uploaded_photo(f, is_test=is_test)
        if not processed:
            continue

        photo = RecordPhoto(record_id=rec.id, **processed)
        db.session.add(photo)
        added += 1

    if added:
        db.session.commit()

    return jsonify({"ok": True, "count": added})


@app.route("/my-maps", methods=["GET"])
@login_required


def my_maps():
    """
    Tela para o usuário escolher em qual mapa quer trabalhar.

    Regras de visibilidade:
    - Admin: vê todos os mapas;
    - Dono da empresa (is_company_owner): vê SOMENTE os mapas da própria empresa;
    - Splicer comum:
        * Se o mapa não tiver nenhum splicer configurado (allowed_splicers vazio),
          o mapa aparece e pode ser usado;
        * Se o mapa tiver allowed_splicers configurado, ele só aparece se o
          usuário estiver nessa lista.
    """
    query = CompanyMap.query
    user_company = None

    if _is_construcao_only():
        _ids = list(_cons_allowed_map_ids()) or [-1]
        query = query.filter(CompanyMap.id.in_(_ids))
    elif not current_user.is_admin:
        if getattr(current_user, "is_company_owner", False):
            # Dono da empresa só vê mapas da própria empresa
            user_company = (getattr(current_user, "company_name", None) or "").strip()
            if user_company:
                query = query.filter(CompanyMap.company == user_company)
            else:
                # Se não houver empresa vinculada, não mostra nenhum mapa
                query = query.filter(db.text("1=0"))
        else:
            # Splicer comum: aplica regras de allowed_splicers
            query = query.filter(
                or_(
                    ~CompanyMap.allowed_splicers.any(),
                    CompanyMap.allowed_splicers.any(id=current_user.id),
                )
            )

    all_maps = query.order_by(CompanyMap.company, CompanyMap.name).all()
    active_maps   = [m for m in all_maps if getattr(m, "is_active", True) is not False]
    inactive_maps = [m for m in all_maps if getattr(m, "is_active", True) is False]

    return render_template(
        "my_maps.html",
        active_maps=active_maps,
        inactive_maps=inactive_maps,
        user_company=user_company,
    )


@app.route("/settings", methods=["GET"])
@admin_required
def settings():
    """Tela principal de cadastro de empresas."""
    companies = CompanyConfig.query.order_by(CompanyConfig.name).all()
    syscfg = SystemConfig.query.first()
    if not syscfg:
        syscfg = SystemConfig()
        db.session.add(syscfg)
        db.session.commit()
    return render_template("settings.html", companies=companies, syscfg=syscfg)


@app.route("/settings/backup-db", methods=["GET"])
@login_required
@admin_required
def settings_backup_db():
    """Backup COMPLETO do banco que o sistema está usando de verdade (PostgreSQL no Render
    ou SQLite local). Só LÊ o banco — não altera nada.

    Gera um .zip com:
      - splice-backup.sqlite : cópia de TODAS as tabelas e linhas (abre no DB Browser for SQLite)
      - manifest.json        : lista de tabelas e quantidade de linhas de cada uma
    Colunas binárias (arquivos de foto/PDF guardados no banco) ficam VAZIAS no backup:
    elas ocupam centenas de MB e estouravam a memória do servidor (512MB). As fotos estão
    no Cloudflare R2 e o banco inteiro (com binários) fica no Export/Recovery do Render.
    """
    import tempfile, sqlite3, zipfile, json as _json, datetime as _dt, decimal as _dec
    from sqlalchemy import MetaData, select, LargeBinary

    def _conv(v):
        if v is None or isinstance(v, (int, float, str, bytes)):
            return v
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, _dec.Decimal):
            return float(v)
        if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
            return v.isoformat()
        if isinstance(v, memoryview):
            return v.tobytes()
        if isinstance(v, (dict, list)):
            return _json.dumps(v, ensure_ascii=False, default=str)
        return str(v)

    try:
        meta = MetaData()
        meta.reflect(bind=db.engine)

        tmp_dir = tempfile.mkdtemp(prefix="splice-backup-")
        sqlite_path = os.path.join(tmp_dir, "splice-backup.sqlite")
        out = sqlite3.connect(sqlite_path)
        manifest = {
            "generated_utc": _dt.datetime.utcnow().isoformat(),
            "source": db.engine.dialect.name,
            "tables": {},
            "binary_columns_skipped": [],
        }

        with db.engine.connect() as conn:
            for table in meta.sorted_tables:
                data_cols = []
                for c in table.columns:
                    if isinstance(c.type, LargeBinary):
                        manifest["binary_columns_skipped"].append(f"{table.name}.{c.name}")
                    else:
                        data_cols.append(c)
                if not data_cols:
                    continue
                cols = [c.name for c in data_cols]
                col_sql = ", ".join('"%s"' % c.replace('"', '""') for c in cols)
                tname = table.name.replace('"', '""')
                out.execute('CREATE TABLE "%s" (%s)' % (tname, col_sql))
                placeholders = ", ".join("?" for _ in cols)
                count = 0
                result = conn.execution_options(stream_results=True, max_row_buffer=200).execute(select(*data_cols))
                while True:
                    batch = result.fetchmany(200)
                    if not batch:
                        break
                    out.executemany(
                        'INSERT INTO "%s" (%s) VALUES (%s)' % (tname, col_sql, placeholders),
                        [tuple(_conv(v) for v in row) for row in batch],
                    )
                    count += len(batch)
                manifest["tables"][table.name] = count
        out.commit()
        out.close()

        timestamp = _dt.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        zip_name = f"splice-backup-{timestamp}.zip"
        zip_path = os.path.join(tmp_dir, zip_name)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(sqlite_path, "splice-backup.sqlite")
            zf.writestr("manifest.json", _json.dumps(manifest, indent=2, ensure_ascii=False))
    except Exception as e:
        app.logger.exception("Falha no backup")
        flash(f"Erro ao gerar backup: {e}", "danger")
        return redirect(url_for("settings"))

    return send_file(zip_path, as_attachment=True, download_name=zip_name, mimetype="application/zip")


@app.route("/settings/company/add", methods=["POST"])
@admin_required
def settings_company_add():
    name = (request.form.get("name") or "").strip()
    included_raw = request.form.get("included_splices") or "0"
    included = int(included_raw or 0)
    invoice_address = (request.form.get("invoice_address") or "").strip() or None

    if not name:
        flash("Nome da empresa é obrigatório.", "danger")
        return redirect(url_for("settings"))

    cfg = CompanyConfig.query.filter_by(name=name).first()
    if cfg:
        cfg.included_splices = included
        cfg.invoice_address = invoice_address
    else:
        cfg = CompanyConfig(name=name, included_splices=included, invoice_address=invoice_address)
        db.session.add(cfg)
    db.session.commit()
    flash("Empresa / fusões inclusas salva.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/company/<int:cid>/rename", methods=["POST"])
@admin_required
def settings_company_rename(cid: int):
    """Renomeia uma empresa e atualiza todas as tabelas que referenciam o nome."""
    company = CompanyConfig.query.get_or_404(cid)
    new_name = (request.form.get("new_name") or "").strip()

    if not new_name:
        flash("Nome não pode ser vazio.", "danger")
        return redirect(url_for("settings"))

    if new_name == company.name:
        return redirect(url_for("settings"))

    # Verifica conflito
    if CompanyConfig.query.filter_by(name=new_name).first():
        flash(f"Já existe uma empresa com o nome '{new_name}'.", "danger")
        return redirect(url_for("settings"))

    old_name = company.name

    # Atualiza em cascata todas as tabelas que usam company como string
    for model_cls, col_attr in [
        (Project,    Project.company),
        (Invoice,    Invoice.company),
        (DeviceType, DeviceType.company),
        (SpliceTier, SpliceTier.company),
        (CompanyMap, CompanyMap.company),
        (Record,     Record.company),
        (Payroll,    Payroll.company),
    ]:
        try:
            model_cls.query.filter(col_attr == old_name).update(
                {col_attr.key: new_name}, synchronize_session="fetch"
            )
        except Exception:
            pass

    # Atualiza também usuários company_owner vinculados a esta empresa
    try:
        User.query.filter(User.company_name == old_name).update(
            {"company_name": new_name}, synchronize_session="fetch"
        )
    except Exception:
        pass

    company.name = new_name
    db.session.commit()
    flash(f"Empresa renomeada de '{old_name}' para '{new_name}'.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/company/<int:cid>/delete", methods=["POST"])
@admin_required
def settings_company_delete(cid: int):
    """Exclui uma empresa se não houver registros vinculados."""
    company = CompanyConfig.query.get_or_404(cid)
    name = company.name
    force = request.form.get("force") == "1"

    # Conta vínculos
    n_records  = Record.query.filter_by(company=name).count()
    n_projects = Project.query.filter_by(company=name).count()
    n_invoices = Invoice.query.filter_by(company=name).count()
    n_payrolls = Payroll.query.filter_by(company=name).count()
    total = n_records + n_projects + n_invoices + n_payrolls

    if total > 0 and not force:
        flash(
            f"A empresa '{name}' possui {n_records} lançamento(s), "
            f"{n_projects} projeto(s), {n_invoices} invoice(s) e "
            f"{n_payrolls} payroll(s) vinculados. "
            f"Confirme a exclusão marcando a opção abaixo.",
            "warning"
        )
        return redirect(url_for("settings", confirm_delete=cid))

    # Exclui registros dependentes em cascata
    if force:
        try:
            Payroll.query.filter_by(company=name).delete()
            Invoice.query.filter_by(company=name).delete()
            # Records e fotos
            rids = [r.id for r in Record.query.filter_by(company=name).all()]
            if rids:
                RecordPhoto.query.filter(RecordPhoto.record_id.in_(rids)).delete(synchronize_session=False)
                Record.query.filter_by(company=name).delete()
            # Mapa, devices, tiers, projetos
            CompanyMap.query.filter_by(company=name).delete()
            DeviceType.query.filter_by(company=name).delete()
            SpliceTier.query.filter_by(company=name).delete()
            # Projetos e suas tabelas de splicer
            for p in Project.query.filter_by(company=name).all():
                for sp in SplicerPricing.query.filter_by(project_id=p.id).all():
                    db.session.delete(sp)
                db.session.delete(p)
        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao excluir dados vinculados: {e}", "danger")
            return redirect(url_for("settings"))

    db.session.delete(company)
    db.session.commit()
    flash(f"Empresa '{name}' excluída com sucesso.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/company/<int:cid>", methods=["GET", "POST"])
@admin_required
def settings_company_detail(cid: int):
    company = CompanyConfig.query.get_or_404(cid)

    # inclusão de mapa via POST
    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        # ── Excluir mapa (antes era por link/GET ?del_map=) ──
        if action == "delete_map":
            mid = (request.form.get("map_id") or "").strip()
            mp = CompanyMap.query.get(int(mid)) if mid.isdigit() else None
            if mp and mp.company == company.name:
                db.session.delete(mp)
                db.session.commit()
                flash("Mapa removido.", "success")
            return redirect(url_for("settings_company_detail", cid=company.id))

        # ── Colocar mapa (e lançamentos dele sem projeto) em um projeto ──
        if action == "assign_map_group":
            map_name = (request.form.get("map_name") or "").strip()
            pid_raw = (request.form.get("project_id") or "").strip()
            pr = Project.query.get(int(pid_raw)) if pid_raw.isdigit() else None
            if not map_name or not pr or pr.company != company.name:
                flash("Escolha um projeto válido.", "danger")
                return redirect(url_for("settings_company_detail", cid=company.id))
            n_maps = CompanyMap.query.filter_by(company=company.name, name=map_name, project_id=None).update(
                {"project_id": pr.id}, synchronize_session=False)
            n_recs = Record.query.filter(Record.company == company.name, Record.map == map_name,
                                         Record.project_id.is_(None)).update(
                {"project_id": pr.id}, synchronize_session=False)
            db.session.commit()
            flash(f"Mapa {map_name}: {n_recs} lançamento(s) e {n_maps} mapa(s) colocados no projeto {pr.name}. "
                  f"Os valores já lançados não mudaram.", "success")
            return redirect(url_for("settings_company_detail", cid=company.id))

        # ── Endereço da invoice ──
        if action == "update_invoice":
            company.invoice_address = (request.form.get("invoice_address") or "").strip() or None
            db.session.commit()
            flash("Dados da invoice salvos.", "success")
            return redirect(url_for("settings_company_detail", cid=company.id))

        # ── Renomear empresa ──
        if action == "rename":
            new_name = (request.form.get("new_name") or "").strip()
            if not new_name:
                flash("Nome não pode ser vazio.", "danger")
                return redirect(url_for("settings_company_detail", cid=cid))
            if new_name == company.name:
                return redirect(url_for("settings_company_detail", cid=cid))
            if CompanyConfig.query.filter_by(name=new_name).first():
                flash(f"Já existe uma empresa com o nome '{new_name}'.", "danger")
                return redirect(url_for("settings_company_detail", cid=cid))
            old_name = company.name
            for model_cls, col_attr in [
                (Project,     Project.company),
                (Invoice,     Invoice.company),
                (DeviceType,  DeviceType.company),
                (SpliceTier,  SpliceTier.company),
                (CompanyMap,  CompanyMap.company),
                (Record,      Record.company),
                (Payroll,     Payroll.company),
                # antes ficavam de fora e perdiam o vínculo ao renomear:
                (HourlyRate,  HourlyRate.company),
                (HourRecord,  HourRecord.company),
                (ServiceCode, ServiceCode.company),
                (ServiceEntry, ServiceEntry.company),
            ]:
                try:
                    model_cls.query.filter(col_attr == old_name).update(
                        {col_attr.key: new_name}, synchronize_session="fetch"
                    )
                except Exception:
                    pass
            try:
                User.query.filter(User.company_name == old_name).update(
                    {"company_name": new_name}, synchronize_session="fetch"
                )
            except Exception:
                pass
            company.name = new_name
            db.session.commit()
            flash(f"Empresa renomeada para '{new_name}'.", "success")
            return redirect(url_for("settings_company_detail", cid=cid))

        # ── Excluir empresa ──
        if action == "delete":
            name = company.name
            force = request.form.get("force") == "1"
            n_records  = Record.query.filter_by(company=name).count()
            n_projects = Project.query.filter_by(company=name).count()
            n_invoices = Invoice.query.filter_by(company=name).count()
            n_payrolls = Payroll.query.filter_by(company=name).count()
            total = n_records + n_projects + n_invoices + n_payrolls
            if total > 0 and not force:
                flash(
                    f"A empresa possui {n_records} lançamento(s), "
                    f"{n_projects} projeto(s), {n_invoices} invoice(s) e "
                    f"{n_payrolls} payroll(s). Confirme a exclusão abaixo.",
                    "warning"
                )
                return redirect(url_for("settings_company_detail", cid=cid, confirm_delete=1))
            if force or total == 0:
                try:
                    Payroll.query.filter_by(company=name).delete()
                    Invoice.query.filter_by(company=name).delete()
                    rids = [r.id for r in Record.query.filter_by(company=name).all()]
                    if rids:
                        RecordPhoto.query.filter(RecordPhoto.record_id.in_(rids)).delete(synchronize_session=False)
                        Record.query.filter_by(company=name).delete()
                    CompanyMap.query.filter_by(company=name).delete()
                    DeviceType.query.filter_by(company=name).delete()
                    SpliceTier.query.filter_by(company=name).delete()
                    for p in Project.query.filter_by(company=name).all():
                        for sp in SplicerPricing.query.filter_by(project_id=p.id).all():
                            db.session.delete(sp)
                        db.session.delete(p)
                    db.session.delete(company)
                    db.session.commit()
                    flash(f"Empresa '{name}' excluída.", "success")
                    return redirect(url_for("settings"))
                except Exception as e:
                    db.session.rollback()
                    flash(f"Erro ao excluir: {e}", "danger")
                    return redirect(url_for("settings_company_detail", cid=cid))

        # ── Adicionar mapa ──
        new_map = (request.form.get("new_map") or "").strip()
        if new_map:
            exists = CompanyMap.query.filter_by(company=company.name, name=new_map).first()
            if not exists:
                db.session.add(CompanyMap(company=company.name, name=new_map))
                db.session.commit()
                flash("Mapa adicionado.", "success")
        return redirect(url_for("settings_company_detail", cid=company.id))

    types = DeviceType.query.filter_by(company=company.name, project_id=None).order_by(DeviceType.name).all()
    tiers = SpliceTier.query.filter_by(company=company.name, project_id=None).order_by(SpliceTier.min_splices).all()
    maps = CompanyMap.query.filter_by(company=company.name, project_id=None).order_by(CompanyMap.name).all()
    projects = Project.query.filter_by(company=company.name).order_by(Project.name).all()

    # Resumo por projeto (mapas / lançamentos / dispositivos / faixas)
    project_stats = {}
    for p in projects:
        project_stats[p.id] = {
            "maps": CompanyMap.query.filter_by(project_id=p.id).count(),
            "records": Record.query.filter_by(project_id=p.id).count(),
            "devices": DeviceType.query.filter_by(project_id=p.id).count(),
            "tiers": SpliceTier.query.filter_by(project_id=p.id).count(),
        }

    # Mapas / lançamentos SEM projeto (agrupados pelo nome do mapa)
    orphan_groups = {}
    for m in maps:
        orphan_groups.setdefault(m.name, {"map_name": m.name, "records": 0, "has_map": True})
    rows = (db.session.query(Record.map, db.func.count(Record.id))
            .filter(Record.company == company.name, Record.project_id.is_(None))
            .group_by(Record.map).all())
    for map_name, cnt in rows:
        g = orphan_groups.setdefault(map_name or "", {"map_name": map_name or "", "records": 0, "has_map": False})
        g["records"] = cnt
    orphan_groups = sorted(orphan_groups.values(), key=lambda g: (-g["records"], g["map_name"]))
    orphan_records = sum(g["records"] for g in orphan_groups)

    all_projects = Project.query.order_by(Project.company, Project.name).all()
    return render_template(
        "settings_company.html",
        company=company,
        projects=projects,
        project_stats=project_stats,
        types=types,
        tiers=tiers,
        maps=maps,
        orphan_groups=orphan_groups,
        orphan_records=orphan_records,
        all_projects=all_projects,
    )



@app.route("/settings/system", methods=["POST"])
@admin_required
def settings_system_update():
    """Atualiza os dados da sua empresa (emitente da invoice)."""
    name = (request.form.get("my_company_name") or "").strip() or None
    addr = (request.form.get("my_company_address") or "").strip() or None
    taxid = (request.form.get("my_company_tax_id") or "").strip() or None
    email = (request.form.get("my_company_email") or "").strip() or None
    phone = (request.form.get("my_company_phone") or "").strip() or None
    geoapify_api_key = (request.form.get("geoapify_api_key") or "").strip() or None
    board_header = (request.form.get("board_header") or "").strip() or None

    cfg = SystemConfig.query.first()
    if not cfg:
        cfg = SystemConfig()
        db.session.add(cfg)

    cfg.my_company_name = name
    cfg.my_company_address = addr
    cfg.my_company_tax_id = taxid
    cfg.my_company_email = email
    cfg.my_company_phone = phone
    cfg.geoapify_api_key = geoapify_api_key
    cfg.board_header = board_header

    db.session.commit()
    flash("Dados da sua empresa atualizados.", "success")
    return redirect(url_for("settings"))


def _clone_device_type(dt, company, project_id):
    return DeviceType(
        name=dt.name, company=company, project_id=project_id,
        value_usd=dt.value_usd, value_meio_usd=dt.value_meio_usd, value_ponta_usd=dt.value_ponta_usd,
        owner_value_usd=dt.owner_value_usd, owner_value_meio_usd=dt.owner_value_meio_usd,
        owner_value_ponta_usd=dt.owner_value_ponta_usd,
        is_ribbon=bool(dt.is_ribbon), ribbon_price_usd=dt.ribbon_price_usd,
        billing_code=dt.billing_code, billing_code_meio=dt.billing_code_meio,
        billing_code_ponta=dt.billing_code_ponta,
    )


def _clone_tier(t, company, project_id):
    return SpliceTier(
        company=company, project_id=project_id,
        min_splices=t.min_splices, max_splices=t.max_splices,
        price_per_splice_usd=t.price_per_splice_usd,
        owner_price_per_splice_usd=t.owner_price_per_splice_usd,
        code_splice=t.code_splice,
    )


def _copy_project_pricing(src, dst):
    """Copia a tabela de preços completa de um projeto para outro (não apaga nada do destino)."""
    for dt in DeviceType.query.filter_by(project_id=src.id).all():
        db.session.add(_clone_device_type(dt, dst.company, dst.id))
    for t in SpliceTier.query.filter_by(project_id=src.id).all():
        db.session.add(_clone_tier(t, dst.company, dst.id))
    for r in HourlyRate.query.filter_by(project_id=src.id).all():
        db.session.add(HourlyRate(rate_usd=r.rate_usd, billing_code=r.billing_code,
                                  description=r.description, company=dst.company, project_id=dst.id))
    for sc in ServiceCode.query.filter_by(project_id=src.id).all():
        db.session.add(ServiceCode(code=sc.code, description=sc.description, unit_price=sc.unit_price,
                                   owner_price=sc.owner_price, by_quantity=sc.by_quantity,
                                   company=dst.company, project_id=dst.id))
    dst.included_splices = src.included_splices
    dst.payment_days = src.payment_days


def _tier_overlaps(tiers):
    """Lista pares de faixas que se sobrepõem (ex.: 1-99 e 1-1000)."""
    out = []
    ts = sorted(tiers, key=lambda t: (t.min_splices or 0))
    for i, a in enumerate(ts):
        a_max = a.max_splices if a.max_splices is not None else 10**9
        for b in ts[i + 1:]:
            if (b.min_splices or 0) <= a_max:
                out.append((a, b))
    return out


@app.route("/settings/project/add", methods=["POST"])
@admin_required
def settings_project_add():
    company = (request.form.get("company") or "").strip()
    project_name = (request.form.get("project_name") or "").strip()

    if not company or not project_name:
        flash("Empresa e nome do projeto são obrigatórios.", "danger")
        return redirect(url_for("settings"))

    existing = Project.query.filter_by(company=company, name=project_name).first()
    if existing:
        flash("Projeto já existe.", "warning")
        comp = CompanyConfig.query.filter_by(name=company).first()
        return redirect(url_for("settings_company_detail", cid=comp.id if comp else 0))

    pr = Project(company=company, name=project_name, included_splices=None)
    db.session.add(pr)
    db.session.commit()

    # Origem da tabela de preços:
    #   "p:<id>"  -> copia TUDO de outro projeto (dispositivos, faixas, horas, códigos, inclusas, prazo)
    #   "company" -> copia os valores antigos da empresa (compatibilidade)
    #   ""        -> projeto vazio
    copy_from = (request.form.get("copy_from") or "company").strip()
    msg = "Projeto criado."
    if copy_from.startswith("p:") and copy_from[2:].isdigit():
        src = Project.query.get(int(copy_from[2:]))
        if src:
            _copy_project_pricing(src, pr)
            msg = f"Projeto criado com a tabela de preços de {src.company} / {src.name}."
    elif copy_from == "company":
        for dt in DeviceType.query.filter_by(company=company, project_id=None).all():
            db.session.add(_clone_device_type(dt, company, pr.id))
        for t in SpliceTier.query.filter_by(company=company, project_id=None).all():
            db.session.add(_clone_tier(t, company, pr.id))
        cfg = CompanyConfig.query.filter_by(name=company).first()
        if cfg:
            pr.included_splices = cfg.included_splices
        msg = "Projeto criado (valores copiados da empresa)."
    db.session.commit()
    flash(msg, "success")
    return redirect(url_for("settings_project_detail", pid=pr.id))


@app.route("/settings/project/<int:pid>", methods=["GET", "POST"])
@admin_required
def settings_project_detail(pid: int):
    project = Project.query.get_or_404(pid)

    # usado no link "Voltar para empresa" na página do projeto
    comp_cfg = CompanyConfig.query.filter_by(name=project.company).first()
    company_id = comp_cfg.id if comp_cfg else 0

    if request.method == "POST":
        if request.form.get("action") == "delete_map":
            mid = (request.form.get("map_id") or "").strip()
            mp = CompanyMap.query.get(int(mid)) if mid.isdigit() else None
            if mp and mp.project_id == project.id:
                db.session.delete(mp)
                db.session.commit()
                flash("Mapa removido.", "success")
            return redirect(url_for("settings_project_detail", pid=project.id, tab="mapas"))

        if request.form.get("action") == "copy_inherited":
            # Copia para o projeto os dispositivos que hoje vêm "escondidos" da empresa.
            names = {d.name.strip().upper() for d in DeviceType.query.filter_by(project_id=project.id).all()}
            added = []
            for dt in DeviceType.query.filter_by(company=project.company, project_id=None).all():
                if dt.name.strip().upper() not in names:
                    db.session.add(_clone_device_type(dt, project.company, project.id))
                    added.append(dt.name)
            if not SpliceTier.query.filter_by(project_id=project.id).count():
                for t in SpliceTier.query.filter_by(company=project.company, project_id=None).all():
                    db.session.add(_clone_tier(t, project.company, project.id))
                    added.append(f"faixa {t.min_splices}-{t.max_splices or '∞'}")
            if project.included_splices is None:
                cfg = CompanyConfig.query.filter_by(name=project.company).first()
                if cfg:
                    project.included_splices = cfg.included_splices
                    added.append(f"{cfg.included_splices} fusões inclusas")
            db.session.commit()
            flash(("Copiado para o projeto: " + ", ".join(added)) if added else "Nada para copiar.", "success")
            return redirect(url_for("settings_project_detail", pid=project.id))

        if request.form.get("action") == "update_project":
            inc_raw = (request.form.get("included_splices") or "").strip()
            project.included_splices = int(inc_raw) if inc_raw != "" else None
            pay_raw = (request.form.get("payment_days") or "").strip()
            project.payment_days = int(pay_raw) if pay_raw.isdigit() else 30
            db.session.commit()
            flash("Projeto atualizado.", "success")
            return redirect(url_for("settings_project_detail", pid=project.id))

        if request.form.get("action") == "update_map_rules":
            mid_raw = (request.form.get("included_meio") or "").strip()
            ponta_raw = (request.form.get("included_ponta") or "").strip()
            enabled = bool(request.form.get("mid_end_enabled"))
            mid = int(mid_raw) if mid_raw != "" else 0
            ponta = int(ponta_raw) if ponta_raw != "" else 0
            mid = max(mid, 0)
            ponta = max(ponta, 0)
            map_id_raw = (request.form.get("map_id") or "").strip()
            if map_id_raw.isdigit():
                mp = CompanyMap.query.get(int(map_id_raw))
                if mp and mp.project_id == project.id:
                    mp.mid_end_enabled = enabled
                    mp.included_splices_meio = mid
                    mp.included_splices_ponta = ponta
                    db.session.commit()
                    flash("Mapa atualizado.", "success")
            return redirect(url_for("settings_project_detail", pid=project.id))

        if request.form.get("action") == "add_service_code":
            code        = (request.form.get("code") or "").strip().upper()
            description = (request.form.get("description") or "").strip()
            by_quantity = request.form.get("by_quantity") == "1"
            is_mo_post  = bool(getattr(current_user, "is_master_owner", False))
            try: unit_price  = float(request.form.get("unit_price") or 0)
            except: unit_price = 0.0
            try: owner_price = float(request.form.get("owner_price") or 0) if is_mo_post else None
            except: owner_price = None
            if code and description:
                sc = ServiceCode.query.filter_by(code=code, company=project.company, project_id=project.id).first()
                if sc:
                    sc.description = description; sc.unit_price = unit_price; sc.by_quantity = by_quantity
                    if is_mo_post: sc.owner_price = owner_price
                else:
                    db.session.add(ServiceCode(code=code, description=description, unit_price=unit_price,
                        owner_price=owner_price if is_mo_post else None, by_quantity=by_quantity,
                        company=project.company, project_id=project.id))
                db.session.commit()
                flash(f"Código {code} salvo.", "success")
            else:
                flash("Código e descrição obrigatórios.", "danger")
            return redirect(url_for("settings_project_detail", pid=project.id) + "#section-servicos")

        if request.form.get("action") == "delete_service_code":
            sc_id = request.form.get("sc_id")
            sc = ServiceCode.query.get(sc_id)
            if sc and sc.project_id == project.id:
                db.session.delete(sc); db.session.commit()
                flash("Código removido.", "success")
            return redirect(url_for("settings_project_detail", pid=project.id) + "#section-servicos")

        new_map = (request.form.get("new_map") or "").strip()
        if new_map:
            exists = CompanyMap.query.filter_by(company=project.company, name=new_map, project_id=project.id).first()
            if not exists:
                db.session.add(CompanyMap(company=project.company, name=new_map, project_id=project.id))
                db.session.commit()
                flash("Mapa adicionado.", "success")
        return redirect(url_for("settings_project_detail", pid=project.id))

    types = DeviceType.query.filter_by(company=project.company, project_id=project.id).order_by(DeviceType.name).all()
    tiers = SpliceTier.query.filter_by(company=project.company, project_id=project.id).order_by(SpliceTier.min_splices).all()
    maps = CompanyMap.query.filter_by(company=project.company, project_id=project.id).order_by(CompanyMap.name).all()
    service_codes = ServiceCode.query.filter_by(company=project.company, project_id=project.id).order_by(ServiceCode.code).all()
    is_mo = bool(getattr(current_user, "is_master_owner", False))

    # O que o projeto ainda está puxando "escondido" da empresa
    own_names = {d.name.strip().upper() for d in types}
    inherited_types = [d for d in DeviceType.query.filter_by(company=project.company, project_id=None)
                       .order_by(DeviceType.name).all() if d.name.strip().upper() not in own_names]
    inherited_tiers = [] if tiers else SpliceTier.query.filter_by(
        company=project.company, project_id=None).order_by(SpliceTier.min_splices).all()
    comp_included = comp_cfg.included_splices if comp_cfg else 1
    inherits_included = project.included_splices is None
    has_mid_end = any(bool(m.mid_end_enabled) for m in maps) or any(
        (d.value_meio_usd is not None or d.value_ponta_usd is not None or d.billing_code_meio or d.billing_code_ponta)
        for d in types)
    overlaps = _tier_overlaps(tiers)

    return render_template(
        "settings_project.html",
        project=project,
        types=types,
        tiers=tiers,
        maps=maps,
        service_codes=service_codes,
        is_mo=is_mo,
        company_id=company_id,
        inherited_types=inherited_types,
        inherited_tiers=inherited_tiers,
        comp_included=comp_included,
        inherits_included=inherits_included,
        has_mid_end=has_mid_end,
        overlaps=overlaps,
    )



@app.route("/settings/map-access/<int:map_id>", methods=["GET", "POST"])
@login_required

def settings_map_access(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    project = mp.project

    # Somente admin ou dono de empresa podem editar o acesso do mapa.
    if (not getattr(current_user, "is_admin", False)) and (
        not getattr(current_user, "is_company_owner", False)
    ):
        abort(403)
    ensure_map_access(mp)

    # Lista de possíveis splicers: todos os usuários não-admin
    splicers = (
        User.query.filter_by(is_admin=False)
        .filter(or_(User.is_montador.is_(None), User.is_montador == False))
        .order_by(User.splicer_name, User.username)
        .all()
    )

    if request.method == "POST":
        ids = request.form.getlist("splicer_ids")
        new_users = []
        for uid in ids:
            uid = (uid or "").strip()
            if not uid.isdigit():
                continue
            u = User.query.get(int(uid))
            if u and not u.is_admin:
                new_users.append(u)
        mp.allowed_splicers = new_users
        mp.photo_create_enabled = bool(request.form.get("photo_create_enabled"))
        mp.is_active = bool(request.form.get("map_is_active", True))
        db.session.commit()
        flash("Splicers com acesso ao mapa atualizados.", "success")
        return redirect(url_for("settings_map_access", map_id=mp.id))

    return render_template(
        "settings_map_access.html",
        project=project,
        mp=mp,
        splicers=splicers,
    )


@app.route("/settings/device/add", methods=["POST"])
@admin_required
def settings_device_add():
    name = (request.form.get("name") or "").strip()
    company = (request.form.get("company") or "").strip() or None
    project_id_raw = (request.form.get("project_id") or "").strip()
    project_id = int(project_id_raw) if project_id_raw.isdigit() else None
    next_url = (request.form.get("next") or "").strip() or None
    value_raw = request.form.get("value_usd") or "0"
    try:
        value = float(value_raw or 0)
    except ValueError:
        value = 0.0

    # Valores MEIO/PONTA (opcionais)
    def _opt_float(field):
        raw = (request.form.get(field) or "").strip()
        if raw == "":
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    value_meio = _opt_float("value_meio_usd")
    value_ponta = _opt_float("value_ponta_usd")
    is_ribbon = bool(request.form.get("is_ribbon"))
    ribbon_price = _opt_float("ribbon_price_usd")
    billing_code = (request.form.get("billing_code") or "").strip() or None
    billing_code_meio = (request.form.get("billing_code_meio") or "").strip() or None
    billing_code_ponta = (request.form.get("billing_code_ponta") or "").strip() or None

    if not name:
        flash("Nome do dispositivo é obrigatório.", "danger")
        return redirect(next_url or url_for("settings"))

    # Owner prices (só master_owner pode salvar)
    is_mo = bool(getattr(current_user, "is_master_owner", False))
    owner_value      = _opt_float("owner_value_usd")      if is_mo else None
    owner_value_meio = _opt_float("owner_value_meio_usd") if is_mo else None
    owner_value_pont = _opt_float("owner_value_ponta_usd")if is_mo else None

    dt = DeviceType.query.filter_by(name=name, company=company, project_id=project_id).first()
    if dt:
        dt.value_usd = value
        dt.value_meio_usd = value_meio
        dt.value_ponta_usd = value_ponta
        dt.is_ribbon = is_ribbon
        dt.ribbon_price_usd = ribbon_price if is_ribbon else None
        dt.billing_code = billing_code
        dt.billing_code_meio = billing_code_meio
        dt.billing_code_ponta = billing_code_ponta
        if is_mo:
            dt.owner_value_usd = owner_value
            dt.owner_value_meio_usd = owner_value_meio
            dt.owner_value_ponta_usd = owner_value_pont
    else:
        dt = DeviceType(
            name=name, company=company, project_id=project_id,
            value_usd=value, value_meio_usd=value_meio, value_ponta_usd=value_ponta,
            owner_value_usd=owner_value if is_mo else None,
            owner_value_meio_usd=owner_value_meio if is_mo else None,
            owner_value_ponta_usd=owner_value_pont if is_mo else None,
            is_ribbon=is_ribbon,
            ribbon_price_usd=(ribbon_price if is_ribbon else None),
            billing_code=billing_code,
            billing_code_meio=billing_code_meio,
            billing_code_ponta=billing_code_ponta,
        )
        db.session.add(dt)
    db.session.commit()
    flash("Dispositivo salvo.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/device/<int:did>/delete", methods=["POST"])
@admin_required
def settings_device_delete(did: int):
    next_url = _safe_next(request.form.get("next") or request.args.get("next"))
    dt = DeviceType.query.get_or_404(did)
    db.session.delete(dt)
    db.session.commit()
    flash("Dispositivo removido.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/tier/add", methods=["POST"])
@admin_required
def settings_tier_add():
    company = (request.form.get("company") or "").strip() or None
    project_id_raw = (request.form.get("project_id") or "").strip()
    project_id = int(project_id_raw) if project_id_raw.isdigit() else None
    next_url = (request.form.get("next") or "").strip() or None
    min_raw = request.form.get("min_splices") or "0"
    max_raw = request.form.get("max_splices") or ""
    price_raw = request.form.get("price") or "0"

    try:
        min_s = int(min_raw or 0)
    except ValueError:
        min_s = 0
    max_s = int(max_raw) if max_raw else None
    try:
        price = float(price_raw or 0)
    except ValueError:
        price = 0.0

    if min_s < 0:
        flash("Splices mín. não pode ser negativo.", "danger")
        return redirect(next_url or url_for("settings"))

    def _strip_code(field):
        v = (request.form.get(field) or "").strip()
        return v if v else None

    is_mo = bool(getattr(current_user, "is_master_owner", False))
    try:
        owner_price = float((request.form.get("owner_price") or "").strip() or 0)
    except ValueError:
        owner_price = None

    tier = SpliceTier(
        company=company,
        project_id=project_id,
        min_splices=min_s,
        max_splices=max_s,
        price_per_splice_usd=price,
        owner_price_per_splice_usd=owner_price if is_mo else None,
        code_splice=_strip_code("code_splice"),
    )
    db.session.add(tier)
    db.session.commit()
    flash("Faixa de fusões salva.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/tier/<int:tid>/delete", methods=["POST"])
@admin_required
def settings_tier_delete(tid: int):
    next_url = _safe_next(request.form.get("next") or request.args.get("next"))
    tier = SpliceTier.query.get_or_404(tid)
    db.session.delete(tier)
    db.session.commit()
    flash("Faixa de fusões removida.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/device/<int:did>/edit", methods=["POST"])
@admin_required
def settings_device_edit(did: int):
    """Edita um DeviceType existente (valores e codigos de cobranca)."""
    dt = DeviceType.query.get_or_404(did)
    next_url = (request.form.get("next") or "").strip() or None

    def _f(field):
        return (request.form.get(field) or "").strip() or None
    def _float(field):
        v = (request.form.get(field) or "").strip()
        try: return float(v) if v else None
        except ValueError: return None

    dt.value_usd        = float((request.form.get("value_usd") or "0")) or 0.0
    dt.value_meio_usd   = _float("value_meio_usd")
    dt.value_ponta_usd  = _float("value_ponta_usd")
    dt.billing_code     = _f("billing_code")
    dt.billing_code_meio  = _f("billing_code_meio")
    dt.billing_code_ponta = _f("billing_code_ponta")
    is_ribbon = bool(request.form.get("is_ribbon"))
    dt.is_ribbon = is_ribbon
    dt.ribbon_price_usd = _float("ribbon_price_usd") if is_ribbon else None
    if getattr(current_user, "is_master_owner", False) and request.form.get("owner_fields") == "1":
        dt.owner_value_usd = _float("owner_value_usd")
        dt.owner_value_meio_usd = _float("owner_value_meio_usd")
        dt.owner_value_ponta_usd = _float("owner_value_ponta_usd")
    db.session.commit()

    # Recalcula billing_codes_json de todos os lancamentos que usam este dispositivo
    _recalc_billing_codes_for_device(dt)
    flash(f"Dispositivo '{dt.name}' atualizado.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/tier/<int:tid>/edit", methods=["POST"])
@admin_required
def settings_tier_edit(tid: int):
    """Edita uma SpliceTier existente (preco e codigo de cobranca)."""
    tier = SpliceTier.query.get_or_404(tid)
    next_url = (request.form.get("next") or "").strip() or None

    try:
        tier.min_splices = int(request.form.get("min_splices") or 0)
    except ValueError:
        pass
    max_raw = (request.form.get("max_splices") or "").strip()
    tier.max_splices = int(max_raw) if max_raw.isdigit() else None
    try:
        tier.price_per_splice_usd = float(request.form.get("price") or 0)
    except ValueError:
        pass
    tier.code_splice = (request.form.get("code_splice") or "").strip() or None
    if getattr(current_user, "is_master_owner", False) and request.form.get("owner_fields") == "1":
        ov = (request.form.get("owner_price") or "").strip()
        try:
            tier.owner_price_per_splice_usd = float(ov) if ov else None
        except ValueError:
            pass
    db.session.commit()

    # Recalcula billing_codes_json de todos os lancamentos afetados por esta faixa
    _recalc_billing_codes_for_tier(tier)
    flash("Faixa atualizada.", "success")
    return redirect(next_url or url_for("settings"))


def _recalc_billing_codes_for_device(dt: DeviceType):
    """Recalcula billing_codes_json para lancamentos que usam este DeviceType."""
    try:
        records = Record.query.filter(
            Record.project_id == dt.project_id,
            Record.company == dt.company,
        ).all() if dt.project_id else Record.query.filter(
            Record.company == dt.company
        ).all()
        changed = 0
        for rec in records:
            rtype = (rec.type or "").lower().strip()
            dname = (dt.name or "").lower().strip()
            if rtype != dname:
                continue
            bcodes = compute_billing_codes(
                int(rec.splices or 0), rec.type or "",
                rec.company, rec.project_id,
                map_role=rec.map_role,
                ribbon_count=getattr(rec, "ribbon_count", None),
            )
            rec.billing_codes_json = json.dumps(bcodes, ensure_ascii=False) if bcodes else None
            changed += 1
        if changed:
            db.session.commit()
    except Exception:
        db.session.rollback()


def _recalc_billing_codes_for_tier(tier: SpliceTier):
    """Recalcula billing_codes_json para lancamentos afetados por esta faixa."""
    try:
        records = Record.query.filter(
            Record.project_id == tier.project_id,
        ).all() if tier.project_id else Record.query.filter(
            Record.company == tier.company
        ).all()
        changed = 0
        for rec in records:
            bcodes = compute_billing_codes(
                int(rec.splices or 0), rec.type or "",
                rec.company, rec.project_id,
                map_role=rec.map_role,
                ribbon_count=getattr(rec, "ribbon_count", None),
            )
            rec.billing_codes_json = json.dumps(bcodes, ensure_ascii=False) if bcodes else None
            changed += 1
        if changed:
            db.session.commit()
    except Exception:
        db.session.rollback()




@app.route("/users", methods=["GET", "POST"])
@admin_required
def manage_users():
    """Cadastro simples de usuários. Apenas admin acessa."""
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        splicer_name = (request.form.get("splicer_name") or "").strip() or None
        company_name = (request.form.get("company_name") or "").strip() or None
        is_company_owner = bool(request.form.get("is_company_owner"))
        is_admin = bool(request.form.get("is_admin"))
        is_active = bool(request.form.get("is_active"))
        can_access_expenses = bool(request.form.get("can_access_expenses"))
        can_view_values = bool(request.form.get("can_view_values"))
        is_montador = bool(request.form.get("is_montador"))
        can_montagem = bool(request.form.get("can_montagem"))  # v133
        is_construcao = bool(request.form.get("is_construcao"))  # v162
        if is_construcao:
            is_admin = False
            is_company_owner = False
            is_montador = False
            company_name = None
            can_access_expenses = False
            can_view_values = False
        if is_montador or is_admin:
            can_montagem = False
        if is_montador:
            # Montador é um papel exclusivo: sem admin, sem empresa, sem despesas
            is_admin = False
            is_company_owner = False
            company_name = None
            can_access_expenses = False

        user = User.query.filter_by(username=username).first() if username else None
        # v207: ao editar, senha em branco mantém a atual
        if not username or (not password and user is None):
            flash("Usuário e senha são obrigatórios para criar um usuário.", "danger")
            return redirect(url_for("manage_users"))

        if user:
            if password:
                user.set_password(password)
            user.splicer_name = splicer_name
            user.company_name = company_name
            user.is_company_owner = is_company_owner
            user.is_admin = is_admin
            user.is_active = is_active
            user.can_access_expenses = can_access_expenses
            user.can_view_values = can_view_values
            user.is_montador = is_montador
            user.can_montagem = can_montagem
            user.is_construcao = is_construcao
        else:
            user = User(
                username=username,
                splicer_name=splicer_name,
                company_name=company_name,
                is_company_owner=is_company_owner,
                is_admin=is_admin,
                is_active=is_active,
                can_access_expenses=can_access_expenses,
                can_view_values=can_view_values,
                is_montador=is_montador,
                can_montagem=can_montagem,
                is_construcao=is_construcao,
            )
            user.set_password(password)
            db.session.add(user)
        db.session.commit()
        flash("Usuário salvo com sucesso.", "success")
        return redirect(url_for("manage_users"))

    companies = CompanyConfig.query.order_by(CompanyConfig.name).all()
    users = User.query.order_by(User.username).all()
    # Mapa user_id -> lista de SplicerPricing via assignments
    assignments = SplicerPricingAssignment.query.all()
    user_pricings = {}
    for a in assignments:
        user_pricings.setdefault(a.user_id, []).append(a.pricing)
    return render_template("users.html", users=users, companies=companies,
                           user_pricings=user_pricings)


@app.route("/users/<int:uid>/pricings")
@admin_required
def user_pricing_summary(uid: int):
    """Retorna as tabelas de preços de um splicer em todos os projetos."""
    user = User.query.get_or_404(uid)
    assignments = SplicerPricingAssignment.query.filter_by(user_id=uid).all()
    result = []
    for a in assignments:
        sp = a.pricing
        result.append({
            "pricing_id": sp.id,
            "project_id": sp.project_id,
            "project_name": sp.project.name if sp.project else "",
            "company": sp.project.company if sp.project else "",
            "label": sp.label,
            "included_splices": sp.included_splices,
            "device_prices": sp.get_device_prices(),
            "tiers": sp.get_tiers(),
        })
    return jsonify({"user": user.splicer_name or user.username, "pricings": result})




@app.route("/users/<int:uid>/delete", methods=["POST"])
@admin_required
def user_delete(uid: int):
    user = User.query.get_or_404(uid)
    if user.username == "admin":
        flash("Não é permitido remover o usuário admin.", "danger")
        return redirect(url_for("manage_users"))
    if current_user.id == user.id:
        flash("Você não pode remover o próprio usuário logado.", "danger")
        return redirect(url_for("manage_users"))
    # v122: não remove montador que já tem lançamentos (histórico/pagamento não pode se perder)
    if MontagemEntry.query.filter_by(user_id=user.id).count() > 0:
        flash("Este montador já tem lançamentos de caixas. Para não perder o histórico, use o botão ⏸ para desativar em vez de remover.", "warning")
        return redirect(url_for("manage_users"))
    db.session.delete(user)
    db.session.commit()
    flash("Usuário removido.", "success")
    return redirect(url_for("manage_users"))


@app.route("/users/<int:uid>/toggle_montagem", methods=["POST"])
@admin_required
def user_toggle_montagem(uid: int):
    """v133: liga/desliga o acesso do splicer à Montagem (só visualização)."""
    user = User.query.get_or_404(uid)
    if user.is_admin or getattr(user, "is_montador", False):
        flash("Admin já tem acesso total; Montador usa a própria tela de Montagem.", "warning")
        return redirect(url_for("manage_users"))
    user.can_montagem = not bool(getattr(user, "can_montagem", False))
    db.session.commit()
    flash(f"Acesso à Montagem de {user.splicer_name or user.username}: {'LIGADO' if user.can_montagem else 'desligado'}.", "success")
    return redirect(url_for("manage_users"))


@app.route("/users/<int:uid>/toggle_active", methods=["POST"])
@admin_required
def user_toggle_active(uid: int):
    user = User.query.get_or_404(uid)
    if user.username == "admin":
        flash("Não é possível desativar o usuário admin.", "danger")
        return redirect(url_for("manage_users"))
    user.is_active = not getattr(user, 'is_active', True)
    db.session.commit()
    status = "ativado" if user.is_active else "desativado"
    flash(f"Usuário {user.username} {status}.", "success")
    return redirect(url_for("manage_users"))



@app.route("/export/pdf")
@login_required
def export_pdf():
    """Gera um PDF simples com os registros filtrados (mesma lógica da tela principal)."""

    # Flag opcional: se "no_values=1", não mostra colunas de valores em dinheiro.
    no_values = request.args.get("no_values") == "1"
    # v159 — dono de empresa só pode baixar o PDF SEM valores
    if _hide_people():
        no_values = True

    # Usa exatamente a mesma lógica de filtros/permissões da tela principal
    query = build_filtered_record_query_from_request()
    records = query.order_by(
        Record.created_date.asc().nullslast(),
        Record.id.asc()
    ).all()

    # totais do período
    total_amount = sum((r.total_usd or 0) for r in records)
    total_splices = sum((r.splices or 0) for r in records)
    total_hubs = sum(1 for r in records if (r.type or "").upper() == "HUB")

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Arial", "B", 12)
    pdf.cell(0, 10, "Relatorio de Producao - SPLICER", ln=1)
    pdf.set_font("Arial", "", 9)

    # linha de totais
    pdf.cell(0, 8, f"Total de splices: {total_splices}", ln=1)
    pdf.cell(0, 8, f"Total de hubs: {total_hubs}", ln=1)
    if not no_values:
        pdf.cell(0, 8, f"Total no período: $ {total_amount:.2f}", ln=1)
    pdf.ln(4)

    # cabeçalho (tabela sem quebrar colunas)
    pdf.set_font("Arial", "B", 8)

    page_w = pdf.w - pdf.l_margin - pdf.r_margin  # largura útil da página

    def _scale_widths(base_widths):
        s = float(sum(base_widths)) or 1.0
        scale = page_w / s
        return [w * scale for w in base_widths]

    def fit_text(text, width):
        """Trunca o texto para caber na célula, sem invadir a coluna seguinte."""
        if text is None:
            text = ""
        text = _pdf_safe(str(text))
        if width <= 0:
            return ""
        if pdf.get_string_width(text) <= width:
            return text
        ell = "..."
        # garante que o ellipsis cabe
        while pdf.get_string_width(ell) > width and len(ell) > 0:
            ell = ell[:-1]
        if not ell:
            return ""
        # vai cortando até caber com "..."
        cut = text
        while cut and pdf.get_string_width(cut + ell) > width:
            cut = cut[:-1]
        return cut + ell

    if no_values:
        headers = ["Data", "Empresa", "Map", "Type", "Dispositivo", "Splices"]
        # base (soma ~190mm) -> escala para caber na largura útil
        col_widths = _scale_widths([20, 35, 35, 15, 65, 20])
    else:
        headers = ["Data", "Empresa", "Map", "Type", "Dispositivo", "Splices", "Fusoes $", "Total $"]
        col_widths = _scale_widths([20, 30, 30, 15, 40, 15, 20, 20])

    # cabeçalho
    for w, h in zip(col_widths, headers):
        pdf.cell(w, 7, h, border=1)
    pdf.ln()

    pdf.set_font("Arial", "", 8)

    for r in records:
        if no_values:
            row = [
                r.created_date.strftime("%Y-%m-%d") if r.created_date else "",
                _pdf_safe(r.company or ""),
                _pdf_safe(r.map or ""),
                _pdf_safe(r.type or ""),
                _pdf_safe(r.device or ""),
                str(r.splices or 0),
            ]
        else:
            row = [
                r.created_date.strftime("%Y-%m-%d") if r.created_date else "",
                _pdf_safe(r.company or ""),
                _pdf_safe(r.map or ""),
                _pdf_safe(r.type or ""),
                _pdf_safe(r.device or ""),
                str(r.splices or 0),
                f"{(r.price_splices_usd or 0):.2f}",
                f"{(r.total_usd or 0):.2f}",
            ]

        for w, val in zip(col_widths, row):
            pdf.cell(w, 6, fit_text(val, w - 1), border=1)
        pdf.ln()

    buf = BytesIO()
    pdf.output(buf)
    buf.seek(0)
    filename = "relatorio_producao.pdf"
    return send_file(buf, as_attachment=True, download_name=filename, mimetype="application/pdf")




@app.route("/invoices")
@admin_required
def invoices_list():
    """Lista simples de todas as invoices para controle contábil."""
    status_filter = request.args.get("status") or None
    query = Invoice.query.order_by(Invoice.created_at.desc())
    if status_filter in ("pending", "paid"):
        query = query.filter(Invoice.status == status_filter)
    invoices = query.all()
    dup_inv = db.session.get(Invoice, request.args.get("dup", type=int) or 0)
    return render_template("invoices.html", invoices=invoices, status_filter=status_filter,
                           dup_inv=dup_inv, dup_again=request.args.get("again") or "")

@app.route("/invoice/<int:iid>/pdf")
@login_required
def invoice_pdf(iid: int):
    """Exibe/baixa o PDF salvo de uma invoice já criada."""
    inv = Invoice.query.get_or_404(iid)
    # permissões: admin vê tudo; (futuro) dono da empresa pode ver da própria empresa
    if not getattr(current_user, 'is_admin', False):
        if not (getattr(current_user, 'is_company_owner', False) and (inv.company == (current_user.company_name or ''))):
            abort(403)
    if not inv.pdf_data:
        flash('Esta invoice não tem PDF salvo. Gere novamente.', 'warning')
        return redirect(url_for('invoices_list'))
    download = (request.args.get('download') or '').lower() in ('1','true','yes')
    return send_file(BytesIO(inv.pdf_data), as_attachment=download, download_name=inv.pdf_filename or f"{inv.number}.pdf", mimetype=(inv.pdf_content_type or 'application/pdf'))


@app.route("/invoice/<int:iid>/toggle", methods=["POST"])
@admin_required
def invoice_toggle_status(iid: int):
    inv = Invoice.query.get_or_404(iid)
    inv.status = "paid" if inv.status != "paid" else "pending"
    db.session.commit()
    flash("Invoice status updated.", "success")
    return redirect(url_for("invoices_list"))

@app.route("/invoice/<int:iid>/delete", methods=["POST"])
@admin_required
def invoice_delete(iid: int):
    inv = Invoice.query.get_or_404(iid)
    db.session.delete(inv)
    db.session.commit()
    flash("Invoice deleted.", "success")
    return redirect(url_for("invoices_list"))

def _pdf_safe(text) -> str:
    """Converte texto para ASCII removendo acentos — necessário para fontes Arial/Helvetica no fpdf2."""
    if not text:
        return ""
    import unicodedata as _ud
    nfd = _ud.normalize("NFD", str(text))
    return nfd.encode("ascii", "ignore").decode("ascii")

@app.route("/export/invoice", methods=["GET", "POST"])
@admin_required
def export_invoice():
    """Gera uma invoice (nota de cobrança) em PDF para o intervalo de datas e filtros informados.

    A invoice contém: nome do mapa, número do dispositivo, número de fusões,
    valor do dispositivo e total, somados por mapa/dispositivo no período.
    """
    # v207 — abrir o link não cria mais invoice; só o botão (POST)
    if request.method != "POST":
        flash("Use o botão Generate invoice na tela Produção.", "warning")
        return redirect(url_for("index", **request.args.to_dict()))
    # mesmos filtros do index / export_pdf
    company_filter = request.args.get("company") or None
    splicer_filter = request.args.get("splicer") or None
    map_filter = request.args.get("map") or None
    device_filter = request.args.get("device") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None
    no_values = False  # sempre com valores na invoice

    # invoice só pode ser gerada para UMA empresa específica
    if not company_filter:
        flash("Para gerar invoice, selecione uma empresa específica (filtro de empresa).", "danger")
        return redirect(url_for("index"))

    query = Record.query

    if company_filter:
        query = query.filter(Record.company == company_filter)
    if splicer_filter and getattr(current_user, "is_admin", False):
        query = query.filter(Record.splicer == splicer_filter)
    if map_filter:
        query = query.filter(Record.map.ilike(f"%{map_filter}%"))
    if device_filter:
        query = query.filter(Record.device.ilike(f"%{device_filter}%"))

    if start_raw:
        try:
            start_dt = datetime.fromisoformat(start_raw)
            query = query.filter(Record.created_date >= start_dt)
        except ValueError:
            start_dt = None
    else:
        start_dt = None

    if end_raw:
        try:
            end_dt = datetime.fromisoformat(end_raw)
            query = query.filter(Record.created_date < end_dt + timedelta(days=1))
        except ValueError:
            end_dt = None
    else:
        end_dt = None

    from datetime import datetime as _dt
    inv_date = _dt.utcnow().date().isoformat()
    inv_number = _dt.utcnow().strftime("INV-%Y%m%d-%H%M%S")

    # se não for admin, força o filtro para o próprio splicer
    if not getattr(current_user, "is_admin", False):
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        query = query.filter(Record.splicer == enforced_splicer)

    records = query.order_by(Record.created_date.asc().nullslast(), Record.id.asc()).all()

    # Busca lançamentos de horas com os mesmos filtros
    hq = HourRecord.query.filter(HourRecord.company == company_filter)
    if splicer_filter and getattr(current_user, "is_admin", False):
        hq = hq.filter(HourRecord.splicer == splicer_filter)
    if start_raw:
        try:
            hq = hq.filter(HourRecord.created_date >= datetime.fromisoformat(start_raw))
        except ValueError:
            pass
    if end_raw:
        try:
            hq = hq.filter(HourRecord.created_date < datetime.fromisoformat(end_raw) + timedelta(days=1))
        except ValueError:
            pass
    if not getattr(current_user, "is_admin", False):
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        hq = hq.filter(HourRecord.splicer == enforced_splicer)
    hour_records = hq.order_by(HourRecord.created_date.asc().nullslast()).all()

    # Sem agrupamento: cada lancamento = uma linha na invoice
    grouped = {}
    for r in records:
        key = r.id  # chave unica por lancamento
        # Cada record tem sua propria entrada (chave = r.id)
        dt_src = r.created_date or getattr(r, "created_at", None)
        d_iso = dt_src.date().isoformat() if dt_src else "-"
        grouped[key] = {
            "map": (r.map or "-").strip(),
            "device": (r.device or "-").strip(),
            "launch_date": d_iso,
            "map_role": (r.map_role or "").strip(),
            "role": (r.map_role or "").strip(),
            "included": int(r.included_splices_applied) if r.included_splices_applied is not None else None,
            "splices": int(r.splices or 0),
            "price_device_usd": float(getattr(r, "price_device_usd", 0.0) or 0.0),
            "total_usd": float(getattr(r, "total_usd", 0.0) or 0.0),
        }

        # Coleta codigos de cobranca do registro
        # Se nao estiver salvo, calcula na hora (registros antigos)
        bcodes = []
        if r.billing_codes_json:
            try:
                bcodes = json.loads(r.billing_codes_json)
            except Exception:
                pass
        if not bcodes:
            # Calcula na hora para registros antigos sem billing_codes_json
            device_for_code = (r.type or r.device or "")
            bcodes = compute_billing_codes(
                int(r.splices or 0),
                device_for_code,
                r.company,
                r.project_id,
                map_role=r.map_role,
                ribbon_count=getattr(r, "ribbon_count", None),
            )
        grouped[key]["billing_codes"] = [c for c in bcodes if c]

    # lista final de linhas da invoice (um item por grupo mapa/device/tipo)
    # Recalcula total de cada linha com o device_price corrigido
    for l in grouped.values():
        l["total_usd"] = float(l.get("total_usd") or 0.0)
        stored_device = float(l.get("price_device_usd") or 0.0)
        if stored_device > 0 and l["total_usd"] == 0.0:
            l["total_usd"] = stored_device

    lines = [
        l for l in grouped.values()
        if (float(l.get("total_usd") or 0.0) > 0.0) or (int(l.get("splices") or 0) > 0) or (float(l.get("price_device_usd") or 0.0) > 0.0)
    ]

    # Adiciona lançamentos de horas como linhas separadas
    for hr in hour_records:
        if (hr.total_usd or 0) > 0:
            lines.append({
                "launch_date": hr.created_date.date().isoformat() if hr.created_date else "-",
                "map": hr.map_name or "-",
                "device": hr.description or "Hora trabalhada",
                "role": "HORAS",
                "included": None,
                "splices": 0,
                "price_device_usd": 0.0,
                "total_usd": float(hr.total_usd or 0),
                "billing_codes": [hr.billing_code] if hr.billing_code else [],
                "_is_hour": True,
                "_hours": hr.hours,
                "_rate": hr.rate_usd,
            })

    # Ordena todas as linhas por data
    lines.sort(key=lambda l: l.get("launch_date") or "")

    # total geral da invoice (soma de todos os grupos)
    total_invoice = sum(l["total_usd"] for l in lines)

    # persist invoice for accounting (PDF será salvo no banco para visualizar depois)
    inv_start_date = start_dt.date() if start_dt else None
    inv_end_date = end_dt.date() if end_dt else None

    # v207 — não repete: mesma empresa, período e total já gerados → mostra a existente
    if request.form.get("force") != "1":
        for _old in Invoice.query.filter(Invoice.company == (company_filter or ""),
                                         Invoice.start_date == inv_start_date,
                                         Invoice.end_date == inv_end_date).order_by(Invoice.id.desc()).all():
            if abs(float(_old.total_usd or 0) - float(total_invoice or 0)) < 0.005:
                return redirect(url_for("invoices_list", dup=_old.id, again=request.query_string.decode("utf-8", "ignore")))

    inv_rec = Invoice(
        number=inv_number,
        company=company_filter or "",
        start_date=inv_start_date,
        end_date=inv_end_date,
        total_usd=float(total_invoice or 0.0),
        created_by=getattr(current_user, 'id', None),
    )
    db.session.add(inv_rec)
    # montar PDF da invoice
    # buscar dados da sua empresa (emitente)
    syscfg = SystemConfig.query.first()

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # header - your company (FROM)
    pdf.set_font("Arial", "B", 12)
    if syscfg and syscfg.my_company_name:
        pdf.cell(0, 6, _pdf_safe(syscfg.my_company_name), ln=1)
    if syscfg and syscfg.my_company_address:
        for line in (syscfg.my_company_address or "").splitlines():
            if line.strip():
                pdf.set_font("Arial", "", 9)
                pdf.cell(0, 5, _pdf_safe(line.strip()), ln=1)
    if syscfg and (syscfg.my_company_email or syscfg.my_company_phone):
        contact_parts = []
        if syscfg.my_company_email:
            contact_parts.append(syscfg.my_company_email)
        if syscfg.my_company_phone:
            contact_parts.append(syscfg.my_company_phone)
        pdf.cell(0, 5, _pdf_safe(" | ".join(contact_parts)), ln=1)
    pdf.ln(4)

    # invoice title and metadata
    pdf.set_font("Arial", "B", 14)
    pdf.cell(0, 8, "INVOICE", ln=1)

    pdf.set_font("Arial", "", 10)
    pdf.cell(0, 6, f"Invoice date: {inv_date}", ln=1)
    pdf.cell(0, 6, f"Invoice #: {inv_number}", ln=1)
    pdf.ln(4)

    # BILL TO (client)
    cfg_cli = CompanyConfig.query.filter_by(name=company_filter).first()
    pdf.set_font("Arial", "B", 10)
    pdf.cell(0, 6, "BILL TO:", ln=1)
    pdf.set_font("Arial", "", 9)
    if cfg_cli:
        if cfg_cli.invoice_address:
            for line in (cfg_cli.invoice_address or "").splitlines():
                if line.strip():
                    pdf.cell(0, 5, _pdf_safe(line.strip()), ln=1)
        else:
            pdf.cell(0, 5, _pdf_safe(cfg_cli.name), ln=1)
    else:
        pdf.cell(0, 5, _pdf_safe(company_filter or ""), ln=1)

    pdf.ln(4)

    # table header
    # OBS: FPDF "cell" não faz quebra de linha. Para não "estourar" a tabela e
    # mostrar o nome COMPLETO do device dentro da coluna, vamos desenhar a linha
    # com multi_cell e quebra manual (principalmente em '_' e '-').
    
    # === Tabela das linhas (uma linha por registro) ===
    # Coluna de data primeiro, como solicitado
    # Verifica se algum registro tem codigos de cobranca
    # A4 usable width = 190mm. Colunas somam exatamente 190.
    # Sem codigos: Date(22) Map(30) Device(50) Tipo(14) Incl(10) Splices(14) Dev$(24) Total(26) = 190
    # Com codigos: Date(20) Map(28) Device(42) Tipo(13) Incl(10) Splices(13) Dev$(22) Total(22) Codes(20) = 190
    has_billing = any(l.get("billing_codes") for l in lines)
    if has_billing:
        # Date(20)+Codes(28)+Map(25)+Device(39)+Incl(9)+Splices(12)+Dev$(24)+Total(33)=190
        col_widths = [20, 28, 25, 39, 9, 12, 24, 33]
        headers   = ["Date", "Codes", "Map", "Device", "Incl.", "Spl.", "Dev $", "Total"]
    else:
        col_widths = [22, 37, 57, 10, 14, 24, 26]
        headers   = ["Date", "Map", "Device", "Incl.", "Splices", "Dev $", "Total"]

    pdf.set_font("Arial", "B", 9)

    def _draw_table_header():
        for w, h in zip(col_widths, headers):
            pdf.cell(w, 7, _pdf_safe(h), border=1, align="C")
        pdf.ln(7)

    _draw_table_header()

    line_h = 6
    pdf.set_font("Arial", "", 8)

    for line in lines:
        row = [(line.get("launch_date") or "-")]
        if has_billing:
            row.append(_pdf_safe(", ".join(line.get("billing_codes") or [])))
        if line.get("_is_hour"):
            row += [
                _pdf_safe(line["map"] or "-"),
                _pdf_safe(line["device"] or "-"),
                "-",
                f"{line['_hours']}h",
                f"${line['_rate']:.2f}/h",
                f"${line['total_usd']:.2f}",
            ]
        else:
            row += [
                _pdf_safe(line["map"] or "-"),
                _pdf_safe(line["device"] or "-"),
                str(line["included"] if line["included"] is not None else "-"),
                str(line["splices"]),
                f"${line['price_device_usd']:.2f}",
                f"${line['total_usd']:.2f}",
            ]

        # quebra de página manual antes de desenhar a linha
        if pdf.get_y() + line_h > pdf.page_break_trigger:
            pdf.add_page()
            _draw_table_header()
            pdf.set_font("Arial", "", 9)

        for w, val in zip(col_widths, row):
            pdf.cell(w, line_h, _pdf_safe(str(val)), border=1)
        pdf.ln(line_h)

    pdf.ln(4)
    pdf.set_font("Arial", "B", 11)
    pdf.cell(0, 8, f"Invoice total: $ {total_invoice:.2f}", ln=1)

    # gerar bytes do PDF e salvar na Invoice para poder visualizar depois
    try:
        pdf_bytes = pdf.output(dest='S').encode('latin-1')
    except Exception:
        buf = BytesIO()
        pdf.output(buf)
        pdf_bytes = buf.getvalue()

    inv_rec.pdf_filename = f"{inv_number}.pdf"
    inv_rec.pdf_content_type = "application/pdf"
    inv_rec.pdf_data = pdf_bytes
    db.session.commit()

    # v207 — abre o PDF salvo; atualizar a página não cria outra invoice
    return redirect(url_for("invoice_pdf", iid=inv_rec.id))


# ═══════════════════════════════════════════════════════
# PAYROLL — Folhas de pagamento
# ═══════════════════════════════════════════════════════
# ── TABELAS DE PREÇOS DE SPLICERS POR PROJETO ───────────
# ═══════════════════════════════════════════════════════

def _get_splicer_pricing(user_id: int, project_id: int):
    """Retorna a tabela de preços de um splicer num projeto via assignment, ou None."""
    if not user_id or not project_id:
        return None
    assignment = SplicerPricingAssignment.query.filter_by(
        user_id=user_id, project_id=project_id
    ).first()
    return assignment.pricing if assignment else None


def _calc_splicer_cost(records, pricing):
    """Calcula custo total do splicer para uma lista de records usando sua tabela."""
    if not pricing:
        return None
    total = 0.0
    for r in records:
        total += pricing.total_for_record(int(r.splices or 0), r.type or r.device or "")
    return total


@app.route("/settings/project/<int:pid>/splicer-pricing", methods=["GET", "POST"])
@admin_required
def project_splicer_pricing(pid: int):
    """Gerencia tabelas de preços de splicers num projeto (many-to-many)."""
    project = Project.query.get_or_404(pid)
    comp_cfg = CompanyConfig.query.filter_by(name=project.company).first()
    company_id = comp_cfg.id if comp_cfg else 0

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()

        # ── Criar ou editar tabela de valores ──
        if action in ("add", "edit"):
            pricing_id = request.form.get("pricing_id")
            label = (request.form.get("label") or "").strip()
            included = int(request.form.get("included_splices") or 0)

            # Preços por dispositivo
            device_prices = {}
            i = 0
            while True:
                dev_name = request.form.get(f"dev_name_{i}")
                if dev_name is None:
                    break
                dev_name = dev_name.strip()
                try:
                    dev_price = float(request.form.get(f"dev_price_{i}") or 0)
                    if dev_name:
                        device_prices[dev_name] = dev_price
                except (ValueError, TypeError):
                    pass
                i += 1

            # Tiers de fusão
            tiers = []
            i = 0
            while True:
                min_raw = request.form.get(f"tier_min_{i}")
                if min_raw is None:
                    break
                try:
                    t_min = int(min_raw)
                    t_max_raw = (request.form.get(f"tier_max_{i}") or "").strip()
                    t_max = int(t_max_raw) if t_max_raw else None
                    t_price = float(request.form.get(f"tier_price_{i}") or 0)
                    tiers.append({"min": t_min, "max": t_max, "price": t_price})
                except (ValueError, TypeError):
                    pass
                i += 1

            if action == "edit" and pricing_id:
                sp = SplicerPricing.query.get(int(pricing_id))
                if sp and sp.project_id == pid:
                    sp.label = label or sp.label
                    sp.included_splices = included
                    sp.device_prices_json = json.dumps(device_prices)
                    sp.tiers_json = json.dumps(tiers)
                    db.session.commit()
                    flash(f"Tabela '{sp.label}' atualizada.", "success")
            else:
                sp = SplicerPricing(
                    project_id=pid,
                    label=label or "Nova tabela",
                    included_splices=included,
                    device_prices_json=json.dumps(device_prices),
                    tiers_json=json.dumps(tiers),
                )
                db.session.add(sp)
                db.session.commit()
                flash(f"Tabela '{sp.label}' criada.", "success")
            return redirect(url_for("project_splicer_pricing", pid=pid))

        # ── Remover tabela (cascata remove assignments) ──
        if action == "delete":
            pricing_id = int(request.form.get("pricing_id") or 0)
            sp = SplicerPricing.query.get(pricing_id)
            if sp and sp.project_id == pid:
                db.session.delete(sp)
                db.session.commit()
                flash("Tabela removida.", "success")
            return redirect(url_for("project_splicer_pricing", pid=pid))

        # ── Atribuir splicer a uma tabela ──
        if action == "assign":
            pricing_id = int(request.form.get("pricing_id") or 0)
            user_ids = request.form.getlist("user_ids")  # múltiplos splicers
            sp = SplicerPricing.query.get(pricing_id)
            if not sp or sp.project_id != pid:
                flash("Tabela inválida.", "danger")
                return redirect(url_for("project_splicer_pricing", pid=pid))
            added = 0
            for uid_raw in user_ids:
                try:
                    uid = int(uid_raw)
                except (ValueError, TypeError):
                    continue
                # Remove de outra tabela no mesmo projeto se existir
                old = SplicerPricingAssignment.query.filter_by(user_id=uid, project_id=pid).first()
                if old:
                    if old.pricing_id == pricing_id:
                        continue  # já está nesta tabela
                    db.session.delete(old)
                db.session.add(SplicerPricingAssignment(
                    pricing_id=pricing_id, user_id=uid, project_id=pid
                ))
                added += 1
            db.session.commit()
            flash(f"{added} splicer(s) atribuído(s) à tabela '{sp.label}'.", "success")
            return redirect(url_for("project_splicer_pricing", pid=pid))

        # ── Remover splicer de uma tabela ──
        if action == "unassign":
            assignment_id = int(request.form.get("assignment_id") or 0)
            a = SplicerPricingAssignment.query.get(assignment_id)
            if a and a.project_id == pid:
                db.session.delete(a)
                db.session.commit()
                flash("Splicer removido da tabela.", "success")
            return redirect(url_for("project_splicer_pricing", pid=pid))

    pricings = SplicerPricing.query.filter_by(project_id=pid).order_by(SplicerPricing.label).all()
    # Splicers já atribuídos a alguma tabela neste projeto
    all_assignments = SplicerPricingAssignment.query.filter_by(project_id=pid).all()
    assigned_user_ids = {a.user_id for a in all_assignments}
    all_splicers = (User.query.filter_by(is_admin=False, is_company_owner=False, is_active=True)
                    .filter(or_(User.is_montador.is_(None), User.is_montador == False))
                    .order_by(User.username).all())
    # Dispositivos do projeto (mesmo que o cliente vê)
    project_devices = DeviceType.query.filter_by(project_id=pid).order_by(DeviceType.name).all()
    # Fallback: dispositivos da empresa se projeto não tiver nenhum
    if not project_devices:
        project_devices = DeviceType.query.filter_by(company=project.company, project_id=None).order_by(DeviceType.name).all()

    return render_template(
        "project_splicer_pricing.html",
        project=project,
        company_id=company_id,
        pricings=pricings,
        all_splicers=all_splicers,
        assigned_user_ids=assigned_user_ids,
        all_assignments=all_assignments,
        project_devices=project_devices,
    )


@app.route("/api/project/<int:pid>/splicer-margin")
@admin_required
def api_splicer_margin(pid: int):
    """Retorna relatório de margem por splicer para um projeto no período informado."""
    project = Project.query.get_or_404(pid)
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    start_dt = datetime.fromisoformat(start_raw) if start_raw else None
    end_dt = datetime.fromisoformat(end_raw + "T23:59:59") if end_raw else None

    pricings = SplicerPricing.query.filter_by(project_id=pid).all()

    results = []
    seen_splicers = set()

    for pricing in pricings:
        for assignment in pricing.assignments:
            splicer_user = assignment.user
            if not splicer_user:
                continue
            splicer_name = splicer_user.splicer_name or splicer_user.username
            if splicer_name in seen_splicers:
                continue

        q = Record.query.filter(Record.project_id == pid, Record.splicer == splicer_name)
        if start_dt:
            q = q.filter(Record.created_date >= start_dt)
        if end_dt:
            q = q.filter(Record.created_date < end_dt + timedelta(days=1))

        records = q.all()
        total_splices = sum(r.splices or 0 for r in records)
        revenue = sum(r.total_usd or 0.0 for r in records)
        cost = _calc_splicer_cost(records, pricing) or 0.0
        margin = revenue - cost

        results.append({
            "splicer": splicer_name,
            "total_records": len(records),
            "total_splices": total_splices,
            "revenue_usd": round(revenue, 2),
            "cost_usd": round(cost, 2),
            "margin_usd": round(margin, 2),
            "margin_pct": round((margin / revenue * 100) if revenue > 0 else 0, 1),
            "included_splices": pricing.included_splices,
            "device_prices": pricing.get_device_prices(),
            "tiers": pricing.get_tiers(),
        })
        seen_splicers.add(splicer_name)

    # Splicers com produção mas sem tabela
    q_all = Record.query.filter(Record.project_id == pid)
    if start_dt:
        q_all = q_all.filter(Record.created_date >= start_dt)
    if end_dt:
        q_all = q_all.filter(Record.created_date < end_dt + timedelta(days=1))
    for r in q_all.all():
        name = r.splicer or ""
        if name and name not in seen_splicers:
            results.append({
                "splicer": name,
                "total_records": 1,
                "total_splices": int(r.splices or 0),
                "revenue_usd": round(float(r.total_usd or 0), 2),
                "cost_usd": None,
                "margin_usd": None,
                "margin_pct": None,
                "included_splices": None,
                "device_value": None,
                "tiers": [],
            })
            seen_splicers.add(name)

    results.sort(key=lambda x: x["splicer"])
    return jsonify({"project": project.name, "results": results})


@app.route("/project/<int:pid>/margin-report")
@admin_required
def project_margin_report(pid: int):
    """Relatório de margem por splicer — página completa."""
    project = Project.query.get_or_404(pid)
    comp_cfg = CompanyConfig.query.filter_by(name=project.company).first()
    company_id = comp_cfg.id if comp_cfg else 0
    return render_template("project_margin_report.html", project=project, company_id=company_id)
# ═══════════════════════════════════════════════════════

@app.route("/payroll")

@admin_required
def payroll_list():
    """Lista todas as folhas de pagamento."""
    status_filter = request.args.get("status") or None
    user_filter_raw = request.args.get("user_id") or None
    user_filter = int(user_filter_raw) if user_filter_raw and user_filter_raw.isdigit() else None

    q = Payroll.query
    if status_filter:
        q = q.filter(Payroll.status == status_filter)
    if user_filter:
        q = q.filter(Payroll.user_id == user_filter)

    payrolls = q.order_by(Payroll.created_at.desc()).all()
    splicers = User.query.filter_by(is_admin=False, is_company_owner=False).order_by(User.username).all()
    return render_template("payroll.html",
                           payrolls=payrolls,
                           splicers=splicers,
                           status_filter=status_filter or "",
                           user_filter=user_filter or "")


@app.route("/payroll/new", methods=["GET", "POST"])
@admin_required
def payroll_new():
    """Cria uma nova folha de pagamento para um splicer."""
    splicers = User.query.filter_by(is_admin=False, is_company_owner=False).order_by(User.username).all()
    projects = Project.query.order_by(Project.company, Project.name).all()

    if request.method == "POST":
        user_id_raw = (request.form.get("user_id") or "").strip()
        start_raw = (request.form.get("start_date") or "").strip()
        end_raw = (request.form.get("end_date") or "").strip()
        project_id_raw = (request.form.get("project_id") or "").strip()
        notes = (request.form.get("notes") or "").strip() or None

        if not user_id_raw or not start_raw or not end_raw:
            flash("Splicer, data início e data fim são obrigatórios.", "danger")
            return render_template("payroll_new.html", splicers=splicers, projects=projects)

        try:
            splicer_user = User.query.get(int(user_id_raw))
            start_date = date.fromisoformat(start_raw)
            end_date = date.fromisoformat(end_raw)
        except Exception:
            flash("Dados inválidos.", "danger")
            return render_template("payroll_new.html", splicers=splicers, projects=projects)

        if end_date < start_date:
            flash("Data fim deve ser maior que data início.", "danger")
            return render_template("payroll_new.html", splicers=splicers, projects=projects)

        project_id = int(project_id_raw) if project_id_raw.isdigit() else None
        project = Project.query.get(project_id) if project_id else None
        company = project.company if project else None

        # ── v122: Montador → folha pelas caixas montadas no período ──
        if splicer_user and getattr(splicer_user, "is_montador", False):
            entries = _montagem_query(splicer_user.id, start_date, end_date, project_id, company).all()
            total_boxes = sum(int(e.quantity or 0) for e in entries)
            total_amount = round(sum(float(e.total_usd or 0.0) for e in entries), 2)
            payment_days = getattr(project, "payment_days", None) or 30
            due_date = end_date + __import__("datetime").timedelta(days=payment_days)
            payroll = Payroll(
                user_id=splicer_user.id,
                start_date=start_date,
                end_date=end_date,
                project_id=project_id,
                company=company,
                total_records=len(entries),
                total_splices=total_boxes,      # para montador: total de CAIXAS
                total_amount_usd=total_amount,
                payment_days=payment_days,
                due_date=due_date,
                status="pending",
                created_by=current_user.id,
                notes=notes,
                splicer_cost_usd=total_amount,
                plan_name="Montagem (por caixa)",
            )
            db.session.add(payroll)
            db.session.commit()
            mname = splicer_user.splicer_name or splicer_user.username
            flash(f"Payroll criado para o montador {mname}: {total_boxes} caixas em {len(entries)} lançamentos, $ {total_amount:.2f}.", "success")
            return redirect(url_for("payroll_list"))

        # Calcular totais dos lançamentos do splicer no período
        splicer_name = splicer_user.splicer_name or splicer_user.username
        q = Record.query.filter(
            Record.splicer == splicer_name,
            Record.created_date >= datetime.combine(start_date, datetime.min.time()),
            Record.created_date <= datetime.combine(end_date, datetime.max.time()),
        )
        if project_id:
            q = q.filter(Record.project_id == project_id)
        elif company:
            q = q.filter(Record.company == company)

        records = q.all()
        total_records = len(records)
        total_splices = sum(r.splices or 0 for r in records)
        total_amount = sum(r.total_usd or 0.0 for r in records)

        # Custo do splicer (modalidade de pagamento)
        splicer_plan = _get_splicer_pricing(splicer_user.id, project_id) if project_id else None
        splicer_cost = _calc_splicer_cost(records, splicer_plan)

        # Prazo de pagamento
        payment_days = getattr(project, "payment_days", None) or 30
        due_date = end_date + __import__("datetime").timedelta(days=payment_days)

        payroll = Payroll(
            user_id=splicer_user.id,
            start_date=start_date,
            end_date=end_date,
            project_id=project_id,
            company=company,
            total_records=total_records,
            total_splices=total_splices,
            total_amount_usd=total_amount,
            payment_days=payment_days,
            due_date=due_date,
            status="pending",
            created_by=current_user.id,
            notes=notes,
            splicer_cost_usd=splicer_cost,
            pricing_id=splicer_plan.id if splicer_plan else None,
            plan_name=splicer_plan.label if splicer_plan else None,
        )
        db.session.add(payroll)
        db.session.commit()
        flash(f"Payroll criado para {splicer_name}: {total_records} lançamentos, $ {total_amount:.2f}.", "success")
        return redirect(url_for("payroll_list"))

    return render_template("payroll_new.html", splicers=splicers, projects=projects)


@app.route("/payroll/<int:pid>/pay", methods=["POST"])
@admin_required
def payroll_mark_paid(pid: int):
    """Marca uma folha como paga."""
    p = Payroll.query.get_or_404(pid)
    if p.status == "paid":
        flash("Este payroll já foi marcado como pago.", "warning")
    else:
        p.status = "paid"
        p.paid_at = datetime.utcnow()
        p.paid_by = current_user.id
        db.session.commit()
        flash("Payroll marcado como pago.", "success")
    return redirect(url_for("payroll_list"))


@app.route("/payroll/<int:pid>/cancel", methods=["POST"])
@admin_required
def payroll_cancel(pid: int):
    """Cancela uma folha de pagamento."""
    p = Payroll.query.get_or_404(pid)
    if p.status == "paid":
        flash("Não é possível cancelar um payroll já pago.", "danger")
    else:
        p.status = "cancelled"
        db.session.commit()
        flash("Payroll cancelado.", "warning")
    return redirect(url_for("payroll_list"))


@app.route("/payroll/<int:pid>/delete", methods=["POST"])
@admin_required
def payroll_delete(pid: int):
    """Remove uma folha de pagamento."""
    p = Payroll.query.get_or_404(pid)
    db.session.delete(p)
    db.session.commit()
    flash("Payroll removido.", "success")
    return redirect(url_for("payroll_list"))



@app.route("/payroll/<int:pid>/pdf")
@admin_required
def payroll_pdf(pid: int):
    """Gera PDF profissional do payroll para envio ao splicer."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    import io

    p = Payroll.query.get_or_404(pid)
    if getattr(p.user, "is_montador", False):
        return _montador_payroll_pdf(p)  # v122
    syscfg = SystemConfig.query.first()
    splicer_name = p.user.splicer_name or p.user.username

    q = Record.query.filter(
        Record.splicer == splicer_name,
        Record.created_date >= datetime.combine(p.start_date, datetime.min.time()),
        Record.created_date <= datetime.combine(p.end_date, datetime.max.time()),
    )
    if p.project_id:
        q = q.filter(Record.project_id == p.project_id)
    elif p.company:
        q = q.filter(Record.company == p.company)
    records = q.order_by(Record.created_date).all()

    C_DARK   = rl_colors.HexColor("#0f0f1a")
    C_PURPLE = rl_colors.HexColor("#7c3aed")
    C_GREY   = rl_colors.HexColor("#6b7280")
    C_LIGHT  = rl_colors.HexColor("#f8f8fc")
    C_WHITE  = rl_colors.white
    C_GREEN  = rl_colors.HexColor("#059669")
    C_ORANGE = rl_colors.HexColor("#d97706")
    C_ROW_ALT= rl_colors.HexColor("#f3f4f6")
    C_BORDER = rl_colors.HexColor("#e5e7eb")
    BASE = getSampleStyleSheet()["Normal"]

    def PS(name, **kw):
        d = dict(fontName="Helvetica",fontSize=10,textColor=C_DARK,leading=14,parent=BASE)
        d.update(kw)
        return ParagraphStyle(name, **d)

    S_TH  = PS("th2", fontName="Helvetica-Bold",fontSize=8, textColor=C_WHITE, leading=10,alignment=TA_CENTER)
    S_TD  = PS("td2", fontName="Helvetica",     fontSize=8, textColor=C_DARK,  leading=10)
    S_TDR = PS("tdr2",fontName="Helvetica",     fontSize=8, textColor=C_DARK,  leading=10,alignment=TA_RIGHT)
    S_TDC = PS("tdc2",fontName="Helvetica",     fontSize=8, textColor=C_DARK,  leading=10,alignment=TA_CENTER)
    S_TL  = PS("tl2", fontName="Helvetica-Bold",fontSize=9, textColor=C_WHITE, leading=12)
    S_TR  = PS("tr2", fontName="Helvetica-Bold",fontSize=9, textColor=C_WHITE, leading=12,alignment=TA_RIGHT)
    S_NOTE= PS("nt2", fontName="Helvetica",     fontSize=8, textColor=C_GREY,  leading=11)
    S_LBL = PS("lb2", fontName="Helvetica-Bold",fontSize=8, textColor=C_GREY,  leading=11,spaceAfter=1)
    S_VAL = PS("vl2", fontName="Helvetica",     fontSize=11,textColor=C_DARK,  leading=15)
    S_VLB = PS("vb2", fontName="Helvetica-Bold",fontSize=13,textColor=C_DARK,  leading=18)

    company_name  = (syscfg.my_company_name  if syscfg else None) or "SPLICER"
    company_addr  = (syscfg.my_company_address if syscfg else None) or ""
    company_email = (syscfg.my_company_email if syscfg else None) or ""
    company_phone = (syscfg.my_company_phone if syscfg else None) or ""
    sub_parts = [x for x in [company_addr, company_email, company_phone] if x]

    status_map   = {"pending":"PENDENTE","paid":"PAGO","cancelled":"CANCELADO"}
    status_text  = status_map.get(p.status, p.status.upper())
    status_color = C_GREEN if p.status=="paid" else (C_ORANGE if p.status=="pending" else C_GREY)

    period_str  = f"{p.start_date.strftime('%d/%m/%Y')} → {p.end_date.strftime('%d/%m/%Y')}"
    due_str     = p.due_date.strftime('%d/%m/%Y') if p.due_date else "—"
    project_str = p.project.name if p.project else (p.company or "Todos os projetos")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
        leftMargin=20*mm, rightMargin=20*mm, topMargin=20*mm, bottomMargin=20*mm,
        title=f"Payroll #{p.id:04d} — {splicer_name}")
    W = A4[0] - 40*mm
    story = []

    # Header
    hdr = Table([[
        Paragraph(company_name, PS("cnx",fontName="Helvetica-Bold",fontSize=16,textColor=C_DARK,leading=20)),
        Paragraph(f"PAYROLL  #{p.id:04d}", PS("pidx",fontName="Helvetica-Bold",fontSize=20,textColor=C_PURPLE,leading=24,alignment=TA_RIGHT)),
    ]],colWidths=[W*0.55,W*0.45])
    hdr.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"MIDDLE"),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
    story.append(hdr)
    if sub_parts:
        story.append(Paragraph(" · ".join(sub_parts), PS("addrx",fontName="Helvetica",fontSize=9,textColor=C_GREY,leading=13)))
    story.append(Spacer(1,4*mm))
    story.append(HRFlowable(width="100%",thickness=2,color=C_PURPLE,spaceAfter=5*mm))

    # Info cards
    cw = W/3
    def cell(lbl,val,vs=None):
        return Table([[Paragraph(lbl,S_LBL)],[Paragraph(val,vs or S_VAL)]],colWidths=[cw-4*mm])
    def cards(row):
        t = Table([row],colWidths=[cw]*3)
        t.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,-1),C_LIGHT),
            ("LEFTPADDING",(0,0),(-1,-1),5*mm),("RIGHTPADDING",(0,0),(-1,-1),3*mm),
            ("TOPPADDING",(0,0),(-1,-1),3*mm),("BOTTOMPADDING",(0,0),(-1,-1),3*mm),
            ("VALIGN",(0,0),(-1,-1),"TOP"),
            ("LINEAFTER",(0,0),(1,0),0.5,C_BORDER),("BOX",(0,0),(-1,-1),0.5,C_BORDER),
        ]))
        return t
    story.append(cards([cell("SPLICER",splicer_name,S_VLB),cell("PERÍODO",period_str),cell("PROJETO / EMPRESA",project_str)]))
    story.append(Spacer(1,2*mm))
    story.append(cards([
        cell("VENCIMENTO",due_str),
        cell("PRAZO DE PAGAMENTO",f"{p.payment_days} dias"),
        cell("STATUS",status_text,PS("stx2",fontName="Helvetica-Bold",fontSize=11,textColor=status_color,leading=15)),
    ]))
    story.append(Spacer(1,6*mm))

    # Totals
    tw = W/3
    tot_tbl = Table([
        [Paragraph(str(p.total_records),PS("v1x",fontName="Helvetica-Bold",fontSize=26,textColor=C_PURPLE,leading=30,alignment=TA_CENTER)),
         Paragraph(str(p.total_splices), PS("v2x",fontName="Helvetica-Bold",fontSize=26,textColor=C_PURPLE,leading=30,alignment=TA_CENTER)),
         Paragraph(f"$ {p.total_amount_usd:,.2f}",PS("v3x",fontName="Helvetica-Bold",fontSize=20,textColor=C_GREEN,leading=24,alignment=TA_CENTER))],
        [Paragraph("LANÇAMENTOS",PS("l1x",fontName="Helvetica",fontSize=8,textColor=rl_colors.HexColor("#9ca3af"),leading=10,alignment=TA_CENTER)),
         Paragraph("FUSÕES",     PS("l2x",fontName="Helvetica",fontSize=8,textColor=rl_colors.HexColor("#9ca3af"),leading=10,alignment=TA_CENTER)),
         Paragraph("VALOR TOTAL USD",PS("l3x",fontName="Helvetica",fontSize=8,textColor=rl_colors.HexColor("#9ca3af"),leading=10,alignment=TA_CENTER))],
    ],colWidths=[tw]*3)
    tot_tbl.setStyle(TableStyle([
        ("BACKGROUND",(0,0),(-1,-1),C_DARK),
        ("TOPPADDING",(0,0),(-1,0),5*mm),("BOTTOMPADDING",(0,0),(-1,0),2*mm),
        ("TOPPADDING",(0,1),(-1,1),1*mm),("BOTTOMPADDING",(0,1),(-1,1),5*mm),
        ("LEFTPADDING",(0,0),(-1,-1),4*mm),("RIGHTPADDING",(0,0),(-1,-1),4*mm),
        ("LINEAFTER",(0,0),(1,-1),0.5,rl_colors.HexColor("#2d2d4e")),
    ]))
    story += [tot_tbl, Spacer(1,6*mm)]
    story.append(Paragraph("DETALHAMENTO DOS LANÇAMENTOS",PS("secx",fontName="Helvetica-Bold",fontSize=9,textColor=C_PURPLE,leading=12,spaceAfter=3*mm)))

    CW = [22*mm,32*mm,34*mm,22*mm,17*mm,18*mm,18*mm,20*mm]
    rows = [[Paragraph(h,S_TH) for h in ["DATA","MAPA","DEVICE","TIPO","FUSÕES","$ FUSÕES","$ DEVICE","$ TOTAL"]]]
    for r in records:
        rows.append([
            Paragraph(r.created_date.strftime("%d/%m/%Y") if r.created_date else "—",S_TDC),
            Paragraph((r.map or "—")[:25],S_TD),
            Paragraph((r.device or "—")[:28],S_TD),
            Paragraph((r.type or "—")[:16],S_TDC),
            Paragraph(str(r.splices or 0),S_TDC),
            Paragraph(f"${r.price_splices_usd or 0:.2f}",S_TDR),
            Paragraph(f"${r.price_device_usd or 0:.2f}",S_TDR),
            Paragraph(f"${r.total_usd or 0:.2f}",S_TDR),
        ])
    nr = len(rows)
    rows.append([
        Paragraph("TOTAL GERAL",S_TL),Paragraph("",S_NOTE),Paragraph("",S_NOTE),Paragraph("",S_NOTE),
        Paragraph(str(sum(r.splices or 0 for r in records)),S_TR),
        Paragraph(f"${sum(r.price_splices_usd or 0 for r in records):.2f}",S_TR),
        Paragraph(f"${sum(r.price_device_usd or 0 for r in records):.2f}",S_TR),
        Paragraph(f"${sum(r.total_usd or 0 for r in records):.2f}",S_TR),
    ])
    if not records:
        rows.append([Paragraph("Nenhum lançamento encontrado.",S_NOTE)]+[Paragraph("",S_NOTE)]*7)
    rt = Table(rows,colWidths=CW,repeatRows=1)
    ts2 = TableStyle([
        ("BACKGROUND",(0,0),(-1,0),C_PURPLE),
        ("TOPPADDING",(0,0),(-1,0),3*mm),("BOTTOMPADDING",(0,0),(-1,0),3*mm),
        ("TOPPADDING",(0,1),(-1,-2),2*mm),("BOTTOMPADDING",(0,1),(-1,-2),2*mm),
        ("LEFTPADDING",(0,0),(-1,-1),2*mm),("RIGHTPADDING",(0,0),(-1,-1),2*mm),
        ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
        ("GRID",(0,0),(-1,-2),0.3,C_BORDER),
        ("BACKGROUND",(0,nr),(-1,nr),C_DARK),
        ("TOPPADDING",(0,nr),(-1,nr),3*mm),("BOTTOMPADDING",(0,nr),(-1,nr),3*mm),
        ("SPAN",(0,nr),(3,nr)),
    ])
    for i in range(1,nr):
        if i%2==0: ts2.add("BACKGROUND",(0,i),(-1,i),C_ROW_ALT)
    rt.setStyle(ts2)
    story += [rt, Spacer(1,8*mm)]

    if p.notes:
        story += [HRFlowable(width="100%",thickness=0.5,color=C_BORDER,spaceAfter=3*mm),
                  Paragraph("OBSERVAÇÕES",PS("nhx",fontName="Helvetica-Bold",fontSize=8,textColor=C_GREY,leading=11,spaceAfter=2*mm)),
                  Paragraph(p.notes,S_NOTE),Spacer(1,6*mm)]

    story.append(HRFlowable(width="100%",thickness=0.5,color=C_BORDER,spaceAfter=3*mm))
    ft = Table([[
        Paragraph(f"Gerado em {datetime.utcnow().strftime('%d/%m/%Y %H:%M')} UTC  —  {company_name}", S_NOTE),
        Paragraph(f"Payroll #{p.id:04d}",PS("frx",fontName="Helvetica",fontSize=8,textColor=C_GREY,leading=11,alignment=TA_RIGHT)),
    ]],colWidths=[W*0.7,W*0.3])
    ft.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"MIDDLE")]))
    story.append(ft)

    doc.build(story)
    buf.seek(0)
    filename = f"payroll_{p.id:04d}_{splicer_name.replace(' ','_')}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)



@app.route("/payroll/<int:pid>/detail")
@admin_required
def payroll_detail(pid: int):
    """Detalhe de um payroll: lista os lançamentos do período."""
    p = Payroll.query.get_or_404(pid)
    if getattr(p.user, "is_montador", False):  # v122
        entries = _montagem_query(p.user_id, p.start_date, p.end_date, p.project_id, p.company) \
            .order_by(MontagemEntry.work_date, MontagemEntry.id).all()
        return render_template("payroll_detail_montador.html", payroll=p, entries=entries)
    splicer_name = p.user.splicer_name or p.user.username
    q = Record.query.filter(
        Record.splicer == splicer_name,
        Record.created_date >= datetime.combine(p.start_date, datetime.min.time()),
        Record.created_date <= datetime.combine(p.end_date, datetime.max.time()),
    )
    if p.project_id:
        q = q.filter(Record.project_id == p.project_id)
    elif p.company:
        q = q.filter(Record.company == p.company)
    records = q.order_by(Record.created_date).all()
    return render_template("payroll_detail.html", payroll=p, records=records)



@app.route("/export/excel")
@login_required
def export_excel():
    """Exporta os dados de produção em formato Excel (CSV) por empresa e período.

    O arquivo contém: nome do mapa, nome do dispositivo e número de fusões,
    já somados por mapa/dispositivo dentro do filtro.
    """
    company_filter = request.args.get("company") or None
    splicer_filter = request.args.get("splicer") or None
    map_filter = request.args.get("map") or None
    device_filter = request.args.get("device") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    if not company_filter:
        flash("To export Excel, select a company in the filter.", "danger")
        return redirect(url_for("index"))

    query = Record.query

    if company_filter:
        query = query.filter(Record.company == company_filter)
    if splicer_filter:
        query = query.filter(Record.splicer == splicer_filter)
    if map_filter:
        query = query.filter(Record.map == map_filter)

    start_dt = None
    end_dt = None
    if start_raw:
        try:
            start_dt = datetime.fromisoformat(start_raw)
            query = query.filter(Record.created_date >= start_dt)
        except ValueError:
            start_dt = None
    if end_raw:
        try:
            end_dt = datetime.fromisoformat(end_raw)
            query = query.filter(Record.created_date < end_dt + timedelta(days=1))
        except ValueError:
            end_dt = None

    # se não for admin, força o filtro para o próprio splicer
    if not getattr(current_user, "is_admin", False):
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        query = query.filter(Record.splicer == enforced_splicer)

    records = query.order_by(Record.created_date.asc().nullslast(), Record.id.asc()).all()

    if not records:
        flash("No records found for this filter.", "warning")
        return redirect(url_for("index"))

    # agrupar por mapa + dispositivo + data
    grouped = {}
    devices_unique = set()
    for r in records:
        map_name = (r.map or "").strip()
        device_name = (r.device or "").strip()
        date_value = r.created_date.date().isoformat() if r.created_date else None

        key = (map_name, device_name, date_value)
        if key not in grouped:
            grouped[key] = {
                "map": map_name or "-",
                "device": device_name or "-",
                "date": date_value or "",
                "splices": 0,
            }
        grouped[key]["splices"] += int(r.splices or 0)

        if device_name:
            devices_unique.add(device_name)

    lines = list(grouped.values())
    lines.sort(key=lambda x: (x["date"], x["map"], x["device"]))

    # gerar planilha Excel (XLSX) em memória
    wb = Workbook()
    ws = wb.active
    ws.title = "Production"

    # cabeçalho (Date | Map | Device | Splices)
    headers = ["Date", "Map", "Device", "Splices"]
    ws.append(headers)

    # linhas de dados
    total_splices = 0
    for line in lines:
        ws.append([line["date"], line["map"], line["device"], line["splices"]])
        total_splices += int(line["splices"] or 0)

    # linhas de totais
    total_devices = len(devices_unique)
    ws.append([])
    total_row_devices = ws.max_row + 1
    ws.cell(row=total_row_devices, column=1, value="TOTAL DEVICES")
    ws.cell(row=total_row_devices, column=2, value=total_devices)

    total_row_splices = total_row_devices + 1
    ws.cell(row=total_row_splices, column=1, value="TOTAL SPLICES")
    ws.cell(row=total_row_splices, column=4, value=total_splices)

    # aplicar estilos (negrito cabeçalho e totais, bordas)
    thin = Side(border_style="thin", color="000000")
    border = Border(top=thin, left=thin, right=thin, bottom=thin)

    # cabeçalho em negrito
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True)
        cell.border = border

    # dados + bordas
    last_row = total_row_splices
    for row in range(2, last_row + 1):
        for col in range(1, 5):
            cell = ws.cell(row=row, column=col)
            # destacar totais
            if row in (total_row_devices, total_row_splices):
                cell.font = Font(bold=True)
            cell.border = border

    # autoajustar largura das colunas
    for col in range(1, 5):
        max_len = 0
        col_letter = ws.cell(row=1, column=col).column_letter
        for row in range(1, last_row + 1):
            val = ws.cell(row=row, column=col).value
            if val is None:
                continue
            max_len = max(max_len, len(str(val)))
        ws.column_dimensions[col_letter].width = max_len + 2

    buf = BytesIO()
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"splicer_{company_filter or 'all'}_{datetime.utcnow().strftime('%Y%m%d')}.xlsx"
    return send_file(buf, as_attachment=True, download_name=filename, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
@app.route("/record/<int:rid>/delete", methods=["POST"])
@login_required
def record_delete(rid: int):
    rec = Record.query.get_or_404(rid)

    # Apenas admin pode apagar qualquer registro.
    # Usuário comum só pode apagar o próprio lançamento.
    if not getattr(current_user, "is_admin", False):
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        if rec.splicer != enforced_splicer:
            abort(403)

    # Apaga primeiro as fotos vinculadas a esse lançamento.
    # Isso evita erro de integridade no PostgreSQL, pois a FK de record_photo
    # não aceita valor NULL em record_id.
    RecordPhoto.query.filter_by(record_id=rec.id).delete(synchronize_session=False)

    db.session.delete(rec)
    db.session.commit()
    flash("Registro removido.", "success")
    return redirect(url_for("index"))



@app.route("/expenses", methods=["GET", "POST"])
@login_required
def expenses():
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)

    # Apenas admin ou usuários com permissão explícita podem acessar despesas
    if not is_admin and not getattr(current_user, 'can_access_expenses', False):
        flash("Você não tem permissão para acessar o módulo de despesas.", "danger")
        return redirect(url_for("index"))

    if request.method == "POST":
        description = (request.form.get("description") or "").strip()
        category = (request.form.get("category") or "").strip()
        amount_raw = (request.form.get("amount") or "").replace(",", ".")
        date_raw = request.form.get("date") or ""

        if not description:
            flash("Descrição é obrigatória.", "danger")
            return redirect(url_for("expenses"))

        try:
            amount = float(amount_raw)
        except ValueError:
            flash("Valor inválido para despesa.", "danger")
            return redirect(url_for("expenses"))

        if amount <= 0:
            flash("O valor da despesa deve ser maior que zero.", "danger")
            return redirect(url_for("expenses"))

        try:
            if date_raw:
                y, m, d = map(int, date_raw.split("-"))
                d = date(y, m, d)
            else:
                d = date.today()
        except Exception:
            d = date.today()

        exp = Expense(
            user_id=current_user.id,
            description=description,
            category=category or None,
            amount=amount,
            date=d,
        )
        db.session.add(exp)
        db.session.commit()
        flash("Despesa lançada com sucesso.", "success")
        return redirect(url_for("expenses"))

    user_filter = request.args.get("user_id") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    q = Expense.query

    show_paid = (request.args.get("show_paid") == "1")

    # por padrão mostra só despesas em aberto; com show_paid=1 mostra pagas
    if show_paid:
        q = q.filter(Expense.paid == True)
    else:
        q = q.filter(Expense.paid == False)

    if is_admin:
        if user_filter:
            try:
                q = q.filter(Expense.user_id == int(user_filter))
            except ValueError:
                pass
    else:
        q = q.filter(Expense.user_id == current_user.id)

    if start_raw:
        try:
            y, m, d = map(int, start_raw.split("-"))
            q = q.filter(Expense.date >= date(y, m, d))
        except Exception:
            pass

    if end_raw:
        try:
            y, m, d = map(int, end_raw.split("-"))
            q = q.filter(Expense.date <= date(y, m, d))
        except Exception:
            pass

    q = q.order_by(Expense.date.desc(), Expense.id.desc())
    expenses_list = q.all()
    total_amount = sum(e.amount for e in expenses_list)

    per_user = []
    users_for_filter = []

    if is_admin:
        agg_q = (
            db.session.query(
                User.id,
                User.username,
                User.splicer_name,
                func.sum(Expense.amount).label("total")
            )
            .join(Expense, Expense.user_id == User.id)
        )

        if show_paid:
            agg_q = agg_q.filter(Expense.paid == True)
        else:
            agg_q = agg_q.filter(Expense.paid == False)


        if start_raw:
            try:
                y, m, d = map(int, start_raw.split("-"))
                agg_q = agg_q.filter(Expense.date >= date(y, m, d))
            except Exception:
                pass

        if end_raw:
            try:
                y, m, d = map(int, end_raw.split("-"))
                agg_q = agg_q.filter(Expense.date <= date(y, m, d))
            except Exception:
                pass

        agg_q = agg_q.group_by(User.id, User.username, User.splicer_name)
        per_user = agg_q.all()

        users_for_filter = User.query.order_by(User.username).all()

    return render_template(
        "expenses.html",
        expenses=expenses_list,
        total_amount=total_amount,
        per_user=per_user,
        users_for_filter=users_for_filter,
        user_filter=user_filter,
        start_raw=start_raw,
        end_raw=end_raw,
        show_paid=show_paid,
    )


@app.route("/expenses/mark_paid", methods=["POST"])
@login_required
def expenses_mark_paid():
    is_admin = getattr(current_user, "is_admin", False)
    if not is_admin:
        flash("Acesso negado.", "danger")
        return redirect(url_for("expenses"))

    user_filter = request.form.get("user_id") or None
    start_raw = request.form.get("start") or None
    end_raw = request.form.get("end") or None

    q = Expense.query.filter(Expense.paid == False)

    if user_filter:
        try:
            q = q.filter(Expense.user_id == int(user_filter))
        except ValueError:
            pass

    if start_raw:
        try:
            y, m, d = map(int, start_raw.split("-"))
            q = q.filter(Expense.date >= date(y, m, d))
        except Exception:
            pass

    if end_raw:
        try:
            y, m, d = map(int, end_raw.split("-"))
            q = q.filter(Expense.date <= date(y, m, d))
        except Exception:
            pass

    try:
        updated = q.update(
            {
                Expense.paid: True,
                Expense.paid_at: datetime.utcnow(),
                Expense.paid_by: current_user.id,
            },
            synchronize_session=False,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        updated = 0

    flash(f"{updated} despesas marcadas como pagas.", "success")
    return redirect(url_for("expenses", user_id=user_filter or "", start=start_raw or "", end=end_raw or ""))



@app.route("/expenses/delete/<int:expense_id>", methods=["POST"])
@login_required
def expenses_delete(expense_id):
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)

    # Apenas admin ou usuários com permissão explícita podem acessar despesas
    if not is_admin and not getattr(current_user, 'can_access_expenses', False):
        flash("Você não tem permissão para acessar o módulo de despesas.", "danger")
        return redirect(url_for("index"))

    exp = Expense.query.get_or_404(expense_id)

    # Splicer só pode excluir as próprias despesas
    if not is_admin and exp.user_id != current_user.id:
        flash("Você não pode excluir despesas de outro usuário.", "danger")
        return redirect(url_for("expenses"))

    try:
        db.session.delete(exp)
        db.session.commit()
        flash("Despesa excluída com sucesso.", "success")
    except Exception:
        db.session.rollback()
        flash("Erro ao excluir despesa.", "danger")

    return redirect(request.referrer or url_for("expenses"))




def _current_user_company_name():
    """Devolve o nome da empresa do usuário logado (compatível com versões antigas)."""
    return getattr(current_user, "company_name", None) or getattr(current_user, "company", None)



def _same_company(a, b) -> bool:
    n = lambda x: " ".join((x or "").replace("\xa0", " ").split()).casefold()
    return bool(n(a)) and n(a) == n(b)


def ensure_record_access(rec):
    """v207 — quem pode ver a caixa e as fotos dela: admin, o próprio splicer, ou quem tem acesso ao mapa."""
    if getattr(current_user, "is_admin", False):
        return
    me = getattr(current_user, "splicer_name", None) or current_user.username
    if (rec.splicer or "") == me and not getattr(current_user, "is_company_owner", False):
        return
    mp = None
    if rec.map:
        q = CompanyMap.query.filter_by(name=rec.map, company=rec.company)
        if rec.project_id is not None:
            mp = q.filter_by(project_id=rec.project_id).first()
        mp = mp or q.first()
    if mp is not None:
        ensure_map_access(mp)
    elif not _same_company(_current_user_company_name(), rec.company):
        abort(403)


def ensure_map_access(mp: CompanyMap):
    """Garante que o usuário logado pode acessar o mapa informado.

    Regras:
    - Admin: acesso total;
    - Dono da empresa (is_company_owner): mapas da própria empresa;
    - Caso exista pelo menos um splicer configurado em mp.allowed_splicers,
      somente usuários presentes nessa lista podem acessar;
    - Caso não exista nenhum splicer configurado, qualquer usuário autenticado
      pode acessar o mapa (a proteção fica só por login).
    """
    if not current_user.is_authenticated:
        abort(403)

    # v163 — Construção: só os mapas/empresa liberados para ela
    if _is_construcao_only():
        if mp.id not in _cons_allowed_map_ids():
            abort(403)
        return

    # Admin: acesso total
    if getattr(current_user, "is_admin", False):
        return

    # v207 — dono de empresa: só os mapas da própria empresa
    if getattr(current_user, "is_company_owner", False):
        if not _same_company(_current_user_company_name(), mp.company):
            abort(403)
        return

    # Se houver lista de splicers configurada, exige que o usuário esteja nela
    if mp.allowed_splicers and current_user not in mp.allowed_splicers:
        abort(403)


def _map_centro(mp, focus_id=None):
    """v215 — meio do mapa (mediana), para abrir já no lugar certo em vez de carregar o mapa-múndi."""
    try:
        q = db.session.query(Record.id, Record.latitude, Record.longitude).filter(
            Record.map == mp.name, Record.latitude.isnot(None), Record.longitude.isnot(None))
        if mp.company:
            q = q.filter(Record.company == mp.company)
        pts = q.all()
        for i, la, lo in pts:
            if i == focus_id:
                return [la, lo, 18]
        if pts:
            return [sorted(p[1] for p in pts)[len(pts) // 2], sorted(p[2] for p in pts)[len(pts) // 2], 15]
    except Exception:
        db.session.rollback()
    return [0, 0, 2]


@app.route("/maps/<int:map_id>/view")
@login_required
def map_view(map_id):
    mp = CompanyMap.query.get_or_404(map_id)

    ensure_map_access(mp)

    # ID opcional de um dispositivo para focar o mapa ao carregar
    focus_record_id = request.args.get("focus_record", type=int)

    return render_template("map_view.html", map_obj=mp, focus_record_id=focus_record_id, centro=_map_centro(mp, focus_record_id))

@app.route("/x1/<int:map_id>")
@app.route("/m2/<int:map_id>")
@login_required
def map_view_fresh(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)
    focus_record_id = request.args.get("focus_record", type=int)
    resp = make_response(render_template("map_view.html", map_obj=mp, focus_record_id=focus_record_id, centro=_map_centro(mp, focus_record_id)))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

@app.route("/maps/<int:map_id>/delete", methods=["POST"])
@login_required
def delete_map(map_id):
    """
    DESABILITADO: exclusão de mapas foi bloqueada para evitar perda acidental
    de dados de produção. Esta rota existe apenas para compatibilidade, mas
    não executa nenhuma remoção.
    """
    flash("A exclusão de mapas está desabilitada para proteger seus dados. Entre em contato com o administrador do sistema se realmente precisar remover um mapa.", "warning")
    return redirect(url_for("my_maps"))




@app.route("/maps/<int:map_id>/section_colors", methods=["GET", "POST"])
@login_required
def map_section_colors(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)

    # Modo leitura: qualquer usuário com acesso ao mapa pode ler as cores
    if request.method == "GET":
        try:
            colors = json.loads(mp.section_colors_json or "{}")
            if not isinstance(colors, dict):
                colors = {}
        except Exception:
            colors = {}
        return jsonify({"ok": True, "colors": colors})

    # Modo escrita: apenas admin ou dono da empresa podem alterar as cores das seções
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False)) and _current_user_company_name() == mp.company
    if not is_admin:
        abort(403)

    try:
        payload = request.get_json(force=True, silent=False) or {}
        colors = payload.get("colors") or {}
        if not isinstance(colors, dict):
            raise ValueError("Formato inválido")
    except Exception:
        return jsonify({"ok": False, "error": "JSON inválido de cores."}), 400

    # Normaliza: apenas strings simples "#rrggbb"
    normalized = {}
    for key, value in colors.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        key = key.strip()
        val = value.strip()
        if not key:
            continue
        normalized[key] = val

    mp.section_colors_json = json.dumps(normalized, ensure_ascii=False)
    db.session.commit()
    return jsonify({"ok": True, "colors": normalized})





@app.route("/api/maps/<int:map_id>/import_kmz", methods=["POST"])
@login_required
def api_import_kmz(map_id):
    """
    Endpoint para importar dispositivos via arquivo KMZ para um mapa específico.
    Usado pela tela de mapa (Meus Mapas -> Abrir mapa).
    """
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)

    # Apenas admin ou dono da empresa do mapa podem importar KMZ
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(
        getattr(current_user, "is_company_owner", False)
        and _current_user_company_name() == mp.company
    )
    if not is_admin:
        abort(403)

    file_storage = (
        request.files.get("kmz_file")
        or request.files.get("file")
        or None
    )
    if not file_storage or not getattr(file_storage, "filename", None):
        return jsonify({"ok": False, "error": "Arquivo KMZ obrigatório."}), 400

    try:
        imported = import_kmz_for_map(mp, file_storage)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"ok": False, "error": "Falha ao importar KMZ."}), 500

    return jsonify({"ok": True, "imported": imported})


@app.route("/api/maps/<int:map_id>/import_haf", methods=["POST"])
@login_required
def api_import_haf(map_id):
    """
    Importa dispositivos a partir de planilha HAF FIBER (.xlsx).
    Colunas usadas:
      - LAT  (índice 26)
      - LONG (índice 27)
      - COMMENT (índice 22) → usado como nome do dispositivo
      - HOUSE NUMBER (índice 0), STREET NAME (índice 3), STREET TYPE (índice 4),
        PRE DIRECTION (índice 2), POST DIRECTION (índice 5), CITY NAME (índice 11),
        STATE CODE (índice 12), ZIP CODE (índice 13) → montam o endereço da residência
    """
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(
        getattr(current_user, "is_company_owner", False)
        and _current_user_company_name() == mp.company
    )
    if not is_admin:
        abort(403)

    file_storage = request.files.get("haf_file") or request.files.get("file") or None
    if not file_storage or not getattr(file_storage, "filename", None):
        return jsonify({"ok": False, "error": "Arquivo Excel (.xlsx) obrigatório."}), 400

    filename_lower = (file_storage.filename or "").lower()
    if not (filename_lower.endswith(".xlsx") or filename_lower.endswith(".xls")):
        return jsonify({"ok": False, "error": "Formato inválido. Envie um arquivo .xlsx."}), 400

    try:
        from openpyxl import load_workbook
        import io

        content = file_storage.read()
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active

        imported = 0
        skipped = 0

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True)):
            try:
                lat = row[26]
                lon = row[27]
                comment = row[22]

                # Coordenadas são obrigatórias
                if lat is None or lon is None:
                    skipped += 1
                    continue
                try:
                    lat = float(lat)
                    lon = float(lon)
                except (TypeError, ValueError):
                    skipped += 1
                    continue

                # Nome do dispositivo vem do campo COMMENT
                device_name = str(comment).strip() if comment else f"HAF_{row_idx}"

                # Montar endereço legível da residência
                house_num  = str(row[0]).strip() if row[0] is not None else ""
                pre_dir    = str(row[2]).strip() if row[2] else ""
                street     = str(row[3]).strip() if row[3] else ""
                st_type    = str(row[4]).strip() if row[4] else ""
                post_dir   = str(row[5]).strip() if row[5] else ""
                city       = str(row[11]).strip() if row[11] else ""
                state      = str(row[12]).strip() if row[12] else ""
                zipcode    = str(row[13]).strip() if row[13] else ""

                parts = [p for p in [house_num, pre_dir, street, st_type, post_dir] if p]
                street_line = " ".join(parts)
                city_line   = ", ".join(p for p in [city, state, zipcode] if p)
                geo_address = ", ".join(p for p in [street_line, city_line] if p) or None

                # Verifica se já existe registro para este dispositivo neste mapa
                existing = Record.query.filter_by(
                    company=mp.company,
                    map=mp.name,
                    device=device_name,
                ).first()

                if existing:
                    # Atualiza coordenadas e endereço se estiverem vazios
                    if existing.latitude is None:
                        existing.latitude = lat
                    if existing.longitude is None:
                        existing.longitude = lon
                    if not getattr(existing, "geo_address", None) and geo_address:
                        existing.geo_address = geo_address
                else:
                    rec = Record(
                        company=mp.company,
                        map=mp.name,
                        project_id=mp.project_id,
                        device=device_name,
                        latitude=lat,
                        longitude=lon,
                        geo_address=geo_address,
                        splices=0,
                    )
                    db.session.add(rec)
                    imported += 1

            except Exception:
                skipped += 1
                continue

        db.session.commit()
        wb.close()

    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": f"Falha ao processar arquivo: {str(e)}"}), 500

    return jsonify({"ok": True, "imported": imported, "skipped": skipped})


@app.route("/api/maps/<int:map_id>/import_splice_report", methods=["POST"])
@login_required
def api_import_splice_report(map_id):
    """
    Lê o arquivo SIGNAL (gerado pelo sistema, ex: SIGNAL_V4.xlsx) e atualiza
    os Records deste mapa com:
      - pon_name      → PON 1, PON 2, ... (pela ordem das abas SE no arquivo)
      - splitter_name → nome do SE (ex: 2911E_SE_001)
      - ote_label     → fibras fusionadas (ex: F1,F2,F3)

    O arquivo deve ter uma aba "RESUMO" com colunas:
      [0] SPLITTER | [1] PORTA | [2] TIPO | [3] DESTINO | [4] Nº FIBRA | [5] ...
    As abas individuais (ex: SE_001, SE_004...) definem a ordem dos PONs.
    O campo 'pon_order' (opcional) permite sobrescrever a ordem: nomes de abas
    separados por vírgula/quebra de linha.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(
        getattr(current_user, "is_company_owner", False)
        and _current_user_company_name() == mp.company
    )
    if not is_admin:
        abort(403)

    file_storage = request.files.get("splice_file") or request.files.get("file") or None
    if not file_storage or not getattr(file_storage, "filename", None):
        return jsonify({"ok": False, "error": "Arquivo Excel (.xlsx) obrigatório."}), 400

    filename_lower = (file_storage.filename or "").lower()
    if not (filename_lower.endswith(".xlsx") or filename_lower.endswith(".xls")):
        return jsonify({"ok": False, "error": "Formato inválido. Envie um arquivo .xlsx."}), 400

    try:
        from openpyxl import load_workbook
        import io

        content = file_storage.read()
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)

        # Determine PON order: non-RESUMO sheets in file order, or user override
        pon_order_raw = (request.form.get("pon_order") or "").strip()
        import re as _re
        pon_order_user = [s.strip() for s in _re.split(r'[,;\n]+', pon_order_raw) if s.strip()]

        if pon_order_user:
            pon_sheets = pon_order_user
        else:
            # Auto: all sheets except RESUMO, in file order
            pon_sheets = [s for s in wb.sheetnames if s.upper() != "RESUMO"]

        # Validate sheet names
        missing = [s for s in pon_sheets if s not in wb.sheetnames]
        if missing:
            return jsonify({
                "ok": False,
                "error": f"Aba(s) não encontrada(s): {chr(44).join(missing)}"
            }), 400

        # Build PON name map: sheet_name -> "PON N"
        # Also extract the full splitter name from the sheet data (row 0 col 0)
        sheet_to_pon = {}
        sheet_to_splitter = {}
        for idx, sheet_name in enumerate(pon_sheets, start=1):
            sheet_to_pon[sheet_name] = f"PON {idx}"
            ws_tmp = wb[sheet_name]
            # Try to get the SE name from the title row (first non-empty cell in col A rows 1-3)
            splitter_name = sheet_name  # fallback to sheet name
            for row in ws_tmp.iter_rows(max_row=3, values_only=True):
                val = str(row[0]) if row[0] else ""
                if "SE_" in val or "SPL" in val.upper():
                    splitter_name = val.replace("MAPEAMENTO DE PORTAS  ·  ", "").split("  ·")[0].strip()
                    break
            sheet_to_splitter[sheet_name] = splitter_name

        # Read RESUMO sheet — it has all FT assignments
        # Columns: [0]SPLITTER [1]PORTA [2]TIPO [3]DESTINO [4]Nº FIBRA [5]BUFFER/FIBRA
        ft_data = {}  # ft_name -> {'sheet': str, 'pon': str, 'splitter': str, 'fibers': set}

        if "RESUMO" in wb.sheetnames:
            ws_resumo = wb["RESUMO"]
            for row in ws_resumo.iter_rows(min_row=3, values_only=True):
                splitter_cell = str(row[0]).strip() if row[0] else ""
                dest_type     = str(row[2]).strip() if row[2] else ""
                dest          = str(row[3]).strip() if row[3] else ""
                fnum_raw      = row[4]

                # Only rows that go to a FT device
                if not dest or "_FT_" not in dest:
                    continue
                if dest_type not in ("FT (saída)", "FT (entrada)"):
                    continue
                if fnum_raw is None:
                    continue

                try:
                    fnum = int(fnum_raw)
                except (ValueError, TypeError):
                    continue

                # Find which PON sheet this splitter belongs to
                # splitter_cell in RESUMO is the full SE name (e.g. "2911E_SE_001")
                # sheet names are like "SE_001" — match by suffix
                matched_sheet = None
                for sh in pon_sheets:
                    # Direct match (sheet_name == splitter_cell) or suffix match
                    if sh == splitter_cell:
                        matched_sheet = sh
                        break
                    # e.g. sheet="SE_001", splitter_cell="2911E_SE_001"
                    if splitter_cell.endswith(sh) or sh.endswith(splitter_cell.split("_", 1)[-1] if "_" in splitter_cell else splitter_cell):
                        matched_sheet = sh
                        break

                if not matched_sheet:
                    continue

                pon_name   = sheet_to_pon[matched_sheet]
                splitter_n = splitter_cell  # keep full name from RESUMO

                if dest not in ft_data:
                    ft_data[dest] = {
                        "sheet":    matched_sheet,
                        "pon":      pon_name,
                        "splitter": splitter_n,
                        "fibers":   set(),
                    }
                ft_data[dest]["fibers"].add(fnum)

        wb.close()

        # Load all records for this map
        all_records = Record.query.filter_by(
            company=mp.company,
            map=mp.name,
        ).all()

        rec_by_device = {(r.device or "").strip(): r for r in all_records}

        updated   = 0
        not_found = []

        for ft_device, info in ft_data.items():
            rec = rec_by_device.get(ft_device)

            if not rec:
                # Fallback: suffix match  e.g. "2911E_FT_001" → ends with "FT_001"
                suffix = "_".join(ft_device.split("_")[-2:])
                for dev_name, r in rec_by_device.items():
                    if dev_name.endswith(suffix):
                        rec = r
                        break

            if not rec:
                not_found.append(ft_device)
                continue

            fibers_str = ",".join(f"F{n}" for n in sorted(info["fibers"]))
            rec.pon_name      = info["pon"]
            rec.splitter_name = info["splitter"]
            rec.ote_label     = fibers_str
            updated += 1

        db.session.commit()

    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": f"Erro ao processar arquivo: {str(e)}"}), 500

    pon_map = {sheet_to_splitter.get(sh, sh): sheet_to_pon[sh] for sh in pon_sheets}

    return jsonify({
        "ok": True,
        "updated": updated,
        "not_found": not_found,
        "pon_map": pon_map,
        "total_ft_in_file": len(ft_data),
    })


@app.route("/api/maps/<int:map_id>/records", methods=["GET"])
@login_required
def api_map_records(map_id):
    mp = CompanyMap.query.get_or_404(map_id)

    ensure_map_access(mp)

    # Busca registros associados a este mapa, com coordenadas válidas
    query = Record.query.filter(Record.map == mp.name)

    # Se houver empresa configurada no mapa, filtramos também por empresa para maior segurança
    if mp.company:
        query = query.filter(Record.company == mp.company)

    # Apenas registros com latitude/longitude preenchidos
    query = query.filter(Record.latitude.isnot(None), Record.longitude.isnot(None))

    # v129 — caixas pedidas em listas de montagem (não canceladas) deste mapa: {record_id: código da lista}
    mont_req = {}
    try:
        for _l in MontagemList.query.filter(MontagemList.map_id == mp.id, MontagemList.status != "cancelada") \
                .order_by(MontagemList.id).all():
            for _rid in _l.record_ids():
                mont_req[_rid] = _mont_list_code(_l)
    except Exception:
        db.session.rollback()
        mont_req = {}

    data = []
    # v215: fotos de todas as caixas numa consulta só (antes era uma consulta por caixa)
    query = query.options(selectinload(Record.photos).load_only(RecordPhoto.record_id, RecordPhoto.filename, RecordPhoto.is_test))
    for r in query.order_by(Record.id.asc()).all():
        # Separamos miniaturas de lançamento e de teste para mostrar no popup do mapa
        device_photos = [p for p in r.photos if not getattr(p, "is_test", False) and not (p.filename or "").startswith(("placed__", "t1577__"))]
        t1577_photos  = [p for p in r.photos if not getattr(p, "is_test", False) and (p.filename or "").startswith("t1577__")]
        # v146 — todas as fotos de teste (antes cortava em 4 e parecia que as outras não tinham subido)
        test_photos   = sorted([p for p in r.photos if getattr(p, "is_test", False)], key=lambda p: p.id)
        placed_photos = [p for p in r.photos if not getattr(p, "is_test", False) and (p.filename or "").startswith("placed__")]
        device_type = (r.type or "OTE").strip() or "OTE"

        data.append({
            "id": r.id,
            "lat": r.latitude,
            "device": r.device or "",
            "lng": r.longitude,
            "info": r.device_info or "",
            "ft_lines": _record_ft_lines(r),
            "has_photos": len(device_photos),
            "photo_ids": [p.id for p in device_photos],
            "has_test_photos": len(test_photos),
            "test_photo_ids": [p.id for p in test_photos],
            "placed_photo_ids": [p.id for p in placed_photos],
            "splicer": r.splicer or "",
            "splices": int(r.splices or 0),
            "type": device_type,
            "test_done": bool(r.test_done),
            "test_levels": r.test_levels or "",
            "test_date": r.test_date.isoformat() if r.test_date else None,
            "test1577_levels": getattr(r, "test1577_levels", None) or "",
            "test1577_date": r.test1577_date.isoformat() if getattr(r, "test1577_date", None) else None,
            "test1577_photo_ids": [p.id for p in t1577_photos],
            "section": r.section or "",
            "created_date": r.created_date.isoformat() if r.created_date else None,
            "address": getattr(r, 'geo_address', None) or '',
            "pon_name": getattr(r, 'pon_name', None) or '',
            "splitter_name": getattr(r, 'splitter_name', None) or '',
            "source_from": getattr(r, 'source_from', None) or '',
            "source_out": getattr(r, 'source_out', None) or '',
            "ote_label": getattr(r, 'ote_label', None) or '',
            "port_label": getattr(r, 'port_label', None) or '',
            "is_placed": bool(getattr(r, 'is_placed', False)),
            "placed_by": getattr(r, 'placed_by', None) or '',
            "placed_at": r.placed_at.isoformat() if getattr(r, 'placed_at', None) else None,
            "is_active": getattr(r, 'is_active', None) is not False,
            "other_company": bool(getattr(r, 'other_company', None)),
            "missing_splitter": getattr(r, 'missing_splitter', None) or '',
            "ribbon_count": getattr(r, 'ribbon_count', None),
            # v123 — montagem
            "box_model": getattr(r, 'box_model', None) or '',
            "mont_done": _record_is_montada(r, len(device_photos)),
            "mont_manual": bool(getattr(r, 'mont_done_at', None)),
            "mont_done_by": getattr(r, 'mont_done_by', None) or '',
            "mont_done_at": r.mont_done_at.isoformat() if getattr(r, 'mont_done_at', None) else None,
        })
        # v129 — pedida e ainda não montada / montada e ainda não feita pelo splicer
        _d = data[-1]
        if _hide_people():
            _d["splicer"] = ""
            _d["placed_by"] = ""
            _d["mont_done_by"] = ""
        _d["mont_req_code"] = mont_req.get(r.id, "") if not _d["mont_done"] else ""
        _d["mont_ready"] = bool(getattr(r, 'mont_done_at', None)) and not _record_is_lancado(r, len(device_photos))
    return jsonify({"records": data})


@app.route("/api/records/<int:record_id>/refresh-address", methods=["POST"])
@login_required
def api_refresh_record_address(record_id):
    rec = Record.query.get_or_404(record_id)
    if not bool(getattr(current_user, "is_admin", False)):
        abort(403)
    if rec.latitude is None or rec.longitude is None:
        return jsonify({"ok": False, "error": "Dispositivo sem coordenadas."}), 400
    address = geoapify_reverse_geocode(rec.latitude, rec.longitude)
    if not address:
        return jsonify({"ok": False, "error": "Geoapify não retornou endereço."}), 400
    rec.geo_address = address
    db.session.commit()
    return jsonify({"ok": True, "address": address})


@app.route("/api/maps/<int:map_id>/auto-network", methods=["POST"])
@login_required
def api_auto_network(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    if not bool(getattr(current_user, "is_admin", False)):
        abort(403)
    ensure_map_access(mp)
    updated = build_network_for_map(mp)
    return jsonify({"ok": True, "updated": updated})


@app.route("/api/records/<int:record_id>/update-from-map", methods=["POST"])
@login_required
def api_update_record_from_map(record_id):
    rec = Record.query.get_or_404(record_id)

    # Permissão básica: apenas mesma empresa ou admin
    if (not current_user.is_admin) and _current_user_company_name() != rec.company:
        is_owner = getattr(current_user, "is_company_owner", False)
        if not is_owner or _current_user_company_name() != rec.company:
            abort(403)

    # Atualiza dados básicos vindos do formulário do mapa
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False) and _current_user_company_name() == rec.company)

    splices_raw = (request.form.get("splices") or "").strip()
    if is_admin:
        try:
            if splices_raw != "":
                rec.splices = int(splices_raw)
        except ValueError:
            pass

    info = (request.form.get("device_info") or "").strip()
    if is_admin:
        new_device_name = (request.form.get('device_name') or '').strip()
        if new_device_name:
            rec.device = new_device_name
        rec.device_info = info or None
        rec.type = (request.form.get('device_type') or rec.type or 'OTE').strip() or 'OTE'
        rec.geo_address = (request.form.get('geo_address') or '').strip() or None
        rec.pon_name = (request.form.get('pon_name') or '').strip() or None
        rec.splitter_name = (request.form.get('splitter_name') or '').strip() or None
        rec.source_from = (request.form.get('source_from') or '').strip() or None
        rec.source_out = (request.form.get('source_out') or '').strip() or None
        rec.ote_label = (request.form.get('ote_label') or '').strip() or None
        rec.port_label = (request.form.get('port_label') or '').strip() or None
        rec.section = (request.form.get('section') or rec.section or '').strip() or None
        # v123: só altera o modelo da caixa se o campo vier no formulário
        if 'box_model' in request.form:
            rec.box_model = (request.form.get('box_model') or '').strip()[:120] or None

    # Salvar pelo editor do mapa NÃO deve transformar o dispositivo em lançamento
    # nem alterar o splicer para ADMIN. Só recalculamos preços quando o registro
    # já era um lançamento real (splices/valores existentes).
    already_launched = bool((rec.splices or 0) > 0 or (rec.total_usd or 0) > 0 or (rec.price_device_usd or 0) > 0 or (rec.price_splices_usd or 0) > 0)

    if already_launched:
        company = rec.company
        project_id = rec.project_id
        device_for_price = rec.type or rec.device

        included_override = None
        included_applied = None
        included_override, included_applied, map_cfg = resolve_included_override(
            company,
            project_id,
            None,
            rec.map,
            rec.map_role,
        )

        price_splices, price_device, total = compute_prices(
            int(rec.splices or 0),
            device_for_price or "",
            company,
            project_id,
            included_override=included_override,
            map_role=rec.map_role,
            ribbon_count=rec.ribbon_count,
        )
        rec.price_splices_usd = price_splices
        rec.price_device_usd = price_device
        rec.total_usd = total
        rec.included_splices_applied = included_applied
    else:
        # Limpa qualquer resíduo financeiro/splicer em dispositivos de mapa sem produção
        rec.splicer = None
        rec.created_date = None
        rec.price_splices_usd = 0.0
        rec.price_device_usd = 0.0
        rec.total_usd = 0.0
        rec.included_splices_applied = None

    # Fotos opcionais
    files = request.files.getlist("photos")
    if files:
        for f in files[:5]:
            if not f or not getattr(f, "filename", None):
                continue
            filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
            if not data:
                continue

            photo = RecordPhoto(
                record_id=rec.id,
                filename=(filename or "photo")[:255],
                content_type=content_type,
                data=data,
                thumb_data=thumb_data,
                thumb_content_type=thumb_ct,
                size_bytes=len(data),
            )
            db.session.add(photo)

    db.session.commit()
    return jsonify({"ok": True})

@app.route("/api/records/<int:record_id>/toggle-other-company", methods=["POST"])
@login_required
def api_toggle_record_other_company(record_id):
    """v138 — Marca/desmarca caixa como feita por outra empresa (pin amarelo). Somente admin.
    Só mexe nesse campo: não altera lançamento, fusões, splicer nem valores."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Somente admin pode marcar outra empresa."}), 403
    rec = Record.query.get_or_404(record_id)
    rec.other_company = not bool(getattr(rec, "other_company", None))
    db.session.commit()
    return jsonify({"ok": True, "other_company": bool(rec.other_company)})


@app.route("/api/maps/<int:map_id>/other-company", methods=["POST"])
@admin_required
def api_map_other_company_bulk(map_id):
    """v138 — Admin: marca/desmarca em lote caixas feitas por outra empresa, casando pelo nome.
    JSON: {"devices": ["CC-31281", ...], "value": true}. Só mexe no campo other_company."""
    mp = CompanyMap.query.get_or_404(map_id)
    payload = request.get_json(silent=True) or {}
    value = bool(payload.get("value", True))
    wanted = {_dev_norm(d) for d in (payload.get("devices") or []) if _dev_norm(d)}
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    found, updated = set(), 0
    for r in q.all():
        k = _dev_norm(r.device)
        if k in wanted:
            found.add(k)
            if bool(getattr(r, "other_company", None)) != value:
                r.other_company = value
                updated += 1
    db.session.commit()
    not_found = [d for d in (payload.get("devices") or []) if _dev_norm(d) not in found]
    return jsonify({"ok": True, "updated": updated, "not_found": not_found})


@app.route("/api/records/<int:record_id>/toggle-active", methods=["POST"])
@login_required
def api_toggle_record_active(record_id):
    """Ativa ou desativa um dispositivo no mapa (pin fica vermelho). Somente admin."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Somente admin pode desativar dispositivos."}), 403
    rec = Record.query.get_or_404(record_id)
    # Toggle: None/True -> False, False -> True
    currently_active = getattr(rec, "is_active", None) is not False
    rec.is_active = not currently_active
    db.session.commit()
    return jsonify({"ok": True, "is_active": rec.is_active})


@app.route("/api/records/<int:record_id>/delete-from-map", methods=["POST"])
@login_required
def api_delete_record_from_map(record_id):
    """Remove permanentemente um dispositivo do mapa. Somente admin."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Somente admin pode excluir dispositivos."}), 403
    rec = Record.query.get_or_404(record_id)
    # Remove fotos associadas
    for photo in list(rec.photos):
        db.session.delete(photo)
    db.session.delete(rec)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/records/<int:record_id>/update-coords", methods=["POST"])
@login_required
def api_update_record_coords(record_id):
    rec = Record.query.get_or_404(record_id)

    # Permissão: somente ADMIN pode mover coordenadas
    if not current_user.is_admin:
        abort(403)

    data = request.get_json(silent=True) or {}
    try:
        lat = float(data.get("lat"))
        lng = float(data.get("lng"))
    except Exception:
        return jsonify({"ok": False, "error": "Lat/Lng inválidos."}), 400

    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({"ok": False, "error": "Lat/Lng fora do intervalo."}), 400

    rec.latitude = lat
    rec.longitude = lng
    db.session.commit()

    return jsonify({"ok": True, "id": rec.id, "lat": rec.latitude, "lng": rec.longitude})



@app.route("/api/records/<int:record_id>/save-test", methods=["POST"])
@login_required
def api_save_record_test(record_id):
    rec = Record.query.get_or_404(record_id)
    # Dispositivos CAN não exigem teste: bloqueia salvamento de teste
    if (rec.type or "").strip().upper().startswith("CAN"):
        return jsonify({"ok": False, "error": "Dispositivo CAN não exige teste."}), 400

    # Regra de permissão igual à tela de visualização do lançamento:
    # 1) Admin ou dono da empresa: acesso total
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    if not is_admin:
        # 2) Tenta resolver o mapa desse record e usar a mesma lógica de acesso de mapas
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()

        if mp is not None:
            # Usa a regra centralizada de acesso a mapas
            ensure_map_access(mp)
        else:
            # Fallback: mesma empresa ou mesmo splicer do registro
            if _current_user_company_name() != rec.company:
                current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
                if (rec.splicer or "") != current_splicer:
                    abort(403)


    levels_raw = (request.form.get("levels") or "").strip()
    rec.test_levels = levels_raw or None

    saved_test_photos = 0

    # Fotos de teste (opcional)
    files = request.files.getlist("photos")
    if files:
        for f in files[:5]:
            if not f or not getattr(f, "filename", None):
                continue
            filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
            if not data:
                continue

            photo = RecordPhoto(
                record_id=rec.id,
                filename=(filename or "test")[:255],
                content_type=content_type,
                data=data if data else b"",
                thumb_data=thumb_data,
                thumb_content_type=thumb_ct,
                size_bytes=int(len(data) if data else 0),
                is_test=True,
            )
            db.session.add(photo)
            saved_test_photos += 1

    rec.test_done = bool(levels_raw or saved_test_photos)
    if rec.test_done:
        rec.test_date = datetime.utcnow()
    db.session.commit()

    return jsonify({
        "ok": True,
        "record_id": int(rec.id),
        "test_done": bool(rec.test_done),
        "saved_test_photos": int(saved_test_photos),
    })


@app.route("/api/records/<int:record_id>/set-placed", methods=["POST"])
@login_required
def api_set_record_placed(record_id):
    """Marca um dispositivo como 'subido' (placed) e opcionalmente salva uma foto de instalação.
    Grava quem fez a subida (placed_by/placed_at) mas NUNCA altera o splicer original."""
    rec = Record.query.get_or_404(record_id)

    # Permissão: admin, owner ou splicer do mesmo mapa
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    if not is_admin:
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp is not None:
            ensure_map_access(mp)
        else:
            if _current_user_company_name() != rec.company:
                current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
                if (rec.splicer or "") != current_splicer:
                    abort(403)

    # Quem está realizando a subida
    actor_name = (
        getattr(current_user, "splicer_name", None)
        or current_user.username
        or "Desconhecido"
    )

    # Salvar foto de subida (marcada com tag especial via is_test=False mas com photo_tag)
    # Usamos is_test=False e um flag de 'placed' via filename prefix para distinguir.
    files = request.files.getlist("photos")
    saved_placed_photos = 0
    if files:
        for f in files[:5]:
            if not f or not getattr(f, "filename", None):
                continue
            filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
            if not data:
                continue
            # Prefixamos o filename para identificar como foto de subida
            safe_fn = ("placed__" + (filename or "foto.jpg"))[:255]
            photo = RecordPhoto(
                record_id=rec.id,
                filename=safe_fn,
                content_type=content_type,
                data=data,
                thumb_data=thumb_data,
                thumb_content_type=thumb_ct,
                size_bytes=int(len(data)),
                is_test=False,
            )
            db.session.add(photo)
            # Enfileira upload para R2 se habilitado
            if r2_enabled():
                db.session.flush()
                r2_key = r2_key_for_record_photo(photo.id, safe_fn)
                photo.r2_key = r2_key
                if thumb_data:
                    thumb_key = r2_key.replace("/full/", "/thumb/")
                    photo.r2_thumb_key = thumb_key
                else:
                    thumb_key = None
                enqueue_r2_upload(photo.id, r2_key, data, content_type or "image/jpeg",
                                  thumb_key=thumb_key, thumb_bytes=thumb_data,
                                  thumb_content_type=thumb_ct)
            saved_placed_photos += 1

    # Marca como subido — preserva placed_by original se já havia sido subido antes
    # (só sobrescreve se for a primeira vez ou se admin forçar)
    force = request.form.get("force") == "1"
    if not rec.is_placed or force:
        rec.is_placed = True
        rec.placed_by = actor_name
        rec.placed_at = datetime.utcnow()

    db.session.commit()

    return jsonify({
        "ok": True,
        "record_id": int(rec.id),
        "is_placed": bool(rec.is_placed),
        "placed_by": "" if _hide_people() else (rec.placed_by or ""),
        "placed_at": rec.placed_at.isoformat() if rec.placed_at else None,
        "saved_photos": saved_placed_photos,
    })



@app.route("/api/records/<int:record_id>/unset-placed", methods=["POST"])
@login_required
def api_unset_record_placed(record_id):
    """v140 — Admin: desfaz a subida (placed) de um dispositivo.
    Só mexe em is_placed/placed_by/placed_at. Não apaga fotos, lançamento nem valores."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Somente admin pode desfazer subida."}), 403
    rec = Record.query.get_or_404(record_id)
    rec.is_placed = False
    rec.placed_by = None
    rec.placed_at = None
    db.session.commit()
    return jsonify({"ok": True, "record_id": int(rec.id), "is_placed": False})


@app.route("/api/maps/<int:map_id>/clear-placed", methods=["POST"])
@admin_required
def api_map_clear_placed(map_id):
    """v140 — Admin: desfaz TODAS as subidas de um mapa.
    Só mexe em is_placed/placed_by/placed_at. Não apaga fotos, lançamento nem valores."""
    mp = CompanyMap.query.get_or_404(map_id)
    q = Record.query.filter(Record.map == mp.name, Record.is_placed == True)  # noqa: E712
    if mp.company:
        q = q.filter(Record.company == mp.company)
    cleared = 0
    for r in q.all():
        r.is_placed = False
        r.placed_by = None
        r.placed_at = None
        cleared += 1
    db.session.commit()
    return jsonify({"ok": True, "cleared": cleared})


@app.route("/maps/<int:map_id>/tests-report")
@login_required
def export_map_tests_report(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)
    if not bool(getattr(current_user, "is_admin", False)):
        abort(403)

    query = Record.query.filter(Record.map == mp.name)
    if mp.company:
        query = query.filter(Record.company == mp.company)

    query = query.filter(Record.test_done.is_(True))

    rows = []
    max_ports = 0
    for r in query.order_by(func.coalesce(Record.test_date, Record.created_date).asc(), Record.device.asc(), Record.id.asc()).all():
        if (r.type or "").strip().upper().startswith("CAN"):
            continue
        levels = [x.strip() for x in (r.test_levels or "").split(",") if x.strip()]
        if not levels:
            continue
        max_ports = max(max_ports, len(levels))
        test_dt = r.test_date or r.created_date
        rows.append({
            "Date": test_dt.strftime("%Y-%m-%d") if test_dt else "",
            "Map": r.map or mp.name or "",
            "Device": r.device or "",
            "ports": levels,
        })

    # Permite CSV opcional via ?format=csv
    out_format = (request.args.get("format") or "pdf").strip().lower()
    if out_format == "csv":
        output = io.StringIO()
        fieldnames = ["Date", "Map", "Device"] + [f"Porta {i}" for i in range(1, max_ports + 1)]
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            base = {"Date": row["Date"], "Map": row["Map"], "Device": row["Device"]}
            for i in range(max_ports):
                base[f"Porta {i+1}"] = row["ports"][i] if i < len(row["ports"]) else ""
            writer.writerow(base)
        csv_bytes = output.getvalue().encode("utf-8-sig")
        filename = f"test-report-{(mp.name or 'map').replace(' ', '_')}.csv"
        return send_file(io.BytesIO(csv_bytes), mimetype="text/csv", as_attachment=True, download_name=filename)

    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()
    pdf.set_font("Arial", "B", 14)
    title = f"Relatorio de Testes - {mp.company or ''} - {mp.name or ''}".strip(" -")
    pdf.cell(0, 10, title, ln=1)
    pdf.set_font("Arial", size=9)
    pdf.cell(0, 6, f"Gerado em: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}", ln=1)
    pdf.ln(2)

    page_w = pdf.w - pdf.l_margin - pdf.r_margin
    date_w = 28
    map_w = 50
    device_w = 52
    port_cols = max(max_ports, 1)
    port_w = max(18, min(28, (page_w - date_w - map_w - device_w) / port_cols))

    pdf.set_font("Arial", "B", 9)
    headers = ["Date", "Map", "Device"] + [f"Porta {i}" for i in range(1, max_ports + 1)]
    widths = [date_w, map_w, device_w] + [port_w] * max_ports
    for h, w in zip(headers, widths):
        pdf.cell(w, 8, h, border=1, align="C")
    pdf.ln()

    pdf.set_font("Arial", size=8)
    for row in rows:
        values = [row["Date"], row["Map"], row["Device"]] + row["ports"] + [""] * (max_ports - len(row["ports"]))
        for val, w in zip(values, widths):
            text = str(val)[:40]
            pdf.cell(w, 7, text, border=1)
        pdf.ln()

    pdf_bytes = bytes(pdf.output(dest="S"))
    filename = f"test-report-{(mp.name or 'map').replace(' ', '_')}.pdf"
    return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.route("/api/maps/<int:map_id>/add-record", methods=["POST"])
@login_required
def api_add_record_to_map(map_id):
    mp = CompanyMap.query.get_or_404(map_id)

    ensure_map_access(mp)

    device_name = (request.form.get("device") or "").strip()
    lat_raw = (request.form.get("lat") or "").strip()
    lng_raw = (request.form.get("lng") or "").strip()
    device_info = (request.form.get("device_info") or "").strip()

    if not device_name or not lat_raw or not lng_raw:
        return jsonify({"ok": False, "error": "Campos obrigatórios faltando."}), 400

    try:
        lat = float(lat_raw)
        lng = float(lng_raw)
    except ValueError:
        return jsonify({"ok": False, "error": "Coordenadas inválidas."}), 400

    # Regra: um dispositivo não pode ser lançado duas vezes no mesmo mapa/projeto.
    existing = Record.query.filter(
        Record.map == mp.name,
        _dev_norm_sql(Record.device) == _dev_norm(device_name),
        Record.company == mp.company,
    )
    if mp.project_id is not None:
        existing = existing.filter(Record.project_id == mp.project_id)
    existing = existing.order_by(Record.id.desc()).first()
    if existing is not None:
        return jsonify({
            "ok": False,
            "error": "Este dispositivo já foi lançado neste mapa. Peça ao admin para excluir ou alterar o lançamento anterior.",
        }), 400

    rec = Record(
        map=mp.name,
        company=mp.company,
        project_id=mp.project_id,
        device=device_name,
        type=None,
        splices=0,
        splicer="",
        created_date=None,
        latitude=lat,
        longitude=lng,
        device_info=device_info or None,
    )
    db.session.add(rec)
    db.session.commit()

    return jsonify({"ok": True, "id": rec.id})





# ===================== v148: diagnostico da API da IA (somente leitura) =====================
@app.route("/admin/ai-ping")
@admin_required
def admin_ai_ping():
    """Faz uma chamada minima (so texto) a API da IA e devolve o status e a mensagem de erro, se houver.
    Somente leitura: nao cria, nao apaga e nao altera nada."""
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        return jsonify({"ok": False, "error": "ANTHROPIC_API_KEY nao configurada"})
    try:
        payload = {'model': 'claude-sonnet-4-6', 'max_tokens': 5,
                   'messages': [{'role': 'user', 'content': 'Responda apenas: ok'}]}
        headers = {'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'Content-Type': 'application/json'}
        resp = requests.post('https://api.anthropic.com/v1/messages', headers=headers, data=json.dumps(payload), timeout=30)
        try:
            body = resp.json()
        except Exception:
            body = {"raw": (resp.text or "")[:400]}
        err = body.get("error") if isinstance(body, dict) else None
        return jsonify({"ok": resp.status_code == 200, "status": resp.status_code, "model": payload['model'],
                        "error": err, "request_id": resp.headers.get("request-id")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ===================== v208: cópia das fotos do banco para o R2 =====================
_fotos_lock = threading.Lock()
_fotos_st = {"running": False, "phase": "parado", "todo": None, "done": 0, "failed": 0,
             "missing": None, "lost": None, "errors": []}


def _fotos_copia_run():
    """Confere todas as fotos no R2 e envia as que faltam. NUNCA apaga nem altera a imagem no banco;
    só grava r2_key, e só depois de conferir que o arquivo enviado é igual ao original."""
    st = _fotos_st
    try:
        with app.app_context():
            c, bucket = r2_client(), r2_bucket()
            sizes, token = {}, None
            while True:
                kw = {"Bucket": bucket}
                if token:
                    kw["ContinuationToken"] = token
                resp = c.list_objects_v2(**kw)
                for o in resp.get("Contents", []) or []:
                    sizes[o["Key"]] = int(o.get("Size") or 0)
                if not resp.get("IsTruncated"):
                    break
                token = resp.get("NextContinuationToken")

            rows = db.session.query(RecordPhoto.id, RecordPhoto.r2_key,
                                    func.length(RecordPhoto.data)).order_by(RecordPhoto.id).all()
            db.session.remove()
            absent = [(i, k, n) for i, k, n in rows if not k or not sizes.get(k)]
            st["missing"] = sum(1 for _i, k, _n in absent if k)
            st["lost"] = [i for i, _k, n in absent if not n]
            todo = [i for i, _k, n in absent if n]
            st["todo"], st["phase"] = len(todo), "copiando"

            for pid in todo:
                try:
                    row = db.session.query(RecordPhoto.record_id, RecordPhoto.filename, RecordPhoto.content_type,
                                           RecordPhoto.r2_key, RecordPhoto.data).filter(RecordPhoto.id == pid).first()
                    if row is None:      # apagada enquanto rodava
                        st["done"] += 1
                        continue
                    data = bytes(row.data)
                    key = row.r2_key or r2_key_for_record_photo(row.record_id, row.filename)
                    r2_put_bytes(key, data, content_type=row.content_type or "image/jpeg")
                    if hashlib.sha256(r2_get_bytes(key)).digest() != hashlib.sha256(data).digest():
                        raise RuntimeError("arquivo enviado diferente do original")
                    if not row.r2_key:
                        RecordPhoto.query.filter(RecordPhoto.id == pid, or_(RecordPhoto.r2_key.is_(None), RecordPhoto.r2_key == "")) \
                            .update({RecordPhoto.r2_key: key}, synchronize_session=False)
                        db.session.commit()
                    st["done"] += 1
                except Exception as e:
                    db.session.rollback()
                    st["failed"] += 1
                    if len(st["errors"]) < 10:
                        st["errors"].append(f"foto {pid}: {type(e).__name__}: {str(e)[:150]}")
                finally:
                    db.session.remove()
                time.sleep(0.02)
            st["phase"] = "concluído" if not st["failed"] else "concluído com falhas"
    except Exception as e:
        st["phase"] = "parou com erro"
        st["errors"].append(f"{type(e).__name__}: {str(e)[:200]}")
        traceback.print_exc()
    finally:
        st["running"] = False
        print(f"[v208] fotos: {st['phase']} copiadas={st['done']}/{st['todo']} falhas={st['failed']} "
              f"marcadas_sem_arquivo={st['missing']} perdidas={len(st['lost'] or [])}", flush=True)


@app.route("/admin/fotos-copia", methods=["GET", "POST"])
@admin_required
def admin_fotos_copia():
    if request.method == "POST" and r2_enabled():
        with _fotos_lock:
            if not _fotos_st["running"]:
                _fotos_st.update(running=True, phase="conferindo", todo=None, done=0, failed=0,
                                 missing=None, lost=None, errors=[])
                threading.Thread(target=_fotos_copia_run, daemon=True).start()
        return redirect(url_for("admin_fotos_copia"))
    total = db.session.query(func.count(RecordPhoto.id)).scalar()
    with_key = db.session.query(func.count(RecordPhoto.id)).filter(
        RecordPhoto.r2_key.isnot(None), RecordPhoto.r2_key != "").scalar()
    return render_template("fotos_copia.html", st=_fotos_st, total=total, with_key=with_key, enabled=r2_enabled())


# ===================== v143: ver fotos que ficaram no R2 (somente leitura) =====================
@app.route("/admin/r2-record/<int:rid>")
@admin_required
def admin_r2_record(rid):
    """Lista os arquivos do R2 da pasta records/<rid>/ e mostra quais nao estao mais ligados a nenhuma foto.
    Somente leitura: nao cria, nao apaga e nao altera nada."""
    info = {"r2_enabled": r2_enabled(), "auto_photo_env_R2_BUCKET": bool(os.environ.get("R2_BUCKET")), "objects": []}
    rec = Record.query.get(rid)
    info["device"] = rec.device if rec else None
    c = r2_client()
    if c is None:
        return jsonify(info) if request.args.get("format") == "json" else ("R2 nao configurado: " + json.dumps(info), 200)
    linked = set(k for (k,) in db.session.query(RecordPhoto.r2_key).filter(RecordPhoto.record_id == rid).all() if k)
    token = None
    while True:
        kw = {"Bucket": r2_bucket(), "Prefix": f"records/{rid}/"}
        if token:
            kw["ContinuationToken"] = token
        resp = c.list_objects_v2(**kw)
        for o in resp.get("Contents", []) or []:
            k = o.get("Key") or ""
            if k.endswith("_thumb.jpg"):
                continue
            info["objects"].append({"key": k, "size": o.get("Size"), "modified": o.get("LastModified").isoformat() if o.get("LastModified") else None, "linked": k in linked})
        if resp.get("IsTruncated"):
            token = resp.get("NextContinuationToken")
        else:
            break
    info["objects"].sort(key=lambda x: x["modified"] or "")
    if request.args.get("format") == "json":
        return jsonify(info)
    rows = "".join(
        f'<div style="display:inline-block;width:240px;margin:4px;vertical-align:top;font:12px Arial">'
        f'<img src="{url_for("admin_r2_object", key=o["key"])}" style="width:240px;height:320px;object-fit:contain;background:#000"><br>'
        f'{"LIGADA" if o["linked"] else "<b style=color:red>SEM LIGACAO</b>"} · {o["modified"]}<br>{o["key"].split("/")[-1][:60]}</div>'
        for o in info["objects"])
    return f"<h3>R2 · record {rid} · {info['device']}</h3><p>{len(info['objects'])} arquivos</p>{rows}"


@app.route("/admin/r2-object")
@admin_required
def admin_r2_object():
    key = (request.args.get("key") or "").strip()
    if not key.startswith("records/"):
        abort(400)
    try:
        b = r2_get_bytes(key)
    except Exception:
        abort(404)
    resp = make_response(b)
    resp.headers["Content-Type"] = "image/jpeg"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/admin/restore_rn51e", methods=["GET", "POST"])
@admin_required
def admin_restore_rn51e():
    """Restaura lançamentos do mapa RN51E (LORENZ TECH) a partir de um CSV.

    Regras importantes:
    - Somente ADMIN pode usar.
    - Nunca substitui nada que já exista.
      * Para cada linha, se já houver um Record com mesmo company+map+device,
        a linha é ignorada.
    - Apenas company='LORENZ TECH' e map='RN51E' são aceitos.
    """
    inserted = 0
    skipped = 0
    errors = []

    if request.method == "POST":
        file = request.files.get("csv_file")
        if not file or file.filename == "":
            flash("Selecione um arquivo CSV para importar.", "danger")
            return redirect(url_for("admin_restore_rn51e"))

        try:
            from io import TextIOWrapper
            import csv

            wrapped = TextIOWrapper(file.stream, encoding="utf-8")
            reader = csv.DictReader(wrapped)

            for idx, row in enumerate(reader, start=1):
                try:
                    company = (row.get("company") or "").strip()
                    map_name = (row.get("map") or "").strip()
                    device = (row.get("device") or "").strip()

                    if not company or not map_name or not device:
                        skipped += 1
                        errors.append(f"Linha {idx}: company/map/device vazios.")
                        continue

                    # Garante que só LORENZ TECH / RN51E seja importado
                    if company != "LORENZ TECH" or map_name != "RN51E":
                        skipped += 1
                        continue

                    # Verifica se já existe algum registro para esse company+map+device
                    existing = (
                        Record.query
                        .filter_by(company=company, map=map_name, device=device)
                        .first()
                    )
                    if existing:
                        skipped += 1
                        continue

                    # Converte campos numéricos com segurança
                    def to_int(val):
                        try:
                            return int(str(val).strip())
                        except Exception:
                            return 0

                    def to_float(val):
                        try:
                            return float(str(val).strip())
                        except Exception:
                            return 0.0

                    map_role = (row.get("tipo") or row.get("map_role") or "").strip().upper() or None
                    included_splices = to_int(row.get("incl") or row.get("included_splices_applied") or 0)
                    splices = to_int(row.get("splices") or 0)
                    price_device = to_float(row.get("device_price_usd") or 0.0)
                    total_usd = to_float(row.get("total_usd") or 0.0)
                    splicer = (row.get("splicer") or "DESCONHECIDO").strip()

                    rec = Record(
                        company=company,
                        map=map_name,
                        device=device,
                        splicer=splicer,
                        map_role=map_role,
                        included_splices_applied=included_splices,
                        splices=splices,
                        price_device_usd=price_device,
                        total_usd=total_usd,
                    )
                    db.session.add(rec)
                    inserted += 1

                except Exception as e:
                    skipped += 1
                    errors.append(f"Linha {idx}: erro {e}")

            db.session.commit()
            flash(
                f"Importação concluída. Inseridos: {inserted}, pulados: {skipped}.",
                "success",
            )
        except Exception as e:
            db.session.rollback()
            flash(f"Erro ao processar CSV: {e}", "danger")

        return redirect(url_for("admin_restore_rn51e"))

    return render_template(
        "admin_restore_rn51e.html",
        inserted=inserted,
        skipped=skipped,
        errors=errors,
    )

@app.route("/admin/ribbon-debug")
@admin_required
def admin_ribbon_debug():
    """Mostra estado dos registros ribbon para diagnostico."""
    ribbon_types = DeviceType.query.filter(DeviceType.is_ribbon == True).all()
    ribbon_map = {dt.name.lower(): dt for dt in ribbon_types}

    # Busca TODOS os records com type contendo RIBBON (case insensitive)
    from sqlalchemy import func
    ribbon_records = Record.query.filter(
        func.lower(Record.type).contains('ribbon')
    ).all()

    lines = []
    lines.append(f"=== DeviceTypes ribbon cadastrados ===")
    for dt in ribbon_types:
        lines.append(f"  id={dt.id} name='{dt.name}' is_ribbon={dt.is_ribbon} ribbon_price={dt.ribbon_price_usd} company={dt.company} project_id={dt.project_id}")

    lines.append(f"\n=== Records com type contendo RIBBON ===")
    for rec in ribbon_records:
        lines.append(f"  id={rec.id} type='{rec.type}' splices={rec.splices} ribbon_count={rec.ribbon_count} total={rec.total_usd} company={rec.company} project_id={rec.project_id}")
        rtype = (rec.type or "").lower().strip()
        dt = ribbon_map.get(rtype)
        lines.append(f"    -> DeviceType match: {dt.name if dt else 'NENHUM'} | ribbon_price={dt.ribbon_price_usd if dt else 'N/A'}")

    return "<pre>" + "\n".join(lines) + "</pre>"


@app.route("/admin/fix-ribbon", methods=["GET", "POST"])
@admin_required
def admin_fix_ribbon():
    """Corrige registros ribbon com preco zerado. Aceita record_id + ribbon_count manual."""
    fixed_records = 0
    errors = []

    # 1) Garante FALSE em DeviceTypes com is_ribbon NULL
    try:
        db.session.execute(text("UPDATE device_type SET is_ribbon = FALSE WHERE is_ribbon IS NULL"))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        errors.append(f"Fix NULL is_ribbon: {e}")

    # 2) Correcao manual: record_id + ribbon_count passados via GET ou POST
    manual_id_raw = (request.values.get("record_id") or "").strip()
    manual_count_raw = (request.values.get("ribbon_count") or "").strip()
    if manual_id_raw.isdigit() and manual_count_raw.isdigit():
        try:
            rec = Record.query.get(int(manual_id_raw))
            if rec:
                ribbon_types = DeviceType.query.filter(DeviceType.is_ribbon == True).all()
                ribbon_map = {dt.name.lower(): dt for dt in ribbon_types}
                rtype = (rec.type or "").lower().strip()
                dt = ribbon_map.get(rtype)
                if dt and dt.ribbon_price_usd:
                    rcount = int(manual_count_raw)
                    price_fitas = float(rcount) * float(dt.ribbon_price_usd)
                    price_enc = float(dt.value_usd or 0.0)
                    rec.ribbon_count = rcount
                    rec.splices = 0
                    rec.price_splices_usd = price_fitas
                    rec.price_device_usd = price_enc
                    rec.total_usd = price_fitas + price_enc
                    db.session.commit()
                    fixed_records += 1
                else:
                    errors.append(f"Record {manual_id_raw}: DeviceType nao encontrado ou sem preco ribbon.")
        except Exception as e:
            db.session.rollback()
            errors.append(f"Correcao manual: {e}")

    # 3) Recalcula automaticamente registros ribbon com ribbon_count preenchido e total zerado
    try:
        ribbon_types = DeviceType.query.filter(DeviceType.is_ribbon == True).all()
        ribbon_map = {dt.name.lower(): dt for dt in ribbon_types}
        if ribbon_map:
            all_records = Record.query.filter(
                Record.total_usd == 0.0,
                Record.ribbon_count.isnot(None),
            ).all()
            for rec in all_records:
                rtype = (rec.type or "").lower().strip()
                dt = ribbon_map.get(rtype)
                if dt and dt.ribbon_price_usd and rec.ribbon_count:
                    price_fitas = float(rec.ribbon_count) * float(dt.ribbon_price_usd)
                    price_enc = float(dt.value_usd or 0.0)
                    rec.price_splices_usd = price_fitas
                    rec.price_device_usd = price_enc
                    rec.total_usd = price_fitas + price_enc
                    rec.splices = 0
                    fixed_records += 1
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        errors.append(f"Fix automatico: {e}")

    msg = f"Corrigidos: {fixed_records} lancamentos ribbon."
    if errors:
        msg += " Erros: " + "; ".join(errors)
    flash(msg, "success" if not errors else "warning")
    return redirect(url_for("index"))


# ═══════════════════════════════════════════════════════
# HORAS TRABALHADAS
# ═══════════════════════════════════════════════════════

@app.route("/hours", methods=["GET", "POST"])
@login_required
def hour_entry():
    """Tela de lancamento de horas trabalhadas."""
    is_admin = bool(getattr(current_user, "is_admin", False))

    # Carrega empresas e projetos para o seletor
    companies = []
    projects_by_company = {}
    if is_admin:
        companies = sorted(set(
            r.company for r in Record.query.with_entities(Record.company).distinct()
            if r.company
        ))
        for proj in Project.query.order_by(Project.name).all():
            projects_by_company.setdefault(proj.company or "", []).append({
                "id": proj.id, "name": proj.name
            })
    else:
        company = getattr(current_user, "company_name", None) or ""
        if company:
            companies = [company]
            for proj in Project.query.filter_by(company=company).order_by(Project.name).all():
                projects_by_company.setdefault(company, []).append({
                    "id": proj.id, "name": proj.name
                })

    # Carrega taxas horárias disponíveis
    hourly_rates = HourlyRate.query.order_by(HourlyRate.company, HourlyRate.description).all()

    # Carrega mapas disponíveis por projeto
    maps_by_project = {}
    for m in CompanyMap.query.order_by(CompanyMap.name).all():
        maps_by_project.setdefault(str(m.project_id) if m.project_id else m.company or "", []).append(m.name)

    errors = []
    if request.method == "POST":
        company = (request.form.get("company") or "").strip() or None
        project_id_raw = (request.form.get("project_id") or "").strip()
        project_id = int(project_id_raw) if project_id_raw.isdigit() else None
        splicer = (request.form.get("splicer") or "").strip() or (
            getattr(current_user, "splicer_name", None) or current_user.username
        )
        hours_raw = (request.form.get("hours") or "0").strip()
        description = (request.form.get("description") or "").strip() or None
        map_name = (request.form.get("map_name") or "").strip() or None
        rate_id_raw = (request.form.get("rate_id") or "").strip()
        created_raw = (request.form.get("created") or "").strip()

        try:
            hours = float(hours_raw or 0)
        except ValueError:
            hours = 0.0
            errors.append("Número de horas inválido.")

        rate = HourlyRate.query.get(int(rate_id_raw)) if rate_id_raw.isdigit() else None
        if not rate:
            errors.append("Selecione uma taxa horária.")

        try:
            created_date = datetime.strptime(created_raw, "%Y-%m-%d") if created_raw else datetime.utcnow()
        except ValueError:
            created_date = datetime.utcnow()

        if not errors and hours > 0 and rate:
            total = hours * rate.rate_usd
            hr = HourRecord(
                company=company,
                project_id=project_id,
                splicer=splicer,
                created_date=created_date,
                hours=hours,
                description=description,
                map_name=map_name,
                rate_usd=rate.rate_usd,
                total_usd=total,
                billing_code=rate.billing_code,
            )
            db.session.add(hr)
            db.session.commit()
            flash(f"Lançamento de {hours}h registrado. Total: ${total:.2f}", "success")
            return redirect(url_for("hour_entry"))
        elif not errors:
            errors.append("Informe um número de horas válido.")

    today = datetime.utcnow().strftime("%Y-%m-%d")
    splicer_options = []
    if is_admin:
        splicer_options = [
            (u.splicer_name or u.username)
            for u in User.query.order_by(User.username).all()
            if (u.splicer_name or u.username)
        ]

    return render_template("hour_entry.html",
        companies=companies,
        projects_by_company=projects_by_company,
        maps_by_project=maps_by_project,
        hourly_rates=hourly_rates,
        splicer_options=splicer_options,
        errors=errors,
        today=today,
        is_admin=is_admin,
    )


@app.route("/hours/list")
@login_required
def hour_list():
    """Lista de lançamentos de horas."""
    is_admin = bool(getattr(current_user, "is_admin", False))
    company_filter = request.args.get("company") or None
    start_raw = request.args.get("start") or None
    end_raw = request.args.get("end") or None

    q = HourRecord.query
    if not is_admin:
        enforced = getattr(current_user, "splicer_name", None) or current_user.username
        q = q.filter(HourRecord.splicer == enforced)
    if company_filter:
        q = q.filter(HourRecord.company == company_filter)
    if start_raw:
        try:
            q = q.filter(HourRecord.created_date >= datetime.fromisoformat(start_raw))
        except ValueError:
            pass
    if end_raw:
        try:
            q = q.filter(HourRecord.created_date < datetime.fromisoformat(end_raw) + timedelta(days=1))
        except ValueError:
            pass

    records = q.order_by(HourRecord.created_date.desc()).all()
    total = sum(r.total_usd or 0 for r in records)
    return render_template("hour_list.html", records=records, total=total,
                           company_filter=company_filter or "",
                           start=start_raw or "", end=end_raw or "",
                           is_admin=is_admin)


@app.route("/hours/<int:hid>/delete", methods=["POST"])
@admin_required
def hour_delete(hid: int):
    hr = HourRecord.query.get_or_404(hid)
    db.session.delete(hr)
    db.session.commit()
    flash("Lançamento de horas removido.", "success")
    return redirect(url_for("hour_list"))


# ── Configuração de taxas horárias ─────────────────────

@app.route("/settings/hourly-rate/add", methods=["POST"])
@admin_required
def settings_hourly_rate_add():
    company = (request.form.get("company") or "").strip() or None
    project_id_raw = (request.form.get("project_id") or "").strip()
    project_id = int(project_id_raw) if project_id_raw.isdigit() else None
    next_url = (request.form.get("next") or "").strip() or None
    try:
        rate = float(request.form.get("rate_usd") or 0)
    except ValueError:
        rate = 0.0
    description = (request.form.get("description") or "").strip() or None
    billing_code = (request.form.get("billing_code") or "").strip() or None

    hr = HourlyRate(
        company=company, project_id=project_id,
        rate_usd=rate, description=description, billing_code=billing_code,
    )
    db.session.add(hr)
    db.session.commit()
    flash("Taxa horária salva.", "success")
    return redirect(next_url or url_for("settings"))


@app.route("/settings/hourly-rate/<int:rid>/delete", methods=["POST"])
@admin_required
def settings_hourly_rate_delete(rid: int):
    next_url = _safe_next(request.form.get("next") or request.args.get("next"))
    hr = HourlyRate.query.get_or_404(rid)
    db.session.delete(hr)
    db.session.commit()
    flash("Taxa horária removida.", "success")
    return redirect(next_url or url_for("settings"))


# ─────────────────────────────────────────────────────────────
#  v160 — LINK DA CÂMERA (celular tira foto com carimbo e lança no dispositivo)
# ─────────────────────────────────────────────────────────────
import secrets as _cam_secrets


def _cam_get_or_create(user_id: int):
    cl = CamLink.query.get(user_id)
    if not cl:
        cl = CamLink(user_id=user_id, token=_cam_secrets.token_urlsafe(18))
        db.session.add(cl)
        db.session.commit()
    return cl


def _cam_user_from_token(token: str):
    cl = CamLink.query.filter_by(token=token).first() if token else None
    if not cl:
        abort(404)
    u = User.query.get(cl.user_id)
    if not u or getattr(u, "is_active", True) is False:
        abort(404)
    if getattr(u, "is_company_owner", False) and not getattr(u, "is_admin", False):
        abort(403)
    return cl, u


def _cam_map_for_record(rec):
    return CompanyMap.query.filter(
        CompanyMap.name == rec.map, CompanyMap.company == rec.company
    ).order_by(CompanyMap.id.asc()).first()


def _cam_user_can_use_map(u, mp) -> bool:
    if mp is None:
        return bool(getattr(u, "is_admin", False))
    if getattr(u, "is_admin", False):
        return True
    if mp.allowed_splicers and u not in mp.allowed_splicers:
        return False
    return True


@app.route("/camera")
@login_required
def camera_link_page():
    if _hide_people():
        flash("Dono de empresa só pode visualizar.", "danger")
        return redirect(url_for("index"))
    cl = _cam_get_or_create(current_user.id)
    my_link = url_for("cam_phone", token=cl.token, _external=True)
    users_links = []
    if getattr(current_user, "is_admin", False):
        for u in User.query.order_by(User.username).all():
            if getattr(u, "is_company_owner", False) and not getattr(u, "is_admin", False):
                continue
            if getattr(u, "is_active", True) is False:
                continue
            c = CamLink.query.get(u.id)
            users_links.append({
                "id": u.id, "name": (u.splicer_name or u.username),
                "link": url_for("cam_phone", token=c.token, _external=True) if c else None,
            })
    rec = Record.query.get(cl.record_id) if cl.record_id else None
    return render_template("camera_link.html", my_link=my_link, users_links=users_links, target=rec)


@app.route("/camera/regenerate", methods=["POST"])
@login_required
def camera_link_regenerate():
    """Gera link novo (o antigo para de funcionar). Admin pode gerar para outro usuário."""
    uid = current_user.id
    if getattr(current_user, "is_admin", False) and request.form.get("user_id"):
        uid = int(request.form.get("user_id"))
    elif _hide_people():
        abort(403)
    cl = CamLink.query.get(uid)
    if cl:
        cl.token = _cam_secrets.token_urlsafe(18)
        db.session.commit()
    else:
        _cam_get_or_create(uid)
    flash("Link da câmera gerado.", "success")
    return redirect(url_for("camera_link_page"))


@app.route("/api/camera/target", methods=["POST"])
@login_required
def api_camera_target():
    """iPad/computador escolhe o dispositivo; o celular do mesmo usuário passa a fotografar para ele."""
    if _hide_people():
        return jsonify({"ok": False, "error": "Dono de empresa não pode lançar fotos."}), 403
    data = request.get_json(silent=True) or {}
    rid = data.get("record_id") or request.form.get("record_id")
    try:
        rid = int(rid)
    except Exception:
        return jsonify({"ok": False, "error": "Dispositivo inválido."}), 400
    rec = Record.query.get(rid)
    if not rec:
        return jsonify({"ok": False, "error": "Dispositivo não encontrado."}), 404
    mp = _cam_map_for_record(rec)
    if not _cam_user_can_use_map(current_user, mp):
        return jsonify({"ok": False, "error": "Sem acesso a este mapa."}), 403
    cl = _cam_get_or_create(current_user.id)
    cl.record_id = rec.id
    cl.set_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "device": rec.device, "map": rec.map,
                    "link": url_for("cam_phone", token=cl.token, _external=True)})


@app.route("/cam/<token>")
def cam_phone(token):
    cl, u = _cam_user_from_token(token)
    return render_template("camera_phone.html", token=token,
                           user_name=(u.splicer_name or u.username))


@app.route("/cam/<token>/manifest.json")
def cam_manifest(token):
    _cam_user_from_token(token)
    return jsonify({
        "name": "SPLICER Câmera", "short_name": "Câmera",
        "start_url": url_for("cam_phone", token=token),
        "scope": url_for("cam_phone", token=token),
        "display": "standalone", "background_color": "#000000", "theme_color": "#000000",
        "icons": [{"src": url_for("static", filename="icons/icon-192.png"), "sizes": "192x192", "type": "image/png"},
                  {"src": url_for("static", filename="icons/icon-512.png"), "sizes": "512x512", "type": "image/png"}],
    })


@app.route("/cam/<token>/state")
def cam_state(token):
    cl, u = _cam_user_from_token(token)
    rec = Record.query.get(cl.record_id) if cl.record_id else None
    if not rec:
        return jsonify({"ok": True, "record_id": None})
    return jsonify({
        "ok": True, "record_id": rec.id, "device": rec.device, "map": rec.map,
        "set_at": cl.set_at.isoformat() + "Z" if cl.set_at else None,
        "n_photos": RecordPhoto.query.filter_by(record_id=rec.id).count(),
    })


@app.route("/cam/<token>/upload", methods=["POST"])
def cam_upload(token):
    try:
        return _cam_upload_impl(token)
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"Erro no servidor: {type(e).__name__}: {e}"[:300]}), 500


def _cam_upload_impl(token):
    """Recebe a foto já carimbada pelo celular e faz o mesmo que o Foto Auto,
    mas no dispositivo escolhido (não depende da IA achar o nome).
    A foto SEMPRE fica salva no dispositivo, mesmo se a IA falhar."""
    cl, u = _cam_user_from_token(token)
    try:
        rid = int(request.form.get("record_id") or 0)
    except Exception:
        rid = 0
    rec = Record.query.get(rid) if rid else None
    if not rec:
        return jsonify({"ok": False, "error": "Dispositivo não encontrado."}), 404
    mp = _cam_map_for_record(rec)
    if not _cam_user_can_use_map(u, mp):
        return jsonify({"ok": False, "error": "Sem acesso a este mapa."}), 403
    f = request.files.get("photo")
    if not f:
        return jsonify({"ok": False, "error": "Foto não recebida."}), 400
    raw = f.read()
    fname = f.filename or "foto.jpg"
    ctype = f.content_type or "image/jpeg"
    if not raw:
        return jsonify({"ok": False, "error": "Foto vazia."}), 400
    if _photo_is_duplicate(rec, raw, ctype):
        return jsonify({"ok": True, "duplicate": True, "action": "duplicate", "device": rec.device})

    splicer_name = getattr(u, "splicer_name", None) or u.username
    company = rec.company
    project_id = mp.project_id if mp else rec.project_id
    map_name = rec.map
    try:
        photo_type, parsed, ai_error = classify_photo_with_ai(raw)
    except Exception as e:
        photo_type, parsed, ai_error = "unknown", {}, str(e)
    if ai_error or photo_type not in ("splice", "test", "placed"):
        # IA não ajudou: guarda a foto no dispositivo mesmo assim (nunca perde foto)
        _save_photo_to_record(rec, raw, fname, ctype)
        db.session.commit()
        return jsonify({"ok": True, "action": "saved", "device": rec.device,
                        "note": ai_error or "Foto salva (tipo não reconhecido)."})
    parsed = dict(parsed or {})
    parsed["device_name"] = rec.device
    try:
        result = _process_photo_result(rec, raw, fname, ctype, photo_type, parsed,
                                       splicer_name, company, project_id, map_name)
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        rec = Record.query.get(rid)
        _save_photo_to_record(rec, raw, fname, ctype)
        db.session.commit()
        return jsonify({"ok": True, "action": "saved", "device": rec.device, "note": f"Foto salva; lançamento automático falhou: {e}"})
    result = dict(result or {})
    result.setdefault("device", rec.device)
    return jsonify(result)


# ─────────────────────────────────────────────────────────────
#  v162 — CABO PASSADO (construção marca os trechos; verde = passado, vermelho = falta)
# ─────────────────────────────────────────────────────────────
def _cable_user_name():
    return (getattr(current_user, "splicer_name", None) or current_user.username or "").strip()


def _cable_can_edit():
    return bool(getattr(current_user, "is_admin", False)) or bool(getattr(current_user, "is_construcao", False))


def _cable_seg_json(sg):
    try:
        coords = json.loads(sg.coords or "[]")
    except Exception:
        coords = []
    return {
        "id": sg.id, "a": sg.a_record_id, "b": sg.b_record_id, "cable": sg.cable_name or "",
        "coords": coords, "length_m": sg.length_m, "status": sg.status or "pending",
        "updated_by": sg.updated_by or "", "updated_at": (sg.updated_at.isoformat() + "Z") if sg.updated_at else None,
    }


def _cable_len(coords):
    import math as _m
    tot = 0.0
    for i in range(1, len(coords)):
        la1, lo1 = coords[i - 1]; la2, lo2 = coords[i]
        p1, p2 = _m.radians(la1), _m.radians(la2)
        dp, dl = p2 - p1, _m.radians(lo2 - lo1)
        a = _m.sin(dp / 2) ** 2 + _m.cos(p1) * _m.cos(p2) * _m.sin(dl / 2) ** 2
        tot += 2 * 6371000 * _m.asin(min(1.0, _m.sqrt(a)))
    return round(tot, 1)


def _cable_clean_coords(raw):
    out = []
    for p in (raw or []):
        try:
            la, lo = float(p[0]), float(p[1])
            if -90 <= la <= 90 and -180 <= lo <= 180:
                out.append([round(la, 6), round(lo, 6)])
        except Exception:
            continue
    return out


@app.route("/api/maps/<int:map_id>/cables", methods=["GET"])
@login_required
def api_map_cables(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)
    segs = CableSegment.query.filter_by(map_id=mp.id).order_by(CableSegment.id).all()
    last = None
    for sg in segs:
        if sg.updated_at and (last is None or sg.updated_at > last.updated_at):
            last = sg
    return jsonify({
        "ok": True, "can_edit": _cable_can_edit(), "is_admin": bool(getattr(current_user, "is_admin", False)),
        "segments": [_cable_seg_json(sg) for sg in segs],
        "last": {"by": last.updated_by, "at": last.updated_at.isoformat() + "Z"} if last else None,
    })


@app.route("/api/cables/<int:sid>/status", methods=["POST"])
@login_required
def api_cable_status(sid):
    if not _cable_can_edit():
        return jsonify({"ok": False, "error": "Sem permissão."}), 403
    sg = CableSegment.query.get_or_404(sid)
    mp = CompanyMap.query.get_or_404(sg.map_id)
    ensure_map_access(mp)
    data = request.get_json(silent=True) or {}
    st = (data.get("status") or "").strip()
    if st not in ("pending", "done"):
        return jsonify({"ok": False, "error": "Status inválido."}), 400
    sg.status = st
    sg.updated_by = _cable_user_name()
    sg.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "segment": _cable_seg_json(sg)})


@app.route("/api/maps/<int:map_id>/cables/status-bulk", methods=["POST"])
@login_required
def api_cable_status_bulk(map_id):
    """v163 — lança de uma vez os trechos selecionados (depois de confirmar na tela)."""
    if not _cable_can_edit():
        return jsonify({"ok": False, "error": "Sem permissão."}), 403
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)
    data = request.get_json(silent=True) or {}
    def _ids(k):
        out = set()
        for x in (data.get(k) or []):
            try: out.add(int(x))
            except Exception: pass
        return out
    done_ids, pend_ids = _ids("done"), _ids("pending")
    who, now = _cable_user_name(), datetime.utcnow()
    changed = []
    for sg in CableSegment.query.filter(CableSegment.map_id == mp.id,
                                        CableSegment.id.in_(list(done_ids | pend_ids) or [-1])).all():
        sg.status = "done" if sg.id in done_ids else "pending"
        sg.updated_by, sg.updated_at = who, now
        changed.append(sg)
    db.session.commit()
    return jsonify({"ok": True, "segments": [_cable_seg_json(sg) for sg in changed],
                    "last": {"by": who, "at": now.isoformat() + "Z"} if changed else None})


@app.route("/api/maps/<int:map_id>/cables/add", methods=["POST"])
@login_required
def api_cable_add(map_id):
    """Cria um ou vários trechos. Construção: trecho novo já entra como passado (verde) por padrão."""
    if not _cable_can_edit():
        return jsonify({"ok": False, "error": "Sem permissão."}), 403
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)
    data = request.get_json(silent=True) or {}
    items = data.get("segments") or [data]
    is_admin = bool(getattr(current_user, "is_admin", False))
    existing = {(min(s.a_record_id or 0, s.b_record_id or 0), max(s.a_record_id or 0, s.b_record_id or 0))
                for s in CableSegment.query.filter_by(map_id=mp.id).all() if s.a_record_id and s.b_record_id}
    created = []
    now = datetime.utcnow()
    who = _cable_user_name()
    for it in items[:500]:
        coords = _cable_clean_coords(it.get("coords"))
        if len(coords) < 2:
            continue
        a = it.get("a"); b = it.get("b")
        try:
            a = int(a) if a else None; b = int(b) if b else None
        except Exception:
            a = b = None
        if a and b:
            key = (min(a, b), max(a, b))
            if key in existing:
                continue
            existing.add(key)
        st = (it.get("status") or ("pending" if is_admin else "done")).strip()
        if st not in ("pending", "done"):
            st = "pending"
        sg = CableSegment(map_id=mp.id, a_record_id=a, b_record_id=b,
                          cable_name=(str(it.get("cable") or "")[:120] or None),
                          coords=json.dumps(coords), length_m=_cable_len(coords), status=st,
                          created_by=who, created_at=now,
                          updated_by=(who if st == "done" else None), updated_at=(now if st == "done" else None))
        db.session.add(sg)
        db.session.flush()
        created.append(_cable_seg_json(sg))
    db.session.commit()
    return jsonify({"ok": True, "created": created})


@app.route("/api/cables/<int:sid>/delete", methods=["POST"])
@login_required
def api_cable_delete(sid):
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Só admin apaga trecho."}), 403
    sg = CableSegment.query.get_or_404(sid)
    db.session.delete(sg)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/users/<int:uid>/construcao-acesso", methods=["GET", "POST"])
@admin_required
def cons_access_page(uid):
    """v163 — escolhe empresa(s) e mapas que o usuário da Construção pode ver."""
    u = User.query.get_or_404(uid)
    maps = CompanyMap.query.order_by(CompanyMap.company, CompanyMap.name).all()
    if request.method == "POST":
        comps = set(request.form.getlist("company_all"))
        mids = set()
        for x in request.form.getlist("map_id"):
            try:
                mids.add(int(x))
            except Exception:
                pass
        ConsAccess.query.filter_by(user_id=u.id).delete()
        for c in sorted(comps):
            db.session.add(ConsAccess(user_id=u.id, company=c, map_id=None))
        comp_of = {m.id: m.company for m in maps}
        for mid in sorted(mids):
            if comp_of.get(mid) in comps:
                continue   # já está liberado pela empresa inteira
            db.session.add(ConsAccess(user_id=u.id, company=comp_of.get(mid), map_id=mid))
        db.session.commit()
        flash("Acesso da construção salvo.", "success")
        return redirect(url_for("cons_access_page", uid=u.id))
    rows = ConsAccess.query.filter_by(user_id=u.id).all()
    comp_all = {r.company for r in rows if r.company and not r.map_id}
    map_sel = {r.map_id for r in rows if r.map_id}
    groups = {}
    for m in maps:
        groups.setdefault(m.company or "—", []).append(m)
    return render_template("cons_access.html", u=u, groups=groups, comp_all=comp_all, map_sel=map_sel)


if __name__ == "__main__":
    app.run(debug=True)





# ─────────────────────────────────────────────────────────────
#  HELPERS compartilhados — Auto Photo
# ─────────────────────────────────────────────────────────────


def _parse_gps_str(gps_str):
    """Converte string GPS do Claude para (lat, lon) floats.

    Suporta formatos:
      "38.811911,-82.216242"          → lat=38.811911 lon=-82.216242
      "38.811911°N, 82.216242°W"      → lat=38.811911 lon=-82.216242
      "28.800409N, 81.635749W"        → lat=28.800409 lon=-81.635749
      "38.811911, -82.216242"         → lat=38.811911 lon=-82.216242
    """
    import re as _re
    if not gps_str:
        return None, None
    s = gps_str.strip()
    # Tenta extrair com regex: dois números com direções opcionais
    pat = _re.compile(
        r'([+-]?\d+\.?\d*)\s*°?\s*([NSns])?\s*[,\s]+\s*([+-]?\d+\.?\d*)\s*°?\s*([EWew])?'
    )
    m = pat.search(s)
    if not m:
        return None, None
    lat = float(m.group(1))
    lat_dir = (m.group(2) or '').upper()
    lon = float(m.group(3))
    lon_dir = (m.group(4) or '').upper()
    if lat_dir == 'S':
        lat = -abs(lat)
    if lon_dir == 'W':
        lon = -abs(lon)
    # Garante que lon negativo se já vier negativo no string
    return lat, lon

def _photo_is_duplicate(rec, raw_bytes, content_type) -> bool:
    """v147 — True se esta mesma foto já está salva neste dispositivo.
    Compara o arquivo enviado e o arquivo otimizado com as assinaturas guardadas; para fotos antigas
    (sem assinatura) calcula na hora a partir do que está salvo (banco ou R2) e guarda.
    Nunca levanta exceção: em caso de erro devolve False (não bloqueia o lançamento)."""
    try:
        import hashlib as _hashlib
        raw_h = _hashlib.md5(raw_bytes).hexdigest()
        try:
            opt_b, _ct = optimize_upload_bytes(raw_bytes, content_type or "image/jpeg")
            opt_h = _hashlib.md5(opt_b).hexdigest()
        except Exception:
            opt_h = None
        photos = RecordPhoto.query.filter_by(record_id=rec.id).all()
        if not photos:
            return False
        known = {h.photo_id: h for h in PhotoHash.query.filter(PhotoHash.photo_id.in_([p.id for p in photos])).all()}
        dup = False
        added = False
        for p in photos:
            h = known.get(p.id)
            if h is None:
                b = None
                try:
                    if p.data:
                        b = bytes(p.data)
                    elif getattr(p, "r2_key", None) and r2_enabled():
                        b = r2_get_bytes(p.r2_key)
                except Exception:
                    b = None
                if not b:
                    continue
                h = PhotoHash(photo_id=p.id, raw_md5=None, opt_md5=_hashlib.md5(b).hexdigest())
                db.session.add(h)
                added = True
            if (h.raw_md5 and h.raw_md5 == raw_h) or (h.opt_md5 and (h.opt_md5 == opt_h or h.opt_md5 == raw_h)):
                dup = True
        if added:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
        return dup
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        return False


def _save_photo_to_record(rec, raw_bytes, fname, content_type, is_test=False, is_placed=False, prefix=None):
    """Otimiza e salva uma foto em um Record. Retorna True se ok."""
    try:
        opt_bytes, opt_ct = optimize_upload_bytes(raw_bytes, content_type or "image/jpeg")
        thumb_b, thumb_ct = None, None
        try:
            from PIL import Image as _PILImage
            import io as _io
            img_pil = _PILImage.open(_io.BytesIO(opt_bytes))
            img_pil.thumbnail((480, 480))
            buf = _io.BytesIO()
            img_pil.save(buf, format="JPEG", quality=65)
            thumb_b = buf.getvalue()
            thumb_ct = "image/jpeg"
        except Exception:
            pass

        safe_fname = fname
        if is_placed and not safe_fname.startswith("placed__"):
            safe_fname = "placed__" + safe_fname
        if prefix and not safe_fname.startswith(prefix):
            safe_fname = prefix + safe_fname

        photo_rec = RecordPhoto(
            record_id=rec.id,
            filename=safe_fname[:255],
            data=opt_bytes,
            content_type=opt_ct,
            thumb_data=thumb_b,
            thumb_content_type=thumb_ct,
            is_test=is_test,
        )
        db.session.add(photo_rec)
        db.session.flush()

        # v147 — guarda a assinatura da foto (para ignorar se for enviada de novo)
        try:
            import hashlib as _hashlib
            with db.session.begin_nested():
                db.session.add(PhotoHash(photo_id=photo_rec.id,
                                         raw_md5=_hashlib.md5(raw_bytes).hexdigest(),
                                         opt_md5=_hashlib.md5(opt_bytes).hexdigest()))
        except Exception:
            pass

        if os.environ.get("R2_BUCKET"):
            r2_key = r2_key_for_record_photo(rec.id, safe_fname)
            thumb_key = r2_key.rsplit(".", 1)[0] + "_thumb.jpg" if thumb_b else None
            enqueue_r2_upload(photo_rec.id, r2_key, opt_bytes, opt_ct, thumb_key, thumb_b, thumb_ct)
        return True
    except Exception as e:
        print(f"[AUTO-PHOTO] Erro ao salvar foto: {e}", flush=True)
        return False


def _dev_norm(name) -> str:
    """v125: nome do dispositivo sem hífen/espaço/ponto/underline e em maiúsculas (CC-13120 == CC13120 == cc 13120)."""
    return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())


def _dev_norm_sql(col):
    """Mesma normalização de _dev_norm, feita no banco (funciona em SQLite e PostgreSQL)."""
    expr = db.func.trim(col)
    for ch in ("-", "_", " ", ".", "/"):
        expr = db.func.replace(expr, ch, "")
    return db.func.upper(expr)


# v206 — mapas em que o carimbo repete o mesmo nome em caixas diferentes:
# a caixa é reconhecida pelo splitter do carimbo (ex.: 88P 1S) E pelo local da foto.
_LOC_MAPS = {("FIBER FORCE", "SBNG_007_FDH_06")}
_LOC_RADIUS_M = 40.0


def _is_loc_map(company, map_name) -> bool:
    return ((company or "").strip().upper(), (map_name or "").strip().upper()) in _LOC_MAPS


def _splitter_key(name):
    """'SBNG_007_FDH_006 OLT08_88P_1S' / 'OLT 88P 1S' → '88P_1S'. None se não achar."""
    m = re.search(r"(\d{1,3})\s*P[\s_\-]*(\d{1,2})\s*S(?![A-Z]*\d)", str(name or "").upper())
    return f"{int(m.group(1))}P_{int(m.group(2))}S" if m else None


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    import math
    dy = (lat1 - lat2) * 111320.0
    dx = (lon1 - lon2) * 111320.0 * math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot(dx, dy)


def _resolve_loc_record(device_name, gps_str, map_name, company, project_id):
    """Acha a caixa por splitter + local. Retorna (rec, nome_para_criar, lat, lon, erro)."""
    key = _splitter_key(device_name)
    if not key:
        return None, None, None, None, f"Não consegui ler o splitter no carimbo ('{device_name}'). Lance esta foto manualmente."
    lat = lon = None
    try:
        lat, lon = _parse_gps_str((gps_str or "").strip())
    except Exception:
        lat = lon = None
    if lat is None or lon is None:
        return None, None, None, None, f"Sem GPS legível no carimbo de '{device_name}'. Neste mapa o local é obrigatório."
    recs = [r for r in Record.query.filter(Record.map == map_name, Record.company == company,
                                           Record.project_id == project_id).order_by(Record.id.asc()).all()
            if key in {_splitter_key(x) for x in (r.device or "").split(" / ")}]
    near = sorted(((_dist_m(lat, lon, r.latitude, r.longitude), r.id, r) for r in recs
                   if r.latitude is not None and r.longitude is not None), key=lambda t: t[:2])
    if near and near[0][0] <= _LOC_RADIUS_M:
        return near[0][2], None, lat, lon, None
    # caixa nova: se o nome já existe em outro local, numera para não confundir com a outra
    name, n = device_name.strip()[:110], 2
    used = {_dev_norm(d) for (d,) in db.session.query(Record.device).filter(
        Record.map == map_name, Record.company == company).all()}
    base = name
    while _dev_norm(name) in used:
        name = f"{base} - {n}"
        n += 1
    return None, name, lat, lon, None


def _find_record_by_name(device_name, map_name, company):
    """Localiza Record pelo nome do device no mapa (ignora maiúsc./hífen/espaço)."""
    rec = Record.query.filter(
        Record.map == map_name,
        Record.company == company,
        db.func.lower(db.func.trim(Record.device)) == device_name.strip().lower(),
    ).order_by(Record.id.asc()).first()
    if not rec and _dev_norm(device_name):
        # v125: CC13120 x CC-13120 → mesmo dispositivo. Prefere o que já tem lançamento.
        cands = Record.query.filter(
            Record.map == map_name,
            Record.company == company,
            _dev_norm_sql(Record.device) == _dev_norm(device_name),
        ).order_by(Record.id.asc()).all()
        if cands:
            launched = [c for c in cands if (c.splicer or "").strip() or int(c.splices or 0) > 0]
            rec = (launched or cands)[0]
    if not rec:
        rec = Record.query.filter(
            Record.map == map_name,
            Record.company == company,
            db.func.lower(Record.device).contains(device_name.strip().lower()),
        ).order_by(Record.id.asc()).first()
    return rec



def _parse_photo_datetime(photo_datetime_str):
    if not photo_datetime_str:
        return None
    import re as _re
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
                "%m/%d/%Y %H:%M", "%d/%m/%Y %H:%M",
                "%a, %b %d, %Y", "%a, %b %d, %Y %H:%M"):
        try:
            return datetime.strptime(photo_datetime_str.strip(), fmt)
        except ValueError:
            continue
    try:
        m = _re.search(r'(\d{4}-\d{2}-\d{2})', photo_datetime_str)
        if m:
            return datetime.strptime(m.group(1), "%Y-%m-%d")
    except Exception:
        pass
    return None

def _process_photo_result(rec, raw_bytes, fname, content_type, photo_type, parsed, splicer_name,
                           company, project_id, map_name):
    """Aplica resultado do Claude (splice/test/placed) no Record. Retorna dict de resultado."""
    if _is_loc_map(company, map_name):
        # v206 — neste mapa a foto não muda o tipo da caixa (lia OTE como CAN). CAN só manualmente.
        parsed = dict(parsed or {})
        parsed["device_type"] = ""

    if photo_type == "splice":
        # Fusões: só conta se Claude detectou etiqueta numerada (#1-12 etc.)
        # Se splices_confirmed=False, o Claude não viu etiqueta → lança 0
        splices_raw = parsed.get("splices")
        splices_confirmed = parsed.get("splices_confirmed", False)
        if splices_confirmed and splices_raw:
            splices_val = int(splices_raw)
        else:
            splices_val = 0
        # v126: foto extra do mesmo dispositivo sem número no carimbo NÃO zera as fusões já lidas
        if not splices_confirmed and int(rec.splices or 0) > 0 and (rec.splicer or "").strip():
            splices_val = int(rec.splices or 0)

        map_role    = (parsed.get("map_role") or "PONTA").strip().upper()
        ft_in       = (str(parsed.get("ft_in") or "")).strip() or None
        ft_out      = (str(parsed.get("ft_out") or "")).strip() or None
        if map_role == "PONTA":
            ft_out = None
        # Usa device_type da foto se disponível, senão mantém o tipo do record
        photo_device_type = (parsed.get("device_type") or "").strip().upper()
        if photo_device_type in ("OTE", "CAN") and rec.type != photo_device_type:
            rec.type = photo_device_type

        type_val         = (rec.type or "OTE").strip() or "OTE"
        device_for_price = type_val or rec.device

        map_obj = CompanyMap.query.filter(
            CompanyMap.company == company,
            CompanyMap.name == map_name,
            CompanyMap.project_id == project_id,
        ).order_by(CompanyMap.id.asc()).first()
        # MEIO/PONTA só vale no preço se o mapa tiver essa regra ligada
        price_role = map_role if (map_obj and bool(getattr(map_obj, "mid_end_enabled", False))) else None

        included_override, included_applied, _ = resolve_included_override(
            company=company, project_id=project_id,
            map_obj=map_obj, map_val=map_name, map_role=map_role,
        )
        is_rib, _ = device_is_ribbon(device_for_price, company, project_id)
        price_splices, price_device, total = compute_prices(
            splices=splices_val, device_name=device_for_price, company=company,
            project_id=project_id, included_override=included_override,
            map_role=price_role, ribbon_count=None,
        )
        _bcodes = compute_billing_codes(
            splices_val, device_for_price, company, project_id,
            map_role=price_role, ribbon_count=None,
        )

        # Data do lançamento = data da foto (não data do servidor)
        photo_dt = _parse_photo_datetime(parsed.get("photo_datetime"))

        rec.splicer                  = splicer_name
        rec.map_role                 = map_role
        rec.splices                  = 0 if is_rib else splices_val
        rec.ribbon_count             = None
        rec.billing_codes_json       = json.dumps(_bcodes, ensure_ascii=False) if _bcodes else None
        rec.price_splices_usd        = price_splices
        rec.price_device_usd         = price_device
        rec.total_usd                = total
        rec.included_splices_applied = included_applied
        rec.ft_in                    = ft_in
        rec.ft_out                   = ft_out
        rec.created_date             = photo_dt or rec.created_date or datetime.utcnow()

        _save_photo_to_record(rec, raw_bytes, fname, content_type, is_test=False, is_placed=False)
        db.session.commit()

        return {
            "file": fname, "ok": True, "action": "splice",
            "device": rec.device, "map_name": map_name,
            "map_role": map_role, "splices": splices_val,
            "splices_confirmed": splices_confirmed,
            "ft_in": ft_in, "ft_out": ft_out, "record_id": rec.id,
        }

    elif photo_type == "test":
        power_dbm  = parsed.get("power_dbm")
        power_uw   = parsed.get("power_uw")
        wavelength = parsed.get("wavelength_nm")

        # v144 — teste 1577 nm: vai para um campo separado, só ACRESCENTA (nunca apaga nada)
        try:
            _wl = int(float(wavelength or 0))
        except Exception:
            _wl = 0
        _is1577 = False
        if _is_1577_map(map_name or rec.map):
            _wtxt = str(parsed.get("wavelength_text") or "")
            if request.form.get("test_wl") == "1577" or 1450 <= _wl <= 1650 or "157" in _wtxt or "155" in _wtxt:
                _is1577 = True
            else:
                # segunda leitura focada só no comprimento de onda (bem sensível)
                _wl2 = read_wavelength_with_ai(raw_bytes) or 0
                if 1450 <= _wl2 <= 1650:
                    _is1577 = True
                    wavelength = _wl2
        if _is1577:
            if power_dbm is not None:
                existing = rec.test1577_levels or ""
                rec.test1577_levels = (existing + "," + _fmt_dbm(power_dbm)) if existing else _fmt_dbm(power_dbm)
            rec.test1577_date = datetime.utcnow()
            _save_photo_to_record(rec, raw_bytes, fname, content_type, is_test=False, is_placed=False, prefix="t1577__")
            db.session.commit()
            return {
                "file": fname, "ok": True, "action": "test1577",
                "device": rec.device, "map_name": map_name,
                "power_dbm": power_dbm, "power_uw": power_uw,
                "power_check": parsed.get("power_check"), "power_dbm_first": parsed.get("power_dbm_first"),
                "wavelength_nm": wavelength or 1577, "record_id": rec.id,
            }

        # v147 — foto nova de teste só ACRESCENTA. Antes, a primeira foto de cada lote (reset_test=1)
        # apagava níveis e fotos do teste anterior. Agora só apaga com pedido explícito (replace_test=1).
        reset = request.form.get("replace_test") == "1"
        if reset:
            rec.test_levels = None
            # Remove fotos de teste antigas
            old_test_photos = RecordPhoto.query.filter_by(record_id=rec.id, is_test=True).all()
            for p in old_test_photos:
                db.session.delete(p)
            db.session.flush()

        # Formato: cada porta é um valor dBm separado por vírgula
        if power_dbm is not None:
            dbm_str = _fmt_dbm(power_dbm)
            existing = rec.test_levels or ""
            rec.test_levels = (existing + "," + dbm_str) if existing else dbm_str

        rec.test_done = True
        rec.test_date = datetime.utcnow()

        _save_photo_to_record(rec, raw_bytes, fname, content_type, is_test=True, is_placed=False)
        db.session.commit()

        return {
            "file": fname, "ok": True, "action": "test",
            "device": rec.device, "map_name": map_name,
            "power_dbm": power_dbm, "power_uw": power_uw,
            "power_check": parsed.get("power_check"), "power_dbm_first": parsed.get("power_dbm_first"),
            "wavelength_nm": wavelength, "record_id": rec.id,
        }

    elif photo_type == "placed":
        if not rec.is_placed:
            rec.is_placed  = True
            rec.placed_by  = splicer_name
            rec.placed_at  = datetime.utcnow()

        _save_photo_to_record(rec, raw_bytes, fname, content_type, is_test=False, is_placed=True)
        db.session.commit()

        return {
            "file": fname, "ok": True, "action": "placed",
            "device": rec.device, "map_name": map_name, "record_id": rec.id,
        }

    else:
        return {"file": fname, "ok": False, "error": f"Tipo de foto não reconhecido: {photo_type}"}


# ─────────────────────────────────────────────────────────────
#  AUTO PHOTO LAUNCH — lançamento automático via foto do mapa
# ─────────────────────────────────────────────────────────────
@app.route("/api/maps/<int:map_id>/auto-photo-launch", methods=["POST"])
@login_required
def auto_photo_launch(map_id):
    """Recebe uma ou mais fotos Timemark do mapa e faz lançamento automático.

    Detecta automaticamente o tipo de cada foto:
      splice  → lança produção (splices, ft_in, ft_out, map_role)
      test    → registra teste (power_dbm, power_uw) — múltiplas fotos acumulam
      placed  → marca dispositivo como subido
      3. Atualiza o record com os dados extraídos (splices, ft_in, ft_out, map_role, preços)
      4. Salva a foto no record
      5. Retorna JSON com resultado por foto

    Não exige que o splicer preencha nada — 100% automático.
    """
    mp = CompanyMap.query.get_or_404(map_id)

    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        return jsonify({"ok": False, "error": "Dono de empresa não pode lançar produção."}), 403

    photos = [p for p in request.files.getlist("photos") if getattr(p, "filename", None)]
    if not photos:
        return jsonify({"ok": False, "error": "Nenhuma foto enviada."}), 400

    results = []
    company = mp.company
    project_id = mp.project_id
    map_name = mp.name
    splicer_name = getattr(current_user, "splicer_name", None) or current_user.username

    for photo_file in photos:
        fname = photo_file.filename or "foto.jpg"
        try:
            raw_bytes = photo_file.read()
        except Exception as e:
            results.append({"file": fname, "ok": False, "error": f"Erro ao ler arquivo: {e}"})
            continue

        # 1. Claude classifica e extrai dados da foto
        photo_type, parsed, ai_error = classify_photo_with_ai(raw_bytes, stamp_only=_is_loc_map(company, map_name))
        print(f"[AUTO-PHOTO] type={photo_type} device={parsed.get('device_name')} error={ai_error}", flush=True)

        if ai_error:
            results.append({"file": fname, "ok": False, "error": ai_error})
            continue
        if photo_type == "unknown":
            # Trata como placed sem device — não bloqueia o lote
            results.append({"file": fname, "ok": False, "error": "Tipo de foto não reconhecido."})
            continue

        device_name = parsed.get("device_name") or ""
        if not device_name:
            results.append({"file": fname, "ok": False, "error": "Claude não identificou o dispositivo."})
            continue

        # 2. Localiza o Record no banco
        if _is_loc_map(company, map_name):
            rec, _new_name, _lat, _lon, _err = _resolve_loc_record(
                device_name, parsed.get("gps"), map_name, company, project_id)
            if _err:
                results.append({"file": fname, "ok": False, "error": _err})
                continue
            if rec is None and mp.photo_create_enabled and photo_type in ("splice", "placed"):
                # cria a caixa sem valor; o preço entra quando chega a foto da caixa aberta
                rec = Record(map=map_name, device=_new_name, type="OTE", company=company, project_id=project_id,
                             splicer="", splices=0, latitude=_lat, longitude=_lon, created_date=None)
                db.session.add(rec)
                db.session.flush()
                print(f"[AUTO-PHOTO] v206 nova caixa por local: {_new_name} {_lat},{_lon}", flush=True)
            elif rec is None:
                results.append({"file": fname, "ok": False,
                                "error": f"'{device_name}' não tem caixa lançada neste local. Lance a caixa antes do teste."})
                continue
        else:
            rec = _find_record_by_name(device_name, map_name, company)

        # Verifica duplicação por hash da foto (evita lançar a mesma foto duas vezes)
        if rec:
            # v147 — antes comparava o arquivo enviado com o arquivo já otimizado (nunca batia)
            if _photo_is_duplicate(rec, raw_bytes, photo_file.content_type or "image/jpeg"):
                results.append({
                    "file": fname, "ok": False, "duplicate": True,
                    "error": f"Foto já lançada anteriormente para '{device_name}'. Ignorado."
                })
                continue

        if not rec:
            # Se o mapa tem photo_create_enabled e a foto é splice box → cria o device
            if mp.photo_create_enabled and photo_type == "splice":
                gps_str = (parsed.get("gps") or "").strip()
                lat, lon = None, None
                if gps_str:
                    try:
                        lat, lon = _parse_gps_str(gps_str)
                        if lat is None:
                            raise ValueError('GPS inválido')
                    except Exception:
                        pass

                map_role = (parsed.get("map_role") or "PONTA").strip().upper()
                splices_val = parsed.get("splices") or 0
                ft_in  = (str(parsed.get("ft_in") or "")).strip() or None
                ft_out = (str(parsed.get("ft_out") or "")).strip() or None
                if map_role == "PONTA":
                    ft_out = None
                # Detecta CAN ou OTE pela foto
                photo_device_type = (parsed.get("device_type") or "OTE").strip().upper()
                auto_type = "CAN" if photo_device_type == "CAN" else "OTE"

                # Fusões: só se confirmadas (etiqueta numerada visível na foto)
                auto_splices_confirmed = bool(parsed.get('splices_confirmed', False))
                auto_splices = int(parsed.get('splices') or 0) if auto_splices_confirmed else 0
                # MEIO/PONTA só vale no preço se o mapa tiver essa regra ligada
                price_role = map_role if bool(getattr(mp, "mid_end_enabled", False)) else None

                # Calcula preços com a tabela do PROJETO do mapa (project_id = mp.project_id)
                included_override, included_applied, _ = resolve_included_override(
                    company=company, project_id=project_id,
                    map_obj=mp, map_val=map_name, map_role=map_role,
                )
                is_rib, _ = device_is_ribbon(auto_type, company, project_id)
                # Antes cobrava as fusões lidas mesmo sem confirmação, mas gravava 0 fusões.
                price_splices, price_device, total = compute_prices(
                    splices=auto_splices, device_name=auto_type, company=company,
                    project_id=project_id, included_override=included_override,
                    map_role=price_role, ribbon_count=None,
                )
                _bcodes = compute_billing_codes(
                    auto_splices, auto_type, company, project_id,
                    map_role=price_role, ribbon_count=None,
                )

                # Data do novo device = data da foto
                auto_photo_dt = _parse_photo_datetime(parsed.get('photo_datetime'))

                rec = Record(
                    map=map_name,
                    device=device_name,
                    type=auto_type,
                    company=company,
                    project_id=project_id,
                    splicer=splicer_name,
                    map_role=map_role,
                    splices=auto_splices,
                    ft_in=ft_in,
                    ft_out=ft_out,
                    latitude=lat,
                    longitude=lon,
                    price_splices_usd=price_splices,
                    price_device_usd=price_device,
                    total_usd=total,
                    billing_codes_json=json.dumps(_bcodes, ensure_ascii=False) if _bcodes else None,
                    included_splices_applied=included_applied,
                    created_date=auto_photo_dt or datetime.utcnow(),
                )
                db.session.add(rec)
                db.session.flush()
                print(f"[AUTO-PHOTO] Criado novo device: {device_name} lat={lat} lon={lon}", flush=True)

                _save_photo_to_record(rec, raw_bytes, fname, photo_file.content_type or "image/jpeg")
                db.session.commit()

                results.append({
                    "file": fname, "ok": True, "action": "created",
                    "device": device_name, "map_name": map_name,
                    "map_role": map_role, "splices": splices_val,
                    "ft_in": ft_in, "ft_out": ft_out,
                    "lat": lat, "lon": lon, "record_id": rec.id,
                })
                continue
            else:
                available = [r.device for r in Record.query.filter(
                    Record.map == map_name, Record.company == company
                ).limit(10).all()]
                print(f"[AUTO-PHOTO] Devices disponíveis: {available}", flush=True)
                msg = f"'{device_name}' não encontrado no mapa '{map_name}'."
                if not mp.photo_create_enabled:
                    msg += " (Auto-criação desativada neste mapa)"
                elif photo_type != "splice":
                    msg += " (Auto-criação só funciona com foto de splice box)"
                results.append({"file": fname, "ok": False, "error": msg})
                continue

        # 3. Processa conforme tipo
        result = _process_photo_result(
            rec, raw_bytes, fname, photo_file.content_type or "image/jpeg",
            photo_type, parsed, splicer_name, company, project_id, map_name,
        )
        results.append(result)

    all_ok = all(r["ok"] for r in results)
    return jsonify({"ok": all_ok, "results": results})


# ─────────────────────────────────────────────────────────────
#  FOTO AUTOMÁTICO GLOBAL — sem precisar abrir mapa
# ─────────────────────────────────────────────────────────────

@app.route("/auto-photo")
@login_required
def auto_photo_page():
    """Tela dedicada de lançamento automático por foto (acessível da navbar)."""
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Dono de empresa só pode visualizar.", "danger")
        return redirect(url_for("index"))
    return render_template("auto_photo.html")


@app.route("/api/auto-photo-global-launch", methods=["POST"])
@login_required
def auto_photo_global_launch():
    """Recebe fotos Timemark e lança produção automaticamente.

    Fluxo por foto:
      1. Claude lê: device_name, splices, map_role, ft_in, ft_out, gps
      2. GPS da foto é comparado com latitude/longitude de todos os Records
         para encontrar o dispositivo mais próximo (match por nome + proximidade)
      3. Se o nome do dispositivo bater com algum Record perto do GPS → lança
      4. Fallback: busca só pelo nome do dispositivo sem filtro GPS
    """
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        return jsonify({"ok": False, "error": "Sem permissão."}), 403

    photos = [p for p in request.files.getlist("photos") if getattr(p, "filename", None)]
    if not photos:
        return jsonify({"ok": False, "error": "Nenhuma foto enviada."}), 400

    splicer_name = getattr(current_user, "splicer_name", None) or current_user.username
    user_company = getattr(current_user, "company_name", None) or getattr(current_user, "default_company", None)

    def haversine_m(lat1, lon1, lat2, lon2):
        """Distância em metros entre dois pontos GPS."""
        import math
        R = 6_371_000
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlam = math.radians(lon2 - lon1)
        a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlam/2)**2
        return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    results = []

    for photo_file in photos:
        fname = photo_file.filename or "foto.jpg"
        try:
            raw_bytes = photo_file.read()
        except Exception as e:
            results.append({"file": fname, "ok": False, "error": f"Erro ao ler arquivo: {e}"})
            continue

        # 1. Claude classifica e extrai dados da foto
        photo_type, parsed, ai_error = classify_photo_with_ai(raw_bytes)
        print(f"[AUTO-PHOTO-GLOBAL] type={photo_type} device={parsed.get('device_name')} error={ai_error}", flush=True)

        if ai_error:
            results.append({"file": fname, "ok": False, "error": ai_error})
            continue
        if photo_type == "unknown":
            # Trata como placed sem device — não bloqueia o lote
            results.append({"file": fname, "ok": False, "error": "Tipo de foto não reconhecido."})
            continue

        device_name = parsed.get("device_name") or ""
        gps_str     = (parsed.get("gps") or "").strip()

        # 2. Localiza Record pelo nome + GPS
        rec = None
        gps_distance_m = None
        photo_lat = photo_lon = None

        if gps_str:
            try:
                photo_lat, photo_lon = _parse_gps_str(gps_str)
                if photo_lat is None:
                    raise ValueError('GPS inválido')
            except Exception:
                pass

        if not device_name:
            results.append({"file": fname, "ok": False, "error": "Claude não identificou o dispositivo."})
            continue

        # Busca por nome (case-insensitive)
        q = Record.query.filter(db.func.lower(db.func.trim(Record.device)) == device_name.strip().lower())
        if user_company:
            q = q.filter(Record.company == user_company)
        candidates = q.all()

        if not candidates and _dev_norm(device_name):
            # v125: CC13120 x CC-13120
            qn = Record.query.filter(_dev_norm_sql(Record.device) == _dev_norm(device_name))
            if user_company:
                qn = qn.filter(Record.company == user_company)
            candidates = qn.all()

        if not candidates:
            # fallback contains
            q2 = Record.query.filter(db.func.lower(Record.device).contains(device_name.strip().lower()))
            if user_company:
                q2 = q2.filter(Record.company == user_company)
            candidates = q2.all()

        if candidates and photo_lat is not None:
            with_coords = [(r, haversine_m(photo_lat, photo_lon, r.latitude, r.longitude))
                           for r in candidates if r.latitude is not None and r.longitude is not None]
            if with_coords:
                with_coords.sort(key=lambda x: x[1])
                rec, gps_distance_m = with_coords[0][0], round(with_coords[0][1])
            else:
                rec = candidates[0]
        elif candidates:
            rec = candidates[0]

        # GPS fallback — device mais próximo a <50m
        if not rec and photo_lat is not None:
            all_recs = Record.query.filter(Record.latitude.isnot(None), Record.longitude.isnot(None))
            if user_company:
                all_recs = all_recs.filter(Record.company == user_company)
            all_recs = all_recs.all()
            if all_recs:
                with_dist = [(r, haversine_m(photo_lat, photo_lon, r.latitude, r.longitude)) for r in all_recs]
                with_dist.sort(key=lambda x: x[1])
                if with_dist[0][1] <= 50:
                    rec, gps_distance_m = with_dist[0][0], round(with_dist[0][1])

        if not rec:
            results.append({
                "file": fname, "ok": False,
                "error": f"'{device_name}' não encontrado." + (f" GPS: {gps_str}" if gps_str else "")
            })
            continue

        # v206 — mapas por local só pelo botão de foto do próprio mapa (aqui a busca é só por nome)
        if _is_loc_map(rec.company, rec.map):
            results.append({"file": fname, "ok": False,
                            "error": f"'{device_name}' é do mapa {rec.map}: abra o mapa e lance pelo botão 📷 dele."})
            continue

        # Verifica duplicata por hash MD5 da foto
        if _photo_is_duplicate(rec, raw_bytes, photo_file.content_type or "image/jpeg"):
            results.append({
                "file": fname, "ok": False, "duplicate": True,
                "error": f"Foto já lançada anteriormente para '{device_name}'. Ignorado."
            })
            continue

        company    = rec.company
        project_id = rec.project_id
        map_name   = rec.map
        # Garantia: se o lançamento não tiver projeto, usa o projeto do mapa (tabela de preços certa)
        if project_id is None and map_name:
            _mp = CompanyMap.query.filter(CompanyMap.company == company, CompanyMap.name == map_name,
                                          CompanyMap.project_id.isnot(None)).first()
            if _mp:
                project_id = _mp.project_id
                rec.project_id = _mp.project_id

        # 3. Processa conforme tipo
        result = _process_photo_result(
            rec, raw_bytes, fname, photo_file.content_type or "image/jpeg",
            photo_type, parsed, splicer_name, company, project_id, map_name,
        )
        if gps_distance_m is not None:
            result["gps_distance_m"] = gps_distance_m
        results.append(result)

    all_ok = all(r["ok"] for r in results)
    return jsonify({"ok": all_ok, "results": results})


@app.route("/api/records/<int:record_id>/fix-test-levels", methods=["POST"])
@admin_required
def fix_test_levels(record_id):
    """Corrige ou redefine o test_levels de um record.
    Body JSON: {"levels": "-15.21,-15.46,-15.45"}  ou {"levels": ""} para limpar.
    """
    rec = Record.query.get_or_404(record_id)
    data = request.get_json(silent=True) or {}
    new_levels = (data.get("levels") or "").strip()

    # Normaliza: extrai só os valores dBm de qualquer formato antigo
    if new_levels and ("nm" in new_levels or "µW" in new_levels or "|" in new_levels or "\n" in new_levels):
        import re
        dbm_values = re.findall(r"(-\d+\.\d+)\s*dBm", new_levels)
        if not dbm_values:
            dbm_values = re.findall(r"(-\d+\.\d+)", new_levels)
        new_levels = ",".join(dbm_values)

    rec.test_levels = new_levels or None
    rec.test_done = bool(new_levels)
    if rec.test_done and not rec.test_date:
        rec.test_date = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "test_levels": rec.test_levels})


@app.route("/api/records/<int:record_id>/clear-test", methods=["POST"])
@login_required
def clear_record_test(record_id):
    """Admin: apaga todo o teste de um dispositivo (test_levels, test_done, fotos de teste)."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Apenas admin pode apagar testes."}), 403
    rec = Record.query.get_or_404(record_id)
    rec.test_levels = None
    rec.test_done   = False
    rec.test_date   = None
    old_photos = RecordPhoto.query.filter_by(record_id=rec.id, is_test=True).all()
    for p in old_photos:
        db.session.delete(p)
    db.session.commit()
    return jsonify({"ok": True, "record_id": rec.id})


@app.route("/api/records/<int:record_id>/set-test-levels", methods=["POST"])
@login_required
def set_test_levels(record_id):
    """Admin: edita manualmente o test_levels (formato: -15.21,-15.46,-15.45)."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Apenas admin pode editar testes."}), 403
    rec = Record.query.get_or_404(record_id)
    data = request.get_json(silent=True) or {}
    levels = (data.get("levels") or "").strip()
    rec.test_levels = levels or None
    rec.test_done   = bool(levels)
    if rec.test_done and not rec.test_date:
        rec.test_date = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "test_levels": rec.test_levels})


# ─────────────────────────────────────────────────────────────
#  MASTER OWNER — preços reais e invoice exclusivo
# ─────────────────────────────────────────────────────────────

def compute_owner_prices(splices, device_name, company, project_id, map_role="PONTA", ribbon_count=None):
    """Calcula preços reais do owner (usa owner_price quando configurado, senão cai no preço normal)."""
    # Preço por splice (owner)
    tier = _best_tier_for(splices, company, project_id)
    if tier:
        owner_splice_price = float(tier.owner_price_per_splice_usd or tier.price_per_splice_usd or 0)
    else:
        owner_splice_price = 0.0

    # Preço do device (owner)
    dt = DeviceType.query.filter(
        db.func.lower(DeviceType.name) == device_name.strip().lower()
    ).filter(
        db.or_(DeviceType.company == company, DeviceType.company.is_(None))
    ).order_by(DeviceType.company.desc()).first()

    owner_device_price = 0.0
    if dt:
        if map_role == "MEIO" and dt.owner_value_meio_usd is not None:
            owner_device_price = float(dt.owner_value_meio_usd)
        elif map_role == "PONTA" and dt.owner_value_ponta_usd is not None:
            owner_device_price = float(dt.owner_value_ponta_usd)
        elif dt.owner_value_usd is not None:
            owner_device_price = float(dt.owner_value_usd)
        elif map_role == "MEIO" and dt.value_meio_usd is not None:
            owner_device_price = float(dt.value_meio_usd)
        elif map_role == "PONTA" and dt.value_ponta_usd is not None:
            owner_device_price = float(dt.value_ponta_usd)
        else:
            owner_device_price = float(dt.value_usd or 0)

    if ribbon_count:
        owner_total_splices = 0.0
    else:
        owner_total_splices = splices * owner_splice_price

    owner_total = owner_total_splices + owner_device_price
    return owner_splice_price, owner_device_price, owner_total


@app.route("/owner/report")
@login_required
def owner_report():
    """Relatório exclusivo do master owner com preços reais."""
    if not bool(getattr(current_user, "is_master_owner", False)):
        return "Acesso negado.", 403

    company_filter = request.args.get("company") or None
    map_filter     = request.args.get("map") or None
    date_from      = request.args.get("date_from") or None
    date_to        = request.args.get("date_to") or None

    q = Record.query
    if company_filter:
        q = q.filter(Record.company == company_filter)
    if map_filter:
        q = q.filter(Record.map == map_filter)
    if date_from:
        try:
            q = q.filter(Record.created_date >= datetime.strptime(date_from, "%Y-%m-%d"))
        except Exception:
            pass
    if date_to:
        try:
            q = q.filter(Record.created_date <= datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1))
        except Exception:
            pass

    records = q.order_by(Record.created_date.desc()).all()

    rows = []
    total_admin = 0.0
    total_owner = 0.0

    for rec in records:
        if not rec.splices and not rec.price_device_usd:
            continue
        splices = rec.splices or 0
        device_type = (rec.type or "OTE").strip()
        map_role = rec.map_role or "PONTA"

        _, owner_device, owner_total = compute_owner_prices(
            splices, device_type, rec.company, rec.project_id, map_role
        )
        admin_total = float(rec.total_usd or 0)
        margin = owner_total - admin_total

        rows.append({
            "id": rec.id, "date": rec.created_date, "map": rec.map,
            "device": rec.device, "type": device_type,
            "splicer": rec.splicer, "splices": splices,
            "map_role": map_role,
            "admin_total": admin_total,
            "owner_total": owner_total,
            "margin": margin,
        })
        total_admin += admin_total
        total_owner += owner_total

    companies = [r[0] for r in db.session.query(Record.company).distinct().all() if r[0]]
    maps = [r[0] for r in db.session.query(Record.map).distinct().all() if r[0]]

    return render_template("owner_report.html",
        rows=rows, total_admin=total_admin, total_owner=total_owner,
        total_margin=total_owner - total_admin,
        companies=companies, maps=maps,
        company_filter=company_filter, map_filter=map_filter,
        date_from=date_from, date_to=date_to,
    )


@app.route("/owner/set-master", methods=["POST"])
@login_required
def owner_set_master():
    """Promove ou rebaixa um usuário para master_owner (só master_owner pode fazer isso)."""
    if not bool(getattr(current_user, "is_master_owner", False)):
        return jsonify({"ok": False, "error": "Acesso negado."}), 403
    user_id = request.json.get("user_id")
    value   = bool(request.json.get("value", False))
    u = User.query.get_or_404(user_id)
    u.is_master_owner = value
    db.session.commit()
    return jsonify({"ok": True, "username": u.username, "is_master_owner": u.is_master_owner})


@app.route("/api/maps/<int:map_id>/toggle-active", methods=["POST"])
@login_required
def toggle_map_active(map_id):
    """Admin: ativa ou desativa um mapa direto da lista."""
    if not bool(getattr(current_user, "is_admin", False)):
        return jsonify({"ok": False, "error": "Apenas admin."}), 403
    mp = CompanyMap.query.get_or_404(map_id)
    mp.is_active = not bool(getattr(mp, "is_active", True))
    db.session.commit()
    return jsonify({"ok": True, "is_active": mp.is_active, "map_id": mp.id})


# ═══════════════════════════════════════════════════════════
#  CÓDIGOS DE SERVIÇO — cadastro e lançamento
# ═══════════════════════════════════════════════════════════

@app.route("/service-codes")
@login_required
@admin_required
def service_codes():
    """Lista todos os códigos de serviço cadastrados."""
    company  = request.args.get("company") or None
    proj_id  = request.args.get("project_id") or None
    q = ServiceCode.query
    if company:  q = q.filter(ServiceCode.company == company)
    if proj_id:  q = q.filter(ServiceCode.project_id == int(proj_id))
    codes = q.order_by(ServiceCode.code).all()
    projects  = Project.query.order_by(Project.name).all()
    companies = [r[0] for r in db.session.query(ServiceCode.company).distinct().all() if r[0]]
    return render_template("service_codes.html", codes=codes, projects=projects,
                           companies=companies, company=company, proj_id=proj_id)


@app.route("/service-codes/add", methods=["POST"])
@login_required
@admin_required
def service_code_add():
    """Cadastra ou atualiza um código de serviço."""
    code        = (request.form.get("code") or "").strip().upper()
    description = (request.form.get("description") or "").strip()
    company     = (request.form.get("company") or "").strip() or None
    proj_id_raw = request.form.get("project_id") or None
    project_id  = int(proj_id_raw) if proj_id_raw else None
    by_quantity = request.form.get("by_quantity") == "1"
    is_mo       = bool(getattr(current_user, "is_master_owner", False))

    try: unit_price = float(request.form.get("unit_price") or 0)
    except: unit_price = 0.0
    try: owner_price = float(request.form.get("owner_price") or 0) if is_mo else None
    except: owner_price = None

    if not code or not description:
        flash("Código e descrição são obrigatórios.", "danger")
        return redirect(url_for("service_codes"))

    sc = ServiceCode.query.filter_by(code=code, company=company, project_id=project_id).first()
    if sc:
        sc.description = description
        sc.unit_price  = unit_price
        sc.by_quantity = by_quantity
        if is_mo: sc.owner_price = owner_price
    else:
        sc = ServiceCode(code=code, description=description, unit_price=unit_price,
                         owner_price=owner_price if is_mo else None,
                         by_quantity=by_quantity, company=company, project_id=project_id)
        db.session.add(sc)
    db.session.commit()
    flash(f"Código {code} salvo.", "success")
    return redirect(url_for("service_codes"))


@app.route("/service-codes/<int:sc_id>/delete", methods=["POST"])
@login_required
@admin_required
def service_code_delete(sc_id):
    sc = ServiceCode.query.get_or_404(sc_id)
    db.session.delete(sc)
    db.session.commit()
    flash("Código removido.", "success")
    return redirect(url_for("service_codes"))


@app.route("/service-entry", methods=["GET", "POST"])
@login_required
def service_entry():
    """Tela de lançamento de códigos de serviço por dia."""
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Sem permissão.", "danger")
        return redirect(url_for("index"))

    user_company = getattr(current_user, "company_name", None) or None

    if request.method == "POST":
        sc_id      = request.form.get("service_code_id")
        quantity   = float(request.form.get("quantity") or 1)
        notes      = (request.form.get("notes") or "").strip() or None
        map_name   = (request.form.get("map_name") or "").strip() or None
        date_str   = (request.form.get("entry_date") or "").strip()
        company    = (request.form.get("company") or user_company or "").strip() or None
        proj_id_raw = request.form.get("project_id") or None
        project_id = int(proj_id_raw) if proj_id_raw else None

        try: entry_date = datetime.strptime(date_str, "%Y-%m-%d") if date_str else datetime.utcnow()
        except: entry_date = datetime.utcnow()

        sc = ServiceCode.query.get(sc_id) if sc_id else None
        if not sc:
            flash("Selecione um código de serviço.", "danger")
        else:
            unit_price = sc.unit_price
            total = unit_price * quantity if sc.by_quantity else unit_price

            entry = ServiceEntry(
                company=company, project_id=project_id, map_name=map_name,
                splicer=getattr(current_user, "splicer_name", None) or current_user.username,
                entry_date=entry_date,
                service_code_id=sc.id, code=sc.code, description=sc.description,
                quantity=quantity, unit_price=unit_price, total_usd=total, notes=notes,
            )
            db.session.add(entry)
            db.session.commit()
            flash(f"Lançamento {sc.code} salvo — ${total:.2f}", "success")
            return redirect(url_for("service_entry"))

    # GET — lista lançamentos recentes
    q = ServiceEntry.query
    if not is_admin and user_company:
        q = q.filter(ServiceEntry.company == user_company)
    recent = q.order_by(ServiceEntry.entry_date.desc(), ServiceEntry.id.desc()).limit(50).all()

    # Códigos disponíveis para o usuário
    sc_q = ServiceCode.query
    if user_company and not is_admin:
        sc_q = sc_q.filter(db.or_(ServiceCode.company == user_company, ServiceCode.company.is_(None)))
    service_codes_list = sc_q.order_by(ServiceCode.code).all()

    projects  = Project.query.order_by(Project.name).all()
    companies = [r[0] for r in db.session.query(ServiceEntry.company).distinct().all() if r[0]]
    maps      = [r[0] for r in db.session.query(ServiceEntry.map_name).distinct().all() if r[0]]

    return render_template("service_entry.html",
        recent=recent, service_codes=service_codes_list,
        projects=projects, companies=companies, maps=maps,
        user_company=user_company, is_admin=is_admin,
        today=date.today().isoformat(),
    )


@app.route("/service-entry/<int:entry_id>/delete", methods=["POST"])
@login_required
@admin_required
def service_entry_delete(entry_id):
    e = ServiceEntry.query.get_or_404(entry_id)
    db.session.delete(e)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/service-codes-by-project")
@login_required
def api_service_codes_by_project():
    """Retorna códigos filtrados por projeto/empresa para o form de lançamento."""
    company    = request.args.get("company") or None
    project_id = request.args.get("project_id") or None
    q = ServiceCode.query
    if company:    q = q.filter(db.or_(ServiceCode.company == company, ServiceCode.company.is_(None)))
    if project_id: q = q.filter(db.or_(ServiceCode.project_id == int(project_id), ServiceCode.project_id.is_(None)))
    codes = q.order_by(ServiceCode.code).all()
    return jsonify([{
        "id": sc.id, "code": sc.code, "description": sc.description,
        "unit_price": sc.unit_price, "by_quantity": sc.by_quantity,
    } for sc in codes])


# ═══════════════════════════════════════════════════════════
#  SERVIÇOS POR MAPA/PROJETO
# ═══════════════════════════════════════════════════════════

@app.route("/maps/<int:map_id>/services", methods=["GET", "POST"])
@login_required
def map_services(map_id):
    """Tela de serviços vinculada ao mapa — lançamento por projeto."""
    mp = CompanyMap.query.get_or_404(map_id)
    ensure_map_access(mp)

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_mo    = bool(getattr(current_user, "is_master_owner", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    company  = mp.company
    project_id = mp.project_id

    if request.method == "POST":
        action = request.form.get("action") or "entry"

        # ── Admin: adicionar código ao projeto ──
        if action == "add_code" and is_admin:
            code        = (request.form.get("code") or "").strip().upper()
            description = (request.form.get("description") or "").strip()
            by_quantity = request.form.get("by_quantity") == "1"
            try: unit_price  = float(request.form.get("unit_price") or 0)
            except: unit_price = 0.0
            try: owner_price = float(request.form.get("owner_price") or 0) if is_mo else None
            except: owner_price = None

            if code and description:
                sc = ServiceCode.query.filter_by(
                    code=code, company=company, project_id=project_id
                ).first()
                if sc:
                    sc.description = description
                    sc.unit_price  = unit_price
                    sc.by_quantity = by_quantity
                    if is_mo: sc.owner_price = owner_price
                else:
                    sc = ServiceCode(
                        code=code, description=description,
                        unit_price=unit_price,
                        owner_price=owner_price if is_mo else None,
                        by_quantity=by_quantity,
                        company=company, project_id=project_id,
                    )
                    db.session.add(sc)
                db.session.commit()
                flash(f"Código {code} salvo.", "success")
            else:
                flash("Código e descrição obrigatórios.", "danger")
            return redirect(url_for("map_services", map_id=map_id))

        # ── Admin: remover código ──
        if action == "delete_code" and is_admin:
            sc_id = request.form.get("sc_id")
            sc = ServiceCode.query.get(sc_id)
            if sc:
                db.session.delete(sc)
                db.session.commit()
                flash("Código removido.", "success")
            return redirect(url_for("map_services", map_id=map_id))

        # ── Lançamento de serviço ──
        if action == "entry":
            if is_owner and not is_admin:
                flash("Sem permissão para lançar.", "danger")
                return redirect(url_for("map_services", map_id=map_id))

            sc_id    = request.form.get("service_code_id")
            quantity = float(request.form.get("quantity") or 1)
            notes    = (request.form.get("notes") or "").strip() or None
            date_str = (request.form.get("entry_date") or "").strip()

            try: entry_date = datetime.strptime(date_str, "%Y-%m-%d") if date_str else datetime.utcnow()
            except: entry_date = datetime.utcnow()

            sc = ServiceCode.query.get(sc_id) if sc_id else None
            if not sc:
                flash("Selecione um código.", "danger")
            else:
                total = sc.unit_price * quantity if sc.by_quantity else sc.unit_price
                entry = ServiceEntry(
                    company=company, project_id=project_id,
                    map_name=mp.name,
                    splicer=getattr(current_user, "splicer_name", None) or current_user.username,
                    entry_date=entry_date,
                    service_code_id=sc.id, code=sc.code,
                    description=sc.description,
                    quantity=quantity, unit_price=sc.unit_price,
                    total_usd=total, notes=notes,
                )
                db.session.add(entry)
                db.session.commit()
                flash(f"{sc.code} lançado — ${total:.2f}", "success")
            return redirect(url_for("map_services", map_id=map_id))

        # ── Admin: apagar lançamento ──
        if action == "delete_entry" and is_admin:
            entry_id = request.form.get("entry_id")
            e = ServiceEntry.query.get(entry_id)
            if e:
                db.session.delete(e)
                db.session.commit()
            return redirect(url_for("map_services", map_id=map_id))

    # GET
    # Códigos do projeto
    codes = ServiceCode.query.filter_by(
        company=company, project_id=project_id
    ).order_by(ServiceCode.code).all()

    # Lançamentos do projeto neste mapa
    entries = ServiceEntry.query.filter_by(
        company=company, project_id=project_id, map_name=mp.name
    ).order_by(ServiceEntry.entry_date.desc(), ServiceEntry.id.desc()).all()

    total_adm   = sum(e.total_usd for e in entries)
    total_owner = 0.0
    if is_mo:
        for e in entries:
            sc = ServiceCode.query.get(e.service_code_id) if e.service_code_id else None
            op = (sc.owner_price if sc and sc.owner_price else e.unit_price) if sc else e.unit_price
            total_owner += op * e.quantity if (sc and sc.by_quantity) else op

    return render_template("map_services.html",
        mp=mp, codes=codes, entries=entries,
        total_adm=total_adm, total_owner=total_owner,
        is_admin=is_admin, is_mo=is_mo,
        today=date.today().isoformat(),
    )


# ═══════════════════════════════════════════════════════════
#  EXPORT RELATÓRIO SUMMIT/WIRE3 (.xlsx)
# ═══════════════════════════════════════════════════════════

@app.route("/export/service-report")
@login_required
@admin_required
def export_service_report():
    """Preenche o template Summit/Wire3 com os dados do banco e retorna o Excel pronto."""
    import openpyxl
    import io, os
    from datetime import timedelta
    from collections import defaultdict

    project_id_raw = request.args.get("project_id") or None
    date_from_str  = request.args.get("date_from") or None
    date_to_str    = request.args.get("date_to") or None
    map_filter     = request.args.get("map_name") or None

    try:
        dt_from = datetime.strptime(date_from_str, "%Y-%m-%d") if date_from_str else None
        dt_to   = datetime.strptime(date_to_str,   "%Y-%m-%d") if date_to_str else None
    except Exception:
        return "Datas inválidas.", 400
    if not dt_from or not dt_to:
        return "Informe date_from e date_to.", 400
    if dt_to < dt_from:
        return "date_to deve ser >= date_from.", 400

    # Gera lista de dias (max 15 — igual ao template C→Q)
    MAX_DAYS = 15
    days = []
    d = dt_from
    while d <= dt_to and len(days) < MAX_DAYS:
        days.append(d)
        d += timedelta(days=1)

    # Busca lançamentos no período
    entries_q = ServiceEntry.query.filter(
        ServiceEntry.entry_date >= dt_from,
        ServiceEntry.entry_date <= dt_to + timedelta(days=1),
    )
    if project_id_raw:
        entries_q = entries_q.filter(ServiceEntry.project_id == int(project_id_raw))
    if map_filter:
        entries_q = entries_q.filter(ServiceEntry.map_name == map_filter)
    entries = entries_q.all()

    # Agrupa {code: {date_str: qty}}
    data = defaultdict(lambda: defaultdict(float))
    for e in entries:
        if e.entry_date and e.code:
            data[e.code][e.entry_date.strftime("%Y-%m-%d")] += e.quantity

    # Nome do mapa/projeto por dia
    map_by_day = defaultdict(set)
    for e in entries:
        if e.entry_date and e.map_name:
            map_by_day[e.entry_date.strftime("%Y-%m-%d")].add(e.map_name)

    # Projeto
    project_name = map_filter or ""
    if project_id_raw:
        pr = Project.query.get(int(project_id_raw))
        if pr: project_name = pr.name

    # ── Carrega o template original do projeto ──
    # Busca arquivo de template salvo no projeto, senão usa um template padrão em disco
    template_path = os.path.join(
        os.path.dirname(__file__), "static", "templates", "service_report_template.xlsx"
    )

    if os.path.exists(template_path):
        wb = openpyxl.load_workbook(template_path)
    else:
        # Cria workbook mínimo com a estrutura correta
        wb = openpyxl.Workbook()

    ws = wb.active

    # ── Colunas fixas do template ──
    # C=3 até Q=17 (15 colunas de dias), R=18 UNIT, S=19 PRICE, T=20 TOTAL
    DATE_ROW  = 4
    JOB_ROW   = 3
    DATA_START_COL = 3   # coluna C
    DATA_END_COL   = 17  # coluna Q
    UNIT_COL  = 18  # R
    PRICE_COL = 19  # S
    TOTAL_COL = 20  # T

    # ── Limpa datas e quantidades antigas (colunas C→Q, linhas 3 e 4 e todas de dados) ──
    for col in range(DATA_START_COL, DATA_END_COL + 1):
        ws.cell(JOB_ROW, col).value  = None
        ws.cell(DATE_ROW, col).value = None

    # Determina linhas de dados (onde tem código na col A)
    code_rows = {}  # {code: row}
    for row in range(1, 30):
        val = ws.cell(row, 1).value
        if val and str(val).strip():
            code_rows[str(val).strip()] = row

    # Limpa quantidades antigas nas linhas de dados
    for row in code_rows.values():
        for col in range(DATA_START_COL, DATA_END_COL + 1):
            ws.cell(row, col).value = None

    # ── Preenche datas na linha 4 e job name na linha 3 ──
    for i, day in enumerate(days):
        col = DATA_START_COL + i
        if col > DATA_END_COL:
            break

        # Linha 3: nome dos mapas do dia
        ds = day.strftime("%Y-%m-%d")
        maps_today = map_by_day.get(ds, set())
        job_name = " / ".join(sorted(maps_today)) if maps_today else project_name
        ws.cell(JOB_ROW, col).value = job_name

        # Linha 4: data no formato M/D
        c = ws.cell(DATE_ROW, col)
        c.value = day
        c.number_format = "M/D"

    # ── Preenche quantidades por código e dia ──
    for code, day_qtys in data.items():
        if code not in code_rows:
            continue
        row = code_rows[code]
        for i, day in enumerate(days):
            col = DATA_START_COL + i
            if col > DATA_END_COL:
                break
            qty = day_qtys.get(day.strftime("%Y-%m-%d"))
            if qty:
                ws.cell(row, col).value = qty

    # ── Envia o arquivo preenchido ──
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    fname = f"service_report_{date_from_str}_to_{date_to_str}.xlsx"
    from flask import send_file
    return send_file(buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=fname)


@app.route("/export/summit-report")
@login_required
@admin_required
def export_summit_report():
    """Preenche o template Summit/Wire3 com dados dos Records de produção.

    Lê billing_codes_json de cada Record, agrupa por código e por dia,
    e preenche o template Excel exatamente como o contratante espera.
    """
    if _hide_people():
        return "Acesso negado.", 403
    import openpyxl, io, os, json
    from datetime import timedelta
    from collections import defaultdict

    company_filter = request.args.get("company") or None
    map_filter     = request.args.get("map") or None
    start_raw      = request.args.get("start") or None
    end_raw        = request.args.get("end") or None

    if not company_filter:
        flash("Selecione uma empresa no filtro antes de exportar.", "danger")
        return redirect(url_for("index"))

    # Busca Records
    q = Record.query.filter(Record.company == company_filter)
    if map_filter:
        q = q.filter(Record.map == map_filter)

    dt_from = dt_to = None
    if start_raw:
        try:
            dt_from = datetime.fromisoformat(start_raw)
            q = q.filter(Record.created_date >= dt_from)
        except ValueError:
            pass
    if end_raw:
        try:
            dt_to = datetime.fromisoformat(end_raw)
            q = q.filter(Record.created_date <= dt_to + timedelta(days=1))
        except ValueError:
            pass

    records = q.order_by(Record.created_date.asc().nullslast()).all()

    # Agrupa {code: {date_str: qty}}
    # Para SHS02 (single splice), qty = número de splices
    # Para outros, qty = 1 por device (ou valor específico se houver)
    data = defaultdict(lambda: defaultdict(float))
    map_names_by_day = defaultdict(set)

    for rec in records:
        if not rec.created_date:
            continue
        day_str = rec.created_date.strftime("%Y-%m-%d")
        map_names_by_day[day_str].add(rec.map or "")

        # Lê os billing codes do record
        codes = []
        if rec.billing_codes_json:
            try:
                codes = json.loads(rec.billing_codes_json)
            except Exception:
                pass

        for code in codes:
            code = str(code).strip()
            if not code:
                continue
            # SHS02 = single splice → qty = número de splices
            if code == "SHS02":
                data[code][day_str] += float(rec.splices or 0)
            else:
                # Outros códigos = 1 por device lançado
                data[code][day_str] += 1.0

    # Gera lista de dias no período
    if dt_from and dt_to:
        days = []
        d = dt_from.date()
        end_d = dt_to.date()
        while d <= end_d and len(days) < 15:
            days.append(d)
            d += timedelta(days=1)
    else:
        # Infere dos dados
        all_dates = sorted(set(
            ds for code_data in data.values() for ds in code_data.keys()
        ))
        from datetime import date as date_cls
        days = [date_cls.fromisoformat(ds) for ds in all_dates[:15]]

    # Carrega template
    template_path = os.path.join(
        os.path.dirname(__file__), "static", "templates", "service_report_template.xlsx"
    )
    if not os.path.exists(template_path):
        return "Template não encontrado. Faça upload do arquivo Summit/Wire3 no servidor.", 404

    wb = openpyxl.load_workbook(template_path)
    ws = wb.active

    # Estrutura do template:
    DATE_ROW = 4; JOB_ROW = 3
    C_COL = 3; Q_COL = 17  # colunas C→Q (15 dias)

    # Limpa colunas C→Q linhas 3, 4 e dados
    code_rows = {}
    for row in range(1, 30):
        val = ws.cell(row, 1).value
        if val and str(val).strip():
            code_rows[str(val).strip()] = row

    for col in range(C_COL, Q_COL + 1):
        ws.cell(JOB_ROW, col).value  = None
        ws.cell(DATE_ROW, col).value = None
    for row in code_rows.values():
        for col in range(C_COL, Q_COL + 1):
            ws.cell(row, col).value = None

    # Preenche linha 3 (mapa) e linha 4 (data)
    project_label = map_filter or company_filter or ""
    for i, day in enumerate(days):
        col = C_COL + i
        if col > Q_COL:
            break
        ds = day.strftime("%Y-%m-%d")
        maps_today = map_names_by_day.get(ds, set())
        job_name = " / ".join(sorted(m for m in maps_today if m)) or project_label
        ws.cell(JOB_ROW, col).value = job_name

        from datetime import datetime as dt_cls
        c = ws.cell(DATE_ROW, col)
        c.value = dt_cls(day.year, day.month, day.day)
        c.number_format = "M/D"

    # Preenche quantidades
    for code, day_qtys in data.items():
        if code not in code_rows:
            continue
        row = code_rows[code]
        for i, day in enumerate(days):
            col = C_COL + i
            if col > Q_COL:
                break
            qty = day_qtys.get(day.strftime("%Y-%m-%d"))
            if qty:
                ws.cell(row, col).value = qty

    # Envia
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    date_label = f"{start_raw or 'all'}_to_{end_raw or 'all'}"
    fname = f"summit_report_{company_filter}_{date_label}.xlsx".replace(" ", "_")
    from flask import send_file
    return send_file(buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=fname)


# ═══════════════════════════════════════════════════════════
#  RELATÓRIO DE PRODUÇÃO — Claude lê Gmail e monta o texto
# ═══════════════════════════════════════════════════════════

@app.route("/export/production-report")
@login_required
@admin_required
def export_production_report():
    """Gera o relatório de produção no formato enviado ao contratante.

    O Claude (via API Anthropic) recebe:
    - Os Records do SPLICER filtrados por empresa/datas
    - Os emails do Gmail do contratante (via Google API) com os splices
    - Monta o relatório: SPLICE em vermelho (HTML) + devices embaixo

    Parâmetros GET:
      company, start, end, map (mesmos do filtro de produção)
    """
    company_filter = request.args.get("company") or None
    start_raw      = request.args.get("start") or None
    end_raw        = request.args.get("end") or None
    map_filter     = request.args.get("map") or None
    gmail_token    = request.args.get("gmail_token") or None  # OAuth token do frontend

    if not company_filter:
        return jsonify({"ok": False, "error": "Selecione uma empresa no filtro."}), 400

    # Busca Records do SPLICER
    q = Record.query.filter(Record.company == company_filter)
    if map_filter:
        q = q.filter(Record.map == map_filter)

    dt_from = dt_to = None
    if start_raw:
        try:
            dt_from = datetime.fromisoformat(start_raw)
            q = q.filter(Record.created_date >= dt_from)
        except ValueError:
            pass
    if end_raw:
        try:
            from datetime import timedelta as _timedelta
            dt_to = datetime.fromisoformat(end_raw)
            q = q.filter(Record.created_date <= dt_to + _timedelta(days=1))
        except ValueError:
            pass

    records = q.order_by(Record.created_date.asc().nullslast()).all()

    if not records:
        return jsonify({"ok": False, "error": "Nenhum registro encontrado."}), 404

    # Monta lista de devices do SPLICER agrupados por tipo
    device_list = []
    for rec in records:
        if rec.device:
            entry = {
                "device": rec.device,
                "type": rec.type or "OTE",
                "date": rec.created_date.strftime("%Y-%m-%d") if rec.created_date else None,
                "map": rec.map or "",
            }
            device_list.append(entry)

    # Datas do período
    date_from_str = dt_from.strftime("%m/%d/%Y") if dt_from else start_raw or "?"
    date_to_str   = dt_to.strftime("%m/%d/%Y") if dt_to else end_raw or "?"

    # Chama Claude para gerar o relatório usando os dados do SPLICER
    # O Claude vai receber os devices e montar o relatório
    # inferindo quais splices correspondem a quais devices
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return jsonify({"ok": False, "error": "ANTHROPIC_API_KEY não configurada."}), 500

    # Formata os devices para o prompt
    devices_text = "\n".join([
        f"- {d['device']} ({d['type']}) | Mapa: {d['map']} | Data: {d['date'] or 'N/A'}"
        for d in device_list
    ])

    # Se tiver token Gmail, busca os emails via Claude
    gmail_context = ""
    if gmail_token:
        try:
            # Busca emails do Gmail via requests
            query = f"from:rtfiberllc@gmail.com after:{dt_from.strftime('%Y/%m/%d') if dt_from else '2026/01/01'}"
            if dt_to:
                query += f" before:{dt_to.strftime('%Y/%m/%d')}"

            gmail_resp = requests.get(
                "https://gmail.googleapis.com/gmail/v1/users/me/threads",
                headers={"Authorization": f"Bearer {gmail_token}"},
                params={"q": query, "maxResults": 50},
                timeout=15,
            )
            if gmail_resp.status_code == 200:
                threads = gmail_resp.json().get("threads", [])
                # Para cada thread, pega o subject (que é o nome do splice)
                splice_emails = []
                for t in threads[:30]:
                    thread_resp = requests.get(
                        f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{t['id']}",
                        headers={"Authorization": f"Bearer {gmail_token}"},
                        params={"format": "metadata", "metadataHeaders": ["Subject"]},
                        timeout=10,
                    )
                    if thread_resp.status_code == 200:
                        msgs = thread_resp.json().get("messages", [])
                        if msgs:
                            headers = msgs[0].get("payload", {}).get("headers", [])
                            subject = next((h["value"] for h in headers if h["name"] == "Subject"), "")
                            # Extrai nome dos anexos xlsx (= nome dos devices)
                            parts = msgs[0].get("payload", {}).get("parts", [])
                            attachments = [
                                p.get("filename", "").replace(".xlsx", "")
                                for p in parts
                                if p.get("filename", "").endswith(".xlsx")
                            ]
                            if subject and any(x in subject.upper() for x in ["SPLICE", "MDC", "DLS", "DTE", "PBC", "OCE"]):
                                splice_emails.append({
                                    "splice": subject.strip(),
                                    "devices": attachments,
                                })

                if splice_emails:
                    gmail_context = "\n\nMAPEAMENTO DE SPLICES (do Gmail do contratante):\n"
                    for se in splice_emails:
                        gmail_context += f"\n{se['splice']}:\n"
                        for dev in se["devices"]:
                            gmail_context += f"  - {dev}\n"
        except Exception as e:
            print(f"[PRODUCTION-REPORT] Erro Gmail: {e}", flush=True)
            gmail_context = ""

    prompt = f"""Você é um sistema de geração de relatório de produção de fibra óptica.

Com base nos dispositivos abaixo do SPLICER (empresa: {company_filter}, período: {date_from_str} a {date_to_str}):

{devices_text}
{gmail_context}

Gere o relatório de produção no seguinte formato EXATO:

- Cada SPLICE em linha separada, em MAIÚSCULAS
- Abaixo de cada splice, os devices correspondentes (indentados com espaço)
- Devices com tipo CAN/450D marcados como "(450 D)"
- Devices OTE simples sem marcação extra
- Use apenas o nome dos splices que estão nos emails (se disponível) ou infira pelo padrão do nome dos devices
- O padrão é: devices com mesmo prefixo (ex: MDC-14_08, MDC-14_10) pertencem ao mesmo splice MDC-14-SPLICE-X

Retorne APENAS o texto do relatório, sem explicações, sem markdown.

Exemplo do formato esperado:
DLS-02-SPLICE-005

DLS-02-23
 DLS-02-24

MDC-02-SPLICE-013

MDC-02-01 (450 D)
 MDC-02-02 (450 D)
"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 4000,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=60,
        )

        if resp.status_code != 200:
            return jsonify({"ok": False, "error": f"Erro Claude: HTTP {resp.status_code}"}), 500

        report_text = ""
        for block in resp.json().get("content", []):
            if block.get("type") == "text":
                report_text = block.get("text", "").strip()
                break

        if not report_text:
            return jsonify({"ok": False, "error": "Claude não gerou o relatório."}), 500

        return jsonify({
            "ok": True,
            "report": report_text,
            "subject": f"PRODUCAO {date_from_str} A {date_to_str}",
            "period": f"{date_from_str} a {date_to_str}",
            "company": company_filter,
        })

    except Exception as e:
        return jsonify({"ok": False, "error": f"Erro: {str(e)}"}), 500


@app.route("/gmail/messages")
@login_required
@admin_required
def gmail_messages():
    """Busca emails do Gmail via token OAuth passado como query param.
    Retorna JSON com lista de splices e devices dos emails do contratante.
    """
    token      = request.args.get("token") or ""
    date_from  = request.args.get("date_from") or ""
    date_to    = request.args.get("date_to") or ""

    if not token:
        return jsonify({"ok": False, "error": "Token Gmail não fornecido."}), 400

    try:
        # Monta query Gmail
        query = "from:rtfiberllc@gmail.com"
        if date_from:
            query += f" after:{date_from.replace('-', '/')}"
        if date_to:
            query += f" before:{date_to.replace('-', '/')}"

        # Busca threads
        threads_resp = requests.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/threads",
            headers={"Authorization": f"Bearer {token}"},
            params={"q": query, "maxResults": 50},
            timeout=15,
        )
        if threads_resp.status_code != 200:
            return jsonify({"ok": False, "error": f"Erro Gmail: {threads_resp.status_code}"}), 400

        threads = threads_resp.json().get("threads", [])
        splices = []

        for t in threads[:40]:
            try:
                t_resp = requests.get(
                    f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{t['id']}",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"format": "metadata", "metadataHeaders": ["Subject"]},
                    timeout=10,
                )
                if t_resp.status_code != 200:
                    continue
                msgs = t_resp.json().get("messages", [])
                if not msgs:
                    continue
                headers = msgs[0].get("payload", {}).get("headers", [])
                subject = next((h["value"] for h in headers if h["name"] == "Subject"), "")

                # Só pega emails que parecem ser de splice
                subject_upper = subject.upper()
                is_splice = any(x in subject_upper for x in ["SPLICE", "MDC-", "DLS-", "DTE-", "PBC-", "OCE-", "MBN-"])
                if not is_splice:
                    continue

                # Pega nome dos anexos xlsx (= devices)
                parts = msgs[0].get("payload", {}).get("parts", [])
                devices = [
                    p.get("filename", "").replace(".xlsx", "").replace(".XLSX", "").strip()
                    for p in parts
                    if p.get("filename", "").lower().endswith(".xlsx")
                ]
                # Remove vazio e imagens
                devices = [d for d in devices if d and not d.lower().startswith("image")]

                splices.append({
                    "splice": subject.strip(),
                    "devices": devices,
                })
            except Exception:
                continue

        return jsonify({"ok": True, "splices": splices, "count": len(splices)})

    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/export/production-report-v2", methods=["POST"])
@login_required
@admin_required
def export_production_report_v2():
    """Gera relatório de produção recebendo mapeamento splice→devices via POST JSON.
    
    Body JSON:
    {
      "company": "RT FIBER",
      "date_from": "08/03/2026",
      "date_to": "08/09/2026",
      "splice_map": [
        {"splice": "PBC-01-SPLICE010", "devices": ["PBC-01_42", "PBC-01_43"]},
        ...
      ],
      "records": [
        {"device": "MDC-14_42", "type": "OTE", "map": "WIRED 3 LUIZ"},
        ...
      ]
    }
    """
    data = request.get_json(silent=True) or {}
    company    = data.get("company", "")
    date_from  = data.get("date_from", "")
    date_to    = data.get("date_to", "")
    splice_map = data.get("splice_map", [])
    records    = data.get("records", [])

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return jsonify({"ok": False, "error": "ANTHROPIC_API_KEY não configurada."}), 500

    # Monta contexto dos splices para o Claude
    splice_context = ""
    if splice_map:
        splice_context = "\n\nMAPEAMENTO EXATO DOS SPLICES (do Gmail do contratante):\n"
        for sm in splice_map:
            splice_context += f"\n{sm['splice']}:\n"
            for dev in sm.get("devices", []):
                splice_context += f"  - {dev}\n"

    # Monta lista de devices do SPLICER
    devices_text = ""
    if records:
        devices_text = "\n".join([
            f"- {r.get('device','')} ({r.get('type','OTE')}) | Mapa: {r.get('map','')}"
            for r in records
        ])

    prompt = f"""Gere o relatório de produção no formato EXATO abaixo.

DADOS DO SPLICER (empresa: {company}, período: {date_from} a {date_to}):
{devices_text}
{splice_context}

FORMATO EXATO DO RELATÓRIO:
- Cada SPLICE em linha separada (ex: PBC-01-SPLICE010)
- Linha em branco após o nome do splice
- Devices abaixo, um por linha com espaço na frente
- Devices CAN/450D marcados como "(450 D)"
- Linha em branco entre grupos

Use EXATAMENTE os nomes dos splices do mapeamento do Gmail.
Se um device não aparecer no mapeamento, coloque no splice mais provável pelo prefixo.

Retorne APENAS o texto, sem explicações."""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            json={"model": "claude-sonnet-4-6", "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]},
            timeout=60,
        )
        if resp.status_code != 200:
            return jsonify({"ok": False, "error": f"Erro Claude: {resp.status_code}"}), 500

        report_text = ""
        for block in resp.json().get("content", []):
            if block.get("type") == "text":
                report_text = block.get("text", "").strip()
                break

        return jsonify({
            "ok": True,
            "report": report_text,
            "subject": f"PRODUCAO {date_from} A {date_to}",
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# =====================================================================
# v122 — MONTADOR (montagem de caixas, pago por caixa montada)
# =====================================================================
from datetime import timedelta as _m_timedelta


def _is_montador_only(user=None) -> bool:
    u = user or current_user
    try:
        return bool(getattr(u, "is_authenticated", False)) and bool(getattr(u, "is_montador", False)) \
            and not bool(getattr(u, "is_admin", False))
    except Exception:
        return False


# Telas que o Montador pode abrir. Qualquer outra rota é bloqueada.
_MONTADOR_ALLOWED_ENDPOINTS = {
    "montador_home", "logout", "login", "static", "escolher_visual",
    "pwa_service_worker", "pwa_manifest", "pwa_apple_icon", "pwa_favicon",
}


@app.before_request
def _montador_access_guard():
    try:
        if not _is_montador_only():
            return None
    except Exception:
        return None
    ep = request.endpoint or ""
    if ep in _MONTADOR_ALLOWED_ENDPOINTS:
        return None
    if request.method == "GET" and not request.path.startswith("/api/"):
        return redirect(url_for("montador_home"))
    abort(403)


def _parse_date(raw, default=None):
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except Exception:
        return default


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _montagem_query(user_id=None, start=None, end=None, project_id=None, company=None):
    q = MontagemEntry.query
    if user_id:
        q = q.filter(MontagemEntry.user_id == int(user_id))
    if start:
        q = q.filter(MontagemEntry.work_date >= start)
    if end:
        q = q.filter(MontagemEntry.work_date <= end)
    if project_id:
        q = q.filter(MontagemEntry.project_id == int(project_id))
    elif company:
        q = q.filter(MontagemEntry.company == company)
    return q


def _montagem_projects():
    """Projetos que têm valor por caixa definido (> 0)."""
    return (Project.query
            .filter(Project.montador_box_price_usd.isnot(None))
            .filter(Project.montador_box_price_usd > 0)
            .order_by(Project.company, Project.name).all())


def _montadores(active_only=False):
    q = User.query.filter(User.is_montador == True)
    if active_only:
        q = q.filter(or_(User.is_active.is_(None), User.is_active == True))
    return q.order_by(User.splicer_name, User.username).all()


def _montador_display(u) -> str:
    return (getattr(u, "splicer_name", None) or getattr(u, "username", None) or "?").strip()


def _create_montagem_entry(user, form):
    """Valida o formulário e grava um lançamento. Retorna (entry, erro)."""
    work_date = _parse_date(form.get("work_date"))
    if not work_date:
        return None, "Informe a data."
    if work_date > date.today() + _m_timedelta(days=1):
        return None, "A data não pode ser no futuro."
    pid_raw = (form.get("project_id") or "").strip()
    if not pid_raw.isdigit():
        return None, "Escolha o projeto."
    project = Project.query.get(int(pid_raw))
    price = float(getattr(project, "montador_box_price_usd", None) or 0) if project else 0.0
    if not project or price <= 0:
        return None, "Esse projeto não tem valor por caixa definido. Fale com o administrador."
    qty_raw = (form.get("quantity") or "").strip()
    try:
        qty = int(qty_raw)
    except Exception:
        return None, "Digite a quantidade de caixas (número inteiro)."
    if qty < 1 or qty > 10000:
        return None, "Quantidade de caixas inválida."
    notes = (form.get("notes") or "").strip()[:1000] or None
    e = MontagemEntry(
        user_id=user.id,
        montador_name=_montador_display(user),
        project_id=project.id,
        project_name=project.name,
        company=project.company,
        work_date=work_date,
        quantity=qty,
        unit_price_usd=price,                 # valor congelado no momento do lançamento
        total_usd=round(qty * price, 2),
        notes=notes,
        created_at=datetime.utcnow(),
    )
    db.session.add(e)
    db.session.commit()
    return e, None


def _montagem_summary(entries):
    return {
        "count": len(entries),
        "boxes": sum(int(e.quantity or 0) for e in entries),
        "amount": round(sum(float(e.total_usd or 0) for e in entries), 2),
    }


# ---------------- Tela do Montador (celular) ----------------
@app.route("/montagem", methods=["GET", "POST"])
@login_required
def montador_home():
    is_admin = bool(getattr(current_user, "is_admin", False))
    if not getattr(current_user, "is_montador", False):
        return redirect(url_for("montagem_admin") if is_admin else url_for("index"))

    if request.method == "POST":
        e, err = _create_montagem_entry(current_user, request.form)
        if err:
            flash(err, "danger")
        else:
            flash(f"Lançamento salvo: {e.quantity} caixa(s) em {e.work_date.strftime('%d/%m/%Y')} — $ {e.total_usd:.2f}", "success")
            session["montagem_last_project"] = e.project_id
        return redirect(url_for("montador_home"))

    today = date.today()
    # v137: o que ainda NÃO entrou em payroll aparece sempre (mesmo de meses anteriores)
    all_mine = MontagemEntry.query.filter_by(user_id=current_user.id).all()
    paid_map = _montagem_payroll_map(current_user.id, all_mine)
    unpaid = [e for e in all_mine if e.id not in paid_map]
    oldest_unpaid = min((e.work_date for e in unpaid), default=None)
    default_start = _month_start(today)
    if oldest_unpaid and oldest_unpaid < default_start:
        default_start = oldest_unpaid
    start = _parse_date(request.args.get("start"), default_start)
    end = _parse_date(request.args.get("end"), None)  # vazio = até hoje
    pf_raw = (request.args.get("project") or "").strip()
    project_filter = int(pf_raw) if pf_raw.isdigit() else None
    status_filter = (request.args.get("status") or "").strip()   # '' | pend | pago

    entries = (_montagem_query(current_user.id, start, end, project_filter)
               .order_by(MontagemEntry.work_date.desc(), MontagemEntry.id.desc()).all())
    if status_filter == "pend":
        entries = [e for e in entries if e.id not in paid_map]
    elif status_filter == "pago":
        entries = [e for e in entries if e.id in paid_map]
    # Projetos para o filtro: os que têm preço + os que já aparecem no histórico dele
    hist_projects = {}
    for e in MontagemEntry.query.filter_by(user_id=current_user.id).all():
        if e.project_id:
            hist_projects[e.project_id] = e.project_name or f"Projeto {e.project_id}"
    projects = _montagem_projects()
    for pr in projects:
        hist_projects.setdefault(pr.id, pr.name)

    return render_template(
        "montador_home.html",
        projects=projects,
        filter_projects=sorted(hist_projects.items(), key=lambda kv: (kv[1] or "").lower()),
        entries=entries,
        summary=_montagem_summary(entries),
        start=start, end=end, project_filter=project_filter,
        last_project=session.get("montagem_last_project"),
        today_iso=today.isoformat(),
        mont_lists=_montagem_lists_for(current_user),
        paid_map=paid_map, status_filter=status_filter,
        unpaid_summary=_montagem_summary(unpaid),
    )


def _montagem_payroll_map(user_id, entries):
    """{entry_id: Payroll} para lançamentos que já entraram numa folha (não cancelada) do montador.
    Mesma regra usada para montar a folha: período + projeto/empresa (quando a folha tiver)."""
    out = {}
    try:
        pays = Payroll.query.filter(Payroll.user_id == int(user_id)).all()
    except Exception:
        return out
    pays = [p for p in pays if (p.status or "") != "cancelled"]
    for e in entries:
        for p in pays:
            if not (p.start_date <= e.work_date <= p.end_date):
                continue
            if p.project_id and e.project_id != p.project_id:
                continue
            if p.company and (e.company or "") != p.company:
                continue
            out[e.id] = p
            break
    return out


# ---------------- Tela do Admin ----------------
def _admin_montagem_filters():
    today = date.today()
    start = _parse_date(request.args.get("start"), _month_start(today))
    end = _parse_date(request.args.get("end"), None)  # vazio = até hoje
    uf = (request.args.get("user_id") or "").strip()
    pf = (request.args.get("project") or "").strip()
    return start, end, (int(uf) if uf.isdigit() else None), (int(pf) if pf.isdigit() else None)


@app.route("/admin/montagem", methods=["GET", "POST"])
@admin_required
def montagem_admin():
    if request.method == "POST":
        # Admin lança em nome de um montador
        uid = (request.form.get("user_id") or "").strip()
        u = User.query.get(int(uid)) if uid.isdigit() else None
        if not u or not getattr(u, "is_montador", False):
            flash("Escolha o montador.", "danger")
        else:
            e, err = _create_montagem_entry(u, request.form)
            if err:
                flash(err, "danger")
            else:
                flash(f"Lançamento salvo para {e.montador_name}: {e.quantity} caixa(s) — $ {e.total_usd:.2f}", "success")
        return redirect(url_for("montagem_admin", **request.args))

    start, end, user_filter, project_filter = _admin_montagem_filters()
    entries = (_montagem_query(user_filter, start, end, project_filter)
               .order_by(MontagemEntry.work_date.desc(), MontagemEntry.id.desc()).all())

    # Resumo por montador e por projeto
    by_user, by_project = {}, {}
    for e in entries:
        k = (e.user_id, e.montador_name or "?")
        d = by_user.setdefault(k, {"name": e.montador_name or "?", "user_id": e.user_id, "boxes": 0, "amount": 0.0, "count": 0})
        d["boxes"] += int(e.quantity or 0); d["amount"] += float(e.total_usd or 0); d["count"] += 1
        pk = e.project_id or 0
        pdd = by_project.setdefault(pk, {"name": e.project_name or "—", "company": e.company or "", "boxes": 0, "amount": 0.0})
        pdd["boxes"] += int(e.quantity or 0); pdd["amount"] += float(e.total_usd or 0)

    montadores = _montadores()
    names = {u.id: _montador_display(u) for u in montadores}
    all_projects = Project.query.order_by(Project.company, Project.name).all()
    return render_template(
        "montagem_admin.html",
        entries=entries,
        summary=_montagem_summary(entries),
        by_user=sorted(by_user.values(), key=lambda d: d["name"].lower()),
        by_project=sorted(by_project.values(), key=lambda d: d["name"].lower()),
        montadores=montadores, montador_names=names,
        projects=all_projects, price_projects=_montagem_projects(),
        start=start, end=end, user_filter=user_filter, project_filter=project_filter,
        today_iso=date.today().isoformat(),
        mont_lists=_montagem_lists_for(None, limit=40),
        mat_requests=_material_requests_recent(30),
        missing_rows=_missing_splitter_rows(),
    )


@app.route("/admin/montagem/precos", methods=["POST"])
@admin_required
def montagem_prices_save():
    """Salva o valor por caixa de cada projeto. Não altera lançamentos já feitos."""
    changed = 0
    for pr in Project.query.all():
        key = f"price_{pr.id}"
        if key not in request.form:
            continue
        raw = (request.form.get(key) or "").strip().replace(",", ".").replace("$", "")
        if raw == "":
            new_val = None
        else:
            try:
                new_val = round(float(raw), 4)
            except Exception:
                flash(f"Valor inválido no projeto {pr.name}: {raw}", "danger")
                continue
            if new_val < 0:
                flash(f"Valor negativo no projeto {pr.name} ignorado.", "danger")
                continue
        old_val = pr.montador_box_price_usd
        if (old_val or None) != (new_val or None):
            pr.montador_box_price_usd = new_val
            changed += 1
    db.session.commit()
    flash(f"Valores por caixa salvos ({changed} projeto(s) alterado(s)). Lançamentos antigos mantêm o valor da época.", "success")
    return redirect(url_for("montagem_admin", **request.args) + "#precos")


@app.route("/admin/montagem/<int:eid>/edit", methods=["GET", "POST"])
@admin_required
def montagem_edit(eid: int):
    e = MontagemEntry.query.get_or_404(eid)
    back = _safe_next(request.args.get("next")) or url_for("montagem_admin")
    if request.method == "POST":
        wd = _parse_date(request.form.get("work_date"))
        try:
            qty = int((request.form.get("quantity") or "").strip())
        except Exception:
            qty = None
        try:
            unit = float((request.form.get("unit_price_usd") or "").strip().replace(",", "."))
        except Exception:
            unit = None
        if not wd or qty is None or qty < 0 or qty > 10000 or unit is None or unit < 0:
            flash("Confira data, quantidade e valor por caixa.", "danger")
            return redirect(request.url)
        pid_raw = (request.form.get("project_id") or "").strip()
        if pid_raw.isdigit() and int(pid_raw) != (e.project_id or 0):
            pr = Project.query.get(int(pid_raw))
            if pr:
                e.project_id, e.project_name, e.company = pr.id, pr.name, pr.company
        e.work_date = wd
        e.quantity = qty
        e.unit_price_usd = unit
        e.total_usd = round(qty * unit, 2)
        e.notes = (request.form.get("notes") or "").strip()[:1000] or None
        e.updated_at = datetime.utcnow()
        e.updated_by = current_user.id
        db.session.commit()
        flash("Lançamento atualizado.", "success")
        return redirect(back)
    projects = Project.query.order_by(Project.company, Project.name).all()
    return render_template("montagem_edit.html", e=e, projects=projects, back=back)


@app.route("/admin/montagem/<int:eid>/delete", methods=["POST"])
@admin_required
def montagem_delete(eid: int):
    e = MontagemEntry.query.get_or_404(eid)
    info = f"{e.montador_name} · {e.work_date.strftime('%d/%m/%Y')} · {e.quantity} caixa(s)"
    db.session.delete(e)
    db.session.commit()
    flash(f"Lançamento excluído: {info}", "success")
    back = _safe_next(request.args.get("next")) or url_for("montagem_admin")
    return redirect(back)


# ---------------- PDF (relatório e folha de pagamento do montador) ----------------
def _build_montagem_pdf(title_right, montador_name, period_str, project_str, entries,
                        extra_cards=None, notes=None, footer_ref=""):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from xml.sax.saxutils import escape as _esc

    syscfg = SystemConfig.query.first()
    C_DARK = rl_colors.HexColor("#0f0f1a"); C_PURPLE = rl_colors.HexColor("#7c3aed")
    C_GREY = rl_colors.HexColor("#6b7280"); C_LIGHT = rl_colors.HexColor("#f8f8fc")
    C_WHITE = rl_colors.white; C_GREEN = rl_colors.HexColor("#059669")
    C_ROW_ALT = rl_colors.HexColor("#f3f4f6"); C_BORDER = rl_colors.HexColor("#e5e7eb")
    BASE = getSampleStyleSheet()["Normal"]

    def PS(name, **kw):
        d = dict(fontName="Helvetica", fontSize=10, textColor=C_DARK, leading=14, parent=BASE)
        d.update(kw)
        return ParagraphStyle(name, **d)

    S_TH = PS("mth", fontName="Helvetica-Bold", fontSize=8, textColor=C_WHITE, leading=10, alignment=TA_CENTER)
    S_TD = PS("mtd", fontSize=8, leading=10)
    S_TDR = PS("mtdr", fontSize=8, leading=10, alignment=TA_RIGHT)
    S_TDC = PS("mtdc", fontSize=8, leading=10, alignment=TA_CENTER)
    S_TL = PS("mtl", fontName="Helvetica-Bold", fontSize=9, textColor=C_WHITE, leading=12)
    S_TR = PS("mtr", fontName="Helvetica-Bold", fontSize=9, textColor=C_WHITE, leading=12, alignment=TA_RIGHT)
    S_NOTE = PS("mnt", fontSize=8, textColor=C_GREY, leading=11)
    S_LBL = PS("mlb", fontName="Helvetica-Bold", fontSize=8, textColor=C_GREY, leading=11, spaceAfter=1)
    S_VAL = PS("mvl", fontSize=11, leading=15)
    S_VLB = PS("mvb", fontName="Helvetica-Bold", fontSize=13, leading=18)

    company_name = (syscfg.my_company_name if syscfg else None) or "SPLICER"
    sub_parts = [x for x in [(syscfg.my_company_address if syscfg else None),
                             (syscfg.my_company_email if syscfg else None),
                             (syscfg.my_company_phone if syscfg else None)] if x]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm,
                            topMargin=20*mm, bottomMargin=20*mm, title=f"{title_right} — {montador_name}")
    W = A4[0] - 40*mm
    story = []
    hdr = Table([[Paragraph(_esc(company_name), PS("mcn", fontName="Helvetica-Bold", fontSize=16, leading=20)),
                  Paragraph(_esc(title_right), PS("mpid", fontName="Helvetica-Bold", fontSize=18, textColor=C_PURPLE, leading=22, alignment=TA_RIGHT))]],
                colWidths=[W*0.5, W*0.5])
    hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(hdr)
    if sub_parts:
        story.append(Paragraph(_esc(" · ".join(sub_parts)), PS("mad", fontSize=9, textColor=C_GREY, leading=13)))
    story += [Spacer(1, 4*mm), HRFlowable(width="100%", thickness=2, color=C_PURPLE, spaceAfter=5*mm)]

    cw = W/3
    def cell(lbl, val, vs=None):
        return Table([[Paragraph(lbl, S_LBL)], [Paragraph(_esc(str(val)), vs or S_VAL)]], colWidths=[cw-4*mm])
    def cards(row):
        t = Table([row], colWidths=[cw]*3)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), C_LIGHT),
                               ("LEFTPADDING", (0, 0), (-1, -1), 5*mm), ("TOPPADDING", (0, 0), (-1, -1), 3*mm),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 3*mm), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LINEAFTER", (0, 0), (1, 0), 0.5, C_BORDER), ("BOX", (0, 0), (-1, -1), 0.5, C_BORDER)]))
        return t
    story.append(cards([cell("MONTADOR", montador_name, S_VLB), cell("PERÍODO", period_str), cell("PROJETO / EMPRESA", project_str)]))
    if extra_cards:
        story += [Spacer(1, 2*mm), cards([cell(a, b) for a, b in extra_cards[:3]])]
    story.append(Spacer(1, 6*mm))

    total_boxes = sum(int(e.quantity or 0) for e in entries)
    total_amount = sum(float(e.total_usd or 0) for e in entries)
    tw = W/3
    tot = Table([
        [Paragraph(str(len(entries)), PS("mv1", fontName="Helvetica-Bold", fontSize=26, textColor=C_PURPLE, leading=30, alignment=TA_CENTER)),
         Paragraph(str(total_boxes), PS("mv2", fontName="Helvetica-Bold", fontSize=26, textColor=C_PURPLE, leading=30, alignment=TA_CENTER)),
         Paragraph(f"$ {total_amount:,.2f}", PS("mv3", fontName="Helvetica-Bold", fontSize=20, textColor=C_GREEN, leading=24, alignment=TA_CENTER))],
        [Paragraph("LANÇAMENTOS", PS("ml1", fontSize=8, textColor=rl_colors.HexColor("#9ca3af"), leading=10, alignment=TA_CENTER)),
         Paragraph("CAIXAS MONTADAS", PS("ml2", fontSize=8, textColor=rl_colors.HexColor("#9ca3af"), leading=10, alignment=TA_CENTER)),
         Paragraph("VALOR TOTAL USD", PS("ml3", fontSize=8, textColor=rl_colors.HexColor("#9ca3af"), leading=10, alignment=TA_CENTER))],
    ], colWidths=[tw]*3)
    tot.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), C_DARK),
                             ("TOPPADDING", (0, 0), (-1, 0), 5*mm), ("BOTTOMPADDING", (0, 1), (-1, 1), 5*mm),
                             ("LINEAFTER", (0, 0), (1, -1), 0.5, rl_colors.HexColor("#2d2d4e"))]))
    story += [tot, Spacer(1, 6*mm),
              Paragraph("DETALHAMENTO DOS LANÇAMENTOS", PS("msec", fontName="Helvetica-Bold", fontSize=9, textColor=C_PURPLE, leading=12, spaceAfter=3*mm))]

    CW = [22*mm, 50*mm, 18*mm, 22*mm, 24*mm, W - 136*mm]
    rows = [[Paragraph(h, S_TH) for h in ["DATA", "PROJETO", "CAIXAS", "$ / CAIXA", "$ TOTAL", "OBSERVAÇÃO"]]]
    for e in entries:
        rows.append([
            Paragraph(e.work_date.strftime("%d/%m/%Y") if e.work_date else "—", S_TDC),
            Paragraph(_esc((e.project_name or "—")[:40]), S_TD),
            Paragraph(str(e.quantity or 0), S_TDC),
            Paragraph(f"${float(e.unit_price_usd or 0):.2f}", S_TDR),
            Paragraph(f"${float(e.total_usd or 0):.2f}", S_TDR),
            Paragraph(_esc((e.notes or "")[:120]), S_NOTE),
        ])
    nr = len(rows)
    rows.append([Paragraph("TOTAL GERAL", S_TL), Paragraph("", S_NOTE), Paragraph(str(total_boxes), S_TR),
                 Paragraph("", S_NOTE), Paragraph(f"${total_amount:,.2f}", S_TR), Paragraph("", S_NOTE)])
    rt = Table(rows, colWidths=CW, repeatRows=1)
    ts = TableStyle([("BACKGROUND", (0, 0), (-1, 0), C_PURPLE),
                     ("TOPPADDING", (0, 0), (-1, -1), 2*mm), ("BOTTOMPADDING", (0, 0), (-1, -1), 2*mm),
                     ("LEFTPADDING", (0, 0), (-1, -1), 2*mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2*mm),
                     ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("GRID", (0, 0), (-1, -2), 0.3, C_BORDER),
                     ("BACKGROUND", (0, nr), (-1, nr), C_DARK), ("SPAN", (0, nr), (1, nr))])
    for i in range(1, nr):
        if i % 2 == 0:
            ts.add("BACKGROUND", (0, i), (-1, i), C_ROW_ALT)
    rt.setStyle(ts)
    story += [rt, Spacer(1, 8*mm)]
    if not entries:
        story.append(Paragraph("Nenhum lançamento no período.", S_NOTE))
    if notes:
        story += [Paragraph("OBSERVAÇÕES", S_LBL), Paragraph(_esc(notes), S_NOTE), Spacer(1, 6*mm)]
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_BORDER, spaceAfter=3*mm))
    story.append(Paragraph(f"Gerado em {datetime.utcnow().strftime('%d/%m/%Y %H:%M')} UTC — {_esc(company_name)} {footer_ref}", S_NOTE))
    doc.build(story)
    buf.seek(0)
    return buf


def _montador_payroll_pdf(p):
    """PDF da folha de pagamento de um Montador (usa o mesmo Payroll existente)."""
    name = _montador_display(p.user)
    entries = (_montagem_query(p.user_id, p.start_date, p.end_date, p.project_id, p.company)
               .order_by(MontagemEntry.work_date, MontagemEntry.id).all())
    status_map = {"pending": "PENDENTE", "paid": "PAGO", "cancelled": "CANCELADO"}
    buf = _build_montagem_pdf(
        f"PAYROLL  #{p.id:04d}", name,
        f"{p.start_date.strftime('%d/%m/%Y')} → {p.end_date.strftime('%d/%m/%Y')}",
        p.project.name if p.project else (p.company or "Todos os projetos"),
        entries,
        extra_cards=[("VENCIMENTO", p.due_date.strftime('%d/%m/%Y') if p.due_date else "—"),
                     ("PRAZO DE PAGAMENTO", f"{p.payment_days} dias"),
                     ("STATUS", status_map.get(p.status, (p.status or "").upper()))],
        notes=p.notes, footer_ref=f" — Payroll #{p.id:04d}")
    fn = f"payroll_{p.id:04d}_{name.replace(' ', '_')}_montagem.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=fn)


@app.route("/admin/montagem/pdf")
@admin_required
def montagem_report_pdf():
    """Relatório de pagamento da montagem com os filtros da tela do admin."""
    start, end, user_filter, project_filter = _admin_montagem_filters()
    entries = (_montagem_query(user_filter, start, end, project_filter)
               .order_by(MontagemEntry.montador_name, MontagemEntry.work_date, MontagemEntry.id).all())
    u = User.query.get(user_filter) if user_filter else None
    pr = Project.query.get(project_filter) if project_filter else None
    name = _montador_display(u) if u else "Todos os montadores"
    buf = _build_montagem_pdf(
        "RELATÓRIO DE MONTAGEM", name,
        f"{start.strftime('%d/%m/%Y') if start else '—'} → {end.strftime('%d/%m/%Y') if end else 'hoje'}",
        pr.name if pr else "Todos os projetos", entries)
    fn = f"montagem_{start.isoformat() if start else 'inicio'}_{end.isoformat() if end else 'hoje'}_{name.replace(' ', '_')}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=fn)



# =====================================================================
# v123 — LISTAS DE MONTAGEM (mapa → PDF para ticar → foto lida pela IA → lançamento)
# =====================================================================
class MontagemListPhoto(db.Model):
    """Foto do relatório ticado (comprovante), comprimida em JPEG."""
    __tablename__ = "montagem_list_photo"
    id = db.Column(db.Integer, primary_key=True)
    list_id = db.Column(db.Integer, nullable=False, index=True)
    content_type = db.Column(db.String(60), nullable=True)
    data = deferred(db.Column(db.LargeBinary, nullable=False))
    uploaded_by = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


with app.app_context():
    try:
        MontagemList.__table__.create(bind=db.engine, checkfirst=True)
        MontagemListPhoto.__table__.create(bind=db.engine, checkfirst=True)
    except Exception:
        db.session.rollback()


_MONTADOR_ALLOWED_ENDPOINTS.update({
    "montagem_list_view", "montagem_list_pdf", "montagem_list_photo",
    "montagem_list_confirm", "montagem_list_photo_file",
})


def _record_is_montada(r, n_device_photos=0) -> bool:
    """Caixa já pronta: confirmada pelo montador OU já lançada no sistema (lançado = montado)."""
    if getattr(r, "mont_done_at", None):
        return True
    if int(r.splices or 0) > 0 or float(r.total_usd or 0) > 0 or int(getattr(r, "ribbon_count", None) or 0) > 0:
        return True
    sp = (r.splicer or "").strip().upper()
    if sp and sp != "ADMIN":
        return True
    return int(n_device_photos or 0) > 0


def _device_photo_counts(record_ids):
    """{record_id: nº de fotos de lançamento} numa consulta só (sem carregar os bytes)."""
    out = {}
    ids = [int(i) for i in record_ids if i]
    if not ids:
        return out
    rows = (db.session.query(RecordPhoto.record_id, RecordPhoto.filename, RecordPhoto.is_test)
            .filter(RecordPhoto.record_id.in_(ids)).all())
    for rid, fn, is_test in rows:
        if is_test or (fn or "").startswith(("placed__", "t1577__")):
            continue
        out[rid] = out.get(rid, 0) + 1
    return out


def _mont_splitter_key(r):
    """Ordem do relatório: por splitter (taps simples → taps duplos → com splitter DC/2-Way), depois nome."""
    spl = (r.splitter_name or "").strip()
    toks = re.findall(r"(\d+)-(\d+)", spl)
    has_split = bool(re.search(r"DC-|WAY", spl, re.I))
    group = 2 if has_split else (1 if "+" in spl else 0)
    # v127: ordena pelo SEGUNDO número (ex.: Tap A 2-4 → 4), depois pelo primeiro
    first = (int(toks[0][1]), int(toks[0][0])) if toks else (99, 99)
    dm = re.search(r"(\d+)", r.device or "")
    return (spl == "", group, first, spl.upper(), int(dm.group(1)) if dm else 0, r.device or "")


def _mont_sort_key(r):
    pon = (r.pon_name or "")
    m = re.search(r"PON\s*(\d+)", pon, re.I)
    pon_n = int(m.group(1)) if m else 999
    dm = re.search(r"(\d+)", r.device or "")
    return (pon_n, int(dm.group(1)) if dm else 0, r.device or "")


def _mont_list_code(lst) -> str:
    return lst.code or f"M-{lst.id:04d}"


def _mont_list_rows(lst):
    """Linhas da lista na ordem do PDF: [(nº, record, montada)]."""
    ids = lst.record_ids()
    recs = [r for r in Record.query.filter(Record.id.in_(ids)).all()] if ids else []
    recs.sort(key=_mont_splitter_key)   # sempre na ordem de splitter (PDF, foto e conferência iguais)
    counts = _device_photo_counts(ids)
    rows = []
    for n, r in enumerate(recs, start=1):
        rows.append((n, r, _record_is_montada(r, counts.get(r.id, 0))))
    return rows


def _mont_can_see_list(lst) -> bool:
    if getattr(current_user, "is_admin", False):
        return True
    if getattr(current_user, "is_montador", False):
        return lst.montador_user_id in (None, current_user.id)
    return False


def _montagem_lists_for(user=None, limit=60):
    q = MontagemList.query.filter(MontagemList.status != "cancelada")
    if user is not None:
        q = q.filter(or_(MontagemList.montador_user_id.is_(None), MontagemList.montador_user_id == user.id))
    lists = q.order_by(MontagemList.id.desc()).limit(limit).all()
    out = []
    for lst in lists:
        rows = _mont_list_rows(lst)
        done = sum(1 for _, _, ok in rows if ok)
        out.append({"obj": lst, "code": _mont_list_code(lst), "total": len(rows), "done": done,
                    "pending": len(rows) - done})
    if user is not None:
        out = [d for d in out if d["pending"] > 0 or d["obj"].status == "aberta"]
    return out


# ---------- API usada pela tela do mapa (admin) ----------
@app.route("/api/maps/<int:map_id>/montagem/info")
@admin_required
def api_map_montagem_info(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    pr = Project.query.get(mp.project_id) if mp.project_id else None
    lists = MontagemList.query.filter(MontagemList.map_id == mp.id, MontagemList.status == "aberta") \
        .order_by(MontagemList.id.desc()).limit(20).all()
    return jsonify({
        "ok": True,
        "montadores": [{"id": u.id, "name": _montador_display(u)} for u in _montadores(active_only=True)],
        "box_price": float(getattr(pr, "montador_box_price_usd", None) or 0) if pr else 0,
        "lists": [{"id": l.id, "code": _mont_list_code(l), "count": len(l.record_ids()),
                   "montador": l.montador_name or "",
                   "url": url_for("montagem_list_view", list_id=l.id),
                   "pdf": url_for("montagem_list_pdf", list_id=l.id)} for l in lists],
    })


@app.route("/api/maps/<int:map_id>/montagem/lists", methods=["POST"])
@admin_required
def api_map_montagem_create_list(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("record_ids") or []
    try:
        ids = list({int(x) for x in raw_ids})
    except Exception:
        return jsonify({"ok": False, "error": "Seleção inválida."}), 400
    if not ids:
        return jsonify({"ok": False, "error": "Selecione pelo menos uma caixa."}), 400

    q = Record.query.filter(Record.id.in_(ids), Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = q.all()
    counts = _device_photo_counts([r.id for r in recs])
    pending = [r for r in recs if not _record_is_montada(r, counts.get(r.id, 0))]
    skipped = len(ids) - len(pending)
    if not pending:
        return jsonify({"ok": False, "error": "Todas as caixas selecionadas já estão montadas/lançadas."}), 400
    pending.sort(key=_mont_splitter_key)

    mont = None
    mid = str(payload.get("montador_id") or "").strip()
    if mid.isdigit():
        u = User.query.get(int(mid))
        if u and getattr(u, "is_montador", False):
            mont = u

    lst = MontagemList(
        map_id=mp.id, map_name=mp.name, company=mp.company, project_id=mp.project_id,
        montador_user_id=mont.id if mont else None,
        montador_name=_montador_display(mont) if mont else None,
        status="aberta", record_ids_json=json.dumps([r.id for r in pending]),
        created_at=datetime.utcnow(), created_by=current_user.id,
        notes=(str(payload.get("notes") or "").strip()[:500] or None),
    )
    db.session.add(lst)
    db.session.flush()
    lst.code = f"M-{lst.id:04d}"
    db.session.commit()
    return jsonify({"ok": True, "id": lst.id, "code": lst.code, "count": len(pending), "skipped": skipped,
                    "url": url_for("montagem_list_view", list_id=lst.id),
                    "pdf": url_for("montagem_list_pdf", list_id=lst.id)})


@app.route("/api/maps/<int:map_id>/bulk-device-info", methods=["POST"])
@admin_required
def api_map_bulk_device_info(map_id):
    """Admin: grava modelo da caixa / splitter em lote, casando pelo número do dispositivo.

    Só mexe nesses dois campos (não recalcula preço, não mexe em lançamento).
    splitter_name só é gravado quando o dispositivo ainda não tem splitter (a não ser overwrite_splitter=true).
    """
    mp = CompanyMap.query.get_or_404(map_id)
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    overwrite_spl = bool(payload.get("overwrite_splitter"))
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)

    def _key(name):
        return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())

    by_key = {}
    for r in q.all():
        by_key.setdefault(_key(r.device), []).append(r)
    upd_model = upd_spl = 0
    not_found = []
    for it in items:
        recs = by_key.get(_key(it.get("device")))
        if not recs:
            not_found.append(it.get("device"))
            continue
        for r in recs:
            bm = (it.get("box_model") or "").strip()[:120]
            if bm and r.box_model != bm:
                r.box_model = bm
                upd_model += 1
            sp = (it.get("splitter_name") or "").strip()[:120]
            if sp and (overwrite_spl or not (r.splitter_name or "").strip()) and r.splitter_name != sp:
                r.splitter_name = sp
                upd_spl += 1
    db.session.commit()
    return jsonify({"ok": True, "box_model_updated": upd_model, "splitter_updated": upd_spl, "not_found": not_found})


_BLE_DEBUG = {}

@app.route("/api/debug/ble", methods=["POST", "GET"])
@login_required
def api_debug_ble():
    """v176/180 — diagnóstico temporário do Bluetooth da impressora (guarda por fase: print, probe, connect)."""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        phase = str(body.get("phase") or ("connect" if "services" in body else "other"))
        _BLE_DEBUG[phase] = {"at": datetime.utcnow().isoformat() + "Z", "body": body}
        return jsonify({"ok": True})
    return jsonify(_BLE_DEBUG or {"empty": True})


@app.route("/api/maps/<int:map_id>/bulk-info", methods=["POST"])
@admin_required
def api_map_bulk_info(map_id):
    """Admin (v167): regrava só a informação (device_info) dos pins do mapa, por id.
    Não mexe em splicer, data, preço nem lançamento."""
    mp = CompanyMap.query.get_or_404(map_id)
    items = (request.get_json(silent=True) or {}).get("items") or []
    ids = [int(it.get("id")) for it in items if str(it.get("id", "")).isdigit()]
    q = Record.query.filter(Record.id.in_(ids), Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = {r.id: r for r in q.all()}
    upd, skip = 0, []
    for it in items:
        r = recs.get(int(it.get("id") or 0))
        info = str(it.get("info") or "").strip()
        if not r or not info or len(info) > 255:
            skip.append(it.get("id")); continue
        if r.device_info != info:
            r.device_info = info; upd += 1
    db.session.commit()
    return jsonify({"ok": True, "updated": upd, "skipped": skip})


def _fflag_json(f, r):
    return {"id": f.id, "record_id": f.record_id, "note": f.note or "",
            "device": r.device if r else "", "lat": r.latitude if r else None,
            "lng": r.longitude if r else None,
            "created_at": f.created_at.isoformat() + "Z" if f.created_at else None,
            "resolved_at": f.resolved_at.isoformat() + "Z" if f.resolved_at else None,
            "resolved_by": f.resolved_by or ""}


@app.route("/api/maps/<int:map_id>/fiber-flags", methods=["GET"])
@admin_required
def api_fiber_flags(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    fl = FiberFlag.query.filter_by(map_id=mp.id).order_by(FiberFlag.id).all()
    recs = {r.id: r for r in Record.query.filter(Record.id.in_([f.record_id for f in fl] or [0])).all()}
    return jsonify({"ok": True, "flags": [_fflag_json(f, recs.get(f.record_id)) for f in fl]})


@app.route("/api/maps/<int:map_id>/fiber-flags/add", methods=["POST"])
@admin_required
def api_fiber_flags_add(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    items = (request.get_json(silent=True) or {}).get("items") or []
    have = {f.record_id for f in FiberFlag.query.filter_by(map_id=mp.id).all()}
    n = 0
    for it in items:
        rid = int(it.get("record_id") or 0)
        if not rid or rid in have:
            continue
        db.session.add(FiberFlag(map_id=mp.id, record_id=rid, note=str(it.get("note") or "")[:400],
                                 created_by=getattr(current_user, "username", "") or ""))
        have.add(rid); n += 1
    db.session.commit()
    return jsonify({"ok": True, "added": n})


@app.route("/api/fiber-flags/<int:fid>/resolve", methods=["POST"])
@admin_required
def api_fiber_flag_resolve(fid):
    f = FiberFlag.query.get_or_404(fid)
    undo = bool((request.get_json(silent=True) or {}).get("undo"))
    if undo:
        f.resolved_at = None; f.resolved_by = None
    else:
        f.resolved_at = datetime.utcnow()
        f.resolved_by = getattr(current_user, "username", "") or ""
    db.session.commit()
    return jsonify({"ok": True, "flag": _fflag_json(f, Record.query.get(f.record_id))})


@app.route("/acessos")
@admin_required
def audit_log_page():
    """v173 — histórico de acesso e ações (só admin)."""
    q = AuditLog.query
    fu = (request.args.get("user") or "").strip()
    fa = (request.args.get("action") or "").strip()
    fd = (request.args.get("date") or "").strip()   # YYYY-MM-DD
    if fu:
        q = q.filter(AuditLog.username == fu)
    if fa:
        q = q.filter(AuditLog.action == fa)
    if fd:
        try:
            d0 = datetime.strptime(fd, "%Y-%m-%d")
            q = q.filter(AuditLog.created_at >= d0, AuditLog.created_at < d0 + timedelta(days=1))
        except Exception:
            pass
    rows = q.order_by(AuditLog.created_at.desc()).limit(500).all()
    try:
        from zoneinfo import ZoneInfo
        _fl = ZoneInfo("America/New_York"); _utc = ZoneInfo("UTC")
        for r in rows:
            if r.created_at:
                r.local_str = r.created_at.replace(tzinfo=_utc).astimezone(_fl).strftime("%d/%m/%Y %H:%M:%S")
            else:
                r.local_str = ""
    except Exception:
        for r in rows:
            r.local_str = r.created_at.strftime("%d/%m/%Y %H:%M:%S") if r.created_at else ""
    users = [u[0] for u in db.session.query(AuditLog.username).distinct().all() if u[0]]
    actions = [a[0] for a in db.session.query(AuditLog.action).distinct().all() if a[0]]
    return render_template("acessos.html", rows=rows, users=sorted(users),
                           actions=sorted(actions), fu=fu, fa=fa, fd=fd)


@app.route("/api/maps/<int:map_id>/merge-duplicates", methods=["POST"])
@admin_required
def api_map_merge_duplicates(map_id):
    """v125 — Junta dispositivos repetidos no mesmo mapa (CC13120 x CC-13120).

    Mantém o registro com lançamento (mais fusões → mais fotos → mais novo) e leva para ele:
    fotos, dados do mapa vazios (modelo, splitter, PON, FROM/OUT, endereço...), montagem, subida e teste.
    Os outros registros do grupo são apagados (inclui lançamento repetido → evita cobrança dupla).
    ?dry=1 só mostra o que faria.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    groups = {}
    for r in q.all():
        k = _dev_norm(r.device)
        if k:
            groups.setdefault(k, []).append(r)
    counts = _device_photo_counts([r.id for g in groups.values() if len(g) > 1 for r in g])

    def _launched(r):
        return bool((r.splicer or "").strip() and (r.splicer or "").strip().upper() != "ADMIN") \
            or int(r.splices or 0) > 0 or float(r.total_usd or 0) > 0 or counts.get(r.id, 0) > 0

    copy_fields = ["box_model", "splitter_name", "pon_name", "source_from", "source_out", "device_info",
                   "geo_address", "section", "ote_label", "port_label", "ft_in", "ft_out"]
    report = []
    for k, grp in groups.items():
        if len(grp) < 2:
            continue
        grp.sort(key=lambda r: (_launched(r), int(r.splices or 0), counts.get(r.id, 0), r.id), reverse=True)
        keep, others = grp[0], grp[1:]
        item = {"device": keep.device, "keep_id": keep.id, "removed": [
            {"id": o.id, "device": o.device, "splicer": o.splicer or "", "splices": int(o.splices or 0),
             "total_usd": float(o.total_usd or 0), "photos": counts.get(o.id, 0)} for o in others]}
        report.append(item)
        if dry:
            continue
        for o in others:
            for f in copy_fields:
                if not (getattr(keep, f, None) or "") and (getattr(o, f, None) or ""):
                    setattr(keep, f, getattr(o, f))
            if not keep.mont_done_at and o.mont_done_at:
                keep.mont_done_at, keep.mont_done_by, keep.mont_list_id = o.mont_done_at, o.mont_done_by, o.mont_list_id
            if not keep.is_placed and o.is_placed:
                keep.is_placed, keep.placed_by, keep.placed_at = True, o.placed_by, o.placed_at
            if not keep.test_done and o.test_done:
                keep.test_done, keep.test_levels, keep.test_date = True, o.test_levels, o.test_date
            if keep.latitude is None and o.latitude is not None:
                keep.latitude, keep.longitude = o.latitude, o.longitude
            RecordPhoto.query.filter(RecordPhoto.record_id == o.id).update(
                {RecordPhoto.record_id: keep.id}, synchronize_session=False)
            for lst in MontagemList.query.filter(MontagemList.map_id == mp.id).all():
                ids = lst.record_ids()
                if o.id in ids:
                    new_ids = []
                    for x in ids:
                        x = keep.id if x == o.id else x
                        if x not in new_ids:
                            new_ids.append(x)
                    lst.record_ids_json = json.dumps(new_ids)
            db.session.delete(o)
    if not dry:
        db.session.commit()
    return jsonify({"ok": True, "dry": dry, "groups": len(report), "items": report})


def _photo_original_bytes(photo) -> bytes:
    if getattr(photo, "data", None) and len(photo.data) > 0:
        return photo.data
    if getattr(photo, "r2_key", None) and r2_enabled():
        try:
            return r2_get_bytes(photo.r2_key)
        except Exception:
            return b""
    return b""


def _read_stamp_splices_ai(image_bytes):
    """Lê só o número de fusões do carimbo Timemark. Retorna (int|None, nome_lido|None, erro)."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None, None, "ANTHROPIC_API_KEY não configurada."
    try:
        img = _mont_prepare_image(image_bytes)
    except Exception as e:
        return None, None, f"imagem inválida: {e}"
    prompt = (
        "Foto de campo de fibra óptica com carimbo do app Timemark (canto inferior esquerdo).\n"
        "No carimbo, a primeira linha de texto é o NOME DA CAIXA (ex.: CC13125). Na linha LOGO ABAIXO pode haver\n"
        "um NÚMERO SOZINHO (ex.: 2) ou algo como '12 F' / '12 Fusions' — isso é a quantidade de fusões.\n"
        "Não confunda com hora, data, endereço, CEP ou GPS.\n"
        "Se não houver esse número abaixo do nome, responda fusoes=null.\n"
        "Responda APENAS JSON: {\"nome\":\"CC13125\",\"fusoes\":2}"
    )
    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            data=json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 100, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(img).decode("ascii")}},
                {"type": "text", "text": prompt}]}]}),
            timeout=40,
        )
        if resp.status_code != 200:
            return None, None, f"HTTP {resp.status_code}"
        txt = ""
        for b in resp.json().get("content", []):
            if b.get("type") == "text":
                txt = b.get("text", "")
                break
        m = re.search(r"\{.*\}", txt, re.S)
        d = json.loads(m.group(0) if m else txt)
        f = d.get("fusoes")
        f = int(f) if f is not None and str(f).strip().lstrip("-").isdigit() else None
        return f, (d.get("nome") or None), None
    except Exception as e:
        return None, None, str(e)


@app.route("/api/maps/<int:map_id>/reread-splices", methods=["POST"])
@admin_required
def api_map_reread_splices(map_id):
    """v126 — Relê o nº de fusões do carimbo Timemark nas fotos já lançadas e corrige o lançamento.

    Processa em lotes (?offset=0&limit=4) para não estourar o tempo do servidor.
    Sem número no carimbo em nenhuma foto → 0 fusões. ?dry=1 só mostra.
    Recalcula o valor com a mesma regra do Foto Auto.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    offset = max(int(request.args.get("offset", 0) or 0), 0)
    limit = min(max(int(request.args.get("limit", 4) or 4), 1), 10)
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = [r for r in q.order_by(Record.id.asc()).all()
            if (r.splicer or "").strip() and (r.splicer or "").strip().upper() != "ADMIN"]
    total = len(recs)
    out = []
    for r in recs[offset:offset + limit]:
        photos = [p for p in RecordPhoto.query.filter(RecordPhoto.record_id == r.id).order_by(RecordPhoto.id.asc()).all()
                  if not p.is_test and not (p.filename or "").startswith(("placed__", "t1577__"))][:4]
        found, errs = [], []
        for ph in photos:
            b = _photo_original_bytes(ph)
            if not b:
                errs.append(f"foto {ph.id} sem arquivo")
                continue
            n, nome, err = _read_stamp_splices_ai(b)
            if err:
                errs.append(err)
            elif n is not None:
                found.append(n)
        if not photos:
            out.append({"id": r.id, "device": r.device, "old": int(r.splices or 0), "new": None, "status": "sem fotos"})
            continue
        if errs and not found and len(errs) == len(photos):
            out.append({"id": r.id, "device": r.device, "old": int(r.splices or 0), "new": None,
                        "status": "erro: " + "; ".join(errs)[:200]})
            continue
        new_val = max(found) if found else 0
        old_val = int(r.splices or 0)
        item = {"id": r.id, "device": r.device, "old": old_val, "new": new_val, "lidos": found,
                "status": "igual" if new_val == old_val else ("simulado" if dry else "corrigido")}
        if new_val != old_val and not dry:
            type_val = (r.type or "OTE").strip() or "OTE"
            included_override, included_applied, _ = resolve_included_override(
                company=r.company, project_id=r.project_id, map_obj=mp, map_val=mp.name, map_role=r.map_role)
            price_role = r.map_role if bool(getattr(mp, "mid_end_enabled", False)) else None
            is_rib, _ = device_is_ribbon(type_val, r.company, r.project_id)
            if not is_rib:
                ps, pd, tot = compute_prices(splices=new_val, device_name=type_val, company=r.company,
                                             project_id=r.project_id, included_override=included_override,
                                             map_role=price_role, ribbon_count=None)
                bc = compute_billing_codes(new_val, type_val, r.company, r.project_id, map_role=price_role, ribbon_count=None)
                r.splices = new_val
                keep_dev = float(r.price_device_usd or 0)   # mantém o valor do dispositivo já lançado
                r.price_splices_usd = ps
                r.total_usd = round(float(ps or 0) + keep_dev, 2)
                tot = r.total_usd
                r.included_splices_applied = included_applied
                r.billing_codes_json = json.dumps(bc, ensure_ascii=False) if bc else None
                item["total_usd"] = tot
            else:
                item["status"] = "ribbon (não alterado)"
        out.append(item)
    if not dry:
        db.session.commit()
    nxt = offset + limit
    return jsonify({"ok": True, "dry": dry, "total": total, "next_offset": nxt if nxt < total else None, "items": out})


@app.route("/api/maps/<int:map_id>/fill-zero-splices", methods=["POST"])
@admin_required
def api_map_fill_zero_splices(map_id):
    """v134 — Caixas JÁ LANÇADAS neste mapa com 0 fusões passam a ter N fusões (padrão 2).

    Lançada = tem splicer (que não seja ADMIN) ou foto de lançamento.
    Ribbon não é alterado. ?dry=1 só mostra a lista. Recalcula valor de fusões,
    códigos de cobrança e total com a mesma regra do lançamento; o valor do
    dispositivo já lançado é mantido.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    try:
        new_val = int(request.args.get("value", 2) or 2)
    except Exception:
        new_val = 2
    if new_val < 1 or new_val > 288:
        return jsonify({"ok": False, "error": "Número de fusões inválido."}), 400

    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    q = q.filter(or_(Record.splices.is_(None), Record.splices == 0))
    recs = q.order_by(Record.id.asc()).all()
    counts = _device_photo_counts([r.id for r in recs])

    included_override = None
    out, changed, total_before, total_after = [], 0, 0.0, 0.0
    for r in recs:
        sp = (r.splicer or "").strip()
        lancado = (sp and sp.upper() != "ADMIN") or counts.get(r.id, 0) > 0
        if not lancado:
            continue
        type_val = (r.type or "OTE").strip() or "OTE"
        is_rib, _ = device_is_ribbon(type_val, r.company, r.project_id)
        if is_rib or int(getattr(r, "ribbon_count", None) or 0) > 0:
            out.append({"id": r.id, "device": r.device, "splicer": sp, "status": "ribbon (não alterado)"})
            continue
        included_override, included_applied, _ = resolve_included_override(
            company=r.company, project_id=r.project_id, map_obj=mp, map_val=mp.name, map_role=r.map_role)
        price_role = r.map_role if bool(getattr(mp, "mid_end_enabled", False)) else None
        ps, pd, _tot = compute_prices(splices=new_val, device_name=type_val, company=r.company,
                                      project_id=r.project_id, included_override=included_override,
                                      map_role=price_role, ribbon_count=None)
        keep_dev = float(r.price_device_usd or 0)   # mantém o valor do dispositivo já lançado
        new_total = round(float(ps or 0) + keep_dev, 2)
        old_total = float(r.total_usd or 0)
        item = {"id": r.id, "device": r.device, "splicer": sp, "old": int(r.splices or 0), "new": new_val,
                "old_total": round(old_total, 2), "new_total": new_total,
                "status": "simulado" if dry else "corrigido"}
        if not dry:
            bc = compute_billing_codes(new_val, type_val, r.company, r.project_id, map_role=price_role, ribbon_count=None)
            app.logger.info("[v134 fill-zero-splices] map=%s rec=%s device=%s splices 0->%s total %.2f->%.2f by %s",
                            mp.name, r.id, r.device, new_val, old_total, new_total, current_user.username)
            r.splices = new_val
            r.price_splices_usd = ps
            r.total_usd = new_total
            r.included_splices_applied = included_applied
            r.billing_codes_json = json.dumps(bc, ensure_ascii=False) if bc else None
        changed += 1
        total_before += old_total
        total_after += new_total
        out.append(item)
    if not dry:
        db.session.commit()
    return jsonify({"ok": True, "dry": dry, "value": new_val, "count": changed,
                    "total_before": round(total_before, 2), "total_after": round(total_after, 2), "items": out})


@app.route("/api/records/<int:record_id>/montagem-undo", methods=["POST"])
@admin_required
def api_record_montagem_undo(record_id):
    """Admin: desfaz a marcação manual de 'montada' (não mexe em lançamentos de splicer)."""
    rec = Record.query.get_or_404(record_id)
    rec.mont_done_at = None
    rec.mont_done_by = None
    rec.mont_list_id = None
    db.session.commit()
    return jsonify({"ok": True})


# ---------- PDF para imprimir e ticar ----------
@app.route("/montagem/lista/<int:list_id>/pdf")
@login_required
def montagem_list_pdf(list_id):
    lst = MontagemList.query.get_or_404(list_id)
    if not _mont_can_see_list(lst):
        abort(403)
    only_pending = request.args.get("todas") != "1"
    rows = [(n, r, ok) for (n, r, ok) in _mont_list_rows(lst) if not (only_pending and ok)]

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Flowable
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.enums import TA_CENTER
    from xml.sax.saxutils import escape as _esc

    code = _mont_list_code(lst)
    C_DARK = rl_colors.HexColor("#111827"); C_GREY = rl_colors.HexColor("#6b7280")
    C_LINE = rl_colors.HexColor("#9ca3af"); C_ALT = rl_colors.HexColor("#f3f4f6")
    BASE = getSampleStyleSheet()["Normal"]

    def PS(name, **kw):
        d = dict(fontName="Helvetica", fontSize=10, textColor=C_DARK, leading=13, parent=BASE)
        d.update(kw)
        return ParagraphStyle(name, **d)

    class _Box(Flowable):
        def __init__(self, size):
            super().__init__()
            self.size = size
            self.width = self.height = size
        def draw(self):
            self.canv.setLineWidth(1.6)
            self.canv.setStrokeColor(C_DARK)
            self.canv.rect(0, 0, self.size, self.size, stroke=1, fill=0)

    pr = Project.query.get(lst.project_id) if lst.project_id else None
    W = letter[0] - 24*mm
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=12*mm, rightMargin=12*mm,
                            topMargin=24*mm, bottomMargin=14*mm, title=f"Lista de montagem {code}")

    def _page(canv, d):
        canv.saveState()
        canv.setFont("Helvetica-Bold", 20)
        canv.setFillColor(C_DARK)
        canv.drawString(12*mm, letter[1] - 14*mm, f"LISTA {code}")
        canv.setFont("Helvetica", 9)
        canv.setFillColor(C_GREY)
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 10*mm, f"MAPA {lst.map_name or ''}")
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 15*mm, f"Página {d.page}")
        canv.setStrokeColor(C_DARK); canv.setLineWidth(1.2)
        canv.line(12*mm, letter[1] - 18*mm, letter[0] - 12*mm, letter[1] - 18*mm)
        canv.setFont("Helvetica", 7.5)
        canv.drawString(12*mm, 8*mm, f"SPLICER · {code} · gerada em {(lst.created_at or datetime.utcnow()).strftime('%d/%m/%Y')} · "
                                      "Marque com X só as caixas que ficaram PRONTAS com o splitter correto.")
        canv.restoreState()

    S_TH = PS("th", fontName="Helvetica-Bold", fontSize=8.5, textColor=rl_colors.white, alignment=TA_CENTER)
    S_N = PS("n", fontName="Helvetica-Bold", fontSize=13, leading=15, alignment=TA_CENTER)
    S_DEV = PS("d", fontName="Helvetica-Bold", fontSize=13, leading=15)
    S_TXT = PS("t", fontSize=9.5, leading=11.5)
    S_SPL = PS("s", fontName="Helvetica-Bold", fontSize=10.5, leading=12.5)

    story = []
    info = Table([[
        Paragraph(f"<b>Projeto:</b> {_esc((pr.name if pr else '') or '—')} · {_esc(lst.company or '')}", S_TXT),
        Paragraph(f"<b>Montador:</b> {_esc(lst.montador_name or '______________________')}", S_TXT),
        Paragraph(f"<b>Data:</b> ____/____/______", S_TXT),
    ]], colWidths=[W*0.44, W*0.34, W*0.22])
    info.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [info, Spacer(1, 3*mm),
              Paragraph(f"<b>{len(rows)} caixa(s)</b> para montar. Ao terminar, tire uma foto desta folha no SPLICER "
                        f"(Montagem → lista {code}).", PS("i", fontSize=9, textColor=C_GREY)),
              Spacer(1, 3*mm)]

    CW = [19*mm, 11*mm, 36*mm, 42*mm, 0, 30*mm]
    CW[4] = W - sum(CW)
    data = [[Paragraph(h, S_TH) for h in ["PRONTA", "Nº", "CAIXA", "MODELO / TIPO", "SPLITTER", "PON"]]]
    group_rows, body_rows = [], []
    S_GRP = PS("g", fontName="Helvetica-Bold", fontSize=10.5, leading=13)
    grp_count = {}
    for _n, r, _ok in rows:
        k = (r.splitter_name or "Sem splitter").strip()
        grp_count[k] = grp_count.get(k, 0) + 1
    prev = None
    for n, r, _ok in rows:
        k = (r.splitter_name or "Sem splitter").strip()
        if k != prev:
            group_rows.append(len(data))
            data.append([Paragraph(f"SPLITTER: {_esc(k)}  ·  {grp_count[k]} caixa(s)", S_GRP), "", "", "", "", ""])
            prev = k
        model = (getattr(r, "box_model", None) or "").strip() or (r.type or "OTE")
        body_rows.append(len(data))
        data.append([_Box(8*mm), Paragraph(str(n), S_N), Paragraph(_esc(r.device or ""), S_DEV),
                     Paragraph(_esc(model), S_TXT), Paragraph(_esc(r.splitter_name or "—"), S_SPL),
                     Paragraph(_esc(r.pon_name or ""), S_TXT)])
    t = Table(data, colWidths=CW, repeatRows=1)
    ts = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), C_DARK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 1), (0, -1), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.6, C_LINE),
        ("TOPPADDING", (0, 1), (-1, -1), 3.2*mm), ("BOTTOMPADDING", (0, 1), (-1, -1), 3.2*mm),
        ("LEFTPADDING", (0, 0), (-1, -1), 2*mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2*mm),
    ])
    for gi in group_rows:
        ts.add("SPAN", (0, gi), (-1, gi))
        ts.add("BACKGROUND", (0, gi), (-1, gi), rl_colors.HexColor("#fde68a"))
        ts.add("TOPPADDING", (0, gi), (-1, gi), 1.6*mm)
        ts.add("BOTTOMPADDING", (0, gi), (-1, gi), 1.6*mm)
    for j, i in enumerate(body_rows):
        if j % 2 == 1:
            ts.add("BACKGROUND", (1, i), (-1, i), C_ALT)
    t.setStyle(ts)
    story.append(t)
    if not rows:
        story += [Spacer(1, 6*mm), Paragraph("Todas as caixas desta lista já estão montadas.", S_TXT)]
    story += [Spacer(1, 8*mm), Paragraph("Assinatura do montador: ________________________________", S_TXT)]
    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=False,
                     download_name=f"montagem_{code}_{(lst.map_name or '').replace(' ', '_')}.pdf")


# ---------- Leitura da foto pela IA ----------
def _mont_prepare_image(raw: bytes):
    """Corrige rotação, reduz para no máx. 1800px e converte para JPEG."""
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((1800, 1800))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82, optimize=True)
    return out.getvalue()


def _mont_read_photos_with_ai(images, lst, rows):
    """Pergunta ao Claude quais linhas estão ticadas. Retorna (dict, erro)."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None, "ANTHROPIC_API_KEY não configurada no servidor."
    code = _mont_list_code(lst)
    lines = "\n".join(f"{n}. {r.device} | splitter {r.splitter_name or '-'}" for n, r, _ in rows)
    prompt = (
        f"As imagens são foto(s) de uma folha impressa chamada 'LISTA {code}' (lista de montagem de caixas de fibra óptica).\n"
        "Cada linha da tabela tem um QUADRADO na coluna 'PRONTA' (à esquerda), o número da linha (Nº) e o nome da caixa.\n"
        "O montador marcou à caneta (X, ✓, risco ou quadrado preenchido) as caixas que ele deixou prontas.\n\n"
        f"Linhas desta lista (Nº. CAIXA | splitter):\n{lines}\n\n"
        "Tarefa: diga quais linhas estão MARCADAS no quadrado. Confira pelo Nº E pelo nome da caixa na mesma linha.\n"
        "Não conte como marcado: quadrado vazio, sujeira, sombra, ou rabisco fora do quadrado sem intenção clara.\n"
        "Se uma linha estiver riscada inteira (cancelada) ou você tiver dúvida, coloque em 'duvidas'.\n"
        "Se a folha não for a LISTA certa, informe o código que aparece em 'codigo_lido'.\n\n"
        "Responda APENAS JSON válido, sem markdown:\n"
        "{\"codigo_lido\":\"M-0000\",\"marcadas\":[1,2],\"duvidas\":[3],\"observacoes\":\"texto curto\"}"
    )
    content = []
    for img in images[:5]:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                     "data": base64.b64encode(img).decode("ascii")}})
    content.append({"type": "text", "text": prompt})
    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            data=json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 1500,
                             "messages": [{"role": "user", "content": content}]}),
            timeout=90,
        )
        if resp.status_code != 200:
            return None, f"Erro HTTP {resp.status_code} ao chamar Claude."
        text_out = ""
        for block in resp.json().get("content", []):
            if block.get("type") == "text":
                text_out = block.get("text", "").strip()
                break
        m = re.search(r"\{.*\}", text_out, re.S)
        parsed = json.loads(m.group(0) if m else text_out)
    except Exception as e:
        return None, f"Não consegui ler a resposta da IA: {e}"

    valid = {n for n, _, _ in rows}

    def _nums(v):
        out = []
        for x in (v or []):
            try:
                xi = int(x)
            except Exception:
                continue
            if xi in valid and xi not in out:
                out.append(xi)
        return sorted(out)

    return {
        "codigo_lido": str(parsed.get("codigo_lido") or "").strip(),
        "marcadas": _nums(parsed.get("marcadas")),
        "duvidas": _nums(parsed.get("duvidas")),
        "observacoes": str(parsed.get("observacoes") or "").strip()[:500],
        "lido_em": datetime.utcnow().isoformat(),
        "lido_por": _montador_display(current_user),
    }, None


# ---------- Tela da lista (montador e admin) ----------
@app.route("/montagem/lista/<int:list_id>")
@login_required
def montagem_list_view(list_id):
    lst = MontagemList.query.get_or_404(list_id)
    if not _mont_can_see_list(lst):
        abort(403)
    rows = _mont_list_rows(lst)
    try:
        result = json.loads(lst.result_json) if lst.result_json else None
    except Exception:
        result = None
    review = bool(result) and request.args.get("revisar") == "1"
    marked = set(result.get("marcadas", [])) if review else set()
    doubts = set(result.get("duvidas", [])) if review else set()
    photos = (db.session.query(MontagemListPhoto.id, MontagemListPhoto.created_at, MontagemListPhoto.uploaded_by)
              .filter(MontagemListPhoto.list_id == lst.id).order_by(MontagemListPhoto.id.desc()).limit(12).all())
    pr = Project.query.get(lst.project_id) if lst.project_id else None
    entries = MontagemEntry.query.filter(MontagemEntry.id.in_(lst.entry_ids())).all() if lst.entry_ids() else []
    is_admin = bool(getattr(current_user, "is_admin", False))
    return render_template(
        "montagem_lista.html", lst=lst, code=_mont_list_code(lst), rows=rows, result=result, review=review,
        marked=marked, doubts=doubts, photos=photos, project=pr, entries=entries, is_admin=is_admin,
        montadores=_montadores(active_only=True) if is_admin else [],
        box_price=float(getattr(pr, "montador_box_price_usd", None) or 0) if pr else 0,
        today_iso=date.today().isoformat(),
        pending=sum(1 for _, _, ok in rows if not ok),
        splitter_parts=_splitter_parts,
    )


@app.route("/montagem/lista/<int:list_id>/foto", methods=["POST"])
@login_required
def montagem_list_photo(list_id):
    lst = MontagemList.query.get_or_404(list_id)
    if not _mont_can_see_list(lst):
        abort(403)
    files = [f for f in request.files.getlist("photos") if f and f.filename][:5]
    if not files:
        flash("Tire ou escolha a foto da folha.", "danger")
        return redirect(url_for("montagem_list_view", list_id=lst.id))
    images = []
    for f in files:
        try:
            images.append(_mont_prepare_image(f.read()))
        except Exception:
            flash(f"Não consegui abrir a imagem {f.filename}.", "danger")
    if not images:
        return redirect(url_for("montagem_list_view", list_id=lst.id))

    who = _montador_display(current_user)
    for img in images:
        db.session.add(MontagemListPhoto(list_id=lst.id, content_type="image/jpeg", data=img,
                                         uploaded_by=who, created_at=datetime.utcnow()))
    db.session.commit()

    rows = [(n, r, ok) for (n, r, ok) in _mont_list_rows(lst)]
    result, err = _mont_read_photos_with_ai(images, lst, rows)
    if err:
        flash(f"A IA não conseguiu ler a foto ({err}). Marque as caixas manualmente abaixo.", "warning")
        result = {"codigo_lido": "", "marcadas": [], "duvidas": [], "observacoes": err,
                  "lido_em": datetime.utcnow().isoformat(), "lido_por": who}
    lst.result_json = json.dumps(result, ensure_ascii=False)
    db.session.commit()
    code = _mont_list_code(lst)
    if result.get("codigo_lido") and result["codigo_lido"].upper().replace(" ", "") != code.upper():
        flash(f"Atenção: a foto parece ser da lista {result['codigo_lido']}, não da {code}. Confira antes de confirmar.", "warning")
    else:
        flash(f"Foto lida: {len(result.get('marcadas', []))} caixa(s) marcada(s). Confira e confirme.", "success")
    return redirect(url_for("montagem_list_view", list_id=lst.id, revisar=1) + "#confirmar")


@app.route("/montagem/lista/foto/<int:photo_id>")
@login_required
def montagem_list_photo_file(photo_id):
    ph = MontagemListPhoto.query.get_or_404(photo_id)
    lst = MontagemList.query.get_or_404(ph.list_id)
    if not _mont_can_see_list(lst):
        abort(403)
    return send_file(io.BytesIO(ph.data), mimetype=ph.content_type or "image/jpeg")


@app.route("/montagem/lista/<int:list_id>/confirmar", methods=["POST"])
@login_required
def montagem_list_confirm(list_id):
    lst = MontagemList.query.get_or_404(list_id)
    if not _mont_can_see_list(lst):
        abort(403)
    back = url_for("montagem_list_view", list_id=lst.id)

    is_admin = bool(getattr(current_user, "is_admin", False))
    if getattr(current_user, "is_montador", False) and not is_admin:
        mont = current_user
    else:
        uid = (request.form.get("montador_user_id") or "").strip()
        mont = User.query.get(int(uid)) if uid.isdigit() else None
        if not mont or not getattr(mont, "is_montador", False):
            flash("Escolha o montador que fez as caixas.", "danger")
            return redirect(back + "?revisar=1#confirmar")

    work_date = _parse_date(request.form.get("work_date"), date.today())
    if work_date > date.today() + _m_timedelta(days=1):
        flash("A data não pode ser no futuro.", "danger")
        return redirect(back + "?revisar=1#confirmar")

    pr = Project.query.get(lst.project_id) if lst.project_id else None
    price = float(getattr(pr, "montador_box_price_usd", None) or 0) if pr else 0.0
    if not pr or price <= 0:
        flash("O projeto deste mapa não tem valor por caixa definido (Montagem → Valor por caixa).", "danger")
        return redirect(back + "?revisar=1#confirmar")

    chosen = set()
    for x in request.form.getlist("rec_ids"):
        if str(x).isdigit():
            chosen.add(int(x))
    rows = _mont_list_rows(lst)
    to_mark = [r for (_n, r, ok) in rows if r.id in chosen and not ok]
    if not to_mark:
        flash("Nenhuma caixa nova para lançar (as marcadas já estavam montadas).", "warning")
        return redirect(back)

    name = _montador_display(mont)
    now = datetime.utcnow()
    for r in to_mark:
        r.mont_done_at = now
        r.mont_done_by = name
        r.mont_list_id = lst.id
        r.missing_splitter = None   # v139: montou → splitter chegou
    names = ", ".join(r.device or "?" for r in to_mark)
    e = MontagemEntry(
        user_id=mont.id, montador_name=name, project_id=pr.id, project_name=pr.name, company=pr.company,
        work_date=work_date, quantity=len(to_mark), unit_price_usd=price,
        total_usd=round(len(to_mark) * price, 2),
        notes=(f"Lista {_mont_list_code(lst)} (mapa {lst.map_name}): {names}")[:1000],
        created_at=now,
    )
    db.session.add(e)
    db.session.flush()
    lst.entry_ids_json = json.dumps(lst.entry_ids() + [e.id])
    lst.processed_at = now
    if not lst.montador_user_id:
        lst.montador_user_id, lst.montador_name = mont.id, name
    remaining = sum(1 for (_n, r, ok) in rows if not ok and r.id not in {x.id for x in to_mark})
    lst.status = "concluida" if remaining == 0 else "aberta"
    lst.result_json = None
    db.session.commit()
    flash(f"{len(to_mark)} caixa(s) lançada(s) para {name} — $ {e.total_usd:.2f}."
          + (f" Faltam {remaining} nesta lista." if remaining else " Lista concluída."), "success")
    return redirect(back)


# ---------- v136: busca de caixa pedida (montador) e lançamento direto ----------
_MONTADOR_ALLOWED_ENDPOINTS.update({"montagem_busca_caixa", "montagem_lancar_caixas"})


def _mont_key(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _mont_open_lists_for_current():
    q = MontagemList.query.filter(MontagemList.status != "cancelada")
    if not getattr(current_user, "is_admin", False):
        q = q.filter(or_(MontagemList.montador_user_id.is_(None), MontagemList.montador_user_id == current_user.id))
    return q.order_by(MontagemList.id.desc()).all()


@app.route("/montagem/buscar")
@login_required
def montagem_busca_caixa():
    """Procura a caixa (CC-8077, 8077, cc8077...) nas listas abertas do montador. Só pendentes."""
    if not (getattr(current_user, "is_montador", False) or getattr(current_user, "is_admin", False)):
        abort(403)
    key = _mont_key(request.args.get("q"))
    if len(key) < 2:
        return jsonify({"ok": True, "items": []})
    rid_to_list = {}
    for lst in _mont_open_lists_for_current():
        for rid in lst.record_ids():
            rid_to_list.setdefault(rid, lst)   # lista mais nova primeiro
    if not rid_to_list:
        return jsonify({"ok": True, "items": []})
    recs = Record.query.filter(Record.id.in_(list(rid_to_list.keys()))).all()
    hits = [r for r in recs if key in _mont_key(r.device)]
    counts = _device_photo_counts([r.id for r in hits])
    out = []
    for r in hits:
        lst = rid_to_list[r.id]
        done = _record_is_montada(r, counts.get(r.id, 0))
        exact = _mont_key(r.device) == key or _mont_key(r.device).endswith(key)
        out.append({"id": r.id, "device": r.device or "", "map": lst.map_name or r.map or "",
                    "list_id": lst.id, "list": _mont_list_code(lst), "splitter": r.splitter_name or "",
                    "model": (getattr(r, "box_model", None) or r.type or ""), "pon": r.pon_name or "",
                    "missing": getattr(r, "missing_splitter", None) or "", "parts": _splitter_parts(r),
                    "done": done, "done_by": r.mont_done_by or "", "_exact": exact})
    out.sort(key=lambda d: (d["done"], not d["_exact"], d["device"]))
    for d in out:
        d.pop("_exact", None)
    return jsonify({"ok": True, "items": out[:30]})


@app.route("/montagem/lancar-caixas", methods=["POST"])
@login_required
def montagem_lancar_caixas():
    """Montador lança caixas achadas na busca. Igual à confirmação da lista:
    marca montada + cria 1 lançamento por lista (valor por caixa do projeto, congelado)."""
    if not getattr(current_user, "is_montador", False):
        return jsonify({"ok": False, "error": "Só o montador lança por aqui."}), 403
    payload = request.get_json(silent=True) or {}
    try:
        ids = list({int(x) for x in (payload.get("record_ids") or [])})
    except Exception:
        return jsonify({"ok": False, "error": "Seleção inválida."}), 400
    if not ids:
        return jsonify({"ok": False, "error": "Escolha pelo menos uma caixa."}), 400
    work_date = _parse_date(payload.get("work_date"), date.today())
    if work_date > date.today() + _m_timedelta(days=1):
        return jsonify({"ok": False, "error": "A data não pode ser no futuro."}), 400

    lists = _mont_open_lists_for_current()
    rid_to_list = {}
    for lst in lists:
        for rid in lst.record_ids():
            rid_to_list.setdefault(rid, lst)
    recs = Record.query.filter(Record.id.in_([i for i in ids if i in rid_to_list])).all()
    counts = _device_photo_counts([r.id for r in recs])
    by_list = {}
    skipped = []
    for r in recs:
        if _record_is_montada(r, counts.get(r.id, 0)):
            skipped.append(r.device or "?")
            continue
        by_list.setdefault(rid_to_list[r.id].id, (rid_to_list[r.id], []))[1].append(r)
    if not by_list:
        return jsonify({"ok": False, "error": "Essas caixas já estão montadas ou não estão em nenhuma lista sua."}), 400

    name = _montador_display(current_user)
    now = datetime.utcnow()
    done_msgs, errors, total_boxes, total_usd = [], [], 0, 0.0
    for _lid, (lst, items) in by_list.items():
        pr = Project.query.get(lst.project_id) if lst.project_id else None
        price = float(getattr(pr, "montador_box_price_usd", None) or 0) if pr else 0.0
        if not pr or price <= 0:
            errors.append(f"Lista {_mont_list_code(lst)}: projeto sem valor por caixa (fale com o admin).")
            continue
        for r in items:
            r.mont_done_at = now
            r.mont_done_by = name
            r.mont_list_id = lst.id
            r.missing_splitter = None   # v139: montou → splitter chegou
        names = ", ".join(r.device or "?" for r in items)
        e = MontagemEntry(
            user_id=current_user.id, montador_name=name, project_id=pr.id, project_name=pr.name, company=pr.company,
            work_date=work_date, quantity=len(items), unit_price_usd=price, total_usd=round(len(items) * price, 2),
            notes=(f"Lista {_mont_list_code(lst)} (mapa {lst.map_name}) pela busca: {names}")[:1000], created_at=now,
        )
        db.session.add(e)
        db.session.flush()
        lst.entry_ids_json = json.dumps(lst.entry_ids() + [e.id])
        lst.processed_at = now
        if not lst.montador_user_id:
            lst.montador_user_id, lst.montador_name = current_user.id, name
        done_ids = {r.id for r in items}
        remaining = 0
        for rr_id in lst.record_ids():
            if rr_id in done_ids:
                continue
            rr = Record.query.get(rr_id)
            if rr is not None and not _record_is_montada(rr):
                remaining += 1
        lst.status = "concluida" if remaining == 0 else "aberta"
        total_boxes += len(items)
        total_usd += e.total_usd
        done_msgs.append(f"{names} (lista {_mont_list_code(lst)}" + (f", faltam {remaining})" if remaining else ", lista concluída)"))
    db.session.commit()
    return jsonify({"ok": total_boxes > 0, "boxes": total_boxes, "total_usd": round(total_usd, 2),
                    "done": done_msgs, "errors": errors, "skipped": skipped,
                    "error": "; ".join(errors) if not total_boxes else None})


# ---------- v139: montador avisa que falta splitter na caixa ----------
_MONTADOR_ALLOWED_ENDPOINTS.update({"montagem_falta_splitter"})


def _splitter_parts(r):
    """Peças do splitter da caixa: 'Splitter DC-5 + Tap B 4-12' -> ['Splitter DC-5', 'Tap B 4-12']."""
    raw = (getattr(r, "splitter_name", None) or "").strip()
    return [p.strip() for p in raw.split("+") if p.strip()]


def _missing_splitter_rows():
    """Caixas com splitter faltando (para o admin pedir material)."""
    try:
        return (Record.query.filter(Record.missing_splitter.isnot(None), Record.missing_splitter != "")
                .order_by(Record.missing_at.desc()).limit(300).all())
    except Exception:
        return []


@app.route("/montagem/falta-splitter", methods=["POST"])
@login_required
def montagem_falta_splitter():
    """Marca/limpa qual splitter está faltando na caixa. Só mexe nesses campos
    (não lança caixa, não mexe em fusões, valores nem payroll)."""
    is_admin = bool(getattr(current_user, "is_admin", False))
    if not (getattr(current_user, "is_montador", False) or is_admin):
        return jsonify({"ok": False, "error": "Sem permissão."}), 403
    payload = request.get_json(silent=True) or {}
    try:
        rid = int(payload.get("record_id"))
    except Exception:
        return jsonify({"ok": False, "error": "Caixa inválida."}), 400
    rec = Record.query.get(rid)
    if rec is None:
        return jsonify({"ok": False, "error": "Caixa não encontrada."}), 404
    if not is_admin:
        allowed = set()
        for lst in _mont_open_lists_for_current():
            allowed.update(lst.record_ids())
        if rid not in allowed:
            return jsonify({"ok": False, "error": "Essa caixa não está nas suas listas de montagem."}), 403
    if payload.get("clear"):
        rec.missing_splitter = None
        rec.missing_at = None
        rec.missing_by = None
    else:
        parts = payload.get("splitters") or []
        if isinstance(parts, str):
            parts = [parts]
        parts = [str(p).strip()[:80] for p in parts if str(p).strip()]
        if not parts:
            return jsonify({"ok": False, "error": "Escolha qual splitter está faltando."}), 400
        rec.missing_splitter = " + ".join(dict.fromkeys(parts))[:200]
        rec.missing_at = datetime.utcnow()
        rec.missing_by = _montador_display(current_user)
    db.session.commit()
    return jsonify({"ok": True, "missing": rec.missing_splitter or "", "device": rec.device or ""})


@app.route("/montagem/lista/<int:list_id>/cancelar", methods=["POST"])
@admin_required
def montagem_list_cancel(list_id):
    lst = MontagemList.query.get_or_404(list_id)
    lst.status = "cancelada"
    db.session.commit()
    flash(f"Lista {_mont_list_code(lst)} cancelada (as caixas voltam a ficar disponíveis para outra lista).", "success")
    return redirect(url_for("montagem_admin"))



# =====================================================================
# v128 — CAIXAS PENDENTES DE MONTAGEM + RELATÓRIO POR PROXIMIDADE
#   aba "pedidas":   caixas que estão em listas de montagem mas ainda não foram montadas
#   aba "montadas":  caixas já montadas que o splicer ainda não fez (não lançadas),
#                    em ordem de rota (vizinho mais próximo) a partir de um ponto de partida
# Só leitura: não altera nenhum dado.
# =====================================================================
import math as _mmath


def _can_view_montagem(u=None) -> bool:
    """Admin ou splicer liberado (can_montagem). Montador não entra aqui."""
    u = u or current_user
    if not getattr(u, "is_authenticated", False):
        return False
    if getattr(u, "is_admin", False):
        return True
    return bool(getattr(u, "can_montagem", False)) and not bool(getattr(u, "is_montador", False))


def montagem_view_required(f):
    @wraps(f)
    @login_required
    def wrapper(*args, **kwargs):
        if not _can_view_montagem():
            flash("Você não tem acesso à Montagem. Peça ao administrador para liberar.", "danger")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return wrapper


def _mont_visible_maps():
    """Mapas que o usuário pode ver (mesma regra do ensure_map_access)."""
    maps = CompanyMap.query.order_by(CompanyMap.is_active.desc(), CompanyMap.name).all()
    if getattr(current_user, "is_admin", False) or getattr(current_user, "is_company_owner", False):
        return maps
    return [m for m in maps if not m.allowed_splicers or current_user in m.allowed_splicers]


def _record_is_lancado(r, n_device_photos=0) -> bool:
    """Caixa já FEITA pelo splicer (lançada): tem fusões/valor/ribbon, splicer real ou foto de lançamento."""
    if int(r.splices or 0) > 0 or float(r.total_usd or 0) > 0 or int(getattr(r, "ribbon_count", None) or 0) > 0:
        return True
    sp = (r.splicer or "").strip().upper()
    if sp and sp != "ADMIN":
        return True
    return int(n_device_photos or 0) > 0


def _mont_dist_mi(lat1, lon1, lat2, lon2) -> float:
    R = 3958.7613  # raio da Terra em milhas
    p1, p2 = _mmath.radians(lat1), _mmath.radians(lat2)
    dp, dl = _mmath.radians(lat2 - lat1), _mmath.radians(lon2 - lon1)
    a = _mmath.sin(dp / 2) ** 2 + _mmath.cos(p1) * _mmath.cos(p2) * _mmath.sin(dl / 2) ** 2
    return 2 * R * _mmath.asin(min(1.0, _mmath.sqrt(a)))


def _has_coords(r) -> bool:
    try:
        return r.latitude is not None and r.longitude is not None and \
            abs(float(r.latitude)) > 0.0001 and abs(float(r.longitude)) > 0.0001
    except Exception:
        return False


def _mont_route(recs, start_lat=None, start_lng=None):
    """Ordena por proximidade (vizinho mais próximo). Retorna lista de dicts com distâncias.
    Sem ponto de partida: começa pela caixa mais ao norte. Sem coordenadas: vão para o fim."""
    with_c = [r for r in recs if _has_coords(r)]
    without = sorted([r for r in recs if not _has_coords(r)], key=_mont_splitter_key)
    out = []
    if start_lat is not None and start_lng is not None:
        cur = (float(start_lat), float(start_lng))
    elif with_c:
        first = max(with_c, key=lambda r: float(r.latitude))  # mais ao norte
        cur = (float(first.latitude), float(first.longitude))
    else:
        cur = None
    remaining = list(with_c)
    total = 0.0
    while remaining:
        nxt = min(remaining, key=lambda r: _mont_dist_mi(cur[0], cur[1], float(r.latitude), float(r.longitude)))
        d = _mont_dist_mi(cur[0], cur[1], float(nxt.latitude), float(nxt.longitude))
        total += d
        out.append({"r": nxt, "step_mi": d, "total_mi": total})
        cur = (float(nxt.latitude), float(nxt.longitude))
        remaining.remove(nxt)
    for r in without:
        out.append({"r": r, "step_mi": None, "total_mi": None})
    return out


def _fmt_dist(mi):
    if mi is None:
        return "—"
    if mi < 0.19:
        return f"{int(round(mi * 5280))} ft"
    return f"{mi:.2f} mi"


def _mont_pend_filters():
    def _int(v):
        v = (v or "").strip()
        return int(v) if v.isdigit() else None

    def _flt(v):
        try:
            v = float((v or "").strip())
            return v if abs(v) > 0.0001 else None
        except Exception:
            return None
    return {
        "map_id": _int(request.args.get("map")),
        "project_id": _int(request.args.get("project")),
        "lat": _flt(request.args.get("lat")),
        "lng": _flt(request.args.get("lng")),
    }


def _mont_pend_records_query(f):
    from sqlalchemy import and_ as _and, false as _false
    q = Record.query.filter(or_(Record.is_active.is_(None), Record.is_active == True))
    is_adm = bool(getattr(current_user, "is_admin", False))
    visible = None if is_adm else _mont_visible_maps()
    if f["map_id"]:
        mp = CompanyMap.query.get(f["map_id"])
        if mp and visible is not None and mp not in visible:
            abort(403)
        if mp:
            q = q.filter(Record.map == mp.name)
            if mp.company:
                q = q.filter(Record.company == mp.company)
    elif visible is not None:
        # v133: splicer liberado só enxerga os mapas a que tem acesso
        conds = [(_and(Record.map == m.name, Record.company == m.company) if m.company else (Record.map == m.name))
                 for m in visible]
        q = q.filter(or_(*conds)) if conds else q.filter(_false())
    if f["project_id"]:
        q = q.filter(Record.project_id == f["project_id"])
    return q


def _mont_pedidas(f):
    """Caixas que estão em listas de montagem (não canceladas) e ainda não foram montadas."""
    lists = MontagemList.query.filter(MontagemList.status != "cancelada").order_by(MontagemList.id).all()
    rid_to_list = {}
    for lst in lists:
        for rid in lst.record_ids():
            rid_to_list[rid] = lst  # a lista mais nova ganha
    if not rid_to_list:
        return []
    recs = _mont_pend_records_query(f).filter(Record.id.in_(list(rid_to_list.keys()))).all()
    counts = _device_photo_counts([r.id for r in recs])
    out = []
    for r in recs:
        if _record_is_montada(r, counts.get(r.id, 0)):
            continue
        lst = rid_to_list.get(r.id)
        out.append({"r": r, "list": lst, "list_code": _mont_list_code(lst) if lst else "",
                    "montador": (lst.montador_name if lst else "") or ""})
    out.sort(key=lambda d: ((d["r"].map or ""), _mont_splitter_key(d["r"])))
    return out


def _mont_montadas_nao_feitas(f):
    """Caixas marcadas como montadas (mont_done_at) que ainda não foram lançadas pelo splicer."""
    recs = _mont_pend_records_query(f).filter(Record.mont_done_at.isnot(None)).all()
    counts = _device_photo_counts([r.id for r in recs])
    return [r for r in recs if not _record_is_lancado(r, counts.get(r.id, 0))]


def _gmaps_link(r):
    if not _has_coords(r):
        return ""
    return f"https://www.google.com/maps/search/?api=1&query={float(r.latitude):.6f},{float(r.longitude):.6f}"


@app.route("/admin/montagem/caixas")
@montagem_view_required
def montagem_caixas():
    f = _mont_pend_filters()
    aba = request.args.get("aba") or "pedidas"
    if aba not in ("pedidas", "montadas"):
        aba = "pedidas"
    pedidas = _mont_pedidas(f)
    montadas = _mont_montadas_nao_feitas(f)
    route = _mont_route(montadas, f["lat"], f["lng"]) if aba == "montadas" else []
    maps_q = _mont_visible_maps()
    if getattr(current_user, "is_admin", False):
        projects = Project.query.order_by(Project.name).all()
    else:
        _pids = {m.project_id for m in maps_q if m.project_id}
        projects = Project.query.filter(Project.id.in_(_pids)).order_by(Project.name).all() if _pids else []
    return render_template(
        "montagem_caixas.html", aba=aba, f=f, pedidas=pedidas, montadas_count=len(montadas),
        route=route, maps=maps_q, projects=projects, fmt_dist=_fmt_dist, gmaps_link=_gmaps_link,
        has_coords=_has_coords,
    )


@app.route("/admin/montagem/caixas/montadas.pdf")
@montagem_view_required
def montagem_caixas_pdf():
    """Relatório PDF: caixas montadas e ainda não feitas, por ordem de proximidade."""
    f = _mont_pend_filters()
    route = _mont_route(_mont_montadas_nao_feitas(f), f["lat"], f["lng"])

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from xml.sax.saxutils import escape as _esc

    C_DARK = rl_colors.HexColor("#111827"); C_GREY = rl_colors.HexColor("#6b7280")
    C_LINE = rl_colors.HexColor("#9ca3af"); C_ALT = rl_colors.HexColor("#f3f4f6")
    BASE = getSampleStyleSheet()["Normal"]

    def PS(name, **kw):
        d = dict(fontName="Helvetica", fontSize=9.5, textColor=C_DARK, leading=12, parent=BASE)
        d.update(kw)
        return ParagraphStyle(name, **d)

    mp = CompanyMap.query.get(f["map_id"]) if f["map_id"] else None
    pr = Project.query.get(f["project_id"]) if f["project_id"] else None
    scope = " · ".join([x for x in [(mp.name if mp else ""), (pr.name if pr else "")] if x]) or "Todos os mapas"
    start_txt = (f"Partida: {f['lat']:.5f}, {f['lng']:.5f}" if f["lat"] is not None and f["lng"] is not None
                 else "Partida: primeira caixa da rota (sem localização informada)")
    now = datetime.utcnow() - _m_timedelta(hours=4)

    W = letter[0] - 24*mm
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=12*mm, rightMargin=12*mm,
                            topMargin=24*mm, bottomMargin=14*mm, title="Caixas montadas a fazer")

    def _page(canv, d):
        canv.saveState()
        canv.setFont("Helvetica-Bold", 16); canv.setFillColor(C_DARK)
        canv.drawString(12*mm, letter[1] - 14*mm, "CAIXAS MONTADAS A FAZER · POR PROXIMIDADE")
        canv.setFont("Helvetica", 9); canv.setFillColor(C_GREY)
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 10*mm, scope[:70])
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 15*mm, f"Página {d.page}")
        canv.setStrokeColor(C_DARK); canv.setLineWidth(1.2)
        canv.line(12*mm, letter[1] - 18*mm, letter[0] - 12*mm, letter[1] - 18*mm)
        canv.setFont("Helvetica", 7.5)
        canv.drawString(12*mm, 8*mm, f"SPLICER · gerado em {now.strftime('%d/%m/%Y %H:%M')} · distâncias em linha reta")
        canv.restoreState()

    S_TH = PS("th", fontName="Helvetica-Bold", fontSize=8.5, textColor=rl_colors.white, alignment=TA_CENTER)
    S_N = PS("n", fontName="Helvetica-Bold", fontSize=12, leading=14, alignment=TA_CENTER)
    S_DEV = PS("d", fontName="Helvetica-Bold", fontSize=11.5, leading=13.5)
    S_TXT = PS("t", fontSize=8.8, leading=10.8)
    S_R = PS("r", fontSize=9, alignment=TA_RIGHT)

    total_mi = max([x["total_mi"] for x in route if x["total_mi"] is not None] or [0])
    story = [Paragraph(f"<b>{len(route)} caixa(s)</b> montadas e ainda não feitas · rota aprox. "
                       f"<b>{_fmt_dist(total_mi)}</b> · {_esc(start_txt)}", PS("i", fontSize=9.5, textColor=C_GREY)),
             Spacer(1, 4*mm)]
    CW = [10*mm, 34*mm, 0, 34*mm, 22*mm, 20*mm]
    CW[2] = W - sum(CW)
    data = [[Paragraph(h, S_TH) for h in ["Nº", "CAIXA", "MAPA / ENDEREÇO", "SPLITTER", "DO ANTERIOR", "ACUM."]]]
    for i, x in enumerate(route, start=1):
        r = x["r"]
        addr = (r.geo_address or "").strip()
        place = f"<b>{_esc(r.map or '')}</b>" + (f"<br/>{_esc(addr)}" if addr else "")
        if not _has_coords(r):
            place += "<br/><font color='#b91c1c'>sem coordenadas</font>"
        mont = f"<br/><font size='7.5' color='#6b7280'>montada {r.mont_done_at.strftime('%d/%m')}" + \
               (f" · {_esc(r.mont_done_by)}" if r.mont_done_by else "") + "</font>" if r.mont_done_at else ""
        data.append([Paragraph(str(i), S_N), Paragraph(_esc(r.device or "") + mont, S_DEV),
                     Paragraph(place, S_TXT), Paragraph(_esc(r.splitter_name or "—"), S_TXT),
                     Paragraph(_fmt_dist(x["step_mi"]), S_R), Paragraph(_fmt_dist(x["total_mi"]), S_R)])
    t = Table(data, colWidths=CW, repeatRows=1)
    ts = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), C_DARK), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.6, C_LINE),
        ("TOPPADDING", (0, 1), (-1, -1), 2.4*mm), ("BOTTOMPADDING", (0, 1), (-1, -1), 2.4*mm),
        ("LEFTPADDING", (0, 0), (-1, -1), 2*mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2*mm),
    ])
    for i in range(2, len(data), 2):
        ts.add("BACKGROUND", (0, i), (-1, i), C_ALT)
    t.setStyle(ts)
    story.append(t)
    if not route:
        story += [Spacer(1, 6*mm), Paragraph("Nenhuma caixa montada pendente de fazer com esses filtros.", S_TXT)]
    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=False,
                     download_name=f"caixas_montadas_a_fazer_{now.strftime('%Y%m%d')}.pdf")



# =====================================================================
# v135 — PEDIDO DE MATERIAL (seleciona caixas no mapa → PDF com splitters e caixas a pedir)
# Só cria a tabela material_request (se não existir). Não altera nenhum dado existente.
# =====================================================================
class MaterialRequest(db.Model):
    __tablename__ = "material_request"
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), nullable=True, index=True)
    map_id = db.Column(db.Integer, nullable=True, index=True)
    map_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True)
    record_ids_json = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="aberto")  # aberto | cancelado
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, nullable=True)
    created_by_name = db.Column(db.String(120), nullable=True)

    def record_ids(self):
        try:
            return [int(x) for x in json.loads(self.record_ids_json or "[]")]
        except Exception:
            return []


with app.app_context():
    try:
        MaterialRequest.__table__.create(bind=db.engine, checkfirst=True)
    except Exception:
        db.session.rollback()


def _mat_code(m) -> str:
    return m.code or f"MAT-{m.id:04d}"


def _mat_split_parts(spl: str):
    """'Tap A 2-4 + 4-8' → ['Tap 2-4', '4-8']; 'DC-5 + 2-Way' → ['DC-5', '2-Way']."""
    spl = (spl or "").strip()
    if not spl:
        return []
    out = []
    for p in re.split(r"\s*\+\s*|\s*/\s*(?=[A-Za-z])|\s*,\s*", spl):
        p = re.sub(r"\s+", " ", p).strip(" -;|")
        if not p:
            continue
        p = re.sub(r"^tap\s+[A-Z]\s+(?=\d)", "Tap ", p, flags=re.I)      # Tap A 4-12 → Tap 4-12
        p = re.sub(r"^tap\b", "Tap", p, flags=re.I)
        p = re.sub(r"(\d)\s*[xX]\s*(\d)", r"\1x\2", p)
        p = re.sub(r"(\d)\s*-\s*(\d)", r"\1-\2", p)
        p = re.sub(r"\bway\b", "Way", p, flags=re.I)
        p = re.sub(r"^dc\b", "DC", p, flags=re.I)
        # 'Tap 2-4 + 4-8' → a segunda peça também é Tap
        if out and out[-1].startswith("Tap ") and re.fullmatch(r"\d+-\d+", p):
            p = "Tap " + p
        out.append(p)
    return out


def _mat_part_sort(name):
    nums = [int(x) for x in re.findall(r"\d+", name)]
    kind = 0 if name.upper().startswith("TAP") else (1 if "DC" in name.upper() else 2)
    return (kind, nums[1] if len(nums) > 1 else (nums[0] if nums else 999), nums, name.upper())


def _mat_summary(recs):
    parts, models, combos = {}, {}, {}
    no_spl = []
    for r in recs:
        model = (getattr(r, "box_model", None) or "").strip() or ((r.type or "OTE").strip() + " (sem modelo)")
        models[model] = models.get(model, 0) + 1
        spl = (r.splitter_name or "").strip()
        if not spl:
            no_spl.append(r)
            continue
        combos[spl] = combos.get(spl, 0) + 1
        for p in _mat_split_parts(spl):
            parts[p] = parts.get(p, 0) + 1
    return {
        "parts": sorted(parts.items(), key=lambda kv: _mat_part_sort(kv[0])),
        "models": sorted(models.items(), key=lambda kv: (-kv[1], kv[0])),
        "combos": sorted(combos.items(), key=lambda kv: (-kv[1], kv[0])),
        "no_splitter": no_spl,
        "boxes": len(recs),
        "parts_total": sum(parts.values()),
    }


@app.route("/api/maps/<int:map_id>/material", methods=["POST"])
@admin_required
def api_map_material_create(map_id):
    mp = CompanyMap.query.get_or_404(map_id)
    payload = request.get_json(silent=True) or {}
    try:
        ids = list({int(x) for x in (payload.get("record_ids") or [])})
    except Exception:
        return jsonify({"ok": False, "error": "Seleção inválida."}), 400
    if not ids:
        return jsonify({"ok": False, "error": "Selecione pelo menos uma caixa."}), 400
    q = Record.query.filter(Record.id.in_(ids), Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = q.all()
    if not recs:
        return jsonify({"ok": False, "error": "Nenhuma caixa válida deste mapa."}), 400
    recs.sort(key=_mont_splitter_key)
    m = MaterialRequest(map_id=mp.id, map_name=mp.name, company=mp.company, project_id=mp.project_id,
                        record_ids_json=json.dumps([r.id for r in recs]),
                        notes=(str(payload.get("notes") or "").strip()[:500] or None),
                        status="aberto", created_at=datetime.utcnow(), created_by=current_user.id,
                        created_by_name=(getattr(current_user, "splicer_name", None) or current_user.username))
    db.session.add(m)
    db.session.flush()
    m.code = f"MAT-{m.id:04d}"
    db.session.commit()
    s = _mat_summary(recs)
    return jsonify({"ok": True, "id": m.id, "code": m.code, "count": len(recs),
                    "parts": s["parts"], "models": s["models"], "no_splitter": len(s["no_splitter"]),
                    "pdf": url_for("material_request_pdf", mid=m.id)})


@app.route("/api/maps/<int:map_id>/material/list")
@admin_required
def api_map_material_list(map_id):
    rows = MaterialRequest.query.filter(MaterialRequest.map_id == map_id, MaterialRequest.status != "cancelado") \
        .order_by(MaterialRequest.id.desc()).limit(15).all()
    return jsonify({"ok": True, "items": [{"id": m.id, "code": _mat_code(m), "count": len(m.record_ids()),
                                           "date": (m.created_at or datetime.utcnow()).strftime("%d/%m"),
                                           "pdf": url_for("material_request_pdf", mid=m.id)} for m in rows]})


@app.route("/material/<int:mid>/cancelar", methods=["POST"])
@admin_required
def material_request_cancel(mid):
    m = MaterialRequest.query.get_or_404(mid)
    m.status = "cancelado"
    db.session.commit()
    flash(f"Pedido de material {_mat_code(m)} cancelado.", "success")
    return redirect(_safe_next(request.args.get("next")) or url_for("montagem_admin") + "#material")


def _material_requests_recent(limit=30):
    return MaterialRequest.query.filter(MaterialRequest.status != "cancelado") \
        .order_by(MaterialRequest.id.desc()).limit(limit).all()


@app.route("/material/<int:mid>/pdf")
@admin_required
def material_request_pdf(mid):
    m = MaterialRequest.query.get_or_404(mid)
    ids = m.record_ids()
    recs = Record.query.filter(Record.id.in_(ids)).all() if ids else []
    recs.sort(key=_mont_splitter_key)
    s = _mat_summary(recs)
    code = _mat_code(m)
    pr = Project.query.get(m.project_id) if m.project_id else None

    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors as rl_colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from xml.sax.saxutils import escape as _esc

    C_DARK = rl_colors.HexColor("#111827"); C_GREY = rl_colors.HexColor("#6b7280")
    C_LINE = rl_colors.HexColor("#9ca3af"); C_ALT = rl_colors.HexColor("#f3f4f6")
    C_HL = rl_colors.HexColor("#fde68a")
    BASE = getSampleStyleSheet()["Normal"]

    def PS(name, **kw):
        d = dict(fontName="Helvetica", fontSize=9.5, textColor=C_DARK, leading=12, parent=BASE)
        d.update(kw)
        return ParagraphStyle(name, **d)

    S_H = PS("h", fontName="Helvetica-Bold", fontSize=12, leading=15, spaceBefore=4, spaceAfter=4, keepWithNext=1)
    S_TH = PS("th", fontName="Helvetica-Bold", fontSize=8.5, textColor=rl_colors.white)
    S_THC = PS("thc", fontName="Helvetica-Bold", fontSize=8.5, textColor=rl_colors.white, alignment=TA_CENTER)
    S_TXT = PS("t", fontSize=9.5)
    S_BIG = PS("b", fontName="Helvetica-Bold", fontSize=11.5, leading=14)
    S_QTY = PS("q", fontName="Helvetica-Bold", fontSize=13, leading=15, alignment=TA_CENTER)
    S_SM = PS("sm", fontSize=8.5, leading=10.5, textColor=C_GREY)

    W = letter[0] - 24*mm
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=12*mm, rightMargin=12*mm,
                            topMargin=24*mm, bottomMargin=14*mm, title=f"Pedido de material {code}")
    created = (m.created_at or datetime.utcnow()) - _m_timedelta(hours=4)

    def _page(canv, d):
        canv.saveState()
        canv.setFont("Helvetica-Bold", 18); canv.setFillColor(C_DARK)
        canv.drawString(12*mm, letter[1] - 14*mm, f"PEDIDO DE MATERIAL {code}")
        canv.setFont("Helvetica", 9); canv.setFillColor(C_GREY)
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 10*mm, f"MAPA {m.map_name or ''}")
        canv.drawRightString(letter[0] - 12*mm, letter[1] - 15*mm, f"Página {d.page}")
        canv.setStrokeColor(C_DARK); canv.setLineWidth(1.2)
        canv.line(12*mm, letter[1] - 18*mm, letter[0] - 12*mm, letter[1] - 18*mm)
        canv.setFont("Helvetica", 7.5)
        canv.drawString(12*mm, 8*mm, f"SPLICER · {code} · {created.strftime('%d/%m/%Y %H:%M')} · {m.created_by_name or ''}")
        canv.restoreState()

    def _table(header, rows, widths, center_cols=(), total=None):
        data = [[Paragraph(h, S_THC if i in center_cols else S_TH) for i, h in enumerate(header)]] + rows
        if total:
            data.append(total)
        t = Table(data, colWidths=widths, repeatRows=1)
        ts = TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), C_DARK), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.6, C_LINE),
            ("TOPPADDING", (0, 1), (-1, -1), 2.2*mm), ("BOTTOMPADDING", (0, 1), (-1, -1), 2.2*mm),
            ("LEFTPADDING", (0, 0), (-1, -1), 2*mm), ("RIGHTPADDING", (0, 0), (-1, -1), 2*mm),
        ])
        for i in range(2, len(data), 2):
            ts.add("BACKGROUND", (0, i), (-1, i), C_ALT)
        if total:
            ts.add("BACKGROUND", (0, len(data) - 1), (-1, len(data) - 1), C_HL)
        t.setStyle(ts)
        return t

    story = []
    info = Table([[
        Paragraph(f"<b>Projeto:</b> {_esc((pr.name if pr else '') or '—')} · {_esc(m.company or '')}", S_TXT),
        Paragraph(f"<b>Caixas:</b> {s['boxes']}", S_TXT),
        Paragraph(f"<b>Data:</b> {created.strftime('%d/%m/%Y')}", S_TXT),
    ]], colWidths=[W*0.56, W*0.2, W*0.24])
    info.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [info]
    if m.notes:
        story += [Spacer(1, 2*mm), Paragraph(f"<b>Obs.:</b> {_esc(m.notes)}", S_TXT)]
    story += [Spacer(1, 5*mm)]

    # 1) Splitters (peças)
    story.append(Paragraph("1. SPLITTERS A PEDIR", S_H))
    if s["parts"]:
        rows = [[Paragraph(_esc(n), S_BIG), Paragraph(str(q), S_QTY)] for n, q in s["parts"]]
        story.append(_table(["SPLITTER", "QTD"], rows, [W - 30*mm, 30*mm], center_cols=(1,),
                            total=[Paragraph("<b>TOTAL DE SPLITTERS</b>", S_TXT), Paragraph(str(s["parts_total"]), S_QTY)]))
    else:
        story.append(Paragraph("Nenhuma caixa selecionada tem splitter cadastrado.", S_TXT))
    if s["no_splitter"]:
        story += [Spacer(1, 2*mm), Paragraph(
            f"<font color='#b91c1c'><b>Atenção:</b> {len(s['no_splitter'])} caixa(s) sem splitter cadastrado: "
            + _esc(", ".join((r.device or "?") for r in s["no_splitter"][:60]))
            + (" ..." if len(s["no_splitter"]) > 60 else "") + "</font>", S_SM)]
    story += [Spacer(1, 5*mm)]

    # 2) Caixas por modelo
    story.append(Paragraph("2. CAIXAS A PEDIR (POR MODELO)", S_H))
    rows = [[Paragraph(_esc(n), S_BIG), Paragraph(str(q), S_QTY)] for n, q in s["models"]]
    story.append(_table(["MODELO DA CAIXA", "QTD"], rows, [W - 30*mm, 30*mm], center_cols=(1,),
                        total=[Paragraph("<b>TOTAL DE CAIXAS</b>", S_TXT), Paragraph(str(s["boxes"]), S_QTY)]))
    story += [Spacer(1, 5*mm)]

    # 3) Combinações (como vai em cada caixa)
    if s["combos"]:
        story.append(Paragraph("3. CONFIGURAÇÃO POR CAIXA (SPLITTER COMPLETO)", S_H))
        rows = [[Paragraph(_esc(n), S_TXT), Paragraph(str(q), S_QTY)] for n, q in s["combos"]]
        story.append(_table(["SPLITTER DA CAIXA", "CAIXAS"], rows, [W - 30*mm, 30*mm], center_cols=(1,)))
        story += [Spacer(1, 5*mm)]

    # 4) Lista das caixas
    story.append(Paragraph("4. LISTA DAS CAIXAS", S_H))
    rows = []
    for n, r in enumerate(recs, start=1):
        model = (getattr(r, "box_model", None) or "").strip() or (r.type or "OTE")
        rows.append([Paragraph(str(n), S_TXT), Paragraph(f"<b>{_esc(r.device or '')}</b>", S_TXT),
                     Paragraph(_esc(model), S_TXT), Paragraph(_esc(r.splitter_name or "—"), S_TXT),
                     Paragraph(_esc(r.pon_name or ""), S_TXT)])
    CW = [10*mm, 34*mm, 44*mm, 0, 24*mm]
    CW[3] = W - sum(CW)
    story.append(_table(["Nº", "CAIXA", "MODELO", "SPLITTER", "PON"], rows, CW))

    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    buf.seek(0)
    return send_file(buf, mimetype="application/pdf", as_attachment=False,
                     download_name=f"pedido_material_{code}_{(m.map_name or '').replace(' ', '_')}.pdf")


@app.route('/__version')
def __version__():
    return 'PHOTO-REMOVE-V49 2026-02-12'
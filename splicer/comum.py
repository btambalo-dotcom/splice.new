"""Funções usadas por mais de uma tela: preços, permissões, histórico, mapas e regras de acesso."""
import os
import json
import io
import threading
import time
import traceback
import re
import base64
import requests
import uuid
import boto3
from flask import request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from datetime import datetime, date, timedelta
from sqlalchemy import case, or_
from werkzeug.utils import secure_filename
from io import BytesIO
from PIL import Image, ImageOps
from functools import wraps
from botocore.client import Config as BotoConfig
from .base import _static_hash, app, db, login_manager
from .modelos import (
    AuditLog, CompanyConfig, CompanyMap, ConsAccess, DeviceType, MontagemEntry, PhotoHash, Project,
    RecordPhoto, SpliceTier, SystemConfig, User,
)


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

# --------- v209: visual novo / antigo (escolha por aparelho, em cookie) ---------
def _ui_novo() -> bool:
    return request.cookies.get("visual") == "novo"


@app.context_processor
def _inject_visual():
    return {"ui_novo": _ui_novo(), "ui_escolha": request.cookies.get("visual") or "novo",
            "foto_lado": int(os.environ.get("UPLOAD_IMAGE_MAX_SIDE", "1600")),
            "ui_tema": "dark" if request.cookies.get("tema") == "escuro" else "light"}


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

def _pdf_safe(text) -> str:
    """Converte texto para ASCII removendo acentos — necessário para fontes Arial/Helvetica no fpdf2."""
    if not text:
        return ""
    import unicodedata as _ud
    nfd = _ud.normalize("NFD", str(text))
    return nfd.encode("ascii", "ignore").decode("ascii")


def _current_user_company_name():
    """Devolve o nome da empresa do usuário logado (compatível com versões antigas)."""
    return getattr(current_user, "company_name", None) or getattr(current_user, "company", None)


def _same_company(a, b) -> bool:
    n = lambda x: " ".join((x or "").replace("\xa0", " ").split()).casefold()
    return bool(n(a)) and n(a) == n(b)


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


def _is_loc_map(company, map_name) -> bool:
    return ((company or "").strip().upper(), (map_name or "").strip().upper()) in _LOC_MAPS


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

# =====================================================================
# v122 — MONTADOR (montagem de caixas, pago por caixa montada)
# =====================================================================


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


def _montador_display(u) -> str:
    return (getattr(u, "splicer_name", None) or getattr(u, "username", None) or "?").strip()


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


def _mont_list_code(lst) -> str:
    return lst.code or f"M-{lst.id:04d}"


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


def _record_is_lancado(r, n_device_photos=0) -> bool:
    """Caixa já FEITA pelo splicer (lançada): tem fusões/valor/ribbon, splicer real ou foto de lançamento."""
    if int(r.splices or 0) > 0 or float(r.total_usd or 0) > 0 or int(getattr(r, "ribbon_count", None) or 0) > 0:
        return True
    sp = (r.splicer or "").strip().upper()
    if sp and sp != "ADMIN":
        return True
    return int(n_device_photos or 0) > 0

"""Início do sistema: cria o app, liga o banco, arquivos fixos (js/css), fotos e Cloudflare R2."""
import os
import json
from flask import Flask, request
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from sqlalchemy import text as _sql_text


# --------- App & DB setup ---------
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask("app", root_path=RAIZ, instance_path=os.path.join(RAIZ, "instance"))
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

login_manager = LoginManager(app)
login_manager.login_view = "login"

# --- Performance: ensure important DB indexes exist (idempotent) ---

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
_LOGIN_MAX_PAIR, _LOGIN_MAX_IP, _LOGIN_MAX_USER = 8, 40, 60

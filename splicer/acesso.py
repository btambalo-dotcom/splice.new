"""Login, usuários, histórico de acesso, escolha do visual e arquivos do app de celular."""
import os
import urllib.parse
import urllib.request
import threading
import time
from flask import render_template, request, redirect, url_for, flash, send_file, abort, make_response, jsonify
from flask_login import login_user, logout_user, login_required, current_user
from datetime import datetime, timedelta
from .base import _LOGIN_MAX_IP, _LOGIN_MAX_PAIR, _LOGIN_MAX_USER, app, db
from .modelos import (
    AuditLog, CompanyConfig, CompanyMap, ConsAccess, MontagemEntry, SplicerPricingAssignment, User,
)
from .comum import _audit, _safe_next, admin_required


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


# --------- Login ---------
# v207 — limite de tentativas (memória: o Render roda 1 processo só)
_LOGIN_WINDOW = 15 * 60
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
@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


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
    try:
        db.session.delete(user)
        db.session.commit()
    except Exception:   # v216: tem payroll, despesa ou outro histórico ligado a ele
        db.session.rollback()
        flash("Este usuário tem histórico (payroll ou despesas) e não pode ser removido. Desative o acesso dele em vez de remover.", "warning")
        return redirect(url_for("manage_users"))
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


@app.route('/__version')
def __version__():
    return 'PHOTO-REMOVE-V49 2026-02-12'

"""Montagem de caixas: montador, listas, material e relatórios."""
import os
import json
import io
import re
import base64
import requests
import math as _mmath
from flask import render_template, request, redirect, url_for, flash, send_file, abort, session, jsonify
from flask_login import login_required, current_user
from datetime import datetime, date, timedelta as _m_timedelta
from sqlalchemy import or_
from functools import wraps
from .base import app, db
from .modelos import (
    CompanyMap, MaterialRequest, MontagemEntry, MontagemList, MontagemListPhoto, Payroll, Project, Record,
    User,
)
from .comum import (
    _MONTADOR_ALLOWED_ENDPOINTS, _build_montagem_pdf, _device_photo_counts, _mont_list_code,
    _mont_prepare_image, _montador_display, _montagem_query, _record_is_lancado, _record_is_montada,
    _safe_next, admin_required,
)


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

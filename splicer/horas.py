"""Lançamento de horas."""
from flask import render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user
from datetime import datetime, timedelta
from .base import app, db
from .modelos import CompanyMap, HourRecord, HourlyRate, Project, Record, User
from .comum import admin_required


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

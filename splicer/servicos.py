"""Códigos de serviço e relatórios de serviço, Summit e produção."""
import os
import requests
from flask import render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from datetime import datetime, date
from .base import app, db
from .modelos import CompanyMap, Project, Record, ServiceCode, ServiceEntry
from .comum import _hide_people, admin_required, ensure_map_access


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
        app.root_path, "static", "templates", "service_report_template.xlsx"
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
        app.root_path, "static", "templates", "service_report_template.xlsx"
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

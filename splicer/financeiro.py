"""Invoices, payroll, despesas, preços por splicer e relatório do dono."""
import json
from flask import render_template, request, redirect, url_for, flash, send_file, abort, jsonify
from flask_login import login_required, current_user
from datetime import datetime, date, timedelta
from sqlalchemy import or_, func
from fpdf import FPDF
from io import BytesIO
from .base import app, db
from .modelos import (
    CompanyConfig, DeviceType, Expense, HourRecord, Invoice, MontagemEntry, Payroll, Project, Record,
    SplicerPricing, SplicerPricingAssignment, SystemConfig, User,
)
from .comum import (
    _best_tier_for, _build_montagem_pdf, _montador_display, _montagem_query, _pdf_safe, admin_required,
    compute_billing_codes,
)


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

"""Configurações: empresas, projetos, preços, dispositivos e acesso aos mapas."""
import json
from flask import render_template, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from sqlalchemy import or_
from .base import app, db
from .modelos import (
    CompanyConfig, CompanyMap, DeviceType, HourRecord, HourlyRate, Invoice, Payroll, Project, Record,
    RecordPhoto, ServiceCode, ServiceEntry, SpliceTier, SplicerPricing, SystemConfig, User,
)
from .comum import _safe_next, admin_required, compute_billing_codes, ensure_map_access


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

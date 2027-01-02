"""Início, tela Produção e exportações dela (PDF, Excel, fotos em zip)."""
import zipfile
import re
from flask import render_template, request, redirect, url_for, flash, send_file, current_app
from flask_login import login_required, current_user
from datetime import datetime, date, timedelta
from sqlalchemy import case, or_, func
from sqlalchemy.orm import selectinload
from fpdf import FPDF
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, Border, Side
from .base import app, db
from .modelos import (
    CompanyConfig, CompanyMap, FiberFlag, HourRecord, Invoice, Payroll, Record, RecordPhoto, User,
)
from .comum import (
    _current_user_company_name, _hide_people, _hoje_local, _pdf_safe, _same_company, _ui_novo, r2_get_bytes,
)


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

"""Mapas: pins, subidas, testes, importações, cabos e fibras erradas."""
import os
import json
import urllib.parse
import urllib.request
import io
import zipfile
import csv
import re
import xml.etree.ElementTree as ET
from flask import render_template, request, redirect, url_for, flash, send_file, abort, make_response, jsonify
from flask_login import login_required, current_user
from datetime import datetime
from sqlalchemy import or_, func
from sqlalchemy.orm import selectinload
from fpdf import FPDF
from io import BytesIO
from .base import app, db
from .modelos import CableSegment, CompanyMap, FiberFlag, MontagemList, Record, RecordPhoto, SystemConfig
from .comum import (
    _cons_allowed_map_ids, _current_user_company_name, _dev_norm, _dev_norm_sql, _hide_people,
    _is_construcao_only, _mont_list_code, _record_is_lancado, _record_is_montada, admin_required,
    compute_prices, enqueue_r2_upload, ensure_map_access, process_uploaded_photo, r2_enabled,
    r2_key_for_record_photo, resolve_included_override,
)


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

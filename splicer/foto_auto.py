"""Foto Auto: lançamento lendo as fotos com IA."""
import json
import re
from flask import render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from datetime import datetime
from .base import app, db
from .modelos import CompanyMap, Record
from .comum import (
    _dev_norm, _dev_norm_sql, _is_loc_map, _parse_photo_datetime, _photo_is_duplicate,
    _process_photo_result, _save_photo_to_record, classify_photo_with_ai, compute_billing_codes,
    compute_prices, device_is_ribbon, resolve_included_override,
)


# ─────────────────────────────────────────────────────────────
#  HELPERS compartilhados — Auto Photo
# ─────────────────────────────────────────────────────────────


def _parse_gps_str(gps_str):
    """Converte string GPS do Claude para (lat, lon) floats.

    Suporta formatos:
      "38.811911,-82.216242"          → lat=38.811911 lon=-82.216242
      "38.811911°N, 82.216242°W"      → lat=38.811911 lon=-82.216242
      "28.800409N, 81.635749W"        → lat=28.800409 lon=-81.635749
      "38.811911, -82.216242"         → lat=38.811911 lon=-82.216242
    """
    import re as _re
    if not gps_str:
        return None, None
    s = gps_str.strip()
    # Tenta extrair com regex: dois números com direções opcionais
    pat = _re.compile(
        r'([+-]?\d+\.?\d*)\s*°?\s*([NSns])?\s*[,\s]+\s*([+-]?\d+\.?\d*)\s*°?\s*([EWew])?'
    )
    m = pat.search(s)
    if not m:
        return None, None
    lat = float(m.group(1))
    lat_dir = (m.group(2) or '').upper()
    lon = float(m.group(3))
    lon_dir = (m.group(4) or '').upper()
    if lat_dir == 'S':
        lat = -abs(lat)
    if lon_dir == 'W':
        lon = -abs(lon)
    # Garante que lon negativo se já vier negativo no string
    return lat, lon
_LOC_RADIUS_M = 40.0


def _splitter_key(name):
    """'SBNG_007_FDH_006 OLT08_88P_1S' / 'OLT 88P 1S' → '88P_1S'. None se não achar."""
    m = re.search(r"(\d{1,3})\s*P[\s_\-]*(\d{1,2})\s*S(?![A-Z]*\d)", str(name or "").upper())
    return f"{int(m.group(1))}P_{int(m.group(2))}S" if m else None


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    import math
    dy = (lat1 - lat2) * 111320.0
    dx = (lon1 - lon2) * 111320.0 * math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot(dx, dy)


def _resolve_loc_record(device_name, gps_str, map_name, company, project_id):
    """Acha a caixa por splitter + local. Retorna (rec, nome_para_criar, lat, lon, erro)."""
    key = _splitter_key(device_name)
    if not key:
        return None, None, None, None, f"Não consegui ler o splitter no carimbo ('{device_name}'). Lance esta foto manualmente."
    lat = lon = None
    try:
        lat, lon = _parse_gps_str((gps_str or "").strip())
    except Exception:
        lat = lon = None
    if lat is None or lon is None:
        return None, None, None, None, f"Sem GPS legível no carimbo de '{device_name}'. Neste mapa o local é obrigatório."
    recs = [r for r in Record.query.filter(Record.map == map_name, Record.company == company,
                                           Record.project_id == project_id).order_by(Record.id.asc()).all()
            if key in {_splitter_key(x) for x in (r.device or "").split(" / ")}]
    near = sorted(((_dist_m(lat, lon, r.latitude, r.longitude), r.id, r) for r in recs
                   if r.latitude is not None and r.longitude is not None), key=lambda t: t[:2])
    if near and near[0][0] <= _LOC_RADIUS_M:
        return near[0][2], None, lat, lon, None
    # caixa nova: se o nome já existe em outro local, numera para não confundir com a outra
    name, n = device_name.strip()[:110], 2
    used = {_dev_norm(d) for (d,) in db.session.query(Record.device).filter(
        Record.map == map_name, Record.company == company).all()}
    base = name
    while _dev_norm(name) in used:
        name = f"{base} - {n}"
        n += 1
    return None, name, lat, lon, None


def _find_record_by_name(device_name, map_name, company):
    """Localiza Record pelo nome do device no mapa (ignora maiúsc./hífen/espaço)."""
    rec = Record.query.filter(
        Record.map == map_name,
        Record.company == company,
        db.func.lower(db.func.trim(Record.device)) == device_name.strip().lower(),
    ).order_by(Record.id.asc()).first()
    if not rec and _dev_norm(device_name):
        # v125: CC13120 x CC-13120 → mesmo dispositivo. Prefere o que já tem lançamento.
        cands = Record.query.filter(
            Record.map == map_name,
            Record.company == company,
            _dev_norm_sql(Record.device) == _dev_norm(device_name),
        ).order_by(Record.id.asc()).all()
        if cands:
            launched = [c for c in cands if (c.splicer or "").strip() or int(c.splices or 0) > 0]
            rec = (launched or cands)[0]
    if not rec:
        rec = Record.query.filter(
            Record.map == map_name,
            Record.company == company,
            db.func.lower(Record.device).contains(device_name.strip().lower()),
        ).order_by(Record.id.asc()).first()
    return rec


# ─────────────────────────────────────────────────────────────
#  AUTO PHOTO LAUNCH — lançamento automático via foto do mapa
# ─────────────────────────────────────────────────────────────
@app.route("/api/maps/<int:map_id>/auto-photo-launch", methods=["POST"])
@login_required
def auto_photo_launch(map_id):
    """Recebe uma ou mais fotos Timemark do mapa e faz lançamento automático.

    Detecta automaticamente o tipo de cada foto:
      splice  → lança produção (splices, ft_in, ft_out, map_role)
      test    → registra teste (power_dbm, power_uw) — múltiplas fotos acumulam
      placed  → marca dispositivo como subido
      3. Atualiza o record com os dados extraídos (splices, ft_in, ft_out, map_role, preços)
      4. Salva a foto no record
      5. Retorna JSON com resultado por foto

    Não exige que o splicer preencha nada — 100% automático.
    """
    mp = CompanyMap.query.get_or_404(map_id)

    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        return jsonify({"ok": False, "error": "Dono de empresa não pode lançar produção."}), 403

    photos = [p for p in request.files.getlist("photos") if getattr(p, "filename", None)]
    if not photos:
        return jsonify({"ok": False, "error": "Nenhuma foto enviada."}), 400

    results = []
    company = mp.company
    project_id = mp.project_id
    map_name = mp.name
    splicer_name = getattr(current_user, "splicer_name", None) or current_user.username

    for photo_file in photos:
        fname = photo_file.filename or "foto.jpg"
        try:
            raw_bytes = photo_file.read()
        except Exception as e:
            results.append({"file": fname, "ok": False, "error": f"Erro ao ler arquivo: {e}"})
            continue

        # 1. Claude classifica e extrai dados da foto
        photo_type, parsed, ai_error = classify_photo_with_ai(raw_bytes, stamp_only=_is_loc_map(company, map_name))
        print(f"[AUTO-PHOTO] type={photo_type} device={parsed.get('device_name')} error={ai_error}", flush=True)

        if ai_error:
            results.append({"file": fname, "ok": False, "error": ai_error})
            continue
        if photo_type == "unknown":
            # Trata como placed sem device — não bloqueia o lote
            results.append({"file": fname, "ok": False, "error": "Tipo de foto não reconhecido."})
            continue

        device_name = parsed.get("device_name") or ""
        if not device_name:
            results.append({"file": fname, "ok": False, "error": "Claude não identificou o dispositivo."})
            continue

        # 2. Localiza o Record no banco
        if _is_loc_map(company, map_name):
            rec, _new_name, _lat, _lon, _err = _resolve_loc_record(
                device_name, parsed.get("gps"), map_name, company, project_id)
            if _err:
                results.append({"file": fname, "ok": False, "error": _err})
                continue
            if rec is None and mp.photo_create_enabled and photo_type in ("splice", "placed"):
                # cria a caixa sem valor; o preço entra quando chega a foto da caixa aberta
                rec = Record(map=map_name, device=_new_name, type="OTE", company=company, project_id=project_id,
                             splicer="", splices=0, latitude=_lat, longitude=_lon, created_date=None)
                db.session.add(rec)
                db.session.flush()
                print(f"[AUTO-PHOTO] v206 nova caixa por local: {_new_name} {_lat},{_lon}", flush=True)
            elif rec is None:
                results.append({"file": fname, "ok": False,
                                "error": f"'{device_name}' não tem caixa lançada neste local. Lance a caixa antes do teste."})
                continue
        else:
            rec = _find_record_by_name(device_name, map_name, company)

        # Verifica duplicação por hash da foto (evita lançar a mesma foto duas vezes)
        if rec:
            # v147 — antes comparava o arquivo enviado com o arquivo já otimizado (nunca batia)
            if _photo_is_duplicate(rec, raw_bytes, photo_file.content_type or "image/jpeg"):
                results.append({
                    "file": fname, "ok": False, "duplicate": True,
                    "error": f"Foto já lançada anteriormente para '{device_name}'. Ignorado."
                })
                continue

        if not rec:
            # Se o mapa tem photo_create_enabled e a foto é splice box → cria o device
            if mp.photo_create_enabled and photo_type == "splice":
                gps_str = (parsed.get("gps") or "").strip()
                lat, lon = None, None
                if gps_str:
                    try:
                        lat, lon = _parse_gps_str(gps_str)
                        if lat is None:
                            raise ValueError('GPS inválido')
                    except Exception:
                        pass

                map_role = (parsed.get("map_role") or "PONTA").strip().upper()
                splices_val = parsed.get("splices") or 0
                ft_in  = (str(parsed.get("ft_in") or "")).strip() or None
                ft_out = (str(parsed.get("ft_out") or "")).strip() or None
                if map_role == "PONTA":
                    ft_out = None
                # Detecta CAN ou OTE pela foto
                photo_device_type = (parsed.get("device_type") or "OTE").strip().upper()
                auto_type = "CAN" if photo_device_type == "CAN" else "OTE"

                # Fusões: só se confirmadas (etiqueta numerada visível na foto)
                auto_splices_confirmed = bool(parsed.get('splices_confirmed', False))
                auto_splices = int(parsed.get('splices') or 0) if auto_splices_confirmed else 0
                # MEIO/PONTA só vale no preço se o mapa tiver essa regra ligada
                price_role = map_role if bool(getattr(mp, "mid_end_enabled", False)) else None

                # Calcula preços com a tabela do PROJETO do mapa (project_id = mp.project_id)
                included_override, included_applied, _ = resolve_included_override(
                    company=company, project_id=project_id,
                    map_obj=mp, map_val=map_name, map_role=map_role,
                )
                is_rib, _ = device_is_ribbon(auto_type, company, project_id)
                # Antes cobrava as fusões lidas mesmo sem confirmação, mas gravava 0 fusões.
                price_splices, price_device, total = compute_prices(
                    splices=auto_splices, device_name=auto_type, company=company,
                    project_id=project_id, included_override=included_override,
                    map_role=price_role, ribbon_count=None,
                )
                _bcodes = compute_billing_codes(
                    auto_splices, auto_type, company, project_id,
                    map_role=price_role, ribbon_count=None,
                )

                # Data do novo device = data da foto
                auto_photo_dt = _parse_photo_datetime(parsed.get('photo_datetime'))

                rec = Record(
                    map=map_name,
                    device=device_name,
                    type=auto_type,
                    company=company,
                    project_id=project_id,
                    splicer=splicer_name,
                    map_role=map_role,
                    splices=auto_splices,
                    ft_in=ft_in,
                    ft_out=ft_out,
                    latitude=lat,
                    longitude=lon,
                    price_splices_usd=price_splices,
                    price_device_usd=price_device,
                    total_usd=total,
                    billing_codes_json=json.dumps(_bcodes, ensure_ascii=False) if _bcodes else None,
                    included_splices_applied=included_applied,
                    created_date=auto_photo_dt or datetime.utcnow(),
                )
                db.session.add(rec)
                db.session.flush()
                print(f"[AUTO-PHOTO] Criado novo device: {device_name} lat={lat} lon={lon}", flush=True)

                _save_photo_to_record(rec, raw_bytes, fname, photo_file.content_type or "image/jpeg")
                db.session.commit()

                results.append({
                    "file": fname, "ok": True, "action": "created",
                    "device": device_name, "map_name": map_name,
                    "map_role": map_role, "splices": splices_val,
                    "ft_in": ft_in, "ft_out": ft_out,
                    "lat": lat, "lon": lon, "record_id": rec.id,
                })
                continue
            else:
                available = [r.device for r in Record.query.filter(
                    Record.map == map_name, Record.company == company
                ).limit(10).all()]
                print(f"[AUTO-PHOTO] Devices disponíveis: {available}", flush=True)
                msg = f"'{device_name}' não encontrado no mapa '{map_name}'."
                if not mp.photo_create_enabled:
                    msg += " (Auto-criação desativada neste mapa)"
                elif photo_type != "splice":
                    msg += " (Auto-criação só funciona com foto de splice box)"
                results.append({"file": fname, "ok": False, "error": msg})
                continue

        # 3. Processa conforme tipo
        result = _process_photo_result(
            rec, raw_bytes, fname, photo_file.content_type or "image/jpeg",
            photo_type, parsed, splicer_name, company, project_id, map_name,
        )
        results.append(result)

    all_ok = all(r["ok"] for r in results)
    return jsonify({"ok": all_ok, "results": results})


# ─────────────────────────────────────────────────────────────
#  FOTO AUTOMÁTICO GLOBAL — sem precisar abrir mapa
# ─────────────────────────────────────────────────────────────

@app.route("/auto-photo")
@login_required
def auto_photo_page():
    """Tela dedicada de lançamento automático por foto (acessível da navbar)."""
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Dono de empresa só pode visualizar.", "danger")
        return redirect(url_for("index"))
    return render_template("auto_photo.html")


@app.route("/api/auto-photo-global-launch", methods=["POST"])
@login_required
def auto_photo_global_launch():
    """Recebe fotos Timemark e lança produção automaticamente.

    Fluxo por foto:
      1. Claude lê: device_name, splices, map_role, ft_in, ft_out, gps
      2. GPS da foto é comparado com latitude/longitude de todos os Records
         para encontrar o dispositivo mais próximo (match por nome + proximidade)
      3. Se o nome do dispositivo bater com algum Record perto do GPS → lança
      4. Fallback: busca só pelo nome do dispositivo sem filtro GPS
    """
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        return jsonify({"ok": False, "error": "Sem permissão."}), 403

    photos = [p for p in request.files.getlist("photos") if getattr(p, "filename", None)]
    if not photos:
        return jsonify({"ok": False, "error": "Nenhuma foto enviada."}), 400

    splicer_name = getattr(current_user, "splicer_name", None) or current_user.username
    user_company = getattr(current_user, "company_name", None) or getattr(current_user, "default_company", None)

    def haversine_m(lat1, lon1, lat2, lon2):
        """Distância em metros entre dois pontos GPS."""
        import math
        R = 6_371_000
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlam = math.radians(lon2 - lon1)
        a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlam/2)**2
        return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    results = []

    for photo_file in photos:
        fname = photo_file.filename or "foto.jpg"
        try:
            raw_bytes = photo_file.read()
        except Exception as e:
            results.append({"file": fname, "ok": False, "error": f"Erro ao ler arquivo: {e}"})
            continue

        # 1. Claude classifica e extrai dados da foto
        photo_type, parsed, ai_error = classify_photo_with_ai(raw_bytes)
        print(f"[AUTO-PHOTO-GLOBAL] type={photo_type} device={parsed.get('device_name')} error={ai_error}", flush=True)

        if ai_error:
            results.append({"file": fname, "ok": False, "error": ai_error})
            continue
        if photo_type == "unknown":
            # Trata como placed sem device — não bloqueia o lote
            results.append({"file": fname, "ok": False, "error": "Tipo de foto não reconhecido."})
            continue

        device_name = parsed.get("device_name") or ""
        gps_str     = (parsed.get("gps") or "").strip()

        # 2. Localiza Record pelo nome + GPS
        rec = None
        gps_distance_m = None
        photo_lat = photo_lon = None

        if gps_str:
            try:
                photo_lat, photo_lon = _parse_gps_str(gps_str)
                if photo_lat is None:
                    raise ValueError('GPS inválido')
            except Exception:
                pass

        if not device_name:
            results.append({"file": fname, "ok": False, "error": "Claude não identificou o dispositivo."})
            continue

        # Busca por nome (case-insensitive)
        q = Record.query.filter(db.func.lower(db.func.trim(Record.device)) == device_name.strip().lower())
        if user_company:
            q = q.filter(Record.company == user_company)
        candidates = q.all()

        if not candidates and _dev_norm(device_name):
            # v125: CC13120 x CC-13120
            qn = Record.query.filter(_dev_norm_sql(Record.device) == _dev_norm(device_name))
            if user_company:
                qn = qn.filter(Record.company == user_company)
            candidates = qn.all()

        if not candidates:
            # fallback contains
            q2 = Record.query.filter(db.func.lower(Record.device).contains(device_name.strip().lower()))
            if user_company:
                q2 = q2.filter(Record.company == user_company)
            candidates = q2.all()

        if candidates and photo_lat is not None:
            with_coords = [(r, haversine_m(photo_lat, photo_lon, r.latitude, r.longitude))
                           for r in candidates if r.latitude is not None and r.longitude is not None]
            if with_coords:
                with_coords.sort(key=lambda x: x[1])
                rec, gps_distance_m = with_coords[0][0], round(with_coords[0][1])
            else:
                rec = candidates[0]
        elif candidates:
            rec = candidates[0]

        # GPS fallback — device mais próximo a <50m
        if not rec and photo_lat is not None:
            all_recs = Record.query.filter(Record.latitude.isnot(None), Record.longitude.isnot(None))
            if user_company:
                all_recs = all_recs.filter(Record.company == user_company)
            all_recs = all_recs.all()
            if all_recs:
                with_dist = [(r, haversine_m(photo_lat, photo_lon, r.latitude, r.longitude)) for r in all_recs]
                with_dist.sort(key=lambda x: x[1])
                if with_dist[0][1] <= 50:
                    rec, gps_distance_m = with_dist[0][0], round(with_dist[0][1])

        if not rec:
            results.append({
                "file": fname, "ok": False,
                "error": f"'{device_name}' não encontrado." + (f" GPS: {gps_str}" if gps_str else "")
            })
            continue

        # v206 — mapas por local só pelo botão de foto do próprio mapa (aqui a busca é só por nome)
        if _is_loc_map(rec.company, rec.map):
            results.append({"file": fname, "ok": False,
                            "error": f"'{device_name}' é do mapa {rec.map}: abra o mapa e lance pelo botão 📷 dele."})
            continue

        # Verifica duplicata por hash MD5 da foto
        if _photo_is_duplicate(rec, raw_bytes, photo_file.content_type or "image/jpeg"):
            results.append({
                "file": fname, "ok": False, "duplicate": True,
                "error": f"Foto já lançada anteriormente para '{device_name}'. Ignorado."
            })
            continue

        company    = rec.company
        project_id = rec.project_id
        map_name   = rec.map
        # Garantia: se o lançamento não tiver projeto, usa o projeto do mapa (tabela de preços certa)
        if project_id is None and map_name:
            _mp = CompanyMap.query.filter(CompanyMap.company == company, CompanyMap.name == map_name,
                                          CompanyMap.project_id.isnot(None)).first()
            if _mp:
                project_id = _mp.project_id
                rec.project_id = _mp.project_id

        # 3. Processa conforme tipo
        result = _process_photo_result(
            rec, raw_bytes, fname, photo_file.content_type or "image/jpeg",
            photo_type, parsed, splicer_name, company, project_id, map_name,
        )
        if gps_distance_m is not None:
            result["gps_distance_m"] = gps_distance_m
        results.append(result)

    all_ok = all(r["ok"] for r in results)
    return jsonify({"ok": all_ok, "results": results})

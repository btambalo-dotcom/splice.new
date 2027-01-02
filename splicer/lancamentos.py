"""Lançar, editar, ver e excluir caixas, e as fotos delas."""
import json
import zipfile
import traceback
from flask import (
    render_template, request, redirect, url_for, flash, send_file, abort, session, make_response, jsonify,
)
from flask_login import login_required, current_user
from datetime import datetime, date
from io import BytesIO
from PIL import Image, ImageOps
from .base import app, db
from .modelos import CompanyConfig, CompanyMap, DeviceType, Project, Record, RecordPhoto, User
from .comum import (
    _current_user_company_name, _dev_norm, _dev_norm_sql, _hoje_local, _same_company, compute_billing_codes,
    compute_prices, device_is_ribbon, enqueue_r2_upload, ensure_map_access, process_uploaded_photo,
    r2_enabled, r2_get_bytes, r2_key_for_record_photo, r2_put_bytes, resolve_included_override,
)


@app.route("/photo/<int:photo_id>")
@login_required
def photo_file(photo_id: int):
    """Retorna o binário de uma foto salva em RecordPhoto.

    Performance:
    - suporte a thumbnail via ?size=thumb
    - cache agressivo (as fotos são imutáveis por ID)
    - suporta fotos antigas no banco (BLOB) e novas no R2 (r2_key)
    """
    photo = RecordPhoto.query.get_or_404(photo_id)
    ensure_record_access(photo.record)

    want_thumb = (request.args.get("size") == "thumb")

    # ETag leve (não faz md5 do arquivo inteiro)
    etag = f'W/"{photo.id}-{"t" if want_thumb else "o"}-{photo.r2_thumb_key or ""}-{photo.r2_key or ""}-{photo.size_bytes or 0}"'
    if request.headers.get("If-None-Match") == etag:
        resp = make_response("", 304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return resp

    def get_original_bytes() -> tuple[bytes, str]:
        if getattr(photo, "data", None) and len(photo.data) > 0:
            return photo.data, (photo.content_type or "image/jpeg")
        if getattr(photo, "r2_key", None) and r2_enabled():
            try:
                b = r2_get_bytes(photo.r2_key)
                return b, (photo.content_type or "application/octet-stream")
            except Exception:
                pass
        return b"", (photo.content_type or "application/octet-stream")

    blob = b""
    mimetype = "application/octet-stream"

    if want_thumb:
        # 1) thumb no banco
        if getattr(photo, "thumb_data", None):
            blob = photo.thumb_data
            mimetype = photo.thumb_content_type or "image/jpeg"
        # 2) thumb no R2
        elif getattr(photo, "r2_thumb_key", None) and r2_enabled():
            try:
                blob = r2_get_bytes(photo.r2_thumb_key)
                mimetype = "image/jpeg"
            except Exception:
                blob = b""
        # 3) gerar thumb sob demanda (uma vez) e salvar
        if not blob:
            orig, _ct = get_original_bytes()
            if orig:
                try:
                    # gera thumb pequeno (rápido)
                    img = Image.open(BytesIO(orig))
                    img = ImageOps.exif_transpose(img)
                    img.thumbnail((420, 420))
                    out = BytesIO()
                    img.save(out, format="JPEG", quality=70, optimize=True, progressive=True)
                    thumb_bytes = out.getvalue()

                    if getattr(photo, "r2_key", None) and r2_enabled():
                        tkey = photo.r2_thumb_key or (photo.r2_key + ".thumb.jpg")
                        r2_put_bytes(tkey, thumb_bytes, content_type="image/jpeg")
                        photo.r2_thumb_key = tkey
                    else:
                        photo.thumb_data = thumb_bytes
                        photo.thumb_content_type = "image/jpeg"

                    db.session.commit()

                    blob = thumb_bytes
                    mimetype = "image/jpeg"
                except Exception:
                    db.session.rollback()

        if not blob:
            # fallback: retorna original
            blob, mimetype = get_original_bytes()
    else:
        blob, mimetype = get_original_bytes()

    resp = send_file(
        BytesIO(blob),
        mimetype=mimetype,
        as_attachment=False,
        download_name=photo.filename,
        conditional=True,
    )
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/record/<int:rid>/photos", methods=["POST"])
@login_required
def record_add_photos(rid: int):
    """Anexa fotos a um lançamento já criado.
    Usado pelo modo rápido: salva o lançamento primeiro e sobe as fotos depois.
    """
    rec = Record.query.get_or_404(rid)

    # Permissões básicas: splicer só mexe nos próprios registros (admin pode tudo)
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_owner", False))
    if not is_admin:
        # se não for admin/dono, deve ser o mesmo splicer
        current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
        if (rec.splicer or "") != current_splicer:
            abort(403)

    files = request.files.getlist("photos")
    created = []
    if files:
        for f in files[:5]:

            if not f or not f.filename:
                continue

            # Performance + NOLOSS:
            # 1) Always store *optimized* bytes in Postgres (fast + guarantees we never lose the photo).
            # 2) If R2 is configured, upload to R2 in a background thread and then set r2_key.
            filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
            if not data:
                continue

            photo = RecordPhoto(
                record_id=rec.id,
                filename=filename,
                content_type=content_type,
                data=data if data else b"",  # NOT NULL constraint
                thumb_data=thumb_data,
                thumb_content_type=thumb_ct,
                r2_key=None,
                r2_thumb_key=None,
                size_bytes=int(len(data) if data else 0),
            )

            db.session.add(photo)
            db.session.flush()

            if r2_enabled() and data:
                try:
                    key = r2_key_for_record_photo(rec.id, filename)
                    thumb_key = key + ".thumb.jpg" if thumb_data else None
                    enqueue_r2_upload(int(photo.id), key, data, content_type, thumb_key=thumb_key, thumb_bytes=thumb_data, thumb_content_type=thumb_ct)
                except Exception as e:
                    print(f"[R2] Failed to enqueue upload for photo id={getattr(photo,'id',None)}: {e}")
                    traceback.print_exc()

            created.append(int(photo.id))
        db.session.commit()

    return jsonify({"ok": True, "photo_ids": created, "record_id": int(rec.id)})


@app.route("/record/<int:rid>/photos_zip")
@login_required
def record_photos_zip(rid):
    """Gera um .zip com TODAS as fotos de um único lançamento (record).

    IMPORTANT: when CLEAR_DB_AFTER_R2=1 the binary data may have been cleared from Postgres.
    In that case, we fetch the original bytes from Cloudflare R2 using photo.r2_key.
    """
    record = Record.query.get_or_404(rid)
    ensure_record_access(record)

    photos = (
        db.session.query(RecordPhoto)
        .filter(RecordPhoto.record_id == rid)
        .order_by(RecordPhoto.created_at.asc())
        .all()
    )

    if not photos:
        flash("Este dispositivo não possui fotos para download.", "warning")
        return redirect(request.referrer or url_for("index"))

    mem = BytesIO()
    skipped = 0
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as zf:
        for photo in photos:
            safe_filename = photo.filename or f"foto_{photo.id}.jpg"
            device_part = (record.device or f"ID-{record.id}").replace("/", "-")
            zip_path = f"{device_part}/ID-{record.id}_PH-{photo.id}_{safe_filename}"

            payload = b""
            try:
                if photo.data and isinstance(photo.data, (bytes, bytearray)) and len(photo.data) > 10:
                    payload = bytes(photo.data)
                elif getattr(photo, "r2_key", None):
                    payload = r2_get_bytes(photo.r2_key)
            except Exception as e:
                print(f"[ZIP] Failed to fetch photo id={photo.id} r2_key={getattr(photo,'r2_key',None)}: {e}")
                traceback.print_exc()
                payload = b""

            # Avoid writing empty/invalid files into the zip
            if not payload or len(payload) < 10:
                skipped += 1
                continue

            zf.writestr(zip_path, payload)

    mem.seek(0)
    ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    zip_name = f"fotos_dispositivo_{(record.device or record.id)}_{ts}.zip"

    if skipped and len(photos) == skipped:
        flash("Não foi possível montar o ZIP (fotos vazias). Verifique R2 e r2_key.", "danger")

    return send_file(
        mem,
        mimetype="application/zip",
        as_attachment=True,
        download_name=zip_name,
    )


def _parse_can_cables_from_form(form):
    raw_count = (form.get("can_cable_count") or "").strip()
    try:
        count = max(0, int(raw_count or 0))
    except Exception:
        count = 0

    cables = []
    for i in range(1, count + 1):
        name = (form.get(f"can_cable_{i}_name") or f"Cabo {i}").strip() or f"Cabo {i}"
        ft_in = (form.get(f"can_cable_{i}_ft_in") or "").strip()
        ft_out = (form.get(f"can_cable_{i}_ft_out") or "").strip()
        cables.append({"name": name, "ft_in": ft_in, "ft_out": ft_out})
    return count, cables


@app.route("/entry", methods=["GET", "POST"])
@login_required
def entry():
    """Lançamento manual de produção (uma linha por vez).

    Para splicer: modo rápido (não escolhe projeto). O sistema deriva o projeto pelo mapa.
    """
    # Dono de empresa (company_owner) tem acesso apenas para visualização.
    # Ele não pode lançar produção manualmente. Se tentar acessar /entry,
    # redirecionamos para a tela principal.
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    is_admin = bool(getattr(current_user, "is_admin", False))
    if is_owner and not is_admin:
        flash("Dono de empresa só pode visualizar. Utilize um usuário splicer para lançar produção.", "danger")
        return redirect(url_for("index"))

    companies = [c.name for c in CompanyConfig.query.order_by(CompanyConfig.name).all()]

    # Modo rápido (padrão): não escolhe projeto. O sistema deriva o projeto pelo mapa.
    # Para ADMIN, se quiser o modo completo (com seleção de projeto), use /entry?full=1
    full_mode = bool(getattr(current_user, "is_admin", False)) and (request.args.get("full") == "1")
    is_splicer = not full_mode
    entry_url = url_for('entry', full='1') if full_mode else url_for('entry')

    # Permite reset do "modo rápido" (opcional)
    if request.method == "GET" and request.args.get("reset") == "1":
        for k in ("entry_company", "entry_map_id", "entry_map_role", "entry_type"):
            session.pop(k, None)

    projects_by_company = {}
    for pr in Project.query.order_by(Project.company, Project.name).all():
        projects_by_company.setdefault(pr.company, []).append({"id": pr.id, "name": pr.name})

    maps_by_project = {}
    maps_by_company = {}          # mapas SEM projeto (legado) por empresa
    maps_by_company_all = {}      # todos mapas por empresa (inclui mapas vinculados a projeto) – usado no splicer

    for m in CompanyMap.query.order_by(CompanyMap.company, CompanyMap.name).all():
        mobj = {
            "id": int(m.id),
            "name": m.name,
            "project_id": int(m.project_id) if m.project_id else None,
            "mid_end_enabled": bool(getattr(m, "mid_end_enabled", False)),
            "included_splices_meio": int(getattr(m, "included_splices_meio", 0) or 0),
            "included_splices_ponta": int(getattr(m, "included_splices_ponta", 0) or 0),
        }
        maps_by_company_all.setdefault(m.company, []).append(mobj)

        if m.project_id:
            maps_by_project.setdefault(str(m.project_id), []).append(mobj)
        else:
            maps_by_company.setdefault(m.company, []).append(mobj)

    devices_by_project = {}
    devices_by_company = {}
    for dt in DeviceType.query.order_by(DeviceType.company, DeviceType.name).all():
        dobj = {"name": dt.name, "is_ribbon": bool(getattr(dt, "is_ribbon", False))}
        if dt.project_id:
            devices_by_project.setdefault(str(dt.project_id), []).append(dobj)
        else:
            key = dt.company or "__global__"
            devices_by_company.setdefault(key, []).append(dobj)

    splicer_options = []
    if getattr(current_user, "is_admin", False):
        splicer_options = [
            (u.splicer_name or u.username)
            for u in User.query.order_by(User.username).all()
            if (u.splicer_name or u.username)
        ]

    default_splicer = getattr(current_user, "splicer_name", None) or current_user.username

    # Prefill "modo rápido" (splicer) – mantém enquanto o usuário ficar nessa tela
    pre_company = session.get("entry_company") if is_splicer else None
    pre_map_id = session.get("entry_map_id") if is_splicer else None
    pre_map_role = session.get("entry_map_role") if is_splicer else None
    pre_type = session.get("entry_type") if is_splicer else None

    if request.method == "POST":
        company = (request.form.get("company") or "").strip() or None

        # Para splicer, projeto vem do mapa; para admin pode vir do form.
        project_id_raw = (request.form.get("project_id") or "").strip()
        project_id = int(project_id_raw) if project_id_raw.isdigit() else None

        map_id_raw = (request.form.get("map_id") or "").strip()
        map_val = (request.form.get("map") or "").strip()

        map_obj = None
        if map_id_raw.isdigit():
            map_obj = CompanyMap.query.get(int(map_id_raw))
        else:
            # compatibilidade: se ainda vier pelo nome
            if company and map_val:
                q = CompanyMap.query.filter_by(company=company, name=map_val)
                map_obj = q.first()

        # Se for splicer, sempre deriva project_id pelo mapa escolhido
        if is_splicer and map_obj:
            project_id = int(map_obj.project_id) if map_obj.project_id else None
            map_val = map_obj.name

        # Garantia extra: se ainda não houver project_id mas o mapa pertence a um projeto,
        # usamos o projeto do mapa (também para admin em modo completo).
        if map_obj is not None and map_obj.project_id is not None and project_id is None:
            project_id = int(map_obj.project_id)

        type_val = (request.form.get("type") or "").strip()
        device_name = (request.form.get("device_name") or "").strip()

        device_for_price = type_val or device_name

        splices_raw = request.form.get("splices") or "0"
        ribbon_count_raw = (request.form.get("ribbon_count") or "").strip()
        created_raw = request.form.get("created") or ""
        splicer = (request.form.get("splicer") or "").strip() or default_splicer
        confirm_duplicate = (request.form.get("confirm_duplicate") == "yes")
        ft_in = (request.form.get("ft_in") or "").strip()
        ft_out = (request.form.get("ft_out") or "").strip()
        can_cable_count, can_cables = _parse_can_cables_from_form(request.form)

        # Envio com fotos (feito pelo script da tela): a resposta tem que ser JSON, inclusive nos avisos
        ajax_mode = (request.form.get("_ajax") == "1") or (request.args.get("ajax") == "1")
        existing = None
        if map_val and device_name:
            dup_query = Record.query.filter(Record.map == map_val, _dev_norm_sql(Record.device) == _dev_norm(device_name))
            if company:
                dup_query = dup_query.filter(Record.company == company)
            if project_id is not None:
                dup_query = dup_query.filter(Record.project_id == project_id)
            existing = dup_query.order_by(Record.created_date.desc().nullslast(), Record.id.desc()).first()

        is_admin = bool(getattr(current_user, "is_admin", False))
        if existing and ajax_mode and not (is_admin and confirm_duplicate):
            quando = existing.created_date.strftime("%m/%d/%y") if existing.created_date else "sem data"
            return jsonify({"ok": False, "duplicado": True, "pode_confirmar": is_admin,
                            "error": f"{device_name} já foi lançado neste mapa ({quando}, {existing.splicer or 'sem splicer'})."
                                     + ("" if is_admin else " Se houver erro, peça para o admin ajustar.")}), 409
        if existing:
            # Regra de negócio: um dispositivo só pode ser lançado uma vez neste mapa/projeto.
            # Para lançar novamente é preciso o admin decidir; usuários comuns são bloqueados.
            if not is_admin:
                flash(
                    "Este dispositivo já foi lançado neste mapa e não pode ser lançado novamente. "
                    "Se houver erro, peça para o admin excluir ou ajustar o lançamento anterior.",
                    "danger",
                )
                return redirect(entry_url)

            # Admin: ainda permite duplicar, mas exige confirmação explícita.
            if not confirm_duplicate:
                flash(
                    "Este dispositivo já foi lançado neste mapa. Data: "
                    + (existing.created_date.date().isoformat() if existing.created_date else "-")
                    + f", Splicer: {existing.splicer}. Se desejar lançar novamente, confirme o lançamento.",
                    "warning",
                )
                return render_template(
                    "entry.html",
                    splicer_options=splicer_options,
                    companies=companies,
                    projects_by_company=projects_by_company,
                    maps_by_project=maps_by_project,
                    maps_by_company=maps_by_company,
                    maps_by_company_all=maps_by_company_all,
                    devices_by_project=devices_by_project,
                    devices_by_company=devices_by_company,
                    default_splicer=default_splicer,
                    today=_hoje_local().isoformat(),
                    duplicate_record=existing,
                    form_company=company,
                    form_project_id=project_id_raw,
                    form_map=map_val,
                    form_type=type_val,
                    form_device_name=device_name,
                    form_splices=splices_raw,
                    form_created=created_raw or _hoje_local().isoformat(),
                    form_ft_in=ft_in,
                    form_ft_out=ft_out,
                    form_can_cable_count=str(can_cable_count or ""),
                    form_can_cables_json=json.dumps(can_cables, ensure_ascii=False),
                    confirm_duplicate=True,
                    is_splicer=is_splicer,
                )
        try:
            splices = int(splices_raw or 0)
        except ValueError:
            splices = 0

        try:
            ribbon_count = int(ribbon_count_raw) if ribbon_count_raw else None
        except ValueError:
            ribbon_count = None

        if created_raw:
            try:
                created_date = datetime.strptime(created_raw, "%Y-%m-%d")
            except ValueError:
                created_date = datetime.utcnow()
        else:
            today = _hoje_local()
            created_date = datetime(today.year, today.month, today.day)

        # Regra opcional por MAPA: se o mapa estiver com MEIO/PONTA habilitado,
        # o usuário precisa escolher e o sistema aplica as fusões inclusas do mapa.
        map_role = (request.form.get("map_role") or "").strip().upper() or None

        # Regras de MEIO/PONTA por mapa:
        # 1) descobre o CompanyMap correto
        map_cfg = map_obj
        if not map_cfg and map_val and company:
            q = CompanyMap.query.filter_by(company=company, name=map_val)
            if project_id is not None:
                q = q.filter_by(project_id=project_id)
            map_cfg = q.first()
            if not map_cfg:
                map_cfg = CompanyMap.query.filter_by(company=company, name=map_val, project_id=None).first()

        # Se o mapa estiver configurado para MEIO/PONTA, o campo passa a ser obrigatório
        if map_cfg and bool(getattr(map_cfg, "mid_end_enabled", False)) and map_role not in ("MEIO", "PONTA"):
            if ajax_mode:
                return jsonify({"ok": False, "error": "Este mapa exige selecionar MEIO ou PONTA."}), 400
            flash("Este mapa exige selecionar MEIO ou PONTA.", "danger")
            return redirect(entry_url)

        included_override, included_applied, map_cfg = resolve_included_override(
            company,
            project_id,
            map_cfg,
            map_val,
            map_role,
        )

        price_splices, price_device, total = compute_prices(
            splices,
            device_for_price,
            company,
            project_id,
            included_override=included_override,
            map_role=map_role,
            ribbon_count=ribbon_count,
        )

        is_rib, _ = device_is_ribbon(device_for_price or "", company, project_id)
        _bcodes = compute_billing_codes(splices, device_for_price or "", company, project_id, map_role=map_role, ribbon_count=ribbon_count)
        rec = Record(
            map=map_val,
            type=type_val,
            splices=(0 if is_rib else splices),
            device=device_name,
            splicer=splicer,
            created_date=created_date,
            company=company,
            project_id=project_id,
            map_role=map_role,
            included_splices_applied=included_applied,
            price_splices_usd=price_splices,
            price_device_usd=price_device,
            total_usd=total,
            ribbon_count=(ribbon_count if is_rib else None),
            billing_codes_json=(json.dumps(_bcodes, ensure_ascii=False) if _bcodes else None),
            ft_in=(None if type_val.strip().upper().startswith("CAN") else (ft_in or None)),
            ft_out=(None if type_val.strip().upper().startswith("CAN") else (ft_out or None)),
            can_cable_count=(can_cable_count if type_val.strip().upper().startswith("CAN") else None),
            can_cables_json=(json.dumps(can_cables, ensure_ascii=False) if type_val.strip().upper().startswith("CAN") and can_cables else None),
        )
        db.session.add(rec)
        db.session.commit()

        # Se for modo AJAX (usado quando existem fotos), responde rápido com o ID
        if ajax_mode:
            # mantém seleções do modo rápido
            if is_splicer:
                session["entry_company"] = company
                if map_obj:
                    session["entry_map_id"] = int(map_obj.id)
                session["entry_map_role"] = map_role or ""
                session["entry_type"] = type_val or ""
            return jsonify({"ok": True, "record_id": int(rec.id)})

        files = request.files.getlist("photos")
        if files:
            for f in files[:5]:
                if not f or not f.filename:
                    continue
                filename, content_type, data, thumb_data, thumb_ct = process_uploaded_photo(f)
                if not data:
                    continue

                photo = RecordPhoto(
                    record_id=rec.id,
                    filename=filename[:255],
                    content_type=content_type,
                    data=data if data else b"",
                    thumb_data=thumb_data,
                    thumb_content_type=thumb_ct,
                    r2_key=None,
                    r2_thumb_key=None,
                    size_bytes=int(len(data) if data else 0),
                )
                db.session.add(photo)
                db.session.flush()

                if r2_enabled() and data:
                    try:
                        key = r2_key_for_record_photo(rec.id, filename)
                        thumb_key = key + ".thumb.jpg" if thumb_data else None
                        enqueue_r2_upload(int(photo.id), key, data, content_type, thumb_key=thumb_key, thumb_bytes=thumb_data, thumb_content_type=thumb_ct)
                    except Exception as e:
                        print(f"[R2] Failed to enqueue upload for photo id={getattr(photo,'id',None)}: {e}")
                        traceback.print_exc()

            db.session.commit()

        # Modo rápido: memoriza última seleção (somente para splicer)
        focus_map_id = None
        if is_splicer and company and (map_cfg or map_obj):
            last_map = map_cfg or map_obj
            session["entry_company"] = company
            session["entry_map_id"] = int(last_map.id)
            session["entry_map_role"] = map_role or ""
            session["entry_type"] = type_val or ""
            focus_map_id = int(last_map.id)

        flash("Lançamento salvo.", "success")

        # Se o usuário é splicer e temos um mapa associado, volta para o mapa
        # já focando no dispositivo recém-lançado.
        if focus_map_id is not None:
            return redirect(url_for("map_view", map_id=focus_map_id, focus_record=rec.id))

        return redirect(entry_url)

    # GET
    return render_template(
        "entry.html",
        splicer_options=splicer_options,
        companies=companies,
        projects_by_company=projects_by_company,
        maps_by_project=maps_by_project,
        maps_by_company=maps_by_company,
        maps_by_company_all=maps_by_company_all,
        devices_by_project=devices_by_project,
        devices_by_company=devices_by_company,
        default_splicer=default_splicer,
        today=_hoje_local().isoformat(),
        form_company=pre_company or "",
        form_map_id=str(pre_map_id or ""),
        form_map_role=pre_map_role or "",
        form_type=pre_type or "",
        form_ft_in="",
        form_ft_out="",
        form_can_cable_count="",
        form_can_cables_json="[]",
        is_splicer=is_splicer,
    )


@app.route("/photo-entry", methods=["GET", "POST"])
@login_required
def photo_entry():
    """Tela antiga "Lançar (foto)": hoje tudo é feito pelo Foto Auto."""
    # Tela antiga "Lançar (foto)" removida do sistema: tudo agora é feito pelo Foto Auto.
    flash("A tela 'Lançar (foto)' foi substituída pelo Foto Auto.", "info")
    return redirect(url_for("auto_photo_page"))


@app.route("/entry-focus/<int:rid>")
@login_required
def entry_focus_redirect(rid: int):
    """
    Redireciona para a tela correta conforme o tipo de usuário:
    - Admin: tela de edição completa (/record/<id>/edit)
    - Splicer / Dono de empresa: tela de visualização (/record/<id>/view)
    """
    if bool(getattr(current_user, "is_admin", False)):
        return redirect(url_for("record_edit", rid=rid))
    return redirect(url_for("record_view", rid=rid))


@app.route("/record/<int:rid>/edit", methods=["GET", "POST"])
@login_required
def record_edit(rid):
    """Editar um lançamento existente."""
    rec = Record.query.get_or_404(rid)

    # Permissões de edição:
    # - Apenas Admin pode editar lançamentos de dispositivos já criados.
    # - Dono de empresa e splicer comum não podem editar.
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    if not is_admin:
        flash("Apenas administradores podem editar lançamentos de dispositivos.", "danger")
        abort(403)

    companies = [c.name for c in CompanyConfig.query.order_by(CompanyConfig.name).all()]

    projects_by_company = {}
    for pr in Project.query.order_by(Project.company, Project.name).all():
        projects_by_company.setdefault(pr.company, []).append({"id": pr.id, "name": pr.name})

    maps_by_project = {}
    maps_by_company = {}
    maps_by_company_all = {}
    for m in CompanyMap.query.order_by(CompanyMap.company, CompanyMap.name).all():
        # Mantém o mesmo formato usado em /entry (lista de objetos),
        # para o JS funcionar também na tela de edição.
        mobj = {
            "id": int(m.id),
            "name": m.name,
            "project_id": int(m.project_id) if m.project_id else None,
            "mid_end_enabled": bool(getattr(m, "mid_end_enabled", False)),
            "included_splices_meio": int(getattr(m, "included_splices_meio", 0) or 0),
            "included_splices_ponta": int(getattr(m, "included_splices_ponta", 0) or 0),
        }
        maps_by_company_all.setdefault(m.company, []).append(mobj)

        if m.project_id:
            maps_by_project.setdefault(str(m.project_id), []).append(mobj)
        else:
            maps_by_company.setdefault(m.company, []).append(mobj)

    devices_by_project = {}
    devices_by_company = {}
    for dt in DeviceType.query.order_by(DeviceType.company, DeviceType.name).all():
        dobj = {"name": dt.name, "is_ribbon": bool(getattr(dt, "is_ribbon", False))}
        if dt.project_id:
            devices_by_project.setdefault(str(dt.project_id), []).append(dobj)
        else:
            key = dt.company or "__global__"
            devices_by_company.setdefault(key, []).append(dobj)

    splicer_options = []
    if getattr(current_user, "is_admin", False):
        splicer_options = [
            (u.splicer_name or u.username)
            for u in User.query.order_by(User.username).all()
            if (u.splicer_name or u.username)
        ]

    default_splicer = getattr(current_user, "splicer_name", None) or current_user.username

    if request.method == "POST":
        company = (request.form.get("company") or "").strip() or None
        project_id_raw = (request.form.get("project_id") or "").strip()
        project_id = int(project_id_raw) if project_id_raw.isdigit() else None
        map_val = (request.form.get("map") or "").strip()
        type_val = (request.form.get("type") or "").strip()
        device_name = (request.form.get("device_name") or "").strip()

        device_for_price = type_val or device_name

        splices_raw = request.form.get("splices") or "0"
        ribbon_count_raw = (request.form.get("ribbon_count") or "").strip()
        created_raw = request.form.get("created") or ""
        splicer = (request.form.get("splicer") or "").strip() or default_splicer
        ft_in = (request.form.get("ft_in") or "").strip()
        ft_out = (request.form.get("ft_out") or "").strip()
        can_cable_count, can_cables = _parse_can_cables_from_form(request.form)

        try:
            splices = int(splices_raw or 0)
        except ValueError:
            splices = 0

        try:
            ribbon_count = int(ribbon_count_raw) if ribbon_count_raw else None
        except ValueError:
            ribbon_count = None

        if created_raw:
            try:
                created_date = datetime.strptime(created_raw, "%Y-%m-%d")
            except ValueError:
                created_date = datetime.utcnow()
        else:
            today = date.today()
            created_date = datetime(today.year, today.month, today.day)

        # --- Regras MEIO/PONTA também na edição ---
        map_role = (request.form.get("map_role") or rec.map_role or "").strip().upper() or None

        map_cfg = None
        if map_val and company:
            q = CompanyMap.query.filter_by(company=company, name=map_val)
            if project_id is not None:
                q = q.filter_by(project_id=project_id)
            map_cfg = q.first()
            if not map_cfg:
                map_cfg = CompanyMap.query.filter_by(company=company, name=map_val, project_id=None).first()

        if map_cfg and bool(getattr(map_cfg, "mid_end_enabled", False)) and map_role not in ("MEIO", "PONTA"):
            flash("Este mapa exige selecionar MEIO ou PONTA.", "danger")
            return redirect(url_for("record_edit", rid=rec.id))

        included_override, included_applied, map_cfg = resolve_included_override(
            company,
            project_id,
            map_cfg,
            map_val,
            map_role,
        )

        price_splices, price_device, total = compute_prices(
            splices,
            device_for_price,
            company,
            project_id,
            included_override=included_override,
            map_role=map_role,
            ribbon_count=ribbon_count,
        )

        is_rib_edit, _ = device_is_ribbon(device_for_price or "", company, project_id)
        _bcodes_edit = compute_billing_codes(splices, device_for_price or "", company, project_id, map_role=map_role, ribbon_count=ribbon_count)
        rec.company = company
        rec.project_id = project_id
        rec.map = map_val
        rec.type = type_val
        rec.device = device_name
        rec.splices = (0 if is_rib_edit else splices)
        rec.ribbon_count = (ribbon_count if is_rib_edit else None)
        rec.billing_codes_json = json.dumps(_bcodes_edit, ensure_ascii=False) if _bcodes_edit else None
        rec.splicer = splicer
        rec.created_date = created_date
        rec.map_role = map_role
        rec.included_splices_applied = included_applied
        rec.price_splices_usd = price_splices
        rec.price_device_usd = price_device
        rec.total_usd = total
        if type_val.strip().upper().startswith("CAN"):
            rec.ft_in = None
            rec.ft_out = None
            rec.can_cable_count = can_cable_count
            rec.can_cables_json = json.dumps(can_cables, ensure_ascii=False) if can_cables else None
        else:
            rec.ft_in = ft_in or None
            rec.ft_out = ft_out or None
            rec.can_cable_count = None
            rec.can_cables_json = None

        db.session.commit()
        flash("Lançamento atualizado.", "success")

        # Resposta especial para AJAX (formulário com fotos)
        if request.form.get("_ajax") == "1":
            return jsonify({"ok": True, "record_id": rec.id})

        # Após salvar edição, se for splicer (não-admin), volta para o mapa
        is_admin = bool(getattr(current_user, "is_admin", False))
        if not is_admin and rec.map:
            mp_target = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
            if mp_target is not None:
                return redirect(url_for("map_view", map_id=mp_target.id, focus_record=rec.id))

        # Comportamento padrão: volta para a página de visualização do dispositivo
        return redirect(url_for("record_view", rid=rec.id))

    form_created = rec.created_date.date().isoformat() if rec.created_date else date.today().isoformat()

    # Modo de edição:
    # - Admin vê tela completa
    # - Splicer (não-admin) usa o mesmo modo rápido do /entry (projeto derivado pelo mapa)
    is_admin = bool(getattr(current_user, "is_admin", False))
    is_splicer = not is_admin

    # Tenta resolver o mapa associado a este record para pré-selecionar no combo
    pre_map_id = None
    if rec.map:
        mp_for_rec = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp_for_rec is not None:
            pre_map_id = mp_for_rec.id

    return render_template(
        "entry.html",
        splicer_options=splicer_options,
        companies=companies,
        projects_by_company=projects_by_company,
        maps_by_project=maps_by_project,
        devices_by_project=devices_by_project,
        maps_by_company=maps_by_company,
        maps_by_company_all=maps_by_company_all,
        devices_by_company=devices_by_company,
        default_splicer=default_splicer,
        today=date.today().isoformat(),
        is_edit=True,
        record=rec,
        is_splicer=is_splicer,
        form_company=rec.company,
        form_project_id=str(rec.project_id or ""),
        form_map_id=str(pre_map_id or ""),
        form_map_role=getattr(rec, "map_role", None) or "",
        form_type=rec.type,
        form_device_name=rec.device,
        form_splices=str(rec.splices or 0),
        form_created=form_created,
        form_ft_in=rec.ft_in or "",
        form_ft_out=rec.ft_out or "",
        form_can_cable_count=str(rec.can_cable_count or ""),
        form_can_cables_json=rec.can_cables_json or "[]",
        form_ribbon_count=str(rec.ribbon_count or ""),
    )


@app.route("/record/photo/<int:photo_id>/remove", methods=["POST"])
@login_required
def photo_remove_v2(photo_id: int):
    """Exclui uma foto específica de um lançamento.

    Regras:
    - Admin pode sempre excluir;
    - Dono de empresa (company_owner) nunca pode excluir;
    - Splicer comum pode excluir se tiver acesso ao mapa do registro
      e for o splicer responsável pelo lançamento (quando preenchido).
    """

    photo = RecordPhoto.query.get_or_404(photo_id)
    rec = photo.record

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))

    # Dono de empresa nunca pode excluir
    if is_owner and not is_admin:
        abort(403)

    if not is_admin:
        # Garante acesso ao mapa (mesma lógica usada em outras rotas)
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp is not None:
            ensure_map_access(mp)

        # Se o lançamento tem splicer definido, precisa ser o mesmo usuário
        current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username or "").strip()
        if rec.splicer and rec.splicer.strip() and rec.splicer.strip() != current_splicer:
            abort(403)

    db.session.delete(photo)
    db.session.commit()
    flash("Foto removida.", "success")
    return redirect(request.referrer or url_for("record_view", rid=rec.id))


@app.route("/record/<int:rid>/view")
@login_required
def record_view(rid):
    """Página de detalhes de um dispositivo (registro) para ver e lançar testes.

    Regra especial:
    - Admin: pode abrir normalmente a tela completa do dispositivo;
    - Dono de empresa (cliente): é redirecionado para o mapa com foco no dispositivo;
    - Splicer: pode abrir, desde que tenha acesso ao mapa / empresa.
    """
    rec = Record.query.get_or_404(rid)

    is_admin = bool(getattr(current_user, "is_admin", False))
    is_owner = bool(getattr(current_user, "is_company_owner", False))
    can_view_values = is_admin or bool(getattr(current_user, "can_view_values", True))

    # Admin => tela completa
    if is_admin:
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        map_id_for_button = mp.id if mp is not None else None
        return render_template("record_view.html", rec=rec, map_id_for_button=map_id_for_button,
                               can_view_values=can_view_values)

    # Dono de empresa (cliente) => manda para o mapa com foco no dispositivo
    if is_owner and rec.map:
        mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()
        if mp is not None:
            return redirect(url_for("map_view", map_id=mp.id, focus_record=rec.id))

    # 2) Tenta resolver o mapa desse record e usar a mesma lógica de acesso de mapas
    mp = None
    if rec.map:
        mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()

    if mp is not None:
        # Usa a regra centralizada de acesso a mapas (admin/owner/splicers/sem lista => liberado)
        ensure_map_access(mp)
    else:
        # Fallback: se não tiver mapa associado, garante pelo menos que seja da mesma empresa
        if _current_user_company_name() != rec.company:
            # Também permitimos o próprio splicer do registro
            current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
            if (rec.splicer or "") != current_splicer:
                abort(403)

    map_id_for_button = mp.id if mp is not None else None
    return render_template("record_view.html", rec=rec, map_id_for_button=map_id_for_button,
                           can_view_values=can_view_values)


@app.route("/record/<int:record_id>/photos", methods=["POST"])
@login_required
def record_upload_photos(record_id):
    """
    Upload de fotos adicionais para um lançamento já existente.

    Este endpoint é usado pelo formulário de lançamento (entry.html)
    quando há fotos na fila. Ele valida o acesso ao mapa / empresa,
    processa todas as imagens recebidas e retorna JSON com o total salvo.
    """
    rec = Record.query.get_or_404(record_id)

    # Reaproveita a mesma lógica de permissão do record_view
    is_admin = getattr(current_user, "is_admin", False)
    is_owner = getattr(current_user, "is_company_owner", False)

    if not is_admin:
        # Usuário normal: precisa ter acesso ao mapa ou ser o splicer do registro
        mp = None
        if rec.map:
            mp = CompanyMap.query.filter_by(name=rec.map, company=rec.company).first()

        if mp is not None:
            ensure_map_access(mp)
        else:
            # Se não há mapa, cai na mesma regra do splicer da company
            if _current_user_company_name() != rec.company:
                current_splicer = (getattr(current_user, "splicer_name", None) or current_user.username)
                if (rec.splicer or "") != current_splicer:
                    abort(403)

    files = request.files.getlist("photos")
    if not files:
        return jsonify({"ok": True, "count": 0})

    is_test = bool(rec.is_test_for_device)
    added = 0
    for f in files:
        if not f or not getattr(f, "filename", None):
            continue
        if not f.filename.strip():
            continue

        processed = process_uploaded_photo(f, is_test=is_test)
        if not processed:
            continue

        photo = RecordPhoto(record_id=rec.id, **processed)
        db.session.add(photo)
        added += 1

    if added:
        db.session.commit()

    return jsonify({"ok": True, "count": added})
@app.route("/record/<int:rid>/delete", methods=["POST"])
@login_required
def record_delete(rid: int):
    rec = Record.query.get_or_404(rid)

    # Apenas admin pode apagar qualquer registro.
    # Usuário comum só pode apagar o próprio lançamento.
    if not getattr(current_user, "is_admin", False):
        enforced_splicer = getattr(current_user, "splicer_name", None) or current_user.username
        if rec.splicer != enforced_splicer:
            abort(403)

    # Apaga primeiro as fotos vinculadas a esse lançamento.
    # Isso evita erro de integridade no PostgreSQL, pois a FK de record_photo
    # não aceita valor NULL em record_id.
    RecordPhoto.query.filter_by(record_id=rec.id).delete(synchronize_session=False)

    db.session.delete(rec)
    db.session.commit()
    flash("Registro removido.", "success")
    return redirect(url_for("index"))


def ensure_record_access(rec):
    """v207 — quem pode ver a caixa e as fotos dela: admin, o próprio splicer, ou quem tem acesso ao mapa."""
    if getattr(current_user, "is_admin", False):
        return
    me = getattr(current_user, "splicer_name", None) or current_user.username
    if (rec.splicer or "") == me and not getattr(current_user, "is_company_owner", False):
        return
    mp = None
    if rec.map:
        q = CompanyMap.query.filter_by(name=rec.map, company=rec.company)
        if rec.project_id is not None:
            mp = q.filter_by(project_id=rec.project_id).first()
        mp = mp or q.first()
    if mp is not None:
        ensure_map_access(mp)
    elif not _same_company(_current_user_company_name(), rec.company):
        abort(403)

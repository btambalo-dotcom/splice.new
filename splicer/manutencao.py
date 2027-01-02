"""Backup, cópia das fotos e correções em lote. Só para admin."""
import os
import json
import hashlib
import threading
import time
import traceback
import re
import base64
import requests
from flask import render_template, request, redirect, url_for, flash, send_file, abort, make_response, jsonify
from flask_login import login_required, current_user
from datetime import datetime
from sqlalchemy import or_, func
from .base import app, db
from .modelos import CompanyMap, MontagemList, Record, RecordPhoto
from .comum import (
    _dev_norm, _device_photo_counts, _mont_prepare_image, admin_required, compute_billing_codes,
    compute_prices, device_is_ribbon, r2_bucket, r2_client, r2_enabled, r2_get_bytes,
    r2_key_for_record_photo, r2_put_bytes, resolve_included_override,
)


@app.route("/settings/backup-db", methods=["GET"])
@login_required
@admin_required
def settings_backup_db():
    """Backup COMPLETO do banco que o sistema está usando de verdade (PostgreSQL no Render
    ou SQLite local). Só LÊ o banco — não altera nada.

    Gera um .zip com:
      - splice-backup.sqlite : cópia de TODAS as tabelas e linhas (abre no DB Browser for SQLite)
      - manifest.json        : lista de tabelas e quantidade de linhas de cada uma
    Colunas binárias (arquivos de foto/PDF guardados no banco) ficam VAZIAS no backup:
    elas ocupam centenas de MB e estouravam a memória do servidor (512MB). As fotos estão
    no Cloudflare R2 e o banco inteiro (com binários) fica no Export/Recovery do Render.
    """
    import tempfile, sqlite3, zipfile, json as _json, datetime as _dt, decimal as _dec
    from sqlalchemy import MetaData, select, LargeBinary

    def _conv(v):
        if v is None or isinstance(v, (int, float, str, bytes)):
            return v
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, _dec.Decimal):
            return float(v)
        if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
            return v.isoformat()
        if isinstance(v, memoryview):
            return v.tobytes()
        if isinstance(v, (dict, list)):
            return _json.dumps(v, ensure_ascii=False, default=str)
        return str(v)

    try:
        meta = MetaData()
        meta.reflect(bind=db.engine)

        tmp_dir = tempfile.mkdtemp(prefix="splice-backup-")
        sqlite_path = os.path.join(tmp_dir, "splice-backup.sqlite")
        out = sqlite3.connect(sqlite_path)
        manifest = {
            "generated_utc": _dt.datetime.utcnow().isoformat(),
            "source": db.engine.dialect.name,
            "tables": {},
            "binary_columns_skipped": [],
        }

        with db.engine.connect() as conn:
            for table in meta.sorted_tables:
                data_cols = []
                for c in table.columns:
                    if isinstance(c.type, LargeBinary):
                        manifest["binary_columns_skipped"].append(f"{table.name}.{c.name}")
                    else:
                        data_cols.append(c)
                if not data_cols:
                    continue
                cols = [c.name for c in data_cols]
                col_sql = ", ".join('"%s"' % c.replace('"', '""') for c in cols)
                tname = table.name.replace('"', '""')
                out.execute('CREATE TABLE "%s" (%s)' % (tname, col_sql))
                placeholders = ", ".join("?" for _ in cols)
                count = 0
                result = conn.execution_options(stream_results=True, max_row_buffer=200).execute(select(*data_cols))
                while True:
                    batch = result.fetchmany(200)
                    if not batch:
                        break
                    out.executemany(
                        'INSERT INTO "%s" (%s) VALUES (%s)' % (tname, col_sql, placeholders),
                        [tuple(_conv(v) for v in row) for row in batch],
                    )
                    count += len(batch)
                manifest["tables"][table.name] = count
        out.commit()
        out.close()

        timestamp = _dt.datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        zip_name = f"splice-backup-{timestamp}.zip"
        zip_path = os.path.join(tmp_dir, zip_name)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(sqlite_path, "splice-backup.sqlite")
            zf.writestr("manifest.json", _json.dumps(manifest, indent=2, ensure_ascii=False))
    except Exception as e:
        app.logger.exception("Falha no backup")
        flash(f"Erro ao gerar backup: {e}", "danger")
        return redirect(url_for("settings"))

    return send_file(zip_path, as_attachment=True, download_name=zip_name, mimetype="application/zip")


# ===================== v148: diagnostico da API da IA (somente leitura) =====================
@app.route("/admin/ai-ping")
@admin_required
def admin_ai_ping():
    """Faz uma chamada minima (so texto) a API da IA e devolve o status e a mensagem de erro, se houver.
    Somente leitura: nao cria, nao apaga e nao altera nada."""
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        return jsonify({"ok": False, "error": "ANTHROPIC_API_KEY nao configurada"})
    try:
        payload = {'model': 'claude-sonnet-4-6', 'max_tokens': 5,
                   'messages': [{'role': 'user', 'content': 'Responda apenas: ok'}]}
        headers = {'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'Content-Type': 'application/json'}
        resp = requests.post('https://api.anthropic.com/v1/messages', headers=headers, data=json.dumps(payload), timeout=30)
        try:
            body = resp.json()
        except Exception:
            body = {"raw": (resp.text or "")[:400]}
        err = body.get("error") if isinstance(body, dict) else None
        return jsonify({"ok": resp.status_code == 200, "status": resp.status_code, "model": payload['model'],
                        "error": err, "request_id": resp.headers.get("request-id")})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ===================== v208: cópia das fotos do banco para o R2 =====================
_fotos_lock = threading.Lock()
_fotos_st = {"running": False, "phase": "parado", "todo": None, "done": 0, "failed": 0,
             "missing": None, "lost": None, "errors": []}


def _fotos_copia_run():
    """Confere todas as fotos no R2 e envia as que faltam. NUNCA apaga nem altera a imagem no banco;
    só grava r2_key, e só depois de conferir que o arquivo enviado é igual ao original."""
    st = _fotos_st
    try:
        with app.app_context():
            c, bucket = r2_client(), r2_bucket()
            sizes, token = {}, None
            while True:
                kw = {"Bucket": bucket}
                if token:
                    kw["ContinuationToken"] = token
                resp = c.list_objects_v2(**kw)
                for o in resp.get("Contents", []) or []:
                    sizes[o["Key"]] = int(o.get("Size") or 0)
                if not resp.get("IsTruncated"):
                    break
                token = resp.get("NextContinuationToken")

            rows = db.session.query(RecordPhoto.id, RecordPhoto.r2_key,
                                    func.length(RecordPhoto.data)).order_by(RecordPhoto.id).all()
            db.session.remove()
            absent = [(i, k, n) for i, k, n in rows if not k or not sizes.get(k)]
            st["missing"] = sum(1 for _i, k, _n in absent if k)
            st["lost"] = [i for i, _k, n in absent if not n]
            todo = [i for i, _k, n in absent if n]
            st["todo"], st["phase"] = len(todo), "copiando"

            for pid in todo:
                try:
                    row = db.session.query(RecordPhoto.record_id, RecordPhoto.filename, RecordPhoto.content_type,
                                           RecordPhoto.r2_key, RecordPhoto.data).filter(RecordPhoto.id == pid).first()
                    if row is None:      # apagada enquanto rodava
                        st["done"] += 1
                        continue
                    data = bytes(row.data)
                    key = row.r2_key or r2_key_for_record_photo(row.record_id, row.filename)
                    r2_put_bytes(key, data, content_type=row.content_type or "image/jpeg")
                    if hashlib.sha256(r2_get_bytes(key)).digest() != hashlib.sha256(data).digest():
                        raise RuntimeError("arquivo enviado diferente do original")
                    if not row.r2_key:
                        RecordPhoto.query.filter(RecordPhoto.id == pid, or_(RecordPhoto.r2_key.is_(None), RecordPhoto.r2_key == "")) \
                            .update({RecordPhoto.r2_key: key}, synchronize_session=False)
                        db.session.commit()
                    st["done"] += 1
                except Exception as e:
                    db.session.rollback()
                    st["failed"] += 1
                    if len(st["errors"]) < 10:
                        st["errors"].append(f"foto {pid}: {type(e).__name__}: {str(e)[:150]}")
                finally:
                    db.session.remove()
                time.sleep(0.02)
            st["phase"] = "concluído" if not st["failed"] else "concluído com falhas"
    except Exception as e:
        st["phase"] = "parou com erro"
        st["errors"].append(f"{type(e).__name__}: {str(e)[:200]}")
        traceback.print_exc()
    finally:
        st["running"] = False
        print(f"[v208] fotos: {st['phase']} copiadas={st['done']}/{st['todo']} falhas={st['failed']} "
              f"marcadas_sem_arquivo={st['missing']} perdidas={len(st['lost'] or [])}", flush=True)


@app.route("/admin/fotos-copia", methods=["GET", "POST"])
@admin_required
def admin_fotos_copia():
    if request.method == "POST" and r2_enabled():
        with _fotos_lock:
            if not _fotos_st["running"]:
                _fotos_st.update(running=True, phase="conferindo", todo=None, done=0, failed=0,
                                 missing=None, lost=None, errors=[])
                threading.Thread(target=_fotos_copia_run, daemon=True).start()
        return redirect(url_for("admin_fotos_copia"))
    total = db.session.query(func.count(RecordPhoto.id)).scalar()
    with_key = db.session.query(func.count(RecordPhoto.id)).filter(
        RecordPhoto.r2_key.isnot(None), RecordPhoto.r2_key != "").scalar()
    return render_template("fotos_copia.html", st=_fotos_st, total=total, with_key=with_key, enabled=r2_enabled())


# ===================== v143: ver fotos que ficaram no R2 (somente leitura) =====================
@app.route("/admin/r2-record/<int:rid>")
@admin_required
def admin_r2_record(rid):
    """Lista os arquivos do R2 da pasta records/<rid>/ e mostra quais nao estao mais ligados a nenhuma foto.
    Somente leitura: nao cria, nao apaga e nao altera nada."""
    info = {"r2_enabled": r2_enabled(), "auto_photo_env_R2_BUCKET": bool(os.environ.get("R2_BUCKET")), "objects": []}
    rec = Record.query.get(rid)
    info["device"] = rec.device if rec else None
    c = r2_client()
    if c is None:
        return jsonify(info) if request.args.get("format") == "json" else ("R2 nao configurado: " + json.dumps(info), 200)
    linked = set(k for (k,) in db.session.query(RecordPhoto.r2_key).filter(RecordPhoto.record_id == rid).all() if k)
    token = None
    while True:
        kw = {"Bucket": r2_bucket(), "Prefix": f"records/{rid}/"}
        if token:
            kw["ContinuationToken"] = token
        resp = c.list_objects_v2(**kw)
        for o in resp.get("Contents", []) or []:
            k = o.get("Key") or ""
            if k.endswith("_thumb.jpg"):
                continue
            info["objects"].append({"key": k, "size": o.get("Size"), "modified": o.get("LastModified").isoformat() if o.get("LastModified") else None, "linked": k in linked})
        if resp.get("IsTruncated"):
            token = resp.get("NextContinuationToken")
        else:
            break
    info["objects"].sort(key=lambda x: x["modified"] or "")
    if request.args.get("format") == "json":
        return jsonify(info)
    rows = "".join(
        f'<div style="display:inline-block;width:240px;margin:4px;vertical-align:top;font:12px Arial">'
        f'<img src="{url_for("admin_r2_object", key=o["key"])}" style="width:240px;height:320px;object-fit:contain;background:#000"><br>'
        f'{"LIGADA" if o["linked"] else "<b style=color:red>SEM LIGACAO</b>"} · {o["modified"]}<br>{o["key"].split("/")[-1][:60]}</div>'
        for o in info["objects"])
    return f"<h3>R2 · record {rid} · {info['device']}</h3><p>{len(info['objects'])} arquivos</p>{rows}"


@app.route("/admin/r2-object")
@admin_required
def admin_r2_object():
    key = (request.args.get("key") or "").strip()
    if not key.startswith("records/"):
        abort(400)
    try:
        b = r2_get_bytes(key)
    except Exception:
        abort(404)
    resp = make_response(b)
    resp.headers["Content-Type"] = "image/jpeg"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/api/maps/<int:map_id>/bulk-device-info", methods=["POST"])
@admin_required
def api_map_bulk_device_info(map_id):
    """Admin: grava modelo da caixa / splitter em lote, casando pelo número do dispositivo.

    Só mexe nesses dois campos (não recalcula preço, não mexe em lançamento).
    splitter_name só é gravado quando o dispositivo ainda não tem splitter (a não ser overwrite_splitter=true).
    """
    mp = CompanyMap.query.get_or_404(map_id)
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    overwrite_spl = bool(payload.get("overwrite_splitter"))
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)

    def _key(name):
        return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())

    by_key = {}
    for r in q.all():
        by_key.setdefault(_key(r.device), []).append(r)
    upd_model = upd_spl = 0
    not_found = []
    for it in items:
        recs = by_key.get(_key(it.get("device")))
        if not recs:
            not_found.append(it.get("device"))
            continue
        for r in recs:
            bm = (it.get("box_model") or "").strip()[:120]
            if bm and r.box_model != bm:
                r.box_model = bm
                upd_model += 1
            sp = (it.get("splitter_name") or "").strip()[:120]
            if sp and (overwrite_spl or not (r.splitter_name or "").strip()) and r.splitter_name != sp:
                r.splitter_name = sp
                upd_spl += 1
    db.session.commit()
    return jsonify({"ok": True, "box_model_updated": upd_model, "splitter_updated": upd_spl, "not_found": not_found})


_BLE_DEBUG = {}

@app.route("/api/debug/ble", methods=["POST", "GET"])
@login_required
def api_debug_ble():
    """v176/180 — diagnóstico temporário do Bluetooth da impressora (guarda por fase: print, probe, connect)."""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        phase = str(body.get("phase") or ("connect" if "services" in body else "other"))
        _BLE_DEBUG[phase] = {"at": datetime.utcnow().isoformat() + "Z", "body": body}
        return jsonify({"ok": True})
    return jsonify(_BLE_DEBUG or {"empty": True})


@app.route("/api/maps/<int:map_id>/bulk-info", methods=["POST"])
@admin_required
def api_map_bulk_info(map_id):
    """Admin (v167): regrava só a informação (device_info) dos pins do mapa, por id.
    Não mexe em splicer, data, preço nem lançamento."""
    mp = CompanyMap.query.get_or_404(map_id)
    items = (request.get_json(silent=True) or {}).get("items") or []
    ids = [int(it.get("id")) for it in items if str(it.get("id", "")).isdigit()]
    q = Record.query.filter(Record.id.in_(ids), Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = {r.id: r for r in q.all()}
    upd, skip = 0, []
    for it in items:
        r = recs.get(int(it.get("id") or 0))
        info = str(it.get("info") or "").strip()
        if not r or not info or len(info) > 255:
            skip.append(it.get("id")); continue
        if r.device_info != info:
            r.device_info = info; upd += 1
    db.session.commit()
    return jsonify({"ok": True, "updated": upd, "skipped": skip})


@app.route("/api/maps/<int:map_id>/merge-duplicates", methods=["POST"])
@admin_required
def api_map_merge_duplicates(map_id):
    """v125 — Junta dispositivos repetidos no mesmo mapa (CC13120 x CC-13120).

    Mantém o registro com lançamento (mais fusões → mais fotos → mais novo) e leva para ele:
    fotos, dados do mapa vazios (modelo, splitter, PON, FROM/OUT, endereço...), montagem, subida e teste.
    Os outros registros do grupo são apagados (inclui lançamento repetido → evita cobrança dupla).
    ?dry=1 só mostra o que faria.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    groups = {}
    for r in q.all():
        k = _dev_norm(r.device)
        if k:
            groups.setdefault(k, []).append(r)
    counts = _device_photo_counts([r.id for g in groups.values() if len(g) > 1 for r in g])

    def _launched(r):
        return bool((r.splicer or "").strip() and (r.splicer or "").strip().upper() != "ADMIN") \
            or int(r.splices or 0) > 0 or float(r.total_usd or 0) > 0 or counts.get(r.id, 0) > 0

    copy_fields = ["box_model", "splitter_name", "pon_name", "source_from", "source_out", "device_info",
                   "geo_address", "section", "ote_label", "port_label", "ft_in", "ft_out"]
    report = []
    for k, grp in groups.items():
        if len(grp) < 2:
            continue
        grp.sort(key=lambda r: (_launched(r), int(r.splices or 0), counts.get(r.id, 0), r.id), reverse=True)
        keep, others = grp[0], grp[1:]
        item = {"device": keep.device, "keep_id": keep.id, "removed": [
            {"id": o.id, "device": o.device, "splicer": o.splicer or "", "splices": int(o.splices or 0),
             "total_usd": float(o.total_usd or 0), "photos": counts.get(o.id, 0)} for o in others]}
        report.append(item)
        if dry:
            continue
        for o in others:
            for f in copy_fields:
                if not (getattr(keep, f, None) or "") and (getattr(o, f, None) or ""):
                    setattr(keep, f, getattr(o, f))
            if not keep.mont_done_at and o.mont_done_at:
                keep.mont_done_at, keep.mont_done_by, keep.mont_list_id = o.mont_done_at, o.mont_done_by, o.mont_list_id
            if not keep.is_placed and o.is_placed:
                keep.is_placed, keep.placed_by, keep.placed_at = True, o.placed_by, o.placed_at
            if not keep.test_done and o.test_done:
                keep.test_done, keep.test_levels, keep.test_date = True, o.test_levels, o.test_date
            if keep.latitude is None and o.latitude is not None:
                keep.latitude, keep.longitude = o.latitude, o.longitude
            RecordPhoto.query.filter(RecordPhoto.record_id == o.id).update(
                {RecordPhoto.record_id: keep.id}, synchronize_session=False)
            for lst in MontagemList.query.filter(MontagemList.map_id == mp.id).all():
                ids = lst.record_ids()
                if o.id in ids:
                    new_ids = []
                    for x in ids:
                        x = keep.id if x == o.id else x
                        if x not in new_ids:
                            new_ids.append(x)
                    lst.record_ids_json = json.dumps(new_ids)
            db.session.delete(o)
    if not dry:
        db.session.commit()
    return jsonify({"ok": True, "dry": dry, "groups": len(report), "items": report})


def _photo_original_bytes(photo) -> bytes:
    if getattr(photo, "data", None) and len(photo.data) > 0:
        return photo.data
    if getattr(photo, "r2_key", None) and r2_enabled():
        try:
            return r2_get_bytes(photo.r2_key)
        except Exception:
            return b""
    return b""


def _read_stamp_splices_ai(image_bytes):
    """Lê só o número de fusões do carimbo Timemark. Retorna (int|None, nome_lido|None, erro)."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return None, None, "ANTHROPIC_API_KEY não configurada."
    try:
        img = _mont_prepare_image(image_bytes)
    except Exception as e:
        return None, None, f"imagem inválida: {e}"
    prompt = (
        "Foto de campo de fibra óptica com carimbo do app Timemark (canto inferior esquerdo).\n"
        "No carimbo, a primeira linha de texto é o NOME DA CAIXA (ex.: CC13125). Na linha LOGO ABAIXO pode haver\n"
        "um NÚMERO SOZINHO (ex.: 2) ou algo como '12 F' / '12 Fusions' — isso é a quantidade de fusões.\n"
        "Não confunda com hora, data, endereço, CEP ou GPS.\n"
        "Se não houver esse número abaixo do nome, responda fusoes=null.\n"
        "Responda APENAS JSON: {\"nome\":\"CC13125\",\"fusoes\":2}"
    )
    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            data=json.dumps({"model": "claude-sonnet-4-6", "max_tokens": 100, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(img).decode("ascii")}},
                {"type": "text", "text": prompt}]}]}),
            timeout=40,
        )
        if resp.status_code != 200:
            return None, None, f"HTTP {resp.status_code}"
        txt = ""
        for b in resp.json().get("content", []):
            if b.get("type") == "text":
                txt = b.get("text", "")
                break
        m = re.search(r"\{.*\}", txt, re.S)
        d = json.loads(m.group(0) if m else txt)
        f = d.get("fusoes")
        f = int(f) if f is not None and str(f).strip().lstrip("-").isdigit() else None
        return f, (d.get("nome") or None), None
    except Exception as e:
        return None, None, str(e)


@app.route("/api/maps/<int:map_id>/reread-splices", methods=["POST"])
@admin_required
def api_map_reread_splices(map_id):
    """v126 — Relê o nº de fusões do carimbo Timemark nas fotos já lançadas e corrige o lançamento.

    Processa em lotes (?offset=0&limit=4) para não estourar o tempo do servidor.
    Sem número no carimbo em nenhuma foto → 0 fusões. ?dry=1 só mostra.
    Recalcula o valor com a mesma regra do Foto Auto.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    offset = max(int(request.args.get("offset", 0) or 0), 0)
    limit = min(max(int(request.args.get("limit", 4) or 4), 1), 10)
    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    recs = [r for r in q.order_by(Record.id.asc()).all()
            if (r.splicer or "").strip() and (r.splicer or "").strip().upper() != "ADMIN"]
    total = len(recs)
    out = []
    for r in recs[offset:offset + limit]:
        photos = [p for p in RecordPhoto.query.filter(RecordPhoto.record_id == r.id).order_by(RecordPhoto.id.asc()).all()
                  if not p.is_test and not (p.filename or "").startswith(("placed__", "t1577__"))][:4]
        found, errs = [], []
        for ph in photos:
            b = _photo_original_bytes(ph)
            if not b:
                errs.append(f"foto {ph.id} sem arquivo")
                continue
            n, nome, err = _read_stamp_splices_ai(b)
            if err:
                errs.append(err)
            elif n is not None:
                found.append(n)
        if not photos:
            out.append({"id": r.id, "device": r.device, "old": int(r.splices or 0), "new": None, "status": "sem fotos"})
            continue
        if errs and not found and len(errs) == len(photos):
            out.append({"id": r.id, "device": r.device, "old": int(r.splices or 0), "new": None,
                        "status": "erro: " + "; ".join(errs)[:200]})
            continue
        new_val = max(found) if found else 0
        old_val = int(r.splices or 0)
        item = {"id": r.id, "device": r.device, "old": old_val, "new": new_val, "lidos": found,
                "status": "igual" if new_val == old_val else ("simulado" if dry else "corrigido")}
        if new_val != old_val and not dry:
            type_val = (r.type or "OTE").strip() or "OTE"
            included_override, included_applied, _ = resolve_included_override(
                company=r.company, project_id=r.project_id, map_obj=mp, map_val=mp.name, map_role=r.map_role)
            price_role = r.map_role if bool(getattr(mp, "mid_end_enabled", False)) else None
            is_rib, _ = device_is_ribbon(type_val, r.company, r.project_id)
            if not is_rib:
                ps, pd, tot = compute_prices(splices=new_val, device_name=type_val, company=r.company,
                                             project_id=r.project_id, included_override=included_override,
                                             map_role=price_role, ribbon_count=None)
                bc = compute_billing_codes(new_val, type_val, r.company, r.project_id, map_role=price_role, ribbon_count=None)
                r.splices = new_val
                keep_dev = float(r.price_device_usd or 0)   # mantém o valor do dispositivo já lançado
                r.price_splices_usd = ps
                r.total_usd = round(float(ps or 0) + keep_dev, 2)
                tot = r.total_usd
                r.included_splices_applied = included_applied
                r.billing_codes_json = json.dumps(bc, ensure_ascii=False) if bc else None
                item["total_usd"] = tot
            else:
                item["status"] = "ribbon (não alterado)"
        out.append(item)
    if not dry:
        db.session.commit()
    nxt = offset + limit
    return jsonify({"ok": True, "dry": dry, "total": total, "next_offset": nxt if nxt < total else None, "items": out})


@app.route("/api/maps/<int:map_id>/fill-zero-splices", methods=["POST"])
@admin_required
def api_map_fill_zero_splices(map_id):
    """v134 — Caixas JÁ LANÇADAS neste mapa com 0 fusões passam a ter N fusões (padrão 2).

    Lançada = tem splicer (que não seja ADMIN) ou foto de lançamento.
    Ribbon não é alterado. ?dry=1 só mostra a lista. Recalcula valor de fusões,
    códigos de cobrança e total com a mesma regra do lançamento; o valor do
    dispositivo já lançado é mantido.
    """
    mp = CompanyMap.query.get_or_404(map_id)
    dry = request.args.get("dry") == "1"
    try:
        new_val = int(request.args.get("value", 2) or 2)
    except Exception:
        new_val = 2
    if new_val < 1 or new_val > 288:
        return jsonify({"ok": False, "error": "Número de fusões inválido."}), 400

    q = Record.query.filter(Record.map == mp.name)
    if mp.company:
        q = q.filter(Record.company == mp.company)
    q = q.filter(or_(Record.splices.is_(None), Record.splices == 0))
    recs = q.order_by(Record.id.asc()).all()
    counts = _device_photo_counts([r.id for r in recs])

    included_override = None
    out, changed, total_before, total_after = [], 0, 0.0, 0.0
    for r in recs:
        sp = (r.splicer or "").strip()
        lancado = (sp and sp.upper() != "ADMIN") or counts.get(r.id, 0) > 0
        if not lancado:
            continue
        type_val = (r.type or "OTE").strip() or "OTE"
        is_rib, _ = device_is_ribbon(type_val, r.company, r.project_id)
        if is_rib or int(getattr(r, "ribbon_count", None) or 0) > 0:
            out.append({"id": r.id, "device": r.device, "splicer": sp, "status": "ribbon (não alterado)"})
            continue
        included_override, included_applied, _ = resolve_included_override(
            company=r.company, project_id=r.project_id, map_obj=mp, map_val=mp.name, map_role=r.map_role)
        price_role = r.map_role if bool(getattr(mp, "mid_end_enabled", False)) else None
        ps, pd, _tot = compute_prices(splices=new_val, device_name=type_val, company=r.company,
                                      project_id=r.project_id, included_override=included_override,
                                      map_role=price_role, ribbon_count=None)
        keep_dev = float(r.price_device_usd or 0)   # mantém o valor do dispositivo já lançado
        new_total = round(float(ps or 0) + keep_dev, 2)
        old_total = float(r.total_usd or 0)
        item = {"id": r.id, "device": r.device, "splicer": sp, "old": int(r.splices or 0), "new": new_val,
                "old_total": round(old_total, 2), "new_total": new_total,
                "status": "simulado" if dry else "corrigido"}
        if not dry:
            bc = compute_billing_codes(new_val, type_val, r.company, r.project_id, map_role=price_role, ribbon_count=None)
            app.logger.info("[v134 fill-zero-splices] map=%s rec=%s device=%s splices 0->%s total %.2f->%.2f by %s",
                            mp.name, r.id, r.device, new_val, old_total, new_total, current_user.username)
            r.splices = new_val
            r.price_splices_usd = ps
            r.total_usd = new_total
            r.included_splices_applied = included_applied
            r.billing_codes_json = json.dumps(bc, ensure_ascii=False) if bc else None
        changed += 1
        total_before += old_total
        total_after += new_total
        out.append(item)
    if not dry:
        db.session.commit()
    return jsonify({"ok": True, "dry": dry, "value": new_val, "count": changed,
                    "total_before": round(total_before, 2), "total_after": round(total_after, 2), "items": out})

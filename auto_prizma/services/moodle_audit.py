"""Auditoria profunda de un curso de Moodle publicado (solo lectura).

El curso se abre tal cual esta, en el navegador visible de este equipo (el
mismo perfil y login manual del cargue), y se recorre semana por semana.
Cada recurso se abre en una pestana aparte y se valida que renderice de
verdad y que el titulo que se ve al abrirlo sea el nombre que el curso
muestra. No toca nada del curso: no sube, edita ni borra.

Los reportes viven en data/reportes/moodle/<persona>/ con el prefijo
moodle-auditoria- y comparten la purga de 15 dias del resto de reportes
Moodle.
"""

import csv
import hashlib
import io
import json
import os
from urllib.parse import parse_qs, urlparse
import threading
import uuid
from datetime import datetime, timezone

from auto_prizma.core.config import DATA_DIR
from auto_prizma.core.storage import write_json_atomic, write_text_atomic
from auto_prizma.automation.content_checks import inspeccionar_pdf_bytes
from auto_prizma.domain.moodle_audit import (
    audit_row,
    es_actividad_syllabus,
    interpret_activity_probe,
    summarize_audit_rows,
)
from auto_prizma.services.moodle_resources import (
    _read_matrix,
    has_active_moodle_publish,
    local_profile_path,
    release_moodle_browser,
    validate_course_url,
)

MOODLE_AUDIT_JOBS = {}
MOODLE_AUDIT_LOCK = threading.RLock()

RUNNING_AUDIT_STATUSES = {"logging_in", "auditing", "paused"}


def start_moodle_audit(
    owner, course_url, matrix_filename="", matrix_bytes=None,
    retry_report=None, retry_report_filename="",
):
    """Lanza una auditoría; la matriz opcional es solo referencia, nunca syllabus."""
    course_url = validate_course_url(course_url)
    matrix_rows = None
    if matrix_bytes is not None:
        if len(matrix_bytes) > 20 * 1024 * 1024:
            raise ValueError("La matriz supera el límite de 20 MB.")
        matrix_filename = os.path.basename(str(matrix_filename or ""))
        if os.path.splitext(matrix_filename)[1].lower() not in {".csv", ".xlsx"}:
            raise ValueError("La matriz debe ser un archivo CSV o XLSX.")
        matrix_rows, _ = _read_matrix(matrix_filename, matrix_bytes)
        matrix_rows = [
            row for row in matrix_rows
            if not es_actividad_syllabus(row.get("title"))
        ]
        if not matrix_rows:
            raise ValueError("La matriz no contiene filas de recursos para comparar.")
    owner = str(owner or "")
    if has_active_moodle_publish(owner):
        raise ValueError(
            "Hay un Cargue Moodle en curso y usa el mismo navegador; "
            "espera a que termine o cancélalo antes de auditar."
        )
    with MOODLE_AUDIT_LOCK:
        for job in MOODLE_AUDIT_JOBS.values():
            if job.get("owner") == owner and not job.get("finished"):
                raise ValueError(
                    "Ya hay una auditoría de curso en curso; espera a que termine "
                    "o cancela la que está corriendo."
                )
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "owner": owner,
            "course_url": course_url,
            "matrix_rows": matrix_rows,
            "status": "logging_in",
            "message": "Abriendo el navegador de Moodle en este equipo…",
            "progress": {"index": 0, "total": 0, "week": "", "title": "", "phase": "Preparando"},
            "results": (
                [dict(row) for row in retry_report.get("rows", [])]
                if isinstance(retry_report, dict) else []
            ),
            "retry_report": retry_report,
            "retry_report_filename": str(retry_report_filename or ""),
            "report": None,
            "report_paths": {},
            "finished": False,
            "cancel_requested": False,
            "pause_requested": False,
            "resume_event": threading.Event(),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        job["resume_event"].set()
        MOODLE_AUDIT_JOBS[job_id] = job
    _iniciar_hilo(job)
    return job


def _iniciar_hilo(job):
    """Corre la auditoria en su propio hilo (los tests la corren en el momento)."""
    hilo = threading.Thread(
        target=_run_moodle_audit,
        args=(job,),
        daemon=True,
        name="moodle-audit-" + job["id"][:8],
    )
    job["thread"] = hilo
    hilo.start()


def get_moodle_audit_job(job_id, owner):
    job = MOODLE_AUDIT_JOBS.get(str(job_id or ""))
    if not job or job.get("owner") != str(owner or ""):
        return None
    return job


def latest_moodle_audit(owner):
    """Trabajo mas reciente de la persona (para volver a ver su reporte)."""
    owner = str(owner or "")
    trabajos = [job for job in MOODLE_AUDIT_JOBS.values() if job.get("owner") == owner]
    trabajos.sort(key=lambda job: job.get("started_at") or "", reverse=True)
    return trabajos[0] if trabajos else None


def active_moodle_audit(owner):
    """Trabajo en curso de la persona, si lo hay."""
    owner = str(owner or "")
    with MOODLE_AUDIT_LOCK:
        for job in MOODLE_AUDIT_JOBS.values():
            if job.get("owner") == owner and not job.get("finished"):
                return job
    return None


def cancel_moodle_audit(job):
    with MOODLE_AUDIT_LOCK:
        if job.get("finished"):
            raise ValueError("La auditoría ya terminó.")
        if job.get("cancel_requested"):
            return
        job["cancel_requested"] = True
        job["pause_requested"] = False
        job["resume_event"].set()
        job["message"] = (
            "Cancelando: se detendrá al terminar el recurso actual (máximo aproximado 30 s)."
        )


def pause_moodle_audit(job):
    with MOODLE_AUDIT_LOCK:
        if job.get("finished"):
            raise ValueError("La auditoría ya terminó.")
        if job.get("cancel_requested"):
            raise ValueError("La auditoría se está cancelando.")
        if job.get("pause_requested"):
            return
        job["pause_requested"] = True
        job["resume_event"].clear()
        job["message"] = "Pausando al terminar el recurso actual..."


def resume_moodle_audit(job, retry_last_failed=False):
    with MOODLE_AUDIT_LOCK:
        if job.get("finished"):
            raise ValueError("La auditoría ya terminó.")
        if job.get("cancel_requested"):
            raise ValueError("La auditoría se está cancelando.")
        job["pause_requested"] = False
        job["retry_last_failed_requested"] = bool(retry_last_failed)
        job["resume_event"].set()
        if job.get("status") == "paused":
            job["status"] = "auditing"
        job["message"] = "Reanudando la auditoría..."
        job["progress"]["phase"] = "Reanudando"


def _wait_if_paused(job):
    while True:
        with MOODLE_AUDIT_LOCK:
            if job.get("cancel_requested"):
                return False
            if not job.get("pause_requested"):
                return True
            job["status"] = "paused"
            job["message"] = "Auditoría pausada. Pulsa Continuar para seguir con el siguiente recurso."
            job["progress"]["phase"] = "Pausada"
            resume_event = job["resume_event"]
        resume_event.wait(timeout=0.25)


def public_moodle_audit_status(job):
    """Estado listo para la pagina: sin hilos ni rutas internas."""
    with MOODLE_AUDIT_LOCK:
        filas = [dict(item) for item in job.get("results") or []]
        return {
            "id": job["id"],
            "status": job.get("status"),
            "message": job.get("message", ""),
            "started_at": job.get("started_at"),
            "finished": bool(job.get("finished")),
            "cancel_requested": bool(job.get("cancel_requested")),
            "pause_requested": bool(job.get("pause_requested")),
            "course_url": job.get("course_url", ""),
            "progress": dict(job.get("progress") or {}),
            "results": filas,
        "summary": summarize_audit_rows(filas),
    }


def audit_report_from_results(results, stopped_reason="", course_name="", course_id=""):
    filas = [dict(item) for item in results]
    return {
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stoppedReason": stopped_reason,
        "courseName": str(course_name or "").strip(),
        "courseId": str(course_id or "").strip(),
        "summary": summarize_audit_rows(filas),
        "rows": filas,
    }


def _comparar_matriz(results, matrix_rows, complete=True):
    """Anota coincidencias por semana/nombre y agrega filas esperadas ausentes."""
    if matrix_rows is None:
        return

    def key(value):
        from auto_prizma.auditor.procesar import clave
        return clave(str(value or ""))

    pendientes = list(enumerate(matrix_rows))
    for actual in results:
        if actual.get("estado") == "omitido":
            continue
        semana_actual = key(actual.get("semana"))
        titulo_actual = key(actual.get("actividad"))
        coincidencia = next((
            (indice, fila) for indice, fila in pendientes
            if key(fila.get("title")) == titulo_actual
            and (not key(fila.get("week")) or key(fila.get("week")) == semana_actual)
        ), None)
        if coincidencia:
            indice, fila = coincidencia
            pendientes = [(i, item) for i, item in pendientes if i != indice]
            actual.update({
                "matriz_estado": "coincide",
                "matriz_recurso": fila.get("title", ""),
                "matriz_fila": fila.get("sourceRow", ""),
            })
        elif actual.get("estado") != "no procesado":
            actual.update({
                "matriz_estado": "no está en matriz",
                "matriz_recurso": "",
                "matriz_fila": "",
            })

    if complete:
        for _, fila in pendientes:
            results.append({
                "semana": fila.get("week", ""),
                "actividad": fila.get("title", ""),
                "tipo": fila.get("resourceType", ""),
                "estado": "falta",
                "renderiza": "",
                "titulo_interno": "",
                "coincide": None,
                "detalle": "La fila de la matriz no tiene un recurso publicado con ese nombre en Moodle.",
                "matriz_estado": "no publicado",
                "matriz_recurso": fila.get("title", ""),
                "matriz_fila": fila.get("sourceRow", ""),
            })


def write_moodle_audit_report(job, report, existing_filename=""):
    owner_hash = hashlib.sha256(str(job["owner"]).encode("utf-8")).hexdigest()[:24]
    report_dir = os.path.join(DATA_DIR, "reportes", "moodle", owner_hash)
    os.makedirs(report_dir, exist_ok=True)
    if existing_filename:
        if (
            os.path.basename(existing_filename) != existing_filename
            or not existing_filename.startswith("moodle-auditoria-")
            or not existing_filename.endswith(".json")
        ):
            raise ValueError("El reporte de auditoría no es válido para actualizar.")
        base = os.path.join(report_dir, existing_filename[:-5])
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = os.path.join(report_dir, "moodle-auditoria-" + stamp + "-" + job["id"][:8])
    json_path, csv_path = base + ".json", base + ".csv"
    write_json_atomic(json_path, report)
    headers = (
        "semana", "actividad", "tipo", "estado", "renderiza",
        "titulo_interno", "coincide", "matriz_estado", "matriz_recurso",
        "matriz_fila", "detalle",
    )
    with io.StringIO(newline="") as buffer:
        writer = csv.writer(buffer)
        writer.writerow(headers)
        for row in report.get("rows", []):
            writer.writerow([row.get(header, "") for header in headers])
        write_text_atomic(csv_path, buffer.getvalue())
    return {"jsonPath": json_path, "csvPath": csv_path}


def _mensaje_amistoso(error):
    texto = str(error)
    baja = texto.lower()
    if "login" in baja or "sesión" in baja or "sesion" in baja:
        return (
            "No se pudo abrir el curso en Moodle. Vuelve a iniciar la auditoría y "
            "espera a que cargue la sesión en la ventana de Chromium."
        )
    if "has been closed" in baja:
        return (
            "La ventana de Chromium se cerró o ya había otra abierta con la misma sesión de Moodle. "
            "Cierra las ventanas de Chromium de Moodle y vuelve a iniciar la auditoría."
        )
    if "timeout" in baja:
        return "Moodle tardó demasiado en responder. Intenta la auditoría de nuevo."
    return (texto.splitlines() or [""])[0][:200] or "Error desconocido."


def _audit_activity_row(client, nombre_semana, actividad):
    """Abre y convierte un recurso Moodle en una fila del reporte."""
    sonda = client.audit_activity(actividad["url"])
    if (sonda or {}).get("cancelled"):
        return None
    veredicto = interpret_activity_probe(sonda, actividad["titulo"])

    pdf_validacion = None
    descarga = (sonda or {}).get("download") or {}
    bytes_descargados = descarga.get("bytes")
    if (
        str(descarga.get("filename") or "").lower().endswith(".pdf")
        and isinstance(bytes_descargados, bytes)
    ):
        pdf_validacion = inspeccionar_pdf_bytes(bytes_descargados)
    pdf = (sonda or {}).get("pdf") or {}
    origen = str(pdf.get("origen") or "")
    if pdf_validacion is None and veredicto["tipo"] == "pdf" and origen and not pdf.get("embebido"):
        try:
            pdf_validacion = inspeccionar_pdf_bytes(client.fetch_bytes(origen))
        except Exception:
            pdf_validacion = None
    return audit_row(nombre_semana, actividad, veredicto, pdf_validacion)


def _retry_last_reviewed_activity(job, client, results, pendientes_por_semana):
    """Reintenta y sustituye la última fila Revisar, sin duplicar resultados."""
    with MOODLE_AUDIT_LOCK:
        resultado_index = next(
            (i for i in range(len(results) - 1, -1, -1) if results[i].get("estado") == "revisar"),
            None,
        )
        if resultado_index is None:
            return True
        anterior = results[resultado_index]
        semana = anterior.get("semana")
        titulo = anterior.get("actividad")
        actividad = next(
            (
                actividad
                for nombre_semana, actividades in pendientes_por_semana
                if nombre_semana == semana
                for actividad in actividades
                if actividad.get("titulo") == titulo
            ),
            None,
        )
        if actividad is None:
            return True
        job["message"] = "Reintentando el último recurso por revisar: " + str(titulo)
        job["progress"].update({"week": semana, "title": titulo, "phase": "Reintentando recurso"})

    fila = _audit_activity_row(client, semana, actividad)
    if fila is None:
        return False
    with MOODLE_AUDIT_LOCK:
        results[resultado_index] = fila
    return True


def _retry_unmatched_activities(job, client, results, pendientes_por_semana, total):
    """Hace una segunda pasada de filas con coincidencia negativa o no comprobable."""
    reintentos = []
    with MOODLE_AUDIT_LOCK:
        for resultado_index, resultado in enumerate(results):
            if resultado.get("estado") in {"omitido", "falta"}:
                continue
            if resultado.get("coincide") is True:
                continue
            semana = resultado.get("semana")
            titulo = resultado.get("actividad")
            actividad = next(
                (
                    actividad
                    for nombre_semana, actividades in pendientes_por_semana
                    if nombre_semana == semana
                    for actividad in actividades
                    if actividad.get("titulo") == titulo
                ),
                None,
            )
            if actividad is not None:
                reintentos.append((resultado_index, semana, actividad))

        total_con_reintentos = total + len(reintentos)
        job["progress"].update({
            "index": total,
            "total": total_con_reintentos,
            "phase": "Segunda pasada",
        })
        if reintentos:
            job["message"] = (
                "Primera pasada terminada; reintentando "
                + str(len(reintentos))
                + " recursos con coincidencia No o no comprobable..."
            )

    for numero, (resultado_index, semana, actividad) in enumerate(reintentos, start=1):
        if not _wait_if_paused(job):
            return False
        with MOODLE_AUDIT_LOCK:
            job["progress"].update({
                "index": total + numero - 1,
                "week": semana,
                "title": actividad["titulo"],
                "phase": "Reintentando coincidencia",
            })
            job["message"] = "Reintentando " + semana + ": " + actividad["titulo"]
        fila = _audit_activity_row(client, semana, actividad)
        if fila is None:
            return False
        with MOODLE_AUDIT_LOCK:
            results[resultado_index] = fila
            job["progress"]["index"] = total + numero
    return not bool(job.get("cancel_requested"))


def _run_saved_report_retry(job, client, semanas):
    """Reabre solo filas Revisar del reporte y sustituye sus resultados."""
    report = job["retry_report"]
    results = job["results"]
    targets = []
    for index, row in enumerate(results):
        if row.get("estado") != "revisar":
            continue
        targets.append((index, row))
    if not targets:
        raise ValueError("Este reporte no tiene recursos marcados Por revisar.")

    discovered = []
    for week in semanas:
        if job.get("cancel_requested"):
            return
        client.open_week_url(week["url"], week["nombre"])
        for activity in client.list_week_activities():
            discovered.append((week["nombre"], activity))

    available = list(discovered)
    retry_targets = []
    for index, row in targets:
        match_at = next((
            pos for pos, (week_name, activity) in enumerate(available)
            if week_name == row.get("semana")
            and str(activity.get("titulo") or "").strip() == str(row.get("actividad") or "").strip()
        ), None)
        if match_at is not None:
            week_name, activity = available.pop(match_at)
            retry_targets.append((index, row, week_name, activity))

    if not retry_targets:
        raise ValueError(
            "No encontré en el curso los recursos marcados Por revisar. "
            "Verifica que el enlace corresponda al mismo curso y que no hayan cambiado sus nombres."
        )

    with MOODLE_AUDIT_LOCK:
        job["status"] = "auditing"
        job["progress"].update({"index": 0, "total": len(retry_targets), "phase": "Reintentando recursos"})
        job["message"] = "Se reintentarán únicamente " + str(len(retry_targets)) + " recursos por revisar."

    previous_week = None
    for number, (index, old_row, week_name, activity) in enumerate(retry_targets, start=1):
        if not _wait_if_paused(job):
            break
        if previous_week is not None and previous_week != week_name:
            client.reset_audit_page()
        previous_week = week_name
        with MOODLE_AUDIT_LOCK:
            job["progress"].update({
                "index": number - 1, "week": week_name,
                "title": activity.get("titulo", ""), "phase": "Reintentando recurso",
            })
            job["message"] = "Reintentando " + week_name + ": " + str(activity.get("titulo") or "")
        updated = _audit_activity_row(client, week_name, activity)
        if updated is None:
            break
        for key in ("coincide", "matriz_estado", "matriz_recurso", "matriz_fila"):
            if key in old_row:
                updated[key] = old_row[key]
        with MOODLE_AUDIT_LOCK:
            results[index] = updated
            job["progress"]["index"] = number

    if job.get("cancel_requested"):
        return
    report["rows"] = [dict(row) for row in results]
    report["summary"] = summarize_audit_rows(results)
    report["lastRetriedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    paths = write_moodle_audit_report(job, report, job["retry_report_filename"])
    with MOODLE_AUDIT_LOCK:
        job.update({
            "status": "completed", "message": "Reintento terminado. Se actualizaron solo los recursos Revisar.",
            "report": report, "report_paths": paths, "finished": True,
            "progress": {
                "index": len(retry_targets), "total": len(retry_targets),
                "week": "", "title": "", "phase": "Reintento completado",
            },
        })


def _run_moodle_audit(job):
    client = None
    results = job["results"]
    try:
        profile = local_profile_path(job["owner"])
        with MOODLE_AUDIT_LOCK:
            job["message"] = (
                "Iniciando sesión en Moodle en la ventana visible de Chromium..."
            )
            job["progress"].update({"phase": "Esperando inicio de sesión"})

        from auto_prizma.automation.moodle.client import MoodleClient

        # El último cargue deja su ventana abierta con este mismo perfil: hay que cerrarla antes.
        if not release_moodle_browser(job["owner"]):
            raise RuntimeError(
                "No se pudo cerrar la ventana de Chromium del Cargue Moodle. "
                "Ciérrala a mano y vuelve a iniciar la auditoría."
            )
        client = MoodleClient.launch(
            job["course_url"], profile,
            cancel_check=lambda: bool(job.get("cancel_requested")),
            enable_edit_mode=False,
        )

        with MOODLE_AUDIT_LOCK:
            job["message"] = "Leyendo las semanas del curso..."
            job["progress"].update({"phase": "Leyendo semanas del curso"})
        semanas = client.list_weeks()
        try:
            job["course_name"] = str(client.page.title() or "").strip()
        except Exception:
            job["course_name"] = ""
        if not semanas:
            raise RuntimeError("No encontré semanas en el curso de Moodle; revisa el enlace.")
        if job.get("retry_report") is not None:
            _run_saved_report_retry(job, client, semanas)
            return

        # Descubrimiento primero: el total fija la barra de avance antes de
        # abrir actividad por actividad (que es lo lento).
        pendientes_por_semana = []
        for semana in semanas:
            if job.get("cancel_requested"):
                break
            with MOODLE_AUDIT_LOCK:
                job["progress"].update({"week": semana["nombre"], "phase": "Leyendo recursos"})
            client.open_week_url(semana["url"], semana["nombre"])
            actividades = client.list_week_activities()
            pendientes_por_semana.append((semana["nombre"], actividades))

        total = sum(len(actividades) for _, actividades in pendientes_por_semana)
        with MOODLE_AUDIT_LOCK:
            job["progress"].update({"total": total, "week": "", "phase": "Auditando recursos"})
            job["message"] = (
                "El curso tiene " + str(total) + " recursos; abriendo uno a uno..."
                if total else "El curso no muestra recursos en sus semanas."
            )

        indice = 0
        semana_anterior = None
        for nombre_semana, actividades in pendientes_por_semana:
            if not _wait_if_paused(job):
                break
            if semana_anterior is not None and nombre_semana != semana_anterior:
                # Empezar cada semana con una pestaña de recurso nueva evita
                # arrastrar navegación/iframes pendientes de la semana previa.
                client.reset_audit_page()
                with MOODLE_AUDIT_LOCK:
                    job["message"] = "Preparando " + nombre_semana + "..."
                    job["progress"].update({
                        "week": nombre_semana,
                        "title": "",
                        "phase": "Cambiando de semana",
                    })
            semana_anterior = nombre_semana
            for actividad in actividades:
                if not _wait_if_paused(job):
                    break
                with MOODLE_AUDIT_LOCK:
                    retry_last_failed = bool(job.pop("retry_last_failed_requested", False))
                if retry_last_failed and not _retry_last_reviewed_activity(
                    job, client, results, pendientes_por_semana
                ):
                    break
                indice += 1

                if es_actividad_syllabus(actividad.get("titulo")):
                    with MOODLE_AUDIT_LOCK:
                        results.append({
                            "semana": nombre_semana,
                            "actividad": actividad["titulo"],
                            "tipo": actividad.get("tipo", ""),
                            "estado": "omitido",
                            "renderiza": "",
                            "titulo_interno": "",
                            "coincide": None,
                            "detalle": "Syllabus omitido por solicitud: la auditoría no lo abrió ni descargó.",
                        })
                    continue

                with MOODLE_AUDIT_LOCK:
                    job["status"] = "auditing"
                    job["message"] = "Revisando " + nombre_semana + ": " + actividad["titulo"]
                    job["progress"].update({
                        "index": indice,
                        "total": total,
                        "week": nombre_semana,
                        "title": actividad["titulo"],
                        "phase": "Abriendo el recurso",
                    })

                fila = _audit_activity_row(client, nombre_semana, actividad)
                if fila is None:
                    break
                with MOODLE_AUDIT_LOCK:
                    results.append(fila)

        if not job.get("cancel_requested"):
            _retry_unmatched_activities(
                job, client, results, pendientes_por_semana, total
            )

        cancelled = bool(job.get("cancel_requested"))
        _comparar_matriz(
            results,
            job.get("matrix_rows"),
            complete=not cancelled,
        )
        report = audit_report_from_results(
            results,
            "Cancelado por el usuario." if cancelled else "",
            course_name=job.get("course_name", ""),
            course_id=(parse_qs(urlparse(job.get("course_url", "")).query).get("id") or [""])[0],
        )
        paths = write_moodle_audit_report(job, report)
        with MOODLE_AUDIT_LOCK:
            job.update({
                "status": "cancelled" if cancelled else "completed",
                "message": (
                    "Auditoría cancelada por el usuario." if cancelled else
                    "Auditoría del curso terminada."
                ),
                "report": report,
                "report_paths": paths,
                "finished": True,
                "progress": {
                    "index": len(results),
                    "total": len(results),
                    "week": "",
                    "title": "",
                    "phase": "Cancelado" if cancelled else "Completado",
                },
            })
    except Exception as exc:
        cancelled = bool(job.get("cancel_requested"))
        message = "Auditoría cancelada por el usuario." if cancelled else _mensaje_amistoso(exc)
        report = None
        paths = {}
        try:
            if job.get("retry_report") is not None:
                report = job["retry_report"]
                owner_hash = hashlib.sha256(str(job["owner"]).encode("utf-8")).hexdigest()[:24]
                report_base = os.path.join(
                    DATA_DIR, "reportes", "moodle", owner_hash,
                    job["retry_report_filename"][:-5],
                )
                paths = {"jsonPath": report_base + ".json", "csvPath": report_base + ".csv"}
            else:
                _comparar_matriz(results, job.get("matrix_rows"), complete=False)
                report = audit_report_from_results(
                    results, "Cancelado por el usuario." if cancelled else message,
                    course_name=job.get("course_name", ""),
                    course_id=(parse_qs(urlparse(job.get("course_url", "")).query).get("id") or [""])[0],
                ) if results else None
                paths = write_moodle_audit_report(job, report) if report else {}
        except Exception:
            # Un fallo secundario al construir/guardar el reporte tampoco debe
            # escapar del worker ni dejar el estado "en curso".
            if not cancelled:
                message = (
                    "La auditoría terminó con error y no se pudo guardar el reporte. "
                    "Puedes iniciar otra auditoría."
                )
            report = None
            paths = {}
        with MOODLE_AUDIT_LOCK:
            job.update({
                "status": "cancelled" if cancelled else "error",
                "message": message,
                "report": report,
                "report_paths": paths,
                "finished": True,
            })
    finally:
        # Si falla incluso la construcción/escritura del reporte dentro del
        # except, no dejar el trabajo marcado como activo: la página seguiría
        # consultando /estado para siempre.
        with MOODLE_AUDIT_LOCK:
            if not job.get("finished"):
                cancelled = bool(job.get("cancel_requested"))
                job.update({
                    "status": "cancelled" if cancelled else "error",
                    "message": (
                        "Auditoría cancelada por el usuario."
                        if cancelled else
                        "La auditoría se interrumpió por un error interno. "
                        "Inicia otra auditoría o revisa el registro del servidor."
                    ),
                    "finished": True,
                    "progress": {
                        **(job.get("progress") or {}),
                        "phase": "Cancelado" if cancelled else "Error",
                    },
                })
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

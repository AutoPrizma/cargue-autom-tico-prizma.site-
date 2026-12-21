"""Cargue Moodle: solo el rechazo en rojo de Moodle es un error; los guardados lentos se comprueban."""

import uuid

from auto_prizma.services import moodle_resources


def _job():
    return {
        "id": uuid.uuid4().hex,
        "owner": "adminlocal",
        "course_url": "https://prizma.americana.edu.co/course/view.php?id=" + uuid.uuid4().hex,
        "status": "queued",
        "progress": {"index": 0, "total": 0, "week": "", "title": "", "phase": ""},
        "live_results": [],
        "cancel_requested": False,
        "pause_requested": False,
    }


def _entries(*titles):
    return [
        {
            "key": uuid.uuid4().hex + ":" + str(index), "previewKey": str(index), "sourceRow": index,
            "week": "Semana 1", "title": title, "kind": "h5p",
            "destination": {"module": "h5p", "block": "digital"}, "path": title + ".h5p",
        }
        for index, title in enumerate(titles, start=2)
    ]


def _error(message, code=""):
    error = RuntimeError(message)
    if code:
        error.code = code
    return error


class _Client:
    """Cliente simulado; `failures` define qué pasa en cada intento de publicar."""

    def __init__(self, failures=None, found_after_save=None):
        self.failures = list(failures or [])
        self.found_after_save = found_after_save
        self.saved = False
        self.events = []

    def open_course(self, url):
        self.events.append("course")

    def open_week(self, week):
        self.events.append("week")

    def find_existing_resource(self, *args):
        self.events.append("find")
        return self.found_after_save if self.saved else None

    def publish(self, entry, on_before_save=None):
        self.events.append("publish")
        failure = self.failures.pop(0) if self.failures else None
        if failure and failure[0] == "before-save":
            raise failure[1]
        on_before_save and on_before_save()
        self.saved = True
        if failure and failure[0] == "after-save":
            raise failure[1]
        return "777"


class _Worker:
    def __init__(self, client):
        self.client = client

    def get_client(self, *args):
        return self.client


def _run(client, entries):
    job = _job()
    moodle_resources._run_moodle_publish(job, "batch", entries, _Worker(client))
    return job


def test_slow_save_found_in_the_week_counts_as_loaded():
    timeout = _error("Moodle no regresó al curso en 180 s después de guardar.", "SAVE_NOT_CONFIRMED")
    client = _Client(failures=[("after-save", timeout)], found_after_save="555")

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "Cargado"
    assert "tardó en responder" in job["live_results"][0]["detail"]
    assert client.events.count("publish") == 1  # nunca se vuelve a subir tras pulsar Guardar


def test_slow_save_not_found_still_asks_for_review():
    timeout = _error("Moodle no regresó al curso.", "SAVE_NOT_CONFIRMED")
    client = _Client(failures=[("after-save", timeout)], found_after_save=None)

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "Revisar en Prizma"
    assert client.events.count("publish") == 1


def test_red_form_error_is_not_loaded_and_not_rechecked():
    form_error = _error("Moodle mostró un error en el formulario y no guardó: Falta el archivo", "MOODLE_FORM_ERROR")
    client = _Client(failures=[("after-save", form_error)], found_after_save="555")

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "No cargado"
    assert client.events.count("publish") == 1


def test_rejected_h5p_package_is_not_retried():
    rejected = _error("Paquete H5P rechazado (x.h5p): Moodle no permitió content/.", "H5P_PACKAGE_VALIDATION_FAILED")
    client = _Client(failures=[("before-save", rejected)])

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "No cargado"
    assert client.events.count("publish") == 1


def test_failure_before_save_is_retried_once():
    chooser = _error('Locator.wait_for: Timeout 15000ms exceeded. waiting for "Contenido interactivo"')
    client = _Client(failures=[("before-save", chooser)])

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "Cargado"
    assert client.events.count("publish") == 2


def test_missing_save_button_is_retried_and_then_not_loaded():
    missing = _error("No apareció el botón «Guardar cambios y regresar al curso»; no se guardó nada.", "SAVE_BUTTON_NOT_FOUND")
    client = _Client(failures=[("before-save", missing), ("before-save", missing)])

    job = _run(client, _entries("Uno"))

    assert job["live_results"][0]["status"] == "No cargado"
    assert client.events.count("publish") == 2


def test_course_is_not_reloaded_between_resources():
    client = _Client()

    job = _run(client, _entries("Uno", "Dos", "Tres"))

    assert [item["status"] for item in job["live_results"]] == ["Cargado"] * 3
    assert client.events.count("course") == 1
    assert client.events.count("week") == 3

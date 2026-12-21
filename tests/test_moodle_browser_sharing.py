"""El Cargue Moodle y la auditoría comparten perfil: nunca deben abrir dos Chromium a la vez."""

import threading
import uuid

import pytest

from auto_prizma.automation.moodle import client as moodle_client
from auto_prizma.services import moodle_audit, moodle_resources

COURSE = "https://prizma.americana.edu.co/course/view.php?id=42"


class _PublishClient:
    """Navegador que el cargue dejó abierto; anota desde qué hilo se cierra."""

    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append(("close", threading.current_thread()))


def _owner():
    return "persona-" + uuid.uuid4().hex


def test_audit_closes_the_browser_left_open_by_the_upload_before_launching(monkeypatch):
    owner = _owner()
    events = []
    worker = moodle_resources._worker_for(owner)
    worker.client = _PublishClient(events)

    def launch(*_args, **_kwargs):
        events.append(("launch", None))
        raise RuntimeError("fin de la prueba")

    monkeypatch.setattr(moodle_client.MoodleClient, "launch", launch)
    job = moodle_audit.start_moodle_audit(owner, COURSE)
    job["thread"].join(30)

    assert [name for name, _ in events] == ["close", "launch"]
    # Playwright síncrono solo admite cerrarse desde el hilo que lo abrió.
    assert events[0][1] is worker.thread
    assert worker.client is None
    assert worker.thread.is_alive()


def test_audit_is_rejected_while_an_upload_is_running(monkeypatch):
    owner = _owner()
    job_id = uuid.uuid4().hex
    monkeypatch.setitem(
        moodle_resources.MOODLE_JOBS, job_id, {"id": job_id, "owner": owner, "status": "publishing"}
    )
    with pytest.raises(ValueError, match="Cargue Moodle en curso"):
        moodle_audit.start_moodle_audit(owner, COURSE)


def test_upload_is_rejected_while_an_audit_is_running(monkeypatch):
    owner = _owner()
    monkeypatch.setitem(
        moodle_audit.MOODLE_AUDIT_JOBS, uuid.uuid4().hex, {"owner": owner, "finished": False}
    )
    monkeypatch.setattr(moodle_resources, "publishable_entries", lambda job, keys: [{"key": "a", "week": "Semana 1"}])
    job = {"owner": owner, "course_url": COURSE, "matrix_filename": "m.csv", "status": "preview"}
    with pytest.raises(ValueError, match="auditoría de curso Moodle en curso"):
        moodle_resources.start_moodle_publish(job, "batch", ["a"])
    assert job["status"] == "preview"


def test_closed_browser_error_is_explained_in_plain_language():
    message = moodle_audit._mensaje_amistoso(
        RuntimeError("BrowserType.launch_persistent_context: Target page, context or browser has been closed")
    )
    assert "Cierra las ventanas de Chromium" in message
    assert "launch_persistent_context" not in message

import re
from unittest.mock import Mock, patch

from auto_prizma.automation.moodle import client as cliente_moodle
from auto_prizma.automation.moodle.client import MoodleClient


def test_adds_resource_before_following_moodle_block_in_active_section():
    events = []

    class Locator:
        count_value = 1

        @property
        def first(self):
            return self

        def count(self):
            return self.count_value

        def nth(self, _index):
            return self

        def wait_for(self, **options):
            events.append(("wait", options))

        def is_visible(self):
            return True

        def scroll_into_view_if_needed(self):
            events.append(("scroll",))

        def evaluate(self, script):
            events.append(("click", script))

    destination = Locator()
    add = Locator()

    class Page:
        def get_by_text(self, text, exact=False):
            assert text == "Recurso educativo audiovisual"
            assert exact is True
            return destination

        def locator(self, selector):
            assert selector == (
                'button[data-action="open-chooser"][data-sectionid="81"]'
                '[aria-label*="Recurso educativo audiovisual"]'
            )
            return add

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client.current_week = "Semana 1"
    client.current_section_id = "81"
    client.unavailable_destination_blocks = {}

    client.begin_add_resource("digital")

    assert events[-2][0] == "scroll"
    assert events[-1] == ("click", "element => element.click()")


def test_save_marks_pending_then_waits_and_verifies_like_original_flow():
    events = []

    class Locator:
        def __init__(self, present=True):
            self.present = present
            self.first = self

        def count(self):
            return int(self.present)

        def nth(self, _index):
            return self

        def is_visible(self):
            return self.present

        def is_checked(self):
            return False

        def click(self, **options):
            events.append(("save-click", options))

    class Page:
        url = "https://prizma.americana.edu.co/course/modedit.php"

        def locator(self, selector):
            # El botón se busca primero por su nombre interno submitbutton2.
            return Locator("submitbutton2" in selector)

        def get_by_role(self, role, name=None):
            if role == "button" and name.fullmatch("Guardar cambios y volver al curso"):
                return Locator()
            if role == "button":
                assert not name.fullmatch("Guardar cambios y mostrar")
            return Locator(False)

        def evaluate(self, script):
            events.append(("scroll-bottom", script))

        def wait_for_timeout(self, milliseconds):
            events.append(("pause", milliseconds))

        def wait_for_url(self, url, **options):
            events.append(("return-to-course", options))
            self.url = "https://prizma.americana.edu.co/course/view.php?id=1"

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client._verify_published = lambda title, module, count: events.append(("verify", title, module, count)) or "verified-h5p-1"
    result = client._save_and_verify(
        "Infografía de ejemplo",
        "h5p",
        0,
        on_before_save=lambda: events.append(("mark-pending",)),
    )

    assert result == "verified-h5p-1"
    assert events.index(("mark-pending",)) < next(i for i, event in enumerate(events) if event[0] == "save-click")
    assert ("pause", 1000) in events
    assert ("pause", 1500) in events
    assert events[-1] == ("verify", "Infografía de ejemplo", "h5p", 0)


def test_missing_save_button_reports_buttons_and_does_not_mark_pending():
    events = []

    class Missing:
        first = None

        def __init__(self):
            self.first = self

        def count(self):
            return 0

        def is_checked(self):
            return False

    class Page:
        url = "https://prizma.americana.edu.co/course/modedit.php?add=resource"

        def locator(self, selector):
            return Missing()

        def get_by_role(self, role, name=None):
            return Missing()

        def wait_for_timeout(self, milliseconds):
            pass

        def evaluate(self, script):
            return ["Cancelar", "Guardar y mostrar"]

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    try:
        client._save_and_verify("Recurso", "file", 0, on_before_save=lambda: events.append("mark-pending"))
    except RuntimeError as exc:
        assert exc.code == "SAVE_BUTTON_NOT_FOUND"
        assert "Guardar y mostrar" in str(exc)
        assert "/course/modedit.php" in str(exc)
    else:
        raise AssertionError("debía fallar sin botón de guardar")
    assert events == []  # no se marcó como pendiente: no se pulsó Guardar


def test_save_button_matches_text_variant_when_internal_name_is_missing():
    class Button:
        def __init__(self, present):
            self.present = present

        def count(self):
            return int(self.present)

        def nth(self, _index):
            return self

        def is_visible(self):
            return self.present

    names = []

    class Page:
        def locator(self, selector):
            return Button(False)

        def get_by_role(self, role, name=None):
            names.append(name)
            return Button(bool(name.search("Guardar cambios y volver al curso")))

        def wait_for_timeout(self, milliseconds):
            pass

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    assert client._find_save_button() is not None
    assert names[0].search("Save and return to course")


def test_clicks_the_visible_upload_tab_and_waits_for_the_h5p_file_prompt():
    events = []

    class Locator:
        def __init__(self, name):
            self.first = self
            self.name = name

        def wait_for(self, **options):
            events.append((self.name, options))

    class Editor:
        def locator(self, selector):
            assert selector == "text=Create Content"
            return Locator("wait-create-content")

        def evaluate(self, script):
            # Como MOODLE: clic en la pestaña "Upload"; el radio oculto solo como respaldo.
            assert "textContent.trim() === 'Upload'" in script
            assert script.index("textContent.trim() === 'Upload'") < script.index('input[value="upload"]')
            events.append(("click-upload-tab",))

        def get_by_text(self, text):
            assert "Upload an H5P file" in str(text)
            return Locator("wait-prompt")

    client = MoodleClient.__new__(MoodleClient)
    client.page = object()
    client._select_h5p_upload_mode(Editor())

    assert events == [
        ("wait-create-content", {"state": "visible", "timeout": 15_000}),
        ("click-upload-tab",),
        ("wait-prompt", {"state": "visible", "timeout": 15_000}),
    ]


def test_launch_keeps_the_original_visible_moodle_browser_settings(tmp_path):
    page = Mock()
    page.evaluate.return_value = {"authenticated": True}
    context = Mock()
    context.pages = [page]
    playwright = Mock()
    playwright.chromium.launch_persistent_context.return_value = context

    with patch("auto_prizma.automation.moodle.client.sync_playwright") as start:
        start.return_value.start.return_value = playwright
        with patch.object(MoodleClient, "ensure_edit_mode") as ensure_edit:
            client = MoodleClient.launch(
                "https://prizma.americana.edu.co/course/view.php?id=42",
                str(tmp_path / "profile"),
                enable_edit_mode=False,
            )

    kwargs = playwright.chromium.launch_persistent_context.call_args.kwargs
    assert kwargs["headless"] is False
    assert set(kwargs) == {"headless"}
    assert client.page is page
    assert page.goto.call_count == 2
    ensure_edit.assert_not_called()


def test_h5p_upload_sets_the_file_input_then_uses_the_package_like_original():
    events = []

    class Locator:
        def __init__(self, name):
            self.first = self
            self.name = name

        def wait_for(self, **options):
            events.append(("wait-" + self.name, options))

        def set_input_files(self, path):
            events.append(("set-files", path))

        def click(self, **options):
            events.append(("click-" + self.name,))

        def is_visible(self):
            return True

    class Editor:
        def locator(self, selector):
            assert selector == 'input[type="file"]'
            return Locator("file-input")

        def get_by_role(self, role, name):
            assert role == "button"
            assert name.pattern == "^Use$"
            return Locator("use")

        def get_by_text(self, text):
            return Locator("success")

        def wait_for_timeout(self, milliseconds):
            events.append(("pause", milliseconds))

    client = MoodleClient.__new__(MoodleClient)
    client.page = object()
    client._h5p_validation_error = lambda path: ""
    client._upload_h5p_file(Editor(), "C:/resources/example.h5p")

    assert events[0] == ("wait-file-input", {"state": "attached", "timeout": 15_000})
    assert events[1] == ("set-files", "C:/resources/example.h5p")
    assert ("click-use",) in events
    # Sin pausas fijas largas: «Use» y el aviso de éxito ya visibles → solo la pausa final corta.
    assert [event for event in events if event[0] == "pause"] == [("pause", 1500)]


def test_h5p_rejected_package_cancels_the_form():
    class Locator:
        def __init__(self):
            self.first = self

        def wait_for(self, **options):
            pass

        def set_input_files(self, path):
            pass

    class Editor:
        def locator(self, selector):
            return Locator()

        def wait_for_timeout(self, milliseconds):
            pass

    cancelled = []
    client = MoodleClient.__new__(MoodleClient)
    client.page = object()
    client._h5p_editor_frame = lambda: Editor()
    client._select_h5p_upload_mode = lambda editor: None
    client._h5p_validation_error = lambda path: "Paquete H5P rechazado (x.h5p): Moodle no permitió a.js."
    client._cancel_h5p_form = lambda: cancelled.append(True)

    try:
        client._upload_h5p("Recurso", "x.h5p")
    except ValueError as exc:
        assert exc.code == "H5P_PACKAGE_VALIDATION_FAILED"
    else:
        raise AssertionError("debía rechazar el paquete")
    assert cancelled == [True]


def test_h5p_publish_does_not_fill_the_name_like_original():
    events = []
    client = MoodleClient.__new__(MoodleClient)

    class Page:
        def get_by_text(self, text, exact=False):
            return Mock(count=Mock(return_value=0))

    client.page = Page()
    client.begin_add_resource = lambda block: events.append(("add", block))
    client._open_resource_type = lambda module: events.append(("type", module))
    client._fill_name = lambda title: events.append(("name", title))
    client._upload_h5p = lambda title, path: events.append(("h5p", title, path))
    client._save_and_verify = lambda title, module, count, on_before_save=None: "42"

    entry = {"title": "Infografía", "path": "C:/r/i.h5p", "destination": {"block": "digital", "module": "h5p"}}
    assert client.publish(entry) == "42"
    assert events == [("add", "digital"), ("type", "h5p"), ("h5p", "Infografía", "C:/r/i.h5p")]


def test_open_course_turns_on_edit_mode_before_working():
    events = []
    state = {"checked": False}

    class Toggle:
        first = None

        def __init__(self):
            self.first = self

        def count(self):
            return 1

        def wait_for(self, **options):
            pass

        def is_checked(self):
            return state["checked"]

        def click(self):
            events.append("click-edit-mode")
            state["checked"] = True

    class Page:
        def evaluate(self, script):
            return {"authenticated": True, "loginError": ""}

        def goto(self, url, **options):
            events.append("goto")
            self.url = url

        def get_by_text(self, text, exact=False):
            return Mock()

        def locator(self, selector):
            assert 'input[name="setmode"]' in selector
            return Toggle()

        def wait_for_timeout(self, milliseconds):
            pass

        def wait_for_load_state(self, state_name):
            pass

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client.open_course("https://prizma.americana.edu.co/course/view.php?id=1")
    assert events == ["goto", "click-edit-mode"]

    # Si ya está en el curso y el modo está activo, no recarga ni lo apaga.
    client.open_course("https://prizma.americana.edu.co/course/view.php?id=1")
    assert events == ["goto", "click-edit-mode"]


def test_open_week_reuses_the_current_section_without_reloading():
    class Page:
        url = "https://prizma.americana.edu.co/course/view.php?id=1&section=3"

        def evaluate(self, script, week):
            assert week == "Semana 2"
            return self.url

        def goto(self, *_args, **_kwargs):
            raise AssertionError("No debe recargar la sección que ya está abierta")

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client._wait_for_week_content = Mock()

    client.open_week("Semana 2")

    assert client.current_week == "Semana 2"
    assert client.current_section_id == "3"
    client._wait_for_week_content.assert_called_once_with()


def test_login_wait_does_not_depend_on_spanish_course_label():
    states = iter([
        {"authenticated": False, "loginError": ""},
        {"authenticated": True, "loginError": ""},
    ])

    class Page:
        def evaluate(self, _script):
            return next(states)

        def wait_for_timeout(self, _milliseconds):
            pass

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client._wait_for_manual_login()


def test_auditoria_captura_descarga_directa_y_descarta_la_pestana_de_descarga(tmp_path):
    pdf = tmp_path / "guia.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")

    class Download:
        suggested_filename = "guia.pdf"

        def path(self):
            return str(pdf)

    class Page:
        def __init__(self):
            self.handlers = {}
            self.goto_count = 0
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def on(self, name, callback):
            self.handlers[name] = callback

        def remove_listener(self, name, callback):
            if self.handlers.get(name) is callback:
                self.handlers.pop(name)

        def goto(self, *_args, **_kwargs):
            self.goto_count += 1
            raise RuntimeError("Download is starting")

        def wait_for_event(self, event, timeout):
            assert event == "download"
            assert timeout == 3_000
            descarga = Download()
            self.handlers["download"](descarga)
            return descarga

    class Context:
        def __init__(self):
            self.pages = []

        def new_page(self):
            page = Page()
            self.pages.append(page)
            return page

    context = Context()
    client = MoodleClient(context, object())

    primero = client.audit_activity("https://moodle/recurso-1")
    segundo = client.audit_activity("https://moodle/recurso-2")

    assert primero["download"]["filename"] == "guia.pdf"
    assert primero["download"]["bytes"] == b"%PDF-1.4 test"
    assert segundo["download"]["bytes"] == b"%PDF-1.4 test"
    assert len(context.pages) == 2
    assert context.pages[0].closed is True


def test_auditoria_reintenta_navegacion_h5p_abortada():
    class Page:
        def __init__(self, fail_first=False):
            self.handlers = {}
            self.goto_count = 0
            self.waits = []
            self.closed = False
            self.fail_first = fail_first

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def on(self, name, callback):
            self.handlers[name] = callback

        def remove_listener(self, name, _callback):
            self.handlers.pop(name, None)

        def goto(self, *_args, **_kwargs):
            self.goto_count += 1
            if self.fail_first and self.goto_count == 1:
                raise RuntimeError("net::ERR_ABORTED; navigating to H5P")

        def wait_for_timeout(self, milliseconds):
            self.waits.append(milliseconds)

        def wait_for_load_state(self, *_args, **_kwargs):
            pass

        def wait_for_function(self, *_args, **_kwargs):
            pass

        def evaluate(self, _script):
            return {"title": "Recurso H5P", "rendered": True}

    class Context:
        def __init__(self):
            self.pages = []

        def new_page(self):
            page = Page(fail_first=not self.pages)
            self.pages.append(page)
            return page

    context = Context()
    client = MoodleClient(context, object())
    client._cancel_requested = lambda: False

    result = client.audit_activity("https://moodle/mod/hvp/view.php?id=123")

    assert result["title"] == "Recurso H5P"
    assert len(context.pages) == 2
    assert context.pages[0].closed is True
    assert client.audit_page.goto_count == 1
    assert 2_000 in client.audit_page.waits


def test_auditoria_reintenta_si_playwright_agota_tiempo_de_navegacion():
    class Page:
        def __init__(self, fail_first=False):
            self.handlers = {}
            self.goto_count = 0
            self.waits = []
            self.closed = False
            self.fail_first = fail_first

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True

        def on(self, name, callback):
            self.handlers[name] = callback

        def remove_listener(self, name, _callback):
            self.handlers.pop(name, None)

        def goto(self, *_args, **_kwargs):
            self.goto_count += 1
            if self.fail_first and self.goto_count == 1:
                raise cliente_moodle.PlaywrightTimeoutError("navigation timeout")

        def wait_for_timeout(self, milliseconds):
            self.waits.append(milliseconds)

        def wait_for_load_state(self, *_args, **_kwargs):
            pass

        def wait_for_function(self, *_args, **_kwargs):
            pass

        def evaluate(self, _script):
            return {"title": "Recurso", "rendered": True}

    class Context:
        def __init__(self):
            self.pages = []

        def new_page(self):
            page = Page(fail_first=not self.pages)
            self.pages.append(page)
            return page

    context = Context()
    client = MoodleClient(context, object())
    client._cancel_requested = lambda: False

    result = client.audit_activity("https://moodle/mod/resource/view.php?id=123")

    assert result["title"] == "Recurso"
    assert len(context.pages) == 2
    assert context.pages[0].closed is True
    assert client.audit_page.goto_count == 1
    assert 2_000 in client.audit_page.waits


def test_existing_resource_is_found_by_truncated_activity_name_in_one_query():
    calls = []

    class Cards:
        def evaluate_all(self, script):
            calls.append("cards")
            return [
                {"id": "module-9", "cmid": "", "names": ["Otro recurso de la semana"], "text": "Otro recurso"},
                {"id": "module-77", "cmid": "", "names": ["Metodología de análisis jurídico de operac"], "text": "x"},
            ]

    class Page:
        def locator(self, selector):
            return Cards()

    client = MoodleClient.__new__(MoodleClient)
    client.page = Page()
    client._wait_for_week_content = lambda: None
    found = client.find_existing_resource("Metodología de análisis jurídico de operaciones empresariales.")
    assert found == "77"
    assert calls == ["cards"]  # una sola consulta para todas las tarjetas

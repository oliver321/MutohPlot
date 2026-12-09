import threading
import time

import pytest

from mutohplot.hardware_settings import HardwareSettingsStore
from mutohplot.job_history import JobHistory
from mutohplot.web import PAGE, PlotState, WebApplication, _conversion_args, render_page
from mutohplot.web_profiles import PenProfileStore, standard_profile

SIMPLE_HPGL = "IN;SP1;PA0,0;PD4000,2000;PU;"
SIMPLE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="50mm">
<line x1="0" y1="0" x2="100" y2="50" stroke="red"/>
</svg>"""


@pytest.fixture(autouse=True)
def isolated_job_history(monkeypatch, tmp_path):
    monkeypatch.setenv("MUTOHPLOT_JOB_HISTORY", str(tmp_path / "default-jobs.json"))
    monkeypatch.setenv("MUTOHPLOT_PREPARED_QUEUE", str(tmp_path / "default-queue.json"))
    monkeypatch.setenv(
        "MUTOHPLOT_CALIBRATION_PROFILES", str(tmp_path / "calibration-profiles.json")
    )
    monkeypatch.setenv("MUTOHPLOT_HARDWARE_SETTINGS", str(tmp_path / "hardware.json"))


def test_status_exposes_installed_version():
    snapshot = PlotState().snapshot()

    assert snapshot["version"]
    assert 'id="version"' in PAGE
    assert "s.version" in PAGE
    assert "/ttyUSB|ttyACM/" in PAGE


def test_prepare_returns_a3_preview_and_plot_token(tmp_path):
    jobs = JobHistory(tmp_path / "jobs.json")
    app = WebApplication(job_history=jobs)

    result = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})

    assert result["token"]
    assert result["name"] == "test.hpgl"
    assert result["polylines"] == 1
    assert result["bytes"] > 0
    assert result["preview_url"] == f"/api/preview/{result['token']}"
    preview = app.state.prepared[result["token"]].preview_svg
    assert "<svg" in preview
    assert 'width="297.0mm"' in preview
    assert result["token"] in app.state.prepared
    assert jobs.snapshot()[0]["status"] == "prepared"


def test_prepare_keeps_multiple_jobs_in_queue():
    app = WebApplication()
    first = app.prepare("one.hpgl", SIMPLE_HPGL, {"optimize": False})
    second = app.prepare("two.hpgl", SIMPLE_HPGL, {"optimize": False})

    assert first["token"] in app.state.prepared
    assert second["token"] in app.state.prepared
    assert [item["name"] for item in app.queue_snapshot()] == ["one.hpgl", "two.hpgl"]
    assert app.queue_snapshot()[0]["position"] == 1
    assert app.queue_snapshot()[0]["plot_width_mm"] > 0
    assert app.queue_snapshot()[0]["plot_height_mm"] > 0
    assert app.queue_snapshot()[0]["source_bytes"] == len(SIMPLE_HPGL.encode("utf-8"))


def test_prepared_plot_can_be_revised_at_queue_capacity(monkeypatch, tmp_path):
    monkeypatch.setattr("mutohplot.web.MAX_QUEUE_ITEMS", 1)
    profiles = PenProfileStore(tmp_path / "test-pens.json")
    profile = standard_profile()
    profile["pens"]["5"]["color"] = "#ff0000"
    profiles.put(profile)
    app = WebApplication(profile_store=profiles)
    previous = app.prepare("test.svg", SIMPLE_SVG, {})
    token = previous["token"]

    with pytest.raises(RuntimeError, match="Warteschlange"):
        app.prepare("additional.hpgl", SIMPLE_HPGL, {})

    updated = app.prepare(
        "test.svg", SIMPLE_SVG, {"pen_map": {"red": 5}}, replace_token=token
    )

    assert updated["token"] == token
    assert updated["preview_url"] != previous["preview_url"]
    assert updated["pens"] == {"red": 5}
    assert [item["token"] for item in app.queue_snapshot()] == [token]
    assert len(app.jobs.snapshot()) == 1
    restored = WebApplication(profile_store=profiles)
    assert 'stroke="#ff0000"' in restored.state.prepared[token].preview_svg
    assert b"SP5;" in restored.state.prepared[token].data
    assert restored.draft(token)["source"] == SIMPLE_SVG


def test_queue_can_be_reordered_and_removed():
    app = WebApplication()
    first = app.prepare("one.hpgl", SIMPLE_HPGL, {"optimize": False})
    second = app.prepare("two.hpgl", SIMPLE_HPGL, {"optimize": False})

    app.change_queue(second["token"], "up")
    assert [item["name"] for item in app.queue_snapshot()] == ["two.hpgl", "one.hpgl"]
    assert [item["position"] for item in app.queue_snapshot()] == [1, 2]

    app.change_queue(first["token"], "remove")
    assert [item["name"] for item in app.queue_snapshot()] == ["two.hpgl"]
    removed = next(job for job in app.jobs.snapshot() if job["id"] == first["token"])
    assert removed["status"] == "removed"


def test_prepared_queue_survives_application_restart():
    first_app = WebApplication()
    first_app.prepare("restart.hpgl", SIMPLE_HPGL, {"optimize": False})

    restarted_app = WebApplication()

    assert [item["name"] for item in restarted_app.queue_snapshot()] == ["restart.hpgl"]
    restored = next(iter(restarted_app.state.prepared.values()))
    assert restored.data.startswith(b"IN;")
    assert "<svg" in restored.preview_svg


def test_prepare_svg_fits_to_a3_and_reports_pen_mapping():
    app = WebApplication()

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"optimize": False})

    assert result["source_type"] == "SVG"
    assert result["pens"] == {"red": 1}
    assert result["polylines"] == 1
    assert result["scale"] > 1
    assert 'width="297.0mm"' in app.state.prepared[result["token"]].preview_svg
    assert app.state.prepared[result["token"]].data.startswith(b"IN;")


def test_prepare_svg_with_default_path_optimization():
    app = WebApplication()

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {})

    assert result["source_type"] == "SVG"
    assert result["polylines"] == 1


def test_prepare_calibration_adds_preview_to_queue():
    app = WebApplication()

    result = app.prepare_calibration({"paper": "a2", "window": "norm", "margin": 5})

    assert result["paper"] == "a2"
    assert result["name"] == "Kalibrierung_A2_norm.hpgl"
    assert app.queue_snapshot()[0]["name"] == result["name"]
    prepared = app.state.prepared[result["token"]]
    assert prepared.data.startswith(b"IN;")
    assert "<svg" in prepared.preview_svg
    assert "Kalibrierungszeichnung erzeugen" in PAGE
    for field in ("caltop", "calbottom", "calleft", "calright"):
        assert f'id="{field}"' in PAGE
    assert "Messwerte berechnen" in PAGE
    assert "Vom Plotter gemessenes Blatt" in PAGE
    assert 'id="calpaperwidth"' in PAGE
    assert 'id="calpaperheight"' in PAGE
    assert 'id="calmeasure"' in PAGE
    assert "/api/calibration/measure" in PAGE


def test_prepare_calibration_aligns_to_measured_plotter_area():
    app = WebApplication()

    result = app.prepare_calibration(
        {
            "paper": "a3",
            "window": "norm",
            "margin": 5,
            "measured_width_mm": 565.2,
            "measured_height_mm": 407.59,
        }
    )

    assert result["measured"] is True
    assert result["paper_width_mm"] == 565.2
    assert result["paper_height_mm"] == 407.59
    assert result["name"] == "Kalibrierung_gemessen_565.2x407.59.hpgl"
    prepared = app.state.prepared[result["token"]]
    assert prepared.bounds == (0, 0, 565.2, 407.59)
    assert 'width="565.2mm"' in prepared.preview_svg
    assert 'id="calprofilename"' in PAGE
    assert "Profil speichern" in PAGE
    assert "noch nicht aktiv" in PAGE


def test_prepare_svg_auto_rotation_selects_larger_fit():
    app = WebApplication()

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"rotation": "auto", "optimize": False})

    assert result["rotation"] == 90


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_prepare_svg_applies_manual_rotation(rotation):
    app = WebApplication()

    result = app.prepare(
        "zeichnung.svg", SIMPLE_SVG, {"rotation": str(rotation), "optimize": False}
    )

    assert result["rotation"] == rotation


def test_prepare_svg_without_fit_preserves_scale_and_warns_about_bounds():
    app = WebApplication()

    result = app.prepare(
        "zeichnung.svg", SIMPLE_SVG, {"fit": False, "rotation": "0", "optimize": False}
    )

    assert result["scale"] is None
    assert result["rotation"] == 0
    assert "Zeichnung liegt außerhalb des sicheren Bereichs" in result["warnings"]


@pytest.mark.parametrize(
    ("paper", "width", "height"),
    [
        ("a3", 297.0, 420.0),
        ("a2", 420.0, 594.0),
        ("a1", 594.0, 841.0),
        ("a0", 841.0, 1189.0),
    ],
)
def test_prepare_svg_uses_selected_paper_size(paper, width, height):
    app = WebApplication()

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"paper": paper, "optimize": False})

    preview = app.state.prepared[result["token"]].preview_svg
    assert f'width="{width}mm"' in preview
    assert f'height="{height}mm"' in preview
    assert result["paper"] == paper
    assert result["paper_width_mm"] == width
    assert result["paper_height_mm"] == height


def test_active_calibration_controls_measured_paper_and_preview():
    app = WebApplication()
    app.calibrations.put(
        {
            "name": "Zwischenformat",
            "paper": "a3",
            "window": "type3",
            "paper_width_mm": 350,
            "paper_height_mm": 500,
            "top_mm": 30,
            "bottom_mm": 10,
            "left_mm": 12,
            "right_mm": 8,
        }
    )
    app.calibrations.activate("Zwischenformat")

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"paper": "a0", "optimize": False})

    assert result["paper"] == "Zwischenformat"
    assert result["paper_width_mm"] == 350
    assert result["paper_height_mm"] == 500
    assert result["landscape"] is False
    assert result["calibration_profile"] == "Zwischenformat"
    preview = app.state.prepared[result["token"]].preview_svg
    assert 'width="350.0mm"' in preview
    assert 'height="500.0mm"' in preview


def test_web_queues_changed_options_during_active_preview():
    assert "if(previewBusy){previewQueued=true" in PAGE
    assert "if(previewQueued){previewQueued=false;requestPreview()}" in PAGE
    assert "$('paper').onchange=()=>setPlotPaper()" in PAGE
    assert "requestPreview()" in PAGE
    assert "Format: `${result.paper.toUpperCase()}" in PAGE


def test_web_shows_paper_plot_margin_and_scale_summary_above_preview():
    assert 'class="plot-info" id="plotinfo"' in PAGE
    for heading in ("Blatt", "Plot", "Ränder", "Skalierung"):
        assert f"<strong>{heading}</strong>" in PAGE
    assert "function renderPlotInfo(j)" in PAGE
    assert "renderPlotInfo(result)" in PAGE


def test_web_is_split_into_four_navigation_pages():
    for page, label in (
        ("plot", "Plotten"),
        ("hardware", "Hardware"),
        ("calibration", "Kalibrierung"),
        ("pens", "Stifte"),
    ):
        assert f'href="/{page}" data-nav="{page}">{label}</a>' in PAGE
        assert f"page-{page}" in PAGE
    assert 'data-page="__ACTIVE_PAGE__"' in PAGE


@pytest.mark.parametrize("page", ["plot", "hardware", "calibration", "pens"])
def test_render_page_marks_requested_navigation_page(page):
    html = render_page(page)

    assert f'data-page="{page}"' in html
    assert "__ACTIVE_PAGE__" not in html


def test_plot_page_uses_persistent_hardware_instead_of_form_values():
    assert "await api('/api/plot',{token:item.token})" in PAGE
    assert "await api('/api/plot',{token})" in PAGE
    assert "/api/hardware/save" in PAGE
    assert "/api/hardware/test" in PAGE


def test_plot_page_combines_standard_and_calibrated_paper_formats():
    assert 'id="plotcalibration"' not in PAGE
    assert "Standardformate" in PAGE
    assert "Kalibrierte Formate" in PAGE
    assert "function selectedPaper()" in PAGE
    assert "function setPlotPaper()" in PAGE
    assert "$('paper').onchange" in PAGE
    assert "await api('/api/calibration/profiles/activate',{name})" in PAGE
    assert "requestPreview()" in PAGE


def test_queue_uses_confirmed_server_order_and_visible_feedback():
    assert "renderQueue(data.queue)" in PAGE
    assert "Reihenfolge gespeichert" in PAGE
    assert "if(queueBusy)return" in PAGE
    assert "['start',item.status==='prepared'?'Plotten':'Erneut plotten','']" in PAGE
    assert "['remove','Entfernen','']" in PAGE
    assert "['up','↑','Nach oben']" in PAGE
    assert "['down','↓','Nach unten']" in PAGE
    assert "grid-template-columns:8rem 6.5rem 2.4rem 2.4rem" in PAGE
    assert "white-space:nowrap" in PAGE


def test_prepare_svg_rejects_document_without_supported_geometry():
    app = WebApplication()
    text_only = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><text>Hi</text></svg>'
    )

    with pytest.raises(ValueError, match="keine unterstützte"):
        app.prepare("text.svg", text_only, {})


def test_prepare_svg_warns_about_ignored_text_in_mixed_document():
    app = WebApplication()
    mixed = SIMPLE_SVG.replace("</svg>", '<text x="10" y="10">Hi</text></svg>')

    result = app.prepare("mixed.svg", mixed, {"optimize": False})

    assert result["warnings"] == ["Nicht gezeichnete SVG-Elemente: text"]


def test_prepare_svg_applies_manual_color_to_pen_mapping():
    app = WebApplication()

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"optimize": False, "pen_map": {"red": 7}})

    assert result["pens"] == {"red": 7}
    assert app.state.prepared[result["token"]].data.find(b"SP7;") >= 0


def test_prepare_svg_uses_selected_persistent_pen_profile(tmp_path):
    store = PenProfileStore(tmp_path / "pens.json")
    profile = standard_profile()
    profile["name"] = "Farbstifte"
    profile["pens"]["1"]["color"] = "#123456"
    store.put(profile)
    app = WebApplication(profile_store=store)

    result = app.prepare("zeichnung.svg", SIMPLE_SVG, {"profile": "Farbstifte", "optimize": False})

    preview = app.state.prepared[result["token"]].preview_svg
    assert result["profile_name"] == "Farbstifte"
    assert 'stroke="#123456"' in preview


def test_prepare_hpgl_can_remap_source_pen_to_physical_slot(tmp_path):
    store = PenProfileStore(tmp_path / "pens.json")
    app = WebApplication(profile_store=store)

    result = app.prepare(
        "zeichnung.hpgl",
        SIMPLE_HPGL,
        {"optimize": False, "hpgl_pen_map": {"1": 4}},
    )

    prepared = app.state.prepared[result["token"]]
    assert result["mapping_type"] == "hpgl-pen"
    assert result["pens"] == {"1": 4}
    assert b"SP4;" in prepared.data
    assert 'stroke="#41424c"' in prepared.preview_svg


def test_prepare_hpgl_applies_manual_rotation():
    app = WebApplication()

    result = app.prepare("zeichnung.hpgl", SIMPLE_HPGL, {"rotation": "270", "optimize": False})

    assert result["rotation"] == 270


def test_prepare_rejects_unknown_file_type():
    app = WebApplication()
    with pytest.raises(ValueError, match="Unterstützt"):
        app.prepare("zeichnung.txt", SIMPLE_HPGL, {})


def test_start_sends_prepared_data_with_safe_serial_defaults(tmp_path):
    calls = []

    def sender(data, settings, profile, progress, control=None):
        calls.append((data, settings, profile))
        progress(len(data), len(data))

    jobs = JobHistory(tmp_path / "jobs.json")
    app = WebApplication(sender=sender, job_history=jobs)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})
    app.start(prepared["token"], "/dev/ttyUSB0", "small")

    for _ in range(100):
        if app.state.snapshot()["status"] == "complete":
            break
        time.sleep(0.01)

    assert app.state.snapshot()["status"] == "complete"
    assert app.state.snapshot()["name"] == "test.hpgl"
    assert app.state.snapshot()["port"] == "/dev/ttyUSB0"
    assert app.state.snapshot()["started_at"]
    assert app.state.snapshot()["finished_at"]
    assert calls[0][1].baudrate == 19200
    assert calls[0][1].xonxoff is True
    assert calls[0][2].name == "small"
    assert jobs.snapshot()[0]["status"] == "complete"
    assert jobs.snapshot()[0]["sent"] == jobs.snapshot()[0]["total"]
    assert app.state.transmission_done.wait(2)
    assert app.queue_snapshot() == []


def test_start_uses_persistent_hardware_settings(tmp_path):
    calls = []

    def sender(data, settings, profile, progress, control=None):
        calls.append((settings, profile))
        progress(len(data), len(data))

    hardware = HardwareSettingsStore(tmp_path / "hardware.json")
    hardware.put(
        {
            "port": "/dev/ttyUSB7",
            "baudrate": 38400,
            "frame": "8N1",
            "flow_control": "none",
            "buffer_profile": "large",
        }
    )
    app = WebApplication(sender=sender, hardware_store=hardware)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})

    app.start(prepared["token"])

    assert app.state.transmission_done.wait(2)
    assert calls[0][0].port == "/dev/ttyUSB7"
    assert calls[0][0].baudrate == 38400
    assert calls[0][0].xonxoff is False
    assert calls[0][1].name == "large"


def test_xoff_wait_is_visible_in_web_status():
    waiting = threading.Event()
    resume = threading.Event()

    def sender(data, settings, profile, progress, control=None, flow_control=None):
        flow_control(True)
        waiting.set()
        resume.wait(2)
        flow_control(False)
        progress(len(data), len(data))

    app = WebApplication(sender=sender)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})
    app.start(prepared["token"], "/dev/ttyUSB0", "small")

    assert waiting.wait(2)
    snapshot = app.state.snapshot()
    assert snapshot["status"] == "waiting_xon"
    assert "XON" in snapshot["message"]

    resume.set()
    assert app.state.transmission_done.wait(2)
    assert app.state.snapshot()["status"] == "complete"


def test_plot_remains_abortable_while_the_device_buffer_is_busy(monkeypatch):
    empty = threading.Event()
    empty.set()
    reported_busy = threading.Event()
    aborted = threading.Event()

    def sender(data, settings, profile, progress, control=None):
        empty.clear()
        progress(len(data), len(data))

    def buffer_empty(settings):
        if not empty.is_set():
            reported_busy.set()
        return empty.is_set()

    def abort(settings):
        empty.set()
        aborted.set()
        return True

    monkeypatch.setattr("mutohplot.web.plotter_buffer_empty", buffer_empty)
    monkeypatch.setattr("mutohplot.web.abort_plotter", abort)
    app = WebApplication(sender=sender)
    app.uses_plotter = True
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {})
    app.start(prepared["token"], "/dev/fake")

    assert reported_busy.wait(2)
    status = app.reported_status()
    assert status["status"] == "plotting"
    assert status["sent"] == status["total"]
    assert app.queue_snapshot()[0]["status"] == "plotting"

    app.control("cancel")
    assert app.state.transmission_done.wait(2)
    assert aborted.is_set()
    assert app.reported_status()["status"] == "cancelled"


def test_buffered_plot_after_restart_can_be_detected_and_aborted(monkeypatch):
    empty = threading.Event()

    def abort(settings):
        empty.set()
        return True

    monkeypatch.setattr("mutohplot.web.plotter_buffer_empty", lambda settings: empty.is_set())
    monkeypatch.setattr("mutohplot.web.abort_plotter", abort)
    app = WebApplication()

    assert app.state.snapshot()["status"] == "idle"
    assert app.reported_status()["status"] == "plotting"
    app.control("cancel")
    assert app.reported_status()["status"] == "cancelled"


def test_start_rejects_unknown_or_stale_preview():
    app = WebApplication()
    with pytest.raises(ValueError, match="Vorschau"):
        app.start("unknown", "/dev/ttyUSB0", "small")


def test_shutdown_waits_for_active_transmission():
    release = threading.Event()

    def sender(data, settings, profile, progress, control=None):
        release.wait(2)
        progress(len(data), len(data))

    app = WebApplication(sender=sender)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})
    app.start(prepared["token"], "/dev/ttyUSB0", "small")

    done = app.request_shutdown()
    assert done.is_set() is False
    assert app.state.snapshot()["shutdown_requested"] is True
    assert "wartet" in app.state.snapshot()["message"]

    release.set()
    assert done.wait(2)
    assert app.state.snapshot()["status"] == "complete"


def test_plot_can_be_paused_and_resumed():
    sender_started = threading.Event()
    enter_control = threading.Event()

    def sender(data, settings, profile, progress, control=None):
        sender_started.set()
        enter_control.wait(2)
        control()
        progress(len(data), len(data))

    app = WebApplication(sender=sender)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})
    app.start(prepared["token"], "/dev/ttyUSB0", "small")
    assert sender_started.wait(2)

    app.control("pause")
    assert app.state.snapshot()["status"] == "paused"
    enter_control.set()
    time.sleep(0.05)
    assert app.state.transmission_done.is_set() is False

    app.control("resume")
    assert app.state.transmission_done.wait(2)
    assert app.state.snapshot()["status"] == "complete"


def test_plot_can_be_cancelled_while_paused():
    sender_started = threading.Event()
    enter_control = threading.Event()

    def sender(data, settings, profile, progress, control=None):
        sender_started.set()
        enter_control.wait(2)
        control()

    app = WebApplication(sender=sender)
    prepared = app.prepare("test.hpgl", SIMPLE_HPGL, {"optimize": False})
    app.start(prepared["token"], "/dev/ttyUSB0", "small")
    assert sender_started.wait(2)

    app.control("pause")
    app.control("cancel")
    enter_control.set()

    assert app.state.transmission_done.wait(2)
    snapshot = app.state.snapshot()
    assert snapshot["status"] == "cancelled"
    assert "RESET" in snapshot["message"]
    assert app.queue_snapshot()[0]["status"] == "cancelled"
    restarted = WebApplication()
    assert restarted.queue_snapshot()[0]["status"] == "cancelled"
    token = prepared["token"]
    app.start(token, "/dev/ttyUSB0", "small")
    assert app.state.transmission_done.wait(2)
    assert app.queue_snapshot() == []


def test_cancelled_queue_item_offers_guarded_retry():
    assert "Erneut plotten" in PAGE
    assert "LOCAL und RESET" in PAGE
    assert "['prepared','cancelled','error']" in PAGE


def test_conversion_options_preserve_a3_and_calibration_defaults():
    args = _conversion_args({})
    assert args.paper == "a3"
    assert args.window == "norm"
    assert args.offset_first == 0.0
    assert args.offset_second == 0.0
    assert args.no_hardclip_correction is False


def test_conversion_options_accept_a0_and_reject_unknown_paper():
    assert _conversion_args({"paper": "a0"}).paper == "a0"
    with pytest.raises(ValueError, match="Papierformat"):
        _conversion_args({"paper": "letter"})


def test_conversion_options_validate_rotation_mode():
    assert _conversion_args({"rotation": "auto"}).auto_rotate is True
    assert _conversion_args({"rotation": "90"}).rotate == 90
    with pytest.raises(ValueError, match="Drehung"):
        _conversion_args({"rotation": "45"})


def test_conversion_options_allow_no_fit_only_without_rotation():
    args = _conversion_args({"fit": False, "rotation": "0"})
    assert args.fit is False
    assert args.auto_rotate is False
    with pytest.raises(ValueError, match="Einpassen"):
        _conversion_args({"fit": False, "rotation": "90"})

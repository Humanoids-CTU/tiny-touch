"""Real load/publish routing and repositories with a display-free Tk harness."""
import csv
from pathlib import Path
from zipfile import ZipFile
from types import SimpleNamespace

import pytest

import labeling_app
from adapters.project_catalog import SOURCE_META
from labeling_app import LabelingApp
from adapters.pose_sqlite_repo import PoseSqliteRepository
from adapters.sqlite_repo import SqliteRepository
from domain.coding_setup import default_coding_setup
from domain.pose import ScaleKind, ScaleSource
from domain.pose_setup import PoseCodingSetup
from domain.project import ProjectPaths
from service_layer import project_service


class Widget:
    def __init__(self):
        self.options = {}

    def config(self, **options):
        self.options.update(options)

    def set(self, *values):
        self.options["value"] = values


def load_app(monkeypatch):
    app = SimpleNamespace(video=None, video_name=None, state_repo=None,
                          annotation_type="Touch", jump_seconds=1, minimal_touch_length=100,
                          labeling_timer=project_service.LabelingTimer(), frame_rate=25,
                          displayed_frame=None, frame_paint_listeners=[], _special_zones_app=None)
    for name in ("par1_btn", "par2_btn", "par3_btn", "limb_par1_btn", "limb_par2_btn",
                 "limb_par3_btn", "name_label", "framerate_label", "min_touch_length_label",
                 "mode_label", "special_zones_btn"):
        setattr(app, name, Widget())
    for name in ("_prepare_video_renderer", "_reset_zone_cache", "_load_zone_masks",
                 "rebuild_annotation_controls", "_redraw_diagram", "_refresh_jump_label",
                 "draw_timeline", "draw_timeline2", "update_note_entry", "_set_mode_button_states"):
        setattr(app, name, lambda: None)
    app._apply_active_template = lambda template: setattr(app, "template", template)
    app.video_frame = SimpleNamespace(winfo_width=lambda: 640, winfo_height=lambda: 480)
    app.frame_buffer = SimpleNamespace(poke=lambda: None)
    app.background_thread = SimpleNamespace(is_alive=lambda: True)
    app._detail_timeline = app._overview_timeline = SimpleNamespace(reset=lambda: None)
    app._prepare_video_copy = lambda source: source
    app._open_data_progress_window = lambda: (lambda *a: None, lambda: None)
    app._run_with_progress = lambda work, **kw: work()
    app._run_frame_extraction = lambda *a: None
    app.display_first_frame = lambda: setattr(app, "displayed_frame", app.video.current_frame)
    app.restore_last_position = lambda: LabelingApp.restore_last_position(app)
    app._publish_loaded_video = lambda *a: LabelingApp._publish_loaded_video(app, *a)
    app._first_frame_shown = lambda video: LabelingApp._first_frame_shown(app, video)
    app._abort_load_to_clean_state = lambda: pytest.fail("load aborted")

    def unload():
        # Storage detach is real; frame-worker/UI cleanup is outside this harness.
        LabelingApp._close_state_repo(app)
        app.video = None
        return True

    app._unload_current_video = unload
    monkeypatch.setattr(labeling_app.content_swap, "swap_content", lambda app, publish, **kw: publish())
    monkeypatch.setattr(labeling_app.theme, "set_button_state", lambda *a: None)
    monkeypatch.setattr(labeling_app.video_probe, "probe", lambda path: (10, 25))
    monkeypatch.setattr(labeling_app.messagebox, "showerror", lambda *a, **kw: pytest.fail(str(a)))
    return app


@pytest.mark.parametrize("mode", ["Normal", "Reliability"])
def test_load_and_publish_pose_touch_pose_restores_saved_type_and_labels(tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(project_service, "DEFAULT_VIDEOS_DIR", str(tmp_path / "videos"))
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    entries = []
    for kind, setup in (("Pose", PoseCodingSetup()), ("Touch", default_coding_setup("general"))):
        paths = project_service.prepare_project("clip", mode, kind)
        repo = project_service.open_state(paths)
        repo.save_coding_setup(setup)
        repo.mark_prepared()
        repo.set_meta(SOURCE_META, str(source))
        repo.set_meta("source_video_sha256", project_service.source_fingerprint(str(source)))
        repo.close()
        entries.append(SimpleNamespace(source=str(source), paths=paths))
    app = load_app(monkeypatch)
    monkeypatch.setattr(labeling_app, "list_projects", lambda: entries)
    monkeypatch.setattr(project_service, "frames_ready", lambda *a: True)
    for entry in (entries[0], entries[1], entries[0]):
        monkeypatch.setattr(labeling_app, "choose_video", lambda *a, **kw: entry)
        LabelingApp._load_video_flow(app)
        assert app.annotation_type == entry.paths.annotation_type
        assert app.template == ("alternate" if app.annotation_type == "Pose" else "general")
        assert app.labeling_mode == mode
        assert app.mode_label.options["value"][1] == f"{app.annotation_type} / {mode}"
        assert app.displayed_frame == app.video.current_frame
        if app.annotation_type == "Pose":
            assert isinstance(app.state_repo, PoseSqliteRepository)
            if app.pose_session.labels.quality(0) is None:
                app.pose_session.labels.set_quality(0, 0, displayed_frame=0)
                app.pose_session.scales.edit(0, ScaleKind.BODY, 1.2, displayed_frame=0)
                app.pose_session.scales.arrive(0, 1, labeling_app.Navigation.FORWARD_STEP, displayed_frame=1)
                app.pose_session.save()
            else:
                assert app.pose_session.labels.quality(0) == 0
                assert app.pose_session.labels.scale(1, ScaleKind.BODY).source is ScaleSource.CARRIED
                assert app.pose_session.scales.carried_value(ScaleKind.BODY) is None
        else:
            assert isinstance(app.state_repo, SqliteRepository)
            assert not hasattr(app, "pose_session")
    LabelingApp._close_state_repo(app)
    if mode == "Reliability":
        assert all(not labeling_app.os.path.exists(entry.paths.original.state_db) for entry in entries)


def test_resume_hashes_the_source_once_and_keeps_slow_checks_off_the_ui_thread(tmp_path, monkeypatch):
    """Resuming a long video looked frozen: the source was hashed twice and the
    frames folder was listed on the Tk thread with no window on screen."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(project_service, "DEFAULT_VIDEOS_DIR", str(tmp_path / "videos"))
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    paths = project_service.prepare_project("clip", "Normal", "Touch")
    repo = project_service.open_state(paths)
    repo.save_coding_setup(default_coding_setup("general"))
    repo.mark_prepared()
    repo.set_meta(SOURCE_META, str(source))
    repo.set_meta("source_video_sha256", project_service.source_fingerprint(str(source)))
    repo.close()
    entry = SimpleNamespace(source=str(source), paths=paths)
    app = load_app(monkeypatch)
    behind_progress = []
    depth = []

    def run_with_progress(work, **options):
        behind_progress.append(options["heading"])
        depth.append(1)
        try:
            return work()
        finally:
            depth.pop()

    app._run_with_progress = run_with_progress
    real_fingerprint = project_service.source_fingerprint
    unprotected = []
    hashed = []

    def fingerprint(path):
        hashed.append(path)
        if not depth:
            unprotected.append("fingerprint")
        return real_fingerprint(path)

    def frames_ready(*args):
        if not depth:
            unprotected.append("frames check")
        return True

    monkeypatch.setattr(project_service, "source_fingerprint", fingerprint)
    monkeypatch.setattr(project_service, "frames_ready", frames_ready)
    monkeypatch.setattr(labeling_app, "list_projects", lambda: [entry])
    monkeypatch.setattr(labeling_app, "choose_video", lambda *a, **kw: entry)

    LabelingApp._load_video_flow(app)

    assert len(hashed) == 1
    assert unprotected == []
    assert behind_progress == ["Checking the video file...", "Checking video frames..."]
    LabelingApp._close_state_repo(app)


def test_cancel_pose_setup_keeps_active_project_and_creates_no_database(tmp_path, monkeypatch):
    paths = ProjectPaths("new", str(tmp_path / "data"), "Pose")
    entry = SimpleNamespace(source=str(tmp_path / "new.mp4"), paths=paths)
    app = SimpleNamespace(video=object(), state_repo=object(), annotation_type="Touch", template="general")
    before = vars(app).copy()
    monkeypatch.setattr(labeling_app, "list_projects", lambda: [entry])
    monkeypatch.setattr(labeling_app, "choose_video", lambda *a, **kw: entry)
    monkeypatch.setattr(labeling_app, "configure_pose_video", lambda *a, **kw: None)
    LabelingApp._load_video_flow(app)
    assert vars(app) == before
    assert not tmp_path.joinpath("data").exists()


def synthetic_clip(tmp_path, name):
    with ZipFile(Path(__file__).with_name("synthetic_avi.zip")) as clips:
        return clips.extract(name + ".avi", tmp_path)


@pytest.fixture
def avi_app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(project_service, "DEFAULT_VIDEOS_DIR", str(tmp_path / "videos"))
    probe = labeling_app.video_probe.probe
    app = load_app(monkeypatch)
    monkeypatch.setattr(labeling_app.video_probe, "probe", probe)
    monkeypatch.setattr(labeling_app, "configure_video", lambda app, setup, **kw: setup)
    errors = []
    monkeypatch.setattr(labeling_app.messagebox, "showerror", lambda title, msg, **kw: errors.append(msg))
    app._abort_load_to_clean_state = lambda: LabelingApp._close_state_repo(app)
    app._run_frame_extraction = lambda *args: LabelingApp._run_frame_extraction(app, *args)

    def prepare(*args, frame_job):
        frame_job.start()
        frame_job.thread.join(20)
        assert not frame_job.thread.is_alive()

    app._open_progress_window = prepare
    monkeypatch.setattr(labeling_app, "configure_pose_video", lambda app, setup, **kw: setup)
    try:
        yield app, errors
    finally:
        LabelingApp._close_state_repo(app)


@pytest.mark.parametrize("name,last", [
    ("control", 60), ("leading-empty", 59), ("internal-gap", None),
])
def test_synthetic_avi_preparation(tmp_path, monkeypatch, name, last, one_touch_frames, avi_app):
    """The supplied DV clips differ only in which video slot is empty."""
    from domain.playback import compute_play_step
    from service_layer import save_service

    app, errors = avi_app
    source = synthetic_clip(tmp_path, name)
    paths = project_service.prepare_project(name, "Normal", "Touch")
    entry = SimpleNamespace(source=source, paths=paths)
    LabelingApp._load_video_flow(app, entry)
    if last is None:
        assert app.video is None
        assert "timing" in errors[0].lower()
        assert project_service.can_resume_preparation(paths)
        return
    assert not errors
    video = app.video
    assert video.total_frames == last
    assert video.source_offset == 60 - last
    assert compute_play_step(last - 1, video.total_frames, 1) == (last, False)
    assert compute_play_step(last, video.total_frames, 1) == (last, True)
    with monkeypatch.context() as patch:
        patch.setattr(app, "frame_buffer", {last - 1, last})
        assert LabelingApp._play_window_buffered(app, last - 1, 1)
    folder = Path(paths.frames_dir)
    assert (folder / f"frame{last}.jpg").is_file()
    assert not (folder / f"frame{last+1}.jpg").exists()
    video.frames[last] = one_touch_frames[5]
    video.frames[last]["Note"] = "final"
    video.frames[last]["Changed"] = True
    save_service.persist_state(app.state_repo, last, video.frames)
    app.state_repo.save_last_position(last, last)
    metadata = save_service.MetadataInputs(video.program_version, name, "Normal",
                                           None, None, None, None, template=app.template)
    save_service.run_export(video.frames, paths, video.frame_rate, metadata, video.total_frames)
    with open(paths.export_csv, encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == last + 1
    assert rows[-1]["Frame"] == str(last)
    assert rows[-1]["Note"] == "final"
    assert rows[-1]["Channel2_Onset"] == "OFF"
    assert rows[0]["Time_ms"] == "0.000"
    with monkeypatch.context() as patch:
        patch.setattr(app, "_run_frame_extraction", lambda *a: pytest.fail("unnecessary decode"))
        LabelingApp._load_video_flow(app, entry)
    assert app.video.current_frame == app.video.total_frames == last
    assert app.video.source_offset == 60 - last
    assert app.video.frames[last]["LH"]["Onset"] == "OFF"
    (folder / "frame30.jpg").unlink()
    LabelingApp._load_video_flow(app, entry)
    assert not errors
    assert (folder / "frame30.jpg").is_file()
    assert app.video.total_frames == last
    if name == "leading-empty":
        (folder / "frame60.jpg").write_bytes((folder / "frame59.jpg").read_bytes())
        LabelingApp._load_video_flow(app, entry)
        assert app.video is None
        assert errors


def test_synthetic_pose_and_reliability_keep_final_label(tmp_path, avi_app):
    from service_layer.save_service import SaveOutcome

    app, errors = avi_app
    source = synthetic_clip(tmp_path, "leading-empty")
    app._current_video_time_s = lambda: 10
    app._run_export_with_progress = lambda work: work()
    app._save_pose_workspace = lambda: LabelingApp._save_pose_workspace(app)
    app._publish_pose_export = lambda: LabelingApp._publish_pose_export(app)
    for mode in ("Normal", "Reliability"):
        paths = project_service.prepare_project("leading-empty", mode, "Pose")
        entry = SimpleNamespace(source=source, paths=paths)
        LabelingApp._load_video_flow(app, entry)
        assert not errors
        assert app.video.total_frames == 59
        assert app.video.source_offset == 1
        app.video.current_frame = 59
        app.pose_session.labels.set_quality(59, 0.75, displayed_frame=59)
        assert LabelingApp.save_data(app) is SaveOutcome.SAVED
        with open(paths.pose_export_csv, encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 60
        assert rows[-1]["Quality"] == "0.75"
        LabelingApp._load_video_flow(app, entry)
        assert not errors
        assert app.video.current_frame == 59
        assert app.pose_session.labels.quality(59) == 0.75


@pytest.mark.parametrize("name", ["leading-empty", "internal-gap"])
def test_synthetic_avi_cancel_and_retry_complete_prefix(tmp_path, name):
    from threading import Event
    from adapters import frame_extractor, video_probe

    source = synthetic_clip(tmp_path, name)
    paths = ProjectPaths(name, str(tmp_path))
    reported, fps = video_probe.probe(source)
    cancel = Event()

    def progress(done, total, stage, elapsed):
        if stage == "Verifying AVI timing":
            cancel.set()

    with pytest.raises(frame_extractor.FrameExtractionCancelled):
        project_service.prepare_frames(source, paths, "Normal", reported, fps, progress, cancel)
    assert project_service.frames_ready(paths, 59)
    prefix = Path(paths.frames_dir) / "frame0.jpg"
    stamp = prefix.stat().st_mtime_ns
    cancel.clear()

    def retry():
        return project_service.prepare_frames(source, paths, "Normal", reported, fps,
                                              lambda *args: None, cancel)

    if name == "leading-empty":
        assert retry() == 60
    else:
        with pytest.raises(frame_extractor.FrameExtractionError, match="timing"):
            retry()
    assert prefix.stat().st_mtime_ns == stamp


def test_synthetic_reliability_rejects_truncated_original_jpeg(tmp_path):
    from adapters import frame_extractor, video_probe

    source = synthetic_clip(tmp_path, "leading-empty")
    paths = ProjectPaths.for_video("leading-empty", reliability=True, base_dir=str(tmp_path))
    reported, fps = video_probe.probe(source)
    assert project_service.extract_frames(source, paths.original, "Normal") == 60
    damaged = Path(paths.original.frames_dir) / "frame29.jpg"
    damaged.write_bytes(damaged.read_bytes()[:-2])
    with pytest.raises(frame_extractor.FrameExtractionError, match="JPEG"):
        project_service.prepare_frames(source, paths, "Reliability", reported, fps, None, None)
    assert damaged.exists()

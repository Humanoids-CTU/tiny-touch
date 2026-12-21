"""
adapters/frame_extractor.py
Frame folder management and generation (was frame_utils.py).
"""

import logging
from fractions import Fraction
import os
import re
import time
import shutil
import subprocess
import threading
import tempfile

import cv2
from PIL import Image, UnidentifiedImageError

from domain.project import ProjectPaths


logger = logging.getLogger(__name__)


_FRAME_RE = re.compile(r"^frame(\d+)\.(jpg|jpeg|png)$", re.IGNORECASE)
VIDEO_STREAM = "0:v:0"
FFMPEG_POLL_INTERVAL_S = 0.1
# ffmpeg is a console program: started from the windowed .exe (no console of
# its own), Windows would open a console window for it. 0 elsewhere.
FFMPEG_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Coding images fit this landscape box; source videos remain untouched.
MAX_FRAME_WIDTH = 1920
MAX_FRAME_HEIGHT = 1080


def frame_output_size(width, height):
    """Fit within the coding limit without upscaling, cropping, or stretching.

    Integer sizes round down by less than one pixel. Unknown probe dimensions
    remain unchanged; extraction uses the actual decoded dimensions instead.
    """
    if width <= 0 or height <= 0:
        return width, height
    ratio = min(Fraction(1), Fraction(MAX_FRAME_WIDTH, width),
                Fraction(MAX_FRAME_HEIGHT, height))
    return max(1, int(width * ratio)), max(1, int(height * ratio))


def _frame_scale_filter():
    # Evaluate after FFmpeg's autorotation, independent of OpenCV's probe.
    # Quoting protects expression commas from filter-chain parsing. trunc()
    # matches frame_output_size's integer rounding; no FPS filter is added.
    width = f"min(iw,min({MAX_FRAME_WIDTH},{MAX_FRAME_HEIGHT}*iw/ih))"
    height = f"min(ih,min({MAX_FRAME_HEIGHT},{MAX_FRAME_WIDTH}*ih/iw))"
    return (f"scale=w='max(1,trunc({width}))':"
            f"h='max(1,trunc({height}))':flags=bilinear")


class FrameExtractionError(RuntimeError):
    """Raised when frame extraction or reliability copy cannot complete safely."""


class FrameExtractionCancelled(FrameExtractionError):
    """Raised when the caller cancels an in-progress frame extraction."""


def _raise_if_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise FrameExtractionCancelled("Frame extraction cancelled.")


def check_items_count(folder_path, expected_count):
    """Require exactly frame0.jpg through the inclusive last index.

    Canonical names make indices unique within a directory, so an in-range
    count proves continuity without building large sets on every reopen.
    """
    if expected_count is None or expected_count < 0:
        return False
    count = 0
    try:
        with os.scandir(folder_path) as entries:
            for entry in entries:
                match = _FRAME_RE.fullmatch(entry.name)
                if not match:
                    continue
                index = int(match.group(1))
                if (entry.name != f"frame{index}.jpg" or index > expected_count
                        or not entry.is_file() or entry.stat().st_size == 0):
                    return False
                count += 1
    except FileNotFoundError:
        return False
    return count == expected_count + 1


def _complete_jpeg(path):
    try:
        with Image.open(path) as image:
            if image.format != "JPEG":
                return False
            image.load()
        with open(path, "rb") as stream:
            stream.seek(-2, os.SEEK_END)
            return stream.read() == b"\xff\xd9"
    except (OSError, ValueError, UnidentifiedImageError):
        return False


def _valid_existing_frames(frames_dir, cancel_event=None, progress_cb=None):
    """Decode cached JPEGs before reuse; interrupted writes are not completed work."""
    os.makedirs(frames_dir, exist_ok=True)
    valid = set()
    names = [name for name in os.listdir(frames_dir)
             if re.fullmatch(r"frame\d+\.jpg", name)]
    started = time.time()
    last_report = 0.0
    for count, name in enumerate(names, 1):
        _raise_if_cancelled(cancel_event)
        path = os.path.join(frames_dir, name)
        if _complete_jpeg(path):
            valid.add(int(name[5:-4]))
        else:
            logger.info("Regenerating incomplete frame: %s", path)
            # A failed decoder must not leave a corrupt, count-shaped cache
            # that can subsequently be mistaken for completed preparation.
            os.unlink(path)
        now = time.time()
        if progress_cb and now - last_report >= 0.1:
            progress_cb(count, len(names), "Checking saved frames", now - started)
            last_report = now
    return valid


def _first_missing(valid):
    count = 0
    while count in valid:
        count += 1
    return count


def _get_ffmpeg_exe():
    """Return path to bundled ffmpeg binary, or None if unavailable."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except ImportError:
        pass
    return None


def _check_avi_timestamps(rows, reported, count, fps, cancel_event):
    """Only accept AVI with one native time-base tick per reported frame."""
    offset = reported - count
    seen = 0
    time_base = None
    for row in rows:
        _raise_if_cancelled(cancel_event)
        if row.startswith("#tb 0:"):
            time_base = Fraction(row.partition(":")[2].strip())
            if time_base <= 0 or float(1 / time_base) != fps:
                raise ValueError("unverified AVI frame rate or time base")
        elif not row.startswith("#"):
            fields = row.split(",")
            if time_base is None or len(fields) < 6 or fields[0].strip() != "0":
                raise ValueError("missing or ambiguous frame timestamps")
            if int(fields[2]) != offset + seen or int(fields[3]) != 1:
                raise ValueError("missing or repeated slots cannot be explained by empty leading slots")
            seen += 1
    if seen != count:
        raise ValueError(f"decoded {seen} frames but found {count} JPEGs")


def verify_avi_timing(video_path, reported, count, fps, cancel_event=None):
    """Decode independently, preserving demuxer timestamps before trim/setpts."""
    _raise_if_cancelled(cancel_event)
    exe = _get_ffmpeg_exe()
    if not exe:
        raise FrameExtractionError("AVI timing verification requires FFmpeg.")
    cmd = [
        exe, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
        "-copyts", "-f", "avi", "-i", video_path, "-map", VIDEO_STREAM,
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-c:v", "wrapped_avframe", "-f", "framecrc", "-",
    ]
    # File-backed output keeps memory bounded and cancellation responsive even
    # while the decoder is stalled or producing many diagnostics.
    try:
        with tempfile.TemporaryFile(mode="w+t", encoding="ascii") as rows, \
                tempfile.TemporaryFile() as errors:
            with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=rows,
                                  stderr=errors, creationflags=FFMPEG_CREATION_FLAGS) as process:
                try:
                    while process.poll() is None:
                        _raise_if_cancelled(cancel_event)
                        time.sleep(FFMPEG_POLL_INTERVAL_S)
                finally:
                    if process.poll() is None:
                        process.kill()
                _raise_if_cancelled(cancel_event)
                if process.returncode or errors.tell():
                    errors.seek(0)
                    raise ValueError(errors.read(500).decode(errors="replace") or "decode failed")
            rows.seek(0)
            _check_avi_timestamps(rows, reported, count, fps, cancel_event)
    except (OSError, ValueError, ZeroDivisionError) as exc:
        raise FrameExtractionError(f"AVI timing verification failed: {exc}") from exc


def _count_jpg_files(frames_dir):
    try:
        return sum(1 for f in os.listdir(frames_dir) if f.endswith(".jpg"))
    except FileNotFoundError:
        return 0


def _advance_sequential_count(frames_dir, count):
    """Advance through ffmpeg's sequential frameN.jpg output without rescanning."""
    while os.path.exists(os.path.join(frames_dir, f"frame{count}.jpg")):
        count += 1
    return count


def _extract_frames_ffmpeg(
    video_path,
    frames_dir,
    progress_cb,
    progress_interval_s,
    cancel_event=None,
):
    """Extract frames using the bundled ffmpeg binary (fast path)."""
    ffmpeg_exe = _get_ffmpeg_exe()
    if ffmpeg_exe is None:
        logger.debug("ffmpeg binary not available")
        return False

    logger.info("Using ffmpeg for frame extraction: %s", ffmpeg_exe)

    os.makedirs(frames_dir, exist_ok=True)
    valid = _valid_existing_frames(frames_dir, cancel_event, progress_cb)
    resume_from = _first_missing(valid)
    avi = os.fspath(video_path).lower().endswith(".avi")
    if avi and resume_from:
        # A complete prefix can end at EOF. Give image2 one real frame to
        # initialize its JPEG encoder. publish_frames preserves the saved copy.
        resume_from -= 1
    # Staging keeps valid JPEGs after a gap unchanged too. image2 publishes each
    # completed JPEG atomically; the polling loop moves only missing frames.
    cap = cv2.VideoCapture(video_path)
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = cap.get(cv2.CAP_PROP_FPS)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    finally:
        cap.release()
    logger.debug(
        "Video properties: frames=%d, fps=%.3f, size=%dx%d",
        total_frames,
        fps,
        width,
        height,
    )
    staging = tempfile.TemporaryDirectory(prefix=".generation-", dir=frames_dir)
    output_pattern = os.path.join(staging.name, "frame%d.jpg")

    cmd = [
        ffmpeg_exe,
        "-nostdin", "-y",
        "-nostats",
        "-loglevel", "error",
        *(["-xerror", "-err_detect", "explode"] if avi else []),
        "-i", video_path,
        *(["-map", VIDEO_STREAM] if avi else []),
        "-vf", f"trim=start_frame={resume_from},setpts=PTS-STARTPTS," + _frame_scale_filter(),
        "-fps_mode", "passthrough",
        "-q:v", "2",
        "-start_number", str(resume_from),
        "-atomic_writing", "1",
        output_pattern,
    ]

    start_time = time.time()
    last_progress_ts = 0.0

    logger.debug("Spawning ffmpeg: %s", " ".join(cmd))
    try:
        _raise_if_cancelled(cancel_event)
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=FFMPEG_CREATION_FLAGS,
        )
    except BaseException:
        staging.cleanup()
        raise
    logger.debug("ffmpeg started (pid=%d)", process.pid)

    # Defense-in-depth: drain stdout/stderr concurrently so the pipes can
    # never block ffmpeg even if a future change makes it chatty again.
    stdout_chunks = []
    stderr_chunks = []

    def _drain(stream, sink):
        try:
            for chunk in iter(lambda: stream.read(4096), b""):
                if not chunk:
                    break
                sink.append(chunk)
        except Exception as exc:
            logger.warning("pipe drainer error: %s", exc)

    stdout_thread = None
    stderr_thread = None
    started_threads = []
    count = resume_from

    def publish_frames():
        nonlocal count
        while True:
            source = os.path.join(staging.name, f"frame{count}.jpg")
            if not os.path.isfile(source):
                break
            if count in valid:
                os.unlink(source)
            else:
                os.replace(source, os.path.join(frames_dir, f"frame{count}.jpg"))
            count += 1

    def _join_drainers(timeout):
        for thread in started_threads:
            try:
                thread.join(timeout=timeout)
            except Exception as exc:
                logger.warning("failed joining ffmpeg pipe drainer: %r", exc)

    try:
        stdout_thread = threading.Thread(
            target=_drain, args=(process.stdout, stdout_chunks), daemon=True
        )
        stderr_thread = threading.Thread(
            target=_drain, args=(process.stderr, stderr_chunks), daemon=True
        )
        stdout_thread.start()
        started_threads.append(stdout_thread)
        stderr_thread.start()
        started_threads.append(stderr_thread)

        while process.poll() is None:
            _raise_if_cancelled(cancel_event)
            time.sleep(min(progress_interval_s, FFMPEG_POLL_INTERVAL_S))
            _raise_if_cancelled(cancel_event)
            publish_frames()
            if progress_cb and total_frames:
                now = time.time()
                if (now - last_progress_ts) >= progress_interval_s:
                    last_progress_ts = now
                    progress_cb(count, total_frames, "Generating frames", now - start_time)
                    _raise_if_cancelled(cancel_event)

        _raise_if_cancelled(cancel_event)
        _join_drainers(timeout=5.0)
        publish_frames()

        rc = process.returncode
        duration = time.time() - start_time
        logger.debug("ffmpeg exited rc=%s after %.1fs", rc, duration)

        if rc != 0 or (avi and stderr_chunks):
            stderr = b"".join(stderr_chunks).decode(errors="replace")
            logger.warning("ffmpeg failed (exit %s): %s", rc, stderr[-1000:])
            if avi:
                raise FrameExtractionError(f"AVI decoding or JPEG writing failed: {stderr[-500:]}")
            return False

        logger.debug("Counting extracted frame files")
        listdir_start = time.time()
        frame_count = _count_jpg_files(frames_dir)
        logger.info(
            "ffmpeg extracted %d frames (file count took %.1fs)",
            frame_count,
            time.time() - listdir_start,
        )

        # Final progress report.
        if progress_cb and total_frames:
            progress_cb(frame_count, total_frames, "Generating frames", time.time() - start_time)
            _raise_if_cancelled(cancel_event)

        if count != frame_count:
            raise FrameExtractionError("Incomplete or unexpected JPEG sequence after extraction.")
        if total_frames and frame_count != total_frames:
            logger.warning(
                "ffmpeg generated %d frames, but expected %d.", frame_count, total_frames
            )

        return True
    finally:
        try:
            still_running = process.poll() is None
        except Exception as exc:
            still_running = True
            logger.warning(
                "could not poll ffmpeg during cleanup (pid=%d): %r", process.pid, exc
            )
        if still_running:
            logger.debug(
                "terminating ffmpeg (pid=%d, video=%r) before extraction completed",
                process.pid,
                video_path,
            )
            try:
                process.kill()
            except Exception as exc:
                logger.warning("failed to kill ffmpeg (pid=%d): %r", process.pid, exc)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning("timed out waiting for ffmpeg (pid=%d) to exit", process.pid)
            except Exception as exc:
                logger.warning("failed waiting for ffmpeg (pid=%d): %r", process.pid, exc)
        _join_drainers(timeout=5.0)
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception as exc:
                logger.warning("failed closing ffmpeg pipe (pid=%d): %r", process.pid, exc)
        for thread in started_threads:
            if thread.is_alive():
                try:
                    thread.join(timeout=1.0)
                except Exception as exc:
                    logger.warning("failed joining ffmpeg pipe drainer after close: %r", exc)
        # After the writer exits, retain all fully published frames, including
        # those produced between the last poll and cancellation.
        try:
            publish_frames()
        finally:
            staging.cleanup()


def _extract_frames_opencv(
    video_path,
    frames_dir,
    progress_cb,
    progress_interval_s,
    cancel_event=None,
):
    """Extract frames using OpenCV sequential decode+write (fallback path)."""
    logger.debug("Using OpenCV for frame extraction (fallback)")
    valid = _valid_existing_frames(frames_dir, cancel_event, progress_cb)

    vidcap = cv2.VideoCapture(video_path)
    try:
        is_opened = vidcap.isOpened()
        total_frames = int(vidcap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = vidcap.get(cv2.CAP_PROP_FPS)
        width = int(vidcap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(vidcap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        logger.debug("VideoCapture opened: %s", is_opened)
        logger.debug(
            "Video properties: frames=%d, fps=%.3f, size=%dx%d",
            total_frames,
            fps,
            width,
            height,
        )

        success, image = vidcap.read()
        count = 0
        os.makedirs(frames_dir, exist_ok=True)

        last_progress_ts = 0.0
        start_time = time.time()

        while success:
            _raise_if_cancelled(cancel_event)
            if count in valid:
                success, image = vidcap.read()
                count += 1
                now = time.time()
                if progress_cb and now - last_progress_ts >= progress_interval_s:
                    last_progress_ts = now
                    progress_cb(count, total_frames or count, "Resuming video", now - start_time)
                    _raise_if_cancelled(cancel_event)
                continue
            # Use decoded pixels rather than possibly missing or rotated
            # container metadata. Resizing changes no frame indices or timing.
            image_height, image_width = image.shape[:2]
            output_size = frame_output_size(image_width, image_height)
            if output_size != (image_width, image_height):
                image = cv2.resize(image, output_size, interpolation=cv2.INTER_LINEAR)
            frame_path = os.path.join(frames_dir, f"frame{count}.jpg")
            temporary_path = os.path.join(frames_dir, f".frame{count}.tmp.jpg")
            if not cv2.imwrite(temporary_path, image):
                msg = (
                    f"cv2.imwrite failed at frame {count} -> {frame_path} "
                    "(disk full / unwritable?)"
                )
                logger.error("%s", msg)
                raise FrameExtractionError(msg)
            os.replace(temporary_path, frame_path)
            success, image = vidcap.read()
            count += 1
            if progress_cb:
                now = time.time()
                if (now - last_progress_ts) >= progress_interval_s or count >= total_frames:
                    last_progress_ts = now
                    progress_cb(count, total_frames or count, "Generating frames", now - start_time)
                    _raise_if_cancelled(cancel_event)
    finally:
        vidcap.release()
    logger.info("OpenCV extracted %d frames in %.1fs.", count, time.time() - start_time)
    if total_frames and count != total_frames:
        logger.warning(
            "Generated %d frames, but OpenCV reported %d total frames.", count, total_frames
        )
    return count


def create_frames(
    video_path,
    frames_dir,
    labeling_mode,
    video_name,
    progress_cb=None,
    progress_interval_s=1.0,
    original_frames_dir=None,
    cancel_event=None,
):
    logger.debug("Checking if frames need to be created")
    _raise_if_cancelled(cancel_event)

    if labeling_mode == "Reliability":
        if original_frames_dir is None:
            # Reliability projects copy frames from their non-reliability
            # original; derive its location from the canonical project layout.
            original_frames_dir = ProjectPaths(video_name).original.frames_dir
        if os.path.exists(original_frames_dir):
            logger.info(
                "Found existing frames at %s. Copying instead of generating",
                original_frames_dir,
            )
            os.makedirs(frames_dir, exist_ok=True)
            valid = _valid_existing_frames(frames_dir, cancel_event, progress_cb)
            source_items = os.listdir(original_frames_dir)
            frame_files = [filename for filename in source_items if _FRAME_RE.match(filename)]
            skipped_files = [filename for filename in source_items if not _FRAME_RE.match(filename)]
            if skipped_files:
                sample = ", ".join(skipped_files[:5])
                logger.warning(
                    "Reliability copy skipped %d non-frame items (sample: %s)",
                    len(skipped_files),
                    sample,
                )
            total_files = len(frame_files)
            avi = os.fspath(video_path).lower().endswith(".avi")
            start_time = time.time()
            last_progress_ts = 0.0
            for index, filename in enumerate(frame_files):
                _raise_if_cancelled(cancel_event)
                src = os.path.join(original_frames_dir, filename)
                dst = os.path.join(frames_dir, filename)
                try:
                    match = re.fullmatch(r"frame(\d+)\.jpg", filename)
                    if match is None or int(match.group(1)) not in valid:
                        if avi and not _complete_jpeg(src):
                            raise FrameExtractionError(f"Original project has an incomplete JPEG: {filename}")
                        temporary_path = os.path.join(frames_dir, ".copy-" + filename)
                        shutil.copy2(src, temporary_path)
                        os.replace(temporary_path, dst)
                except OSError as exc:
                    msg = f"reliability frame copy failed: {src} -> {dst}: {exc!r}"
                    logger.error("%s", msg)
                    raise FrameExtractionError(msg) from exc
                if progress_cb:
                    now = time.time()
                    if (now - last_progress_ts) >= progress_interval_s:
                        last_progress_ts = now
                        progress_cb(index + 1, total_files, "Copying frames", now - start_time)
                        _raise_if_cancelled(cancel_event)
            if progress_cb:
                now = time.time()
                progress_cb(total_files, total_files, "Copying frames", now - start_time)
                _raise_if_cancelled(cancel_event)
            logger.info(
                "Frames copied successfully (%d files in %.1fs).",
                total_files,
                time.time() - start_time,
            )
            if total_files == 0:
                raise FrameExtractionError(
                    f"Reliability copy produced 0 frames from {original_frames_dir}")
            return total_files

    logger.info("Creating frames from video")

    # Try ffmpeg first (faster), fall back to OpenCV.
    try:
        ffmpeg_args = (video_path, frames_dir, progress_cb, progress_interval_s)
        ffmpeg_ok = (
            _extract_frames_ffmpeg(*ffmpeg_args)
            if cancel_event is None
            else _extract_frames_ffmpeg(*ffmpeg_args, cancel_event=cancel_event)
        )
        if not ffmpeg_ok:
            logger.warning("Falling back to OpenCV extraction.")
            opencv_args = (video_path, frames_dir, progress_cb, progress_interval_s)
            if cancel_event is None:
                decoded = _extract_frames_opencv(*opencv_args)
            else:
                decoded = _extract_frames_opencv(*opencv_args, cancel_event=cancel_event)
            if decoded != _count_jpg_files(frames_dir):
                raise FrameExtractionError("Decoded frame count differs from the saved JPEGs.")
    except FrameExtractionError:
        raise
    except Exception as exc:
        msg = f"Unexpected failure while extracting frames from {video_path!r}: {exc!r}"
        logger.exception("%s", msg)
        raise FrameExtractionError(msg) from exc

    # Recount after extraction so the guard covers BOTH the ffmpeg and OpenCV
    # paths uniformly. A genuinely empty folder is a hard failure (rule 0:
    # never fail silently). The service verifies any probe discrepancy.
    _raise_if_cancelled(cancel_event)
    frame_count = _count_jpg_files(frames_dir)
    if frame_count == 0:
        msg = (f"Frame extraction produced 0 frames for {video_path!r}. "
               f"The file may be unreadable or use an unsupported codec.")
        logger.error("%s", msg)
        raise FrameExtractionError(msg)
    logger.info("create_frames() finished (%d frames).", frame_count)
    return frame_count

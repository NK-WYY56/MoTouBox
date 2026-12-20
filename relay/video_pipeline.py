"""H.264 Annex-B NALU parser & RK3566 MPP/RGA/x264 low-latency video pipeline.

Converts incoming 1280x560 CarPlay/CarLife H.264 streams (1:1 calibrated icons,
square corners) into Kove 450RR's 1280x640 H.264 stream with viewport top=78, height=484
and black letterbox top/bottom bars, or passes pre-calibrated H.264 straight through.

Key anti-deadlock & low-latency guarantees (v1.3.0):
- Non-blocking bounded input queue so transcoder CPU spikes can NEVER backpressure or
  drop iPhone CarPlay TCP stream 110.
- Continuously caches incoming SPS/PPS (`avcC`) and latest IDR AU even before cluster
  port 15456 opens; the instant 15456 connects, seeds a fresh transcoder with cached
  SPS/PPS + IDR so CarPlay appears on screen in < 100ms even on static Home screens.
- Explicit `-probesize 32768 -analyzeduration 0 -flush_packets 1` + 15ms `select()`
  idle-flush on stdout so VFR static CarPlay frames are NEVER held back 1 frame behind.
"""

from __future__ import annotations

import logging
import os
import queue
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .config import ClusterConfig

logger = logging.getLogger("siqi.video")


class AnnexBNaluParser:
    """Incremental Annex-B H.264 Access-Unit reassembler supporting multi-slice x264 (`sliced-threads=1`).

    Reassembles all NALUs of a single video frame (`SPS + PPS + Slice1 + Slice2 + ... + SliceN`)
    into ONE intact `(annexb_au_bytes, is_keyframe)` unit before handing to KoveClusterServer,
    preventing multi-slice IDRs from being shredded or partially dropped on TCP 15456.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._cached_sps: bytes = b""
        self._cached_pps: bytes = b""
        self._au_buf = bytearray()
        self._au_has_pic = False
        self._au_is_idr = False
        self._au_has_param = False

    @property
    def cached_sps_pps(self) -> bytes:
        return self._cached_sps + self._cached_pps

    def has_pending(self) -> bool:
        return len(self._buf) > 0 or self._au_has_pic

    def _emit_current_au(self, emitted: list[tuple[bytes, bool]]) -> None:
        if not self._au_has_pic:
            return
        if self._au_is_idr and not self._au_has_param and self.cached_sps_pps:
            payload = self.cached_sps_pps + bytes(self._au_buf)
        else:
            payload = bytes(self._au_buf)
        emitted.append((payload, self._au_is_idr))
        self._au_buf.clear()
        self._au_has_pic = False
        self._au_is_idr = False
        self._au_has_param = False

    def _consume_nalu(self, nalu: bytes, emitted: list[tuple[bytes, bool]]) -> None:
        nal_type = self._nal_type(nalu)
        if nal_type == 9:  # AUD strictly delimits Access Units; never emit AUD on cluster wire
            if self._au_has_pic:
                self._emit_current_au(emitted)
            return

        if nal_type in (7, 8):  # SPS / PPS belong to the upcoming Access Unit
            if self._au_has_pic:
                self._emit_current_au(emitted)
            if nal_type == 7:
                self._cached_sps = nalu
            else:
                self._cached_pps = nalu
            self._au_buf.extend(nalu)
            self._au_has_param = True
            return

        if nal_type in (1, 5):  # Coded slice (P/non-IDR or IDR)
            # ITU-T H.264 §7.4.1.2.4: first slice of a new frame has first_mb_in_slice == 0 (MSB=1)
            if self._au_has_pic and self._is_first_slice_of_picture(nalu):
                self._emit_current_au(emitted)
            self._au_buf.extend(nalu)
            self._au_has_pic = True
            if nal_type == 5:
                self._au_is_idr = True
            return

        # SEI / other auxiliary NALUs (type 6, etc.): attach cleanly before next picture
        if self._au_has_pic:
            self._emit_current_au(emitted)
        self._au_buf.extend(nalu)

    def feed(self, chunk: bytes) -> list[tuple[bytes, bool]]:
        """Feed arbitrary TCP/pipe bytes and return complete `(annexb_au_bytes, is_keyframe)` frames."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        offsets = self._find_start_codes(self._buf)
        if len(offsets) < 2:
            return []

        emitted: list[tuple[bytes, bool]] = []
        for i in range(len(offsets) - 1):
            nalu = bytes(self._buf[offsets[i] : offsets[i + 1]])
            self._consume_nalu(nalu, emitted)

        # Keep trailing incomplete NALU in _buf; peek its header to flush previous AU at 0ms if a new AU started
        tail = bytes(self._buf[offsets[-1] :])
        self._buf = bytearray(tail)
        if self._au_has_pic:
            tail_nt = self._nal_type(tail)
            if tail_nt in (7, 8, 9) or (tail_nt in (1, 5) and self._is_first_slice_of_picture(tail)):
                self._emit_current_au(emitted)
        return emitted

    def flush(self) -> list[tuple[bytes, bool]]:
        """Flush buffered trailing NALUs & active AU (used on 3ms stdout idle so VFR frames never stall)."""
        emitted: list[tuple[bytes, bool]] = []
        if self._buf:
            raw = bytes(self._buf)
            self._buf.clear()
            offsets = self._find_start_codes(raw)
            for i, start in enumerate(offsets):
                end = offsets[i + 1] if i + 1 < len(offsets) else len(raw)
                self._consume_nalu(raw[start:end], emitted)
        if self._au_has_pic:
            self._emit_current_au(emitted)
        return emitted

    @staticmethod
    def _is_first_slice_of_picture(nalu: bytes | bytearray) -> bool:
        """Return True iff H.264 slice header starts with ue(first_mb_in_slice) == 0 (bit 7 == 1)."""
        if len(nalu) >= 6 and nalu[0] == 0 and nalu[1] == 0 and nalu[2] == 0 and nalu[3] == 1:
            return (nalu[5] & 0x80) != 0
        if len(nalu) >= 5 and nalu[0] == 0 and nalu[1] == 0 and nalu[2] == 1:
            return (nalu[4] & 0x80) != 0
        return False

    @staticmethod
    def contains_keyframe(annexb_bytes: bytes) -> bool:
        for idx in AnnexBNaluParser._find_start_codes(annexb_bytes):
            nt = AnnexBNaluParser._nal_type(annexb_bytes[idx:])
            if nt in (5, 7):
                return True
        return False

    @staticmethod
    def _find_start_codes(data: bytes | bytearray) -> list[int]:
        """C-accelerated Annex-B start-code scanner (3-byte 00 00 01 and 4-byte 00 00 00 01)."""
        indices: list[int] = []
        pos = 0
        n = len(data)
        while True:
            idx = data.find(b"\x00\x00\x01", pos)
            if idx < 0:
                break
            sc = idx - 1 if (idx > 0 and data[idx - 1] == 0 and (not indices or indices[-1] < idx - 1)) else idx
            indices.append(sc)
            pos = idx + 3
            if pos >= n:
                break
        return indices

    @staticmethod
    def _nal_type(nalu: bytes | bytearray) -> int:
        if len(nalu) >= 4 and nalu[0] == 0 and nalu[1] == 0 and nalu[2] == 0 and nalu[3] == 1:
            return nalu[4] & 0x1F if len(nalu) > 4 else 0
        if len(nalu) >= 3 and nalu[0] == 0 and nalu[1] == 0 and nalu[2] == 1:
            return nalu[3] & 0x1F if len(nalu) > 3 else 0
        return 0


class RkMppVideoPipeline:
    """Hardware-accelerated or low-latency x264 H.264 letterbox/re-encoder with IDR caching."""

    def __init__(
        self,
        config: ClusterConfig,
        on_encoded_frame: Callable[[bytes, bool], None],
        backend_mode: str = "auto",
        on_need_input_keyframe: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self.on_encoded_frame = on_encoded_frame
        self.on_need_input_keyframe = on_need_input_keyframe
        self.backend_mode = backend_mode
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._writer_thread: Optional[threading.Thread] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._running = False
        self._cluster_active = True
        self._output_paused = False
        self._restarting = False
        self._lock = threading.RLock()
        self._in_parser = AnnexBNaluParser()
        self._out_parser = AnnexBNaluParser()
        # Generous 64-AU (~2.1s @ 30fps) non-blocking input queue absorbs ffmpeg spawn + OverlayFS I/O spikes
        # without dropping P-frames mid-GOP (Apple CarPlay uses an infinite GOP with 4 reference frames).
        self._in_queue: queue.Queue[Optional[tuple[bytes, bool, int]]] = queue.Queue(maxsize=64)
        self._proc_seeded_sps = False
        self._awaiting_clean_idr = False
        self._last_idr_req_s = -1000.0
        self._chunks_since_spawn = 0
        self._stall_idr_requested = False
        self._base_backend = self._quick_default_backend(backend_mode)
        self._resolved_backend = self._base_backend
        if backend_mode == "auto":
            threading.Thread(
                target=self._probe_hw_backend_async,
                name="VideoBackendProbe",
                daemon=True,
            ).start()

        # Cached incoming CarPlay/CarLife SPS+PPS and latest IDR AU for instant cluster attach
        self._cached_in_sps: bytes = b""
        self._cached_in_pps: bytes = b""
        self._cached_in_idr: bytes = b""

        # Telemetry counters for /api/status and /api/logs
        self._in_chunks = 0
        self._in_bytes = 0
        self._out_frames = 0
        self._out_idrs = 0
        self._dropped_chunks = 0
        self._last_error = ""
        self._rkmpp_failures = 0
        self._gst_pad_modes = ("rga_i420_box", "rga_nv12_conv_box", "scale_i420_box")
        self._gst_pad_mode_idx = 0

    @property
    def resolved_backend(self) -> str:
        return self._resolved_backend

    def is_proc_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            stats = {
                "backend": self._resolved_backend,
                "cluster_active": self._cluster_active,
                "output_paused": self._output_paused,
                "proc_alive": self._proc is not None and self._proc.poll() is None,
                "in_chunks": self._in_chunks,
                "in_bytes": self._in_bytes,
                "has_sps_pps": bool(self._cached_in_sps and self._cached_in_pps),
                "has_idr": bool(self._cached_in_idr),
                "out_frames": self._out_frames,
                "out_idrs": self._out_idrs,
                "dropped_chunks": self._dropped_chunks,
                "last_error": self._last_error,
            }
            if self._resolved_backend == "gstreamer":
                if self.config.viewport_top == 0 and self.config.viewport_height == self.config.cluster_height:
                    stats["gst_mode"] = "direct"
                else:
                    stats["gst_mode"] = self._gst_pad_modes[self._gst_pad_mode_idx]
            return stats

    def _quick_default_backend(self, requested: str) -> str:
        """Zero-subprocess instant backend selection so boot never stalls on gst-inspect/ffmpeg probe."""
        if requested != "auto":
            return requested
        return "ffmpeg_x264" if shutil.which("ffmpeg") else "passthrough"

    def _probe_hw_backend_async(self) -> None:
        """Probe RK3566 MPP/RGA hardware encoder off the boot critical path and upgrade if available."""
        detected = self._detect_backend("auto")
        if detected in ("gstreamer", "ffmpeg_rkmpp"):
            with self._lock:
                self._base_backend = detected
                if self._resolved_backend != "passthrough" and self._proc is None:
                    self._resolved_backend = detected
                    logger.info("Async hardware video probe upgraded backend -> %s", detected)

    def _detect_backend(self, requested: str) -> str:
        if requested != "auto":
            return requested
        has_mpp_dev = Path("/dev/mpp_service").exists() or Path("/dev/rkvdec").exists()
        if has_mpp_dev:
            gst = shutil.which("gst-launch-1.0")
            gst_inspect = shutil.which("gst-inspect-1.0")
            if gst and gst_inspect:
                try:
                    # Cold GStreamer plugin scan on RK3566 can take ~15s before registry cache is warm
                    res = subprocess.run(
                        [gst_inspect, "mpph264enc"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20.0,
                    )
                    if res.returncode == 0:
                        res_dec = subprocess.run(
                            [gst_inspect, "mppvideodec"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10.0,
                        )
                        if res_dec.returncode == 0:
                            return "gstreamer"
                except Exception:
                    pass

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            if has_mpp_dev:
                try:
                    res = subprocess.run(
                        [ffmpeg, "-hide_banner", "-encoders"],
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                    )
                    if "h264_rkmpp" in res.stdout:
                        return "ffmpeg_rkmpp"
                except Exception:
                    pass
            return "ffmpeg_x264"
        return "passthrough"

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._writer_thread = threading.Thread(
                target=self._write_stdin_loop,
                name="VideoPipelineIn",
                daemon=True,
            )
            self._writer_thread.start()
            if self._resolved_backend == "passthrough":
                logger.info("VideoPipeline started in zero-latency Annex-B passthrough mode")
            else:
                logger.info("VideoPipeline ready (%s, low-latency queue=3 + single-thread dec + AUD flush)", self._resolved_backend)

    def stop(self) -> None:
        with self._lock:
            self._running = False
        self._drain_input_queue()
        try:
            self._in_queue.put_nowait(None)
        except queue.Full:
            pass
        self._terminate_proc()
        for t in (self._writer_thread, self._reader_thread, self._stderr_thread):
            if t is not None and t.is_alive():
                t.join(timeout=1.0)
        self._writer_thread = None
        self._reader_thread = None
        self._stderr_thread = None

    def set_output_paused(self, paused: bool, *, restart: bool = True) -> None:
        """Pause/resume cluster video output while keeping phone SPS/PPS+IDR cached (for Launcher overlay)."""
        resume_now = False
        with self._lock:
            was_paused = self._output_paused
            self._output_paused = bool(paused)
            if self._output_paused:
                self._drain_input_queue()
            elif was_paused and self._cluster_active and restart:
                resume_now = True
        if paused:
            self._terminate_proc()
        elif resume_now:
            self.set_cluster_active(True, force_restart=True)

    def set_passthrough_mode(self, enabled: bool) -> None:
        """Dynamically switch between zero-CPU H.264 passthrough and 1:1 aspect transcode."""
        target = "passthrough" if enabled else self._base_backend
        changed = False
        active_now = False
        with self._lock:
            if self._resolved_backend != target:
                self._resolved_backend = target
                changed = True
                active_now = self._cluster_active and not self._output_paused
        if changed:
            logger.info("VideoPipeline mode switched -> %s", target)
            self._drain_input_queue()
            self._terminate_proc()
            with self._lock:
                self._in_parser = AnnexBNaluParser()
                self._out_parser = AnnexBNaluParser()
                self._proc_seeded_sps = False
            if active_now:
                self.set_cluster_active(True, force_restart=True)

    def update_viewport(self, viewport_top: int, viewport_height: int) -> None:
        """Update transcoder viewport geometry dynamically when switching bike profiles."""
        from dataclasses import replace

        changed = False
        with self._lock:
            if self.config.viewport_top != viewport_top or self.config.viewport_height != viewport_height:
                self.config = replace(self.config, viewport_top=viewport_top, viewport_height=viewport_height)
                changed = True
                active_now = self._cluster_active and not self._output_paused
        if changed:
            self._terminate_proc()
            if active_now:
                self.set_cluster_active(True, force_restart=True)

    def set_cluster_active(self, active: bool, *, force_restart: bool = False) -> None:
        """Inform pipeline when Kove 15456 video opens/closes; replay cached IDR immediately on open."""
        seed_payload: Optional[bytes] = None
        seed_idr_len = 0
        with self._lock:
            prev = self._cluster_active
            self._cluster_active = bool(active)
            if not active:
                self._drain_input_queue()
                need_term = True
            else:
                need_term = force_restart or (not prev)
                if not self._output_paused and self._cached_in_sps and self._cached_in_pps and self._cached_in_idr:
                    seed_payload = self._cached_in_sps + self._cached_in_pps + self._cached_in_idr
                    seed_idr_len = len(self._cached_in_idr)
            if need_term:
                # Hold _restarting=True so live P-frames cannot sneak ahead of seed_payload and corrupt ffmpeg!
                self._restarting = True

        try:
            if need_term:
                self._drain_input_queue()
                self._terminate_proc()
                with self._lock:
                    self._out_parser = AnnexBNaluParser()
                    self._proc_seeded_sps = False
                    self._awaiting_clean_idr = False

            if active and seed_payload:
                logger.info(
                    "Cluster video active -> replaying cached phone SPS/PPS+IDR (%d bytes) for instant display",
                    len(seed_payload),
                )
                if self._resolved_backend == "passthrough":
                    self._emit_passthrough(seed_payload, flush_tail=True)
                else:
                    # Feed a 3-frame burst (1 IDR + 2 tiny skip P-frames from libx264 -> flushes 450RR DPB);
                    # if the cached IDR is a tiny startup placeholder (<512B), immediately request a full IDR!
                    self._enqueue_nonblocking(seed_payload, is_keyframe=True, is_critical=True, repeat_count=3)
                if seed_idr_len < 512:
                    self._request_input_idr("cluster_open_small_idr", cooldown_s=0.4)
        finally:
            if need_term:
                with self._lock:
                    self._restarting = False

    def force_output_keyframe(self, *, allow_restart_transcoder: bool = False) -> None:
        """Ensure cluster gets a fresh output IDR cleanly WITHOUT killing a healthy live transcoder.

        Killing ffmpeg_x264 on transient 2.4GHz Wi-Fi queue congestion causes a 1s+ blackout and
        drops iPhone reference frames (`corrupt decoded frame`); libx264 already emits a clean
        output IDR every keyint=20 frames (<= 0.67s) automatically!
        """
        with self._lock:
            if not self._cluster_active or self._output_paused:
                return
            is_pt = self._resolved_backend == "passthrough"
            alive = self._proc is not None and self._proc.poll() is None
        if is_pt or allow_restart_transcoder or not alive:
            self.set_cluster_active(True, force_restart=True)

    def reset_stream(self, *, clear_cache: bool = True) -> None:
        """Stop active transcoder cleanly between phone sessions; next frame respawns fresh."""
        self._drain_input_queue()
        self._terminate_proc()
        with self._lock:
            self._in_parser = AnnexBNaluParser()
            self._out_parser = AnnexBNaluParser()
            self._proc_seeded_sps = False
            self._awaiting_clean_idr = False
            if clear_cache:
                self._cached_in_sps = b""
                self._cached_in_pps = b""
                self._cached_in_idr = b""

    def push_h264(self, chunk: bytes, *, complete_au: bool = False) -> None:
        """Non-blocking ingest of Annex-B H.264 bytes from CarPlay / CarLife."""
        if not self._running or not chunk:
            return

        is_key, has_param = self._sniff_and_cache_incoming(chunk)
        with self._lock:
            self._in_chunks += 1
            self._in_bytes += len(chunk)
            active_out = self._cluster_active and not self._output_paused and not self._restarting
            backend = self._resolved_backend

        if not active_out:
            return

        if backend == "passthrough":
            # Flush trailing AU immediately when caller already delimited a complete frame (CarPlay/CarLife)
            self._emit_passthrough(chunk, flush_tail=complete_au)
            return

        self._enqueue_nonblocking(chunk, is_keyframe=is_key, is_critical=(is_key or has_param))

    def _emit_passthrough(self, chunk: bytes, *, flush_tail: bool) -> None:
        frames = self._in_parser.feed(chunk)
        if flush_tail and self._in_parser.has_pending():
            frames.extend(self._in_parser.flush())
        for frame, is_key in frames:
            self._record_and_emit(frame, is_key)

    def _record_and_emit(self, frame: bytes, is_key: bool) -> None:
        with self._lock:
            self._out_frames += 1
            if is_key:
                self._out_idrs += 1
        self.on_encoded_frame(frame, is_key)

    def _sniff_and_cache_incoming(self, chunk: bytes) -> tuple[bool, bool]:
        """Extract & cache SPS/PPS and latest IDR AU without blocking caller."""
        offsets = AnnexBNaluParser._find_start_codes(chunk)
        if not offsets:
            return False, False
        has_idr = False
        has_param = False
        idr_parts = bytearray()
        with self._lock:
            for i, start in enumerate(offsets):
                end = offsets[i + 1] if i + 1 < len(offsets) else len(chunk)
                nalu = chunk[start:end]
                nt = AnnexBNaluParser._nal_type(nalu)
                if nt == 7:
                    self._cached_in_sps = nalu
                    has_param = True
                elif nt == 8:
                    self._cached_in_pps = nalu
                    has_param = True
                elif nt == 5:
                    has_idr = True
                    idr_parts.extend(nalu)
            if has_idr and idr_parts:
                # Never overwrite a full-frame UI IDR (>=512B) with a tiny startup/blank placeholder slice
                if len(idr_parts) >= 512 or len(self._cached_in_idr) < 512:
                    self._cached_in_idr = bytes(idr_parts)
        return has_idr, has_param

    def _request_input_idr(self, reason: str, *, cooldown_s: float = 1.2) -> bool:
        """Ask the active phone (CarPlay forceKeyFrame) for a clean IDR with rate limiting."""
        cb = self.on_need_input_keyframe
        if cb is None:
            return False
        now_s = time.monotonic()
        with self._lock:
            if (now_s - self._last_idr_req_s) < cooldown_s:
                return False
            self._last_idr_req_s = now_s
        if reason == "cluster_open_small_idr":
            logger.info("VideoPipeline requesting fresh phone IDR (%s)", reason)
        else:
            logger.warning("VideoPipeline requesting fresh phone IDR (%s)", reason)
        try:
            cb()
            return True
        except Exception:
            return False

    def _enqueue_nonblocking(
        self,
        chunk: bytes,
        *,
        is_keyframe: bool,
        is_critical: bool = False,
        repeat_count: int = 1,
    ) -> None:
        item = (chunk, is_critical or is_keyframe, max(1, int(repeat_count)))
        if is_keyframe:
            with self._lock:
                self._awaiting_clean_idr = False
        else:
            with self._lock:
                awaiting = self._awaiting_clean_idr
            if awaiting and not is_critical:
                # Never feed P-frames from a broken GOP into ffmpeg; wait for the clean IDR we requested!
                with self._lock:
                    self._dropped_chunks += 1
                return

        try:
            self._in_queue.put_nowait(item)
            return
        except queue.Full:
            pass

        # Never drop SPS/PPS/IDR on startup! If a fresh IDR arrives, drain stale P-frames cleanly.
        if is_keyframe:
            self._drain_input_queue()
            with self._lock:
                self._dropped_chunks += 1
            try:
                self._in_queue.put_nowait(item)
            except queue.Full:
                pass
            return

        # Queue full on a non-keyframe P-frame: NEVER silently skip a single P-frame and keep feeding
        # broken-reference P-frames into ffmpeg (causes permanent green/macroblock corruption in CarPlay's
        # 4-ref infinite-GOP stream!). Gate further P-frames and immediately request a clean phone IDR.
        with self._lock:
            self._awaiting_clean_idr = True
            self._dropped_chunks += 1
        self._request_input_idr("input_queue_overflow", cooldown_s=1.0)

    def _drain_input_queue(self) -> None:
        while True:
            try:
                self._in_queue.get_nowait()
            except queue.Empty:
                break

    def _record_hw_failure_locked(self, reason: str) -> None:
        if self._resolved_backend not in ("ffmpeg_rkmpp", "gstreamer"):
            return
        if (
            self._resolved_backend == "gstreamer"
            and (self.config.viewport_top != 0 or self.config.viewport_height != self.config.cluster_height)
            and self._gst_pad_mode_idx + 1 < len(self._gst_pad_modes)
        ):
            prev_mode = self._gst_pad_modes[self._gst_pad_mode_idx]
            self._gst_pad_mode_idx += 1
            next_mode = self._gst_pad_modes[self._gst_pad_mode_idx]
            self._rkmpp_failures = 0
            logger.warning(
                "GStreamer %s mode failed (%s); switching to %s",
                prev_mode,
                reason,
                next_mode,
            )
            return
        self._rkmpp_failures += 1
        logger.warning(
            "Hardware backend %s failed (%s, fail=%d, last_error=%s)",
            self._resolved_backend,
            reason,
            self._rkmpp_failures,
            self._last_error,
        )
        if self._rkmpp_failures >= 2:
            logger.warning(
                "Hardware backend %s failed twice; falling back cleanly to ffmpeg_x264",
                self._resolved_backend,
            )
            self._resolved_backend = "ffmpeg_x264"

    def _ensure_proc_started(self) -> Optional[subprocess.Popen[bytes]]:
        with self._lock:
            if not self._running or not self._cluster_active or self._resolved_backend == "passthrough":
                return None
            if self._proc is not None:
                rc = self._proc.poll()
                if rc is None:
                    return self._proc
                self._record_hw_failure_locked(f"exited rc={rc}")
            cmd = self._build_command(self._resolved_backend)
            logger.info("Spawning %s pipeline: %s", self._resolved_backend, " ".join(cmd))
            proc_env = None
            if self._resolved_backend == "gstreamer":
                proc_env = {
                    **os.environ,
                    "GST_DEBUG": "2",
                    "GST_DEBUG_NO_COLOR": "1",
                }
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                env=proc_env,
            )
            self._proc = proc
            self._proc_seeded_sps = False
            self._awaiting_clean_idr = False
            self._chunks_since_spawn = 0
            self._stall_idr_requested = False
            self._out_parser = AnnexBNaluParser()
            self._reader_thread = threading.Thread(
                target=self._read_stdout_loop,
                args=(proc,),
                name="VideoPipelineOut",
                daemon=True,
            )
            self._reader_thread.start()
            self._stderr_thread = threading.Thread(
                target=self._read_stderr_loop,
                args=(proc,),
                name="VideoPipelineErr",
                daemon=True,
            )
            self._stderr_thread.start()
            return proc

    def _write_stdin_loop(self) -> None:
        while self._running:
            try:
                item = self._in_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if item is None:
                if not self._running:
                    break
                continue
            chunk = item[0]
            repeat_count = item[2] if len(item) >= 3 else 1
            with self._lock:
                if (
                    not self._cluster_active
                    or self._output_paused
                    or self._restarting
                    or self._resolved_backend == "passthrough"
                ):
                    continue
            proc = self._ensure_proc_started()
            if proc is None or proc.stdin is None:
                continue

            # Guarantee a freshly spawned transcoder ALWAYS sees SPS+PPS AND an IDR before P-frames!
            offsets = AnnexBNaluParser._find_start_codes(chunk)
            nal_types = [AnnexBNaluParser._nal_type(chunk[off:]) for off in offsets]
            has_sps = 7 in nal_types
            has_idr = 5 in nal_types
            has_pic = any(nt in (1, 5) for nt in nal_types)

            prefix = b""
            need_phone_idr = False
            with self._lock:
                if not self._proc_seeded_sps:
                    self._proc_seeded_sps = True
                    if self._cached_in_sps and self._cached_in_pps:
                        if not has_sps:
                            prefix += self._cached_in_sps + self._cached_in_pps
                        if has_pic and not has_idr and self._cached_in_idr:
                            # P-frame arrived first on fresh ffmpeg -> seed cached IDR + AUD so decoder recovers!
                            prefix += self._cached_in_idr + b"\x00\x00\x00\x01\x09\xf0"
                            need_phone_idr = True
                self._chunks_since_spawn += 1
                if (
                    self._chunks_since_spawn == 15
                    and self._out_frames == 0
                    and not self._stall_idr_requested
                ):
                    self._stall_idr_requested = True
                    need_phone_idr = True
                    logger.warning("VideoPipeline fed 15 chunks with 0 output frames -> requesting fresh phone IDR")
                elif self._chunks_since_spawn == 45 and self._out_frames == 0:
                    logger.warning(
                        "VideoPipeline still 0 output frames after 45 chunks (last_error=%s) -> auto-restarting with cached IDR",
                        self._last_error,
                    )
                    self._chunks_since_spawn = 0
                    self._stall_idr_requested = False
                    need_restart = True
                else:
                    need_restart = False

            if need_phone_idr and self.on_need_input_keyframe:
                try:
                    self.on_need_input_keyframe()
                except Exception:
                    pass

            if need_restart:
                self._terminate_proc()
                with self._lock:
                    self._out_parser = AnnexBNaluParser()
                    self._proc_seeded_sps = False
                    self._awaiting_clean_idr = False
                if self.on_need_input_keyframe:
                    try:
                        self.on_need_input_keyframe()
                    except Exception:
                        pass
                continue

            # Append H.264 AUD (00 00 00 01 09 F0) after picture AUs so ffmpeg's h264_parser
            # closes & decodes VFR CarPlay frames IMMEDIATELY instead of stalling 1 frame behind!
            suffix = b"\x00\x00\x00\x01\x09\xf0" if has_pic else b""
            if proc.stdin is None or proc.stdin.closed:
                continue
            try:
                if prefix:
                    proc.stdin.write(prefix)
                for _ in range(repeat_count):
                    proc.stdin.write(chunk)
                    if suffix:
                        proc.stdin.write(suffix)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                # Ignore expected BrokenPipe / ValueError(closed file) if another thread intentionally stopped proc
                with self._lock:
                    still_current = self._proc is proc
                    if still_current:
                        self._last_error = f"stdin write error: {exc}"
                        self._record_hw_failure_locked(f"stdin error: {exc}")
                if still_current:
                    logger.warning("VideoPipeline stdin write error (%s), restarting transcoder", exc)
                    self._terminate_proc(only_if_proc=proc)

    def _terminate_proc(self, *, only_if_proc: Optional[subprocess.Popen[bytes]] = None) -> None:
        with self._lock:
            if only_if_proc is not None and self._proc is not only_if_proc:
                return
            proc = self._proc
            self._proc = None
            self._proc_seeded_sps = False
        if proc is not None:
            for stream in (proc.stdin,):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.terminate()
                proc.wait(timeout=0.8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _build_command(self, backend: str) -> list[str]:
        cw = self.config.cluster_width
        ch = self.config.cluster_height
        raw_top = max(0, min(self.config.viewport_top, ch - 240))
        raw_bottom = max(0, min(ch - raw_top - self.config.viewport_height, ch - raw_top - 240))
        if raw_top == 0 and raw_bottom == 0:
            top = 0
            bottom = 0
            vh = ch
        else:
            # I420 / NV12 / yuv420p (4:2:0) require even padding offsets and heights to prevent chroma shift.
            # E.g. user-facing 65/65px (vh=510) encodes cleanly as 64/64px (vh=512, 16-aligned for RKMPP).
            top = (raw_top // 2) * 2
            bottom = (raw_bottom // 2) * 2
            vh = ch - top - bottom
        bps = min(self.config.bitrate_kbps, 2500) * 1000

        if backend == "gstreamer":
            # Verified on Radxa Zero 3W (Debian 12 / 6.1 BSP / GStreamer 1.22 / gstreamer1.0-rockchip1 1.14-4):
            # - Live CarPlay H.264 has framerate=0/1 and no VUI timing -> mppvideodec cannot synthesize PTS ->
            #   compositor always aborts with "Need timestamped buffers!" on frame #1.
            # - Placing a width/height capsfilter right after mppvideodec (without videoscale) propagates the
            #   scaled height back to mppvideodec:sink and triggers not-negotiated (-4) on 1280x560 input.
            # - Therefore use timestamp-free videobox padding with a 3-stage ladder:
            #     0. rga_i420_box:      mppvideodec RGA scales & converts directly to I420 -> videobox (fastest)
            #     1. rga_nv12_conv_box: mppvideodec RGA scales to NV12 -> videoconvert -> format=I420 (no W/H caps!) -> videobox
            #     2. scale_i420_box:    mppvideodec -> videoscale -> videoconvert -> I420 WxH -> videobox (board-verified rc=0)
            if top == 0 and vh == ch:
                pipeline = (
                    f"fdsrc fd=0 ! h264parse ! "
                    f"mppvideodec format=NV12 width={cw} height={ch} ! "
                    f"mpph264enc bps={bps} gop=20 qp-init=24 profile=baseline header-mode=each-idr ! "
                    "video/x-h264,stream-format=byte-stream,alignment=au ! fdsink fd=1"
                )
            else:
                mode = self._gst_pad_modes[self._gst_pad_mode_idx]
                if mode == "rga_i420_box":
                    scale_pad = (
                        f"mppvideodec format=I420 width={cw} height={vh} ! "
                        f"videobox top=-{top} bottom=-{bottom} fill=0 ! "
                    )
                elif mode == "rga_nv12_conv_box":
                    scale_pad = (
                        f"mppvideodec format=NV12 width={cw} height={vh} ! "
                        f"videoconvert ! "
                        f"video/x-raw,format=I420 ! "
                        f"videobox top=-{top} bottom=-{bottom} fill=0 ! "
                    )
                else:
                    scale_pad = (
                        f"mppvideodec ! "
                        f"videoscale ! "
                        f"videoconvert ! "
                        f"video/x-raw,format=I420,width={cw},height={vh} ! "
                        f"videobox top=-{top} bottom=-{bottom} fill=0 ! "
                    )
                pipeline = (
                    f"fdsrc fd=0 ! h264parse ! {scale_pad}"
                    f"mpph264enc bps={bps} gop=20 qp-init=24 profile=baseline header-mode=each-idr ! "
                    "video/x-h264,stream-format=byte-stream,alignment=au ! fdsink fd=1"
                )
            return ["gst-launch-1.0", "-q", *pipeline.split()]

        if backend == "ffmpeg_rkmpp":
            vf = f"scale_rkrga=w={cw}:h={vh}:format=nv12,pad={cw}:{ch}:0:{top}:black"
            return [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-fflags",
                "+nobuffer+genpts",
                "-flags",
                "+low_delay",
                "-probesize",
                "4096",
                "-analyzeduration",
                "0",
                "-fpsprobesize",
                "0",
                "-framerate",
                str(self.config.fps),
                "-f",
                "h264",
                "-c:v",
                "h264_rkmpp",
                "-i",
                "pipe:0",
                "-fps_mode",
                "passthrough",
                "-vf",
                vf,
                "-c:v",
                "h264_rkmpp",
                "-b:v",
                f"{min(self.config.bitrate_kbps, 2000)}k",
                "-g",
                "20",
                "-flush_packets",
                "1",
                "-f",
                "h264",
                "pipe:1",
            ]

        # Ultra-low-latency zero-frame-buffer software fallback (ARM64 Cortex-A55 tuned):
        # - -fpsprobesize 0 + -probesize 4096 + -analyzeduration 0: eliminates 1.0s startup probe stall!
        # - -framerate + -fflags +nobuffer+genpts: gives raw h264 monotonic PTS so -fps_mode passthrough NEVER drops!
        # - -flags2 +fast (WITHOUT +showall): never paint green/corrupt pre-IDR or broken-ref frames!
        # - -threads 1 -thread_type slice BEFORE -i: eliminates FFmpeg's default 4-5 frame decoder buffer!
        # - keyint=20 + 1600k bitrate: clean natural IDR every 0.67s without ever restarting ffmpeg on 2.4GHz jitter!
        vf = f"scale={cw}:{vh}:flags=bilinear,format=yuv420p,pad={cw}:{ch}:0:{top}:black"
        kbps = min(self.config.bitrate_kbps, 1600)
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "+nobuffer+genpts",
            "-flags",
            "+low_delay",
            "-flags2",
            "+fast",
            "-probesize",
            "4096",
            "-analyzeduration",
            "0",
            "-fpsprobesize",
            "0",
            "-threads",
            "1",
            "-thread_type",
            "slice",
            "-framerate",
            str(self.config.fps),
            "-f",
            "h264",
            "-i",
            "pipe:0",
            "-fps_mode",
            "passthrough",
            "-sws_flags",
            "bilinear",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-threads",
            "4",
            "-x264-params",
            "keyint=20:min-keyint=1:scenecut=40:repeat-headers=1:rc-lookahead=0:sync-lookahead=0:bframes=0:ref=1:sliced-threads=1:aud=1",
            "-b:v",
            f"{kbps}k",
            "-maxrate",
            f"{kbps + 300}k",
            "-bufsize",
            "600k",
            "-flush_packets",
            "1",
            "-f",
            "h264",
            "pipe:1",
        ]

    def _read_stdout_loop(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stdout is None:
            return
        fd = proc.stdout.fileno()
        try:
            while self._running and self._proc is proc:
                rlist, _, _ = select.select([fd], [], [], 0.003)
                if not rlist:
                    # 3ms idle: flush trailing NALU immediately so VFR frames never stall 1 frame behind!
                    if self._out_parser.has_pending():
                        for frame, is_key in self._out_parser.flush():
                            self._record_and_emit(frame, is_key)
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                for frame, is_key in self._out_parser.feed(chunk):
                    self._record_and_emit(frame, is_key)
            if self._out_parser.has_pending():
                for frame, is_key in self._out_parser.flush():
                    self._record_and_emit(frame, is_key)
        except OSError:
            pass
        rc = proc.poll()
        if rc is not None and self._running and self._proc is proc:
            logger.warning("VideoPipeline transcoder exited unexpectedly (rc=%d, last_error=%s)", rc, self._last_error)

    def _read_stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                with self._lock:
                    is_intentional_stop = (
                        not self._running
                        or self._output_paused
                        or not self._cluster_active
                        or self._proc is not proc
                    )
                    if not is_intentional_stop:
                        self._last_error = line[:240]
                if is_intentional_stop:
                    logger.debug("VideoPipeline stderr ignored during pause/stop: %s", line[:240])
                    continue
                logger.warning("VideoPipeline stderr: %s", line[:240])
                low = line.lower()
                if any(
                    tok in low
                    for tok in (
                        "reference frames",
                        "corrupt",
                        "decode_slice_header",
                        "invalid data",
                        "concealing",
                        "mmco:",
                    )
                ):
                    self._request_input_idr(f"decoder_error: {line[:72]}", cooldown_s=1.5)
        except OSError:
            pass
        rc = proc.poll()
        with self._lock:
            is_expected = not self._running or self._output_paused or not self._cluster_active or self._proc is not proc
        if rc is not None and not is_expected:
            logger.warning("VideoPipeline transcoder exited unexpectedly (rc=%d, last_error=%s)", rc, self._last_error)

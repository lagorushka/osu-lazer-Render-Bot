"""Захват звука через Windows WASAPI Loopback (pyaudiowpatch) в реальном времени для FFmpeg."""

from __future__ import annotations

import logging
import queue
import socket
import threading
import time
from dataclasses import dataclass

import pyaudiowpatch as pyaudio

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LoopbackDeviceInfo:
    index: int
    name: str
    channels: int
    sample_rate: int


class CaptureSyncClock:
    """Общая точка отсчёта времени (t0) для синхронизации аудио- и видеопотоков."""

    def __init__(self) -> None:
        self.t0: float | None = None
        self._lock = threading.Lock()

    def get_or_set_t0(self) -> float:
        with self._lock:
            if self.t0 is None:
                self.t0 = time.perf_counter()
            return self.t0


def list_loopback_devices() -> list[LoopbackDeviceInfo]:
    """Возвращает список доступных WASAPI Loopback устройств воспроизведения."""
    devices: list[LoopbackDeviceInfo] = []
    with pyaudio.PyAudio() as p:
        for dev in p.get_loopback_device_info_generator():
            devices.append(
                LoopbackDeviceInfo(
                    index=int(dev["index"]),
                    name=str(dev["name"]),
                    channels=int(dev["maxInputChannels"]),
                    sample_rate=int(dev["defaultSampleRate"]),
                )
            )
    return devices


def find_loopback_device(preferred_name: str) -> LoopbackDeviceInfo | None:
    """Находит WASAPI Loopback устройство по полному имени или подстроке (без учёта регистра)."""
    target = preferred_name.strip().lower()
    if not target:
        return None

    devices = list_loopback_devices()
    # 1. Точное совпадение (с учётом того, что pyaudiowpatch добавляет ' [Loopback]')
    for dev in devices:
        clean_name = dev.name.removesuffix(" [Loopback]").strip().lower()
        if clean_name == target or dev.name.strip().lower() == target:
            return dev

    # 2. Поиск по подстроке
    for dev in devices:
        if target in dev.name.lower():
            return dev

    return None


class WasapiLoopbackTcpStreamer:
    """
    Захватывает звук с виртуального устройства воспроизведения (например, CABLE Input)
    через WASAPI Loopback и отдаёт непрерывный PCM-поток (s16le, stereo) по локальному TCP
    напрямую в FFmpeg.
    """

    def __init__(self, device_name: str, sync_clock: CaptureSyncClock | None = None) -> None:
        self.device_name = device_name
        self.sync_clock = sync_clock
        self._device: LoopbackDeviceInfo | None = None
        self._server_sock: socket.socket | None = None
        self._client_sock: socket.socket | None = None
        self._pa: pyaudio.PyAudio | None = None
        self._stream = None
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._stop_event = threading.Event()
        self._connected_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self.sample_rate: int = 48000
        self.output_channels: int = 2
        self.captured_bytes: int = 0
        self.nonzero_chunks: int = 0
        self.error: str | None = None

    @property
    def ffmpeg_input_url(self) -> str:
        return f"tcp://127.0.0.1:{self.port}"

    def start(self) -> LoopbackDeviceInfo:
        dev = find_loopback_device(self.device_name)
        if dev is None:
            available = ", ".join(d.name for d in list_loopback_devices()) or "нет устройств"
            raise RuntimeError(
                f"Не найдено WASAPI Loopback устройство '{self.device_name}'. "
                f"Доступные устройства: {available}"
            )

        self._device = dev
        self.sample_rate = dev.sample_rate
        self.output_channels = 2 if dev.channels >= 2 else 1

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(0.5)
        self._server_sock = srv
        self.port = int(srv.getsockname()[1])

        self._pa = pyaudio.PyAudio()
        in_channels = dev.channels
        frames_per_buffer = max(128, int(self.sample_rate * 0.01))  # ~10 мс для минимальной задержки

        def _audio_callback(in_data: bytes, frame_count: int, time_info, status):
            if self._stop_event.is_set():
                return (None, pyaudio.paComplete)
            pcm = in_data
            if in_channels > 2:
                # Берём только передние левый и правый каналы (FL, FR) из 16-битного интерливированного PCM
                stride = in_channels * 2
                mv = memoryview(in_data)
                out = bytearray(frame_count * 4)
                for i in range(frame_count):
                    src = i * stride
                    dst = i * 4
                    out[dst : dst + 4] = mv[src : src + 4]
                pcm = bytes(out)

            try:
                self._queue.put_nowait(pcm)
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.put_nowait(pcm)
                except queue.Empty:
                    pass
            return (None, pyaudio.paContinue)

        self._stream = self._pa.open(
            format=pyaudio.paInt16,
            channels=in_channels,
            rate=self.sample_rate,
            input=True,
            input_device_index=dev.index,
            frames_per_buffer=frames_per_buffer,
            stream_callback=_audio_callback,
        )
        self._stream.start_stream()

        self._thread = threading.Thread(target=self._run_tcp_loop, name="wasapi-loopback-tcp", daemon=True)
        self._thread.start()
        return dev

    def _run_tcp_loop(self) -> None:
        assert self._server_sock is not None
        conn: socket.socket | None = None

        # Ждём подключения FFmpeg
        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_sock.accept()
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._client_sock = conn
                self._connected_event.set()
                break
            except socket.timeout:
                continue
            except OSError as exc:
                self.error = str(exc)
                return

        if conn is None:
            return

        # Очищаем накопленное до подключения FFmpeg и фиксируем общую точку отсчёта t0
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

        t0 = self.sync_clock.get_or_set_t0() if self.sync_clock is not None else time.perf_counter()
        bytes_per_frame = self.output_channels * 2
        frames_sent = 0
        poll_timeout = 0.01
        cushion_frames = int(self.sample_rate * 0.01)
        gap_threshold_frames = int(self.sample_rate * 0.04)

        try:
            while not self._stop_event.is_set():
                try:
                    chunk = self._queue.get(timeout=poll_timeout)
                    chunk_frames = len(chunk) // bytes_per_frame
                    now_frames = int((time.perf_counter() - t0) * self.sample_rate)

                    # Если была пауза тишины (WASAPI не слал пакеты) — допишем ровно недостающую тишину,
                    # чтобы реальный звук лёг точно на свой wall-clock таймкод.
                    missing = now_frames - (frames_sent + chunk_frames)
                    if missing > gap_threshold_frames:
                        pad_frames = missing - cushion_frames
                        if pad_frames > 0:
                            pad_bytes = bytes(pad_frames * bytes_per_frame)
                            conn.sendall(pad_bytes)
                            self.captured_bytes += len(pad_bytes)
                            frames_sent += pad_frames

                    conn.sendall(chunk)
                    self.captured_bytes += len(chunk)
                    frames_sent += chunk_frames
                    if any(chunk):
                        self.nonzero_chunks += 1
                except queue.Empty:
                    # При полной тишине на устройстве WASAPI Loopback не присылает пакеты —
                    # плавно дописываем тишину по общему wall-clock t0.
                    now_frames = int((time.perf_counter() - t0) * self.sample_rate)
                    deficit = now_frames - frames_sent - cushion_frames
                    if deficit >= int(self.sample_rate * 0.02):
                        pad_bytes = bytes(deficit * bytes_per_frame)
                        conn.sendall(pad_bytes)
                        self.captured_bytes += len(pad_bytes)
                        frames_sent += deficit
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            self._client_sock = None

    def stop(self) -> None:
        self._stop_event.set()

        if self._stream is not None:
            try:
                if self._stream.is_active():
                    self._stream.stop_stream()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None

        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None

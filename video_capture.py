"""Фоновый захват окна osu-bot-render (PrintWindow PW_RENDERFULLCONTENT) и отправка окна позади всех окон."""

from __future__ import annotations

import ctypes
import logging
import socket
import threading
import time
from ctypes import wintypes

logger = logging.getLogger(__name__)

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

HWND_BOTTOM = wintypes.HWND(1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
PW_FLAGS = PW_CLIENTONLY | PW_RENDERFULLCONTENT

BI_RGB = 0
DIB_RGB_COLORS = 0

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def find_window_for_pid(pid: int, title_substring: str | None = None) -> int | None:
    """Находит HWND видимого верхнеуровневого окна по PID процесса (и опционально по заголовку)."""
    matches: list[int] = []

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != pid:
            return True

        rect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        if rect.right - rect.left < 200 or rect.bottom - rect.top < 200:
            return True

        if title_substring:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            if title_substring.lower() not in buf.value.lower():
                return True

        matches.append(hwnd)
        return False

    user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    if matches:
        return matches[0]

    # Фолбэк по заголовку, если PID не совпал
    if title_substring:
        hwnd = user32.FindWindowW(None, title_substring)
        if hwnd:
            return int(hwnd)
    return None


def send_window_to_back(hwnd: int) -> None:
    """Убирает окно в самый низ Z-order (позади всех окон) и запрещает перехват фокуса."""
    try:
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if not (ex_style & WS_EX_NOACTIVATE):
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE)
        user32.SetWindowPos(
            hwnd,
            HWND_BOTTOM,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
    except Exception:
        pass


def push_process_window_to_back(pid: int, title_substring: str | None = None) -> int | None:
    """Находит окно процесса и отправляет его позади всех остальных окон без захвата фокуса."""
    hwnd = find_window_for_pid(pid, title_substring) or find_window_for_pid(pid, None)
    if hwnd:
        send_window_to_back(hwnd)
    return hwnd


class Win32WindowTcpStreamer:
    """
    Захватывает клиентскую область окна osu-bot-render через Win32 PrintWindow (PW_CLIENTONLY | PW_RENDERFULLCONTENT)
    даже когда окно находится позади браузера / других окон, и отдаёт raw BGRA 60 FPS по локальному TCP в FFmpeg.
    """

    def __init__(
        self,
        pid: int,
        window_title: str = "osu-bot-render",
        fps: int = 60,
        sync_clock=None,
    ) -> None:
        self.pid = pid
        self.window_title = window_title
        self.fps = fps
        self.sync_clock = sync_clock
        self.hwnd: int = 0
        self.width: int = 1280
        self.height: int = 720
        self.port: int = 0
        self.frames_sent: int = 0
        self.error: str | None = None

        self._server_sock: socket.socket | None = None
        self._client_sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def ffmpeg_input_url(self) -> str:
        return f"tcp://127.0.0.1:{self.port}"

    def start(self) -> tuple[int, int]:
        hwnd = find_window_for_pid(self.pid, self.window_title) or find_window_for_pid(self.pid, None)
        if not hwnd:
            raise RuntimeError(f"Не найдено окно рендера '{self.window_title}' (PID {self.pid}).")

        self.hwnd = hwnd
        send_window_to_back(hwnd)

        rect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        w = max(2, (rect.right - rect.left) & ~1)
        h = max(2, (rect.bottom - rect.top) & ~1)
        self.width = w
        self.height = h

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(0.5)
        self._server_sock = srv
        self.port = int(srv.getsockname()[1])

        self._thread = threading.Thread(target=self._run_loop, name="win32-window-capture", daemon=True)
        self._thread.start()
        return self.width, self.height

    def _run_loop(self) -> None:
        assert self._server_sock is not None
        conn: socket.socket | None = None

        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_sock.accept()
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * 1024 * 1024)
                except OSError:
                    pass
                self._client_sock = conn
                break
            except socket.timeout:
                continue
            except OSError as exc:
                self.error = str(exc)
                return

        if conn is None:
            return

        t0 = self.sync_clock.get_or_set_t0() if self.sync_clock is not None else time.perf_counter()

        w, h = self.width, self.height
        hdc_win = user32.GetDC(self.hwnd)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)

        bmi = BITMAPINFOHEADER(
            biSize=ctypes.sizeof(BITMAPINFOHEADER),
            biWidth=w,
            biHeight=-h,  # top-down BGRA
            biPlanes=1,
            biBitCount=32,
            biCompression=BI_RGB,
        )
        frame_buf = (ctypes.c_ubyte * (w * h * 4))()
        frame_mv = memoryview(frame_buf)
        last_zorder_check = 0.0
        has_valid_frame = False

        try:
            while not self._stop_event.is_set():
                if not user32.IsWindow(self.hwnd):
                    break

                now = time.perf_counter()
                if now - last_zorder_check >= 1.0:
                    # Не позволяем окну случайно всплывать поверх рабочих окон пользователя
                    if user32.GetForegroundWindow() == self.hwnd:
                        send_window_to_back(self.hwnd)
                    last_zorder_check = now

                if user32.PrintWindow(self.hwnd, hdc_mem, PW_FLAGS):
                    gdi32.GetDIBits(
                        hdc_mem,
                        hbmp,
                        0,
                        h,
                        frame_buf,
                        ctypes.byref(bmi),
                        DIB_RGB_COLORS,
                    )
                    has_valid_frame = True

                if has_valid_frame:
                    # Строгая привязка к общему wall-clock t0:
                    # при любом проседании PrintWindow дублируем кадр вместо сдвига таймлайна,
                    # чтобы видео и звук не расходились даже на 1 кадр.
                    target_frame_idx = int((time.perf_counter() - t0) * self.fps)
                    sent_this_tick = 0
                    while self.frames_sent <= target_frame_idx and sent_this_tick < 15:
                        conn.sendall(frame_mv)
                        self.frames_sent += 1
                        sent_this_tick += 1

                next_frame_t = t0 + (self.frames_sent / self.fps)
                sleep_s = next_frame_t - time.perf_counter()
                if sleep_s > 0.001:
                    time.sleep(sleep_s)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            try:
                gdi32.SelectObject(hdc_mem, old_obj)
                gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(hdc_mem)
                user32.ReleaseDC(self.hwnd, hdc_win)
            except Exception:
                pass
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
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None

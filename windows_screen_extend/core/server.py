#!/usr/bin/env python3
"""
USB Second Screen Server for Windows
====================================

Connects to the Android receiver app over USB via adb reverse.
Captures an existing or virtual monitor using FFmpeg (hardware NVENC/QSV/AMF or CPU libx264)
and streams low-latency H.264 access units to the phone. Touch events from the phone
are translated into Windows cursor and click actions.

Compatible with the standard USB Second Screen Android app.
"""

import argparse
import ctypes
from ctypes import wintypes
wt = wintypes
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

# Wire protocol constants (matching Android app)
MSG = struct.Struct(">BBBBHH")
MSG_HELLO, MSG_TOUCH = 0, 1
TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP = 0, 1, 2
APP_ACTIVITY = "com.example.secondscreen/.MainActivity"

# Mouse event flags for ctypes.windll.user32.mouse_event
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000

NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0x08000000

user32 = ctypes.windll.user32


def enable_dpi_awareness():
    """Make this process DPI aware so monitor rects are physical pixels.

    Without this the process sees DPI-virtualised screen geometry (e.g.
    1097x617 instead of 1920x1080 at 175% scaling) which breaks monitor
    selection, capture size and touch mapping.
    """
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def set_high_priority():
    """Raise the capture process priority so it is not starved by the encoder."""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00000080)  # HIGH_PRIORITY_CLASS
    except Exception:
        pass


def log(*args):
    t = time.strftime("%H:%M:%S")
    print(f"[{t}] [second-screen-win]", *args, flush=True)


# --------------------------------------------------------------------------
# Monitor enumeration via Windows API
# --------------------------------------------------------------------------
class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


def get_monitors():
    monitors = []

    def callback(hMonitor, hdcMonitor, lprcMonitor, dwData):
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(MONITORINFOEX)
        if user32.GetMonitorInfoW(hMonitor, ctypes.byref(info)):
            r = info.rcMonitor
            monitors.append({
                "device": info.szDevice,
                "left": r.left,
                "top": r.top,
                "right": r.right,
                "bottom": r.bottom,
                "width": r.right - r.left,
                "height": r.bottom - r.top,
                "is_primary": bool(info.dwFlags & 1),
            })
        return True

    MonitorEnumProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM
    )
    user32.EnumDisplayMonitors(None, None, MonitorEnumProc(callback), 0)
    return monitors


# --------------------------------------------------------------------------
# Fast GDI screen capture (one BitBlt into a 32-bpp DIB, ~4 ms per 1080p frame)
# --------------------------------------------------------------------------
class _BITMAPINFOHEADER(ctypes.Structure):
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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


class GdiGrabber:
    """Grabs a screen rectangle with a single BitBlt into a top-down 32-bpp DIB.

    The pixel layout is B,G,R,X which is exactly FFmpeg's rawvideo format ``bgr0``;
    frames are piped straight into FFmpeg's stdin.  FFmpeg's own gdigrab input on
    Windows has a lot of per-frame overhead (cursor icon handling, GDI object
    churn, very conservative frame pacing); this raw path measured ~3x faster on
    a 1080p desktop and is what makes 60 fps streaming possible on CPU-only
    encoding machines.
    """

    SRCCOPY = 0x00CC0020
    DIB_RGB_COLORS = 0
    CURSOR_SHOWING = 0x00000001
    DI_NORMAL = 0x0003

    def __init__(self, left, top, width, height, draw_cursor=True):
        self.left, self.top = int(left), int(top)
        self.width, self.height = int(width), int(height)
        self.draw_cursor = bool(draw_cursor)
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        enable_dpi_awareness()  # screen coordinates must be physical pixels
        g = self.gdi32
        g.CreateDIBSection.restype = ctypes.c_void_p
        g.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD]
        g.SelectObject.restype = ctypes.c_void_p
        g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        g.BitBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
        g.CreateCompatibleDC.restype = ctypes.c_void_p
        g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        g.DeleteObject.argtypes = [ctypes.c_void_p]
        g.DeleteDC.argtypes = [ctypes.c_void_p]
        self.user32.GetDC.restype = ctypes.c_void_p
        self.user32.GetDC.argtypes = [ctypes.c_void_p]
        self.user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.user32.DrawIconEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                           ctypes.c_int, ctypes.c_int, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        self.user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]

        self.hdc_screen = self.user32.GetDC(None)
        if not self.hdc_screen:
            raise OSError("GetDC failed")
        self.hdc_mem = g.CreateCompatibleDC(self.hdc_screen)
        bmi = _BITMAPINFO()
        bh = bmi.bmiHeader
        bh.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bh.biWidth = self.width
        bh.biHeight = -self.height      # negative => top-down rows
        bh.biPlanes = 1
        bh.biBitCount = 32
        bh.biCompression = 0            # BI_RGB
        self.bits = ctypes.c_void_p()
        self.hbmp = g.CreateDIBSection(self.hdc_screen, ctypes.byref(bmi), self.DIB_RGB_COLORS,
                                       ctypes.byref(self.bits), None, 0)
        if not self.hbmp:
            raise OSError("CreateDIBSection failed")
        g.SelectObject(self.hdc_mem, self.hbmp)
        self.nbytes = self.width * self.height * 4

    def _draw_cursor(self):
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        if not self.user32.GetCursorInfo(ctypes.byref(ci)):
            return
        if not (ci.flags & self.CURSOR_SHOWING) or not ci.hCursor:
            return
        x = ci.ptScreenPos.x - self.left
        y = ci.ptScreenPos.y - self.top
        if -64 <= x < self.width and -64 <= y < self.height:
            self.user32.DrawIconEx(self.hdc_mem, x, y, ci.hCursor, 0, 0, 0, None, self.DI_NORMAL)

    def grab(self):
        self.gdi32.BitBlt(self.hdc_mem, 0, 0, self.width, self.height,
                          self.hdc_screen, self.left, self.top, self.SRCCOPY)
        if self.draw_cursor:
            self._draw_cursor()
        return ctypes.string_at(self.bits, self.nbytes)

    def close(self):
        try:
            self.gdi32.DeleteObject(self.hbmp)
            self.gdi32.DeleteDC(self.hdc_mem)
            self.user32.ReleaseDC(None, self.hdc_screen)
        except Exception:
            pass


def gdi_capture_loop(grabber, pipe, fps, stop_event):
    """Feeds raw ``bgr0`` frames into FFmpeg's stdin, paced to the target fps.

    Frames identical to the previous one are not piped into FFmpeg at all: the
    phone keeps showing the last decoded frame, so skipping them costs nothing
    visually and keeps the machine idle (no convert/encode work) while the
    desktop is static.
    """
    period = 1.0 / max(1, fps)
    next_t = time.perf_counter()
    stats_t = time.perf_counter()
    n_frames = 0
    n_dup = 0
    t_grab = 0.0
    t_write = 0.0
    prev = None
    try:
        while not stop_event.is_set():
            tg0 = time.perf_counter()
            frame = grabber.grab()
            tg1 = time.perf_counter()
            t_grab += tg1 - tg0
            if prev is not None and frame == prev:
                n_dup += 1
            else:
                prev = frame
                view = memoryview(frame)
                while view:
                    n = pipe.write(view)
                    if not n:
                        raise BrokenPipeError("ffmpeg stdin closed")
                    view = view[n:]
                t_write += time.perf_counter() - tg1
            n_frames += 1
            now = time.perf_counter()
            if now - stats_t >= 5.0:
                dt = now - stats_t
                uniq = n_frames - n_dup
                log(f"Capture: {n_frames / dt:.1f} fps polled, {uniq / dt:.1f} fps sent "
                    f"({n_dup} unchanged skipped; grab {t_grab / n_frames * 1000:.1f} ms, "
                    f"pipe-write {(t_write / uniq * 1000) if uniq else 0:.1f} ms per sent frame)")
                stats_t, n_frames, n_dup, t_grab, t_write = now, 0, 0, 0.0, 0.0
            next_t += period
            delay = next_t - time.perf_counter()
            if delay > 0.0005:
                time.sleep(delay)
            elif delay < -period:
                next_t = time.perf_counter()  # fell behind: resync instead of bursting
    except Exception:
        pass
    finally:
        stop_event.set()
        try:
            pipe.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# DXGI Desktop Duplication capture (GPU-side copy, no GDI screen round-trip)
# --------------------------------------------------------------------------
def _hresult(v):
    return v - 0x100000000 if v >= 0x80000000 else v


_DXGI_ERROR_WAIT_TIMEOUT = _hresult(0x887A0027)
_DXGI_ERROR_ACCESS_LOST = _hresult(0x887A0026)


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, s):
        import uuid
        return cls.from_buffer_copy(uuid.UUID(s).bytes_le)


_GUID_FACTORY1 = _GUID.of("770aae78-f26f-4dba-a829-253c83d1b387")
_GUID_OUTPUT1 = _GUID.of("00cddea8-939b-4b83-a340-a685226666cc")
_GUID_TEX2D = _GUID.of("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class _DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("DesktopCoordinates", RECT),
                ("AttachedToDesktop", wt.BOOL), ("Rotation", ctypes.c_uint), ("Monitor", wt.HMONITOR)]


class _DXGI_MODE_DESC(ctypes.Structure):
    _fields_ = [("Width", ctypes.c_uint), ("Height", ctypes.c_uint),
                ("RefreshNum", ctypes.c_uint), ("RefreshDen", ctypes.c_uint),
                ("Format", ctypes.c_uint), ("ScanlineOrdering", ctypes.c_uint), ("Scaling", ctypes.c_uint)]


class _DXGI_OUTDUPL_DESC(ctypes.Structure):
    _fields_ = [("ModeDesc", _DXGI_MODE_DESC), ("Rotation", ctypes.c_uint),
                ("DesktopImageInSystemMemory", wt.BOOL)]


class _DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [("LastPresentTime", ctypes.c_int64), ("LastMouseUpdateTime", ctypes.c_int64),
                ("AccumulatedFrames", ctypes.c_uint), ("RectsCoalesced", wt.BOOL),
                ("ProtectedContentMaskedOut", wt.BOOL), ("PointerPosition", ctypes.c_int * 3),
                ("TotalMetadataBufferSize", ctypes.c_uint), ("PointerShapeBufferSize", ctypes.c_uint)]


class _D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [("Width", ctypes.c_uint), ("Height", ctypes.c_uint), ("MipLevels", ctypes.c_uint),
                ("ArraySize", ctypes.c_uint), ("Format", ctypes.c_uint), ("SampleDesc", ctypes.c_uint * 2),
                ("Usage", ctypes.c_uint), ("BindFlags", ctypes.c_uint), ("CPUAccessFlags", ctypes.c_uint),
                ("MiscFlags", ctypes.c_uint)]


class _D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", ctypes.c_uint), ("DepthPitch", ctypes.c_uint)]


class DxgiGrabber:
    """Screen capture through the DXGI Desktop Duplication API.

    AcquireNextFrame only returns when the desktop of that output actually
    changed (at most once per refresh), the image is copied GPU->staging texture
    and read with one memcpy.  An idle screen therefore costs nothing, and a
    changing 1080p desktop is read in ~6 ms (vs 30-50 ms for GDI BitBlt when
    the machine is busy).  The cursor is overlaid with DrawIconEx on a DIB copy.
    """

    def __init__(self, device_name, left, top, width, height, draw_cursor=True):
        self.device_name = device_name
        self.left, self.top = int(left), int(top)
        self.width, self.height = int(width), int(height)
        self.draw_cursor = bool(draw_cursor)
        self._objs = []
        self.last_copy_ms = 0.0
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        dxgi = ctypes.WinDLL("dxgi")
        d3d11 = ctypes.WinDLL("d3d11")
        dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long
        d3d11.D3D11CreateDevice.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
                                            ctypes.POINTER(ctypes.c_uint), ctypes.c_uint, ctypes.c_uint,
                                            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint),
                                            ctypes.POINTER(ctypes.c_void_p)]
        d3d11.D3D11CreateDevice.restype = ctypes.c_long
        self._dxgi_mod, self._d3d11_mod = dxgi, d3d11

        factory = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(_GUID_FACTORY1), ctypes.byref(factory)) != 0:
            raise OSError("CreateDXGIFactory1 failed")
        self._objs.append(factory)
        adapter = output = None
        i = 0
        while True:
            ad = ctypes.c_void_p()
            if self._vc(factory, 12, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                        i, ctypes.byref(ad)) != 0:
                break
            self._objs.append(ad)
            j = 0
            while True:
                op = ctypes.c_void_p()
                if self._vc(ad, 7, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                            j, ctypes.byref(op)) != 0:
                    break
                self._objs.append(op)
                desc = _DXGI_OUTPUT_DESC()
                if self._vc(op, 7, ctypes.c_long, [ctypes.POINTER(_DXGI_OUTPUT_DESC)], ctypes.byref(desc)) == 0:
                    if desc.DeviceName == device_name and desc.AttachedToDesktop:
                        adapter, output = ad, op
                j += 1
            i += 1
        if adapter is None:
            raise OSError(f"DXGI output {device_name} not found")

        lvls = (ctypes.c_uint * 3)(0xb000, 0xa100, 0xa000)
        dev = ctypes.c_void_p(); ctx = ctypes.c_void_p(); fl = ctypes.c_uint()
        hr = self._d3d11_mod.D3D11CreateDevice(adapter, 0, None, 0, lvls, 3, 7,
                                               ctypes.byref(dev), ctypes.byref(fl), ctypes.byref(ctx))
        if hr != 0:
            raise OSError(f"D3D11CreateDevice failed: 0x{hr & 0xffffffff:08X}")
        self.dev, self.ctx = dev, ctx
        self._objs += [dev, ctx]
        out1 = ctypes.c_void_p()
        hr = self._vc(output, 0, ctypes.c_long, [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                      ctypes.byref(_GUID_OUTPUT1), ctypes.byref(out1))
        if hr != 0:
            raise OSError(f"IDXGIOutput1 QI failed: 0x{hr & 0xffffffff:08X}")
        self._objs.append(out1)
        dup = ctypes.c_void_p()
        # IDXGIOutput1 vtable slot 22 = DuplicateOutput (19..21 are GetDisplayModeList1,
        # FindClosestMatchingMode1, GetDisplaySurfaceData1)
        hr = self._vc(out1, 22, ctypes.c_long, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                      dev, ctypes.byref(dup))
        if hr != 0:
            raise OSError(f"DuplicateOutput failed: 0x{hr & 0xffffffff:08X}")
        self.dup = dup
        self._objs.append(dup)
        dd = _DXGI_OUTDUPL_DESC()
        self._vc(dup, 7, None, [ctypes.POINTER(_DXGI_OUTDUPL_DESC)], ctypes.byref(dd))
        if dd.Rotation != 1:  # 1 = DXGI_MODE_ROTATION_IDENTITY
            raise OSError(f"unsupported output rotation ({dd.Rotation})")
        w, h = dd.ModeDesc.Width, dd.ModeDesc.Height
        if (w, h) != (self.width, self.height):
            raise OSError(f"duplication mode {w}x{h} != monitor size {self.width}x{self.height}")
        if dd.ModeDesc.Format != 87:  # DXGI_FORMAT_B8G8R8A8_UNORM -> bgr0 in memory
            raise OSError(f"unexpected duplication format {dd.ModeDesc.Format}")
        sd = _D3D11_TEXTURE2D_DESC()
        sd.Width = w; sd.Height = h; sd.MipLevels = 1; sd.ArraySize = 1
        sd.Format = 87; sd.SampleDesc = (1, 0); sd.Usage = 3; sd.CPUAccessFlags = 0x20000
        staging = ctypes.c_void_p()
        hr = self._vc(dev, 5, ctypes.c_long,
                      [ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                      ctypes.byref(sd), None, ctypes.byref(staging))
        if hr != 0:
            raise OSError(f"CreateTexture2D(staging) failed: 0x{hr & 0xffffffff:08X}")
        self.staging = staging
        self._objs.append(staging)
        self.nbytes = w * h * 4
        self._ms = _D3D11_MAPPED_SUBRESOURCE()
        self._fi = _DXGI_OUTDUPL_FRAME_INFO()
        self._init_dib()
        self._closed = False

    # -- COM vtable call helper -------------------------------------------
    @staticmethod
    def _vc(obj, idx, restype, argtypes, *args):
        vt = ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))
        tbl = ctypes.cast(vt[0], ctypes.POINTER(ctypes.c_void_p))
        fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(tbl[idx])
        return fn(obj, *args)

    def _init_dib(self):
        """A 32-bpp top-down DIB over the monitor area (cursor overlay / bootstrap)."""
        g = self.gdi32
        g.CreateCompatibleDC.restype = ctypes.c_void_p; g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        g.CreateDIBSection.restype = ctypes.c_void_p
        g.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wt.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wt.DWORD]
        g.SelectObject.restype = ctypes.c_void_p; g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        g.BitBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wt.DWORD]
        g.DeleteObject.argtypes = [ctypes.c_void_p]; g.DeleteDC.argtypes = [ctypes.c_void_p]
        self.user32.GetDC.restype = ctypes.c_void_p; self.user32.GetDC.argtypes = [ctypes.c_void_p]
        self.user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.user32.DrawIconEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                           ctypes.c_int, ctypes.c_int, wt.UINT, ctypes.c_void_p, wt.UINT]
        self.user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
        self.hdc_screen = self.user32.GetDC(None)
        self.hdc_mem = g.CreateCompatibleDC(self.hdc_screen)
        bmi = _BITMAPINFO()
        bh = bmi.bmiHeader
        bh.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bh.biWidth = self.width
        bh.biHeight = -self.height
        bh.biPlanes = 1
        bh.biBitCount = 32
        bh.biCompression = 0
        bits = ctypes.c_void_p()
        self.hbmp = g.CreateDIBSection(self.hdc_screen, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not self.hbmp:
            raise OSError("CreateDIBSection failed")
        g.SelectObject(self.hdc_mem, self.hbmp)
        self.dib_bits = bits.value

    def _cursor_pos(self):
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(_CURSORINFO)
        if not self.user32.GetCursorInfo(ctypes.byref(ci)):
            return None
        if not (ci.flags & self.CURSOR_SHOWING) or not ci.hCursor:
            return None
        x = ci.ptScreenPos.x - self.left
        y = ci.ptScreenPos.y - self.top
        if -64 <= x < self.width and -64 <= y < self.height:
            return x, y, ci.hCursor
        return None

    CURSOR_SHOWING = 0x00000001
    DI_NORMAL = 0x0003

    def _grab_gdi_into_dib(self):
        """One-shot GDI BitBlt of the monitor area (used for the first frame)."""
        self.gdi32.BitBlt(self.hdc_mem, 0, 0, self.width, self.height,
                          self.hdc_screen, self.left, self.top, 0x00CC0020)
        if self.draw_cursor:
            cur = self._cursor_pos()
            if cur:
                self.user32.DrawIconEx(self.hdc_mem, cur[0], cur[1], cur[2], 0, 0, 0, None, self.DI_NORMAL)
        return ctypes.string_at(self.dib_bits, self.nbytes)

    def _copy_to_dib(self, src, pitch):
        if pitch == self.width * 4:
            ctypes.memmove(self.dib_bits, src, self.nbytes)
        else:
            for row in range(self.height):
                ctypes.memmove(self.dib_bits + row * self.width * 4, src + row * pitch, self.width * 4)

    def poll(self, timeout_ms=200):
        """Wait up to timeout_ms for a changed desktop frame; returns bgr0 bytes or None."""
        res = ctypes.c_void_p()
        hr = self._vc(self.dup, 8, ctypes.c_long,
                      [ctypes.c_uint, ctypes.POINTER(_DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(ctypes.c_void_p)],
                      timeout_ms, ctypes.byref(self._fi), ctypes.byref(res))
        if hr == _DXGI_ERROR_WAIT_TIMEOUT:
            return None
        if hr != 0:
            raise OSError(f"AcquireNextFrame failed: 0x{hr & 0xffffffff:08X}")
        t0 = time.perf_counter()
        tex = ctypes.c_void_p()
        hr2 = self._vc(res, 0, ctypes.c_long, [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                       ctypes.byref(_GUID_TEX2D), ctypes.byref(tex))
        if hr2 != 0:
            self._vc(self.dup, 14, ctypes.c_long, [])
            self._vc(res, 2, ctypes.c_uint32, [])
            raise OSError(f"ID3D11Texture2D QI failed: 0x{hr2 & 0xffffffff:08X}")
        self._vc(self.ctx, 47, None, [ctypes.c_void_p, ctypes.c_void_p], self.staging, tex)
        self._vc(self.dup, 14, ctypes.c_long, [])      # ReleaseFrame as early as possible
        self._vc(tex, 2, ctypes.c_uint32, [])
        self._vc(res, 2, ctypes.c_uint32, [])

        ms = self._ms
        hr = self._vc(self.ctx, 14, ctypes.c_long,
                      [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                       ctypes.POINTER(_D3D11_MAPPED_SUBRESOURCE)],
                      self.staging, 0, 1, 0, ctypes.byref(ms))
        if hr != 0:
            raise OSError(f"Map failed: 0x{hr & 0xffffffff:08X}")
        try:
            cur = self._cursor_pos() if self.draw_cursor else None
            if cur:
                self._copy_to_dib(ms.pData, ms.RowPitch)
                self._vc(self.ctx, 15, None, [ctypes.c_void_p, ctypes.c_uint], self.staging, 0)
                self.user32.DrawIconEx(self.hdc_mem, cur[0], cur[1], cur[2], 0, 0, 0, None, self.DI_NORMAL)
                return ctypes.string_at(self.dib_bits, self.nbytes)
            if ms.RowPitch == self.width * 4:
                return ctypes.string_at(ms.pData, self.nbytes)
            buf = ctypes.create_string_buffer(self.nbytes)
            for row in range(self.height):
                ctypes.memmove(ctypes.addressof(buf) + row * self.width * 4,
                               ms.pData + row * ms.RowPitch, self.width * 4)
            return buf.raw
        finally:
            self._vc(self.ctx, 15, None, [ctypes.c_void_p, ctypes.c_uint], self.staging, 0)
            self.last_copy_ms = (time.perf_counter() - t0) * 1000

    def close(self):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        try:
            if getattr(self, "hbmp", None):
                self.gdi32.DeleteObject(self.hbmp)
            if getattr(self, "hdc_mem", None):
                self.gdi32.DeleteDC(self.hdc_mem)
            if getattr(self, "hdc_screen", None):
                self.user32.ReleaseDC(None, self.hdc_screen)
        except Exception:
            pass
        for o in reversed(self._objs):
            try:
                self._vc(o, 2, ctypes.c_uint32, [])
            except Exception:
                pass
        self._objs = []


def dxgi_capture_loop(grabber, pipe, fps, stop_event):
    """Event-driven capture loop for the DXGI duplication backend.

    The first frame is taken with one GDI BitBlt so the phone gets a picture
    immediately; after that only changed frames are read and piped.
    """
    stats_t = time.perf_counter()
    n_sent = 0
    n_dup = 0
    t_copy = 0.0
    t_write = 0.0

    def _send(frame):
        nonlocal t_write
        tw0 = time.perf_counter()
        view = memoryview(frame)
        while view:
            n = pipe.write(view)
            if not n:
                raise BrokenPipeError("ffmpeg stdin closed")
            view = view[n:]
        t_write += time.perf_counter() - tw0

    try:
        prev = grabber._grab_gdi_into_dib()
        _send(prev)
        n_sent += 1
        stats_t = time.perf_counter()
        while not stop_event.is_set():
            frame = grabber.poll(200)
            now = time.perf_counter()
            if frame is None:
                if now - stats_t >= 5.0:
                    log(f"Capture: desktop idle ({n_sent} frames sent in {now - stats_t:.1f}s)")
                    stats_t, n_sent, n_dup, t_copy, t_write = now, 0, 0, 0.0, 0.0
                continue
            t_copy += grabber.last_copy_ms
            if frame == prev:
                n_dup += 1
            else:
                prev = frame
                _send(frame)
                n_sent += 1
            if now - stats_t >= 5.0:
                dt = now - stats_t
                log(f"Capture: {n_sent / dt:.1f} fps sent (DXGI: copy+read {t_copy / max(1, n_sent + n_dup):.1f} ms, "
                    f"pipe-write {t_write / n_sent if n_sent else 0:.1f} ms per frame; {n_dup} unchanged skipped)")
                stats_t, n_sent, n_dup, t_copy, t_write = now, 0, 0, 0.0, 0.0
    except Exception as e:
        log(f"DXGI capture stopped: {e}")
    finally:
        stop_event.set()
        try:
            pipe.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# H.264 Annex-B parser into discrete access units
# --------------------------------------------------------------------------
class AUParser:
    """Splits raw H.264 byte stream into single video access units."""

    START = b"\x00\x00\x01"

    def __init__(self):
        self.buf = bytearray()
        self.cur = []
        self.has_vcl = False

    @property
    def pending(self):
        return bool(self.buf) or self.has_vcl

    def _add(self, nal, out):
        if not nal:
            return
        t = nal[0] & 0x1F
        vcl = t in (1, 5)
        first_slice = vcl and len(nal) > 1 and bool(nal[1] & 0x80)
        if self.has_vcl and (t in (6, 7, 8, 9) or first_slice):
            out.append(self._emit())
        self.cur.append(nal)
        if vcl:
            self.has_vcl = True

    def _emit(self):
        au = b"".join(b"\x00\x00\x00\x01" + n for n in self.cur)
        self.cur = []
        self.has_vcl = False
        return au

    def _starts(self):
        pos, i = [], 0
        while True:
            i = self.buf.find(self.START, i)
            if i < 0:
                return pos
            pos.append(i)
            i += 3

    def feed(self, data, out):
        self.buf += data
        starts = self._starts()
        for a, b in zip(starts, starts[1:]):
            self._add(bytes(self.buf[a + 3:b]).rstrip(b"\x00"), out)
        if starts:
            del self.buf[:starts[-1]]
        elif len(self.buf) > 3:
            del self.buf[:-3]

    def flush(self, out):
        if self.buf.startswith(self.START):
            self._add(bytes(self.buf[3:]).rstrip(b"\x00"), out)
        self.buf.clear()
        if self.has_vcl:
            out.append(self._emit())


# --------------------------------------------------------------------------
# Touch injection via Windows ctypes
# --------------------------------------------------------------------------
class WindowsTouchInjector:
    def __init__(self, monitor_rect):
        self.rect = monitor_rect
        self.is_down = False
        self.lock = threading.Lock()

    def handle(self, action, x_norm, y_norm):
        with self.lock:
            # Map 0..65535 normalized coordinates to monitor pixel bounds
            left, top = self.rect["left"], self.rect["top"]
            w, h = self.rect["width"], self.rect["height"]

            px = int(left + (x_norm / 65535.0) * w)
            py = int(top + (y_norm / 65535.0) * h)
            # Clamp to monitor bounds
            px = max(left, min(px, left + w - 1))
            py = max(top, min(py, top + h - 1))

            user32.SetCursorPos(px, py)

            if action == TOUCH_DOWN:
                if not self.is_down:
                    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    self.is_down = True
            elif action == TOUCH_UP:
                if self.is_down:
                    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                    self.is_down = False
            elif action == TOUCH_MOVE:
                pass  # Cursor already moved via SetCursorPos

    def release_all(self):
        with self.lock:
            if self.is_down:
                user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                self.is_down = False


# --------------------------------------------------------------------------
# Tool helpers: ADB and FFmpeg discovery
# --------------------------------------------------------------------------
def find_adb():
    adb = shutil.which("adb")
    if adb:
        return adb
    base = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base, "adb.exe"),
        os.path.join(base, "..", "bin", "adb.exe"),
        os.path.join(base, "..", "bin", "platform-tools", "adb.exe"),
        r"C:\Platform-tool\platform-tools\adb.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
        r"C:\Program Files\Android\platform-tools\adb.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return "adb"


def find_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    base = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base, "ffmpeg.exe"),
        os.path.join(base, "bin", "ffmpeg.exe"),
        os.path.join(base, "..", "bin", "ffmpeg.exe"),
        os.path.join(base, "..", "ffmpeg.exe"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\ffmpeg\bin\ffmpeg.exe"),
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _encoder_works(ffmpeg_path, enc):
    """Real test: encode two tiny frames; returns True only if the encoder actually initializes."""
    try:
        r = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=256x144:r=5:d=0.4",
             "-frames:v", "2", "-c:v", enc, "-f", "null", "-"],
            capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def detect_best_encoder(ffmpeg_path):
    """Probes FFmpeg for GPU hardware encoders (NVENC, QSV, AMF) or defaults to libx264.

    ffmpeg may *list* an encoder that the installed GPU/driver cannot actually use
    (e.g. h264_nvenc on a GeForce GT 1030 without NVENC). Each candidate is
    therefore verified with a 2-frame test encode before being selected.
    """
    try:
        r = subprocess.run([ffmpeg_path, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
        out = r.stdout or ""
        for enc in ("h264_nvenc", "h264_qsv", "h264_amf"):
            if enc in out and _encoder_works(ffmpeg_path, enc):
                return enc
    except Exception:
        pass
    return "libx264"


def ensure_tools():
    """Finds FFmpeg and ADB, automatically invoking download_tools.py if missing."""
    ffmpeg = find_ffmpeg()
    adb = find_adb()
    has_adb = (shutil.which(adb) is not None) or os.path.exists(adb)

    if not ffmpeg or not has_adb:
        base = os.path.dirname(os.path.abspath(__file__))
        dl_script = os.path.normpath(os.path.join(base, "..", "bin", "download_tools.py"))
        if os.path.exists(dl_script):
            print("\n[INFO] Missing required tools (FFmpeg or ADB).")
            print("[INFO] Launching automatic tool downloader (bin/download_tools.py)...")
            try:
                subprocess.run([sys.executable, dl_script])
                ffmpeg = find_ffmpeg()
                adb = find_adb()
            except Exception as e:
                print(f"[WARN] Automatic tool download failed: {e}")

    return ffmpeg, adb


# --------------------------------------------------------------------------
# Background ADB keeper
# --------------------------------------------------------------------------
def adb_keeper(adb_path, port, launch_app, stop_event):
    spec = f"tcp:{port}"
    last_state = None
    while not stop_event.is_set():
        up = False
        try:
            r = subprocess.run([adb_path, "reverse", "--list"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
            up = r.returncode == 0 and f"{spec} {spec}" in r.stdout
            if not up:
                r = subprocess.run([adb_path, "reverse", spec, spec], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
                up = r.returncode == 0
                if up and launch_app:
                    subprocess.run([adb_path, "shell", "am", "start", "-n", APP_ACTIVITY],
                                   capture_output=True, timeout=5, creationflags=NO_WINDOW)
        except Exception:
            pass

        if up != last_state:
            log("USB link UP! Phone ready to stream." if up else "Waiting for phone via USB (USB debugging on?)...")
            last_state = up
        stop_event.wait(2.0)


# --------------------------------------------------------------------------
# Client Reader & Session Handling
# --------------------------------------------------------------------------
def recv_exact(sock, n):
    data = bytearray()
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise EOFError("socket closed")
        data += chunk
    return bytes(data)


def client_reader(conn, touch, stop_event):
    try:
        while not stop_event.is_set():
            data = recv_exact(conn, MSG.size)
            mtype, action, slot, _, x, y = MSG.unpack(data)
            if mtype == MSG_TOUCH and touch:
                touch.handle(action, x, y)
    except Exception:
        pass
    finally:
        stop_event.set()
        if touch:
            touch.release_all()


def handle_client(conn, args, monitor, ffmpeg_path, encoder):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    except Exception:
        pass
    conn.settimeout(10.0)
    mtype, _, _, _, pw, ph = MSG.unpack(recv_exact(conn, MSG.size))
    conn.settimeout(None)

    if mtype != MSG_HELLO:
        log("Bad hello packet, dropping client.")
        return

    log(f"Phone connected! Reported resolution: {pw}x{ph}")
    target_w = monitor["width"]
    target_h = monitor["height"]
    log(f"Streaming monitor '{monitor['device']}' ({target_w}x{target_h}) @ {args.fps}fps")

    # Send stream resolution to phone
    conn.sendall(struct.pack(">HH", target_w, target_h))

    # Build FFmpeg command for low-latency desktop capture
    bitrate = f"{args.bitrate_mbps}M"
    buf_size = f"{max(1, args.bitrate_mbps // 4)}M"

    # Fast path: raw frame capture piped into FFmpeg as rawvideo (bgr0).
    # Preferred: DXGI Desktop Duplication (event-driven, ~6 ms/frame);
    # fallback: GDI BitBlt; only used with libx264 (hardware encoders keep gdigrab).
    grabber = None
    capture_kind = None
    if encoder == "libx264" and args.capture != "gdigrab" and os.name == "nt":
        if args.capture in ("auto", "dxgi"):
            try:
                grabber = DxgiGrabber(monitor["device"], monitor["left"], monitor["top"],
                                      target_w, target_h, draw_cursor=args.cursor)
                capture_kind = "dxgi"
            except Exception as e:
                log(f"DXGI duplication unavailable ({e}); trying GDI capture.")
        if grabber is None and args.capture in ("auto", "gdi"):
            try:
                grabber = GdiGrabber(monitor["left"], monitor["top"], target_w, target_h, draw_cursor=args.cursor)
                capture_kind = "gdi"
            except Exception as e:
                log(f"Fast GDI capture unavailable ({e}); falling back to gdigrab.")

    if grabber is not None:
        n_cpu = os.cpu_count() or 4
        filter_threads = args.filter_threads if args.filter_threads > 0 else n_cpu
        enc_threads = args.threads if args.threads > 0 else n_cpu
        cmd = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel", "warning" if args.verbose else "error",
            "-f", "rawvideo",
            "-pix_fmt", "bgr0",
            "-s", f"{target_w}x{target_h}",
            "-r", str(args.fps),
            "-i", "pipe:0",
            "-filter_threads", str(filter_threads),
            "-threads", str(enc_threads),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-bf", "0",
            "-b:v", bitrate,
            "-maxrate", bitrate,
            "-bufsize", buf_size,
            "-pix_fmt", "yuv420p",
            "-g", str(args.fps * 2),
            "-f", "h264",
            "pipe:1",
        ]
    else:
        cmd = [
            ffmpeg_path,
            "-y",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-fflags", "nobuffer",
            "-flags", "low_delay",
            "-f", "gdigrab",
            "-framerate", str(args.fps),
            "-offset_x", str(monitor["left"]),
            "-offset_y", str(monitor["top"]),
            "-video_size", f"{target_w}x{target_h}",
            "-draw_mouse", "1",
            "-i", "desktop",
            "-c:v", encoder,
        ]

        if encoder == "libx264":
            cmd += [
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-bf", "0",
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", buf_size,
                "-pix_fmt", "yuv420p",
                "-g", str(args.fps),
            ]
        elif encoder == "h264_nvenc":
            cmd += [
                "-preset", "p1",          # Lowest latency NVENC preset
                "-tune", "ull",           # Ultra low latency
                "-zerolatency", "1",      # Zero latency (no frame reordering)
                "-delay", "0",            # Immediate output
                "-bf", "0",               # No B-frames
                "-surfaces", "1",         # Minimum surface buffer
                "-no-scenecut", "1",      # Avoid lookahead buffer
                "-forced-idr", "1",       # Clean IDR frames
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", buf_size,
                "-pix_fmt", "yuv420p",
                "-g", str(args.fps),
            ]
        elif encoder == "h264_qsv":
            cmd += [
                "-preset", "veryfast",
                "-async_depth", "1",
                "-bf", "0",
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", buf_size,
                "-pix_fmt", "nv12",
                "-g", str(args.fps),
            ]
        elif encoder == "h264_amf":
            cmd += [
                "-usage", "ultralowlatency",
                "-quality", "speed",
                "-bf", "0",
                "-b:v", bitrate,
                "-maxrate", bitrate,
                "-bufsize", buf_size,
                "-pix_fmt", "yuv420p",
                "-g", str(args.fps),
            ]
        else:  # Generic fallback
            cmd += [
                "-b:v", bitrate,
                "-pix_fmt", "yuv420p",
                "-g", str(args.fps),
            ]

        cmd += ["-f", "h264", "pipe:1"]

    stop_event = threading.Event()
    touch = WindowsTouchInjector(monitor) if args.touch else None

    # Start reader thread for touch
    threading.Thread(target=client_reader, args=(conn, touch, stop_event), daemon=True).start()

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if grabber is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if not args.verbose else None,
        bufsize=0,
        creationflags=NO_WINDOW | (subprocess.BELOW_NORMAL_PRIORITY_CLASS if grabber is not None else 0)
    )
    if grabber is not None:
        if capture_kind == "dxgi":
            log(f"Capture: DXGI Desktop Duplication -> rawvideo bgr0 pipe ({args.fps} fps target)")
            threading.Thread(target=dxgi_capture_loop, args=(grabber, proc.stdin, args.fps, stop_event), daemon=True).start()
        else:
            log(f"Capture: fast GDI BitBlt -> rawvideo bgr0 pipe ({args.fps} fps target)")
            threading.Thread(target=gdi_capture_loop, args=(grabber, proc.stdin, args.fps, stop_event), daemon=True).start()
    else:
        log("Capture: ffmpeg gdigrab")

    parser = AUParser()
    sent_frames = 0
    raw_fd = proc.stdout.fileno()
    stats_t = time.time()
    stats_frames = 0
    dropped = 0
    try:
        while not stop_event.is_set():
            # Read directly from OS pipe descriptor without buffering delay
            chunk = os.read(raw_fd, 8192)
            if not chunk:
                break
            aus = []
            parser.feed(chunk, aus)
            for au in aus:
                conn.sendall(struct.pack(">I", len(au)) + au)
                sent_frames += 1
            now = time.time()
            if now - stats_t >= 5.0:
                fps_now = (sent_frames - stats_frames) / (now - stats_t)
                log(f"Streaming {fps_now:.1f} fps (frames sent: {sent_frames})")
                stats_t, stats_frames = now, sent_frames
    except (OSError, EOFError):
        log("Connection closed by phone.")
    finally:
        stop_event.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            proc.stdout.close()
        except Exception:
            pass
        if grabber is not None:
            grabber.close()
        if touch:
            touch.release_all()
        log(f"Session closed. Total frames sent: {sent_frames}")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    enable_dpi_awareness()
    set_high_priority()
    parser = argparse.ArgumentParser(description="USB Second Screen Server for Windows")
    parser.add_argument("--port", type=int, default=7878, help="Port to listen on (default: 7878)")
    parser.add_argument("--fps", type=int, default=60, help="Frame rate (default: 60)")
    parser.add_argument("--bitrate-mbps", type=int, default=20, help="Bitrate in Mbps (default: 20)")
    parser.add_argument("--monitor", type=int, default=0,
                        help="Monitor index to stream (0 = auto-select secondary if present, else primary)")
    parser.add_argument("--codec", default="auto", choices=["auto", "libx264", "h264_nvenc", "h264_qsv", "h264_amf"],
                        help="Video encoder (default: auto)")
    parser.add_argument("--touch", action="store_true", default=True, help="Enable touch injection into Windows (default: on)")
    parser.add_argument("--no-touch", dest="touch", action="store_false", help="Disable touch input injection")
    parser.add_argument("--no-adb", action="store_true", help="Do not manage adb reverse automatically")
    parser.add_argument("--no-launch", dest="launch_app", action="store_false",
                        help="Do not auto-open the app on the phone")
    parser.add_argument("--verbose", action="store_true", help="Show FFmpeg verbose output")
    parser.add_argument("--capture", default="auto", choices=["auto", "dxgi", "gdi", "gdigrab"],
                        help="Capture backend: auto = DXGI Desktop Duplication (fallback GDI BitBlt); "
                             "dxgi = DXGI only; gdi = GDI BitBlt only; gdigrab = FFmpeg gdigrab input (default: auto)")
    parser.add_argument("--threads", type=int, default=0,
                        help="Encoder threads for x264 with the GDI pipe backend (0 = CPU count)")
    parser.add_argument("--filter-threads", type=int, default=0,
                        help="FFmpeg filter threads for colour conversion (0 = CPU count)")
    parser.add_argument("--no-cursor", dest="cursor", action="store_false", default=True,
                        help="Do not draw the mouse cursor into captured frames")
    args = parser.parse_args()

    # Discover FFmpeg & ADB
    ffmpeg, adb_path = ensure_tools()
    if not ffmpeg:
        print("\n[ERROR] FFmpeg was not found on your system!")
        print("To fix this, run 'download_tools.bat' in the 'bin' folder, or install via:")
        print("    winget install Gyan.FFmpeg\n")
        sys.exit(1)

    encoder = detect_best_encoder(ffmpeg) if args.codec == "auto" else args.codec
    log(f"Using FFmpeg: {ffmpeg}")
    log(f"Selected H.264 encoder: {encoder}")

    # Enumerate monitors
    monitors = get_monitors()
    if not monitors:
        log("No monitors found via Windows API.")
        sys.exit(1)

    print("\nDetected Displays:")
    for idx, m in enumerate(monitors):
        prim = " [Primary]" if m["is_primary"] else ""
        print(f"  [{idx + 1}] {m['device']} - {m['width']}x{m['height']} at ({m['left']}, {m['top']}){prim}")

    # Select monitor
    if args.monitor > 0 and args.monitor <= len(monitors):
        selected_monitor = monitors[args.monitor - 1]
    else:
        # Auto-pick: pick first non-primary monitor (e.g. Virtual Display) if present, else primary
        secondary = [m for m in monitors if not m["is_primary"]]
        selected_monitor = secondary[0] if secondary else monitors[0]

    log(f"Active monitor for streaming: {selected_monitor['device']} ({selected_monitor['width']}x{selected_monitor['height']})")

    # Start ADB keeper
    stop_event = threading.Event()
    if not args.no_adb:
        log(f"Using ADB: {adb_path}")
        threading.Thread(target=adb_keeper, args=(adb_path, args.port, args.launch_app, stop_event), daemon=True).start()

    # Start TCP Server
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
    server.listen(1)
    log(f"Listening on 127.0.0.1:{args.port}. Plug in your phone and open the app!")

    try:
        while True:
            conn, addr = server.accept()
            # Refresh monitor layout dynamically on every connection
            monitors = get_monitors()
            if args.monitor > 0 and args.monitor <= len(monitors):
                active_monitor = monitors[args.monitor - 1]
            else:
                secondary = [m for m in monitors if not m["is_primary"]]
                active_monitor = secondary[0] if secondary else monitors[0]

            log(f"Streaming target: '{active_monitor['device']}' ({active_monitor['width']}x{active_monitor['height']}) [Primary: {active_monitor['is_primary']}]")
            try:
                handle_client(conn, args, active_monitor, ffmpeg, encoder)
            except Exception as e:
                log("Error handling client:", e)
            finally:
                conn.close()
    except KeyboardInterrupt:
        log("Server stopping...")
    finally:
        stop_event.set()
        server.close()


if __name__ == "__main__":
    main()

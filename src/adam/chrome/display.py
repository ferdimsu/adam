"""The display's own pointer, which the browser reports to pages besides Adam's.

Adam's pointer exists only in the events it sends through CDP, but Chrome also
tells pages where the X display's real pointer is (Chrome 158 on Linux): a page
under it gets mouseovers and mouseouts nobody planned. So the real pointer is
moved, before the browser starts, to the screen's bottom right corner, which is
on the desktop's panel, outside every window.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys


def park_pointer() -> bool:
    """Move the display's pointer to the screen's bottom right corner; whether it was.

    Only on Linux with an X display (`DISPLAY`) and its library: elsewhere
    there is no such pointer for the browser to report, or none to reach.
    """
    if sys.platform != "linux" or not os.environ.get("DISPLAY"):
        return False
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        x11 = ctypes.CDLL(name)
    except OSError:
        return False
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
    x11.XRootWindow.restype = ctypes.c_ulong
    x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XWarpPointer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.c_int,
    ]
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        return False
    try:
        screen = x11.XDefaultScreen(display)
        root = x11.XRootWindow(display, screen)
        width, height = x11.XDisplayWidth(display, screen), x11.XDisplayHeight(display, screen)
        # From anywhere (no source window), to a place on the root window.
        x11.XWarpPointer(display, 0, root, 0, 0, 0, 0, width - 1, height - 1)
        # Done before the browser starts, not whenever the request goes out.
        x11.XSync(display, 0)
    finally:
        x11.XCloseDisplay(display)
    return True

"""Read files from the 5.4.8 client's MPQs with StormLib (MIT), applying the client's patch chain.

The client opens each base archive (world.MPQ, expansion4.MPQ, ...) and applies every
wow-update-base-<build>.MPQ to it as a patch, in build order (locale archives get the
wow-update-<locale>-<build>.MPQ chain). StormLib does the same with SFileOpenPatchArchive.

Windows: StormLib is a DLL built with STORM_UNICODE (wide-char archive paths), e.g. by the launcher
repo's tools/build-stormlib.ps1. Linux: libstorm.so (char paths), built with
`cmake -DBUILD_SHARED_LIBS=ON -DSTORM_USE_BUNDLED_LIBRARIES=ON`; on the server it is
~/opt/stormlib/libstorm.so. Pass its path or set STORMLIB_DLL.
"""
from __future__ import annotations

import ctypes
import os
import re
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"
DWORD = ctypes.c_uint32                 # StormLib's DWORD is 32-bit on both (wintypes.DWORD is 64-bit on Linux)
MPQ_OPEN_READ_ONLY = 0x00000100
SFILE_OPEN_FROM_MPQ = 0
MAX_PATH = 260 if WINDOWS else 1024     # StormPort.h
PATH_T = ctypes.c_wchar_p if WINDOWS else ctypes.c_char_p


def _path(p: Path | str):
    return str(p) if WINDOWS else os.fsencode(str(p))

# Search order: newest content first. Files that exist in several base archives are taken from
# the first one that has them.
BASE_ARCHIVES = ["expansion4.MPQ", "expansion3.MPQ", "expansion2.MPQ", "expansion1.MPQ", "world.MPQ",
                 "texture.MPQ", "interface.MPQ", "misc.MPQ", "model.MPQ", "itemtexture.MPQ", "base-Win.MPQ"]
LOCALE_ARCHIVES = ["locale-{loc}.MPQ"]


class SFILE_FIND_DATA(ctypes.Structure):
    _fields_ = [("cFileName", ctypes.c_char * MAX_PATH),
                ("szPlainName", ctypes.c_char_p),
                ("dwHashIndex", DWORD),
                ("dwBlockIndex", DWORD),
                ("dwFileSize", DWORD),
                ("dwFileFlags", DWORD),
                ("dwCompSize", DWORD),
                ("dwFileTimeLo", DWORD),
                ("dwFileTimeHi", DWORD),
                ("lcLocale", DWORD)]


def _load(dll_path: str | None):
    if WINDOWS:
        default = Path(__file__).resolve().parents[2] / "MoP-5.4.8-Launcher/obj/stormlib/build/Release/StormLib.dll"
    else:
        default = Path.home() / "opt/stormlib/libstorm.so"
    for c in [dll_path, os.environ.get("STORMLIB_DLL"), str(default)]:
        if c and Path(c).is_file():
            lib = ctypes.WinDLL(c) if WINDOWS else ctypes.CDLL(c)
            break
    else:
        raise FileNotFoundError("StormLib not found: pass --stormlib or set STORMLIB_DLL")
    H = ctypes.c_void_p
    lib.SFileOpenArchive.argtypes = [PATH_T, DWORD, DWORD, ctypes.POINTER(H)]
    lib.SFileOpenArchive.restype = ctypes.c_bool
    lib.SFileOpenPatchArchive.argtypes = [H, PATH_T, ctypes.c_char_p, DWORD]
    lib.SFileOpenPatchArchive.restype = ctypes.c_bool
    lib.SFileCloseArchive.argtypes = [H]
    lib.SFileHasFile.argtypes = [H, ctypes.c_char_p]
    lib.SFileHasFile.restype = ctypes.c_bool
    lib.SFileOpenFileEx.argtypes = [H, ctypes.c_char_p, DWORD, ctypes.POINTER(H)]
    lib.SFileOpenFileEx.restype = ctypes.c_bool
    lib.SFileGetFileSize.argtypes = [H, ctypes.POINTER(DWORD)]
    lib.SFileGetFileSize.restype = DWORD
    lib.SFileReadFile.argtypes = [H, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD), ctypes.c_void_p]
    lib.SFileReadFile.restype = ctypes.c_bool
    lib.SFileCloseFile.argtypes = [H]
    lib.SFileFindFirstFile.argtypes = [H, ctypes.c_char_p, ctypes.POINTER(SFILE_FIND_DATA), ctypes.c_char_p]
    lib.SFileFindFirstFile.restype = H
    lib.SFileFindNextFile.argtypes = [H, ctypes.POINTER(SFILE_FIND_DATA)]
    lib.SFileFindNextFile.restype = ctypes.c_bool
    lib.SFileFindClose.argtypes = [H]
    if not WINDOWS:
        lib.SErrGetLastError.argtypes = []
        lib.SErrGetLastError.restype = DWORD
    return lib


class Client:
    """The client's archives with their patch chains, searched in BASE_ARCHIVES order."""

    def __init__(self, client_dir: str, locale: str = "enUS", stormlib: str | None = None):
        self.lib = _load(stormlib)
        data = Path(client_dir) / "Data"
        builds = sorted(int(m.group(1)) for p in data.glob("wow-update-base-*.MPQ")
                        if (m := re.search(r"(\d+)\.MPQ$", p.name)))
        self.build = builds[-1] if builds else None
        self.archives: list[tuple[str, ctypes.c_void_p]] = []
        for name in BASE_ARCHIVES:
            self._open(data / name, [data / f"wow-update-base-{b}.MPQ" for b in builds], b"base")
        for name in LOCALE_ARCHIVES:
            loc_dir = data / locale
            self._open(loc_dir / name.format(loc=locale),
                       [loc_dir / f"wow-update-{locale}-{b}.MPQ" for b in builds], locale.encode())

    def _open(self, path: Path, patches: list[Path], prefix: bytes) -> None:
        if not path.is_file():
            return
        h = ctypes.c_void_p()
        if not self.lib.SFileOpenArchive(_path(path), 0, MPQ_OPEN_READ_ONLY, ctypes.byref(h)):
            raise OSError(f"cannot open {path} (error {self._err()})")
        for p in patches:
            if p.is_file() and not self.lib.SFileOpenPatchArchive(h, _path(p), prefix, 0):
                raise OSError(f"cannot apply patch {p} to {path.name} (error {self._err()})")
        self.archives.append((path.name, h))

    def _err(self) -> int:
        return ctypes.GetLastError() if WINDOWS else self.lib.SErrGetLastError()

    def has(self, name: str) -> bool:
        return any(self.lib.SFileHasFile(h, name.encode()) for _, h in self.archives)

    def read(self, name: str) -> bytes | None:
        b = name.encode()
        for _, h in self.archives:
            if not self.lib.SFileHasFile(h, b):
                continue
            fh = ctypes.c_void_p()
            if not self.lib.SFileOpenFileEx(h, b, SFILE_OPEN_FROM_MPQ, ctypes.byref(fh)):
                continue
            try:
                size = self.lib.SFileGetFileSize(fh, None)
                buf = ctypes.create_string_buffer(size)
                got = DWORD()
                self.lib.SFileReadFile(fh, buf, size, ctypes.byref(got), None)
                if got.value == size:
                    return buf.raw[:got.value]
            finally:
                self.lib.SFileCloseFile(fh)
        return None

    def find(self, mask: str) -> list[str]:
        """File names matching a mask (e.g. 'World\\\\Minimaps\\\\*'), across all archives, unique."""
        out: dict[str, None] = {}
        for _, h in self.archives:
            fd = SFILE_FIND_DATA()
            fh = self.lib.SFileFindFirstFile(h, mask.encode(), ctypes.byref(fd), None)
            if not fh:
                continue
            try:
                while True:
                    out.setdefault(fd.cFileName.decode("utf-8", "replace"), None)
                    if not self.lib.SFileFindNextFile(fh, ctypes.byref(fd)):
                        break
            finally:
                self.lib.SFileFindClose(fh)
        return list(out)

    def close(self) -> None:
        for _, h in self.archives:
            self.lib.SFileCloseArchive(h)
        self.archives.clear()

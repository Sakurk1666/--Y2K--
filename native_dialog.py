"""
Windows 原生文件对话框（ctypes 实现）。

为什么不用 pywebview 的 create_file_dialog：
  pywebview 6.2.1 在 WinForms 后端，从 js_api 工作线程调用 create_file_dialog
  会触发跨线程死锁（issue #1823），表现为「点了没反应 / 界面卡死」。

这里直接用 Win32 原生 API：
  - 打开文件：comdlg32.GetOpenFileNameW（支持多选）
  - 打开文件夹：shell32.SHBrowseForFolderW
原生对话框是模态的、独立于 pywebview 的 GUI 线程，从根上规避死锁。
"""
import ctypes
import sys
from ctypes import wintypes


def open_files(multiple=True):
    if sys.platform != "win32":
        return []

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", wintypes.LPVOID),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    filters = ("音频文件\x00*.mp3;*.flac;*.wav;*.ogg;*.opus;*.m4a;*.aac\x00"
               "所有文件\x00*.*\x00\x00")
    buf = ctypes.create_unicode_buffer(65536)
    OFN_EXPLORER = 0x00080000
    OFN_FILEMUSTEXIST = 0x00001000
    OFN_ALLOWMULTISELECT = 0x00000200
    flags = OFN_EXPLORER | OFN_FILEMUSTEXIST
    if multiple:
        flags |= OFN_ALLOWMULTISELECT

    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = filters
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = 65536
    ofn.lpstrTitle = "选择音乐文件"
    ofn.Flags = flags

    comdlg32 = ctypes.windll.comdlg32
    comdlg32.GetOpenFileNameW.restype = wintypes.BOOL
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    ok = comdlg32.GetOpenFileNameW(ctypes.byref(ofn))
    if not ok:
        return []

    raw = buf[:ofn.nMaxFile]
    parts = [p for p in raw.split("\x00") if p]
    if not parts:
        return []
    if len(parts) == 1:
        return [parts[0]]

    directory = parts[0]
    files = []
    for name in parts[1:]:
        full = directory + "\\" + name
        files.append(full)
    return files


def open_folder():
    if sys.platform != "win32":
        return ""

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR),
            ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", wintypes.UINT),
            ("lpfn", ctypes.c_void_p),
            ("lParam", wintypes.LPARAM),
            ("iImage", ctypes.c_int),
        ]

    BIF_RETURNONLYFSDIRS = 0x00000001
    BIF_NEWDIALOGSTYLE = 0x00000040

    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32

    # 关键：不设置 restype，64 位下 SHBrowseForFolderW 返回的 PIDLIST 指针会被
    # ctypes 默认按 c_int 截断成 32 位，随后 SHGetPathFromIDListW 解引用即崩溃。
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    ole32.CoTaskMemFree.restype = None
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoInitialize.restype = ctypes.c_long  # HRESULT（32 位有符号）
    ole32.CoInitialize.argtypes = [ctypes.c_void_p]
    ole32.CoUninitialize.restype = None
    ole32.CoUninitialize.argtypes = []

    hr = ole32.CoInitialize(None)
    need_uninit = hr in (0, 1)  # S_OK / S_FALSE 表示成功初始化，才需要配对 Uninitialize

    display_buf = ctypes.create_unicode_buffer(260)
    bi = BROWSEINFOW()
    bi.hwndOwner = None
    bi.pszDisplayName = ctypes.cast(display_buf, wintypes.LPWSTR)
    bi.lpszTitle = "选择音乐文件夹"
    bi.ulFlags = BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE

    try:
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return ""

        path_buf = ctypes.create_unicode_buffer(260)
        if not shell32.SHGetPathFromIDListW(pidl, path_buf):
            ole32.CoTaskMemFree(pidl)
            return ""
        ole32.CoTaskMemFree(pidl)
        return path_buf.value
    finally:
        if need_uninit:
            ole32.CoUninitialize()

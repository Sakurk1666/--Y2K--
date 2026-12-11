"""
LUNAK Media Player —— Python 桌面版（功能增强版）

用 Y2K 的壳，装网易云的歌 ✧(≖ ◡ ≖✿)
皮是 Win98，芯是在线曲库，本地文件只是兜底 (๑•̀ㅂ•́)و✧

相对原始版本新增：
  - 播放模式：顺序 / 单曲循环 / 随机
  - 队列编辑：排序（后端）、删除单曲；搜索在前端做
  - 曲目结束自动续播 + 音量淡入淡出（切歌无爆音）
  - APE / ALAC / WMA / AIFF 通过 ffmpeg 转 PCM 缓存后交给同一播放内核

- UI：pywebview（WebView2）加载 index.html
- 播放内核：just_playback（miniaudio），原生解码 mp3/flac/wav/ogg/aac
- 歌词：LRC 解析
"""
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import webview
from just_playback import Playback

from lrc_parser import parse as parse_lrc, parse_text as parse_lrc_text
from metadata import read_metadata, read_embedded_lyrics
from native_dialog import open_folder as native_open_folder, open_files as native_open_files

try:
    from netease import netease
except Exception:  # 未安装 pycloudmusic 时降级，不影响本地播放
    netease = None

AUDIO_EXTS = frozenset({
    ".mp3", ".flac", ".wav", ".ogg", ".opus",
    ".m4a", ".aac", ".ape", ".alac", ".wma", ".aiff", ".aif",
})

# miniaudio 解不了的容器/编码，交给 ffmpeg
TRANSCODE_EXTS = frozenset({".ape", ".alac", ".wma", ".aiff", ".aif"})

FADE_IN_MS = 260
FADE_OUT_MS = 140
FFMPEG_FLAGS = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW


def _log(msg):
    """把关键事件写到桌面 lunak_debug.log，方便无控制台时排查。"""
    try:
        log_path = os.path.join(os.path.expanduser("~"), "Desktop", "lunak_debug.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + str(msg) + "\n")
    except Exception:
        pass


def resource_path(relative):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative)


def _json(obj):
    return json.dumps(obj, ensure_ascii=False)


def _work_area():
    """返回主屏幕工作区 (left, top, right, bottom)，用于把窗口停靠到右下角。"""
    import ctypes
    try:
        SPI_GETWORKAREA = 0x0030

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        rect = RECT()
        ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
        return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        return 0, 0, 1440, 900


# ============================================================
# ffmpeg 转码兜底
# ============================================================
def _ffmpeg_path():
    bundled = resource_path(os.path.join("bin", "ffmpeg.exe"))
    if os.path.exists(bundled):
        return bundled
    return shutil.which("ffmpeg") or ""


def _cache_dir():
    d = os.path.join(tempfile.gettempdir(), "lunak_cache")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def needs_transcode(path):
    """判断该文件 miniaudio 是否解不了（APE / ALAC / WMA / AIFF）。"""
    ext = Path(path).suffix.lower()
    if ext in TRANSCODE_EXTS:
        return True
    # ALAC 常见于 .m4a 容器，miniaudio 只能解 AAC，需要看实际编码
    if ext in (".m4a", ".mp4"):
        try:
            from mutagen.mp4 import MP4
            codec = str(getattr(MP4(path).info, "codec", "") or "").lower()
            return "alac" in codec
        except Exception:
            return False
    return False


def ensure_playable(path):
    """异形格式转成 PCM WAV 缓存，返回可直接交给播放内核的路径。"""
    if not needs_transcode(path):
        return path

    ff = _ffmpeg_path()
    if not ff:
        raise RuntimeError("缺少 ffmpeg，无法解码该格式")

    try:
        st = os.stat(path)
        stamp = f"{os.path.normcase(path)}|{st.st_mtime_ns}|{st.st_size}"
    except OSError:
        stamp = os.path.normcase(path)
    key = hashlib.md5(stamp.encode("utf-8")).hexdigest()[:16]

    out = os.path.join(_cache_dir(), key + ".wav")
    if os.path.exists(out) and os.path.getsize(out) > 8192:
        return out

    tmp = out + ".part.wav"   # 保留 .wav 后缀，否则 ffmpeg 无法推断容器
    cmd = [ff, "-y", "-v", "error", "-i", path, "-vn", "-f", "wav",
           "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", tmp]
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, timeout=900, creationflags=FFMPEG_FLAGS)
    if proc.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) <= 8192:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()[:400]
        raise RuntimeError(f"ffmpeg 解码失败: {err or '返回码 ' + str(proc.returncode)}")
    os.replace(tmp, out)
    _log(f"转码完成 {Path(path).name} -> {Path(out).name} "
         f"用时 {time.time() - t0:.1f}s，{os.path.getsize(out) // 1024} KB")
    return out


def make_track(path):
    """构造一条队列条目（元数据读取失败也能降级显示）。"""
    name = os.path.basename(path)
    try:
        meta = read_metadata(path)
    except Exception:
        meta = {}
    return {
        "name": name,
        "title": meta.get("title") or Path(path).stem,
        "artist": meta.get("artist", ""),
        "album": meta.get("album", ""),
        "path": path,
    }


# ============================================================
# 播放内核
# ============================================================
class PlayerCore:
    """播放内核：just_playback.Playback + 队列 + 淡入淡出 + 自动续播"""

    def __init__(self):
        self.playback = Playback()
        # 两份互不覆盖的队列：本地文件 / 网易云歌单（就是「独立资产」的数据层）
        self._queues = {"local": [], "cloud": []}
        self._indices = {"local": -1, "cloud": -1}
        self.source = "local"
        self.current_lrc = None
        self.current_path = None
        self.current_meta = None
        self.current_track_data = None
        self.repeat_one = False
        self.shuffle = False
        self.status = "idle"     # idle | decoding | playing | paused
        self.buffering = False   # 在线曲下载中
        self.last_error = ""
        self._load_gen = 0
        self._lock = threading.RLock()
        self._volume = 0.6
        self._fade_gen = 0
        self._monitor_started = False
        try:
            self.playback.set_volume(self._volume)
        except Exception:
            pass

    # ---------- 队列 ----------
    @property
    def queue(self):
        return self._queues[self.source]

    @queue.setter
    def queue(self, value):
        self._queues[self.source] = value

    @property
    def index(self):
        return self._indices[self.source]

    @index.setter
    def index(self, value):
        self._indices[self.source] = value

    def index_for(self, source):
        return self._indices.get(source, -1)

    def set_queue(self, files, source="local"):
        self.source = source
        self._queues[source] = [f if isinstance(f, dict) else make_track(f) for f in files]
        self._indices[source] = 0 if self._queues[source] else -1

    def add_tracks(self, files, source="local"):
        """追加曲目到指定队列（按规范化路径去重），返回新增的曲目列表。"""
        queue = self._queues[source]
        existing = {os.path.normcase(os.path.normpath(t["path"]))
                    for t in queue if t.get("path")}
        added = []
        for f in files:
            t = f if isinstance(f, dict) else make_track(f)
            key = os.path.normcase(os.path.normpath(t["path"])) if t.get("path") else ""
            if key and key in existing:
                continue
            if key:
                existing.add(key)
            queue.append(t)
            added.append(t)
        if source == self.source and self.index < 0 and queue:
            self.index = 0
        return added

    def tracks(self, source=None):
        return list(self._queues[source or self.source])

    def current_track(self):
        if 0 <= self.index < len(self.queue):
            return self.queue[self.index]
        return None

    def play_index(self, i):
        i = int(i)
        if 0 <= i < len(self.queue):
            self.index = i
            self._load(self.queue[i])

    def play_source(self, source, i):
        """切到指定来源的队列并播放第 i 首（本地 / 云端互不覆盖）。"""
        if source not in self._queues:
            return
        self.source = source
        self.play_index(i)

    def play_path(self, path):
        self.source = "local"
        target = os.path.normcase(path)
        for i, t in enumerate(self.queue):
            if os.path.normcase(t["path"]) == target:
                self.index = i
                self._load(t)
                return
        self.queue = [make_track(path)]
        self.index = 0
        self._load(self.queue[0])

    def sort_tracks(self, key="title", desc=False, source="local"):
        key = key if key in ("title", "artist", "album", "name", "path") else "title"
        queue = self._queues[source]
        cur = None
        if source == self.source and self.current_track():
            cur = self.current_track().get("path")
        queue.sort(key=lambda t: str(t.get(key) or "").lower(), reverse=bool(desc))
        if cur:
            target = os.path.normcase(cur)
            for i, t in enumerate(queue):
                if os.path.normcase(t.get("path", "")) == target:
                    if source == self.source:
                        self.index = i
                    break

    def remove_track(self, i, source="local"):
        i = int(i)
        queue = self._queues[source]
        if not (0 <= i < len(queue)):
            return
        # 非当前队列：只删列表，不影响正在播放的另一份队列
        if source != self.source:
            queue.pop(i)
            if self._indices[source] >= len(queue):
                self._indices[source] = len(queue) - 1
            elif self._indices[source] > i:
                self._indices[source] -= 1
            return
        was_playing = self.status == "playing"
        queue.pop(i)
        if not queue:
            self.index = -1
            self.current_path = None
            self.current_meta = None
            self.current_lrc = None
            self.stop()
            return
        if i < self.index:
            self.index -= 1
        elif i == self.index:
            self.index = min(i, len(queue) - 1)
            if was_playing:
                self._load(queue[self.index])
            else:
                self.current_path = queue[self.index]["path"]
                self.current_meta = read_metadata(self.current_path)
                self.current_lrc = self._load_lrc(self.current_path)
                self.stop()
        if self.index >= len(queue):
            self.index = len(queue) - 1

    def clear(self, source=None):
        source = source or self.source
        if source == self.source:
            self.stop()
        self._queues[source] = []
        self._indices[source] = -1
        if source == self.source:
            self.current_path = None
            self.current_meta = None
            self.current_lrc = None

    # ---------- 切歌 ----------
    def next(self, auto=False):
        if not self.queue:
            return
        if auto and self.repeat_one:
            self._load(self.queue[self.index])
            return
        if self.shuffle and len(self.queue) > 1:
            idx = self.index
            while idx == self.index:
                idx = random.randrange(len(self.queue))
            self.index = idx
        else:
            self.index = (self.index + 1) % len(self.queue)
        self._load(self.queue[self.index])

    def prev(self):
        if not self.queue:
            return
        if self.shuffle and len(self.queue) > 1:
            idx = self.index
            while idx == self.index:
                idx = random.randrange(len(self.queue))
            self.index = idx
        else:
            self.index = (self.index - 1 + len(self.queue)) % len(self.queue)
        self._load(self.queue[self.index])

    def _meta_for(self, track):
        track = track or {}
        return {
            "title": track.get("title") or "",
            "artist": track.get("artist") or "",
            "album": track.get("album") or "",
            "cover_url": track.get("cover_url") or "",
        }

    def _load(self, target):
        track = target if isinstance(target, dict) else make_track(target)
        self._load_gen += 1
        gen = self._load_gen
        self._fade_gen += 1
        self.status = "decoding"
        self.buffering = False
        self.last_error = ""
        self.current_track_data = track
        self.current_path = track.get("path") or ""
        self.current_meta = self._meta_for(track)
        self.current_lrc = None
        _log(f"_load: title={track.get('title')!r} online={bool(track.get('is_online'))}")

        if track.get("is_online") and not track.get("path"):
            self._load_online(track, gen)
            return

        path = track.get("path")
        if not path:
            self.status = "idle"
            self.last_error = "missing path"
            return
        self._play_file(path, track)

    def _load_online(self, track, gen):
        """在线曲：后台下载到缓存后再交给播放内核，不阻塞 UI 线程。"""
        self.buffering = True
        song_id = track.get("id")

        def worker():
            try:
                if netease is None:
                    raise RuntimeError("网易云组件不可用")
                path = netease.download(song_id)
                if not path:
                    raise RuntimeError("无法获取播放地址（VIP 或版权受限）")
                try:
                    lrc_text = netease.song_lyric(song_id)
                    if lrc_text and lrc_text.strip():
                        Path(path).with_suffix(".lrc").write_text(lrc_text, encoding="utf-8")
                except Exception:
                    pass
                if gen != self._load_gen:
                    return
                track["path"] = path
                _log(f"在线曲下载完成 {track.get('title')!r} -> {path}")
                self._play_file(path, track)
            except Exception as e:
                if gen == self._load_gen:
                    self.status = "idle"
                    self.last_error = str(e)
                    _log(f"[在线播放失败] {track.get('title')!r} -> {e}")
            finally:
                if gen == self._load_gen:
                    self.buffering = False

        threading.Thread(target=worker, daemon=True).start()

    def _play_file(self, path, track=None):
        self.current_path = path
        try:
            meta = read_metadata(path) or {}
        except Exception:
            meta = {}
        extra = self._meta_for(track or {})
        for key in ("title", "artist", "album"):
            if extra.get(key):
                meta[key] = extra[key]
        meta["cover_url"] = extra.get("cover_url") or meta.get("cover_url", "")
        self.current_meta = meta
        self.current_lrc = self._load_lrc(path)
        _log(f"_play_file: path={path} title={meta.get('title')!r} "
             f"has_lrc={self.current_lrc is not None}")

        play_path = path
        try:
            if needs_transcode(path):
                _log(f"_play_file: {Path(path).suffix} 走 ffmpeg 解码兜底")
                play_path = ensure_playable(path)
        except Exception as e:
            _log(f"[解码失败] {path} -> {e}")
            print(f"[解码失败] {path} -> {e}", file=sys.stderr)

        try:
            with self._lock:
                self.playback.stop()
                self.playback.load_file(play_path)
                try:
                    self.playback.set_volume(0.0)
                except Exception:
                    pass
                self.playback.play()
            self.status = "playing"
            self.buffering = False
            _log(f"_play_file: 播放成功 active={self.playback.active}")
            self._fade_to(self._volume, FADE_IN_MS)
        except Exception as e:
            self.status = "idle"
            _log(f"[播放失败] {path} -> {e}")
            print(f"[播放失败] {path} -> {e}", file=sys.stderr)

    def _load_lrc(self, audio_path):
        p = Path(audio_path)
        lrc_path = p.with_suffix(".lrc")
        if not lrc_path.exists():
            lrc_path = p.with_suffix(".LRC")

        parsed = None
        if lrc_path.exists():
            parsed = parse_lrc(str(lrc_path))

        # .lrc 文件有同步时间轴 -> 直接使用
        if parsed and parsed.lines:
            return parsed

        # 无同步时间轴：尝试从音频内嵌标签读取歌词（可能带时间轴）
        embedded = read_embedded_lyrics(audio_path)
        if embedded:
            emb = parse_lrc_text(embedded)
            if emb.lines:
                return emb
            text = embedded
        else:
            text = (parsed.raw_text if parsed else "") or ""

        # 纯文本整段歌词（无时间轴）
        if text and text.strip():
            result = parsed if parsed else parse_lrc_text(text)
            result.unsynced = True
            result.unsynced_lines = [ln for ln in text.splitlines() if ln.strip()]
            return result
        return None

    # ---------- 音量淡入淡出 ----------
    def _fade_to(self, target, duration_ms, then_pause=False, gen=None):
        target = max(0.0, min(1.0, float(target)))
        if gen is None:
            self._fade_gen += 1
            gen = self._fade_gen

        def run(g, tgt, ms, pause_after):
            steps = max(6, int(ms / 25))
            delay = (ms / 1000.0) / steps
            try:
                start = float(self.playback.volume)
            except Exception:
                start = tgt
            for s in range(1, steps + 1):
                if g != self._fade_gen:
                    return
                try:
                    self.playback.set_volume(start + (tgt - start) * s / steps)
                except Exception:
                    pass
                time.sleep(delay)
            if g != self._fade_gen:
                return
            if pause_after:
                try:
                    with self._lock:
                        self.playback.pause()
                        self.playback.set_volume(self._volume)
                except Exception:
                    pass

        threading.Thread(target=run, args=(gen, target, duration_ms, then_pause),
                         daemon=True).start()

    # ---------- 传输控制 ----------
    def toggle(self):
        if self.status == "playing":
            self.pause()
        else:
            self.resume()

    def pause(self):
        if self.status != "playing":
            return
        self.status = "paused"
        self._fade_to(0.0, FADE_OUT_MS, then_pause=True)

    def resume(self):
        if self.buffering:
            return
        if not self.playback.active:
            if self.current_track():
                self._load(self.current_track())
            return
        if self.playback.playing:
            self.status = "playing"
            return
        self._fade_gen += 1
        try:
            with self._lock:
                self.playback.set_volume(0.0)
                self.playback.resume()
        except Exception:
            return
        self.status = "playing"
        self._fade_to(self._volume, FADE_IN_MS)

    def stop(self):
        self._fade_gen += 1
        self._load_gen += 1   # 取消还在下载中的在线曲
        self.buffering = False
        self.status = "idle"
        try:
            with self._lock:
                self.playback.stop()
                self.playback.set_volume(self._volume)
        except Exception:
            pass

    def seek(self, seconds):
        try:
            if self.playback.active:
                self.playback.seek(float(seconds))
        except Exception as e:
            _log(f"seek 失败: {e}")

    def set_volume(self, v):
        try:
            self._volume = max(0.0, min(1.0, float(v)))
        except Exception:
            return
        if self.status == "playing":
            self._fade_gen += 1   # 用户手动调音量，取消进行中的淡入淡出
        try:
            self.playback.set_volume(self._volume)
        except Exception:
            pass

    def get_volume(self):
        return self._volume

    # ---------- 结束自动续播 ----------
    def start_monitor(self):
        if self._monitor_started:
            return
        self._monitor_started = True
        threading.Thread(target=self._monitor_loop, daemon=True).start()
        _log("自动续播监视线程已启动")

    def _monitor_loop(self):
        while True:
            time.sleep(0.25)
            try:
                if self.status != "playing" or not self.queue:
                    continue
                dur = float(self.playback.duration or 0)
                if dur <= 0:
                    continue
                pos = float(self.playback.curr_pos or 0)
                if pos >= dur - 0.30:
                    _log(f"曲目结束: pos={pos:.2f} dur={dur:.2f} "
                         f"repeat_one={self.repeat_one} shuffle={self.shuffle} index={self.index}")
                    self.next(auto=True)
            except Exception:
                pass

    # ---------- 状态查询 ----------
    def current_time(self):
        try:
            return self.playback.curr_pos
        except Exception:
            return 0

    def total_time(self):
        try:
            return self.playback.duration
        except Exception:
            return 0

    def is_playing(self):
        return self.status == "playing"

    def current_title(self):
        if self.current_meta and self.current_meta.get("title"):
            return self.current_meta["title"]
        if self.current_path:
            return Path(self.current_path).stem
        return ""

    def current_artist(self):
        if self.current_meta and self.current_meta.get("artist"):
            return self.current_meta["artist"]
        return self.lyric_artist()

    def has_lyrics(self):
        return self.current_lrc is not None and (
            bool(self.current_lrc.lines) or bool(self.current_lrc.unsynced_lines))

    def current_lyric(self):
        if self.current_lrc is None or not self.current_lrc.lines:
            return ""
        line = self.current_lrc.line_at(self.current_time())
        return line.text if line else ""

    def current_lyric_page(self):
        if self.current_lrc is None or not self.current_lrc.lines:
            return (-1, 0)
        idx = self.current_lrc.line_index_at(self.current_time())
        return (idx + 1, len(self.current_lrc.lines))

    def current_lyrics_all(self):
        """返回无时间轴内嵌歌词的全文行列表（同步歌词返回空列表）。"""
        if self.current_lrc and self.current_lrc.unsynced:
            return list(self.current_lrc.unsynced_lines)
        return []

    def lyric_artist(self):
        if self.current_lrc and self.current_lrc.artist:
            return self.current_lrc.artist
        return ""

    def close(self):
        try:
            self.playback.close()
        except Exception:
            pass


player = PlayerCore()
_window = None
_MAXIMIZED = False

# 拖拽导入结果（前端轮询取走，避免跨线程 evaluate_js）
_IMPORT_STATE = {"seq": 0, "data": None}
_import_lock = threading.Lock()


class Api:
    """暴露给前端的 JS API（window.pywebview.api.xxx）"""

    # ---------- 窗口控制（无边框标题栏按钮用） ----------
    def minimize_window(self):
        if _window is not None:
            _window.minimize()

    def maximize_window(self):
        global _MAXIMIZED
        if _window is None:
            return
        if _MAXIMIZED:
            _window.restore()
            _MAXIMIZED = False
        else:
            _window.maximize()
            _MAXIMIZED = True

    def close_window(self):
        if _window is not None:
            _window.destroy()

    # ---------- 导入 ----------
    def import_folder(self):
        try:
            folder = native_open_folder()
            if not folder:
                _log("import_folder 用户取消")
                return _json({"ok": False, "count": 0, "tracks": [], "message": "cancelled"})
            files = self._scan(folder)
            _log(f"import_folder 选中 {folder}，扫描到 {len(files)} 个音频")
            if not files:
                return _json({"ok": False, "folder": folder, "count": 0,
                              "tracks": [], "message": "empty"})
            was_empty = not player.tracks("local")
            added = player.add_tracks(files)
            if was_empty and player.status == "idle" and player.tracks("local"):
                player.play_source("local", 0)
            return _json({"ok": True, "folder": folder, "count": len(added),
                          "tracks": player.tracks("local"),
                          "current": player.index_for("local"),
                          "message": ""})
        except Exception as e:
            _log(f"[import_folder 失败] {e}")
            return _json({"ok": False, "count": 0, "tracks": [], "message": str(e)})

    def import_files(self):
        """文件菜单「导入文件…」：一次选多个音频，追加到本地歌单。"""
        try:
            files = native_open_files(multiple=True)
            if not files:
                _log("import_files 用户取消")
                return _json({"ok": False, "count": 0, "tracks": [], "message": "cancelled"})
            valid = [p for p in files
                     if os.path.isfile(p) and Path(p).suffix.lower() in AUDIO_EXTS]
            _log(f"import_files 选中 {len(files)} 个文件，其中音频 {len(valid)} 个")
            if not valid:
                return _json({"ok": False, "count": 0, "tracks": [], "message": "empty"})
            was_empty = not player.tracks("local")
            added = player.add_tracks(valid)
            if was_empty and player.status == "idle" and player.tracks("local"):
                player.play_source("local", 0)
            return _json({"ok": True, "count": len(added),
                          "tracks": player.tracks("local"),
                          "current": player.index_for("local"),
                          "folder": os.path.dirname(valid[0]),
                          "message": ""})
        except Exception as e:
            _log(f"[import_files 失败] {e}")
            return _json({"ok": False, "count": 0, "tracks": [], "message": str(e)})

    def import_paths(self, paths):
        """拖拽入口：文件/文件夹混着都行。结果写入 _IMPORT_STATE 供前端轮询。"""
        t0 = time.time()
        try:
            if isinstance(paths, str):
                paths = json.loads(paths)
        except Exception:
            paths = []
        paths = [str(p) for p in (paths or [])]
        _log(f"import_paths 收到 {len(paths)} 个路径: {paths[:5]}")

        files, dirs, rejected = [], [], []
        for p in paths:
            try:
                if os.path.isdir(p):
                    dirs.append(p)
                elif os.path.isfile(p):
                    if Path(p).suffix.lower() in AUDIO_EXTS:
                        files.append(p)
                    else:
                        rejected.append(os.path.basename(p))
                else:
                    rejected.append(os.path.basename(p))
            except Exception:
                rejected.append(os.path.basename(p))

        for d in dirs:
            files.extend(self._scan(d))

        seen, uniq = set(), []
        for p in sorted(files):
            k = os.path.normcase(os.path.normpath(p))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(p)

        _log(f"import_paths 分类完成 uniq={len(uniq)} rejected={len(rejected)} "
             f"耗时 {time.time() - t0:.2f}s")

        if not uniq:
            res = {"ok": False, "count": 0, "tracks": [], "folder": "",
                   "message": "NO_PATH" if paths else "EMPTY", "rejected": rejected}
        else:
            added = player.add_tracks(uniq)
            res = {"ok": True, "count": len(added), "tracks": player.tracks("local"),
                   "folder": dirs[0] if dirs else "",
                   "current": player.index_for("local"),
                   "message": "", "rejected": rejected}

        with _import_lock:
            _IMPORT_STATE["seq"] += 1
            _IMPORT_STATE["data"] = res
        return _json(res)

    def get_import_result(self, since_seq=0):
        try:
            since = int(since_seq)
        except Exception:
            since = 0
        with _import_lock:
            seq = _IMPORT_STATE["seq"]
            data = _IMPORT_STATE["data"]
        if seq > since and data is not None:
            return _json({"seq": seq, "data": data})
        return _json({"seq": since, "data": None})

    # ---------- 队列 ----------
    def get_playlist(self, source="local"):
        src = source or "local"
        tracks = player.tracks(src)
        idx = player.index_for(src) if player.source == src else -1
        cur = tracks[idx] if 0 <= idx < len(tracks) else None
        return _json({
            "source": src,
            "active_source": player.source,
            "count": len(tracks),
            "current": idx,
            "current_path": (cur or {}).get("path", ""),
            "tracks": tracks,
            "repeat_one": player.repeat_one,
            "shuffle": player.shuffle,
        })

    def remove_track(self, index, source="local"):
        player.remove_track(index, source)
        return self.get_playlist(source)

    def clear_playlist(self, source="local"):
        player.clear(source)
        return self.get_playlist(source)

    def sort_tracks(self, key="title", desc=False, source="local"):
        player.sort_tracks(key, desc, source)
        return self.get_playlist(source)

    def set_repeat_one(self, on):
        player.repeat_one = bool(on)
        return _json({"repeat_one": player.repeat_one, "shuffle": player.shuffle})

    def set_shuffle(self, on):
        player.shuffle = bool(on)
        return _json({"repeat_one": player.repeat_one, "shuffle": player.shuffle})

    def play_index(self, i):
        player.play_index(int(i))

    def play_source(self, source, index):
        """本地列表 / 云端歌单共用同一个播放页，只是切换队列来源。"""
        player.play_source(str(source), int(index))

    def play_path(self, path):
        player.play_path(path)

    def next(self):
        player.next()

    def prev(self):
        player.prev()

    def toggle_play(self):
        player.toggle()

    def pause(self):
        player.pause()

    def resume(self):
        player.resume()

    def stop(self):
        player.stop()

    def seek(self, seconds):
        player.seek(seconds)

    def set_volume(self, v):
        player.set_volume(v)

    def get_volume(self):
        return player.get_volume()

    # ---------- 状态 ----------
    def get_state(self):
        try:
            page_cur, page_total = player.current_lyric_page()
            meta = player.current_meta or {}
            title = player.current_title()
            artist = player.current_artist()
            cur_track = player.current_track() or {}
            return _json({
                "title": title,
                "artist": artist,
                "album": meta.get("album", ""),
                "cover_b64": meta.get("cover_b64", ""),
                "cover_mime": meta.get("cover_mime", "image/jpeg"),
                "cover_url": cur_track.get("cover_url", ""),
                "playing": player.status == "playing",
                "status": player.status,
                "cur": player.current_time(),
                "total": player.total_time(),
                "has_lyrics": player.has_lyrics(),
                "lyric": player.current_lyric(),
                "lyric_page_cur": page_cur,
                "lyric_page_total": page_total,
                "unsynced": bool(getattr(player.current_lrc, "unsynced", False)),
                "lyrics_all": player.current_lyrics_all(),
                "queue_index": player.index if 0 <= player.index < len(player.queue) else -1,
                "queue_len": len(player.queue),
                "source": player.source,
                "is_online": bool(cur_track.get("is_online")),
                "buffering": bool(player.buffering),
                "error": player.last_error,
                "repeat_one": player.repeat_one,
                "shuffle": player.shuffle,
                "volume": player.get_volume(),
            })
        except Exception as e:
            _log(f"get_state 异常: {e}")
            return _json({
                "title": "", "artist": "", "album": "", "cover_b64": "",
                "cover_mime": "image/jpeg", "playing": False, "status": "idle",
                "cur": 0, "total": 0, "has_lyrics": False, "lyric": "",
                "lyric_page_cur": -1, "lyric_page_total": 0,
                "unsynced": False, "lyrics_all": [],
                "queue_index": -1, "queue_len": 0,
                "source": "local", "is_online": False, "buffering": False, "error": "",
                "repeat_one": False, "shuffle": False, "volume": 0.6,
            })

    def current_time(self):
        return player.current_time()

    def total_time(self):
        return player.total_time()

    def is_playing(self):
        return player.is_playing()

    def current_title(self):
        return player.current_title()

    def current_artist(self):
        return player.current_artist()

    def has_lyrics(self):
        return player.has_lyrics()

    def current_lyric(self):
        return player.current_lyric()

    def lyric_artist(self):
        return player.lyric_artist()

    # ---------- 网易云 ----------
    def netease_status(self):
        if netease is None:
            return _json({"available": False, "logged_in": False, "profile": None})
        st = netease.status()
        st["available"] = True
        return _json(st)

    def netease_get_qr(self):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        try:
            return _json({"ok": True, **netease.get_qr()})
        except Exception as e:
            return _json({"ok": False, "message": str(e)})

    def netease_check_qr(self, key):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        try:
            return _json({"ok": True, **netease.check_qr(key)})
        except Exception as e:
            return _json({"ok": False, "message": str(e)})

    def netease_logout(self):
        if netease is None:
            return _json({"ok": True})
        return _json(netease.logout())

    def netease_my_playlists(self):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        return _json(netease.my_playlists())

    def netease_like_music(self):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        return _json(netease.like_music())

    def netease_playlist(self, pid):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        return _json(netease.playlist_detail(pid))

    def netease_search(self, keyword):
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        return _json(netease.search(keyword))

    def netease_play_cloud(self, tracks, index=0):
        """点歌单里的歌：把整张歌单设为「云端队列」，从第 index 首开始。

        前端把当前列表（含 id/name/artist/album/cover/duration）一次性传上来，
        后台按需下载当前曲；上一首/下一首/自动续播都在这份队列里工作。
        """
        if netease is None:
            return _json({"ok": False, "message": "unavailable"})
        try:
            data = json.loads(tracks) if isinstance(tracks, str) else tracks
        except Exception:
            return _json({"ok": False, "message": "bad_tracks"})
        if not isinstance(data, list) or not data:
            return _json({"ok": False, "message": "empty"})

        queue = []
        seen = set()
        for t in data:
            try:
                tid = int(t.get("id"))
            except Exception:
                continue
            if tid in seen:
                continue
            seen.add(tid)
            queue.append({
                "id": tid,
                "name": t.get("name") or "",
                "title": t.get("name") or t.get("title") or str(tid),
                "artist": t.get("artist") or "",
                "album": t.get("album") or "",
                "cover_url": t.get("cover") or t.get("cover_url") or "",
                "duration": t.get("duration") or 0,
                "path": "",
                "is_online": True,
            })
        if not queue:
            return _json({"ok": False, "message": "empty"})
        try:
            idx = max(0, min(int(index), len(queue) - 1))
        except Exception:
            idx = 0
        player.set_queue(queue, "cloud")
        player.play_source("cloud", idx)
        return _json({"ok": True, "count": len(queue), "index": idx})

    # ---------- 扫描 ----------
    @staticmethod
    def _scan(folder):
        out = []
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in sorted(files):
                if f.startswith("."):
                    continue
                if Path(f).suffix.lower() not in AUDIO_EXTS:
                    continue
                out.append(os.path.join(root, f))
        seen, unique = set(), []
        for p in sorted(out):
            key = os.path.normcase(os.path.normpath(p))
            if key in seen:
                continue
            seen.add(key)
            unique.append(p)
        return unique


# ============================================================
# 拖拽 / 启动
# ============================================================
def _extract_paths(event):
    paths = []
    try:
        files = (event or {}).get("dataTransfer", {}).get("files", []) or []
        for f in files:
            if not isinstance(f, dict):
                continue
            p = f.get("pywebviewFullPath") or f.get("path")
            if p and os.path.exists(p):
                paths.append(p)
            elif p:
                _log(f"路径不存在，丢弃: {p}")
    except Exception:
        pass

    if not paths:
        try:
            from webview.dom import _dnd_state
            for _name, full in _dnd_state.get("paths", []):
                if full and os.path.exists(full) and full not in paths:
                    paths.append(full)
            if paths:
                _log(f"路径全空，从 _dnd_state 兜底到 {len(paths)} 个路径")
        except Exception:
            pass
    return paths


def _bind_drop(window, api):
    """把 document 的 drop 事件桥到 Python，只有这里拿得到真实路径。"""
    from webview.dom import DOMEventHandler

    def on_drop(event):
        try:
            paths = _extract_paths(event)
            if not paths:
                _log("on_drop: 没拿到路径")
                return
            threading.Thread(target=api.import_paths, args=(paths,), daemon=True).start()
        except Exception:
            _log("on_drop 异常:\n" + traceback.format_exc())

    window.dom.document.events.drop += DOMEventHandler(on_drop, True, True)
    window.dom.document.events.dragover += DOMEventHandler(lambda e: None, True, True)
    window.dom.document.events.dragenter += DOMEventHandler(lambda e: None, True, True)


def main():
    api = Api()
    html_path = resource_path(os.path.join("web", "index.html"))

    # 紧凑小窗，默认停靠在屏幕右下角（避开任务栏），不占用主工作区。
    win_w, win_h = 400, 640
    margin = 16
    work_left, work_top, work_right, work_bottom = _work_area()
    win_x = work_right - win_w - margin
    win_y = work_bottom - win_h - margin

    global _window
    _window = webview.create_window(
        "LUNAK Media Player",
        html_path,
        js_api=api,
        width=win_w,
        height=win_h,
        x=win_x,
        y=win_y,
        min_size=(360, 560),
        frameless=True,
        easy_drag=False,
        background_color="#C0C0C0",
    )
    player.start_monitor()

    # 必须在页面加载完成后绑定：在此之前 dom 尚未就绪，注册 handler 会阻塞主线程
    def on_loaded():
        try:
            _bind_drop(_window, api)
            _log("拖拽监听已绑定")
        except Exception:
            _log("拖拽监听绑定失败:\n" + traceback.format_exc())

    try:
        _window.events.loaded += on_loaded
    except Exception:
        _log("注册 loaded 事件失败:\n" + traceback.format_exc())

    webview.start(debug=False)


if __name__ == "__main__":
    main()

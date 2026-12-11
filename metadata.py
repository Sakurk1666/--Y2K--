"""
音频元数据读取：标题 / 艺术家 / 专辑 / 内嵌封面。

用 mutagen 读取 MP3(ID3) / FLAC / OGG 等标签。
读不到标签时回退到文件名。
"""
import os
import base64
from pathlib import Path

try:
    from mutagen.id3 import ID3
except Exception:
    ID3 = None
try:
    from mutagen.flac import FLAC
except Exception:
    FLAC = None
try:
    from mutagen.oggvorbis import OggVorbis
except Exception:
    OggVorbis = None
try:
    from mutagen.oggopus import OggOpus
except Exception:
    OggOpus = None
try:
    from mutagen.mp4 import MP4
except Exception:
    MP4 = None


def _safe_str(v):
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    return str(v).strip()


def read_metadata(path):
    p = Path(path)
    title = p.stem
    artist = ""
    album = ""
    cover_b64 = ""
    cover_mime = ""
    suffix = p.suffix.lower()

    try:
        if suffix == ".mp3" and ID3:
            tags = ID3(str(p))
            t = tags.get("TIT2")
            if t:
                title = _safe_str(t.text)
            a = tags.get("TPE1")
            if a:
                artist = _safe_str(a.text)
            al = tags.get("TALB")
            if al:
                album = _safe_str(al.text)
            apic = tags.getall("APIC")
            if apic:
                cover_b64 = base64.b64encode(apic[0].data).decode("ascii")
                cover_mime = apic[0].mime or "image/jpeg"

        elif suffix == ".flac" and FLAC:
            try:
                f = FLAC(str(p))
                if f.tags:
                    title = _safe_str(f.tags.get("title", [title]))
                    artist = _safe_str(f.tags.get("artist", [""]))
                    album = _safe_str(f.tags.get("album", [""]))
                if f.pictures:
                    cover_b64 = base64.b64encode(f.pictures[0].data).decode("ascii")
                    cover_mime = f.pictures[0].mime or "image/jpeg"
            except Exception:
                f = None

        elif suffix in (".ogg", ".opus"):
            if OggVorbis:
                try:
                    f = OggVorbis(str(p))
                except Exception:
                    f = None
                if f is None and OggOpus:
                    f = OggOpus(str(p))
                if f is not None and f.tags:
                    title = _safe_str(f.tags.get("title", [title]))
                    artist = _safe_str(f.tags.get("artist", [""]))
                    album = _safe_str(f.tags.get("album", [""]))

        elif suffix in (".m4a", ".aac") and MP4:
            f = MP4(str(p))
            if f.tags:
                title = _safe_str(f.tags.get("\xa9nam", [title]))
                artist = _safe_str(f.tags.get("\xa9ART", [""]))
                album = _safe_str(f.tags.get("\xa9alb", [""]))
                if f.tags and "covr" in f.tags and f.tags["covr"]:
                    cover_b64 = base64.b64encode(bytes(f.tags["covr"][0])).decode("ascii")
                    cover_mime = "image/jpeg"
    except Exception:
        pass

    return {
        "title": title or p.stem,
        "artist": artist,
        "album": album,
        "cover_b64": cover_b64,
        "cover_mime": cover_mime or "image/jpeg",
    }


def read_embedded_lyrics(path):
    """从音频文件内嵌标签读取歌词（无 .lrc 文件时的兜底）。

    返回歌词文本字符串（可能是带 [mm:ss] 时间轴的 LRC 文本，也可能是纯文本）；
    读不到时返回 None。
    """
    p = Path(path)
    suffix = p.suffix.lower()
    try:
        if suffix == ".mp3" and ID3:
            tags = ID3(str(p))
            # USLT = 无时间轴歌词（常被国内源存成带时间轴的 LRC 文本），SYLT = 同步歌词
            frames = tags.getall("USLT") or tags.getall("SYLT")
            for fr in frames:
                text = getattr(fr, "text", "")
                if isinstance(text, list):  # SYLT: [(text, time_ms), ...]
                    text = "\n".join(t for t, _ms in text)
                text = (text or "").strip()
                if text:
                    return text
        elif suffix == ".flac" and FLAC:
            f = FLAC(str(p))
            if f.tags:
                for key in ("lyrics", "unsyncedlyrics", "LYRICS", "UNSYNCEDLYRICS"):
                    v = f.tags.get(key)
                    if v:
                        text = v[0] if isinstance(v, list) else str(v)
                        text = text.strip()
                        if text:
                            return text
        elif suffix in (".m4a", ".mp4", ".aac") and MP4:
            f = MP4(str(p))
            if f.tags and "\xa9lyr" in f.tags:
                text = _safe_str(f.tags["\xa9lyr"])
                if text:
                    return text
    except Exception:
        pass
    return None

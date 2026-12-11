# -*- coding: utf-8 -*-
"""网易云音乐接入模块（基于 pycloudmusic）。

这个文件是整个软件的主菜 —— 云上的歌单、搜索、歌词，全靠它端到端搬进 Y2K 界面 (￣▽￣)ノ
把 pycloudmusic 的 asyncio 接口封装成同步接口，供 app_core.py 的 pywebview API 调用。

关键点：
- pycloudmusic 内部用「全局单例 aiohttp.ClientSession」，必须固定在同一个事件循环里使用；
  这里用一个常驻后台线程跑事件循环，所有异步调用都通过它提交。
- 登录后的 cookie 持久化到用户目录，重启程序免扫码。
- 在线歌曲无法直接交给 just_playback（它只认本地文件），因此先下载到临时缓存再播放。
"""
import asyncio
import json
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse

from pycloudmusic import LoginMusic163, Music163Api
from pycloudmusic.ahttp import _download as _aio_download, _post, _post_url
from pycloudmusic.error import Music163BadCode, Music163BadData

_COOKIE_FILE = Path.home() / ".lunak_netease.json"
_CACHE_DIR = Path(tempfile.gettempdir()) / "lunak_cloud_cache"

# 常驻事件循环（懒创建）
_loop = None
_loop_lock = threading.Lock()


def _get_loop():
    global _loop
    with _loop_lock:
        if _loop is None or _loop.is_closed():
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True).start()
        return _loop


def _run(coro, timeout=90):
    """在常驻事件循环里跑一个协程并阻塞等待结果。"""
    future = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    return future.result(timeout=timeout)


def _music_to_dict(m):
    """把 pycloudmusic 的 Music 对象转成前端需要的 dict。"""
    name = m.name[0] if isinstance(m.name, list) else str(m.name)
    cover = ""
    if getattr(m, "album_data", None):
        cover = m.album_data.get("picUrl") or ""
    return {
        "id": m.id,
        "name": name,
        "artist": getattr(m, "artist_str", ""),
        "album": getattr(m, "album_str", ""),
        "cover": cover,
        "duration": round(float(getattr(m, "duration", 0) or 0), 1),
    }


def _track_to_dict(t):
    """把歌单里的原始 track 数据转成前端需要的 dict。"""
    return {
        "id": t.get("id"),
        "name": t.get("name", ""),
        "artist": "/".join(a.get("name", "") for a in (t.get("ar") or [])),
        "album": (t.get("al") or {}).get("name", ""),
        "cover": (t.get("al") or {}).get("picUrl", ""),
        "duration": round(float((t.get("dt") or 0)) / 1000.0, 1),
    }


class Netease:
    """网易云音乐的同步封装，供 Api 类调用。"""

    def __init__(self):
        self.cookie = None
        self.api = None
        self._profile = None
        self._load_cookie()

    def _api(self):
        """返回可用 API 实例：已登录用带 cookie 的，未登录用匿名。"""
        return self.api if self.api is not None else Music163Api()

    # ---------- 登录态持久化 ----------
    def _load_cookie(self):
        self._profile = None
        try:
            if _COOKIE_FILE.exists():
                data = json.loads(_COOKIE_FILE.read_text(encoding="utf-8"))
                self.cookie = data.get("cookie")
                if self.cookie:
                    self.api = Music163Api(self.cookie)
        except Exception:
            self.cookie = None
            self.api = None

    def _save_cookie(self, cookie):
        self.cookie = cookie
        self.api = Music163Api(cookie)
        self._profile = None
        try:
            _COOKIE_FILE.write_text(
                json.dumps({"cookie": cookie}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ---------- 登录 ----------
    def get_qr(self):
        """获取扫码登录的二维码 key、URL 和二维码图片（data URL）。"""
        login = LoginMusic163()
        key, url = _run(login.qr_key())
        return {"key": key, "url": url, "qr": self._qr_data_url(url)}

    @staticmethod
    def _qr_data_url(url):
        try:
            import base64
            import io
            import qrcode
            img = qrcode.make(url, box_size=8, border=2)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return ""

    def check_qr(self, key):
        """单次检查扫码状态，由前端定时轮询调用。"""
        login = LoginMusic163()
        try:
            cookie = _run(login.qr_check(key))
            self._save_cookie(cookie)
            return {"status": "success", "profile": self.profile()}
        except Music163BadCode as e:
            code = getattr(e, "code", None)
            if code == 801:
                return {"status": "waiting"}
            if code == 802:
                return {"status": "authorizing"}
            if code == 800:
                return {"status": "expired"}
            return {"status": "error", "code": code}

    def logout(self):
        if self.api is not None:
            try:
                _run(self.api.logout())
            except Exception:
                pass
        self.cookie = None
        self.api = None
        self._profile = None
        try:
            if _COOKIE_FILE.exists():
                _COOKIE_FILE.unlink()
        except Exception:
            pass
        return {"ok": True}

    def is_logged_in(self):
        return bool(self.cookie)

    def profile(self, force=False):
        """当前登录用户；结果缓存，避免每次刷新标题栏都请求网络。"""
        if self.api is None:
            return None
        if self._profile is not None and not force:
            return self._profile
        try:
            my = _run(self.api.my())
            cover = getattr(my, "cover", "") or ""
            self._profile = {
                "id": getattr(my, "id", None),
                "name": getattr(my, "name", ""),
                "cover": cover,
                "avatar": cover,
                "vip": getattr(my, "vip", 0),
            }
            return self._profile
        except Exception:
            self._profile = None
            return None

    def status(self):
        """返回登录态 + 用户信息，供前端初始化。"""
        profile = self.profile()
        return {
            "logged_in": self.is_logged_in() and profile is not None,
            "profile": profile,
        }

    # ---------- 歌单 ----------
    def my_playlists(self):
        if self.api is None:
            return {"ok": False, "message": "not_logged_in"}
        try:
            my = _run(self.api.my())
            # 直接走原始接口，才能拿到 trackCount（pycloudmusic 的 PlayList 没保存）
            data = _run(_post("/api/user/playlist", {
                "uid": getattr(my, "id", 0),
                "limit": 1000,
                "offset": 0,
                "includeVideo": True,
            }))
            result = []
            for pl in (data.get("playlist") or []):
                if pl.get("specialType") == 5:      # 「我喜欢的音乐」单独置顶，不重复
                    continue
                result.append({
                    "id": pl.get("id"),
                    "name": pl.get("name", ""),
                    "cover": pl.get("coverImgUrl", ""),
                    "count": pl.get("trackCount", 0),
                    "play_count": pl.get("playCount", 0),
                    "subscribed": bool(pl.get("subscribed")),
                })
            return {"ok": True, "playlists": result}
        except Exception as e:
            # 原始接口失败时退回 pycloudmusic 对象接口（拿不到曲目数）
            try:
                my = _run(self.api.my())
                playlists = list(_run(my.playlist()))
                result = [{
                    "id": pl.id,
                    "name": pl.name,
                    "cover": getattr(pl, "cover", ""),
                    "count": 0,
                    "play_count": getattr(pl, "play_count", 0),
                } for pl in playlists]
                return {"ok": True, "playlists": result}
            except Exception:
                return {"ok": False, "message": str(e)}

    def like_music(self):
        """「我喜欢的音乐」也是一个歌单。"""
        if self.api is None:
            return {"ok": False, "message": "not_logged_in"}
        try:
            my = _run(self.api.my())
            pl = _run(my.like_music())
            tracks = [_track_to_dict(t) for t in (pl.music_list or [])]
            return {"ok": True, "id": pl.id, "name": pl.name,
                    "cover": getattr(pl, "cover", ""), "tracks": tracks}
        except Exception as e:
            return {"ok": False, "message": str(e)}

    def playlist_detail(self, pid):
        try:
            pl = _run(self._api().playlist(pid))
            tracks = [_track_to_dict(t) for t in (pl.music_list or [])]
            return {"ok": True, "id": pl.id, "name": pl.name,
                    "cover": getattr(pl, "cover", ""), "tracks": tracks}
        except Exception as e:
            return {"ok": False, "message": str(e)}

    # ---------- 搜索 ----------
    def search(self, keyword, limit=50):
        try:
            data = _run(_post("/api/cloudsearch/pc", {
                "s": keyword, "type": "1", "offset": 0, "limit": limit, "total": True
            }))
            result = data.get("result") or {}
            songs = result.get("songs") or []
            return {"ok": True, "count": result.get("songCount", len(songs)),
                    "songs": [_track_to_dict(t) for t in songs]}
        except Exception as e:
            return {"ok": False, "message": str(e)}

    # ---------- 播放 / 歌词 ----------
    def song_url(self, song_id):
        """获取播放直链；无版权/VIP 受限时返回 None。"""
        try:
            data = _run(_post_url("https://interface3.music.163.com/api/song/enhance/player/url",
                                  {"ids": f'[{song_id}]', "br": 999000}))
            items = data.get("data") or []
            return items[0].get("url") if items else None
        except Exception:
            return None

    def song_lyric(self, song_id):
        try:
            data = _run(_post("/api/song/lyric",
                              {"id": int(song_id), "lv": -1, "kv": -1, "tv": -1}))
            return (data.get("lrc") or {}).get("lyric", "")
        except Exception:
            return ""

    @staticmethod
    def _url_suffix(url):
        try:
            ext = Path(urlparse(url).path).suffix.lower()
            if ext in (".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav"):
                return ext
        except Exception:
            pass
        return ".mp3"

    def download(self, song_id):
        """下载歌曲到缓存，返回本地路径（已缓存则直接返回）。

        缓存文件后缀跟随直链（mp3/flac/m4a…），交给 miniaudio 按内容解码。
        """
        try:
            song_id = int(song_id)
        except Exception:
            return None
        try:
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
            for old in _CACHE_DIR.glob(f"{song_id}.*"):
                if old.suffix.lower() in (".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav"):
                    if old.is_file() and old.stat().st_size > 1024:
                        return str(old)
            url = self.song_url(song_id)
            if not url:
                return None
            name = f"{song_id}{self._url_suffix(url)}"
            return _run(_aio_download(url, name, str(_CACHE_DIR)))
        except Exception:
            return None


netease = Netease()

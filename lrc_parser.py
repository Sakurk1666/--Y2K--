"""
LRC 歌词解析器（Python 版）。
解析标准 LRC 格式（[mm:ss.xx] 时间轴 + 正文），支持 UTF-8 / GBK 编码自动识别。
"""
import re
from pathlib import Path

TIME_TAG = re.compile(r"\[(\d{1,2}):(\d{1,2})(?:\.(\d{1,3}))?\]")


class LrcLine:
    def __init__(self, time, text):
        self.time = time
        self.text = text


class Lrc:
    def __init__(self):
        self.title = ""
        self.artist = ""
        self.album = ""
        self.lines = []
        self.raw_text = ""         # 原始歌词文本（无时间轴时用于整段显示）
        self.unsynced = False      # 无时间轴的内嵌纯文本歌词
        self.unsynced_lines = []   # 纯文本歌词按行拆分

    def line_at(self, time):
        current = None
        for line in self.lines:
            if line.time <= time:
                current = line
            else:
                break
        return current

    def line_index_at(self, time):
        idx = -1
        for i, line in enumerate(self.lines):
            if line.time <= time:
                idx = i
            else:
                break
        return idx


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("gbk")
        except UnicodeDecodeError:
            return data.decode("utf-8", errors="replace")


def parse_text(text: str) -> Lrc:
    """解析 LRC 文本（既用于 .lrc 文件，也用于内嵌歌词标签）。"""
    lrc = Lrc()
    lrc.raw_text = text or ""
    try:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("[ti:"):
                lrc.title = _tag_value(line, "ti")
                continue
            if line.startswith("[ar:"):
                lrc.artist = _tag_value(line, "ar")
                continue
            if line.startswith("[al:"):
                lrc.album = _tag_value(line, "al")
                continue
            if (line.startswith("[offset:") or line.startswith("[by:")
                    or line.startswith("[re:") or line.startswith("[ve:")):
                continue

            matches = list(TIME_TAG.finditer(line))
            if not matches:
                continue
            content = TIME_TAG.sub("", line).strip()
            for m in matches:
                mm = int(m.group(1))
                ss = int(m.group(2))
                frac = m.group(3)
                sec = mm * 60 + ss + (int(frac) / 1000.0 if frac else 0)
                lrc.lines.append(LrcLine(sec, content))
        lrc.lines.sort(key=lambda x: x.time)
    except Exception as e:
        print(f"[LRC解析失败] {e}", file=__import__("sys").stderr)
    return lrc


def parse(path) -> Lrc:
    try:
        raw = Path(path).read_bytes()
        text = _decode(raw)
        return parse_text(text)
    except Exception as e:
        print(f"[LRC读取失败] {path} -> {e}", file=__import__("sys").stderr)
    return Lrc()


def _tag_value(line: str, tag: str) -> str:
    idx = line.find(":")
    if idx < 0:
        return ""
    v = line[idx + 1:].strip()
    if v.endswith("]"):
        v = v[:-1]
    return v

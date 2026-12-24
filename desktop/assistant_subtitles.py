"""索引已连接素材旁的字幕文件，在本机查找带时间戳的片段。"""

from collections import defaultdict
from html import unescape
import json
import os
import re
import stat
from time import monotonic
import unicodedata
import uuid

from catalog_index import filter_query
from library_features import verify_asset_version


LIMIT = 8 << 20
TIMESTAMP = r"(?:(\d{1,4}):)?(\d{2}):(\d{2})[.,](\d{3})"
TIMING = re.compile(rf"^\s*{TIMESTAMP}\s+-->\s+{TIMESTAMP}(?:\s+.*)?$")
LANGUAGE = re.compile(r"\.(?:[a-z]{2,3})(?:-[a-z\d]{2,8})*$")
MARKUP = re.compile(r"<[^>\n]{1,300}>|\{\\[^}\n]{1,100}\}")


def normalized(text):
    return unicodedata.normalize("NFC", text).casefold()


def milliseconds(parts):
    hours, minutes, seconds, fraction = (int(part or 0) for part in parts)
    if minutes >= 60 or seconds >= 60:
        raise ValueError("字幕时间码无效")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + fraction


def parse_cues(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            text = raw.decode("gb18030")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n[ \t]*\n+", text):
        lines = block.splitlines()
        if not lines or lines[0].strip().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        for index, line in enumerate(lines[:2]):
            if (match := TIMING.fullmatch(line)) is None:
                continue
            try:
                start, end = milliseconds(match.groups()[:4]), milliseconds(match.groups()[4:])
            except ValueError:
                break
            caption = " ".join(unescape(MARKUP.sub("", " ".join(lines[index + 1:]))).split()).strip()
            if start < end and caption:
                yield start, end, caption[:2000]
            break


def version(row):
    return json.dumps([row["path"], row["size"], row["modified"], row["preview_identity"], row["source_identity"]],
                      ensure_ascii=False, separators=(",", ":"))


def read_subtitle(row):
    if row["size"] > LIMIT:
        raise ValueError("字幕超过可解析大小")
    verify_asset_version(row)
    descriptor = os.open(row["path"], os.O_RDONLY | getattr(os, "O_BINARY", 0) |
                         getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != row["size"] or before.st_mtime != row["modified"]:
            raise ValueError("字幕已变化")
        raw = stream.read(LIMIT + 1)
        if len(raw) != before.st_size or os.fstat(stream.fileno()).st_mtime_ns != before.st_mtime_ns:
            raise ValueError("字幕已变化")
    verify_asset_version(row)
    return list(parse_cues(raw))


def choose_media(subtitle, media_names):
    base = normalized(subtitle.rsplit(".", 1)[0])
    names = media_names["name"].get(base)
    if names is None:
        # 支持「原片.srt」「原片.mp4.srt」和带语言后缀的字幕。
        variants = [base]
        if (unlocalized := LANGUAGE.sub("", base)) != base:
            variants.append(unlocalized)
        for variant in variants:
            names = media_names["name"].get(variant) or media_names["stem"].get(variant)
            if names:
                break
    return names[0] if names is not None and len(names) == 1 else None


def search_subtitles(backend, query, keyword, stop, progress):
    where, args, _ = filter_query({key: [str(value)] for key, value in query.items()})
    folders_sql = """
        SELECT DISTINCT f.root,f.folder FROM files f WHERE {where} AND f.kind IN ('audio','video')
        AND EXISTS (SELECT 1 FROM files s WHERE s.root=f.root AND s.folder=f.folder AND s.missing=0 AND s.ext IN ('srt','vtt'))
    """.format(where=where)
    with backend.db() as db:
        db.execute("BEGIN")
        candidates = db.execute(f"""
            WITH folders AS MATERIALIZED ({folders_sql})
            SELECT x.*,stored.version AS cached_version FROM folders
            JOIN files x ON x.root=folders.root AND x.folder=folders.folder AND x.missing=0
            LEFT JOIN subtitle_index stored ON stored.subtitle=x.id
            WHERE x.kind IN ('audio','video') OR x.ext IN ('srt','vtt')
        """, args).fetchall()
        allowed = {row[0] for row in db.execute(f"""
            WITH folders AS MATERIALIZED ({folders_sql})
            SELECT f.id FROM folders JOIN files f ON f.root=folders.root AND f.folder=folders.folder
            WHERE {where} AND f.kind IN ('audio','video')
        """, [*args, *args])}

    media = defaultdict(lambda: {"name": defaultdict(list), "stem": defaultdict(list)})
    subtitles = []
    for row in candidates:
        if row["ext"] in {"srt", "vtt"}:
            subtitles.append(row)
        else:
            names = media[row["root"], row["folder"]]
            names["name"][normalized(row["name"])].append(row["id"])
            names["stem"][normalized(row["name"].rsplit(".", 1)[0])].append(row["id"])
    pairs = []
    for row in subtitles:
        target = choose_media(row["name"], media[row["root"], row["folder"]])
        if target in allowed:
            pairs.append((target, row))

    checked = []
    skipped = 0
    note_at = 0.0
    for index, (asset, subtitle) in enumerate(pairs):
        if stop():
            break
        if (now := monotonic()) - note_at >= 0.5:
            note_at = now
            progress(f"正在读取字幕 · {index:,} / {len(pairs):,} 个")
        current = version(subtitle)
        if current != subtitle["cached_version"]:
            try:
                cues = read_subtitle(subtitle)
            except (OSError, ValueError):
                skipped += 1
                continue
            with backend.db() as db:
                db.execute("DELETE FROM subtitle_cues WHERE subtitle=?", (subtitle["id"],))
                db.executemany("INSERT INTO subtitle_cues(subtitle,start_ms,end_ms,caption,search_text) VALUES(?,?,?,?,?)",
                               ((subtitle["id"], start, end, text, normalized(text)) for start, end, text in cues))
                db.execute("INSERT OR REPLACE INTO subtitle_index VALUES(?,?)", (subtitle["id"], current))
        checked.append((asset, subtitle["id"], subtitle["preview_identity"], subtitle["modified"], subtitle["path"]))

    identifier = uuid.uuid4().hex
    term = normalized(keyword.strip())
    fts = len(term) >= 3
    source = "subtitle_fts JOIN subtitle_cues cue ON cue.id=subtitle_fts.rowid" if fts else "subtitle_cues cue"
    predicate = "subtitle_fts MATCH ?" if fts else "instr(cue.search_text,?)>0"
    argument = '"' + term.replace('"', '""') + '"' if fts else term
    with backend.db() as db:
        db.execute("""CREATE TEMP TABLE matching_subtitles(asset INTEGER,subtitle INTEGER PRIMARY KEY,
                      identity TEXT,modified REAL,path TEXT) WITHOUT ROWID""")
        db.executemany("INSERT INTO matching_subtitles VALUES(?,?,?,?,?)", checked)
        db.execute(f"""
            INSERT INTO subtitle_hits(scan,ordinal,asset,identity,subtitle,subtitle_identity,subtitle_modified,
                                      subtitle_path,start_ms,end_ms,caption)
            SELECT ?,ROW_NUMBER() OVER (ORDER BY f.name_key,f.id,cue.start_ms,cue.end_ms,cue.id),
                   f.id,f.preview_identity,p.subtitle,p.identity,p.modified,p.path,cue.start_ms,cue.end_ms,cue.caption
            FROM {source}
            JOIN matching_subtitles p ON p.subtitle=cue.subtitle
            JOIN files f ON f.id=p.asset AND f.missing=0
            WHERE {predicate}
        """, (identifier, argument))
    return identifier, skipped, len(pairs)


def read_hits(backend, identifier, offset, limit=10):
    match = """FROM subtitle_hits h
        JOIN files f ON f.id=h.asset AND f.missing=0 AND f.preview_identity IS h.identity
        JOIN files s ON s.id=h.subtitle AND s.missing=0 AND s.path=h.subtitle_path
          AND s.preview_identity IS h.subtitle_identity AND s.modified IS h.subtitle_modified
        WHERE h.scan=?"""
    with backend.db() as db:
        total = db.execute("SELECT COUNT(*) " + match, (identifier,)).fetchone()[0]
        rows = db.execute("""SELECT f.id,f.path,f.name,f.kind,f.preview_identity,h.ordinal AS clip_id,
                             h.start_ms,h.end_ms,h.caption """ + match + " ORDER BY h.ordinal LIMIT ? OFFSET ?",
                          (identifier, limit, offset)).fetchall()
    return {"total": total, "offset": offset, "sample": [dict(row) for row in rows]}

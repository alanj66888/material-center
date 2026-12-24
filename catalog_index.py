"""Local-only catalog snapshots, indexed filtering, and bounded result pages."""

from array import array
from collections import OrderedDict
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata
import uuid

from design_previews import bind_project_previews
from library_features import labels
from media_colors import parse_colors
from media_dimensions import DIMENSION_FIELDS, parse_dimension, validate_dimensions


CATALOG_INSERT_TRIGGER = """CREATE TRIGGER IF NOT EXISTS catalog_insert AFTER INSERT ON files BEGIN
    UPDATE files SET name_key=catalog_name_key(NEW.name) WHERE id=NEW.id AND NEW.name_key='';
    INSERT OR IGNORE INTO file_tags SELECT NEW.id,value FROM json_each(catalog_tags(NEW.tags)) WHERE NEW.tags!='';
    INSERT INTO file_search(rowid,name,path,tags) VALUES(NEW.id,NEW.name,NEW.path,NEW.tags);
END"""


@lru_cache(maxsize=8192)
def phrase_pinyin(phrase):
    from pypinyin import lazy_pinyin

    return "".join(lazy_pinyin(phrase))


@lru_cache(maxsize=8192)
def name_key(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    if re.search("[\u3400-\u9fff]", value):
        try:
            from pypinyin.constants import RE_HANS
            from pypinyin.utils import simple_seg

            # 同一项目常有一组带不同流水号的素材。按拼音库自己的分段复用连续中文词组。
            value = "".join(phrase_pinyin(part) if RE_HANS.match(part) else part for part in simple_seg(value))
        except ImportError:
            pass
    return re.sub(
        r"\d+",
        lambda match: (
            "\x01"
            + str(len(match[0].lstrip("0") or "0")).zfill(8)
            + (match[0].lstrip("0") or "0")
            + "\x01"
        ),
        value,
    )


def configure(connection):
    connection.create_function("catalog_name_key", 1, name_key, deterministic=True)
    connection.create_function(
        "catalog_tags",
        1,
        lambda value: json.dumps(labels(value), ensure_ascii=False),
        deterministic=True,
    )


def initialize(connection):
    configure(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(files)")}
    if "name_key" not in columns:
        connection.execute(
            "ALTER TABLE files ADD COLUMN name_key TEXT NOT NULL DEFAULT ''"
        )
    connection.executescript(
        """
      CREATE TABLE IF NOT EXISTS catalog_schema(version INTEGER PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS file_tags(file_id INTEGER NOT NULL,tag TEXT NOT NULL,PRIMARY KEY(file_id,tag));
      CREATE TABLE IF NOT EXISTS file_color_analysis(file_id INTEGER PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS file_colors(
        file_id INTEGER NOT NULL, family TEXT NOT NULL, PRIMARY KEY(file_id,family)
      ) WITHOUT ROWID;
      CREATE INDEX IF NOT EXISTS idx_file_colors_family ON file_colors(family,file_id);
      CREATE TABLE IF NOT EXISTS file_dimensions(
        file_id INTEGER PRIMARY KEY, width INTEGER, height INTEGER,
        shape TEXT AS (CASE WHEN width>height THEN 'landscape' WHEN width<height THEN 'portrait'
                           WHEN width=height THEN 'square' END)
      );
      CREATE INDEX IF NOT EXISTS idx_file_dimensions_shape ON file_dimensions(shape);
      CREATE INDEX IF NOT EXISTS idx_file_dimensions_width ON file_dimensions(width);
      CREATE INDEX IF NOT EXISTS idx_file_dimensions_height ON file_dimensions(height);
      CREATE TRIGGER IF NOT EXISTS catalog_dimensions_delete AFTER DELETE ON files BEGIN
        DELETE FROM file_dimensions WHERE file_id=OLD.id;
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_dimensions_version AFTER UPDATE OF size,modified,preview_identity,path,kind ON files
      WHEN NEW.size IS NOT OLD.size OR NEW.modified IS NOT OLD.modified OR NEW.kind IS NOT OLD.kind
           OR COALESCE(NEW.preview_identity,NEW.path) IS NOT COALESCE(OLD.preview_identity,OLD.path)
      BEGIN
        DELETE FROM file_dimensions WHERE file_id=OLD.id;
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_colors_delete AFTER DELETE ON files BEGIN
        DELETE FROM file_colors WHERE file_id=OLD.id;
        DELETE FROM file_color_analysis WHERE file_id=OLD.id;
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_colors_version AFTER UPDATE OF size,modified,preview_identity,path,kind ON files
      WHEN NEW.size IS NOT OLD.size OR NEW.modified IS NOT OLD.modified OR NEW.kind IS NOT OLD.kind
           OR COALESCE(NEW.preview_identity,NEW.path) IS NOT COALESCE(OLD.preview_identity,OLD.path)
      BEGIN
        DELETE FROM file_colors WHERE file_id=OLD.id;
        DELETE FROM file_color_analysis WHERE file_id=OLD.id;
      END;
      CREATE INDEX IF NOT EXISTS idx_file_tags_tag ON file_tags(tag,file_id);
      CREATE INDEX IF NOT EXISTS idx_files_scope_modified ON files(root,folder,modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_root_modified ON files(root,modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_modified ON files(modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_ext_modified ON files(ext,modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_favorite_modified ON files(favorite,modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_rating_modified ON files(rating,modified DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_root_name ON files(root,name_key,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_name ON files(name_key,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_scope_name ON files(root,folder,name_key,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_size ON files(size DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_root_size ON files(root,size DESC,id) WHERE missing=0;
      CREATE INDEX IF NOT EXISTS idx_files_scope_size ON files(root,folder,size DESC,id) WHERE missing=0;
      CREATE VIRTUAL TABLE IF NOT EXISTS file_search USING fts5(name,path,tags,content='files',content_rowid='id',tokenize='trigram');
      CREATE TRIGGER IF NOT EXISTS catalog_name AFTER UPDATE OF name ON files WHEN NEW.name!=OLD.name BEGIN
        UPDATE files SET name_key=catalog_name_key(NEW.name) WHERE id=NEW.id;
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_tags_update AFTER UPDATE OF tags ON files WHEN NEW.tags!=OLD.tags BEGIN
        DELETE FROM file_tags WHERE file_id=NEW.id;
        INSERT OR IGNORE INTO file_tags SELECT NEW.id,value FROM json_each(catalog_tags(NEW.tags));
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_search_update AFTER UPDATE OF name,path,tags ON files
      WHEN NEW.name!=OLD.name OR NEW.path!=OLD.path OR NEW.tags!=OLD.tags BEGIN
        INSERT INTO file_search(file_search,rowid,name,path,tags) VALUES('delete',OLD.id,OLD.name,OLD.path,OLD.tags);
        INSERT INTO file_search(rowid,name,path,tags) VALUES(NEW.id,NEW.name,NEW.path,NEW.tags);
      END;
      CREATE TRIGGER IF NOT EXISTS catalog_delete AFTER DELETE ON files BEGIN
        DELETE FROM file_tags WHERE file_id=OLD.id;
        INSERT INTO file_search(file_search,rowid,name,path,tags) VALUES('delete',OLD.id,OLD.name,OLD.path,OLD.tags);
      END;
    """
    )
    if not has_totals(connection, 7):
        connection.execute("BEGIN IMMEDIATE")
        if not has_totals(connection, 7):
            # 扫描已为新素材准备排序键。回收站还原等写入仍可由触发器补齐。
            connection.execute("DROP TRIGGER IF EXISTS catalog_insert")
            connection.execute(CATALOG_INSERT_TRIGGER)
            connection.execute("INSERT INTO catalog_schema VALUES(7)")
    else:
        connection.execute(CATALOG_INSERT_TRIGGER)
    if not connection.execute(
        "SELECT 1 FROM catalog_schema WHERE version=1"
    ).fetchone():
        connection.execute("UPDATE files SET name_key=catalog_name_key(name)")
        connection.execute(
            "INSERT OR IGNORE INTO file_tags SELECT f.id,j.value FROM files f,json_each(catalog_tags(f.tags)) j WHERE f.tags!=''"
        )
        connection.execute("INSERT INTO file_search(file_search) VALUES('rebuild')")
        connection.execute("INSERT INTO catalog_schema VALUES(1)")

    initialize_totals(connection)
    initialize_revisions(connection)
    # 批量标签会反复写入同一全文索引，适度增加自动合并批量以减少重复写入。
    if not has_totals(connection, 6):
        connection.execute("BEGIN IMMEDIATE")
        if not has_totals(connection, 6):
            connection.execute("INSERT INTO file_search(file_search,rank) VALUES('automerge',12)")
            connection.execute("INSERT INTO catalog_schema VALUES(6)")


def initialize_revisions(connection):
    # 缩略图分析单独合并版本，避免普通浏览把后台缓存写入当作素材变动。
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_revisions(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            browse INTEGER NOT NULL, colors INTEGER NOT NULL, dimensions INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO catalog_revisions VALUES(1,0,0,0);
    """)
    for table, field, columns in (
        ("roots", "browse", "id path smb_address smb_location"),
        ("directories", "browse", "root folder"),
        ("shared_roots", "browse", "root enabled error"),
        ("files", "browse", "id root path name name_key folder ext kind size modified favorite tags missing rating preview_identity source_identity"),
        ("file_colors", "colors", "file_id family"),
        ("file_dimensions", "dimensions", "file_id width height"),
    ):
        fields = columns.split()
        changed = " OR ".join(f"NEW.{name} IS NOT OLD.{name}" for name in fields)
        events = (("insert", "", ""), ("delete", "", ""), ("update", " OF " + ",".join(fields), " WHEN " + changed))
        for action, of, condition in events:
            connection.execute(
                f"CREATE TRIGGER IF NOT EXISTS catalog_revision_{table}_{action} AFTER {action}{of} "
                f"ON {table}{condition} BEGIN UPDATE catalog_revisions SET {field}={field}+1; END"
            )


def initialize_totals(connection):
    # 统计与索引同事务提交；读取首屏不遍历素材和标签明细。
    schema = """
      CREATE TABLE IF NOT EXISTS catalog_folder_totals(
        root INTEGER NOT NULL, folder TEXT NOT NULL, count INTEGER NOT NULL,
        size INTEGER NOT NULL, favorites INTEGER NOT NULL, PRIMARY KEY(root,folder)
      ) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS catalog_tag_totals(
        tag TEXT PRIMARY KEY, count INTEGER NOT NULL
      ) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS catalog_kind_totals(
        root INTEGER NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL,
        size INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(root,kind)
      ) WITHOUT ROWID;
    """
    folder_fields = "root,folder,missing,size,favorite"
    tag_fields = "tags,missing"
    kind_fields = "root,kind,missing,size"
    folder_changed = " OR ".join(
        f"NEW.{name} IS NOT OLD.{name}" for name in folder_fields.split(",")
    )
    tag_changed = "NEW.tags IS NOT OLD.tags OR NEW.missing IS NOT OLD.missing"
    kind_changed = " OR ".join(
        f"NEW.{name} IS NOT OLD.{name}" for name in kind_fields.split(",")
    )

    def folders(row, step):
        return f"""
          INSERT INTO catalog_folder_totals
          SELECT {row}.root,COALESCE({row}.folder,'.'),{step},
                 {step}*COALESCE({row}.size,0),{step}*COALESCE({row}.favorite,0)
          WHERE {row}.missing=0 AND {row}.root IS NOT NULL
          ON CONFLICT(root,folder) DO UPDATE SET count=count+excluded.count,
            size=size+excluded.size,favorites=favorites+excluded.favorites;
          DELETE FROM catalog_folder_totals
          WHERE root={row}.root AND folder=COALESCE({row}.folder,'.') AND count=0;
        """

    def tags(row, step):
        return f"""
          INSERT INTO catalog_tag_totals
          SELECT value,{step} FROM json_each(catalog_tags({row}.tags))
          WHERE {row}.missing=0 AND COALESCE({row}.tags,'')!=''
          ON CONFLICT(tag) DO UPDATE SET count=count+excluded.count;
          DELETE FROM catalog_tag_totals WHERE count=0
            AND tag IN (SELECT value FROM json_each(catalog_tags({row}.tags)));
        """

    def kinds(row, step):
        return f"""
          INSERT INTO catalog_kind_totals(root,kind,count,size)
          SELECT {row}.root,{row}.kind,{step},{step}*COALESCE({row}.size,0)
          WHERE {row}.missing=0 AND {row}.root IS NOT NULL AND {row}.kind IS NOT NULL
          ON CONFLICT(root,kind) DO UPDATE SET count=count+excluded.count,size=size+excluded.size;
          DELETE FROM catalog_kind_totals WHERE root={row}.root AND kind={row}.kind AND count=0;
        """

    kind_triggers = {}
    for name, fields, changed, sql in (
        ("folder", folder_fields, folder_changed, folders),
        ("tag", tag_fields, tag_changed, tags),
        ("kind", kind_fields, kind_changed, kinds),
    ):
        if name == "tag":
            # 扫描插入的是无标签素材，不需要解析两次空标签。
            inserted = " AND COALESCE(NEW.tags,'')!=''"
            deleted = " AND COALESCE(OLD.tags,'')!=''"
            changed = f"({changed}) AND (COALESCE(NEW.tags,'')!='' OR COALESCE(OLD.tags,'')!='')"
        else:
            inserted = deleted = ""
        for op, event, body in (
            ("insert", "INSERT ON files WHEN NEW.missing=0" + inserted, sql("NEW", 1)),
            ("delete", "DELETE ON files WHEN OLD.missing=0" + deleted, sql("OLD", -1)),
            (
                "update",
                f"UPDATE OF {fields} ON files WHEN {changed}",
                sql("OLD", -1) + sql("NEW", 1),
            ),
        ):
            trigger = f"catalog_{name}_totals_{op}"
            statement = f"""
              CREATE TRIGGER IF NOT EXISTS {trigger}
              AFTER {event} BEGIN {body} END;
            """
            if name == "kind":
                kind_triggers[trigger] = statement
            else:
                schema += statement
    connection.executescript(schema)
    if all(has_totals(connection, version) for version in (2, 5)):
        return
    connection.execute("BEGIN IMMEDIATE")
    if not has_totals(connection, 2):
        connection.execute("DELETE FROM catalog_folder_totals")
        connection.execute("DELETE FROM catalog_tag_totals")
        connection.execute(
            """INSERT INTO catalog_folder_totals
               SELECT root,COALESCE(folder,'.'),COUNT(*),COALESCE(SUM(size),0),
                      COALESCE(SUM(favorite),0)
               FROM files WHERE missing=0 AND root IS NOT NULL GROUP BY root,COALESCE(folder,'.')"""
        )
        connection.execute(
            """INSERT INTO catalog_tag_totals
               SELECT t.tag,COUNT(*) FROM files f CROSS JOIN file_tags t ON t.file_id=f.id
               WHERE f.missing=0 GROUP BY t.tag"""
        )
        connection.execute("INSERT INTO catalog_schema VALUES(2)")
    if not has_totals(connection, 5):
        if not any(row[1] == "size" for row in connection.execute("PRAGMA table_info(catalog_kind_totals)")):
            connection.execute("ALTER TABLE catalog_kind_totals ADD COLUMN size INTEGER NOT NULL DEFAULT 0")
        for trigger, statement in kind_triggers.items():
            connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            connection.execute(statement)
        connection.execute("DELETE FROM catalog_kind_totals")
        connection.execute(
            """INSERT INTO catalog_kind_totals(root,kind,count,size)
               SELECT root,kind,COUNT(*),COALESCE(SUM(size),0) FROM files
               WHERE missing=0 AND root IS NOT NULL AND kind IS NOT NULL GROUP BY root,kind"""
        )
        # 深页先按分类索引找 ID；根目录也在索引内，跳过离线库时无需回表。
        connection.execute("DROP INDEX IF EXISTS idx_files_kind_modified")
        for suffix, order in (("modified", "modified DESC"), ("name", "name_key"), ("size", "size DESC")):
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS idx_files_kind_{suffix} ON files(kind,{order},id,root) WHERE missing=0"
            )
        connection.execute("INSERT OR IGNORE INTO catalog_schema VALUES(4),(5)")


def has_totals(connection, version):
    return connection.execute("SELECT 1 FROM catalog_schema WHERE version=?", (version,)).fetchone() is not None


def catalog_sort(sort):
    return {"name": ("name_key", False), "size": ("size", True)}.get(
        sort, ("modified", True)
    )


COLOR_FILTER = "f.id IN (SELECT file_id FROM file_colors WHERE family IN ("
DIMENSION_FILTER = "f.id IN (SELECT file_id FROM file_dimensions WHERE "
SHORT_TEXT_FILTER = "(f.name LIKE ? ESCAPE '\\' OR f.path LIKE ? ESCAPE '\\' OR f.tags LIKE ? ESCAPE '\\')"
SHORT_RESULT_LIMIT = 131_072
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def search_terms(search):
    # 粘贴的绝对路径可能含空格，应按完整路径查找。
    if re.match(r"^(?:[A-Za-z]:[\\/]|\\\\|/)", search):
        return [search]
    return list(dict.fromkeys(
        word for match in re.finditer(r'"([^"]*)"|“([^”]*)”|(\S+)', search)
        if (word := next(value for value in match.groups() if value is not None).strip())
    ))


def relevance_order(parameters):
    if parameters.get("sort", [""])[0] != "relevance":
        return None
    search = next((layer["search"].strip() for layer in reversed(refinements(parameters))
                   if layer.get("search", "").strip()), parameters.get("search", [""])[0].strip())
    terms = search_terms(search)
    if not terms:
        return None
    filename = " ".join(terms)
    exact = "(f.name=? COLLATE NOCASE OR f.name=(? || '.' || ltrim(f.ext,'.')) COLLATE NOCASE)"
    name_hit = "(instr(lower(f.name),?)>0)"
    tag_hit = "(instr(lower(COALESCE(f.tags,'')),?)>0)"
    folded = tuple(term.translate(ASCII_LOWER) for term in terms)
    if len(terms) == 1:
        priority = f"CASE WHEN {exact} THEN 3 WHEN {name_hit} THEN 2 WHEN {tag_hit} THEN 1 ELSE 0 END"
        return priority + " DESC,f.modified DESC,f.id", (filename, filename, *folded, *folded)
    names = "+".join(name_hit for _ in terms)
    tags = "+".join(tag_hit for _ in terms)
    # 文件名完全匹配优先，再比较文件名和标签各命中了几个词。最后用 ID 固定并列项顺序。
    return f"{exact} DESC,({names}) DESC,({tags}) DESC,f.modified DESC,f.id", (filename, filename, *folded, *folded)


REFINEMENT_FIELDS = {
    "view", "kind", "tag", "search", "colors", "rating", "shape", *DIMENSION_FIELDS,
    "extensions", "min_size", "max_size", "modified_after", "modified_before",
}


def refinements(parameters):
    raw = parameters.get("refine", [""])[0]
    if not raw:
        return []
    if len(raw) > 32768:
        raise ValueError("筛选条件过长")
    try:
        clauses = json.loads(raw)
    except ValueError:
        raise ValueError("结果筛选无效") from None
    if not isinstance(clauses, list) or len(clauses) > 40 or any(
        not isinstance(clause, dict) or any(key not in REFINEMENT_FIELDS or not isinstance(value, str)
                                            for key, value in clause.items()) for clause in clauses
    ):
        raise ValueError("结果筛选无效")
    return clauses


def filter_query(parameters):
    where, arguments, order = filter_scope(parameters)
    for clause in refinements(parameters):
        values = {key: [value] for key, value in clause.items()} | {"recursive": ["1"]}
        added, parameters_for_clause, _ = filter_scope(values)
        if predicates := added.removeprefix("f.missing=0").removeprefix(" AND "):
            where += " AND " + predicates
            arguments.extend(parameters_for_clause)
    return where, arguments, order


RECURSIVE_FOLDER = "(f.folder=? OR (f.folder>=? AND f.folder<?))"


def filter_scope(parameters):
    def value(name, default=""):
        return parameters.get(name, [default])[0]

    where = ["f.missing=0"]
    arguments = []
    duplicate_scan = value("duplicate_scan")
    if duplicate_scan:
        if not re.fullmatch(r"[0-9a-f]{32}", duplicate_scan):
            raise ValueError("重复素材结果编号无效")
        where.append("""f.id IN (SELECT asset FROM (
                           SELECT d.asset,COUNT(*) OVER (PARTITION BY d.group_no) AS copies
                           FROM duplicate_members d JOIN files matched ON matched.id=d.asset
                           WHERE d.scan=? AND matched.missing=0 AND d.path=matched.path AND d.size=matched.size
                           AND d.modified IS matched.modified AND d.identity IS matched.preview_identity
                         ) WHERE copies>1)""")
        arguments.append(duplicate_scan)
    transcript_scan = value("transcript_scan")
    if transcript_scan:
        if not re.fullmatch(r"[0-9a-f]{32}", transcript_scan):
            raise ValueError("台词结果编号无效")
        where.append("""f.id IN (SELECT DISTINCT h.asset FROM subtitle_hits h
                         JOIN files s ON s.id=h.subtitle AND s.missing=0 AND s.path=h.subtitle_path
                           AND s.preview_identity IS h.subtitle_identity AND s.modified IS h.subtitle_modified
                         JOIN files m ON m.id=h.asset AND m.preview_identity IS h.identity WHERE h.scan=?)""")
        arguments.append(transcript_scan)
    requested_ids = value("asset_ids", None)
    if requested_ids is not None:
        if len(requested_ids) > 100001:
            raise ValueError("所选素材数量超出范围")
        try:
            ids = json.loads(requested_ids)
        except ValueError:
            raise ValueError("所选素材范围无效") from None
        if not isinstance(ids, list) or len(ids) > 5000 or any(type(item) is not int or not 0 < item < 2**63 for item in ids):
            raise ValueError("所选素材范围无效")
        where.append("f.id IN (SELECT value FROM json_each(?))")
        arguments.append(requested_ids)
    root = value("root")
    folder = value("folder")
    recursive = value("recursive") == "1"
    view = value("view", "all")
    kind = value("kind", "all")
    tag = value("tag")
    search = value("search").strip()
    colors = parse_colors(value("colors"))
    rating = value("rating")
    if rating and not re.fullmatch(r"(?:[0-5]|[1-5]\+)", rating):
        raise ValueError("评分筛选无效")
    shape = value("shape")
    dimensions = tuple(parse_dimension(value(name)) for name in DIMENSION_FIELDS)
    validate_dimensions(shape, dimensions)
    extensions = sorted(
        {
            part.strip().removeprefix(".").lower()
            for part in value("extensions").split(",")
            if part.strip()
        }
    )
    if len(extensions) > 24 or any(
        not re.fullmatch(r"[a-z0-9][a-z0-9_+-]{0,31}", ext) for ext in extensions
    ):
        raise ValueError("扩展名筛选无效")
    bounds = [
        ("min_size", "f.size>=", False),
        ("max_size", "f.size<=", False),
        ("modified_after", "f.modified>=", True),
        ("modified_before", "f.modified<", True),
    ]
    limits = {}
    for name, _, date in bounds:
        raw = value(name)
        if not raw:
            continue
        if not re.fullmatch(r"-?[0-9]{1,19}" if date else r"[0-9]{1,19}", raw):
            raise ValueError("大小或修改时间筛选无效")
        number = int(raw)
        if not -(2**63) <= number < 2**63:
            raise ValueError("大小或修改时间筛选超出范围")
        limits[name] = number
    if limits.get("min_size", 0) > limits.get("max_size", 2**63 - 1) or (
        "modified_after" in limits
        and "modified_before" in limits
        and limits["modified_after"] >= limits["modified_before"]
    ):
        raise ValueError("筛选的起始范围不能超过结束范围")
    if root:
        where.append("f.root=?")
        arguments.append(int(root))
        if not recursive:
            where.append("f.folder=?")
            arguments.append(folder or ".")
        elif folder:
            # 文件夹键使用二进制排序，斜杠到 0 的区间仅包含该目录的后代。
            where.append(RECURSIVE_FOLDER)
            arguments.extend([folder, folder + "/", folder + "0"])
    elif (
        not recursive
        and view == "all"
        and kind == "all"
        and not (tag or search or extensions or colors or limits or shape or any(dimensions) or rating or duplicate_scan or transcript_scan)
    ):
        where.append("0")  # The library homepage shows connected folders.
    allowed = value("available_roots", None)
    if not root and allowed is not None:
        entries = allowed.split(",") if allowed else []
        if len(entries) > 1024 or any(
            not re.fullmatch("[0-9]{1,18}", entry) for entry in entries
        ):
            raise ValueError("可用素材库范围无效")
        identifiers = sorted({int(entry) for entry in entries})
        if len(identifiers) == 1:
            where.append("f.root=?")
            arguments.extend(identifiers)
        elif identifiers:
            where.append("f.root IN (" + ",".join("?" for _ in identifiers) + ")")
            arguments.extend(identifiers)
        else:
            where.append("0")
    if view == "favorite":
        where.append("f.favorite=1")
    elif view in {"video", "image", "audio"}:
        where.append("f.kind=?")
        arguments.append(view)
    if kind != "all":
        where.append("f.kind=?")
        arguments.append(kind)
    if extensions:
        where.append("f.ext IN (" + ",".join("?" for _ in extensions) + ")")
        arguments.extend(extensions)
    if colors:
        slots = ",".join("?" for _ in colors)
        where.append(COLOR_FILTER + slots + "))")
        arguments.extend(colors)
    if rating:
        where.append("f.rating>=?" if rating.endswith("+") else "f.rating=?")
        arguments.append(int(rating[0]))
    if shape or any(dimensions):
        predicates = []
        if shape:
            predicates.append("shape=?")
            arguments.append(shape)
        for predicate, dimension in zip(("width>=?", "width<=?", "height>=?", "height<=?"), dimensions):
            if dimension is not None:
                predicates.append(predicate)
                arguments.append(dimension)
        where.append(DIMENSION_FILTER + " AND ".join(predicates) + ")")
    for name, predicate, _ in bounds:
        if name in limits:
            where.append(predicate + "?")
            arguments.append(limits[name])
    if tag:
        where.append("f.id IN (SELECT file_id FROM file_tags WHERE tag=?)")
        arguments.append(tag)
    if search:
        terms = search_terms(search) or [search]
        phrases = ['"' + term.replace('"', '""') + '"' for term in terms if len(term) >= 3]
        if phrases:
            where.append("f.id IN (SELECT rowid FROM file_search WHERE file_search MATCH ?)")
            arguments.append(" AND ".join(phrases))
        for term in terms:
            if len(term) < 3:
                where.append(SHORT_TEXT_FILTER)
                arguments.extend(["%" + escape_like(term) + "%"] * 3)
    column, descending = catalog_sort(value("sort"))
    order = f"f.{column}{' DESC' if descending else ''},f.id"
    return " AND ".join(where), arguments, order


def escape_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


ROOT_PREDICATE = r"f\.root(?:=\?| IN \(\?(?:,\?)*\))"
FOLDER_TOTAL_SCOPE = re.compile(rf"{ROOT_PREDICATE}(?: AND (?:f\.folder=\?|{re.escape(RECURSIVE_FOLDER)}))?")
KIND_TOTAL_SCOPE = re.compile(rf"(?:(?P<roots>{ROOT_PREDICATE}) AND )?f\.kind=\?(?: AND f\.kind=\?)?")


def query_counts(connection, where, args):
    predicates = where.removeprefix("f.missing=0").removeprefix(" AND ")
    if predicates == "0" or predicates.startswith("0 AND "):
        return (0, 0)
    if not predicates or FOLDER_TOTAL_SCOPE.fullmatch(predicates):
        return connection.execute(
            "SELECT COALESCE(SUM(count),0),COALESCE(SUM(size),0) FROM catalog_folder_totals"
            + (" WHERE " + predicates.replace("f.", "") if predicates else ""),
            args,
        ).fetchone()
    if match := KIND_TOTAL_SCOPE.fullmatch(predicates):
        count, size = connection.execute(
            "SELECT COALESCE(SUM(count),0),COALESCE(SUM(size),0) FROM catalog_kind_totals WHERE "
            + predicates.replace("f.", ""), args,
        ).fetchone()
        if match["roots"] is None:
            # 只寻找旧索引里没有根目录的行，避免再遍历整个分类来兼容这些记录。
            extra_count, extra_size = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(size),0) FROM files f INDEXED BY idx_files_root_modified "
                "WHERE f.root IS NULL AND " + where,
                args,
            ).fetchone()
            count += extra_count
            size += extra_size
        return (count, size)
    # 搜索、标签、扩展名等组合继续按完整条件统计。
    return connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(f.size),0) FROM files f WHERE " + where, args
    ).fetchone()


class CatalogChanged(ValueError):
    pass


class CatalogReader:
    """A persistent read connection detects commits from every writer/process via data_version."""

    def __init__(self):
        self.lock = threading.RLock()
        self.connection = None
        self.identity = None
        self.version = None
        self.summary = None
        self.revisions = None
        self.counts = OrderedDict()
        self.search_results = OrderedDict()
        self.epoch = uuid.uuid4().hex[:12]

    def connect(self, data):
        path = Path(data) / "library.sqlite3"
        identity = (str(path.resolve()), path.stat().st_ino)
        if self.identity != identity:
            if self.connection:
                self.connection.close()
            self.connection = sqlite3.connect(path, check_same_thread=False, timeout=5)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA query_only=ON")
            # 为长寿命的浏览连接保留排序索引页。SQLite 按需分配这段缓存。
            self.connection.execute("PRAGMA cache_size=-8192")
            self.identity = identity
            self.version = None
            self.revisions = None
            self.summary = None
            self.counts.clear()
            self.search_results.clear()
            self.epoch = uuid.uuid4().hex[:12]
        version = self.connection.execute("PRAGMA data_version").fetchone()[0]
        if version != self.version:
            self.version = version
        return self.connection

    def transaction(self, data):
        c = self.connect(data)
        c.execute("BEGIN")
        self.version = c.execute("PRAGMA data_version").fetchone()[0]
        current = tuple(c.execute("SELECT browse,colors,dimensions FROM catalog_revisions WHERE singleton=1").fetchone())
        if self.revisions is None or current[0] != self.revisions[0]:
            self.summary = None
            self.counts.clear()
            self.search_results.clear()
        self.revisions = current
        return c

    def revision(self):
        return self.epoch + "-" + str(self.version)

    def browse_revisions(self):
        browse, colors, dimensions = self.revisions
        base = f"{self.epoch}-b{browse}"
        return {
            "items": base, "colors": f"{base}-c{colors}", "dimensions": f"{base}-d{dimensions}",
            "visual": f"{base}-c{colors}-d{dimensions}",
        }

    def query_revision(self, parameters, *, scoped=False):
        if not scoped and parameters.get("snapshot") != ["browse"]:
            return self.revision()
        colors = any(parameters.get("colors", ()))
        dimensions = any(any(parameters.get(field, ())) for field in ("shape", *DIMENSION_FIELDS))
        for clause in refinements(parameters):
            colors = colors or bool(clause.get("colors"))
            dimensions = dimensions or any(clause.get(field) for field in ("shape", *DIMENSION_FIELDS))
        key = "visual" if colors and dimensions else "colors" if colors else "dimensions" if dimensions else "items"
        return self.browse_revisions()[key]

    def catalog(self, data):
        with self.lock:
            c = self.transaction(data)
            try:
                if self.summary is None:
                    roots = [
                        dict(row)
                        for row in c.execute(
                            """SELECT r.*,COALESCE(s.enabled,0) AS shared_tags,COALESCE(s.error,'') AS sync_error
                      FROM roots r LEFT JOIN shared_roots s ON s.root=r.id"""
                        )
                    ]
                    counts = {}
                    sizes = {}
                    total = favorites = total_size = 0
                    for row in c.execute("SELECT * FROM catalog_folder_totals"):
                        total += row["count"]
                        favorites += row["favorites"]
                        total_size += row["size"]
                        parts = row["folder"].split("/") if row["folder"] != "." else []
                        ancestors = ["."] + [
                            "/".join(parts[:i]) for i in range(1, len(parts) + 1)
                        ]
                        for folder in ancestors:
                            key = (row["root"], folder)
                            counts[key] = counts.get(key, 0) + row["count"]
                            sizes[key] = sizes.get(key, 0) + row["size"]
                    directories = [
                        {
                            **dict(row),
                            "count": counts.get((row["root"], row["folder"]), 0),
                            "size": sizes.get((row["root"], row["folder"]), 0),
                        }
                        for row in c.execute("SELECT root,folder FROM directories")
                    ]
                    kind_counts = {}
                    kinds_by_root = {}
                    for row in c.execute("SELECT root,kind,count FROM catalog_kind_totals"):
                        kinds_by_root.setdefault(row["root"], {})[row["kind"]] = row["count"]
                        kind_counts[row["kind"]] = kind_counts.get(row["kind"], 0) + row["count"]
                    for root in roots:
                        root.update(
                            count=counts.get((root["id"], "."), 0),
                            size=sizes.get((root["id"], "."), 0),
                            kind_counts=kinds_by_root.get(root["id"], {}),
                        )
                    tags = [
                        dict(row)
                        for row in c.execute(
                            "SELECT tag,count FROM catalog_tag_totals ORDER BY tag"
                        )
                    ]
                    self.summary = {
                        "roots": roots,
                        "directories": directories,
                        "tags": tags,
                        "total": total,
                        "kind_counts": kind_counts,
                        "favorites": favorites,
                        "total_size": total_size,
                    }
                return {**self.summary, "revision": self.revision(), "browse_revisions": self.browse_revisions()}
            finally:
                c.execute("ROLLBACK")

    def ordered_search(self, c, key, order, counts, order_args=()):
        cache_key = (*key, order, order_args)
        if cache_key in self.search_results:
            self.search_results.move_to_end(cache_key)
            return self.search_results[cache_key]
        if counts is not None and counts[0] > SHORT_RESULT_LIMIT:
            return None

        _, where, args = key
        scope = where.removesuffix(" AND " + SHORT_TEXT_FILTER)
        scan = scope == "f.missing=0"
        if scope == "f.missing=0 AND f.root=?":
            total, in_root = c.execute(
                "SELECT SUM(count), SUM(CASE WHEN root=? THEN count ELSE 0 END) FROM catalog_folder_totals",
                (args[0],),
            ).fetchone()
            scan = bool(in_root and in_root * 2 >= total)
        # 整库的短词匹配按表顺序读取。小目录和组合条件可继续使用专用索引。
        source = "files f NOT INDEXED" if scan else "files f"
        total, size, ids = c.execute(
            f"""SELECT COUNT(*),COALESCE(SUM(size),0),group_concat(id) FROM (
                   SELECT f.id,f.size FROM {source} WHERE {where} ORDER BY {order} LIMIT ?
               )""",
            (*args, *order_args, SHORT_RESULT_LIMIT + 1),
        ).fetchone()
        if total > SHORT_RESULT_LIMIT:
            return None
        result = ((total, size), array("q", map(int, ids.split(","))) if ids else array("q"))
        # 最多三个有序 ID 集合。翻页时只回表读取当前页素材。
        self.search_results[cache_key] = result
        if len(self.search_results) > 3:
            self.search_results.popitem(last=False)
        return result

    @staticmethod
    def read_page(c, where, args, order, counts, limit, offset, order_args=()):
        if offset >= counts[0]:
            return []
        page_filter = where
        if counts[0] >= 4096 and COLOR_FILTER in where:
            # 大结果集沿排序索引读取当前页。深页复用一次算出的色系集合，减少逐行查找。
            indexed_color = (
                "EXISTS(SELECT 1 FROM file_colors WHERE file_id=f.id AND family IN ("
                if offset < 4096 else "+" + COLOR_FILTER
            )
            page_filter = where.replace(COLOR_FILTER, indexed_color)
        if counts[0] >= 4096 and DIMENSION_FILTER in page_filter:
            page_filter = page_filter.replace(
                DIMENSION_FILTER,
                "EXISTS(SELECT 1 FROM file_dimensions WHERE file_id=f.id AND ",
            )
        page_query = f" FROM files f WHERE {page_filter} ORDER BY {order} LIMIT ? OFFSET ?"
        if offset >= 4096:
            # 深页先在索引中跳过前面的 ID，再读取当前页的完整记录。
            sql = (
                "WITH page AS MATERIALIZED (SELECT f.id" + page_query
                + ") SELECT f.* FROM page CROSS JOIN files f ON f.id=page.id ORDER BY " + order
            )
        else:
            sql = "SELECT f.*" + page_query
        tail_args = order_args if offset >= 4096 else ()
        return [dict(row) for row in c.execute(sql, [*args, *order_args, limit, offset, *tail_args])]

    def items(self, data, parameters):
        with self.lock:
            c = self.transaction(data)
            try:
                revision = parameters.get("revision", [""])[0]
                current = self.query_revision(parameters)
                if revision and revision != current:
                    raise CatalogChanged("素材索引已更新，正在重新加载")
                where, args, order = filter_query(parameters)
                ranked = relevance_order(parameters)
                order, order_args = ranked or (order, ())
                offset = max(0, int(parameters.get("offset", ["0"])[0]))
                limit = max(1, min(200, int(parameters.get("limit", ["160"])[0])))
                key = (self.query_revision(parameters, scoped=True), where, tuple(args))
                counts = self.counts.get(key)
                if counts is None and ranked and query_counts(c, "f.missing=0", ())[0] > SHORT_RESULT_LIMIT:
                    # 超大型库先确认实际命中量，避免首次查询在超过缓存上限时排序两次。
                    counts = tuple(query_counts(c, where, args))
                ordered = self.ordered_search(c, key, order, counts, order_args) if ranked or SHORT_TEXT_FILTER in where else None
                if counts is None:
                    counts = ordered[0] if ordered is not None else tuple(query_counts(c, where, args))
                if key not in self.counts:
                    self.counts[key] = counts
                    if len(self.counts) > 64:
                        self.counts.popitem(last=False)
                if ordered is not None:
                    identifiers = ordered[1][offset:offset + limit]
                    rows = [dict(row) for row in c.execute(
                        "SELECT f.* FROM json_each(?) p CROSS JOIN files f ON f.id=p.value ORDER BY p.key",
                        (json.dumps(identifiers.tolist()),),
                    )] if identifiers else []
                else:
                    rows = self.read_page(c, where, args, order, counts, limit, offset, order_args)
                bind_project_previews(c, rows)
                if rows and (scan := parameters.get("duplicate_scan", [""])[0]):
                    groups = dict(c.execute("""SELECT asset,group_no FROM duplicate_members WHERE scan=?
                                               AND asset IN (SELECT value FROM json_each(?))""",
                                            (scan, json.dumps([row["id"] for row in rows]))))
                    for row in rows:
                        row["duplicate_group"] = groups.get(row["id"])
                return {
                    "files": rows,
                    "total": counts[0],
                    "size": counts[1],
                    "offset": offset,
                    "limit": limit,
                    "revision": current,
                }
            finally:
                c.execute("ROLLBACK")

    def ranked_position(self, c, parameters, where, args, order, order_args, identifier):
        key = (self.query_revision(parameters, scoped=True), where, tuple(args))
        ordered = self.ordered_search(c, key, order, self.counts.get(key), order_args)
        if ordered is not None:
            try:
                return ordered[1].index(identifier)
            except ValueError:
                return None
        result = c.execute(
            f"""SELECT position FROM (
                SELECT f.id, ROW_NUMBER() OVER (ORDER BY {order})-1 AS position
                FROM files f WHERE {where}
            ) WHERE id=?""",
            (*order_args, *args, identifier),
        ).fetchone()
        return result["position"] if result is not None else None

    def asset_location(self, data, identifier, path, sort, *, parameters=None):
        with self.lock:
            c = self.transaction(data)
            try:
                revision = self.query_revision(parameters or {})
                if parameters is not None and parameters["revision"][0] != revision:
                    raise CatalogChanged("素材索引已更新，正在重新加载")
                column, descending = catalog_sort(sort)
                row = c.execute(
                    f"SELECT f.root, f.folder, r.path AS source, f.{column} AS sort_value "
                    "FROM files f JOIN roots r ON r.id=f.root "
                    "WHERE f.id=? AND f.path=? AND f.missing=0",
                    (identifier, path),
                ).fetchone()
                if row is None:
                    return {}
                location = {"source": row["source"], "folder": "" if row["folder"] == "." else row["folder"],
                            "revision": revision}
                value = row["sort_value"]
                where = "f.missing=0 AND f.root=? AND f.folder=?"
                args = (row["root"], row["folder"])
                if parameters is not None:
                    where, args, _ = filter_query(parameters)
                    ranked = relevance_order(parameters)
                    if ranked:
                        order, order_args = ranked
                        position = self.ranked_position(c, parameters, where, args, order, order_args, identifier)
                        return {**location, "position": position} if position is not None else {}
                    if not c.execute(
                        f"SELECT 1 FROM files f WHERE f.id=? AND ({where})",
                        (identifier, *args),
                    ).fetchone():
                        return {}
                scope = f"SELECT COUNT(*) FROM files f WHERE ({where})"
                # 用当前筛选统计排序靠前的素材，避免读取前面的素材记录。
                position = c.execute(
                    f"{scope} AND f.{column} IS ? AND f.id<?", (*args, value, identifier)
                ).fetchone()[0]
                if value is not None:
                    comparison = ">" if descending else "<"
                    position += c.execute(
                        f"{scope} AND f.{column}{comparison}?", (*args, value)
                    ).fetchone()[0]
                if (descending and value is None) or (not descending and value is not None):
                    null_order = "IS NOT NULL" if descending else "IS NULL"
                    position += c.execute(
                        f"{scope} AND f.{column} {null_order}", args
                    ).fetchone()[0]
                return {**location, "position": position}
            finally:
                c.execute("ROLLBACK")

    def selection(self, data, parameters, identifiers):
        """仅在目录变化时重新确认当前筛选中的选中项。"""
        with self.lock:
            c = self.transaction(data)
            try:
                if parameters["revision"][0] != self.query_revision(parameters):
                    raise CatalogChanged("素材索引已更新，正在重新加载")
                where, arguments, _ = filter_query(parameters)
                identifiers = tuple(identifiers)
                rows = {}
                for start in range(0, len(identifiers), 400):
                    batch = identifiers[start : start + 400]
                    slots = ",".join("?" for _ in batch)
                    for row in c.execute(
                        f"SELECT f.* FROM files f WHERE ({where}) AND f.id IN ({slots})",
                        [*arguments, *batch],
                    ):
                        rows[row["id"]] = dict(row)
                bind_project_previews(c, rows.values())
                return rows
            finally:
                c.execute("ROLLBACK")


READER = CatalogReader()

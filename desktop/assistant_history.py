"""本机检索对话标题、已完成的消息和任务记录。"""

import re


PAGE_SIZE = 24
FIELDS = (("prompt", "你的消息"), ("reply", "助手回复"), ("assets", "素材结果"), ("actions", "整理方案"))
PROJECTION = """
CREATE VIEW IF NOT EXISTS assistant_history_text AS
SELECT t.id,t.user AS prompt,t.reply,
    COALESCE((
        SELECT group_concat(name,char(10)) FROM (
            SELECT json_extract(asset.value,'$.name') AS name
            FROM json_each(t.results) result, json_each(result.value,'$.sample') asset
            UNION
            SELECT json_extract(asset.value,'$.name')
            FROM json_each(t.plans) ref JOIN plans p ON p.id=ref.value, json_each(p.body,'$.sample') asset
        )
    ),'') AS assets,
    COALESCE((
        SELECT group_concat(
            CASE json_extract(p.body,'$.operation')
                WHEN 'append_tags' THEN '追加标签'
                WHEN 'remove_tags' THEN '移除标签'
                WHEN 'rating' THEN '评分'
                WHEN 'favorite' THEN '收藏'
                WHEN 'recognize_folder' THEN '识别任务'
                ELSE '' END || ' ' ||
            COALESCE((SELECT group_concat(value,' ') FROM json_each(p.body,'$.value')),'') || ' ' ||
            COALESCE(json_extract(p.body,'$.scope'),'') || ' ' ||
            COALESCE(json_extract(p.body,'$.recognition_name'),'') || ' ' ||
            COALESCE(json_extract(p.body,'$.job.model'),''), char(10))
        FROM json_each(t.plans) ref JOIN plans p ON p.id=ref.value
    ),'') AS actions
FROM turns t WHERE t.status<>'running'
"""
ADD = """INSERT INTO assistant_history_fts(rowid,prompt,reply,assets,actions)
         SELECT id,prompt,reply,assets,actions FROM assistant_history_text"""


def initialize_history_search(db):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_history_fts'").fetchone()
    db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS assistant_history_fts
                  USING fts5(prompt,reply,assets,actions,tokenize='trigram')""")
    db.execute(PROJECTION)
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS assistant_history_insert AFTER INSERT ON turns
        WHEN new.status<>'running' BEGIN {ADD} WHERE id=new.id; END""")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS assistant_history_update
        AFTER UPDATE OF user,reply,results,plans,status ON turns
        WHEN (old.status<>'running' OR new.status<>'running') AND
             (old.status IS NOT new.status OR old.user IS NOT new.user OR old.reply IS NOT new.reply
              OR old.results IS NOT new.results OR old.plans IS NOT new.plans)
        BEGIN
            DELETE FROM assistant_history_fts WHERE rowid=old.id;
            {ADD} WHERE id=new.id;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS assistant_history_delete AFTER DELETE ON turns
        BEGIN DELETE FROM assistant_history_fts WHERE rowid=old.id; END""")
    if not exists:
        db.execute(ADD)


def excerpt(value, term):
    match = term.search(value)
    if match is None:
        return None
    start, end = match.span()
    left = max(0, start - 44)
    right = min(len(value), end + 68)
    return {
        "leading": ("…" if left else "") + value[left:start].replace("\n", " "),
        "match": value[start:end].replace("\n", " "),
        "trailing": value[end:right].replace("\n", " ") + ("…" if right < len(value) else ""),
    }


def history_search(db, query, conversation, offset):
    if not isinstance(query, str) or len(query) > 160 or "\x00" in query:
        raise ValueError("搜索关键词最多 160 字。")
    if type(offset) is not int or not 0 <= offset < 2**63 - PAGE_SIZE:
        raise ValueError("搜索页无效。")
    query = query.strip()
    if not query:
        return {"results": [], "next": None}
    term = re.compile(re.escape(query), re.IGNORECASE)
    title_where = "instr(lower(title),lower(?))>0"
    title_args = [query]
    if conversation is not None:
        title_where += " AND id=?"
        title_args.append(conversation)
    title_count = db.execute(f"SELECT COUNT(*) FROM conversations WHERE {title_where}", title_args).fetchone()[0]
    titles = db.execute(f"""SELECT id,title FROM conversations WHERE {title_where}
         ORDER BY updated DESC,id LIMIT ? OFFSET ?""", (*title_args, PAGE_SIZE + 1, offset)).fetchall() if offset < title_count else []
    results = [
        {"conversation": row["id"], "title": row["title"], "turn": None, "source": "对话标题",
         **(excerpt(row["title"], term) or {"leading": row["title"], "match": "", "trailing": ""})}
        for row in titles
    ]
    if len(results) <= PAGE_SIZE:
        if len(query) >= 3:
            predicate = "assistant_history_fts MATCH ?"
            args = ['"' + query.replace('"', '""') + '"']
        else:
            predicate = "(" + " OR ".join(f"instr(lower(f.{field}),lower(?))>0" for field, _ in FIELDS) + ")"
            args = [query] * len(FIELDS)
        if conversation is not None:
            predicate += " AND t.conversation=?"
            args.append(conversation)
        rows = db.execute(f"""SELECT f.prompt,f.reply,f.assets,f.actions,t.id,t.conversation,c.title
            FROM assistant_history_fts f JOIN turns t ON t.id=f.rowid JOIN conversations c ON c.id=t.conversation
            WHERE {predicate} ORDER BY f.rowid DESC LIMIT ? OFFSET ?""",
            (*args, PAGE_SIZE + 1 - len(results), max(0, offset - title_count)))
        for row in rows:
            for field, source in FIELDS:
                found = excerpt(row[field], term)
                if found:
                    break
            if found is None:
                source = "消息"
                found = {"leading": (row["prompt"] or row["reply"])[:110], "match": "", "trailing": ""}
            results.append({"conversation": row["conversation"], "title": row["title"], "turn": row["id"],
                            "source": source, **found})
    return {"results": results[:PAGE_SIZE], "next": offset + PAGE_SIZE if len(results) > PAGE_SIZE else None}


def history_page(db, conversation, *, before=None, after=None, anchor=None):
    cursor = (before, after, anchor)
    if sum(value is not None for value in cursor) > 1 or any(
            value is not None and (type(value) is not int or not 0 < value < 2**63) for value in cursor):
        raise ValueError("历史消息页无效。")
    scope = "SELECT * FROM turns WHERE conversation=? AND status<>'running'"
    if anchor is not None:
        older = db.execute(scope + " AND id<=? ORDER BY id DESC LIMIT 17", (conversation, anchor)).fetchall()
        if not older or older[0]["id"] != anchor:
            raise ValueError("找不到这条历史消息。")
        newer = db.execute(scope + " AND id>? ORDER BY id LIMIT 17", (conversation, anchor)).fetchall()
        return list(reversed(older[:16])) + newer[:16], len(older) > 16, len(newer) > 16
    if after is not None:
        rows = db.execute(scope + " AND id>? ORDER BY id LIMIT 33", (conversation, after)).fetchall()
        return rows[:32], False, len(rows) > 32
    if before is not None:
        scope += " AND id<?"
    args = (conversation,) if before is None else (conversation, before)
    rows = db.execute(scope + " ORDER BY id DESC LIMIT 33", args).fetchall()
    return list(reversed(rows[:32])), len(rows) > 32, False

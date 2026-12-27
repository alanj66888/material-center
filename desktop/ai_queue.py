"""可恢复的目录整理任务。预算、进度和待审核结果保存在本机。"""

from contextlib import closing, contextmanager
import json
from pathlib import Path, PurePosixPath
import sqlite3
from subprocess import SubprocessError
from threading import Event, Lock
from time import monotonic
import uuid

from catalog_index import filter_query
from desktop.ai_organizer import MAX_CALLS, Organizer, organizer_model, provider_endpoint, version
from library_features import verify_asset_version


PAGE_SIZE = 48
REVIEW_SIZE = 72
MAX_JOB_CALLS = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_jobs(
    id TEXT PRIMARY KEY, root INTEGER NOT NULL, source TEXT NOT NULL, folder TEXT NOT NULL,
    endpoint TEXT NOT NULL, model TEXT NOT NULL, share INTEGER NOT NULL,
    budget INTEGER NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL, high_id INTEGER NOT NULL,
    cursor INTEGER NOT NULL DEFAULT 0, scanned INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '', profile TEXT,
    snapshot TEXT, scope_label TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS ai_job_attempts(
    job TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(job,fingerprint)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ai_job_items(
    job TEXT NOT NULL, asset INTEGER NOT NULL, state TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '', identity TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(job,asset)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ai_job_item_state ON ai_job_items(job,state,asset);
CREATE TABLE IF NOT EXISTS ai_recognition_targets(
    snapshot TEXT NOT NULL, asset INTEGER NOT NULL, root INTEGER NOT NULL,
    name TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(snapshot,asset)
) WITHOUT ROWID;
"""


class OrganizerQueue:
    def __init__(self, service, directory):
        self.engine = Organizer(service, directory)
        self.service = service
        self.worker_database = directory / "ai-queue-worker.sqlite3"
        self.state_lock = Lock()
        self.active = None
        self.stop = Event()
        self.initialized = False

    @contextmanager
    def database(self):
        with closing(self.engine.connect()) as database:
            database.row_factory = sqlite3.Row
            with self.state_lock:
                if not self.initialized:
                    database.executescript(SCHEMA)
                    database.execute("BEGIN IMMEDIATE")
                    columns = {row["name"] for row in database.execute("PRAGMA table_info(ai_jobs)")}
                    for name, declaration in (("profile", "TEXT"), ("snapshot", "TEXT"),
                                              ("scope_label", "TEXT NOT NULL DEFAULT ''")):
                        if name not in columns:
                            database.execute(f"ALTER TABLE ai_jobs ADD COLUMN {name} {declaration}")
                    database.commit()
                    self.initialized = True
            with database:
                yield database

    @contextmanager
    def worker(self):
        # 队列锁使用独立的本机数据库。识别期间仍可读取状态，进程退出时锁自动释放。
        with closing(sqlite3.connect(self.worker_database, timeout=0)) as lock:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                raise ValueError("已有 AI 任务正在处理，请等待完成或暂停后继续") from None
            yield

    @staticmethod
    def get(database, identifier):
        row = database.execute("SELECT * FROM ai_jobs WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise ValueError("找不到该 AI 整理任务")
        return dict(row)

    @staticmethod
    def scope(root, folder):
        where = "root=? AND missing=0 AND kind IN ('image','video')"
        args = (root,)
        if folder:
            where += " AND (folder=? OR (folder>=? AND folder<?))"
            args += (folder, folder + "/", folder + "0")
        return where, args

    def freeze_targets(self, identifier, query, *, stop, verify, expected=None):
        where, args, _ = filter_query({key: [str(value)] for key, value in query.items()})
        with self.service.backend.db() as catalog, self.database() as database:
            verify()
            rows = catalog.execute(f"""SELECT f.id,f.root,f.name,f.path,f.preview_identity,f.size,f.modified
                FROM files f WHERE {where} AND f.kind IN ('image','video') ORDER BY f.id""", args)
            total = 0
            while batch := rows.fetchmany(1024):
                if stop():
                    raise ValueError("任务已停止。")
                eligible = [row for row in batch if expected is None or version(row) == expected.get(row["id"])]
                database.executemany("INSERT INTO ai_recognition_targets VALUES(?,?,?,?,?)",
                    ((identifier, row["id"], row["root"], row["name"], json.dumps(version(row), ensure_ascii=False))
                     for row in eligible))
                total += len(eligible)
            verify()
            if not total:
                raise ValueError("该范围没有可识别的图片或视频。")
            return total

    def recognition_items(self, identifier, offset, limit):
        with self.database() as database:
            total = database.execute("SELECT COUNT(*) FROM ai_recognition_targets WHERE snapshot=?", (identifier,)).fetchone()[0]
            rows = database.execute("""SELECT * FROM ai_recognition_targets WHERE snapshot=?
                ORDER BY asset LIMIT ? OFFSET ?""", (identifier, limit, offset)).fetchall()
        return {"total": total, "offset": offset, "sample": [
            {"id": row["asset"], "name": row["name"], "path": json.loads(row["identity"])[1]} for row in rows
        ]}

    def create(self, source, folder, endpoint, model, budget, share, profile=None, *, snapshot=None, scope_label=""):
        if (
            not isinstance(source, str) or not isinstance(folder, str) or "\\" in folder or
            folder and (PurePosixPath(folder).as_posix() != folder or folder.startswith("/") or
                        ".." in PurePosixPath(folder).parts) or
            type(budget) is not int or not 0 <= budget <= MAX_JOB_CALLS or type(share) is not bool or
            profile is not None and (not isinstance(profile, str) or len(profile) != 32)
        ):
            raise ValueError("请检查整理范围及总调用上限")
        endpoint, model = provider_endpoint(endpoint), organizer_model(model)
        identifier = uuid.uuid4().hex
        with self.database() as database:
            if snapshot is not None:
                total, maximum, first_root, last_root = database.execute("""
                    SELECT COUNT(*),COALESCE(MAX(asset),0),MIN(root),MAX(root) FROM ai_recognition_targets WHERE snapshot=?
                """, (snapshot,)).fetchone()
                root = first_root if first_root == last_root and first_root is not None else 0
                if root:
                    with self.service.backend.db() as catalog:
                        record = catalog.execute("SELECT path FROM roots WHERE id=?", (root,)).fetchone()
                    source = record["path"] if record else source
            else:
                with self.service.backend.db() as catalog:
                    entry = catalog.execute("SELECT id FROM roots WHERE path=?", (source,)).fetchone()
                    if entry is None:
                        raise ValueError("请先连接要整理的素材库")
                    root = entry["id"]
                    where, args = self.scope(root, folder)
                    total, maximum = catalog.execute(
                        f"SELECT COUNT(*), COALESCE(MAX(id),0) FROM files WHERE {where}", args,
                    ).fetchone()
            if total == 0:
                raise ValueError("该范围没有已索引的图片或视频")
            database.execute("""INSERT INTO ai_jobs(id,root,source,folder,endpoint,model,share,budget,total,high_id,profile,snapshot,scope_label)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identifier, root, source, folder, endpoint, model, share, budget, total, maximum, profile, snapshot, scope_label))
        return self.status(identifier)

    def list(self):
        with self.database() as database:
            return {"jobs": [dict(row) for row in database.execute(
                "SELECT id,source,folder,total,scope_label FROM ai_jobs ORDER BY rowid DESC",
            )]}

    def describe(self, database, identifier):
        job = self.get(database, identifier)
        job["items"] = dict(database.execute(
            "SELECT state,COUNT(*) FROM ai_job_items WHERE job=? GROUP BY state", (identifier,),
        ))
        job["scan_complete"] = job["cursor"] >= job["high_id"]
        job["running"] = self.active == identifier
        return job

    def status(self, identifier):
        with self.database() as database:
            return self.describe(database, identifier)

    def set_budget(self, identifier, budget):
        if type(budget) is not int or budget > MAX_JOB_CALLS:
            raise ValueError("请检查总调用上限")
        with self.worker(), self.database() as database:
            job = self.get(database, identifier)
            if budget < job["spent"]:
                raise ValueError("总上限不能低于已经预留的调用次数")
            database.execute("UPDATE ai_jobs SET budget=? WHERE id=?", (budget, identifier))
        return self.status(identifier)

    def page(self, job, after, identifiers=None):
        where, args = self.scope(job["root"], job["folder"])
        with self.service.backend.db() as catalog:
            root = catalog.execute("SELECT path FROM roots WHERE id=?", (job["root"],)).fetchone()
            if root is None or root[0] != job["source"]:
                raise ValueError("原素材库未连接，请重新连接后继续")
            if identifiers is not None:
                where += " AND id IN (SELECT value FROM json_each(?))"
                args += (json.dumps(identifiers),)
            # 利用主键顺序分页，避免每批重新读取并排序同一个库中的所有剩余素材。
            return [dict(row) for row in catalog.execute(
                f"SELECT * FROM files NOT INDEXED WHERE {where} AND id>? AND id<=? ORDER BY id LIMIT ?",
                (*args, after, job["high_id"], PAGE_SIZE),
            )]

    def frozen_page(self, snapshot, after, identifiers=None):
        where = "snapshot=? AND asset>?"
        args = [snapshot, after]
        if identifiers is not None:
            where += " AND asset IN (SELECT value FROM json_each(?))"
            args.append(json.dumps(identifiers))
        with self.database() as database:
            targets = database.execute(f"""SELECT asset,root,identity FROM ai_recognition_targets
                WHERE {where} ORDER BY asset LIMIT ?""", (*args, PAGE_SIZE)).fetchall()
        ids = [row["asset"] for row in targets]
        if not ids:
            return [], []
        with self.service.backend.db() as catalog:
            actual = {row["id"]: row for row in catalog.execute(
                "SELECT * FROM files WHERE missing=0 AND id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))}
            roots = dict(catalog.execute("SELECT id,path FROM roots WHERE id IN (SELECT value FROM json_each(?))",
                                         (json.dumps(sorted({target["root"] for target in targets})),)).fetchall())
        if any(root not in roots for root in {target["root"] for target in targets}) or any(
                not Path(path).is_dir() for path in roots.values()):
            raise ValueError("识别范围内有素材库暂不可访问，请重新连接后继续。")
        rows = []
        for target in targets:
            row = actual.get(target["asset"])
            if row is None or row["root"] != target["root"] or list(version(row)) != json.loads(target["identity"]):
                continue
            try:
                verify_asset_version(row, root=roots[target["root"]])
            except ValueError:
                continue
            rows.append(dict(row))
        return ids, rows

    def prepare_recognition_cover(self, row):
        if not self.stop.is_set():
            try:
                return self.service.media.poster(row, grid=True, cancelled=self.stop.is_set)
            except (OSError, ValueError, SubprocessError):
                pass
        return None

    def reserve(self, identifier, fingerprint):
        with self.database() as database:
            reserved = database.execute("""INSERT OR IGNORE INTO ai_job_attempts
                SELECT id,? FROM ai_jobs WHERE id=? AND spent<budget""", (fingerprint, identifier))
            if not reserved.rowcount:
                return False
            database.execute("UPDATE ai_jobs SET spent=spent+1 WHERE id=?", (identifier,))
            return True

    def process(self, job, rows, api_key, cache_session, *, cursor=None, retry_ids=()):
        identifier = job["id"]
        targets = [{"id": row["id"], "path": row["path"]} for row in rows]
        remaining = max(0, job["budget"] - job["spent"])
        estimate = self.engine.prepare(
            job["endpoint"], job["model"], targets, MAX_CALLS, share=bool(job["share"]), cache_session=cache_session,
            prepare_missing=self.prepare_recognition_cover if job["snapshot"] and remaining else None,
            verified_rows=rows if job["snapshot"] else None,
        )
        plan = self.engine.require_plan(estimate["plan"])
        with self.database() as database:
            attempted = self.attempts(database, identifier, plan.groups)
        plan.pending = [key for key in plan.pending if key not in attempted][:remaining]
        if self.stop.is_set():
            self.engine.cancel(plan.id)
        result = self.engine.run(
            plan.id, api_key, before_request=lambda key: not self.stop.is_set() and self.reserve(identifier, key),
            cache_session=cache_session,
        )
        error = result.get("request_error", "")
        entries = {asset: ("missing", ()) for asset in plan.missing_ids}
        for fingerprint, assets in plan.groups.items():
            if fingerprint in plan.resolved:
                tags = plan.resolved[fingerprint]
                state = "review" if tags else "empty"
            elif fingerprint in plan.waiting:
                state, tags = "waiting", ()
            else:
                state, tags = "todo", ()
            for row in assets:
                entries[row["id"]] = state, tags
        with self.database() as database:
            attempted_now = self.attempts(database, identifier, plan.groups)
            exhausted = self.get(database, identifier)["spent"] >= job["budget"]
            for fingerprint, assets in plan.groups.items():
                if fingerprint not in plan.resolved and fingerprint in attempted_now:
                    for row in assets:
                        entries[row["id"]] = "uncertain", ()
            changes = []
            resolved_without_tags = []
            for row in rows:
                state, tags = entries[row["id"]]
                if state == "todo" and exhausted:
                    state = "budget"
                if state == "empty":
                    resolved_without_tags.append((identifier, row["id"]))
                elif state == "review":
                    changes.append((identifier, row["id"], state, row["name"], json.dumps(version(row)), json.dumps(tags, ensure_ascii=False)))
                else:
                    changes.append((identifier, row["id"], state, "", "[]", "[]"))
            database.executemany("DELETE FROM ai_job_items WHERE job=? AND asset=?", resolved_without_tags)
            database.executemany("""INSERT INTO ai_job_items VALUES(?,?,?,?,?,?)
                ON CONFLICT(job,asset) DO UPDATE SET state=excluded.state,name=excluded.name,
                identity=excluded.identity,tags=excluded.tags""", changes)
            self.mark_changed(database, identifier, set(retry_ids) - entries.keys())
            if cursor is not None:
                database.execute("UPDATE ai_jobs SET cursor=?,scanned=scanned+? WHERE id=?",
                                 (cursor, len(retry_ids) if retry_ids else len(rows), identifier))
            if result["errors"]:
                database.execute("UPDATE ai_jobs SET last_error=? WHERE id=?", (error or result["errors"][0], identifier))
        return bool(error)

    @staticmethod
    def mark_changed(database, identifier, assets):
        database.executemany("""INSERT INTO ai_job_items(job,asset,state) VALUES(?,?,'changed')
            ON CONFLICT(job,asset) DO UPDATE SET state='changed'""", ((identifier, asset) for asset in assets))

    @staticmethod
    def attempts(database, identifier, fingerprints):
        return {row[0] for row in database.execute("""SELECT fingerprint FROM ai_job_attempts
            WHERE job=? AND fingerprint IN (SELECT value FROM json_each(?))""",
            (identifier, json.dumps(list(fingerprints))))}

    def run(self, identifier, api_key, *, retry=False, approved_budget=None):
        self.engine.validate_key(api_key)
        with self.worker():
            with self.database() as database:
                job = self.get(database, identifier)
                if approved_budget is not None and approved_budget != job["budget"]:
                    raise ValueError("任务总上限已变化，请重新确认预算")
                database.execute("UPDATE ai_jobs SET last_error='' WHERE id=?", (identifier,))
            with self.state_lock:
                self.stop.clear()
                self.active = identifier
            try:
                caches = {}
                refresh_at = monotonic() + 60

                def process(rows, **options):
                    nonlocal refresh_at
                    if monotonic() >= refresh_at:
                        caches.clear()
                        refresh_at = monotonic() + 60
                    return self.process(job, rows, api_key, caches, **options)

                after = 0
                failed = False
                while not self.stop.is_set():
                    with self.database() as database:
                        job = self.get(database, identifier)
                        states = ("todo",)
                        if retry:
                            states += ("missing", "waiting", "budget", "uncertain")
                        elif job["spent"] < job["budget"]:
                            states += ("budget",)
                        ids = [row[0] for row in database.execute("""SELECT asset FROM ai_job_items
                            WHERE job=? AND asset>? AND state IN (SELECT value FROM json_each(?)) ORDER BY asset LIMIT ?""",
                            (identifier, after, json.dumps(states), PAGE_SIZE))]
                    if not ids:
                        break
                    rows = (self.frozen_page(job["snapshot"], after, ids)[1] if job["snapshot"]
                            else self.page(job, after, ids))
                    if rows:
                        if process(rows, retry_ids=ids):
                            failed = True
                            break
                    else:
                        with self.database() as database:
                            self.mark_changed(database, identifier, ids)
                    after = ids[-1]

                while not failed and not self.stop.is_set():
                    with self.database() as database:
                        job = self.get(database, identifier)
                    if job["cursor"] >= job["high_id"]:
                        break
                    if job["snapshot"]:
                        ids, rows = self.frozen_page(job["snapshot"], job["cursor"])
                        if not ids:
                            raise ValueError("识别任务缺少已确认的素材范围。")
                        if rows:
                            if process(rows, cursor=ids[-1], retry_ids=ids):
                                break
                        else:
                            with self.database() as database:
                                self.mark_changed(database, identifier, ids)
                                database.execute("UPDATE ai_jobs SET cursor=?,scanned=scanned+? WHERE id=?",
                                                 (ids[-1], len(ids), identifier))
                        continue
                    rows = self.page(job, job["cursor"])
                    if not rows:
                        with self.database() as database:
                            database.execute("UPDATE ai_jobs SET cursor=high_id WHERE id=?", (identifier,))
                        break
                    if process(rows, cursor=rows[-1]["id"]):
                        break
            finally:
                with self.state_lock:
                    self.active = None
        return self.status(identifier)

    def pause(self, identifier=None):
        with self.state_lock:
            if self.active is not None and (identifier is None or identifier == self.active):
                self.stop.set()
                self.engine.cancel()
        return {"ok": True}

    def review(self, identifier, after=0):
        with self.database() as database:
            self.get(database, identifier)
            items = database.execute("""SELECT asset,name,identity,tags FROM ai_job_items
                WHERE job=? AND state='review' AND asset>? ORDER BY asset LIMIT ?""", (identifier, after, REVIEW_SIZE + 1)).fetchall()
        return {"more": len(items) > REVIEW_SIZE, "suggestions": [
            {"id": asset, "name": name, "path": json.loads(identity)[1], "tags": json.loads(tags)}
            for asset, name, identity, tags in items[:REVIEW_SIZE]
        ]}

    def apply(self, identifier, choices, *, discard=False):
        if not isinstance(choices, dict) or not 1 <= len(choices) <= REVIEW_SIZE:
            raise ValueError("请先选择待审核的素材")
        selected = {int(key): tags for key, tags in choices.items()}
        with self.worker(), self.database() as database:
            self.get(database, identifier)
            rows = {
                asset: (tuple(json.loads(identity)), json.loads(tags)) for asset, identity, tags in database.execute(
                    """SELECT asset,identity,tags FROM ai_job_items WHERE job=? AND state='review'
                    AND asset IN (SELECT value FROM json_each(?))""", (identifier, json.dumps(list(selected))),
                )
            }
            if rows.keys() != selected.keys() or not discard and any(
                not isinstance(tags, list) or not tags or any(tag not in rows[asset][1] for tag in tags)
                for asset, tags in selected.items()
            ):
                raise ValueError("审核项目已变化，请刷新后重新选择")
            if discard:
                database.executemany("UPDATE ai_job_items SET state='skipped' WHERE job=? AND asset=?",
                                     ((identifier, asset) for asset in selected))
                return {"applied": 0, "skipped": len(selected), "changed": 0, "errors": []}
            applied, stale, errors = self.engine.apply_review(
                {asset: (identity, selected[asset]) for asset, (identity, _) in rows.items()}, skip_changed=True,
            )
            database.executemany("UPDATE ai_job_items SET state=? WHERE job=? AND asset=?",
                                 [(state, identifier, asset) for state, assets in (("applied", applied), ("changed", stale)) for asset in assets])
        return {"applied": len(applied), "changed": len(stale), "errors": errors}

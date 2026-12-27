"""从已索引素材中确认逐字节相同的文件。"""

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from itertools import islice
import json
import os
import stat
from threading import Event
from time import monotonic
import uuid

from catalog_index import filter_query
from source_identity import source_identity


SAMPLE_BLOCK = 64 * 1024
READ_BLOCK = 2 * 1024 * 1024
DUPLICATE_IO_WORKERS = 6


def file_signature(asset, status):
    expected = asset["source_identity"]
    observed = source_identity(status)
    if (not stat.S_ISREG(status.st_mode) or status.st_size != asset["size"] or status.st_mtime != asset["modified"]
            or expected and observed and expected != observed):
        raise ValueError("素材已变化")
    return status.st_size, status.st_mtime_ns, status.st_ino, status.st_dev


def fingerprint_stamp(asset, status):
    return json.dumps([asset["path"], asset["preview_identity"], file_signature(asset, status), status.st_ctime_ns],
                      ensure_ascii=False, separators=(",", ":"))


def read_fingerprint(asset, stamp, cancel, *, sample):
    descriptor = os.open(asset["path"], os.O_RDONLY | getattr(os, "O_BINARY", 0) |
                         getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        signature = tuple(json.loads(stamp)[2])
        # Windows 的路径与句柄查询可能给出不同含义的 ctime，分别比较各自的前后值。
        if file_signature(asset, before) != signature:
            raise ValueError("素材已变化")
        hash_value = sha256()
        if sample:
            for offset in (0, (asset["size"] - SAMPLE_BLOCK) // 2, asset["size"] - SAMPLE_BLOCK):
                handle.seek(offset)
                block = handle.read(SAMPLE_BLOCK)
                if len(block) != SAMPLE_BLOCK:
                    raise ValueError("素材已变化")
                hash_value.update(block)
        else:
            received = 0
            while block := handle.read(READ_BLOCK):
                if cancel():
                    raise InterruptedError()
                hash_value.update(block)
                received += len(block)
            if received != asset["size"]:
                raise ValueError("素材已变化")
        after = os.fstat(handle.fileno())
        if (file_signature(asset, after) != signature or after.st_ctime_ns != before.st_ctime_ns or
                fingerprint_stamp(asset, os.lstat(asset["path"])) != stamp):
            raise ValueError("素材已变化")
        return hash_value.hexdigest()


def ordered_io(executor, items, operation, cancelled):
    if cancelled():
        return
    jobs = ((item, executor.submit(operation, item)) for item in items)
    # 限制同一轮查重的在途访问数，按索引顺序汇总，结果不受 SMB 返回顺序影响。
    pending = deque(islice(jobs, DUPLICATE_IO_WORKERS * 2))
    try:
        while pending and not cancelled():
            item, future = pending[0]
            try:
                value = future.result(timeout=0.12)
            except TimeoutError:
                continue
            if cancelled():
                break
            pending.popleft()
            yield item, value
            if not cancelled():
                pending.extend(islice(jobs, 1))
    finally:
        for _, future in pending:
            future.cancel()


def scan_duplicates(backend, query, stop, progress):
    where, arguments, _ = filter_query({key: [str(value)] for key, value in query.items()})
    with backend.db() as db:
        # 只对当前范围内大小相同的候选读取原文件。
        candidates = db.execute(f"""
            WITH matching AS MATERIALIZED (
              SELECT f.id,f.path,f.size,f.modified,f.preview_identity,f.source_identity
              FROM files f WHERE {where} AND f.size>=0
            ), repeated AS (SELECT size FROM matching GROUP BY size HAVING COUNT(*)>1)
            SELECT m.*,d.stamp,d.sample,d.digest FROM matching m JOIN repeated r ON r.size=m.size
            LEFT JOIN duplicate_fingerprints d ON d.asset=m.id ORDER BY m.size,m.id
        """, arguments).fetchall()

    fingerprints = defaultdict(list)
    updates = {}
    skipped = set()
    examined, full_reads, reused = 0, 0, 0
    last_check = last_progress = 0.0
    stopped = Event()

    def cancelled():
        nonlocal last_check
        now = monotonic()
        if not stopped.is_set() and now - last_check >= 0.12:
            last_check = now
            if stop():
                stopped.set()
        return stopped.is_set()

    def report(stage, done, total):
        nonlocal last_progress
        now = monotonic()
        if now - last_progress >= 0.5:
            last_progress = now
            progress(f"{stage} · {done:,} / {total:,} 项")

    def inspect(asset):
        if stopped.is_set():
            return None
        try:
            stamp = fingerprint_stamp(asset, os.lstat(asset["path"]))
            if stamp == asset["stamp"]:
                return (stamp, asset["sample"], asset["digest"]), True
            sample_only = asset["size"] > 3 * SAMPLE_BLOCK
            sample = read_fingerprint(asset, stamp, stopped.is_set, sample=sample_only)
            return (stamp, sample, None if sample_only else sample), False
        except (OSError, ValueError):
            return None

    def verify(item):
        asset, (stamp, sample, digest) = item
        if stopped.is_set():
            return None
        try:
            if digest is None:
                digest = read_fingerprint(asset, stamp, stopped.is_set, sample=False)
            elif fingerprint_stamp(asset, os.lstat(asset["path"])) != stamp:
                return None
            return stamp, sample, digest
        except (OSError, ValueError):
            return None

    exact = defaultdict(list)
    with ThreadPoolExecutor(max_workers=DUPLICATE_IO_WORKERS, thread_name_prefix="duplicate-io") as executor:
        try:
            for asset, observed in ordered_io(executor, candidates, inspect, cancelled):
                if observed is None:
                    skipped.add(asset["id"])
                else:
                    fingerprint, cached = observed
                    _, sample, digest = fingerprint
                    reused += int(cached)
                    full_reads += int(not cached and digest is not None)
                    updates[asset["id"]] = fingerprint
                    fingerprints[(asset["size"], sample)].append(asset)
                examined += 1
                report("正在筛查同大小素材", examined, len(candidates))

            potential = [rows for rows in fingerprints.values() if len(rows) > 1]
            total = sum(map(len, potential))
            verification = ((asset, updates[asset["id"]]) for rows in potential for asset in rows)
            for verified, (item, fingerprint) in enumerate(ordered_io(executor, verification, verify, cancelled), 1):
                asset, previous = item
                if fingerprint is None:
                    skipped.add(asset["id"])
                    updates.pop(asset["id"], None)
                else:
                    _, sample, digest = fingerprint
                    updates[asset["id"]] = fingerprint
                    full_reads += int(previous[2] is None)
                    exact[(asset["size"], sample, digest)].append(asset)
                report("正在核对文件内容", verified, total)
        finally:
            stopped.set()

    identifier = uuid.uuid4().hex
    groups = [rows for rows in exact.values() if len(rows) > 1]
    groups.sort(key=lambda rows: (-rows[0]["size"], rows[0]["id"]))
    with backend.db() as db:
        db.executemany("""INSERT INTO duplicate_fingerprints VALUES(?,?,?,?)
                          ON CONFLICT(asset) DO UPDATE SET stamp=excluded.stamp,sample=excluded.sample,digest=excluded.digest""",
                       ((asset, *values) for asset, values in updates.items()))
        db.executemany("INSERT INTO duplicate_members VALUES(?,?,?,?,?,?,?)",
                       ((identifier, row["id"], index, row["path"], row["size"], row["modified"], row["preview_identity"])
                        for index, rows in enumerate(groups, 1) for row in rows))
    return {"scan": identifier, "groups": len(groups), "count": sum(map(len, groups)),
            "skipped": len(skipped), "cached": reused, "full_reads": full_reads,
            "candidates": len(candidates)}

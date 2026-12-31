"""Local, versioned learning ledger for Tasks-NPC. Standard library only."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


KINDS = {"profile", "task", "ability", "assessment", "evidence", "review", "resource", "reflection"}
DOMAINS = {"systems", "integration", "diagnosis", "ai-engineering", "business", "communication"}
ACTIVE = {"issued", "in_progress", "submitted", "needs_revision", "conditional"}
STATES = ACTIVE | {"passed", "paused", "cancelled"}
TRANSITIONS = {
    "issued": {"issued", "in_progress", "submitted", "paused", "cancelled"},
    "in_progress": {"in_progress", "submitted", "paused", "cancelled"},
    "submitted": {"submitted", "needs_revision", "conditional", "passed", "paused", "cancelled"},
    "needs_revision": {"needs_revision", "in_progress", "submitted", "paused", "cancelled"},
    "conditional": {"conditional", "in_progress", "submitted", "paused", "cancelled"},
    "paused": {"paused", "issued", "in_progress", "cancelled"},
    "passed": {"passed", "submitted", "needs_revision"},
    "cancelled": {"cancelled"},
}
VERDICTS = {"passed", "conditional", "failed", "unverifiable"}
CHECKED = {"inspected", "independent_response"}


class StoreError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise StoreError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def local_zone(name):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name)
        raise StoreError("Time zone data unavailable; configure an installed IANA zone")


def parse_time(value):
    parsed = datetime.fromisoformat(value)
    require(parsed.tzinfo is not None, "Timestamps must include a UTC offset")
    return parsed


def atomic_text(path, text):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Ledger:
    def __init__(self, data_dir, zone="Asia/Shanghai"):
        self.root = Path(data_dir).expanduser().resolve()
        self.db = self.root / "tasks-npc.sqlite3"
        self.zone = local_zone(zone)

    def now(self):
        return datetime.now(self.zone).isoformat(timespec="seconds")

    def connect(self):
        require(self.db.is_file(), "Database missing: verify config and backups before init")
        conn = sqlite3.connect(self.db, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def initialize(self, seed):
        self.root.mkdir(parents=True, exist_ok=True)
        if self.db.exists():
            with closing(self.connect()) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                require(row is not None and row[0] == "1", "Unsupported database schema")
                empty = conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 0
            if empty:
                return self.apply(seed, make_backup=False)
            self.export()
            return {"initialized": False, "database": str(self.db)}
        require(not (self.root / "state.json").exists(), "Existing snapshot found; recover rather than reset")
        require(not list((self.root / "backups").glob("*.sqlite3")), "Existing backups found; recover rather than reset")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES('schema_version','1');
                CREATE TABLE objects(
                    kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
                    payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(kind,id));
                CREATE TABLE operations(
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                    committed_at TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE events(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation_id TEXT NOT NULL REFERENCES operations(id),
                    kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
                    payload TEXT NOT NULL, reason TEXT NOT NULL, recorded_at TEXT NOT NULL);
                CREATE INDEX events_object ON events(kind,id,sequence);
            """)
            conn.commit()
        result = self.apply(seed, make_backup=False)
        result["initialized"] = True
        return result

    def _objects(self, conn):
        return {(r["kind"], r["id"]): {
            "kind": r["kind"], "id": r["id"], "version": r["version"],
            "data": json.loads(r["payload"]), "updated_at": r["updated_at"],
        } for r in conn.execute("SELECT * FROM objects ORDER BY kind,id")}

    def backup(self, daily=False):
        directory = self.root / "backups"
        directory.mkdir(parents=True, exist_ok=True)
        day = self.now()[:10]
        name = day + ("-daily" if daily else "-" + uuid.uuid4().hex[:12]) + ".sqlite3"
        destination = directory / name
        if daily and destination.exists():
            return str(destination)
        with closing(self.connect()) as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target)
        return str(destination)

    @staticmethod
    def _pause_for_next(old, ref, changes):
        require(isinstance(ref, dict) and isinstance(ref.get('id'), str), 'Missing active task reference')
        previous = old.get(('task', ref['id']))
        require(previous and previous['data']['status'] in ACTIVE, 'Task is no longer active')
        tasks = [c for c in changes if c.get('kind') == 'task']
        require(len(tasks) == 1 and tasks[0].get('expected_version') == 0,
                'Replacing an active task requires exactly one new task')
        return {'kind': 'task', 'id': ref['id'], 'expected_version': ref.get('version'),
                'reason': '按用户要求换题，保留原任务、证据和验收。',
                'data': dict(previous['data'], status='paused')}

    def apply(self, operation, make_backup=True):
        require(isinstance(operation, dict), "Operation must be an object")
        operation_id = operation.get("operation_id")
        require(isinstance(operation_id, str) and operation_id.strip(), "operation_id is required")
        changes = operation.get("changes")
        require(isinstance(changes, list) and changes, "changes must be a non-empty list")
        fingerprint = hashlib.sha256(canonical(operation).encode("utf-8")).hexdigest()
        if make_backup:
            self.backup(daily=True)
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if prior:
                require(prior["fingerprint"] == fingerprint, "operation_id reused with different contents")
                conn.rollback()
                result = json.loads(prior["result"])
                result["replayed"] = True
            else:
                old = self._objects(conn)
                # Resolve the reference inside the transaction, after the idempotency check.
                if 'replace_active' in operation:
                    changes = [self._pause_for_next(old, operation['replace_active'], changes), *changes]
                proposed = dict(old)
                seen = set()
                changed = []
                recorded_at = self.now()
                for change in changes:
                    kind, object_id = change.get("kind"), change.get("id")
                    require(kind in KINDS, "Unknown record kind")
                    require(isinstance(object_id, str) and object_id.strip(), "Record id is required")
                    key = (kind, object_id)
                    require(key not in seen, "Each record can appear only once per transaction")
                    seen.add(key)
                    version = old[key]["version"] if key in old else 0
                    require(type(change.get("expected_version")) is int and change["expected_version"] == version,
                            "Version conflict for " + kind + "/" + object_id + "; read current record and retry")
                    require(isinstance(change.get("data"), dict), "Record data must be an object")
                    require(isinstance(change.get("reason"), str) and change["reason"].strip(), "A change reason is required")
                    record = {"kind": kind, "id": object_id, "version": version + 1,
                              "data": change["data"], "updated_at": recorded_at}
                    proposed[key] = record
                    changed.append((record, change["reason"]))
                self._validate(old, proposed, changed)
                result = {"operation_id": operation_id, "committed": True, "replayed": False,
                          "changed": [{"kind": r["kind"], "id": r["id"], "version": r["version"]} for r, _ in changed]}
                conn.execute("INSERT INTO operations VALUES(?,?,?,?)",
                             (operation_id, fingerprint, recorded_at, canonical(result)))
                for record, reason in changed:
                    conn.execute("INSERT INTO objects VALUES(?,?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET "
                                 "version=excluded.version,payload=excluded.payload,updated_at=excluded.updated_at",
                                 (record["kind"], record["id"], record["version"], canonical(record["data"]), recorded_at))
                    conn.execute("INSERT INTO events(operation_id,kind,id,version,payload,reason,recorded_at) VALUES(?,?,?,?,?,?,?)",
                                 (operation_id, record["kind"], record["id"], record["version"], canonical(record["data"]), reason, recorded_at))
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        try:
            self.export()
            result["exported"] = True
        except (OSError, sqlite3.Error) as error:
            result["exported"] = False
            result["export_error"] = str(error)
        return result

    def _validate(self, old, proposed, changed):
        def get(kind, object_id):
            require((kind, object_id) in proposed, "Missing reference: " + kind + "/" + str(object_id))
            return proposed[(kind, object_id)]["data"]

        def evidence(ids, checked=False):
            require(isinstance(ids, list), "evidence_ids must be a list")
            results = [get("evidence", item) for item in ids]
            if checked:
                require(results and all(item.get("verification") in CHECKED for item in results),
                        "Checked evidence is required")
            return results

        tasks = [r["data"] for (kind, _), r in proposed.items() if kind == "task"]
        require(sum(t.get("status") in ACTIVE for t in tasks) <= 1, "Only one active learning task is allowed")
        for record in proposed.values():
            kind, object_id, data = record["kind"], record["id"], record["data"]
            previous = old.get((kind, object_id), {}).get("data")
            if kind == "task":
                require(data.get("task_id") == object_id, "task_id must match the record id")
                self._validate_task(data, previous, get)
            elif kind == "evidence":
                require(data.get("verification") in {"unverified", "inaccessible"} | CHECKED, "Invalid evidence verification")
                require(data.get("content") or data.get("location"), "Evidence needs content or a location")
                require(data.get("context_id"), "Evidence needs a context_id")
                require(type(data.get("independent")) is bool, "Evidence independent must be a boolean")
                require(data.get("ai_assistance") in {"none", "lookup", "hints", "drafting", "unknown"}, "Invalid AI assistance")
                if data["verification"] in CHECKED:
                    require(data.get("verification_note"), "Checked evidence needs a verification note")
            elif kind == "review":
                if previous:
                    require(previous == data, "Reviews are immutable; create a new review id for reassessment")
                task = get("task", data.get("task_id"))
                require(data.get("verdict") in VERDICTS, "Invalid verdict")
                checks = data.get("checks")
                require(isinstance(checks, list) and checks, "Review requires criterion checks")
                criteria = {item["id"]: item for item in task["criteria"]}
                require(len({c.get("criterion_id") for c in checks}) == len(checks), "Duplicate criterion checks")
                require({c.get("criterion_id") for c in checks} == set(criteria), "Review must check every criterion exactly once")
                for check in checks:
                    require(check.get("result") in {"met", "minor_gap", "not_met", "unknown"}, "Invalid criterion result")
                    require(check.get("reason"), "Each criterion check needs a reason")
                    evidence(check.get("evidence_ids", []), checked=check["result"] == "met")
                if data["verdict"] == "passed":
                    require(all(c["result"] == "met" for c in checks), "Passed review has unmet criteria")
                if data["verdict"] == "conditional":
                    require(all(c["result"] in {"met", "minor_gap"} for c in checks), "Conditional review has a major or unknown gap")
                    require(any(c["result"] == "minor_gap" for c in checks), "Conditional review must identify the remaining gap")
            elif kind == "ability":
                require(data.get("domain") in DOMAINS, "Unknown ability domain")
                require(data.get("level") in {None, "L1", "L2", "L3", "L4"}, "Invalid ability level")
                confidence = data.get("confidence")
                require(confidence in {"unassessed", "self_report", "provisional", "verified"}, "Invalid confidence")
                require((data.get("level") is None) == (confidence == "unassessed"), "Unknown level must be unassessed")
                items = evidence(data.get("evidence_ids", []), checked=confidence == "verified")
                if data.get("level") is not None:
                    require(data.get("rationale") and items, "Ability judgement needs rationale and evidence")
                if confidence == "verified":
                    require(all(item["independent"] for item in items), "Verified ability needs independent evidence")
                    if data["level"] in {"L3", "L4"}:
                        require(len({item["context_id"] for item in items}) >= 2,
                                "Verified L3/L4 needs independent evidence from two different contexts")
                if data.get("review_due"):
                    date.fromisoformat(data["review_due"])
            elif kind == "assessment":
                require(data.get("status") in {"pending", "in_progress", "deferred", "completed"}, "Invalid assessment status")
                questions = data.get("question_ids")
                answered = data.get("answered", {})
                skipped = data.get("skipped", [])
                require(isinstance(questions, list) and questions and len(set(questions)) == len(questions), "Invalid question_ids")
                require(isinstance(answered, dict) and isinstance(skipped, list), "Invalid assessment answers")
                require(set(answered) <= set(questions) and set(skipped) <= set(questions), "Unknown assessment question")
                require(not set(answered) & set(skipped), "Question cannot be both answered and skipped")
                for ids in answered.values():
                    evidence(ids, checked=True)
                if data["status"] == "completed":
                    require(set(answered) | set(skipped) == set(questions), "Assessment still has unanswered questions")
                    require(data.get("summary"), "Completed assessment needs a summary")
            elif kind == "profile":
                require(data.get("trigger") == "on_invocation", "Configured mode is on-invocation")
                require(data.get("supervision") == "moderate", "Supervision change requires confirmed preference")
                if previous and previous.get("career") != data.get("career"):
                    require(data.get("career_change_confirmation"), "Career changes require user confirmation evidence")
            elif kind == "resource":
                require(data.get("title") and data.get("purpose"), "Resource needs title and purpose")
                require(data.get("content") or data.get("source"), "Resource needs content or a source")
            elif kind == "reflection":
                require(data.get("period") and data.get("summary"), "Reflection needs period and summary")
                evidence(data.get("evidence_ids", []))

    def _validate_task(self, data, previous, get):
        gradient = data.get("gradient")
        require(type(gradient) is int and gradient in {1, 2, 3, 4, 5}, "Gradient must be an integer 1..5")
        budget = data.get("budget_minutes")
        require(type(budget) is int, "Budget must be an integer")
        valid_budget = budget == {1: 10, 2: 30, 3: 60, 4: 90}.get(gradient) if gradient != 5 else 120 <= budget <= 180
        require(valid_budget, "Budget does not match the selected gradient")
        for field in ("title", "topic", "goal", "career_link", "selection_reason", "first_action"):
            require(isinstance(data.get(field), str) and data[field].strip(), "Task needs " + field)
        for field in ("ability_ids", "steps", "deliverables", "criteria"):
            require(isinstance(data.get(field), list) and data[field], "Task needs non-empty " + field)
        for ability_id in data["ability_ids"]:
            get("ability", ability_id)
        require(data.get("status") in STATES, "Invalid task state")
        criteria = data["criteria"]
        require(all(isinstance(c, dict) and c.get("id") and c.get("text") for c in criteria), "Criteria need id and text")
        require(len({c["id"] for c in criteria}) == len(criteria), "Duplicate criteria ids")
        actual = data.get("actual_minutes")
        require(actual is None or (type(actual) in {int, float} and actual >= 0), "Actual minutes must be nonnegative or null")
        if data.get("due_at"):
            parse_time(data["due_at"])
            require(data.get("due_agreement"), "A deadline needs a user agreement note")
        if previous:
            require(data["status"] in TRANSITIONS[previous["status"]], "Invalid task state transition")
            if previous.get("criteria") != criteria:
                raise StoreError("Keep original criteria; pause/cancel and create a linked replacement task for a new scope")
            if previous["status"] == "passed" and data["status"] != "passed":
                require(data.get("reopen_reason"), "Reopening a passed task needs a correction reason")
            if previous.get("due_at") != data.get("due_at"):
                require(data.get("reschedule_reason") and data.get("due_agreement"), "Deadline change needs reason and agreement")
        else:
            require(data["status"] == "issued", "New tasks start as issued")
        if data["status"] in {"passed", "conditional", "needs_revision"}:
            review = get("review", data.get("review_id"))
            require(review.get("task_id") == data.get("task_id"), "Review belongs to a different task")
            expected = {"passed": {"passed"}, "conditional": {"conditional"}, "needs_revision": {"failed", "unverifiable"}}
            require(review["verdict"] in expected[data["status"]], "Task status conflicts with review verdict")

    def _snapshot(self, conn):
        records = list(self._objects(conn).values())
        now = datetime.now(self.zone)
        counts = {kind: sum(r["kind"] == kind for r in records) for kind in sorted(KINDS)}
        active, overdue, due_reviews = [], [], []
        for record in records:
            data = record["data"]
            if record["kind"] == "task":
                if data["status"] in ACTIVE:
                    active.append(record)
                    if data.get("due_at") and parse_time(data["due_at"]) < now:
                        overdue.append(record["id"])
            if record["kind"] == "ability" and data.get("review_due"):
                if date.fromisoformat(data["review_due"]) <= now.date():
                    due_reviews.append(record["id"])
        tasks = [r for r in records if r["kind"] == "task"]
        counts["passed_tasks"] = sum(r["data"]["status"] == "passed" for r in tasks)
        counts["conditional_tasks"] = sum(r["data"]["status"] == "conditional" for r in tasks)
        latest = sorted(records, key=lambda r: (r["updated_at"], r["id"]), reverse=True)
        return {"schema_version": 1, "generated_at": self.now(), "database": str(self.db),
                "counts": counts, "active_tasks": active, "overdue_task_ids": overdue,
                "review_due_ability_ids": due_reviews,
                "profiles": [r for r in records if r["kind"] == "profile"],
                "abilities": [r for r in records if r["kind"] == "ability"],
                "assessments": [r for r in records if r["kind"] == "assessment"],
                "recent_records": [r for r in latest if r["kind"] in {"task", "review", "resource", "reflection"}][:30]}

    def snapshot(self):
        with closing(self.connect()) as conn:
            conn.execute("BEGIN")
            return self._snapshot(conn)

    def records(self, kind=None, object_id=None, history=False, limit=50, offset=0):
        table = "events" if history else "objects"
        query, params = "SELECT * FROM " + table + " WHERE 1=1", []
        if kind:
            query += " AND kind=?"
            params.append(kind)
        if object_id:
            query += " AND id=?"
            params.append(object_id)
        query += " ORDER BY " + ("sequence DESC" if history else "updated_at DESC,kind,id") + " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with closing(self.connect()) as conn:
            result = [dict(row) for row in conn.execute(query, params)]
        for row in result:
            row["data"] = json.loads(row.pop("payload"))
        return result

    def export(self):
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(conn)
            archive = {"schema_version": 1, "exported_at": self.now(),
                       "records": list(self._objects(conn).values()),
                       "events": [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY sequence")],
                       "operations": [dict(r) for r in conn.execute("SELECT * FROM operations ORDER BY committed_at,id")]}
            atomic_text(self.root / "state.json", json.dumps(archive, ensure_ascii=False, indent=2) + "\n")
            atomic_text(self.root / "progress.md", self._progress(snapshot))
            conn.commit()

    def _progress(self, snapshot):
        labels = {"unassessed": "待评估", "self_report": "自报", "provisional": "暂定", "verified": "已验证"}
        status = {"issued": "未开始", "in_progress": "进行中", "submitted": "待验收", "needs_revision": "需修改",
                  "conditional": "有条件通过", "passed": "已通过", "paused": "暂停", "cancelled": "取消"}
        lines = ["# Tasks-NPC 学习进度", "", "更新时间：" + snapshot["generated_at"], "",
                 "每次调用时更新。本文件为数据库导出视图，不直接编辑。", "", "## 当前概况", "",
                 "- 已通过任务：" + str(snapshot["counts"]["passed_tasks"]),
                 "- 有条件通过：" + str(snapshot["counts"]["conditional_tasks"]),
                 "- 当前活动任务：" + str(len(snapshot["active_tasks"])), "", "## 能力画像", "",
                 "| 能力 | 等级 | 证据状态 |", "|---|---|---|"]
        for record in snapshot["abilities"]:
            data = record["data"]
            name = data.get("name", record["id"]).replace("|", "\\|").replace("\n", " ")
            lines.append("| " + name + " | " + (data["level"] or "未知") + " | " + labels[data["confidence"]] + " |")
        lines.extend(["", "## 能力摸底", ""])
        for record in snapshot["assessments"]:
            data = record["data"]
            lines.append("- " + record["id"] + "：" + data["status"] + "，已回答 " + str(len(data.get("answered", {}))) + "/" + str(len(data["question_ids"])))
        lines.extend(["", "## 当前任务", ""])
        if not snapshot["active_tasks"]:
            if any(record["data"]["status"] == "completed" for record in snapshot["assessments"]):
                lines.append("暂无活动任务。首次能力摸底已完成，可指定梯度领取任务。")
            else:
                lines.append("暂无活动任务。首次能力摸底待作答；用户也可直接指定梯度领取。")
        for record in snapshot["active_tasks"]:
            data = record["data"]
            lines.append("- " + record["id"] + "：" + data["title"] + "；" + status[data["status"]])
            lines.append("- 梯度：" + str(data["gradient"]) + "；预计 " + str(data["budget_minutes"]) + " 分钟")
            lines.append("- 截止：" + (data.get("due_at") or "未约定"))
            lines.append("- 第一步：" + data["first_action"])
        lines.extend(["", "## 到期提示", "", "- 逾期任务：" + ("、".join(snapshot["overdue_task_ids"]) or "无"),
                      "- 待复习能力点：" + ("、".join(snapshot["review_due_ability_ids"]) or "无"), "",
                      "完成数量、梯度和时长不直接等于能力增长。实际能力以可检查的证据为准。", ""])
        return "\n".join(lines)

    def integrity(self):
        with closing(self.connect()) as conn:
            return {"integrity_check": [r[0] for r in conn.execute("PRAGMA integrity_check")],
                    "foreign_key_errors": [list(r) for r in conn.execute("PRAGMA foreign_key_check")]}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=root / "config.json")
    parser.add_argument("--data-dir", type=Path, help="Override only for tests or explicit migration")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync", help="Publish reviewed learning records and retry pending pushes")
    sub.add_parser("context", help="Refresh the repository and read a bounded handoff").add_argument(
        "--next", dest="next_task", action="store_true", help="Discard prior task details")
    for name in ("init", "snapshot", "export", "backup", "integrity"):
        sub.add_parser(name)
    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("--file", required=True, type=Path)
    for name in ("list", "get", "history"):
        query = sub.add_parser(name)
        query.add_argument("--kind", choices=sorted(KINDS), required=name != "list")
        query.add_argument("--id", required=name == "get")
        query.add_argument("--limit", type=int, default=50)
        query.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    try:
        config = read_json(args.config)
        base = args.config.resolve().parent
        ledger = Ledger(args.data_dir or base / config["data_dir"], config["time_zone"])
        repository = {} if args.data_dir else config.get("repository", {})
        enabled = repository.get("enabled") is True
        if args.command in {"context", "sync", "apply"}:
            from repository import exchange
        if args.command in {"context", "sync"}:
            result = exchange(ledger, base, repository, write=args.command == "sync",
                              next_task=getattr(args, "next_task", False))
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result["sync"]["status"] in {"synced", "local_only"} else 2
        if args.command == "init":
            result = ledger.initialize(read_json(root / "assets" / "initial-state.json"))
        elif args.command == "apply":
            result = ledger.apply(read_json(args.file))
            if enabled:
                result["sync"] = exchange(ledger, base, repository, write=True)["sync"]
        elif args.command == "snapshot":
            result = ledger.snapshot()
        elif args.command == "export":
            ledger.export()
            result = {"exported": True, "directory": str(ledger.root)}
        elif args.command == "backup":
            result = {"backup": ledger.backup()}
        elif args.command == "integrity":
            result = ledger.integrity()
        else:
            require(1 <= args.limit <= 1000 and args.offset >= 0, "Invalid pagination")
            result = ledger.records(args.kind, args.id, args.command == "history", args.limit, args.offset)
            if args.command == "get":
                require(result, "Record not found")
                result = result[0]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "apply" and enabled and result["sync"]["status"] != "synced":
            return 2
    except (StoreError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

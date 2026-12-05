"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10, isolation_level=None)

    @contextmanager
    def edit(self, *modules):
        """Open one immediate write transaction for one or more modules.

        Cross-module operations (for example checking readings while creating a
        backfill order) must share this transaction, otherwise a gateway write
        and an operator dispatch can both pass their own existence check.
        """
        if not modules:
            raise ValueError("edit() 至少需要一个模块")
        active = self.active.get()
        if active is not None:
            # 已被外层事务包含：直接复用同一快照，避免同一线程重复加写锁。
            db, records = active
            missing = [module for module in modules if module not in records]
            for module in missing:
                db.execute(
                    "INSERT OR IGNORE INTO modules(name, records) VALUES (?,?)",
                    (module, "[]"),
                )
                records[module] = self.read(db, module)
            yield records
            return
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            records = {}
            try:
                for module in modules:
                    # Modules added after the first start-up do not have a seed
                    # row yet; create it inside the same transaction so the
                    # write at the end is never silently lost.
                    db.execute(
                        "INSERT OR IGNORE INTO modules(name, records) VALUES (?,?)",
                        (module, "[]"),
                    )
                    records[module] = self.read(db, module)
                token = self.active.set((db, records))
                committed = False
                try:
                    yield records
                    for module in modules:
                        db.execute(
                            "UPDATE modules SET records=? WHERE name=?",
                            (json.dumps(records[module], ensure_ascii=False), module),
                        )
                    db.execute("COMMIT")
                    committed = True
                finally:
                    self.active.reset(token)
                    if not committed and db.in_transaction:
                        db.execute("ROLLBACK")
            except BaseException:
                if db.in_transaction and not committed:
                    db.execute("ROLLBACK")
                raise

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def rows(self, module):
        active = self.active.get()
        if active:
            db, records = active
            if module in records:
                return records[module]
            return self.read(db, module)
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            try:
                return self.read(db, module)
            finally:
                if db.in_transaction:
                    db.execute("ROLLBACK")

    def module_names(self):
        with closing(self.connect()) as db:
            return sorted(
                name for (name,) in db.execute("SELECT name FROM modules")
            )

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()

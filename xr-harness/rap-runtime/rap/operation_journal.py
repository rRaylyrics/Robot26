"""Bounded local receipts for native actuator operations."""
from contextlib import closing
from pathlib import Path
import sqlite3
import os

from .protocol import rap_pb2 as pb


class Journal:
    def __init__(self, path, runtime_id, boot_id, *, limit=2048):
        self.path = Path(path)
        self.boot_id = boot_id
        self.limit = limit
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS owner (id INTEGER PRIMARY KEY CHECK (id=1), runtime_id TEXT)')
            db.execute('INSERT OR IGNORE INTO owner VALUES (1, ?)', (runtime_id,))
            if db.execute('SELECT runtime_id FROM owner').fetchone()[0] != runtime_id:
                raise ValueError('operation journal belongs to a different runtime_id')
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                seq INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
                operation_id TEXT UNIQUE NOT NULL, boot_id TEXT NOT NULL,
                terminal INTEGER NOT NULL DEFAULT 0, body BLOB NOT NULL)""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def begin(self, status):
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO receipts (request_id, operation_id, boot_id, body) VALUES (?, ?, ?, ?)',
                       (status.request_id, status.operation_id, self.boot_id, status.SerializeToString()))
            db.execute("""DELETE FROM receipts WHERE seq IN (
                SELECT seq FROM receipts WHERE terminal=1 OR boot_id<>?
                ORDER BY seq LIMIT MAX(0, (SELECT COUNT(*) FROM receipts) - ?))""",
                       (self.boot_id, self.limit))

    def save(self, status):
        with closing(self.connect()) as db, db:
            changed = db.execute('UPDATE receipts SET body=?, terminal=? WHERE operation_id=? AND boot_id=?',
                                 (status.SerializeToString(), status.receipt.terminal_recorded,
                                  status.operation_id, self.boot_id)).rowcount
            if changed != 1:
                raise sqlite3.DatabaseError('operation receipt disappeared')

    def contains(self, request_id):
        with closing(self.connect()) as db:
            return db.execute('SELECT 1 FROM receipts WHERE request_id=?', (request_id,)).fetchone() is not None

    def lookup(self, query):
        identifier = query.WhichOneof('identifier')
        if identifier not in ('request_id', 'operation_id'):
            raise ValueError('operation query requires an identifier')
        with closing(self.connect()) as db:
            row = db.execute(f'SELECT body FROM receipts WHERE {identifier}=?',
                             (getattr(query, identifier),)).fetchone()
        if row is None:
            return None
        status = pb.OperationStatus.FromString(row[0])
        status.receipt.recovered = True
        if not status.receipt.terminal_recorded:
            status.status = 'unknown'
            status.receipt.outcome_unknown = True
            status.receipt.cleanup_unconfirmed = True
            status.error = 'Operation was recorded without a terminal result'
        return status


def receipt_snapshot(status, *, terminal):
    # Persist confirmed counters, identity and terminal status. Request payloads,
    # images, freeform vendor results, and error strings stay out of the journal.
    return pb.OperationStatus(
        operation_id=status.operation_id, request_id=status.request_id,
        status=status.status if terminal else 'running', targets=status.targets,
        accepted_sequence=status.accepted_sequence, executed_sequence=status.executed_sequence,
        published_steps=status.published_steps, published_unix_ms=status.published_unix_ms,
        observation_unix_ms=status.observation_unix_ms,
        receipt=pb.OperationReceipt(boot_id=status.receipt.boot_id, terminal_recorded=terminal,
                                    cleanup_unconfirmed=status.receipt.cleanup_unconfirmed))

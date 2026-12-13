"""Bundled only for an explicit, conversation-private SDK database."""

from datetime import UTC


def install_session_database(turn, proxy, path, Failure):
    import base64
    import hashlib
    import os
    import sqlite3
    import zlib
    from contextlib import closing
    from datetime import datetime

    # Each SDK turn owns its interpreter. Keep one connection alive even if
    # application repositories open and close a connection per statement.
    uri = f"file:livetxt-session-{id(turn):x}?mode=memory&cache=shared"

    def open_memory(name, **kwargs):
        turn.sqlite_uri = name
        try:
            return sqlite3.connect(name, uri=True, **kwargs)
        finally:
            turn.sqlite_uri = None

    anchor = open_memory(uri)
    limit = 1024 * 1024
    seed = turn.journal.request.get("sqlite_seed")
    if seed:
        # Only the parent can accept a seed, after verifying a closed state.
        raw = zlib.decompressobj()
        image = raw.decompress(base64.b64decode(seed, validate=True), limit + 1)
        if len(image) > limit or not raw.eof or raw.unused_data:
            turn.reject(Failure("Invalid session database snapshot", 409))
        with closing(open_memory(":memory:")) as source:
            source.deserialize(image)
            source.backup(anchor)
    anchor.execute("PRAGMA max_page_count=256")
    anchor.execute("PRAGMA secure_delete=ON")

    def reject(message):
        # Errors in SQLite callbacks are otherwise converted to DatabaseError
        # and can disappear inside application exception handlers.
        turn.reject(Failure(message, 409))

    def authorize(action, arg, detail, db, source):
        if action in (
            sqlite3.SQLITE_ATTACH,
            sqlite3.SQLITE_DETACH,
            sqlite3.SQLITE_CREATE_VTABLE,
            sqlite3.SQLITE_DROP_VTABLE,
        ):
            reject("Session SQLite cannot access external databases")
        if action == sqlite3.SQLITE_PRAGMA and arg.lower() not in (
            "foreign_keys",
            "table_info",
            "table_xinfo",
            "index_list",
            "index_info",
        ):
            reject("Unsupported session SQLite pragma")
        if action == sqlite3.SQLITE_FUNCTION and detail.lower() in (
            "random",
            "randomblob",
            "date",
            "time",
            "julianday",
            "unixepoch",
            "strftime",
            "load_extension",
        ):
            reject("Unsupported session SQLite function")
        return sqlite3.SQLITE_OK

    def record_time():
        try:
            return turn.journal.record(
                "sqlite.now",
                [],
                None
                if turn.journal.replaying
                else datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
            )
        except Failure as exc:
            turn.reject(exc)

    def clock(*args):
        if args != ("now",):
            reject("Session SQLite supports datetime('now') only")
        return record_time()

    def deny_function(*args):
        reject("Unsupported session SQLite function")

    def normalize(value):
        name = os.fspath(value)
        if (
            not isinstance(name, str)
            or os.path.isabs(name)
            or ".." in name.split(os.sep)
        ):
            reject("Invalid session SQLite path")
        return os.path.normpath(name)

    def bounded(operation):
        def checked(self, *args, **kw):
            try:
                return operation(self, *args, **kw)
            except sqlite3.Error as exc:
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                    reject("Session SQLite page limit exceeded")
                raise

        return checked

    class Cursor(sqlite3.Cursor):
        execute = bounded(sqlite3.Cursor.execute)
        executemany = bounded(sqlite3.Cursor.executemany)
        executescript = bounded(sqlite3.Cursor.executescript)

    class Connection(sqlite3.Connection):
        def cursor(self, factory=sqlite3.Cursor):
            if factory is sqlite3.Cursor:
                factory = Cursor
            elif not isinstance(factory, type) or not issubclass(
                factory, sqlite3.Cursor
            ):
                reject("Expected a SQLite cursor class")
            else:

                class CheckedCursor(factory):
                    execute = bounded(factory.execute)
                    executemany = bounded(factory.executemany)
                    executescript = bounded(factory.executescript)

                factory = CheckedCursor
            return super().cursor(factory)

        enable_load_extension = load_extension = deny_function

        execute = bounded(sqlite3.Connection.execute)
        executemany = bounded(sqlite3.Connection.executemany)
        executescript = bounded(sqlite3.Connection.executescript)

        def set_authorizer(self, *args, **kwargs):
            reject("Session SQLite requires its authorizer")

        def deserialize(self, *args, **kwargs):
            reject("Session SQLite only accepts signed state")

    def connect(database, *args, **kwargs):
        if (
            normalize(database) != path
            or args
            or set(kwargs)
            - {"timeout", "isolation_level", "check_same_thread", "autocommit"}
        ):
            reject("Expected the declared session SQLite path and supported options")
        db = open_memory(uri, factory=Connection, **kwargs)
        db.execute("PRAGMA temp_store=MEMORY")
        # SQLite does not report every DEFAULT expression to its authorizer.
        # Override the built-ins at evaluation time as well.
        db.create_function("datetime", -1, clock)
        db.create_function("current_timestamp", 0, record_time)
        db.create_function("current_date", 0, lambda: record_time()[:10])
        db.create_function("current_time", 0, lambda: record_time()[11:])
        for name, count in (
            ("random", 0),
            ("randomblob", 1),
            ("time", -1),
            ("date", -1),
            ("julianday", -1),
            ("unixepoch", -1),
            ("strftime", -1),
            ("timediff", 2),
        ):
            db.create_function(name, count, deny_function)
        sqlite3.Connection.set_authorizer(db, authorize)
        return db

    def mkdir(directory, mode=0o777, parents=False, exist_ok=False):
        if normalize(directory) != (os.path.dirname(path) or ".") or not exist_ok:
            reject("Only the session SQLite parent is virtual")

    def image():
        try:
            if not anchor.execute("PRAGMA page_count").fetchone()[0]:
                return b""
            # Check for outstanding writers rather than exporting a partial transaction.
            anchor.execute("BEGIN IMMEDIATE")
            try:
                data = anchor.serialize()
            finally:
                anchor.rollback()
        except sqlite3.Error:
            reject("Session SQLite has an unfinished or unsupported transaction")
        if len(data) > limit:
            turn.reject(Failure("Session database exceeds 1 MiB", 413))
        return data

    def checkpoint():
        turn.journal.record("sqlite.checkpoint", hashlib.sha256(image()).hexdigest())

    def export():
        data = image()
        return base64.b64encode(zlib.compress(data)).decode("ascii") if data else ""

    turn.sqlite_close = anchor.close
    turn.sqlite_export = export
    turn.modules["sqlite3"] = proxy(sqlite3, connect=connect)
    turn.sqlite_mkdir = mkdir
    turn.sqlite_makedirs = lambda name, mode=0o777, exist_ok=False: mkdir(
        name, mode, True, exist_ok
    )
    turn.sqlite_checkpoint = checkpoint

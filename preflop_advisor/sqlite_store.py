#!/usr/bin/env python3
"""Per-tree-folder SQLite hand-lookup store.

Each Monker tree folder gets one `preflop.db`, built lazily on first access
behind a modal Tk progress dialog. Only the .rng files the advisor actually
queries are ingested. Once built, the DB is treated as authoritative: there is
no staleness check against the .rng files (the user is offered the chance to
delete them after conversion to reclaim disk).

Public surface used by the rest of the app:
    get_store(tree_folder, tree_infos, tree_reader_configs) -> TreeStore
    set_tk_parent(widget)
    TreeStore.has_file(basename) -> bool
    TreeStore.lookup_hand(basename, hand) -> (freq, ev) | None
    TreeStore.get_all_hands(basename) -> list[(hand, freq, ev)]
"""

import glob
import logging
import os
import sqlite3
import threading

from preflop_advisor.hand_convert_helper import normalize_monker_hand

DB_NAME = "preflop.db"
SCHEMA_VERSION = "1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS hands (
    filename TEXT NOT NULL,   -- basename only, e.g. "UTG.Raise100.CO.Call.rng"
    hand     TEXT NOT NULL,   -- canonical Monker hand string
    freq     REAL NOT NULL,
    ev       REAL NOT NULL,
    PRIMARY KEY (filename, hand)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_DB_CONNECTIONS = {}
_TK_PARENT = None


# ---------------------------------------------------------------------------
# .rng parsing (header-tolerant: Monker 1 and Monker 2)
# ---------------------------------------------------------------------------

def _parse_rng_file(full_path):
    """Yield (hand, freq, ev). Header-tolerant: works for Monker 1 and Monker 2
    exports regardless of whether a leading header line is present.

    A non-empty line without ';' is a (pending) hand; the next line with ';' is
    its info. Anything that doesn't fit a pair -- including a leading header of
    either format -- is skipped.

    Hand strings are normalized to a single canonical ordering so Monker 1 and
    Monker 2 exports key identically and match the advisor's `convert_hand`
    lookups (see normalize_monker_hand).
    """
    with open(full_path, "r") as f:
        pending_hand = None
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            if ";" in line:
                if pending_hand is None:
                    continue                 # header/info with no hand -> skip
                parts = line.split(";")
                try:
                    freq = float(parts[0])
                    ev = float(parts[1])
                except (ValueError, IndexError):
                    pending_hand = None
                    continue
                yield normalize_monker_hand(pending_hand), freq, ev
                pending_hand = None
            else:
                pending_hand = line          # remember hand, wait for its info


# ---------------------------------------------------------------------------
# Collecting the needed filenames (before the DB exists)
# ---------------------------------------------------------------------------

class _FilesystemProbe:
    """Store look-alike used only while collecting needed filenames, before the
    DB exists. Records every basename the advisor asks about."""

    def __init__(self, tree_folder):
        self.tree_folder = tree_folder
        self.requested = set()

    def has_file(self, basename):
        self.requested.add(basename)
        return os.path.isfile(os.path.join(self.tree_folder, basename))

    def lookup_hand(self, basename, hand):
        self.requested.add(basename)
        return (0.0, 0.0)          # value irrelevant during collection

    def get_all_hands(self, basename):
        self.requested.add(basename)
        return []


def collect_needed_filenames(tree_folder, tree_infos, tree_reader_configs):
    """Drive the real grid (overview + every position) with a filesystem probe
    and return the set of basenames the advisor would ever query."""
    from preflop_advisor.tree_reader import TreeReader   # local import: avoid cycle

    probe = _FilesystemProbe(tree_folder)

    full = tree_reader_configs["Positions"].split(",")
    positions = full[:tree_infos["plrs"]]
    positions.reverse()

    dummy = {"nl": "AsKs", "plo": "AsKsQdJd", "plo8": "AsKsQdJd",
             "plo5": "AsKsQdJdTc"}.get(
                 tree_infos["game"].lower().strip(), "AsKsQdJd")

    # inject probe so ActionProcessor's get_store(...) returns it instead of
    # building a DB (avoids the conversion-recursion trap).
    _DB_CONNECTIONS[tree_folder] = probe
    try:
        for position in ["X"] + positions:
            TreeReader(dummy, position, tree_infos,
                       tree_reader_configs).get_results()
    finally:
        _DB_CONNECTIONS.pop(tree_folder, None)
    return probe.requested


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def convert_tree_to_sqlite(tree_folder, needed_filenames, progress_callback=None):
    """Build preflop.db from ONLY the needed basenames. Atomic via rename."""
    present = [
        os.path.join(tree_folder, name)
        for name in sorted(needed_filenames)
        if os.path.isfile(os.path.join(tree_folder, name))
    ]
    total = len(present)
    if total == 0:
        logging.warning("No needed .rng files found in %s", tree_folder)

    tmp_path = os.path.join(tree_folder, DB_NAME + ".tmp")
    final_path = os.path.join(tree_folder, DB_NAME)
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        with conn:
            for index, full_path in enumerate(present):
                basename = os.path.basename(full_path)
                try:
                    rows = [(basename, h, f, e)
                            for h, f, e in _parse_rng_file(full_path)]
                except EnvironmentError as e:
                    logging.error("Failed reading %s: %s", full_path, e)
                    rows = []
                if rows:
                    conn.executemany(
                        "INSERT OR REPLACE INTO hands(filename, hand, freq, ev) "
                        "VALUES (?,?,?,?)",
                        rows,
                    )
                if progress_callback is not None:
                    progress_callback(index + 1, total)
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("schema_version", SCHEMA_VERSION))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                ("file_count", str(total)))
    finally:
        conn.close()
    os.replace(tmp_path, final_path)        # atomic publish
    # NOTE: deletion is NOT done here -- it's prompted from the GUI layer after
    # the dialog closes, so the confirmation has a window to parent to.


# ---------------------------------------------------------------------------
# Deleting the .rng files after a successful build (with confirmation)
# ---------------------------------------------------------------------------

def _delete_rng_files(tree_folder):
    deleted = 0
    for path in glob.glob(os.path.join(tree_folder, "*.rng")):
        try:
            os.remove(path)
            deleted += 1
        except OSError as e:
            logging.warning("Could not delete %s: %s", path, e)
    return deleted


def _prompt_delete_rng(tree_folder, tk_parent):
    remaining = glob.glob(os.path.join(tree_folder, "*.rng"))
    if not remaining:
        return
    if tk_parent is None:
        return                              # headless/CLI build: never auto-delete
    import tkinter.messagebox as messagebox
    confirmed = messagebox.askyesno(
        title="Delete range files?",
        message=(
            "preflop.db was built successfully for:\n{}\n\n"
            "Delete the {} .rng range files to reclaim disk?\n"
            "(preflop.db is authoritative; this cannot be undone.)"
        ).format(tree_folder, len(remaining)),
        parent=tk_parent,
    )
    if confirmed:
        _delete_rng_files(tree_folder)


# ---------------------------------------------------------------------------
# Progress dialog
# ---------------------------------------------------------------------------

class ConversionProgressDialog:
    """Modal Toplevel with a determinate progress bar, pumped from the main
    thread (conversion runs synchronously, calling update() per file)."""

    def __init__(self, tk_parent, tree_folder, total):
        import tkinter as tk
        from tkinter import ttk

        self.top = tk.Toplevel(tk_parent)
        self.top.title("Building preflop database")
        self.top.resizable(False, False)

        tk.Label(self.top, text="Building preflop.db for:").pack(
            padx=20, pady=(15, 0))
        tk.Label(self.top, text=tree_folder, fg="gray30").pack(padx=20)

        self.total = max(total, 1)
        self.bar = ttk.Progressbar(
            self.top, orient="horizontal", length=380,
            mode="determinate", maximum=self.total)
        self.bar.pack(padx=20, pady=10)

        self.label_var = tk.StringVar(value="0 / {} files".format(total))
        tk.Label(self.top, textvariable=self.label_var).pack(padx=20, pady=(0, 15))

        self.top.grab_set()                 # make modal
        self.top.update()

    def update(self, done, total):
        self.bar["value"] = done
        self.label_var.set("{} / {} files".format(done, total))
        self.top.update()

    def close(self):
        try:
            self.top.grab_release()
        except Exception:
            pass
        self.top.destroy()


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

class TreeStore:
    def __init__(self, tree_folder):
        self.tree_folder = tree_folder
        self.db_path = os.path.join(tree_folder, DB_NAME)
        self._conn = None
        self._filenames = None          # set of distinct basenames, cached
        self._lock = threading.Lock()

    def _open(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA mmap_size=268435456")   # 256 MiB memory-map
        return conn

    def _load_filenames(self):
        cur = self._conn.execute("SELECT DISTINCT filename FROM hands")
        self._filenames = {row[0] for row in cur.fetchall()}

    def ensure_ready(self, tree_infos, tree_reader_configs, tk_parent=None):
        if not os.path.exists(self.db_path):
            needed = collect_needed_filenames(
                self.tree_folder, tree_infos, tree_reader_configs)
            total = sum(1 for n in needed
                        if os.path.isfile(os.path.join(self.tree_folder, n)))
            dialog = (ConversionProgressDialog(tk_parent, self.tree_folder, total)
                      if tk_parent else None)
            try:
                convert_tree_to_sqlite(
                    self.tree_folder, needed,
                    progress_callback=(dialog.update if dialog else None))
            finally:
                if dialog:
                    dialog.close()
            _prompt_delete_rng(self.tree_folder, tk_parent)
        if self._conn is None:
            self._conn = self._open()
            self._load_filenames()

    def has_file(self, basename):
        return self._filenames is not None and basename in self._filenames

    def lookup_hand(self, basename, hand):
        with self._lock:
            cur = self._conn.execute(
                "SELECT freq, ev FROM hands WHERE filename=? AND hand=?",
                (basename, hand))
            row = cur.fetchone()
        return (row[0], row[1]) if row else None

    def get_all_hands(self, basename):
        with self._lock:
            cur = self._conn.execute(
                "SELECT hand, freq, ev FROM hands WHERE filename=?", (basename,))
            return cur.fetchall()


# ---------------------------------------------------------------------------
# Lazy build entry points
# ---------------------------------------------------------------------------

def set_tk_parent(widget):
    global _TK_PARENT
    _TK_PARENT = widget


def get_store(tree_folder, tree_infos=None, tree_reader_configs=None):
    store = _DB_CONNECTIONS.get(tree_folder)
    if isinstance(store, _FilesystemProbe):
        return store                        # mid-collection: hand back the probe
    if store is None:
        store = TreeStore(tree_folder)
        store.ensure_ready(tree_infos, tree_reader_configs, tk_parent=_TK_PARENT)
        _DB_CONNECTIONS[tree_folder] = store
    return store

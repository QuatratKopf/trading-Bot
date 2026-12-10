"""SQLite-Speicher für Signale, Positionen und Ereignisse."""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    ticker TEXT, root TEXT, contract TEXT, side TEXT, setup TEXT,
    entry REAL, sl REAL, tp REAL, qty INTEGER, risk_usd REAL,
    flags TEXT, status TEXT, reason TEXT, expires REAL,
    is_test INTEGER DEFAULT 0, raw TEXT, bar_time REAL, mgmt TEXT, confs TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    signal_id TEXT, broker TEXT, root TEXT, contract TEXT, side TEXT, setup TEXT,
    qty INTEGER, entry REAL, sl REAL, tp REAL, initial_sl REAL,
    opened REAL, closed REAL, exit REAL, pnl REAL,
    status TEXT, close_reason TEXT, broker_ref TEXT, is_test INTEGER DEFAULT 0, bar_time REAL,
    source TEXT, trade_day TEXT, note TEXT, mgmt TEXT, best REAL, exit_bar REAL, journal TEXT, shots TEXT, ghost_status TEXT, ghost_sl REAL, ghost_tp REAL, ghost_exit REAL, ghost_r REAL, ghost_how TEXT, exit_cat TEXT, confs TEXT
);
CREATE TABLE IF NOT EXISTS shadow (
    id TEXT PRIMARY KEY,
    signal_id TEXT, setup TEXT, fam TEXT, side TEXT,
    entry REAL, sl REAL, tp REAL, opened REAL, closed REAL, exit REAL, r REAL,
    status TEXT, ny_hour INTEGER, ny_weekday INTEGER, bar_time REAL, ctx TEXT
);
CREATE TABLE IF NOT EXISTS simtrades (
    id TEXT PRIMARY KEY,
    signal_id TEXT, strat TEXT, setup TEXT, fam TEXT, side TEXT,
    entry REAL, sl REAL, tp REAL, opened REAL, closed REAL, exit REAL, r REAL,
    status TEXT, bar_time REAL, reason TEXT, usd_pp REAL, tf REAL
);
CREATE TABLE IF NOT EXISTS variants (
    id TEXT PRIMARY KEY,
    shadow_id TEXT, setup TEXT, fam TEXT, side TEXT, var TEXT,
    entry REAL, stop REAL, risk REAL, tp REAL, best REAL,
    opened REAL, closed REAL, exit REAL, r REAL, status TEXT, bar_time REAL
);
CREATE TABLE IF NOT EXISTS bars (
    id TEXT PRIMARY KEY,
    fam TEXT, t REAL, o REAL, h REAL, l REAL, c REAL
);
CREATE TABLE IF NOT EXISTS bars1 (
    id TEXT PRIMARY KEY,
    fam TEXT, t REAL, o REAL, h REAL, l REAL, c REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, level TEXT, text TEXT
);
"""


class DB:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.on_log = None
        self.path = path
        self.con = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.con.row_factory = sqlite3.Row
        try:   # WAL: Lesen und Schreiben blockieren sich nicht gegenseitig
            self.con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        with self.lock:
            self.con.executescript(SCHEMA)
            self._migrate()
            self.con.execute("CREATE INDEX IF NOT EXISTS bars_ft ON bars (fam, t)")
            self.con.execute("CREATE INDEX IF NOT EXISTS bars1_ft ON bars1 (fam, t)")
            self.con.commit()

    def _migrate(self):
        """Fehlende Spalten nach einem Update ergänzen, ohne Daten zu verlieren."""
        import re
        for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\);", SCHEMA, re.S):
            have = {r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}
            for col in body.split(","):
                parts = col.strip().split(None, 1)
                if len(parts) == 2 and parts[0] not in have and "PRIMARY KEY" not in parts[1]:
                    self.con.execute(f"ALTER TABLE {table} ADD COLUMN {parts[0]} {parts[1]}")

    def _exec(self, sql, args=()):
        with self.lock:
            cur = self.con.execute(sql, args)
            self.con.commit()
            return cur

    def read(self, sql, args=()):
        """Große Lese-Abfragen (Kerzen) über eine eigene Verbindung als einfache Tupel –
        sperrt nichts, damit Webhooks und die Oberfläche währenddessen weiterlaufen."""
        con = sqlite3.connect(self.path, timeout=30)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        r = self.rows(sql, args)
        return r[0] if r else None

    # --- Signale ---
    def add_signal(self, s):
        cols = list(s.keys())
        vals = [json.dumps(v) if isinstance(v, (list, dict)) else v for v in s.values()]
        self._exec(f"INSERT INTO signals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)

    def update_signal(self, sid, **kw):
        if not kw:
            return
        sets = ",".join(f"{k}=?" for k in kw)
        vals = [json.dumps(v) if isinstance(v, (list, dict)) else v for v in kw.values()]
        self._exec(f"UPDATE signals SET {sets} WHERE id=?", vals + [sid])

    def signal(self, sid):
        return self._decode_signal(self.one("SELECT * FROM signals WHERE id=?", (sid,)))

    def signals(self, limit=60):
        return [self._decode_signal(r) for r in self.rows("SELECT * FROM signals ORDER BY ts DESC LIMIT ?", (limit,))]

    def pending(self):
        return [self._decode_signal(r) for r in self.rows("SELECT * FROM signals WHERE status='offen' ORDER BY ts DESC")]

    @staticmethod
    def _decode_signal(r):
        if r and r.get("flags"):
            try:
                r["flags"] = json.loads(r["flags"])
            except ValueError:
                r["flags"] = []
        elif r:
            r["flags"] = []
        if r:
            r.pop("raw", None)
        return r

    # --- Positionen ---
    def add_position(self, p):
        cols = list(p.keys())
        vals = [json.dumps(v) if isinstance(v, dict) else v for v in p.values()]
        self._exec(f"INSERT INTO positions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)

    def update_position(self, pid, **kw):
        sets = ",".join(f"{k}=?" for k in kw)
        vals = [json.dumps(v) if isinstance(v, dict) else v for v in kw.values()]
        self._exec(f"UPDATE positions SET {sets} WHERE id=?", vals + [pid])

    def position(self, pid):
        return self._decode_pos(self.one("SELECT * FROM positions WHERE id=?", (pid,)))

    def open_positions(self):
        return [self._decode_pos(r) for r in self.rows("SELECT * FROM positions WHERE status='offen' ORDER BY opened")]

    def closed_positions(self, limit=5000):
        return [self._decode_pos(r) for r in self.rows(
            "SELECT * FROM positions WHERE status='geschlossen' ORDER BY closed LIMIT ?", (limit,))]

    @staticmethod
    def _decode_pos(r):
        if r:
            try:
                r["broker_ref"] = json.loads(r["broker_ref"]) if r.get("broker_ref") else {}
            except ValueError:
                r["broker_ref"] = {}
        return r

    def reset_trades(self, broker):
        self._exec("DELETE FROM positions WHERE broker=?", (broker,))

    # --- Schatten-Trades (jedes Signal wird simuliert, auch abgelehnte) ---
    def add_shadow(self, s):
        cols = list(s.keys())
        self._exec(f"INSERT INTO shadow ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(s.values()))

    def update_shadow(self, sid, **kw):
        sets = ",".join(f"{k}=?" for k in kw)
        self._exec(f"UPDATE shadow SET {sets} WHERE id=?", list(kw.values()) + [sid])

    def archive_learning(self, stamp):
        """Schatten-Trades und Varianten wegräumen (bleiben als Sicherungs-Tabellen in der Datenbank), neu und leer anlegen."""
        with self.lock:
            for tb in ("shadow", "variants"):
                self.con.execute(f"ALTER TABLE {tb} RENAME TO {tb}_alt_{stamp}")
            self.con.executescript(SCHEMA)
            self.con.commit()

    def open_shadows(self):
        return self.rows("SELECT * FROM shadow WHERE status='offen'")

    def closed_shadows(self):
        return self.rows("SELECT * FROM shadow WHERE status='geschlossen' ORDER BY closed")

    # --- Varianten-Labor ---
    def add_variants(self, rows):
        if not rows:
            return
        cols = list(rows[0].keys())
        with self.lock:
            self.con.executemany(f"INSERT INTO variants ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                 [list(r.values()) for r in rows])
            self.con.commit()

    def add_sim(self, s):
        cols = list(s.keys())
        self._exec(f"INSERT INTO simtrades ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(s.values()))

    def open_sims(self):
        return self.rows("SELECT * FROM simtrades WHERE status='offen'")

    def update_sim(self, sid, **kw):
        sets = ",".join(f"{k}=?" for k in kw)
        self._exec(f"UPDATE simtrades SET {sets} WHERE id=?", list(kw.values()) + [sid])

    def backup_bars(self, fam, src):
        """Kerzen einer Quelle vor einer Änderung sichern (Tabelle bars_backup, nichts geht verloren)."""
        with self.lock:
            self.con.execute("CREATE TABLE IF NOT EXISTS bars_backup (tbl TEXT, src TEXT, saved REAL, fam TEXT, t REAL, o REAL, h REAL, l REAL, c REAL)")
            now = time.time()
            n = 0
            for tbl in ("bars", "bars1"):
                # nur Kerzen sichern, die von dieser Quelle noch nicht gesichert sind (sonst wächst die Datenbank bei jedem Wechsel)
                mx = self.con.execute("SELECT MAX(t) FROM bars_backup WHERE tbl=? AND src=? AND fam=?", (tbl, src, fam)).fetchone()[0]
                n += self.con.execute(f"INSERT INTO bars_backup SELECT ?, ?, ?, fam, t, o, h, l, c FROM {tbl} WHERE fam=? AND t>?",
                                      (tbl, src, now, fam, mx if mx is not None else -1)).rowcount
            self.con.commit()
            return n

    def restore_bars(self, fam, src, delta=None, min_n=150):
        """Wechsel zurück auf eine Quelle, deren Kerzen gesichert sind: diese wieder einsetzen statt neu zu sammeln.
        Kerzen der anderen Quelle, die neuer sind als die Sicherung, werden um delta angeglichen übernommen (keine Lücke).
        Vorher ist alles in bars_backup gesichert. Rückgabe: Anzahl Chart-Kerzen oder 0 (keine brauchbare Sicherung)."""
        names = tuple(dict.fromkeys([src, str(src).split("@")[0]]))   # auch Sicherungen von früher (ohne Zeiteinheit)
        q = ",".join("?" * len(names))
        with self.lock:
            try:
                have = self.con.execute(f"SELECT COUNT(DISTINCT t), MAX(t) FROM bars_backup WHERE tbl='bars' AND src IN ({q}) AND fam=?",
                                        (*names, fam)).fetchone()
            except sqlite3.OperationalError:
                return 0
            if not have or (have[0] or 0) < min_n:
                return 0
            for tbl in ("bars", "bars1"):
                mx = self.con.execute(f"SELECT MAX(t) FROM bars_backup WHERE tbl=? AND src IN ({q}) AND fam=?", (tbl, *names, fam)).fetchone()[0]
                newer = []
                if delta is not None and mx is not None:
                    newer = self.con.execute(f"SELECT t, o, h, l, c FROM {tbl} WHERE fam=? AND t>? ORDER BY t", (fam, mx)).fetchall()
                self.con.execute(f"DELETE FROM {tbl} WHERE fam=?", (fam,))
                # je Zeitpunkt die zuletzt gesicherte Kerze
                self.con.execute(f"INSERT OR REPLACE INTO {tbl} (id, fam, t, o, h, l, c) SELECT ? || CAST(CAST(t AS INTEGER) AS TEXT), fam, t, o, h, l, c "
                                 f"FROM (SELECT fam, t, o, h, l, c, ROW_NUMBER() OVER (PARTITION BY t ORDER BY saved DESC) AS rn FROM bars_backup "
                                 f"WHERE tbl=? AND src IN ({q}) AND fam=?) WHERE rn=1", (fam, tbl, *names, fam))
                if newer:
                    self.con.executemany(f"INSERT OR REPLACE INTO {tbl} (id, fam, t, o, h, l, c) VALUES (?,?,?,?,?,?,?)",
                                         [(f"{fam}{int(r[0])}", fam, r[0], r[1] + delta, r[2] + delta, r[3] + delta, r[4] + delta) for r in newer])
            self.con.commit()
            return have[0]

    def shift_bars(self, fam, delta):
        with self.lock:
            for tbl in ("bars", "bars1"):
                self.con.execute(f"UPDATE {tbl} SET o=o+?, h=h+?, l=l+?, c=c+? WHERE fam=?", (delta, delta, delta, delta, fam))
            self.con.commit()

    def shift_open(self, fam, delta):
        """Offene Positionen, Schatten-Trades, Simulationen und Varianten auf das neue Preisniveau mitnehmen."""
        roots = ("NQ", "MNQ") if fam == "NQ" else ("ES", "MES")
        with self.lock:
            q = ",".join("?" * len(roots))
            self.con.execute(f"UPDATE positions SET entry=entry+?, sl=sl+?, tp=CASE WHEN tp IS NULL THEN NULL ELSE tp+? END, "
                             f"initial_sl=CASE WHEN initial_sl IS NULL THEN NULL ELSE initial_sl+? END WHERE status='offen' AND root IN ({q})",
                             (delta, delta, delta, delta, *roots))
            self.con.execute("UPDATE shadow SET entry=entry+?, sl=sl+?, tp=tp+? WHERE status='offen' AND fam=?", (delta, delta, delta, fam))
            self.con.execute("UPDATE simtrades SET entry=entry+?, sl=sl+?, tp=CASE WHEN tp IS NULL THEN NULL ELSE tp+? END WHERE status='offen' AND fam=?",
                             (delta, delta, delta, fam))
            self.con.execute("UPDATE variants SET entry=entry+?, stop=stop+?, tp=CASE WHEN tp IS NULL THEN NULL ELSE tp+? END, "
                             "best=CASE WHEN best IS NULL THEN NULL ELSE best+? END WHERE status='offen' AND fam=?", (delta, delta, delta, delta, fam))
            self.con.commit()

    def hide_bars(self, fam):
        """Nach dem Sichern aus den Arbeitstabellen nehmen (die Kopie bleibt in bars_backup)."""
        with self.lock:
            for tbl in ("bars", "bars1"):
                self.con.execute(f"DELETE FROM {tbl} WHERE fam=?", (fam,))
            self.con.commit()

    def open_variants(self):
        return self.rows("SELECT * FROM variants WHERE status='offen'")

    def update_variant(self, vid, **kw):
        self._exec(f"UPDATE variants SET {','.join(k + '=?' for k in kw)} WHERE id=?", list(kw.values()) + [vid])

    def closed_variants(self):
        return self.rows("SELECT shadow_id, setup, var, side, r, opened, closed FROM variants WHERE status='geschlossen' ORDER BY opened")

    # --- Kerzen (für Key Levels und Session-Muster) ---
    def add_bar(self, fam, t, o, h, l, c):
        self._exec("INSERT OR REPLACE INTO bars (id, fam, t, o, h, l, c) VALUES (?,?,?,?,?,?,?)",
                   (f"{fam}{int(t)}", fam, t, o, h, l, c))

    def bars(self, fam, since_ms):
        return self.rows("SELECT t, o, h, l, c FROM bars WHERE fam=? AND t>=? ORDER BY t", (fam, since_ms))

    def bar_fams(self):
        return [r["fam"] for r in self.rows("SELECT fam, COUNT(*) n FROM bars GROUP BY fam ORDER BY n DESC")]

    def prune_bars(self, before_ms):
        self._exec("DELETE FROM bars WHERE t < ?", (before_ms,))

    # 1-Minuten-Kerzen (kommen gebündelt mit jeder Chart-Kerze, für Live-Chart und genaue Stop/Ziel-Prüfung)
    def add_bars1(self, fam, rows):
        with self.lock:
            self.con.executemany("INSERT OR REPLACE INTO bars1 (id, fam, t, o, h, l, c) VALUES (?,?,?,?,?,?,?)",
                                 [(f"{fam}{int(r[0])}", fam, *r) for r in rows])
            self.con.commit()

    def bars1(self, fam, since_ms):
        return self.rows("SELECT t, o, h, l, c FROM bars1 WHERE fam=? AND t>=? ORDER BY t", (fam, since_ms))

    def prune_bars1(self, before_ms):
        self._exec("DELETE FROM bars1 WHERE t < ?", (before_ms,))

    # --- Ereignisse ---
    def log(self, text, level="info"):
        self._exec("INSERT INTO events (ts, level, text) VALUES (?,?,?)", (time.time(), level, text))
        if self.on_log:
            try:
                self.on_log(text, level)
            except Exception:   # noqa: BLE001  Benachrichtigung darf das Loggen nie stören
                pass
        self._exec("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 300)")

    def events(self, limit=40):
        return self.rows("SELECT ts, level, text FROM events ORDER BY id DESC LIMIT ?", (limit,))

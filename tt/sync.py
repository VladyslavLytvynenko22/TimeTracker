import gzip
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from datetime import date, datetime, timedelta

from .db import PROTECTED_CATEGORIES, SHARED_SETTINGS

log = logging.getLogger("tt.sync")

DAY_FILE_RX = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json\.gz$")
NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")
INTERVAL = 60
FULL_SCAN_EVERY = 3600
RECENT_DAYS = 2
ACTIVE_ELSEWHERE_SECONDS = 300


class SyncConflict(Exception):
    pass


def default_machine_name():
    name = re.sub(r"[^A-Za-z0-9 ._-]", "-", socket.gethostname() or os.environ.get("COMPUTERNAME", "")).strip(" .-")
    return (name or "computer")[:40]


def _write_atomic(path, data, tmp_dir):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.splitdrive(os.path.abspath(tmp_dir))[0].lower() != os.path.splitdrive(os.path.abspath(path))[0].lower():
        tmp_dir = os.path.dirname(path)
    os.makedirs(tmp_dir, exist_ok=True)
    tmp = os.path.join(tmp_dir, "%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


class Sync(threading.Thread):
    def __init__(self, db, cat, data_dir, on_config_imported):
        super().__init__(name="sync", daemon=True)
        self.db = db
        self.cat = cat
        self.tmp_dir = os.path.join(data_dir, "sync-tmp")
        self.on_config_imported = on_config_imported
        self.stop_evt = threading.Event()
        self.wake = threading.Event()
        self.last_full = 0.0
        self.state = {"last_export": None, "last_import": None, "error": "", "exported_days": 0}

    def folder(self):
        return (self.db.get_kv("sync_dir", "") or "").strip()

    def machine(self):
        return self.db.get_kv("machine_name", "") or default_machine_name()

    def kick(self):
        self.wake.set()

    def stop(self):
        self.stop_evt.set()
        self.wake.set()

    def run(self):
        while not self.stop_evt.is_set():
            self.cycle()
            self.wake.wait(INTERVAL)
            self.wake.clear()
        self.cycle(import_remote=False)

    def cycle(self, import_remote=True):
        root = self.folder()
        if not root:
            self.state["error"] = ""
            return
        if not os.path.isdir(root):
            self.state["error"] = "Sync folder not found: %s" % root
            return
        try:
            self.export(root)
            if import_remote:
                self.import_all(root)
            self.state["error"] = ""
        except SyncConflict as e:
            if self.state["error"] != str(e):
                log.warning("%s", e)
            self.state["error"] = str(e)
        except Exception as e:
            log.exception("sync failed")
            self.state["error"] = str(e)

    def own_dir(self, root):
        return os.path.join(root, "machines", self.machine())

    def install_id(self):
        iid = self.db.get_kv("sync_install_id", "")
        if not iid:
            iid = uuid.uuid4().hex
            self.db.set_setting("sync_install_id", iid)
        return iid

    def owner(self, folder):
        try:
            with open(os.path.join(folder, "machine.json"), "rb") as f:
                return json.loads(f.read().decode("utf-8")).get("install_id")
        except FileNotFoundError:
            return None
        except Exception:
            return "unreadable"

    def claim(self, own):
        path = os.path.join(own, "machine.json")
        mine = self.install_id()
        if not os.path.isdir(own):
            base = os.path.dirname(own)
            try:
                previous = [e.path for e in os.scandir(base) if e.is_dir() and self.owner(e.path) == mine]
            except FileNotFoundError:
                previous = []
            if previous:
                log.info("computer renamed, moving %s to %s", previous[0], own)
                os.rename(previous[0], own)
                self.db.set_setting("sync_sigs", {})
                self.db.set_setting("sync_config_exported", None)
        owner = self.owner(own)
        if owner and owner != mine:
            raise SyncConflict("Another computer already writes to the folder \"%s\". Give this computer a different "
                               "name in Settings." % self.machine())
        if not owner:
            _write_atomic(path, json.dumps({"install_id": mine, "machine": self.machine(), "host": socket.gethostname(),
                                            "claimed_at": time.time()}).encode("utf-8"), self.tmp_dir)

    def export(self, root):
        own = self.own_dir(root)
        self.claim(own)
        now = time.time()
        full = now - self.last_full >= FULL_SCAN_EVERY
        since = 0 if full else (datetime.combine(date.today() - timedelta(days=RECENT_DAYS), datetime.min.time())).timestamp()
        rows = self.db.query(
            "SELECT date(e.start, 'unixepoch', 'localtime') AS d, COUNT(*) AS n, MAX(e.id) AS mx, TOTAL(e.end) AS se, "
            "TOTAL(length(e.url) + length(e.title)) AS ln, TOTAL(COALESCE(o.category_id, 0)) AS ov "
            "FROM events e LEFT JOIN event_overrides o ON o.event_id = e.id WHERE e.start >= ? GROUP BY d", (since,))
        saved = self.db.get_kv("sync_sigs", {}) or {}
        sigs = saved.get("sigs", {}) if saved.get("dir") == own else {}
        current = {r["d"]: "%d|%d|%.3f|%d|%d" % (r["n"], r["mx"], r["se"], r["ln"], r["ov"]) for r in rows}
        if full:
            gone = [d for d in sigs if d not in current]
        else:
            gone = [d for d in sigs if d not in current and d >= date.fromtimestamp(since).isoformat()]
        written = 0
        events_dir = os.path.join(own, "events")
        for d, sig in sorted(current.items()):
            path = os.path.join(events_dir, d + ".json.gz")
            if sigs.get(d) == sig and (not full or os.path.exists(path)):
                continue
            self._write_day(path, d)
            sigs[d] = sig
            written += 1
        for d in gone:
            self._write_day(os.path.join(events_dir, d + ".json.gz"), d)
            sigs.pop(d, None)
            written += 1
        if written:
            self.db.set_setting("sync_sigs", {"dir": own, "sigs": sigs})
        if full:
            self.last_full = now
        updated = self.db.get_kv("config_updated_at", 0) or 0
        cfg_path = os.path.join(own, "config.json")
        if self.db.get_kv("sync_config_exported", None) != [own, updated] or not os.path.exists(cfg_path):
            data = json.dumps(self.config_snapshot(updated), ensure_ascii=False, indent=1).encode("utf-8")
            _write_atomic(cfg_path, data, self.tmp_dir)
            self.db.set_setting("sync_config_exported", [own, updated])
        self.state["last_export"] = now
        self.state["exported_days"] += written
        if written:
            log.info("exported %d day file(s) to %s", written, events_dir)

    def _write_day(self, path, d):
        day = date.fromisoformat(d)
        lo = datetime.combine(day - timedelta(days=1), datetime.min.time()).timestamp()
        hi = datetime.combine(day + timedelta(days=2), datetime.min.time()).timestamp()
        rows = self.db.query(
            "SELECT e.id, e.start, e.end, e.app, e.title, e.url, e.afk, e.call, COALESCE(c.path, '') AS override "
            "FROM events e LEFT JOIN event_overrides o ON o.event_id = e.id LEFT JOIN categories c ON c.id = o.category_id "
            "WHERE e.start >= ? AND e.start < ? AND date(e.start, 'unixepoch', 'localtime') = ? ORDER BY e.start", (lo, hi, d))
        doc = {"machine": self.machine(), "day": d, "written_at": time.time(),
               "events": [[r["id"], r["start"], r["end"], r["app"], r["title"], r["url"], r["afk"], r["call"], r["override"]] for r in rows]}
        _write_atomic(path, gzip.compress(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6), self.tmp_dir)

    def config_snapshot(self, updated):
        return {
            "machine": self.machine(),
            "updated_at": updated,
            "categories": [{"path": c["path"], "kind": c["kind"], "color": c["color"], "target_min": c["target_min"]}
                           for c in self.db.categories()],
            "rules": [{"path": r["path"], "pattern": r["pattern"], "ignore_case": r["ignore_case"], "enabled": r["enabled"]}
                      for r in self.db.rules()],
            "overrides": [{"app": o["app"], "title": o["title"], "path": o["path"]} for o in self.db.overrides()],
            "settings": {k: v for k, v in self.db.get_settings().items() if k in SHARED_SETTINGS},
        }

    def other_machines(self, root):
        base = os.path.join(root, "machines")
        me = self.machine().lower()
        try:
            names = [e.name for e in os.scandir(base) if e.is_dir()]
        except FileNotFoundError:
            return []
        mine = self.install_id()
        return [n for n in names if n.lower() != me and self.owner(os.path.join(base, n)) != mine]

    def import_all(self, root):
        changed = False
        newest_cfg = None
        others = self.other_machines(root)
        if os.path.isdir(os.path.join(root, "machines")):
            present = {m.lower() for m in others}
            for r in self.db.query("SELECT DISTINCT machine FROM remote_events"):
                if r["machine"].lower() not in present:
                    log.info("folder of %s is gone, removing its synced segments", r["machine"])
                    self.db.execute("DELETE FROM remote_events WHERE machine=?", (r["machine"],))
                    self.db.execute("DELETE FROM remote_files WHERE path LIKE ?", (r["machine"] + "/%",))
                    changed = True
        for m in others:
            mdir = os.path.join(root, "machines", m)
            changed |= self._import_events(m, os.path.join(mdir, "events"))
            cfg = self._read_config(os.path.join(mdir, "config.json"))
            if cfg and (newest_cfg is None or cfg.get("updated_at", 0) > newest_cfg.get("updated_at", 0)):
                newest_cfg = cfg
        if newest_cfg and newest_cfg.get("updated_at", 0) > (self.db.get_kv("config_updated_at", 0) or 0):
            self.apply_config(newest_cfg)
            changed = True
            self.on_config_imported()
        elif changed:
            self.cat.reload()
        self.state["last_import"] = time.time()

    def _import_events(self, machine, folder):
        try:
            entries = [e for e in os.scandir(folder) if DAY_FILE_RX.match(e.name)]
        except FileNotFoundError:
            return False
        known = {r["path"]: (r["mtime"], r["size"]) for r in self.db.query(
            "SELECT path, mtime, size FROM remote_files WHERE path LIKE ?", (machine + "/%",))}
        changed = False
        for e in entries:
            st = e.stat()
            key = machine + "/" + e.name
            if known.get(key) == (st.st_mtime_ns, st.st_size):
                continue
            try:
                with open(e.path, "rb") as f:
                    doc = json.loads(gzip.decompress(f.read()).decode("utf-8"))
            except Exception as ex:
                log.warning("skipping %s for now: %s", e.path, ex)
                continue
            day = DAY_FILE_RX.match(e.name).group(1)
            with self.db.lock:
                c = self.db.conn
                c.execute("BEGIN")
                try:
                    c.execute("DELETE FROM remote_events WHERE machine=? AND day=?", (machine, day))
                    c.executemany(
                        "INSERT OR REPLACE INTO remote_events(machine, id, day, start, end, app, title, url, afk, call, override) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        [(machine, ev[0], day, ev[1], ev[2], ev[3], ev[4], ev[5] or "", ev[6], ev[7], ev[8] or "")
                         for ev in doc.get("events", [])])
                    c.execute("INSERT INTO remote_files(path, mtime, size) VALUES(?,?,?) "
                              "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size",
                              (key, st.st_mtime_ns, st.st_size))
                    c.execute("COMMIT")
                except Exception:
                    c.execute("ROLLBACK")
                    raise
            changed = True
        return changed

    def _read_config(self, path):
        try:
            with open(path, "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            return None
        except Exception as e:
            log.warning("skipping %s for now: %s", path, e)
            return None

    def apply_config(self, cfg):
        log.info("importing rules and settings from %s (changed %s)", cfg.get("machine"),
                 datetime.fromtimestamp(cfg.get("updated_at", 0)).isoformat(timespec="seconds"))
        cats = cfg.get("categories") or []
        if not cats:
            return
        with self.db.lock:
            c = self.db.conn
            c.execute("BEGIN")
            try:
                existing = {r[1]: r[0] for r in c.execute("SELECT id, path FROM categories")}
                ids = {}
                for k in cats:
                    if k["path"] in existing:
                        c.execute("UPDATE categories SET kind=?, color=?, target_min=? WHERE id=?",
                                  (k["kind"], k.get("color"), k.get("target_min") or 0, existing[k["path"]]))
                        ids[k["path"]] = existing[k["path"]]
                    else:
                        ids[k["path"]] = c.execute("INSERT INTO categories(path, kind, color, target_min) VALUES(?,?,?,?)",
                                                   (k["path"], k["kind"], k.get("color"), k.get("target_min") or 0)).lastrowid
                for path, cid in existing.items():
                    if path not in ids and path not in PROTECTED_CATEGORIES:
                        c.execute("DELETE FROM categories WHERE id=?", (cid,))
                c.execute("DELETE FROM rules")
                for prio, r in enumerate(cfg.get("rules") or []):
                    if r["path"] in ids:
                        c.execute("INSERT INTO rules(category_id, pattern, ignore_case, priority, enabled) VALUES(?,?,?,?,?)",
                                  (ids[r["path"]], r["pattern"], 1 if r.get("ignore_case", 1) else 0, prio, 1 if r.get("enabled", 1) else 0))
                c.execute("DELETE FROM overrides")
                for o in cfg.get("overrides") or []:
                    if o["path"] in ids:
                        c.execute("INSERT OR REPLACE INTO overrides(app, title, category_id) VALUES(?,?,?)",
                                  (o["app"], o["title"], ids[o["path"]]))
                for k, v in (cfg.get("settings") or {}).items():
                    if k in SHARED_SETTINGS:
                        c.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                  (k, json.dumps(v)))
                c.execute("INSERT INTO settings(key, value) VALUES('config_updated_at', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(cfg.get("updated_at", 0)),))
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def info(self):
        root = self.folder()
        machines = []
        for r in self.db.query("SELECT machine, COUNT(*) AS n, MIN(start) AS first, MAX(end) AS last FROM remote_events GROUP BY machine"):
            synced = self.db.query("SELECT MAX(mtime) AS m FROM remote_files WHERE path LIKE ?", (r["machine"] + "/%",))
            machines.append({"name": r["machine"], "segments": r["n"], "first": r["first"], "last": r["last"],
                             "file_changed": (synced[0]["m"] or 0) / 1e9 if synced else None})
        return {"dir": root, "machine": self.machine(), "default_machine": default_machine_name(),
                "enabled": bool(root), **self.state, "machines": machines}

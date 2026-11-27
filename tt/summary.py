import calendar
from datetime import datetime, date, time, timedelta


def parse_day_start(s):
    try:
        h, m = s.split(":")
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        return time(4, 0)


def day_bounds(d, day_start):
    ds = parse_day_start(day_start)
    start = datetime.combine(d, ds)
    end = datetime.combine(d + timedelta(days=1), ds)
    return start.timestamp(), end.timestamp()


def logical_date(ts, day_start):
    ds = parse_day_start(day_start)
    dt = datetime.fromtimestamp(ts)
    if dt.time() < ds:
        dt -= timedelta(days=1)
    return dt.date()


def range_bounds(kind, d, day_start):
    if kind == "week":
        first = d - timedelta(days=d.weekday())
        last = first + timedelta(days=6)
    elif kind == "month":
        first = d.replace(day=1)
        last = d.replace(day=calendar.monthrange(d.year, d.month)[1])
    else:
        first = last = d
    start, _ = day_bounds(first, day_start)
    _, end = day_bounds(last, day_start)
    return first, last, start, end


def _split_by_day(s, e, day_start):
    out = []
    cur = s
    while cur < e:
        d = logical_date(cur, day_start)
        _, dend = day_bounds(d, day_start)
        seg_end = min(e, dend)
        out.append((d, cur, seg_end))
        cur = seg_end
    return out


def _active_span(rows, start, end, day_start, now):
    span = {}
    for r in rows:
        if r["afk"]:
            continue
        s = max(r["start"], start)
        e = min(r["end"], end)
        if e <= s:
            continue
        for dd, ss, ee in _split_by_day(s, e, day_start):
            cur = span.get(dd)
            span[dd] = (ss, ee) if cur is None else (min(cur[0], ss), max(cur[1], ee))
    for dd, (first, last) in list(span.items()):
        _, dend = day_bounds(dd, day_start)
        if dend > now:
            span[dd] = (first, None)
    return span


def _awake_pieces(r, s, e, active_span, day_start):
    if not r["afk"]:
        return [(s, e)]
    out = []
    for dd, ss, ee in _split_by_day(s, e, day_start):
        span = active_span.get(dd)
        if span is None:
            continue
        first, last = span
        ss = max(ss, first)
        if last is not None:
            ee = min(ee, last)
        if ee > ss:
            out.append((ss, ee))
    return out


def work_between(db, cat, start, end):
    total = 0.0
    for r in db.timeline(start, end):
        s = max(r["start"], start)
        e = min(r["end"], end)
        if e <= s:
            continue
        c, _ = cat.categorize(r["app"], r["title"], r["afk"], r["id"], r.get("call"), r.get("url"))
        if c.kind == "work":
            total += e - s
    return total


def workday_count(first, last, workdays):
    n = 0
    cur = first
    while cur <= last:
        if cur.weekday() in workdays:
            n += 1
        cur += timedelta(days=1)
    return n


def compute(db, cat, kind, d, day_start, target_min, workdays=(0, 1, 2, 3, 4), now=None, machine=""):
    now = now or datetime.now().timestamp()
    first, last, start, end = range_bounds(kind, d, day_start)
    workdays = set(workdays)
    day_target = target_min * 60
    wk_first, wk_last, wk_start, wk_end = range_bounds("week", d, day_start)
    week_target = day_target * workday_count(wk_first, wk_last, workdays)
    targets = {"day": day_target, "week": week_target,
               "range": day_target * workday_count(first, last, workdays) if kind != "day" else day_target}
    week_work = work_between(db, cat, wk_start, wk_end) if kind == "day" else None
    rows = db.timeline(start, end)
    days = {}
    day_cats = {}
    cur = first
    while cur <= last:
        days[cur] = {"date": cur.isoformat(), "work": 0.0, "nonwork": 0.0, "afk": 0.0}
        day_cats[cur] = {}
        cur += timedelta(days=1)
    totals = {"work": 0.0, "nonwork": 0.0, "afk": 0.0}
    categories = {}
    items = {}
    timeline = []
    tracked = 0.0
    sleep = 0.0
    per_machine = {}
    active_span = _active_span(rows, start, end, day_start, now)
    for r in rows:
        rs = max(r["start"], start)
        re_ = min(r["end"], end)
        if re_ <= rs:
            continue
        pieces = _awake_pieces(r, rs, re_, active_span, day_start)
        sleep += (re_ - rs) - sum(pe - ps for ps, pe in pieces)
        if not pieces:
            continue
        c, source = cat.categorize(r["app"], r["title"], r["afk"], r["id"], r.get("call"), r.get("url"))
        mname = r.get("machine") or ""
        pm = per_machine.setdefault(mname, {"work": 0.0, "nonwork": 0.0, "afk": 0.0})
        for s, e in pieces:
            dur = e - s
            tracked += dur
            totals[c.kind] += dur
            pm[c.kind] += dur
            for dd, ss, ee in _split_by_day(s, e, day_start):
                if dd in days:
                    days[dd][c.kind] += ee - ss
                    dc = day_cats[dd]
                    dc[c.id] = dc.get(c.id, 0.0) + (ee - ss)
            categories[c.id] = categories.get(c.id, 0.0) + dur
            url = r.get("url") or ""
            key = (r["app"], r["title"], url)
            it = items.get(key)
            if it is None:
                it = {"app": r["app"], "title": r["title"], "url": url, "seconds": 0.0, "count": 0,
                      "category_id": c.id, "category": c.path, "kind": c.kind, "source": source, "first": s, "last": e,
                      "machines": []}
                items[key] = it
            if (mname or machine) not in it["machines"]:
                it["machines"].append(mname or machine)
            it["seconds"] += dur
            it["count"] += 1
            it["last"] = max(it["last"], e)
            it["first"] = min(it["first"], s)
            if source == "block" and it["source"] != "block":
                it["source"] = "mixed"
            if kind == "day":
                blk = timeline[-1] if timeline else None
                if blk and blk["category_id"] == c.id and s - blk["end"] <= 2.0 and blk["app"] == r["app"] and blk["machine"] == (mname or machine):
                    blk["end"] = e
                    blk["ids"].append(r["id"])
                    blk["titles"][r["title"]] = blk["titles"].get(r["title"], 0.0) + dur
                else:
                    timeline.append({"start": s, "end": e, "category_id": c.id, "category": c.path, "kind": c.kind,
                                     "color": c.color, "app": r["app"], "ids": [r["id"]], "titles": {r["title"]: dur},
                                     "machine": mname or machine, "remote": bool(mname)})
    for blk in timeline:
        top = sorted(blk["titles"].items(), key=lambda kv: -kv[1])[:4]
        blk["titles"] = [{"title": t, "seconds": sec} for t, sec in top]
        blk["seconds"] = blk["end"] - blk["start"]
    cat_list = []
    for cid, secs in categories.items():
        c = cat.category(cid) or cat.uncategorized
        cat_list.append({"id": c.id, "path": c.path, "kind": c.kind, "color": c.color, "seconds": secs})
    cat_list.sort(key=lambda x: -x["seconds"])
    for dd, dc in day_cats.items():
        lst = []
        for cid, secs in dc.items():
            c = cat.category(cid) or cat.uncategorized
            lst.append({"id": c.id, "path": c.path, "kind": c.kind, "seconds": secs})
        lst.sort(key=lambda x: -x["seconds"])
        days[dd]["categories"] = lst
    item_list = sorted(items.values(), key=lambda x: -x["seconds"])
    span_end = min(end, now)
    elapsed = max(0.0, span_end - start)
    day_count = (last - first).days + 1
    return {
        "range": {"kind": kind, "date": d.isoformat(), "first": first.isoformat(), "last": last.isoformat(),
                  "start": start, "end": end, "day_start": day_start, "days": day_count},
        "totals": {**totals, "active": totals["work"] + totals["nonwork"], "tracked": tracked, "sleep": sleep,
                   "untracked": max(0.0, elapsed - tracked - sleep)},
        "target_minutes": target_min,
        "targets": targets,
        "workdays": sorted(workdays),
        "week": {"first": wk_first.isoformat(), "last": wk_last.isoformat(), "work": week_work},
        "days": [days[k] for k in sorted(days)],
        "categories": cat_list,
        "items": item_list[:400],
        "item_count": len(item_list),
        "timeline": timeline,
        "machines": sorted(({"name": k or machine, "local": not k, **v, "active": v["work"] + v["nonwork"]}
                            for k, v in per_machine.items()), key=lambda m: (not m["local"], m["name"].lower())),
        "now": now,
    }


def segments(db, cat, kind, d, day_start):
    first, last, start, end = range_bounds(kind, d, day_start)
    out = []
    for r in db.timeline(start, end):
        s = max(r["start"], start)
        e = min(r["end"], end)
        if e <= s:
            continue
        c, source = cat.categorize(r["app"], r["title"], r["afk"], r["id"], r.get("call"), r.get("url"))
        out.append({"start": s, "end": e, "app": r["app"], "title": r["title"], "url": r.get("url") or "",
                    "category": c.path, "kind": c.kind, "source": source, "call": bool(r.get("call")),
                    "machine": r.get("machine") or ""})
    return out


def work_seconds_today(db, cat, day_start, now=None):
    now = now or datetime.now().timestamp()
    d = logical_date(now, day_start)
    start, end = day_bounds(d, day_start)
    total = 0.0
    for r in db.timeline(start, end):
        s = max(r["start"], start)
        e = min(r["end"], min(end, now))
        if e <= s:
            continue
        c, _ = cat.categorize(r["app"], r["title"], r["afk"], r["id"], r.get("call"), r.get("url"))
        if c.kind == "work":
            total += e - s
    return d, total

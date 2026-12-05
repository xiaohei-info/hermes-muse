"""Notifier: code-derived keys, 7-day sent-history dedupe, quiet hours, daily budget, delivery by the owned
no-agent `muse-deliver` run (claim, then its stdout is the message) and reconcile from that run's receipt.
The model only says send / skip / withdraw / supersede.

Keys come from kernel.store.notice_key (upstream ID; weak title+day key when there is none). A strong
key with a drafted/scheduled/sending/sent notice in the last 7 days returns that notice; a weak key only
meets unsent ones. Only supersede with a new observation makes a second notice for the same key.

One real event reaches Muse through several sources (a mail, a PR comment, a news item), each with its own
upstream ID, so the key alone cannot tell they are one event. Patrol sees the notified events of 7 days
(`recent`) and answers an item about one of them with `about` (a ref): `skip` or `supersede` of that event.
Code then records the item's key as an alias (`keys`) of the event, and an aliased key never drafts a new
notice for 7 days (`draft`, `known`). Updates of one event are at least COOLDOWN apart, except a question for the user
(kind `ask`) or an urgent one; an update that waits absorbs the next, since a supersede replaces what is still unsent.

kind `tell` tells the user something; `ask` needs their decision (assignments, dormancy, a suggested completion).
"""
import hashlib
import json
from datetime import datetime, timedelta

from .common import D, H, clip, local_midnight, patch, preferences
from .store import keys

PRIORITIES = ("urgent", "time_sensitive", "ordinary")
VERDICTS = ("send", "skip", "withdraw", "supersede")
UNSENT = frozenset({"drafted", "scheduled"})
LIVE = frozenset({"drafted", "scheduled", "sending", "sent"})
SPENT = ("sending", "sent", "unknown")
VERIFY_EVERY = D      # evidence older than this goes back to patrol before it is sent
STUCK_AFTER = 6 * H   # eligible this long and still unsent: forced into the next patrol packet
COOLDOWN = 6 * H      # between updates of one event
FADE_TOPIC = "goal-fade"
HEALTH_TOPIC = "muse-health"
CODE_TOPICS = (FADE_TOPIC, HEALTH_TOPIC)  # written and withdrawn by code; the patrol neither re-checks nor reuses them
HEALTH_AFTER = D      # a health item still open after this becomes a notice for the main session
KINDS = ("tell", "ask")
TEXT_MAX = 2000
DELIVER = "deliver"   # cron key of the owned no-agent job that prints claimed notices
PER_MESSAGE = 5       # notices in one delivered message; the rest go in the next run
SEPARATOR = "\n\n---\n\n"
NOTIFIED = 20         # notified events shown to patrol, newest first


def delivery_key(key, generation=0):
    """Host delivery key ([a-z0-9][a-z0-9_-]{0,63}): a digest of the notice key, stable across retries."""
    return "n" + hashlib.sha256(f"{key}#{generation}".encode()).hexdigest()[:40]


def check_text(text):
    text = str(text or "").strip()
    if not text or len(text) > TEXT_MAX:
        raise ValueError(f"notice text must be 1–{TEXT_MAX} characters")
    return text


def gate(priority, prefs, at, tz, spent=0):
    """Earliest send time for `priority` from `at` (see `effective` for urgent): urgent at once; others wait for waking hours and the
    daily allowance (tomorrow when spent). None when the allowance is 0 (this priority is off)."""
    if priority == "urgent":
        return at
    limit = prefs.get(f"{priority}_per_day")
    local = opened = datetime.fromtimestamp(at, tz)
    if limit is not None and spent >= limit:
        if limit == 0:
            return None
        local = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = prefs["start_hour"], prefs["end_hour"]
    awake = start <= local.hour < end if start < end else local.hour >= start or local.hour < end
    if not awake:
        opening = local.replace(hour=start, minute=0, second=0, microsecond=0)
        local = opening if opening > local else opening + timedelta(days=1)
    return at if local is opened else local.timestamp()  # a datetime holds microseconds: converting `at` back can shift it


def effective(store, priority, prefs, now, tz):
    """urgent passes quiet hours and budgets only within urgent_per_day; past it, it is gated as time_sensitive.
    A model-given priority or verdict never opens a gate by itself."""
    if priority == "urgent" and spent_today(store, "urgent", now, tz) >= prefs["urgent_per_day"]:
        return "time_sensitive"
    return priority


def cooled(store, p, key, priority, at):
    """`at`, or later when this is an update of an event the user heard about less than COOLDOWN ago."""
    if at is None or not p.get("supersedes") or p.get("kind") == "ask" or priority == "urgent":
        return at
    told = (e["payload"].get("dispatched_at") or 0 for e in store.query("notice", natural_key=key, state=SPENT))
    return max(at, max(told, default=0) + COOLDOWN)


def spent_today(store, priority, now, tz):
    return sum(1 for e in store.query("notice", state=SPENT, since=local_midnight(now, tz))
               if e["payload"].get("priority", "ordinary") == priority)


def text_of(p):
    return p.get("text") or p.get("message") or ""  # v1 notices carry `message`


def render(p):
    sources = [s for s in p.get("sources") or [] if s][:5]
    return text_of(p) + ("\n\nSources: " + ", ".join(sources) if sources else "")


def stale(p, now):
    return p.get("topic") not in CODE_TOPICS and (p.get("verified_at") or 0) < now - VERIFY_EVERY


def events(store, now):
    """Live notices of the last 7 days, newest first: what the user was told or is about to be."""
    history = store.query("notice")
    by_id = {e["id"]: e for e in history}
    current, aliases = {}, {}
    for e in history:
        root = e
        while root["payload"].get("supersedes") in by_id:
            root = by_id[root["payload"]["supersedes"]]
        key = root["id"]
        aliases.setdefault(key, set()).update(e["payload"].get("keys", ()))
        if e["state"] in LIVE and e["state_since"] >= now - 7 * D:
            if key not in current or e["payload"].get("generation", 0) > current[key]["payload"].get("generation", 0):
                current[key] = e
    result = [{**e, "payload": {**e["payload"], "keys": sorted(aliases[key])}} for key, e in current.items()]
    return sorted(result, key=lambda e: (-e["state_since"], -e["payload"].get("generation", 0), e["id"]))


def known(store, key, now):
    """The notified event this notice key belongs to (its own key or an alias), or None."""
    return next((e for e in events(store, now) if e["natural_key"] == key or key in e["payload"].get("keys", ())), None)


def recent(store, now):
    """Patrol's `context.notified`: refs to the notified events, so an item about one of them can name it."""
    return [{"ref": e["id"], "state": e["state"], "title": e["payload"].get("title"), "topic": e["payload"].get("topic"),
             "text": clip(text_of(e["payload"]), 200)}
            for e in events(store, now) if e["payload"].get("topic") not in CODE_TOPICS][:NOTIFIED]


def alias(k, notice_id, key, now):
    """Record `key` as one more upstream identity of the event `notice_id`; a key it already has changes nothing."""
    with k.store.atomic():
        e = k.store.get(notice_id)
        if e is None or key == e["natural_key"] or key in e["payload"].get("keys", ()):
            return e
        return patch(k.store, notice_id, reason="alias", now=now, payload={"keys": sorted({*e["payload"].get("keys", ()), key})})


def draft(k, *, text, priority="ordinary", title="", upstream_id=None, sources=(), source_id=None, topic="",
          goal_id=None, interest_id=None, evidence=(), expires=None, observed_at=None, notice_key=None, kind="tell",
          assignment_id=None, now):
    """Create (or return the live) notice for this notice key and schedule it."""
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if notice_key:
        key, strong = notice_key, True
    else:
        key, strong = keys.notice_key(upstream_id, sources, title, now if observed_at is None else observed_at)
    event = next((e for e in events(k.store, now) if key in e["payload"].get("keys", ())), None)
    if event:  # this item was tied to an event already notified
        return {**event, "existing": True}
    payload = {"text": check_text(text), "priority": priority, "title": str(title or "")[:200], "upstream_id": upstream_id,
               "sources": [str(s)[:500] for s in sources or ()][:20], "source_id": source_id, "topic": topic or "",
               "goal_id": goal_id, "interest_id": interest_id, "evidence": list(evidence)[:20], "strong_key": strong, "generation": 0, "verified_at": now,
               "kind": kind, "assignment_id": assignment_id}
    e = k.store.create("notice", key, payload, deadline=expires or now + 3 * D, now=now,
                       dedupe=(LIVE, 7 * D) if strong else (UNSENT, None))
    return e if e["existing"] else {**schedule(k, e, now), "existing": False}


def interest_closed(k, p):
    """A Feed notice lives only while its interest is active (expired, stopped or forgotten withdraws it)."""
    return bool(p.get("interest_id")) and (k.store.get(p["interest_id"]) or {}).get("state") != "active"


def schedule(k, e, now, prefs=None):
    """drafted/scheduled -> scheduled with next_eligible; withdrawn when its topic or priority is turned off
    or its interest closed."""
    prefs = prefs or preferences(k.home)
    p, tz = e["payload"], k.tz()
    if interest_closed(k, p):
        return patch(k.store, e["id"], "withdrawn", expect=UNSENT, reason="interest_closed", now=now) or k.store.get(e["id"])
    requested = p.get("priority", "ordinary")
    priority = effective(k.store, requested, prefs, now, tz)
    eligible = cooled(k.store, p, e["natural_key"], priority, gate(priority, prefs, now, tz, spent_today(k.store, priority, now, tz)))
    if p.get("topic") and p["topic"] in prefs["blocked_topics"] or eligible is None:
        why = "topic_blocked" if eligible is not None else "priority_off"
        return patch(k.store, e["id"], "withdrawn", expect=UNSENT, reason=why, now=now) or k.store.get(e["id"])
    over = {"priority": priority, "requested_priority": requested} if priority != requested else {}
    moved = patch(k.store, e["id"], "scheduled", expect=UNSENT, reason="schedule" + (":urgent_cap" if over else ""),
                  payload={"next_eligible": eligible, **over}, now=now)
    if moved and priority == "urgent" and eligible <= now:
        job = k.adapter.cron.job(DELIVER)  # urgent does not wait for the next muse-deliver run
        if job:
            k.adapter.cron.wake(job["id"])
    return moved or k.store.get(e["id"])


def withdraw(k, notice_id, *, reason, now, by_code=False):
    e = k.store.get(notice_id)
    if e is None:
        raise KeyError(f"unknown notice {notice_id!r}")
    if e["payload"].get("topic") == FADE_TOPIC and not by_code:
        raise PermissionError("a dormancy question is withdrawn only by Muse, when its goal revives or closes")
    return patch(k.store, notice_id, "withdrawn", expect=UNSENT, reason=reason, now=now)


def supersede(k, old_id, *, text, evidence, now):
    """A new notice for the same source key with new evidence; the old one is superseded if still unsent."""
    if not evidence:
        raise ValueError("supersede needs new evidence (an observed item)")
    with k.store.atomic():
        old = k.store.get(old_id)
        history = k.store.query("notice", natural_key=old["natural_key"])
        descendants = {old_id}
        for e in sorted(history, key=lambda e: e["payload"].get("generation", 0)):
            if e["payload"].get("supersedes") in descendants:
                descendants.add(e["id"])
        if any(e["id"] != old_id and e["id"] in descendants
               and e["state"] in LIVE | {"unknown", "closed_unknown"} for e in history):
            raise ValueError("this notice has already been superseded; use the latest notice for a new development")
        if old["payload"].get("topic") in CODE_TOPICS:
            raise PermissionError("a dormancy question or health follow-up cannot be superseded")
        if old["state"] in ("sending", "unknown"):
            raise ValueError("the previous notice is still being delivered; decide after its receipt")
        if old["state"] in UNSENT:
            patch(k.store, old_id, "superseded", reason="superseded", now=now)
        drop = {"delivery_key", "job_id", "execution_id", "dispatched_at", "sent_at", "receipt", "target", "next_eligible", "message"}
        payload = {**{f: v for f, v in old["payload"].items() if f not in drop}, "text": check_text(text),
                   "evidence": list(evidence)[:20], "generation": max(e["payload"].get("generation", 0) for e in history) + 1,
                   "supersedes": old_id, "verified_at": now}
        new = k.store.create("notice", old["natural_key"], payload, deadline=now + 3 * D, now=now, dedupe=False,
                             reason="supersede")
    return schedule(k, new, now)


def decide(k, item, verdict, *, text=None, priority=None, topic=None, about=None, kind="tell", assignment_id=None, now):
    """One patrol verdict on an observed item (send/skip/supersede, `about` a notified event) or a due notice
    (send/skip/withdraw)."""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
    if item["kind"] == "observed":
        if verdict == "withdraw":
            raise ValueError("withdraw applies to a due notice; skip an observed item instead")
        sources = [item["url"]] if item.get("url") else []
        key, _ = keys.notice_key(item.get("upstream_id"), sources, item["title"], item.get("ts") or now)
        if about and verdict == "send":
            raise ValueError("an item about a notified event is `skip`, or `supersede` for a real development")
        if verdict == "skip":
            if about:
                alias(k, about, key, now)
            return {"result": "skipped", **({"about": about} if about else {})}
        if verdict == "supersede":
            live = k.store.get(about) if about else known(k.store, key, now)
            if not live or live["state"] not in LIVE:
                raise ValueError("nothing was notified for this item; use send, or `about` a context.notified ref")
            e = supersede(k, live["id"], text=text, evidence=[item["ref"]], now=now)
            alias(k, e["id"], key, now)
            return {"result": "superseded", "notice": e["id"], "state": e["state"]}
        if topic in CODE_TOPICS:
            raise ValueError(f"topic {topic!r} is reserved for Muse's own questions and follow-ups")
        e = draft(k, text=text, priority=priority or "ordinary", title=item["title"], upstream_id=item.get("upstream_id"),
                  topic=str(topic or "").strip()[:100], kind=kind, assignment_id=assignment_id,
                  sources=sources, source_id=item.get("source_id"), observed_at=item.get("ts"), evidence=[item["ref"]], now=now)
        return {"result": "existing" if e["existing"] else "drafted", "notice": e["id"], "state": e["state"]}
    if verdict == "supersede":
        raise ValueError("supersede needs a new observation: observe the item and supersede its ref")
    if verdict == "send":
        e = patch(k.store, item["ref"], expect=UNSENT, reason="reverified", payload={"verified_at": now}, now=now)
        if e is None:
            return {"result": "not_pending"}
        e = schedule(k, e, now)
        return {"result": "reverified", "notice": e["id"], "state": e["state"]}
    e = withdraw(k, item["ref"], reason=f"patrol:{verdict}", now=now)
    return {"result": "withdrawn" if e else "not_pending", "notice": item["ref"]}


def due_items(k, now):
    """Scheduled notices that need the model again: stale evidence, or eligible for 6h and still unsent."""
    rows = [e for e in reversed(k.store.query("notice", state="scheduled"))
            if e["payload"].get("topic") not in CODE_TOPICS and (e["payload"].get("next_eligible") or 0) <= now
            and (stale(e["payload"], now) or (e["payload"].get("next_eligible") or 0) <= now - STUCK_AFTER)]
    return [{"kind": "notice", "ref": e["id"], "text": text_of(e["payload"])[:TEXT_MAX], "title": e["payload"].get("title"),
             "priority": e["payload"].get("priority", "ordinary"), "verified_at": e["payload"].get("verified_at"),
             "why": "stale" if stale(e["payload"], now) else "stuck"} for e in rows]


def claim(k, job, execution_id, now):
    """Claim for one muse-deliver run (`job`, its host `execution_id`) the scheduled notices whose gate is open
    now, most urgent first and within a priority the longest waiting first, at most PER_MESSAGE. Budgets are checked and notices claimed in one write
    transaction, so two runs cannot both spend a budget or claim a notice."""
    store = k.store
    for e in reversed(store.query("notice", state="drafted")):
        schedule(k, e, now)
    prefs, tz = preferences(k.home), k.tz()
    rank = {p: i for i, p in enumerate(PRIORITIES)}
    claimed = []
    with store.atomic():
        queue = sorted(store.query("notice", state="scheduled"),
                       key=lambda e: (rank.get(e["payload"].get("priority"), 2), e["state_since"], e["id"]))
        for e in queue:
            p = e["payload"]
            if len(claimed) == PER_MESSAGE:
                break
            if interest_closed(k, p):
                schedule(k, e, now, prefs)
                continue
            if (p.get("next_eligible") or 0) > now or stale(p, now):
                continue
            priority = p.get("priority", "ordinary")
            eligible = gate(priority, prefs, now, tz, spent_today(store, priority, now, tz))
            if (eligible is None or eligible > now or p.get("topic") in prefs["blocked_topics"]
                    or effective(store, priority, prefs, now, tz) != priority):
                schedule(k, e, now, prefs)
                continue
            claimed.append(patch(store, e["id"], "sending", reason="claim", now=now, payload={
                "delivery_key": delivery_key(e["natural_key"], p.get("generation", 0)), "target": job.get("deliver"),
                "job_id": job["id"], "execution_id": execution_id, "dispatched_at": now}))
    return claimed


def health_followup(k, now):
    """Tick step: a medium or high health item still open after HEALTH_AFTER becomes one notice for the main session, the
    only place that can act on it; once per incident (`first_seen`), withdrawn if it clears before delivery. Health
    stays read-only and keeps its own exits, so a broken Notifier cannot hide itself: this only reads health.json."""
    try:
        report = json.loads((k.home / "muse" / "health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    items = {(f["id"], f["first_seen"]): f for f in report.get("invariants", ())
             if f.get("level") in ("medium", "high") and f.get("first_seen")}
    for e in k.store.query("notice", state=UNSENT):
        p = e["payload"]
        if p.get("topic") == HEALTH_TOPIC and not all(tuple(pair) in items for pair in p.get("health_items", ())):
            withdraw(k, e["id"], reason="health_cleared", now=now, by_code=True)
    told = {tuple(pair) for pair in k.store.meta("health_followed", [])} & set(items)
    fresh = [(key, f) for key, f in sorted(items.items()) if key not in told
             and datetime.fromisoformat(key[1]).timestamp() <= now - HEALTH_AFTER]
    if not fresh:
        k.store.set_meta("health_followed", sorted(told))
        return 0
    pairs = [list(key) for key, _ in fresh]
    text = "\n".join(f"- {clip(f['detail'], 300)}" + (f" Next step: {clip(f['fix'], 200)}" if f.get("fix") else "") for _, f in fresh)
    high = any(f["level"] == "high" for _, f in fresh)
    with k.store.atomic():
        k.store.set_meta("health_followed", sorted(told | {key for key, _ in fresh}))
        e = draft(k, text=clip("Not working for over a day:\n" + text, TEXT_MAX), priority="time_sensitive" if high else "ordinary",
                  title="Open health problems", topic=HEALTH_TOPIC, notice_key=keys.health_notice_key(pairs), now=now)
        patch(k.store, e["id"], reason="health_items", payload={"health_items": pairs}, now=now)
    return len(fresh)


def message(notices):
    """The run's stdout: each claimed notice's own text and sources, separated by a rule ('' is silent). It is the
    assistant speaking, so there is no signature; a last line that could parse as Hermes' {"wakeAgent": false}
    gate gets a closing rule, so no notice text can silence its own delivery."""
    text = SEPARATOR.join(render(e["payload"]) for e in notices)
    return text + ("\n\n—" if text.rstrip().rsplit("\n", 1)[-1].lstrip().startswith("{") else "")


def apply(k, e, receipt, now):
    """Move a sending/unknown notice by a host receipt; transient host errors leave it for the next tick."""
    status, reason = receipt.get("status"), receipt.get("reason")
    to = {"sent": "sent", "failed": "failed"}.get(status)
    if status == "unknown" and reason != "host_error":
        to = "unknown"
    if reason == "host_error":
        to = None
    payload = {"job_id": receipt.get("job_id") or e["payload"].get("job_id"),
               "receipt": {f: receipt[f] for f in ("outcome", "reason", "detail") if receipt.get(f)}}
    if to == "sent":
        payload["sent_at"] = now
    if to is None or to == e["state"]:
        if payload["job_id"] == e["payload"].get("job_id"):
            return e
        to = e["state"]
    return patch(k.store, e["id"], to, expect=(e["state"],), reason=f"receipt:{status}:{reason or ''}", payload=payload, now=now)


def reconcile(k, now):
    """Read receipts of sending/unknown notices: the muse-deliver run that printed them, or (0.4.1) their one-shot
    job by delivery key. Nothing is ever resent: a notice whose run is unreadable stays until its TTL."""
    for e in k.store.query("notice", state=("sending", "unknown")):
        p = e["payload"]
        if not p.get("delivery_key"):
            continue  # migrated v1 delivery: its TTL closes it
        if p.get("execution_id"):
            receipt = k.adapter.deliver.receipt(p["job_id"], p["execution_id"])
        else:
            receipt = k.adapter.deliver.legacy_receipt(p["delivery_key"])
        apply(k, e, receipt, now)


def sweep(k):
    """Remove the finished 0.4.1 one-shot delivery jobs whose notice no longer waits for a receipt; idempotent."""
    waiting = {e["payload"].get("delivery_key") for e in k.store.query("notice", state=("sending", "unknown"))}
    return sum(bool(k.adapter.cron.remove(job["id"]))
               for key, job in k.adapter.deliver.legacy_jobs().items() if key not in waiting)

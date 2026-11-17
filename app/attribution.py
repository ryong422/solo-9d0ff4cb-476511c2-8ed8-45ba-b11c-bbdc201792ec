"""Attribution change history for post-incident review.

After every *effective* fault/recovery report and every *successful* graph
revision we compute, inside the same serialized write transaction, the
classification (actionable / suppressed / recovered / removed) and upstream
root-cause set of every tracked service before and after the change.  A row is
appended to ``attribution_changes`` only when the classification or the
root-cause set actually changed.

Idempotent retries, rejected reports and rejected graph swaps never reach the
diff, so they cannot create history.  Because the diff and the state change
share one ``BEGIN IMMEDIATE`` transaction, a crash or failed write leaves
neither the mutation nor partial history behind, and the recorded reason always
corresponds to exactly one committed state.
"""
from __future__ import annotations

import json
import sqlite3

from .database import read_tx

# Classification vocabulary.  ``recovered`` and ``removed`` are end states:
# the service is no longer an open fault (it healed, or it left the graph).
ACTIONABLE = "actionable"
SUPPRESSED = "suppressed"
RECOVERED = "recovered"
REMOVED = "removed"

# ---------------------------------------------------------------------------
# Pure classification (single source of truth shared with /alerts)
# ---------------------------------------------------------------------------


def classify_services(
    upstream: dict[str, list[str]],
    down: set[str],
    tracked: set[str],
) -> dict[str, tuple[str, list[str]]]:
    """Return ``service -> (classification, root_causes)`` for one state.

    ``upstream`` is the currently committed graph (``s -> its upstreams``),
    ``down`` the services currently faulty *and present in the graph*, and
    ``tracked`` the services that have a stored state row.

    * a faulty service with no faulty upstream is an actionable root cause;
    * a faulty service with an all-faulty path to such a root is suppressed;
    * a faulty service with no all-faulty path stays actionable;
    * a healthy tracked service present in the graph is ``recovered``;
    * a tracked service absent from the graph is ``removed`` (hidden end state).

    The reachability rules are intentionally identical to
    :func:`app.graph_service.classify_alerts`; only the path bookkeeping
    (needed for the /alerts response) is added there.
    """
    down_here = {s for s in down if s in upstream}
    roots = sorted(s for s in down_here if not any(u in down_here for u in upstream[s]))
    root_set = set(roots)

    memo: dict[str, list[str]] = {}

    def reachable_roots(node: str) -> list[str]:
        if node in memo:
            return memo[node]
        if node in root_set:
            memo[node] = [node]
            return memo[node]
        found: set[str] = set()
        for up in upstream.get(node, []):
            if up in down_here:
                found.update(reachable_roots(up))
        memo[node] = sorted(found)
        return memo[node]

    result: dict[str, tuple[str, list[str]]] = {}
    for svc in tracked:
        if svc in down_here:
            if svc in root_set:
                result[svc] = (ACTIONABLE, [svc])
            else:
                svc_roots = reachable_roots(svc)
                if svc_roots:
                    result[svc] = (SUPPRESSED, svc_roots)
                else:
                    result[svc] = (ACTIONABLE, [])
        elif svc in upstream:
            result[svc] = (RECOVERED, [])
        else:
            result[svc] = (REMOVED, [])
    return result


def snapshot_attribution(
    conn: sqlite3.Connection,
    upstream: dict[str, list[str]],
) -> dict[str, tuple[str, list[str]]]:
    """Read the current committed state inside ``conn``'s transaction and classify it."""
    down = {
        r["service"]
        for r in conn.execute("SELECT service FROM service_state WHERE status = 'down'")
    }
    tracked = {r["service"] for r in conn.execute("SELECT service FROM service_state")}
    return classify_services(upstream, down, tracked)


# ---------------------------------------------------------------------------
# Diffing / persistence
# ---------------------------------------------------------------------------


def record_changes(
    conn: sqlite3.Connection,
    before: dict[str, tuple[str, list[str]]],
    after: dict[str, tuple[str, list[str]]],
    *,
    trigger_type: str,
    trigger_ref: int,
    graph_revision: int,
) -> int:
    """Append one history row per service whose classification/root causes changed.

    Runs inside the caller's open write transaction; nothing is committed here.
    Returns the number of rows inserted.
    """
    inserted = 0
    for service in sorted(set(before) | set(after)):
        old = before.get(service)
        new = after.get(service)
        if new is None or old == new:
            # Nothing can become untracked (state rows are never deleted), and
            # an identical tuple means classification and root causes match.
            continue
        before_classification = old[0] if old is not None else None
        before_roots = json.dumps(old[1]) if old is not None else None
        conn.execute(
            "INSERT INTO attribution_changes (service, trigger_type, trigger_ref, "
            "graph_revision, before_classification, after_classification, "
            "before_root_causes, after_root_causes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                service,
                trigger_type,
                trigger_ref,
                graph_revision,
                before_classification,
                new[0],
                before_roots,
                json.dumps(new[1]),
            ),
        )
        inserted += 1
    return inserted


def list_changes(service: str, limit: int | None = None) -> list[dict]:
    """Return a service's attribution history in occurrence (commit) order."""
    with read_tx() as conn:
        query = (
            "SELECT id, service, trigger_type, trigger_ref, graph_revision, "
            "before_classification, after_classification, before_root_causes, "
            "after_root_causes, recorded_at "
            "FROM attribution_changes WHERE service = ? ORDER BY id ASC"
        )
        params: tuple = (service,)
        if limit is not None:
            query += " LIMIT ?"
            params = (service, limit)
        rows = conn.execute(query, params).fetchall()

    changes: list[dict] = []
    for r in rows:
        changes.append(
            {
                "id": r["id"],
                "service": r["service"],
                "trigger_type": r["trigger_type"],
                "trigger_ref": r["trigger_ref"],
                "graph_revision": r["graph_revision"],
                "before_classification": r["before_classification"],
                "after_classification": r["after_classification"],
                "before_root_causes": (
                    json.loads(r["before_root_causes"])
                    if r["before_root_causes"] is not None
                    else None
                ),
                "after_root_causes": json.loads(r["after_root_causes"]),
                "recorded_at": r["recorded_at"],
            }
        )
    return changes

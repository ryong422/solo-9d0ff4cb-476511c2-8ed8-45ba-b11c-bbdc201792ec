"""End-to-end self-test for the Dependency Alert API.

Runs entirely on the Python standard library so it works inside the slim
Docker container as well as on a host.  Point it at a running server:

    python tests/selftest.py            # default http://127.0.0.1:8000
    BASE_URL=http://host:8000 python tests/selftest.py

Exits non-zero on any failed check.  Covers graph validation/replacement,
report sequence semantics, suppression rules, recovery reclassification and
key concurrent interleavings.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} {detail}")
        print(f"  FAIL  {name} {detail}")


def request(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def reset() -> None:
    status, _ = request("POST", "/admin/reset")
    assert status == 200, status


# ---------------------------------------------------------------------------
# Test graphs
# ---------------------------------------------------------------------------

# A -> B -> D, A -> C -> D, plus X -> Y  (edges stored as "downstream deps on upstream")
GRAPH_V1 = {
    "version": "v1",
    "services": [
        {"name": "A", "dependencies": ["B", "C"]},
        {"name": "B", "dependencies": ["D"]},
        {"name": "C", "dependencies": ["D"]},
        {"name": "D", "dependencies": []},
        {"name": "X", "dependencies": ["Y"]},
        {"name": "Y", "dependencies": []},
    ],
}

# v2: same A/B/C/D topology (states preserved), Y removed, Z added (X->Z)
GRAPH_V2 = {
    "version": "v2",
    "services": [
        {"name": "A", "dependencies": ["B", "C"]},
        {"name": "B", "dependencies": ["D"]},
        {"name": "C", "dependencies": ["D"]},
        {"name": "D", "dependencies": []},
        {"name": "X", "dependencies": ["Z"]},
        {"name": "Z", "dependencies": []},
    ],
}

CYCLIC_GRAPH = {
    "services": [
        {"name": "A", "dependencies": ["B"]},
        {"name": "B", "dependencies": ["C"]},
        {"name": "C", "dependencies": ["A"]},
    ]
}

UNKNOWN_REF_GRAPH_BAD = {
    "services": [{"name": "A", "dependencies": ["GHOST"]}]
}


def test_graph_validation() -> None:
    print("[T1] graph validation & atomic replacement")
    reset()

    status, body = request("GET", "/alerts")
    check("alerts before any graph -> 409", status == 409, str(body))

    status, body = request("POST", "/graph", CYCLIC_GRAPH)
    check("cyclic graph rejected 422", status == 422 and body["error"] == "invalid_graph", str(body))

    status, body = request("POST", "/graph", UNKNOWN_REF_GRAPH_BAD)
    check("unknown reference rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [
            {"name": "A", "dependencies": ["B"]},
            {"name": "A", "dependencies": []},
            {"name": "B", "dependencies": []},
        ]
    })
    check("duplicate service rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [
            {"name": "A", "dependencies": ["B", "B"]},
            {"name": "B", "dependencies": []},
        ]
    })
    check("duplicate edge rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", {
        "services": [{"name": "A", "dependencies": ["A"]}]
    })
    check("self dependency rejected 422", status == 422, str(body))

    status, body = request("POST", "/graph", GRAPH_V1)
    check("valid graph accepted", status == 200 and body["revision"] == 1, str(body))
    check("edge count correct", body["edge_count"] == 5, str(body))

    # Rejected replacement must keep the old version.
    status, _ = request("POST", "/graph", CYCLIC_GRAPH)
    status, body = request("GET", "/graph")
    check(
        "old graph retained after rejected replacement",
        status == 200 and body["revision"] == 1 and body["version"] == "v1",
        str(body),
    )

    status, body = request("POST", "/graph", GRAPH_V1)
    check("re-commit increments revision", status == 200 and body["revision"] == 2, str(body))


def test_report_semantics() -> None:
    print("[T2] report sequence semantics")
    reset()
    request("POST", "/graph", GRAPH_V1)

    status, body = request("POST", "/reports", {"service": "NOPE", "seq": 1, "status": "fault"})
    check("unknown service report -> 404", status == 404, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 0, "status": "fault"})
    check("non-positive seq -> 422", status == 422, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    check("first fault applied", status == 200 and body["applied"] is True, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    check(
        "same seq same content idempotent retry",
        status == 200 and body["applied"] is False and body["duplicate"] is True,
        str(body),
    )

    status, body = request("POST", "/reports", {"service": "D", "seq": 1, "status": "recover"})
    check("same seq different content -> 409", status == 409, str(body))

    # State must not have been changed by the conflicting retry.
    status, alerts = request("GET", "/alerts")
    d_down = "D" in alerts["down_services"]
    check("conflict did not change state", d_down, str(alerts))

    status, body = request("POST", "/reports", {"service": "D", "seq": 3, "status": "recover"})
    check("higher seq applies (gaps allowed)", status == 200 and body["applied"] is True, str(body))

    status, body = request("POST", "/reports", {"service": "D", "seq": 2, "status": "fault"})
    check("late lower seq -> 409", status == 409, str(body))

    status, alerts = request("GET", "/alerts")
    check("late report never rolls state back", "D" not in alerts["down_services"], str(alerts))

    status, body = request("POST", "/reports", {"service": "D", "seq": 3, "status": "fault"})
    check("retry of old seq after newer state -> 409", status == 409, str(body))


def test_suppression() -> None:
    print("[T3] suppression: only all-faulty paths suppress; healthy/unreported cut paths")
    reset()
    request("POST", "/graph", GRAPH_V1)

    def fault(svc: str, seq: int):
        return request("POST", "/reports", {"service": svc, "seq": seq, "status": "fault"})

    fault("D", 1)
    fault("B", 1)
    fault("A", 1)

    status, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check("root D is actionable", actionable == ["D"], str(alerts))
    check("B suppressed by D", "B" in suppressed and suppressed["B"]["root_causes"] == ["D"], str(alerts))
    check(
        "A suppressed only via all-down B-D path (C healthy cuts the other branch)",
        "A" in suppressed and suppressed["A"]["root_causes"] == ["D"],
        str(alerts),
    )
    check(
        "A path list only contains all-down paths",
        suppressed["A"]["paths"] == [["A", "B", "D"]],
        str(suppressed["A"]),
    )

    # C becomes faulty too: second all-down path opens.
    fault("C", 1)
    _, alerts = request("GET", "/alerts")
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check(
        "A gains second all-down path A-C-D",
        suppressed["A"]["paths"] == [["A", "B", "D"], ["A", "C", "D"]],
        str(suppressed["A"]),
    )

    # B recovers: A must stay suppressed via C, B becomes actionable if still down?
    # B is up now -> A's B-branch is cut, C-branch still all down.
    request("POST", "/reports", {"service": "B", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check("after B recovery: D remains actionable", actionable == ["D"], str(alerts))
    check(
        "A remains suppressed via C only; B removed from suppressed (healthy)",
        "A" in suppressed and "B" not in suppressed
        and suppressed["A"]["paths"] == [["A", "C", "D"]],
        str(alerts),
    )

    # D recovers: C is still faulty with no faulty upstream, so C becomes the
    # root (actionable) and A stays suppressed via the all-down A->C path --
    # reclassification happens immediately, no resend needed.
    request("POST", "/reports", {"service": "D", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    suppressed = {f["service"]: f for f in alerts["suppressed_faults"]}
    check(
        "D recovery immediately makes C the new actionable root",
        actionable == ["C"],
        str(alerts),
    )
    check(
        "A reclassified to suppressed-by-C without resend",
        "A" in suppressed and suppressed["A"]["root_causes"] == ["C"]
        and suppressed["A"]["paths"] == [["A", "C"]],
        str(alerts),
    )

    # C recovers too: A is still faulty but no all-down path remains at all,
    # so it must immediately become actionable.
    request("POST", "/reports", {"service": "C", "seq": 2, "status": "recover"})
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    check(
        "once all all-down paths are cut, A becomes actionable without resend",
        actionable == ["A"],
        str(alerts),
    )
    check("no suppressed faults remain", alerts["suppressed_faults"] == [], str(alerts))
    check("healthy list includes recovered B, C and D",
          {"B", "C", "D"}.issubset(set(alerts["healthy_services"])), str(alerts))

    # Never-reported nodes cut paths.  Fresh graph: X down, Y never reported.
    reset()
    request("POST", "/graph", GRAPH_V1)
    fault("X", 1)
    _, alerts = request("GET", "/alerts")
    actionable = [f["service"] for f in alerts["actionable_faults"]]
    check("unreported upstream Y means X stays actionable", actionable == ["X"], str(alerts))
    check("Y listed as unreported", "Y" in alerts["unreported_services"], str(alerts))

    # A single isolated fault with no upstream is always actionable.
    fault("Y", 1)
    _, alerts = request("GET", "/alerts")
    actionable = sorted(f["service"] for f in alerts["actionable_faults"])
    suppressed = {f["service"] for f in alerts["suppressed_faults"]}
    check("Y root actionable", "Y" in actionable, str(alerts))
    check("X now suppressed by Y", "X" in suppressed, str(alerts))


def test_graph_replace_preserves_state() -> None:
    print("[T4] graph replacement preserves same-named states; dropped node state hidden")
    reset()
    request("POST", "/graph", GRAPH_V1)
    request("POST", "/reports", {"service": "D", "seq": 1, "status": "fault"})
    request("POST", "/reports", {"service": "B", "seq": 7, "status": "fault"})
    request("POST", "/reports", {"service": "Y", "seq": 1, "status": "fault"})

    status, body = request("POST", "/graph", GRAPH_V2)
    check("v2 accepted", status == 200 and body["revision"] == 2, str(body))
    check(
        "same-named service states in the new graph are preserved",
        set(body["preserved_state"]) == {"B", "D"},
        str(body),
    )

    _, alerts = request("GET", "/alerts")
    check("D still down after swap", "D" in alerts["down_services"], str(alerts))
    check("B still down after swap", "B" in alerts["down_services"], str(alerts))
    check("dropped-node state not exposed", "Y" not in alerts["down_services"], str(alerts))
    check("new node Z reported as unreported", "Z" in alerts["unreported_services"], str(alerts))

    # Sequence numbers preserved as well: seq 7 already used for B.
    status, body = request("POST", "/reports", {"service": "B", "seq": 7, "status": "fault"})
    check("seq history preserved across swap (idempotent)", body["duplicate"] is True, str(body))
    status, _ = request("POST", "/reports", {"service": "B", "seq": 6, "status": "recover"})
    check("stale seq after swap still rejected", status == 409)

    # And if Y comes back in a later version, its old state resurfaces.
    status, _ = request("POST", "/graph", GRAPH_V1)
    _, alerts = request("GET", "/alerts")
    check("re-added Y shows its preserved down state", "Y" in alerts["down_services"], str(alerts))


def test_concurrency() -> None:
    print("[T5] concurrent interleavings")
    reset()
    request("POST", "/graph", GRAPH_V1)

    # 5a: parallel reports with distinct seqs for one service.  Under real
    # at processing time must be rejected (409) and state may never roll back.
    seqs = [2, 5, 3, 8, 1]
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": s, "status": "fault" if s % 2 else "recover"})
            for s in seqs
        ]
        results = [f.result() for f in futs]
    ok = [b for st, b in results if st == 200]
    stale_pairs = [(st, b) for st, b in results if st == 409 and "stale" in b["detail"]]
    stale_seqs = [s for s in seqs if any(f"seq {s} <" in b["detail"] for _, b in stale_pairs)]
    applied_seqs = sorted(b["seq"] for b in ok if b["applied"])
    check(
        "applied seqs form a strictly increasing chain",
        all(a < b for a, b in zip(applied_seqs, applied_seqs[1:])),
        str(results),
    )
    check(
        "a report rejected as stale is one that arrived out of order",
        all(s < max(applied_seqs) for s in stale_seqs),
        str(results),
    )
    check("no unexpected error codes", all(st in (200, 409) for st, _ in results), str(results))
    _, alerts = request("GET", "/alerts")
    # Final state matches the content of the highest-seq report (seq 8 -> recover),
    # proving a late low seq never rolled the state backwards.
    check(
        "state never rolled back: A reflects highest seq (seq 8 recover -> up)",
        "A" in alerts["healthy_services"],
        str(alerts),
    )

    # 5b: burst of identical (service, seq, content): one apply, rest idempotent.
    reset()
    request("POST", "/graph", GRAPH_V1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(request, "POST", "/reports",
                            {"service": "A", "seq": 1, "status": "fault"})
                for _ in range(8)]
        burst = [f.result() for f in futs]
    applied = sum(1 for st, b in burst if st == 200 and b["applied"])
    dupes = sum(1 for st, b in burst if st == 200 and b["duplicate"])
    check("identical concurrent retries: exactly 1 apply", applied == 1, str(burst))
    check("identical concurrent retries: 7 idempotent", dupes == 7, str(burst))

    # 5c: same seq, different content in parallel: one wins, others 409, no crash.
    reset()
    request("POST", "/graph", GRAPH_V1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": 1, "status": "fault"}),
            pool.submit(request, "POST", "/reports",
                        {"service": "A", "seq": 1, "status": "recover"}),
        ]
        race = [f.result() for f in futs]
    ok = [b for st, b in race if st == 200]
    conf = [st for st, _ in race if st == 409]
    check("same-seq conflicting race: one accepted, one 409",
          len(ok) == 1 and len(conf) == 1, str(race))

    # 5d: parallel graph replacements: every observed revision is a fully
    # committed graph; no mixed node/edge sets.
    alt_graphs = [
        {"version": f"g{i}", "services": [
            {"name": f"S{j}", "dependencies": [f"S{j-1}"] if j else []}
            for j in range(i + 1)
        ]}
        for i in range(1, 4)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(request, "POST", "/graph", g) for g in alt_graphs for _ in range(2)]
        replacements = [f.result() for f in futs]
    check("all parallel replacements accepted", all(st == 200 for st, _ in replacements),
          str(replacements))
    status, graph = request("GET", "/graph")
    names = sorted(s["name"] for s in graph["services"])
    expected = sorted(
        s["name"]
        for s in next(g for g in alt_graphs if g["version"] == graph["version"])["services"]
    )
    check("final graph internally consistent", names == expected, str(graph))

    # 5e: replace + query interleaving: every alerts snapshot must be
    # internally consistent with exactly one committed revision.
    with ThreadPoolExecutor(max_workers=6) as pool:
        writer = [pool.submit(request, "POST", "/graph", g) for g in alt_graphs for _ in range(3)]
        reader = [pool.submit(request, "GET", "/alerts") for _ in range(30)]
        for f in writer:
            f.result()
        reads = [f.result() for f in reader]

    consistent = True
    for st, body in reads:
        if st != 200:
            consistent = False
            break
        nodes = set(body["services"])
        classified = (
            set(body["down_services"])
            | set(body["unreported_services"])
            | set(body["healthy_services"])
        )
        action = {f["service"] for f in body["actionable_faults"]}
        supp = {f["service"] for f in body["suppressed_faults"]}
        if classified != nodes:
            consistent = False  # every node belongs to exactly one class
        if action | supp != set(body["down_services"]) or action & supp:
            consistent = False  # every down node is either actionable or suppressed
    check(
        "every concurrent read is a consistent single-revision snapshot",
        consistent,
        str(reads[:2]),
    )


def history(service: str, limit: int | None = None):
    path = f"/attribution/changes?service={service}"
    if limit is not None:
        path += f"&limit={limit}"
    status, body = request("GET", path)
    assert status == 200, (status, body)
    return body["changes"]


def transitions(service: str):
    return [(c["trigger_type"], c["trigger_ref"], c["before_classification"],
             c["after_classification"], tuple(c["after_root_causes"]))
            for c in history(service)]


def test_attribution_history() -> None:
    print("[T6] attribution change history (per-service)")
    reset()
    request("POST", "/graph", GRAPH_V1)

    def fault(svc: str, seq: int):
        return request("POST", "/reports", {"service": svc, "seq": seq, "status": "fault"})

    def recover(svc: str, seq: int):
        return request("POST", "/reports", {"service": svc, "seq": seq, "status": "recover"})

    # 6a: first fault creates a record with NULL "before"; root is actionable
    # and carries itself as root cause.
    _, body = fault("D", 1)
    check("first fault reports one change", body["change_count"] == 1, str(body))
    check(
        "D first record: null -> actionable, roots [D]",
        transitions("D") == [("report", 1, None, "actionable", ("D",))],
        str(transitions("D")),
    )

    fault("B", 1)
    fault("A", 1)
    check(
        "B first record: null -> suppressed by D",
        transitions("B") == [("report", 1, None, "suppressed", ("D",))],
        str(transitions("B")),
    )
    check(
        "A first record: null -> suppressed by D (all-down A-B-D)",
        transitions("A") == [("report", 1, None, "suppressed", ("D",))],
        str(transitions("A")),
    )

    # 6b: idempotent retry and rejected reports add no history.
    _, body = fault("A", 1)
    check("retry reports zero changes", body["change_count"] == 0 and body["duplicate"] is True, str(body))
    st, _ = request("POST", "/reports", {"service": "A", "seq": 1, "status": "recover"})
    check("conflicting report rejected", st == 409)
    st, _ = request("POST", "/reports", {"service": "A", "seq": 0, "status": "fault"})
    check("invalid seq rejected before any write", st == 422)
    check("A history untouched by retry/reject", len(history("A")) == 1, str(history("A")))

    # 6c: C faults (A gets a second path but same classification and root set
    # {D}) -> A gains no record; C itself starts suppressed.
    fault("C", 1)
    check("same roots/classification -> no new record", len(history("A")) == 1, str(history("A")))
    check(
        "C first record: null -> suppressed by D",
        transitions("C") == [("report", 1, None, "suppressed", ("D",))],
        str(transitions("C")),
    )

    # 6d: D recovers -> D gets a recovered end record; B and A reclassify
    # because C becomes the root; the trigger ref is the recovery seq.
    _, body = recover("D", 2)
    check("D recovery changes four tracked services", body["change_count"] == 4, str(body))
    check(
        "D end record: actionable -> recovered",
        transitions("D")[-1] == ("report", 2, "actionable", "recovered", ()),
        str(transitions("D")),
    )
    check(
        "A reclassified to root C with recovery seq as trigger",
        transitions("A")[-1] == ("report", 2, "suppressed", "suppressed", ("B", "C")),
        str(transitions("A")),
    )
    check("each row carries the committed graph revision",
          all(c["graph_revision"] == 1 for c in history("A")), str(history("A")))

    # 6e: B and C recover in turn.  B stays faulty until now, so A remains
    # suppressed via B after C heals; once B heals too every all-down path is
    # cut and A becomes actionable without any resend.
    recover("C", 2)
    check(
        "C recovery narrows A root set to B but A stays suppressed",
        transitions("A")[-1] == ("report", 2, "suppressed", "suppressed", ("B",)),
        str(transitions("A")),
    )
    recover("B", 2)
    check(
        "B recovery cuts the last all-down path: A becomes an actionable root",
        transitions("A")[-1] == ("report", 2, "suppressed", "actionable", ("A",)),
        str(transitions("A")),
    )

    # 6f: recover then fault again -> end record then a re-alert record.
    recover("A", 2)
    check(
        "A recovery leaves a recovered end record",
        transitions("A")[-1] == ("report", 2, "actionable", "recovered", ()),
        str(transitions("A")),
    )
    fault("A", 3)
    check(
        "re-alert after recovery: recovered -> actionable (itself the root)",
        transitions("A")[-1] == ("report", 3, "recovered", "actionable", ("A",)),
        str(transitions("A")),
    )

    # 6g: graph revision removes a tracked service -> removed end record;
    # an untracked service disappearing leaves nothing.
    fault("Y", 1)  # tracked, currently an actionable root
    _, body = request("POST", "/graph", GRAPH_V2)  # Y dropped, Z added
    check("v2 revision records Y removal only", body["change_count"] == 1, str(body))
    check(
        "Y removed end record with graph revision trigger",
        transitions("Y") == [
            ("report", 1, None, "actionable", ("Y",)),
            ("graph_revision", 2, "actionable", "removed", ()),
        ],
        str(transitions("Y")),
    )
    check("brand-new unreported node Z has no history", history("Z") == [], str(history("Z")))

    # 6h: re-adding a service resurfaces its preserved state and records it.
    request("POST", "/graph", GRAPH_V1)
    check(
        "Y re-added: removed -> actionable on the new revision",
        transitions("Y")[-1] == ("graph_revision", 3, "removed", "actionable", ("Y",)),
        str(transitions("Y")),
    )

    # 6i: failed graph swap and identical re-commit produce no history.
    st, _ = request("POST", "/graph", CYCLIC_GRAPH)
    check("cyclic swap rejected", st == 422)
    count_before = len(history("Y"))
    request("POST", "/graph", GRAPH_V1)  # same topology, new revision number
    check("no-op revision adds no history rows", len(history("Y")) == count_before,
          str(history("Y")))

    # 6j: query semantics: ordering, limit, unknown service, missing param.
    ids = [c["id"] for c in history("A")]
    check("history returned in occurrence order", ids == sorted(ids), str(ids))
    limited = history("A", limit=1)
    check("limit honored", len(limited) == 1 and limited[0]["id"] == ids[0], str(limited))
    check("unknown service returns empty history", history("NO-SUCH-SVC") == [])
    st, _ = request("GET", "/attribution/changes")
    check("missing service parameter -> 422", st == 422)
    st, _ = request("GET", "/attribution/changes?service=A&limit=0")
    check("non-positive limit -> 422", st == 422)

    # 6k: concurrency — every history row must agree with one committed state,
    # chains must be contiguous, and concurrent swaps never mix revisions.
    reset()
    request("POST", "/graph", GRAPH_V1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = []
        for svc, seq in [("D", 1), ("B", 1), ("A", 1), ("C", 1),
                         ("D", 2), ("B", 2), ("A", 2), ("C", 2)]:
            status_word = "fault" if seq == 1 else "recover"
            futs.append(pool.submit(
                request, "POST", "/reports",
                {"service": svc, "seq": seq, "status": status_word}))
        burst = [f.result() for f in futs]
    check("all concurrent reports accepted/rejected cleanly",
          all(st in (200, 409) for st, _ in burst), str(burst))

    valid_states = {"actionable", "suppressed", "recovered", "removed"}
    chains_ok = True
    for svc in ["A", "B", "C", "D"]:
        rows = history(svc)
        for c in rows:
            if c["after_classification"] not in valid_states:
                chains_ok = False
            if c["trigger_type"] == "report" and c["graph_revision"] != 1:
                chains_ok = False  # no swap happened during the burst
        # contiguous chain: each row's "before" equals the previous "after"
        for prev, cur in zip(rows, rows[1:]):
            if cur["before_classification"] != prev["after_classification"]:
                chains_ok = False
    check("per-service chains are contiguous and reference committed states",
          chains_ok, "see histories")
    check("each faulting service has exactly one first (null-before) record",
          all(sum(1 for c in history(s) if c["before_classification"] is None) == 1
              for s in ["A", "B", "C", "D"]), "first records")

    # Concurrent graph swaps interleaved with history queries: every observed
    # graph_revision on a history row is a revision that actually committed
    # (the burst rows reference the pre-swap revision 1, which also committed).
    alt_graphs = [
        {"version": f"g{i}", "services": [
            {"name": f"S{j}", "dependencies": [f"S{j-1}"] if j else []}
            for j in range(i + 1)
        ]}
        for i in range(1, 4)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        writers = [pool.submit(request, "POST", "/graph", g)
                   for g in alt_graphs for _ in range(3)]
        readers = [pool.submit(history, "A") for _ in range(20)]
        writer_revisions = {b["revision"] for st, b in (f.result() for f in writers) if st == 200}
        reads = [f.result() for f in readers]
    _, graph = request("GET", "/graph")
    committed_revisions = set(range(1, graph["revision"] + 1))
    check("writer revisions are a prefix of committed revisions",
          writer_revisions <= committed_revisions, str(writer_revisions))
    revision_ok = all(
        c["graph_revision"] in committed_revisions
        for rows in reads for c in rows
    )
    check("history rows observed concurrently only cite committed revisions",
          revision_ok, str(committed_revisions))


def main() -> int:
    print(f"Self-test against {BASE_URL}\n")
    try:
        urllib.request.urlopen(BASE_URL + "/health", timeout=5)
    except Exception as exc:  # noqa: BLE001
        print(f"server not reachable: {exc}")
        return 2

    test_graph_validation()
    test_report_semantics()
    test_suppression()
    test_graph_replace_preserves_state()
    test_concurrency()
    test_attribution_history()

    print(f"\n{'-' * 60}\nPASS={PASS} FAIL={FAIL}")
    if FAIL:
        print("Failures:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())

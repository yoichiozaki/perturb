"""The v3alpha1 search of a scripted workload, from R-SEARCH (#94).

The run oracle decides every arm. A serial enumeration suffices even when a
host runs proposals concurrently: only commitments in proposal order count.
Resume takes an earlier answer of this interpreter, not untrusted JSON. The
native readers check the records and their forgeries independently.
"""

from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Iterator, Sequence
from typing import Any

from oracle import V3, Oracle

RULES = {
    "R-SEARCH-1": "a failed baseline is incomplete, not a violation",
    "R-SEARCH-2": "a site takes its largest ordinal when the trials differ",
    "R-SEARCH-3": "a delay leaves the same call open only off the virtual clock",
    "R-SEARCH-4": "every write admits response loss, even without a commit",
    "R-SEARCH-5": "late placements always wait for one later call",
    "R-SEARCH-6": "do not extend a candidate one short of the depth",
    "R-SEARCH-7": "a one-fault prefix can add a fault on an operation tried alone",
    "R-SEARCH-8": "a lasting timeout does not contain its exact single timeout",
    "R-SEARCH-9": "only failed treatments can count as missed",
    "R-SEARCH-10": "show trial one even when only a later trial proves the finding",
    "R-SEARCH-11": "count injections instead of treatments in each exposure",
    "R-SEARCH-12": "the automatic placement of a registered kind costs nothing",
    "R-SEARCH-13": "a budget cut outranks an interruption of its drain",
    "R-SEARCH-14": "a cut hides an earlier finding in the verdict",
    "R-SEARCH-15": "changing the candidate budget drops the inherited work limit",
    "R-SEARCH-16": "the boundary counts exposed treatments, not candidates",
    "R-SEARCH-17": "check the size bound before charging the next candidate",
}

Doc = dict[str, Any]
FaultSet = frozenset[frozenset[tuple[str, Any]]]
SIGNALS = ("fail", "timeout", "response_loss", "defer")
PHASES = ("admit", "dispatch", "response", "acknowledge")
EXPOSURES = ("applied", "unknown", "ineffective")
VERDICTS = ("passed", "violation", "incomplete", "ineffective")
PLACEMENT_ONLY = {"late", "redeliver", "outage"}


def _design(definition: Doc) -> Doc:
    if definition["apiVersion"] != V3:
        raise ValueError(f"The search oracle requires {V3}")
    if (
        {"profile", "script"} & definition.keys()
        or definition.get("sampling") not in (None, "scripted")
        or any("arm" in check for check in definition["checks"])
    ):
        raise ValueError("The search oracle needs a supported scripted design")
    faults = []
    for f in definition["faults"]:
        defaults = {"chance": 10000, "start": 1, "end": 256, "limit": 1}
        if f["kind"] == "outage":
            defaults["limit"] = 256
        if f["kind"] == "late" and "ms" not in f:
            defaults["calls"] = 1
        faults.append({**defaults, **f})
    return {
        "max_calls": 64,
        "deadline_ms": 300000,
        **definition,
        "hypothesis": "redacted",
        "faults": faults,
    }


def _phase(kind: str, registered: Doc) -> str:
    if kind in ("replace", "late", "redeliver"):
        return "dispatch"
    if kind == "response_loss":
        return "acknowledge"
    return registered["kinds"].get(kind, "admit")


def _effects(design: Doc, registered: Doc) -> Iterator[Doc]:
    for kind in SIGNALS:
        yield {"kind": kind}
    for kind in sorted(registered["kinds"]):
        yield {"kind": kind, "automatic": True}
    for f in design["faults"]:
        if f["kind"] not in (*SIGNALS, "outage"):
            yield f
    for f in design["faults"]:
        if f["kind"] == "outage" or (
            f["kind"] in ("fail", "timeout")
            and f["limit"] > 1
            and "invocation" not in f
        ):
            yield f


def _size(*items: object) -> int:
    """Compact ASCII entries, each with a separator (R-SEARCH-17)."""
    return sum(len(json.dumps(item, separators=(",", ":"))) + 1 for item in items)


class SearchOracle:
    def __init__(self, definition: Doc, mutant: str | None = None) -> None:
        if mutant is not None and mutant not in RULES:
            raise ValueError(f"Unknown search rule {mutant}")
        self.design = _design(definition)
        self.mutant = mutant
        self.tags: set[str] = set()
        self.examined = 0
        self.arms = 0
        self.document: Doc = {}

    def wrong(self, rule: str) -> bool:
        self.tags.add(rule)
        return self.mutant == rule

    def sites(self, after: int, rows: list[Doc]) -> tuple[list[Doc], list[Doc]]:
        """Intersect the observed calls. Scripts make no adapter offers."""
        largest = self.wrong("R-SEARCH-2")
        registered = self.document["registered"]
        observations: dict[tuple[str, str, int], list[Doc]] = {}
        continued = []
        for row in rows:
            events = row["events"]
            commits = {e["call"] for e in events if e["kind"] == "commit"}
            last = next((e for e in reversed(events) if e["kind"] == "inject"), None)
            calls = [e for e in events if e["kind"] == "call"]
            seen: Counter[tuple[str, str]] = Counter()
            for ordinal, e in enumerate(calls, 1):
                op, agent = e["name"], e["agent"]
                seen[op, agent] += 1
                key = (op, agent, seen[op, agent])
                observation = {
                    "ordinal": ordinal,
                    "committed": e["seq"] in commits,
                    "concurrent": e.get("gather", False),
                }
                if last is None or e["seq"] > last["seq"]:
                    observations.setdefault(key, []).append(observation)
                elif e["seq"] == last["call"] and not last["stop"]:
                    timed = ("domains" in self.design) != self.wrong("R-SEARCH-3")
                    if last["name"] != "delay" or timed:
                        continued.append(
                            (key, observation, _phase(last["name"], registered))
                        )

        sites, varied = [], []
        same = len(continued) == len(rows) and bool(continued)
        if same:
            observations = {continued[0][0]: [c[1] for c in continued], **observations}
        for (op, agent, n), shown in observations.items():
            identity = {
                "after": after,
                "operation": op,
                "agent": agent,
                "invocation": n,
            }
            if len(shown) != len(rows):
                varied.append({**identity, "trials": len(shown)})
                continue
            ordinals = {c["ordinal"] for c in shown}
            site = {
                **identity,
                "ordinal": max(ordinals) if largest or len(ordinals) == 1 else 0,
                "capability": registered["operations"][op],
                "committed": all(c["committed"] for c in shown),
                "concurrent": all(c["concurrent"] for c in shown),
                "offers": [],
            }
            if same and not sites:
                site["phase"] = continued[0][2]
            sites.append(site)
        return sites, varied

    def fits(self, site: Doc, effect: Doc) -> bool:
        uncommitted = self.wrong("R-SEARCH-4")
        kind = effect["kind"]
        if effect.get("automatic"):
            return kind in site["offers"]
        if kind == "outage" or "limit" in effect and kind in ("fail", "timeout"):
            return site["ordinal"] > 0
        if kind == "defer":
            return site["concurrent"]
        if kind == "replace":
            return site["capability"] == "read"
        if kind in ("response_loss", "late", "redeliver"):
            return site["capability"] == "write" and (
                site["committed"] or uncommitted and kind == "response_loss"
            )
        return True

    def place(self, site: Doc, effect: Doc) -> tuple[Doc, FaultSet]:
        """Materialize one effect and the extra single fault it covers, if any."""
        one_call = self.wrong("R-SEARCH-5")
        kind = effect["kind"]
        if kind == "outage":
            fault = {
                k: effect[k]
                for k in ("kind", "domain", "limit", "ms", "until")
                if k in effect
            }
            return {**fault, "start": site["ordinal"]}, frozenset()
        exact = {k: site[k] for k in ("operation", "agent", "invocation")}
        exact["kind"] = kind
        if kind in ("fail", "timeout") and "limit" in effect:
            omit = self.mutant == "R-SEARCH-8" and kind == "timeout"
            single = frozenset() if omit else frozenset({frozenset(exact.items())})
            del exact["invocation"]
            return {**exact, "start": site["ordinal"], "limit": effect["limit"]}, single
        for k in ("value", "ms", "calls"):
            if k in effect:
                exact[k] = 1 if k == "calls" and one_call else effect[k]
        return exact, frozenset()

    def candidate(self, faults: list[Doc], run: Doc) -> Doc:
        """Attribute failures only to exercised combinations (R-SEARCH-9..11)."""
        failed_only = self.wrong("R-SEARCH-9")
        rows = run["results"]
        treated = [r for r in rows if r["arm"] == "treatment"]
        exposures = [dict.fromkeys(EXPOSURES, 0) for _ in faults]
        failed: list[int] = []
        missed = exposed = idle = 0
        for row in treated:
            issues = row["issues"]
            hits: list[list[str]] = [[] for _ in faults]
            for e in row["events"]:
                if e["kind"] == "inject":
                    hits[e["rule"] - 1].append(e["exposure"])
            for counts, kinds in zip(exposures, hits, strict=True):
                if kinds:
                    if self.wrong("R-SEARCH-11"):
                        for k in kinds:
                            counts[k] += 1
                    else:
                        counts[next(k for k in EXPOSURES if k in kinds)] += 1
            applied = all("applied" in kinds for kinds in hits)
            exposed += applied
            if any(i.startswith(("miss-", "unexposed-")) for i in issues) or (
                not applied and issues[-1:] in (["unhandled"], ["exhausted"])
            ):
                missed += not failed_only or row["outcome"] == "Failed"
            elif row["outcome"] == "Failed":
                failed.append(row["trial"])
            if (
                row["outcome"] == "Not Exercised"
                and issues
                and all(i.startswith("unexposed-") for i in issues)
                and not any("unknown" in kinds for kinds in hits)
            ):
                idle += 1
        verdict = (
            "violation"
            if failed
            else "passed"
            if run["verdict"] == "passed"
            else "ineffective"
            if idle == self.design["trials"]
            else "incomplete"
        )
        failing = [r for r in rows if r["outcome"] != "Passed"]
        trial = 1 if verdict == "passed" else next((r["trial"] for r in failing), None)
        first = self.wrong("R-SEARCH-10")
        if failed:
            trial = 1 if first else failed[0]
        return {
            "faults": faults,
            "verdict": verdict,
            "issues": list(dict.fromkeys(i for r in failing for i in r["issues"])),
            "treatments": {
                "passed": sum(r["outcome"] == "Passed" for r in treated),
                "failed": len(failed),
                "missed": missed,
            },
            "exposures": exposures,
            "exposed": exposed,
            "evidence": [r for r in rows if r["trial"] == trial],
        }

    def explore(
        self,
        script: Doc,
        *,
        second: Doc | None = None,
        variant: str = "custom",
        depth: int = 2,
        budget: int = 256,
        parallel: int = 1,
        alone: Sequence[str] = (),
        work: int | None = None,
        stop: int | None = None,
        stopPoll: int | None = None,
        limit: int = 128 * 1024 * 1024,
        resume: SearchOracle | None = None,
    ) -> Doc:
        """Compute the search record; stop and stopPoll script the host's stop."""
        replayed = resume.examined if resume else 0
        self.examined = self.arms = 0
        self.tags.clear()
        design = self.design
        script = {**script, "metrics": dict(sorted(script["metrics"].items()))}
        if second is not None:
            second = {**second, "metrics": dict(sorted(second["metrics"].items()))}
        registered = {
            "operations": dict(sorted(script["operations"].items())),
            "kinds": {
                k: h.get("phase", "admit")
                for k, h in sorted(script.get("handlers", {}).items())
            },
        }
        if second and (
            not second["operations"].items() <= script["operations"].items()
            or second.get("handlers") != script.get("handlers")
        ):
            raise ValueError("The second workload needs the same host registrations")
        known = {*SIGNALS, "delay", "replace", *PLACEMENT_ONLY, *registered["kinds"]}
        if any(f["kind"] not in known for f in design["faults"]):
            raise ValueError("Unknown search effect")
        for value, top in (
            (depth, 16),
            (budget, 10000),
            (parallel, 64),
            (1 if work is None else work, 1000000),
        ):
            if type(value) is not int or not 1 <= value <= top:
                raise ValueError("Invalid search setting")
        if stopPoll is not None and (budget != 1 or parallel != 1 or stopPoll < 2):
            raise ValueError("A drain poll follows the first serial candidate")
        lone = sorted(set(alone))
        if not set(lone) <= registered["operations"].keys():
            raise ValueError("Unregistered operation in alone")

        def alone_fault(f: Doc) -> bool:
            return (
                not set(lone).isdisjoint(design["domains"][f["domain"]])
                if f["kind"] == "outage"
                else f["operation"] in lone
            )

        saved = None
        if resume is not None:
            forget = self.wrong("R-SEARCH-15")
            saved = resume.document
            if (
                not saved
                or saved["design"] != design
                or saved["variant"] != variant
                or saved["registered"] != registered
                or saved["depth"] != depth
                or saved["boundary"]["alone"] != lone
                or budget < len(saved["candidates"])
                or work is not None
                and work < replayed
            ):
                raise ValueError("Incompatible search checkpoint")
            if work is None and not (forget and budget != saved["budget"]):
                work = saved.get("work")
            if saved["control"] == "incomplete" and saved.get("halt") == "stop":
                saved = None
            elif saved["complete"] or saved["control"] != "passed":
                self.document = saved
                self.examined = replayed
                return saved

        if saved:
            baseline = saved["boundary"]["baseline"]
        else:
            baseline = Oracle({**design, "faults": []}).rows(
                script, controls_only=True, second=second, stopped=stop == 0
            )
            if stop != 0:
                self.arms += len(baseline)
        ignore_failure = self.wrong("R-SEARCH-1")
        control = "incomplete"
        if not ignore_failure and any(r["outcome"] == "Failed" for r in baseline):
            control = "violation"
        elif len(baseline) == design["trials"] and all(
            r["outcome"] == "Passed" for r in baseline
        ):
            control = "passed"

        candidates: list[Doc] = []
        omitted = dict.fromkeys(
            (
                "incompatible",
                "alone",
                "varied",
                "superset",
                "budget",
                "size",
                "stopped",
            ),
            0,
        )
        boundary: Doc = {
            "baseline": baseline,
            "extended": [],
            "calls": [],
            "alone": lone,
            "eligible": 0,
            "attempted": 0,
            **dict.fromkeys(VERDICTS, 0),
            "exposed": 0,
            "omitted": omitted,
        }
        doc = self.document = {
            "apiVersion": V3,
            "name": design["name"],
            "target": design["target"],
            "variant": variant,
            "depth": depth,
            "budget": budget,
            **({"work": work} if work is not None else {}),
            "control": control,
            "complete": False,
            "verdict": "incomplete",
            "candidates": candidates,
            "findings": [],
            "varied": [],
            "boundary": boundary,
            "design": design,
            "registered": registered,
            "manifest": saved["manifest"] if saved else {"workload": script["name"]},
        }
        self.tags.update(("R-SEARCH-13", "R-SEARCH-14", "R-SEARCH-16"))
        if control != "passed":
            doc["verdict"] = control
            if control == "incomplete" and any(
                r["issues"] == ["aborted"] for r in baseline
            ):
                doc["halt"] = "stop"
            return doc

        before_charge = self.wrong("R-SEARCH-17")
        used = _size(doc) - 1 + 126
        sites, varied = self.sites(0, baseline)
        used += _size(*sites, *varied)
        boundary["calls"].extend(sites)
        doc["varied"].extend(varied)
        frontiers: deque[tuple[list[Doc], FaultSet, list[Doc]]] = deque(
            [([], frozenset(), sites)]
        )
        effects = list(_effects(design, registered))

        def placements() -> Iterator[tuple[list[Doc], FaultSet, Doc, Doc]]:
            while frontiers:
                prefix, covered, calls = frontiers.popleft()
                for site in calls:
                    for effect in effects:
                        if "domain" in effect:
                            if (
                                site["operation"]
                                not in design["domains"][effect["domain"]]
                            ):
                                continue
                        elif any(
                            effect.get(k, site[k]) != site[k]
                            for k in ("operation", "agent")
                        ):
                            continue
                        if "phase" in site and PHASES.index(
                            _phase(effect["kind"], registered)
                        ) <= PHASES.index(site["phase"]):
                            continue
                        yield prefix, covered, site, effect

        fitting: set[FaultSet] = set()
        unfit: set[FaultSet] = set()
        combined: set[FaultSet] = set()
        findings: list[FaultSet] = []
        old = saved["candidates"] if saved else []
        later = (
            {x["after"]: x["rows"] for x in saved["boundary"]["extended"]}
            if saved
            else {}
        )
        drain = "stopped" if stop == 0 and not old else None
        polls = 1  # The first poll is on entering the drain.
        for prefix, covers, site, effect in placements():
            if self.examined == work:
                doc["halt"] = "work"
                break
            if drain:
                polls += 1
                if (
                    stop in (0, len(candidates))
                    and self.examined > 0
                    and self.examined % 128 == 0
                ) or polls == stopPoll:
                    doc.update(halt="stop", stoppedAt=self.examined)
                    break
            if not (self.wrong("R-SEARCH-12") and effect.get("automatic")):
                self.examined += 1
            fault, single = self.place(site, effect)
            faults = [*prefix, fault]
            key = frozenset(frozenset(f.items()) for f in faults)
            if not self.fits(site, effect):
                unfit.add(key)
                continue
            if prefix and alone_fault(fault):
                if not self.wrong("R-SEARCH-7") or len(prefix) > 1:
                    combined.add(key)
                    continue
            self.tags.add("R-SEARCH-8")
            if key in fitting:
                continue
            fitting.add(key)
            covered = covers | key | single
            if any(finding <= covered for finding in findings):
                omitted["superset"] += 1
                continue
            if drain:
                omitted[drain] += 1
                continue

            number = len(candidates) + 1
            if number <= len(old):
                candidate = old[number - 1]
                if candidate["faults"] != faults:
                    raise ValueError("The checkpoint is not the search prefix")
                rows = [*candidate["evidence"], *later.get(number, [])]
            else:
                if fault["kind"] in PLACEMENT_ONLY:
                    raise ValueError(f"The run oracle cannot execute {fault['kind']}")
                result = Oracle({**design, "faults": faults}).run(script, second=second)
                rows = result["results"]
                self.arms += len(rows)
                candidate = self.candidate(faults, result)

            verdict = candidate["verdict"]
            if lone:
                self.tags.add("R-SEARCH-7")
            max_depth = depth - 1 if self.wrong("R-SEARCH-6") else depth
            grows = (
                verdict == "passed"
                and len(faults) < max_depth
                and not any(map(alone_fault, faults))
            )
            calls, varied = (
                self.sites(number, [r for r in rows if r["arm"] == "treatment"])
                if grows
                else ([], [])
            )
            extra = []
            if grows and design["trials"] > 1:
                extra.append(
                    {"after": number, "rows": [r for r in rows if r["trial"] > 1]}
                )
            finding = [number] if verdict == "violation" else []
            cost = _size(candidate, *finding, *calls, *varied, *extra)
            if (used if before_charge else used + cost) > limit:
                drain = "size"
                omitted[drain] = 1
                continue
            used += cost
            candidates.append(candidate)
            if finding:
                findings.append(key)
                doc["findings"].append(number)
            if grows:
                frontiers.append((faults, covered, calls))
                doc["varied"].extend(varied)
                boundary["calls"].extend(calls)
                boundary["extended"].extend(extra)
            if number == budget:
                drain = "budget"
            elif number >= len(old) and stop in (0, number):
                drain = "stopped"

        if drain and omitted[drain]:
            if self.wrong("R-SEARCH-13") and drain == "budget":
                doc["halt"] = "budget"
            doc.setdefault("halt", "stop" if drain == "stopped" else drain)
        doc["complete"] = "halt" not in doc
        omitted.update(
            incompatible=len(unfit - fitting),
            alone=len(combined),
            varied=len(doc["varied"]),
        )
        boundary["attempted"] = len(candidates)
        boundary["eligible"] = len(fitting)
        count_rows = self.wrong("R-SEARCH-16")
        for candidate in candidates:
            boundary[candidate["verdict"]] += 1
            n = candidate["exposed"]
            boundary["exposed"] += n if count_rows else int(n > 0)
        if findings and not (self.wrong("R-SEARCH-14") and not doc["complete"]):
            doc["verdict"] = "violation"
        elif doc["complete"] and boundary["passed"] and not boundary["incomplete"]:
            doc["verdict"] = "passed"
        return doc

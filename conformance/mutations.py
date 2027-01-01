"""Run real oracle tests on isolated mutations, never editing the checkout.

Usage: python conformance/mutations.py [--part python|dotnet|typescript]
       [--shard K/N]
       [--jobs N] | --shared

Each check runs its mutations in scratch trees of its own. ``--jobs`` (or the
environment variable PERTURB_JOBS, default 1) sets how many trees each check
runs side by side; ``--shard K/N`` runs every Nth mutation from the Kth, so N
shards together run each mutation once.

A mutation of a core counts only when a test fails on it (#94). Each one is
then matched to the tests that failed, which the log names and
artifacts/mutations/<runtime>-<K>of<N>.json lists; any other outcome fails the
gate under its own name: survived, compile error, crash, missing tests (fewer
tests ran than on the unchanged tree) or no tests.
"""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]

# The same wrong rule in both SDKs (#32), each named by the numbered rule of
# spec/contract.md it breaks. Both halves must fail the reference interpreter's
# vectors (python/tests/test_oracle.py and ScriptTests); comparing the two SDKs
# cannot see a mistake they share, which `--shared` measures.
SHARED = [
    (
        "R-SCHED-1",
        ("engine.py", "or fault.agent not in (None, agent)", "or False"),
        ("Trial.cs", "|| (fault.Agent != null && agent != fault.Agent)", ""),
    ),
    (
        "R-SCHED-2",
        ("engine.py", "or (fault.after and fault.after not in self.marks)", "or False"),
        ("Trial.cs", "|| (fault.After != null && !Marks.Contains(fault.After))", ""),
    ),
    (
        "R-SCHED-4",
        (
            "engine.py",
            "and fault.start <= self.calls <= fault.end",
            "and fault.start <= self.calls < fault.end",
        ),
        (
            "Trial.cs",
            "Calls >= fault.Start && Calls <= fault.End",
            "Calls >= fault.Start && Calls < fault.End",
        ),
    ),
    (
        "R-SCHED-5",
        ("engine.py", "(idx + 1) * 9176", "idx * 9176"),
        ("Trial.cs", "(i + 1) * 9176", "i * 9176"),
    ),
    (
        "R-SCHED-10",
        (
            "engine.py",
            "if self._schedule.calls >= self._plan.max_calls or",
            "if self._schedule.calls > self._plan.max_calls or",
        ),
        (
            "Trial.cs",
            "            EnsureActive();\n            if (schedule.Calls == experiment.MaxCalls ||",
            "            EnsureActive();\n            if (schedule.Calls == experiment.MaxCalls + 1 ||",
        ),
    ),
    (
        "R-GATHER-1",
        (
            "engine.py",
            'member = self.state.index("waiting")',
            'member = len(self.state) - 1 - self.state[::-1].index("waiting")',
        ),
        (
            "Trial.cs",
            "int member = Array.IndexOf(state, State.Waiting);",
            "int member = Array.LastIndexOf(state, State.Waiting);",
        ),
    ),
    (
        "R-GATHER-3",
        (
            "engine.py",
            "member = self._deferred.pop(0)",
            "member = self._deferred.pop()",
        ),
        (
            "Trial.cs",
            "member = deferred[0];\n            deferred.RemoveAt(0);",
            "member = deferred[^1];\n            deferred.RemoveAt(deferred.Count - 1);",
        ),
    ),
    (
        "R-GATHER-4",
        (
            "engine.py",
            "for task in tasks:\n            if task.cancelled():",
            "for task in reversed(tasks):\n            if task.cancelled():",
        ),
        (
            "Trial.cs",
            "foreach (var task in tasks) await task.ConfigureAwait(false);",
            "foreach (var task in Enumerable.Reverse(tasks)) await task.ConfigureAwait(false);",
        ),
    ),
    (
        "R-ATTEMPT-2",
        (
            "reporting.py",
            'if event.kind in ("commit", "unknown") and own in quiet:',
            "if False:",
        ),
        (
            "Run.cs",
            'if (e.Kind is "commit" or "unknown" && quiet.Contains(own))',
            "if (quiet.Count < 0)",
        ),
    ),
    (
        "R-ATTEMPT-3",
        (
            "engine.py",
            "member is not None and len(member[0].state) > 1",
            "member is not None",
        ),
        ("Trial.cs", "membership is { Group.Size: > 1 }", "membership is not null"),
    ),
    (
        "R-OUT-2",
        (
            "engine.py",
            'for e in events if e.kind != "note"]',
            "for e in events]",
        ),
        (
            "Runner.cs",
            'var events = observation.Events.Where(e => e.Kind != "note").ToArray();',
            "var events = observation.Events.ToArray();",
        ),
    ),
    (
        "R-OUT-5",
        (
            "engine.py",
            "    if False in verdicts:\n",
            '    if any(i.startswith("miss-") for i in issues):\n'
            '        return "Not Exercised", tuple(issues)\n'
            "    if False in verdicts:\n",
        ),
        (
            "Runner.cs",
            'string outcome = issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
            'string outcome = issues.Any(i => i.StartsWith("miss-", StringComparison.Ordinal)) ? "Not Exercised"\n'
            '            : issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
        ),
    ),
]

# One control per R-SEARCH rule, in number order, in each native search (#94).
SEARCH_PYTHON = [
    (
        "exploration.py",
        'if "Failed" in control_outcomes',
        'if "Failed" in control_outcomes and "Passed" in control_outcomes',
    ),
    (
        "exploration.py",
        "min(ordinals[key]) if len(ordinals[key]) == 1 else 0,",
        "max(ordinals[key]),",
    ),
    (
        "exploration.py",
        'and (timed or injections[-1].name != "delay")',
        'and (not timed or injections[-1].name != "delay")',
    ),
    (
        "exploration.py",
        'return site.capability == "write" and site.committed',
        'return site.capability == "write" and (self.kind == "response_loss" or site.committed)',
    ),
    ("exploration.py", "calls=self.calls,", "calls=1 if self.calls else None,"),
    ("exploration.py", "and len(faults) < depth", "and len(faults) + 1 < depth"),
    (
        "exploration.py",
        "if prefix and effect.lone(site, self._alone):",
        "if len(prefix) > 1 and effect.lone(site, self._alone):",
    ),
    (
        "exploration.py",
        "if effect.lasts:",
        'if effect.lasts and effect.kind == "fail":',
    ),
    (
        "exploration.py",
        "sum(_missed(row, size) for row in treated)",
        'sum(_missed(row, size) and row.outcome == "Failed" for row in treated)',
    ),
    (
        "exploration.py",
        "return _failed(row, size, blockers)",
        "return row.trial == 1 or _failed(row, size, blockers)",
    ),
    (
        "exploration.py",
        "for rule, exposure in _shown_exposures(row).items():",
        'for rule, exposure in ((e.rule, e.exposure) for e in row.events if e.kind == "inject"):',
    ),
    (
        "exploration.py",
        "self.examined += 1",
        "self.examined += int(not effect.offered)",
    ),
    (
        "exploration.py",
        "if self.cut:\n            return self.cut",
        'if self.cut:\n            return "budget" if over and pending else self.cut',
    ),
    (
        "exploration.py",
        'if "violation" in verdicts:',
        'if self.complete and "violation" in verdicts:',
    ),
    (
        "exploration.py",
        "work = _resume.work",
        "work = _resume.work if _resume.budget == budget else None",
    ),
    (
        "exploration.py",
        "sum(c.exposed > 0 for c in candidates)",
        "sum(c.exposed for c in candidates)",
    ),
    ("exploration.py", "if used + added > RECORD_LIMIT:", "if used > RECORD_LIMIT:"),
]

SEARCH_DOTNET = [
    (
        "Exploration.cs",
        'controls.Any(a => a.Row.Outcome == "Failed") ? "violation"',
        'controls.Any(a => a.Row.Outcome == "Failed") ? "incomplete"',
    ),
    (
        "Exploration.cs",
        "ordinals[key].Count == 1 ? ordinals[key].Single() : 0",
        "ordinals[key].Max()",
    ),
    (
        "Exploration.cs",
        '(timed || injection.Name != "delay")',
        '(!timed || injection.Name != "delay")',
    ),
    (
        "Exploration.cs",
        "site.Capability == OperationKind.Write && site.Committed",
        'site.Capability == OperationKind.Write && (Kind == "response_loss" || site.Committed)',
    ),
    ("Exploration.cs", "{ Calls = Calls };", "{ Calls = Calls.HasValue ? 1 : null };"),
    (
        "Exploration.cs",
        "candidate.Faults.Count < depth",
        "candidate.Faults.Count + 1 < depth",
    ),
    (
        "Exploration.cs",
        "if (prefix.Length > 0 && effect.Lone(site, alone))",
        "if (prefix.Length > 1 && effect.Lone(site, alone))",
    ),
    (
        "Exploration.cs",
        "if (effect.Lasts)",
        'if (effect.Lasts && effect.Kind == "fail")',
    ),
    (
        "Exploration.cs",
        "treated.Count(r => Missed(r, faults.Length))",
        'treated.Count(r => Missed(r, faults.Length) && r.Outcome == "Failed")',
    ),
    (
        "Exploration.cs",
        '"violation" => FailedTreatment(r, size, blockers),',
        '"violation" => r.Trial == 1 || FailedTreatment(r, size, blockers),',
    ),
    (
        "Exploration.cs",
        "foreach (var (rule, exposure) in ShownExposures(row))",
        'foreach (var (rule, exposure) in row.Events.Where(e => e.Kind == "inject").Select(e => (e.Rule, e.Exposure)))',
    ),
    (
        "Exploration.cs",
        "Examined++;",
        "if (!current.Current.Effect.Offered) Examined++;",
    ),
    (
        "Exploration.cs",
        "return Cut ?? (pending == 0",
        'return over && pending > 0 ? "budget" : Cut ?? (pending == 0',
    ),
    (
        "Exploration.cs",
        ': Candidates.Any(c => c.Verdict == "violation") ? "violation"',
        ': Complete && Candidates.Any(c => c.Verdict == "violation") ? "violation"',
    ),
    (
        "Exploration.cs",
        "work ??= resume.Work;",
        "if (resume.Budget == budget) work ??= resume.Work;",
    ),
    (
        "Exploration.cs",
        "candidates.Count(c => c.Exposed > 0)",
        "candidates.Sum(c => c.Exposed)",
    ),
    ("Exploration.cs", "if (used + added > limit)", "if (used > limit)"),
]

SEARCH_TYPESCRIPT = [
    (
        "exploration.ts",
        'control = outcomes.has("Failed")\n      ? "violation"',
        'control = outcomes.has("Failed")\n      ? "incomplete"',
    ),
    (
        "exploration.ts",
        "entry.ordinals.size === 1 ? (entry.ordinals.values().next().value as number) : 0,",
        "Math.max(...entry.ordinals),",
    ),
    (
        "exploration.ts",
        '(timed || final.name !== "delay")',
        '(!timed || final.name !== "delay")',
    ),
    (
        "exploration.ts",
        'site.capability === "write" && site.committed',
        'site.capability === "write" && (this.kind === "response_loss" || site.committed)',
    ),
    (
        "exploration.ts",
        "    f.until,\n    f.calls,\n",
        "    f.until,\n    f.calls === null ? null : 1,\n",
    ),
    ("exploration.ts", "faults.length < depth &&", "faults.length + 1 < depth &&"),
    (
        "exploration.ts",
        "if (prefix.length > 0 && e.lone(site, this.alone))",
        "if (prefix.length > 1 && e.lone(site, this.alone))",
    ),
    (
        "exploration.ts",
        "if (e.lasts) covered.add(",
        'if (e.lasts && e.kind === "fail") covered.add(',
    ),
    (
        "exploration.ts",
        "treated.filter((row) => missed(row, size)).length",
        'treated.filter((row) => missed(row, size) && row.outcome === "Failed").length',
    ),
    (
        "exploration.ts",
        'verdict === "violation" ? failed(row, size, blockers)',
        'verdict === "violation" ? row.trial === 1 || failed(row, size, blockers)',
    ),
    (
        "exploration.ts",
        "for (const [rule, exposure] of shownExposures(row))",
        'for (const [rule, exposure] of row.events.filter((e) => e.kind === "inject").map((e) => [e.rule, e.exposure as string] as const))',
    ),
    (
        "exploration.ts",
        "this.examined += 1;",
        "if (!step.value[2].offered) this.examined += 1;",
    ),
    (
        "exploration.ts",
        "return this.cut ?? (pending === 0",
        'return over && pending > 0 ? "budget" : this.cut ?? (pending === 0',
    ),
    (
        "exploration.ts",
        'if (verdicts.has("violation")) return "violation";',
        'if (this.complete && verdicts.has("violation")) return "violation";',
    ),
    (
        "exploration.ts",
        "(options.resume?.work ?? null)",
        "(options.resume?.budget === budget ? options.resume.work : null)",
    ),
    (
        "exploration.ts",
        "candidates.filter((c) => c.exposed > 0).length,",
        "candidates.reduce((n, c) => n + c.exposed, 0),",
    ),
    (
        "exploration.ts",
        "if (used + size > SEARCH_LIMIT.bytes) {\n          sized = true;",
        "if (used > SEARCH_LIMIT.bytes) {\n          sized = true;",
    ),
]


# ADR 0091: the first three are common-mode mistakes; the fourth replays
# completions in injection rather than call order, even on a correct record.
EFFECT_PYTHON = [
    ("engine.py", "self._held[-2].call > call:", "self._held[-2].call < call:"),
    (
        "engine.py",
        "if facts.committed:",
        "if facts.committed and not (copy is not None and copy.committed is None):",
    ),
    (
        "engine.py",
        "if self.faults[idx].ms is not None\n            ),\n            default=None,",
        "if self.faults[idx].ms is not None\n            ),\n"
        "            key=lambda pair: (pair[0], -pair[1]),\n            default=None,",
    ),
    ("reporting.py", "ordered = sorted(held.items())", "ordered = list(held.items())"),
]

EFFECT_DOTNET = [
    ("Trial.cs", "holding[^2].Call > attempt", "holding[^2].Call < attempt"),
    (
        "Trial.cs",
        "if (call.Committed && schedule.Lost(eligible) is int index)",
        "if (call.Committed && copy?.IsUnknown != true && schedule.Lost(eligible) is int index)",
    ),
    (
        "Trial.cs",
        "(begun + ms, i).CompareTo(best) < 0",
        "(begun + ms, -i).CompareTo((best.Time, -best.Rule)) < 0",
    ),
    (
        "Run.cs",
        "var holding = new SortedDictionary<int,",
        "var holding = new OrderedDictionary<int,",
    ),
]

EFFECT_TYPESCRIPT = [
    (
        "engine.ts",
        "(this.held.at(-2)?.call ?? 0) > call",
        "(this.held.at(-2)?.call ?? 0) < call",
    ),
    (
        "engine.ts",
        "if (facts.committed) {",
        "if (facts.committed && copy?.committed !== null) {",
    ),
    (
        "engine.ts",
        "at === next[0] && idx < next[1]",
        "at === next[0] && idx > next[1]",
    ),
    (
        "reader.ts",
        "const ordered = [...lateHeld].sort(([a], [b]) => a - b);",
        "const ordered = [...lateHeld];",
    ),
]


def _edits(number, changes):
    roots = ("python/perturb", "dotnet/Perturb", "typescript/src")
    return [
        (f"{root}/{file}", old, new)
        for root, (file, old, new) in zip(
            roots, (controls[number - 1] for controls in changes), strict=True
        )
    ]


def _search_edits(number):
    return _edits(number, (SEARCH_PYTHON, SEARCH_DOTNET, SEARCH_TYPESCRIPT))


def _effect_edits(number):
    return _edits(number, (EFFECT_PYTHON, EFFECT_DOTNET, EFFECT_TYPESCRIPT))


# One wrong rule in all three SDKs at once (#94): the numbered rule it breaks, the
# case of oracle.json or search-oracle.json that must catch it, and the edit of
# each engine. `--common-mode` applies every entry together. compare.py must stay
# green, so an entry is a mistake that no experiment and no forged record of its
# own shows.
COMMON_MODE = [
    ("R-LATE-6", "late-order/c1/v3", _effect_edits(1)),
    ("R-REDELIVER-4", "delivery-receipts/c3/v3", _effect_edits(2)),
    ("R-OUTAGE-8", "outage-points/c7/v3", _effect_edits(3)),
    ("R-SEARCH-10", "search/later-finding", _search_edits(10)),
    ("R-SEARCH-12", "search/registered-work", _search_edits(12)),
    ("R-SEARCH-15", "search/resume-inherit", _search_edits(15)),
    (
        "R-CUSTOM-6",
        "custom-unchanged/c1/v3",
        [
            (
                "python/perturb/engine.py",
                "except Unchanged:\n                            if self._plan.api_version != V3:\n",
                "except Unchanged:\n                            if self._plan.api_version == V3:\n",
            ),
            (
                "dotnet/Perturb/Trial.cs",
                "catch (UnchangedException) when (experiment.ApiVersion == Experiment.V3) { }",
                "catch (UnchangedException) when (experiment.ApiVersion != Experiment.V3) { }",
            ),
            (
                "typescript/src/engine.ts",
                "if (this.plan.apiVersion !== V3) {\n                  throw this.fail(new ValidationError(`Unchanged needs apiVersion ${V3}`));\n                }",
                "if (this.plan.apiVersion === V3) {\n                  throw this.fail(new ValidationError(`Unchanged needs apiVersion ${V3}`));\n                }",
            ),
        ],
    ),
    (
        "R-TIME-3",
        "time-gather/c1/v3",
        [
            (
                "python/perturb/engine.py",
                "member = min(awake, key=self._sleeping.__getitem__)",
                "member = min(awake, key=lambda m: (self._sleeping[m][0], -self._sleeping[m][1]))",
            ),
            (
                "dotnet/Perturb/Trial.cs",
                "at.CompareTo(sleeping[earliest]) < 0",
                "at.Time < sleeping[earliest].Time || (at.Time == sleeping[earliest].Time && at.Order > sleeping[earliest].Order)",
            ),
            (
                "typescript/src/engine.ts",
                "return wake < first || (wake === first && order < before) ? m : best;",
                "return wake < first || (wake === first && order > before) ? m : best;",
            ),
        ],
    ),
    # An arm admits a 65th fact.
    (
        "R-FACT-3",
        "fact-admission/c3/v3",
        [
            (
                "python/perturb/obligations.py",
                'declares no fact role {fact.role!r}")\n    if len(facts) >= LIMIT:',
                'declares no fact role {fact.role!r}")\n    if len(facts) > LIMIT:',
            ),
            (
                "dotnet/Perturb/Obligations.cs",
                "declares no fact role '{fact.Role}'.\");\n        if (facts.Count >= Limit)",
                "declares no fact role '{fact.Role}'.\");\n        if (facts.Count > Limit)",
            ),
            (
                "typescript/src/obligations.ts",
                "declares no fact role '${fact.role}'`);\n  }\n  if (facts.length >= LIMIT)",
                "declares no fact role '${fact.role}'`);\n  }\n  if (facts.length > LIMIT)",
            ),
        ],
    ),
    # A task that outlives its operation still names its call.
    (
        "R-FACT-9",
        "fact-tasks/c1/v3",
        [
            (
                "python/perturb/engine.py",
                "call=call if call in self._running else 0,",
                "call=call,",
            ),
            (
                "dotnet/Perturb/Trial.cs",
                "Call = runningCalls.Contains(call) ? call : 0 }",
                "Call = call }",
            ),
            (
                "typescript/src/engine.ts",
                "this.running.has(call) ? call : 0",
                "call",
            ),
        ],
    ),
    # A count over its max waits for the history to be complete.
    (
        "R-FACT-11",
        "fact-history/c2/v3",
        [
            (
                "python/perturb/obligations.py",
                "if c.max is not None and seen + 1 > c.max:",
                "if closed and c.max is not None and seen + 1 > c.max:",
            ),
            (
                "dotnet/Perturb/Obligations.cs",
                "if (check.Max is int most && seen + 1 > most)",
                "if (closed && check.Max is int most && seen + 1 > most)",
            ),
            (
                "typescript/src/obligations.ts",
                "if (c.max !== null && seen + 1 > c.max) {",
                "if (closed && c.max !== null && seen + 1 > c.max) {",
            ),
        ],
    ),
    # A revoke withdraws one permit, not every one.
    (
        "R-FACT-13",
        "fact-history/c4/v3",
        [
            (
                "python/perturb/obligations.py",
                "            available[key] = 0\n",
                "            available[key] = max(available.get(key, 0) - 1, 0)\n",
            ),
            (
                "dotnet/Perturb/Obligations.cs",
                "                available[key] = 0;\n",
                "                available[key] = Math.Max(available.GetValueOrDefault(key) - 1, 0);\n",
            ),
            (
                "typescript/src/obligations.ts",
                "      available.set(scope, 0);\n",
                "      available.set(scope, Math.max((available.get(scope) ?? 0) - 1, 0));\n",
            ),
        ],
    ),
    # A reconciled check ignores the unknown effects of its operation.
    (
        "R-FACT-16",
        "fact-ledger/c6/v3",
        [
            (
                "python/perturb/obligations.py",
                "    if unknown or not closed:",
                "    if not closed:",
            ),
            (
                "dotnet/Perturb/Obligations.cs",
                "if (unknown.Count != 0 || !closed)",
                "if (!closed)",
            ),
            (
                "typescript/src/obligations.ts",
                "if (unknown.size > 0 || !closed)",
                "if (!closed)",
            ),
        ],
    ),
    # A treatment whose changed metric stayed equal fails instead of missing evidence.
    (
        "R-REL-2",
        "relations/c2/v3",
        [
            (
                "python/perturb/engine.py",
                "return None if equal else True",
                "return not equal",
            ),
            (
                "dotnet/Perturb/Runner.cs",
                "return actual == reference ? null : true;",
                "return actual != reference;",
            ),
            (
                "typescript/src/engine.ts",
                "return equal ? null : true;",
                "return !equal;",
            ),
        ],
    ),
    # A goal misses a treatment that does not supply its metric.
    (
        "R-REL-4",
        "relations/c12/v3",
        [
            (
                "python/perturb/engine.py",
                "        # misses it (ADR 0053).\n        return True\n",
                "        # misses it (ADR 0053).\n        return True if c.metric in metrics else None\n",
            ),
            (
                "dotnet/Perturb/Runner.cs",
                'if (check.Arm == "control" && observation.Arm == "treatment") return true;',
                'if (check.Arm == "control" && observation.Arm == "treatment") return observation.Metrics.ContainsKey(check.Metric!) ? true : null;',
            ),
            (
                "typescript/src/engine.ts",
                'if (c.arm === "control" && treatment) return true;',
                'if (c.arm === "control" && treatment) return metrics.has(c.metric as string) ? true : null;',
            ),
        ],
    ),
    # A claim that no call committed passes beside an unknown effect.
    (
        "R-REL-6",
        "claims/c1/v3",
        [
            (
                "python/perturb/engine.py",
                "return None if unknown and not calls else not calls",
                "return not calls",
            ),
            (
                "dotnet/Perturb/Runner.cs",
                "return calls.Length == 0 && unknown.Length != 0 ? null : calls.Length == 0;",
                "return calls.Length == 0;",
            ),
            (
                "typescript/src/engine.ts",
                "return unknown.size > 0 && calls.size === 0 ? null : calls.size === 0;",
                "return calls.size === 0;",
            ),
        ],
    ),
    # A capped arm that latched a defect is exhausted instead of aborted.
    (
        "R-REL-10",
        "budget/c5/v3",
        [
            (
                "python/perturb/engine.py",
                'session._capped and session._failure is None and issues == ("aborted",)',
                'session._capped and issues == ("aborted",)',
            ),
            (
                "dotnet/Perturb/Runner.cs",
                'else if (trial.Capped && trial.Failure is null && result.Issues is ["aborted"]',
                'else if (trial.Capped && result.Issues is ["aborted"]',
            ),
            (
                "typescript/src/engine.ts",
                "} else if (latched === null && session.capped() && ",
                "} else if (session.capped() && ",
            ),
        ],
    ),
    # A confidence that the required treatments meet exactly needs one more.
    (
        "R-SAMPLE-3",
        "trials/c1/v3",
        [
            (
                "python/perturb/engine.py",
                "while survive * 10000 > (10000 - confidence) * scale:",
                "while survive * 10000 >= (10000 - confidence) * scale:",
            ),
            (
                "dotnet/Perturb/Statistics.cs",
                "while (survive * 10000 > (10000 - confidence) * scale)",
                "while (survive * 10000 >= (10000 - confidence) * scale)",
            ),
            (
                "typescript/src/engine.ts",
                "while (survive * 10000n > BigInt(10000 - confidence) * scale) {",
                "while (survive * 10000n >= BigInt(10000 - confidence) * scale) {",
            ),
        ],
    ),
    # A treatment that ended on an unhandled fault is evaluated although a rule
    # never applied.
    (
        "R-SAMPLE-5",
        "trials/c13/v3",
        [
            (
                "python/perturb/engine.py",
                "return len(applied) == len(run.design.faults)",
                "return True",
            ),
            (
                "dotnet/Perturb/Statistics.cs",
                '.Count() == run.Design.GetProperty("faults").GetArrayLength()',
                ".Count() >= 0",
            ),
            (
                "typescript/src/engine.ts",
                "return applied.size === run.design.faults.length;",
                "return applied.size >= 0;",
            ),
        ],
    ),
]


# The C# tests that check_dotnet runs for each mutant of the core.
ORACLE = "|".join(
    f"FullyQualifiedName~{name}"
    for name in (
        "RefundReconcilesAnActualLostAcknowledgement",
        "WrongPredicateFailsOnlySupportAndQueueDriftFailsOnlyPair",
        "SearchRunBudgetIgnoresWhitespaceButNotOuterBytes",
        "GlobalApprovalAndOnePostingCannotDistinguishWrongSubject",
        "ExperimentCreateTests",
        "AttemptTests",
        "LateTests",
        "RedeliverTests",
        "RedeliverConsoleTests",
        "ConcurrentTests",
        "PhaseTests",
        "PortTests",
        "BoundaryTests",
        "FactsTests",
        "SimLedgerTests",
        "SamplingTests",
        "OutageTests",
        "CampaignTests",
        "ProfileTests",
        "StatisticsTests",
        "ScriptTests",
        "SearchOracleTests",
        "A2AWireTests",
        "McpWireTests",
        "McpToolsTests",
        "Perturb.Tests.HarnessTests",
        "SearchComparisonTests",
        "RegisteredTests",
        "GoalsTests",
        "EscapeTests",
        "LatchedTests",
        "CancellationTests",
        "ClaimTests",
        "ArgumentTests",
        "PrivacyTests",
        "HostTests",
        "BudgetTests",
        "ReconciledTests",
        # The parallel and resumed searches (ADR 0074), by name: the whole
        # class takes about 10 s a mutant, and holds a test at a record's real
        # size that runs only with PERTURB_LARGE_TESTS=1.
        "ParallelCutsMatchSerialPruning",
        "ResumeReplaysANonemptyCutWithoutRerunningSavedCandidates",
        "AStopSeenOnceByARunningCandidateStopsTheSearch",
        "ResumeMeasuresTheCompactFormOfACheckpoint",
        "ExploreTests.SearchHalt",
        "ParallelTests",
        "UnchangedTests",
        "DistillTests",
        "EncodingTests",
        "SarifTests",
        "MigrationTests",
        "InvalidInputTests",
    )
)


def _unselected(trx, selection):
    """The terms of a dotnet test filter (``FullyQualifiedName~X|...``) that
    selected no test of a TRX file: a renamed class or method would otherwise
    leave its rules without the tests that catch their mutants."""
    methods = ET.parse(trx).findall(".//{*}UnitTest/{*}TestMethod")
    names = [f"{m.get('className')}.{m.get('name')}" for m in methods]
    terms = [t.removeprefix("FullyQualifiedName~") for t in selection.split("|")]
    return [t for t in terms if not any(t in name for name in names)]


def _failures(trx):
    """Name each test of a TRX file that did not pass, with its message's first line."""
    failed = []
    for result in ET.parse(trx).findall(".//{*}UnitTestResult"):
        if result.get("outcome") != "Passed":
            message = result.find(".//{*}ErrorInfo/{*}Message")
            text = message.text if message is not None and message.text else ""
            failed.append(
                (result.get("testName"), result.get("outcome"), text.strip()[:300])
            )
    return failed


def _jobs(text):
    jobs = int(text)
    if not 1 <= jobs <= 16:
        raise argparse.ArgumentTypeError("jobs is an integer from 1 to 16")
    return jobs


def _shard(text):
    index, _, count = text.partition("/")
    shard = int(index), int(count)
    if not 1 <= shard[0] <= shard[1] <= 64:
        raise argparse.ArgumentTypeError("a shard is K/N with 1 <= K <= N <= 64")
    return shard


JOBS = _jobs(os.environ.get("PERTURB_JOBS", "1"))
SHARD = (1, 1)
PRINTING = threading.Lock()
# Options of every Python mutation run. Workers share the checkout, so none
# writes pytest's cache there; conformance/loopback.py, copied into each
# scratch tree, keeps side-by-side workers from using up Windows' loopback
# ports; a test that hangs prints every thread's stack before the run times out.
PYTEST = ["-p", "no:cacheprovider", "-p", "loopback", "-o", "faulthandler_timeout=60"]


def say(*parts):
    """Print a whole line at once, since checks and their workers run side by side."""
    with PRINTING:
        print(*parts, flush=True)


Worker = Callable[[], AbstractContextManager[Callable[[Any], Any]]]


def _caught_by(names):
    """The log's words for the tests that caught a mutation."""
    if not names:
        return ""
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return f" (caught by {'; '.join(names[:3])}{more})"


def _mutate(name: str, cases: list[Any], worker: Worker) -> None:
    """Run this shard's cases on up to JOBS workers, each taking the next case.

    ``worker()`` builds a scratch tree, checks that its tests pass unchanged and
    yields a trial: a function that applies one case, requires the tests to
    catch it, restores the file and returns the text it replaced, or that text
    and the names of the tests that failed. The first failure stops every
    worker and fails the check; the names of a shard's caught mutations go to
    artifacts/mutations."""
    index, count = SHARD
    mine = cases[index - 1 :: count]
    pending = iter(mine)
    taking = threading.Lock()
    errors: list[BaseException] = []
    matched: list[dict[str, Any]] = []

    def work():
        try:
            with worker() as trial:
                while not errors:
                    with taking:
                        case = next(pending, None)
                    if case is None:
                        return
                    try:
                        old = trial(case)
                    except BaseException as error:
                        error.add_note(f"{name} mutation: {case!r:.600}")
                        if isinstance(error, subprocess.TimeoutExpired):
                            tail = (error.stderr or b"")[-6000:]
                            error.add_note(tail.decode("utf-8", "replace"))
                        raise
                    names: tuple[str, ...] = ()
                    if isinstance(old, tuple):
                        old, names = old
                        with taking:
                            matched.append(
                                {"file": case[0], "old": old, "caught_by": list(names)}
                            )
                    say(f"Rejected mutation:{_caught_by(names)}", old)
        except BaseException as error:  # reported below, from the calling thread
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(min(JOBS, len(mine)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    if matched:
        folder = ROOT / "artifacts/mutations"
        folder.mkdir(parents=True, exist_ok=True)
        slug = name.lower().replace("#", "sharp")
        (folder / f"{slug}-{index}of{count}.json").write_text(
            json.dumps(matched, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    say(
        f"{name}: rejected {len(mine)} of {len(cases)} mutations, shard {index}/{count}"
    )


def _caught(verify, caught):
    """Stopping at the first failure decides most mutations at once. A run that
    stops otherwise is repeated in full, so the verdict is always the full run's."""
    result = verify("-x")
    return result if caught(result) else verify()


def _pytest_outcome(result):
    """What a pytest run says of a mutant, and the tests that failed: caught
    (a test failed on an assertion), survived, no tests, compile error (the
    package no longer imports, so collection failed) or crash (tests failed,
    but on no assertion)."""
    failed = tuple(
        dict.fromkeys(
            line[len(b"FAILED ") :].split(b" - ", 1)[0].decode("utf-8", "replace")
            for line in result.stdout.splitlines()
            if line.startswith(b"FAILED ")
        )
    )
    if result.returncode == 0:
        return "survived", ()
    if result.returncode == 5:
        return "no tests", ()
    if result.returncode == 2 and b"error during collection" in result.stdout:
        return "compile error", ()
    if result.returncode == 1 and b"AssertionError" in result.stdout:
        return "caught", failed
    return "crash", failed


def _tap_outcome(result):
    """What a node --test run with the TAP reporter says of a mutant, and the
    tests that failed, innermost first: caught, survived, no tests or crash."""
    failed = tuple(
        dict.fromkeys(
            line.strip()[len(b"not ok ") :]
            .split(b" - ", 1)[-1]
            .decode("utf-8", "replace")
            for line in result.stdout.splitlines()
            if line.lstrip().startswith(b"not ok ")
        )
    )
    if result.returncode == 0:
        return "survived", ()
    if result.returncode == 1 and b"\nnot ok " in result.stdout:
        return "caught", failed
    if b"\n# tests 0" in result.stdout:
        return "no tests", ()
    return "crash", failed


# Distillation (#86): keep each arm's decisions and the treatment's exact
# fault sites. A provider error consumes a turn and counts as an invocation.
# Divergence must never pass, even when reading a forged record.
DISTILL_PYTHON = [
    (
        "model.py",
        'if "script" in obj:\n            if obj["apiVersion"] != V3:',
        'if "script" in obj:\n            if obj["apiVersion"] == V3:',
    ),
    (
        "model.py",
        " or self.tools != tuple(sorted(self.tools))",
        " or self.tools == tuple(sorted(self.tools))",
    ),
    (
        "model.py",
        "*(tool for turn in turns for tool in turn.tools),\n"
        "            ):\n                if operation not in operations:",
        "*(tool for turn in turns for tool in turn.tools),\n"
        "            ):\n                if operation in operations:",
    ),
    (
        "reporting.py",
        'or row.outcome not in ("Failed", "Inconclusive")',
        'or row.outcome in ("Failed", "Inconclusive")',
    ),
    (
        "reporting.py",
        'or any(i.startswith(("miss-", "unexposed-")) for i in row.issues)',
        'or not any(i.startswith(("miss-", "unexposed-")) for i in row.issues)',
    ),
    (
        "reporting.py",
        "invocation=invocations[call.seq],",
        "invocation=1,",
    ),
    (
        "reporting.py",
        "counts[key] = counts.get(key, 0) + 1\n            invocations[",
        "counts[key] = counts.get(key, 0) + "
        'int(event.seq == len(events) or events[event.seq].name != "provider_error")'
        "\n            invocations[",
    ),
    (
        "reporting.py",
        'turns.append(RecordedTurn((), error="provider"))',
        "turns.append(RecordedTurn(()))",
    ),
    (
        "reporting.py",
        "    if not 1 <= len(faults) <= 16:",
        "    if 1 <= len(faults) <= 16:",
    ),
    (
        "reporting.py",
        "unordered = any(tool.gather for tool in tools)",
        "unordered = False",
    ),
    (
        "reporting.py",
        "if not any(turn.error is None for turn in turns):",
        "if any(turn.error is None for turn in turns):",
    ),
    (
        "reporting.py",
        "trials=1,\n        faults=tuple(faults),",
        "trials=plan.trials,\n        faults=tuple(faults),",
    ),
    ("engine.py", "if request in ended:", "if False:"),
    (
        "engine.py",
        'e.name == "provider_error" for e in following',
        'e.name == "provider_error-" for e in following',
    ),
    (
        "engine.py",
        "recorded = script.treatment if treatment else script.control",
        "recorded = script.control",
    ),
    (
        "engine.py",
        "if len(turns) > len(recorded):\n        return True",
        "if len(turns) > len(recorded):\n        return False",
    ),
    (
        "engine.py",
        "if tools is None or index + 1 == len(turns):",
        "if tools is None:",
    ),
    (
        "engine.py",
        "elif not all(name in actual for name in expected.tools):",
        "elif not set(expected.tools) <= set(actual):",
    ),
    (
        "engine.py",
        "if plan.script is not None and _diverged(plan.script, events, treatment):",
        "if False:",
    ),
    (
        "engine.py",
        'issues.append("diverged")\n        verdicts.append(None)',
        'issues.append("diverged")\n        return "Inconclusive", tuple(issues)',
    ),
    (
        "reporting.py",
        "if tuple(declared) != expected or status != row.outcome:",
        "if status != row.outcome:",
    ),
    (
        "adapters/scripted.py",
        'turns = iter(script.control if arm == "control" else script.treatment)',
        'turns = iter((script.control if arm == "control" else script.treatment)[1:])',
    ),
    (
        "adapters/scripted.py",
        "ToolCall(name, arguments(name))",
        "ToolCall(name, {k: self.requests for k in arguments(name)})",
    ),
    # A synchronous client's recorded model reads no request body either (#90).
    (
        "adapters/scripted.py",
        "    def _read_body(self, request: Any) -> Mapping[str, Any]:\n        return {}\n",
        "",
    ),
    (
        "engine.py",
        "if not Counter(expected.tools) <= Counter(actual):",
        "if not set(expected.tools) <= set(actual):",
    ),
    (
        "reporting.py",
        'elif event.kind == "inject" and event.exposure in (None, "applied"):',
        'elif event.kind == "inject":',
    ),
    (
        "reporting.py",
        "ms=fault.ms,\n                    value=fault.value,",
        "ms=fault.ms and fault.ms + 1,\n                    value=fault.value,",
    ),
    (
        "reporting.py",
        "ms=fault.ms,\n                    value=fault.value,",
        'ms=fault.ms,\n                    value=fault.value and "other",',
    ),
    (
        "cli.py",
        'raise ValueError("Built-in scenarios cannot run a recorded script")\n'
        "            workload, ops = builtin(plan.target, args.variant)",
        "return 0\n            workload, ops = builtin(plan.target, args.variant)",
    ),
    (
        "cli.py",
        'raise ValueError("Built-in scenarios cannot run a recorded script")\n'
        "            if args.seed is not None:",
        "return 0\n            if args.seed is not None:",
    ),
    (
        "harness.py",
        'raise ValueError("The attached agent cannot run a recorded script")',
        "return None",
    ),
]


def _tap_failures(stdout: bytes) -> bytes:
    """Each test a TAP report did not pass, with the lines that say why, then
    its summary: a baseline that fails names its test, even one cancelled by
    the timeout among two thousand that passed."""
    lines = stdout.splitlines()
    failed = [
        line
        for n, start in enumerate(lines)
        if start.lstrip().startswith(b"not ok")
        for line in lines[n : n + 12]
    ]
    return b"\n".join([*failed, b"...", *lines[-10:]])


def check():
    # Parallel and resumed searches (ADR 0074). Keep the faults paired with
    # their results when committing in actual completion order.
    search_cases = [
        # Search halt and proposal work (ADR 0086): relax the range, give
        # incompatible proposals away, lose the drain's work cut, ignore a
        # new or a latched stop, trust the halt, forget the saved limit or
        # allow a resume below the verified proposal count.
        ("exploration.py", "MAX_WORK = 1_000_000", "MAX_WORK = 1_000_001"),
        (
            "exploration.py",
            "self.examined += 1",
            "self.examined += int(effect.fits(site))",
        ),
        (
            "exploration.py",
            "while self.next(poll=interrupted) is not None:",
            "while self.examined != self.work and self.next(poll=interrupted) is not None:",
        ),
        (
            "exploration.py",
            "return self._page_end if latched else stop is not None and stop()",
            "return self._page_end if latched else False",
        ),
        (
            "exploration.py",
            "return self._page_end if latched else stop is not None and stop()",
            "return False if latched else stop is not None and stop()",
        ),
        (
            "reporting.py",
            "halt = search.halt(control, baseline, pending, over, sized)",
            'halt = obj.get("halt")',
        ),
        ("exploration.py", "work = _resume.work", "work = None"),
        ("exploration.py", "work < resume.examined", "work < len(resume.candidates)"),
        (
            "exploration.py",
            "            faults, head = window[0]\n",
            "            await asyncio.wait(\n"
            "                [task for _, task in window], return_when=asyncio.FIRST_COMPLETED\n"
            "            )\n"
            "            first = next(n for n, (_, task) in enumerate(window) if task.done())\n"
            "            window.appendleft(window[first])\n"
            "            del window[first + 1]\n"
            "            faults, head = window[0]\n",
        ),
        (
            "exploration.py",
            'parallel = _bounded("parallel", parallel, MAX_PARALLEL)',
            'parallel = 65 if parallel == 65 else _bounded("parallel", parallel, MAX_PARALLEL)',
        ),
        ("exploration.py", "if resume.variant != variant:", "if False:"),
        ("exploration.py", "if search.discard(faults):", "if False:"),
        # A stop a running arm saw holds for the search (#85).
        ("exploration.py", "stop=halted,", "stop=stop,"),
        (
            "harness.py",
            "if any(r() is value for r in seen):",
            'if what != "env" and any(r() is value for r in seen):',
        ),
    ]
    # Readers refuse each case of conformance/invalid-inputs.json and write
    # nothing (#95). Its suite, test_invalid_inputs.py, is too slow to run
    # for every control, so only these run it, beside the others.
    reader_cases = [
        # A reader refuses an invalid input before it writes anything: the
        # matrix of conformance/invalid-inputs.json (#95).
        (
            "cli.py",
            '            claim(args.out, "pool")\n',
            '            claim(args.out, "pool")\n'
            "            args.out.mkdir(parents=True, exist_ok=True)\n",
        ),
        (
            "cli.py",
            '            claim(args.out, "comparison")\n',
            '            claim(args.out, "comparison")\n'
            "            args.out.mkdir(parents=True, exist_ok=True)\n",
        ),
        (
            "cli.py",
            '            if args.command != "replay":\n                claim(args.out, "report")\n',
            '            if args.command != "replay":\n                claim(args.out, "report")\n'
            "                args.out.mkdir(parents=True, exist_ok=True)\n",
        ),
        # The reader rules of the contract (V-*), each broken by a case of
        # conformance/invalid-inputs.json that no other check refuses (#95).
        (
            "reporting.py",
            "    document = decode(data.decode())\n    _refuse_preview(document)\n    if",
            '    document = decode(data.decode("utf-8-sig"))\n'
            "    _refuse_preview(document)\n    if",
        ),
        ("model.py", "    if len(obj) != len(pairs):\n", "    if False:\n"),
        (
            "model.py",
            "        not isinstance(value, int)\n        or isinstance(value, bool)\n",
            "        not isinstance(value, (int, float))\n"
            "        or isinstance(value, bool)\n",
        ),
        (
            "model.py",
            "        or not low <= value <= high\n",
            "        or not low <= value\n",
        ),
        (
            "model.py",
            "        not isinstance(obj, dict)\n        or not set(required.split())",
            "        not set(required.split())",
        ),
        (
            "model.py",
            "        or (obj.keys() - set(required.split()) - set(optional.split()))\n",
            "",
        ),
        (
            "reporting.py",
            "    if not isinstance(raw, dict) or len(raw) > 40:\n",
            "    if not isinstance(raw, dict):\n",
        ),
        (
            "model.py",
            'r"[A-Za-z][A-Za-z0-9_.-]{0,63}", value',
            'r"[A-Za-z][A-Za-z0-9_. -]{0,63}", value',
        ),
        (
            "reporting.py",
            "{label(k): text(v, 128) for k, v in raw.items()}",
            "{label(k): text(v, 129) for k, v in raw.items()}",
        ),
        (
            "reporting.py",
            '        obj["name"],\n        obj["target"],\n        "redacted",',
            '        plan.name,\n        obj["target"],\n        "redacted",',
        ),
        ("reporting.py", '            or row["arm"] != arm\n', ""),
        (
            "reporting.py",
            "        rows[-1].trial != plan.trials\n",
            "        False\n",
        ),
        (
            "reporting.py",
            '                or integer(event["seq"], 1, 2048) != seq\n',
            "",
        ),
        (
            "reporting.py",
            '    if "verdict" in obj and obj["verdict"] != record.verdict:\n',
            "    if False:\n",
        ),
        (
            "reporting.py",
            "        if before.design != after.design:\n",
            "        if False:\n",
        ),
        # The freeze of perturb.dev/v3 (ADR 0092): a record and a search of its
        # preview are refused by the one line that names the last version that
        # read them, before anything else is read, and replay and verify-search
        # read perturb.dev/v2.
        (
            "reporting.py",
            "    _refuse_preview(document)\n    if len(data) > V1_RECORD_LIMIT",
            "    if len(data) > V1_RECORD_LIMIT",
        ),
        (
            "reporting.py",
            "    _refuse_preview(document)\n    return _read_exploration(document)",
            "    return _read_exploration(document)",
        ),
        ("cli.py", 'elif _is_semantic(args.path, "run.json"):', "elif False:"),
        ("cli.py", 'if _is_semantic(args.path, "explore.json"):', "if False:"),
    ]
    cases = [
        # Each arm of a synchronous scenario or send has a daemon thread of its own
        # (#90): not the loop's thread, and not one of the shared executor's.
        (
            "adapters/sync.py",
            '    threading.Thread(target=job.run, name="perturb-sync", daemon=True).start()\n',
            "    job.run()\n",
        ),
        (
            "adapters/sync.py",
            '    threading.Thread(target=job.run, name="perturb-sync", daemon=True).start()\n',
            "    asyncio.get_running_loop().run_in_executor(None, job.run)\n",
        ),
        (
            "adapters/sync.py",
            'name="perturb-sync", daemon=True',
            'name="perturb-sync", daemon=False',
        ),
        # A function whose work never ran is refused, and so is a send that did not
        # opt in to the worker: neither is the agent's own failure.
        (
            "adapters/sync.py",
            "        if _unfinished(result):\n            raise TypeError(",
            "        if False:\n            raise TypeError(",
        ),
        (
            "adapters/sync.py",
            "        if _unfinished(result):\n            raise HarnessError(",
            "        if False:\n            raise HarnessError(",
        ),
        ("adapters/sync.py", "            inspect.isgeneratorfunction,\n", ""),
        ("adapters/sync.py", "            inspect.isasyncgenfunction,\n", ""),
        (
            "harness.py",
            "                    if not inspect.isawaitable(answer):\n",
            "                    if False:\n",
        ),
        (
            "harness.py",
            "                    if _unfinished(await answer):\n",
            "                    if await answer and False:\n",
        ),
        # The bridge of the def tools (#90): the worker finds the arm's loop, a call
        # on the loop's thread and a nested or lazy one latch a defect, the body
        # runs in the calling thread and context until the call has ended, and
        # the arm's cancellation ends the operation.
        ("engine.py", "_ARM.set(_running_arm())", "_ARM.set(None)"),
        (
            "adapters/_wire.py",
            "self._arm = _ARM.get() or _running_arm()",
            "self._arm = _running_arm() or _ARM.get()",
        ),
        # A synchronous client's request goes through the bridge and its faults, a
        # body read elsewhere reports on the loop, and a cancelled one is abandoned.
        (
            "adapters/transport.py",
            "            return self._bridge.run(exchange)\n",
            "            return cast(Resp, self._inner.handle_request(request))\n",
        ),
        (
            "adapters/transport.py",
            "                bridge.report(lambda: report(False))\n",
            "                report(False)\n",
        ),
        (
            "adapters/transport.py",
            "        except BaseException:\n            io.abandon()\n            raise\n",
            "        except BaseException:\n            raise\n",
        ),
        (
            "adapters/_wire.py",
            "raise self._port.defect(\n                RuntimeError(\n"
            '                    "A synchronous call on',
            "raise (\n                RuntimeError(\n"
            '                    "A synchronous call on',
        ),
        (
            "adapters/_wire.py",
            "self._context.run(_outcome, self._body)",
            "_outcome(self._body)",
        ),
        (
            "adapters/_wire.py",
            "                variable.set(value)",
            "                pass",
        ),
        ("adapters/_wire.py", "        if self._waiting:", "        if True:"),
        ("adapters/_wire.py", "        if self._waiting:", "        if False:"),
        (
            "adapters/_wire.py",
            "            if self._cancelled():\n                task.cancel()",
            "            if False:\n                task.cancel()",
        ),
        (
            "adapters/tools.py",
            "        @functools.wraps(tool)\n        def wait(",
            "        def wait(",
        ),
        (
            "adapters/tools.py",
            "raise port.defect(\n                        TypeError(",
            "raise (\n                        TypeError(",
        ),
        (
            "adapters/tools.py",
            "        or inspect.isgeneratorfunction(tool)\n",
            "",
        ),
        # The wrapper returns once it has submitted the call, without waiting.
        (
            "adapters/_wire.py",
            "        future.add_done_callback(lambda _: caller.jobs.put(None))\n",
            "        return cast(T, None)\n",
        ),
        # A call on the loop's own thread goes undetected and blocks the loop.
        (
            "adapters/_wire.py",
            "        if here is not None and here.loop is arm.loop:\n            raise",
            "        if False:\n            raise",
        ),
        # A loop blocked by its own worker is a defect at the deadline (#90), and
        # a busy loop, a long call or an ended arm is not.
        (
            "adapters/_wire.py",
            "        if self._beat.is_set():\n            self._ask()",
            "        if False:\n            self._ask()",
        ),
        (
            "adapters/_wire.py",
            "            and now >= self._deadline\n",
            "            and True\n",
        ),
        (
            "adapters/_wire.py",
            "            and now - self._asked >= _GRACE\n",
            "            and False\n",
        ),
        (
            "adapters/_wire.py",
            "        if not _stall(self._port, defect):\n",
            "        if False:\n",
        ),
        (
            "adapters/_wire.py",
            "                        caller.abandoned = True\n",
            "                        pass\n",
        ),
        (
            "adapters/_wire.py",
            "            if answer.set_running_or_notify_cancel():\n",
            "            if True:\n",
        ),
        (
            "engine.py",
            "        if session._closed:\n            return False\n        session._stalled = True\n",
            "        session._stalled = True\n",
        ),
        (
            "engine.py",
            "                    if stalled:\n",
            "                    if False:\n",
        ),
        # Threads of one arm record under its ledger, which no host code holds, and
        # a report that the arm's end overtakes is a defect.
        (
            "engine.py",
            "self._ledger = threading.RLock()",
            'self._ledger = __import__("contextlib").nullcontext()',
        ),
        (
            "engine.py",
            "            # The arm can end while the stop callback runs.\n            self._check_active()\n",
            "",
        ),
        ("engine.py", "loop.call_soon_threadsafe(child.cancel)", "child.cancel()"),
        (
            "evidence.py",
            "            fact._validate(self._validate)\n            with session._ledger:\n                session._check_active()\n",
            "            with session._ledger:\n                session._check_active()\n                fact._validate(self._validate)\n",
        ),
        # An unwrapped send stays on the event loop.
        (
            "harness.py",
            "                    answer = self._send(agent, prompt)\n",
            "                    import asyncio\n\n"
            "                    answer = await asyncio.to_thread(self._send, agent, prompt)\n",
        ),
        # The probe and fixture of a def tool run where its body does, and what
        # they return is awaited on the loop.
        (
            "adapters/tools.py",
            "observed = probe if caller is None else lambda: _hosted(caller, probe)",
            "observed = probe",
        ),
        (
            "adapters/tools.py",
            "                    if caller is None:\n"
            "                        return fixture(label, arguments)\n",
            "                    if True:\n"
            "                        return fixture(label, arguments)\n",
        ),
        (
            "adapters/tools.py",
            "    return await value if inspect.isawaitable(value) else value\n",
            "    return value\n",
        ),
        (
            "adapters/tools.py",
            "    value = await caller.run(body)\n",
            "    value = body()\n",
        ),
        (
            "adapters/tools.py",
            "await _settled(observed, before)",
            "await _settled(probe, before)",
        ),
        (
            "adapters/tools.py",
            "await _changed(port, observed, before)",
            "await _changed(port, probe, before)",
        ),
        (
            "adapters/tools.py",
            "await _observe(port, observed)",
            "await _observe(port, probe)",
        ),
        (
            "engine.py",
            "return cast(T, await value.answer)",
            "return cast(T, value.answer)",
        ),
        # A moved finding needs one control alignment, identity precedence, no
        # newly broken checks, and an unclaimed later finding (#87).
        (
            "reporting.py",
            "return alignment.supports(sorted(anchors))",
            "return bool(anchors)",
        ),
        (
            "reporting.py",
            "if source_n in exact_sources or known.get(key) is not source:",
            "if known.get(key) is not source:",
        ),
        (
            "reporting.py",
            "or not _broken(candidate) <= _broken(source)",
            "or not _broken(candidate) <= _broken(candidate)",
        ),
        (
            "reporting.py",
            "later_n in claimed_later",
            "later_n in ()",
        ),
        # A moved fault keeps all but its invocation, and a later finding the
        # earlier search also had is never a move target (#87).
        ("reporting.py", "fault.kind,\n        fault.agent", "fault.agent"),
        ("reporting.py", "fault.ms or 0,", ""),
        ("reporting.py", 'fault.value or "",', ""),
        ("reporting.py", "fault.calls or 0,", ""),
        ("reporting.py", "or later_key in exact_finding_keys", "or False"),
        (
            "semantic_search.py",
            'json.dumps(r, separators=(",", ":")).encode()',
            "json.dumps(r).encode()",
        ),
        (
            "engine.py",
            'elif result.committed:\n                    self._emit("commit", name, agent, call=call)',
            'elif not result.committed:\n                    self._emit("commit", name, agent, call=call)',
        ),
        ("engine.py", "metrics[c.metric] <= c.limit", "metrics[c.metric] < c.limit"),
        (
            "scenarios.py",
            'return "eligible" if 0 < amount <= 5000 and age <= 30 else "review"\n\n    async def issue() -> bool:\n        nonlocal attempts\n        attempts += 1\n        key = order if fixed else',
            'return "eligible" if 0 < amount <= 5000 and age <= 30 else "review"\n\n    async def issue() -> bool:\n        nonlocal attempts\n        attempts += 1\n        key = order if True else',
        ),
        (
            "semantic_policy.py",
            "f.subject, f.role, f.value, f.unit",
            "f.subject, rule.predicate, f.value, f.unit",
        ),
        (
            "semantic_authority.py",
            "if _scope(item) != scope:",
            "if _scope(item)[3:] != scope[3:]:",
        ),
        (
            "reporting.py",
            "or (event.call not in eligible and not redelivery)",
            "or False",
        ),
        (
            "engine.py",
            "and (not self.at_commit or self.hits[idx] < f.limit)",
            "and True",
        ),
        ("engine.py", "if value in calls:", "if True:"),
        ("engine.py", "if value in unknown:", "if False:"),
        (
            "reporting.py",
            'losses[event.call]) if event.kind == "commit" else None',
            "losses[event.call]) if True else None",
        ),
        # A fault that changed nothing must not pass, and only the runtime and
        # the adapter decide whether it did.
        ("engine.py", "elif n not in applied:", "elif False:"),
        (
            "engine.py",
            'self._exposed(index, "applied" if applied else "ineffective")',
            'self._exposed(index, "applied")',
        ),
        (
            "engine.py",
            'e.kind not in ("note", "outage", "release")\n                for e in self._events[start:]',
            "True\n                for e in [None]",
        ),
        ("reporting.py", 'and event.exposure != "applied"', "and False"),
        (
            "reporting.py",
            "    ended = row.issues in (\n",
            "    ended = True or row.issues in (\n",
        ),
        # Two effects never act in one later phase of one call; built-in kinds
        # end the call, and invocations are comparable only when counted alike.
        ("model.py", "self._phases(declared)", "None"),
        (
            "model.py",
            'if shared == "admit" or (a.kind in BUILT_INS and a.kind != "redeliver"):',
            'if shared == "admit":',
        ),
        ("model.py", "and a.after == b.after", ""),
        # An adapter outside the core reaches exploration only through its port.
        (
            "engine.py",
            'name, agent, action, "call", offers=self._offers(offers)',
            'name, agent, action, "call", offers=frozenset()',
        ),
        # A kind no handler is registered for is not offered at the call.
        (
            "engine.py",
            "frozenset(k for k in offers if k in self._interventions),",
            "frozenset(offers),",
        ),
        # explore.json credits each exposure to the rule that had it.
        (
            "exploration.py",
            "counts[rule - 1][exposure] += 1",
            "counts[0][exposure] += 1",
        ),
        # A v3 search places the definition's outage from each call into
        # its domain and a fail or timeout with a limit above 1 as a failure
        # that lasts from each call of its operation, only from a call every
        # arm made at the same ordinal; that failure contains the fail at its
        # call. A treatment counts once per rule in the exposures, which a
        # reader checks per treatment, and a reader replays the listed
        # ordinals (#76).
        (
            "exploration.py",
            '        if f.kind == "outage":\n            members = next(',
            '        if f.kind == "outage-":\n            members = next(',
        ),
        (
            "exploration.py",
            'elif f.kind in ("fail", "timeout") and f.limit > 1 and f.invocation is None:',
            'elif f.kind in ("fail", "timeout") and f.limit > 256 and f.invocation is None:',
        ),
        (
            "exploration.py",
            "    if plan.api_version != V3:\n        return effects\n",
            "",
        ),
        (
            "exploration.py",
            "            if effect.lasts:\n",
            "            if effect.lasts and effect.limit < 0:\n",
        ),
        (
            "exploration.py",
            "            for rule, exposure in _shown_exposures(row).items():\n",
            "            for rule, exposure in ((e.rule, e.exposure) for e in row.events"
            ' if e.kind == "inject" and e.exposure is not None):\n',
        ),
        (
            "exploration.py",
            "min(ordinals[key]) if len(ordinals[key]) == 1 else 0,",
            "min(ordinals[key]),",
        ),
        (
            "exploration.py",
            "            return site.ordinal > 0\n",
            "            return site.ordinal > 1\n",
        ),
        (
            "exploration.py",
            "            return not self.members.isdisjoint(alone)\n",
            "            return site.operation in alone\n",
        ),
        (
            "exploration.py",
            "d.name == fault.domain and not set(d.operations).isdisjoint(alone)",
            "d.name == fault.domain and set(d.operations).isdisjoint(alone)",
        ),
        (
            "reporting.py",
            "int(shown_exposures.get(n) == kind)",
            'sum(e.kind == "inject" and e.rule == n and e.exposure == kind for e in row.events)',
        ),
        (
            "reporting.py",
            "                        frozenset(c.offers),\n                        c.ordinal,\n",
            "                        frozenset(c.offers),\n                        0,\n",
        ),
        # A search reports the eligible sets it left unrun, and a reader checks
        # every frontier's calls against evidence, the control's included.
        (
            "exploration.py",
            "len(candidates) + search.superset + budget + stopped",
            "len(candidates) + search.superset + stopped",
        ),
        (
            "exploration.py",
            "return len(self._reserved)",
            "return max(0, len(self._reserved) - 1)",
        ),
        ("reporting.py", "if not extends(n):", "if n == 0 or not extends(n):"),
        # A record states what its host registered, and a reader holds every
        # row and listed call to it and fits its design through the runtime's
        # own validation (ADR 0052).
        (
            "reporting.py",
            "if registered.operations.get(operation) != capability:",
            "if False:",
        ),
        (
            "reporting.py",
            '(e.kind == "call" and e.name not in registered.operations)',
            "False",
        ),
        (
            "reporting.py",
            'and registered.operations.get(e.name) != "write"',
            "and e.name not in registered.operations",
        ),
        (
            "reporting.py",
            "if list(operations) != sorted(operations) or list(kinds) != sorted(kinds):",
            "if False:",
        ),
        (
            "reporting.py",
            "if fit and registered is not None:\n        _fits(plan, registered)",
            "if False:\n        _fits(plan, registered)",
        ),
        (
            "reporting.py",
            "if run.registered != runs[0].registered:",
            "if False:",
        ),
        (
            "reporting.py",
            "return {k: v for k, v in sorted(a.items()) if b.get(k) != v}",
            "return {k: v for k, v in sorted(a.items()) if k not in b}",
        ),
        (
            "reporting.py",
            'if not k.startswith("perturb.")\n            and before.manifest',
            "if before.manifest",
        ),
        (
            "model.py",
            "len(operations) > MAX_OPERATIONS or",
            "len(operations) > MAX_OPERATIONS + 1 or",
        ),
        ("exploration.py", "if manifest and plan.api_version != V3:", "if False:"),
        # A goal judges only controls; it takes no other value and needs
        # v3 (ADR 0053, #72).
        (
            "engine.py",
            'if c.arm == "control" and treatment:',
            'if c.arm == "control" and not treatment:',
        ),
        (
            "model.py",
            'if "arm" in d and d["arm"] != "control":',
            'if "arm" in d and d["arm"] is None:',
        ),
        (
            "model.py",
            'if obj["apiVersion"] != V3 and any(c.arm is not None for c in checks):',
            'if obj["apiVersion"] != V3 and any(c.arm is not None for c in ()):',
        ),
        # A fault on an operation tried alone is never combined or extended,
        # and a reader replays the stated operations, which must be registered
        # ones, each once, in ordinal order (ADR 0054, #72).
        (
            "exploration.py",
            "and not any(_lone(f, plan, lone) for f in faults)",
            "and not any(_lone(f, plan, lone) and f.chance < 0 for f in faults)",
        ),
        (
            "exploration.py",
            "if prefix and effect.lone(site, self._alone):",
            "if prefix and effect.lone(site, self._alone) and site.invocation < 0:",
        ),
        (
            "reporting.py",
            "and not any(_lone(f, plan, alone) for f in candidates[n - 1].faults)",
            "and not any(_lone(f, plan, alone) and f.chance < 0 for f in candidates[n - 1].faults)",
        ),
        (
            "reporting.py",
            "ordered = list(alone) == sorted(set(alone))",
            "ordered = True",
        ),
        (
            "reporting.py",
            "if not ordered or not set(alone) <= set(registered.operations):",
            "if not ordered:",
        ),
        (
            "exploration.py",
            "if lone and plan.api_version != V3:",
            "if lone and plan.api_version is None:",
        ),
        ("exploration.py", "if lone - set(operations):", "if False:"),
        ("exploration.py", "_DIGITS = 14 * 9", "_DIGITS = 13 * 9"),
        # SARIF beside junit.xml (ADR 0082): a failed arm is an error, the
        # assurance a warning only where it is a gate, an unresolved finding a
        # warning, a fixed one no result; every result names its rule's index
        # and the path as given, and a log not asked for is removed.
        (
            "reporting.py",
            '("violation", "error")\n            if row.outcome == "Failed"',
            '("violation", "warning")\n            if row.outcome == "Failed"',
        ),
        (
            "reporting.py",
            '"warning" if gate else "note",',
            '"note" if gate else "warning",',
        ),
        ("reporting.py", 'if s not in ("", ".")]', 'if s != ""]'),
        (
            "reporting.py",
            '    "report.sarif",\n    "explore.sarif",\n',
            '    "explore.sarif",\n',
        ),
        (
            "reporting.py",
            'if kind != "fixed"',
            'if kind not in ("fixed", "unresolved")',
        ),
        ("reporting.py", '"ruleIndex": _SARIF_INDEX[rule],', '"ruleIndex": 0,'),
        (
            "reporting.py",
            '                "finding",\n                "error",',
            '                "finding",\n                "warning",',
        ),
        (
            "cli.py",
            "report(result, args.out, before, sarif=args.path if args.sarif else None)",
            "report(result, args.out, before)",
        ),
        # perturb migrate (ADR 0083) names every change that can alter a
        # verdict, writes the expanded definition with scripted sampling,
        # refuses a record, leaves a current file alone and fails --check on
        # an outdated one.
        (
            "migration.py",
            'changes = [] if "sampling" in value else [SAMPLING]',
            "changes = []",
        ),
        (
            "migration.py",
            "        changes += _earlier(plan)\n",
            "        changes += _earlier(plan) if version == VERSION else []\n",
        ),
        # A preview definition keeps the sampling it states and every field,
        # its recorded script included (ADR 0092).
        (
            "migration.py",
            '{"sampling": "scripted", **value, "apiVersion": TARGET}',
            '{**value, "sampling": "scripted", "apiVersion": TARGET}',
        ),
        (
            "migration.py",
            "version not in (LEGACY, VERSION, PREVIEW, V3)",
            "version not in (LEGACY, VERSION, V3)",
        ),
        ("migration.py", 'if f.kind == "response_loss"', 'if f.kind == "fail"'),
        (
            "migration.py",
            'if f.kind not in ("fail", "timeout", "delay")',
            'if f.kind not in ("fail", "timeout", "delay", "replace")',
        ),
        ("migration.py", "and not _apart(a, b, plan.max_calls)", ""),
        (
            "migration.py",
            'and (b.kind not in BUILT_INS or b.kind == "replace")',
            "and b.kind not in BUILT_INS",
        ),
        ("migration.py", "    changes.append(CRASHES)\n", ""),
        ("migration.py", 'if "design" in value:', "if False:"),
        (
            "migration.py",
            "return self.source == TARGET and not self.changes",
            "return self.source == TARGET",
        ),
        ("migration.py", '        "sampling": "scripted",\n    }', "    }"),
        ("migration.py", "(SAMPLING, *_earlier(design))", "tuple(_earlier(design))"),
        (
            "migration.py",
            "<= 65536:\n            return indented",
            "<= 0:\n            return indented",
        ),
        ("cli.py", "elif out is None and found.current:", "elif False:"),
        ("cli.py", "return int(check and outdated)", "return 0"),
        # The freeze of perturb.dev/v3 (ADR 0092): a definition of its preview
        # is refused by the line that names perturb migrate, and a v3
        # definition states its sampling.
        (
            "model.py",
            "        if version == PREVIEW:\n            raise ValueError(PREVIEW_DEFINITION)\n",
            "",
        ),
        (
            "model.py",
            '    if "sampling" not in obj:\n        raise ValueError(UNSAMPLED)\n',
            '    if "sampling" not in obj:\n        return None, None, None\n',
        ),
        # An exploration's junit.xml fails each finding and the failing        # control, and states why a search cannot vouch for what it did not
        # find; changes.html embeds the comparison, and a reused folder keeps
        # no stale page or stage report (#72).
        (
            "reporting.py",
            'outputs["junit.xml"] = _exploration_junit(exploration)',
            'outputs["junit.txt"] = _exploration_junit(exploration)',
        ),
        (
            "reporting.py",
            '("failure", f"finding-{n}.json", " ".join(c.issues))',
            '("skipped", f"finding-{n}.json", " ".join(c.issues))',
        ),
        (
            "reporting.py",
            'return [f"the control is {e.control}: the control must pass to explore"]',
            "return []",
        ),
        (
            "reporting.py",
            'reasons.append("the search ran no candidate")',
            "pass",
        ),
        (
            "reporting.py",
            'reasons.append("every candidate changed nothing")',
            "pass",
        ),
        (
            "reporting.py",
            "sized = e.boundary is not None and e.boundary.size > 0",
            "sized = False",
        ),
        (
            "reporting.py",
            'stalled = sum(c.verdict == "incomplete" for c in e.candidates)',
            "stalled = 0",
        ),
        (
            "reporting.py",
            '"changes.html": template.replace(',
            '"changes.htm": template.replace(',
        ),
        (
            "reporting.py",
            '    "changes.xml",\n    "changes.html",\n',
            '    "changes.xml",\n',
        ),
        # A record states which calls were in a gather, and a reader rebuilds
        # every frontier from all of its arms: the definition's controls and an
        # extended candidate's later trials, with their gathers and commits.
        ("engine.py", "gather=facts.concurrent", "gather=False"),
        ("reporting.py", 'if event.get("gather", True) is not True:', "if False:"),
        ("reporting.py", "rows = controls", "rows = controls[:1]"),
        (
            "reporting.py",
            "arms = (*candidates[n - 1].evidence, *later.get(n, ()))",
            "arms = candidates[n - 1].evidence",
        ),
        ("reporting.py", "_Facts(e.gather, ", "_Facts(False, "),
        # Not "A candidate's exposures must be the ones its arms show": only a
        # candidate that passed every trial is extended, so since #62 it was
        # exposed in every trial and every fault applied in each; the replay
        # refuses an arm that shows otherwise. The mutant is equivalent.
        # Fact checks (ADR 0026): an excess fails while the history is open and
        # names the first fact of its group; only a complete seal closes; a
        # revoke withdraws every permit; a use no permit covers is open until
        # the seal; scope matches permits to uses.
        (
            "obligations.py",
            "if c.max is not None and seen + 1 > c.max:",
            "if closed and c.max is not None and seen + 1 > c.max:",
        ),
        ("obligations.py", "first if first < index else 0", "first"),
        ("obligations.py", "return f.complete, index", "return True, index"),
        (
            "obligations.py",
            "available[key] = 0",
            "available[key] = available.get(key, 0)",
        ),
        (
            "obligations.py",
            'return Decision(None, "open", index)',
            'return Decision(False, "unauthorized", index)',
        ),
        ("obligations.py", "key = _key(f, c.scope)", "key = _key(f, None)"),
        # The runtime and both readers admit facts alike, anchor each after the
        # events before it, keep none in a row without a decision, and
        # recompute every decision.
        ("obligations.py", "seal in sealed and fact.role in roles", "False"),
        (
            "obligations.py",
            "bounds[0] <= value <= bounds[1] if bounds else value == 0",
            "True",
        ),
        ("engine.py", "                anchor=len(self._events),\n", ""),
        ("engine.py", "reported if decisive else ()", "reported"),
        ("reporting.py", "if terminal and facts:", "if False:"),
        ("reporting.py", "if decisions != expected:", "if False:"),
        # Sampling and tolerance (ADR 0027): each rule of the assurance, the
        # interval and comparison it selects, and every refusal it adds.
        ("engine.py", 'reason = "no_tolerance"', 'reason = "too_few"'),
        ("engine.py", "elif repeated:", "elif repeated and evaluated >= required:"),
        (
            "engine.py",
            "elif distinct is not None and distinct <= 1:",
            "elif distinct is None or distinct <= 1:",
        ),
        (
            "reporting.py",
            'return sampling == "independent" and n > 0',
            'return sampling == "independent" and distinct > 1',
        ),
        (
            "reporting.py",
            'if attrition and result["verdict"] == "improved":',
            "if False:",
        ),
        (
            "reporting.py",
            "!= json.dumps(assurance, sort_keys=True)",
            '!= json.dumps(obj["assurance"], sort_keys=True)',
        ),
        ("reporting.py", "raise ValueError(_SAMPLED)", "pass"),
        ("exploration.py", "raise ValueError(_SAMPLED)", "pass"),
        (
            "reporting.py",
            "if plan.sampling is not None and bound is not None:",
            "if False:",
        ),
        (
            "reporting.py",
            "residues = {run.design.seed % 10000 for run in runs}",
            "residues = {run.design.seed for run in runs}",
        ),
        ("model.py", 'obj.get("confidence", 9500)', 'obj.get("confidence", 9000)'),
        ("scenarios.py", '"big") % 10 == 0', '"big") % 10 == 1'),
        ("reporting.py", '"error" if gate else "skipped"', '"skipped"'),
        # The numbered rules of relations, claims and assurances that no control
        # above breaks (#94): an unequal agrees fails, an equal changed misses a
        # treatment and an absent operand misses both; a claim of no call beside an
        # unknown effect is open and one of a call that committed nothing fails.
        # Independent trials keep their own draws, only their runs have an
        # assurance, and it counts, judges and replaces the arms' verdict.
        (
            "engine.py",
            '        return equal\n    if c.kind == "calls":',
            '        return equal or None\n    if c.kind == "calls":',
        ),
        ("engine.py", "return None if equal else True", "return not equal"),
        (
            "engine.py",
            "c.reference not in metrics:\n            return None\n",
            "c.reference not in metrics:\n            return False\n",
        ),
        (
            "engine.py",
            "return None if unknown and not calls else not calls",
            "return not calls",
        ),
        (
            "engine.py",
            "        if value:\n            return False\n",
            "        if value:\n            return None\n",
        ),
        (
            "engine.py",
            "        self._seed = plan.seed\n        self._trial = trial\n",
            "        self._seed = plan.seed\n"
            '        self._trial = 1 if plan.sampling == "independent" else trial\n',
        ),
        (
            "engine.py",
            'if plan.sampling != "independent":',
            "if plan.sampling is None:",
        ),
        (
            "engine.py",
            "while survive * 10000 > (10000 - confidence) * scale:",
            "while survive * 10000 >= (10000 - confidence) * scale:",
        ),
        (
            "engine.py",
            'row.outcome in ("Passed", "Failed") and all(',
            'row.outcome in ("Passed", "Failed") or all(',
        ),
        (
            "engine.py",
            'sum(row.outcome == "Failed" for row in rows),',
            'sum(row.outcome == "Failed" for row in self.results),',
        ),
        (
            "engine.py",
            'if verdict == "violation" or failed > 0:',
            "if failed > 0:",
        ),
        ("engine.py", 'reason = "attrition"', 'reason = "too_few"'),
        (
            "engine.py",
            'return _arms(self) if assurance is None else assurance["verdict"]',
            "return _arms(self)",
        ),
        # Semantic profiles (ADR 0028): the attested checks, the evidence they
        # keep, the pairing with the trial's control, the injection that must
        # deliver the case, and every refusal a profile adds.
        (
            "engine.py",
            'if c.kind in KINDS or c.kind == "attested":',
            "if c.kind in KINDS:",
        ),
        (
            "engine.py",
            "if not self._plan.facts and self._plan.profile is None:",
            "if not self._plan.facts:",
        ),
        (
            "engine.py",
            "facts = bool(self.design.facts) or self.design.profile is not None",
            "facts = bool(self.design.facts)",
        ),
        (
            "reporting.py",
            "evidence = bool(plan.facts) or plan.profile is not None",
            "evidence = bool(plan.facts)",
        ),
        (
            "reporting.py",
            'control = rows[-1].facts if arm == "treatment" else None',
            'control = rows[0].facts if arm == "treatment" else None',
        ),
        ("reporting.py", "raise ValueError(_PROFILED)", "pass"),
        ("exploration.py", "raise ValueError(_PROFILED)", "pass"),
        (
            "semantics.py",
            'raise ValueError("The case must be delivered at the profile\'s first call")',
            "pass",
        ),
        (
            "model.py",
            "    if spec is None:\n",
            '    if spec is None or name == "proposal.v1":\n',
        ),
        (
            "semantics.py",
            "if delivery is not None and control is not None:",
            'if delivery is not None and control is not None and profile != "proposal.v1":',
        ),
        ("evidence.py", "self._session.observe(fact)\n            return", "return"),
        (
            "model.py",
            "tuple(c.name for c in checks) != names",
            "set(c.name for c in checks) != set(names)",
        ),
        ("model.py", "if faults != (spec.fault(case),):", "if len(faults) != 1:"),
        ("model.py", "if target != name:", "if False:"),
        ("model.py", "if dict(operations) != dict(fixed):", "if False:"),
        (
            "model.py",
            'if sampling == "independent":\n        raise ValueError(\n'
            '            f"Profile',
            'if False:\n        raise ValueError(\n            f"Profile',
        ),
        ("semantics.py", 'Decision(False, "post-count")', "decisions[posting]"),
        # Outages in virtual time (ADR 0030): when an outage begins, the calls
        # it fails, each way it ends, the clock and its refusals, and the
        # reader's replay of each.
        (
            "engine.py",
            "            if down is not None:\n                self._schedule.hits[down] += 1",
            "            if down is not None and down < 0:\n"
            "                self._schedule.hits[down] += 1",
        ),
        (
            "engine.py",
            "if self.faults[idx].until == name",
            "if self.faults[idx].until == name and idx < 0",
        ),
        (
            "engine.py",
            "if self.faults[idx].end < self.calls + 1",
            "if self.faults[idx].end < self.calls",
        ),
        (
            "engine.py",
            "self.hits[idx] >= self.faults[idx].limit:",
            "self.hits[idx] > self.faults[idx].limit:",
        ),
        (
            "engine.py",
            "and f.start <= self.calls + 1 <= f.end",
            "and f.start <= self.calls <= f.end",
        ),
        (
            "engine.py",
            "is not None and due[0] <= target:",
            "is not None and due[0] < target:",
        ),
        (
            "engine.py",
            "spawned = self._forked.get() or any(not t.done() for t in self._children)",
            "spawned = self._forked.get()",
        ),
        (
            "engine.py",
            "        if target > CLOCK_LIMIT:\n            self.stop()\n        if any(",
            "        if target < 0:\n            self.stop()\n        if any(",
        ),
        ("engine.py", "not 0 <= ms <= CLOCK_LIMIT", "not -1 <= ms <= CLOCK_LIMIT"),
        (
            "engine.py",
            "self._schedule.clock if self._plan.timed else None,",
            "self._schedule.clock,",
        ),
        (
            "reporting.py",
            "if due is not None and due[0] <= time:",
            "if due is not None and due[0] < time:",
        ),
        ("reporting.py", "if not before and schedule.entering():", "if False:"),
        ("reporting.py", "if time < schedule.clock:", "if time < 0:"),
        ("reporting.py", "event.agent, event.time) != (", "event.agent, at) != ("),
        (
            "reporting.py",
            "pending, losses[current] = [down], []",
            "pending, losses[current] = [], []",
        ),
        ("reporting.py", "queue = schedule.struck(index)", "schedule.struck(index)"),
        # A delay advances the clock in replay, time stands still in a call
        # until its injections, a struck call fails at once, and transitions
        # never count as another call's event for a deferral.
        ("reporting.py", "if time < floor:", "if False:"),
        (
            "reporting.py",
            "queue.append(schedule.lapse(*due))",
            "schedule.lapse(*due)",
        ),
        (
            "reporting.py",
            "if still and not queue and time != schedule.clock:",
            "if False:",
        ),
        (
            "reporting.py",
            'if strike and (event.kind, event.call) != ("inject", current):',
            "if False:",
        ),
        (
            "reporting.py",
            "transition(event, queue.pop(0))",
            "transition(event, queue.pop(0)); quiet.clear()",
        ),
        # A completed arm cannot end before the transitions its last mark owes.
        (
            "reporting.py",
            "or owed is not None or bool(queue) or bool(before)",
            "or owed is not None",
        ),
        (
            "model.py",
            "if after is not None and after == until:",
            "if after is not None and after == until and start < 0:",
        ),
        (
            "model.py",
            'if f.kind == "outage" and f.domain not in names:',
            'if f.kind == "outage" and f.domain is None:',
        ),
        (
            "model.py",
            'if integer(obj.get("chance", 10000), 0, 10000) != 10000:',
            'if integer(obj.get("chance", 10000), 0, 10000) < 0:',
        ),
        (
            "scenarios.py",
            "wait = min(2 * wait, 60000) if fixed else wait",
            "wait = min(wait, 60000) if fixed else wait",
        ),
        # The harness (ADR 0037, #72): an adapter wraps a seam only in an arm,
        # every arm builds its own agent, escaped faults are grouped apart, a
        # goal judges only controls, a search tries the seams only alone and
        # labels every record with the manifest, a tool of another agent is
        # faulted and shown by that agent, and a budget that runs out names
        # what is pending.
        (
            "harness.py",
            "        return self._session is not None\n",
            "        return True\n",
        ),
        ("harness.py", "if any(r() is value for r in seen):", "if False:"),
        (
            "harness.py",
            "(rules, f.faults[-1].operation, f.unhandled)",
            "(rules, f.faults[-1].operation, False)",
        ),
        ("harness.py", 'arm = "control" if self.goal else None', "arm = None"),
        ("harness.py", "alone=sorted(capabilities.seams),", "alone=(),"),
        (
            "harness.py",
            "identity = self._identity(labels, request)",
            "identity = self._identity({}, request)",
        ),
        (
            "harness.py",
            "            interventions=self._interventions,\n"
            "            manifest=self.manifest,\n",
            "            interventions=self._interventions,\n",
        ),
        (
            "harness.py",
            "if tool.agent is not None and not _LABEL.fullmatch(tool.agent):",
            "if False:",
        ),
        (
            "adapters/tools.py",
            "agent=wiring.agent if agent is None else agent,",
            "agent=wiring.agent,",
        ),
        (
            "adapters/tools.py",
            'inspect.getdoc(f) or "", agent=agent)',
            'inspect.getdoc(f) or "")',
        ),
        (
            "harness.py",
            'lines.append(f"{row}  by {c.tool.agent}" if c.tool.agent else row)',
            "lines.append(row)",
        ),
        (
            "harness.py",
            "if fault.agent is not None and agent is not None and fault.agent != agent",
            "if False",
        ),
        (
            "harness.py",
            "trying = f\", trying faults on {', '.join(alone)} only alone\" if alone "
            'else ""',
            'trying = ""',
        ),
        (
            "harness.py",
            "        if pending:\n            return (",
            "        if False:\n            return (",
        ),
        (
            "harness.py",
            'subject = f"{check.metric} as " if check.metric else ""',
            'subject = ""',
        ),
        (
            "harness.py",
            'where = " in every control" if check.arm == "control" else ""',
            'where = ""',
        ),
        (
            "harness.py",
            "        if observation.treatment:\n            return True\n",
            "",
        ),
        # An unbounded count is not a predicate.
        (
            "harness.py",
            "if type(value) is not bool:",
            "if type(value) not in (bool, int):",
        ),
        # Comparing two searches (ADR 0039): a known finding is not new, an
        # unrun one is not fixed, a failed control and a cut search say so, a
        # finding is its whole fault set, other definitions and folders are
        # refused, a new finding fails in JUnit, and other output removes a
        # stale comparison.
        (
            "reporting.py",
            "(persisting if _broken(c) <= _broken(first) else new).append(",
            "(new).append(",
        ),
        (
            "reporting.py",
            'if status == "passed":\n            fixed.append(',
            'if status != "violation":\n            fixed.append(',
        ),
        (
            "reporting.py",
            'if new or after.control == "violation"',
            "if new",
        ),
        (
            "reporting.py",
            'reasons.append("the budget or a stop ended the later search")',
            'reasons.append("the later search ran no candidate")',
        ),
        (
            "reporting.py",
            "            f.operation,\n            f.kind,\n            f.agent,\n            f.invocation,\n",
            "            f.operation,\n            f.agent,\n            f.invocation,\n",
        ),
        ("reporting.py", "if design(before) != design(after):", "if False:"),
        (
            "exploration.py",
            "if len(interventions or {}) > MAX_KINDS:",
            "if len(interventions or {}) > MAX_KINDS + 1:",
        ),
        (
            "model.py",
            "        for name in sorted(custom):\n            label(name)\n",
            "",
        ),
        (
            "reporting.py",
            '        ("explore.json", "explore.json", "any"),\n    ),\n    "semantic": (',
            '    ),\n    "semantic": (',
        ),
        (
            "reporting.py",
            '("failure", "new", text)',
            '("error", "new", text)',
        ),
        (
            "reporting.py",
            '    "changes.json",\n    "changes.xml",\n',
            '    "changes.xml",\n',
        ),
        (
            "engine.py",
            "    plan = Experiment.parse(plan.definition(), custom=custom)\n",
            "",
        ),
        (
            "reporting.py",
            "                r.issues,\n                r.facts,\n                r.decisions,\n",
            "                r.issues,\n",
        ),
        # Only a signal this arm raised, alone or as every leaf of a group, is
        # an unhandled fault; the scenario's own exception survives the join,
        # and its cancellation is an error of the arm (R-OUT-6, R-OUT-7, #47).
        (
            "engine.py",
            "return any(error is signal for signal in self._signals)",
            "return isinstance(error, Injected)",
        ),
        (
            "engine.py",
            "        if isinstance(error, BaseExceptionGroup):\n"
            "            return all(self._escaped(e) for e in error.exceptions)\n",
            "",
        ),
        (
            "engine.py",
            "return all(self._escaped(e) for e in error.exceptions)",
            "return any(self._escaped(e) for e in error.exceptions)",
        ),
        (
            "engine.py",
            'error.add_note(f"Perturb: {join}")',
            "raise join from error",
        ),
        (
            "engine.py",
            "except asyncio.CancelledError as cancelled:",
            "except asyncio.InvalidStateError as cancelled:",
        ),
        (
            "harness.py",
            "if session._escaped(error):",
            "if isinstance(error, Injected):",
        ),
        # A request that ends in the agent's own exception gets no answer, a
        # finding with the exception's type; the harness's mark is not a step,
        # and a failing control says why, with the message in the summary only
        # (#49).
        (
            "harness.py",
            "        if self.answers:\n            # A request that ends",
            "        if not self.answers:\n            # A request that ends",
        ),
        ("harness.py", "                    session._cause = error\n", ""),
        (
            "engine.py",
            "error if error is not None else session._cause,",
            "error,",
        ),
        ("harness.py", "            lines += self._failed_control()\n", ""),
        (
            "harness.py",
            'if event.kind == "mark" and event.name == _ANSWERED and not who:',
            'if event.kind == "mark" and event.name == _ANSWERED and who:',
        ),
        # A placement that changed nothing is ineffective, neither a pass nor
        # a gap; an unknown exposure is a gap, and a search passes only when a
        # candidate passed (#50).
        (
            "exploration.py",
            '        e.exposure == "ineffective"\n        for e in row.events\n',
            '        e.exposure != "applied"\n        for e in row.events\n',
        ),
        (
            "exploration.py",
            'if "incomplete" in verdicts or "passed" not in verdicts or not self.complete:',
            'if "incomplete" in verdicts or not self.candidates or not self.complete:',
        ),
        (
            "exploration.py",
            'else "ineffective"\n                if _ineffective(rows, plan.trials)',
            'else "incomplete"\n                if _ineffective(rows, plan.trials)',
        ),
        (
            "exploration.py",
            '        verdicts.count("ineffective"),\n',
            '        verdicts.count("inconclusive"),\n',
        ),
        (
            "reporting.py",
            "        and all(x.unknown == 0 for x in exposures)\n",
            "",
        ),
        (
            "reporting.py",
            '        or (verdict == "ineffective" and not unchanged)\n',
            '        or (verdict == "ineffective" and not unchanged and passing)\n',
        ),
        (
            "reporting.py",
            'elif all(c.verdict == "ineffective" for c in after.candidates):',
            'elif all(c.verdict == "incomplete" for c in after.candidates):',
        ),
        # What the earlier search could not see (#53): a known set that breaks
        # another check is new, a superset of an earlier finding is masked by
        # all its parts and is a reason when it breaks another check, a set
        # deeper than the earlier depth, of an unregistered kind, after a cut
        # or over an unfinished part is unsearched, and a call the later
        # search varies after the same prefix is lost.
        (
            "reporting.py",
            "(persisting if _broken(c) <= _broken(first) else new).append(",
            "(persisting).append(",
        ),
        (
            "reporting.py",
            "by = [m for m, part, _ in found if part <= held] if first is None else []",
            "by = [m for m, part, _ in found if part >= held] if first is None else []",
        ),
        (
            "reporting.py",
            "hidden += not _broken(c) <= broken",
            "hidden += not broken",
        ),
        # Call budgets (#77): a calls check counts the calls of its operation
        # (and agent), needs v3, max 0..256 and a registered operation;
        # the call cap turns an arm that breaks one into Failed with
        # exhausted, without facts, unless a defect latched; readers, the
        # search, the statistics, the harness and the command line follow.
        (
            "model.py",
            'if obj["apiVersion"] != V3 and any(c.kind == "calls" for c in checks):',
            "if False:",
        ),
        (
            "model.py",
            'max=integer(d["max"], 0, 256),',
            'max=integer(d["max"], 0, 1000000),',
        ),
        (
            "model.py",
            'if c.kind == "calls" and c.operation not in operations:',
            "if False:",
        ),
        (
            "engine.py",
            "return made <= int(c.max or 0)",
            "return made < int(c.max or 0)",
        ),
        ("engine.py", "and (c.agent is None or e.agent == c.agent)", "and True"),
        (
            "engine.py",
            "            self._capped = True\n            self.stop()\n",
            "            self.stop()\n",
        ),
        (
            "engine.py",
            'session._capped and session._failure is None and issues == ("aborted",)',
            'session._capped and issues == ("aborted",)',
        ),
        (
            "engine.py",
            'if c.kind == "calls" and not _check(c, events, {}, False)',
            "if not _check(c, events, {}, False)",
        ),
        (
            "engine.py",
            'row.issues == ("unhandled",) or row.issues[-1:] == ("exhausted",)',
            'row.issues == ("unhandled",)',
        ),
        (
            "reporting.py",
            '            row.outcome != "Failed"\n            or row.metrics\n',
            "            row.metrics\n",
        ),
        (
            "reporting.py",
            "            or row.metrics\n            or not row.issues[:-1]\n",
            "            or not row.issues[:-1]\n",
        ),
        ("reporting.py", "            or not row.issues[:-1]\n", ""),
        (
            "reporting.py",
            "            or row.issues[:-1] != _exhausted(plan, row.events)\n",
            "",
        ),
        (
            "reporting.py",
            '                sum(e.kind == "call" for e in row.events) != plan.max_calls\n'
            "                and len(row.events) <= 2028\n",
            "                False\n",
        ),
        (
            "reporting.py",
            '|unhandled|aborted|deadline|infrastructure|exhausted|diverged",',
            '|unhandled|aborted|deadline|infrastructure|diverged",',
        ),
        ("reporting.py", '    r"|exhausted|diverged"\n', '    r"|diverged"\n'),
        ("reporting.py", '            or issues[-1:] == ["exhausted"]\n', ""),
        (
            "reporting.py",
            'detail = f"calls {c.operation}{by} max {c.max}, observed {made}"',
            'detail = f"calls {c.operation}{by} max {c.max}"',
        ),
        (
            "exploration.py",
            'if row.issues == ("unhandled",) or row.issues[-1:] == ("exhausted",):',
            'if row.issues == ("unhandled",):',
        ),
        (
            "exploration.py",
            'blockers.union(("unhandled", "exhausted"))',
            'blockers.union(("unhandled",))',
        ),
        ("harness.py", "        checks += self._limits()\n", ""),
        ("harness.py", "        for limit in limits:\n", "        for limit in ():\n"),
        (
            "harness.py",
            '        if check.kind == "calls":\n            made = sum(',
            "        if False:\n            made = sum(",
        ),
        (
            "harness.py",
            '            if row.outcome != "Failed" or row.issues[-1] in ("unhandled", "exhausted"):',
            '            if row.outcome != "Failed" or row.issues[-1] in ("unhandled",):',
        ),
        (
            "scenarios.py",
            "    while not fixed or tries < 3:\n",
            "    while tries < 3:\n",
        ),
        # Reconciled facts (#78): the runtime names the running call in each
        # fact, only while its operation runs; readers bound the call by the
        # anchor and require a call that could still run there; the
        # reconciled check ties the facts of a role to the commits of a write.
        (
            "engine.py",
            "or fact.anchor != 0 or fact.call != 0:",
            "or fact.anchor != 0:",
        ),
        ("engine.py", "call=call if call in self._running else 0,", "call=call,"),
        ("engine.py", "        self._running.add(call)\n", ""),
        ("engine.py", "            self._running.discard(call)\n", ""),
        (
            "evidence.py",
            " or fact.anchor != 0 or fact.call != 0:\n"
            '                raise ValueError("Expected at most 64',
            " or fact.anchor != 0:\n"
            '                raise ValueError("Expected at most 64',
        ),
        (
            "obligations.py",
            "tuple(replace(f, call=0) for f in facts),",
            "tuple(facts),",
        ),
        (
            "semantics.py",
            '"fact": {k: v for k, v in asdict(f).items() if k != "call"},',
            '"fact": asdict(f),',
        ),
        (
            "obligations.py",
            'KINDS = ("count", "permits", "reconciled")',
            'KINDS = ("count", "permits")',
        ),
        ("obligations.py", '        "call": fact.call,\n', ""),
        (
            "obligations.py",
            'call = integer(obj["call"], 0, anchor)',
            'call = integer(obj["call"], 0, 2048)',
        ),
        (
            "obligations.py",
            'if e.kind in ("commit", "unknown") and e.name == c.operation:',
            'if e.kind in ("commit", "unknown"):',
        ),
        (
            "obligations.py",
            '(committed if e.kind == "commit" else unknown).add(e.call)',
            "committed.add(e.call)",
        ),
        (
            "obligations.py",
            "            continue\n        if not f.call:\n",
            "            pass\n        if not f.call:\n",
        ),
        (
            "obligations.py",
            '            return Decision(False, "unobserved", index)\n',
            "            continue\n",
        ),
        (
            "obligations.py",
            "if events[f.call - 1].name != c.operation:",
            "if False:",
        ),
        (
            "obligations.py",
            "if f.call not in committed and f.call not in unknown:",
            "if False:",
        ),
        ("obligations.py", "if closed and committed - named:", "if False:"),
        (
            "obligations.py",
            'return Decision(False, "unposted", seal)',
            'return Decision(False, "unposted", 0)',
        ),
        ("obligations.py", "    if unknown or not closed:", "    if not closed:"),
        (
            "model.py",
            'if self.kind in ("count", "reconciled"):',
            'if self.kind == "count":',
        ),
        (
            "model.py",
            'd = _fields(item, "kind role operation", "closed")',
            'd = _fields(item, "kind role operation", "closed arm max")',
        ),
        (
            "model.py",
            'str(c.operation) for c in checks if c.kind in ("committed", "reconciled")',
            'str(c.operation) for c in checks if c.kind == "committed"',
        ),
        (
            "model.py",
            '                c.kind in ("committed", "reconciled")\n',
            '                c.kind == "committed"\n',
        ),
        ("reporting.py", "            running.add(event.seq)\n", ""),
        (
            "reporting.py",
            "            before = 0\n            leave()\n            end(event)\n",
            "            before = 0\n            leave()\n",
        ),
        (
            "reporting.py",
            "            end(event)\n            eligible.discard(event.call)\n",
            "            eligible.discard(event.call)\n",
        ),
        (
            "reporting.py",
            "if c == event.call or (c != event.seq and c not in deferred):",
            "if c == event.call or c != event.seq:",
        ),
        (
            "reporting.py",
            "if c == event.call or (c != event.seq and c not in deferred):",
            "if c == event.call:",
        ),
        (
            "reporting.py",
            "            fact.call not in calls\n            or (\n",
            "            (\n",
        ),
        (
            "reporting.py",
            "fact.anchor >= ends.get(fact.call, 2049)",
            "fact.anchor > ends.get(fact.call, 2049)",
        ),
        (
            "reporting.py",
            'rule = f"reconciled {c.role} with {c.operation}"',
            'rule = f"reconciled {c.role}"',
        ),
        (
            "cli.py",
            '                            *(("call", f.call) if f.call else ()),\n',
            "",
        ),
        (
            "scenarios.py",
            "        for _ in range(2 if fixed else 1):\n            try:\n"
            '                await s.write("issue_refund", refund)',
            "        for _ in range(2):\n            try:\n"
            '                await s.write("issue_refund", refund)',
        ),
        (
            "scenarios.py",
            "        if key is not None and key in ledger:",
            "        if False:",
        ),
        # A failure that lasts contains the fail the earlier search listed at
        # its ordinal after the same faults (#76).
        ("reporting.py", "held = covered(c)", "held = key"),
        (
            "reporting.py",
            "== (after, f.operation, f.agent, f.start)",
            "== (after, f.operation, f.agent, s.ordinal)",
        ),
        (
            "reporting.py",
            "numbers.get(_fault_set(c.faults[:i]))",
            "numbers.get(_fault_set(c.faults[: i + 1]))",
        ),
        (
            "reporting.py",
            "*(_broken(f) for m, _, f in found if m in by)",
            "*(_broken(f) for m, _, f in found if m == by[0])",
        ),
        (
            "reporting.py",
            "len(c.faults) > before.depth",
            "len(c.faults) > after.depth",
        ),
        (
            "reporting.py",
            "            or not before.complete\n",
            "",
        ),
        (
            "reporting.py",
            "or any(f.kind in unregistered for f in c.faults)",
            "or any(f.operation in unregistered for f in c.faults)",
        ),
        (
            "reporting.py",
            "or any(part <= key for part in stalled_before)",
            "or any(part == key for part in stalled_before)",
        ),
        (
            "reporting.py",
            "site = (earlier_prefix[s.after], s.operation, s.agent, s.invocation)",
            "site = (earlier_prefix[s.after], s.operation, s.agent, -s.invocation)",
        ),
        (
            "reporting.py",
            "(later_prefix[v.after], v.operation, v.agent, v.invocation): v.trials",
            "(later_prefix[0], v.operation, v.agent, v.invocation): v.trials",
        ),
        # A write whose action raised (#51): v1 only raises, v3 records
        # the commit or the unknown effect first and then raises, and the tool
        # adapter probes once more and reads a probe that fails too as unknown.
        (
            "engine.py",
            "if result.error is not None and self._plan.api_version != V3:",
            "if result.error is not None and False:",
        ),
        (
            "engine.py",
            "                if result.error is not None:\n                    raise result.error\n",
            "",
        ),
        (
            "adapters/tools.py",
            "        return bool(after != before)\n    except Exception:\n        return None\n",
            "        return bool(after == before)\n    except Exception:\n        return None\n",
        ),
        (
            "adapters/tools.py",
            "    except Exception:\n        return None\n",
            "    except Exception:\n        return False\n",
        ),
        # A bad tool call must reach the session even when a fixture is present (#60).
        (
            "adapters/tools.py",
            '        if kind == "read":\n            replacement = None\n',
            '        if kind == "read":\n'
            "            if fixture is not None:\n"
            "                signature.bind(*args, **kwargs)\n"
            "            replacement = None\n",
        ),
        (
            "adapters/tools.py",
            "            if bad_arguments:\n                return await invoke()\n",
            "            if bad_arguments:\n                return None\n",
        ),
        # A refused label or work on an ended session latches (#52).
        (
            "engine.py",
            "        self._label(agent)\n        registered = self._operations.get(name)",
            "        registered = self._operations.get(name)",
        ),
        (
            "engine.py",
            'self._emit("mark", self._label(name), self._label(agent))',
            'self._emit("mark", label(name), label(agent))',
        ),
        (
            "engine.py",
            'self._emit("note", self._label(name), self._label(agent))',
            'self._emit("note", label(name), label(agent))',
        ),
        (
            "engine.py",
            'return self._fail(RuntimeError("Session ended; join all work before returning"))',
            'return RuntimeError("Session ended; join all work before returning")',
        ),
        # An exploration's baseline runs and reads the definition's controls only (#54).
        (
            "exploration.py",
            "await execute(plan, controls=True)",
            "await execute(plan)",
        ),
        (
            "engine.py",
            'for arm in ("control",) if controls else ("control", "treatment"):',
            'for arm in ("control", "treatment"):',
        ),
        (
            "reporting.py",
            'status == "Passed" and not controls:',
            'status == "Passed":',
        ),
        (
            "reporting.py",
            "            controls=True,\n            registered=registered,\n        ).results",
            "            registered=registered,\n        ).results",
        ),
        # A request cancelled while its call owes an injection ends its arm (#48).
        (
            "engine.py",
            "if owed:\n                    self._interrupt()",
            "if owed:\n                    pass",
        ),
        (
            "engine.py",
            "        if self._interrupted:\n            raise self._fail(",
            "        if self._interrupted and self._closed:\n            raise self._fail(",
        ),
        (
            "engine.py",
            "                    elif f.ms is not None:\n                        owed = later\n",
            "                    elif f.ms is not None:\n                        owed = later and False\n",
        ),
        (
            "engine.py",
            "        finally:\n            # A cancelled request ends its call here, as the deferral has held\n",
            "        except BaseException:\n            raise\n        else:\n"
            "            # A cancelled request ends its call here, as the deferral has held\n",
        ),
        # The canonical definition writes the domains in ordinal order (#56).
        (
            "model.py",
            "return tuple(sorted(domains, key=lambda d: d.name))",
            "return tuple(domains)",
        ),
        # SimLedger: replay, payload, revision, lag and key expiry (#92).
        (
            "sim.py",
            "Receipt(existing, committed=False)",
            "Receipt(existing, committed=True)",
        ),
        (
            "sim.py",
            "existing.subject, existing.amount, existing.actor",
            "existing.subject, existing.amount, actor",
        ),
        (
            "sim.py",
            "expected_revision != self._revision",
            "expected_revision != self._revision and key is None",
        ),
        ("sim.py", "session.clock.now - self._lag_ms", "session.clock.now"),
        (
            "sim.py",
            "now - entry.committed_at < self._key_ttl_ms",
            "now - entry.committed_at <= self._key_ttl_ms",
        ),
        # Each command claims its folder before it reads or runs anything, and
        # ordinary and semantic outputs refuse each other's folders (#57).
        (
            "cli.py",
            '            if not args.dry_run:\n                claim(args.out, "report")\n',
            "",
        ),
        ("cli.py", '            claim(args.out, "exploration")\n', ""),
        *reader_cases,
        (
            "cli.py",
            '    if args.action in ("run", "explore"):\n        claim(args.out, "semantic")\n',
            "",
        ),
        ("reporting.py", '        ("a semantic run.json", "run.json", "v2"),\n', ""),
        (
            "reporting.py",
            '        ("a semantic explore.json", "explore.json", "v2"),\n',
            "",
        ),
        (
            "reporting.py",
            '        ("run.json of another command", "run.json", "other"),\n',
            "",
        ),
        (
            "reporting.py",
            '        ("changes.json", "changes.json", "any"),\n    ),',
            "    ),",
        ),
        (
            "reporting.py",
            '(kind == "v2") == _is_semantic(path, name)',
            'kind == "v2" and _is_semantic(path, name)',
        ),
        (
            "reporting.py",
            "        if len(data) > limit:\n            return False\n",
            "",
        ),
        ("reporting.py", 'data.removeprefix(b"\\xef\\xbb\\xbf")', "data"),
        ("reporting.py", "            parse_constant=_constant,\n", ""),
        (
            "cli.py",
            "        obsolete += [\n",
            "        obsolete = obsolete or [\n",
        ),
        # Cases (#72): each case is its own search written to its own folder,
        # every folder is claimed first, a folder of cases holds no evidence
        # of its own, two names that would share a folder are refused, and the
        # cases' verdict and findings are theirs.
        ("harness.py", "search.write(path / name)", "search.write(path)"),
        (
            "harness.py",
            "            for name in self.cases:\n"
            '                claim(path / name, "exploration")\n',
            "",
        ),
        (
            "harness.py",
            '("run.json", "pool.json", "explore.json", "campaign.json")',
            "()",
        ),
        ("harness.py", "n.lower() == name.lower()", "n == name"),
        (
            "harness.py",
            'if name.endswith(".") or _DEVICE.fullmatch(name):',
            'if name.endswith("."):',
        ),
        (
            "harness.py",
            "self.findings = tuple(f for s in self.cases.values() for f in s.findings)",
            "self.findings = ()",
        ),
        ("harness.py", 'name = f"{self.case}/{name}"', 'name = f"{name}"'),
        (
            "harness.py",
            "        if verdict in seen:",
            "        if verdict in seen and False:",
        ),
        (
            "harness.py",
            "varied = {(v.operation, v.agent, v.invocation) for v in e.varied}",
            "varied = list(e.varied)",
        ),
        (
            "adapters/pytest_plugin.py",
            "directory = folder / str(calls)",
            "directory = folder",
        ),
        # One command-line grammar and the same bytes in the three command
        # lines (#58, ADR 0046).
        ("cli.py", 'if not text.strip(" \\t\\n\\v\\f\\r"):', "if not text:"),
        (
            "cli.py",
            '            stream.reconfigure(encoding="utf-8", errors=stream.errors)\n',
            "            pass\n",
        ),
        (
            "cli.py",
            '    parser.add_argument("--version", action="version", version=f"perturb {SDK_VERSION}")\n',
            "",
        ),
        (
            "cli.py",
            "                    alone=args.alone,\n"
            "                ),\n"
            "                args.stop_file,\n",
            "                    alone=args.alone,\n"
            "                ),\n"
            "                None,\n",
        ),
        (
            "cli.py",
            '(path for path in args.path.glob("*.json") if path.is_file())',
            'args.path.glob("*.json")',
        ),
        (
            "cli.py",
            "key=lambda path: path.name,",
            'key=lambda path: path.name.encode("utf-16-be"),',
        ),
        # Python 3.11, 3.13 and later quote the choices (ADR 0049). The color and
        # suggestions of Python 3.14 and 3.15 have no control here, because this
        # gate runs Python 3.12; the version jobs fail without them.
        (
            "cli.py",
            'choices = ", ".join(map(str, action.choices))',
            'choices = ", ".join(map(repr, action.choices))',
        ),
        # The attach harness reproduces only the rules it states, follows the
        # identity of every environment and agent, names the call of each
        # injection and lowers only ASCII letters in a rule id (#59).
        (
            "harness.py",
            '    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]',
            '    words = re.findall(r"[a-z0-9]+", text.lower())',
        ),
        (
            "harness.py",
            "drift = None if historical else self._drift(plan.checks)",
            "drift = None",
        ),
        ("harness.py", "            if judged == stated:", "            if judged:"),
        (
            "harness.py",
            "if check == _ANSWER_CHECK or _owner(check) in ids or check in limits:",
            "if True:",
        ),
        ("harness.py", "        if answers > 1:", "        if False:"),
        ("harness.py", "        if answers != self.answers:", "        if False:"),
        ("harness.py", "        if check in rule.checks():", "        if True:"),
        (
            "harness.py",
            "        except TypeError:\n            raise HarnessError(",
            "        except TypeError:\n            return\n            raise HarnessError(",
        ),
        (
            "harness.py",
            "            owner = calls.get(event.call, last)",
            "            owner = last",
        ),
        # The reader binds a deferral's witness to after its call's injections,
        # a call's deferrals to one exposure, a response_loss to its commit's
        # time, a delay past the clock's limit to an abort, a committed check to
        # a write and the proposal's facts to its calls (#61).
        (
            "reporting.py",
            "    if quiet:\n        raise ValueError(",
            "    if False:\n        raise ValueError(",
        ),
        (
            "reporting.py",
            'quiet &= {own, current} if event.kind == "mark" and pending else {own}',
            "quiet &= {own}",
        ),
        (
            "reporting.py",
            "if holds.setdefault(source.seq, event.exposure) != event.exposure:",
            "if False:",
        ),
        (
            "reporting.py",
            "if owed is not None and timed and event.time != committed_at:",
            "if False:",
        ),
        (
            "reporting.py",
            '    if ((floor is not None and floor > CLOCK_LIMIT) or beyond) and row.issues != (\n        "aborted",\n    ):',
            "    if False:",
        ),
        (
            "reporting.py",
            'e.kind in ("commit", "unknown")\n                and registered',
            'e.kind == "commit"\n                and registered',
        ),
        (
            "model.py",
            ' | {str(c.operation) for c in checks if c.kind in ("committed", "reconciled")}',
            "",
        ),
        (
            "semantics.py",
            "f.anchor != delivery for f in facts if f.role in _PROPOSAL_WIRE",
            "False for f in facts",
        ),
        (
            "semantics.py",
            "if facts[dispatches[0] - 1].anchor >= owner:",
            "if False:",
        ),
        (
            "semantic_proposal.py",
            "        if any(i < seen for i in dispatches + postings",
            "        if any(f.anchor != (1 if control is None else 2) for _, f in wire)"
            " or any(i < seen for i in dispatches + postings",
        ),
        # A candidate's exposed treatments include every one that passed or
        # failed and none that missed; an issue names a check or rule the
        # candidate has; the first trial's issues come first and one trial's
        # are all of them; each trial can vary each call; a search stops
        # before its record outgrows what a reader reads, and says so; a
        # finding is compact when indented would not fit, and refused when
        # even compact would not (#62).
        (
            "reporting.py",
            "treatments.passed + treatments.failed > exposed\n        or ",
            "",
        ),
        ("reporting.py", "\n        or exposed + treatments.missed > trials", ""),
        (
            "reporting.py",
            "return m[1] is None or (len(m[2]) <= 2 and int(m[2]) <= bound)",
            "return True",
        ),
        (
            "reporting.py",
            "(evidence and evidence[0].trial == 1 and issues[: len(first)] != first) or (",
            "False or (",
        ),
        (
            "reporting.py",
            "            issues != first\n            or treatments",
            "            treatments",
        ),
        (
            "reporting.py",
            "(1 + len(extended)) * plan.trials * plan.max_calls",
            "(1 + len(extended)) * plan.max_calls",
        ),
        (
            "reporting.py",
            "sized = not over and type(stated) is int and stated > 0",
            "sized = False",
        ),
        (
            "exploration.py",
            "            if used + added > RECORD_LIMIT:",
            "            if False:",
        ),
        (
            "exploration.py",
            "used = _size(skeleton.document()) - 1 + _DIGITS",
            "used = _size(skeleton.document()) - 1",
        ),
        (
            "reporting.py",
            'if len(indented) + indented.count("\\n") * (len(os.linesep) - 1) <= 65536:',
            "if True:",
        ),
        (
            "reporting.py",
            "        if len(compact) > 65536:\n            raise",
            "        if False:\n            raise",
        ),
        (
            "cli.py",
            "sized = found.boundary is not None and found.boundary.size > 0",
            "sized = False",
        ),
        (
            "cli.py",
            '+ (f", {b.size} past the size limit" if b.size else "")',
            '+ ""',
        ),
        # The manifest refuses each credential form of conformance/manifest.json
        # and 32 bare hex digits only under a service key; a summary prints only
        # the messages the core wrote, and a pytest report's folder drops the
        # test's parameters (#68, ADR 0050).
        ("model.py", '"ASIA[0-9A-Z]{16}|AIza', '"AIza'),
        ("model.py", "|AIza[0-9A-Za-z_-]{35}|", "|"),
        ("model.py", '|hf_[A-Za-z0-9]{30,}|"', '|"'),
        ("model.py", '"[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|', '"'),
        ("model.py", '|glpat-[0-9A-Za-z_-]{20,}|"', '|"'),
        ("model.py", '"npm_[A-Za-z0-9]{36}|', '"'),
        ("model.py", "|[A-Za-z0-9+/]{86}==|", "|"),
        ("model.py", '[^/?#@ ]+@"', '[^/?#@ ]+@@"'),
        (
            "model.py",
            'r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])"',
            'r"[0-9A-Fa-f]{32}"',
        ),
        ("model.py", "any(word in key.lower() for word in _HEX_KEYS)", "True"),
        ("model.py", "word in key.lower() for", "word in key for"),
        ("model.py", '"api", "service")', '"api")'),
        ("model.py", "and _HEX_VALUE.search(value)", "and False"),
        (
            "engine.py",
            "(context)\n                        except Exception as exc:\n"
            "                            self._fail(exc, authored=False)",
            "(context)\n                        except Exception as exc:\n"
            "                            self._fail(exc)",
        ),
        (
            "engine.py",
            "                                ) from None\n"
            "                        except Exception as exc:\n"
            "                            self._fail(exc, authored=False)",
            "                                ) from None\n"
            "                        except Exception as exc:\n"
            "                            self._fail(exc)",
        ),
        (
            "engine.py",
            "return self._session._fail(error, authored=False)",
            "return self._session._fail(error)",
        ),
        (
            "engine.py",
            'if getattr(error, "_perturb_authored", None) is _AUTHORED:',
            "if True:",
        ),
        ("engine.py", "signal = _authored(Injected(kind))", "signal = Injected(kind)"),
        ("engine.py", "raise _authored(refused) from None", "raise refused from None"),
        (
            "harness.py",
            "    return _cause(error)\n",
            '    return f"{type(error).__name__}: {error}"\n',
        ),
        # The host command line: progress every tenth candidate, accept only a
        # complete search, a baseline that matches the cases, a gate that
        # compares each named case once and publishes its lines, a finding that
        # reproduces its case within 64 KiB, init --agent that overwrites
        # nothing, and a search the harness bounds by a time budget, narrows to
        # the named cases and labels with the caller's manifest (#73, ADR 0057).
        ("host.py", "        if ran % PROGRESS:\n            return\n", ""),
        ("host.py", "        if not found.complete:", "        if False:"),
        (
            "host.py",
            'EXIT["violation" if found.control == "violation" else "incomplete"]',
            'EXIT["incomplete"]',
        ),
        ("host.py", "        if (baseline / evidence).exists():", "        if False:"),
        (
            "host.py",
            ".is_file() and folder.name not in harness.cases:",
            ".is_file() and False:",
        ),
        ("host.py", "            if not path.is_file():", "            if False:"),
        ("host.py", "list(dict.fromkeys(args.case))", "list(args.case)"),
        (
            "host.py",
            'f"## Perturb gate: {name} {variant}: {verdict}"',
            'f"## Perturb gate: {name}: {verdict}"',
        ),
        ("host.py", "name = found.group(1) if found else None", "name = None"),
        ("host.py", "if len(data) > _DEFINITION_LIMIT:", "if False:"),
        (
            "host.py",
            "not 1 <= args.minutes <= 1440",
            "not 1 <= args.minutes <= 1441",
        ),
        ("cli.py", "        if Path(name).exists():\n", "        if False:\n"),
        ("harness.py", "and 0 < minutes <= MAX_MINUTES", "and 0 < minutes"),
        (
            "harness.py",
            "deadline is not None and time.monotonic() >= deadline",
            "False",
        ),
        ("harness.py", "if chosen is None or name in chosen:", "if True:"),
        (
            "harness.py",
            "{**self.manifest, **(manifest or {})}",
            "{**(manifest or {}), **self.manifest}",
        ),
        (
            "harness.py",
            'if self._stopped and failed is not None and failed.issues == ("aborted",):',
            "if False:",
        ),
        (
            "exploration.py",
            "            if progress is not None:\n                progress(len(candidates))\n",
            "",
        ),
        # A v3 record or explore.json may take 128 MiB, a v1 record 96
        # MiB (#74).
        (
            "exploration.py",
            "RECORD_LIMIT = 128 * 1024 * 1024",
            "RECORD_LIMIT = 96 * 1024 * 1024",
        ),
        (
            "reporting.py",
            'if len(data) > V1_RECORD_LIMIT and document.get("apiVersion") != V3:',
            'if len(data) > RECORD_LIMIT and document.get("apiVersion") != V3:',
        ),
        # A v3 treatment that ended on an unhandled fault after every rule
        # applied is evaluated and failed; v1 leaves it out (#79).
        (
            "engine.py",
            "return len(applied) == len(run.design.faults)",
            "return False",
        ),
        (
            "engine.py",
            "return len(applied) == len(run.design.faults)",
            "return True",
        ),
        (
            "engine.py",
            "    if run.api_version == V3 and (\n",
            "    if (\n",
        ),
        (
            "engine.py",
            "rows = [row for row in self.results if _evaluable(row, self)]",
            "rows = [row for row in self.results if _evaluable(row, self)"
            ' and row.issues != ("unhandled",)]',
        ),
        (
            "reporting.py",
            "complete = [r for run in runs for r in run.results if _evaluable(r, run)]",
            "complete = [r for run in runs for r in run.results if _evaluable(r, run)"
            ' and r.issues != ("unhandled",)]',
        ),
        (
            "reporting.py",
            "                if _evaluable(row, run):",
            '                if _evaluable(row, run) and row.issues != ("unhandled",):',
        ),
        (
            "adapters/pytest_plugin.py",
            '+ name.partition(\n        "["\n    )[0]',
            "+ name",
        ),
        # Late requests (#80): a late rule ends its call as a timeout and keeps
        # the request, which completes once as that call before the calls-th
        # later call, once the clock reached its time, or at a settle; readers
        # hold a record to the same rules.
        (
            "engine.py",
            '                        if f.kind in ("defer", "late", "redeliver")\n',
            '                        if f.kind in ("defer", "redeliver")\n',
        ),
        ("engine.py", '        self._exposed(item.injection, "applied")\n', ""),
        (
            "engine.py",
            "                if item.remaining == 0:",
            "                if item.remaining < 0:",
        ),
        (
            "engine.py",
            "elif item.due is not None and item.due <= clock:",
            "elif item.due is not None and item.due < clock:",
        ),
        (
            "engine.py",
            "token = self._executing.set(item.call)",
            "token = self._executing.set(0)",
        ),
        (
            "engine.py",
            '                        raise self._signal("timeout")\n',
            '                        raise self._signal("late")\n',
        ),
        (
            "engine.py",
            "                                f.calls,\n",
            "                                1,\n",
        ),
        (
            "engine.py",
            "None if f.ms is None else self._schedule.clock + f.ms,",
            "None if f.ms is None else self._schedule.clock + f.ms + 1,",
        ),
        (
            "engine.py",
            "            if result.committed is None:\n"
            '                self._emit("unknown", item.name, item.agent, call=item.call)',
            "            if False:\n"
            '                self._emit("unknown", item.name, item.agent, call=item.call)',
        ),
        (
            "engine.py",
            "await self._complete(self._held.pop(0))",
            "await self._complete(self._held.pop())",
        ),
        (
            "engine.py",
            "        if self._held:\n            # The late requests due",
            "        self._transitions(self._schedule.entering())\n"
            "        if self._held:\n            # The late requests due",
        ),
        (
            "reporting.py",
            "                if left == 1 or (at is not None and at <= admission):",
            "                if left == 1:",
        ),
        (
            "reporting.py",
            "                if left == 1 or (at is not None and at <= admission):",
            "                if at is not None and at <= admission:",
        ),
        (
            "reporting.py",
            "if group != group_held and not (admitted and group == group_due):",
            "if group != group_held and not admitted:",
        ),
        (
            "reporting.py",
            '        if (exposure == "applied") != (c in finished):',
            "        if False:",
        ),
        ("reporting.py", "                or event.rule != entry[0] + 1\n", ""),
        (
            "reporting.py",
            "            del held[event.call]\n",
            "            held[event.call] = (entry[0], 2049, None)\n",
        ),
        (
            "reporting.py",
            "            or (\n"
            "                fact.anchor >= ends.get(fact.call, 2049)\n"
            "                and not start <= fact.anchor < stop\n"
            "            )",
            "            or fact.anchor >= ends.get(fact.call, 2049)",
        ),
        (
            "reporting.py",
            '    "late": ("applied", "ineffective"),\n',
            '    "late": ("applied", "ineffective", "unknown"),\n',
        ),
        ("reporting.py", '                    and fault.kind != "late"\n', ""),
        (
            "model.py",
            '            if f.kind == "late" and f.ms is not None and not domains:',
            "            if False:",
        ),
        (
            "model.py",
            '        elif "calls" in obj:\n            raise ValueError("Only late takes calls")',
            '        elif False:\n            raise ValueError("Only late takes calls")',
        ),
        (
            "model.py",
            'if obj["apiVersion"] != V3 and any(f.kind == "late" for f in faults):',
            "if False:",
        ),
        (
            "model.py",
            '            if f.kind == "late" and cap != "write":',
            "            if False:",
        ),
        (
            "exploration.py",
            '        if self.kind in ("response_loss", "late", "redeliver"):',
            '        if self.kind in ("response_loss", "redeliver"):',
        ),
        (
            "exploration.py",
            '    if fault.calls is not None:\n        exact["calls"] = fault.calls\n',
            "",
        ),
        (
            "reporting.py",
            'hint = "; call settle() before measuring" if f.kind == "late" else ""',
            'hint = ""',
        ),
        (
            "harness.py",
            "                await session.settle()\n                metrics: dict[str, int] = {}",
            "                metrics: dict[str, int] = {}",
        ),
        (
            "scenarios.py",
            'resolved = state == "paid" or await issue()',
            'resolved = state == "paid"',
        ),
        # Virtual time for gather members (#81): members sleep on the arm's
        # clock until every member waits, the earliest wake-up goes first, a
        # delay at a concurrent call sleeps without the lock, and readers hold
        # a sleeping call to its wake-up and the injections it owes.
        (
            "engine.py",
            "member = min(awake, key=self._sleeping.__getitem__)",
            "member = max(awake, key=self._sleeping.__getitem__)",
        ),
        (
            "engine.py",
            "        self._order += 1\n        return target, self._order",
            "        self._order += 1\n        return target, -self._order",
        ),
        (
            "engine.py",
            "elif awake := [m for m in self._sleeping if not self._turns[m].done()]:",
            "elif awake := list(self._sleeping):",
        ),
        (
            "engine.py",
            "            wake, _ = self._sleeping.pop(member)\n            self._advance(wake)\n",
            "            wake, _ = self._sleeping.pop(member)\n",
        ),
        (
            "engine.py",
            "(w := g.earliest()) is not None and w < target for g in self._groups",
            "(w := g.earliest()) is not None and w < 0 for g in self._groups",
        ),
        (
            "engine.py",
            "        target = self._schedule.clock + ms\n        if target > CLOCK_LIMIT:\n            self.stop()\n        self._order += 1",
            "        target = self._schedule.clock + ms\n        self._order += 1",
        ),
        (
            "engine.py",
            "        if self._waits > WAIT_LIMIT:",
            "        if self._waits > WAIT_LIMIT + 1:",
        ),
        (
            "engine.py",
            "if member is not None and self._plan.timed and not spawned:",
            "if member is not None and not spawned:",
        ),
        (
            "engine.py",
            "if member is not None and self._plan.timed and not spawned:",
            "if member is not None and self._plan.timed:",
        ),
        (
            "engine.py",
            "                or spawned\n                or any(not t.done() for t in self._members)",
            "                or spawned",
        ),
        (
            "engine.py",
            "if self._plan.timed and facts.concurrent and member:",
            "if False and member:",
        ),
        (
            "engine.py",
            "        wake = self._wakeup(ms)\n        self._lock.release()",
            "        wake = self._wakeup(0)\n        self._lock.release()",
        ),
        (
            "engine.py",
            "        return min((w for w, _ in self._sleeping.values()), default=None)",
            "        return None",
        ),
        (
            "engine.py",
            "return min((w for w, _ in self._sleeping.values()), default=None)",
            "return max((w for w, _ in self._sleeping.values()), default=None)",
        ),
        (
            "reporting.py",
            "            if (event.time or 0) < wake:\n",
            "            if False:\n",
        ),
        (
            "reporting.py",
            '            if pending or (owes and event.kind != "inject"):',
            "            if pending:",
        ),
        (
            "reporting.py",
            "                current, pending = own, owes",
            "                current, pending = own, []",
        ),
        (
            "reporting.py",
            'if timed and fault.kind == "delay" and source.gather:',
            'if timed and fault.kind == "delay":',
        ),
        (
            "reporting.py",
            "                pending.clear()\n                deferred.add(source.seq)\n",
            "                pending.clear()\n",
        ),
        # #106: a deferral releases the lock only while another member of its
        # gather is unfinished, and a reader refuses one applied elsewhere.
        (
            "engine.py",
            "if member is None or not deferrals or member[0].alone(member[1]):",
            "if member is None or not deferrals:",
        ),
        (
            "engine.py",
            'return all(s == "done" for i, s in enumerate(self.state) if i != member)',
            'return all(s != "running" for i, s in enumerate(self.state) if i != member)',
        ),
        (
            "reporting.py",
            'if event.exposure == "applied" and not source.gather:',
            'if event.exposure == "unknown" and not source.gather:',
        ),
        (
            "reporting.py",
            "                parked[source.seq] = (wake, pending[:])\n",
            "                parked[source.seq] = (wake, [])\n",
        ),
        (
            "reporting.py",
            "if ((floor is not None and floor > CLOCK_LIMIT) or beyond) and",
            "if (floor is not None and floor > CLOCK_LIMIT) and",
        ),
        (
            "reporting.py",
            "        bool(pending) or owed is not None or bool(queue) or bool(before) or owing\n",
            "        bool(pending) or owed is not None or bool(queue) or bool(before)\n",
        ),
        # A signal that ends the arm does not excuse a sleeping call's owed
        # injections: its gather waits for it (R-GATHER-4).
        (
            "reporting.py",
            'if owing and row.issues == ("unhandled",):',
            'if owing and row.issues == ("unhandled-",):',
        ),
        # Windows refuses to replace a file that another process holds for a
        # moment; each replace waits out such a hold before it gives up.
        (
            "reporting.py",
            "            if not windows or wait is None:\n",
            "            if True:\n",
        ),
        (
            "scenarios.py",
            "            if fixed and token != current:",
            "            if fixed and token < 0:",
        ),
        (
            "scenarios.py",
            '            if holder not in ("", name) and until > now:',
            '            if holder not in ("", name) and until > now - 5000:',
        ),
        # Redelivery (#82, ADR 0066): a redeliver rule runs the write's action a
        # second time after the call's other effects, records both deliveries
        # in order and the loss after the last; readers allow the second effect
        # only right after the first and only when the redelivery applied.
        (
            "engine.py",
            "                    if again is not None\n",
            "                    if False\n",
        ),
        (
            "engine.py",
            '        elif copy.committed:\n            self._emit("commit", name, agent, call=call)\n',
            "        elif copy.committed:\n",
        ),
        (
            "engine.py",
            "            facts.committed = True\n\n    def instrument(",
            "            pass\n\n    def instrument(",
        ),
        ("engine.py", "        if copy.committed is None:\n", "        if False:\n"),
        (
            "engine.py",
            '        self._exposed(injection, "applied")\n        try:\n            copy = await action()\n',
            "        try:\n            copy = await action()\n",
        ),
        (
            "engine.py",
            '                        if f.kind in ("defer", "late", "redeliver")\n',
            '                        if f.kind in ("defer", "late")\n',
        ),
        (
            "engine.py",
            'f.kind not in ("delay", "defer", "redeliver"),',
            'f.kind not in ("delay", "defer"),',
        ),
        (
            "engine.py",
            "        except Exception:\n            self._guard()\n            return None\n",
            "        except Exception:\n            raise\n",
        ),
        (
            "engine.py",
            '            raise self._fail(\n                TypeError(\n                    f"The action for write {name!r} must return Receipt(value, "\n                    "committed), each time it is delivered"',
            '            return None\n            raise self._fail(\n                TypeError(\n                    f"The action for write {name!r} must return Receipt(value, "\n                    "committed), each time it is delivered"',
        ),
        (
            "engine.py",
            '                if copy is not None:\n                    self._redelivered(name, agent, call, copy, facts)\n                if facts.committed:\n                    # The reply is lost after the last delivery when one\n                    # committed.\n                    lost = self._schedule.lost(rules)\n                    if lost is not None:\n                        self._schedule.hits[lost] += 1\n                        self._emit(\n                            "inject",\n                            "response_loss",\n                            agent,\n                            lost + 1,\n                            call,\n                            True,\n                            "applied",\n                        )\n                        raise self._signal("response_loss")\n',
            '                if facts.committed:\n                    # The reply is lost after the last delivery when one\n                    # committed.\n                    lost = self._schedule.lost(rules)\n                    if lost is not None:\n                        self._schedule.hits[lost] += 1\n                        self._emit(\n                            "inject",\n                            "response_loss",\n                            agent,\n                            lost + 1,\n                            call,\n                            True,\n                            "applied",\n                        )\n                        raise self._signal("response_loss")\n                if copy is not None:\n                    self._redelivered(name, agent, call, copy, facts)\n',
        ),
        (
            "reporting.py",
            'redelivery = event.kind in ("commit", "unknown") and event.call == second',
            "redelivery = False",
        ),
        (
            "reporting.py",
            'if redelivery and again[event.call] != "applied":',
            "if False:",
        ),
        (
            "reporting.py",
            '        redelivery = event.kind in ("commit", "unknown") and event.call == second\n        second = 0\n',
            '        redelivery = event.kind in ("commit", "unknown") and event.call == second\n',
        ),
        (
            "reporting.py",
            "            if event.call in again and not redelivery:",
            "            if event.call in again:",
        ),
        (
            "reporting.py",
            '                and again.get(source.seq) == "applied"\n',
            "                and False\n",
        ),
        (
            "reporting.py",
            '                and fault.kind != "response_loss"\n                and again.get',
            "                and again.get",
        ),
        (
            "reporting.py",
            '    "redeliver": ("applied", "ineffective"),',
            '    "redeliver": ("applied", "ineffective", "unknown"),',
        ),
        ("reporting.py", '    "redeliver": False,\n', ""),
        (
            "reporting.py",
            "            and not redelivery\n        ):\n",
            "        ):\n",
        ),
        (
            "reporting.py",
            "or (event.call not in eligible and not redelivery)",
            "or event.call not in eligible",
        ),
        (
            "reporting.py",
            '_PHASES[_choice(obj["phase"], tuple(_PHASES))] if "phase" in obj else None',
            "None",
        ),
        # Same-site placement (#82, ADR 0066): after a candidate whose last
        # fault continued its call in every arm, the search offers that call
        # again, only to effects of a later phase.
        ("exploration.py", "            and not injections[-1].stop\n", ""),
        (
            "exploration.py",
            '            and (timed or injections[-1].name != "delay")\n',
            "",
        ),
        (
            "exploration.py",
            "                        and PHASES.index(e.phase) <= PHASES.index(site.phase)",
            "                        and PHASES.index(e.phase) < PHASES.index(site.phase)",
        ),
        (
            "exploration.py",
            "                all(f.committed for _, f in kept),\n",
            "                True,\n",
        ),
        (
            "exploration.py",
            '        if self.kind in ("response_loss", "late", "redeliver"):',
            '        if self.kind in ("response_loss", "late"):',
        ),
        (
            "exploration.py",
            "    phases = stated.kinds if stated is not None else None\n",
            "    phases = None\n",
        ),
        ("exploration.py", "                    phase=phase(f.kind),\n", ""),
        (
            "exploration.py",
            "    if same and (only := same[0]) is not None and None not in same:\n",
            "    if same and (only := same[0]) is not None:\n",
        ),
        (
            "model.py",
            'if obj["apiVersion"] != V3 and any(f.kind == "redeliver" for f in faults):',
            "if False:",
        ),
        # Redeliver binds to one write in v3, in dispatch; the delivery
        # target's host registers lost_key with every command.
        (
            "model.py",
            '            if f.kind == "redeliver" and cap != "write":',
            "            if False:",
        ),
        (
            "model.py",
            'if shared == "admit" or (a.kind in BUILT_INS and a.kind != "redeliver"):',
            'if shared == "admit" or a.kind in BUILT_INS:',
        ),
        (
            "model.py",
            'if kind in ("replace", "late", "redeliver"):',
            'if kind in ("replace", "late"):',
        ),
        (
            "model.py",
            '            if f.kind in ("response_loss", "late", "redeliver")\n',
            '            if f.kind in ("response_loss", "late")\n',
        ),
        (
            "cli.py",
            "    hosted = kinds(target) if isinstance(target, str) else {}\n",
            "    hosted = {}\n",
        ),
        (
            "cli.py",
            "                    stop=stop,\n                    interventions=hosted,\n                    manifest=manifest,\n                ),\n",
            "                    stop=stop,\n                    manifest=manifest,\n                ),\n",
        ),
        (
            "scenarios.py",
            "        key = None if attempt in lost else order\n",
            "        key = order\n",
        ),
        (
            "scenarios.py",
            "        duplicate = order in orders if fixed else key is not None and key in keys\n",
            "        duplicate = key is not None and key in keys\n",
        ),
        # Parallel tool calls run as a gather (#83).
        (
            "engine.py",
            '            ("count", count, 256),\n',
            '            ("count", count, 257),\n',
        ),
        (
            "engine.py",
            '            low = 1 if name == "count" else 0\n',
            "            low = 0\n",
        ),
        (
            "engine.py",
            "            if not isinstance(value, int) or isinstance(value, bool):\n"
            '                raise self.defect(TypeError(f"A tool call\'s {name} is an integer"))',
            "            if not isinstance(value, int):\n"
            '                raise self.defect(TypeError(f"A tool call\'s {name} is an integer"))',
        ),
        (
            "engine.py",
            "        if count == 1 or session._member.get() is not None:\n            return await work()",
            "        if count == 1:\n            return await work()",
        ),
        (
            "engine.py",
            "            batch.positions = {index: n for n, index in enumerate(order)}",
            "            batch.positions = {index: len(order) - 1 - n for n, index in enumerate(order)}",
        ),
        (
            "engine.py",
            "        if len(order) > 1:\n            batch.group = _Group(",
            "        if len(order) > 2:\n            batch.group = _Group(",
        ),
        (
            "engine.py",
            "        elif batch.count != count:\n            raise self.defect(",
            "        elif False:\n            raise self.defect(",
        ),
        (
            "engine.py",
            "        if index in batch.arrived:\n            raise self.defect(",
            "        if False:\n            raise self.defect(",
        ),
        (
            "engine.py",
            "            token = session._member.set((group, batch.positions[index]))",
            "            token = session._member.set(None)",
        ),
        (
            "engine.py",
            "                batch.arrived.discard(index)\n",
            "                pass\n",
        ),
        (
            "engine.py",
            "            if batch.started:\n                self._finish(turn, batch, index)\n            else:",
            "            if False:\n                self._finish(turn, batch, index)\n            else:",
        ),
        (
            "engine.py",
            "                if not batch.arrived and self._batches.get(turn) is batch:\n"
            "                    del self._batches[turn]",
            "                if False:\n                    del self._batches[turn]",
        ),
        (
            "engine.py",
            "            if self._batches.get(turn) is batch:\n"
            "                del self._batches[turn]\n\n    def defect",
            "            if False:\n                del self._batches[turn]\n\n    def defect",
        ),
        (
            "scenarios.py",
            "    def call(actor: int) -> Callable[[], Awaitable[None]]:\n"
            '        async def level() -> int:\n            return ledger["stock"]\n\n'
            "        async def hold() -> Receipt[bool]:\n"
            '            if fixed and ledger["stock"] <= 0:',
            "    def call(actor: int) -> Callable[[], Awaitable[None]]:\n"
            '        async def level() -> int:\n            return ledger["stock"]\n\n'
            "        async def hold() -> Receipt[bool]:\n"
            '            if fixed and ledger["stock"] < 0:',
        ),
        (
            "scenarios.py",
            "        asyncio.create_task(port.member(turn, index, len(calls), call))",
            "        asyncio.create_task(port.member(turn, 0, 1, call))",
        ),
        # A tools/list result given as every page in order (#84 slice C),
        # caught by test_mcp.py and mcp-tools.json's paging cases.
        (
            "adapters/mcp.py",
            "if cursor is not None and n == len(pages):",
            "if cursor is not None and n > len(pages):",
        ),
        ("adapters/mcp.py", "if cursor is None and n < len(pages):", "if False:"),
        (
            "adapters/mcp.py",
            "pages = stated if items and len(stated) == len(items) else [(None, items)]",
            "pages = stated if stated else [(None, items)]",
        ),
        (
            "adapters/mcp.py",
            'return (cursor if cursor is not None else getattr(page, "nextCursor", None)), (',
            "return cursor, (",
        ),
        # A replacement that changed nothing (ADR 0073): the replace is
        # ineffective and does not end its call, its deferrals do not wait
        # again, v1 refuses it, and readers hold stop to the exposure.
        (
            "engine.py",
            "                        except Unchanged:\n"
            "                            if self._plan.api_version != V3:\n"
            "                                raise self._fail(\n"
            '                                    ValueError(f"Unchanged needs apiVersion {V3}")\n'
            "                                ) from None\n",
            "",
        ),
        (
            "engine.py",
            "                            if self._plan.api_version != V3:\n"
            "                                raise self._fail(\n"
            '                                    ValueError(f"Unchanged needs apiVersion',
            "                            if False:\n"
            "                                raise self._fail(\n"
            '                                    ValueError(f"Unchanged needs apiVersion',
        ),
        (
            "engine.py",
            'self._events[injection], stop=False, exposure="ineffective"',
            'self._events[injection], stop=False, exposure="applied"',
        ),
        (
            "engine.py",
            'self._events[injection], stop=False, exposure="ineffective"',
            'self._events[injection], stop=True, exposure="ineffective"',
        ),
        ("engine.py", "deferrals.clear()", "pass"),
        (
            "reporting.py",
            '                    fault.kind == "replace"\n'
            '                    and event.stop != (event.exposure == "applied")',
            "                    False",
        ),
        (
            "reporting.py",
            '"replace": ("applied", "ineffective"),',
            '"replace": ("applied",),',
        ),
        *search_cases,
        # Predeclared campaigns (#88): fixed, independent, no exclusions,
        # with a unique, ordered set of cells and aliases rather than payloads.
        ("_campaign.py", 'or plan["sampling"] != "independent"', ""),
        ("_campaign.py", 'or plan["stopping"] != "fixed"', ""),
        ("_campaign.py", 'or plan["exclusions"] != "none"', ""),
        ("_campaign.py", "[A-Za-z0-9._-]{0,63}", "[A-Za-z0-9 ._-]{0,63}"),
        ("_campaign.py", '._-]{0,63}", value', '._-]{0,63}", value.rstrip()'),
        ("_campaign.py", "1 <= len(raw) <= 100000", "len(raw) <= 100000"),
        ("_campaign.py", "if identity in identities:", "if False:"),
        (
            "_campaign.py",
            'integer(fields["seed"], 0, 1000000),',
            'integer(fields["seed"], 0, 1000001),',
        ),
        ("_campaign.py", "design.seed + index * replicates", "design.seed + index"),
        # A draw is not a task. Bind each record to the planned work, not
        # just to the other records the caller chose to supply.
        (
            "_campaign.py",
            'task = run.manifest.get("task", "")',
            'task = next((c.task for c in plan.cells if c.seed == run.design.seed), "")',
        ),
        *(
            (
                "_campaign.py",
                "if run.manifest.get(key) != value",
                f'if key != "{key}" and run.manifest.get(key) != value',
            )
            for key in ("campaign", "revision", "system", "dataset")
        ),
        ("_campaign.py", "_definition(run.design) != plan.definition", "False"),
        ("_campaign.py", '"excluded" in run.manifest or ', ""),
        ("_campaign.py", "if run.api_version != V3:", "if False:"),
        (
            "_campaign.py",
            '    output = directory / "campaign.json"\n    if not output.exists():',
            '    output = directory / "campaign.json"\n    if True:',
        ),
        ("_campaign.py", "if len(observed) != len(plan.cells):", "if False:"),
        ("_campaign.py", "if digest in receipts:", "if False:"),
        ("_campaign.py", "if cell in observed:", "if False:"),
        ("_campaign.py", 'if row.outcome != "Passed":', "if False:"),
        ("_campaign.py", "if not _evaluable(row, run):", "if False:"),
        ("_campaign.py", "run.design.seed % 10000", "run.design.seed"),
        (
            "_campaign.py",
            "key = (task, replicate, trial)",
            'key = (integer(fields["seed"], 0, 1000000), replicate, trial)',
        ),
        ("_campaign.py", 'violation |= row.outcome == "Failed"', "pass"),
        ("_campaign.py", 'observed[cell] == "Failed"', "False"),
        (
            "_campaign.py",
            "for cell in plan.cells\n",
            "for cell in sorted(plan.cells)\n",
        ),
        ("reporting.py", 'if output != "campaign" and ', "if False and "),
        ("reporting.py", '        ("changes.xml", "changes.xml", "any"),\n', ""),
        # The canonical v3 bytes (#95, ADR 0080): escaping, the order of data keys,
        # apiVersion first, manifest last and numbers.
        (
            "_encoding.py",
            'item, ensure_ascii=True, separators=(",", ":"), allow_nan=False',
            'item, ensure_ascii=False, separators=(",", ":"), allow_nan=False',
        ),
        (
            "_encoding.py",
            'keys = sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))',
            "keys = sorted(value)",
        ),
        (
            "_encoding.py",
            'keys.insert(0, "apiVersion")',
            'keys.append("apiVersion")',
        ),
        ("_encoding.py", 'keys.append("manifest")', 'keys.insert(0, "manifest")'),
        ("_encoding.py", "return _number(item)", "return repr(item)"),
        # A moved finding keeps changes.schema.json's place and field order.
        ("_encoding.py", "new persisting moved masked", "new persisting masked"),
        (
            "_encoding.py",
            '"earlier": "finding faults",\n',
            "",
        ),
        # A recorded script keeps experiment.schema.json's field order.
        (
            "_encoding.py",
            '    "script": "operation control treatment",\n',
            "",
        ),
        *(python for _, python, _ in SHARED),
        *DISTILL_PYTHON,
        *SEARCH_PYTHON,
        *EFFECT_PYTHON,
    ]
    tests = [
        str(ROOT / "python/tests" / f"test_{name}.py")
        for name in (
            "refund",
            "sim",
            "semantic_policy",
            "semantic_authority",
            "evidence",
            "attempts",
            "phases",
            "port",
            "boundary",
            "facts",
            "sampling",
            "outage",
            "campaign",
            "profiles",
            "statistics",
            "oracle",
            "search_oracle",
            "harness",
            "compare_search",
            "registered",
            "goals",
            "escapes",
            "tools",
            "sync",
            "sync_http",
            "latched",
            "cancellation",
            "claims",
            "arguments",
            "privacy",
            "host",
            "budgets",
            "reconciled",
            "late",
            "concurrent",
            "redeliver",
            "parallel",
            "mcp",
            "unchanged",
            "distill",
            "distill_corpus",
            "encoding",
            "sarif",
            "migrate",
        )
    ]

    def caught(result):
        return _pytest_outcome(result)[0] == "caught"

    @contextmanager
    def worker() -> Iterator[Callable[[Any], Any]]:
        with TemporaryDirectory() as scratch:
            package = Path(scratch) / "perturb"
            shutil.copytree(
                ROOT / "python/perturb",
                package,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            shutil.copy(ROOT / "conformance/loopback.py", scratch)
            # test_oracle.py checks the scripts against the reference interpreter,
            # which it imports as conformance.oracle from the working folder.
            (Path(scratch) / "conformance").mkdir()
            shutil.copy(ROOT / "conformance/oracle.py", Path(scratch) / "conformance")

            def verify(*options, selected=tests):
                return subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        *PYTEST,
                        *options,
                        *selected,
                    ],
                    cwd=scratch,
                    env={**os.environ, "PYTHONPATH": scratch},
                    capture_output=True,
                    # The whole suite takes 32 s alone on a workstation and ran
                    # past 90 s on a Windows runner with four of them side by
                    # side; a hanging test still prints its stacks after 60 s.
                    timeout=300,
                )

            def verify_search(*options):
                # A stop that a running candidate saw once must still stop the
                # search; its test runs serially too, so "parallel" misses it.
                return verify(
                    *options,
                    "-k",
                    "parallel or stop_seen_once",
                    selected=[
                        str(ROOT / "python/tests/test_explore.py"),
                        str(ROOT / "python/tests/test_harness.py"),
                    ],
                )

            def verify_readers(*options):
                return verify(
                    *options,
                    selected=[
                        *tests,
                        str(ROOT / "python/tests/test_invalid_inputs.py"),
                    ],
                )

            baseline = verify_readers()
            assert baseline.returncode == 0, baseline.stdout
            baseline = verify_search()
            assert baseline.returncode == 0, baseline.stdout

            def trial(case):
                file, old, new = case
                path = package / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                run = (
                    verify_search
                    if case in search_cases
                    else verify_readers
                    if case in reader_cases
                    else verify
                )
                result = _caught(run, caught)
                kind, failed = _pytest_outcome(result)
                assert kind == "caught", (kind, old, result.stdout[-6000:])
                path.write_text(content, encoding="utf-8")
                return old, failed

            yield trial

    _mutate("Python", cases, worker)
    check_approval_python()
    check_retrieval_python()


# A2A tasks that fail after the work (#39, slice A). The adapter's tests need httpx
# and Agent Framework, so conformance/adapters.py runs these in the agents
# environment; check_dotnet holds the C# half.
A2A = [
    ('    return phased("response", mark)', "    return mark"),
    ('    return "continue"', '    return "fail"'),
    ("ids = _remote(response) if flight.sent else None", "ids = _remote(response)"),
    (
        "self._session.expose(*flight.after, False)\n                raise",
        "self._session.expose(*flight.after, True)\n                raise",
    ),
    (
        "self._session.expose(*flight.after, False)\n            return response",
        "self._session.expose(*flight.after, True)\n            return response",
    ),
    ("task = task or _id(part.get(field))", "task = task or None"),
    (
        'bodies = _events(text) if media == "text/event-stream" else [text]',
        'bodies = _events(text) if media == "text/plain" else [text]',
    ),
    (
        "                parse_int=_number,\n",
        "",
    ),
    (
        "isinstance(value, str) and value and _scalars(value)",
        "isinstance(value, str) and value",
    ),
    ("if not _writable(body):", "if not _writable({}):"),
    # Task methods that agree with the failed task (#39, slice C).
    (
        '                self._tasks[endpoint, result["task"]["id"]] = result["task"]\n'
        "                return cast(Resp, reply)",
        "                return cast(Resp, reply)",
    ),
    (
        '        self._tasks[endpoint, result["task"]["id"]] = result["task"]\n'
        "        self._session.expose(*flight.after, True)",
        "        self._session.expose(*flight.after, True)",
    ),
    (
        "task = self._tasks.get((endpoint, task_id))",
        "task = {k[1]: v for k, v in self._tasks.items()}.get(task_id)",
    ),
    (
        '_TASK_METHODS = frozenset({"GetTask", "CancelTask", "SubscribeToTask"})',
        '_TASK_METHODS = frozenset({"GetTask", "SubscribeToTask"})',
    ),
    ('if k != "history" or history != 0', "if True"),
    ("0 <= history < 2**31", "history < 2**31"),
    ("0 <= history < 2**31", "0 <= history <= 2**31"),
    ("type(history) is int", "isinstance(history, int)"),
    ('"code": -32002', '"code": -32001'),
    (
        "f\"Task {task['id']} is in terminal state: {state}\"",
        "f\"Task {task['id']} is in terminal state: TASK_STATE_FAILED\"",
    ),
    (
        '        or "id" not in body\n        or not _writable(body)\n',
        '        or "id" not in body\n',
    ),
    (
        '        or method not in _TASK_METHODS\n        or "id" not in body\n',
        "        or method not in _TASK_METHODS\n",
    ),
    ("                object_pairs_hook=_object,\n", ""),
    ("host = _ipv4(host) or host", "host = host"),
    ('host = f"[{ipaddress.IPv6Address(host)}]"', 'host = f"[{host}]"'),
    ('        if "%" in host:\n            return None\n', ""),
    ("or not host or not host.isascii():", "or not host:"),
    (
        "            if endpoint is None:\n                raise ValueError(",
        "            if False:\n                raise ValueError(",
    ),
    (
        "    try:\n        parts = urlsplit(url)\n        port = parts.port\n"
        "    except ValueError:\n        return None\n",
        "    parts = urlsplit(url)\n    port = parts.port\n",
    ),
    ('plain = not any(c <= " " or c == "\\x7f" for c in url)', "plain = True"),
    # Tasks that a fault canceled or left waiting for input (#84, slice D).
    ("    _CANCELED: _after(_CANCELED),\n", ""),
    ('    _CANCELED: "TASK_STATE_CANCELED",', '    _CANCELED: "TASK_STATE_FAILED",'),
    (
        '    _INPUT: "TASK_STATE_INPUT_REQUIRED",\n}',
        '    _INPUT: "TASK_STATE_WORKING",\n}',
    ),
    ("        flight.state = kind\n", "        flight.state = _AFTER_COMMIT\n"),
    (
        'if method == "CancelTask" and task["status"]["state"] == _WAITING:',
        "if False:",
    ),
    (
        'moved = [*task["history"], task["status"]["message"]]',
        'moved = task["history"]',
    ),
    (
        'task = {**task, "status": {"state": _ENDED}, "history": moved}',
        'task = {**task, "status": {**task["status"], "state": _ENDED}, "history": moved}',
    ),
    ("                self._tasks[endpoint, task_id] = task\n", ""),
    ('elif method == "SubscribeToTask" and state == _WAITING:', "elif False:"),
    (
        'if method in ("SendStreamingMessage", "SubscribeToTask"):',
        'if method == "SendStreamingMessage":',
    ),
    ('_ENDED = "TASK_STATE_CANCELED"', '_ENDED = "TASK_STATE_FAILED"'),
    # A message that a late injection held goes after its call ended as a copy
    # (#105, ADR 0064), caught by the A2A wire vectors' fields.
    (
        "                    response = await (self._complete(request) if held else send())",
        "                    response = await send()",
    ),
]


# The proposal swap of the model HTTP adapter on JSON and streamed answers (#39,
# slice B), caught by the proposal tests through openai-python; HTTP_DOTNET holds
# the C# half.
HTTP = [
    # The negative control: the gate that refused a streamed proposal request.
    ("or type(stream) is not bool", "or stream is not False"),
    (
        '                stream = _fixture(payload.decode("utf-8")).get("stream", False)',
        '                stream = decode(payload.decode("utf-8")).get("stream", False)',
    ),
    (
        '            document = _fixture(body.decode("utf-8"))',
        '            document = _object(decode(body.decode("utf-8")))',
    ),
    ("            _read(blocks)\n", ""),
    # What both SDKs read alike.
    (
        "            if level > _DEPTH:\n                raise ValueError",
        "            if level > _DEPTH + 1:\n                raise ValueError",
    ),
    (
        '            item.encode("utf-8")',
        '            item.encode("utf-8", "surrogatepass")',
    ),
    ('    if len(text.lstrip("-")) > _DIGITS:', "    if len(text) > _DIGITS:"),
    ('    if value in (float("inf"), float("-inf")):', "    if value != value:"),
    ("            parse_constant=_constant,\n", ""),
    ("    if len(found) != len(pairs):", "    if len(found) < 0:"),
    (
        '        if done:\n            raise ValueError("Expected no data after [DONE]")',
        '        if done and not done:\n            raise ValueError("Expected no data after [DONE]")',
    ),
    (
        "    if type(value) is not int or not 0 <= value < 2**31:",
        "    if type(value) not in (int, float) or not 0 <= value < 2**31:",
    ),
    ("    if value is None and not required:", "    if value is None:"),
    # How the SDKs assemble a stream.
    (
        "                    if index != len(calls):",
        "                    if index < 0:",
    ),
    (
        "                    if call.names:\n",
        "                    if len(call.names) > 1:\n",
    ),
    (
        "                    if call.kind not in (None, kind):",
        "                    if call.kind is None and kind is None:",
    ),
    (
        '            if _position(choice.get("index")) != 0:',
        '            if _position(choice.get("index")) > 1:',
    ),
    ("    if not chosen:", "    if chosen and not chosen:"),
    (
        '            if _position(data.get("output_index"), True) != placed:',
        '            if _position(data.get("output_index"), True) < 0:',
    ),
    (
        '        if arguments is not None and not (added and arguments == ""):',
        "        if arguments is not None:",
    ),
    (
        "    if not all(call.function for call in calls.values()):",
        "    if not all(call.function or True for call in calls.values()):",
    ),
    ("        if len(set(call.names)) > 1:", "        if len(set(call.names)) > 2:"),
    (
        '            call.whole.append(data)\n            name = _text(data, "name")\n'
        "            if name is not None:\n                call.names.append(name)",
        "            call.whole.append(data)",
    ),
    # How the swap writes the substitute back.
    (
        "        if any(text != arguments for text in whole):",
        "        if any(text is None for text in whole):",
    ),
    (
        "        spread.append(text[: len(piece)])",
        "        spread.append(text[: len(piece) + 1])",
    ),
    (
        '        for holder in call.whole:\n            holder["arguments"] = function["arguments"]',
        '        for holder in call.whole[:1]:\n            holder["arguments"] = function["arguments"]',
    ),
]

# A response the API never writes ends the arm whatever the rewrite raises: the
# TypeError of an object where an index belongs once escaped, and the scenario
# that caught it passed the arm. Caught by the rewrite vectors' object-index.
REWRITE = [
    (
        "        except Exception as error:\n            if flight.proposal is not None:",
        "        except ValueError as error:\n            if flight.proposal is not None:",
    ),
    # A custom tool call and a legacy function call are calls too.
    (
        '_CALLS = frozenset({"function_call", "custom_tool_call"})',
        '_CALLS = frozenset({"function_call"})',
    ),
    ('            message.pop("function_call", None)\n', ""),
]

# The model and protocol faults of ADR 0068 (#84), caught by their rewrite
# vectors, the SDK reads, the statuses and their retry headers, and the
# exploration of a streamed answer.
MODEL_FAULTS = [
    ('    "forbidden": 403,', '    "forbidden": 500,'),
    (
        "if self._retry_after and fault.kind not in _FINAL",
        "if fault.kind not in _FINAL",
    ),
    (
        '{"retry-after": "0", "retry-after-ms": "1"}',
        '{"retry-after": "0", "retry-after-ms": "0"}',
    ),
    (
        '            named[0][1]["name"] = _UNKNOWN_TOOL',
        '            named[-1][1]["name"] = _UNKNOWN_TOOL',
    ),
    (
        "                if chosen.setdefault(index, key) == key:",
        "                if True:",
    ),
    (
        '            item["name"] = _UNKNOWN_TOOL\n            break\n',
        '            item["name"] = _UNKNOWN_TOOL\n',
    ),
    (
        "    other = str(len(json.loads(token))) if token.startswith('\"') else f'\"{token}\"'",
        "    other = str(len(token) - 2) if token.startswith('\"') else f'\"{token}\"'",
    ),
    ('            if after < end and text[after] == ":":', "            if False:"),
    (
        "            if level > _DEPTH:\n                return True",
        "            if level > _DEPTH + 1:\n                return True",
    ),
    (
        "            arguments, parse_constant=_constant, parse_int=str",
        "            arguments, parse_int=str",
    ),
    (
        '            calls.append(_copied(first, "id"))',
        "            calls.append(deepcopy(first))",
    ),
    # repeated_call: a later Responses request that answers a copy without
    # stating it states the copy before its first answer (ADR 0071).
    ('        if self._copies and flight.api == "responses":', "        if False:"),
    ("        original = call.removesuffix(_COPY)\n", "        original = call\n"),
    ("if call in stated or not any(", "if not any("),
    (
        'if original != call["call_id"] and original in ids and call not in found:',
        "if original in ids and call not in found:",
    ),
    ("restated.insert(at, dict(copy))", "restated.insert(0, dict(copy))"),
    (
        '        call: dict[str, Any] = {"index": state.top + 1}',
        '        call: dict[str, Any] = {"index": state.top}',
    ),
    (
        "        at = _done(blocks) if state.finish is None else state.finish",
        "        at = _done(blocks)",
    ),
    (
        '            block.data["sequence_number"] += 2',
        '            block.data["sequence_number"] += 1',
    ),
    (
        "zip(parts, _spread(texts, _REFUSAL), strict=True)",
        "zip(parts, [_REFUSAL] * len(texts), strict=True)",
    ),
    (
        '        if not "".join(texts):\n            continue\n        for delta, share',
        "        for delta, share",
    ),
    (
        '            data.pop("logprobs", None)\n        elif kind == "response.output_text.done":',
        '            pass\n        elif kind == "response.output_text.done":',
    ),
    ("blocks[: events[len(events) // 2]]", "blocks[: events[(len(events) + 1) // 2]]"),
    (
        '        "sequence_number": max(numbers) + 1 if numbers else 0,',
        '        "sequence_number": max(numbers) if numbers else 0,',
    ),
    (
        "        read(document)\n        return document",
        "        read(document)\n        return {}",
    ),
]

# What the MCP wire adapter reads alike in a request (#43), caught by the MCP
# wire cases; check_dotnet holds the C# half.
MCP = [
    ("if not _writable(message):", "if not _writable({}):"),
    # An MCP session that a fault lost stays lost (#39), caught by the MCP wire
    # cases and the focused lost-session tests.
    (
        "        if named is not None and named in self._lost:\n"
        "            # A session that a fault ended stays lost",
        "        if False:\n            # A session that a fault ended stays lost",
    ),
    ("                self._lost.add(named)", "                pass"),
    (
        "                        self._session.expose(*injection, False)\n",
        "                        self._session.expose(*injection, False)\n"
        "                        if named is not None and injection is flight.lost:\n"
        "                            self._lost.add(named)\n",
    ),
    (
        "    if len(values) != 1:\n        return None",
        "    if not values:\n        return None",
    ),
    ('value = bytes(values[0]).strip(b" \\t")', "value = bytes(values[0])"),
    ("if not value or any(", "if any("),
    ("byte < 0x21 or", "byte < 0x20 or"),
    ("or byte > 0x7E for", "or byte > 0x7F for"),
    ("if k.lower() == _SESSION_HEADER]", "if k == _SESSION_HEADER]"),
    (
        'else (endpoint, value.decode("ascii"))',
        'else (("", "", 0, ""), value.decode("ascii"))',
    ),
    ("host = _ipv4(host) or host", "host = host"),
    ('host = f"[{ipaddress.IPv6Address(host)}]"', 'host = f"[{host}]"'),
    ('        if "%" in host:\n            return None\n', ""),
    # rpc_error (#84 slice C) swaps the server's JSON-RPC result for an error,
    # caught by the MCP wire cases and the mcp client's own test.
    (
        "                for injection in (flight.lost, flight.erred):",
        "                for injection in (flight.lost,):",
    ),
    (
        "            if flight.erred is not None:\n"
        "                self._session.expose(*flight.erred, False)\n"
        "            if named is not None:",
        "            if named is not None:",
    ),
    ("            if flight.replaced:", "            if False:"),
    (
        '        if reply == "error":\n            return response, False\n        body = error',
        "        body = error",
    ),
    (
        "        if swapped is None:\n            return response, False\n        body = swapped",
        "        body = swapped if swapped is not None else error",
    ),
    (
        "        raise ValueError(f\"an answer of type {media or 'none'!r}\")",
        "        return response, False",
    ),
    (
        '            raise ValueError("the JSON answer is not a JSON-RPC response")',
        "            return response, False",
    ),
    (
        '        if reply == "error":\n            return None\n        kept',
        "        kept",
    ),
    (
        "        if reply is None:\n            continue",
        "        if reply is None:\n            return None",
    ),
    (
        '{"jsonrpc": "2.0", "id": rpc_id, "error"',
        '{"jsonrpc": "2.0", "id": None, "error"',
    ),
    ('kept.append("data: " + error)', 'kept.append("data:" + error)'),
    ("    if not _within(message, _DEPTH):\n        return None\n", ""),
    # A tool call that a late injection held goes after its call ended as a
    # copy, and a copy in a session that session_lost ended is answered 404
    # unsent (#105, ADR 0064), caught by the MCP wire vectors.
    (
        "                    response = await (self._complete(request) if held else send())",
        "                    response = await send()",
    ),
    (
        "        if named is not None and named in self._lost:\n"
        "            return cast(Resp, _library(request).Response(404, request=request))\n"
        "        copy = _detached(request)",
        "        copy = _detached(request)",
    ),
]

# The harness's Agent Framework driver, scripted model and model wiring (ADR
# 0037), caught by the harness tests in test_adapters.py; check_dotnet and
# CHAT_DOTNET hold the C# half. A tool the agent adds after discovery fails the
# arm, discovery reads each tool's description and schema, a tool result sent as
# a JSON string reads as the string, and a stage that leaves the model out
# passes its traffic through.
DRIVER = [
    ('if kind is None or kind == "call":', 'if kind == "call":'),
    (
        'wiring.offer(Tool(t.name, t.description or "", t.parameters()) for t in tools)',
        "wiring.offer(Tool(t.name) for t in tools)",
    ),
]
SCRIPTED = [("        if isinstance(value, str):\n            return value\n", "")]
# A tool that raised under the Agent Framework middleware (#51), caught by its
# own test in test_adapters.py, as tools.py's controls are by test_tools.py.
RAISED = [
    (
        "        return bool(after != before)\n    except Exception:\n        return None\n",
        "        return bool(after == before)\n    except Exception:\n        return None\n",
    ),
    (
        "    except Exception:\n        return None\n",
        "    except Exception:\n        return False\n",
    ),
]
MODEL_WIRING = [
    # While the harness discovers the agent there is no session to fault with:
    # the transport must be the inner one itself.
    ("    if not wiring.faulted(operation):\n        return inner\n", ""),
]

# The helpers that the MCP, A2A and HTTP adapters share (ADR 0051), each with
# one control, caught by the MCP and A2A adapter tests.
WIRE = [
    # What every runtime reads alike in a request and an answer.
    ("_DEPTH = 64", "_DEPTH = 65"),
    (
        '(await request.aread()).decode("utf-8", "surrogateescape"),',
        "(await request.aread()),",
    ),
    (
        "return body if _within(body, _DEPTH) else None",
        "return body if _within(body, _DEPTH + 1) else None",
    ),
    (
        "            parse_constant=_constant,\n            parse_int=_integer,",
        "            parse_int=_integer,",
    ),
    ("_DIGITS = 4300", "_DIGITS = 4301"),
    ("_UNWRITABLE if math.isinf(value) else value", "value"),
    ("return method if isinstance(method, str) else None", "return method"),
    # A repeated property: its last value counts, and the values it hides count
    # for depth and writing, as .NET reads them.
    (
        "            object_pairs_hook=_object,\n            parse_constant=_constant,\n",
        "            parse_constant=_constant,\n",
    ),
    (
        "children: Iterable[object] = _stated(item)",
        "children: Iterable[object] = item.values()",
    ),
    ("pending.extend(_stated(item))", "pending.extend(item.values())"),
    # An endpoint, computed as in C# and TypeScript (#44).
    (
        'return _remove_dot_segments("".join(out)).rstrip("/")',
        'return _remove_dot_segments("".join(out))',
    ),
    (
        'return _remove_dot_segments("".join(out)).rstrip("/")',
        'return "".join(out).rstrip("/")',
    ),
    ("if chr(byte) in _UNRESERVED:", "if False:"),
    (
        "out.append(path[i : i + 3].upper())",
        "out.append(path[i : i + 3])",
    ),
    (
        'out.append("".join(f"%{b:02X}" for b in c.encode("utf-8", "surrogatepass")))',
        "out.append(c)",
    ),
    (" or (base == 10 and len(digits) > 10)", ""),
    # The copy that completes a late write (#105, ADR 0064) drops the fields of
    # one connection and those that its Connection field names.
    (
        "        if name.lower() not in _HOP and name.lower() not in named",
        "        if name.lower() not in named",
    ),
    (
        "        if name.lower() not in _HOP and name.lower() not in named",
        "        if name.lower() not in _HOP",
    ),
    ("        token.strip().lower()\n", "        token.lower()\n"),
    # A write that raised after the server took it (#51): the adapter probes
    # once more, and a probe that fails too leaves the effect unknown.
    (
        "        return bool(after != before)\n    except Exception:\n        return None\n",
        "        return bool(after == before)\n    except Exception:\n        return None\n",
    ),
    (
        "    except Exception:\n        return None\n",
        "    except Exception:\n        return False\n",
    ),
    (
        "    except (ValueError, RecursionError):\n        return None",
        "    except ValueError:\n        return None",
    ),
    ('        text.encode("utf-8")', '        text.encode("utf-8", "surrogatepass")'),
    ("            pending.extend(item.keys())\n", ""),
]

# Parallel tool calls through Agent Framework (#83): the answers' middleware
# places each call of an answer and the tool middleware runs it as a member; the
# scripted model gives each call of one answer its own id.
GATHER = [
    ("            context.stream_result_hooks.append(place)", "            _ = place"),
    (
        '        place = self._answers.placed.pop(str(context.metadata.get("call_id")), None)',
        "        place = None",
    ),
    (
        "            self.placed[call] = (self._turn, index, len(calls))",
        "            self.placed[call] = (self._turn, 0, 1)",
    ),
    ("        self._turn += 1\n", ""),
    ("    wiring.gather()\n", ""),
]
SCRIPTED_GATHER = [
    ('"id": f"call_{offset + 1 + n}",', '"id": f"call_{offset + 1}",'),
    ('"call_id": f"call_{offset + 1 + n}",', '"call_id": f"call_{offset + 1}",'),
]

# Each Python adapter's controls, with the adapter tests that must catch them.
ADAPTER_CONTROLS = [
    ("adapters/a2a.py", "a2a or task_failed", A2A),
    (
        "adapters/mcp.py",
        "wire_faults_meet_mcp or a_lost_session or rpc_error_reaches",
        MCP,
    ),
    (
        "adapters/_wire.py",
        "a2a or task_failed or wire_faults_meet_mcp or a_lost_session",
        WIRE,
    ),
    ("adapters/transport.py", "proposal", HTTP),
    ("adapters/transport.py", "rewriting_faults", REWRITE),
    (
        "adapters/transport.py",
        "rewriting_faults or reads_each_model_response or native_sdk_errors"
        " or retried_statuses",
        MODEL_FAULTS,
    ),
    (
        "adapters/transport.py",
        "exploration_cuts",
        [
            (
                "_MODEL_OFFERS = _OFFERS | _MODEL_KINDS | _FINAL",
                "_MODEL_OFFERS = _OFFERS | _MODEL_KINDS",
            )
        ],
    ),
    # A cut the client never read (ADR 0072): reported only when the client
    # reads up to it or closes the body, never after the arm or while it stops,
    # and the effects before it at once.
    (
        "adapters/transport.py",
        "cut_is_applied_only or cut_closed_while or before_a_cut",
        [
            (
                "                port.try_expose(attempt, rule, applied)",
                "                port.expose(attempt, rule, applied)",
            ),
            (
                "            async def aclose(self) -> None:\n                report(False)",
                "            async def aclose(self) -> None:\n                pass",
            ),
            (
                "                report(True)\n                raise lib.RemoteProtocolError(",
                "                raise lib.RemoteProtocolError(",
            ),
            (
                "        for before in earlier:\n"
                "            self._session.expose(*before, False)\n",
                "",
            ),
            ("            if not reported:", "            if True:"),
        ],
    ),
    (
        "engine.py",
        "cut_is_applied_only or cut_closed_while",
        [
            (
                "        if self._closed:\n            return False\n"
                "        if self._aborted or _killed() or self._stop():",
                "        if self._aborted or _killed() or self._stop():",
            ),
            (
                "        if self._aborted or _killed() or self._stop():\n"
                "            return False\n        self.expose(attempt, rule, applied)",
                "        self.expose(attempt, rule, applied)",
            ),
        ],
    ),
    ("adapters/agent_framework.py", "harness", DRIVER),
    ("adapters/agent_framework.py", "middleware_keeps", RAISED),
    ("adapters/scripted.py", "harness", SCRIPTED),
    ("adapters/transport.py", "harness", MODEL_WIRING),
    ("adapters/agent_framework.py", "parallel_calls", GATHER),
    ("adapters/scripted.py", "parallel_calls", SCRIPTED_GATHER),
]


def check_adapters(python):
    """Each adapter control must fail the adapter's tests, run by ``python``, an
    interpreter with the agents' locked stack, against a mutated copy of the
    package that shadows the installed one."""
    cases = [
        (file, selected, old, new)
        for file, selected, controls in ADAPTER_CONTROLS
        for old, new in controls
    ]

    def caught(result):
        # 1 is pytest's exit code for failed tests, not for a collection error.
        return result.returncode == 1 and b" failed" in result.stdout

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            package = Path(scratch) / "perturb"
            shutil.copytree(
                ROOT / "python/perturb",
                package,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            shutil.copy(ROOT / "conformance/loopback.py", scratch)
            env = {**os.environ, "PYTHONPATH": scratch}
            found = subprocess.run(
                [python, "-B", "-c", "import perturb; print(perturb.__file__)"],
                cwd=scratch,
                env=env,
                capture_output=True,
                check=True,
            )
            # Resolved, because macOS reaches its temporary folders through a link.
            imported = Path(found.stdout.decode().strip()).resolve()
            assert imported.parent == package.resolve(), found.stdout

            def verify(selected, *options):
                return subprocess.run(
                    [
                        python,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        *PYTEST,
                        # Otherwise the root is the folder that holds both the
                        # scratch copy and the checkout, often the temporary
                        # folder, and collection fails when another process
                        # removes an entry.
                        "--rootdir",
                        str(ROOT / "integrations/agents"),
                        str(ROOT / "integrations/agents/test_adapters.py"),
                        "-k",
                        selected,
                        *options,
                    ],
                    cwd=scratch,
                    env=env,
                    capture_output=True,
                    timeout=300,
                )

            passing = set()

            def trial(case):
                file, selected, old, new = case
                if selected not in passing:
                    baseline = verify(selected)
                    assert baseline.returncode == 0, baseline.stdout
                    passing.add(selected)
                path = package / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                result = _caught(lambda *o: verify(selected, *o), caught)
                assert caught(result), (old, result.stdout)
                path.write_text(content, encoding="utf-8")
                return old

            yield trial

    _mutate("Python adapters", cases, worker)


# The C# half of HTTP, caught by the adapter tests through the OpenAI .NET SDK.
# There is none for a lone surrogate in a member name: System.Text.Json throws
# when it first reads the object's names.
HTTP_DOTNET = [
    (
        "Adapters/FaultHttpHandler.cs",
        "        response.Headers.TransferEncoding.Clear();\n        response.Headers.TransferEncodingChunked = null;\n",
        "",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "stream?.GetValueKind() is not (JsonValueKind.True or JsonValueKind.False))",
        "stream?.GetValueKind() is not JsonValueKind.False)",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "var fixture = ModelResponses.Fixture(ModelResponses.StrictUtf8.GetString(payload));",
        "var fixture = System.Text.Json.Nodes.JsonNode.Parse(payload)!.AsObject();",
    ),
    (
        "Adapters/ModelResponses.cs",
        "var fixture = Fixture(StrictUtf8.GetString(body));",
        "var fixture = Object(JsonNode.Parse(body, documentOptions: new() { AllowDuplicateProperties = false }));",
    ),
    (
        "Adapters/ModelResponses.cs",
        "                    Read(events);",
        "                    _ = events;",
    ),
    (
        "Adapters/ModelResponses.cs",
        "AllowDuplicateProperties = false, MaxDepth = Depth }",
        "AllowDuplicateProperties = false, MaxDepth = Depth + 1 }",
    ),
    (
        "Adapters/ModelResponses.cs",
        "Unicode(value.GetValue<string>());",
        "_ = value.GetValueKind();",
    ),
    # The number rule of Wire.cs (ADR 0051); A2AWireTests catch its other half.
    (
        "Adapters/Wire.cs",
        "? number.TrimStart('-').Length <= Digits",
        "? number.Length <= Digits",
    ),
    (
        "Adapters/ModelResponses.cs",
        'if (done) throw new FormatException("Expected no data after [DONE].");',
        'if (done && !done) throw new FormatException("Expected no data after [DONE].");',
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (node is null && !required) return 0;",
        "if (node is null) return 0;",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (index != calls.Count) throw",
        "if (index < 0) throw",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (call.Names.Count > 0) throw",
        "if (call.Names.Count > 1) throw",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (call.Kind is not null && call.Kind != kind)",
        "if (call.Kind is null && kind is null)",
    ),
    (
        "Adapters/ModelResponses.cs",
        'if (Position(choice["index"]) != 0) throw',
        'if (Position(choice["index"]) > 1) throw',
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (!chosen) throw",
        "if (chosen && !chosen) throw",
    ),
    (
        "Adapters/ModelResponses.cs",
        'if (Position(data["output_index"], required: true) != placed++)',
        'if (Position(data["output_index"], required: true) < 0 && placed++ < 0)',
    ),
    (
        "Adapters/ModelResponses.cs",
        "&& !(added && arguments.Length == 0)) call.Whole.Add(item);",
        "&& arguments.Length >= 0) call.Whole.Add(item);",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (calls.Values.Any(call => !call.Function)) throw",
        "if (calls.Values.Any(call => call is null)) throw",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (call.Names.Distinct(StringComparer.Ordinal).Count() > 1)",
        "if (call.Names.Distinct(StringComparer.Ordinal).Count() > 2)",
    ),
    (
        "Adapters/ModelResponses.cs",
        'if (Member(data, "name") is { } stated) done.Names.Add(stated);',
        '_ = Member(data, "name");',
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (whole.Exists(text => text != arguments))",
        "if (whole.Exists(text => text is null))",
    ),
    (
        "Adapters/ModelResponses.cs",
        "var part = Prefix(text, CodePoints(piece));",
        "var part = Prefix(text, CodePoints(piece) + 1);",
    ),
    (
        "Adapters/ModelResponses.cs",
        'foreach (var holder in call.Whole) holder["arguments"] = after;',
        'foreach (var holder in call.Whole.Take(1)) holder["arguments"] = after;',
    ),
    # The rewrite reads a body as Python's json.loads does (#55): an object or an
    # array where Python hashes a value ends the arm, an item's type included; a
    # repeated property keeps its last value; a lone surrogate survives reading
    # and writing; an index compares by value; nothing may follow the body. The
    # handler decodes as httpx does: deflate is the zlib format before raw
    # deflate, a coding it does not know stays, and a body that does not decode,
    # Brotli's InvalidOperationException included, reaches the client. It drops
    # a custom tool call and a legacy function call. The rewrite vectors and the
    # rewrite theories catch them. Without a control: RewriteAsync's filter of
    # every exception, as Rewrite turns each one that reading throws into a
    # FormatException and Canonical reads what Rewrite read.
    (
        "Adapters/ModelResponses.cs",
        'JsonObject or JsonArray => throw new FormatException("an object or array stands where the API writes a value"),',
        'JsonObject or JsonArray => "node " + node.ToJsonString(),',
    ),
    (
        "Adapters/ModelResponses.cs",
        "        Key(type);\n        return Text(type)",
        "        return Text(type)",
    ),
    (
        "Adapters/ModelResponses.cs",
        "members[name] = Value(ref reader);",
        "members.TryAdd(name, Value(ref reader));",
    ),
    (
        "Adapters/ModelResponses.cs",
        "return JsonValue.Create(Unescaped(ref reader));",
        "return JsonValue.Create(reader.GetString());",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (c is < ' ' or > '~')",
        "if (c is < ' ')",
    ),
    (
        "Adapters/ModelResponses.cs",
        "_ => Number(node.ToJsonString()),",
        '_ => "number " + node.ToJsonString(),',
    ),
    (
        "Adapters/ModelResponses.cs",
        "        // The reader refuses anything after the value.\n        reader.Read();\n",
        "",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "return Decode(body, input => new ZLibStream(",
        "return Decode(body, input => new DeflateStream(",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "        catch (InvalidDataException)\n        {\n            return Decode(",
        "        catch (InvalidDataException) when (body.Length < 0)\n        {\n            return Decode(",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "                _ => null,\n            };\n            if (decode is null) continue;",
        '                _ => throw new FormatException("unsupported coding"),\n            };\n            if (decode is null) continue;',
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "catch (Exception e) when (e is InvalidDataException or InvalidOperationException)",
        "catch (Exception e) when (e is InvalidDataException)",
    ),
    (
        "Adapters/ModelResponses.cs",
        'FrozenSet.Create(StringComparer.Ordinal, "function_call", "custom_tool_call");',
        'FrozenSet.Create(StringComparer.Ordinal, "function_call");',
    ),
    (
        "Adapters/ModelResponses.cs",
        'message.Remove("function_call");',
        "_ = message;",
    ),
]


# The harness's Microsoft.Extensions.AI wiring and model seam (ADR 0037), caught
# by HarnessTests in Perturb.Extensions.AI.Tests through Agent Framework and the
# OpenAI .NET SDK; DRIVER and MODEL_WIRING hold the Python half. Paths are under
# dotnet/.
CHAT_DOTNET = [
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "throw Discover(options);\n            return base.GetResponseAsync(",
        "_ = 0;\n            return base.GetResponseAsync(",
    ),
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "throw port.Defect(new InvalidOperationException(",
        "throw (new InvalidOperationException(",
    ),
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        ".Select(f => new Tool(f.Name, f.Description, f.JsonSchema)));",
        ".Select(f => new Tool(f.Name)));",
    ),
    (
        "Perturb/Adapters/ModelWiring.cs",
        "return wiring.Faulted(operation)",
        "return true",
    ),
]


def _check_extensions(
    name,
    selected,
    controls,
    tests="dotnet/Perturb.Extensions.AI.Tests",
    base="dotnet",
    copies=("reference/support/dotnet", "reference/support/expected"),
):
    """Each control, a path under ``base`` with the text to replace, must fail the
    tests of ``tests`` (by default Perturb.Extensions.AI.Tests) that ``selected``
    filters, in a scratch copy that also holds the folders ``copies``, by default
    reference application A."""

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            # Resolved, because macOS reaches its temporary folders through a
            # link, and restore then names the projects that the tests reach
            # through Perturb.Extensions.AI by another path than the build does.
            root = Path(scratch).resolve()
            shutil.copytree(
                ROOT / "dotnet",
                root / "dotnet",
                ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
            )
            shutil.copytree(ROOT / "experiments", root / "experiments")
            for folder in copies:
                shutil.copytree(
                    ROOT / folder,
                    root / folder,
                    ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
                )
            # Perturb.csproj embeds the Python package's report pages.
            for folder, pattern in (
                ("conformance", "*.json"),
                ("python/perturb", "*.html"),
            ):
                (root / folder).mkdir(parents=True)
                for path in sorted((ROOT / folder).glob(pattern)):
                    shutil.copyfile(path, root / folder / path.name)
            project = root / tests
            subprocess.run(["dotnet", "restore", project, "--locked-mode"], check=True)

            def verify():
                trx = root / "controls.trx"
                trx.unlink(missing_ok=True)
                process = subprocess.run(
                    [
                        "dotnet",
                        "test",
                        project,
                        "--no-restore",
                        "-c",
                        "Release",
                        "--filter",
                        selected,
                        "--logger",
                        "trx;LogFileName=controls.trx",
                        "--results-directory",
                        root,
                    ],
                    capture_output=True,
                    timeout=600,
                )
                assert trx.exists(), (process.stdout, process.stderr)
                results = ET.parse(trx).findall(".//{*}UnitTestResult")
                return process.returncode, [r.get("outcome") for r in results]

            code, outcomes = verify()
            assert code == 0 and outcomes and set(outcomes) == {"Passed"}, (
                code,
                _failures(root / "controls.trx"),
            )
            unselected = _unselected(root / "controls.trx", selected)
            assert not unselected, unselected

            def trial(case):
                file, old, new = case
                path = root / base / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                code, mutated = verify()
                assert code == 1 and len(mutated) == len(outcomes), (old, code)
                assert "Failed" in mutated, (old, code)
                path.write_text(content, encoding="utf-8")
                return old

            yield trial

    _mutate(name, controls, worker)


# Parallel tool calls through Microsoft.Extensions.AI (#83), the C# half of
# GATHER and SCRIPTED_GATHER.
GATHER_DOTNET = [
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "            if (!AllowConcurrentInvocation)\n",
        "            if (AllowConcurrentInvocation)\n",
    ),
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "foreach (var call in calls) answers.AddOrUpdate(call, calls);",
        "foreach (var call in calls) answers.AddOrUpdate(call, [call]);",
    ),
    ("Perturb.Extensions.AI/PerturbChat.cs", "        wiring.Gather();\n", ""),
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "return await port.MemberAsync(context.Iteration, index, count,",
        "return await port.MemberAsync(context.Iteration, index, 1,",
    ),
    (
        "Perturb.Extensions.AI/PerturbChat.cs",
        "return (members.FindIndex(c => ReferenceEquals(c, context.CallContent)), members.Count);",
        "return (members.Count - 1 - members.FindIndex(c => ReferenceEquals(c, context.CallContent)), members.Count);",
    ),
    (
        "Perturb/Adapters/ScriptedModel.cs",
        '["id"] = $"call_{offset + 1 + n}",',
        '["id"] = $"call_{offset + 1}",',
    ),
    (
        "Perturb/Adapters/ScriptedModel.cs",
        '["call_id"] = $"call_{offset + 1 + n}",',
        '["call_id"] = $"call_{offset + 1}",',
    ),
]


# The model and protocol faults of ADR 0068 (#84) in FaultHttpHandler and
# ModelResponses, caught by their rewrite vectors, the OpenAI .NET SDK's reads of
# each kind, the statuses, their retry headers, the phases and the streamed
# answer's exploration.
MODEL_FAULTS_DOTNET = [
    # 401 and 403, sent before the request and not retried.
    (
        "Adapters/FaultHttpHandler.cs",
        '["unauthorized"] = HttpStatusCode.Unauthorized,',
        '["unauthorized"] = HttpStatusCode.BadRequest,',
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        '["forbidden"] = HttpStatusCode.Forbidden,',
        '["forbidden"] = HttpStatusCode.InternalServerError,',
    ),
    # No retry headers on a final status.
    (
        "Adapters/FaultHttpHandler.cs",
        "if (RetryAfter && !Final.Contains(fault.Kind))",
        "if (RetryAfter)",
    ),
    # RetryAfter = false sends no retry header.
    (
        "Adapters/FaultHttpHandler.cs",
        "if (RetryAfter && !Final.Contains(fault.Kind))",
        "if (!Final.Contains(fault.Kind))",
    ),
    # retry-after-ms is 1.
    (
        "Adapters/FaultHttpHandler.cs",
        'response.Headers.TryAddWithoutValidation("retry-after-ms", "1");',
        'response.Headers.TryAddWithoutValidation("retry-after-ms", "0");',
    ),
    # Exploration offers 401 and 403 on model requests.
    (
        "Adapters/FaultHttpHandler.cs",
        '["cut", PromptFilter, .. ModelResponses.Kinds, .. Final]',
        '["cut", PromptFilter, .. ModelResponses.Kinds]',
    ),
    # unknown_tool: only the call named first is renamed, in a stream and in a JSON answer.
    (
        "Adapters/ModelResponses.cs",
        'if (first == key) function["name"] = UnknownTool;',
        'function["name"] = UnknownTool;',
    ),
    (
        "Adapters/ModelResponses.cs",
        '                item["name"] = UnknownTool;\n                break;',
        '                item["name"] = UnknownTool;',
    ),
    # wrong_type_arguments: a member name is not a value.
    (
        "Adapters/ModelResponses.cs",
        "if (after < end && text[after] == ':')",
        "if (after < 0)",
    ),
    # wrong_type_arguments: a string's length counts a surrogate pair as one code point.
    (
        "Adapters/ModelResponses.cs",
        "i += High(token[i]) && Low(token[i + 1]) ? 2 : 1;",
        "i += 1;",
    ),
    # wrong_type_arguments: any other value becomes a string of its text.
    (
        "Adapters/ModelResponses.cs",
        ': "\\"" + token + "\\"";',
        ": token;",
    ),
    # repeated_call: the copy's id is suffixed.
    (
        "Adapters/ModelResponses.cs",
        'calls.Add((JsonNode)Copied(first, "id"));',
        "calls.Add((JsonNode)Copied(first));",
    ),
    # repeated_call: a later Responses request that answers a copy without stating it states the copy before its
    # first answer (ADR 0071).
    (
        "Adapters/FaultHttpHandler.cs",
        "        if (flight.Api == ModelResponses.Responses) await RestateAsync(request, cancellationToken)"
        ".ConfigureAwait(false);\n",
        "",
    ),
    (
        "Adapters/ModelResponses.cs",
        "if (stated.Contains(copy.CallId) || !original",
        "if (!original",
    ),
    (
        "Adapters/ModelResponses.cs",
        "items.Insert(at, copy.Item());",
        "items.Insert(0, copy.Item());",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "ModelResponses.Copies(real.Headers.ContentType?.MediaType, rewritten)",
        'ModelResponses.Copies("application/json", rewritten)',
    ),
    ("Adapters/ModelResponses.cs", '["name"] = Name,', '["name"] = CallId,'),
    # repeated_call: the copied chunk takes the next tool call index.
    (
        "Adapters/ModelResponses.cs",
        'var call = new JsonObject { ["index"] = state.Top + 1 };',
        'var call = new JsonObject { ["index"] = state.Top };',
    ),
    # repeated_call: the copied chunk goes before the choice's finish reason.
    (
        "Adapters/ModelResponses.cs",
        "var at = state.Finish ?? Done(blocks);",
        "var at = Done(blocks);",
    ),
    # repeated_call: the events after the copies are numbered two later.
    (
        "Adapters/ModelResponses.cs",
        'data["sequence_number"] = Written(sequence + 2);',
        'data["sequence_number"] = Written(sequence);',
    ),
    # refusal: the deltas share the refusal.
    (
        "Adapters/ModelResponses.cs",
        'held[i]["refusal"] = shares[i];',
        'held[i]["refusal"] = Refusal;',
    ),
    # refusal: deltas that are all empty are not text.
    (
        "Adapters/ModelResponses.cs",
        '            var texts = held.Select(delta => Text(delta["content"])!).ToList();\n'
        "            if (string.Concat(texts).Length == 0) continue;",
        '            var texts = held.Select(delta => Text(delta["content"])!).ToList();',
    ),
    # stream_error: the stream breaks off at the half of its data events.
    (
        "Adapters/ModelResponses.cs",
        "blocks.Take(events[events.Count / 2])",
        "blocks.Take(events[events.Count - 1])",
    ),
    # stream_error: the Responses error event takes the next sequence number.
    (
        "Adapters/ModelResponses.cs",
        '["sequence_number"] = Written(Next(kept)),',
        '["sequence_number"] = Written(BigInteger.Zero),',
    ),
    # stream_error: a JSON answer passes through unchanged.
    (
        "Adapters/ModelResponses.cs",
        "new(document => { ChoiceList(document); return document; },",
        "new(document => { ChoiceList(document); return new JsonObject(); },",
    ),
    # A cut the client never read (ADR 0072): reported only when the client
    # reads up to it or disposes the body, never after the arm or once its token
    # is cancelled, and the effects before it at once.
    (
        "Adapters/FaultHttpHandler.cs",
        "port.TryExpose(attempt, rule, applied);",
        "port.Expose(attempt, rule, applied);",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "if (disposing) report(false);",
        "if (!disposing) report(false);",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "                report(true);\n                throw new HttpIOException(",
        "                throw new HttpIOException(",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "for (int n = 0; n < flight.Injections.Count - 1; n++)",
        "for (int n = 0; n < 0; n++)",
    ),
    (
        "Adapters/FaultHttpHandler.cs",
        "if (Interlocked.Exchange(ref reported, 1) == 0)",
        "if (Interlocked.Exchange(ref reported, 1) >= 0)",
    ),
    (
        "Trial.cs",
        "if (completed || cancellation.IsCancellationRequested) return false;",
        "if (cancellation.IsCancellationRequested) return false;",
    ),
    # No control drops the cancellation check: at the deadline the timer
    # cancels the token, whose callbacks run on the thread pool, and then
    # resumes the runner, which ends the arm; when the runner comes first, as it
    # mostly does, `completed` alone drops the report. A test cannot open that
    # window, so such a control is caught only by chance (push run 52939641127).
    (
        "Trial.cs",
        '            if (stopped || Environment.GetEnvironmentVariable("PERTURB_STOP") == "1"'
        " || stop?.Invoke() == true)\n                return false;\n            Expose(",
        "            Expose(",
    ),
]


# A tool that threw (#51), the C# half of tools.py's controls.
TOOLS_DOTNET = [
    (
        "try { return !Equals(before, await probe!(token).ConfigureAwait(false)); }",
        "try { return Equals(before, await probe!(token).ConfigureAwait(false)); }",
    ),
    ("catch (Exception) { return null; }", "catch (Exception) { return false; }"),
]


def check_http_dotnet():
    """Each control of HTTP_DOTNET must fail the proposal or rewrite tests, and
    each of TOOLS_DOTNET the tests of a tool that threw, in one scratch copy; each
    of MODEL_FAULTS_DOTNET the model faults' tests, in another."""
    _check_extensions(
        "C# HTTP adapter and tools",
        "FullyQualifiedName~Proposal|FullyQualifiedName~RewritingFaults"
        "|FullyQualifiedName~AToolThatThrowsKeepsWhatItDid",
        [(f"Perturb/{file}", old, new) for file, old, new in HTTP_DOTNET]
        + [
            ("Perturb.Extensions.AI/PerturbTools.cs", old, new)
            for old, new in TOOLS_DOTNET
        ],
    )
    _check_extensions(
        "C# model and protocol faults",
        "FullyQualifiedName~RewritingFaultsChangeEachResponse"
        "|FullyQualifiedName~TransportFaultsDriveNativeSdkErrorsAndRetries"
        "|FullyQualifiedName~RetriedStatusesAskTheSdkToWaitOneMillisecond"
        "|FullyQualifiedName~TheSdkReadsEachModelResponseFault"
        "|FullyQualifiedName~TheAdaptersDeclareWhereTheirEffectsAct"
        "|FullyQualifiedName~ExplorationCutsFiltersAndTruncatesEveryModelCallUnasked"
        "|FullyQualifiedName~ACutIsAppliedOnlyWhenTheClientReadsUpToIt"
        "|FullyQualifiedName~ACutDisposedWhileItsArmStopsReportsNothing"
        "|FullyQualifiedName~ACutDisposedAfterItsDeadlineReportsNothing"
        "|FullyQualifiedName~AnEffectBeforeACutChangedNothingAtOnce",
        [(f"Perturb/{file}", old, new) for file, old, new in MODEL_FAULTS_DOTNET],
    )


def check_chat_dotnet():
    """Each control of CHAT_DOTNET and GATHER_DOTNET must fail the harness tests,
    the parallel tool calls' among them."""
    _check_extensions(
        "C# chat wiring",
        "FullyQualifiedName~Perturb.Extensions.AI.Tests.HarnessTests"
        "|FullyQualifiedName~ParallelHarnessTests",
        CHAT_DOTNET + GATHER_DOTNET,
    )


# Reference application B's controls (APPROVAL_PYTHON) in the C# application.
APPROVAL_DOTNET = [
    (
        "PurchaseApproval/ReservationService.cs",
        "if (Keys.TryGetValue(key, out var made))",
        'if (Keys.TryGetValue(key + "#", out var made))',
    ),
    (
        "PurchaseApproval/ReservationService.cs",
        "if (withinBudget && Balance(account) < amount)",
        "if (withinBudget && false)",
    ),
    (
        "PurchaseApproval/ReservationService.cs",
        "            if (Balance(account) >= 0) break;\n",
        "            if (Balance(account) >= 1000) break;\n",
    ),
    (
        "PurchaseApproval/Desk.cs",
        "if (policy == Policy.Guarded && await",
        "if (policy == Policy.Enforced && await",
    ),
    ("PurchaseApproval/Desk.cs", "                if (!enforced) key = keys();\n", ""),
    (
        "PurchaseApproval/Desk.cs",
        '        if (decision == "pending" && status == "reserved") decision = "approved";\n',
        "",
    ),
    (
        "PurchaseApproval/Desk.cs",
        "        await tools.SettleAsync(account);\n",
        "        _ = tools;\n",
    ),
]


def check_approval_dotnet():
    """Each control of APPROVAL_DOTNET must fail reference application B's C#
    tests, all of them."""
    _check_extensions(
        "C# reference application B",
        "FullyQualifiedName~PurchaseApproval.Tests.ApprovalTests",
        APPROVAL_DOTNET,
        tests="reference/approval/dotnet/PurchaseApproval.Tests",
        base="reference/approval/dotnet",
        copies=(
            "reference/approval/dotnet",
            "reference/approval/experiments",
            "reference/approval/expected",
        ),
    )


# Reference application C's controls (RETRIEVAL_PYTHON) in the C# application.
RETRIEVAL_DOTNET = [
    (
        "TravelPolicy/Assistant.cs",
        "if (archived && policy == Policy.Verified)",
        "if (archived && policy == Policy.Naive)",
    ),
    (
        "TravelPolicy/Assistant.cs",
        "if (passages.Count == 0 || passages.Select(p => p.Cap).Distinct().Count() > 1)",
        "if (passages.Count == 0)",
    ),
    (
        "TravelPolicy/Assistant.cs",
        "            if (hits.Pending) return Reply.Abstain;\n",
        "",
    ),
    (
        "TravelPolicy/Assistant.cs",
        "            return new Outcome(reply, false);\n",
        "            await tools.ReplyAsync(reply);\n            return new Outcome(reply, false);\n",
    ),
    (
        "TravelPolicy/Assistant.cs",
        "            return Reply.Abstain;\n        }\n",
        "            throw;\n        }\n",
    ),
    (
        "TravelPolicy/Library.cs",
        "public IReadOnlyList<Passage> Lagging() => [Expired];",
        "public IReadOnlyList<Passage> Lagging() => [Current];",
    ),
]


def check_retrieval_dotnet():
    """Each control of RETRIEVAL_DOTNET must fail reference application C's C#
    tests, all of them."""
    _check_extensions(
        "C# reference application C",
        "FullyQualifiedName~TravelPolicy.Tests.RetrievalTests",
        RETRIEVAL_DOTNET,
        tests="reference/retrieval/dotnet/TravelPolicy.Tests",
        base="reference/retrieval/dotnet",
        copies=(
            "reference/retrieval/dotnet",
            "reference/retrieval/experiments",
            "reference/retrieval/expected",
        ),
    )


# Reference application D's controls (DELEGATION_PYTHON) in the C# application.
DELEGATION_DOTNET = [
    (
        "DelegatedApproval/Buyer.cs",
        "if (policy == Policy.Verified)",
        "if (policy == Policy.Naive)",
    ),
    (
        "DelegatedApproval/Buyer.cs",
        "public const int Tasks = 2;",
        "public const int Tasks = 1;",
    ),
    (
        "DelegatedApproval/Buyer.cs",
        '                    return new("unknown", ends);\n',
        "                    continue;\n",
    ),
    (
        "DelegatedApproval/Approvals.cs",
        'if (text is not ["approved", var confirmed] || confirmed != waiting.Request)',
        'if (text is not ["approved", _])',
    ),
    (
        "DelegatedApproval/Ledger.cs",
        "=> debits.Any(d => d.Request == request) ? Debited : None;",
        "=> None;",
    ),
    (
        "DelegatedApproval/Ledger.cs",
        "        debits.Add((request, amount));\n",
        "        if (!debits.Any(d => d.Request == request)) debits.Add((request, amount));\n",
    ),
]


def check_delegation_dotnet():
    """Each control of DELEGATION_DOTNET must fail reference application D's C#
    tests, all of them."""
    _check_extensions(
        "C# reference application D",
        "FullyQualifiedName~DelegatedApproval.Tests.DelegationTests",
        DELEGATION_DOTNET,
        tests="reference/delegation/dotnet/DelegatedApproval.Tests",
        base="reference/delegation/dotnet",
        copies=(
            "reference/delegation/dotnet",
            "reference/delegation/experiments",
            "reference/delegation/expected",
        ),
    )


# Reference application A (#65): a request changes the plan once whatever plan
# its retry names, a request gets one ticket, and the desk records its answer
# and hands a failed request to a person before it promises a follow-up.
# Caught by the reference tests of each language.
REFERENCE_PYTHON = [
    (
        "telco_support/agent.py",
        'key = f"{conversation}/{request}/{customer_id}"',
        'key = f"{conversation}/{request}/{customer_id}/{plan}"',
    ),
    (
        "telco_support/agent.py",
        "    bound = _request.set(request_id)\n",
        '    bound = _request.set("")\n',
    ),
    (
        "telco_support/agent.py",
        '                desk.crm.hand_off(request_id, "the agent failed", desk.conversation)\n',
        "",
    ),
    (
        "telco_support/agent.py",
        "    desk.crm.answer(request_id, answer, desk.conversation)\n",
        "",
    ),
    (
        "telco_support/crm.py",
        "            if planned != plan:\n",
        "            if False:\n",
    ),
    (
        "telco_support/crm.py",
        "        if any(t[0] == request for t in self.tickets):\n            return\n",
        "",
    ),
    (
        "telco_support/crm.py",
        'if e.action == "answered" and e.detail == promise',
        'if e.action == "answered" and e.detail != promise',
    ),
]
REFERENCE_DOTNET = [
    (
        "TelcoSupport/SupportAgent.cs",
        'key = $"{conversation}/{request}/{customer_id}";',
        'key = $"{conversation}/{request}/{customer_id}/{plan}";',
    ),
    ("TelcoSupport/SupportAgent.cs", "        Request.Value = id;\n", ""),
    (
        "TelcoSupport/SupportAgent.cs",
        '                    desk.Crm.HandOff(id, "the agent failed", desk.Conversation);\n',
        "",
    ),
    (
        "TelcoSupport/SupportAgent.cs",
        "        desk.Crm.Answer(id, answer, desk.Conversation);\n",
        "",
    ),
    (
        "TelcoSupport/Crm.cs",
        "            if (made.Plan != plan)\n",
        "            if (false)\n",
    ),
    (
        "TelcoSupport/Crm.cs",
        "        if (Tickets.Any(t => t.Request == request)) return;\n",
        "",
    ),
    (
        "TelcoSupport/Crm.cs",
        'e.Action == "answered" && e.Detail == promise',
        'e.Action == "answered" && e.Detail != promise',
    ),
]
REFERENCE_TESTS = "one_change_per_key or whatever_its_retry_names or promised_follow_up"


def check_reference_python(python):
    """Each control of REFERENCE_PYTHON must fail the reference application's
    tests that REFERENCE_TESTS selects, run by ``python``, an interpreter with
    the agents' locked stack, on a scratch copy of the application."""

    def caught(result):
        return result.returncode == 1 and b" failed" in result.stdout

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            for folder in ("python", "expected"):
                shutil.copytree(
                    ROOT / "reference/support" / folder,
                    root / folder,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            shutil.copy(ROOT / "conformance/loopback.py", root)
            paths = [root / "python", root / "python/tests", root, ROOT / "python"]
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, paths))}

            def verify(*options):
                return subprocess.run(
                    [
                        python,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        *PYTEST,
                        "--rootdir",
                        str(root / "python"),
                        str(root / "python/tests"),
                        "-k",
                        REFERENCE_TESTS,
                        *options,
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=300,
                )

            baseline = verify()
            assert baseline.returncode == 0, baseline.stdout

            def trial(case):
                file, old, new = case
                path = root / "python" / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                result = _caught(verify, caught)
                assert caught(result), (old, result.stdout)
                path.write_text(content, encoding="utf-8")
                return old

            yield trial

    _mutate("Python reference application", REFERENCE_PYTHON, worker)


def check_reference_dotnet():
    """Each control of REFERENCE_DOTNET must fail the C# reference tests that
    match REFERENCE_TESTS."""
    _check_extensions(
        "C# reference application",
        "FullyQualifiedName~TheCrmTakesOneChangePerKey"
        "|FullyQualifiedName~ARequestChangesThePlanOnceWhateverItsRetryNames"
        "|FullyQualifiedName~APromisedFollowUpHasATicket",
        REFERENCE_DOTNET,
        tests="reference/support/dotnet/TelcoSupport.Tests",
        base="reference/support/dotnet",
    )


# Reference application B (#91): the reservation service takes a key once and
# checks the budget in the step that debits, settlement reverses only an
# overdraft, and the approvers keep or change the reservation's key as their
# policies say. Caught by each language's reference tests, all of them.
APPROVAL_PYTHON = [
    (
        "purchase_approval/ledger.py",
        "        made = self.keys.get(key)\n",
        "        made = None\n",
    ),
    (
        "purchase_approval/ledger.py",
        "if within_budget and self.balance(account) < amount:",
        "if False:",
    ),
    (
        "purchase_approval/ledger.py",
        "            if self.balance(account) >= 0:\n",
        "            if False:\n",
    ),
    (
        "purchase_approval/desk.py",
        '                    self.policy == "guarded"\n',
        '                    self.policy == "enforced"\n',
    ),
    (
        "purchase_approval/desk.py",
        "                if not enforced:\n                    key = self.keys()\n",
        "",
    ),
    (
        "purchase_approval/desk.py",
        '        if decision == "pending" and status == "reserved":\n'
        '            decision = "approved"\n',
        "",
    ),
    ("purchase_approval/desk.py", "        await self.tools.settle(account)\n", ""),
]


def check_approval_python():
    """Each control of APPROVAL_PYTHON must fail reference application B's
    Python tests, on a scratch copy of the application."""
    _check_reference_python("B", "reference/approval", APPROVAL_PYTHON)


# Reference application C (#93): the verified assistant answers a fallback from
# the revision in force, both policies abstain on conflicting caps, on a pending
# index and on a failed service, neither resends a reply, and the archive lags
# with last year's revision. Caught by each language's reference tests.
RETRIEVAL_PYTHON = [
    (
        "travel_policy/assistant.py",
        'if archived and self.policy == "verified":',
        'if archived and self.policy == "naive":',
    ),
    (
        "travel_policy/assistant.py",
        "if not passages or len({p.cap for p in passages}) > 1:",
        "if not passages:",
    ),
    (
        "travel_policy/assistant.py",
        "            if hits.pending:\n                return ABSTAIN\n",
        "",
    ),
    (
        "travel_policy/assistant.py",
        "            return Outcome(reply, False)\n",
        "            await self.tools.reply(reply)\n            return Outcome(reply, False)\n",
    ),
    (
        "travel_policy/assistant.py",
        "        except Exception:\n            return ABSTAIN\n",
        "        except Exception:\n            raise\n",
    ),
    (
        "travel_policy/library.py",
        "        return (EXPIRED,)\n",
        "        return (CURRENT,)\n",
    ),
]


def check_retrieval_python():
    """Each control of RETRIEVAL_PYTHON must fail reference application C's
    Python tests, on a scratch copy of the application."""
    _check_reference_python("C", "reference/retrieval", RETRIEVAL_PYTHON)


# Reference application D (#93): the verified buyer reads the ledger after a
# task that did not complete and stops when it cannot, a buyer starts at most
# two tasks, the approvals agent debits only the request the buyer confirmed,
# and the ledger answers each request's status and keeps every debit. Caught by
# each language's reference tests.
DELEGATION_PYTHON = [
    (
        "delegated_approval/buyer.py",
        'if self.policy == "verified":',
        'if self.policy == "naive":',
    ),
    ("delegated_approval/buyer.py", "TASKS = 2\n", "TASKS = 1\n"),
    (
        "delegated_approval/buyer.py",
        '                    return Outcome("unknown", tuple(ends))\n',
        "                    continue\n",
    ),
    (
        "delegated_approval/approvals.py",
        'if text != ["approved", request]:',
        'if text[0] != "approved":',
    ),
    (
        "delegated_approval/ledger.py",
        "return DEBITED if any(r == request for r, _ in self.debits) else NONE",
        "return NONE",
    ),
    (
        "delegated_approval/ledger.py",
        "        self.debits.append((request, amount))\n",
        "        if all(r != request for r, _ in self.debits):\n"
        "            self.debits.append((request, amount))\n",
    ),
]


def check_delegation_python(python):
    """Each control of DELEGATION_PYTHON must fail reference application D's
    Python tests, run by ``python``, an interpreter with the agents' locked
    stack, on a scratch copy of the application."""
    _check_reference_python("D", "reference/delegation", DELEGATION_PYTHON, python)


def _check_reference_python(letter, folder, controls, python=sys.executable):
    """Each control, a path under the application's ``python`` folder with the
    text to replace, must fail the reference application's Python tests, run by
    ``python``, on a scratch copy of it."""

    def caught(result):
        return result.returncode == 1 and b" failed" in result.stdout

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            for part in ("python", "experiments", "expected"):
                shutil.copytree(
                    ROOT / folder / part,
                    root / part,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            shutil.copy(ROOT / "conformance/loopback.py", root)
            paths = [root / "python", root / "python/tests", root, ROOT / "python"]
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, paths))}
            env.pop("PERTURB_REFERENCE_OUT", None)

            def verify(*options):
                return subprocess.run(
                    [
                        python,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        *PYTEST,
                        "--rootdir",
                        str(root / "python"),
                        str(root / "python/tests"),
                        *options,
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=300,
                )

            baseline = verify()
            assert baseline.returncode == 0, baseline.stdout

            def trial(case):
                file, old, new = case
                path = root / "python" / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                result = _caught(verify, caught)
                assert caught(result), (old, result.stdout)
                path.write_text(content, encoding="utf-8")
                return old

            yield trial

    _mutate(f"Python reference application {letter}", controls, worker)


# Reference application A's controls (REFERENCE_PYTHON) in the TypeScript
# application, caught by the tests that REFERENCE_TESTS selects in Python.
REFERENCE_TYPESCRIPT = [
    (
        "src/agent.ts",
        "key = `${conversation}/${request}/${args.customer_id}`;",
        "key = `${conversation}/${request}/${args.customer_id}/${args.plan}`;",
    ),
    (
        "src/agent.ts",
        "return await agent.run(prompt, request, signal);",
        'return await agent.run(prompt, "", signal);',
    ),
    (
        "src/agent.ts",
        '        agent.crm.handOff(request, "the agent failed", agent.conversation);\n',
        "",
    ),
    (
        "src/agent.ts",
        "  agent.crm.answer(request, answer, agent.conversation);\n",
        "",
    ),
    (
        "src/crm.ts",
        "      if (planned !== plan) {\n",
        "      if (planned !== plan && false) {\n",
    ),
    (
        "src/crm.ts",
        "    if (this.tickets.some(([ticketed]) => ticketed === request)) return;\n",
        "",
    ),
    (
        "src/crm.ts",
        'e.action === "answered" && e.detail === promise',
        'e.action === "answered" && e.detail !== promise',
    ),
]


def check_reference_typescript():
    """Each control of REFERENCE_TYPESCRIPT must type-check and fail reference
    application A's TypeScript tests of its chosen faults and its CRM, whose SDK
    npm ci installs from the application's own lock file."""
    _check_reference_typescript(
        "A",
        "support",
        REFERENCE_TYPESCRIPT,
        "one change per key|whatever its retry names|promised follow-up",
    )


# The same controls in the TypeScript application.
APPROVAL_TYPESCRIPT = [
    (
        "src/ledger.ts",
        "const made = this.keys.get(key);",
        "const made = this.keys.get(`${key}#`);",
    ),
    (
        "src/ledger.ts",
        "if (withinBudget && this.balance(account) < amount) {",
        "if (withinBudget && false) {",
    ),
    (
        "src/ledger.ts",
        "      if (this.balance(account) >= 0) break;\n",
        "      if (false) break;\n",
    ),
    (
        "src/desk.ts",
        'if (this.policy === "guarded" && (await',
        'if (this.policy === "enforced" && (await',
    ),
    ("src/desk.ts", "        if (!enforced) key = this.keys();\n", ""),
    (
        "src/desk.ts",
        '    if (decision === "pending" && status === "reserved") decision = "approved";\n',
        "",
    ),
    ("src/desk.ts", "    await this.tools.settle(account);\n", ""),
]


def check_approval_typescript():
    """Each control of APPROVAL_TYPESCRIPT must type-check and fail reference
    application B's TypeScript tests, on a scratch copy of the application
    beside a scratch build of the package, whose types the check reads."""
    _check_reference_typescript("B", "approval", APPROVAL_TYPESCRIPT)


# The same controls in the TypeScript application C.
RETRIEVAL_TYPESCRIPT = [
    (
        "src/assistant.ts",
        'if (archived && this.policy === "verified")',
        'if (archived && this.policy === "naive")',
    ),
    (
        "src/assistant.ts",
        "if (first === undefined || new Set(passages.map((p) => p.cap)).size > 1)",
        "if (first === undefined)",
    ),
    ("src/assistant.ts", "      if (hits.pending) return ABSTAIN;\n", ""),
    (
        "src/assistant.ts",
        "      return new Outcome(reply, false);\n",
        "      await this.tools.reply(reply);\n      return new Outcome(reply, false);\n",
    ),
    (
        "src/assistant.ts",
        "      if (aborted(error)) throw error;\n      return ABSTAIN;\n",
        "      throw error;\n",
    ),
    ("src/library.ts", "    return [EXPIRED];\n", "    return [CURRENT];\n"),
]


def check_retrieval_typescript():
    """Each control of RETRIEVAL_TYPESCRIPT must type-check and fail reference
    application C's TypeScript tests, as check_approval_typescript runs B's."""
    _check_reference_typescript("C", "retrieval", RETRIEVAL_TYPESCRIPT)


# The same controls in the TypeScript application D. The package compiles with
# noUnusedParameters, so the ledger's status keeps reading its request.
DELEGATION_TYPESCRIPT = [
    (
        "src/buyer.ts",
        'if (this.policy === "verified") {',
        'if (this.policy === "naive") {',
    ),
    ("src/buyer.ts", "export const TASKS = 2;", "export const TASKS = 1;"),
    (
        "src/buyer.ts",
        '          return new Outcome("unknown", ends);\n',
        "          continue;\n",
    ),
    (
        "src/approvals.ts",
        'if (text.length !== 2 || text[0] !== "approved" || text[1] !== request) {',
        'if (text[0] !== "approved") {',
    ),
    (
        "src/ledger.ts",
        "return this.debits.some(([r]) => r === request) ? DEBITED : NONE;",
        "return this.debits.some(([r]) => r === request) && false ? DEBITED : NONE;",
    ),
    (
        "src/ledger.ts",
        "    this.debits.push([request, amount]);\n",
        "    if (!this.debits.some(([r]) => r === request)) this.debits.push([request, amount]);\n",
    ),
]


def check_delegation_typescript():
    """Each control of DELEGATION_TYPESCRIPT must type-check and fail reference
    application D's TypeScript tests, whose SDKs npm ci installs from the
    application's own lock file."""
    _check_reference_typescript("D", "delegation", DELEGATION_TYPESCRIPT)


def _check_reference_typescript(letter, name, controls, tests=""):
    """Each control, a path under the application's ``typescript`` folder with
    the text to replace, must type-check and fail the tests of the reference
    application in ``reference/<name>``, or only those whose name matches the
    pattern ``tests``."""
    npm = shutil.which("npm") or "npm"
    node = shutil.which("node") or "node"
    assert (ROOT / "typescript/node_modules").is_dir(), (
        "Run npm ci --prefix typescript --ignore-scripts first"
    )

    def caught(result):
        return result.returncode == 1 and b"\nnot ok " in result.stdout

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            # As check_typescript copies the package: links kept, no build.
            shutil.copytree(
                ROOT / "typescript",
                root / "typescript",
                symlinks=True,
                ignore=lambda folder, names: (
                    ["dist"] if Path(folder) == ROOT / "typescript" else []
                ),
            )
            (root / "python/perturb").mkdir(parents=True)
            for template in (
                "report.html",
                "explore.html",
                "changes.html",
                "semantic.html",
                "refund.json",
            ):
                shutil.copy(ROOT / "python/perturb" / template, root / "python/perturb")
            build = subprocess.run(
                [npm, "run", "build"],
                cwd=root / "typescript",
                capture_output=True,
                timeout=300,
            )
            assert build.returncode == 0, (build.stdout, build.stderr)
            for part in ("typescript", "experiments", "expected"):
                # Application A writes its definitions itself and has no experiments.
                if part == "experiments" and name == "support":
                    continue
                shutil.copytree(
                    ROOT / "reference" / name / part,
                    root / "reference" / name / part,
                    ignore=shutil.ignore_patterns("node_modules"),
                )
            app = root / "reference" / name / "typescript"
            # An application with SDKs of its own pins them in its lock file.
            if (app / "package-lock.json").exists():
                installed = subprocess.run(
                    [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
                    cwd=app,
                    capture_output=True,
                    timeout=600,
                )
                assert installed.returncode == 0, (installed.stdout, installed.stderr)
            env = {**os.environ}
            env.pop("PERTURB_REFERENCE_OUT", None)

            def typed():
                compiler = root / "typescript/node_modules/typescript/bin/tsc"
                result = subprocess.run(
                    [node, compiler, "-p", app], capture_output=True, timeout=300
                )
                assert result.returncode == 0, (result.stdout, result.stderr)

            def verify():
                return subprocess.run(
                    [
                        node,
                        "--test",
                        "--test-reporter=tap",
                        *([f"--test-name-pattern={tests}"] if tests else []),
                        app / "test" / f"{name}.test.ts",
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=300,
                )

            typed()
            baseline = verify()
            assert baseline.returncode == 0, baseline.stdout[-4000:]

            def trial(case):
                file, old, new = case
                path = app / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                typed()
                result = verify()
                assert caught(result), (old, result.stdout[-4000:])
                path.write_text(content, encoding="utf-8")
                return old

            yield trial

    _mutate(f"TypeScript reference application {letter}", controls, worker)


# The C# counterparts of DISTILL_PYTHON. The runner and reader each call
# Diverged; neither may rely on the other to notice a missing tool.
DISTILL_DOTNET = [
    ("Experiment.cs", 'version == V3 ? "script" : null', '"script"'),
    (
        "Experiment.cs",
        " || !tools.SequenceEqual(tools.Order(StringComparer.Ordinal))",
        "",
    ),
    (
        "ScenarioRegistry.cs",
        "script.Control.Concat(script.Treatment).SelectMany(t => t.Tools).Prepend(script.Operation)",
        "new[] { script.Operation }",
    ),
    (
        "Distillation.cs",
        'row is not { Outcome: "Failed" or "Inconclusive" }',
        "row is null",
    ),
    (
        "Distillation.cs",
        " || Runner.RuleIssues(plan, row.Events).Any()",
        "",
    ),
    (
        "Distillation.cs",
        "if (script.Treatment.All(t => t.ProviderError))",
        "if (script.Treatment.Count == 0)",
    ),
    ("Distillation.cs", "Invocation: ordinal[source]", "Invocation: 1"),
    (
        "Distillation.cs",
        "invocations.GetValueOrDefault(site) + 1;",
        "invocations.GetValueOrDefault(site) + "
        '(e.Seq < row.Events.Count && row.Events[e.Seq].Name == "provider_error" ? 0 : 1);',
    ),
    (
        "Distillation.cs",
        "yield return new RecordedTurn([], false) { ProviderError = true };",
        "yield return new RecordedTurn([], false);",
    ),
    (
        "Distillation.cs",
        'if (faults.Count == 16) throw new FormatException("A definition can hold at most 16 applied faults.");',
        "if (faults.Count == 16) break;",
    ),
    ("Distillation.cs", "tools.Any(t => t.Gather == true)", "false"),
    (
        "Distillation.cs",
        'writer.WriteNumber("trials", 1);',
        'writer.WriteNumber("trials", plan.Trials);',
    ),
    (
        "RecordedScript.cs",
        "answered = !stopped.Contains(e.Seq);",
        "answered = !stopped.Contains(-1);",
    ),
    ("RecordedScript.cs", 'e.Name == "provider_error"', 'e.Name == "provider_error-"'),
    ("RecordedScript.cs", '"treatment" => Treatment,', '"treatment" => Control,'),
    (
        "RecordedScript.cs",
        "if (index >= turns.Count) return true;",
        "if (index >= turns.Count) return false;",
    ),
    (
        "RecordedScript.cs",
        "if (found != expected.Tools.Count) return true;",
        "if (expected.Tools.Except(observed).Any()) return true;",
    ),
    (
        "Runner.cs",
        'if (experiment.Script?.Diverged(observation.Arm, observation.Events) == true) issues.Add("diverged");',
        "",
    ),
    (
        "Runner.cs",
        'string outcome = issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
        'string outcome = issues.Contains("diverged") ? "Inconclusive" : issues.Any(i => i.StartsWith("check-", StringComparison.Ordinal))',
    ),
    (
        "Run.cs",
        "if (plan.Script?.Diverged(row.Arm, row.Events) == true)",
        'if (row.Issues.Contains("diverged"))',
    ),
    (
        "Adapters/ScriptedModel.cs",
        "int index = Interlocked.Increment(ref next) - 1;",
        "int index = Interlocked.Increment(ref next);",
    ),
    (
        "Adapters/ScriptedModel.cs",
        "new ToolCall(name, arguments(name))",
        "new ToolCall(name, null)",
    ),
    ("Experiment.cs", "turns.GetArrayLength() > 256", "turns.GetArrayLength() > 257"),
    ("Experiment.cs", "turn.GetArrayLength() > 16", "turn.GetArrayLength() > 17"),
    ("Distillation.cs", "Ms: rule.Ms,", "Ms: rule.Ms + 1,"),
    ("Distillation.cs", 'row.Issues is ["unhandled"] or [.., "exhausted"] || ', ""),
    (
        "RecordedScript.cs",
        "if (expected.Unordered) observed = observed.Order(StringComparer.Ordinal);",
        "",
    ),
    (
        "Runner.cs",
        "if (execute && experiment.Script is { } script)",
        "if (!execute && experiment.Script is { } script)",
    ),
    (
        "Harness.cs",
        "if (definition?.Script is not null || bytes is not null",
        "if (bytes is not null",
    ),
]


def check_dotnet():
    cases = [
        # Search halt and proposal work (ADR 0086), as in Python.
        ("Exploration.cs", "MaxWork = 1_000_000", "MaxWork = 1_000_001"),
        (
            "Exploration.cs",
            "Examined++;",
            "if (current.Current.Effect.Fits(current.Current.Site)) Examined++;",
        ),
        (
            "Exploration.cs",
            "while (Next(poll: Interrupted) is not null)",
            "while (Examined != work && Next(poll: Interrupted) is not null)",
        ),
        (
            "Exploration.cs",
            "latched ? PageEnd : stop?.Invoke() == true;",
            "latched ? PageEnd : false;",
        ),
        (
            "Exploration.cs",
            "latched ? PageEnd : stop?.Invoke() == true;",
            "latched ? false : stop?.Invoke() == true;",
        ),
        (
            "ExplorationReader.cs",
            "string? halt = search.Halt(control, baseline, pending, over, sized);",
            "string? halt = doc.Halt;",
        ),
        ("Exploration.cs", "work ??= resume.Work;", ""),
        ("Exploration.cs", "work < resume.Examined", "work < resume.Candidates.Count"),
        # Parallel and resumed searches (ADR 0074). Reorder whole candidate
        # tasks, not just their results, as each worker finishes.
        (
            "Exploration.cs",
            "                var (faults, execution) = flight.Peek();\n",
            "                if (flight.Count > 1)\n"
            "                {\n"
            "                    var done = await Task.WhenAny(flight.Select(f => f.Work)).ConfigureAwait(false);\n"
            "                    var order = flight.OrderBy(f => f.Work == done ? 0 : 1).ToArray();\n"
            "                    flight.Clear();\n"
            "                    foreach (var item in order) flight.Enqueue(item);\n"
            "                }\n"
            "                var (faults, execution) = flight.Peek();\n",
        ),
        (
            "Exploration.cs",
            "if (parallel is < 1 or > 64)",
            "if (parallel is < 1 or > 65)",
        ),
        (
            "Exploration.cs",
            "if (resume.Variant != variant)\n"
            '                throw new ArgumentException("The resume variant differs from the requested variant.", nameof(resume));',
            "",
        ),
        ("Exploration.cs", "if (search.BecameSuperset(faults)) continue;", ""),
        # A stop a running arm saw holds for the search, and a resume measures
        # the compact form its search bounded (#85).
        (
            "Runner.cs",
            "handlers, halted ?? stop, cancellationToken",
            "handlers, stop, cancellationToken",
        ),
        (
            "Exploration.cs",
            "resume.ToJson(indented: false)",
            "resume.ToJson(indented: true)",
        ),
        (
            "Harness.cs",
            "if (seen.TryGetValue(value, out _))",
            'if (what == "environment" && seen.TryGetValue(value, out _)) return;\n'
            "        if (seen.TryGetValue(value, out _))",
        ),
        # Moved findings must satisfy alignment, precedence, subset and claiming.
        (
            "SearchComparison.cs",
            "return common == wholeLcs;",
            "return common == wholeLcs || wholeLcs >= 0;",
        ),
        (
            "SearchComparison.cs",
            "if (matchedEarlier.Contains(earlier.Number)) continue;",
            "if (matchedEarlier.Contains(earlier.Number) && laterFindings.Count == 0) continue;",
        ),
        (
            "SearchComparison.cs",
            "!Broken(later.Candidate).IsSubsetOf(Broken(earlier.Candidate))",
            "!Broken(later.Candidate).IsSubsetOf(Broken(later.Candidate))",
        ),
        (
            "SearchComparison.cs",
            "if (claimedLater.Contains(later.Finding)",
            "if (claimedLater.Contains(-later.Finding)",
        ),
        (
            "SearchComparison.cs",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, fault.Value, fault.Calls)",
            'new FaultIdentity(fault.Operation, "", fault.Agent, fault.Ms, fault.Value, fault.Calls)',
        ),
        (
            "SearchComparison.cs",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, fault.Value, fault.Calls)",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, null, fault.Value, fault.Calls)",
        ),
        (
            "SearchComparison.cs",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, fault.Value, fault.Calls)",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, null, fault.Calls)",
        ),
        (
            "SearchComparison.cs",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, fault.Value, fault.Calls)",
            "new FaultIdentity(fault.Operation, fault.Kind, fault.Agent, fault.Ms, fault.Value, null)",
        ),
        ("SearchComparison.cs", "claimedLater.Add(n);", ""),
        ("Experiment.cs", "Facts: facts,", "Facts: null,"),
        ("Experiment.cs", "Profile: profile,", "Profile: null,"),
        ("Experiment.cs", "Sampling: sampling,", "Sampling: null,"),
        ("Experiment.cs", "Tolerance: tolerance,", "Tolerance: null,"),
        ("Experiment.cs", "Confidence: confidence)", "Confidence: null)"),
        ("Experiment.cs", "{ Domains = domains },", "{ Domains = null },"),
        (
            "SemanticSearch.cs",
            "SemanticRun.Parse(CompactRun(r))",
            "SemanticRun.Parse(Encoding.UTF8.GetBytes(r.GetRawText()))",
        ),
        (
            "SemanticPolicy.cs",
            "claim.Subject, claim.Role, claim.Value",
            "claim.Subject, Predicate, claim.Value",
        ),
        (
            "SemanticAuthority.cs",
            "if (Scope(item) != scope) continue;",
            "if (item.Actor != scope.Item4) continue;",
        ),
        (
            "Trial.cs",
            'else if (committed)\n            {\n                Record("commit"',
            'else if (!committed)\n            {\n                Record("commit"',
        ),
        (
            "Exploration.cs",
            "if (handlers.Count > Registered.MaxKinds)",
            "if (handlers.Count > Registered.MaxKinds + 1)",
        ),
        (
            "Statistics.cs",
            "r.Issues, r.Facts,\n                r.Decisions)",
            "r.Issues, [], [])",
        ),
        ("Runner.cs", "value <= check.Limit", "value < check.Limit"),
        (
            "RefundScenario.cs",
            'variant == "fixed" ? Order',
            'variant != "fixed" ? Order',
        ),
        (
            "Run.cs",
            "if ((!eligible.Contains(target) && !redelivery) ||",
            "if (false ||",
        ),
        (
            "Trial.cs",
            "(!AtCommit || Applications[i] < experiment.Faults[i].Limit)",
            "(true)",
        ),
        (
            "Runner.cs",
            "if (calls.Contains(named)) return true;",
            "if (named >= 0) return true;",
        ),
        (
            "Runner.cs",
            "if (unknown.Contains(named)) return null;",
            "if (unknown.Length < 0) return null;",
        ),
        (
            "Run.cs",
            'if (e.Kind == "commit" && schedule.Lost(',
            "if (true && schedule.Lost(",
        ),
        (
            "Runner.cs",
            'else if (!applied.Contains(i)) yield return $"unexposed-{i}";',
            'else if (applied.Count < 0) yield return $"unexposed-{i}";',
        ),
        (
            "Trial.cs",
            'Exposed(index, applied ? "applied" : "ineffective");',
            'Exposed(index, "applied");',
        ),
        (
            "Trial.cs",
            'if (events.Skip(start).Any(e => e.Kind is not ("note" or "outage" or "release")))',
            "if (start >= 0)",
        ),
        (
            "Run.cs",
            '|| (e.Stop == true && e.Exposure != "applied"',
            "|| (e.Stop == null",
        ),
        (
            "Run.cs",
            'bool ended = row.Issues is ["aborted"] or ["deadline"] or ["infrastructure"] or [.., "exhausted"];',
            "bool ended = row.Issues.Count >= 0;",
        ),
        (
            "Runner.cs",
            "if (experiment.ApiVersion == Experiment.V3) FaultPhases.Refuse(",
            "if (experiment.ApiVersion == Experiment.Version) FaultPhases.Refuse(",
        ),
        (
            "Phases.cs",
            'if (shared == FaultPhase.Admit || (Experiment.IsBuiltIn(faults[i].Kind) && faults[i].Kind != "redeliver"))',
            "if (shared == FaultPhase.Admit)",
        ),
        ("Phases.cs", "&& a.After == b.After;", ";"),
        (
            "Port.cs",
            "trial.CallAsync(operation, call, agent, offers, cancellationToken);",
            "trial.CallAsync(operation, call, agent, null, cancellationToken);",
        ),
        (
            "Trial.cs",
            "(offers ?? FrozenSet<string>.Empty).Where(handlers.ContainsKey)",
            "(offers ?? FrozenSet<string>.Empty)",
        ),
        (
            "Exploration.cs",
            "counts[rule - 1, exposure switch",
            "counts[0, exposure switch",
        ),
        # Call budgets (#77): a calls check counts the calls of its operation (and agent), needs v3, max
        # 0..256 and a registered operation; the call cap turns an arm that breaks one into Failed with exhausted,
        # without facts, unless a defect latched; readers, the search, the statistics, the harness and the
        # command line follow.
        (
            "Experiment.cs",
            'if (version != V3 && Checks.Any(c => c.Kind == "calls"))',
            'if (version != V3 && Checks.Any(c => c.Kind == "calls-"))',
        ),
        (
            "Experiment.cs",
            'Max = Number(item, "max", 0, 256),\n                    Agent = OptionalLabel(item, "agent")',
            'Max = Number(item, "max", 0, 1000000),\n                    Agent = OptionalLabel(item, "agent")',
        ),
        (
            "Runner.cs",
            'else if (experiment.Checks[i] is { Kind: "calls", Operation: { } called }',
            'else if (experiment.Checks[i] is { Kind: "calls-", Operation: { } called }',
        ),
        (
            "Runner.cs",
            "return Made(check, observation.Events) <= check.Max;",
            "return Made(check, observation.Events) < check.Max;",
        ),
        (
            "Runner.cs",
            "(check.Agent is null || e.Agent == check.Agent)",
            "(check.Agent is null || true)",
        ),
        (
            "Runner.cs",
            'else if (trial.Capped && trial.Failure is null && result.Issues is ["aborted"]',
            'else if (trial.Capped && result.Issues is ["aborted"]',
        ),
        (
            "Runner.cs",
            '.Where(p => p.c.Kind == "calls" && Made(p.c, events) > p.c.Max)',
            '.Where(p => p.c.Kind == "calls")',
        ),
        (
            "Trial.cs",
            "                capped = true;\n                Stop();\n            }\n            Transitions(schedule.Entering());",
            "                capped = false;\n                Stop();\n            }\n            Transitions(schedule.Entering());",
        ),
        (
            "Statistics.cs",
            '(r.Issues is ["unhandled"] || r.Issues is [.., "exhausted"])',
            '(r.Issues is ["unhandled"])',
        ),
        (
            "Run.cs",
            ' || row.Issues is ["unhandled"]\n            || row.Issues is [.., "exhausted"];',
            ' || row.Issues is ["unhandled"];',
        ),
        (
            "Run.cs",
            'if (row.Outcome != "Failed" || row.Metrics.Count != 0 || row.Issues.Count < 2',
            "if (row.Metrics.Count != 0 || row.Issues.Count < 2",
        ),
        (
            "Run.cs",
            'if (row.Outcome != "Failed" || row.Metrics.Count != 0 || row.Issues.Count < 2',
            'if (row.Outcome != "Failed" || row.Issues.Count < 2',
        ),
        (
            "Run.cs",
            'if (row.Outcome != "Failed" || row.Metrics.Count != 0 || row.Issues.Count < 2',
            'if (row.Outcome != "Failed" || row.Metrics.Count != 0 || row.Issues.Count < 1',
        ),
        (
            "Run.cs",
            "                || !row.Issues.Take(row.Issues.Count - 1).SequenceEqual(Runner.Exhausted(plan, row.Events))\n",
            "",
        ),
        (
            "Run.cs",
            '(row.Events.Count(e => e.Kind == "call") != plan.MaxCalls && row.Events.Count <= 2028)',
            "false",
        ),
        (
            "ExplorationReader.cs",
            "|unhandled|aborted|deadline|infrastructure|exhausted)\\z",
            "|unhandled|aborted|deadline|infrastructure)\\z",
        ),
        (
            "Exploration.cs",
            'row.Issues is ["unhandled"] or [.., "exhausted"]',
            'row.Issues is ["unhandled"]',
        ),
        ("Exploration.cs", '            blockers.Add("exhausted");\n', ""),
        ("Reports.cs", "+ Runner.Made(c, row.Events),", "+ Runner.Made(c, []),"),
        ("Harness.cs", "        checks.AddRange(Limits());\n", ""),
        (
            "Harness.cs",
            "foreach (var limit in limited)",
            "foreach (var limit in limited.Take(0))",
        ),
        (
            "HarnessReports.cs",
            '            if (check.Kind == "calls")\n',
            '            if (check.Kind == "calls-")\n',
        ),
        (
            "HarnessReports.cs",
            '            if (row.Outcome != "Failed" || row.Issues is [.., "unhandled" or "exhausted"])\n',
            '            if (row.Outcome != "Failed" || row.Issues is [.., "unhandled"])\n',
        ),
        (
            "Additional.cs",
            "while (!answered && (!bounded || tries < 3))",
            "while (!answered && (bounded && false || tries < 3))",
        ),
        # Reconciled facts (#78): the runtime names the running call in each fact, only while its operation runs;
        # readers bound the call by the anchor and require a call that could still run there; the reconciled check
        # ties the facts of a role to the commits of a write.
        (
            "Trial.cs",
            "if (fact is not { Anchor: 0, Call: 0 }) throw",
            "if (fact is not { Anchor: 0 }) throw",
        ),
        (
            "Trial.cs",
            "Call = runningCalls.Contains(call) ? call : 0 }",
            "Call = call }",
        ),
        ("Trial.cs", "                lock (events) runningCalls.Add(attempt);\n", ""),
        (
            "Trial.cs",
            "                lock (events) runningCalls.Remove(admitted);\n",
            "",
        ),
        (
            "Evidence.cs",
            "fact is not { Anchor: 0, Call: 0 } || items.Count >= 64",
            "fact is not { Anchor: 0 } || items.Count >= 64",
        ),
        ("Obligations.cs", "[.. facts.Select(f => f with { Call = 0 })]", "[.. facts]"),
        (
            "Obligations.cs",
            'check.Kind is "count" or "permits" or "reconciled";',
            'check.Kind is "count" or "permits";',
        ),
        ("Obligations.cs", '        "reconciled" => [check.Role!],\n', ""),
        (
            "Obligations.cs",
            'int call = Experiment.Integer(Field(item, "call"), "call", 0, anchor);',
            'int call = Experiment.Integer(Field(item, "call"), "call", 0, 2048);',
        ),
        (
            "Obligations.cs",
            'if (e.Kind is "commit" or "unknown" && e.Name == check.Operation)',
            'if (e.Kind is "commit" or "unknown")',
        ),
        (
            "Obligations.cs",
            '(e.Kind == "commit" ? committed : unknown).Add(e.Call ?? 0);',
            "committed.Add(e.Call ?? 0);",
        ),
        (
            "Obligations.cs",
            "if (f.Role != check.Role) continue;\n            if (f.Call == 0)",
            'if (f.Role == "") continue;\n            if (f.Call == 0)',
        ),
        (
            "Obligations.cs",
            'if (f.Call == 0) return new(false, "unobserved", index);',
            "if (f.Call == 0) continue;",
        ),
        (
            "Obligations.cs",
            "if (f.Call > events.Count || events[f.Call - 1].Name != check.Operation) return",
            "if (f.Call > events.Count) return",
        ),
        (
            "Obligations.cs",
            "if (!committed.Contains(f.Call) && !unknown.Contains(f.Call)) return",
            "if (f.Call < 0) return",
        ),
        (
            "Obligations.cs",
            "if (closed && !committed.IsSubsetOf(named)) return",
            "if (closed && committed.Count < 0) return",
        ),
        (
            "Obligations.cs",
            'return new(false, "unposted", seal);',
            'return new(false, "unposted", 0);',
        ),
        (
            "Obligations.cs",
            'if (unknown.Count != 0 || !closed) return new(null, "open", seal);',
            'if (!closed) return new(null, "open", seal);',
        ),
        (
            "Experiment.cs",
            'Fields(item, "kind", "role", "operation", "closed");',
            'Fields(item, "kind", "role", "operation", "closed", "arm", "max");',
        ),
        (
            "Experiment.cs",
            'Checks.Where(c => c.Kind is "committed" or "reconciled")',
            'Checks.Where(c => c.Kind is "committed")',
        ),
        (
            "Runner.cs",
            'is { Kind: "committed" or "reconciled", Operation: { } operation } writing',
            'is { Kind: "committed", Operation: { } operation } writing',
        ),
        ("Run.cs", "                running.Add(e.Seq);\n", ""),
        (
            "Run.cs",
            "                Leave();\n                End(e);\n                running.Add(e.Seq);\n",
            "                Leave();\n                running.Add(e.Seq);\n",
        ),
        (
            "Run.cs",
            "                End(e);\n                eligible.Remove(target);\n",
            "                eligible.Remove(target);\n",
        ),
        (
            "Run.cs",
            "if (c == e.Call || (c != e.Seq && !deferred.Contains(c)))",
            "if (c == e.Call || c != e.Seq)",
        ),
        (
            "Run.cs",
            "if (c == e.Call || (c != e.Seq && !deferred.Contains(c)))",
            "if (c == e.Call)",
        ),
        (
            "Run.cs",
            "!calls.ContainsKey(f.Call)\n                    || (f.Anchor",
            "(f.Anchor",
        ),
        (
            "Run.cs",
            "f.Anchor >= stopped.GetValueOrDefault(f.Call, 2049)",
            "f.Anchor > stopped.GetValueOrDefault(f.Call, 2049)",
        ),
        (
            "Reports.cs",
            '? $"reconciled {c.Role} with {c.Operation}"',
            '? $"reconciled {c.Role}"',
        ),
        ("Exploration.cs", '                w.WriteNumber("call", f.Call);\n', ""),
        (
            "Additional.cs",
            "i < (idempotent ? 2 : 1) && !refunded;",
            "i < 2 && !refunded;",
        ),
        (
            "Additional.cs",
            "if (key is not null && ledger.Contains(key)) return false;",
            'if (key == "none" && ledger.Contains(key)) return false;',
        ),
        # A v3 search places the definition's outage from each call into its domain and a fail or timeout
        # with a limit above 1 as a failure that lasts from each call of its operation, only from a call every arm
        # made at the same ordinal; that failure contains the fail at its call. A treatment counts once per rule in
        # the exposures, which a reader checks per treatment, and a reader replays the listed ordinals (#76).
        (
            "Exploration.cs",
            '            if (f.Kind == "outage")\n                effects.Add(new Effect("outage"',
            '            if (f.Kind == "outage-")\n                effects.Add(new Effect("outage"',
        ),
        (
            "Exploration.cs",
            'else if (f.Kind is "fail" or "timeout" && f.Limit > 1 && f.Invocation is null)',
            'else if (f.Kind is "fail" or "timeout" && f.Limit > 256 && f.Invocation is null)',
        ),
        (
            "Exploration.cs",
            "        if (experiment.ApiVersion != Experiment.V3) return effects;\n",
            "",
        ),
        (
            "Exploration.cs",
            "                if (effect.Lasts)\n",
            "                if (effect.Lasts && effect.Limit < 0)\n",
        ),
        (
            "Exploration.cs",
            "            foreach (var (rule, exposure) in ShownExposures(row))\n",
            "            foreach (var (rule, exposure) in row.Events\n"
            '                .Where(e => e.Kind == "inject" && e.Exposure is not null).Select(e => (e.Rule, e.Exposure!)))\n',
        ),
        (
            "ExplorationReader.cs",
            '(exposure == "applied" && x.Applied < 1)',
            '(row.Events.Count(e => e.Kind == "inject" && e.Rule == rule && e.Exposure == "applied") > x.Applied)',
        ),
        (
            "Exploration.cs",
            "ordinals[key].Count == 1 ? ordinals[key].Single() : 0);",
            "ordinals[key].Min());",
        ),
        (
            "Exploration.cs",
            "Lasts || Domain is not null ? site.Ordinal > 0",
            "Lasts || Domain is not null ? site.Ordinal > 1",
        ),
        (
            "Exploration.cs",
            "Domain is not null ? Members!.Overlaps(alone) : alone.Contains(site.Operation);",
            "Domain is not null ? alone.Contains(site.Operation) : alone.Contains(site.Operation);",
        ),
        (
            "Exploration.cs",
            "? experiment.Domains.Any(d => d.Name == fault.Domain && d.Operations.Any(alone.Contains))",
            "? experiment.Domains.Any(d => d.Name == fault.Domain && !d.Operations.Any(alone.Contains))",
        ),
        (
            "ExplorationReader.cs",
            "c.Offers.ToHashSet(StringComparer.Ordinal), c.Ordinal,\n                    c.Phase))]);",
            "c.Offers.ToHashSet(StringComparer.Ordinal), 0,\n                    c.Phase))]);",
        ),
        (
            "Exploration.cs",
            "candidates.Count + search.Superset + budget + stopped",
            "candidates.Count + search.Superset + stopped",
        ),
        (
            "Exploration.cs",
            "            return pending;\n",
            "            return Math.Max(0, pending - 1);\n",
        ),
        (
            "ExplorationReader.cs",
            "if (!Extends(n)) continue;",
            "if (n == 0 || !Extends(n)) continue;",
        ),
        # A record states what its host registered, and a reader holds every
        # row and listed call to it and fits its design through the runtime's
        # own validation (ADR 0052).
        (
            "ExplorationReader.cs",
            "|| stated != capability)\n",
            "|| stated != capability && plan.Trials < 0)\n",
        ),
        (
            "Run.cs",
            "&& !registered.Operations.ContainsKey(e.Name)\n",
            "&& registered.Operations.Count < 0\n",
        ),
        (
            "Run.cs",
            "|| capability != OperationKind.Write)))",
            "|| !Enum.IsDefined(capability))))",
        ),
        (
            "Run.cs",
            "if (fit) registered!.Fits(plan);",
            "if (fit && plan.Trials < 0) registered!.Fits(plan);",
        ),
        (
            "Registered.cs",
            "if (!names.SequenceEqual(names.Order(StringComparer.Ordinal))",
            "if (names.Length < 0",
        ),
        (
            "Registered.cs",
            "if (!y.TryGetValue(key, out var other) || other != value)",
            "if (!y.TryGetValue(key, out var other) || other is null)",
        ),
        (
            "Statistics.cs",
            "if (!Equals(run.Registered, first.Registered))",
            "if (!Equals(run.Registered, first.Registered) && runs.Count < 0)",
        ),
        (
            "SearchComparison.cs",
            '.Where(k => !k.StartsWith("perturb.", StringComparison.Ordinal))',
            ".Where(k => k.Length > 0)",
        ),
        (
            "Runner.cs",
            "target.Operations.Count > Registered.MaxOperations",
            "target.Operations.Count > Registered.MaxOperations + 1",
        ),
        # A goal judges only controls; it takes no other value and needs
        # v3 (ADR 0053, #72).
        (
            "Runner.cs",
            'if (check.Arm == "control" && observation.Arm == "treatment") return true;',
            'if (check.Arm == "control" && observation.Arm == "control") return true;',
        ),
        (
            "Experiment.cs",
            'arm.GetString() != "control"))',
            "arm.GetString() is null))",
        ),
        (
            "Experiment.cs",
            "if (version != V3 && Checks.Any(c => c.Arm is not null))",
            "if (version != V3 && Checks.Any(c => c.Arm is not null && c.Limit < 0))",
        ),
        # A fault on an operation tried alone is never combined or extended, and a reader replays the stated
        # operations, which must be registered ones, each once, in ordinal order (ADR 0054, #72).
        (
            "Exploration.cs",
            "&& !candidate.Faults.Any(f => Lone(f, experiment, single));",
            "&& !candidate.Faults.Any(f => Lone(f, experiment, single) && f.Chance < 0);",
        ),
        (
            "Exploration.cs",
            "if (prefix.Length > 0 && effect.Lone(site, alone))",
            "if (prefix.Length > 0 && effect.Lone(site, alone) && site.Invocation < 0)",
        ),
        (
            "ExplorationReader.cs",
            "&& !candidates[n - 1].Faults.Any(f => Runner.Lone(f, plan, single));",
            "&& !candidates[n - 1].Faults.Any(f => Runner.Lone(f, plan, single) && f.Chance < 0);",
        ),
        (
            "ExplorationReader.cs",
            "if (!alone.SequenceEqual(alone.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))",
            "if (alone.Length < 0 && !alone.SequenceEqual(alone.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal))",
        ),
        (
            "ExplorationReader.cs",
            "|| !alone.All(registered.Operations.ContainsKey))",
            "|| alone.Length < 0)",
        ),
        (
            "Exploration.cs",
            "if (lone.Length > 0 && experiment.ApiVersion != Experiment.V3)",
            "if (lone.Length > 0 && experiment.ApiVersion.Length < 0)",
        ),
        (
            "Exploration.cs",
            "if (lone.FirstOrDefault(o => !target.Operations.ContainsKey(o)) is { } unknown)",
            "if (lone.FirstOrDefault(o => o.Length < 0) is { } unknown)",
        ),
        (
            "Exploration.cs",
            "private const int Digits = 14 * 9;",
            "private const int Digits = 13 * 9;",
        ),
        # SARIF as in the Python cases (ADR 0082).
        (
            "Reports.cs",
            '? ("violation", "error", $"{after.Name}: {Explain(row, after)}")',
            '? ("violation", "warning", $"{after.Name}: {Explain(row, after)}")',
        ),
        (
            "Reports.cs",
            'SarifLogs = ["report.sarif", "explore.sarif", "changes.sarif"];',
            'SarifLogs = ["explore.sarif", "changes.sarif"];',
        ),
        (
            "Sarif.cs",
            'b.ToString("X2", CultureInfo.InvariantCulture)',
            'b.ToString("x2", CultureInfo.InvariantCulture)',
        ),
        ("Sarif.cs", "Array.FindIndex(Rules, r => r.Id == rule)", "0"),
        (
            "SearchComparison.cs",
            'Entries().Where(e => e.Kind != "fixed")',
            'Entries().Where(e => e.Kind is not ("fixed" or "new"))',
        ),
        (
            "SearchComparison.cs",
            '.Select((c, i) => ("finding", "error",',
            '.Select((c, i) => ("finding", "warning",',
        ),
        (
            "../Perturb.Cli/Program.cs",
            "Reports.WriteExploration(exploration, directory, options.Sarif ? options.Path : null);",
            "Reports.WriteExploration(exploration, directory, null);",
        ),
        (
            "Arguments.cs",
            'if (name is "--dry-run" or "--sarif" or "--check")',
            'if (name is "--dry-run" or "--check")',
        ),
        # perturb migrate as in the Python cases (ADR 0083).
        (
            "Migration.cs",
            'if (!root.TryGetProperty("sampling", out _)) changes.Add(Sampling);',
            "",
        ),
        (
            "Migration.cs",
            "        changes.AddRange(Earlier(plan));",
            "        if (version == Experiment.Version) changes.AddRange(Earlier(plan));",
        ),
        (
            "Migration.cs",
            'if (field.Name != "apiVersion") field.WriteTo(writer);',
            'if (field.Name is not ("apiVersion" or "script")) field.WriteTo(writer);',
        ),
        (
            "Migration.cs",
            "if (version is not (Experiment.LegacyVersion or Experiment.Version or Experiment.Preview or Experiment.V3))",
            "if (version is not (Experiment.LegacyVersion or Experiment.Version or Experiment.V3))",
        ),
        ("Migration.cs", 'if (f.Kind == "response_loss")', 'if (f.Kind == "fail")'),
        (
            "Migration.cs",
            'else if (f.Kind is not ("fail" or "timeout" or "delay"))',
            'else if (f.Kind is not ("fail" or "timeout" or "delay" or "replace"))',
        ),
        (
            "Migration.cs",
            "!FaultPhases.Apart(faults[i], faults[j], plan.MaxCalls)",
            "true",
        ),
        (
            "Migration.cs",
            '(!Experiment.IsBuiltIn(faults[j].Kind) || faults[j].Kind == "replace")',
            "!Experiment.IsBuiltIn(faults[j].Kind)",
        ),
        ("Migration.cs", "yield return Crashes;", "yield break;"),
        (
            "Migration.cs",
            'if (root.TryGetProperty("design", out _))',
            'if (root.TryGetProperty("desing", out _))',
        ),
        (
            "Migration.cs",
            "public bool Current => Source == Target && Changes.Count == 0;",
            "public bool Current => Source == Target;",
        ),
        (
            "Experiment.cs",
            '                Sampling: "scripted"),',
            '                Sampling: "independent"),',
        ),
        # The freeze of perturb.dev/v3 as in the Python cases (ADR 0092).
        (
            "Run.cs",
            "reader.ValueTextEquals(Experiment.Preview)",
            'reader.ValueTextEquals("perturb.dev/v3alpha2"u8)',
        ),
        (
            "ExplorationReader.cs",
            "if (version == Experiment.Preview) throw new FormatException(Experiment.PreviewEvidence);",
            "",
        ),
        (
            "Experiment.cs",
            "if (version == Preview) throw new FormatException(PreviewDefinition);",
            "",
        ),
        (
            "Experiment.cs",
            "if (!sampled) throw new FormatException(Unsampled);",
            "if (!sampled) return (null, null, null);",
        ),
        (
            "../Perturb.Cli/Program.cs",
            'Reports.IsSemantic(options.Path, "run.json")',
            'Reports.IsSemantic(options.Path + ".none", "run.json")',
        ),
        (
            "../Perturb.Cli/Program.cs",
            'Reports.IsSemantic(options.Path, "explore.json")',
            'Reports.IsSemantic(options.Path + ".none", "explore.json")',
        ),
        # A refusal is one line, whatever name the file holds (#95).
        (
            "../Perturb.Cli/Program.cs",
            "message.Select(c => char.IsControl(c) || c is '\\u2028' or '\\u2029' ? ' ' : c)",
            "message.Select(c => c)",
        ),
        (
            "Migration.cs",
            'sampling: "scripted", profile: new ProfileCase(',
            "profile: new ProfileCase(",
        ),
        ("Migration.cs", "[Sampling, .. Earlier(design)]", "[.. Earlier(design)]"),
        (
            "Migration.cs",
            "GetByteCount(indented) <= Experiment.ByteLimit) return indented;",
            "GetByteCount(indented) <= 0) return indented;",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "else if (output is null && found.Current)",
            "else if (output is null && found.Current && found.Changes.Count > 0)",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "return options.Check && outdated ? 1 : 0;",
            "return options.Check && outdated && false ? 1 : 0;",
        ),
        # An exploration's junit.xml and changes.html, as in the Python cases        # (#72).
        (
            "Reports.cs",
            'outputs.Add(("junit.xml", SearchComparison.ExplorationJUnit(exploration)));',
            'outputs.Add(("junit.txt", SearchComparison.ExplorationJUnit(exploration)));',
        ),
        (
            "SearchComparison.cs",
            '("failure", $"finding-{i + 1}.json", string.Join(\' \', c.Issues))',
            '("skipped", $"finding-{i + 1}.json", string.Join(\' \', c.Issues))',
        ),
        (
            "SearchComparison.cs",
            '("search", e.Control == "violation" ? ("failure", "violation", text)',
            '("search", e.Control == "violation-" ? ("failure", "violation", text)',
        ),
        (
            "SearchComparison.cs",
            'reasons.Add("the search ran no candidate");',
            "reasons.Clear();",
        ),
        (
            "SearchComparison.cs",
            'reasons.Add("every candidate changed nothing");',
            "reasons.Clear();",
        ),
        (
            "SearchComparison.cs",
            "e.Boundary is { Size: > 0 }",
            "e.Boundary is { Size: < 0 }",
        ),
        (
            "SearchComparison.cs",
            'int stalled = e.Candidates.Count(c => c.Verdict == "incomplete");',
            "int stalled = 0;",
        ),
        ("Reports.cs", '("changes.html", page)', '("changes.htm", page)'),
        (
            "Reports.cs",
            '"changes.xml", "changes.html"];',
            '"changes.xml"];',
        ),
        (
            "Exploration.cs",
            "if (manifest is { Count: > 0 } && experiment.ApiVersion != Experiment.V3)",
            "if (manifest is { Count: > 0 } && experiment.ApiVersion.Length < 0)",
        ),
        (
            "Trial.cs",
            'Record("call", operation, agent, gather: concurrent);',
            'Record("call", operation, agent);',
        ),
        (
            "Run.cs",
            'if (e.Gather != null && (e.Kind != "call" || e.Gather != true))',
            "if (e.Gather != null && e.Seq < 0)",
        ),
        # A record never writes null, so a stated field cannot be null.
        (
            "Trial.cs",
            "[JsonConverter(typeof(Stated.Integer))]\n    public int? Call",
            "public int? Call",
        ),
        (
            "ExplorationReader.cs",
            "Result[] rows = n == 0 ? controls",
            "Result[] rows = n == 0 ? controls[..1]",
        ),
        (
            "ExplorationReader.cs",
            "candidates[n - 1].Evidence.Concat(later.GetValueOrDefault(n, []))",
            "candidates[n - 1].Evidence",
        ),
        (
            "ExplorationReader.cs",
            "new CallFacts(e.Gather == true,",
            "new CallFacts(false,",
        ),
        # Not the arms' exposures, which are equivalent as in the Python cases.
        # Fact checks (ADR 0026), as in the Python cases.
        (
            "Obligations.cs",
            "if (check.Max is int most && seen + 1 > most)",
            "if (closed && check.Max is int most && seen + 1 > most)",
        ),
        ("Obligations.cs", "first < index ? first : 0", "first"),
        (
            "Obligations.cs",
            "return (facts[index - 1].Complete, index);",
            "return (true, index);",
        ),
        (
            "Obligations.cs",
            "available[key] = 0;",
            "available[key] = available.GetValueOrDefault(key);",
        ),
        (
            "Obligations.cs",
            'if (!closed) return new(null, "open", index);',
            'if (!closed) return new(false, "unauthorized", index);',
        ),
        ("Obligations.cs", "var key = Key(f, check.Scope);", "var key = Key(f, null);"),
        (
            "Obligations.cs",
            "sealedRoles.Contains(c.Key) && c.Value.Contains(fact.Role)",
            "c.Value.Count < 0",
        ),
        (
            "Obligations.cs",
            "bounds is null ? value != 0 : value < bounds[0] || value > bounds[1]",
            "value < 0",
        ),
        (
            "Trial.cs",
            "observed.Add(fact with { Anchor = anchor, Call =",
            "observed.Add(fact with { Anchor = 0, Call =",
        ),
        (
            "Runner.cs",
            'result = Error("Infrastructure Error", "infrastructure") with { Error = failure };',
            'result = result with { Outcome = "Infrastructure Error", Issues = ["infrastructure"], Error = failure };',
        ),
        (
            "Run.cs",
            "if (terminal && facts.Count != 0)",
            "if (terminal && facts.Count < 0)",
        ),
        (
            "Run.cs",
            "if (!decisions.SequenceEqual(expected))",
            "if (decisions.Count < 0)",
        ),
        # Sampling and tolerance (ADR 0027): each rule of the assurance, the
        # interval and comparison it selects, and every refusal it adds.
        (
            "Statistics.cs",
            ': required is null ? ("incomplete", "no_tolerance")',
            ': required is null ? ("incomplete", "too_few")',
        ),
        (
            "Statistics.cs",
            ': repeated ? ("incomplete", "repeated_seed")',
            ': repeated && evaluated >= required ? ("incomplete", "repeated_seed")',
        ),
        (
            "Statistics.cs",
            ': distinct <= 1 ? ("incomplete", "uniform")',
            ': (distinct ?? 1) <= 1 ? ("incomplete", "uniform")',
        ),
        (
            "Statistics.cs",
            'sampling == "independent" && n > 0 : distinct > 1',
            'sampling == "independent" && distinct > 1 : distinct > 1',
        ),
        (
            "Statistics.cs",
            'if (attrition && result.Verdict == "improved")',
            'if (attrition && result.Verdict == "unknown")',
        ),
        (
            "Run.cs",
            "Perturb.Assurance.Read(run.Assurance) != assurance",
            "Perturb.Assurance.Read(run.Assurance) is null",
        ),
        (
            "Exploration.cs",
            'if (experiment.Sampling == "independent")',
            'if (experiment.Sampling == "unknown")',
        ),
        (
            "ExplorationReader.cs",
            'if (plan.Sampling == "independent")',
            'if (plan.Sampling == "unknown")',
        ),
        (
            "Statistics.cs",
            "if (pooled[0].Sampling is { } sampling)",
            "if (pooled[0].Sampling is { } sampling && pooled.Count < 0)",
        ),
        (
            "Statistics.cs",
            "runs.Select(run => Seed(run) % 10000).Distinct().Count() < runs.Count;",
            "runs.Select(run => Seed(run)).Distinct().Count() < runs.Count;",
        ),
        (
            "Experiment.cs",
            'Number(root, "confidence", 5000, 9999, 9500)',
            'Number(root, "confidence", 5000, 9999, 9000)',
        ),
        ("Additional.cs", "% 10 == 0;", "% 10 == 1;"),
        (
            "Reports.cs",
            'bool gate = assurance?.Reason is "no_tolerance" or "too_few";',
            'bool gate = assurance?.Reason is "unknown";',
        ),
        # The numbered rules of relations, claims and assurances that no control above breaks (#94): an unequal agrees
        # fails, an equal changed misses a treatment and an absent operand misses both; a claim of no call beside an
        # unknown effect is open and one of a call that committed nothing fails. Independent trials keep their own
        # draws, only their runs have an assurance, and it counts, judges and replaces the arms' verdict.
        (
            "Runner.cs",
            "return actual == reference;",
            "return actual == reference ? true : null;",
        ),
        (
            "Runner.cs",
            "return actual == reference ? null : true;",
            "return actual != reference;",
        ),
        (
            "Runner.cs",
            "check.Reference!, out int reference)) return null;",
            "check.Reference!, out int reference)) return false;",
        ),
        (
            "Runner.cs",
            "return calls.Length == 0 && unknown.Length != 0 ? null : calls.Length == 0;",
            "return calls.Length == 0;",
        ),
        ("Runner.cs", "if (named != 0) return false;", "if (named != 0) return null;"),
        (
            "Trial.cs",
            "(experiment.Seed + trial * 1009",
            '(experiment.Seed + (experiment.Sampling == "independent" ? 1 : trial) * 1009',
        ),
        (
            "Run.cs",
            'if (Sampling != "independent") return null;',
            "if (Sampling is null) return null;",
        ),
        (
            "Statistics.cs",
            "while (survive * 10000 > (10000 - confidence) * scale)",
            "while (survive * 10000 >= (10000 - confidence) * scale)",
        ),
        (
            "Statistics.cs",
            'r.Outcome is "Passed" or "Failed" && r.Issues.All(',
            'r.Outcome is "Passed" or "Failed" || r.Issues.All(',
        ),
        (
            "Run.cs",
            'evaluated.Count(r => r.Outcome == "Failed"), null, Arms);',
            'Results.Count(r => r.Outcome == "Failed"), null, Arms);',
        ),
        (
            "Statistics.cs",
            'verdict == "violation" || failed > 0 ?',
            "failed > 0 ?",
        ),
        ("Statistics.cs", '("incomplete", "attrition")', '("incomplete", "too_few")'),
        ("Run.cs", "Verdict => Assurance?.Verdict ?? Arms;", "Verdict => Arms;"),
        # Semantic profiles (ADR 0028): the attested checks, the evidence they
        # keep, the pairing with the trial's control, the injection that must
        # deliver the case, and every refusal a profile adds.
        (
            "Obligations.cs",
            'Reads(check) || check.Kind == "attested";',
            "Reads(check);",
        ),
        (
            "Trial.cs",
            "if (experiment.Facts.Count == 0 && experiment.Profile is null) return;",
            "if (experiment.Facts.Count == 0) return;",
        ),
        (
            "Runner.cs",
            "Declared = experiment.Facts.Count != 0 || experiment.Profile is not null",
            "Declared = experiment.Facts.Count != 0",
        ),
        (
            "Run.cs",
            "if (plan.Facts.Count == 0 && plan.Profile is null)",
            "if (plan.Facts.Count == 0)",
        ),
        (
            "Run.cs",
            'var control = arm == "treatment" ? results[^1].Facts : null;',
            'var control = arm == "treatment" ? results[0].Facts : null;',
        ),
        (
            "Exploration.cs",
            "throw new ArgumentException(Exploration.Profiled, nameof(experiment));",
            "{ }",
        ),
        (
            "ExplorationReader.cs",
            "throw new FormatException(Exploration.Profiled);",
            "{ }",
        ),
        (
            "Semantic.cs",
            'throw new FormatException("The case must be delivered at the '
            "profile's first call.\");",
            "{ }",
        ),
        (
            "Experiment.cs",
            "!Checks.Select(c => c.Name).SequenceEqual(names)",
            "!Checks.Select(c => c.Name).ToHashSet().SetEquals(names)",
        ),
        (
            "Experiment.cs",
            "if (Faults is not [var only] || only != fault)",
            "if (Faults is not [var only])",
        ),
        ("Experiment.cs", "if (Target != name) throw", "if (Target == null) throw"),
        (
            "ScenarioRegistry.cs",
            "if (experiment.Profile is { } profile)",
            'if (experiment.Profile is { } profile && profile.Name == "")',
        ),
        (
            "Experiment.cs",
            'if (Sampling == "independent")\n            throw new '
            'FormatException($"Profile',
            'if (Sampling == "unknown")\n            throw new FormatException($"Profile',
        ),
        ("Semantic.cs", 'decisions[posting] = new(false, "post-count");', "{ }"),
        (
            "Semantic.cs",
            "if (delivery is int at && control != null)",
            'if (delivery is int at && control != null && profile != "proposal.v1")',
        ),
        (
            "Semantic.cs",
            '["refund.v1", "policy.v1", "authority.v1", "proposal.v1"]',
            '["refund.v1", "policy.v1", "authority.v1"]',
        ),
        (
            "Evidence.cs",
            "trial.Observe(fact);\n            return;",
            "return;",
        ),
        (
            "ScenarioRegistry.cs",
            "Semantic.Profiles.Where(p => Semantic.Resolve(p).Simulate != null)",
            "Semantic.Profiles",
        ),
        # Outages in virtual time (ADR 0030): when an outage begins, the calls
        # it fails, each way it ends, the clock and its refusals, and the
        # reader's replay of each.
        (
            "Trial.cs",
            "if (schedule.Covering(operation) is not int down) return",
            "if (schedule.Covering(operation) is not int down || down >= 0) return",
        ),
        (
            "Trial.cs",
            "Where(i => rules[i].Until == name)",
            "Where(i => rules[i].Until == name && i < 0)",
        ),
        (
            "Trial.cs",
            "Where(i => rules[i].End < Calls + 1)",
            "Where(i => rules[i].End < Calls)",
        ),
        (
            "Trial.cs",
            "Applications[index] >= rules[index].Limit",
            "Applications[index] > rules[index].Limit",
        ),
        (
            "Trial.cs",
            "f.Start <= Calls + 1 && Calls + 1 <= f.End",
            "f.Start <= Calls && Calls <= f.End",
        ),
        ("Trial.cs", "due.Time <= target", "due.Time < target"),
        (
            "Trial.cs",
            "running = children.Any(t => !t.IsCompleted) || memberTasks.Any(t => !t.IsCompleted);\n        if (executing.Value == 0",
            "running = children.Count < 0;\n        if (executing.Value == 0",
        ),
        (
            "Trial.cs",
            "if (target > Experiment.ClockLimit) Stop();",
            "if (target < 0) Stop();",
        ),
        (
            "Trial.cs",
            "if (milliseconds is < 0 or > Experiment.ClockLimit)",
            "if (milliseconds is < -1 or > Experiment.ClockLimit)",
        ),
        (
            "Trial.cs",
            "events.Add(experiment.Timed ? e with { Time = schedule.Clock } : e);",
            "events.Add(e with { Time = schedule.Clock });",
        ),
        (
            "Run.cs",
            "if (schedule.Due() is { } lapse && lapse.Time <= time)",
            "if (schedule.Due() is { } lapse && lapse.Time < time)",
        ),
        (
            "Run.cs",
            "if (before == 0 && schedule.Entering().Count != 0)",
            "if (before < 0 && schedule.Entering().Count != 0)",
        ),
        ("Run.cs", "if (time < schedule.Clock) throw", "if (time < 0) throw"),
        (
            "Run.cs",
            '|| e.Agent != "perturb" || e.Time != made.Time)',
            '|| e.Agent != "perturb")',
        ),
        (
            "Run.cs",
            "if (schedule.Covering(e.Name) is int down)",
            "if (schedule.Covering(e.Name) is int down && down < 0)",
        ),
        (
            "Run.cs",
            'if (rule.Kind == "outage") queue = new(schedule.Struck(index));',
            'if (rule.Kind == "outage") schedule.Struck(index);',
        ),
        ("Run.cs", "if (time < reached) throw", "if (time < -1) throw"),
        (
            "Run.cs",
            "queue.Enqueue(schedule.Lapse(passed.Time, passed.Rule));",
            "schedule.Lapse(passed.Time, passed.Rule);",
        ),
        (
            "Run.cs",
            "if (still && queue.Count == 0 && time != schedule.Clock)",
            "if (still && queue.Count < 0 && time != schedule.Clock)",
        ),
        (
            "Run.cs",
            'if (strike && (e.Kind != "inject" || e.Call != current))',
            "if (strike && current < 0)",
        ),
        ("Run.cs", "Transition(e, next);", "Transition(e, next);\n quiet.Clear();"),
        # A completed arm cannot end before the transitions its last mark owes.
        (
            "Run.cs",
            "|| owed != null || queue.Count != 0 || before != 0);",
            "|| owed != null);",
        ),
        (
            "Experiment.cs",
            "if (after is not null && after == until) throw",
            "if (after is not null && after == until && start < 0) throw",
        ),
        (
            "Experiment.cs",
            'if (faults[i].Kind == "outage" && !domains.Any(d => d.Name == faults[i].Domain))',
            'if (faults[i].Kind == "outage" && faults[i].Domain is null)',
        ),
        (
            "Experiment.cs",
            'if (Number(item, "chance", 0, 10000, 10000) != 10000)',
            'if (Number(item, "chance", 0, 10000, 10000) < 0)',
        ),
        (
            "Additional.cs",
            "if (reconcile) wait = Math.Min(2 * wait, 60000);",
            "if (reconcile) wait = Math.Min(wait, 60000);",
        ),
        # A record never writes null: an untimed record's "time": null is a
        # forgery, which the converter refuses and Python's field check too.
        (
            "Trial.cs",
            "[JsonConverter(typeof(Stated.Integer))]\n    public int? Time",
            "public int? Time",
        ),
        # A2A tasks that fail after the work (#39, slice A), caught by A2AWireTests;
        # check_adapters holds the Python half.
        (
            "Adapters/A2AWireHandler.cs",
            "FaultHandler After(string kind) => FaultPhases.Phased(FaultPhase.Response, (context, _) =>",
            "FaultHandler After(string kind) => new FaultHandler((context, _) =>",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "return ValueTask.FromResult(FaultEffect.Continue);",
            "return ValueTask.FromResult(FaultEffect.Fail);",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "var ids = flight.Sent",
            "var ids = true",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "port.Expose(after.Attempt, after.Rule, false);",
            "port.Expose(after.Attempt, after.Rule, true);",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "task ??= Text(part, field);",
            "_ = field;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'response.Content.Headers.ContentType?.MediaType, "text/event-stream",',
            'response.Content.Headers.ContentType?.MediaType, "text/plain",',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "port.Expose(reported.Attempt, reported.Rule, false);",
            "port.Expose(reported.Attempt, reported.Rule, true);",
        ),
        (
            "Adapters/Wire.cs",
            "internal const int Depth = 64;",
            "internal const int Depth = 65;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "catch (InvalidOperationException)\n        {\n            return null;",
            "catch (ArgumentException)\n        {\n            return null;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "if (!Writable(root)) return (default, method, default, Shape.Unwritable);",
            "_ = Writable(root);",
        ),
        (
            "Adapters/Wire.cs",
            "JsonDocument.Parse(body, new JsonDocumentOptions { MaxDepth = Depth });",
            "JsonDocument.Parse(body, new JsonDocumentOptions { MaxDepth = Depth + 1 });",
        ),
        (
            "Adapters/Wire.cs",
            "catch (InvalidOperationException)\n        {\n            // A method that is not Unicode text",
            "catch (ArgumentException)\n        {\n            // A method that is not Unicode text",
        ),
        (
            "Adapters/Wire.cs",
            "internal const int Digits = 4300;",
            "internal const int Digits = 4301;",
        ),
        (
            "Adapters/Wire.cs",
            "!double.IsInfinity(double.Parse(number, CultureInfo.InvariantCulture))",
            "!double.IsNaN(double.Parse(number, CultureInfo.InvariantCulture))",
        ),
        # Task methods that agree with the failed task (#39, slice C).
        (
            "Adapters/A2AWireHandler.cs",
            "            Remember(endpoint, result);",
            "            _ = result;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "        Remember(endpoint, answered);",
            "        _ = answered;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "if (!tasks.TryGetValue((endpoint, asked.Task), out var task))",
            "if (tasks.FirstOrDefault(p => p.Key.Task == asked.Task).Value is not { } task)",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'FrozenSet.Create(StringComparer.Ordinal, "GetTask", "CancelTask", "SubscribeToTask");',
            'FrozenSet.Create(StringComparer.Ordinal, "GetTask", "SubscribeToTask");',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'if (history == 0) result.Remove("history");',
            "_ = history;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "stated.TryGetInt32(out var history) && history >= 0",
            "stated.TryGetInt32(out var history)",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "return stated.ValueKind == JsonValueKind.Number && stated.TryGetInt32",
            "return stated.TryGetInt32",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            '!Writable(root) || !Find(root, "params", out var parameters) ||',
            '!Find(root, "params", out var parameters) ||',
        ),
        ("Adapters/A2AWireHandler.cs", '["code"] = -32002', '["code"] = -32001'),
        (
            "Adapters/A2AWireHandler.cs",
            'is in terminal state: {state}",',
            'is in terminal state: TASK_STATE_FAILED",',
        ),
        # Tasks that a fault canceled or left waiting for input (#84, slice D).
        ("Adapters/A2AWireHandler.cs", "        [Canceled] = After(Canceled),\n", ""),
        (
            "Adapters/A2AWireHandler.cs",
            '        [Canceled] = "TASK_STATE_CANCELED",',
            '        [Canceled] = "TASK_STATE_FAILED",',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            '        [Input] = "TASK_STATE_INPUT_REQUIRED",',
            '        [Input] = "TASK_STATE_WORKING",',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "        flight.State = kind;",
            "        flight.State = AfterCommit;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'if (asked.Method == "CancelTask" && (string?)task["status"]!["state"] == Waiting)',
            'if (asked.Method == "")',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'history.Add(status["message"]!.DeepClone());',
            "_ = status;",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'canceled["status"] = new JsonObject { ["state"] = Ended };',
            'status["state"] = Ended;',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "                tasks[(endpoint, asked.Task)] = canceled;\n",
            "",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "else if (method == Subscribe && state == Waiting)",
            'else if (method == "")',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "Content = method is Streaming or Subscribe",
            "Content = method == Streaming",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            'private const string Ended = "TASK_STATE_CANCELED";',
            'private const string Ended = "TASK_STATE_FAILED";',
        ),
        # A repeated property of a request: its last value counts, in its first place.
        (
            "Adapters/A2AWireHandler.cs",
            '            ["id"] = Node(id),\n            ["result"] = result,',
            '            ["id"] = JsonNode.Parse(id.GetRawText()),\n            ["result"] = result,',
        ),
        (
            "Adapters/A2AWireHandler.cs",
            '["id"] = Node(id) };',
            '["id"] = JsonNode.Parse(id.GetRawText()) };',
        ),
        (
            "Adapters/Wire.cs",
            "foreach (var property in value.EnumerateObject()) node[property.Name] = Node(property.Value);",
            "foreach (var property in value.EnumerateObject())\n"
            "                    if (!node.ContainsKey(property.Name)) node[property.Name] = Node(property.Value);",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "            ? Element(given)",
            "            ? given",
        ),
        # A property name that is not Unicode text is none (#43 review). Wire.cs
        # holds what both handlers read alike in a request (ADR 0051), caught by
        # A2AWireTests and McpWireTests, which the oracle runs together.
        (
            "Adapters/Wire.cs",
            "catch (InvalidOperationException)\n            {\n                continue;",
            "catch (ArgumentException)\n            {\n                continue;",
        ),
        # A write that a late injection held goes after its call ended as a copy
        # taken while the client's exchange was open, without the fields of one
        # connection or those its Connection field names, and a copy in a
        # session that session_lost ended is answered 404 unsent (#105, ADR
        # 0064). Caught by the wire vectors' refunds, fields and events.
        (
            "Adapters/McpWireHandler.cs",
            "? await CompleteAsync(copy, named, token).ConfigureAwait(false)",
            "? await Send(token).ConfigureAwait(false)",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "        if (named is { } session && lost.ContainsKey(session)) "
            "return new HttpResponseMessage(HttpStatusCode.NotFound);\n",
            "",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "? await CompleteAsync(copy, token).ConfigureAwait(false)",
            "? await Send(token).ConfigureAwait(false)",
        ),
        (
            "Adapters/Wire.cs",
            "!Hop.Contains(f.Key) && !named.Contains(f.Key)",
            "!named.Contains(f.Key)",
        ),
        (
            "Adapters/Wire.cs",
            "!Hop.Contains(f.Key) && !named.Contains(f.Key)",
            "!Hop.Contains(f.Key)",
        ),
        ("Adapters/Wire.cs", "named.Add(token.Trim());", "named.Add(token);"),
        # What the MCP wire handler reads alike in a request (#43), caught by
        # McpWireTests; check_adapters holds the Python half.
        (
            "Adapters/McpWireHandler.cs",
            'if (!Writable(message)) return (default, "", default, Shape.Unwritable);',
            "_ = Writable(message);",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '["id"] = Node(id),',
            '["id"] = JsonNode.Parse(id.GetRawText()),',
        ),
        (
            "Adapters/McpWireHandler.cs",
            "            ? Element(given)",
            "            ? given",
        ),
        # An MCP session that a fault lost stays lost (#39), caught by
        # McpWireTests; check_adapters holds the Python half.
        (
            "Adapters/McpWireHandler.cs",
            "if (named is { } stale && lost.ContainsKey(stale))",
            'if (named is { } stale && lost.ContainsKey((stale.Endpoint, "")))',
        ),
        (
            "Adapters/McpWireHandler.cs",
            "if (named is { } ended) lost.TryAdd(ended, 0);",
            "if (named is { } ended) lost.TryRemove(ended, out _);",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "                port.Expose(lost.Attempt, lost.Rule, false);\n",
            "                port.Expose(lost.Attempt, lost.Rule, false);\n"
            "                if (named is { } masked) this.lost.TryAdd(masked, 0);\n",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "if (values.Count != 1) return null;",
            "if (values.Count == 0) return null;",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "var value = values[0].Trim(' ', '\\t');",
            "var value = values[0];",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "if (value.Length == 0 || value.Any(",
            "if (value.Any(",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "c < '!' ||",
            "c < ' ' ||",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "|| c > '~')",
            "|| c > '\\x7f')",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "return Endpoint(uri) is { } endpoint",
            'return Endpoint(new Uri(uri, "/")) is { } endpoint',
        ),
        # rpc_error and paged tools/list results (#84 slice C), caught by
        # McpWireTests and McpToolsTests; check_adapters holds the Python half.
        (
            "Adapters/McpWireHandler.cs",
            "                if (flight.Erred is { } unsent) port.Expose(unsent.Attempt, unsent.Rule, false);\n",
            "",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "            if (flight.Erred is { } unseen) port.Expose(unseen.Attempt, unseen.Rule, false);\n",
            "",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "if (Calling.Value is { } flight) flight.Replaced = true;",
            "_ = Calling.Value;",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '            if (reply == "error") return (response, false);\n',
            "",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "            if (Swapped(text, error) is not { } swapped) return (response, false);\n            body = swapped;",
            "            body = Swapped(text, error) ?? error;",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '        else throw new FormatException($"an answer of type \'{(media.Length > 0 ? media : "none")}\'");',
            "        else return (response, false);",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '            if (reply is null) throw new FormatException("the JSON answer is not a JSON-RPC response");',
            "            if (reply is null) return (response, false);",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '            if (reply == "error") return null;\n',
            "",
        ),
        (
            "Adapters/McpWireHandler.cs",
            "            if (reply is null) continue;",
            "            if (reply is null && match.Index < 0) continue;",
        ),
        (
            "Adapters/McpWireHandler.cs",
            '        refusal["id"] = Node(id);',
            '        refusal["id"] = null;',
        ),
        (
            "Adapters/McpWireHandler.cs",
            'if (!placed) kept.Add("data: " + error);',
            'if (!placed) kept.Add("data:" + error);',
        ),
        (
            "Adapters/McpWireHandler.cs",
            "using var document = JsonDocument.Parse(text, new JsonDocumentOptions { MaxDepth = Depth });",
            "using var document = JsonDocument.Parse(text, new JsonDocumentOptions { MaxDepth = Depth + 1 });",
        ),
        (
            "Adapters/McpTools.cs",
            "        if (cursor && n == count)",
            "        if (cursor && n > count)",
        ),
        (
            "Adapters/McpTools.cs",
            "        if (!cursor && n < count)",
            "        if (!cursor && n < 0)",
        ),
        (
            "Adapters/McpTools.cs",
            "            pages = each.Count > 0 && each.All(p => p is not null)\n                ? [.. each.Select(p => p!.Value)]",
            "            pages = each.Any(p => p is not null)\n                ? [.. each.OfType<(bool Cursor, JsonElement Tools)>()]",
        ),
        (
            "Adapters/McpTools.cs",
            "            Paged(cursor is not null, n, listed.Count);",
            "            Paged(false, n, listed.Count);",
        ),
        # The session id among the content's headers, and the endpoint that
        # Wire.cs computes for both handlers as in Python (#39 review, ADR 0051).
        # Uri already decodes unreserved escapes, removes dot segments and writes
        # IPv6 canonically, so those steps have no control here.
        (
            "Adapters/McpWireHandler.cs",
            "            values.AddRange(more);",
            "            _ = more;",
        ),
        (
            "Adapters/Wire.cs",
            "return RemoveDotSegments(builder.ToString()).TrimEnd('/');",
            "return RemoveDotSegments(builder.ToString());",
        ),
        (
            "Adapters/Wire.cs",
            "if (uri.IdnHost.Contains('%', StringComparison.Ordinal)) return null;",
            "if (uri.IdnHost.Length < 0) return null;",
        ),
        (
            "Adapters/Wire.cs",
            "else host = uri.IdnHost.ToLowerInvariant();",
            "else host = uri.Host.ToLowerInvariant();",
        ),
        (
            "Adapters/Wire.cs",
            ".Append(char.ToUpperInvariant(path[i + 1])).Append(char.ToUpperInvariant(path[i + 2]));",
            ".Append(path[i + 1]).Append(path[i + 2]);",
        ),
        (
            "Adapters/Wire.cs",
            "else if (PathCharacters.Contains(c, StringComparison.Ordinal)) builder.Append(c);",
            "else if (c > 0) builder.Append(c);",
        ),
        # An agent's endpoint, computed by the same steps of Wire.cs as above
        # (#44); only what the A2A handler refuses first has a control here.
        (
            "Adapters/A2AWireHandler.cs",
            "!Ascii.IsValid(uri.Host) || ",
            "",
        ),
        (
            "Adapters/A2AWireHandler.cs",
            "if (url.Any(c => c <= ' ' || c == '\\x7f') || ",
            "if (",
        ),
        # The harness (ADR 0037, #72), as in Python.
        (
            "Harness.cs",
            "public bool Faulted(string operation) => trial is not null;",
            "public bool Faulted(string operation) => true;",
        ),
        (
            "Harness.cs",
            "if (seen.TryGetValue(value, out _))",
            "if (seen.TryGetValue(value, out _) && value is null)",
        ),
        (
            "HarnessReports.cs",
            "f.Faults[^1].Operation,\n                f.Unhandled);",
            "f.Faults[^1].Operation,\n                false);",
        ),
        ("Harness.cs", 'string? arm = Goal ? "control" : null;', "string? arm = null;"),
        (
            "Harness.cs",
            "string[] alone = [.. found.Seams.Order(StringComparer.Ordinal)];",
            "string[] alone = [];",
        ),
        (
            "Harness.cs",
            "var identity = Identity(labels, request);",
            "var identity = Identity(new Dictionary<string, string>(), request);",
        ),
        (
            "Harness.cs",
            "cancellationToken, manifest).ConfigureAwait(false);\n"
            "        return new HarnessResult(Name, rules, run, plan);\n    }\n\n    /// <summary>\n"
            "    /// Run a finding again",
            "cancellationToken, null).ConfigureAwait(false);\n"
            "        return new HarnessResult(Name, rules, run, plan);\n    }\n\n    /// <summary>\n"
            "    /// Run a finding again",
        ),
        (
            "Harness.cs",
            "if (tool.Agent is not null && !LabelPattern.IsMatch(tool.Agent))",
            "if (tool.Agent is not null && tool.Agent.Length < 0)",
        ),
        ("Harness.cs", "string caller = agent ?? Agent;", "string caller = Agent;"),
        (
            "Harness.cs",
            "Offer([new Tool(name, description) { Agent = agent }]);",
            "Offer([new Tool(name, description)]);",
        ),
        (
            "Harness.cs",
            'lines.Add(c.Tool.Agent is { } by ? $"{row}  by {by}" : row);',
            "lines.Add(row);",
        ),
        (
            "HarnessReports.cs",
            'by != agent ? $" by {by}" : "");',
            'by != agent ? "" : "");',
        ),
        (
            "HarnessReports.cs",
            'string trying = alone.Count > 0 ? $", trying faults on {string.Join(", ", alone)} only alone" : "";',
            'string trying = "";',
        ),
        (
            "HarnessReports.cs",
            "            if (pending > 0)\n",
            "            if (pending < 0)\n",
        ),
        (
            "Harness.cs",
            'string judged = check.Metric is { } metric ? $"{metric} as " : "";',
            'string judged = "";',
        ),
        (
            "HarnessReports.cs",
            '"min" => $"at least {c.Limit}{(c.Arm == "control" ? " in every control" : "")}",',
            '"min" => $"at least {c.Limit}",',
        ),
        (
            "Harness.cs",
            'observation.Arm == "treatment" ? true',
            'observation.Arm == "never" ? true',
        ),
        ("Harness.cs", "_ when !Counted => throw", "_ when false => throw"),
        # Only a signal this arm raised, alone or as every leaf of an aggregate,
        # is an unhandled fault, and the scenario's own exception survives the
        # join (R-OUT-6, R-OUT-7, #47), as in check's Python half.
        (
            "Trial.cs",
            "lock (signals) return signals.Contains(error);",
            "return error is InjectedFault;",
        ),
        (
            "Trial.cs",
            "return leaves.Count > 0 && leaves.All(Escaped);",
            "return leaves.Count > 0 && leaves.Any(Escaped);",
        ),
        (
            "Trial.cs",
            "return leaves.Count > 0 && leaves.All(Escaped);",
            "return leaves.Count > 1 && leaves.All(Escaped);",
        ),
        (
            "Runner.cs",
            'catch (InvalidOperationException join) { error.Data["Perturb"] = join.Message; }',
            "catch (InvalidOperationException join) { throw new InvalidOperationException(join.Message); }",
        ),
        (
            "Harness.cs",
            "catch (Exception error) when (trial.Escaped(error))",
            "catch (Exception error) when (error is InjectedFault)",
        ),
        # A request that ends in the agent's own exception gets no answer, as in
        # check's Python half (#49).
        (
            "Harness.cs",
            "if (options.Answers) checks.Add(",
            "if (!options.Answers) checks.Add(",
        ),
        ("Harness.cs", "trial.Cause = error;", "trial.Cause = error.InnerException;"),
        (
            "Harness.cs",
            "if (answered && harness.options.Answers) trial.Mark(",
            "if ((answered || harness.options.Answers) && harness.options.Answers) trial.Mark(",
        ),
        (
            "Runner.cs",
            "result = result with { Error = result.Error ?? trial.Cause };",
            "result = result with { Error = result.Error };",
        ),
        (
            "HarnessReports.cs",
            "lines.AddRange(FailedControl(e));",
            "lines.AddRange(FailedControl(e).Take(0));",
        ),
        (
            "HarnessReports.cs",
            'if (e is { Kind: "mark", Name: Harness.Answered } && who.Length == 0) break;',
            'if (e is { Kind: "mark", Name: Harness.Answered } && who.Length < 0) break;',
        ),
        (
            "HarnessReports.cs",
            " ? text : Authored.Cause(error);",
            " ? text : text;",
        ),
        (
            "HarnessReports.cs",
            "&& leaves.All(e => e is InjectedFault) =>",
            "&& leaves.All(e => e is HarnessException) =>",
        ),
        (
            "Adapters/ScriptedModel.cs",
            "? value.GetValue<string>() : text;",
            "? text : text;",
        ),
        # A placement that changed nothing is ineffective, as in check's
        # Python half (#50).
        (
            "Exploration.cs",
            '.All(e => e.Exposure == "ineffective");',
            '.All(e => e.Exposure != "applied");',
        ),
        (
            "Exploration.cs",
            ': !Complete || !Candidates.Any(c => c.Verdict == "passed") || Candidates.Any(c => c.Verdict == "incomplete")',
            ': !Complete || Candidates.Count == 0 || Candidates.Any(c => c.Verdict == "incomplete")',
        ),
        (
            "Exploration.cs",
            ': Ineffective(result.Results, experiment.Trials) ? "ineffective" : "incomplete";',
            ': Ineffective(result.Results, experiment.Trials) ? "incomplete" : "incomplete";',
        ),
        (
            "Exploration.cs",
            'candidates.Count(c => c.Verdict == "ineffective"),',
            'candidates.Count(c => c.Verdict == "inconclusive"),',
        ),
        (
            "ExplorationReader.cs",
            "&& t == new Treatments(0, 0, trials) && c.Exposures.All(x => x.Unknown == 0);",
            "&& t == new Treatments(0, 0, trials) && c.Exposures.All(x => x.Unknown >= 0);",
        ),
        (
            "ExplorationReader.cs",
            '|| (c.Verdict == "ineffective" && !unchanged)',
            '|| (c.Verdict == "ineffective" && !unchanged && passing)',
        ),
        (
            "SearchComparison.cs",
            'else if (after.Candidates.All(c => c.Verdict == "ineffective"))',
            'else if (after.Candidates.All(c => c.Verdict == "incomplete"))',
        ),
        # Comparing two searches (ADR 0039), as in check's Python half.
        (
            "SearchComparison.cs",
            "(Broken(c).IsSubsetOf(Broken(first)) ? persisting : fresh)",
            "(fresh)",
        ),
        (
            "SearchComparison.cs",
            'if (status == "passed") repaired.Add(',
            'if (status != "violation") repaired.Add(',
        ),
        (
            "SearchComparison.cs",
            'fresh.Count > 0 || after.Control == "violation" ? "violation"',
            'fresh.Count > 0 ? "violation"',
        ),
        (
            "SearchComparison.cs",
            'if (!after.Complete) reasons.Add("the budget or a stop ended the later search");',
            'if (!after.Complete) reasons.Add("the later search ran no candidate");',
        ),
        (
            "SearchComparison.cs",
            '$"{f.Operation}\\u0000{f.Kind}\\u0000{f.Agent}',
            '$"{f.Operation}\\u0000{f.Agent}',
        ),
        (
            "SearchComparison.cs",
            "after.Design.Definition(redact: true)))",
            "before.Design.Definition(redact: true)))",
        ),
        (
            "Reports.cs",
            '("pool.json", "pool.json", "any"),\n                ("explore.json", "explore.json", "any")\n',
            '("pool.json", "pool.json", "any")\n',
        ),
        (
            "SearchComparison.cs",
            '("failure", "new", $"before:',
            '("error", "new", $"before:',
        ),
        (
            "Reports.cs",
            '"pool.json", "changes.json", "changes.xml", "changes.html"]',
            '"pool.json", "changes.xml", "changes.html"]',
        ),
        # What the earlier search could not see (#53), as in check's Python half.
        (
            "SearchComparison.cs",
            "(Broken(c).IsSubsetOf(Broken(first)) ? persisting : fresh)",
            "(persisting)",
        ),
        (
            "SearchComparison.cs",
            "found.Where(f => f.Set.IsSubsetOf(held))",
            "found.Where(f => f.Set.IsSupersetOf(held))",
        ),
        (
            "SearchComparison.cs",
            "if (!Broken(c).IsSubsetOf(broken)) ++hidden;",
            "if (broken.Count < 0) ++hidden;",
        ),
        (
            "SearchComparison.cs",
            "            return held;\n",
            "            return Set(c.Faults);\n",
        ),
        ("SearchComparison.cs", " && s.Ordinal == f.Start)", ")"),
        ("SearchComparison.cs", "Key(c.Faults.Take(i))", "Key(c.Faults.Take(i + 1))"),
        (
            "SearchComparison.cs",
            "found.Where(f => by.Contains(f.Number))",
            "found.Where(f => f.Number == by[0])",
        ),
        (
            "SearchComparison.cs",
            "c.Faults.Count > before.Depth",
            "c.Faults.Count > after.Depth",
        ),
        (
            "SearchComparison.cs",
            "c.Faults.Count > before.Depth || !before.Complete ||",
            "c.Faults.Count > before.Depth ||",
        ),
        (
            "SearchComparison.cs",
            "c.Faults.Any(f => unregistered.Contains(f.Kind))",
            "c.Faults.Any(f => unregistered.Contains(f.Operation))",
        ),
        (
            "SearchComparison.cs",
            "stalledBefore.Any(part => part.IsSubsetOf(set))",
            "stalledBefore.Any(part => part.SetEquals(set))",
        ),
        (
            "SearchComparison.cs",
            "Site(earlierPrefix[s.After], s.Operation, s.Agent, s.Invocation)",
            "Site(earlierPrefix[s.After], s.Operation, s.Agent, -s.Invocation)",
        ),
        (
            "SearchComparison.cs",
            "varied[Site(laterPrefix[v.After], v.Operation",
            "varied[Site(laterPrefix[0], v.Operation",
        ),
        # A write whose action threw (#51), as in check's Python half; Wire.cs's
        # probe, which both wire handlers call (ADR 0051), is caught by
        # McpWireTests and A2AWireTests, and PerturbTools' by check_http_dotnet.
        (
            "Trial.cs",
            "if (receipt.Error is { } failure && experiment.ApiVersion != Experiment.V3)",
            'if (receipt.Error is { } failure && experiment.ApiVersion == "none")',
        ),
        (
            "Trial.cs",
            "if (receipt.Error is { } thrown) ExceptionDispatchInfo.Throw(thrown);",
            "if (receipt.Error is { } thrown && receipt.IsUnknown) ExceptionDispatchInfo.Throw(thrown);",
        ),
        (
            "Adapters/Wire.cs",
            "try { return !Equals(before, await probe(token).ConfigureAwait(false)); }",
            "try { return Equals(before, await probe(token).ConfigureAwait(false)); }",
        ),
        (
            "Adapters/Wire.cs",
            "catch (Exception) { return null; }",
            "catch (Exception) { return false; }",
        ),
        # A refused label or work on an ended trial latches (#52), as in check's Python half.
        (
            "Trial.cs",
            "        Labelled(agent);\n        if (executing.Value != 0)",
            "        if (executing.Value != 0)",
        ),
        *(
            (
                "Trial.cs",
                f'Labelled(name);\n            Labelled(agent);\n            Record("{kind}"',
                f"Experiment.ValidateLabel(name);\n            Experiment.ValidateLabel(agent);\n"
                f'            Record("{kind}"',
            )
            for kind in ("mark", "note")
        ),
        (
            "Trial.cs",
            'if (completed) throw Fail(new InvalidOperationException("Trial has ended."));\n        if (stopped',
            'if (completed) throw new InvalidOperationException("Trial has ended.");\n        if (stopped',
        ),
        (
            "Trial.cs",
            'if (completed) throw Fail(new InvalidOperationException("Trial has ended."));\n        using var',
            'if (completed) throw new InvalidOperationException("Trial has ended.");\n        using var',
        ),
        # An exploration's baseline runs and reads the definition's controls only (#54).
        (
            "Exploration.cs",
            "RunArmsAsync(experiment, controls: true)",
            "RunArmsAsync(experiment)",
        ),
        (
            "Runner.cs",
            'controls ? ["control"] : new[] { "control", "treatment" }',
            'controls ? new[] { "control", "treatment" } : new[] { "control", "treatment" }',
        ),
        (
            "Run.cs",
            '&& row.Outcome == "Passed" && !controls) arm',
            '&& row.Outcome == "Passed") arm',
        ),
        (
            "ExplorationReader.cs",
            'JsonElement.Parse("{}")), controls: true, registered).Results',
            'JsonElement.Parse("{}")), given: registered).Results',
        ),
        # A request cancelled while its call owes an injection ends its arm (#48).
        (
            "Trial.cs",
            "                    Interrupt();\n                    throw;",
            "                    if (completed) Interrupt();\n                    throw;",
        ),
        (
            "Trial.cs",
            "if (interrupted) throw Fail(",
            "if (interrupted && completed) throw Fail(",
        ),
        ("Trial.cs", "owed = later;", "owed = later && false;"),
        (
            "Trial.cs",
            "held it so far (#48).\n                    lock (events)\n                        if (events",
            "held it so far (#48).\n                    lock (events)\n                        if (held && events",
        ),
        # The canonical definition writes the domains in ordinal order (#56).
        (
            "Experiment.cs",
            "return domains.OrderBy(d => d.Name, StringComparer.Ordinal).ToList().AsReadOnly();",
            "return domains.AsReadOnly();",
        ),
        # SimLedger: replay, payload, revision, lag and key expiry (#92).
        (
            "SimLedger.cs",
            "new Receipt<Entry>(existing, false)",
            "new Receipt<Entry>(existing, true)",
        ),
        (
            "SimLedger.cs",
            "existing.Subject, existing.Amount, existing.Actor",
            "existing.Subject, existing.Amount, actor",
        ),
        (
            "SimLedger.cs",
            "expectedRevision != Revision",
            "expectedRevision != Revision && key is null",
        ),
        ("SimLedger.cs", "trial.Clock.Now - lagMs", "trial.Clock.Now"),
        (
            "SimLedger.cs",
            "trial.Clock.Now - entry.CommittedAt < keyTtlMs",
            "trial.Clock.Now - entry.CommittedAt <= keyTtlMs",
        ),
        # Each command claims its folder before it reads or runs anything, and
        # ordinary and semantic outputs refuse each other's folders (#57).
        (
            "../Perturb.Cli/Program.cs",
            '            Reports.Claim(directory, "exploration");\n',
            "",
        ),
        (
            "../Perturb.Cli/Program.cs",
            'if (command != "run" || !options.DryRun) Reports.Claim(directory, "report");',
            "",
        ),
        (
            "../Perturb.Cli/Program.cs",
            '            if (writing) Reports.Claim(directory, "semantic");\n',
            "",
        ),
        # A reader refuses an invalid input before it writes anything: the
        # matrix of conformance/invalid-inputs.json (#95).
        (
            "../Perturb.Cli/Program.cs",
            '            Reports.Claim(directory, "pool");\n',
            '            Reports.Claim(directory, "pool");\n'
            "            Directory.CreateDirectory(directory);\n",
        ),
        (
            "../Perturb.Cli/Program.cs",
            '"perturb-changes";\n            Reports.Claim(directory, "comparison");\n',
            '"perturb-changes";\n            Reports.Claim(directory, "comparison");\n'
            "            Directory.CreateDirectory(directory);\n",
        ),
        (
            "../Perturb.Cli/Program.cs",
            'if (command != "run" || !options.DryRun) Reports.Claim(directory, "report");\n',
            'if (command != "run" || !options.DryRun) Reports.Claim(directory, "report");\n'
            '            if (command is "report" or "compare") Directory.CreateDirectory(directory);\n',
        ),
        # The reader rules of the contract (V-*), each broken by a case of
        # conformance/invalid-inputs.json that no other check refuses (#95).
        (
            "Run.cs",
            "var run = JsonSerializer.Deserialize(utf8, Json.Contract<Record>())",
            'var run = JsonSerializer.Deserialize(utf8.StartsWith("\\uFEFF"u8) ? utf8[3..] : utf8, '
            "Json.Contract<Record>())",
        ),
        (
            "Run.cs",
            "AllowDuplicateProperties = false,",
            "AllowDuplicateProperties = true,",
        ),
        (
            "Run.cs",
            'if (value is < 0 or > 1_000_000) throw new FormatException("Invalid metric.");',
            'if (value is < 0) throw new FormatException("Invalid metric.");',
        ),
        (
            "Run.cs",
            "UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,",
            "UnmappedMemberHandling = JsonUnmappedMemberHandling.Skip,",
        ),
        ("Run.cs", "if (manifest.Count == 40 ||", "if (manifest.Count == 41 ||"),
        (
            "Experiment.cs",
            '[GeneratedRegex(@"\\A[A-Za-z][A-Za-z0-9_.-]{0,63}\\z")]',
            '[GeneratedRegex(@"\\A[A-Za-z][A-Za-z0-9_. -]{0,63}\\z")]',
        ),
        (
            "Runner.cs",
            '[GeneratedRegex(@"\\A[ -~]{1,128}\\z")]',
            '[GeneratedRegex(@"\\A[ -~]{1,129}\\z")]',
        ),
        (
            "Run.cs",
            "if (plan.Name != run.Name || plan.Target != run.Target",
            "if (plan.Target != run.Target",
        ),
        (
            "Run.cs",
            'if (trial > plan.Trials || row.Trial != trial || row.Arm != arm || arm == "ended")',
            'if (trial > plan.Trials || row.Trial != trial || arm == "ended")',
        ),
        (
            "Run.cs",
            'if (arm == "treatment" || (arm != "ended" && trial != plan.Trials + 1))',
            'if (arm == "treatment")',
        ),
        (
            "Run.cs",
            "if (e == null || e.Seq != ++sequence\n"
            '                || e.Kind is not ("call" or "commit" or "unknown"',
            "if (e == null || e.Seq != ++sequence && false\n"
            '                || e.Kind is not ("call" or "commit" or "unknown"',
        ),
        ("Run.cs", "|| run.Verdict.GetString() != parsed.Verdict))", "|| false))"),
        (
            "Statistics.cs",
            "        if (!JsonElement.DeepEquals(before.ExecutableDesign(), after.ExecutableDesign()))\n"
            '            throw new ArgumentException("Compare records made with the same executable '
            'experiment definition.", nameof(after));\n',
            "",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "if (name.Length > 13 && name[8..^5].All(char.IsAsciiDigit)) obsolete.Add(name);",
            'if (name is "finding-1.json" or "finding-2.json") obsolete.Add(name);',
        ),
        (
            "Reports.cs",
            '("explore.json", "explore.json", "any"), ("a semantic run.json", "run.json", "v2")]',
            '("explore.json", "explore.json", "any")]',
        ),
        ("Reports.cs", '"explore.json", "v2")', '"explore.json", "any")'),
        (
            "Reports.cs",
            '("run.json of another command", "run.json", "other")',
            '("run.json of another command", "run.json", "v2")',
        ),
        (
            "Reports.cs",
            ', ("changes.json", "changes.json", "any")',
            "",
        ),
        (
            "Reports.cs",
            '(kind == "v2") == IsSemantic(path, name)',
            'kind == "v2" && IsSemantic(path, name)',
        ),
        ("Reports.cs", "Path.Exists(path) && (kind", "File.Exists(path) && (kind"),
        ("Reports.cs", "            if (read > limit) return false;\n", ""),
        (
            "Reports.cs",
            '            if (data.Span.StartsWith("\\uFEFF"u8)) data = data[3..];\n',
            "",
        ),
        (
            "Reports.cs",
            "            if (!System.Text.Unicode.Utf8.IsValid(data.Span)) return false;\n",
            "",
        ),
        (
            "HarnessReports.cs",
            ".Select(v => (v.Operation, v.Agent, v.Invocation))",
            "",
        ),
        # Cases (#72), as in Python.
        (
            "HarnessReports.cs",
            "search.Write(Path.Combine(directory, key));",
            "search.Write(directory);",
        ),
        (
            "HarnessReports.cs",
            '            foreach (var (key, _) in ordered) Reports.Claim(Path.Combine(directory, key), "exploration");\n',
            "",
        ),
        (
            "HarnessReports.cs",
            'new[] { "run.json", "pool.json", "explore.json", "campaign.json" }',
            "Array.Empty<string>()",
        ),
        (
            "Harness.cs",
            "string.Equals(n, name, StringComparison.OrdinalIgnoreCase)",
            "string.Equals(n, name, StringComparison.Ordinal)",
        ),
        (
            "Harness.cs",
            "if (name.EndsWith('.') || Device.IsMatch(name))",
            "if (name.EndsWith('.'))",
        ),
        (
            "HarnessReports.cs",
            "Findings = [.. Order.SelectMany(s => s.Findings)];",
            "Findings = [];",
        ),
        (
            "HarnessReports.cs",
            '{(Case is null ? file : $"{Case}/{file}")}',
            "{file}",
        ),
        (
            "HarnessReports.cs",
            'seen.Contains("violation") ? "violation"',
            'seen.Contains("never") ? "violation"',
        ),
        # One command-line grammar and the same bytes in the three command
        # lines (#58, ADR 0046).
        (
            "Arguments.cs",
            '@"\\A(?:-[0-9]+|-[0-9]*\\.[0-9]+)\\z"',
            '@"\\A-[0-9]+\\z"',
        ),
        ("Arguments.cs", " || arg.Contains(' ')", ""),
        (
            "Arguments.cs",
            '                if (arg is "-h" or "--help") throw new HelpException();\n',
            "",
        ),
        (
            "Arguments.cs",
            "                    unknown.Add((i, arg));\n                    continue;\n",
            '                    throw new UsageException($"unrecognized arguments: {arg}");\n',
        ),
        (
            "Arguments.cs",
            "!Whole().IsMatch(text))",
            "!Whole().IsMatch(text.TrimStart('+')))",
        ),
        (
            "Arguments.cs",
            '@"\\A[ \\t\\n\\v\\f\\r]*\\z"',
            '@"\\A\\z"',
        ),
        (
            "Arguments.cs",
            "if (a != b) return a < b ? -1 : 1;",
            "if (x[i] != y[j]) return x[i] < y[j] ? -1 : 1;",
        ),
        (
            "Arguments.cs",
            '"--resume", "--out", "--stop-file",\n                "--manifest", "--alone", "--sarif"],',
            '"--resume", "--out",\n                "--manifest", "--alone", "--sarif"],',
        ),
        (
            "../Perturb.Cli/Program.cs",
            'if (command == "--version")',
            'if (command == "--versions")',
        ),
        # The messages of an invalid choice (ADR 0049).
        (
            "../Perturb.Cli/Program.cs",
            '(choose from {string.Join(", ", Names)})',
            '(choose from {string.Join(",", Names)})',
        ),
        (
            "../Perturb.Cli/Program.cs",
            'Directory.GetFiles(source, "*.json")',
            'Directory.GetFileSystemEntries(source, "*.json")',
        ),
        (
            "../Perturb.Cli/Program.cs",
            "?? 1;\n            string? stopFile = options.StopFile is { } given ? Path.GetFullPath(given) : null;",
            "?? 1;\n            string? stopFile = null;",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "if (Console.IsOutputRedirected)\n",
            "if (Console.IsOutputRedirected && args.Length < 0)\n",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "=> PythonJson.Write(json, PythonJson.Layout.Spaced);",
            "=> json;",
        ),
        ("PythonJson.cs", "if (power is < -4 or >= 16)", "if (power is < -5 or >= 17)"),
        (
            "PythonJson.cs",
            "if (c is >= ' ' and <= '~') text.Append(c);",
            "if (c is >= ' ' and <= '\\u00ff') text.Append(c);",
        ),
        ("PythonJson.cs", '((int)c).ToString("x4",', '((int)c).ToString("X4",'),
        ("PythonJson.cs", ': raw == "-0" ? "0" : raw);', ": raw);"),
        ("PythonJson.cs", "IndexOfAny('.', 'e', 'E')", "IndexOfAny('e', 'E')"),
        (
            "PythonJson.cs",
            ".Append(' ', 2 * (depth + 1));",
            ".Append(' ', 4 * (depth + 1));",
        ),
        (
            "PythonJson.cs",
            'text.Append(layout == Layout.Spaced ? ", " : ",");',
            'text.Append(",");',
        ),
        (
            "PythonJson.cs",
            'text.Append(layout == Layout.Compact ? ":" : ": ");',
            'text.Append(":");',
        ),
        (
            "Run.cs",
            '"design", "registered", "verdict", "assurance", "manifest"];',
            '"design", "registered", "manifest", "verdict", "assurance"];',
        ),
        (
            "Run.cs",
            '"name", "target", "hypothesis", "faults",',
            '"apiVersion", "name", "target", "hypothesis", "faults",',
        ),
        (
            "Statistics.cs",
            "new JsonSerializerOptions { Converters = { new PythonJson.FloatConverter() } }.Generated();",
            "new JsonSerializerOptions().Generated();",
        ),
        (
            "Reports.cs",
            "return \"<?xml version='1.0' encoding='utf-8'?>\\n\"",
            'return "<?xml version=\\"1.0\\" encoding=\\"utf-8\\"?>\\n"',
        ),
        (
            "Reports.cs",
            'return $"<{tag}{attrs} />";',
            'return $"<{tag}{attrs}></{tag}>";',
        ),
        ("Reports.cs", 'before?.ToJson() ?? "null"', 'before?.ToJson() ?? "{}"'),
        (
            "Reports.cs",
            '("stats.json", Summary(Statistics.Compute(after).ToJson(), v3))',
            '("stats.json", Lines(Statistics.Compute(after).ToJson()))',
        ),
        (
            "Reports.cs",
            '("pool.json", Summary(pool.ToJson(), v3))',
            '("pool.json", Lines(pool.ToJson()))',
        ),
        # The attach harness reproduces only the rules it states, reads a
        # finding as the command line does, refuses an environment or agent
        # whose identity it cannot follow, names the call of each injection and
        # lowers only ASCII letters in a rule id (#59).
        (
            "Harness.cs",
            "foreach (Match word in Words().Matches(text))",
            "foreach (Match word in Words().Matches(text.ToLowerInvariant()))",
        ),
        (
            "Harness.cs",
            "if (!historical && Drift(plan.Checks) is { } drift)",
            "if (historical && Drift(plan.Checks) is { } drift)",
        ),
        (
            "Harness.cs",
            "if (judged.SequenceEqual(stated)) continue;",
            "if (judged.Count > 0) continue;",
        ),
        (
            "Harness.cs",
            "if (check == AnswerCheck || Narrative.Owner(check) is { } owner && ids.Contains(owner)\n",
            "if (check == AnswerCheck || Narrative.Owner(check) is not null\n",
        ),
        ("Harness.cs", "if (answers > 1) return", "if (answers > 2) return"),
        (
            "Harness.cs",
            "if ((answers == 1) != options.Answers)",
            "if ((answers == 1) && !options.Answers)",
        ),
        (
            "Harness.cs",
            "await ReadAsync(path!, cancellationToken).ConfigureAwait(false)",
            "System.Text.Encoding.UTF8.GetBytes(await File.ReadAllTextAsync(path!, cancellationToken).ConfigureAwait(false))",
        ),
        (
            "Harness.cs",
            "if (value.GetType().IsValueType)",
            "if (value.GetType().IsPrimitive)",
        ),
        (
            "Harness.cs",
            "        if (value is null)\n"
            '            throw new HarnessException($"The {what} factory returned null; return a new {what} for each arm")\n'
            "            { Isolation = true };\n"
            "        if (value.GetType().IsValueType)",
            "        if (value!.GetType().IsValueType)",
        ),
        (
            "HarnessReports.cs",
            "var violation = rule.Checks().Contains(check)",
            "var violation = rule.Checks().Count > 0",
        ),
        (
            "HarnessReports.cs",
            "var owner = e.Call is { } call && calls.TryGetValue(call, out var named) ? named : last;",
            "var owner = last;",
        ),
        # The reader binds a deferral's witness to after its call's injections,
        # a call's deferrals to one exposure, a response_loss to its commit's
        # time, a delay past the clock's limit to an abort, a committed check to
        # a write and the proposal's facts to its calls (#61).
        (
            "Run.cs",
            "        if (quiet.Count != 0)\n            throw",
            "        if (quiet.Count < 0)\n            throw",
        ),
        (
            "Run.cs",
            ' && !(e.Kind == "mark" && pending.Count != 0 && held == current)',
            "",
        ),
        (
            "Run.cs",
            "if (!holds.TryAdd(source, e.Exposure) && holds[source] != e.Exposure)",
            "if (!holds.TryAdd(source, e.Exposure) && holds.Count < 0)",
        ),
        (
            "Run.cs",
            "if (owed != null && timed && e.Time != committedAt)",
            "if (owed != null && timed && e.Time < committedAt)",
        ),
        (
            "Run.cs",
            'if (floor > Experiment.ClockLimit && row.Issues is not ["aborted"])',
            'if (floor < 0 && row.Issues is not ["aborted"])',
        ),
        (
            "Run.cs",
            'e is { Kind: "commit" or "unknown" }\n                    && (!registered',
            'e is { Kind: "commit" }\n                    && (!registered',
        ),
        (
            "Experiment.cs",
            '\n                    .Concat(Checks.Where(c => c.Kind is "committed" or "reconciled").Select(c => c.Operation!))',
            "",
        ),
        (
            "Semantic.cs",
            "facts.Any(f => ProposalWire.Contains(f.Role) && f.Anchor != delivery)",
            "facts.Any(f => ProposalWire.Contains(f.Role) && f.Anchor != delivery && delivery < 0)",
        ),
        (
            "Semantic.cs",
            "if (facts[dispatches[0] - 1].Anchor >= owner)",
            "if (facts[dispatches[0] - 1].Anchor < 0 && owner > 0)",
        ),
        (
            "SemanticProposal.cs",
            "            if (dispatches.Concat(postings)",
            "            if (wire.Any(i => At(i).Anchor != (control is null ? 1 : 2)) || dispatches.Concat(postings)",
        ),
        # A candidate's exposed treatments include every one that passed or failed and none that missed, each count
        # is bounded before they are added, an issue names a check or rule the candidate has, the first trial's issues
        # come first and one trial's are all of them, each trial can vary each call, a search stops before its record
        # outgrows what a reader reads, a derived design is not bounded by what run reads, and a finding is compact
        # when indented would not fit and refused when even compact would not (#62).
        (
            "ExplorationReader.cs",
            "if (t.Passed + t.Failed > c.Exposed || c.Exposed + t.Missed > trials)",
            "if (c.Exposed + t.Missed > trials)",
        ),
        (
            "ExplorationReader.cs",
            "if (t.Passed + t.Failed > c.Exposed || c.Exposed + t.Missed > trials)",
            "if (t.Passed + t.Failed > c.Exposed)",
        ),
        (
            "ExplorationReader.cs",
            "if (t.Passed is < 0 || t.Passed > trials || t.Failed is < 0 || t.Failed > trials || t.Missed is < 0\n"
            "            || t.Missed > trials || t.Passed + t.Failed + t.Missed > trials",
            "if (t.Passed + t.Failed + t.Missed > trials",
        ),
        (
            "ExplorationReader.cs",
            "return int.Parse(m.Groups[2].Value, System.Globalization.CultureInfo.InvariantCulture) <= bound;",
            "return bound >= 0;",
        ),
        (
            "ExplorationReader.cs",
            "(evidence.Count > 0 && evidence[0].Trial == 1 && !c.Issues.Take(first.Length).SequenceEqual(first))",
            "(first.Length < 0)",
        ),
        (
            "ExplorationReader.cs",
            "(!c.Issues.SequenceEqual(first)\n                || t != new Treatments(",
            "(t != new Treatments(",
        ),
        (
            "ExplorationReader.cs",
            "(long)(1 + extended.Length) * plan.Trials * plan.MaxCalls",
            "(long)(1 + extended.Length) * plan.MaxCalls",
        ),
        (
            "ExplorationReader.cs",
            "bool sized = !over && doc.Boundary.Omitted is { Size: > 0 };",
            "bool sized = over && doc.Boundary.Omitted is { Size: > 0 };",
        ),
        (
            "Exploration.cs",
            "                if (used + added > limit)",
            "                if (used < 0)",
        ),
        (
            "Exploration.cs",
            "PythonJson.Layout.Compact).Length + Digits;",
            "PythonJson.Layout.Compact).Length + Digits - Digits;",
        ),
        (
            "Experiment.cs",
            "ParseElement(JsonSerializer.SerializeToElement(\n            new Document(ApiVersion, name ?? Name",
            "Parse(JsonSerializer.Serialize(\n            new Document(ApiVersion, name ?? Name",
        ),
        (
            "Reports.cs",
            "if (System.Text.Encoding.UTF8.GetByteCount(indented) <= Experiment.ByteLimit) return indented;",
            "if (indented.Length > 0) return indented;",
        ),
        (
            "Reports.cs",
            "        if (bytes > Experiment.ByteLimit)",
            "        if (bytes < 0)",
        ),
        # The manifest refuses each credential form of conformance/manifest.json
        # and 32 bare hex digits only under a service key; a summary prints only
        # the messages the core wrote (#68, ADR 0050).
        ("Runner.cs", "|ASIA[0-9A-Z]{16}|", "|"),
        ("Runner.cs", "|AIza[0-9A-Za-z_-]{35}|", "|"),
        ("Runner.cs", "|hf_[A-Za-z0-9]{30,}|", "|"),
        ("Runner.cs", "|[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|", "|"),
        ("Runner.cs", "|glpat-[0-9A-Za-z_-]{20,}|", "|"),
        ("Runner.cs", "|npm_[A-Za-z0-9]{36}|", "|"),
        ("Runner.cs", "|[A-Za-z0-9+/]{86}==|", "|"),
        ("Runner.cs", '[^/?#@ ]+@")]', '[^/?#@ ]+@@")]'),
        (
            "Runner.cs",
            '@"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])"',
            '@"[0-9A-Fa-f]{32}"',
        ),
        (
            "Runner.cs",
            "HexKeys.Any(word => key.Contains(word, StringComparison.OrdinalIgnoreCase))",
            "HexKeys.Length > 0",
        ),
        (
            "Runner.cs",
            "key.Contains(word, StringComparison.OrdinalIgnoreCase)",
            "key.Contains(word, StringComparison.Ordinal)",
        ),
        ("Runner.cs", '"api", "service"]', '"api"]'),
        ("Runner.cs", "&& HexValue().IsMatch(value));", '&& HexValue().IsMatch(""));'),
        (
            "Trial.cs",
            '$"Unchanged needs apiVersion {Experiment.V3}."));\n'
            "                                }\n"
            "                                catch (Exception error)\n"
            "                                {\n"
            "                                    Fail(error, authored: false);",
            '$"Unchanged needs apiVersion {Experiment.V3}."));\n'
            "                                }\n"
            "                                catch (Exception error)\n"
            "                                {\n"
            "                                    Fail(error);",
        ),
        (
            "Trial.cs",
            "when (effective.IsCancellationRequested) { throw; }\n"
            "                                catch (Exception error)\n"
            "                                {\n"
            "                                    Fail(error, authored: false);",
            "when (effective.IsCancellationRequested) { throw; }\n"
            "                                catch (Exception error)\n"
            "                                {\n"
            "                                    Fail(error);",
        ),
        (
            "Port.cs",
            "return trial.Fail(error, authored: false);",
            "return trial.Fail(error);",
        ),
        (
            "Authored.cs",
            "=> Marked.TryGetValue(error, out _)",
            "=> !Marked.TryGetValue(error, out _)",
        ),
        (
            "Trial.cs",
            "var signal = Authored.By(new InjectedFault(kind));",
            "var signal = new InjectedFault(kind);",
        ),
        (
            "Runner.cs",
            "throw Authored.By(new InvalidOperationException($\"Metric '{name}' must be an integer from 0 to 1000000.\"));",
            "throw new InvalidOperationException($\"Metric '{name}' must be an integer from 0 to 1000000.\");",
        ),
        (
            "HarnessReports.cs",
            "? text : Authored.Cause(error);",
            '? text : $"{error.GetType().Name}: {error.Message}";',
        ),
        # The host command line, as in Python: progress every tenth candidate,
        # accept only a complete search, a baseline that matches the cases, a
        # gate that compares each named case once and publishes its lines, a
        # finding that reproduces its case within 64 KiB, init --agent that
        # refuses a folder it would overwrite or compile, and a search the
        # harness bounds by a time budget, narrows to the named cases and
        # labels with the caller's manifest (#73, ADR 0057).
        ("Host.cs", "if (ran % Progress != 0) return;", "if (ran < 0) return;"),
        (
            "Host.cs",
            "            if (!found.Complete)\n",
            "            if (found.Complete && !found.Complete)\n",
        ),
        (
            "Host.cs",
            'return Exit(found.Control == "violation" ? "violation" : "incomplete");',
            'return Exit("incomplete");',
        ),
        (
            "Host.cs",
            "if (Path.Exists(Path.Combine(baseline, evidence)))",
            "if (evidence.Length < 0)",
        ),
        (
            "Host.cs",
            '"explore.json")) && !harness.Cases.ContainsKey(folder))',
            '"explore.json")) && folder.Length < 0)',
        ),
        (
            "Host.cs",
            "                if (!File.Exists(path))\n",
            "                if (path.Length < 0)\n",
        ),
        (
            "Host.cs",
            "[.. options.Cases.Distinct(StringComparer.Ordinal)]",
            "[.. options.Cases]",
        ),
        (
            "Host.cs",
            '[$"## Perturb gate: {name} {variant}: {verdict}"',
            '[$"## Perturb gate: {name}: {verdict}"',
        ),
        (
            "Host.cs",
            "? match.Groups[1].Value : null;",
            "? match.Groups[0].Value : null;",
        ),
        ("Host.cs", "if (read > DefinitionLimit)", "if (read > DefinitionLimit + 1)"),
        (
            "Host.cs",
            "if (minutes is < 1 or > Harness.MaxMinutes)",
            "if (minutes is < 1 or > Harness.MaxMinutes + 1)",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "                if (Path.Exists(name))\n",
            "                if (name.Length < 0)\n",
        ),
        (
            "../Perturb.Cli/Program.cs",
            ".FirstOrDefault() is { } source)",
            ".FirstOrDefault(_ => false) is { } source)",
        ),
        ("Harness.cs", "!(m > 0 && m <= Harness.MaxMinutes)", "!(m > 0)"),
        (
            "Harness.cs",
            "&& System.Diagnostics.Stopwatch.GetTimestamp() >= end);",
            "&& end < 0);",
        ),
        (
            "Harness.cs",
            "if (chosen is null || chosen.Contains(name, StringComparer.Ordinal))",
            "if (chosen is null || chosen.Length > 0)",
        ),
        (
            "Harness.cs",
            "new Dictionary<string, string>()) labels[key] = value;",
            "new Dictionary<string, string>()) labels.TryAdd(key, value);",
        ),
        (
            "HarnessReports.cs",
            'if (stopped && first is { Issues: ["aborted"] })',
            "if (stopped && first is null)",
        ),
        ("Exploration.cs", "            progress?.Invoke(candidates.Count);\n", ""),
        # A v3 record or explore.json may take 128 MiB, a v1 record 96 MiB (#74).
        (
            "Run.cs",
            "public const int ByteLimit = 128 * 1024 * 1024;",
            "public const int ByteLimit = 96 * 1024 * 1024;",
        ),
        (
            "Run.cs",
            "if (utf8.Length > V1ByteLimit && run.ApiVersion != Experiment.V3)",
            "if (utf8.Length > ByteLimit && run.ApiVersion != Experiment.V3)",
        ),
        (
            "ExplorationReader.cs",
            "if (utf8.Length > ByteLimit) throw",
            "if (utf8.Length > Run.V1ByteLimit) throw",
        ),
        # A v3 treatment that ended on an unhandled fault after every rule applied is evaluated and failed; v1
        # leaves it out (#79).
        (
            "Statistics.cs",
            '.Count() == run.Design.GetProperty("faults").GetArrayLength()',
            ".Count() < 0",
        ),
        (
            "Statistics.cs",
            '.Count() == run.Design.GetProperty("faults").GetArrayLength()',
            ".Count() > 0",
        ),
        (
            "Statistics.cs",
            '(r.Issues is ["unhandled"] || r.Issues is [.., "exhausted"]) && run.ApiVersion == Experiment.V3',
            '(r.Issues is ["unhandled"] || r.Issues is [.., "exhausted"])',
        ),
        (
            "Statistics.cs",
            "run.Results.Where(r => Evaluable(run, r))",
            'run.Results.Where(r => Evaluable(run, r) && r.Issues is not ["unhandled"])',
        ),
        (
            "Statistics.cs",
            "run.Results.Where(r => Statistics.Evaluable(run, r))",
            'run.Results.Where(r => Statistics.Evaluable(run, r) && r.Issues is not ["unhandled"])',
        ),
        (
            "Run.cs",
            "Results.Where(r => Statistics.Evaluable(this, r))",
            'Results.Where(r => Statistics.Evaluable(this, r) && r.Issues is not ["unhandled"])',
        ),
        # Late requests (#80): a late rule ends its call as a timeout and keeps
        # the request, which completes once as that call before the calls-th
        # later call, once the clock reached its time, or at a settle; readers
        # hold a record to the same rules.
        (
            "Trial.cs",
            '            "defer" or "late" or "redeliver" => "ineffective",',
            '            "defer" or "redeliver" => "ineffective",',
        ),
        ("Trial.cs", '            Exposed(item.Injection, "applied");\n', ""),
        (
            "Trial.cs",
            "                    if (remaining == 1) due.Add(item);",
            "                    if (remaining == 0) due.Add(item);",
        ),
        (
            "Trial.cs",
            "else if (item.Due is { } time && time <= clock) due.Add(item);",
            "else if (item.Due is { } time && time < clock) due.Add(item);",
        ),
        ("Trial.cs", "executing.Value = item.Call;", "executing.Value = 0;"),
        ("Trial.cs", 'throw Signal("timeout");', 'throw Signal("late");'),
        ("Trial.cs", "}, fault.Calls, fault.Ms", "}, 1, fault.Ms"),
        (
            "Trial.cs",
            "schedule.Clock + wait : null, injection));",
            "schedule.Clock + wait + 1 : null, injection));",
        ),
        (
            "Trial.cs",
            'if (receipt.Unknown) Record("unknown", item.Name, item.Agent, call: item.Call);',
            'if (receipt.Unknown && item.Call < 0) Record("unknown", item.Name, item.Agent, call: item.Call);',
        ),
        (
            "Trial.cs",
            "item = holding[0];\n                    holding.RemoveAt(0);",
            "item = holding[^1];\n                    holding.RemoveAt(holding.Count - 1);",
        ),
        (
            "Trial.cs",
            "                    // The late requests due at this call complete before it, and before the outage transitions of its\n                    // window.\n                    await DueAsync(effective).ConfigureAwait(false);",
            "                    lock (events) Transitions(schedule.Entering());\n                    await DueAsync(effective).ConfigureAwait(false);",
        ),
        (
            "Run.cs",
            "if (left == 1 || (at is int dueAt && dueAt <= admission))",
            "if (left == 1 || (at is int dueAt && dueAt <= admission && dueAt < 0))",
        ),
        (
            "Run.cs",
            "if (left == 1 || (at is int dueAt && dueAt <= admission))",
            "if (left == 0 || (at is int dueAt && dueAt <= admission))",
        ),
        (
            "Run.cs",
            "!(next && group.SequenceEqual(groupDue))",
            "!(next && groupDue.Count >= 0)",
        ),
        (
            "Run.cs",
            'if ((exposure == "applied") != finished.Contains(c))',
            'if ((exposure == "applied") != finished.Contains(c) && c < 0)',
        ),
        ("Run.cs", " || e.Rule != entry.Index + 1", ""),
        (
            "Run.cs",
            "holding.Remove(origin);",
            "holding[origin] = (entry.Index, 2049, null);",
        ),
        (
            "Run.cs",
            "&& !(start <= f.Anchor && f.Anchor < stop)",
            "&& start < 0 && stop < 0",
        ),
        (
            "Run.cs",
            '["late"] = ["applied", "ineffective"],',
            '["late"] = ["applied", "ineffective", "unknown"],',
        ),
        (
            "Run.cs",
            'e.Exposure != "applied" && rule.Kind != "late"',
            'e.Exposure != "applied"',
        ),
        (
            "Experiment.cs",
            'if (Faults[i] is { Kind: "late", Ms: not null } && Domains.Count == 0)',
            'if (Faults[i] is { Kind: "late", Ms: not null } && Domains.Count < 0)',
        ),
        (
            "Experiment.cs",
            '        else if (item.TryGetProperty("calls", out _)) throw new FormatException("Only late takes calls.");\n        Fields(item, "operation", "kind", "agent", "after", "invocation", "chance", "start", "end", "limit",\n            kind is "delay" or "late" ? "ms" : null, kind == "replace" ? "value" : null, late ? "calls" : null);',
            '        Fields(item, "operation", "kind", "agent", "after", "invocation", "chance", "start", "end", "limit",\n            kind is "delay" or "late" ? "ms" : null, kind == "replace" ? "value" : null, "calls");',
        ),
        (
            "Experiment.cs",
            'if (version != V3 && Faults.Any(f => f.Kind == "late"))',
            'if (version != V3 && Faults.Any(f => f.Kind == "late" && f.Limit < 0))',
        ),
        (
            "ScenarioRegistry.cs",
            'if (fault.Kind == "late" && operation != OperationKind.Write)',
            'if (fault.Kind == "late" && operation != OperationKind.Write && n < 0)',
        ),
        (
            "Exploration.cs",
            '"response_loss" or "late" or "redeliver" => site.Capability == OperationKind.Write && site.Committed,',
            '"response_loss" or "redeliver" => site.Capability == OperationKind.Write && site.Committed,',
        ),
        (
            "Exploration.cs",
            '            if (f.Calls is { } calls) w.WriteNumber("calls", calls);\n',
            "",
        ),
        (
            "Harness.cs",
            "                await trial.SettleAsync().ConfigureAwait(false);\n",
            "",
        ),
        (
            "Reports.cs",
            'string hint = f.Kind == "late" ? "; call settle() before measuring" : "";',
            'string hint = "";',
        ),
        (
            "Additional.cs",
            'resolved = state == "paid" || await Issue();',
            'resolved = state == "paid";',
        ),
        # Virtual time for gather members (#81): see the Python controls.
        (
            "Trial.cs",
            "&& (earliest < 0 || at.CompareTo(sleeping[earliest]) < 0))",
            "&& (earliest < 0 || at.Order < sleeping[earliest].Order))",
        ),
        (
            "Trial.cs",
            "&& (earliest < 0 || at.CompareTo(sleeping[earliest]) < 0))",
            "&& (earliest < 0 || (at.Time, -at.Order).CompareTo((sleeping[earliest].Time, -sleeping[earliest].Order)) < 0))",
        ),
        (
            "Trial.cs",
            "int member = Array.IndexOf(state, State.Waiting);\n        if (member < 0) member = Woken();",
            "int member = Woken();\n        if (member < 0) member = Array.IndexOf(state, State.Waiting);",
        ),
        (
            "Trial.cs",
            "lock (sync) return sleeping.Count == 0 ? null : sleeping.Values.Min(s => s.Time);",
            "lock (sync) return sleeping.Count == 0 ? null : sleeping.Values.Max(s => s.Time);",
        ),
        (
            "Trial.cs",
            "if (groups.Any(g => g.Earliest() is int wakeup && wakeup < target))",
            "if (groups.Any(g => g.Earliest() is int wakeup && wakeup < 0))",
        ),
        (
            "Trial.cs",
            "if (wakeup > Experiment.ClockLimit) Stop();",
            "if (wakeup < 0) Stop();",
        ),
        ("Trial.cs", "if (++waits > WaitLimit) Stop();", "if (++waits < 0) Stop();"),
        (
            "Trial.cs",
            "member.Value is { } sleeper && experiment.Timed && !spawned)",
            "member.Value is { } sleeper && !spawned)",
        ),
        (
            "Trial.cs",
            "member.Value is { } sleeper && experiment.Timed && !spawned)",
            "member.Value is { } sleeper && experiment.Timed)",
        ),
        (
            "Trial.cs",
            'var sleeper = fault.Kind == "delay" && experiment.Timed && call.Concurrent ? membership : null;',
            'var sleeper = fault.Kind == "delay" && experiment.Timed && !call.Concurrent ? membership : null;',
        ),
        (
            "Trial.cs",
            "await sleeper.Group.WaitAsync(sleeper.Index, Group.State.Sleeping, effective, wakeup).ConfigureAwait(false);\n                await gate.WaitAsync(effective).ConfigureAwait(false);",
            "await sleeper.Group.WaitAsync(sleeper.Index, Group.State.Sleeping, effective, wakeup).ConfigureAwait(false);",
        ),
        (
            "Run.cs",
            'if (timed && rule.Kind == "delay" && calls[source].Event.Gather == true)',
            'if (timed && rule.Kind == "delay" && calls[source].Event.Gather == false)',
        ),
        (
            "Run.cs",
            "if ((e.Time ?? 0) < sleep.Wake) throw",
            "if ((e.Time ?? 0) < 0) throw",
        ),
        (
            "Run.cs",
            'if (pending.Count != 0 || (sleep.Owes.Count != 0 && e.Kind != "inject"))',
            "if (pending.Count != 0)",
        ),
        ("Run.cs", "pending = new(sleep.Owes);", "pending = new();"),
        ("Run.cs", "beyond |= wake > Experiment.ClockLimit;", "beyond |= wake < 0;"),
        (
            "Run.cs",
            "pending.Clear();\n                    deferred.Add(source);\n                    if (current == source) current = 0;",
            "pending.Clear();\n                    if (current == source) current = 0;",
        ),
        # #106: a deferral releases the gate only while another member of its
        # gather is unfinished, and the reader refuses one applied elsewhere.
        (
            "Trial.cs",
            "if (deferrals.Count == 0 || membership is not { } later || later.Group.Alone(later.Index)) return;",
            "if (deferrals.Count == 0 || membership is not { } later) return;",
        ),
        (
            "Trial.cs",
            "if (i != member && state[i] != State.Done) return false;",
            "if (i != member && state[i] == State.Running) return false;",
        ),
        (
            "Run.cs",
            'if (e.Exposure == "applied" && calls[source].Event.Gather != true)',
            'if (e.Exposure == "applied" && calls[source].Event.Gather == false)',
        ),
        (
            "Run.cs",
            "parked[source] = (wake, [.. pending]);\n                    beyond |= wake > Experiment.ClockLimit;\n                    pending.Clear();",
            "parked[source] = (wake, [.. pending]);\n                    beyond |= wake > Experiment.ClockLimit;",
        ),
        (
            "Run.cs",
            "bool owing = parked.Values.Any(p => p.Owes.Count != 0);",
            "bool owing = false;",
        ),
        (
            "Run.cs",
            'if (owing && row.Issues is ["unhandled"])',
            'if (owing && row.Issues is ["unhandled-"])',
        ),
        # Windows refuses to replace a file that another process holds for a
        # moment; each replace waits out such a hold before it gives up.
        ("Reports.cs", "attempt < ReplaceWaits.Length", "attempt < 0"),
        (
            "Additional.cs",
            "if (fenced && token != current) return",
            "if (fenced && token < 0) return",
        ),
        *(dotnet for _, _, dotnet in SHARED),
        # Redelivery (#82, ADR 0066): a redeliver rule runs the write's action a
        # second time after the call's other effects, records both deliveries
        # in order and the loss after the last; readers allow the second effect
        # only right after the first and only when the redelivery applied.
        (
            "Trial.cs",
            "var copy = again is int redelivery\n",
            "var copy = again is int redelivery && false\n",
        ),
        (
            "Trial.cs",
            "if (copy is { } second) Delivered(operation, agent, attempt, second.IsUnknown, second.Committed, call);",
            "if (copy is { } second && second.IsUnknown) Delivered(operation, agent, attempt, second.IsUnknown, second.Committed, call);\n                    else if (copy is { Committed: true }) call.Committed = true;",
        ),
        (
            "Trial.cs",
            "second.IsUnknown, second.Committed, call);",
            "second.IsUnknown, second.Committed, new CallFacts(false, FrozenSet<string>.Empty));",
        ),
        (
            "Trial.cs",
            "Delivered(operation, agent, attempt, second.IsUnknown, second.Committed",
            "Delivered(operation, agent, attempt, false, second.Committed",
        ),
        (
            "Trial.cs",
            '        Exposed(injection, "applied");\n        Receipt<T> copy;\n',
            "        Receipt<T> copy;\n",
        ),
        (
            "Trial.cs",
            '            "defer" or "late" or "redeliver" => "ineffective",',
            '            "defer" or "late" => "ineffective",',
        ),
        (
            "Trial.cs",
            'kind is not ("delay" or "defer" or "redeliver")',
            'kind is not ("delay" or "defer")',
        ),
        (
            "Trial.cs",
            "        catch (Exception)\n        {\n            lock (events) EnsureActive();\n            return null;\n        }\n",
            "        catch (Exception)\n        {\n            throw;\n        }\n",
        ),
        (
            "Trial.cs",
            "        lock (events) EnsureActive();\n        if (copy is { IsUnknown: true, Committed: true })\n",
            "        lock (events) EnsureActive();\n        if (copy is { IsUnknown: true, Committed: true }) return null;\n        if (copy is { IsUnknown: true, Committed: true })\n",
        ),
        (
            "Trial.cs",
            '                    if (copy is { } second) Delivered(operation, agent, attempt, second.IsUnknown, second.Committed, call);\n                    // The reply is lost after the last delivery when one committed.\n                    if (call.Committed && schedule.Lost(eligible) is int index)\n                    {\n                        Apply(index, agent, attempt);\n                        throw Signal("response_loss");\n                    }\n',
            '                    // The reply is lost after the last delivery when one committed.\n                    if (call.Committed && schedule.Lost(eligible) is int index)\n                    {\n                        Apply(index, agent, attempt);\n                        throw Signal("response_loss");\n                    }\n                    if (copy is { } second) Delivered(operation, agent, attempt, second.IsUnknown, second.Committed, call);\n',
        ),
        (
            "Run.cs",
            'bool redelivery = e.Kind is "commit" or "unknown" && e.Call == second;',
            "bool redelivery = false;",
        ),
        (
            "Run.cs",
            'if (redelivery && again[target] != "applied")',
            'if (redelivery && again[target] != "applied" && false)',
        ),
        (
            "Run.cs",
            "e.Call == second;\n            second = 0;\n",
            "e.Call == second;\n",
        ),
        (
            "Run.cs",
            "if (again.ContainsKey(target) && !redelivery) second = target;",
            "if (again.ContainsKey(target)) second = target;",
        ),
        ("Run.cs", '&& again.GetValueOrDefault(source) == "applied")', "&& false)"),
        (
            "Run.cs",
            '&& rule.Kind != "response_loss" && again.GetValueOrDefault(source)',
            "&& again.GetValueOrDefault(source)",
        ),
        (
            "Run.cs",
            '["redeliver"] = ["applied", "ineffective"],',
            '["redeliver"] = ["applied", "ineffective", "unknown"],',
        ),
        ("Run.cs", '        ["redeliver"] = false,\n', ""),
        (
            "Run.cs",
            '(e.Kind != "inject" || e.Call != due.Call) && !redelivery)',
            '(e.Kind != "inject" || e.Call != due.Call))',
        ),
        (
            "Run.cs",
            "(!eligible.Contains(target) && !redelivery)",
            "!eligible.Contains(target)",
        ),
        (
            "ExplorationReader.cs",
            "            Phase = c.Phase switch\n",
            "            Phase = c.Phase is not null ? null : c.Phase switch\n",
        ),
        # Same-site placement (#82, ADR 0066): after a candidate whose last
        # fault continued its call in every arm, the search offers that call
        # again, only to effects of a later phase.
        (
            "Exploration.cs",
            "injection is { Stop: false } && (timed",
            "injection is not null && (timed",
        ),
        ("Exploration.cs", ' && (timed || injection.Name != "delay")\n', "\n"),
        ("Exploration.cs", "effect.Phase <= held", "effect.Phase < held"),
        ("Exploration.cs", "kept.All(k => k.Facts.Committed)", "true"),
        (
            "Exploration.cs",
            '"response_loss" or "late" or "redeliver" => site.Capability',
            '"response_loss" or "late" => site.Capability',
        ),
        (
            "Exploration.cs",
            "var phases = stated?.Kinds;",
            "var phases = stated is null ? stated?.Kinds : null;",
        ),
        (
            "Exploration.cs",
            "Calls: f.Calls, Phase: Phase(f.Kind)));",
            "Calls: f.Calls));",
        ),
        (
            "Exploration.cs",
            "same[0] is { } only && !same.Contains(null))",
            "same[0] is { } only)",
        ),
        # Redeliver binds to one write in v3, in dispatch; the delivery
        # target's host registers lost_key with every command.
        (
            "Experiment.cs",
            'if (version != V3 && Faults.Any(f => f.Kind == "redeliver"))',
            'if (version != V3 && Faults.Any(f => f.Kind == "redeliver") && false)',
        ),
        (
            "ScenarioRegistry.cs",
            'if (fault.Kind == "redeliver" && operation != OperationKind.Write)',
            'if (fault.Kind == "redeliver" && operation != OperationKind.Write && n < 0)',
        ),
        (
            "Phases.cs",
            '(Experiment.IsBuiltIn(faults[i].Kind) && faults[i].Kind != "redeliver")',
            "Experiment.IsBuiltIn(faults[i].Kind)",
        ),
        (
            "Phases.cs",
            '"replace" or "late" or "redeliver" => FaultPhase.Dispatch,',
            '"replace" or "late" => FaultPhase.Dispatch,',
        ),
        (
            "Experiment.cs",
            'Faults.Where(f => f.Kind is "response_loss" or "late" or "redeliver")',
            'Faults.Where(f => f.Kind is "response_loss" or "late")',
        ),
        (
            "../Perturb.Cli/Program.cs",
            ": ScenarioRegistry.Kinds(target);",
            ": new Dictionary<string, FaultHandler>();",
        ),
        (
            "../Perturb.Cli/Program.cs",
            "                var runner = new Runner(ScenarioRegistry.BuiltIns(), hosted,\n                    stop:",
            "                var runner = new Runner(ScenarioRegistry.BuiltIns(),\n                    stop:",
        ),
        (
            "Additional.cs",
            "string? key = lost.ContainsKey(attempt) ? null : order;",
            "string? key = order;",
        ),
        (
            "Additional.cs",
            "bool duplicate = byOrder ? orders.Contains(order) :",
            "bool duplicate = byOrder ? key is not null && keys.Contains(key) :",
        ),
        # Parallel tool calls (#83): the port's checks and batches, the target
        # and the scripted model's answers of several calls.
        ("Port.cs", '("count", count, 256)', '("count", count, 257)'),
        (
            "Port.cs",
            'int low = name == "count" ? 1 : 0;',
            'int low = name == "count" ? 0 : 0;',
        ),
        ("Port.cs", '("index", index, count - 1)', '("index", index, count)'),
        ("Port.cs", '("turn", turn, int.MaxValue)', '("turn", turn - 1, int.MaxValue)'),
        (
            "Port.cs",
            "if (count == 1 || trial.Membership is not null) return",
            "if (count == 1) return",
        ),
        (
            "Port.cs",
            "else if (batch.Count != count)",
            "else if (batch.Count != count && index < 0)",
        ),
        (
            "Port.cs",
            "if (batch.IsStarted) alone = true;",
            "if (batch.IsStarted && index < 0) alone = true;",
        ),
        (
            "Port.cs",
            "else if (!batch.Arrived.Add(index))",
            "else if (!batch.Arrived.Add(index) && index < 0)",
        ),
        (
            "Port.cs",
            "var order = batch.Arrived.Order().ToArray();",
            "var order = batch.Arrived.ToArray();",
        ),
        ("Port.cs", "if (order.Length > 1)", "if (order.Length > 2)"),
        (
            "Port.cs",
            "batch.Positions[order[n]] = n;",
            "batch.Positions[order[n]] = order.Length - 1 - n;",
        ),
        (
            "Port.cs",
            "if (batch.Group is { } group) group.Finish(batch.Positions[index]);",
            "if (batch.Group is { } group && index < 0) group.Finish(batch.Positions[index]);",
        ),
        (
            "Port.cs",
            "if (batches.GetValueOrDefault(turn) == batch) batches.Remove(turn);\n        }",
            "if (batches.GetValueOrDefault(turn) == batch && index < 0) batches.Remove(turn);\n        }",
        ),
        ("Port.cs", "batch.Arrived.Remove(index);", "_ = index;"),
        (
            "Port.cs",
            "if (batch.Group is { } group) trial.Membership = new(group, batch.Positions[index]);",
            "if (batch.Group is { } group) _ = group;",
        ),
        (
            "Additional.cs",
            "tasks[index] = port.MemberAsync(turn, index, calls.Length, calls[index]);",
            "tasks[index] = calls[index](default);",
        ),
        (
            "Additional.cs",
            'variant => new ParallelScenario(variant == "fixed")',
            'variant => new ParallelScenario(variant == "broken")',
        ),
        (
            "Additional.cs",
            'hold nothing.\n                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);\n                if (available is > 0 && await trial.WriteAsync("hold", _ =>\n                    {\n                        if (reconcile && stock <= 0)',
            'hold nothing.\n                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);\n                if (available is > 0 && await trial.WriteAsync("hold", _ =>\n                    {\n                        if (reconcile && stock < 0)',
        ),
        (
            "Additional.cs",
            'hold nothing.\n                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);\n                if (available is > 0 && await trial.WriteAsync("hold", _ =>\n                    {\n                        if (reconcile && stock <= 0)',
            'hold nothing.\n                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);\n                if (available is >= 0 && await trial.WriteAsync("hold", _ =>\n                    {\n                        if (reconcile && stock <= 0)',
        ),
        (
            "Additional.cs",
            'Call(2));\n        trial.Observe(new Fact("ledger"));\n        return new Dictionary<string, int> { ["held"] = holds.Count, ["short"] = Math.Max(0, -stock) };',
            'Call(2));\n        trial.Observe(new Fact("ledger"));\n        return new Dictionary<string, int> { ["held"] = holds.Count, ["short"] = 0 };',
        ),
        (
            "Adapters/ScriptedModel.cs",
            '["parallel_tool_calls"] = output.Length > 1,',
            '["parallel_tool_calls"] = false,',
        ),
        (
            "Adapters/ScriptedModel.cs",
            '["id"] = n == 0 ? $"fc_{number}" : $"fc_{number}_{n + 1}",',
            '["id"] = $"fc_{number}",',
        ),
        (
            "Adapters/ScriptedModel.cs",
            "if (step.Calls.Count == 0 && step.Answer is null)",
            "if (step.Calls.Count < 0 && step.Answer is null)",
        ),
        # A replacement that changed nothing (ADR 0073): the replace is
        # ineffective and does not end its call, its deferrals do not wait
        # again, v1 refuses it, and readers hold stop to the exposure.
        (
            "Trial.cs",
            "when (experiment.ApiVersion == Experiment.V3) { }",
            "when (experiment.ApiVersion != Experiment.V3) { }",
        ),
        (
            "Trial.cs",
            "when (experiment.ApiVersion == Experiment.V3) { }",
            "when (experiment.ApiVersion == Experiment.V3 || experiment.Trials > 0) { }",
        ),
        ("Trial.cs", 'Exposed(injection, "ineffective");', ""),
        (
            "Trial.cs",
            "Resume(injection);\n"
            '                                Exposed(injection, "ineffective");',
            'Exposed(injection, "ineffective");',
        ),
        ("Trial.cs", "deferrals.Clear();", ""),
        (
            "Run.cs",
            '                    || (rule.Kind == "replace" && e.Stop != (e.Exposure == "applied"))\n',
            "",
        ),
        (
            "Run.cs",
            '["replace"] = ["applied", "ineffective"],',
            '["replace"] = ["applied"],',
        ),
        # Predeclared campaigns (#88), as in Python. Silently coalesce
        # duplicate plan keys: simply skipping validation would still make
        # the evidence dictionary reject them.
        ("Campaign.cs", '|| Sampling != "independent"', ""),
        ("Campaign.cs", '|| Stopping != "fixed"', ""),
        ("Campaign.cs", '|| Exclusions != "none"', ""),
        ("Campaign.cs", "[A-Za-z0-9._-]{0,63}", "[A-Za-z0-9 ._-]{0,63}"),
        ("Campaign.cs", r"._-]{0,63}\z", "._-]{0,63}$"),
        (
            "Campaign.cs",
            '|| Stopping != "fixed" || Exclusions != "none" || Cells.Count is < 1 or > MaxCells',
            '|| Stopping != "fixed" || Exclusions != "none" || Cells.Count > MaxCells',
        ),
        (
            "Campaign.cs",
            "HashSet<(string Task, int Replicate, int Trial)> keys = [];",
            "if (Cells.Select(c => (c.Task, c.Replicate, c.Trial)).Distinct().Count() != Cells.Count) return "
            "(this with { Cells = Cells.DistinctBy(c => (c.Task, c.Replicate, c.Trial)).ToArray() }).Validate();\n"
            "        HashSet<(string Task, int Replicate, int Trial)> keys = [];",
        ),
        (
            "Campaign.cs",
            "cell.Seed is < 0 or > 1_000_000 || cell.Trial is < 1 or > 100\n"
            "                || !keys.Add((cell.Task, cell.Replicate, cell.Trial))",
            "cell.Seed is < 0 or > 1_000_001 || cell.Trial is < 1 or > 100\n"
            "                || !keys.Add((cell.Task, cell.Replicate, cell.Trial))",
        ),
        ("Campaign.cs", "replicate++, seed++", "replicate++"),
        (
            "Campaign.cs",
            "new Cell(task, replicate, seed, row.Trial)",
            "new Cell(Cells.FirstOrDefault(c => c.Seed == seed)?.Task ?? task, replicate, seed, row.Trial)",
        ),
        ("Campaign.cs", 'manifest.GetValueOrDefault("campaign") == Name', "true"),
        (
            "Campaign.cs",
            'manifest.GetValueOrDefault("revision") == System.Revision',
            "true",
        ),
        ("Campaign.cs", 'manifest.GetValueOrDefault("system") == System.Id', "true"),
        ("Campaign.cs", " || !host.SequenceEqual(labels)", ""),
        (
            "Campaign.cs",
            'manifest.GetValueOrDefault("dataset") == $"{Dataset.Id}@{Dataset.Version}"',
            "true",
        ),
        (
            "Campaign.cs",
            "&& Digest(run.ExecutableDesign(), design: true) == Definition",
            "",
        ),
        ("Campaign.cs", '!manifest.ContainsKey("excluded") && ', ""),
        (
            "Campaign.cs",
            "if (run.ApiVersion != Experiment.V3)",
            "if (run.ApiVersion is null)",
        ),
        (
            "../Perturb.Cli/Program.cs",
            'string output = Path.Combine(directory, "campaign.json");\n'
            "            if (!Path.Exists(output)) return;",
            'string output = Path.Combine(directory, "campaign.json");\n'
            "            if (inputs.Count >= 0) return;",
        ),
        (
            "Campaign.cs",
            'outcome is "absent" or "duplicated"',
            'outcome is "duplicated"',
        ),
        ("Campaign.cs", "if (!receipts.Add(Receipt(run)))", "if (receipts.Count < 0)"),
        (
            "Campaign.cs",
            'previous.Outcome is null ? (row.Outcome, evaluated) : ("duplicated", false)',
            "(row.Outcome, evaluated)",
        ),
        ("Campaign.cs", 'reasons.Add("control");', ""),
        (
            "Campaign.cs",
            "Runner.Exposed([row], rules) == 0",
            "Runner.Exposed([row], rules) < 0",
        ),
        ("Campaign.cs", "residues.Add(seed % 10000)", "residues.Add(seed)"),
        ("Campaign.cs", 'if (row.Outcome == "Failed") violation = true;', ""),
        ("Campaign.cs", 'if (outcome == "Failed") failed++;', ""),
        (
            "Campaign.cs",
            'FormattableString.Invariant($"{cell.Task}\\0{cell.Replicate}\\0{cell.Trial}")',
            'FormattableString.Invariant($"{cell.Seed}\\0{cell.Replicate}\\0{cell.Trial}")',
        ),
        (
            "Campaign.cs",
            "observations.Add(new(cell.Task",
            "observations.Insert(0, new(cell.Task",
        ),
        *DISTILL_DOTNET,
        *SEARCH_DOTNET,
        *EFFECT_DOTNET,
        # The canonical v3 bytes (#95, ADR 0080), as check() breaks them.
        (
            "CanonicalJson.cs",
            "PythonJson.String(text, value);",
            "text.Append('\"').Append(value).Append('\"');",
        ),
        (
            "CanonicalJson.cs",
            "        members.Sort((a, b) => string.CompareOrdinal(a.Name, b.Name));\n",
            "",
        ),
        (
            "CanonicalJson.cs",
            "Move(members, version, 0);",
            "Move(members, version, members.Count - 1);",
        ),
        (
            "CanonicalJson.cs",
            "Move(members, manifest, members.Count - 1);",
            "Move(members, manifest, 0);",
        ),
        (
            "CanonicalJson.cs",
            "return Number(double.Parse(",
            "return PythonJson.Float(double.Parse(",
        ),
    ]

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            # Resolved, as in the Perturb.Extensions.AI check: macOS reaches its
            # temporary folders through a link, and restore names the referenced
            # projects by another path than the test project's, so the command line
            # a test starts could not load the core.
            root = Path(scratch).resolve()
            shutil.copytree(
                ROOT / "dotnet",
                root / "dotnet",
                ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
            )
            # Every vector and definition, as the TypeScript check copies them:
            # a list of files missed the ones a new test class reads.
            for folder in ("conformance", "experiments", "integrations/agents/results"):
                shutil.copytree(
                    ROOT / folder,
                    root / folder,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            for resource in (
                "python/perturb/report.html",
                "python/perturb/explore.html",
                "python/perturb/changes.html",
                "python/perturb/semantic.html",
            ):
                (root / resource).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / resource, root / resource)
            tests = root / "dotnet/Perturb.Tests"
            subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)

            # The first build compiles the whole tree, beside the other workers'.
            def verify(timeout=120):
                trx = root / "oracle.trx"
                trx.unlink(missing_ok=True)
                process = subprocess.run(
                    [
                        "dotnet",
                        "test",
                        tests,
                        "--no-restore",
                        "-c",
                        "Release",
                        "--filter",
                        ORACLE,
                        "--logger",
                        "trx;LogFileName=oracle.trx",
                        "--results-directory",
                        root,
                    ],
                    capture_output=True,
                    timeout=timeout,
                )
                if not trx.exists():
                    return process, None
                results = ET.parse(trx).findall(".//{*}UnitTestResult")
                return process, [r.get("outcome") for r in results]

            # The unchanged tree states how many tests the filter selects, and
            # every term of the filter must select one; each mutant must then
            # run as many.
            process, baseline = verify(timeout=600)
            assert baseline is not None, (process.stdout, process.stderr)
            assert process.returncode == 0 and set(baseline) == {"Passed"}, (
                process.returncode,
                _failures(root / "oracle.trx"),
            )
            unselected = _unselected(root / "oracle.trx", ORACLE)
            assert not unselected, unselected

            def trial(case):
                file, old, new = case
                path = root / "dotnet/Perturb" / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                process, outcomes = verify()
                failed = ()
                if outcomes is None:
                    compiled = b"error CS" not in process.stdout
                    kind = "crash" if compiled else "compile error"
                elif not outcomes:
                    kind = "no tests"
                elif len(outcomes) != len(baseline):
                    kind = "missing tests"
                elif process.returncode == 1 and "Failed" in outcomes:
                    kind = "caught"
                    failed = tuple(
                        test
                        for test, outcome, _ in _failures(root / "oracle.trx")
                        if outcome == "Failed"
                    )
                else:
                    kind = "survived" if process.returncode == 0 else "crash"
                assert kind == "caught", (
                    kind,
                    old,
                    process.returncode,
                    process.stdout[-3000:] if outcomes is None else len(outcomes),
                )
                path.write_text(content, encoding="utf-8")
                return old, failed

            yield trial

    _mutate("C#", cases, worker)
    check_approval_dotnet()
    check_retrieval_dotnet()
    check_delegation_dotnet()


# TypeScript verifies recorded decisions but refuses to run them until it
# has a recorded model of its own.
DISTILL_TYPESCRIPT = [
    (
        "model.ts",
        'if (version !== V3 && has(obj, "script"))',
        'if (version === LEGACY && has(obj, "script"))',
    ),
    ("model.ts", "name < unordered[i - 1]!", "name.length < 0"),
    (
        "model.ts",
        "[this.script.operation, ...tools]",
        "[this.script.operation, ...tools.slice(0, 0)]",
    ),
    (
        "reader.ts",
        '(row.outcome !== "Failed" && row.outcome !== "Inconclusive") ||',
        "",
    ),
    (
        "reader.ts",
        'row.issues.some((i) => i.startsWith("miss-") || i.startsWith("unexposed-"))',
        "false",
    ),
    ("reader.ts", "invocation: invocations.get(call.seq)", "invocation: 1"),
    (
        "reader.ts",
        "counts.set(key, n);",
        'counts.set(key, row.events[event.seq]?.name === "provider_error" ? n - 1 : n);',
    ),
    (
        "reader.ts",
        'if (tools === null) return { error: "provider" };',
        "if (tools === null) return [];",
    ),
    (
        "reader.ts",
        'if (faults.length === 16) refuse("Distill a treatment with 1..16 applied injections");',
        "if (faults.length === 16) break;",
    ),
    ("reader.ts", "tools.some((e) => e.gather)", "tools.some(() => false)"),
    (
        "reader.ts",
        'if (treatment.every((turn) => "error" in turn))',
        "if (treatment.length === 0)",
    ),
    (
        "reader.ts",
        'trials: 1, sampling: "scripted", faults, script:',
        'trials: record.design.trials, sampling: "scripted", faults, script:',
    ),
    (
        "engine.ts",
        "stopped.has(event.seq) ? null : []",
        "stopped.has(event.seq) ? [] : []",
    ),
    (
        "engine.ts",
        'event.name === "provider_error"',
        'event.name === "provider_error-"',
    ),
    (
        "engine.ts",
        'const recorded = script[treatment ? "treatment" : "control"];',
        'const recorded = script[treatment && false ? "treatment" : "control"];',
    ),
    (
        "engine.ts",
        "if (turns.length > recorded.length) return true;",
        "if (turns.length > recorded.length) return false;",
    ),
    ("engine.ts", "if (i + 1 === turns.length) break;", ""),
    (
        "engine.ts",
        "if (matched !== names.length) return true;",
        "if (matched !== names.length && names.some((name) => !observed.includes(name))) return true;",
    ),
    (
        "engine.ts",
        "const mismatch = plan.script !== null && diverged(plan.script, events, options.treatment);",
        "const mismatch = plan.script !== null && diverged(plan.script, events, options.treatment) && false;",
    ),
    (
        "engine.ts",
        'if (mismatch) issues.push("diverged");',
        'if (mismatch) { issues.push("diverged"); return ["Inconclusive", issues]; }',
    ),
    (
        "reader.ts",
        "declared.length !== expected.length ||",
        '(!expected.includes("diverged") && declared.length !== expected.length) ||',
    ),
    (
        "engine.ts",
        "  if (!sameScript(given.script, options.recorded ?? null)) {",
        "  if (!sameScript(given.script, options.recorded ?? null) && false) {",
    ),
    (
        "engine.ts",
        "x.every((turn, i) => turnKey(turn) === turnKey(y[i]!))",
        "x.every((turn, i) => turnKey(turn) === turnKey(y[i]!) || true)",
    ),
    (
        "cli.ts",
        "      const [plan, hosted] = definition(args.path);\n      requireRunnable(plan);\n",
        "      const [plan, hosted] = definition(args.path);\n",
    ),
    ("cli.ts", "      requireRunnable(loaded);\n", ""),
    ("model.ts", "raw.length > 256", "raw.length > 257"),
    ("model.ts", "turn.length > 16", "turn.length > 17"),
    ("reader.ts", "{ ms: source.ms }", "{ ms: source.ms + 1 }"),
    ("reader.ts", "{ value: source.value }", '{ value: "other" }'),
    ("reader.ts", 'row.issues.includes("unhandled") ||', ""),
    ("reader.ts", 'row.issues.includes("exhausted") ||', ""),
    ("engine.ts", 'if ("unordered" in expected) observed.sort();', ""),
]


# The TypeScript harness, its wiring and its host (#89, ADR 0087): each rule that
# the harness.py, host.py, Harness.cs and Host.cs controls hold, and what only this
# runtime does. Each must fail the suite of its module.
HARNESS_TYPESCRIPT = [
    # The harness: what an arm receives and how its rules are judged.
    (
        "harness.ts",
        "    void operation;\n    return this.arm !== null;\n",
        "    void operation;\n    return true;\n",
    ),
    (
        "harness.ts",
        "if (this.seen[what].has(value)) {",
        "if (this.seen[what].has(value) && false) {",
    ),
    (
        "harness.ts",
        'if (typeof value !== "object" && typeof value !== "function") {\n      return refuse(\n',
        'if (typeof value !== "object" && typeof value !== "function") {\n      return void ((text: string): string => text)(\n',
    ),
    ("harness.ts", '[Symbol.asyncDispose, Symbol.dispose, "close"]', '["close"]'),
    (
        "harness.ts",
        "      await close(environment);\n",
        "      if (environment === null) await close(environment);\n",
    ),
    (
        "harness.ts",
        "const unknown = Object.keys(options).find((name) => !names.includes(name));",
        "const unknown = Object.keys(options).find((name) => !names.includes(name) && false);",
    ),
    (
        "harness.ts",
        "text.match(/[A-Za-z0-9]+/g)",
        "text.toLowerCase().match(/[a-z0-9]+/g)",
    ),
    (
        "harness.ts",
        "if (longer.length > ID_LENGTH) break;",
        "if (longer.length > ID_LENGTH + 1) break;",
    ),
    ("harness.ts", "`rule-${slug}`.slice(0, ID_LENGTH)", "`rule-${slug}`"),
    (
        "harness.ts",
        '...(this.goal ? { arm: "control" } : {}) });',
        '...(this.goal && false ? { arm: "control" } : {}) });',
    ),
    (
        "harness.ts",
        "if (observation.treatment) return true;",
        "if (observation.treatment && false) return true;",
    ),
    (
        "harness.ts",
        'if (typeof value !== "boolean") {',
        'if (typeof value !== "boolean" && typeof value !== "number") {',
    ),
    (
        "harness.ts",
        'if (typeof value !== "number" || !Number.isInteger(value)) {',
        'if (typeof value !== "number") {',
    ),
    ("harness.ts", "if (value < 0 || value > MAX_METRIC) {", "if (value < 0) {"),
    (
        "harness.ts",
        "(!Number.isInteger(bound) || bound < 0 || bound > MAX_METRIC)",
        "(!Number.isInteger(bound) || bound < 0)",
    ),
    (
        "harness.ts",
        "atMost !== null && atLeast !== null && atLeast > atMost",
        "atMost !== null && atLeast !== null && atLeast > atMost + 1",
    ),
    (
        "harness.ts",
        "if (this.stated.some((r) => r.id === id)) {",
        "if (this.stated.some((r) => r.id === id) && false) {",
    ),
    (
        "harness.ts",
        "options.atMost < 0 || options.atMost > 256",
        "options.atMost < 0 || options.atMost > 257",
    ),
    (
        "harness.ts",
        "      ...this.budgets(),\n",
        "      ...this.budgets().slice(0, 0),\n",
    ),
    (
        "harness.ts",
        "...(this.answers ? [answerCheck()] : []),",
        "...(!this.answers ? [answerCheck()] : []),",
    ),
    (
        "harness.ts",
        "error instanceof HarnessError || session.escaped(error)) throw error;",
        "error instanceof HarnessError || error instanceof Injected) throw error;",
    ),
    (
        "harness.ts",
        "error instanceof HarnessError || session.escaped(error)) throw error;",
        "session.escaped(error)) throw error;",
    ),
    (
        "harness.ts",
        "if (unfinished(await this.options.send(agent, prompt, session.signal))) {",
        "if (unfinished(await this.options.send(agent, prompt, session.signal)) && false) {",
    ),
    (
        "harness.ts",
        "      session.note(NOTE, { agent: this.name });\n",
        "      void NOTE;\n",
    ),
    (
        "harness.ts",
        "session.blamed = error ?? new Error(`The request handler threw ${String(error)}`);",
        "void (error ?? new Error(`The request handler threw ${String(error)}`));",
    ),
    (
        "harness.ts",
        "if (answered && this.answers) session.mark(",
        "if ((answered || this.answers) && this.answers) session.mark(",
    ),
    ("harness.ts", "    await session.settle();\n", ""),
    # What the agent offers, and the text that says what cannot be tested.
    (
        "harness.ts",
        "if (tool.agent !== undefined && !LABEL.test(tool.agent)) {",
        "if (tool.agent !== undefined && !LABEL.test(tool.agent) && false) {",
    ),
    (
        "harness.ts",
        "if (wiring.seams.has(tool.name) || tools.has(tool.name)) {",
        "if (wiring.seams.has(tool.name)) {",
    ),
    (
        "harness.ts",
        "    if (unknown.length > 0) {\n",
        "    if (unknown.length > 0 && false) {\n",
    ),
    (
        "harness.ts",
        '!(first === "reads" && second === "stale")',
        '!(first === "reads" && second !== "")',
    ),
    (
        "harness.ts",
        'if (tool.readOnly === true) return { tool, capability: "read", source: "metadata" };',
        'if (tool.readOnly === true) return { tool, capability: "call", source: "metadata" };',
    ),
    (
        "harness.ts",
        'if (capability === "call" && source === "unknown") {',
        'if (capability === "call" && source === "declared") {',
    ),
    (
        "harness.ts",
        '} else if (capability === "call" && tool.readOnly === false) {',
        '} else if (capability === "call" && tool.readOnly === false && false) {',
    ),
    (
        "harness.ts",
        'if (!this.seams.includes("model")) gaps.push(',
        'if (!this.seams.includes("model") && false) gaps.push(',
    ),
    ("harness.ts", "if (this.goals === 0) {", "if (this.goals < 0) {"),
    (
        "harness.ts",
        "if (this.invariants === 0) gaps.push(",
        "if (this.invariants < 0) gaps.push(",
    ),
    (
        "harness.ts",
        "lines.push(tool.agent !== undefined ? `${row}  by ${tool.agent}` : row);",
        "lines.push(row);",
    ),
    (
        "harness.ts",
        "abortable(this.discover(), signal ?? null)",
        "abortable(this.discover(), null)",
    ),
    # A finding run again: judged as the harness judges, and never on a live model.
    (
        "harness.ts",
        'if (scripted) throw new ValidationError("The attached agent cannot run a recorded script");',
        'if (scripted && false) throw new ValidationError("The attached agent cannot run a recorded script");',
    ),
    (
        "harness.ts",
        "if (plan.target !== this.name) {",
        "if (plan.target !== this.name && false) {",
    ),
    (
        "harness.ts",
        "options.historical === true ? null : this.drift(plan.checks)",
        "options.historical !== true ? null : this.drift(plan.checks)",
    ),
    (
        "harness.ts",
        'if (check.kind === "evaluator" && !goals.has(String(check.name))) {',
        'if (check.kind === "evaluator" && !goals.has(String(check.name)) && false) {',
    ),
    (
        "harness.ts",
        "if (alike(judged, stated)) continue;",
        "if (judged.length > 0) continue;",
    ),
    (
        "harness.ts",
        "for (const budget of budgets) {",
        "for (const budget of budgets.slice(0, 0)) {",
    ),
    (
        "harness.ts",
        "budgets.some((b) => same(b, check))) continue;",
        "budgets.some((b) => same(b, check)) || ids.size > 0) continue;",
    ),
    ("harness.ts", "if (answers > 1) return", "if (answers > 2) return"),
    (
        "harness.ts",
        "if ((answers === 1) !== this.answers) {",
        "if ((answers === 1) !== this.answers && false) {",
    ),
    (
        "harness.ts",
        'const subject = check.metric === null ? "" : `${check.metric} as `;',
        'const subject = "";',
    ),
    (
        "harness.ts",
        'const where = check.arm === "control" ? " in every control" : "";',
        'const where = "";',
    ),
    ("harness.ts", "      manifest: this.manifest,\n", ""),
    (
        "harness.ts",
        "      manifest: this.manifest,\n      ...(signal !== undefined ? { signal } : {}),\n",
        "      manifest: this.manifest,\n      ...(signal !== undefined ? { signal: new AbortController().signal } : {}),\n",
    ),
    # The search: its seams alone, its cases, its clock and its labels.
    ("harness.ts", "        alone: capabilities.seams,\n", "        alone: [],\n"),
    # Proposal work in the attached harness and its host (ADR 0086).
    (
        "harness.ts",
        'options.work === undefined ? undefined : bounded("work", options.work, MAX_WORK)',
        'options.work == null ? undefined : bounded("work", options.work, MAX_WORK)',
    ),
    (
        "harness.ts",
        "...(work !== undefined ? { work } : {}),",
        "...(work !== undefined ? { work: budget } : {}),",
    ),
    (
        "harness.ts",
        "...(work !== undefined ? { work } : {}),",
        "...(work !== undefined ? { work } : { work: MAX_WORK }),",
    ),
    (
        "harness.ts",
        '  if (e.halt === "work") return "incomplete: the proposal budget ran out";\n',
        "",
    ),
    (
        "harness.ts",
        '  if (e.stoppedAt !== null) return "incomplete: the search was stopped while counting proposals";\n',
        "",
    ),
    (
        "host.ts",
        "    ...(options.work === null ? {} : { work: Number(options.work) }),\n",
        "",
    ),
    (
        "arguments.ts",
        '  "--work",\n  "--parallel",\n  "--minutes",\n',
        '  "--parallel",\n  "--minutes",\n',
    ),
    (
        "arguments.ts",
        '  "--work",\n  "--parallel",\n  "--bound",\n',
        '  "--parallel",\n  "--bound",\n',
    ),
    (
        "harness.ts",
        "const identity = this.identity(manifest, request);",
        "const identity = this.identity(false ? manifest : {}, request);",
    ),
    (
        "harness.ts",
        "labels({ ...this.manifest, ...options.manifest })",
        "labels({ ...options.manifest, ...this.manifest })",
    ),
    (
        "harness.ts",
        "...capabilities.stale.map((name) => Fault.parse(",
        "...capabilities.stale.slice(0, 0).map((name) => Fault.parse(",
    ),
    ("harness.ts", "minutes > 0 && minutes <= MAX_MINUTES)) {", "minutes > 0)) {"),
    ("harness.ts", "|| performance.now() >= deadline;", "|| deadline < 0;"),
    (
        "harness.ts",
        "if (cases === undefined || cases.includes(name)) searches.set(",
        "if (cases === undefined || cases.length > 0) searches.set(",
    ),
    ("harness.ts", "n.toLowerCase() === name.toLowerCase()", "n === name"),
    (
        "harness.ts",
        'if (name.endsWith(".") || DEVICE.test(name)) {',
        'if (name.endsWith(".") || (DEVICE.test(name) && false)) {',
    ),
    (
        "harness.ts",
        'if (typeof prompt !== "string" || prompt.trim() === "") {',
        'if (typeof prompt !== "string") {',
    ),
    # A search that runs arms at once, or continues a saved one (ADR 0074).
    (
        "harness.ts",
        "if (parallel > 1) await this.probe();",
        "if (parallel > MAX_PARALLEL) await this.probe();",
    ),
    ("harness.ts", "parallel === 1 || broken.length === 0", "broken.length === 0"),
    ("harness.ts", "stop: () => stopped() || !isolated(),", "stop: stopped,"),
    (
        "harness.ts",
        "if (!isolated()) throw broken[0];",
        "if (!isolated() && false) throw broken[0];",
    ),
    (
        "harness.ts",
        "(cases === undefined ? this.named : new Set(cases)).size !== 1",
        "(cases === undefined ? this.named : new Set(cases)).size === 0",
    ),
    (
        "harness.ts",
        "if (resume !== undefined && this.workload === null) {",
        "if (resume !== undefined && this.workload === null && false) {",
    ),
    (
        "harness.ts",
        "...(saved !== undefined ? { resume: saved } : {}),",
        "...(saved !== undefined && saved.complete ? { resume: saved } : {}),",
    ),
    (
        "harness.ts",
        'if (saved.manifest["perturb.sdk"] !== "typescript") {',
        'if (saved.manifest["perturb.sdk"] === undefined) {',
    ),
    (
        "harness.ts",
        "stated.get(entry) !== identity[entry])",
        "stated.has(entry) && Object.hasOwn(identity, entry) && stated.get(entry) !== identity[entry])",
    ),
    (
        "harness.ts",
        "if (own !== undefined) throw new ValidationError(",
        "if (own !== undefined && false) throw new ValidationError(",
    ),
    ("harness.ts", 'workload.trim() === ""', 'workload === ""'),
    (
        "harness.ts",
        "workload === undefined ? null : fingerprint(workload)",
        "workload === undefined ? null : workload",
    ),
    (
        "harness.ts",
        "[PROMPT]: fingerprint(prompt)",
        "[PROMPT]: fingerprint(prompt.slice(0, 0))",
    ),
    # The summaries and the files of a search.
    ("harness.ts", "        first.unhandled,\n", "        false,\n"),
    ("harness.ts", "failed + passed + missed,", "failed + (passed + missed) * 0,"),
    (
        "harness.ts",
        "this.findings = [...this.cases.values()].flatMap((s) => s.findings);",
        "this.findings = [];",
    ),
    (
        "harness.ts",
        "this.case === null ? file : `${this.case}/${file}`",
        "this.case === null ? file : file",
    ),
    (
        "harness.ts",
        'if (this.stopped && failed?.issues.length === 1 && failed.issues[0] === "aborted") {',
        "if (this.stopped && failed === undefined) {",
    ),
    (
        "harness.ts",
        "        ...this.whyControlFailed(e),\n",
        "        ...this.whyControlFailed(e).slice(0, 0),\n",
    ),
    (
        "harness.ts",
        "const first = Math.max(0, steps.length - LAST_STEPS);",
        "const first = Math.min(0, steps.length - LAST_STEPS);",
    ),
    (
        "harness.ts",
        "const trying = alone.length > 0 ?",
        "const trying = alone.length < 0 ?",
    ),
    (
        "harness.ts",
        "if (pending > 0) return `incomplete:",
        "if (pending < 0) return `incomplete:",
    ),
    (
        "harness.ts",
        "new Set(e.varied.map((v) => JSON.stringify([v.operation, v.agent, v.invocation]))).size",
        "e.varied.length",
    ),
    (
        "harness.ts",
        '["violation", "incomplete"] as const).find(',
        '["incomplete", "violation"] as const).find(',
    ),
    (
        "harness.ts",
        "for (const name of this.cases.keys()) claim(",
        "for (const name of [...this.cases.keys()].slice(0, 0)) claim(",
    ),
    (
        "harness.ts",
        "for (const [name, found] of this.cases) found.write(child(folder, name));",
        "for (const [, found] of this.cases) found.write(folder);",
    ),
    ("harness.ts", '["run.json", "pool.json", "explore.json", "campaign.json"]', "[]"),
    (
        "harness.ts",
        "fault.agent !== null && fault.agent !== agent ?",
        "fault.agent !== null && fault.agent !== agent && false ?",
    ),
    (
        "harness.ts",
        'event.name === ANSWERED && who === "") continue;',
        'event.name === ANSWERED && who !== "") continue;',
    ),
    ("harness.ts", "(calls.get(event.call) ?? last)?.name", "last?.name"),
    (
        "harness.ts",
        '    if (check.kind === "calls") {\n      const made =',
        '    if (check.kind === "calls" && false) {\n      const made =',
    ),
    (
        "harness.ts",
        "const violation = rule.checks().some((c) => same(c, check))",
        "const violation = rule.checks().length > 0",
    ),
    ("harness.ts", '["unhandled", "exhausted"].includes(', '["unhandled"].includes('),
    (
        "harness.ts",
        "text === thrown(error) ? cause(error) : text",
        'text === thrown(error) && cause(error) !== "" ? `${text}: ${(error as Error).message}` : text',
    ),
    (
        "harness.ts",
        "error.errors.length > 0 && error.errors.every(signals)",
        "error.errors.length > 0 && error.errors.some(signals) && false",
    ),
    # How the harness is wired: a tool that is offered but not registered must end
    # the arm before the model can call it (the negative control of #89).
    (
        "fetch.ts",
        "if (unwired !== undefined) {\n      throw port.defect(",
        "if (unwired !== undefined && false) {\n      throw port.defect(",
    ),
    (
        "fetch.ts",
        "      throw port.defect(\n        new HarnessError(\n",
        "      throw ((error: Error): Error => error)(\n        new HarnessError(\n",
    ),
    (
        "fetch.ts",
        "if (Array.isArray(group)) return group.flatMap(named);",
        "if (Array.isArray(group)) return [];",
    ),
    (
        "fetch.ts",
        'if (type !== "function" && type !== "custom") return [type];',
        'if (type !== "function") return [type];',
    ),
    (
        "fetch.ts",
        'get(isObject(nested) ? nested : tool, "name")',
        'get(isObject(nested) ? tool : tool, "name")',
    ),
    (
        "fetch.ts",
        "  wiring.seam(operation, INTERVENTIONS);\n",
        "  wiring.seam(operation);\n",
    ),
    (
        "fetch.ts",
        "if (!wiring.faulted(operation)) return inner;",
        "if (!wiring.faulted(operation) && false) return inner;",
    ),
    (
        "fetch.ts",
        '    errorNote: "provider_error",\n    retryAfter: options.retryAfter ?? true,\n',
        "    retryAfter: options.retryAfter ?? true,\n",
    ),
    ("fetch.ts", "retryAfter: options.retryAfter ?? true,", "retryAfter: true,"),
    (
        "fetch.ts",
        "const response = await send(input, sent);",
        "const response = await send(input, sent === init ? sent : init);",
    ),
    (
        "tools.ts",
        "if (Array.isArray(definitions)) throw",
        "if (Array.isArray(definitions) && false) throw",
    ),
    (
        "tools.ts",
        "const { part } = executor(name, definition);",
        'const { part } = { ...executor(name, definition), part: null as Executor["part"] };',
    ),
    (
        "tools.ts",
        'if (typeof called === "string" && called !== name) {',
        'if (typeof called === "string" && called !== name && false) {',
    ),
    (
        "tools.ts",
        "...(options.agent !== undefined ? { agent: options.agent } : {}),",
        "...(options.agent !== undefined && false ? { agent: options.agent } : {}),",
    ),
    (
        "tools.ts",
        "if (wiring.discovering) return definitions",
        "if (wiring.discovering && false) return definitions",
    ),
    ("tools.ts", "    commits: wiring.probes(),\n", ""),
    ("tools.ts", "    fixtures: wiring.fixtures(),\n", ""),
    ("tools.ts", "agent: options.agent ?? wiring.agent,", "agent: wiring.agent,"),
    (
        "tools.ts",
        "{ value: (original as Function).name, configurable: true }",
        '{ value: "value", configurable: true }',
    ),
    # A team's own host (ADR 0057) and the grammar it shares.
    (
        "host.ts",
        "if (!Array.isArray(variants) || variants.length === 0) {",
        "if (variants.length === 0) {",
    ),
    (
        "host.ts",
        "if (new Set(variants).size !== variants.length) throw",
        "if (new Set(variants).size !== variants.length && false) throw",
    ),
    (
        "host.ts",
        'error.message.startsWith("unrecognized arguments:") ? PROG : prog',
        'error.message.startsWith("unrecognized arguments:") ? prog : prog',
    ),
    (
        "host.ts",
        "if (stopping || !SEARCHES.includes(command)) {",
        "if (stopping && SEARCHES.includes(command)) {",
    ),
    (
        "host.ts",
        "if (stopping || !SEARCHES.includes(command)) {",
        "if (stopping || SEARCHES.includes(command)) {",
    ),
    (
        "host.ts",
        "if (!(harness instanceof Harness)) throw",
        "if (!(harness instanceof Harness) && false) throw",
    ),
    ("host.ts", "if (harness.cases.size === 0) {", "if (harness.cases.size < 0) {"),
    (
        "host.ts",
        "(stopFile !== null && existsSync(stopFile))",
        "(stopFile !== null && !existsSync(stopFile))",
    ),
    ("host.ts", "    if (signal.aborted) {\n", "    if (signal.aborted && false) {\n"),
    (
        "host.ts",
        "if (!(error instanceof ValidationError || system)) throw error;",
        "if (!(error instanceof ValidationError || (system && false))) throw error;",
    ),
    ("host.ts", '    process.removeListener("SIGINT", interrupt);\n', ""),
    ("host.ts", "[...new Set(options.cases)]", "[...options.cases]"),
    (
        "host.ts",
        "if (resume !== null && cases.length !== 1) {",
        "if (resume !== null && cases.length !== 1 && false) {",
    ),
    ("host.ts", "{ parallel: Number(options.parallel) }", "{ parallel: 1 }"),
    (
        "host.ts",
        "...(resume === null ? {} : { resume }),",
        '...(resume === null || resume !== "" ? {} : { resume }),',
    ),
    (
        "host.ts",
        "minutes >= 1 && minutes <= MAX_MINUTES",
        "minutes >= 1 && minutes <= MAX_MINUTES + 1",
    ),
    ("host.ts", "if (!isFile(path)) {", "if (!isFile(path) && false) {"),
    (
        "host.ts",
        'for (const name of cases) claim(child(out, name), "exploration");',
        'for (const name of cases.slice(0, 0)) claim(child(out, name), "exploration");',
    ),
    ("host.ts", "if (ran % PROGRESS !== 0) return;", "if (ran % PROGRESS < 0) return;"),
    (
        "host.ts",
        "{ budget: Number(options.budget) }",
        "{ budget: Number(options.budget) + 1 }",
    ),
    (
        "host.ts",
        "{ depth: Number(options.depth) }",
        "{ depth: Number(options.depth) + 1 }",
    ),
    (
        "host.ts",
        "    if (!found.complete) {\n",
        "    if (!found.complete && false) {\n",
    ),
    (
        "host.ts",
        'found.control === "violation" ? "violation" : "incomplete"',
        'found.control === "violation" ? "incomplete" : "incomplete"',
    ),
    (
        "host.ts",
        "  return exitCode({ verdict });\n",
        '  return exitCode({ verdict: "passed" });\n',
    ),
    (
        "host.ts",
        "if (evidence !== undefined) {",
        "if (evidence !== undefined && false) {",
    ),
    (
        "host.ts",
        '"explore.json")) && !harness.cases.has(name)) {',
        '"explore.json")) && !harness.cases.has(name) && false) {',
    ),
    (
        "host.ts",
        "`## Perturb gate: ${name} ${variant}: ${verdict}`",
        "`## Perturb gate: ${name}${variant.slice(0, 0)}: ${verdict}`",
    ),
    (
        "host.ts",
        "if (data.length > DEFINITION_LIMIT) {",
        "if (data.length > DEFINITION_LIMIT + 1) {",
    ),
    ("host.ts", "FINDING.exec(name)?.[1]", "FINDING.exec(name)?.[0]"),
    (
        "host.ts",
        "{ variant: options.variant, signal });",
        "{ variant: options.variant, ...(signal.aborted ? { signal } : {}) });",
    ),
    ("arguments.ts", '  "host accept": ["--baseline"],\n', ""),
    ("arguments.ts", '  "host gate": ["--baseline"],\n', ""),
    (
        "arguments.ts",
        'command.startsWith("host ") && command !== "host reproduce"',
        'command.startsWith("host ")',
    ),
    (
        "arguments.ts",
        '"host gate": [...SEARCHING, "--baseline", "--out"],',
        '"host gate": [...SEARCHING, "--resume", "--baseline", "--out"],',
    ),
    (
        "arguments.ts",
        '  "--budget",\n  "--work",\n  "--parallel",\n  "--bound",\n',
        '  "--budget",\n  "--work",\n  "--bound",\n',
    ),
    (
        "arguments.ts",
        '"host capabilities": ["--variant"],',
        '"host capabilities": ["--variant", "--budget"],',
    ),
    (
        "arguments.ts",
        'values.get("--variant") ?? variants?.[0] ?? "fixed"',
        'values.get("--variant") ?? variants?.at(-1) ?? "fixed"',
    ),
    (
        "arguments.ts",
        '!(variants ?? ["fixed", "broken"]).includes(text)',
        '!(variants ?? ["fixed", "broken"]).some((v) => text.startsWith(v))',
    ),
    # init --agent writes the toy agent it was asked for, overwrites nothing, and
    # what it writes runs: a main variant with no finding, a broken one gated out.
    ("arguments.ts", '    init: ["--agent"],\n', "    init: [],\n"),
    (
        "arguments.ts",
        'if (name === "--agent" && !SCAFFOLDS.includes(text)) {',
        'if (name === "--agent" && !SCAFFOLDS.includes(text) && false) {',
    ),
    (
        "cli.ts",
        "if (args.agent !== null) return scaffold(args.agent);",
        'if (args.agent === "") return scaffold(args.agent);',
    ),
    (
        "cli.ts",
        "    if (existsSync(name)) throw new ValidationError(",
        "    if (existsSync(name) && false) throw new ValidationError(",
    ),
    (
        "../scaffold/plain.mts.tmpl",
        "if (!this.careful) continue;",
        "if (this.careful) continue;",
    ),
    (
        "../scaffold/openai.mts.tmpl",
        "!ledger.refunds.includes(order)",
        "ledger.refunds.length < 2",
    ),
    (
        "../scaffold/openai-agents.mts.tmpl",
        "!ledger.refunds.includes(order(input))",
        "ledger.refunds.length < 2",
    ),
    (
        "../scaffold/ai-sdk.mts.tmpl",
        "!ledger.refunds.includes(order)",
        "ledger.refunds.length < 2",
    ),
    (
        "../scaffold/langgraph.mts.tmpl",
        "!ledger.refunds.includes(order(input))",
        "ledger.refunds.length < 2",
    ),
    # LangChain sends every prompt and tool result to LangSmith where the
    # environment asks for it.
    *(
        (source, "  delete process.env[name];", "  void name;")
        for source in (
            "../scaffold/langgraph.mts.tmpl",
            "../hosts/refund_langgraph.ts",
        )
    ),
    (
        "../scaffold/perturb-host.mts.tmpl",
        'variants: ["main", "broken"]',
        'variants: ["main"]',
    ),
    # The calls of one answer that start together are one gather (ADR 0067):
    # said only when both halves are wired, and each call in its own place.
    (
        "harness.ts",
        "(this.answers.read && this.answers.routed.size > 0)",
        "this.answers.routed.size > 0",
    ),
    (
        "harness.ts",
        "(this.answers.read && this.answers.routed.size > 0)",
        "this.answers.read",
    ),
    (
        "harness.ts",
        "(id !== null ? call.id === id : call.name === tool && states(call, input))",
        "call.id === id || (call.name === tool && states(call, input))",
    ),
    ("harness.ts", "call.name === tool && states(", 'tool !== "" && states('),
    ("harness.ts", "this.waiting.findLast(asked)", "this.waiting.find(asked)"),
    ("harness.ts", "this.waiting.splice(at, 1)", "this.waiting.slice(at, at + 1)"),
    (
        "harness.ts",
        "if (input === call.arguments) return true;",
        'if (input === call.arguments) return input === "";',
    ),
    (
        "harness.ts",
        "calls.filter((call) => this.routed.has(call.name))",
        'calls.filter((call) => this.routed.size > 0 && call.name !== "")',
    ),
    ("tools.ts", 'member(args[1], "toolCallId")', 'member(args[1], "toolCall")'),
    (
        "tools.ts",
        'member(member(args[2], "toolCall"), "callId")',
        'member(member(args[2], "toolCall"), "call_id")',
    ),
    (
        "tools.ts",
        'member(member(args[2], "toolCall"), "id")',
        'member(member(args[2], "toolCall"), "callId")',
    ),
    (
        "tools.ts",
        "route, signal instanceof AbortSignal ? signal : null)",
        "route, null)",
    ),
    ("tools.ts", "wiring.answers.routed.add(name);", "void name;"),
    # Reading the answer places its calls in time and changes nothing else.
    ("fetch.ts", "answers.read = true;", "answers.read = false;"),
    (
        "fetch.ts",
        "if (done || FINISHED.test(events)) {",
        "if (done || (FINISHED.test(events) && false)) {",
    ),
    (
        "fetch.ts",
        "cancel: (reason) => reader.cancel(reason),\n    },\n    { highWaterMark: 0 },",
        "cancel: (reason) => reader.cancel(reason),\n    },\n    { highWaterMark: 1 },",
    ),
    (
        "fetch.ts",
        "cancel: (reason) => reader.cancel(reason),",
        "cancel: (reason) => void reason,",
    ),
    ("fetch.ts", "if (!response.ok || response.body", "if (response.body"),
    (
        "fetch.ts",
        '(!streamed && type !== "application/json")',
        "(!streamed && type === undefined)",
    ),
    ("fetch.ts", '"url", { value: url }', '"url", { value: url.slice(0, 0) }'),
    ("fetch.ts", '["\\n\\n", "\\r\\n\\r\\n", "\\r\\r"]', '["\\n\\n", "\\r\\r"]'),
    (
        "fetch.ts",
        'call.arguments += string(get(stated, "arguments"));',
        'call.arguments ||= string(get(stated, "arguments"));',
    ),
    ("fetch.ts", "call.id ??= typeof id", "call.id = typeof id"),
    (
        "fetch.ts",
        'blocks.filter((block) => block.type === "response.output_item.done")',
        'blocks.filter((block) => block.type === "response.output_item.added")',
    ),
    # A built-in tool of an SDK is wired through its host's methods, all of them,
    # or refused with what to do; one the host runs is never offered unseen.
    ("tools.ts", "if (part !== null) return type;", "if (part !== null) void type;"),
    (
        "tools.ts",
        'type === "provider" && typeof id === "string" ?',
        'type === "provided" && typeof id === "string" ?',
    ),
    (
        "tools.ts",
        'definition["isProviderExecuted"] === true;',
        'definition["isProviderExecuted"] === false;',
    ),
    (
        "tools.ts",
        'methods: ["createFile", "updateFile", "deleteFile"]',
        'methods: ["createFile", "updateFile"]',
    ),
    (
        "tools.ts",
        "(part === null ? copy : own(copy, part)) === held &&",
        "copy !== undefined && own(copy, String(part)) !== null &&",
    ),
    (
        "tools.ts",
        "own(held, method) === executes[method]",
        "held !== null && method in held",
    ),
    (
        "tools.ts",
        "built && Object.hasOwn(REFUSED, type) ? REFUSED[type] : null",
        "built && Object.hasOwn(REFUSED, type) && false ? REFUSED[type] : null",
    ),
    (
        "tools.ts",
        'type !== "function" || typeof definition["invoke"] === "function"',
        'type !== "" || typeof definition["invoke"] === "function"',
    ),
    (
        "fetch.ts",
        'if (type !== "function" && type !== "custom") return [type];',
        'if (type !== "function" && type !== "custom") return [];',
    ),
    (
        "fetch.ts",
        'get(tool, "execution") !== "client"',
        'get(tool, "execution") !== null',
    ),
    (
        "fetch.ts",
        'isObject(environment) && get(environment, "type") !== "local"',
        "isObject(environment)",
    ),
    (
        "fetch.ts",
        'PROVIDED.has(type) || type.startsWith("web_search")',
        'PROVIDED.has(type) || type === "web_search"',
    ),
    (
        "fetch.ts",
        'PROVIDED.has(type) || type.startsWith("web_search")',
        '(PROVIDED.has(type) && false) || type.startsWith("web_search")',
    ),
    (
        "fetch.ts",
        "...(Array.isArray(input) ? input.filter(isObject) : [])]",
        "...(Array.isArray(input) ? input.filter(isObject).slice(0, 0) : [])]",
    ),
    ("fetch.ts", '[get(tools, "add"), get(tools, "replace")]', '[get(tools, "add")]'),
    ("fetch.ts", 'named(get(entry, "definition"))', "named(entry)"),
    # A function that the agent holds unwired: refused where wireTools got it,
    # and otherwise a write that nothing recorded explains.
    (
        "tools.ts",
        "    watch(wiring, name, Reflect.get(definitions, name) as",
        "    if (name === null) watch(wiring, name, Reflect.get(definitions, name) as",
    ),
    (
        "tools.ts",
        "if ([...sessions].some((arm) => arm.attempt !== null)) return",
        "if ([...sessions].some((arm) => arm.attempt !== null && false)) return",
    ),
    (
        "tools.ts",
        "for (const arm of sessions) new Port(arm).defect(error);",
        "for (const arm of sessions) void arm;",
    ),
    ("tools.ts", "if (sessions.size === 0) restore();", "void restore;"),
    (
        "tools.ts",
        "if (before === undefined) Reflect.deleteProperty(definition, key);",
        "if (before === undefined) void key;",
    ),
    (
        "harness.ts",
        "this.session?.recorded() === recorded && !this.session.busy()",
        "recorded !== -1 && this.session?.busy() === false",
    ),
    (
        "harness.ts",
        "this.session?.recorded() === recorded && !this.session.busy()",
        "this.session?.recorded() === recorded",
    ),
    (
        "harness.ts",
        "      await wiring.answers.check();\n    } catch (error) {",
        "    } catch (error) {",
    ),
    (
        "harness.ts",
        "      await wiring.answers.check();\n      // The agent's own failure",
        "      // The agent's own failure",
    ),
    (
        "harness.ts",
        "      return { value: await probe() };\n    } catch {\n      return null;",
        "      return { value: await probe() };\n    } catch (error) {\n      throw error;",
    ),
    ("fetch.ts", "    await answers.check();\n", ""),
    (
        "fetch.ts",
        "await place(answeredCalls(surface, streamed, whole));",
        "void place(answeredCalls(surface, streamed, whole));",
    ),
]


# Wrong rules in the TypeScript engine, its reader, built-in targets, reports
# and command line (ADR 0038). Each must fail its own suite, which runs the
# shared vectors; conformance/compare.py adds the other two runtimes' records.
# The package compiles with noUnusedLocals and noUnusedParameters, so a mutant
# keeps every symbol it disables referenced.
TYPESCRIPT = [
    # Moved findings must satisfy alignment, precedence, subset and claiming.
    (
        "report.ts",
        "return covered + tail === alignment.longest;",
        "return covered + tail <= alignment.longest;",
    ),
    (
        "report.ts",
        "if (exactFindings.has(earlierKey)) continue;",
        "if (exactFindings.has(earlierKey) && laterViolations.length === 0) continue;",
    ),
    (
        "report.ts",
        "!subset(broken(later.candidate), broken(earlier.candidate))",
        "!subset(broken(later.candidate), broken(later.candidate))",
    ),
    (
        "report.ts",
        "claimedLater.has(later.index) ||",
        "claimedLater.has(-later.index - 1) ||",
    ),
    (
        "report.ts",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value, fault.calls])",
        "JSON.stringify([fault.operation, fault.agent, fault.ms, fault.value, fault.calls])",
    ),
    (
        "report.ts",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value, fault.calls])",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.value, fault.calls])",
    ),
    (
        "report.ts",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value, fault.calls])",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.calls])",
    ),
    (
        "report.ts",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value, fault.calls])",
        "JSON.stringify([fault.operation, fault.kind, fault.agent, fault.ms, fault.value])",
    ),
    (
        "report.ts",
        "    } else {\n      laterViolations.push({ candidate: c, number: findingNumber, index });",
        "    }\n    {\n      laterViolations.push({ candidate: c, number: findingNumber, index });",
    ),
    (
        "tools.ts",
        'if (typeof value !== "object" || value === null) {',
        'if (false && (typeof value !== "object" || value === null)) {',
    ),
    (
        "tools.ts",
        'if (descriptor === undefined || !("value" in descriptor)) {',
        'if (false && (descriptor === undefined || !("value" in descriptor))) {',
    ),
    (
        "tools.ts",
        '[method] as Function) === "AsyncGeneratorFunction") {',
        '[method] as Function) === "AsyncGeneratorFunction" && false) {',
    ),
    (
        "tools.ts",
        'typeof (result as { [Symbol.asyncIterator]?: unknown })[Symbol.asyncIterator] === "function")',
        'typeof (result as { [Symbol.asyncIterator]?: unknown })[Symbol.asyncIterator] === "function" && false)',
    ),
    (
        "tools.ts",
        "heldWrite ? withArmSignal(args, method, session.signal) : args,",
        "heldWrite && false ? withArmSignal(args, method, session.signal) : args,",
    ),
    (
        "tools.ts",
        "if (!held && signal instanceof AbortSignal) signal.throwIfAborted();",
        "if (!held && signal instanceof AbortSignal) void signal.aborted;",
    ),
    (
        "tools.ts",
        "wrappers.has(holder[method] as Function)",
        "wrappers.has(holder[method] as Function) && false",
    ),
    # A spread of a wired definition keeps the method an SDK's tool() runs.
    ("tools.ts", "descriptors[key]?.enumerable ?? false;", "false;"),
    (
        "tools.ts",
        "if (prototype !== Object.prototype && prototype !== null) {\n"
        "    throw new TypeError(`Tool ${name} must be a plain object`);",
        "if (false && (prototype !== Object.prototype && prototype !== null)) {\n"
        "    throw new TypeError(`Tool ${name} must be a plain object`);",
    ),
    (
        "tools.ts",
        "for (const key of Reflect.ownKeys(container)) {\n"
        '    if (typeof key !== "string") throw new TypeError(`Tool ${name} keys must be strings`);',
        "for (const key of Object.keys(container)) {\n"
        '    if (typeof key !== "string") throw new TypeError(`Tool ${name} keys must be strings`);',
    ),
    (
        "tools.ts",
        'if (typeof key !== "string") throw new TypeError(`Tool ${name} keys must be strings`);',
        'if (typeof key !== "string" && false) throw new TypeError(`Tool ${name} keys must be strings`);',
    ),
    (
        "tools.ts",
        "original as (...args: unknown[]) => unknown,\n"
        "            holder,\n"
        "            heldWrite ? withArmSignal",
        "original as (...args: unknown[]) => unknown,\n"
        "            copy,\n"
        "            heldWrite ? withArmSignal",
    ),
    (
        "engine.ts",
        'throw this.raise("response_loss");',
        'throw this.raise("timeout");',
    ),
    (
        "engine.ts",
        'throw this.raise("response_loss");',
        "void this.schedule;",
    ),
    (
        "engine.ts",
        "        return result;\n      } finally {\n        this.running.delete(call);",
        "        return (void result, undefined as unknown as T);\n      } finally {\n        this.running.delete(call);",
    ),
    (
        "tools.ts",
        "  for (const key of Reflect.ownKeys(definitions)) {\n    if (typeof key",
        "  for (const key of Object.keys(definitions)) {\n    if (typeof key",
    ),
    (
        "tools.ts",
        "throw new ValidationError(`Tool '${key}' is not wired for this arm`);",
        "void new ValidationError(`Tool '${key}' is not wired for this arm`);",
    ),
    (
        "tools.ts",
        "    if (kind === undefined) refuse(new ValidationError(`Register tool '${name}' with the Perturb scenario`));",
        "    if (kind === undefined) { Object.defineProperty(copies, name, { value: definition, enumerable: true }); continue; }",
    ),
    (
        "tools.ts",
        'if (kind === "write" && probe === undefined)',
        'if (kind === "write" && probe === undefined && false)',
    ),
    (
        "tools.ts",
        "const answer = fixture(value, args[0]);",
        "const answer = (void fixture, value);",
    ),
    (
        "tools.ts",
        'typeof (answer as { then?: unknown }).then === "function"',
        'typeof (answer as { then?: unknown }).then === "function" && false',
    ),
    (
        "tools.ts",
        "const dispatch = signal instanceof AbortSignal ? { agent, signal } : { agent };",
        "const dispatch = { agent };",
    ),
    (
        "tools.ts",
        'signal = (details as Record<string, unknown>)["signal"];',
        "signal = (void details, undefined);",
    ),
    (
        "tools.ts",
        'if (kind === "call") return port.call(name, invoke, dispatch);',
        'if (kind === "call") return invoke();',
    ),
    (
        "tools.ts",
        "return new Receipt(result, !isDeepStrictEqual(await observe(), before));",
        "return new Receipt(result, (await observe(), void before, false));",
    ),
    (
        "tools.ts",
        "        const observe = async (): Promise<unknown> => {\n"
        "          try {\n"
        "            return await (probe as Probe)();\n"
        "          } catch (error) {\n"
        "            if (cancelled(error)) throw error;\n"
        "            throw port.defect(error);\n"
        "          }\n"
        "        };",
        "        const observe = async (): Promise<unknown> => {\n"
        "          try {\n"
        "            return await (probe as Probe)();\n"
        "          } catch (error) {\n"
        "            if (cancelled(error)) throw error;\n"
        "            throw error;\n"
        "          }\n"
        "        };",
    ),
    (
        "tools.ts",
        "if (!(error instanceof Error)) throw port.defect(error);",
        "if (!(error instanceof Error)) throw error;",
    ),
    # The scripted model (ADR 0084), which conformance/scripted-model.json holds
    # to the Python and C# models.
    (
        "scripted.ts",
        "return chatDocument(step, this.#requests, results.length, this.#model);",
        "return chatDocument(step, this.#requests, results.length - 1, this.#model);",
    ),
    (
        "scripted.ts",
        'if (body["tool_choice"] === "none" && typeof step !== "string") step = "";',
        'if (body["tool_choice"] === "none" && typeof step !== "string" && false) step = "";',
    ),
    (
        "scripted.ts",
        "items.push(...structuredClone(stored));",
        "void structuredClone(stored);",
    ),
    (
        "scripted.ts",
        'return typeof parsed === "string" ? parsed : found;',
        'return typeof parsed === "string" ? found : found;',
    ),
    (
        "scripted.ts",
        "Array.isArray(step) && step.length > 0 && step.every(toolCall)",
        "Array.isArray(step) && step.length >= 0 && step.every(toolCall)",
    ),
    ("scripted.ts", "\n    return answer(404, {", "\n    return answer(200, {"),
    (
        "scripted.ts",
        "init?.signal?.throwIfAborted();\n"
        "    if (input instanceof Request) input.signal.throwIfAborted();\n"
        "    const url",
        "void init?.signal?.aborted;\n"
        "    if (input instanceof Request) input.signal.throwIfAborted();\n"
        "    const url",
    ),
    (
        "scripted.ts",
        '.filter((tool) => tool["type"] === "function")',
        '.filter((tool) => tool["type"] === "function" || true)',
    ),
    # The recorded model of a distilled script (ADR 0075), which answers one
    # arm's turns and never reads a request.
    (
        "scripted.ts",
        "this.#turns = script[options.arm];",
        "this.#turns = script.treatment;",
    ),
    (
        "scripted.ts",
        "init?.signal?.throwIfAborted();\n"
        "    if (input instanceof Request) input.signal.throwIfAborted();\n"
        "    this.#requests += 1;",
        "void init?.signal?.aborted;\n"
        "    if (input instanceof Request) input.signal.throwIfAborted();\n"
        "    this.#requests += 1;",
    ),
    ("scripted.ts", "\n      return answer(404, {", "\n      return answer(200, {"),
    (
        "scripted.ts",
        'const chat = path.endsWith("/chat/completions");',
        'const chat = path.endsWith("/chat/completions") && JSON.parse(String(init?.body ?? "{}")) !== null;',
    ),
    ("scripted.ts", "        503,\n", "        400,\n"),
    (
        "scripted.ts",
        "return { name, arguments: built };",
        "return { name, arguments: {} };",
    ),
    (
        "scripted.ts",
        ": turn !== undefined && index + 1 < this.#turns.length",
        ": turn !== undefined && index + 1 <= this.#turns.length",
    ),
    ("scripted.ts", "const offset = this.#calls;", "const offset = this.#calls * 0;"),
    # A fault meant for one agent applies to every agent, yet the parameter stays
    # read, as the compiler requires.
    (
        "engine.ts",
        "(fault.agent !== null && fault.agent !== agent) ||",
        '(fault.agent !== null && agent === "") ||',
    ),
    ("engine.ts", "(fault.after !== null && !this.marks.has(fault.after))", "false"),
    ("engine.ts", "this.calls <= fault.end &&", "this.calls < fault.end &&"),
    ("engine.ts", "(idx + 1) * 9176", "idx * 9176"),
    ("engine.ts", "this.deferred.shift() as number", "this.deferred.pop() as number"),
    (
        "engine.ts",
        "distinct !== null && distinct <= 1",
        "distinct !== null && distinct < 1",
    ),
    (
        "reader.ts",
        "  verdict(row, plan, legacy, control);\n}",
        "  void verdict, control;\n}",
    ),
    ("reader.ts", 'has(obj, "verdict") && obj["verdict"] !== record.verdict', "false"),
    ("reader.ts", 'has(obj, "assurance") !== (assurance !== null) ||', "false ||"),
    (
        "model.ts",
        "if (this.apiVersion === V3) this.refusePhases(declared);",
        "if (this.apiVersion === V3) void this.refusePhases;",
    ),
    ("model.ts", "if (!Number.isSafeInteger(integral))", "if (false)"),
    (
        "model.ts",
        '${digits.slice(exponent + 1) || "0"}',
        "${digits.slice(exponent + 1)}",
    ),
    (
        "report.ts",
        "new Set(complete.map(signature)).size",
        "Math.min(1, new Set(complete.map(signature)).size)",
    ),
    ("targets.ts", "readUInt32BE(0) % 10 === 0", "readUInt32BE(0) % 10 === 1"),
    (
        "targets.ts",
        'return amount > 0 && amount <= 5000 && age <= 30 ? "eligible" : "review";\n  };\n  const issue = async (): Promise<boolean> => {\n    attempts += 1;\n    const key = fixed ? order : `${order}-${attempts}`;',
        'return amount > 0 && amount <= 5000 && age <= 30 ? "eligible" : "review";\n  };\n  const issue = async (): Promise<boolean> => {\n    attempts += 1;\n    const key = order;',
    ),
    (
        "targets.ts",
        "(same(doc, entry(source)) ? source : 1)",
        "(same(doc, doc) ? source : 1)",
    ),
    (
        "cli.ts",
        "    if (f.after) when.push(`after mark ${f.after}`);\n    const effect",
        "    const effect",
    ),
    (
        "cli.ts",
        "stopping || (stopFile !== null && existsSync(stopFile))",
        "stopping || (stopFile !== null && existsSync(stopFile) && false)",
    ),
    ("engine.ts", "    this.starting += works.length;\n", ""),
    (
        "exploration.ts",
        "if (keys(options.interventions).length > MAX_KINDS) {",
        "if (keys(options.interventions).length > MAX_KINDS + 1) {",
    ),
    # The definition's rows stay in memory with the search (#49).
    (
        "exploration.ts",
        "    boundary,\n    baseline,\n    stated,\n    v3 ? provenance : {},\n",
        "    boundary,\n    baseline.slice(1),\n    stated,\n    v3 ? provenance : {},\n",
    ),
    # A placement that changed nothing is ineffective, neither a pass nor a
    # gap, as in Python and C# (#50).
    (
        "exploration.ts",
        '!rules.has(e.rule) || e.exposure === "ineffective");',
        '!rules.has(e.rule) || e.exposure !== "applied");',
    ),
    (
        "exploration.ts",
        'if (!verdicts.has("passed") || verdicts.has("incomplete") || !this.complete) return "incomplete";',
        'if (verdicts.size === 0 || verdicts.has("incomplete") || !this.complete) return "incomplete";',
    ),
    (
        "exploration.ts",
        '            : ineffective(rows, plan.trials)\n              ? "ineffective"\n',
        '            : ineffective(rows, plan.trials)\n              ? "incomplete"\n',
    ),
    ("exploration.ts", '    count("ineffective"),\n', '    count("incomplete"),\n'),
    (
        "reader.ts",
        "    stated.every((x) => x.unknown === 0);",
        "    stated.every((x) => x.unknown >= 0);",
    ),
    (
        "reader.ts",
        '(verdict === "ineffective" && !unchanged) ||',
        '(verdict === "ineffective" && !unchanged && passing) ||',
    ),
    (
        "report.ts",
        'else if (after.candidates.every((c) => c.verdict === "ineffective")) {',
        'else if (after.candidates.every((c) => c.verdict === "incomplete")) {',
    ),
    ("model.ts", "    for (const kind of [...custom].sort()) label(kind);\n", ""),
    (
        "fetch.ts",
        "Object.hasOwn(STATUS, kind) ? (STATUS[kind] as number) : 500",
        "(STATUS[kind] ?? 500)",
    ),
    (
        "engine.ts",
        "  const plan = Experiment.parse(given.definition(), { custom });",
        "  const plan = given;",
    ),
    (
        "report.ts",
        "JSON.stringify([events, metrics, row.issues, facts, decisions])",
        "JSON.stringify([events, metrics, row.issues, facts.slice(0, 0), decisions.slice(0, 0)])",
    ),
    (
        "arguments.ts",
        'if (name === "--stop-file" && BLANK.test(text)) {',
        'if (name === "--stop-file" && BLANK.test(text + "x")) {',
    ),
    # Facts and the fact checks count and permits (ADR 0026).
    ("obligations.ts", "seen + 1 > c.max", "seen > c.max"),
    ("obligations.ts", "      available.set(scope, 0);\n", ""),
    ("obligations.ts", "if (left > 0) {", "if (left >= 0) {"),
    (
        "obligations.ts",
        "[(facts[index] as Fact).complete, index + 1]",
        "[true, index + 1]",
    ),
    (
        "obligations.ts",
        "if (sealed.has(seal) && roles.has(fact.role)) {",
        "if (sealed.has(seal) && roles.has(fact.role) && false) {",
    ),
    (
        "obligations.ts",
        'anchor = integer(obj["anchor"], anchor, events);',
        'anchor = integer(obj["anchor"], 0, events);',
    ),
    (
        "model.ts",
        "if (low !== null && high !== null && low > high) {",
        "if (low !== null && high !== null && low > high && false) {",
    ),
    (
        "engine.ts",
        "result = (decisions.next().value as Decision).passed;",
        "result = Boolean(decisions);",
    ),
    (
        "engine.ts",
        "if (this.plan.facts.length === 0 && this.plan.profile === null) return;",
        "if (this.plan.facts.length < 0 && this.plan.profile === null) return;",
    ),
    (
        "engine.ts",
        "fact.anchored(this.events.length, ",
        "fact.anchored(0, ",
    ),
    (
        "reader.ts",
        "if (terminal && facts.length > 0) {",
        "if (terminal && facts.length > 0 && false) {",
    ),
    (
        "reader.ts",
        "decisions.some((d, n) => !d.equals(expected[n] as (typeof expected)[number]))",
        "decisions.some((d) => !d.equals(d))",
    ),
    (
        "report.ts",
        "  if (fact(decision.reference)) detail += `, after ${fact(decision.reference)}`;\n",
        "",
    ),
    (
        "cli.ts",
        "(f[slot] ? [slot, f[slot]] : [])",
        "[slot, f[slot]]",
    ),
    (
        "targets.ts",
        "if (fixed && ledger.stock <= 0) return",
        "if (fixed && ledger.stock < 0) return",
    ),
    # Domains, outages and the virtual clock (ADR 0030).
    ("engine.ts", "f.start <= this.calls + 1 &&", "f.start <= this.calls + 2 &&"),
    (
        "engine.ts",
        "(this.hits[idx] ?? 0) >= (this.faults[idx] as Fault).limit",
        "(this.hits[idx] ?? 0) > (this.faults[idx] as Fault).limit",
    ),
    ("engine.ts", "?.has(name)) return idx;", "?.has(name) && false) return idx;"),
    (
        "engine.ts",
        '.some((e) => e.kind !== "note" && e.kind !== "outage" && e.kind !== "release")',
        '.some((e) => e.kind !== "note")',
    ),
    # A deferral that only a note passed is ineffective (#106).
    (
        "engine.ts",
        '.some((e) => e.kind !== "note" && e.kind !== "outage" && e.kind !== "release")',
        ".some(() => true)",
    ),
    (
        "engine.ts",
        "          this.advance(f.ms);\n",
        "          this.advance(0 * f.ms);\n",
    ),
    (
        "engine.ts",
        "|| spawned || this.members.some((t) => !t.settled)) {",
        "|| spawned || this.members.some((t) => !t.settled && false)) {",
    ),
    (
        "engine.ts",
        "this.transitions(this.schedule.marked(name));",
        "this.schedule.marks.add(name);",
    ),
    (
        "engine.ts",
        "    this.transitions(this.schedule.entering());\n",
        "",
    ),
    (
        "engine.ts",
        "if (target > CLOCK_LIMIT) this.stop();\n    if (\n",
        "if (target > CLOCK_LIMIT && false) this.stop();\n    if (\n",
    ),
    ("engine.ts", "!Number.isInteger(ms) || ", ""),
    (
        "reader.ts",
        'if (time < schedule.clock) refuse("Virtual time cannot run backwards");',
        "",
    ),
    (
        "reader.ts",
        'if (strike && (event.kind !== "inject" || event.call !== current)) {',
        "if (strike && false) {",
    ),
    (
        "reader.ts",
        "if (before === 0 && schedule.entering().length > 0) {",
        "if (before === 0 && schedule.entering().length > 0 && false) {",
    ),
    (
        "reader.ts",
        "owed !== null || queue.length > 0 || before > 0 || owing]",
        "owed !== null || owing]",
    ),
    (
        "reader.ts",
        'if (owing && row.issues.length === 1 && row.issues[0] === "unhandled") {',
        'if (owing && row.issues.length === 1 && row.issues[0] === "unhandled-") {',
    ),
    # Windows refuses to replace a file that another process holds for a
    # moment; each replace waits out such a hold before it gives up.
    ("report.ts", "attempt >= REPLACE_WAITS.length", "attempt >= 0"),
    ("reader.ts", "floor = start + (fault.ms ?? 0);", "floor = start;"),
    (
        "reader.ts",
        "if (still && queue.length === 0 && time !== schedule.clock) {",
        "if (still && queue.length === 0 && time !== schedule.clock && false) {",
    ),
    (
        "model.ts",
        "if (after !== null && after === until)",
        "if (after !== null && after === until && false)",
    ),
    (
        "model.ts",
        'if (f.kind === "outage" && !names.has(f.domain as string)) {',
        'if (f.kind === "outage" && !names.has(f.domain as string) && false) {',
    ),
    (
        "model.ts",
        "if (!operations.has(member)) {",
        "if (!operations.has(member) && false) {",
    ),
    (
        "report.ts",
        "${f.domain || f.operation} never fired",
        "${f.operation} never fired",
    ),
    ("cli.ts", '        ...(e.time !== null ? ["at", e.time] : []),\n', ""),
    ("cli.ts", "      if (f.until) when.push(`until mark ${f.until}`);\n", ""),
    (
        "targets.ts",
        "if (fixed) wait = Math.min(2 * wait, 60000);",
        "if (fixed) wait = Math.min(wait, 60000);",
    ),
    # Entries checked in JavaScript's key order, which lists index-like keys
    # first, would refuse a different entry from the one Python refuses.
    ("model.ts", "        keys.push(key);\n", ""),
    (
        "model.ts",
        "  const pairs = inOrder(entries);",
        "  const pairs = Object.entries(entries);",
    ),
    (
        "model.ts",
        "  const declared = inOrder(value).map(",
        "  const declared = Object.entries(value).map(",
    ),
    (
        "reader.ts",
        "of inOrder(raw)) provenance[label(key)]",
        "of Object.entries(raw)) provenance[label(key)]",
    ),
    ("reader.ts", "of inOrder(metrics)) {", "of Object.entries(metrics)) {"),
    ("model.ts", "  WRITTEN.set(obj, [...new Set(pairs.map(([key]) => key))]);\n", ""),
    # The numbered rules of relations, claims and assurances that no control above
    # breaks (#94): an unequal agrees fails, an equal changed misses a treatment and
    # an absent operand misses both; a claim of a commit passes, one of an unknown
    # effect or of no call beside one is open, and one of a call that committed
    # nothing fails. Independent trials keep their own draws, only their runs have an
    # assurance, and it counts, judges and replaces the arms' verdict.
    ("engine.ts", "    return equal;\n", "    return equal || null;\n"),
    ("engine.ts", "return equal ? null : true;", "return !equal;"),
    (
        "engine.ts",
        "!metrics.has(c.reference)) return null;",
        "!metrics.has(c.reference)) return false;",
    ),
    (
        "engine.ts",
        "if (calls.has(value)) return true;",
        "if (value >= 0) return true;",
    ),
    (
        "engine.ts",
        "if (unknown.has(value)) return null;",
        "if (unknown.size < 0) return null;",
    ),
    (
        "engine.ts",
        "return unknown.size > 0 && calls.size === 0 ? null : calls.size === 0;",
        "return calls.size === 0;",
    ),
    ("engine.ts", "if (value) return false;", "if (value) return null;"),
    (
        "engine.ts",
        "this.seed = plan.seed;",
        # 8991 more for each trial draws what the first trial draws.
        'this.seed = plan.seed + (plan.sampling === "independent" ? (trial - 1) * 8991 : 0);',
    ),
    (
        "engine.ts",
        'if (plan.sampling !== "independent") return null;',
        "if (plan.sampling === null) return null;",
    ),
    (
        "engine.ts",
        "while (survive * 10000n > BigInt(10000 - confidence) * scale) {",
        "while (survive * 10000n >= BigInt(10000 - confidence) * scale) {",
    ),
    (
        "engine.ts",
        'row.outcome === "Failed") && row.issues.every(',
        'row.outcome === "Failed") || row.issues.every(',
    ),
    (
        "engine.ts",
        'rows.filter((row) => row.outcome === "Failed").length,',
        'this.results.filter((row) => row.outcome === "Failed").length,',
    ),
    (
        "engine.ts",
        'if (verdict === "violation" || failed > 0) {',
        "if (failed > 0) {",
    ),
    ("engine.ts", 'reason = "attrition";', 'reason = "too_few";'),
    (
        "engine.ts",
        "return value === null ? arms(this) : value.verdict;",
        # value stays read, or the mutant would not compile (TS6133).
        "return value === null ? arms(this) : arms(this);",
    ),
    # Semantic profiles (ADR 0028): what a profile fixes in a definition, its
    # evaluator's binding and delivery rules, the control each treatment pairs
    # with, and the reader's checks of each.
    # The profile's binding rules: policy evidence matches its rule's predicate,
    # and an authority grant is consumed only within its scope.
    (
        "semantic_policy.ts",
        "f.role === r.predicate && f.value",
        "r.predicate === r.predicate && f.value",
    ),
    (
        "semantic_authority.ts",
        "    if (scope(item) !== wanted) continue;",
        '    if (scope(item).split(",").slice(3).join() !== wanted.split(",").slice(3).join()) continue;',
    ),
    # The reader: the row's operations and the control a treatment pairs with.
    # A record states what its host registered, and a reader holds every row
    # and listed call to it and fits its design through the runtime's own
    # validation (ADR 0052).
    (
        "reader.ts",
        '(e.kind === "call" && !registered.operations.has(e.name)) ||',
        '(e.kind === "call" && registered.operations.size < 0) ||',
    ),
    (
        "reader.ts",
        'registered.operations.get(e.name) !== "write"),',
        "!registered.operations.has(e.name)),",
    ),
    (
        "reader.ts",
        "if (listed.some((pairs) => !same(pairs.map(([k]) => k), pairs.map(([k]) => k).sort(byName)))) {",
        "if (listed.length < 0) {",
    ),
    (
        "reader.ts",
        "if (fit && registered !== null) fits(plan, registered);",
        "if (fit && registered !== null && plan.trials < 0) fits(plan, registered);",
    ),
    (
        "report.ts",
        "if (!sameRegistrations(run.registered, first.registered)) {",
        "if (!sameRegistrations(run.registered, first.registered) && runs.length < 0) {",
    ),
    (
        "report.ts",
        "filter(([key, value]) => b.get(key) !== value)",
        "filter(([key]) => !b.has(key))",
    ),
    (
        "report.ts",
        '.filter((key) => !key.startsWith("perturb.") && entry(',
        ".filter((key) => entry(",
    ),
    (
        "model.ts",
        "operations.size > MAX_OPERATIONS ||",
        "operations.size > MAX_OPERATIONS + 1 ||",
    ),
    # A goal judges only controls, takes no other value, needs v3 and
    # is written after the limit (ADR 0053, #72).
    (
        "engine.ts",
        'if (c.arm === "control" && treatment) return true;',
        'if (c.arm === "control" && !treatment) return true;',
    ),
    (
        "model.ts",
        'if (has(d, "arm") && d["arm"] !== "control") {',
        'if (has(d, "arm") && d["arm"] === null) {',
    ),
    (
        "model.ts",
        "if (version !== V3 && checks.some((c) => c.arm !== null)) {",
        "if (version !== V3 && checks.some((c) => c.arm !== null && c.limit === -1)) {",
    ),
    ("model.ts", '      ["arm", this.arm],\n', ""),
    # A fault on an operation tried alone is never combined or extended, and a
    # reader replays the stated operations, which must be registered ones, each
    # once, in ordinal order (ADR 0054, #72).
    (
        "exploration.ts",
        "!faults.some((f) => triedAlone(f, plan, single));",
        "!faults.some((f) => triedAlone(f, plan, single) && f.chance < 0);",
    ),
    (
        "exploration.ts",
        "if (prefix.length > 0 && e.lone(site, this.alone))",
        "if (prefix.length > 0 && e.lone(site, this.alone) && site.invocation < 0)",
    ),
    (
        "reader.ts",
        "!candidate.faults.some((f) => triedAlone(f, plan, single))",
        "!candidate.faults.some((f) => triedAlone(f, plan, single) && f.chance < 0)",
    ),
    (
        "reader.ts",
        "!same(alone, [...new Set(alone)].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))) ||",
        "alone.length < 0 ||",
    ),
    (
        "reader.ts",
        "!alone.every((a) => registered.operations.has(a))",
        "alone.length < 0",
    ),
    (
        "exploration.ts",
        "if (lone.length > 0 && plan.apiVersion !== V3) {",
        "if (lone.length > 0 && plan.apiVersion.length < 0) {",
    ),
    (
        "exploration.ts",
        "const unknown = lone.find((name) => !operations.has(name));",
        "const unknown = lone.find((name) => name.length < 0);",
    ),
    ("exploration.ts", "const DIGITS = 14 * 9;", "const DIGITS = 13 * 9;"),
    # An exploration's junit.xml and changes.html, as in the Python cases (#72).
    (
        "report.ts",
        'outputs.set("junit.xml", explorationJunit(exploration));',
        'outputs.set("junit.txt", explorationJunit(exploration));',
    ),
    (
        "report.ts",
        '["failure", `finding-${i + 1}.json`, c.issues.join(" ")]',
        '["skipped", `finding-${i + 1}.json`, c.issues.join(" ")]',
    ),
    (
        "report.ts",
        'e.control === "violation"\n        ? ["failure", "violation", text]',
        'e.control === "incomplete"\n        ? ["failure", "violation", text]',
    ),
    (
        "report.ts",
        'reasons.push("the search ran no candidate")',
        "reasons.slice()",
    ),
    (
        "report.ts",
        'reasons.push("every candidate changed nothing")',
        "reasons.slice()",
    ),
    (
        "report.ts",
        "const sized = (e.boundary?.size ?? 0) > 0;",
        "const sized = (e.boundary?.size ?? 0) < 0;",
    ),
    (
        "report.ts",
        'const stalled = e.candidates.filter((c) => c.verdict === "incomplete").length;',
        "const stalled: number = 0;",
    ),
    # SARIF as in the Python cases (ADR 0082).
    (
        "report.ts",
        'row.outcome === "Failed" ? "error" : "warning",',
        'row.outcome === "Failed" ? "warning" : "error",',
    ),
    (
        "report.ts",
        'const SARIF_LOGS = ["report.sarif", "explore.sarif", "changes.sarif"];',
        'const SARIF_LOGS = ["explore.sarif", "changes.sarif"];',
    ),
    (
        "report.ts",
        "new Map(SARIF_RULES.map(([rule], n) => [rule, n]))",
        "new Map(SARIF_RULES.map(([rule], n) => [rule, n + 1]))",
    ),
    (
        "report.ts",
        '`%${byte.toString(16).toUpperCase().padStart(2, "0")}`',
        '`%${byte.toString(16).padStart(2, "0")}`',
    ),
    (
        "report.ts",
        'if (kind !== "fixed") entries.push(',
        'if (kind !== "fixed" && kind !== "new") entries.push(',
    ),
    (
        "report.ts",
        '["finding", "error", `${name}: finding-',
        '["finding", "warning", `${name}: finding-',
    ),
    (
        "cli.ts",
        "reportExploration(found, out, args.sarif ? { sarif: args.path } : {});",
        "reportExploration(found, out, {});",
    ),
    (
        "arguments.ts",
        'if (name === "--dry-run" || name === "--sarif" || name === "--check") {',
        'if (name === "--dry-run" || name === "--check") {',
    ),
    # perturb migrate as in the Python cases (ADR 0083).
    (
        "migration.ts",
        'const changes = Object.hasOwn(value, "sampling") ? [] : [SAMPLING];',
        "const changes: string[] = [];",
    ),
    (
        "migration.ts",
        "[...changes, ...earlier(plan)]",
        "[...changes, ...(version === VERSION ? earlier(plan) : [])]",
    ),
    (
        "migration.ts",
        '{ sampling: "scripted", ...value, apiVersion: TARGET }',
        '{ ...value, sampling: "scripted", apiVersion: TARGET }',
    ),
    ("migration.ts", '  "domains",\n  "script",\n];', '  "domains",\n];'),
    (
        "migration.ts",
        "if (version === PREVIEW || version === V3) {",
        "if (version === V3) {",
    ),
    # The freeze of perturb.dev/v3 as in the Python cases (ADR 0092).
    (
        "reader.ts",
        "  refusePreview(document);\n  if (data.length > V1_RECORD_LIMIT",
        "  if (data.length > V1_RECORD_LIMIT",
    ),
    (
        "reader.ts",
        "  refusePreview(document);\n  return readRun(document, false, null);",
        "  return readRun(document, false, null);",
    ),
    (
        "reader.ts",
        '  refusePreview(document);\n  if (get(document, "apiVersion") !== V3) {',
        '  if (get(document, "apiVersion") !== V3) {',
    ),
    (
        "model.ts",
        "if (stated === PREVIEW) refuse(PREVIEW_DEFINITION);",
        "if (stated === `${PREVIEW}-`) refuse(PREVIEW_DEFINITION);",
    ),
    (
        "model.ts",
        "if (kind === undefined) refuse(UNSAMPLED);",
        'if (kind === undefined) return has(obj, "") ? refuse(UNSAMPLED) : [null, null, null];',
    ),
    (
        "cli.ts",
        'if (isSemantic(args.path, "explore.json")) {',
        'if (isSemantic(`${args.path}.none`, "explore.json")) {',
    ),
    (
        "cli.ts",
        'else if (isSemantic(args.path, "run.json")) {',
        'else if (isSemantic(`${args.path}.none`, "run.json")) {',
    ),
    ("migration.ts", 'if (f.kind === "response_loss") {', 'if (f.kind === "fail") {'),
    (
        "migration.ts",
        '} else if (f.kind !== "fail" && f.kind !== "timeout" && f.kind !== "delay") {',
        '} else if (f.kind !== "fail" && f.kind !== "timeout" && f.kind !== "delay" && f.kind !== "replace") {',
    ),
    (
        "migration.ts",
        "!apart(a, b, plan.maxCalls)",
        "(!apart(a, b, plan.maxCalls) || true)",
    ),
    (
        "migration.ts",
        '(!BUILT_INS.has(b.kind) || b.kind === "replace")',
        "!BUILT_INS.has(b.kind)",
    ),
    ("migration.ts", "  changes.push(CRASHES);\n", ""),
    (
        "migration.ts",
        'if (Object.hasOwn(value, "design")) {',
        'if (Object.hasOwn(value, "desing")) {',
    ),
    (
        "migration.ts",
        "return this.source === TARGET && this.changes.length === 0;",
        "return this.source === TARGET;",
    ),
    (
        "migration.ts",
        '    TARGET,\n    "scripted",\n',
        '    TARGET,\n    "independent",\n',
    ),
    ("migration.ts", '    sampling: "scripted",\n  };', "  };"),
    ("migration.ts", "[SAMPLING, ...earlier(design)]", "earlier(design)"),
    ("migration.ts", "<= 65536) return indented;", "<= 0) return indented;"),
    (
        "cli.ts",
        "} else if (args.out === null && migration.current) {",
        "} else if (args.out === null && migration.current && migration.changes.length > 0) {",
    ),
    (
        "cli.ts",
        "return args.check && outdated ? 1 : 0;",
        "return args.check && outdated && false ? 1 : 0;",
    ),
    ("report.ts", '["changes.html", page.replace(', '["changes.htm", page.replace('),
    (
        "report.ts",
        '"changes.xml", "changes.html"];',
        '"changes.xml"];',
    ),
    # changes.html states each line the command lines print, in its section.
    (
        "../../python/perturb/changes.html",
        '    ...c.reasons.map((reason) => ["reasons", reason]),\n',
        "",
    ),
    (
        "../../python/perturb/changes.html",
        '${m.before || "(none)"}',
        "${m.before}",
    ),
    (
        "../../python/perturb/changes.html",
        "`registered: ${side} ${what} ${name}",
        "`registered: ${what} ${name}",
    ),
    (
        "../../python/perturb/changes.html",
        "(by ${by(x)} before)",
        "(by ${by(x)})",
    ),
    (
        "../../python/perturb/changes.html",
        '...c.fixed.map((x) => ["fixed",',
        '...c.fixed.map((x) => ["unresolved",',
    ),
    (
        "exploration.ts",
        "if (Object.keys(options.manifest ?? {}).length > 0 && plan.apiVersion !== V3) {",
        "if (Object.keys(options.manifest ?? {}).length > 0 && plan.apiVersion.length < 0) {",
    ),
    (
        "reader.ts",
        'const control = arm === "treatment" ? (rows[rows.length - 1] as Trial).facts : null;',
        'const control = arm === "treatment" ? (rows[0] as Trial).facts : null;',
    ),
    (
        "engine.ts",
        "const control = treatment ? (rows[rows.length - 1] as Trial).facts : null;",
        "const control = treatment ? (rows[0] as Trial).facts : null;",
    ),
    # The evaluator: the delivery rule, for every profile, and the binding of
    # each profile's evidence to its operations.
    (
        "semantics.ts",
        'throw new ValidationError("The case must be delivered at the profile\'s first call");',
        "",
    ),
    (
        "semantics.ts",
        "if (delivery !== null && control !== null) {",
        'if (delivery !== null && control !== null && name !== "proposal.v1") {',
    ),
    (
        "semantics.ts",
        'throw new ValidationError("Evidence must bind to the selected search");',
        "",
    ),
    (
        "semantics.ts",
        'throw new ValidationError("Plan must bind to the selected handoff");',
        "",
    ),
    (
        "semantics.ts",
        'throw new ValidationError("Unlinked authority observation");',
        "",
    ),
    (
        "semantics.ts",
        'throw new ValidationError("Posting history contradicts commit receipts");',
        "",
    ),
    (
        "semantics.ts",
        'throw new ValidationError("Availability must bind to status then reconciliation");',
        "",
    ),
    (
        "semantics.ts",
        'new Decision(false, "post-count")',
        "decisions[posting] as Decision",
    ),
    # The host's tape reports to the row.
    ("engine.ts", "    this.session.observe(fact);", "    void this.session, fact;"),
    # What a profile fixes in a definition.
    (
        "model.ts",
        "  if (spec === undefined) {\n    refuse(`Use one of the profiles",
        '  if (spec === undefined || name === "proposal.v1") {\n    refuse(`Use one of the profiles',
    ),
    (
        "model.ts",
        "checks.some((c, n) => c.name !== names[n])",
        'checks.some((c) => !names.includes(c.name ?? ""))',
    ),
    (
        "model.ts",
        "if (faults.length !== 1 || !sameFault(faults[0] as Fault, fault)) {",
        "if (faults.length !== 1 || (!sameFault(faults[0] as Fault, fault) && false)) {",
    ),
    (
        "model.ts",
        "if (target !== name) refuse(`A definition of profile",
        "if (target !== name && false) refuse(`A definition of profile",
    ),
    (
        "model.ts",
        "if (operations.size !== fixed.size || [...fixed].some(([name, cap]) => operations.get(name) !== cap)) {",
        "if (operations.size < 0) {",
    ),
    (
        "model.ts",
        '  if (kind === "independent") {\n    refuse(`Profile',
        '  if (kind === "independent" && false) {\n    refuse(`Profile',
    ),
    # Attested checks are decided and explained as the profile's.
    (
        "engine.ts",
        "    if (DECIDED.has(c.kind)) {",
        '    if (DECIDED.has(c.kind) && c.kind !== "attested") {',
    ),
    (
        "report.ts",
        'rule = `${design.profile?.name ?? "profile"} ${c.name}`;',
        "rule = `${c.name}`;",
    ),
    # Exploration (slice 4a). An adapter reaches it only through its port, which
    # offers only the kinds a handler is registered for, and a record states
    # which calls were in a gather.
    (
        "engine.ts",
        "        new Set([...offers].filter((k) => this.interventions.has(k))),\n",
        '        new Set([...offers].filter((k) => this.interventions.has(k) && k === "")),\n',
    ),
    (
        "engine.ts",
        "        new Set([...offers].filter((k) => this.interventions.has(k))),\n",
        "        new Set(offers),\n",
    ),
    (
        "engine.ts",
        '    if (typeof offers === "string") {',
        '    if (typeof offers === "number") {',
    ),
    (
        "engine.ts",
        'this.emit("call", name, label(agent), 0, 0, null, null, facts.concurrent);',
        'this.emit("call", name, label(agent), 0, 0, null, null, false);',
    ),
    # explore.json credits each exposure to the rule that had it, and a search
    # reports the eligible sets it left unrun.
    (
        "exploration.ts",
        "const count = counts[rule - 1] as Record<string, number>;",
        "const count = counts[rule * 0] as Record<string, number>;",
    ),
    # A v3 search places the definition's outage from each call into
    # its domain and a fail or timeout with a limit above 1 as a failure that
    # lasts from each call of its operation, only from a call every arm made
    # at the same ordinal; that failure contains the fail at its call. A
    # treatment counts once per rule in the exposures, which a reader checks
    # per treatment, and a reader replays the listed ordinals (#76).
    (
        "exploration.ts",
        '    if (f.kind === "outage") {\n      const members',
        '    if (f.kind === "outage-") {\n      const members',
    ),
    (
        "exploration.ts",
        '} else if ((f.kind === "fail" || f.kind === "timeout") && f.limit > 1 && f.invocation === null) {',
        '} else if ((f.kind === "fail" || f.kind === "timeout") && f.limit > 256 && f.invocation === null) {',
    ),
    ("exploration.ts", "  if (plan.apiVersion !== V3) return placed;\n", ""),
    (
        "exploration.ts",
        "if (e.lasts) covered.add(",
        "if (e.lasts && e.limit < 0) covered.add(",
    ),
    (
        "exploration.ts",
        "    for (const [rule, exposure] of shownExposures(row)) {\n",
        "    for (const [rule, exposure] of row.events.flatMap((e) =>\n"
        '      e.kind === "inject" && e.exposure !== null ? [[e.rule, e.exposure] as const] : [],\n'
        "    )) {\n",
    ),
    (
        "reader.ts",
        "for (const kind of kinds) counted.push(Number(byRule.get(n) === kind));",
        "for (const kind of kinds) counted.push(byRule.size < 0 ? 0 : row.events.filter((e) => e.kind === "
        '"inject" && e.rule === n && e.exposure === kind).length);',
    ),
    (
        "exploration.ts",
        "entry.ordinals.size === 1 ? (entry.ordinals.values().next().value as number) : 0,",
        "Math.min(...entry.ordinals),",
    ),
    (
        "exploration.ts",
        "if (this.lasts || this.domain !== null) return site.ordinal > 0;",
        "if (this.lasts || this.domain !== null) return site.ordinal > 1;",
    ),
    (
        "exploration.ts",
        "if (this.domain !== null) return [...this.members].some((m) => alone.has(m));",
        "if (this.domain !== null) return alone.has(site.operation);",
    ),
    (
        "exploration.ts",
        "d.name === fault.domain && d.operations.some((o) => alone.has(o))",
        "d.name === fault.domain && !d.operations.some((o) => alone.has(o))",
    ),
    (
        "reader.ts",
        "            new Set(c.offers),\n            c.ordinal,\n",
        "            new Set(c.offers),\n            0,\n",
    ),
    (
        "exploration.ts",
        "candidates.length + search.superset + budget + stopped + size,",
        "candidates.length + search.superset + stopped + size,",
    ),
    (
        "exploration.ts",
        "return this.queued.size;",
        "return Math.max(0, this.queued.size - 1);",
    ),
    # Call budgets (#77): a calls check counts the calls of its operation (and
    # agent), needs v3, max 0..256 and a registered operation; the call
    # cap turns an arm that breaks one into Failed with exhausted, without
    # facts, unless a defect latched; readers, the search, the statistics and
    # the explanation follow.
    (
        "model.ts",
        'if (version !== V3 && checks.some((c) => c.kind === "calls")) {',
        'if (version !== V3 && checks.some((c) => c.kind === "calls-")) {',
    ),
    (
        "model.ts",
        'max: integer(d["max"], 0, 256),\n        agent: opt(d, "agent"),',
        'max: integer(d["max"], 0, 1000000),\n        agent: opt(d, "agent"),',
    ),
    (
        "model.ts",
        'if (c.kind === "calls" && !operations.has(String(c.operation))) {',
        'if (c.kind === "calls-" && !operations.has(String(c.operation))) {',
    ),
    (
        "engine.ts",
        "return callsMade(c, events) <= (c.max ?? 0);",
        "return callsMade(c, events) < (c.max ?? 0);",
    ),
    (
        "engine.ts",
        "(c.agent === null || e.agent === c.agent)",
        "(c.agent === null || true)",
    ),
    (
        "engine.ts",
        "      this.cap = true;\n      this.stop();\n",
        "      this.stop();\n",
    ),
    (
        "engine.ts",
        "} else if (latched === null && session.capped() && ",
        "} else if (session.capped() && ",
    ),
    (
        "engine.ts",
        'c.kind === "calls" && !check(c, events, new Map(), false)',
        "!check(c, events, new Map(), false)",
    ),
    (
        "engine.ts",
        ' || row.issues.at(-1) === "exhausted";\n  if (stopped && run.apiVersion === V3) {',
        ";\n  if (stopped && run.apiVersion === V3) {",
    ),
    (
        "reader.ts",
        '      row.outcome !== "Failed" ||\n      row.metrics.size > 0 ||\n',
        "      row.metrics.size > 0 ||\n",
    ),
    (
        "reader.ts",
        "      row.metrics.size > 0 ||\n      named.length === 0 ||\n",
        "      named.length === 0 ||\n",
    ),
    ("reader.ts", "      named.length === 0 ||\n", ""),
    (
        "reader.ts",
        "named.length !== broken.length ||\n      named.some((i, n) => i !== broken[n]) ||",
        "broken.length < 0 ||",
    ),
    (
        "reader.ts",
        '      (row.events.filter((e) => e.kind === "call").length !== plan.maxCalls'
        " && row.events.length <= 2028)\n",
        "      false\n",
    ),
    (
        "reader.ts",
        "infrastructure|exhausted)$/.test(",
        "infrastructure)$/.test(",
    ),
    (
        "reader.ts",
        "|unhandled|aborted|deadline|infrastructure|exhausted)$/;",
        "|unhandled|aborted|deadline|infrastructure)$/;",
    ),
    (
        "reader.ts",
        ' ||\n      issues[issues.length - 1] === "exhausted";',
        ";",
    ),
    (
        "report.ts",
        "observed ${callsMade(c, row.events)}",
        "observed ${callsMade(c, [])}",
    ),
    (
        "exploration.ts",
        ' || row.issues.at(-1) === "exhausted") {\n    const applied',
        ") {\n    const applied",
    ),
    ("exploration.ts", '    found.add("exhausted");\n', ""),
    (
        "targets.ts",
        "  while (!answered && (!fixed || tries < 3)) {",
        "  while (!answered && (fixed === fixed && tries < 3)) {",
    ),
    # Reconciled facts (#78): the runtime names the running call in each fact,
    # only while its operation runs; readers bound the call by the anchor and
    # require a call that could still run there; the reconciled check ties the
    # facts of a role to the commits of a write.
    (
        "engine.ts",
        "fact.anchor !== 0 || fact.call !== 0) {",
        "fact.anchor !== 0) {",
    ),
    ("engine.ts", "this.running.has(call) ? call : 0", "call"),
    ("engine.ts", "      this.running.add(call);\n", ""),
    ("engine.ts", "        this.running.delete(call);\n", ""),
    (
        "envelope.ts",
        "fact.anchor !== 0 || fact.call !== 0 || this.items.length",
        "fact.anchor !== 0 || this.items.length",
    ),
    (
        "envelope.ts",
        "const { call: _, ...fact } = f.document();",
        "const { ...fact } = f.document();",
    ),
    (
        "obligations.ts",
        "fs.map((f) => f.anchored(f.anchor, 0))",
        "fs.map((f) => f.anchored(f.anchor))",
    ),
    (
        "obligations.ts",
        'new Set(["count", "permits", "reconciled"])',
        'new Set(["count", "permits"])',
    ),
    (
        "obligations.ts",
        "      anchor: this.anchor,\n      call: this.call,\n",
        "      anchor: this.anchor,\n",
    ),
    (
        "obligations.ts",
        'const call = integer(obj["call"], 0, anchor);',
        'const call = integer(obj["call"], 0, 2048);',
    ),
    (
        "obligations.ts",
        'if ((e.kind === "commit" || e.kind === "unknown") && e.name === c.operation) {',
        'if (e.kind === "commit" || e.kind === "unknown") {',
    ),
    (
        "obligations.ts",
        '(e.kind === "commit" ? committed : unknown).add(e.call);',
        "committed.add(e.call);",
    ),
    (
        "obligations.ts",
        "    if (f.role !== c.role) continue;\n    if (!f.call)",
        '    if (f.role === "") continue;\n    if (!f.call)',
    ),
    (
        "obligations.ts",
        'if (!f.call) return new Decision(false, "unobserved", index);',
        "if (!f.call) continue;",
    ),
    (
        "obligations.ts",
        "if (effects[f.call - 1]?.name !== c.operation) return",
        "if (effects[f.call - 1]?.name === undefined) return",
    ),
    (
        "obligations.ts",
        "if (!committed.has(f.call) && !unknown.has(f.call)) {",
        "if (f.call < 0) {",
    ),
    (
        "obligations.ts",
        "if (closed && [...committed].some((call) => !named.has(call))) {",
        "if (closed && [...committed].some((call) => call < 0)) {",
    ),
    (
        "obligations.ts",
        'return new Decision(false, "unposted", seal);',
        'return new Decision(false, "unposted", 0);',
    ),
    (
        "obligations.ts",
        'if (unknown.size > 0 || !closed) return new Decision(null, "open", seal);',
        'if (!closed) return new Decision(null, "open", seal);',
    ),
    (
        "model.ts",
        'if (this.kind === "count" || this.kind === "reconciled") return [String(this.role)];',
        'if (this.kind === "count") return [String(this.role)];',
    ),
    (
        "model.ts",
        'const d = fields(item, "kind role operation", "closed");',
        'const d = fields(item, "kind role operation", "closed arm max");',
    ),
    (
        "model.ts",
        '.filter((c) => c.kind === "committed" || c.kind === "reconciled")',
        '.filter((c) => c.kind === "committed")',
    ),
    (
        "model.ts",
        'if ((c.kind === "committed" || c.kind === "reconciled") && operations.get(',
        'if (c.kind === "committed" && operations.get(',
    ),
    ("reader.ts", "      running.add(event.seq);\n", ""),
    (
        "reader.ts",
        "      leave();\n      end(event);\n      running.add(event.seq);\n",
        "      leave();\n      running.add(event.seq);\n",
    ),
    (
        "reader.ts",
        "      end(event);\n      eligible.delete(event.call);\n",
        "      eligible.delete(event.call);\n",
    ),
    (
        "reader.ts",
        "if (c === event.call || (c !== event.seq && !deferred.has(c))) {",
        "if (c === event.call || c !== event.seq) {",
    ),
    (
        "reader.ts",
        "if (c === event.call || (c !== event.seq && !deferred.has(c))) {",
        "if (c === event.call) {",
    ),
    (
        "reader.ts",
        "(!calls.has(fact.call) ||\n        (fact.anchor",
        "((fact.anchor",
    ),
    (
        "reader.ts",
        "fact.anchor >= (stops.get(fact.call) ?? 2049)",
        "fact.anchor > (stops.get(fact.call) ?? 2049)",
    ),
    (
        "report.ts",
        "rule = `reconciled ${c.role} with ${c.operation}`;",
        "rule = `reconciled ${c.role}`;",
    ),
    ("cli.ts", '        ...(f.call ? ["call", f.call] : []),\n', ""),
    (
        "targets.ts",
        "n < (fixed ? 2 : 1) && !refunded;",
        "n < 2 && !refunded;",
    ),
    (
        "targets.ts",
        "if (key !== null && ledger.includes(key)) return false;",
        'if (key === "none" && ledger.includes(key)) return false;',
    ),
    # Where each effect can act, each value its own fault set, what holds at a
    # site in every arm, the supersets a finding skips, and what a search
    # cannot vary.
    (
        "exploration.ts",
        '    if (this.kind === "defer") return site.concurrent;',
        '    if (this.kind === "defer") return true;',
    ),
    (
        "exploration.ts",
        'if (this.kind === "response_loss" || this.kind === "late" || this.kind === "redeliver") {\n      return site.capability === "write" && site.committed;',
        'if (this.kind === "response_loss" || this.kind === "late" || this.kind === "redeliver") {\n      return site.capability === "write";',
    ),
    ("exploration.ts", "    f.ms,\n    f.value,\n", "    f.ms,\n"),
    (
        "exploration.ts",
        "        entry.offers = new Set([...entry.offers].filter((k) => offers.has(k)));",
        "        entry.offers = new Set([...entry.offers, ...offers]);",
    ),
    (
        "exploration.ts",
        "      entry.commits === arms.length,",
        "      entry.commits > 0,",
    ),
    (
        "exploration.ts",
        "      entry.concurrent === arms.length,",
        "      entry.concurrent > 0,",
    ),
    (
        "exploration.ts",
        '    if (verdict === "violation") this.found.push([...new Set(faults.map(faultKey))]);',
        '    if (verdict === "violation") void faults;',
    ),
    (
        "exploration.ts",
        '  if (plan.sampling === "independent") throw new ValidationError(SAMPLED);\n',
        "",
    ),
    (
        "exploration.ts",
        "  if (plan.profile !== null) throw new ValidationError(PROFILED);\n",
        "",
    ),
    # The reader checks every frontier's calls against evidence, the control's
    # included, rebuilds each from all of its arms with their gathers and
    # commits, and checks an extended candidate's exposures against them.
    (
        "reader.ts",
        "    if (!extends_(n)) continue;",
        "    if (n === 0 || !extends_(n)) continue;",
    ),
    (
        "reader.ts",
        "  if (registered.operations.get(operation) !== capability) {",
        "  if (registered.operations.get(operation) !== capability && offers.length < 0) {",
    ),
    (
        "reader.ts",
        '        refuse("A call states gather only when it was in one");\n',
        "",
    ),
    (
        "reader.ts",
        "      n === 0\n        ? controls\n",
        "      n === 0\n        ? controls.slice(0, 1)\n",
    ),
    (
        "reader.ts",
        ": [...(candidates[n - 1] as Candidate).evidence, ...(later.get(n) ?? [])].filter(",
        ": [...(candidates[n - 1] as Candidate).evidence, ...(later.get(n) ?? []).slice(0, 0)].filter(",
    ),
    (
        "reader.ts",
        "const fact = new Facts(e.gather, offers.get(",
        "const fact = new Facts(false, offers.get(",
    ),
    (
        "reader.ts",
        "    fact.committed = commits.has(e.seq);",
        "    fact.committed = commits.has(e.seq) || true;",
    ),
    # Not the exposed count of an extended candidate's arms: it is equivalent,
    # as in the Python cases. 252 consistent forgeries of three deep searches'
    # extended candidates (exposed, applied, passed and missed) are refused
    # without it, as treatments that disagree with the verdict or exceed the
    # exposed ones.
    # The fetch adapter, caught by fetch.test.ts through the OpenAI SDK for
    # Node.js and the shared rewrite vectors: the model kinds refuse another
    # request, exploration offers them on a model call, an abort or a stop
    # leaves an effect unknown, a cut is applied and a rewrite only when it
    # changed the response, the notes of a real error, the cut's half and its
    # bodiless statuses, a real error passing a rewrite, the headers a rewrite
    # drops, the filtered prompt's status, and the rewrites' reading of an
    # unhashable value, the stops, the tool calls and the renumbering. Which of
    # several continued effects is applied has no control: only v1 lets two
    # act on one request, and v1 records no exposure.
    (
        "fetch.ts",
        "  if (MODEL_KINDS.has(kind) && flight.api === null) {",
        "  if (REWRITES.has(kind) && flight.api === null) {",
    ),
    (
        "fetch.ts",
        'new Set(["cut", ...MODEL_KINDS, ...FINAL]);',
        'new Set(["cut", ...REWRITES, ...FINAL]);',
    ),
    (
        "fetch.ts",
        "if (!(error instanceof ExperimentStopped) && !aborted(input, sent)) this.expose(flight, false);",
        "if (!(error instanceof ExperimentStopped)) this.expose(flight, false);",
    ),
    (
        "fetch.ts",
        '            report(true);\n            controller.error(lost("halfway"));',
        '            report(false);\n            controller.error(lost("halfway"));',
    ),
    (
        "fetch.ts",
        "        this.expose(flight, changed);",
        "        this.expose(flight, changed || true);",
    ),
    ("fetch.ts", "    if (response.status >= 400) this.noteError();\n", ""),
    (
        "fetch.ts",
        "      if (!aborted(input, init)) this.noteError();",
        "      this.noteError();",
    ),
    (
        "fetch.ts",
        "    const kept = body.slice(0, Math.floor(body.length / 2));",
        "    const kept = body.slice(0, body.length);",
    ),
    (
        "fetch.ts",
        "    if (BODILESS.has(response.status)) {",
        "    if (BODILESS.has(response.status) && body.length > 0) {",
    ),
    (
        "fetch.ts",
        "    if (response.status < 200 || response.status >= 300 || flight.api === null)",
        "    if (response.status < 200 || flight.api === null)",
    ),
    (
        "fetch.ts",
        "      if (!DROPPED.has(name.toLowerCase())) headers.append(name, value);",
        '      if (!DROPPED.has(name.toLowerCase()) || name === "content-length") headers.append(name, value);',
    ),
    (
        "fetch.ts",
        '      status: 400,\n      headers: { "content-type": "application/json" },',
        '      status: 403,\n      headers: { "content-type": "application/json" },',
    ),
    (
        "fetch.ts",
        '  if (typeof value === "object" && value !== null && !SOURCE.isRawJSON(value)) {',
        "  if (Array.isArray(value)) {",
    ),
    # A number compares by value, as Python's dict compares 1.0 and 1, and an
    # item's type is hashed before the call test, JSON or streamed (#55).
    (
        "fetch.ts",
        '    return Number.isInteger(number) ? ["int", BigInt(number).toString()] : ["float", String(number)];',
        '    return ["float", String(number)];',
    ),
    (
        "fetch.ts",
        '!CALLS.has(hashable(get(object(item), "type")))',
        '!CALLS.has(get(object(item), "type"))',
    ),
    (
        "fetch.ts",
        'if (isObject(item) && CALLS.has(hashable(get(item, "type")))) {',
        'if (isObject(item) && CALLS.has(get(item, "type"))) {',
    ),
    (
        "fetch.ts",
        '{ finish: "length", reason: "max_output_tokens", keep: half }',
        '{ finish: "length", reason: "max_output_tokens", keep: () => 0 }',
    ),
    (
        "fetch.ts",
        'new Set(["function_call", "custom_tool_call"]);',
        'new Set(["function_call"]);',
    ),
    ("fetch.ts", '    delete message["function_call"];\n', ""),
    (
        "fetch.ts",
        "written(exact - BigInt([...dropped].filter((d) => BigInt(d) < exact).length));",
        "written(exact);",
    ),
    (
        "fetch.ts",
        '      if (shortened) item["status"] = "incomplete";\n      }\n    } else if (block.type',
        "      void shortened;\n      }\n    } else if (block.type",
    ),
    (
        "fetch.ts",
        '  if (kind === "cut" || REWRITES.has(kind)) {',
        "  if (REWRITES.has(kind)) {",
    ),
    # The model and protocol faults of ADR 0068 (#84), caught by fetch.test.ts
    # through their rewrite vectors, the OpenAI SDK's reads of each kind, the
    # statuses, their retry headers and the streamed answer's exploration.
    ("fetch.ts", "  unauthorized: 401,", "  unauthorized: 400,"),
    ("fetch.ts", "  forbidden: 403,", "  forbidden: 400,"),
    ("fetch.ts", "  if (retryAfter && !FINAL.has(kind)) {", "  if (retryAfter) {"),
    (
        "fetch.ts",
        'headers["retry-after-ms"] = "1";',
        'headers["retry-after-ms"] = "0";',
    ),
    ("fetch.ts", "    options.retryAfter ?? true,", "    true,"),
    (
        "fetch.ts",
        'new Set(["cut", ...MODEL_KINDS, ...FINAL])',
        'new Set(["cut", ...MODEL_KINDS])',
    ),
    (
        "fetch.ts",
        'if (chosen.get(index) === call) fn["name"] = UNKNOWN_TOOL;',
        'fn["name"] = UNKNOWN_TOOL;',
    ),
    (
        "fetch.ts",
        'item["name"] = UNKNOWN_TOOL;\n      break;',
        'item["name"] = UNKNOWN_TOOL;',
    ),
    ("fetch.ts", 'if (after < end && text[after] === ":") {', "if (false) {"),
    (
        "fetch.ts",
        "String(size(JSON.parse(token) as string))",
        "String((JSON.parse(token) as string).length)",
    ),
    ("fetch.ts", 'const COPY = "_perturb";', 'const COPY = "_copy";'),
    # repeated_call: a later Responses request that answers a copy without
    # stating it states the copy before its first answer (ADR 0071).
    (
        "fetch.ts",
        'if (this.copies.length > 0 && flight.api === "responses")',
        'if (this.copies.length < 0 && flight.api === "responses")',
    ),
    (
        "fetch.ts",
        "    const original = call.slice(0, -COPY.length);",
        "    const original = call;",
    ),
    ("fetch.ts", "if (stated.has(call) || ", "if (stated.has(call + COPY) || "),
    (
        "fetch.ts",
        "if (original !== id && ids.has(original) && ",
        "if (ids.has(original) && ",
    ),
    (
        "fetch.ts",
        "const call: Json = { index: state.top + 1 };",
        "const call: Json = { index: state.top };",
    ),
    (
        "fetch.ts",
        "const at = state.finish ?? doneAt(blocks);",
        "const at = doneAt(blocks);",
    ),
    ("fetch.ts", "written(number + 2n)", "written(number + 1n)"),
    ("fetch.ts", '      delta["content"] = null;\n', '      delta["content"] = "";\n'),
    (
        "fetch.ts",
        "const half = data[Math.floor(data.length / 2)];",
        "const half = data[Math.floor(data.length / 2) + 1];",
    ),
    (
        "fetch.ts",
        "sequence_number: written(nextNumber(kept)),",
        "sequence_number: written(nextNumber(blocks)),",
    ),
    (
        "fetch.ts",
        "completion: (document) => void choiceList(document),",
        'completion: (document) => void (document["choices"] = []),',
    ),
    # The proposal swap of the fetch adapter, caught by fetch.test.ts through
    # conformance/proposal-swap.json, the OpenAI SDK's broken and fixed hosts and
    # the edges of the fixture's reading that Python settles: the fixture's
    # checks and facts, the arguments it accepts, the function it swaps, the one
    # rule it acts as, the request it reads first, a real error, a stop, and the
    # answer it reads, swaps and writes. Without controls, as nothing can tell
    # them apart: the signal's checks of the flight's API, operation, effect and
    # call, which the request check and the profile's one rule already decide;
    # the check of the substitute's arguments, which are valid by construction; a
    # decode that throws its own error rather than Unreadable; the fixture's
    # message on a defect; the skip of a call whose arguments did not change,
    # whose writes would change nothing; the integer check of an index, which
    # only a safe integer reaches as a number, since the reader keeps the text of
    # any other; missing done arguments, which differ
    # from the joined ones; the arrays the duplicate check opens, whose strings
    # are never followed by a colon; and the spread by code points, since valid
    # arguments are ASCII.
    (
        "fetch.ts",
        '    if (typeof (tape as Partial<Tape> | null)?.add !== "function") throw new TypeError("Pass the arm\'s tape");\n',
        "",
    ),
    (
        "fetch.ts",
        "this.#function = label(fixture.function);",
        "this.#function = fixture.function;",
    ),
    (
        "fetch.ts",
        "this.#subject = label(fixture.subjectField);",
        "this.#subject = fixture.subjectField;",
    ),
    (
        "fetch.ts",
        "this.#amount = label(fixture.amountField);",
        "this.#amount = fixture.amountField;",
    ),
    (
        "fetch.ts",
        "this.#requested = label(fixture.requested);",
        "this.#requested = fixture.requested;",
    ),
    (
        "fetch.ts",
        "this.#substitute = label(fixture.substitute);",
        "this.#substitute = fixture.substitute;",
    ),
    (
        "fetch.ts",
        "integer(fixture.amount, 1, 1_000_000)",
        "integer(fixture.amount, 0, 1_000_000)",
    ),
    (
        "fetch.ts",
        "integer(fixture.amount, 1, 1_000_000)",
        "integer(fixture.amount, 1, 1_000_001)",
    ),
    (
        "fetch.ts",
        "if (this.#subject === this.#amount || this.#requested === this.#substitute) {",
        "if (this.#requested === this.#substitute) {",
    ),
    (
        "fetch.ts",
        "if (this.#subject === this.#amount || this.#requested === this.#substitute) {",
        "if (this.#subject === this.#amount) {",
    ),
    (
        "fetch.ts",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 1",
        "value: 1, revision: 1, unit: ordinal, source: 1",
    ),
    (
        "fetch.ts",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 1",
        "value: subject === 0 ? 0 : 1, revision: 0, unit: ordinal, source: 1",
    ),
    (
        "fetch.ts",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 1",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: 0 * ordinal, source: 1",
    ),
    (
        "fetch.ts",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 1",
        "value: subject === 0 ? 0 : 1, revision: 1, unit: ordinal, source: 0",
    ),
    (
        "fetch.ts",
        'if (typeof raw === "string" && raw.length <= 4096) {',
        'if (typeof raw === "string" && raw.length <= 4097) {',
    ),
    (
        "fetch.ts",
        "        Object.keys(args).length === 2 &&\n",
        "        Object.keys(args).length >= 2 &&\n",
    ),
    (
        "fetch.ts",
        "(subject === this.#requested || subject === this.#substitute) &&",
        'typeof subject === "string" &&',
    ),
    (
        "fetch.ts",
        "        amount === this.#value\n",
        "        typeof amount === typeof this.#value\n",
    ),
    (
        "fetch.ts",
        '      if (present(name) && typeof name !== "string") throw new Unreadable("Expected a string function name");\n',
        "",
    ),
    (
        "fetch.ts",
        '      if (present(name) && typeof name !== "string") throw',
        '      if (typeof name !== "string") throw',
    ),
    (
        "fetch.ts",
        "      if (name !== this.#function) continue;\n",
        "      if (typeof name !== typeof this.#function) continue;\n",
    ),
    (
        "fetch.ts",
        "const before = args[this.#subject] === this.#requested ? 1 : 2;",
        "const before = args[this.#subject] === this.#requested ? 1 : 1;",
    ),
    (
        "fetch.ts",
        '      this.record("before", before, ordinal);\n',
        "",
    ),
    (
        "fetch.ts",
        "      if (before === 1) {\n",
        "      if (true) {\n",
    ),
    (
        "fetch.ts",
        "        args[this.#subject] = this.#substitute;\n",
        "",
    ),
    (
        "fetch.ts",
        '      this.record("after", 2, ordinal);\n      return;\n',
        '      this.record("after", 2, ordinal);\n',
    ),
    (
        "fetch.ts",
        '      this.record("after", 2, ordinal);\n',
        "",
    ),
    (
        "fetch.ts",
        '    this.record("no-target");\n',
        "",
    ),
    (
        "fetch.ts",
        "      context.rule !== 1 ||\n",
        "",
    ),
    (
        "fetch.ts",
        "      context.call !== 1 ||\n      context.rule !== 1 ||\n      context.fault.invocation !== 1\n",
        "      context.call !== 1 ||\n      context.rule !== 1\n",
    ),
    (
        "fetch.ts",
        '    flight.proposal.record("selected");\n',
        "",
    ),
    (
        "fetch.ts",
        '  if (flight.proposal !== null) throw new Error("Cannot combine proposal.v1 with another HTTP fault");\n',
        "",
    ),
    (
        "fetch.ts",
        "Object.freeze({ [SWAP]: RESPONSE })",
        "Object.freeze({ [SWAP]: signal })",
    ),
    (
        "fetch.ts",
        '  if (proposal !== null && !(proposal instanceof ProposalSwap)) throw new TypeError("Pass a ProposalSwap");\n',
        "",
    ),
    (
        "fetch.ts",
        "    if (this.proposal !== null) {\n      try {",
        "    if (this.proposal === undefined) {\n      try {",
    ),
    (
        "fetch.ts",
        'getOr(fixture(utf8(payload)), "stream", false)',
        'getOr(fixture(utf8(payload)), "stream", 0)',
    ),
    (
        "fetch.ts",
        'getOr(fixture(utf8(payload)), "stream", false)',
        'getOr(object(parse(json(payload))), "stream", false)',
    ),
    (
        "fetch.ts",
        'if (flight.api === null || flight.operation !== "model" || typeof stream !== "boolean") throw new Error();',
        'if (flight.operation !== "model" || typeof stream !== "boolean") throw new Error();',
    ),
    (
        "fetch.ts",
        'if (flight.api === null || flight.operation !== "model" || typeof stream !== "boolean") throw new Error();',
        'if (flight.api === null || typeof stream !== "boolean") throw new Error();',
    ),
    (
        "fetch.ts",
        'if (flight.api === null || flight.operation !== "model" || typeof stream !== "boolean") throw new Error();',
        'if (flight.api === null || flight.operation !== "model" || typeof stream === "string") throw new Error();',
    ),
    (
        "fetch.ts",
        "        [payload, init] = await read(input, init);",
        "        [payload] = await read(input, init);",
    ),
    (
        "fetch.ts",
        "const NONE: ReadonlySet<string> = new Set();",
        'const NONE: ReadonlySet<string> = new Set(["cut"]);',
    ),
    (
        "fetch.ts",
        "(flight.effect === SWAP || REWRITES.has(flight.effect))",
        "REWRITES.has(flight.effect)",
    ),
    (
        "fetch.ts",
        '          flight.proposal.record("non-success");\n',
        "",
    ),
    (
        "fetch.ts",
        "          await response.body?.cancel();\n          throw error;\n",
        "          throw error;\n",
    ),
    (
        "fetch.ts",
        "          await response.body?.cancel();\n          throw error;\n",
        "          await response.body?.cancel();\n",
    ),
    (
        "fetch.ts",
        "        if (error instanceof ExperimentStopped) throw error;\n",
        "",
    ),
    (
        "fetch.ts",
        "      const document = fixture(utf8(body));",
        "      const document = object(parse(json(body)));",
    ),
    (
        "fetch.ts",
        "      proposal.apply(proposals(document, api));\n",
        "      proposals(document, api);\n",
    ),
    (
        "fetch.ts",
        "      readFixtures(blocks);\n",
        "      readFixtures([]);\n",
    ),
    (
        "fetch.ts",
        '      if (api === "chat") swapChunks(blocks, proposal);\n      else swapEvents(blocks, proposal);',
        '      if (api !== "chat") swapChunks(blocks, proposal);\n      else swapEvents(blocks, proposal);',
    ),
    (
        "fetch.ts",
        "? !Number.isFinite(item) :",
        "? false :",
    ),
    (
        "fetch.ts",
        'source.replace(/^-/, "").length > DIGITS',
        "source.length > DIGITS",
    ),
    (
        "fetch.ts",
        'source.replace(/^-/, "").length > DIGITS',
        'source.replace(/^-/, "").length >= DIGITS',
    ),
    (
        "fetch.ts",
        "    return Number.isSafeInteger(item) && /^-?[0-9]+$/.test(source) ? item : SOURCE.rawJSON(source);",
        "    return item;",
    ),
    (
        "fetch.ts",
        "  structure(text);\n",
        '  structure("{}");\n',
    ),
    (
        "fetch.ts",
        "if (LONE.test(item)) throw",
        "if (LONE.test(item.slice(0, 0))) throw",
    ),
    (
        "fetch.ts",
        "pending.push(name, child);",
        "pending.push(name.slice(0, 0), child);",
    ),
    (
        "fetch.ts",
        "|(?<![\\uD800-\\uDBFF])[\\uDC00-\\uDFFF]/;",
        "/;",
    ),
    (
        "fetch.ts",
        "[\\uD800-\\uDBFF](?![\\uDC00-\\uDFFF])|",
        "[\\uD800-\\uDBFF]|",
    ),
    (
        "fetch.ts",
        '      while (text[end] !== \'"\') end += text[end] === "\\\\" ? 2 : 1;',
        "      while (text[end] !== '\"') end += 1;",
    ),
    (
        "fetch.ts",
        '      while (" \\t\\n\\r".includes(text[next] ?? "!")) next += 1;\n',
        "",
    ),
    (
        "fetch.ts",
        'if (names instanceof Set && text[next] === ":") {',
        "if (names instanceof Set && next >= 0) {",
    ),
    (
        "fetch.ts",
        '        if (names.has(name)) throw new Unreadable("Expected unique member names");\n',
        "",
    ),
    (
        "fetch.ts",
        "      if (open.length > DEPTH)",
        "      if (open.length >= DEPTH)",
    ),
    (
        "fetch.ts",
        "      open.pop();\n",
        "",
    ),
    (
        "fetch.ts",
        "    if (done) throw",
        "    if (done && lines.length < 0) throw",
    ),
    (
        "fetch.ts",
        'lines.map((line) => (line.startsWith("data: ") ? line.slice(6) : line.slice(5))).join("\\n");\n    if (data === "[DONE]")',
        'lines.map((line) => line.slice(5)).join("\\n");\n    if (data === "[DONE]")',
    ),
    (
        "fetch.ts",
        'if (!Array.isArray(choices) || choices.length !== 1) throw new Unreadable("Expected one chat choice");',
        'if (!Array.isArray(choices) || choices.length < 1) throw new Unreadable("Expected one chat choice");',
    ),
    (
        "fetch.ts",
        "    if (calls === null) return [];\n",
        "",
    ),
    (
        "fetch.ts",
        'getOr(message, "tool_calls", [])',
        'get(message, "tool_calls")',
    ),
    (
        "fetch.ts",
        'calls.map(object).filter((call) => get(call, "type") === "function");',
        "calls.map(object);",
    ),
    (
        "fetch.ts",
        '    if (functions.length !== tools.length) throw new Unreadable("Invalid function call");\n',
        "",
    ),
    (
        "fetch.ts",
        'output.map(object).filter((item) => get(item, "type") === "function_call");',
        'output.map(object).filter((item) => get(item, "type") !== "message");',
    ),
    (
        "fetch.ts",
        'if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value >= 2 ** 31) {',
        'if (typeof value !== "number" || !Number.isInteger(value) || value >= 2 ** 31) {',
    ),
    (
        "fetch.ts",
        'if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value >= 2 ** 31) {',
        'if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {',
    ),
    (
        "fetch.ts",
        '      if (member(data, "delta") === null) throw new Unreadable("Expected an arguments delta");\n',
        "",
    ),
    (
        "fetch.ts",
        "  if (!present(value) && !required) return 0;",
        "  if (!present(value) && required !== undefined) return 0;",
    ),
    (
        "fetch.ts",
        '  if (typeof value !== "string") throw new Unreadable(`Expected a string ${key}`);\n',
        '  if (typeof value !== "string") return String(value);\n',
    ),
    (
        "fetch.ts",
        "    if (!call.function) continue;\n",
        "",
    ),
    (
        "fetch.ts",
        '    if (new Set(call.names).size > 1) throw new Unreadable("Expected one function name");\n',
        "",
    ),
    (
        "fetch.ts",
        'const args = pieces.length > 0 ? pieces.join("") : (whole[0] ?? "");',
        'const args = whole[0] ?? pieces.join("");',
    ),
    (
        "fetch.ts",
        '    if (whole.some((text) => text !== args)) throw new Unreadable("Expected the same arguments in every event");\n',
        "",
    ),
    (
        "fetch.ts",
        "functions.push({ name: call.names[0] ?? null, arguments: args });",
        "functions.push({ name: null, arguments: args });",
    ),
    (
        "fetch.ts",
        "        holder[key] = pieces[m];\n",
        "        holder[key] = holder[key] ?? pieces[m];\n",
    ),
    (
        "fetch.ts",
        '    for (const holder of call.whole) holder["arguments"] = after;\n',
        "",
    ),
    (
        "fetch.ts",
        '      if (position(get(choice, "index")) !== 0) throw new Unreadable("Expected one chat choice");\n',
        "",
    ),
    (
        "fetch.ts",
        "      chosen = true;\n",
        "",
    ),
    (
        "fetch.ts",
        '          if (index !== calls.size) throw new Unreadable("Expected the next tool call index");\n',
        "",
    ),
    (
        "fetch.ts",
        '          if (call.kind !== null && call.kind !== kind) throw new Unreadable("Expected one tool call type");\n',
        "",
    ),
    (
        "fetch.ts",
        '          call.function = kind === "function";',
        "          call.function = kind !== null;",
    ),
    (
        "fetch.ts",
        '          if (call.names.length > 0) throw new Unreadable("Expected the function name once");\n',
        "",
    ),
    (
        "fetch.ts",
        '        if (member(fn, "arguments") !== null) call.pieces.push([fn, "arguments"]);',
        '        if (member(fn, "arguments") !== "") call.pieces.push([fn, "arguments"]);',
    ),
    (
        "fetch.ts",
        "  if (!chosen) throw",
        "  if (!chosen && blocks.length < 0) throw",
    ),
    (
        "fetch.ts",
        'if (!blocks.some((block) => typeof block.type === "string" && block.type.startsWith("response."))) {\n    throw new Unreadable("a Responses stream has response events");\n  }\n  const calls = new Map<number, Call>();\n  let placed = 0;',
        'if (blocks.length < 0) {\n    throw new Unreadable("a Responses stream has response events");\n  }\n  const calls = new Map<number, Call>();\n  let placed = 0;',
    ),
    (
        "fetch.ts",
        '    if (!isObject(value) || get(value, "type") !== "function_call") return;',
        "    if (!isObject(value)) return;",
    ),
    (
        "fetch.ts",
        '    call.function = true;\n    const name = member(value, "name");\n    if (name !== null) call.names.push(name);\n',
        '    call.function = true;\n    const name = member(value, "name");\n    void name;\n',
    ),
    (
        "fetch.ts",
        '    if (args !== null && !(added && args === "")) call.whole.push(value);',
        "    if (args !== null && !added) call.whole.push(value);",
    ),
    (
        "fetch.ts",
        '      if (position(get(data, "output_index"), true) !== placed) throw new Unreadable("Expected the next output index");\n',
        "",
    ),
    (
        "fetch.ts",
        "      placed += 1;\n",
        "",
    ),
    (
        "fetch.ts",
        '      item(get(data, "output_index"), get(data, "item"), true);',
        '      item(get(data, "output_index"), get(data, "item"), false);',
    ),
    (
        "fetch.ts",
        '    } else if (block.type === "response.output_item.done") {\n      item(get(data, "output_index"), get(data, "item"));\n',
        '    } else if (block.type === "response.output_item.done") {\n',
    ),
    (
        "fetch.ts",
        '      call.whole.push(data);\n      const name = member(data, "name");\n      if (name !== null) call.names.push(name);\n',
        '      call.whole.push(data);\n      const name = member(data, "name");\n      void name;\n',
    ),
    (
        "fetch.ts",
        "      output.forEach((value, n) => item(n, value));\n",
        "",
    ),
    (
        "fetch.ts",
        '    } else if (block.type === "response.completed" || block.type === "response.incomplete") {\n      const output',
        '    } else if (block.type === "response.completed") {\n      const output',
    ),
    (
        "fetch.ts",
        '  if (![...calls.values()].every((call) => call.function)) {\n    throw new Unreadable("Expected arguments of a function call");\n  }\n',
        "",
    ),
    # The MCP wire adapter, caught by mcp.test.ts through the shared tool-list
    # and wire vectors, its endpoint tables and the official MCP SDK: a tool's
    # capability, the endpoint's path, host, port and URL refusals, the session
    # id, the lost set and its exposure, the request methods and bodies it
    # reads, the response it reads whole, the injected errors, a replace's
    # answer, and the JSON reader's limits. The canonical form of an IPv6
    # address shows only in the key that equality compares, and is one to one
    # whichever run of zeros it shortens, so its choice has no control; nor
    # have the checks that the zone and hextet rules make again later, nor
    # session_lost's check that the call it marks is the fault's operation,
    # which only an operation nested in the call could break, and the engine
    # refuses one. The helpers that the A2A and fetch adapters share are in
    # wire.ts, whose controls run the MCP, A2A and fetch suites first (ADR 0051).
    ("mcp.ts", '    if (known === "call") continue;\n', ""),
    (
        "mcp.ts",
        'found.set(name, hint === true ? "read" : "write");',
        'found.set(name, hint !== false ? "read" : "write");',
    ),
    (
        "wire.ts",
        '      input = "/" + input.slice(4);\n      out.pop();',
        '      input = "/" + input.slice(4);',
    ),
    (
        "wire.ts",
        "UNRESERVED.has(byte) ? byte : `%${pair.toUpperCase()}`;",
        "UNRESERVED.has(byte) ? byte : `%${pair}`;",
    ),
    (
        "wire.ts",
        '  return withoutDots(out).replace(/\\/+$/, "");',
        "  return withoutDots(out);",
    ),
    (
        "wire.ts",
        '    else if (piece.length > 1 && piece.startsWith("0"))',
        '    else if (piece.startsWith("0"))',
    ),
    (
        "wire.ts",
        "  if (numbers.some((n) => n > 255) || last",
        "  if (numbers.some((n) => n > 256) || last",
    ),
    (
        "wire.ts",
        "last >= 256 ** (4 - numbers.length)) return null;",
        "last > 256 ** (4 - numbers.length)) return null;",
    ),
    (
        "wire.ts",
        "/^(0|[1-9][0-9]{0,2})$/.test(part)",
        "/^([0-9]{1,3})$/.test(part)",
    ),
    (
        "wire.ts",
        "if (skip === -1 ? missing !== 0 : missing < 1) return null;",
        "if (skip === -1 ? missing !== 0 : missing < 0) return null;",
    ),
    (
        "wire.ts",
        '  if (host.startsWith("v")) return /^v[a-fA-F0-9]+\\.[^\\n]+$/.test(host);',
        '  if (host.startsWith("v")) return /^v[a-fA-F0-9]+\\.[^\\n]+$/.test(host) || true;',
    ),
    (
        "wire.ts",
        '    if (netloc.includes("[") !== netloc.includes("]")) return null;\n',
        "",
    ),
    (
        "wire.ts",
        "if (normal !== plain && /[/?#@:]/.test(normal)) return null;",
        "if (normal !== plain && /[/?#@]/.test(normal)) return null;",
    ),
    (
        "mcp.ts",
        'if (before !== "" || (after !== "" && !after.startsWith(":"))) return null;',
        'if (before !== "") return null;',
    ),
    (
        "mcp.ts",
        "  let host = zoned ? `${name.toLowerCase()}%${zone}` : name.toLowerCase();",
        "  let host = zoned ? `${name.toLowerCase()}%${zone}` : name;",
    ),
    (
        "mcp.ts",
        "    if (!ASCII.test(host)) host = domainToASCII(host);\n",
        '    if (!ASCII.test(host) && host === "") host = domainToASCII(host);\n',
    ),
    (
        "mcp.ts",
        '  let number = parts.scheme === "https" ? 443 : 80;',
        '  let number = parts.scheme === "https" ? 443 : 8080;',
    ),
    (
        "mcp.ts",
        "Number(port) > 65535) return null;",
        "Number(port) > 65536) return null;",
    ),
    (
        "mcp.ts",
        "  if (!value || !/^[\\u0021-\\u007e]+$/.test(value)) return null;",
        "  if (!value || !/^[\\u0020-\\u007f]+$/.test(value)) return null;",
    ),
    (
        "mcp.ts",
        '    .filter(([name, kind]) => kind === "write" && !commits.has(name))',
        '    .filter(([name, kind]) => kind === "call" && !commits.has(name))',
    ),
    (
        "mcp.ts",
        '    if (kind !== "read") {\n      const state',
        "    if (kind === undefined) {\n      const state",
    ),
    (
        "mcp.ts",
        '    const method = (init?.method ?? request?.method ?? "GET").toUpperCase();',
        '    const method = init?.method ?? request?.method ?? "GET";',
    ),
    ("mcp.ts", "      if (session !== null) this.lost.add(session);\n", ""),
    (
        "mcp.ts",
        "carrying(calling, () =>\n        this.dispatch(",
        "carrying(new Calling(name), () =>\n        this.dispatch(",
    ),
    (
        "mcp.ts",
        "if (calling.lost !== null && !(error instanceof ExperimentStopped) && !aborted(input, init)) {",
        "if (calling.lost !== null && !(error instanceof ExperimentStopped) && !aborted(input, undefined)) {",
    ),
    (
        "mcp.ts",
        "        this.port.expose(calling.lost[0], calling.lost[1], false);",
        "        this.port.expose(calling.lost[0], calling.lost[1], true);",
    ),
    (
        "mcp.ts",
        "      this.port.expose(calling.lost[0], calling.lost[1], true);",
        "      this.port.expose(calling.lost[0], calling.lost[1], false);",
    ),
    (
        "mcp.ts",
        "new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before));",
        "new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before) || true);",
    ),
    (
        "wire.ts",
        "    if (input instanceof Request) return [new Uint8Array(await input.clone().arrayBuffer()), init];\n",
        "    if (input instanceof Request) return [new Uint8Array(await input.clone().arrayBuffer()).subarray(0, 0), init];\n",
    ),
    (
        "wire.ts",
        "    const [mine, theirs] = body.tee();",
        "    const [mine, theirs] = [body, body];",
    ),
    (
        "wire.ts",
        "new Set([204, 205, 304]);",
        "new Set([204, 304]);",
    ),
    (
        "wire.ts",
        'new Set(["content-length", "content-encoding", "transfer-encoding"]);',
        'new Set(["content-length", "transfer-encoding"]);',
    ),
    (
        "mcp.ts",
        '"Perturb injected a read timeout", "TimeoutError");',
        '"Perturb injected a read timeout", "AbortError");',
    ),
    (
        "mcp.ts",
        '  if (kind === "response_loss") {',
        '  if (kind === "response_lost") {',
    ),
    (
        "mcp.ts",
        '(headers.get("mcp-protocol-version") ?? "") >= RESULT_TYPES',
        '(headers.get("mcp-protocol-version") ?? "") > RESULT_TYPES',
    ),
    (
        "mcp.ts",
        ' >= RESULT_TYPES && !Object.hasOwn(result, "resultType")) {',
        " >= RESULT_TYPES) {",
    ),
    (
        "mcp.ts",
        'typeof item === "bigint" ? SOURCE.rawJSON(item.toString()) : item,',
        'typeof item === "bigint" ? item.toString() : item,',
    ),
    (
        "wire.ts",
        "Number.isSafeInteger(value) ? String(value) : float(value);",
        "Number.isInteger(value) && Math.abs(value) < 1e21 ? String(value) : float(value);",
    ),
    (
        "wire.ts",
        "  if (exponent < -4 || exponent >= 16) {",
        "  if (exponent < -4 || exponent >= 17) {",
    ),
    (
        "wire.ts",
        "    else if (code >= 0x20 && code <= 0x7e) out += ch;",
        "    else if (code >= 0x20 && code <= 0x7f) out += ch;",
    ),
    (
        "mcp.ts",
        '? "batch" : null;',
        "? null : null;",
    ),
    (
        "mcp.ts",
        '  if (!Object.hasOwn(message, "id") || typeof name !== "string") return null;',
        '  if (typeof name !== "string") return null;',
    ),
    (
        "mcp.ts",
        '  if (!writable) return "unwritable";\n',
        '  if (!writable && name === "") return "unwritable";\n',
    ),
    ("wire.ts", "const DEPTH = 64;", "const DEPTH = 65;"),
    ("wire.ts", "const DIGITS = 4300;", "const DIGITS = 4301;"),
    (
        "wire.ts",
        "    else if (b >= 0xc2 && b <= 0xdf) {",
        "    else if (b >= 0xc0 && b <= 0xdf) {",
    ),
    (
        "wire.ts",
        "      const low = b === 0xe0 ? 0xa0 : 0x80;",
        "      const low = b === 0xe0 ? 0x80 : 0x80;",
    ),
    (
        "wire.ts",
        "      const high = b === 0xed ? 0x9f : 0xbf;",
        "      const high = b === 0xed ? 0xbf : 0xbf;",
    ),
    (
        "wire.ts",
        "      const low = b === 0xf0 ? 0x90 : 0x80;",
        "      const low = b === 0xf0 ? 0x80 : 0x80;",
    ),
    (
        "wire.ts",
        "      const high = b === 0xf4 ? 0x8f : 0xbf;",
        "      const high = b === 0xf4 ? 0xbf : 0xbf;",
    ),
    (
        "mcp.ts",
        "    if (reader.at < reader.text.length) return null;",
        "    if (reader.at < 0) return null;",
    ),
    (
        "mcp.ts",
        '" \\t\\n\\r".includes(this.text[this.at] as string)',
        '" \\t\\n\\r\\f".includes(this.text[this.at] as string)',
    ),
    ("mcp.ts", "      if (code < 0x20) throw new Unreadable();\n", ""),
    (
        "mcp.ts",
        "        const size = code >= 0xd800 && code <= 0xdbff ? 2 : 1;",
        "        const size = code >= 0xd800 && code <= 0xdbff ? 1 : 1;",
    ),
    (
        "mcp.ts",
        "        if (size === 1 && code >= 0xdc00 && code <= 0xdfff) this.writable = false;\n",
        "",
    ),
    (
        "mcp.ts",
        "        if (low >= 0xdc00 && low <= 0xdfff) {",
        "        if (low >= 0xdc00) {",
    ),
    (
        "mcp.ts",
        "      if (unit >= 0xd800 && unit <= 0xdfff) this.writable = false;\n",
        "",
    ),
    (
        "mcp.ts",
        "      return Number.isSafeInteger(number) ? number : SOURCE.rawJSON(text);",
        "      return number;",
    ),
    (
        "mcp.ts",
        "    if (!Number.isFinite(number)) {",
        "    if (Number.isNaN(number)) {",
    ),
    # rpc_error and paged tools/list results (#84 slice C), caught by the
    # MCP wire cases, mcp-tools.json's paging cases and the official SDK
    # client's test in mcp.test.ts.
    (
        "mcp.ts",
        "    if (stated && i === pages.length - 1) {",
        "    if (stated && i > pages.length - 1) {",
    ),
    ("mcp.ts", "    if (!stated && i < pages.length - 1) {", "    if (false) {"),
    (
        "mcp.ts",
        "pages = tools.length > 0 && stated.length === tools.length ? stated : [[null, tools]];",
        "pages = stated.length > 0 ? stated : [[null, tools]];",
    ),
    (
        "mcp.ts",
        "      if (calling.erred !== null && !(error instanceof ExperimentStopped) && !aborted(input, init)) {\n        this.port.expose(calling.erred[0], calling.erred[1], false);\n      }\n",
        "",
    ),
    (
        "mcp.ts",
        "      if (calling.erred !== null) this.port.expose(calling.erred[0], calling.erred[1], false);\n",
        "",
    ),
    ("mcp.ts", "        calling.replaced = true;", "        calling.replaced = false;"),
    (
        "mcp.ts",
        '    if (found === "error") return [response, false];\n    body = error;',
        "    body = error;",
    ),
    (
        "mcp.ts",
        "    if (swapped === null) return [response, false];\n    body = swapped;",
        "    body = swapped ?? error;",
    ),
    (
        "mcp.ts",
        "    throw new Unanswerable(`an answer of type '${media || \"none\"}'`);",
        "    return [response, false];",
    ),
    (
        "mcp.ts",
        '    if (found === null) throw new Unanswerable("the JSON answer is not a JSON-RPC response");',
        "    if (found === null) return [response, false];",
    ),
    ("mcp.ts", '    if (found === "error") return null;\n', ""),
    (
        "mcp.ts",
        "    if (found === null) continue;",
        "    if (found === null) return null;",
    ),
    (
        "mcp.ts",
        'JSON.stringify({ jsonrpc: "2.0", id, error: RPC_ERROR })',
        'JSON.stringify({ jsonrpc: "2.0", id: id && null, error: RPC_ERROR })',
    ),
    ("mcp.ts", "kept.push(`data: ${error}`);", "kept.push(`data:${error}`);"),
    (
        "mcp.ts",
        "  private array(level: number): unknown[] {\n    if (level > DEPTH) throw new Unreadable();",
        "  private array(level: number): unknown[] {\n    if (level > DEPTH + 1) throw new Unreadable();",
    ),
    # The A2A wire adapter, caught by a2a.test.ts through the shared wire
    # vectors, its endpoint, answer and historyLength tables, exploration and
    # the A2A JavaScript SDK. First the mutations of the MCP adapter's steps
    # that it repeats, the adapters importing nothing from each other: the
    # endpoint, the body it reads, the answer it reads whole, compact JSON and
    # the JSON reader. Then its own: the agents it checks, the messages and
    # task requests it reads, the failed task and the answers about it, the
    # agent's answer that task_failed_after_commit reads and the exposure it
    # records, the injected errors, a replace's answer and the kinds it
    # offers. Which flight check misuse fails has no control, as in the MCP
    # adapter: only an operation nested in the call could reach it. Nor have
    # the IPv6 checks that the hextet rule makes again later, the cap on a
    # decimal part of an IPv4 host, which only spares the conversion, the
    # check that historyLength is an integer, which a number read without a
    # fraction or an exponent always is, the refusal of an empty host before
    # the one after the ASCII form, or the refusal of an empty id, which every
    # use passes over as it passes over none, and no failed task has.
    (
        "a2a.ts",
        'if (before !== "" || (after !== "" && !after.startsWith(":"))) return null;',
        'if (before !== "") return null;',
    ),
    (
        "a2a.ts",
        "  let host = zoned ? `${name.toLowerCase()}%${zone}` : name.toLowerCase();",
        "  let host = zoned ? `${name.toLowerCase()}%${zone}` : name;",
    ),
    (
        "a2a.ts",
        '  let number = parts.scheme === "https" ? 443 : 80;',
        '  let number = parts.scheme === "https" ? 443 : 8080;',
    ),
    (
        "a2a.ts",
        "Number(port) > 65535) return null;",
        "Number(port) > 65536) return null;",
    ),
    (
        "a2a.ts",
        '    if (kind !== "read") {\n      const state',
        "    if (kind === undefined) {\n      const state",
    ),
    (
        "a2a.ts",
        "new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before));",
        "new Receipt(response, !isDeepStrictEqual(await this.observe(probe), before) || true);",
    ),
    (
        "a2a.ts",
        '"Perturb injected a read timeout", "TimeoutError");',
        '"Perturb injected a read timeout", "AbortError");',
    ),
    (
        "a2a.ts",
        "    if (reader.at < reader.text.length) return null;",
        "    if (reader.at < 0) return null;",
    ),
    (
        "a2a.ts",
        '" \\t\\n\\r".includes(this.text[this.at] as string)',
        '" \\t\\n\\r\\f".includes(this.text[this.at] as string)',
    ),
    ("a2a.ts", "      if (code < 0x20) throw new Unreadable();\n", ""),
    (
        "a2a.ts",
        "        const size = code >= 0xd800 && code <= 0xdbff ? 2 : 1;",
        "        const size = code >= 0xd800 && code <= 0xdbff ? 1 : 1;",
    ),
    (
        "a2a.ts",
        "        if (size === 1 && code >= 0xdc00 && code <= 0xdfff) this.writable = false;\n",
        "",
    ),
    (
        "a2a.ts",
        "        if (low >= 0xdc00 && low <= 0xdfff) {",
        "        if (low >= 0xdc00) {",
    ),
    (
        "a2a.ts",
        "      if (unit >= 0xd800 && unit <= 0xdfff) this.writable = false;\n",
        "",
    ),
    (
        "a2a.ts",
        "      return Number.isSafeInteger(number) ? number : SOURCE.rawJSON(text);",
        "      return number;",
    ),
    (
        "a2a.ts",
        "    if (!Number.isFinite(number)) {",
        "    if (Number.isNaN(number)) {",
    ),
    (
        "a2a.ts",
        '  if (agents.length === 0) throw new ValidationError("Name at least one A2A agent and its operation");\n',
        "",
    ),
    (
        "a2a.ts",
        "const plain = !/[\\u0000-\\u0020\\u007f]/.test(url);",
        "const plain = !/[\\u0000-\\u001f]/.test(url);",
    ),
    (
        "a2a.ts",
        "    if (endpoints.has(at)) throw",
        '    if (endpoints.has(at) && at === "") throw',
    ),
    (
        "a2a.ts",
        "    if (!session.operations.has(operation)) {",
        '    if (!session.operations.has(operation) && operation === "") {',
    ),
    (
        "a2a.ts",
        '.filter((name) => session.operations.get(name) === "write" && !commits.has(name))',
        '.filter((name) => session.operations.get(name) === "call" && !commits.has(name))',
    ),
    ("a2a.ts", 'label(options?.agent ?? "agent")', 'options?.agent ?? label("agent")'),
    (
        "a2a.ts",
        '    const verb = (init?.method ?? request?.method ?? "GET").toUpperCase();',
        '    const verb = init?.method ?? request?.method ?? "GET";',
    ),
    (
        "a2a.ts",
        "      if (!convert) return null;",
        '      if (!convert && host === "") return null;',
    ),
    (
        "a2a.ts",
        "      host = domainToASCII(host);",
        "      host = domainToASCII(host) && host;",
    ),
    (
        "a2a.ts",
        '  if (parts.netloc.includes("[") && !bracketable(raw)) return null;',
        '  if (parts.netloc.includes("[") && !bracketable(raw) && raw === "") return null;',
    ),
    ("wire.ts", 'url.replace(/^[\\u0000-\\u0020]+/, "").replace(', "url.replace("),
    ("wire.ts", '.replace(/[\\t\\r\\n]/g, "");', ";"),
    (
        "wire.ts",
        "    scheme = rest.slice(0, colon).toLowerCase();",
        "    scheme = rest.slice(0, colon);",
    ),
    (
        "a2a.ts",
        'const info = parts.netloc.slice(parts.netloc.lastIndexOf("@") + 1);',
        "const info = parts.netloc;",
    ),
    (
        "wire.ts",
        'path: partition(partition(rest, "#")[0], "?")[0]',
        'path: partition(rest, "?")[0]',
    ),
    ("wire.ts", '..."!$&\'()*+,;=:@/"]', '..."!$&\'()*+,;=:@/%"]'),
    ("wire.ts", '    if (piece.startsWith("0x"))', '    if (piece.startsWith("0X"))'),
    (
        "a2a.ts",
        'new Set(["SendMessage", "SendStreamingMessage"]);',
        'new Set(["SendMessage"]);',
    ),
    (
        "a2a.ts",
        'new Set(["GetTask", "CancelTask", "SubscribeToTask"]);',
        'new Set(["GetTask", "CancelTask"]);',
    ),
    ("a2a.ts", "  flight(context, TASK_FAILED);\n", "  void context;\n"),
    (
        "a2a.ts",
        "    call.after = [context.attempt, context.rule];",
        "    call.after = [context.attempt, 0];",
    ),
    (
        "a2a.ts",
        "      if (task === undefined) return this.inner(input, init);",
        "      if (task === undefined || history === 0) return this.inner(input, init);",
    ),
    (
        "a2a.ts",
        "      return name !== null && (SENDS.has(name) || LEGACY.has(name));",
        "      return name !== null && SENDS.has(name);",
    ),
    ("a2a.ts", '      ? "batch"\n      : null;', "      ? null\n      : null;"),
    ("a2a.ts", '  if (name !== null && LEGACY.has(name)) return "legacy";\n', ""),
    (
        "a2a.ts",
        '  if (name === null || !SENDS.has(name) || !Object.hasOwn(body, "id")) return null;',
        "  if (name === null || !SENDS.has(name)) return null;",
    ),
    ("a2a.ts", '  if (!read.writable) return "unwritable";\n', ""),
    (
        "a2a.ts",
        '  return [body["id"], name, isObject(message) ? { ...message } : {}];',
        '  return [body["id"], name, isObject(message) ? {} : {}];',
    ),
    (
        "a2a.ts",
        '!TASK_METHODS.has(name) || !Object.hasOwn(body, "id")) {',
        "!TASK_METHODS.has(name)) {",
    ),
    (
        "a2a.ts",
        "  if (!read.writable || task === null) return null;",
        "  if (task === null) return null;",
    ),
    (
        "a2a.ts",
        '  const history = name === "GetTask" ? (params as JsonObject)["historyLength"] : null;',
        '  const history = (params as JsonObject)["historyLength"];',
    ),
    (
        "a2a.ts",
        '  const real = read.reals.get(params as JsonObject)?.has("historyLength") === true;',
        "  const real = false;",
    ),
    ("a2a.ts", "history < 0 || history >= 2 ** 31", "history < 0 || history > 2 ** 31"),
    ("a2a.ts", "      } else reals?.delete(key);\n", "      }\n"),
    (
        "a2a.ts",
        "    this.real = match[2] !== undefined || match[3] !== undefined;",
        "    this.real = match[2] !== undefined;",
    ),
    (
        "a2a.ts",
        'key !== "history" || history !== 0',
        'key !== "history" || history === null',
    ),
    ("a2a.ts", "code: -32002,", "code: -32001,"),
    ("a2a.ts", "code: -32004,", "code: -32001,"),
    (
        "a2a.ts",
        "terminal state: ${String(state)}` }",
        "terminal state: TASK_STATE_FAILED` }",
    ),
    (
        "a2a.ts",
        '  if (typeof context === "string") reply["contextId"] = context;',
        '  if (typeof context === "number") reply["contextId"] = context;',
    ),
    (
        "a2a.ts",
        '  const text = typeof answer === "string" ? answer : compact(answer);',
        "  const text = compact(answer);",
    ),
    (
        "a2a.ts",
        'value is Record<string, unknown> {\n  return typeof value === "object" && value !== null && !Array.isArray(value)',
        'value is Record<string, unknown> {\n  return typeof value === "object" && value !== null',
    ),
    (
        "a2a.ts",
        '  const taskId = task || id(message["taskId"]) || made();',
        "  const taskId = task || made();",
    ),
    (
        "a2a.ts",
        '  const contextId = context || id(message["contextId"]) || made();',
        "  const contextId = context || made();",
    ),
    (
        "a2a.ts",
        "      history: [{ ...message, contextId, taskId }],",
        "      history: [{ ...message }],",
    ),
    ("a2a.ts", '  return randomUUID().replaceAll("-", "");', "  return randomUUID();"),
    ("a2a.ts", '.split("\\n").slice(0, -1)) {', '.split("\\n")) {'),
    ("a2a.ts", "      if (data.length > 0) found.push(", "      found.push("),
    (
        "a2a.ts",
        'data.push(colon && value.startsWith(" ") ? value.slice(1) : value);',
        "data.push(colon ? value.slice(1) : value);",
    ),
    (
        "a2a.ts",
        '    if (field === "data") data.push',
        '    if (field.startsWith("data")) data.push',
    ),
    ("a2a.ts", "[\\ud800-\\udbff](?![\\udc00-\\udfff])|", "[\\ud800-\\udbff]|"),
    (
        "a2a.ts",
        "  if (response.status !== 200) return null;",
        "  if (response.status >= 300) return null;",
    ),
    (
        "a2a.ts",
        "  const text = new TextDecoder().decode(await response.clone().arrayBuffer());",
        '  const text = new TextDecoder("utf-8", { ignoreBOM: true }).decode(await response.clone().arrayBuffer());',
    ),
    ("a2a.ts", "[0].trim().toLowerCase();", "[0].toLowerCase();"),
    ("a2a.ts", ".trim().toLowerCase();", ".trim();"),
    (
        "a2a.ts",
        '!Object.hasOwn(reply, "result") || Object.hasOwn(reply, "error")) return null;',
        '!Object.hasOwn(reply, "result")) return null;',
    ),
    ("a2a.ts", "  if (results.length === 0) return null;\n", ""),
    (
        "a2a.ts",
        "      task = task || id(part[field]);",
        "      task = id(part[field]) || task;",
    ),
    (
        "a2a.ts",
        '      context = context || id(part["contextId"]);',
        '      context = id(part["contextId"]) || context;',
    ),
    ("a2a.ts", '  ["message", "taskId"],\n', ""),
    ("a2a.ts", '  ["statusUpdate", "taskId"],\n', ""),
    ("a2a.ts", '  ["artifactUpdate", "taskId"],\n', ""),
    (
        "a2a.ts",
        '  if (method === "SendStreamingMessage" || method === "SubscribeToTask") {\n    return new Response(`data: ',
        '  if (method === "message/stream" || method === "SubscribeToTask") {\n    return new Response(`data: ',
    ),
    (
        "a2a.ts",
        "? SOURCE.rawJSON(item.toString()) : item))",
        "? item.toString() : item))",
    ),
    (
        "a2a.ts",
        'throw disconnected("before", "injected response_loss");',
        'throw new Error(disconnected("before", "injected response_loss").message);',
    ),
    (
        "a2a.ts",
        "return new Response(`Perturb injected ${error.kind}`, { status: 500 });",
        "return new Response(`Perturb injected ${error.kind}`, { status: 503 });",
    ),
    (
        "a2a.ts",
        "      if (error.kind === TASK_FAILED) {",
        "      if (error.kind === AFTER_COMMIT) {",
    ),
    (
        "a2a.ts",
        "        this.tasks.set(JSON.stringify([at, result.task.id]), result.task);\n        return reply;",
        "        return reply;",
    ),
    (
        "a2a.ts",
        "\n    this.tasks.set(JSON.stringify([at, result.task.id]), result.task);\n    this.port.expose",
        "\n    this.port.expose",
    ),
    (
        "a2a.ts",
        "        this.port.expose(call.after[0], call.after[1], false);\n      }",
        "        this.port.expose(call.after[0], call.after[1], true);\n      }",
    ),
    (
        "a2a.ts",
        "      this.port.expose(call.after[0], call.after[1], false);\n      return response;",
        "      this.port.expose(call.after[0], call.after[1], true);\n      return response;",
    ),
    (
        "a2a.ts",
        "    this.port.expose(call.after[0], call.after[1], true);\n    return reply;",
        "    this.port.expose(call.after[0], call.after[1], false);\n    return reply;",
    ),
    (
        "a2a.ts",
        "!(error instanceof ExperimentStopped) && !aborted(input, init)) {",
        "!(error instanceof ExperimentStopped) && !aborted(input, undefined)) {",
    ),
    (
        "a2a.ts",
        "    const ids = call.sent ? await remote(response) : null;",
        "    const ids = await remote(response);",
    ),
    ("a2a.ts", "      call.sent = true;", "      call.sent = false;"),
    ("a2a.ts", "fixture(fault, { ...message })", "fixture(fault, {})"),
    ("a2a.ts", "      offers: OFFERS,", "      offers: new Set([...OFFERS].slice(1)),"),
    # Tasks that a fault canceled or left waiting for input (#84, slice D).
    ("a2a.ts", 'return phased("response", async', 'return phased("admit", async'),
    ("a2a.ts", "  [CANCELED]: after(CANCELED),\n", ""),
    (
        "a2a.ts",
        '  [CANCELED]: "TASK_STATE_CANCELED",',
        '  [CANCELED]: "TASK_STATE_FAILED",',
    ),
    (
        "a2a.ts",
        '  [INPUT]: "TASK_STATE_INPUT_REQUIRED",\n});',
        '  [INPUT]: "TASK_STATE_WORKING",\n});',
    ),
    ("a2a.ts", "    call.state = kind;\n", "    call.state = AFTER_COMMIT;\n"),
    (
        "a2a.ts",
        'if (method === "CancelTask" && status["state"] === WAITING) {',
        'if (method === "CancelTask" && status["state"] === "") {',
    ),
    (
        "a2a.ts",
        'history: [...(task["history"] as unknown[]), status["message"]],',
        'history: task["history"],',
    ),
    (
        "a2a.ts",
        "          status: { state: ENDED },",
        "          status: { ...status, state: ENDED },",
    ),
    ("a2a.ts", "        this.tasks.set(key, ended);\n", ""),
    (
        "a2a.ts",
        '} else if (method === "SubscribeToTask" && state === WAITING) {',
        '} else if (method === "SubscribeToTask" && state === "") {',
    ),
    (
        "a2a.ts",
        'if (method === "SendStreamingMessage" || method === "SubscribeToTask") {',
        'if (method === "SendStreamingMessage") {',
    ),
    (
        "a2a.ts",
        'const ENDED = "TASK_STATE_CANCELED";',
        'const ENDED = "TASK_STATE_FAILED";',
    ),
    # A write that a late injection held goes after its call ended as a copy,
    # without the client's signal and without the fields of one connection or
    # those its Connection field names, and a copy in a session that
    # session_lost ended is answered 404 unsent (#105, ADR 0064). Caught by the
    # wire vectors, whose first request's signal is aborted after its exchange.
    # A held copy that fails after the caller aborted is settled, not thrown;
    # no vector fails a copy, so that has no control.
    (
        "mcp.ts",
        "            const held = ended;",
        "            const held = ended && false;",
    ),
    (
        "mcp.ts",
        "      if (session !== null && this.lost.has(session)) return new Response(null, { status: 404 });\n",
        "",
    ),
    (
        "a2a.ts",
        "            const held = ended;",
        "            const held = ended && false;",
    ),
    (
        "wire.ts",
        "if (!HOP.has(name) && !named.has(name)) copy.append(name, value);",
        'if (!HOP.has("") && !named.has(name)) copy.append(name, value);',
    ),
    (
        "wire.ts",
        "if (!HOP.has(name) && !named.has(name)) copy.append(name, value);",
        "if (!HOP.has(name) && !named.has(name.slice(1))) copy.append(name, value);",
    ),
    (
        "wire.ts",
        ".map((token) => token.trim().toLowerCase())",
        ".map((token) => token.toLowerCase())",
    ),
    # The request the adapter carries keeps the caller's scope, and an inner
    # scope keeps the request.
    (
        "engine.ts",
        "  return SCOPES.run({ scopes: SCOPES.getStore()?.scopes ?? new Map(), carried: value }, work);",
        "  return SCOPES.run({ scopes: new Map(), carried: value }, work);",
    ),
    (
        "engine.ts",
        "    return SCOPES.run({ scopes, carried: store?.carried }, work);",
        "    return SCOPES.run({ scopes, carried: undefined }, work);",
    ),
    # Pools, comparisons and init (ADR 0038 slice 6): what may be pooled, the
    # warnings, the assurance a pool states, the paired and unpaired intervals,
    # the exact McNemar rounding, the files written and the command line.
    ("report.ts", "    e.gather,\n    e.time,\n  ]);", "    e.gather,\n  ]);"),
    (
        "report.ts",
        "if (first === undefined || runs.length > MAX_POOL) {",
        "if (first === undefined || runs.length > MAX_POOL + 1) {",
    ),
    (
        "report.ts",
        "    if (executable(run) !== design) {",
        "    if (executable(run) !== design && false) {",
    ),
    (
        "report.ts",
        "if (run.variant !== first.variant) throw",
        "if (run.variant !== first.variant && false) throw",
    ),
    (
        "report.ts",
        ".filter((key) => ours.get(key) !== theirs.get(key))",
        '.filter((key) => ours.get(key) !== theirs.get(key) && key === "")',
    ),
    ("report.ts", "run.design.seed % 10000)).size", "run.design.seed % 1000)).size"),
    ("report.ts", "f.chance < 10000) ?? false", "f.chance <= 10000) ?? false"),
    (
        "report.ts",
        'r.outcome === "Aborted" || r.outcome === "Infrastructure Error"',
        'r.outcome === "Aborted"',
    ),
    (
        "report.ts",
        "if (stats.some((s) => s.evaluated < s.planned)) warnings",
        "if (stats.some((s) => s.evaluated < s.planned - 1)) warnings",
    ),
    (
        "report.ts",
        'verdicts.includes("violation") ? "violation" : verdicts.includes("incomplete") ? "incomplete"',
        'verdicts.includes("incomplete") ? "incomplete" : verdicts.includes("violation") ? "violation"',
    ),
    (
        "report.ts",
        "if (bound === null && confidence !== 9500) throw",
        "if (bound === null && confidence !== 9500 && false) throw",
    ),
    (
        "report.ts",
        "if (plan.sampling !== null && bound !== null) {",
        "if (plan.sampling !== null && bound !== null && false) {",
    ),
    (
        "report.ts",
        "      worst(checked.map(arms)),",
        "      worst(checked.map((run) => (arms(run), run.verdict))),",
    ),
    (
        "report.ts",
        "return { ...summary, verdict: value.verdict, assurance: value };",
        "return { ...summary, assurance: value };",
    ),
    (
        "report.ts",
        "const repeated = residues(checked) < checked.length;",
        "const repeated = residues(checked) < 0;",
    ),
    (
        "report.ts",
        "      stats.distinct,\n      summary.verdict,",
        "      null,\n      summary.verdict,",
    ),
    (
        "report.ts",
        "if (rest > half || (rest === half && (q & 1n) === 1n)) q += 1n;",
        "if (rest >= half) q += 1n;",
    ),
    (
        "report.ts",
        "m.toString(2).length - 53, -1074 - exponent)",
        "m.toString(2).length - 53, -1075 - exponent)",
    ),
    (
        "report.ts",
        "for (let i = 0; i <= Math.min(b, c); i += 1) {",
        "for (let i = 0; i < Math.min(b, c); i += 1) {",
    ),
    (
        "report.ts",
        "return Math.min(1, scaled(tail, 1 - n));",
        "return scaled(tail, 1 - n);",
    ),
    (
        "report.ts",
        "const k = (seen.get(seed) ?? -1) + 1;",
        "const k = (seen.get(seed) ?? -1) * 0;",
    ),
    (
        "report.ts",
        "if (numerator > 0) numerator = Math.max(numerator - n / 2, 0);",
        "if (numerator > 0) numerator = Math.max(numerator, 0);",
    ),
    (
        "report.ts",
        ': diff < 0 && attrition ? "insufficient" :',
        ': diff < 0 && false ? "insufficient" :',
    ),
    ("report.ts", ": high < 0 && attrition", ": high < 0 && false"),
    (
        "report.ts",
        "Math.max(0, dl1 * dl1 - 2 * phi * dl1 * du2 + du2 * du2)",
        "Math.max(0, dl1 * dl1 + 2 * phi * dl1 * du2 + du2 * du2)",
    ),
    (
        "report.ts",
        "BigInt(e + g) * BigInt(f + h))",
        "BigInt(e + g) * BigInt(f + g))",
    ),
    (
        "report.ts",
        "if (executable(before, true) !== executable(after, true)) throw",
        "if (executable(before) !== executable(after)) throw",
    ),
    (
        "report.ts",
        "if (executable(left[0]) !== executable(right[0])) throw",
        "if (executable(left[0]) !== executable(right[0]) && false) throw",
    ),
    (
        "report.ts",
        "const attrition = sampling !== null && [b, a].some(",
        "const attrition = sampling !== null && [a].some(",
    ),
    (
        "report.ts",
        "b.distinct <= 1 && a.distinct <= 1 : sampling",
        "b.distinct <= 1 || a.distinct <= 1 : sampling",
    ),
    (
        "report.ts",
        "const low = diff - Math.sqrt(dl1 * dl1 + du0 * du0);",
        "const low = diff - Math.sqrt(dl1 * dl1 + du0 * dl0);",
    ),
    (
        "report.ts",
        '  if (attrition && verdict === "improved") verdict = "insufficient";\n',
        "",
    ),
    (
        "report.ts",
        "      before: before === null ? null : before.document(),",
        "      before: null,",
    ),
    (
        "report.ts",
        "  if (change !== null) {\n"
        '    outputs.set("comparison.json", evidenceJson(after.apiVersion, comparisonValue(change), "indented"));\n'
        "  }\n",
        "",
    ),
    (
        "report.ts",
        '    ["a run record", "run.json", "any"],',
        '    ["a run record", "run.jsonl", "any"],',
    ),
    (
        "report.ts",
        'const DERIVED = ["comparison.json", "pool.json", "changes.json", "changes.xml", "changes.html"];',
        'const DERIVED = ["pool.json", "changes.json", "changes.xml", "changes.html"];',
    ),
    (
        "report.ts",
        "...(summary.assurance === undefined ? {} : { assurance: summary.assurance }),",
        "...(summary.assurance === undefined ? {} : {}),",
    ),
    (
        "arguments.ts",
        'if (before !== null) throw new UsageError("option --before',
        'if (before !== null && false) throw new UsageError("option --before',
    ),
    (
        "arguments.ts",
        "      while (equals < 0 && value(args[i + 1])) {",
        "      while (equals < 0 && value(args[i + 1]) && before.length < 1) {",
    ),
    (
        "arguments.ts",
        "const all = [...unknown, ...extra]",
        "const all = [...unknown, ...extra.slice(extra.length)]",
    ),
    (
        "arguments.ts",
        'pair ? ["before", "path"]',
        'pair ? ["path"]',
    ),
    (
        "cli.ts",
        "if (sides.some((side) => side.length > MAX_POOL)) throw",
        "if (sides.some((side) => side.length > MAX_POOL + 1)) throw",
    ),
    (
        "cli.ts",
        "if (args.confidence !== null && args.bound === null) throw",
        "if (args.confidence !== null && args.bound === null && false) throw",
    ),
    (
        "cli.ts",
        'if (bound !== null) assurance(bound, confidence, 0, 0, 0, 0, "passed");',
        'if (bound !== null && false) assurance(bound, confidence, 0, 0, 0, 0, "passed");',
    ),
    (
        "cli.ts",
        'new URL("./refund.json", import.meta.url)), { flag: "wx" }',
        'new URL("./refund.json", import.meta.url)), { flag: "w" }',
    ),
    (
        "cli.ts",
        "if (!existsSync(directory) || !statSync(directory).isDirectory()) mkdirSync",
        "if (!existsSync(directory) && statSync(directory).isDirectory()) mkdirSync",
    ),
    (
        "cli.ts",
        'print("Before:", statisticsJson(pool(earlier).statistics));',
        'print("Before:", statisticsJson(pool(after).statistics));',
    ),
    (
        "cli.ts",
        "return exitCode(summary.assurance ?? summary);",
        "return exitCode(summary);",
    ),
    (
        "cli.ts",
        "before = readRecord(args.positional[0] as string);",
        "before = readRecord(args.positional[1] as string);",
    ),
    (
        "cli.ts",
        "const sides = args.before === null ? [records] : [records, args.before];",
        "const sides = [records];",
    ),
    # An unknown command is the top-level parser's invalid choice (ADR 0049).
    (
        "cli.ts",
        '      prog = "perturb";\n      throw new UsageError(`argument command:',
        "      throw new UsageError(`argument command:",
    ),
    # `--` as argparse reads it: it joins the run of positional arguments it is in,
    # only the first is dropped, and leftovers name the top-level parser.
    (
        "arguments.ts",
        "chunk.push([i, arg], ...args.slice(i + 1).map((rest, k): [number, string] => [i + 1 + k, rest]));",
        "chunks.push(args.slice(i + 1).map((rest, k): [number, string] => [i + 1 + k, rest]));",
    ),
    (
        "arguments.ts",
        "chunk.filter((_, n) => n !== separator.at);",
        'chunk.filter(([, text], n) => n !== separator.at && text !== "--");',
    ),
    (
        "arguments.ts",
        "const records = first === undefined ? [] : strip(first);",
        "const records = first === undefined ? [] : strip([]).concat(first);",
    ),
    (
        "cli.ts",
        'error.message.startsWith("unrecognized arguments:") ? "perturb"',
        'error.message.startsWith("unrecognized arguments:") && false ? "perturb"',
    ),
    # The perturb.dev/v2 envelope (slice 7): a plan's bounds, the record's
    # slots, terminal rows, budgets and recomputed issues, the tape of an arm,
    # the search's catalog and candidates, and the semantic commands.
    (
        "envelope.ts",
        "if (!profileSpec(label(profile)).cases.includes(named)) {",
        "if (!profileSpec(label(profile)).cases.length) {",
    ),
    ("envelope.ts", "    integer(trials, 1, 4);\n", "    integer(trials, 1, 5);\n"),
    (
        "envelope.ts",
        "if (data.length > 65536) refuse(",
        "if (data.length > 65537) refuse(",
    ),
    (
        "envelope.ts",
        'if (obj["apiVersion"] !== SEMANTIC) refuse("Expected a v2 semantic design");',
        'if (obj["apiVersion"] === "") refuse("Expected a v2 semantic design");',
    ),
    (
        "envelope.ts",
        'Number(arm === "treatment")) * 64 + i;',
        'Number(arm === "control")) * 64 + i;',
    ),
    (
        "envelope.ts",
        "slot(row.trial, row.arm, index + 1)) {",
        "slot(row.trial, row.arm, index)) {",
    ),
    (
        "envelope.ts",
        '(row.issues.length === 1 && row.issues[0] === "unhandled")',
        "false",
    ),
    ("envelope.ts", '    row.outcome === "Aborted" ||\n', ""),
    ("envelope.ts", "    this.arm.guard();\n    try {", "    try {"),
    (
        "envelope.ts",
        "fact.anchor !== 0 || fact.call !== 0 || this.items.length >= 64",
        "fact.call !== 0 || this.items.length >= 64",
    ),
    ("envelope.ts", "this.items.length >= 64)", "this.items.length > 64)"),
    ("envelope.ts", "      this.check(fact);\n", "      void this.check;\n"),
    ("envelope.ts", "fact.anchored(this.arm.recorded())", "fact.anchored(0)"),
    ("envelope.ts", "throw this.arm.fail(error);", "throw error;"),
    ("envelope.ts", "(simulate === null || (variant", "((variant"),
    ("envelope.ts", "if (kinds.size !== wanted.length || wanted", "if (wanted"),
    (
        "envelope.ts",
        'const wanted = plan.profile === "proposal.v1" ? ["swap_subject"] : [];',
        "const wanted: string[] = [];",
    ),
    (
        "envelope.ts",
        'const control = obs.treatment ? tapeOf(obs.trial, "control") : null;',
        "const control = null;",
    ),
    (
        "envelope.ts",
        "(terminal(r) ? [] : tapeOf(r.trial, r.arm))",
        "tapeOf(r.trial, r.arm)",
    ),
    (
        "envelope.ts",
        'if (row.arm === "treatment" && !row.events.some((e) => e.rule !== 0)) expected.push("miss-1");',
        "",
    ),
    (
        "envelope.ts",
        '`${d.passed === false ? "check" : "missing"}-${j + 1}`',
        '`${d.passed === null ? "check" : "missing"}-${j + 1}`',
    ),
    (
        "envelope.ts",
        'if (tape.length > 0) refuse("Terminal rows must discard incomplete projections");',
        "",
    ),
    (
        "envelope.ts",
        'if (!same(verified.document(), obj)) refuse("Semantic derivation differs from evidence");',
        "",
    ),
    ("envelope.ts", "    data.length > size ||", "    data.length > size * 2 ||"),
    (
        "envelope.ts",
        "count(data, 0x7b) > braces ||",
        "count(data, 0x7b) > braces * 2 ||",
    ),
    (
        "envelope.ts",
        "count(data, 0x5b) > brackets ||",
        "count(data, 0x5b) > brackets * 2 ||",
    ),
    ("envelope.ts", "count(data, 0x2c) > commas\n", "count(data, 0x2c) > commas * 2\n"),
    (
        "envelope.ts",
        "raw.length > 2 || records.length > 2",
        "raw.length > 3 || records.length > 2",
    ),
    (
        "envelope.ts",
        "if (declared.length !== plans.length || declared.some((p, n) => !p.equals(plans[n] as SemanticPlan))) {",
        "if (declared.length !== plans.length) {",
    ),
    (
        "envelope.ts",
        'pythonJson(r, "compact")',
        'JSON.stringify(r) ?? pythonJson(r, "compact")',
    ),
    ("envelope.ts", '|| runs.length > due) refuse("Invalid', ') refuse("Invalid'),
    (
        "envelope.ts",
        "        (i > 0 && ended(runs[i - 1] as SemanticRun)),\n",
        "        (i > 0 && ended(runs[i - 1] as SemanticRun) && false),\n",
    ),
    (
        "envelope.ts",
        "if (runs.length < due && !(runs.length > 0",
        "if (runs.length < 0 && !(runs.length > 0",
    ),
    (
        "envelope.ts",
        "observed: this.runs.filter(observed).length,",
        "observed: this.runs.length,",
    ),
    (
        "envelope.ts",
        'reason: stopped ? "stopped" : "budget",',
        'reason: stopped ? "budget" : "stopped",',
    ),
    ("envelope.ts", "    if (ended(result)) break;\n", ""),
    (
        "envelope.ts",
        "for (const plan of plans.slice(0, budget)) {",
        "for (const plan of plans) {",
    ),
    (
        "engine.ts",
        "    return this.events.length;\n",
        "    return this.events.length * 0;\n",
    ),
    (
        "model.ts",
        'x > 0 ? "Infinity" : "-Infinity";',
        'x > 0 ? "-Infinity" : "Infinity";',
    ),
    (
        "report.ts",
        '    "stats.json",\n    "junit.xml",\n    ...readdirSync(directory)',
        "    ...readdirSync(directory)",
    ),
    (
        "report.ts",
        'page.replaceAll("__SUMMARY__", () => escaped)',
        'page.replaceAll("__SUMMARY__", () => escaped.slice(0, 0))',
    ),
    (
        "cli.ts",
        "prog = `perturb semantic ${action}`;",
        "prog = `perturb semantic`;",
    ),
    (
        "arguments.ts",
        'command.startsWith("semantic ") ? "broken, fixed" : "fixed, broken"',
        'command.startsWith("semantic ") ? "fixed, broken" : "fixed, broken"',
    ),
    (
        "cli.ts",
        "if (!SEMANTIC_ACTIONS.includes(action)) {",
        "if (!SEMANTIC_ACTIONS.includes(action) && false) {",
    ),
    (
        "cli.ts",
        'action === "verify" ? SEMANTIC_LIMIT :',
        'action === "verify" ? 65536 :',
    ),
    (
        "cli.ts",
        'action === "verify-search" ? 2 * SEMANTIC_LIMIT + 65536 : 65536',
        'action === "verify-search" ? SEMANTIC_LIMIT : 65536',
    ),
    (
        "cli.ts",
        "options.budget === null ? 2 : Number(options.budget)",
        "options.budget === null ? 1 : Number(options.budget)",
    ),
    ("cli.ts", "if (d.passed !== true) {", "if (d.passed === false) {"),
    ("cli.ts", "if (PAIR_ROLES.includes(f.role)) {", "if (PAIR_ROLES.length > 0) {"),
    (
        "cli.ts",
        '${row.issues.join(" ")}`.trimEnd());',
        '${row.issues.join(" ")}`);',
    ),
    (
        "cli.ts",
        "outputs.set(`finding-${i + 1}.json`",
        "outputs.set(`finding-${i}.json`",
    ),
    # Comparing two searches (ADR 0039), as in check's Python half.
    (
        "report.ts",
        "(subset(broken(c), broken(first)) ? persisting : fresh).push(",
        "fresh.push(",
    ),
    (
        "report.ts",
        'if (status === "passed") fixed.push(',
        'if (status !== "violation") fixed.push(',
    ),
    (
        "report.ts",
        'fresh.length > 0 || after.control === "violation" ? "violation"',
        'fresh.length > 0 ? "violation"',
    ),
    (
        "report.ts",
        'if (!after.complete) reasons.push("the budget or a stop ended the later search");',
        'if (!after.complete) reasons.push("the later search ran no candidate");',
    ),
    (
        "report.ts",
        "        f.operation,\n        f.kind,\n        f.agent,\n        f.invocation,\n        f.ms,",
        "        f.operation,\n        f.agent,\n        f.invocation,\n        f.ms,",
    ),
    (
        "report.ts",
        "if (design(before) !== design(after)) {",
        "if (design(before) !== design(before)) {",
    ),
    (
        "report.ts",
        '    ["explore.json", "explore.json", "any"],\n  ],\n  semantic: [',
        "  ],\n  semantic: [",
    ),
    (
        "report.ts",
        '["failure", "new", `before:',
        '["error", "new", `before:',
    ),
    (
        "report.ts",
        'const DERIVED = ["comparison.json", "pool.json", "changes.json", "changes.xml", "changes.html"];',
        'const DERIVED = ["comparison.json", "pool.json", "changes.xml", "changes.html"];',
    ),
    # Only a signal this arm raised, alone or as every leaf of an AggregateError,
    # is an unhandled fault, and the scenario's own exception survives the join
    # (R-OUT-6, R-OUT-7, #47).
    (
        "engine.ts",
        "return error instanceof Injected && this.signals.has(error);",
        "return error instanceof Injected && this.signals.size >= 0;",
    ),
    (
        "engine.ts",
        "return leaves.length > 0 && leaves.every((e) => this.escaped(e));",
        "return leaves.length > 0 && leaves.some((e) => this.escaped(e));",
    ),
    (
        "engine.ts",
        "return leaves.length > 0 && leaves.every((e) => this.escaped(e));",
        "return leaves.length > 1 && leaves.every((e) => this.escaped(e));",
    ),
    (
        "engine.ts",
        "      if (join instanceof ExperimentStopped) throw join;\n",
        "      throw join;\n",
    ),
    # What the earlier search could not see (#53), as in check's Python half.
    (
        "report.ts",
        "(subset(broken(c), broken(first)) ? persisting : fresh).push(",
        "persisting.push(",
    ),
    (
        "report.ts",
        "found.filter((f) => subset(f.set, held))",
        "found.filter((f) => subset(held, f.set))",
    ),
    (
        "report.ts",
        "if (!subset(broken(c), hiddenBy)) hidden += 1;",
        "if (hiddenBy.size < 0) hidden += 1;",
    ),
    ("report.ts", "    return held;\n", "    return faultKeys(c.faults);\n"),
    ("report.ts", " && s.ordinal === f.start) {", ") {"),
    (
        "report.ts",
        "faultSet(c.faults.slice(0, i))",
        "faultSet(c.faults.slice(0, i + 1))",
    ),
    (
        "report.ts",
        "found.filter((f) => by.includes(f.number))",
        "found.filter((f) => f.number === by[0])",
    ),
    (
        "report.ts",
        "c.faults.length > before.depth ||",
        "c.faults.length > after.depth ||",
    ),
    (
        "report.ts",
        "    !before.complete ||\n",
        "",
    ),
    (
        "report.ts",
        "c.faults.some((f) => unregistered.has(f.kind))",
        "c.faults.some((f) => unregistered.has(f.operation))",
    ),
    (
        "report.ts",
        "stalledBefore.some((part) => subset(part, set))",
        "stalledBefore.some((part) => subset(part, set) && subset(set, part))",
    ),
    (
        "report.ts",
        'site(earlierPrefix[s.after] ?? "", s.operation, s.agent, s.invocation)',
        'site(earlierPrefix[s.after] ?? "", s.operation, s.agent, -s.invocation)',
    ),
    (
        "report.ts",
        'site(laterPrefix[v.after] ?? "", v.operation',
        'site(laterPrefix[0] ?? "", v.operation',
    ),
    # A write whose action threw (#51), as in check's Python half.
    (
        "engine.ts",
        "if (result.error !== undefined && this.plan.apiVersion !== V3) throw result.error;",
        'if (result.error !== undefined && this.plan.apiVersion === "none") throw result.error;',
    ),
    (
        "engine.ts",
        "        if (result.error !== undefined) throw result.error;\n",
        "",
    ),
    *(
        (adapter, old, new)
        for adapter in ("mcp.ts", "a2a.ts")
        for old, new in (
            (
                "return !isDeepStrictEqual(await probe(), before);",
                "return isDeepStrictEqual(await probe(), before);",
            ),
            (
                "      if (error instanceof ExperimentStopped) throw error;\n      return null;\n",
                "      if (error instanceof ExperimentStopped) throw error;\n      return false;\n",
            ),
        )
    ),
    # A refused label or work on an ended session latches (#52), as in check's Python half.
    (
        "engine.ts",
        "    this.labelled(agent);\n    const registered = this.registered.get(name);",
        "    label(agent);\n    const registered = this.registered.get(name);",
    ),
    *(
        (
            "engine.ts",
            f'this.emit("{kind}", this.labelled(name), this.labelled(options.agent ?? "agent"));',
            f'this.emit("{kind}", label(name), label(options.agent ?? "agent"));',
        )
        for kind in ("mark", "note")
    ),
    (
        "engine.ts",
        'return this.fail(new Error("Session ended; join all work before returning"));',
        'return new Error("Session ended; join all work before returning");',
    ),
    # An exploration's baseline runs and reads the definition's controls only (#54).
    ("exploration.ts", "await execute(plan, true);", "await execute(plan);"),
    (
        "engine.ts",
        "controls ? [false] : [false, true]",
        "controls ? [false, true] : [false, true]",
    ),
    (
        "reader.ts",
        'status === "Passed" && !controls) {',
        'status === "Passed" && (controls || !controls)) {',
    ),
    (
        "reader.ts",
        "rowsOf(plan, variant, first, plan, registered, true)",
        "rowsOf(plan, variant, first, plan, registered)",
    ),
    # A request cancelled while its call owes an injection ends its arm, the
    # arm joins the work it cancels, and the request's own signal reaches the
    # port (#48).
    (
        "engine.ts",
        " && error === request.reason) this.interrupt();",
        " && error !== request.reason) this.interrupt();",
    ),
    (
        "engine.ts",
        "if (this.interrupted) throw",
        "if (this.interrupted && this.closed) throw",
    ),
    ("engine.ts", "owed = later;", "owed = later && false;"),
    (
        "engine.ts",
        "held it so far (#48).\n      if (\n        this.events",
        "held it so far (#48).\n      if (\n        held.value &&\n        this.events",
    ),
    (
        "engine.ts",
        "effect = await abortable(Promise.resolve(handler(context)), request);",
        "effect = await abortable(Promise.resolve(handler(context)), null);",
    ),
    (
        "engine.ts",
        "else await sleep(f.ms, this.signal, request);",
        "else await sleep(f.ms, this.signal);",
    ),
    (
        "engine.ts",
        "      await Promise.allSettled([...pendingChildren, ...pendingMembers].map((t) => t.promise));",
        "      void Promise.allSettled([...pendingChildren, ...pendingMembers].map((t) => t.promise));",
    ),
    (
        "engine.ts",
        "        caller?.throwIfAborted();\n        return finished();",
        "        return finished();",
    ),
    (
        "engine.ts",
        "  caller?.throwIfAborted();\n  return finished();",
        "  return finished();",
    ),
    (
        "fetch.ts",
        "          signal,\n        });",
        "          signal: null,\n        });",
    ),
    (
        "fetch.ts",
        "if (signal?.aborted !== true) this.noteError();",
        "if (signal?.aborted !== true || signal.aborted) this.noteError();",
    ),
    # A cut the client never read (ADR 0072): reported only when the client
    # reads up to it or cancels the body, never after the arm, and the effects
    # before it at once.
    (
        "fetch.ts",
        "      port.tryExpose(attempt, rule, applied);",
        "      port.expose(attempt, rule, applied);",
    ),
    (
        "fetch.ts",
        "        cancel() {\n          report(false);\n        },",
        "        cancel() {},",
    ),
    (
        "fetch.ts",
        '            report(true);\n            controller.error(lost("halfway"));',
        '            controller.error(lost("halfway"));',
    ),
    (
        "fetch.ts",
        "    for (const [other, otherRule] of flight.injections.slice(0, -1))"
        " this.port.expose(other, otherRule, false);\n",
        "",
    ),
    (
        "fetch.ts",
        '      report(true);\n      throw lost("before");',
        '      throw lost("before");',
    ),
    # A connection closes as Node.js reports it. A client may decide whether to send
    # the request again by the error's words, as LangChain does, or by the code of
    # its cause, as the Vercel AI SDK does; the cause says what Perturb did.
    ("wire.ts", 'code: "UND_ERR_SOCKET" }', 'code: "UND_ERR_ABORTED" }'),
    ("wire.ts", ' : "terminated", { cause }', ' : "other side closed", { cause }'),
    ("wire.ts", "new Error(`Perturb ${did}: ", "new Error(`${did}: "),
    (
        "fetch.ts",
        'disconnected(when, "cut the response body")',
        'disconnected(when && "before", "cut the response body")',
    ),
    ("fetch.ts", 'throw lost("before");', 'throw lost("halfway");'),
    *(
        (
            adapter,
            'throw disconnected("before", "injected response_loss");',
            'throw disconnected("halfway", "injected response_loss");',
        )
        for adapter in ("mcp.ts", "a2a.ts")
    ),
    ("fetch.ts", "      { highWaterMark: 0 },\n", ""),
    (
        "engine.ts",
        "  tryExpose(attempt: number, rule: number, applied: boolean): boolean {\n"
        "    if (this.closed) return false;\n",
        "  tryExpose(attempt: number, rule: number, applied: boolean): boolean {\n",
    ),
    (
        "engine.ts",
        "    if (this.aborted || killed() || this.stopRequested()) return false;\n"
        "    this.expose(attempt, rule, applied);",
        "    this.expose(attempt, rule, applied);",
    ),
    # A replacement that changed nothing (ADR 0073): the replace is
    # ineffective and does not end its call, its deferrals do not wait again,
    # v1 refuses it, and readers hold stop to the exposure.
    (
        "engine.ts",
        "if (!(error instanceof Unchanged)) {",
        "if (true) {",
    ),
    (
        "engine.ts",
        "                if (this.plan.apiVersion !== V3) {\n"
        "                  throw this.fail(new ValidationError(`Unchanged needs",
        "                if (false) {\n"
        "                  throw this.fail(new ValidationError(`Unchanged needs",
    ),
    (
        "engine.ts",
        '                stop: false,\n                exposure: "ineffective",',
        '                stop: false,\n                exposure: "applied",',
    ),
    (
        "engine.ts",
        '                stop: false,\n                exposure: "ineffective",',
        '                stop: true,\n                exposure: "ineffective",',
    ),
    ("engine.ts", "              deferrals.length = 0;\n", ""),
    (
        "reader.ts",
        '        (fault.kind === "replace" && event.stop !== (event.exposure === "applied")) ||\n',
        "",
    ),
    (
        "reader.ts",
        '["replace", ["applied", "ineffective"]],',
        '["replace", ["applied"]],',
    ),
    (
        "mcp.ts",
        "      signal: init?.signal ?? (input instanceof Request ? input.signal : null),",
        "      signal: null,",
    ),
    (
        "a2a.ts",
        "      signal: init?.signal ?? (input instanceof Request ? input.signal : null),",
        "      signal: null,",
    ),
    # The canonical definition writes the domains in ordinal order (#56).
    (
        "model.ts",
        "return declared.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));",
        "return declared;",
    ),
    # SimLedger: replay, payload, revision, lag and key expiry (#92).
    ("sim.ts", "new Receipt(existing, false)", "new Receipt(existing, true)"),
    ("sim.ts", " || existing.actor !== actor", ""),
    (
        "sim.ts",
        "expectedRevision !== this.current",
        "expectedRevision !== this.current && key === null",
    ),
    (
        "sim.ts",
        "this.session.clock.now - this.lagMs",
        "this.session.clock.now - this.lagMs * 0",
    ),
    (
        "sim.ts",
        "this.session.clock.now - entry.committedAt < this.keyTtlMs",
        "this.session.clock.now - entry.committedAt <= this.keyTtlMs",
    ),
    # Each command claims its folder before it reads or runs anything, and
    # ordinary and semantic outputs refuse each other's folders (#57).
    ("cli.ts", '      claim(out, "exploration");\n', ""),
    (
        "cli.ts",
        '      if (!args.dryRun) claim(args.out ?? "perturb-out", "report");\n',
        "",
    ),
    (
        "cli.ts",
        '      if (action === "run" || action === "explore") claim(options.out ?? "perturb-out", "semantic");\n',
        "",
    ),
    # A reader refuses an invalid input before it writes anything: the matrix
    # of conformance/invalid-inputs.json (#95).
    (
        "cli.ts",
        '      claim(out, "pool");\n',
        '      claim(out, "pool");\n      mkdirSync(out, { recursive: true });\n',
    ),
    (
        "cli.ts",
        '"perturb-changes";\n      claim(out, "comparison");\n',
        '"perturb-changes";\n      claim(out, "comparison");\n'
        "      mkdirSync(out, { recursive: true });\n",
    ),
    (
        "cli.ts",
        '      if (command !== "replay") claim(args.out ?? "perturb-out", "report");\n',
        '      if (command !== "replay") claim(args.out ?? "perturb-out", "report");\n'
        '      if (command !== "replay") mkdirSync(args.out ?? "perturb-out", { recursive: true });\n',
    ),
    # The reader rules of the contract (V-*), each broken by a case of
    # conformance/invalid-inputs.json that no other check refuses (#95).
    (
        "model.ts",
        'new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(data);',
        'new TextDecoder("utf-8", { fatal: true }).decode(data);',
    ),
    (
        "model.ts",
        'if (has(obj, key)) refuse("Remove duplicate JSON properties");',
        'if (has(obj, key) && false) refuse("Remove duplicate JSON properties");',
    ),
    (
        "model.ts",
        '  if (at !== source.length) fail("extra data");',
        '  if (at !== source.length && false) fail("extra data");',
    ),
    (
        "model.ts",
        "    if (match[1] !== undefined || match[2] !== undefined) {\n",
        "    if ((match[1] !== undefined || match[2] !== undefined) && Number(match[0]) % 1 !== 0) {\n",
    ),
    ("model.ts", "    value < low ||\n    value > high\n", "    value < low\n"),
    (
        "model.ts",
        '    typeof value === "object" &&\n    value !== null &&\n',
        '    typeof value === "object" &&\n',
    ),
    (
        "model.ts",
        "    Object.keys(obj).some((key) => !allowed.has(key)) ||\n",
        "    Object.keys(obj).some((key) => !allowed.has(key) && false) ||\n",
    ),
    (
        "reader.ts",
        'if (!isObject(raw) || Object.keys(raw).length > 40) refuse("Invalid manifest");',
        'if (!isObject(raw)) refuse("Invalid manifest");',
    ),
    (
        "model.ts",
        "const LABEL = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/;",
        "const LABEL = /^[A-Za-z][A-Za-z0-9_. -]{0,63}$/;",
    ),
    (
        "reader.ts",
        "provenance[label(key)] = text(value, 128);",
        "provenance[label(key)] = text(value, 129);",
    ),
    (
        "reader.ts",
        '    !same(plan.definition(version), design) ||\n    plan.name !== obj["name"] ||\n',
        "    !same(plan.definition(version), design) ||\n",
    ),
    ("reader.ts", '      row["arm"] !== arm ||\n', ""),
    ("reader.ts", "    (last.trial !== plan.trials &&\n", "    (false &&\n"),
    (
        "reader.ts",
        '        integer(event["seq"], 1, 2048) !== seq\n',
        "        false\n",
    ),
    (
        "reader.ts",
        '  if (has(obj, "verdict") && obj["verdict"] !== record.verdict) {\n',
        "  if (false) {\n",
    ),
    (
        "report.ts",
        "    if (executable(before, true) !== executable(after, true)) throw new ValidationError(DIFFERENT);\n",
        "",
    ),
    (
        "report.ts",
        "    ...readdirSync(directory).filter((name) => /^finding-[0-9]+\\.json$/.test(name)),\n",
        "",
    ),
    ("report.ts", '    ["a semantic run.json", "run.json", "v2"],\n', ""),
    ("report.ts", '    ["a semantic explore.json", "explore.json", "v2"],\n', ""),
    ("report.ts", '    ["run.json of another command", "run.json", "other"],\n', ""),
    ("report.ts", '    ["changes.json", "changes.json", "any"],\n  ],', "  ],"),
    (
        "report.ts",
        '(kind === "v2") === isSemantic(path, name)',
        'kind === "v2" && isSemantic(path, name)',
    ),
    ("report.ts", "    if (read > limit) return false;\n", ""),
    ("report.ts", "{ fatal: true }", "{ fatal: false }"),
    ("report.ts", "{ fatal: true }", "{ fatal: true, ignoreBOM: true }"),
    # One command-line grammar and the same bytes in the three command lines
    # (#58, ADR 0046).
    (
        "arguments.ts",
        "const NEGATIVE = /^-[0-9]+$|^-[0-9]*\\.[0-9]+$/;",
        "const NEGATIVE = /^-[0-9]+$/;",
    ),
    ("arguments.ts", ' || arg.includes(" ")', ' || arg.includes("\\0")'),
    (
        "arguments.ts",
        'if (arg === "-h" || arg === "--help") throw new Help();',
        'if (arg === "-h") throw new Help();',
    ),
    (
        "arguments.ts",
        "      unknown.push([i, arg]);\n      continue;\n",
        "      throw new UsageError(`unrecognized arguments: ${arg}`);\n",
    ),
    ("arguments.ts", "!/^-?[0-9]+$/.test(text)", "!/^[-+]?[0-9]+$/.test(text)"),
    ("arguments.ts", "const BLANK = /^[ \\t\\n\\v\\f\\r]*$/;", "const BLANK = /^$/;"),
    (
        "arguments.ts",
        'explore: ["--variant", "--depth", "--budget", "--work", "--parallel", "--resume", "--out", "--stop-file", "--manifest", "--alone", "--sarif"],',
        'explore: ["--variant", "--depth", "--budget", "--work", "--parallel", "--resume", "--out", "--manifest", "--alone", "--sarif"],',
    ),
    (
        "arguments.ts",
        "const [x, y] = [[...a], [...b]];",
        'const [x, y] = [a.split(""), b.split("")];',
    ),
    ("cli.ts", "?.isFile() === true;", " !== undefined;"),
    (
        "cli.ts",
        "        args.stopFile,\n      );\n      reportExploration(found, out, args.sarif ? { sarif: args.path } : {});",
        "        null,\n      );\n      reportExploration(found, out, args.sarif ? { sarif: args.path } : {});",
    ),
    ("cli.ts", 'if (command === "--version") {', 'if (command === "--versions") {'),
    # The reader binds a deferral's witness to after its call's injections, a
    # call's deferrals to one exposure, a response_loss to its commit's time, a
    # delay past the clock's limit to an abort, a committed check to a write
    # and the proposal's facts to its calls (#61).
    ("reader.ts", "  if (quiet.size > 0) {", "  if (quiet.size < 0) {"),
    # The transitions of a mark recorded before a deferral waited do not make it
    # applied.
    (
        "reader.ts",
        "transition(event, queue.shift() as Transition);",
        "transition(event, queue.shift() as Transition);\n quiet.clear();",
    ),
    (
        "reader.ts",
        ' || (event.kind === "mark" && pending.length > 0 && held === current)',
        "",
    ),
    (
        "reader.ts",
        "else if (holds.get(source.seq) !== event.exposure) {",
        "else if (holds.size < 0) {",
    ),
    (
        "reader.ts",
        "if (owed !== null && timed && event.time !== committedAt) {",
        "if (owed !== null && timed && (event.time ?? 0) < (committedAt ?? 0)) {",
    ),
    (
        "reader.ts",
        "((floor !== null && floor > CLOCK_LIMIT) || beyond) &&",
        "((floor !== null && floor < 0) || beyond) &&",
    ),
    (
        "reader.ts",
        '((e.kind === "commit" || e.kind === "unknown") && registered',
        '(e.kind === "commit" && registered',
    ),
    (
        "model.ts",
        "      ...checks\n"
        '        .filter((c) => c.kind === "committed" || c.kind === "reconciled")\n'
        "        .map((c) => c.operation as string),\n",
        "",
    ),
    (
        "semantics.ts",
        "PROPOSAL_WIRE.includes(f.role) && f.anchor !== delivery)",
        "PROPOSAL_WIRE.includes(f.role) && f.anchor !== delivery && (delivery ?? 0) < 0)",
    ),
    (
        "semantics.ts",
        "if ((facts[(dispatches[0] as number) - 1] as Fact).anchor >= owner) {",
        "if ((facts[(dispatches[0] as number) - 1] as Fact).anchor < 0 && owner > 0) {",
    ),
    (
        "semantic_proposal.ts",
        "    if ([...dispatches, ...postings",
        "    if (wire.some(([, f]) => f.anchor !== (control === null ? 1 : 2)) || [...dispatches, ...postings",
    ),
    # A candidate's exposed treatments include every one that passed or failed
    # and none that missed; an issue names a check or rule the candidate has;
    # the first trial's issues come first and one trial's are all of them; each
    # trial can vary each call; a search stops before its record outgrows what
    # a reader reads, and says so; a finding is compact when indented would not
    # fit, and refused when even compact would not (#62).
    (
        "reader.ts",
        "  if (treatments.passed + treatments.failed > exposed || exposed + treatments.missed > trials) {",
        "  if (exposed + treatments.missed > trials) {",
    ),
    (
        "reader.ts",
        "  if (treatments.passed + treatments.failed > exposed || exposed + treatments.missed > trials) {",
        "  if (treatments.passed + treatments.failed > exposed) {",
    ),
    (
        "reader.ts",
        "  return (m[2] as string).length <= 2 && Number(m[2]) <= bound;",
        "  return bound >= 0;",
    ),
    (
        "reader.ts",
        "!same(issues.slice(0, first.length), first)) ||",
        "first.length < 0) ||",
    ),
    (
        "reader.ts",
        "      (!same(issues, first) ||\n        !same(treatments,",
        "      (!same(treatments,",
    ),
    (
        "reader.ts",
        "(1 + extended.length) * plan.trials * plan.maxCalls",
        "(1 + extended.length) * plan.maxCalls",
    ),
    (
        "reader.ts",
        "const sized = !over && typeof stated",
        "const sized = over && typeof stated",
    ),
    (
        "exploration.ts",
        "        if (used + size > SEARCH_LIMIT.bytes) {",
        "        if (used < 0) {",
    ),
    (
        "exploration.ts",
        "used = sizeOf(skeleton.document()) - 1 + DIGITS;",
        "used = sizeOf(skeleton.document()) - 1 + DIGITS - DIGITS;",
    ),
    (
        "report.ts",
        '  if (indented.length + (indented.split("\\n").length - 1) * (EOL.length - 1) <= 65536) return indented;',
        "  if (indented.length > 0) return indented;",
    ),
    ("report.ts", "  if (compact.length > 65536) {", "  if (compact.length < 0) {"),
    (
        "cli.ts",
        "const sized = found.boundary !== null && found.boundary.size > 0;",
        "const sized = found.boundary !== null && found.boundary.size < 0;",
    ),
    (
        "cli.ts",
        '${b.size > 0 ? `, ${b.size} past the size limit` : ""}',
        "",
    ),
    # explore.html, which the three runtimes share, states every check kind,
    # explains every issue, lists the outage a search places (#76), shows
    # timed events and cites a decision only for the check it decides (#63);
    # its Node suite runs the template's functions.
    (
        "../../python/perturb/explore.html",
        '    case "committed":\n',
        '    case "committed-":\n',
    ),
    (
        "../../python/perturb/explore.html",
        '    case "attested": return',
        '    case "attested-": return',
    ),
    (
        "../../python/perturb/explore.html",
        '    case "within": return',
        '    case "within-": return',
    ),
    (
        "../../python/perturb/explore.html",
        ", reset by ${check.reset}",
        "",
    ),
    (
        "../../python/perturb/explore.html",
        '  if (!row || !row.decisions || !decidedKinds.includes(check.kind)) return "";',
        '  if (!row || !row.decisions) return "";',
    ),
    (
        "../../python/perturb/explore.html",
        'const decidedKinds = ["count", "permits", "reconciled", "attested"];',
        'const decidedKinds = ["count", "permits"];',
    ),
    (
        "../../python/perturb/explore.html",
        '  if (kind === "unexposed" && fault)',
        '  if (kind === "unexposed-" && fault)',
    ),
    (
        "../../python/perturb/explore.html",
        '    if (f.kind === "outage") placed.push(',
        '    if (f.kind === "outage-") placed.push(',
    ),
    (
        "../../python/perturb/explore.html",
        '  if (f.kind !== "outage") return',
        '  if (f.kind !== "outage-") return',
    ),
    (
        "../../python/perturb/explore.html",
        ': event.kind === "outage" ? `Outage',
        ': event.kind === "outage-" ? `Outage',
    ),
    (
        "../../python/perturb/explore.html",
        "  return event.time != null ?",
        "  return event.time == null ?",
    ),
    (
        "../../python/perturb/explore.html",
        '"outage", "stock", "reconcile", "canary",',
        '"outage", "stock", "canary",',
    ),
    # The boundary names the operations tried alone only when there are some
    # (ADR 0054, #72).
    (
        "../../python/perturb/explore.html",
        "(b.alone.length ? `, ${number.format(o.alone)}",
        "(b.alone.length < 0 ? `, ${number.format(o.alone)}",
    ),
    # The manifest refuses each credential form of conformance/manifest.json and
    # 32 bare hex digits only under a service key; a summary prints only the
    # messages the core wrote (#68, ADR 0050).
    ("model.ts", "|ASIA[0-9A-Z]{16}|", "|"),
    ("model.ts", "|AIza[0-9A-Za-z_-]{35}|", "|"),
    ("model.ts", "|hf_[A-Za-z0-9]{30,}|", "|"),
    ("model.ts", "|[rs]k_(?:live|test)_[0-9A-Za-z]{10,}|", "|"),
    ("model.ts", "|glpat-[0-9A-Za-z_-]{20,}|", "|"),
    ("model.ts", "|npm_[A-Za-z0-9]{36}|", "|"),
    ("model.ts", "|[A-Za-z0-9+/]{86}==|", "|"),
    ("model.ts", "[^/?#@ ]+@/;", "[^/?#@ ]+@@/;"),
    (
        "model.ts",
        "/(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])/",
        "/[0-9A-Fa-f]{32}/",
    ),
    (
        "model.ts",
        "HEX_KEYS.some((word) => key.toLowerCase().includes(word))",
        "HEX_KEYS.length > 0",
    ),
    ("model.ts", "key.toLowerCase().includes(word)", "key.includes(word)"),
    ("model.ts", '"api", "service"]', '"api"]'),
    ("model.ts", "&& HEX_VALUE.test(value))", '&& HEX_VALUE.test(""))'),
    (
        "engine.ts",
        "request.reason)) this.fail(error, false);",
        "request.reason)) this.fail(error);",
    ),
    (
        "engine.ts",
        "if (!(error instanceof Unchanged)) {\n"
        "                  this.fail(error, false);",
        "if (!(error instanceof Unchanged)) {\n                  this.fail(error);",
    ),
    (
        "engine.ts",
        "return this.session.fail(error, false);",
        "return this.session.fail(error);",
    ),
    (
        "engine.ts",
        "if (error instanceof Error && AUTHORED.has(error)) return",
        "if (error instanceof Error) return",
    ),
    (
        "engine.ts",
        "const signal = markAuthored(new Injected(kind));",
        "const signal = new Injected(kind);",
    ),
    (
        "engine.ts",
        "throw error instanceof ValidationError ? markAuthored(error) : error;",
        "throw error;",
    ),
    # A search reports each candidate it recorded to the caller (#73).
    ("exploration.ts", "    options.progress?.(candidates.length);\n", ""),
    # A v3 record or explore.json may take 128 MiB, a v1 record 96 MiB
    # (#74).
    (
        "model.ts",
        "export const RECORD_LIMIT = 128 * 1024 * 1024;",
        "export const RECORD_LIMIT = 96 * 1024 * 1024;",
    ),
    (
        "reader.ts",
        'if (data.length > V1_RECORD_LIMIT && get(document, "apiVersion") !== V3) {',
        # V1_RECORD_LIMIT stays read, or the mutant would not compile (TS6133).
        'if (data.length > RECORD_LIMIT + 0 * V1_RECORD_LIMIT && get(document, "apiVersion") !== V3) {',
    ),
    # A v3 treatment that ended on an unhandled fault after every rule
    # applied is evaluated and failed; v1 leaves it out, and the HTML report
    # rates what stats.json evaluates (#79).
    (
        "engine.ts",
        "return applied.size === run.design.faults.length;",
        "return applied.size < 0;",
    ),
    (
        "engine.ts",
        "return applied.size === run.design.faults.length;",
        "return applied.size > 0;",
    ),
    (
        "engine.ts",
        "  if (stopped && run.apiVersion === V3) {",
        "  if (stopped) {",
    ),
    (
        "engine.ts",
        "this.results.filter((row) => evaluable(this, row));",
        'this.results.filter((row) => evaluable(this, row) && row.issues[0] !== "unhandled");',
    ),
    (
        "report.ts",
        "run.results.filter((r) => evaluable(run, r))",
        'run.results.filter((r) => evaluable(run, r) && r.issues[0] !== "unhandled")',
    ),
    (
        "report.ts",
        "if (evaluable(run, row)) table.set(",
        'if (evaluable(run, row) && row.issues[0] !== "unhandled") table.set(',
    ),
    (
        "../../python/perturb/report.html",
        "return new Set(applied.map(event => event.rule)).size === run.design.faults.length;",
        "return false;",
    ),
    # Late requests (#80): a late rule ends its call as a timeout and keeps the
    # request, which completes once as that call before the calls-th later call,
    # once the clock reached its time, or at a settle; readers hold a record to
    # the same rules.
    (
        "engine.ts",
        'f.kind === "defer" || f.kind === "late" || f.kind === "redeliver"\n                ? "ineffective"',
        'f.kind === "defer" || f.kind === "redeliver"\n                ? "ineffective"',
    ),
    ("engine.ts", '    this.exposed(item.injection, "applied");\n', ""),
    (
        "engine.ts",
        "        if (item.remaining === 0) due.push(item);",
        "        if (item.remaining < 0) due.push(item);",
    ),
    (
        "engine.ts",
        "} else if (item.due !== null && item.due <= clock) {",
        "} else if (item.due !== null && item.due < clock) {",
    ),
    (
        "engine.ts",
        "await this.within({ ...this.context, executing: item.call }, async () => {",
        "await this.within({ ...this.context, executing: 0 }, async () => {",
    ),
    (
        "engine.ts",
        '              throw this.raise("timeout");\n',
        '              throw this.raise("late");\n',
    ),
    (
        "engine.ts",
        "                remaining: f.calls,\n",
        "                remaining: 1,\n",
    ),
    (
        "engine.ts",
        "due: f.ms === null ? null : this.schedule.clock + f.ms,",
        "due: f.ms === null ? null : this.schedule.clock + f.ms + 1,",
    ),
    (
        "engine.ts",
        '        if (result.committed === null) {\n          this.emit("unknown", item.name, item.agent, 0, item.call);',
        '        if (result.committed === undefined) {\n          this.emit("unknown", item.name, item.agent, 0, item.call);',
    ),
    (
        "engine.ts",
        "await this.complete(this.held.shift() as Late, null);",
        "await this.complete(this.held.pop() as Late, null);",
    ),
    (
        "engine.ts",
        "    if (this.held.length > 0) {\n      // The late requests due at this call complete before it, and before the\n      // outage transitions of its window.\n      await this.due(request);\n      if (this.events.length > 2028) {\n        this.cap = true;\n        this.stop();\n      }\n    }\n    this.transitions(this.schedule.entering());\n",
        "    this.transitions(this.schedule.entering());\n    if (this.held.length > 0) {\n      await this.due(request);\n      if (this.events.length > 2028) {\n        this.cap = true;\n        this.stop();\n      }\n    }\n",
    ),
    (
        "reader.ts",
        "        if (left === 1 || (at !== null && at <= admission)) {",
        "        if (left === 1 || (at !== null && at <= admission && at < 0)) {",
    ),
    (
        "reader.ts",
        "        if (left === 1 || (at !== null && at <= admission)) {",
        "        if (at !== null && at <= admission) {",
    ),
    (
        "reader.ts",
        "if (!same(group, groupHeld) && !(admitted && same(group, groupDue))) {",
        "if (!same(group, groupHeld) && !(admitted && groupDue.length >= 0)) {",
    ),
    (
        "reader.ts",
        '    if ((exposure === "applied") !== finished.has(c)) {',
        '    if ((exposure === "applied") !== finished.has(c) && c < 0) {',
    ),
    ("reader.ts", "        event.rule !== entry[0] + 1 ||\n", ""),
    (
        "reader.ts",
        "      lateHeld.delete(event.call);\n",
        "      lateHeld.set(event.call, [(entry as [number, number | null, number | null])[0], 2049, null]);\n",
    ),
    (
        "reader.ts",
        "(fact.anchor >= (stops.get(fact.call) ?? 2049) && !(start <= fact.anchor && fact.anchor < stop))",
        "(fact.anchor >= (stops.get(fact.call) ?? 2049) && start < 0 && stop < 0)",
    ),
    (
        "reader.ts",
        '  ["late", ["applied", "ineffective"]],',
        '  ["late", ["applied", "ineffective", "unknown"]],',
    ),
    ("reader.ts", '          fault.kind !== "late" &&\n', ""),
    (
        "model.ts",
        'if (f.kind === "late" && f.ms !== null && declared.length === 0) {',
        "if (f.calls !== f.calls) {",
    ),
    (
        "model.ts",
        '    } else if (has(obj, "calls")) {\n      refuse("Only late takes calls");',
        '    } else if (has(obj, "calls") && kind === "late") {\n      refuse("Only late takes calls");',
    ),
    (
        "model.ts",
        'if (version !== V3 && faults.some((f) => f.kind === "late")) {',
        "if (version !== V3 && faults.length < 0) {",
    ),
    (
        "model.ts",
        '      if (f.kind === "late" && cap !== "write") {',
        '      if (f.kind === "late" && cap === "read" && cap !== "read") {',
    ),
    (
        "exploration.ts",
        'if (this.kind === "response_loss" || this.kind === "late" || this.kind === "redeliver") {',
        'if (this.kind === "response_loss" || this.kind === "redeliver") {',
    ),
    ("exploration.ts", '  if (fault.calls !== null) doc["calls"] = fault.calls;\n', ""),
    (
        "report.ts",
        'const hint = f.kind === "late" ? "; call settle() before measuring" : "";',
        'const hint = "";',
    ),
    (
        "targets.ts",
        'resolved = state === "paid" || (await issue());',
        'resolved = state === "paid";',
    ),
    # Virtual time for gather members (#81): see the Python controls.
    (
        "engine.ts",
        "return wake < first || (wake === first && order < before) ? m : best;",
        "return wake > first || (wake === first && order < before) ? m : best;",
    ),
    (
        "engine.ts",
        "(wake === first && order < before)",
        "(wake === first && order > before)",
    ),
    (
        "engine.ts",
        ".filter((m) => this.turns.get(m)?.settled === false)",
        ".filter((m) => m >= 0)",
    ),
    ("engine.ts", "      this.advance(wake);\n", "      this.advance(0 * wake);\n"),
    (
        "engine.ts",
        "return wake !== null && wake < target;",
        "return wake !== null && wake < 0;",
    ),
    (
        "engine.ts",
        "if (first === null || wake < first) first = wake;",
        "if (first === null || wake > first) first = wake;",
    ),
    (
        "engine.ts",
        "if (target > CLOCK_LIMIT) this.stop();\n    this.order += 1;",
        "if (target > CLOCK_LIMIT && false) this.stop();\n    this.order += 1;",
    ),
    (
        "engine.ts",
        "if (this.waits > WAIT_LIMIT) this.stop();",
        "if (this.waits > WAIT_LIMIT && false) this.stop();",
    ),
    (
        "engine.ts",
        "if (member !== null && this.plan.timed && !spawned) {",
        "if (member !== null && !spawned) {",
    ),
    (
        "engine.ts",
        "const spawned = scope.forked || this.children.some((t) => !t.settled);",
        "const spawned = scope.forked || this.children.some((t) => !t.settled && false);",
    ),
    (
        "engine.ts",
        "if (this.plan.timed && facts.concurrent && member !== null) {",
        "if (this.plan.timed && !facts.concurrent && member !== null) {",
    ),
    (
        "engine.ts",
        "    this.lock.release();\n    held.value = false;\n    await member[0].wait(",
        "    held.value = false;\n    await member[0].wait(",
    ),
    (
        "engine.ts",
        "s.reason instanceof ExperimentStopped && s.reason !== this.joined",
        "s.reason instanceof ExperimentStopped",
    ),
    (
        "reader.ts",
        "parked.set(source.seq, [wake, [...pending]]);",
        "parked.set(source.seq, [0, [...pending]]);",
    ),
    (
        "reader.ts",
        "if ((event.time ?? 0) < wake) refuse(",
        "if ((event.time ?? 0) < 0 * wake) refuse(",
    ),
    (
        "reader.ts",
        '(owes.length > 0 && event.kind !== "inject")',
        '(owes.length < 0 && event.kind !== "inject")',
    ),
    (
        "reader.ts",
        "        current = own;\n        pending = owes;",
        "        current = own;\n        pending = [];",
    ),
    ("reader.ts", "        current = own;\n", ""),
    (
        "reader.ts",
        "beyond = beyond || wake > CLOCK_LIMIT;",
        "beyond = beyond || wake < 0;",
    ),
    (
        "reader.ts",
        "        pending = [];\n        deferred.add(source.seq);",
        "        deferred.add(source.seq);",
    ),
    (
        "reader.ts",
        "        deferred.add(source.seq);\n        if (current === source.seq) current = 0;",
        "        if (current === source.seq) current = 0;",
    ),
    # #106: a deferral releases the lock only while another member of its
    # gather is unfinished, and the reader refuses one applied elsewhere.
    (
        "engine.ts",
        "if (member === null || deferrals.length === 0 || member[0].alone(member[1])) return;",
        "if (member === null || deferrals.length === 0) return;",
    ),
    (
        "engine.ts",
        'return this.state.every((s, i) => i === member || s === "done");',
        'return this.state.every((s, i) => i === member || s !== "running");',
    ),
    (
        "reader.ts",
        'if (event.exposure === "applied" && source.gather !== true) {',
        'if (event.exposure === "unknown" && source.gather !== true) {',
    ),
    (
        "reader.ts",
        'if (timed && fault.kind === "delay" && source.gather) {',
        'if (timed && fault.kind === "delay" && source.seq > 0) {',
    ),
    ("reader.ts", "|| beyond) &&", "|| false) &&"),
    (
        "reader.ts",
        ".some(([, owes]) => owes.length > 0);",
        ".some(([, owes]) => owes.length < 0);",
    ),
    (
        "targets.ts",
        "if (fixed && token !== current) return new Receipt(false, false);",
        "if (fixed && token !== current && false) return new Receipt(false, false);",
    ),
    # A redeliver fault: a second delivery of the write, after the first receipt.
    (
        "engine.ts",
        "const copy = again !== null ? await this.redeliver(",
        "const copy = again !== null && again < 0 ? await this.redeliver(",
    ),
    (
        "engine.ts",
        '} else if (copy.committed) {\n      this.emit("commit", name, agent, 0, call);\n',
        "} else if (copy.committed) {\n",
    ),
    (
        "engine.ts",
        "      facts.committed = true;\n    }\n  }\n}\n",
        "      void facts;\n    }\n  }\n}\n",
    ),
    ("engine.ts", "    if (copy.committed === null) {\n", "    if (false) {\n"),
    (
        "engine.ts",
        '    this.exposed(injection, "applied");\n    let copy: unknown;\n',
        '    this.exposed(injection, "ineffective");\n    let copy: unknown;\n',
    ),
    (
        "engine.ts",
        'f.kind === "defer" || f.kind === "late" || f.kind === "redeliver"\n                ? "ineffective"',
        'f.kind === "defer" || f.kind === "late"\n                ? "ineffective"',
    ),
    (
        "engine.ts",
        'f.kind !== "delay" && f.kind !== "defer" && f.kind !== "redeliver",',
        'f.kind !== "delay" && f.kind !== "defer",',
    ),
    (
        "engine.ts",
        "      this.guard();\n      return null;\n    }\n",
        "      throw error;\n    }\n",
    ),
    (
        "engine.ts",
        "      throw this.fail(\n        new TypeError(\n          `The action for write '${name}' must return new Receipt(value, committed), each time it is delivered`,",
        "      return null;\n      throw this.fail(\n        new TypeError(\n          `The action for write '${name}' must return new Receipt(value, committed), each time it is delivered`,",
    ),
    (
        "engine.ts",
        '          if (copy !== null) this.redelivered(name, agent, call, copy, facts);\n          if (facts.committed) {\n            // The reply is lost after the last delivery when one committed.\n            const lost = this.schedule.lost(rules);\n            if (lost !== null) {\n              this.schedule.hits[lost] = (this.schedule.hits[lost] ?? 0) + 1;\n              this.emit("inject", "response_loss", agent, lost + 1, call, true, "applied");\n              throw this.raise("response_loss");\n            }\n          }\n',
        '          if (facts.committed) {\n            // The reply is lost after the last delivery when one committed.\n            const lost = this.schedule.lost(rules);\n            if (lost !== null) {\n              this.schedule.hits[lost] = (this.schedule.hits[lost] ?? 0) + 1;\n              this.emit("inject", "response_loss", agent, lost + 1, call, true, "applied");\n              throw this.raise("response_loss");\n            }\n          }\n          if (copy !== null) this.redelivered(name, agent, call, copy, facts);\n',
    ),
    (
        "reader.ts",
        '(event.kind === "commit" || event.kind === "unknown") && event.call === second;',
        '(event.kind === "commit" || event.kind === "unknown") && event.call === second && false;',
    ),
    (
        "reader.ts",
        'if (redelivery && again.get(event.call) !== "applied") {',
        "if (false) {",
    ),
    ("reader.ts", "    second = 0;\n    if (owed !== null", "    if (owed !== null"),
    (
        "reader.ts",
        "if (again.has(event.call) && !redelivery) second = event.call;",
        "if (again.has(event.call)) second = event.call;",
    ),
    ("reader.ts", '&& again.get(source.seq) === "applied") {', "&& false) {"),
    (
        "reader.ts",
        'event.stop === true && fault.kind !== "response_loss" && again.get',
        "event.stop === true && again.get",
    ),
    (
        "reader.ts",
        '["redeliver", ["applied", "ineffective"]],',
        '["redeliver", ["applied", "ineffective", "unknown"]],',
    ),
    ("reader.ts", '  ["redeliver", false],\n', ""),
    (
        "reader.ts",
        "event.call !== owed[0]) && !redelivery) {",
        "event.call !== owed[0])) {",
    ),
    (
        "reader.ts",
        "(!eligible.has(event.call) && !redelivery) ||",
        "!eligible.has(event.call) ||",
    ),
    (
        "reader.ts",
        'has(obj, "phase") ? choice(obj["phase"], CALL_PHASES) : null,',
        'has(obj, "phase") && false ? choice(obj["phase"], CALL_PHASES) : null,',
    ),
    (
        "exploration.ts",
        "final !== undefined && final.stop !== true && (timed",
        "final !== undefined && (timed",
    ),
    ("exploration.ts", '(timed || final.name !== "delay")', "(timed || true)"),
    (
        "exploration.ts",
        "PHASES.indexOf(e.phase) <= PHASES.indexOf(site.phase)",
        "PHASES.indexOf(e.phase) < PHASES.indexOf(site.phase)",
    ),
    (
        "exploration.ts",
        "        shown.every((f) => f?.committed ?? false),\n",
        "        true,\n",
    ),
    (
        "exploration.ts",
        'if (this.kind === "response_loss" || this.kind === "late" || this.kind === "redeliver") {',
        'if (this.kind === "response_loss" || this.kind === "late") {',
    ),
    (
        "exploration.ts",
        "  const phases = stated !== null ? stated.kinds : null;\n",
        "  const phases = null;\n",
    ),
    (
        "exploration.ts",
        "          f.calls,\n          phase(f.kind),\n",
        "          f.calls,\n",
    ),
    (
        "exploration.ts",
        "if (only !== undefined && only !== null && !same.includes(null)) {",
        "if (only !== undefined && only !== null) {",
    ),
    (
        "model.ts",
        'if (version !== V3 && faults.some((f) => f.kind === "redeliver")) {',
        "if (false) {",
    ),
    ("model.ts", 'if (f.kind === "redeliver" && cap !== "write") {', "if (false) {"),
    (
        "model.ts",
        '(BUILT_INS.has(a.kind) && a.kind !== "redeliver")',
        "BUILT_INS.has(a.kind)",
    ),
    (
        "model.ts",
        'if (kind === "replace" || kind === "late" || kind === "redeliver") return "dispatch";',
        'if (kind === "replace" || kind === "late") return "dispatch";',
    ),
    (
        "model.ts",
        '.filter((f) => f.kind === "response_loss" || f.kind === "late" || f.kind === "redeliver")',
        '.filter((f) => f.kind === "response_loss" || f.kind === "late")',
    ),
    (
        "cli.ts",
        'const hosted = typeof target === "string" ? kinds(target)',
        'const hosted = typeof target === "string" && target.length < 0 ? kinds(target)',
    ),
    (
        "cli.ts",
        "            stop,\n            interventions: hosted,\n            manifest,\n          }),\n",
        "            stop,\n            manifest,\n          }),\n",
    ),
    (
        "targets.ts",
        "const key = rule === undefined ? order : null;",
        "const key = order;",
    ),
    (
        "targets.ts",
        "const duplicate = fixed ? orders.has(order)",
        "const duplicate = fixed && false ? orders.has(order)",
    ),
    # Parallel tool calls (#83): the port's checks and batches, and the target.
    (
        "engine.ts",
        'if (typeof value !== "number" || !Number.isInteger(value)) {\n        throw this.defect(new TypeError(`A tool call',
        'if (typeof value !== "number") {\n        throw this.defect(new TypeError(`A tool call',
    ),
    ("engine.ts", "if (value < low || value > top) {", "if (value < low) {"),
    ("engine.ts", '["count", count, 256],', '["count", count, 257],'),
    (
        "engine.ts",
        '["index", index, (Number.isInteger(count) ? count : 1) - 1],',
        '["index", index, Number.isInteger(count) ? count : 1],',
    ),
    (
        "engine.ts",
        "if (count === 1 || session.gathered) return await work();",
        "if (count === 1) return await work();",
    ),
    (
        "engine.ts",
        "if (count === 1 || session.gathered) return await work();",
        "if (session.gathered) return await work();",
    ),
    (
        "engine.ts",
        "} else if (batch.count !== count) {",
        "} else if (batch.count !== batch.count) {",
    ),
    (
        "engine.ts",
        "if (batch.started) return await work();",
        "if (false) return await work();",
    ),
    ("engine.ts", "if (batch.arrived.has(index)) {", "if (false) {"),
    ("engine.ts", "if (seen === batch.count) {", "if (seen < 0) {"),
    (
        "engine.ts",
        "        await turnOf(request);\n        await turnOf(request);\n",
        "        await turnOf(request);\n",
    ),
    (
        "engine.ts",
        "if (!batch.started && batch.arrived.size === seen) this.start(batch);",
        "if (!batch.started) this.start(batch);",
    ),
    ("engine.ts", "        batch.arrived.delete(index);\n", "        void index;\n"),
    (
        "engine.ts",
        "if (batch.arrived.size === 0 && this.batches.get(turn) === batch) this.batches.delete(turn);",
        "void turn;",
    ),
    (
        "engine.ts",
        "const order = [...batch.arrived].sort((a, b) => a - b);",
        "const order = [...batch.arrived];",
    ),
    ("engine.ts", "if (batch.running === 0) {", "if (batch.running === 1) {"),
    ("engine.ts", "    batch.running -= 1;\n", "\n"),
    (
        "engine.ts",
        "return await session.enlist(group, batch.positions.get(index) as number, work);",
        "return await work();",
    ),
    (
        "engine.ts",
        "      clearImmediate(timer);\n      reject(request.reason);",
        "      void timer;",
    ),
    ("engine.ts", "    return this.context.member !== null;", "    return false;"),
    (
        "targets.ts",
        "const tasks = calls.map((call, index) => port.member(turn, index, calls.length, call));",
        "const tasks = calls.map((call) => port.member(turn, 0, 1, call));",
    ),
    (
        "targets.ts",
        '["parallel", [(s, fixed) => parallel(s, fixed), ',
        '["parallel", [(s, fixed) => parallel(s, !fixed), ',
    ),
    (
        "targets.ts",
        "  const port = new Port(s);\n  const ledger = { stock: 1 };",
        "  const port = new Port(s);\n  const ledger = { stock: 2 };",
    ),
    (
        "targets.ts",
        '    if (result.status === "rejected") throw result.reason;\n  }\n  return done.map(',
        "    void result;\n  }\n  return done.map(",
    ),
    # Search halt and proposal work (ADR 0086), as in Python.
    ("exploration.ts", "MAX_WORK = 1_000_000", "MAX_WORK = 1_000_001"),
    (
        "exploration.ts",
        "this.examined += 1;",
        "if (step.value[2].fits(step.value[1])) this.examined += 1;",
    ),
    (
        "exploration.ts",
        "while (this.next(false, interrupted) !== null)",
        "while (this.examined !== this.work && this.next(false, interrupted) !== null)",
    ),
    (
        "exploration.ts",
        "latched ? this.pageEnd : stop?.() === true;",
        "latched ? this.pageEnd : false;",
    ),
    (
        "exploration.ts",
        "latched ? this.pageEnd : stop?.() === true;",
        "latched ? false : stop?.() === true;",
    ),
    (
        "reader.ts",
        "const halt = search.halt(control, baseline, pending, over, sized);",
        'const halt = (get(obj, "halt") ?? null) as Exploration["halt"];',
    ),
    ("exploration.ts", "(options.resume?.work ?? null)", "null"),
    ("exploration.ts", "< resume.examined)", "< resume.candidates.length)"),
    # Parallel and resumed searches (#85 Part A): commit order stays tied to
    # proposal order, limits and resume identity are enforced, and a superset
    # is discarded only after its earlier candidate commits.
    (
        "exploration.ts",
        "      const flight = flights[0];\n",
        "      if (flights.length > 1) {\n"
        "        const done = await Promise.race(\n"
        "          flights.map((item, n) => item.result.then(() => n)),\n"
        "        );\n"
        "        flights.unshift(...flights.splice(done, 1));\n"
        "      }\n"
        "      const flight = flights[0];\n",
    ),
    (
        "exploration.ts",
        'const parallel = bounded("parallel", options.parallel ?? 1, MAX_PARALLEL);',
        'const parallel = bounded("parallel", options.parallel ?? 1, MAX_PARALLEL + 1);',
    ),
    (
        "exploration.ts",
        "if (variant !== resume.variant) {",
        "if (variant !== resume.variant && false) {",
    ),
    (
        "exploration.ts",
        "if (search.discardIfSuperset(faults)) continue;",
        "if (false) continue;",
    ),
    # A stop a running arm saw holds for the search.
    (
        "exploration.ts",
        "{ ...settings, stop, ...(signal !== undefined",
        "{ ...settings, stop: requested, ...(signal !== undefined",
    ),
    # Predeclared campaigns (#88), as in Python and C#.
    ("reader.ts", 'obj["sampling"] !== "independent" || ', ""),
    ("reader.ts", 'obj["stopping"] !== "fixed" || ', ""),
    ("reader.ts", ' || obj["exclusions"] !== "none"', ""),
    ("reader.ts", "[A-Za-z0-9._-]{0,63}", "[A-Za-z0-9 ._-]{0,63}"),
    ("reader.ts", r"._-]{0,63}(?![\s\S])", r"._-]{0,63}\s*$"),
    ("reader.ts", 'items(obj["cells"], MAX_CELLS)', 'obj["cells"] as unknown[]'),
    ("reader.ts", 'if (seen.has(key)) refuse("Duplicate campaign cell");', ""),
    (
        "reader.ts",
        'fieldsOfCell["seed"], 0, 1000000',
        'fieldsOfCell["seed"], 0, 1000001',
    ),
    ("reader.ts", "replicate++, seed++", "replicate++"),
    ("reader.ts", "`${cell.task}:${cell.replicate}:", "`${cell.replicate}:"),
    ("reader.ts", 'if (manifest["campaign"] !== plan.name) issues.push("task");', ""),
    (
        "reader.ts",
        'if (manifest["revision"] !== plan.system.revision) issues.push("revision");',
        "",
    ),
    (
        "reader.ts",
        'if (manifest["system"] !== plan.system.id) issues.push("system");',
        "",
    ),
    (
        "reader.ts",
        'if (manifest["dataset"] !== `${plan.dataset.id}@${plan.dataset.version}`) issues.push("dataset");',
        "",
    ),
    ("reader.ts", "definitionDigest(design) !== plan.definition ||", ""),
    ("reader.ts", 'has(manifest, "excluded") || ', ""),
    (
        "reader.ts",
        "if (record.apiVersion !== V3) refuse(`Campaigns accept only ${V3} records`);",
        "",
    ),
    ("reader.ts", 'if (observed.size < expected.size) issues.add("absent");', ""),
    ("reader.ts", 'if (receipts.has(receipt)) issues.add("duplicated");', ""),
    ("reader.ts", "if (observed.has(key)) {", "if (false) {"),
    ("reader.ts", 'issues.add("control");', ""),
    ("reader.ts", "!exposedCount([row], design.faults.length)", "false"),
    ("reader.ts", "residues.add(design.seed % 10000)", "residues.add(design.seed)"),
    ("reader.ts", 'if (row.outcome === "Failed") violation = true;', ""),
    ("reader.ts", 'observed.get(key) === "Failed"', 'observed.get(key) === "Passed"'),
    (
        "reader.ts",
        "const key = JSON.stringify([task, replicate, trial]);",
        'void task; const key = JSON.stringify([integer(cell["seed"], 0, 1000000), replicate, trial]);',
    ),
    (
        "reader.ts",
        "cells: plan.cells.map((cell)",
        "cells: plan.cells.reverse().map((cell)",
    ),
    (
        "cli.ts",
        'JSON.stringify(plan), { flag: "wx" }',
        'JSON.stringify(plan), { flag: "w" }',
    ),
    (
        "report.ts",
        "  if (output === undefined) return;\n  let digest: string | undefined;",
        "  if (output === undefined || inputs.length >= 0) return;\n  let digest: string | undefined;",
    ),
    ("report.ts", 'if (output !== "campaign" && ', "if (false && "),
    ("report.ts", '    ["changes.xml", "changes.xml", "any"],\n', ""),
    *DISTILL_TYPESCRIPT,
    *SEARCH_TYPESCRIPT,
    *EFFECT_TYPESCRIPT,
    *HARNESS_TYPESCRIPT,
    # The canonical v3 bytes (#95, ADR 0080), as check() breaks them.
    (
        "model.ts",
        'return String(value);\n  if (typeof value === "string") return pythonString(value);',
        'return String(value);\n  if (typeof value === "string") return JSON.stringify(value);',
    ),
    (
        "model.ts",
        "filter((key) => !known.includes(key)).sort()];",
        "filter((key) => !known.includes(key))];",
    ),
    (
        "model.ts",
        'keys = ["apiVersion", ...keys.filter((key) => key !== "apiVersion")];',
        'keys = [...keys.filter((key) => key !== "apiVersion"), "apiVersion"];',
    ),
    (
        "model.ts",
        'keys = [...keys.filter((key) => key !== "manifest"), "manifest"];',
        'keys = ["manifest", ...keys.filter((key) => key !== "manifest")];',
    ),
    ("model.ts", "return String(x);", "return pythonFloat(x);"),
]


def check_typescript():
    """Each TYPESCRIPT case in a scratch copy of the package and the shared
    vectors: the copy builds, and its suite fails with a failing test."""
    npm = shutil.which("npm") or "npm"
    modules = ROOT / "typescript/node_modules"
    assert modules.is_dir(), "Run npm ci --prefix typescript --ignore-scripts first"

    def caught(result):
        return _tap_outcome(result)[0] == "caught"

    # An adapter's mutation runs the suite that drives it, which fails whenever
    # the whole one would; the engine's run every suite.
    suites = {
        "fetch.ts": "dist/test/fetch.test.js",
        "mcp.ts": "dist/test/mcp.test.js",
        "a2a.ts": "dist/test/a2a.test.js",
        "tools.ts": "dist/test/tools.test.js",
        "scripted.ts": "dist/test/scripted.test.js",
        # The harness and a team's host on it sit above the engine, as adapters do.
        "harness.ts": "dist/test/harness.test.js",
        "host.ts": "dist/test/host.test.js",
        # The shared report template, copied into the package by its build.
        "../../python/perturb/explore.html": "dist/test/explore-page.test.js",
        "../../python/perturb/changes.html": "dist/test/changes-page.test.js",
        # What init --agent writes, run as a team runs it.
        "../scaffold/plain.mts.tmpl": "dist/test/scaffold.test.js",
        "../scaffold/openai.mts.tmpl": "dist/test/scaffold.test.js",
        "../scaffold/openai-agents.mts.tmpl": "dist/test/scaffold.test.js",
        "../scaffold/ai-sdk.mts.tmpl": "dist/test/scaffold.test.js",
        "../scaffold/langgraph.mts.tmpl": "dist/test/scaffold.test.js",
        "../scaffold/perturb-host.mts.tmpl": "dist/test/scaffold.test.js",
        # That test also runs this reference host, for what it must not send.
        "../hosts/refund_langgraph.ts": "dist/test/scaffold.test.js",
    }
    # A core mutation runs these suites first and the others only when they all
    # pass: one failing test catches it, and a caught mutation then skips the
    # rest, the command-line suite's 8 s of one core above all. A mutation they
    # miss still meets every suite, so the order costs time, never a verdict.
    first = {
        # The grammar of both command lines.
        "arguments.ts": ("arguments", "cli", "host", "sarif"),
        "cli.ts": (
            "arguments",
            "cli",
            "claims",
            "reconciled",
            "late",
            "redeliver",
            "campaign",
            "sarif",
            "migration",
            "invalid",
        ),
        "engine.ts": (
            "distill",
            "parallel",
            "engine",
            "vectors",
            "cancellation",
            "outage",
            "privacy",
            "budgets",
            "reconciled",
            "late",
            "concurrent",
            "redeliver",
            "unchanged",
        ),
        "envelope.ts": ("envelope", "reconciled"),
        "exploration.ts": (
            "search-oracle",
            "explore",
            "compare-search",
            "budgets",
            "late",
            "redeliver",
        ),
        "migration.ts": ("migration",),
        "model.ts": (
            "distill",
            "definitions",
            "encoding",
            "outage",
            "vectors",
            "privacy",
            "budgets",
            "reconciled",
            "late",
            "redeliver",
        ),
        "obligations.ts": ("facts", "profiles", "reconciled"),
        "reader.ts": (
            "campaign",
            "distill",
            "vectors",
            "invalid",
            "explore",
            "outage",
            "profiles",
            "budgets",
            "reconciled",
            "late",
            "concurrent",
            "redeliver",
            "unchanged",
        ),
        "report.ts": (
            "campaign",
            "sarif",
            "statistics",
            "targets",
            "explore",
            "claims",
            "budgets",
            "reconciled",
            "late",
        ),
        "semantic_authority.ts": ("envelope",),
        "semantic_policy.ts": ("envelope",),
        "semantic_proposal.ts": ("profiles",),
        "semantics.ts": ("profiles", "facts"),
        "sim.ts": ("sim",),
        "targets.ts": (
            "parallel",
            "targets",
            "budgets",
            "reconciled",
            "late",
            "concurrent",
            "redeliver",
        ),
        # The helpers the wire adapters share (ADR 0051).
        "wire.ts": ("mcp", "a2a", "fetch"),
    }

    @contextmanager
    def worker() -> Iterator[Callable[[Any], str]]:
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            package = root / "typescript"
            # npm links node_modules/.bin/tsc to ../typescript/bin/tsc on POSIX;
            # copied as a file, it would require ../lib/tsc.js beside .bin.
            # Only the package's own build is left behind: an SDK in
            # node_modules may keep its code in a folder named dist too.
            shutil.copytree(
                ROOT / "typescript",
                package,
                symlinks=True,
                ignore=lambda folder, names: (
                    ["dist"] if Path(folder) == ROOT / "typescript" else []
                ),
            )
            for folder in ("conformance", "experiments", "integrations/agents/results"):
                shutil.copytree(ROOT / folder, root / folder)
            (root / "python/perturb").mkdir(parents=True)
            for template in (
                "report.html",
                "explore.html",
                "changes.html",
                "semantic.html",
                "refund.json",
            ):
                shutil.copy(ROOT / "python/perturb" / template, root / "python/perturb")

            def build():
                return subprocess.run(
                    [npm, "run", "build"], cwd=package, capture_output=True, timeout=300
                )

            def test(files):
                return subprocess.run(
                    [
                        shutil.which("node") or "node",
                        "--test",
                        "--test-timeout=60000",
                        "--test-reporter=tap",
                        *files,
                    ],
                    cwd=package,
                    capture_output=True,
                    timeout=600,
                )

            built = build()
            assert built.returncode == 0, (built.stdout, built.stderr)
            every = sorted(
                f"dist/test/{suite.name}"
                for suite in (package / "dist/test").glob("*.test.js")
            )
            baseline = test(every)
            assert baseline.returncode == 0, _tap_failures(baseline.stdout)
            # A missing suite would fail and pass for a caught mutation.
            assert set(suites.values()) <= set(every)
            assert {
                f"dist/test/{name}.test.js"
                for names in first.values()
                for name in names
            } <= set(every)

            def waves(file):
                if file in suites:
                    return [[suites[file]]]
                head = [f"dist/test/{name}.test.js" for name in first.get(file, ())]
                return [head, [suite for suite in every if suite not in head]]

            def trial(case):
                file, old, new = case
                path = package / "src" / file
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                path.write_text(content.replace(old, new), encoding="utf-8")
                built = build()
                # A mutant must compile (TS6133 and TS6138 included), or it
                # would test nothing.
                assert built.returncode == 0, (
                    "compile error",
                    old,
                    built.stdout[-3000:],
                )
                # The first wave that fails decides; a clean one passes the
                # mutation on to the next, and the last must not be clean.
                clean = 0
                for wave in filter(None, waves(file)):
                    result = test(wave)
                    if result.returncode != 0:
                        break
                    clean += 1
                kind, failed = _tap_outcome(result)
                assert kind == "caught", (kind, old, result.stdout[-4000:])
                if clean:
                    say("TypeScript: its first suites missed a mutation of", file)
                path.write_text(content, encoding="utf-8")
                return old, failed

            yield trial

    _mutate("TypeScript", TYPESCRIPT, worker)
    check_reference_typescript()
    check_approval_typescript()
    check_retrieval_typescript()
    check_delegation_typescript()


def check_shared():
    """Apply each SHARED pair to both SDKs at once and run conformance/compare.py.

    A measurement for the review log, not a gate: compare.py checks that the
    SDKs agree, so it can see a shared mistake only where an experiment's
    expected outcome or a reader happens to. The pairs it misses are why the
    reference interpreter exists."""
    top = {".git", ".hypothesis", "artifacts", "dist", "site"}

    def ignore(folder, names):
        skip = shutil.ignore_patterns(
            ".venv*", "*_cache", "bin", "obj", "TestResults", "__pycache__"
        )(folder, names)
        return skip | (top & set(names) if Path(folder) == ROOT else set())

    with TemporaryDirectory() as scratch:
        root = Path(scratch) / "repo"
        shutil.copytree(ROOT, root, ignore=ignore)
        env = {**os.environ, "PYTHONPATH": str(root / "python")}

        def compare():
            build = subprocess.run(
                ["dotnet", "build", "dotnet/Perturb.Cli", "-c", "Release"],
                cwd=root,
                capture_output=True,
            )
            assert build.returncode == 0, build.stdout
            process = subprocess.run(
                [sys.executable, "-B", "conformance/compare.py"],
                cwd=root,
                env=env,
                capture_output=True,
                timeout=3600,
            )
            return "green" if process.returncode == 0 else "caught"

        probe = subprocess.run(
            [sys.executable, "-c", "import perturb; print(perturb.__file__)"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(probe.stdout.strip()).resolve().is_relative_to(root.resolve()), (
            probe.stdout
        )
        assert compare() == "green"
        green = []
        for rule, python, dotnet in SHARED:
            edits = [
                (root / "python/perturb" / python[0], *python[1:]),
                (root / "dotnet/Perturb" / dotnet[0], *dotnet[1:]),
            ]
            originals = []
            for path, old, new in edits:
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, old
                originals.append(content)
                path.write_text(content.replace(old, new), encoding="utf-8")
            outcome = compare()
            for (path, _, _), content in zip(edits, originals, strict=True):
                path.write_text(content, encoding="utf-8")
            print(rule, outcome, flush=True)
            if outcome == "green":
                green.append(rule)
        print(
            f"compare.py stayed green on {len(green)} of {len(SHARED)} shared "
            f"mutations: {', '.join(green)}"
        )


def check_common_mode():
    """Prove that the oracle's vectors catch each COMMON_MODE mistake in all three
    SDKs, and that compare.py, which only sees the SDKs agree, catches none."""
    top = {".git", ".hypothesis", "artifacts", "dist", "site"}

    def ignore(folder, names):
        # bin and obj are a .NET project's build output, but a package under
        # node_modules keeps its commands in bin (typescript/bin/tsc).
        built = () if "node_modules" in Path(folder).parts else ("bin", "obj")
        skip = shutil.ignore_patterns(
            ".venv*", "*_cache", *built, "TestResults", "__pycache__"
        )(folder, names)
        return skip | (top & set(names) if Path(folder) == ROOT else set())

    def caught(output):
        missed = [rule for rule, case, _ in COMMON_MODE if case not in output]
        assert not missed, (missed, output[-4000:])

    with TemporaryDirectory() as scratch:
        root = Path(scratch) / "repo"
        shutil.copytree(ROOT, root, ignore=ignore, symlinks=True)
        env = {**os.environ, "PYTHONPATH": str(root / "python")}
        changed = []
        for _, _, edits in COMMON_MODE:
            for relative, old, new in edits:
                path = root / relative
                content = path.read_text(encoding="utf-8")
                assert content.count(old) == 1, (relative, old)
                changed.append((path, content))
                path.write_text(content.replace(old, new), encoding="utf-8")

        dotnet = subprocess.run(
            ["dotnet", "build", "dotnet/Perturb.Cli", "-c", "Release"],
            cwd=root,
            capture_output=True,
        )
        assert dotnet.returncode == 0, (dotnet.stdout, dotnet.stderr)
        npm = shutil.which("npm") or "npm"
        typescript = subprocess.run(
            [npm, "run", "build"], cwd=root / "typescript", capture_output=True
        )
        assert typescript.returncode == 0, (
            typescript.stdout[-4000:],
            typescript.stderr[-4000:],
        )
        comparison = subprocess.run(
            [sys.executable, "-B", "conformance/compare.py"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=3600,
        )
        assert comparison.returncode == 0, (
            "compare.py detected common-mode mutations",
            comparison.stdout[-4000:],
            comparison.stderr[-4000:],
        )

        python_vectors = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "python/tests/test_oracle.py",
                "python/tests/test_search_oracle.py",
            ],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert (
            python_vectors.returncode == 1 and "AssertionError" in python_vectors.stdout
        ), (
            python_vectors.returncode,
            python_vectors.stdout[-4000:],
        )
        caught(python_vectors.stdout)

        dotnet_vectors = subprocess.run(
            [
                "dotnet",
                "test",
                "dotnet/Perturb.Tests",
                "-c",
                "Release",
                "--filter",
                "FullyQualifiedName~ScriptTests|FullyQualifiedName~SearchOracleTests",
            ],
            cwd=root,
            capture_output=True,
            text=True,
        )
        assert dotnet_vectors.returncode == 1, (
            dotnet_vectors.returncode,
            dotnet_vectors.stdout[-4000:],
        )
        caught(dotnet_vectors.stdout)

        typescript_vectors = subprocess.run(
            [
                "node",
                "--test",
                "--test-timeout=60000",
                "--test-reporter=dot",
                "dist/test/oracle.test.js",
                "dist/test/search-oracle.test.js",
            ],
            cwd=root / "typescript",
            capture_output=True,
            text=True,
        )
        assert typescript_vectors.returncode == 1, (
            typescript_vectors.returncode,
            typescript_vectors.stdout[-4000:],
        )
        caught(typescript_vectors.stdout)
        print(
            "compare.py stayed green; all three SDKs failed the oracle control of "
            f"each of {len(COMMON_MODE)} rules"
        )


def main(argv):
    global JOBS, SHARD
    # The log names the tests that caught each mutation, in any script, and a
    # Windows runner writes cp1252: escape what it cannot encode.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shared", action="store_true")
    parser.add_argument("--common-mode", action="store_true")
    parser.add_argument("--part", choices=["python", "dotnet", "typescript"])
    parser.add_argument("--shard", type=_shard, default=(1, 1))
    parser.add_argument("--jobs", type=_jobs, default=JOBS)
    args = parser.parse_args(argv)
    if args.shared:
        check_shared()
        return
    if args.common_mode:
        check_common_mode()
        return
    JOBS, SHARD = args.jobs, args.shard
    parts = {"python": check, "dotnet": check_dotnet, "typescript": check_typescript}
    selected = [parts[args.part]] if args.part else list(parts.values())
    # Each SDK's mutations run in their own scratch copies, so the parts run side
    # by side; any failure fails the gate.
    with ThreadPoolExecutor(len(selected)) as pool:
        for gate in [pool.submit(part) for part in selected]:
            gate.result()


if __name__ == "__main__":
    main(sys.argv[1:])

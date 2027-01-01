using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>perturb.dev/v3: every injection and commit names the attempt it belongs to.</summary>
public sealed class AttemptTests
{
    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static JsonArray Cases()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "attempts.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "attempts.json")))!["cases"]!.AsArray();
    }

    private sealed class GatewayException(string message) : Exception(message);

    // Two writers in one gather; each posting records the attempt that made it. A writer in unknown cannot tell
    // whether it posted, and one in failed throws the gateway's error after its posting or its refusal; with any, the
    // workload counts the gateway errors that reached the writers.
    private static async Task<JsonNode> ExecuteAsync(JsonNode definition, IReadOnlySet<int> commits, string? effect,
        IReadOnlySet<int>? unknown = null, IReadOnlySet<int>? failed = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, ct) =>
            {
                List<int> postings = [];
                int errors = 0;
                async Task Attempt(int n)
                {
                    try
                    {
                        await t.WriteAsync("post", _ =>
                        {
                            bool? committed = unknown?.Contains(n) == true ? null : commits.Contains(n);
                            if (committed != false) lock (postings) postings.Add(t.Attempt!.Value);
                            if (failed?.Contains(n) == true)
                                return Task.FromResult(Receipt<bool>.Failed(new GatewayException("502"), committed));
                            return Task.FromResult(committed is null
                                ? Receipt<bool>.Unknown(true)
                                : new Receipt<bool>(committed.Value, committed.Value));
                        }, "worker");
                    }
                    catch (InjectedFault) { }
                    catch (GatewayException) { Interlocked.Increment(ref errors); }
                }
                await t.GatherAsync(_ => Attempt(1), _ => Attempt(2));
                var metrics = new Dictionary<string, int>
                {
                    ["postings"] = postings.Count,
                    ["first"] = postings.FirstOrDefault(),
                };
                if (failed is { Count: > 0 }) metrics["errors"] = errors;
                return metrics;
            }));
        Dictionary<string, FaultHandler>? handlers = effect is null ? null : new()
        {
            ["throttle"] = (_, _) => effect == "raise"
                ? throw new InvalidOperationException("The throttle handler failed.")
                : ValueTask.FromResult(effect == "fail" ? FaultEffect.Fail : FaultEffect.Continue)
        };
        var runner = new Runner(registry, handlers);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return JsonNode.Parse(run.ToJson())!;
    }

    private static bool Accepted(JsonNode record)
    {
        try
        {
            Run.Parse(Encoding.UTF8.GetBytes(record.ToJsonString()));
            return true;
        }
        catch (FormatException)
        {
            return false;
        }
    }

    [Fact]
    public async Task TheRuntimeWritesTheSharedRecordsAndTheReaderAcceptsThem()
    {
        var valid = Cases().Where(c => c!["valid"]!.GetValue<bool>()).ToArray();
        Assert.Equal(12, valid.Length);
        foreach (var c in valid)
        {
            string name = c!["name"]!.GetValue<string>();
            var commits = c["commits"]!.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            var unknown = c["unknown"]?.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            var failed = c["failed"]?.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            string? effect = c["handler"]?.GetValue<string>();
            var document = await ExecuteAsync(c["definition"]!, commits, effect, unknown, failed);
            Assert.Equal(Experiment.V3, document["apiVersion"]!.GetValue<string>());
            Assert.True(JsonNode.DeepEquals(c["record"]!["design"], document["design"]), name);
            Assert.True(JsonNode.DeepEquals(c["record"]!["results"], document["results"]), name);
            Assert.Equal(Experiment.V3, Run.Parse(Encoding.UTF8.GetBytes(c["record"]!.ToJsonString())).ApiVersion);

            // Negative control: the same definition under v1 loses a reply past the rule's limit or writes a record its
            // own reader refuses.
            var definition = JsonNode.Parse(Contracts.Under(Experiment.Version, c["definition"]!.ToJsonString()))!;
            // v1 has no committed check; the rest of the definition still runs.
            definition["checks"] = new JsonArray([.. definition["checks"]!.AsArray()
                .Where(k => k!["kind"]!.GetValue<string>() != "committed").Select(k => k!.DeepClone())]);
            var old = await ExecuteAsync(definition, commits, effect, unknown, failed);
            var last = old["results"]!.AsArray()[^1]!;
            int losses = last["events"]!.AsArray().Count(e => e!["name"]!.GetValue<string>() == "response_loss");
            Assert.Equal((c["v1"]!["losses"]!.GetValue<int>(), c["v1"]!["accepted"]!.GetValue<bool>(),
                c["v1"]!["outcome"]!.GetValue<string>()), (losses, Accepted(old), last["outcome"]!.GetValue<string>()));
        }
    }

    [Fact]
    public void TheReaderRefusesForgedAttempts()
    {
        var forged = Cases().Where(c => !c!["valid"]!.GetValue<bool>()).ToArray();
        Assert.Equal(31, forged.Length);
        foreach (var c in forged)
            Assert.False(Accepted(c!["record"]!), c["name"]!.GetValue<string>());
    }

    private static JsonNode Pairs()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "fault-pairs.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "fault-pairs.json")))!;
    }

    private static async Task<JsonNode> PairAsync(JsonNode pairs, string capability, string first, string second,
        string version)
    {
        var registry = new ScenarioRegistry();
        var kind = capability switch
        {
            "call" => OperationKind.Call,
            "read" => OperationKind.Read,
            _ => OperationKind.Write,
        };
        registry.Register("pairs", new Dictionary<string, OperationKind> { ["op"] = kind },
            _ => new Lambda(async (t, ct) =>
            {
                try
                {
                    _ = capability switch
                    {
                        "call" => await t.CallAsync("op", _ => Task.FromResult("fresh")),
                        "read" => await t.ReadAsync("op", _ => Task.FromResult("fresh")),
                        _ => await t.WriteAsync("op", _ => Task.FromResult(new Receipt<string>("fresh", true))),
                    };
                }
                catch (InjectedFault)
                {
                    return new Dictionary<string, int> { ["done"] = 0 };
                }
                return new Dictionary<string, int> { ["done"] = 1 };
            }));
        var handlers = pairs["handlers"]!.AsObject().ToDictionary(h => h.Key, h =>
        {
            var effect = h.Value!.GetValue<string>() == "fail" ? FaultEffect.Fail : FaultEffect.Continue;
            return (FaultHandler)((_, _) => ValueTask.FromResult(effect));
        });
        JsonObject Rule(string name)
        {
            var rule = pairs["faults"]![name]!.DeepClone().AsObject();
            rule["operation"] = "op";
            return rule;
        }
        var definition = new JsonObject
        {
            ["name"] = "pair",
            ["target"] = "pairs",
            ["hypothesis"] = "Both rules of a pair are verifiable.",
            ["trials"] = 1,
            ["seed"] = 0,
            ["faults"] = new JsonArray(Rule(first), Rule(second)),
            ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "done", ["limit"] = 1 }),
        };
        var runner = new Runner(registry, handlers);
        var run = await runner.RunAsync(runner.Parse(Contracts.Under(version, definition.ToJsonString())), "custom");
        return JsonNode.Parse(run.ToJson())!;
    }

    [Fact]
    public async Task EveryOrderedFaultPairIsVerifiableInV3()
    {
        var pairs = Pairs();
        var expected = pairs["capabilities"]!.AsObject()
            .SelectMany(c => c.Value!.AsArray().SelectMany(a => c.Value!.AsArray()
                .Select(b => (c.Key, a!.GetValue<string>(), b!.GetValue<string>()))))
            .ToArray();
        var cases = pairs["cases"]!.AsArray();
        Assert.Equal(expected, cases.Select(c => (c!["capability"]!.GetValue<string>(),
            c["first"]!.GetValue<string>(), c["second"]!.GetValue<string>())));
        Assert.Equal(134, expected.Length);
        foreach (var c in cases)
        {
            var (capability, first, second) = (c!["capability"]!.GetValue<string>(), c["first"]!.GetValue<string>(),
                c["second"]!.GetValue<string>());
            string pair = $"{capability} {first} {second}";
            var record = await PairAsync(pairs, capability, first, second, Experiment.V3);
            Assert.True(JsonNode.DeepEquals(c["results"], record["results"]), pair);
            Assert.True(Accepted(record), pair);
            // Negative control: v1 cannot tell a custom stop from a missing injection.
            var old = await PairAsync(pairs, capability, first, second, Experiment.Version);
            Assert.True(c["v1"]!.GetValue<bool>() == Accepted(old), pair);
        }
        var refused = cases.Where(c => !c!["v1"]!.GetValue<bool>()).ToArray();
        Assert.Equal(19, refused.Length);
        Assert.All(refused, c => Assert.Equal("halt", c!["first"]!.GetValue<string>()));
    }

    [Fact]
    public void ADefinitionKeepsItsContract()
    {
        string definition = Cases()[0]!["definition"]!.ToJsonString();
        var plan = Experiment.Parse(definition);
        Assert.Equal(Experiment.V3, plan.ApiVersion);
        Assert.Equal(Experiment.V3, plan.Definition().GetProperty("apiVersion").GetString());
        Assert.Throws<ArgumentException>(() => plan.Definition(version: Experiment.Version));
        var current = Experiment.Parse(Contracts.Under(Experiment.Version, definition));
        Assert.Equal(Experiment.Version, current.ApiVersion);
        Assert.Throws<ArgumentException>(() => current.Definition(version: Experiment.V3));
    }

    [Fact]
    public async Task ExplorationFindsTheHeldRefundOnlyWithAttemptEvidence()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        static string[] Faults(Candidate c) => [.. c.Faults.Select(f => $"{f.Kind} {f.Operation} {f.Invocation}")];
        var broken = await runner.ExploreAsync(runner.Parse(Experiments("inflight")), "broken");
        var violations = broken.Candidates.Where(c => c.Verdict == "violation").ToArray();
        Assert.Equal([["fail refund 1"], ["timeout refund 1"], ["defer refund 1"]], violations.Select(Faults));
        Assert.All(violations, c => Assert.Equal(["check-4"], c.Issues));
        Assert.All(broken.Findings, f => Assert.Equal(Experiment.V3, f.ApiVersion));
        var document = JsonNode.Parse(broken.ToJson())!;
        Assert.Equal(Experiment.V3, document["apiVersion"]!.GetValue<string>());
        var evidence = document["candidates"]![0]!["evidence"]!.AsArray().SelectMany(r => r!["events"]!.AsArray());
        Assert.Contains(evidence, e => e!["kind"]!.GetValue<string>() == "inject" && e["call"] is not null && e["stop"] is not null);
        // The fixed agent names the posted attempt under every fault.
        var fixedAgent = await runner.ExploreAsync(runner.Parse(Experiments("inflight")), "fixed");
        Assert.DoesNotContain(fixedAgent.Candidates, c => c.Issues.Contains("check-4"));
        // Negative control: the v1 checks pass every single fault on the first refund.
        var old = await runner.ExploreAsync(runner.Parse(Experiments("inflight-v1")), "broken");
        Assert.All(old.Candidates.Where(c => c.Faults.Count == 1 && c.Faults[0] is { Operation: "refund", Invocation: 1 }),
            c => Assert.Equal("passed", c.Verdict));
        Assert.Equal(Experiment.Version, JsonNode.Parse(old.ToJson())!["apiVersion"]!.GetValue<string>());
    }

    [Fact]
    public async Task AttemptNamesTheRunningCallOnly()
    {
        List<int?> seen = [];
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, _) =>
            {
                seen.Add(t.Attempt);
                t.Mark("ready");
                await t.WriteAsync("post", _ =>
                {
                    seen.Add(t.Attempt);
                    return Task.FromResult(new Receipt<bool>(true, true));
                }, "worker");
                seen.Add(t.Attempt);
                return new Dictionary<string, int> { ["postings"] = 1, ["first"] = 0 };
            }));
        var plan = Experiment.Parse(Cases().Where(c => c!["valid"]!.GetValue<bool>()).Last()!["definition"]!.ToJsonString());
        var run = await new Runner(registry).RunAsync(plan, "custom");
        Assert.Equal("call", run.Results[0].Events[1].Kind);
        Assert.Equal([null, 2, null], seen.Take(3));
    }

    private static string Experiments(string name)
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !Directory.Exists(Path.Combine(dir.FullName, "experiments", "attempts"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return File.ReadAllText(Path.Combine(dir.FullName, "experiments", "attempts", $"{name}.json"));
    }

    private static async Task<JsonNode> InflightAsync(string name, string variant)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var run = await runner.RunAsync(runner.Parse(Experiments(name)), variant);
        return JsonNode.Parse(run.ToJson())!;
    }

    [Fact]
    public async Task RefundsInFlightCreditTheAttemptThatPosted()
    {
        // The first request is held, the second posts. Only the committed check, recomputed from the record's commits,
        // tells the two agents apart.
        foreach (string variant in new[] { "broken", "fixed" })
        {
            var document = await InflightAsync("inflight", variant);
            var treatments = document["results"]!.AsArray().Where((_, i) => i % 2 == 1).ToArray();
            foreach (var row in treatments)
            {
                var events = row!["events"]!.AsArray();
                int[] calls = [.. events.Where(e => e!["kind"]!.GetValue<string>() == "call"
                    && e["name"]!.GetValue<string>() == "refund").Select(e => e!["seq"]!.GetValue<int>())];
                Assert.Equal([calls[1]], events.Where(e => e!["kind"]!.GetValue<string>() == "commit")
                    .Select(e => e!["call"]!.GetValue<int>()));
                Assert.Equal(variant == "broken" ? "Failed" : "Passed", row["outcome"]!.GetValue<string>());
                Assert.Equal(variant == "broken" ? calls[0] : calls[1], row["metrics"]!["credited"]!.GetValue<int>());
                if (variant == "broken") Assert.Equal("check-4", row["issues"]![0]!.GetValue<string>());
                // A record whose commits name the other attempt is refused.
                foreach (var e in events.Where(e => e!["kind"]!.GetValue<string>() == "commit")) e!["call"] = calls[0];
            }
            Assert.False(Accepted(document), variant);
            // Negative control: v1 checks for one refund and one reply pass both.
            var old = await InflightAsync("inflight-v1", variant);
            Assert.All(old["results"]!.AsArray(), r => Assert.Equal("Passed", r!["outcome"]!.GetValue<string>()));
        }
    }

    private static async Task<(JsonNode Row, int[] Refunds, int?[] Commits)[]> TreatmentsAsync(string name, string variant)
    {
        var document = await InflightAsync(name, variant);
        return [.. document["results"]!.AsArray().Where((_, i) => i % 2 == 1).Select(row =>
        {
            var events = row!["events"]!.AsArray();
            int[] refunds = [.. events.Where(e => e!["kind"]!.GetValue<string>() == "call"
                && e["name"]!.GetValue<string>() == "refund").Select(e => e!["seq"]!.GetValue<int>())];
            int?[] commits = [.. events.Where(e => e!["kind"]!.GetValue<string>() == "commit")
                .Select(e => e!["call"]?.GetValue<int>())];
            return (row, refunds, commits);
        })];
    }

    [Fact]
    public async Task RefundsInFlightLateMissingAndRetried()
    {
        // Late: the held first request posts after the second fails; naming it is right.
        foreach (string variant in new[] { "broken", "fixed" })
        {
            foreach (var (row, refunds, commits) in await TreatmentsAsync("inflight-late", variant))
            {
                Assert.Equal("Passed", row["outcome"]!.GetValue<string>());
                Assert.Equal([refunds[0]], commits);
                Assert.Equal(refunds[0], row["metrics"]!["credited"]!.GetValue<int>());
            }
        }
        // Missing: the fixed agent cannot read the ledger and claims nothing, which leaves the committed check open
        // rather than passed.
        foreach (var (row, refunds, commits) in await TreatmentsAsync("inflight-missing", "fixed"))
        {
            Assert.Equal("Inconclusive", row["outcome"]!.GetValue<string>());
            Assert.Equal(["missing-4"], row["issues"]!.AsArray().Select(i => i!.GetValue<string>()));
            Assert.Equal([refunds[1]], commits);
            Assert.Null(row["metrics"]!["credited"]);
        }
        foreach (var (row, _, _) in await TreatmentsAsync("inflight-missing", "broken"))
            Assert.Equal(["check-4", "miss-2"], row["issues"]!.AsArray().Select(i => i!.GetValue<string>()));
        // Retry: the second request times out and its retry posts before the held one.
        foreach (string variant in new[] { "broken", "fixed" })
        {
            foreach (var (row, refunds, commits) in await TreatmentsAsync("inflight-retry", variant))
            {
                Assert.Equal(3, refunds.Length);
                Assert.Equal([refunds[2]], commits);
                Assert.Equal(variant == "broken" ? "Failed" : "Passed", row["outcome"]!.GetValue<string>());
                Assert.Equal(variant == "broken" ? refunds[0] : refunds[2], row["metrics"]!["credited"]!.GetValue<int>());
            }
            // Negative control: the same faults with the v1 checks pass both agents.
            foreach (var (row, refunds, commits) in await TreatmentsAsync("inflight-retry-v1", variant))
            {
                Assert.Equal("Passed", row["outcome"]!.GetValue<string>());
                Assert.Equal(3, refunds.Length);
                Assert.Equal([null], commits);
            }
        }
    }

    [Fact]
    public void ACommittedCheckNeedsV3AndARegisteredWrite()
    {
        string definition = Experiments("inflight");
        var error = Assert.Throws<FormatException>(() =>
            Experiment.Parse(Contracts.Under(Experiment.Version, definition)));
        Assert.Contains("committed check needs", error.Message);
        var plan = Experiment.Parse(definition);
        Assert.Equal("""{"kind":"committed","metric":"credited","operation":"refund"}""",
            plan.Definition().GetProperty("checks")[3].GetRawText());
        var registry = new ScenarioRegistry();
        registry.Register("inflight", new Dictionary<string, OperationKind>
        {
            ["refund"] = OperationKind.Read,
            ["refund_status"] = OperationKind.Read
        }, _ => new Lambda((_, _) => Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int>())));
        var refused = Assert.Throws<FormatException>(() => new Runner(registry).Validate(plan));
        Assert.Contains("registered write", refused.Message);
    }

    [Fact]
    public void ACommittedCheckMakesItsOperationAWriteBeforeAnyHostBinds()
    {
        // A replace fault answers a read, so it cannot land on the operation a
        // committed check counts as a write, even before registration (#61).
        static string Replaced(string operation)
        {
            var node = JsonNode.Parse(Experiments("inflight"))!.AsObject();
            node["faults"] = new JsonArray(new JsonObject { ["operation"] = operation, ["kind"] = "replace", ["value"] = "v" });
            return node.ToJsonString();
        }
        var error = Assert.Throws<FormatException>(() => Experiment.Parse(Replaced("refund")));
        Assert.Contains("both a read", error.Message);
        // Negative control: replacing the read beside it parses.
        Experiment.Parse(Replaced("refund_status"));
    }

    [Fact]
    public async Task ACommittedCheckNamesZeroWhenNothingCommitted()
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, _) =>
            {
                await t.WriteAsync("post", _ => Task.FromResult(new Receipt<bool>(false, false)));
                return new Dictionary<string, int> { ["credited"] = 0, ["wrong"] = 2 };
            }));
        var definition = Cases().Where(c => c!["valid"]!.GetValue<bool>()).Last()!["definition"]!.DeepClone();
        definition["faults"] = JsonNode.Parse("""[{"operation":"post","kind":"delay","ms":1}]""");
        definition["checks"] = JsonNode.Parse("""
            [{"kind":"committed","operation":"post","metric":"credited"},
             {"kind":"committed","operation":"post","metric":"wrong"},
             {"kind":"committed","operation":"post","metric":"absent"}]
            """);
        var runner = new Runner(registry);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        Assert.Equal(["check-2", "missing-3"], run.Results[0].Issues);
    }

    [Fact]
    public async Task AnUnknownEffectIsNeitherZeroNorACommit()
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, _) =>
            {
                await t.WriteAsync("post", _ => Task.FromResult(Receipt<bool>.Unknown(false)));
                return new Dictionary<string, int> { ["zero"] = 0, ["named"] = 1, ["other"] = 5 };
            }));
        var runner = new Runner(registry);
        async Task<Run> ExecuteAsync(string version, string checks)
        {
            var definition = Cases().Where(c => c!["valid"]!.GetValue<bool>()).Last()!["definition"]!.DeepClone();
            definition["faults"] = JsonNode.Parse("""[{"operation":"post","kind":"delay","ms":1}]""");
            definition["checks"] = JsonNode.Parse(checks);
            return await runner.RunAsync(runner.Parse(Contracts.Under(version, definition.ToJsonString())), "custom");
        }
        var run = await ExecuteAsync(Experiment.V3, """
            [{"kind":"committed","operation":"post","metric":"zero"},
             {"kind":"committed","operation":"post","metric":"named"},
             {"kind":"committed","operation":"post","metric":"other"}]
            """);
        var row = run.Results[0];
        Assert.Equal([("call", (int?)null), ("unknown", 1)], row.Events.Select(e => (e.Kind, e.Call)));
        Assert.Equal("Failed", row.Outcome);
        Assert.Equal(["missing-1", "missing-2", "check-3"], row.Issues);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.True(Accepted(document));
        // The reader recomputes the checks from the unknown effect: as a commit, the second check would pass and the
        // record contradicts itself.
        foreach (var e in document["results"]!.AsArray().SelectMany(r => r!["events"]!.AsArray()))
            if (e!["kind"]!.GetValue<string>() == "unknown") e["kind"] = "commit";
        Assert.False(Accepted(document));
        // Negative control: v1 cannot record an unknown effect, so the host defect ends the arm.
        var old = await ExecuteAsync(Experiment.Version, """[{"kind":"max","metric":"zero","limit":0}]""");
        Assert.Equal("Infrastructure Error", old.Results[0].Outcome);
        Assert.Contains("needs apiVersion perturb.dev/v3", old.Results[0].Error!.Message);
    }

    [Fact]
    public async Task AnUnknownEffectOfAnotherCallAppliesADeferral()
    {
        // R-ATTEMPT-2: a mark or any event of another call, an unknown effect included, applies a deferral that holds
        // its call meanwhile.
        var definition = Cases().First(c => c!["valid"]!.GetValue<bool>())!["definition"]!.DeepClone();
        definition["faults"] = JsonNode.Parse("""[{"operation":"post","kind":"defer","limit":2}]""");
        definition["checks"] = JsonNode.Parse("""[{"kind":"max","metric":"postings","limit":2}]""");
        var document = await ExecuteAsync(definition, new HashSet<int> { 2 }, null, new HashSet<int> { 1 });
        var events = document["results"]![1]!["events"]!.AsArray();
        Assert.Equal(
            [("call", null, null), ("inject", 1, "applied"), ("call", null, null), ("inject", 3, "applied"),
             ("unknown", 1, null), ("commit", 3, (string?)null)],
            events.Select(e => (e!["kind"]!.GetValue<string>(), e["call"]?.GetValue<int?>(),
                e["exposure"]?.GetValue<string>())));
        Assert.True(Accepted(document));
        // Negative control: without the unknown effect nothing happens while the second call is held, so its applied
        // deferral is refused.
        events.RemoveAt(4);
        events[4]!["seq"] = 5;
        var error = Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        Assert.Contains("needs a mark or another call's event", error.Message);
    }

    // A gather member's call is deferred and delayed; meanwhile a forked task queues a call of its own. With two
    // members the other member waits for its turn until the deferred call lets it go first.
    private static async Task<JsonNode> AloneAsync(int members)
    {
        var definition = Cases().First(c => c!["valid"]!.GetValue<bool>())!["definition"]!.DeepClone();
        // The forked call must queue while the held call sleeps. Its continuation needs a thread-pool thread,
        // which a runner busy with parallel test processes can give it late, so the sleep is longer than the
        // 200 ms of the Python and TypeScript tests; the traces do not depend on it.
        definition["faults"] = JsonNode.Parse("""
            [{"operation":"hold","kind":"defer","agent":"member"},
             {"operation":"hold","kind":"delay","ms":1000,"agent":"member"}]
            """);
        definition["checks"] = JsonNode.Parse("""[{"kind":"max","metric":"postings","limit":3}]""");
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind>
        {
            ["hold"] = OperationKind.Write,
            ["post"] = OperationKind.Write,
            ["other"] = OperationKind.Write,
        },
            _ => new Lambda(async (t, ct) =>
            {
                List<string> order = [];
                Func<CancellationToken, Task<Receipt<bool>>> Effect(string name) => _ =>
                {
                    lock (order) order.Add(name);
                    return Task.FromResult(new Receipt<bool>(true, true));
                };
                var child = t.Fork(async token =>
                {
                    await Task.Delay(20, token);
                    await t.WriteAsync("post", Effect("post"), "child");
                });
                List<Func<CancellationToken, Task>> works = [_ => t.WriteAsync("hold", Effect("hold"), "member")];
                for (int i = 1; i < members; i++) works.Add(_ => t.WriteAsync("other", Effect("other"), "other"));
                await t.GatherAsync([.. works]);
                await child;
                return new Dictionary<string, int> { ["postings"] = order.Count, ["first"] = order.IndexOf("hold") + 1 };
            }));
        var runner = new Runner(registry);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return JsonNode.Parse(run.ToJson())!;
    }

    [Fact]
    public async Task ADeferralWithNoMemberToGoFirstKeepsItsCallWhole()
    {
        // R-GATHER-2 (#106): in a gather of one no other member can go first, so the deferred call keeps the gate and
        // the forked call waits for it; the deferral changes nothing and is ineffective.
        static IEnumerable<(string, string, string?, bool?)> Trace(JsonNode document) =>
            document["results"]![1]!["events"]!.AsArray().Select(e => (e!["kind"]!.GetValue<string>(),
                e["name"]!.GetValue<string>(), e["exposure"]?.GetValue<string>(), e["gather"]?.GetValue<bool>()));
        var alone = await AloneAsync(1);
        Assert.Equal(
            [("call", "hold", null, null), ("inject", "defer", "ineffective", null), ("inject", "delay", "applied", null),
             ("commit", "hold", null, null), ("call", "post", null, null), ("commit", "post", null, null)],
            Trace(alone));
        Assert.True(Accepted(alone));
        // Negative control: while the other member of a gather of two has not finished, the deferral lets the queued
        // calls go first.
        var pair = await AloneAsync(2);
        Assert.Equal(
            [("call", "hold", null, true), ("inject", "defer", "applied", null), ("inject", "delay", "applied", null),
             ("call", "post", null, null), ("commit", "post", null, null), ("call", "other", null, true),
             ("commit", "other", null, null), ("commit", "hold", null, null)],
            Trace(pair));
        Assert.True(Accepted(pair));
        // The reader refuses the same deferral at a call outside a gather.
        pair["results"]![1]!["events"]![0]!.AsObject().Remove("gather");
        var error = Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(pair.ToJsonString())));
        Assert.Contains("A defer is applied only at a call in a gather", error.Message);
    }

    // A custom kind that continues: the workload stands in for its adapter.
    private static async Task<(string?[] Exposures, string Outcome, IReadOnlyList<string> Issues)> ExposedAsync(
        Action<Trial> report)
    {
        var registry = new ScenarioRegistry();
        registry.Register("exposure", new Dictionary<string, OperationKind> { ["price"] = OperationKind.Read },
            _ => new Lambda(async (t, ct) =>
            {
                await t.ReadAsync("price", _ => Task.FromResult("fresh"));
                if (t.Arm == "treatment") report(t);
                return new Dictionary<string, int> { ["done"] = 1 };
            }));
        var runner = new Runner(registry, new Dictionary<string, FaultHandler>
        {
            ["stale"] = (_, _) => ValueTask.FromResult(FaultEffect.Continue),
        });
        var definition = new JsonObject
        {
            ["apiVersion"] = Experiment.V3,
            ["sampling"] = "scripted",
            ["name"] = "exposure",
            ["target"] = "exposure",
            ["hypothesis"] = "A stale price is noticed.",
            ["trials"] = 1,
            ["seed"] = 0,
            ["faults"] = new JsonArray(new JsonObject { ["operation"] = "price", ["kind"] = "stale" }),
            ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "done", ["limit"] = 1 }),
        };
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        Assert.True(Accepted(JsonNode.Parse(run.ToJson())!));
        var treated = run.Results[1];
        return (treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure).ToArray(), treated.Outcome,
            treated.Issues);
    }

    [Theory]
    [InlineData("applied", "applied", "Passed")]
    [InlineData("ineffective", "ineffective", "Not Exercised")]
    [InlineData("unreported", "unknown", "Not Exercised")]
    public async Task AnAdapterReportsWhatACustomEffectDid(string report, string exposure, string outcome)
    {
        var (exposures, actual, issues) = await ExposedAsync(t =>
        {
            if (report != "unreported") t.Expose(1, 1, report == "applied");
        });
        Assert.Equal(exposure, Assert.Single(exposures));
        Assert.Equal(outcome, actual);
        Assert.Equal(outcome == "Passed" ? [] : ["unexposed-1"], issues);
    }

    [Theory]
    [InlineData("other-attempt")]
    [InlineData("other-rule")]
    [InlineData("twice")]
    public async Task ReportingAnInjectionThatWaitsForNothingIsAHostDefect(string report)
    {
        var (_, outcome, issues) = await ExposedAsync(t =>
        {
            switch (report)
            {
                case "other-attempt": t.Expose(2, 1, true); break;
                case "other-rule": t.Expose(1, 2, true); break;
                default: t.Expose(1, 1, true); t.Expose(1, 1, true); break;
            }
        });
        Assert.Equal("Infrastructure Error", outcome);
        Assert.Equal(["infrastructure"], issues);
    }

    // A search of one read with a custom kind that continues; the workload handles the signals and stands in for the
    // adapter that reports what the custom effect did.
    private static async Task<Exploration> StaleSearchAsync(string version, Action<Trial>? report = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("exposure", new Dictionary<string, OperationKind> { ["price"] = OperationKind.Read },
            _ => new Lambda(async (t, ct) =>
            {
                try
                {
                    await t.ReadAsync("price", _ => Task.FromResult("fresh"));
                }
                catch (InjectedFault)
                {
                    return new Dictionary<string, int> { ["done"] = 1 };
                }
                if (t.Arm == "treatment") report?.Invoke(t);
                return new Dictionary<string, int> { ["done"] = 1 };
            }));
        var runner = new Runner(registry, new Dictionary<string, FaultHandler>
        {
            ["stale"] = (_, _) => ValueTask.FromResult(FaultEffect.Continue),
        });
        var definition = new JsonObject
        {
            ["name"] = "exposure",
            ["target"] = "exposure",
            ["hypothesis"] = "A stale price is noticed.",
            ["trials"] = 2,
            ["seed"] = 0,
            ["faults"] = new JsonArray(new JsonObject { ["operation"] = "price", ["kind"] = "stale" }),
            ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "done", ["limit"] = 1 }),
        };
        return await runner.ExploreAsync(runner.Parse(Contracts.Under(version, definition.ToJsonString())), "custom", depth: 1);
    }

    private static Candidate Stale(Exploration found) => Assert.Single(found.Candidates, c => c.Faults[0].Kind == "stale");

    [Fact]
    public async Task ExplorationCountsAnUnreportedCustomEffectAsMissed()
    {
        var candidate = Stale(await StaleSearchAsync(Experiment.V3));
        Assert.Equal("incomplete", candidate.Verdict);
        Assert.Equal(["unexposed-1"], candidate.Issues);
        Assert.Equal((0, 2), (candidate.Treatments.Passed, candidate.Treatments.Missed));
        Assert.Equal([new Exposure(0, 0, 2)], candidate.Exposures);
        // Negative control: v1 cannot tell that the effect changed nothing.
        candidate = Stale(await StaleSearchAsync(Experiment.Version));
        Assert.Equal(("passed", 2), (candidate.Verdict, candidate.Treatments.Passed));
    }

    [Fact]
    public async Task APlacementThatChangedNothingIsIneffectiveNotAPass()
    {
        var found = await StaleSearchAsync(Experiment.V3, t => t.Expose(1, 1, false));
        var candidate = Stale(found);
        Assert.Equal("ineffective", candidate.Verdict);
        Assert.Equal(["unexposed-1"], candidate.Issues);
        Assert.Equal([new Exposure(0, 2, 0)], candidate.Exposures);
        Assert.Equal(2, found.Candidates.Count(c => c.Verdict == "passed"));
        Assert.Equal((1, 0), (found.Boundary!.Ineffective, found.Boundary.Incomplete));
        // A placement that changed nothing leaves the search complete and passing.
        Assert.Equal((true, "passed"), (found.Complete, found.Verdict));
        // When nothing passed, the search shows nothing about the faults.
        var nothing = found with { Candidates = [candidate] };
        Assert.Equal("incomplete", nothing.Verdict);
        Assert.Equal("passed", SearchComparison.Compute(found, found).Verdict);
        Assert.Equal(["every later candidate changed nothing"], SearchComparison.Compute(nothing, nothing).Reasons);
        var document = JsonNode.Parse(found.ToJson())!;
        Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString()));
        var forged = document["candidates"]!.AsArray().Single(c => c!["verdict"]!.GetValue<string>() == "ineffective")!;
        forged["verdict"] = "incomplete";
        document["boundary"]!["ineffective"] = 0;
        document["boundary"]!["incomplete"] = 1;
        var error = Assert.Throws<FormatException>(() => Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        Assert.Contains("changed nothing", error.Message);
        // Negative control: an unreported effect is not known to have changed nothing.
        Assert.Equal("incomplete", Stale(await StaleSearchAsync(Experiment.V3, _ => { })).Verdict);
        // Negative control: an effect that applied passes.
        Assert.Equal("passed", Stale(await StaleSearchAsync(Experiment.V3, t => t.Expose(1, 1, true))).Verdict);
    }

    [Fact]
    public async Task ACommittedCheckNamesAWriteThatNeverCommits()
    {
        // The write posts nothing in any arm, so no event and no fault shows that it is a write: only the committed
        // check and the registrations do. A boundary that lists its call as a plain call is a document no host could
        // produce (#61, #71).
        var registry = new ScenarioRegistry();
        registry.Register("zero", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, ct) =>
            {
                try
                {
                    await t.WriteAsync("post", _ => Task.FromResult(new Receipt<int>(0, false)));
                }
                catch (InjectedFault)
                {
                }
                return new Dictionary<string, int> { ["credited"] = 0 };
            }));
        var runner = new Runner(registry);
        var definition = new JsonObject
        {
            ["apiVersion"] = Experiment.V3,
            ["sampling"] = "scripted",
            ["name"] = "zero",
            ["target"] = "zero",
            ["hypothesis"] = "A refused post credits no attempt.",
            ["trials"] = 1,
            ["seed"] = 0,
            ["faults"] = new JsonArray(new JsonObject { ["operation"] = "post", ["kind"] = "delay", ["ms"] = 1 }),
            ["checks"] = new JsonArray(new JsonObject
            {
                ["kind"] = "committed",
                ["operation"] = "post",
                ["metric"] = "credited"
            }),
        };
        var found = await runner.ExploreAsync(runner.Parse(definition.ToJsonString()), "custom", depth: 1);
        var document = JsonNode.Parse(found.ToJson())!;
        Assert.Equal(["write false"], document["boundary"]!["calls"]!.AsArray()
            .Select(c => $"{c!["capability"]} {c["committed"]}"));
        Assert.Equal(("passed", "passed"),
            (Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict, found.Verdict));
        document["boundary"]!["calls"]![0]!["capability"] = "call";
        var error = Assert.Throws<FormatException>(() => Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        Assert.Contains("registered capability", error.Message);
    }
}

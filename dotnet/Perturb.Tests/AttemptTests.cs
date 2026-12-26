using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>perturb.dev/v3alpha1: every injection and commit names the attempt it belongs to.</summary>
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

    // Two writers in one gather; each posting records the attempt that made it.
    private static async Task<JsonNode> ExecuteAsync(JsonNode definition, IReadOnlySet<int> commits, string? effect)
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, ct) =>
            {
                List<int> postings = [];
                async Task Attempt(int n)
                {
                    try
                    {
                        await t.WriteAsync("post", _ =>
                        {
                            if (!commits.Contains(n)) return Task.FromResult(new Receipt<bool>(false, false));
                            lock (postings) postings.Add(t.Attempt!.Value);
                            return Task.FromResult(new Receipt<bool>(true, true));
                        }, "worker");
                    }
                    catch (InjectedFault) { }
                }
                await t.GatherAsync(_ => Attempt(1), _ => Attempt(2));
                return new Dictionary<string, int> { ["postings"] = postings.Count, ["first"] = postings.FirstOrDefault() };
            }));
        Dictionary<string, FaultHandler>? handlers = effect is null ? null : new()
        {
            ["throttle"] = (_, _) => ValueTask.FromResult(effect == "fail" ? FaultEffect.Fail : FaultEffect.Continue)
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
        Assert.Equal(5, valid.Length);
        foreach (var c in valid)
        {
            string name = c!["name"]!.GetValue<string>();
            var commits = c["commits"]!.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            string? effect = c["handler"]?.GetValue<string>();
            var document = await ExecuteAsync(c["definition"]!, commits, effect);
            Assert.Equal(Experiment.V3, document["apiVersion"]!.GetValue<string>());
            Assert.True(JsonNode.DeepEquals(c["record"]!["design"], document["design"]), name);
            Assert.True(JsonNode.DeepEquals(c["record"]!["results"], document["results"]), name);
            Assert.Equal(Experiment.V3, Run.Parse(Encoding.UTF8.GetBytes(c["record"]!.ToJsonString())).ApiVersion);

            // Negative control: the same definition under v1 loses a reply past the rule's limit or writes a record its
            // own reader refuses.
            var definition = c["definition"]!.DeepClone();
            definition["apiVersion"] = Experiment.Version;
            var old = await ExecuteAsync(definition, commits, effect);
            int losses = old["results"]!.AsArray()[^1]!["events"]!.AsArray()
                .Count(e => e!["name"]!.GetValue<string>() == "response_loss");
            Assert.Equal((c["v1"]!["losses"]!.GetValue<int>(), c["v1"]!["accepted"]!.GetValue<bool>()),
                (losses, Accepted(old)));
        }
    }

    [Fact]
    public void TheReaderRefusesForgedAttempts()
    {
        var forged = Cases().Where(c => !c!["valid"]!.GetValue<bool>()).ToArray();
        Assert.Equal(12, forged.Length);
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
            ["apiVersion"] = version,
            ["name"] = "pair",
            ["target"] = "pairs",
            ["hypothesis"] = "Both rules of a pair are verifiable.",
            ["trials"] = 1,
            ["seed"] = 0,
            ["faults"] = new JsonArray(Rule(first), Rule(second)),
            ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "done", ["limit"] = 1 }),
        };
        var runner = new Runner(registry, handlers);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return JsonNode.Parse(run.ToJson())!;
    }

    [Fact]
    public async Task EveryOrderedFaultPairIsVerifiableInV3Alpha1()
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
        var current = Experiment.Parse(definition.Replace(Experiment.V3, Experiment.Version));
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

    [Fact]
    public void ACommittedCheckNeedsV3Alpha1AndARegisteredWrite()
    {
        string definition = Experiments("inflight");
        var error = Assert.Throws<FormatException>(() => Experiment.Parse(definition.Replace(Experiment.V3, Experiment.Version)));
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
}
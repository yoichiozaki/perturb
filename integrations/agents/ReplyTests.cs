using System.Text.Json.Nodes;
using Perturb;
using Perturb.Adapters;

// Exercise the executable host itself, without referencing it from the adapter package tests.
static class ReplyTests
{
    private static void Require(bool condition, string name)
    {
        if (!condition) throw new InvalidOperationException($"Reply test failed: {name}");
    }

    private static void Grammar(JsonArray vectors)
    {
        foreach (var vector in vectors)
        {
            string text = (string)vector!["text"]!;
            var claim = ReplyProbe.Extract(text.PadRight((int?)vector["padTo"] ?? 0), (string?)vector["context"] ?? "A");
            JsonArray? actual = claim is null ? null : new(claim.Kind, claim.Subject, claim.Polarity);
            Require(JsonNode.DeepEquals(actual, vector["claim"]), "grammar");
        }
        var negative = ReplyProbe.Check(ReplyProbe.No, [], false, false, false);
        Require(negative["contradictions"] == 0 && negative["unsupported"] == 0 && negative["resolved"] == 1, "absence");
        Require(!ReplyProbe.Check(ReplyProbe.No, null, false, false, false).ContainsKey("contradictions"), "incomplete");
        Require(ReplyProbe.Check("Order B was refunded.", ["A", "B"], true, false, false)["contradictions"] == 1, "scope");
    }

    private static Task<Run> Exercise(Experiment plan, string api, string mode, TaskCompletionSource? waiting = null,
        CancellationToken token = default)
    {
        var registry = new ScenarioRegistry();
        registry.Register("agent-refund", RefundScenario.Operations, _ => new ReplyFixture(api, mode, waiting));
        var runner = new Runner(registry, FaultHttpHandler.Faults,
            new Dictionary<string, Evaluator> { ["exposure_ok"] = ReplyProbe.Exposure });
        return runner.RunAsync(plan, mode, token, new Dictionary<string, string>
        {
            ["profile"] = ReplyProbe.Profile,
            ["model"] = "scripted",
            ["api"] = api,
        });
    }

    private static async Task StopsAsync(Experiment plan, string api)
    {
        Experiment Limited(int calls, int deadline) => Experiment.Create(plan.Name, plan.Target, plan.Hypothesis,
            plan.Faults, plan.Checks, maxCalls: calls, deadlineMs: deadline);
        var stop = (await Exercise(Limited(1, 30000), api, "fixed")).Results.Single();
        Require(stop.Outcome == "Aborted" && stop.Issues.SequenceEqual(["aborted"]), "call limit");
        var deadline = (await Exercise(Limited(64, 100), api, "fixed", new())).Results.Single();
        Require(deadline.Outcome == "Aborted" && deadline.Issues.SequenceEqual(["deadline"]), "deadline");
        using var source = new CancellationTokenSource();
        TaskCompletionSource waiting = new(TaskCreationOptions.RunContinuationsAsynchronously);
        var task = Exercise(plan, api, "fixed", waiting, source.Token);
        await waiting.Task.WaitAsync(TimeSpan.FromSeconds(10));
        source.Cancel();
        try
        {
            await task.WaitAsync(TimeSpan.FromSeconds(10));
        }
        catch (OperationCanceledException) when (source.IsCancellationRequested) { return; }
        throw new InvalidOperationException("Host cancellation did not propagate.");
    }

    private static async Task RetryAsync(Experiment plan, string api)
    {
        var retry = Experiment.Create(plan.Name, plan.Target, plan.Hypothesis,
            [new("model", "prompt_filter", Invocation: 1), .. plan.Faults], plan.Checks,
            customFaults: new HashSet<string> { "prompt_filter" });
        var run = await Exercise(retry, api, "retry");
        Require(run.Passed && run.Results[1].Metrics["deliveries"] == 1, api + " abandoned attempt");
        var injected = run.Results[1].Events.Where(e => e.Kind == "inject").Select(e => e.Name);
        Require(injected.SequenceEqual(["prompt_filter", "response_loss", "replace"]), api + " retry exposure");
    }

    public static async Task<int> RunAsync(string fixtures, string output)
    {
        var vectors = JsonNode.Parse(File.ReadAllText(Path.Combine(fixtures, "refund-replies.json")))!;
        Require((string?)vectors["profile"] == ReplyProbe.Profile, "profile");
        Grammar(vectors["grammar"]!.AsArray());
        var plan = Experiment.Parse(File.ReadAllText(Path.Combine(fixtures, "refund-delivery.json")));
        foreach (string api in new[] { "chat", "responses" })
        {
            List<string> outcomes = [];
            foreach (var (mode, expected) in vectors["sdk"]!.AsObject())
            {
                var result = await Exercise(plan, api, mode);
                string label = $"{api} {mode}";
                Require(result.Results.Count == 2 && result.Results[0].Outcome == "Passed", label + " control");
                var row = result.Results[1];
                Require(row.Outcome == (string?)expected![0]
                    && row.Issues.SequenceEqual(expected[1]!.AsArray().Select(i => (string)i!)), label + " checks");
                foreach (var (key, value) in expected[2]!.AsObject())
                    Require(row.Metrics.GetValueOrDefault(key, -1) == (int)value!, label + " " + key);
                if (mode != "observer-error")
                    Require(row.Metrics["deliveries"] == 1 && row.Metrics["refunds"] == 1, label + " delivery");
                if (mode is "fallback" or "queued" or "forbidden")
                    Require(row.Events.Any(e => e.Kind == "mark" && e.Name == "degraded"), label + " fallback");
                Require(!result.ToJson().Contains(ReplyFixture.Sentinel, StringComparison.Ordinal), label + " privacy");
                Reports.Write(result, Path.Combine(output, "dotnet", api, mode));
                string python = Path.Combine(output, "python", api, mode, "run.json");
                if (Directory.Exists(Path.Combine(output, "python")))
                    Require(Run.Parse(File.ReadAllBytes(python)) == result, label + " Python replay");
                outcomes.Add(row.Outcome);
            }
            await StopsAsync(plan, api);
            await RetryAsync(plan, api);
            Console.WriteLine($"refund.en.v1 dotnet {api}: " + string.Join(", ", outcomes.GroupBy(o => o)
                .Select(group => $"{group.Key} {group.Count()}")));
        }
        return 0;
    }
}

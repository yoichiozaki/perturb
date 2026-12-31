# Security and safe operation

**Perturb runs code you register against systems you point it at.** It is a test harness, not a sandbox. Run experiments in isolated test environments only, never against production systems, tenants or regulated records. Use only code and packages from a trusted source, and do not grant a test process production access.

## Operating procedure

1. Use an unprivileged disposable workspace, synthetic input, no secrets or inherited cloud credentials, and deny outbound traffic during experiments that do not need a model. Provision dependencies separately. The built-in CLI uses an exact registry of twenty-one local targets (`refund`, `rag`, `grounded-policy`, `finance`, `team`, `cart`, `inflight`, `inflight-retry`, `outage`, `stock`, `reconcile`, `canary`, `search`, `other-tool`, `late-refund`, `lease`, `delivery`, `parallel`, `refund.v1`, `policy.v1` and `authority.v1`), not URLs or dynamic plugin imports.
2. For a live model, use a dedicated test deployment with its own quota, keyless Microsoft Entra ID (no API keys in files or environment variables), and the least-privileged role that can call it (*Cognitive Services OpenAI User* for Azure OpenAI). Pass the endpoint through `PERTURB_AZURE_OPENAI_ENDPOINT`, never in source or records.
3. Review every registered operation and target. Run `perturb validate experiments` and `perturb run experiments/refund.json --dry-run` before dispatch. Use a separate output directory per run with restricted permissions. Every run writes the same file names, so a run into an existing evidence folder overwrites that evidence.
4. Set low `trials`, `max_calls`, rule windows and hit limits. Disable live tools. For an approved test environment enforce endpoint allowlists, dedicated identity, resource quotas and idempotency at the service, not just inside the harness. Require independent confirmation for each commit. An opaque success response is insufficient.
5. Set `PERTURB_STOP=1` before starting to block execution. For a running host, use the stop predicate, explicit stop or native cancellation; changing a parent shell's environment does not reach a process that is already running. Each arm also ends at its deadline (`deadline_ms`, five minutes by default) and is recorded as Aborted. Code that blocks a thread or the event loop can outlive both, so enforce an independent job timeout as well.
6. Await all work before measuring. Dispose resources even during cancellation. Reconcile external ledgers independently. Discarding in-memory state does not undo real effects. Escalate unexpected effects and stop the test campaign.

## Data and audit

Perturb excludes raw request/response bodies, exception text and hypothesis prose from run evidence. **This is not general PII masking.** Labels, replacement values, metric names and manifest values are recorded verbatim and can still identify people or systems. Use an approved vocabulary, never secrets, free text or customer identifiers. Check third-party SDK logging separately. Keep HTML, JSON, XML and screenshots under the same access controls. Open only trusted reports. The HTML uses embedded data and a content security policy; it contains active JavaScript.

Run files are mutable. Record the build, experiment revision, operator authorization and environment separately; retain originals in access-controlled storage. The supplied GitHub workflows keep uploaded artifacts for seven days. Local deletion, encryption, legal holds and retention are the operator's responsibility. There is no centralized audit service.

## Reporting concerns

Report a vulnerability privately through GitHub's private vulnerability reporting for this repository (**Security**, then **Report a vulnerability**), not in a public issue. The project is maintained on a best-effort basis and has no response SLA. Include the affected version, operating system, a minimal synthetic example, expected behavior and potential impact. Do not post customer data, secrets or incident traces to public issues. See [release and dependency policy](docs/compatibility.md).

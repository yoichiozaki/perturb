# Perturb change policy

Follow [AGENTS.md](../AGENTS.md) and [CONTRIBUTING.md](../CONTRIBUTING.md). Use English for project content. Keep the native SDKs independent and semantically equivalent. Exercise both the broken and corrected workflow against one definition. Use the ledger or an independent state probe, not a fluent agent response, to judge effects. Preserve cancellation, arm isolation, strict validation and explicit non-pass outcomes. Do not introduce remote calls into defaults, record private payloads, weaken checks or publish packages. For changes to a protocol boundary, state precisely which real SDK paths and which fixtures ran.

## Working as the Copilot coding agent

An assignment ends with a pull request that implements its issue. Never end a session with only a plan, a question or no change to the code. Where the issue leaves a decision open or seems to contradict itself, choose the reading that keeps the three runtimes equivalent and the exit test meaningful, implement it, and state the decision and its reason under "Decisions" in the pull request description, and in an ADR when the contract changes. If the issue is too large for one session, implement a complete, tested first part and list the rest under "Remaining".

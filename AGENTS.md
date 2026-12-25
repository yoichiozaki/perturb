# Working on Perturb

Read [current status](docs/development-status.md), [roadmap](ROADMAP.md), [contract](spec/contract.md), [ADRs](docs/adr) and [review decisions](docs/reviews/1.0.0.md) before changing behavior. Keep repository text, comments, issues and commits in English.

- Treat Python and C# as equal products. No cross-runtime dependency in a shipped package. Keep vendor SDK imports out of both cores; an adapter may import only the core, the standard library and its own vendor package. `conformance/fitness.py` enforces this.
- Start with the observable business obligation. Reproduce the failure and write a negative control. If the recorded decision can pass without an effect or without an injection, the test is incomplete.
- Change the language-neutral contract, schemas, positive and negative vectors, both native implementations, guides and migration notes together. Review API snapshot differences (`conformance/api.json`) before accepting them. Never regenerate a golden trace or corpus file to hide a change.
- Default to synthetic data, local simulators and the scripted model. Live model runs use only keyless Microsoft Entra ID against the endpoint in `PERTURB_AZURE_OPENAI_ENDPOINT`; never commit an endpoint, key or token. Do not move money, send messages, delete remote state or publish packages.
- Live results come only from `integrations/agents/live.py` on a committed, clean tree. Regenerate the documents' live tables with `integrations/agents/table.py --write`; never edit them by hand, and describe only the model and language cells that exist.
- Run `python scripts/qualify.py` from a virtual environment before committing; it is the same gate CI runs. Use a fresh output folder. Never count an unavailable dependency or an unexecuted platform as passed.
- Record decisions, measurements, open risks, commands and the next acceptance test in the status document and review log at each milestone. An extension is trusted host code, not a sandbox.

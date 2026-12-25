# 0001 — Two native engines, one observable contract

Accepted for the local track. Both language communities need a debugger, native async cancellation, typed extension hooks and an offline package without a second runtime.

| Option | Execution and developer experience | Distribution, cost and consistency |
|---|---|---|
| Independent language-specific designs | Native, fast calls, idiomatic types | Simple installation; incompatible traces and separate experiment maintenance |
| Native engines with a shared JSON specification (chosen) | Direct await, native stack, no IPC, typed records; hook extensions stay local | Pure wheel and managed assembly; duplicated logic, schema, fixtures and differential gates required |
| Rust and bindings | One efficient scheduler; FFI ownership, task cancellation and mixed debugging | Platform binaries, signing and ABI matrix for each extension |
| Central service with SDKs | Consistent decisions but round trips affect timing, cancellation and offline availability | Data boundary, deployment and uptime obligations |
| Protocol sidecar | Flexible languages, independent upgrades; ordering, serialization and streaming cost | Another executable, protocol negotiation, no automatic commit evidence |
| Hybrid local hooks and remote evaluation | Fast hooks, shared analytics, delayed verdict | Two failure domains, retention and rollout coordination |

Revisit if parity drift survives differential checks or measured overhead warrants it. Share declarative data and the report renderer, not an untyped runtime bridge. JSON is the portable subset of YAML; unrestricted YAML and executable predicates are deliberately excluded. The business simulator is not part of the scheduling algorithm.

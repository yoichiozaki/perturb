# Releasing

Nothing has been published. This page records what a first release needs, what has been checked, and which decisions belong to the repository owner. [AGENTS.md](../AGENTS.md) forbids publishing or reserving names from automation, so every step below that touches a registry is a manual step for the owner.

## Package names

Checked on 2026-12-25 against the registries' public JSON APIs:

| Registry | Name | State |
|---|---|---|
| PyPI | `perturb-agents`, the distribution name | No such project (HTTP 404). |
| PyPI | `perturb` | Taken by an unrelated project, version 0.0.3, "Planning ledger for agent-driven development". Its wheel installs a top-level `perturb` package and a `perturb` console script (`perturb = perturb.cli:main`). |
| nuget.org | `Perturb`, `Perturb.Cli`, `Perturb.Extensions.AI` | No such packages (HTTP 404). |

A 404 means only that no package exists today. PyPI can refuse a name that it considers too similar to an existing project, and only an upload holds a name. On nuget.org, an owner can also apply for the ID prefix `Perturb.`, so that only their account can publish IDs that start with it.

## Decision: the Python import name and command

Perturb's wheel installs the import package `perturb` and the command `perturb`, the same names as the unrelated PyPI project above. pip does not detect the clash: installing both into one environment lets the second overwrite the first one's files. The options:

1. **Keep `perturb`.** No change for users of this repository. The clash stays documented, and it matters more if the other project gains users.
2. **Rename before the first upload**, for example to the import package `perturb_agents` and the command `perturb-agents`. No clash. Every Python example, the pytest plugin entry point, the scripts, the API snapshot and the documentation change once. After publication, the same rename is a breaking change that needs a major release ([compatibility](compatibility.md)).

The development notes recommend option 2, because it is cheapest now. The decision is the owner's; nothing in the repository has been renamed.

## Signing and provenance

- **PyPI.** Publish from a GitHub Actions workflow with [Trusted Publishing](https://docs.pypi.org/trusted-publishers/), so that no long-lived token exists. `pypa/gh-action-pypi-publish` then uploads [PEP 740](https://peps.python.org/pep-0740/) attestations by default. They are Sigstore signatures bound to the workflow's identity and logged in Sigstore's public transparency log, so the repository and workflow names become public even while the repository is private.
- **nuget.org.** nuget.org adds a repository signature to every package. Publish with [Trusted Publishing](https://learn.microsoft.com/nuget/nuget-org/trusted-publishing) (`NuGet/login` exchanges the job's OIDC token for an API key that expires after about an hour). An author signature additionally needs a code-signing certificate from a certificate authority that NuGet trusts.
- **GitHub artifact attestations** (`actions/attest-build-provenance`) work on public repositories on every plan. While this repository is private, they need GitHub Enterprise Cloud.

## Checksums

The hosted CI prints the SHA-256 of every package on every system. The wheel is reproducible: run 51798686844 built `perturb_agents-1.0.0-py3-none-any.whl` with the same digest, `aa03fa62…7a6d464b5578338197`, on Windows, Linux and macOS, so anyone can rebuild it and compare. The `.nupkg` files are reproducible with the same .NET SDK: every file in them carries one fixed time, and a Release build in a git checkout writes the checkout's path as `/_/`, so the same commit packs to the same bytes in any folder ([#41](https://github.com/yoichiozaki/perturb/issues/41)). `conformance/reproducible.py` packs the three packages again in a second checkout and requires the bytes the gate packed. Run 53007245467 packed the same `.nupkg` bytes on Linux and macOS and other bytes on Windows, whose SDK image and line ends differ. So publish the NuGet packages that the CI run built on Linux and record their digests with the release, and rebuild on Linux to compare.

## The release workflow

[`.github/workflows/release.yml`](../.github/workflows/release.yml) publishes the packages that a qualification run built, and only the owner starts it, by hand, on the release commit's tag or on `main` while `main` is that commit. It takes the ID of a run of `ci.yml` for that commit and three inputs, `pypi`, `nuget` and `npm`, all false by default. Its four jobs:
- **verify** downloads the run's Linux `checks` artifact. `scripts/release.py` accepts it only when three things hold. The run is the commit's release receipt (`python scripts/cloud.py --receipt --run RUN`): a full run of this commit in which every planned job passed on Windows, Linux and macOS. The artifact holds exactly the five packages of the versions that the commit names. Each package has the SHA-256 that the run's Linux `checks` job printed in its "Package checksums" step. The job then attests the packages' build provenance (`actions/attest-build-provenance`) and passes them on. With every input false, the workflow does this and publishes nothing.
- **pypi** uploads the wheel with `pypa/gh-action-pypi-publish`, which adds PEP 740 attestations.
- **nuget** exchanges the job's OIDC token for a key that lasts about an hour with `NuGet/login`, for the nuget.org profile in the repository variable `NUGET_USER`, and pushes the three packages.
- **npm** publishes the tarball with npm 11 from Node.js 24, with provenance. A prerelease goes to the dist-tag `next`, never `latest`.

Each registry's job runs only when its input is set and verify passed. It waits in the GitHub environment of its own name and may do nothing but request an OIDC token. No token is stored. `scripts/workflows.py` refuses a workflow that starts other than by hand, reads a secret, publishes from verify, or lets a registry's job run without verify, its input or its environment. `scripts/release.py` refuses a missing, extra or changed package, a package of another version and a digest printed outside that step. A run's artifacts last seven days. After that, run the run's Linux `checks` job again and use the run's new attempt.

What the owner sets up once:
1. The environments `pypi`, `nuget` and `npm` in the repository's settings, each with the owner as a required reviewer.
2. A Trusted Publisher for owner `yoichiozaki`, repository `perturb` and workflow `release.yml` on each registry, with the environment of the same name:
   - on PyPI, a pending publisher for the project `perturb-agents`, which the first upload creates;
   - on nuget.org, a trusted publishing policy that may publish new packages;
   - on npm, in the settings of the package `perturb-agents`, allowing `npm publish`. npm attaches a publisher to a package that exists, so the owner publishes the first version by hand: run the workflow with every input false, download its `release` artifact and run `npm publish npm/perturb-agents-<version>.tgz --tag next --access public`.
3. The repository variable `NUGET_USER`, the owner's nuget.org profile name.

## Checklist for the first release

1. Decide the Python import name and command, and apply the rename if chosen.
2. Create the PyPI project and the nuget.org packages from the owner's accounts, and apply for the `Perturb.` prefix.
3. Set up the environments, Trusted Publishers and `NUGET_USER` that [the release workflow](#the-release-workflow) needs, and publish npm's first version by hand.
4. Raise the version in `python/pyproject.toml` and `SDK_VERSION` (`python/perturb/model.py`), which take the form of PEP 440 (`2.0.0rc1` for `2.0.0-rc.1`), in `dotnet/Directory.Build.props`, `Experiment.SdkVersion` (`dotnet/Perturb/Experiment.cs`), `typescript/package.json`, `typescript/package-lock.json` and `SDK_VERSION` (`typescript/src/model.ts`), in the default `<PerturbVersion>` of `samples/dotnet/Inventory.csproj` and `samples/first-agent/FirstAgent.csproj`, and in the install lines of the two quickstarts, `README.md` and `site/content/docs/_index.md`; `conformance/fitness.py` names each one that differs. Refresh `conformance/api.json` with `python conformance/fitness.py --snapshot` and review the exact diff; move the Unreleased section of the [change log](../CHANGELOG.md) under the new version.
5. Run `python scripts/qualify.py` and let the hosted matrix pass on the release commit.
6. Start [the release workflow](#the-release-workflow) on that commit with the run's ID and the registries to publish to. It checks the digests against the "Package checksums" step of the run's Linux `checks` job before it publishes. Afterwards, compare the registries' SHA-256 digests with the same step.

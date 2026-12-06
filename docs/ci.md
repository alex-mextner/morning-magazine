# Repository checks

The Python 3.11/3.13 workflow installs the declared font packages and pinned production dependencies, then runs source integrity, rendering and print-state tests. The manifest is requirements.txt; pyproject.toml keeps compatible consumer ranges.

CodeQL explicitly scans Python. Dependency review compares GitHub dependency metadata using a pinned official action, without checking out PR code or invoking package managers. The unprivileged preview and the trusted base-branch check have different names. CodeQL, dependency review and secret scanning are project-owned active workflows: their ci.known entries and disabled template slots prevent regeneration only.

The duplicate PR Checklist and review-threads workflow slots are disabled through the documented Rig config knobs, following the owner's repository policy. Their generated files and unused helpers are omitted. Native task acceptance and gh ship checks remain active; GitHub still requires review-thread resolution. This intentionally removes those two duplicate status requirements, not build, test, dependency or security checks. Reconcile with rig apply commit --only ci,github, without unrelated machine settings.

Independent review is separate from CI. Its private records must not expose account or host details in published summaries. Deployment also validates the actual printer identity/capabilities and the real TextLint route. Validate-Job does not print a physical sheet.

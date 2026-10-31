# Repository Working Agreement

## Remote push cadence

Remote pushes are release checkpoints, not an autosave mechanism.

- Keep coherent, tested changes as local commits. Do not push after every small edit.
- Default cadence: at most **one normal push per day**, preferably after the 21:00 Asia/Shanghai validation window.
- If no finished, tested batch exists that day, carry it to the **Friday weekly checkpoint** instead of pushing a partial batch.
- Push earlier when accumulated changes reach either **300 changed lines** or **10 files** under `src/`, `scripts/`, `config/`, `deploy/`, `.github/`, or release metadata.
- Urgent exceptions: exposed credentials, a production-down condition, a data-integrity hazard, or an explicit user request to push now.

## Before any remote push

1. Run the relevant tests and consistency checks.
2. Review `git status`; do not mix unrelated runtime reports or user changes into the batch.
3. Use the existing temporary-CI-branch flow from `docs/RELEASING.md` when the protected `main` branch requires a passing `verify`.
4. Create a version tag only when its release gates are met. A routine batched push does not require a new tag.

Never trade, alter service configuration, or restart long-running services merely to satisfy this cadence.

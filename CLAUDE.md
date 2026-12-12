# Claude Code contributor guidance

Read [AGENTS.md](AGENTS.md) before changing this repository. It contains the shared routing,
security, validation, and release requirements. Use [CONTRIBUTING.md](CONTRIBUTING.md) for setup
and [docs/architecture.md](docs/architecture.md) for the system overview.

Keep local settings, private workflows, and unpublished research outside the public repository.
The repository skills below are reviewed contributor documentation; they do not require a private
skill library or a particular model provider.

## Skills that apply here

These reviewed public skills live in `.claude/skills/`:

- `tensor-grep` — product usage and command selection.
- `tensor-grep-build-and-env` — development setup and environment verification.
- `tensor-grep-architecture-contract` — routing and compatibility contracts.
- `tensor-grep-add-language` — language support registration.
- `tensor-grep-validation-and-qa` — testing and reproducible validation.
- `tensor-grep-docs-and-writing` — public documentation maintenance.
- `tensor-grep-security-boundaries` — cache HMACs, key DACLs, confinement, IPC, and transport security.

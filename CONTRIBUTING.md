# Contributing to Nexus Core

Thank you for your interest in contributing to Nexus Core. This document outlines our process for welcoming new contributors.

## Developer Certificate of Origin

All commits to this repository must be signed off under the [Developer Certificate of Origin (DCO)](https://developercertificate.org/) version 1.1.

By signing off your commits, you certify that:

1. The contribution was created in whole or in part by you and you have the right to submit it under the open source license indicated in the file; or
2. The contribution is based upon previous work that, to the best of your knowledge, is covered under an appropriate open source license and you have the right under that license to submit that work with modifications; or
3. The contribution was provided directly to you by some other person who certified (1), (2), or (3) and you have not modified it.
4. You understand and agree that this project and the contribution are public and that a record of the contribution (including all personal information you submit with it, including your sign-off) is maintained indefinitely.

Sign off your commits using the `-s` flag:

```bash
git commit -s -m "feat: add Monte Carlo retirement simulation"
```

This appends a `Signed-off-by: Your Name <your.email@example.com>` line to the commit message.

## How to Contribute

### Reporting Bugs

Open an issue describing:
- What you expected to happen
- What actually happened
- Steps to reproduce
- Your Python version, OS, and nexus-core version

### Suggesting Features

Open an issue with the `enhancement` label. Describe:
- The problem you're trying to solve
- Why existing functionality doesn't address it
- Your proposed solution (if you have one)

### Submitting Pull Requests

1. **Fork** the repository
2. **Create a branch** from `main`: `git checkout -b feat/your-feature`
3. **Write tests** for your changes (we use pytest)
4. **Run the local gate**: `pytest`, `ruff check src/ tests/`,
   `ruff format --check src/ tests/`, and `mypy --strict src/nexus_core/`
5. **Sign off your commits**: `git commit -s -m "feat: your feature"`
6. **Push** to your fork and open a PR

### PR Guidelines

- One logical change per PR
- Include tests for new functionality
- Update documentation if you change behavior
- Follow existing code style (`ruff format`)
- Keep PRs focused — small PRs merge faster than large ones

## Development Setup

```bash
# Clone your fork
git clone https://github.com/YOUR_USERNAME/nexus-core.git
cd nexus-core

# Install dev dependencies
pip install -e ".[dev,serve]"

# Run tests
pytest

# Run linter
ruff check src/ tests/

# Check formatting
ruff format --check src/ tests/

# Type check
mypy --strict src/nexus_core/
```

## Code Style

- **Line length:** 100 chars
- **Formatting:** `ruff format` (Black-compatible)
- **Linting:** `ruff check`
- **Type hints:** Required for all public APIs
- **Docstrings:** Google style, required for all public functions
- **Python:** 3.12+

The CI gate also enforces SPDX headers on Python files, license compliance, and
CodeQL. New public output surfaces must import disclaimer copy from
`src/nexus_core/disclaimers.py`.

## Testing

We use pytest with these markers:
- `unit` — pure unit tests (default)
- `integration` — tests requiring external services
- `slow` — tests taking >5s
- `live` — tests hitting live APIs (skipped in CI)

Run only unit tests: `pytest -m "not integration and not live and not slow"`

## Attribution

When adding a dependency:
1. Check its license in the package's own metadata. GPL-3.0, AGPL-3.0 and SSPL
   packages are not accepted
2. Add it, with its license, to [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)
3. Say where it is used in [docs/attribution.md](docs/attribution.md)
4. Update the [README.md](README.md) "Credits" section if code imports it

Do not copy third-party source code into this repository. If a change is based
on someone else's code, say so in the pull request, with its license.

## Upstream Contributions

If you find a bug or improvement in one of our dependencies (PyPortfolioOpt, edgartools, etc.), we encourage you to contribute upstream first, then pin the new version here.

## License

By contributing, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE).

## Code of Conduct

Please read our [Code of Conduct](CODE_OF_CONDUCT.md) before contributing.

## Getting Help

- **Questions and bugs:** [GitHub Issues](https://github.com/Protocol-Wealth/nexus-core/issues)
- **Security issues:** email security@protocolwealthllc.com (see [SECURITY.md](SECURITY.md))

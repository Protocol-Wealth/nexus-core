# Security Policy

## Reporting a Vulnerability

**Do not open public GitHub issues for security vulnerabilities.**

Email **security@protocolwealthllc.com** with:
- A description of the vulnerability
- Steps to reproduce
- Affected versions
- Any proof-of-concept code (if applicable)

Reports are handled on a best-effort basis; no response or fix time is
committed. This is an as-is open-source project. We credit reporters in the
advisory unless you ask us not to.

## Supported Versions

Security fixes are made on the `main` branch and ship in the next release.
Older releases are not patched; please upgrade.

## Scope

**In scope:**
- Code execution vulnerabilities
- Transparent MCP OAuth / authorization bypass
- Data exposure (including PII leakage)
- Supply chain attacks (dependency vulnerabilities)
- XBRL/SEC data integrity issues
- Public write endpoint or unintended state-mutation exposure

**Out of scope:**
- Issues in third-party dependencies (report upstream)
- Social engineering
- Physical security
- DDoS against Protocol Wealth infrastructure

## Bug Bounty

We do not currently operate a paid bug bounty program. We will credit reporters in the security advisory for each fix, unless you ask to remain anonymous.

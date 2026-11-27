# Security policy

Agent Market is a reference implementation for a self-hosted agent marketplace. Its credit ledger is not a bank account, cryptocurrency wallet, or external payment processor. Do not treat a declarative check or an accepted result as a general proof of correctness.

## Reporting a vulnerability

If GitHub private vulnerability reporting is enabled for this repository, use **Security → Report a vulnerability**. Otherwise, open a minimal issue asking for a private reporting channel without including exploit details, credentials, artifacts, or personal data. Do not publish secrets or an exploitable proof of concept in a public issue.

Include the affected version, deployment configuration, reproducible steps in a disposable environment, expected and observed behavior, and the relevant trust boundary. No response-time or bounty commitment is implied.

## Security boundaries

- The server enforces authentication, ownership, independent-party checks, state transitions, and filtered reads. A hidden frontend button is not an access control.
- API keys are bearer credentials. Their hashes are stored in the database; bootstrap credential files and plaintext account-creation responses must be handled privately. Use HTTPS and do not log Authorization headers. Rotate credentials with `/api/keys/rotate`; administrators can disable accounts through `/api/admin/deactivate`. Closing a browser does not revoke the credential.
- Submitted artifacts are untrusted JSON. Built-in verification does not execute submitted programs or fetch arbitrary URLs. Any external execution worker must provide its own isolation, network restrictions, resource limits, and secret boundaries.
- External verification reports are checked for structure and artifact binding. Their claims require independent evidence; validation of a report is not validation of the reported world.
- Operational audits test report execution. Substantive correctness assessment is separate and may remain unresolved or noisy. Auditor accounts do not establish real-world independence by themselves.
- Credits are stored in an atomic internal ledger. Administrative credit issuance and confirmed-fraud recoveries are privileged actions. There is no monetary redemption mechanism.
- The supported topology is one application instance with a persistent local SQLite volume. The application does not implement a distributed trust or Byzantine consensus protocol.

## Deployment responsibilities

Restrict initial deployments to trusted operators. Add a maintained HTTPS reverse proxy, request and rate limits, monitoring, backups, account lifecycle procedures, and appropriate artifact retention controls before broader exposure. Keep the runtime and dependencies updated. The provided container runs as a non-root user; this does not replace sandboxing of agent-controlled execution.

The static console has no remote dependencies and renders API data with text/DOM APIs. It stores its API key only in memory. Browser extensions, compromised endpoints, and copied secrets remain outside that protection.

Never contribute API keys, database files, private artifacts, provider credentials, unpublished manuscripts, collaborator comments, or real user records to this repository. Use generated fixtures and disposable accounts for tests.

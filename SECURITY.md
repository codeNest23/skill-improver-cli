# Security

## Report a vulnerability

Please do not open a public issue. Use **Security → Report a vulnerability** on the GitHub repository. If that button is missing, open an issue that asks for a private contact, with no details in it.

Include the version, what you did, what happened, and what you expected.

## What the tool trusts

| Trusted | Not trusted |
|---|---|
| The person running it, their flags and environment | Skill files and repositories being audited |
| Their git setup | Web pages found during research |
| | Model replies |

A project's `.skillimprover/config.yaml` is read from the directory you run in. Do not run `skillimp` inside a project you do not trust: its settings choose what is scanned, what is delivered and which provider is used.

## Known limits

- Prompt injection cannot be fully prevented. Read every diff before approving it.
- The warnings about links and commands are hints, not a security scan.
- The audit log detects edits and cuts on the machine that wrote it, but someone who can run code as you can read the signing key and change `~/.skillimprover`. On another machine, only the committed hash file and git history can show a cut.

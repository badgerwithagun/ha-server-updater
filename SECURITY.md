# Security Policy

This integration handles credentials for SSH, WinRM and the OPNsense API (passwords,
private keys, optionally sudo passwords, API keys) and runs privileged commands on
the servers you configure. Security reports are therefore given priority.

## Reporting a vulnerability

Please **don't** post security-relevant details (e.g. ways to escalate privileges,
command injection vectors) in a public issue. Instead:

1. Use a GitHub security advisory for this repository
   ("Security" → "Report a vulnerability"), or
2. If that isn't available, open an issue with minimal details and ask for a private
   way to get in touch

## Scope

Relevant, among others:

- Command/shell injection through configuration values (host, username etc.) or
  values from the target server into the commands run there
- Insecure handling of passwords/private keys (logging, storage)
- Bypassing the sudo restrictions

Out of scope: vulnerabilities in Home Assistant Core itself or in dependencies such as
[asyncssh](https://github.com/ronf/asyncssh) and
[pypsrp](https://github.com/jborean93/pypsrp). Please contact the respective upstream
projects.

# Security policy

## Reporting a vulnerability

Email **support@dealsapi.dev** with "security" in the subject. Please do not open a public issue for a
vulnerability. Include what you found, how to reproduce it, and the impact you expect. We aim to acknowledge within
3 business days and to fix or mitigate confirmed issues as quickly as their severity requires. Please give us a
reasonable time to fix before any disclosure.

In scope: this code, and the hosted service at dealsapi.dev / api.dealsapi.dev used within its terms. Out of scope:
denial-of-service and volume testing against the hosted service, social engineering, and third-party sites.

## What this repository never contains

- **No credentials.** Keys and tokens live outside the repository (environment variables or the operator's OS
  keychain) and are read at run time. The Web Bot Auth private key is refused inside the repository by the code.
- **No stored data.** The deal store, page copies, logs, reports and backups are not published.
- **No personal data.**

Every published snapshot is built from an explicit allowlist with a hard deny list and passes secret scanners
(gitleaks with custom rules, a scan for the operator's own secret values in every encoded form, a personal-data
word scan) before it is pushed; any finding stops the publish.

## Public key

`docs/bot/http-message-signatures-directory.json` is our Web Bot Auth **public** key directory (also served at
`https://dealsapi.dev/.well-known/http-message-signatures-directory`). It is public by design. The private key in
`tests/test_webbotauth.py` is the published RFC 9421 Appendix B.1.4 test key, not ours.

# Security policy

English | [简体中文](SECURITY.zh-CN.md)

Report vulnerabilities in the current 5.x release privately to the repository maintainers. Use the hosting service's private vulnerability reporting feature where available. If you cannot find a private channel, open a public issue requesting one and omit vulnerability details.

Include the affected version or commit, platform, Python and SQLite versions, the smallest sanitized reproduction, expected behavior and impact. Remove credentials, private source, ledgers and identifying paths. Allow time for a coordinated fix before publishing details.

## Operator checklist

- Run trusted commands in a disposable checkout as a non-root user. Worktrees share Git objects, refs and user privileges. Review scripts and formulas before execution.
- Use a separate identity and restricted filesystem permissions for sensitive work. Keep keys, anchors and the ledger outside stage reach. Preserve an independent trusted backup.
- Check the audit status before relying on an event history. Investigate verification failures before attempting repair. Verification covers the event chain and the supplied anchor. It cannot establish the truth of stage output or protect against an attacker controlling all signing material.
- Keep remote evaluation off for private inputs unless the endpoint and data have been approved. Redaction masks standalone 64-character hex values and runs of at least 16 digits in quoted or assignment-like tokens. It can mask checksums and numeric IDs, and miss unquoted numbers in prose, split values and unfamiliar credential formats. Review the [outbound data boundaries](README.md#independent-controls).
- Compare downloaded archive digests with a trusted independent release record. Bundled checksums alone cannot authenticate a release.

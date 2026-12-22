# UC02-B5 — Gmail SMTP credentials

Two Gmail App Passwords are needed. The sender must own both.

1. On the Windows monitoring workstation, open Windows PowerShell 5.1 or PowerShell 7 in the UC02 worktree.
2. If needed, set execution policy only in the current shell. Use the existing SSH host key and authorized management identity for vm-jenkins.
3. Run the provisioning script. Type or paste each credential once at its hidden prompt.

```powershell
Set-Location 'D:\Codex-Workspace\worktrees\uc02-monitoring'
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
& .\lab\monitoring\provision-email.ps1
```

The Alertmanager credential lives at `<runtime>\smtp\alertmanager-password`, under a Windows ACL for the signed-in user and SYSTEM. Compose mounts that single file read-only. The watcher credential goes directly over SSH stdin to the root-owned installer `/usr/local/libexec/uc02-install-smtp-secret` on vm-jenkins. It is stored at `/etc/uc02-watcher/smtp-password` with owner `root:uc02-watcher` and mode `0440`. The provisioning script prints only a confirmation for each path.

To rotate, create replacement App Passwords, end the monitoring session, run the provisioning script, and start a fresh session with `-EnableEmail`. Verify the intended delivery paths, then revoke the replaced credentials in Google Account settings. For an emergency revocation, revoke the specific App Password at Google. End email-enabled sessions before removing their unused runtime files.

Both paths verify STARTTLS against the SMTP server hostname on port 587. The watcher systemd drop-in retains its localhost restriction and adds the IPv4 addresses resolved for the SMTP host during deployment. If Google rotates the addresses, refresh the watcher drop-in with the supplied configuration script and restart only the watcher after ending the current session. The two routes share Gmail as a provider.

Native Alertmanager email uses separately queued FIRING and proof-backed RESOLVED events. It has transport-level deduplication and retry. In the watcher, a durable spool records attempts and the result of explicit SMTP DATA. An ambiguous result is recorded as unknown for operator review and receives no blind retry. SMTP acceptance establishes submission to Gmail. Inbox delivery still requires recipient-side confirmation.

The evaluator also checks the primary Inbox, Alertmanager readiness, and native email request counters. A newly observed failed-only SMTP interval keeps the primary path unhealthy through idle periods and counter resets until a successful SMTP attempt is observed. This samples the transport status and cannot establish the outcome of each message inside a mixed interval.

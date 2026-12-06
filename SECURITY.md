# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's
private reporting instead: open the **Security** tab of this repository and
choose **Report a vulnerability**.

Include what you found, the version or commit, and steps to reproduce it. I
will acknowledge a report within a few days and aim to ship a fix or a
mitigation within 30 days, depending on severity. You will be credited in the
release notes unless you prefer otherwise.

## Supported versions

Only the latest release (and the `main` branch) receives security fixes.

## What this project protects

Door Schedule Sync only rewrites the weekly hours of a door's UniFi Access
*Unlock Schedule*. It never changes access policies, users, credentials or
badge access. Reports about anything that would let an attacker, or a lower
trust party, do more than that are especially welcome, for example:

- bypassing the login, CSRF protection or the optional Cloudflare Access / internal API checks;
- reading the stored UniFi token, Google key or private calendar links;
- making the app write a schedule it should refuse (an access policy's schedule, a non-managed door);
- making the app fetch internal network addresses through a calendar URL (SSRF);
- injection or cross-site scripting in the web UI.

## Deployment guidance

The app speaks plain HTTP. Put it behind an HTTPS reverse proxy (see the
README), keep the data directory private and backed up, and treat backups as
secrets: they can decrypt the stored tokens. Never publish the container port
to the internet directly.

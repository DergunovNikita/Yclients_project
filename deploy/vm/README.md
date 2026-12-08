# Deployment Notes

Production deployment details are intentionally not documented in this public
repository.

This directory contains generic automation templates only. Keep real hosts,
users, SSH settings, service names, schedules and operational runbooks in a
private location such as internal docs, CI/CD secrets or an infrastructure
repository.

`portal-auth.env.example` is a template of the production `.env` keys for the portal (secrets, SMTP, bootstrap admin); append it to the VM's `.env`.

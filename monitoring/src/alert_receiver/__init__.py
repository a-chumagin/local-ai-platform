"""Local Slack-style alert receiver of the stand (spec.md §2, §6.5).

The gateway posts its alerts here as Slack incoming webhooks
(`{"text": ...}`). The receiver prints one structured line per alert to
its log and keeps the last 100 in memory behind `GET /alerts` and
`DELETE /alerts`. It knows nothing about the application.
"""

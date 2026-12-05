# Monthly Summary - December 2026

## Daily Logs

- [05.md](05.md): Telegram webhook secret token; `/verify` expiry, attempt limits, private chats and atomic linking; `/unlink`; one live verification code per user; nothing is published unscreened (classifier fixed, holds on any error); incident uploads are checked and held unless from the author or an admin; `Asset.officialid` nullable; atomic line status write; deleting a spotting hides its photos and withdraws queued uploads; line-chat photos attach only as a reply to the sender's own `/spot`; security review fixes (Sentry scrubbing, lost screening tasks, double Discord post); station equipment fault tracking phase 1a data model: unit details, `Issue`, extended `Report`/`Vote`/`Resolution`, `User.is_blocked`, `ASSET_MODERATOR` and `ASSET_FAULTS` (seeded off), admin; fault rules, write services, hourly sweep and moderator admin actions; "Unlink Telegram account" needs the change permission.

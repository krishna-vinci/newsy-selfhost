# Reader apps and newsletters

## Connect a reader app

Newsy speaks the Google Reader API as FreshRSS does, so use the app's "FreshRSS"
(or "Google Reader compatible") account type: Reeder, NetNewsWire, ReadYou, FeedMe.

1. In Newsy settings, enable the external API. To sync read and starred state or
   manage subscriptions from the app, also enable **write access**.
2. Create an API token (starts with `nsy_`).
3. In the app:
   - Server / API URL: `https://<your-newsy-host>/api/greader`
   - Username: your Newsy username or email
   - Password: the API token

| Setting | Effect |
|---|---|
| External API off | Sign-in and every request is refused (403) |
| Write access off | Reading works; marking, starring and subscribing fail (403) |
| Token revoked or expired, user disabled | 401 |

Folders are Newsy categories. Articles of paused feeds are not listed.

## Newsletters

Add an IMAP inbox under Settings (a dedicated mailbox or folder works best):
server, port (993), username, password (use an app password), folder, category.

- TLS only. The mailbox is opened read-only; nothing is changed or deleted.
- Checked every 15 minutes. The first check imports the last 7 days, at most
  50 messages per check; messages over 2 MB are skipped.
- Each sender becomes its own feed. Deleting the inbox keeps feeds and articles.
- Images in newsletters still load from the sender's servers; 1x1 tracking
  pixels are removed.
- Mail servers on private or local addresses are refused unless the server sets
  `NEWSLETTER_ALLOW_PRIVATE_HOSTS=true`.

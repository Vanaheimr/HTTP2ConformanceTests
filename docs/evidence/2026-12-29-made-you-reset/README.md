# 2026-12-29: MadeYouReset (CVE-2025-8671) against our server

`probe.cs.txt` is a console program that starts `HTTP2Server` in cleartext mode
on a free port and sends it 5000 requests on one connection. Each handler
takes 2 s, and either ends when its token is cancelled or ignores it. Three
modes:

- `none`: nothing but the requests;
- `rst`: each request is followed by the client's own `RST_STREAM`, which is
  Rapid Reset (CVE-2023-44487);
- `wu0`: each request is followed by a `WINDOW_UPDATE` of 0 on its stream, a
  stream error that makes the *server* reset it.

`MAX_CONCURRENT_STREAMS` is 100. The rows are the handlers that ignore their
token.

| mode | Hermod | handlers started | at once | RST_STREAM received | connection |
|---|---|---|---|---|---|
| `none` | `499ab033` | 100 | 100 | 4900 | goes on |
| `none` | `27d18521` | 100 | 100 | 1000 | `ENHANCE_YOUR_CALM` |
| `rst` | both | 20 | 20 | 0 | `ENHANCE_YOUR_CALM` |
| `wu0` | `499ab033` | 5000 | **5000** | 5000 | goes on |
| `wu0` | `27d18521` | 20 | 20 | 20 | `ENHANCE_YOUR_CALM` |

With handlers that obey their token, `wu0` started 5000 as well at `499ab033`,
at most 3 at once.

`27d18521` is the commit of Hermod#553. That `none` ends the connection there
after 1000 refusals is part of it: a refusal counts as a frame without request
progress.

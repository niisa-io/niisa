# Security review of the network path (0.1)

A review of the network path that checks the safe defaults and the trust model as written ([SECURITY.md](../SECURITY.md#the-trust-model)). Written by the agent that built the network path (Claude), against `engine/src/http.rs`, `access.rs`, `sessions.rs` and `hub.rs`. It is a builder's review, not an independent one; an outside review before a hosted or internet-facing deployment is still worth having.

## The defaults

| Default | Where | Test |
|---|---|---|
| HTTP is off unless `--http` is given; the suggested address is 127.0.0.1:8770 | `main.rs`, `http::parse_addr` (a port alone means 127.0.0.1) | `test_http.py` |
| No listener without an access store holding a server admin | `access::http_problem`, checked in `http::start` | `test_http_does_not_start_without_an_admin_or_off_this_machine_without_tls` |
| Off 127.0.0.1 only with TLS | `http::start` refuses any non-loopback address without `--tls-cert`/`--tls-key` | the same test |
| Every request needs a valid token | `http::handle`: the bearer is checked before the session, the body or the call | `test_an_agent_over_http` |
| The Explorer and Niisa Control stay on 127.0.0.1 with their link token | unchanged (`ui.rs`, `--ui-bind` for containers) | existing Explorer tests |

## Threats and what stops them

| Threat | What stops it | Test |
|---|---|---|
| A caller with no token, or a wrong, revoked or expired one | Bare 401 with `WWW-Authenticate`; the reason goes only to the log. The store is read again on every request, so a revoke or expiry takes effect on the next one | `test_an_agent_over_http`, `test_a_session_acts_for_its_tokens_principal_within_its_limits` |
| A stolen store or log reveals tokens | The store keeps a SHA-256 hash of each 256-bit token (no salt needed at that entropy), an id and metadata. `access/` is 0700, token files 0600. Neither the token nor the `Authorization` header is logged | `test_token_commands_keep_only_the_hash`; the log check in `test_an_agent_over_http` |
| A token seen in the process list | `niisa connect --token` shows it to other users of the machine; `--token-file` and `NIISA_TOKEN` do not, and the usage text and docs say so. `niisa init` writes the first token to a 0600 file | (documented) |
| Taking over another agent's session | Session ids are 128 random bits from `/dev/urandom` (refused if it cannot be read), and a session answers only with the token that started it (404 otherwise) | `test_an_agent_over_http` |
| Signing commits with another name | An HTTP session's principal is its token's; initialize's `_meta` is ignored for HTTP sessions | `test_an_agent_over_http` (`_meta` names `boss`, the commit says `fc`) |
| Doing more than a principal may | Every tool has an access class; the hub checks it on every call and on each call in a batch (refused whole), sandboxes are their owner's, commits are checked again, models and cubes one cannot read answer as missing. Admin tools are offered only to server admins | `test_rights.py`, `test_rights_parity.py`, `test_tokens.py` |
| A web page calling a local server (including by DNS rebinding) | Any request with an `Origin` header is refused (403) unless `--http-allow-origin` names that origin; a page also has no token | `test_an_agent_over_http` |
| Request smuggling behind a proxy | Chunked bodies are refused (411); a second `Content-Length`, `Transfer-Encoding`, `Authorization`, `Mcp-Session-Id` or `Host` header is refused (400) | `test_an_agent_over_http` |
| Exhausting memory or threads | The token is checked from the headers before any body is read, and the body is read as it arrives (never allocated from what `Content-Length` claims). Caps: 16 KB and 30 s for the head, 64 MB body, 256 connections, 1,000 sessions (idle ones closed after an hour), a rate per token (`--http-rate`, default 3000 a minute, 429 beyond), and each call's work budget | `test_an_agent_over_http` (60 MB claimed without a token: 401 at once), `test_a_token_has_so_many_requests_a_minute` |
| Weak TLS | rustls (memory safe) with ring; TLS 1.2 and 1.3 with rustls's safe defaults; certificate and key from PEM files | `test_tls_from_certificate_files` |
| Changes nobody can trace | Every commit records its principal and token id (`about.by`); every access change is appended to `access/log.jsonl` with who, when, before and after | `test_tokens.py`, `test_author.py` |

Found and fixed during the review: the body was read before the token was checked (a client with no token could have made the server allocate about 16 GB), duplicate framing headers were accepted, and a head could trickle in without a deadline.

## Known limits of 0.1

- **On the open internet, put a reverse proxy in front** (nginx, Caddy). Niisa caps connections at 256 and gives each request's head 30 s, but a client with no token can still hold connections open up to that cap; per-address limits and connection timeouts belong in the proxy. Run niisa on 127.0.0.1 behind it.
- **The local socket trusts the operating-system user.** It is 0600, so only the user who runs the server can connect, and that user can read the model files anyway. A socket session acts for that user, or for the name `niisa connect --principal` gives: principals there keep cooperating agents apart and record who did what; they do not stop a hostile process running as that user. Give such an agent its own machine or container and an HTTP token.
- **No sign-in (OAuth) and no client certificates**: bearer tokens only.
- **Rights stop at cubes.** There are no element or cell rights; a total one can read may sum inputs one cannot.
- **A new certificate takes a restart** (`niisa restart`).
- **Files are not encrypted at rest**, and commits carry no tamper evidence.

# Discord REST test service

`Rest` owns the messages, incoming webhooks, configured bot identities, quotas and request history. It accepts a clock function and does no network I/O. The three adapters share the byte parser and the same synchronous transaction. Gates, sleeps and socket operations happen outside the lock. Each request has one place in the history even when its reply never arrives.

```python
from fakes.http import AGENT, Bucket, FakeSession, Rest

async def send():
    with Rest() as api:
        api.webhook(1, "hook", channel=2)
        api.limits.bind(Bucket("write", 2, 0.5), ("POST", "/webhooks/1/hook"))
        async with FakeSession(api, headers={"User-Agent": AGENT}) as session:
            async with session.request("POST", "/webhooks/1/hook?wait=true", json={"content": "hello"}) as reply:
                assert reply.status == 200
                assert (await reply.json())["channel_id"] == "2"
```

* `async with server(api) as base` binds 127.0.0.1 on an OS-assigned port. It patches discord.py's process-wide `Route.BASE` until cleanup. Use `patch_route=False` for independent URLs. Run blocking clients on a worker thread.
* `FakeSyncSession(api)` uses the optional requests library to prepare requests and construct real Response objects. Its send method never opens a socket. `FakeSession` implements the async request context used by discord.py.
* `api.mount(handler, ('POST', r'/interactions/[^/]+/[^/]+/callback'))` delegates to `handler.handle(method, path, query, body, now)` or the same signature named `request`. It returns a status, headers and JSON value. The first matching mount wins. Paths exclude the API prefix. The query is a multidict on the wire. File bytes are in `api.requests[-1].files`. Use `auth=True` for bot routes and `interaction=True` for interaction-token webhook routes. Mount ordinary command registration separately, subject to global limits.
* `api.requests` records the input, IP, time, plan and status. `api.replies` groups channel sends by bot. Use `api.expect(401, 404)` for intentional client errors. Unexpected 4xx responses other than quota replies, unused plans and unmet expectations fail clean context exits. A direct rules user can call `assert_clean()`.
* Queue `Fault(502, after=True)` in `api.plans` to lose confirmation of a completed operation. A status, a response triple (use bytes for raw text), an exception, `drop`, `reset`, `hang` or `html` normally replaces the operation. `after=True` runs it first, even if it fails. `type` and `json` corrupt a real reply. Use `delay`, `body_delay` in seconds or an Event `gate` to reorder replies. Cancel a hanging async request. A hanging sync request waits for timeout or session close. The socket adapter requests a reset with SO_LINGER. The exception observed depends on the OS and client retries.

## Evidence by rule

The source key and section identify the short quotation in each row. The 48 rows cover the REST surface in this suite. Counts overlap across methods. There are 14 TLC rows, 36 conformance rows, 16 schema rows, 22 fuzz rows and 12 unchecked groups. **TLC** means an action or property in Rest.tla. **Conformance** means full graph replay for the modeled part of a row and executable examples for its other cases. **Schema** checks required fields, nullable values and types against the shared field tables or the small response structures checked here. **Fuzz** refers to the generated properties below. Each row has one ID even when several methods apply. D rows are harness contracts. N rows list limits to coverage.

| ID | Page and section | Short quote | Observable behavior | Checks |
|---|---|---|---|---|
| R1 | Rates, introduction | “top-level resources” | Method and path can share a bucket hash. Partition usage by principal and channel, guild, webhook ID or ID with token. The hash excludes that resource. | TLC, conformance, fuzz |
| R2 | Rates, Header Format | “Epoch time” | Optional limit, remaining, reset in Unix seconds, reset-after in seconds with millisecond precision and bucket. Success consumes capacity. Expiry reopens it. | TLC, conformance, fuzz |
| R3 | Rates, Exceeding A Rate Limit | “retry_after” | HTTP 429, message, float seconds, global boolean and optional integer code. Retry-After in seconds. Scope user, shared or global only on 429. Only global sets Global. Shared can have remaining capacity and a separate deadline. | TLC, conformance, schema, fuzz |
| R4 | Rates, Global Rate Limit | “50 requests per second” | One global budget per bot across routes, per IP without Authorization. Interaction callbacks and marked followups are exempt. | TLC, conformance, fuzz |
| R5 | Rates, Invalid Request Limit | “10,000 per 10 minutes” | Count 401, 403, user and global 429 by IP. A temporary restriction affects subsequent requests. | TLC, conformance |
| R6 | Rates, Invalid Request Limit | “not counted” | Shared 429 does not increment the invalid count. Other statuses such as 400 and 404 stay out of this counter. | TLC, conformance |
| A1 | Reference, API Versioning | “400 Bad Request” | Versioned or default API path. Accept v6–10, including deprecated versions. Discontinued v3–5 fail with 400. | conformance |
| A2 | Reference, Authentication | “Authorization” | Protected routes require Bot and a configured identity. Missing and unknown credentials return 401. | TLC, conformance |
| A3 | Reference, User Agent | “DiscordBot” | Require URL, comma and version inside parentheses. Allow trailing client metadata. Missing or malformed agents may be blocked. | conformance |
| A4 | Reference, Content Type | “application/json” | Decode UTF-8 JSON, URL-encoded forms or multipart for requests with bodies. Reject invalid types with 50035. | conformance, fuzz |
| A5 | Reference, Boolean Query Strings | “True” | Accept True, true, 1 and False, false, 0 for wait and with_components. Reject other spellings. | conformance, fuzz |
| A6 | Reference, Snowflakes and ISO8601 | “64 bits” | IDs are unsigned decimal strings. High 42 bits record milliseconds since 2015. New messages have distinct IDs and UTC creation times. | conformance, schema, fuzz |
| A7 | Reference, Error Messages | “Invalid Form Body” | Validation errors contain 50035, message and nested field or index errors with code and message at each leaf. | conformance, schema, fuzz |
| A8 | Codes, HTTP and JSON | “Method not allowed” | 200 for success with JSON, empty 204, 400 invalid input, 401 unauthenticated, 403 forbidden, 404 missing, 405 wrong method on known resources, 429 limited and scripted 5xx. JSON errors carry a numeric code and string message. | TLC, conformance, schema, fuzz |
| L1 | User, Get Current User | “requester's account” | GET /users/@me returns the authenticated bot user. Distinct configured tokens can select different users. | conformance, schema |
| L2 | Application, Get Current Application | “requesting bot user” | GET /applications/@me returns the bot's application, also available on the configured legacy alias. | conformance, schema |
| L3 | Gateway, Get Gateway | “WSS URL” | GET /gateway returns a URL without requiring credentials. The default host is deliberately non-routable. | conformance, schema |
| L4 | Gateway, Get Gateway Bot and Session Start Limit | “Number of milliseconds” | A bot token is required. Return URL, shard recommendation and integer total, remaining, reset_after in ms and max_concurrency per five seconds. The fixture supplies the snapshot. | conformance, schema |
| W1 | Webhook, Get, Modify and Delete Webhook with Token | “returns no user” | Incoming webhook metadata supports GET, PATCH and DELETE. A token needs no Authorization, hides the creator and cannot move a hook. Delete is permanent and returns 204. | TLC, conformance, schema |
| W2 | Webhook, Execute Webhook | “defaults to false” | A send with wait returns the message and 200. Otherwise 204 has no body. Files force wait. Quiet sends can be lost by choice. | TLC, conformance, schema, fuzz |
| W3 | Webhook, Execute Webhook | “automatically be unarchived” | thread_id selects and reopens a thread. Forum and media fixtures require either an ID or a new thread name. Codes 220001–3 distinguish missing, conflicting and misplaced thread parameters. | conformance, fuzz |
| W4 | Codes, JSON | “Unknown webhook” | Unknown or deleted hooks give 404 with 10015. A bad token gives 401 with 50027 by default. | TLC, conformance, fuzz |
| W5 | Webhook, Get, Edit and Delete Webhook Message | “same token” | GET and PATCH return the selected hook's message in the requested channel or thread. DELETE gives empty 204. An unknown target gives 404 with 10008. | TLC, conformance, schema, fuzz |
| M1 | Message, Create Message and Webhook, Execute Webhook | “2000 characters” | Channel and webhook sends require content or supported media. Empty sends use 50006. Channel creates enforce 25 MiB per request. Webhook ID and author reflect the source. | TLC, conformance, schema, fuzz |
| M2 | Message, Edit Message and Delete Message | “original message author” | The author can edit and delete. Another bot without moderation rights receives 403. Edits set an ISO8601 time. | conformance, schema, fuzz |
| M3 | Message, Create Message | “enforce_nonce” | String or integer nonce up to 25 characters. Reusing a recent nonce for the same author with enforcement returns the prior message. | conformance, fuzz |
| M4 | Message, Allowed Mentions | “max 100” | Parse visible users, roles and everyone by default. Respect explicit lists, reject overlap with parse and recompute on content edit. | conformance, schema |
| M5 | Message, Embed Limits | “6000 characters” | At most 10 embeds and 25 fields each. Trim and check title, description, field names and values, author and footer plus the aggregate. Force rich type and strip server-set media metadata. | conformance, schema |
| M6 | Message, Message Flags and Edit Message | “SUPPRESS_EMBEDS” | Suppress embeds on serialization and restore on clearing the flag. Reject ordinary content combined with components v2 and invalid create bits. Poll edits fail. | conformance, fuzz |
| F1 | Reference, Uploading Files | “files[n]” | Form fields or payload_json and uniquely indexed file parts with Content-Disposition and filename. Preserve file bytes and associate placeholder IDs. | conformance, fuzz |
| F2 | Reference, Uploading Files and Codes, JSON | “20 MiB” | Default per-file limit and at most ten attachments. Return 50045 or 30015 on overflow. | conformance |
| F3 | Message, Attachment Request Structure and Reference, Editing Message Attachments | “is_spoiler” | Keep only listed old attachments, resolve new file IDs, update descriptions and spoiler flags. Validate returned attachment metadata. | conformance, schema, fuzz |
| D1 | Codes, HTTP | “502” | Script failure, reset or disconnect before or after work. A completed send persists despite a lost reply. | TLC, conformance, fuzz |
| D2 | Reference, Consistency | “any order” | Hold replies, hang until cancellation, delay bodies, corrupt JSON or content type and serve an HTML restriction. | conformance |
| D3 | Test contract | — | Unexpected requests fail cleanup unless explicitly expected. | conformance, fuzz |
| D4 | Test contract | — | Mount synchronous handlers on any adapter and pass their status, headers and body through the quota layer. | conformance, fuzz |
| N1 | Rates, introduction and Invalid Request Limit | “inaccurate” | Emoji quotas, sanctions on repeated webhook 404s, app-specific grants and account revocation are outside the fixture. No general thresholds are specified. | not checked |
| N2 | Reference, Authentication and Encryption | “Bearer” | OAuth scopes, Basic credentials and TLS negotiation require a different identity or transport fixture. The server is local HTTP. | not checked |
| N3 | Reference, API Versioning and Array Query Strings | “multiple instances” | Historical payload formats, undocumented future versions and endpoint-specific arrays are outside v10 examples. Repeated keys remain available to mounts. | not checked |
| N4 | Reference, Consistency and Image Formatting | “eventually consistent” | No replica convergence, CDN signing, rendering, automatic image transformations or platform-specific ordering. | not checked |
| N5 | Gateway, Identifying and Sharding | “1000 IDENTIFY” | Session starts, large-bot entitlements, revocation and shard allocation depend on Gateway state. HTTP exposes configurable metadata only. | not checked |
| N6 | User, Get Current User and Application, Edit Current Application | “identify” | Scope-dependent fields, profile and application edits, guild membership, connections and install flows are unrelated to bot login. | not checked |
| N7 | Webhook, Create Webhook and Get Guild Webhooks | “MANAGE_WEBHOOKS” | The fixture seeds incoming hooks. Creation restrictions, listing, permission resolution, audit reasons, follower hooks, avatar hashing, Slack and GitHub compatibility routes and gateway events are outside this service. | not checked |
| N8 | Webhook, Execute Webhook | “with_components” | Component internals, interaction token rules, forum tags, thread membership and avatar URL resolution require other resources. Only basic component gating and thread selection are local. | not checked |
| N9 | Message, Create Message and Message Reference | “SEND_MESSAGES” | Guild permissions, intent redaction, replies, forwards, voice messages, stickers, shared themes, poll structure, sanitization and gateway delivery require richer state. | not checked |
| N10 | Message, Allowed Mentions and Embed Object | “push notification” | No notification side effects, markdown parser, component mentions, link previews, URL deduplication, file rendering, media scans or attachment expiry. | not checked |
| N11 | Message, Get Channel Messages and Bulk Delete Messages | “newest to oldest” | No history pages, search, bulk delete, crossposts, pins or reactions. Single-message operations are the surface under test. | not checked |
| N12 | Codes, HTTP and JSON | “304” | Cache validators, create-only status 201 and error codes for unrelated resources require other routes. The fake implements the errors listed above. | not checked |

## Undocumented choices and fixtures

The source pages give examples of headers and errors. They do not fix every policy below. Inject a handler or a response triple for other behaviors.

* No per-route quota is presumed. `Limits.bind` takes concrete bucket names, ceilings, windows and optional shared ceilings. The last matching binding wins. A binding can group multiple methods. The default fixed window starts on first use. `aligned=True` aligns it to multiples of its length since the Unix epoch. The global check charges before the route check. The route check precedes the shared check. `charge_shared=False` preserves the individual balance on shared denial. `with_token=False` keys all webhook requests by ID alone.
* `global_limit` defaults to 50 per second. `global_until` forces a global block through a Unix timestamp. `invalid_limit` and `invalid_seconds` default to 10000 and 600. The open-left rolling interval blocks subsequent requests until the count drops below the limit. A blocked request does not extend it. `restricted` supplies the restriction response, default HTML 429. Discord gives no duration for the restriction.
* `headers=False` omits bucket headers. `via` defaults to `1.1 google`, which the library uses to classify a limit. None omits it. None of the eight pages specifies Via. `code` optionally adds an integer to the JSON 429. `rounding` accepts Decimal rounding modes. Defaults round positive deltas and epoch timestamps up to the next millisecond and Retry-After up to integer seconds. Reset comparisons use the unrounded deadline.
* `agent='strict'` chooses a 403 with 40333 on invalid agents. `'allow'` accepts them. `default_version=10` is a fixture choice because the retrieved Markdown has no default marker. `legacy_application=False` disables the OAuth2 alias used by older clients. `bots` maps synthetic token strings to IDs. The default is bot → 1. A configured bot uses the same ID for its application. `gateway`, `shards` and `session_start` are fixtures. A loop clock below Discord's epoch gets `clock_epoch` seconds added for REST timestamps. By default this offset is 1700000000. Mounted handlers receive the original clock.
* `bad_token_status=401` chooses the HTTP mapping for 50027. `require_thread=False` allows fetching a known thread message without its thread ID. `save_quiet=False` simulates a silent delivery loss. `nonce_seconds=180` chooses a duration for the unspecified few minutes of nonce reuse. `file_size` selects a per-file allowance. Error wording, precedence between multiple bad fields and the inner validation code are illustrative. Use scripted replies for other combinations.
* TLS failures, TCP timing, delays and response loss are transport scenarios. The docs do not specify the order or frequency of those faults. Only the explicitly selected plan applies. Scripted replies bypass normal validation and counting unless the underlying request runs first.

## Formal checks

`Rest.tla` has two independent initial states. Each projection admits every input in its alphabet in every state, including bad credentials, empty sends, retries, edits after deletion and requests during restrictions.

* The quota projection counts one principal at one IP. Two aliases on channel A distinguish a route from a bucket. Channel B has the same hash but its own capacity and a shared sublimit. Two uses per two ticks distinguish available, last and exhausted. Three global requests per tick let the individual limit fail first. Two invalid replies in two ticks distinguish a new, aging, expired or blocking error. Tick advances time even when blocked.
* The webhook projection retains a live bit and the latest target, absent, sent or edited. Older IDs are outside this input alphabet. Each request advances a second to decouple global limits. A failed confirmation after execution replaces any underlying reply. The graph checks that an already deleted webhook stays deleted.
* Safety covers scope versus 429 (`Limited`), interaction exemption (`Exempt`), counted denials (`Invalid`), quiet sends (`Quiet`) and pre-delivery loss (`Before`). Weak fairness only requires quota time to advance. `Refill` requires global exhaustion eventually to clear. No retry or eventual delivery is assumed.
* TLC generated 7,595 states, 1,062 distinct, at depth 9 in 2 seconds. The graph includes 7,593 edges, with loops. All 17 inputs occur. The dump retains the last operation and output, so rejected operations remain distinguishable. The replay starts at both initial states, takes a concrete representative of each reachable state and compares every outgoing input and successor. Independent input enumeration rejects extra or missing model actions. It checks status, projected response, headers, counters, timers, invalid ages, target and hook state. This is bounded deterministic conformance. Larger histories, different principals and arbitrary timestamps are outside the proof.

| Fault | Change | Failed property | Distinct states | Runner seconds |
|---|---|---|---:|---:|
| 1 | Report 200 for a user limit | Limited | 136 | 6 |
| 2 | Charge an interaction | Exempt | 82 | 6 |
| 3 | Forget a 401 | Invalid | 56 | 6 |
| 4 | Return a message for a quiet send | Quiet | 48 | 6 |
| 5 | Freeze global consumption across ticks | Refill | 903 | 6 |
| 6 | Deliver before a simulated pre-delivery failure | Before | 29 | 6 |

## Generated cases and mutations

Each property has a deterministic short profile of 12 examples and a long profile of 200. Counts below are passing long-profile examples. Hypothesis rejects some draws during generation. Counts exclude these draws.

| Property | Comparison | Cases |
|---|---|---:|
| fractional_windows | Microsecond inputs, decimal reset times and boundary reopening | 200 |
| history | Stateful histories of sends, edits, reads, bad tokens and deletes against an independent message map | 200 |
| random_fields | Malformed fields fail without committing a message or return a valid payload | 200 |
| bad_wire | Malformed JSON, MIME bodies and unknown paths produce client errors | 200 |
| wire_parity | All three transports agree on multipart bytes, headers, messages and denials | 200 |
| concurrent_sessions | Concurrent clients consume exactly one shared budget across path variants | 200 |
| webhook_client | Real Webhook uploads, edits and deletes in threads over memory and sockets | 200 |
| sync_client | Real SyncWebhook uploads, edits and deletes in threads | 200 |
| http_client | Real HTTPClient retries a 502 with a nonce across fractional windows | 200 |
| real_clock | Live timestamps and reset decisions agree with observed arrival times | 200 |

`mutate.py` runs the original test for each target, then loads one source change at a time into a fresh Python module. It checks the evidence for each implemented rule group. It leaves the source tree unchanged. All 78 selected mutations were killed and none survived. A killed mutant means the targeted check fails. This measures detection of selected errors, not arbitrary defects.

## Client findings

The Python 3.14 root suite has 499 passing tests and five expected failures. Four strict expected failures belong to HTTP. Python 3.8.10 has 34 passing HTTP tests and those same four expected failures. The real client tests isolate the documented User-Agent format by using explicit headers or the permissive fixture policy in unrelated scenarios.

| Test | Observation |
|---|---|
| test_http_user_agent | HTTPClient separates URL and version with a space. The reference includes a comma. |
| test_webhook_user_agent | Webhook sends no DiscordBot identifier by default. |
| test_sync_user_agent | SyncWebhook also relies on its session's generic agent. |
| test_sync_exhausted | A requests error response is false in a boolean context. After five 503 replies SyncWebhook raises RuntimeError instead of DiscordServerError. |

## Running the checks

Run these commands from the repository root on a supported Python with the voice and test extras and optional requests installed.

```sh
python -m pytest tests/test_fakes_http*.py
FAKES_HTTP_LONG=1 python -m pytest tests/test_fakes_http_fuzz.py --hypothesis-show-statistics
python specs/fakes-http/mutate.py
```

The sync examples skip if requests is absent. Tests with real library clients use strict xfails for the User-Agent format in HTTPClient, missing DiscordBot identification in Webhook and SyncWebhook, and the RuntimeError after five sync server errors. The fake does not patch library behavior.

From `specs/fakes-http`, use the audit's external TLC runner and a scratch directory. The second graph command generates the six negative configurations in scratch and passes them to the runner together.

```sh
python "$TLC_RUNNER" --heap 512m -dump dot,actionlabels "$SCRATCH/rest.dot" -config Rest.cfg Rest.tla
python graph.py "$SCRATCH/rest.dot"
python graph.py "$TLC_RUNNER" "$SCRATCH/mutants"
git diff -- graph.json
```

## Documentation snapshots

Retrieved 2026-12-30. SHA-256 covers the downloaded Markdown bytes.

| Key | Page | SHA-256 |
|---|---|---|
| Rates | [rate-limits.md](https://docs.discord.com/developers/topics/rate-limits.md) | 2b096a92697340ff73e513208dc4fd931c8e4874bd2350317b6e371ab37e11e1 |
| Reference | [reference.md](https://docs.discord.com/developers/reference.md) | b23f32afb8845839d574390451820d5bdf185699fd2262c006ca40bff84e97ac |
| Codes | [opcodes-and-status-codes.md](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md) | 24486ec8a97af32d8b90364c4798ad3d8166e7afe83f3c34f2cf95ab58629acb |
| Webhook | [webhook.md](https://docs.discord.com/developers/resources/webhook.md) | 2e22a677824f0f1be935c98a9123d9d8ef768ad71153917639bcf29cd371ecfc |
| Gateway | [gateway.md](https://docs.discord.com/developers/events/gateway.md) | ee75f338c0efe1a169eeb0dc8529702064e749b55b285216cb8bc4047e202888 |
| User | [user.md](https://docs.discord.com/developers/resources/user.md) | 4b772c07abbab97406d9dcfe83cca18b3b591eb3cadeb9fce6b4c97ae6ad07ac |
| Application | [application.md](https://docs.discord.com/developers/resources/application.md) | d82459bd061fd3a5c74132144dd516dfa53bf6c695a0414febfc21d5eb5d5ecf |
| Message | [message.md](https://docs.discord.com/developers/resources/message.md) | 2b6d151ae653c495801b1df76b14abbf305d19bfa38747a5ea6406b979a1a29c |

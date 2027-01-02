# Discord REST test service

`Rest` owns the messages, incoming webhooks, configured bot identities, quotas and request history. It accepts a clock function and does no network I/O. The three adapters use the shared `fakes.forms` parser and the same synchronous transaction. Gates, sleeps and socket operations happen outside the lock. Each request has one place in the history even when its reply never arrives. Channel messages and incoming webhooks use the same `MessageStore` as the interactions fixture. The REST layer handles routing, authorisation and thread selection. The shared message store owns nonce replay.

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

* `async with server(api) as base` binds 127.0.0.1 on an OS-assigned port. It patches discord.py's process-wide `Route.BASE` until cleanup. Run blocking clients on a worker thread.
* `FakeSyncSession(api)` uses the optional requests library to prepare requests and construct real Response objects. Its send method never opens a socket. `FakeSession` implements the async request context used by discord.py.
* `api.mount(handler, ('POST', r'/interactions/[^/]+/[^/]+/callback'))` delegates to `handler.handle(method, path, query, body, now, files=None)`. It returns a status, headers and JSON value. The first matching mount wins. It enforces its own upload allowance. The built-in channel request limit and per-file limit do not apply to mounts. Paths exclude the API prefix. The query is a multidict on the wire. Both `files` and `api.requests[-1].files` map string indices to (filename, bytes) pairs. The recorded body, query and file map are snapshots. Each returned payload is a copy. Use `auth=True` for bot routes and `interaction=True` for interaction-token webhook routes. Mount ordinary command registration separately, subject to global limits.
* Bulk message deletion takes 2–100 distinct IDs. Out-of-range lists return 400 / 50035 with `BASE_TYPE_BAD_LENGTH` on `messages`. The route ignores missing IDs and messages in other channels, deletes matching messages, and returns an empty 204. The fixture emits one bulk event listing the deleted IDs and leaves age and server permissions to scripted replies.
* Seed `api.members[(guild_id, user_id)]` with a member payload, using string IDs, to test editing its roles. Guild emoji creation stores a minimal emoji payload in `api.emojis[(guild_id, emoji_id)]`. Edits update that payload. Repeated IDs in the bulk delete, member and emoji routes return the measured validation error at the repeated index. [January 1, 2027 measurements](../discord-behaviour.md#january-1-2027-openapi-comparison)
* `api.requests` records the input, IP, time, plan and status. `api.replies` indexes channel sends by configured token, so two tokens for the same bot have separate histories. Use `api.expect(401, 404)` for intentional client errors. Unexpected 4xx responses other than quota replies, unused plans and unmet expectations fail clean context exits. A direct rules user can call `assert_clean()`.
* Queue `Fault(502, after=True)` in `api.plans` to lose confirmation of a completed operation. A status, a response triple (use bytes for raw text), an exception, `drop`, `reset`, `hang` or `html` normally replaces the operation. `after=True` runs it first, even if it fails. `type` and `json` corrupt a real reply. `cut` carries out the operation and sends the headers, and the connection ends in the middle of the body. Use `delay`, `body_delay` in seconds or an Event `gate` to reorder replies. Async gates must be `asyncio.Event` objects. Sync gates must be `threading.Event` objects. Closing `FakeSession` interrupts pending I/O, including gates and delayed reads, with ServerDisconnectedError. Closing a real aiohttp session during a body read may leave the reader waiting, as observed with aiohttp 3.7.4 and 3.14.5. Cancelling the caller still raises CancelledError. Sync session close sets outstanding sync gates and releases waits with a connection error. Use a separate gate per session to isolate cancellation.
* In `FakeSession`, the body delay begins at the first `read()` and applies only to a nonempty body. Even an immediate async reply yields control to the event loop. Memory sessions wait indefinitely unless given a timeout. The async adapter accepts seconds or `aiohttp.ClientTimeout`. Its total deadline includes encoding, waiting for headers and reading the body. A socket read timeout applies to each simulated read. The sync adapter accepts seconds or (connect, read) pairs. There is no simulated connect phase. The gate and header delay share a read budget and the body gets its own. Memory sessions raise scripted Python exceptions after the specified delay.
* A loopback server cannot transmit Python exceptions. It maps a connection reset to a TCP reset and other exceptions to an ordinary disconnect. The reset uses SO_LINGER with a zero interval. On Windows the proactor cleanup sees a close-only view of the socket so it skips shutdown. Windows can report a reset as WinError 64. In memory `reset` raises the platform's number, 104 on Linux, 54 on macOS and 10054 on Windows. The library repeats a POST without a nonce only after 54 and 10054. `Fault('reset', errno=54)` makes a test independent of the platform. A clean disconnect raises ServerDisconnectedError in aiohttp. Clients may retry idempotent requests internally. A disconnected peer can abandon a delayed body without a cleanup error. Exceptions raised by rules or a mounted handler still fail cleanup.
* The virtual clock avoids Windows socket pairs for memory tests. Real asyncio loops still use CPython's socketpair during construction. The generated network examples reuse a loop to reduce socket churn.

## Evidence by rule

The source key and section identify the short quotation in each row. The 48 rows cover the REST surface in this suite. Counts overlap across methods. There are 14 TLC rows, 36 conformance rows, 16 schema rows, 24 fuzz rows and 12 unchecked groups. **TLC** means an action or property in Rest.tla. **Conformance** means full graph replay for the modeled part of a row and executable examples for its other cases. **Schema** checks required fields, nullable values and types against the shared field tables or the small response structures checked here. **Fuzz** refers to the generated properties below. Each row has one ID even when several methods apply. D rows are harness contracts. N rows list limits to coverage.

| ID | Page and section | Short quote | Observable behavior | Checks |
|---|---|---|---|---|
| R1 | Rates, introduction | “top-level resources” | Method and path can share a bucket hash. Partition usage by principal and channel, guild, webhook ID or ID with token. The hash excludes that resource. TLC covers one IP, a fixed hash, two channel IDs and two aliases on one channel. | TLC, conformance, fuzz |
| R2 | Rates, Header Format | “Epoch time” | Optional limit, remaining, reset in Unix seconds, reset-after in seconds with millisecond precision and bucket. Success consumes capacity. Expiry reopens it. TLC checks a two-use fixed window and a five-slot bucket with 0.4-second steps. Decimal headers and live arrivals use Python tests. | TLC, conformance, fuzz |
| R3 | Rates, Exceeding A Rate Limit | “retry_after” | HTTP 429, message, float seconds, global boolean and optional integer code. Retry-After rounds the full reset up to seconds. The body gives the time until one slot is available, at least 0.3 s. Scope user, shared or global only on 429. Only global sets Global. Shared can have remaining capacity and a separate deadline. TLC checks scope, remaining capacity and retry ticks with coincident shared and individual windows. The step model checks both retry values. Examples check independent shared deadlines. | TLC, conformance, schema, fuzz |
| R4 | Rates, Global Rate Limit | “50 requests per second” | One global budget per bot ID across routes and configured token aliases. Requests without a recognized bot use the IP budget. Interaction callbacks and marked followups are exempt. TLC covers one principal, three requests per tick and one exempt callback. | TLC, conformance, fuzz |
| R5 | Rates, Invalid Request Limit | “10,000 per 10 minutes” | Count 401, 403, user and global 429 by IP. A temporary restriction affects subsequent requests. TLC uses a threshold of two over two ticks. The full threshold has an example. | TLC, conformance, fuzz |
| R6 | Rates, Invalid Request Limit | “not counted” | Shared 429 does not increment the invalid count. Other statuses such as 400 and 404 stay out of this counter. TLC checks shared denials and blocked traffic. Webhook errors are in a separate projection. | TLC, conformance, fuzz |
| A1 | Reference, API Versioning | “400 Bad Request” | Versioned or default API path. Accept v6–10, including deprecated versions. Discontinued v3–5 fail with 400. | conformance |
| A2 | Reference, Authentication | “Authorization” | Protected routes require Bot and a configured identity. Missing and unknown credentials return 401. TLC covers an unauthorised route only. | TLC, conformance, fuzz |
| A3 | Reference, User Agent | “DiscordBot” | The documented DiscordBot identifier includes a URL, comma and version. The default accepts deviations. The strict option enforces the format. | conformance |
| A4 | Reference, Content Type | “application/json” | Decode UTF-8 JSON, URL-encoded forms or multipart for requests with bodies. Reject invalid types with 50035. | conformance, fuzz |
| A5 | Reference, Boolean Query Strings | “True” | Accept True, true, 1 and False, false, 0 for wait and with_components. Reject other spellings. | conformance, fuzz |
| A6 | Reference, Snowflakes and ISO8601 | “64 bits” | IDs are unsigned decimal strings. High 42 bits record milliseconds since 2015. New messages have distinct IDs and UTC creation times. | conformance, schema, fuzz |
| A7 | Reference, Error Messages | “Invalid Form Body” | Validation errors contain 50035, message and nested field or index errors with code and message at each leaf. | conformance, schema, fuzz |
| A8 | Codes, HTTP and JSON | “Method not allowed” | 200 for success with JSON, empty 204, 400 invalid input, 401 unauthenticated, 403 forbidden, 404 missing, 405 wrong method on known resources, 429 limited and scripted 5xx. JSON errors carry a numeric code and string message. TLC covers the modeled successes, denials, missing targets, empty sends and 502. The other codes use examples. | TLC, conformance, schema, fuzz |
| L1 | User, Get Current User | “requester's account” | GET /users/@me returns the authenticated bot user. Distinct configured tokens can select different users. | conformance, schema |
| L2 | Application, Get Current Application | “requesting bot user” | GET /applications/@me returns the bot's application, also available on the legacy OAuth2 alias. | conformance, schema |
| L3 | Gateway, Get Gateway | “WSS URL” | GET /gateway returns a URL without requiring credentials. The default host is deliberately non-routable. | conformance, schema |
| L4 | Gateway, Get Gateway Bot and Session Start Limit | “Number of milliseconds” | A bot token is required. Return URL, shard recommendation and integer total, remaining, reset_after in ms and max_concurrency per five seconds. The fixture supplies the snapshot. | conformance, schema |
| W1 | Webhook, Get, Modify and Delete Webhook with Token | “returns no user” | Incoming webhook metadata supports GET, PATCH and DELETE. A token needs no Authorization, hides the creator and cannot move a hook. Delete is permanent and returns 204. TLC covers deletion and later denial. | TLC, conformance, schema, fuzz |
| W2 | Webhook, Execute Webhook | “defaults to false” | A send with wait returns the message and 200. Otherwise 204 has no body. Files force wait. Quiet sends can be lost by choice. With `with_components` enabled, unowned hooks may include only non-interactive components. TLC covers ordinary successful sends with and without a reply body. | TLC, conformance, schema, fuzz |
| W3 | Webhook, Execute Webhook | “automatically be unarchived” | A registered thread must belong to the webhook channel. Only successful delivery reopens it. Forum and media fixtures require a thread ID or a new thread name. Codes 220001–3 distinguish missing, conflicting and misplaced parameters. | conformance, fuzz |
| W4 | Codes, JSON | “Unknown webhook” | Unknown or deleted hooks give 404 with 10015. A bad token gives 401 with 50027 by default. TLC uses one live token, one bad token and a deleted hook. | TLC, conformance, fuzz |
| W5 | Webhook, Get, Edit and Delete Webhook Message | “same token” | GET and PATCH return the selected hook's message in the requested channel or thread. DELETE gives empty 204. An unknown target gives 404 with 10008. TLC uses the newest target on one webhook. | TLC, conformance, schema, fuzz |
| M1 | Message, Create Message and Webhook, Execute Webhook | “2000 characters” | Channel and webhook sends require content or supported media. Empty sends use 50006. Channel creates enforce 25 MiB per request. Webhook ID and author reflect the source. TLC distinguishes empty and nonempty text on one webhook. | TLC, conformance, schema, fuzz |
| M2 | Message, Edit Message and Delete Message | “original message author” | The author can edit and delete. Another bot without moderation rights receives 403. Edits set an ISO8601 time, with microseconds in MESSAGE_UPDATE and [milliseconds](../discord-behaviour.md#the-time-of-an-edit) everywhere else. | conformance, schema |
| M3 | Message, Create Message | “enforce_nonce” | String nonce up to 25 characters or signed 64-bit integer. During the fake's 300-second reuse interval, a valid enforced retry returns the same author's previous message in its original channel. It returns 404 / 10008 if that message is deleted or belongs to another channel. After expiry, a retry creates a new message. | conformance, fuzz |
| M4 | Message, Allowed Mentions | “max 100” | Duplicate IDs in explicit user or role lists are refused. By default channel messages parse users, roles and everyone. Ordinary incoming webhooks also parse all three categories. Interaction responses have separate rules. Respect explicit lists, reject overlap with parse and recompute on content edit. | conformance, schema |
| M5 | Message, Embed Limits | “6000 characters” | At most 10 embeds and 25 fields each. Trim and check title, description, field names and values, author and footer plus the aggregate. Validate RGB color and fill omitted response field inline values with false. Force rich type and strip server-set media metadata. | conformance, schema |
| M6 | Message, Message Flags and Edit Message | “SUPPRESS_EMBEDS” | Suppressed embeds return when the flag clears. Incoming webhooks require application ownership for interactive components. Components V2 excludes ordinary content, embeds and polls. Files are allowed, also for webhooks, where the documentation forbids them ([measured](../discord-behaviour.md#rest)). Edits can clear fields with null. V2 stays set. | conformance |
| F1 | Reference, Uploading Files | “files[n]” | Form fields or payload_json and uniquely indexed file parts with Content-Disposition and filename. Preserve file bytes and associate placeholder IDs. | conformance, fuzz |
| F2 | Reference, Uploading Files and Codes, JSON | “20 MiB” | Default per-file limit and at most ten attachments. Return 50045 or 30015 on overflow. | conformance |
| F3 | Message, Attachment Request Structure and Reference, Editing Message Attachments | “is_spoiler” | Editing with an explicit list keeps only listed attachments. Without a list, uploads replace the files. Resolve new file IDs and update descriptions and spoiler flags. Validate returned attachment metadata. | conformance, schema, fuzz |
| D1 | Codes, HTTP | “502” | Script failure, reset or disconnect before or after work. A completed send persists despite a lost reply. TLC covers 502 before and after a send. Connection outcomes use transport tests. | TLC, conformance, fuzz |
| D2 | Reference, Consistency | “any order” | Hold replies, hang until cancellation, delay bodies, corrupt JSON or content type and serve an HTML restriction. | conformance |
| D3 | Test contract | — | Unexpected requests fail cleanup unless explicitly expected. | conformance, fuzz |
| D4 | Test contract | — | Mount a synchronous handle method on any adapter. Forward parsed multipart files and repeated query keys. The handler enforces its upload limit. The generated quota histories use a mounted callback. Preserve the handler response through the quota layer. | conformance, fuzz |
| N1 | Rates, introduction and Invalid Request Limit | “inaccurate” | Emoji quotas, sanctions on repeated webhook 404s, app-specific grants and account revocation are outside the fixture. No general thresholds are specified. | not checked |
| N2 | Reference, Authentication and Encryption | “Bearer” | OAuth scopes, Basic credentials and TLS negotiation require a different identity or transport fixture. The server is local HTTP. | not checked |
| N3 | Reference, API Versioning and Array Query Strings | “multiple instances” | Historical payload formats, undocumented future versions and endpoint-specific arrays are outside v10 examples. Repeated keys remain available to mounts. | not checked |
| N4 | Reference, Consistency and Image Formatting | “eventually consistent” | No replica convergence, CDN signing, rendering, automatic image transformations or platform-specific ordering. | not checked |
| N5 | Gateway, Identifying and Sharding | “1000 IDENTIFY” | Session starts, large-bot entitlements, revocation and shard allocation depend on Gateway state. HTTP exposes configurable metadata, or that of the gateways passed as `Rest(gateways=[...])`. | not checked |
| N6 | User, Get Current User and Application, Edit Current Application | “identify” | Scope-dependent fields, profile and application edits, guild membership, connections and install flows are unrelated to bot login. | not checked |
| N7 | Webhook, Create Webhook and Get Guild Webhooks | “MANAGE_WEBHOOKS” | The fixture seeds incoming hooks. Creation restrictions, listing, permission resolution, audit reasons, follower hooks, avatar hashing, Slack and GitHub compatibility routes and gateway events are outside this service. | not checked |
| N8 | Webhook, Execute Webhook | “with_components” | Component layout details and interaction token rules have separate tests. Forum tags, thread membership and avatar URL resolution require other resources. | not checked |
| N9 | Message, Create Message and Message Reference | “SEND_MESSAGES” | Guild permissions, intent redaction, forwards, shared themes, poll structure and sanitization require richer state. Gateway delivery belongs to `Server.link` of the gateway fake. HTTP examples check initial poll results, IDs and expiry. Other poll rules and the shared store’s reply, voice and sticker behavior have separate tests. | not checked |
| N10 | Message, Allowed Mentions and Embed Object | “push notification” | No notification side effects, markdown parsing, link previews, URL deduplication, file rendering, media scans or attachment expiry. Component mention handling belongs to the shared tests. | not checked |
| N11 | Message, Get Channel Messages and Bulk Delete Messages | “newest to oldest” | No history pages, search, crossposts, pins or reactions. Bulk delete covers only the stored messages and validation described above. | not checked |
| N12 | Codes, HTTP and JSON | “304” | Cache validators, create-only status 201 and error codes for unrelated resources require other routes. The fake implements the errors listed above. | not checked |

## January 1, 2027 REST comparison

The [Discord OpenAPI snapshot](https://github.com/discord/discord-api-spec/tree/860a27080be053cf05dc1a7f810eec5e0631ef43/specs) provides v10 shapes. Live requests accepted null flags, TTS and poll duration on channel messages. The fake uses empty flags, false TTS and the same 24-hour poll default as omission. Discord truncated 1.4, 1.5, 1.9 and 768.9 hours, and rejected 0.5 and 769 hours. It accepted embed colour 0xFFFFFF and rejected 0x1000000. A repeated allowed-mentions parse category or an integer nonce below -2^63 returned 400 / 50035. An unregistered sticker ID returned 400 / 50081.

A valid request with `enforce_nonce: true` returns the original message in the same channel and gives 404 / 10008 in a different channel. The refusal preserves the original binding. String and integer forms of the same nonce replay the same message, and signed integers are accepted. An invalid embed returned 400 / 50035 before the nonce could trigger either a replay or a 404. Two sends without enforcement and then one with it replayed the second message. Immediately after deletion, an enforced retry gave 404 / 10008 in both the original and another channel. The fake keeps the nonce bound through 300 seconds after the original send, including after deletion. Discord's lifetime after deletion is unmeasured.

Live webhook edits rejected empty and 81-character names. Discord also rejected an empty name on webhook creation. The fake seeds webhooks as fixtures and has no creation endpoint. Executing a webhook rejected an 81-character username override and malformed or FTP avatar URLs, and accepted null flags and TTS. With a configured avatar hash, the send response used the hash when `avatar_url` was omitted or empty and used null for a nonempty HTTPS override. An HTTP override also returned 200. The fixture validates the URL shape without fetching it. Current-user and application REST replies, ordinary message authors and the same authors in `MESSAGE_CREATE` include the observed fields. Member, role and guild fixture builders include the sampled fields without adding guild routes.

`Nonce.tla` covers one bot, one nonce and two channels. It distinguishes a live original, a deleted original with a reserved nonce, and an expired nonce. The Python test exercises all 35 transitions against the REST fake, including enforced and unenforced sends and invalid bodies. For the five expiry transitions, it checks that a send at 301 seconds creates a fresh message. For a live or deleted original, it first checks that the nonce still takes effect at 300 seconds. The quota and webhook graphs have no nonce state.

## Measured defaults

The [December 2026 measurements](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#rate-limits) cover two bots in one server. Bucket names are local. Limits can change. The fixture assigns separate balances to message creation, editing, single-message fetch and listing (five slots, one second per slot). Deletion uses 1,000 slots with a 1 ms step. All routes with the same webhook token share five slots at 0.4 s. GET gateway/bot has a fixed window of two requests per five seconds. For mounted routes the fixture also binds reaction changes (one slot at 0.25 s), guild command writes (three separate five-slot buckets at 4 s) and bulk replacement (two slots at 30 s). Binding a quota supplies no endpoint implementation. Interaction followups use the webhook allowance by path as a fixture assumption. Their real allowance was not measured.

A step bucket stores the time `full` when all slots are free. A spend moves it to `max(full, now) + step`. If that exceeds `now + limit * step`, the request gets 429 and the deadline stays put. Remaining is the number of whole steps between the deadline and that ceiling. The body of a denial gives the delay until one request can succeed, with a 0.3 s minimum. The header rounds the visible full reset up to seconds. A separate shared limit can give a much longer body delay and still spend the visible bucket. The fixture accepts an explicit shared window. It does not infer hidden channel limits from field names or learn a second user bucket.

| Case | Reset-After | Retry-After | Body retry_after |
|---|---:|---:|---:|
| Sixth message | 4.917 | 5 | 0.917 |
| Webhook | 1.695 | 2 | 0.3 |
| Reaction | 0.077 | 1 | 0.3 |

The message example uses a single start time of 251.684 s to remove millisecond jitter in the recorded resets. Rejected bodies and unknown resources spend capacity. An invalid webhook boolean query fails before accounting. The default Via header matches the samples. `Fault('html')` has it too, since it stands for an answer of a proxy. The ban after too many invalid requests was not measured and doesn't have it.

The [REST file probe](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#rest) used `PATCH /channels/{channel_id}/messages/{message_id}` on v10. A new upload without an attachment list replaces prior files. A text-only edit preserves them. [Later measurements](../discord-behaviour.md#rest) found the same for messages of incoming webhooks. Edits by interaction tokens use the webhook route, and the fixture treats them alike. The [voice probe](https://github.com/zacker150/discord.py/blob/f3082c587ea92474b3f8c2879f1981d46332b414/specs/discord-behaviour.md#voice) ties the old socket's close code to whether others stay after a move or leave.

## Undocumented choices and fixtures

The source pages give examples of headers and errors. They do not fix every policy below. Inject a handler or a response triple for other behaviors.

* `Rest()` uses `Limits.measured()`. Pass `Rest(limits=Limits())` for just global and invalid-request accounting. `Bucket(name, limit, seconds)` uses seconds per step. With `fixed=True`, seconds gives the window length. `shared=(count, seconds)` adds a fixed resource window. The last matching binding wins. By default the public hash also names the balance. Set `Bucket.identity` to preserve a balance across a hash change or select a fresh balance for the same public hash. A lower limit never reports negative capacity. A binding can group multiple methods. A fixed window starts on first use. `aligned=True` aligns it to multiples of its length since the Unix epoch. The global check charges before the route check. The route check precedes the shared check. `charge_shared=False` preserves the individual balance on shared denial. `with_token=False` keys all webhook requests by ID alone.
* `global_limit` defaults to 50 per second. `global_until` forces a global block through a Unix timestamp. `invalid_limit` and `invalid_seconds` default to 10000 and 600. The open-left rolling interval blocks subsequent requests until the count drops below the limit. A blocked request does not extend it. The restriction returns HTML with status 429. Discord gives no duration for the restriction.
* `headers=False` omits bucket headers. `via` defaults to `1.1 google`, which the library uses to classify a limit. None omits it. None of the eight pages specifies Via. `code` optionally adds an integer to the JSON 429. `rounding` accepts Decimal rounding modes. Defaults round positive deltas and epoch timestamps up to the next millisecond. Versions 6 and 7 report whole seconds for both reset headers. The direction of rounding is a fixture choice. Every positive delta reports at least one millisecond even with floor rounding. Reset comparisons use the unrounded deadline. The default `grace=0` expires at equality. `grace=0.001` allows a request one millisecond early for compatibility with the legacy harness. It covers steps, windows and forced global blocks. It does not affect invalid-request expiry.
* A measurement supplied on 2026-12-30 found HTTP 200 on GET /users/@me both without the comma and without DiscordBot. The default `agent='allow'` accepts both. `agent='strict'` chooses a 403 with 40333 on invalid agents. This status is a fixture choice. The six accepted boolean spellings come from the reference. Rejecting every other spelling is a fixture choice. Unversioned `/api` uses v6. Direct paths without the prefix use v10. Error payloads use the modern format throughout. The OAuth2 application alias is available to older clients. `bots` maps synthetic token strings to IDs. The default is bot → 1. A configured bot uses the same ID for its application. The gateway URL is fixed. The `shards` and `session_start` fixtures supply bot metadata. A loop clock below Discord's epoch gets `clock_epoch` seconds added for REST timestamps. By default this offset is 1700000000. Mounted handlers receive the original clock.
* `bad_token_status=401` chooses the HTTP mapping for 50027. `require_thread=False` allows fetching a known thread message without its thread ID. `save_quiet=False` validates the message and simulates loss before storage for an ordinary quiet send. A file upload still forces a response. Seed existing threads in `api.threads` with a string parent_id and archived status. A missing or mismatched thread gives a validation error. The fake's nonce interval includes 300 seconds. The earlier measurements bound reuse for an existing message between 300 and 420 seconds. The lifetime after deletion remains unmeasured. `file_size` selects the built-in per-file allowance. Error wording, precedence between multiple bad fields and the inner validation code are illustrative. Use scripted replies for other combinations.
* TLS failures, TCP timing, delays and response loss are transport scenarios. The docs do not specify the order or frequency of those faults. Only the explicitly selected plan applies. Scripted replies bypass normal validation and counting unless the underlying request runs first.

## Formal checks

`Rest.tla` has three independent initial states. Each projection admits every input in its alphabet in every state, including bad credentials, empty sends, retries, edits after deletion and requests during restrictions.

* The fixed-window quota projection counts one principal at one IP. Two aliases on channel A distinguish a route from a bucket. Channel B has the same hash but its own capacity and a shared sublimit. Two uses per two ticks distinguish available, last and exhausted. Three global requests per tick let the individual limit fail first. Two invalid replies in two ticks distinguish a new, aging, expired or blocking error. Tick advances time even when blocked.
* The step projection stores deciseconds until all five slots are free. Each tick releases one decisecond and each accepted request adds four. The independent contract partitions the 21 possible delays into acceptance and refusal cases. It checks the balance, status, reset, header and body on every edge.
* The webhook projection retains a live bit and the latest target, absent, sent or edited. Older IDs are outside this input alphabet. Each request advances a second to decouple global limits. A failed confirmation after execution replaces any underlying reply. The projections are disjoint. They omit requests outstanding across a reset. The graph checks that an already deleted webhook stays deleted.
* Weak fairness requires only quota time to advance. Refill requires global exhaustion eventually to clear. Reopen checks the countdown on every tick and releases expired route capacity. There is no assumption of retry or eventual delivery.
* The `Contracts` invariant checks enabledness for each of the 19 inputs in all three projections. It requires an enabled successor and rules out any successor with a different state, action ID or answer, including self-loops. The contract uses the starting balances, deadlines, error ages, webhook liveness and target directly. It specifies the fields that stay unchanged as well as the writes. It does not call the transition helpers for its expectations.
* The graph has 1,104 distinct states, 7,677 edges including 553 self-loops and all 19 inputs. The largest shortest distance from an initial state is nine edges or ten states including the initial state. Parallel TLC search depth depends on scheduling.

### Replay abstraction

A quota state retains global use, the two route balances and their remaining ticks, and invalid counts of age zero and one. The shared window on channel B has the same deadline as its route and a capacity of one. Replay checks that relation separately. Expired entries are inert between ticks and the next request must remove them. The step state projects the absolute full deadline to a nonnegative countdown. The webhook state retains the live bit and the most recent target’s presence and content class. Each graph node also records the last operation and projected reply.

Replay constructs all outgoing inputs independently and compares each observed successor with its graph edge. Python expands the projected response into exact headers, typed JSON or HTML bytes. For a send it calculates the expected ID and UTC timestamp from the input clock and builds the entire message independently. Edits and deletes update that expectation. It checks the whole message map for unintended writes and the full IP log after every quota request.

Three prefixes per initial state use zero, one or three prior requests. They vary expired quota entries and older webhook messages without changing the initial projection. The request history remains intact along every path. This gives 23,031 edge comparisons. The abstraction assumes that older messages, earlier history, and absolute clock offsets beyond these samples cannot affect the next projected result. Exhausting this finite graph does not establish that assumption for arbitrary histories.

Generated histories check this assumption separately. One reference counts spends from channel arrival times and records invalid responses by second. A second keeps every issued message ID, including deleted IDs and writes with lost confirmations. Reads and edits can select older IDs. Each step compares complete replies and the projected counters or full message map. The references do not use the graph. Fixed cases cover a forbidden request spending the last global slot, repeated callbacks, retry after a lost confirmation, repeated edits, lookup by the retry ID and lookup by the earlier ID.

### Model checks

TLC generated 7,680 states including three initial states in three seconds. Each negative configuration checks its named property in isolation. Distinct counts at the first failure depend on exploration order. An initial failure stops during initialization before TLC prints a distinct-state count. Runner time includes launch overhead.

| Fault | Change | Failed property | Distinct states | Runner seconds |
|---|---|---|---:|---:|
| 1 | Report 200 for a user limit | Limited | 151 | 6 |
| 2 | Charge an interaction | Exempt | 87 | 6 |
| 3 | Forget a 401 | Invalid | 71 | 6 |
| 4 | Return a message for a quiet send | Quiet | 208 | 6 |
| 5 | Freeze global consumption across ticks | Refill | 945 | 6 |
| 6 | Deliver before a pre-delivery failure | Before | 30 | 6 |
| 7 | Count shared denials as invalid | Accounting | 121 | 6 |
| 8 | Always report two remaining | Capacity | 99 | 6 |
| 9 | Report 999 seconds for a one-second global limit | Retry | 194 | 6 |
| 10 | Lose a write when confirmation fails | After | 32 | 6 |
| 11 | Keep channel A exhausted | Reopen | 98 | 6 |
| 12 | Combine the channel balances | Separate | 46 | 6 |
| 13 | Globally deny interaction callbacks | Served | 192 | 6 |
| 14 | Ignore webhook deletion | Deleted | 35 | 6 |
| 15 | Ignore a successful edit | Contracts | 71 | 6 |
| 16 | Ignore message deletion | Contracts | 99 | 6 |
| 17 | Deliver with an invalid token | Contracts | initial | 6 |
| 18 | Mislabel an unknown message | Contracts | initial | 6 |
| 19 | Lose a waited send | Contracts | initial | 6 |
| 20 | Never spend global capacity | Contracts | initial | 6 |
| 21 | Discard the invalid log on tick | Contracts | 90 | 6 |
| 22 | Disable shared denials | Contracts | 106 | 6 |
| 23 | Report zero reset delay | Contracts | initial | 6 |
| 24 | Never spend route capacity | Contracts | initial | 6 |
| 25 | Erase the target on webhook deletion | Contracts | 64 | 6 |
| 26 | Report success for an invalid token | Contracts | initial | 6 |
| 27 | Hide a pre-delivery 502 | Contracts | initial | 6 |
| 28 | Increase the invalid threshold | Contracts | 143 | 6 |
| 29 | Clear older errors on each request | Contracts | 114 | 6 |
| 30 | Refund a forbidden request | Contracts | initial | 6 |
| 31 | Disable the forbidden route | Contracts | initial | 6 |
| 32 | Enable a quota action on the webhook projection | Contracts | initial | 6 |
| 33 | Mislabel a route alias | Contracts | initial | 6 |
| 34 | Report 403 for a missing identity | Contracts | initial | 6 |
| 35 | Always read the original content | Contracts | 82 | 6 |
| 36 | Mislabel an empty send | Contracts | initial | 6 |
| 37 | Revoke the hook on message deletion | Contracts | initial | 6 |
| 38 | Mark the target edited on hook deletion | Contracts | initial | 6 |
| 39 | Reduce the global threshold | Contracts | 98 | 6 |
| 40 | Shorten the initial route window | Contracts | initial | 6 |
| 41 | Discard the countdown on the first tick | Contracts | 99 | 6 |
| 42 | Allow a forbidden request | Contracts | initial | 6 |
| 43 | Reject the last free step | Contracts | 145 | 6 |
| 44 | Spend another step on a refusal | Contracts | 167 | 6 |
| 45 | Clear all steps in one tick | Contracts | 61 | 6 |
| 46 | Round partial slots up | Contracts | 62 | 6 |
| 47 | Wait one second for full reset | Contracts | 167 | 6 |
| 48 | Omit the body delay floor | Contracts | 414 | 6 |
| 49 | Use the full reset as the body delay | Contracts | 153 | 6 |

### Boundary and field checks

The conformance examples use the following pairs. Sizes refer to bytes. The request-size check supplies the encoded length to the rules directly. The file-size check supplies real byte strings.

| Input | At the limit | Beyond the limit |
|---|---|---|
| Global requests per second | 50 served | 51st denied |
| Invalid requests per IP | 10,000th counted | Next request blocked until the oldest entries expire at 600 seconds |
| File | 20 MiB | One extra byte gives 50045 |
| Channel request | 25 MiB | One extra byte gives 40005 |
| Attachments | 10 | 11 gives 30015 |
| Channel ID | 2⁶⁴ − 1 | 2⁶⁴ gives 50035 |
| Content and nonce | 2,000 and 25 characters | One extra character gives 50035 |
| Explicit user and role mentions | 100 each | 101 gives 50035 |
| Embeds and fields per embed | 10 and 25 | One extra gives 50035 |
| Embed title, author name and field name | 256 characters | 257 gives 50035 |
| Embed description, footer and field value | 4,096, 2,048 and 1,024 characters | One extra character gives 50035 |
| Combined embed text | 6,000 characters | 6,001 gives 50035 |
| Attachment description | 1,024 characters | 1,025 gives 50035 |

Field checks compare returned values for gateway shards and all four session-start fields, webhook name, avatar and channel, message author and application ID, text, TTS, flags, nonce, components, embed fields, attachment names, sizes and descriptions. A handler that edits its arguments leaves the recorded query, body and file map intact.

## Generated cases and mutations

Each property has a deterministic short profile of 12 examples and a long profile of 200. Counts below are passing long-profile examples. Hypothesis rejects some draws during generation. Counts exclude these draws.

| Property | Comparison | Cases |
|---|---|---:|
| step_history | Fractional arrivals and refills compared with a queue of release times in integer milliseconds | 200 |
| fractional_windows | Microsecond inputs, decimal reset times and boundary reopening | 200 |
| history | Stateful histories of sends, edits, reads, bad tokens and deletes against an independent message map | 200 |
| random_fields | Rejected fields leave no message. Accepted fields satisfy the payload schema. This does not classify all malformed inputs. | 200 |
| bad_wire | Malformed JSON, MIME bodies and unknown paths produce client errors | 200 |
| wire_parity | All three transports agree on multipart bytes, headers, messages and denials | 200 |
| concurrent_sessions | Concurrent clients consume exactly one shared budget across path variants | 200 |
| webhook_client | Real Webhook uploads, edits and deletes in threads over memory and sockets | 200 |
| sync_client | Real SyncWebhook uploads, edits and deletes in threads | 200 |
| http_client | Real HTTPClient retries a 502 with a nonce across fractional windows | 200 |
| real_clock | Live timestamps and reset decisions agree with observed arrival times | 200 |
| quota_history | All seven quota inputs, repeated requests and ticks against an independent log | 200 |
| webhook_history | All ten webhook inputs and targeted retries, edits and reads by ID against a separate message map | 200 |

`mutate.py` runs the original test for each target, then loads one source change at a time into a fresh Python module. It checks the evidence for each implemented rule group. It leaves the source tree unchanged. All 153 selected mutations of the REST service, form parser and shared message rules were detected. None survived. They include admission at equality, denied spends, idle recovery, independent retry values, nonce retention, channel attachment replacement, both size boundaries, cross-webhook reads, duplicate bot identities, mutable handler inputs, timeouts, empty response delays, cancellation between sends, disconnects, a refunded 403 and stale reads after retries or repeated edits. The resource-type mutation uses a synthetic mounted route to exercise the namespace policy. An additional case tests ignoring a valid channel move separately from skipping validation of an invalid move. A killed mutant means the targeted check fails. The mutation count covers only these selected errors.

## Client findings

The HTTP suite has 82 passing tests on Python 3.14. The real client tests isolate the documented User-Agent format by using explicit headers or the permissive fixture policy in unrelated scenarios.

| Test | Observation |
|---|---|
| test_http_user_agent, test_webhook_user_agent, test_sync_user_agent | HTTPClient, Webhook and SyncWebhook send a User-Agent in the documented format. |
| test_webhook_keeps_the_user_agent_of_its_session, test_sync_keeps_the_user_agent_of_its_session | One that the caller has set in the session is sent instead. |

## Running the checks

Run these commands from the repository root on a supported Python with the voice and test extras and optional requests installed.

```sh
python -m pytest tests/test_fakes_http*.py
FAKES_HTTP_LONG=1 python -m pytest tests/test_fakes_http_fuzz.py --hypothesis-show-statistics
python "$GUARD" python specs/fakes-http/mutate.py
```

The audit uses the external memory guard `$GUARD` for intentionally broken code. Outside the audit environment, omit the `python "$GUARD"` prefix. The sync examples skip if requests is absent. The fake does not patch library behavior.

From `specs/fakes-http`, use the audit's external TLC runner and a scratch directory. The second graph command generates 49 negative configurations in scratch and submits them together. Each checks one property.

```sh
python "$TLC_RUNNER" --heap 512m -dump dot,actionlabels "$SCRATCH/rest.dot" -config Rest.cfg Rest.tla
python graph.py "$SCRATCH/rest.dot"
python "$GUARD" python graph.py "$TLC_RUNNER" "$SCRATCH/mutants"
git diff -- graph.json
```

### Nonce graph

From `specs/fakes-http`, run the shared TLC runner and project the graph to request outcomes. TLC is the model checker. The state graph lists each model state and the result of each possible next request. The Python replay uses the graph without running TLC.

```sh
python "$TLC_RUNNER" --heap 256m -noGenerateSpecTE -dump dot,actionlabels "$SCRATCH/nonce.dot" -config Nonce.cfg Nonce.tla
python graph.py --nonce "$SCRATCH/nonce.dot"
git diff --exit-code -- nonce-graph.json
python "$TLC_RUNNER" --heap 256m --all "$SCRATCH/nonce-logs" NonceCrossChannel.cfg:Nonce.tla NonceDelete.cfg:Nonce.tla NonceRebind.cfg:Nonce.tla NonceValidation.cfg:Nonce.tla NonceExpiry.cfg:Nonce.tla -- -noGenerateSpecTE
```

| Configuration | Expected result |
|---|---|
| `Nonce.cfg` | Passes with 22 distinct states and 35 projected request edges. |
| `NonceCrossChannel.cfg` | `WrongChannel` fails in a three-state trace. The second send returns the first channel's message. |
| `NonceDelete.cfg` | `DeleteKeepsBinding` fails when deleting the original releases its nonce. |
| `NonceExpiry.cfg` | `ExpiryClearsBinding` fails when expiry leaves a nonce reserved. |
| `NonceRebind.cfg` | `ReplayKeepsBinding` fails when a refusal moves the nonce to the refused channel. |
| `NonceValidation.cfg` | `InvalidBody` fails when an invalid retry returns the original message. |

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

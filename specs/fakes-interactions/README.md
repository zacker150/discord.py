# Discord interactions in tests

An interaction is an event such as a slash command, a button click or the submission of a form. An acknowledgement is the first HTTP answer to that event. A defer is an acknowledgement that displays a loading message until the application supplies its answer. An ephemeral message is visible only to the person who invoked the interaction.

`Interactions` represents one application. Give each bot its own instance. Pass the same seconds function on delivery and HTTP requests. A route is the part of the URL after the API version. The result is a status, headers and a JSON value or `None`. The requests list records method, path, query, parsed body, time and status. Use `assert_clean(40060)` to consume exactly one expected rejection. The context manager fails on unconsumed violations.

```python
from fakes.interactions import Interactions

def now():
    return 0.0

with Interactions() as api:
    event = api.deliver(now)
    token = event['token']
    callback = f"/interactions/{event['id']}/{token}/callback"
    defer = {'type': 5, 'data': {'flags': 64}}
    assert api.request('POST', callback, {}, defer, now)[0] == 204
    hook = f"/webhooks/{event['application_id']}/{token}"
    status, _, answer = api.request('POST', hook, {}, {'content': 'ready'}, now)
    assert status == 200 and answer['flags'] == 64
    assert answer['id'] == api.responses[token].original
```

`deliver`, `replay`, `click` and `submit` return snapshots for a gateway driver. Deliver a snapshot any number of times. The `events` list holds public message dispatches for the test to release in any order. Use the transport to gate a request before calling the handler, or to hold, replace or lose its returned reply after the write. The test adapters cover delayed replies, resets, JSON and multipart on loopback and in memory. General fault scripts, connection handling and rate limits belong to the HTTP fake.

## Sources

Retrieved 2026-12-30. SHA-256 covers the downloaded Markdown bytes.

| Key | Page | SHA-256 |
|---|---|---|
| O | [interactions/overview](https://docs.discord.com/developers/interactions/overview.md) | `fae9f4ba8c06c306d4ae49a5333c50f9c8a9a816a6468417d42167bbf26ffd6a` |
| I | [interactions/receiving-and-responding](https://docs.discord.com/developers/interactions/receiving-and-responding.md) | `362139cd3c105a37ff5d01b6fc5227f170e7bf39eab1dab315b58b4b86cb1d27` |
| A | [interactions/application-commands](https://docs.discord.com/developers/interactions/application-commands.md) | `0dd514577c06b4b7eb146aa08ad9b828589b0dc51a737ffe27a197ee4c532d64` |
| C | [components/reference](https://docs.discord.com/developers/components/reference.md) | `250f1a2703d7a9be02e90254bd9eac44dca1a47587e9fc1ef813a591acd0b5af` |
| U | [components/using-modal-components](https://docs.discord.com/developers/components/using-modal-components.md) | `26f69a4b87996c880c49d0546a2409cf2d6170cd42a7a5625fa3b8f4be73d71f` |
| W | [resources/webhook](https://docs.discord.com/developers/resources/webhook.md) | `2e22a677824f0f1be935c98a9123d9d8ef768ad71153917639bcf29cd371ecfc` |
| M | [resources/message](https://docs.discord.com/developers/resources/message.md) | `2b6d151ae653c495801b1df76b14abbf305d19bfa38747a5ea6406b979a1a29c` |
| E | [topics/opcodes-and-status-codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes.md) | `24486ec8a97af32d8b90364c4798ad3d8166e7afe83f3c34f2cf95ab58629acb` |
| R | [reference](https://docs.discord.com/developers/reference.md) | `b23f32afb8845839d574390451820d5bdf185699fd2262c006ca40bff84e97ac` |

## Rule table

Checks overlap. TLC covers the stated abstraction. Conformance includes graph replay and direct request examples. Schema checks use the shared field tables plus assertions specific to these routes. Fuzz denotes generated inputs. Each row describes the part checked. X rows and the limits below identify omissions.

| ID | Observable rule | Page and section | Check |
|---|---|---|---|
| I1 | One acknowledgement per interaction, including simultaneous attempts. A retry can get 40060. | E JSON Error Codes “already been acknowledged” | TLC, conformance, fuzz |
| I2 | The first answer must arrive within three seconds. Missing the deadline invalidates the token. | I Interaction Callback “3 seconds” | TLC, conformance, fuzz |
| I3 | The webhook token lasts 900 seconds. With advancing time every execution reaches expiry. | I Followup Messages “15 minutes” | TLC, conformance, fuzz |
| I4 | POST to the matching callback returns 204 by default or 200 with interaction ID and type. Only 4 and 7 carry messages. Only 12 carries an activity. | I Create Interaction Response and Interaction Callback Resource Object “204” | TLC, conformance, schema |
| I5 | Ping takes 1, autocomplete takes 8. Commands and components can open 9. Source edits 6 and 7 need a component or a submission with its message. 10 requires monetization, 12 Activities. | I Interaction Callback Type “Only valid” and O Modals “commands or message components” | conformance, schema |
| I6 | Autocomplete allows at most 25 choices. | I Autocomplete “choices” | conformance |
| I7 | A deferred channel response shows loading and only accepts ephemeral as a client flag. A deferred update has no loading message. | I Messages and Interaction Callback Type “loading state” | TLC, conformance |
| I8 | Callback path pairs an interaction ID and its token. Each event supplies version 1, permissions, owners, size limit, locale and typed data as applicable. Guild events use member, DMs use user. | I Interaction Structure and Interaction Callback “unique token” | schema, conformance |
| I9 | The caller can omit, repeat or reorder deliveries. Replaying an event preserves its ID and original deadline. | R Consistency “up to N times” | conformance |
| I10 | Clicks and the resulting modal submissions carry the source message. A modal opened by a command has none. Reply metadata identifies the triggering interaction. | I Interaction Structure “triggered by components”, M Message Interaction Metadata “triggering_interaction_metadata” | schema, conformance |
| I11 | Disabled controls cannot be clicked. Buttons and selections report their custom ID, with values on selects. Modal answers preserve the control hierarchy. | C Button and String Select Interaction Response Structure “values”, U Displaying a Modal “Labels” | schema, conformance |
| I12 | The fixture serves a bot user and an application for login, with distinct generated IDs for new resources. | R Snowflakes “returned as strings”, core User and Application tables | schema, fuzz |
| F1 | Read, replace fields of and delete the original. Deletion returns 204 and later lookups fail. | I Get, Edit and Delete Original Interaction Response “@original”, E JSON Error Codes “Unknown message” | TLC, conformance |
| F2 | The first POST after a type 5 defer edits its loading message in place. The original visibility wins. Later sends are independent. | I Create Followup Message “ephemeral flag will be ignored” | TLC, conformance, fuzz |
| F3 | Only a sole user installation has a maximum of five follow-ups. The next fails with 40094. | I Create Followup Message “5 followup messages”, E JSON Error Codes “maximum number of follow up messages” | TLC, conformance, fuzz |
| F4 | Follow-ups require acknowledgement, always return the message, and support GET, PATCH and DELETE using the same token. Deleting does not replenish quota. | I Followup Messages “always true”, W Get, Edit and Delete Webhook Message “same token” | TLC, conformance, fuzz |
| F5 | Follow-ups disallow thread, username and avatar overrides. | I Create Followup Message “not supported” | conformance |
| C1 | Custom IDs are unique, length 1–100. Component IDs are unique 32-bit integers, generated sequentially around explicit IDs, including for zero. | C Anatomy of a Component “generated sequentially” | conformance |
| C2 | Legacy messages have up to five rows. Each row contains up to five buttons or one select. V2 rows also support overflow menus. | C Action Row and Legacy Message Component Behavior “5 action rows” | conformance |
| C3 | Button style determines custom ID, URL or SKU. Link and premium buttons send no event. Labels allow 80 characters and URLs 512. | C Button “Premium buttons” | conformance |
| C4 | Select menus check option type and placement, at most 25 choices, 100-character option strings, 150-character placeholders, min/max and defaults. | C String Select through Channel Select “max 25” | conformance |
| C5 | Modals take a 1–100 character ID, title up to 45 and 1–5 top-level controls. A label wraps one input. Disabled is invalid. | I Modal “1 and 5”, C Label “component” | conformance |
| C6 | Text inputs use style 1 or 2, lengths and values up to 4000, placeholder up to 100. | C Text Input “max 4000” | conformance |
| C7 | V2 permits 40 total components, 4000 text characters, sections with 1–3 text children plus accessory, galleries of 1–10, attachment references, separators and non-nested containers. | C Component Reference, Section through Container “40 total components” | conformance |
| C8 | Collapsibles have 1–10 nonempty items, cannot nest, and their item wrappers do not count. Overflow groups allow 1–8 actions in total. | C Collapsible and Overflow Menu “across all groups” | conformance |
| C9 | Upload controls allow up to 10 files and filters. Radio groups take 2–10 options, checkbox groups 1–10. Single checkbox answers are boolean, color values 24-bit. | C File Upload through Color Picker “RGB integer”, R File Type Filtering “dot-prefixed” | schema, conformance |
| M1 | Message create needs a body, with at most 2000 content characters. Empty sends fail with 50006. Required message fields include nullable edit time. | M Create Message and Message Structure “2000 characters”, W Execute Webhook “at least one” | schema, conformance, fuzz |
| M2 | Creation flags depend on route. Updates can toggle embed suppression and set V2 permanently. V2 excludes text, embeds, polls and stickers. Webhook V2 excludes files. | M Message Flags and Edit Message “can only be set”, W Edit Webhook Message “only be set” | conformance |
| M3 | Up to ten rich embeds. Trimmed field caps are 256/4096 for title/description, 25 fields with 256/1024 names/values, footer 2048, author 256, total 6000. | M Embed Limits “6000 characters” | conformance |
| M4 | Recompute mentions on content edits. Application webhook defaults allow users only. Explicit user and role lists allow 100 IDs each and conflict with parsing the same category. | M Allowed Mentions “mutually exclusive”, W Edit Webhook Message “from scratch” | conformance |
| M5 | Channel reads are scoped by channel. Private responses are hidden from public events. Public writes queue create, update and delete events. | M Message Flags and Create, Edit and Delete Message “only visible” | conformance |
| M6 | Nonces allow up to 25 characters. Ordinary replies reference an existing message unless the sender opts out of failure. | M Create Message and Message Reference Structure “fail_if_not_exists” | conformance |
| M7 | Up to ten attachments, 1024 characters of description. Retain by ID on edit. The adapter records multipart bytes and parses payload_json. | E JSON Error Codes “attachments”, M Attachment Structure “1024 characters”, R Editing Message Attachments “included” | schema, conformance, fuzz |
| M8 | Voice messages have one attachment, waveform and duration, no other content and no edits. | M Voice Messages “cannot be edited”, E JSON Error Codes “supporting metadata” | conformance |
| M9 | Adding a poll by editing a webhook message needs a deferred response. | W Edit Webhook Message “deferred interaction response” | conformance |
| A1 | Names are 1–32 characters. Slash and option names require lowercase where available. Menu names allow case and spaces. Descriptions are 1–100 or empty for menus. | A Application Command Naming and Structure “lowercase variant” | conformance, schema |
| A2 | Only slash commands have options. Entry points are global and handler selection requires Activities. | A Registering a Command and Application Command Structure “PRIMARY_ENTRY_POINT” | conformance |
| A3 | Each level has at most 25 distinct option names. Required arguments precede optional ones. Groups can contain subcommands with parameters. | A Application Command Option Structure and Subcommands “Required options” | conformance |
| A4 | Choices and autocomplete are exclusive. Check 25 choices, 100-character strings, number bounds, string lengths through 6000 and up to ten attachment filters. | A Application Command Option Type and Choice Structure “max 25” | conformance |
| A5 | Limit the combined name, description and string values to 8000, counting the longest supplied localization per field. | A Slash Commands “longest localization” | conformance |
| A6 | Names unique by app, scope and type. Each scope allows 100 slash commands and 15 each of user and message menus. One global entry point. | A Registering a Command “within each scope” | conformance |
| A7 | Only new registrations consume the 200 daily creates, including bulk registration. | A Registering a Command and Bulk Overwrite “per day” | conformance |
| A8 | PUT replaces all command types in the scope. POST upserts with 201 or 200. GET lists or retrieves, PATCH changes provided fields, DELETE returns 204. | A Endpoints and Updating and Deleting a Command “upserts” | schema, conformance, fuzz |
| A9 | Permissions are decimal strings or null. Check context values and boolean switches. Batch GET omits top-level dictionaries unless requested. | A Application Command Structure and Retrieving Localized Commands “with_localizations” | conformance |
| R1 | Boolean queries accept true, True and 1 or false, False and 0. JSON errors include numeric code and text. | R Boolean Query Strings “True”, E JSON “message key” | schema, conformance |
| R2 | Malformed parsed forms should produce a client error without accepting the event or publishing partial state. | E JSON Error Codes “Invalid form body”, R Error Messages “form error responses” | fuzz |
| X1 | Outgoing webhook registration, ping verification, inline HTTP responses and endpoint removal need a public endpoint. Only gateway-style delivery is emulated. | O Setting Up an Endpoint “PING”, I Receiving an Interaction “mutually exclusive” | not checked |
| X2 | TLS, request headers, authentication, general rate limits, webhook management and third-party webhook formats belong to the HTTP transport or external services. | R HTTP API “User Agent”, W Create Webhook “MANAGE_WEBHOOKS” | not checked |
| X3 | Real authorization, command permission endpoints, permission inheritance, age restrictions, app discovery and installation eligibility need guild and account policy. | A Permissions and Age-Restricted Commands “Administrator” | not checked |
| X4 | Client command picker, locale negotiation and fallback, localized name collisions, focus and partial input validation, stale global command refresh and automatic activity launch require a client UI. | A Autocomplete, Localization and Making a Global Command “read-repair” | not checked |
| X5 | History pagination, search, crossposting, reactions, pins, forwards, bulk deletion, thread and system events are separate routes outside the replaced fakes. | M Get Channel Messages through Unpin Message “newest to oldest” | not checked |
| X6 | Permissions and intent redaction, actual notifications, rich previews, URL deduplication, moderation, Unicode stripping and nonce replay windows require server or client policy. | M Message Structure, Create Message and Embed Limits “enforce_nonce” | not checked |
| X7 | Sticker and theme creation, poll internals, audio inspection, attachment size accounting, media rendering and signed URLs need storage or media services. | R Uploading Files “each file”, M Create Message “25 MiB” | not checked |
| X8 | Automatic select resolution, file extension matching, visual layout recommendations and generated premium labels require client resources. Select fixtures supply resolved data. | C Button Design Guidelines “SKU price”, R File Type Filtering “extension” | not checked |

### Undocumented choices and limits

| Option | Default and alternatives |
|---|---|
| `late_code` | A retry after three seconds gets 400 / 40060 by default or 404 / 10062. |
| `expired_code` | After expiry choose 404 / 10015 (default) or 401 / 50027. |
| `inclusive` | Include the exact three- and 900-second instants by default. False excludes them. Both start at event creation. |
| `loading_get` | Return the loading message by default. False returns unknown message until completion. |
| `count_completion` | The compatibility edit consumes no new slot by default. True counts the POST toward five. |
| `modal_updates` | Forms opened by components accept 6 and 7 by default. False disallows these updates. Forms without source messages have nothing to edit. |
| `callback_types` | Override the allowed list per event type. The default matrix is ping → 1, command → 4/5/9, component → 4/5/6/7/9, autocomplete → 8, submission → 4/5 plus source updates. Feature flags `activities` and `monetized` add 12 and 10 for commands, components and submissions. The docs give restrictions and uses, without a complete cross-product. |
| `legacy_modal` | False requires modern label wrappers for inputs. True also allows one text input in a legacy action row. The overview's older text-only description conflicts with the current component tables and modal guide. |
| `accept_null_content` | False follows the non-nullable string on create. True treats explicit null as omitted. The strict expected failure records discord.py sending null on file-only callbacks. Live acceptance is unknown. |
| `daily_window` | Seconds offset for the start of each accounting day, default zero. Global registrations use a separate scope. Discord does not specify a reset epoch here. |

Duplicate delivery is explicitly documented under Consistency. A test chooses the number and order of deliveries. There is no random duplication. Relative fixture clocks use Unix time 1700000000 as a base for generated IDs. Tests needing wall-clock snowflakes pass Unix seconds. Status and code combinations on malformed inputs, precedence of concurrent errors, textual error details, command ID reuse on upsert, and the presence of optional callback fields are fixture conventions. Do not infer server guarantees from them.

The command-name check approximates Thai and Devanagari script properties using Unicode names. Character counts use Python code points. The fake checks common option and component fields, without exhaustively rejecting unknown keys or checking every optional media field, localization, emoji or nested resolved entity. It treats metadata supplied by a multipart parser as the attachment description, with a placeholder URL and a default size of zero. It cannot verify a binary upload from parsed JSON alone. Poll bodies are opaque. Message contents and component tokens are snapshots, without subsequent client rendering, network delivery guarantees, or external account state. The route handler accepts pre-authorized calls. A negative test can examine recorded violations or replace a transport response.

### Model and evidence

`Interactions.tla` models one application command and a user-only installation. The client chooses freely among immediate public and private messages, both defers, a bodyless HTTP success variant, a forbidden update, original GET/PATCH/DELETE, and public or private POST. Each request remains available before acknowledgement and after expiry. The three age classes are separated by the two documented deadlines. Content distinguishes absent, loading, initial text and edited text. Five distinct follow-ups suffice to reach the real quota and repeatedly attempt a sixth. The model retains the count, abstracting away follow-up IDs and their bodies after creation. The stored original and each output distinguish identity, visibility and text. Other callback families, command sync and components have example and schema checks outside this model.

| Property | Meaning | Breaking mutation |
|---|---|---|
| Once (I1) | Acknowledged interactions reject all later callbacks | Admit retries |
| Prompt (I2) | No change of acknowledgement after the deadline | Accept late answers |
| Valid (I3) | No webhook success before acknowledgement or after expiry | Keep expired tokens valid |
| Body (I4) | Successful callback without the query flag returns 204 | Return 200 |
| Delete (F1) | A successful deletion removes the original | Retain it |
| PrivateReply (F2) | Completing a defer preserves privacy and quota | Adopt the new privacy flag |
| Limit (F3) | At most five new follow-ups | Permit six |
| Expires (I3) | Every execution reaches expiry under weak fairness of time only | Drop clock fairness |

TLC 2026.12.27 checks 19,861 generated states, 1,706 distinct states, depth 11, in 2 seconds. All eight independent mutations violate their target properties. No client fairness is assumed. The model cannot establish that a client eventually answers.

`model.py` checks the complete set of enabled inputs at every node. It factors identical successor rows only after comparing every edge. The text graph has an output dictionary and 153 rows. Each row gives age, acknowledgement, original, privacy, count, possible previous outputs, then output/target pairs. The previous output remains part of the node. The pytest replay traverses from the initial state, compares the entire projected store and result on each of 19,860 edges, and requires exact input-set equality and reachability of every recorded node. Each numbered input occurs. This is two-way agreement for a deterministic abstraction. It is not an unbounded refinement proof.

The long Hypothesis profile passes 500 adjacent-float deadline cases, 500 parsed-form cases, 500 multi-token traces, 75 real discord.py memory/loopback comparisons with concurrent replies and file uploads, and 75 races between separate HTTP clients. The short profile uses 40/40/40/6/6 examples. The adapters compare requests by method, route and status, check payload shapes, compare stored messages and uploaded bytes, and check results returned to the library. `mutate.py` changes one source site per run in an isolated module. The deterministic tests kill 124 of 124 selected changes. This measures those changes only.

## Running the checks

From the repository root with the test and voice extras installed, run `python -m pytest tests/test_fakes_interactions.py tests/test_fakes_interactions_fuzz.py`. Set `INTERACTIONS_LONG=1` and add `--hypothesis-show-statistics` for the long profile. Real library tests require Python 3.10 or newer.

From `specs/fakes-interactions`, run `python model.py /path/to/tlc.py` to regenerate the graph, then repeat with `--mutate` to check the eight counterexamples. The runner must support `--heap` and `--all`. Run `python mutate.py` for Python mutations. The committed graph keeps Java out of pytest.

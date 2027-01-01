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
    assert api.handle('POST', callback, {}, defer, now)[0] == 204
    hook = f"/webhooks/{event['application_id']}/{token}"
    status, _, answer = api.handle('POST', hook, {}, {'content': 'ready'}, now)
    assert status == 200 and answer['flags'] == 64
    assert answer['id'] == api.responses[token].original
```

`deliver`, `replay`, `click` and `submit` return snapshots for a gateway driver. Deliver a snapshot any number of times. The `events` list holds public message dispatches for the test to release in any order. Use the transport to gate a request before calling the handler, or to hold, replace or lose its returned reply after the write. Both test adapters exercise JSON and multipart. Only the memory adapter tests a delayed reply and a connection reset after a write. General fault scripts, connection handling and rate limits belong to the HTTP fake.

### Real client and wall-clock time

A relative clock produces fixture snowflakes dated from November 2023. Real hybrid command contexts compare those timestamps against wall time and can send a channel message after deciding the interaction has expired. Use the same Unix clock for delivery and the transport. Run from the repository root with tests on PYTHONPATH. This example uses the in-memory adapter from the tests.

```python
import asyncio
import time
from unittest.mock import patch
import aiohttp
import discord
from discord.http import Route
from fakes.interactions import Interactions
from test_fakes_interactions_fuzz import Memory

async def example():
    with Interactions() as api:
        session = Memory(api, time.time)
        with patch.object(aiohttp, 'ClientSession', return_value=session), patch.object(Route, 'BASE', 'http://memory.invalid'):
            async with discord.Client(intents=discord.Intents.none()) as client:
                await client.login('fixture')
                event = api.deliver(time.time)
                interaction = discord.Interaction(data=event, state=client._connection)
                assert not interaction.is_expired()
                await interaction.response.send_message('hello')
                assert (await interaction.original_response()).content == 'hello'

asyncio.run(example())
```

### Transport and message ownership

Standalone channel POST and the REST transport use the same MessageStore nonce rule. During the fake's reuse interval, a valid enforced retry returns the active result in its original channel without another event. A deleted original or a retry in another channel gives 404 / 10008. A retry after expiry creates a new message.

Mounting `Interactions` on the HTTP fake leaves their message stores separate. For a shared history, route message operations through one owner or pass the same `MessageStore` to the code that performs both sets of writes. Mounting alone does not share IDs or events. `Ids` passed to both shares the IDs, and `server.link(api.store, rest.store)` of the gateway fake sends the events of both to the bots.

The mount calls `handle(method, path, query, body, now, files=None)`. Each key in `files` is the string index from a multipart field such as `files[0]`. The value is a pair of filename and bytes. Metadata may be omitted on a file-only create. When supplied, each attachment ID must refer to one part or a retained attachment. The byte length determines size. The parser owns wire limits, including the 25 MiB channel POST request limit. Message rules enforce each file's limit, default 20 MiB, with the event's `attachment_size_limit` taking precedence. The test loopback server disables the framework's 1 MiB default.

`fakes.messages.MessageStore` owns serialized messages, source context, default mention categories, hidden embeds and dispatch snapshots. Call `write(data, at, channel, new_id, author=..., fields=..., files=...)` for creation. Pass the same store's `previous` message for an edit. The ID allocator takes seconds. The caller supplies the effective author after any username and avatar overrides, resolved channel or thread ID, extra response fields, allowed flag mask and mention defaults. The caller handles authentication, component eligibility and whether `wait` returns the message or a 204. Use MessageStore.send for nonce-aware channel creates. Register test sticker items in MessageStore.stickers before using their IDs. Pass `incoming=True, allow_stickers=False` for incoming webhook field rules and `interactive=False` for non-application webhooks. Regular messages and type 1 incoming webhooks use `ALL_MENTIONS`. Application webhook type 3 uses `("users",)`. Malformed message fields raise `Invalid`. The store accepts null create content by default, with `allow_null=False` for strict checks. The store never reads the clock, resolves a URL or chooses a transport. Use `delete(message)` to remove both the message and its private source information.

`fakes.forms.encode(headers, data)` serializes the in-memory request. `decode(headers, raw)` returns the parsed body and indexed file bytes for either transport. A multipart header that cannot be parsed is refused with 400. A filename without its closing quote is accepted. `oversized(method, path, size)` checks the encoded channel POST length. A mounted handler needs the original bytes of every part and must receive uploads within the interaction's own allowance. An unconditional 20 MiB transport limit can reject a valid 21 MiB upload when the event permits 25 MiB.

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
| P | [resources/application](https://docs.discord.com/developers/resources/application.md) | `d82459bd061fd3a5c74132144dd516dfa53bf6c695a0414febfc21d5eb5d5ecf` |
| Q | [resources/poll](https://docs.discord.com/developers/resources/poll.md) | `9a3843ece59d37714795bbb7fcfbec4cafec09c29b317d8d903100dee8d257ca` |

## Rule table

Each row groups related observations. Counts overlap. TLC applies only to the input types and fields called out below. Conformance includes graph replay and direct request examples. Schema checks use the shared field tables plus assertions specific to these routes. Fuzz denotes generated inputs. Each row describes the part checked. X rows and the limits below identify omissions.

| ID | Observable rule | Page and section | Check |
|---|---|---|---|
| I1 | One acknowledgement per interaction. TLC checks serialized retries. Loopback races check simultaneous attempts. A retry can get 40060. | E JSON Error Codes “already been acknowledged” | TLC, conformance, fuzz |
| I2 | The first answer must arrive within three seconds. Missing the deadline invalidates the token. TLC uses age buckets and fuzz checks the endpoints. | I Interaction Callback “3 seconds” | TLC, conformance, fuzz |
| I3 | The webhook token lasts 900 seconds. TLC checks eventual expiry under clock fairness. Fuzz checks exact boundaries. | I Followup Messages “15 minutes” | TLC, conformance, fuzz |
| I4 | For type 4 or 5, the callback returns 204 without a body or 200 with response metadata when requested. A type 4 result includes the message. TLC uses the 204 variant only for a public type 4. | I Create Interaction Response and Interaction Callback Resource “204” | TLC, conformance, schema |
| I5 | Ping takes 1, autocomplete takes 8. Commands and components can open 9. Source edits 6 and 7 need a component or a submission with its message. 10 requires monetization, 12 Activities. | I Interaction Callback Type “Only valid” and O Modals “commands or message components” | conformance, schema |
| I6 | Autocomplete allows at most 25 choices. | I Autocomplete “choices” | conformance |
| I7 | A type 5 defer creates a loading message. TLC distinguishes public and ephemeral defers. Direct checks reject other client flags. | I Messages “only valid” | TLC, conformance |
| I8 | Callback path pairs an interaction ID and its token. Each event supplies version 1, permissions, owners, size limit, locale and typed data as applicable. Guild events use member, DMs use user. | I Interaction Structure and Interaction Callback “unique token” | schema, conformance |
| I9 | The caller can omit, repeat or reorder deliveries. Replaying an event preserves its ID and original deadline. | R Consistency “up to N times” | conformance |
| I10 | Clicks and the resulting modal submissions carry the source message. A modal opened by a command has none. A modal can be submitted again until one of its submissions is answered, which closes it. Discord doesn't document that, but [an issue](https://github.com/discord/discord-api-docs/issues/5510) describes it. Reply metadata identifies the triggering interaction. | I Interaction Structure “triggered by components”, M Message Interaction Metadata “triggering_interaction_metadata” | schema, conformance |
| I11 | Disabled controls cannot be clicked. Buttons and selections report their custom ID, with values on selects. Modal answers preserve the control hierarchy. | C Button and String Select Interaction Response Structure “values”, U Displaying a Modal “Labels” | schema, conformance |
| I12 | Login returns a bot user and an application. The numeric activity bit also appears in the string form. | P Application Flags “full set of flag bits”, R Snowflakes “strings” | schema, conformance |
| I13 | A component update can acknowledge without loading or return an edited message with resource type 7. Activity replies use type 12 and identify the instance. | I Interaction Callback Resource “activity_instance” | schema, conformance |
| I14 | Clicks inherit source channel, locale, guild, actor and installation unless overridden. The installation determines quota. A private message restricts its actor. | I Interaction Structure and Authorizing Integration Owners “installation context”, M Message Flags “only visible” | conformance |
| I15 | Command replies preserve the resolved user target or the reference and resolved message target. Click replies identify the interacted message. | M Message Interaction Metadata “interacted_message_id” | schema, conformance |
| I16 | Generated multi-token traces check distinct callback paths, distinct stored message IDs and reuse of the loading ID for completion. | R Snowflakes “unique” | fuzz |
| F1 | Read, replace fields of and delete the original. Deletion returns 204 and later lookups fail. | I Get, Edit and Delete Original Interaction Response “@original”, E JSON Error Codes “Unknown message” | TLC, conformance |
| F2 | The first POST after a type 5 defer edits a still-loading message in place. The original visibility wins. Later sends are independent. | I Create Followup Message “ephemeral flag will be ignored” | TLC, conformance, fuzz |
| F3 | A sole user installation has a maximum of five follow-ups. The next fails with 40094. Only this installation is modeled. Direct tests also check other installations. | I Create Followup Message “5 followup messages”, E JSON Error Codes “maximum number of follow up messages” | TLC, conformance, fuzz |
| F4 | The acknowledged webhook accepts follow-up POST and returns a message even for wait=false. The graph covers POST before and after acknowledgement for types 4 and 5. | I Create Followup Message “always true” | TLC, conformance, fuzz |
| F5 | Follow-ups reject the `thread_id` query and `username` and `avatar_url` body fields. The unmodelled `thread_name` field is ignored. | I Create Followup Message “not supported” | conformance |
| F6 | Numeric GET, PATCH and DELETE operate on messages owned by the token. Deleting a follow-up does not replenish the counter under the quota convention. | W Get, Edit and Delete Webhook Message “same token”, I Followup Messages “5 followup messages” | conformance |
| C1 | Custom IDs are unique, length 1–100. Component IDs are unique 32-bit integers, generated sequentially around explicit IDs, including for zero. | C Anatomy of a Component “generated sequentially” | conformance |
| C2 | Legacy messages have up to five rows. Each row contains up to five buttons or one select. V2 rows also support overflow menus. | C Action Row and Legacy Message Component Behavior “5 action rows” | conformance |
| C3 | Button style determines custom ID, URL or SKU. Link and premium buttons send no event. Labels allow 80 characters and URLs 512. | C Button “Premium buttons” | conformance |
| C4 | Select menus check option type and placement, at most 25 choices, 100-character option strings, 150-character placeholders, min/max and defaults. | C String Select through Channel Select “max 25” | conformance |
| C5 | Modals take a 1–100 character ID, title up to 45 and 1–5 top-level controls. A label wraps one input. Disabled is invalid. | I Modal “1 and 5”, C Label “component” | conformance |
| C6 | Text inputs use style 1 or 2, lengths and values up to 4000, placeholder up to 100. | C Text Input “max 4000” | conformance |
| C7 | V2 permits 40 total components, 4000 text characters, sections with 1–3 text children plus accessory, galleries of 1–10, attachment references, separators and non-nested containers. | C Component Reference, Section through Container “40 total components” | conformance |
| C8 | Collapsibles have 1–10 nonempty items, cannot nest, and their item wrappers do not count. Overflow groups allow 1–8 actions in total. | C Collapsible and Overflow Menu “across all groups” | conformance |
| C9 | Upload controls allow up to 10 files and filters. Radio groups take 2–10 options, checkbox groups 1–10. Single checkbox answers are boolean, color values 24-bit. | C File Upload through Color Picker “RGB integer”, R File Type Filtering “dot-prefixed” | schema, conformance |
| C10 | Select defaults must match the entity kind. Optional controls allow zero minimum. Checkbox and choice defaults are boolean and a single checkbox cannot be required. | C User Select, Role Select, Radio Group and Checkbox “selected by default” | conformance |
| M1 | Message create needs a body, with at most 2000 content characters. Empty sends fail with 50006. Required message fields include nullable edit time. | M Create Message and Message Structure “2000 characters”, W Execute Webhook “at least one” | schema, conformance, fuzz |
| M2 | Creation flags depend on route. Updates can toggle embed suppression and set V2 permanently. V2 excludes non-empty content, embeds, polls and stickers. Files are allowed ([measured](../discord-behaviour.md#rest) for webhooks, against the documentation). V2 messages have an empty `attachments` list. | M Message Flags and Edit Message “can only be set”, W Edit Webhook Message “only be set” | conformance |
| M17 | [Create Message](https://docs.discord.com/developers/resources/message.md#create-message) and [Execute Webhook](https://docs.discord.com/developers/resources/webhook.md#execute-webhook) forbid providing legacy fields with V2. In channel creation measurements on 2026-12-30, flag 32768 and one text display returned 200 with empty or null content, empty or null embed and sticker ID lists, null poll, or all three empty values together. Only non-empty content and embeds were refused in those probes (400 / 50035, `MESSAGE_CANNOT_USE_LEGACY_FIELDS_WITH_COMPONENTS_V2`). The fake assumes the same empty-value behavior for follow-ups and incoming webhooks. Neither webhook was measured. Both reject `sticker_ids` even when empty or null because it is an unsupported webhook field. | M Create Message and W Execute Webhook “can only contain”, supplied channel measurements | conformance |
| M3 | Up to ten rich embeds. Trimmed field caps are 256/4096 for title/description, 25 fields with 256/1024 names/values, footer 2048, author 256, total 6000. | M Embed Limits “6000 characters” | conformance |
| M4 | Recompute mentions on content edits. Application webhook defaults allow users only. Explicit user and role lists allow 100 IDs each and conflict with parsing the same category. | M Allowed Mentions “mutually exclusive”, W Edit Webhook Message “from scratch” | conformance |
| M5 | Channel reads are scoped by channel. Private responses are hidden from public events. Public writes queue create, update and delete events. | M Message Flags and Create, Edit and Delete Message “only visible” | conformance |
| M6 | Nonces allow up to 25 characters. With `enforce_nonce: true`, both adapters replay a valid same-channel send or refuse a missing or different-channel original. Ordinary replies reference an existing non-system message unless the sender opts out of missing-target failure. | M Create Message and Message Reference Structure “fail_if_not_exists” | conformance |
| M7 | Up to ten attachments, 1024 characters of description. Retain by ID on edit. Both adapters preserve multipart file bytes regardless of media type and parse payload_json. | E JSON Error Codes “attachments”, M Attachment Structure “1024 characters”, R Editing Message Attachments “included” | schema, conformance, fuzz |
| M8 | Voice messages have one attachment, waveform and duration, no other content and no edits. | M Voice Messages “cannot be edited”, E JSON Error Codes “supporting metadata” | conformance |
| M9 | Only a deferred response can acquire a poll through an edit. Subsequent edits to a message with a poll fail with 520003. | W Edit Webhook Message “deferred interaction response”, Q Poll Endpoints “cannot be edited”, E JSON Error Codes “520003” | conformance |
| M10 | One to three sticker IDs can supply message content. Voice and V2 messages exclude stickers. Sticker items have placeholder names and format. | M Create Message “up to 3”, Voice Messages “stickers” | conformance |
| M11 | New attachment IDs match multipart indices. Byte count determines size. A spoiler sets bit 3. More than ten attachments gives 30015. File components require an uploaded filename, and come back with the link, ID, name and size of that attachment, the last one if several have the name. Discord refuses this link in a request. An edit without components looks up the names again. If the file is gone, the component comes back with `attachment://`, without name and size ([measured](../discord-behaviour.md#rest)). | M Attachment Request Structure “is_spoiler”, R Uploading Files “20 MiB”, E JSON Error Codes “30015”, C File “attachment://” | conformance, schema |
| M12 | Mention defaults follow the stored message across edit routes. Validate explicit ID lists even when no text changes. Suppression hides rich embeds on both dispatch and HTTP while preserving them for later edits. | M Allowed Mentions “default”, Message Flags “serializing” | conformance |
| M13 | Poll creation projects the question, answer IDs and media, UTC expiry, layout 1, multiselect flag and empty in-progress results. Limits are 300 question characters, 55 per answer, 10 answers and 32 days. The default for null or omitted duration is 24 hours. Discord discards fractional hours before checking the range. | Q Poll Create Request, Media, Answer and Results “answer_counts” | schema, conformance |
| M14 | Nullable edits clear content, embeds, components, attachment lists and suppression. Null allowed mentions select the source default. Without a list, uploads [replace](../fakes-http/README.md#measured-defaults) the files. Explicit attachment lists select retained and new parts by ID. | M Edit Message and W Edit Webhook Message “appended”, “nullable” | conformance |
| M15 | Separate text displays cannot complete each other's user, role or everyone mentions. Reply mentions include the stored target author when requested. | M Allowed Mentions “replied_user”, C Text Display “content” | conformance |
| M16 | Channel POST bodies have a 25 MiB encoded limit. File-only forms and individual form fields work with no payload_json. The transports reject conflicting form fields and payload_json. | M Create Message “25 MiB”, R Uploading Files “payload_json” | conformance |
| A1 | Names are 1–32 characters. Slash and option names require lowercase where available. Menu names allow case and spaces. Descriptions are 1–100 or empty for menus. | A Application Command Naming and Structure “lowercase variant” | conformance, schema |
| A2 | Only slash commands have options. Entry points are global and handler selection requires Activities. | A Registering a Command and Application Command Structure “PRIMARY_ENTRY_POINT” | conformance |
| A3 | Each level has at most 25 distinct option names. Required arguments precede optional ones. Groups can contain subcommands with parameters. | A Application Command Option Structure and Subcommands “Required options” | conformance |
| A4 | Choices and autocomplete are exclusive. Check 25 choices, 100-character strings, number bounds, string lengths through 6000 and up to ten attachment filters. | A Application Command Option Type and Choice Structure “max 25” | conformance |
| A5 | Limit the combined name, description and string values to 8000, counting the longest supplied localization per field. | A Slash Commands “longest localization” | conformance |
| A6 | Names unique by app, scope and type. Each scope allows 100 slash commands and 15 each of user and message menus. One global entry point. | A Registering a Command “within each scope” | conformance |
| A7 | New registrations consume the 200 daily creates per guild, including bulk registration. A global allowance is optional. | A Registering a Command and Bulk Overwrite “per day, per guild” | conformance |
| A8 | PUT replaces all command types in the scope. POST upserts with 201 or 200. GET lists or retrieves, PATCH changes provided fields, DELETE returns 204. Wire fuzz exercises a single-command PUT. | A Endpoints and Updating and Deleting a Command “upserts” | schema, conformance, fuzz |
| A9 | Member permissions are ASCII decimal strings or null. Global create and edit accept nullable dm_permission and require boolean default_permission when present. An unset dm_permission is omitted from results. | A Create and Edit Global Application Command “?boolean”, Application Command Structure “boolean” | schema, conformance |
| A10 | Options restrict channel filters to CHANNEL. Attachment filters normalize dot extensions to lowercase. | A Application Command Option Structure “channel_types”, R File Type Filtering “lowercase” | conformance |
| A11 | Command localization maps accept supported locales or null. List requests remove dictionaries recursively unless requested, selecting a matching locale for options and choices. Translations identical to the default are ignored. | A Retrieving Localized Commands “with_localizations”, R Locales “Locale” | conformance |
| A12 | Guild results exclude DM, installation and context settings. Global and guild requests validate supplied values before projection. Single and bulk requests accept null integration_types, contexts and default_member_permissions by default. Text in place of a list or a nondigit permissions string receives 400 / 50035. Scope and type matching on overwrite are configurable. | A Application Command Structure “globally-scoped”, Bulk Overwrite Guild Application Commands “if known”, supplied measurements of 2026-12-30 | schema, conformance, fuzz |
| R1 | Boolean queries accept true, True and 1 or false, False and 0. JSON errors include numeric code and text. | R Boolean Query Strings “True”, E JSON “message key” | schema, conformance |
| R2 | Generated parsed forms check reply shape. When a request is rejected, the token remains unacknowledged and no message, command or event is published. Generated cases do not independently decide validity. | E JSON Error Codes “Invalid form body”, R Error Messages “form error responses” | fuzz |
| X1 | Outgoing webhook registration, ping verification, inline HTTP responses and endpoint removal need a public endpoint. Only gateway-style delivery is emulated. | O Setting Up an Endpoint “PING”, I Receiving an Interaction “mutually exclusive” | not checked |
| X2 | TLS, request headers, authentication, general rate limits, webhook management and third-party webhook formats belong to the HTTP transport or external services. | R HTTP API “User Agent”, W Create Webhook “MANAGE_WEBHOOKS” | not checked |
| X3 | Real authorization, command permission endpoints, permission inheritance, age restrictions, app discovery and installation eligibility need guild and account policy. | A Permissions and Age-Restricted Commands “Administrator” | not checked |
| X4 | Client command picker, locale negotiation and fallback, localized name collisions, focus and partial input validation, stale global command refresh and automatic activity launch require a client UI. | A Autocomplete, Localization and Making a Global Command “read-repair” | not checked |
| X5 | History pagination, search, crossposting, reactions, pins, forwards, bulk deletion, thread and system events are separate routes outside the replaced fakes. | M Get Channel Messages through Unpin Message “newest to oldest” | not checked |
| X6 | Permissions and intent redaction, actual notifications, rich previews, URL deduplication, moderation and Unicode stripping require server or client policy. | M Message Structure, Create Message and Embed Limits “enforce_nonce” | not checked |
| X7 | Sticker assets and themes, audio inspection, media rendering and signed URLs require a parser, storage or media services. | R Uploading Files “each file”, M Create Message “25 MiB” | not checked |
| X8 | Automatic select resolution, file extension matching, visual layout recommendations and generated premium labels require client resources. Select fixtures supply resolved data. | C Button Design Guidelines “SKU price”, R File Type Filtering “extension” | not checked |
| X9 | Unknown component keys, emoji, optional accessory and media fields, all client-side default combinations and resolved-entity cross checks lack complete validators. | C Component Reference “optional”, I Resolved Data “partial” | not checked |
| X10 | Command localization fallback and collisions, arbitrary script properties, all subcommand mixtures and library translation behavior need client or Unicode rules outside the implemented checks. | A Localization and Application Command Naming “localized”, R Locales “Language Name” | not checked |
| X11 | Many message options are outside the tested routes, including forwarding snapshots, shared themes, author permissions and attachment media properties. | M Message Reference and Attachment Structure “media”, W Execute Webhook “avatar_url” | not checked |
| X12 | The full combination of simultaneous validation errors, optional response fields, message subtype metadata, selection results and malformed query bodies is outside the finite examples. | I Interaction Callback Object “optional”, E JSON Error Codes “Invalid Form Body” | not checked |
| X13 | Poll voting, final tallies, forced expiration and retrieval of voters require poll state and endpoints outside message creation. The fixture keeps the initial vote snapshot. | Q Poll Results and Poll Endpoints “final” | not checked |

### Undocumented choices and limits

| Option | Default and alternatives |
|---|---|
| `late_code` | A retry after three seconds gets 400 / 40060 by default or 404 / 10062. |
| `expired_code` | After expiry choose 404 / 10015 (default) or 401 / 50027. |
| `inclusive` | Include the exact three- and 900-second instants by default. False excludes them. Both start at event creation. |
| `loading_get` | Return the loading message by default. False returns unknown message until completion. |
| `count_completion` | The compatibility edit consumes no new slot by default. True counts the POST toward five. |
| `use_deleted_snapshot` | False rejects submission after source deletion with `Invalid` (404 / 10008). True carries the click snapshot. It cannot revive or update a deleted message. |
| `allow_blank_optional` | True permits an empty string in an optional text field with a positive minimum length. False applies the minimum to blanks as well. |
| `legacy_modal` | False requires modern label wrappers for inputs. True also allows one text input in a legacy action row. The overview's older text-only description conflicts with the current component tables and modal guide. |
| `accept_null_content` | True treats explicit null as absent on create. False enforces the optional string field. Edits can clear content. |
| `numeric_original` | True allows access by original message number, including a completed defer. False requires `@original`. This is independent of quota. |
| `pre_ack_code` and `post_after_delete` | A pre-acknowledgement webhook returns 404 with code 10015 by default, or another configured code. POST after deletion creates a new follow-up by default. False returns unknown message. |
| `bulk_match_name` and `bulk_change_type` | PUT matches missing IDs by type and name by default. False allocates new IDs. Supplied IDs must exist in the scope. Reusing one for a different type is rejected by default. True permits a type change. |
| `global_daily_limit` | The 200-create allowance applies per guild and day. True applies it separately to the global scope. Fixture days begin at UTC midnight. |
| `accept_null_contexts` | True treats explicit null contexts and integration types as omitted, in line with the supplied sync measurements. False requires lists. Nullable member permissions remain valid in both modes. |
| `ignore_guild_contexts` | True validates supplied global settings before omitting them from guild results. False rejects the keys after null normalization. Guild bulk parameters and global field scope differ in the tables. |
| `locale` | None omits localized projections. A matching locale chooses translated fields on list requests. No locale negotiation is simulated. |
| `callback_details` | True includes optional message details in callback metadata. False returns only interaction ID and type there. |
| `channel_contexts` | Ordinary channel posts default to a bot DM when clicked. Supply a mapping from string channel IDs to delivery keywords for guilds and installation owners. Click overrides take precedence. |

Duplicate delivery is documented under Consistency. The fixture chooses when to deliver or replay an event. Relative fixture clocks use Unix time 1700000000 as the base for generated IDs. Character limits count Python code points, with Unicode names approximating Thai and Devanagari script properties. The error and fixture options describe test behavior. They cannot establish how a live server handles undocumented requests.

The fixture accepts source updates for component-triggered modals. Callback combinations beyond explicit documentation use the matrix in I5. Validation reports the first failed check. The reply fixture treats message types 0, 19, 20, 21, 23 and 46 as non-system targets. Forwarding is refused as unmodelled. Polls use positive whole hours, at least one answer, consecutive IDs starting at 1 and empty unfinalized counts. December 2026 and January 1, 2027 REST measurements accepted one answer and durations of 1, 1.4, 1.5 and 1.9 hours. Each of those durations produced a one-hour poll. A duration of 0.5 hours was refused.

The strict expected failure `test_file_only_callback_omits_content` records null content where the callback table lists an optional string. It does not establish production rejection. Default synchronization uses the supplied command measurements. These tests make no live Discord requests.

### Incompatible changes for callers

* V2 creation accepts null legacy lists for supported fields. Multipart decoding preserves every file body as bytes, including nested MIME messages.
* Replace `request` with `handle` and pass file parts separately. Attachment metadata alone cannot invent a file. Sizes come from bytes and excess attachments return 30015.
* Use `MessageStore.write` to seed clickable messages. Code that inserts a dictionary directly into `messages` omits the source and hidden embed data. Public events and stored dictionaries now hide suppressed embeds. Component clicks inherit source context and actor.
* The answer to a command has the deprecated `interaction` field beside `interaction_metadata`, with the full name of the subcommand. Answers to components don't have it, as documented. The documentation is silent on follow-ups and answers to modals, and here they don't have it.
* Strict null-content checks require `accept_null_content=False`. Numeric original routes default to enabled, independently of `count_completion`. `Response.followups` contains only distinct follow-ups.
* Invalid edit flags, mention IDs, sticker counts, voice stickers, unbound file components, invalid select defaults and required single checkboxes are rejected. Invalid localization maps, unsupported filters and bulk type changes have stricter checks. Default sync accepts null lists and validates guild settings before dropping them. Set both `accept_null_contexts=False` and `ignore_guild_contexts=False` for strict request checks. Redundant translations are omitted.
* Global daily accounting is opt-in. List responses project nested localizations, extension filters are lowercase and login reports matching flag fields. Graph rows include a request phase.
* Poll responses include expiry and answer IDs in place of request duration. Poll messages cannot be edited. Uploads without a list replace the files. Null edits clear fields, duplicate retained IDs fail and malformed store inputs raise `Invalid`.
* Component text boundaries and reply authors affect mentions. System reply targets and forwarding fail. Deleted modal sources raise `Invalid` by default. Optional empty text is accepted by default.
* The constructor has no `callback_types`, `modal_updates`, `daily_window`, `error_policy` or `upload_limit` switches. Use the event's `attachment_size_limit` for per-interaction upload capacity. The transport owns scripted faults.

### Model and evidence

`Interactions.tla` models one application command and a user-only installation. The client chooses freely among immediate public and private messages, both defers, a bodyless HTTP success variant, a forbidden update, original GET/PATCH/DELETE, and public or private POST. Each request remains available before acknowledgement and after expiry. The three age classes are separated by the two documented deadlines. Content distinguishes absent, loading, initial text and edited text. Five distinct follow-ups suffice to reach the real quota and repeatedly attempt a sixth. The model retains the count, abstracting away follow-up IDs and their bodies after creation. The model distinguishes original versus new resources, visibility and text. It has no numeric identities. The replay independently remembers observed IDs and checks them across edits, deletes and later sends. Other callback families, command sync and components have example and schema checks outside this model.

| Property | Meaning | Breaking mutation |
|---|---|---|
| Exact (I1–I4, I7, F1–F4) | Every operation specifies all six output fields, the entire next store, phase and age. Refusals preserve the store. | Change status, error, resource, text, privacy, acknowledgement, quota, time or phase |
| Once (I1) | Acknowledged interactions reject all later callbacks | Admit retries or permit one identical success immediately after itself |
| Prompt (I2) | No change of acknowledgement after the deadline | Accept late answers |
| Valid (I3) | No webhook success before acknowledgement or after expiry | Keep expired tokens valid |
| Body (I4) | Successful callback without the query flag returns 204 | Return 200 |
| Delete (F1) | A successful deletion removes the original | Retain it |
| PrivateReply (F2) | Completing a defer preserves privacy and quota | Adopt the new privacy flag |
| Limit (F3) | At most five new follow-ups | Permit six |
| Expires (I3) | Every execution reaches expiry under weak fairness of time only | Drop clock fairness |

TLC 2026.12.27 generates 39,709 states and finds 3,411 distinct states at depth 12 in 2 seconds. The request phase toggles on each non-clock input. An identical successful retry therefore differs from temporal stuttering. All 37 model mutations violate the intended property. Nine isolate the individual safety and liveness claims. Another 28 change only the transition relation under Exact. These include 16 independent probes and 12 further changes. Weak fairness applies only to the clock. No eventual answer by a client follows.

The `Exact` contract checks each transition that occurs. Removing an operation entirely can satisfy it vacuously. During export, `model.py` checks that each node enables operations 1–11 plus clock operation 12 until expiry. The export compares enabled inputs and successor sets at every node before sharing rows. Each of 306 rows records age, acknowledgement, original, privacy, quota count, request phase, possible previous outputs and output/target pairs. The previous output remains part of the node. Replay covers all 39,708 edges. It runs the initial node once and every other node from two distinct histories, for 79,404 comparisons. It retains request and event logs and checks the phase against actual request count. Each compares the projected state and result, request alphabet, independent message IDs, returned and stored message dictionaries where present, and public dispatch snapshots. Generated histories draw from all enabled operations at every step, including repeated callbacks, refusals, reads, both visibilities and clock advances. Replay compares each step. The generator samples lengths 1–50. The fake has no history length limit. These checks cover the selected histories. They cannot establish equal successors for every concrete history reaching the same abstract node.

The long Hypothesis profile passes 500 adjacent-float deadline examples, 500 parsed forms, 500 traces across nine tokens, 500 alternate graph histories, 75 concurrent real-client transport comparisons and 75 races on separate connections. Short counts are 40 per generated rule test and six per wire test. Generated traces need not reach quota. Direct tests check the sixth send and deletion accounting. Transport comparisons cover method, path, status, library observations, uploaded bytes, and the residual store after originals have been deleted. They do not compare all intermediate wire bodies. Each asynchronous generated test shares a pytest event loop across its examples. Races freeze protocol time during scheduling. Tests use actual loopback sockets without a guarantee against OS-level setup stalls.

The deterministic mutation script detects all 214 selected changes to the message and interaction modules. One mutation rejects V2 fields by presence instead of value. The set includes 32 probes of copied fields, validation boundaries and alternate histories. Further examples include returning a fourth follow-up under an unknown ID or with the wrong content after alternating privacy, and changing the original ID on a later edit. Mutation counts describe these particular changes only.

### January 1, 2027 REST comparison

The [Discord OpenAPI snapshot](https://github.com/discord/discord-api-spec/tree/860a27080be053cf05dc1a7f810eec5e0631ef43/specs) describes contexts and installation types as unique arrays. Duplicate values in each field gave 400 / 50035 independently on live command create and edit. Bulk replacement uses the schema's uniqueness rule and remains unmeasured. The fake rejects a bad request before changing registrations.

Ordinary channel sends through this adapter share the REST store's validation, null defaults, sticker lookup, nonce rules and reply and author projections. The [REST measurements](../fakes-http/README.md#january-1-2027-rest-comparison) include same-channel nonce replay, cross-channel refusal, validation before lookup, unenforced sends replacing the binding, and retries in either channel immediately after deletion. The lifetime after deletion is unmeasured. V2 component IDs were present in the live response and are already generated by the shared component validator.

The fake normalizes null flags and TTS on new callback messages and follow-ups through the shared message rules. Live incoming webhooks accept these nulls. The callback and follow-up behavior is an unmeasured fixture choice. The interaction graph models callback and follow-up lifecycles. Channel nonces are covered by the separate REST model.

## Running the checks

From the repository root with the test and voice extras installed, run `python -m pytest tests/test_fakes_interactions.py tests/test_fakes_interactions_fuzz.py`. Set `INTERACTIONS_LONG=1` and add `--hypothesis-show-statistics` for the long profile. Real library tests require Python 3.10 or newer.

From `specs/fakes-interactions`, run `python model.py /path/to/tlc.py` to regenerate the graph, then repeat with `--mutate` to check the 37 counterexamples. The runner must support `--heap` and `--all`. Run `python mutate.py` for Python mutations. On shared Windows hosts run mutation commands under the memory guard, for example `python <guard> python mutate.py`. The committed graph keeps Java out of pytest.

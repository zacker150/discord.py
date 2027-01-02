.. currentmodule:: discord

.. |commands| replace:: [:ref:`ext.commands <discord_ext_commands>`]
.. |tasks| replace:: [:ref:`ext.tasks <discord_ext_tasks>`]

.. _whats_new:

Changelog
============

This page keeps a detailed human friendly rendering of what's new and changed
in specific versions.

Fork
----

Removed:

- Breaking change: ``Client.create_guild`` and ``Template.create_guild`` are gone. Discord
  `ended the creation of guilds by bots <https://docs.discord.com/developers/change-log#deprecating-guild-creation-by-apps>`_
  on July 15, 2025. To get a new guild, a user has to create it and
  invite the bot.

Requirements:

- Breaking change: aiohttp 3.11.0 or newer is required, up from 3.7.4. ``pip install`` already
  picks a newer one, unless something else pins an older version.

Messages:

- Behavior change: :class:`AllowedMentions` sends each user or role ID once,
  preserving the order of first occurrence. Discord rejects repeated IDs.
- Behavior change: app command channel options send each channel type once
  when a union annotation includes overlapping channel classes.
  :attr:`app_commands.Parameter.channel_types` also exposes each type once.
- Behavior change: :class:`ui.ChannelSelect` sends each selected channel type
  once.
- Behavior change: :meth:`TextChannel.delete_messages`,
  :meth:`VoiceChannel.delete_messages`, :meth:`StageChannel.delete_messages`,
  and :meth:`Thread.delete_messages` ignore repeated message IDs before choosing
  a delete route and checking the 100-message limit.
- Bug fix: :meth:`TextChannel.delete_messages`, :meth:`VoiceChannel.delete_messages`,
  and :meth:`StageChannel.delete_messages` now pass the audit log reason when
  deleting a single distinct message.

Server moderation:

- Behavior change: :meth:`Guild.create_automod_rule` and :meth:`AutoModRule.edit`
  send each exempt role or channel ID once.
- Behavior change: :meth:`Member.edit`, :meth:`Guild.create_custom_emoji`,
  and :meth:`Emoji.edit` send each role ID once in first-seen order.
- Behavior change: :meth:`Guild.estimate_pruned_members` and :meth:`Guild.prune_members`
  send each role ID once in first-seen order.

Webhooks:

- Return from a webhook call as soon as it has its result. If no requests are left, the
  next call to that :class:`Webhook` or :class:`SyncWebhook` waits until the rate limit
  resets, not the call that used the last one.
- Send a ``User-Agent`` in the format that Discord asks for with webhook requests, unless
  the session has its own.
- Send the requests of :meth:`Webhook.partial` and :meth:`Webhook.from_url` with a ``client``
  through the proxy of that client. They went around it. A webhook with a ``session`` of
  its own doesn't use the client's proxy.
- Apply the rate limit of a webhook to all threads and event loops. Several event loops
  can use one :class:`Webhook`.
- Raise :exc:`HTTPException` for a 429 without a usable ``retry_after``, for example from
  a proxy, instead of a :exc:`KeyError` or :exc:`TypeError`.
- Behavior change: send fetches, edits and deletions of a :class:`Webhook` or
  :class:`SyncWebhook`, and of its messages, again on every platform if the connection is
  lost, up to 5 times in all. A deletion can then raise :exc:`NotFound`, because the first
  try has deleted it already. An edit that is sent again can overwrite one that was made in
  between. :meth:`Webhook.send` isn't repeated in any new case, since Discord can't recognise
  a message that a webhook sends again.
- Accept any JSON body in :exc:`HTTPException`. :attr:`HTTPException.code` is 0 if the
  body has no integer there, and :attr:`HTTPException.text` is always a string.
- Raise :exc:`HTTPException` when a :class:`SyncWebhook` gives up after five tries,
  instead of a :exc:`RuntimeError`.
- Allow a logging handler or response hook to send to the :class:`SyncWebhook` that is in
  use. It waited forever.
- Remove the buttons with ``view=None`` in :meth:`Webhook.edit_message` and
  :meth:`SyncWebhook.edit_message` if the webhook doesn't belong to an application, too.
  They stayed.
- Behavior change: raise the :exc:`RuntimeError` for a closed client at once if a request
  waits, for example for a rate limit. It came only after the wait. That is so for
  interactions, and for a :class:`Webhook` from the client. Such a request was never sent
  later. The error is a :exc:`ClientException` as well now. A :class:`Webhook` with a
  session of its own goes on.
- Raise this error in :meth:`Webhook.partial` and :meth:`Webhook.from_url` with a ``client``
  after :meth:`Client.clear`, too. It was ":exc:`TypeError`: session or client must be
  given".
- Behavior change: raise this error also for the first use of :attr:`Interaction.followup`
  if the client was closed since the interaction arrived. It raised an
  :exc:`AttributeError` after :meth:`Client.clear`, and worked after the next start. The
  response of such an interaction raised an error already. Use :meth:`Webhook.partial` with
  the :attr:`~Interaction.application_id` and :attr:`~Interaction.token` of the interaction
  and the ``client`` to send one after the next login.

Answering interactions:

- Ignore every error of a deletion with ``delete_after`` or ``delay``, as documented,
  not only an :exc:`HTTPException`. A lost connection left an error in the log.
- Set :attr:`Interaction.command_failed` for a failed context menu command, and for a
  hybrid command whose error handler raises.
- Set :attr:`Interaction.command_failed` before the error handlers of a hybrid command run.
  It was still ``False`` in them.
- Run each error handler of an application command once, even if it raises the error
  again. It ran twice.
- Call :meth:`app_commands.CommandTree.on_error` and :func:`.on_command_error` even if
  the command's own error handler raises.
- Raise :exc:`InteractionResponded` if a message or modal of another task is accepted
  while the request is under way. It is an :exc:`HTTPException` too, as before.
- |commands| Send a public :meth:`Context.send <.ext.commands.Context.send>` as a
  follow-up if another task responds to the interaction first. The message was lost.
- |commands| Run the block of :meth:`Context.typing <.ext.commands.Context.typing>` even
  if another task responds to the interaction first.
- |commands| Send a public :meth:`Context.send <.ext.commands.Context.send>` even if a
  timeout or a lost connection hid that Discord had accepted a response. The user saw
  "thinking..." and never got a message.
- |commands| Don't raise from a public :meth:`Context.defer <.ext.commands.Context.defer>`
  if Discord accepted it but the reply was lost, or if another task responds first.

Views and modals:

- Keep a view alive if a task that awaits :meth:`~ui.View.wait` is cancelled, for example
  by :func:`asyncio.wait_for`. Clicks were ignored and the timeout never came.
- Answer clicks on a :class:`ui.View` that is made while no event loop runs, let it
  time out, and return from :meth:`~ui.View.wait` after :meth:`~ui.View.stop`.
- Behavior change: a :class:`ui.Modal` that is made while no event loop runs, for
  example at import time, now times out if it has a ``timeout``. Then
  :meth:`~ui.Modal.on_timeout` runs, and submissions are ignored until the modal is
  sent again. The timeout was ignored before. The default is still no timeout.
- Behavior change: :meth:`~ui.Modal.is_finished` of such a modal returns ``True`` after a
  submission, until the modal is sent again. It can still be sent any number of times.
- Keep the buttons and modals of other views when a view ends. A newer view with the
  same ``custom_id`` stopped working.
- Give each user their own modal if several have one with the same ``custom_id`` open. One
  user's submission could go to the modal of another.
- Answer clicks on a :class:`ui.View` that :meth:`Webhook.send` sent without ``wait=True``
  with that view. If two views had a button with the same ``custom_id``, clicks on the
  older message went to the newer view.
- Behavior change: :meth:`Webhook.send` waits until Discord has saved the message if its
  view has buttons or menus, and raises :exc:`HTTPException` if Discord couldn't save it.
  Without ``wait=True`` it still returns ``None``.
- Give a submission to the right modal if :meth:`InteractionResponse.send_modal` raised
  although the user got the modal, for example because the connection broke. If the user
  had closed an older modal with the same ``custom_id`` before, that one got the text.
- Behavior change: after such an error, the modal listens for its submission and its
  ``timeout`` runs, unless it is certain that Discord refused it.
- Allow :meth:`~ui.View.wait` and :meth:`~ui.View.stop` for a view or modal that an earlier
  event loop waited for, for example before the client was closed and started again with
  another :func:`asyncio.run`. Both raised :exc:`RuntimeError`, and the view stayed.
- Behavior change: a :class:`ui.Modal` also ends if :meth:`~ui.Modal.on_submit` or
  :meth:`~ui.Modal.on_error` fails or is cancelled after the interaction was responded to,
  or may have been. :meth:`~ui.Modal.wait` went on forever. If nobody responded, Discord
  lets the user submit the modal again, so it goes on as before. It also goes on if
  :meth:`~ui.Modal.interaction_check` refused the submission.
- Forget all messages of a view when it ends, not only the last one.
- Keep dynamic items when a view with them ends, if another view has them or they were
  added with :meth:`Client.add_dynamic_items`. They stopped working.
- Keep the bot running with :func:`asyncio.eager_task_factory` if the callback of a
  :class:`ui.DynamicItem` adds or removes dynamic items. A click on it ended
  :meth:`Client.start` with a :exc:`RuntimeError`.
- Behavior change: setting :attr:`~ui.View.timeout` on a view that was sent counts from
  that moment, and 0 means no timeout. A new timeout could come too late, or never.
  In a thread other than the one of the view's event loop, it still counts when the old
  timeout runs out.
- Don't undo changes of a view with an older update of its message while
  :meth:`Interaction.edit_original_response` or :meth:`WebhookMessage.edit` is under way.
- Don't undo changes of a view with an older update of its message while several edits of
  the message are under way.
- Update the view in a reply to an interaction when its message changes, as before 2.7.1.
- Allow editing a message with a received view that has a :class:`ui.File`, for example
  from :meth:`ui.LayoutView.from_message`. Discord refused it.

HTTP requests:

- Send a message again if the connection is lost before Discord's reply arrives, for example
  with :meth:`abc.Messageable.send` or :meth:`Message.reply`. These raised an error although
  the message could be there. Discord recognises the message by its ``nonce`` for a few
  minutes, and doesn't post it again in that time. To repeat such a call yourself, pass the
  same ``nonce`` again.
- Behavior change: stop sending a message again 240 seconds after the first try that Discord
  may have handled, since Discord forgets the ``nonce`` after a few minutes. The call raises
  the error of that try, for example a :exc:`DiscordServerError`.
- Behavior change: send fetches, edits and deletions again on every platform if the
  connection is lost, up to 5 times in all. A deletion can then raise :exc:`NotFound`,
  because the first try has deleted it already. An edit that is sent again can overwrite one
  that was made in between. Requests that create something else, for example a thread or a
  channel, aren't repeated in any new case, since a second try could create another one.
- Behavior change: raise the error of the lost connection and not :exc:`RateLimited` if the
  next try would have to wait for longer than ``max_ratelimit_timeout``, since Discord may
  have carried out the first one. For a message, this also holds after a
  :exc:`DiscordServerError`.
- Raise :exc:`HTTPException` for a 429 without a usable ``retry_after``, instead of
  waiting forever or raising a :exc:`KeyError`. Ignore times in the rate limit headers
  that are not finite numbers.
- Respect the global rate limit before every try, also if several requests were told
  about it. A client no longer hangs if the request that waited for the global limit was
  cancelled. A global rate limit never raises :exc:`RateLimited`, as documented.
- Return from a request as soon as it has its result. If no requests are left in a
  bucket, the next request waits, not the one that used the last one. A cancelled
  request ends at once and no longer delays others.
- Raise :exc:`RateLimited` only if no requests are left, and for all requests that would
  have to wait for longer than ``max_ratelimit_timeout``.
- Remember a used up bucket until its window ends, even if that takes over 5 minutes.
- Use the rate limit headers of every reply, also of a 429 and of a reply whose body never
  arrives. Retry only when the bucket has requests left.
- Send refused requests first, and let one of them find out what is left. Calls fail far
  less often if several processes use one token.
- Ignore the rate limit headers of late replies, which are about a window that is over.
- Send each request as soon as Discord accepts it in buckets that free one request at a
  time, which most do. ``max_ratelimit_timeout`` is compared with the time until then.
- Count the requests of all routes that share a bucket together. Requests that wait for
  either route move to the shared limit.
- Behavior change: don't send a request any more that waits, for example for a rate
  limit, when :meth:`Client.close` has finished its cleanup. It raises a
  :exc:`RuntimeError` at once. Before, it waited until the limit was over. Then a client that had
  been started again sent it, for example an old message, and otherwise it raised
  ":exc:`RuntimeError`: Session is closed" or an :exc:`AttributeError`. The next start
  still knows the rate limits. Discord may have carried out a request that raises this, for
  example if the reply arrives just when the client is closed.
- Behavior change: don't go on with a call after the client was closed and started again.
  The next start no longer deletes a message because of an earlier ``delete_after``, and it
  doesn't edit a list for a call that waited for an earlier edit of that list, like
  :meth:`Message.add_files`. :meth:`TextChannel.purge` and iterators such as
  :meth:`abc.Messageable.history` raise the :exc:`RuntimeError` instead of continuing, and
  :meth:`abc.Messageable.typing` stops typing.
- Behavior change: raise this :exc:`RuntimeError` for any request on a closed client, also
  after :meth:`Client.clear`, or if the client has never logged in. Those raised an
  :exc:`AttributeError`, and so did :meth:`Asset.read` after :meth:`Client.clear`. The error
  is a :exc:`ClientException` as well now, so ``except discord.DiscordException`` catches it.
- Behavior change: end a :func:`tasks.loop <discord.ext.tasks.loop>` with this error if it
  waits for a request when the client is closed. It went on after the next start. The next
  login doesn't start it again, so the bot has to do that if the loop isn't running, for
  example in :meth:`Client.setup_hook`.

Lists that Discord sends in pages:

- Return the pins in the right order from :meth:`abc.Messageable.pins` with
  ``oldest_first=True`` if there are more than 50. Only each page was in order. The first
  message now comes once all pages are there, as Discord lists the newest pins first.
- Return all users from :meth:`PollAnswer.voters`, :meth:`Reaction.users` and
  :meth:`ScheduledEvent.users` without a ``limit``. They stopped at the number that the
  library knew, which can be too low.
- Return each user once from :meth:`ScheduledEvent.users` if there are more than 100. Some
  came twice and others never. ``before`` together with ``after`` raised a :exc:`TypeError`.
- Behavior change: :meth:`ScheduledEvent.users` returns users in order of ascending ID with
  ``after`` or ``oldest_first=True``, and of descending ID with only ``before`` or with
  ``oldest_first=False``. Up to 100 users came the other way round.
- Behavior change: :meth:`Guild.fetch_members` returns at most ``limit`` members. With 1000,
  the default, or more, it returned all of them. Pass ``limit=None`` for that.
- Behavior change: :meth:`Guild.audit_logs` with ``after`` starts with the oldest entry unless
  ``oldest_first=False`` is given, as documented. With a ``limit``, these are other entries
  than before.
- Return deleted entitlements from :meth:`Client.entitlements` with ``exclude_deleted=False``.
  It only worked together with ``before``.
- Behavior change: a naive datetime for ``before`` is local time in
  :meth:`abc.Messageable.pins`, :meth:`TextChannel.archived_threads` and
  :meth:`ForumChannel.archived_threads`, as elsewhere. Discord took it for UTC. Code that
  passes a naive UTC time has to make it aware.

Limits and cooldowns of commands:

- |commands| Give each instance of a cog its own cooldowns and
  :func:`~ext.commands.max_concurrency` limits. Instances of one cog, for example in
  two bots, limited each other. Commands with one limiter in ``command_attrs`` still
  share it within an instance, and those with one limiter in a group within its copy.
- Keep the state of :func:`app_commands.checks.cooldown` in the cog instance. A new
  instance of the cog starts without cooldowns.
- |commands| Keep that state if :meth:`Command.update <.ext.commands.Command.update>` turns
  ``with_app_command`` or the ``fallback`` of a hybrid command off and on again. The
  cooldown started over, and then all instances of the cog shared it.
- |commands| Keep the cooldown and the ``max_concurrency`` limit of a command in
  :meth:`Command.update <.ext.commands.Command.update>`, with their state, unless it
  gets new ones. Hybrid commands also keep the checks of their app command, and hybrid
  groups those of their fallback. Copies do not bring back limits that it removed.
- |commands| Run commands that wait for a ``max_concurrency`` slot in the order they
  came. New ones could pass them, or run in excess of the limit.
- |commands| Forget a call that is cancelled while it waits for a ``max_concurrency``
  slot. It could stay in the queue, and the limiter in memory.
- |commands| Give a slot back for the role or category it was taken for, also if that
  changed while the command ran. The slot was lost, or another one was freed.
- |commands| Don't free the slot of another user when a slash use of a hybrid command
  fails, and give the slot back when an overridden ``prepare`` fails. Code that already
  releases the slot itself can stay: the library does not release it again. This does not
  hold for a ``MaxConcurrency`` subclass whose ``acquire`` does not call the one of the base
  class, or gives it something else than the message: its slots have to be released exactly
  once, and an overridden ``prepare`` that calls ``acquire`` directly has to do that itself.
- |commands| Free no slot when code releases one by hand for a use that got none, for
  example in the error handler of a refused use. That freed the slot of another user.
  A command can still release a slot that another one acquired by hand, but not the slot
  of a use that runs.
- End a cooldown exactly ``per`` seconds after its first use. At that moment, app
  commands were still refused, and any number of text commands was accepted.
- |commands| Don't end cooldowns early when a message is handled after a newer one, or
  when :meth:`Command.is_on_cooldown <.ext.commands.Command.is_on_cooldown>` or a
  similar method is called. A message that is handled late can still be accepted if
  somebody else has used the command after the cooldown.
- Give a use of :func:`app_commands.checks.dynamic_cooldown` its own length if the
  cooldown before it ran out while a ``key`` coroutine was awaited. Do the same, also for
  |commands|, if a use was refused shortly before the end of the cooldown before it.
- Give simultaneous uses of :func:`app_commands.checks.dynamic_cooldown` one cooldown
  when its factory or ``key`` is a coroutine.
- |commands| Return the same class from ``copy`` of a ``CooldownMapping`` subclass, and
  copy its cooldown too. Copies of a ``CooldownMapping`` or ``MaxConcurrency`` subclass
  keep its other attributes, but do not copy them. A subclass that counts by itself, for
  example with a semaphore, has to override ``copy``. Otherwise its copies, also those in
  other instances of a cog, limit each other.
- |commands| Let a :func:`~ext.commands.cooldown` above ``@command`` beat the one in the
  ``command_attrs`` of the cog, like one below it.

The help command:

- |commands| Answer everybody who uses the help command at the same time. If a check or
  hook had to wait, both answers went to the user who asked last.
- |commands| Call :meth:`HelpCommand.on_help_command_error <.ext.commands.HelpCommand.on_help_command_error>`
  on the copy that belongs to the failed use. It could be the one of another user. It also
  runs if the help command enters or leaves a cog meanwhile, which raised a :exc:`TypeError`.
- |commands| Log errors of a help command that has left a cog and has no error handler.
- |commands| Log an error of the help command if neither it nor the cog where the use began
  has an error handler. It was lost if the help command entered a cog with a handler
  meanwhile, and logged in spite of the handler if it left one. :attr:`Context.cog
  <.ext.commands.Context.cog>` is the cog where the use began, too.
- |commands| Report an error in the ``__init__`` of a help command to ``on_command_error`` if
  it happens when a use copies the help command. It only reached :func:`on_error`.
- |commands| Behavior change: each use of the help command gets its own copy of what was
  passed to its constructor, as documented. Uses shared it, so a custom ``paginator``
  could mix the lines of two answers.
- |commands| Keep the help command in its cog while arguments are converted. Meanwhile
  others could use it without the check of the cog, and a removed cog came back.
- |commands| Behavior change: a use of the help command belongs to the cog where it began.
  The check, hooks and error handler of that cog run even if the help command leaves it
  meanwhile. The after hook was skipped.
- |commands| Allow :meth:`Context.invoke <.ext.commands.Context.invoke>` with a help command
  that is in a cog. It raised a :exc:`TypeError`.
- |commands| Run every check above an override of
  :meth:`HelpCommand.command_callback <.ext.commands.HelpCommand.command_callback>` if several
  people use the help command at once. One could run twice and another one never.
- |commands| Keep checks from :meth:`HelpCommand.add_check <.ext.commands.HelpCommand.add_check>`
  when the help command is given to a bot or updated. They were lost.
- |commands| Behavior change: :meth:`Context.send_help <.ext.commands.Context.send_help>`
  raises :exc:`asyncio.CancelledError` if its task is cancelled. It returned ``None``, so
  the command went on, and time limits had no effect.
- |commands| Don't remove the bot's own ``help`` command when
  :attr:`Bot.help_command <.ext.commands.Bot.help_command>` is set. If the name of a new
  help command is taken, keep the old one. The bot had none afterwards. The old one also
  keeps the names that it can be used with if :meth:`Command.update
  <.ext.commands.Command.update>` has given it another name.
- |commands| Behavior change: a bot with a ``help`` command of its own gets a
  :exc:`CommandRegistrationError <.ext.commands.CommandRegistrationError>` if it removed the
  one of the library and then sets a :attr:`Bot.help_command <.ext.commands.Bot.help_command>`
  with that name. Its own command was replaced without a word. Remove it first.
- |commands| List the right help command in :meth:`Cog.get_commands <.ext.commands.Cog.get_commands>`
  if a new one enters the cog before the old one leaves it.
- |commands| Don't use up :func:`app_commands.checks.cooldown` when a slash command answers
  with :meth:`Context.send_help <.ext.commands.Context.send_help>`. Each listed hybrid
  command counted one use, and the help command failed during a cooldown.
- |commands| Behavior change: that help lists a hybrid command during its slash cooldown, as
  it does with text commands. It leaves out a command if another check of
  ``app_commands`` refuses the user, where it failed before.

Slash command parameters:

- Raise a :exc:`ValueError` if two parameters of a slash command get the same name with
  :func:`app_commands.rename` or a flag. Discord refused all commands of that
  :meth:`app_commands.CommandTree.sync`.
- Change nothing if :func:`app_commands.rename` raises. Some parameters had their new
  name already.
- Allow one ``rename(...)`` decorator to be used on several commands. It mixed up their
  names, or did nothing from the second one on.

Translators of slash commands:

- Behavior change: :meth:`app_commands.CommandTree.set_translator` loads the new translator
  before it unloads the old one. The order was the opposite, which matters to translators
  that share something, such as a global variable that ``unload`` clears. If ``load`` fails
  or is cancelled, the old translator stays in use. It was unloaded, but still used, and
  unloaded again later.
- Behavior change: if ``unload`` of the old translator raises, the new one is in use. The
  old one stayed, and was unloaded again later.
- Allow calling :meth:`app_commands.CommandTree.set_translator` in ``unload``. It ended in a
  :exc:`RecursionError`.
- Use the translator of the newest call if several calls of
  :meth:`app_commands.CommandTree.set_translator` overlap. It was the one that took longest
  to load, also after the translator had been removed.
- Behavior change: :meth:`app_commands.CommandTree.set_translator` raises
  :exc:`ClientException` if another call is still loading or unloading the same translator.
  It was loaded twice, or unloaded while it was in use.
- Behavior change: :meth:`Client.close` removes the translator after it has unloaded it, also
  one that is still being loaded. Set it again if you open the client again with
  :meth:`Client.clear`, for example in :meth:`Client.setup_hook`. Otherwise
  :meth:`app_commands.CommandTree.sync` uploads the commands without translations, and
  :meth:`Interaction.translate` returns ``None``, as it also does after ``close``. The reopened
  client used the unloaded one, and unloaded it a second time.
- Behavior change: :meth:`app_commands.CommandTree.set_translator` ignores a translator while
  the client closes. It was loaded, and never unloaded if the closing had got past that.
- Ignore a translator that ``unload`` sets while the client closes, also with
  :func:`asyncio.eager_task_factory`. It stayed installed after :meth:`Client.close`.
- Behavior change: unload the translator if the closing is cancelled while it disconnects from
  voice, for example because the program ends. The program then waits for ``unload``.
- Behavior change: :meth:`app_commands.CommandTree.sync` starts the translations again if the
  translator is replaced meanwhile, and raises :exc:`app_commands.TranslationError` if it is
  removed, or if the closing of the client has just removed it. It uploaded what the unloaded
  translator returned, usually without translations.
- Raise that :exc:`app_commands.TranslationError` in two more cases, in which
  :meth:`app_commands.CommandTree.sync` uploaded the commands without translations while the
  client closes: Discord's answer to the login comes during the closing, or the translator is set
  too late to be used, for example in a :meth:`Client.setup_hook` that still runs when the closing
  begins. If a closing was cancelled and :meth:`Client.close` is called again, ``sync`` raises it
  instead of a :exc:`RuntimeError`.
- Allow adding commands to a group and removing them while
  :meth:`app_commands.CommandTree.sync` translates it. ``sync`` ended in a :exc:`RuntimeError`.
- Upload the commands as they were when :meth:`app_commands.CommandTree.sync` was called, if they
  change while they are translated. One upload could have the old description with
  translations of the new one, or a group without its subcommands because its extension was being
  reloaded. The next sync uploads the changes.
- Behavior change: :attr:`app_commands.TranslationContext.data` is a copy of the command, group,
  context menu or parameter during :meth:`app_commands.CommandTree.sync`. Compare names, not
  objects. If there is a translator, ``sync`` makes the copies with :func:`copy.copy`.
  A subclass of a command, a group or :class:`app_commands.CommandTree` for which that fails has to
  define ``__copy__``. Overrides of ``to_dict`` and ``get_translated_payload`` then get a copy of
  the tree, too.
- Use a translator that is empty, such as a subclass of :class:`dict`. It was treated as none.

Cached messages, threads and events:

- Don't undo a newer change of :attr:`Message.pinned` when the reply to
  :meth:`Message.pin` or :meth:`Message.unpin` comes late. It stayed wrong.
- Don't put a cached :class:`Thread` back to an older state when a message that started it
  is fetched, for example with :meth:`abc.Messageable.history`. Its name, tags, or whether
  it is archived stayed wrong until the next change.
- Keep the tags of earlier calls in :meth:`Thread.add_tags`, :meth:`Thread.remove_tags`
  and :meth:`ForumChannel.create_tag`. Two calls in a row could undo each other, because
  Discord's update of the first one hadn't arrived yet.
- Keep the files of earlier calls in :meth:`Message.add_files` and
  :meth:`Message.remove_attachments`, also for messages of webhooks and interactions. A
  second call on the same object removed the files that the first one had added.
- Keep earlier changes of ``community``, ``discoverable``, ``invites_disabled`` and
  ``raid_alerts_disabled`` in :meth:`Guild.edit`. Two calls in a row could undo each other.
- Behavior change: the methods for tags and files, and :meth:`Guild.edit` with one of these
  four, fetch the current state first, which is one more request. Calls for the same thread,
  forum, message or guild wait for each other.
- Update the :class:`Poll` of a cached message with its final result. The counts stayed
  approximate, and :meth:`Poll.is_finalized` stayed ``False``.
- Count votes of users who aren't cached in :attr:`PollAnswer.vote_count` and
  :attr:`Poll.total_votes`. As before, :func:`on_poll_vote_add` isn't called for them.
- Keep the final result of a poll when the reply to :meth:`Poll.end` comes late. It put the
  earlier counts back. The :class:`PollAnswer` objects also stay the same now.
- Count the users who join and leave in :attr:`ScheduledEvent.user_count`, also users who
  aren't cached. It didn't change, and became 0 when the event was edited. In a cached event
  that is older than the connection it is still 0, because Discord only tells the number if
  the bot fetches the event.
- Behavior change: :attr:`ScheduledEvent.user_count` is read-only. A bot that counts itself,
  for example in :func:`on_scheduled_event_user_add`, gets an :exc:`AttributeError` there. It
  can drop that code, because the library counts now.
- Keep each :class:`Member` in :attr:`Message.mentions` of a cached message when the message
  is edited. Those who aren't in the member cache became a :class:`User`, without nickname
  and roles. They also lost their ``member`` in :attr:`RawMessageUpdateEvent.data`.

Images and videos:

- Add :attr:`Attachment.placeholder`, :attr:`Attachment.placeholder_version` and
  :attr:`UnfurledMediaItem.placeholder_version`. A placeholder is a tiny blurred preview
  to show while the image or video loads. Document both attributes for the image,
  thumbnail and video of an :class:`Embed`, where they could be read already.
- Behavior change: :meth:`ui.LayoutView.from_message` keeps everything that Discord sent
  about the picture of a :class:`ui.Thumbnail`, like that of a :class:`ui.MediaGallery`.
  Everything but the URL was lost. The view shares this :class:`UnfurledMediaItem` with the
  message, so a change of its ``url`` is seen in both. ``from_component`` passes it to
  ``__init__`` instead of a :class:`str`, which a subclass of :class:`ui.Thumbnail` has to
  accept.
- Download the pictures and files in the components of a received message with ``read``,
  ``save`` and ``to_file`` of :class:`UnfurledMediaItem`. They raised a
  :exc:`DiscordException`, except in forwarded messages.
- Allow copying the components of a forwarded message that have pictures or files. It
  raised a :exc:`TypeError`.
- Raise :exc:`DiscordException`, as documented, from ``read``, ``save`` and ``to_file`` of
  an avatar or sticker that came from a webhook without a client. They raised an
  :exc:`AttributeError`.

Forwarded messages:

- Find the original of a forwarded message that was edited with
  :attr:`MessageSnapshot.cached_message`. It was ``None``, because Discord sends the time of
  an edit with microseconds in the event and only with milliseconds in the copy.

Avatars and other images:

- Behavior change: links of animated avatars, icons and banners are an animated ``webp``
  instead of a ``gif``, also in :meth:`Asset.read`, :meth:`Asset.save` and
  :meth:`Asset.to_file`. Code that expects ``.gif``, for example in a file name, has to use
  ``.with_format('gif')``.
- Behavior change: :meth:`Asset.with_format` and :meth:`Asset.replace` give an animated
  ``webp`` if the asset is animated. It was a still image before. ``png`` and ``jpg`` are
  still images, except that an avatar decoration is animated as ``png``.
- Keep the size and the rest of the query in :meth:`Asset.replace` if only the format is
  changed. The image was 128 pixels wide at most.
- Don't encode the query a second time in :meth:`Asset.with_format` and
  :meth:`Asset.replace`. ``%2B`` became ``%252B``. Only assets that you make yourself can
  have such a link. Their ``%2F`` and ``#fragment`` are kept now, too.
- Add :attr:`Asset.format` and :attr:`Asset.size`.

Cache of servers:

- Forget the channels, threads, voice states, stages, scheduled events and sounds that were
  deleted while a :class:`Guild` was unavailable. They stayed until the next login.
- Forget emojis and stickers in :meth:`Client.get_emoji` and :meth:`Client.get_sticker` that
  were deleted while their guild was unavailable. They stayed even after the bot had left
  the guild.
- Behavior change: :meth:`Client.fetch_guild` and the other requests that return a
  :class:`Guild` no longer add its emojis and stickers to :attr:`Client.emojis` and
  :attr:`Client.stickers`. A reply that was older than a deletion brought the emoji back for
  good. Without a gateway connection both are empty.
- Keep the :class:`Guild` object if the bot is removed from a guild and joins it again while
  that guild is unavailable. Messages in the cache had the old one.
- Forget members who left while a :class:`Guild` was unavailable. Discord often sends only
  some of the members after that, so the others stay until the library has requested all of
  them, which it does with ``chunk_guilds_at_startup``. They are shown as offline meanwhile.
- Behavior change: :attr:`Guild.chunked` is ``False`` after the guild was unavailable if
  Discord did not send all members. Then the library requests them even if their number is
  the same as before.
- Behavior change: :func:`on_guild_available` comes at once if the guild was loaded before it
  became unavailable. It waited for the members if their number had changed. They are loaded
  in the background, with at most half of what the library sends in a minute, and what the
  bot itself leaves free, so that :meth:`Client.change_presence` and others don't wait after
  a large outage. If the bot always sends as much as it may, about one guild is loaded per
  minute.
- Call :func:`on_member_join` for a member who had left while the guild was unavailable and
  comes back. It was ignored, and :attr:`Guild.member_count` was too low.
- Ignore an answer to :meth:`Guild.chunk` that Discord made before the guild was unavailable
  and that arrives afterwards. It brought back members who had left. The library asks again.
  Such an answer to :meth:`Guild.query_members` is still returned, but no longer cached.
- Use the current name and avatar of a user who joins a guild, or who changed them while the
  guild was unavailable. If a message or another guild in the cache had the old ones, then
  they stayed until the next change.
- Call :func:`on_presence_update` and :func:`on_user_update` if Discord sends only those
  details of the user that changed. It raised a :exc:`KeyError`.
- Keep :attr:`Guild.large` up to date when members join and leave.
- Keep the channel and :class:`Thread` objects when a :class:`Guild` is available again, when
  the bot is added to a thread, and when Discord sends the list of threads again. Messages and
  views had the old ones, which no longer changed.
- Set :attr:`Thread.me` to ``None`` and take the bot out of :attr:`Thread.members` when it
  leaves a thread or is removed from it. Set :attr:`Thread.me` when Discord sends the list
  of threads.
- Give messages in the cache of an :class:`AutoShardedClient` their channel and author back
  when a shard has a new session. Their channel stayed a :class:`PartialMessageable`, and
  their author had the old :class:`Guild`.
- Behavior change: :class:`AutoShardedClient` forgets the cached messages of guilds that the
  bot is no longer in when a shard has a new session, as :class:`Client` already did.
- Look up :attr:`StageInstance.scheduled_event` each time. It kept an event that had been
  deleted, and stayed ``None`` if the event came later.
- Return ``None`` from :attr:`Member.voice` if Discord says twice that a member has left
  voice. It was a :class:`VoiceState` without a channel.

Extensions and cogs:

- |commands| Remove only the slash commands that belong to a cog or a hybrid command. If its
  name was taken, then the slash command of someone else was removed. A command that was
  renamed after it was added stayed.
- |commands| Remove all slash commands of a cog that has some for one guild and some for
  all of them.
- |commands| Undo everything a cog has added if one of its slash commands can't be added.
  Its commands, listeners and bot-wide checks stayed.
- |commands| Refuse to load, unload or reload an extension while another task does so. The
  second operation could undo what the first one did.
- |commands| Run the old ``setup`` with the old submodules when a reload fails. If it imports
  one that is broken now, the extension was lost.
- |commands| Behavior change: when an extension is unloaded,
  :attr:`Bot.help_command <.ext.commands.Bot.help_command>` is the one from before the
  extension again, if its ``setup`` has set the present one, or if it was loaded and defines
  the class when that one was set.
  :meth:`Context.send_help <.ext.commands.Context.send_help>` went on running the code of
  the unloaded extension, and mostly the command itself, too. To have another help command
  then, set it in ``teardown``, with a class that isn't from the extension.
- |commands| Behavior change: a reload also removes the help command if the extension defines
  its class, but something else than its ``setup`` has set it. Set a new one after the
  reload.
- |commands| Give the bot its help command back when an extension has replaced it, and then
  its load or reload fails or is cancelled. The bot kept that of the extension.
- |commands| Finish unloading an extension when that is cancelled, and raise
  :exc:`asyncio.CancelledError` afterwards. Half of the extension stayed. The cancellation
  ends one ``cog_unload`` or ``teardown``, and a second one ends all that are left.
- |commands| Remove everything of an extension whose load is cancelled, for example by a
  timeout. Its cogs and listeners stayed. A reload that is cancelled leaves the extension
  unloaded.
- |commands| Remove everything of an extension if its reload fails and the old version can't
  start again either. Some of its cogs stayed.
- |commands| Bring back the subcommands of the old command groups when a reload fails. Those
  that decorators had added were missing.
- |commands| Remove an updated subcommand with all names after a failed reload. An alias
  from before the update stayed in the group, and still ran the command.
- |commands| Keep the cooldowns and ``max_concurrency`` limits of the cogs in an extension
  when its reload fails. They started again, so too many uses could run at once. This
  includes those of its help command.
- |commands| Keep an extension whose reload fails if one of its subcommands was renamed
  while the bot ran. If ``setup`` adds the subcommand to its group, and it has an alias,
  then the extension was unloaded.
- |commands| Behavior change: a use of a subcommand goes on with the version of the commands that it
  began with, also if the extension is unloaded or reloaded while it waits, for example for its turn
  with :func:`~.ext.commands.max_concurrency`. The callback of the
  :class:`Group <.ext.commands.Group>` ran instead of the subcommand, or nothing. The same goes for a
  subcommand that is removed with ``remove_command``, and for
  :meth:`Context.reinvoke <.ext.commands.Context.reinvoke>`.
- |commands| Forget the submodules of an extension that can't be imported. The next load used
  them again, even if the files had been corrected.
- |commands| Remove the slash command group of a :class:`.ext.commands.GroupCog` if its
  ``cog_load`` fails or is cancelled.
- |commands| Remove the slash command group of a :class:`.ext.commands.GroupCog` with the cog.
  A command with the name of the cog was removed instead.
- |commands| Refuse to add a cog while another one with the same name is being added. Both
  calls could succeed, and then the listeners of one could never be removed.
- |commands| Keep the commands, listeners and cogs of an extension when one that contains it,
  such as ``cogs`` for ``cogs.admin``, is unloaded or reloaded. If ``setup`` loads the
  inner extension then ``teardown`` has to unload it.
- |commands| Keep a cog that replaced one of another extension while that extension was being
  unloaded.
- |commands| Raise :exc:`asyncio.CancelledError` when ``add_cog`` is cancelled while it cleans
  up after an error. The cancellation was lost.
- |commands| Raise the :exc:`TypeError` for ``guild`` together with ``guilds`` before
  ``add_cog`` and ``remove_cog`` change anything.
- |commands| Behavior change: run every :meth:`Bot.check <.ext.commands.Bot.check>` and
  ``bot_check`` that the bot had when the first one of them began. If a check was removed
  meanwhile, for example with its cog, then the next one was skipped, which could be one
  for permissions. The removed check still runs for the uses whose checks had begun. The
  same is true for :meth:`Bot.check_once <.ext.commands.Bot.check_once>` and
  ``bot_check_once``, which run before the others and are a list of their own.
- |commands| Behavior change: the same for the checks of a single command, if one is
  removed with :meth:`Command.remove_check <.ext.commands.Command.remove_check>` while
  they run. This includes slash commands, context menus and the checks of an
  :func:`autocomplete <app_commands.autocomplete>` function.
- |commands| Behavior change: add the slash commands of a
  :class:`.ext.commands.GroupCog` after :meth:`Cog.cog_load <.ext.commands.Cog.cog_load>`,
  like everything else of a cog. They could be used before the cog was ready, and without
  its ``cog_before_invoke``. So ``cog_load`` doesn't find them in :attr:`Bot.tree
  <.ext.commands.Bot.tree>`, and a :meth:`CommandTree.sync() <app_commands.CommandTree.sync>`
  in it removes them from Discord until the next one. Sync after ``add_cog`` instead. A
  name that is taken raises after ``cog_load``.

The fork requires Python 3.10 or newer and validates CI on Python 3.14.
Install the ``voice`` extra for DAVE support. Free-threaded Python is not yet
validated for DAVE and emits a warning at import.

Changing commands:

- |commands| Keep the checks, hooks and parent of a command in
  :meth:`Command.update <.ext.commands.Command.update>`.
- |commands| Keep the subcommands when a :class:`Group <.ext.commands.Group>` is updated.
  Making it case insensitive raises
  :exc:`CommandRegistrationError <.ext.commands.CommandRegistrationError>` if two names
  become the same.
- |commands| Keep the slash subcommands when a
  :class:`HybridGroup <.ext.commands.HybridGroup>` is updated, and update the slash group
  that is in the command tree. If the group gets a new name, both its text and its slash
  command keep the old one until the group is removed and added again. The same goes for
  the guilds of the slash command if it gets new ``guild_ids``.
- |commands| Change nothing if :meth:`Command.update <.ext.commands.Command.update>`
  raises an error.
- |commands| Remove all names of a command in ``remove_command``. If it had got other aliases
  after it was added, the old ones stayed and still ran it. After
  :meth:`Command.update <.ext.commands.Command.update>`, both the old and the new name of the
  command remove all of them.
- |commands| Give a slash use of a hybrid command its arguments, and run the checks of the slash
  command, also after :meth:`Command.update <.ext.commands.Command.update>` has taken the slash
  command away. Discord still has it until the next sync.
- |commands| Give the slash command of a subcommand its cog if it is in a hybrid group of a
  :class:`.ext.commands.GroupCog`, and :meth:`Command.update <.ext.commands.Command.update>`
  turns ``with_app_command`` off before the cog is added. Each slash use failed, and so did its
  autocomplete. The checks and error handlers of the cog weren't called.
- |commands| Keep the slash commands of inherited subcommands if a cog class replaces a hybrid group
  of its base class. Discord didn't get what :meth:`Command.update <.ext.commands.Command.update>`
  changed on them. If the group inside of it was replaced too, then Discord didn't get its
  subcommands.
- |commands| Use the new function for the slash command if a cog class replaces only a subcommand, or
  only a group in a hybrid group. Its text command did, but its slash command ran the old one.
- |commands| Behavior change: raise :exc:`ValueError` if a class of a :class:`.ext.commands.GroupCog`
  replaces a hybrid group that has another group inside, as its base class does. Discord refuses
  groups that are nested so deep, and with them all commands of the bot.
- |commands| Keep what earlier calls of :meth:`Command.update <.ext.commands.Command.update>` have
  changed. Each call went back to the arguments that the command was created with, except for its
  own. Copies of the command, and so new instances of a cog, now have the changes too.
- |commands| Keep :attr:`Command.enabled <.ext.commands.Command.enabled>` and
  :attr:`Command.extras <.ext.commands.Command.extras>` in
  :meth:`Command.update <.ext.commands.Command.update>` if they were changed on the command. A
  command that had been turned off with ``command.enabled = False`` was on again.
- |commands| Update the slash command that is in the command tree when a
  :class:`HybridCommand <.ext.commands.HybridCommand>` is updated, as for hybrid groups. The
  command got a new one, and the bot kept sending the old one to Discord, with the old
  description. A new name waits until the command is removed and added again.
- |commands| Run the :meth:`after_invoke <.ext.commands.Command.after_invoke>` hooks of a hybrid
  command also when it is used as a slash command and its callback raises an error or is
  cancelled, as documented and as for text commands. They run before the error handler, and
  ``max_concurrency`` has the slot back before both. Before, the error handler ran with the slot.
- |commands| Refuse the slash command of a :class:`HybridGroup <.ext.commands.HybridGroup>` that
  is turned off with ``enabled=False``, as its text command does. The fallback still ran.
- |commands| Behavior change: run the checks of a command in a cog in the order of their
  decorators, from top to bottom, as for a command outside a cog. With one instance of the
  cog they ran from bottom to top, except for those of a direct subcommand of a group, and
  another instance could turn them around for all. If an upper check relies on a lower one,
  swap the two decorators. This is about decorators below ``@command``. Those above it
  still run from bottom to top, and so do the checks of commands that are only slash
  commands.
- |commands| Behavior change: :meth:`Command.add_check <.ext.commands.Command.add_check>` adds
  the check only to the command of that instance of a cog. It was added to all.

Cancelled commands:

- |commands| Behavior change: raise :exc:`asyncio.CancelledError` from
  :meth:`Bot.invoke <.ext.commands.Bot.invoke>` and
  :meth:`Bot.process_commands <.ext.commands.Bot.process_commands>` if their task is cancelled
  while the callback of a command or an error handler runs, after the ``after_invoke`` hooks. They
  returned, so a :func:`~.ext.tasks.loop` that runs commands went on after
  :meth:`Loop.cancel <.ext.tasks.Loop.cancel>`, and :func:`asyncio.wait_for` reported no timeout.
  The same goes for a callback that awaits another task which is cancelled. A
  :func:`~.ext.tasks.loop` that runs such a command then ends, without a log entry. It went on.
  Catch :exc:`asyncio.CancelledError` in the command to keep it running. Commands that are run by
  messages still end without a log entry, but what an :func:`.on_message` does after
  ``process_commands`` doesn't run then.
- |commands| Behavior change: don't call :func:`.on_command_completion` for a command that is
  cancelled, as for slash commands, and don't run the subcommand of a cancelled
  :class:`Group <.ext.commands.Group>`. It could also begin while the program ends, which then
  waited for it.
- |commands| Behavior change: don't run
  :meth:`Cog.cog_command_error <.ext.commands.Cog.cog_command_error>` after the error handler of a
  command was cancelled. :func:`.on_command_error` is still called.
- |commands| Log an error in the ``after_invoke`` hook of a cancelled command instead of raising it or
  passing it to :func:`.on_command_error`.

Voice:

- A1: Add voice opcode constants and a binary websocket hook, including frames
  received before the DAVE session exists.
- A2: Handle JSON transitions and epochs without requiring an existing session;
  track voice membership and isolate lifecycle callback errors.
- A3: Validate proposal membership, contain binary handler and hook failures,
  and preserve valid MLS state when a transition acknowledgment cannot be sent.
- A4: Synchronize native session access with :attr:`VoiceClient.dave_lock`,
  reset state on full disconnects and fresh connections, preserve resumed
  sessions, expire upgrade passthrough, and recover from unexpected polling errors.
- A5: Expose :attr:`VoiceClient.dave_protocol_version`,
  :attr:`VoiceClient.dave_ready`, :attr:`VoiceClient.dave_epoch`, and
  :meth:`VoiceClient.get_dave_verification_code`. Drop outgoing frames while
  DAVE is negotiated but not ready, counting them in ``_dave_frames_dropped``
  and logging once per readiness gap. Frames are not buffered; consumers should
  wait for readiness before starting playback. Version 0 retains plaintext audio.
- Connect to voice on Linux and macOS when the process has more than a thousand
  open files and connections. The thread that reads voice packets could not watch
  such a socket, and kept a CPU core busy.
- Allow receive extensions to add and remove socket listeners on any thread while
  the client moves or disconnects. A listener could stay without packets, or the
  thread that reads them could take a full CPU core or never end.
- Give a voice packet to every socket listener, also when another one removes
  itself while it handles that packet.
- Drop packets of the previous voice server after a move. An old answer to IP
  discovery could be taken for the new server's.
- End the thread that reads voice packets when connecting fails before it has
  started, and don't miss a socket that is opened before that.
- End the thread that reads voice packets when a socket listener is removed right
  after a disconnect.
- Keep reconnecting to voice until it works or someone else disconnects the
  client, instead of giving up on the first error that isn't a timeout. A voice
  server crash (4015) reconnects from scratch, because the resume never finished.
- Fail a join at once when the client is kicked meanwhile, or after the voice
  server rejects it five times. Survive being moved in the middle of one.
- Raise :exc:`ClientException` from :meth:`VoiceClient.play` while audio is paused, like
  while it plays. Call :meth:`VoiceClient.stop` first. The paused audio was never
  cleaned up.
- Keep audio paused when :attr:`VoiceClient.source` is changed, and raise
  :exc:`ValueError` once the audio has ended. The new source was never played then.
- End playback in :meth:`VoiceClient.stop` even if ffmpeg gives no output, by killing it.
- Pass errors of ffmpeg and of its input to the ``after`` callback, also through a
  :class:`PCMVolumeTransformer`. Most of them looked like a normal end.
- Continue playing after several attempts to reconnect. :meth:`VoiceClient.stop` works
  meanwhile, and :meth:`VoiceClient.play` works again after the attempts fail.
- Allow controlling playback from any thread, and starting the next audio in ``after``.
  It could be forgotten, or mixed with the end of the last one.
- Replace Opus audio by PCM audio in :attr:`VoiceClient.source`. Playback ended with an
  error.
- End the ffmpeg process and the threads of a source that is dropped without a cleanup,
  and don't use a full CPU core after ffmpeg has ended if ``stderr`` is a file-like object.
- Behavior change: :meth:`FFmpegOpusAudio.probe` and :meth:`FFmpegOpusAudio.from_probe` raise
  :exc:`asyncio.CancelledError` when they are cancelled, for example by
  :func:`asyncio.wait_for`. They went on with ``ffmpeg`` instead.
- End the ``ffmpeg`` process of :meth:`FFmpegOpusAudio.probe` after its timeout of 20 seconds.
  It could stay for ever.
- Retry the first gateway connection if it fails.
- Support ``davey`` 0.2. Joining an encrypted call with it left the client silent,
  because it takes new keys into use only when it's told to.
- Rejoin an encrypted call after a damaged welcome while somebody else joins,
  instead of asking for another welcome every time one is on its way.
- Join an encrypted call when the voice server sent its external sender before the
  call was encrypted, or a new one while the client was in the group.
- Never send a frame without DAVE when the client is moved or disconnected while
  playing. Playback drops frames while not connected.
- Behavior change: :meth:`VoiceClient.send_audio_packet` raises :exc:`ClientException` while
  not connected, as documented. It dropped Opus audio silently, and with PCM audio that could
  be an :exc:`AttributeError`. Audio from :meth:`VoiceClient.play` still waits for the
  connection to come back.
- Forget announced transitions when a new DAVE group is created. An old downgrade
  executed after that turned off encryption for a call that needs it.
- Stop accepting unencrypted audio when a call is encrypted again after a
  downgrade that was never executed, or by a transition that takes effect at once.
- Don't report being ready for a commit that ``davey`` ignored, or ask for a new
  welcome because of it.
- Call ``on_dave_transition_executed`` only for transitions that were executed.
- Update :attr:`VoiceClient.channel` when the voice server event of a move comes
  before the voice state event. The client couldn't join the encrypted call there.
- :meth:`VoiceClient.move_to` raises :exc:`asyncio.TimeoutError` when the move
  times out, as documented, and :exc:`ClientException` when the client gets
  disconnected. The client stays connected until Discord has moved it.
- :meth:`VoiceClient.disconnect` also stops a client that is connecting or
  reconnecting, and passes on a cancellation.
- Cancelling ``channel.connect()`` disconnects the client. Being moved in the
  middle of it no longer raises :exc:`asyncio.CancelledError`.
- An old voice client no longer unregisters the one that replaced it.
- Keep working after being moved to a channel that isn't cached. The client
  couldn't disconnect there, and stayed registered.
- :meth:`Client.close` no longer waits for voice events that nobody reads.
- Behavior change: ``channel.connect()`` raises :exc:`ClientException` while the client
  closes. Such a call could stay in voice after :meth:`Client.close`. After
  :meth:`Client.clear`, nothing ended it, and its leave could end a call of the reopened
  client. On a closed client it raises :exc:`ClientException`, too, instead of an error of
  aiohttp.
- Stop reconnecting to voice when Discord refuses it with close code 4014, 4021
  or 4022, unless the client was moved.
- Voice heartbeats no longer acknowledge messages of an earlier voice session.
- Keep a call going after :meth:`Client.clear` on a connected client. Before, the voice client
  didn't notice that it was moved or disconnected, and could never reconnect.
- End the sockets and threads of a voice client in :meth:`Client.close` even if the client is
  already disconnecting, and still waits until it may send or for the voice server to close.
  They could stay for another minute.
- Behavior change: :meth:`VoiceClient.move_to` raises :exc:`asyncio.TimeoutError` in time while
  the client has to wait until it may send, and then doesn't send its request. It took up to
  a minute longer, and the client was moved after that.
- Return from ``channel.connect()`` in time, and from :meth:`VoiceClient.disconnect` at once, if
  the client hasn't asked Discord to join yet. Both waited for the answer to a request to leave
  that Discord ignores.
- Come back to the right channel in a new gateway session if the last of several
  :meth:`VoiceClient.move_to` has failed and an earlier one still waits.
- Show as speaking while playing if the client reconnects just before a frame is sent.
- Stay in the channel of :meth:`VoiceClient.move_to` if the client reconnects just after asking
  for it. It could go back to the old one. If Discord ignores the move, for example because the
  bot may not connect there, the client goes back after its timeout for connecting.
- Behavior change: :meth:`VoiceClient.move_to` no longer changes the channel that the client comes
  back to before Discord has confirmed the move. If the bot couldn't enter the channel, and the
  client was out of voice because of a new gateway session or a reconnect, it stayed out, even
  after the call had timed out. Now it tries once and then comes back to the old channel, if that
  still exists and :meth:`~abc.Connectable.connect` had a timeout.
- Behavior change: a :meth:`VoiceClient.move_to` that times out or is cancelled is withdrawn,
  unless Discord already has the request, or the old channel was missing after a new login and
  the client has taken the new one as its own. If the client was out of voice, it went to the new
  channel later, when the program could be doing something else.
- Stay muted and deafened when the client joins voice again, also if its channel isn't in the cache.
  A channel from :meth:`Client.fetch_channel`, or one that the program has kept since before a new
  gateway session, can be such a channel. The bot came back as it was when it connected, or as in
  an earlier call.
- Behavior change: :meth:`VoiceClient.move_to` keeps the bot self-muted and self-deafened as it is.
  Each move turned both off, also if the bot had connected with ``self_deaf=True``.
  :meth:`Guild.change_voice_state` still does that, unless it's told otherwise.
- Keep a self-mute that comes while the client tries to reach a voice server if it has to join again.
- Join voice again after a new gateway session or a lost voice connection even if the client
  always sends as much as it may. The join now waits in line with everything else.
- Apply the timeout for connecting also to a new voice server that doesn't answer after a move.
  The client was out of voice for five minutes.
- On Linux, end the thread that reads voice packets also if it got a new socket just as it read
  from the old one, and the new one is closed before it gets a packet. The thread stayed.

Scheduled events:

- Read :attr:`ScheduledEvent.privacy_level` from the privacy level that Discord sends. It was
  made from the status, so it was right only while the event was active.

Application images:

- Fix the links of :attr:`MessageApplication.icon`, :attr:`MessageApplication.cover`,
  :attr:`AppInfo.cover_image` and :attr:`PartialAppInfo.cover_image`. They led to a 404.

Typing indicator:

- Stop typing once every ``async with`` has ended that uses the same object from
  :meth:`abc.Messageable.typing`. If it was used again before the first one had ended, the
  bot typed until it was restarted. The undocumented attribute ``task`` of that object is gone.

Task loops:

- |tasks| Don't run one more iteration when :meth:`Loop.stop <.ext.tasks.Loop.stop>` is
  called while the loop waits for it. A failed iteration is still retried.
- |tasks| Pass an exception in ``before_loop`` or ``after_loop`` to the error handler.
  :meth:`Loop.failed <.ext.tasks.Loop.failed>` is ``True`` after it.
- |tasks| Use the newest arguments when :meth:`Loop.restart <.ext.tasks.Loop.restart>` is
  called twice. A :meth:`Loop.stop <.ext.tasks.Loop.stop>` or
  :meth:`Loop.cancel <.ext.tasks.Loop.cancel>` after it drops the restart.
- |tasks| Restart a loop that is still being cancelled, unless its own ``after_loop``
  asks for it. The call was ignored.
- |tasks| Adjust the wait for the first iteration too in
  :meth:`Loop.change_interval <.ext.tasks.Loop.change_interval>`. A shorter interval no
  longer adds iterations in the past, and an iteration that is due is not skipped.
- |tasks| Retry a failed iteration of a loop with explicit times after its backoff. It
  waited for the next time, and then ran twice.
- |tasks| Call ``after_loop`` whenever ``before_loop`` has finished, also if the loop is
  cancelled right then.
- |tasks| Start each run of a loop fresh. After a cancel, or an error in ``after_loop``,
  the next run could end at once or ignore its count.
- |tasks| With :func:`asyncio.eager_task_factory`, let ``before_loop`` stop, cancel and
  restart its loop before its first ``await``. These calls were ignored, and
  :meth:`Loop.start <.ext.tasks.Loop.start>` ran the loop twice instead of raising.

Subclass :class:`VoiceClient` to override ``on_dave_transition_prepared``,
``on_dave_transition_executed`` and ``on_dave_epoch_prepared``. The
``_dave_state_changed`` callback runs after binary processing and its hook,
including failure paths. These callbacks run synchronously on the event loop.
Extensions accessing a native session from another thread must use the shared
lock and release it before awaiting or invoking application callbacks.

Starting up and loading members:

- Keep starting the other shards when one of them gets a new session before
  :func:`on_ready`.
- Dispatch the event of a guild that arrives while the members of others load, and
  load its members. The guild was ignored.
- End :meth:`Guild.chunk` when a shard gets a new session after :func:`on_ready`,
  and request the members in the new session.
- End :meth:`Guild.chunk` and :meth:`Guild.query_members` if the request ends before
  its send returns.
- Raise :exc:`asyncio.TimeoutError` from :meth:`Guild.query_members` at once if its answer
  can no longer arrive, because of a new session, a removal or :meth:`Client.close`. It
  returned an incomplete list, which looked as if the members didn't exist. The converters
  that ask Discord for a member raised :exc:`MemberNotFound <.ext.commands.MemberNotFound>`.
- Send the request of :meth:`Guild.chunk` even if the first of several callers is
  cancelled. If the send fails, all of them get the error.
- Request the members of a guild again if Discord refused the request because of its
  rate limit, or if it may be lost because the session was resumed or the guild
  was unavailable.
- Become ready if the connection is lost while the members of a guild are requested,
  and request them again after the session is resumed.
- Dispatch the event of a guild that arrives after :func:`on_ready` if its members
  can't be requested, and request them again after the session is resumed.
- Call :func:`on_guild_join` once for each guild that the client joins, also before
  :func:`on_ready`, or if a new session starts while its members load.
- Don't call :func:`on_guild_join` for other guilds, or :func:`on_guild_available`
  for one that became unavailable while its members loaded. Call neither for one
  that the client left meanwhile.
- Forget guilds that aren't part of a shard's new session. They stayed in
  :attr:`AutoShardedClient.guilds`.
- End :meth:`Guild.chunk` when the client is removed from the guild.
- Return the members that have arrived, which can be none, from a :meth:`Guild.chunk`
  that ends early because of a new session, a removal or :meth:`Client.close`. It
  doesn't raise.
- Follow the members who join, leave or change while :meth:`Guild.chunk` runs. Its result
  could have members who left, or old details, which ``cache=True`` then cached.
- Don't return or cache a member who leaves before the answer to
  :meth:`Guild.query_members` comes.
- Don't become ready or announce guilds once :meth:`Client.close` was called, and end
  :meth:`Guild.chunk`. :meth:`AutoShardedClient.is_ready` is ``False`` after it.
- Don't call :func:`on_ready` early if the client gets three sessions in a row.
- Don't call :func:`on_ready` early and twice on Python 3.11 and older if the client
  gets a new session while guilds or members arrive.
- Close the client even if a cleanup waits for :meth:`Guild.chunk`, for example
  :meth:`Cog.cog_unload <.ext.commands.Cog.cog_unload>` after Ctrl+C or a fatal close
  code, or :meth:`Translator.unload <.app_commands.Translator.unload>`. Both waited for
  each other forever.
- Behavior change: :meth:`Client.close` ends each :meth:`Guild.chunk` when it starts, not
  at its end. Until the connection is closed, new calls return an empty list at once, and
  :meth:`Guild.query_members` raises :exc:`asyncio.TimeoutError`. An answer that came while
  the client closed still counted before. The same goes for a connection that nobody reads
  any more because :meth:`Client.connect` was cancelled or has failed. A
  :class:`~.ext.commands.Cog` that is unloaded by :meth:`Bot.close <.ext.commands.Bot.close>`
  while the client is connected still gets all members.
- End :meth:`Guild.chunk` when its shard is disconnected by :meth:`ShardInfo.disconnect`,
  with the members that have arrived. It waited until the shard had a new session, and so
  did every later call for that :class:`Guild`. Later calls now raise
  :exc:`ConnectionResetError` at once, as always without a connection.
- Raise :exc:`asyncio.TimeoutError` from :meth:`Guild.query_members` at once in that case.
- Don't send the request of a :meth:`Guild.query_members` that has ended while the rate limit
  held it, for example because the client was removed from the guild. Such a call waited for
  up to a minute, and could raise :exc:`ConnectionResetError` after :meth:`Client.close`. It
  now raises :exc:`asyncio.TimeoutError` at once, as documented.
- Return members from :meth:`Guild.query_members` who left and joined again while the rate
  limit held the request. They were missing.
- Free the memory of :meth:`Guild.query_members` calls that failed.
- Free the memory of guilds that were still loading when the client was closed.
- Cache the members if ``Guild.chunk(cache=True)`` is called while a call without
  ``cache`` runs.

Waiting for events:

- Keep an error in the ``check`` of one :meth:`Client.wait_for` away from everybody
  else. If the check cancelled its own task and then returned true or raised an error,
  raised :exc:`asyncio.CancelledError`, or returned something without a truth value,
  such as a NumPy array, the other waiting tasks and the event handlers missed the
  event, and the bot could stop.
- Let a ``check`` dispatch the event that it is checking. Other waiting tasks could be
  forgotten, and the event handlers missed the event.
- Behavior change: if a ``check`` calls :meth:`Client.wait_for`, the new call waits for
  the next event. It returned the event that was being checked, from before the call.
- Forget a :meth:`Client.wait_for` when it is over. After a timeout or a cancellation,
  the client kept it, with its ``check`` and everything that the ``check`` refers to,
  until the same event came again.
- Dispatch events to everybody if an earlier event loop of the client was closed while
  a task still waited for the event. The first such event raised :exc:`RuntimeError`,
  and later ones could raise :exc:`asyncio.InvalidStateError`, so the other waiting
  tasks and the event handlers missed them.
- |commands| Call every listener with :func:`asyncio.eager_task_factory`, also if one
  removes itself. The listener after it missed the event. As without eager tasks, an
  event is for those who were listeners when it was dispatched: a listener that another
  one adds meanwhile no longer gets it, and one that another one removes still does.
- Keep errors in the functions of ``DiscordWebSocket.wait_for()`` away from the
  connection and from each other, and forget a call when its future is done. An error in
  ``result`` ended the connection. Behavior change: if a ``predicate`` calls
  ``DiscordWebSocket.wait_for()``, the new call waits for the next event.
- Stay connected if the ``check`` of a wait for a deleted message calls
  :meth:`Client.clear`. :meth:`Client.start` ended with a :exc:`ValueError`.
- Take exactly the deleted messages out of the cache if a ``check`` changes
  :attr:`RawBulkMessageDeleteEvent.cached_messages`. Messages stayed in the cache, or
  :meth:`Client.start` ended with a :exc:`ValueError`.
- Behavior change: :meth:`Client.wait_for` raises :exc:`ClientException` once the client is
  closed, until :meth:`Client.clear` is called. :class:`Client` raised an
  :exc:`AttributeError`, and :class:`AutoShardedClient` waited although no events come.
- Let :meth:`Client.wait_for` and :meth:`Client.wait_until_ready` begin between
  :meth:`Client.clear` and :meth:`Client.start` in another event loop, for example in a
  second :func:`asyncio.run`. They raised a :exc:`RuntimeError` or waited forever. They
  still do if the earlier event loop was left without closing it.

Connecting, reconnecting and closing:

- Tell Discord that the session is over when the client closes. The bot could look
  online for a while after it.
- Ask for the same API version and encoding when the client falls back to the default
  gateway because the address for resuming answers with a server error.
- Answer Discord's heartbeat requests at once, also when the client has reached its
  limit on sending. It received no events until it could send again.
- End the heartbeat thread when its event loop is closed. It could stay forever and
  log a warning every 10 seconds.
- Close the client before :exc:`PrivilegedIntentsRequired` is raised, like for other
  errors that end the connection.
- Don't call an overridden :meth:`Client.close` again after the bot closed itself with
  ``reconnect=False``.
- Close a connection that the client gives up, for example because logging in took too
  long. It stayed open and kept sending heartbeats.
- Don't raise :exc:`AttributeError` from :meth:`Client.start` if the client is closed
  just before it logs in and has an :func:`on_disconnect` handler.
- Finish closing the client if a task that waits for :meth:`Client.close` is cancelled,
  for example by :func:`asyncio.wait_for`. A cleanup that runs while the client closes
  can call :meth:`Client.close`, which returns at once there.
- Close the client in a :meth:`Client.close` that follows a cancelled one or waits for it. It
  only raised :exc:`asyncio.CancelledError` again. If everything was cancelled right after
  the first call, for example at the end of :func:`asyncio.run`, the client stayed
  connected.
- Close the client only once if such a cleanup calls :meth:`Client.close` while
  :func:`asyncio.eager_task_factory` is in use. :meth:`Client.is_closed` is ``True`` in it
  there, too.
- Let the cleanups of :meth:`Client.close` wait for events and dispatch them if the closing
  follows a cancelled one, or if the event loop of the client is closed, for example in a
  second :func:`asyncio.run`. These calls raised an :exc:`AttributeError` or a
  :exc:`RuntimeError`.
- Finish closing the client if a cleanup raises, for example
  :meth:`Translator.unload() <.app_commands.Translator.unload>`. :meth:`Client.close`
  still raises the error.
- Keep trying if the first connection is lost before Discord has said hello.
  :meth:`Client.start` raised :exc:`AttributeError`.
- Start a new session at the default gateway, not at the address for resuming the old
  one.
- Log in again if the connection is lost before the client has a session. It tried to
  resume a session without an ID.
- Pause between attempts if Discord accepts the connection but ends it before the
  client is logged in. The client reconnected as fast as it could. If Discord refuses
  to resume a session, the pause is 1 to 5 seconds.
- Keep the address for resuming a session after an outage. Until the next new session,
  the client resumed at the default gateway, which can disconnect it more often.
- Try the default gateway if the address for resuming a session can't be reached. The
  client tried the same address forever.
- Return from :meth:`Client.start` when the client is closed during a pause between
  attempts. It could take up to 17 minutes.
- Start a new session if Discord says that the old one has timed out or its sequence
  number is invalid (close codes 4009 and 4007). The client tried to resume it forever.
- Notice Discord's close code if the connection is already going down. The client
  reconnected after errors such as an invalid token.
- End :meth:`Client.start` with :exc:`ConnectionClosed` if the connection is lost and
  ``reconnect`` is ``False``. The client reconnected anyway. It still does when Discord
  asks for it.
- Send heartbeats after the client was closed, cleared and started again without
  ``async with``. :meth:`Client.wait_for` works from :meth:`Client.clear` on.
- Let :class:`AutoShardedClient` start again after a cancelled start. It could end at
  once.
- Return from :meth:`Client.start` only when the client has finished closing. It
  couldn't be cleared safely right after.
- Keep :attr:`Client.user` if :meth:`Client.clear` is called while the client is connected.
  The next voice state event ended :meth:`Client.start` with an :exc:`AttributeError`.
- Raise :exc:`ClientException` from :meth:`Client.clear` while the client is closing.
  The closing went on in the reopened client and broke it.
- Start a new session after :meth:`Client.clear`. A reopened client could resume the
  session from before, and then never became ready.
- End a :meth:`Client.start` from before :meth:`Client.clear`. It could open a second
  connection for the reopened client, or close it. If it is still logging in, it raises
  :exc:`ClientException`.
- Don't call :func:`on_disconnect` of a reopened client because of a
  :meth:`Client.start` from before :meth:`Client.clear`.
- Behavior change: end a :meth:`Client.login` from before :meth:`Client.clear` at its next
  reply from Discord, with a :exc:`ClientException`. It ran :meth:`Client.setup_hook` a
  second time, and could replace :attr:`Client.user` and :attr:`Client.application` of the
  reopened client.
- Keep the token of a reopened client if a :meth:`Client.login` from before
  :meth:`Client.clear` fails. All requests of the client failed after that.
- |commands| Behavior change: end a :meth:`Bot.close() <.ext.commands.Bot.close>` from
  before :meth:`Client.clear` once the client is reopened. If a cog took long to unload,
  it removed cogs of the reopened bot and closed it.
- Behavior change: send at most 110 messages to the gateway in any 60 seconds. Up to 220
  could go out at once, and Discord documents a limit of 120. A client that sends a lot can
  wait longer now.
- Keep sending to the gateway when the clock of the computer is set back. The client could
  wait until the clock had caught up.
- Let a client start again after :meth:`Client.close` and :meth:`Client.clear`. It
  raised "Session is closed". If you gave the client a connector, set a new one first.
- Stop when :meth:`Client.start` is cancelled in the moment in which the client has connected
  or has failed to, for example by Ctrl+C in :meth:`Client.run`. Before Python 3.12, the
  client went on. :meth:`ShardInfo.connect`, :meth:`Client.wait_for` and
  :meth:`Guild.query_members` lost a cancellation in the same way.
- Don't log "Task exception was never retrieved" if the client is closed while it connects.
  This also only happened before Python 3.12.
- Keep the whole :class:`CustomActivity` of a client for its next login when
  :attr:`Client.activity` is read. The first read removed its name: the next one returned an
  :class:`Activity` without a name, and the next login sent it like that.

User updates:

- Set :attr:`User.system` in the ``before`` user of :func:`on_user_update`. Reading it
  raised an :exc:`AttributeError`.

Shards:

- Try again if Discord drops the new connection of a shard before it has said hello.
  :meth:`Client.start` raised an internal error, and the client stopped.
- Let each shard pause on its own between attempts to connect. The pause of one shard
  held up all others, and :meth:`Client.start` after the client was closed.
- Open only one connection if :meth:`ShardInfo.connect` or :meth:`ShardInfo.reconnect`
  is called for a shard that is already connecting. A second one stopped the client.
- Don't replace the connection of a shard that :meth:`ShardInfo.connect` connected again
  because of an earlier loss, or connect it after :meth:`ShardInfo.disconnect`.
- End :meth:`Client.start` when it is cancelled while a shard connects. The client went
  on, for example after the first Ctrl+C.
- Connect a shard in the background if a call of :meth:`ShardInfo.connect` or
  :meth:`ShardInfo.reconnect` is cancelled. It stayed down.
- End :meth:`Client.start` if the client is closed before all shards are launched. It
  tried to launch them forever.
- Finish closing an :class:`AutoShardedClient` if a task that waits for
  :meth:`Client.close` is cancelled. A cleanup can call :meth:`Client.close`, too.
- Keep a shard's address for resuming if it answered with a server error. Until the next
  new session, the shard resumed at the default gateway.
- Try the default gateway if a shard's address for resuming ends each connection before
  the shard is logged in. The shard tried the same address forever.
- Pause between the attempts of a shard if Discord accepts the connection but ends it
  before the shard is logged in. If Discord refuses to resume a session, the pause is 1
  to 5 seconds.
- Connect lost shards in the order in which they were lost. One that kept failing could
  keep others from getting a turn.
- Resume the session of a shard after a network error, a failed attempt, or
  :meth:`ShardInfo.connect` on a shard that was lost. It started a new session, and
  missed the events in between.
- Keep trying to launch a shard, however long Discord can't be reached.
  :meth:`Client.start` raised :exc:`RecursionError` after more than an hour.
- Close the client and raise the error from :meth:`Client.start` if a shard can't be
  launched and ``reconnect`` is ``False``. The client tried again forever.
- Close the connection of a shard if an answer to Discord can't be sent. It stayed open
  and kept sending heartbeats, next to the new one.
- Raise every error that ends a sharded client with ``reconnect=False``.
  :meth:`Client.start` returned as if the client had been closed on purpose.
- Don't raise from :meth:`Client.start`, or call an overridden :meth:`Client.close`
  again, because of what happens to a shard while the client closes.
- Finish closing an :class:`AutoShardedClient` if a cleanup raises.
  :meth:`Client.close` still raises the error.
- Close a shard properly if it connects while the client closes. Its connection was only
  cut off.
- Close a shard if its :meth:`ShardInfo.disconnect` is cancelled. The connection stayed
  open, and nothing read it.
- Forget the shards when :meth:`Client.clear` reopens a closed client. A
  :class:`ShardInfo` from before could open a connection that nothing closed.
- Keep receiving events until :meth:`Client.close` closes the shards. If a cleanup takes
  long, each shard stopped after its next event.
- End a :meth:`Client.start` of an :class:`AutoShardedClient` from before
  :meth:`Client.clear`. It went on in the reopened client.
- Return from :meth:`Client.start` only when an :class:`AutoShardedClient` has finished
  closing. :meth:`Client.clear` can follow at once.
- Don't raise :exc:`RuntimeError` from :meth:`AutoShardedClient.change_presence` if a
  shard is launched meanwhile. :attr:`Guild.me` shows the new presence only in the
  guilds of the shards that got it.
- Behavior change: show a new presence in :attr:`Guild.me` as soon as the shard of the guild
  has sent it. :meth:`AutoShardedClient.change_presence` waited for all shards first, and
  could then replace a newer presence.
- Keep the newest presence in :attr:`Guild.me` if calls of :meth:`Client.change_presence`
  overlap and the earlier one returns last. It also replaced the presence of a later
  connection.
- Show the presence of the bot in :attr:`Guild.me` of a guild that arrives later than the
  presence: after the login, when the bot joins it, or when its outage ends. It had no
  activity and the status ``offline`` until the next :meth:`Client.change_presence`, also if
  the client had got an ``activity`` or a ``status`` for the login.
- Behavior change: after a login without a presence the status of :attr:`Guild.me` is
  ``online``, no longer ``offline``. With the presences intent Discord sends the presence of
  the login. The library replaces it with the last one that the bot has sent.
- Behavior change: send at most 5 changes of the presence in 20 seconds for each shard.
  Discord ignored more of them without an error, and :attr:`Guild.me` showed a presence that
  nobody saw. Now :meth:`Client.change_presence` waits, which can take about 20 seconds, or
  longer if the limit on all messages is used up or the connection is lost. Only the last
  one of the calls that wait is sent, and the others return together with it. If the client
  or the shard is closed meanwhile, they raise :exc:`ConnectionResetError`. They also do if
  the connection is lost while the client closes or after :meth:`Client.connect` has ended,
  because it doesn't connect again.
- Behavior change: if calls of :meth:`AutoShardedClient.change_presence` overlap, the last
  call decides on every shard. An earlier one that took longer at the first shards could
  replace its presence on the others.
- Keep the number of shards of a reopened :class:`AutoShardedClient` if a
  :meth:`Client.start` from before :meth:`Client.clear` gets another one from Discord.
  The client could use the wrong shard for a guild, or none.
- Behavior change: log in with one shard after the other, at least 5 seconds apart, if
  :meth:`ShardInfo.reconnect` is called for several shards at once. Discord refused all but
  the first one, and each refusal used up one of the bot's logins for the day. The same
  holds for a client that is closed and started again right after it has logged in. Bots
  with their own :meth:`Client.before_identify_hook` aren't affected.

.. _vp2p7p1:

v2.7.1
-------

Bug Fixes
~~~~~~~~~~

- Fix memory leak when using :class:`ui.LayoutView` and removing items but those items not being removed from internal cache.
- Fix ``aiohttp`` deprecation warning for websocket timeouts (:issue:`10418`)

Miscellaneous
~~~~~~~~~~~~~~

- Show ``davey`` dependency output in ``python -m discord --version`` to debug DAVE issues
- Raise an error and warn when ``davey`` is not installed and using voice
- Change how views are bound to the internal cache when using interactions

.. _vp2p7p0:

v2.7.0
-------

New Features
~~~~~~~~~~~~~

- Add DAVE protocol support for voice connections (:issue:`10300`)
- Add support for new :class:`ui.Modal` components (:issue:`10390`)
    - :class:`CheckboxGroupComponent` corresponds to :class:`ui.CheckboxGroup`
    - :class:`CheckboxComponent` corresponds to :class:`ui.Checkbox`
    - :class:`RadioGroupComponent` corresponds to :class:`ui.RadioGroup`
    - :class:`CheckboxGroupOption` and :class:`RadioGroupOption` allow creating these options

- Add timestamp converter and transformer for use with new ``@time`` markdown option (:issue:`10388`)
    - This is accessible via :class:`app_commands.Timestamp` and :class:`ext.commands.Timestamp` as an annotation

- Add several new permissions:
    - :attr:`Permissions.bypass_slowmode` (:issue:`10350`)
    - :attr:`Permissions.set_voice_channel_status` (:issue:`10279`)
    - :attr:`Permissions.pin_messages`

- Add ``client`` parameter to :meth:`PartialEmoji.from_str` (:issue:`10407`)
- Add support for user collectibles accessible via :attr:`User.collectibles` and :attr:`Member.collectibles` (:issue:`10277`)
- Add :meth:`Message.is_forwardable` to check if a message can be forwarded (:issue:`10353`)
- Add support for getting an integration's scopes (:issue:`10352`)
- Add :attr:`Interaction.command_id` and :attr:`Interaction.custom_id` helpers (:issue:`10321`)
- Support new fields in :meth:`Member.edit` (:issue:`10303`)
- Add support for getting role member counts via :meth:`Guild.role_member_counts`
- Add :attr:`MessageType.is_deletable`
- Add ``reason`` keyword argument to :meth:`Client.delete_invite` (:issue:`10318`, :issue:`10340`)
- Add ``silent`` parameter to :meth:`ForumChannel.create_thread` (:issue:`10304`)
- Add support for :attr:`MessageType.emoji_added` (:issue:`10284`)
- Add channel attribute to automod quarantine user AuditLogAction (:issue:`10274`)

Bug Fixes
~~~~~~~~~~

- Fix FFmpeg errors not sent to after callback (:issue:`10387`)
- Fix :meth:`Webhook.edit_message` missing the view parameter (:issue:`10395`, :issue:`10398`)
- Fix :meth:`TextChannel.purge` failing when encountering certain system messages
- Fix :attr:`Message.call` raising an attribute error when accessed (:issue:`10404`)
- Fix certain component IDs not being able to be settable afterwards
- Fix :class:`ui.Modal` not raising when hitting the 5 item limit
- Fix :attr:`ui.Item.row` not being set appropriately when used in a :class:`ui.Modal` (:issue:`10397`)
- Fix ``compression.zstd`` not working as expected when Discord does not send encoding information (:issue:`10344`)
- Fix rare bug where :attr:`Client.latency` was incorrect due to not updating heartbeat state
- Fix overzealous exporting of symbols within an internal ``primary_guild`` module (:issue:`10295`)
- Close websocket when reconnecting websocket during polling (:issue:`10409`)
- Use :meth:`ui.View.walk_children` when removing items from the view cache (:issue:`10402`)
- |commands| Fix flag annotations not working under Python 3.14
- |commands| Fix decorator order mattering for hybrid commands
- |commands| Fix :meth:`~ext.commands.Context.from_interaction` derived :attr:`Message.type` being incorrect

Miscellaneous
~~~~~~~~~~~~~~

- Allow :class:`ui.View` initialization without a running event loop (:issue:`10367`)
- Optimise :func:`utils.find` and specialise :func:`utils.as_chunks` (:issue:`10351`)
- Detach :attr:`ui.Item.view` when the item is removed (:issue:`10348`)
- Change ``description`` to be optional when creating emoji (:issue:`10346`)
- Don't assume Python 3.14 always has ``compression.zstd`` (:issue:`10328`)
- Use webp as the default emoji URL format
- |tasks| Log handled exceptions before sleeping


.. _vp2p6p4:

v2.6.4
-------

Bug Fixes
~~~~~~~~~~

- Fix :class:`InviteType` and :class:`ReactionType` not being exported (:issue:`10310`)
- Fix :class:`ui.Modal` submits not working for components without a ``custom_id`` (:issue:`10307`)
- Fix ``required`` keyword argument missing in most :class:`ui.Select` classes (:issue:`10307`)
- Fix incorrect handling of :class:`ui.Modal` submit data when using selects (:issue:`10307`)
- Fix potential exception when assigning :attr:`ui.Container.children`
- Fix :attr:`ui.Section.accessory` setter not updating internal state leading to an exception

Miscellaneous
~~~~~~~~~~~~~~

- Use ``compression.zstd`` from the standard library if available on Python 3.14 (:issue:`10323`)

.. _vp2p6p3:

v2.6.3
-------

Bug Fixes
~~~~~~~~~~

- Fix :attr:`ui.Select.required` not being applied properly
- Fix potential attribute error when accessing :class:`LabelComponent`
- Fix issue when stacking decorators such as :func:`app_commands.guild_install` and :func:`app_commands.user_install`

.. _vp2p6p2:

v2.6.2
-------

Bug Fixes
~~~~~~~~~~

- Fix a bug with :class:`ui.DynamicItem` causing it to fail at runtime when passing a generic.

.. _vp2p6p1:

v2.6.1
-------

Bug Fixes
~~~~~~~~~~

- Fix :attr:`ui.Section.children` and :attr:`ui.Section.accessory` having ``None`` as the :attr:`Item.parent` (:issue:`10269`)
- Fix error when using a :class:`ui.DynamicItem` inside an :class:`ui.Section`
- Fix :class:`ui.DynamicItem` not working when set as an :attr:`ui.Section.acessory` (:issue:`10271`)
- Fix :attr:`ui.LayoutView.total_children_count` being inaccurate when adding nested items
- Fix crash when accessing :attr:`AuditLogEntry.category` for unknown audit log actions
- |tasks| Add logging statement when a handled exception occurs (:issue:`10276`)

.. _vp2p6p0:

v2.6.0
--------

New Features
~~~~~~~~~~~~~~

- Add support for Discord's "Components v2" (:issue:`10166`)
    - A new :class:`ui.LayoutView` is used to use these components which requires manual layouting.
    - Backwards compatibility is maintained with everything, including :class:`ui.DynamicItem`.
    - Adds the following new components with their UI counterpart
        - :class:`SectionComponent` corresponds to  :class:`ui.Section`
        - :class:`TextDisplay` corresponds to  :class:`ui.TextDisplay`
        - :class:`ThumbnailComponent` corresponds to  :class:`ui.Thumbnail`
        - :class:`MediaGalleryComponent` corresponds to  :class:`ui.MediaGallery`
        - :class:`FileComponent` corresponds to  :class:`ui.File`
        - :class:`SeparatorComponent` corresponds to  :class:`ui.Separator`
        - :class:`Container` corresponds to  :class:`ui.Container`
        - :class:`ActionRow` corresponds to  :class:`ui.ActionRow`

- Add support for the first phase for :class:`discord.ui.Modal` improvements.
    - This allows :class:`discord.ui.Select` within modals
    - This also allows :class:`discord.ui.Label` for better control of the forms within modals.
    - This changes :attr:`discord.ui.TextInput.label` to be optional and is deprecated over :class:`discord.ui.Label`.
    - As of this writing, this Discord update is not available to users yet.

- Add support for guild tags (also known as primary guilds) (:issue:`10211`)
    - This is through the :class:`PrimaryGuild` class.
    - You retrieve this via :attr:`Member.primary_guild`.

- Add support for the new pins endpoint (:issue:`10205`)
    - This turns :meth:`abc.Messageable.pins` into an async iterator.
    - The old eager behaviour of using ``await`` is still supported, but is now deprecated.

- Add support for guild onboarding (:issue:`10226`, :issue:`9260`)
- Add support for :attr:`MemberFlags.automod_quarantined_guild_tag` (:issue:`10236`)
- Add support new gradient and holographic role colours (:issue:`10214`, :issue:`10225`)
- Add :attr:`Locale.language_code` attribute (:issue:`10222`)
- Add support for guest invites (:issue:`10220`)
- Add :attr:`File.uri` to get the ``attachment://<filename>`` URI of a file
- Add support for :meth:`InteractionResponse.launch_activity` responses (:issue:`10193`)
- Add ability to create a media-only forum channel via ``media`` parameter in :meth:`Guild.create_forum` (:issue:`10170`)
- Add :attr:`Interaction.filesize_limit` (:issue:`10159`)
- Add new colours from the new Discord themes (:issue:`10152`)
    - This updates the old :meth:`Colour.dark_theme`, :meth:`Colour.light_theme`, :meth:`Colour.light_embed` and :meth:`Colour.dark_embed`
    - This adds :meth:`Colour.ash_theme`, :meth:`Colour.ash_embed`, :meth:`Colour.onyx_theme`, and :meth:`Colour.onyx_embed`

- Add support for new fields to read in :class:`Activity` (:issue:`10227`)
    - Adds the new :class:`StatusDisplayType` enum

- Add :meth:`Permissions.apps` classmethod category (:issue:`10147`)
- Add more attributes to :class:`app_commands.AppCommandThread` and :class:`app_commands.AppCommandChannel` (:issue:`10180`, :issue:`10252`)

Bug Fixes
~~~~~~~~~~~

- Fix context install decorators to explicitly restrict commands
- Fix error when sending non-interactive views via partial webhooks (:issue:`10235`)
- Fix voice connection issues and upgrade the voice version to 8 (:issue:`10210`)
- Fix calculation of hashed rate limit keys (:issue:`10215`)
- Fix :attr:`Thread.applied_tags` being empty for media channels (:issue:`10178`)
- Fix :meth:`Embed.to_dict` for user-inherited Embed classes (:issue:`10173`)
- Fix potentially stuck ratelimit buckets in certain circumstances (:issue:`10160`)
- Fix ``__bool__`` being incorrect for :class:`Embed` (:issue:`10154`)
- Fix audit log ``automod_rule_trigger_type`` extra being missing (:issue:`10244`)
- Properly transform media channels in app commands (:issue:`10177`)
- |commands| Fix certain converters not working under ``Optional`` type hint in hybrids (:issue:`10239`, :issue:`10245`)

Miscellaneous
~~~~~~~~~~~~~~

- Skip ``GUILD_MEMBER_ADD`` if the member is already cached (:issue:`10238`)
- Deprecate various methods involving guild creation (:issue:`10164`, :issue:`10246`)
- Deprecate the ``with_expiration`` parameter in :meth:`Client.fetch_invite` (:issue:`10259`)
- Allow creating NSFW voice/stage channels (:issue:`10200`)
- The :class:`Invite` is now returned when using :meth:`Invite.delete` or :meth:`Client.delete_invite` (:issue:`10181`)
- Copy Select options when creating View class (:issue:`10143`)
- Update PyNaCl minimum version dependency (:issue:`10127`)

.. _vp2p5p2:

v2.5.2
-------

Bug Fixes
~~~~~~~~~~

- Fix a serialization issue when sending embeds (:issue:`10126`)

.. _vp2p5p1:

v2.5.1
-------

Bug Fixes
~~~~~~~~~~

- Fix :attr:`InteractionCallbackResponse.resource` having incorrect state (:issue:`10107`)
- Create :class:`ScheduledEvent` on cache miss for :func:`on_scheduled_event_delete` (:issue:`10113`)
- Add defaults for :class:`Message` creation preventing some crashes (:issue:`10115`)
- Fix :meth:`Attachment.is_spoiler` and :meth:`Attachment.is_voice_message` being incorrect (:issue:`10122`)


.. _vp2p5p0:

v2.5.0
-------

New Features
~~~~~~~~~~~~~

- Add support for message forwarding (:issue:`9950`)
    - Adds :class:`MessageReferenceType`
    - Adds :class:`MessageSnapshot`
    - Adds ``type`` parameter to :class:`MessageReference`, :meth:`MessageReference.from_message`, and :meth:`PartialMessage.to_reference`
    - Add :meth:`PartialMessage.forward`

- Add SKU subscriptions support (:issue:`9930`)
    - Adds new events :func:`on_subscription_create`, :func:`on_subscription_update`, and :func:`on_subscription_delete`
    - Add :class:`SubscriptionStatus` enum
    - Add :class:`Subscription` model
    - Add :meth:`SKU.fetch_subscription` and :meth:`SKU.subscriptions`

- Add support for application emojis (:issue:`9891`)
    - Add :meth:`Client.create_application_emoji`
    - Add :meth:`Client.fetch_application_emoji`
    - Add :meth:`Client.fetch_application_emojis`
    - Add :meth:`Emoji.is_application_owned`

- Support for Soundboard and VC effects (:issue:`9349`)
    - Add :class:`BaseSoundboardSound`, :class:`SoundboardDefaultSound`, and :class:`SoundboardSound`
    - Add :class:`VoiceChannelEffect`
    - Add :class:`VoiceChannelEffectAnimation`
    - Add :class:`VoiceChannelEffectAnimationType`
    - Add :class:`VoiceChannelSoundEffect`
    - Add :meth:`VoiceChannel.send_sound`
    - Add new audit log actions: :attr:`AuditLogAction.soundboard_sound_create`, :attr:`AuditLogAction.soundboard_sound_update`, and :attr:`AuditLogAction.soundboard_sound_delete`.
    - Add :attr:`Intents.expressions` and make :attr:`Intents.emojis` and :attr:`Intents.emojis_and_stickers` aliases of that intent.
    - Add new events: :func:`on_soundboard_sound_create`, :func:`on_soundboard_sound_update`, :func:`on_soundboard_sound_delete`, and :func:`on_voice_channel_effect`.
    - Add methods and properties dealing with soundboards:
        - :attr:`Client.soundboard_sounds`
        - :attr:`Guild.soundboard_sounds`
        - :meth:`Client.get_soundboard_sound`
        - :meth:`Guild.get_soundboard_sound`
        - :meth:`Client.fetch_soundboard_default_sounds`
        - :meth:`Guild.fetch_soundboard_sound`
        - :meth:`Guild.fetch_soundboard_sounds`
        - :meth:`Guild.create_soundboard_sound`

- Add support for retrieving interaction responses when sending a response (:issue:`9957`)
    - Methods from :class:`InteractionResponse` now return :class:`InteractionCallbackResponse`
    - Depending on the interaction response type, :attr:`InteractionCallbackResponse.resource` will be different

- Add :attr:`PartialWebhookChannel.mention` attribute (:issue:`10101`)
- Add support for sending stateless views for :class:`SyncWebhook` or webhooks with no state (:issue:`10089`)
- Add richer :meth:`Role.move` interface (:issue:`10100`)
- Add support for :class:`EmbedFlags` via :attr:`Embed.flags` (:issue:`10085`)
- Add new flags for :class:`AttachmentFlags` (:issue:`10085`)
- Add :func:`on_raw_presence_update` event that does not depend on cache state (:issue:`10048`)
    - This requires setting the ``enable_raw_presences`` keyword argument within :class:`Client`.

- Add :attr:`ForumChannel.members` property. (:issue:`10034`)
- Add ``exclude_deleted`` parameter to :meth:`Client.entitlements` (:issue:`10027`)
- Add :meth:`Client.fetch_guild_preview` (:issue:`9986`)
- Add :meth:`AutoShardedClient.fetch_session_start_limits` (:issue:`10007`)
- Add :attr:`PartialMessageable.mention` (:issue:`9988`)
- Add command target to :class:`MessageInteractionMetadata` (:issue:`10004`)
    - :attr:`MessageInteractionMetadata.target_user`
    - :attr:`MessageInteractionMetadata.target_message_id`
    - :attr:`MessageInteractionMetadata.target_message`

- Add :attr:`Message.forward` flag (:issue:`9978`)

- Add support for purchase notification messages (:issue:`9906`)
    - Add new type :attr:`MessageType.purchase_notification`
    - Add new models :class:`GuildProductPurchase` and :class:`PurchaseNotification`
    - Add :attr:`Message.purchase_notification`

- Add ``category`` parameter to :meth:`.abc.GuildChannel.clone` (:issue:`9941`)
- Add support for message call (:issue:`9911`)
    - Add new models :class:`CallMessage`
    - Add :attr:`Message.call` attribute

- Parse full message for message edit event (:issue:`10035`)
    - Adds :attr:`RawMessageUpdateEvent.message` attribute
    - Potentially speeds up :func:`on_message_edit` by no longer copying data

- Add support for retrieving and editing integration type configuration (:issue:`9818`)
    - This adds :class:`IntegrationTypeConfig`
    - Retrievable via :attr:`AppInfo.guild_integration_config` and :attr:`AppInfo.user_integration_config`.
    - Editable via :meth:`AppInfo.edit`

- Allow passing ``None`` for ``scopes`` parameter in :func:`utils.oauth_url` (:issue:`10078`)
- Add support for :attr:`MessageType.poll_result` messages (:issue:`9905`)
- Add various new :class:`MessageFlags`
- Add :meth:`Member.fetch_voice` (:issue:`9908`)
- Add :attr:`Guild.dm_spam_detected_at` and :meth:`Guild.is_dm_spam_detected` (:issue:`9808`)
- Add :attr:`Guild.raid_detected_at` and :meth:`Guild.is_raid_detected` (:issue:`9808`)
- Add :meth:`Client.fetch_premium_sticker_pack` (:issue:`9909`)
- Add :attr:`AppInfo.approximate_user_install_count` (:issue:`9915`)
- Add :meth:`Guild.fetch_role` (:issue:`9921`)
- Add :attr:`Attachment.title` (:issue:`9904`)
- Add :attr:`Member.guild_banner` and :attr:`Member.display_banner`
- Re-add ``connector`` parameter that was removed during v2.0 (:issue:`9900`)
- |commands| Add :class:`~discord.ext.commands.SoundboardSoundConverter` (:issue:`9973`)

Bug Fixes
~~~~~~~~~~

- Change the default file size limit for :attr:`Guild.filesize_limit` to match new Discord limit of 10 MiB (:issue:`10084`)
- Handle improper 1000 close code closures by Discord
    - This fixes an issue causing excessive IDENTIFY in large bots

- Fix potential performance regression when dealing with cookies in the library owned session (:issue:`9916`)
- Add support for AEAD XChaCha20 Poly1305 encryption mode (:issue:`9953`)
    - This allows voice to continue working when the older encryption modes eventually get removed.
    - Support for DAVE is still tentative.

- Fix large performance regression due to polls when creating messages
- Fix cases where :attr:`Member.roles` contains a ``None`` role (:issue:`10093`)
- Update all channel clone implementations to work as expected (:issue:`9935`)
- Fix bug in :meth:`Client.entitlements` only returning 100 entries (:issue:`10051`)
- Fix :meth:`TextChannel.clone` always sending slowmode when not applicable to news channels (:issue:`9967`)
- Fix :attr:`Message.system_content` for :attr:`MessageType.role_subscription_purchase` renewals (:issue:`9955`)
- Fix :attr:`Sticker.url` for GIF stickers (:issue:`9913`)
- Fix :attr:`User.default_avatar` for team users and webhooks (:issue:`9907`)
- Fix potential rounding error in :attr:`Poll.duration` (:issue:`9903`)
- Fix introduced potential TypeError when raising :exc:`app_commands.CommandSyncFailure`
- Fix :attr:`AuditLogEntry.target` causing errors for :attr:`AuditLogAction.message_pin` and :attr:`AuditLogAction.message_unpin` actions (:issue:`10061`).
- Fix incorrect :class:`ui.Select` maximum option check (:issue:`9878`, :issue:`9879`)
- Fix path sanitisation for absolute Windows paths when using ``__main__`` (:issue:`10096`, :issue:`10097`)
- |tasks| Fix race condition when setting timer handle when using uvloop (:issue:`10020`)
- |commands| Fix issue with category cooldowns outside of guild channels (:issue:`9959`)
- |commands| Fix :meth:`Context.defer <ext.commands.Context.defer>` unconditionally deferring
- |commands| Fix callable FlagConverter defaults on hybrid commands not being called (:issue:`10037`)
- |commands| Unwrap :class:`~discord.ext.commands.Parameter` if given as default to :func:`~ext.commands.parameter` (:issue:`9977`)
- |commands| Fix fallback behaviour not being respected when calling replace for :class:`~.ext.commands.Parameter` (:issue:`10076`, :issue:`10077`)
- |commands| Respect ``enabled`` keyword argument for hybrid app commands (:issue:`10001`)

Miscellaneous
~~~~~~~~~~~~~~

- Use a fallback package for ``audioop`` to allow the library to work in Python 3.13 or newer.
- Remove ``aiodns`` from being used on Windows (:issue:`9898`)
- Add zstd gateway compression to ``speed`` extras (:issue:`9947`)
    - This can be installed using ``discord.py[speed]``

- Add proxy support fetching from the CDN (:issue:`9966`)
- Remove ``/`` from being safe from URI encoding when constructing paths internally
- Sanitize invite argument before calling the invite info endpoint
- Avoid returning in finally in specific places to prevent exception swallowing (:issue:`9981`, :issue:`9984`)
- Enforce and create random nonces when creating messages throughout the library
- Revert IPv6 block in the library (:issue:`9870`)
- Allow passing :class:`Permissions` object to :func:`app_commands.default_permissions` decorator (:issue:`9951`, :issue:`9971`)


.. _vp2p4p0:

v2.4.0
-------

New Features
~~~~~~~~~~~~~

- Add support for allowed contexts in app commands (:issue:`9760`).
    - An "allowed context" is the location where an app command can be used.
    - This is an internal change to decorators such as :func:`app_commands.guild_only` and :func:`app_commands.dm_only`.
    - Add :func:`app_commands.private_channel_only`.
    - Add :func:`app_commands.allowed_contexts`.
    - Add :class:`app_commands.AppCommandContext`.
    - Add :attr:`app_commands.Command.allowed_contexts`.
    - Add :attr:`app_commands.AppCommand.allowed_contexts`.
    - Add :attr:`app_commands.ContextMenu.allowed_contexts`.

- Add support for user-installable apps (:issue:`9760`).
    - Add :attr:`app_commands.Command.allowed_installs`.
    - Add :attr:`app_commands.AppCommand.allowed_installs`.
    - Add :attr:`app_commands.ContextMenu.allowed_installs`.
    - Add :func:`app_commands.allowed_installs`.
    - Add :func:`app_commands.guild_install`.
    - Add :func:`app_commands.user_install`.
    - Add :class:`app_commands.AppInstallationType`.
    - Add :attr:`Interaction.context`.
    - Add :meth:`Interaction.is_guild_integration`.
    - Add :meth:`Interaction.is_user_integration`.

- Add support for Polls (:issue:`9759`).
    - Polls can be created using :class:`Poll` and the ``poll`` keyword-only parameter in various message sending methods.
    - Add :class:`PollAnswer` and :class:`PollMedia`.
    - Add :attr:`Intents.polls`, :attr:`Intents.guild_polls` and :attr:`Intents.dm_polls` intents.
    - Add :meth:`Message.end_poll` method to end polls.
    - Add new events, :func:`on_poll_vote_add`, :func:`on_poll_vote_remove`, :func:`on_raw_poll_vote_add`, and :func:`on_raw_poll_vote_remove`.

- Voice handling has been completely rewritten to hopefully fix many bugs (:issue:`9525`, :issue:`9528`, :issue:`9536`, :issue:`9572`, :issue:`9576`, :issue:`9596`, :issue:`9683`, :issue:`9699`, :issue:`9772`, etc.)
- Add :attr:`DMChannel.recipients` to get all recipients of a DM channel (:issue:`9760`).
- Add support for :attr:`RawReactionActionEvent.message_author_id`.
- Add support for :attr:`AuditLogAction.creator_monetization_request_created` and :attr:`AuditLogAction.creator_monetization_terms_accepted`.
- Add support for :class:`AttachmentFlags`, accessed via :attr:`Attachment.flags` (:issue:`9486`).
- Add support for :class:`RoleFlags`, accessed via :attr:`Role.flags` (:issue:`9485`).
- Add support for :attr:`ChannelType.media`, accessed via :meth:`ForumChannel.is_media`.
- Add various new permissions (:issue:`9501`, :issue:`9762`, :issue:`9759`, :issue:`9857`)
    - Add :meth:`Permissions.events`.
    - Add :attr:`Permissions.create_events`.
    - Add :attr:`Permissions.view_creator_monetization_analytics`.
    - Add :attr:`Permissions.send_polls`
    - Add :attr:`Permissions.create_polls`.
    - Add :attr:`Permissions.use_external_apps`.

- Add shortcut for :attr:`CategoryChannel.forums`.
- Add encoder options to :meth:`VoiceClient.play` (:issue:`9527`).
- Add support for team member roles.
    - Add :class:`TeamMemberRole`.
    - Add :attr:`TeamMember.role`.
    - Updated :attr:`Bot.owner_ids <.ext.commands.Bot.owner_ids>` to account for team roles. Team owners or developers are considered Bot owners.

- Add optional attribute ``integration_type`` in :attr:`AuditLogEntry.extra` for ``kick`` or ``member_role_update`` actions.
- Add support for "dynamic" :class:`ui.Item` that let you parse state out of a ``custom_id`` using regex.
    - In order to use this, you must subclass :class:`ui.DynamicItem`.
    - This is an alternative to persistent views.
    - Add :meth:`Client.add_dynamic_items`.
    - Add :meth:`Client.remove_dynamic_items`.
    - Add :meth:`ui.Item.interaction_check`.
    - Check the :resource:`dynamic_counter example <examples>` for more information.

- Add support for reading burst reactions. The API does not support sending them as of currently.
    - Add :attr:`Reaction.normal_count`.
    - Add :attr:`Reaction.burst_count`.
    - Add :attr:`Reaction.me_burst`.

- Add support for default values on select menus (:issue:`9577`).
    - Add :class:`SelectDefaultValue`.
    - Add :class:`SelectDefaultValueType`.
    - Add a ``default_values`` attribute to each specialised select menu.

- Add ``scheduled_event`` parameter for :meth:`StageChannel.create_instance` (:issue:`9595`).
- Add support for auto mod members (:issue:`9328`).
    - Add ``type`` keyword argument to :class:`AutoModRuleAction`.
    - Add :attr:`AutoModTrigger.mention_raid_protection`.
    - Add :attr:`AutoModRuleTriggerType.member_profile`.
    - Add :attr:`AutoModRuleEventType.member_update`.
    - Add :attr:`AutoModRuleActionType.block_member_interactions`.

- Add support for premium app integrations (:issue:`9453`).
    - Add multiple SKU and entitlement related classes, e.g. :class:`SKU`, :class:`Entitlement`, :class:`SKUFlags`.
    - Add multiple enums, e.g. :class:`SKUType`, :class:`EntitlementType`, :class:`EntitlementOwnerType`.
    - Add :meth:`Client.fetch_skus` and :meth:`Client.fetch_entitlement` to fetch from the API.
    - Add :meth:`Client.create_entitlement` to create entitlements.
    - Add :attr:`Client.entitlements`.
    - Add :attr:`Interaction.entitlement_sku_ids`.
    - Add :attr:`Interaction.entitlements`.
    - Add :attr:`ButtonStyle.premium` and :attr:`ui.Button.sku_id` to send a button asking the user to buy an SKU (:issue:`9845`).
    - Add support for one time purchase (:issue:`9803`).

- Add support for editing application info (:issue:`9610`).
    - Add :attr:`AppInfo.interactions_endpoint_url`.
    - Add :attr:`AppInfo.redirect_uris`.
    - Add :meth:`AppInfo.edit`.

- Add support for getting/fetching threads from :class:`Message` (:issue:`9665`).
    - Add :attr:`PartialMessage.thread`.
    - Add :attr:`Message.thread`.
    - Add :meth:`Message.fetch_thread`.

- Add support for platform and assets to activities (:issue:`9677`).
    - Add :attr:`Activity.platform`.
    - Add :attr:`Game.platform`.
    - Add :attr:`Game.assets`.

- Add support for suppressing embeds in an interaction response (:issue:`9678`).
- Add support for adding forum thread tags via webhook (:issue:`9680`) and (:issue:`9783`).
- Add support for guild incident message types (:issue:`9686`).
- Add :attr:`Locale.latin_american_spanish` (:issue:`9689`).
- Add support for setting voice channel status (:issue:`9603`).
- Add a shard connect timeout parameter to :class:`AutoShardedClient`.
- Add support for guild incidents (:issue:`9590`).
    - Updated :meth:`Guild.edit` with ``invites_disabled_until`` and ``dms_disabled_until`` parameters.
    - Add :attr:`Guild.invites_paused_until`.
    - Add :attr:`Guild.dms_paused_until`.
    - Add :meth:`Guild.invites_paused`.
    - Add :meth:`Guild.dms_paused`.

- Add support for :attr:`abc.User.avatar_decoration` (:issue:`9343`).
- Add support for GIF stickers (:issue:`9737`).
- Add support for updating :class:`ClientUser` banners (:issue:`9752`).
- Add support for bulk banning members via :meth:`Guild.bulk_ban`.
- Add ``reason`` keyword argument to :meth:`Thread.delete` (:issue:`9804`).
- Add :attr:`AppInfo.approximate_guild_count` (:issue:`9811`).
- Add support for :attr:`Message.interaction_metadata` (:issue:`9817`).
- Add support for differing :class:`Invite` types (:issue:`9682`).
- Add support for reaction types to raw and non-raw models (:issue:`9836`).
- |tasks| Add ``name`` parameter to :meth:`~ext.tasks.loop` to name the internal :class:`asyncio.Task`.
- |commands| Add fallback behaviour to :class:`~ext.commands.CurrentGuild`.
- |commands| Add logging for errors that occur during :meth:`~ext.commands.Cog.cog_unload`.
- |commands| Add support for :class:`typing.NewType` and ``type`` keyword type aliases (:issue:`9815`).
    - Also supports application commands.

- |commands| Add support for positional-only flag parameters (:issue:`9805`).
- |commands| Add support for channel URLs in ChannelConverter related classes (:issue:`9799`).


Bug Fixes
~~~~~~~~~~

- Fix emoji and sticker cache being populated despite turning the intent off.
- Fix outstanding chunk requests when receiving a gateway READY event not being cleared (:issue:`9571`).
- Fix escape behaviour for lists and headers in :meth:`~utils.escape_markdown`.
- Fix alias value for :attr:`Intents.auto_moderation` (:issue:`9524`).
- Fixes and improvements for :class:`FFmpegAudio` and all related subclasses (:issue:`9528`).
- Fix :meth:`Template.source_guild` attempting to resolve from cache (:issue:`9535`).
- Fix :exc:`IndexError` being raised instead of :exc:`ValueError` when calling :meth:`Colour.from_str` with an empty string (:issue:`9540`).
- Fix :meth:`View.from_message` not correctly creating the varying :class:`ui.Select` types (:issue:`9559`).
- Fix logging with autocomplete exceptions, which were previously suppressed.
- Fix possible error in voice cleanup logic (:issue:`9572`).
- Fix possible :exc:`AttributeError` during :meth:`app_commands.CommandTree.sync` when a command is regarded as 'too large'.
- Fix possible :exc:`TypeError` if a :class:`app_commands.Group` did not have a name set (:issue:`9581`).
- Fix possible bad voice state where you move to a voice channel with missing permissions (:issue:`9596`).
- Fix websocket reaching an error state due to received error payload (:issue:`9561`).
- Fix handling of :class:`AuditLogDiff` when relating to auto mod triggers (:issue:`9622`).
- Fix race condition in voice logic relating to disconnect and connect (:issue:`9683`).
- Use the :attr:`Interaction.user` guild as a fallback for :attr:`Interaction.guild` if not available.
- Fix restriction on auto moderation audit log ID range.
- Fix check for maximum number of children per :class:`ui.View`.
- Fix comparison between :class:`Object` classes with a ``type`` set.
- Fix handling of an enum in :meth:`AutoModRule.edit` (:issue:`9798`).
- Fix handling of :meth:`Client.close` within :meth:`Client.__aexit__` (:issue:`9769`).
- Fix channel deletion not evicting related threads from cache (:issue:`9796`).
- Fix bug with cache superfluously incrementing role positions (:issue:`9853`).
- Fix ``exempt_channels`` not being passed along in :meth:`Guild.create_automod_rule` (:issue:`9861`).
- Fix :meth:`abc.GuildChannel.purge` failing on single-message delete mode if the message was deleted (:issue:`9830`, :issue:`9863`).
- |commands| Fix localization support for :class:`~ext.commands.HybridGroup` fallback.
- |commands| Fix nested :class:`~ext.commands.HybridGroup`'s inserting manual app commands.
- |commands| Fix an issue where :class:`~ext.commands.HybridGroup` wrapped instances would be out of sync.
- |commands| Fix :class:`~ext.commands.HelpCommand` defined checks not carrying over during copy (:issue:`9843`).

Miscellaneous
~~~~~~~~~~~~~~

- Additional documentation added for logging capabilities.
- Performance increases of constructing :class:`Permissions` using keyword arguments.
- Improve ``__repr__`` of :class:`SyncWebhook` and :class:`Webhook` (:issue:`9764`).
- Change internal thread names to be consistent (:issue:`9538`).

.. _vp2p3p2:

v2.3.2
-------

Bug Fixes
~~~~~~~~~~

- Fix the ``name`` parameter not being respected when sending a :class:`CustomActivity`.
- Fix :attr:`Intents.emoji` and :attr:`Intents.emojis_and_stickers` having swapped alias values (:issue:`9471`).
- Fix ``NameError`` when using :meth:`abc.GuildChannel.create_invite` (:issue:`9505`).
- Fix crash when disconnecting during the middle of a ``HELLO`` packet when using :class:`AutoShardedClient`.
- Fix voice websocket not being closed before being replaced by a new one (:issue:`9518`).
- |commands| Fix the wrong :meth:`~ext.commands.HelpCommand.on_help_command_error` being called when ejected from a cog.
- |commands| Fix ``=None`` being displayed in :attr:`~ext.commands.Command.signature`.

.. _vp2p3p1:

v2.3.1
-------

Bug Fixes
~~~~~~~~~~

- Fix username lookup in :meth:`Guild.get_member_named` (:issue:`9451`).
- Use cache data first for :attr:`Interaction.channel` instead of API data.
    - This bug usually manifested in incomplete channel objects (e.g. no ``overwrites``) because Discord does not provide this data.

- Fix false positives in :meth:`PartialEmoji.from_str` inappropriately setting ``animated`` to ``True`` (:issue:`9456`, :issue:`9457`).
- Fix certain select types not appearing in :attr:`Message.components` (:issue:`9462`).
- |commands| Change lookup order for :class:`~ext.commands.MemberConverter` and :class:`~ext.commands.UserConverter` to prioritise usernames instead of nicknames.

.. _vp2p3p0:

v2.3.0
--------

New Features
~~~~~~~~~~~~~

- Add support for the new username system (also known as "pomelo").
    - Add :attr:`User.global_name` to get their global nickname or "display name".
    - Update :attr:`User.display_name` and :attr:`Member.display_name` to understand global nicknames.
    - Update ``__str__`` for :class:`User` to drop discriminators if the user has been migrated.
    - Update :meth:`Guild.get_member_named` to work with migrated users.
    - Update :attr:`User.default_avatar` to work with migrated users.
    - |commands| Update user and member converters to understand migrated users.

- Add :attr:`DefaultAvatar.pink` for new pink default avatars.
- Add :meth:`Colour.pink` to get the pink default avatar colour.
- Add support for voice messages (:issue:`9358`)
    - Add :attr:`MessageFlags.voice`
    - Add :attr:`Attachment.duration` and :attr:`Attachment.waveform`
    - Add :meth:`Attachment.is_voice_message`
    - This does not support *sending* voice messages because this is currently unsupported by the API.

- Add support for new :attr:`Interaction.channel` attribute from the API update (:issue:`9339`).
- Add support for :attr:`TextChannel.default_thread_slowmode_delay` (:issue:`9291`).
- Add support for :attr:`ForumChannel.default_sort_order` (:issue:`9290`).
- Add support for ``default_reaction_emoji`` and ``default_forum_layout`` in :meth:`Guild.create_forum` (:issue:`9300`).
- Add support for ``widget_channel``, ``widget_enabled``, and ``mfa_level`` in :meth:`Guild.edit` (:issue:`9302`, :issue:`9303`).
- Add various new :class:`Permissions` and changes (:issue:`9312`, :issue:`9325`, :issue:`9358`, :issue:`9378`)
    - Add new :attr:`~Permissions.manage_expressions`, :attr:`~Permissions.use_external_sounds`, :attr:`~Permissions.use_soundboard`, :attr:`~Permissions.send_voice_messages`, :attr:`~Permissions.create_expressions` permissions.
    - Change :attr:`Permissions.manage_emojis` to be an alias of :attr:`~Permissions.manage_expressions`.

- Add various new properties to :class:`PartialAppInfo` and :class:`AppInfo` (:issue:`9298`).
- Add support for ``with_counts`` parameter to :meth:`Client.fetch_guilds` (:issue:`9369`).
- Add new :meth:`Guild.get_emoji` helper (:issue:`9296`).
- Add :attr:`ApplicationFlags.auto_mod_badge` (:issue:`9313`).
- Add :attr:`Guild.max_stage_video_users` and :attr:`Guild.safety_alerts_channel` (:issue:`9318`).
- Add support for ``raid_alerts_disabled`` and ``safety_alerts_channel`` in :meth:`Guild.edit` (:issue:`9318`).
- |commands| Add :attr:`BadLiteralArgument.argument <ext.commands.BadLiteralArgument.argument>` to get the failed argument's value (:issue:`9283`).
- |commands| Add :attr:`Context.filesize_limit <ext.commands.Context.filesize_limit>` property (:issue:`9416`).
- |commands| Add support for :attr:`Parameter.displayed_name <ext.commands.Parameter.displayed_name>` (:issue:`9427`).

Bug Fixes
~~~~~~~~~~

- Fix ``FileHandler`` handlers being written ANSI characters when the bot is executed inside PyCharm.
    - This has the side effect of removing coloured logs from the PyCharm terminal due an upstream bug involving TTY detection. This issue is tracked under `PY-43798 <https://youtrack.jetbrains.com/issue/PY-43798>`_.

- Fix channel edits with :meth:`Webhook.edit` sending two requests instead of one.
- Fix :attr:`StageChannel.last_message_id` always being ``None`` (:issue:`9422`).
- Fix piped audio input ending prematurely (:issue:`9001`, :issue:`9380`).
- Fix persistent detection for :class:`ui.TextInput` being incorrect if the ``custom_id`` is set later (:issue:`9438`).
- Fix custom attributes not being copied over when inheriting from :class:`app_commands.Group` (:issue:`9383`).
- Fix AutoMod audit log entry error due to empty channel_id (:issue:`9384`).
- Fix handling of ``around`` parameter in :meth:`abc.Messageable.history` (:issue:`9388`).
- Fix occasional :exc:`AttributeError` when accessing the :attr:`ClientUser.mutual_guilds` property (:issue:`9387`).
- Fix :func:`utils.escape_markdown` not escaping the new markdown (:issue:`9361`).
- Fix webhook targets not being converted in audit logs (:issue:`9332`).
- Fix error when not passing ``enabled`` in :meth:`Guild.create_automod_rule` (:issue:`9292`).
- Fix how various parameters are handled in :meth:`Guild.create_scheduled_event` (:issue:`9275`).
- Fix not sending the ``ssrc`` parameter when sending the SPEAKING payload (:issue:`9301`).
- Fix :attr:`Message.guild` being ``None`` sometimes when received via an interaction.
- Fix :attr:`Message.system_content` for :attr:`MessageType.channel_icon_change` (:issue:`9410`).

Miscellaneous
~~~~~~~~~~~~~~

- Update the base :attr:`Guild.filesize_limit` to 25MiB (:issue:`9353`).
- Allow Interaction webhook URLs to be used in :meth:`Webhook.from_url`.
- Set the socket family of internal connector to ``AF_INET`` to prevent IPv6 connections (:issue:`9442`, :issue:`9443`).

.. _vp2p2p3:

v2.2.3
-------

Bug Fixes
~~~~~~~~~~

- Fix crash from Discord sending null ``channel_id`` for automod audit logs.
- Fix ``channel`` edits when using :meth:`Webhook.edit` sending two requests.
- Fix :attr:`AuditLogEntry.target` being ``None`` for invites (:issue:`9336`).
- Fix :exc:`KeyError` when accessing data for :class:`GuildSticker` (:issue:`9324`).


.. _vp2p2p2:

v2.2.2
-------

Bug Fixes
~~~~~~~~~~

- Fix UDP discovery in voice not using new 74 byte layout which caused voice to break (:issue:`9277`, :issue:`9278`)

.. _vp2p2p0:

v2.2.0
-------

New Features
~~~~~~~~~~~~

- Add support for new :func:`on_audit_log_entry_create` event
- Add support for silent messages via ``silent`` parameter in :meth:`abc.Messageable.send`
    - This is queryable via :attr:`MessageFlags.suppress_notifications`

- Implement :class:`abc.Messageable` for :class:`StageChannel` (:issue:`9248`)
- Add setter for :attr:`discord.ui.ChannelSelect.channel_types` (:issue:`9068`)
- Add support for custom messages in automod via :attr:`AutoModRuleAction.custom_message` (:issue:`9267`)
- Add :meth:`ForumChannel.get_thread` (:issue:`9106`)
- Add :attr:`StageChannel.slowmode_delay` and :attr:`VoiceChannel.slowmode_delay` (:issue:`9111`)
- Add support for editing the slowmode for :class:`StageChannel` and :class:`VoiceChannel` (:issue:`9111`)
- Add :attr:`Locale.indonesian`
- Add ``delete_after`` keyword argument to :meth:`Interaction.edit_message` (:issue:`9415`)
- Add ``delete_after`` keyword argument to :meth:`InteractionMessage.edit` (:issue:`9206`)
- Add support for member flags (:issue:`9204`)
    - Accessible via :attr:`Member.flags` and has a type of :class:`MemberFlags`
    - Support ``bypass_verification`` within :meth:`Member.edit`

- Add support for passing a client to :meth:`Webhook.from_url` and :meth:`Webhook.partial`
    - This allows them to use views (assuming they are "bot owned" webhooks)

- Add :meth:`Colour.dark_embed` and :meth:`Colour.light_embed` (:issue:`9219`)
- Add support for many more parameters within :meth:`Guild.create_stage_channel` (:issue:`9245`)
- Add :attr:`AppInfo.role_connections_verification_url`
- Add support for :attr:`ForumChannel.default_layout`
- Add various new :class:`MessageType` values such as ones related to stage channel and role subscriptions
- Add support for role subscription related attributes
    - :class:`RoleSubscriptionInfo` within :attr:`Message.role_subscription`
    - :attr:`MessageType.role_subscription_purchase`
    - :attr:`SystemChannelFlags.role_subscription_purchase_notifications`
    - :attr:`SystemChannelFlags.role_subscription_purchase_notification_replies`
    - :attr:`RoleTags.subscription_listing_id`
    - :meth:`RoleTags.is_available_for_purchase`

- Add support for checking if a role is a linked role under :meth:`RoleTags.is_guild_connection`
- Add support for GIF sticker type
- Add support for :attr:`Message.application_id` and :attr:`Message.position`
- Add :func:`utils.maybe_coroutine` helper
- Add :attr:`ScheduledEvent.creator_id` attribute
- |commands| Add support for :meth:`~ext.commands.Cog.interaction_check` for :class:`~ext.commands.GroupCog` (:issue:`9189`)

Bug Fixes
~~~~~~~~~~

- Fix views not being removed from message store backing leading to a memory leak when used from an application command context
- Fix async iterators requesting past their bounds when using ``oldest_first`` and ``after`` or ``before`` (:issue:`9093`)
- Fix :meth:`Guild.audit_logs` pagination logic being buggy when using ``after`` (:issue:`9269`)
- Fix :attr:`Message.channel` sometimes being :class:`Object` instead of :class:`PartialMessageable`
- Fix :class:`ui.View` not properly calling ``super().__init_subclass__`` (:issue:`9231`)
- Fix ``available_tags`` and ``default_thread_slowmode_delay`` not being respected in :meth:`Guild.create_forum`
- Fix :class:`AutoModTrigger` ignoring ``allow_list`` with type keyword (:issue:`9107`)
- Fix implicit permission resolution for :class:`Thread` (:issue:`9153`)
- Fix :meth:`AutoModRule.edit` to work with actual snowflake types such as :class:`Object` (:issue:`9159`)
- Fix :meth:`Webhook.send` returning :class:`ForumChannel` for :attr:`WebhookMessage.channel`
- When a lookup for :attr:`AuditLogEntry.target` fails, it will fallback to :class:`Object` with the appropriate :attr:`Object.type` (:issue:`9171`)
- Fix :attr:`AuditLogDiff.type` for integrations returning :class:`ChannelType` instead of :class:`str` (:issue:`9200`)
- Fix :attr:`AuditLogDiff.type` for webhooks returning :class:`ChannelType` instead of :class:`WebhookType` (:issue:`9251`)
- Fix webhooks and interactions not properly closing files after the request has completed
- Fix :exc:`NameError` in audit log target for app commands
- Fix :meth:`ScheduledEvent.edit` requiring some arguments to be passed in when unnecessary (:issue:`9261`, :issue:`9268`)
- |commands| Explicit set a traceback for hybrid command invocations (:issue:`9205`)

Miscellaneous
~~~~~~~~~~~~~~

- Add colour preview for the colours predefined in :class:`Colour`
- Finished views are no longer stored by the library when sending them (:issue:`9235`)
- Force enable colour logging for the default logging handler when run under Docker.
- Add various overloads for :meth:`Client.wait_for` to aid in static analysis (:issue:`9184`)
- :class:`Interaction` can now optionally take a generic parameter, ``ClientT`` to represent the type for :attr:`Interaction.client`
- |commands| Respect :attr:`~ext.commands.Command.ignore_extra` for :class:`~discord.ext.commands.FlagConverter` keyword-only parameters
- |commands| Change :attr:`Paginator.pages <ext.commands.Paginator.pages>` to not prematurely close (:issue:`9257`)

.. _vp2p1p1:

v2.1.1
-------

Bug Fixes
~~~~~~~~~~

- Fix crash involving GIF stickers when looking up their filename extension.

.. _vp2p1p0:

v2.1.0
-------

New Features
~~~~~~~~~~~~

- Add support for ``delete_message_seconds`` in :meth:`Guild.ban` (:issue:`8391`)
- Add support for automod related audit log actions (:issue:`8389`)
- Add support for :class:`ForumChannel` annotations in app commands
- Add support for :attr:`ForumChannel.default_thread_slowmode_delay`.
- Add support for :attr:`ForumChannel.default_reaction_emoji`.
- Add support for forum tags under :class:`ForumTag`.
    - Tags can be obtained using :attr:`ForumChannel.available_tags` or :meth:`ForumChannel.get_tag`.
    - See :meth:`Thread.edit` and :meth:`ForumChannel.edit` for modifying tags and their usage.

- Add support for new select types (:issue:`9013`, :issue:`9003`).
    - These are split into separate classes, :class:`~discord.ui.ChannelSelect`, :class:`~discord.ui.RoleSelect`, :class:`~discord.ui.UserSelect`, :class:`~discord.ui.MentionableSelect`.
    - The decorator still uses a single function, :meth:`~discord.ui.select`. Changing the select type is done by the ``cls`` keyword parameter.

- Add support for toggling discoverable and invites_disabled features in :meth:`Guild.edit` (:issue:`8390`).
- Add :meth:`Interaction.translate` helper method (:issue:`8425`).
- Add :meth:`Forum.archived_threads` (:issue:`8476`).
- Add :attr:`ApplicationFlags.active`, :attr:`UserFlags.active_developer`, and :attr:`PublicUserFlags.active_developer`.
- Add ``delete_after`` to :meth:`InteractionResponse.send_message` (:issue:`9022`).
- Add support for :attr:`AutoModTrigger.regex_patterns`.
- |commands| Add :attr:`GroupCog.group_extras <discord.ext.commands.GroupCog.group_extras>` to set :attr:`app_commands.Group.extras` (:issue:`8405`).
- |commands| Add support for NumPy style docstrings for regular commands to set parameter descriptions.
- |commands| Allow :class:`~discord.ext.commands.Greedy` to potentially maintain state between calls.
- |commands| Add :meth:`Cog.has_app_command_error_handler <discord.ext.commands.Cog.has_app_command_error_handler>` (:issue:`8991`).
- |commands| Allow ``delete_after`` in :meth:`Context.send <discord.ext.commands.Context.send>` on ephemeral messages (:issue:`9021`).

Bug Fixes
~~~~~~~~~

- Fix an :exc:`KeyError` being raised when constructing :class:`app_commands.Group` with no module (:issue:`8411`).
- Fix unescaped period in webhook URL regex (:issue:`8443`).
- Fix :exc:`app_commands.CommandSyncFailure` raising for other 400 status code errors.
- Fix potential formatting issues showing `_errors` in :exc:`app_commands.CommandSyncFailure`.
- Fix :attr:`Guild.stage_instances` and :attr:`Guild.schedule_events` clearing on ``GUILD_UPDATE``.
- Fix detection of overriden :meth:`app_commands.Group.on_error`
- Fix :meth:`app_commands.CommandTree.on_error` still being called when a bound error handler is set.
- Fix thread permissions being set to ``True`` in :meth:`DMChannel.permissions_for` (:issue:`8965`).
- Fix ``on_scheduled_event_delete`` occasionally dispatching with too many parameters (:issue:`9019`).
- |commands| Fix :meth:`Context.from_interaction <discord.ext.commands.Context.from_interaction>` ignoring :attr:`~discord.ext.commands.Context.command_failed`.
- |commands| Fix :class:`~discord.ext.commands.Range` to allow 3.10 Union syntax (:issue:`8446`).
- |commands| Fix ``before_invoke`` not triggering for fallback commands in a hybrid group command (:issue:`8461`, :issue:`8462`).

Miscellaneous
~~~~~~~~~~~~~

- Change error message for unbound callbacks in :class:`app_commands.ContextMenu` to make it clearer that bound methods are not allowed.
- Normalize type formatting in TypeError exceptions (:issue:`8453`).
- Change :meth:`VoiceProtocol.on_voice_state_update` and :meth:`VoiceProtocol.on_voice_server_update` parameters to be positional only (:issue:`8463`).
- Add support for PyCharm when using the default coloured logger (:issue:`9015`).

.. _vp2p0p1:

v2.0.1
-------

Bug Fixes
~~~~~~~~~~

- Fix ``cchardet`` being installed on Python >=3.10 when using the ``speed`` extras.
- Fix :class:`ui.View` timeout updating when the :meth:`ui.View.interaction_check` failed.
- Fix :meth:`app_commands.CommandTree.on_error` not triggering if :meth:`~app_commands.CommandTree.interaction_check` raises.
- Fix ``__main__`` script to use ``importlib.metadata`` instead of the deprecated ``pkg_resources``.
- Fix library callbacks triggering a type checking error if the parameter names were different.
    - This required a change in the :ref:`version_guarantees`

- |commands| Fix Python 3.10 union types not working with :class:`commands.Greedy <discord.ext.commands.Greedy>`.

.. _vp2p0p0:

v2.0.0
--------

The changeset for this version are too big to be listed here, for more information please
see :ref:`the migrating page <migrating_2_0>`.

.. _vp1p7p3:

v1.7.3
--------

Bug Fixes
~~~~~~~~~~

- Fix a crash involving guild uploaded stickers
- Fix :meth:`DMChannel.permissions_for` not having :attr:`Permissions.read_messages` set.

.. _vp1p7p2:

v1.7.2
-------

Bug Fixes
~~~~~~~~~~~

- Fix ``fail_if_not_exists`` causing certain message references to not be usable within :meth:`abc.Messageable.send` and :meth:`Message.reply` (:issue:`6726`)
- Fix :meth:`Guild.chunk` hanging when the user left the guild. (:issue:`6730`)
- Fix loop sleeping after final iteration rather than before (:issue:`6744`)

.. _vp1p7p1:

v1.7.1
-------

Bug Fixes
~~~~~~~~~~~

- |commands| Fix :meth:`Cog.has_error_handler <ext.commands.Cog.has_error_handler>` not working as intended.

.. _vp1p7p0:

v1.7.0
--------

This version is mainly for improvements and bug fixes. This is more than likely the last major version in the 1.x series.
Work after this will be spent on v2.0. As a result, **this is the last version to support Python 3.5**.
Likewise, **this is the last version to support user bots**.

Development of v2.0 will have breaking changes and support for newer API features.

New Features
~~~~~~~~~~~~~~

- Add support for stage channels via :class:`StageChannel` (:issue:`6602`, :issue:`6608`)
- Add support for :attr:`MessageReference.fail_if_not_exists` (:issue:`6484`)
    - By default, if the message you're replying to doesn't exist then the API errors out.
      This attribute tells the Discord API that it's okay for that message to be missing.

- Add support for Discord's new permission serialisation scheme.
- Add an easier way to move channels using :meth:`abc.GuildChannel.move`
- Add :attr:`Permissions.use_slash_commands`
- Add :attr:`Permissions.request_to_speak`
- Add support for voice regions in voice channels via :attr:`VoiceChannel.rtc_region` (:issue:`6606`)
- Add support for :meth:`PartialEmoji.url_as` (:issue:`6341`)
- Add :attr:`MessageReference.jump_url` (:issue:`6318`)
- Add :attr:`File.spoiler` (:issue:`6317`)
- Add support for passing ``roles`` to :meth:`Guild.estimate_pruned_members` (:issue:`6538`)
- Allow callable class factories to be used in :meth:`abc.Connectable.connect` (:issue:`6478`)
- Add a way to get mutual guilds from the client's cache via :attr:`User.mutual_guilds` (:issue:`2539`, :issue:`6444`)
- :meth:`PartialMessage.edit` now returns a full :class:`Message` upon success (:issue:`6309`)
- Add :attr:`RawMessageUpdateEvent.guild_id` (:issue:`6489`)
- :class:`AuditLogEntry` is now hashable (:issue:`6495`)
- :class:`Attachment` is now hashable
- Add :attr:`Attachment.content_type` attribute (:issue:`6618`)
- Add support for casting :class:`Attachment` to :class:`str` to get the URL.
- Add ``seed`` parameter for :class:`Colour.random` (:issue:`6562`)
    - This only seeds it for one call. If seeding for multiple calls is desirable, use :func:`random.seed`.

- Add a :func:`utils.remove_markdown` helper function (:issue:`6573`)
- Add support for passing scopes to :func:`utils.oauth_url` (:issue:`6568`)
- |commands| Add support for ``rgb`` CSS function as a parameter to :class:`ColourConverter <ext.commands.ColourConverter>` (:issue:`6374`)
- |commands| Add support for converting :class:`StoreChannel` via :class:`StoreChannelConverter <ext.commands.StoreChannelConverter>` (:issue:`6603`)
- |commands| Add support for stripping whitespace after the prefix is encountered using the ``strip_after_prefix`` :class:`~ext.commands.Bot` constructor parameter.
- |commands| Add :attr:`Context.invoked_parents <ext.commands.Context.invoked_parents>` to get the aliases a command's parent was invoked with (:issue:`1874`, :issue:`6462`)
- |commands| Add a converter for :class:`PartialMessage` under :class:`ext.commands.PartialMessageConverter` (:issue:`6308`)
- |commands| Add a converter for :class:`Guild` under :class:`ext.commands.GuildConverter` (:issue:`6016`, :issue:`6365`)
- |commands| Add :meth:`Command.has_error_handler <ext.commands.Command.has_error_handler>`
    - This is also adds :meth:`Cog.has_error_handler <ext.commands.Cog.has_error_handler>`
- |commands| Allow callable types to act as a bucket key for cooldowns (:issue:`6563`)
- |commands| Add ``linesep`` keyword argument to :class:`Paginator <ext.commands.Paginator>` (:issue:`5975`)
- |commands| Allow ``None`` to be passed to :attr:`HelpCommand.verify_checks <ext.commands.HelpCommand.verify_checks>` to only verify in a guild context (:issue:`2008`, :issue:`6446`)
- |commands| Allow relative paths when loading extensions via a ``package`` keyword argument (:issue:`2465`, :issue:`6445`)

Bug Fixes
~~~~~~~~~~

- Fix mentions not working if ``mention_author`` is passed in :meth:`abc.Messageable.send` without :attr:`Client.allowed_mentions` set (:issue:`6192`, :issue:`6458`)
- Fix user created instances of :class:`CustomActivity` triggering an error (:issue:`4049`)
    - Note that currently, bot users still cannot set a custom activity due to a Discord limitation.
- Fix :exc:`ZeroDivisionError` being raised from :attr:`VoiceClient.average_latency` (:issue:`6430`, :issue:`6436`)
- Fix :attr:`User.public_flags` not updating upon edit (:issue:`6315`)
- Fix :attr:`Message.call` sometimes causing attribute errors (:issue:`6390`)
- Fix issue resending a file during request retries on newer versions of ``aiohttp`` (:issue:`6531`)
- Raise an error when ``user_ids`` is empty in :meth:`Guild.query_members`
- Fix ``__str__`` magic method raising when a :class:`Guild` is unavailable.
- Fix potential :exc:`AttributeError` when accessing :attr:`VoiceChannel.members` (:issue:`6602`)
- :class:`Embed` constructor parameters now implicitly convert to :class:`str` (:issue:`6574`)
- Ensure ``discord`` package is only run if executed as a script (:issue:`6483`)
- |commands| Fix irrelevant commands potentially being unloaded during cog unload due to failure.
- |commands| Fix attribute errors when setting a cog to :class:`~.ext.commands.HelpCommand` (:issue:`5154`)
- |commands| Fix :attr:`Context.invoked_with <ext.commands.Context.invoked_with>` being improperly reassigned during a :meth:`~ext.commands.Context.reinvoke` (:issue:`6451`, :issue:`6462`)
- |commands| Remove duplicates from :meth:`HelpCommand.get_bot_mapping <ext.commands.HelpCommand.get_bot_mapping>` (:issue:`6316`)
- |commands| Properly handle positional-only parameters in bot command signatures (:issue:`6431`)
- |commands| Group signatures now properly show up in :attr:`Command.signature <ext.commands.Command.signature>` (:issue:`6529`, :issue:`6530`)

Miscellaneous
~~~~~~~~~~~~~~

- User endpoints and all userbot related functionality has been deprecated and will be removed in the next major version of the library.
- :class:`Permission` class methods were updated to match the UI of the Discord client (:issue:`6476`)
- ``_`` and ``-`` characters are now stripped when making a new cog using the ``discord`` package (:issue:`6313`)

.. _vp1p6p0:

v1.6.0
--------

This version comes with support for replies and stickers.

New Features
~~~~~~~~~~~~~~

- An entirely redesigned documentation. This was the cumulation of multiple months of effort.
    - There's now a dark theme, feel free to navigate to the cog on the screen to change your setting, though this should be automatic.
- Add support for :meth:`AppInfo.icon_url_as` and :meth:`AppInfo.cover_image_url_as` (:issue:`5888`)
- Add :meth:`Colour.random` to get a random colour (:issue:`6067`)
- Add support for stickers via :class:`Sticker` (:issue:`5946`)
- Add support for replying via :meth:`Message.reply` (:issue:`6061`)
    - This also comes with the :attr:`AllowedMentions.replied_user` setting.
    - :meth:`abc.Messageable.send` can now accept a :class:`MessageReference`.
    - :class:`MessageReference` can now be constructed by users.
    - :meth:`Message.to_reference` can now convert a message to a :class:`MessageReference`.
- Add support for getting the replied to resolved message through :attr:`MessageReference.resolved`.
- Add support for role tags.
    - :attr:`Guild.premium_subscriber_role` to get the "Nitro Booster" role (if available).
    - :attr:`Guild.self_role` to get the bot's own role (if available).
    - :attr:`Role.tags` to get the role's tags.
    - :meth:`Role.is_premium_subscriber` to check if a role is the "Nitro Booster" role.
    - :meth:`Role.is_bot_managed` to check if a role is a bot role (i.e. the automatically created role for bots).
    - :meth:`Role.is_integration` to check if a role is role created by an integration.
- Add :meth:`Client.is_ws_ratelimited` to check if the websocket is rate limited.
    - :meth:`ShardInfo.is_ws_ratelimited` is the equivalent for checking a specific shard.
- Add support for chunking an :class:`AsyncIterator` through :meth:`AsyncIterator.chunk` (:issue:`6100`, :issue:`6082`)
- Add :attr:`PartialEmoji.created_at` (:issue:`6128`)
- Add support for editing and deleting webhook sent messages (:issue:`6058`)
    - This adds :class:`WebhookMessage` as well to power this behaviour.
- Add :class:`PartialMessage` to allow working with a message via channel objects and just a message_id (:issue:`5905`)
    - This is useful if you don't want to incur an extra API call to fetch the message.
- Add :meth:`Emoji.url_as` (:issue:`6162`)
- Add support for :attr:`Member.pending` for the membership gating feature.
- Allow ``colour`` parameter to take ``int`` in :meth:`Guild.create_role` (:issue:`6195`)
- Add support for ``presences`` in :meth:`Guild.query_members` (:issue:`2354`)
- |commands| Add support for ``description`` keyword argument in :class:`commands.Cog <ext.commands.Cog>` (:issue:`6028`)
- |tasks| Add support for calling the wrapped coroutine as a function via ``__call__``.


Bug Fixes
~~~~~~~~~~~

- Raise :exc:`DiscordServerError` when reaching 503s repeatedly (:issue:`6044`)
- Fix :exc:`AttributeError` when :meth:`Client.fetch_template` is called (:issue:`5986`)
- Fix errors when playing audio and moving to another channel (:issue:`5953`)
- Fix :exc:`AttributeError` when voice channels disconnect too fast (:issue:`6039`)
- Fix stale :class:`User` references when the members intent is off.
- Fix :func:`on_user_update` not dispatching in certain cases when a member is not cached but the user somehow is.
- Fix :attr:`Message.author` being overwritten in certain cases during message update.
    - This would previously make it so :attr:`Message.author` is a :class:`User`.
- Fix :exc:`UnboundLocalError` for editing ``public_updates_channel`` in :meth:`Guild.edit` (:issue:`6093`)
- Fix uninitialised :attr:`CustomActivity.created_at` (:issue:`6095`)
- |commands| Errors during cog unload no longer stops module cleanup (:issue:`6113`)
- |commands| Properly cleanup lingering commands when a conflicting alias is found when adding commands (:issue:`6217`)

Miscellaneous
~~~~~~~~~~~~~~~

- ``ffmpeg`` spawned processes no longer open a window in Windows (:issue:`6038`)
- Update dependencies to allow the library to work on Python 3.9+ without requiring build tools. (:issue:`5984`, :issue:`5970`)
- Fix docstring issue leading to a SyntaxError in 3.9 (:issue:`6153`)
- Update Windows opus binaries from 1.2.1 to 1.3.1 (:issue:`6161`)
- Allow :meth:`Guild.create_role` to accept :class:`int` as the ``colour`` parameter (:issue:`6195`)
- |commands| :class:`MessageConverter <ext.commands.MessageConverter>` regex got updated to support ``www.`` prefixes (:issue:`6002`)
- |commands| :class:`UserConverter <ext.commands.UserConverter>` now fetches the API if an ID is passed and the user is not cached.
- |commands| :func:`max_concurrency <ext.commands.max_concurrency>` is now called before cooldowns (:issue:`6172`)

.. _vp1p5p1:

v1.5.1
-------

Bug Fixes
~~~~~~~~~~~

- Fix :func:`utils.escape_markdown` not escaping quotes properly (:issue:`5897`)
- Fix :class:`Message` not being hashable (:issue:`5901`, :issue:`5866`)
- Fix moving channels to the end of the channel list (:issue:`5923`)
- Fix seemingly strange behaviour in ``__eq__`` for :class:`PermissionOverwrite` (:issue:`5929`)
- Fix aliases showing up in ``__iter__`` for :class:`Intents` (:issue:`5945`)
- Fix the bot disconnecting from voice when moving them to another channel (:issue:`5904`)
- Fix attribute errors when chunking times out sometimes during delayed on_ready dispatching.
- Ensure that the bot's own member is not evicted from the cache (:issue:`5949`)

Miscellaneous
~~~~~~~~~~~~~~

- Members are now loaded during ``GUILD_MEMBER_UPDATE`` events if :attr:`MemberCacheFlags.joined` is set. (:issue:`5930`)
- |commands| :class:`MemberConverter <ext.commands.MemberConverter>` now properly lazily fetches members if not available from cache.
    - This is the same as having ``discord.Member`` as the type-hint.
- :meth:`Guild.chunk` now allows concurrent calls without spamming the gateway with requests.

.. _vp1p5p0:

v1.5.0
--------

This version came with forced breaking changes that Discord is requiring all bots to go through on October 7th. It is highly recommended to read the documentation on intents, :ref:`intents_primer`.

API Changes
~~~~~~~~~~~~~

- Members and presences will no longer be retrieved due to an API change. See :ref:`privileged_intents` for more info.
- As a consequence, fetching offline members is disabled if the members intent is not enabled.

New Features
~~~~~~~~~~~~~~

- Support for gateway intents, passed via ``intents`` in :class:`Client` using :class:`Intents`.
- Add :attr:`VoiceRegion.south_korea` (:issue:`5233`)
- Add support for ``__eq__`` for :class:`Message` (:issue:`5789`)
- Add :meth:`Colour.dark_theme` factory method (:issue:`1584`)
- Add :meth:`AllowedMentions.none` and :meth:`AllowedMentions.all` (:issue:`5785`)
- Add more concrete exceptions for 500 class errors under :class:`DiscordServerError` (:issue:`5797`)
- Implement :class:`VoiceProtocol` to better intersect the voice flow.
- Add :meth:`Guild.chunk` to fully chunk a guild.
- Add :class:`MemberCacheFlags` to better control member cache. See :ref:`intents_member_cache` for more info.
- Add support for :attr:`ActivityType.competing` (:issue:`5823`)
    - This seems currently unused API wise.

- Add support for message references, :attr:`Message.reference` (:issue:`5754`, :issue:`5832`)
- Add alias for :class:`ColourConverter` under ``ColorConverter`` (:issue:`5773`)
- Add alias for :attr:`PublicUserFlags.verified_bot_developer` under :attr:`PublicUserFlags.early_verified_bot_developer` (:issue:`5849`)
- |commands| Add support for ``require_var_positional`` for :class:`Command` (:issue:`5793`)

Bug Fixes
~~~~~~~~~~

- Fix issue with :meth:`Guild.by_category` not showing certain channels.
- Fix :attr:`abc.GuildChannel.permissions_synced` always being ``False`` (:issue:`5772`)
- Fix handling of cloudflare bans on webhook related requests (:issue:`5221`)
- Fix cases where a keep-alive thread would ack despite already dying (:issue:`5800`)
- Fix cases where a :class:`Member` reference would be stale when cache is disabled in message events (:issue:`5819`)
- Fix ``allowed_mentions`` not being sent when sending a single file (:issue:`5835`)
- Fix ``overwrites`` being ignored in :meth:`abc.GuildChannel.edit` if ``{}`` is passed (:issue:`5756`, :issue:`5757`)
- |commands| Fix exceptions being raised improperly in command invoke hooks (:issue:`5799`)
- |commands| Fix commands not being properly ejected during errors in a cog injection (:issue:`5804`)
- |commands| Fix cooldown timing ignoring edited timestamps.
- |tasks| Fix tasks extending the next iteration on handled exceptions (:issue:`5762`, :issue:`5763`)

Miscellaneous
~~~~~~~~~~~~~~~

- Webhook requests are now logged (:issue:`5798`)
- Remove caching layer from :attr:`AutoShardedClient.shards`. This was causing issues if queried before launching shards.
- Gateway rate limits are now handled.
- Warnings logged due to missed caches are now changed to DEBUG log level.
- Some strings are now explicitly interned to reduce memory usage.
- Usage of namedtuples has been reduced to avoid potential breaking changes in the future (:issue:`5834`)
- |commands| All :class:`BadArgument` exceptions from the built-in converters now raise concrete exceptions to better tell them apart (:issue:`5748`)
- |tasks| Lazily fetch the event loop to prevent surprises when changing event loop policy (:issue:`5808`)

.. _vp1p4p2:

v1.4.2
--------

This is a maintenance release with backports from :ref:`vp1p5p0`.

Bug Fixes
~~~~~~~~~~~

- Fix issue with :meth:`Guild.by_category` not showing certain channels.
- Fix :attr:`abc.GuildChannel.permissions_synced` always being ``False`` (:issue:`5772`)
- Fix handling of cloudflare bans on webhook related requests (:issue:`5221`)
- Fix cases where a keep-alive thread would ack despite already dying (:issue:`5800`)
- Fix cases where a :class:`Member` reference would be stale when cache is disabled in message events (:issue:`5819`)
- Fix ``allowed_mentions`` not being sent when sending a single file (:issue:`5835`)
- Fix ``overwrites`` being ignored in :meth:`abc.GuildChannel.edit` if ``{}`` is passed (:issue:`5756`, :issue:`5757`)
- |commands| Fix exceptions being raised improperly in command invoke hooks (:issue:`5799`)
- |commands| Fix commands not being properly ejected during errors in a cog injection (:issue:`5804`)
- |commands| Fix cooldown timing ignoring edited timestamps.
- |tasks| Fix tasks extending the next iteration on handled exceptions (:issue:`5762`, :issue:`5763`)

Miscellaneous
~~~~~~~~~~~~~~~

- Remove caching layer from :attr:`AutoShardedClient.shards`. This was causing issues if queried before launching shards.
- |tasks| Lazily fetch the event loop to prevent surprises when changing event loop policy (:issue:`5808`)

.. _vp1p4p1:

v1.4.1
--------

Bug Fixes
~~~~~~~~~~~

- Properly terminate the connection when :meth:`Client.close` is called (:issue:`5207`)
- Fix error being raised when clearing embed author or image when it was already cleared (:issue:`5210`, :issue:`5212`)
- Fix ``__path__`` to allow editable extensions (:issue:`5213`)

.. _vp1p4p0:

v1.4.0
--------

Another version with a long development time. Features like Intents are slated to be released in a v1.5 release. Thank you for your patience!

New Features
~~~~~~~~~~~~~~

- Add support for :class:`AllowedMentions` to have more control over what gets mentioned.
    - This can be set globally through :attr:`Client.allowed_mentions`
    - This can also be set on a per message basis via :meth:`abc.Messageable.send`

- :class:`AutoShardedClient` has been completely redesigned from the ground up to better suit multi-process clusters (:issue:`2654`)
    - Add :class:`ShardInfo` which allows fetching specific information about a shard.
    - The :class:`ShardInfo` allows for reconnecting and disconnecting of a specific shard as well.
    - Add :meth:`AutoShardedClient.get_shard` and :attr:`AutoShardedClient.shards` to get information about shards.
    - Rework the entire connection flow to better facilitate the ``IDENTIFY`` rate limits.
    - Add a hook :meth:`Client.before_identify_hook` to have better control over what happens before an ``IDENTIFY`` is done.
    - Add more shard related events such as :func:`on_shard_connect`, :func:`on_shard_disconnect` and :func:`on_shard_resumed`.

- Add support for guild templates (:issue:`2652`)
    - This adds :class:`Template` to read a template's information.
    - :meth:`Client.fetch_template` can be used to fetch a template's information from the API.
    - ``Client.create_guild`` can now take an optional template to base the creation from.
    - Note that fetching a guild's template is currently restricted for bot accounts.

- Add support for guild integrations (:issue:`2051`, :issue:`1083`)
    - :class:`Integration` is used to read integration information.
    - :class:`IntegrationAccount` is used to read integration account information.
    - :meth:`Guild.integrations` will fetch all integrations in a guild.
    - :meth:`Guild.create_integration` will create an integration.
    - :meth:`Integration.edit` will edit an existing integration.
    - :meth:`Integration.delete` will delete an integration.
    - :meth:`Integration.sync` will sync an integration.
    - There is currently no support in the audit log for this.

- Add an alias for :attr:`VerificationLevel.extreme` under :attr:`VerificationLevel.very_high` (:issue:`2650`)
- Add various grey to gray aliases for :class:`Colour` (:issue:`5130`)
- Added :attr:`VoiceClient.latency` and :attr:`VoiceClient.average_latency` (:issue:`2535`)
- Add ``use_cached`` and ``spoiler`` parameters to :meth:`Attachment.to_file` (:issue:`2577`, :issue:`4095`)
- Add ``position`` parameter support to :meth:`Guild.create_category` (:issue:`2623`)
- Allow passing ``int`` for the colour in :meth:`Role.edit` (:issue:`4057`)
- Add :meth:`Embed.remove_author` to clear author information from an embed (:issue:`4068`)
- Add the ability to clear images and thumbnails in embeds using :attr:`Embed.Empty` (:issue:`4053`)
- Add :attr:`Guild.max_video_channel_users` (:issue:`4120`)
- Add :attr:`Guild.public_updates_channel` (:issue:`4120`)
- Add ``guild_ready_timeout`` parameter to :class:`Client` and subclasses to control timeouts when the ``GUILD_CREATE`` stream takes too long (:issue:`4112`)
- Add support for public user flags via :attr:`User.public_flags` and :class:`PublicUserFlags` (:issue:`3999`)
- Allow changing of channel types via :meth:`TextChannel.edit` to and from a news channel (:issue:`4121`)
- Add :meth:`Guild.edit_role_positions` to bulk edit role positions in a single API call (:issue:`2501`, :issue:`2143`)
- Add :meth:`Guild.change_voice_state` to change your voice state in a guild (:issue:`5088`)
- Add :meth:`PartialInviteGuild.is_icon_animated` for checking if the invite guild has animated icon (:issue:`4180`, :issue:`4181`)
- Add :meth:`PartialInviteGuild.icon_url_as` now supports ``static_format`` for consistency (:issue:`4180`, :issue:`4181`)
- Add support for ``user_ids`` in :meth:`Guild.query_members`
- Add support for pruning members by roles in :meth:`Guild.prune_members` (:issue:`4043`)
- |commands| Implement :func:`~ext.commands.before_invoke` and :func:`~ext.commands.after_invoke` decorators (:issue:`1986`, :issue:`2502`)
- |commands| Add a way to retrieve ``retry_after`` from a cooldown in a command via :meth:`Command.get_cooldown_retry_after <.ext.commands.Command.get_cooldown_retry_after>` (:issue:`5195`)
- |commands| Add a way to dynamically add and remove checks from a :class:`HelpCommand <.ext.commands.HelpCommand>` (:issue:`5197`)
- |tasks| Add :meth:`Loop.is_running <.ext.tasks.Loop.is_running>` method to the task objects (:issue:`2540`)
- |tasks| Allow usage of custom error handlers similar to the command extensions to tasks using :meth:`Loop.error <.ext.tasks.Loop.error>` decorator (:issue:`2621`)


Bug Fixes
~~~~~~~~~~~~

- Fix issue with :attr:`PartialEmoji.url` reads leading to a failure (:issue:`4015`, :issue:`4016`)
- Allow :meth:`abc.Messageable.history` to take a limit of ``1`` even if ``around`` is passed (:issue:`4019`)
- Fix :attr:`Guild.member_count` not updating in certain cases when a member has left the guild (:issue:`4021`)
- Fix the type of :attr:`Object.id` not being validated. For backwards compatibility ``str`` is still allowed but is converted to ``int`` (:issue:`4002`)
- Fix :meth:`Guild.edit` not allowing editing of notification settings (:issue:`4074`, :issue:`4047`)
- Fix crash when the guild widget contains channels that aren't in the payload (:issue:`4114`, :issue:`4115`)
- Close ffmpeg stdin handling from spawned processes with :class:`FFmpegOpusAudio` and :class:`FFmpegPCMAudio` (:issue:`4036`)
- Fix :func:`utils.escape_markdown` not escaping masked links (:issue:`4206`, :issue:`4207`)
- Fix reconnect loop due to failed handshake on region change (:issue:`4210`, :issue:`3996`)
- Fix :meth:`Guild.by_category` not returning empty categories (:issue:`4186`)
- Fix certain JPEG images not being identified as JPEG (:issue:`5143`)
- Fix a crash when an incomplete guild object is used when fetching reaction information (:issue:`5181`)
- Fix a timeout issue when fetching members using :meth:`Guild.query_members`
- Fix an issue with domain resolution in voice (:issue:`5188`, :issue:`5191`)
- Fix an issue where :attr:`PartialEmoji.id` could be a string (:issue:`4153`, :issue:`4152`)
- Fix regression where :attr:`Member.activities` would not clear.
- |commands| A :exc:`TypeError` is now raised when :obj:`typing.Optional` is used within :data:`commands.Greedy <.ext.commands.Greedy>` (:issue:`2253`, :issue:`5068`)
- |commands| :meth:`Bot.walk_commands <.ext.commands.Bot.walk_commands>` no longer yields duplicate commands due to aliases (:issue:`2591`)
- |commands| Fix regex characters not being escaped in :attr:`HelpCommand.clean_prefix <.ext.commands.HelpCommand.clean_prefix>` (:issue:`4058`, :issue:`4071`)
- |commands| Fix :meth:`Bot.get_command <.ext.commands.Bot.get_command>` from raising errors when a name only has whitespace (:issue:`5124`)
- |commands| Fix issue with :attr:`Context.subcommand_passed <.ext.commands.Context.subcommand_passed>` not functioning as expected (:issue:`5198`)
- |tasks| Task objects are no longer stored globally so two class instances can now start two separate tasks (:issue:`2294`)
- |tasks| Allow cancelling the loop within :meth:`before_loop <.ext.tasks.Loop.before_loop>` (:issue:`4082`)


Miscellaneous
~~~~~~~~~~~~~~~

- The :attr:`Member.roles` cache introduced in v1.3 was reverted due to issues caused (:issue:`4087`, :issue:`4157`)
- :class:`Webhook` objects are now comparable and hashable (:issue:`4182`)
- Some more API requests got a ``reason`` parameter for audit logs (:issue:`5086`)
    - :meth:`TextChannel.follow`
    - :meth:`Message.pin` and :meth:`Message.unpin`
    - :meth:`Webhook.delete` and :meth:`Webhook.edit`

- For performance reasons ``websockets`` has been dropped in favour of ``aiohttp.ws``.
- The blocking logging message now shows the stack trace of where the main thread was blocking
- The domain name was changed from ``discordapp.com`` to ``discord.com`` to prepare for the required domain migration
- Reduce memory usage when reconnecting due to stale references being held by the message cache (:issue:`5133`)
- Optimize :meth:`abc.GuildChannel.permissions_for` by not creating as many temporary objects (20-32% savings).
- |commands| Raise :exc:`~ext.commands.CommandRegistrationError` instead of :exc:`ClientException` when a duplicate error is registered (:issue:`4217`)
- |tasks| No longer handle :exc:`HTTPException` by default in the task reconnect loop (:issue:`5193`)

.. _vp1p3p4:

v1.3.4
--------

Bug Fixes
~~~~~~~~~~~

- Fix an issue with channel overwrites causing multiple issues including crashes (:issue:`5109`)

.. _vp1p3p3:

v1.3.3
--------

Bug Fixes
~~~~~~~~~~~~

- Change default WS close to 4000 instead of 1000.
    - The previous close code caused sessions to be invalidated at a higher frequency than desired.

- Fix ``None`` appearing in ``Member.activities``. (:issue:`2619`)

.. _vp1p3p2:

v1.3.2
---------

Another minor bug fix release.

Bug Fixes
~~~~~~~~~~~

- Higher the wait time during the ``GUILD_CREATE`` stream before ``on_ready`` is fired for :class:`AutoShardedClient`.
- :func:`on_voice_state_update` now uses the inner ``member`` payload which should make it more reliable.
- Fix various Cloudflare handling errors (:issue:`2572`, :issue:`2544`)
- Fix crashes if :attr:`Message.guild` is :class:`Object` instead of :class:`Guild`.
- Fix :meth:`Webhook.send` returning an empty string instead of ``None`` when ``wait=False``.
- Fix invalid format specifier in webhook state (:issue:`2570`)
- |commands| Passing invalid permissions to permission related checks now raises ``TypeError``.

.. _vp1p3p1:

v1.3.1
--------

Minor bug fix release.

Bug Fixes
~~~~~~~~~~~

- Fix fetching invites in guilds that the user is not in.
- Fix the channel returned from :meth:`Client.fetch_channel` raising when sending messages. (:issue:`2531`)

Miscellaneous
~~~~~~~~~~~~~~

- Fix compatibility warnings when using the Python 3.9 alpha.
- Change the unknown event logging from WARNING to DEBUG to reduce noise.

.. _vp1p3p0:

v1.3.0
--------

This version comes with a lot of bug fixes and new features. It's been in development for a lot longer than was anticipated!

New Features
~~~~~~~~~~~~~~

- Add :meth:`Guild.fetch_members` to fetch members from the HTTP API. (:issue:`2204`)
- Add :meth:`Guild.fetch_roles` to fetch roles from the HTTP API. (:issue:`2208`)
- Add support for teams via :class:`Team` when fetching with :meth:`Client.application_info`. (:issue:`2239`)
- Add support for suppressing embeds via :meth:`Message.edit`
- Add support for guild subscriptions. See the :class:`Client` documentation for more details.
- Add :attr:`VoiceChannel.voice_states` to get voice states without relying on member cache.
- Add :meth:`Guild.query_members` to request members from the gateway.
- Add :class:`FFmpegOpusAudio` and other voice improvements. (:issue:`2258`)
- Add :attr:`RawMessageUpdateEvent.channel_id` for retrieving channel IDs during raw message updates. (:issue:`2301`)
- Add :attr:`RawReactionActionEvent.event_type` to disambiguate between reaction addition and removal in reaction events.
- Add :attr:`abc.GuildChannel.permissions_synced` to query whether permissions are synced with the category. (:issue:`2300`, :issue:`2324`)
- Add :attr:`MessageType.channel_follow_add` message type for announcement channels being followed. (:issue:`2314`)
- Add :meth:`Message.is_system` to allow for quickly filtering through system messages.
- Add :attr:`VoiceState.self_stream` to indicate whether someone is streaming via Go Live. (:issue:`2343`)
- Add :meth:`Emoji.is_usable` to check if the client user can use an emoji. (:issue:`2349`)
- Add :attr:`VoiceRegion.europe` and :attr:`VoiceRegion.dubai`. (:issue:`2358`, :issue:`2490`)
- Add :meth:`TextChannel.follow` to follow a news channel. (:issue:`2367`)
- Add :attr:`Permissions.view_guild_insights` permission. (:issue:`2415`)
- Add support for new audit log types. See :ref:`discord-api-audit-logs` for more information. (:issue:`2427`)
    - Note that integration support is not finalized.

- Add :attr:`Webhook.type` to query the type of webhook (:class:`WebhookType`). (:issue:`2441`)
- Allow bulk editing of channel overwrites through :meth:`abc.GuildChannel.edit`. (:issue:`2198`)
- Add :class:`Activity.created_at` to see when an activity was started. (:issue:`2446`)
- Add support for ``xsalsa20_poly1305_lite`` encryption mode for voice. (:issue:`2463`)
- Add :attr:`RawReactionActionEvent.member` to get the member who did the reaction. (:issue:`2443`)
- Add support for new YouTube streaming via :attr:`Streaming.platform` and :attr:`Streaming.game`. (:issue:`2445`)
- Add :attr:`Guild.discovery_splash_url` to get the discovery splash image asset. (:issue:`2482`)
- Add :attr:`Guild.rules_channel` to get the rules channel of public guilds. (:issue:`2482`)
    - It should be noted that this feature is restricted to those who are either in Server Discovery or planning to be there.

- Add support for message flags via :attr:`Message.flags` and :class:`MessageFlags`. (:issue:`2433`)
- Add :attr:`User.system` and :attr:`Profile.system` to know whether a user is an official Discord Trust and Safety account.
- Add :attr:`Profile.team_user` to check whether a user is a member of a team.
- Add :meth:`Attachment.to_file` to easily convert attachments to :class:`File` for sending.
- Add certain aliases to :class:`Permissions` to match the UI better. (:issue:`2496`)
    - :attr:`Permissions.manage_permissions`
    - :attr:`Permissions.view_channel`
    - :attr:`Permissions.use_external_emojis`

- Add support for passing keyword arguments when creating :class:`Permissions`.
- Add support for custom activities via :class:`CustomActivity`. (:issue:`2400`)
    - Note that as of now, bots cannot send custom activities yet.

- Add support for :func:`on_invite_create` and :func:`on_invite_delete` events.
- Add support for clearing a specific reaction emoji from a message.
    - :meth:`Message.clear_reaction` and :meth:`Reaction.clear` methods.
    - :func:`on_raw_reaction_clear_emoji` and :func:`on_reaction_clear_emoji` events.

- Add :func:`utils.sleep_until` helper to sleep until a specific datetime. (:issue:`2517`, :issue:`2519`)
- |commands| Add support for teams and :attr:`Bot.owner_ids <.ext.commands.Bot.owner_ids>` to have multiple bot owners. (:issue:`2239`)
- |commands| Add new :attr:`BucketType.role <.ext.commands.BucketType.role>` bucket type. (:issue:`2201`)
- |commands| Expose :attr:`Command.cog <.ext.commands.Command.cog>` property publicly. (:issue:`2360`)
- |commands| Add non-decorator interface for adding checks to commands via :meth:`Command.add_check <.ext.commands.Command.add_check>` and :meth:`Command.remove_check <.ext.commands.Command.remove_check>`. (:issue:`2411`)
- |commands| Add :func:`has_guild_permissions <.ext.commands.has_guild_permissions>` check. (:issue:`2460`)
- |commands| Add :func:`bot_has_guild_permissions <.ext.commands.bot_has_guild_permissions>` check. (:issue:`2460`)
- |commands| Add ``predicate`` attribute to checks decorated with :func:`~.ext.commands.check`.
- |commands| Add :func:`~.ext.commands.check_any` check to logical OR multiple checks.
- |commands| Add :func:`~.ext.commands.max_concurrency` to allow only a certain amount of users to use a command concurrently before waiting or erroring.
- |commands| Add support for calling a :class:`~.ext.commands.Command` as a regular function.
- |tasks| :meth:`Loop.add_exception_type <.ext.tasks.Loop.add_exception_type>` now allows multiple exceptions to be set. (:issue:`2333`)
- |tasks| Add :attr:`Loop.next_iteration <.ext.tasks.Loop.next_iteration>` property. (:issue:`2305`)

Bug Fixes
~~~~~~~~~~

- Fix issue with permission resolution sometimes failing for guilds with no owner.
- Tokens are now stripped upon use. (:issue:`2135`)
- Passing in a ``name`` is no longer required for :meth:`Emoji.edit`. (:issue:`2368`)
- Fix issue with webhooks not re-raising after retries have run out. (:issue:`2272`, :issue:`2380`)
- Fix mismatch in URL handling in :func:`utils.escape_markdown`. (:issue:`2420`)
- Fix issue with ports being read in little endian when they should be big endian in voice connections. (:issue:`2470`)
- Fix :meth:`Member.mentioned_in` not taking into consideration the message's guild.
- Fix bug with moving channels when there are gaps in positions due to channel deletion and creation.
- Fix :func:`on_shard_ready` not triggering when ``fetch_offline_members`` is disabled. (:issue:`2504`)
- Fix issue with large sharded bots taking too long to actually dispatch :func:`on_ready`.
- Fix issue with fetching group DM based invites in :meth:`Client.fetch_invite`.
- Fix out of order files being sent in webhooks when there are 10 files.
- |commands| Extensions that fail internally due to ImportError will no longer raise :exc:`~.ext.commands.ExtensionNotFound`. (:issue:`2244`, :issue:`2275`, :issue:`2291`)
- |commands| Updating the :attr:`Paginator.suffix <.ext.commands.Paginator.suffix>` will not cause out of date calculations. (:issue:`2251`)
- |commands| Allow converters from custom extension packages. (:issue:`2369`, :issue:`2374`)
- |commands| Fix issue with paginator prefix being ``None`` causing empty pages. (:issue:`2471`)
- |commands| :class:`~.commands.Greedy` now ignores parsing errors rather than propagating them.
- |commands| :meth:`Command.can_run <.ext.commands.Command.can_run>` now checks whether a command is disabled.
- |commands| :attr:`HelpCommand.clean_prefix <.ext.commands.HelpCommand.clean_prefix>` now takes into consideration nickname mentions. (:issue:`2489`)
- |commands| :meth:`Context.send_help <.ext.commands.Context.send_help>` now properly propagates to the :meth:`HelpCommand.on_help_command_error <.ext.commands.HelpCommand.on_help_command_error>` handler.

Miscellaneous
~~~~~~~~~~~~~~~

- The library now fully supports Python 3.8 without warnings.
- Bump the dependency of ``websockets`` to 8.0 for those who can use it. (:issue:`2453`)
- Due to Discord providing :class:`Member` data in mentions, users will now be upgraded to :class:`Member` more often if mentioned.
- :func:`utils.escape_markdown` now properly escapes new quote markdown.
- The message cache can now be disabled by passing ``None`` to ``max_messages`` in :class:`Client`.
- The default message cache size has changed from 5000 to 1000 to accommodate small bots.
- Lower memory usage by only creating certain objects as needed in :class:`Role`.
- There is now a sleep of 5 seconds before re-IDENTIFYing during a reconnect to prevent long loops of session invalidation.
- The rate limiting code now uses millisecond precision to have more granular rate limit handling.
    - Along with that, the rate limiting code now uses Discord's response to wait. If you need to use the system clock again for whatever reason, consider passing ``assume_synced_clock`` in :class:`Client`.

- The performance of :attr:`Guild.default_role` has been improved from O(N) to O(1). (:issue:`2375`)
- The performance of :attr:`Member.roles` has improved due to usage of caching to avoid surprising performance traps.
- The GC is manually triggered during things that cause large deallocations (such as guild removal) to prevent memory fragmentation.
- There have been many changes to the documentation for fixes both for usability, correctness, and to fix some linter errors. Thanks to everyone who contributed to those.
- The loading of the opus module has been delayed which would make the result of :func:`opus.is_loaded` somewhat surprising.
- |commands| Usernames prefixed with @ inside DMs will properly convert using the :class:`User` converter. (:issue:`2498`)
- |tasks| The task sleeping time will now take into consideration the amount of time the task body has taken before sleeping. (:issue:`2516`)

.. _vp1p2p5:

v1.2.5
--------

Bug Fixes
~~~~~~~~~~~

- Fix a bug that caused crashes due to missing ``animated`` field in Emoji structures in reactions.

.. _vp1p2p4:

v1.2.4
--------

Bug Fixes
~~~~~~~~~~~

- Fix a regression when :attr:`Message.channel` would be ``None``.
- Fix a regression where :attr:`Message.edited_at` would not update during edits.
- Fix a crash that would trigger during message updates (:issue:`2265`, :issue:`2287`).
- Fix a bug when :meth:`VoiceChannel.connect` would not return (:issue:`2274`, :issue:`2372`, :issue:`2373`, :issue:`2377`).
- Fix a crash relating to token-less webhooks (:issue:`2364`).
- Fix issue where :attr:`Guild.premium_subscription_count` would be ``None`` due to a Discord bug. (:issue:`2331`, :issue:`2376`).

.. _vp1p2p3:

v1.2.3
--------

Bug Fixes
~~~~~~~~~~~

- Fix an AttributeError when accessing :attr:`Member.premium_since` in :func:`on_member_update`. (:issue:`2213`)
- Handle :exc:`asyncio.CancelledError` in :meth:`abc.Messageable.typing` context manager. (:issue:`2218`)
- Raise the max encoder bitrate to 512kbps to account for nitro boosting. (:issue:`2232`)
- Properly propagate exceptions in :meth:`Client.run`. (:issue:`2237`)
- |commands| Ensure cooldowns are properly copied when used in cog level ``command_attrs``.

.. _vp1p2p2:

v1.2.2
--------

Bug Fixes
~~~~~~~~~~~

- Audit log related attribute access have been fixed to not error out when they shouldn't have.

.. _vp1p2p1:

v1.2.1
--------

Bug Fixes
~~~~~~~~~~~

- :attr:`User.avatar_url` and related attributes no longer raise an error.
- More compatibility shims with the ``enum.Enum`` code.

.. _vp1p2p0:

v1.2.0
--------

This update mainly brings performance improvements and various nitro boosting attributes (referred to in the API as "premium guilds").

New Features
~~~~~~~~~~~~~~

- Add :attr:`Guild.premium_tier` to query the guild's current nitro boost level.
- Add :attr:`Guild.emoji_limit`, :attr:`Guild.bitrate_limit`, :attr:`Guild.filesize_limit` to query the new limits of a guild when taking into consideration boosting.
- Add :attr:`Guild.premium_subscription_count` to query how many members are boosting a guild.
- Add :attr:`Member.premium_since` to query since when a member has boosted a guild.
- Add :attr:`Guild.premium_subscribers` to query all the members currently boosting the guild.
- Add :attr:`Guild.system_channel_flags` to query the settings for a guild's :attr:`Guild.system_channel`.
    - This includes a new type named :class:`SystemChannelFlags`
- Add :attr:`Emoji.available` to query if an emoji can be used (within the guild or otherwise).
- Add support for animated icons in :meth:`Guild.icon_url_as` and :attr:`Guild.icon_url`.
- Add :meth:`Guild.is_icon_animated`.
- Add support for the various new :class:`MessageType` involving nitro boosting.
- Add :attr:`VoiceRegion.india`. (:issue:`2145`)
- Add :meth:`Embed.insert_field_at`. (:issue:`2178`)
- Add a ``type`` attribute for all channels to their appropriate :class:`ChannelType`. (:issue:`2185`)
- Add :meth:`Client.fetch_channel` to fetch a channel by ID via HTTP. (:issue:`2169`)
- Add :meth:`Guild.fetch_channels` to fetch all channels via HTTP. (:issue:`2169`)
- |tasks| Add :meth:`Loop.stop <.ext.tasks.Loop.stop>` to gracefully stop a task rather than cancelling.
- |tasks| Add :meth:`Loop.failed <.ext.tasks.Loop.failed>` to query if a task had failed somehow.
- |tasks| Add :meth:`Loop.change_interval <.ext.tasks.Loop.change_interval>` to change the sleep interval at runtime (:issue:`2158`, :issue:`2162`)

Bug Fixes
~~~~~~~~~~~

- Fix internal error when using :meth:`Guild.prune_members`.
- |commands| Fix :attr:`.Command.invoked_subcommand` being invalid in many cases.
- |tasks| Reset iteration count when the loop terminates and is restarted.
- |tasks| The decorator interface now works as expected when stacking (:issue:`2154`)

Miscellaneous
~~~~~~~~~~~~~~~

- Improve performance of all Enum related code significantly.
    - This was done by replacing the ``enum.Enum`` code with an API compatible one.
    - This should not be a breaking change for most users due to duck-typing.
- Improve performance of message creation by about 1.5x.
- Improve performance of message editing by about 1.5-4x depending on payload size.
- Improve performance of attribute access on :class:`Member` about by 2x.
- Improve performance of :func:`utils.get` by around 4-6x depending on usage.
- Improve performance of event parsing lookup by around 2.5x.
- Keyword arguments in :meth:`Client.start` and :meth:`Client.run` are now validated (:issue:`953`, :issue:`2170`)
- The Discord error code is now shown in the exception message for :exc:`HTTPException`.
- Internal tasks launched by the library will now have their own custom ``__repr__``.
- All public facing types should now have a proper and more detailed ``__repr__``.
- |tasks| Errors are now logged via the standard :mod:`py:logging` module.

.. _vp1p1p1:

v1.1.1
--------

Bug Fixes
~~~~~~~~~~~~

- Webhooks do not overwrite data on retrying their HTTP requests (:issue:`2140`)

Miscellaneous
~~~~~~~~~~~~~~

- Add back signal handling to :meth:`Client.run` due to issues some users had with proper cleanup.

.. _vp1p1p0:

v1.1.0
---------

New Features
~~~~~~~~~~~~~~

- **There is a new extension dedicated to making background tasks easier.**
    - You can check the documentation here: :ref:`ext_tasks_api`.
- Add :attr:`Permissions.stream` permission. (:issue:`2077`)
- Add equality comparison and hash support to :class:`Asset`
- Add ``compute_prune_members`` parameter to :meth:`Guild.prune_members` (:issue:`2085`)
- Add :attr:`Client.cached_messages` attribute to fetch the message cache (:issue:`2086`)
- Add :meth:`abc.GuildChannel.clone` to clone a guild channel. (:issue:`2093`)
- Add ``delay`` keyword-only argument to :meth:`Message.delete` (:issue:`2094`)
- Add support for ``<:name:id>`` when adding reactions (:issue:`2095`)
- Add :meth:`Asset.read` to fetch the bytes content of an asset (:issue:`2107`)
- Add :meth:`Attachment.read` to fetch the bytes content of an attachment (:issue:`2118`)
- Add support for voice kicking by passing ``None`` to :meth:`Member.move_to`.

``discord.ext.commands``
++++++++++++++++++++++++++

- Add new :func:`~.commands.dm_only` check.
- Support callable converters in :data:`~.commands.Greedy`
- Add new :class:`~.commands.MessageConverter`.
    - This allows you to use :class:`Message` as a type hint in functions.
- Allow passing ``cls`` in the :func:`~.commands.group` decorator (:issue:`2061`)
- Add :attr:`.Command.parents` to fetch the parents of a command (:issue:`2104`)


Bug Fixes
~~~~~~~~~~~~

- Fix :exc:`AttributeError` when using ``__repr__`` on :class:`Widget`.
- Fix issue with :attr:`abc.GuildChannel.overwrites` returning ``None`` for keys.
- Remove incorrect legacy NSFW checks in e.g. :meth:`TextChannel.is_nsfw`.
- Fix :exc:`UnboundLocalError` when :class:`RequestsWebhookAdapter` raises an error.
- Fix bug where updating your own user did not update your member instances.
- Tighten constraints of ``__eq__`` in :class:`Spotify` objects (:issue:`2113`, :issue:`2117`)

``discord.ext.commands``
++++++++++++++++++++++++++

- Fix lambda converters in a non-module context (e.g. ``eval``).
- Use message creation time for reference time when computing cooldowns.
    - This prevents cooldowns from triggering during e.g. a RESUME session.
- Fix the default :func:`on_command_error` to work with new-style cogs (:issue:`2094`)
- DM channels are now recognised as NSFW in :func:`~.commands.is_nsfw` check.
- Fix race condition with help commands (:issue:`2123`)
- Fix cog descriptions not showing in :class:`~.commands.MinimalHelpCommand` (:issue:`2139`)

Miscellaneous
~~~~~~~~~~~~~~~

- Improve the performance of internal enum creation in the library by about 5x.
- Make the output of ``python -m discord --version`` a bit more useful.
- The loop cleanup facility has been rewritten again.
- The signal handling in :meth:`Client.run` has been removed.

``discord.ext.commands``
++++++++++++++++++++++++++

- Custom exception classes are now used for all default checks in the library (:issue:`2101`)


.. _vp1p0p1:

v1.0.1
--------

Bug Fixes
~~~~~~~~~~~

- Fix issue with speaking state being cast to ``int`` when it was invalid.
- Fix some issues with loop cleanup that some users experienced on Linux machines.
- Fix voice handshake race condition (:issue:`2056`, :issue:`2063`)

.. _vp1p0p0:

v1.0.0
--------

The changeset for this version are too big to be listed here, for more information please
see :ref:`the migrating page <migrating_1_0>`.


.. _vp0p16p6:

v0.16.6
--------

Bug Fixes
~~~~~~~~~~

- Fix issue with :meth:`Client.create_server` that made it stop working.
- Fix main thread being blocked upon calling ``StreamPlayer.stop``.
- Handle HEARTBEAT_ACK and resume gracefully when it occurs.
- Fix race condition when pre-emptively rate limiting that caused releasing an already released lock.
- Fix invalid state errors when immediately cancelling a coroutine.

.. _vp0p16p1:

v0.16.1
--------

This release is just a bug fix release with some better rate limit implementation.

Bug Fixes
~~~~~~~~~~~

- Servers are now properly chunked for user bots.
- The CDN URL is now used instead of the API URL for assets.
- Rate limit implementation now tries to use header information if possible.
- Event loop is now properly propagated (:issue:`420`)
- Allow falsey values in :meth:`Client.send_message` and :meth:`Client.send_file`.

.. _vp0p16p0:

v0.16.0
---------

New Features
~~~~~~~~~~~~~~

- Add :attr:`Channel.overwrites` to get all the permission overwrites of a channel.
- Add :attr:`Server.features` to get information about partnered servers.

Bug Fixes
~~~~~~~~~~

- Timeout when waiting for offline members while triggering :func:`on_ready`.

    - The fact that we did not timeout caused a gigantic memory leak in the library that caused
      thousands of duplicate :class:`Member` instances causing big memory spikes.

- Discard null sequences in the gateway.

    - The fact these were not discarded meant that :func:`on_ready` kept being called instead of
      :func:`on_resumed`. Since this has been corrected, in most cases :func:`on_ready` will be
      called once or twice with :func:`on_resumed` being called much more often.

.. _vp0p15p1:

v0.15.1
---------

- Fix crash on duplicate or out of order reactions.

.. _vp0p15p0:

v0.15.0
--------

New Features
~~~~~~~~~~~~~~

- Rich Embeds for messages are now supported.

    - To do so, create your own :class:`Embed` and pass the instance to the ``embed`` keyword argument to :meth:`Client.send_message` or :meth:`Client.edit_message`.
- Add :meth:`Client.clear_reactions` to remove all reactions from a message.
- Add support for MESSAGE_REACTION_REMOVE_ALL event, under :func:`on_reaction_clear`.
- Add :meth:`Permissions.update` and :meth:`PermissionOverwrite.update` for bulk permission updates.

    - This allows you to use e.g. ``p.update(read_messages=True, send_messages=False)`` in a single line.
- Add :meth:`PermissionOverwrite.is_empty` to check if the overwrite is empty (i.e. has no overwrites set explicitly as true or false).

For the command extension, the following changed:

- ``Context`` is no longer slotted to facilitate setting dynamic attributes.

.. _vp0p14p3:

v0.14.3
---------

Bug Fixes
~~~~~~~~~~~

- Fix crash when dealing with MESSAGE_REACTION_REMOVE
- Fix incorrect buckets for reactions.

.. _v0p14p2:

v0.14.2
---------

New Features
~~~~~~~~~~~~~~

- :meth:`Client.wait_for_reaction` now returns a namedtuple with ``reaction`` and ``user`` attributes.
    - This is for better support in the case that ``None`` is returned since tuple unpacking can lead to issues.

Bug Fixes
~~~~~~~~~~

- Fix bug that disallowed ``None`` to be passed for ``emoji`` parameter in :meth:`Client.wait_for_reaction`.

.. _v0p14p1:

v0.14.1
---------

Bug fixes
~~~~~~~~~~

- Fix bug with ``Reaction`` not being visible at import.
    - This was also breaking the documentation.

.. _v0p14p0:

v0.14.0
--------

This update adds new API features and a couple of bug fixes.

New Features
~~~~~~~~~~~~~

- Add support for Manage Webhooks permission under :attr:`Permissions.manage_webhooks`
- Add support for ``around`` argument in 3.5+ :meth:`Client.logs_from`.
- Add support for reactions.
    - :meth:`Client.add_reaction` to add a reactions
    - :meth:`Client.remove_reaction` to remove a reaction.
    - :meth:`Client.get_reaction_users` to get the users that reacted to a message.
    - :attr:`Permissions.add_reactions` permission bit support.
    - Two new events, :func:`on_reaction_add` and :func:`on_reaction_remove`.
    - :attr:`Message.reactions` to get reactions from a message.
    - :meth:`Client.wait_for_reaction` to wait for a reaction from a user.

Bug Fixes
~~~~~~~~~~

- Fix bug with Paginator still allowing lines that are too long.
- Fix the :attr:`Permissions.manage_emojis` bit being incorrect.

.. _v0p13p0:

v0.13.0
---------

This is a backwards compatible update with new features.

New Features
~~~~~~~~~~~~~

- Add the ability to manage emojis.

    - :meth:`Client.create_custom_emoji` to create new emoji.
    - :meth:`Client.edit_custom_emoji` to edit an old emoji.
    - :meth:`Client.delete_custom_emoji` to delete a custom emoji.
- Add new :attr:`Permissions.manage_emojis` toggle.

    - This applies for :class:`PermissionOverwrite` as well.
- Add new statuses for :class:`Status`.

    - :attr:`Status.dnd` (aliased with :attr:`Status.do_not_disturb`\) for Do Not Disturb.
    - :attr:`Status.invisible` for setting your status to invisible (please see the docs for a caveat).
- Deprecate :meth:`Client.change_status`

    - Use :meth:`Client.change_presence` instead for better more up to date functionality.
    - This method is subject for removal in a future API version.
- Add :meth:`Client.change_presence` for changing your status with the new Discord API change.

    - This is the only method that allows changing your status to invisible or do not disturb.

Bug Fixes
~~~~~~~~~~

- Paginator pages do not exceed their max_size anymore (:issue:`340`)
- Do Not Disturb users no longer show up offline due to the new :class:`Status` changes.

.. _v0p12p0:

v0.12.0
---------

This is a bug fix update that also comes with new features.

New Features
~~~~~~~~~~~~~

- Add custom emoji support.

    - Adds a new class to represent a custom Emoji named :class:`Emoji`
    - Adds a utility generator function, :meth:`Client.get_all_emojis`.
    - Adds a list of emojis on a server, :attr:`Server.emojis`.
    - Adds a new event, :func:`on_server_emojis_update`.
- Add new server regions to :class:`ServerRegion`

    - :attr:`ServerRegion.eu_central` and :attr:`ServerRegion.eu_west`.
- Add support for new pinned system message under :attr:`MessageType.pins_add`.
- Add order comparisons for :class:`Role` to allow it to be compared with regards to hierarchy.

    - This means that you can now do ``role_a > role_b`` etc to check if ``role_b`` is lower in the hierarchy.

- Add :attr:`Server.role_hierarchy` to get the server's role hierarchy.
- Add :attr:`Member.server_permissions` to get a member's server permissions without their channel specific overwrites.
- Add :meth:`Client.get_user_info` to retrieve a user's info from their ID.
- Add a new ``Player`` property, ``Player.error`` to fetch the error that stopped the player.

    - To help with this change, a player's ``after`` function can now take a single parameter denoting the current player.
- Add support for server verification levels.

    - Adds a new enum called :class:`VerificationLevel`.
    - This enum can be used in :meth:`Client.edit_server` under the ``verification_level`` keyword argument.
    - Adds a new attribute in the server, :attr:`Server.verification_level`.
- Add :attr:`Server.voice_client` shortcut property for :meth:`Client.voice_client_in`.

    - This is technically old (was added in v0.10.0) but was undocumented until v0.12.0.

For the command extension, the following are new:

- Add custom emoji converter.
- All default converters that can take IDs can now convert via ID.
- Add coroutine support for ``Bot.command_prefix``.
- Add a method to reset command cooldown.

Bug Fixes
~~~~~~~~~~

- Fix bug that caused the library to not work with the latest ``websockets`` library.
- Fix bug that leaked keep alive threads (:issue:`309`)
- Fix bug that disallowed :class:`ServerRegion` from being used in :meth:`Client.edit_server`.
- Fix bug in :meth:`Channel.permissions_for` that caused permission resolution to happen out of order.
- Fix bug in :attr:`Member.top_role` that did not account for same-position roles.

.. _v0p11p0:

v0.11.0
--------

This is a minor bug fix update that comes with a gateway update (v5 -> v6).

Breaking Changes
~~~~~~~~~~~~~~~~~

- ``Permissions.change_nicknames`` has been renamed to :attr:`Permissions.change_nickname` to match the UI.

New Features
~~~~~~~~~~~~~

- Add the ability to prune members via :meth:`Client.prune_members`.
- Switch the websocket gateway version to v6 from v5. This allows the library to work with group DMs and 1-on-1 calls.
- Add :attr:`AppInfo.owner` attribute.
- Add :class:`CallMessage` for group voice call messages.
- Add :class:`GroupCall` for group voice call information.
- Add :attr:`Message.system_content` to get the system message.
- Add the remaining VIP servers and the Brazil servers into :class:`ServerRegion` enum.
- Add ``stderr`` argument to :meth:`VoiceClient.create_ffmpeg_player` to redirect stderr.
- The library now handles implicit permission resolution in :meth:`Channel.permissions_for`.
- Add :attr:`Server.mfa_level` to query a server's 2FA requirement.
- Add :attr:`Permissions.external_emojis` permission.
- Add :attr:`Member.voice` attribute that refers to a :class:`VoiceState`.

    - For backwards compatibility, the member object will have properties mirroring the old behaviour.

For the command extension, the following are new:

- Command cooldown system with the ``cooldown`` decorator.
- ``UserInputError`` exception for the hierarchy for user input related errors.

Bug Fixes
~~~~~~~~~~

- :attr:`Client.email` is now saved when using a token for user accounts.
- Fix issue when removing roles out of order.
- Fix bug where discriminators would not update.
- Handle cases where ``HEARTBEAT`` opcode is received. This caused bots to disconnect seemingly randomly.

For the command extension, the following bug fixes apply:

- ``Bot.check`` decorator is actually a decorator not requiring parentheses.
- ``Bot.remove_command`` and ``Group.remove_command`` no longer throw if the command doesn't exist.
- Command names are no longer forced to be ``lower()``.
- Fix a bug where Member and User converters failed to work in private message contexts.
- ``HelpFormatter`` now ignores hidden commands when deciding the maximum width.

.. _v0p10p0:

v0.10.0
-------

For breaking changes, see :ref:`migrating-to-async`. The breaking changes listed there will not be enumerated below. Since this version is rather a big departure from v0.9.2, this change log will be non-exhaustive.

New Features
~~~~~~~~~~~~~

- The library is now fully ``asyncio`` compatible, allowing you to write non-blocking code a lot more easily.
- The library now fully handles 429s and unconditionally retries on 502s.
- A new command extension module was added but is currently undocumented. Figuring it out is left as an exercise to the reader.
- Two new exception types, :exc:`Forbidden` and :exc:`NotFound` to denote permission errors or 404 errors.
- Added :meth:`Client.delete_invite` to revoke invites.
- Added support for sending voice. Check :class:`VoiceClient` for more details.
- Added :meth:`Client.wait_for_message` coroutine to aid with follow up commands.
- Added :data:`version_info` named tuple to check version info of the library.
- Login credentials are now cached to have a faster login experience. You can disable this by passing in ``cache_auth=False``
  when constructing a :class:`Client`.
- New utility function, :func:`discord.utils.get` to simplify retrieval of items based on attributes.
- All data classes now support ``!=``, ``==``, ``hash(obj)`` and ``str(obj)``.
- Added :meth:`Client.get_bans` to get banned members from a server.
- Added :meth:`Client.invites_from` to get currently active invites in a server.
- Added :attr:`Server.me` attribute to get the :class:`Member` version of :attr:`Client.user`.
- Most data classes now support a ``hash(obj)`` function to allow you to use them in ``set`` or ``dict`` classes or subclasses.
- Add :meth:`Message.clean_content` to get a text version of the content with the user and channel mentioned changed into their names.
- Added a way to remove the messages of the user that just got banned in :meth:`Client.ban`.
- Added :meth:`Client.wait_until_ready` to facilitate easy creation of tasks that require the client cache to be ready.
- Added :meth:`Client.wait_until_login` to facilitate easy creation of tasks that require the client to be logged in.
- Add :class:`discord.Game` to represent any game with custom text to send to :meth:`Client.change_status`.
- Add :attr:`Message.nonce` attribute.
- Add :meth:`Member.permissions_in` as another way of doing :meth:`Channel.permissions_for`.
- Add :meth:`Client.move_member` to move a member to another voice channel.
- You can now create a server via :meth:`Client.create_server`.
- Added :meth:`Client.edit_server` to edit existing servers.
- Added :meth:`Client.server_voice_state` to server mute or server deafen a member.
- If you are being rate limited, the library will now handle it for you.
- Add :func:`on_member_ban` and :func:`on_member_unban` events that trigger when a member is banned/unbanned.

Performance Improvements
~~~~~~~~~~~~~~~~~~~~~~~~~

- All data classes now use ``__slots__`` which greatly reduce the memory usage of things kept in cache.
- Due to the usage of ``asyncio``, the CPU usage of the library has gone down significantly.
- A lot of the internal cache lists were changed into dictionaries to change the ``O(n)`` lookup into ``O(1)``.
- Compressed READY is now on by default. This means if you're on a lot of servers (or maybe even a few) you would
  receive performance improvements by having to download and process less data.
- While minor, change regex from ``\d+`` to ``[0-9]+`` to avoid unnecessary unicode character lookups.

Bug Fixes
~~~~~~~~~~

- Fix bug where guilds being updated did not edit the items in cache.
- Fix bug where ``member.roles`` were empty upon joining instead of having the ``@everyone`` role.
- Fix bug where :meth:`Role.is_everyone` was not being set properly when the role was being edited.
- :meth:`Client.logs_from` now handles cases where limit > 100 to sidestep the discord API limitation.
- Fix bug where a role being deleted would trigger a ``ValueError``.
- Fix bug where :meth:`Permissions.kick_members` and :meth:`Permissions.ban_members` were flipped.
- Mentions are now triggered normally. This was changed due to the way discord handles it internally.
- Fix issue when a :class:`Message` would attempt to upgrade a :attr:`Message.server` when the channel is
  a :class:`Object`.
- Unavailable servers were not being added into cache, this has been corrected.

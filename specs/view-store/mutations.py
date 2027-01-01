"""Check that tests/ notices every part of the fixes: take one part out of the library, and see which test fails.

usage: python specs/view-store/mutations.py [part of a name...]      (from the root of the repository)

It works on copies in a temporary folder.
"""

import concurrent.futures
import os
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).parents[2]
AT_ONCE = 3
TESTS = ('tests/test_view_store.py', 'tests/test_view_callbacks.py')
V, M, I = 'ui/view.py', 'ui/modal.py', 'interactions.py'
RELEASE = 'self._release_dynamic_items(snapshot.dynamic_items)'
EDIT = 'with self._state.prevent_view_updates_for(None if view is MISSING else self.id):'

# (the bug, the part that is removed, file in discord/, old text, new text, which occurrence)
# "KeptModals" and "TimeoutFromAnotherThread" are not bugs of the library, but mistakes that a fix could make.
MUTATIONS = [
    ('CancelledWait', 'shield', V, 'await asyncio.shield(self.__stopped)', 'await self.__stopped'),
    ('MadeOutsideLoop', 'wait() returns a result from before', V,
     '            return self.__result\n', '            pass\n'),
    ('MadeOutsideLoop', 'a modal starts again', V,
     '            self.__result = None\n            self.__stopped = None\n', '            pass\n'),
    ('MadeOutsideLoop', 'with a new future', V,
     '            self.__result = None\n            self.__stopped = None\n', '            self.__result = None\n'),
    ('MadeOutsideLoop', 'such a modal is reusable', M, 'self._reusable = True', 'pass'),
    ('MadeOutsideLoop', 'send_modal stores it after its end', I,
     '(modal._reusable or not modal.is_finished())', 'not modal.is_finished()'),
    ('MadeOutsideLoop', 'add_view takes it after its end', 'client.py',
     'view.is_finished() and not view._reusable', 'view.is_finished()'),
    ('MadeOutsideLoop', 'a finished view gets no clicks', V,
     '        if self.__result is not None:\n            return None\n', ''),
    ('TimeoutChange', 'the timer starts again', V,
     '        if self.__is_in_own_loop():\n            self.__restart_timeout()', '        if self.__is_in_own_loop():\n            pass'),
    ('TimeoutChange', 'only if the view listens', V,
     '        if self.__store is None:\n            return\n', ''),
    ('TimeoutChange', '0 is no timeout', V,
     '        if self.timeout:\n            self.__timeout_expiry = time.monotonic() + self.timeout\n            self.__timeout_task',
     '        if self.timeout is not None:\n            self.__timeout_expiry = time.monotonic() + self.timeout\n'
     '            self.__timeout_task'),
    ('TimeoutChange', 'the old timer is cancelled', V,
     '        self.__cancel_timeout_task()\n\n', ''),
    ('TimeoutChange', 'a view that timed out lets go of the client', V, '            self.__store = None\n', '            pass\n', 0),
    ('TimeoutChange', 'a stopped view lets go of the client', V, '            self.__store = None\n', '            pass\n', 1),
    ('TimeoutFromAnotherThread', 'the expiry moves', V,
     'self.__timeout_expiry = None if value is None else time.monotonic() + value', 'pass'),
    ('TimeoutFromAnotherThread', 'the timer is left alone without a loop', V,
     '        except RuntimeError:\n            return False\n', '        except RuntimeError:\n            return True\n'),
    ('TimeoutFromAnotherThread', 'the timer is left alone in another loop', V,
     'return loop is (self.__loop or client_loop or loop)', 'return True'),
    ('TimeoutFromAnotherThread', 'the loop is remembered', V,
     '            self.__loop = asyncio.get_running_loop()\n', '            self.__loop = None\n'),
    ('TimeoutFromAnotherThread', "the client's loop, if there was none", V,
     'self.__loop or client_loop or loop', 'self.__loop or loop'),
    ('OneMessageRemembered', 'every message', V,
     'in view._snapshots.pop(self, {}).items():', 'in list(view._snapshots.pop(self, {}).items())[-1:]:'),
    ('OneMessageRemembered', 'dropped buttons', V, 'self._remove_items(view, message_id, removed.items)', 'pass'),
    ('EndTakesOthers', 'the owner of a button', V,
     'if key in dispatch_info and dispatch_info[key][0] is view:', 'if key in dispatch_info:'),
    ('EndTakesOthers', 'the owner of a message', V, 'self._synced_message_views.get(message_id) is view', 'message_id in self._synced_message_views'),
    ('SharedDynamic', 'registered classes', V,
     'if pattern not in self._registered_dynamic_items:', 'if True:'),
    ('SharedDynamic', 'the count goes down', V, 'if not self._dynamic_item_uses[pattern]:', 'if True:'),
    ('SharedDynamic', 'the count goes up', V,
     '        self._dynamic_item_uses.update(newer.dynamic_items - older.dynamic_items)\n', ''),
    ('SharedDynamic', 'a class leaves after an edit', V, 'self._release_dynamic_items(removed.dynamic_items)', 'pass'),
    ('SharedDynamic', 'a class leaves after the end', V, RELEASE, 'pass'),
    ('SharedDynamic', 'for each store', V, 'view._snapshots.setdefault(self, {})',
     'next(iter(view._snapshots.values()), None) or view._snapshots.setdefault(self, {})'),
    ('SharedDynamic', 'without keeping the store', V, 'self._snapshots = weakref.WeakKeyDictionary()', 'self._snapshots = {}'),
    ('SharedDynamic', 'unless the message has only dynamic items', V,
     f'            if message_id in self._views:\n                {RELEASE}', f'            {RELEASE}'),
    ('ModalCrossUser', 'the user', I, 'store_modal(modal, self._parent.user.id)', 'store_modal(modal, None)'),
    ('ModalCrossUser', 'the modal for everyone', V, 'modal = self._sent_modals.get((custom_id, None))', 'pass'),
    ('ModalCrossUser', 'finished modals are skipped', V,
     '        if modal is None or modal.is_finished():\n            # Fallback', '        if modal is None:\n            # Fallback'),
    ('KeptModals', 'a strong reference', V, '        self._modals[id(modal)] = modal\n', ''),
    ('KeptModals', 'until the end', V, '            self._modals.pop(id(view), None)\n', ''),
    ('KeptModals', 'or until another modal takes the last key', V, '                self._modals.pop(id(older), None)\n', '                pass\n'),
    ('KeptModals', 'not before the last key', V, '            if not older._sent_counts[self]:\n', '            if True:\n'),
    ('KeptModals', 'a key that is taken counts less', V, '            older._sent_counts[self] -= 1\n', '            pass\n'),
    ('KeptModals', 'keys are counted', V, 'modal._sent_counts.get(self, 0) + 1', '1'),
    ('KeptModals', 'for each store', V, 'modal._sent_counts.get(self, 0) + 1', 'sum(modal._sent_counts.values()) + 1'),
    ('KeptModals', 'without keeping the store', M, '] = weakref.WeakKeyDictionary()', '] = {}'),
    ('KeptModals', 'by the object', V, 'self._modals[id(modal)] = modal', 'self._modals[modal.id] = modal'),
    ('KeptModals', 'weak references', V, '] = weakref.WeakValueDictionary()', '] = {}'),
    ('KeptModals', 'a finished modal for everyone is skipped', V,
     '        if modal is None or modal.is_finished():\n            _log', '        if modal is None:\n            _log'),
    ('CommandReplyUntracked', 'the ID of the message', 'state.py',
     '            if self._view_store.is_message_tracked(raw.message_id):\n',
     "            raw.message_id = int(data.get('interaction', data)['id'])\n"
     '            if self._view_store.is_message_tracked(raw.message_id):\n'),
    ('UnguardedEdit', 'edit_original_response', I,
     'prevent_view_updates_for(None if view is MISSING else self._original_message_id)', 'prevent_view_updates_for(None)'),
    ('UnguardedEdit', 'webhook messages', 'webhook/async_.py',
     'prevent_view_updates_for(None if view is MISSING else message_id)', 'prevent_view_updates_for(None)'),
    ('UnguardedEdit', 'webhooks without a client', 'webhook/async_.py',
     '    def prevent_view_updates_for(', '    def removed('),
    ('UnguardedEdit', 'the clicked message', I, 'self._parent._original_message_id = self._parent.message.id', 'pass'),
    ('UnguardedEdit', 'only after a deferred edit', I,
     'elif self.type is InteractionResponseType.deferred_message_update and', 'elif'),
    ('UnguardedEdit', 'the message that was fetched', I, 'self._original_message_id = message.id', 'pass', 0),
    ('UnguardedEdit', 'the message in the answer to an edit', I, 'self._original_message_id = message.id', 'pass', 1),
    ('UnguardedEdit', 'the message in the answer to a response', I, 'self._parent._original_message_id = self.message_id', 'pass'),
    ('NoMessageId', 'a webhook waits', 'webhook/async_.py', 'wait or (view is not MISSING and view.is_dispatchable())', 'wait'),
    ('NoMessageId', 'only for buttons', 'webhook/async_.py',
     'wait or (view is not MISSING and view.is_dispatchable())', 'wait or view is not MISSING'),
    ('NoMessageId', 'but returns nothing', 'webhook/async_.py', 'return msg if wait else None', 'return msg'),
    ('NoMessageId', 'the message in the answer to a response', I,
     "            self.message_id = int(message['id'])\n", '            pass\n'),
    ('LostFormReply', 'a form that may be open', I, '        finally:\n            # Without a clear', '        else:\n            # Without a clear'),
    ('LostFormReply', 'a server error', I, 'refused = e.status < 500 and not e._unclear', 'refused = not e._unclear'),
    ('LostFormReply', 'an error after an unclear try', I, 'refused = e.status < 500 and not e._unclear', 'refused = e.status < 500'),
    ('LostFormReply', 'not one that was refused', I, 'refused = e.status < 500 and not e._unclear', 'pass'),
    ('ClosedLoop', 'a new future', V, 'if self.__stopped is None or self.__stopped.get_loop().is_closed():', 'if self.__stopped is None:'),
    ('ClosedLoop', 'the old future gets no result', V,
     'if self.__stopped is not None and not self.__stopped.get_loop().is_closed():', 'if self.__stopped is not None:'),
    ('ClosedLoop', 'the old timer is not cancelled', V,
     'if self.__timeout_task is not None and not self.__timeout_task.get_loop().is_closed():', 'if self.__timeout_task is not None:'),
    ('FailedSubmit', 'an answered form ends', M, 'succeeded or interaction.response._may_be_done()', 'succeeded'),
    ('FailedSubmit', 'an unanswered form goes on', M, '(succeeded or interaction.response._may_be_done())', 'True'),
    ('FailedSubmit', 'a form that was refused goes on', M, 'if accepted and (', 'if ('),
    ('FailedSubmit', 'after the error handler', M, '            await self.on_error(interaction, e)\n        finally:\n',
     '            await self.on_error(interaction, e)\n        if True:\n'),
    ('FailedSubmit', 'a success is enough', M, 'succeeded or interaction.response._may_be_done()', 'interaction.response._may_be_done()'),
    ('FailedSubmit', 'an unclear answer', I, 'is not None or self._unclear or', 'is not None or'),
    ('FailedSubmit', 'an answer on its way', I, ' or self._pending > 0', ''),
    ('FailedSubmit', 'an answer from elsewhere', I, 'self._elsewhere = True', 'pass'),
    ('FailedSubmit', 'not a refused one', I, '            self._pending -= 1\n', '            pass\n'),
    ('FailedSubmit', 'requests are counted', I, '            self._pending -= 1\n', '            self._pending = 0\n'),
    ('OverlappingEdits', 'an answer waits for the other edits', V, ' and message_id not in self._message_edits:', ':'),
    ('OverlappingEdits', 'edits are counted', V, '            self._message_edits[message_id] -= 1\n', '            self._message_edits[message_id] = 0\n'),
    ('OverlappingEdits', 'the count ends', V, '                del self._message_edits[message_id]', '                pass'),
    ('OverlappingEdits', 'the message is not followed meanwhile', V, '        self._synced_message_views.pop(message_id, None)  # type: ignore\n', ''),
    ('OverlappingEdits', 'PartialMessage.edit', 'message.py', EDIT, 'with self._state.prevent_view_updates_for(None):', 0),
    ('OverlappingEdits', 'Message.edit', 'message.py', EDIT, 'with self._state.prevent_view_updates_for(None):', 1),
    ('OverlappingEdits', 'response.edit_message', I,
     'prevent_view_updates_for(None if view is MISSING else message_id)', 'prevent_view_updates_for(None)'),
]  # fmt: skip


# The tests that are named after the bug come first, and the first failure ends the run
CONFTEST = """
import os
def pytest_collection_modifyitems(items):
    items.sort(key=lambda item: not item.name.startswith(os.environ['FIRST']))
"""


def pytest(folder, first, *args):
    command = [sys.executable, '-m', 'pytest', '-q', '-x', '-p', 'no:cacheprovider', '--no-header', *TESTS, *args]
    env = {**os.environ, 'PYTHONPATH': str(folder), 'FIRST': first}
    if folder != ROOT:
        env['PYTHONDONTWRITEBYTECODE'] = '1'  # only the unchanged library has bytecode, so it can't be mixed up
    out = subprocess.run(command, cwd=folder, capture_output=True, text=True, env=env)
    if out.returncode not in (0, 1):  # passed, failed
        raise RuntimeError(out.stdout + out.stderr)
    failed = re.search(r'^FAILED \S*::(.+?)(?: - |$)', out.stdout, re.M)
    return failed and failed[1]


def check(mutation, folders):
    bug, part, file, old, new, *which = mutation
    original = ROOT / 'discord' / file
    text = original.read_text(encoding='utf-8')
    pieces = text.split(old)
    if len(pieces) != (3 if which else 2):
        return False, f'{bug}: {part}: the text is there {len(pieces) - 1} times'
    cut = which[0] + 1 if which else 1
    folder = folders.get()
    copy = folder / 'discord' / file
    try:
        copy.write_text(old.join(pieces[:cut]) + new + old.join(pieces[cut:]), encoding='utf-8')
        found = pytest(folder, 'test_' + re.sub(r'(?<!^)(?=[A-Z])', '_', bug).lower())
    finally:
        shutil.copy2(original, copy)
        folders.put(folder)
    return bool(found), f'{bug}: {part}: {found or "NOT NOTICED"}'


def main(words):
    chosen = [m for m in MUTATIONS if not words or any(word in f'{m[0]}: {m[1]}' for word in words)]
    pytest(ROOT, '', '--co')  # compiles the library
    folders = queue.Queue()
    results = []
    with tempfile.TemporaryDirectory() as temporary, concurrent.futures.ThreadPoolExecutor(AT_ONCE) as pool:
        for n in range(AT_ONCE):
            folder = pathlib.Path(temporary, str(n))
            for name in ('discord', 'tests'):
                shutil.copytree(ROOT / name, folder / name, ignore=shutil.ignore_patterns('*.dll'))
            (folder / 'conftest.py').write_text(CONFTEST)
            folders.put(folder)
        unchanged = folders.get()
        failed = pytest(unchanged, '')
        folders.put(unchanged)
        if failed:
            print(f'{failed} fails without a mutation, so the mutations would prove nothing')
            return True
        for good, line in pool.map(lambda mutation: check(mutation, folders), chosen):
            results.append(good)
            print('ok ' if good else 'BAD', line, flush=True)
    print(f'{sum(results)} of {len(results)} noticed')
    return not results or not all(results)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

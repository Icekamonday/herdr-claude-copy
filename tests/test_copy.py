#!/usr/bin/env python3
"""Drive the copy picker against a stub of the Herdr socket.

The picker reads transcripts and payloads, and asks Herdr through its socket.
A stub server, a fixed world of panes and the transcripts that each test
writes are enough to run it whole.
"""

import collections
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), 'bin')

ROOM = None
STOP = None


def setUpModule():
    """Serve the fixed world on a socket, and point each path that the picker
    reads at an empty room: a test that read the sessions of the machine would
    pass or fail with the machine."""
    global ROOM, STOP
    sys.path.insert(0, os.path.join(HERE, 'stub'))
    sys.path.insert(0, BIN)
    import server
    ROOM = tempfile.mkdtemp(prefix='herdr-copy-test-')
    os.environ.update({
        'HERDR_SOCKET_PATH': os.path.join(ROOM, 'herdr.sock'),
        'XDG_CONFIG_HOME': os.path.join(ROOM, 'config'),
        'CLAUDE_CONFIG_DIR': os.path.join(ROOM, 'claude'),
        'CLAUDE_TMUX_STATE': os.path.join(ROOM, 'state'),
        'XDG_STATE_HOME': os.path.join(ROOM, 'xdg-state'),
    })
    os.environ.pop('HERDR_PLUGIN_CONTEXT_JSON', None)
    os.environ.pop('HERDR_PANE_ID', None)
    STOP = server.start(os.environ['HERDR_SOCKET_PATH'])


def tearDownModule():
    STOP.set()
    shutil.rmtree(ROOM, ignore_errors=True)


def run(**extra):
    """bin/copy as Herdr runs it, from a shell of the first tab by default.

    The interpreter of the suite runs it, so that each Python of the CI tests
    itself, and a pipe stands for the terminal: the picker then prints the
    blocks of the last page instead of opening.
    """
    env = dict(os.environ, **dict({'HERDR_PANE_ID': 'w1:p2'}, **extra))
    return subprocess.run([sys.executable, os.path.join(BIN, 'copy')],
                          check=False, capture_output=True, text=True, timeout=30,
                          env=env)


@contextlib.contextmanager
def stub_log():
    """Collect what was asked of Herdr.

    The socket stub answers inside this process, so the variable has to be
    set here and not only in the environment of the script under test.
    """
    with tempfile.TemporaryDirectory() as room:
        path = os.path.join(room, 'calls')
        os.environ['HERDR_STUB_LOG'] = path
        try:
            yield path
        finally:
            del os.environ['HERDR_STUB_LOG']


def user(content, **extra):
    """A user record, as Claude Code writes it in a transcript."""
    return dict({'type': 'user', 'message': {'role': 'user', 'content': content}},
                **extra)


def claude(message_id, block, **extra):
    """One record of an answer: Claude Code writes one content block per record."""
    return dict({'type': 'assistant', 'message': {
        'id': message_id, 'role': 'assistant', 'content': [block]}}, **extra)


def text(words):
    return {'type': 'text', 'text': words}


def ended(result, said='ok'):
    """The record of a tool that ended: what Claude reads, and the result that
    Claude Code keeps beside it."""
    return user([{'type': 'tool_result', 'tool_use_id': 't', 'content': said}],
                toolUseResult=result)


def wrote(content, sid=None):
    """The result of the tool that wrote the plan of a session in its file."""
    return ended({'type': 'create', 'filePath': draft(sid or ONE),
                  'content': content, 'originalFile': None})


def edited(old, new, held=None, every=False):
    """The result of the tool that edited the plan of ONE."""
    return ended({'filePath': draft(ONE), 'oldString': old, 'newString': new,
                  'originalFile': held, 'replaceAll': every})


def submitted(plan):
    """The call that puts a plan under review in plan mode."""
    return claude('m', {'type': 'tool_use', 'id': 't', 'name': 'ExitPlanMode',
                        'input': {'plan': plan}})


def draft(sid):
    return f'/home/user/.claude/plans/{sid}-drafts/plan-for-review.md'


def pairs(book):
    """Each answer of the book as its prompt and its text."""
    return [(page['prompt'], page['text']) for page in book]


def write_transcript(path, records):
    with open(path, 'w') as fp:
        fp.writelines(json.dumps(record) + '\n' for record in records)


def window(records):
    """A tail that holds those records and the end of the one before."""
    return sum(len(json.dumps(record)) + 1 for record in records) + 200


def prompt_box(state):
    """The foot of a Claude pane with its styles, as Herdr reads it, when the
    box holds a suggestion, a typed line, a paste or a command in shell mode.
    Each state whose name opens on 'sent' is the row of a message already sent."""
    with open(os.path.join(HERE, 'fixtures', 'prompt-box.json')) as fp:
        return json.load(fp)[state]


ONE = '11111111-1111-4111-8111-111111111111'
TWO = '22222222-2222-4222-8222-222222222222'
THREE = '33333333-3333-4333-8333-333333333333'


def titled(name):
    return {'type': 'custom-title', 'customTitle': name}


# how a transcript records a compaction
COMPACT = ('{"type": "system", "subtype": "compact_boundary", '
           '"content": "Conversation compacted"}')


class Picking(unittest.TestCase):
    """What the copy picker reads in a transcript, shows, and copies."""

    def setUp(self):
        loader = importlib.machinery.SourceFileLoader(
            'copy_picker', os.path.join(BIN, 'copy'))
        spec = importlib.util.spec_from_loader('copy_picker', loader)
        self.copy = importlib.util.module_from_spec(spec)
        loader.exec_module(self.copy)

    def book(self, *texts):
        return self.turns(*([text] for text in texts))

    def turns(self, *turns):
        """A book of turns, each a list of the messages of Claude in it."""
        return [self.copy.paged('q', messages) for messages in turns]

    def press(self, book, *keys, bound=None):
        state, done = self.copy.opened(book), None
        for key in keys:
            state, done = self.copy.step(state, key, book, keys=bound or self.copy.LETTERS)
        return state, done

    def keys(self, text):
        """What the picker makes of a keys file that holds that text: the
        letters, the fault, and the path of the file."""
        room = tempfile.mkdtemp(prefix='herdr-keys-')
        self.addCleanup(shutil.rmtree, room)
        path = os.path.join(room, 'keys')
        pathlib.Path(path).write_bytes(text if isinstance(text, bytes) else text.encode())
        return (*self.copy.bindings(path), path)

    def test_the_keys_file_lies_beside_the_sources_and_may_be_absent(self):
        self.assertEqual(self.copy.keys_file(), os.path.join(
            os.environ['XDG_CONFIG_HOME'], 'herdr-claude-copy', 'keys'))
        self.assertEqual(self.copy.bindings(), (self.copy.LETTERS, ''))

    def test_a_letter_of_the_keys_file_replaces_the_default_letter(self):
        """A # after the = is a key, and the named keys keep their action."""
        keys, fault, _ = self.keys('# mine\n\nrun = ù\nclaude = #\nhelp = h\nquit = x\n')
        self.assertEqual(fault, '')
        self.assertEqual((keys['run'], keys['claude'], keys['help'], keys['quit']),
                         ('ù', '#', 'h', 'x'))
        book = self.book('```sh\nls\n```')
        self.assertEqual([self.press(book, key, bound=keys)[1]
                          for key in ('ù', '*', '#', 'x', 'q', '\x1b')],
                         ['run', None, 'claude', 'quit', None, 'quit'])
        self.assertTrue(self.press(book, 'h', bound=keys)[0]['help'])
        self.assertFalse(self.press(book, '?', bound=keys)[0]['help'])

    def test_two_actions_can_swap_their_letters(self):
        keys, fault, _ = self.keys('down = k\nup = j\n')
        self.assertEqual(fault, '')
        book = self.book('a\n\nb\n\nc')
        self.assertEqual(self.press(book, 'k', bound=keys)[0]['cursor'], 1)
        self.assertEqual(self.press(book, 'k', 'j', bound=keys)[0]['cursor'], 0)

    def test_a_keys_file_with_a_fault_is_refused_whole_at_its_first(self):
        for text, fault in (
                ('run ù', 'line 1: write it as action = key'),
                ('# mine\nrunning = ù', "line 2: no action is named 'running': "
                                        + 'the README lists them'),
                ('run = ù\nrun = x', 'line 2: run is bound already, on line 1'),
                ('run = ab', "line 1: give run one printable character, not 'ab'"),
                ('run =', "line 1: give run one printable character, not ''"),
                ('run = \x1b', "line 1: give run one printable character, not '\\x1b'"),
                ('copy = y\nrun = j', 'line 2: j is the key of down too: '
                                      + 'give one of them another key'),
                ('run = x\npaste = x', 'line 2: x is the key of run too: '
                                       + 'give one of them another key')):
            with self.subTest(text):
                keys, said, path = self.keys(text)
                self.assertEqual(keys, self.copy.LETTERS)
                self.assertEqual(said, f'{path}, {fault}. The default keys hold.')
        keys, said, path = self.keys(b'run = \xf9\n')
        self.assertEqual((keys, said), (self.copy.LETTERS,
                                        f'write {path} in UTF-8. The default keys hold.'))

    def test_the_help_the_footer_and_the_top_line_show_the_keys_as_bound(self):
        defaults = self.copy.helped(self.copy.LETTERS)
        self.assertEqual(defaults[0], ('j  k  ↓  ↑', 'next or previous block'))
        self.assertIn(('q  Esc', 'quit with no copy'), defaults)
        keys, _, _ = self.keys('run = ù\nevery = W\ncopy = y\n')
        rows = self.copy.helped(keys)
        self.assertIn(('ù', 'put its shell code in a free shell of the tab, as a run of steps'),
                      rows)
        self.assertIn(('y  Enter', 'copy the selection as written, else the block at the cursor'),
                      rows)
        self.assertIn(('', '! and ù leave out a block that is not shell, and say so.'), rows)
        self.assertIn('· ù for a run ·', self.copy.FOOTER.format_map(self.copy.names(keys)))
        book = self.turns(['a', 'b'])
        self.assertEqual(self.copy.heading(book, self.copy.opened(book), keys),
                         ' answer 1/1 · ← → · last of 2 messages, W for all')

    def help_screen(self, keys, trouble=''):
        """The rows of text of the help, drawn on a screen of 40 by 100."""
        class Screen:
            def __init__(self):
                self.rows = {}

            def getmaxyx(self):
                return 40, 100

            def erase(self):
                self.rows.clear()

            def refresh(self):
                pass

            def addnstr(self, y, x, text, room, attr):
                self.rows[y] = self.rows.get(y, '').ljust(x) + text[:room]

        book = self.book('a')
        screen = Screen()
        self.copy.draw(screen, dict(self.copy.opened(book), help=True), book, [], [],
                       collections.defaultdict(int), keys, trouble)
        return screen.rows

    def test_the_help_keeps_the_fault_of_the_keys_file_in_sight(self):
        rows = self.help_screen(self.copy.LETTERS, 'keys, line 2: fault')
        self.assertEqual(rows[2].strip(), 'keys, line 2: fault')
        self.assertEqual(rows[4], '   j  k  ↓  ↑' + ' ' * 4 + 'next or previous block')

    def test_the_key_table_of_the_readme_holds_the_keys_of_the_help(self):
        """A key that the help gains or loses fails here until the README
        follows. The README spells three named keys in full."""
        with open(os.path.join(os.path.dirname(HERE), 'README.md'), encoding='utf-8') as fp:
            table = fp.read().split('| Key | Action |', 1)[1].split('\n\n', 1)[0]
        spelled = {'S-Tab': 'Shift+Tab', 'C-d': 'Ctrl+D', 'C-u': 'Ctrl+U'}
        helped = {spelled.get(key, key) for shown, _ in self.copy.helped(self.copy.LETTERS)
                  for key in shown.split('  ') if key}
        written = {key for row in table.splitlines()[2:]
                   for key in re.findall(r'`([^`]+)`', row.split('|')[1])}
        self.assertEqual(written, helped)

    def test_a_label_wider_than_its_column_pushes_the_text_of_the_help(self):
        keys, _, _ = self.keys('code-next = x\ncode-previous = y\n')
        self.assertIn('   x  y  Tab  S-Tab  next or previous block of code',
                      self.help_screen(keys).values())

    def test_an_answer_is_cut_into_its_blocks_in_order(self):
        """A list keeps the blank lines between its items, and stays one block."""
        answer = ('## Build\nRun this first:\n\n```sh\nmake -j8\n```\n\nThen:\n\n'
                  '- one\n- two\n\n  more about two\n\n- three\n\n'
                  '| a | b |\n|---|---|\n\n```\nplain\n```')
        found = self.copy.blocks(answer)
        self.assertEqual([(block['kind'], block['lang']) for block in found], [
            ('heading', ''), ('paragraph', ''), ('code', 'sh'), ('paragraph', ''),
            ('list', ''), ('table', ''), ('code', '')])
        self.assertEqual(found[2]['text'], 'make -j8')
        self.assertEqual(found[4]['text'], '- one\n- two\n\n  more about two\n\n- three')

    def test_a_list_under_the_line_that_announces_it_is_a_block_of_its_own(self):
        """Claude writes "two things:" and its list with no blank line between."""
        found = self.copy.blocks('Two things:\n- one\n- two\n\nAnd 2026. was a year.\n\nEnd.')
        self.assertEqual([block['kind'] for block in found],
                         ['paragraph', 'list', 'paragraph', 'paragraph'])
        self.assertEqual(found[1]['text'], '- one\n- two')

    def test_a_block_in_a_list_item_loses_the_indent_of_the_item(self):
        """The two columns belong to the item, and the indent of the code stays."""
        answer = '- Run:\n  ```sh\n  for f in *; do\n    echo "$f"\n  done\n  ```\n- Done.'
        found = self.copy.blocks(answer)
        self.assertEqual([block['kind'] for block in found], ['list', 'code', 'list'])
        self.assertEqual(found[1]['text'], 'for f in *; do\n  echo "$f"\ndone')
        self.assertEqual(found[1]['indent'], 2)

    def test_the_last_message_of_claude_is_the_answer_of_its_turn(self):
        """A tool result and a record that Claude Code adds keep the turn open.
        A local command opens a turn with no text, and a subagent answers no one."""
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [
                user('first question'),
                claude('m1', text('Looking.')),
                claude('m1', {'type': 'tool_use', 'id': 't1', 'name': 'Bash',
                              'input': {}}),
                user([{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]),
                claude('m2', text('Found')),
                claude('m2', text('it.')),
                user('<system-reminder>a reminder</system-reminder>', isMeta=True),
                user('<command-name>/copy</command-name>'),
                user('<local-command-stdout>Copied</local-command-stdout>'),
                user('second question'),
                claude('m3', text('Here:\n\n```sh\nls\n```')),
                claude('m4', text('a subagent'), isSidechain=True),
            ])
            book = self.copy.pages(path)
        self.assertEqual(pairs(book),
                         [('first question', 'Found\n\nit.'),
                          ('second question', 'Here:\n\n```sh\nls\n```')])
        state = self.copy.opened(book)
        self.assertEqual(self.copy.selection(state, book[-1]), ('ls', 'the sh block'))

    def test_an_answer_after_a_compaction_keeps_the_prompt_of_its_turn(self):
        """Claude Code writes the summary as a user record of its own."""
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [
                user('fix the bug'),
                claude('m1', text('Looking.')),
                json.loads(COMPACT),
                user('This session is being continued from a previous '
                     'conversation that ran out of context.',
                     isCompactSummary=True, isVisibleInTranscriptOnly=True),
                claude('m2', text('Fixed.')),
            ])
            book = self.copy.pages(path)
        self.assertEqual(pairs(book), [('fix the bug', 'Fixed.')])

    def test_a_session_that_another_one_started_opens_on_its_message(self):
        """Claude Code marks the message of another session as a record of its
        own. Later messages of other sessions open no page of their own."""
        sent = ('Another Claude session sent a message:\n'
                '<cross-session-message from="uds:/run/peer.sock" from-name="lead">\n'
                'fix the build\n</cross-session-message>')
        later = [claude('m1', text('Fixed.')),
                 user('<system-reminder>The session is named build.</system-reminder>',
                      isMeta=True),
                 user(sent, isMeta=True, origin={'kind': 'peer', 'body': 'and the tests'}),
                 claude('m2', text('Fixed again.')),
                 user('thanks'),
                 user(sent, isMeta=True, origin={'kind': 'peer', 'body': 'and the docs'}),
                 claude('m3', text('Done.'))]
        for origin, prompt in (({'kind': 'peer', 'body': 'fix the build'}, 'fix the build'),
                               ({'kind': 'peer'},
                                'Another Claude session sent a message:\n\nfix the build')):
            with self.subTest(prompt), tempfile.TemporaryDirectory() as room:
                path = os.path.join(room, 'session.jsonl')
                write_transcript(path, [user(sent, isMeta=True, origin=origin), *later])
                book = self.copy.pages(path)
            self.assertEqual(pairs(book), [(prompt, 'Fixed again.'), ('thanks', 'Done.')])

    def test_a_turn_that_the_tail_cuts_keeps_its_answer(self):
        """One turn can write more than the tail, so its answer cannot wait for
        its prompt."""
        kept = [claude('m1', text('After the cut.')), user('second question'),
                claude('m2', text('Kept.'))]
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [user('first question'),
                                    claude('m1', text('x' * 400)), *kept])
            with unittest.mock.patch.object(self.copy.sessions, 'FIND_WINDOW', window(kept)):
                book = self.copy.pages(path)
        self.assertEqual(pairs(book),
                         [(self.copy.CUT, 'After the cut.'), ('second question', 'Kept.')])

    def test_a_tail_inside_one_turn_still_gives_its_answer(self):
        kept = [claude('m1', text('Looking.')), claude('m2', text('Done.'))]
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [user('long task'),
                                    claude('m0', text('x' * 400)), *kept])
            with unittest.mock.patch.object(self.copy.sessions, 'FIND_WINDOW', window(kept)):
                book = self.copy.pages(path)
        self.assertEqual(pairs(book), [(self.copy.CUT, 'Done.')])
        self.assertEqual(book[0]['every']['text'], 'Looking.\n\nDone.')

    def test_w_shows_every_message_of_the_turn_in_its_order(self):
        """What Claude writes before a tool, between two tools and at the end,
        without the tool results and the thinking."""
        def ran(message, tool):
            return [claude(message, {'type': 'tool_use', 'id': tool, 'name': 'Bash',
                                     'input': {}}),
                    user([{'type': 'tool_result', 'tool_use_id': tool,
                           'content': 'out'}])]
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [
                user('fix it'),
                claude('m1', {'type': 'thinking', 'thinking': 'hmm'}),
                claude('m1', text('Looking.')), *ran('m1', 't1'),
                claude('m2', text('Between.')), *ran('m2', 't2'),
                claude('m3', text('Found')),
                claude('m3', text('it.')),
            ])
            book = self.copy.pages(path)
        self.assertEqual(book[0]['text'], 'Found\n\nit.')
        state, _ = self.press(book, 'w')
        page = self.copy.shown(book, state)
        self.assertEqual(page['text'], 'Looking.\n\nBetween.\n\nFound\n\nit.')
        self.assertEqual([block['message'] for block in page['blocks']], [0, 1, 2, 2])

    def session(self, *records, plan=None):
        """The pages of the session ONE, whose plan file holds that text."""
        room = tempfile.mkdtemp(prefix='herdr-plan-')
        self.addCleanup(shutil.rmtree, room)
        patch = unittest.mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': room})
        patch.start()
        self.addCleanup(patch.stop)
        path = os.path.join(room, 'projects', '-w-app', f'{ONE}.jsonl')
        self.file = os.path.join(room, 'plans', f'{ONE}-drafts', 'plan-for-review.md')
        for name in (path, self.file):
            os.makedirs(os.path.dirname(name))
        write_transcript(path, records)
        if plan is not None:
            pathlib.Path(self.file).write_text(plan)
        self.path = path
        return self.copy.pages(path)

    def kinds(self, book):
        return [(page['kind'], page['text']) for page in book]

    def test_the_picker_opens_on_the_plan_that_the_last_turn_wrote(self):
        """The cursor waits at its top, w changes nothing, and A copies it whole."""
        plan = '# Plan\n\nFirst:\n\n```sh\nmake\n```\n'
        book = self.session(user('hello'), claude('m1', text('Hello.')),
                            user('plan it'), wrote(plan), claude('m2', text('It is there.')),
                            plan=plan)
        self.assertEqual(self.kinds(book), [('answer', 'Hello.'), ('answer', 'It is there.'),
                                            ('plan', plan.rstrip())])
        state = self.copy.opened(book)
        self.assertEqual((state['page'], state['cursor'], book[2]['prompt']), (2, 0, 'plan it'))
        self.assertEqual(self.copy.heading(book, state), ' plan 3/3 · ← →')
        self.assertEqual(self.press(book, 'w')[0], state)
        state, done = self.press(book, 'A')
        self.assertEqual((done, self.copy.selection(state, book[2])),
                         ('copy', (plan.rstrip(), 'the whole plan')))
        self.assertEqual(self.copy.prepared('shell', self.press(book, 'a')[0], book[2]),
                         ('make', 'the sh block for a shell'))

    def test_a_plan_shows_before_claude_writes_a_message_in_its_turn(self):
        book = self.session(user('plan it'), wrote('# Plan'), plan='# Plan')
        self.assertEqual(self.kinds(book), [('plan', '# Plan')])

    def test_a_turn_after_the_plan_comes_after_it(self):
        """A comment of the plan pane is a prompt that a plugin sends."""
        for prompt, extra in (('Start the plan', {}),
                              ('On the plan: why?', {'origin': {'kind': 'plugin'}})):
            with self.subTest(prompt):
                book = self.session(user('plan it'), wrote('# Plan'),
                                    claude('m1', text('It is there.')),
                                    user(prompt, **extra), claude('m2', text('Done.')),
                                    plan='# Plan')
                self.assertEqual(self.kinds(book), [
                    ('answer', 'It is there.'), ('plan', '# Plan'), ('answer', 'Done.')])
                self.assertEqual(self.press(book, 'p')[0]['page'], 1)

    def test_a_revised_plan_comes_last_again_with_the_text_of_its_file(self):
        """The user can change the file too, and no record says so."""
        book = self.session(user('plan it'), wrote('# Plan\n\none'),
                            claude('m1', text('It is there.')),
                            user('two, not one'), edited('one', 'two'),
                            claude('m2', text('Changed.')), plan='# Plan\n\ntwo, and three')
        self.assertEqual(self.kinds(book), [
            ('answer', 'It is there.'), ('answer', 'Changed.'),
            ('plan', '# Plan\n\ntwo, and three')])

    def test_an_edit_that_failed_leaves_the_plan_in_its_turn(self):
        failed = ended('Error: no match', said='no match')
        book = self.session(user('plan it'), wrote('# Plan'), claude('m1', text('There.')),
                            user('change it'), failed, claude('m2', text('It failed.')),
                            plan='# Plan')
        self.assertEqual([kind for kind, _ in self.kinds(book)], ['answer', 'plan', 'answer'])

    def test_without_its_file_the_plan_comes_from_the_transcript(self):
        """An edit applies to the file that its result holds, else to the last
        text of that file. An edit that applies to neither leaves no plan to
        show."""
        for records, plan in (
                ([wrote('a b b')], 'a b b'),
                ([wrote('a b b'), edited('b', 'c')], 'a c b'),
                ([wrote('a b b'), edited('b', 'c', every=True)], 'a c c'),
                ([wrote('a b b'), edited('z', 'c', held='x z')], 'x c'),
                ([edited('z', 'c', held='x z')], 'x c'),
                ([edited('b', 'c')], None)):
            with self.subTest(plan):
                book = self.session(user('plan it'), *records, claude('m1', text('There.')))
                self.assertEqual(self.kinds(book)[1:], [('plan', plan)] if plan else [])
                if plan:
                    self.assertEqual(self.copy.heading(book, self.copy.opened(book)),
                                     ' plan 2/2 · ← → · from the transcript')

    def test_a_plan_file_that_links_out_of_the_plans_is_not_read(self):
        records = [user('plan it'), claude('m1', text('There.'))]
        self.session(*records)
        secret = os.path.join(os.path.dirname(os.path.dirname(self.path)), 'secret')
        pathlib.Path(secret).write_text('secret')
        os.symlink(secret, self.file)
        self.assertEqual(self.kinds(self.copy.pages(self.path)), [('answer', 'There.')])

    def test_a_plan_whose_turn_is_not_in_the_tail_comes_first(self):
        kept = [user('go on'), claude('m2', text('Done.'))]
        records = [user('plan it'), wrote('# Plan'), claude('m1', text('x' * 400)), *kept]
        self.session(*records, plan='# Plan')
        with unittest.mock.patch.object(self.copy.sessions, 'FIND_WINDOW', window(kept)):
            book = self.copy.pages(self.path)
        self.assertEqual(self.kinds(book), [('plan', '# Plan'), ('answer', 'Done.')])
        self.assertEqual(book[0]['prompt'], self.copy.UNPLACED)

    def test_the_file_of_another_session_is_not_the_plan(self):
        """A fork keeps the records of the session it leaves, and not its file."""
        book = self.session(user('plan it'), wrote('# Plan', sid=TWO),
                            claude('m1', text('There.')))
        self.assertEqual(book[1]['source'], 'from the transcript')
        book = self.session(user('write it'), user([], toolUseResult={
            'filePath': '/w/app/plan-for-review.md', 'content': 'notes'}),
                            claude('m1', text('Written.')))
        self.assertEqual(self.kinds(book), [('answer', 'Written.')])

    def test_the_plan_of_another_session_does_not_move_the_plan(self):
        """Even when the tail no longer holds the write of the plan."""
        other = [user('write theirs'), wrote('# Theirs', sid=TWO), claude('m2', text('Done.'))]
        long = 'x' * 400
        records = [user('plan it'), wrote('# Plan'), claude('m1', text(long)), *other]
        for plan, source in (('# Plan', ''), (None, 'from the transcript')):
            with self.subTest(source):
                book = self.session(*records, plan=plan)
                self.assertEqual(self.kinds(book), [
                    ('answer', long), ('plan', '# Plan'), ('answer', 'Done.')])
                self.assertEqual((book[1]['prompt'], book[1]['source']), ('plan it', source))
        self.session(*records, plan='# Plan')
        with unittest.mock.patch.object(self.copy.sessions, 'FIND_WINDOW', window(other)):
            book = self.copy.pages(self.path)
        self.assertEqual([(page['kind'], page['prompt']) for page in book], [
            ('plan', self.copy.UNPLACED), ('answer', 'write theirs')])

    def test_an_edit_applies_to_its_own_draft_and_to_no_other_plan(self):
        book = self.session(user('plan it'), wrote('# Draft\n\nstep one'),
                            wrote('# Theirs\n\nstep one', sid=TWO), submitted('# Mode\n\nstep one'),
                            edited('step one', 'step 1'))
        self.assertEqual(self.kinds(book), [('plan', '# Draft\n\nstep 1')])

    def test_the_plan_of_a_session_in_a_container_is_beside_its_projects(self):
        """The host has a plan file of the same session, which must not answer."""
        self.session(user('plan it'), wrote('# Written'), claude('m1', text('There.')),
                     plan='# In the container')
        container, theirs = os.environ['CLAUDE_CONFIG_DIR'], self.path
        self.session(plan='# On the host')
        config = os.path.join(os.environ['CLAUDE_CONFIG_DIR'], 'config')
        with unittest.mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': config}):
            sources = self.copy.sessions.sources_file()
            os.makedirs(os.path.dirname(sources))
            pathlib.Path(sources).write_text(f'{container}/projects/\n')
            book = self.copy.pages(theirs)
        self.assertEqual((book[1]['text'], book[1]['source']), ('# In the container', ''))

    def test_the_plan_of_plan_mode_is_the_one_of_its_last_call(self):
        book = self.session(user('plan it'), claude('m1', text('Reading.')), submitted('# One'),
                            user('no, two'), submitted('# Two'))
        self.assertEqual(self.kinds(book), [('answer', 'Reading.'), ('plan', '# Two')])
        self.assertEqual((book[1]['prompt'], book[1]['source']), ('no, two', ''))

    def test_a_rule_parts_two_messages_and_a_turn_of_one_has_none(self):
        """The rule is drawn and never copied: the whole turn copies as written."""
        book = self.turns(['Looking.', 'Found it.'], ['Only one.'])
        rows = self.copy.layout(book[0]['every'], 20)
        self.assertEqual([''.join(run for run, _ in row['runs']) for row in rows],
                         ['Looking.', '', '╌' * 20, '', 'Found it.'])
        self.assertEqual((rows[2]['block'], rows[2]['runs'][0][1]), (None, 'rule'))
        self.assertEqual(self.copy.layout(book[0], 20), self.copy.layout(
            self.book('Found it.')[0], 20))
        state, _ = self.press(book, 'p', 'w', 'A')
        self.assertEqual(self.copy.selection(state, self.copy.shown(book, state)),
                         ('Looking.\n\nFound it.', 'the whole answer'))
        single = book[1]['every']
        self.assertEqual(single['text'], 'Only one.')
        self.assertNotIn('rule', [style for row in self.copy.layout(single, 20)
                                  for _, style in row['runs']])

    def test_w_gathers_the_blocks_of_every_message_and_numbers_them_across(self):
        book = self.turns(['First:\n\n```sh\none\n```', 'Then:\n\n```sh\ntwo\n```'])
        state, _ = self.press(book, 'w', 'a')
        page = self.copy.shown(book, state)
        self.assertEqual(self.copy.prepared('claude', state, page),
                         ('!one\ntwo', '2 blocks for Claude'))
        steps, _ = self.copy.prepared('run', state, page)
        self.assertIn('# ---- step 2\ntwo\n',
                      self.copy.running.typed('/runs/d-1', steps))
        heads = [''.join(run for run, _ in row['runs']).split()[0]
                 for row in self.copy.layout(page, 30)
                 if any(style == 'head-number' for _, style in row['runs'])]
        self.assertEqual(heads, ['1', '2'])

    def test_w_keeps_the_turn_and_the_block_and_clears_the_marks(self):
        """The blocks of the last message end those of every message. A block
        of an earlier message sends the cursor to the first block of code."""
        book = self.turns(['a', 'b\n\n```sh\nls\n```'], ['c'])
        self.assertFalse(self.copy.opened(book)['every'])
        state, _ = self.press(book, 'p', ' ', 'w')
        self.assertEqual((state['page'], state['every'], state['cursor'], state['marked']),
                         (0, True, 2, frozenset()))
        state, _ = self.press(book, 'p', 'w', 'k', 'w')
        self.assertEqual((state['every'], state['cursor']), (False, 0))
        state, _ = self.press(book, 'p', 'w', 'g', 'w')
        self.assertEqual((state['every'], state['cursor']), (False, 1))
        state, _ = self.press(book, 'p', 'w', 'n', 'p')
        self.assertEqual((state['page'], state['every'], state['cursor']), (0, True, 2))

    def test_the_top_line_names_the_mode_and_the_help_its_key(self):
        book = self.turns(['a', 'b'], ['c'])
        self.assertEqual(self.copy.heading(book, self.copy.opened(book)),
                         ' answer 2/2 · ← →')
        self.assertEqual(self.copy.heading(book, self.press(book, 'p')[0]),
                         ' answer 1/2 · ← → · last of 2 messages, w for all')
        self.assertEqual(self.copy.heading(book, self.press(book, 'p', 'w')[0]),
                         ' answer 1/2 · ← → · every message (2), w for the last')
        self.assertIn('w', [keys for keys, _ in self.copy.helped(self.copy.LETTERS)])

    def test_tab_goes_from_code_to_code_and_stops_at_the_last(self):
        book = self.book('a\n\n```sh\none\n```\n\nb\n\n```sh\ntwo\n```\n\nc')
        self.assertEqual(self.press(book)[0]['cursor'], 1)
        self.assertEqual(self.press(book, '\t', '\t')[0]['cursor'], 3)
        self.assertEqual(self.press(book, '\t', 'KEY_BTAB')[0]['cursor'], 1)
        self.assertEqual(self.press(book, 'G', 'j')[0]['cursor'], 4)

    def test_blocks_of_code_alone_are_copied_to_be_run(self):
        book = self.book('a\n\n```sh\none\n```\n\nb\n\n```sh\ntwo\n```')
        state, done = self.press(book, ' ', '\t', ' ', '\n')
        self.assertEqual(done, 'copy')
        self.assertEqual(self.copy.selection(state, book[0]), ('one\ntwo', '2 blocks'))

    def test_prose_in_the_selection_keeps_the_markdown_of_every_block(self):
        book = self.book('Run:\n\n```sh\none\n```\n\nDone.')
        state, _ = self.press(book, ' ', 'k', ' ')
        self.assertEqual(self.copy.selection(state, book[0]),
                         ('Run:\n\n```sh\none\n```', '2 blocks'))

    def test_a_marks_every_block_and_a_mark_can_then_be_taken_off(self):
        book = self.book('Run:\n\n```sh\none\n```\n\nThen check.')
        state, _ = self.press(book, 'a')
        text, what = self.copy.selection(state, book[0])
        self.assertEqual(text, book[0]['text'])
        self.assertEqual(self.copy.said(what, text), 'copied the whole answer, 7 lines')
        state, _ = self.press(book, 'a', ' ')
        self.assertEqual(self.copy.selection(state, book[0]),
                         ('Run:\n\nThen check.', '2 blocks'))
        self.assertEqual(self.press(book, 'a', 'a')[0]['marked'], frozenset())

    def test_c_marks_every_block_of_code_until_all_are_marked(self):
        """The marks of prose stay as they are, whatever c does."""
        book = self.book('Run:\n\n```sh\none\n```\n\nThen:\n\n```sh\ntwo\n```')
        self.assertEqual(self.press(book, 'c')[0]['marked'], {1, 3})
        self.assertEqual(self.press(book, ' ', 'c')[0]['marked'], {1, 3})
        self.assertEqual(self.press(book, 'c', 'c')[0]['marked'], set())
        self.assertEqual(self.press(book, 'k', ' ', 'c')[0]['marked'], {0, 1, 3})
        self.assertEqual(self.press(book, 'k', ' ', 'c', 'c')[0]['marked'], {0})

    def test_a_then_c_leaves_the_prose_and_space_drops_one_block(self):
        book = self.book('Run:\n\n```sh\none\n```\n\nThen:\n\n```sh\ntwo\n```')
        state, _ = self.press(book, 'a', 'c')
        self.assertEqual(self.copy.selection(state, book[0]), ('Run:\n\nThen:', '2 blocks'))
        state, _ = self.press(book, 'c', ' ')
        self.assertEqual(self.copy.selection(state, book[0]), ('two', 'the sh block'))

    def test_c_in_the_w_mode_marks_the_code_of_every_message(self):
        book = self.turns(['```sh\none\n```\n\nThen:', '```sh\ntwo\n```'])
        state, _ = self.press(book, 'w', 'c')
        self.assertEqual(state['marked'], {0, 2})
        self.assertEqual(self.copy.prepared('shell', state, book[0]['every']),
                         ('one\ntwo', '2 blocks for a shell'))

    def test_shift_a_copies_the_whole_answer_at_once(self):
        book = self.book('Run:\n\n```sh\none\n```')
        state, done = self.press(book, 'A')
        self.assertEqual(done, 'copy')
        self.assertEqual(self.copy.selection(state, book[0]),
                         (book[0]['text'], 'the whole answer'))

    def test_another_answer_starts_with_no_mark_and_the_ends_hold(self):
        book = self.book('one', 'two')
        state, _ = self.press(book, ' ', 'p', 'p')
        self.assertEqual((state['page'], state['marked']), (0, frozenset()))
        state, done = self.press(book, 'n', 'q')
        self.assertEqual((state['page'], done), (1, 'quit'))

    def test_a_list_item_wraps_under_its_text_without_the_marks(self):
        page = self.book('- a `command` and **a word** that make this item wrap twice')[0]
        rows = [''.join(run for run, _ in row['runs'])
                for row in self.copy.layout(page, 20)]
        self.assertEqual(rows[0], '- a command and a')
        self.assertTrue(all(row.startswith('  ') for row in rows[1:]), rows)
        self.assertTrue(all(len(row) <= 20 for row in rows), rows)

    def test_a_code_line_wider_than_the_pane_is_cut_and_kept_whole(self):
        line = 'printf "%s\\n" one two three four five six seven'
        page = self.book(f'```sh\n{line}\n```')[0]
        rows = [''.join(run for run, _ in row['runs'])
                for row in self.copy.layout(page, 24)]
        self.assertEqual(''.join(row[1:-1] for row in rows[1:]).rstrip(), line)
        self.assertTrue(all(len(row) == 24 for row in rows), rows)

    def test_the_view_follows_the_cursor_and_shows_a_tall_block_from_its_top(self):
        rows = [{'block': 0}] * 5 + [{'block': None}] + [{'block': 1}] * 10
        state = {'cursor': 1, 'top': 0, 'follow': True}
        self.assertEqual(self.copy.view(rows, state, 6), 6)
        self.assertEqual(self.copy.view(rows, dict(state, cursor=0, top=6), 6), 0)
        self.assertEqual(self.copy.view(rows, dict(state, top=99, follow=False), 6), 10)

    def test_a_block_in_a_language_unknown_keeps_one_colour(self):
        self.assertEqual(self.copy.highlight('x = 1', 'nosuchlanguage'),
                         [[('x = 1', 'code')]])
        self.assertEqual(self.copy.highlight('x = 1', ''), [[('x = 1', 'code')]])

    @unittest.skipUnless(importlib.util.find_spec('pygments'), 'no Pygments')
    def test_pygments_colours_a_shell_block(self):
        styles = {style for line in self.copy.highlight('# done\necho "$HOME"', 'sh')
                  for _, style in line}
        self.assertTrue({'builtin', 'string', 'comment'} <= styles, styles)

    def test_a_command_shows_as_it_was_typed(self):
        prompt = self.copy._prompt(
            '<command-message>review</command-message>\n'
            '<command-name>/review</command-name>\n'
            '<command-args>the last commit</command-args>')
        self.assertEqual(prompt, '/review the last commit')
        self.assertEqual(self.copy._prompt([text('look'), {'type': 'image'}]),
                         'look\n[image]')

    def test_a_shell_command_is_the_prompt_and_its_output_is_not(self):
        """Claude answers a ! command once its output is recorded after it."""
        with tempfile.TemporaryDirectory() as room:
            path = os.path.join(room, 'session.jsonl')
            write_transcript(path, [
                user('<bash-input>cd /tmp\npwd</bash-input>'),
                user('<bash-stdout>/tmp</bash-stdout><bash-stderr></bash-stderr>'),
                claude('m1', text('It passes.')),
            ])
            book = self.copy.pages(path)
        self.assertEqual(pairs(book), [('! cd /tmp\npwd', 'It passes.')])

    def test_code_in_bold_loses_its_backticks(self):
        self.assertEqual(self.copy.spans('**T1, the `!` mark** and more'),
                         [('T1, the ', 'bold'), ('!', 'inline'), (' mark', 'bold'),
                          (' and more', 'text')])

    def test_a_long_prompt_is_cut_on_its_own_ground(self):
        rows = [''.join(run for run, _ in row)
                for row in self.copy.asked('one\ntwo\nthree\nfour', 20, 3)]
        self.assertEqual([row.rstrip() for row in rows],
                         ['❯ one', '  two', '  … 2 more lines'])
        self.assertTrue(all(len(row) == 20 for row in rows), rows)

    def test_a_key_that_closes_the_help_does_nothing_else(self):
        book = self.book('one')
        state, done = self.press(book, '?')
        self.assertTrue(state['help'])
        state, done = self.press(book, '?', 'q')
        self.assertEqual((state['help'], done), (False, None))

    def test_the_cursor_a_mark_and_both_have_colours_of_their_own(self):
        self.assertEqual(self.copy.tint('head', True, False), 'head-cursor')
        self.assertEqual(self.copy.tint('head', False, True), 'head-mark')
        self.assertEqual(self.copy.tint('head', True, True), 'head-both')
        self.assertEqual(self.copy.tint('text', True, True), 'text-cursor')
        self.assertEqual(self.copy.tint('code', True, True), 'code')

    def ran(self, done, answer, *keys):
        book = self.book(answer)
        state, _ = self.press(book, *keys)
        return self.copy.prepared(done, state, book[0])[0]

    def test_bang_and_dollar_are_the_keys_of_claude_and_of_a_shell(self):
        book = self.book('```sh\nls\n```')
        self.assertEqual(self.press(book, '!')[1], 'claude')
        self.assertEqual(self.press(book, '$')[1], 'shell')

    def test_a_block_with_its_bang_keeps_one_for_claude_and_none_for_a_shell(self):
        answer = '```sh\n!echo T1\n```'
        self.assertEqual(self.ran('claude', answer), '!echo T1')
        self.assertEqual(self.ran('shell', answer), 'echo T1')
        self.assertEqual(self.ran('copy', answer), '!echo T1')

    def test_blocks_for_claude_take_one_bang_in_front_and_no_other(self):
        """Whichever block carries a bang, with or without a language."""
        for first, second in (('echo a', 'echo b'), ('!echo a', '!echo b'),
                              ('echo a', '!echo b'), ('!echo a', 'echo b')):
            answer = f'```sh\n{first}\n```\n\n```\n{second}\n```'
            self.assertEqual(self.ran('claude', answer, ' ', '\t', ' '),
                             '!echo a\necho b', answer)
            self.assertEqual(self.ran('shell', answer, ' ', '\t', ' '),
                             'echo a\necho b', answer)

    def test_each_line_of_a_block_loses_its_bang(self):
        answer = '```sh\n!echo 1\n!echo 2\n```'
        self.assertEqual(self.ran('claude', answer), '!echo 1\necho 2')
        self.assertEqual(self.ran('shell', answer), 'echo 1\necho 2')

    def test_a_bang_and_its_space_are_the_mark_of_claude(self):
        """Claude writes "! git status" far more often than "!git status"."""
        answer = '```sh\n! git status\n```\n\n```sh\n!  ls\n```'
        self.assertEqual(self.ran('claude', answer, ' ', '\t', ' '), '!git status\nls')
        self.assertEqual(self.ran('shell', answer, ' ', '\t', ' '), 'git status\nls')

    def test_a_bang_inside_a_line_stays(self):
        answer = '```sh\n[ 1 != 2 ] && echo d\n```'
        self.assertEqual(self.ran('claude', answer), '![ 1 != 2 ] && echo d')
        self.assertEqual(self.ran('shell', answer), '[ 1 != 2 ] && echo d')

    def test_a_block_in_a_list_item_runs_without_its_indent(self):
        answer = '1. Run:\n   ```sh\n   !echo T9\n   ```'
        self.assertEqual(self.ran('claude', answer), '!echo T9')

    def test_claude_refuses_code_that_is_not_shell(self):
        answer = '```python\nprint("T10")\n```'
        with self.assertRaises(self.copy.Refused):
            self.ran('claude', answer)
        self.assertEqual(self.ran('shell', answer), 'print("T10")')

    def test_claude_leaves_out_a_block_that_is_not_shell_and_says_so(self):
        answer = '```sh\nls\n```\n\n```python\nprint(1)\n```\n\n```bash\npwd\n```'
        book = self.book(answer)
        state, _ = self.press(book, 'a')
        self.assertEqual(self.copy.prepared('claude', state, book[0]),
                         ('!ls\npwd', '2 blocks for Claude, 1 python block left out'))
        self.assertEqual(self.copy.prepared('shell', state, book[0])[0],
                         'ls\nprint(1)\npwd')

    def test_star_runs_each_shell_block_as_a_step_of_its_own(self):
        answer = ('```sh\n!echo a\necho b\n```\n\n```python\nprint(1)\n```\n\n'
                  '```bash\npwd\n```')
        book = self.book(answer)
        state, done = self.press(book, 'a', '*')
        self.assertEqual(done, 'run')
        self.assertEqual(self.copy.prepared('run', state, book[0]),
                         (['echo a\necho b', 'pwd'],
                          '2 blocks in the free shell, 1 python block left out'))

    def test_a_run_refuses_code_that_is_not_shell(self):
        with self.assertRaisesRegex(self.copy.Refused, '^a shell runs shell code, not python'):
            self.ran('run', '```python\nprint(1)\n```')

    def test_the_prose_stays_out_and_prose_alone_copies_nothing_to_run(self):
        answer = 'Run:\n\n```sh\nls\n```\n\nThen:\n\n```sh\npwd\n```'
        self.assertEqual(self.ran('claude', answer, 'a'), '!ls\npwd')
        with self.assertRaises(self.copy.Refused):
            self.ran('shell', answer, 'k')

    def test_a_command_for_claude_goes_in_its_empty_box_without_an_enter(self):
        """The paste markers keep a newline from sending the first command."""
        agent = {'pane_id': 'w2:p1', 'agent_status': 'idle'}
        with stub_log() as log:
            self.assertIsNone(self.copy.place(agent, '!echo a\necho b'))
            asked = pathlib.Path(log).read_text()
        self.assertIn('pane.send_text w2:p1 \033[200~!echo a\necho b\033[201~', asked)
        self.assertIn('pane.focus w2:p1', asked)
        self.assertNotIn('agent.prompt', asked)

    def test_a_command_for_claude_loses_its_control_characters(self):
        """An end marker in the text would close the paste before its last line."""
        agent = {'pane_id': 'w2:p1', 'agent_status': 'idle'}
        with stub_log() as log:
            self.copy.place(agent, '!cat log\n\033[201~\necho sent\r\n\tdone\x07\x9b')
            asked = pathlib.Path(log).read_text()
        self.assertIn('pane.send_text w2:p1 '
                      '\033[200~!cat log\n[201~\necho sent\n\tdone\033[201~', asked)

    def test_a_box_out_of_sight_takes_no_command(self):
        """The working agent of the fixture shows no screen, so no box."""
        with stub_log() as log:
            why = self.copy.place({'pane_id': 'w1:p1'}, '!ls')
            asked = pathlib.Path(log).read_text()
        self.assertEqual(why, 'the prompt box is not on screen')
        self.assertNotIn('send_text', asked)

    def test_a_box_scrolled_away_is_not_on_screen_though_sent_messages_are(self):
        """A screen may mix two themes of Claude Code: a message keeps the
        background that it was drawn with."""
        agent = {'pane_id': 'w2:p1', 'agent_status': 'idle'}
        screens = sys.modules['server'].WORLD['screens']
        scrolled = prompt_box('sent') + '\n' + prompt_box('sent in the light theme')
        with unittest.mock.patch.dict(screens, {'w2:p1': scrolled}), stub_log() as log:
            self.assertEqual(self.copy.place(agent, '!ls'), 'the prompt box is not on screen')
            self.assertNotIn('send_text', pathlib.Path(log).read_text())

    def test_a_command_for_claude_replaces_a_suggestion_and_not_a_typed_line(self):
        """A paste dismisses the suggestion, as typing does."""
        agent = {'pane_id': 'w2:p1', 'agent_status': 'idle'}
        screens = sys.modules['server'].WORLD['screens']
        for state, why in (('suggestion', None),
                           ('typed', 'the prompt box already holds a line'),
                           ('shell mode', 'the prompt box is in shell mode')):
            with self.subTest(state=state), \
                    unittest.mock.patch.dict(screens, {'w2:p1': prompt_box(state)}), \
                    stub_log() as log:
                self.assertEqual(self.copy.place(agent, '!ls'), why)
                self.assertEqual('pane.send_text w2:p1' in pathlib.Path(log).read_text(),
                                 why is None)

    def test_a_line_that_opens_on_a_bang_holds_the_box_with_no_shell_mode(self):
        """A ! typed after the first character, then moved to the start, stays
        in prompt mode."""
        agent = {'pane_id': 'w2:p1', 'agent_status': 'idle'}
        screens = sys.modules['server'].WORLD['screens']
        with unittest.mock.patch.dict(screens, {'w2:p1': '\u276f\u00a0!b'}):
            self.assertEqual(self.copy.place(agent, '!ls'),
                             'the prompt box already holds a line')

    def test_a_run_goes_to_the_free_shell_of_the_tab_without_an_enter(self):
        """The shell shows the blocks that the Enter of the user will run, and
        an end marker in a block cannot close the paste early."""
        agent = {'pane_id': 'w2:p1', 'tab_id': 'w2:t1'}
        with stub_log() as log, contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.copy.launch(agent, ['make\033[201~'], 'the sh block'), 0)
            asked = pathlib.Path(log).read_text()
        run = said.getvalue().strip().rpartition(' start the run in ')[2]
        self.assertTrue(os.path.isfile(os.path.join(run, 'run')), said.getvalue())
        self.assertIn(f"pane.send_text w2:p2 \033[200~sh {shlex.quote(run + '/run')} "
                      "<<'END_OF_STEPS'\n# ---- step 1\nmake[201~\nEND_OF_STEPS\033[201~",
                      asked)
        self.assertNotIn('send_input', asked)
        self.assertIn('pane.focus w2:p2', asked)

    def test_a_run_waits_for_a_shell_at_its_prompt(self):
        """The shell of the first tab is running make."""
        agent = {'pane_id': 'w1:p1', 'tab_id': 'w1:t1'}
        with stub_log() as log, contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(self.copy.launch(agent, ['ls'], 'the sh block'), 1)
            asked = pathlib.Path(log).read_text()
        self.assertEqual(said.getvalue(),
                         'open a shell in this tab, or wait for its command to end\n')
        self.assertNotIn('send_input', asked)

    def test_v_takes_the_code_that_dollar_takes(self):
        answer = 'Run:\n\n```sh\n!echo a\n```\n\n```python\nprint(1)\n```'
        book = self.book(answer)
        state, done = self.press(book, 'a', 'v')
        self.assertEqual(done, 'paste')
        self.assertEqual(self.copy.prepared('paste', state, book[0]),
                         ('echo a\nprint(1)', '2 blocks'))

    def paste(self, shell):
        """v from the agent w3:p1, with that shell beside it, standing in it:
        the status, what the picker said, what Herdr was asked, and what the
        state directory holds after. The class Running says what each shell
        of the world runs."""
        agent = {'pane_id': 'w3:p1', 'tab_id': 'w3:t1', 'agent': 'claude'}
        panes = [agent, {'pane_id': shell, 'tab_id': 'w3:t1'}]
        room = tempfile.mkdtemp(prefix='herdr-paste-')
        self.addCleanup(shutil.rmtree, room)
        with unittest.mock.patch.object(self.copy.api, 'panes', return_value=panes), \
                unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': room,
                                                      'HERDR_PANE_ID': shell}), \
                stub_log() as log, contextlib.redirect_stdout(io.StringIO()) as said:
            status = self.copy.paste(agent, 'make\033[201~\nls', '2 blocks')
            asked = pathlib.Path(log).read_text()
        return status, said.getvalue(), asked, os.listdir(room)

    def test_v_types_the_code_into_the_free_shell_with_no_enter_and_no_run(self):
        status, said, asked, written = self.paste('w2:p2')
        self.assertEqual((status, said), (0, 'press Enter in pane w2:p2 (bash) to run 2 blocks\n'))
        self.assertIn('pane.send_text w2:p2 \033[200~make[201~\nls\033[201~', asked)
        self.assertIn('pane.focus w2:p2', asked)
        self.assertNotIn('send_input', asked)
        self.assertEqual(written, [])

    def test_v_refuses_a_busy_shell_and_a_line_being_typed(self):
        """w1:p2 runs make, and w3:p5 holds a line after its prompt."""
        for shell, why in (('w1:p2', 'open a shell in this tab, or wait for its command to end'),
                           ('w3:p5', 'clear the line of pane w3:p5 (zsh) first: it does not '
                                     + 'end on a prompt')):
            status, said, asked, _ = self.paste(shell)
            self.assertEqual((status, said), (1, why + '\n'))
            self.assertNotIn('send_text', asked)

    def test_v_types_into_fish_which_holds_a_paste_until_the_enter(self):
        status, said, asked, _ = self.paste('w3:p8')
        self.assertEqual((status, said), (0, 'press Enter in pane w3:p8 (fish) to run 2 blocks\n'))
        self.assertIn('pane.send_text w3:p8 \033[200~make[201~\nls\033[201~', asked)

    def test_v_refuses_a_shell_that_runs_each_line_of_a_paste(self):
        """dash reads the paste markers as text, and each newline as an Enter."""
        status, said, asked, _ = self.paste('w3:p9')
        self.assertEqual((status, said), (1, 'open bash, zsh or fish in this tab: dash would '
                                             + 'run each line of the code as it arrives\n'))
        self.assertNotIn('send_text', asked)

    def test_the_copy_goes_to_the_terminal_as_an_osc_52_sequence(self):
        """Herdr catches the sequence and writes the clipboard."""
        terminal = io.StringIO()
        self.copy.clip('make -j8\n  ls', terminal)
        self.assertEqual(terminal.getvalue(),
                         '\033]52;c;bWFrZSAtajgKICBscw==\a')

    def toast(self, refused=False, reply=None):
        """A line said with that reply of Herdr to its toast: how the popup was
        held, and what the log of the picker holds after."""
        room = tempfile.mkdtemp(prefix='herdr-toast-')
        self.addCleanup(shutil.rmtree, room)
        answer = {} if reply is None else {'notification.show': lambda p: reply}
        with unittest.mock.patch.dict(sys.modules['server'].WRITES, answer), \
                unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': room}), \
                unittest.mock.patch.object(self.copy, 'hold') as hold, \
                contextlib.redirect_stdout(io.StringIO()):
            self.copy.say('copied 1 block, 1 line', refused=refused)
        log = pathlib.Path(room, 'herdr-claude-copy', 'picker.log')
        return hold.call_args_list, log.read_text() if log.exists() else None

    def test_a_toast_shown_holds_nothing_and_logs_nothing(self):
        self.assertEqual(self.toast(), ([], None))

    def test_a_toast_not_shown_keeps_the_line_and_logs_why(self):
        """A refusal waits for a key, and a line of a key that went waits a
        second at most."""
        hidden = {'type': 'notification_show', 'shown': False, 'reason': 'disabled'}
        for refused, wait in ((True, None), (False, 1)):
            with self.subTest(refused=refused):
                held, log = self.toast(refused, hidden)
                self.assertEqual(held, [unittest.mock.call(wait)])
                self.assertRegex(log, r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d disabled: '
                                      r'copied 1 block, 1 line\n$')

    def test_a_toast_refused_logs_the_code_of_herdr(self):
        errors = sys.modules['server'].ERRORS
        with unittest.mock.patch.dict(errors, {'notification.show': 'method_not_found'}):
            held, log = self.toast()
        self.assertEqual(held, [unittest.mock.call(1)])
        self.assertIn(' refused: method_not_found: copied 1 block, 1 line', log)

    def test_with_no_toast_a_refusal_waits_for_a_key_and_a_run_typed_a_second(self):
        """The shell of the first tab is running make, and the second tab has a
        free shell."""
        hidden = {'notification.show': lambda p: {'type': 'notification_show',
                                                  'shown': False, 'reason': 'disabled'}}
        room = tempfile.mkdtemp(prefix='herdr-toast-')
        self.addCleanup(shutil.rmtree, room)
        for tab, status, wait in (('w1', 1, None), ('w2', 0, 1)):
            agent = {'pane_id': f'{tab}:p1', 'tab_id': f'{tab}:t1'}
            with self.subTest(tab), \
                    unittest.mock.patch.dict(sys.modules['server'].WRITES, hidden), \
                    unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': room}), \
                    unittest.mock.patch.object(self.copy, 'hold') as hold, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.copy.launch(agent, ['ls'], 'the sh block'), status)
                self.assertEqual(hold.call_args_list, [unittest.mock.call(wait)])

    def test_a_toast_with_no_reply_was_not_shown(self):
        held, log = self.toast(reply={})
        self.assertEqual(held, [unittest.mock.call(1)])
        self.assertIn(' no reply: copied 1 block, 1 line', log)

    def test_the_popup_holds_until_a_key_or_for_its_time(self):
        """The terminal gets its mode back after the wait."""
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        with open(slave) as terminal, \
                unittest.mock.patch.object(sys, 'stdin', terminal), \
                unittest.mock.patch.object(sys, 'stdout', terminal):
            mode = termios.tcgetattr(slave)
            start = time.monotonic()
            self.copy.hold(0.1)
            self.assertGreaterEqual(time.monotonic() - start, 0.1)
            threading.Timer(0.05, os.write, (master, b'q')).start()
            start = time.monotonic()
            self.copy.hold(5)
            self.assertLess(time.monotonic() - start, 2)
            self.assertEqual(termios.tcgetattr(slave), mode)


class PromptBox(unittest.TestCase):
    """What the screen of an agent says about the box one types in, and which
    agent a key typed for."""

    def setUp(self):
        import prompting
        self.prompting = importlib.reload(prompting)

    def screen(self, box):
        """A screen with a message already sent above the box, as Claude draws
        it: both carry the same mark, and only the lowest is the box."""
        rule = '\u2500' * 40
        return f'\u276f a message of yours\n\n{rule}\n{box}\n{rule}\n'

    def test_a_box_out_of_sight_is_told_from_an_empty_one(self):
        """A command is pasted only into a box seen, and an empty one."""
        self.assertIsNone(self.prompting.box('\u25cf a call\n  \u23bf its answer\n'))
        self.assertEqual(self.prompting.box(self.screen('\u276f')), ('❯', ''))
        self.assertEqual(self.prompting.box(self.screen('\u276f half a question')),
                         ('\u276f', 'half a question'))

    def test_a_suggestion_in_the_box_is_no_line(self):
        """Claude Code draws its suggestion dim, and draws a typed line or a
        paste with no dim."""
        box = self.prompting.box
        self.assertEqual(box(prompt_box('suggestion')), ('❯', ''))
        self.assertEqual(box(prompt_box('typed')), ('❯', 'hello'))
        self.assertEqual(box(prompt_box('pasted')), ('❯', '[Pasted text #16 +10 lines]'))

    def test_a_message_sent_on_a_background_is_no_box(self):
        """Claude draws a message already sent on a background, in every theme
        of Claude Code, so a screen scrolled up past the box shows no box."""
        box = self.prompting.box
        for sent in ('sent', 'sent in the light theme'):
            with self.subTest(sent):
                self.assertIsNone(box(prompt_box(sent)))
                self.assertEqual(box(prompt_box(sent) + '\n' + prompt_box('typed')),
                                 ('❯', 'hello'))

    def test_a_box_in_shell_mode_opens_on_the_mark_of_that_mode(self):
        """The color of the ! changes with the theme, and the footer opens on a
        ! too, with a plain space after it. A line in prompt mode may open on a
        ! of its own: the mark of the box tells the mode, not the line."""
        box = self.prompting.box
        for shell in ('shell mode', 'shell mode in the light theme'):
            with self.subTest(shell):
                self.assertEqual(box(prompt_box('sent') + '\n' + prompt_box(shell)), ('!', 'ls'))
        self.assertEqual(box('\033[38;2;253;93;177m!\u00a0 \033[0m'), ('!', ''))
        self.assertIsNone(box('  \033[38;2;253;93;177m! for shell mode\033[0m'))
        self.assertEqual(box('\u276f\u00a0!b'), ('❯', '!b'))

    def test_a_background_lasts_until_a_reset(self):
        """The 48 among the values of a color is no background."""
        box = self.prompting.box
        self.assertIsNone(box('\033[44m❯ sent\033[0m'))
        self.assertIsNone(box('\033[100m❯ sent'))
        self.assertIsNone(box('\033[48;5;236m❯ sent'))
        self.assertEqual(box('\033[48;2;55;55;55m\033[49m❯ typed'), ('❯', 'typed'))
        self.assertEqual(box('\033[48;2;55;55;55m\033[0m❯ typed'), ('❯', 'typed'))
        self.assertEqual(box('\033[38;2;48;48;48m❯ typed'), ('❯', 'typed'))

    def test_only_the_dim_characters_of_the_box_are_no_line(self):
        """A dim tail leaves the line typed before it, and the 2 of a true color
        is no dim."""
        box = self.prompting.box
        self.assertEqual(box('\u276f hello \033[2mworld\033[0m'), ('❯', 'hello'))
        self.assertEqual(box('\u276f \033[38;2;153;153;153mhello\033[0m'), ('❯', 'hello'))
        self.assertEqual(box('\u276f \033[2ma\033[22mb\033[0m'), ('❯', 'b'))
        self.assertEqual(box('\u276f \033[1;2mbold and dim\033[m'), ('❯', ''))
        self.assertEqual(box('\033[2m\u276f a suggestion\033[0m'), ('❯', ''))

    def test_a_popup_stands_in_the_pane_under_it(self):
        context = {'HERDR_PANE_ID': 'w1:p9',
                   'HERDR_PLUGIN_CONTEXT_JSON': '{"focused_pane_id": "w2:p1"}'}
        with unittest.mock.patch.dict(os.environ, context):
            self.assertEqual(self.prompting.standing(), 'w2:p1')
        with unittest.mock.patch.dict(os.environ, dict(context,
                                      HERDR_PLUGIN_CONTEXT_JSON='not json')):
            self.assertEqual(self.prompting.standing(), 'w1:p9')

    TAB = ({'pane_id': 'p1', 'tab_id': 't', 'agent': 'claude'},
           {'pane_id': 'p2', 'tab_id': 't', 'agent': 'claude'},
           {'pane_id': 'p3', 'tab_id': 't'})

    def test_a_tab_with_two_agents_names_the_one_you_stand_in(self):
        self.assertEqual(self.prompting.target(self.TAB, 'p2')['pane_id'], 'p2')

    def test_a_tab_with_two_agents_names_none_from_a_shell(self):
        """Either could be meant, and a line typed in the other is lost."""
        self.assertIsNone(self.prompting.target(self.TAB, 'p3'))


def enter(text, room, stdout=subprocess.PIPE):
    """The Enter of the user, in a session with no terminal, so that no step
    takes the terminal of the suite as its input.

    $SHELL names a program that runs nothing, as a pane may inherit the $SHELL
    of another shell: a step runs in the shell of the pane.
    """
    return subprocess.run(text + '\n', shell=True, check=False, cwd=room,
                          stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
                          encoding='utf-8', timeout=30,
                          env=dict(os.environ, SHELL='/bin/false'), start_new_session=True)


class Running(unittest.TestCase):
    """Which shell a run goes to, what it types there, and what it records.

    The waiter of a run is a program that does nothing, and the class Waking
    runs the real one.
    """

    def setUp(self):
        self.room = tempfile.mkdtemp(prefix='herdr-run-')
        self.addCleanup(shutil.rmtree, self.room)
        patch = unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': self.room})
        patch.start()
        self.addCleanup(patch.stop)
        import running
        self.running = running
        waiter = unittest.mock.patch.object(running, 'WAITER', ('true',))
        waiter.start()
        self.addCleanup(waiter.stop)

    def free(self, *shells, standing=None, tab='w3:t1', heredoc=True):
        """The free shell among these panes, in a tab beside the agent w3:p1.

        In the world, bash in w3:p2 and zsh in w3:p7 are at their prompt.
        zsh in w3:p5 and bash in w3:p11 are at their prompt too, each with a
        line that the user is typing. w3:p8 runs fish, w3:p9 dash, and w3:p10
        a shell named sh. w3:p3 runs cargo, w3:p4 a shell in a container, and
        w3:p6 a panel.
        """
        agent = {'pane_id': 'w3:p1', 'tab_id': 'w3:t1', 'agent': 'claude'}
        panes = [agent, *({'pane_id': shell, 'tab_id': tab} for shell in shells)]
        return self.running.free_shell(panes, agent, standing, heredoc)[0]['pane_id']

    def test_a_shell_is_free_when_it_has_the_terminal_back(self):
        """A server that reports no process gives no free shell."""
        at = self.running.at_prompt
        self.assertTrue(at({'shell_pid': 7, 'foreground_process_group_id': 7}))
        self.assertFalse(at({'shell_pid': 7, 'foreground_process_group_id': 9}))
        self.assertFalse(at({}))

    def test_the_run_goes_to_the_shell_at_its_prompt(self):
        self.assertEqual(self.free('w3:p2', 'w3:p3', 'w3:p4', 'w3:p6'), 'w3:p2')

    def test_a_busy_shell_a_container_and_a_panel_take_no_run(self):
        with self.assertRaisesRegex(self.running.NoRun, '^open a shell in this tab'):
            self.free('w3:p3', 'w3:p4', 'w3:p6')

    def test_a_free_shell_of_another_tab_takes_no_run(self):
        with self.assertRaisesRegex(self.running.NoRun, '^open a shell in this tab'):
            self.free('w3:p2', tab='w3:t2')

    def test_of_two_free_shells_the_run_takes_the_one_you_stand_in_else_the_first(self):
        self.assertEqual(self.free('w3:p2', 'w3:p7'), 'w3:p2')
        self.assertEqual(self.free('w3:p2', 'w3:p7', standing='w3:p7'), 'w3:p7')

    def test_a_shell_with_a_line_typed_takes_no_run_and_is_named(self):
        with self.assertRaisesRegex(self.running.NoRun,
                                    r'^clear the line of pane w3:p5 \(zsh\) first: it does '
                                    'not end on a prompt$'):
            self.free('w3:p5')

    def test_the_run_skips_a_shell_with_a_line_typed_for_the_next_free_one(self):
        self.assertEqual(self.free('w3:p5', 'w3:p3', 'w3:p2'), 'w3:p2')

    def test_the_shell_you_stand_in_is_never_skipped(self):
        """A line typed there refuses the run, though another shell is free."""
        with self.assertRaisesRegex(self.running.NoRun, r'^clear the line of pane w3:p5 '):
            self.free('w3:p2', 'w3:p5', standing='w3:p5')

    def test_of_two_shells_with_a_line_typed_the_refusal_names_the_first(self):
        for shells, first in ((('w3:p5', 'w3:p11'), r'w3:p5 \(zsh\)'),
                              (('w3:p11', 'w3:p5'), r'w3:p11 \(bash\)')):
            with self.subTest(first), self.assertRaisesRegex(
                    self.running.NoRun, f'^clear the line of pane {first} first'):
                self.free(*shells)

    def test_a_line_typed_is_named_before_a_next_shell_that_cannot_take_the_code(self):
        """Clearing the line lets the code go, where the next shell refuses it:
        dash for v, fish and sh for a run."""
        for shells, heredoc in ((('w3:p11', 'w3:p9'), False), (('w3:p11', 'w3:p8'), True),
                                (('w3:p11', 'w3:p10'), True)):
            with self.subTest(shells), self.assertRaisesRegex(
                    self.running.NoRun, r'^clear the line of pane w3:p11 \(bash\) first'):
                self.free(*shells, heredoc=heredoc)

    def test_a_shell_that_reads_no_heredoc_takes_no_run(self):
        with self.assertRaisesRegex(self.running.NoRun,
                                    '^open bash or zsh in this tab: .* which fish '):
            self.free('w3:p8')

    def test_a_shell_that_reads_no_bracketed_paste_takes_no_run(self):
        """dash takes the paste markers as text, and keeps the heredoc open on
        the line that should close it. A shell named sh may be dash."""
        for shell, name in (('w3:p9', 'dash'), ('w3:p10', 'sh')):
            with self.subTest(name), self.assertRaisesRegex(
                    self.running.NoRun, f'^open bash or zsh in this tab: {name} may read no '
                                        'bracketed paste, and the run would not start$'):
                self.free(shell)

    def test_a_line_is_empty_when_it_ends_on_a_prompt(self):
        for screen in ('out\nuser@host:~/w$ \n\n', 'host% ', '❯ ', 'root@host:/# '):
            self.assertTrue(self.running.empty_line(screen), screen)
        for screen in ('user@host:~/w$ ls -la', ''):
            self.assertFalse(self.running.empty_line(screen), screen)

    def test_a_block_with_a_line_that_would_cut_the_run_is_refused(self):
        for block in ('make\nEND_OF_STEPS', '# ---- step 9\nls'):
            with self.subTest(block), self.assertRaisesRegex(self.running.NoRun,
                                                             r'^copy this block with \$'):
                self.running.check([block])
        self.running.check(['echo END_OF_STEPS', '  # ---- step'])
        with self.assertRaisesRegex(self.running.NoRun, '^copy this block with ù instead'):
            self.running.check(['END_OF_STEPS'], 'ù')

    def test_the_shell_gets_the_script_and_the_blocks_with_no_enter(self):
        with unittest.mock.patch.dict(os.environ, {'HOME': '/home/u'}):
            text = self.running.typed('/home/u/.local/state/herdr-claude-copy/runs/d-3',
                                      ['echo a', 'ls\npwd'])
        self.assertEqual(text, "sh ~/.local/state/herdr-claude-copy/runs/d-3/run "
                               "<<'END_OF_STEPS'\n# ---- step 1\necho a\n"
                               "# ---- step 2\nls\npwd\nEND_OF_STEPS")

    def test_a_run_starts_as_a_script_in_a_directory_of_its_own(self):
        """The directory of the runs and of the locks may come from a umask
        that lets the group in."""
        mine = os.path.join(self.room, 'herdr-claude-copy')
        os.mkdir(mine)
        os.chmod(mine, 0o775)
        run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh',
                                   day='2026-10-27')
        self.assertEqual(run, os.path.join(self.room, 'herdr-claude-copy', 'runs',
                                           '2026-10-27-1'))
        self.assertEqual(os.listdir(run), ['run'])
        for mine in (run, os.path.dirname(os.path.dirname(run))):
            self.assertEqual(os.stat(mine).st_mode & 0o777, 0o700, mine)

    def test_a_run_never_writes_through_a_link_planted_at_its_path(self):
        root = os.path.join(self.room, 'herdr-claude-copy', 'runs')
        os.makedirs(root)
        elsewhere = os.path.join(self.room, 'elsewhere')
        os.mkdir(elsewhere)
        os.symlink(elsewhere, os.path.join(root, '2026-10-27-1'))
        run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh',
                                   day='2026-10-27')
        self.assertEqual(os.path.basename(run), '2026-10-27-2')
        self.assertEqual(os.listdir(elsewhere), [])

    def enter(self, text):
        return enter(text, self.room)

    def test_a_shell_missing_from_the_path_starts_no_run(self):
        run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'nosuchsh')
        out = self.enter(self.running.typed(run, ['ls']))
        self.assertEqual(out.returncode, 1)
        self.assertIn('add nosuchsh to the PATH', out.stderr)
        self.assertEqual(os.listdir(run), ['run'])

    def start(self, *blocks, edit=lambda text: text, shell='sh'):
        """A run of these blocks in that shell, typed, edited by the user and
        started: its directory, the text typed, and its job file."""
        run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, shell)
        text = self.running.typed(run, list(blocks))
        out = self.enter(edit(text))
        self.assertEqual(out.returncode, 0, out.stderr)
        return run, text, pathlib.Path(run, 'job').read_text().splitlines()

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_each_step_keeps_its_terminal_and_a_failure_stops_nothing(self):
        """A status other than 0 is often the answer that the step was for."""
        run, _, job = self.start('echo "in $STEP_DIR"; exit 3', 'echo two')
        self.assertEqual(job, ['agent w3:p1', 'shell w3:p2', 'step 1', 'step 2',
                               '=== START 1', '=== END 1 rc=3', '=== START 2',
                               '=== END 2 rc=0', '=== DONE'])
        self.assertIn(f'in {run}/1', pathlib.Path(run, '1', 'tty.log').read_text())
        self.assertIn('two', pathlib.Path(run, '2', 'tty.log').read_text())
        self.assertEqual(sorted(os.listdir(run)), ['1', '1.sh', '2', '2.sh', 'job', 'run'])
        self.assertEqual(os.listdir(os.path.join(run, '1')), ['tty.log'])

    @unittest.skipUnless(shutil.which('script') and shutil.which('bash'), 'no script or bash')
    def test_a_step_starts_no_pager_unless_its_block_sets_one(self):
        """A step has a terminal, where a pager waits for keys. The shell of the
        pane may export a pager of its own, and so may a startup file that the
        shell of a step reads, as bash reads $BASH_ENV and zsh ~/.zshenv."""
        pagers = ('PAGER', 'GIT_PAGER', 'MANPAGER', 'SYSTEMD_PAGER')
        startup = pathlib.Path(self.room, 'startup')
        startup.write_text(''.join(f'export {name}=most\n' for name in pagers))
        show = 'echo ' + ' '.join(f'{name}=${name}' for name in pagers)
        with unittest.mock.patch.dict(os.environ, dict.fromkeys(pagers, 'less'),
                                      BASH_ENV=str(startup)):
            run, _, _ = self.start(show, f'PAGER=more; {show}', shell='bash')
        self.assertIn('PAGER=cat GIT_PAGER=cat MANPAGER=cat SYSTEMD_PAGER=cat',
                      pathlib.Path(run, '1', 'tty.log').read_text().splitlines())
        self.assertIn('PAGER=more GIT_PAGER=cat MANPAGER=cat SYSTEMD_PAGER=cat',
                      pathlib.Path(run, '2', 'tty.log').read_text().splitlines())

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_ctrl_c_stops_the_whole_run(self):
        """The shell of a step that Ctrl+C stops dies of SIGINT."""
        run, _, job = self.start('kill -INT $$', 'echo never')
        self.assertEqual(job[4:], ['=== START 1', '=== END 1 rc=130', '=== DONE'])
        self.assertFalse(os.path.exists(os.path.join(run, '2', 'tty.log')))

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_same_run_typed_again_runs_nothing(self):
        """The history of the shell keeps the text of a run."""
        run, text, job = self.start('echo once')
        again = self.enter(text)
        self.assertEqual(again.returncode, 1)
        self.assertIn('press * in the picker for a new one', again.stderr)
        self.assertEqual(pathlib.Path(run, 'job').read_text().splitlines(), job)

    def test_a_run_typed_again_names_the_key_bound_to_run(self):
        """The key goes into the script of the run, where a quote or a backtick
        stays text."""
        for key in ('`', "'", '"'):
            run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh',
                                       again=key)
            pathlib.Path(run, 'job').touch()
            again = self.enter(self.running.typed(run, ['echo once']))
            self.assertEqual(again.returncode, 1)
            self.assertIn(f'press {key} in the picker for a new one', again.stderr)

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_run_takes_the_blocks_as_the_user_left_them(self):
        """A mark of a step that the user took out joins two blocks into one step."""
        run, _, _ = self.start('echo one', 'echo two',
                               edit=lambda text: text.replace('# ---- step 2\n', ''))
        self.assertEqual(pathlib.Path(run, '1.sh').read_text(), 'echo one\necho two\n')
        self.assertFalse(os.path.exists(os.path.join(run, '2.sh')))

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_waiter_starts_once_the_head_is_written_and_before_the_first_step(self):
        """The waiter reads the agent and the steps in the head, and must be
        there when a step closes the shell."""
        record = ('import shutil, sys; '
                  'shutil.copy(sys.argv[1] + "/job", sys.argv[1] + "/job-at-wait"); '
                  'open(sys.argv[1] + "/pid", "w").write(sys.argv[2])')
        with unittest.mock.patch.object(self.running, 'WAITER',
                                        (sys.executable, '-c', record)):
            run, _, job = self.start('echo one', 'echo two')
        self.assertEqual(pathlib.Path(run, 'job-at-wait').read_text().splitlines(), job[:4])
        self.assertTrue(pathlib.Path(run, 'pid').read_text().isdigit())

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_end_of_a_run_says_how_to_cancel_its_wake(self):
        run, screen = self.screen('echo one')
        self.assertEqual(screen.splitlines()[-2:],
                         ['Claude hears of this run once its prompt box is free. To cancel, run:',
                          f'touch {run}/no-wake'])

    def screen(self, *blocks, **env):
        """A run of these blocks, and what its output showed, with no carriage
        return."""
        run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh')
        with unittest.mock.patch.dict(os.environ, env):
            out = self.enter(self.running.typed(run, list(blocks)))
        return run, out.stdout.replace('\r\n', '\n')

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_screen_names_each_step_then_tells_how_each_one_ended(self):
        """The glyphs need a UTF-8 locale. The screen shows no mark of the job
        file, and a log no line of the screen."""
        for locale, (next_, ok, ko, rule) in {'C.UTF-8': ('▸', '✔', '✘', '─'),
                                             'C': ('>', 'ok', 'KO', '-')}.items():
            with self.subTest(locale):
                run, screen = self.screen('echo one', 'echo two; exit 2', 'echo three',
                                          LC_ALL=locale)
                name = os.path.basename(run)
                self.assertEqual(screen, f'''\
{next_} step 1  echo one
one

{next_} step 2  echo two; exit 2
two

{next_} step 3  echo three
three

{rule * 2} run {name} {rule * (80 - 8 - len(name))}
{ok} step 1  echo one
{ko} step 2  rc=2  echo two; exit 2
{ok} step 3  echo three
2 passed, 1 failed
Claude hears of this run once its prompt box is free. To cancel, run:
touch {run}/no-wake
''')
                self.assertNotIn('step', pathlib.Path(run, '2', 'tty.log').read_text())

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_a_step_after_a_ctrl_c_shows_that_it_did_not_run(self):
        _, screen = self.screen('kill -INT $$', 'echo never', LC_ALL='C')
        self.assertEqual(screen.splitlines()[-5:-2], ['KO step 1  rc=130  kill -INT $$',
                                                      '- step 2  echo never',
                                                      '0 passed, 1 failed, 1 not run'])

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_a_step_shows_its_first_line_of_text_in_the_width_of_the_terminal(self):
        """With no terminal, the width is 80 columns. A tab is one byte, but the
        terminal widens it."""
        long = '\techo ' + 'x' * 100
        _, screen = self.screen('\n' + long, LC_ALL='C')
        lines = screen.splitlines()
        self.assertEqual(lines[0], '> step 1  ' + long.replace('\t', ' ')[:70])
        self.assertIn('ok step 1  ' + long.replace('\t', ' ')[:69], lines)

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_the_screen_takes_colors_on_a_terminal_unless_no_color_is_set(self):
        """The run still has no controlling terminal, so no step takes the input
        of the suite."""
        def shown(*blocks, **env):
            run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh')
            main, side = os.openpty()
            with unittest.mock.patch.dict(os.environ, env, TERM='xterm', LC_ALL='C.UTF-8'):
                enter(self.running.typed(run, list(blocks)), self.room, stdout=side)
            os.close(side)
            screen = b''
            with contextlib.suppress(OSError):  # EIO: the terminal has no writer left
                while chunk := os.read(main, 4096):
                    screen += chunk
            os.close(main)
            return screen.decode()

        screen = shown('echo one', 'exit 2')
        for line in ('\x1b[2m▸ step 1  echo one\x1b[0m', '\x1b[32m✔ step 1\x1b[0m  echo one',
                     '\x1b[31m✘ step 2  rc=2\x1b[0m  exit 2'):
            self.assertIn(line, screen)
        self.assertNotIn('\x1b', shown('echo one', NO_COLOR='1'))


    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_a_waiter_that_cannot_start_stops_no_step(self):
        with unittest.mock.patch.object(self.running, 'WAITER', ('false',)):
            run = self.running.prepare({'pane_id': 'w3:p1'}, {'pane_id': 'w3:p2'}, 'sh')
        out = self.enter(self.running.typed(run, ['echo one']))
        self.assertIn('Claude will not hear of this run when it ends', out.stderr)
        self.assertNotIn('no-wake', out.stdout)
        self.assertEqual(pathlib.Path(run, 'job').read_text().splitlines()[-1], '=== DONE')


class Waking(unittest.TestCase):
    """The end of a run wakes the agent that the run names.

    The world gives w2:p1, an idle agent with an empty box on screen, and
    w2:p2, the shell of its tab.
    """

    FULL = ('=== START 1', '=== END 1 rc=2', '=== START 2', '=== END 2 rc=0', '=== DONE')

    def setUp(self):
        self.room = tempfile.mkdtemp(prefix='herdr-wake-')
        self.addCleanup(shutil.rmtree, self.room)
        self.runs = os.path.join(self.room, 'herdr-claude-copy', 'runs')
        os.makedirs(self.runs)
        import waking
        self.waking = waking
        world = sys.modules['server'].WORLD
        self.agent = next(p for p in world['panes'] if p['pane_id'] == 'w2:p1')
        self.screens = world['screens']
        # a prompt sets the agent to work in the world that every test reads
        for patch in (unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': self.room}),
                      unittest.mock.patch.multiple(waking, TICK=0.01, HOLD=0.01, STARTED=0.05,
                                                   GIVE_UP=0.05),
                      unittest.mock.patch.dict(self.agent)):
            patch.start()
            self.addCleanup(patch.stop)

    def job(self, *marks, agent='w2:p1', n=1, steps=2):
        """A run of the agent and its job file, as running.py states it."""
        run = os.path.join(self.runs, f'2026-10-28-{n}')
        os.makedirs(run, exist_ok=True)
        head = f'agent {agent}\nshell w2:p2\n' + ''.join(f'step {step}\n'
                                                         for step in range(1, steps + 1))
        pathlib.Path(run, 'job').write_text(head + ''.join(f'{mark}\n' for mark in marks))
        return run

    @staticmethod
    def prompts(log):
        asked = pathlib.Path(log).read_text() if os.path.exists(log) else ''
        return [line for line in asked.splitlines() if line.startswith('agent.prompt')]

    def deliver(self, run, cut=None, ended=None, screen=None, **pane):
        """One wait for the box, with the agent w2:p1 changed by pane and its
        screen: how the wait ended, and the prompts sent."""
        screens = {} if screen is None else {'w2:p1': screen}
        # each call stands for the waiter of the run, which writes the summary
        pathlib.Path(run, 'summary').unlink(missing_ok=True)
        with unittest.mock.patch.dict(self.agent, pane), \
                unittest.mock.patch.dict(self.screens, screens), stub_log() as log:
            said = self.waking.deliver(run, self.waking.job(run), cut,
                                       time.time() if ended is None else ended)
            return said, self.prompts(log)

    def test_the_wake_names_the_summary_first_then_the_files_of_the_steps(self):
        run = self.job(*self.FULL)
        said, prompts = self.deliver(run)
        self.assertEqual(said, 'woke w2:p1')
        self.assertEqual(prompts, [(
            f'agent.prompt w2:p1 The user ran blocks of your answer in a shell of this '
            f'tab, as run 2026-10-28-1, and the run is over. Step 1 ended with rc=2, '
            f'step 2 with rc=0. First read {run}/summary: it holds the status of each '
            f'step and the last lines of its output. If it does not answer, the files of '
            f'step N are in {run}/N: tty.txt, its terminal output as plain text, and the '
            f'log of its tool if there is one. Search a long file before you read it. '
            f'Then continue the task.')])
        self.assertTrue(pathlib.Path(run, 'summary').is_file())

    def test_a_summary_already_there_is_never_named(self):
        """A file that the waiter did not write may say anything, or be a link."""
        run = self.job(*self.FULL)
        planted = pathlib.Path(self.room, 'planted')
        planted.write_text('kept\n')
        os.symlink(planted, os.path.join(run, 'summary'))
        with stub_log() as log:
            said = self.waking.deliver(run, self.waking.job(run), None, time.time())
            prompts = self.prompts(log)
        self.assertEqual(said, 'woke w2:p1 (a summary was already there)')
        self.assertEqual(planted.read_text(), 'kept\n')
        self.assertIn(f'step 2 with rc=0. The files of step N are in {run}/N: the log of its '
                      f'tool if there is one, then tty.log, its terminal output with the '
                      f'header of script and color codes. Read them, then go on with the '
                      f'task.', prompts[0])

    def test_a_run_is_over_after_its_last_step_or_a_ctrl_c(self):
        """The run writes DONE right after a Ctrl+C, and a read may fall
        between the two lines."""
        def over(*marks):
            return self.waking.over(self.waking.job(self.job(*marks)))
        self.assertTrue(over(*self.FULL))
        self.assertTrue(over('=== START 1', '=== END 1 rc=0', '=== START 2', '=== END 2 rc=1'))
        self.assertTrue(over('=== START 1', '=== END 1 rc=130'))
        self.assertFalse(over('=== START 1', '=== END 1 rc=2', '=== START 2'))

    def test_a_mark_half_written_is_read_once_whole(self):
        run = self.job('=== START 1')
        with open(os.path.join(run, 'job'), 'a') as fp:
            fp.write('=== END 1 rc=')
        self.assertEqual(self.waking.job(run)['ends'], [])

    def test_a_ctrl_c_is_told_as_the_end_of_the_run(self):
        _, prompts = self.deliver(self.job('=== START 1', '=== END 1 rc=130', '=== DONE'))
        self.assertIn('and the run is over. Step 1 ended with rc=130, a Ctrl+C, and the run '
                      'stopped there. First read', prompts[0])

    def test_a_run_whose_process_ended_before_its_end_was_cut(self):
        """The shell closed, and took the run with it."""
        run = self.job('=== START 1', '=== END 1 rc=0', '=== START 2')
        gone = subprocess.Popen(['true'])
        watched = self.waking.watch(gone.pid)
        self.addCleanup(os.close, watched)
        gone.wait()
        self.assertEqual(self.waking.end(run, watched)[1], 2)
        _, prompts = self.deliver(run, cut=2)
        self.assertIn('Step 1 ended with rc=0, and the shell closed during step 2. First read',
                      prompts[0])

    def test_a_run_alive_ends_at_its_last_mark_and_a_run_gone_at_once(self):
        """A pid that no process holds is a run that ended before its waiter
        could watch it."""
        watched = self.waking.watch(os.getpid())
        self.addCleanup(os.close, watched)
        self.assertFalse(self.waking.exited(watched))
        self.assertIsNone(self.waking.end(self.job(*self.FULL), watched)[1])
        gone = subprocess.Popen(['true'])
        gone.wait()
        self.assertIsNone(self.waking.watch(gone.pid))
        self.assertEqual(self.waking.end(self.job('=== START 1'), None)[1], 1)

    def test_an_agent_at_work_or_on_a_dialog_gets_the_wake_after(self):
        """A line typed during a turn waits behind it, and one typed under a
        dialog answers it."""
        run = self.job(*self.FULL)
        for status in ('working', 'blocked'):
            with self.subTest(status=status):
                said, prompts = self.deliver(run, agent_status=status)
                self.assertEqual(prompts, [])
                self.assertTrue(said.endswith(f': the agent is {status}'), said)
        self.assertEqual(len(self.deliver(run)[1]), 1)

    def test_a_box_out_of_sight_holding_a_line_or_in_shell_mode_waits(self):
        run = self.job(*self.FULL)
        for screen, why in (('  scrolled up, far from the box\n', 'is not on screen'),
                            ('❯ half a sentence\n', 'already holds a line'),
                            ('!\u00a0 \n', 'is in shell mode')):
            with self.subTest(screen=screen):
                said, prompts = self.deliver(run, screen=screen)
                self.assertEqual(prompts, [])
                self.assertTrue(said.endswith(why), said)

    def test_a_suggestion_in_the_box_lets_the_wake_in_and_a_typed_line_holds_it(self):
        run = self.job(*self.FULL)
        said, prompts = self.deliver(run, screen=prompt_box('typed'))
        self.assertEqual(prompts, [])
        self.assertTrue(said.endswith('already holds a line'), said)
        said, prompts = self.deliver(run, screen=prompt_box('suggestion'))
        self.assertEqual((said, len(prompts)), ('woke w2:p1', 1))

    def test_a_run_whose_agent_is_gone_wakes_nobody(self):
        """The idle agent of the same tab is not the one the run names."""
        for agent in ('w2:p9', 'w2:p2'):
            with self.subTest(agent=agent):
                said, prompts = self.deliver(self.job(*self.FULL, agent=agent))
                self.assertEqual((said, prompts), (f'{agent} holds no agent, no wake', []))

    def test_a_server_that_does_not_answer_is_waited_for(self):
        """An empty pane list would read as every agent gone."""
        with unittest.mock.patch.object(self.waking.api, 'panes', return_value=[]):
            said, prompts = self.deliver(self.job(*self.FULL))
        self.assertEqual(prompts, [])
        self.assertTrue(said.endswith(': the server did not answer'), said)

    def test_a_no_wake_file_cancels_the_wake(self):
        run = self.job(*self.FULL)
        pathlib.Path(run, 'no-wake').touch()
        self.assertEqual(self.deliver(run), ('no-wake found, no wake', []))

    def test_the_wait_ends_a_day_after_the_end_of_the_run(self):
        with unittest.mock.patch.object(self.waking, 'GIVE_UP', 24 * 3600):
            said, prompts = self.deliver(self.job(*self.FULL), ended=time.time() - 24 * 3600)
        self.assertEqual((said, prompts), ('no wake 24 hours after the end of the run', []))

    def test_a_run_of_no_step_wakes_nobody(self):
        said, prompts = self.deliver(self.job('=== DONE', steps=0))
        self.assertEqual((said, prompts), ('the run has no step, and nothing to tell', []))

    def test_a_refused_prompt_is_tried_again(self):
        """A dialog may open between the look at the box and the prompt."""
        errors = sys.modules['server'].ERRORS
        with unittest.mock.patch.dict(errors, {'agent.prompt': 'agent_blocked'}):
            said, prompts = self.deliver(self.job(*self.FULL))
        self.assertGreater(len(prompts), 1)
        self.assertTrue(said.endswith(': the prompt was refused: agent_blocked'), said)

    def test_a_lost_reply_is_tried_again(self):
        """The prompt may have typed the wake, which then comes twice."""
        writes = sys.modules['server'].WRITES
        with unittest.mock.patch.dict(writes, {'agent.prompt': lambda params: {}}):
            said, prompts = self.deliver(self.job(*self.FULL))
        self.assertGreater(len(prompts), 1)
        self.assertTrue(said.endswith(': the reply to the prompt was lost'), said)

    def test_two_runs_of_one_agent_wake_it_in_two_turns(self):
        """The first wake starts a turn, and a second one typed then would
        wait behind it."""
        first, second = self.job(*self.FULL), self.job(*self.FULL, n=2)
        with unittest.mock.patch.dict(self.agent), stub_log() as log:
            self.assertEqual(self.waking.deliver(first, self.waking.job(first), None,
                                                 time.time()), 'woke w2:p1')
            said = self.waking.deliver(second, self.waking.job(second), None, time.time())
            self.assertTrue(said.endswith(': the agent is working'), said)
            prompts = self.prompts(log)
        self.assertEqual(len(prompts), 1)
        _, prompts = self.deliver(second)
        self.assertIn('as run 2026-10-28-2,', prompts[0])

    def test_a_wake_waits_while_another_one_holds_the_agent(self):
        """The lock is held from the look at the box until the turn shows."""
        run = self.job(*self.FULL)
        held = self.waking.lock(run, 'w2:p1')
        try:
            said, prompts = self.deliver(run)
        finally:
            os.close(held)
        self.assertEqual(prompts, [])
        self.assertTrue(said.endswith(': another wake of this agent was on its way'), said)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.runs))),
                         ['runs', 'wake-w2:p1.lock'])

    def wait_for(self, run):
        """What the waiter of the run wrote, once it ended."""
        log = pathlib.Path(run, 'wake.log')
        deadline = time.time() + 20
        while time.time() < deadline:
            said = log.read_text() if log.exists() else ''
            if said.endswith('\n'):
                return said
            time.sleep(0.1)
        self.fail(f'the waiter of {run} wrote nothing')

    @unittest.skipUnless(shutil.which('script'), 'no script')
    def test_a_run_wakes_its_agent_once_over(self):
        """The run starts the real waiter, which outlives it."""
        import running
        with stub_log() as log:
            run = running.prepare(self.agent, {'pane_id': 'w2:p2'}, 'sh')
            out = enter(running.typed(run, ['echo one; exit 3',
                                            r'printf "\033[32mtwo\033[0m\n"']), self.room)
            said = self.wait_for(run)
            prompts = self.prompts(log)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(said.endswith(' woke w2:p1\n'), said)
        self.assertEqual(len(prompts), 1)
        self.assertIn('Step 1 ended with rc=3, step 2 with rc=0. First read', prompts[0])
        self.assertEqual(pathlib.Path(run, 'summary').read_text(),
                         'step 1 rc=3, 1 line in 1/tty.txt (4 bytes). The last line:\n'
                         '  one\n'
                         'step 2 rc=0, 1 line in 2/tty.txt (4 bytes). The last line:\n'
                         '  two\n')
        self.assertEqual(pathlib.Path(run, '2', 'tty.txt').read_text(), 'two\n')
        self.assertEqual(os.stat(os.path.join(run, 'summary')).st_mode & 0o777, 0o600)

    def test_the_waiter_outlives_a_shell_that_closes(self):
        """A pane that closes kills what its shell runs: the run, and not the
        waiter, which tells the agent."""
        run = self.job('=== START 1')
        with stub_log() as log:
            shell = subprocess.Popen(
                ['sh', '-c', '"$0" "$1" "$2" "$$" && exec sleep 60',
                 sys.executable, os.path.join(BIN, 'waking.py'), run],
                start_new_session=True)
            # the waiter has left once the shell has become the sleep
            deadline = time.time() + 10
            while not pathlib.Path(f'/proc/{shell.pid}/cmdline').read_bytes() \
                    .startswith(b'sleep') and time.time() < deadline:
                time.sleep(0.05)
            os.killpg(shell.pid, signal.SIGKILL)
            shell.wait()
            said = self.wait_for(run)
            prompts = self.prompts(log)
        self.assertTrue(said.endswith(' woke w2:p1\n'), said)
        self.assertIn('and the run is over. The shell closed during step 1. First read',
                      prompts[0])

    def test_a_run_gone_before_its_waiter_starts_wakes_its_agent(self):
        """The waiter starts, and tells the agent that the shell closed."""
        run = self.job('=== START 1')
        gone = subprocess.Popen(['true'])
        gone.wait()
        with stub_log() as log:
            started = subprocess.run([sys.executable, os.path.join(BIN, 'waking.py'), run,
                                      str(gone.pid)], check=False, timeout=10)
            said = self.wait_for(run)
            prompts = self.prompts(log)
        self.assertEqual(started.returncode, 0)
        self.assertTrue(said.endswith(' woke w2:p1\n'), said)
        self.assertIn('The shell closed during step 1.', prompts[0])


def script_log(body, rc=0):
    """A tty.log as script of util-linux writes it around the output of a step."""
    return (b'Script started on 2026-11-10 19:54:00+01:00 [COMMAND="make" '
            b'<not executed on terminal>]\n' + body
            + f'\nScript done on 2026-11-10 19:54:01+01:00 [COMMAND_EXIT_CODE="{rc}"]\n'
            .encode())


LONG = b''.join(b'line %04d of a long output\r\n' % n for n in range(400))


class Summing(unittest.TestCase):
    """The summary of a run, and the plain copy of the output of each step."""

    def setUp(self):
        self.run = tempfile.mkdtemp(prefix='herdr-summary-')
        self.addCleanup(shutil.rmtree, self.run)
        import summary
        self.summary = summary

    def steps(self, *logs, ends=None, cut=None):
        """A run whose step n wrote the n-th log, None for a step with no
        tty.log, and its summary."""
        for n, log in enumerate(logs, 1):
            os.makedirs(os.path.join(self.run, str(n)), exist_ok=True)
            if log is not None:
                pathlib.Path(self.run, str(n), 'tty.log').write_bytes(log)
        ends = [(str(n), '0') for n in range(1, len(logs) + 1)] if ends is None else ends
        written = self.summary.write(self.run, {'steps': len(logs), 'ends': ends}, cut)
        self.assertTrue(written)
        said = pathlib.Path(self.run, 'summary').read_text()
        self.assertLessEqual(len(said.encode()), self.summary.SIZE)
        return said

    def text(self, n):
        return pathlib.Path(self.run, str(n), 'tty.txt').read_text()

    def test_the_copy_drops_the_frame_of_script_and_the_escapes(self):
        """Bytes seen in real logs: SGR, erase, cursor and mode sequences, an
        OSC title, keypad modes, a charset, a progress bar and a backspace."""
        body = (b'\x1b]0;make\x07\x1b[?2004l\x1b=\x1b(B\x1b[1;31merror\x1b[0m: no rule\x1b[K\r\n'
                b'10%\r50%\r100%\r\n'
                b'tab\there \x0f\x1b[2Aa_\x08b \r\n'
                b'\x1b7caf\xc3\xa9\x08e\x1b8\r\n'
                b'\r\n')
        said = self.steps(script_log(body))
        self.assertEqual(self.text(1), 'error: no rule\n100%\ntab\there ab\ncafe\n\n')
        self.assertEqual(said, 'step 1 rc=0, 5 lines in 1/tty.txt (38 bytes). The last 4:\n'
                               '  error: no rule\n  100%\n  tab\there ab\n  cafe\n')

    def test_a_log_cut_by_a_closed_shell_keeps_its_last_line(self):
        """A shell that closes kills script before its footer, and maybe
        before its header."""
        said = self.steps(b'Script started on 2026-11-10 [COMMAND="make"]\nbuilding\r\nhalf',
                          b'', None, ends=[('1', '0')], cut=2)
        self.assertEqual(self.text(1), 'building\nhalf\n')
        self.assertEqual(self.text(2), '')
        self.assertEqual(said, 'step 1 rc=0, 2 lines in 1/tty.txt (14 bytes). The last 2:\n'
                               '  building\n  half\n'
                               'step 2, the shell closed during this step, no output\n'
                               'step 3, not run\n')

    def test_the_frame_of_script_goes_in_any_language(self):
        """util-linux translates the header and the footer of script, and
        writes no blank line before the footer when the output ends on no
        newline."""
        said = self.steps('Script démarré sur 2026-11-13 21:26:33+01:00 [COMMAND="make"]\n'
                          'ok\r\n\nScript terminé sur 2026-11-13 21:26:34+01:00 '
                          '[COMMAND_EXIT_CODE="0"]\n'.encode(),
                          script_log(b'[1/2] built\r\n^C', rc=130),
                          ends=[('1', '0'), ('2', '130')])
        self.assertEqual(self.text(1), 'ok\n')
        self.assertEqual(self.text(2), '[1/2] built\n^C\n')
        self.assertEqual(said, 'step 1 rc=0, 1 line in 1/tty.txt (3 bytes). The last line:\n'
                               '  ok\n'
                               'step 2 rc=130, 2 lines in 2/tty.txt (15 bytes). The last 2:\n'
                               '  [1/2] built\n  ^C\n')

    def test_a_step_whose_shell_closed_takes_its_part_first(self):
        """The step that the shell cut holds the last output, as a failed one
        does."""
        said = self.steps(script_log(LONG), LONG, ends=[('1', '0')], cut=2)
        passed, cut = said.split('\nstep 2')
        self.assertEqual(passed.count('\n  line'), 0)
        self.assertGreater(cut.count('\n  line'), 60)

    def test_a_step_with_no_output_or_never_run_says_so(self):
        said = self.steps(script_log(b'\r\n\r\n', rc=1), None,
                          ends=[('1', '1'), ('2', '130')])
        self.assertEqual(said, 'step 1 rc=1, no output\nstep 2 rc=130, no output\n')

    def test_the_blank_lines_at_the_end_of_a_step_are_not_shown(self):
        said = self.steps(script_log(b'one\r\n\r\ntwo\r\n\r\n\r\n'))
        self.assertTrue(said.endswith('The last 3:\n  one\n\n  two\n'), said)

    def test_the_failed_steps_take_their_part_first(self):
        """The output of a step that passed is shown only with what the failed
        steps leave."""
        said = self.steps(script_log(LONG), script_log(LONG, rc=2), script_log(b'done\r\n'),
                          ends=[('1', '0'), ('2', '2'), ('3', '0')])
        heads = [row for row in said.splitlines() if row.startswith('step')]
        self.assertEqual([row.split(',')[0] for row in heads],
                         ['step 1 rc=0', 'step 2 rc=2', 'step 3 rc=0'])
        self.assertTrue(heads[0].endswith('(11 kB)'), heads[0])
        self.assertIn('  line 0399 of a long output\nstep 3', said)
        self.assertGreater(said.count('\n  line'), 60)

    def test_the_steps_that_passed_share_what_is_left_in_equal_parts(self):
        """A step that needs less than its part leaves the rest to the others."""
        said = self.steps(script_log(LONG), script_log(b'done\r\n'), script_log(LONG))
        shown = [part.count('\n  line') for part in said.split('\nstep ')]
        self.assertEqual(shown[1], 0)
        self.assertLessEqual(abs(shown[0] - shown[2]), 1)
        self.assertGreater(shown[0], 25)
        self.assertEqual(self.summary.shares({'a': 10, 'b': 500, 'c': 500}, 1000),
                         ({'a': 10, 'b': 495, 'c': 495}, 0))

    def test_a_last_line_too_long_keeps_its_start_truncated_between_characters(self):
        said = self.steps(script_log('é'.encode() * 3000 + b'\r\n'))
        last = said.splitlines()[-1]
        self.assertTrue(last.startswith('  éé') and last.endswith('é [...]'), last[-20:])

    def test_a_copy_already_there_is_never_written_through(self):
        """A link planted at tty.txt would make the waiter write over a file
        of the user."""
        planted = pathlib.Path(self.run, 'planted')
        planted.write_text('kept\n')
        os.mkdir(os.path.join(self.run, '1'))
        os.symlink(planted, os.path.join(self.run, '1', 'tty.txt'))
        said = self.steps(script_log(b'ok\r\n'))
        self.assertEqual(planted.read_text(), 'kept\n')
        self.assertEqual(said, 'step 1 rc=0, 1/tty.txt was already there: read 1/tty.log. '
                               'The last line:\n  ok\n')

    def test_the_other_files_of_a_step_are_named_with_their_size(self):
        os.mkdir(os.path.join(self.run, '1'))
        pathlib.Path(self.run, '1', 'tool.log').write_bytes(b'x' * 2_100_000)
        pathlib.Path(self.run, '1', 'report.xml').write_bytes(b'<x/>')
        said = self.steps(script_log(b'ok\r\n'))
        self.assertTrue(said.startswith(
            'step 1 rc=0, 1 line in 1/tty.txt (3 bytes); 1/ also holds report.xml '
            '(4 bytes), tool.log (2.1 MB). The last line:\n'), said)


class Resolution(unittest.TestCase):
    """Which payload a pane takes, when the identity Herdr holds has drifted."""

    def setUp(self):
        self.room = tempfile.mkdtemp(prefix='herdr-resolve-')
        self.addCleanup(shutil.rmtree, self.room)
        import sessions
        self.store = importlib.reload(sessions)
        self.published = []

    def publish(self, sid, name, *records, age=60, written=None):
        """A payload of that age, and the transcript that it names.

        Freshness is what the rule turns on. The transcript stays older than
        its payload, unless written gives its own age.
        """
        transcript = os.path.join(self.room, f'{sid}.jsonl')
        write_transcript(transcript, [*records, {'type': 'user'}])
        now = time.time()
        when = now - (age + 10 if written is None else written)
        os.utime(transcript, (when, when))
        self.published.append((now - age, {'session_id': sid, 'session_name': name,
                                           'transcript_path': transcript}))
        self.published.sort(key=lambda pair: pair[0], reverse=True)

    def resolve(self, *panes):
        return self.store.resolve_all(list(panes), self.published)

    def test_the_payload_is_read_where_the_hook_writes_it(self):
        """A hook that honours XDG_STATE_HOME writes its payloads there."""
        self.addCleanup(importlib.reload, self.store)
        with unittest.mock.patch.dict(os.environ, {'XDG_STATE_HOME': '/xdg/state'}):
            os.environ.pop('CLAUDE_TMUX_STATE', None)
            self.assertEqual(importlib.reload(self.store).STATE,
                             '/xdg/state/claude-tmux')

    def test_two_panes_in_one_directory_take_two_sessions(self):
        self.publish('one', 'A named session')
        self.publish('two', 'Its neighbour in the same folder', age=120)
        got = self.resolve(
            {'pane_id': 'a', 'cwd': '/w', 'terminal_title_stripped': 'A named session'},
            {'pane_id': 'b', 'cwd': '/w',
             'terminal_title_stripped': 'Its neighbour in the same folder'})
        self.assertEqual(got['a']['session_id'], 'one')
        self.assertEqual(got['b']['session_id'], 'two')

    def test_a_resumed_session_takes_the_newest_of_its_name(self):
        """Herdr keeps the identity from before the resume; the title does not."""
        self.publish('before', 'A named session', age=3600)
        self.publish('after', 'A named session')
        got = self.resolve({'pane_id': 'a', 'terminal_title_stripped': 'A named session',
                            'agent_session': {'value': 'before'}})
        self.assertEqual(got['a']['session_id'], 'after')

    def test_a_renamed_session_is_found_by_its_new_name(self):
        """The payload keeps the old name until Claude redraws its status line,
        and another session may still carry that old name."""
        self.publish('renamed', 'deploy', titled('deploy the fix'), written=0)
        self.publish('other', 'deploy', titled('deploy'), age=120, written=130)
        got = self.resolve(
            {'pane_id': 'work', 'terminal_title_stripped': 'deploy'},
            {'pane_id': 'home', 'terminal_title_stripped': 'deploy the fix',
             'agent_session': {'value': 'stale'}})
        self.assertEqual(got['home']['session_id'], 'renamed')
        self.assertEqual(got['work']['session_id'], 'other')

    def test_without_a_title_the_identity_decides(self):
        self.publish('one', 'A named session')
        got = self.resolve({'pane_id': 'a', 'terminal_title_stripped': 'claude',
                            'agent_session': {'value': 'one'}})
        self.assertEqual(got['a']['session_id'], 'one')

    def test_a_session_nobody_named_answers_to_the_name_claude_code_gave(self):
        """A name that the user gave wins over the one that Claude Code gave."""
        self.publish('unnamed', '', {'type': 'ai-title', 'aiTitle': 'Fix the build'},
                     written=0)
        self.publish('named', 'release notes', titled('release notes'),
                     {'type': 'ai-title', 'aiTitle': 'Write the notes'}, written=0)
        got = self.resolve(
            {'pane_id': 'a', 'terminal_title_stripped': 'Fix the build'},
            {'pane_id': 'b', 'terminal_title_stripped': 'Write the notes'})
        self.assertEqual(got['a']['session_id'], 'unnamed')
        self.assertNotIn('b', got)


class Finding(unittest.TestCase):
    """Which transcript the copy picker reads, when it may not guess."""

    def setUp(self):
        self.room = tempfile.mkdtemp(prefix='herdr-find-')
        self.addCleanup(shutil.rmtree, self.room)
        self.root = os.path.join(self.room, 'claude', 'projects')
        self.state = os.path.join(self.room, 'state')
        os.makedirs(self.state)
        import sessions
        self.addCleanup(importlib.reload, sessions)
        patch = unittest.mock.patch.dict(os.environ, {
            'CLAUDE_CONFIG_DIR': os.path.join(self.room, 'claude'),
            'CLAUDE_TMUX_STATE': self.state,
            'XDG_CONFIG_HOME': os.path.join(self.room, 'config')})
        patch.start()
        self.addCleanup(patch.stop)
        self.store = importlib.reload(sessions)

    def transcript(self, sid, *names, root=None, folder='-w-app', age=0):
        path = os.path.join(root or self.root, folder, f'{sid}.jsonl')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_transcript(path, [*names, user('q'), claude('m1', text(f'from {sid}'))])
        when = time.time() - age
        os.utime(path, (when, when))
        return os.path.realpath(path)

    def payload(self, sid, name, transcript_path):
        with open(os.path.join(self.state, f'{sid}.raw.json'), 'w') as fp:
            json.dump({'session_id': sid, 'session_name': name, 'cwd': '/w/app',
                       'transcript_path': transcript_path}, fp)

    def find(self, title, sid=None, cwd='/w/app'):
        pane = {'pane_id': 'p', 'cwd': cwd, 'terminal_title_stripped': title,
                'agent_session': {'value': sid} if sid else None}
        return self.store.find(pane, [pane])

    def test_with_no_payload_the_identity_finds_the_transcript(self):
        """/cd moves a session to the project of its new cwd."""
        found = self.transcript(ONE, titled('build'), folder='-w-lib')
        self.assertEqual(self.find('claude', ONE), found)

    def test_with_no_payload_the_title_finds_the_transcript(self):
        """devcontainer exec starts Claude at the top of the workspace."""
        self.transcript(ONE, titled('build'))
        found = self.transcript(TWO, titled('release'), age=60)
        self.assertEqual(self.find('release', cwd='/w/app/src'), found)

    def test_a_stale_identity_gives_way_to_the_title(self):
        self.transcript(ONE, titled('old work'))
        found = self.transcript(TWO, titled('new work'), age=60)
        self.assertEqual(self.find('new work', ONE), found)

    def test_a_title_that_names_no_session_gives_way_to_the_identity(self):
        """With CLAUDE_CODE_DISABLE_TERMINAL_TITLE, the shell sets the title."""
        found = self.transcript(ONE, titled('build'))
        self.transcript(TWO, titled('release'), age=60)
        self.assertEqual(self.find('user@host: ~/w/app', ONE), found)

    def test_a_session_never_renamed_is_found_by_its_ai_title(self):
        found = self.transcript(ONE, {'type': 'ai-title', 'aiTitle': 'Fix the build'}, age=60)
        self.transcript(TWO, titled('other'), {'type': 'ai-title', 'aiTitle': 'Fix the build'})
        self.assertEqual(self.find('Fix the build'), found)

    def test_a_transient_title_with_no_identity_is_refused(self):
        self.transcript(ONE, titled('build'))
        with self.assertRaisesRegex(self.store.NoTranscript, '^name this session with /rename'):
            self.find('claude')

    def test_a_session_with_no_name_is_the_one_transcript_without_a_name(self):
        """Claude Code titles "Claude Code" a session that has no name of any kind."""
        self.transcript(ONE, titled('build'))
        self.transcript(TWO, {'type': 'ai-title', 'aiTitle': 'Fix the build'})
        found = self.transcript(THREE, age=60)
        self.assertEqual(self.find('Claude Code', cwd='/w/app/src'), found)

    def test_the_identity_decides_for_a_session_with_no_name(self):
        found = self.transcript(ONE, folder='-w-lib')
        self.transcript(TWO)
        self.assertEqual(self.find('Claude Code', ONE), found)

    def test_a_session_id_with_no_transcript_yet_takes_no_other_one(self):
        """Herdr knows the session id before the first prompt writes a transcript."""
        self.transcript(TWO)
        with self.assertRaisesRegex(self.store.NoTranscript, 'no transcript carries its id$'):
            self.find('Claude Code', ONE)

    def test_two_sessions_with_no_name_are_refused(self):
        self.transcript(ONE)
        self.transcript(TWO)
        with self.assertRaisesRegex(self.store.NoTranscript,
                                    '^name this session with /rename, then press the key '
                                    'again: 2 sessions of this project have no name$'):
            self.find('Claude Code')

    def test_a_session_with_no_name_and_no_transcript_is_refused(self):
        self.transcript(ONE, titled('build'))
        with self.assertRaisesRegex(self.store.NoTranscript,
                                    'no transcript of the last day lacks a name$'):
            self.find('Claude Code')

    def test_the_refusal_offers_rename_where_the_cwd_has_a_project(self):
        """Without a project for its cwd, the session cannot run on the host."""
        self.transcript(ONE, titled('build'))
        sources = re.escape(self.store.sources_file())
        either = f'name this session with /rename, or add its projects directory to {sources}'
        only = f'add the projects directory of this session to {sources}'
        for cwd, advice in (('/w/app/src', either), ('/x', only)):
            with self.subTest(cwd), self.assertRaisesRegex(
                    self.store.NoTranscript, f'^{advice}: no transcript carries its name$'):
                self.find('deploy', cwd=cwd)

    def test_a_forged_transcript_path_is_not_followed(self):
        """The finder keeps the project and the file, and joins them to its root."""
        forged = self.transcript(ONE, titled('build'), root=os.path.join(self.room, 'forged'))
        self.payload(ONE, 'build', forged)
        found = self.transcript(ONE, titled('build'), age=3 * 86400)
        self.assertEqual(self.find('build'), found)

    def test_a_link_out_of_the_root_is_refused(self):
        secret = os.path.join(self.room, 'secret')
        write_transcript(secret, [titled('build'), user('q'), claude('m1', text('secret'))])
        link = os.path.join(self.root, '-w-app', f'{ONE}.jsonl')
        os.makedirs(os.path.dirname(link))
        os.symlink(secret, link)
        self.payload(ONE, 'build', link)
        with self.assertRaisesRegex(self.store.NoTranscript,
                                    f'^check {re.escape(link)}: it resolves outside'):
            self.find('build')

    def test_a_stem_that_is_not_the_session_id_is_refused(self):
        self.transcript('build-1', titled('build'))
        self.payload('build-1', 'build', os.path.join(self.root, '-w-app', 'build-1.jsonl'))
        self.transcript(TWO, titled('other'))
        self.payload(ONE, 'deploy', os.path.join(self.root, '-w-app', f'{TWO}.jsonl'))
        for title in ('build', 'deploy'):
            with self.subTest(title), \
                    self.assertRaisesRegex(self.store.NoTranscript, 'carries its name$'):
                self.find(title)

    def test_an_old_transcript_of_the_project_is_not_taken(self):
        """A host session that once ran in the workspace of a container pane."""
        self.transcript(ONE, titled('build'), age=2 * 86400)
        self.transcript(TWO, titled('other'))
        with self.assertRaisesRegex(self.store.NoTranscript, 'no transcript carries its name'):
            self.find('build')

    def test_of_two_roots_the_newest_write_wins(self):
        container = os.path.join(self.room, 'dc', 'projects')
        os.makedirs(os.path.join(self.room, 'config', 'herdr-claude-copy'))
        with open(self.store.sources_file(), 'w') as fp:
            fp.write(f'{container}\n')
        self.transcript(ONE, titled('build'), age=300)
        found = self.transcript(TWO, titled('build'), root=container, age=10)
        self.assertEqual(self.find('build'), found)

    def test_the_sources_file_adds_to_the_host_paths(self):
        host = (self.root, self.state)
        self.assertEqual(self.store.sources(), [host])
        os.makedirs(os.path.join(self.room, 'config', 'herdr-claude-copy'))
        with open(self.store.sources_file(), 'w') as fp:
            fp.write('# a devcontainer\n\n'
                     '~/dc/projects   ~/dc/drop  # the bind and the drop\n/x/projects\n')
        self.assertEqual(self.store.sources(), [
            host, (os.path.expanduser('~/dc/projects'), os.path.expanduser('~/dc/drop')),
            ('/x/projects', None)])


class Runs(unittest.TestCase):
    """bin/copy run whole, from a pane of the stub world."""

    def assert_clean(self, out):
        self.assertEqual(out.returncode, 0, f'copy failed: {out.stderr}')
        self.assertNotIn('Traceback', out.stderr, 'copy raised an exception')

    def converse(self, room, *records, title='the build'):
        """The transcript of the agent of w2, under the projects root of the
        room, and the title of its pane."""
        server = sys.modules['server']
        server.TITLES['w2:p1'] = title
        self.addCleanup(server.TITLES.pop, 'w2:p1', None)
        path = os.path.join(room, 'projects', '-home-user-dev-app', f'{ONE}.jsonl')
        os.makedirs(os.path.dirname(path))
        write_transcript(path, [titled(title), *records])
        return path

    def test_the_copy_reads_the_agent_of_the_tab_you_stand_in(self):
        """The key fires from where you stand, and nothing is typed into Claude.
        No hook wrote a payload, so the title finds the transcript."""
        with tempfile.TemporaryDirectory() as room:
            self.converse(room, user('how do I build it?'),
                          claude('m1', text('Run this:\n\n```sh\nmake -j8\n```')))
            with stub_log() as log:
                out = run(HERDR_PANE_ID='w2:p2', CLAUDE_CONFIG_DIR=room)
                asked = pathlib.Path(log).read_text()
        self.assert_clean(out)
        self.assertEqual([row.split()[0] for row in out.stdout.splitlines()],
                         ['paragraph', 'sh'])
        self.assertIn('make -j8', out.stdout)
        self.assertNotIn('send_text', asked)

    def test_the_popup_copies_from_the_pane_under_it(self):
        """A popup has no pane of its own, and the context names the one under it."""
        with tempfile.TemporaryDirectory() as room:
            path = self.converse(room, user('which?'), claude('m1', text('This one.')))
            with open(os.path.join(room, f'{ONE}.raw.json'), 'w') as fp:
                json.dump({'session_id': ONE, 'session_name': 'the build',
                           'cwd': '/home/user/dev/app', 'transcript_path': path}, fp)
            out = run(HERDR_PANE_ID='w1:p2', CLAUDE_CONFIG_DIR=room,
                      CLAUDE_TMUX_STATE=room,
                      HERDR_PLUGIN_CONTEXT_JSON='{"focused_pane_id": "w2:p2"}')
        self.assert_clean(out)
        self.assertIn('This one.', out.stdout)

    def test_a_session_with_no_answer_says_so_in_a_toast(self):
        """The pane closes when the script exits, and takes a printed line with it."""
        with tempfile.TemporaryDirectory() as room:
            self.converse(room, user('anyone?'))
            with stub_log() as log:
                out = run(HERDR_PANE_ID='w2:p2', CLAUDE_CONFIG_DIR=room)
                asked = pathlib.Path(log).read_text()
        self.assertEqual(out.returncode, 1)
        self.assertIn('no answer of Claude', out.stdout)
        self.assertIn('notification.show copy no answer of Claude', asked)

    def test_a_session_with_no_transcript_names_the_sources_file(self):
        with stub_log() as log:
            out = run()
            asked = pathlib.Path(log).read_text()
        self.assertEqual(out.returncode, 1)
        sources = os.path.join(os.environ['XDG_CONFIG_HOME'], 'herdr-claude-copy', 'sources')
        self.assertIn(f'add the projects directory of this session to {sources}', out.stdout)
        self.assertIn('notification.show copy add the projects directory', asked)


if __name__ == '__main__':
    unittest.main(verbosity=2)

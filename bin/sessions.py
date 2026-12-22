"""Which Claude session a Herdr pane runs, and where its transcript is.

Herdr learns the identity once, when the agent starts, and keeps it through a
resume: the pane then names a session that stopped days ago, and
`report-agent-session` is ignored whatever source or sequence it carries.

What a pane always tells the truth about is its terminal title, which Claude
sets to the name of the session running in it. That is the strongest link,
and the only one that separates two sessions sharing a directory.
"""

import json
import os
import re
import time

# where a status line hook copies the payload of each session, if one does
STATE = os.environ.get('CLAUDE_TMUX_STATE') or os.path.join(
    os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state'),
    'claude-tmux')
RENAMED_WITHIN = 86400        # a transcript quiet for longer runs in no pane
NAME_WINDOW = 65536           # Claude Code writes the name again at each turn
# one turn can write megabytes after the name, or after the prompt of the turn
FIND_WINDOW = 4 << 20
PAYLOAD_MOST = 65536          # a payload holds about 2 KB
PLAN_MOST = 1 << 20           # a plan holds a few KB
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# the file of the plan that a session puts under review, and the session it names
DRAFT = re.compile(rf'(?:^|/)({UUID.pattern})-drafts/plan-for-review\.md$')
PROJECT = re.compile(r'[A-Za-z0-9-]+')    # what project() leaves of a cwd
NAMED = ('custom-title', 'agent-name')    # the records of a name that the user gave
GUESSED = 'ai-title'                      # the record of the name that Claude Code gave


def tail(path, window):
    """The last window bytes of a file, empty if it cannot be read, and whether
    the file holds more."""
    try:
        with open(path, 'rb') as fp:
            fp.seek(0, 2)
            size = fp.tell()
            fp.seek(max(0, size - window))
            return fp.read(), size > window
    except (OSError, TypeError):
        return b'', False


def _names(path, window):
    """The last name that the user gave a session, and the last one that
    Claude Code gave it, from the tail of its transcript."""
    read, _ = tail(path, window)
    guessed = ''
    for line in reversed(read.splitlines()):
        if not any(kind.encode() in line for kind in (*NAMED, GUESSED)):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get('type') in NAMED:
            given = (record.get('customTitle') or record.get('agentName') or '').strip()
            if given:
                return given, guessed
        elif record.get('type') == GUESSED and not guessed:
            guessed = (record.get('aiTitle') or '').strip()
    return '', guessed


def _named(stamp, state):
    """The name that a session carries now.

    The payload takes the name of a session when Claude redraws its status
    line, and a /rename does not wait for that: the transcript has the new
    name at once, and again at each turn, near its end. So a transcript
    written after its payload, lately, is asked first.

    For a session that nobody named, the payload already holds the name
    that Claude Code gave it. That name counts only when the payload has
    none, since a name that the user gave always wins.
    """
    name = (state.get('session_name') or '').strip()
    path = state.get('transcript_path')
    try:
        written = os.path.getmtime(path)
    except (OSError, TypeError):
        return name
    if written <= stamp or time.time() - written > RENAMED_WITHIN:
        return name
    given, guessed = _names(path, NAME_WINDOW)
    return given or name or guessed


# the title that Claude Code gives a session with no name of any kind
UNNAMED = 'claude code'
# what the CLI writes in the title while it has nothing of its own to say
TRANSIENT = ('claude', 'claude · resume', 'claude - resume', UNNAMED)


def _title(pane):
    title = (pane.get('terminal_title_stripped') or '').strip()
    return '' if title.lower() in TRANSIENT else title


def resolve_all(panes, published):
    """Give each pane its session, one session to one pane.

    Two keys, the surer first: the title the pane carries, then the identity
    Herdr holds. A session taken by one pane is out of reach of the others.
    The directory answers for no pane, since a session that once ran there
    under another name would answer for it.
    """
    answer, claimed, names = {}, set(), {}

    def name_of(stamp, state):
        if state['session_id'] not in names:
            names[state['session_id']] = _named(stamp, state)
        return names[state['session_id']]

    def take(pane, state):
        answer[pane['pane_id']] = state
        claimed.add(state['session_id'])

    for pane in panes:                        # the title, freshest of its name
        title = _title(pane)
        if not title:
            continue
        for stamp, state in published:
            if state['session_id'] not in claimed \
                    and name_of(stamp, state) == title:
                take(pane, state)
                break

    for pane in panes:                        # what Herdr remembers
        if pane['pane_id'] in answer:
            continue
        sid = (pane.get('agent_session') or {}).get('value')
        for _, state in published:
            if state['session_id'] == sid and sid not in claimed:
                take(pane, state)
                break
    return answer


def project(cwd):
    """The directory of ~/.claude/projects where Claude Code keeps the
    transcripts of a cwd.

    Past 200 characters, Claude Code cuts the name and adds a hash of the
    path, which this name lacks. A caller that finds no transcript under it
    searches every project.
    """
    return re.sub(r'[^a-zA-Z0-9]', '-', cwd)


def sources_file():
    return os.path.join(os.environ.get('XDG_CONFIG_HOME')
                        or os.path.expanduser('~/.config'), 'herdr-claude-copy', 'sources')


def sources():
    """Where the finder looks: pairs of a projects root and a directory of
    payloads, or None for a root without one.

    The host paths come first, and each line of the sources file adds a
    root, then an optional directory, with `#` for a comment. A session in
    a container keeps its files elsewhere, and a host pane of the same
    workspace must still find its own.
    """
    config = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
    found = [(os.path.join(config, 'projects'), STATE)]
    try:
        with open(sources_file()) as fp:
            lines = fp.read().splitlines()
    except (OSError, ValueError):
        return found
    for line in lines:
        words = [os.path.expanduser(word) for word in line.split('#', 1)[0].split()]
        if words:
            found.append((words[0], words[1] if len(words) > 1 else None))
    return found


def _inside(top, path):
    """The real path of a file, or None if it is not under top once its links
    are followed."""
    top, real = os.path.realpath(top), os.path.realpath(path)
    return real if os.path.commonpath([top, real]) == top else None


def _under(root, folder, sid, strays):
    """The transcript of a session in a project directory of a root, or None.

    A container can write the payloads and the projects of its source, so
    each part is checked before it is joined, and the file must stay in
    the root. A link out of it could lead to any file of the user: its path
    goes to strays, for the refusal to name.
    """
    if not (isinstance(folder, str) and PROJECT.fullmatch(folder)
            and isinstance(sid, str) and UUID.fullmatch(sid)):
        return None
    path = os.path.join(root, folder, f'{sid}.jsonl')
    if not os.path.isfile(path):
        return None
    real = _inside(root, path)
    if not real:
        strays.append((path, root))
    return real


def plan(transcript):
    """The plan that a session put under review, as its file holds it, or ''.

    Claude Code keeps the plans beside the projects, in a directory that the
    session id names. The path that a transcript records is never opened,
    since a container can write the transcripts of its source. For the same
    reason, a link that leads out of the plans directory is refused.
    """
    for root, _ in sources():
        if not _inside(root, transcript):
            continue
        home = os.path.join(os.path.dirname(root.rstrip('/')), 'plans')
        sid = os.path.basename(transcript)[:-len('.jsonl')]
        path = _inside(home, os.path.join(home, f'{sid}-drafts', 'plan-for-review.md'))
        if not path or not os.path.isfile(path):
            return ''
        read, more = tail(path, PLAN_MOST)
        return '' if more else read.decode('utf-8', 'replace')
    return ''


def _payloads(places, strays):
    """The payloads of every source, newest first, each one pointing at its
    transcript under the root of its source.

    The path that a payload names is never opened: only its last two parts
    are kept, and they must name the session of the payload.
    """
    out = []
    for root, room in places:
        try:
            names = os.listdir(room) if room else []
        except OSError:
            continue
        for name in names:
            path = os.path.join(room, name)
            if not name.endswith('.raw.json') or not os.path.isfile(path):
                continue
            try:
                with open(path, 'rb') as fp:
                    blob = fp.read(PAYLOAD_MOST + 1)
                state = json.loads(blob) if len(blob) <= PAYLOAD_MOST else None
                stamp = os.path.getmtime(path)
            except (OSError, ValueError):
                continue
            if not isinstance(state, dict):
                continue
            sid = state.get('session_id')
            parts = str(state.get('transcript_path') or '').split('/')[-2:]
            if len(parts) < 2 or parts[1] != f'{sid}.jsonl':
                continue
            transcript = _under(root, parts[0], sid, strays)
            if transcript:
                out.append((stamp, dict(state, transcript_path=transcript)))
    out.sort(key=lambda pair: pair[0], reverse=True)
    return out


def _by_identity(root, cwd, sid, strays):
    """The transcript of a session id: in the project of the cwd, else in
    any project, since /cd moves a session to the project of its new cwd."""
    found = _under(root, project(cwd or ''), sid, strays)
    if found:
        return found
    try:
        folders = sorted(os.listdir(root))
    except OSError:
        return None
    return next(filter(None, (_under(root, folder, sid, strays) for folder in folders)),
                None)


def _nearest(root, cwd):
    """The project directory of a cwd under a root, or None.

    A cwd without a project takes that of its nearest parent, as `devcontainer
    exec` starts Claude at the top of the workspace.
    """
    here = cwd or ''
    while here and not os.path.isdir(os.path.join(root, project(here))):
        parent = os.path.dirname(here)
        here = parent if parent != here else ''
    return project(here) if here else None


def _recent(root, cwd):
    """The transcripts of the project of a cwd, written in the last day, as
    (written, project directory, session id).

    Only the dates are read: a project can hold hundreds of transcripts.
    """
    folder = _nearest(root, cwd)
    if not folder:
        return []
    since, found = time.time() - RENAMED_WITHIN, []
    try:
        entries = list(os.scandir(os.path.join(root, folder)))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.endswith('.jsonl'):
            continue
        try:
            written = entry.stat().st_mtime
        except OSError:
            continue
        if written >= since:
            found.append((written, folder, entry.name[:-len('.jsonl')]))
    return found


def _name(path):
    given, guessed = _names(path, FIND_WINDOW)
    return given or guessed


def _has_name(path):
    """Whether a transcript carries a name of any kind. Most carry one near
    their end, so the wide window is read only for those that do not."""
    return any(_names(path, NAME_WINDOW)) or bool(_name(path))


def _unclaimed(places, cwd, claimed, strays):
    """The transcripts of the project of a cwd, written in the last day,
    that no pane holds, newest first."""
    recent = [(written, root, folder, stem) for root, _ in places
              for written, folder, stem in _recent(root, cwd)]
    for _, root, folder, stem in sorted(recent, reverse=True):
        path = _under(root, folder, stem, strays) if stem not in claimed else None
        if path:
            yield path


class NoTranscript(Exception):
    """Why the finder gives up, in words that say what to do."""


def find(pane, panes):
    """The transcript of the session that a pane runs, for a reader that
    must not guess.

    The title decides, then the identity that Herdr holds: through the
    payloads first, then through the transcripts alone, for a user with no
    status line hook. The cwd only narrows the search, so a session that
    once ran there under another name never answers.

    If the title names no session, the identity decides alone: Claude Code
    can leave the title that the shell set.

    Claude Code gives a session a name only after a prompt that a person
    typed, so a session that another session prompts can have none.
    Without an identity, its cwd is its only key. The finder then takes
    the one transcript of the project that carries no name, and refuses
    when several carry none.
    """
    places, strays = sources(), []
    taken = resolve_all(panes, _payloads(places, strays))
    if pane['pane_id'] in taken:
        return taken[pane['pane_id']]['transcript_path']
    title = _title(pane)
    sid = (pane.get('agent_session') or {}).get('value')
    unnamed = (pane.get('terminal_title_stripped') or '').strip().lower() == UNNAMED
    if not title and not sid and not unnamed:
        raise NoTranscript('name this session with /rename, then press the key again')
    claimed = {state['session_id'] for state in taken.values()}

    held = None
    if sid and sid not in claimed:
        for root, _ in places:
            path = _by_identity(root, pane.get('cwd'), sid, strays)
            # after a /resume, Herdr still holds the identity of the session before
            if path and (not title or _name(path) == title):
                return path
            held = held or path

    if title:
        for path in _unclaimed(places, pane.get('cwd'), claimed, strays):
            if _name(path) == title:
                return path

    if unnamed and not sid:
        nameless = [path for path in _unclaimed(places, pane.get('cwd'), claimed, strays)
                    if not _has_name(path)]
        if len(nameless) == 1:
            return nameless[0]
        if nameless:
            raise NoTranscript('name this session with /rename, then press the key again: '
                               f'{len(nameless)} sessions of this project have no name')

    if held:
        return held

    if strays:
        path, root = strays[0]
        raise NoTranscript(f'check {path}: it resolves outside {root}')
    if title or sid:
        why = f'no transcript carries its {"name" if title else "id"}'
    else:
        why = 'no transcript of the last day lacks a name'
    # with a project for its cwd, the session may run on the host or in a container
    if any(_nearest(root, pane.get('cwd')) for root, _ in places):
        advice = 'name this session with /rename, or add its projects directory to'
    else:
        advice = 'add the projects directory of this session to'
    raise NoTranscript(f'{advice} {sources_file()}: {why}')


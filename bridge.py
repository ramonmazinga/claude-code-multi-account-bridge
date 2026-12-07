#!/usr/bin/env python3
"""claude-code-multi-account-bridge — converge the per-account Claude Code
session list across every account/org folder of one desktop install.

See README.md for the problem statement and docs/design.md for the spec.

======================================================================
EXTERNAL CONTRACTS THIS TOOL DEPENDS ON
======================================================================
Filesystem (POSIX / APFS / HFS+ / NTFS via os):
  * os.replace(src, dst) is atomic when src and dst are on the SAME
    filesystem. Guaranteed only if both live in the same directory, so the
    temp file is always created INSIDE the destination leaf, never in /tmp.
    A reader therefore sees either the whole old file or the whole new one.
  * os.replace() over an existing symlink replaces the LINK, it does not
    write through it. We still refuse such a destination outright, because
    replacing a link the user created is a surprise either way.
  * st_mtime is a float and loses precision on APFS (nanosecond stored
    resolution). Every comparison and every write-back therefore uses
    st_mtime_ns / os.utime(path, ns=(atime_ns, mtime_ns)), never the float
    form: float mtimes make equal timestamps compare unequal.
  * os.utime(..., ns=...) sets mtime AFTER the rename; the rename itself
    always stamps "now", so the order is write -> replace -> utime.
  * os.scandir() + DirEntry.is_dir(follow_symlinks=False) is the only
    directory test used, so a symlinked account/org directory is never
    descended into. os.path.realpath() is used in exactly ONE place — the
    state-directory-inside-the-sessions-root comparison in _is_inside — and
    never to resolve a write target. shutil.copytree(..., symlinks=True)
    copies links as links; its `ignore` callback is what leaves an
    unreadable record OUT of a backup instead of failing the whole backup.
  * os.link(temp, lock_path) fails with FileExistsError when something is
    already at lock_path, whatever kind of file it is. That one step is the
    whole locking primitive, and it publishes a lock file that already
    contains its owner's pid — a lock file created empty and filled in
    afterwards is readable, by a concurrent run, in its pidless state.
    st_ino identifies the file behind a name: a reclaim unlinks only the
    inode it judged stale, and a teardown only the inode it created.
    Hard links are POSIX (and work on NTFS); a filesystem without them
    makes the state directory unusable, which is reported as such.
  * A lock is reclaimed ONLY when its recorded pid is provably gone:
    os.kill(pid, 0) delivers no signal and raises ProcessLookupError for a
    dead process, while PermissionError means the process exists under
    another user, so the lock stands. A live owner's lock is never stolen.
    Pids are REUSED, so a stale lock whose number now belongs to some
    unrelated process reads as live — see the README's troubleshooting.
  * os.access(dir, W_OK | X_OK) is what finds a leaf that cannot be written
    into BEFORE anything is planned for it. It cannot promise a write will
    succeed (permissions change, ACLs, races), so the apply-time guards and
    the error counting stay exactly as they were.
  * A case-INSENSITIVE filesystem (APFS, HFS+) makes local_<UUID>.json and
    local_<uuid>.json one file; a case-SENSITIVE one makes them two. Ids are
    therefore folded for identity, while every path is built from the
    basename the directory listing gave — see FileEntry.name.
  * fsync() on a directory file descriptor makes the rename itself durable.
    Not every filesystem supports it, so a failure there is ignored: the
    bytes are already in place.
  * shutil.copytree() raises shutil.Error (an OSError subclass) collecting
    per-file failures, with the tree HALF copied; one unreadable file is
    enough. shutil.rmtree()'s onerror callback is deprecated from 3.12 and
    onexc does not exist before it, so neither is used: a tree is made
    writable with an explicit chmod walk before a plain rmtree.
  * Directory mtimes change when entries are added/removed, so tree
    snapshots in tests compare file bytes and mtimes, and treat directory
    mtimes as incidental.

launchd (macOS only):
  * A per-user LaunchAgent lives in ~/Library/LaunchAgents/<label>.plist.
  * Load:   launchctl bootstrap gui/<uid> <plist path>
  * Unload: launchctl bootout   gui/<uid>/<label>
  * Query:  launchctl print     gui/<uid>/<label>   (non-zero => not loaded)
    <uid> is os.getuid(); "gui/<uid>" is the per-login-session domain.
  * WatchPaths fires the job when a watched directory's contents change;
    ThrottleInterval is the minimum seconds between launches (5 here);
    StartInterval additionally starts the job every N seconds (60 here).
  * StandardOutPath / StandardErrorPath are opened in APPEND mode, so a log
    trimmed in place (truncated, never replaced) goes on being written at its
    new end by the running job.
  * plist files are XML with the -//Apple//DTD PLIST 1.0//EN doctype;
    plistlib.dumps() emits exactly that, so the XML is correct by
    construction rather than by string templating.
  * launchctl is only ever invoked through an injectable runner, so tests
    never touch the real launchd domain.

Claude desktop app (observed layout, see docs/design.md):
  * <userData>/claude-code-sessions/<accountUuid>/<orgUuid>/ holds
    local_<sessionId>.json records and deleted_<sessionId> tombstones.
  * The app reads that folder when an account loads and does not watch it,
    so a merged list appears on the next account switch or relaunch.
  * Transcripts live outside userData and are already account-independent.
"""

import argparse
import collections
import contextlib
import datetime
import hashlib
import json
import logging
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys

__version__ = "0.2.2"

SESSIONS_DIRNAME = "claude-code-sessions"
LABEL = "com.claude-code-multi-account-bridge"
RECORD_PREFIX = "local_"
RECORD_SUFFIX = ".json"
TOMBSTONE_PREFIX = "deleted_"
THROTTLE_INTERVAL = 5
# A periodic floor: the app reads its folder on account load, which writes
# nothing, so a switch after a quiet stretch needs a run that no WatchPaths
# event triggers. A converged tree costs a run nothing (no writes, no backup).
START_INTERVAL = 60

# Every "we could not read this" reason starts with this word, and nothing else
# does: the backup skips exactly those paths (R2-NB2), so the prefix is a
# contract between read_leaf/_read_entry and unreadable_paths().
UNREADABLE_REASON = "unreadable"

# A session record is a few kB of JSON. Anything past this is not a record we
# are willing to load into memory, and refusing to read it also means refusing
# to judge it: the id is blocked for the whole run rather than overwritten.
MAX_RECORD_BYTES = 8 * 1024 * 1024

LOGGER = logging.getLogger("bridge")

# What a cached digest must look like: anything else in its place is a damaged
# cache entry, and an entry whose digest is wrong would make a stale copy look
# already in sync.
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_uuid(name):
    return bool(UUID_RE.match(name))


# ---------------------------------------------------------------- discovery

def discover_leaves(root):
    """Return sorted absolute paths of every <account>/<org> leaf under root.

    Exactly two levels deep, both names canonical UUIDs, both real
    directories. Symlinks are skipped and never followed. A missing root is
    a clean empty result, not an error.
    """
    leaves = []
    for account in _child_dirs(root):
        for org in _child_dirs(account):
            leaves.append(org)
    return sorted(leaves)


def _child_dirs(parent):
    """Real, UUID-named subdirectories of parent (symlinks excluded)."""
    try:
        with os.scandir(parent) as entries:
            children = list(entries)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []
    out = []
    for entry in children:
        if not is_uuid(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        out.append(entry.path)
    return sorted(out)


# ------------------------------------------------------------- leaf reading

class FileEntry(object):
    """One on-disk file the bridge cares about.

    `name` is the BASENAME as the directory listing gave it. Session ids are
    case-folded for identity (APFS is case-insensitive, so two cases are one
    file there), but on a case-SENSITIVE filesystem the folded id is not the
    file name, and a path built from it points at nothing (R2-B2). Equality
    compares digest, size and mtime only: `name` says where this copy lives,
    not what it is.

    The planner needs only what the parse yields — whether it is a JSON object,
    its lastActivityAt, its own id — plus the digest; those come from the
    parse cache for a file that has not changed. The bytes are needed only for
    a winner that must be copied, so such an entry (`from_cache`) loads them
    LAZILY, and only if the file still has the stat signature and digest it was
    cached with. Otherwise `content` is None: the file changed under us, and
    the caller must not write anything for it this run.
    """

    __slots__ = ("_content", "mtime_ns", "name", "path", "size", "signature",
                 "_digest", "is_object", "activity", "claimed_id")

    def __init__(self, content, mtime_ns, parsed=None, name=None):
        self._content = content
        self.mtime_ns = mtime_ns
        self.name = name
        self.path = None
        self.size = len(content)
        self.signature = None
        self._digest = None
        self.is_object = parsed is not None
        self.activity = _activity(parsed) if parsed is not None else NO_ACTIVITY
        claimed = parsed.get(ID_FIELD) if parsed is not None else None
        self.claimed_id = claimed if isinstance(claimed, str) else None

    @classmethod
    def from_cache(cls, path, name, signature, digest, is_object, activity,
                   claimed_id):
        """An entry whose bytes stay on disk until somebody needs them."""
        entry = cls.__new__(cls)
        entry._content = None
        entry.size, entry.mtime_ns = signature[0], signature[1]
        entry.name = name
        entry.path = path
        entry.signature = signature
        entry._digest = digest
        entry.is_object = is_object
        entry.activity = activity
        entry.claimed_id = claimed_id
        return entry

    @property
    def digest(self):
        if self._digest is None:
            self._digest = hashlib.sha256(self._content).hexdigest()
        return self._digest

    @property
    def content(self):
        """The bytes, or None when the file no longer is the one we planned on."""
        if self._content is None and self.path is not None:
            self._content = _load_verified(self.path, self.signature,
                                           self._digest)
        return self._content

    @property
    def parsed(self):
        """The record as a dict, parsed on demand (None if not a JSON object)."""
        if not self.is_object:
            return None
        content = self.content
        return None if content is None else json.loads(content.decode("utf-8"))

    def __eq__(self, other):
        return (isinstance(other, FileEntry)
                and self.digest == other.digest
                and self.size == other.size
                and self.mtime_ns == other.mtime_ns)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash((self.digest, self.size, self.mtime_ns))

    def __repr__(self):
        return "FileEntry(len=%d, mtime_ns=%d, parsed=%s, name=%r)" % (
            self.size, self.mtime_ns, self.is_object, self.name)


def _stat_signature(st):
    """What says a file is still the one we read: any write moves ctime."""
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


def _load_verified(path, signature, digest):
    """The bytes at path if it still matches signature and digest, else None.

    The fstat is of the handle we read through, so a file replaced (or a
    symlink swapped in) after the listing shows up as a different inode, and
    the digest catches a write that landed while we were reading.
    """
    try:
        with open(path, "rb") as handle:
            if _stat_signature(os.fstat(handle.fileno())) != tuple(signature):
                return None
            content = handle.read()
    except OSError:
        return None
    if hashlib.sha256(content).hexdigest() != digest:
        return None
    return content


class LeafState(object):
    """Everything the bridge knows about one <account>/<org> leaf.

    `blocked` maps a PATH we can neither read nor write (a directory or a
    symlink wearing a record/tombstone name, an unreadable or oversize file)
    to the reason. The planner emits no write and no delete for such a path,
    which is what makes the plan converge instead of proposing the same
    impossible write on every run.

    `blocked_ids` maps a SESSION ID that must not be written anywhere this run
    to the reason: we hold a copy of that id we could not read, so we cannot
    know it is not the newest one, and writing another leaf's copy over it
    would be data loss.

    `ignored` maps a path whose name only looks like ours (local_/deleted_
    with something that is not a canonical UUID) to the reason.

    `leaf_blocked` is the reason the LEAF DIRECTORY itself may not be written
    into (P2-1/P2-2: it is not readable, or not writable). Its records still
    take part in the merge as SOURCES — an unwritable leaf can still hold the
    newest copy — but the planner emits no write, no delete and no tombstone
    copy INTO it. Without this a 0555 leaf kept the plan non-empty for ever:
    a backup on every run (a change set, once a day a full copy), shredding
    the backup ring.
    """

    __slots__ = ("path", "records", "tombstones", "blocked", "blocked_ids",
                 "ignored", "leaf_blocked")

    def __init__(self, path, records=None, tombstones=None, blocked=None,
                 blocked_ids=None, ignored=None, leaf_blocked=None):
        self.path = path
        self.records = records if records is not None else {}
        self.tombstones = tombstones if tombstones is not None else {}
        self.blocked = blocked if blocked is not None else {}
        self.blocked_ids = blocked_ids if blocked_ids is not None else {}
        self.ignored = ignored if ignored is not None else {}
        self.leaf_blocked = leaf_blocked

    def record_path(self, session_id):
        """Where this leaf's copy of local_<id>.json really is.

        The on-disk basename when this leaf holds the id, the canonical
        lower-cased name when it does not (nothing is there to disagree with).
        Every path the planner emits for this leaf goes through here or through
        tombstone_path, so a case-sensitive filesystem cannot be addressed with
        a name that is not on it (R2-B2).
        """
        return os.path.join(
            self.path, _on_disk_name(self.records, session_id, record_name))

    def tombstone_path(self, session_id):
        """Where this leaf's copy of deleted_<id> really is (see record_path)."""
        return os.path.join(
            self.path, _on_disk_name(self.tombstones, session_id, tombstone_name))

    def __repr__(self):
        return ("LeafState(%s, records=%d, tombstones=%d, blocked=%d, "
                "ignored=%d, leaf_blocked=%r)") % (
                    self.path, len(self.records), len(self.tombstones),
                    len(self.blocked), len(self.ignored), self.leaf_blocked)


def _on_disk_name(table, session_id, canonical):
    """The listed basename of this leaf's copy, else the canonical name."""
    entry = table.get(session_id)
    if entry is not None and entry.name:
        return entry.name
    return canonical(session_id)


def record_name(session_id):
    return RECORD_PREFIX + session_id + RECORD_SUFFIX


def tombstone_name(session_id):
    return TOMBSTONE_PREFIX + session_id


def record_id(filename):
    """Session id if filename is exactly local_<uuid>.json, else None.

    The id is lower-cased: APFS and HFS+ are case-insensitive, so
    local_<UUID>.json and local_<uuid>.json are ONE file there, and treating
    them as two session ids would make the plan fight itself.
    """
    if not filename.startswith(RECORD_PREFIX) or not filename.endswith(RECORD_SUFFIX):
        return None
    session_id = filename[len(RECORD_PREFIX):-len(RECORD_SUFFIX)]
    return session_id.lower() if is_uuid(session_id) else None


def tombstone_id(filename):
    """Session id if filename is exactly deleted_<uuid>, else None (lowered)."""
    if not filename.startswith(TOMBSTONE_PREFIX):
        return None
    session_id = filename[len(TOMBSTONE_PREFIX):]
    return session_id.lower() if is_uuid(session_id) else None


def looks_like_ours(filename):
    """True for a name that wears our prefixes but need not be a valid id."""
    return ((filename.startswith(RECORD_PREFIX)
             and filename.endswith(RECORD_SUFFIX))
            or filename.startswith(TOMBSTONE_PREFIX))


def read_leaf(leaf, cache=None):
    """Read one leaf. Only local_<uuid>.json and deleted_<uuid> are read.

    An entry that cannot be read or written is recorded in `blocked` rather
    than silently skipped (see LeafState); a name that only looks like ours
    lands in `ignored`. Records that do not parse as a JSON object are read
    normally and keep parsed=None. With a ParseCache, a file whose stat
    signature is unchanged is neither opened nor parsed.
    """
    state = LeafState(leaf)
    try:
        with os.scandir(leaf) as entries:
            children = list(entries)
    except PermissionError as error:
        # P2-2: this used to read as "records=0", i.e. "in sync", with no
        # warning at all — and every id then looked ABSENT here, so the planner
        # proposed writes into a directory it cannot even list, on every run.
        state.leaf_blocked = "%s directory: %s" % (UNREADABLE_REASON, error)
        LOGGER.warning("cannot read the leaf %s: %s; nothing will be read from "
                       "or written into it", leaf, error)
        return state
    except (FileNotFoundError, NotADirectoryError):
        return state
    # P2-1: creating the temp file needs write AND execute on the folder. A
    # 0555 leaf used to fail every single write, on every run, so the plan
    # never converged: a full backup each time (back when every writing run
    # made one, ten runs filled the ring of ten) plus a temp file churned in
    # the folder the app reads, which re-fires WatchPaths. Its records are
    # still read: it may hold the newest.
    if not os.access(leaf, os.W_OK | os.X_OK):
        state.leaf_blocked = ("not writable: no write/execute permission on "
                              "the folder")
        LOGGER.warning("cannot write into the leaf %s: %s; its records still "
                       "take part as sources, but nothing will be written "
                       "into it", leaf, state.leaf_blocked)
    return _read_entries(state, sorted(children, key=lambda e: e.name), cache)


AMBIGUOUS_CASE = ("two names in this folder differ only in case for one "
                  "session id: which one the app reads is unknowable")


def _read_entries(state, entries, cache=None):
    """Classify one leaf's directory entries into the LeafState.

    Split out from read_leaf so the case-sensitive-filesystem behaviour can be
    exercised on a case-insensitive one (R2-B2): the entries are the only input.
    """
    ambiguous = {True: set(), False: set()}
    # id -> the path we accepted it from, per kind, so an ambiguous pair blocks
    # the path we actually read and not one rebuilt from a name.
    accepted = {True: {}, False: {}}
    for entry in entries:
        session_id = record_id(entry.name)
        is_record = session_id is not None
        if not is_record:
            session_id = tombstone_id(entry.name)
        if session_id is None:
            if looks_like_ours(entry.name):
                state.ignored[entry.path] = "name is not a canonical UUID"
            continue
        if entry.is_symlink():
            state.blocked[entry.path] = "symlink: never followed, never written through"
            continue
        if not entry.is_file(follow_symlinks=False):
            state.blocked[entry.path] = _not_a_regular_file_reason(entry.path)
            continue
        table = state.records if is_record else state.tombstones
        # R2-B2: two names for one id, only possible on a case-sensitive
        # filesystem. We cannot tell which one the app reads, so we touch
        # NEITHER: both are blocked, which also keeps the plan convergent.
        if session_id in ambiguous[is_record]:
            state.blocked[entry.path] = AMBIGUOUS_CASE
            LOGGER.warning("%s: %s", AMBIGUOUS_CASE, entry.path)
            continue
        if session_id in table:
            ambiguous[is_record].add(session_id)
            for path in (accepted[is_record][session_id], entry.path):
                state.blocked[path] = AMBIGUOUS_CASE
                LOGGER.warning("%s: %s", AMBIGUOUS_CASE, path)
            del table[session_id]
            continue
        item, reason = _read_entry(entry.path, parse=is_record, name=entry.name,
                                   cache=cache)
        if item is None:
            # We hold a copy of this id we cannot read: block the id as well as
            # the path, so no other leaf's copy is written over it.
            state.blocked[entry.path] = reason
            state.blocked_ids[session_id] = reason
            continue
        table[session_id] = item
        accepted[is_record][session_id] = entry.path
    return state


def _not_a_regular_file_reason(path):
    """Why a non-regular entry is blocked — saying so when it is UNREADABLE.

    Measured: a DIRECTORY wearing a record's name with no read permission is
    blocked either way, but the backup could not copy it, so the run failed and
    applied nothing on EVERY run — the permanent no-op R2-NB2 exists to kill.
    What decides whether the backup can step around a blocked path is whether it
    can be read, not whether it is a file or a directory: a readable one is
    copied normally, which keeps the backup complete.
    """
    unreadable = not os.access(path, os.R_OK) or (
        os.path.isdir(path) and not os.access(path, os.X_OK))
    if unreadable:
        return "%s: not a regular file, and it cannot be read" % UNREADABLE_REASON
    return "not a regular file"


def _read_entry(path, parse=True, name=None, cache=None):
    """(FileEntry, None) on success, (None, reason) when it must be blocked."""
    try:
        st = os.lstat(path)
        if st.st_size > MAX_RECORD_BYTES:
            reason = "larger than the %d byte cap (%d bytes)" % (
                MAX_RECORD_BYTES, st.st_size)
            LOGGER.warning("not reading %s: %s", path, reason)
            return None, reason
        signature = _stat_signature(st)
        if cache is not None:
            hit = cache.lookup(path, signature, parse, name)
            if hit is not None:
                return hit, None
        with open(path, "rb") as fh:
            content = fh.read()
            # Only a file that did not move while we read it may be cached: a
            # signature paired with bytes from another version would be
            # trusted, unread, on every later run.
            settled = _stat_signature(os.fstat(fh.fileno())) == signature
    except OSError as error:
        LOGGER.warning("cannot read %s: %s", path, error)
        return None, "%s: %s" % (UNREADABLE_REASON, error)
    if not parse:
        item = FileEntry(content, st.st_mtime_ns, None, name)
    else:
        item = _load_from_bytes(content, st.st_mtime_ns, name=name)
    if cache is not None and settled:
        cache.store(path, signature, parse, item)
    return item, None


def _load_from_bytes(content, mtime_ns, name=None):
    """Build a FileEntry, parsing content as a JSON object if it is one."""
    try:
        candidate = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        candidate = None
    parsed = candidate if isinstance(candidate, dict) else None
    return FileEntry(content, mtime_ns, parsed, name)


# --------------------------------------------------------------- parse cache

# While any session is open the app rewrites a record every few seconds, so the
# agent runs every THROTTLE_INTERVAL; reading and parsing every record of every
# leaf made each of those runs cost seconds of CPU for the one file that moved.
PARSE_CACHE_FILENAME = "parse-cache.json"
PARSE_CACHE_FORMAT = 1


class ParseCache(object):
    """What reading each record yielded, keyed by path and stat signature.

    `old` is what the file on disk said; `new` collects exactly the entries
    this run saw, so a file that is gone drops out by itself. Only an
    --execute run under the lock ever writes it back (save_parse_cache).
    """

    __slots__ = ("old", "new")

    def __init__(self, entries=None):
        self.old = entries if entries is not None else {}
        self.new = {}

    def lookup(self, path, signature, parse, name):
        """A lazy FileEntry when path is cached with this signature, else None.

        Any entry of an unexpected shape is a miss, never an error: the worst
        a bad cache may cost is a full read.
        """
        raw = self.old.get(path)
        if raw is None:
            return None
        try:
            (size, mtime_ns, ctime_ns, ino, cached_parse, digest, is_object,
             activity, claimed_id) = raw
            if [size, mtime_ns, ctime_ns, ino] != list(signature):
                return None
            if (cached_parse is not bool(parse) or not isinstance(digest, str)
                    or not SHA256_HEX_RE.match(digest)
                    or not isinstance(is_object, bool)
                    or not (activity is None or isinstance(activity, float))
                    or not (claimed_id is None or isinstance(claimed_id, str))):
                return None
        except (TypeError, ValueError):
            return None
        self.new[path] = raw
        return FileEntry.from_cache(
            path, name, tuple(signature), digest, is_object,
            NO_ACTIVITY if activity is None else activity, claimed_id)

    def store(self, path, signature, parse, item):
        # -inf is not JSON; None stands for "no usable lastActivityAt".
        activity = None if item.activity == NO_ACTIVITY else item.activity
        self.new[path] = list(signature) + [
            bool(parse), item.digest, item.is_object, activity, item.claimed_id]

    def forget(self, paths):
        for path in paths:
            self.new.pop(path, None)

    def changed(self):
        # Compared as serialised text, so a NaN activity (json.loads accepts
        # one) does not read as a change on every run.
        return _dump_entries(self.new) != _dump_entries(self.old)


def _dump_entries(entries):
    return json.dumps(entries, sort_keys=True)


def load_parse_cache(state_dir):
    """The cache in state_dir, or an empty one. Never raises.

    Missing, unreadable, corrupt, another format or another version of this
    tool all mean "no cache": a full read, exactly as before the cache existed.
    """
    path = os.path.join(state_dir, PARSE_CACHE_FILENAME)
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return ParseCache()
    if (not isinstance(data, dict)
            or data.get("format") != PARSE_CACHE_FORMAT
            or data.get("version") != __version__
            or not isinstance(data.get("entries"), dict)):
        return ParseCache()
    return ParseCache(data["entries"])


def save_parse_cache(state_dir, cache):
    """Write the cache atomically, and only when it changed. Never raises.

    Called only from an --execute run, which holds the lock: that is what makes
    one fixed temp name safe, and a killed run's leftover is simply overwritten.
    The state directory is never created for it.
    """
    if not cache.changed():
        return False
    path = os.path.join(state_dir, PARSE_CACHE_FILENAME)
    temp = path + ".tmp"
    payload = json.dumps({"format": PARSE_CACHE_FORMAT, "version": __version__,
                          "entries": cache.new}, sort_keys=True)
    try:
        with open(temp, "wb") as handle:
            handle.write(payload.encode("utf-8"))
        os.replace(temp, path)
    except OSError as error:
        # The cache only saves time: losing it costs one full read next run.
        LOGGER.debug("could not save the parse cache %s: %s", path, error)
        _unlink_quietly(temp)
        return False
    return True


def refresh_parse_cache(cache, paths):
    """Re-read the files this run just wrote or deleted into the cache.

    Without this the very next run would find them all changed and rewrite the
    cache, although nothing happened in between. They go through the ordinary
    read, so what is stored is exactly what that next run would store.
    """
    cache.forget(paths)
    for path in paths:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        _read_entry(path, parse=record_id(os.path.basename(path)) is not None,
                    name=os.path.basename(path), cache=cache)


class RunResult(object):
    """Minimal stand-in for subprocess.CompletedProcess."""

    __slots__ = ("returncode", "stdout", "stderr")

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# ------------------------------------------------------------------ planning

class _Absent(object):
    """The sentinel for 'this destination did not exist when we planned'."""

    __slots__ = ()

    def __repr__(self):
        return "ABSENT"


ABSENT = _Absent()

# `expected` is the destination's state when the plan was made: ABSENT, or
# (mtime_ns, sha256 hexdigest). It has NO default on purpose — every writer
# must say what it expects to overwrite, so a hand-built Write cannot silently
# take the "it changed under us" branch.
Write = collections.namedtuple("Write", "dest content mtime_ns source kind expected")
Delete = collections.namedtuple("Delete", "path session_id source")

NO_ACTIVITY = float("-inf")

# The record's own copy of its session id. The filename is authoritative (it is
# what the app reads the folder by), so a disagreement is reported, not acted
# on. Only this one key is checked: `cliSessionId` is the CLI transcript id and
# may legitimately differ from the record's session id.
ID_FIELD = "id"


class Plan(collections.namedtuple(
        "Plan",
        "leaves writes tombstone_copies deletes records_seen parse_failures "
        "blocked blocked_leaves ignored id_mismatches")):
    """An immutable description of what a sync would do. Compares by value."""

    __slots__ = ()

    def is_empty(self):
        return not (self.writes or self.tombstone_copies or self.deletes)

    def counts(self):
        return {
            "leaves": len(self.leaves),
            "records_seen": self.records_seen,
            "copies_written": len(self.writes),
            "records_deleted": len(self.deletes),
            "tombstones_copied": len(self.tombstone_copies),
            "parse_failures": len(self.parse_failures),
            "blocked": len(self.blocked),
            "blocked_leaves": len(self.blocked_leaves),
            "ignored": len(self.ignored),
            "id_mismatches": len(self.id_mismatches),
        }


def _activity(parsed):
    """lastActivityAt as a comparable number; absent or junk sorts lowest."""
    value = parsed.get("lastActivityAt")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return NO_ACTIVITY
    return float(value)


def _winner_content(winner, source):
    """The winner's bytes, or None (logged) when its file changed under us.

    A cached entry's bytes are read only now; if the file is no longer the one
    that won, copying either version would be wrong — the old bytes are gone,
    the new ones were never judged — so that id gets nothing this run, and the
    change that moved it re-fires the agent anyway.
    """
    content = winner.content
    if content is None:
        LOGGER.warning("not copying %s this run: it changed since it was "
                       "read", source)
    return content


def plan_sync(leaf_states):
    """Merge: leaf states in, a Plan out. Writes nothing.

    The only IO is loading the bytes of a cached winner that has to be copied
    (see FileEntry); everything else is decided from what was read.

    Rules (docs/design.md):
      * union by session id; winner = newest mtime_ns, then larger
        lastActivityAt, then larger sha256 of the bytes (determinism only);
      * records that do not parse as a JSON object are never candidates and
        are never deleted, but are counted and may be overwritten by a
        winner from another leaf;
      * a tombstone anywhere deletes local_<id>.json in every leaf, is
        copied byte-for-byte into every leaf that lacks it, and suppresses
        every write of that id;
      * a blocked path gets neither a write nor a delete, and a blocked id
        gets no record write in any leaf, so the plan converges instead of
        proposing an impossible action on every run;
      * a blocked LEAF (unreadable or unwritable directory) is written into by
        nothing at all, while the records it did yield still take part as
        sources.
    """
    states = sorted(leaf_states, key=lambda state: state.path)
    leaves = tuple(state.path for state in states)
    # The leaves that may actually be written into. Everything else still reads.
    writable = [state for state in states if state.leaf_blocked is None]

    blocked = {}
    blocked_leaves = {}
    ignored = {}
    blocked_ids = {}
    for state in states:
        blocked.update(state.blocked)
        ignored.update(state.ignored)
        blocked_ids.update(state.blocked_ids)
        if state.leaf_blocked is not None:
            blocked_leaves[state.path] = state.leaf_blocked

    parse_failures = []
    id_mismatches = []
    for state in states:
        for session_id, item in sorted(state.records.items()):
            path = state.record_path(session_id)
            if not item.is_object:
                parse_failures.append(path)
                continue
            claimed = item.claimed_id
            if claimed is not None and claimed.lower() != session_id:
                id_mismatches.append(path)

    tombstoned = sorted({sid for state in states for sid in state.tombstones})
    deletes = []
    tombstone_copies = []
    for session_id in tombstoned:
        holders = [(state, state.tombstones[session_id])
                   for state in states if session_id in state.tombstones]
        source_state, winner = max(
            holders, key=lambda pair: (pair[1].mtime_ns, pair[1].digest))
        source = source_state.tombstone_path(session_id)
        copy_dests = []
        for state in writable:
            doomed = state.record_path(session_id)
            if session_id in state.records and doomed not in blocked:
                deletes.append(Delete(doomed, session_id, source))
            copy_dest = state.tombstone_path(session_id)
            if session_id not in state.tombstones and copy_dest not in blocked:
                copy_dests.append(copy_dest)
        # The deletes stand even so: a tombstone is final, whatever its bytes.
        content = _winner_content(winner, source) if copy_dests else None
        if content is not None:
            tombstone_copies.extend(
                Write(dest, content, winner.mtime_ns, source, "tombstone",
                      ABSENT)
                for dest in copy_dests)

    writes = []
    records_seen = 0
    live_ids = {sid for state in states for sid in state.records} - set(tombstoned)
    for session_id in sorted(live_ids):
        candidates = [(state, state.records[session_id]) for state in states
                      if session_id in state.records
                      and state.records[session_id].is_object]
        if not candidates:
            continue
        records_seen += 1
        if session_id in blocked_ids:
            continue
        source_state, winner = max(candidates, key=lambda pair: (
            pair[1].mtime_ns, pair[1].activity, pair[1].digest))
        source = source_state.record_path(session_id)
        pending = []
        for state in writable:
            dest = state.record_path(session_id)
            if dest == source or dest in blocked:
                continue
            current = state.records.get(session_id)
            if current is not None and current == winner:
                continue
            expected = (ABSENT if current is None
                        else (current.mtime_ns, current.digest))
            pending.append((dest, expected))
        content = _winner_content(winner, source) if pending else None
        if content is not None:
            writes.extend(Write(dest, content, winner.mtime_ns, source,
                                "record", expected)
                          for dest, expected in pending)

    return Plan(
        leaves=leaves,
        writes=tuple(sorted(writes, key=lambda w: w.dest)),
        tombstone_copies=tuple(sorted(tombstone_copies, key=lambda w: w.dest)),
        deletes=tuple(sorted(deletes, key=lambda d: d.path)),
        records_seen=records_seen,
        parse_failures=tuple(sorted(parse_failures)),
        blocked=tuple(sorted(blocked.items())),
        blocked_leaves=tuple(sorted(blocked_leaves.items())),
        ignored=tuple(sorted(ignored.items())),
        id_mismatches=tuple(sorted(id_mismatches)),
    )


# ------------------------------------------------------------------- applying

TEMP_PREFIX = ".bridge-tmp-"
BACKUPS_DIRNAME = "backups"
LOCK_FILENAME = "bridge.lock"
BACKUPS_KEPT = 1
# One full copy of the tree a day; every other writing run saves only the files
# it is about to overwrite or delete, in a `<stamp>-changes` folder. A full copy
# per run made a busy day's ring cover minutes, at the tree's size each time.
FULL_BACKUP_INTERVAL = datetime.timedelta(hours=24)
CHANGES_SUFFIX = "-changes"
CHANGES_KEPT = 200
# Fixed width and UTC, so plain name order is chronological order.
STAMP_FORMAT = "%Y%m%dT%H%M%S%fZ"
STAMP_RE = re.compile(r"^[0-9]{8}T[0-9]{12}Z$")
# A backup is copied under this prefix and renamed to its stamp only once the
# copy is complete, so a run killed partway never leaves a half copy that looks
# like a backup; the next prune removes the leftover.
PARTIAL_PREFIX = ".partial-"

SyncResult = collections.namedtuple(
    "SyncResult", "plan backup applied backup_skipped")

# What take_backup or backup_changes made: the directory (None when nothing
# needed saving), and how many paths it deliberately left out because discovery
# had already reported them as unreadable (R2-NB2; always 0 for a change set).
Backup = collections.namedtuple("Backup", "path skipped")


def empty_applied(errors=0):
    """The applied-counts dict with nothing done (and optionally one failure)."""
    return {"copies_written": 0, "tombstones_copied": 0, "records_deleted": 0,
            "skipped": 0, "errors": errors}


def default_state_dir():
    return os.path.join(os.path.expanduser("~"), ".claude-code-multi-account-bridge")


def gather(root, cache=None):
    """Read every leaf under root into LeafState objects."""
    return [read_leaf(leaf, cache) for leaf in discover_leaves(root)]


def apply_plan(plan):
    """Perform the plan's IO. Returns the counts actually applied.

    Every write is temp-file + atomic rename inside the destination leaf,
    followed by os.utime to the winner's mtime. A destination that is a
    symlink is refused, never written through. A delete is refused unless
    the basename is exactly local_<uuid>.json.

    The stale-temp-file sweep is NOT done here: it belongs to the whole
    --execute run, including one with an empty plan (see sync_once).
    """
    applied = empty_applied()
    for write in plan.tombstone_copies:
        _apply_write(write, applied, "tombstones_copied")
    for delete in plan.deletes:
        _apply_delete(delete, applied)
    for write in plan.writes:
        _apply_write(write, applied, "copies_written")
    return applied


def sweep_stale_temp_files(leaves):
    """Remove leftover `.bridge-tmp-*` files from EVERY leaf that was read.

    A run killed mid-write leaves one behind, in the very folder the desktop app
    reads, and nothing else would ever clean it up.

    Called ONLY from sync_once's --execute path, which runs under the lock —
    that is what makes removing a file another process created safe — and there
    it runs BEFORE the backup and whether or not there is anything to apply
    (P2-3: living inside apply meant a converged tree, which is the normal
    state, never swept at all). Do not call it from `status` or the dry-run
    path: those hold no lock, so a temp file there may belong to a live run.
    Only regular files whose name starts with the prefix are touched: never a
    directory, never a symlink.
    """
    removed = []
    for leaf in leaves:
        try:
            with os.scandir(leaf) as entries:
                children = list(entries)
        except OSError:
            continue
        for entry in children:
            if not entry.name.startswith(TEMP_PREFIX):
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            LOGGER.warning("removing a stale temp file left by an interrupted "
                           "run: %s", entry.path)
            if _unlink_quietly(entry.path):
                removed.append(entry.path)
    return removed


def _dest_pre_state(path):
    """The destination's state RIGHT NOW, in the shape of Write.expected.

    ABSENT when it does not exist, (mtime_ns, sha256) for a readable regular
    file within the size cap, and None for anything else (unreadable, a
    directory, a symlink, oversize). None never compares equal to an
    `expected`, so an unexpected destination is always refused rather than
    guessed at.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ABSENT
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RECORD_BYTES:
        return None
    try:
        with open(path, "rb") as handle:
            content = handle.read()
    except OSError:
        return None
    return (st.st_mtime_ns, hashlib.sha256(content).hexdigest())


def _describe_state(state):
    if state is ABSENT:
        return "absent"
    if state is None:
        return "unreadable, oversize or not a regular file"
    return "mtime_ns=%d sha256=%s" % (state[0], state[1][:12])


def _apply_write(write, applied, counter):
    parent = os.path.dirname(write.dest)
    if os.path.islink(parent) or not os.path.isdir(parent):
        LOGGER.warning("skipping %s: destination directory is not a real directory",
                       write.dest)
        applied["skipped"] += 1
        return
    if os.path.islink(write.dest):
        LOGGER.warning("skipping %s: destination is a symlink, refusing to write "
                       "through it", write.dest)
        applied["skipped"] += 1
        return
    # B1: the app may have written a NEWER copy between the plan and now.
    # Overwriting it would lose it AND stamp the older winner's mtime, hiding
    # the loss from every later run. Deletes are deliberately NOT re-checked: a
    # tombstone is final and session ids are never reused.
    current = _dest_pre_state(write.dest)
    if current != write.expected:
        LOGGER.warning("skipping %s: it changed since the plan was made "
                       "(expected %s, found %s); the copy on disk is kept",
                       write.dest, _describe_state(write.expected),
                       _describe_state(current))
        applied["skipped"] += 1
        return
    temp = os.path.join(parent, TEMP_PREFIX + "%d-%s" % (
        os.getpid(), os.path.basename(write.dest)))
    try:
        with open(temp, "wb") as handle:
            handle.write(write.content)
            handle.flush()
            os.fsync(handle.fileno())
        # N11: an overwrite must not change the destination's permissions. The
        # temp file was created with the process umask, which is usually wider.
        if write.expected is not ABSENT:
            _copy_mode(write.dest, temp)
        os.replace(temp, write.dest)
    except OSError as error:
        LOGGER.error("failed to write %s: %s", write.dest, error)
        applied["errors"] += 1
        _unlink_quietly(temp)
        return
    # The bytes are in place from here on: the copy counts even if the mtime
    # or the directory sync do not work out.
    applied[counter] += 1
    LOGGER.debug("wrote %s (%s) from %s", write.dest, write.kind, write.source)
    try:
        os.utime(write.dest, ns=(write.mtime_ns, write.mtime_ns))
    except OSError as error:
        # N2: the copy landed but kept the rename's "now" mtime, which makes it
        # look like the NEWEST copy of that id and win the next merge. Loud, and
        # non-zero exit, precisely because the bytes did land.
        LOGGER.error("wrote %s but could not restore its mtime (%s); it will "
                     "look newer than every other copy until this is fixed",
                     write.dest, error)
        applied["errors"] += 1
    _fsync_directory(parent)


def _copy_mode(source, target):
    """Give target source's permission bits, if source still exists."""
    try:
        os.chmod(target, stat.S_IMODE(os.lstat(source).st_mode))
    except OSError:
        pass


def _fsync_directory(path):
    """Best effort: make the rename itself durable. Never fails a write."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _apply_delete(delete, applied):
    name = os.path.basename(delete.path)
    if record_id(name) is None:
        LOGGER.error("refusing to delete %s: not a local_<uuid>.json record",
                     delete.path)
        applied["skipped"] += 1
        return
    if os.path.islink(delete.path):
        LOGGER.warning("skipping %s: it is a symlink", delete.path)
        applied["skipped"] += 1
        return
    try:
        os.unlink(delete.path)
    except FileNotFoundError:
        applied["skipped"] += 1
        return
    except OSError as error:
        LOGGER.error("failed to delete %s: %s", delete.path, error)
        applied["errors"] += 1
        return
    LOGGER.debug("deleted %s (tombstoned by %s)", delete.path, delete.source)
    applied["records_deleted"] += 1


def _unlink_quietly(path):
    """Delete a path, reporting success, never raising."""
    try:
        os.unlink(path)
    except OSError:
        return False
    return True


def unreadable_paths(plan):
    """The paths discovery could not read: blocked entries and blocked leaves.

    These are the only paths a backup is allowed to leave out (R2-NB2). The
    reasons are written by _read_entry and read_leaf and all start with
    UNREADABLE_REASON — an oversize record, a directory wearing a record's name
    or a symlink is blocked for other reasons and copies perfectly well.
    """
    return tuple(sorted(
        path for path, reason in tuple(plan.blocked) + tuple(plan.blocked_leaves)
        if reason.startswith(UNREADABLE_REASON)))


def _skip_paths_ignore(skip_paths, skipped):
    """A shutil.copytree `ignore` callback that omits exactly `skip_paths`."""
    wanted = set(skip_paths)

    def ignore(directory, names):
        omitted = set()
        for name in names:
            path = os.path.join(directory, name)
            if path in wanted:
                LOGGER.warning("backup: leaving out %s, it cannot be read; the "
                               "backup will not contain it", path)
                skipped.append(path)
                omitted.add(name)
        return omitted

    return ignore


def take_backup(root, state_dir, now=None, skip_paths=()):
    """Copy the whole sessions tree aside, then keep only the newest N.

    Returns a Backup (directory + how many paths were left out), or None when
    the copy failed. A single unreadable file anywhere in the tree makes
    shutil.copytree raise shutil.Error (an OSError subclass) with the tree half
    copied; that must not become a traceback, and it must not let the run apply
    anything, because the backup is the only way back from the writes that would
    follow.

    `skip_paths` are the paths discovery already reported as unreadable
    (R2-NB2). Without them one unreadable record failed the backup, and so the
    whole run, on EVERY run — a permanent no-op, which is the opposite of the
    "report it and step around it" rule those paths exist for. Anything else
    that cannot be copied still aborts.
    """
    backups_root = os.path.join(state_dir, BACKUPS_DIRNAME)
    try:
        os.makedirs(backups_root, exist_ok=True)
    except OSError as error:
        LOGGER.error("cannot create the backup directory %s: %s",
                     backups_root, error)
        return None
    # timezone-aware UTC: datetime.utcnow() is deprecated from 3.12 on, and
    # the fixed-width stamp makes plain name sorting chronological.
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime(
        STAMP_FORMAT)
    destination = os.path.join(backups_root, stamp)
    partial = os.path.join(backups_root, PARTIAL_PREFIX + stamp)
    skipped = []
    try:
        try:
            shutil.copytree(root, os.path.join(partial, SESSIONS_DIRNAME),
                            symlinks=True,
                            ignore=_skip_paths_ignore(skip_paths, skipped))
            os.rename(partial, destination)
        except OSError as error:
            LOGGER.error("backup of %s failed, nothing will be applied: %s",
                         root, error)
            # Remove the half-written directory BEFORE pruning: its name sorts
            # newest, so a prune that ran first would keep the corpse and
            # delete a good backup to make room for it.
            _force_rmtree(partial)
            return None
    finally:
        prune_backups(backups_root, protect=(stamp,))
    if os.path.islink(destination) or not os.path.isdir(destination):
        LOGGER.error("backup %s is gone after pruning, nothing will be "
                     "applied", destination)
        return None
    LOGGER.info("backup written to %s (%d path(s) left out)",
                destination, len(skipped))
    return Backup(destination, len(skipped))


def needs_full_backup(state_dir, now=None):
    """True unless a full backup younger than FULL_BACKUP_INTERVAL exists.

    Only a REAL directory named exactly like a stamp (so never a `-changes`
    folder, never a symlink) that holds the sessions tree counts, and a stamp
    in the future does not: a clock that jumped back must not stop full
    backups for good.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    backups_root = os.path.join(state_dir, BACKUPS_DIRNAME)
    try:
        names = os.listdir(backups_root)
    except OSError:
        return True
    for name in names:
        if not STAMP_RE.match(name):
            continue
        path = os.path.join(backups_root, name)
        tree = os.path.join(path, SESSIONS_DIRNAME)
        if (os.path.islink(path) or not os.path.isdir(path)
                or os.path.islink(tree) or not os.path.isdir(tree)):
            continue
        try:
            stamp = datetime.datetime.strptime(name, STAMP_FORMAT).replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
        if datetime.timedelta(0) <= now - stamp < FULL_BACKUP_INTERVAL:
            return False
    return True


def backup_changes(root, state_dir, paths, now=None):
    """Save the current copy of every file in `paths` that exists right now.

    The light backup between two full ones: the bytes and exact mtime of each
    regular file a run is about to overwrite or delete, at its path relative to
    root under `<stamp>-changes/claude-code-sessions/`. A symlink is never
    followed and never copied. Returns Backup(destination, 0), Backup(None, 0)
    when none of the paths existed (nothing to save, no folder made), or None
    when anything went wrong — the run must then apply nothing, exactly as when
    a full backup fails.
    """
    relative = []
    for path in paths:
        rel = os.path.relpath(path, root)
        if (os.path.isabs(rel) or rel == os.curdir
                or rel.split(os.sep)[0] == os.pardir):
            LOGGER.error("backup: %s is outside the sessions root %s, nothing "
                         "will be applied", path, root)
            return None
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as error:
            LOGGER.error("backup: cannot look at %s (%s), nothing will be "
                         "applied", path, error)
            return None
        if stat.S_ISREG(st.st_mode):
            relative.append(rel)
    if not relative:
        return Backup(None, 0)
    backups_root = os.path.join(state_dir, BACKUPS_DIRNAME)
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime(
        STAMP_FORMAT)
    name = stamp + CHANGES_SUFFIX
    destination = os.path.join(backups_root, name)
    partial = os.path.join(backups_root, PARTIAL_PREFIX + name)
    created = False
    copied = 0
    try:
        try:
            os.makedirs(backups_root, exist_ok=True)
            os.makedirs(partial)
            created = True
            for rel in relative:
                source = os.path.join(root, rel)
                target = os.path.join(partial, SESSIONS_DIRNAME, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                try:
                    shutil.copy2(source, target, follow_symlinks=False)
                except FileNotFoundError:
                    # The app deleted it since it was listed: nothing to save,
                    # exactly as for a file already missing at listing time.
                    if os.path.lexists(source):
                        raise
                    continue
                copied += 1
            if copied:
                os.rename(partial, destination)
        except OSError as error:
            LOGGER.error("backup of the files this run changes failed, nothing "
                         "will be applied: %s", error)
            # Before pruning, for the same reason as in take_backup. Only a
            # folder this call made: an existing one of the same name is not
            # ours to remove.
            if created:
                _force_rmtree(partial)
            return None
        if not copied:
            _force_rmtree(partial)
            return Backup(None, 0)
    finally:
        prune_backups(backups_root, changes_kept=CHANGES_KEPT,
                      protect=(name,))
    if os.path.islink(destination) or not os.path.isdir(destination):
        LOGGER.error("backup %s is gone after pruning, nothing will be "
                     "applied", destination)
        return None
    LOGGER.info("backup of %d changed file(s) written to %s",
                copied, destination)
    return Backup(destination, 0)


def prune_backups(backups_root, keep=BACKUPS_KEPT, changes_kept=CHANGES_KEPT,
                  protect=()):
    """Keep the newest `keep` full backups and the newest `changes_kept`
    `-changes` folders (names sort chronologically); delete the rest.

    The two rings are counted apart, so a busy stretch of small changes
    backups can never push the last full copy out, nor the reverse.

    R2-NB1: a SYMLINK named like a timestamp is not a backup. os.path.isdir
    follows links, so one used to be counted as a backup and then handed to
    _force_rmtree, whose chmod walk went straight through it and changed the
    modes of a tree outside the state directory entirely. Links are skipped and
    reported, and they do not take up a slot in either ring.

    A full backup is recognised exactly as needs_full_backup does (a real
    directory named a valid stamp), a change set as such a stamp followed by
    CHANGES_SUFFIX; anything else is never removed and never takes a slot,
    except a killed run's leftover — a real directory named PARTIAL_PREFIX
    followed by one of those two names — which is removed.
    A name in `protect` (the backup the caller just made) is never removed,
    but still takes its slot in its ring.
    """
    try:
        fulls, changes, doomed = [], [], []
        for name in sorted(os.listdir(backups_root)):
            path = os.path.join(backups_root, name)
            if os.path.islink(path):
                LOGGER.warning("not touching %s: it is a symlink, not a backup "
                               "this tool wrote", path)
                continue
            if not os.path.isdir(path):
                continue
            is_partial = name.startswith(PARTIAL_PREFIX)
            bare = name[len(PARTIAL_PREFIX):] if is_partial else name
            is_changes = bare.endswith(CHANGES_SUFFIX)
            stamp = bare[:-len(CHANGES_SUFFIX)] if is_changes else bare
            if not STAMP_RE.match(stamp):
                continue
            try:
                datetime.datetime.strptime(stamp, STAMP_FORMAT)
            except ValueError:
                continue
            if is_partial:
                if name not in protect:
                    doomed.append(name)
                continue
            (changes if is_changes else fulls).append(name)
    except OSError:
        return []
    for names, kept in ((fulls, keep), (changes, changes_kept)):
        spared = [name for name in names if name in protect]
        others = [name for name in names if name not in protect]
        room = kept - len(spared)
        doomed += others[:-room] if room > 0 else others
    removed = []
    for name in doomed:
        if _force_rmtree(os.path.join(backups_root, name)):
            removed.append(name)
            LOGGER.debug("pruned old backup %s", name)
    return removed


def _force_rmtree(path):
    """Delete a tree we own, making it writable first. True when it is gone.

    A directory inside a backup whose write bit is cleared (555) defeats a
    plain rmtree, and `ignore_errors=True` would leave that backup in place for
    good — so the ring would grow past its cap with nothing able to trim it.
    No onerror/onexc callback is used on purpose: `onerror` is deprecated from
    3.12 (and this suite turns DeprecationWarning into an error) while `onexc`
    does not exist before it.

    Never called on a symlink (R2-NB1): both the chmod walk and the rmtree
    would act on whatever it points at, which may be nowhere near the state
    directory. Refused loudly instead.
    """
    if os.path.islink(path):
        LOGGER.error("refusing to remove %s: it is a symlink, so it is not a "
                     "tree this tool created", path)
        return False
    _make_writable(path)
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError as error:
        LOGGER.error("could not remove %s: %s", path, error)
        return False
    return True


def _make_writable(tree):
    """Owner rwx on every directory, rw on every file. Best effort.

    Only ever called on a path that is about to be deleted — and never through
    a symlink: os.walk would descend into the link's target and the chmods would
    land outside the state directory (R2-NB1).
    """
    if os.path.islink(tree):
        return
    _chmod_quietly(tree, 0o700)
    for current, dirnames, filenames in os.walk(tree):
        for name in dirnames:
            _chmod_quietly(os.path.join(current, name), 0o700)
        for name in filenames:
            _chmod_quietly(os.path.join(current, name), 0o600)


def _chmod_quietly(path, mode):
    # os.chmod follows symlinks, so a link inside a backup would have us
    # changing the mode of whatever it points at, outside the tree.
    if os.path.islink(path):
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def log_plan_findings(plan):
    """Report everything the merge could not act on. Never silent.

    `status` calls this too, so a read-only look at the tree surfaces exactly
    the same warnings a sync would.
    """
    for path in plan.parse_failures:
        LOGGER.warning("unparsable record: never chosen as a winner, and only "
                       "deleted by a tombstone: %s", path)
    for path, reason in plan.blocked:
        LOGGER.warning("blocked, nothing will be written to or deleted at this "
                       "path (%s): %s", reason, path)
    for path, reason in plan.blocked_leaves:
        LOGGER.warning("blocked leaf, nothing will be written into this folder "
                       "(%s): %s", reason, path)
    for path in plan.id_mismatches:
        LOGGER.warning("record's %r disagrees with its filename; syncing by "
                       "filename: %s", ID_FIELD, path)
    for path, reason in plan.ignored:
        LOGGER.debug("ignored (%s): %s", reason, path)


def sync_once(root, execute=False, state_dir=None):
    """Plan a sync and, when execute is set, apply it.

    A backup is taken only when the plan is non-empty and execute is set, so
    a dry run leaves the state directory alone, and a converged tree touches
    nothing in it but the parse cache (only when that changed). The backup is
    a full copy of the tree when none from the last FULL_BACKUP_INTERVAL
    exists, and otherwise only the files this run overwrites or deletes —
    which is nothing at all for a run that only adds files. The
    stale-temp-file sweep is the one thing an --execute run does even with
    nothing to apply: it holds the lock, so it is the only safe moment, and a
    converged tree is exactly where a leftover would otherwise sit for ever.
    The parse cache is read by every run but written only here, by --execute,
    for the same reason.
    """
    state_dir = state_dir or default_state_dir()
    cache = load_parse_cache(state_dir)
    plan = plan_sync(gather(root, cache))
    log_plan_findings(plan)
    if not execute:
        return SyncResult(plan=plan, backup=None, applied=None, backup_skipped=0)
    sweep_stale_temp_files(plan.leaves)
    if plan.is_empty():
        save_parse_cache(state_dir, cache)
        return SyncResult(plan=plan, backup=None, applied=None, backup_skipped=0)
    if needs_full_backup(state_dir):
        backup = take_backup(root, state_dir, skip_paths=unreadable_paths(plan))
    else:
        backup = backup_changes(
            root, state_dir,
            [write.dest for write in plan.writes + plan.tombstone_copies]
            + [delete.path for delete in plan.deletes])
    if backup is None:
        # No backup, no writes: the whole point of the backup is to be able to
        # undo what comes after it. take_backup or backup_changes has
        # already said why. (A Backup whose path is None means nothing needed
        # saving, and the run goes ahead.)
        save_parse_cache(state_dir, cache)
        return SyncResult(plan=plan, backup=None,
                          applied=empty_applied(errors=1), backup_skipped=0)
    applied = apply_plan(plan)
    refresh_parse_cache(cache, [write.dest for write in
                                plan.writes + plan.tombstone_copies]
                        + [delete.path for delete in plan.deletes])
    save_parse_cache(state_dir, cache)
    return SyncResult(plan=plan, backup=backup.path, applied=applied,
                      backup_skipped=backup.skipped)


# --------------------------------------------------------------- environment

def default_user_data(platform=None, home=None, environ=None):
    """The Claude desktop userData directory for a platform.

    macOS   ~/Library/Application Support/Claude
    Windows %APPDATA%\\Claude
    Linux   ~/.config/Claude
    """
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    home = os.path.expanduser("~") if home is None else home
    if platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "Claude")
    if platform.startswith("win"):
        appdata = environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, "Claude")
    return os.path.join(home, ".config", "Claude")


def sessions_root(user_data):
    return os.path.join(user_data, SESSIONS_DIRNAME)


def log_level(verbosity):
    return logging.DEBUG if verbosity else logging.INFO


class LockHeld(Exception):
    """Raised when a LIVE run already holds the lock file."""

    def __init__(self, path, pid=None):
        Exception.__init__(self, path)
        self.path = path
        self.pid = pid


class StateDirUnusable(Exception):
    """Raised when the state directory cannot be created or written to."""

    def __init__(self, path, error):
        Exception.__init__(self, path)
        self.path = path
        self.error = error


def _lock_owner_pid(path):
    """The pid written inside the lock file, or None if there is not a real one.

    A missing, empty, truncated or non-numeric body means the owning run died
    between creating the file and writing its pid — there is no owner to ask
    about.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(64)
    except OSError:
        return None
    try:
        pid = int(raw.decode("ascii", "replace").strip())
    except ValueError:
        return None
    # pid 0 would mean "this process group" to os.kill, and a negative pid a
    # whole group: neither is an owner, so both count as no pid at all.
    return pid if pid > 0 else None


def _lock_owner_is_gone(path):
    """True only when the lock's owner is definitely not running any more.

    os.kill(pid, 0) delivers no signal, it only asks. ProcessLookupError is the
    single answer that means "gone"; PermissionError means the process exists
    and belongs to another user, which is still ALIVE, so the lock stands.
    """
    pid = _lock_owner_pid(path)
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


# Test seam: called with the lock path immediately after a successful claim, so
# a test can hold a REAL lock in another process at a known moment instead of
# guessing with a sleep. Never set outside the test-suite.
AFTER_LOCK_CLAIM = None


def _lock_temp_path(state_dir):
    return os.path.join(state_dir, "%s.%d.tmp" % (LOCK_FILENAME, os.getpid()))


def _claim_lock(path):
    """Claim the lock atomically. The claimed inode, or None if it is held.

    R2-B1: the lock file used to be created EMPTY (O_CREAT | O_EXCL) and the
    pid written into it afterwards. A concurrent run that read it in between
    saw no pid, called the LIVE lock stale, unlinked it and took it — so both
    runs held the lock. So the pid goes into `bridge.lock.<pid>.tmp` FIRST and
    the claim is `os.link(tmp, lock_path)`: one atomic step that fails with
    EEXIST when somebody holds it, and publishes a lock that already has its
    pid in it. The inode comes from the fd we wrote — a later lstat of the lock
    path could hand us the inode of somebody ELSE's lock, which the teardown
    would then delete.
    """
    state_dir = os.path.dirname(path)
    temp = _lock_temp_path(state_dir)
    try:
        # O_TRUNC rather than O_EXCL: pids are reused, so a temp file left by a
        # killed run that happened to have our pid must not wedge the tool.
        handle = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    except OSError as error:
        raise StateDirUnusable(state_dir, error)
    try:
        os.write(handle, str(os.getpid()).encode("ascii"))
        claimed = os.fstat(handle).st_ino
    except OSError as error:
        _unlink_quietly(temp)
        raise StateDirUnusable(state_dir, error)
    finally:
        os.close(handle)
    try:
        try:
            os.link(temp, path)
        except FileExistsError:
            return None
        except OSError as error:
            # No hard links on this filesystem, or the directory turned
            # unwritable: either way this state directory cannot be used.
            raise StateDirUnusable(state_dir, error)
    finally:
        _unlink_quietly(temp)
    return claimed


def _unlink_lock_if_inode(path, inode):
    """Unlink the lock only while it is still the inode we are talking about.

    True when nothing of that inode is at the path any more (we removed it, or
    it had already gone), False when a DIFFERENT file is there now — which
    means another run's lock, and it is not ours to delete.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if st.st_ino != inode:
        return False
    return _unlink_quietly(path)


def _lock_file_stat(path):
    """lstat of the lock file, None when it is absent.

    Anything that is not a regular file at that path (a directory, a symlink)
    is a broken state directory, not a lock to reason about (R2-NB7): reading a
    pid out of it cannot work, and unlinking it is not this tool's business.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise StateDirUnusable(os.path.dirname(path), error)
    if not stat.S_ISREG(st.st_mode):
        raise StateDirUnusable(os.path.dirname(path), (
            "%s exists and is not a regular file, so it cannot be a lock file; "
            "move it out of the way" % path))
    return st


def _claim_or_held(path):
    claimed = _claim_lock(path)
    if claimed is None:
        # Somebody else took it in the window; that one is alive by definition,
        # so do not go round again.
        raise LockHeld(path, _lock_owner_pid(path))
    return claimed


def _reclaim_lock(path):
    """Take over a lock left behind by a DEAD owner. The claimed inode.

    Raises LockHeld when the owner is alive, when the file stopped being the
    one that was judged stale, or when another run won the retry.
    """
    st = _lock_file_stat(path)
    if st is None:
        # Released while we were looking: nothing to reclaim, just claim it.
        return _claim_or_held(path)
    pid = _lock_owner_pid(path)
    if not _lock_owner_is_gone(path):
        raise LockHeld(path, pid)
    LOGGER.warning("reclaiming the lock file %s: its owner (pid %s) is no "
                   "longer running", path, "unknown" if pid is None else pid)
    if not _unlink_lock_if_inode(path, st.st_ino):
        # A different file is at the path now, so it was never judged: a live
        # run claimed it in the window. Unlinking "whatever is there" is
        # exactly how two runs used to end up holding the lock at once.
        LOGGER.warning("not reclaiming %s after all: it is no longer the lock "
                       "file that was judged stale", path)
        raise LockHeld(path, _lock_owner_pid(path))
    return _claim_or_held(path)


def _release_lock(path, claimed):
    """Remove OUR lock file. A lock we did not claim is left strictly alone."""
    if _unlink_lock_if_inode(path, claimed):
        return
    LOGGER.warning("leaving the lock file %s in place: it is no longer the one "
                   "this run claimed, so it belongs to another run", path)


@contextlib.contextmanager
def file_lock(state_dir):
    """Exclusive, non-blocking lock, reclaimed when its owner is DEAD.

    A lock whose owning process is still alive is reported and never stolen. A
    lock left behind by a killed run (or a crashed one that never got as far as
    writing its pid) used to wedge the tool forever — including the dry run that
    would have diagnosed it — so it is reclaimed once, loudly. Both the reclaim
    and the release act on the INODE they judged or created, never on whatever
    happens to sit at the path (R2-B1).
    """
    try:
        os.makedirs(state_dir, exist_ok=True)
    except OSError as error:
        raise StateDirUnusable(state_dir, error)
    path = os.path.join(state_dir, LOCK_FILENAME)
    claimed = _claim_lock(path)
    if claimed is None:
        claimed = _reclaim_lock(path)
    try:
        if AFTER_LOCK_CLAIM is not None:
            AFTER_LOCK_CLAIM(path)
        yield path
    finally:
        _release_lock(path, claimed)


def default_runner(argv, check=False):
    """The only place a subprocess is ever started."""
    return subprocess.run(argv, capture_output=True, text=True, check=check)


def agent_is_loaded(runner=None, platform=None):
    """True / False / None (cannot tell — not macOS, or launchctl unavailable).

    R2-B3: os.getuid() does not exist on Windows and AttributeError is not an
    OSError, so asking launchd anywhere but macOS used to traceback out of
    `status` instead of answering "cannot tell". launchd is macOS-only, so off
    darwin there is nothing to ask and the uid is never looked up.
    """
    platform = sys.platform if platform is None else platform
    if platform != "darwin":
        return None
    runner = runner or default_runner
    try:
        result = runner(["launchctl", "print", "gui/%d/%s" % (os.getuid(), LABEL)])
    except (OSError, ValueError):
        return None
    return result.returncode == 0


# ----------------------------------------------------------------------- CLI

def build_parser():
    parser = argparse.ArgumentParser(
        prog="bridge.py",
        description="Converge the Claude Code session list across the accounts "
                    "of one desktop install.")
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync = subparsers.add_parser(
        "sync", help="merge every account/org leaf (dry-run by default)")
    _add_common(sync)
    mode = sync.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="report what would change and write nothing (default)")
    mode.add_argument("--execute", action="store_true",
                      help="actually write, after taking a backup")
    sync.add_argument("--trim-logs", action="store_true",
                      help="with --execute, also cut the agent's log files "
                           "in ~/Library/Logs down to their newest lines")

    status = subparsers.add_parser(
        "status", help="list the leaves, their counts and the current drift")
    _add_common(status)
    status.add_argument("--agents-dir", default=None, metavar="DIR",
                        help="override ~/Library/LaunchAgents (where the "
                             "LaunchAgent plist is looked for)")

    install = subparsers.add_parser(
        "install-agent",
        help="install the macOS LaunchAgent that syncs on every change")
    _add_common(install)
    install.add_argument("--agents-dir", default=None, metavar="DIR",
                         help="override ~/Library/LaunchAgents")

    uninstall = subparsers.add_parser(
        "uninstall-agent", help="boot the LaunchAgent out and delete its plist")
    uninstall.add_argument("-v", "--verbose", action="count", default=0,
                           help="debug logging")
    uninstall.add_argument("--agents-dir", default=None, metavar="DIR",
                           help="override ~/Library/LaunchAgents")
    return parser


def _add_common(subparser):
    subparser.add_argument("-v", "--verbose", action="count", default=0,
                           help="debug logging")
    subparser.add_argument("--user-data", default=None, metavar="DIR",
                           help="override the platform userData directory")
    subparser.add_argument("--state-dir", default=None, metavar="DIR",
                           help="override ~/.claude-code-multi-account-bridge "
                                "(backups and lock file)")


def main(argv=None, runner=None, configure_logging=False):
    parser = build_parser()
    args = parser.parse_args(argv)
    if configure_logging:
        logging.basicConfig(level=log_level(getattr(args, "verbose", 0)),
                            stream=sys.stderr,
                            format="%(levelname)s %(message)s")
    runner = runner or default_runner
    if args.command == "sync":
        return cmd_sync(args)
    if args.command == "status":
        return cmd_status(args, runner)
    if args.command == "install-agent":
        return cmd_install_agent(args, runner)
    if args.command == "uninstall-agent":
        return cmd_uninstall_agent(args, runner)
    parser.error("unknown command %r" % args.command)


def _paths(args):
    user_data = args.user_data or default_user_data()
    state_dir = args.state_dir or default_state_dir()
    return sessions_root(user_data), state_dir


def path_problem(root, state_dir):
    """The reason these paths cannot be used, or None when they can.

    A missing or mistyped root used to read as "no leaves", i.e. "in sync",
    exit 0 (B5) — the single most misleading answer the tool could give. A
    state directory inside the sessions root would have every backup copy the
    previous ones, so the tree grows without bound and the ring is worthless
    (N12).
    """
    if not os.path.exists(root):
        return ("the sessions root %s does not exist; check --user-data (it "
                "must point at the Claude userData directory, which contains "
                "%s)" % (root, SESSIONS_DIRNAME))
    if not os.path.isdir(root):
        return "the sessions root %s is not a directory" % root
    if _is_inside(state_dir, root):
        return ("the state directory %s is inside the sessions root %s, so "
                "every backup would copy the earlier backups; choose a path "
                "outside the tree" % (state_dir, root))
    return None


def _is_inside(inner, outer):
    """True when inner IS outer or lives underneath it.

    R2-NB4: BOTH sides are realpath'd, because abspath does not resolve links
    and a --state-dir reached through a symlink then walked straight past this
    refusal — every backup copying the previous ones, without bound. realpath is
    used HERE ONLY, for the comparison: no write target is ever resolved (a
    symlinked state directory outside the tree stays perfectly usable, and its
    backups land under the path the user gave).
    """
    try:
        inner = os.path.realpath(os.path.abspath(inner))
        outer = os.path.realpath(os.path.abspath(outer))
        return os.path.commonpath([inner, outer]) == outer
    except (ValueError, OSError):
        # different drives, or a path this platform cannot compare
        return False


def _refuse_bad_paths(root, state_dir):
    """Log and return the exit code when the paths are unusable, else None."""
    problem = path_problem(root, state_dir)
    if problem is None:
        return None
    LOGGER.error("%s", problem)
    return 2


def _format_counts(counts):
    order = ("leaves", "records_seen", "copies_written", "records_deleted",
             "tombstones_copied", "parse_failures", "blocked", "blocked_leaves",
             "ignored", "id_mismatches")
    return " ".join("%s=%d" % (key, counts[key]) for key in order)


def cmd_sync(args):
    root, state_dir = _paths(args)
    refused = _refuse_bad_paths(root, state_dir)
    if refused is not None:
        return refused
    execute = bool(args.execute)
    # A dry run writes nothing at all, so it needs neither the lock nor the
    # state directory: it is the one command that must keep working while a
    # lock is in place, because it is how you find out what is going on.
    guard = file_lock(state_dir) if execute else contextlib.nullcontext()
    try:
        with guard:
            if execute and args.trim_logs:
                trim_logs()
            result = sync_once(root, execute=execute, state_dir=state_dir)
    except LockHeld as held:
        LOGGER.error("another run is already running (pid %s, lock file %s); "
                     "delete it if you are sure no run is in progress",
                     "unknown" if held.pid is None else held.pid, held.path)
        return 2
    except StateDirUnusable as unusable:
        LOGGER.error("cannot use the state directory %s (%s); pass --state-dir "
                     "to put the backups and lock file somewhere writable",
                     unusable.path, unusable.error)
        return 2
    mode = "execute" if execute else "dry-run"
    print("sync (%s): %s" % (mode, _format_counts(result.plan.counts())))
    if result.backup:
        # `skipped` here counts paths left OUT OF THE BACKUP because they could
        # not be read (R2-NB2) — not the `skipped` on the applied line below,
        # which counts writes refused at the last moment.
        print("backup: %s skipped=%d" % (result.backup, result.backup_skipped))
    if not execute and not result.plan.is_empty():
        print("nothing was written; re-run with --execute to apply this plan")
    if result.applied:
        # The plan says what SHOULD happen; this says what did. They differ
        # when a write was refused at the last moment (the destination changed
        # under us), when a delete was refused by the filename guard, or when
        # something failed outright — none of which may ever be invisible.
        print("applied: %s" % _format_applied(result.applied))
        if result.applied["errors"]:
            return 1
    return 0


def _format_applied(applied):
    order = ("copies_written", "tombstones_copied", "records_deleted",
             "skipped", "errors")
    return " ".join("%s=%d" % (key, applied[key]) for key in order)


def cmd_status(args, runner):
    root, state_dir = _paths(args)
    refused = _refuse_bad_paths(root, state_dir)
    if refused is not None:
        return refused
    # Read-only: it may use the parse cache, but holds no lock to write it.
    states = gather(root, load_parse_cache(state_dir))
    plan = plan_sync(states)
    # A read-only look must surface exactly what a sync would complain about.
    log_plan_findings(plan)
    print("sessions root: %s" % root)
    print("leaves: %d" % len(states))
    for state in states:
        print("  %s  records=%d tombstones=%d" % (
            state.path, len(state.records), len(state.tombstones)))
    # P2-4: unconditionally. The counts are where a blocked path, a blocked
    # leaf, a parse failure or an id mismatch becomes visible, and every one of
    # those can sit in a tree with NO drift at all — printing them only when
    # something needed doing made "every leaf is in sync" mean two very
    # different things.
    print("counts: %s" % _format_counts(plan.counts()))
    if plan.is_empty():
        print("drift: none - every leaf is in sync")
    else:
        print("drift: %d to write, %d to delete" % (
            len(plan.writes) + len(plan.tombstone_copies), len(plan.deletes)))
        for write in plan.writes + plan.tombstone_copies:
            print("  would write  %s" % write.dest)
        for delete in plan.deletes:
            print("  would delete %s" % delete.path)
    print("agent: %s" % describe_agent_state(
        plist_path(args.agents_dir or default_agents_dir()),
        agent_is_loaded(runner)))
    return 0


def describe_agent_state(target, loaded):
    """One line covering BOTH halves of "is the agent installed".

    launchctl's answer alone is not the whole story: a loaded job whose plist
    has gone will not come back after a logout, and a plist that is present but
    not loaded does nothing at all while looking installed. Every negative
    variant keeps the words "not loaded" so the line reads the same way whatever
    the cause.
    """
    exists = os.path.exists(target)
    plist = ("%s" % target) if exists else ("no plist at %s" % target)
    if loaded is None:
        return "unknown (launchctl unavailable) - %s" % plist
    if loaded and not exists:
        # P2-5: "loaded - no plist at ..." read as a positive verdict on a
        # broken install. The job is running now but will not come back after a
        # logout, and there is nothing on disk to bring it back.
        return ("not loaded properly - launchd has the job but there is no "
                "plist at %s; run `install-agent`" % target)
    if loaded:
        return "loaded - %s" % plist
    if not exists:
        return "not loaded - %s; run `install-agent` to set it up" % plist
    return ("not loaded - %s exists but launchd does not have it; run "
            "`install-agent` again" % plist)


# ------------------------------------------------------------- launchd (macOS)

SYSTEM_PYTHON = "/usr/bin/python3"
DEFAULT_AGENTS_DIRNAME = os.path.join("Library", "LaunchAgents")
LOGS_DIRNAME = os.path.join("Library", "Logs")
# Nothing rotates the agent's two logs, so `sync --trim-logs` cuts one past
# LOG_MAX_BYTES down to its newest LOG_KEEP_BYTES (whole lines only).
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP_BYTES = 512 * 1024


def default_agents_dir(home=None):
    home = os.path.expanduser("~") if home is None else home
    return os.path.join(home, DEFAULT_AGENTS_DIRNAME)


def log_paths(home=None):
    home = os.path.expanduser("~") if home is None else home
    logs = os.path.join(home, LOGS_DIRNAME)
    return (os.path.join(logs, LABEL + ".out.log"),
            os.path.join(logs, LABEL + ".err.log"))


def trim_logs(home=None):
    """Cut each agent log past LOG_MAX_BYTES to its newest whole lines.

    Rewritten IN PLACE (tail written at offset 0, then truncate) rather than
    replaced: launchd holds both files open in append mode, and an O_APPEND
    writer keeps writing at the new end of the same inode, while a replaced file
    would go on receiving output nobody can see. Only a regular file is touched,
    never a symlink. Returns the paths trimmed; any failure is logged at debug
    level and skipped, because a sync must never fail over its own log.
    """
    trimmed = []
    for path in log_paths(home):
        try:
            if _trim_log(path):
                trimmed.append(path)
        except OSError as error:
            LOGGER.debug("could not trim the log %s: %s", path, error)
    return trimmed


def _trim_log(path):
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
    except FileNotFoundError:
        return False
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r+b") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size <= LOG_MAX_BYTES:
            return False
        # One byte more than the tail, to see whether the tail already starts a
        # line; otherwise its first, partial line is dropped.
        start = max(st.st_size - LOG_KEEP_BYTES - 1, 0)
        handle.seek(start)
        chunk = handle.read(st.st_size - start)
        newline = chunk.find(b"\n")
        tail = chunk[1:] if newline == -1 else chunk[newline + 1:]
        handle.seek(0)
        handle.write(tail)
        handle.truncate()
    return True


def watch_paths(root, leaves):
    """The root, every account directory, then every leaf — each once, in order.

    launchd WatchPaths fires on a change to a watched directory's own contents.
    A directory's mtime does NOT change when something appears in a
    grandchild, so watching only the root plus the leaves misses the one case
    that matters most in between: a NEW ORG folder created under an account
    that already exists. Watching the account directories closes that gap.
    """
    ordered = [root]
    for candidate in [os.path.dirname(leaf) for leaf in leaves] + list(leaves):
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def plist_dict(script_path, root, leaves, user_data=None, state_dir=None, home=None):
    """The LaunchAgent definition as a plain dict.

    WatchPaths covers the sessions root, every account directory and every
    current leaf, so a brand-new account or org folder also fires the job (sync
    re-discovers leaves on every run regardless).
    """
    argv = [SYSTEM_PYTHON, script_path, "sync", "--execute", "--trim-logs"]
    if user_data:
        argv += ["--user-data", user_data]
    if state_dir:
        argv += ["--state-dir", state_dir]
    out_path, err_path = log_paths(home)
    return {
        "Label": LABEL,
        "ProgramArguments": argv,
        "WatchPaths": watch_paths(root, leaves),
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StartInterval": START_INTERVAL,
        "StandardOutPath": out_path,
        "StandardErrorPath": err_path,
    }


def plist_bytes(script_path, root, leaves, user_data=None, state_dir=None, home=None):
    return plistlib.dumps(plist_dict(
        script_path, root, leaves, user_data=user_data, state_dir=state_dir,
        home=home))


def plist_path(agents_dir):
    return os.path.join(agents_dir, LABEL + ".plist")


AGENT_SCRIPT_NAME = "bridge.py"


def copy_agent_script(source, state_dir):
    """Copy the script the agent will run into the state directory.

    Returns the copy's path, or None (after logging) when it cannot be written.
    Temp file + rename, so a running agent never sees a half-copied script.
    """
    target = os.path.join(state_dir, AGENT_SCRIPT_NAME)
    temp = os.path.join(state_dir, ".%s.tmp-%d" % (AGENT_SCRIPT_NAME, os.getpid()))
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        with open(source, "rb") as handle:
            payload = handle.read()
        with open(temp, "wb") as handle:
            handle.write(payload)
        os.chmod(temp, 0o700)
        os.replace(temp, target)
    except OSError as error:
        _unlink_quietly(temp)
        LOGGER.error("cannot place the agent's copy of %s at %s (%s); nothing "
                     "was installed and nothing was unloaded", source, target,
                     error)
        return None
    return target


def install_agent(agents_dir, root, leaves, runner=None, platform=None,
                  user_data=None, state_dir=None, script_path=None, echo=None):
    """Write the plist and (re-)bootstrap it. Returns an exit code."""
    platform = sys.platform if platform is None else platform
    echo = echo or (lambda line: None)
    if platform != "darwin":
        LOGGER.error("install-agent is macOS only (launchd); this platform is %r. "
                     "Run `sync --execute` from your own scheduler instead.",
                     platform)
        return 3
    runner = runner or default_runner
    target = plist_path(agents_dir)
    try:
        os.makedirs(agents_dir, exist_ok=True)
    except OSError as error:
        # R2-NB5: before the bootout, so nothing has been disturbed yet.
        LOGGER.error("cannot create the LaunchAgents directory %s (%s); "
                     "nothing was installed and nothing was unloaded",
                     agents_dir, error)
        return 2
    # launchd runs /usr/bin/python3 WITHOUT the user's privacy grants: a script
    # under ~/Documents, ~/Desktop or ~/Downloads fails with "Operation not
    # permitted" on every run (measured on macOS 26). So the agent runs a copy
    # placed in the state directory, which is never under a protected folder.
    # Done BEFORE the bootout, so a failure here disturbs nothing.
    agent_script = copy_agent_script(
        script_path or os.path.abspath(__file__),
        state_dir or default_state_dir())
    if agent_script is None:
        return 2
    payload = plist_bytes(
        agent_script, root, leaves, user_data=user_data, state_dir=state_dir)
    domain = "gui/%d" % os.getuid()
    # ALWAYS boot out first, plist or no plist: the label can be loaded from a
    # copy that has since been moved or deleted, and bootstrap then fails with
    # "already loaded". A bootout with nothing loaded simply returns non-zero,
    # which is why the result is not checked.
    runner(["launchctl", "bootout", "%s/%s" % (domain, LABEL)])
    try:
        with open(target, "wb") as handle:
            handle.write(payload)
    except OSError as error:
        # R2-NB5: the previous job is already gone at this point, so saying only
        # "cannot write" would leave the user thinking the old one still runs.
        LOGGER.error("cannot write the LaunchAgent plist %s (%s); the "
                     "previously loaded job (if there was one) has been booted "
                     "out, so NOTHING is loaded now — fix the permissions on "
                     "%s and run `install-agent` again",
                     target, error, agents_dir)
        _unlink_quietly(target)
        return 2
    result = runner(["launchctl", "bootstrap", domain, target])
    if result.returncode != 0:
        # Leaving the plist behind would be the worst outcome: the previous copy
        # has already been booted out, so nothing is running, while the file on
        # disk says the agent is installed.
        removed = _unlink_quietly(target)
        LOGGER.error("launchctl bootstrap failed (%d): %s; the plist has %sbeen "
                     "removed (%s), so nothing is installed or loaded",
                     result.returncode, (result.stderr or "").strip(),
                     "" if removed else "NOT ", target)
        LOGGER.error("if launchctl says the job is already loaded, run "
                     "`uninstall-agent` first, then `install-agent` again")
        return 4
    echo("agent installed: %s" % target)
    echo("watching: %s" % ", ".join(watch_paths(root, leaves)))
    return 0


def uninstall_agent(agents_dir, runner=None, platform=None, echo=None):
    """Boot the agent out and delete its plist. Returns an exit code."""
    platform = sys.platform if platform is None else platform
    echo = echo or (lambda line: None)
    if platform != "darwin":
        LOGGER.error("uninstall-agent is macOS only (launchd); this platform "
                     "is %r.", platform)
        return 3
    runner = runner or default_runner
    runner(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)])
    target = plist_path(agents_dir)
    if os.path.exists(target):
        try:
            os.unlink(target)
        except OSError as error:
            # R2-NB5: the job HAS been booted out; only the file is left.
            LOGGER.error("cannot delete the LaunchAgent plist %s (%s); the job "
                         "has been booted out, so it is not running, but the "
                         "plist is still there and will load again at your next "
                         "login — remove it by hand", target, error)
            return 2
        echo("agent removed: %s" % target)
    else:
        echo("no plist at %s; nothing to remove" % target)
    return 0


def cmd_install_agent(args, runner):
    root, state_dir = _paths(args)
    refused = _refuse_bad_paths(root, state_dir)
    if refused is not None:
        return refused
    agents_dir = args.agents_dir or default_agents_dir()
    return install_agent(
        agents_dir=agents_dir, root=root, leaves=discover_leaves(root),
        runner=runner, user_data=args.user_data, state_dir=args.state_dir,
        echo=print)


def cmd_uninstall_agent(args, runner):
    agents_dir = args.agents_dir or default_agents_dir()
    return uninstall_agent(agents_dir=agents_dir, runner=runner, echo=print)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], configure_logging=True))

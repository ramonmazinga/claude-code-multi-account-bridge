"""The persistent parse cache: unchanged records are neither read nor parsed."""

import builtins
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import bridge_testlib as tl
import bridge


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="bridge-cache-test-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.state_dir = os.path.join(self.base, "state")
        os.makedirs(self.state_dir)
        self.root = tl.make_root(self.base)
        self.a = tl.make_leaf(self.base, tl.uid(1), tl.uid(11))
        self.b = tl.make_leaf(self.base, tl.uid(2), tl.uid(22))
        self.cache_path = os.path.join(self.state_dir,
                                       bridge.PARSE_CACHE_FILENAME)

    def converged_pair(self, n, mtime_ns=5_000_000_000, **kwargs):
        paths = [tl.write_record(leaf, tl.uid(n), mtime_ns=mtime_ns, **kwargs)
                 for leaf in (self.a, self.b)]
        return paths

    def build_cache(self):
        """Read the tree once and save what it yielded, as an --execute would."""
        cache = bridge.ParseCache()
        bridge.gather(self.root, cache)
        self.assertTrue(bridge.save_parse_cache(self.state_dir, cache))
        return cache

    def gather_watching(self):
        """Gather with the saved cache; return (states, paths opened, loads)."""
        cache = bridge.load_parse_cache(self.state_dir)
        opened = []
        real_open = builtins.open

        def spy_open(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch("bridge.open", create=True, side_effect=spy_open), \
                mock.patch("bridge.json.loads",
                           wraps=bridge.json.loads) as loads:
            states = bridge.gather(self.root, cache)
        return states, opened, loads.call_count


class CacheHitTest(CacheCase):
    def test_unchanged_files_are_neither_opened_nor_parsed(self):
        self.converged_pair(5)
        self.converged_pair(6)
        tl.write_tombstone(self.a, tl.uid(7), 4_000_000_000)
        tl.write_tombstone(self.b, tl.uid(7), 4_000_000_000)
        self.build_cache()

        states, opened, loads = self.gather_watching()

        self.assertEqual(opened, [])
        self.assertEqual(loads, 0)
        plan = bridge.plan_sync(states)
        self.assertTrue(plan.is_empty())
        self.assertEqual(plan.records_seen, 2)
        # Still nothing read: a converged plan needs no bytes at all.
        self.assertTrue(all(
            item._content is None
            for state in states
            for table in (state.records, state.tombstones)
            for item in table.values()))

    def test_a_cached_entry_still_yields_its_bytes_and_record(self):
        path = tl.write_record(self.a, tl.uid(5), 5_000_000_000, title="x")
        self.build_cache()
        entry = bridge.read_leaf(
            self.a, bridge.load_parse_cache(self.state_dir)).records[tl.uid(5)]

        with open(path, "rb") as handle:
            self.assertEqual(entry.content, handle.read())
        self.assertEqual(entry.parsed["title"], "x")
        self.assertEqual(entry.activity, 1000.0)
        self.assertEqual(entry.claimed_id, tl.uid(5))


class ChangedFileTest(CacheCase):
    def changed_only(self, path):
        states, opened, loads = self.gather_watching()
        self.assertEqual(opened, [path])
        self.assertEqual(loads, 1)
        return states

    def test_a_size_change_is_re_read(self):
        path, _ = self.converged_pair(5)
        self.converged_pair(6)
        self.build_cache()
        tl.write_record(self.a, tl.uid(5), 5_000_000_000, title="longer title")

        states = self.changed_only(path)

        self.assertEqual(states[0].records[tl.uid(5)].parsed["title"],
                         "longer title")

    def test_an_mtime_change_is_re_read(self):
        path, _ = self.converged_pair(5)
        self.converged_pair(6)
        self.build_cache()
        tl.set_mtime_ns(path, 6_000_000_000)

        states = self.changed_only(path)

        self.assertEqual(states[0].records[tl.uid(5)].mtime_ns, 6_000_000_000)

    def test_a_ctime_change_alone_is_re_read(self):
        """Same size, same mtime, new bytes: only ctime says it moved."""
        path, _ = self.converged_pair(5, title="aaa")
        self.converged_pair(6)
        self.build_cache()
        before = os.lstat(path)
        tl.write_record(self.a, tl.uid(5), 5_000_000_000, title="bbb")
        after = os.lstat(path)
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)
        self.assertNotEqual(before.st_ctime_ns, after.st_ctime_ns)

        states = self.changed_only(path)

        self.assertEqual(states[0].records[tl.uid(5)].parsed["title"], "bbb")
        plan = bridge.plan_sync(states)
        self.assertEqual(len(plan.writes), 1)

    def test_a_removed_file_drops_out_of_the_cache(self):
        path, _ = self.converged_pair(5)
        self.converged_pair(6)
        self.build_cache()
        os.unlink(path)

        cache = bridge.load_parse_cache(self.state_dir)
        bridge.gather(self.root, cache)

        self.assertIn(path, cache.old)
        self.assertNotIn(path, cache.new)
        self.assertTrue(cache.changed())


class BadCacheTest(CacheCase):
    def assert_ignored(self, payload):
        self.converged_pair(5)
        self.converged_pair(6)
        expected = bridge.plan_sync(bridge.gather(self.root))
        if isinstance(payload, bytes):
            with open(self.cache_path, "wb") as handle:
                handle.write(payload)
        cache = bridge.load_parse_cache(self.state_dir)
        states = bridge.gather(self.root, cache)
        self.assertEqual(bridge.plan_sync(states), expected)
        return cache

    def valid_payload(self, **overrides):
        self.converged_pair(5)
        self.converged_pair(6)
        cache = bridge.ParseCache()
        bridge.gather(self.root, cache)
        data = {"format": bridge.PARSE_CACHE_FORMAT,
                "version": bridge.__version__, "entries": cache.new}
        data.update(overrides)
        return json.dumps(data).encode("utf-8")

    def test_a_corrupt_cache_is_no_cache(self):
        cache = self.assert_ignored(b"{ not json")
        self.assertEqual(cache.old, {})

    def test_a_cache_from_another_version_is_no_cache(self):
        cache = self.assert_ignored(self.valid_payload(version="0.0.1"))
        self.assertEqual(cache.old, {})

    def test_a_cache_of_another_format_is_no_cache(self):
        cache = self.assert_ignored(self.valid_payload(format=0))
        self.assertEqual(cache.old, {})

    def test_entries_that_are_not_a_mapping_are_no_cache(self):
        cache = self.assert_ignored(self.valid_payload(entries=[1, 2]))
        self.assertEqual(cache.old, {})

    def test_a_directory_in_place_of_the_cache_is_no_cache(self):
        os.makedirs(self.cache_path)
        cache = self.assert_ignored(None)
        self.assertEqual(cache.old, {})

    def test_malformed_entries_are_misses_not_errors(self):
        self.converged_pair(5)
        self.converged_pair(6)
        cache = bridge.ParseCache()
        bridge.gather(self.root, cache)
        broken = {}
        for index, (path, raw) in enumerate(sorted(cache.new.items())):
            broken[path] = [None, "x", 3, raw[:4], raw[:-1]][index % 5]
        payload = {"format": bridge.PARSE_CACHE_FORMAT,
                   "version": bridge.__version__, "entries": broken}
        self.assert_ignored(json.dumps(payload).encode("utf-8"))

    def test_a_wrong_digest_type_is_a_miss(self):
        path, _ = self.converged_pair(5)
        cache = bridge.ParseCache()
        bridge.gather(self.root, cache)
        raw = list(cache.new[path])
        raw[5] = 12345
        entry = bridge.ParseCache({path: raw}).lookup(
            path, tuple(raw[:4]), True, os.path.basename(path))
        self.assertIsNone(entry)

    def test_a_digest_that_is_not_a_sha256_is_a_miss(self):
        path, _ = self.converged_pair(5)
        cache = bridge.ParseCache()
        bridge.gather(self.root, cache)
        for bad in ("", "abc", "G" * 64, "A" * 64, "a" * 63, "a" * 65):
            raw = list(cache.new[path])
            raw[5] = bad
            entry = bridge.ParseCache({path: raw}).lookup(
                path, tuple(raw[:4]), True, os.path.basename(path))
            self.assertIsNone(entry, bad)


class WhoWritesTheCacheTest(CacheCase):
    def test_a_dry_run_does_not_write_the_cache(self):
        self.converged_pair(5)
        tl.write_record(self.a, tl.uid(6), 5_000_000_000)

        bridge.sync_once(self.root, execute=False, state_dir=self.state_dir)

        self.assertFalse(os.path.exists(self.cache_path))
        self.assertEqual(os.listdir(self.state_dir), [])

    def test_status_does_not_write_the_cache(self):
        self.converged_pair(5)
        agents = os.path.join(self.base, "agents")
        with mock.patch("sys.stdout"):
            code = bridge.main(["status", "--user-data", self.base,
                                "--state-dir", self.state_dir,
                                "--agents-dir", agents],
                               runner=tl.RecordingRunner())
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.cache_path))

    def test_an_execute_run_writes_it_and_a_second_one_leaves_it_alone(self):
        self.converged_pair(5)
        tl.write_record(self.a, tl.uid(6), 5_000_000_000)

        bridge.sync_once(self.root, execute=True, state_dir=self.state_dir)
        with open(self.cache_path, "rb") as handle:
            data = json.loads(handle.read().decode("utf-8"))
        self.assertEqual(data["format"], bridge.PARSE_CACHE_FORMAT)
        self.assertEqual(data["version"], bridge.__version__)
        # Including the copy this run just wrote, so the next run reads nothing.
        self.assertIn(os.path.join(self.b, "local_%s.json" % tl.uid(6)),
                      data["entries"])
        first = os.lstat(self.cache_path)

        _, opened, loads = self.gather_watching()
        self.assertEqual((opened, loads), ([], 0))
        result = bridge.sync_once(self.root, execute=True,
                                  state_dir=self.state_dir)

        self.assertTrue(result.plan.is_empty())
        second = os.lstat(self.cache_path)
        self.assertEqual((first.st_ino, first.st_mtime_ns),
                         (second.st_ino, second.st_mtime_ns))
        self.assertFalse(os.path.exists(self.cache_path + ".tmp"))

    def test_an_unwritable_state_directory_costs_nothing_but_the_cache(self):
        self.converged_pair(5)
        missing = os.path.join(self.base, "no-such-state")
        result = bridge.sync_once(self.root, execute=True, state_dir=missing)
        self.assertTrue(result.plan.is_empty())
        self.assertFalse(os.path.exists(missing))


class SamePlanTest(CacheCase):
    def busy_tree(self):
        # drift both ways, a tie broken by lastActivityAt, a parse failure, an
        # id mismatch, a tombstone with a record to delete and one to copy
        tl.write_record(self.a, tl.uid(5), 7_000_000_000)
        tl.write_record(self.b, tl.uid(5), 5_000_000_000)
        tl.write_record(self.b, tl.uid(6), 6_000_000_000)
        tl.write_record(self.a, tl.uid(8), 6_000_000_000, last_activity=5)
        tl.write_record(self.b, tl.uid(8), 6_000_000_000, last_activity=9)
        tl.write_record(self.a, tl.uid(9), 4_000_000_000, raw=b"{ truncated")
        tl.write_record(self.b, tl.uid(9), 3_000_000_000)
        tl.write_record(self.a, tl.uid(10), 4_000_000_000,
                        raw=tl.record_bytes(tl.uid(99)))
        tl.write_record(self.a, tl.uid(12), 4_000_000_000)
        tl.write_record(self.b, tl.uid(12), 4_000_000_000)
        tl.write_tombstone(self.a, tl.uid(12), 8_000_000_000)

    def test_the_plan_is_the_same_with_and_without_the_cache(self):
        self.busy_tree()
        without = bridge.plan_sync(bridge.gather(self.root))
        self.build_cache()

        states, opened, _ = self.gather_watching()
        with_cache = bridge.plan_sync(states)

        self.assertEqual(opened, [])
        self.assertEqual(with_cache, without)
        self.assertEqual(with_cache.counts(), without.counts())
        self.assertTrue(without.writes and without.deletes
                        and without.tombstone_copies
                        and without.parse_failures and without.id_mismatches)

    def test_an_execute_run_from_the_cache_lands_the_same_tree(self):
        self.busy_tree()
        twin = os.path.join(self.base, "twin")
        shutil.copytree(self.base, twin, symlinks=True,
                        ignore=lambda d, names: ["twin", "state"]
                        if d == self.base else [])
        self.build_cache()

        bridge.sync_once(self.root, execute=True, state_dir=self.state_dir)
        bridge.sync_once(os.path.join(twin, tl.SESSIONS_DIRNAME), execute=True,
                         state_dir=os.path.join(twin, "state-uncached"))

        # Directory mtimes are incidental; every file's bytes and mtime match.
        def files(root):
            return {rel: item for rel, item in tl.snapshot(root).items()
                    if item[0] != "dir"}

        self.assertEqual(files(self.root),
                         files(os.path.join(twin, tl.SESSIONS_DIRNAME)))


class ChangedUnderUsTest(CacheCase):
    def test_a_winner_that_changed_before_its_bytes_were_loaded_is_not_copied(self):
        winner = tl.write_record(self.a, tl.uid(5), 7_000_000_000, title="old")
        self.converged_pair(6)
        self.build_cache()
        states = bridge.gather(self.root,
                               bridge.load_parse_cache(self.state_dir))
        # The app rewrites it after the listing but before the plan needs it.
        tl.write_record(self.a, tl.uid(5), 7_000_000_000, title="new!")

        with self.assertLogs(bridge.LOGGER, level="WARNING") as logs:
            plan = bridge.plan_sync(states)

        self.assertEqual(plan.writes, ())
        self.assertEqual(plan.records_seen, 2)
        self.assertIn(winner, "\n".join(logs.output))
        before = tl.snapshot(self.root)
        bridge.apply_plan(plan)
        self.assertEqual(tl.snapshot(self.root), before)

    def test_same_bytes_but_a_replaced_file_is_not_trusted(self):
        winner = tl.write_record(self.a, tl.uid(5), 7_000_000_000)
        self.build_cache()
        states = bridge.gather(self.root,
                               bridge.load_parse_cache(self.state_dir))
        with open(winner, "rb") as handle:
            raw = handle.read()
        os.unlink(winner)
        tl.write_record(self.a, tl.uid(5), 7_000_000_000, raw=raw)

        with self.assertLogs(bridge.LOGGER, level="WARNING"):
            plan = bridge.plan_sync(states)

        self.assertEqual(plan.writes, ())

    def test_a_changed_tombstone_is_not_copied_but_still_deletes(self):
        self.converged_pair(5)
        tomb = tl.write_tombstone(self.a, tl.uid(5), 8_000_000_000)
        self.build_cache()
        states = bridge.gather(self.root,
                               bridge.load_parse_cache(self.state_dir))
        tl.write_tombstone(self.a, tl.uid(5), 8_000_000_000,
                           content=b"1700000000999")

        with self.assertLogs(bridge.LOGGER, level="WARNING") as logs:
            plan = bridge.plan_sync(states)

        self.assertEqual(plan.tombstone_copies, ())
        self.assertEqual(len(plan.deletes), 2)
        self.assertIn(tomb, "\n".join(logs.output))

    def test_a_file_that_moves_while_being_read_is_not_cached(self):
        path = tl.write_record(self.a, tl.uid(5), 7_000_000_000)
        real_open = builtins.open

        def racing_open(target, *args, **kwargs):
            handle = real_open(target, *args, **kwargs)
            if target == path:
                tl.set_mtime_ns(path, 9_000_000_000)
            return handle

        cache = bridge.ParseCache()
        with mock.patch("bridge.open", create=True, side_effect=racing_open):
            bridge.gather(self.root, cache)

        self.assertNotIn(path, cache.new)


if __name__ == "__main__":
    unittest.main()

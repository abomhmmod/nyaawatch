# -*- coding: utf-8 -*-
"""Offline tests for NyaaWatch · مراقب nyaa (no network, nothing sent):   py -3 tests\\test_nyaawatch.py

They cover what changed on 2026-12-10: the bounded retry on a Telegram flood wait, the files named
after the bot, and the page published only when it changed."""
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the bot's folder
sys.path.insert(0, ROOT)

import nyaawatch as nw      # noqa: E402


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class Ok:
    """A Telegram answer: HTTP 200 with the given body."""
    status = 200

    def __init__(self, body=b'{"ok":true}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, body=b"{}"):
    return nw.urlerror.HTTPError("https://api.telegram.org/x", code, "err", {}, io.BytesIO(body))


def flood(seconds):
    return http_error(429, json.dumps({"ok": False, "parameters": {"retry_after": seconds}}).encode())


class Telegram(unittest.TestCase):
    def setUp(self):
        nw._flood_waited = 0.0
        self.sent, self.slept, self.answers = [], [], []

        def urlopen(req, timeout=None):
            self.sent.append(dict(nw.urlparse.parse_qsl(req.data.decode("utf-8"))))
            a = self.answers.pop(0)
            a = a() if callable(a) else a      # a fresh answer each time: an error's body is read once
            if isinstance(a, Exception):
                raise a
            return a
        for p in (mock.patch.object(nw.urlrequest, "urlopen", urlopen),
                  mock.patch.object(nw.time, "sleep", self.slept.append),
                  mock.patch.object(nw, "warn", lambda m: None)):
            p.start()
            self.addCleanup(p.stop)

    def send(self, text="x", html=False):
        return nw._send_telegram("T", "1", text, html)

    def test_accepted(self):
        self.answers = [Ok()]
        self.assertTrue(self.send())
        self.assertEqual(self.slept, [])

    def test_not_ok_is_not_sent(self):
        self.answers = [Ok(b'{"ok":false}')]
        self.assertFalse(self.send())

    def test_flood_wait_is_obeyed_then_sent(self):
        self.answers = [flood(7), Ok()]
        self.assertTrue(self.send())
        self.assertEqual(self.slept, [8])      # retry_after plus a second
        self.assertEqual(len(self.sent), 2)

    def test_flood_retries_are_capped(self):
        """Telegram keeps answering 429: the message is tried 1 + FLOOD_RETRIES times, then left unsent."""
        self.answers = [lambda: flood(3)] * 50
        self.assertFalse(self.send())
        self.assertEqual(len(self.sent), 1 + nw.FLOOD_RETRIES)
        self.assertEqual(self.slept, [4] * nw.FLOOD_RETRIES)

    def test_long_flood_wait_is_not_taken(self):
        self.answers = [lambda: flood(600)] * 5
        self.assertFalse(self.send())
        self.assertEqual((len(self.sent), self.slept), (1, []))

    def test_flood_budget_is_for_the_whole_run(self):
        """Many messages, each told to wait: the waiting of one run never passes FLOOD_WAIT_BUDGET."""
        self.answers = [lambda: flood(20)] * 200
        for _ in range(16):                    # a header and NOTIFY_CAP torrents
            self.assertFalse(self.send())
        self.assertLessEqual(sum(self.slept), nw.FLOOD_WAIT_BUDGET)
        self.assertLessEqual(len(self.sent), 16 + nw.FLOOD_WAIT_BUDGET // 21)

    def test_refused_html_is_sent_once_as_plain_text(self):
        self.answers = [http_error(400), Ok()]
        self.assertTrue(self.send("<b>A &amp; B</b>", html=True))
        self.assertEqual(self.sent[0].get("parse_mode"), "HTML")
        self.assertNotIn("parse_mode", self.sent[1])
        self.assertEqual(self.sent[1]["text"], "A & B")

    def test_refused_twice_stops(self):
        self.answers = [http_error(400), http_error(400), Ok()]
        self.assertFalse(self.send("<b>x</b>", html=True))
        self.assertEqual(len(self.sent), 2)

    def test_network_error_is_not_sent(self):
        self.answers = [nw.urlerror.URLError("down")]
        self.assertFalse(self.send())


class Unsent(unittest.TestCase):
    """What Telegram did not accept stays in state.json "unsent" and goes out in the next run."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        self.accept = set()
        self.calls = []

        def send(token, chat, text, html=False, buttons=None, verbose=False):
            self.calls.append(text)
            m = re.search(r"<b>T(\d+)</b>", text)
            return bool(m) and int(m.group(1)) in self.accept
        for p in (mock.patch.object(nw, "STATE_PATH", os.path.join(d, "state.json")),
                  mock.patch.object(nw, "ARCHIVE_PATH", os.path.join(d, "archive.json")),
                  mock.patch.object(nw, "DATA_DIR", d),
                  mock.patch.object(nw, "_send_telegram", send),
                  mock.patch.object(nw.time, "sleep", lambda s: None),
                  mock.patch.object(nw, "info", lambda m: None),
                  mock.patch.object(nw, "warn", lambda m: None),
                  mock.patch.dict(os.environ, {"TELEGRAM_TOKEN": "T", "TELEGRAM_CHAT_ID": "1"})):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def torrent(i):
        return {"id": i, "title": "T%d" % i, "status": "hidden"}

    def test_failed_message_waits_for_the_next_run(self):
        items = [self.torrent(i) for i in (1, 2, 3)]
        nw.save_archive(items)
        nw.save_state({"top": 3, "gaps": [], "unsent": []})
        self.accept = {1, 3}
        self.assertEqual(nw.notify_new(items), 2)
        self.assertEqual(nw.load_state()["unsent"], [2])
        self.assertEqual(nw.load_state()["top"], 3)
        self.accept = {2}
        self.assertEqual(nw.notify_new([]), 1)
        self.assertEqual(nw.load_state()["unsent"], [])
        self.calls.clear()
        self.assertEqual(nw.notify_new([]), 0)   # nothing is sent twice
        self.assertEqual(self.calls, [])

    def test_cap_per_run(self):
        items = [self.torrent(i) for i in range(1, nw.NOTIFY_CAP + 6)]
        nw.save_archive(items)
        self.accept = set(range(1, 100))
        self.assertEqual(nw.notify_new(items), nw.NOTIFY_CAP)
        self.assertEqual(len(nw.load_state()["unsent"]), 5)

    def test_a_run_cut_while_sending_loses_nothing(self):
        """The runner is killed at the second message: the first is not sent again, the rest are."""
        items, cut = [self.torrent(i) for i in (1, 2, 3)], []

        def send(token, chat, text, *a, **k):
            m = re.search(r"<b>T(\d+)</b>", text)
            if m and cut:
                raise KeyboardInterrupt
            if m:
                cut.append(int(m.group(1)))
            return True
        args = nw.build_parser().parse_args([])
        order = []
        with mock.patch.object(nw, "_send_telegram", send), self.assertRaises(KeyboardInterrupt):
            nw._commit_found(args, items, lambda: order.append((nw.load_state()["unsent"], len(nw.load_archive()))))
        self.assertEqual(order, [([3, 2, 1], 3)])       # both are on disk before the ids count as scanned
        self.assertEqual((cut, nw.load_state()["unsent"]), ([3], [2, 1]))
        self.accept = {1, 2}
        self.assertEqual(nw.notify_new([]), 2)


class Exit(unittest.TestCase):
    def test_a_scan_that_read_nothing_is_red(self):
        n = nw.MAX_CONSECUTIVE_BLOCKS
        for blocks, probed, code in ((n, n, 2), (n, n + 40, 0), (1, 1, 0), (0, 0, 0)):
            stats = {"blocks": blocks, "probed": probed, "found": 0, "deleted": 0, "committed": True}
            with mock.patch.object(nw, "scan", lambda a: ([], stats)), mock.patch.object(nw, "load_state", lambda: {}), \
                    mock.patch.object(nw, "_finalize", lambda *a: (0, 0, None)), mock.patch.object(nw, "info", lambda m: None), \
                    mock.patch.object(nw, "warn", lambda m: None), mock.patch.object(nw, "_setup_console", lambda: None):
                self.assertEqual(nw.main([]), code)


class Probe(unittest.TestCase):
    """Only a real page or a 404 counts as scanned."""
    PAGE = '<h3 class="panel-title">T</h3>'

    def probe(self, answers):
        args, failed = nw.build_parser().parse_args(["--delay", "0"]), []
        with mock.patch.object(nw, "http_get", lambda url, *a: answers[int(url.rsplit("/", 1)[1])]), \
                mock.patch.object(nw, "pause", lambda d: None), mock.patch.object(nw, "warn", lambda m: None), \
                mock.patch("builtins.print"):
            r = nw.probe_candidates("https://x", sorted(answers, reverse=True), args, lambda f, bad, low: failed.extend(bad))
        return r, failed

    def test_a_protection_page_is_not_a_scanned_page(self):
        (_, deleted, blocks, done), failed = self.probe(
            {9: (200, self.PAGE), 8: (200, "<title>Checking your browser</title>"), 7: (404, ""), 6: (302, ""), 5: (200, self.PAGE)})
        self.assertEqual((failed, deleted, blocks, done), ([8, 6], 1, 2, 5))

    def test_a_protection_page_every_time_stops_the_scan(self):
        (_, _, _, done), failed = self.probe({i: (200, "<title>wait</title>") for i in range(1, 60)})
        self.assertEqual(done, nw.MAX_CONSECUTIVE_BLOCKS)
        self.assertEqual(len(failed), done)


    def test_hidden_ones_after_the_latest_visible_are_found_at_once(self):
        hidden = self.PAGE + '<div class="panel-heading" style="background-color: darkgray;">'
        pages = {11: (200, hidden), 12: (404, ""), 13: (200, hidden), 14: (200, self.PAGE), 15: (404, ""), 16: (404, ""), 17: (200, hidden)}
        args, asked = nw.build_parser().parse_args(["--delay", "0"]), []

        def get(url, *a):
            asked.append(int(url.rsplit("/", 1)[1]))
            return pages[asked[-1]]
        with mock.patch.object(nw, "http_get", get), mock.patch.object(nw, "pause", lambda d: None), \
                mock.patch.object(nw, "info", lambda m: None):
            self.assertEqual([t["id"] for t in nw.peek(args, "https://x", 10)], [11, 13])
            self.assertEqual(asked, [11, 12, 13, 14, 15, 16])
            pages[11] = (503, "")
            self.assertEqual(nw.peek(args, "https://x", 10), [])         # the site refuses: not asked again
            self.assertEqual(asked[6:], [11])


class Names(unittest.TestCase):
    OLD = ("nyaa_hidden_torrents", "scan.yml", "nyaa-scan", "Nyaahiddenbot", "تيلغرام", "مراقب نياا")

    def test_files_are_named_after_the_bot(self):
        self.assertTrue(os.path.exists(os.path.join(ROOT,"nyaawatch.py")))
        self.assertEqual(sorted(os.listdir(os.path.join(ROOT,".github", "workflows"))), ["nyaawatch.yml"])
        wf = read(".github", "workflows", "nyaawatch.yml")
        self.assertIn("\nname: nyaawatch\n", "\n" + wf)
        self.assertIn("group: nyaawatch\n", wf)
        self.assertEqual(wf.count("python3 -B nyaawatch.py"), 2)
        for cmd in ("افحص الآن (GitHub).cmd", "رسالة تجربة (GitHub).cmd"):
            t = read(cmd)
            self.assertIn("set WF=nyaawatch.yml", t)
            self.assertIn("set REPO=abomhmmod/nyaawatch", t)
        self.assertIn("-f test_notify=true", read("رسالة تجربة (GitHub).cmd"))

    def test_no_old_name_is_left(self):
        guide = read("اقرأني.md")
        history = guide[guide.index("### التاريخ"):]
        texts = {"nyaawatch.py": read("nyaawatch.py"), "workflow": read(".github", "workflows", "nyaawatch.yml"),
                 "README.md": read("README.md"), "guide (before its history)": guide[:guide.index("### التاريخ")],
                 "scan launcher": read("افحص الآن (GitHub).cmd"), "test launcher": read("رسالة تجربة (GitHub).cmd"),
                 "log launcher": read("السجلّ (GitHub).cmd")}
        for name, t in texts.items():
            for old in self.OLD:
                self.assertNotIn(old, t, name)
        self.assertIn("nyaa_hidden_torrents.py", history)   # the history says what the files were called

    def test_guide(self):
        guide = read("اقرأني.md")
        self.assertTrue(guide.startswith("# NyaaWatch · مراقب nyaa"))
        heads = re.findall(r"^## (.+?)\s*$", guide, re.M)
        self.assertEqual(heads[:6], ["ماذا يفعل", "أين يعمل ومتى", "كيف أشغّله وأوقفه", "أين أسراره",
                                     "ماذا أفعل إذا توقّف", "ما لا يفعله"])
        self.assertTrue(read("README.md").startswith("# NyaaWatch · مراقب nyaa"))

    def test_owner_reads_the_arabic_name(self):
        src = read("nyaawatch.py")
        self.assertIn("✅ اختبار: إشعارات «مراقب nyaa» تعمل.", src)
        self.assertIn("✅ اختبار: إشعارات «مراقب nyaa» تعمل.", read("اقرأني.md"))
        self.assertIn("<title>مراقب nyaa — ", nw.HTML_TEMPLATE)
        self.assertIn('text=⚠️ مراقب nyaa: $2', read(".github", "workflows", "nyaawatch.yml"))


class Workflow(unittest.TestCase):
    def setUp(self):
        self.wf = read(".github", "workflows", "nyaawatch.yml")

    def job(self, name):
        m = re.search(r"\n  %s:\n(.*?)(?=\n  \w+:\n|\Z)" % name, self.wf, re.S)
        return m.group(1)

    def test_chain_follows_the_file_name(self):
        wake = self.job("wake")
        self.assertIn('wf="${GITHUB_WORKFLOW_REF#*/.github/workflows/}"', wake)   # no file name written in it
        self.assertIn("name: wake-30", wake)
        self.assertIn("needs: scan", wake)

    def test_page_is_published_only_when_needed(self):
        page, scan = self.job("page"), self.job("scan")
        self.assertIn("if: ${{ needs.scan.outputs.page == 'changed' || github.event_name == 'schedule' "
                      "|| inputs.publish_page == true }}", page)
        self.assertIn("name: github-pages", page)
        self.assertIn("path: docs", page)
        self.assertEqual(page.count("uses: actions/deploy-pages@"), 2)       # a second try when the first fails
        self.assertEqual(page.count("steps.deploy.outcome == 'failure'"), 2)
        self.assertIn("page: ${{ steps.save.outputs.page }}", scan)
        self.assertIn('git diff --cached --quiet -- docs/index.html || echo "page=changed" >> "$GITHUB_OUTPUT"', scan)

    def test_state_files_are_what_the_scan_saves(self):
        self.assertIn("git add archive.json state.json docs/index.html", self.job("scan"))


class Page(unittest.TestCase):
    def test_build(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(nw, "HTML_PATH", os.path.join(d, "docs", "index.html")):
                path = nw.build_html([{"id": 5, "title": "T5 </script>", "status": "hidden"}], 1)
                with open(path, encoding="utf-8") as f:
                    page = f.read()
        self.assertIn("<title>مراقب nyaa — التورنتات المخفيّة</title>", page)
        self.assertNotIn("__DATA__", page)
        self.assertNotIn("T5 </script>", page)

    def test_real_state_and_archive_load(self):
        st, arc = nw.load_state(), nw.load_archive()
        self.assertTrue({"top", "gaps", "unsent"} <= set(st))
        self.assertTrue(arc and all("id" in t for t in arc))


if __name__ == "__main__":
    unittest.main()

import base64
import contextlib
import datetime
import http.client
import http.server
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[3]
SKILL = REPO / "skills" / "team-tooling" / "bug-filer"
SCRIPT = SKILL / "scripts" / "ado_bug.py"
sys.path.insert(0, str(SKILL / "scripts"))

import ado_bug  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
PERMALINK = f"https://github.com/acme/ledger/blob/{SHA}/src/RetryPolicy.cs#L42"


def body(summary="LedgerClient 2.3.1 retries HTTP 409 until the caller times out.",
         steps="<ol><li>Call Post with a duplicate key.</li></ol>",
         actual=f'<ul><li>ShouldRetry treats 409 as transient: <a href="{PERMALINK}">RetryPolicy.cs</a></li></ul>',
         expected="<p>A 409 surfaces to the caller as a conflict.</p>",
         impact="<p>Checkout hangs for 30 seconds before failing.</p>",
         extra="",
         order=None):
    sections = {
        "Summary": f"<p>{summary}</p>",
        "Steps to reproduce": steps,
        "Actual": actual,
        "Expected": expected,
        "Impact": impact,
    }
    names = order or list(sections)
    html = "".join(f"<h3>{n}</h3>{sections[n]}" for n in names if n in sections)
    return html + extra + "<hr><p>Found by code review, not yet reproduced.</p>"


GOOD = body()


def prose(text):
    return body(impact=f"<p>{text}</p>")


class LintTests(unittest.TestCase):
    def test_good_body_is_clean(self):
        result = ado_bug.lint(GOOD)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.flags, [])

    def test_em_dash_char_and_entities_are_errors(self):
        for dash in ("—", "–", "&mdash;"):
            with self.subTest(dash=dash):
                errors = ado_bug.lint(prose(f"slow {dash} very slow")).errors
                self.assertEqual(len(errors), 1)
                self.assertIn("dash", errors[0])

    def test_github_blob_at_branch_is_error(self):
        branch = '<a href="https://github.com/acme/ledger/blob/main/src/a.py#L3">a</a>'
        errors = ado_bug.lint(body(actual=f"<p>{branch}</p>")).errors
        self.assertEqual(len(errors), 1)
        self.assertIn("40-character SHA", errors[0])

        at_sha = f'<a href="https://github.com/acme/ledger/tree/{SHA}/src">a</a>'
        self.assertEqual(ado_bug.lint(body(actual=f"<p>{at_sha}</p>")).errors, [])

        other_host = '<a href="https://gitlab.example/acme/ledger/blob/main/a.py">a</a>'
        self.assertEqual(ado_bug.lint(body(actual=f"<p>{other_host}</p>")).errors, [])

    def test_missing_empty_and_out_of_order_sections(self):
        missing = ado_bug.lint(body(order=["Summary", "Steps to reproduce", "Actual", "Expected"])).errors
        self.assertTrue(any("Impact" in e for e in missing), missing)

        empty = ado_bug.lint(body(expected="<p>  </p>")).errors
        self.assertTrue(any("Expected" in e for e in empty), empty)

        swapped = ado_bug.lint(body(order=["Summary", "Actual", "Steps to reproduce", "Expected", "Impact"])).errors
        self.assertTrue(any("order" in e for e in swapped), swapped)

        related = ado_bug.lint(body(extra="<h3>Related</h3><p>The 412 path has the same retry.</p>")).errors
        self.assertEqual(related, [])

    def test_credential_in_url_is_error(self):
        for url in ("https://x.example/f?sig=abc",
                    "https://x.example/f?api_key=1",
                    "https://x.example/f?access_token=1",
                    "https://user:pw@x.example/"):
            with self.subTest(url=url):
                errors = ado_bug.lint(prose(f'see <a href="{url}">this</a>')).errors
                self.assertEqual(len(errors), 1, errors)

        for url in (f"{PERMALINK}?token=abc", f"{PERMALINK}#access_token=abc"):
            with self.subTest(url=url):
                errors = ado_bug.lint(prose(f'see <a href="{url}">this</a>')).errors
                self.assertEqual(len(errors), 1, errors)

        for url in ("https://x.example/f?api-version=7.1&amp;keyword=retry",
                    PERMALINK,
                    PERMALINK.split("#")[0] + "#L10-L20"):
            with self.subTest(url=url):
                self.assertEqual(ado_bug.lint(prose(f'see <a href="{url}">this</a>')).errors, [])

    def test_every_srcset_candidate_is_checked(self):
        leaky = 'see <img srcset="https://x.example/a 1x, https://x.example/b?sig=secret 2x"> this'
        errors = ado_bug.lint(prose(leaky)).errors
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("https://x.example/b?sig=", errors[0])
        self.assertNotIn("secret", errors[0])

        clean = 'see <img srcset="https://x.example/a 1x, https://x.example/b 2x"> this'
        self.assertEqual(ado_bug.lint(prose(clean)).errors, [])

    def test_credential_in_url_fragment_is_error(self):
        errors = ado_bug.lint(prose('see <a href="https://x.example/cb#access_token=abc">this</a>')).errors
        self.assertEqual(len(errors), 1, errors)
        for anchor in ("retry-policy", "token-refresh", "password-reset"):
            with self.subTest(anchor=anchor):
                html = prose(f'see <a href="https://x.example/doc#{anchor}">this</a>')
                self.assertEqual(ado_bug.lint(html).errors, [])

    def test_function_key_with_plus_is_error(self):
        key = "aB3+dE5fG7hJ9kL1mN3pQ5rS7tV9wX1yZ3bC5dF7gH9j=="
        result = ado_bug.lint(body(extra=f'<a href="https://fn.example/api/run?code={key}">log</a>'))
        self.assertTrue(any("code" in e for e in result.errors), result.errors)

    def test_pwd_and_authorization_query_names_are_errors(self):
        for url in ("https://x.example/?pwd=Hunter2", "https://x.example/?authorization=Bearer%20abc"):
            with self.subTest(url=url):
                errors = ado_bug.lint(prose(f'see <a href="{url}">this</a>')).errors
                self.assertEqual(len(errors), 1, errors)

    def test_credential_value_under_harmless_name_is_error(self):
        key = "aB3+dE5fG7hJ9kL1mN3pQ5rS7tV9wX1yZ3bC5dF7gH9j=="
        errors = ado_bug.lint(prose(f'<a href="https://fn.example/api/run?q={key}">log</a>')).errors
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("'q'", errors[0])

    def test_guid_and_long_token_in_prose_are_flags_not_errors(self):
        token = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE"
        self.assertEqual(len(token), 32)
        for text, flags in (("trace 3f2a1b4c-0d9e-4f6a-8b7c-1d2e3f4a5b6c", 1),
                            (f"value {token}", 1),
                            (f"commit {SHA}", 0)):
            with self.subTest(text=text):
                result = ado_bug.lint(prose(text))
                self.assertEqual(result.errors, [])
                self.assertEqual(len(result.flags), flags, result.flags)

    def test_secret_assignment_in_prose_is_flag(self):
        result = ado_bug.lint(prose("sent password=Hunter2 in the body"))
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.flags), 1, result.flags)
        self.assertEqual(ado_bug.lint(prose("the password field is required")).flags, [])

    def test_shipped_template_lints_clean(self):
        template = (SKILL / "references" / "reprosteps-template.html").read_text(encoding="utf-8")
        result = ado_bug.lint(template)
        self.assertEqual((result.errors, result.flags), ([], []))
        self.assertIn("Related", [name for name, _ in ado_bug.parse_html(template).sections])

    def test_readback_href_entity_is_unescaped(self):
        parsed = ado_bug.parse_html('<a href="https://x.example/a?b=1&amp;c=2">x</a>')
        self.assertEqual(parsed.links, ["https://x.example/a?b=1&c=2"])

    def test_lint_cli_survives_cp1252_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "body.html"
            f.write_text(prose("slow — retry → fail"), encoding="utf-8")
            run = subprocess.run([sys.executable, str(SCRIPT), "lint", "--file", str(f)],
                                 env={**os.environ, "PYTHONIOENCODING": "cp1252"},
                                 capture_output=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertNotIn(b"UnicodeEncodeError", run.stderr)
        self.assertIn(b"ERROR", run.stdout)


class LintHardeningTests(unittest.TestCase):
    SECRET = "A" * 40 + "+/"

    def credential_errors(self, markup):
        return [e for e in ado_bug.lint(prose(markup)).errors if "credential" in e]

    def test_plus_in_secret_value_is_error(self):
        url = f"https://x.example/f?data={self.SECRET}"
        self.assertEqual(len(self.credential_errors(f'<a href="{url}">x</a>')), 1)

    def test_credential_in_src_and_other_url_attributes(self):
        url = f"https://x.example/f?sig={'a' * 8}"
        for markup in (f'<img src="{url}">', f'<form action="{url}"></form>',
                       f'<object data="{url}"></object>', f'<video poster="{url}"></video>',
                       f'<img srcset="{url} 2x, https://x.example/b 1x">'):
            with self.subTest(markup=markup):
                self.assertEqual(len(self.credential_errors(markup)), 1)

    def test_every_duplicate_url_attribute_is_checked(self):
        for markup in ('<a href="https://x.example/?token=abc" href="https://x.example/">x</a>',
                       '<a href="https://x.example/" href="https://x.example/?token=abc">x</a>'):
            with self.subTest(markup=markup):
                self.assertEqual(len(self.credential_errors(markup)), 1)

    def test_text_url_scheme_is_case_insensitive(self):
        for scheme in ("HTTPS", "Https", "HTTP"):
            with self.subTest(scheme=scheme):
                self.assertEqual(len(self.credential_errors(f"see {scheme}://x.example/?token=abc")), 1)

    def test_lint_output_masks_secret_values(self):
        cases = (
            ('<a href="https://x.example/f?sig=Zq7SecretValue">x</a>', "Zq7SecretValue", "x.example/f?sig="),
            ('<a href="https://bob:Zq7SecretValue@x.example/">x</a>', "Zq7SecretValue", "x.example"),
            (f'<a href="https://github.com/acme/ledger/blob/main/a.cs?token=Zq7SecretValue">x</a>',
             "Zq7SecretValue", "github.com/acme/ledger"),
            ("see https://x.example/f#access_token=Zq7SecretValue now", "Zq7SecretValue", "access_token="),
            ("sent password=Zq7SecretValue — then it failed", "Zq7SecretValue", "em or en dash"),
            ("value aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE", "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE", "aB3d"),
            ("trace 3f2a1b4c-0d9e-4f6a-8b7c-1d2e3f4a5b6c", "3f2a1b4c-0d9e-4f6a-8b7c-1d2e3f4a5b6c", "3f2a1b4c"),
            ("sent password=Zq7SecretValue in the body", "Zq7SecretValue", "password"),
        )
        for markup, secret, location in cases:
            with self.subTest(markup=markup):
                result = ado_bug.lint(prose(markup))
                output = "\n".join(result.errors + result.flags)
                self.assertTrue(output, "nothing was reported")
                self.assertNotIn(secret, output)
                self.assertIn(location, output)

    def test_dash_inside_masked_value_is_still_an_error(self):
        for markup in ("see https://x.example/?q=a&mdash;b now", "see https://x.example/?q=a—b now"):
            with self.subTest(markup=markup):
                errors = ado_bug.lint(prose(markup)).errors
                self.assertTrue(any("dash" in e for e in errors), errors)

    def test_credential_in_text_url_with_trailing_punctuation(self):
        for tail in (".", ",", ";", ")", "]", "!", "?", '"', "'"):
            with self.subTest(tail=tail):
                text = f"see https://x.example/f?code={self.SECRET}{tail}"
                self.assertEqual(len(self.credential_errors(text)), 1)

    def test_malformed_url_is_error_not_crash(self):
        for markup in ('<a href="https://[tenant].api.example.com/x">x</a>',
                       "see https://[tenant].api.example.com/x"):
            with self.subTest(markup=markup):
                errors = ado_bug.lint(prose(markup)).errors
                self.assertTrue(any(e.startswith("malformed URL: ") for e in errors), errors)

    def test_unknown_marked_section_does_not_crash(self):
        html = "<h3>Summary</h3><p>before <![x]> after</p>"
        parsed = ado_bug.parse_html(html)
        self.assertIn("before", parsed.text)
        self.assertIn("after", parsed.text)
        item = {"id": 1, "fields": {"Microsoft.VSTS.TCM.ReproSteps": html}}
        self.assertIn("before", ado_bug.summarize(item)["repro_excerpt"])

    def test_adjacent_blocks_are_separated(self):
        for html in ("<p>alpha</p><h3>Related</h3>",
                     "<ul><li>alpha</li></ul><table><tr><td>x</td><td>y</td></tr></table>",
                     "<blockquote>alpha</blockquote><pre>beta</pre><ol><li>g</li></ol><h4>delta</h4>"):
            with self.subTest(html=html):
                text = ado_bug.parse_html(html).text
                self.assertNotRegex(text, r"alphaRelated|alphax|xy|alphabeta|betag|gdelta")

    def test_text_url_is_not_glued_to_next_block(self):
        html = body(actual=f"<p>see {PERMALINK}</p>", impact="<p>x</p>")
        self.assertEqual(ado_bug.lint(html).errors, [])

    def test_bare_ampersand_before_entity_name_keeps_href_text(self):
        draft_html = '<a href="https://x.example/a?env=prod&region=us-east">x</a>'
        stored_html = '<a href="https://x.example/a?env=prod&amp;region=us-east">x</a>'
        self.assertEqual(ado_bug.parse_html(draft_html).links, ["https://x.example/a?env=prod&region=us-east"])
        self.assertEqual(ado_bug.parse_html(draft_html).links, ado_bug.parse_html(stored_html).links)
        self.assertEqual(ado_bug.parse_html("<p>a &#169; &copy; &amp;b &times</p>").text,
                         "a © © &b &times")

    def test_empty_impact_without_related_is_error(self):
        html = body(impact="")
        self.assertIn("empty section: Impact", ado_bug.lint(html).errors)

    def test_closing_line_ends_last_section_with_related(self):
        html = body(extra="<h3>Related</h3><p>The 412 path.</p>")
        sections = dict(ado_bug.parse_html(html).sections)
        self.assertEqual(sections["Related"], "The 412 path.")
        self.assertEqual(sections["Impact"], "Checkout hangs for 30 seconds before failing.")

    def test_azure_repos_commit_link_is_not_a_credential(self):
        base = "https://dev.azure.com/contoso/Widgets/_git/ledger?path=/src/x.cs"
        ok = f'<a href="{base}&version=GC{SHA}&line=42">x</a>'
        self.assertEqual(self.credential_errors(ok), [])
        branch = f'<a href="{base}&version=GB{"a" * 40}">x</a>'
        self.assertEqual(len(self.credential_errors(branch)), 1)

    def test_comment_flag_skips_section_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "c.html"
            f.write_text("<p>New evidence: same 409 retry in 2.3.2.</p>", encoding="utf-8")
            full = subprocess.run([sys.executable, str(SCRIPT), "lint", "--file", str(f)], capture_output=True)
            comment = subprocess.run([sys.executable, str(SCRIPT), "lint", "--file", str(f), "--comment"],
                                     capture_output=True)
        self.assertEqual(full.returncode, 1)
        self.assertEqual(comment.returncode, 0, comment.stdout)


def draft(**overrides):
    base = {"org": "contoso", "project": "Widgets",
            "title": "LedgerClient: retries a 409 forever instead of surfacing the conflict",
            "area": "Widgets\\Payments", "iteration": "Widgets", "severity": "3 - Medium", "priority": None,
            "tags": ["LedgerClient", "security"], "repro_steps_html": GOOD,
            "related": [101], "parent": None, "pbi": 101}
    base.update(overrides)
    return base


def readback(d, **field_overrides):
    rel_url = "https://dev.azure.com/contoso/0f0e-guid/_apis/wit/workItems/{}"
    relations = [{"rel": "System.LinkTypes.Related", "url": rel_url.format(i)} for i in d["related"]]
    if d.get("parent"):
        relations.append({"rel": "System.LinkTypes.Hierarchy-Reverse", "url": rel_url.format(d["parent"])})
    fields = {"System.Title": d["title"], "System.AreaPath": d["area"], "System.IterationPath": d["iteration"],
              "Microsoft.VSTS.Common.Severity": d["severity"], "System.Tags": "; ".join(d["tags"]),
              "Microsoft.VSTS.TCM.ReproSteps": d["repro_steps_html"], "System.State": "New"}
    fields.update(field_overrides)
    return {"id": 501, "fields": fields, "relations": relations}


class DraftTests(unittest.TestCase):
    def test_severity_1_rejected(self):
        errors = ado_bug.validate_draft(draft(severity="1 - Critical"))
        self.assertTrue(any("severity" in e.lower() for e in errors), errors)
        self.assertEqual(ado_bug.validate_draft(draft()), [])

    def test_missing_field_reported(self):
        d = draft()
        del d["iteration"]
        self.assertTrue(any("iteration" in e for e in ado_bug.validate_draft(d)))

    def test_lint_error_blocks_draft(self):
        errors = ado_bug.validate_draft(draft(repro_steps_html=prose("slow — very")))
        self.assertTrue(any("dash" in e for e in errors), errors)

    def test_draft_field_types(self):
        for key, value in (("tags", "LedgerClient"), ("tags", ["a", ""]), ("tags", [1]),
                           ("related", "101"), ("related", ["x"]), ("related", [1.5]),
                           ("parent", "abc"), ("parent", [7]), ("pbi", 1.5), ("pbi", True)):
            with self.subTest(key=key, value=value):
                errors = ado_bug.validate_draft(draft(**{key: value}))
                self.assertTrue(any(key in e for e in errors), errors)
        for key, value in (("related", [101, "102"]), ("parent", "77"), ("parent", None), ("pbi", None), ("pbi", 5)):
            with self.subTest(key=key, value=value):
                self.assertEqual(ado_bug.validate_draft(draft(**{key: value})), [])

    def test_text_fields_must_be_strings(self):
        for key in ("org", "project", "title", "area", "iteration", "repro_steps_html"):
            for value in (5, ["x"], {"a": 1}):
                with self.subTest(key=key, value=value):
                    errors = ado_bug.validate_draft(draft(**{key: value}))
                    self.assertIn(f"{key} must be text", errors)

    def test_title_dash_rejected(self):
        for dash in ("\u2014", "\u2013"):
            errors = ado_bug.validate_draft(draft(title=f"LedgerClient {dash} retries 409"))
            self.assertIn("title has an em or en dash", errors)

    def test_patch_ops(self):
        ops = ado_bug.build_create_patch(draft())
        by_path = {op["path"]: op for op in ops if op["path"].startswith("/fields/")}
        self.assertEqual(by_path["/fields/System.Title"]["value"], draft()["title"])
        self.assertEqual(by_path["/fields/System.Tags"]["value"], "LedgerClient; security")
        self.assertNotIn("/fields/Microsoft.VSTS.Common.Priority", by_path)
        self.assertTrue(all(op["op"] == "add" for op in ops))
        relations = [op["value"] for op in ops if op["path"] == "/relations/-"]
        self.assertEqual(relations, [{"rel": "System.LinkTypes.Related",
                                      "url": "https://dev.azure.com/contoso/_apis/wit/workItems/101"}])

        with_parent = ado_bug.build_create_patch(draft(parent=77, priority=2))
        rels = [op["value"]["rel"] for op in with_parent if op["path"] == "/relations/-"]
        self.assertIn("System.LinkTypes.Hierarchy-Reverse", rels)
        self.assertIn("/fields/Microsoft.VSTS.Common.Priority", [op["path"] for op in with_parent])

    def test_update_patch_replaces_fields_and_adds_only_missing_relations(self):
        current = readback(draft(related=[]))
        ops = ado_bug.build_update_patch(draft(related=[101]), current)
        self.assertTrue(all(op["op"] == "replace" for op in ops if op["path"].startswith("/fields/")))
        self.assertEqual(len([op for op in ops if op["path"] == "/relations/-"]), 1)
        self.assertEqual([op for op in ado_bug.build_update_patch(draft(), readback(draft()))
                          if op["path"] == "/relations/-"], [])

    def test_update_patch_removes_a_different_existing_parent_first(self):
        current = readback(draft(related=[], parent=77))
        current["relations"].append({"rel": "System.LinkTypes.Related",
                                     "url": "https://dev.azure.com/contoso/g/_apis/wit/workItems/5"})
        ops = ado_bug.build_update_patch(draft(related=[], parent=88), current)
        relation_ops = [op for op in ops if op["path"].startswith("/relations")]
        self.assertEqual([(op["op"], op["path"]) for op in relation_ops],
                         [("remove", "/relations/0"), ("add", "/relations/-")])
        self.assertTrue(relation_ops[1]["value"]["url"].endswith("/88"))
        same = ado_bug.build_update_patch(draft(related=[], parent=77), current)
        self.assertEqual([op for op in same if op["path"].startswith("/relations")], [])

    def test_update_patch_null_parent_removes_existing_parent_but_absent_key_keeps_it(self):
        current = readback(draft(related=[], parent=77))
        ops = ado_bug.build_update_patch(draft(related=[], parent=None), current)
        self.assertEqual([(op["op"], op["path"]) for op in ops if op["path"].startswith("/relations")],
                         [("remove", "/relations/0")])
        absent = draft(related=[])
        del absent["parent"]
        kept = ado_bug.build_update_patch(absent, current)
        self.assertEqual([op for op in kept if op["path"].startswith("/relations")], [])

    def test_update_patch_with_removal_starts_with_rev_test(self):
        current = readback(draft(related=[], parent=77))
        current["rev"] = 7
        ops = ado_bug.build_update_patch(draft(related=[], parent=88), current)
        self.assertEqual(ops[0], {"op": "test", "path": "/rev", "value": 7})
        plain = ado_bug.build_update_patch(draft(related=[], parent=77), current)
        self.assertNotIn("test", [op["op"] for op in plain])

    def test_readback_equal_after_ado_rewrites(self):
        d = draft(repro_steps_html=GOOD + '<p><a href="https://x.example/a?b=1&amp;c=2">log</a></p>')
        stored = "<div>" + d["repro_steps_html"].replace("<p>", '<p style="margin:0">') + "</div>"
        item = readback(d, **{"System.AreaPath": d["area"].upper(), "System.Tags": "security; ledgerclient",
                              "Microsoft.VSTS.TCM.ReproSteps": stored})
        self.assertEqual(ado_bug.diff_readback(d, item), [])

    def test_readback_names_a_parent_the_draft_did_not_ask_for(self):
        stray = readback(draft(related=[], parent=77))
        diffs = ado_bug.diff_readback(draft(related=[], parent=None), stray)
        self.assertTrue(any("77" in d and "parent" in d for d in diffs), diffs)
        self.assertTrue(any("77" in d for d in ado_bug.diff_readback(draft(related=[], parent=88), stray)))
        absent = draft(related=[])
        del absent["parent"]
        self.assertEqual(ado_bug.diff_readback(absent, stray), [])

    def test_readback_differences_named(self):
        d = draft()
        stored = d["repro_steps_html"].replace("<h3>Impact</h3>", "<p>Impact</p>")
        item = readback(d, **{"System.Title": "something else", "Microsoft.VSTS.TCM.ReproSteps": stored})
        item["relations"] = []
        diffs = ado_bug.diff_readback(d, item)
        self.assertEqual(len(diffs), 3, diffs)
        joined = "\n".join(diffs)
        for word in ("title", "relations", "Impact"):
            self.assertIn(word, joined)


def entry(id, **overrides):
    base = {"org": "contoso", "project": "Widgets", "id": str(id), "kind": "filed", "area": "Widgets\\Payments",
            "pbi": "101", "filed": "2026-12-07", "state": "New", "comments": "0", "assigned": "no",
            "checked": "2026-12-07", "note": ""}
    base.update(overrides)
    return base


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name) / "nested" / "home"
        patcher = mock.patch.dict(os.environ, {"BUG_FILER_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_round_trip_creates_home_and_escapes_pipes(self):
        self.assertFalse(self.home.exists())
        home = ado_bug.bug_filer_home()
        ado_bug.upsert_entry(home, entry(1, note="a|b", pbi=None))
        self.assertEqual(ado_bug.read_ledger(home)[0]["pbi"], "")
        self.assertEqual(ado_bug.read_ledger(home)[0]["note"], "a|b")
        self.assertEqual(ado_bug.read_ledger(home)[0]["area"], "Widgets\\Payments")

    def test_upsert_replaces_by_key_case_insensitive_org(self):
        home = ado_bug.bug_filer_home()
        ado_bug.upsert_entry(home, entry(1))
        ado_bug.upsert_entry(home, entry(1, org="CONTOSO", state="Committed"))
        ado_bug.upsert_entry(home, entry(2))
        entries = ado_bug.read_ledger(home)
        self.assertEqual([(e["id"], e["state"]) for e in entries], [("1", "Committed"), ("2", "New")])

    def test_only_if_absent_keeps_existing(self):
        home = ado_bug.bug_filer_home()
        ado_bug.upsert_entry(home, entry(1, kind="filed"))
        ado_bug.upsert_entry(home, entry(1, kind="commented"), only_if_absent=True)
        self.assertEqual(ado_bug.read_ledger(home)[0]["kind"], "filed")

    def test_interleaved_writers_lose_nothing(self):
        home = ado_bug.bug_filer_home()
        barrier = threading.Barrier(2)
        errors = []

        def writer(offset):
            barrier.wait()
            try:
                for i in range(25):
                    ado_bug.upsert_entry(home, entry(offset + i))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(n,)) for n in (0, 100)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(ado_bug.read_ledger(home)), 50)

    def test_stale_lock_is_broken(self):
        home = ado_bug.bug_filer_home()
        lock = home / "filed.md.lock"
        lock.write_text("")
        hour_ago = datetime.datetime.now().timestamp() - 3600
        os.utime(lock, (hour_ago, hour_ago))
        ado_bug.upsert_entry(home, entry(1), timeout=2)
        self.assertEqual(len(ado_bug.read_ledger(home)), 1)

    def test_lock_that_ages_during_wait_is_broken(self):
        home = ado_bug.bug_filer_home()
        (home / "filed.md.lock").write_text("")
        ado_bug.upsert_entry(home, entry(1), timeout=3, stale_after=0.3)
        self.assertEqual(len(ado_bug.read_ledger(home)), 1)

    def test_fresh_lock_times_out(self):
        home = ado_bug.bug_filer_home()
        (home / "filed.md.lock").write_text("")
        with self.assertRaises(TimeoutError):
            ado_bug.upsert_entry(home, entry(1), timeout=0.3, stale_after=60)

    def test_waiter_that_saw_stale_lock_does_not_delete_a_fresh_one(self):
        home = ado_bug.bug_filer_home()
        lock = home / "filed.md.lock"
        lock.write_text("stale")
        hour_ago = datetime.datetime.now().timestamp() - 3600
        os.utime(lock, (hour_ago, hour_ago))
        real_stat = os.stat
        swapped = []

        def stat(path, *a, **k):
            result = real_stat(path, *a, **k)
            if pathlib.Path(path) == lock and not swapped:
                swapped.append(True)
                lock.unlink()
                lock.write_text("owner-b")
            return result

        with mock.patch.object(ado_bug.os, "stat", stat):
            with self.assertRaises(TimeoutError):
                with ado_bug.ledger_lock(home, timeout=0.3, stale_after=60):
                    pass
        self.assertEqual(lock.read_text(), "owner-b")
        self.assertEqual([p.name for p in home.iterdir() if p.name.endswith(".stale")], [])

    def test_release_leaves_a_lock_another_owner_holds(self):
        home = ado_bug.bug_filer_home()
        lock = home / "filed.md.lock"
        with ado_bug.ledger_lock(home):
            lock.write_text("someone-else")
        self.assertEqual(lock.read_text(), "someone-else")

    def test_release_error_is_swallowed(self):
        home = ado_bug.bug_filer_home()
        with mock.patch.object(ado_bug.os, "remove", side_effect=PermissionError):
            with ado_bug.ledger_lock(home):
                pass

    def test_permission_error_on_lock_create_is_retried(self):
        home = ado_bug.bug_filer_home()
        real_open = os.open
        calls = []

        def flaky_open(path, *a, **k):
            if str(path).endswith(".lock") and len(calls) < 3:
                calls.append(path)
                raise PermissionError
            return real_open(path, *a, **k)

        with mock.patch.object(ado_bug.os, "open", flaky_open):
            ado_bug.upsert_entry(home, entry(1), timeout=3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(ado_bug.read_ledger(home)), 1)

    def test_permission_error_without_a_lock_file_times_out(self):
        home = ado_bug.bug_filer_home()
        real_open = os.open
        outcome = []

        def denied(path, *a, **k):
            if str(path).endswith(".lock"):
                raise PermissionError
            return real_open(path, *a, **k)

        def attempt():
            try:
                ado_bug.upsert_entry(home, entry(1), timeout=0.3)
            except TimeoutError as e:
                outcome.append(e)

        with mock.patch.object(ado_bug.os, "open", denied):
            worker = threading.Thread(target=attempt, daemon=True)
            worker.start()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "lock wait never reached its deadline")
        self.assertEqual(len(outcome), 1)

    def test_permission_error_on_replace_is_retried(self):
        home = ado_bug.bug_filer_home()
        real_replace = os.replace
        calls = []

        def flaky_replace(src, dst):
            if str(dst).endswith("filed.md") and len(calls) < 2:
                calls.append(dst)
                raise PermissionError
            return real_replace(src, dst)

        with mock.patch.object(ado_bug.os, "replace", flaky_replace),                 mock.patch.object(ado_bug.time, "sleep"):
            ado_bug.upsert_entry(home, entry(1))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(ado_bug.read_ledger(home)), 1)

    def test_default_wait_outlasts_stale_after(self):
        home = ado_bug.bug_filer_home()
        (home / "filed.md.lock").write_text("")
        waits = []
        real_monotonic = ado_bug.time.monotonic
        with mock.patch.object(ado_bug.time, "sleep", lambda s: waits.append(s)),                 mock.patch.object(ado_bug.time, "monotonic", lambda: real_monotonic() + len(waits) * 10):
            with self.assertRaises(TimeoutError):
                with ado_bug.ledger_lock(home, stale_after=100):
                    pass
        self.assertGreaterEqual(len(waits) * 10, 100)

    def test_padded_header_and_separator_rows_are_not_entries(self):
        home = ado_bug.bug_filer_home()
        header = "|  org  | project | id | kind | area | pbi | filed | state | comments | assigned | checked | note |"
        sep = "| --- | :---: | ---: | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
        row = "| contoso | Widgets | 7 | filed | A | | 2026-12-07 | New | 0 | no | 2026-12-07 | |"
        text = "\n".join(["# bug-filer ledger", "", header, sep, row]) + "\n"
        (home / "filed.md").write_text(text, encoding="utf-8")
        self.assertEqual([e["id"] for e in ado_bug.read_ledger(home)], ["7"])

    def test_write_failure_leaves_old_ledger(self):
        home = ado_bug.bug_filer_home()
        ado_bug.upsert_entry(home, entry(1))
        before = (home / "filed.md").read_bytes()
        (home / "filed.md.tmp").mkdir()
        with self.assertRaises(OSError):
            ado_bug.upsert_entry(home, entry(2))
        self.assertEqual((home / "filed.md").read_bytes(), before)
        self.assertFalse((home / "filed.md.lock").exists())


class FakeResponse:
    def __init__(self, status, payload, content_type):
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def read(self):
        return self._body


class SequencedPayload:
    def __init__(self, queue):
        self.queue = queue

    def next(self):
        return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]


class FakeAdo:
    """Opener stand-in: routes (method, url regex) to canned responses and records requests."""

    def __init__(self):
        self.routes = []
        self.requests = []

    def on(self, method, pattern, payload=None, status=200, content_type="application/json; charset=utf-8"):
        self.routes.append((method, re.compile(pattern), status, payload if payload is not None else {}, content_type))
        return self

    def on_sequence(self, method, pattern, payloads):
        queue = list(payloads)
        self.routes.append((method, re.compile(pattern), 200, SequencedPayload(queue),
                            "application/json; charset=utf-8"))
        return self

    def __call__(self, req, timeout=None):
        body = json.loads(req.data) if req.data else None
        self.requests.append({"method": req.get_method(), "url": req.full_url,
                              "headers": dict(req.header_items()), "body": body})
        for method, pattern, status, payload, content_type in reversed(self.routes):
            if method == req.get_method() and pattern.search(req.full_url):
                if isinstance(payload, BaseException):
                    raise payload
                if isinstance(payload, SequencedPayload):
                    payload = payload.next()
                response = FakeResponse(status, payload, content_type)
                if status >= 300:
                    raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(response.read()))
                return response
        raise AssertionError(f"unrouted {req.get_method()} {req.full_url}")

    def urls(self, method=None):
        return [r["url"] for r in self.requests if method in (None, r["method"])]

    def wiql(self):
        return [r["body"]["query"] for r in self.requests if "/wiql" in r["url"]]


def item(id, title="LedgerClient: retries 409", state="New", area="Widgets\\Payments",
         creator="Pat Doe", tags="LedgerClient", created="2026-11-20T10:00:00Z",
         closed=None, changed="2026-11-21T10:00:00Z", relations=None, repro="<h3>Summary</h3><p>x</p>"):
    fields = {"System.Title": title, "System.State": state, "System.AreaPath": area,
              "System.IterationPath": "Widgets", "System.CreatedDate": created,
              "System.ChangedDate": changed,
              "System.CreatedBy": {"displayName": creator, "uniqueName": creator.replace(" ", ".") + "@contoso.example"},
              "System.Tags": tags, "Microsoft.VSTS.Common.Severity": "3 - Medium",
              "Microsoft.VSTS.TCM.ReproSteps": repro}
    if closed:
        fields["Microsoft.VSTS.Common.ClosedDate"] = closed
    return {"id": id, "fields": fields, "relations": relations or []}


STATES = {"value": [{"name": "New", "category": "Proposed"}, {"name": "Committed", "category": "InProgress"},
                    {"name": "Resolved", "category": "Resolved"}, {"name": "Done", "category": "Completed"},
                    {"name": "Removed", "category": "Removed"}]}

ORG = ["--org", "contoso", "--project", "Widgets"]


class AdoTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.fake = FakeAdo()
        patches = [mock.patch.object(ado_bug, "_OPENER", self.fake),
                   mock.patch.dict(os.environ, {"AZURE_DEVOPS_EXT_PAT": "secretpat", "BUG_FILER_HOME": str(self.home)})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def write_config(self, creators=("Integration Bot",), tags=("CustomerCase",)):
        (self.home / "config.json").write_text(
            json.dumps({"exclude_creators": list(creators), "exclude_tags": list(tags)}), encoding="utf-8")

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ado_bug.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def client(self):
        return ado_bug.AdoClient("contoso", "Widgets", "secretpat", opener=self.fake)


class ClientTests(AdoTestCase):
    def test_auth_header_is_basic_with_empty_user_and_pat_never_in_errors(self):
        self.fake.on("GET", r"/wit/workitems/7\?", item(7))
        self.client().request("GET", "wit/workitems/7", api_version="7.1")
        expected = "Basic " + base64.b64encode(b":secretpat").decode()
        self.assertEqual(self.fake.requests[0]["headers"]["Authorization"], expected)

        self.fake.on("GET", r"/wit/workitems/8\?", {"message": "TF400813: not authorized"}, status=401)
        with self.assertRaises(ado_bug.AdoError) as caught:
            self.client().request("GET", "wit/workitems/8", api_version="7.1")
        self.assertEqual(caught.exception.status, 401)
        self.assertNotIn("secretpat", str(caught.exception))
        self.assertNotIn(base64.b64encode(b":secretpat").decode(), str(caught.exception))

    def test_203_html_page_is_auth_error(self):
        self.fake.on("GET", r"/wit/workitems", b"<html>Sign in</html>", status=203, content_type="text/html")
        code, _, err = self.run_main("get", *ORG, "--id", "7")
        self.assertEqual(code, 5)
        self.assertIn("ADO auth failed", err)

    def test_wiql_literal_doubles_quotes(self):
        self.assertEqual(ado_bug.wiql_literal("Can't"), "'Can''t'")
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": []})
        self.run_main("recent", *ORG, "--area", "Widgets\\Pay'ments")
        self.assertIn("'Widgets\\Pay''ments'", self.fake.wiql()[0])

    def test_get_items_chunks_at_200(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": []})
        ado_bug.get_items(self.client(), list(range(1, 251)))
        gets = self.fake.urls("GET")
        self.assertEqual(len(gets), 2)
        counts = [len(re.search(r"ids=([0-9,%C]+)", u).group(1).replace("%2C", ",").split(",")) for u in gets]
        self.assertEqual(counts, [200, 50])

    def test_api_versions_pinned(self):
        self.fake.on("GET", r"/wit/workitems", {"value": [item(7)]})
        self.fake.on("GET", r"/comments", {"comments": []})
        self.run_main("get", *ORG, "--id", "7")
        self.client().request("GET", "wit/workItems/1/comments", api_version=ado_bug.API_VERSIONS["comments"])
        self.assertIn("api-version=7.1", self.fake.urls()[0])
        self.assertNotIn("preview", self.fake.urls()[0])
        self.assertIn("api-version=7.1-preview.4", self.fake.urls()[-1])

    def test_get_items_omits_unreadable_ids(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(7), None]})
        found = ado_bug.get_items(self.client(), [7, 8])
        self.assertEqual([i["id"] for i in found], [7])
        self.assertIn("errorPolicy=omit", self.fake.urls()[0])

    def test_dropped_connection_is_ado_error_with_status_0(self):
        self.fake.on("GET", r"/wit/workitems", http.client.RemoteDisconnected("closed"))
        with self.assertRaises(ado_bug.AdoError) as caught:
            self.client().request("GET", "wit/workitems/7", api_version="7.1")
        self.assertEqual(caught.exception.status, 0)

    def test_every_request_suppresses_signin_redirect(self):
        self.fake.on("GET", r"/wit/workitems/7\?", item(7))
        self.client().request("GET", "wit/workitems/7", api_version="7.1")
        headers = {k.lower(): v for k, v in self.fake.requests[0]["headers"].items()}
        self.assertEqual(headers.get("x-tfs-fedauthredirect"), "Suppress")

    def test_signin_redirect_is_auth_failure(self):
        redirect = urllib.error.HTTPError("u", 302, "Found",
                                          {"Location": "https://login.example.test/_signin?realm=x"}, io.BytesIO(b""))
        self.fake.on("GET", r"/wit/workitems", redirect)
        code, _, err = self.run_main("get", *ORG, "--id", "7")
        self.assertEqual(code, 5)
        self.assertIn("ADO auth failed", err)

    def test_reset_while_reading_error_body_is_ado_error(self):
        class Resetting:
            def read(self, *args):
                raise ConnectionResetError("reset")

            def close(self):
                pass

        failure = urllib.error.HTTPError("u", 500, "err", {}, Resetting())
        self.fake.on("GET", r"/wit/workitems", failure)
        with self.assertRaises(ado_bug.AdoError) as caught:
            self.client().request("GET", "wit/workitems/7", api_version="7.1")
        self.assertEqual(caught.exception.status, 500)

    def test_unreadable_2xx_body_is_ado_error(self):
        self.fake.on("GET", r"/wit/workitems", b"{not json")
        with self.assertRaises(ado_bug.AdoError) as caught:
            self.client().request("GET", "wit/workitems/7", api_version="7.1")
        self.assertEqual(caught.exception.status, 200)
        self.assertIn("unreadable body on GET wit/workitems/7", str(caught.exception))

    def test_definitely_rejected_classification(self):
        rejected = (203, 302, 400, 401, 404, 409)
        unknown = (500, 503, 408, 429, 200)
        for status in rejected:
            self.assertTrue(ado_bug.AdoError(status, "x").definitely_rejected, status)
        for status in unknown:
            self.assertFalse(ado_bug.AdoError(status, "x").definitely_rejected, status)

    def test_unopened_connection_is_rejected_lost_connection_is_not(self):
        self.fake.on("GET", r"/wit/workitems", urllib.error.URLError("refused"))
        with self.assertRaises(ado_bug.AdoError) as refused:
            self.client().request("GET", "wit/workitems/7", api_version="7.1")
        self.assertEqual(refused.exception.status, 0)
        self.assertTrue(refused.exception.definitely_rejected)
        self.fake.on("GET", r"/wit/workitems", http.client.RemoteDisconnected("closed"))
        with self.assertRaises(ado_bug.AdoError) as lost:
            self.client().request("GET", "wit/workitems/7", api_version="7.1")
        self.assertFalse(lost.exception.definitely_rejected)

    def test_empty_bug_states_is_an_error(self):
        self.fake.on("GET", r"/workitemtypes/Bug/states", {"value": []})
        with self.assertRaises(ado_bug.AdoError) as caught:
            ado_bug.state_categories(self.client())
        self.assertIn("no Bug states", str(caught.exception))

    def test_redirect_is_refused_and_auth_not_forwarded(self):
        hits = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        target = http.server.HTTPServer(("127.0.0.1", 0), Target)

        class Redirector(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
                self.end_headers()

            def log_message(self, *args):
                pass

        source = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
        for server in (target, source):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

        client = ado_bug.AdoClient("contoso", "Widgets", "secretpat")
        client.base_host = f"http://127.0.0.1:{source.server_port}"
        with self.assertRaises(ado_bug.AdoError) as caught:
            client.request("GET", "wit/workitems/1", api_version="7.1")
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(hits, [])


class WriteCommandTests(AdoTestCase):
    def write_draft(self, d=None):
        path = self.home / "draft.json"
        path.write_text(json.dumps(d or draft()), encoding="utf-8")
        return path

    def route_create(self, stored=None, readback_status=200):
        d = draft()
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", {"id": 501, "fields": {}})
        self.fake.on("GET", r"/wit/workitems\?", {"value": [stored or readback(d)]}, status=readback_status)

    def posts(self):
        return [r for r in self.fake.requests if r["method"] == "POST"]

    def test_create_happy_path(self):
        self.route_create()
        path = self.write_draft()
        code, out, _ = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0]["headers"]["Content-type"], "application/json-patch+json")
        self.assertIn("501 https://dev.azure.com/contoso/Widgets/_workitems/edit/501", out)
        ledger = ado_bug.read_ledger(self.home)
        self.assertEqual([(e["id"], e["kind"], e["pbi"]) for e in ledger], [("501", "filed", "101")])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["created_id"], 501)

    def test_create_mismatch_ledgers_and_exits_4(self):
        self.route_create(stored=readback(draft(), **{"System.Title": "rewritten"}))
        code, out, err = self.run_main("create", *ORG, "--draft", str(self.write_draft()))
        self.assertEqual(code, 4)
        self.assertIn("501", out)
        self.assertIn("title", err)
        e = ado_bug.read_ledger(self.home)[0]
        self.assertEqual(e["kind"], "verify-mismatch")
        self.assertIn("title", e["note"])

    def test_create_readback_failure_still_ledgers(self):
        self.route_create(readback_status=500)
        code, out, _ = self.run_main("create", *ORG, "--draft", str(self.write_draft()))
        self.assertEqual(code, 4)
        self.assertIn("501", out)
        e = ado_bug.read_ledger(self.home)[0]
        self.assertEqual(e["kind"], "verify-mismatch")
        self.assertTrue(e["note"].startswith("read-back did not complete"), e["note"])

    def test_create_refuses_second_run_of_same_draft(self):
        self.route_create()
        path = self.write_draft()
        self.run_main("create", *ORG, "--draft", str(path))
        code, _, err = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 1)
        self.assertIn("501", err)
        self.assertEqual(len(self.posts()), 1)

    def test_create_refuses_project_mismatch(self):
        self.route_create()
        code, _, _ = self.run_main("create", "--org", "contoso", "--project", "Other",
                                   "--draft", str(self.write_draft()))
        self.assertEqual((code, self.posts()), (1, []))

    def test_create_refuses_lint_errors(self):
        self.route_create()
        path = self.write_draft(draft(repro_steps_html=prose("slow — very")))
        code, _, err = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual((code, self.posts()), (1, []))
        self.assertIn("dash", err)

    def test_create_lost_response_exits_6_and_blocks_rerun(self):
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", TimeoutError("read timed out"))
        path = self.write_draft()
        code, _, err = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 6)
        self.assertIn("outcome unknown", err)
        self.assertIn("create_attempted", json.loads(path.read_text(encoding="utf-8")))
        code, _, err = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual((code, len(self.posts())), (1, 1))
        self.assertIn("create_attempted", err)

    def test_create_rejected_by_ado_clears_attempt(self):
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", {"message": "TF401347: Invalid area path"}, status=400)
        path = self.write_draft()
        code, _, _ = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 5)
        self.assertNotIn("create_attempted", json.loads(path.read_text(encoding="utf-8")))
        self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(len(self.posts()), 2)

    def test_update_refuses_other_id_wrong_project_or_lint_errors(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": [readback(draft())]})
        self.fake.on("PATCH", r"/wit/workitems/", {"id": 1})
        cases = [(draft(created_id=501), ORG, "999"),
                 (draft(), ORG, "501"),
                 (draft(created_id=501), ["--org", "contoso", "--project", "Other"], "501"),
                 (draft(created_id=501, repro_steps_html=prose("slow — very")), ORG, "501")]
        for d, target, id in cases:
            code, _, _ = self.run_main("update", *target, "--id", id, "--draft", str(self.write_draft(d)))
            self.assertEqual(code, 1, d)
        self.assertEqual([r for r in self.fake.requests if r["method"] == "PATCH"], [])
        self.assertEqual(ado_bug.read_ledger(self.home), [])

    def test_malformed_org_or_project_is_refused_cleanly(self):
        self.route_create()
        self.fake.on("GET", r"/wit/workitems\?", {"value": [readback(draft())]})
        for key, value in (("org", None), ("project", 5)):
            for command in (("create",), ("update", "--id", "501")):
                with self.subTest(key=key, command=command[0]):
                    path = self.write_draft(draft(created_id=501, **{key: value}))
                    code, _, err = self.run_main(*command, *ORG, "--draft", str(path))
                    self.assertEqual(code, 1)
                    self.assertIn(key, err)
        self.assertEqual(self.fake.requests, [])

    def test_comment_with_credential_url_is_refused(self):
        html_file = self.home / "comment.html"
        html_file.write_text('<p>See <a href="https://fn.example/api/x?code=Zq7SecretValue">this</a></p>',
                             encoding="utf-8")
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(900)]})
        self.fake.on("POST", r"/comments\?", {"id": 33})
        code, _, err = self.run_main("comment", *ORG, "--id", "900", "--file", str(html_file))
        self.assertEqual((code, self.posts()), (1, []))
        self.assertIn("code", err)
        self.assertNotIn("Zq7SecretValue", err)

    def test_update_fixes_mismatch_entry(self):
        ado_bug.upsert_entry(self.home, entry(501, kind="verify-mismatch", note="title: expected x"))
        d = draft(created_id=501)
        self.fake.on_sequence("GET", r"/wit/workitems\?", [
            {"value": [readback(draft(), **{"System.Title": "old"})]},
            {"value": [readback(draft())]}])
        self.fake.on("PATCH", r"/wit/workitems/501\?", {"id": 501})
        path = self.write_draft(d)
        code, _, _ = self.run_main("update", *ORG, "--id", "501", "--draft", str(path))
        self.assertEqual(code, 0)
        patch = [r for r in self.fake.requests if r["method"] == "PATCH"][0]
        self.assertIn({"op": "replace", "path": "/fields/System.Title", "value": d["title"]}, patch["body"])
        e = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((e["kind"], e["note"]), ("filed", ""))

    def test_create_readback_diff_per_field_exits_4(self):
        cases = {"area": {"System.AreaPath": "Widgets\\Orders"},
                 "iteration": {"System.IterationPath": "Widgets\\Sprint 9"},
                 "tags": {"System.Tags": "LedgerClient"}}
        for key, override in cases.items():
            with self.subTest(key=key):
                self.fake.routes.clear()
                self.route_create(stored=readback(draft(), **override))
                code, _, err = self.run_main("create", *ORG, "--draft", str(self.write_draft()))
                self.assertEqual(code, 4)
                self.assertRegex(err, rf"MISMATCH: {key}:")

    def test_comment_ledgers_once_and_adds_related(self):
        html_file = self.home / "comment.html"
        html_file.write_text(f'<p>Same failure in 2.3.1: <a href="{PERMALINK}">RetryPolicy.cs</a></p>', encoding="utf-8")
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(900, relations=[])]})
        self.fake.on("POST", r"/wit/workItems/900/comments\?", {"id": 33})
        self.fake.on("GET", r"/wit/workItems/900/comments/33\?",
                     {"id": 33, "text": html_file.read_text(encoding="utf-8")})
        self.fake.on("PATCH", r"/wit/workitems/900\?", {"id": 900})
        self.fake.on("GET", r"/wit/workItems/900/comments\?", {"totalCount": 1, "comments": []})
        code, _, _ = self.run_main("comment", *ORG, "--id", "900", "--file", str(html_file), "--related", "101")
        self.assertEqual(code, 0)
        self.assertIn("api-version=7.1-preview.4", [r["url"] for r in self.posts()][0])
        self.assertIn("format=html", [r["url"] for r in self.posts()][0])
        patches = [r for r in self.fake.requests if r["method"] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["body"][0]["value"]["rel"], "System.LinkTypes.Related")
        self.assertEqual(ado_bug.read_ledger(self.home)[0]["kind"], "commented")

        ado_bug.upsert_entry(self.home, entry(901, kind="filed"))
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(901, relations=[])]})
        self.fake.on("POST", r"/wit/workItems/901/comments\?", {"id": 34})
        self.fake.on("GET", r"/wit/workItems/901/comments\?", {"totalCount": 4, "comments": []})
        self.fake.on("GET", r"/wit/workItems/901/comments/34\?",
                     {"id": 34, "text": html_file.read_text(encoding="utf-8")})
        self.run_main("comment", *ORG, "--id", "901", "--file", str(html_file))
        kinds = {e["id"]: e["kind"] for e in ado_bug.read_ledger(self.home)}
        self.assertEqual(kinds["901"], "filed")
        row = {e["id"]: e for e in ado_bug.read_ledger(self.home)}["901"]
        self.assertEqual((row["comments"], row["state"], row["pbi"]), ("4", "New", "101"))

    def test_comment_readback_missing_link_exits_4(self):
        html_file = self.home / "comment.html"
        html_file.write_text(f'<p>See <a href="{PERMALINK}">this</a></p>', encoding="utf-8")
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(900)]})
        self.fake.on("POST", r"/wit/workItems/900/comments\?", {"id": 33})
        self.fake.on("GET", r"/wit/workItems/900/comments/33\?", {"id": 33, "text": "<p>See this</p>"})
        self.fake.on("GET", r"/wit/workItems/900/comments\?", {"totalCount": 1, "comments": []})
        code, _, err = self.run_main("comment", *ORG, "--id", "900", "--file", str(html_file))
        self.assertEqual(code, 4)
        self.assertIn("link", err)
        self.assertEqual([e["id"] for e in ado_bug.read_ledger(self.home)], ["900"])

    def attempt_marker(self, path):
        return "create_attempted" in json.loads(path.read_text(encoding="utf-8"))

    def test_create_prints_id_when_every_later_step_fails(self):
        self.route_create()
        path = self.write_draft()
        real_write = ado_bug._write_draft
        writes = []

        def flaky_write(target, d):
            writes.append(d)
            if "created_id" in d:
                raise OSError("disk full")
            real_write(target, d)

        with mock.patch.object(ado_bug, "_write_draft", flaky_write), \
                mock.patch.object(ado_bug, "upsert_entry", side_effect=OSError("locked")):
            code, out, err = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 4)
        self.assertIn("501 https://dev.azure.com/contoso/Widgets/_workitems/edit/501", out)
        self.assertIn("IS filed", err)
        self.assertIn("draft", err)
        self.assertIn("ledger", err)

    def test_create_non_ado_readback_failure_exits_4_with_id(self):
        d = draft()
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", {"id": 501, "fields": {}})
        self.fake.on("GET", r"/wit/workitems\?", ValueError("boom"))
        code, out, err = self.run_main("create", *ORG, "--draft", str(self.write_draft(d)))
        self.assertEqual(code, 4)
        self.assertIn("501", out)
        self.assertIn("read-back", err)
        self.assertEqual(ado_bug.read_ledger(self.home)[0]["kind"], "verify-mismatch")

    def test_create_server_errors_and_throttling_stay_unknown(self):
        for status in (500, 408, 429):
            with self.subTest(status=status):
                self.fake.on("POST", r"/wit/workitems/\$Bug\?", {"message": "x"}, status=status)
                path = self.write_draft()
                code, _, err = self.run_main("create", *ORG, "--draft", str(path))
                self.assertEqual(code, 6)
                self.assertIn("outcome unknown", err)
                self.assertTrue(self.attempt_marker(path))

    def test_create_definite_rejections_clear_the_marker(self):
        redirect = urllib.error.HTTPError("u", 302, "Found", {"Location": "https://login.example.test/_signin"},
                                          io.BytesIO(b""))
        cases = {"401": ({"message": "no"}, 401), "403": ({"message": "no"}, 403),
                 "redirect": (redirect, 302), "unopened": (urllib.error.URLError("refused"), 200)}
        for name, (payload, status) in cases.items():
            with self.subTest(name=name):
                self.fake.on("POST", r"/wit/workitems/\$Bug\?", payload, status=status)
                path = self.write_draft()
                code, _, _ = self.run_main("create", *ORG, "--draft", str(path))
                self.assertEqual(code, 5)
                self.assertFalse(self.attempt_marker(path))

    def test_create_lost_connection_after_send_stays_unknown(self):
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", http.client.RemoteDisconnected("closed"))
        path = self.write_draft()
        code, _, _ = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 6)
        self.assertTrue(self.attempt_marker(path))

    def test_create_unreadable_response_body_stays_unknown(self):
        self.fake.on("POST", r"/wit/workitems/\$Bug\?", b"{truncated")
        path = self.write_draft()
        code, _, _ = self.run_main("create", *ORG, "--draft", str(path))
        self.assertEqual(code, 6)
        self.assertTrue(self.attempt_marker(path))

    def test_create_bad_relation_id_leaves_no_marker_and_posts_nothing(self):
        for bad in (draft(related=["abc"]), draft(related=[], parent="x1")):
            path = self.write_draft(bad)
            code, _, _ = self.run_main("create", *ORG, "--draft", str(path))
            self.assertEqual((code, self.posts()), (1, []))
            self.assertFalse(self.attempt_marker(path))

    def test_update_accepts_digit_string_created_id_and_refuses_junk(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": [readback(draft())]})
        self.fake.on("PATCH", r"/wit/workitems/501\?", {"id": 501})
        self.fake.on("GET", r"/wit/workItems/501/comments\?", {"totalCount": 0, "comments": []})
        code, _, _ = self.run_main("update", *ORG, "--id", "501", "--draft",
                                   str(self.write_draft(draft(created_id="501"))))
        self.assertEqual(code, 0)
        patches = len([r for r in self.fake.requests if r["method"] == "PATCH"])
        for junk in ("abc", "", [501], None, 502):
            code, _, err = self.run_main("update", *ORG, "--id", "501", "--draft",
                                         str(self.write_draft(draft(created_id=junk))))
            self.assertEqual(code, 1, junk)
        self.assertEqual(len([r for r in self.fake.requests if r["method"] == "PATCH"]), patches)

    def recovered_update(self, attempted, **fields):
        self.fake.on("GET", r"/wit/workitems\?", {"value": [readback(draft(), **fields)]})
        self.fake.on("PATCH", r"/wit/workitems/501\?", {"id": 501})
        self.fake.on("GET", r"/wit/workItems/501/comments\?", {"totalCount": 0, "comments": []})
        path = self.write_draft(draft(created_id=501, create_attempted=attempted))
        code, _, err = self.run_main("update", *ORG, "--id", "501", "--draft", str(path))
        patched = [r for r in self.fake.requests if r["method"] == "PATCH"]
        return code, err, patched, json.loads(path.read_text(encoding="utf-8"))

    def test_update_of_searched_id_accepts_matching_bug_created_after_attempt(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        attempted = datetime.datetime.now().isoformat(timespec="seconds")
        code, _, patched, saved = self.recovered_update(
            attempted, **{"System.CreatedDate": (now + datetime.timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")})
        self.assertEqual((code, len(patched)), (0, 1))
        self.assertNotIn("create_attempted", saved)
        self.assertEqual(saved["created_id"], 501)

    def test_update_of_searched_id_refuses_other_title_or_older_bug(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        attempted = datetime.datetime.now().isoformat(timespec="seconds")
        after = (now + datetime.timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        before = (now - datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cases = {"title": (attempted, {"System.Title": "Some other bug", "System.CreatedDate": after}),
                 "created": (attempted, {"System.CreatedDate": before}),
                 "no created date": (attempted, {}),
                 "bad marker": ("yesterday", {"System.CreatedDate": after})}
        for name, (marker, fields) in cases.items():
            with self.subTest(name):
                self.fake = FakeAdo()
                opener = mock.patch.object(ado_bug, "_OPENER", self.fake)
                opener.start()
                self.addCleanup(opener.stop)
                code, err, patched, saved = self.recovered_update(marker, **fields)
                self.assertEqual((code, patched), (1, []))
                self.assertIn("501", err)
                self.assertIn("create_attempted", saved)

    def test_update_without_ledger_row_writes_full_row(self):
        commented = readback(draft())
        commented["fields"]["System.CommentCount"] = 3
        commented["fields"]["System.AssignedTo"] = {"displayName": "Pat Doe"}
        self.fake.on("GET", r"/wit/workitems\?", {"value": [commented]})
        self.fake.on("PATCH", r"/wit/workitems/501\?", {"id": 501})
        code, _, _ = self.run_main("update", *ORG, "--id", "501", "--draft",
                                   str(self.write_draft(draft(created_id=501))))
        self.assertEqual(code, 0)
        row = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((row["area"], row["pbi"], row["filed"], row["comments"], row["assigned"]),
                         ("Widgets\\Payments", "101", ado_bug._today(), "3", "yes"))
        self.assertNotIn("Pat Doe", (self.home / "filed.md").read_text(encoding="utf-8"))

    def test_update_later_failure_prints_id_and_exits_4(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": [readback(draft())]})
        self.fake.on("PATCH", r"/wit/workitems/501\?", {"id": 501})
        with mock.patch.object(ado_bug, "upsert_entry", side_effect=OSError("locked")):
            code, out, err = self.run_main("update", *ORG, "--id", "501", "--draft",
                                           str(self.write_draft(draft(created_id=501))))
        self.assertEqual(code, 4)
        self.assertIn("501 https://dev.azure.com/contoso/Widgets/_workitems/edit/501", out)
        self.assertIn("ledger", err)

    def route_comment(self, id=900, posted=33, thread_total=2, stored_text=None, target=None):
        self.html_file = self.home / "comment.html"
        self.html_file.write_text(f'<p>Same failure: <a href="{PERMALINK}">RetryPolicy.cs</a></p>', encoding="utf-8")
        self.fake.on("GET", r"/wit/workitems\?", {"value": [target or item(id)]})
        self.fake.on("POST", rf"/wit/workItems/{id}/comments\?", {"id": posted})
        self.fake.on("GET", rf"/wit/workItems/{id}/comments\?", {"totalCount": thread_total, "comments": []})
        self.fake.on("GET", rf"/wit/workItems/{id}/comments/{posted}\?",
                     {"id": posted, "text": stored_text or self.html_file.read_text(encoding="utf-8")})

    def test_comment_follow_up_failures_print_id_ledger_row_and_exit_4(self):
        cases = {"stored comment GET": lambda: self.fake.on("GET", r"/comments/33\?", {"message": "x"}, status=500),
                 "related PATCH": lambda: self.fake.on("PATCH", r"/wit/workitems/900\?", {"message": "x"},
                                                       status=500)}
        for name, break_it in cases.items():
            with self.subTest(name=name):
                (self.home / "filed.md").unlink(missing_ok=True)
                self.route_comment()
                break_it()
                code, out, err = self.run_main("comment", *ORG, "--id", "900", "--file", str(self.html_file),
                                               "--related", "101")
                self.assertEqual(code, 4)
                self.assertIn("comment 33 on https://dev.azure.com/contoso/Widgets/_workitems/edit/900", out)
                self.assertIn("IS posted", err)
                self.assertEqual([e["id"] for e in ado_bug.read_ledger(self.home)], ["900"])

    def test_comment_seeds_comment_count_and_assignment(self):
        assigned = item(900)
        assigned["fields"]["System.AssignedTo"] = {"displayName": "Pat Doe"}
        self.route_comment(thread_total=5, target=assigned)
        code, _, _ = self.run_main("comment", *ORG, "--id", "900", "--file", str(self.html_file))
        self.assertEqual(code, 0)
        row = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((row["comments"], row["assigned"], row["kind"]), ("5", "yes", "commented"))
        self.assertIn("$top=1", [u for u in self.fake.urls("GET") if re.search(r"/900/comments\?", u)][0])

    def test_comment_on_existing_row_refreshes_only_comments_and_assigned(self):
        ado_bug.upsert_entry(self.home, entry(900, kind="filed", comments="0", assigned="no", note="keep"))
        assigned = item(900)
        assigned["fields"]["System.AssignedTo"] = {"displayName": "Pat Doe"}
        self.route_comment(thread_total=7, target=assigned)
        self.run_main("comment", *ORG, "--id", "900", "--file", str(self.html_file))
        row = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((row["kind"], row["note"], row["comments"], row["assigned"]), ("filed", "keep", "7", "yes"))


def comments(*pairs):
    return {"totalCount": len(pairs), "comments": [
        {"id": i, "text": f"<p>{text}</p><p>second line</p>", "createdBy": {"displayName": author}}
        for i, (author, text) in enumerate(pairs, 1)]}


class StatusTests(AdoTestCase):
    def test_reports_state_move_assignment_and_new_comments(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="1", assigned="no"))
        moved = item(501, state="Committed")
        moved["fields"]["System.AssignedTo"] = {"displayName": "Pat Doe"}
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [moved]})
        self.fake.on("GET", r"/wit/workItems/501/comments\?",
                     comments(("Ann Lee", "Thanks, looking"), ("Ann Lee", "Repro confirmed"), ("Bo Kim", "Fix in PR")))
        code, out, _ = self.run_main("status")
        self.assertEqual(code, 0)
        self.assertIn("#501 LedgerClient: retries 409: state New -> Committed", out)
        self.assertIn("assigned to Pat Doe", out)
        self.assertIn("Ann Lee: Repro confirmed", out)
        self.assertIn("Bo Kim: Fix in PR", out)
        self.assertNotIn("Thanks, looking", out)
        self.assertNotIn("second line", out)
        self.assertIn("order=asc", [u for u in self.fake.urls() if "comments" in u][0])
        e = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((e["state"], e["comments"], e["assigned"]), ("Committed", "3", "yes"))
        self.assertNotIn("Pat Doe", (self.home / "filed.md").read_text(encoding="utf-8"))

    def test_no_movement_reports_no_change(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="0"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501)]})
        self.fake.on("GET", r"/comments\?", comments())
        code, out, _ = self.run_main("status")
        self.assertEqual((code, out.strip()), (0, "#501 no change"))

    def test_resolved_stays_tracked_done_is_skipped(self):
        ado_bug.upsert_entry(self.home, entry(501, state="Resolved"))
        ado_bug.upsert_entry(self.home, entry(502, state="Done"))
        ado_bug.upsert_entry(self.home, entry(503, state=""))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501, state="Resolved"), item(503)]})
        self.fake.on("GET", r"/comments\?", comments())
        self.run_main("status")
        item_gets = [u for u in self.fake.urls("GET") if "/wit/workitems?" in u]
        fetched = ",".join(re.search(r"ids=([^&]+)", u).group(1) for u in item_gets)
        self.assertIn("501", fetched)
        self.assertIn("503", fetched)
        self.assertNotIn("502", fetched)

    def test_unreadable_bug_does_not_stop_the_rest(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="0"))
        ado_bug.upsert_entry(self.home, entry(502, state="New", comments="0"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501), None]})
        self.fake.on("GET", r"/comments\?", comments())
        code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("#501 no change", out)
        self.assertIn("#502 not found", err)

    def test_two_projects_use_their_own_client(self):
        ado_bug.upsert_entry(self.home, entry(501))
        ado_bug.upsert_entry(self.home, entry(601, org="fabrikam", project="Gadgets"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/contoso/Widgets/_apis/wit/workitems\?", {"value": [item(501)]})
        self.fake.on("GET", r"/fabrikam/Gadgets/_apis/wit/workitems\?", {"value": [item(601)]})
        self.fake.on("GET", r"/comments\?", comments())
        code, _, _ = self.run_main("status")
        self.assertEqual(code, 0)
        urls = self.fake.urls()
        self.assertTrue(any("/contoso/Widgets/" in u for u in urls))
        self.assertTrue(any("/fabrikam/Gadgets/" in u for u in urls))


class StatusRobustnessTests(AdoTestCase):
    def test_status_does_not_revert_a_concurrent_update(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="0"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501, state="Committed")]})
        self.fake.on("GET", r"/comments\?", comments())
        real = self.fake

        def racing(req, timeout=None):
            if "/comments?" in req.full_url:
                ado_bug.upsert_entry(self.home, entry(501, kind="commented", note="added later"))
            return real(req, timeout=timeout)

        with mock.patch.object(ado_bug, "_OPENER", racing):
            code, _, _ = self.run_main("status")
        self.assertEqual(code, 0)
        row = ado_bug.read_ledger(self.home)[0]
        self.assertEqual((row["kind"], row["note"], row["state"]), ("commented", "added later", "Committed"))

    def test_omitted_bug_fails_the_run_and_the_rest_are_reported(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="0"))
        ado_bug.upsert_entry(self.home, entry(502, state="New", comments="0"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501)]})
        self.fake.on("GET", r"/comments\?", comments())
        code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("#502 not found", err)
        self.assertIn("#501 no change", out)

    def test_unreachable_project_does_not_stop_later_groups(self):
        ado_bug.upsert_entry(self.home, entry(501))
        ado_bug.upsert_entry(self.home, entry(601, org="fabrikam", project="Gadgets"))
        self.fake.on("GET", r"/contoso/Widgets/_apis/wit/workitemtypes/Bug/states", {"message": "denied"}, status=403)
        self.fake.on("GET", r"/fabrikam/Gadgets/_apis/wit/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/fabrikam/Gadgets/_apis/wit/workitems\?", {"value": [item(601)]})
        self.fake.on("GET", r"/comments\?", comments())
        code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("contoso/Widgets", err)
        self.assertIn("#601 no change", out)

    def test_comment_read_failure_does_not_stop_other_bugs(self):
        ado_bug.upsert_entry(self.home, entry(501))
        ado_bug.upsert_entry(self.home, entry(502))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501), item(502)]})
        self.fake.on("GET", r"/workItems/501/comments\?", {"message": "boom"}, status=500)
        self.fake.on("GET", r"/workItems/502/comments\?", comments())
        code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("#501", err)
        self.assertIn("#502 no change", out)

    def test_local_failure_on_one_bug_does_not_stop_the_rest(self):
        ado_bug.upsert_entry(self.home, entry(501, comments="x"))
        ado_bug.upsert_entry(self.home, entry(502))
        ado_bug.upsert_entry(self.home, entry(503))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501), item(502), item(503)]})
        self.fake.on("GET", r"/comments\?", comments())
        real_upsert = ado_bug.upsert_entry

        def locked_for_502(home, row, **kw):
            if row["id"] == "502":
                raise TimeoutError("ledger lock held")
            return real_upsert(home, row, **kw)

        with mock.patch.object(ado_bug, "upsert_entry", locked_for_502):
            code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("#501", err)
        self.assertIn("#502", err)
        self.assertIn("#503 no change", out)

    def test_corrupt_ledger_id_skips_only_that_row(self):
        ado_bug.upsert_entry(self.home, entry(501))
        ado_bug.upsert_entry(self.home, {**entry(601), "id": "abc"})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501)]})
        self.fake.on("GET", r"/comments\?", comments())
        code, out, err = self.run_main("status")
        self.assertEqual(code, 5)
        self.assertIn("#abc", err)
        self.assertIn("#501 no change", out)

    def test_comments_past_one_page_are_reported(self):
        ado_bug.upsert_entry(self.home, entry(501, comments="1"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501)]})
        first = comments(("Ann Lee", "one"), ("Ann Lee", "two"))
        first["totalCount"] = 3
        first["continuationToken"] = "tok1"
        self.fake.on("GET", r"/comments\?", first)
        self.fake.on("GET", r"continuationToken=tok1", {"totalCount": 3, "comments": [
            {"id": 3, "text": "<p>three</p>", "createdBy": {"displayName": "Bo Kim"}}]})
        code, out, _ = self.run_main("status")
        self.assertEqual(code, 0)
        self.assertIn("Ann Lee: two", out)
        self.assertIn("Bo Kim: three", out)
        self.assertNotIn("Ann Lee: one", out)
        self.assertEqual(ado_bug.read_ledger(self.home)[0]["comments"], "3")

    def test_empty_ledger_needs_no_pat(self):
        with mock.patch.dict(os.environ, {"AZURE_DEVOPS_EXT_PAT": ""}):
            code, out, _ = self.run_main("status")
        self.assertEqual((code, out.strip()), (0, "ledger is empty"))

    def test_header_has_no_dangling_colon_without_state_change(self):
        ado_bug.upsert_entry(self.home, entry(501, state="New", comments="0"))
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(501)]})
        self.fake.on("GET", r"/comments\?", comments(("Ann Lee", "hello")))
        _, out, _ = self.run_main("status")
        self.assertEqual(out.splitlines()[0], "#501 LedgerClient: retries 409")


class ReadCommandTests(AdoTestCase):
    def test_omitted_work_items_are_reported_on_stderr(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": 1}, {"id": 2}, {"id": 3}]})
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(1), None, None]})
        code, out, err = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual(code, 0)
        self.assertEqual([r["id"] for r in json.loads(out)["bugs"]], [1])
        self.assertIn("2 work items could not be read and were left out", err)

    def test_recent_query_and_exclusions(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": 1}, {"id": 2}, {"id": 3}]})
        self.fake.on("GET", r"/wit/workitems\?", {"value": [
            item(1), item(2, creator="Integration Bot"), item(3, tags="LedgerClient; CustomerCase")]})
        code, out, _ = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual(code, 0)
        query = self.fake.wiql()[0]
        for part in ("[System.TeamProject] = @project", "[System.AreaPath] UNDER",
                     "[System.WorkItemType] = 'Bug'", "[System.CreatedDate] >= @today-90"):
            self.assertIn(part, query)
        self.assertEqual([r["id"] for r in json.loads(out)["bugs"]], [1])

    def test_recent_prints_newest_first_capped_with_left_out_count(self):
        self.write_config()
        ids = list(range(1, 6))
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": i} for i in ids]})
        self.fake.on("GET", r"/wit/workitems\?", {"value": [
            item(i, created=f"2026-11-0{i}T10:00:00Z") for i in ids]})
        code, out, _ = self.run_main("recent", *ORG, "--area", "Widgets\\Payments", "--limit", "3")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual([r["id"] for r in result["bugs"]], [5, 4, 3])
        self.assertEqual(result["left_out"], 2)

    def test_dupes_orders_in_area_then_newest_and_reports_left_out(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": i} for i in range(1, 6)]})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [
            item(1, area="Widgets\\Orders", created="2026-11-30T10:00:00Z"),
            item(2, created="2026-11-01T10:00:00Z"),
            item(3, created="2026-11-10T10:00:00Z"),
            item(4, area="Widgets\\Orders", created="2026-11-05T10:00:00Z"),
            item(5, created="2026-10-01T10:00:00Z")]})
        code, out, _ = self.run_main("dupes", *ORG, "--term", "ShouldRetry", "--area", "Widgets\\Payments",
                                     "--limit", "3")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual([r["id"] for r in result["open"]], [3, 2, 5])
        self.assertEqual(result["left_out"], {"open": 2, "closed": 0})

    def test_dupes_and_recent_default_limit_is_25(self):
        self.write_config()
        ids = list(range(1, 31))
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": i} for i in ids]})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(i) for i in ids]})
        _, out, _ = self.run_main("dupes", *ORG, "--term", "ShouldRetry")
        self.assertEqual((len(json.loads(out)["open"]), json.loads(out)["left_out"]["open"]), (25, 5))
        _, out, _ = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual((len(json.loads(out)["bugs"]), json.loads(out)["left_out"]), (25, 5))

    def test_read_output_is_compact_with_300_char_excerpt(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": 1}]})
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(1, title="caf\u00e9", repro="<p>" + "x" * 500 + "</p>")]})
        _, out, _ = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertNotIn(", ", out)
        self.assertIn("caf\u00e9", out)
        self.assertEqual(len(json.loads(out)["bugs"][0]["repro_excerpt"]), 300)

    def test_recent_days_flag_sets_window(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": []})
        self.run_main("recent", *ORG, "--area", "Widgets\\Payments", "--days", "30")
        self.assertIn("[System.CreatedDate] >= @today-30", self.fake.wiql()[0])

    def test_dupes_without_term_or_tag_exits_2_and_sends_nothing(self):
        self.write_config()
        code, _, err = self.run_main("dupes", *ORG)
        self.assertEqual(code, 2)
        self.assertIn("--term", err)
        self.assertEqual(self.fake.requests, [])

    def test_limit_below_one_is_a_usage_error(self):
        self.write_config()
        for command in (("dupes", *ORG, "--term", "retry"), ("recent", *ORG, "--area", "Contoso")):
            for limit in ("0", "-3"):
                with self.subTest(command=command[0], limit=limit), self.assertRaises(SystemExit) as raised:
                    self.run_main(*command, "--limit", limit)
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_get_missing_id_exits_1(self):
        self.fake.on("GET", r"/wit/workitems\?", {"value": []})
        code, _, err = self.run_main("get", *ORG, "--id", "7")
        self.assertEqual(code, 1)
        self.assertIn("7 not found", err)

    def test_iteration_empty_list_exits_1(self):
        self.fake.on("GET", r"/teamsettings/iterations", {"value": []})
        code, _, err = self.run_main("iteration", *ORG, "--team", "Payments")
        self.assertEqual(code, 1)
        self.assertIn("no current iteration", err)

    def test_recent_missing_config_exits_3(self):
        code, _, err = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual(code, 3)
        self.assertIn("config.json missing", err)
        self.assertEqual(self.fake.requests, [])

    def test_recent_empty_area_prints_empty_list(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": []})
        code, out, _ = self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.assertEqual((code, json.loads(out)), (0, {"bugs": [], "left_out": 0}))

    def test_dupes_split_and_in_area(self):
        self.write_config()
        today = datetime.date.today()
        recent = (today - datetime.timedelta(days=30)).isoformat() + "T00:00:00Z"
        old = (today - datetime.timedelta(days=400)).isoformat() + "T00:00:00Z"
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": 1}, {"id": 2}, {"id": 3}]})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [
            item(1, state="Committed"),
            item(2, state="Done", area="Widgets\\Orders", closed=recent),
            item(3, state="Done", closed=old)]})
        code, out, _ = self.run_main("dupes", *ORG, "--term", "ShouldRetry", "--tag", "LedgerClient",
                                     "--area", "Widgets\\Payments")
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual([(r["id"], r["in_area"]) for r in result["open"]], [(1, True)])
        self.assertEqual([(r["id"], r["in_area"]) for r in result["closed"]], [(2, False)])
        query = self.fake.wiql()[0]
        for part in ("[System.Title] CONTAINS", "[Microsoft.VSTS.TCM.ReproSteps] CONTAINS WORDS",
                     "[System.Tags] CONTAINS"):
            self.assertIn(part, query)

    def test_dupes_keeps_customer_reported_bugs_and_marks_them(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": [{"id": 1}, {"id": 2}]})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.fake.on("GET", r"/wit/workitems\?", {"value": [item(1), item(2, creator="Integration Bot")]})
        code, out, _ = self.run_main("dupes", *ORG, "--term", "ShouldRetry")
        self.assertEqual(code, 0)
        self.assertEqual([(r["id"], r["customer_reported"]) for r in json.loads(out)["open"]],
                         [(1, False), (2, True)])

    def test_dupes_state_case_and_retired_states(self):
        today = datetime.date(2026, 12, 7)
        recent = "2026-11-30T00:00:00Z"
        old = "2025-01-01T00:00:00Z"
        items = [item(1, state="done", closed=recent),
                 item(2, state="Retired", changed=recent),
                 item(3, state="Retired", changed=old),
                 item(4, state="committed")]
        split = ado_bug.split_dupes(items, {s["name"]: s["category"] for s in STATES["value"]}, today)
        self.assertEqual([i["id"] for i in split["open"]], [4])
        self.assertEqual([i["id"] for i in split["closed"]], [1, 2])

    def test_queries_are_project_scoped(self):
        self.write_config()
        self.fake.on("POST", r"/wit/wiql", {"workItems": []})
        self.fake.on("GET", r"/workitemtypes/Bug/states", STATES)
        self.run_main("recent", *ORG, "--area", "Widgets\\Payments")
        self.run_main("dupes", *ORG, "--term", "ShouldRetry")
        self.assertEqual(len(self.fake.wiql()), 2)
        for query in self.fake.wiql():
            self.assertIn("[System.TeamProject] = @project", query)

    def test_iteration_current(self):
        self.fake.on("GET", r"/teamsettings/iterations", {"value": [
            {"name": "Sprint 12", "path": "Widgets\\Sprint 12",
             "attributes": {"startDate": "2026-12-01T00:00:00Z", "finishDate": "2026-12-14T00:00:00Z"}}]})
        code, out, _ = self.run_main("iteration", *ORG, "--team", "Payments")
        self.assertEqual(code, 0)
        self.assertIn("/contoso/Widgets/Payments/_apis/work/teamsettings/iterations?", self.fake.urls()[0])
        self.assertEqual(json.loads(out)["path"], "Widgets\\Sprint 12")

    def test_iteration_unknown_team_exits_1(self):
        self.fake.on("GET", r"/teamsettings/iterations", {"message": "team not found"}, status=404)
        code, _, err = self.run_main("iteration", *ORG, "--team", "Nobody")
        self.assertEqual(code, 1)
        self.assertIn("Nobody", err)

if __name__ == "__main__":
    unittest.main()

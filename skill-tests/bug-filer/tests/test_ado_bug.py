import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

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
    return html + extra + "<p>Found by code review, not yet reproduced.</p>"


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

        for url in ("https://x.example/f?api-version=7.1&amp;keyword=retry",
                    f"{PERMALINK}?token=abc"):
            with self.subTest(url=url):
                self.assertEqual(ado_bug.lint(prose(f'see <a href="{url}">this</a>')).errors, [])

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

    def test_readback_href_entity_is_unescaped(self):
        parsed = ado_bug.parse_html('<a href="https://x.example/a?b=1&amp;c=2">x</a>')
        self.assertEqual(parsed.links, ["https://x.example/a?b=1&c=2"])

    def test_lint_cli_survives_cp1252_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp) / "body.html"
            f.write_text(prose("café — slow"), encoding="utf-8")
            run = subprocess.run([sys.executable, str(SCRIPT), "lint", "--file", str(f)],
                                 env={**os.environ, "PYTHONIOENCODING": "cp1252"},
                                 capture_output=True)
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertNotIn(b"UnicodeEncodeError", run.stderr)
        self.assertIn(b"ERROR", run.stdout)


if __name__ == "__main__":
    unittest.main()

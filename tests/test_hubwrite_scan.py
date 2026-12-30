import logging
from datetime import datetime, timezone

import pytest

from hub.hubwrite import (
    list_entries, read_entry, rebuild_index, scan_secrets, write_entry, write_state,
)

UTC = timezone.utc
WHEN = datetime(2026, 12, 21, 9, 30, 15, 123456, tzinfo=UTC)


@pytest.fixture(autouse=True)
def hub_home(tmp_path, monkeypatch):
    home = tmp_path / "hubhome"
    monkeypatch.setenv("HUB_HOME", str(home))
    return home


# --- S6: atomic writes --------------------------------------------------------------------------------

def test_write_entry_leaves_only_final_file_and_no_temp(tmp_path):
    e = write_entry(tmp_path, kind="note", title="t", body="b", instance="i", device="d", when=WHEN)
    assert list(e.path.parent.iterdir()) == [e.path]
    assert read_entry(e.path) == e


def test_write_entry_falls_back_when_hardlink_is_unsupported(tmp_path, monkeypatch):
    def no_links(src, dst):
        raise OSError("hard links not supported")

    monkeypatch.setattr("hub.hubwrite.entries.os.link", no_links)
    e = write_entry(tmp_path, kind="journal", title="fallback", body="still written", instance="i",
                    device="d", when=WHEN)
    assert read_entry(e.path) == e
    assert list(e.path.parent.iterdir()) == [e.path]


def test_derived_writes_leave_no_temp_files(tmp_path):
    write_state(tmp_path, now=["a"], next=["b"], blocked=[], by="tester", when=WHEN)
    rebuild_index(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["journal", "state.md"]
    assert list((tmp_path / "journal").iterdir()) == [tmp_path / "journal" / "INDEX.md"]


def test_derived_write_failure_keeps_old_file_and_cleans_temp(tmp_path, monkeypatch):
    path = write_state(tmp_path, now=["old"], next=[], blocked=[], by="tester", when=WHEN)
    before = path.read_text(encoding="utf-8")

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("hub.hubwrite.derived.os.replace", fail_replace)
    with pytest.raises(OSError):
        write_state(tmp_path, now=["new"], next=[], blocked=[], by="tester", when=WHEN)
    assert path.read_text(encoding="utf-8") == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.md"]


def test_list_entries_skips_unreadable_and_malformed_with_warning(tmp_path, caplog):
    good = write_entry(tmp_path, kind="journal", title="good", body="", instance="i", device="d",
                       when=WHEN)
    day = good.path.parent
    (day / "bad.md").write_text("no frontmatter here\n", encoding="utf-8")
    (day / "binary.md").write_bytes(b"\xff\xfe\x00not utf-8")
    (day / "dir.md").mkdir()
    caplog.set_level(logging.WARNING, logger="hub.hubwrite.entries")
    entries = list_entries(tmp_path)
    assert [e.id for e in entries] == [good.id]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3


def test_rebuild_index_skips_malformed_with_warning(tmp_path, caplog):
    good = write_entry(tmp_path, kind="journal", title="good", body="", instance="i", device="d",
                       when=WHEN)
    (good.path.parent / "bad.md").write_text("---\nbad: [\n", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="hub.hubwrite.entries")
    index = rebuild_index(tmp_path)
    lines = index.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and "good" in lines[1] and "bad.md" not in index.read_text(encoding="utf-8")
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# --- S7(a): secret-ish names and suffixes -------------------------------------------------------------

def test_scanner_finds_secret_names_and_suffixes():
    samples = [
        'SECRET_KEY = "django-insecure-abc123def456"',
        'secret_key = "abcdef1234567890"',
        'signing_key = "abcdef1234567890"',
        '{"client_secret": "q8W3e5R7t9Y1u3I5"}',
        'auth_token = "abc123def456"',
        "access_token = 'a1b2c3d4e5f6g7h8'",
        "private_key = 'abcdef1234567890'",
    ]
    for text in samples:
        found = scan_secrets(text)
        assert len(found) == 1 and found[0].kind == "assignment", text


def test_scanner_ignores_non_secret_names():
    samples = [
        "secret_name = 'prod-db'",
        "token_count = 12345678",
        "max_tokens = 100000000",
        'monkey = "abcdef123456"',
        "secretary: 'abcdef123456'",
    ]
    for text in samples:
        assert scan_secrets(text) == [], text


# --- S7(b): quoted values may contain any characters --------------------------------------------------

def test_scanner_finds_quoted_values_with_symbols():
    samples = [
        'password = "p@ss$word123"',
        "api_key = 'ab cd;ef%12gh'",
        'token = "a1$b2;c3%d4,e5"',
        'client_secret = "x<y>z{w}[1],2;3$4%5"',
    ]
    for text in samples:
        found = scan_secrets(text)
        assert len(found) == 1 and found[0].kind == "assignment", text


def test_scanner_ignores_unquoted_code_like_values():
    samples = [
        "password = getpass.getpass()",
        'api_key = os.environ["OPENAI_API_KEY"]',
        "token = load(secret=$foo%)",
        "password = os.environ['PW', 'x']",
    ]
    for text in samples:
        assert scan_secrets(text) == [], text


# --- S7(c): explicit password names allow quoted 6+ char values ---------------------------------------

def test_scanner_finds_short_quoted_password_values():
    samples = [
        ('"password": "hunter2"', "hunter2"),
        ("passwd = 'abc123'", "abc123"),
        ('pwd: "s3cr3t"', "s3cr3t"),
    ]
    for text, secret in samples:
        found = scan_secrets(text)
        assert len(found) == 1 and found[0].kind == "assignment", text
        assert secret not in found[0].excerpt


def test_scanner_ignores_short_quoted_non_password_values():
    samples = ['"token": "abc123"', 'api_key: "short7x"', 'password: "abcde"', 'secret: "123456"']
    for text in samples:
        assert scan_secrets(text) == [], text


# --- S7(d): new token prefixes ------------------------------------------------------------------------

def test_scanner_finds_new_token_prefixes():
    alnum22 = "a1" * 11
    alnum43 = "b2" * 21 + "c"
    samples = [
        ("stripe_key", "sk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0"),
        ("stripe_key", "rk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0"),
        ("stripe_key", "pk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0"),
        ("huggingface_token", "hf_" + "A1b2C3d4E5f6G7h8I9j0K1l2"),
        ("gitlab_token", "glpat-" + "A1b2C3d4E5f6G7h8I9j0_K1l2"),
        ("groq_key", "gsk_" + "A1b2C3d4E5f6G7h8I9j0K1l2"),
        ("npm_token", "npm_" + "A1b2C3d4E5f6G7h8I9j0K1l2"),
        ("sendgrid_key", "SG." + alnum22 + "." + alnum43),
        ("google_oauth_token", "ya29." + "A1b2C3d4E5f6G7h8I9j0K1l2"),
    ]
    for kind, token in samples:
        found = scan_secrets(f"use {token} here")
        assert len(found) == 1 and found[0].kind == kind, (kind, token)
        assert token not in found[0].excerpt


def test_scanner_ignores_short_or_prose_token_prefixes():
    samples = [
        "sk_" + "live_abc123",
        "rk_" + "live_test",
        "pk_" + "live_demo123",
        "hf_model",
        "hf_share_short",
        "glpat-short",
        "gsk_abc123",
        "npm_install_packages",
        "npm_abcdef",
        "SG.short.short",
        "SG." + "a1" * 10 + "." + "b2" * 10,
        "ya29.short",
        "ya29.abc123",
    ]
    for text in samples:
        assert scan_secrets(text) == [], text


# --- S7(e): placeholders as whole values/tokens -------------------------------------------------------

def test_scanner_ignores_placeholder_values_as_whole_tokens():
    samples = [
        'api_key = "your-api-key"',
        'api_key = "<your key>"',
        "API_KEY=changeme",
        "API_KEY=xxxxxxxxxxxx",
        'password = "..."',
        'secret_key = "example-token"',
        'token = "${MY_TOKEN}"',
        "password = '<your-password-here>'",
    ]
    for text in samples:
        assert scan_secrets(text) == [], text


def test_scanner_finds_real_values_containing_placeholder_substrings():
    samples = [
        ('api_key = "exampleKey9xYz1234"', "exampleKey9xYz1234"),
        ('token = "abcYourToken12345"', "abcYourToken12345"),
        ('password = "sampleSecret9876"', "sampleSecret9876"),
    ]
    for text, secret in samples:
        found = scan_secrets(text)
        assert len(found) == 1 and found[0].kind == "assignment", text
        assert secret not in found[0].excerpt


# --- S7(f): prose after token/password is not a secret ------------------------------------------------

def test_scanner_ignores_prose_colon_values():
    samples = [
        "token: rate-limiting",
        "password: reset-flow",
        "token: authentication",
        "secret: required-for-login",
    ]
    for text in samples:
        assert scan_secrets(text) == [], text


def test_scanner_still_finds_real_colon_assignments():
    samples = [
        ("token: x9Yz8Wv7U6t5", "x9Yz8Wv7U6t5"),
        ("password: Tr0ub4dor&3horse", "Tr0ub4dor&3horse"),
    ]
    for text, secret in samples:
        found = scan_secrets(text)
        assert len(found) == 1 and found[0].kind == "assignment", text
        assert secret not in found[0].excerpt


# --- masking ------------------------------------------------------------------------------------------

def test_new_findings_keep_excerpts_masked():
    alnum22 = "a1" * 11
    alnum43 = "b2" * 21 + "c"
    cases = [
        ('SECRET_KEY = "django-insecure-abc123def456"', "django-insecure-abc123def456"),
        ('password = "p@ss$word123"', "p@ss$word123"),
        ('"password": "hunter2"', "hunter2"),
        ("SG." + alnum22 + "." + alnum43, "SG." + alnum22 + "." + alnum43),
        ("sk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0", "sk_" + "live_" + "A1b2C3d4E5f6G7h8I9j0"),
    ]
    for text, secret in cases:
        found = scan_secrets(text)
        assert found, text
        assert all(secret not in f.excerpt for f in found), text
        assert "…" in found[0].excerpt

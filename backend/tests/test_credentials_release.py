"""Release blocker K2: credentials. SCRAM verifier correctness against real PostgreSQL, no secrets in the tree or in
git history, .env ignored, .env.example placeholders only, compose has no default password."""

import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_here = Path(__file__).resolve()
ROOT = next(p for p in (_here.parents[2], _here.parents[1]) if (p / "scripts").is_dir())
sys.path.insert(0, str(ROOT / "scripts"))
import rotate_db_password as rot  # noqa: E402

# The retired default. Written split so this file itself never contains the literal.
OLD_DEFAULT = "novapay_" + "dev_" + "password"
HAS_GIT = shutil.which("git") is not None and (ROOT / ".git").exists()


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def test_verifier_format_and_determinism():
    v = rot.scram_verifier("pw", salt=b"0123456789abcdef", iterations=4096)
    assert re.fullmatch(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+", v)
    assert v == rot.scram_verifier("pw", salt=b"0123456789abcdef", iterations=4096)
    assert v != rot.scram_verifier("pw2", salt=b"0123456789abcdef", iterations=4096)
    assert "pw" not in v.replace("SCRAM", "")                      # no plaintext inside the verifier
    assert rot.scram_verifier("pw") != rot.scram_verifier("pw")    # random salt per call


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")
def test_verifier_is_accepted_by_real_postgres_and_old_password_rejected():
    import psycopg
    name, port = f"np-scram-{secrets.token_hex(4)}", 55100 + secrets.randbelow(800)
    first, second = secrets.token_urlsafe(24), secrets.token_urlsafe(36)
    run = subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_USER=np",
                          "-e", f"POSTGRES_PASSWORD={first}", "-e", "POSTGRES_DB=t",
                          "-p", f"127.0.0.1:{port}:5432", "postgres:16"], capture_output=True, text=True)
    if run.returncode != 0:
        pytest.skip(run.stderr[:200])
    try:
        def conn(pw):
            return psycopg.connect(host="127.0.0.1", port=port, user="np", password=pw, dbname="t", connect_timeout=3)
        for _ in range(60):
            try:
                conn(first).close(); break
            except Exception:
                time.sleep(1)
        else:
            pytest.fail("postgres never became ready")
        # rotate exactly the way the script does: ALTER ROLE ... PASSWORD '<client-side SCRAM verifier>'
        with conn(first) as c:
            c.autocommit = True
            c.execute(f"ALTER ROLE np PASSWORD '{rot.scram_verifier(second)}'")
        conn(second).close()                                       # new password works
        with pytest.raises(psycopg.OperationalError):
            conn(first).close()                                    # old password rejected
        with pytest.raises(psycopg.OperationalError):
            conn(second + "x").close()
        # the stored value is a SCRAM hash, never the plaintext
        with conn(second) as c:
            stored = c.execute("SELECT rolpassword FROM pg_authid WHERE rolname='np'").fetchone()[0]
        assert stored.startswith("SCRAM-SHA-256$") and second not in stored
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_env_file_roundtrip_keeps_previous_copy(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\nPOSTGRES_PASSWORD=old\nOTHER=1\n")
    rot.write_env(env, "POSTGRES_PASSWORD", "newvalue")
    assert rot.read_env(env) == {"POSTGRES_PASSWORD": "newvalue", "OTHER": "1"}
    assert (tmp_path / ".env.prev").read_text().count("old") == 1


@pytest.mark.skipif(not HAS_GIT, reason="not a git checkout")
def test_secrets_not_tracked_and_env_ignored():
    assert git("check-ignore", "-q", ".env").returncode == 0
    assert git("check-ignore", "-q", ".env.prev").returncode == 0
    assert git("check-ignore", "-q", ".env.example").returncode == 1        # the example IS tracked
    tracked = git("ls-files").stdout.split()
    assert not [f for f in tracked if re.search(r"(^|/)\.env(\.(?!example$).*)?$|\.(pem|key|dump)$", f)]
    assert git("grep", "-I", "-n", "-i", OLD_DEFAULT).stdout == ""           # current tree
    hits = git("grep", "-I", "-n", "-E", r"(PASSWORD|SECRET|TOKEN)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{12,}",
               "--", ".", ":(exclude)docs", ":(exclude)*.md", ":(exclude)backend/tests").stdout
    real = [l for l in hits.splitlines()
            if not re.search(r"replace_with|changeme|example|your_|<[^>]+>|\$\{", l, re.I)]
    assert real == [], real                                              # only documented placeholders may remain


def test_env_example_has_placeholders_only():
    if not (ROOT / ".env.example").exists():
        pytest.skip(".env.example is not part of the docker build context")
    text = (ROOT / ".env.example").read_text()
    live = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#") and "=" in l]
    for line in live:
        k, v = line.split("=", 1)
        assert re.search(r"replace|changeme|<|example|your", v, re.I), f"{k} looks like a real value"
    # commented examples must not contain random-looking secrets either
    for l in text.splitlines():
        if l.lstrip().startswith("#") and re.search(r"(PASSWORD|SECRET)=\S{20,}", l):
            assert re.search(r"<|replace|from your", l, re.I), l


def test_compose_has_no_default_password_and_requires_one():
    text = (ROOT / "docker-compose.yml").read_text() if (ROOT / "docker-compose.yml").exists() else None
    if text is None:
        pytest.skip("compose file not in this build context")
    assert OLD_DEFAULT not in text
    for m in re.finditer(r"POSTGRES_PASSWORD[^\n]*", text):
        assert ":?" in m.group(0) or m.group(0).strip().startswith("POSTGRES_PASSWORD:"), m.group(0)
        assert ":-" not in m.group(0), "a default password would be used silently"


@pytest.mark.skipif(not HAS_GIT, reason="not a git checkout")
def test_old_default_password_absent_from_all_git_history():
    log = git("log", "--all", "--oneline", f"-S{OLD_DEFAULT}").stdout
    assert log.strip() == "", f"commits still contain the retired password:\n{log}"
    messages = git("log", "--all", "--format=%B").stdout
    assert OLD_DEFAULT not in messages

"""Проверки поставки и отказов служебных команд. Все пути подменяются внутри tmp_path."""
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def put(file, content, mode=0o600):
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text(content)
    file.chmod(mode)
    return file


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "src"
    for path in SCRIPTS.glob("*.sh"):
        put(src / "scripts" / path.name, path.read_text())
    for name, text in {
        "VERSION": "1.7.0\n", "app/BUILD": "abc 2026-10-11\n", "app/main.py": "pass\n",
        "app/core.py": "pass\n", "app/prompts/MASTER-PROMPT_CORRECTOR_v5.7.md": "test",
        "docs/Корректор_документация.pdf": "%PDF-test", "requirements.txt": "",
        ".env": "SECRET=not-for-distribution", ".env.dev": "SECRET=demo",
        "app/.env": "SECRET=app", "app/prompts/custom_prompt.md": "custom",
        "data/settings.json": "{}", ".venv/config": "local", "extra.txt": "local",
    }.items():
        put(src / name, text)
    return src


def test_release_build(source, tmp_path):
    script = ["bash", "scripts/make_bundle.sh"]
    subprocess.run(script, cwd=source, check=True, umask=0o077)
    archive = source / "dist/korrektor-1.7.0.tar.gz"
    installer = source / "dist/korrektor-1.7.0-installer.sh"
    original = installer.read_bytes(), archive.read_bytes()
    assert base64.b64decode(original[0].split(b"\n__PAYLOAD__\n")[1]) == original[1]
    with tarfile.open(archive) as t:
        names = {m.name.removeprefix("korrektor-1.7.0/") for m in t if m.isfile()}
        assert names == {"VERSION", "app/main.py", "app/core.py", "app/BUILD", "requirements.txt",
                         "app/prompts/MASTER-PROMPT_CORRECTOR_v5.7.md", "docs/Корректор_документация.pdf",
                         *("scripts/" + f.name for f in SCRIPTS.glob("*.sh"))}
        for m in t:
            assert m.mode == (0o755 if m.isdir() or m.name.endswith(".sh") else 0o644)
    # Неисправный кодировщик должен оставить опубликованные файлы нетронутыми.
    put(tmp_path / "bin/base64", "#!/bin/sh\necho bad\nexit 1\n", 0o755)
    env = dict(os.environ, PATH=f"{tmp_path}/bin:{os.environ['PATH']}")
    assert subprocess.run(script, cwd=source, env=env, check=False).returncode != 0
    assert (installer.read_bytes(), archive.read_bytes()) == original
    assert len(list((source / "dist").iterdir())) == 2


def test_compose_identity_and_docs(tmp_path):
    compose = ROOT / "docker-compose.yml"
    assert "!docs/Корректор_документация.pdf" in (ROOT / ".dockerignore").read_text()
    assert "name: korrektor\n" in compose.read_text()
    if not shutil.which("docker"):
        return
    env = {"PATH": os.environ["PATH"], "KORREKTOR_ADMIN_PASSWORD": "test",
           "DOCKER_HOST": "unix:///nonexistent", "HOME": os.environ.get("HOME", "")}
    if subprocess.run(["docker", "compose", "version"], env=env, capture_output=True, check=False).returncode:
        return
    for version in ("1.7.0", "1.8.0"):
        d = tmp_path / f"korrektor-{version}"
        d.mkdir()
        shutil.copy(compose, d)
        for project in ("korrektor", "korrektor-160"):
            flag = [] if project == "korrektor" else ["-p", project]
            config = json.loads(subprocess.check_output(
                ["docker", "compose", *flag, "config", "--format", "json"], cwd=d, env=env))
            for volume in ("korrektor-data", "korrektor-backups"):
                assert config["volumes"][volume]["name"] == f"{project}_{volume}"


# Используем копии скриптов в отдельном дереве. Вызовы ОС и сеть заменены функциями bash.
FAKE_COMMANDS = r'''
id() { echo 0; }
chown() { :; }
chgrp() { :; }
chmod() { [ "$1" = 2770 ] || command chmod "$@"; }
runuser() { [ "$FAIL" != runtime ]; }
systemctl() {
  echo "$*" >>"$BASE/events"
  if [ "$1" = start ] && [ "$FAIL" = start ] && [ ! -e "$BASE/failed" ]; then
    touch "$BASE/failed"
    return 1
  fi
  return 0
}
curl() {
  [[ "$*" == *--max-time* ]] || exit 1
  if [ "$FAIL" = version ]; then
    echo '{"status":"ok","version":"1.7.0","build":"wrong"}'
  else
    echo '{"status":"ok","version":"1.7.0","build":"abc 2026-10-11"}'
  fi
}
install() { echo install >>"$BASE/events"; cp "${@: -2:1}" "${@: -1}"; }
'''


def simulate(base, script, *args, fail=""):
    env = dict(os.environ, BASE=str(base), FAIL=fail, PYTHON=sys.executable, TMPDIR=str(base))
    result = subprocess.run(["bash", "-c", FAKE_COMMANDS + script, "simulation", *map(str, args)],
                            cwd=base, env=env, text=True, capture_output=True, timeout=12, check=False)
    assert bool(result.returncode) == bool(fail), (result.stdout, result.stderr)
    return (base / "events").read_text().splitlines() if (base / "events").exists() else []


def redirected(name, base):
    text = (SCRIPTS / name).read_text()
    return re.sub(r"/(?:opt|var|etc|usr/local|run/systemd)/", lambda m: str(base) + m.group(0), text)


@pytest.mark.parametrize("fail", ["tar", "corrupt"])
def test_uninstall_preserves_data_when_backup_fails(tmp_path, fail):
    data = put(tmp_path / "var/lib/korrektor/jobs/1/source.pdf", "original")
    script = redirected("uninstall.sh", tmp_path)
    # Не исполнять часть удаления, даже если защитная проверка сломается.
    script = script.split("LT_OURS=0", 1)[0] + 'echo destructive >>"$BASE/events"\n'
    script = r'''
tar() { echo backup >>"$BASE/events"; [ "$FAIL" = corrupt ]; }
''' + script
    events = simulate(tmp_path, script, "--purge", "--yes", fail=fail)
    assert events == ["is-active --quiet korrektor", "stop korrektor", "backup", "start korrektor"]
    assert data.read_text() == "original"


@pytest.mark.parametrize("fail", ["pip", "runtime", "version", "start", ""])
def test_update_preserves_previous_release_on_error(tmp_path, source, fail):
    prefix = tmp_path / "opt/korrektor"
    old = [
        put(prefix / "VERSION", "1.6.0\n"),
        put(prefix / "app/main.py", "# previous"),
        put(prefix / "venv/previous", "previous packages"),
        put(tmp_path / "usr/local/bin/korrektor", "old cli"),
        put(tmp_path / "usr/local/bin/korrektor-passwd", "old password cli"),
        put(tmp_path / "etc/systemd/system/korrektor.service.d/10-stability.conf", "old drop-in"),
    ]
    snapshot = [f.read_bytes() for f in old]
    put(tmp_path / "etc/systemd/system/korrektor.service", "[Service]")
    put(tmp_path / "etc/korrektor/korrektor.env", "KORREKTOR_PORT=8080\nKORREKTOR_HOST=127.0.0.1\n")
    for sub in ("var/log", "run/systemd/system"):
        (tmp_path / sub).mkdir(parents=True)
    put(prefix / "venv/bin/python", r'''#!/bin/bash
if [ "$2" = venv ]; then mkdir -p "$3/bin"; cp "$0" "$3/bin/python"
elif [ "$2" = pip ]; then [ "$FAIL" != pip ]
elif [ "$1" = -c ]; then exec "$PYTHON" "$@"
else exit 1; fi
''', 0o755)
    events = simulate(tmp_path, redirected("update.sh", tmp_path), "--source", source, "--no-backup", fail=fail)
    if fail:
        assert [f.read_bytes() for f in old] == snapshot
        assert not list(prefix.glob(".venv-*"))
        if fail == "pip":
            assert events == []
        else:
            assert events[-1] == "start korrektor"
    else:
        assert (prefix / "VERSION").read_text() == "1.7.0\n"
        assert (prefix / "venv").is_symlink() and (prefix / "venv/bin/python").is_file()
        assert (prefix / "scripts/release.sh").is_file()
        assert 'restore_archive ' in old[3].read_text()
    assert not list(prefix.glob(".update.*"))


@pytest.mark.parametrize("fail", ["snapshot", "report", "inactive", "runtime", ""])
def test_update_verifies_stopped_snapshot_before_rotation(tmp_path, source, fail):
    """Настоящие SQLite, tar и проверка новой версии. Служба и подготовка venv имитируются."""
    for module in ("__init__", "backup", "core", "settings_schema", "crypt", "pipeline/__init__",
                   "pipeline/common", "pipeline/office"):
        rel = f"app/{module}.py"
        put(source / rel, (ROOT / rel).read_text())
    prefix = tmp_path / "opt/korrektor"
    data = tmp_path / "custom data"
    dest = tmp_path / "var/backups/korrektor"
    for sub in ("var/log", "run/systemd/system", "usr/local/bin"):
        (tmp_path / sub).mkdir(parents=True)
    put(prefix / "VERSION", "1.6.0\n")
    put(prefix / "app/main.py", "# previous")
    prompt = put(prefix / "app/prompts/custom_prompt.md", "before stop")
    put(prefix / ".venv-old/bin/python", "skip")
    conf = put(tmp_path / "etc/korrektor/korrektor.env", f'KORREKTOR_DATA="{data}"\nKORREKTOR_PORT=8080\n')
    src = put(data / "jobs/1/source.pdf", "%PDF-old")
    put(data / "jobs/1/pages/1.png", "skip")
    put(data / "jobs/1/state.json", '{"findings":[]}')
    if fail not in ("report", "inactive"):
        put(data / "jobs/1/exports/report.docx", "report")
    db = sqlite3.connect(data / "korrektor.db")
    with db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE jobs (id, filename, status, source_name, source_sha256, revision)")
        db.execute("INSERT INTO jobs VALUES(1,'test.pdf','done','source.pdf',?,0)",
                   (hashlib.sha256(src.read_bytes()).hexdigest(),))
    db.close()
    old = [put(dest / f"before-update-{i}.tgz", f"previous {i}") for i in range(5)]
    for i, archive in enumerate(old):
        os.utime(archive, (i + 1, i + 1))
    put(prefix / "venv/bin/python", r'''#!/bin/bash
if [ "$2" = venv ]; then
    echo venv >>"$BASE/events"
    mkdir -p "$3/bin"; cp "$0" "$3/bin/python"
elif [ "$2" = pip ]; then echo pip >>"$BASE/events"
elif [ "$1" = -B ]; then
    echo snapshot >>"$BASE/events"
    [ "$FAIL" != snapshot ] || exit 1
    exec "$PYTHON" "$@"
elif [ "$1" = -c ]; then exec "$PYTHON" "$@"
else exit 1; fi
''', 0o755)
    # Последнее решение записано до завершения stop. Архив должен содержать обе его части.
    script = r'''
systemctl() {
  echo "$*" >>"$BASE/events"
  if [ "$1" = is-active ] && [ "$FAIL" = inactive ]; then return 3; fi
  if [ "$1" = stop ]; then
    "$PYTHON" -c 'import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("UPDATE jobs SET revision=1")' "$BASE/custom data/korrektor.db"
    echo '{"findings":[],"revision":1,"verify":{"files":{"docx":"exports/report.docx"}}}' >"$BASE/custom data/jobs/1/state.json"
    echo "last edit" >"$BASE/opt/korrektor/app/prompts/custom_prompt.md"
  fi
  return 0
}
''' + redirected("update.sh", tmp_path)
    events = simulate(tmp_path, script, "--source", source, fail=fail)
    assert events[:6] == ["venv", "pip", "pip", "is-active --quiet korrektor", "stop korrektor", "snapshot"]
    assert ("start korrektor" in events) == (fail != "inactive")
    assert not list(dest.glob(".before-update.*"))
    assert not list(prefix.glob(".update.*"))
    assert prompt.read_text().strip() == "last edit"
    assert (prefix / "VERSION").read_text().strip() == ("1.6.0" if fail else "1.7.0")
    if fail in ("snapshot", "report", "inactive"):
        assert set(dest.iterdir()) == set(old)
        assert [p.read_text() for p in old] == [f"previous {i}" for i in range(5)]
        if fail != "snapshot":
            assert "файлы отчета задания 1" in (tmp_path / "var/log/korrektor-update.log").read_text()
        return
    assert not old[0].exists() and len(list(dest.iterdir())) == 5
    archive, = set(dest.iterdir()) - set(old)
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as tar:
        assert tar.extractfile("etc/korrektor/korrektor.env").read() == conf.read_bytes()
        assert tar.extractfile("opt/korrektor/app/main.py").read() == b"# previous"
        assert tar.extractfile("opt/korrektor/app/prompts/custom_prompt.md").read() == prompt.read_bytes()
        assert tar.extractfile("var/lib/korrektor/jobs/1/source.pdf").read() == src.read_bytes()
        assert json.load(tar.extractfile("var/lib/korrektor/jobs/1/state.json"))["revision"] == 1
        assert not any(any(part in n for part in ("/venv", "/.venv-", "/.update.", "/pages/1.png", "korrektor.db-"))
                       for n in tar.getnames())
        restored = tmp_path / "copy.db"
        restored.write_bytes(tar.extractfile("var/lib/korrektor/korrektor.db").read())
    copy = sqlite3.connect(restored)
    try:
        assert copy.execute("SELECT revision FROM jobs").fetchone() == (1,)
    finally:
        copy.close()


@pytest.mark.parametrize("fail", ["restore", "start", ""])
def test_restore_environment_and_data_are_committed_together(tmp_path, fail):
    data = tmp_path / "data"
    db = put(data / "korrektor.db", "old")
    doc = put(data / "jobs/1/source.pdf", "old")
    env = put(tmp_path / "service.env", f"KORREKTOR_DATA={data}\nKORREKTOR_HOST=old\n")
    archive = put(tmp_path / "backup.tgz", "test")
    script = r'''
. "$1"
APP=korrektor; ENVF="$2"; PREFIX="$BASE"
read_restore_env() { echo "KORREKTOR_HOST=new"; }
check_health() { :; }
py() {
  if [ "$3" = restore ]; then
    echo new >"$DATA/korrektor.db"
    echo new >"$DATA/jobs/1/source.pdf"
    [ "$FAIL" != restore ]
  fi
}
restore_archive "$3" --with-env
'''
    events = simulate(tmp_path, script, SCRIPTS / "release.sh", env, archive, fail=fail)
    assert events[-1] == "start korrektor"
    if fail == "restore":
        assert "install" not in events
    result = "old" if fail else "new"
    assert db.read_text().strip() == doc.read_text().strip() == result
    assert f"KORREKTOR_HOST={result}" in env.read_text()


@pytest.mark.parametrize("manager", ["apt-get", "dnf", "yum", "pacman", "zypper"])
def test_ocr_packages_and_languages(tmp_path, manager):
    install = (SCRIPTS / "install.sh").read_text()
    script = r'''
WITH_OCR=1; LOG=/dev/null; PM="$1"
say() { :; }
die() { exit 1; }
pkg_install() { echo "$*" >>"$BASE/events"; }
tesseract() { echo eng; if [ "$FAIL" != rus ]; then echo rus; fi; }
''' + next(s for s in install.splitlines() if s.startswith("pkg_try()")) + "\n"
    script += install[install.index("if [ $WITH_OCR -eq 1 ]; then"):install.index("# ----", install.index("Tesseract OCR,"))]
    packages = " ".join(simulate(tmp_path, script, manager))
    assert "tesseract" in packages and "rus" in packages and "eng" in packages
    simulate(tmp_path, script, manager, fail="rus")


def test_restore_local_paths_and_unencrypted_credentials(tmp_path):
    """Настоящее чтение и восстановление архива. Файл службы и системные команды подменены."""
    current = put(tmp_path / "service.env", f"""KORREKTOR_DATA={tmp_path}/data
KORREKTOR_SECRET=test-local-secret
KORREKTOR_ADMIN_PASSWORD=test-local-password
KORREKTOR_PORT=9000
""")
    archived = put(tmp_path / "archived.env", """KORREKTOR_DATA=/old/server
KORREKTOR_ADMIN_PASSWORD=old-password
KORREKTOR_SECRET=old-secret
KORREKTOR_PORT=8000
""")
    script = r'''
set -e
. "$1"
APP=korrektor; ENVF="$2"; PREFIX="$BASE"
export KORREKTOR_DATA="$BASE/data" KORREKTOR_SECRET=test-local-secret PYTHONPATH="$4"
unset KORREKTOR_BACKUP_PASSWORD
py() {
  if [ "$1" = -m ] && [ "$2" = app.backup ]; then
    shift 2
    "$PYTHON" -B -c 'import os; from app import backup; backup.ENV_FILE = os.environ["BASE"] + "/service.env"; backup._cli()' "$@"
  else
    "$PYTHON" -B "$@"
  fi
}
check_health() { :; }
py -c '
from app import backup, core
from pathlib import Path
import sys
backup.ENV_FILE = sys.argv[1]
core.init_db()
core.save_settings({"backup_dir": str(Path(core.DATA).parent / "copies")})
Path(core.CUSTOM_PROMPT).write_text("archived")
backup.run()
Path(core.CUSTOM_PROMPT).write_text("current")
' "$3"
restore_archive "$BASE"/copies/*.tgz --with-env
'''
    simulate(tmp_path, script, SCRIPTS / "release.sh", current, archived, ROOT)
    assert (tmp_path / "data/custom_prompt.md").read_text() == "archived"
    text = current.read_text()
    assert f"KORREKTOR_DATA={tmp_path}/data" in text
    assert "KORREKTOR_ADMIN_PASSWORD=test-local-password" in text
    assert "KORREKTOR_SECRET=test-local-secret" in text
    assert "KORREKTOR_PORT=8000" in text

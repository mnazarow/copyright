#!/usr/bin/env bash
# Общие операции сборки, установки и обновления. Загружается через source.

stage_release() {
  # Копируем только файлы программы в пустую папку. Режимы не зависят от umask сборщика.
  python3 - "$1" "$2" <<'PY'
from pathlib import Path
import shutil
import sys

source, dest = map(Path, sys.argv[1:])
patterns = (
    "VERSION", "README.md", "requirements.txt", "Dockerfile", "docker-compose.yml", ".dockerignore",
    "app/*.py", "app/BUILD", "app/pipeline/*.py", "app/pipeline/scripts/*.py",
    "app/prompts/MASTER-PROMPT_CORRECTOR_v*.md", "app/templates/*.html",
    "app/static/css/*.css", "app/static/img/*.svg", "app/static/js/*.js", "app/static/vendor/*.js",
    "app/static/fonts/*.woff2", "app/static/fonts/*.ttf", "app/static/fonts/LICENSE*.txt",
    "docs/*.md", "docs/images/*.png", "docs/diagrams/*.mmd",
    "docs/Корректор_документация.docx", "docs/Корректор_документация.pdf",
    "scripts/*.sh", "scripts/*.py", "tests/*.py", "tests/coverage.ini", "tests/js/*.js", "tests/js/*.json",
)
dest.mkdir(mode=0o755)
for pattern in patterns:
    for src in sorted(source.glob(pattern)):
        rel = src.relative_to(source)
        if any(part.startswith(".") for part in rel.parts) and str(rel) != ".dockerignore":
            continue
        if not src.is_file() or src.resolve() != source.resolve() / rel:
            raise SystemExit(f"Необычный файл в поставке: {rel}")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        target.chmod(0o755 if src.suffix == ".sh" else 0o644)
for d in [dest, *dest.rglob("*")]:
    if d.is_dir():
        d.chmod(0o755)
for name in ("VERSION", "requirements.txt", "app/main.py", "app/core.py", "scripts/install.sh",
             "scripts/update.sh", "scripts/release.sh", "scripts/uninstall.sh", "docs/Корректор_документация.pdf"):
    if not (dest / name).is_file():
        raise SystemExit(f"В поставке отсутствует {name}")
PY
}

check_runtime() {
  # Временные данные отделены от рабочей базы. Проверяем чтение кода от имени самой службы.
  local runner=(runuser -u "$APP" --)
  command -v runuser >/dev/null || runner=(sudo -u "$APP")
  ( cd "$PREFIX" && "${runner[@]}" "$PREFIX/venv/bin/python" -B -c '
import os, tempfile
with tempfile.TemporaryDirectory() as temp:
    os.environ.update(KORREKTOR_DATA=temp, KORREKTOR_ADMIN_PASSWORD="install-test")
    from app.main import app, tpl
    tpl.get_template("index.html")
    with open("docs/Корректор_документация.pdf", "rb") as f:
        if f.read(5) != b"%PDF-":
            raise SystemExit("Не читается PDF документации")
' )
}

check_health() {
  local host port url body actual deadline expected="${1:-}"
  host=$(sed -n 's/^KORREKTOR_HOST=//p' "$ENVF")
  port=$(sed -n 's/^KORREKTOR_PORT=//p' "$ENVF")
  case "$host" in ""|0.0.0.0) host=127.0.0.1;; ::) host="[::1]";; *:*) host="[$host]";; esac
  url="http://$host:${port:-8080}/api/health"
  deadline=$((SECONDS + 30))
  while (( SECONDS < deadline )); do
    if body=$(curl -fs --connect-timeout 1 --max-time 2 "$url" 2>/dev/null); then
      if actual=$(printf '%s' "$body" | "$PREFIX/venv/bin/python" -c '
import json, sys
d = json.load(sys.stdin)
if d.get("status") != "ok":
    sys.exit(1)
print(d["version"] + (" (сборка " + d["build"] + ")" if d.get("build") else ""))
' 2>/dev/null); then
        if [ -n "$expected" ] && [ "$actual" != "$expected" ]; then
          echo "Служба сообщает версию $actual, ожидалась $expected" >&2
          return 1
        fi
        return 0
      fi
    fi
    sleep 1
  done
  echo "Служба не отвечает: $url" >&2
  return 1
}

prepare_code() {
  local dir="$1" build="$2" old="$PREFIX/app/prompts/custom_prompt.md"
  if [ -n "$build" ]; then
    printf '%s\n' "$build" >"$dir/app/BUILD"
    chmod 644 "$dir/app/BUILD"
  fi
  # До 1.2 промпт лежал в папке программы; init_db() переносит его к данным.
  if [ -f "$old" ] && [ ! -L "$old" ]; then
    install -m 600 -o "$APP" -g "$APP" "$old" "$dir/app/prompts/custom_prompt.md"
  fi
}

read_restore_env() {
  # Читаем только обычный файл от имени службы. Ничего из архива не распаковывается от root.
  py -c '
import sys, tarfile
from pathlib import Path
from app import backup

with backup._Plain(sys.argv[1]) as path, tarfile.open(path, "r:gz") as archive:
    env = next((m for m in archive if m.name in ("etc/korrektor.env", "etc/korrektor/korrektor.env")), None)
    if env is None or not env.isfile() or not 0 < env.size <= 1024 * 1024:
        sys.exit("В копии нет файла настроек службы. Повторите без --with-env.")
    lines = archive.extractfile(env).read().decode().splitlines()
current = Path(sys.argv[2]).read_text(encoding="utf8").splitlines()
# Путь к данным остается локальным. Открытая копия не содержит пароля и ключа.
lines = [s for s in lines if not s.startswith("KORREKTOR_DATA=")]
lines.append("KORREKTOR_DATA=" + sys.argv[3])
for key in ("KORREKTOR_SECRET=", "KORREKTOR_ADMIN_PASSWORD="):
    if not any(s.startswith(key) for s in lines):
        lines.extend(s for s in current if s.startswith(key))
print("\n".join(lines))
' "$1" "$ENVF" "$DATA"
}

restore_archive() (
  set -euo pipefail
  # В подпроцессе переменные должны оставаться видимыми для EXIT после выхода из функции.
  archive="$1" mode="$2" restart=0 rollback=0 env_changed=0
  items=(jobs batches settings.json custom_prompt.md products.json .remind.json
         korrektor.db korrektor.db-journal korrektor.db-wal korrektor.db-shm)
  case "$mode" in ""|--with-env) ;; *) echo "Неизвестный ключ $mode" >&2; exit 1;; esac
  DATA=$(sed -n 's/^KORREKTOR_DATA=//p' "$ENVF")
  [ -d "$DATA" ] && [[ "$DATA" == /* && "$DATA" != / ]] || { echo "Проверьте KORREKTOR_DATA" >&2; exit 1; }
  chgrp "$APP" "$archive"
  chmod g+r "$archive"
  py -m app.backup verify "$archive" >/dev/null
  work=$(mktemp -d "$DATA/.restore-cli.XXXXXXXX")
  finish_restore() {
    local rc=$?
    trap - EXIT
    if [ "$rollback" -eq 1 ]; then
      echo "Восстановление не завершилось. Возвращаю данные и настройки из $work" >&2
      systemctl stop "$APP"
      for item in "${items[@]}"; do
        if [ -e "$DATA/$item" ]; then mv "$DATA/$item" "$work/failed/$item"; fi
        if [ -e "$work/old/$item" ]; then mv "$work/old/$item" "$DATA/$item"; fi
      done
      if [ "$env_changed" -eq 1 ]; then cp -a "$work/old.env" "$ENVF"; fi
    fi
    if [ "$restart" -eq 1 ]; then systemctl start "$APP"; check_health; fi
    rm -rf "$work"
    exit "$rc"
  }
  trap finish_restore EXIT
  trap 'exit 1' INT TERM HUP
  if [ "$mode" = --with-env ]; then
    cp -a "$ENVF" "$work/old.env"
    read_restore_env "$archive" >"$work/new.env"
  fi
  if systemctl is-active --quiet "$APP"; then restart=1; fi
  systemctl stop "$APP"
  # Сохраняем и снимок остановленной службы до проверки запуска. Страховочная копия
  # приложения остается доступна отдельно, в штатной папке резервного копирования.
  mkdir "$work/old" "$work/failed"
  for item in "${items[@]}"; do
    if [ -e "$DATA/$item" ]; then cp -a "$DATA/$item" "$work/old/$item"; fi
  done
  rollback=1
  py -m app.backup restore "$archive" >/dev/null
  if [ "$mode" = --with-env ]; then
    env_changed=1
    install -m 640 -o root -g "$APP" "$work/new.env" "$ENVF"
  fi
  systemctl start "$APP"
  check_health
  rollback=0
  restart=0
  echo "Восстановлено из $archive"
)

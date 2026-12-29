#!/usr/bin/env bash
# =============================================================================
#  Корректор — обновление одной командой
#    sudo bash scripts/update.sh                      из папки с новой версией
#    sudo bash korrektor-<версия>-installer.sh --update
#    sudo korrektor update --source URL|PATH          из архива, git или папки
#  Перед обновлением делается резервная копия данных и настроек
#  (/var/backups/korrektor). Если новая версия не запустится — откат.
#  Ключи: --source URL|PATH, --no-backup, --yes
# =============================================================================
set -Eeuo pipefail
APP=korrektor; PREFIX=/opt/$APP; DATA=/var/lib/$APP; ENVF=/etc/$APP/$APP.env
SOURCE=""; BACKUP=1; LOG=/var/log/$APP-update.log
c_ok="\033[1;32m"; c_info="\033[1;34m"; c_err="\033[1;31m"; c_0="\033[0m"
say() { echo -e "${c_info}==>${c_0} $*"; echo "[$(date +%T)] $*" >>"$LOG"; }
ok()  { echo -e "${c_ok}✔${c_0} $*"; }
die() { echo -e "${c_err}✖ $*${c_0}"; exit 1; }
# сборка — коммит и его дата («a382dd4 2026-10-11»): у одной версии бывает несколько сборок.
# В дистрибутиве — файл app/BUILD; у папки с исходниками из git — берется из git.
build_of() {  # build_of ПАПКА
  if [ -s "$1/app/BUILD" ]; then head -1 "$1/app/BUILD"; return 0; fi
  command -v git >/dev/null 2>&1 || return 0
  git -c safe.directory="$1" -C "$1" rev-parse --git-dir >/dev/null 2>&1 || return 0
  local b; b=$(git -c safe.directory="$1" -C "$1" log -1 --format='%h %cs' 2>/dev/null) || return 0
  [ -n "$(git -c safe.directory="$1" -C "$1" status --porcelain --untracked-files=no -- . ':!dist' 2>/dev/null)" ] && b="${b%% *}+ ${b#* }"
  echo "$b"
}
ver_full() {  # ver_full ВЕРСИЯ СБОРКА → «1.7.0 (сборка a382dd4 2026-10-11)»
  echo "$1${2:+ (сборка $2)}"
}
while [ $# -gt 0 ]; do case "$1" in
  --source) SOURCE="$2"; shift 2;; --no-backup) BACKUP=0; shift;; --yes|-y) shift;;
  -h|--help) sed -n '2,12p' "$0"; exit 0;; *) die "Неизвестный ключ $1";; esac; done
[ "$(id -u)" -eq 0 ] || die "Запустите: sudo bash $0"
[ -d $PREFIX ] || die "Корректор не установлен ($PREFIX нет). Используйте install.sh"
: >"$LOG"

HAS_SD=0; command -v systemctl >/dev/null && [ -d /run/systemd/system ] && HAS_SD=1
svc() { if [ "$HAS_SD" -eq 1 ]; then systemctl "$@"; fi; }

# источник новой версии
TMP=""
trap 'if [ -n "$TMP" ]; then rm -rf "$TMP"; fi' EXIT
if [ -z "$SOURCE" ]; then
  SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
  [ "$SRC" = "$PREFIX" ] && die "Укажите источник новой версии: --source архив.tar.gz | git-URL | папка"
elif [ -d "$SOURCE" ]; then SRC=$(cd "$SOURCE" && pwd)
elif [[ "$SOURCE" == *.git ]]; then TMP=$(mktemp -d); git clone -q --depth 1 "$SOURCE" "$TMP"; SRC=$TMP
else
  TMP=$(mktemp -d)
  if [[ "$SOURCE" == http* ]]; then curl -fsSL "$SOURCE" -o $TMP/s.tgz; else cp "$SOURCE" $TMP/s.tgz; fi
  tar xzf $TMP/s.tgz -C $TMP; SRC=$(dirname "$(find $TMP -path '*/app/main.py' | head -1)")/..
fi
SRC=$(cd "$SRC" && pwd)
[ -f "$SRC/app/main.py" ] || die "В $SRC нет файлов программы"
[ "$SRC" = "$PREFIX" ] && die "Источник совпадает с установленной программой ($PREFIX) — укажите папку или архив новой версии"
. "$SRC/scripts/release.sh"
OLD=$(cat $PREFIX/VERSION 2>/dev/null || echo ?); NEW=$(cat "$SRC/VERSION" 2>/dev/null || echo ?)
OLD_B=$(build_of $PREFIX); NEW_B=$(build_of "$SRC")
OLD_FULL=$(ver_full "$OLD" "$OLD_B"); NEW_FULL=$(ver_full "$NEW" "$NEW_B")
if [ "$OLD_FULL" = "$NEW_FULL" ] && [ -n "$NEW_B" ]; then
  say "Установлена та же версия $NEW_FULL — файлы программы будут переустановлены"
elif [ "$OLD" = "$NEW" ] && [ -z "$NEW_B$OLD_B" ]; then
  say "Обновление $OLD → $NEW (номер версии не изменился; сборка неизвестна — в источнике нет app/BUILD и git)"
else
  say "Обновление $OLD_FULL → $NEW_FULL"
fi

# Копия содержит настройки службы с паролем. Публикуем только проверенный
# архив из закрытого каталога на том же диске. Для проверки используем код
# новой версии и отдельный каталог данных, не запускаем миграции на рабочей БД.
backup_before_update() {
  local dir="/var/backups/$APP" dest
  mkdir -p "$dir"
  SNAPD=$(mktemp -d "$dir/.before-update.XXXXXXXX")
  dest="$dir/before-update-$(date +%Y%m%d-%H%M%S)-${SNAPD##*.}.tgz"
  (
    umask 077
    cd "$ROLL/new" || exit 1
    KORREKTOR_DATA="$ROLL/check" "$NEXT_ENV/bin/python" -B - "$DATA" "$ENVF" "$PREFIX" "$SNAPD" "$dest" <<'PY'
import fcntl
import sqlite3
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from app import backup

data, env, program, work, dest = map(Path, sys.argv[1:])
for line in env.read_text().splitlines():
    if line.startswith("KORREKTOR_DATA="):
        data = Path(line.partition("=")[2].strip().strip("\"'"))
if not data.is_absolute() or not data.is_dir() or data.resolve() in work.resolve().parents:
    sys.exit("Проверьте путь KORREKTOR_DATA и расположение копий")
data = data.resolve()
# На версиях с блокировкой владельца не копируем данные работающего процесса.
if (data / ".service.lock").exists():
    lock = (data / ".service.lock").open("r+b")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

def include(entry):
    if entry.name.startswith("var/lib/korrektor/"):
        name = entry.name[len("var/lib/korrektor/"):]
        if (name == "korrektor.db" or name.startswith(("korrektor.db-", ".restore-"))
                or name.endswith((".lock", ".tmp", ".part"))
                or ("/pages/" in name and name.endswith(".png"))):
            return None
    if entry.name.startswith("opt/korrektor/"):
        part = entry.name.split("/")[2]
        if part == "venv" or part.startswith((".venv-", ".update.")):
            return None
    return entry

db, archive = work / "korrektor.db", work / "update.tgz"
with closing(sqlite3.connect((data / "korrektor.db").as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
    version = src.execute("PRAGMA data_version").fetchone()
    with closing(sqlite3.connect(db)) as snapshot:
        src.backup(snapshot)
    with tarfile.open(archive, "w:gz", compresslevel=6) as out:
        out.add(data, "var/lib/korrektor", filter=include)
        out.add(db, "var/lib/korrektor/korrektor.db")
        out.add(env.parent, "etc/korrektor")
        out.add(program, "opt/korrektor", filter=include)
    if src.execute("PRAGMA data_version").fetchone() != version:
        sys.exit("База изменилась во время копирования")
result = backup.verify(str(archive), record=False)
if not result["ok"]:
    sys.exit("Ошибки в копии: " + ", ".join(result["errors"]))
previous = sorted(dest.parent.glob("before-update-*.tgz"), key=lambda p: p.lstat().st_mtime_ns, reverse=True)
archive.replace(dest)
for old in previous[4:]:
    if old != dest:
        old.unlink()
PY
  ) >>"$LOG" 2>&1 || die "Не удалось создать и проверить резервную копию. Обновление отменено. Журнал: $LOG"
  ok "Резервная копия проверена: $dest"
}

# venv нельзя переносить после установки: в точках входа pip и uvicorn указан полный путь.
# Готовим новое окружение рядом со старым и переключаем ссылку при остановленной службе.
ROLL=$(mktemp -d "$PREFIX/.update.XXXXXXXX")
NEXT_ENV=""
PREV_ENV=$(readlink "$PREFIX/venv" || true)
SWITCH=0
RESTART=0
SNAPD=""
CHANGED=()
replace_component() {
  local src="$1" dst="$2" n=${#CHANGED[@]}
  if [ -e "$dst" ] || [ -L "$dst" ]; then mv "$dst" "$ROLL/old/$n"; fi
  CHANGED+=("$dst")
  mv "$src" "$dst"
}
finish_update() {
  local rc=$? i dst
  trap - EXIT INT TERM HUP
  if [ "$SWITCH" -eq 1 ]; then
    echo "Ошибка обновления. Восстанавливаю $OLD_FULL из $ROLL" >&2
    svc stop "$APP"
    for ((i=${#CHANGED[@]}-1; i>=0; --i)); do
      dst=${CHANGED[$i]}
      if [ -e "$dst" ] || [ -L "$dst" ]; then mv "$dst" "$ROLL/failed/$i"; fi
      if [ -e "$ROLL/old/$i" ] || [ -L "$ROLL/old/$i" ]; then mv "$ROLL/old/$i" "$dst"; fi
    done
    svc daemon-reload
  fi
  if [ "$RESTART" -eq 1 ]; then
    if ! svc start "$APP" || ! check_health; then
      echo "Не удалось возобновить работу $APP. Проверьте журнал службы." >&2
      rc=1
    fi
  fi
  if [ -n "$SNAPD" ]; then rm -rf "$SNAPD"; fi
  if [ -n "$NEXT_ENV" ]; then rm -rf "$NEXT_ENV"; fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
  rm -rf "$ROLL"
  exit "$rc"
}
trap finish_update EXIT
trap 'exit 1' INT TERM HUP
mkdir "$ROLL/old" "$ROLL/failed"
stage_release "$SRC" "$ROLL/new"
say "Подготовка нового окружения Python"
NEXT_ENV=$(mktemp -d "$PREFIX/.venv-XXXXXXXX")
( umask 022
  "$PREFIX/venv/bin/python" -m venv "$NEXT_ENV" &&
  "$NEXT_ENV/bin/python" -m pip install -q -r "$ROLL/new/requirements.txt" &&
  "$NEXT_ENV/bin/python" -m pip check
) >>"$LOG" 2>&1 || die "Ошибка подготовки окружения. Версия $OLD продолжает работать (журнал $LOG)"
chmod 755 "$NEXT_ENV"
ln -s "$NEXT_ENV" "$ROLL/new/venv"
sed -n "/^cat >\/usr\/local\/bin\/korrektor <<'EOF'$/,/^EOF$/p" "$ROLL/new/scripts/install.sh" | sed '1d;$d' >"$ROLL/korrektor"
[ -s "$ROLL/korrektor" ] || die "В новой версии отсутствует команда управления"
printf '#!/usr/bin/env bash\nexec /usr/local/bin/korrektor passwd "$@"\n' >"$ROLL/korrektor-passwd"
chmod 755 "$ROLL/korrektor" "$ROLL/korrektor-passwd"
bash -n "$ROLL/korrektor"

say "Остановка службы перед обновлением"
if [ "$HAS_SD" -eq 1 ] && svc is-active --quiet "$APP"; then RESTART=1; fi
svc stop "$APP"
if [ "$BACKUP" -eq 1 ]; then backup_before_update; fi
# До 1.2 пользовательский промпт лежал в каталоге программы. Переносим его
# после остановки, чтобы не потерять правки за время подготовки окружения.
prepare_code "$ROLL/new" "$NEW_B"
say "Замена программы"
SWITCH=1
for item in "$ROLL/new"/* "$ROLL/new/.dockerignore"; do
  [ -e "$item" ] || continue
  replace_component "$item" "$PREFIX/${item##*/}"
done
chmod 755 "$PREFIX"
check_runtime >>"$LOG" 2>&1 || die "Служба не может загрузить программу (журнал $LOG)"
mkdir -p "/var/backups/$APP"
chown "root:$APP" "/var/backups/$APP"
chmod 2770 "/var/backups/$APP"
replace_component "$ROLL/korrektor" /usr/local/bin/korrektor
replace_component "$ROLL/korrektor-passwd" /usr/local/bin/korrektor-passwd
if [ "$HAS_SD" -eq 1 ] && [ -f "/etc/systemd/system/$APP.service" ]; then
  mkdir -p "/etc/systemd/system/$APP.service.d"
  cat >"$ROLL/10-stability.conf" <<'EOF'
[Service]
OOMPolicy=continue
Environment=MALLOC_ARENA_MAX=2 PYTHONFAULTHANDLER=1
EOF
  chmod 644 "$ROLL/10-stability.conf"
  replace_component "$ROLL/10-stability.conf" "/etc/systemd/system/$APP.service.d/10-stability.conf"
fi
svc daemon-reload
svc start "$APP"
if [ "$HAS_SD" -eq 1 ]; then
  check_health "$NEW_FULL" || die "Новая версия не прошла проверку (журнал $LOG)"
fi

# Только после проверки снимаем защиту отката и убираем предыдущее управляемое окружение.
SWITCH=0 RESTART=0
NEXT_ENV=""
if [[ "$PREV_ENV" == "$PREFIX"/.venv-???????? && "${PREV_ENV%/*}" == "$PREFIX" ]]; then
  rm -rf "$PREV_ENV"
fi
ok "Корректор обновлен: $OLD_FULL → $NEW_FULL. Данные, настройки и пароль сохранены."

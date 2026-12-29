#!/usr/bin/env bash
# Сборка дистрибутива и самораспаковывающегося установщика на Linux и macOS.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
. "$ROOT/scripts/release.sh"
V=$(cat "$ROOT/VERSION")
[[ "$V" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Некорректная версия: $V" >&2; exit 1; }
NAME="korrektor-$V"
mkdir -p "$ROOT/dist"
T=$(mktemp -d "$ROOT/dist/.bundle.XXXXXXXX")
trap 'rm -rf "$T"' EXIT
stage_release "$ROOT" "$T/$NAME"
B=""
if git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
  B=$(git -C "$ROOT" log -1 --format='%h %cs')
  if [ -n "$(git -C "$ROOT" status --porcelain -- . ':!dist')" ]; then B="${B%% *}+ ${B#* }"; fi
  echo "$B" > "$T/$NAME/app/BUILD"
  chmod 644 "$T/$NAME/app/BUILD"
fi
ARCHIVE="$T/$NAME.tar.gz"
OUT="$T/$NAME-installer.sh"
COPYFILE_DISABLE=1 tar czf "$ARCHIVE" -C "$T" "$NAME"
sed "s/VERSION/$V/g" >"$OUT" <<'HEAD'
#!/usr/bin/env bash
# Корректор — самораспаковывающийся установщик.
#   sudo bash korrektor-VERSION-installer.sh [ключи install.sh]   — установка
#   sudo bash korrektor-VERSION-installer.sh --update             — обновление
set -eo pipefail
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
sed '1,/^__PAYLOAD__$/d' "$0" | base64 -d | tar xz -C "$T"
D="$T/korrektor-VERSION"
if [ "${1:-}" = "--update" ]; then shift; bash "$D/scripts/update.sh" --source "$D" "$@"
else bash "$D/scripts/install.sh" --source "$D" "$@"; fi
exit 0
__PAYLOAD__
HEAD
base64 < "$ARCHIVE" >>"$OUT"
chmod 755 "$OUT"
chmod 644 "$ARCHIVE"
# Проверяем именно упакованный установщик. До окончания проверки не меняем готовую пару.
mkdir "$T/check"
sed '1,/^__PAYLOAD__$/d' "$OUT" | base64 -d >"$T/check.tgz"
cmp "$ARCHIVE" "$T/check.tgz"
( umask 022; tar xzf "$T/check.tgz" -C "$T/check" )
cmp "$ROOT/VERSION" "$T/check/$NAME/VERSION"
diff -qr "$T/$NAME" "$T/check/$NAME"
python3 - "$T/check/$NAME" <<'PY'
import pathlib, sys
root = pathlib.Path(sys.argv[1])
for f in [root, *root.rglob("*")]:
    required = 0o755 if f.is_dir() or f.suffix == ".sh" else 0o644
    if f.is_symlink() or f.stat().st_mode & 0o7777 != required or f.name.startswith(".env"):
        raise SystemExit(f"Проверка состава и прав не прошла: {f}")
    if f.suffix == ".py":
        compile(f.read_bytes(), str(f), "exec")
PY
for file in "$T/check/$NAME"/scripts/*.sh; do bash -n "$file"; done
mv -f "$ARCHIVE" "$ROOT/dist/"
mv -f "$OUT" "$ROOT/dist/"
echo "Готово: $ROOT/dist/$NAME.tar.gz (версия $V${B:+, сборка $B})"
echo "        $ROOT/dist/$NAME-installer.sh"

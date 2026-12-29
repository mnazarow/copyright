#!/usr/bin/env bash
# =============================================================================
#  Корректор — удаление
#    sudo bash scripts/uninstall.sh            удалить программу, данные сохранить
#    sudo bash scripts/uninstall.sh --purge    удалить все, включая задания и настройки
#  Ключи: --purge, --no-backup (отказ от копии перед --purge), --yes
# =============================================================================
set -Euo pipefail
APP=korrektor; PREFIX=/opt/$APP; DATA=/var/lib/$APP; CONF=/etc/$APP
PURGE=0; YES=0; BACKUP=1
while [ $# -gt 0 ]; do case "$1" in
  --purge) PURGE=1; shift;; --yes|-y) YES=1; shift;; --no-backup) BACKUP=0; shift;; --keep-backup) BACKUP=1; shift;;
  -h|--help) sed -n '2,8p' "$0"; exit 0;; *) echo "Неизвестный ключ $1"; exit 1;; esac; done
[ "$(id -u)" -eq 0 ] || { echo "Запустите: sudo bash $0"; exit 1; }
if [ $YES -eq 0 ]; then
  if [ $PURGE -eq 1 ]; then echo "Будут удалены программа, ВСЕ задания, отчеты и настройки."
    if [ $BACKUP -eq 0 ]; then echo "Резервная копия не будет создана (--no-backup)."; fi
  else echo "Будет удалена программа. Задания и настройки останутся в $DATA и $CONF."; fi
  read -r -p "Продолжить? [y/N] " a; [[ "$a" =~ ^[YyДд] ]] || { echo "Отменено"; exit 0; }
fi
# Снимок производится после остановки. Если сохранить данные не получилось,
# не меняем автозапуск и возвращаем службу в исходное состояние.
WAS_ACTIVE=0
PART=""
cancel_uninstall() {
  local rc=$?
  trap - EXIT
  if [ -n "$PART" ]; then rm -f "$PART"; fi
  if [ "$WAS_ACTIVE" -eq 1 ]; then
    systemctl start "$APP" || echo "Не удалось снова запустить $APP. Проверьте журнал службы." >&2
  fi
  exit "$rc"
}
trap cancel_uninstall EXIT
trap 'exit 1' INT TERM HUP
if systemctl is-active --quiet "$APP" 2>/dev/null; then WAS_ACTIVE=1; fi
systemctl stop "$APP" || { echo "Не удалось остановить службу. Удаление отменено." >&2; exit 1; }
if [ "$PURGE" -eq 1 ] && [ "$BACKUP" -eq 1 ]; then
  DIR=/var/backups/$APP
  mkdir -p "$DIR" || exit 1
  PART=$(mktemp "$DIR/.before-uninstall.XXXXXXXX") || exit 1
  B="$DIR/before-uninstall-$(date +%Y%m%d-%H%M%S)-$$.tgz"
  if ! tar czf "$PART" -C / "var/lib/$APP" "etc/$APP" ||
     ! gzip -t "$PART" || ! tar tzf "$PART" >/dev/null || ! mv "$PART" "$B"; then
    echo "Копия не создана или не читается. Данные сохранены, удаление отменено." >&2
    exit 1
  fi
  PART=""
  echo "Резервная копия: $B"
fi
systemctl disable "$APP" || { echo "Не удалось выключить автозапуск. Удаление отменено." >&2; exit 1; }
trap - EXIT INT TERM HUP
LT_OURS=0; [ -f $CONF/.lt_installed ] && LT_OURS=1      # LanguageTool ставил установщик Корректора
if [ $LT_OURS -eq 1 ]; then
  systemctl disable --now languagetool 2>/dev/null
  rm -f /etc/systemd/system/languagetool.service
fi
rm -f /etc/systemd/system/$APP.service /etc/systemd/system/$APP.service.d/10-stability.conf
systemctl daemon-reload 2>/dev/null
rm -f /etc/nginx/conf.d/$APP.conf /etc/nginx/sites-available/$APP /etc/nginx/sites-enabled/$APP
command -v nginx >/dev/null && nginx -t >/dev/null 2>&1 && systemctl reload nginx 2>/dev/null
rm -f /usr/local/bin/korrektor /usr/local/bin/korrektor-passwd
rm -rf $PREFIX
[ $LT_OURS -eq 1 ] && rm -rf /opt/languagetool
if [ $PURGE -eq 1 ]; then
  rm -rf $DATA $CONF
  userdel $APP 2>/dev/null
  echo "Корректор удален вместе с данными и настройками."
  [ -d /var/backups/$APP ] && echo "Резервные копии оставлены в /var/backups/$APP (удалить: sudo rm -rf /var/backups/$APP)."
else
  echo "Корректор удален. Данные сохранены: $DATA, $CONF (удалить: sudo rm -rf $DATA $CONF)."
fi
echo "Системные пакеты (python3, hunspell, nginx) не удалялись — они могут использоваться другими программами."

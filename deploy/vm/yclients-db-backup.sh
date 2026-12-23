#!/usr/bin/env bash
# Nightly database backup: a verified local dump, then an encrypted copy in object storage. Runs as root, installed
# by hand; setup and restore: docs/sync-and-infra.md, "Бэкап базы".
# Success is claimed only on the last line: every other way out exits non-zero and mails BACKUP_ALERT_EMAIL.
# Note for bash < 4.1: errexit ignores a failing [[ ]] or (( )), so those are never used as bare checks.
set -euo pipefail
umask 077

APP_DIR="${APP_DIR:-/opt/yclients_bi_system}"
LOCK_FILE="${LOCK_FILE:-/var/lock/yclients-db-backup.lock}"
KEEP=7

# The same reader as in yclients-auto-deploy.sh: `.env` is compose dotenv, not shell, and must not be sourced.
env_value() {
  [ -f .env ] || return 0
  local value
  value="$(sed -n "s/^$1=//p" .env | tail -n 1 | tr -d '\r')"
  case "$value" in
    \"*\") value="${value#\"}"; value="${value%\"}" ;;
    \'*\') value="${value#\'}"; value="${value%\'}" ;;
    *) value="${value%%[[:space:]]#*}"; value="${value%"${value##*[![:space:]]}"}" ;;
  esac
  printf '%s\n' "$value"
}

# Only names this script writes: anything else in the directory is never counted and never deleted.
is_backup() {
  [ -f "$1" ] && [ ! -L "$1" ] && [[ "${1##*/}" =~ ^yclients-db_[0-9]{8}T[0-9]{6}Z\.dump$ ]]
}

alert_email=''
reason='непредвиденная ошибка'
tmp=''
encrypted=''
finished=false

send_alert() {
  if [ -z "$alert_email" ]; then
    echo "BACKUP_ALERT_EMAIL is not set: nobody was notified" >&2
    return 0
  fi
  # The running api container owns the SMTP settings and the mail code. Console mode "sends" without delivering.
  docker compose exec -T api python - "$alert_email" "$reason" <<'PY' || echo "Could not send the alert e-mail" >&2
import sys

from auth_service import email_is_deliverable, send_auth_email

if not email_is_deliverable():
    sys.exit('e-mail delivery is not configured')
send_auth_email(
    sys.argv[1],
    'Ошибка резервного копирования базы',
    f'Ночная резервная копия базы не выполнена полностью: {sys.argv[2]}.\n\n'
    'Подробности в журнале сервера: journalctl -u yclients-db-backup\n',
)
PY
}

on_exit() {
  local status=$?
  set +e
  [ -z "$tmp" ] || rm -f -- "$tmp"
  [ -z "$encrypted" ] || rm -f -- "$encrypted"
  if [ "$finished" != true ]; then
    [ "$status" -ne 0 ] || status=1
    echo "Backup FAILED: $reason" >&2
    send_alert
  fi
  exit "$status"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

reason='нет каталога приложения'
cd "$APP_DIR"
alert_email="$(env_value BACKUP_ALERT_EMAIL)"

reason='предыдущий запуск бэкапа ещё не закончился'
exec 9>"$LOCK_FILE"
flock -n 9 || exit 75

reason='каталог копий недоступен (BACKUP_DIR должен быть абсолютным путём)'
backup_dir="${BACKUP_DIR:-$(env_value BACKUP_DIR)}"
backup_dir="${backup_dir:-/var/backups/yclients}"
# A relative path would put dumps inside the checkout, and the next deploy would bake them into the image.
case "$backup_dir" in
  /*) ;;
  *) exit 1 ;;
esac
mkdir -p -- "$backup_dir"
# Left by a run that was killed; the lock says none is alive.
rm -f -- "$backup_dir"/.yclients-db.tmp.*

# A run caught up after a reboot (Persistent=true) can be earlier than PostgreSQL.
reason='PostgreSQL не отвечает'
attempt=1
until docker compose exec -T postgres sh -c 'exec pg_isready -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' </dev/null; do
  [ "$attempt" -lt 24 ] || exit 1
  attempt=$((attempt + 1))
  sleep 5
done

reason='pg_dump завершился ошибкой'
tmp="$(mktemp "$backup_dir/.yclients-db.tmp.XXXXXX")"
docker compose exec -T postgres sh -c 'exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' </dev/null >"$tmp"

reason='дамп пуст или повреждён (проверка pg_restore не прошла)'
[ -s "$tmp" ]
listing="$(docker compose exec -T postgres pg_restore --list <"$tmp")"
grep -q ' TABLE DATA ' <<<"$listing"
# --list reads only the table of contents at the head of the file. Converting the whole archive reads every data
# block, so a stream cut short on the way out of the container fails here.
docker compose exec -T postgres pg_restore -f /dev/null <"$tmp" >/dev/null

reason='не удалось сохранить локальную копию'
new_size="$(wc -c <"$tmp")"
largest=0
for file in "$backup_dir"/yclients-db_*.dump; do
  is_backup "$file" || continue
  size="$(wc -c <"$file")"
  if [ "$size" -gt "$largest" ]; then largest=$((size)); fi
done
final="$backup_dir/yclients-db_$(date -u +%Y%m%dT%H%M%SZ).dump"
sync
mv -f -- "$tmp" "$final"
tmp=''
echo "Local copy: $final ($((new_size)) bytes)"

# A valid dump of a wiped or wrong database passes every check above; rotating on it would, a week later, have
# replaced every good copy. Keep them all and keep complaining until a person decides.
shrunk=false
if [ $((new_size * 2)) -lt "$largest" ]; then
  shrunk=true
  echo "The new dump is less than half of an earlier one: no old copy is removed" >&2
else
  older=()
  for file in "$backup_dir"/yclients-db_*.dump; do
    # The new file is excluded by name, so a clock that stepped back cannot rotate it away.
    if is_backup "$file" && [ "$file" != "$final" ]; then older+=("$file"); fi
  done
  excess=$((${#older[@]} - (KEEP - 1)))
  for ((i = 0; i < excess; i++)); do
    rm -f -- "${older[$i]}" || echo "Could not remove ${older[$i]}" >&2
  done
fi

bucket="$(env_value BACKUP_S3_BUCKET)"
key_id="$(env_value BACKUP_S3_ACCESS_KEY_ID)"
# Lower-case names: a variable already exported in the environment would stay exported after assignment.
s3_secret="$(env_value BACKUP_S3_SECRET_ACCESS_KEY)"
cert="$(env_value BACKUP_PUBLIC_CERT)"

if [ -z "$bucket$key_id$s3_secret$cert" ]; then
  echo "Offsite copy is not configured: the backup exists only on this server"
else
  reason='настройки внешней копии заполнены не полностью или неверны'
  [ -n "$bucket" ] && [ -n "$key_id" ] && [ -n "$s3_secret" ] && [ -n "$cert" ] || exit 2
  [[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || exit 2
  openssl x509 -in "$cert" -noout
  # The private key opens every offsite copy; it must not be on the server they protect against.
  if grep -q 'PRIVATE KEY' "$cert"; then
    echo "BACKUP_PUBLIC_CERT holds a private key: keep only the certificate on the server" >&2
    exit 2
  fi

  reason='шифрование копии не удалось'
  encrypted="$(mktemp "$backup_dir/.yclients-db.tmp.XXXXXX")"
  openssl cms -encrypt -aes-256-gcm -binary -outform DER -in "$final" -out "$encrypted" "$cert"
  # Parses the whole structure: a file cut short by a full disk does not.
  openssl cms -cmsout -inform DER -in "$encrypted" -noout

  reason='не удалось отправить копию в объектное хранилище (локальная копия сохранена)'
  content_md5="$(openssl dgst -md5 -binary "$encrypted" | openssl base64)"
  content_sha256="$(openssl dgst -sha256 -r "$encrypted")"
  quoted_secret="${s3_secret//\\/\\\\}"
  quoted_secret="${quoted_secret//\"/\\\"}"
  # printf is a builtin and curl reads the key from stdin: it is in no argument list. -q ignores ~/.curlrc.
  http_status="$(printf 'user = "%s:%s"\n' "$key_id" "$quoted_secret" | curl -q --config - \
    --aws-sigv4 'aws:amz:ru-central1:s3' --proto '=https' --fail --silent --show-error \
    --connect-timeout 20 --max-time 900 --retry 3 --retry-delay 10 --retry-all-errors \
    -H "Content-MD5: $content_md5" -H "x-amz-content-sha256: ${content_sha256%% *}" \
    -o /dev/null -w '%{http_code}' -T "$encrypted" \
    "https://storage.yandexcloud.net/$bucket/${final##*/}.cms")"
  # --fail lets a redirect through with exit code 0, and then nothing was stored.
  if [ "$http_status" != 200 ]; then
    echo "Storage answered HTTP $http_status" >&2
    exit 1
  fi
  echo "Offsite copy uploaded: ${final##*/}.cms"
fi

if [ "$shrunk" = true ]; then
  reason='новый дамп вдвое меньше прежних; старые копии не удаляются, проверьте базу'
  exit 1
fi
finished=true

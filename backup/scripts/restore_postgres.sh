# Replaces the content of the databases of Ory with the restored dumps. Each database in one transaction: if
# something fails, it stays as it was.
set -eu
case "$WHAT" in all | postgres) ;; *) echo "postgres: skipped"; exit 0 ;; esac

i=0
until pg_isready -q -t 3 --username=kratos; do # the user of this container has no name in the image
  i=$((i + 1)); [ "$i" -lt 30 ] || { echo "Postgres does not answer"; exit 1; }
  sleep 2
done

check() { # <database, also its owner> <password>
  export PGPASSWORD="$2"
  [ -s "/restore/staging/postgres/$1.dump" ] || { echo "ERROR: the snapshot has no copy of $1"; exit 1; }
  others="$(psql --username="$1" --dbname="$1" -Atc \
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")"
  [ "$others" -eq 0 ] || { echo "ERROR: $1 is in use ($others connections). Stop Ory first."; exit 1; }
}
restore() {
  export PGPASSWORD="$2"
  pg_restore --username="$1" --dbname="$1" --no-owner --clean --if-exists --single-transaction \
    "/restore/staging/postgres/$1.dump"
  echo "$1: restored"
}
# All of them before touching the first one
check kratos "$KRATOS_PASSWORD"
check hydra "$HYDRA_PASSWORD"
check keto "$KETO_PASSWORD"
restore kratos "$KRATOS_PASSWORD"
restore hydra "$HYDRA_PASSWORD"
restore keto "$KETO_PASSWORD"

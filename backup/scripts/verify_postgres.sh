# Restores the dumps in a throwaway Postgres inside this pod and checks that there is data in them.
set -eu
export PGDATA=/work/pgdata PGHOST=/work PGUSER=postgres
initdb --auth=trust --username=postgres >/dev/null
pg_ctl start --silent --wait --options="-c listen_addresses='' -c unix_socket_directories=/work -c fsync=off" >/dev/null

check() { # <database> <table that is never empty>
  createuser "$1"
  createdb --owner="$1" "$1"
  pg_restore --username="$1" --dbname="$1" --no-owner --exit-on-error "/restore/staging/postgres/$1.dump"
  rows="$(psql --username="$1" --dbname="$1" -Atc "SELECT count(*) FROM $2")"
  [ "$rows" -gt 0 ] || { echo "ERROR: $1.$2 is empty"; exit 1; }
  echo "$1: restored, $rows rows in $2"
}
check kratos identities
check hydra hydra_client
check keto keto_relation_tuples
pg_ctl stop --silent --mode=fast

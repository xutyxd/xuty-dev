# Dumps every database of Ory to /staging/postgres. One transaction per database: the services keep running.
set -eu
umask 027
mkdir -p /staging/postgres

# The NetworkPolicy controller of k3s may block a new pod for a moment
i=0
until pg_isready -q -t 3 --username=kratos; do # the user of this container has no name in the image
  i=$((i + 1)); [ "$i" -lt 30 ] || { echo "Postgres does not answer"; exit 1; }
  sleep 2
done

dump() { # <database, also its owner> <password>
  PGPASSWORD="$2" pg_dump --username="$1" --dbname="$1" --format=custom --file="/staging/postgres/$1.dump"
  echo "$1: $(stat -c %s "/staging/postgres/$1.dump") bytes"
}
dump kratos "$KRATOS_PASSWORD"
dump hydra "$HYDRA_PASSWORD"
dump keto "$KETO_PASSWORD"

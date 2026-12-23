# Saves /staging (the database copies) and the files of Forgejo in the restic repository, encrypted and
# deduplicated, and applies the retention.
set -eu

# Exit code 10: the repository does not exist. Any other error (wrong password, damaged) must not create one.
code=0
restic cat config >/dev/null || code=$?
case "$code" in
  0) ;;
  10) restic init ;;
  *) exit "$code" ;;
esac

restic unlock # only removes stale locks, e.g. of a job killed by a reboot

# Left out: what Forgejo builds again on its own, and the live database (its copy is in /staging)
restic backup --host xuty-dev --tag nightly --retry-lock 30m \
  --exclude '/source/forgejo/forgejo.db*' \
  --exclude /source/forgejo/indexers \
  --exclude /source/forgejo/queues \
  --exclude /source/forgejo/repo-archive \
  --exclude /source/forgejo/tmp \
  --exclude '/source/forgejo/.before-restore-*' \
  /staging /source/forgejo

restic forget --host xuty-dev --tag nightly --group-by host,tags --retry-lock 30m \
  --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
restic snapshots --compact

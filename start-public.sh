#!/usr/bin/env bash
# Start the public stack (app + Cloudflare tunnel) with secrets read from KeePassXC.
#   BABY_KEEPASS_DB=/path/to/vault.kdbx ./start-public.sh [extra compose up args]
# Three top-level entries, each value in the Password field:
#   BABY_TRACKER_GOOGLE_CLIENT_ID, BABY_TRACKER_GOOGLE_CLIENT_SECRET,
#   BABY_TRACKER_CLOUDFLARE_TUNNEL_TOKEN
# Optional entry-name overrides: BABY_KEEPASS_CLIENT_ID_ENTRY,
# BABY_KEEPASS_CLIENT_SECRET_ENTRY, BABY_KEEPASS_TUNNEL_ENTRY.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

die() { echo "start-public: $*" >&2; exit 1; }

db=${BABY_KEEPASS_DB:-}
[[ -n $db ]] || die 'BABY_KEEPASS_DB is not set (path to the .kdbx file)'
[[ -f $db ]] || die "KeePass database not found: $db"
command -v keepassxc-cli >/dev/null || die 'keepassxc-cli not found'

# The public stack has no correct behaviour without its public origin: the
# Google redirect address and the Origin check are both derived from it.
public_url=${BABY_PUBLIC_URL:-}
if [[ -z $public_url && -f .env ]]; then
  public_url=$(sed -n 's/^BABY_PUBLIC_URL=//p' .env | tail -n 1 | tr -d '"'"'")
fi
[[ -n $public_url ]] || die 'BABY_PUBLIC_URL is not set (put BABY_PUBLIC_URL=https://your.host in .env)'
[[ $public_url == https://* && $public_url != */ ]] \
  || die "BABY_PUBLIC_URL must start with https:// and have no trailing slash: $public_url"

client_id_entry=${BABY_KEEPASS_CLIENT_ID_ENTRY:-BABY_TRACKER_GOOGLE_CLIENT_ID}
client_secret_entry=${BABY_KEEPASS_CLIENT_SECRET_ENTRY:-BABY_TRACKER_GOOGLE_CLIENT_SECRET}
tunnel_entry=${BABY_KEEPASS_TUNNEL_ENTRY:-BABY_TRACKER_CLOUDFLARE_TUNNEL_TOKEN}

[[ -t 0 ]] || [[ -n ${BABY_KEEPASS_ALLOW_STDIN:-} ]] || die 'a terminal is required to ask for the database password'
read -rsp 'KeePass database password: ' db_pass
echo >&2
[[ -n $db_pass ]] || die 'empty password'

# fetch <entry> <attribute>: prints the value; the password goes via stdin only.
fetch() {
  local entry=$1 attr=$2 value
  value=$(printf '%s\n' "$db_pass" | keepassxc-cli show -q -a "$attr" "$db" "$entry" 2>/dev/null) \
    || die "cannot read attribute '$attr' of entry '$entry' (wrong password or missing entry)"
  [[ -n $value ]] || die "attribute '$attr' of entry '$entry' is empty"
  printf '%s' "$value"
}

echo '==> Reading secrets from KeePassXC (this can take a moment)'
echo "    - ${client_id_entry:?}"
GOOGLE_CLIENT_ID=$(fetch "$client_id_entry" Password)
echo "    - ${client_secret_entry:?}"
GOOGLE_CLIENT_SECRET=$(fetch "$client_secret_entry" Password)
echo "    - ${tunnel_entry:?}"
TUNNEL_TOKEN=$(fetch "$tunnel_entry" Password)
unset db_pass
export GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET TUNNEL_TOKEN

echo '==> Building and starting the app + Cloudflare tunnel, then waiting for health checks'
echo '    (first builds can take a few minutes)'
exec docker compose -f docker-compose.yml -f docker-compose.public.yml \
  --profile tunnel up --build -d --wait "$@"

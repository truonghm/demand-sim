set -eu

ready=false
for attempt in $(seq 1 30); do
    if cluster=$(wget -qO- --header="Authorization: Bearer $PLANNING_GARAGE_ADMIN_TOKEN" http://garage:3903/v2/GetClusterStatus); then
        ready=true
        break
    fi
    sleep 1
done
test "$ready" = true
node=$(printf '%s\n' "$cluster" | jq -er '.nodes[0].id')
export GARAGE_RPC_HOST="$node@garage:3901"
if [ "$(printf '%s\n' "$cluster" | jq -er '.layoutVersion')" -eq 0 ]; then
    test -n "$node"
    /garage layout assign -z local -c 1G "$node"
    /garage layout apply --version 1
fi
/garage key info "$PLANNING_S3_ACCESS_KEY" >/dev/null 2>&1 ||
    /garage key import "$PLANNING_S3_ACCESS_KEY" "$PLANNING_S3_SECRET_KEY" -n planning --yes
/garage bucket info "$PLANNING_S3_BUCKET" >/dev/null 2>&1 ||
    /garage bucket create "$PLANNING_S3_BUCKET"
/garage bucket allow --read --write "$PLANNING_S3_BUCKET" --key "$PLANNING_S3_ACCESS_KEY"

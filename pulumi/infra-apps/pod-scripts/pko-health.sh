#!/bin/sh
# Emits pko_stack_synced{stack} 1|0: lastSuccessfulCommit covers main. Pushed to vmsingle.
set -eu

: "${GITLAB_TOKEN:?}" "${GITLAB_PROJECT:?}" "${STACKS:?}" "${PKO_NAMESPACE:?}" "${VM_URL:?}"

SA=/var/run/secrets/kubernetes.io/serviceaccount
API=https://kubernetes.default.svc
TOKEN=$(cat "$SA/token")

project=$(printf '%s' "$GITLAB_PROJECT" | sed 's|/|%2F|g')
main=$(
    curl -fsS --max-time 20 --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
        "https://gitlab.com/api/v4/projects/$project/repository/commits?ref_name=main&per_page=1" |
        grep -o '"id":"[0-9a-f]\{40\}"' | head -1 | cut -d'"' -f4
)
if [ -z "$main" ]; then
    echo "error: could not read main from GitLab (token or project wrong)" >&2
    exit 1
fi
echo "main=$main"

metrics=""
for stack in $STACKS; do
    body=$(
        curl -fsS --max-time 20 --cacert "$SA/ca.crt" \
            -H "Accept: application/json" \
            -H "Authorization: Bearer $TOKEN" \
            "$API/apis/pulumi.com/v1/namespaces/$PKO_NAMESPACE/stacks/$stack"
    ) || {
        echo "error: cannot read stack $stack from the API" >&2
        exit 1
    }
    # Tolerate the space the API adds in pretty-printed JSON.
    if printf '%s' "$body" |
        grep -q "\"lastSuccessfulCommit\"[[:space:]]*:[[:space:]]*\"$main\""; then
        v=1
    else
        v=0
    fi
    echo "$stack synced=$v"
    metrics="${metrics}pko_stack_synced{stack=\"$stack\"} $v
"
done

printf '%s' "$metrics" | curl -fsS --max-time 20 --data-binary @- "$VM_URL/api/v1/import/prometheus"

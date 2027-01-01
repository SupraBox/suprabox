#!/bin/sh
set -eu
image=${1:?Image de test requise}
volume=$(docker volume create)
trap 'docker volume rm "$volume" >/dev/null' EXIT
run() {
    docker run --rm --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true -v "$volume:/state" "$@"
}
prepare() {
    run --user 0:0 --cap-add CHOWN --cap-add FOWNER -e PUID="$1" -e PGID=1234 \
        "$image" python -I /app/init_state.py
}
prepare 1234
run --user 1234:1234 "$image" sh -ec '
    test "$(stat -c %u:%g:%a /state)" = 1234:1234:750
    echo intact > /state/worker.lock
    echo sample > /state/queue.sqlite
    ln -s /etc/passwd /state/link
'
prepare 1234
if prepare 0; then exit 1; fi
if prepare 999; then exit 1; fi
run --user 1234:1234 "$image" sh -ec '
    test "$(cat /state/worker.lock)" = intact
    test "$(cat /state/queue.sqlite)" = sample
    test -L /state/link
    touch /state/write-test
'

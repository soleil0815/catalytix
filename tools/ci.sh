# Shell helpers for the GitHub workflows – sourced with ". tools/ci.sh" (bash, set -e -o pipefail).
# Every failure is reported as a readable annotation on the run ("::error title=…::…").
# The workflows run with "shell: bash" (bash -eo pipefail); set here as well so that a pipe can never hide a failure.
set -o pipefail

fail() {   # fail "Title" "Message"
    echo "::error title=$1::$2"
    exit 1
}

image_name() {
    echo "ghcr.io/${GITHUB_REPOSITORY,,}"
}

# 0 = the tag exists, 1 = it does not exist; any other answer of the registry stops the run (a hiccup must never be
# taken for "not published" – that could overwrite a published version).
image_exists() {
    local out rc
    out="$(docker buildx imagetools inspect "$1" 2>&1)" && return 0
    rc=$?
    if grep -qiE "not found|manifest unknown|404" <<<"$out"; then
        return 1
    fi
    fail "Registry not reachable" "Could not check $1 (exit $rc): $(head -c 300 <<<"$out")"
}

# 0 = release v$1 exists, 1 = it does not; other API errors stop the run
release_exists() {
    local out
    out="$(gh api "repos/$GITHUB_REPOSITORY/releases/tags/v$1" --jq .tag_name 2>&1)" && return 0
    if grep -q "HTTP 404" <<<"$out"; then
        return 1
    fi
    fail "GitHub API not reachable" "Could not check release v$1: $(head -c 300 <<<"$out")"
}

# Highest released version (by version number – not GitHub's "latest" flag, which marks the newest release)
highest_release() {
    local tags
    # Drafts and pre-releases have no tag on main yet – a prepared draft must not block patch day (3.5.3)
    tags="$(gh release list --limit 1000 --exclude-drafts --exclude-pre-releases --json tagName --jq '.[].tagName')" \
        || fail "GitHub API not reachable" "Could not list the releases."
    # Empty only when there really is no release yet – an unreadable list must never count as "first release"
    # (that would skip the downgrade check for :latest)
    [ -n "$tags" ] || return 0
    python3 tools/security_update.py highest <<<"$tags" \
        || fail "Release list unreadable" "No version number found among the releases: $(head -c 300 <<<"$tags")"
}

prepare_builder() {   # buildx builder – every platform is built on its own runner (no emulation)
    docker buildx create --name ci --driver docker-container --use >/dev/null
    docker buildx inspect --bootstrap >/dev/null
}

# Push the image just built and checked – the same builder, so every layer comes from its cache – WITHOUT a tag
# (only by digest), and write the digest to OUTFILE. The tags are set only when both platforms passed
# (merge_platforms). An untagged digest of a failed run is never pulled by anyone.
push_by_digest() {   # push_by_digest OUTFILE CONTEXT BUILD-ARGS… (the same --platform and --build-arg as the check build)
    local out="$1" ctx="$2" digest
    shift 2
    docker buildx build "$@" --metadata-file build-meta.json \
        --output "type=image,name=$(image_name),push-by-digest=true,name-canonical=true,push=true" "$ctx" \
        || fail "Publishing failed" "Could not push the checked image (see the log of this step)."
    digest="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' build-meta.json)" \
        || fail "Publishing failed" "No digest in the build result."
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Publishing failed" "Invalid digest: $digest"
    echo "$digest" > "$out"
    echo "Pushed $(image_name)@$digest"
}

# One multi-platform tag from the per-platform digests (files written by push_by_digest); checks that both platforms
# are in it.
merge_platforms() {   # merge_platforms DIGEST-DIR TAG… (full references, e.g. ghcr.io/x/y:1.2.3)
    local dir="$1" image refs=() d arch platforms
    shift
    image="$(image_name)"
    for arch in amd64 arm64; do
        [ -f "$dir/$arch" ] || fail "Platform missing" "No checked $arch image from this run."
        d="$(cat "$dir/$arch")"
        [[ "$d" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Platform missing" "Invalid $arch digest: $d"
        refs+=("$image@$d")
    done
    local tags=()
    for t in "$@"; do tags+=(-t "$t"); done
    docker buildx imagetools create "${tags[@]}" "${refs[@]}" || fail "Publishing failed" "Could not create $1."
    platforms="$(docker buildx imagetools inspect "$1" --format '{{json .Manifest}}' \
        | python3 -c 'import json, sys; print(" ".join(sorted({m["platform"]["architecture"] for m in json.load(sys.stdin)["manifests"] if m.get("platform", {}).get("os") == "linux"})))')" \
        || fail "Publishing failed" "Could not read back $1."
    [ "$platforms" = "amd64 arm64" ] || fail "Publishing failed" "$1 contains '$platforms' instead of amd64 and arm64."
}

# Tests in exactly the given image, with the given checkout mounted (the same code that is in the image)
test_in_image() {   # test_in_image IMAGE SRC_DIR
    local rc=0
    docker run --rm --user "$(id -u):$(id -g)" --entrypoint python -e CATALYTIX_DATA_DIR=/tmp/catalytix-test \
        -v "$2:/src" -w /src/tests "$1" -m unittest discover -q > test-output.txt 2>&1 || rc=$?
    cat test-output.txt
    if [ "$rc" != 0 ]; then
        tail -n 40 test-output.txt
        fail "Tests failed in the image" "See the log of this step – nothing is published."
    fi
    { echo "### Tests in the image"; echo '```'; tail -n 3 test-output.txt; echo '```'; } >> "$GITHUB_STEP_SUMMARY"
}

# Label of a published image (empty if it has none); registry errors stop the run
image_label() {   # image_label REF KEY
    local out
    out="$(docker buildx imagetools inspect "$1" --format '{{json .Image}}' 2>&1)" \
        || fail "Registry not reachable" "Could not read $1: $(head -c 300 <<<"$out")"
    python3 tools/security_update.py label "$2" <<<"$out" \
        || fail "Registry answer unreadable" "Could not read the labels of $1."
}

# 0 if :latest may be moved to VERSION: :latest does not exist yet, or its version is not higher. Guards against
# a downgrade when the build and the security update run close to each other (a release can lag behind the image).
latest_allows() {   # latest_allows VERSION
    local cur
    image_exists "$(image_name):latest" || return 0
    # image_label runs in a subshell: its "fail" ends only that – pass the error on and stop here (also when this
    # function is called in an "if", where set -e does not apply)
    cur="$(image_label "$(image_name):latest" org.opencontainers.image.version)" || { printf '%s\n' "$cur"; exit 1; }
    [ -n "$cur" ] || return 0
    [[ "$cur" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Registry answer unreadable" ":latest has the version label '$cur'."
    python3 tools/security_update.py is-highest "$1" "$cur"
}

docker_login() {   # needs TOKEN in the environment
    echo "$TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin >/dev/null \
        || fail "Login failed" "Could not log in to ghcr.io."
}

# Type check (mypy) in the pinned base image (ARG PYTHON_IMAGE – Python 3.13 like the finished image). Everything is
# installed with --require-hashes from the locks: pip (docker/pip.lock), the program's packages (requirements.txt)
# and mypy (tools/mypy.lock). The checkout is mounted read-only.
#   mypy.ini         strict modules – MUST pass, otherwise the run stops
#   mypy-report.ini  all modules – only listed in the step summary, never fails
run_mypy() {
    local image out rc
    image="$(sed -n 's/^ARG PYTHON_IMAGE=//p' Dockerfile)"
    [ -n "$image" ] || fail "Type check failed" "No ARG PYTHON_IMAGE in the Dockerfile."
    out="$(mktemp -d)"
    chmod 777 "$out"
    docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_NO_CACHE_DIR=1 \
        -v "$PWD:/src:ro" -v "$out:/out" -w /src --entrypoint sh "$image" -c '
            set -e
            python -m venv /tmp/venv
            . /tmp/venv/bin/activate
            pip install -q --require-hashes --no-deps -r docker/pip.lock
            pip install -q --require-hashes --no-deps --only-binary=:all: -r requirements.txt
            pip install -q --require-hashes --no-deps --only-binary=:all: -r tools/mypy.lock
            python -m mypy --version > /out/version.txt
            rc=0; python -m mypy --cache-dir /tmp/mypy-cache > /out/strict.txt 2>&1 || rc=$?
            echo "$rc" > /out/strict.rc
            python -m mypy --config-file mypy-report.ini --cache-dir /tmp/mypy-report > /out/report.txt 2>&1 || true
        ' || fail "Type check failed" "mypy could not be installed in $image – see the log of this step."
    rc="$(cat "$out/strict.rc")"
    cat "$out/strict.txt"
    {
        echo "### Type check ($(cat "$out/version.txt"))"
        echo "**Strict modules (mypy.ini):** $(tail -n 1 "$out/strict.txt")"
        echo
        echo "<details><summary>All modules (mypy-report.ini, for information only): $(tail -n 1 "$out/report.txt")</summary>"
        echo
        echo '```'
        grep ': error:' "$out/report.txt" | head -n 300 || true
        echo '```'
        echo "</details>"
    } >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
    if [ "$rc" != 0 ]; then
        grep ': error:' "$out/strict.txt" | head -n 50 | while IFS= read -r line; do
            file="${line%%:*}"; rest="${line#*:}"; lineno="${rest%%:*}"
            echo "::error file=$file,line=$lineno,title=mypy::${line#*error: }"
        done
        fail "Type check failed" "mypy found errors in the strictly checked modules (mypy.ini) – see the log of this step."
    fi
}

# Start the image the way a server does (entrypoint as root → setpriv → gunicorn as 1000:1000) and wait until the
# login page answers. Also checks what docker/slim.sh promises: no package manager, no Perl, CA certificates there.
start_in_image() {   # start_in_image IMAGE
    local name="catalytix-start-$$" ok="" uid out
    docker run -d --name "$name" -p 127.0.0.1:19300:9300 "$1" >/dev/null \
        || fail "Image does not start" "docker run failed for $1."
    for _ in $(seq 1 60); do
        if curl -fsS -o /dev/null http://127.0.0.1:19300/login 2>/dev/null; then ok=1; break; fi
        [ "$(docker inspect -f '{{.State.Running}}' "$name")" = true ] || break
        sleep 2
    done
    out="$(docker logs "$name" 2>&1 | tail -n 30)"
    uid="$(docker exec "$name" sh -c "awk '/^Uid:/ {print \$2}' /proc/1/status" 2>/dev/null || true)"
    if [ -z "$ok" ]; then
        docker rm -f "$name" >/dev/null 2>&1 || true
        echo "$out"
        fail "Image does not start" "The login page did not answer within 2 minutes – see the container log above."
    fi
    docker exec "$name" sh -c 'for c in apt apt-get perl tar passwd login mount; do command -v "$c" && exit 1; done; exit 0' \
        || { docker rm -f "$name" >/dev/null; fail "Image not slim" "Package manager or tools left in the image (docker/slim.sh)."; }
    docker exec "$name" python -c "import ssl; n = ssl.create_default_context(cafile=ssl.get_default_verify_paths().openssl_cafile).cert_store_stats()['x509_ca']; assert n > 50, n" \
        || { docker rm -f "$name" >/dev/null; fail "CA certificates missing" "Python finds no CA certificates in the image."; }
    docker rm -f "$name" >/dev/null
    [ "$uid" = 1000 ] || fail "Runs as the wrong user" "The app process runs as uid '$uid', expected 1000."
    { echo "### Start like on a server"; echo "Login page answers, app runs as uid 1000, no package manager in the image."; } \
        >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
}

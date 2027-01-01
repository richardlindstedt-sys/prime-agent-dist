#!/usr/bin/env bash
set -o pipefail

if [[ -t 2 && -z ${NO_COLOR:-} ]]; then
    green=$'\e[32m' red=$'\e[31m' yellow=$'\e[33m' bold=$'\e[1m' reset=$'\e[0m'
else
    green='' red='' yellow='' bold='' reset=''
fi
work=
spinner_pid=

fail() {
    printf '%s✗ %s%s\n' "$red" "$1" "$reset" >&2
    exit 1
}

ok() {
    printf '%s✓%s %s\n' "$green" "$reset" "$1" >&2
}

warn() {
    printf '%s!%s %s\n' "$yellow" "$reset" "$1" >&2
}

# Sleeps with bash builtins only: nothing ever writes to this private pipe.
pause() {
    read -r -t "$1" _ <> <(:) || :
}

# Shows the label, and behind it what the step last wrote into $work/progress.
spinner() {
    local frames=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏) i=0 line state=
    trap 'exit 0' TERM
    printf '\e[?25l' >&2
    while :; do
        # No whole line there? The step is just writing it, or it writes none.
        ! IFS= read -r line 2>/dev/null <"$work/progress" || state=": $line"
        # Cut off a line that is too long: \r cannot go back over a wrapped one.
        printf '\r\e[?7l%s %s%s\e[K\e[?7h' "${frames[i++ % ${#frames[@]}]}" "$1" "$state" >&2
        pause 0.1
    done
}

stop_spinner() {
    [[ -n $spinner_pid ]] || return 0
    kill "$spinner_pid" 2>/dev/null
    wait "$spinner_pid" 2>/dev/null
    spinner_pid=
    printf '\r\e[K\e[?7h\e[?25h' >&2
}

# Runs a non-interactive step behind a spinner and keeps its output in $work.
spin() {
    local label=$1 code
    shift
    : >"$work/progress"
    spinner "$label" &
    spinner_pid=$!
    ( "$@" ) </dev/null >"$work/out" 2>"$work/err"
    code=$?
    stop_spinner
    return "$code"
}

# Shows what the last step printed.
step_output() {
    local output
    for output in "$(<"$work/out")" "$(<"$work/err")"; do
        [[ -z $output ]] || printf '%s\n' "$output" >&2
    done
}

# Reports a failed step with its captured output and exits with its status.
step_failed() {
    printf '%s✗ %s%s\n' "$red" "$2" "$reset" >&2
    step_output
    exit "$1"
}

cleanup() {
    stop_spinner
    [[ -z $work ]] || "$python" -I -B -c 'import shutil, sys; shutil.rmtree(sys.argv[1])' "$work"
}

interrupted() {
    stop_spinner
    printf '\r\e[K%s✗ interrupted%s\n' "$red" "$reset" >&2
    exit "$1"
}

# Installs the packages that are its arguments.
install_packages() {
    case $manager in
        apt)
            # One broken extra repository must not stop the installation.
            "$sudo" -n "$package_manager" update || :
            "$sudo" -n env DEBIAN_FRONTEND=noninteractive "$package_manager" install -y "$@"
            ;;
        pacman) "$sudo" -n "$package_manager" -S --needed --noconfirm "$@" ;;
    esac
}

# Succeeds when there is a browser that programs can control; one in a snap is not.
# In Ubuntu, chromium-browser is only a script that starts the snap. browser.py of the
# skill ui-testing decides in the same way.
has_browser() {
    local name path head
    for name in google-chrome google-chrome-stable chromium chromium-browser; do
        path=$(type -P -- "$name") || continue
        [[ $path == */snap/bin/* || $path -ef /usr/bin/snap ]] && continue
        # Of a program that is no script, this reads only up to the first zero byte.
        head=
        IFS= read -r -d '' -n 4096 head 2>/dev/null <"$path"
        [[ $head == '#!'*/snap/bin/* ]] || return 0
    done
    return 1
}

# Fetches Google's package for Debian and Ubuntu and checks that it is one.
download_browser() {
    "$python" -I -B -c '
import http.client, shutil, sys
from urllib.request import HTTPRedirectHandler, build_opener


class HttpsOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise OSError("the download was redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


url, target = sys.argv[1:]
try:
    with build_opener(HttpsOnly).open(url, timeout=60) as source, open(target, "xb") as file:
        shutil.copyfileobj(source, file)
        if file.tell() != int(source.headers["Content-Length"] or file.tell()):
            raise OSError("the download is not complete")
except (OSError, ValueError, http.client.HTTPException) as error:
    sys.exit(f"{url}: {error}")
' "$browser_url" "$work/$browser.deb" || return
    [[ $(dpkg-deb --field "$work/$browser.deb" Package) == "$browser" ]] || {
        printf '%s is not the package %s\n' "$browser_url" "$browser" >&2
        return 1
    }
}

install_browser() {
    case $manager in
        apt)
            "$sudo" -n "$package_manager" update || :
            # The recommended packages of its libraries are about a hundred more.
            "$sudo" -n env DEBIAN_FRONTEND=noninteractive "$package_manager" install -y --no-install-recommends "$work/$browser.deb"
            ;;
        pacman) "$sudo" -n "$package_manager" -S --needed --noconfirm "$browser" ;;
    esac
}

# Lets the user run Docker, and starts it unless it already runs or starts on demand.
enable_docker() {
    "$sudo" -n usermod -aG docker "$user" || return
    if [[ -d /run/systemd/system ]]; then
        systemctl is-active --quiet docker.service docker.socket ||
            "$sudo" -n systemctl enable --now docker
    else
        # Some containers cannot start services; the closing hint covers that.
        "$sudo" -n service docker start || :
    fi
}

# Asks a question to which Enter means yes. Without an answer it is a no.
agreed() {
    local answer
    printf '%s [Y/n] ' "$1" >&2
    read -r answer || { answer=n; printf '\n' >&2; }
    case ${answer,,} in
        ''|y|yes) return 0 ;;
        *) return 1 ;;
    esac
}

# Succeeds when the user can reach Docker without sudo, now or after the next login.
docker_access() {
    [[ $uid == 0 || -n ${DOCKER_HOST:-} || -S ${XDG_RUNTIME_DIR:-/run/user/$uid}/docker.sock ]] ||
        [[ " $("$id_command" -nG "$user") " == *' docker '* ]]
}

# Succeeds when the login shell already adds ~/.local/bin once that directory exists.
login_adds_local_bin() {
    [[ ${SHELL##*/} == bash && ! -e $HOME/.bash_profile && ! -e $HOME/.bash_login ]] &&
        [[ -f $HOME/.profile && -r $HOME/.profile && $(<"$HOME/.profile") == *.local/bin* ]]
}

external_command() {
    local path directory name
    path=$(type -P -- "$1") || return 1
    [[ $path == /* ]] || return 1
    case $path/ in
        */./*|*/../*) return 1 ;;
    esac
    name=${path##*/}
    case $path in
        */*) directory=${path%/*} ;;
        *) directory=. ;;
    esac
    [[ -n $directory ]] || directory=/
    directory=$(CDPATH='' cd -P -- "$directory" && pwd -P) || return 1
    path=${directory%/}/$name
    [[ -f $path && -x $path ]] || return 1
    printf '%s\n' "$path"
}

offline=
offline_bundle=
if [[ $# -gt 0 ]]; then
    case $1 in
        --offline)
            offline=1
            shift
            if [[ $# -gt 0 ]]; then
                offline_bundle=$1
                shift
            fi
            ;;
        --offline=*)
            offline=1
            offline_bundle=${1#--offline=}
            shift
            ;;
        *) fail 'no arguments are supported except --offline [BUNDLE]' ;;
    esac
fi
[[ $# -eq 0 ]] || fail 'no arguments are supported except --offline [BUNDLE]'
[[ ! ${PRIME_AGENT_OFFLINE_BUNDLE+x} ]] || fail 'unset PRIME_AGENT_OFFLINE_BUNDLE; use setup.sh --offline [BUNDLE]'
[[ -z ${PRIME_AGENT_INTERNAL_DAEMON_SUPERVISOR_SOCKET:-} && -z ${PRIME_AGENT_INTERNAL_DAEMON_WORKER:-} ]] ||
    fail 'run setup from an independent terminal, not from a Prime Agent session'
[[ -t 0 && -t 2 ]] || fail 'run from an independent terminal with terminal stdin and stderr'
while [[ ${HOME:-} != / && ${HOME:-} == */ ]]; do HOME=${HOME%/}; done
export HOME
[[ ${HOME:-} == /* && $HOME != / && -d $HOME && $HOME != *:* && $HOME != *$'\n'* ]] ||
    fail 'HOME must be an absolute non-root directory without a colon or newline'
[[ ! ${RLM_GLOBAL_HARNESS_STATE_DIR+x} && ! ${PI_PACKAGE_DIR+x} ]] || fail 'unset RLM_GLOBAL_HARNESS_STATE_DIR and PI_PACKAGE_DIR'
[[ -z ${RLM_HARNESS_STATE_DIR:-} && -z ${RLM_SESSION_DIR:-} ]] || fail 'RLM_HARNESS_STATE_DIR and RLM_SESSION_DIR must be unset or empty'
[[ -z ${PRIME_AGENT_CODING_AGENT_DIR:-} || $PRIME_AGENT_CODING_AGENT_DIR == "$HOME/.prime/agent" ]] || fail 'PRIME_AGENT_CODING_AGENT_DIR must be unset, empty, or the default agent directory'

original_path=${PATH-}
case :$original_path: in
    *:"$HOME/.local/bin":*) ;;
    *) PATH=${PATH:+$PATH:}$HOME/.local/bin; export PATH ;;
esac

id_command=$(external_command id) || fail 'id is required'
python=$(external_command python3) || fail 'python3 is required'
if type -P -- prime-agent >/dev/null; then
    existing_prime=$(external_command prime-agent) || fail 'existing prime-agent on PATH must be an absolute path without dot components'
    [[ $existing_prime != *$'\n'* ]] || fail 'existing prime-agent path must not contain a newline'
fi
if type -P -- uv >/dev/null; then
    external_command uv >/dev/null || fail 'existing uv on PATH must be an absolute path without dot components'
fi
uid=$("$id_command" -u) || fail 'cannot determine the current user ID'
[[ $uid =~ ^[0-9]+$ ]] || fail 'id -u must return a numeric user ID'
tmpdir=${TMPDIR:-/tmp}
[[ $tmpdir == /* ]] || fail 'TMPDIR must be absolute when set'
case $tmpdir/ in
    */./*|*/../*) fail 'TMPDIR must not contain dot components' ;;
esac
while [[ $tmpdir != / && $tmpdir == */ ]]; do tmpdir=${tmpdir%/}; done
socket=${tmpdir%/}/prime-agent-rust-$uid/daemon.sock
[[ -z ${PRIME_AGENT_DAEMON_SOCKET:-} || $PRIME_AGENT_DAEMON_SOCKET == "$socket" ]] || fail 'PRIME_AGENT_DAEMON_SOCKET must be unset, empty, or the default socket path'

case ${BASH_SOURCE[0]} in
    */*) root=${BASH_SOURCE[0]%/*} ;;
    *) root=. ;;
esac
[[ -n $root ]] || root=/
root=$(CDPATH='' cd -P -- "$root" && pwd -P) || fail 'cannot locate the installer'
[[ -f $root/installer.py && -r $root/installer.py && -f $root/cleanup.py && -r $root/cleanup.py && -d $root/setup_lib && -d $root/serena && -d $root/web && -d $root/payload/files && -d $root/payload/harness && -r $root/payload/manifest.json ]] || fail 'installer files are missing'
if [[ -z $offline && -d $root/offline ]]; then
    offline=1
    offline_bundle=$root/offline
fi
if [[ -n $offline ]]; then
    [[ -n $offline_bundle ]] || offline_bundle=$root/offline
    [[ -d $offline_bundle ]] || fail "offline bundle directory is missing: $offline_bundle"
    offline_bundle=$(CDPATH='' cd -P -- "$offline_bundle" && pwd -P) || fail "cannot resolve offline bundle: $offline_bundle"
    [[ $offline_bundle != *$'\n'* ]] || fail 'offline bundle path must not contain a newline'
    [[ -f $offline_bundle/manifest.json && -r $offline_bundle/manifest.json ]] ||
        fail "offline bundle manifest is missing: $offline_bundle/manifest.json"
    export PRIME_AGENT_OFFLINE_BUNDLE=$offline_bundle
    printf 'Offline bundle: %s\n' "$offline_bundle" >&2
fi
"$python" -I -B -c 'import json, sys; sys.exit(0 if sys.implementation.name == "cpython" and sys.version_info >= (3, 11) and sys.platform.startswith("linux") else 1)' || fail 'Linux and CPython 3.11 or later are required'

trap cleanup EXIT
trap 'interrupted 130' INT
trap 'interrupted 143' TERM
work=$("$python" -I -B -c 'import sys, tempfile; print(tempfile.mkdtemp(prefix="prime-agent-setup-", dir=sys.argv[1]))' "$tmpdir") ||
    fail 'cannot create a private temporary directory'

printf '%sPrime Agent setup%s\n' "$bold" "$reset" >&2

missing=() packages=() docker='' browser='' login_for='' hints=()
docker_risk='Programs you run can then control this computer as root.'
user=$("$id_command" -un) || user=$uid
type -P -- gh >/dev/null || missing+=(gh)
# The agent reads PDF documentation with pdftotext.
type -P -- pdftotext >/dev/null || missing+=(pdftotext)
# It runs and tests terminal programs in tmux.
type -P -- tmux >/dev/null || missing+=(tmux)
if ! type -P -- docker >/dev/null; then
    missing+=(docker)
elif ! docker_access && getent group docker >/dev/null 2>&1; then
    docker_hint="To let prime-agent use Docker later, run: sudo usermod -aG docker $user"
    if [[ -n $offline ]]; then
        hints+=("$docker_hint")
    else
        printf 'Docker is installed, but your account cannot use it. Setup can add you to the docker group.\n%s\n' "$docker_risk" >&2
        if agreed 'Let prime-agent use Docker?'; then docker=access; else hints+=("$docker_hint"); fi
    fi
fi
if [[ -n $offline ]]; then
    manager=
elif package_manager=$(external_command apt-get); then
    manager=apt
elif package_manager=$(external_command pacman); then
    manager=pacman
else
    manager=
fi
for tool in "${missing[@]}"; do
    case $manager:$tool in
        apt:gh) packages+=(gh) ;;
        apt:pdftotext) packages+=(poppler-utils) ;;
        apt:docker) packages+=(docker.io) docker=install ;;
        pacman:gh) packages+=(github-cli) ;;
        pacman:pdftotext) packages+=(poppler) ;;
        pacman:docker) packages+=(docker) docker=install ;;
        apt:tmux|pacman:tmux) packages+=(tmux) ;;
        *) warn "$tool is not installed; install it yourself" ;;
    esac
done
# Ubuntu has a package of uv since 26.10. The bootstrap below downloads uv when it is still missing.
uv=
if ! type -P -- uv >/dev/null; then
    case $manager in
        apt) [[ -z $(apt-cache madison uv 2>/dev/null) ]] || uv=uv ;;
        pacman) uv=uv ;;
    esac
fi
if [[ -z $offline ]] && ! has_browser; then
    browser_hint='To let prime-agent test web pages in a browser later, '
    case $manager in
        apt)
            browser=google-chrome-stable
            browser_url=https://dl.google.com/linux/direct/${browser}_current_$(dpkg --print-architecture).deb
            browser_hint+="run: curl -fLO $browser_url && sudo apt install ./${browser_url##*/}"
            browser_is="Google Chrome from Google's own package (about 460 MB) and adds Google's package source, so that apt updates it"
            ;;
        pacman)
            browser=chromium
            browser_hint+='run: sudo pacman -S chromium'
            browser_is='the package chromium (about 450 MB)'
            ;;
        *) hints+=("${browser_hint}install Google Chrome or Chromium.") ;;
    esac
    if [[ -n $browser ]] && ! type -P -- sudo >/dev/null; then
        browser=; hints+=("$browser_hint")
    elif [[ -n $browser ]]; then
        printf 'Prime Agent needs a browser to test web pages. If you agree, setup installs %s.\n' "$browser_is" >&2
        agreed 'Let prime-agent test web pages in a browser?' || { browser=; hints+=("$browser_hint"); }
    fi
fi
# Before sudo: when the download fails, the browser is no reason to ask for a password.
if [[ -z $offline && -n $browser && $manager == apt ]] && type -P -- sudo >/dev/null &&
    ! spin 'Downloading Google Chrome' download_browser; then
    warn 'Google Chrome was not downloaded; Prime Agent works without it'
    step_output
    browser=
    hints+=("$browser_hint")
fi
if [[ -z $offline ]] && [[ -n $docker || -n $browser || -n $uv || ${#packages[@]} != 0 ]]; then
    if ! sudo=$(external_command sudo); then
        problem='sudo is not available'
    else
        needed=(${uv:+"$uv"} "${packages[@]}" ${browser:+"$browser"})
        (( ${#needed[@]} == 0 )) || printf 'Installing %s needs sudo.\n' "${needed[*]}" >&2
        [[ $docker != install ]] ||
            printf 'Setup adds %s to the docker group so prime-agent can use Docker. %s\n' "$user" "$docker_risk" >&2
        if "$sudo" -v; then problem=; else problem='sudo failed'; fi
    fi
    if [[ -n $problem ]]; then
        (( ${#packages[@]} == 0 )) || warn "$problem; install ${packages[*]} yourself"
        [[ -z $uv ]] || warn "$problem; uv goes into ~/.local/bin instead"
        [[ $docker != access ]] || { warn "$problem; Docker access is unchanged"; hints+=("$docker_hint"); }
        [[ -z $browser ]] || { warn "$problem; no browser was installed"; hints+=("$browser_hint"); }
    else
        # On its own, because the others have no second source, and first: a long download
        # of them can outlast the password.
        if [[ -n $uv ]]; then
            if spin 'Installing uv' install_packages "$uv"; then
                ok 'Installed uv'
            else
                warn 'Installing uv failed; uv goes into ~/.local/bin instead'
                step_output
            fi
        fi
        if (( ${#packages[@]} )); then
            if spin "Installing ${packages[*]}" install_packages "${packages[@]}"; then
                ok "Installed ${packages[*]}"
            else
                warn "Installing ${packages[*]} failed; install them yourself, then run setup again"
                step_output
                [[ $docker != install ]] || docker=
            fi
        fi
        if [[ -n $docker ]]; then
            if spin 'Setting up Docker' enable_docker; then
                ok 'Docker set up'
                login_for=docker
                [[ -d /run/systemd/system ]] ||
                    hints+=('Docker does not start by itself without systemd. After a restart, run: sudo service docker start')
            else
                warn "Docker is not fully set up: $(<"$work/err")"
            fi
        fi
        if [[ -n $browser ]]; then
            if spin "Installing $browser" install_browser; then
                ok "Installed $browser"
            else
                warn "Installing $browser failed; Prime Agent works without it"
                step_output
                hints+=("$browser_hint")
            fi
        fi
    fi
fi
spin 'Preparing Prime Agent and uv' "$python" -I -B "$root/installer.py" bootstrap --home "$HOME" ||
    step_failed $? 'Prime Agent and uv setup failed'
prime_agent=$(<"$work/out")
[[ $prime_agent == /* && $prime_agent != *$'\n'* ]] || fail 'bootstrap did not return an absolute executable path'
trusted_binary=$("$python" -I -B "$root/installer.py" resolve-native) || fail 'cannot verify the selected Prime Agent executable'
"$python" -I -B -c '
import os, sys
try:
    same = os.path.samefile(sys.argv[1], sys.argv[2])
except OSError:
    same = False
sys.exit(0 if same else 1)
' "$prime_agent" "$trusted_binary" || fail 'bootstrap executable does not match the trusted PATH executable'

if [[ $prime_agent == "$HOME/.local/share/prime-agent/prime-agent" || $prime_agent == "$HOME/.local/bin/prime-agent" ]]; then
    case :$original_path: in
        *:"$HOME/.local/bin":*) ;;
        *)
            if login_adds_local_bin; then
                login_for="prime-agent${login_for:+ and $login_for}"
            else
                hints+=("To run prime-agent in new terminals, add $HOME/.local/bin to PATH in your shell's startup file.")
            fi
            ;;
    esac
fi

export PRIME_AGENT_CODING_AGENT_DIR="$HOME/.prime/agent"
export PRIME_AGENT_DAEMON_SOCKET="$socket"
if ! "$prime_agent" --version | "$python" -I -B -c 'import sys; data = sys.stdin.buffer.read(); sys.exit(0 if data in (b"0.10.10", b"0.10.10\n", b"prime-agent 0.10.10", b"prime-agent 0.10.10\n") else 1)'; then
    fail 'prime-agent version check failed; expected 0.10.10'
fi
ok 'Prime Agent and uv ready'

# Prints "running" when Prime Agent status lists anything and "stopped" when it is empty.
daemon_state() {
    "$prime_agent" status --json | "$python" -I -B -c '
import json, sys
try:
    value = json.load(sys.stdin)
except (ValueError, UnicodeError):
    value = None
if type(value) is not list:
    sys.exit("prime-agent status --json did not return a JSON array")
print("running" if value else "stopped")
'
}

stop_prime_agent() {
    local attempt state
    "$prime_agent" shutdown --force || return
    # The supervisor can remove its socket file just after shutdown returns.
    for attempt in 1 2 3 4 5; do
        state=$(daemon_state) || return
        [[ $state == stopped ]] && return 0
        (( attempt < 5 )) && pause 1
    done
    printf 'Prime Agent status is still not empty; inspect it with "prime-agent status".\n' >&2
    return 1
}

check_changes() {
    "$python" -I -B "$root/installer.py" prepare-home --home "$HOME" &&
        "$python" -I -B "$root/installer.py" preview --home "$HOME"
}

spin 'Checking Prime Agent' daemon_state || step_failed $? 'Could not check whether Prime Agent is running'
if [[ $(<"$work/out") == running ]]; then
    printf '%s!%s Prime Agent is running. Setup will force-stop it: all sessions and active work are interrupted, and interrupted turns will not resume.\n' "$yellow" "$reset" >&2
    printf 'Continue? [y/N] ' >&2
    read -r answer || { answer=; printf '\n' >&2; }
    case ${answer,,} in
        y|yes) ;;
        *) fail 'cancelled before installation; Prime Agent is still running' ;;
    esac
    spin 'Stopping Prime Agent' stop_prime_agent || step_failed $? 'Could not stop Prime Agent'
    ok 'Prime Agent stopped'
else
    ok 'Prime Agent not running'
fi

spin 'Checking changes' check_changes || step_failed $? 'Could not check changes'
summary=$("$python" -I -B -c '
import json, sys
try:
    preview = json.load(sys.stdin)
    counts = (
        (sum(row["status"] != "unchanged" for row in [*preview["files"], preview["cleanup_command"]]), "file", "files"),
        (sum(row["status"] != "unchanged" for row in preview["settings"]), "setting", "settings"),
        (sum(row["status"] != "unchanged" for row in preview["harness_entries"]), "harness entry", "harness entries"),
    )
    retired = preview.get("retired", [])
    removed = sum(row["status"] == "remove" for row in retired)
    kept = [row.get("path") or row["id"] for row in retired if row["status"] != "remove"]
    own_rules = preview.get("own_rules")
except (ValueError, UnicodeError, LookupError, TypeError):
    sys.exit()
print(", ".join(f"{count} {one if count == 1 else many}" for count, one, many in counts if count) or "up to date")
print(removed or "")
print(", ".join(kept))
print(own_rules or "")
' <"$work/out")
{ read -r summary; read -r removed; read -r kept; read -r own_rules; } <<<"$summary"
ok "Checked changes${summary:+: $summary}"
spin 'Installing' "$python" -I -B "$root/installer.py" install --home "$HOME" ||
    step_failed $? 'Installation failed; files may be partly changed'
if [[ -n $offline ]]; then
    if spin 'Preparing Prime Agent kernel (offline)' "$python" -I -B "$root/installer.py" kernel --home "$HOME"; then
        ok 'Prime Agent kernel ready (offline)'
    else
        step_output
        warn 'Prime Agent kernel was not prepared; the first session needs network to install it. Check the offline bundle, then run setup again to retry'
        hints+=("Without network, the Prime Agent kernel needs the bundled Python and wheels; check the bundle and run setup again.")
    fi
fi
ok "Installed${summary:+: $summary}"
[[ -z $own_rules ]] || ok "Moved your own AGENTS.md to $own_rules; Prime Agent reads it there too"
[[ -z $removed ]] || ok "Removed $removed unchanged leftovers of older versions"
[[ -z $kept ]] || warn "Kept from an older version because it was changed: $kept"
# Prime Agent works without Serena, so a failure here does not stop setup. Each
# language server that failed is a warning of its own; its language is left out.
if spin 'Installing Serena (code navigation, up to about 450 MB once)' "$python" -I -B "$root/installer.py" serena --home "$HOME"; then
    ok 'Serena ready (code navigation)'
    while IFS= read -r line; do warn "$line"; done <"$work/err"
else
    warn 'Serena (code navigation) was not installed; Prime Agent works without it. Run setup again to retry'
    step_output
fi
# The same holds for web search; a browser that lacks system libraries is a warning too.
if spin 'Installing web search (about 750 MB once)' "$python" -I -B "$root/installer.py" web --home "$HOME"; then
    ok 'Web search ready (search, web pages and a browser)'
    [[ ! -s $work/err ]] || warn "$(<"$work/err")"
else
    warn 'Web search was not installed; Prime Agent works without it. Run setup again to retry'
    step_output
fi
# Without a browser there is nothing to do yet: Prime Agent offers it when it needs one.
# Offline, the web step may have installed the bundled Chromium that browser.py finds.
if has_browser || [[ -n $offline ]]; then
    if spin 'Installing agent-browser (web page tests)' "$python" -I -B "$HOME/.prime/agent/skills/ui-testing/browser.py" install; then
        ok 'agent-browser ready (web page tests)'
    else
        warn 'agent-browser (web page tests) was not installed; Prime Agent works without it. Run setup again to retry'
        step_output
    fi
fi
spin 'Cleaning old histories' "$python" -I -B "$HOME/.local/bin/prime-agent-clean" --yes --agent-dir "$HOME/.prime/agent" --prime-agent "$prime_agent" --progress "$work/progress" && cleaned=1 || cleaned=
cleaner_output=$(<"$work/out")
removed_pattern='(^|; )deleted: ([0-9]+);( freed: ([0-9.]+ MB);)?'
if [[ -z $cleaned ]]; then
    warn 'Old histories were not fully cleaned; the installation itself is complete'
    step_output
elif [[ $cleaner_output =~ $removed_pattern ]]; then
    ok "Old histories cleaned: ${BASH_REMATCH[2]} removed${BASH_REMATCH[4]:+, ${BASH_REMATCH[4]} freed}"
    while IFS= read -r line; do
        [[ $line != 'Deleted '* ]] || printf '  %s\n' "$line" >&2
    done <<<"$cleaner_output"
else
    ok 'Old histories cleaned'
fi
printf '%s%sDone%s\n' "$green" "$bold" "$reset" >&2
[[ -z $login_for ]] || printf 'To use %s, log out and back in (on WSL, open a new terminal).\n' "$login_for" >&2
(( ${#hints[@]} == 0 )) || printf '%s\n' "${hints[@]}" >&2
printf 'Next: go to a project folder and run prime-agent. At the first start it helps you to log in.\n' >&2

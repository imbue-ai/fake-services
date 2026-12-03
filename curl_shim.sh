#!/bin/bash
# A curl that sends requests for the faked hosts to the fakes. A program whose HTTP client is a curl it
# is told of (latchkey's gateway reads `LATCHKEY_CURL`) is pointed at this file; it runs this for
# every request, and the request reaches the fake or the real host as the routes say.
#
# Two files beside this script say what it does, both read on every request:
#   curl_router   one line, the path of the curl the program would have run itself
#   curl_routes   one faked host a line, as `<shell pattern> <port>`; absent when nothing is faked
# A request for a faked host is pointed at the fake's loopback port, with the host it was for in an
# `X-Forwarded-Host` header, which is how the launcher tells a service's API hosts from its others.
# Every other argument and every other URL is passed on untouched, and with no routes file this
# script is the router under another name. Either way the request is made by the named curl.
#
# A host is matched whatever its case, over http or https, with or without its default port. The
# value of an option that takes one (a body, a header) is never read as a URL.
#
# latchkey 3.28 and later hand curl its arguments in a config file instead, as `[-q] --config
# /dev/fd/3`. Such an invocation is routed the same way: the file's `url` line is rewritten, the header
# added, and the named curl is given the new file as its descriptor 3.
set -euo pipefail

here="$(dirname "$0")"
router=""
if [ -r "$here/curl_router" ]; then
  read -r router < "$here/curl_router" || true
fi
# A box whose app has no router runs the system curl, and so does this.
if [ -z "$router" ] || [ ! -x "$router" ]; then
  router="curl"
fi
routes="$here/curl_routes"
if [ ! -r "$routes" ]; then
  exec "$router" "$@"
fi

patterns=()
ports=()
while read -r pattern port; do
  if [ -n "$pattern" ] && [ -n "$port" ]; then
    patterns+=("$pattern")
    ports+=("$port")
  fi
done < "$routes"

forwarded_host=""
# Sets `routed` to the URL `$1` is sent to, and `forwarded_host` when that is a fake.
route() {
  routed="$1"
  local lowered rest authority host index
  lowered="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  if [[ "$lowered" == https://* || "$lowered" == http://* ]]; then
    rest="${1#*://}"
    authority="${rest%%[/?#]*}"
    host="$(printf '%s' "$authority" | tr '[:upper:]' '[:lower:]')"
    if [[ "$lowered" == https://* ]]; then
      host="${host%:443}"
    else
      host="${host%:80}"
    fi
    for index in "${!patterns[@]}"; do
      # Unquoted on purpose: the entry is a pattern.
      # shellcheck disable=SC2053
      if [[ "$host" == ${patterns[$index]} ]]; then
        routed="http://127.0.0.1:${ports[$index]}${rest#"$authority"}"
        forwarded_host="$host"
        break
      fi
    done
  fi
}

leading=()
if [[ $# -ge 1 && ( "$1" == -q || "$1" == --disable ) ]]; then
  leading=("$1")
fi
config_at=$((${#leading[@]} + 1))
if [[ $# -eq $((config_at + 1)) && ( "${!config_at}" == --config || "${!config_at}" == -K ) ]]; then
  file_at=$((config_at + 1))
  # latchkey quotes every value and escapes `"` and `\` in it; a URL holding either is refused rather
  # than guessed at, since a request that missed its fake would reach the real host.
  url_line='^url = "([^"\\]*)"$'
  config=""
  while IFS= read -r line || [ -n "$line" ]; do
    if [[ "$line" == "url "* || "$line" == "url="* ]]; then
      if [[ ! "$line" =~ $url_line ]]; then
        echo "curl_shim.sh: cannot read the URL in the config line: $line" >&2
        exit 2
      fi
      route "${BASH_REMATCH[1]}"
      line="url = \"$routed\""
    fi
    config+="$line"$'\n'
  done < "${!file_at}"
  if [ -n "$forwarded_host" ]; then
    config+="--header \"X-Forwarded-Host: $forwarded_host\""$'\n'
  fi
  # A here-string ends in a newline of its own.
  exec "$router" ${leading[@]+"${leading[@]}"} --config /dev/fd/3 3<<<"${config%$'\n'}"
fi

args=()
is_option_value=""
for arg in "$@"; do
  if [ -n "$is_option_value" ]; then
    is_option_value=""
  elif [[ "$arg" == -d || "$arg" == --data || "$arg" == --data-* || "$arg" == -H || "$arg" == --header \
    || "$arg" == -F || "$arg" == --form || "$arg" == --form-string || "$arg" == -e || "$arg" == --referer \
    || "$arg" == -A || "$arg" == --user-agent || "$arg" == -b || "$arg" == --cookie || "$arg" == --json ]]; then
    is_option_value="yes"
  else
    route "$arg"
    arg="$routed"
  fi
  args+=("$arg")
done
if [ -n "$forwarded_host" ]; then
  args+=(-H "X-Forwarded-Host: $forwarded_host")
fi
exec "$router" "${args[@]}"

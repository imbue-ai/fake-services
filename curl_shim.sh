#!/bin/bash
# The curl a box's latchkey gateway runs: the harness names this file to the Minds app as the
# gateway's curl before the app starts, on every trial, because the app is started before the trial's
# task is known. The gateway runs it for every request it proxies, after it has checked the permission
# and injected the credential against the real URL.
#
# Two files beside this script say what it does, both read on every request:
#   curl_router   one line, the path of the curl router the app would have run itself
#   curl_routes   one faked host a line, as `<shell pattern> <port>`; absent on a trial that fakes
#                 nothing
# A request for a faked host is pointed at the fake's loopback port, with the host it was for in a
# header. Every other argument and every other URL is passed on untouched, and with no routes file
# this script is the router under another name. Either way the request is made by the app's router.
#
# A host is matched whatever its case, over http or https, with or without its default port. The
# value of an option that takes one (a body, a header) is never read as a URL.
#
# Latchkey keeps a request's arguments off the command line where it can: it writes them to a curl
# config file and runs `curl --config /dev/fd/3`. The URL is then a line of that file, so the file
# named with --config is read the same way and handed on rewritten.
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
routed=""
# Leaves in `routed` what to request in place of $1: the fake's own URL when $1 is a URL for a faked
# host, whose name is then left in `forwarded_host`, and $1 itself otherwise.
route_url() {
  routed="$1"
  local lowered rest authority host index
  lowered="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  if [[ "$lowered" != https://* && "$lowered" != http://* ]]; then
    return 0
  fi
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
      return 0
    fi
  done
}

# Opens on descriptor 3 a copy of the curl config file $1 with its URLs routed. A config file holds
# an option a line, its value quoted and escaped onto that line, so a URL is rewritten in place with
# the rest of its line kept as written. The copy carries the request's credentials, so like
# latchkey's it has no name by the time it has any content.
route_config_file() {
  local line prefix value content="" copy
  while IFS= read -r line || [ -n "$line" ]; do
    for prefix in 'url = "' '--url "'; do
      if [[ "$line" == "$prefix"*'"' ]]; then
        value="${line#"$prefix"}"
        route_url "${value%\"}"
        line="$prefix$routed\""
      fi
    done
    content+="$line"$'\n'
  done < "$1"
  copy="$(mktemp)"
  exec 4> "$copy"
  exec 3< "$copy"
  rm -f "$copy"
  printf '%s' "$content" >&4
  exec 4>&-
}

args=()
is_option_value=""
is_config_path=""
for arg in "$@"; do
  if [ -n "$is_option_value" ]; then
    is_option_value=""
  elif [ -n "$is_config_path" ]; then
    is_config_path=""
    route_config_file "$arg"
    arg="/dev/fd/3"
  elif [[ "$arg" == -d || "$arg" == --data || "$arg" == --data-* || "$arg" == -H || "$arg" == --header \
    || "$arg" == -F || "$arg" == --form || "$arg" == --form-string || "$arg" == -e || "$arg" == --referer \
    || "$arg" == -A || "$arg" == --user-agent || "$arg" == -b || "$arg" == --cookie || "$arg" == --json ]]; then
    is_option_value="yes"
  elif [[ "$arg" == -K || "$arg" == --config ]]; then
    is_config_path="yes"
  else
    route_url "$arg"
    arg="$routed"
  fi
  args+=("$arg")
done
if [ -n "$forwarded_host" ]; then
  args+=(-H "X-Forwarded-Host: $forwarded_host")
fi
exec "$router" "${args[@]}"

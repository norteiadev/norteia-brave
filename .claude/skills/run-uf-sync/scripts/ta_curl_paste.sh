#!/usr/bin/env bash
# Save the TA cURL in the clipboard and, for the paginação one, inject it (canary included).
#   Chrome (CAPTCHA solved) > DevTools > Network > Doc > the listing page load > Copy as cURL (bash), then:
#   ta_curl_paste.sh paginacao   # a UF's Attractions-g…-Activities page → saved + injected
#   ta_curl_paste.sh brazil      # the Brazil page (g294280) → saved only (fallback)
# Since 02/12/2026 the listing makes no graphql/ids call in the browser; only the cookies matter.
# Never prints the cURL (it carries live cookies).
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
kind="${1:?usage: ta_curl_paste.sh paginacao|brazil}"
case "$kind" in paginacao|brazil) ;; *) echo "usage: ta_curl_paste.sh paginacao|brazil"; exit 1;; esac
c=$(pbpaste)
[[ $c == curl* && $c == *tripadvisor.com* && $c == *datadome=* ]] || { echo "clipboard is not a TA cURL with a datadome cookie"; exit 1; }
[[ $kind != paginacao || $c =~ Attractions-g[0-9]+-Activities ]] || { echo "not an Attractions-g…-Activities listing page: copy that page's document request"; exit 1; }
out="scripts/single_attraction/ta_${kind}.curl"
(umask 077; printf '%s\n' "$c" > "$out")
echo "saved $out"
[ "$kind" = paginacao ] || exit 0
set -a; . ./.env; set +a
.venv/bin/python scripts/ta_bootstrap.py --curl "$out" --endpoint http://localhost:8000 2>&1 | grep -v '^Parsed'

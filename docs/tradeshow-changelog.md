# Tradeshow release history

## 0.1.4

- Keep login redirects on the HTTPS origin already open in the browser. The Umbrel package keeps its internal canonical Auth.js URL but no longer sends the browser from a reachable Tailnet address to an unresolvable `.local` hostname. The remote origin still needs working HTTPS and network access.

## 0.1.3

- Reapplied the 0.1.2 fixes on top of the published 0.1.1 release. The 0.1.2 tag remains unchanged and is superseded by 0.1.3.
- Fixed a closed same-day round trip carrying unknown cost basis into a later holding. Intraday order is not inferred.
- Accepts Meitav movements workbooks that omit the tax-estimate column, while rejecting trades with invalid execution prices or inconsistent cash direction.
- Sorts parsed import review rows oldest first, preserving same-day source order and submission order.

## 0.1.1

- Added support for the Meitav XLSX movements export, including security IDs embedded in the security-name cell and supported ILS cash movements.

## 0.1.0

- Added import history, stored original reports and per-row duplicate previews.
- Moved account and portfolio routing into import review and added controls for safely removing imported files.
- Refined mobile import layouts and created a Default portfolio for users who need one.

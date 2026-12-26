# Private reports and operational recovery

All reporting is private. There is no automatic publication or credential
discovery. Use Operations → Collection health for the latest receipt, last
success, stale indicator, endpoint codes, attempts, timing and upcoming action.
A successful provider-limited receipt describes a known cap. Failed batches retain
incomplete status even when some evidence was saved. After three attempts without
progress, investigate the failed endpoint. Repair authorization, identity or
provider configuration before retrying. The POST controls are staff-only, signed,
CSRF-protected, audited and expire after 30 minutes. Pause does not delete evidence.
Retry keeps pending IDs except when an invalid cursor requires discovery to start
again. Backfill requests 1–31 calendar days of saved reporting evidence. Rebuild
requests the current snapshot and portfolio. Both run during the next refresh
sweep or finite cron. The optional reporting task recomputes recent days hourly.
Rebuild older corrections explicitly with the date-filtered command in the
[rollout instructions](dashboard-rollout.md).

## Account and file workflow

Use an approved operator shell and pre-verified account ownership. Never guess
an account from a name, title, ISRC, ad text or profile mention. The following
commands use placeholders. The provider argument is ga4 or meta-ads. Account IDs
are numeric, without a prefix. Supply the reporting property's or ad account's
actual IANA timezone. Dry runs omit --apply. Registration creates a disabled
private_report job and binds a unique provider account to one customer.

```sh
python manage.py private_report register --artist UUID --provider ga4 --account PROPERTY_ID --zone IANA_ZONE --apply
python manage.py private_report register --artist UUID --provider meta-ads --account ACCOUNT_ID --zone IANA_ZONE --apply
python manage.py private_report file --artist UUID --provider ga4 --account PROPERTY_ID --file /private/report.json
python manage.py private_report file --artist UUID --provider ga4 --account PROPERTY_ID --file /private/report.json --apply
python manage.py private_report map --artist UUID --provider meta-ads --account ACCOUNT_ID --ad AD_ID --fanlink FANLINK_UUID --creative CREATIVE_ID --post PLATFORM_OBJECT_UUID --utm-campaign TAG --apply
```

Only map an ad after verifying its exact fanlink, creative and post. The last
three metadata flags are optional. A post requires an existing video/post
observation for that artist. Unassigned ads create staff review issues. Unmapped
spend is withheld. Reassignments are explicit audited operator decisions.
Optional --asset UUID associates an existing private granted asset with an
identical SHA-256 using ReportImport. Without it, only derived aggregates, the
file digest and the import receipt are stored. Raw files stay outside Git.

The offline JSON envelope is an application interchange format, not a promise
that a provider export already has these fields. It requires provider, account
(string), timezone, from and through (inclusive YYYY-MM-DD), and rows (array).
The limit is 32 MiB and 93 days. Synthetic examples are in analytics/tests.py.

* GA4 accepts event rows with hostName, pagePath, eventName, date and a stable
  pseudonymous visitor key for this file, or separate window totals with
  hostName, pagePath, eventName, from, through and totalUsers. Never mix modes
  or submit names, email addresses, tokens or raw identifiers. Visitor keys are
  used in memory only. The denominator counts distinct page_view visitors on
  the exact approved host and [fanlink URL path](operations.md#website-fanlinks),
  including any trailing slash. Both the live filter and offline importer use
  this address. New evidence records the path observed at import. Older reports
  used `/stream/{catalog-slug}`. A later edit leaves historical evidence intact.
  The numerator intersects those visitors
  with distinct streaming_service_click users on that page in that same window.
  A zero or absent denominator is unavailable. Event totals are explicitly
  estimated. Never sum daily unique counts for a period. Supply a dedicated
  whole-window export for a period outside the rolling import windows.
  stream_click, artist_profile_click, fanlink_play and free_download_click are
  separate. A click does not verify a stream.
* Meta Ads accepts ad-level, single-day Insights rows with account_id,
  campaign_id, ad_id, account_currency, date_start, date_stop, impressions,
  clicks and spend. Dates and account must agree with the envelope. Counts
  stay separate from GA4, currency is never converted and campaigns are grouped
  per account, day and currency. The release view labels platform correlation.
  Day 1 is the release date. A missing precise date, gap, counter reset or
  incomplete period prevents the affected comparison. A release with unknown
  baseline data has no fabricated baseline.

For optional authorized pulls the analytics worker needs REPORT_INGEST_ENABLED
and an individually enabled account. Use GA4_READ_TOKEN with analytics.readonly,
or META_ADS_READ_TOKEN with ads_read and META_GRAPH_VERSION set to the app's
approved Graph version. Never put tokens in CLI arguments, reports or task
messages. Supply/rotate them through Railway. No OAuth login or automatic token
renewal is provided. Enable only after matching the account to the owner.

```sh
python manage.py private_report enable --artist UUID --provider ga4 --account PROPERTY_ID --apply
python manage.py private_report pause --artist UUID --provider ga4 --account PROPERTY_ID --apply
```

The live readers use [GA4 runReport](https://developers.google.com/analytics/devguides/reporting/data/v1/rest/v1beta/properties/runReport)
and its [event and path fields](https://developers.google.com/analytics/devguides/reporting/data/v1/api-schema),
and the [Meta Insights request](https://github.com/facebook/facebook-python-business-sdk/blob/main/facebook_business/adobjects/adaccount.py)
and [result fields](https://github.com/facebook/facebook-python-business-sdk/blob/main/facebook_business/adobjects/adsinsights.py).
They use fixed origins, no redirects, offset or after pagination, bounded requests,
closed local dates and a two-day lookback from the last successful coverage end.
They advance only after full response validation. Unchanged facts deduplicate and
late changes retain earlier evidence. Missing rows are unknown. No access to a
live account was tested. Verify GA4 thresholding, account timezone, Graph version,
quotas and exact identity mapping with the owner before enabling. Only approved
or published private fanlink records with active catalog grants qualify.

## Private interfaces

Session-authenticated GET /api/portal/v1/artists/{artist_uuid}/reports/{section}/
supports overview, artists, platforms, recordings, releases, content, campaigns,
fanlinks, audiences, royalties and health. List responses use page (50 records).
Use since and until on daily lists, at most 121 inclusive days. Use release
(UUID) and optional baseline (1–90 prior days) on releases. The release detail
links to /app/artists/{artist_uuid}/releases/{release_uuid}/report/. The baseline
is the mean of complete pre-release daily snapshots. Delta compares the reported
counter to that mean. Per-day cumulative changes require observations on both
adjacent days. Gauges and rolling windows remain separate. Audience profiles
can overlap. Artist/recording/platform facets use the same daily observation
pointers, resolving grants and accepted matches at read time.

Financial fields require both artist access and analytics.view_financial_reports
(superusers included). An authorized royalties request currently reports
unavailable. No royalty amount is synthesized. REPORT_MCP_ENABLED optionally
enables session-authenticated, CSRF-protected POST /api/portal/v1/reports/mcp/.
This is a stateless JSON-RPC adapter for initialize, notifications/initialized,
tools/list and tools/call with the single read-only report tool. Pass artist,
section and the same filters as strings. It has no SQL, general document,
administration or public export tool. No external client connection was tested.

## Additional source prerequisites

No authorized example files or verified account-specific schemas for the
following were in the repository. No live connector was queried. Provide a
redacted representative export with its original header, version, definitions,
timezone, correction conventions and authorized account-to-artist mapping.
These formats are pending, not inferred from vendor names.

| Provider | Required input |
|---|---|
| Metricool | Brand/network analytics export with stable profile and post IDs, metric definitions and breakdowns, or brand-scoped analytics read permission |
| Spotify for Artists | Authorized song/audience CSV with Spotify track URI, reporting period and unique-listener rules |
| DistroKid | Bank detailed earnings export with store identifiers, usage month, adjustments and currency |
| SubmitHub | Campaign results export including stable campaign, submission and destination identifiers plus outcome meanings |
| ASCAP | Member statement detail and work identifiers, distribution period, member split and adjustment legend |
| The MLC | Member royalty statement detail, work/recording identifiers, usage period, distribution version and adjustments |
| QuickBooks | Authorized company report export with account/class or project-to-artist mapping, accounting basis and multi-currency policy |
| Shopify | Authorized shop order/refund line export with stable IDs, SKU mapping, discount/tax/refund rules and presentment currency. Exclude customer details. |

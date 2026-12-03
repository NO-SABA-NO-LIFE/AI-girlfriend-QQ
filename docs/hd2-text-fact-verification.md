# HD2 Phase 2 text fact verification

`HD2_TEXT_FACT_ENABLED` defaults to false. This branch provides an internal
verification API. The OneBot reply flow and the model's tool registry do not call it.

Pass `verify_text_fact()` a trusted turn classification, separate glossary
recognition status, a canonical entity ID or normalized faction, the existing
`hd2_nl_allowed` decision, and the remaining monotonic turn deadline. The API
checks the new switch and the existing HD2 and tools switches. Definitions,
chat, recommendations, image requests, and unresolved entities do not trigger a
lookup. If a recommendation later needs verification, the caller should verify
each recognized fact through an explicit fact request.

The equipment path uses the same text backend as `hd2data internal=true` and
limits Phase 2 to exact entity IDs. The legacy command retains its text response.
The Phase 2 receipt lists the selected entry's source snapshots. Each HD2Tool or
Dionatha record can include its catalog version and local cache save time.
Merged records retain separate metadata for each source. A catalog version
does not populate the game version. A local file timestamp does not populate
either the source data time or upstream fetch time.

The warfront path reads the existing campaign snapshot without starting a
refresh. It reports the snapshot's fetch time and declines stale or invalid
data. A fresh empty list is a valid result. Game version and source event time
remain unset when the source does not supply them.

In both paths the caller receives a typed result. Neither path queues a QQ
message or creates an image. A timeout, permission denial, unresolved entity,
or unavailable data can be handled in the existing response without supplying
unverified facts. This branch only tests simulated data and the service boundary.
Connect the glossary result after the Phase 1 PR2 interface is frozen. Validate
the integration separately against the Phase 1 shadow baseline before requesting
approval to enable it in production.

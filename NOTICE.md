# Third-party attribution and modification notice

RealLife-QQbot 2.0 — 2026-12-09. Distributed under GNU AGPL v3.0; see LICENSE.

## LivingMemory

- Upstream: https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory
- Upstream author/project attribution: lxfight and LivingMemory contributors.
- Upstream license: AGPL-3.0 (https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/blob/master/LICENSE).
- Adaptation: atomic-memory types, TTL and temporal decay, reinforcement and lifecycle, BM25/RRF retrieval; adapted to local SQLite/FTS5 and QQbot event/evidence storage. Principal files: `modules/memory_bank/atoms.py`, `lifecycle.py`, `retrieval.py`; related integration is in `storage.py`, `schema.py`, `extractor.py`, `scheduler.py` and `modules/context/builder.py`.
- Modified for this release: original prompt text replaced by user-configurable placeholders; documentation, configuration template, licensing and version updated on 2026-12-09. Existing upstream attribution comments retained.
- The exact upstream revision and per-file provenance were not supplied in the source archive. Before public distribution, confirm the original commit and preserve any original copyright notices from that revision. No claim of upstream endorsement or ownership is made.

## Earlier RealLife-QQbot releases

The previous public release contained MIT-licensed code with the copyright notice of RealLife-QQbot contributors. Its original license is preserved in LICENSES/RealLife-QQbot-previous-MIT.txt. The combined 2.0 distribution is AGPL-3.0. Previously granted MIT rights are not revoked.

## Network deployment

Operators of modified versions must comply with AGPL section 13, including offering remote users access to the Corresponding Source of their running modified version. This source distribution does not automatically publish a deployer's modifications; deployers must make the appropriate source offer available to their users.

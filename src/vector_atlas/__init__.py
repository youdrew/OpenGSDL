"""Vector Atlas offline-build package (Impl Plan v1, 2026-07-20).

Modules:
  store      - build SQLite (blocks/shots), separate from passive atlas.sqlite
  level_manifest - scan.tiles streaming-Sublevel roster -> geometry rows
  ownership  - pure PrimaryLevel / VisibleLevels rule
  svn_watch  - OFFLINE svn change detector (shell svn, never the editor bridge)
  dashboard  - shared live-map status payload (no static HTML output)
  build_manifest - one-shot entry: extract -> seed DB

Division of labour: geometry/coords/status on the UE-embedded Python side
(stdlib); FG-CLIP2 encoding later via NB over HTTP (nb_client, B-scheme).
"""

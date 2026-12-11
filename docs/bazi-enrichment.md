# Bazi chart enrichment v1

The legacy `mingpan.four_pillars`, `dayun`, and date fields remain unchanged.
`POST /api/bazi/calc_paipan` now adds these fields inside `mingpan`:

- `enrichment_version`: `1.0`, independent of the calendar calculation version.
- `day_master`, `day_master_element`, `day_master_polarity`: day stem and its attributes.
- `pillar_details`: year/month/day/hour details with stem/branch, element attributes,
  stem polarity, visible-stem Ten God, and hidden stems with role, element,
  polarity and Ten God. The day stem has `is_day_master: true`; its mathematical
  self-relationship is 比肩, not a separate inferred personality label.
- `five_elements`: `visible_stems`, `branch_main_qi`, `visible_and_branch`,
  `hidden_stems`, plus `method` and a human-readable `description`.

Each count map includes 木、火、土、金、水, including zero values. Visible stems
and branch main qi each total four; their combined count totals eight. Hidden
stems are counted separately, once per occurrence, without weighting. They must
not be added to the combined eight-character count. These counts do not imply
strength, favorable elements, or a dominant Ten God.

New/updated profiles store the enriched result in the existing JSON column.
`ProfileService.get_user_profile` upgrades older valid charts on read and persists
the result after re-reading under a row lock. It uses stored pillars, not a new
calendar calculation, and preserves the report and other existing fields.
Normal ORM update timestamps may advance during this enrichment. Missing or
invalid charts are returned unchanged. Current-version charts require no write.
The daily reminder uses the same profile-read path.

No SQL schema migration is required. This change does not backfill all production
rows eagerly; records are upgraded when accessed through the profile service.
Strength and favorable-element interpretations are not part of this version.

# PS99 Helper — Specification

Desktop supervisor + data tool for Pet Simulator 99.
No injection, no memory reads, no packet decryption. Everything here is sourced from
files the Roblox client writes itself, BIG Games' official public API, and screen capture.

Target: `placeId 8737899170` / `universeId 3317771874`.

**Status legend:** `[V]` verified live during research · `[D]` from official docs · `[?]` needs confirmation

---

## 1. Core principle

> Anything obtainable from the API or the client log must never be obtained by OCR.

Three planes, in descending order of preference and ascending order of risk:

| Plane | Sources | Risk | Use for |
|---|---|---|---|
| **Truth** | Public API, OAuth API, client log | none | inventory, odds, durations, run telemetry, goals |
| **Vision** | Screen capture | none | only what the other two cannot see |
| **Actuation** | `SendInput` | ToS | ~1 action per several minutes |

The app is a **supervisor**, not a bot. PS99 ships its own `Auto Raid` LocalScript
(`Players.<name>.PlayerScripts.Scripts.Game.Auto Raid`) which drives the maze. The app
watches it, quantifies it, and intervenes only on failure.

---

## 2. Verified findings

### 2.1 Client log `[V]`

Location: `%LOCALAPPDATA%\Roblox\logs\*_Player_*_last.log`

- **Retention is ~2 days / 10 files.** Roblox deletes older logs. Archiving is mandatory or history is lost.
- Client version is in the filename. Observed `0.734.0.7340917` → `0.735.0.7351131` inside the retention window.
- Timestamps are dual: ISO wall-clock **and** session-relative seconds
  (`2026-08-19T05:37:29.679Z,161.679657`). Enables millisecond alignment with screenshots.

Key tags: `FLog::CreatorOutput` (the game's own print output), `FLog::CreatorWarning`,
`FLog::Output`, `FLog::Network`, `DFLog::NetworkClient`.

Extractable without any auth:

- `! Joining game '<jobId>' place <placeId> at <ip>`
- `Report game_join_loadtime: placeid, universeid, userid`
- Private-server `accessCode` via the `launchGame` hybrid event — **treat as a secret, see 7.3**
- Disconnects, HTTP failures (`SslConnectFail`), connection endpoints

### 2.2 Session telemetry, 5.5h sample `[V]`

309 maze loads. Maze IDs ran 3 → 311, matching 1:1 — **the counter is runs, not rooms.**

| Metric | Value |
|---|---|
| min / p10 / p25 / median / p75 / p90 / max | 45.7 / 53.1 / 56.4 / **60.8** / 65.3 / 69.1 / 452.4 s |
| mean | 64.4 s |
| Total lost vs p10 floor | **59.3 min (17.5%)** |
| — spread across 302 normal runs | 39 min (66%), ~7.8 s/run |
| — concentrated in 6 hangs | **20 min (34%)** |

Hang durations: 452s, 350s, 315s, 153s, 145s, 107s.

**Six interventions recover twenty minutes.** This is the highest-leverage item in the project.
The 7.8 s/run spread lives inside BIG Games' AutoRaid pathing and is not reachable without cheating — accept it.

### 2.3 Failure signatures `[V]`

- **`STUCK empty room` fired 68 times. All 68 were `_Room2`.** Not a generic stall — a reproducible
  generation defect in room 2. The detector should be room-specific.
- **113 unreachable `Vault (Fiesta)`** plus 8 `PinataBoss1`, 2 `PinataBoss2`, 1 `PinataBoss3`:
  `occupied but NOT BUILT -- the player cannot reach it`. The maze generator placed loot in
  cells it never built. Unreachable by any client, cheating or not.
  Detected at `pathIndex=2`, i.e. **seconds into the run** — usable as an early-abort signal.
- `recovered a room event that landed before the raid handle` fired **1513 times** (~5/run).
  Benign and self-recovering, but its *rate* is a useful health metric — a spike means degradation.
- `RESTARTING an ETERNAL run -- the server countdown keeps running`: 16 across all logs, clustered.

### 2.4 Open question `[?]`

**9 prize rooms in 309 runs.** Timeline: 7 prize rooms in the first 10 minutes (398s–982s, one per run),
then a 2.2-hour drought across ~140 runs, then Eternal restarts cluster immediately after.

Either Eternal mode legitimately never reaches the prize room, or something is wrong.
If wrong, this dwarfs the 17.5% timing loss. **Needs a judgment call before anything is built on it.**

### 2.5 Log silence `[V]`

Hatching, opening, and claiming produce **no log output**. A full-vocabulary search returned only
five `controller ready` lines fired once at load (`TutorialReward`, `GroupReward`, `Gifting`,
`GiftReceived`, `PurchaseSFX`). Drops must come from inventory diff plus screenshot, never the log.

### 2.6 Noise profile `[V]`

6,160 lines → 611 distinct shapes. **Top 20 shapes = 70.3% of all lines.** 57% of shapes occur once.
Baseline subtraction is therefore highly effective and is the basis of the log recorder (section 5.2).

---

## 3. Official API

### 3.1 Public, no auth `[V]`

> **Correction (2026-08-19).** This section originally listed two endpoints and treated OAuth as the
> only route to player data. That was wrong, and it was the single most expensive error in this
> document — it put five features behind a developer-app registration that none of them need.
> The full public surface is in **3.5** and **3.6**.

Base: `https://biggamesapi.io/api`

- `/collections` → 35 collections: Achievements, Boosts, Booths, Boxes, Buffs, CardItems, Charms,
  Currency, Eggs, Enchants, FishingRods, Fruits, GuildBattles, Hoverboards, Lootboxes, Mastery,
  MiscItems, Pets, Potions, RandomEvents, Ranks, Rarity, Rebirths, SecretRooms, Seeds, Shovels,
  Sprinklers, Ultimates, Upgrades, WateringCans, Worlds, ZoneFlags, Zones, Merchants, XPPotions
- `/collection/<name>` → full config data

Every item carries `dateModified` and **`hashShort`** (a content hash) — see 6.1.

### 3.2 OAuth 2.0 + PKCE `[D]`

- Register: `https://db.biggames.io/settings/developer-apps`
- Authorize: `https://db.biggames.io/oauth/authorize` — `code_challenge_method` must be exactly `S256`
- Token: `https://db.biggames.io/oauth/token` — HTTP Basic with `client_id:client_secret`
- Access tokens last **30 days**. **No refresh endpoint** — full re-auth on expiry.
- Auth code expires in 5 minutes. Verify `state`.

Scopes, all `player-data:pet-simulator-99:<view>:read` — **read-only, no write scopes exist**:
`inventory` · `profile` · `extendedProfile` · `itemIndex` · `trades` · `booth` · `mail`

Desktop-app caveat: `client_secret` will be embedded in the binary. Acceptable for personal use,
not for distribution. Redirect URI: loopback listener on `http://127.0.0.1:<port>/callback`.

### 3.3 Quota `[D]`

**Per-player, per UTC day, global across every app touching the account** — including the official site.

| Tier | Fresh pulls/day | Min interval |
|---|---|---|
| Standard | 48 | 30 min |
| VIP | 96 | 15 min |

- Multiple `/v1/account/*` calls within minutes spend **at most one** slot.
- `?refresh=true` forces a pull and still spends a slot.
- Response `refresh` object: `consumedThisCall`, `skipped`, `quotaExhausted`.
- Headers: `X-RateLimit-Remaining`, `X-RateLimit-Quota-Exhausted`.

### 3.4 Response shapes `[D]`

`GET /v1/account/inventory` — `items[]` of `EnrichedInventoryItem`:
`class`, `id`, `count`, `stackKey`, `displayName`, `icon`, `goldenIcon`, `rap`, `rapApproximate`,
`exists`, `rarity`, `rarityNumber`, `collection`, `category`, and
`rawData` = `{id, _am, sh (shiny), pt (1=Golden 2=Rainbow), tn (tier), createdAt (unix, inventory-only)}`.
Plus `equipped` = `{pets.list, enchants.list, ultimate, hoverboard, booth}`, `fetchedAt`, `cached`.

> **`createdAt` is the key to the whole gain tracker.** Every item stamps its own acquisition time,
> so sparse polling loses nothing — the timeline is reconstructed retroactively. 48 pulls/day is ample.
> `rap` and `exists` arrive pre-enriched, so gains are auto-valued with zero extra calls.

`GET /v1/account/profile` — `Currency` (derived, aggregates per-currency stacks), `Statistics`
(hundreds of counters), `Goals`, `GoalsCompleted`, `Rank`, `Rebirths`, `EggsHatched`, `EggHatchCount`,
`LoginStreak`, `Mastery`, `BoothDiamondsEarned`, `BoothSlots`, `RecentBoothId`, `Keybinds`, and more.

`GET /v1/account/trades` · `/booth` · `/mail` — `{entries[]}` newest first, with `timestamp`,
`otherParty {uid, displayName}`, `given[]`, `received[]`. Booth entries add `kind: "sale"|"purchase"`.

`GET /v1/account/itemIndex` — pet bucket keyed by variant-key JSON (`{"id":"Cat","pt":1}`) → encounter counts.

`GET /v1/account/extendedProfile` — `Gamepasses`, `Products`, `RobuxSpent`.

### 3.5 The public player plane `[V]` — the OAuth blocker was never real

Base: `https://ps99.biggamesapi.io/v1`. **No token, no API key, no developer app.**

`GET /v1/players/:slug?include=<views>` serves the *same seven views* as `/v1/account/*` for any
player who has toggled them on from the in-game dashboard. The `?include=` keys map 1:1 to the
authenticated endpoints; for `profile`, `extendedProfile` and `itemIndex` the JSON is byte-identical,
and `inventory`/`trades`/`booth`/`mail` differ only by an envelope.

| Endpoint | Returns |
|---|---|
| `/v1/players/:slug` | account summary + sparse `publicViews` map |
| `/v1/players/:slug?include=*` | every view the player has enabled |
| `/v1/players/search?q=` | prefix search, 1–25 results |
| `/v1/players/featured?limit=` | most recently active opted-in players |
| `/v1/players?page&pageSize&sort&sortOrder` | the whole directory (all four params mandatory) |
| `/v1/players/total` | **3,594** opted-in players at time of writing |
| `/v1/leagues`, `/v1/leagues/:name` | 4-player league leaderboard, 92k+ leagues |
| `/v1/clans/players/:userId`, `/v1/leagues/players/:userId` | per-player contribution |

Three consequences, in order of how much they change the build:

1. **Reading a public profile refreshes it.** Since the 2026-07-27 change, a read of a view whose
   snapshot is older than the player's cooldown (30 min standard / 15 min VIP) pulls fresh from
   Roblox inline. We hold no token, we never see a 401, and an exhausted quota silently serves the
   last snapshot rather than erroring. For a personal tool this is **strictly better than OAuth**.
2. **It reaches other players.** OAuth only ever sees us. This is what makes 3.6's price tape and
   any competitive intelligence possible at all.
3. **Our own account already has `profile: true`.** Which is why 4.6 is answered above and 6.10
   exists at all.

What OAuth still buys, and it is not much: quota *visibility* (the `refresh` object and
`X-RateLimit-*` headers, which public reads omit), and reading our own views without making them
public. Section 8's build order is rewritten accordingly.

**Measured view availability** across an 80-player sample of the recent-active directory —
this is the crawlable surface:

| View | Share of public players |
|---|---|
| `inventory` | 94% |
| `profile` | 75% |
| `itemIndex` / `extendedProfile` | 58% |
| **`trades`** | **40%** |
| **`booth`** | **39%** |
| `mail` | 35% |

Rate limit: 100 req/min per IP across every public endpoint. `pubapi._throttle` holds the whole
process to 75 to leave headroom for the collections poller.

### 3.6 The economy plane `[V]` — RAP and exists are whole endpoints

| Endpoint | Rows | Content |
|---|---|---|
| `/api/rap` | ~14,000 | recent average price, **per variant** |
| `/api/exists` | ~17,500 | how many exist, **per variant** |
| `/api/clans`, `/api/clan/:name`, `/api/clansList`, `/api/clansTotal` | 145k+ clans | points, deposited diamonds, per-member contribution |
| `/api/activeClanBattle` | 1 | the live battle and its `PlacementRewards` |

Variants live in `configData` and they are not cosmetic: `pt` 1 = golden, 2 = rainbow, `sh` = shiny,
`tn` = tier. **A rainbow is a different asset from the plain pet, with its own price and its own
supply.** Collapsing them is the single easiest way to misprice something by four orders of
magnitude — `Alebrije Crocodile` plain has a RAP of **0** against 850 million in existence, while
`Alebrije Crocodile rainbow shiny` clears ~1.97M diamonds on the tape.

Two hard limits to design around:

- **RAP saturates at exactly 1e12.** A large number of endgame variants sit on that ceiling, so the
  rarest assets in the game have no usable RAP. Anything valued off RAP alone is blind precisely
  where the money is.
- **RAP is zero for anything abundant.** The Pinata commons (850M–1.7B in existence) are dust and
  price at 0. The value in the event eggs is in the rare tiers, never the commons.

Cost of a full refresh: 2 requests, ~2.5 MB, and upstream caches RAP for 4 hours.

---

## 4. Event data — Pinata Fiesta

### 4.1 Eggs `[V]`

895 eggs total; **15 in category `PinataFiesta`**, all 300 `FiestaCoins`. Odds are exact to 6+ decimals
in `configData.pets` as `[name, percent, tag?]`. The eggs chain — each egg's ultra-rare is the next egg's common.

| Egg | Common | Mid | Top |
|---|---|---|---|
| Pinata Egg 1 | Pinata Cat 99.9799% | Pinata Dog 1 in 5,000 | Pinata Monkey 1 in 1,000,000 |
| Pinata Egg 3 | Pinata Monkey 99.873% | Sombrero Cat 1 in 792 | Sombrero Corgi 1 in 158,489 |
| Pinata Egg 10 | Alebrije Crocodile 99.99995% | — | **Alebrije Pegasus 1 in 2,000,000** `Insane` |
| Pinata Egg 15 | Catrin Dog 99.99995% | — | **Catrina Cat 1 in 2,000,000** `Insane` |

At 300 coins/egg, a 1-in-2,000,000 pet is an expected **600,000,000 FiestaCoins**.

### 4.2 `oddsFFlags` — critical caveat `[V]`

Eggs 9, 10, 11, 15 carry e.g. `"oddsFFlags": {"Alebrije Pegasus": "PinataFiesta_EggTopStatOdds"}`.

**Those top-tier odds are overridden at runtime by a server-side FastFlag.** The config value is a
default, not necessarily what is live, and BIG Games can retune it mid-event. Any calculator that
prints the config number can be confidently wrong on exactly the pets that matter most.
See 6.2 for the inference approach.

### 4.3 Machine eggs — the FiestaLuckMachine `[V]`

Category `Machine Eggs`, 8 entries. The client log confirms the in-game machine renders tiers
Damage / Key / Huge / Titanic / Gargantuan (`[FiestaLuckMachine] tier N icon -> rbxassetid://...`).

`Huge Machine Egg 1` → Huge Machine Angelus Egg · `2` → Kraken · `3` → Blurred Dominus ·
`4` → Butterfly · `5` → **Gargantuan** Grim Reaper · `6` → **Gargantuan** Hippomelon ·
plus `Active Huge Egg` (Huge Alien/Gorilla/Gazelle/Penguin, all 1 in 100) and `Event Egg 1`.

**The 43500x and 1000x luck multipliers are NOT in the config** — zero matches for `43500` anywhere
in the Eggs collection. Pool and base weights are free; the multiplier must be read from screen or inferred.

### 4.4 Fiesta Gift `[V]`

Exists in `Lootboxes` as Exotic rarity, `"Desc": "Obtained during the Pinata Fiesta Event!"`.
**No drop table is published.** Contents must be learned empirically — see 6.3.

### 4.5 Boosts, potions, buffs `[V]`

Durations are published, so the boost keeper needs no vision for timing:

- **Potions** (8): `Tiers[]` each with `Power`, `Time`, `Rarity`, `DisplayName`, `Icon`, `Desc`.
  Example: Damage Potion I = 15% for **600s**.
- **Buffs** (37): `Length` plus `AssociatedItemID` and `AssociatedItemClass`. Example: Toy Ball = **300s**.
- **Boosts** (36): `DisplayName`, `Icon`, `MaximumPercent`. Example: Friends Boost = 100%.

If the app applies the boost it knows the timestamp and the duration, so expiry is arithmetic.
Vision becomes a periodic drift check, not a dependency.

### 4.6 Event points `[V]` — answered, no token needed

Answered by reading our own public `profile` view (3.5). `profile.Currency` carries the real
balances, and the event currencies are there by name:

| Field | Value observed | Meaning |
|---|---|---|
| `Currency.FiestaCoins` | **999,999,999,999** | at a saturated cap — see 9.6 |
| `Currency.FiestaOrbs` | 19,906 | the machine-tier track |
| `Statistics["Pinatas Broken"]` | 13,373 | event progress counter |
| `Statistics["Giftbags Opened"]` | 3,380 | gift track |

What is **not** there: the per-tier Huge / Titanic / Gargantuan point tracks shown on the machine,
and the Maze Progress tier. `Goals` turns out to be the four rank goals (`Type`/`Amount`/`Progress`/
`Stars`), not the Fiesta goal sidebar — a whole plane of its own, built out in **11**. Those four remain vision-only, and they are now the *only*
event numbers that are.

### 4.7 Damage model `[V]`

**The API publishes every multiplier and withholds the base.** That single asymmetry defines the approach.

Base pet power lives in `configData.cachedPower` — but only for ordinary pets:

| Class | Total | With a power stat |
|---|---|---|
| regular | 1607 | **1284** |
| huge | 1009 | 9 |
| titanic | 320 | 1 |
| gargantuan | 68 | **0** |

Exactly the pets that carry endgame damage are the ones with no published stat.
Sample values for reference: Dragon `279`, King Cobra `829`, White Tiger `37926`, Panda `35160`.

Every modifier, by contrast, is exact:

| Source | Count | Field | Example |
|---|---|---|---|
| Enchants | 54 | `Tiers[].Power` + `DiminishPowerThreshold` | Strong Pets 15→140% over 10 tiers |
| Charms | 13 | `Tiers[].Power` | Strength Charm +30% damage |
| Potions | 8 | `Tiers[].Power` + `Time` | Damage Potion I +15% / 600s |
| Buffs | 37 | `Length` | Toy Ball 300s |
| Boosts | 36 | `MaximumPercent` | Friends Boost 100% |
| Mastery | 14 trees | `Perks[].Level` + `Power` | Enchants L99 +25% power from enchants |
| Upgrades | 12 | `TierPowers` | — |

**Damage and tap enchants, full tier ladders:**

| Enchant | Tiers | Power ladder | `DiminishPowerThreshold` |
|---|---|---|---|
| Strong Pets | 10 | 15 · 25 · 40 · 60 · 75 · 90 · 105 · 120 · 135 · **140** | 336 |
| Tap Power | 10 | 25 · 50 · 100 · 200 · 400 · 500 · 600 · 700 · 800 · **900** | 2160 |
| Criticals (5× on crit) | 10 | 2 · 4 · 7 · 11 · 14 · 17 · 20 · 23 · 26 · **29** | **27.2** |
| Exotic Pet (best pet only) | 1 | 150 | 150 |
| Shiny Supercharge | 1 | 100 | 100 |
| Swift Taps (2× tap speed) | 1 | 100 | 200 |
| Tap Teamwork (stacks ×6) | 1 | 10 | 10 |
| Chest Breaker | 1 | 200 | 200 |
| Mega Chest Breaker | 1 | 500 | 500 |
| **Pinata Basher** | 1 | 100 | 100 |

Two immediately actionable observations:

- **`Criticals` threshold (27.2) is below its own tier-10 power (29).** A single maxed Criticals is already past the soft cap.
- Several enchants have `threshold == power` — Exotic Pet, Shiny Supercharge, Chest Breaker, Pinata Basher.
  If the field means what it appears to, a **second copy is pure waste**.
- **`Pinata Basher` (+100% to piñatas) is live-event relevant**, and `Chest Breaker` / `Mega Chest Breaker`
  (+200% / +500% to chests) may apply to the Fiesta Vaults. Worth confirming.

**Unknown:** the combination formula — whether sources are additive, multiplicative, or bucketed —
and the exact semantics of `DiminishPowerThreshold`. Neither is published. See 5.9.

### 4.8 Mastery perks that change other sections `[V]`

`Mastery | Potions` carries **`LongerPotions`** — 1.1× at L20, 1.2× at L40, 1.5× at L90, **2× at L99**.

> **This is a correction to 5.4.** Potion expiry is not `Time`; it is `Time × LongerPotions`.
> A boost keeper ignoring mastery level is wrong by up to **2×**. It must read mastery from
> `profile.Mastery` before computing any timer.

Also affecting the keeper: `MagicPotion` (L80 — drinking a Tier I potion gives Tier II effects, so the
`Power` lookup must be tier-shifted), `SupremePotions` (L90 — 10% chance of a free tier upgrade),
`BulkConsume` (L50), and `AutoClaim` (L70 — auto-claims free potions around the map).

> **Correction (2026-08-19): `profile.Mastery` is XP, not level.** Live values look like
> `{"Potions": 11034472.6, "Eggs": 13034431}`. Every `Perks[]` entry is keyed by `Level` 1–99, and
> the XP→level curve is published **nowhere** — all 14 trees carry only `Perks`, `ToggleablePerks`,
> `FFlag`, `Name`, `Icon`, `Desc`. So the chain "read mastery → look up `LongerPotions` → multiply"
> **cannot be closed from the API alone.** Either the level is read off screen once per tree, or the
> curve is fitted from observed level-ups. Until then a boost keeper must not claim an exact expiry.
> Note also each tree carries its own `FFlag` (`Mastery_Potions`, …), so perks are server-toggleable
> exactly like egg odds are.

`Mastery | Enchants` carries **`Power`** — +15% at L90, +25% at L99 — a global multiplier on every enchant.
`Mastery | Breakables` carries `BetterLoot` (+10/20/30%), `BreakableRespawnRate` (+25/50/100%),
`MiniChestOdds` (+10/30/50%) and `MiniChestLoot` (2×/3×/5×), all of which feed the yield half of 5.3.

---

## 5. Features

### 5.1 Hang watchdog — P0

No vision, no auth. Tail the log; if no `load instance module <Maze>` in 90s, fire recovery.
Room-2-specific detector for the 68/68 stall signature. Recovers ~20 min per 5.5h with ~6 interventions.

Also: disconnect detection → auto-rejoin the **exact same server** via
`roblox://experiences/start?placeId=8737899170&gameInstanceId=<jobId>`, with jobId taken from the log.
Private-server relaunch is possible via the captured `accessCode`.

### 5.2 Log recorder — P1

Not start/stop. **Always-on ring buffer (~10 min) plus a "mark that" hotkey** that retroactively saves the
window around the marker — you cannot press record before a 1-in-2,000,000 drop. Explicit start/stop
remains available for deliberate experiments. Every synthetic action from the macro engine auto-marks.

**Three streams on one timeline:**

| Stream | Cost | Catches |
|---|---|---|
| Log window | free | maze internals, AutoRaid, portals, stray breakables |
| Screenshot at marker | free | hatch animation, pet name, luck multiplier |
| Inventory before/after | **1 quota slot each** | the true drop, valued, via `createdAt` |

The third is opt-in per recording with a visible quota meter — this is how hatches are learned
despite log silence (2.5).

**Baseline subtraction:** normalize each line to a shape (`0x…`→`<ADDR>`, GUIDs→`<GUID>`,
floats→`<F>`, ints→`<N>`), build an idle noise profile, then surface only novel or rate-spiking
shapes. Removes ~70% of volume immediately.

**Shape catalog** (persistent): shape · first-seen version · last-seen version · count · user label.
Seeded on day one with the ~611 shapes and every event type already identified.

**Auto-parser generation:** once a shape is labelled, propose named capture groups. e.g.
`STRAY BREAKABLE '<item>' at <x>,<y>,<z> -> cell (<cx>,<cy>) key=<key>: ... onPath=<b> pathIndex=<i>`
becomes a live event type feeding the dashboard, with no code written.

**Two lifetimes.** The session buffer wipes freely. The shape catalog is the durable asset and
requires a separate, deliberate delete.

### 5.3 Event tab — P2

| Panel | Source | Auth |
|---|---|---|
| Goals and points (gift, 2× Huge, Titanic, Garg) | `profile.Currency` + `Statistics` + `Goals` | yes |
| Rate and ETA per goal | log cadence × observed yield | no |
| Egg odds explorer (15 Pinata + 8 machine) | `/api/collection/Eggs` | no |
| Expected-cost calculator | odds × 300 FiestaCoins | no |
| Live luck delta + FFlag inference | observed pulls vs stated | no |
| Prize room / machine tier | pool from API, multiplier from vision | no |
| Learned gift drop table | accumulated opens | no |

**The panel that justifies the app:** run cadence → coins/hour → eggs/hour → expected pets/hour.
It converts "59 minutes lost" into "N fewer eggs, X% of a Pegasus." Every other number is trivia
until it feeds this one.

### 5.4 Boost keeper — P3

App applies boost → records timestamp → looks up `Time`/`Length` from the API → **multiplies by
`LongerPotions` from `profile.Mastery` (up to 2×, see 4.8)** → exact expiry → re-applies.
Tier-shift the `Power` lookup if `MagicPotion` is unlocked at mastery L80.
Vision reads the HUD strip (fixed region, fixed icons, monotonic countdown digits) purely as a drift
check every few minutes. The API supplies stock levels, sampled a few times daily.

Note this makes the keeper **auth-dependent** — mastery level comes from `profile`, so P3 now needs
the OAuth app registered. Without it, timers can be wrong by a factor of two.

### 5.5 Gain tracker — P4

OAuth inventory snapshots diffed on `stackKey`; timeline reconstructed from `rawData.createdAt`;
valued by `rap` × `exists`, both pre-enriched. Net worth over time comes free.

### 5.6 Macro / shortcut library — P5

Anchor-relative click sequences with post-click verification. Open inventory → locate boost →
apply → confirm it landed. Never hardcoded pixels.

### 5.7 Trade assist — P6

`/v1/account/trades` gives the trade as data; value both sides against `rap` and `exists`; render a
verdict. **The human clicks accept.** The API is read-only by design — BIG Games shipped no write
scopes. Auto-accepting is where inventories are lost to last-second swaps.

### 5.8 Booth analytics — P7

`/v1/account/booth` sale/purchase history plus `equipped.booth` and `profile.BoothDiamondsEarned`.
What sells, at what price, how fast. Plaza scanning of *other* people's booths needs vision
(the API only exposes your own) — read-only, high value, minimal actuation.

### 5.9 Damage calculator — P2.5

Because the API publishes every multiplier and no endgame base (4.7), a damage model is a
**calibration problem, not a lookup problem** — and calibration needs exactly one number read off screen.

**Inputs already available with no vision at all:**

- `equipped.pets.list` — each with `id`, `shiny`, `golden`, `rainbow`
- `equipped.enchants.list` — each with `id` and **`level`**
- `equipped.ultimate`, `equipped.hoverboard`, `equipped.booth`
- `profile.Mastery`, `UpgradesOwned`, `Rebirths`, `Rank`, `RankStars`
- Full tier ladders and thresholds for every enchant, charm, potion, buff and boost

**Method.** Read your damage figure from the HUD once (one small fixed vision region — the same
machinery as the boost keeper). Then perturb one variable at a time: unequip an enchant, let a potion
lapse, swap a pet. Each delta is one equation. Roughly a dozen observations determines whether sources
stack additively or multiplicatively, pins the semantics of `DiminishPowerThreshold`, and **back-solves
the unpublished base power of your Huges, Titanics and Gargantuans**.

The log recorder (5.2) already captures screenshot plus timestamp on every marker. Add the damage
readout as a tracked region and the calibration runs itself during normal play — every boost the keeper
applies is a free labelled experiment.

**Output once calibrated:**

- Current pet damage and tap damage, live
- Marginal value of each equipped enchant — and a **diminishing-returns warning** when another copy is wasted
- "What if" comparisons across loadouts before committing materials to an upgrade
- Damage per second fed into 5.3's yield chain: damage → breakables/run → coins/hour → eggs/hour

---

## 6. Additions from research

### 6.1 Config change watcher

Every collection item carries `dateModified` and **`hashShort`**, a content hash. Poll the collections
API on a schedule, diff hashes, and alert on change. This detects new eggs, changed odds, and new pets
**as they ship** — before any wiki. Pinata eggs currently show `dateModified: 2026-08-08`.

Bonus: it disambiguates the two ways odds can move. A **config** change shows up in `hashShort`.
An **FFlag** change (4.2) does not — it only appears in observed pull statistics. Seeing one without
the other tells you which happened.

### 6.2 FFlag odds inference

For pets flagged in `oddsFFlags`, track observed pulls against the stated rate and maintain a Bayesian
posterior over the live rate. Given enough samples this recovers the true live odds. No public tool does this.

### 6.3 Learned drop tables

`Fiesta Gift` publishes no contents. Accumulate observed opens (inventory diff plus `createdAt`) into a
local frequency table. A few hundred opens produces better data than anything currently public.

### 6.4 Statistics auto-discovery

`profile.Statistics` holds hundreds of counters with no published schema. On first auth, dump every key,
snapshot it, and let the user pin the ones that matter to the dashboard. Self-configuring rather than
hardcoded — and it survives events changing their counter names.

### 6.5 Health-rate metrics

Rather than only alerting on failure, track rates that predict it: the `recovered a room event` rate
(~5/run baseline), stuck-per-hour, hang-per-hour, and prize-room completion ratio.
A rising rate is the early warning; the hang is the symptom.

### 6.6 Early-abort EV

Unreachable-Vault detection lands at `pathIndex=2`. Whether aborting beats finishing depends on the
value of a Vault against ~50 seconds. **Instrument first, decide with data** — needs a Vault-value
input before this is worth automating.

### 6.7 The lifetime egg ledger — 6.2 solved retroactively `[V]`

6.2 proposed learning live odds by recording pulls from here on. That was the hard way. The
`profile` view already carries a **complete retroactive ledger**, and it is exact:

```
PurchasedEggs   {egg name: times opened}    -- 177 eggs
PetHatchCount   {pet name: times obtained}
```

`sum(PurchasedEggs.values())` = **3,384,014**, which reconciles **to the unit** with
`Statistics["Eggs Opened"]`. These are trial counts, not estimates. Against the published per-egg
`pets` tables that is a ready-made audit with a sample no recorder could reach in a year, and it
costs one public read.

Two confounds decide whether any number here means anything, and both are handled in
`ps99/oddsaudit.py` rather than averaged away:

- **Attribution.** Most pets drop from many eggs, so a raw hatch count cannot be assigned to one
  egg's odds. Only pets reachable from exactly one *opened* egg are used. A pet whose hatch count
  exceeds its egg's trials proves a non-egg source (fuse machine, gold/rainbow machine, trades,
  gifts) and is excluded rather than clamped.
- **Luck** — and this is the useful half. See 6.8.

Attribution is the binding constraint: of 177 opened eggs, only a handful yield uniquely
attributable pets above the trial floor. The honest output is a short, defensible table, not a
long one.

### 6.8 Realised luck is measurable `[V]` — the number 4.3 said was missing

4.3 noted the 43500x / 1000x luck multipliers appear **nowhere** in the config. They do not have to:
they are recoverable from the ledger. Luck lifts rare tiers and the common tier absorbs the
difference, so fitting one multiplier per egg across its **non-common** tiers (pooled
observed ÷ expected, the MLE for Poisson counts) recovers it.

Measured on this account:

| Egg | Opens | Rare hits | Expected | **Fitted luck** | 95% CI |
|---|---|---|---|---|---|
| Police Egg | 1,536 | 24 | 1.18 | **20.4×** | 12.3 – 28.6× |
| Tokyo Alley Egg | 427 | 72 | 4.28 | **16.8×** | 13.0 – 20.7× |

Two independent eggs landing at 17–20× is a real measurement, and it is the input the
expected-cost calculator needs to stop printing fiction.

**This also gives 4.2 its test.** A pet flagged in `oddsFFlags` is compared against the luck fitted
from the *other* tiers of its own egg. Agreement means the config number is live; divergence means
the FastFlag has moved it. Note the flag surface is far larger than 4.2 implied — **249 eggs** carry
`oddsFFlags`, not four.

### 6.9 The price tape — the only real prices in the game `[V]`

RAP is a smoothed average BIG Games publishes to everyone, it saturates at 1e12, and it is 0 for
anything abundant. Public booth logs are something else entirely: **individual fills, timestamped.**

```
given:     [Diamonds x 165,000,000]        <- what changed hands
received:  [Exclusive Raffle Ticket x10]   <- for what
kind:      "sale" | "purchase"
timestamp: unix seconds
```

At 39% booth / 40% trades across ~3,600 opted-in players, that is on the order of 1,400 harvestable
histories. A single 60-player sweep taking 50 seconds produced **712 fills across 317 assets.**

Two instruments, and they must not be mixed. **Booth entries** are item-for-diamonds and yield a
unit price directly. **Trade entries** are bundle-for-bundle barter — a unit price only falls out
when one side is pure currency; the rest are stored raw for a bundle solver rather than force-fit.

What the tape is actually for is the gap against RAP:

| Asset | Fills | Observed VWAP | RAP | Premium |
|---|---|---|---|---|
| Alebrije Crocodile *rainbow shiny* | 3 | 1,966,667 | 87,707 | **22.4×** |
| Soccerball Trophy Angelus | 8 | 3,394,267 | 170,109 | 19.9× |
| Huge Valentines Unicorn *golden shiny* | 9 | 39.7B | 5.6B | 7.1× |
| **Fiesta Gift** | 11 | 109,238 | 40,342 | **2.7×** |
| MVP Key Upper Half | 5 | 505,046 | 1,613,667 | **0.31×** |
| MVP Key | 12 | 887,871 | 1,817,729 | **0.49×** |

Above 1× sells rich; below 1× buys cheap. **A naive version of this table is worse than useless** —
tier keys that do not line up and dust-level RAPs will happily print a 16,000× "arbitrage". Anything
below a tradeable RAP floor or past a plausible ratio is quarantined as a suspect key, never shown
as a signal.

### 6.10 What only history buys `[V]`

The *levels* above are public — anyone can read RAP today. Two things are not:

- **History.** Upstream serves a 4-hour cache and publishes **no time series at all.** If we do not
  store snapshots, nobody has them. Price moves, and supply moving underneath them, exist only in
  our own `market` table.
- **The ratio.** RAP against `exists` is a scarcity-adjusted price. Supply climbing while RAP holds
  is inflation; supply flat while RAP climbs is a corner forming.

This is the whole moat, and it accrues only if the snapshot runs. It also disambiguates 6.1 further:
a **config** change moves `hashShort`, an **FFlag** change moves observed pulls, and a **market**
change moves neither — three independent signals for three different causes.

---

## 7. Constraints and hygiene

### 7.1 Technical

- Roblox ignores `PostMessage`/`SendMessage` (it reads raw input). Actuation is `SendInput` on a
  foregrounded window, one instance at a time. Hardware HID (Pi Pico, ~$4) is the path to background
  or parallel instances, if ever needed.
- Capture with `windows-capture` (Windows.Graphics.Capture — per-window, works unfocused) over
  `dxcam` (DXGI, faster but foreground-only).
- Vision = template matching (`cv2.matchTemplate`) for presence, glyph atlas for digits.
  **Not Tesseract** — it underperforms badly on PS99's stylized font.
- Resolution-independent anchor-relative coordinates. Roblox UI rescales; hardcoded pixels rot.

### 7.2 Rejected: network interception

Gameplay traffic is UDP with a custom encrypted protocol; decrypting it is reverse engineering and a ban.
HTTPS MITM is legal on your own machine but fragile (the client ships its own `cacert.pem`, present in
the logs directory) and yields mostly telemetry. **The log is a sanctioned request monitor and strictly
better ROI** — it already surfaces HTTP failures, join events, and connection state.

### 7.3 Secret redaction

The client log contains **private-server `accessCode`** (anyone holding it can join the private server),
`userId`, `jobId`, and IPs. The archiver and every Discord webhook must redact these before anything
leaves the machine. Non-negotiable given the app both archives logs and posts externally.

### 7.4 Discord webhooks

~30 requests/min per webhook, ~5/sec. With 68 stuck events in a session, per-event posting will hit the
limit. Batch into periodic digests; reserve immediate alerts for hangs and rare drops.

### 7.5 Quota budgeting

48 slots/day is a shared, hard budget across gain tracking and recorder captures. Suggested policy:
4 scheduled snapshots (every 6h) plus ~20 reserved for recorder markers plus headroom. `createdAt`
means the scheduled snapshots can be sparse without losing timeline fidelity.

### 7.6 ToS posture

Roblox prohibits automation regardless of method. Read-only features (5.3, 5.5, 5.7, and 5.8 minus
plaza walking) carry no account risk. Anything in the actuation plane should run on an alt, not the
account holding inventory. Note the nuance: BIG Games ships Auto Raid themselves, so supervising their
automation is a materially softer posture than driving the game through pixels.

### 7.7 Economy alerting — different decay, different rules

7.4 set the batching rule for maze events. The economy plane needs its own, because the things it
watches decay on completely different timescales:

| Signal | Decays in | Policy |
|---|---|---|
| hang | ~50 seconds | immediate |
| price move | hours | alert if large |
| mispricing | until someone takes it | alert **once** |
| config change | never | digest |
| capped currency | at event end | alert once, it is a standing loss |

The rule that matters: **never re-alert a standing condition.** A pet sitting at 0.4× RAP is news
the first time and noise every hour after — and a webhook that cries every hour gets muted, at
which point the one alert that mattered is muted too. `econwatch` remembers what it has said in
`kv` and stays quiet until the value moves materially (15–25% bands).

Cadences are taken from upstream, not from taste: RAP is cached 4 h upstream so snapshotting faster
re-reads identical bytes; a public profile refreshes on a 30 min cooldown so the wallet follows it;
the tape sweep is bounded per pass.

### 7.8 Crawler hygiene

The tape reads other people's **deliberately published** profiles through the vendor's own
documented endpoint. That is the sanctioned path, and it still deserves restraint:

- Bounded three ways — pages, wall clock, and a per-slug cooldown — so a sweep never re-reads a
  profile inside its refresh window.
- A public read spends the *target's* refresh quota. Re-reading them costs them something and
  gains us nothing, which is why the cooldown is a correctness requirement, not politeness.
- 100 req/min per IP is shared across every public endpoint; `pubapi._throttle` holds the whole
  process to 75.
- Nothing is stored against a Roblox username beyond the slug needed to dedupe fills. 7.3's
  redaction still governs anything leaving the machine.

---

## 8. Build order — rewritten

The original table gated P2–P7 on registering an OAuth app. **Nothing is gated on that any more.**
Every feature below runs on public endpoints; the only prerequisite is a toggle in the in-game
dashboard, and `profile` is already on.

| # | Feature | Vision | Needs | Status |
|---|---|---|---|---|
| P0 | Hang watchdog + rejoin | no | — | **done** |
| P1 | Log recorder + shape catalog | no | — | **done** |
| P2 | Event tab (odds, cost, yield) | no | — | **done** |
| P2e | Event points / currencies | no | `profile` ✅ | **done** (4.6) |
| **E1** | **Odds audit + luck fit** | no | `profile` ✅ | **done** (6.7, 6.8) |
| **E2** | **RAP/exists snapshots + movers** | no | — | **done** (3.6, 6.10) |
| **E3** | **Price tape crawler** | no | — | **done** (6.9) |
| **E4** | **Economy webhook alerts** | no | webhook URL | **done** (7.7) |
| P4 | Gain tracker | no | `inventory` toggle | unblocked, not built |
| P6 | Trade assist | no | `trades` toggle | unblocked, not built |
| P7 | Booth analytics | plaza only | `booth` toggle | unblocked, not built |
| P3 | Boost keeper | drift check | **mastery level** | **blocked — see 9.2** |
| P2.5 | Damage calculator | 1 readout | 1 HUD number | unchanged |
| P5 | Macro library | yes | — | unchanged |
| **R1** | **Rank board — goals named, planned, worked** | optional | `profile` ✅ | **done** (11) |

**Stack:** unchanged and deliberately stdlib-only — `http.server` + SSE + sqlite3 + urllib. The
economy plane added ~1,000 lines and no dependency.

---

## 9. What we gain, and what we don't

The honest ledger. Everything below was verified live on 2026-08-19 unless marked.

### 9.1 What we now get for free

| Signal | Source | Was |
|---|---|---|
| Every currency balance, live | `profile.Currency` | "cannot be confirmed without a token" |
| Lifetime per-egg trial ledger (3.38M opens) | `profile.PurchasedEggs` | unknown to exist |
| Lifetime per-pet hit counts | `profile.PetHatchCount` | unknown to exist |
| **Realised luck multiplier, with CI** | fitted from the two above | "not in the config" |
| 68 lifetime Statistics counters | `profile.Statistics` | needed OAuth |
| RAP + exists for ~16,700 variants | `/api/rap`, `/api/exists` | thought to need OAuth |
| Real transaction prices, timestamped | public `booth` / `trades` | did not exist in the plan |
| Any opted-in player's full inventory | `/v1/players/:slug` | impossible (OAuth is self-only) |
| 3,594-player directory + search | `/v1/players*` | did not exist in the plan |
| Clan/league standings, battle rewards | `/api/clans`, `/v1/leagues` | did not exist in the plan |

### 9.2 What we still do not get

| Gap | Why it is hard | Route |
|---|---|---|
| **Mastery level** | `profile.Mastery` is **XP**; perks are keyed by level 1–99; the curve is published nowhere across all 14 trees | read once off screen, or fit the curve from observed level-ups. **This blocks the boost keeper** (4.8) |
| Fiesta Huge/Titanic/Gargantuan point tracks | absent from `profile`, absent from the log | vision only |
| Maze Progress tier, Fiesta Goals sidebar | absent from both | vision only |
| Base power of Huges/Titanics/Gargantuans | API publishes every multiplier and withholds the base (4.7) | calibration, 5.9 — unchanged |
| Luck multiplier *shown on screen* (43500x) | not in config | 6.8 infers the **realised** value instead, which is the more useful number |
| Live FFlag values | never exposed | 6.8 infers them from deviation |
| Anything about a **private** player | by design | genuinely out of reach — and correctly so |
| Hatches, opens, claims in the log | log is economically silent (2.5) | confirmed again: 57,580 archived lines, 2 "Coin" hits, both UI controllers |
| Write actions of any kind | **no write scopes exist** | the API is read-only by design; the human clicks accept |

### 9.3 Blocking questions — resolved

1. ~~Register the OAuth app.~~ **Void.** 3.5 removed the need entirely.
2. ~~Are event points reachable?~~ **Yes**, 4.6 — currencies and stats, not the tier tracks.
3. ~~Can live odds be inferred?~~ **Yes**, retroactively and at scale, 6.7 / 6.8.
4. **Still open:** is 9 prize rooms in 309 runs normal for Eternal mode? (2.4) Note the archives
   carry 236 `end-room to prize room portal FIRED` lines, which does not obviously square with 9 —
   worth resolving before anything is built on the prize-room rate.
5. **Still open:** what is a Vault worth against ~50 seconds? (6.6) Now *answerable* — the tape can
   price the Vault's contents where RAP cannot.
6. **New:** `Chest Breaker` / `Mega Chest Breaker` on Fiesta Vaults, and `Pinata Basher` — unchanged,
   still one-line answers that change loadout advice.

### 9.4 The single largest actionable finding

`Currency.FiestaCoins` reads **999,999,999,999** — a saturated counter — and
`PurchasedEggs` contains **zero Pinata eggs of any kind.**

Pinata eggs cost 300 FiestaCoins. At the *published* odds and no luck at all, the 1-in-2,000,000
`Alebrije Pegasus` has an expected cost of 600,000,000 coins — the balance covers that **1,666×**.
At the fitted ~17× luck it covers it **28,000×**.

Meanwhile the counter is at its cap, so **every FiestaCoin earned from here is discarded**, and the
currency is worth exactly zero the moment the event ends. There is no scenario in which not spending
is correct. Caveats worth stating plainly: the egg chain is progression-gated, so the high eggs may
not be reachable yet, and the Pinata *commons* are dust (RAP 0 against 850M–1.7B in existence) — the
value is entirely in the rare tiers. `econwatch.check_wallet` now alerts on any saturated currency,
because a capped balance is a standing, decaying loss rather than a number to admire.

---

## 10. Automation plane

The goal is AFK efficiency: the game plays, you *monitor*. Sections 1 and 7.6 already put
actuation in the design — `SendInput` on a foregrounded window, no injection — so this is that
plane built out, not a new posture.

### 10.1 What is reliable, and what is not

| Piece | Plane | Confidence |
|---|---|---|
| Pick + join a server | Roblox public API + launch URI | **solid** |
| Confirm the join landed | client log | **solid** |
| Know what an item is worth | API + price tape (6.9) | **solid** |
| **Find who is selling it right now** | **screen only** | **the weak link** |
| Read the price off the stand | screen only | needs a taught glyph atlas |
| Walk to the stand | input + screen | no position data exists |
| Confirm the purchase | inventory diff | solid, lags a refresh cooldown |

**The fourth row decides the design.** There is no live-listings endpoint. The public API exposes
booth *history* — completed sales with a price and a timestamp — and nothing about what sits on a
stand right now. So the buy path cannot be driven from data; it has to read the plaza. The engine
is built so the reliable rows never depend on the unreliable ones: hopping and valuation work with
zero calibration, and only the buy path needs vision.

### 10.2 Server hopping `[V]`

`https://games.roblox.com/v1/games/<placeId>/servers/Public` is unauthenticated and returns
`id` (the jobId), `playing`, `maxPlayers`, `fps` and `ping`. Picking a target is therefore a data
problem, not a vision one — no clicking through the in-game browser. Measured live: **85–88 of 100
servers usable** after filtering for ping, fps and free slots.

A launch is confirmed from the client log, never assumed: every join writes
`! Joining game '<jobId>'`, which `parse.py` already extracts. A hop that produces no matching join
line is a *failure the routine retries*, not a silent no-op. Visited jobIds are remembered with a
2 h cooldown, because the server you just left is usually the emptiest and is exactly where a naive
picker loops back to forever.

### 10.3 The rails — four, all on by default

Actuation on a foregrounded window means that if focus is lost mid-sequence, the next keystroke
lands in whatever took focus. That is the failure mode the rails exist for.

| Rail | Behaviour |
|---|---|
| **Dry run** | The default. Nothing reaches the OS; every intent is still recorded, so a whole pass can be watched safely. |
| **Foreground guard** | Every event verifies Roblox is frontmost first. Lose focus, abort the run. |
| **Panic key** | Scroll Lock, polled via `GetAsyncKeyState` so it works while the game holds focus. Latches the kill switch. |
| **Budget** | A hard event ceiling *and* a wall-clock deadline per run, plus an optional spend cap. A stuck state machine otherwise stops being stuck and starts being a thousand keypresses. |

A movement key is released in a `finally`, including when a rail trips mid-hold — a stuck `W`
walks the character into a wall indefinitely.

### 10.4 Obstacles are transitions, not exceptions

Every step declares what happens when it fails: `retry`, `recover`, `rehop`, `skip`, or `abort`.
The failure modes here are ordinary and constant — a join bounces, a dialog eats a click, a stand
is gone by the time you walk to it — and a machine that treats them as exceptions spends its life
crashed.

The loop **fails closed**: an outcome the pass loop does not recognise aborts the run. This was a
real defect, caught in rehearsal — a hop whose retries were exhausted returned an unhandled
outcome and the loop *advanced to the next step*, so a failed join was followed by a buy, clicking
in whatever server the character happened to be standing in.

### 10.5 Two things the engine will not do

- **Guess a price.** If the glyph atlas is untaught or a digit scores below threshold, the stand is
  skipped. A misread digit is an order of magnitude and this module spends currency. The sniper
  refuses to *arm* at all until calibration exists, rather than failing halfway through a run with
  the budget half spent.
- **Hide itself.** No timing obfuscation, no injection, no anti-detection. Delays exist because
  menus animate and a click landing before a panel finishes opening hits the wrong element — that
  is a correctness requirement, not a disguise. Roblox prohibits automation regardless of method
  (7.6): **run this on an alt, not on the account holding the inventory.**

### 10.6 Rehearsal — validating without the game `[V]`

The buy path cannot be validated by reading it, and the interesting behaviour is what it does when
things go wrong — which is exactly what cannot be arranged on demand in a live plaza. `rehearse.py`
scripts a synthetic one and runs the **real** state machine against it. Nothing inside the engine
is mocked; the steps, retries, recoveries and budget checks under test are the same objects that
run for real.

| Scenario | Required behaviour | Result |
|---|---|---|
| `clean` | buys under cap | bought at 1M |
| `no_stands` | sweep camera, then rehop | rehop, spent 0 |
| `unreadable` | skip, never guess | spent 0 |
| `overpriced` | skip | spent 0 |
| `dialog_missing` | recover, do not buy | spent 0 |
| `bait_and_switch` | sign cheap, dialog dear — refuse | spent 0 |
| `join_fails` | never reach the buy step | spent 0 |
| `focus_lost` | abort the run | spent 0 |

`bait_and_switch` is the one worth being pedantic about: it is the only scenario where a plausible
implementation loses real currency, and the engine re-reads the price **on the confirm dialog**
specifically to defeat it.

The harness itself had a defect worth recording: `step_focus` consulted the *real* desktop, so a
rehearsal passed or failed depending on whether a Roblox window happened to be foreground at that
moment. An intermittent safety net is worse than none. The window helpers are patched now, and the
suite is deterministic across repeated rounds.

### 10.7 Calibration — what is still needed before the sniper runs

Hopping needs nothing. The buy path needs, once:

1. A `booth` template — a crop of a stand from the plaza.
2. An `interact` template — the "press E" prompt.
3. A `buy_button` template — the confirm control.
4. A glyph atlas for the digits, plus `K`/`M`/`B`/`T`.
5. Two regions: `booth_price` and `confirm_price`.

All five are captured from the Automation tab against a live frame. Until they exist the routine
reports itself **blocked** with the specific missing pieces, and will not start.

## 11. The rank plane `[V]` — the quests are data, the verbs are not

Added 2026-08-20, verified live against rank 12 on the account.

### 11.1 The board is published `[V]`

`profile.Goals` is the four active rank goals, live:

```json
"Goals": {"1": {"Type": 21, "Amount": 1350, "Progress": 0, "Stars": 1, "UID": "e5b236e0…"},
          "2": {"Type": 76, "Amount": 1,    "Progress": 0, "Stars": 2, "UID": "b76f3b1e…"},
          "3": {"Type": 20, "Amount": 2000, "Progress": 0, "Stars": 3, "UID": "8e319201…"},
          "4": {"Type": 38, "Amount": 5,    "Progress": 0, "Stars": 4, "UID": "f43dd7b5…"}}
```

with `Rank: 12`, `RankStars: 8`, `GoalsCompleted: 733` beside it. **No OCR is needed to read a
rank quest**, and per principle 1 none is used: anything the API answers must never be answered
by pixels.

The `Ranks` collection supplies the other half — per rank, one goal *pool* per star slot,
`MaximumActiveGoals`, the reward ladder keyed by `StarsRequired`, and `RankUpRewards`. Slot *i*
awards *i* stars, so a full board is worth 10. Rank 12 tops out at `StarsRequired: 15`; at 8
stars held and 10 on the board, finishing all four ranks up to Guardian.

**57 configs for 40 ranks.** Ranks 16–35 were renamed on 2026-05-02 (Overlord → Vanguard, and
nineteen more) and the retired configs are still served. Newest `dateModified` per `RankNumber`
wins, or the app shows names the game stopped using a year ago.

### 11.2 `Type` has no published enum `[V]`

A full sweep of all 36 collections returns no mapping from a goal `Type` to a meaning. 30 distinct
types appear across the 2,952 goal slots in the 40 rank configs. Three things about them *are*
facts, taken off the configs rather than guessed:

- **Qualifiers.** Type 1 always carries `BreakableType` (Safe/Present/Coin); type 7 always carries
  `CurrencyID: Diamonds`; 12 carries `PotionTier`, 13 `EnchantTier`, 34 `PotionTier`. The
  *resource* is certain even where the verb is not.
- **Groups.** 37/38/39 always ship in the same pool at the same amount — one mechanic, three
  variants. So do 14/15, 25/26, 40/41, 43/44, 45/46, and 12/13 at matching tiers.
- **Reach.** Type 21 is the workhorse (636 slots, amounts 40–5,000, every rank 2–40); 76 only
  appears from rank 10, which dates it to a later update.

### 11.3 The verb is learned by correlation `[V]`

`profile.Statistics` is 68 named lifetime counters. A goal's `Progress` must be one of them. So:
snapshot `Goals`, `Statistics` and `Currency` together on the refresh cooldown; when a goal's
progress rises by Δ, intersect the set of counters that rose by *exactly* Δ. Two consistent
observations with one survivor confirm the type, and `'Breakables Broken'` becomes
`"Break breakables"`.

The strictness is deliberate. Counters here move in the millions (`Breakables Broken` = 2,409,877,
`Eggs Opened` = 3,384,014); a tolerance band would confirm the wrong counter inside an hour.

Five certainty levels, and the UI prints whichever applies rather than flattening them:
`confirmed` (proven) → `labelled` (human) → `structural` (config names the resource) → `guess`
(hypothesis, basis printed) → `unknown`. A fresh install starts at 8 guesses and 22 unknowns.

This is 6.4 (Statistics auto-discovery) delivering something the spec did not anticipate: the
counters are not just a dashboard, they are the decoder for the quest system.

### 11.4 The two clocks `[V]`

A public view refreshes on the player's own 30 min cooldown. So `Progress` is authoritative and
up to half an hour stale, while the on-screen quest card is live and is pixels. The split:

| Question | Plane |
|---|---|
| what are the four goals, and their targets | API — the only source |
| is a goal finished | API — a UID that stops being served after reaching its amount |
| how far along is it *right now* | optional `rank_goal_1..4` screen regions, else the API |

With no calibration `read_screen_progress()` returns `{"available": false}` with the reason, and
every caller falls through to the slower clock. Vision is never asked what a goal *is*.

### 11.5 Stars per hour, not goals per hour `[V]`

Slot 4 is worth 4× slot 1, so the plan orders by stars per hour. Rates come from our own
snapshots, counting only intervals under 6h where something moved — an idle night would otherwise
halve every estimate, and the number an ETA wants is "while you are playing". Where a goal type
has been watched end to end before, `goal_done` supplies a measured median duration, which beats
any rate model built out of lifetime counters.

### 11.6 `rank_grind`, and the rail that defines it

`pick → baseline → work → verify`, looping. `verify` re-reads the API and asks one question: did
the counter move? Movement is logged as evidence and feeds 11.3. **Two windows of no movement drop
the goal and re-plan** — that is evidence about the type, not a failure.

Two rails on top of the four in 10.3:

1. **A tactic that spends is never armed on an unconfirmed type.** `idle_farm` clicks nothing and
   spends nothing, so it may run against a hypothesis — running it is how the hypothesis resolves.
   `hatch_hold` costs eggs and waits for `confirmed`. Asserted in self-test `[14]`.
2. **An unrefreshed upstream snapshot is not a stall.** The work window defaults to the 30 min
   cooldown, and a byte-identical read is reported as the cooldown it is.

ToS posture is unchanged from 7.6 and 10.5: nothing here hides itself, actuation is opt-in, dry
run is the default, and this belongs on an alt.

### 11.7 What the rank plane still does not get

| Gap | Why |
|---|---|
| the meaning of 22 goal types | needs observation — they name themselves as they are played |
| the rank-up star threshold, stated | inferred from the top `StarsRequired`; the config never says "this is the threshold" |
| goal rerolls | a UID vanishing short of its amount is recorded as `left`, but the reroll mechanic itself is unpublished |
| menu-driven goals | machines, shops and inventory panels are click paths that move between updates — tracked, never driven |

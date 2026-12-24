# OEC Tariff integration: functional design

## 1. Overview

`oec_tariff_au` is a Home Assistant custom integration that shows an Australian network
tariff's prices and measures the demand charge a site is billed on that tariff. It backs
PRICE-05 (the home's network tariffs are known) and PRICE-06 (demand windows come from the
tariff).

- **Boundary.** It owns its config entries, one HA Store per entry, and the sensors of each
  entry's device. It does not own tariff data: every rate, window and charge comes from
  tariff-service. It does not meter power: it samples one power entity the site already has.
- **Reads.** tariff-service over HTTPS (default `https://api.openenergy.org.au/api/v1`), and the
  configured power entity's state.
- **Writes.** Sensor states, the entry's Store, and RestoreEntity extra data on the Month
  Peak Demand sensor.
- **Independence.** No pip requirements; HA's aiohttp session only. Business logic
  (`demand_windows.py`, `charge_tracker.py`) imports nothing from `homeassistant`; no test
  enforces this.

## 2. Data Model

### Config entry data

| Key | Type | Purpose |
|---|---|---|
| `dnsp` | str | DNSP code, as tariff-service lists it |
| `tariff` | str | tariff code within the DNSP |
| `api_url` | str | tariff-service base URL. The config flow writes the default and its own requests always use it |
| `power_entity` | str, optional | entity id of a `power` sensor in W or kW; demand is measured only when set |
| `billing_day` | int 1 to 28 | day the billing month starts; default 1 |

### Store `oec_tariff_au.demand_windows.<entry_id>`, version 1

| Key | Type | Purpose |
|---|---|---|
| `fetched_at` | ISO datetime or null | when the month holding now was last fetched |
| `months` | list of `{start, end, body}` | cached ranges `[start, end)`; `body` is the `/calculate/demand-windows` response verbatim |
| `detail` | object, optional | the last tariff detail (`/tariffs/<dnsp>/<tariff>`) |
| `dnsp_time_zone` | str, optional | the DNSP's IANA time zone |

`detail` and `dnsp_time_zone` are written only when held. On load:
- a `detail` that is not an object, or a `dnsp_time_zone` that is not a non-empty string,
  counts as not saved; a Store without a `detail` leads to a first start (rule 3.2);
- a month whose `body` has no `charges` key is skipped;
- a month that cannot be read is dropped, and the next refresh saves the Store without it: a
  month that is not an object, a missing `start`, `end` or `body`, a bound that is not ISO or
  has no UTC offset, a `body` that is not an object, or a charge or charge window that cannot
  be read;
- a month that does not start on the current billing day is dropped, and the next refresh
  saves the Store without it;
- a `fetched_at` that is missing, not ISO or without a UTC offset counts as never fetched, so
  the next refresh fetches the month holding now.

The Store is deleted when the entry is deleted.

### Month Peak Demand restore data (state version 2)

`{version: 2, last_reset, trackers: [{period, months, charge, state}]}`, where `state` holds
`month_peak_kw`, `month_peak_recorded_at`, `previous_month_peak_kw`, `monthly_peaks_12`
(list of `[kW, ISO time or null]`, or plain kW numbers, at most 12), `last_reset`,
`rate`, and for an open `daily_window_avg` day `day_start` (ISO midnight), `day_sum` (kW) and
`day_count`; `day_start` null or absent means no open day. A saved `rate` applies only to a key the tariff no longer lists; a listed key takes
the cached or detail rate. A blob without `version` is a single-tracker blob and restores
onto one charge (rule 3.12).

Restore takes what it can read; a value it cannot read counts as not saved:

- a time that is not ISO with a UTC offset (`last_reset`, `month_peak_recorded_at`,
  `day_start`, a `monthly_peaks_12` time) is null. A peak whose time is dropped keeps its kW;
- `month_peak_kw` or `previous_month_peak_kw` that is not a finite number of at least 0 is 0;
- a `monthly_peaks_12` entry whose kW is not such a number is dropped, and a
  `monthly_peaks_12` that is not a list is empty;
- an open day restores only when `day_start` is readable, `day_sum` is such a number and
  `day_count` is a whole number of at least 0;
- a `trackers` entry whose `period` is not text, or whose `months` is neither null nor a list
  of whole numbers, is skipped; a `trackers` that is not a list restores no tracker.

Month Peak Demand starts the manager whatever the restore data holds; a restore that still
fails is logged as an error and measurement starts from what was restored before it.

## 3. Business Rules

### Setup and refresh

3.1 **Setup with a saved detail.** When the Store holds a `detail`, setup seeds the
coordinator with it and with the saved time zone, loads the platforms, and starts the rate
update and the windows refresh as entry background tasks. Setup does not wait on
tariff-service. A saved zone that is not a valid IANA key counts as missing and is resolved
by the first update.

3.2 **First start.** With no saved detail, setup fetches the rate, the DNSP time zone, the
tariff detail and the windows before the platforms load. A failed rate or time zone request,
a 429, an active backoff, or a detail still missing raises `ConfigEntryNotReady`, so HA
retries setup.

3.3 **Saving service data.** After every coordinator update, the detail and the time zone
name are saved to the Store when both are known and either changed.

3.4 **Rate update.** Every 300 s the coordinator fetches `/calculate/current-rate` for now.
The DNSP time zone is fetched from `/dnsps` when not yet known. The tariff detail is fetched
when missing or 24 h old; a failed detail fetch keeps the previous detail and is retried on
the next update. A seeded detail counts as never fetched, so the first update refetches it.
A failed `/dnsps` request fails the whole update, even after a good rate.

3.5 **Shared backoff.** A 429 from tariff-service starts a backoff, keyed by the API base URL
and shared by every entry and the config flow on the instance. Its length is the
`Retry-After` header (seconds or HTTP date), else 60 s. No request goes to that URL until it
ends. During it, or on the 429 itself:

| Request | Outcome |
|---|---|
| rate, `/dnsps` | the update fails; after setup, the next update runs at the backoff end plus 1 s |
| tariff detail (coordinator) | skipped; the previous detail is kept |
| demand-windows range | skipped; that range is not fetched this refresh |
| config flow DNSP and tariff lists | the form shows `rate_limited` |
| config flow demand check | fails open: the demand step is shown |

Check: `Retry-After: 120` at 10:00:00 gives no request before 10:02:00.

### Demand windows

3.6 **Billing month.** The billing month holding `now` is `[start, end)`, where `start` is
midnight in HA's configured time zone on `billing_day` on or before `now` and `end` is the same day a month later.
Check: billing day 15, now 2026-11-10 12:00 gives `[2026-10-15 00:00, 2026-11-15 00:00)`.

3.7 **Cache refresh.** A refresh fetches the billing month holding now when it is 24 h old
or does not cover now, and the month holding `now + 24 h` when that instant is uncovered.
One refresh runs at a time. Months that ended, or that start off the current billing day,
are dropped. A refresh runs at setup, at each billing reset, and on each coordinator
update that HA notifies. HA does not notify a failed update that follows a failed update,
so through a sustained rate outage the windows are refreshed, and the detail saved, only
at the billing reset.

3.8 **1 July cut.** A 404 for a range crossing 1 July (DNSP clock) is retried once ending at
that 1 July, provided it is still ahead. The cached month is then partial. A partial month
holding now is refetched at most once an hour.

3.9 **Service version.** A demand-windows body with no `charges` key (tariff-service before
0.10.0) is not cached, and one warning is logged until a body with `charges` arrives.

3.10 **Charges.** A charge's identity is `(period, sorted months)`. Entries sharing a key
merge their windows; the charge fields come from the entry whose first window starts last.
A window is half-open, `start <= t < end`, compared as UTC instants.

### Demand measurement

3.11 **Sampling.** Every 30 s, with a power entity configured and the tariff detail listing
`demand_charges`, the manager:
1. resets the billing month when its start has passed since `last_reset`, or when there is
   no `last_reset` (rule 3.13);
2. aligns the trackers with the cached charges (a new key gets a tracker; an out-of-season
   key takes the detail's charge);
3. reads the power entity: `unknown`, `unavailable` or a non-number is skipped; a `W` unit is
   divided by 1000;
4. when no cached month covers now, closes every pending 30 min block and records nothing; an
   open `daily_window_avg` day stays open;
5. otherwise feeds each tracker the reading, in window when its charge's windows hold now.

Check: `4500` with unit `W` is sampled as `4.5` kW.

3.12 **Trackers.** Each charge key has one tracker. An out-of-window reading closes a
pending 30 min block and is dropped. Blocks are 30 min, aligned on `:00` and `:30` in HA's configured time zone. Per
`measurement_method` (default `30min_avg`):

| Method | Block value | Month peak |
|---|---|---|
| `30min_avg` | mean of the block's readings | highest block value |
| `30min_max`, `rolling_12month_max` | highest reading in the block | highest block value |
| `monthly_peak` | none | highest single reading |
| `daily_window_avg` | mean of the day's in-window readings | highest day value |

A `daily_window_avg` day runs from midnight to midnight in HA's configured time zone and
holds every in-window reading of that day; an out-of-window reading does not close it. The
day closes at the first reading of a later day, in window or not, or at the billing reset;
its mean is then a candidate peak, recorded at the day's midnight.
Check: in-window readings 8.0 kW at 17:00 and 2.0 kW at 22:00 on one day give a day value of
5.0.

Peaks are rounded to 3 decimals. `peak_period: rolling_12_months` makes the chargeable
demand the highest of this month's peak and the last 12 closed months; otherwise it is this
month's peak. A single-tracker restore blob goes to the first detail charge the cache lists
now, else the first detail charge; it is dropped when no detail charge has a tracker.
Check: readings 4.0 and 6.0 kW in one block give 5.0 (`30min_avg`) or 6.0 (`30min_max`).

A `measurement_method` outside the table is measured as `30min_avg`, with one warning per
tracker per such method, naming the method and the charge key. An absent or null method is
the default and is not warned.

3.13 **Billing reset.** At the first sample on or after midnight of `billing_day` in HA's configured time zone, each
tracker closes its pending block and any open day, records its peak as the previous month's and in its 12-month history, and
starts at 0. On a first sample with no restored `last_reset`, this closes a 0 kW month into
the history. A key neither the cached month nor the latest detail lists is removed, unless
there is no cover or no detail listing charges, when none is removed. A restored key the
tariff no longer lists bills at its saved rate until then.

3.14 **Stop and unload.** On HA stop, every pending 30 min block is closed before
RestoreEntity saves state; an open `daily_window_avg` day is saved open and continues after a
restart on the same day. On unload, the manager closes pending 30 min blocks, keeping an open
day, and stops before the platforms unload.

3.15 **kVA charges.** A charge with `unit: kVA` is measured from the kW power entity, as a
stand-in, and marked `measured_as: kW`.

### Entities and availability

3.16 **Tariff sensors** (Current Rate, Current Period, Daily Supply Charge, Tariff Name, and,
when the detail at setup lists demand charges, Demand Rate) are unavailable until tariff-service has
answered since this start, and while the last update failed. Demand Rate is the highest rate
among the charges `/calculate/current-rate` lists in force now (from tariff-service 0.12.0,
those in their `billed_months`), `0.0` when none is.

3.17 **Demand Window** exists when the detail at setup lists demand charges. It is `active` while any cached charge's window holds now, else
`inactive`, with `active_charges` listing the periods. It is unavailable while no cached
month covers now, whatever tariff-service's state. It writes its state at every bound of
any charge's window, so `active_charges` follows overlapping charges, and at the end of the
cached month.

3.18 **Demand sensors** (Month Peak Demand, Monthly Demand Charge, Demand Surcharge) exist
when a power entity is configured and the detail at setup lists demand charges. They are
always available. They write their state on each coordinator update HA notifies, and
whenever a sample changes a peak, the set of trackers or the last reset, through a
tariff-service outage too.
- Month Peak Demand is the highest chargeable demand across the charges, in kW.
- Monthly Demand Charge is the sum, over the charges billed this month, of chargeable demand
  times rate, rounded to cents. A charge is billed when any calendar month from the start of
  the billing month holding now (rule 3.6) to now, in HA's configured time zone, is in its
  `billed_months`, else in its `months`; a charge with neither is billed every month. The
  `charges` attribute gives a charge not billed this month the amount `0.0`.
  HA's configured time zone governs the billed month, as it governs the billing month and
  the billing reset (rules 3.6 and 3.13). Demand Rate follows `/calculate/current-rate`,
  which lists the charges in force by the date on the tariff's clock. Where HA's zone is
  not the distributor's, the two can differ between the two midnights at a month start.
  Check: 5.0 kW at 10 $/kW plus 2.0 kW at 5 $/kW gives `60.00`. A 4.0 kW peak at 5.454 $/kW
  on a charge with `months` 11 to 3 and `billed_months` null gives `0.00` in June and `21.82`
  with `billed_months` 1 to 12; with billing day 15 it gives `21.82` on 5 April (the billing
  month began on 15 March) and `0.00` on 5 May.
- Demand Surcharge is the sum, over charges with a chargeable demand above 0 and cached
  windows, of rate divided by that charge's window hours in the cached month, rounded to 5
  decimals. While the month holding now is partial
  (`partial_month: true`) it is unknown when any such charge exists, and `0.0` when none
  does. Check: 10 $/kW over 100 window hours gives `0.1`.

3.19 **Entity set.** The entity set is fixed at setup from the detail then held: a tariff
that gains demand charges or export terms creates their entities at the next reload. Any options change
(power entity or billing day) writes the entry data and reloads the entry.

3.20 **Export sensors.** Export Credit exists when any `export` entry of the detail at setup
has a `credit_rate` that is a finite number, and Export Charge when any has such a
`charge_rate`. A tariff with a charge and no credit (SA Power Networks RSR) has Export Charge
only. Their availability is that of the tariff sensors (rule 3.16).
Both are in `$/kWh` and positive: Export Credit is paid to the household per exported kWh,
Export Charge is paid by it.

| `export` on `/calculate/current-rate` | Export Credit | Export Charge |
|---|---|---|
| an object | `credit_rate` | `charge_rate` |
| an object, the rate null (outside its window or season) | `0.0` | `0.0` |
| null, absent or not an object | unknown | unknown |
| an object, the rate neither null nor a finite number | unknown | unknown |

On a tariff with a free export allowance, Export Charge is the rate above the allowance,
whether or not the allowance is used up. Each sensor's `terms` attribute lists one entry per
detail `export` entry, empty when no detail is held:

| Sensor | `terms` fields | Detail `export[]` fields |
|---|---|---|
| Export Credit | `rate`, `start`, `end`, `months`, `days`, `public_holidays` | `credit_rate`, `credit_window_start`, `credit_window_end`, `credit_season_months`, `days`, `public_holidays` |
| Export Charge | the same six, then `free_threshold_kwh`, `free_threshold_period`, `free_threshold_rollover` | `charge_rate`, `charge_window_start`, `charge_window_end`, `charge_season_months`, `days`, `public_holidays`, and the three `free_threshold_*` fields |

Check (Energex 96200): 18:00 on 24 December gives Export Credit `0.12195` and Export Charge
`0.0`; 12:00 on 24 July gives `0.0` and `0.0221`; 12:00 on 24 December gives `0.0` and `0.0`.

## 4. API Specification

### Consumed (tariff-service, external)

| Request | Used for |
|---|---|
| `GET /dnsps` | DNSP list (config flow) and the DNSP's `timezone` |
| `GET /tariffs/<dnsp>` | tariff list (config flow): `code`, `name`, `tariff_class` |
| `GET /tariffs/<dnsp>/<tariff>` | tariff detail: `daily_supply_charge`, `demand_charges` with `measurement_method` and `billed_months`, `export` terms (coordinator and config flow) |
| `GET /calculate/current-rate?dnsp&tariff&datetime` | the rate now, its period, the `demand_charges` in force, the `export` rates in force |
| `GET /calculate/demand-windows?dnsp&tariff&start&end` | per-charge windows for a range; needs 0.10.0 or later |

Every request has a 10 s timeout and honours the shared backoff (rule 3.5).

### Served (Home Assistant, internal)

One device per entry, `Tariff (<dnsp>/<tariff>)`, holding the sensors of rules 3.16 to 3.18 and 3.20.
The config flow has three steps: DNSP, tariff, and the optional power entity and billing
day. The tariff step labels each tariff `code · Class · name`, or `code · name` when the
tariff has no class or its name holds the class as a whole word in any case; the name is
shown as tariff-service gives it. It lists residential, business, large, any other class,
then no class, each by code, and stores the code. The third step is skipped when the tariff detail lists no demand charges, and shown when
that check fails. The options flow changes the power entity and billing day in the entry data, which reloads
the entry (rule 3.19).

## 5. Non-Functional Notes

- Requests per entry: one rate request per 5 min, one detail request per 24 h, and per windows refresh
  at most two ranges, each retried once on a 404. tariff-service rate-limits per remote IP, hence the
  shared backoff.
- An entry with a saved detail loads its sensors before any network request. Demand Window
  reads the Store and the demand sensors their restore data; the tariff sensors stay
  unavailable until tariff-service answers.
- Demand is measured through a tariff-service outage for as long as the cached months cover
  now (up to the end of the next billing month near a month end).
- No new infrastructure.

## 6. Project Structure

```
custom_components/oec_tariff_au/
├── __init__.py         setup paths, save of service data, unload, Store removal
├── config_flow.py      config and options flow
├── const.py            domain, config keys, defaults
├── coordinator.py      tariff-service requests, shared backoff
├── window_cache.py     the Store: cached months, detail, time zone
├── demand_windows.py   pure: charge keys, window membership, billing month
├── charge_tracker.py   pure: one charge's blocks and peaks
├── demand_manager.py   30 s sampling, billing reset, restore
├── sensor.py           tariff sensors, Demand Window, export sensors
├── demand_sensors.py   demand sensors
├── manifest.json       integration metadata and version
├── strings.json        config flow and entity strings
├── translations/       translated strings
└── brand/              icons and logo
```

`demand_windows.py` and `charge_tracker.py` import nothing from `homeassistant`; no test
enforces it.

## 7. Contract changes

- **Restore data, state version 2:** each tracker's `state` gains the optional keys
  `day_start`, `day_sum` and `day_count` (rule 3.14). Additive; the version is unchanged.
  Carrier: the Month Peak Demand sensor's RestoreEntity extra data. Consumer: the demand
  manager's restore. A blob without them restores with no open day; 1.4.0 reads a blob
  holding them and ignores them.
- **Restore data, state version 2:** no key added or changed. Restore drops a value it cannot
  read (section 2) instead of failing before measurement starts.
- **Store, version 1:** unchanged. Load drops a month or `fetched_at` it cannot read (section
  2) instead of failing setup.
- **tariff-service API:** needs 0.10.0 or later. Newly read, each optional: `tariff_class` on
  the tariff list, and from 0.12.0 `billed_months` and the `measurement_method` value
  `daily_window_avg`. A tariff without `tariff_class` is shown without a class; a charge
  without `billed_months` bills in its `months`. From 1.6.0, also optional: `export` on the
  tariff detail and on `/calculate/current-rate`. A tariff without them has no export
  sensors. Export terms with no window (`charge_window_start` null) apply all day, so the
  rate is in force at every instant.

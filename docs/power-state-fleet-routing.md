# Power-State-Aware Fleet Tiering & Wake-on-LAN Routing

**Origin:** `BOARD.md` §6 INTAKE (`2026-12-26`, `MEGATRON-10` candidate: *"power state as a QUEUE V Slice C routing input (WoL outer nodes, triad hot tier)"*)
**Module:** `freetalon/fleet/power_routing.py`
**Layer class (`INTAKE #21`):** `product_core` (pure generic fleet mechanism, stdlib-only, zero tenant/domain identifiers).

---

## 1. Motivation

FreeTalon's fixed 10-node NUC fleet does not autoscale new machines, but it does
not need all ten nodes burning idle power 24/7 during quiet periods. Splitting
the fleet into two power tiers keeps interactive/baseline latency zero while
letting outer nodes sleep until queue pressure genuinely demands them:

| Tier | Role | Auto-Sleep? | Wake Path |
|---|---|---|---|
| `HOT_TRIAD` | Always-on baseline triad (steady-state jobs, gossip, consensus) | **Never** | Always awake |
| `OUTER_WOL` | On-demand capacity tier (bursts, sharded gates, heavy batches) | Yes, after `idle_sleep_after_s` with `slots_used == 0` | IEEE 802.3 UDP magic packet (Wake-on-LAN) |

---

## 2. Deterministic Routing Precedence (`plan_power_routing`)

Given live per-node `NodePowerProfile` snapshots and `pending_slots`:

1. **Eligibility filter:** Exclude nodes in `DRAINING` or `OFFLINE` state, or
   nodes with a fresh `temp_c >= temp_ceiling_c`.
2. **Hot-tier absorption:** Allocate `pending_slots` across `AWAKE` `HOT_TRIAD`
   nodes first, preserving `QUEUE V Slice C` thermal-comfortable best-fit
   ranking (comfortable `>= 10 °C` headroom ranked by best fit; otherwise
   greatest thermal headroom; ties by `node_id`).
3. **Awake outer spillover:** If `HOT_TRIAD` cannot cover `pending_slots`, spill
   onto already-`AWAKE` `OUTER_WOL` nodes before waking any sleeping node.
4. **Wake-storm prevention:** Subtract expected capacity of currently `WAKING`
   `OUTER_WOL` nodes (whose `now_s - wake_requested_at_s <= wake_boot_timeout_s`)
   from the remaining deficit before issuing new WoL packets.
5. **Wake-timeout honesty:** Any `WAKING` node past `wake_boot_timeout_s` is
   reported in `timed_out_wakes` and excluded from in-flight capacity so a
   failed wake never stalls spillover onto healthy sleeping peers.
6. **Minimum-node WoL wake:** If deficit remains, select the fewest `SLEEPING`
   `OUTER_WOL` nodes (largest `slots_total` first, ties by `node_id`) needed to
   cover the deficit and emit `WakeAction` records.
7. **Idle-sleep reclamation:** When `pending_slots == 0`, emit `SleepAction`
   only for `AWAKE` `OUTER_WOL` nodes with `slots_used == 0` and
   `now_s - idle_since_s >= idle_sleep_after_s`. `HOT_TRIAD` and busy nodes are
   **never** recommended for sleep.

---

## 3. CLI Usage

```bash
# Compute a tiered placement / wake / sleep plan from a JSON state file
python3 -m freetalon.fleet.power_routing plan \
  --state fleet_power_state.json \
  --pending-slots 14 \
  --idle-sleep-s 600 \
  --json

# Dry-run or send a 102-byte IEEE 802.3 Wake-on-LAN magic packet
python3 -m freetalon.fleet.power_routing wol \
  --mac aa:bb:cc:dd:ee:ff \
  --broadcast 10.50.0.255 \
  --port 9 \
  --dry-run \
  --json
```

# Fleet gossip — module contract

`freetalon.pairing.gossip` is the fleet's word-of-mouth layer: every
claimed node console periodically broadcasts one tiny signed state
packet to its peers on the fleet segment, and every node keeps a peer
table of what it has heard. This file is the contract for that layer —
the packet, the table, and the tests all answer to what is written
here. It is a companion to `CONTRACT.md`, whose vocabulary and
discipline it follows; where the two disagree about the pairing and
fleet channels, `CONTRACT.md` wins.

## The boundary (read this first)

Gossip carries **health and display state only**. A peer table is
eventually-consistent hearsay: it can be stale, partitioned, or — if a
fleet node's key material is ever compromised — forged. It is
therefore **never an authority for a control decision**. Work
claiming, update application, pairing, and every other act with
consequences keep their existing paths (`CONTRACT.md`, DESIGN.md
§13) and must never read the peer table. The table's only consumers
are displays: the console's peer view, and the screensaver's
degradation language, which renders the stages defined here. Code at
the peer-table read path carries this warning in its comments; a
future feature that wants more than display must come back here and
re-decide it in the open, not grow quietly out of a display read.

## Roles

- **Peer** — a claimed node console (`node_console.py`). It emits its
  own state packet every few seconds and records the packets it
  hears. A node with no key material yet (it has not completed a
  fleet report since boot) is gossip-deaf and gossip-mute: there is
  no unauthenticated mode, not even a listen-only one, because an
  unverifiable packet must not reach even a display.
- **Fleet server** — key issuer only. It generates the gossip group
  key once and returns it in the `POST /fleet/report` response (see
  Key material). It is not a gossip relay and not a gossip peer: the
  covey's health must not be baked into the central check-in, so the
  peer mesh runs at full function with the server dark.
- **Console read path** — the peer view on any node's screen: the
  fleet as known *from here*, with honest ages, usable to answer
  "why are you in the lab" at the node itself.

## Transport

UDP broadcast on the fleet segment, port **47847** (override:
`FREETALON_GOSSIP_PORT`). The segment is an isolated, unrouted VLAN
with no gateway and no internet egress (DESIGN.md provisioning
posture), so broadcast reaches exactly the covey and nothing else.
One send per interval reaches every peer — no address book, no
connection state, nothing to maintain — which is why broadcast wins
over multicast (switch IGMP behaviour is an unknown the design does
not need) and over unicast fan-out (a node has no peer address book;
the only fleet view it could copy one from is the operator's, which
nodes cannot read). The broadcast address is derived from the node's
own fleet-segment address (the /24 broadcast of the address a UDP
socket to the control side reports as its source), falling back to
`255.255.255.255`.

Cadence: one packet every **5 s**, jittered ±40% so the covey never
falls into lockstep. A node's self-report to the server runs every
300 s; gossip is deliberately two orders of magnitude chattier,
because its whole point is a *current* picture, and at ≤512 bytes a
packet the whole mesh costs under a kilobyte a second.

## Packet format

One JSON object, UTF-8, compact separators. **Hard bound: 512 bytes
on the wire.** The encoder enforces the bound by shedding digest
entries (oldest word first) and never by truncating mid-structure; a
datagram that arrives over the bound is not a gossip packet and is
dropped unread.

| field | type | notes |
|-------|------|-------|
| `v`   | int  | packet format version, `1` here |
| `t`   | str  | packet type; `"s"` is state. Other types are reserved |
| `id`  | str  | sender machine-id, 32 lowercase hex |
| `hn`  | str  | sender hostname, display only |
| `seq` | int  | sender-monotonic sequence, +1 per packet |
| `ts`  | int  | sender wall-clock epoch seconds, display only |
| `ke`  | int  | epoch of the key that signed this packet |
| `cv`  | str  | sender console version |
| `m`   | obj  | compact metrics (below); omitted when no sample |
| `dg`  | obj  | peer digest: machine-id prefix (8) → age seconds |
| `sig` | str  | HMAC-SHA256 over the packet, truncated, 16 hex |

`m` carries the `_metrics_sample` fields under short names, `None`
fields omitted: `cpu` (load1), `ram` (percent), `dsk` (percent),
`net` (bytes/s), `tmp` (°C), `up` (uptime seconds).

**Tolerant reader.** Unknown fields are ignored; a missing optional
field reads as `None`; an unknown `t` is not an error, just not this
reader's business. Future state kinds therefore ride the same socket
as new types or new fields without breaking old nodes — but a packet
with no valid signature is not tolerated, whatever else it carries.

**Signature.** `sig` is the first 16 hex characters of
HMAC-SHA256(key, canonical), where canonical is the packet without
`sig`, serialized with sorted keys and compact separators. The
signature covers unknown fields too, so a future field is
authenticated the day it is defined. 64 bits of MAC is sized to the
stakes: the worst a forged packet can do is lie on a display
(see The boundary), and the segment is sealed.

## Key material

One group key for the covey: 32 random bytes, hex-encoded, with an
integer epoch. The fleet server generates it on first use and
persists it at `gossip-key.json` in the fleet directory, mode `0600`
— unlike the fleet state file (0640, whitelisted reports only, no
secrets), this file is a live secret and is stored like one.

Distribution rides the existing fleet channel: the
`POST /fleet/report` response gains a `gossip` member,
`{"epoch": n, "key": "<hex>"}`, alongside `ok` and `node`. A node
persists what it is issued in its update state and signs with the
newest epoch it holds. This inherits the report channel's posture —
unauthenticated node routes on a sealed segment (`CONTRACT.md`) —
which is a deliberate, stated exposure: anything that can reach the
segment and speak for a machine-id can already file false reports
today; the gossip key adds no new class of lie, and the boundary
above caps what any lie can move. A source **without** the key — a
laptop patched into the wrong VLAN, anything routed in from elsewhere
— produces packets that fail verification and are ignored, silently
and completely.

**Verification accepts the current and the previous epoch.**
Rotation is an operator act (replace the persisted key, epoch + 1);
nodes converge within one report cycle, and the overlap window means
rotation never partitions the mesh. A node never signs with an older
epoch once it holds a newer one.

## Peer table

Per node, keyed by machine-id. For each peer the table keeps the
latest verified state, the local monotonic instant it was heard, and
the digest that packet carried. **Ages are always computed from the
local monotonic receipt instant, never from the sender's `ts`** —
nodes' wall clocks drift (one fleet node's clock is minutes off and
that is a known, separate defect), and an age derived from a foreign
clock is a lie with extra steps. `ts` is carried for display and for
nothing else.

The view never lists the viewer itself. `record` refuses self
packets, so self is never a direct peer — but every peer's digest
names self, and the digest-only branch of `view()` originally
minted a doppelganger of the viewer from it (a "?<own-prefix>"
entry, usually `partitioned`). Seen live 2026-12-22 (QUEUE N D1);
`view()` now skips the self prefix when expanding digests.

The table persists to `gossip-peers.json` in the node's update
directory, atomically, mode `0600`, on a slow cadence and at
shutdown. After a restart, ages resume from the persisted wall-clock
heard-at until the next packet lands; that seam is documented here
because it is the one place an age can be off by a restart's length.

### Digest and second-hand word

Every packet's `dg` names each peer the sender has heard from within
the last 600 s, with the sender's age for it. A receiver folds a
digest into **via-ages**: my age for peer X via reporter R is
(my age for R) + (R's digest age for X). A peer I have never heard
directly can therefore still appear in my table, marked as second-
hand, with no state beyond what digests carry (existence and age —
digests never relay metrics; second-hand state is not state).

### Stages (exact strings)

For each known peer, from this node's chair:

| stage         | condition |
|---------------|-----------|
| `fresh`       | heard directly ≤ 20 s ago |
| `stale`       | last word (direct, or via any peer) ≤ 300 s old, and not `fresh`/`partitioned` |
| `partitioned` | no direct word ≤ 90 s, but some peer I hear holds word of it ≤ 60 s old |
| `silent`      | no word from anywhere ≤ 300 s old |

`partitioned` and `silent` are the distinction the central view
cannot make: **partition** means the peer is alive in the covey's
hearing and unreachable from *here*; **silence** means nobody here
has fresh word of it at all. The thresholds are module constants
(`gossip.FRESH_S` etc.); the raw ages ride along in the view so a
display can grade more finely than four words. These strings are
the vocabulary Track C's degradation rendering consumes — displays
name the constants, never re-derive the stages.

## Failure behaviour

- No key material: no sending, no recording. The peer view says so.
- Key mismatch after a botched rotation: packets fail verification
  and are ignored; the table ages honestly into `silent`. Gossip
  failing is a display going truthful about its own ignorance,
  never an exception in the console.
- A peer that reboots: its `seq` restarts; receivers key on receipt
  time, not `seq`, so a reboot reads as fresh word, correctly.
- The server dark: nothing about gossip changes. That is the point.
